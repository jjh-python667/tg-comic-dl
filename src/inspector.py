from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from . import tdl_engine
from .categorizer import classify_comic, resolve_target_dir
from .library import ComicLibrary
from .parser import (
    CoverInfo,
    ParsedLink,
    _extract_message_filename,
    _get_ci,
    _pick_title_from_caption,
    build_comment_jump_url,
    classify_media_message,
    exported_media_key,
    extract_cover_info,
    extract_inline_button_urls_from_messages,
    extract_media_dimensions,
    extract_message_sender_info,
    extract_message_size_bytes,
    extract_stripped_thumb_bytes,
    extract_stripped_thumb_data_url,
    extract_telegraph_urls_from_messages,
    parse_any_link,
)
from .proxy_detect import parse_proxy_for_telethon
from .smart_rules import (
    SCOPE_LABELS,
    VALID_DOWNLOAD_SCOPES,
    ChannelMediaStatsStore,
    annotate_and_group_items,
    build_confirmation_summary,
    classify_resolution,
    compute_scope_selection,
    parse_chapter_info,
)
from .tdl_engine import NotLoggedInError, PrivateDiscussionError, TdlError, _filter_article_urls, _merge_unique_urls
from .telegraph import fetch_telegraph_page
from .telethon_engine import (
    _classify_telethon_msg,
    _extract_inline_button_urls_from_telethon_msg,
    _extract_telegraph_urls_from_telethon_msg,
    _media_key as _telethon_media_key,
    _sender_key_telethon,
    get_telethon_session_path,
    has_telethon_session,
)
from .thumbs import ThumbnailCache


def compute_manifest_hash(items: Sequence[Dict[str, Any]]) -> str:
    """Compute a deterministic SHA-256 fingerprint over locked manifest candidate items (Safety Guard #7)."""
    canonical = [
        {
            "item_id": str(it.get("item_id") or ""),
            "origin": str(it.get("origin") or ""),
            "source_chat_id": str(it.get("source_chat_id") or ""),
            "msg_id": int(it.get("msg_id") or 0),
            "media_key": str(it.get("media_key") or ""),
            "size_bytes": int(it.get("size_bytes") or 0),
            "url": str(it.get("url") or ""),
        }
        for it in sorted(items, key=lambda x: (str(x.get("origin") or ""), int(x.get("msg_id") or 0), str(x.get("item_id") or "")))
    ]
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def compute_confirmation_version(
    ordered_items: Sequence[Dict[str, Any]],
    *,
    scope: str = "",
    target_dir: str = "",
    category_override: str = "",
    make_cbz: bool = True,
    make_pdf: bool = False,
    keep_folder: bool = True,
) -> str:
    """Order-sensitive confirmation fingerprint (reordering pages or changing target/packaging yields a new version)."""
    payload = {
        "ordered_ids": [str(it.get("item_id") or "") for it in ordered_items],
        "scope": str(scope or ""),
        "target_dir": str(target_dir or ""),
        "category_override": str(category_override or ""),
        "make_cbz": bool(make_cbz),
        "make_pdf": bool(make_pdf),
        "keep_folder": bool(keep_folder),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _make_item_id(origin: str, msg_id: int, extra: str = "", source_chat_id: int = 0) -> str:
    if origin == "telegraph":
        digest = hashlib.sha256(extra.lower().encode("utf-8")).hexdigest()[:12]
        return f"tgph:{digest}"
    if extra:
        return f"{origin}:{extra}:{int(msg_id)}"
    if source_chat_id and origin == "comment_disambig":
        return f"comment:{int(source_chat_id)}:{int(msg_id)}"
    return f"{origin}:{int(msg_id)}"


def _build_tg_source_identity(
    *,
    is_private: bool,
    source_chat_id: int,
    chat_arg: str,
    origin: str,
    msg_id: int,
    media_key: str,
) -> str:
    scope_tag = "priv" if is_private else ("saved" if str(chat_arg).lower() == "saved" else "pub")
    chat_part = str(int(source_chat_id)) if int(source_chat_id or 0) else str(chat_arg or "").lower()
    mk_part = str(media_key or "none").lower()
    return f"tg:{scope_tag}:{chat_part}:{origin}:{int(msg_id)}:{mk_part}"


def _build_item_from_raw_msg(
    msg: Dict[str, Any],
    *,
    origin: str,
    chat_arg: str,
    is_private: bool,
    source_chat_id: int,
    anchor_post_id: int,
    thumb_cache: Optional[ThumbnailCache] = None,
) -> Optional[Dict[str, Any]]:
    """Convert a raw tdl exported Telegram message dict into a rich Visual Inspector item."""
    if not isinstance(msg, dict) or not isinstance(msg.get("id"), int):
        return None
    mid = int(msg["id"])
    kind = classify_media_message(msg)
    if kind in ("none", "other"):
        return None

    raw = msg.get("raw") if isinstance(msg.get("raw"), dict) else {}
    fname = _extract_message_filename(msg)
    if not fname:
        default_ext = {"image": ".jpg", "video": ".mp4", "novel": ".txt", "archive": ".zip"}.get(kind, ".bin")
        prefix = {"image": "page", "video": "video", "novel": "novel", "archive": "archive"}.get(kind, "file")
        fname = f"{prefix}_{mid}{default_ext}"
    ext = Path(fname).suffix.lower()

    media = _get_ci(raw, "Media", "media") if isinstance(raw, dict) else None
    doc = _get_ci(media, "Document", "document") if isinstance(media, dict) else None
    mime_type = str(_get_ci(doc, "MimeType", "mime_type", default="") or "").split(";", 1)[0].strip().lower() if isinstance(doc, dict) else ("image/jpeg" if kind == "image" else "")
    is_original_doc = bool(kind == "image" and isinstance(doc, dict))

    size_bytes, size_known = extract_message_size_bytes(msg)
    width, height, duration = extract_media_dimensions(msg)
    caption = str(msg.get("text") or "").strip()
    if not caption and isinstance(raw, dict):
        caption = str(_get_ci(raw, "Message", "message", default="") or "").strip()

    res_label, res_rank = classify_resolution(
        kind=kind,
        width=width,
        height=height,
        filename=fname,
        caption=caption,
        is_original_doc=is_original_doc,
    )

    sender = extract_message_sender_info(msg)
    mkey_tuple = exported_media_key(msg)
    media_key = f"{mkey_tuple[0]}:{mkey_tuple[1]}" if mkey_tuple else ""

    grouped_id_val = _get_ci(raw, "GroupedID", "grouped_id", default=0) or 0
    grouped_id = str(grouped_id_val) if grouped_id_val else ""

    reply_to_id = 0
    rep = _get_ci(raw, "ReplyTo", "reply_to")
    if isinstance(rep, dict):
        try:
            reply_to_id = int(_get_ci(rep, "ReplyToMsgID", "reply_to_msg_id", default=0) or 0)
        except (TypeError, ValueError):
            reply_to_id = 0

    date_val = int(msg.get("date") or 0)
    if not date_val and isinstance(raw, dict):
        try:
            date_val = int(_get_ci(raw, "Date", "date", default=0) or 0)
        except (TypeError, ValueError):
            date_val = 0

    stripped_bytes = extract_stripped_thumb_bytes(msg)
    thumb_data_url = ""
    if stripped_bytes:
        if thumb_cache is not None:
            s_key = f"tg_stripped:{chat_arg.lower()}:{origin}:{anchor_post_id}:{mid}"
            thumb_cache.put_bytes(s_key, stripped_bytes)
        thumb_data_url = extract_stripped_thumb_data_url(msg)

    if origin == "comment" and anchor_post_id > 0:
        item_url = build_comment_jump_url(chat_arg, anchor_post_id, mid, is_private=is_private)
    elif chat_arg.lower() == "saved":
        item_url = f"tg://saved/{mid}"
    elif is_private:
        item_url = f"https://t.me/c/{chat_arg}/{mid}"
    else:
        item_url = f"https://t.me/{chat_arg}/{mid}"

    hd_thumb_api = (
        f"/api/thumbs/telegram?chat={chat_arg}&msg_id={mid}&origin={origin}"
        f"&anchor={anchor_post_id}&private={1 if is_private else 0}"
    )

    return {
        "item_id": _make_item_id(origin, mid),
        "origin": origin,
        "source_chat_id": int(source_chat_id or 0),
        "source_chat_id_str": str(int(source_chat_id or 0)),
        "source_identity": _build_tg_source_identity(
            is_private=bool(is_private),
            source_chat_id=int(source_chat_id or 0),
            chat_arg=chat_arg,
            origin=origin,
            msg_id=mid,
            media_key=media_key,
        ),
        "chat": chat_arg,
        "is_private": bool(is_private),
        "anchor_post_id": int(anchor_post_id or 0),
        "msg_id": mid,
        "msg_id_str": str(mid),
        "grouped_id": grouped_id,
        "reply_to_msg_id": reply_to_id,
        "kind": kind,
        "filename": fname,
        "ext": ext,
        "mime_type": mime_type,
        "is_original_doc": is_original_doc,
        "size_bytes": int(size_bytes),
        "size_known": bool(size_known),
        "width": int(width),
        "height": int(height),
        "duration_sec": int(duration),
        "resolution_label": res_label,
        "resolution_rank": res_rank,
        "sender_key": sender["sender_key"],
        "sender_label": sender["sender_label"],
        "date": date_val,
        "caption": caption[:240],
        "media_key": media_key,
        "thumb_url": thumb_data_url,
        "hd_thumb_url": hd_thumb_api,
        "url": item_url,
        "already_downloaded": False,
        "existing_comic_id": None,
        "existing_comic_title": "",
        "existing_match_type": "",
        "existing_local_path": "",
    }


def _build_item_from_telethon_msg(
    msg: Any,
    *,
    origin: str,
    chat_arg: str,
    is_private: bool,
    source_chat_id: int,
    anchor_post_id: int,
    thumb_cache: Optional[ThumbnailCache] = None,
) -> Optional[Dict[str, Any]]:
    """Convert a Telethon Message object into a rich Visual Inspector item."""
    if msg is None or not getattr(msg, "id", None):
        return None
    mid = int(msg.id)
    kind = _classify_telethon_msg(msg)
    if kind in ("none", "other"):
        return None

    file_obj = getattr(msg, "file", None)
    doc = getattr(msg, "document", None)
    photo = getattr(msg, "photo", None)
    fname = str(getattr(file_obj, "name", "") or "").strip()
    if not fname:
        default_ext = {"image": ".jpg", "video": ".mp4", "novel": ".txt", "archive": ".zip"}.get(kind, ".bin")
        prefix = {"image": "page", "video": "video", "novel": "novel", "archive": "archive"}.get(kind, "file")
        fname = f"{prefix}_{mid}{default_ext}"
    ext = Path(fname).suffix.lower()
    mime_type = str(getattr(doc, "mime_type", "") or getattr(file_obj, "mime_type", "") or "").split(";", 1)[0].strip().lower()
    is_original_doc = bool(kind == "image" and doc is not None)

    size_bytes = 0
    size_known = False
    if doc is not None and getattr(doc, "size", None):
        size_bytes = int(doc.size)
        size_known = size_bytes > 0
    elif file_obj is not None and getattr(file_obj, "size", None):
        size_bytes = int(file_obj.size)
        size_known = size_bytes > 0
    elif photo is not None and getattr(photo, "sizes", None):
        best = 0
        for sz in photo.sizes:
            prog = getattr(sz, "sizes", None)
            if isinstance(prog, list) and prog:
                best = max(best, max(int(x or 0) for x in prog))
            s_val = getattr(sz, "size", None)
            if isinstance(s_val, int) and s_val > best:
                best = s_val
        if best > 0:
            size_bytes = best
            size_known = True

    width = int(getattr(file_obj, "width", 0) or 0)
    height = int(getattr(file_obj, "height", 0) or 0)
    duration = int(float(getattr(file_obj, "duration", 0) or 0))
    caption = str(getattr(msg, "raw_text", None) or getattr(msg, "message", None) or "").strip()

    res_label, res_rank = classify_resolution(
        kind=kind,
        width=width,
        height=height,
        filename=fname,
        caption=caption,
        is_original_doc=is_original_doc,
    )

    s_key = _sender_key_telethon(msg)
    post_author = str(getattr(msg, "post_author", "") or "").strip()
    if post_author:
        s_label = post_author
    elif s_key == "anon_channel":
        s_label = "频道主 / 匿名管理员"
    elif s_key.startswith("channel:"):
        s_label = f"频道身份 ({s_key.split(':', 1)[1]})"
    elif s_key.startswith("user:"):
        s_label = f"用户 #{s_key.split(':', 1)[1]}"
    else:
        s_label = "未知发布者"

    mk_tuple = _telethon_media_key(msg)
    media_key = f"{mk_tuple[0].capitalize()}:{mk_tuple[1]}" if mk_tuple else ""

    gid_val = getattr(msg, "grouped_id", None)
    grouped_id = str(gid_val) if gid_val else ""

    reply_to_id = 0
    rep = getattr(msg, "reply_to", None)
    if rep is not None and getattr(rep, "reply_to_msg_id", None):
        reply_to_id = int(rep.reply_to_msg_id)

    date_obj = getattr(msg, "date", None)
    date_val = int(date_obj.timestamp()) if date_obj is not None else 0

    # Extract embedded stripped thumb from Telethon photo/doc sizes
    thumb_data_url = ""
    try:
        from .parser import expand_stripped_thumb
        import base64

        cand_thumbs = []
        if photo is not None and getattr(photo, "sizes", None):
            cand_thumbs.extend(photo.sizes)
        if doc is not None and getattr(doc, "thumbs", None):
            cand_thumbs.extend(doc.thumbs)
        for t in cand_thumbs:
            tb = getattr(t, "bytes", None)
            if isinstance(tb, (bytes, bytearray)) and len(tb) >= 3:
                expanded = expand_stripped_thumb(bytes(tb))
                if expanded:
                    if thumb_cache is not None:
                        thumb_cache.put_bytes(
                            f"tg_stripped:{chat_arg.lower()}:{origin}:{anchor_post_id}:{mid}",
                            expanded,
                        )
                    thumb_data_url = "data:image/jpeg;base64," + base64.b64encode(expanded).decode("ascii")
                    break
    except Exception:
        pass

    if origin == "comment" and anchor_post_id > 0:
        item_url = build_comment_jump_url(chat_arg, anchor_post_id, mid, is_private=is_private)
    elif chat_arg.lower() == "saved":
        item_url = f"tg://saved/{mid}"
    elif is_private:
        item_url = f"https://t.me/c/{chat_arg}/{mid}"
    else:
        item_url = f"https://t.me/{chat_arg}/{mid}"

    hd_thumb_api = (
        f"/api/thumbs/telegram?chat={chat_arg}&msg_id={mid}&origin={origin}"
        f"&anchor={anchor_post_id}&private={1 if is_private else 0}"
    )

    return {
        "item_id": _make_item_id(origin, mid),
        "origin": origin,
        "source_chat_id": int(source_chat_id or 0),
        "source_chat_id_str": str(int(source_chat_id or 0)),
        "source_identity": _build_tg_source_identity(
            is_private=bool(is_private),
            source_chat_id=int(source_chat_id or 0),
            chat_arg=chat_arg,
            origin=origin,
            msg_id=mid,
            media_key=media_key,
        ),
        "chat": chat_arg,
        "is_private": bool(is_private),
        "anchor_post_id": int(anchor_post_id or 0),
        "msg_id": mid,
        "msg_id_str": str(mid),
        "grouped_id": grouped_id,
        "reply_to_msg_id": reply_to_id,
        "kind": kind,
        "filename": fname,
        "ext": ext,
        "mime_type": mime_type,
        "is_original_doc": is_original_doc,
        "size_bytes": int(size_bytes),
        "size_known": bool(size_known),
        "width": width,
        "height": height,
        "duration_sec": duration,
        "resolution_label": res_label,
        "resolution_rank": res_rank,
        "sender_key": s_key,
        "sender_label": s_label,
        "date": date_val,
        "caption": caption[:240],
        "media_key": media_key,
        "thumb_url": thumb_data_url,
        "hd_thumb_url": hd_thumb_api,
        "url": item_url,
        "already_downloaded": False,
        "existing_comic_id": None,
        "existing_comic_title": "",
        "existing_match_type": "",
        "existing_local_path": "",
    }


def _annotate_library_downloaded_status(
    items: List[Dict[str, Any]],
    *,
    library: Optional[ComicLibrary],
    chat_candidates: Sequence[str],
    source_chat_ids: Sequence[str],
    post_id: int,
    has_comment_target: bool = False,
) -> None:
    if library is None or not items:
        return
    msg_ids = [int(it["msg_id"]) for it in items if int(it.get("msg_id") or 0) > 0]
    media_keys = [str(it["media_key"]) for it in items if it.get("media_key")]
    lookup = library.find_downloaded_assets(
        chat_keys=chat_candidates,
        source_chat_ids=source_chat_ids,
        msg_ids=msg_ids,
        media_keys=media_keys,
    )
    by_msg = lookup.get("by_msg") or {}
    by_source_msg = lookup.get("by_source_msg") or {}
    by_mk = lookup.get("by_media_key") or {}

    # Fallback post-level match for pre-v2 comics downloaded before file-level ledger existed
    post_fallback = None
    if not has_comment_target and post_id > 0:
        recs = library.find_sources([(c, post_id) for c in chat_candidates if c])
        for c in chat_candidates:
            rec = recs.get((c.lower(), int(post_id)))
            if rec and library.available_source(rec):
                post_fallback = rec
                break

    for it in items:
        mid = int(it.get("msg_id") or 0)
        src_cid = str(it.get("source_chat_id") or "").strip()
        mk = str(it.get("media_key") or "")
        # Strict (source_chat_id, msg_id) match first so two different groups sharing a msg_id never collide!
        hit = None
        if src_cid and src_cid != "0":
            hit = by_source_msg.get((src_cid, mid)) or by_source_msg.get(("", mid))
        else:
            hit = by_msg.get(mid)
        if not hit and mk:
            hit = by_mk.get(mk)
        if hit:
            it["already_downloaded"] = True
            it["existing_comic_id"] = hit.get("comic_id")
            it["existing_comic_title"] = hit.get("title") or ""
            it["existing_match_type"] = hit.get("match_type") or "ledger"
            it["existing_local_path"] = str(hit.get("local_path") or "")
        elif post_fallback is not None and not by_msg and not by_mk:
            # Only apply legacy post-level fallback when no file-level ledger exists yet for this post
            it["already_downloaded"] = True
            it["existing_comic_id"] = post_fallback.id
            it["existing_comic_title"] = post_fallback.title
            it["existing_match_type"] = "legacy_post"


class SnapshotStore:
    """SQLite store for immutable InspectSnapshots (supports Cart locking & drift verification)."""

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
                    CREATE TABLE IF NOT EXISTS inspect_snapshots (
                        snapshot_id TEXT PRIMARY KEY,
                        target_key TEXT NOT NULL,
                        canonical_url TEXT NOT NULL,
                        manifest_hash TEXT NOT NULL,
                        resolved_at REAL NOT NULL,
                        payload_json TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_snapshots_target ON inspect_snapshots (target_key, resolved_at DESC)"
                )
                conn.commit()
            finally:
                conn.close()

    def save(self, snapshot: Dict[str, Any]) -> str:
        sid = str(snapshot.get("snapshot_id") or uuid.uuid4().hex[:14])
        snapshot["snapshot_id"] = sid
        tkey = str(snapshot.get("target_key") or "")
        curl = str(snapshot.get("canonical_url") or "")
        mhash = str(snapshot.get("manifest_hash") or "")
        resolved_at = float(snapshot.get("resolved_at") or time.time())
        payload_json = json.dumps(snapshot, ensure_ascii=False)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO inspect_snapshots
                    (snapshot_id, target_key, canonical_url, manifest_hash, resolved_at, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (sid, tkey, curl, mhash, resolved_at, payload_json),
                )
                # Keep snapshot table tidy (keep latest 500)
                conn.execute(
                    """
                    DELETE FROM inspect_snapshots WHERE snapshot_id NOT IN (
                        SELECT snapshot_id FROM inspect_snapshots ORDER BY resolved_at DESC LIMIT 500
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()
        return sid

    def get(self, snapshot_id: str) -> Optional[Dict[str, Any]]:
        if not snapshot_id:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT payload_json FROM inspect_snapshots WHERE snapshot_id = ?",
                    (str(snapshot_id),),
                ).fetchone()
                if not row:
                    return None
                return json.loads(str(row["payload_json"]))
            except Exception:
                return None
            finally:
                conn.close()


def _make_demo_svg_thumb(label: str, bg: str, accent: str) -> str:
    import base64

    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="240" height="320" viewBox="0 0 240 320">'
        f'<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0%" stop-color="{bg}"/><stop offset="100%" stop-color="{accent}"/>'
        f'</linearGradient></defs>'
        f'<rect width="240" height="320" rx="16" fill="url(#g)"/>'
        f'<rect x="18" y="22" width="204" height="276" rx="12" fill="rgba(15,23,42,0.22)" stroke="rgba(255,255,255,0.28)"/>'
        f'<text x="120" y="164" text-anchor="middle" fill="#ffffff" font-family="sans-serif" font-size="22" font-weight="700">{label}</text>'
        f'</svg>'
    )
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")


def build_demo_inspection(
    raw_url: str,
    *,
    output_dir: Path,
    library: Optional[ComicLibrary] = None,
) -> Dict[str, Any]:
    """Generate a rich offline visual preview snapshot for demo/trial exploration without Telegram login."""
    low = (raw_url or "").strip().lower()
    if "anime" in low or "video" in low:
        title = "示例动画 第01-06集"
        channel_title = "示例动漫频道"
        chat = "demo_anime_channel"
        post_id = 8802
        items: List[Dict[str, Any]] = [
            {
                "item_id": "main_post:8802",
                "origin": "main_post",
                "source_chat_id": 900002,
                "chat": chat,
                "is_private": False,
                "anchor_post_id": post_id,
                "msg_id": 8802,
                "grouped_id": "",
                "reply_to_msg_id": 0,
                "kind": "image",
                "filename": "anime_poster.jpg",
                "ext": ".jpg",
                "mime_type": "image/jpeg",
                "is_original_doc": False,
                "size_bytes": 1_800_000,
                "size_known": True,
                "width": 1920,
                "height": 1080,
                "duration_sec": 0,
                "resolution_label": "高清图",
                "resolution_rank": 250,
                "sender_key": "anon_channel",
                "sender_label": "频道主 / 匿名管理员",
                "date": int(time.time()) - 3600,
                "caption": "示例动画 第01-06集 1080P 中日双语",
                "media_key": "Photo:demo_anime_cover",
                "thumb_url": _make_demo_svg_thumb("动画封面", "#1d4ed8", "#7c3aed"),
                "hd_thumb_url": "",
                "url": f"https://t.me/{chat}/{post_id}",
                "already_downloaded": False,
                "existing_comic_id": None,
                "existing_comic_title": "",
                "existing_match_type": "",
            }
        ]
        for ep in range(1, 7):
            items.append(
                {
                    "item_id": f"comment:{9100 + ep}",
                    "origin": "comment",
                    "source_chat_id": 990002,
                    "chat": chat,
                    "is_private": False,
                    "anchor_post_id": post_id,
                    "msg_id": 9100 + ep,
                    "grouped_id": "album_anime_ep",
                    "reply_to_msg_id": 8802,
                    "kind": "video",
                    "filename": f"示例动画_第{ep:02d}集_1080P.mp4",
                    "ext": ".mp4",
                    "mime_type": "video/mp4",
                    "is_original_doc": False,
                    "size_bytes": 700 * 1024 * 1024,
                    "size_known": True,
                    "width": 1920,
                    "height": 1080,
                    "duration_sec": 1440,
                    "resolution_label": "1080P",
                    "resolution_rank": 300,
                    "sender_key": "anon_channel",
                    "sender_label": "频道主 / 匿名管理员",
                    "date": int(time.time()) - 3500 + ep * 15,
                    "caption": f"第{ep:02d}集 1080P",
                    "media_key": f"Document:demo_anime_ep_{ep}",
                    "thumb_url": _make_demo_svg_thumb(f"EP{ep:02d} 1080P", "#0f766e", "#2563eb"),
                    "hd_thumb_url": "",
                    "url": build_comment_jump_url(chat, post_id, 9100 + ep),
                    "already_downloaded": False,
                    "existing_comic_id": None,
                    "existing_comic_title": "",
                    "existing_match_type": "",
                }
            )
    else:
        title = "晴空物语 第01-12话"
        channel_title = "示例漫画频道"
        chat = "demo_comic_channel"
        post_id = 8801
        now_ts = int(time.time())
        items = []
        # 3 cover photos in main post
        for i in range(1, 4):
            items.append(
                {
                    "item_id": f"main_post:{post_id + i - 1}",
                    "origin": "main_post",
                    "source_chat_id": 900001,
                    "chat": chat,
                    "is_private": False,
                    "anchor_post_id": post_id,
                    "msg_id": post_id + i - 1,
                    "grouped_id": "demo_cover_album",
                    "reply_to_msg_id": 0,
                    "kind": "image",
                    "filename": f"cover_{i:02d}.jpg",
                    "ext": ".jpg",
                    "mime_type": "image/jpeg",
                    "is_original_doc": False,
                    "size_bytes": 1_700_000,
                    "size_known": True,
                    "width": 1400,
                    "height": 2000,
                    "duration_sec": 0,
                    "resolution_label": "高清图",
                    "resolution_rank": 250,
                    "sender_key": "anon_channel",
                    "sender_label": "频道主 / 匿名管理员",
                    "date": now_ts - 7200,
                    "caption": "📚 晴空物语 第01-12话 · 全彩高清（正文在评论区）" if i == 1 else "",
                    "media_key": f"Photo:demo_cover_{i}",
                    "thumb_url": _make_demo_svg_thumb(f"封面 {i}", "#2563eb", "#4f46e5"),
                    "hd_thumb_url": "",
                    "url": f"https://t.me/{chat}/{post_id + i - 1}",
                    "already_downloaded": False,
                    "existing_comic_id": None,
                    "existing_comic_title": "",
                    "existing_match_type": "",
                }
            )
        # 18 main comic pages (representing 120-page workflow in crisp demo form)
        for p in range(1, 19):
            items.append(
                {
                    "item_id": f"comment:{50000 + p}",
                    "origin": "comment",
                    "source_chat_id": 990001,
                    "chat": chat,
                    "is_private": False,
                    "anchor_post_id": post_id,
                    "msg_id": 50000 + p,
                    "grouped_id": f"demo_comic_album_{(p - 1) // 6 + 1}",
                    "reply_to_msg_id": post_id,
                    "kind": "image",
                    "filename": f"qingkong_p{p:03d}.jpg",
                    "ext": ".jpg",
                    "mime_type": "image/jpeg",
                    "is_original_doc": True,
                    "size_bytes": 2_400_000,
                    "size_known": True,
                    "width": 1600,
                    "height": 2280,
                    "duration_sec": 0,
                    "resolution_label": "原图",
                    "resolution_rank": 350,
                    "sender_key": "anon_channel",
                    "sender_label": "频道主 / 匿名管理员",
                    "date": now_ts - 7100 + p * 3,
                    "caption": f"第{(p - 1) // 6 + 1:02d}话" if (p - 1) % 6 == 0 else "",
                    "media_key": f"Document:demo_page_{p}",
                    "thumb_url": _make_demo_svg_thumb(f"第{p}页", "#0ea5e9", "#6366f1"),
                    "hd_thumb_url": "",
                    "url": build_comment_jump_url(chat, post_id, 50000 + p),
                    "already_downloaded": False,
                    "existing_comic_id": None,
                    "existing_comic_title": "",
                    "existing_match_type": "",
                }
            )
        # 6 comment supplement pages from co-uploader
        for s in range(1, 7):
            items.append(
                {
                    "item_id": f"comment:{50100 + s}",
                    "origin": "comment",
                    "source_chat_id": 990001,
                    "chat": chat,
                    "is_private": False,
                    "anchor_post_id": post_id,
                    "msg_id": 50100 + s,
                    "grouped_id": "demo_supp_album",
                    "reply_to_msg_id": post_id,
                    "kind": "image",
                    "filename": f"supplement_extra_{s:02d}.jpg",
                    "ext": ".jpg",
                    "mime_type": "image/jpeg",
                    "is_original_doc": False,
                    "size_bytes": 2_000_000,
                    "size_known": True,
                    "width": 1440,
                    "height": 2048,
                    "duration_sec": 0,
                    "resolution_label": "高清图",
                    "resolution_rank": 250,
                    "sender_key": "user:10086",
                    "sender_label": "补档管理 #10086",
                    "date": now_ts - 6800 + s * 4,
                    "caption": "评论区补充番外页" if s == 1 else "",
                    "media_key": f"Photo:demo_supp_{s}",
                    "thumb_url": _make_demo_svg_thumb(f"补充 {s}", "#059669", "#0ea5e9"),
                    "hd_thumb_url": "",
                    "url": build_comment_jump_url(chat, post_id, 50100 + s),
                    "already_downloaded": False,
                    "existing_comic_id": None,
                    "existing_comic_title": "",
                    "existing_match_type": "",
                }
            )
        # 2 random reader images
        for r in range(1, 3):
            items.append(
                {
                    "item_id": f"comment:{50200 + r}",
                    "origin": "comment",
                    "source_chat_id": 990001,
                    "chat": chat,
                    "is_private": False,
                    "anchor_post_id": post_id,
                    "msg_id": 50200 + r,
                    "grouped_id": "",
                    "reply_to_msg_id": post_id,
                    "kind": "image",
                    "filename": f"reader_meme_{r}.jpg",
                    "ext": ".jpg",
                    "mime_type": "image/jpeg",
                    "is_original_doc": False,
                    "size_bytes": 380_000,
                    "size_known": True,
                    "width": 640,
                    "height": 640,
                    "duration_sec": 0,
                    "resolution_label": "压缩图",
                    "resolution_rank": 150,
                    "sender_key": f"user:9900{r}",
                    "sender_label": f"路人读者 #{9900 + r}",
                    "date": now_ts - 6400 + r * 30,
                    "caption": "感谢分享！",
                    "media_key": f"Photo:demo_reader_{r}",
                    "thumb_url": _make_demo_svg_thumb(f"路人图 {r}", "#475569", "#64748b"),
                    "hd_thumb_url": "",
                    "url": build_comment_jump_url(chat, post_id, 50200 + r),
                    "already_downloaded": False,
                    "existing_comic_id": None,
                    "existing_comic_title": "",
                    "existing_match_type": "",
                }
            )
        # 1 promo video
        items.append(
            {
                "item_id": "comment:50301",
                "origin": "comment",
                "source_chat_id": 990001,
                "chat": chat,
                "is_private": False,
                "anchor_post_id": post_id,
                "msg_id": 50301,
                "grouped_id": "",
                "reply_to_msg_id": post_id,
                "kind": "video",
                "filename": "频道导航推广.mp4",
                "ext": ".mp4",
                "mime_type": "video/mp4",
                "is_original_doc": False,
                "size_bytes": 18_000_000,
                "size_known": True,
                "width": 1280,
                "height": 720,
                "duration_sec": 25,
                "resolution_label": "720P",
                "resolution_rank": 200,
                "sender_key": "user:77777",
                "sender_label": "推广机器人 #77777",
                "date": now_ts - 6200,
                "caption": "备用频道防走丢导航加群",
                "media_key": "Document:demo_promo_vid",
                "thumb_url": _make_demo_svg_thumb("疑似推广", "#b45309", "#dc2626"),
                "hd_thumb_url": "",
                "url": build_comment_jump_url(chat, post_id, 50301),
                "already_downloaded": False,
                "existing_comic_id": None,
                "existing_comic_title": "",
                "existing_match_type": "",
            }
        )
        # 1 archive
        items.append(
            {
                "item_id": "comment:50401",
                "origin": "comment",
                "source_chat_id": 990001,
                "chat": chat,
                "is_private": False,
                "anchor_post_id": post_id,
                "msg_id": 50401,
                "grouped_id": "",
                "reply_to_msg_id": post_id,
                "kind": "archive",
                "filename": "晴空物语_全集打包.zip",
                "ext": ".zip",
                "mime_type": "application/zip",
                "is_original_doc": False,
                "size_bytes": 320 * 1024 * 1024,
                "size_known": True,
                "width": 0,
                "height": 0,
                "duration_sec": 0,
                "resolution_label": "",
                "resolution_rank": 0,
                "sender_key": "anon_channel",
                "sender_label": "频道主 / 匿名管理员",
                "date": now_ts - 6100,
                "caption": "网盘分卷压缩包",
                "media_key": "Document:demo_archive",
                "thumb_url": _make_demo_svg_thumb("ZIP 压缩包", "#6d28d9", "#4338ca"),
                "hd_thumb_url": "",
                "url": build_comment_jump_url(chat, post_id, 50401),
                "already_downloaded": False,
                "existing_comic_id": None,
                "existing_comic_title": "",
                "existing_match_type": "",
            }
        )

    smart = annotate_and_group_items(items)
    chap = parse_chapter_info(title)
    selection = compute_scope_selection(items, scope="post_and_comments", target_post_id=post_id)
    cls_res = classify_comic(title=title, caption=title, channel=channel_title, page_count=len(items))
    target_dir = resolve_target_dir(output_dir, cls_res, mode="smart", channel=channel_title)

    return {
        "snapshot_id": f"demo_{uuid.uuid4().hex[:10]}",
        "is_demo": True,
        "target_key": f"{chat}:{post_id}:0",
        "canonical_url": f"https://t.me/{chat}/{post_id}",
        "raw_url": raw_url,
        "title": title,
        "caption": "示例数据：展示「点击评论跳转 → 展开评论区相册 → 分组预览 → 清单锁定」完整交互流程。",
        "channel_title": channel_title,
        "chat": chat,
        "is_private": False,
        "post_id": post_id,
        "anchor_post_id": post_id,
        "comment_id": None,
        "topic_id": None,
        "source_chat_id": 900001,
        "discussion_chat_id": 990001,
        "comment_jump_status": "ok",
        "comment_jump_note": "已自动跨帖跳入评论区（共发现 42 条评论，含未加入私密讨论组跨群穿透演示）",
        "private_discussion_detected": True,
        "expected_replies": 42,
        "total_comments_scanned": 42,
        "date": int(time.time()) - 7200,
        "chapter_info": chap.to_dict(),
        "suggested_category": cls_res.category,
        "suggested_target_dir": str(target_dir / title),
        "items": items,
        "total_items": len(items),
        "groups": smart["groups"],
        "comment_clusters": smart["comment_clusters"],
        "uploader_info": smart["uploader_info"],
        "default_scope": "post_and_comments",
        "available_scopes": [
            {"id": sid, "label": SCOPE_LABELS[sid]} for sid in VALID_DOWNLOAD_SCOPES
        ],
        "selection": selection,
        "comment_album_hint": None,
        "warnings": [],
        "manifest_hash": compute_manifest_hash(items),
        "resolved_at": time.time(),
        "engine_used": "demo",
    }


def _inspect_via_telethon(
    *,
    project_root: Path,
    link: ParsedLink,
    proxy: str,
    api_id: str,
    api_hash: str,
    thumb_cache: Optional[ThumbnailCache],
    resume_cursor: Optional[int] = None,
    max_comment_budget: int = 1200,
) -> Dict[str, Any]:
    """Inspect a Telegram post + comment thread directly via Telethon (supports unjoined private discussion groups)."""

    async def _run() -> Dict[str, Any]:
        from telethon import TelegramClient  # type: ignore
        from telethon.tl.types import PeerChannel  # type: ignore

        session_base = get_telethon_session_path(project_root)
        proxy_tuple = parse_proxy_for_telethon(proxy)
        client = TelegramClient(
            str(session_base),
            int(api_id),
            api_hash.strip(),
            proxy=proxy_tuple,
            flood_sleep_threshold=20,
            connection_retries=3,
            retry_delay=1,
            request_retries=3,
        )
        try:
            await asyncio.wait_for(client.connect(), timeout=20.0)
            if not await client.is_user_authorized():
                raise NotLoggedInError("Telethon 尚未登录。")

            is_saved = bool(link.is_saved_direct)
            if is_saved:
                entity: Any = await client.get_entity("me")
                channel_title = "收藏夹 (Saved Messages)"
            elif link.is_private:
                try:
                    entity = await client.get_entity(PeerChannel(int(link.chat)))
                except Exception:
                    await client.get_dialogs()
                    entity = await client.get_entity(PeerChannel(int(link.chat)))
                channel_title = getattr(entity, "title", None) or f"私有频道 {link.chat}"
            else:
                entity = await client.get_entity(link.chat)
                channel_title = getattr(entity, "title", None) or getattr(entity, "username", None) or link.chat

            source_chat_id = int(getattr(entity, "id", 0) or 0)
            post = await client.get_messages(entity, ids=link.post_id)
            if post is None:
                raise TdlError(f"未找到帖子 #{link.post_id}，可能已被删除或当前账号无访问权限。")

            if getattr(post, "grouped_id", None):
                nearby = await client.get_messages(
                    entity,
                    ids=list(range(max(1, link.post_id - 10), link.post_id + 11)),
                )
                siblings = [m for m in (nearby or []) if m and getattr(m, "grouped_id", None) == post.grouped_id]
                if not any(m.id == post.id for m in siblings):
                    siblings.append(post)
                siblings.sort(key=lambda m: m.id)
            else:
                siblings = [post]

            caption = ""
            anchors: List[Tuple[int, int]] = []
            expected_replies = 0
            telegraph_urls: List[str] = []
            inline_btn_urls: List[str] = []
            post_date = 0
            items: List[Dict[str, Any]] = []

            for m in siblings:
                if not caption and (getattr(m, "raw_text", None) or "").strip():
                    caption = (m.raw_text or "").strip()
                if not post_date and getattr(m, "date", None):
                    post_date = int(m.date.timestamp())
                telegraph_urls = _merge_unique_urls(telegraph_urls, _extract_telegraph_urls_from_telethon_msg(m))
                inline_btn_urls = _merge_unique_urls(inline_btn_urls, _extract_inline_button_urls_from_telethon_msg(m))
                rep = getattr(m, "replies", None)
                if rep and getattr(rep, "comments", False):
                    rc = int(getattr(rep, "replies", 0) or 0)
                    anchors.append((rc, m.id))
                    expected_replies = max(expected_replies, rc)
                item = _build_item_from_telethon_msg(
                    m,
                    origin="main_post",
                    chat_arg=link.chat,
                    is_private=link.is_private,
                    source_chat_id=source_chat_id,
                    anchor_post_id=link.post_id,
                    thumb_cache=thumb_cache,
                )
                if item:
                    items.append(item)

            anchors.sort(key=lambda x: (-x[0], x[1]))
            anchor_ids = [mid for _, mid in anchors]
            if link.post_id not in anchor_ids:
                anchor_ids.append(link.post_id)
            for sib in siblings:
                if int(sib.id) not in anchor_ids:
                    anchor_ids.append(int(sib.id))

            used_anchor = anchor_ids[0]
            discussion_chat_id = 0
            total_comments = 0
            comment_jump_status = "none"
            comment_jump_note = ""
            warnings: List[str] = []
            scan_diagnostics: Dict[str, Any] = {
                "status": "none",
                "stop_reason": "complete",
                "has_next": False,
                "last_cursor": int(resume_cursor or 0),
                "dedup_msg_count": 0,
                "media_candidates": 0,
                "expected_replies": int(expected_replies),
                "total_comments_scanned": 0,
                "anchors_total": len(anchor_ids),
                "anchors_probed": 0,
                "anchor_limit_hit": False,
                "text_only_comments": False,
                "incomplete_reason": "",
                "reason_detail": "",
            }

            if not is_saved:
                merged_comments: Dict[Tuple[int, int], Tuple[Any, int, int]] = {}
                best_disc_id = 0
                best_anchor = used_anchor
                best_media_cnt = -1
                seen_cursors: Set[Tuple[int, int]] = set()
                stop_reason = "complete"
                has_next = False
                last_cursor = int(resume_cursor or 0)
                last_err = ""
                eff_budget = max(50, int(max_comment_budget or 1200))

                for aid in anchor_ids[:6]:
                    scan_diagnostics["anchors_probed"] += 1
                    replies_buf: List[Any] = []
                    cur_anchor_last_id = int(resume_cursor or 0)
                    iter_kwargs: Dict[str, Any] = {"reply_to": aid, "reverse": True, "limit": eff_budget + 1}
                    if resume_cursor and int(resume_cursor) > 0:
                        iter_kwargs["min_id"] = int(resume_cursor)
                    try:
                        async for cm in client.iter_messages(entity, **iter_kwargs):
                            cm_id = int(getattr(cm, "id", 0) or 0)
                            if cm_id <= 0:
                                continue
                            if (aid, cm_id) in seen_cursors:
                                stop_reason = "duplicate_cursor"
                                has_next = True
                                scan_diagnostics["incomplete_reason"] = f"讨论区游标重复（消息 #{cm_id}），已安全停止并保留断点"
                                break
                            seen_cursors.add((aid, cm_id))
                            if len(replies_buf) >= eff_budget:
                                stop_reason = "budget"
                                has_next = True
                                scan_diagnostics["incomplete_reason"] = f"已达单次评论扫描预算（{eff_budget} 条），可从游标 #{cur_anchor_last_id} 继续"
                                break
                            replies_buf.append(cm)
                            if cm_id > cur_anchor_last_id:
                                cur_anchor_last_id = cm_id
                    except Exception as exc:
                        exc_name = type(exc).__name__.lower()
                        exc_msg = str(exc)
                        last_err = exc_msg
                        if "floodwait" in exc_name or "flood" in exc_msg.lower():
                            stop_reason = "flood_wait"
                            has_next = True
                            comment_jump_status = "error"
                            comment_jump_note = f"评论区触发限流（FloodWait）：{exc_msg}"
                        elif "timeout" in exc_name or "timeout" in exc_msg.lower():
                            stop_reason = "timeout"
                            has_next = True
                            comment_jump_status = "error"
                            comment_jump_note = f"评论区扫描超时：{exc_msg}"
                        elif "private" in exc_msg.lower() or "forbidden" in exc_msg.lower() or "restricted" in exc_msg.lower():
                            stop_reason = "inaccessible"
                            comment_jump_status = "private_discussion"
                            comment_jump_note = f"评论区不可访问：{exc_msg}"
                        else:
                            stop_reason = "error"
                            comment_jump_status = "error"
                            comment_jump_note = f"评论区读取受限：{exc_msg}"
                        scan_diagnostics["incomplete_reason"] = comment_jump_note
                        if cur_anchor_last_id > last_cursor:
                            last_cursor = cur_anchor_last_id
                        # Preserve any partial comments fetched before FloodWait/timeout!
                        if not replies_buf:
                            continue

                    if replies_buf:
                        if cur_anchor_last_id > last_cursor:
                            last_cursor = cur_anchor_last_id
                        first_peer = getattr(replies_buf[0], "peer_id", None)
                        disc_id = int(
                            getattr(first_peer, "channel_id", 0)
                            or getattr(first_peer, "chat_id", 0)
                            or 0
                        ) if first_peer is not None else 0
                        anchor_media_cnt = 0
                        for cm in replies_buf:
                            cm_peer = getattr(cm, "peer_id", None)
                            cm_disc = int(
                                getattr(cm_peer, "channel_id", 0)
                                or getattr(cm_peer, "chat_id", 0)
                                or disc_id
                                or 0
                            ) if cm_peer is not None else disc_id
                            key = (cm_disc, int(cm.id))
                            if key not in merged_comments:
                                merged_comments[key] = (cm, cm_disc, int(aid))
                            if _classify_telethon_msg(cm) not in ("none", "other"):
                                anchor_media_cnt += 1
                        if anchor_media_cnt > best_media_cnt:
                            best_media_cnt = anchor_media_cnt
                            best_disc_id = disc_id
                            best_anchor = int(aid)
                        # Do NOT stop early just because first anchor had text-only comments!
                        if (
                            anchor_media_cnt > 0
                            and len(merged_comments) >= max(1, int(expected_replies or 0))
                            and not has_next
                        ):
                            break

                used_anchor = best_anchor
                discussion_chat_id = best_disc_id
                ordered_entries = [merged_comments[k] for k in sorted(merged_comments, key=lambda x: (x[0], x[1]))]
                total_comments = len(ordered_entries)
                scan_diagnostics["dedup_msg_count"] = total_comments
                scan_diagnostics["total_comments_scanned"] = total_comments
                scan_diagnostics["last_cursor"] = last_cursor
                scan_diagnostics["has_next"] = has_next
                scan_diagnostics["stop_reason"] = stop_reason

                if ordered_entries:
                    comment_media_added = 0
                    distinct_disc_ids = {c_disc for _, c_disc, _ in ordered_entries if c_disc}
                    multi_disc = len(distinct_disc_ids) > 1
                    for cm, c_disc_id, c_anchor in ordered_entries:
                        telegraph_urls = _merge_unique_urls(
                            telegraph_urls,
                            _extract_telegraph_urls_from_telethon_msg(cm),
                        )
                        inline_btn_urls = _merge_unique_urls(
                            inline_btn_urls,
                            _extract_inline_button_urls_from_telethon_msg(cm),
                        )
                        c_item = _build_item_from_telethon_msg(
                            cm,
                            origin="comment",
                            chat_arg=link.chat,
                            is_private=link.is_private,
                            source_chat_id=c_disc_id or discussion_chat_id or source_chat_id,
                            anchor_post_id=c_anchor or used_anchor,
                            thumb_cache=thumb_cache,
                        )
                        if c_item:
                            if multi_disc and c_disc_id:
                                c_item["item_id"] = _make_item_id("comment_disambig", int(cm.id), source_chat_id=c_disc_id)
                            items.append(c_item)
                            comment_media_added += 1
                    scan_diagnostics["media_candidates"] = comment_media_added
                    if has_next or stop_reason in ("budget", "duplicate_cursor", "flood_wait", "timeout"):
                        comment_jump_status = "partial"
                        scan_diagnostics["status"] = "partial"
                        comment_jump_note = scan_diagnostics["incomplete_reason"] or (
                            f"已通过 Telethon 扫描 {total_comments} 条评论，因 {stop_reason} 暂停（可从游标 #{last_cursor} 续扫）"
                        )
                        warnings.append(comment_jump_note)
                    elif expected_replies > 0 and total_comments < expected_replies:
                        comment_jump_status = "truncated"
                        scan_diagnostics["status"] = "truncated"
                        scan_diagnostics["stop_reason"] = "truncated"
                        scan_diagnostics["has_next"] = True
                        comment_jump_note = f"预期 {expected_replies} 条回复，实际仅扫到 {total_comments} 条，评论区可能被截断"
                        scan_diagnostics["incomplete_reason"] = comment_jump_note
                        warnings.append(comment_jump_note)
                    else:
                        comment_jump_status = "ok"
                        comment_jump_note = f"已通过 Telethon 评论接口直连跳入讨论区（读取 {total_comments} 条评论，发现 {comment_media_added} 个媒体）"
                        if comment_media_added == 0 and not telegraph_urls:
                            scan_diagnostics["status"] = "text_only"
                            scan_diagnostics["text_only_comments"] = True
                        else:
                            scan_diagnostics["status"] = "complete"
                elif comment_jump_status in ("error", "private_discussion"):
                    scan_diagnostics["status"] = "permission_denied" if comment_jump_status == "private_discussion" else "error"
                    warnings.append(comment_jump_note or last_err)
                elif expected_replies > 0:
                    comment_jump_status = "empty"
                    comment_jump_note = f"帖子显示有 {expected_replies} 条回复，但本次扫描到 0 条"
                    scan_diagnostics["status"] = "empty"
                    scan_diagnostics["stop_reason"] = "empty"
                    scan_diagnostics["incomplete_reason"] = comment_jump_note
                    warnings.append(comment_jump_note)
                else:
                    comment_jump_status = "no_comments"
                    scan_diagnostics["status"] = "no_comments"
                    comment_jump_note = "该帖子无评论回复"

            scan_diagnostics["reason_detail"] = scan_diagnostics.get("incomplete_reason") or comment_jump_note

            # Also surface Telegraph/Teletype URLs found in text or buttons as selectable items
            article_urls = _merge_unique_urls(telegraph_urls, _filter_article_urls(inline_btn_urls))
            for turl in article_urls:
                items.append(
                    {
                        "item_id": _make_item_id("telegraph", 0, turl),
                        "origin": "telegraph",
                        "source_chat_id": 0,
                        "source_chat_id_str": "0",
                        "source_identity": f"tgph_link:{hashlib.sha256(turl.lower().encode('utf-8')).hexdigest()[:16]}",
                        "chat": link.chat,
                        "is_private": False,
                        "anchor_post_id": used_anchor,
                        "msg_id": 0,
                        "grouped_id": "",
                        "reply_to_msg_id": 0,
                        "kind": "telegraph",
                        "filename": turl.rsplit("/", 1)[-1] or "telegraph_article",
                        "ext": ".html",
                        "mime_type": "text/html",
                        "is_original_doc": False,
                        "size_bytes": 0,
                        "size_known": False,
                        "width": 0,
                        "height": 0,
                        "duration_sec": 0,
                        "resolution_label": "外链图集",
                        "resolution_rank": 0,
                        "sender_key": "anon_channel",
                        "sender_label": "外链文章",
                        "date": post_date,
                        "caption": turl,
                        "media_key": f"Telegraph:{turl.lower()}",
                        "thumb_url": "",
                        "hd_thumb_url": "",
                        "url": turl,
                        "already_downloaded": False,
                        "existing_comic_id": None,
                        "existing_comic_title": "",
                        "existing_match_type": "",
                    }
                )

            fallback_title = f"saved_{link.post_id}" if is_saved else f"{link.chat}_{link.post_id}"
            title = _pick_title_from_caption(caption, fallback_title)
            return {
                "title": title,
                "caption": caption,
                "channel_title": channel_title,
                "source_chat_id": source_chat_id,
                "discussion_chat_id": discussion_chat_id,
                "anchor_post_id": used_anchor,
                "expected_replies": expected_replies,
                "total_comments_scanned": total_comments,
                "comment_jump_status": comment_jump_status,
                "comment_jump_note": comment_jump_note,
                "private_discussion_detected": comment_jump_status == "private_discussion",
                "date": post_date,
                "items": items,
                "engine_used": "telethon",
                "warnings": warnings,
                "scan_diagnostics": scan_diagnostics,
            }
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

    return asyncio.run(_run())


def _inspect_via_tdl(
    *,
    project_root: Path,
    link: ParsedLink,
    proxy: str,
    thumb_cache: Optional[ThumbnailCache],
    resume_cursor: Optional[int] = None,
) -> Dict[str, Any]:
    """Inspect a Telegram post + comment thread via `tdl chat export --raw` (zero api_id required!)."""
    tdl_engine.require_tdl_session(proxy)
    tdl = tdl_engine.find_tdl_binary(project_root)

    is_saved = bool(link.is_saved_direct)
    warnings: List[str] = []

    with tempfile.TemporaryDirectory(prefix="tg_inspect_") as tmp:
        work_dir = Path(tmp)
        cover_json = work_dir / "cover_raw.json"
        lo_id = max(1, link.post_id - 10)
        hi_id = link.post_id + 10

        if is_saved:
            cover_args = [
                "chat", "export", "-T", "id", "-i", f"{lo_id},{hi_id}",
                "--all", "--with-content", "--raw", "-o", str(cover_json),
            ]
        else:
            cover_args = [
                "chat", "export", "-c", link.chat, "-T", "id", "-i", f"{lo_id},{hi_id}",
                "--all", "--with-content", "--raw", "-o", str(cover_json),
            ]

        code, out = tdl_engine._run_tdl(tdl, cover_args, proxy=proxy, cwd=work_dir, echo_output=False)
        if code != 0 and link.is_private and not is_saved and tdl_engine._is_peer_resolve_error(out):
            tdl_engine._sync_peer_cache(tdl, proxy, work_dir, lambda _m: None, None)
            code, out = tdl_engine._run_tdl(tdl, cover_args, proxy=proxy, cwd=work_dir, echo_output=False)

        if code != 0 or not cover_json.exists():
            if tdl_engine._is_private_discussion_error(out):
                raise PrivateDiscussionError(f"无法读取该频道/帖子（无访问权限或未加入私有频道）：{out[-240:]}")
            raise TdlError(f"解析帖子 #{link.post_id} 失败：{out[-240:] or f'退出码 {code}'}")

        cover_data = tdl_engine._load_json(cover_json)
        all_cover_msgs = [
            m for m in (cover_data.get("messages") or [])
            if isinstance(m, dict) and isinstance(m.get("id"), int)
        ]
        by_id = {int(m["id"]): m for m in all_cover_msgs}
        target_msg = by_id.get(link.post_id)
        if target_msg is None and is_saved:
            raise TdlError(f"在收藏夹中未找到消息 #{link.post_id}，可能已被删除。")

        fallback_title = f"saved_{link.post_id}" if is_saved else f"{link.chat}_{link.post_id}"
        cover_info = extract_cover_info(cover_data, link.post_id, fallback_title)
        source_chat_id = int(cover_info.chat_id or cover_data.get("id") or 0)

        # Determine exact main-post album siblings
        group_msgs: List[Dict[str, Any]] = []
        if target_msg is not None:
            raw = target_msg.get("raw") if isinstance(target_msg.get("raw"), dict) else {}
            gid = _get_ci(raw, "GroupedID", "grouped_id", default=0) or 0
            if gid:
                group_msgs = [
                    m for m in all_cover_msgs
                    if isinstance(m.get("raw"), dict)
                    and (_get_ci(m["raw"], "GroupedID", "grouped_id", default=0) == gid)
                ]
            else:
                group_msgs = [target_msg]
        group_msgs.sort(key=lambda m: int(m["id"]))

        post_date = 0
        for m in group_msgs:
            d = int(m.get("date") or 0)
            if d > post_date:
                post_date = d

        items: List[Dict[str, Any]] = []
        for m in group_msgs:
            it = _build_item_from_raw_msg(
                m,
                origin="main_post",
                chat_arg=link.chat,
                is_private=link.is_private,
                source_chat_id=source_chat_id,
                anchor_post_id=link.post_id,
                thumb_cache=thumb_cache,
            )
            if it:
                items.append(it)

        main_telegraph_urls = _merge_unique_urls(
            list(cover_info.telegraph_urls),
            _filter_article_urls(list(cover_info.inline_button_urls)),
        )
        comment_telegraph_urls: List[str] = []

        # Automatic comment-jump (`42 条评论 >` -> `tdl chat export --reply <anchor_id>`)
        discussion_chat_id = 0
        used_anchor = cover_info.reply_anchor_ids[0] if cover_info.reply_anchor_ids else link.post_id
        total_comments = 0
        comment_jump_status = "none"
        comment_jump_note = ""
        private_discussion_detected = False
        anchor_budget = 8
        scan_diagnostics: Dict[str, Any] = {
            "status": "none",
            "stop_reason": "complete",
            "has_next": False,
            "last_cursor": int(resume_cursor or 0),
            "dedup_msg_count": 0,
            "media_candidates": 0,
            "expected_replies": int(cover_info.expected_replies or 0),
            "total_comments_scanned": 0,
            "anchors_total": len(cover_info.reply_anchor_ids),
            "anchors_probed": 0,
            "anchor_limit_hit": len(cover_info.reply_anchor_ids) > anchor_budget,
            "text_only_comments": False,
            "incomplete_reason": "",
            "reason_detail": "",
        }

        if not is_saved:
            comments_json = work_dir / "comments_raw.json"
            merged_comments: Dict[Tuple[int, int], Tuple[Dict[str, Any], int, int]] = {}
            best_disc_id = 0
            best_anchor = used_anchor
            best_media_count = -1
            best_count = 0
            last_err = ""
            probed_disc_anchors: Set[Tuple[int, int]] = set()
            had_error = False
            stop_reason = "complete"
            last_cursor = int(resume_cursor or 0)

            for anchor_id in cover_info.reply_anchor_ids[:anchor_budget]:
                scan_diagnostics["anchors_probed"] += 1
                if comments_json.exists():
                    comments_json.unlink()
                c_args = [
                    "chat", "export", "-c", link.chat, "--reply", str(anchor_id),
                    "--all", "--with-content", "--raw", "-o", str(comments_json),
                ]
                c_code, c_out = tdl_engine._run_tdl(tdl, c_args, proxy=proxy, cwd=work_dir, echo_output=False)
                if c_code != 0:
                    last_err = c_out
                    low_out = (c_out or "").lower()
                    if "no linked group" in low_out:
                        comment_jump_status = "no_comments"
                        comment_jump_note = "该频道未开启评论区"
                        scan_diagnostics["status"] = "no_comments"
                        scan_diagnostics["stop_reason"] = "no_comments"
                        break
                    had_error = True
                    if tdl_engine._is_private_discussion_error(c_out):
                        private_discussion_detected = True
                        stop_reason = "inaccessible"
                        scan_diagnostics["status"] = "permission_denied"
                        scan_diagnostics["incomplete_reason"] = "关联讨论组无访问权限（未加入私密群）"
                    elif "flood" in low_out:
                        stop_reason = "flood_wait"
                        scan_diagnostics["incomplete_reason"] = f"评论区拉取触发限流：{c_out[-120:]}"
                    elif "timeout" in low_out or "deadline" in low_out:
                        stop_reason = "timeout"
                        scan_diagnostics["incomplete_reason"] = f"评论区拉取超时：{c_out[-120:]}"
                    else:
                        stop_reason = "error"
                        scan_diagnostics["incomplete_reason"] = f"评论区跳转失败：{c_out[-120:]}"
                    continue

                data = tdl_engine._load_json(comments_json)
                disc_id = int(data.get("id") or 0)
                if (disc_id, int(anchor_id)) in probed_disc_anchors:
                    continue
                probed_disc_anchors.add((disc_id, int(anchor_id)))
                raw_comments = [
                    m for m in (data.get("messages") or [])
                    if isinstance(m, dict) and isinstance(m.get("id"), int) and m["id"] > 0
                ]
                anchor_media_cnt = 0
                for cm in raw_comments:
                    cm_id = int(cm["id"])
                    if cm_id > last_cursor:
                        last_cursor = cm_id
                    key = (disc_id, cm_id)
                    if key not in merged_comments:
                        merged_comments[key] = (cm, disc_id, int(anchor_id))
                    if classify_media_message(cm) not in ("none", "other"):
                        anchor_media_cnt += 1
                if anchor_media_cnt > best_media_count or (anchor_media_cnt == best_media_count and len(raw_comments) > best_count):
                    best_media_count = anchor_media_cnt
                    best_count = len(raw_comments)
                    best_disc_id = disc_id
                    best_anchor = int(anchor_id)
                # Do NOT stop early just because the first anchor returned text-only replies!
                if (
                    anchor_media_cnt > 0
                    and len(merged_comments) >= max(1, int(cover_info.expected_replies or 0))
                ):
                    break

            used_anchor = best_anchor
            discussion_chat_id = best_disc_id
            ordered_entries = [merged_comments[k] for k in sorted(merged_comments, key=lambda x: (x[0], x[1]))]
            best_comments = [entry[0] for entry in ordered_entries]
            total_comments = len(best_comments)
            scan_diagnostics["dedup_msg_count"] = total_comments
            scan_diagnostics["total_comments_scanned"] = total_comments
            scan_diagnostics["last_cursor"] = last_cursor

            if best_comments:
                comment_telegraph_urls = _merge_unique_urls(
                    extract_telegraph_urls_from_messages(best_comments),
                    _filter_article_urls(extract_inline_button_urls_from_messages(best_comments)),
                )
                distinct_disc_ids = {c_disc for _, c_disc, _ in ordered_entries if c_disc}
                multi_disc = len(distinct_disc_ids) > 1
                comment_media_added = 0
                for cm, c_disc_id, c_anchor in ordered_entries:
                    cit = _build_item_from_raw_msg(
                        cm,
                        origin="comment",
                        chat_arg=link.chat,
                        is_private=link.is_private,
                        source_chat_id=c_disc_id or discussion_chat_id or source_chat_id,
                        anchor_post_id=c_anchor or used_anchor,
                        thumb_cache=thumb_cache,
                    )
                    if cit:
                        if multi_disc and c_disc_id:
                            cit["item_id"] = _make_item_id("comment_disambig", int(cm["id"]), source_chat_id=c_disc_id)
                        items.append(cit)
                        comment_media_added += 1
                scan_diagnostics["media_candidates"] = comment_media_added
                exp_rep = int(cover_info.expected_replies or 0)
                if exp_rep > 0 and total_comments < exp_rep:
                    comment_jump_status = "truncated"
                    comment_jump_note = f"帖子显示预期 {exp_rep} 条回复，实际仅扫到 {total_comments} 条，评论区可能不完整"
                    scan_diagnostics["status"] = "truncated"
                    scan_diagnostics["stop_reason"] = "truncated"
                    scan_diagnostics["has_next"] = True
                    scan_diagnostics["incomplete_reason"] = comment_jump_note
                    warnings.append(comment_jump_note)
                elif comment_media_added == 0 and not comment_telegraph_urls:
                    comment_jump_status = "ok"
                    comment_jump_note = f"已扫描 {total_comments} 条纯文字评论，未发现图片或外链正文"
                    scan_diagnostics["status"] = "text_only"
                    scan_diagnostics["text_only_comments"] = True
                    scan_diagnostics["incomplete_reason"] = comment_jump_note
                elif scan_diagnostics["anchor_limit_hit"]:
                    comment_jump_status = "partial"
                    comment_jump_note = f"相册锚点超过单次预算（已查 {scan_diagnostics['anchors_probed']}/{scan_diagnostics['anchors_total']} 个锚点）"
                    scan_diagnostics["status"] = "anchor_limit"
                    scan_diagnostics["stop_reason"] = "budget"
                    scan_diagnostics["has_next"] = True
                    scan_diagnostics["incomplete_reason"] = comment_jump_note
                else:
                    comment_jump_status = "ok"
                    comment_jump_note = (
                        f"已自动跨帖跳入评论区（锚点 #{used_anchor}，扫描 {total_comments} 条评论，发现 {comment_media_added} 个媒体）"
                    )
                    scan_diagnostics["status"] = "complete"
                    scan_diagnostics["stop_reason"] = "complete"
            elif private_discussion_detected:
                comment_jump_status = "private_discussion"
                comment_jump_note = "关联讨论组为未加入的私密群，请启用 Telethon 直连或在 Telegram 点「申请加入群组」"
                scan_diagnostics["status"] = "permission_denied"
                scan_diagnostics["stop_reason"] = "inaccessible"
                scan_diagnostics["incomplete_reason"] = comment_jump_note
                warnings.append(comment_jump_note)
            elif had_error and comment_jump_status == "none":
                comment_jump_status = "error"
                comment_jump_note = scan_diagnostics["incomplete_reason"] or f"评论区拉取失败：{last_err[-120:]}"
                scan_diagnostics["status"] = "error"
                scan_diagnostics["stop_reason"] = stop_reason
                scan_diagnostics["has_next"] = True
                warnings.append(comment_jump_note)
            elif comment_jump_status == "none" and (cover_info.expected_replies or 0) > 0:
                comment_jump_status = "empty"
                comment_jump_note = f"帖子显示有 {cover_info.expected_replies} 条评论，但本次未拉取到内容（{last_err[-120:]}）"
                scan_diagnostics["status"] = "empty"
                scan_diagnostics["stop_reason"] = "empty"
                scan_diagnostics["has_next"] = True
                scan_diagnostics["incomplete_reason"] = comment_jump_note
                warnings.append(comment_jump_note)
            elif comment_jump_status == "none":
                comment_jump_status = "no_comments"
                comment_jump_note = "该帖子无评论回复"
                scan_diagnostics["status"] = "no_comments"
                scan_diagnostics["stop_reason"] = "no_comments"

        scan_diagnostics["reason_detail"] = scan_diagnostics.get("incomplete_reason") or comment_jump_note

        # Surface Telegraph / Teletype external article links transparently WITH parent_origin provenance!
        article_entries: List[Tuple[str, str]] = []
        seen_art: Set[str] = set()
        for turl in main_telegraph_urls:
            lk = turl.lower()
            if lk not in seen_art:
                seen_art.add(lk)
                article_entries.append((turl, "main_post"))
        for turl in comment_telegraph_urls:
            lk = turl.lower()
            if lk not in seen_art:
                seen_art.add(lk)
                article_entries.append((turl, "comment"))
        for turl, parent_orig in article_entries:
            items.append(
                {
                    "item_id": _make_item_id("telegraph", 0, turl),
                    "origin": "telegraph",
                    "parent_origin": parent_orig,
                    "source_chat_id": 0,
                    "source_chat_id_str": "0",
                    "source_identity": f"tgph_link:{hashlib.sha256(turl.lower().encode('utf-8')).hexdigest()[:16]}",
                    "chat": link.chat,
                    "is_private": False,
                    "anchor_post_id": used_anchor,
                    "msg_id": 0,
                    "grouped_id": "",
                    "reply_to_msg_id": 0,
                    "kind": "telegraph",
                    "filename": turl.rsplit("/", 1)[-1] or "telegraph_article",
                    "ext": ".html",
                    "mime_type": "text/html",
                    "is_original_doc": False,
                    "size_bytes": 0,
                    "size_known": False,
                    "width": 0,
                    "height": 0,
                    "duration_sec": 0,
                    "resolution_label": "外链图集",
                    "resolution_rank": 0,
                    "sender_key": "anon_channel",
                    "sender_label": "外链文章",
                    "date": post_date,
                    "caption": turl,
                    "media_key": f"Telegraph:{turl.lower()}",
                    "thumb_url": "",
                    "hd_thumb_url": "",
                    "url": turl,
                    "already_downloaded": False,
                    "existing_comic_id": None,
                    "existing_comic_title": "",
                    "existing_match_type": "",
                }
            )

        return {
            "title": cover_info.title,
            "caption": cover_info.caption,
            "channel_title": cover_info.channel_title or ("收藏夹 (Saved Messages)" if is_saved else link.chat),
            "source_chat_id": source_chat_id,
            "discussion_chat_id": discussion_chat_id,
            "anchor_post_id": used_anchor,
            "expected_replies": int(cover_info.expected_replies or 0),
            "total_comments_scanned": total_comments,
            "comment_jump_status": comment_jump_status,
            "comment_jump_note": comment_jump_note,
            "private_discussion_detected": private_discussion_detected,
            "date": post_date,
            "items": items,
            "engine_used": "tdl",
            "warnings": warnings,
            "scan_diagnostics": scan_diagnostics,
        }


def _inspect_telegraph_direct(
    *,
    link: ParsedLink,
    proxy: str,
) -> Dict[str, Any]:
    """Inspect a direct Telegraph / Teletype article URL online (T04 & T05 safe identity + author_name contract)."""
    page = fetch_telegraph_page(link.canonical_url, proxy=proxy)
    author_val = str(getattr(page, "author_name", "") or getattr(page, "author", "") or "").strip()
    canonical_article = str(getattr(page, "url", "") or link.canonical_url).strip()
    article_hash = hashlib.sha256(canonical_article.lower().encode("utf-8")).hexdigest()[:12]

    items: List[Dict[str, Any]] = []
    for idx, img_url in enumerate(page.image_urls, 1):
        img_hash = hashlib.sha256(str(img_url).strip().lower().encode("utf-8")).hexdigest()[:12]
        item_id = f"tgph_img:{article_hash}:{idx}:{img_hash[:8]}"
        source_identity = f"tgph:{article_hash}:{img_hash}:occ{idx}"
        items.append(
            {
                "item_id": item_id,
                "origin": "main_post",
                "source_chat_id": 0,
                "source_chat_id_str": "0",
                "source_identity": source_identity,
                "article_url": canonical_article,
                "article_id": article_hash,
                "occurrence_index": idx,
                "logical_slot_index": idx,
                "chat": link.chat,
                "is_private": False,
                "anchor_post_id": link.post_id,
                "msg_id": idx,
                "grouped_id": f"telegraph_article:{article_hash}",
                "reply_to_msg_id": 0,
                "kind": "image",
                "filename": f"{idx:03d}_{Path(img_url).name or 'page.jpg'}",
                "ext": Path(img_url).suffix.lower() or ".jpg",
                "mime_type": "image/jpeg",
                "is_original_doc": True,
                "size_bytes": 0,
                "size_known": False,
                "width": 0,
                "height": 0,
                "duration_sec": 0,
                "resolution_label": "外链原图",
                "resolution_rank": 350,
                "sender_key": f"author:{author_val or 'telegraph'}",
                "sender_label": author_val or link.telegraph_host or "Telegraph",
                "date": 0,
                "caption": page.title,
                "media_key": f"TelegraphImg:{img_url}",
                "thumb_url": "",
                "hd_thumb_url": "",
                "url": img_url,
                "already_downloaded": False,
                "existing_comic_id": None,
                "existing_comic_title": "",
                "existing_match_type": "",
                "existing_local_path": "",
            }
        )

    # List detected sequels separately (NEVER auto-crawled or auto-selected; cycle/depth guarded!)
    raw_chained = list(getattr(page, "chained_urls", None) or [])
    sequels: List[Dict[str, Any]] = []
    seen_seq: Set[str] = {canonical_article.lower()}
    max_depth = 5
    for seq_idx, seq_url in enumerate(raw_chained, 1):
        s_clean = str(seq_url or "").strip()
        if not s_clean:
            continue
        low_s = s_clean.lower()
        is_cycle = low_s in seen_seq
        if not is_cycle:
            seen_seq.add(low_s)
        sequels.append(
            {
                "index": seq_idx,
                "title": s_clean.rsplit("/", 1)[-1] or f"续篇 {seq_idx}",
                "url": s_clean,
                "depth": 1,
                "max_depth": max_depth,
                "visited": is_cycle,
                "selected": False,
            }
        )

    return {
        "title": page.title or link.telegraph_path or link.canonical_url,
        "author_name": author_val,
        "author": author_val,
        "caption": f"{page.title}（共 {len(items)} 张外链图片，大小在下载前未知）",
        "channel_title": link.telegraph_host or "Telegraph",
        "source_chat_id": 0,
        "discussion_chat_id": 0,
        "anchor_post_id": link.post_id,
        "expected_replies": 0,
        "total_comments_scanned": 0,
        "comment_jump_status": "no_comments",
        "comment_jump_note": "外链文章直接解析完成" + (f"（检测到 {len(sequels)} 个续篇链接，默认未勾选）" if sequels else ""),
        "private_discussion_detected": False,
        "date": 0,
        "items": items,
        "sequels": sequels,
        "follow_sequels_default": False,
        "engine_used": "telegraph",
        "warnings": ["外链图片在真正下载前体积未知（已单独计入「未知大小」）"] if items else [],
        "scan_diagnostics": {
            "status": "complete",
            "stop_reason": "complete",
            "has_next": False,
            "last_cursor": 0,
            "dedup_msg_count": len(items),
            "media_candidates": len(items),
            "expected_replies": 0,
            "total_comments_scanned": 0,
            "sequel_count": len(sequels),
            "incomplete_reason": "",
            "reason_detail": "外链文章直接解析完成",
        },
    }


def _evaluate_comment_verification(
    *,
    link: ParsedLink,
    raw_res: Dict[str, Any],
    items: Sequence[Dict[str, Any]],
) -> Tuple[bool, str, str, bool]:
    """Return `(scope_verified, comment_scan_status, unverified_headline, requires_main_only_confirm)`."""
    if link.is_telegraph or link.is_saved_direct or getattr(link, "is_single", False) or link.comment_id:
        return True, "verified", "", False

    expected_replies = int(raw_res.get("expected_replies") or 0)
    total_scanned = int(raw_res.get("total_comments_scanned") or 0)
    jump_status = str(raw_res.get("comment_jump_status") or "none").strip().lower()
    diag = raw_res.get("scan_diagnostics") if isinstance(raw_res.get("scan_diagnostics"), dict) else {}
    diag_status = str(diag.get("status") or "").strip().lower()
    has_next = bool(diag.get("has_next", False))
    stop_reason = str(diag.get("stop_reason") or "").strip().lower()
    main_img_cnt = sum(1 for it in items if it.get("origin") == "main_post" and it.get("kind") == "image")
    main_total = sum(1 for it in items if it.get("origin") == "main_post")

    def _headline(suffix: str) -> str:
        if main_img_cnt > 0:
            return f"已找到 {main_img_cnt} 张主帖图，{suffix}"
        if main_total > 0:
            return f"已找到 {main_total} 个主帖资源，{suffix}"
        return f"主帖无媒体，{suffix}"

    if jump_status == "private_discussion" or diag_status == "permission_denied" or stop_reason == "inaccessible":
        return False, "inaccessible", _headline("评论区无访问权限（未核实）"), True
    if jump_status == "error" or diag_status == "error" or stop_reason in ("error", "timeout", "flood_wait"):
        return False, "error", _headline("评论区未核实"), True
    if jump_status == "truncated" or diag_status == "truncated" or stop_reason == "truncated":
        return False, "truncated", _headline(f"评论区可能不完整（仅扫 {total_scanned}/{expected_replies} 条）"), True
    if jump_status == "partial" or diag_status in ("partial", "anchor_limit") or has_next or stop_reason in ("budget", "duplicate_cursor"):
        return False, "partial", _headline("评论区未扫完（可继续扫描）"), True
    if jump_status == "empty" or diag_status == "empty" or (expected_replies > 0 and total_scanned == 0):
        return False, "unverified", _headline("评论区未核实"), True
    if expected_replies > 0 and total_scanned < expected_replies:
        return False, "truncated", _headline(f"评论区未核实完整（已扫 {total_scanned}/{expected_replies} 条）"), True
    if jump_status in ("ok", "no_comments") or diag_status in ("complete", "no_comments", "text_only"):
        return True, "verified", "", False
    # Unknown / missing scan conclusion when a normal channel post was inspected
    if expected_replies == 0 and jump_status == "none":
        # Standalone post with no comments flag: verified no comments
        return True, "none", "", False
    return False, "unverified", _headline("评论区未核实"), True


def inspect_resource_link(
    raw_url: str,
    *,
    project_root: Path,
    output_dir: Path,
    proxy: str = "",
    engine: str = "auto",
    telethon_api_id: str = "",
    telethon_api_hash: str = "",
    classification_mode: str = "smart",
    library: Optional[ComicLibrary] = None,
    snapshot_store: Optional[SnapshotStore] = None,
    media_stats_store: Optional[ChannelMediaStatsStore] = None,
    thumb_cache: Optional[ThumbnailCache] = None,
    requested_scope: Optional[str] = None,
    selected_senders: Optional[Sequence[str]] = None,
    include_cover_with_comments: bool = False,
    resume_cursor: Optional[int] = None,
    demo: bool = False,
) -> Dict[str, Any]:
    """Perform full online (or demo) file-level inspection with automatic comment-jump and manifest snapshotting."""
    raw_text = (raw_url or "").strip()
    if demo or raw_text.lower().startswith("trial://") or raw_text.lower().startswith("demo://"):
        snap = build_demo_inspection(raw_text, output_dir=output_dir, library=library)
        if requested_scope and requested_scope in VALID_DOWNLOAD_SCOPES:
            snap["selection"] = compute_scope_selection(
                snap["items"],
                scope=requested_scope,
                target_post_id=snap["post_id"],
                target_comment_id=snap.get("comment_id"),
                selected_senders=selected_senders,
                include_cover_with_comments=include_cover_with_comments,
            )
        snap.setdefault("scope_verified", True)
        snap.setdefault("comment_scan_status", "verified")
        snap.setdefault("unverified_headline", "")
        snap.setdefault("requires_main_only_confirm", False)
        snap["confirmation_summary"] = build_confirmation_summary(
            snap["items"],
            (snap.get("selection") or {}).get("selected_item_ids") or [],
            scope=str((snap.get("selection") or {}).get("scope") or snap.get("default_scope") or ""),
            include_cover=include_cover_with_comments,
        )
        if snapshot_store is not None:
            snapshot_store.save(snap)
        return snap

    link = parse_any_link(raw_text)
    if link is None:
        raise ValueError(f"无法识别链接格式：{raw_text}")

    can_telethon = bool(telethon_api_id and telethon_api_hash and has_telethon_session(project_root))

    if link.is_telegraph:
        raw_res = _inspect_telegraph_direct(link=link, proxy=proxy)
    elif engine == "telethon" and can_telethon:
        raw_res = _inspect_via_telethon(
            project_root=project_root,
            link=link,
            proxy=proxy,
            api_id=telethon_api_id,
            api_hash=telethon_api_hash,
            thumb_cache=thumb_cache,
            resume_cursor=resume_cursor,
        )
    else:
        try:
            raw_res = _inspect_via_tdl(
                project_root=project_root,
                link=link,
                proxy=proxy,
                thumb_cache=thumb_cache,
                resume_cursor=resume_cursor,
            )
            # If tdl couldn't read unjoined private discussion comments and Telethon is ready, upgrade via Telethon!
            if (
                engine == "auto"
                and can_telethon
                and raw_res.get("private_discussion_detected")
            ):
                raw_res = _inspect_via_telethon(
                    project_root=project_root,
                    link=link,
                    proxy=proxy,
                    api_id=telethon_api_id,
                    api_hash=telethon_api_hash,
                    thumb_cache=thumb_cache,
                    resume_cursor=resume_cursor,
                )
        except (NotLoggedInError, PrivateDiscussionError):
            if engine == "auto" and can_telethon:
                raw_res = _inspect_via_telethon(
                    project_root=project_root,
                    link=link,
                    proxy=proxy,
                    api_id=telethon_api_id,
                    api_hash=telethon_api_hash,
                    thumb_cache=thumb_cache,
                    resume_cursor=resume_cursor,
                )
            else:
                raise

    items: List[Dict[str, Any]] = list(raw_res.get("items") or [])

    # Record recurring channel media_keys for high-precision ad/QR fingerprinting
    repeat_counts: Dict[str, int] = {}
    if media_stats_store is not None and not link.is_saved_direct and not link.is_telegraph:
        mkeys = [str(it["media_key"]) for it in items if it.get("media_key")]
        repeat_counts = media_stats_store.record_and_count(link.chat, link.post_id, mkeys)

    # Check local file-level downloaded ledger
    chat_candidates = [link.chat]
    src_cid_str = str(raw_res.get("source_chat_id") or "")
    disc_cid_str = str(raw_res.get("discussion_chat_id") or "")
    if src_cid_str and src_cid_str != "0":
        chat_candidates.append(src_cid_str)
    _annotate_library_downloaded_status(
        items,
        library=library,
        chat_candidates=chat_candidates,
        source_chat_ids=[x for x in (src_cid_str, disc_cid_str) if x and x != "0"],
        post_id=link.post_id,
        has_comment_target=bool(link.comment_id),
    )

    smart = annotate_and_group_items(items, channel_repeat_counts=repeat_counts)

    scope_verified, comment_scan_status, unverified_headline, requires_main_only_confirm = _evaluate_comment_verification(
        link=link,
        raw_res=raw_res,
        items=items,
    )

    # Determine default scope strictly respecting Safety Guard #3 (never auto-expand a ?comment= link!)
    # and T01 (never default-select main_post as "whole book" when comments are unverified!)
    comment_album_hint: Optional[Dict[str, Any]] = None
    if link.comment_id:
        default_scope = "single_comment"
        target_comment_item = next(
            (it for it in items if it.get("origin") == "comment" and int(it.get("msg_id") or 0) == int(link.comment_id)),
            None,
        )
        if target_comment_item and target_comment_item.get("grouped_id"):
            gid = str(target_comment_item["grouped_id"])
            album_siblings = [
                it for it in items
                if it.get("origin") == "comment" and str(it.get("grouped_id") or "") == gid
            ]
            if len(album_siblings) > 1:
                comment_album_hint = {
                    "comment_id": int(link.comment_id),
                    "grouped_id": gid,
                    "album_count": len(album_siblings),
                    "album_bytes": sum(int(x.get("size_bytes") or 0) for x in album_siblings if x.get("size_known")),
                    "message": f"该评论属于共 {len(album_siblings)} 个文件的相册；已按防误下载规则仅选中当前 1 条评论，可一键扩展为整组相册。",
                }
    elif getattr(link, "is_single", False):
        default_scope = "single_message"
    elif link.is_saved_direct:
        default_scope = "message_album" if len(items) > 1 else "single_message"
    elif link.is_telegraph:
        default_scope = "main_post"
    else:
        has_comments_media = any(it.get("origin") == "comment" for it in items)
        if not scope_verified and not has_comments_media:
            # T01: Comments were expected/failed/unverified -> keep original whole-post intent, do NOT downgrade to main_post!
            default_scope = "post_and_comments"
        else:
            default_scope = "post_and_comments" if has_comments_media else "main_post"

    eff_scope = requested_scope if (requested_scope in VALID_DOWNLOAD_SCOPES) else default_scope
    if not scope_verified and eff_scope == "post_and_comments" and not any(it.get("origin") == "comment" for it in items):
        # Do NOT default-select main_post cover images as if they were the full book body!
        selection = {
            "scope": eff_scope,
            "scope_label": SCOPE_LABELS.get(eff_scope, eff_scope),
            "scope_note": unverified_headline or "评论区未核实：请先重试评论，或显式确认「仅存主帖」。",
            "selected_item_ids": [],
            "selected_count": 0,
            "selected_bytes": 0,
            "unknown_size_count": 0,
        }
    else:
        selection = compute_scope_selection(
            items,
            scope=eff_scope,
            target_post_id=link.post_id,
            target_comment_id=link.comment_id,
            selected_senders=selected_senders,
            include_cover_with_comments=include_cover_with_comments,
        )

    title = str(raw_res.get("title") or f"{link.chat}_{link.post_id}")
    caption = str(raw_res.get("caption") or "")
    channel_title = str(raw_res.get("channel_title") or link.chat)
    img_cnt = sum(1 for it in items if it.get("kind") == "image")
    vid_cnt = sum(1 for it in items if it.get("kind") == "video")
    nov_cnt = sum(1 for it in items if it.get("kind") == "novel")
    arc_cnt = sum(1 for it in items if it.get("kind") == "archive")
    cls_res = classify_comic(
        title=title,
        caption=caption,
        channel=channel_title,
        page_count=img_cnt,
        video_count=vid_cnt,
        novel_count=nov_cnt,
        archive_count=arc_cnt,
        project_root=project_root,
        library_root=output_dir,
    )
    target_parent = resolve_target_dir(
        output_dir,
        cls_res,
        mode=classification_mode or "smart",
        channel=channel_title,
    )
    chap = parse_chapter_info(title, fallback_series=cls_res.series_name or "")

    # T03: Distinct target keys for normal, ?single, ?comment=, ?thread=, and telegraph articles!
    is_single_flag = 1 if getattr(link, "is_single", False) else 0
    if link.is_telegraph:
        art_digest = hashlib.sha256(link.canonical_url.lower().encode("utf-8")).hexdigest()[:16]
        target_key = f"tgph:{link.chat.lower()}:{art_digest}"
    else:
        target_key = f"{link.chat.lower()}:{link.post_id}:{link.topic_id or 0}:{link.comment_id or 0}:{is_single_flag}"

    raw_diag = dict(raw_res.get("scan_diagnostics") or {})
    raw_diag.setdefault("status", str(raw_res.get("comment_jump_status") or "none"))
    raw_diag.setdefault("stop_reason", "complete" if scope_verified else comment_scan_status)
    raw_diag.setdefault("has_next", not scope_verified)
    raw_diag.setdefault("last_cursor", 0)
    raw_diag.setdefault("dedup_msg_count", int(raw_res.get("total_comments_scanned") or 0))
    raw_diag.setdefault("media_candidates", sum(1 for it in items if it.get("origin") == "comment"))
    raw_diag.setdefault("expected_replies", int(raw_res.get("expected_replies") or 0))
    raw_diag.setdefault("total_comments_scanned", int(raw_res.get("total_comments_scanned") or 0))
    raw_diag.setdefault("comment_scan_status", comment_scan_status)
    raw_diag["comment_scan_status"] = comment_scan_status
    raw_diag.setdefault("reason_detail", raw_diag.get("incomplete_reason") or str(raw_res.get("comment_jump_note") or ""))

    confirmation_summary = build_confirmation_summary(
        items,
        selection.get("selected_item_ids") or [],
        scope=eff_scope,
        include_cover=include_cover_with_comments,
    )

    warnings_list = list(raw_res.get("warnings") or [])
    if not scope_verified and unverified_headline and unverified_headline not in warnings_list:
        warnings_list.insert(0, unverified_headline)

    author_name = str(raw_res.get("author_name") or raw_res.get("author") or "").strip()

    snapshot: Dict[str, Any] = {
        "snapshot_id": uuid.uuid4().hex[:14],
        "is_demo": False,
        "target_key": target_key,
        "canonical_url": link.canonical_url,
        "raw_url": raw_text,
        "title": title,
        "author_name": author_name,
        "author": author_name,
        "caption": caption,
        "channel_title": channel_title,
        "chat": link.chat,
        "is_private": bool(link.is_private),
        "is_saved_direct": bool(link.is_saved_direct),
        "is_telegraph": bool(link.is_telegraph),
        "post_id": int(link.post_id),
        "anchor_post_id": int(raw_res.get("anchor_post_id") or link.post_id),
        "comment_id": int(link.comment_id) if link.comment_id else None,
        "topic_id": int(link.topic_id) if link.topic_id else None,
        "source_chat_id": int(raw_res.get("source_chat_id") or 0),
        "source_chat_id_str": str(int(raw_res.get("source_chat_id") or 0)),
        "discussion_chat_id": int(raw_res.get("discussion_chat_id") or 0),
        "discussion_chat_id_str": str(int(raw_res.get("discussion_chat_id") or 0)),
        "is_single": bool(getattr(link, "is_single", False)),
        "scope_verified": bool(scope_verified),
        "comment_scan_status": comment_scan_status,
        "unverified_headline": unverified_headline,
        "requires_main_only_confirm": bool(requires_main_only_confirm),
        "original_scope_intent": default_scope,
        "scan_diagnostics": raw_diag,
        "comment_jump_status": str(raw_res.get("comment_jump_status") or "none"),
        "comment_jump_note": str(raw_res.get("comment_jump_note") or ""),
        "private_discussion_detected": bool(raw_res.get("private_discussion_detected", False)),
        "expected_replies": int(raw_res.get("expected_replies") or 0),
        "total_comments_scanned": int(raw_res.get("total_comments_scanned") or 0),
        "date": int(raw_res.get("date") or 0),
        "chapter_info": chap.to_dict(),
        "suggested_category": cls_res.category,
        "suggested_target_dir": str(target_parent / (cls_res.clean_title or title)),
        "items": items,
        "total_items": len(items),
        "sequels": list(raw_res.get("sequels") or []),
        "follow_sequels_default": bool(raw_res.get("follow_sequels_default", False)),
        "groups": smart["groups"],
        "comment_clusters": smart["comment_clusters"],
        "uploader_info": smart["uploader_info"],
        "default_scope": default_scope,
        "available_scopes": [
            {"id": sid, "label": SCOPE_LABELS[sid]} for sid in VALID_DOWNLOAD_SCOPES
        ],
        "selection": selection,
        "confirmation_summary": confirmation_summary,
        "comment_album_hint": comment_album_hint,
        "warnings": warnings_list,
        "manifest_hash": compute_manifest_hash(items),
        "resolved_at": time.time(),
        "engine_used": str(raw_res.get("engine_used") or "tdl"),
    }
    if not items and not snapshot["warnings"]:
        snapshot["warnings"].append("未在主帖或评论区发现可下载媒体，请检查链接或频道权限。")

    if snapshot_store is not None:
        snapshot_store.save(snapshot)
    return snapshot


def build_locked_manifest(
    snapshot: Dict[str, Any],
    selected_item_ids: Sequence[str],
    *,
    scope: str = "",
    scope_override: str = "",
    confirm_main_only: bool = False,
    custom_title: str = "",
    category_override: str = "",
    target_dir: str = "",
    make_cbz: bool = True,
    make_pdf: bool = False,
    keep_folder: bool = True,
    follow_sequels: bool = False,
    selected_sequel_urls: Sequence[str] = (),
) -> Dict[str, Any]:
    """Build an immutable download manifest strictly locking the user-confirmed items & order (Safety Guard #7)."""
    by_id = {str(it.get("item_id") or ""): it for it in (snapshot.get("items") or [])}
    ordered_raw: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()
    for raw_id in selected_item_ids:
        sid = str(raw_id)
        if sid in by_id and sid not in seen_ids:
            seen_ids.add(sid)
            ordered_raw.append(by_id[sid])

    has_body_comments = any(str(it.get("origin") or "") == "comment" for it in ordered_raw)
    body_slot = 0
    locked_items: List[Dict[str, Any]] = []
    for pos, it in enumerate(ordered_raw, 1):
        origin = str(it.get("origin") or "comment")
        kind = str(it.get("kind") or "image")
        # T06: Main-post MP4 / PDF / EPUB / TXT / archives MUST NEVER be classified as cover (slot 0)!
        is_cover = bool(
            kind == "image"
            and (it.get("group_key") == "cover" or (origin == "main_post" and has_body_comments))
        )
        if not is_cover:
            body_slot += 1
        logical_slot = 0 if is_cover else body_slot
        locked_items.append(
            {
                "item_id": str(it["item_id"]),
                "position": pos,
                "slot_index": logical_slot,
                "logical_slot_index": logical_slot,
                "is_cover": is_cover,
                "origin": origin,
                "parent_origin": str(it.get("parent_origin") or origin),
                "source_chat_id": int(it.get("source_chat_id") or 0),
                "source_chat_id_str": str(int(it.get("source_chat_id") or 0)),
                "source_identity": str(it.get("source_identity") or ""),
                "article_url": str(it.get("article_url") or ""),
                "article_id": str(it.get("article_id") or ""),
                "occurrence_index": int(it.get("occurrence_index") or 0),
                "msg_id": int(it.get("msg_id") or 0),
                "msg_id_str": str(int(it.get("msg_id") or 0)),
                "anchor_post_id": int(it.get("anchor_post_id") or snapshot.get("anchor_post_id") or snapshot.get("post_id") or 0),
                "kind": kind,
                "filename": str(it.get("filename") or ""),
                "size_bytes": int(it.get("size_bytes") or 0),
                "size_known": bool(it.get("size_known", False)),
                "media_key": str(it.get("media_key") or ""),
                "url": str(it.get("url") or ""),
                "date": int(it.get("date") or 0),
                "already_downloaded": bool(it.get("already_downloaded", False)),
                "existing_comic_id": it.get("existing_comic_id"),
                "existing_local_path": str(it.get("existing_local_path") or ""),
            }
        )

    eff_scope = scope or str((snapshot.get("selection") or {}).get("scope") or "custom_files")
    if scope_override == "main_only" or confirm_main_only:
        eff_scope = "main_post"
    eff_target_dir = str(target_dir or snapshot.get("suggested_target_dir") or "")
    conf_ver = compute_confirmation_version(
        locked_items,
        scope=eff_scope,
        target_dir=eff_target_dir,
        category_override=(category_override or "").strip(),
        make_cbz=make_cbz,
        make_pdf=make_pdf,
        keep_folder=keep_folder,
    )

    # T01: Preserve expected_replies, coverage, original scope intent, and full scan_diagnostics in locked manifests!
    raw_diag = dict(snapshot.get("scan_diagnostics") or {})
    expected_replies = int(snapshot.get("expected_replies") or raw_diag.get("expected_replies") or 0)
    total_scanned = int(snapshot.get("total_comments_scanned") or raw_diag.get("total_comments_scanned") or 0)
    snap_scope_verified = bool(snapshot.get("scope_verified", True))
    comment_scan_status = str(snapshot.get("comment_scan_status") or raw_diag.get("comment_scan_status") or ("verified" if snap_scope_verified else "unverified"))
    explicit_main_only = bool(scope_override == "main_only" or confirm_main_only)
    if not snap_scope_verified and not explicit_main_only:
        # Preserve unverified state; never silently pretend whole book is complete!
        effective_scope_verified = False
    else:
        effective_scope_verified = snap_scope_verified

    return {
        "snapshot_id": str(snapshot.get("snapshot_id") or ""),
        "manifest_hash": compute_manifest_hash(locked_items),
        "confirmation_version": conf_ver,
        "locked_at": time.time(),
        "canonical_url": str(snapshot.get("canonical_url") or ""),
        "target_key": str(snapshot.get("target_key") or ""),
        "chat": str(snapshot.get("chat") or ""),
        "channel_title": str(snapshot.get("channel_title") or snapshot.get("chat") or ""),
        "is_private": bool(snapshot.get("is_private", False)),
        "is_saved_direct": bool(snapshot.get("is_saved_direct", False)),
        "is_telegraph": bool(snapshot.get("is_telegraph", False)),
        "is_single": bool(snapshot.get("is_single", False)),
        "post_id": int(snapshot.get("post_id") or 0),
        "anchor_post_id": int(snapshot.get("anchor_post_id") or snapshot.get("post_id") or 0),
        "comment_id": snapshot.get("comment_id"),
        "topic_id": snapshot.get("topic_id"),
        "source_chat_id": int(snapshot.get("source_chat_id") or 0),
        "source_chat_id_str": str(int(snapshot.get("source_chat_id") or 0)),
        "discussion_chat_id": int(snapshot.get("discussion_chat_id") or 0),
        "discussion_chat_id_str": str(int(snapshot.get("discussion_chat_id") or 0)),
        "scope": eff_scope,
        "original_scope_intent": str(snapshot.get("original_scope_intent") or snapshot.get("default_scope") or eff_scope),
        "scope_override": "main_only" if explicit_main_only else str(scope_override or ""),
        "confirm_main_only": explicit_main_only,
        "scope_verified": effective_scope_verified,
        "comment_scan_status": comment_scan_status,
        "unverified_headline": str(snapshot.get("unverified_headline") or ""),
        "expected_replies": expected_replies,
        "total_comments_scanned": total_scanned,
        "scan_diagnostics": raw_diag,
        "follow_sequels": bool(follow_sequels),
        "selected_sequel_urls": [str(u).strip() for u in (selected_sequel_urls or []) if str(u or "").strip()],
        "title": (custom_title or "").strip() or str(snapshot.get("title") or ""),
        "author_name": str(snapshot.get("author_name") or snapshot.get("author") or ""),
        "caption": str(snapshot.get("caption") or ""),
        "category_override": (category_override or "").strip(),
        "target_dir": eff_target_dir,
        "make_cbz": bool(make_cbz),
        "make_pdf": bool(make_pdf),
        "keep_folder": bool(keep_folder),
        "items": locked_items,
        "total_items": len(locked_items),
        "known_bytes": sum(int(x["size_bytes"]) for x in locked_items if x["size_known"]),
        "unknown_size_count": sum(1 for x in locked_items if not x["size_known"]),
    }


def diff_snapshots(old_snapshot: Dict[str, Any], new_snapshot: Dict[str, Any], locked_item_ids: Sequence[str]) -> Dict[str, Any]:
    """Compare a previously locked snapshot against a freshly fetched snapshot to detect drift (Safety Guard #7 & T04)."""
    old_items = list(old_snapshot.get("items") or [])
    new_items = list(new_snapshot.get("items") or [])
    old_map = {str(it["item_id"]): it for it in old_items}
    new_map = {str(it["item_id"]): it for it in new_items}
    old_pos = {str(it["item_id"]): idx for idx, it in enumerate(old_items, 1)}
    new_pos = {str(it["item_id"]): idx for idx, it in enumerate(new_items, 1)}
    locked_set = {str(x) for x in locked_item_ids}

    added_ids = [iid for iid in new_map if iid not in old_map]
    removed_locked = [iid for iid in locked_set if iid not in new_map]
    changed_locked: List[Dict[str, Any]] = []
    reordered_locked: List[Dict[str, Any]] = []
    for iid in locked_set:
        if iid in old_map and iid in new_map:
            o = old_map[iid]
            n = new_map[iid]
            mk_changed = bool(o.get("media_key") and n.get("media_key") and o["media_key"] != n["media_key"])
            url_changed = bool(o.get("url") and n.get("url") and str(o["url"]) != str(n["url"]))
            size_changed = bool(
                o.get("size_known") and n.get("size_known") and int(o.get("size_bytes") or 0) != int(n.get("size_bytes") or 0)
            )
            if mk_changed or url_changed or size_changed:
                changed_locked.append(
                    {
                        "item_id": iid,
                        "old_filename": o.get("filename"),
                        "new_filename": n.get("filename"),
                        "old_size": o.get("size_bytes"),
                        "new_size": n.get("size_bytes"),
                        "old_url": o.get("url"),
                        "new_url": n.get("url"),
                    }
                )
            elif old_pos.get(iid) != new_pos.get(iid):
                reordered_locked.append(
                    {
                        "item_id": iid,
                        "old_position": old_pos.get(iid),
                        "new_position": new_pos.get(iid),
                    }
                )

    has_drift = bool(removed_locked or changed_locked or reordered_locked)
    return {
        "has_drift": has_drift,
        "requires_reconfirm": has_drift,
        "added_count": len(added_ids),
        "added_item_ids": added_ids,
        "added_items": [new_map[iid] for iid in added_ids],
        "removed_locked_count": len(removed_locked),
        "removed_locked_ids": removed_locked,
        "removed_locked": [old_map[iid] for iid in removed_locked if iid in old_map],
        "changed_locked_count": len(changed_locked),
        "changed_locked": changed_locked,
        "reordered_locked_count": len(reordered_locked),
        "reordered_locked": reordered_locked,
        "summary": (
            f"检测到内容变化：锁定项已删除 {len(removed_locked)} 个、已替换/修改 {len(changed_locked)} 个"
            + (f"、顺序变更 {len(reordered_locked)} 个" if reordered_locked else "")
            + (f"；另发现新增 {len(added_ids)} 个资源（未自动勾选）" if added_ids else "")
            + "，请重新确认后再下载"
            if has_drift
            else (
                f"已锁定项全部一致；源帖另有新增 {len(added_ids)} 个资源（未自动勾选，可自行决定是否加入）"
                if added_ids
                else "核对一致：所有锁定文件均未发生变化"
            )
        ),
    }
