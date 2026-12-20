from __future__ import annotations

import re
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


VALID_DOWNLOAD_SCOPES: Tuple[str, ...] = (
    "single_message",
    "message_album",
    "main_post",
    "single_comment",
    "all_comments",
    "by_sender",
    "post_and_comments",
    "custom_files",
)

SCOPE_LABELS: Dict[str, str] = {
    "single_message": "仅下载当前消息",
    "message_album": "下载当前消息所属的整组相册",
    "main_post": "仅下载主帖",
    "single_comment": "仅下载指定评论",
    "all_comments": "下载全部评论区资源",
    "by_sender": "仅下载指定发布者的资源",
    "post_and_comments": "主帖 + 评论区",
    "custom_files": "自定义选择文件",
}

GROUP_META: Dict[str, Tuple[str, int]] = {
    "main_comic": ("正文漫画", 10),
    "main_video": ("正文视频 / 动漫", 15),
    "main_novel": ("小说 / 电子书", 20),
    "comment_supplement": ("评论区补充", 25),
    "telegraph": ("外链图集 (Telegraph / Teletype)", 30),
    "cover": ("封面图片", 40),
    "other_users": ("其他用户图片", 50),
    "promo_video": ("推广视频", 60),
    "suspected_ad": ("疑似广告 / 推广内容", 65),
    "archive": ("压缩文件 / PDF", 70),
    "other": ("其他文件", 80),
}

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}

_RANGE_CHAP_RE = re.compile(
    r"(?:第\s*0*(\d+(?:\.\d+)?)\s*[-~～至到]\s*0*(\d+(?:\.\d+)?)\s*(?:话|話|回|章|集|卷|册|冊)|"
    r"(?:Ch(?:apter)?|Ep(?:isode)?|Vol(?:ume)?)\.?\s*0*(\d+(?:\.\d+)?)\s*[-~～]\s*0*(\d+(?:\.\d+)?))",
    re.IGNORECASE,
)
_SINGLE_CHAP_RE = re.compile(
    r"(?:第\s*0*(\d+(?:\.\d+)?)\s*(?:话|話|回|章|集|册|冊)|"
    r"(?:Ch(?:apter)?|Ep(?:isode)?)\.?\s*0*(\d+(?:\.\d+)?)|"
    r"(?:\[|\(|【|\s)E?P?0*(\d{1,4})(?:\]|\)|】)\s*(?:话|話|集)?)",
    re.IGNORECASE,
)
_CN_CHAP_RE = re.compile(r"第\s*([一二两三四五六七八九十百零〇]{1,6})\s*(?:话|話|回|章|集|册|冊)")
_VOL_RE = re.compile(r"(?:第\s*0*(\d+)\s*卷|Vol(?:ume)?\.?\s*0*(\d+))", re.IGNORECASE)
_PART_RE = re.compile(r"(上册|中册|下册|前篇|中篇|后篇|後篇|上篇|下篇|(?<=[\s【\[\(（])(?:上|中|下)(?=[\s】\]\)）]|$))")
_EXTRA_RE = re.compile(r"(?:番外|外传|外傳|特典|后日谈|後日談|SP\b|OVA\b|OAD\b|Extra\b|Bonus\b)", re.IGNORECASE)

_SERIES_STRIP_RE = re.compile(
    r"(?:第\s*\d+(?:\.\d+)?(?:\s*[-~～至到]\s*\d+(?:\.\d+)?)?\s*(?:话|話|回|章|集|卷|册|冊)|"
    r"第\s*[一二两三四五六七八九十百零〇]{1,6}\s*(?:话|話|回|章|集|卷|册|冊)|"
    r"(?:Ch(?:apter)?|Ep(?:isode)?|Vol(?:ume)?)\.?\s*\d+(?:\.\d+)?(?:\s*[-~～]\s*\d+(?:\.\d+)?)?|"
    r"全\s*\d+\s*(?:话|話|集|卷|册|章)|完结|全集|合集|更新至.*$|"
    r"[\[\(【（][^\]\)】）]{0,30}(?:汉化|翻译|翻訳|全彩|无修|高清|1080p|4k|720p|生肉|熟肉|合集|完结)[^\]\)】）]*[\]\)】）])",
    re.IGNORECASE,
)

_AD_KEYWORDS: Tuple[str, ...] = (
    "加群", "进群", "导航", "防走丢", "防失联", "备用频道", "备用群", "赞助",
    "推广", "广告", "商务合作", "二维码", "扫码", "福利群", "吃瓜群", "招代理",
    "置顶公告", "官方频道", "点击进入", "长按识别", "关注频道", "引流",
    "sponsor", "promo", "advert", "qrcode", "joinchat", "t.me/+",
)

_RES_TAG_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:2160p|4k|uhd)\b", re.IGNORECASE), "4K"),
    (re.compile(r"\b(?:1440p|2k|qhd)\b", re.IGNORECASE), "2K"),
    (re.compile(r"\b(?:1080p|fhd|bdrip)\b", re.IGNORECASE), "1080P"),
    (re.compile(r"\b(?:720p|hd)\b", re.IGNORECASE), "720P"),
    (re.compile(r"\b(?:480p|360p|sd)\b", re.IGNORECASE), "480P"),
)

_RES_RANK: Dict[str, int] = {
    "4K": 500,
    "2K": 400,
    "1080P": 300,
    "720P": 200,
    "480P": 100,
    "原图": 350,
    "高清图": 250,
    "压缩图": 150,
    "标清": 80,
    "": 0,
}


def _parse_cn_int(token: str) -> Optional[int]:
    s = (token or "").strip()
    if not s:
        return None
    if s in _CN_DIGITS:
        return _CN_DIGITS[s]
    total = 0
    cur = 0
    for ch in s:
        if ch in _CN_DIGITS:
            cur = _CN_DIGITS[ch]
        elif ch == "十":
            total += (cur if cur > 0 else 1) * 10
            cur = 0
        elif ch == "百":
            total += (cur if cur > 0 else 1) * 100
            cur = 0
        else:
            return None
    total += cur
    return total if total > 0 else None


@dataclass
class ChapterInfo:
    series_name: str
    chapters: List[float] = field(default_factory=list)
    chapter_start: Optional[float] = None
    chapter_end: Optional[float] = None
    volume: Optional[int] = None
    part_label: str = ""
    is_extra: bool = False
    label: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "series_name": self.series_name,
            "chapters": list(self.chapters),
            "chapter_start": self.chapter_start,
            "chapter_end": self.chapter_end,
            "volume": self.volume,
            "part_label": self.part_label,
            "is_extra": self.is_extra,
            "label": self.label,
        }


def parse_chapter_info(title: str, fallback_series: str = "") -> ChapterInfo:
    """Extract normalized series name and chapter/episode numbers from a resource title."""
    raw = (title or "").strip()
    chapters: List[float] = []
    chap_start: Optional[float] = None
    chap_end: Optional[float] = None

    m_range = _RANGE_CHAP_RE.search(raw)
    if m_range:
        a = float(m_range.group(1) or m_range.group(3))
        b = float(m_range.group(2) or m_range.group(4))
        lo, hi = (a, b) if a <= b else (b, a)
        chap_start, chap_end = lo, hi
        if lo.is_integer() and hi.is_integer() and (int(hi) - int(lo)) <= 300:
            chapters = [float(i) for i in range(int(lo), int(hi) + 1)]
        else:
            chapters = [lo, hi] if lo != hi else [lo]
    else:
        m_single = _SINGLE_CHAP_RE.search(raw)
        if m_single:
            val_str = m_single.group(1) or m_single.group(2) or m_single.group(3)
            if val_str:
                val = float(val_str)
                chap_start = chap_end = val
                chapters = [val]
        else:
            m_cn = _CN_CHAP_RE.search(raw)
            if m_cn:
                cn_val = _parse_cn_int(m_cn.group(1))
                if cn_val is not None:
                    chap_start = chap_end = float(cn_val)
                    chapters = [float(cn_val)]

    volume: Optional[int] = None
    m_vol = _VOL_RE.search(raw)
    if m_vol:
        v_str = m_vol.group(1) or m_vol.group(2)
        if v_str and v_str.isdigit():
            volume = int(v_str)

    m_part = _PART_RE.search(raw)
    part_label = m_part.group(1) if m_part else ""
    is_extra = bool(_EXTRA_RE.search(raw))

    cleaned_series = _SERIES_STRIP_RE.sub(" ", raw)
    cleaned_series = re.sub(r"[\[\(【（]\s*[\]\)】）]", " ", cleaned_series)
    cleaned_series = re.sub(r"[\-_|:：/\\]+$", "", cleaned_series)
    cleaned_series = re.sub(r"\s+", " ", cleaned_series).strip(" -_|:：·•")
    series = cleaned_series or fallback_series or raw

    def _fmt_num(x: float) -> str:
        return f"{int(x):02d}" if x.is_integer() else str(x)

    label = ""
    if chap_start is not None and chap_end is not None:
        if chap_start == chap_end:
            label = f"第{_fmt_num(chap_start)}话"
        else:
            label = f"第{_fmt_num(chap_start)}-{_fmt_num(chap_end)}话"
    elif volume is not None:
        label = f"第{volume:02d}卷"
    elif part_label:
        label = part_label
    elif is_extra:
        label = "番外/特典"

    return ChapterInfo(
        series_name=series,
        chapters=chapters,
        chapter_start=chap_start,
        chapter_end=chap_end,
        volume=volume,
        part_label=part_label,
        is_extra=is_extra,
        label=label,
    )


def classify_resolution(
    *,
    kind: str,
    width: int = 0,
    height: int = 0,
    filename: str = "",
    caption: str = "",
    is_original_doc: bool = False,
) -> Tuple[str, int]:
    """Return `(resolution_label, rank)` for sorting/filtering."""
    w = max(0, int(width or 0))
    h = max(0, int(height or 0))
    long_side = max(w, h)
    short_side = min(w, h) if (w and h) else long_side

    if kind == "video":
        if long_side >= 3600 or short_side >= 2000:
            return "4K", _RES_RANK["4K"]
        if long_side >= 2400 or short_side >= 1350:
            return "2K", _RES_RANK["2K"]
        if long_side >= 1800 or short_side >= 1000:
            return "1080P", _RES_RANK["1080P"]
        if long_side >= 1200 or short_side >= 680:
            return "720P", _RES_RANK["720P"]
        if long_side >= 700 or short_side >= 420:
            return "480P", _RES_RANK["480P"]
        text = f"{filename} {caption}"
        for rx, lbl in _RES_TAG_PATTERNS:
            if rx.search(text):
                return lbl, _RES_RANK.get(lbl, 0)
        return ("标清", _RES_RANK["标清"]) if (w or h) else ("", 0)

    if kind == "image":
        if is_original_doc:
            return "原图", _RES_RANK["原图"]
        if long_side >= 1600:
            return "高清图", _RES_RANK["高清图"]
        if w or h:
            return "压缩图", _RES_RANK["压缩图"]
        return "", 0

    return "", 0


class ChannelMediaStatsStore:
    """SQLite tracker for recurring channel media_keys (high-precision channel ad/QR fingerprinting)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS channel_media_occurrences (
                        chat_key TEXT NOT NULL,
                        media_key TEXT NOT NULL,
                        post_id INTEGER NOT NULL,
                        first_seen REAL NOT NULL,
                        PRIMARY KEY (chat_key, media_key, post_id)
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_cmo_chat_media "
                    "ON channel_media_occurrences (chat_key, media_key)"
                )
                conn.commit()
            finally:
                conn.close()

    def record_and_count(
        self,
        chat_key: str,
        post_id: int,
        media_keys: Sequence[str],
    ) -> Dict[str, int]:
        """Record `(chat_key, media_key, post_id)` sightings and return distinct post counts per media_key."""
        clean_chat = (chat_key or "").strip().lstrip("@").lower()
        clean_keys = sorted({str(k).strip() for k in media_keys if str(k or "").strip()})
        if not clean_chat or not post_id or not clean_keys:
            return {}
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.executemany(
                    "INSERT OR IGNORE INTO channel_media_occurrences (chat_key, media_key, post_id, first_seen) "
                    "VALUES (?, ?, ?, ?)",
                    [(clean_chat, mk, int(post_id), now) for mk in clean_keys],
                )
                counts: Dict[str, int] = {}
                for start in range(0, len(clean_keys), 400):
                    batch = clean_keys[start : start + 400]
                    slots = ",".join("?" for _ in batch)
                    rows = conn.execute(
                        f"SELECT media_key, COUNT(DISTINCT post_id) AS cnt "
                        f"FROM channel_media_occurrences "
                        f"WHERE chat_key = ? AND media_key IN ({slots}) "
                        f"GROUP BY media_key",
                        [clean_chat, *batch],
                    ).fetchall()
                    for row in rows:
                        counts[str(row["media_key"])] = int(row["cnt"] or 0)
                conn.commit()
                return counts
            finally:
                conn.close()


def identify_main_uploaders(items: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Identify primary uploader and co-uploaders among comment-section items."""
    comment_items = [it for it in items if it.get("origin") == "comment" and it.get("kind") != "other"]
    if not comment_items:
        return {
            "primary_uploader": None,
            "co_uploaders": [],
            "sender_stats": [],
        }

    by_sender: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for it in comment_items:
        sk = str(it.get("sender_key") or "unknown")
        by_sender[sk].append(it)

    total = len(comment_items)
    scored: List[Tuple[float, str, Dict[str, Any]]] = []
    for sk, sitems in by_sender.items():
        cnt = len(sitems)
        ratio = cnt / max(total, 1)
        albums = len({it.get("grouped_id") for it in sitems if it.get("grouped_id")})
        # Channel anonymous identity or high multi-album volume gets a clear boost
        bonus = 3.0 if sk == "anon_channel" or sk.startswith("channel:") else 0.0
        score = cnt * 1.0 + albums * 1.5 + bonus
        label = str(sitems[0].get("sender_label") or sk)
        size_sum = sum(int(it.get("size_bytes") or 0) for it in sitems)
        scored.append(
            (
                score,
                sk,
                {
                    "sender_key": sk,
                    "sender_label": label,
                    "count": cnt,
                    "ratio": round(ratio, 3),
                    "album_count": albums,
                    "size_bytes": size_sum,
                    "is_primary": False,
                    "is_co_uploader": False,
                },
            )
        )

    scored.sort(key=lambda x: (-x[0], -x[2]["count"], x[1]))
    primary_key = scored[0][1]
    scored[0][2]["is_primary"] = True

    co_uploaders: List[str] = []
    for _, sk, info in scored[1:]:
        if info["count"] >= 10 or (info["count"] >= 5 and info["ratio"] >= 0.12):
            info["is_co_uploader"] = True
            co_uploaders.append(sk)

    return {
        "primary_uploader": primary_key,
        "co_uploaders": co_uploaders,
        "sender_stats": [info for _, _, info in scored],
    }


def detect_ad_signals(
    item: Dict[str, Any],
    *,
    channel_repeat_count: int = 0,
    is_main_uploader: bool = True,
    primary_media_kind: str = "image",
) -> Tuple[bool, List[str], str]:
    """Return `(suspected_ad, reasons, confidence)` — recommends/marks only, never deletes."""
    reasons: List[str] = []
    confidence = "low"

    # 1. Cross-post repeated media_key in the same channel (almost certainly ad banner / QR / intro)
    if channel_repeat_count >= 3:
        reasons.append(f"该文件已在同频道 {channel_repeat_count} 个不同帖子中重复出现（疑似频道固定广告/二维码）")
        confidence = "high"

    # 2. Keyword match in caption or filename
    haystack = f"{item.get('filename') or ''} {item.get('caption') or ''}".lower()
    matched_kw = [kw for kw in _AD_KEYWORDS if kw in haystack]
    if matched_kw:
        reasons.append(f"文案/文件名含推广词：{', '.join(matched_kw[:3])}")
        if confidence != "high":
            confidence = "medium"

    kind = str(item.get("kind") or "")
    size_bytes = int(item.get("size_bytes") or 0)
    size_known = bool(item.get("size_known", False))
    width = int(item.get("width") or 0)
    height = int(item.get("height") or 0)
    duration = int(item.get("duration_sec") or 0)

    # 3. Very tiny standalone image in comments (typical QR / reaction / icon)
    if kind == "image" and item.get("origin") == "comment":
        if size_known and 0 < size_bytes < 18 * 1024 and not (width >= 600 and height >= 600):
            reasons.append(f"图片体积过小（{max(1, size_bytes // 1024)} KB，疑似二维码或小广告）")
        elif width > 0 and height > 0 and max(width, height) < 280:
            reasons.append(f"图片分辨率过低（{width}×{height}）")

    # 4. Short promo video mixed into a comic thread or uploaded by non-main user
    if kind == "video":
        if primary_media_kind == "image" and duration > 0 and duration <= 60:
            reasons.append(f"漫画贴中混入短视频（{duration} 秒，疑似推广视频）")
            if confidence == "low":
                confidence = "medium"
        elif not is_main_uploader and duration > 0 and duration <= 45:
            reasons.append(f"非主发布者上传的短视频（{duration} 秒）")

    return bool(reasons), reasons, (confidence if reasons else "")


def classify_item_group(
    item: Dict[str, Any],
    *,
    primary_uploader: Optional[str],
    co_uploaders: Sequence[str],
    has_comment_content: bool,
) -> str:
    """Assign each inspected resource item to a clear semantic UI group."""
    kind = str(item.get("kind") or "other")
    origin = str(item.get("origin") or "comment")
    sender = str(item.get("sender_key") or "")
    suspected_ad = bool(item.get("suspected_ad"))

    if kind == "telegraph":
        return "telegraph"
    if kind == "archive":
        return "archive"
    if suspected_ad:
        return "promo_video" if kind == "video" else "suspected_ad"

    if origin == "main_post":
        if kind == "image":
            return "cover" if has_comment_content else "main_comic"
        if kind == "video":
            return "main_video"
        if kind == "novel":
            return "main_novel"
        return "other"

    # Comment-section item
    if kind == "video":
        if primary_uploader and sender != primary_uploader and sender not in co_uploaders:
            return "promo_video"
        return "main_video"
    if kind == "novel":
        return "main_novel"
    if kind == "image":
        if primary_uploader and sender == primary_uploader:
            return "main_comic"
        if sender in co_uploaders:
            return "comment_supplement"
        if primary_uploader:
            return "other_users"
        return "main_comic"
    return "other"


def annotate_and_group_items(
    items: List[Dict[str, Any]],
    *,
    channel_repeat_counts: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """Run all smart annotations (uploaders, ad flags, duplicates, groups, comment clusters) in place."""
    repeat_map = channel_repeat_counts or {}
    uploader_info = identify_main_uploaders(items)
    primary_uploader = uploader_info["primary_uploader"]
    co_uploaders = list(uploader_info["co_uploaders"])
    co_set = set(co_uploaders)

    comment_media_kinds = Counter(
        str(it.get("kind") or "")
        for it in items
        if it.get("origin") == "comment" and it.get("kind") in ("image", "video", "novel", "archive")
    )
    has_comment_content = bool(comment_media_kinds)
    primary_media_kind = comment_media_kinds.most_common(1)[0][0] if comment_media_kinds else "image"

    # Mark cover-vs-comment duplicate media_keys (same Telegram Photo/Document ID)
    comment_media_keys = {
        str(it.get("media_key") or "")
        for it in items
        if it.get("origin") == "comment" and it.get("media_key")
    }
    seen_media_keys: Set[str] = set()

    for it in items:
        sender = str(it.get("sender_key") or "")
        is_main_up = bool(
            it.get("origin") == "main_post"
            or (primary_uploader and sender == primary_uploader)
            or sender in co_set
            or not primary_uploader
        )
        it["is_main_uploader"] = is_main_up

        mk = str(it.get("media_key") or "")
        rep_cnt = int(repeat_map.get(mk, 0)) if mk else 0
        suspected_ad, ad_reasons, ad_conf = detect_ad_signals(
            it,
            channel_repeat_count=rep_cnt,
            is_main_uploader=is_main_up,
            primary_media_kind=primary_media_kind,
        )
        it["suspected_ad"] = suspected_ad
        it["ad_reasons"] = ad_reasons
        it["ad_confidence"] = ad_conf
        it["channel_repeat_count"] = rep_cnt

        # Intra-post duplicate check
        dup_in_post = False
        if mk:
            if it.get("origin") == "main_post" and mk in comment_media_keys:
                dup_in_post = True
            elif mk in seen_media_keys:
                dup_in_post = True
            seen_media_keys.add(mk)
        it["duplicate_in_post"] = dup_in_post

        group_key = classify_item_group(
            it,
            primary_uploader=primary_uploader,
            co_uploaders=co_uploaders,
            has_comment_content=has_comment_content,
        )
        it["group_key"] = group_key
        it["group_label"] = GROUP_META.get(group_key, ("其他文件", 99))[0]

    # Build summary groups
    grouped_map: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for it in items:
        grouped_map[str(it["group_key"])].append(it)

    groups: List[Dict[str, Any]] = []
    for gkey, gitems in grouped_map.items():
        label, order = GROUP_META.get(gkey, ("其他文件", 99))
        known_bytes = sum(int(x.get("size_bytes") or 0) for x in gitems if x.get("size_known"))
        unknown_cnt = sum(1 for x in gitems if not x.get("size_known"))
        already_cnt = sum(1 for x in gitems if x.get("already_downloaded"))
        ad_cnt = sum(1 for x in gitems if x.get("suspected_ad"))
        groups.append(
            {
                "key": gkey,
                "label": label,
                "order": order,
                "count": len(gitems),
                "size_bytes": known_bytes,
                "unknown_size_count": unknown_cnt,
                "already_downloaded_count": already_cnt,
                "suspected_ad_count": ad_cnt,
                "item_ids": [str(x["item_id"]) for x in gitems],
            }
        )
    groups.sort(key=lambda g: (g["order"], g["key"]))

    # Build comment-section clusters by (sender, grouped_id or 3-min burst)
    comment_clusters: List[Dict[str, Any]] = []
    c_items = sorted(
        [it for it in items if it.get("origin") == "comment"],
        key=lambda x: (int(x.get("msg_id") or 0), int(x.get("date") or 0)),
    )
    cluster_buf: List[Dict[str, Any]] = []

    def _flush_cluster(buf: List[Dict[str, Any]]) -> None:
        if not buf:
            return
        first = buf[0]
        gid = str(first.get("grouped_id") or "")
        cid = f"album:{gid}" if gid else f"burst:{first.get('sender_key')}:{first.get('msg_id')}"
        known_b = sum(int(x.get("size_bytes") or 0) for x in buf if x.get("size_known"))
        comment_clusters.append(
            {
                "cluster_id": cid,
                "sender_key": str(first.get("sender_key") or ""),
                "sender_label": str(first.get("sender_label") or ""),
                "is_main_uploader": bool(first.get("is_main_uploader")),
                "grouped_id": gid,
                "is_album": bool(gid and len(buf) > 1),
                "start_msg_id": int(buf[0].get("msg_id") or 0),
                "end_msg_id": int(buf[-1].get("msg_id") or 0),
                "date": int(first.get("date") or 0),
                "count": len(buf),
                "size_bytes": known_b,
                "item_ids": [str(x["item_id"]) for x in buf],
                "sample_thumb": next((str(x.get("thumb_url") or "") for x in buf if x.get("thumb_url")), ""),
                "suspected_ad_count": sum(1 for x in buf if x.get("suspected_ad")),
            }
        )

    for it in c_items:
        if not cluster_buf:
            cluster_buf.append(it)
            continue
        prev = cluster_buf[-1]
        same_album = bool(it.get("grouped_id") and it.get("grouped_id") == prev.get("grouped_id"))
        same_sender_burst = (
            not it.get("grouped_id")
            and not prev.get("grouped_id")
            and it.get("sender_key") == prev.get("sender_key")
            and abs(int(it.get("date") or 0) - int(prev.get("date") or 0)) <= 180
        )
        if same_album or same_sender_burst:
            cluster_buf.append(it)
        else:
            _flush_cluster(cluster_buf)
            cluster_buf = [it]
    _flush_cluster(cluster_buf)

    return {
        "uploader_info": uploader_info,
        "groups": groups,
        "comment_clusters": comment_clusters,
    }


def compute_scope_selection(
    items: Sequence[Dict[str, Any]],
    *,
    scope: str,
    target_post_id: int = 0,
    target_comment_id: Optional[int] = None,
    selected_senders: Optional[Sequence[str]] = None,
    custom_item_ids: Optional[Sequence[str]] = None,
    include_downloaded: bool = False,
    include_duplicates: bool = False,
    include_suspected_ads: bool = False,
    include_cover_with_comments: bool = False,
    include_external_articles: bool = False,
    strict: bool = False,
) -> Dict[str, Any]:
    """Compute selected item IDs under any of the 8 download scopes while enforcing Safety Guards #3 and #4."""
    if strict and scope not in VALID_DOWNLOAD_SCOPES:
        raise ValueError(f"不支持的下载范围：{scope}")
    eff_scope = scope if scope in VALID_DOWNLOAD_SCOPES else "post_and_comments"
    item_by_id = {str(it["item_id"]): it for it in items}

    def _eligible(it: Dict[str, Any], *, strict_explicit: bool = False) -> bool:
        if not include_downloaded and it.get("already_downloaded"):
            return False
        if not include_duplicates and it.get("duplicate_in_post"):
            return False
        if not strict_explicit and not include_suspected_ads and it.get("suspected_ad"):
            return False
        return True

    selected_ids: List[str] = []
    scope_note = ""

    if eff_scope == "custom_files" and custom_item_ids is not None:
        seen: Set[str] = set()
        for iid in custom_item_ids:
            sid = str(iid)
            if sid in item_by_id and sid not in seen:
                seen.add(sid)
                selected_ids.append(sid)
        scope_note = "已按手动勾选的精确文件列表锁定"

    elif eff_scope == "single_comment":
        cid = int(target_comment_id or 0)
        for it in items:
            if it.get("origin") == "comment" and int(it.get("msg_id") or 0) == cid:
                if _eligible(it, strict_explicit=True):
                    selected_ids.append(str(it["item_id"]))
        scope_note = f"仅下载指定评论 #{cid}（未自动扩大到相册或其他评论）" if cid else "未指定具体评论编号"

    elif eff_scope == "single_message":
        target_mid = int(target_comment_id or target_post_id or 0)
        target_origin = "comment" if target_comment_id else "main_post"
        for it in items:
            if it.get("origin") == target_origin and int(it.get("msg_id") or 0) == target_mid:
                if _eligible(it, strict_explicit=True):
                    selected_ids.append(str(it["item_id"]))
        scope_note = f"仅下载当前消息 #{target_mid}（不自动扩展整组相册或评论区）"

    elif eff_scope == "message_album":
        target_mid = int(target_comment_id or target_post_id or 0)
        target_origin = "comment" if target_comment_id else "main_post"
        anchor = next(
            (it for it in items if it.get("origin") == target_origin and int(it.get("msg_id") or 0) == target_mid),
            None,
        )
        if anchor is not None:
            gid = str(anchor.get("grouped_id") or "")
            for it in items:
                if it.get("origin") != target_origin:
                    continue
                if (gid and str(it.get("grouped_id") or "") == gid) or int(it.get("msg_id") or 0) == target_mid:
                    if _eligible(it, strict_explicit=True):
                        selected_ids.append(str(it["item_id"]))
            scope_note = f"已选中消息 #{target_mid} 所属相册（共 {len(selected_ids)} 项）"
        else:
            scope_note = "未定位到目标消息"

    elif eff_scope == "main_post":
        for it in items:
            if it.get("origin") == "main_post" and _eligible(it):
                selected_ids.append(str(it["item_id"]))
            elif (
                it.get("origin") == "telegraph"
                and str(it.get("parent_origin") or "main_post") == "main_post"
                and include_external_articles
                and _eligible(it)
            ):
                selected_ids.append(str(it["item_id"]))
        scope_note = "仅下载主帖资源（不包含评论区及评论内提到的文章链接）"

    elif eff_scope == "all_comments":
        for it in items:
            if it.get("origin") == "comment" and _eligible(it):
                selected_ids.append(str(it["item_id"]))
        scope_note = "已选中全部评论区推荐资源（默认排除疑似广告与已下载项）"

    elif eff_scope == "by_sender":
        wanted = {str(s) for s in (selected_senders or []) if str(s or "").strip()}
        if not wanted:
            wanted = {
                str(it.get("sender_key") or "")
                for it in items
                if it.get("origin") == "comment" and it.get("is_main_uploader")
            }
        for it in items:
            if it.get("origin") == "comment" and str(it.get("sender_key") or "") in wanted and _eligible(it):
                selected_ids.append(str(it["item_id"]))
        scope_note = f"仅下载指定发布者的资源（{len(wanted)} 位发布者）"

    else:  # post_and_comments (recommended default for full channel posts)
        has_comment_payload = any(
            it.get("origin") == "comment" and it.get("group_key") in ("main_comic", "comment_supplement", "main_video", "main_novel")
            for it in items
        )
        has_any_non_article_media = any(it.get("origin") != "telegraph" for it in items)
        for it in items:
            gkey = str(it.get("group_key") or "")
            if gkey in ("other_users", "promo_video", "suspected_ad"):
                continue
            if it.get("origin") == "telegraph" and has_any_non_article_media and not include_external_articles:
                # External Telegraph/Teletype articles must be explicitly selected by user when preview media exists
                continue
            if gkey == "cover" and has_comment_payload and not include_cover_with_comments:
                continue
            if gkey == "archive" and has_comment_payload:
                continue
            if _eligible(it):
                selected_ids.append(str(it["item_id"]))
        # Fallback: if everything was filtered as cover/archive, select non-ad main_post items (never silently pull articles if media exists)
        if not selected_ids:
            for it in items:
                if it.get("origin") == "telegraph" and has_any_non_article_media and not include_external_articles:
                    continue
                if it.get("group_key") in ("cover", "archive", "telegraph", "main_comic", "main_video", "main_novel"):
                    if _eligible(it):
                        selected_ids.append(str(it["item_id"]))
        scope_note = "推荐选择：正文与主发布者评论区补充（已自动避开路人图、疑似推广与已下载项；外链文章需显式勾选）"

    selected_set = set(selected_ids)
    selected_items = [it for it in items if str(it["item_id"]) in selected_set]
    known_bytes = sum(int(it.get("size_bytes") or 0) for it in selected_items if it.get("size_known"))
    unknown_count = sum(1 for it in selected_items if not it.get("size_known"))

    return {
        "scope": eff_scope,
        "scope_label": SCOPE_LABELS.get(eff_scope, eff_scope),
        "scope_note": scope_note,
        "selected_item_ids": selected_ids,
        "selected_count": len(selected_ids),
        "selected_bytes": known_bytes,
        "unknown_size_count": unknown_count,
    }


def reconcile_manifest_delivery(
    locked_items: Sequence[Dict[str, Any]],
    *,
    verified_new_ids: Sequence[str] = (),
    verified_reused_ids: Sequence[str] = (),
    corrupt_reasons: Optional[Dict[str, str]] = None,
    extra_files_count: int = 0,
) -> Dict[str, Any]:
    """Reconcile delivery strictly per locked logical slot (`unmet = locked - verified_new - verified_reused`).

    Raw file count or duplicate files can NEVER mask a missing/corrupt logical page (e.g. Page 73).
    """
    new_set = {str(x) for x in verified_new_ids if str(x)}
    reused_set = {str(x) for x in verified_reused_ids if str(x)}
    reasons = dict(corrupt_reasons or {})

    body_total = 0
    body_verified = 0
    cover_total = 0
    cover_verified = 0
    verified_new_slots: List[int] = []
    reused_slots: List[int] = []
    missing_items: List[Dict[str, Any]] = []
    missing_slots: List[int] = []
    slot_states: List[Dict[str, Any]] = []

    body_idx = 0
    for pos, item in enumerate(locked_items, 1):
        iid = str(item.get("item_id") or f"slot:{pos}")
        is_cover = bool(item.get("is_cover"))
        if not is_cover:
            body_idx += 1
            logical_page = int(item.get("slot_index") or body_idx)
            body_total += 1
        else:
            logical_page = 0
            cover_total += 1

        if iid in new_set:
            st = "verified"
            verified_new_slots.append(logical_page or pos)
            if is_cover:
                cover_verified += 1
            else:
                body_verified += 1
        elif iid in reused_set:
            st = "reused"
            reused_slots.append(logical_page or pos)
            if is_cover:
                cover_verified += 1
            else:
                body_verified += 1
        else:
            st = "missing"
            missing_slots.append(logical_page or pos)
            missing_items.append(
                {
                    **dict(item),
                    "slot_index": logical_page or pos,
                    "failure_reason": reasons.get(iid) or "文件未通过校验或下载缺失",
                }
            )
        slot_states.append(
            {
                "position": pos,
                "slot_index": logical_page,
                "item_id": iid,
                "is_cover": is_cover,
                "status": st,
                "filename": str(item.get("filename") or ""),
                "reason": reasons.get(iid, "") if st == "missing" else "",
            }
        )

    expected_total = len(locked_items)
    verified_total = expected_total - len(missing_items)
    complete = len(missing_items) == 0 and expected_total > 0

    if complete:
        if body_total > 0:
            summary = (
                f"正文 {body_verified} 页已核验"
                + (f"，复用 {len(reused_slots)} 页，新下 {len(verified_new_slots)} 页" if reused_slots else "")
                + (f"；另核验封面 {cover_verified} 张" if cover_verified else "")
                + "。"
            )
        else:
            summary = f"已核验 {verified_total}/{expected_total} 个所选文件。"
    else:
        if len(missing_slots) == 1:
            p_no = missing_slots[0]
            summary = f"已核验 {verified_total}/{expected_total} 项。第 {p_no} 页缺失或损坏，其余文件已保留。"
        else:
            preview_nums = "、".join(str(x) for x in missing_slots[:6])
            more = f" 等 {len(missing_slots)} 项" if len(missing_slots) > 6 else ""
            summary = f"已核验 {verified_total}/{expected_total} 项。缺失/损坏位置：第 {preview_nums}{more}，其余文件已保留。"

    return {
        "complete": complete,
        "expected_total": expected_total,
        "verified_total": verified_total,
        "verified_new_count": len(verified_new_slots),
        "reused_count": len(reused_slots),
        "missing_count": len(missing_items),
        "missing_slots": missing_slots,
        "missing_items": missing_items,
        "body_total": body_total,
        "body_verified": body_verified,
        "cover_total": cover_total,
        "cover_verified": cover_verified,
        "extra_unmatched_count": max(0, int(extra_files_count or 0)),
        "slot_states": slot_states,
        "summary": summary,
    }


def build_confirmation_summary(
    items: Sequence[Dict[str, Any]],
    selected_item_ids: Sequence[str],
    *,
    scope: str = "",
    include_cover: bool = False,
) -> Dict[str, Any]:
    """Build transparent confirmation card totals separating body, reused, new-to-fetch, covers, bytes & unknown count."""
    selected_set = {str(x) for x in selected_item_ids if str(x or "").strip()}
    has_comment_payload = any(
        it.get("origin") == "comment"
        and str(it.get("group_key") or "") in ("main_comic", "comment_supplement", "main_video", "main_novel")
        for it in items
    )

    def _is_cover_item(it: Dict[str, Any]) -> bool:
        kind = str(it.get("kind") or "image")
        if kind != "image":
            return False
        if str(it.get("group_key") or "") == "cover":
            return True
        return str(it.get("origin") or "") == "main_post" and has_comment_payload

    cover_selected = 0
    body_new_items: List[Dict[str, Any]] = []
    body_reused_ids: Set[str] = set()
    all_new_items: List[Dict[str, Any]] = []

    for it in items:
        iid = str(it.get("item_id") or "")
        is_cov = _is_cover_item(it)
        if iid in selected_set:
            if is_cov:
                cover_selected += 1
                if not it.get("already_downloaded"):
                    all_new_items.append(it)
            else:
                if it.get("already_downloaded"):
                    body_reused_ids.add(iid)
                else:
                    body_new_items.append(it)
                    all_new_items.append(it)
        elif (
            not is_cov
            and bool(it.get("already_downloaded"))
            and not bool(it.get("duplicate_in_post"))
            and not bool(it.get("suspected_ad"))
            and scope in ("", "post_and_comments", "all_comments", "main_post", "by_sender")
        ):
            gkey = str(it.get("group_key") or "")
            if scope == "post_and_comments" and gkey in ("other_users", "promo_video", "suspected_ad", "archive", "telegraph"):
                continue
            if scope == "all_comments" and it.get("origin") != "comment":
                continue
            if scope == "main_post" and it.get("origin") != "main_post":
                continue
            body_reused_ids.add(iid)

    reused_count = len(body_reused_ids)
    new_body_count = len(body_new_items)
    body_count = reused_count + new_body_count
    estimated_bytes = sum(int(it.get("size_bytes") or 0) for it in all_new_items if it.get("size_known"))
    unknown_size_count = sum(1 for it in all_new_items if not it.get("size_known"))

    if body_count > 0:
        text = f"正文 {body_count} 页 · 已有 {reused_count} 页 · 本次取 {new_body_count} 页"
        if cover_selected > 0:
            text += f"（另含封面 {cover_selected} 张）"
    elif cover_selected > 0:
        text = f"仅封面 {cover_selected} 张 · 本次取 {len(all_new_items)} 项"
    else:
        text = f"已选 {len(selected_set)} 项 · 本次取 {len(all_new_items)} 项"

    return {
        "body_count": body_count,
        "reused_count": reused_count,
        "new_count": new_body_count if body_count > 0 else len(all_new_items),
        "cover_count": cover_selected,
        "include_cover": bool(include_cover or cover_selected > 0),
        "estimated_bytes": estimated_bytes,
        "unknown_size_count": unknown_size_count,
        "text": text,
    }


def verify_media_file_item(
    file_path: Path,
    *,
    kind: str = "image",
    expected_size: int = 0,
    size_known: bool = False,
    expected_sha256: str = "",
) -> Tuple[bool, str, str]:
    """Verify a single delivered file on disk. Returns `(ok, verify_basis, error_reason)`.

    Checks:
    - existence & non-zero size
    - expected_size truncation check when `size_known=True` (allows minor container/re-ext variance only for non-strict, rejects truncated files)
    - known SHA-256 digest verification when `expected_sha256` is supplied
    - image decodability via `packager.validate_image_file`
    - format-appropriate video header/container verification without full decode
    - ZIP/CBZ/EPUB archive member readability and PDF header/EOF check
    """
    import hashlib
    import zipfile

    p = Path(file_path)
    if not p.is_file():
        return False, "exists", "目标文件不存在"
    try:
        actual_size = p.stat().st_size
    except OSError as exc:
        return False, "stat", f"无法读取文件信息：{exc}"
    if actual_size <= 0:
        return False, "non_zero", "文件为空（0 字节）"

    exp_sz = int(expected_size or 0)
    if size_known and exp_sz > 0 and actual_size < int(exp_sz * 0.90) and (exp_sz - actual_size) > 512:
        return False, "size_match", f"文件疑似截断（实际 {actual_size} B < 预期 {exp_sz} B）"

    if expected_sha256:
        h = hashlib.sha256()
        try:
            with p.open("rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    h.update(chunk)
            actual_hex = h.hexdigest().lower()
            if actual_hex != str(expected_sha256).strip().lower():
                return False, "sha256", "文件摘要与预期不符（可能错页或已损坏）"
        except OSError as exc:
            return False, "sha256", f"摘要计算失败：{exc}"

    k = str(kind or "image").strip().lower()
    ext = p.suffix.lower()

    if k == "image":
        from .packager import validate_image_file
        ok, _norm_ext, reason = validate_image_file(p)
        if not ok:
            return False, "image_decode", f"图片解码校验失败：{reason}"
        return True, "image_decode+size" if (size_known and exp_sz > 0) else "image_decode", ""

    if k == "video":
        try:
            with p.open("rb") as fh:
                head = fh.read(64)
        except OSError as exc:
            return False, "video_header", f"视频读取失败：{exc}"
        if len(head) < 12:
            return False, "video_header", "视频文件过短，容器头不完整"
        # Format-appropriate container signature validation without full decode
        is_mp4_mov = (head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free"))
        is_mkv_webm = head.startswith(b"\x1a\x45\xdf\xa3")
        is_avi = head[:4] == b"RIFF" and head[8:12] == b"AVI "
        is_flv = head[:3] == b"FLV"
        is_ts = head[0:1] == b"\x47"
        is_asf = head.startswith(b"\x30\x26\xb2\x75\x8e\x66\xcf\x11")
        if ext in (".mp4", ".m4v", ".mov") and not is_mp4_mov:
            return False, "video_container", "MP4/MOV 容器头无效（缺少 ftyp/moov 标记）"
        if ext in (".mkv", ".webm") and not is_mkv_webm:
            return False, "video_container", "MKV/WebM 容器头无效（缺少 EBML 标记）"
        if ext == ".avi" and not is_avi:
            return False, "video_container", "AVI 容器头无效"
        if ext == ".flv" and not is_flv:
            return False, "video_container", "FLV 容器头无效"
        if ext == ".ts" and not is_ts:
            return False, "video_container", "MPEG-TS 同步字节无效"
        if ext == ".wmv" and not is_asf:
            return False, "video_container", "WMV/ASF 容器头无效"
        if not (is_mp4_mov or is_mkv_webm or is_avi or is_flv or is_ts or is_asf):
            return False, "video_container", "无法识别的视频容器格式"
        return True, "video_container+size" if (size_known and exp_sz > 0) else "video_container", ""

    if ext == ".pdf":
        from .packager import verify_pdf_file
        res = verify_pdf_file(p)
        if not res["ok"]:
            return False, "pdf_structure", str(res.get("error") or "PDF 校验失败")
        return True, "pdf_structure", ""

    if ext in (".zip", ".cbz", ".epub"):
        try:
            with zipfile.ZipFile(p, "r") as zf:
                bad = zf.testzip()
                if bad is not None:
                    return False, "archive_crc", f"归档成员 CRC 校验失败：{bad}"
                if not zf.namelist():
                    return False, "archive_members", "归档内无任何成员"
        except Exception as exc:
            return False, "archive_open", f"归档打开失败：{exc}"
        return True, "archive_crc", ""

    if k == "novel":
        try:
            sample = p.read_bytes()[:4096]
            if not sample.strip():
                return False, "novel_content", "文本内容为空"
        except OSError as exc:
            return False, "novel_content", f"小说文件读取失败：{exc}"
        return True, "novel_non_empty", ""

    return True, "non_zero+size" if (size_known and exp_sz > 0) else "non_zero", ""
