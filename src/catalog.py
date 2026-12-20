from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .library import ComicLibrary
from .parser import (
    extract_inline_button_urls,
    extract_links_from_text,
    parse_any_link,
)
from .smart_rules import parse_chapter_info

_VARIANT_PATTERNS = (
    ("繁中版", re.compile(r"繁中|繁体|繁體|台版|港版|CHT", re.IGNORECASE)),
    ("简中版", re.compile(r"简中|简体|簡體|CHS", re.IGNORECASE)),
    ("生肉", re.compile(r"生肉|日文|RAW|JP", re.IGNORECASE)),
    ("无修正", re.compile(r"无修|無修|uncensored", re.IGNORECASE)),
    ("重制版", re.compile(r"重制|重製|remaster|修订", re.IGNORECASE)),
    ("4K", re.compile(r"\b4k\b|2160p", re.IGNORECASE)),
    ("1080P", re.compile(r"1080p", re.IGNORECASE)),
)


_VOLUME_RE = re.compile(
    r"(?:第\s*(\d+(?:\.\d+)?)\s*[卷册冊]|(?:vol(?:ume)?|v)\.?\s*(\d+(?:\.\d+)?))",
    re.IGNORECASE,
)
_EXTRA_RE = re.compile(
    r"(番外\d*|外传\d*|外傳\d*|特典\d*|附录\d*|附錄\d*|后日谈|後日談|\b(?:extra|ex|sp|omake)\s*\d*\b)",
    re.IGNORECASE,
)
_DECIMAL_CH_RE = re.compile(
    r"(?:第\s*(\d+(?:\.\d+)?)\s*[话話章回集期]|(?:ch(?:apter)?|ep(?:isode)?)\.?\s*(\d+(?:\.\d+)?)|(\d+\.\d+)\s*[话話章回集])",
    re.IGNORECASE,
)
_URL_STRIP_RE = re.compile(r"https?://\S+|t\.me/\S+", re.IGNORECASE)


def _format_chapter_num(num: Optional[float]) -> str:
    if num is None:
        return ""
    f = float(num)
    if f.is_integer():
        return str(int(f))
    return f"{f:.6f}".rstrip("0").rstrip(".")


def _extract_exact_chapter_num(text: str, fallback: Optional[float] = None) -> Optional[float]:
    m = _DECIMAL_CH_RE.search(text or "")
    if m:
        raw = m.group(1) or m.group(2) or m.group(3)
        if raw:
            try:
                return float(raw)
            except ValueError:
                pass
    return float(fallback) if fallback is not None else None


def _extract_volume_tag(text: str) -> str:
    m = _VOLUME_RE.search(text or "")
    if not m:
        return ""
    raw = m.group(1) or m.group(2) or ""
    try:
        return f"vol:{_format_chapter_num(float(raw))}"
    except ValueError:
        return f"vol:{raw.lower()}"


def _extract_extra_tag(text: str) -> str:
    m = _EXTRA_RE.search(text or "")
    if not m:
        return ""
    return re.sub(r"\s+", "", m.group(1).lower())


def _normalize_series_key(text: str) -> str:
    s = _URL_STRIP_RE.sub("", text or "")
    # Remove variant brackets and chapter/volume/extra suffixes so only work title remains
    s = re.sub(r"[\[【(（][^\]】)）]{0,24}[\]】)）]", " ", s)
    s = _DECIMAL_CH_RE.sub(" ", s)
    s = _VOLUME_RE.sub(" ", s)
    s = _EXTRA_RE.sub(" ", s)
    for _name, pat in _VARIANT_PATTERNS:
        s = pat.sub(" ", s)
    s = re.sub(r"[\s\-_:：|｜·•,，.。!！?？~～/\\]+", "", s).strip().lower()
    return s


def _series_match_level(a: str, b: str) -> str:
    """Return 'exact', 'low', or 'none' for two normalized work keys."""
    na = _normalize_series_key(a)
    nb = _normalize_series_key(b)
    if not na or not nb:
        return "none"
    if na == nb:
        return "exact"
    # Containment with short/partial title is only low confidence unless substantial overlap
    shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
    if len(shorter) >= 2 and shorter in longer:
        if len(shorter) / max(1, len(longer)) >= 0.7:
            return "exact"
        return "low"
    return "none"


def detect_variant_tags(text: str) -> List[str]:
    tags: List[str] = []
    for name, pat in _VARIANT_PATTERNS:
        if pat.search(text or ""):
            tags.append(name)
    return tags


def extract_catalog_entries_from_post(
    post_text: str,
    *,
    entities: Sequence[Dict[str, Any]] = (),
    inline_buttons: Sequence[Dict[str, Any]] = (),
    raw_message: Optional[Dict[str, Any]] = None,
    source_chat: str = "",
    max_links: int = 200,
    max_depth: int = 1,
) -> Dict[str, Any]:
    """
    Workflow #17: Extract structured chapter/volume links from a pinned catalog/index post.
    Bounded by `max_links` and `max_depth=1`, with cycle & cross-source verification flags.
    """
    seen_urls: Set[str] = set()
    entries: List[Dict[str, Any]] = []
    truncated = False
    cross_source_count = 0
    origin_chat_low = (source_chat or "").strip().lstrip("@").lower()

    def _add_candidate(url_str: str, label: str, origin_field: str) -> None:
        nonlocal truncated, cross_source_count
        parsed = parse_any_link(url_str)
        if parsed is None:
            return
        canon = parsed.canonical_url
        if canon.lower() in seen_urls:
            return
        if len(entries) >= max(1, int(max_links)):
            truncated = True
            return
        seen_urls.add(canon.lower())
        is_cross = bool(origin_chat_low and not parsed.is_telegraph and parsed.chat.lower() != origin_chat_low)
        if is_cross:
            cross_source_count += 1
        chap = parse_chapter_info(label or canon)
        exact_cnum = _extract_exact_chapter_num(label or "", chap.chapter_start)
        vol_tag = _extract_volume_tag(label or "")
        extra_tag = _extract_extra_tag(label or "")
        variants = detect_variant_tags(label)
        inferred_series = chap.series_name or _normalize_series_key(label or "")
        entries.append(
            {
                "url": canon,
                "chat": parsed.chat,
                "post_id": parsed.post_id,
                "comment_id": parsed.comment_id,
                "is_telegraph": parsed.is_telegraph,
                "is_private": parsed.is_private,
                "label": (label or canon).strip()[:200],
                "origin_field": origin_field,
                "cross_source": is_cross,
                "chapter_num": exact_cnum,
                "chapter_end": chap.chapter_end,
                "chapter_label": chap.label or (f"第{_format_chapter_num(exact_cnum)}话" if exact_cnum is not None else ""),
                "volume_tag": vol_tag,
                "extra_tag": extra_tag,
                "series_name": chap.series_name or "",
                "normalized_series": _normalize_series_key(chap.series_name or label or ""),
                "variants": variants,
            }
        )

    # 1. Line-by-line text links with surrounding line label
    for line in (post_text or "").splitlines():
        clean_line = line.strip()
        if not clean_line:
            continue
        for ln in extract_links_from_text(clean_line):
            _add_candidate(ln.canonical_url, clean_line, "body_text")

    # 2. Message entities (`MessageEntityTextUrl` style dicts)
    for ent in entities or ():
        if not isinstance(ent, dict):
            continue
        u = str(ent.get("url") or ent.get("URL") or "").strip()
        lbl = str(ent.get("text") or ent.get("label") or "").strip()
        if u:
            _add_candidate(u, lbl or u, "entity")

    # 3. Inline keyboard buttons
    for btn in inline_buttons or ():
        if not isinstance(btn, dict):
            continue
        u = str(btn.get("url") or btn.get("URL") or "").strip()
        lbl = str(btn.get("text") or btn.get("Text") or "").strip()
        if u:
            _add_candidate(u, lbl or u, "inline_button")

    if isinstance(raw_message, dict):
        for bu in extract_inline_button_urls(raw_message):
            _add_candidate(bu, bu, "inline_button")

    return {
        "entries": entries,
        "total_extracted": len(entries),
        "truncated": truncated,
        "max_depth": max(1, int(max_depth)),
        "cross_source_count": cross_source_count,
    }


def organize_catalog_against_library(
    entries: Sequence[Dict[str, Any]],
    *,
    library: Optional[ComicLibrary] = None,
    access_map: Optional[Dict[str, bool]] = None,
    series_name: str = "",
) -> Dict[str, Any]:
    """
    Cross-reference catalog entries against local library & source permissions (Workflow #17 & T16).

    Strictly separates buckets:
      1. `already_local`: verified present locally (exact source OR matching work/series + volume + exact chapter + extra + compatible variant)
      2. `low_confidence`: ambiguous work/chapter match (NEVER auto-marked already_local or auto-selected!)
      3. `variant_conflicts`: multiple translations/resolutions for the same chapter (NEVER auto-selected!)
      4. `unverified_private`: private link without explicit access verification (`selected_by_default=False`)
      5. `no_access`: explicitly inaccessible / permission-denied source
      6. `missing_available`: unambiguously missing & downloadable (default recommended)
    """
    acc = dict(access_map or {})
    explicit_series_norm = _normalize_series_key(series_name)

    # Index local library comics by (chat, post_id) and structured (chapter_key, extra_tag, volume_tag)
    local_by_source: Dict[Tuple[str, int], Dict[str, Any]] = {}
    local_records_by_slot: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    if library is not None:
        all_comics = library.list_comics(limit=5000)
        for rec in all_comics:
            if not library.available_source(rec):
                continue
            rec_dict = rec.to_dict()
            if rec.chat and rec.post_id:
                local_by_source[(rec.chat.lower(), int(rec.post_id))] = rec_dict
            ch = parse_chapter_info(rec.title, fallback_series=rec.series_name or "")
            rec_series = rec.series_name or ch.series_name or _normalize_series_key(rec.title)
            rec_series_norm = _normalize_series_key(rec_series or rec.title)
            rec_vol = _extract_volume_tag(rec.title)
            rec_extra = _extract_extra_tag(rec.title)
            rec_variants = set(detect_variant_tags(rec.title))
            exact_start = _extract_exact_chapter_num(rec.title, ch.chapter_start)
            meta_entry = {
                "record": rec_dict,
                "series_norm": rec_series_norm,
                "volume_tag": rec_vol,
                "extra_tag": rec_extra,
                "variants": rec_variants,
            }
            if exact_start is not None:
                c_end = float(ch.chapter_end) if ch.chapter_end is not None else exact_start
                if exact_start.is_integer() and c_end.is_integer() and c_end > exact_start:
                    lo = int(exact_start)
                    hi = min(int(c_end), lo + 50)
                    for n in range(lo, hi + 1):
                        local_records_by_slot.setdefault((str(n), rec_vol, rec_extra), []).append(meta_entry)
                else:
                    local_records_by_slot.setdefault((_format_chapter_num(exact_start), rec_vol, rec_extra), []).append(meta_entry)
            elif rec_extra:
                local_records_by_slot.setdefault(("", rec_vol, rec_extra), []).append(meta_entry)

    # Group catalog entries by (series_norm, exact_chapter_key, volume_tag, extra_tag) so 12 != 12.5 != 番外 != 乙第12话
    by_chapter: Dict[Any, List[Dict[str, Any]]] = {}
    for idx, entry in enumerate(entries):
        ed = dict(entry)
        lbl = str(ed.get("label") or ed.get("chapter_label") or "")
        raw_cnum = ed.get("chapter_num")
        exact_cnum = _extract_exact_chapter_num(lbl, float(raw_cnum) if raw_cnum is not None else None)
        vol_tag = str(ed.get("volume_tag") or _extract_volume_tag(lbl))
        extra_tag = str(ed.get("extra_tag") or _extract_extra_tag(lbl))
        ent_series_norm = _normalize_series_key(str(ed.get("series_name") or "")) or _normalize_series_key(lbl)
        if not ent_series_norm and explicit_series_norm:
            ent_series_norm = explicit_series_norm
        ed["chapter_num"] = exact_cnum
        ed["volume_tag"] = vol_tag
        ed["extra_tag"] = extra_tag
        ed["normalized_series"] = ent_series_norm
        ed["variants"] = list(ed.get("variants") or detect_variant_tags(lbl))
        if exact_cnum is not None or extra_tag:
            ch_key_str = _format_chapter_num(exact_cnum)
            key: Any = ("slot", ent_series_norm, ch_key_str, vol_tag, extra_tag)
        else:
            key = ("url", idx, ed.get("url"))
        by_chapter.setdefault(key, []).append(ed)

    already_local: List[Dict[str, Any]] = []
    low_confidence: List[Dict[str, Any]] = []
    variant_conflicts: List[Dict[str, Any]] = []
    unverified_private: List[Dict[str, Any]] = []
    no_access: List[Dict[str, Any]] = []
    missing_available: List[Dict[str, Any]] = []

    def _chapter_display_label(grp_items: List[Dict[str, Any]], ch_num: Optional[float], extra_tag: str) -> str:
        first = grp_items[0]
        if first.get("chapter_label"):
            lbl = str(first["chapter_label"])
            if extra_tag and extra_tag not in lbl.lower():
                return f"{lbl} ({extra_tag})"
            return lbl
        if ch_num is not None:
            base = f"第{_format_chapter_num(ch_num)}话"
            return f"{base} {extra_tag}".strip()
        return str(first.get("label") or first.get("url") or "未命名章节")

    for key, grp in by_chapter.items():
        if isinstance(key, tuple) and key[0] == "slot":
            grp_series_norm, ch_key_str, vol_tag, extra_tag = key[1], key[2], key[3], key[4]
            ch_num = grp[0].get("chapter_num")
        else:
            grp_series_norm, ch_key_str, vol_tag, extra_tag = "", "", "", ""
            ch_num = grp[0].get("chapter_num")

        disp_label = _chapter_display_label(grp, ch_num, extra_tag)

        # 1. Exact source identity match (chat, post_id)
        matched_local: Optional[Dict[str, Any]] = None
        matched_basis = ""
        low_conf_hit: Optional[Dict[str, Any]] = None
        local_variant_conflict: Optional[Dict[str, Any]] = None
        matched_local_entries: List[Dict[str, Any]] = []
        conflict_entries: List[Dict[str, Any]] = []

        for e in grp:
            hit = local_by_source.get((str(e.get("chat") or "").lower(), int(e.get("post_id") or 0)))
            if hit:
                matched_local = hit
                matched_basis = "exact_source_id"
                matched_local_entries.append(e)

        # 2. Strict work/series + volume + exact chapter + extra + variant match (per candidate so [繁中版] local + [生肉] catalog separate cleanly!)
        if not matched_local_entries and (ch_key_str or extra_tag):
            slot_candidates = local_records_by_slot.get((ch_key_str, vol_tag, extra_tag), [])
            for cand in slot_candidates:
                if not grp_series_norm:
                    low_conf_hit = cand["record"]
                    continue
                lvl = _series_match_level(grp_series_norm, cand["series_norm"])
                if lvl == "exact":
                    loc_vars = cand["variants"]
                    for e in grp:
                        e_vars = set(e.get("variants") or [])
                        if e_vars and loc_vars and e_vars != loc_vars:
                            local_variant_conflict = cand["record"]
                            if e not in conflict_entries:
                                conflict_entries.append(e)
                        else:
                            matched_local = cand["record"]
                            matched_basis = "series_volume_chapter_exact"
                            if e not in matched_local_entries:
                                matched_local_entries.append(e)
                    break
                elif lvl == "low" and low_conf_hit is None:
                    low_conf_hit = cand["record"]

        if matched_local is not None and matched_local_entries:
            already_local.append(
                {
                    "chapter_num": ch_num,
                    "chapter_label": disp_label,
                    "local_comic_id": matched_local.get("id"),
                    "local_title": matched_local.get("title"),
                    "match_basis": matched_basis,
                    "confidence": "high",
                    "candidates": matched_local_entries,
                    "selected_by_default": False,
                }
            )
            if conflict_entries and local_variant_conflict is not None:
                variant_conflicts.append(
                    {
                        "chapter_num": ch_num,
                        "chapter_label": disp_label,
                        "local_comic_id": local_variant_conflict.get("id"),
                        "local_title": local_variant_conflict.get("title"),
                        "candidates": conflict_entries,
                        "variants": [e.get("variants") or [e.get("label", "")] for e in conflict_entries],
                        "selected_by_default": False,
                        "requires_confirmation": True,
                        "note": f"本地已有同话不同版本（{local_variant_conflict.get('title')}），请手动确认是否补充此译本/清晰度版本。",
                    }
                )
            continue

        if local_variant_conflict is not None:
            variant_conflicts.append(
                {
                    "chapter_num": ch_num,
                    "chapter_label": disp_label,
                    "local_comic_id": local_variant_conflict.get("id"),
                    "local_title": local_variant_conflict.get("title"),
                    "candidates": conflict_entries or grp,
                    "variants": [e.get("variants") or [e.get("label", "")] for e in (conflict_entries or grp)],
                    "selected_by_default": False,
                    "requires_confirmation": True,
                    "note": f"本地已有同话不同版本（{local_variant_conflict.get('title')}），请手动确认是否补充此译本/清晰度版本。",
                }
            )
            continue

        # Check access availability for each candidate (NEVER default unknown private links to verified!)
        accessible = []
        unverified_priv = []
        blocked = []
        for e in grp:
            url = str(e.get("url") or "")
            chat = str(e.get("chat") or "")
            is_priv = bool(e.get("is_private")) or "/c/" in url.lower()
            has_explicit_url = url in acc
            has_explicit_chat = chat in acc
            explicit_accessible = e.get("accessible")
            if explicit_accessible is False or (has_explicit_url and acc[url] is False) or (not has_explicit_url and has_explicit_chat and acc[chat] is False):
                blocked.append(
                    {
                        **e,
                        "permission_status": "denied",
                        "access_error": e.get("access_error") or "无访问权限或来源已失效",
                    }
                )
            elif is_priv and explicit_accessible is not True and not (
                (has_explicit_url and acc[url] is True) or (has_explicit_chat and acc[chat] is True)
            ):
                unverified_priv.append(
                    {
                        **e,
                        "permission_status": "unverified",
                        "selected_by_default": False,
                        "reason": "私有频道链接尚未核实访问权限，默认不勾选；请先核实权限后再确认。",
                    }
                )
            else:
                accessible.append({**e, "permission_status": "verified"})

        if not accessible and not unverified_priv and blocked:
            no_access.append(
                {
                    "chapter_num": ch_num,
                    "chapter_label": disp_label,
                    "reason": blocked[0]["access_error"],
                    "candidates": blocked,
                    "selected_by_default": False,
                }
            )
            continue

        if not accessible and unverified_priv:
            unverified_private.append(
                {
                    "chapter_num": ch_num,
                    "chapter_label": disp_label,
                    "url": unverified_priv[0]["url"],
                    "permission_status": "unverified",
                    "reason": unverified_priv[0]["reason"],
                    "candidates": unverified_priv,
                    "selected_by_default": False,
                    "requires_confirmation": True,
                }
            )
            continue

        if low_conf_hit is not None:
            single = accessible[0]
            low_confidence.append(
                {
                    "chapter_num": ch_num,
                    "chapter_label": disp_label,
                    "url": single["url"],
                    "candidate": single,
                    "possible_local_comic_id": low_conf_hit.get("id"),
                    "possible_local_title": low_conf_hit.get("title"),
                    "confidence": "low",
                    "match_basis": "话数相同但作品名仅部分相似或缺失，建议人工核对后再勾选",
                    "selected_by_default": False,
                }
            )
            continue

        if len(accessible) > 1:
            # Multiple translations / resolutions for the same chapter -> MUST require explicit user choice!
            variant_conflicts.append(
                {
                    "chapter_num": ch_num,
                    "chapter_label": disp_label,
                    "candidates": accessible,
                    "variants": [e.get("variants") or [e.get("label", "")] for e in accessible],
                    "selected_by_default": False,
                    "requires_confirmation": True,
                    "note": f"发现 {len(accessible)} 个不同译本或清晰度版本，请手动勾选其一，禁止自动下载冲突版本。",
                }
            )
        else:
            single = accessible[0]
            missing_available.append(
                {
                    "chapter_num": ch_num,
                    "chapter_label": disp_label,
                    "url": single["url"],
                    "candidate": single,
                    "permission_status": single.get("permission_status", "verified"),
                    "selected_by_default": not bool(single.get("cross_source")),
                    "cross_source_warning": "该章节指向其他频道，请核对来源后勾选" if single.get("cross_source") else "",
                }
            )

    total_ch = (
        len(already_local)
        + len(low_confidence)
        + len(variant_conflicts)
        + len(unverified_private)
        + len(no_access)
        + len(missing_available)
    )
    return {
        "series_name": series_name,
        "total_chapters": total_ch,
        "already_local": already_local,
        "low_confidence": low_confidence,
        "variant_conflicts": variant_conflicts,
        "unverified_private": unverified_private,
        "no_access": no_access,
        "missing_available": missing_available,
        "counts": {
            "already_local": len(already_local),
            "low_confidence": len(low_confidence),
            "variant_conflicts": len(variant_conflicts),
            "unverified_private": len(unverified_private),
            "no_access": len(no_access),
            "missing_available": len(missing_available),
        },
        "summary": (
            f"目录整理完成：本地已有 {len(already_local)} 话 · 明确缺失可补 {len(missing_available)} 话"
            + (f" · 低置信度待核对 {len(low_confidence)} 话" if low_confidence else "")
            + (f" · 未核实私有链接 {len(unverified_private)} 话（默认不勾选）" if unverified_private else "")
            + f" · 多译本/版本冲突 {len(variant_conflicts)} 话（待手动选择） · 无权限 {len(no_access)} 话。"
        ),
    }


def find_adjacent_series_episodes(
    target_title: str,
    channel_posts: Sequence[Dict[str, Any]],
    *,
    target_post_id: int = 0,
    window: int = 12,
) -> Dict[str, Any]:
    """Workflow #18: Find neighboring previous/next chapters of the same series around a given post."""
    target_info = parse_chapter_info(target_title)
    target_series = (target_info.series_name or "").strip().lower()
    target_ch = target_info.chapter_start

    prev_candidates: List[Dict[str, Any]] = []
    next_candidates: List[Dict[str, Any]] = []
    same_chapter_variants: List[Dict[str, Any]] = []

    for p in channel_posts:
        pid = int(p.get("post_id") or 0)
        if target_post_id and pid == target_post_id:
            continue
        p_title = str(p.get("title") or "")
        info = parse_chapter_info(p_title)
        info_series = (info.series_name or "").strip().lower()
        if target_series and info_series and info_series != target_series:
            if target_series not in info_series and info_series not in target_series:
                continue
        entry = {
            **dict(p),
            "chapter_num": info.chapter_start,
            "chapter_label": info.label,
            "variants": detect_variant_tags(p_title),
        }
        if target_ch is not None and info.chapter_start is not None:
            diff = info.chapter_start - target_ch
            if diff == 0:
                same_chapter_variants.append(entry)
            elif -window <= diff < 0:
                prev_candidates.append(entry)
            elif 0 < diff <= window:
                next_candidates.append(entry)
        elif target_post_id and abs(pid - target_post_id) <= window * 5:
            if pid < target_post_id:
                prev_candidates.append(entry)
            else:
                next_candidates.append(entry)

    prev_candidates.sort(key=lambda x: (x.get("chapter_num") or 0, x.get("post_id") or 0), reverse=True)
    next_candidates.sort(key=lambda x: (x.get("chapter_num") or 0, x.get("post_id") or 0))
    return {
        "series_name": target_info.series_name or target_title,
        "current_chapter": target_ch,
        "previous": prev_candidates[:window],
        "next": next_candidates[:window],
        "conflict_variants": same_chapter_variants,
    }
