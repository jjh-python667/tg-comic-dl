from __future__ import annotations

import asyncio
import csv
import io
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .channels import fetch_channel_posts, normalize_chat_input
from .library import ComicLibrary
from .parser import (
    _get_ci,
    build_comment_jump_url,
    extract_stripped_thumb_data_url,
    inspect_links,
)
from .proxy_detect import parse_proxy_for_telethon
from .smart_rules import parse_chapter_info
from .telethon_engine import (
    _classify_telethon_msg,
    get_telethon_session_path,
    has_telethon_session,
)


class ChannelIndexStore:
    """Local SQLite cache of browsed/scanned channel posts enabling fast offline & cross-channel search."""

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
                    CREATE TABLE IF NOT EXISTS indexed_channel_posts (
                        chat TEXT NOT NULL,
                        post_id INTEGER NOT NULL,
                        is_private INTEGER NOT NULL DEFAULT 0,
                        channel_title TEXT NOT NULL DEFAULT '',
                        url TEXT NOT NULL,
                        title TEXT NOT NULL DEFAULT '',
                        caption TEXT NOT NULL DEFAULT '',
                        date INTEGER NOT NULL DEFAULT 0,
                        reply_count INTEGER NOT NULL DEFAULT 0,
                        has_comments INTEGER NOT NULL DEFAULT 0,
                        media_kinds_json TEXT NOT NULL DEFAULT '[]',
                        media_summary TEXT NOT NULL DEFAULT '',
                        estimated_size_bytes INTEGER NOT NULL DEFAULT 0,
                        cover_thumb_url TEXT NOT NULL DEFAULT '',
                        indexed_at REAL NOT NULL DEFAULT 0,
                        PRIMARY KEY (chat, post_id)
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_icp_date ON indexed_channel_posts (date DESC)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_icp_chat ON indexed_channel_posts (LOWER(chat))")
                conn.commit()
            finally:
                conn.close()

    def upsert_posts(
        self,
        chat: str,
        posts: Sequence[Dict[str, Any]],
        *,
        is_private: bool = False,
        channel_title: str = "",
    ) -> int:
        clean_chat = (chat or "").strip().lstrip("@")
        if not clean_chat or not posts:
            return 0
        now = time.time()
        rows = []
        for p in posts:
            pid = int(p.get("post_id") or 0)
            if pid <= 0:
                continue
            rows.append(
                (
                    clean_chat,
                    pid,
                    1 if is_private else 0,
                    channel_title or clean_chat,
                    str(p.get("url") or ""),
                    str(p.get("title") or ""),
                    str(p.get("caption") or p.get("title") or "")[:1000],
                    int(p.get("date") or 0),
                    int(p.get("reply_count") or 0),
                    1 if p.get("has_comments") else 0,
                    json.dumps(list(p.get("media_kinds") or []), ensure_ascii=False),
                    str(p.get("media_summary") or ""),
                    int(p.get("estimated_size_bytes") or 0),
                    str(p.get("cover_thumb_url") or ""),
                    now,
                )
            )
        if not rows:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO indexed_channel_posts (
                        chat, post_id, is_private, channel_title, url, title, caption,
                        date, reply_count, has_comments, media_kinds_json, media_summary,
                        estimated_size_bytes, cover_thumb_url, indexed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
                conn.commit()
            finally:
                conn.close()
        return len(rows)

    def search_local(
        self,
        keyword: str,
        *,
        chats: Optional[Sequence[str]] = None,
        media_filter: str = "all",
        limit: int = 60,
    ) -> List[Dict[str, Any]]:
        tokens = [t.strip().lower() for t in (keyword or "").split() if t.strip()]
        if not tokens:
            return []
        clauses = []
        params: List[Any] = []
        for tok in tokens:
            like = f"%{tok}%"
            clauses.append("(LOWER(title) LIKE ? OR LOWER(caption) LIKE ? OR LOWER(channel_title) LIKE ?)")
            params.extend([like, like, like])
        if chats:
            clean_c = [str(c).strip().lstrip("@").lower() for c in chats if str(c or "").strip()]
            if clean_c:
                slots = ",".join("?" for _ in clean_c)
                clauses.append(f"LOWER(chat) IN ({slots})")
                params.extend(clean_c)

        eff_limit = max(1, min(200, int(limit or 60)))
        sql = (
            f"SELECT * FROM indexed_channel_posts WHERE {' AND '.join(clauses)} "
            f"ORDER BY date DESC, post_id DESC LIMIT ?"
        )
        params.append(eff_limit * 2)
        results: List[Dict[str, Any]] = []
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()

        mf = (media_filter or "all").strip().lower()
        for r in rows:
            try:
                kinds = json.loads(str(r["media_kinds_json"] or "[]"))
            except Exception:
                kinds = []
            if mf == "comic" and not any(k in ("image", "archive", "telegraph") for k in kinds):
                continue
            if mf == "video" and "video" not in kinds:
                continue
            if mf == "novel" and "novel" not in kinds:
                continue
            if mf == "has_comments" and not r["has_comments"]:
                continue
            results.append(
                {
                    "chat": str(r["chat"]),
                    "is_private": bool(r["is_private"]),
                    "channel_title": str(r["channel_title"] or r["chat"]),
                    "post_id": int(r["post_id"]),
                    "url": str(r["url"]),
                    "title": str(r["title"]),
                    "date": int(r["date"] or 0),
                    "reply_count": int(r["reply_count"] or 0),
                    "has_comments": bool(r["has_comments"]),
                    "media_kinds": kinds,
                    "media_summary": str(r["media_summary"] or ""),
                    "estimated_size_bytes": int(r["estimated_size_bytes"] or 0),
                    "cover_thumb_url": str(r["cover_thumb_url"] or ""),
                    "chapter_info": parse_chapter_info(str(r["title"])).to_dict(),
                    "search_source": "local_index",
                }
            )
            if len(results) >= eff_limit:
                break
        return results

    def indexed_stats(self) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT COUNT(*) AS posts, COUNT(DISTINCT LOWER(chat)) AS channels FROM indexed_channel_posts"
                ).fetchone()
                return {
                    "indexed_posts": int(row["posts"] or 0) if row else 0,
                    "indexed_channels": int(row["channels"] or 0) if row else 0,
                }
            finally:
                conn.close()


def _telethon_search_channels(
    *,
    project_root: Path,
    keyword: str,
    chats: Sequence[str],
    limit_per_channel: int,
    proxy: str,
    api_id: str,
    api_hash: str,
) -> List[Dict[str, Any]]:
    """True server-side Telegram search across one or many channels using Telethon `messages.Search`."""

    async def _run() -> List[Dict[str, Any]]:
        from telethon import TelegramClient  # type: ignore
        from telethon.tl.types import PeerChannel  # type: ignore

        session_base = get_telethon_session_path(project_root)
        proxy_tuple = parse_proxy_for_telethon(proxy)
        client = TelegramClient(
            str(session_base),
            int(api_id),
            api_hash.strip(),
            proxy=proxy_tuple,
            flood_sleep_threshold=15,
            connection_retries=2,
            retry_delay=1,
            request_retries=2,
        )
        hits: List[Dict[str, Any]] = []
        try:
            await asyncio.wait_for(client.connect(), timeout=20.0)
            if not await client.is_user_authorized():
                return []

            target_entities: List[Tuple[str, bool, str, Any]] = []
            if chats:
                for raw_c in chats[:12]:
                    try:
                        norm_c, is_priv = normalize_chat_input(raw_c)
                    except ValueError:
                        continue
                    try:
                        if is_priv:
                            ent = await client.get_entity(PeerChannel(int(norm_c)))
                        else:
                            ent = await client.get_entity(norm_c)
                        title = getattr(ent, "title", None) or getattr(ent, "username", None) or norm_c
                        target_entities.append((norm_c, is_priv, str(title), ent))
                    except Exception:
                        continue
            else:
                # Search up to top 10 joined broadcast channels/supergroups
                async for dialog in client.iter_dialogs(limit=60):
                    if not (dialog.is_channel or dialog.is_group):
                        continue
                    ent = dialog.entity
                    uname = getattr(ent, "username", None) or ""
                    cid = str(getattr(ent, "id", ""))
                    chat_arg = uname if uname else cid
                    if not chat_arg:
                        continue
                    target_entities.append((chat_arg, not bool(uname), str(dialog.name or chat_arg), ent))
                    if len(target_entities) >= 10:
                        break

            seen_groups = set()
            for chat_arg, is_priv, ch_title, ent in target_entities:
                try:
                    async for m in client.iter_messages(ent, search=keyword, limit=limit_per_channel):
                        if not m or not getattr(m, "id", None):
                            continue
                        gid = getattr(m, "grouped_id", None)
                        gkey = (chat_arg.lower(), f"g:{gid}" if gid else f"m:{m.id}")
                        if gkey in seen_groups:
                            continue
                        seen_groups.add(gkey)
                        text = str(getattr(m, "raw_text", None) or getattr(m, "message", None) or "").strip()
                        title = (text.splitlines()[0].strip() if text else "") or f"帖子 #{m.id}"
                        rep = getattr(m, "replies", None)
                        has_comments = bool(rep and getattr(rep, "comments", False))
                        reply_cnt = int(getattr(rep, "replies", 0) or 0) if rep else 0
                        kind = _classify_telethon_msg(m)
                        fobj = getattr(m, "file", None)
                        est_size = int(getattr(fobj, "size", 0) or 0) if fobj else 0
                        url = f"https://t.me/c/{chat_arg}/{m.id}" if is_priv else f"https://t.me/{chat_arg}/{m.id}"
                        hits.append(
                            {
                                "chat": chat_arg,
                                "is_private": is_priv,
                                "channel_title": ch_title,
                                "post_id": int(m.id),
                                "url": url,
                                "title": title[:95],
                                "date": int(m.date.timestamp()) if getattr(m, "date", None) else 0,
                                "reply_count": reply_cnt,
                                "has_comments": has_comments,
                                "media_kinds": [kind] if kind not in ("none", "other") else [],
                                "media_summary": kind if kind not in ("none", "other") else ("含评论区" if has_comments else "文本"),
                                "estimated_size_bytes": est_size,
                                "cover_thumb_url": "",
                                "chapter_info": parse_chapter_info(title[:95]).to_dict(),
                                "search_source": "telegram_server",
                            }
                        )
                except Exception:
                    continue
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
        return hits

    return asyncio.run(_run())


def search_across_channels(
    keyword: str,
    *,
    project_root: Path,
    chats: Optional[Sequence[str]] = None,
    media_filter: str = "all",
    limit: int = 50,
    live_scan: bool = True,
    proxy: str = "",
    telethon_api_id: str = "",
    telethon_api_hash: str = "",
    library: Optional[ComicLibrary] = None,
    index_store: Optional[ChannelIndexStore] = None,
) -> Dict[str, Any]:
    """Cross-channel keyword search combining Telethon server search, live tdl window scan, and local cache."""
    kw = (keyword or "").strip()
    if not kw:
        raise ValueError("请输入要搜索的关键词。")

    selected_chats = [str(c).strip() for c in (chats or []) if str(c or "").strip()]
    results: List[Dict[str, Any]] = []
    seen_urls = set()
    search_modes_used: List[str] = []
    warnings: List[str] = []

    def _add_hit(hit: Dict[str, Any]) -> None:
        u = str(hit.get("url") or "").lower()
        if not u or u in seen_urls:
            return
        seen_urls.add(u)
        results.append(hit)

    # 1. Telethon true server-side search (scans full Telegram history across channels!)
    can_telethon = bool(live_scan and telethon_api_id and telethon_api_hash and has_telethon_session(project_root))
    if can_telethon:
        try:
            t_hits = _telethon_search_channels(
                project_root=project_root,
                keyword=kw,
                chats=selected_chats,
                limit_per_channel=max(10, min(30, limit)),
                proxy=proxy,
                api_id=telethon_api_id,
                api_hash=telethon_api_hash,
            )
            if t_hits:
                search_modes_used.append("telethon_server")
                for h in t_hits:
                    _add_hit(h)
        except Exception as exc:
            warnings.append(f"Telethon 服务端搜索部分受限：{exc}")

    # 2. Live tdl window scan on explicitly selected channels when Telethon didn't run
    if live_scan and selected_chats and "telethon_server" not in search_modes_used:
        scanned_any = False
        for ch in selected_chats[:5]:
            try:
                res = fetch_channel_posts(
                    project_root,
                    ch,
                    limit=min(30, limit),
                    proxy=proxy,
                    library=library,
                    keyword=kw,
                    media_filter=media_filter,
                )
                scanned_any = True
                posts = res.get("posts") or []
                if index_store is not None and posts:
                    index_store.upsert_posts(res["chat"], posts, is_private=bool(res.get("is_private")))
                for p in posts:
                    _add_hit(
                        {
                            **p,
                            "chat": res["chat"],
                            "is_private": bool(res.get("is_private")),
                            "channel_title": res["chat"],
                            "search_source": "tdl_live_window",
                        }
                    )
            except Exception as exc:
                warnings.append(f"频道 {ch} 在线检索跳过：{exc}")
        if scanned_any:
            search_modes_used.append("tdl_live_window")

    # 3. Always enrich from local indexed channel cache (instant & works offline!)
    if index_store is not None:
        local_hits = index_store.search_local(kw, chats=selected_chats or None, media_filter=media_filter, limit=limit)
        if local_hits:
            search_modes_used.append("local_index")
            for lh in local_hits:
                _add_hit(lh)

    # Annotate library already_downloaded status
    if library is not None and results:
        recs = library.find_sources([(str(r.get("chat") or ""), int(r.get("post_id") or 0)) for r in results])
        for r in results:
            key = (str(r.get("chat") or "").lower(), int(r.get("post_id") or 0))
            rec = recs.get(key)
            avail = bool(rec and library.available_source(rec, allow_metadata=True))
            r["already_downloaded"] = avail
            r["existing_comic_id"] = rec.id if avail and rec else None

    results.sort(key=lambda r: (int(r.get("date") or 0), int(r.get("post_id") or 0)), reverse=True)
    results = results[: max(1, min(200, int(limit or 50)))]

    if not search_modes_used:
        warnings.append("提示：未启用 Telethon 时仅检索已浏览缓存或指定频道近期帖子；登录 Telethon 可解锁全历史跨频道搜索。")

    return {
        "keyword": kw,
        "results": results,
        "total": len(results),
        "search_modes": search_modes_used,
        "warnings": warnings,
        "index_stats": index_store.indexed_stats() if index_store else {"indexed_posts": 0, "indexed_channels": 0},
    }


def parse_dropped_file_content(filename: str, content: str) -> Dict[str, Any]:
    """Parse dragged-and-dropped TXT, CSV, Telegram Desktop export JSON, or `.tgcart.json` plan files."""
    fname = (filename or "dropped.txt").strip()
    ext = Path(fname).suffix.lower()
    text = (content or "").lstrip("\ufeff")

    # 1. JSON formats: Saved Cart Plan OR Telegram Desktop export OR tdl export
    if ext == ".json" or text.lstrip().startswith("{") or text.lstrip().startswith("["):
        try:
            data = json.loads(text)
        except Exception as exc:
            if ext == ".json":
                raise ValueError(f"JSON 文件解析失败：{exc}") from exc
            data = None

        if isinstance(data, dict):
            # Case A: Native `.tgcart.json` saved Cart Plan
            if data.get("format") == "tg-comic-dl-cart-plan" and isinstance(data.get("entries"), list):
                return {
                    "kind": "cart_plan",
                    "filename": fname,
                    "plan": data,
                    "entry_count": len(data["entries"]),
                    "urls": [str(e.get("canonical_url") or "") for e in data["entries"] if isinstance(e, dict) and e.get("canonical_url")],
                    "summary": f"识别到待下载清单方案「{data.get('name') or fname}」，含 {len(data['entries'])} 部作品",
                }

            # Case B: Telegram Desktop / tdl export JSON (`{id, name/username, messages: [...]}`)
            msgs = data.get("messages")
            if isinstance(msgs, list):
                raw_chat = str(data.get("username") or data.get("id") or "").strip().lstrip("@")
                is_priv = raw_chat.isdigit()
                extracted_urls: List[str] = []
                items: List[Dict[str, Any]] = []
                seen = set()
                for m in msgs:
                    if not isinstance(m, dict):
                        continue
                    mid = m.get("id")
                    if not isinstance(mid, int) or mid <= 0:
                        continue
                    # Check if message has explicit links inside text/text_entities
                    m_text = ""
                    raw_t = m.get("text")
                    if isinstance(raw_t, str):
                        m_text = raw_t
                    elif isinstance(raw_t, list):
                        parts = []
                        for seg in raw_t:
                            if isinstance(seg, str):
                                parts.append(seg)
                            elif isinstance(seg, dict):
                                parts.append(str(seg.get("text") or ""))
                                if seg.get("href"):
                                    parts.append(str(seg["href"]))
                        m_text = " ".join(parts)
                    if m_text:
                        batch = inspect_links(m_text)
                        for ln in batch.links:
                            if ln.canonical_url not in seen:
                                seen.add(ln.canonical_url)
                                extracted_urls.append(ln.canonical_url)
                                items.append({"url": ln.canonical_url, "title": m_text[:80].strip()})
                    # Also emit direct channel post link when chat id is known and message carries media/file
                    has_media = bool(m.get("photo") or m.get("file") or m.get("media_type"))
                    if raw_chat and has_media:
                        reply_to = m.get("reply_to_message_id")
                        if isinstance(reply_to, int) and reply_to > 0:
                            u = build_comment_jump_url(raw_chat, reply_to, mid, is_private=is_priv)
                        else:
                            u = f"https://t.me/c/{raw_chat}/{mid}" if is_priv else f"https://t.me/{raw_chat}/{mid}"
                        if u not in seen:
                            seen.add(u)
                            extracted_urls.append(u)
                            items.append({"url": u, "title": (m_text[:70].strip() or str(m.get("file") or f"消息 #{mid}"))})
                return {
                    "kind": "links",
                    "filename": fname,
                    "urls": extracted_urls,
                    "items": items,
                    "entry_count": len(extracted_urls),
                    "summary": f"从导出 JSON「{fname}」提取到 {len(extracted_urls)} 条可解析资源链接",
                }

    # 2. CSV manifest
    if ext == ".csv":
        reader = csv.reader(io.StringIO(text))
        rows = list(reader)
        extracted_urls = []
        items = []
        seen = set()
        for row in rows:
            joined = " ".join(cell.strip() for cell in row if cell and cell.strip())
            if not joined:
                continue
            batch = inspect_links(joined)
            for ln in batch.links:
                if ln.canonical_url not in seen:
                    seen.add(ln.canonical_url)
                    extracted_urls.append(ln.canonical_url)
                    note = next((c.strip() for c in row if c.strip() and ln.chat not in c), "")
                    items.append({"url": ln.canonical_url, "title": note[:80]})
        return {
            "kind": "links",
            "filename": fname,
            "urls": extracted_urls,
            "items": items,
            "entry_count": len(extracted_urls),
            "summary": f"从 CSV 清单「{fname}」提取到 {len(extracted_urls)} 条链接",
        }

    # 3. Plain TXT / Markdown link list
    batch = inspect_links(text, batch_limit=500)
    urls = [ln.canonical_url for ln in batch.links]
    return {
        "kind": "links",
        "filename": fname,
        "urls": urls,
        "items": [{"url": ln.canonical_url, "title": f"{ln.chat} #{ln.post_id}" + (f" 评论#{ln.comment_id}" if ln.comment_id else "")} for ln in batch.links],
        "entry_count": len(urls),
        "warnings": batch.warnings,
        "repeats": batch.repeats,
        "invalid": batch.invalid,
        "summary": f"从文本文件「{fname}」提取到 {len(urls)} 条链接",
    }
