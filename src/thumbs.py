from __future__ import annotations

import asyncio
import hashlib
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional, Tuple

from .proxy_detect import parse_proxy_for_telethon
from .telethon_engine import get_telethon_session_path, has_telethon_session


DEFAULT_THUMB_CACHE_MAX_BYTES = 256 * 1024 * 1024  # 256 MB LRU cap


class ThumbnailCache:
    """Thread-safe disk LRU thumbnail cache supporting Tier-0 stripped thumbs and Tier-1 Telethon HD thumbs."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        max_bytes: int = DEFAULT_THUMB_CACHE_MAX_BYTES,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.max_bytes = max(8 * 1024 * 1024, int(max_bytes or DEFAULT_THUMB_CACHE_MAX_BYTES))
        self._lock = threading.RLock()
        self._telethon_lock = threading.Lock()

    def _key_path(self, key: str, ext: str = ".jpg") -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        return self.cache_dir / f"{digest}{ext}"

    def put_bytes(self, key: str, data: bytes, *, ext: str = ".jpg") -> Optional[Path]:
        if not key or not data:
            return None
        with self._lock:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            target = self._key_path(key, ext=ext)
            tmp = target.with_suffix(target.suffix + ".tmp")
            try:
                tmp.write_bytes(data)
                os.replace(tmp, target)
            except OSError:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                return None
            self._enforce_cap_locked()
            return target

    def get_bytes(self, key: str, *, ext: str = ".jpg") -> Optional[bytes]:
        if not key:
            return None
        with self._lock:
            path = self._key_path(key, ext=ext)
            if not path.is_file():
                return None
            try:
                os.utime(path, None)
                return path.read_bytes()
            except OSError:
                return None

    def get_path(self, key: str, *, ext: str = ".jpg") -> Optional[Path]:
        if not key:
            return None
        with self._lock:
            path = self._key_path(key, ext=ext)
            if path.is_file():
                try:
                    os.utime(path, None)
                except OSError:
                    pass
                return path
            return None

    def _enforce_cap_locked(self) -> None:
        try:
            files = []
            total = 0
            for entry in os.scandir(self.cache_dir):
                if not entry.is_file() or entry.name.endswith(".tmp"):
                    continue
                st = entry.stat()
                total += st.st_size
                files.append((st.st_mtime, st.st_size, Path(entry.path)))
            if total <= self.max_bytes:
                return
            files.sort(key=lambda x: x[0])
            target_total = int(self.max_bytes * 0.8)
            for _mtime, sz, p in files:
                if total <= target_total:
                    break
                try:
                    p.unlink()
                    total -= sz
                except OSError:
                    pass
        except OSError:
            pass

    def stats(self) -> dict:
        total = 0
        count = 0
        try:
            if self.cache_dir.is_dir():
                for entry in os.scandir(self.cache_dir):
                    if entry.is_file() and not entry.name.endswith(".tmp"):
                        count += 1
                        total += entry.stat().st_size
        except OSError:
            pass
        return {
            "count": count,
            "total_bytes": total,
            "max_bytes": self.max_bytes,
            "cache_dir": str(self.cache_dir),
        }

    def fetch_telegram_hd_thumb(
        self,
        *,
        project_root: Path,
        chat: str,
        msg_id: int,
        is_private: bool = False,
        anchor_post_id: int = 0,
        origin: str = "main_post",
        api_id: str = "",
        api_hash: str = "",
        proxy: str = "",
    ) -> Tuple[Optional[bytes], str]:
        """Fetch an HD thumbnail via Telethon (works for unjoined private discussion comments via GetReplies)."""
        cache_key = f"tg_hd:{chat.lower()}:{origin}:{anchor_post_id}:{msg_id}"
        cached = self.get_bytes(cache_key)
        if cached:
            return cached, "image/jpeg"

        # Fall back to any previously stored stripped thumb if Telethon is not ready
        stripped_key = f"tg_stripped:{chat.lower()}:{origin}:{anchor_post_id}:{msg_id}"
        if not (api_id and api_hash and has_telethon_session(project_root)):
            stripped = self.get_bytes(stripped_key)
            if stripped:
                return stripped, "image/jpeg"
            return None, ""

        async def _pull() -> Optional[bytes]:
            from telethon import TelegramClient  # type: ignore
            from telethon.tl.types import PeerChannel  # type: ignore

            session_base = get_telethon_session_path(project_root)
            proxy_tuple = parse_proxy_for_telethon(proxy)
            client = TelegramClient(
                str(session_base),
                int(api_id),
                api_hash.strip(),
                proxy=proxy_tuple,
                connection_retries=2,
                retry_delay=1,
                request_retries=2,
            )
            try:
                await asyncio.wait_for(client.connect(), timeout=12.0)
                if not await client.is_user_authorized():
                    return None
                if chat.lower() == "saved":
                    entity: Any = await client.get_entity("me")
                elif is_private or chat.isdigit():
                    try:
                        entity = await client.get_entity(PeerChannel(int(chat)))
                    except Exception:
                        await client.get_dialogs(limit=200)
                        entity = await client.get_entity(PeerChannel(int(chat)))
                else:
                    entity = await client.get_entity(chat)

                msg_obj: Any = None
                if origin == "comment" and anchor_post_id > 0:
                    async for m in client.iter_messages(
                        entity,
                        reply_to=int(anchor_post_id),
                        min_id=max(0, int(msg_id) - 1),
                        max_id=int(msg_id) + 1,
                        limit=3,
                    ):
                        if getattr(m, "id", None) == int(msg_id):
                            msg_obj = m
                            break
                else:
                    msg_obj = await client.get_messages(entity, ids=int(msg_id))

                if msg_obj is None:
                    return None
                # Request lightweight medium thumbnail (~15-40KB), never full 2GB videos
                raw = await asyncio.wait_for(
                    client.download_media(msg_obj, file=bytes, thumb=-1),
                    timeout=15.0,
                )
                if isinstance(raw, (bytes, bytearray)) and len(raw) > 0:
                    return bytes(raw)
                return None
            except Exception:
                return None
            finally:
                try:
                    await client.disconnect()
                except Exception:
                    pass

        with self._telethon_lock:
            # Re-check cache in case another request just populated it
            cached2 = self.get_bytes(cache_key)
            if cached2:
                return cached2, "image/jpeg"
            try:
                data = asyncio.run(_pull())
            except Exception:
                data = None
            if data:
                self.put_bytes(cache_key, data)
                return data, "image/jpeg"

        stripped = self.get_bytes(stripped_key)
        if stripped:
            return stripped, "image/jpeg"
        return None, ""
