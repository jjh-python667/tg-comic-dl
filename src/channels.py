from __future__ import annotations

import json
import re
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import tdl_engine
from .library import ComicLibrary
from .parser import (
    TG_URL_RE,
    ParsedLink,
    _extract_message_filename,
    _get_ci,
    classify_media_message,
    extract_inline_button_urls,
    extract_inline_button_urls_from_messages,
    extract_links_from_text,
    extract_message_size_bytes,
    extract_stripped_thumb_data_url,
    extract_telegraph_urls_from_messages,
    parse_telegram_link,
    parse_telegraph_link,
)
from .smart_rules import parse_chapter_info
from .tdl_engine import NotLoggedInError, TdlError, strip_ansi


_CHAT_TYPE_ORDER: Dict[str, int] = {
    "channel": 0,
    "broadcast": 0,
    "supergroup": 1,
    "megagroup": 1,
    "group": 2,
    "private": 3,
    "user": 3,
    "bot": 4,
}

_CHAT_TYPE_ALIASES: Dict[str, str] = {
    "broadcast": "channel",
    "megagroup": "supergroup",
    "basicgroup": "group",
}

_TABLE_BORDER_RE = re.compile(r"^[\s|+\-=─━═┌┐└┘├┤┬┴┼]+$")
_LOG_LINE_RE = re.compile(r"^(?:WARN|INFO|ERR|ERROR|DEBUG)\s*[:：]", re.IGNORECASE)
_EMPTY_CELL_VALUES = {"", "-", "--", "n/a", "none", "null", "<nil>", "[]"}
_GENERIC_PHOTO_PREFIXES = ("photo", "image", "img")


def _normalize_numeric_chat_id(raw_id: Any) -> str:
    """Normalize a Telegram numeric chat/channel ID string (stripping `-100` channel prefix)."""
    if raw_id is None:
        return ""
    s = str(raw_id).strip()
    if not s:
        return ""
    if s.startswith("-100") and len(s) > 4 and s[4:].isdigit():
        return s[4:]
    if s.startswith("-") and len(s) > 1 and s[1:].isdigit():
        return s[1:]
    if s.isdigit():
        if s.startswith("100") and len(s) > 10:
            return s[3:]
        return s
    return ""


def _normalize_chat_type(raw_type: Any) -> str:
    val = str(raw_type or "").strip().lower()
    return _CHAT_TYPE_ALIASES.get(val, val or "unknown")


def _clean_username(raw_username: Any) -> str:
    val = str(raw_username or "").strip()
    if val.lower() in _EMPTY_CELL_VALUES:
        return ""
    val = val.lstrip("@").strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{3,}", val):
        return ""
    return val


def normalize_chat_input(raw_chat: str) -> Tuple[str, bool]:
    """Normalize a channel username (`@chan`/`chan`), numeric ID, or `t.me` URL into `(chat_arg, is_private)`."""
    text = (raw_chat or "").strip()
    if not text:
        raise ValueError("请输入频道用户名、频道 ID 或频道链接。")

    # First check if it's already a full Telegram post link (e.g. https://t.me/chan/123 or t.me/c/123456/789)
    parsed_post = parse_telegram_link(text)
    if parsed_post is not None:
        return parsed_post.chat, parsed_post.is_private

    # Handle bare channel URLs: https://t.me/chan, https://t.me/s/chan, https://t.me/c/123456
    url_m = TG_URL_RE.search(text)
    if url_m:
        url_str = url_m.group(0).rstrip(".,;:!?，。；：！？)）]】'\"/")
        if not re.match(r"^https?://", url_str, re.IGNORECASE):
            url_str = "https://" + url_str
        parsed = urllib.parse.urlparse(url_str)
        segments = [seg for seg in parsed.path.split("/") if seg]
        if not segments:
            raise ValueError(f"无法识别频道链接：{text}")
        if segments[0].lower() == "s" and len(segments) >= 2:
            segments = segments[1:]
        if segments[0].lower() == "c":
            if len(segments) >= 2:
                cid = _normalize_numeric_chat_id(segments[1])
                if cid:
                    return cid, True
            raise ValueError(f"私有频道链接格式不正确：{text}")
        first = segments[0].lstrip("@")
        if first.startswith("+") or first.lower() == "joinchat":
            raise ValueError("私有邀请链接请先在 Telegram 加入频道，再使用频道名、频道 ID 或频道内帖子链接。")
        if re.fullmatch(r"[A-Za-z0-9_]{3,}", first):
            return first, False
        raise ValueError(f"无法识别频道链接中的频道名：{text}")

    # Direct numeric ID (e.g. 1924435530 or -1001924435530)
    cid = _normalize_numeric_chat_id(text)
    if cid:
        return cid, True

    # Direct username (e.g. @comic_chan or comic_chan)
    uname = text.lstrip("@").strip().rstrip("/")
    if re.fullmatch(r"[A-Za-z0-9_]{3,}", uname):
        return uname, False

    raise ValueError(f"无效的频道名称或链接：{text}")


def _normalize_chat_item(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    raw_id = _get_ci(item, "id", "ID", "chat_id", "ChatID", default="")
    chat_id = _normalize_numeric_chat_id(raw_id) or str(raw_id or "").strip()

    username = _clean_username(_get_ci(item, "username", "Username", "user_name", default=""))
    if not username:
        usernames = _get_ci(item, "usernames", "Usernames", default=None)
        if isinstance(usernames, list):
            for candidate in usernames:
                u = _clean_username(candidate)
                if u:
                    username = u
                    break

    title = str(
        _get_ci(item, "visible_name", "VisibleName", "title", "Title", "name", "Name", default="")
        or ""
    ).strip()
    if not title:
        first_name = str(_get_ci(item, "first_name", "FirstName", default="") or "").strip()
        last_name = str(_get_ci(item, "last_name", "LastName", default="") or "").strip()
        combined_name = f"{first_name} {last_name}".strip()
        title = combined_name or (f"@{username}" if username else chat_id)

    ctype = _normalize_chat_type(_get_ci(item, "type", "Type", "chat_type", default=""))
    chat_arg = username if username else chat_id
    if not chat_arg:
        return None

    return {
        "id": chat_id,
        "username": username,
        "title": title,
        "type": ctype,
        "chat_arg": chat_arg,
    }


def _try_parse_chat_json(text: str) -> Optional[List[Dict[str, Any]]]:
    stripped = text.strip()
    if not stripped:
        return None

    candidates: List[str] = [stripped]
    lb = stripped.find("[")
    rb = stripped.rfind("]")
    if lb != -1 and rb > lb and (lb > 0 or rb < len(stripped) - 1):
        candidates.append(stripped[lb : rb + 1])

    for cand in candidates:
        try:
            data = json.loads(cand)
        except Exception:
            continue
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        if isinstance(data, dict):
            for key in ("chats", "data", "items", "result"):
                val = data.get(key)
                if isinstance(val, list):
                    return [x for x in val if isinstance(x, dict)]
            if _get_ci(data, "id", "ID", "username", "visible_name", "title") is not None:
                return [data]

    # Try NDJSON (one JSON object per line)
    nd_items: List[Dict[str, Any]] = []
    for line in stripped.splitlines():
        ln = line.strip()
        if ln.startswith("{") and ln.endswith("}"):
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            if isinstance(obj, dict):
                nd_items.append(obj)
    if nd_items:
        return nd_items
    return None


def _parse_chat_table_fallback(text: str) -> List[Dict[str, Any]]:
    raw_lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    lines = [
        ln
        for ln in raw_lines
        if not _TABLE_BORDER_RE.fullmatch(ln) and not _LOG_LINE_RE.match(ln.strip())
    ]
    if not lines:
        return []

    parsed_rows: List[Dict[str, Any]] = []

    # Format A: Pipe-delimited ASCII/Markdown table
    pipe_lines = [ln for ln in lines if "|" in ln]
    if pipe_lines:
        col_map: Dict[str, int] = {}
        for ln in pipe_lines:
            cells = [c.strip() for c in ln.strip().strip("|").split("|")]
            if not cells:
                continue
            low_cells = [c.lower().replace(" ", "").replace("_", "") for c in cells]
            if not col_map and "id" in low_cells and (
                "type" in low_cells or "visiblename" in low_cells or "title" in low_cells or "name" in low_cells
            ):
                for idx, cname in enumerate(low_cells):
                    if cname == "id":
                        col_map["id"] = idx
                    elif cname in ("type", "chattype"):
                        col_map["type"] = idx
                    elif cname in ("visiblename", "title", "name"):
                        col_map["title"] = idx
                    elif cname in ("username", "user"):
                        col_map["username"] = idx
                continue

            if col_map:
                row_id = cells[col_map["id"]] if col_map.get("id", 999) < len(cells) else ""
                if not _normalize_numeric_chat_id(row_id):
                    continue
                parsed_rows.append(
                    {
                        "id": row_id,
                        "type": cells[col_map["type"]] if col_map.get("type", 999) < len(cells) else "",
                        "visible_name": cells[col_map["title"]] if col_map.get("title", 999) < len(cells) else "",
                        "username": cells[col_map["username"]] if col_map.get("username", 999) < len(cells) else "",
                    }
                )
            elif len(cells) >= 3 and _normalize_numeric_chat_id(cells[0]):
                parsed_rows.append(
                    {
                        "id": cells[0],
                        "type": cells[1],
                        "visible_name": cells[2],
                        "username": cells[3] if len(cells) >= 4 else "",
                    }
                )
        if parsed_rows:
            return parsed_rows

    # Format B: Whitespace / tabwriter aligned table (`tdl chat ls` default)
    col_order: List[str] = ["id", "type", "title", "username"]
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        cols = [c.strip() for c in re.split(r"\t+|\s{2,}", s) if c.strip()]
        low_cols = [c.lower().replace(" ", "").replace("_", "") for c in cols]
        if "id" in low_cols and (
            "type" in low_cols or "visiblename" in low_cols or "title" in low_cols or "name" in low_cols
        ):
            mapped: List[str] = []
            for cname in low_cols:
                if cname == "id":
                    mapped.append("id")
                elif cname in ("type", "chattype"):
                    mapped.append("type")
                elif cname in ("visiblename", "title", "name"):
                    mapped.append("title")
                elif cname in ("username", "user"):
                    mapped.append("username")
                else:
                    mapped.append("ignore")
            col_order = mapped
            continue

        if len(cols) >= 3 and _normalize_numeric_chat_id(cols[0]):
            row_dict: Dict[str, Any] = {"id": "", "type": "", "visible_name": "", "username": ""}
            for idx, val in enumerate(cols):
                if idx >= len(col_order):
                    break
                field = col_order[idx]
                if field == "id":
                    row_dict["id"] = val
                elif field == "type":
                    row_dict["type"] = val
                elif field == "title":
                    row_dict["visible_name"] = val
                elif field == "username":
                    row_dict["username"] = val
            parsed_rows.append(row_dict)
            continue

        # Single-space separated row fallback: "<id> <type> <title> [@username]"
        m = re.match(
            r"^(-?\d+)\s+(channel|supergroup|group|private|bot|user|megagroup|broadcast)\s+(.+)$",
            s,
            re.IGNORECASE,
        )
        if m:
            rest = m.group(3).strip()
            parts = rest.split()
            uname = ""
            title = rest
            if len(parts) >= 2 and parts[-1].startswith("@") and _clean_username(parts[-1]):
                uname = _clean_username(parts[-1])
                title = " ".join(parts[:-1]).strip()
            parsed_rows.append(
                {
                    "id": m.group(1),
                    "type": m.group(2),
                    "visible_name": title,
                    "username": uname,
                }
            )

    return parsed_rows


def parse_chat_list_output(output: str) -> List[Dict[str, Any]]:
    """Parse `tdl chat ls` output (JSON array, NDJSON, or table fallback) into a sorted normalized list."""
    clean = strip_ansi(output or "").strip()
    if not clean:
        return []

    raw_items = _try_parse_chat_json(clean)
    if raw_items is None:
        raw_items = _parse_chat_table_fallback(clean)

    normalized: List[Dict[str, Any]] = []
    seen_keys: Set[str] = set()
    for item in raw_items:
        norm = _normalize_chat_item(item)
        if not norm:
            continue
        dedup = norm["id"] or norm["chat_arg"].lower()
        if dedup in seen_keys:
            continue
        seen_keys.add(dedup)
        normalized.append(norm)

    normalized.sort(
        key=lambda c: (
            _CHAT_TYPE_ORDER.get(c["type"], 5),
            c["title"].lower(),
            c["id"],
        )
    )
    return normalized


def list_subscribed_chats(project_root: Path, proxy: str = "") -> List[Dict[str, Any]]:
    """List subscribed Telegram chats via `tdl chat ls -o json` (channels & supergroups first)."""
    tdl_engine.require_tdl_session(proxy)

    tdl = tdl_engine.find_tdl_binary(Path(project_root))
    with tempfile.TemporaryDirectory(prefix="tdl_chat_ls_") as tmp:
        code, out = tdl_engine._run_tdl(
            tdl,
            ["chat", "ls", "-o", "json"],
            proxy=proxy,
            cwd=Path(tmp),
            echo_output=False,
        )
        if code != 0:
            raise TdlError(f"获取 Telegram 频道列表失败：{out[-300:] or f'退出码 {code}'}")
        return parse_chat_list_output(out)


def _group_album_messages(messages: Sequence[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """Group exported messages by `GroupedID` so multi-photo albums collapse into one logical work."""
    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for msg in messages:
        if not isinstance(msg, dict) or not isinstance(msg.get("id"), int):
            continue
        if str(msg.get("type") or "").strip().lower() == "service":
            continue
        raw = msg.get("raw") if isinstance(msg.get("raw"), dict) else {}
        gid = _get_ci(raw, "GroupedID", "grouped_id", default=0) or 0
        key = ("group", str(gid)) if gid else ("msg", str(int(msg["id"])))
        groups.setdefault(key, []).append(msg)

    grouped_list: List[List[Dict[str, Any]]] = []
    for g_msgs in groups.values():
        g_msgs.sort(key=lambda m: int(m["id"]))
        grouped_list.append(g_msgs)
    return grouped_list


def _extract_group_caption(g_msgs: Sequence[Dict[str, Any]]) -> str:
    for m in g_msgs:
        txt = (m.get("text") or "").strip()
        if not txt and isinstance(m.get("raw"), dict):
            txt = (_get_ci(m["raw"], "Message", "message", default="") or "").strip()
        if txt:
            return txt
    return ""


def _extract_group_date(g_msgs: Sequence[Dict[str, Any]]) -> int:
    best = 0
    for m in g_msgs:
        d = int(m.get("date") or 0)
        if not d and isinstance(m.get("raw"), dict):
            d = int(_get_ci(m["raw"], "Date", "date", default=0) or 0)
        if d > best:
            best = d
    return best


_BARE_URL_RE = re.compile(
    r"(?:(?:https?://|tg://saved/)|(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog|telegra\.ph|graph\.org|teletype\.in)/)\S+",
    re.IGNORECASE,
)


def _pick_display_title(caption: str, fallback: str, max_len: int = 90) -> str:
    lines = [ln.strip() for ln in (caption or "").splitlines() if ln.strip()]
    chosen = ""
    for ln in lines:
        no_tags = re.sub(r"#\S+", "", ln).strip()
        if no_tags and not _BARE_URL_RE.fullmatch(no_tags):
            cleaned = _BARE_URL_RE.sub("", no_tags).strip(" -:：|｜")
            if cleaned:
                chosen = cleaned
                break
    if not chosen and lines:
        for ln in lines:
            cleaned = _BARE_URL_RE.sub("", ln).strip()
            cleaned = re.sub(r"#\S+", "", cleaned).strip(" -:：|｜")
            if cleaned:
                chosen = cleaned
                break

    chosen = re.sub(r"^(?:标题|名称|漫画名|Title)\s*[:：]\s*", "", chosen, flags=re.IGNORECASE).strip()
    chosen = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\ufeff]", "", chosen)
    chosen = re.sub(r"\s+", " ", chosen).strip()
    if not chosen or _BARE_URL_RE.fullmatch(chosen):
        chosen = fallback
    if len(chosen) > max_len:
        chosen = chosen[: max_len - 1].rstrip() + "…"
    return chosen or fallback


def _fallback_title_from_group(g_msgs: Sequence[Dict[str, Any]], telegraph_urls: Sequence[str], default_label: str) -> str:
    for m in g_msgs:
        fname = _extract_message_filename(m)
        if fname:
            stem = Path(fname).stem.strip()
            if stem and not stem.lower().startswith(_GENERIC_PHOTO_PREFIXES):
                return stem[:90]
    if telegraph_urls:
        parsed_tl = parse_telegraph_link(telegraph_urls[0])
        if parsed_tl and parsed_tl.telegraph_path:
            decoded = urllib.parse.unquote(parsed_tl.telegraph_path).replace("-", " ").strip()
            if decoded:
                return decoded[:90]
    return default_label


def _summarize_group_media(
    g_msgs: Sequence[Dict[str, Any]],
    telegraph_urls: Sequence[str],
) -> Tuple[List[str], str, int]:
    """Return `(media_kinds, media_summary, downloadable_media_count)` for an album/message group."""
    img_cnt = vid_cnt = nov_cnt = arc_cnt = 0
    for m in g_msgs:
        kind = classify_media_message(m)
        if kind == "image":
            img_cnt += 1
        elif kind == "video":
            vid_cnt += 1
        elif kind == "novel":
            nov_cnt += 1
        elif kind == "archive":
            arc_cnt += 1

    kinds: List[str] = []
    parts: List[str] = []
    if img_cnt:
        kinds.append("image")
        parts.append(f"{img_cnt}张图" if img_cnt > 1 else "图片")
    if vid_cnt:
        kinds.append("video")
        parts.append(f"{vid_cnt}个视频" if vid_cnt > 1 else "视频")
    if nov_cnt:
        kinds.append("novel")
        parts.append(f"{nov_cnt}本小说" if nov_cnt > 1 else "小说")
    if arc_cnt:
        kinds.append("archive")
        parts.append(f"{arc_cnt}个文件包" if arc_cnt > 1 else "压缩包/PDF")
    if telegraph_urls:
        kinds.append("telegraph")
        parts.append(f"{len(telegraph_urls)}个Telegraph" if len(telegraph_urls) > 1 else "Telegraph")

    summary = " / ".join(parts) if parts else "纯文本"
    return kinds, summary, (img_cnt + vid_cnt + nov_cnt + arc_cnt)


def _source_keys(chats: Sequence[str], post_ids: Sequence[int],
                 urls: Sequence[str] = ()) -> List[Tuple[str, int]]:
    keys = [(ch.strip().lstrip("@").lower(), pid) for pid in post_ids for ch in chats if ch and pid]
    for url in urls:
        link = parse_telegraph_link(url)
        if link is not None:
            keys.append((link.chat.lower(), link.post_id))
    return list(dict.fromkeys(keys))


def _annotate_sources(library: Optional[ComicLibrary], items: List[Dict[str, Any]]) -> None:
    records = library.find_sources([key for item in items for key in item["_sources"]]) if library else {}
    for item in items:
        match = None
        for key in item.pop("_sources"):
            rec = records.get(key)
            if rec and library and library.available_source(rec, allow_metadata=True):
                match = rec
                break
        item.update(already_downloaded=match is not None,
                    existing_comic_id=match.id if match else None,
                    existing_category=match.category if match else None)


def _lookup_library_match(
    library: Optional[ComicLibrary],
    chat_candidates: Sequence[str],
    post_ids: Sequence[int],
    telegraph_urls: Sequence[str] = (),
) -> Tuple[bool, Optional[str], Optional[str]]:
    item = {"_sources": _source_keys(chat_candidates, post_ids, telegraph_urls)}
    _annotate_sources(library, [item])
    return item["already_downloaded"], item["existing_comic_id"], item["existing_category"]


def _estimate_group_size_bytes(g_msgs: Sequence[Dict[str, Any]]) -> int:
    """Sum exact Document.Size and Photo.Sizes bytes across messages in a post group."""
    total = 0
    for m in g_msgs:
        sz, known = extract_message_size_bytes(m)
        if known and sz > 0:
            total += sz
    return total


def _extract_group_cover_thumb(g_msgs: Sequence[Dict[str, Any]]) -> str:
    """Extract the first available embedded stripped JPEG thumbnail data URL for a post group."""
    for m in g_msgs:
        data_url = extract_stripped_thumb_data_url(m)
        if data_url:
            return data_url
    return ""


def _matches_media_filter(
    media_kinds: Sequence[str],
    has_comments: bool,
    g_msgs: Sequence[Dict[str, Any]],
    media_filter: str,
) -> bool:
    mf = (media_filter or "all").strip().lower()
    if mf in ("", "all"):
        return True
    if mf == "comic":
        return any(k in ("image", "archive", "telegraph") for k in media_kinds)
    if mf == "video":
        return "video" in media_kinds
    if mf == "novel":
        if "novel" in media_kinds:
            return True
        return any(_extract_message_filename(m).lower().endswith(".pdf") for m in g_msgs)
    if mf == "has_comments":
        return bool(has_comments)
    return True


def _matches_keyword(
    keyword: str,
    title: str,
    caption: str,
    g_msgs: Sequence[Dict[str, Any]],
    telegraph_urls: Sequence[str],
    inline_button_urls: Sequence[str],
) -> bool:
    kw = (keyword or "").strip().lower()
    if not kw:
        return True
    parts = [title or "", caption or ""]
    for m in g_msgs:
        fn = _extract_message_filename(m)
        if fn:
            parts.append(fn)
    parts.extend(telegraph_urls)
    parts.extend(inline_button_urls)
    haystack = "\n".join(parts).lower()
    return all(tok in haystack for tok in kw.split())


def _extract_group_resolution(g_msgs: Sequence[Dict[str, Any]], caption: str) -> Tuple[int, int]:
    """Extract max `(width, height)` from media attributes or caption hints (e.g. 1080p/4K)."""
    best_w = 0
    best_h = 0
    for m in g_msgs:
        raw = m.get("raw") if isinstance(m.get("raw"), dict) else {}
        media = _get_ci(raw, "Media", "media")
        if isinstance(media, dict):
            doc = _get_ci(media, "Document", "document")
            if isinstance(doc, dict):
                attrs = _get_ci(doc, "Attributes", "attributes", default=[])
                if isinstance(attrs, list):
                    for a in attrs:
                        if isinstance(a, dict):
                            w = int(_get_ci(a, "W", "w", "Width", "width", default=0) or 0)
                            h = int(_get_ci(a, "H", "h", "Height", "height", default=0) or 0)
                            if w * h > best_w * best_h:
                                best_w, best_h = w, h
            photo = _get_ci(media, "Photo", "photo")
            if isinstance(photo, dict):
                sizes = _get_ci(photo, "Sizes", "sizes", default=[])
                if isinstance(sizes, list):
                    for sz in sizes:
                        if isinstance(sz, dict):
                            w = int(_get_ci(sz, "W", "w", "Width", "width", default=0) or 0)
                            h = int(_get_ci(sz, "H", "h", "Height", "height", default=0) or 0)
                            if w * h > best_w * best_h:
                                best_w, best_h = w, h
    if best_h == 0 and caption:
        low = caption.lower()
        if "4k" in low or "2160p" in low:
            best_w, best_h = 3840, 2160
        elif "2k" in low or "1440p" in low:
            best_w, best_h = 2560, 1440
        elif "1080p" in low:
            best_w, best_h = 1920, 1080
        elif "720p" in low:
            best_w, best_h = 1280, 720
    return best_w, best_h


def _matches_size_filter(
    est_size_bytes: int,
    size_filter: str = "",
    min_size_mb: Optional[float] = None,
    max_size_mb: Optional[float] = None,
) -> bool:
    sf = (size_filter or "").strip().lower()
    mb = est_size_bytes / (1024 * 1024) if est_size_bytes > 0 else 0.0
    if sf in ("small", "lt10", "<10mb"):
        if est_size_bytes > 0 and mb >= 10.0:
            return False
    elif sf in ("medium", "10_100", "10-100mb"):
        if est_size_bytes <= 0 or mb < 10.0 or mb > 100.0:
            return False
    elif sf in ("large", "gt100", ">100mb"):
        if est_size_bytes <= 0 or mb < 100.0:
            return False
    if min_size_mb is not None and min_size_mb > 0:
        if est_size_bytes <= 0 or mb < float(min_size_mb):
            return False
    if max_size_mb is not None and max_size_mb > 0:
        if est_size_bytes > 0 and mb > float(max_size_mb):
            return False
    return True


def _matches_resolution_filter(width: int, height: int, min_resolution: str, caption: str) -> bool:
    req = (min_resolution or "").strip().lower()
    if not req or req in ("all", "any"):
        return True
    thresholds = {"720p": 720, "1080p": 1080, "2k": 1440, "1440p": 1440, "4k": 2160, "2160p": 2160}
    target_h = thresholds.get(req)
    if target_h is None:
        m = re.search(r"(\d{3,4})", req)
        target_h = int(m.group(1)) if m else 0
    if target_h <= 0:
        return True
    eff_dim = max(height, width if height == 0 else min(width, height))
    if height > 0:
        return height >= target_h or width >= int(target_h * 1.6)
    return req in (caption or "").lower()


def _extract_channel_posts_all(
    export_data: Dict[str, Any],
    chat: str,
    *,
    is_private: bool = False,
    library: Optional[ComicLibrary] = None,
    keyword: str = "",
    media_filter: str = "all",
    before_id: Optional[int] = None,
    min_id: Optional[int] = None,
    max_id: Optional[int] = None,
    date_from_ts: Optional[int] = None,
    date_to_ts: Optional[int] = None,
    size_filter: str = "",
    min_size_mb: Optional[float] = None,
    max_size_mb: Optional[float] = None,
    min_resolution: str = "",
) -> List[Dict[str, Any]]:
    raw_messages = export_data.get("messages") or []
    export_chat_id = _normalize_numeric_chat_id(export_data.get("id"))
    clean_chat = (chat or "").strip().lstrip("@") or export_chat_id

    groups = _group_album_messages(raw_messages)
    posts: List[Dict[str, Any]] = []

    for g_msgs in groups:
        caption = _extract_group_caption(g_msgs)
        date_val = _extract_group_date(g_msgs)
        telegraph_urls = extract_telegraph_urls_from_messages(g_msgs)
        inline_button_urls = extract_inline_button_urls_from_messages(g_msgs)
        media_kinds, media_summary, media_count = _summarize_group_media(g_msgs, telegraph_urls)
        est_size_bytes = _estimate_group_size_bytes(g_msgs)

        # Find best reply anchor (Replies.Comments == True / highest reply count)
        reply_count = 0
        has_comments = False
        anchor_id = int(g_msgs[0]["id"])
        comment_anchor: Optional[Tuple[int, int]] = None  # (reply_count, -msg_id)
        for m in g_msgs:
            raw = m.get("raw") if isinstance(m.get("raw"), dict) else {}
            replies = _get_ci(raw, "Replies", "replies")
            if isinstance(replies, dict):
                c_flag = bool(_get_ci(replies, "Comments", "comments", default=False))
                r_cnt = int(_get_ci(replies, "Replies", "replies", default=0) or 0)
                if c_flag or r_cnt > 0:
                    has_comments = True
                    if r_cnt > reply_count:
                        reply_count = r_cnt
                    cand_score = (r_cnt, -int(m["id"]))
                    if comment_anchor is None or cand_score > comment_anchor:
                        comment_anchor = cand_score
                        anchor_id = int(m["id"])

        # Skip completely empty messages with no text, no media, no links, and no comments
        if not caption and media_count == 0 and not telegraph_urls and not inline_button_urls and not has_comments:
            continue

        if before_id is not None and anchor_id >= int(before_id):
            continue
        if min_id is not None and anchor_id < int(min_id):
            continue
        if max_id is not None and anchor_id > int(max_id):
            continue

        fallback_title = _fallback_title_from_group(g_msgs, telegraph_urls, f"帖子 #{anchor_id}")
        title = _pick_display_title(caption, fallback_title)

        if not _matches_media_filter(media_kinds, has_comments, g_msgs, media_filter):
            continue
        if not _matches_keyword(keyword, title, caption, g_msgs, telegraph_urls, inline_button_urls):
            continue
        if date_from_ts is not None and date_val > 0 and date_val < int(date_from_ts):
            continue
        if date_to_ts is not None and date_val > 0 and date_val > int(date_to_ts):
            continue
        if not _matches_size_filter(est_size_bytes, size_filter=size_filter, min_size_mb=min_size_mb, max_size_mb=max_size_mb):
            continue
        res_w, res_h = _extract_group_resolution(g_msgs, f"{title} {caption}")
        if not _matches_resolution_filter(res_w, res_h, min_resolution, f"{title} {caption}"):
            continue

        url = (
            f"https://t.me/c/{clean_chat}/{anchor_id}"
            if is_private
            else f"https://t.me/{clean_chat}/{anchor_id}"
        )

        all_ids = [anchor_id] + [int(m["id"]) for m in g_msgs if int(m["id"]) != anchor_id]
        chat_candidates = [clean_chat]
        if export_chat_id and export_chat_id != clean_chat:
            chat_candidates.append(export_chat_id)
        cover_thumb = _extract_group_cover_thumb(g_msgs)
        first_media_mid = int(g_msgs[0]["id"]) if g_msgs else anchor_id
        hd_thumb_url = (
            f"/api/thumbs/telegram?chat={clean_chat}&msg_id={first_media_mid}"
            f"&origin=main_post&anchor={anchor_id}&private={1 if is_private else 0}"
        )
        posts.append(
            {
                "post_id": anchor_id,
                "_sources": _source_keys(chat_candidates, all_ids, telegraph_urls),
                "url": url,
                "title": title,
                "caption": caption[:300],
                "date": date_val,
                "reply_count": reply_count,
                "has_comments": has_comments,
                "media_kinds": media_kinds,
                "media_summary": media_summary,
                "telegraph_urls": telegraph_urls,
                "inline_button_urls": inline_button_urls,
                "estimated_size_bytes": est_size_bytes,
                "resolution_width": res_w,
                "resolution_height": res_h,
                "cover_thumb_url": cover_thumb,
                "hd_thumb_url": hd_thumb_url,
                "chapter_info": parse_chapter_info(title).to_dict(),
            }
        )

    _annotate_sources(library, posts)
    posts.sort(key=lambda p: (int(p["post_id"]), int(p["date"])), reverse=True)
    return posts


def extract_channel_posts(
    export_data: Dict[str, Any],
    chat: str,
    *,
    is_private: bool = False,
    limit: int = 30,
    library: Optional[ComicLibrary] = None,
    keyword: str = "",
    media_filter: str = "all",
    before_id: Optional[int] = None,
    min_id: Optional[int] = None,
    max_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Collapse exported channel messages into newest logical posts with reply counts, media info, and library status."""
    posts = _extract_channel_posts_all(
        export_data,
        chat,
        is_private=is_private,
        library=library,
        keyword=keyword,
        media_filter=media_filter,
        before_id=before_id,
        min_id=min_id,
        max_id=max_id,
    )
    eff_limit = max(1, int(limit or 30))
    return posts[:eff_limit]


def fetch_channel_posts(
    project_root: Path,
    chat: str,
    *,
    limit: int = 30,
    proxy: str = "",
    library: Optional[ComicLibrary] = None,
    before_id: Optional[int] = None,
    keyword: str = "",
    media_filter: str = "all",
    min_id: Optional[int] = None,
    max_id: Optional[int] = None,
    since_days: Optional[int] = None,
    date_from: Any = None,
    date_to: Any = None,
    size_filter: str = "",
    min_size_mb: Optional[float] = None,
    max_size_mb: Optional[float] = None,
    min_resolution: str = "",
) -> Dict[str, Any]:
    """Fetch logical posts from a Telegram channel with pagination (`before_id`), time/ID range, and filters."""
    tdl_engine.require_tdl_session(proxy)

    norm_chat, is_private = normalize_chat_input(chat)
    eff_limit = max(1, min(200, int(limit or 30)))
    eff_keyword = (keyword or "").strip()
    eff_media_filter = (media_filter or "all").strip().lower() or "all"
    eff_size_filter = (size_filter or "").strip().lower()
    eff_min_res = (min_resolution or "").strip()
    ts_from = _parse_date_ts(date_from, end_of_day=False) if date_from not in (None, "") else None
    ts_to = _parse_date_ts(date_to, end_of_day=True) if date_to not in (None, "") else None

    eff_before = int(before_id) if before_id is not None else None
    eff_min = int(min_id) if min_id is not None else None
    eff_max = int(max_id) if max_id is not None else None
    eff_since_days = int(since_days) if (since_days is not None and int(since_days) > 0) else None
    has_filters = bool(
        eff_keyword
        or eff_media_filter != "all"
        or eff_size_filter
        or min_size_mb
        or max_size_mb
        or eff_min_res
        or ts_from is not None
        or ts_to is not None
    )

    scan_mode = "last"
    fetch_count = min(max(eff_limit * 6, 150), 300) if (has_filters or eff_min is not None) else min(eff_limit * 4, 300)
    window_lower = 1

    if eff_before is not None:
        if eff_before <= 1:
            return {
                "chat": norm_chat,
                "is_private": is_private,
                "posts": [],
                "oldest_post_id": None,
                "has_more": False,
            }
        upper = eff_before - 1
        if eff_max is not None:
            upper = min(upper, eff_max)
        window = min(max(eff_limit * (8 if has_filters else 6), 120), 600)
        window_lower = max(1, upper - window + 1)
        if eff_min is not None:
            window_lower = max(window_lower, max(1, eff_min))
        if window_lower > upper:
            return {
                "chat": norm_chat,
                "is_private": is_private,
                "posts": [],
                "oldest_post_id": None,
                "has_more": False,
            }
        scan_mode = "id"
        range_flags = ["-T", "id", "-i", f"{window_lower},{upper}"]
    elif ts_from is not None or ts_to is not None:
        now_ts = int(time.time())
        lo_ts = ts_from if ts_from is not None else max(0, (ts_to or now_ts) - 30 * 86400)
        hi_ts = ts_to if ts_to is not None else now_ts
        if lo_ts > hi_ts:
            lo_ts, hi_ts = hi_ts, lo_ts
        scan_mode = "time"
        range_flags = ["-T", "time", "-i", f"{lo_ts},{hi_ts}"]
    elif eff_since_days is not None:
        now_ts = int(time.time())
        start_ts = max(0, now_ts - eff_since_days * 86400)
        scan_mode = "time"
        range_flags = ["-T", "time", "-i", f"{start_ts},{now_ts}"]
    elif eff_max is not None:
        upper = max(1, eff_max)
        if eff_min is not None:
            window_lower = max(1, eff_min)
        else:
            window = min(max(eff_limit * (8 if has_filters else 6), 120), 600)
            window_lower = max(1, upper - window + 1)
        if window_lower > upper:
            return {
                "chat": norm_chat,
                "is_private": is_private,
                "posts": [],
                "oldest_post_id": None,
                "has_more": False,
            }
        scan_mode = "id"
        range_flags = ["-T", "id", "-i", f"{window_lower},{upper}"]
    else:
        scan_mode = "last"
        range_flags = ["-T", "last", "-i", str(fetch_count)]

    tdl = tdl_engine.find_tdl_binary(Path(project_root))
    with tempfile.TemporaryDirectory(prefix="tdl_chan_posts_") as tmp:
        work_dir = Path(tmp)
        out_json = work_dir / "channel_posts.json"
        export_args = [
            "chat",
            "export",
            "-c",
            norm_chat,
            *range_flags,
            "--all",
            "--with-content",
            "--raw",
            "-o",
            str(out_json),
        ]
        code, out = tdl_engine._run_tdl(
            tdl,
            export_args,
            proxy=proxy,
            cwd=work_dir,
            echo_output=False,
        )

        # Peer-cache auto-sync retry for private numeric channels
        if code != 0 and is_private and tdl_engine._is_peer_resolve_error(out):
            tdl_engine._sync_peer_cache(tdl, proxy, work_dir, lambda _s: None, None)
            code, out = tdl_engine._run_tdl(
                tdl,
                export_args,
                proxy=proxy,
                cwd=work_dir,
                echo_output=False,
            )

        if code != 0:
            raise TdlError(f"读取频道「{norm_chat}」帖子失败：{out[-300:] or f'退出码 {code}'}")

        data = tdl_engine._load_json(out_json)
        all_posts = _extract_channel_posts_all(
            data,
            norm_chat,
            is_private=is_private,
            library=library,
            keyword=eff_keyword,
            media_filter=eff_media_filter,
            before_id=eff_before,
            min_id=eff_min,
            max_id=eff_max,
            date_from_ts=ts_from,
            date_to_ts=ts_to,
            size_filter=eff_size_filter,
            min_size_mb=min_size_mb,
            max_size_mb=max_size_mb,
            min_resolution=eff_min_res,
        )
        posts = all_posts[:eff_limit]

        raw_ids = [
            int(m["id"])
            for m in (data.get("messages") or [])
            if isinstance(m, dict) and isinstance(m.get("id"), int)
        ]
        oldest_post_id: Optional[int] = (
            min(int(p["post_id"]) for p in posts)
            if posts
            else (min(raw_ids) if raw_ids else None)
        )
        eff_floor = max(1, eff_min) if (eff_min is not None and eff_min > 0) else 1

        if scan_mode == "id" and not posts and window_lower > eff_floor:
            # A window can be empty after deletions or filtering. Continue from
            # its lower bound instead of losing everything before that gap.
            oldest_post_id = window_lower
            has_more = True
        elif oldest_post_id is None:
            has_more = False
        elif len(all_posts) > eff_limit:
            has_more = oldest_post_id > eff_floor
        elif scan_mode == "id":
            has_more = (oldest_post_id > eff_floor) and (window_lower > eff_floor)
        elif scan_mode == "time":
            has_more = False
        else:
            has_more = (oldest_post_id > eff_floor) and (len(raw_ids) >= fetch_count)

        scope_parts = [f"频道 {norm_chat}", f"扫描模式 {scan_mode}", f"原始消息 {len(raw_ids)} 条", f"命中 {len(posts)} 帖"]
        if eff_keyword:
            scope_parts.append(f"关键词「{eff_keyword}」")
        if eff_media_filter != "all":
            scope_parts.append(f"类型={eff_media_filter}")
        if eff_size_filter or min_size_mb or max_size_mb:
            hi_mb = max_size_mb if max_size_mb is not None else "∞"
            size_lbl = eff_size_filter or f"{min_size_mb or 0}~{hi_mb}MB"
            scope_parts.append(f"体积筛选={size_lbl}")
        if eff_min_res:
            scope_parts.append(f"最低分辨率={eff_min_res}")
        if eff_since_days:
            scope_parts.append(f"最近 {eff_since_days} 天")
        elif ts_from or ts_to:
            scope_parts.append("自定义日期区间")

        return {
            "chat": norm_chat,
            "is_private": is_private,
            "posts": posts,
            "oldest_post_id": oldest_post_id,
            "has_more": has_more,
            "searched_scope": {
                "chat": norm_chat,
                "scan_mode": scan_mode,
                "scanned_raw_count": len(raw_ids),
                "matched_count": len(all_posts),
                "returned_count": len(posts),
                "has_more": has_more,
                "filters": {
                    "keyword": eff_keyword,
                    "media_filter": eff_media_filter,
                    "size_filter": eff_size_filter,
                    "min_size_mb": min_size_mb,
                    "max_size_mb": max_size_mb,
                    "min_resolution": eff_min_res,
                    "since_days": eff_since_days,
                    "date_from": date_from,
                    "date_to": date_to,
                },
                "summary": " · ".join(scope_parts),
            },
        }


def _parse_date_ts(raw: Any, *, end_of_day: bool = False) -> Optional[int]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)) and raw > 0:
        return int(raw)
    s = str(raw).strip()
    if s.isdigit():
        return int(s)
    import datetime as _dt

    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = _dt.datetime.strptime(s, fmt)
            if fmt in ("%Y-%m-%d", "%Y/%m/%d") and end_of_day:
                dt = dt.replace(hour=23, minute=59, second=59)
            return int(dt.timestamp())
        except ValueError:
            continue
    return None


def fetch_channel_range(
    project_root: Path,
    chat: str,
    *,
    mode: str = "id",
    start_id: Optional[int] = None,
    end_id: Optional[int] = None,
    start_date: Any = None,
    end_date: Any = None,
    anchor_id: Optional[int] = None,
    direction: str = "before",
    count: int = 30,
    media_filter: str = "all",
    keyword: str = "",
    proxy: str = "",
    library: Optional[ComicLibrary] = None,
) -> Dict[str, Any]:
    """Visual Range Downloader backend supporting ID ranges, date ranges, and anchor-offset ranges."""
    tdl_engine.require_tdl_session(proxy)
    norm_chat, is_private = normalize_chat_input(chat)
    eff_mode = (mode or "id").strip().lower()
    eff_count = max(1, min(200, int(count or 30)))

    min_id_filter: Optional[int] = None
    max_id_filter: Optional[int] = None
    range_desc = ""

    if eff_mode == "date":
        ts_start = _parse_date_ts(start_date, end_of_day=False)
        ts_end = _parse_date_ts(end_date, end_of_day=True) or int(time.time())
        if ts_start is None:
            raise ValueError("请选择起始日期（格式如 2026-12-01）。")
        if ts_start > ts_end:
            ts_start, ts_end = ts_end, ts_start
        range_flags = ["-T", "time", "-i", f"{ts_start},{ts_end}"]
        range_desc = f"日期范围 {start_date} ~ {end_date or '今天'}"
    elif eff_mode == "anchor":
        if not anchor_id or int(anchor_id) <= 0:
            raise ValueError("请指定锚点消息编号。")
        aid = int(anchor_id)
        dir_norm = (direction or "before").strip().lower()
        span = min(eff_count * 4, 400)
        if dir_norm == "after":
            lo, hi = aid, aid + span
            range_desc = f"从 #{aid} 向后 {eff_count} 帖"
        elif dir_norm == "around":
            half = max(5, span // 2)
            lo, hi = max(1, aid - half), aid + half
            range_desc = f"以 #{aid} 为中心前后 {eff_count} 帖"
        else:
            lo, hi = max(1, aid - span), aid
            range_desc = f"从 #{aid} 向前 {eff_count} 帖"
        min_id_filter, max_id_filter = lo, hi
        range_flags = ["-T", "id", "-i", f"{lo},{hi}"]
    else:
        if not start_id or not end_id:
            raise ValueError("请填写起止消息编号。")
        lo = max(1, min(int(start_id), int(end_id)))
        hi = max(int(start_id), int(end_id))
        if (hi - lo + 1) > 400:
            hi = lo + 399
        min_id_filter, max_id_filter = lo, hi
        range_flags = ["-T", "id", "-i", f"{lo},{hi}"]
        range_desc = f"消息编号 #{lo} ~ #{hi}"

    tdl = tdl_engine.find_tdl_binary(Path(project_root))
    with tempfile.TemporaryDirectory(prefix="tdl_range_") as tmp:
        work_dir = Path(tmp)
        out_json = work_dir / "range_posts.json"
        export_args = [
            "chat", "export", "-c", norm_chat, *range_flags,
            "--all", "--with-content", "--raw", "-o", str(out_json),
        ]
        code, out = tdl_engine._run_tdl(tdl, export_args, proxy=proxy, cwd=work_dir, echo_output=False)
        if code != 0 and is_private and tdl_engine._is_peer_resolve_error(out):
            tdl_engine._sync_peer_cache(tdl, proxy, work_dir, lambda _s: None, None)
            code, out = tdl_engine._run_tdl(tdl, export_args, proxy=proxy, cwd=work_dir, echo_output=False)
        if code != 0:
            raise TdlError(f"读取频道范围失败：{out[-300:] or f'退出码 {code}'}")

        data = tdl_engine._load_json(out_json)
        posts = _extract_channel_posts_all(
            data,
            norm_chat,
            is_private=is_private,
            library=library,
            keyword=keyword,
            media_filter=media_filter,
            min_id=min_id_filter,
            max_id=max_id_filter,
        )
        if eff_mode == "anchor":
            posts = posts[:eff_count]
        else:
            posts = posts[:200]

        return {
            "chat": norm_chat,
            "is_private": is_private,
            "mode": eff_mode,
            "range_desc": range_desc,
            "total": len(posts),
            "posts": posts,
        }


def _extract_links_from_group(g_msgs: Sequence[Dict[str, Any]]) -> List[ParsedLink]:
    """Extract all Telegram & Telegraph links from message text, raw Message, Entities, and WebPage."""
    collected: List[ParsedLink] = []
    seen = set()

    def _scan_text(val: Any) -> None:
        if not isinstance(val, str) or not val.strip():
            return
        for ln in extract_links_from_text(val):
            if ln.dedup_key not in seen:
                seen.add(ln.dedup_key)
                collected.append(ln)

    for m in g_msgs:
        _scan_text(m.get("text"))
        raw = m.get("raw")
        if isinstance(raw, dict):
            _scan_text(_get_ci(raw, "Message", "message", default=""))
            entities = _get_ci(raw, "Entities", "entities", default=[])
            if isinstance(entities, list):
                for ent in entities:
                    if isinstance(ent, dict):
                        _scan_text(_get_ci(ent, "URL", "url", default=""))
            media = _get_ci(raw, "Media", "media")
            if isinstance(media, dict):
                webpage = _get_ci(media, "WebPage", "webpage")
                if isinstance(webpage, dict):
                    _scan_text(_get_ci(webpage, "URL", "url", default=""))
                    _scan_text(_get_ci(webpage, "DisplayURL", "display_url", default=""))
        for btn_url in extract_inline_button_urls(m):
            _scan_text(btn_url)

    return collected


def _extract_forwarded_channel_link(g_msgs: Sequence[Dict[str, Any]]) -> Optional[ParsedLink]:
    """Reconstruct `https://t.me/c/<channel_id>/<channel_post>` from a forwarded channel post."""
    for m in g_msgs:
        raw = m.get("raw")
        if not isinstance(raw, dict):
            continue
        fwd = _get_ci(raw, "FwdFrom", "fwd_from")
        if not isinstance(fwd, dict):
            continue

        # Primary: FwdFrom.FromID.ChannelID + FwdFrom.ChannelPost
        from_id = _get_ci(fwd, "FromID", "from_id")
        channel_id = _get_ci(from_id, "ChannelID", "channel_id") if isinstance(from_id, dict) else None
        channel_post = _get_ci(fwd, "ChannelPost", "channel_post")

        # Fallback: FwdFrom.SavedFromPeer.ChannelID + FwdFrom.SavedFromMsgID
        if not channel_id or not channel_post:
            saved_peer = _get_ci(fwd, "SavedFromPeer", "saved_from_peer")
            saved_cid = _get_ci(saved_peer, "ChannelID", "channel_id") if isinstance(saved_peer, dict) else None
            saved_mid = _get_ci(fwd, "SavedFromMsgID", "saved_from_msg_id")
            if saved_cid and saved_mid:
                channel_id = saved_cid
                channel_post = saved_mid

        cid_str = _normalize_numeric_chat_id(channel_id)
        try:
            cpost_int = int(channel_post or 0)
        except (TypeError, ValueError):
            cpost_int = 0

        if cid_str and cpost_int > 0:
            return ParsedLink(
                raw_url=f"https://t.me/c/{cid_str}/{cpost_int}",
                chat=cid_str,
                post_id=cpost_int,
                is_private=True,
            )
    return None


def _detect_untraceable_forward(g_msgs: Sequence[Dict[str, Any]]) -> Tuple[bool, str]:
    """Detect forwarded messages whose original channel/post cannot be traced (e.g. hidden sender or private chat)."""
    for m in g_msgs:
        raw = m.get("raw")
        if not isinstance(raw, dict):
            continue
        fwd = _get_ci(raw, "FwdFrom", "fwd_from")
        if isinstance(fwd, dict):
            from_name = str(_get_ci(fwd, "FromName", "from_name", default="") or "").strip()
            if from_name:
                return True, f"转发自隐藏来源「{from_name}」，无法追溯原帖或评论区，仅可处理收藏夹内原件"
            return True, "转发记录缺少原频道或原消息编号，无法追溯原帖评论区，仅可处理收藏夹内原件"
    return False, ""


def extract_saved_messages(
    export_data: Dict[str, Any],
    *,
    limit: int = 30,
    library: Optional[ComicLibrary] = None,
) -> List[Dict[str, Any]]:
    """Extract deduplicated actionable items from Telegram Saved Messages (forwarded posts, links, direct media)."""
    raw_messages = export_data.get("messages") or []
    groups = _group_album_messages(raw_messages)
    # Process newest Saved Messages groups first
    groups.sort(
        key=lambda gm: (max(int(m["id"]) for m in gm), _extract_group_date(gm)),
        reverse=True,
    )

    items: List[Dict[str, Any]] = []
    seen_urls: Set[str] = set()
    eff_limit = max(1, int(limit or 30))

    for g_msgs in groups:
        if len(items) >= eff_limit:
            break

        caption = _extract_group_caption(g_msgs)
        date_val = _extract_group_date(g_msgs)
        anchor_id = int(g_msgs[0]["id"])
        telegraph_urls = extract_telegraph_urls_from_messages(g_msgs)
        inline_button_urls = extract_inline_button_urls_from_messages(g_msgs)
        _kinds, media_summary, media_count = _summarize_group_media(g_msgs, telegraph_urls)
        est_size_bytes = _estimate_group_size_bytes(g_msgs)
        cover_thumb = _extract_group_cover_thumb(g_msgs)

        fwd_link = _extract_forwarded_channel_link(g_msgs)
        untraceable_fwd, untraceable_fwd_reason = (False, "") if fwd_link is not None else _detect_untraceable_forward(g_msgs)
        text_links = _extract_links_from_group(g_msgs)

        emitted_for_group = False

        # (b) Forwarded channel post -> reconstruct private channel post URL so comment-section downloader works!
        if fwd_link is not None:
            canon_key = fwd_link.canonical_url.lower()
            if canon_key not in seen_urls:
                seen_urls.add(canon_key)
                fallback_t = _fallback_title_from_group(
                    g_msgs,
                    telegraph_urls,
                    f"频道帖子 #{fwd_link.post_id}",
                )
                title = _pick_display_title(caption, fallback_t)
                items.append(
                    {
                        "_sources": _source_keys([fwd_link.chat], [fwd_link.post_id]),
                        "saved_msg_id": anchor_id,
                        "url": fwd_link.canonical_url,
                        "title": title,
                        "date": date_val,
                        "source_note": "转发自频道（将自动抓取原帖评论区）",
                        "forward_source": {
                            "chat": fwd_link.chat,
                            "post_id": fwd_link.post_id,
                            "url": fwd_link.canonical_url,
                            "is_private": bool(fwd_link.is_private),
                        },
                        "cannot_trace_source": False,
                        "untraceable_reason": "",
                        "origin_accessible": True,
                        "has_local_copy": media_count > 0,
                        "media_summary": media_summary,
                        "is_direct_saved": False,
                        "actionable": True,
                        "estimated_size_bytes": est_size_bytes,
                        "inline_button_urls": inline_button_urls,
                        "cover_thumb_url": cover_thumb,
                        "item_category": "forwarded_post",
                    }
                )
            emitted_for_group = True

        # (a) Any t.me/... or telegra.ph/... / graph.org/... / teletype.in/... / tg://saved/... links
        for ln in text_links:
            if len(items) >= eff_limit:
                break
            canon_key = ln.canonical_url.lower()
            if canon_key in seen_urls:
                emitted_for_group = True
                continue
            seen_urls.add(canon_key)
            if ln.is_telegraph:
                default_label = (
                    urllib.parse.unquote(ln.telegraph_path).replace("-", " ").strip()[:90]
                    or ln.canonical_url
                )
                note = "收藏夹内的 Telegraph 链接"
            elif ln.is_saved_direct:
                default_label = f"收藏夹媒体 #{ln.post_id}"
                note = "收藏夹直存媒体（可直接下载原文件）"
            else:
                default_label = f"{ln.chat} #{ln.post_id}"
                note = "收藏夹内的 Telegram 链接"
            title = _pick_display_title(caption, default_label)
            items.append(
                {
                    "_sources": _source_keys([ln.chat], [ln.post_id]),
                    "saved_msg_id": anchor_id,
                    "url": ln.canonical_url,
                    "title": title,
                    "date": date_val,
                    "source_note": note,
                    "forward_source": None,
                    "cannot_trace_source": False,
                    "untraceable_reason": "",
                    "origin_accessible": True,
                    "has_local_copy": bool(ln.is_saved_direct or media_count > 0),
                    "media_summary": media_summary if media_count > 0 else ("Telegraph" if ln.is_telegraph else "链接"),
                    "is_direct_saved": bool(ln.is_saved_direct),
                    "actionable": True,
                    "estimated_size_bytes": est_size_bytes,
                    "inline_button_urls": inline_button_urls,
                    "cover_thumb_url": cover_thumb,
                    "item_category": "link",
                }
            )
            emitted_for_group = True

        # (c) Direct media sent/forwarded to Saved Messages without channel origin (now directly downloadable via tg://saved/<id>!)
        if not emitted_for_group and media_count > 0 and len(items) < eff_limit:
            saved_url = f"tg://saved/{anchor_id}"
            canon_key = saved_url.lower()
            if canon_key not in seen_urls:
                seen_urls.add(canon_key)
                fallback_t = _fallback_title_from_group(g_msgs, (), f"收藏夹媒体 #{anchor_id}")
                title = _pick_display_title(caption, fallback_t)
                all_group_ids = [int(m["id"]) for m in g_msgs]
                reason = untraceable_fwd_reason or "收藏夹直存媒体无原帖出处（仅可下载收藏夹内原件，无法抓取原帖评论区）"
                items.append(
                    {
                        "_sources": _source_keys(["saved"], all_group_ids),
                        "saved_msg_id": anchor_id,
                        "url": saved_url,
                        "title": title,
                        "date": date_val,
                        "source_note": reason if untraceable_fwd else "收藏夹直存媒体（可直接下载原文件）",
                        "forward_source": None,
                        "cannot_trace_source": True,
                        "untraceable_reason": reason,
                        "origin_accessible": False,
                        "has_local_copy": True,
                        "media_summary": media_summary,
                        "is_direct_saved": True,
                        "actionable": True,
                        "estimated_size_bytes": est_size_bytes,
                        "inline_button_urls": inline_button_urls,
                        "cover_thumb_url": cover_thumb,
                        "item_category": "origin_inaccessible_with_local_copy" if untraceable_fwd else "direct_media",
                    }
                )

    _annotate_sources(library, items)
    return items[:eff_limit]


def fetch_saved_messages(
    project_root: Path,
    *,
    limit: int = 30,
    proxy: str = "",
    library: Optional[ComicLibrary] = None,
) -> Dict[str, Any]:
    """Scan Telegram Saved Messages (收藏夹) via `tdl chat export` (no `-c`) for links and forwarded channel posts."""
    tdl_engine.require_tdl_session(proxy)

    eff_limit = max(1, min(200, int(limit or 30)))
    fetch_count = min(eff_limit * 3, 200)

    tdl = tdl_engine.find_tdl_binary(Path(project_root))
    with tempfile.TemporaryDirectory(prefix="tdl_saved_msgs_") as tmp:
        work_dir = Path(tmp)
        out_json = work_dir / "saved_messages.json"
        export_args = [
            "chat",
            "export",
            "-T",
            "last",
            "-i",
            str(fetch_count),
            "--all",
            "--with-content",
            "--raw",
            "-o",
            str(out_json),
        ]
        code, out = tdl_engine._run_tdl(
            tdl,
            export_args,
            proxy=proxy,
            cwd=work_dir,
            echo_output=False,
        )
        if code != 0:
            raise TdlError(f"扫描 Telegram 收藏夹失败：{out[-300:] or f'退出码 {code}'}")

        data = tdl_engine._load_json(out_json)
        items = extract_saved_messages(data, limit=eff_limit, library=library)
        return {"items": items}
