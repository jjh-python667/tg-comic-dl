from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from .tdl_engine import BYTES_PER_GB

_MIB = 1024 * 1024


def plan_budget_offline_pack(
    chapters: Sequence[Dict[str, Any]],
    *,
    budget_bytes: int,
    max_files: int = 0,
    disk_free_bytes: Optional[int] = None,
    safety_margin_bytes: int = 0,
    keep_originals_only: bool = True,
    exclude_already_read: bool = True,
) -> Dict[str, Any]:
    """
    Workflow #35 & T12/T23: Plan a whole-chapter offline reading pack within a strict capacity & file budget.

    Invariants:
    - Deducts verified `reusable_bytes` before consuming budget.
    - Separates `already_read` works (excluded by default with clear reason so commute budget isn't wasted).
    - Orders works by currently reading progress (`is_reading`) -> user `priority` (lower = higher) -> sequential `chapter_num`.
    - NEVER splits a single chapter to squeeze into remaining space.
    - NEVER skips a middle chapter of the SAME work to fit a smaller later chapter (reading continuity!).
    - Explicitly flags unknown-size chapters (`size_known=False`) as needing user confirmation under a strict budget.
    - Preview-only planning: NEVER auto-downloads or auto-queues!
    """
    eff_budget = max(0, int(budget_bytes or 0))
    if disk_free_bytes is not None and disk_free_bytes > 0:
        usable_disk = max(0, int(disk_free_bytes) - max(0, int(safety_margin_bytes)))
        if eff_budget == 0 or usable_disk < eff_budget:
            eff_budget = usable_disk

    # Group chapters by work/series while preserving work priority & reading order
    works_order: List[str] = []
    works_map: Dict[str, List[Dict[str, Any]]] = {}
    for idx, ch in enumerate(chapters):
        wkey = str(ch.get("work_id") or ch.get("series_name") or f"work_{idx}")
        if wkey not in works_map:
            works_map[wkey] = []
            works_order.append(wkey)
        works_map[wkey].append(dict(ch))

    def _work_sort_key(wkey: str) -> tuple:
        grp = works_map[wkey]
        is_reading = any(bool(x.get("is_reading")) for x in grp)
        best_prio = min(int(x.get("priority", 100)) for x in grp)
        return (0 if is_reading else 1, best_prio, works_order.index(wkey))

    sorted_works = sorted(works_order, key=_work_sort_key)

    selected: List[Dict[str, Any]] = []
    already_read_items: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    unknown_pending: List[Dict[str, Any]] = []

    used_bytes = 0
    used_files = 0
    reused_total_bytes = 0

    for wkey in sorted_works:
        grp = sorted(
            works_map[wkey],
            key=lambda x: (
                float(x.get("chapter_num") if x.get("chapter_num") is not None else 999999),
                int(x.get("order", 0)),
            ),
        )
        work_blocked_by_gap = False
        block_reason = ""

        for ch in grp:
            title = str(ch.get("title") or ch.get("chapter_label") or wkey)
            if exclude_already_read and bool(ch.get("already_read")):
                already_read_items.append(
                    {
                        **ch,
                        "selected": False,
                        "reason": "已读完，默认不重复占用通勤包预算（可手动勾选重读）",
                    }
                )
                continue

            size_known = bool(ch.get("size_known", True))
            raw_bytes = max(0, int(ch.get("size_bytes") or 0))
            reusable_b = min(raw_bytes, max(0, int(ch.get("reusable_bytes") or 0)))
            net_bytes = max(0, raw_bytes - reusable_b)
            # Packaging overhead if not originals-only
            eff_need = net_bytes if keep_originals_only else int(net_bytes * 1.05)
            file_cnt = max(0, int(ch.get("new_file_count", ch.get("file_count", 1))))

            if work_blocked_by_gap:
                skipped.append(
                    {
                        **ch,
                        "net_bytes": eff_need,
                        "skip_reason": f"保持阅读连续性：前一话未能装入（{block_reason}），不跳过中间章节。",
                    }
                )
                continue

            if not size_known:
                unknown_pending.append(
                    {
                        **ch,
                        "selected": False,
                        "skip_reason": "该章节包含未知体积文件；严格预算下需人工确认，绝不自动下载或计入。",
                    }
                )
                work_blocked_by_gap = True
                block_reason = f"《{title}》体积未知待确认"
                continue

            if max_files > 0 and (used_files + file_cnt) > max_files:
                rem_f = max(0, max_files - used_files)
                reason = f"剩余文件上限 {rem_f} 项不足以装下整话（需 {file_cnt} 项），不拆章留待下次。"
                skipped.append({**ch, "net_bytes": eff_need, "skip_reason": reason})
                work_blocked_by_gap = True
                block_reason = reason
                continue

            if eff_budget > 0 and (used_bytes + eff_need) > eff_budget:
                rem_mib = (eff_budget - used_bytes) / _MIB
                need_mib = eff_need / _MIB
                reason = f"剩余预算 {rem_mib:.1f} MiB 不足以完整装下本章（需 {need_mib:.1f} MiB），绝不拆章，留待下次。"
                skipped.append({**ch, "net_bytes": eff_need, "skip_reason": reason})
                work_blocked_by_gap = True
                block_reason = reason
                continue

            if bool(ch.get("is_reading")):
                sel_reason = "在读作品优先 · 整话完整装入预算"
            elif reusable_b > 0:
                sel_reason = f"本地已复用 {reusable_b / _MIB:.1f} MiB · 整话装入预算"
            else:
                sel_reason = "按阅读顺序整话装入预算"

            selected.append(
                {
                    **ch,
                    "reusable_bytes": reusable_b,
                    "net_bytes": eff_need,
                    "new_file_count": file_cnt,
                    "selection_reason": sel_reason,
                }
            )
            used_bytes += eff_need
            used_files += file_cnt
            reused_total_bytes += reusable_b

    remaining_bytes = max(0, eff_budget - used_bytes) if eff_budget > 0 else 0
    return {
        "budget_bytes": eff_budget,
        "used_bytes": used_bytes,
        "remaining_bytes": remaining_bytes,
        "used_mib": round(used_bytes / _MIB, 2),
        "remaining_mib": round(remaining_bytes / _MIB, 2),
        "reused_bytes": reused_total_bytes,
        "used_files": used_files,
        "selected": selected,
        "already_read": already_read_items,
        "already_read_count": len(already_read_items),
        "skipped": skipped,
        "unknown_pending": unknown_pending,
        "unknown_size_items": unknown_pending,
        "unknown_size_count": len(unknown_pending),
        "has_unknown_warning": len(unknown_pending) > 0,
        "auto_download_triggered": False,
        "auto_queued": False,
        "requires_confirm": True,
        "unit_note": f"1 GiB = {BYTES_PER_GB:,} B (1024 MiB)",
        "summary": (
            f"预算规划完成：完整装入 {len(selected)} 话（占用 {used_bytes / _MIB:.1f} MiB，剩余 {remaining_bytes / _MIB:.1f} MiB"
            + (f"，复用节省 {reused_total_bytes / _MIB:.1f} MiB" if reused_total_bytes else "")
            + f"）；留待下次 {len(skipped)} 话"
            + (f"；已读跳过 {len(already_read_items)} 话" if already_read_items else "")
            + (f"；另有 {len(unknown_pending)} 话体积未知需确认（未自动下载）" if unknown_pending else "")
            + "。"
        ),
    }


def build_real_offline_pack_candidates(
    library: Any,
    *,
    quota_status: Optional[Dict[str, Any]] = None,
    reading_progress: Optional[Dict[str, Dict[str, Any]]] = None,
    cart_entries: Sequence[Dict[str, Any]] = (),
) -> Dict[str, Any]:
    """Build real offline-pack candidates from actual local library, reading progress, and cart items (T19).

    NEVER fabricates demo fixtures when library/cart is empty!
    """
    candidates: List[Dict[str, Any]] = []
    progress_map = dict(reading_progress or {})

    # 1. Existing local library works (reusable or exportable offline)
    if library is not None and callable(getattr(library, "list_comics", None)):
        comics = library.list_comics(limit=500)
        for idx, rec in enumerate(comics):
            d = rec.to_dict() if callable(getattr(rec, "to_dict", None)) else dict(rec)
            cid = str(d.get("id") or f"comic_{idx}")
            prog = progress_map.get(cid) or {}
            read_page = int(prog.get("page_index") or d.get("last_read_page") or 0)
            pages = int(d.get("page_count") or 0)
            already_read = bool(pages > 0 and read_page >= pages)
            is_reading = bool((read_page > 0 or prog.get("char_offset")) and not already_read)
            sz = int(d.get("total_bytes") or d.get("size_bytes") or 0)
            candidates.append(
                {
                    "work_id": str(d.get("series_name") or cid),
                    "comic_id": cid,
                    "title": str(d.get("title") or cid),
                    "chapter_num": idx + 1,
                    "order": idx,
                    "is_reading": is_reading,
                    "already_read": already_read,
                    "read_page": read_page,
                    "page_count": pages,
                    "priority": 10 if is_reading else 50,
                    "size_bytes": sz,
                    "size_known": sz > 0,
                    "reusable_bytes": sz if d.get("cbz_path") else 0,
                    "file_count": max(1, pages or 1),
                    "source": "local_library",
                }
            )

    # 2. Checked cart items awaiting download
    for idx, entry in enumerate(cart_entries or ()):
        if not isinstance(entry, dict) or not entry.get("checked", True):
            continue
        sz = int(entry.get("estimated_bytes") or 0)
        unknown_cnt = int(entry.get("unknown_size_count") or 0)
        candidates.append(
            {
                "work_id": str(entry.get("work_id") or entry.get("url") or f"cart_{idx}"),
                "title": str(entry.get("title") or entry.get("url") or f"待选作品 {idx + 1}"),
                "chapter_num": idx + 1,
                "order": 1000 + idx,
                "is_reading": False,
                "priority": 30,
                "size_bytes": sz,
                "size_known": (sz > 0 and unknown_cnt == 0),
                "reusable_bytes": 0,
                "file_count": max(1, int(entry.get("selected_count") or 1)),
                "source": "cart",
            }
        )

    rem_quota_bytes: Optional[int] = None
    if isinstance(quota_status, dict):
        rem = quota_status.get("remaining_bytes")
        if isinstance(rem, (int, float)) and rem > 0:
            rem_quota_bytes = int(rem)

    return {
        "candidates": candidates,
        "used_real_sources": True,
        "demo_fallback_used": False,
        "remaining_quota_bytes": rem_quota_bytes,
    }
