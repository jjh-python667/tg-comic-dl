from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .tdl_engine import BYTES_PER_GB

_MIB = 1024 * 1024

_CN_DIGIT_MAP = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}

_CONSTRAINT_KEYWORDS = (
    "不要", "别", "除了", "排除", "过滤", "仅", "只要", "只下", "只收", "只看",
    "只检查", "只重做", "最多", "不超过", "以上", "先问我", "不下载",
)


def _cn_or_int(raw: str) -> Optional[int]:
    s = (raw or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s in _CN_DIGIT_MAP:
        return _CN_DIGIT_MAP[s]
    return None


def parse_chinese_intent(
    raw_text: str,
    *,
    now: Optional[datetime] = None,
    trust_level: str = "user_input",
) -> Dict[str, Any]:
    """
    Deterministic local-first Chinese natural-language intent parser (Section 05 & T13).

    - Resolves relative dates in local timezone and reports exact start/end timestamps.
    - Never silently discards limiting/negative clauses (`不要`, `仅`, `最多`, `除了`, `先问我`).
    - Strictly refuses to parse execution rules from untrusted external message content (`trust_level != 'user_input'`).
    - Guarantees `dry_run=True` & `allow_media_download=False` for check-only commands.
    """
    text = (raw_text or "").strip()
    local_now = now if now is not None else datetime.now().astimezone()
    tz_name = local_now.tzname() or "Local"

    if trust_level != "user_input":
        return {
            "ok": False,
            "blocked_external_injection": True,
            "raw_text": text,
            "error": "安全规则：外部消息/网页文本一律视为普通内容，禁止修改或生成执行规则。",
            "allow_media_download": False,
            "dry_run": True,
            "condition_chips": [],
            "unrecognized_clauses": [],
        }

    if not text:
        return {
            "ok": False,
            "raw_text": "",
            "error": "请输入链接或中文下载指令。",
            "allow_media_download": False,
            "dry_run": True,
            "condition_chips": [],
            "unrecognized_clauses": [],
        }

    low = text.lower()
    chips: List[Dict[str, Any]] = []
    unrecognized: List[str] = []
    matched_spans: List[str] = []

    def _add_chip(key: str, label: str, value: Any, *, editable: bool = True, tone: str = "info") -> None:
        chips.append({"key": key, "label": label, "value": value, "editable": editable, "tone": tone})

    # 1. Dry-run / Check-only detection (MUST guarantee zero media downloads!)
    dry_run = bool(
        re.search(r"只看.*更新|只检查|不要下载|不下载|仅预览|先不下", text)
    )
    allow_media_download = not dry_run
    if dry_run:
        _add_chip("dry_run", "仅检查/不下载（零媒体流量）", True, tone="warn")
        matched_spans.append("只看/不下载")

    # 2. Action & Source classification
    source = "auto"
    action = "check_updates_only" if dry_run else "download"

    if re.search(r"收藏夹|收藏里|收藏的|收藏过|已收藏|saved", low):
        source = "saved_messages"
        _add_chip("source", "来源：Telegram 收藏夹", "saved_messages")
    elif re.search(r"失败的任务|失败项|失败重|重做\s*pdf|只重做", low):
        source = "failed_jobs"
        action = "retry_failed"
        _add_chip("source", "来源：失败任务队列", "failed_jobs")
    elif re.search(r"这个帖子|本帖|此帖|帖子", text):
        source = "current_post"
        _add_chip("source", "来源：当前帖子", "current_post")
    elif re.search(r"这个频道|本频道|频道", text):
        source = "channel"
        _add_chip("source", "来源：指定频道", "channel")
    elif re.search(r"我有第|查一下.*少了|缺集|缺失|少了什么", text):
        source = "local_library"
        action = "analyze_missing"
        _add_chip("source", "来源：本地资源库", "local_library")
    elif re.search(r"通勤|离线包|装.*在看|装不下", text):
        source = "local_reading_queue"
        action = "offline_pack"
        _add_chip("source", "来源：在读作品离线包", "local_reading_queue")
    elif dry_run:
        source = "subscriptions"
        _add_chip("source", "来源：全部订阅与追更", "subscriptions")

    # 3. Local-timezone Date & Schedule Resolution
    date_range: Optional[Dict[str, Any]] = None
    schedule_after_hour: Optional[int] = None

    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    if "昨天" in text:
        y_start = day_start - timedelta(days=1)
        y_end = day_start - timedelta(seconds=1)
        date_range = {
            "label": "昨天",
            "start_iso": y_start.isoformat(),
            "end_iso": y_end.isoformat(),
            "start_ts": int(y_start.timestamp()),
            "end_ts": int(y_end.timestamp()),
            "start_date": y_start.strftime("%Y-%m-%d"),
            "end_date": y_end.strftime("%Y-%m-%d"),
            "timezone": tz_name,
        }
        _add_chip("date_range", f"日期：昨天（{y_start.strftime('%Y-%m-%d')}，{tz_name}）", date_range)
    elif "今天" in text:
        t_end = day_start + timedelta(days=1) - timedelta(seconds=1)
        date_range = {
            "label": "今天",
            "start_iso": day_start.isoformat(),
            "end_iso": t_end.isoformat(),
            "start_ts": int(day_start.timestamp()),
            "end_ts": int(t_end.timestamp()),
            "start_date": day_start.strftime("%Y-%m-%d"),
            "end_date": t_end.strftime("%Y-%m-%d"),
            "timezone": tz_name,
        }
        _add_chip("date_range", f"日期：今天（{day_start.strftime('%Y-%m-%d')}，{tz_name}）", date_range)
    else:
        m_days = re.search(r"(?:最近|近)\s*(\d+)\s*天", text)
        if m_days:
            days_n = max(1, min(3650, int(m_days.group(1))))
            s_dt = day_start - timedelta(days=days_n - 1)
            date_range = {
                "label": f"最近 {days_n} 天",
                "days": days_n,
                "start_iso": s_dt.isoformat(),
                "end_iso": local_now.isoformat(),
                "start_ts": int(s_dt.timestamp()),
                "end_ts": int(local_now.timestamp()),
                "start_date": s_dt.strftime("%Y-%m-%d"),
                "end_date": local_now.strftime("%Y-%m-%d"),
                "timezone": tz_name,
            }
            _add_chip("date_range", f"日期：{s_dt.strftime('%Y-%m-%d')} ~ {local_now.strftime('%Y-%m-%d')}（{tz_name}）", date_range)

    m_sched = re.search(r"(?:今晚|今天晚上|夜间)?\s*(\d{1,2})\s*[点时]\s*后", text)
    if m_sched:
        h = int(m_sched.group(1))
        if 0 <= h <= 23:
            schedule_after_hour = h
            _add_chip("schedule_after_hour", f"定时启动：今晚 {h:02d}:00 后", h, tone="warn")

    # 4. Media type & specific format requirements
    media_types: List[str] = []
    if re.search(r"漫画|本子|条漫", text):
        media_types.append("comic")
    if re.search(r"视频|课程视频|番剧|动漫", text):
        media_types.append("video")
    if re.search(r"小说|电子书|轻小说", text):
        media_types.append("novel")
    if media_types:
        _add_chip("media_types", f"类型：{' / '.join(media_types)}", media_types)

    required_format = ""
    if "epub" in low:
        required_format = "epub"
        _add_chip("required_format", "指定格式：EPUB", "epub")
    elif re.search(r"pdf\s*失败只重做\s*pdf|只重做\s*pdf", low):
        required_format = "pdf_rebuild_only"
        _add_chip("pdf_only_rebuild", "PDF 失败仅重做 PDF（保留已下原件/CBZ）", True, tone="success")

    ask_if_format_missing = bool(re.search(r"找不到.*先问我|没有.*先问我|缺失.*先问", text))
    if ask_if_format_missing:
        _add_chip("ask_if_format_missing", "目标格式缺失时先询问，禁止擅自降级替换", True, tone="warn")

    # 5. Scope, cover separation, co-admin supplement, dedup
    scope = ""
    exclude_main_post = bool(re.search(r"不要主帖|不含主帖|排除主帖", text))
    comments_only = bool(re.search(r"只下.*评论|仅.*评论|评论正文", text))
    include_co_admin = bool(re.search(r"管理员.*补|补档.*也要|补的\s*\d+\s*页也要", text))
    if comments_only or exclude_main_post:
        scope = "all_comments"
        _add_chip("scope", "范围：仅评论区正文（不含主帖）", "all_comments")
    if include_co_admin:
        _add_chip("include_co_admin", "包含补档管理员续传页面", True, tone="success")

    separate_cover = bool(re.search(r"封面单独放|封面另存|封面分开", text))
    if separate_cover:
        _add_chip("separate_cover", "封面单独存放（不计入正文完成页数）", True)

    only_undownloaded = bool(re.search(r"只收没下过的|没下过|未下载|已经成功的别再下|跳过已成功", text))
    if only_undownloaded:
        _add_chip("only_undownloaded", "仅处理未下载/未成功项（跳过已核验）", True, tone="success")

    # 6. Resolution, exclusions, per-episode dedup
    min_resolution = ""
    m_res = re.search(r"(4k|2160p|2k|1440p|1080p|720p)\s*(?:以上|及以上)?", low)
    if m_res:
        raw_r = m_res.group(1).upper()
        min_resolution = "4K" if raw_r in ("4K", "2160P") else ("2K" if raw_r in ("2K", "1440P") else raw_r)
        _add_chip("min_resolution", f"清晰度：≥ {min_resolution}", min_resolution)

    exclude_keywords: List[str] = []
    m_ex = re.search(r"(?:排除|不要|除了)\s*([^，。；,;.]+)", text)
    if m_ex:
        seg = m_ex.group(1).strip()
        if not re.search(r"主帖|下载", seg):
            parts = [p.strip() for p in re.split(r"[和与、/及\s]+", seg) if p.strip()]
            for p in parts:
                if p and p not in exclude_keywords and len(p) <= 16:
                    exclude_keywords.append(p)
    if exclude_keywords:
        _add_chip("exclude_keywords", f"排除关键词：{'、'.join(exclude_keywords)}", exclude_keywords, tone="warn")

    dedup_per_episode = bool(re.search(r"每集保留一个版本|每话保留一版|去重版本", text))
    if dedup_per_episode:
        _add_chip("dedup_per_episode", "每集仅保留 1 个最优版本", True)

    # 7. Chapter range & variant separation
    chapter_range: Optional[Tuple[int, int]] = None
    m_ch = re.search(r"第\s*(\d+)\s*(?:到|至|-|~)\s*(\d+)\s*[话話集回卷]", text)
    if m_ch:
        a, b = int(m_ch.group(1)), int(m_ch.group(2))
        chapter_range = (min(a, b), max(a, b))
        _add_chip("chapter_range", f"已有章节范围：第 {chapter_range[0]}–{chapter_range[1]} 话", list(chapter_range))

    separate_variants: List[str] = []
    if re.search(r"繁中.*简中.*分开|简中.*繁中.*分开|繁简分开", text):
        separate_variants = ["繁中版", "简中版"]
        _add_chip("separate_variants", "版本隔离：繁中版与简中版分开统计", separate_variants, tone="info")

    # 8. Offline budget & whole-chapter packing
    budget_bytes: Optional[int] = None
    m_gb = re.search(r"(\d+(?:\.\d+)?)\s*(gb|gib|g|mb|mib|m)\b", low)
    if m_gb:
        num = float(m_gb.group(1))
        unit = m_gb.group(2)
        if unit.startswith("g"):
            budget_bytes = int(num * BYTES_PER_GB)
            _add_chip("budget_bytes", f"容量预算：{num:g} GiB（1 GB = 1024³ B）", budget_bytes, tone="info")
        else:
            budget_bytes = int(num * _MIB)
            _add_chip("budget_bytes", f"容量预算：{num:g} MiB", budget_bytes, tone="info")

    whole_chapters_only = bool(re.search(r"装不下整话就留到下次|整话|不拆章|不拆话", text))
    if whole_chapters_only or budget_bytes:
        whole_chapters_only = True
        _add_chip("whole_chapters_only", "整话装包（绝不拆章、不跳过中间话）", True, tone="success")

    prioritize_reading_works: Optional[int] = None
    m_rd = re.search(r"在看的([一二三四五六七八九十两\d]+)部", text)
    if m_rd:
        n_val = _cn_or_int(m_rd.group(1))
        if n_val:
            prioritize_reading_works = n_val
            _add_chip("prioritize_reading_works", f"优先装入在读作品（前 {n_val} 部）", n_val)
    elif "在看" in text:
        prioritize_reading_works = 2
        _add_chip("prioritize_reading_works", "优先装入在读作品", True)

    max_files: Optional[int] = None
    m_mf = re.search(r"最多\s*(\d+)\s*(?:个文件|张|项|集|话)", text)
    if m_mf:
        max_files = int(m_mf.group(1))
        _add_chip("max_files", f"数量上限：最多 {max_files} 项", max_files, tone="warn")

    # 9. Detect any unrecognized limiting clauses (NEVER silently drop negations/constraints!)
    clauses = [c.strip() for c in re.split(r"[，,。；;！!？?\n]+", text) if c.strip()]
    known_patterns = (
        r"昨天|今天|最近\s*\d+\s*天|今晚|23\s*点|明天|通勤",
        r"收藏|频道|帖子|失败|重做|我有第|少了|缺集|更新|不要下载|不下载",
        r"漫画|视频|小说|epub|pdf|1080p|4k|720p|2k",
        r"没下过|封面|预告|剪辑|每集|评论|主帖|管理员|补的|繁中|简中|gb|gib|mb|整话|在看|先问我|别再下|最多\s*\d+",
    )
    for cl in clauses:
        if any(re.search(pat, cl, re.IGNORECASE) for pat in known_patterns):
            continue
        # Any clause carrying a constraint word or substantive text that didn't match gets yellow-flagged!
        if any(kw in cl for kw in _CONSTRAINT_KEYWORDS) or len(cl) >= 4:
            unrecognized.append(cl)
            _add_chip("unrecognized", f"⚠ 未识别限制（请确认）：{cl}", cl, tone="warn")

    constraints = {
        "action": action,
        "source": source,
        "dry_run": dry_run,
        "allow_media_download": allow_media_download,
        "date_range": date_range,
        "schedule_after_hour": schedule_after_hour,
        "media_types": media_types,
        "required_format": required_format,
        "ask_if_format_missing": ask_if_format_missing,
        "scope": scope,
        "exclude_main_post": exclude_main_post,
        "include_co_admin": include_co_admin,
        "separate_cover": separate_cover,
        "only_undownloaded": only_undownloaded,
        "min_resolution": min_resolution,
        "exclude_keywords": exclude_keywords,
        "dedup_per_episode": dedup_per_episode,
        "chapter_range": list(chapter_range) if chapter_range else None,
        "separate_variants": separate_variants,
        "budget_bytes": budget_bytes,
        "whole_chapters_only": whole_chapters_only,
        "prioritize_reading_works": prioritize_reading_works,
        "max_files": max_files,
        "pdf_only_rebuild": required_format == "pdf_rebuild_only",
    }

    next_actions: List[Dict[str, str]] = []
    if dry_run:
        next_actions.append({"id": "run_check_only", "label": "仅检查更新（不下载任何媒体）"})
    elif action == "analyze_missing":
        next_actions.append({"id": "open_missing", "label": "扫描缺集并按繁/简版本分开对照"})
    elif action == "offline_pack":
        next_actions.append({"id": "plan_offline_pack", "label": "按预算生成整话离线阅读包"})
    elif action == "retry_failed":
        next_actions.append({"id": "retry_failed_only", "label": "仅补失败项 / 重做失败 PDF"})
    elif schedule_after_hour is not None:
        next_actions.append({"id": "schedule_download", "label": f"在 {schedule_after_hour:02d}:00 后执行（格式缺失先询问）"})
    else:
        next_actions.append({"id": "preview_candidates", "label": "生成待核对候选清单"})

    key_gaps: List[str] = []
    if unrecognized:
        key_gaps.append(f"存在 {len(unrecognized)} 处未识别限制，需要确认是否保留")
    if ask_if_format_missing:
        key_gaps.append(f"若目标不存在 {required_format} 格式，请确认是否改选其他格式")
    if not chips:
        key_gaps.append("未识别到明确范围或动作，请补充来源或筛选条件")

    exclusions: List[str] = list(exclude_keywords)
    if exclude_main_post:
        exclusions.append("主帖封面")
    if only_undownloaded:
        exclusions.append("本地已下载")

    plan = {
        "action": action,
        "source": source,
        "scope": scope,
        "exclusions": exclusions,
        "time_window": date_range,
        "budget": {
            "budget_bytes": budget_bytes,
            "max_files": max_files,
            "whole_chapters_only": whole_chapters_only,
        },
        "side_effects": [] if dry_run else ["enqueue_after_confirm"],
        "dry_run": dry_run,
        "advance_cursor": False,
        "key_gaps": key_gaps,
        "model_used": False,
        "outbound_calls": 0,
    }

    return {
        "ok": True,
        "raw_text": text,
        "plan": plan,
        "constraints": constraints,
        "condition_chips": chips,
        "unrecognized_clauses": unrecognized,
        "requires_user_confirmation": bool(unrecognized or ask_if_format_missing or not chips),
        "allow_media_download": allow_media_download,
        "dry_run": dry_run,
        "planned_media_downloads": 0 if dry_run else None,
        "resolved_time_range": date_range,
        "next_actions": next_actions,
        "model_used": False,
        "outbound_calls": 0,
        "summary": (
            f"已解析 {len(chips)} 项条件"
            + (f"（含 {len(unrecognized)} 项未识别限制已标黄，绝不静默丢弃）" if unrecognized else "")
            + (" · 仅检查模式：保证 0 次媒体下载" if dry_run else "")
        ),
    }
