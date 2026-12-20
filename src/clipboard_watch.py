from __future__ import annotations

import ctypes
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .parser import ParsedLink, extract_links_from_text


CF_UNICODETEXT = 13
MAX_RECENT_ITEMS = 30

_WIN32_LOCK = threading.Lock()
_WIN32_FUNCS: Optional[Tuple[Any, Any]] = None


def _get_win32_clipboard_dlls() -> Optional[Tuple[Any, Any]]:
    """Lazily load and configure 64-bit-safe ctypes prototypes for user32 & kernel32."""
    global _WIN32_FUNCS
    if sys.platform != "win32":
        return None
    if _WIN32_FUNCS is not None:
        return _WIN32_FUNCS
    with _WIN32_LOCK:
        if _WIN32_FUNCS is not None:
            return _WIN32_FUNCS
        try:
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            user32.OpenClipboard.argtypes = [wintypes.HWND]
            user32.OpenClipboard.restype = wintypes.BOOL
            user32.CloseClipboard.argtypes = []
            user32.CloseClipboard.restype = wintypes.BOOL
            user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
            user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
            user32.GetClipboardData.argtypes = [wintypes.UINT]
            user32.GetClipboardData.restype = wintypes.HANDLE

            kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
            kernel32.GlobalSize.restype = ctypes.c_size_t
            kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
            kernel32.GlobalLock.restype = wintypes.LPVOID
            kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
            kernel32.GlobalUnlock.restype = wintypes.BOOL

            _WIN32_FUNCS = (user32, kernel32)
            return _WIN32_FUNCS
        except Exception:
            return None


def _read_windows_clipboard_optional(*, retries: int = 3, retry_delay: float = 0.02) -> Optional[str]:
    """Read CF_UNICODETEXT from Windows clipboard; return `None` only on transient lock/error."""
    dlls = _get_win32_clipboard_dlls()
    if dlls is None:
        return ""
    user32, kernel32 = dlls

    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
    except Exception:
        return None

    attempts = max(1, int(retries))
    opened = False
    for attempt in range(attempts):
        try:
            if user32.OpenClipboard(None):
                opened = True
                break
        except Exception:
            return None
        if attempt + 1 < attempts:
            time.sleep(max(0.005, float(retry_delay)))

    if not opened:
        return None

    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        size = kernel32.GlobalSize(handle)
        if not size or size > 4 * 1024 * 1024:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            # Some producers omit the terminating NUL. Never scan beyond HGLOBAL.
            text = ctypes.wstring_at(ptr, size // ctypes.sizeof(ctypes.c_wchar))
            return text.partition("\0")[0]
        finally:
            try:
                kernel32.GlobalUnlock(handle)
            except Exception:
                pass
    except Exception:
        return None
    finally:
        try:
            user32.CloseClipboard()
        except Exception:
            pass


def read_windows_clipboard_text(*, retries: int = 3, retry_delay: float = 0.02) -> str:
    """Safely read Unicode text from the Windows clipboard using stdlib ctypes (never raises)."""
    res = _read_windows_clipboard_optional(retries=retries, retry_delay=retry_delay)
    return res if isinstance(res, str) else ""


class ClipboardWatcher:
    """Background watcher that captures newly copied Telegram & Telegraph links from the clipboard."""

    def __init__(
        self,
        on_links: Callable[[List[ParsedLink]], int],
        should_pause: Optional[Callable[[], Optional[str]]] = None,
        poll_interval: float = 0.8,
        reader: Optional[Callable[[], str]] = None,
    ) -> None:
        self._on_links = on_links
        self._should_pause = should_pause
        self.poll_interval = max(0.02, float(poll_interval or 0.8))
        self._custom_reader = reader

        self._lock = threading.Lock()
        self._enabled: bool = False
        self._paused: bool = False
        self._ignore_own_links: bool = True
        self._captured_count: int = 0
        self._duplicate_skipped_count: int = 0
        self._own_copy_suppressed_count: int = 0
        self._recent: List[Dict[str, Any]] = []
        self._seen_keys: Set[Tuple[str, int]] = set()
        self._own_copy_texts: Dict[str, float] = {}
        self._own_copy_keys: Dict[Tuple[str, int], float] = {}
        self._last_text: Optional[str] = None
        self._paused_by_quota: bool = False
        self._pause_reason: str = ""

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _safe_read(self) -> Optional[str]:
        if self._custom_reader is not None:
            try:
                val = self._custom_reader()
                return val if isinstance(val, str) else ""
            except Exception:
                return None
        return _read_windows_clipboard_optional()

    def _check_pause_reason(self) -> Optional[str]:
        if self._should_pause is None:
            return None
        try:
            res = self._should_pause()
        except Exception:
            return None
        if isinstance(res, str):
            return res.strip() or None
        if res:
            return "已达到下载上限，剪贴板自动监听已暂停"
        return None

    def _pause_for_quota(self, reason: str) -> None:
        with self._lock:
            self._enabled = False
            self._paused_by_quota = True
            self._pause_reason = reason
            self._stop_event.set()

    def _status_locked(self) -> Dict[str, Any]:
        return {
            "enabled": self._enabled,
            "paused": self._paused,
            "ignore_own_links": self._ignore_own_links,
            "captured_count": self._captured_count,
            "duplicate_skipped_count": self._duplicate_skipped_count,
            "own_copy_suppressed_count": self._own_copy_suppressed_count,
            "recent": [dict(item) for item in self._recent],
            "paused_by_quota": self._paused_by_quota,
            "pause_reason": self._pause_reason,
        }

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return self._status_locked()

    def pause(self) -> Dict[str, Any]:
        """Temporarily pause clipboard capture without forgetting seen links or shutting down."""
        with self._lock:
            self._paused = True
            return self._status_locked()

    def resume(self) -> Dict[str, Any]:
        """Resume clipboard capture, snapshotting current clipboard so text copied while paused is not auto-fired."""
        snap = self._safe_read()
        with self._lock:
            self._paused = False
            if snap is not None:
                self._last_text = snap
            return self._status_locked()

    def set_ignore_own_links(self, ignore: bool) -> Dict[str, Any]:
        with self._lock:
            self._ignore_own_links = bool(ignore)
            return self._status_locked()

    def register_own_copy(self, text: str, *, ttl_seconds: float = 120.0) -> Dict[str, Any]:
        """Register text/links copied by this app itself so loopback capture is suppressed (T14)."""
        norm = (text or "").strip()
        if not norm:
            return self.status()
        expires = time.time() + max(5.0, float(ttl_seconds or 120.0))
        links = extract_links_from_text(norm)
        with self._lock:
            self._own_copy_texts[norm] = expires
            for ln in links:
                self._own_copy_keys[ln.dedup_key] = expires
            # Bound cache size
            now = time.time()
            self._own_copy_texts = {k: v for k, v in self._own_copy_texts.items() if v > now}
            self._own_copy_keys = {k: v for k, v in self._own_copy_keys.items() if v > now}
            return self._status_locked()

    def start(self) -> Dict[str, Any]:
        """Start background clipboard monitoring, snapshotting current clipboard text so old content is ignored."""
        with self._lock:
            if self._enabled and self._thread is not None and self._thread.is_alive():
                self._paused = False
                return self._status_locked()

        # Snapshot existing clipboard text BEFORE starting so pre-existing clipboard links are never auto-downloaded
        initial_text = self._safe_read()

        with self._lock:
            if self._enabled and self._thread is not None and self._thread.is_alive():
                self._paused = False
                return self._status_locked()
            self._last_text = initial_text if initial_text is not None else ""
            self._paused = False
            self._paused_by_quota = False
            self._pause_reason = ""
            stop_ev = threading.Event()
            self._stop_event = stop_ev
            self._enabled = True
            t = threading.Thread(
                target=self._poll_loop,
                args=(stop_ev,),
                daemon=True,
                name="clipboard-watcher",
            )
            self._thread = t
            t.start()

        return self.status()

    def stop(self) -> Dict[str, Any]:
        """Stop background clipboard monitoring cleanly."""
        with self._lock:
            self._enabled = False
            self._paused = False
            self._stop_event.set()
            t = self._thread
            self._thread = None

        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)

        return self.status()

    def clear_seen(self) -> Dict[str, Any]:
        """Reset in-session deduplication set, captured count, and recent log."""
        is_running = False
        with self._lock:
            is_running = self._enabled
        snap = self._safe_read() if is_running else None

        with self._lock:
            self._seen_keys.clear()
            self._captured_count = 0
            self._duplicate_skipped_count = 0
            self._own_copy_suppressed_count = 0
            self._recent.clear()
            self._paused_by_quota = False
            self._pause_reason = ""
            if is_running and snap is not None:
                # Keep current clipboard snapshotted so clearing doesn't immediately re-trigger stale clipboard text
                self._last_text = snap
            elif not is_running:
                self._last_text = None

        return self.status()

    def poll_once(self) -> int:
        """Perform a single clipboard check; returns the number of newly captured links."""
        with self._lock:
            if not self._enabled or self._paused:
                return 0

        # Proactively pause if quota has already triggered
        pause_reason = self._check_pause_reason()
        if pause_reason:
            self._pause_for_quota(pause_reason)
            return 0

        text = self._safe_read()
        if text is None:
            return 0

        with self._lock:
            if not self._enabled or self._paused:
                return 0
            if text == self._last_text:
                return 0
            self._last_text = text

        stripped = text.strip()
        if not stripped:
            return 0

        # Self-copy loopback suppression (T14): never re-capture text/links generated by this app
        now = time.time()
        with self._lock:
            ignore_own = self._ignore_own_links
            if ignore_own:
                exp = self._own_copy_texts.get(stripped, 0.0)
                if exp > now:
                    self._own_copy_suppressed_count += 1
                    return 0

        links = extract_links_from_text(text)
        if not links:
            return 0

        with self._lock:
            if not self._enabled or self._paused:
                return 0
            filtered_links = []
            for ln in links:
                if self._ignore_own_links and self._own_copy_keys.get(ln.dedup_key, 0.0) > now:
                    self._own_copy_suppressed_count += 1
                    continue
                if ln.dedup_key in self._seen_keys:
                    self._duplicate_skipped_count += 1
                    continue
                filtered_links.append(ln)
            new_links = filtered_links

        if not new_links:
            return 0

        # Re-check pause right before invoking callback
        pause_reason = self._check_pause_reason()
        if pause_reason:
            self._pause_for_quota(pause_reason)
            return 0

        with self._lock:
            if not self._enabled:
                return 0
            # A concurrent poll may have claimed some of these during the quota check.
            new_links = [ln for ln in new_links if ln.dedup_key not in self._seen_keys]
            if not new_links:
                return 0
            self._seen_keys.update(ln.dedup_key for ln in new_links)

        try:
            added = self._on_links(new_links)
            count = (
                int(added)
                if isinstance(added, int) and not isinstance(added, bool) and added >= 0
                else len(new_links)
            )
        except Exception:
            count = 0

        count = min(count, len(new_links))
        if count < len(new_links):
            # A failed enqueue should be retryable when the link is copied again.
            with self._lock:
                self._seen_keys.difference_update(ln.dedup_key for ln in new_links[count:])
        if count > 0:
            now = time.time()
            recent_entries = [
                {
                    "url": ln.canonical_url,
                    "chat": ln.chat,
                    "post_id": ln.post_id,
                    "is_telegraph": ln.is_telegraph,
                    "captured_at": now,
                }
                for ln in reversed(new_links[:count])
            ]
            with self._lock:
                self._captured_count += count
                self._recent = (recent_entries + self._recent)[:MAX_RECENT_ITEMS]

        return count

    def _poll_loop(self, stop_ev: threading.Event) -> None:
        while not stop_ev.is_set():
            if stop_ev.wait(self.poll_interval):
                break
            try:
                self.poll_once()
            except Exception:
                pass
