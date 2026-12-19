from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import channels as _channels
from .channels import fetch_channel_posts, normalize_chat_input
from .library import ComicLibrary
from .parser import VALID_MEDIA_MODES
from .tdl_engine import NotLoggedInError

_ORIG_FETCH_CHANNEL_POSTS = fetch_channel_posts


@dataclass
class Subscription:
    chat: str
    title: str
    is_private: bool = False
    last_seen_post_id: int = 0
    last_checked_at: float = 0.0
    added_at: float = field(default_factory=time.time)
    default_category: str = ""
    media_mode: str = "all"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "chat": self.chat,
            "title": self.title,
            "is_private": bool(self.is_private),
            "last_seen_post_id": int(self.last_seen_post_id or 0),
            "last_checked_at": float(self.last_checked_at or 0.0),
            "added_at": float(self.added_at or 0.0),
            "default_category": str(self.default_category or ""),
            "media_mode": str(self.media_mode or "all"),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> Optional["Subscription"]:
        if not isinstance(data, dict):
            return None
        raw_chat = str(data.get("chat") or "").strip()
        if not raw_chat:
            return None
        try:
            norm_chat, inferred_private = normalize_chat_input(raw_chat)
        except ValueError:
            norm_chat = raw_chat.lstrip("@").strip()
            inferred_private = norm_chat.isdigit()
        if not norm_chat:
            return None

        is_private = bool(data.get("is_private", inferred_private))
        title = str(data.get("title") or "").strip() or (
            f"频道 {norm_chat}" if is_private else f"@{norm_chat}"
        )
        try:
            last_seen = max(0, int(data.get("last_seen_post_id") or 0))
        except (TypeError, ValueError):
            last_seen = 0
        try:
            last_checked = max(0.0, float(data.get("last_checked_at") or 0.0))
        except (TypeError, ValueError):
            last_checked = 0.0
        try:
            added_at = float(data.get("added_at") or time.time())
        except (TypeError, ValueError):
            added_at = time.time()

        media_mode = str(data.get("media_mode") or "all").strip().lower()
        if media_mode not in VALID_MEDIA_MODES:
            media_mode = "all"

        return cls(
            chat=norm_chat,
            title=title,
            is_private=is_private,
            last_seen_post_id=last_seen,
            last_checked_at=last_checked,
            added_at=added_at,
            default_category=str(data.get("default_category") or "").strip(),
            media_mode=media_mode,
        )


class SubscriptionStore:
    """Thread-safe persistent store for bookmarked Telegram channels and incremental update checks."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = Path(project_root)
        self.path = self.project_root / "data" / "subscriptions.json"
        self._lock = threading.RLock()
        self._subs: List[Subscription] = []
        self._load()

    def _load(self) -> None:
        with self._lock:
            self._subs = []
            if not self.path.is_file():
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                return
            items = raw.get("subscriptions") if isinstance(raw, dict) else raw
            if not isinstance(items, list):
                return
            seen = set()
            for entry in items:
                sub = Subscription.from_dict(entry)
                if sub is None:
                    continue
                key = sub.chat.lower()
                if key in seen:
                    continue
                seen.add(key)
                self._subs.append(sub)

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "subscriptions": [s.to_dict() for s in self._subs],
        }
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)
        tmp_path: Optional[Path] = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=".subscriptions_",
                suffix=".tmp",
                dir=str(self.path.parent),
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(serialized)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(str(tmp_path), str(self.path))
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def _normalize_lookup_key(self, chat: str) -> str:
        text = (chat or "").strip()
        if not text:
            return ""
        try:
            norm_chat, _ = normalize_chat_input(text)
            return norm_chat.lower()
        except ValueError:
            return text.lstrip("@").strip().lower()

    def _find_locked(self, chat: str) -> Optional[Subscription]:
        key = self._normalize_lookup_key(chat)
        if not key:
            return None
        for sub in self._subs:
            if sub.chat.lower() == key:
                return sub
        return None

    def list_subscriptions(self) -> List[Dict[str, Any]]:
        """Return all bookmarked channel subscriptions as plain dicts."""
        with self._lock:
            return [sub.to_dict() for sub in self._subs]

    def get_subscription(self, chat: str) -> Optional[Dict[str, Any]]:
        """Look up a single subscription by username, ID, or URL."""
        with self._lock:
            sub = self._find_locked(chat)
            return sub.to_dict() if sub is not None else None

    def add_subscription(
        self,
        chat: str,
        *,
        title: str = "",
        default_category: str = "",
        media_mode: str = "all",
        last_seen_post_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Add or update a bookmarked channel subscription (normalized and deduplicated by chat)."""
        norm_chat, is_private = normalize_chat_input(chat)
        eff_mode = (media_mode or "all").strip().lower()
        if eff_mode not in VALID_MEDIA_MODES:
            eff_mode = "all"
        clean_title = (title or "").strip()
        clean_category = (default_category or "").strip()

        with self._lock:
            existing = self._find_locked(norm_chat)
            if existing is not None:
                existing.is_private = is_private
                if clean_title:
                    existing.title = clean_title
                if clean_category:
                    existing.default_category = clean_category
                existing.media_mode = eff_mode
                if last_seen_post_id is not None:
                    # Cursor-only POSTs can arrive out of order from multiple tabs.
                    requested = max(0, int(last_seen_post_id))
                    existing.last_seen_post_id = max(existing.last_seen_post_id, requested) if requested else 0
                self._save_locked()
                return existing.to_dict()

            sub = Subscription(
                chat=norm_chat,
                title=clean_title or (f"频道 {norm_chat}" if is_private else f"@{norm_chat}"),
                is_private=is_private,
                last_seen_post_id=max(0, int(last_seen_post_id or 0)),
                last_checked_at=0.0,
                added_at=time.time(),
                default_category=clean_category,
                media_mode=eff_mode,
            )
            self._subs.append(sub)
            self._save_locked()
            return sub.to_dict()

    def remove_subscription(self, chat: str) -> bool:
        """Remove a bookmarked channel subscription; returns True if removed."""
        with self._lock:
            key = self._normalize_lookup_key(chat)
            if not key:
                return False
            for idx, sub in enumerate(self._subs):
                if sub.chat.lower() == key:
                    del self._subs[idx]
                    self._save_locked()
                    return True
            return False

    def update_last_seen(self, chat: str, last_seen_post_id: int) -> None:
        """Update the persisted `last_seen_post_id` cursor for a subscribed channel."""
        with self._lock:
            sub = self._find_locked(chat)
            if sub is None:
                return
            sub.last_seen_post_id = max(0, int(last_seen_post_id or 0))
            self._save_locked()

    def check_updates(
        self,
        chat: Optional[str] = None,
        *,
        limit_per_channel: int = 20,
        proxy: str = "",
        library: Optional[ComicLibrary] = None,
        advance_cursor: bool = False,
    ) -> Dict[str, Any]:
        """Scan one or all subscribed channels and return unseen, undownloaded posts (`post_id > last_seen_post_id`)."""
        eff_limit = max(1, min(200, int(limit_per_channel or 20)))
        now_ts = time.time()

        with self._lock:
            if chat and str(chat).strip():
                target = self._find_locked(str(chat))
                if target is None:
                    norm_err = self._normalize_lookup_key(str(chat)) or str(chat).strip()
                    return {
                        "checked_at": now_ts,
                        "checked_channels": 0,
                        "total_new_posts": 0,
                        "new_posts": [],
                        "channels": [],
                        "errors": [{"chat": norm_err, "title": norm_err, "error": f"频道 {norm_err} 未在订阅列表中"}],
                    }
                targets = [Subscription(**target.to_dict())]
            else:
                targets = [Subscription(**s.to_dict()) for s in self._subs]

        fetcher = (
            fetch_channel_posts
            if fetch_channel_posts is not _ORIG_FETCH_CHANNEL_POSTS
            else _channels.fetch_channel_posts
        )

        all_new_posts: List[Dict[str, Any]] = []
        channel_results: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        checked_channels = 0

        for sub in targets:
            checked_channels += 1
            media_filter = sub.media_mode if sub.media_mode in VALID_MEDIA_MODES else "all"
            try:
                res = fetcher(
                    self.project_root,
                    sub.chat,
                    limit=eff_limit,
                    proxy=proxy,
                    library=library,
                    media_filter=media_filter,
                )
                # A new subscription starts with the latest page. Once a cursor
                # exists, find the *oldest* unread slice before advancing it.
                by_id: Dict[int, Dict[str, Any]] = {}
                before = None
                for _ in range(25):
                    page = list((res or {}).get("posts") or [])
                    for post in page:
                        pid = int(post.get("post_id") or 0)
                        if pid > sub.last_seen_post_id:
                            by_id.setdefault(pid, post)
                    if not sub.last_seen_post_id or not (res or {}).get("has_more"):
                        break
                    floor = int(res.get("oldest_post_id") or 0)
                    if floor <= 0 or (before is not None and floor >= before):
                        raise ValueError("频道分页游标未前进，已保留原追更进度，请重试。")
                    if floor <= sub.last_seen_post_id + 1:
                        break
                    before = floor
                    res = fetcher(
                        self.project_root, sub.chat, limit=200, proxy=proxy, library=library,
                        media_filter=media_filter, before_id=before, min_id=sub.last_seen_post_id + 1,
                    )
                else:
                    raise ValueError("频道积压超过单次检查范围，已保留进度，请分段查看历史帖子。")

                fetched_posts = []
                unseen = 0
                for pid in sorted(by_id):
                    post = by_id[pid]
                    if not post.get("already_downloaded"):
                        if unseen >= eff_limit:
                            break
                        unseen += 1
                    fetched_posts.append(post)
                fetched_posts.reverse()
            except NotLoggedInError:
                raise
            except Exception as exc:
                err_msg = str(exc) or type(exc).__name__
                errors.append({"chat": sub.chat, "title": sub.title, "error": err_msg})
                channel_results.append(
                    {
                        "chat": sub.chat,
                        "title": sub.title,
                        "is_private": sub.is_private,
                        "last_seen_post_id": sub.last_seen_post_id,
                        "latest_post_id": sub.last_seen_post_id,
                        "new_count": 0,
                        "posts": [],
                        "error": err_msg,
                    }
                )
                continue

            max_fetched_id = max((int(p.get("post_id") or 0) for p in fetched_posts), default=0)
            new_for_channel: List[Dict[str, Any]] = []
            for post in fetched_posts:
                pid = int(post.get("post_id") or 0)
                if pid <= sub.last_seen_post_id:
                    continue
                if post.get("already_downloaded"):
                    continue
                enriched = dict(post)
                enriched["chat"] = sub.chat
                enriched["channel_title"] = sub.title
                enriched["default_category"] = sub.default_category
                enriched["media_mode"] = sub.media_mode
                new_for_channel.append(enriched)
                all_new_posts.append(enriched)

            new_cursor = sub.last_seen_post_id
            with self._lock:
                live_sub = self._find_locked(sub.chat)
                if live_sub is not None and live_sub.added_at == sub.added_at and live_sub.media_mode == sub.media_mode:
                    live_sub.last_checked_at = max(live_sub.last_checked_at, now_ts)
                    if advance_cursor and max_fetched_id > live_sub.last_seen_post_id:
                        live_sub.last_seen_post_id = max_fetched_id
                    new_cursor = live_sub.last_seen_post_id
                    self._save_locked()

            channel_results.append(
                {
                    "chat": sub.chat,
                    "title": sub.title,
                    "is_private": sub.is_private,
                    "last_seen_post_id": new_cursor,
                    "latest_post_id": max(max_fetched_id, sub.last_seen_post_id),
                    "new_count": len(new_for_channel),
                    "posts": new_for_channel,
                    "error": "",
                }
            )

        all_new_posts.sort(
            key=lambda p: (int(p.get("date") or 0), int(p.get("post_id") or 0)),
            reverse=True,
        )
        return {
            "checked_at": now_ts,
            "checked_channels": checked_channels,
            "total_new_posts": len(all_new_posts),
            "new_posts": all_new_posts,
            "channels": channel_results,
            "errors": errors,
        }
