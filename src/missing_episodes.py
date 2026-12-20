from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .library import ComicLibrary
from .search import ChannelIndexStore, search_across_channels
from .smart_rules import parse_chapter_info


def _fmt_ch(num: float) -> str:
    return f"{int(num):02d}" if float(num).is_integer() else str(num)


def analyze_local_missing_episodes(library: ComicLibrary) -> Dict[str, Any]:
    """Scan local library works, group by normalized series, and report missing & duplicate chapters."""
    comics = library.list_comics(limit=5000)

    groups: Dict[str, List[Tuple[Any, Any]]] = defaultdict(list)
    display_names: Dict[str, str] = {}

    for rec in comics:
        info = parse_chapter_info(rec.title, fallback_series=rec.series_name or "")
        # Prefer explicit series_name if parsed series is generic
        base_series = (rec.series_name or "").strip() or info.series_name.strip()
        if not base_series:
            continue
        # Only track items that actually carry chapter/episode/volume info OR share a multi-item series
        key = base_series.lower()
        groups[key].append((rec, info))
        if key not in display_names or len(base_series) < len(display_names[key]):
            display_names[key] = base_series

    series_reports: List[Dict[str, Any]] = []
    total_missing = 0
    total_duplicate = 0

    for key, entries in groups.items():
        chapter_to_recs: Dict[float, List[Dict[str, Any]]] = defaultdict(list)
        source_chats: List[str] = []
        seen_chats: Set[str] = set()
        local_items: List[Dict[str, Any]] = []

        for rec, info in entries:
            if rec.chat and rec.chat != "__trial__" and rec.chat.lower() not in seen_chats:
                seen_chats.add(rec.chat.lower())
                source_chats.append(rec.chat)
            local_items.append(
                {
                    "comic_id": rec.id,
                    "title": rec.title,
                    "category": rec.category,
                    "chat": rec.chat,
                    "post_id": rec.post_id,
                    "chapters": list(info.chapters),
                    "chapter_label": info.label,
                    "page_count": rec.page_count,
                    "video_count": rec.video_count,
                    "novel_count": rec.novel_count,
                }
            )
            for ch in info.chapters:
                chapter_to_recs[float(ch)].append({"comic_id": rec.id, "title": rec.title})

        if not chapter_to_recs:
            continue

        int_chapters = sorted({int(c) for c in chapter_to_recs if float(c).is_integer() and c > 0})
        all_present = sorted(chapter_to_recs.keys())

        missing_nums: List[int] = []
        if int_chapters:
            lo = int_chapters[0]
            hi = int_chapters[-1]
            present_set = set(int_chapters)
            # Detect leading gap when series starts at 2..5 (likely missing episode 1..lo-1)
            start_check = 1 if 1 < lo <= 5 else lo
            if (hi - start_check) <= 500:
                for n in range(start_check, hi + 1):
                    if n not in present_set:
                        missing_nums.append(n)

        duplicate_chapters = [
            {
                "chapter": ch,
                "label": f"第{_fmt_ch(ch)}话",
                "count": len(recs),
                "comics": recs,
            }
            for ch, recs in sorted(chapter_to_recs.items())
            if len(recs) > 1
        ]

        # Skip single-chapter entries that have neither missing nor duplicate chapters
        if len(all_present) <= 1 and not missing_nums and not duplicate_chapters:
            continue

        total_missing += len(missing_nums)
        total_duplicate += len(duplicate_chapters)

        series_reports.append(
            {
                "series_key": key,
                "series_name": display_names[key],
                "local_count": len(entries),
                "present_chapters": all_present,
                "present_range": f"第{_fmt_ch(all_present[0])}-{_fmt_ch(all_present[-1])}话" if len(all_present) > 1 else f"第{_fmt_ch(all_present[0])}话",
                "missing_chapters": missing_nums,
                "missing_labels": [f"第{n:02d}话" for n in missing_nums],
                "missing_count": len(missing_nums),
                "duplicate_chapters": duplicate_chapters,
                "duplicate_count": len(duplicate_chapters),
                "source_channels": source_chats,
                "local_items": sorted(local_items, key=lambda x: (x["chapters"][0] if x["chapters"] else 999999, x["title"])),
            }
        )

    series_reports.sort(key=lambda s: (-s["missing_count"], -s["duplicate_count"], s["series_name"]))
    return {
        "series": series_reports,
        "total_series": len(series_reports),
        "series_with_gaps": sum(1 for s in series_reports if s["missing_count"] > 0),
        "total_missing_chapters": total_missing,
        "total_duplicate_chapters": total_duplicate,
    }


def search_missing_episode_candidates(
    series_name: str,
    missing_chapters: Sequence[int],
    *,
    project_root: Path,
    chats: Optional[Sequence[str]] = None,
    proxy: str = "",
    telethon_api_id: str = "",
    telethon_api_hash: str = "",
    library: Optional[ComicLibrary] = None,
    index_store: Optional[ChannelIndexStore] = None,
) -> Dict[str, Any]:
    """Search bound/selected channels for candidate posts matching the missing chapters of a series."""
    clean_series = (series_name or "").strip()
    if not clean_series:
        raise ValueError("请指定要补全的作品系列名称。")
    wanted = sorted({int(x) for x in missing_chapters if x and int(x) > 0})
    wanted_set = set(wanted)

    search_res = search_across_channels(
        clean_series,
        project_root=project_root,
        chats=chats,
        limit=80,
        live_scan=True,
        proxy=proxy,
        telethon_api_id=telethon_api_id,
        telethon_api_hash=telethon_api_hash,
        library=library,
        index_store=index_store,
    )

    candidates: List[Dict[str, Any]] = []
    matched_chapters: Set[int] = set()
    for post in search_res.get("results") or []:
        cinfo = parse_chapter_info(str(post.get("title") or ""))
        hit_chaps = sorted(
            {int(c) for c in cinfo.chapters if float(c).is_integer() and int(c) in wanted_set}
        )
        matched_chapters.update(hit_chaps)
        candidates.append(
            {
                **post,
                "matched_missing_chapters": hit_chaps,
                "matched_labels": [f"第{n:02d}话" for n in hit_chaps],
                "is_exact_missing_match": bool(hit_chaps),
                "parsed_chapter_label": cinfo.label,
            }
        )

    candidates.sort(
        key=lambda c: (
            0 if c["is_exact_missing_match"] else 1,
            -len(c["matched_missing_chapters"]),
            -int(c.get("date") or 0),
        )
    )

    return {
        "series_name": clean_series,
        "requested_missing": wanted,
        "found_missing": sorted(matched_chapters),
        "still_unfound": [n for n in wanted if n not in matched_chapters],
        "candidates": candidates,
        "search_modes": search_res.get("search_modes") or [],
        "warnings": search_res.get("warnings") or [],
    }
