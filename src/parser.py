from __future__ import annotations

import hashlib
import re
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".avif"}
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".flv", ".ts", ".wmv"}
NOVEL_EXTS = {".txt", ".epub", ".mobi", ".azw3", ".fb2", ".docx", ".rtf", ".md"}
ARCHIVE_EXTS = {".cbz", ".cbr", ".zip", ".rar", ".7z", ".pdf", ".epub"}
NON_IMAGE_MEDIA_EXTS = ARCHIVE_EXTS | VIDEO_EXTS | NOVEL_EXTS
STICKER_EXTS = {".tgs"}
VALID_MEDIA_MODES = ("all", "comic", "video", "novel")
SMALL_ANIMATION_MAX_BYTES = 3 * 1024 * 1024  # 3 MB threshold separating silent GIFs from real videos

NOVEL_MIMES = {
    "text/plain",
    "application/epub+zip",
    "application/x-mobipocket-ebook",
    "application/vnd.amazon.ebook",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/rtf",
    "text/rtf",
    "text/markdown",
    "application/x-fictionbook+xml",
}
ARCHIVE_MIMES = {
    "application/pdf",
    "application/zip",
    "application/x-zip-compressed",
    "application/x-cbz",
    "application/x-cbr",
    "application/x-rar-compressed",
    "application/vnd.rar",
    "application/x-7z-compressed",
}
_GENERIC_GIF_STEMS = {"", "animation", "gif", "animation.gif", "document", "video"}

WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

TG_URL_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/[^\s<>\"'\]\)]+",
    re.IGNORECASE,
)

SAVED_URL_RE = re.compile(
    r"tg://saved/[^\s<>\"'\]\)）】，。；：！？]+",
    re.IGNORECASE,
)

TELEGRAPH_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:telegra\.ph|graph\.org|teletype\.in)/[^\s<>\"'\]\)）】，。；：！？]+",
    re.IGNORECASE,
)

_COMBINED_URL_RE = re.compile(
    r"(?:tg://saved/[^\s<>\"'\]\)）】，。；：！？]+|(?:https?://)?(?:(?:t\.me|telegram\.me|telegram\.dog)|(?:www\.)?(?:telegra\.ph|graph\.org|teletype\.in))/[^\s<>\"'\]\)）】，。；：！？]+)",
    re.IGNORECASE,
)

_TRAILING_URL_PUNCT = ".,;:!?，。；：！？)）]】'\""

MAX_RANGE_EXPAND = 200
_RANGE_TOKEN_RE = re.compile(r"^(\d+)[-~～](\d+)$")


@dataclass
class ParsedLink:
    raw_url: str
    chat: str
    post_id: int
    is_private: bool = False
    comment_id: Optional[int] = None
    topic_id: Optional[int] = None
    is_telegraph: bool = False
    telegraph_url: str = ""
    telegraph_host: str = ""
    telegraph_path: str = ""
    is_saved_direct: bool = False

    @property
    def dedup_key(self) -> Tuple[str, int]:
        return (self.chat.lower(), self.post_id)

    @property
    def canonical_url(self) -> str:
        if self.is_saved_direct:
            return f"tg://saved/{self.post_id}"
        if self.is_telegraph and self.telegraph_url:
            return self.telegraph_url
        if self.is_private:
            return f"https://t.me/c/{self.chat}/{self.post_id}"
        return f"https://t.me/{self.chat}/{self.post_id}"


@dataclass
class CoverInfo:
    title: str
    reply_anchor_ids: List[int]
    cover_media_ids: List[int]
    expected_replies: Optional[int] = None
    chat_id: Optional[int] = None
    caption: str = ""
    telegraph_urls: List[str] = field(default_factory=list)
    channel_title: str = ""
    cover_video_ids: List[int] = field(default_factory=list)
    cover_novel_ids: List[int] = field(default_factory=list)
    cover_archive_ids: List[int] = field(default_factory=list)
    cover_file_names: Dict[int, str] = field(default_factory=dict)
    inline_button_urls: List[str] = field(default_factory=list)


@dataclass
class FilteredComments:
    chat_id: int
    kept_messages: List[Dict[str, Any]]
    image_count: int
    archive_count: int
    total_exported: int
    dropped_by_type: int
    dropped_by_uploader: int
    main_uploader_key: Optional[str] = None
    sender_counts: Dict[str, int] = field(default_factory=dict)
    telegraph_urls: List[str] = field(default_factory=list)
    video_count: int = 0
    novel_count: int = 0
    inline_button_urls: List[str] = field(default_factory=list)


def _get_ci(obj: Any, *keys: str, default: Any = None) -> Any:
    """Case-insensitive / alias dict lookup resilient to Go/Python JSON casing."""
    if not isinstance(obj, dict):
        return default
    for k in keys:
        if k in obj:
            return obj[k]
    lower_map = {str(k).lower(): v for k, v in obj.items()}
    for k in keys:
        lk = k.lower()
        if lk in lower_map:
            return lower_map[lk]
    return default


def _stable_telegraph_id(canonical_url: str) -> int:
    """Derive a deterministic positive 48-bit integer ID for SQLite/JS-safe deduplication."""
    digest = hashlib.sha256(canonical_url.lower().encode("utf-8")).hexdigest()
    val = int(digest[:12], 16)
    return val if val > 0 else 1


def normalize_telegraph_url(raw: str) -> Optional[Tuple[str, str, str]]:
    """Normalize a telegra.ph / graph.org / teletype.in URL into `(canonical_url, host, path)`."""
    text = (raw or "").strip()
    if not text:
        return None
    m = TELEGRAPH_URL_RE.search(text)
    if not m:
        return None
    url_str = m.group(0).rstrip(_TRAILING_URL_PUNCT)
    if not re.match(r"^https?://", url_str, re.IGNORECASE):
        url_str = "https://" + url_str

    parsed = urllib.parse.urlparse(url_str)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host not in ("telegra.ph", "graph.org", "teletype.in"):
        return None

    path = (parsed.path or "").strip("/")
    if host == "teletype.in":
        segments = [seg for seg in path.split("/") if seg]
        # Teletype articles always follow /@<user>/<slug>
        if len(segments) < 2 or not segments[0].startswith("@") or len(segments[0]) <= 1 or not segments[1]:
            return None
        path = "/".join(segments)
    else:
        # Ignore bare domain roots or internal asset paths like /file/...
        if not path or path.lower().startswith(("file/", "api/", "images/", "css/", "js/")):
            return None

    # Keep path safely percent-encoded (avoid double-encoding already encoded paths)
    decoded_path = urllib.parse.unquote(path)
    encoded_path = urllib.parse.quote(decoded_path, safe="/-_~.!$&'()*+,;=:@")
    canonical = f"https://{host}/{encoded_path}"
    return canonical, host, encoded_path


def parse_telegraph_link(raw: str) -> Optional[ParsedLink]:
    """Parse a telegra.ph, graph.org, or teletype.in article URL into a ParsedLink with `is_telegraph=True`."""
    norm = normalize_telegraph_url(raw)
    if not norm:
        return None
    canonical, host, encoded_path = norm
    return ParsedLink(
        raw_url=canonical,
        chat=host,
        post_id=_stable_telegraph_id(canonical),
        is_private=False,
        is_telegraph=True,
        telegraph_url=canonical,
        telegraph_host=host,
        telegraph_path=encoded_path,
    )


def parse_saved_link(raw: str) -> Optional[ParsedLink]:
    """Parse a direct Saved Messages link (`tg://saved/<msg_id>`) into a ParsedLink."""
    text = (raw or "").strip()
    if not text:
        return None
    m = SAVED_URL_RE.search(text)
    if not m:
        return None
    url_str = m.group(0).rstrip(_TRAILING_URL_PUNCT)
    parsed = urllib.parse.urlparse(url_str)
    if (parsed.scheme or "").lower() != "tg" or (parsed.netloc or "").lower() != "saved":
        return None
    segments = [seg for seg in (parsed.path or "").split("/") if seg]
    if len(segments) != 1 or not segments[0].isdigit():
        return None
    msg_id = int(segments[0])
    if msg_id <= 0:
        return None
    canonical = f"tg://saved/{msg_id}"
    return ParsedLink(
        raw_url=canonical,
        chat="saved",
        post_id=msg_id,
        is_private=False,
        is_saved_direct=True,
    )


def extract_inline_button_urls(msg: Dict[str, Any]) -> List[str]:
    """Extract deduplicated URLs from Telegram inline keyboard buttons (`raw.ReplyMarkup.Rows[*].Buttons[*].URL`)."""
    urls: List[str] = []
    seen = set()
    if not isinstance(msg, dict):
        return urls

    raw = msg.get("raw")
    markup: Any = None
    if isinstance(raw, dict):
        markup = _get_ci(raw, "ReplyMarkup", "reply_markup")
    if markup is None:
        markup = _get_ci(msg, "ReplyMarkup", "reply_markup")
    if not isinstance(markup, dict):
        return urls

    # Unwrap Go JSON interface wrappers like {"ReplyInlineMarkup": {"Rows": [...]}}
    rows = _get_ci(markup, "Rows", "rows")
    if rows is None:
        for wrapper_key in ("ReplyInlineMarkup", "reply_inline_markup", "Value", "value"):
            inner = _get_ci(markup, wrapper_key)
            if isinstance(inner, dict):
                rows = _get_ci(inner, "Rows", "rows")
                if rows is not None:
                    break
    if not isinstance(rows, list):
        return urls

    def _add_url(candidate: Any) -> None:
        if not isinstance(candidate, str):
            return
        u = candidate.strip()
        if not u:
            return
        if not re.match(r"^(?:https?://|tg://)", u, re.IGNORECASE):
            if re.match(
                r"^(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog|telegra\.ph|graph\.org|teletype\.in)/",
                u,
                re.IGNORECASE,
            ):
                u = "https://" + u
            else:
                return
        key = u.lower()
        if key not in seen:
            seen.add(key)
            urls.append(u)

    for row in rows:
        if isinstance(row, list):
            buttons: Any = row
        elif isinstance(row, dict):
            buttons = _get_ci(row, "Buttons", "buttons", default=[])
        else:
            continue
        if not isinstance(buttons, list):
            continue
        for btn in buttons:
            if not isinstance(btn, dict):
                continue
            direct_url = _get_ci(btn, "URL", "url")
            if isinstance(direct_url, str) and direct_url.strip():
                _add_url(direct_url)
                continue
            # Handle wrapped Go JSON button shapes like {"KeyboardButtonURL": {"URL": "..."}}
            for wrap_key in (
                "KeyboardButtonURL",
                "keyboard_button_url",
                "KeyboardButtonWebView",
                "keyboard_button_web_view",
                "Button",
                "button",
                "Value",
                "value",
            ):
                nested = _get_ci(btn, wrap_key)
                if isinstance(nested, dict):
                    nested_url = _get_ci(nested, "URL", "url")
                    if isinstance(nested_url, str) and nested_url.strip():
                        _add_url(nested_url)
                        break

    return urls


def extract_inline_button_urls_from_messages(messages: Sequence[Dict[str, Any]]) -> List[str]:
    """Extract unique inline keyboard button URLs across a sequence of messages in order."""
    found: List[str] = []
    seen = set()
    for msg in messages:
        for u in extract_inline_button_urls(msg):
            key = u.lower()
            if key not in seen:
                seen.add(key)
                found.append(u)
    return found


def extract_telegraph_urls(text: str) -> List[str]:
    """Extract and deduplicate all telegra.ph / graph.org / teletype.in page URLs from text."""
    results: List[str] = []
    seen = set()
    for m in TELEGRAPH_URL_RE.finditer(text or ""):
        norm = normalize_telegraph_url(m.group(0))
        if not norm:
            continue
        canonical = norm[0]
        key = canonical.lower()
        if key not in seen:
            seen.add(key)
            results.append(canonical)
    return results


def extract_telegraph_urls_from_message(msg: Dict[str, Any]) -> List[str]:
    """Extract Telegraph / Teletype URLs from message text, raw entities, webpage preview, and inline buttons."""
    found: List[str] = []
    seen = set()

    def _add_text(val: Any) -> None:
        if not isinstance(val, str) or not val:
            return
        for u in extract_telegraph_urls(val):
            key = u.lower()
            if key not in seen:
                seen.add(key)
                found.append(u)

    if not isinstance(msg, dict):
        return found

    _add_text(msg.get("text"))
    raw = msg.get("raw")
    if isinstance(raw, dict):
        _add_text(_get_ci(raw, "Message", "message", default=""))
        entities = _get_ci(raw, "Entities", "entities", default=[])
        if isinstance(entities, list):
            for ent in entities:
                if isinstance(ent, dict):
                    _add_text(_get_ci(ent, "URL", "url", default=""))
        media = _get_ci(raw, "Media", "media")
        if isinstance(media, dict):
            webpage = _get_ci(media, "WebPage", "webpage")
            if isinstance(webpage, dict):
                _add_text(_get_ci(webpage, "URL", "url", default=""))
                _add_text(_get_ci(webpage, "DisplayURL", "display_url", default=""))
    for btn_url in extract_inline_button_urls(msg):
        _add_text(btn_url)
    return found


def extract_telegraph_urls_from_messages(messages: Sequence[Dict[str, Any]]) -> List[str]:
    """Extract unique Telegraph URLs across a sequence of exported tdl messages in order."""
    found: List[str] = []
    seen = set()
    for msg in messages:
        for u in extract_telegraph_urls_from_message(msg):
            key = u.lower()
            if key not in seen:
                seen.add(key)
                found.append(u)
    return found


def parse_telegram_link(raw: str) -> Optional[ParsedLink]:
    """Parse a Telegram channel/post/comment URL into (chat, post_id)."""
    text = (raw or "").strip()
    if not text:
        return None

    # Allow shorthand: "@channel 1234" or "channel 1234"
    short_m = re.fullmatch(r"@?([A-Za-z0-9_]{3,}|\d{5,})\s+(\d+)", text)
    if short_m:
        chat_part = short_m.group(1)
        post_id = int(short_m.group(2))
        is_priv = chat_part.isdigit()
        if is_priv and chat_part.startswith("100") and len(chat_part) > 10:
            chat_part = chat_part[3:]
        return ParsedLink(
            raw_url=text,
            chat=chat_part,
            post_id=post_id,
            is_private=is_priv,
        )

    m = TG_URL_RE.search(text)
    if not m:
        return None

    url_str = m.group(0).rstrip(_TRAILING_URL_PUNCT)
    if not re.match(r"^https?://", url_str, re.IGNORECASE):
        url_str = "https://" + url_str

    parsed = urllib.parse.urlparse(url_str)
    segments = [seg for seg in parsed.path.split("/") if seg]
    qs = urllib.parse.parse_qs(parsed.query)

    comment_id: Optional[int] = None
    if "comment" in qs and qs["comment"] and qs["comment"][0].isdigit():
        comment_id = int(qs["comment"][0])

    topic_id: Optional[int] = None
    if "thread" in qs and qs["thread"] and qs["thread"][0].isdigit():
        topic_id = int(qs["thread"][0])

    if len(segments) < 2:
        return None

    # Handle web preview links: https://t.me/s/channel/1234
    if segments[0].lower() == "s" and len(segments) >= 3:
        segments = segments[1:]

    # Private channel/group links: https://t.me/c/<chat_id>/<post_id> or /c/<chat_id>/<topic_id>/<post_id>
    if segments[0].lower() == "c":
        if len(segments) == 3 and segments[1].isdigit() and segments[2].isdigit():
            chat_id = segments[1]
            post_id = int(segments[2])
            return ParsedLink(
                raw_url=url_str,
                chat=chat_id,
                post_id=post_id,
                is_private=True,
                comment_id=comment_id,
                topic_id=topic_id,
            )
        if len(segments) == 4 and segments[1].isdigit() and segments[2].isdigit() and segments[3].isdigit():
            return ParsedLink(
                raw_url=url_str,
                chat=segments[1],
                post_id=int(segments[3]),
                is_private=True,
                comment_id=comment_id,
                topic_id=int(segments[2]),
            )
        return None

    # Public channel/group links: https://t.me/<username>/<post_id> or /<username>/<topic_id>/<post_id>
    if len(segments) == 2 and segments[1].isdigit():
        return ParsedLink(
            raw_url=url_str,
            chat=segments[0].lstrip("@"),
            post_id=int(segments[1]),
            is_private=False,
            comment_id=comment_id,
            topic_id=topic_id,
        )
    if len(segments) == 3 and segments[1].isdigit() and segments[2].isdigit():
        return ParsedLink(
            raw_url=url_str,
            chat=segments[0].lstrip("@"),
            post_id=int(segments[2]),
            is_private=False,
            comment_id=comment_id,
            topic_id=int(segments[1]),
        )

    return None


def _parse_id_range(token: str, max_expand: int = MAX_RANGE_EXPAND) -> Optional[Tuple[int, int]]:
    """Parse a post-ID range like `100-120` or `120-100` into a safely capped ascending `(lo, hi)` tuple."""
    m = _RANGE_TOKEN_RE.fullmatch((token or "").strip())
    if not m:
        return None
    start_id = int(m.group(1))
    end_id = int(m.group(2))
    if start_id <= 0 or end_id <= 0:
        return None
    lo, hi = (start_id, end_id) if start_id <= end_id else (end_id, start_id)
    cap = max(1, int(max_expand or MAX_RANGE_EXPAND))
    if (hi - lo + 1) > cap:
        hi = lo + cap - 1
    return lo, hi


def _expand_telegram_range(
    *,
    chat: str,
    lo: int,
    hi: int,
    is_private: bool,
    topic_id: Optional[int] = None,
) -> List[ParsedLink]:
    expanded: List[ParsedLink] = []
    for pid in range(lo, hi + 1):
        if is_private:
            url = f"https://t.me/c/{chat}/{pid}"
        else:
            url = f"https://t.me/{chat}/{pid}"
        expanded.append(
            ParsedLink(
                raw_url=url,
                chat=chat,
                post_id=pid,
                is_private=is_private,
                topic_id=topic_id,
            )
        )
    return expanded


def _parse_single_range_or_link(raw: str, *, max_expand: int = MAX_RANGE_EXPAND) -> List[ParsedLink]:
    """Expand a single Telegram range expression/URL, or fall back to parsing a single link."""
    text = (raw or "").strip()
    if not text:
        return []

    # Shorthand range: "@channel 100-120" or "channel 100-120"
    short_m = re.fullmatch(r"@?([A-Za-z0-9_]{3,}|\d{5,})\s+(\d+[-~～]\d+)", text)
    if short_m:
        rng = _parse_id_range(short_m.group(2), max_expand=max_expand)
        if rng is not None:
            chat_part = short_m.group(1)
            is_priv = chat_part.isdigit()
            if is_priv and chat_part.startswith("100") and len(chat_part) > 10:
                chat_part = chat_part[3:]
            return _expand_telegram_range(
                chat=chat_part,
                lo=rng[0],
                hi=rng[1],
                is_private=is_priv,
            )

    m = TG_URL_RE.search(text)
    if m:
        url_str = m.group(0).rstrip(_TRAILING_URL_PUNCT)
        if not re.match(r"^https?://", url_str, re.IGNORECASE):
            url_str = "https://" + url_str
        parsed = urllib.parse.urlparse(url_str)
        segments = [seg for seg in parsed.path.split("/") if seg]
        qs = urllib.parse.parse_qs(parsed.query)

        topic_id: Optional[int] = None
        if "thread" in qs and qs["thread"] and qs["thread"][0].isdigit():
            topic_id = int(qs["thread"][0])

        if len(segments) >= 3 and segments[0].lower() == "s":
            segments = segments[1:]

        if len(segments) >= 2:
            if segments[0].lower() == "c":
                if len(segments) == 3 and segments[1].isdigit():
                    rng = _parse_id_range(segments[2], max_expand=max_expand)
                    if rng is not None:
                        return _expand_telegram_range(
                            chat=segments[1],
                            lo=rng[0],
                            hi=rng[1],
                            is_private=True,
                            topic_id=topic_id,
                        )
                elif len(segments) == 4 and segments[1].isdigit() and segments[2].isdigit():
                    rng = _parse_id_range(segments[3], max_expand=max_expand)
                    if rng is not None:
                        return _expand_telegram_range(
                            chat=segments[1],
                            lo=rng[0],
                            hi=rng[1],
                            is_private=True,
                            topic_id=int(segments[2]),
                        )
            else:
                if len(segments) == 2:
                    rng = _parse_id_range(segments[1], max_expand=max_expand)
                    if rng is not None:
                        return _expand_telegram_range(
                            chat=segments[0].lstrip("@"),
                            lo=rng[0],
                            hi=rng[1],
                            is_private=False,
                            topic_id=topic_id,
                        )
                elif len(segments) == 3 and segments[1].isdigit():
                    rng = _parse_id_range(segments[2], max_expand=max_expand)
                    if rng is not None:
                        return _expand_telegram_range(
                            chat=segments[0].lstrip("@"),
                            lo=rng[0],
                            hi=rng[1],
                            is_private=False,
                            topic_id=int(segments[1]),
                        )

    single = parse_any_link(text)
    return [single] if single is not None else []


def parse_range_links(raw: str, *, max_expand: int = MAX_RANGE_EXPAND) -> List[ParsedLink]:
    """Parse and expand Telegram range links (e.g. `t.me/chan/100-120`) and single links, deduplicated by `dedup_key`."""
    results: List[ParsedLink] = []
    seen = set()

    for line in (raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        matches = _COMBINED_URL_RE.findall(line)
        items = matches if matches else [line]
        for item in items:
            for link in _parse_single_range_or_link(item, max_expand=max_expand):
                if link.dedup_key not in seen:
                    seen.add(link.dedup_key)
                    results.append(link)

    return results


def parse_any_link(raw: str) -> Optional[ParsedLink]:
    """Parse a direct Saved Messages link (`tg://saved/<id>`), Telegram post link, or Telegraph/Teletype link."""
    saved = parse_saved_link(raw)
    if saved is not None:
        return saved
    link = parse_telegram_link(raw)
    if link is not None:
        return link
    return parse_telegraph_link(raw)


def extract_links_from_text(text: str) -> List[ParsedLink]:
    """Extract, expand ranges, and deduplicate all Telegram post and Telegraph comic links from multi-line text."""
    return parse_range_links(text)


def sanitize_filename(name: str, fallback: str = "comic", max_len: int = 80) -> str:
    """Sanitize arbitrary text into a safe Windows folder/file name."""
    s = (name or "").strip()
    # Strip invisible / control characters
    s = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\ufeff]", "", s)
    # Replace Windows-illegal path characters
    s = re.sub(r'[<>:"/\\|?*]+', " ", s)
    # Collapse whitespace
    s = re.sub(r"\s+", " ", s).strip()
    # Strip leading/trailing dots and spaces (Windows forbids trailing dot/space)
    s = s.strip(". ")

    if len(s) > max_len:
        s = s[:max_len].rstrip(". ")

    if not s or s.split(".", 1)[0].rstrip().upper() in WINDOWS_RESERVED_NAMES:
        s = fallback

    return s


def _pick_title_from_caption(caption: str, fallback: str) -> str:
    lines = [ln.strip() for ln in (caption or "").splitlines() if ln.strip()]
    if not lines:
        return sanitize_filename(fallback, fallback=fallback)

    # Prefer the first line that isn't purely hashtags or a bare link
    chosen = lines[0]
    for ln in lines:
        no_tags = re.sub(r"#\S+", "", ln).strip()
        if no_tags and not re.fullmatch(r"https?://\S+", no_tags, re.IGNORECASE):
            chosen = no_tags
            break

    # Clean common decorative prefixes like "标题：" / "【...】" stay intact
    chosen = re.sub(r"^(?:标题|名称|漫画名|Title)\s*[:：]\s*", "", chosen, flags=re.IGNORECASE).strip()
    return sanitize_filename(chosen, fallback=fallback)


def extract_cover_info(
    export_data: Dict[str, Any],
    target_post_id: int,
    fallback_title: str,
) -> CoverInfo:
    """Analyze the cover post (and album siblings if grouped) from tdl export JSON."""
    messages = export_data.get("messages") or []
    chat_id = export_data.get("id")
    by_id = {m.get("id"): m for m in messages if isinstance(m, dict) and isinstance(m.get("id"), int)}

    target = by_id.get(target_post_id)
    group_msgs: List[Dict[str, Any]] = []

    if target is not None:
        raw = target.get("raw") or {}
        grouped_id = _get_ci(raw, "GroupedID", "grouped_id", default=0) or 0
        if grouped_id:
            group_msgs = [
                m
                for m in messages
                if isinstance(m, dict)
                and (_get_ci(m.get("raw") or {}, "GroupedID", "grouped_id", default=0) == grouped_id)
            ]
        else:
            group_msgs = [target]

    group_msgs.sort(key=lambda m: int(m.get("id", 0)))

    # Extract caption from target or album siblings
    caption = ""
    for m in group_msgs:
        txt = (m.get("text") or "").strip()
        if not txt and isinstance(m.get("raw"), dict):
            txt = (_get_ci(m["raw"], "Message", "message", default="") or "").strip()
        if txt:
            caption = txt
            break

    title = _pick_title_from_caption(caption, fallback_title)
    telegraph_urls = extract_telegraph_urls_from_messages(group_msgs)
    inline_button_urls = extract_inline_button_urls_from_messages(group_msgs)

    # Determine best reply anchor IDs (messages with Replies.Comments == True first)
    anchors_with_comments: List[Tuple[int, int]] = []
    other_ids: List[int] = []
    expected_replies: Optional[int] = None
    cover_media_ids: List[int] = []
    cover_video_ids: List[int] = []
    cover_novel_ids: List[int] = []
    cover_archive_ids: List[int] = []
    cover_file_names: Dict[int, str] = {}

    for m in group_msgs:
        mid = int(m["id"])
        kind = classify_media_message(m)
        fname = _extract_message_filename(m)
        if fname:
            cover_file_names[mid] = fname
        if kind == "image":
            cover_media_ids.append(mid)
        elif kind == "video":
            cover_video_ids.append(mid)
        elif kind == "novel":
            cover_novel_ids.append(mid)
        elif kind == "archive":
            cover_archive_ids.append(mid)

        raw = m.get("raw") or {}
        replies = _get_ci(raw, "Replies", "replies")
        if isinstance(replies, dict):
            has_comments = bool(_get_ci(replies, "Comments", "comments", default=False))
            rep_count = int(_get_ci(replies, "Replies", "replies", default=0) or 0)
            if has_comments:
                anchors_with_comments.append((rep_count, mid))
                if expected_replies is None or rep_count > expected_replies:
                    expected_replies = rep_count
                continue
        other_ids.append(mid)

    # Also check nearby messages sent within 5 seconds that have Replies.Comments == True
    # (in case a multi-photo opening post had comments attached to an adjacent message ID)
    target_date = int(target.get("date") or 0) if isinstance(target, dict) else 0
    if not target_date and isinstance(target, dict) and isinstance(target.get("raw"), dict):
        target_date = int(_get_ci(target["raw"], "Date", "date", default=0) or 0)

    extra_comment_anchors: List[Tuple[int, int]] = []
    if target_date and not anchors_with_comments and not caption and len(group_msgs) == 1 and cover_media_ids:
        group_id_set = {int(m["id"]) for m in group_msgs if isinstance(m.get("id"), int)}
        for m in messages:
            if not isinstance(m, dict) or not isinstance(m.get("id"), int):
                continue
            mid = int(m["id"])
            if mid in group_id_set or abs(mid - target_post_id) != 1:
                continue
            m_date = int(m.get("date") or 0)
            if not m_date and isinstance(m.get("raw"), dict):
                m_date = int(_get_ci(m["raw"], "Date", "date", default=0) or 0)
            if m_date and abs(m_date - target_date) <= 5:
                replies = _get_ci(m.get("raw") or {}, "Replies", "replies")
                if isinstance(replies, dict) and bool(_get_ci(replies, "Comments", "comments", default=False)):
                    rep_count = int(_get_ci(replies, "Replies", "replies", default=0) or 0)
                    extra_comment_anchors.append((rep_count, mid))
                    if expected_replies is None or rep_count > expected_replies:
                        expected_replies = rep_count

    anchors_with_comments.sort(key=lambda x: (-x[0], x[1]))
    extra_comment_anchors.sort(key=lambda x: (-x[0], x[1]))
    reply_anchor_ids: List[int] = [mid for _, mid in anchors_with_comments]
    for _, mid in extra_comment_anchors:
        if mid not in reply_anchor_ids:
            reply_anchor_ids.append(mid)
    if target_post_id not in reply_anchor_ids:
        reply_anchor_ids.append(target_post_id)
    for mid in other_ids:
        if mid not in reply_anchor_ids:
            reply_anchor_ids.append(mid)

    return CoverInfo(
        title=title,
        reply_anchor_ids=reply_anchor_ids,
        cover_media_ids=cover_media_ids,
        expected_replies=expected_replies,
        chat_id=int(chat_id) if isinstance(chat_id, int) else None,
        caption=caption,
        telegraph_urls=telegraph_urls,
        cover_video_ids=cover_video_ids,
        cover_novel_ids=cover_novel_ids,
        cover_archive_ids=cover_archive_ids,
        cover_file_names=cover_file_names,
        inline_button_urls=inline_button_urls,
    )


def _extract_document_filename(doc: Dict[str, Any], fallback_filename: str = "") -> str:
    fname = (fallback_filename or "").strip()
    if fname and Path(fname).suffix:
        return fname
    attrs = _get_ci(doc, "Attributes", "attributes", default=[]) or []
    if isinstance(attrs, list):
        for attr in attrs:
            if not isinstance(attr, dict):
                continue
            attr_name = _get_ci(attr, "FileName", "file_name")
            if isinstance(attr_name, str) and attr_name.strip():
                return attr_name.strip()
    return fname


def _extract_message_filename(msg: Dict[str, Any]) -> str:
    fname = str(msg.get("file") or "").strip()
    raw = msg.get("raw")
    if isinstance(raw, dict):
        media = _get_ci(raw, "Media", "media")
        if isinstance(media, dict):
            doc = _get_ci(media, "Document", "document")
            if isinstance(doc, dict):
                return _extract_document_filename(doc, fname)
    return fname


def _is_sticker_document(doc: Dict[str, Any], filename: str) -> bool:
    ext = Path(filename).suffix.lower() if filename else ""
    if ext in STICKER_EXTS:
        return True
    mime = str(_get_ci(doc, "MimeType", "mime_type", default="") or "").lower()
    if "tgsticker" in mime:
        return True
    attrs = _get_ci(doc, "Attributes", "attributes", default=[]) or []
    if isinstance(attrs, list):
        for attr in attrs:
            if not isinstance(attr, dict):
                continue
            # gotd/td JSON may serialize DocumentAttributeSticker fields like Alt / Stickerset
            if _get_ci(attr, "Stickerset", "stickerset") is not None:
                return True
            if _get_ci(attr, "Alt", "alt") is not None and _get_ci(attr, "FileName", "file_name") is None:
                return True
            type_name = str(_get_ci(attr, "_", "Type", "type", default="") or "").lower()
            if "sticker" in type_name:
                return True
    return False


def _is_voice_or_audio_document(doc: Dict[str, Any], mime: str) -> bool:
    if mime.startswith("audio/"):
        return True
    attrs = _get_ci(doc, "Attributes", "attributes", default=[]) or []
    if isinstance(attrs, list):
        for attr in attrs:
            if not isinstance(attr, dict):
                continue
            if _get_ci(attr, "Voice", "voice") is True:
                return True
            type_name = str(_get_ci(attr, "_", "Type", "type", default="") or "").lower()
            if "audio" in type_name:
                return True
    return False


def _is_animated_document(doc: Dict[str, Any]) -> bool:
    """Return True only for DocumentAttributeAnimated (NOT real DocumentAttributeVideo)."""
    attrs = _get_ci(doc, "Attributes", "attributes", default=[]) or []
    if isinstance(attrs, list):
        for attr in attrs:
            if not isinstance(attr, dict):
                continue
            type_name = str(_get_ci(attr, "_", "Type", "type", default="") or "").lower()
            if "animated" in type_name:
                return True
            if _get_ci(attr, "Animated", "animated") is True:
                return True
    return False


def _has_video_attribute(doc: Dict[str, Any]) -> bool:
    attrs = _get_ci(doc, "Attributes", "attributes", default=[]) or []
    if isinstance(attrs, list):
        for attr in attrs:
            if not isinstance(attr, dict):
                continue
            type_name = str(_get_ci(attr, "_", "Type", "type", default="") or "").lower()
            if "video" in type_name:
                return True
            if _get_ci(attr, "SupportsStreaming", "supports_streaming") is not None:
                return True
            if _get_ci(attr, "RoundMessage", "round_message") is not None:
                return True
            if (
                _get_ci(attr, "Duration", "duration") is not None
                and (_get_ci(attr, "W", "w") is not None or _get_ci(attr, "H", "h") is not None)
                and _get_ci(attr, "Voice", "voice") is not True
                and "audio" not in type_name
            ):
                return True
    return False


def _is_small_gif_animation(doc: Dict[str, Any], filename: str, mime: str, size: int) -> bool:
    """Distinguish silent reaction GIFs from real videos/anime episodes."""
    if not _is_animated_document(doc):
        return False
    if mime == "image/gif":
        return True
    if size >= SMALL_ANIMATION_MAX_BYTES:
        return False
    ext = Path(filename).suffix.lower() if filename else ""
    if mime == "video/mp4":
        if size > 0:
            return True
        # Size omitted: treat as GIF if filename is missing or generic animation name
        stem = Path(filename).stem.lower() if filename else ""
        if not filename or stem in _GENERIC_GIF_STEMS:
            return True
        return False
    if ext in VIDEO_EXTS and ext != ".mp4":
        return False
    return True


def classify_media_message(msg: Dict[str, Any]) -> str:
    """Classify a tdl exported message as 'image', 'video', 'novel', 'archive', 'other', or 'none'."""
    filename = _extract_message_filename(msg)
    ext = Path(filename).suffix.lower() if filename else ""
    raw = msg.get("raw")

    if isinstance(raw, dict):
        media = _get_ci(raw, "Media", "media")
        if isinstance(media, dict):
            # Photo media (compressed Telegram images & albums)
            if _get_ci(media, "Photo", "photo") is not None:
                return "image"

            # Document media (images, videos/anime, novels/ebooks, archives, stickers, voice/GIFs)
            doc = _get_ci(media, "Document", "document")
            if isinstance(doc, dict):
                if _is_sticker_document(doc, filename):
                    return "other"
                mime = str(_get_ci(doc, "MimeType", "mime_type", default="") or "").split(";", 1)[0].strip().lower()
                raw_size = _get_ci(doc, "Size", "size", default=0)
                try:
                    size = int(raw_size or 0)
                except (TypeError, ValueError):
                    size = 0

                if _is_voice_or_audio_document(doc, mime):
                    return "other"

                if mime.startswith("image/"):
                    if mime == "image/gif" and _is_animated_document(doc):
                        return "other"
                    return "image"

                # Novels / ebooks checked before archives so .epub routes to "novel"
                if ext in NOVEL_EXTS or mime in NOVEL_MIMES or mime.startswith("text/plain"):
                    return "novel"

                if ext in (ARCHIVE_EXTS - NOVEL_EXTS) or mime in ARCHIVE_MIMES:
                    return "archive"

                if mime.startswith("video/") or _has_video_attribute(doc) or ext in VIDEO_EXTS:
                    if _is_small_gif_animation(doc, filename, mime, size):
                        return "other"
                    return "video"

                if ext in IMAGE_EXTS and not _is_animated_document(doc):
                    return "image"
                return "other"

            # WebPage or other non-downloadable media; still fall back to filename check if tdl extracted one
            if not filename:
                return "none"
            if ext in IMAGE_EXTS:
                return "image"
            if ext in NOVEL_EXTS:
                return "novel"
            if ext in ARCHIVE_EXTS:
                return "archive"
            if ext in VIDEO_EXTS:
                return "video"

    # Fallback when --raw is not present
    if not filename:
        return "none"
    if ext in STICKER_EXTS:
        return "other"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in NOVEL_EXTS:
        return "novel"
    if ext in ARCHIVE_EXTS:
        return "archive"
    if ext in VIDEO_EXTS:
        return "video"
    # tdl often gives photo files names like "photo_..." without extension or .jpg
    if filename.lower().startswith("photo"):
        return "image"
    return "other"


def media_kind_allowed(
    kind: str,
    *,
    media_mode: str = "all",
    include_archives: bool = True,
    only_images_and_comics: bool = True,
) -> bool:
    """Return True if a classified media kind should be kept under the active media_mode."""
    mode = (media_mode or "all").strip().lower()
    if mode not in VALID_MEDIA_MODES:
        mode = "all"
    if mode == "comic":
        return kind == "image" or (kind == "archive" and include_archives)
    if mode == "video":
        return kind == "video"
    if mode == "novel":
        return kind == "novel" or (kind == "archive" and include_archives)
    # mode == "all": keep comic images, videos/anime, novels, and archives; drop stickers/voice/small GIFs
    return kind in ("image", "video", "novel") or (kind == "archive" and include_archives)


def extract_sender_key(msg: Dict[str, Any]) -> str:
    """Extract a stable sender identifier from a raw exported Telegram message."""
    raw = msg.get("raw")
    if not isinstance(raw, dict):
        return "unknown"

    from_id = _get_ci(raw, "FromID", "from_id")
    if isinstance(from_id, dict):
        for key, prefix in (
            ("UserID", "user"),
            ("user_id", "user"),
            ("ChannelID", "channel"),
            ("channel_id", "channel"),
            ("ChatID", "chat"),
            ("chat_id", "chat"),
        ):
            val = from_id.get(key)
            if val is not None:
                return f"{prefix}:{val}"

    post_author = _get_ci(raw, "PostAuthor", "post_author")
    if post_author:
        return f"author:{post_author}"

    # Anonymous group/channel admin reply
    return "anon_channel"


def exported_media_key(msg: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """Photo/document IDs, unlike message IDs, survive forwarding between chats."""
    media = _get_ci(msg.get("raw"), "Media")
    for kind in ("Photo", "Document"):
        identity = _get_ci(_get_ci(media, kind), "ID")
        if identity and str(identity) != "0":
            return kind, str(identity)
    return None


def filter_comment_messages(
    export_data: Dict[str, Any],
    *,
    only_images_and_comics: bool = True,
    include_archives: bool = True,
    only_main_uploader: bool = False,
    media_mode: str = "all",
    cover_keys: Sequence[Tuple[str, str]] = (),
) -> FilteredComments:
    """Filter exported comment messages to keep clean media (comics/videos/novels/archives) in ascending order."""
    chat_id = int(export_data.get("id") or 0)
    messages = [m for m in (export_data.get("messages") or [])
                if isinstance(m, dict) and isinstance(m.get("id"), int) and m["id"] > 0]
    total_exported = len(messages)

    # Scan ALL comments (including text-only ones exported via --all) for Telegraph URLs in chronological order
    ordered_all = sorted(messages, key=lambda m: int(m["id"]))
    telegraph_urls = extract_telegraph_urls_from_messages(ordered_all)
    inline_button_urls = extract_inline_button_urls_from_messages(ordered_all)

    candidates: List[Tuple[Dict[str, Any], str]] = []
    dropped_by_type = 0

    for msg in messages:
        kind = classify_media_message(msg)
        if media_kind_allowed(
            kind,
            media_mode=media_mode,
            include_archives=include_archives,
            only_images_and_comics=only_images_and_comics,
        ):
            candidates.append((msg, kind))
        else:
            dropped_by_type += 1

    # Count senders across kept media candidates
    # Reject a preview-only set, but leave legitimate pages in mixed sets
    # to the byte-based packager. A cover can also be a real first page.
    if cover_keys and candidates and all(
        kind == "image" and exported_media_key(msg) in cover_keys for msg, kind in candidates
    ):
        dropped_by_type += len(candidates)
        candidates = []
    sender_counts: Counter = Counter()
    for msg, kind in candidates:
        if kind in ("image", "video", "novel", "archive") or not only_images_and_comics:
            sender_counts[extract_sender_key(msg)] += 1

    main_uploader_key: Optional[str] = None
    dropped_by_uploader = 0

    if only_main_uploader and len(sender_counts) > 1:
        top_sender, top_count = sender_counts.most_common(1)[0]
        total_cand = len(candidates)
        # Only filter out stray reader images when one uploader overwhelmingly owns the thread
        # (prevents accidentally dropping chapters if multiple admins post parts of a comic)
        if top_count >= 10 and (top_count / max(total_cand, 1)) >= 0.85:
            main_uploader_key = top_sender
            filtered_candidates = []
            for msg, kind in candidates:
                if extract_sender_key(msg) == top_sender:
                    filtered_candidates.append((msg, kind))
                else:
                    dropped_by_uploader += 1
            candidates = filtered_candidates

    # Sort strictly ascending by Telegram message ID (chronological reading order)
    candidates.sort(key=lambda item: int(item[0]["id"]))

    image_count = sum(1 for _, k in candidates if k == "image")
    video_count = sum(1 for _, k in candidates if k == "video")
    novel_count = sum(1 for _, k in candidates if k == "novel")
    archive_count = sum(1 for _, k in candidates if k == "archive")

    # Strip heavy `raw` blobs when producing minimal tdl download JSON
    kept_minimal: List[Dict[str, Any]] = []
    for msg, _ in candidates:
        entry: Dict[str, Any] = {
            "id": int(msg["id"]),
            "type": msg.get("type") or "message",
            "file": _extract_message_filename(msg),
        }
        if msg.get("date"):
            entry["date"] = msg["date"]
        kept_minimal.append(entry)

    return FilteredComments(
        chat_id=chat_id,
        kept_messages=kept_minimal,
        image_count=image_count,
        archive_count=archive_count,
        total_exported=total_exported,
        dropped_by_type=dropped_by_type,
        dropped_by_uploader=dropped_by_uploader,
        main_uploader_key=main_uploader_key,
        sender_counts=dict(sender_counts),
        telegraph_urls=telegraph_urls,
        video_count=video_count,
        novel_count=novel_count,
        inline_button_urls=inline_button_urls,
    )
