from __future__ import annotations

import inspect
import json
import os
import queue
import re
import shutil
import tempfile
import threading
import time
import uuid
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .categorizer import CLASSIFICATION_MODES, DEFAULT_LIBRARY_ROOT
from .clipboard_watch import ClipboardWatcher
from .library import ComicLibrary
from .packager import (
    ComicMetadata,
    _sha256_file,
    rebuild_pdf_from_verified_cbz,
    repackage_folder,
    verify_cbz_archive,
    verify_pdf_file,
)
from .parser import VALID_MEDIA_MODES, ParsedLink, parse_any_link
from .proxy_detect import detect_windows_proxy, normalize_proxy_url
from .smart_rules import reconcile_manifest_delivery, verify_media_file_item
from .storage import write_json_atomic
from .tdl_engine import (
    BYTES_PER_GB,
    DownloadOptions,
    DownloadResult,
    NotLoggedInError,
    PrivateDiscussionError,
    QuotaExceededError,
    QuotaGuard,
    SpeedEtaTracker,
    _is_saved_direct_link,
    check_disk_space_budget,
    classify_and_package_comic,
    download_comic_with_tdl,
)
from .telegraph import download_comic_from_telegraph
from .telethon_engine import download_comic_with_telethon, has_telethon_session


VALID_ENGINES = ("auto", "tdl", "telethon")
VALID_QUOTA_SCOPES = ("session", "per_job")
VALID_QUOTA_ACTIONS = ("stop_all", "finish_current")
MAX_HISTORY_JOBS = 100
_SAVED_DIRECT_URL_RE = re.compile(r"^tg://saved/(\d+)/?$", re.IGNORECASE)


def _canonical_job_url(link: ParsedLink) -> str:
    if _is_saved_direct_link(link):
        return f"tg://saved/{link.post_id}"
    return link.canonical_url


def _parse_job_url(url: str) -> Optional[ParsedLink]:
    """Parse any job URL via `parse_any_link`, with defensive fallback for `tg://saved/<id>`."""
    raw = (url or "").strip()
    if not raw:
        return None
    parsed = parse_any_link(raw)
    if parsed is not None:
        return parsed
    m = _SAVED_DIRECT_URL_RE.fullmatch(raw)
    if m:
        mid = int(m.group(1))
        if mid > 0:
            link = ParsedLink(
                raw_url=f"tg://saved/{mid}",
                chat="saved",
                post_id=mid,
                is_private=False,
            )
            setattr(link, "is_saved_direct", True)
            return link
    return None


def _norm_path_key(path: Any) -> str:
    if not path:
        return ""
    try:
        return os.path.normcase(str(Path(str(path)).resolve()))
    except OSError:
        return os.path.normcase(str(path))


def _default_output_dir(project_root: Path) -> str:
    """Keep new libraries inside this checkout, independent of mounted drives."""
    return str((project_root / DEFAULT_LIBRARY_ROOT).resolve())


@dataclass
class JobState:
    id: str
    url: str
    chat: str
    post_id: int
    engine: str
    status: str = "queued"  # queued | running | done | stopped_quota | error | cancelled | interrupted
    stage: str = "等待开始"
    percent: int = 0
    created_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    title: str = ""
    image_count: int = 0
    cover_count: int = 0
    attachment_count: int = 0
    folder_path: Optional[str] = None
    cbz_path: Optional[str] = None
    pdf_path: Optional[str] = None
    error: str = ""
    is_private_discussion_error: bool = False
    logs: List[str] = field(default_factory=list)
    category: str = ""
    series_name: Optional[str] = None
    author: Optional[str] = None
    tags: List[str] = field(default_factory=list)
    comic_id: Optional[str] = None
    skipped_duplicate: bool = False
    downloaded_pages: int = 0
    expected_pages: int = 0
    corrupt_skipped: int = 0
    duplicate_skipped: int = 0
    source_kind: str = "telegram"
    video_count: int = 0
    novel_count: int = 0
    downloaded_bytes: int = 0
    quota_stopped: bool = False
    quota_reason: str = ""
    content_type: str = "comic"
    media_mode: str = "all"
    speed_bps: float = 0.0
    eta_seconds: Optional[int] = None
    resumable: bool = False
    comment_id: Optional[int] = None
    scope: str = ""
    manifest_hash: str = ""
    locked_item_count: int = 0
    scope_verified: bool = True
    comment_scan_status: str = "verified"
    media_verified: bool = False
    archive_built: bool = False
    full_book_complete: bool = False
    delivery_badge: str = ""
    quota_stopped_page: int = 0
    quota_remaining_items: int = 0
    scan_diagnostics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "chat": self.chat,
            "post_id": self.post_id,
            "engine": self.engine,
            "status": self.status,
            "stage": self.stage,
            "percent": self.percent,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "title": self.title,
            "image_count": self.image_count,
            "cover_count": self.cover_count,
            "attachment_count": self.attachment_count,
            "folder_path": self.folder_path,
            "cbz_path": self.cbz_path,
            "pdf_path": self.pdf_path,
            "error": self.error,
            "is_private_discussion_error": self.is_private_discussion_error,
            "logs": self.logs[-150:],
            "category": self.category,
            "series_name": self.series_name,
            "author": self.author,
            "tags": list(self.tags),
            "comic_id": self.comic_id,
            "skipped_duplicate": self.skipped_duplicate,
            "downloaded_pages": self.downloaded_pages,
            "expected_pages": self.expected_pages,
            "corrupt_skipped": self.corrupt_skipped,
            "duplicate_skipped": self.duplicate_skipped,
            "source_kind": self.source_kind,
            "video_count": self.video_count,
            "novel_count": self.novel_count,
            "downloaded_bytes": self.downloaded_bytes,
            "quota_stopped": self.quota_stopped,
            "quota_reason": self.quota_reason,
            "content_type": self.content_type,
            "media_mode": self.media_mode,
            "speed_bps": round(float(self.speed_bps or 0.0), 1),
            "eta_seconds": int(self.eta_seconds) if self.eta_seconds is not None else None,
            "resumable": bool(self.resumable),
            "comment_id": int(self.comment_id) if self.comment_id else None,
            "scope": self.scope,
            "manifest_hash": self.manifest_hash,
            "locked_item_count": int(self.locked_item_count or 0),
            "scope_verified": bool(self.scope_verified),
            "comment_scan_status": str(self.comment_scan_status or "verified"),
            "media_verified": bool(self.media_verified),
            "archive_built": bool(self.archive_built),
            "full_book_complete": bool(self.full_book_complete),
            "delivery_badge": str(self.delivery_badge or ""),
            "quota_stopped_page": int(self.quota_stopped_page or 0),
            "quota_remaining_items": int(self.quota_remaining_items or 0),
            "scan_diagnostics": dict(self.scan_diagnostics or {}),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "JobState":
        status = str(data.get("status") or "error")
        stage = str(data.get("stage") or "")
        error = str(data.get("error") or "")
        resumable = bool(data.get("resumable", False))
        if status in ("queued", "running"):
            status = "interrupted"
            stage = "上次运行中断（可一键恢复）"
            resumable = True
            if not error:
                error = "任务在上次运行中断前未完成，可一键恢复继续下载。"
        elif status == "interrupted":
            if "resumable" not in data:
                resumable = True
            if not stage:
                stage = "上次运行中断（可一键恢复）"
        else:
            resumable = False
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:10]),
            url=str(data.get("url") or ""),
            chat=str(data.get("chat") or ""),
            post_id=int(data.get("post_id") or 0),
            engine=str(data.get("engine") or "auto"),
            status=status,
            stage=stage,
            percent=int(data.get("percent") or 0),
            created_at=float(data.get("created_at") or time.time()),
            finished_at=float(data["finished_at"]) if data.get("finished_at") is not None else None,
            title=str(data.get("title") or ""),
            image_count=int(data.get("image_count") or 0),
            cover_count=int(data.get("cover_count") or 0),
            attachment_count=int(data.get("attachment_count") or 0),
            folder_path=str(data["folder_path"]) if data.get("folder_path") else None,
            cbz_path=str(data["cbz_path"]) if data.get("cbz_path") else None,
            pdf_path=str(data["pdf_path"]) if data.get("pdf_path") else None,
            error=error,
            is_private_discussion_error=bool(data.get("is_private_discussion_error", False)),
            logs=[str(x) for x in (data.get("logs") or [])][-150:],
            category=str(data.get("category") or ""),
            series_name=str(data["series_name"]) if data.get("series_name") else None,
            author=str(data["author"]) if data.get("author") else None,
            tags=[str(x) for x in (data.get("tags") or [])],
            comic_id=str(data["comic_id"]) if data.get("comic_id") else None,
            skipped_duplicate=bool(data.get("skipped_duplicate", False)),
            downloaded_pages=int(data.get("downloaded_pages") or 0),
            expected_pages=int(data.get("expected_pages") or 0),
            corrupt_skipped=int(data.get("corrupt_skipped") or 0),
            duplicate_skipped=int(data.get("duplicate_skipped") or 0),
            source_kind=str(data.get("source_kind") or "telegram"),
            video_count=int(data.get("video_count") or 0),
            novel_count=int(data.get("novel_count") or 0),
            downloaded_bytes=int(data.get("downloaded_bytes") or 0),
            quota_stopped=bool(data.get("quota_stopped", False)),
            quota_reason=str(data.get("quota_reason") or ""),
            content_type=str(data.get("content_type") or "comic"),
            media_mode=str(data.get("media_mode") or "all"),
            speed_bps=0.0,
            eta_seconds=None,
            resumable=resumable,
            comment_id=int(data["comment_id"]) if data.get("comment_id") else None,
            scope=str(data.get("scope") or ""),
            manifest_hash=str(data.get("manifest_hash") or ""),
            locked_item_count=int(data.get("locked_item_count") or 0),
            scope_verified=bool(data.get("scope_verified", True)),
            comment_scan_status=str(data.get("comment_scan_status") or "verified"),
            media_verified=bool(data.get("media_verified", False)),
            archive_built=bool(data.get("archive_built", False)),
            full_book_complete=bool(data.get("full_book_complete", False)),
            delivery_badge=str(data.get("delivery_badge") or ""),
            quota_stopped_page=int(data.get("quota_stopped_page") or 0),
            quota_remaining_items=int(data.get("quota_remaining_items") or 0),
            scan_diagnostics=dict(data.get("scan_diagnostics") or {}) if isinstance(data.get("scan_diagnostics"), dict) else {},
        )


class ConfigStore:
    _BOOL_KEYS = (
        "include_cover",
        "only_images_and_comics",
        "include_archives",
        "only_main_uploader",
        "dedup_images",
        "skip_downloaded",
        "make_cbz",
        "make_pdf",
        "keep_folder",
        "use_takeout",
        "lan_share_enabled",
    )

    def __init__(self, project_root: Path) -> None:
        self.project_root = Path(project_root).resolve()
        self.config_path = self.project_root / "config.json"
        self._lock = threading.Lock()
        self._data = self._load_or_init()

    def _defaults(self) -> Dict[str, Any]:
        return {
            "output_dir": _default_output_dir(self.project_root),
            "classification_mode": "smart",
            "proxy": "",  # Probe once in _load_or_init, only when no proxy was saved.
            "include_cover": True,
            "only_images_and_comics": True,
            "include_archives": True,
            "only_main_uploader": False,
            "dedup_images": True,
            "skip_downloaded": True,
            "make_cbz": True,
            "make_pdf": False,
            "keep_folder": True,
            "threads": 1,
            "limit": 4,
            "engine": "auto",
            "use_takeout": False,
            "telethon_api_id": "",
            "telethon_api_hash": "",
            "lan_share_enabled": False,
            "media_mode": "all",
            "max_download_gb": 0.0,
            "max_download_files": 0,
            "quota_scope": "session",
            "quota_action": "stop_all",
            "clipboard_mode": "direct",
        }

    def _load_or_init(self) -> Dict[str, Any]:
        defaults = self._defaults()
        default_dir = defaults["output_dir"]
        is_v1_config = False
        if self.config_path.exists():
            try:
                saved = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    is_v1_config = (
                        "classification_mode" not in saved
                        and "skip_downloaded" not in saved
                        and "dedup_images" not in saved
                    )
                    defaults.update(saved)
            except Exception:
                pass

        # Auto-migrate legacy v1 defaults (threads=4 -> 1, engine="tdl" -> "auto")
        if is_v1_config:
            if defaults.get("threads") == 4 and defaults.get("limit") == 4:
                defaults["threads"] = 1
            if str(defaults.get("engine") or "").lower() == "tdl":
                defaults["engine"] = "auto"

        # Resolve relative paths against the project, preserving explicit library locations.
        raw_out = str(defaults.get("output_dir") or "").strip()
        if not raw_out:
            defaults["output_dir"] = default_dir
        else:
            out_path = Path(raw_out)
            if not out_path.is_absolute():
                defaults["output_dir"] = str((self.project_root / out_path).resolve())

        # Normalize enum values
        if str(defaults.get("classification_mode") or "").lower() not in CLASSIFICATION_MODES:
            defaults["classification_mode"] = "smart"
        else:
            defaults["classification_mode"] = str(defaults["classification_mode"]).lower()

        if str(defaults.get("engine") or "").lower() not in VALID_ENGINES:
            defaults["engine"] = "auto"
        else:
            defaults["engine"] = str(defaults["engine"]).lower()

        if str(defaults.get("media_mode") or "").lower() not in VALID_MEDIA_MODES:
            defaults["media_mode"] = "all"
        else:
            defaults["media_mode"] = str(defaults["media_mode"]).lower()

        if str(defaults.get("quota_scope") or "").lower() not in VALID_QUOTA_SCOPES:
            defaults["quota_scope"] = "session"
        else:
            defaults["quota_scope"] = str(defaults["quota_scope"]).lower()

        if str(defaults.get("quota_action") or "").lower() not in VALID_QUOTA_ACTIONS:
            defaults["quota_action"] = "stop_all"
        else:
            defaults["quota_action"] = str(defaults["quota_action"]).lower()

        if str(defaults.get("clipboard_mode") or "").lower() not in ("direct", "cart"):
            defaults["clipboard_mode"] = "direct"
        else:
            defaults["clipboard_mode"] = str(defaults["clipboard_mode"]).lower()

        try:
            gb_raw = defaults.get("max_download_gb", 0.0)
            defaults["max_download_gb"] = max(0.0, float(gb_raw if gb_raw not in (None, "") else 0.0))
        except (TypeError, ValueError):
            defaults["max_download_gb"] = 0.0

        try:
            files_raw = defaults.get("max_download_files", 0)
            defaults["max_download_files"] = max(0, int(float(files_raw if files_raw not in (None, "") else 0)))
        except (TypeError, ValueError):
            defaults["max_download_files"] = 0

        # Clamp integer fields
        for int_key, fallback_val in (("threads", 1), ("limit", 4)):
            try:
                defaults[int_key] = max(1, min(16, int(defaults.get(int_key, fallback_val))))
            except (TypeError, ValueError):
                defaults[int_key] = fallback_val

        # Normalize boolean fields
        for bkey in self._BOOL_KEYS:
            defaults[bkey] = bool(defaults.get(bkey, False))

        # Normalize proxy; if blank, try auto-detect once
        defaults["proxy"] = normalize_proxy_url(str(defaults.get("proxy") or ""))
        if not defaults["proxy"]:
            detected = detect_windows_proxy()
            if detected:
                defaults["proxy"] = detected

        self._save_unlocked(defaults)
        return defaults

    def _save_unlocked(self, data: Dict[str, Any]) -> None:
        write_json_atomic(self.config_path, data)

    def get(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._data)

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        allowed = set(self._defaults().keys())
        with self._lock:
            for k, v in patch.items():
                if k not in allowed:
                    continue
                if k == "proxy":
                    self._data[k] = normalize_proxy_url(str(v or ""))
                elif k == "output_dir":
                    raw = str(v or "").strip()
                    if raw:
                        p = Path(raw)
                        if not p.is_absolute():
                            p = (self.project_root / p).resolve()
                        self._data[k] = str(p)
                elif k == "classification_mode":
                    val = str(v or "smart").strip().lower()
                    if val in CLASSIFICATION_MODES:
                        self._data[k] = val
                elif k in ("threads", "limit"):
                    try:
                        self._data[k] = max(1, min(16, int(v)))
                    except (TypeError, ValueError):
                        pass
                elif k in self._BOOL_KEYS:
                    self._data[k] = bool(v)
                elif k == "engine":
                    val = str(v or "auto").strip().lower()
                    if val in VALID_ENGINES:
                        self._data[k] = val
                elif k == "media_mode":
                    val = str(v or "all").strip().lower()
                    if val in VALID_MEDIA_MODES:
                        self._data[k] = val
                elif k == "quota_scope":
                    val = str(v or "session").strip().lower()
                    if val in VALID_QUOTA_SCOPES:
                        self._data[k] = val
                elif k == "quota_action":
                    val = str(v or "stop_all").strip().lower()
                    if val in VALID_QUOTA_ACTIONS:
                        self._data[k] = val
                elif k == "clipboard_mode":
                    val = str(v or "direct").strip().lower()
                    if val in ("direct", "cart"):
                        self._data[k] = val
                elif k == "max_download_gb":
                    try:
                        self._data[k] = max(0.0, float(v if v not in (None, "") else 0.0))
                    except (TypeError, ValueError):
                        pass
                elif k == "max_download_files":
                    try:
                        self._data[k] = max(0, int(float(v if v not in (None, "") else 0)))
                    except (TypeError, ValueError):
                        pass
                else:
                    self._data[k] = str(v or "").strip()
            self._save_unlocked(self._data)
            return dict(self._data)


class JobManager:
    def __init__(
        self,
        project_root: Path,
        config_store: ConfigStore,
        library: Optional[ComicLibrary] = None,
    ) -> None:
        self.project_root = Path(project_root).resolve()
        self.config_store = config_store
        self.history_path = self.project_root / "data" / "jobs_history.json"
        self.meta_path = self.project_root / "data" / "jobs_state_meta.json"
        self.batch_cooldown_sec: float = 0.25

        self._lib_lock = threading.RLock()
        self._library: Optional[ComicLibrary] = library
        self._library_root_key: Optional[str] = (
            _norm_path_key(library.library_root) if library is not None else None
        )
        self._explicit_library_initial_cfg_dir: Optional[str] = (
            _norm_path_key(config_store.get().get("output_dir")) if library is not None else None
        )

        self._lock = threading.Lock()
        self._history_lock = threading.Lock()
        self._jobs: Dict[str, JobState] = {}
        self._job_order: List[str] = []
        self._job_specs: Dict[str, Tuple[ParsedLink, Dict[str, Any]]] = {}
        self._job_delivery: Dict[str, Dict[str, Any]] = {}
        self._idempotency_map: Dict[str, List[str]] = {}
        self._cancel_events: Dict[str, threading.Event] = {}
        self._queue: "queue.Queue[Tuple[str, ParsedLink, DownloadOptions]]" = queue.Queue()

        # Live session quota accounting ("下多少G或者多少张自动停止")
        self._session_bytes: int = 0
        self._session_files: int = 0
        self._active_job_bytes: int = 0
        self._active_job_files: int = 0
        self._active_guard: Optional[QuotaGuard] = None
        self._quota_triggered: bool = False
        self._quota_reason: str = ""

        # Timed / idle download schedule (persisted, honest scheduler_active=False, never auto-starts OS or shuts down)
        self._schedule_path = self.project_root / "data" / "schedule_config.json"
        self._schedule_cfg: Dict[str, Any] = {
            "enabled": False,
            "paused": False,
            "start_hour": 23,
            "end_hour": 7,
            "rate_limit_kbps": 0,
            "respect_flood_wait": True,
            "auto_shutdown": False,
            "auto_start_os": False,
            "missed_policy": "ask",
            "missed_runs": [],
            "last_triggered_window": "",
            "scheduler_active": False,
            "scheduler_notice": "已保存规则，当前不会自动执行（未启用后台定时调度器；如需执行请手动触发或开启调度）",
        }
        self._load_schedule_config()
        self._last_persist_error: str = ""
        self._last_persist_exc: Optional[BaseException] = None

        self._clipboard_lock = threading.Lock()
        self._clipboard_watcher: Optional[ClipboardWatcher] = None
        self._clipboard_cart_handler: Optional[Callable[[List[ParsedLink]], int]] = None
        self._clipboard_inbox: List[Dict[str, Any]] = []

        self._load_history()
        self._worker = threading.Thread(target=self._worker_loop, daemon=True)
        self._worker.start()

    def set_clipboard_cart_handler(self, handler: Optional[Callable[[List[ParsedLink]], int]]) -> None:
        with self._clipboard_lock:
            self._clipboard_cart_handler = handler

    def list_clipboard_inbox(self) -> List[Dict[str, Any]]:
        with self._clipboard_lock:
            return list(self._clipboard_inbox)

    def clear_clipboard_inbox(self) -> None:
        with self._clipboard_lock:
            self._clipboard_inbox.clear()

    def get_clipboard_watcher(self) -> ClipboardWatcher:
        """Lazily create and return a ClipboardWatcher wired to cart-inbox or direct enqueue."""
        if self._clipboard_watcher is not None:
            return self._clipboard_watcher
        with self._clipboard_lock:
            if self._clipboard_watcher is None:
                def _on_links(links: List[ParsedLink]) -> int:
                    mode = str(self.config_store.get().get("clipboard_mode") or "direct").lower()
                    if mode == "cart":
                        handler = self._clipboard_cart_handler
                        if callable(handler):
                            return int(handler(links) or 0)
                        added_inbox = 0
                        for ln in links:
                            self._clipboard_inbox.insert(
                                0,
                                {
                                    "url": _canonical_job_url(ln),
                                    "chat": ln.chat,
                                    "post_id": ln.post_id,
                                    "comment_id": ln.comment_id,
                                    "captured_at": time.time(),
                                },
                            )
                            added_inbox += 1
                        self._clipboard_inbox = self._clipboard_inbox[:50]
                        return added_inbox
                    added = 0
                    for ln in links:
                        self.enqueue(ln)
                        added += 1
                    return added

                def _should_pause() -> Optional[str]:
                    qs = self.get_quota_status()
                    if qs.get("quota_triggered"):
                        return str(qs.get("quota_reason") or "已达到下载上限，剪贴板监听已自动暂停")
                    return None

                self._clipboard_watcher = ClipboardWatcher(
                    on_links=_on_links,
                    should_pause=_should_pause,
                )
            return self._clipboard_watcher

    def get_quota_status(self) -> Dict[str, Any]:
        """Return live cumulative session quota usage, in-flight reservations, remaining, unknown size, and disk headroom (T09)."""
        cfg = self.config_store.get()
        max_gb = float(cfg.get("max_download_gb") or 0.0)
        max_files = int(cfg.get("max_download_files") or 0)
        max_bytes = int(max_gb * BYTES_PER_GB) if max_gb > 0 else 0
        out_dir = Path(str(cfg.get("output_dir") or _default_output_dir(self.project_root)))
        disk_info = check_disk_space_budget(
            out_dir,
            source_bytes=max(0, max_bytes),
            make_cbz=bool(cfg.get("make_cbz", True)),
            make_pdf=bool(cfg.get("make_pdf", False)),
            keep_folder=bool(cfg.get("keep_folder", True)),
        )
        with self._lock:
            total_bytes = self._session_bytes + self._active_job_bytes
            total_files = self._session_files + self._active_job_files
            triggered = self._quota_triggered
            reason = self._quota_reason
            guard = self._active_guard
            g_snap = guard.snapshot() if guard is not None else None

        in_flight_bytes = int(g_snap["in_flight_bytes"]) if g_snap else 0
        in_flight_files = int(g_snap["in_flight_files"]) if g_snap else 0
        unknown_cnt = int(g_snap["unknown_size_count"]) if g_snap else 0
        rem_bytes = (
            g_snap["remaining_bytes"]
            if (g_snap and g_snap["remaining_bytes"] is not None)
            else (max(0, max_bytes - total_bytes - in_flight_bytes) if max_bytes > 0 else None)
        )
        rem_files = (
            g_snap["remaining_files"]
            if (g_snap and g_snap["remaining_files"] is not None)
            else (max(0, max_files - total_files - in_flight_files) if max_files > 0 else None)
        )
        policy = (
            str(g_snap.get("unknown_size_policy") or "")
            if g_snap
            else str(cfg.get("unknown_size_policy") or "cancellable_chunk")
        )
        if policy not in ("strict_block", "cancellable_chunk"):
            policy = "cancellable_chunk"
        tdl_overshoot = (
            g_snap["tdl_overshoot_bound"]
            if g_snap
            else {
                "bound_bytes": 0,
                "observed_bytes": 0,
                "poll_interval_ms": 100,
                "note": "tdl 子进程按 100ms 轮询采样停止，单文件极限超量受限于单文件体积与 100ms 带宽乘积",
            }
        )
        return {
            "session_bytes": total_bytes,
            "used_bytes": total_bytes,
            "session_gb": round(total_bytes / BYTES_PER_GB, 4),
            "session_files": total_files,
            "used_files": total_files,
            "in_flight_bytes": in_flight_bytes,
            "in_flight_files": in_flight_files,
            "remaining_bytes": rem_bytes,
            "remaining_files": rem_files,
            "unknown_size_count": unknown_cnt,
            "unknown_size_policy": policy,
            "disk_free_bytes": int(disk_info.get("free_bytes") or 0),
            "disk_pack_headroom_bytes": max(0, int(disk_info.get("free_bytes") or 0) - int(disk_info.get("required_bytes") or 0)),
            "tdl_overshoot_bound": tdl_overshoot,
            "max_download_gb": max_gb,
            "max_download_files": max_files,
            "quota_scope": str(cfg.get("quota_scope") or "session"),
            "quota_action": str(cfg.get("quota_action") or "stop_all"),
            "quota_triggered": triggered,
            "quota_reason": reason,
        }

    def reset_session_quota(self) -> Dict[str, Any]:
        """Reset cumulative session downloaded bytes/files and clear quota_triggered flag."""
        with self._lock:
            self._session_bytes = 0
            self._session_files = 0
            self._active_job_bytes = 0
            self._active_job_files = 0
            self._quota_triggered = False
            self._quota_reason = ""
        return self.get_quota_status()

    def _cancel_queued_jobs_for_quota(self, reason: str) -> int:
        """Mark all remaining queued jobs as cancelled due to reaching auto-stop quota."""
        ts = time.strftime("%H:%M:%S")
        cancelled_count = 0
        with self._lock:
            self._quota_triggered = True
            self._quota_reason = reason
            for jid in self._job_order:
                st = self._jobs.get(jid)
                if st and st.status == "queued":
                    ev = self._cancel_events.get(jid)
                    if ev:
                        ev.set()
                    st.status = "cancelled"
                    st.stage = "因达到下载上限自动停止"
                    st.quota_stopped = True
                    st.quota_reason = reason
                    st.speed_bps = 0.0
                    st.eta_seconds = None
                    st.resumable = False
                    st.finished_at = time.time()
                    st.logs.append(f"[{ts}] 因达到下载上限自动停止：{reason}")
                    cancelled_count += 1
        if cancelled_count:
            self._save_history()
        return cancelled_count

    def get_library(self) -> ComicLibrary:
        """Return the ComicLibrary for current `output_dir`, cleanly re-initializing if `output_dir` changed."""
        with self._lib_lock:
            cfg_out = str(self.config_store.get().get("output_dir") or _default_output_dir(self.project_root))
            cfg_key = _norm_path_key(cfg_out)

            if self._library is not None:
                if self._library_root_key == cfg_key:
                    return self._library
                if (
                    self._explicit_library_initial_cfg_dir is not None
                    and cfg_key == self._explicit_library_initial_cfg_dir
                ):
                    return self._library

            self._library = ComicLibrary(Path(cfg_out), project_root=self.project_root)
            self._library_root_key = _norm_path_key(self._library.library_root)
            self._explicit_library_initial_cfg_dir = None
            return self._library

    def _get_library_for_dir(self, target_dir: Path) -> ComicLibrary:
        lib = self.get_library()
        if _norm_path_key(target_dir) == _norm_path_key(lib.library_root):
            return lib
        return ComicLibrary(target_dir, project_root=self.project_root)

    def update_live_quota(self) -> Optional[str]:
        """Re-evaluate active in-flight quota immediately when user updates limits mid-run."""
        cfg = self.config_store.get()
        try:
            max_gb = max(0.0, float(cfg.get("max_download_gb") or 0.0))
        except (TypeError, ValueError):
            max_gb = 0.0
        try:
            max_files = max(0, int(float(cfg.get("max_download_files") or 0)))
        except (TypeError, ValueError):
            max_files = 0
        action = str(cfg.get("quota_action") or "stop_all")
        with self._lock:
            guard = self._active_guard
        if guard is not None:
            reason = guard.update_limits(
                max_download_gb=max_gb,
                max_download_files=max_files,
                quota_action=action,
            )
            if reason:
                self._cancel_queued_jobs_for_quota(reason)
                return reason
        return None

    def _load_schedule_config(self) -> None:
        if not self._schedule_path.is_file():
            return
        try:
            raw = json.loads(self._schedule_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in (
                    "enabled",
                    "paused",
                    "start_hour",
                    "end_hour",
                    "rate_limit_kbps",
                    "respect_flood_wait",
                    "missed_policy",
                    "missed_runs",
                    "last_triggered_window",
                ):
                    if k in raw:
                        self._schedule_cfg[k] = raw[k]
                self._schedule_cfg["auto_shutdown"] = False
                self._schedule_cfg["auto_start_os"] = False
                self._schedule_cfg["scheduler_active"] = False
                self._schedule_cfg["scheduler_notice"] = (
                    "已保存规则，当前不会自动执行（未启用后台定时调度器；如需执行请手动触发或开启调度）"
                )
        except Exception:
            pass

    def _save_schedule_config_locked(self) -> None:
        try:
            self._schedule_path.parent.mkdir(parents=True, exist_ok=True)
            write_json_atomic(self._schedule_path, self._schedule_cfg)
        except Exception:
            pass

    def get_schedule_config(self) -> Dict[str, Any]:
        with self._lock:
            sc = dict(self._schedule_cfg)
            sc["missed_runs"] = list(sc.get("missed_runs") or [])
            sc["scheduler_active"] = False
            sc["scheduler_notice"] = (
                "已保存规则，当前不会自动执行（未启用后台定时调度器；如需执行请手动触发或开启调度）"
            )
            return sc

    def set_schedule_config(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if "enabled" in patch:
                self._schedule_cfg["enabled"] = bool(patch["enabled"])
            if "paused" in patch:
                self._schedule_cfg["paused"] = bool(patch["paused"])
            if "start_hour" in patch:
                try:
                    self._schedule_cfg["start_hour"] = max(0, min(23, int(patch["start_hour"])))
                except (TypeError, ValueError):
                    pass
            if "end_hour" in patch:
                try:
                    self._schedule_cfg["end_hour"] = max(0, min(23, int(patch["end_hour"])))
                except (TypeError, ValueError):
                    pass
            if "rate_limit_kbps" in patch:
                try:
                    self._schedule_cfg["rate_limit_kbps"] = max(0, int(patch["rate_limit_kbps"]))
                except (TypeError, ValueError):
                    pass
            if "missed_policy" in patch:
                mp = str(patch["missed_policy"] or "ask").strip().lower()
                if mp in ("ask", "run_once", "skip"):
                    self._schedule_cfg["missed_policy"] = mp
            action = str(patch.get("action") or "").strip().lower()
            if action == "skip_missed":
                self._schedule_cfg["missed_runs"] = []
            elif action == "record_missed" and patch.get("window_label"):
                runs = list(self._schedule_cfg.get("missed_runs") or [])
                lbl = str(patch["window_label"])
                if not any(r.get("window_label") == lbl for r in runs):
                    runs.append({"window_label": lbl, "recorded_at": time.time(), "status": "pending_decision"})
                self._schedule_cfg["missed_runs"] = runs[-10:]
            elif action == "run_missed":
                self._schedule_cfg["missed_runs"] = []
                self._schedule_cfg["last_triggered_window"] = time.strftime("%Y-%m-%d %H:00")
            # Safety boundary: never enable OS autostart or auto-shutdown silently
            self._schedule_cfg["auto_shutdown"] = False
            self._schedule_cfg["auto_start_os"] = False
            self._schedule_cfg["scheduler_active"] = False
            self._schedule_cfg["scheduler_notice"] = (
                "已保存规则，当前不会自动执行（未启用后台定时调度器；如需执行请手动触发或开启调度）"
            )
            self._save_schedule_config_locked()
            return dict(self._schedule_cfg)

    def is_within_schedule_window(self, now_hour: Optional[int] = None) -> bool:
        with self._lock:
            sc = dict(self._schedule_cfg)
        if sc.get("paused"):
            return False
        if not sc.get("enabled"):
            return True
        h = int(time.localtime().tm_hour if now_hour is None else now_hour) % 24
        start_h = int(sc.get("start_hour", 23)) % 24
        end_h = int(sc.get("end_hour", 7)) % 24
        if start_h == end_h:
            return True
        if start_h < end_h:
            return start_h <= h < end_h
        return h >= start_h or h < end_h

    @staticmethod
    def _sanitize_overrides_for_disk(overrides: Dict[str, Any]) -> Dict[str, Any]:
        """Strip credentials/secrets before persisting job overrides for restart recovery."""
        forbidden = {"proxy", "telethon_api_id", "telethon_api_hash", "session", "token", "password"}
        cleaned: Dict[str, Any] = {}
        for k, v in (overrides or {}).items():
            if str(k).lower() in forbidden:
                continue
            cleaned[k] = v
        return cleaned

    def _is_non_terminal_or_resumable(self, st: JobState) -> bool:
        if st.status in ("queued", "running"):
            return True
        if st.status == "interrupted" and st.resumable:
            return True
        deliv = self._job_delivery.get(st.id) or {}
        if deliv.get("repairable"):
            return True
        return False

    def _load_history(self) -> None:
        if not self.history_path.is_file():
            return
        payload = None
        for candidate in (self.history_path, self.history_path.with_suffix(".json.bak")):
            if not candidate.is_file():
                continue
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8"))
                break
            except Exception:
                continue
        if payload is None:
            return

        raw_specs: Dict[str, Any] = {}
        raw_delivery: Dict[str, Any] = {}
        if isinstance(payload, dict) and isinstance(payload.get("jobs"), list):
            raw_jobs = payload["jobs"]
            raw_specs = payload.get("specs") if isinstance(payload.get("specs"), dict) else {}
            raw_delivery = payload.get("delivery") if isinstance(payload.get("delivery"), dict) else {}
        elif isinstance(payload, list):
            raw_jobs = payload
            for meta_cand in (self.meta_path, self.meta_path.with_suffix(".json.bak")):
                if not meta_cand.is_file():
                    continue
                try:
                    meta_obj = json.loads(meta_cand.read_text(encoding="utf-8"))
                    if isinstance(meta_obj, dict):
                        raw_specs = meta_obj.get("specs") if isinstance(meta_obj.get("specs"), dict) else {}
                        raw_delivery = meta_obj.get("delivery") if isinstance(meta_obj.get("delivery"), dict) else {}
                        break
                except Exception:
                    continue
        else:
            return

        migrated_interrupted = False
        # NEVER truncate active / queued / interrupted / repairable jobs on load (T01)!
        terminal_loaded = 0
        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            orig_status = str(item.get("status") or "")
            try:
                st = JobState.from_dict(item)
            except Exception:
                continue
            if st.id in self._jobs:
                continue
            if orig_status in ("queued", "running") and st.status == "interrupted":
                migrated_interrupted = True
            if isinstance(raw_delivery.get(st.id), dict):
                self._job_delivery[st.id] = dict(raw_delivery[st.id])
            is_keep = self._is_non_terminal_or_resumable(st)
            if not is_keep:
                if terminal_loaded >= MAX_HISTORY_JOBS:
                    continue
                terminal_loaded += 1
            self._jobs[st.id] = st
            self._job_order.append(st.id)
            if isinstance(raw_specs.get(st.id), dict):
                sp = raw_specs[st.id]
                parsed_ln = _parse_job_url(str(sp.get("url") or st.url))
                if parsed_ln is not None:
                    self._job_specs[st.id] = (parsed_ln, dict(sp.get("overrides") or {}))
        if migrated_interrupted:
            self._save_history()

    def list_interrupted_jobs(self) -> List[Dict[str, Any]]:
        """Return all resumable interrupted jobs from previous runs in their original order."""
        with self._lock:
            items: List[Tuple[int, JobState]] = []
            for idx, jid in enumerate(self._job_order):
                st = self._jobs.get(jid)
                if st and st.status == "interrupted" and st.resumable:
                    items.append((idx, st))
            items.sort(key=lambda pair: (pair[1].created_at, pair[0]))
            return [st.to_dict() for _, st in items]

    def resume_interrupted_jobs(self) -> List[Dict[str, Any]]:
        """Re-enqueue all resumable interrupted jobs IN-PLACE keeping their original job IDs & locked specs (T01)."""
        with self._lock:
            items: List[Tuple[int, JobState]] = []
            for idx, jid in enumerate(self._job_order):
                st = self._jobs.get(jid)
                if st and st.status == "interrupted" and st.resumable:
                    items.append((idx, st))
            items.sort(key=lambda pair: (pair[1].created_at, pair[0]))
            pending: List[Tuple[str, ParsedLink, Dict[str, Any]]] = []
            for _, st in items:
                spec = self._job_specs.get(st.id)
                if spec is not None:
                    link, overrides = spec[0], dict(spec[1])
                else:
                    link = _parse_job_url(st.url)
                    overrides = {}
                    if st.category:
                        overrides["category_override"] = st.category
                    if st.media_mode and st.media_mode in VALID_MEDIA_MODES:
                        overrides["media_mode"] = st.media_mode
                    if st.engine and st.engine in VALID_ENGINES:
                        overrides["engine"] = st.engine
                    if st.scope:
                        overrides["scope"] = st.scope
                    if st.manifest_hash:
                        overrides["manifest_hash"] = st.manifest_hash
                if link is None:
                    st.resumable = False
                    st.stage = "无法恢复（链接格式无效）"
                    if st.finished_at is None:
                        st.finished_at = time.time()
                    continue
                # Transition IN-PLACE keeping original st.id! If process exits again before completion,
                # status="queued" reloads cleanly back to status="interrupted" with the EXACT SAME ID.
                st.status = "queued"
                st.stage = "已恢复排队等待中"
                st.error = ""
                st.resumable = False
                st.finished_at = None
                self._cancel_events[st.id] = threading.Event()
                self._job_specs[st.id] = (link, dict(overrides))
                pending.append((st.id, link, overrides))

        if not pending:
            return []

        self._save_history(raise_on_error=True)

        resumed: List[Dict[str, Any]] = []
        for jid, link, overrides in pending:
            opts = self._build_download_options(overrides)
            self._queue.put((jid, link, opts))
            with self._lock:
                st = self._jobs.get(jid)
                if st is not None:
                    resumed.append(st.to_dict())
        return resumed

    def _save_history(self, *, raise_on_error: bool = False) -> None:
        # Serialize snapshot + replacement so an older writer cannot win a race.
        with self._history_lock:
            self._last_persist_exc = None
            self._write_history()
            if raise_on_error and self._last_persist_exc is not None:
                raise RuntimeError(self._last_persist_error) from self._last_persist_exc

    def _write_history(self) -> None:
        try:
            with self._lock:
                # Keep ALL active / queued / interrupted / repairable jobs without cap (T01);
                # only trim completed / cancelled / non-resumable history to MAX_HISTORY_JOBS.
                active_ids: List[str] = []
                terminal_ids: List[str] = []
                for jid in self._job_order:
                    st = self._jobs.get(jid)
                    if st is None:
                        continue
                    if self._is_non_terminal_or_resumable(st):
                        active_ids.append(jid)
                    else:
                        terminal_ids.append(jid)
                kept_ids = set(active_ids) | set(terminal_ids[:MAX_HISTORY_JOBS])
                ordered_kept = [jid for jid in self._job_order if jid in kept_ids and jid in self._jobs]

                jobs_list = [self._jobs[jid].to_dict() for jid in ordered_kept]
                specs_map: Dict[str, Any] = {}
                delivery_map: Dict[str, Any] = {}
                for jid in ordered_kept:
                    st = self._jobs[jid]
                    if (self._is_non_terminal_or_resumable(st) or jid in self._job_delivery) and jid in self._job_specs:
                        ln, ov = self._job_specs[jid]
                        specs_map[jid] = {
                            "url": _canonical_job_url(ln),
                            "overrides": self._sanitize_overrides_for_disk(ov),
                        }
                    if jid in self._job_delivery:
                        delivery_map[jid] = dict(self._job_delivery[jid])

            if self.history_path.is_file():
                try:
                    bak = self.history_path.with_suffix(".json.bak")
                    bak.write_bytes(self.history_path.read_bytes())
                except OSError:
                    pass
            # Keep `jobs_history.json` as a clean top-level JSON list (backward-compatible with legacy readers/tests),
            # while NEVER truncating active / queued / interrupted / repairable jobs!
            write_json_atomic(self.history_path, jobs_list)
            meta_payload = {
                "schema_version": 2,
                "saved_at": time.time(),
                "specs": specs_map,
                "delivery": delivery_map,
            }
            if self.meta_path.is_file():
                try:
                    self.meta_path.with_suffix(".json.bak").write_bytes(self.meta_path.read_bytes())
                except OSError:
                    pass
            write_json_atomic(self.meta_path, meta_payload)
            self._last_persist_error = ""
            self._last_persist_exc = None
        except Exception as exc:
            self._last_persist_error = f"任务队列持久化失败：{exc}"
            self._last_persist_exc = exc

    def active_source_keys(self) -> set:
        """Snapshot under the same lock used to register a batch."""
        with self._lock:
            return self._active_source_keys_unlocked()

    def _active_source_keys_unlocked(self) -> set:
        keys = set()
        for job in self._jobs.values():
            if job.status in ("queued", "running"):
                spec = self._job_specs.get(job.id)
                if spec is not None:
                    keys.add(spec[0].dedup_key)
                elif job.comment_id:
                    keys.add((job.chat.lower(), job.post_id, int(job.comment_id)))
                else:
                    parsed = _parse_job_url(job.url)
                    keys.add(parsed.dedup_key if parsed else (job.chat.lower(), job.post_id))
        return keys

    def check_duplicates(self, links: Sequence[ParsedLink]) -> List[Dict[str, Any]]:
        """Check which links already exist in the local library with files present on disk."""
        lib = self.get_library()
        matches: List[Dict[str, Any]] = []
        records = lib.find_sources([(ln.chat, ln.post_id) for ln in links])
        for ln in links:
            if ln.comment_id:
                rec = lib.has_downloaded_comment(ln.chat, ln.post_id, int(ln.comment_id))
            else:
                rec = records.get((ln.chat.lower(), ln.post_id))
            if rec and lib.available_source(rec):
                matches.append(
                    {
                        "url": _canonical_job_url(ln),
                        "chat": ln.chat,
                        "post_id": ln.post_id,
                        "comment_id": ln.comment_id,
                        "comic_id": rec.id,
                        "title": rec.title,
                        "category": rec.category,
                        "page_count": rec.page_count,
                        "cover_count": rec.cover_count,
                    }
                )
        return matches

    def _resolve_job_output_dir(self, cfg: Dict[str, Any], overrides: Optional[Dict[str, Any]]) -> Path:
        if overrides and overrides.get("output_dir"):
            return Path(str(overrides["output_dir"]))
        with self._lib_lock:
            if (
                self._library is not None
                and self._explicit_library_initial_cfg_dir is not None
                and _norm_path_key(cfg.get("output_dir")) == self._explicit_library_initial_cfg_dir
            ):
                return self._library.library_root
        return Path(str(cfg.get("output_dir") or _default_output_dir(self.project_root)))

    def _build_download_options(self, clean_overrides: Optional[Dict[str, Any]] = None) -> DownloadOptions:
        cfg = self.config_store.get()
        ov = dict(clean_overrides or {})
        cfg.update(ov)

        engine_val = str(cfg.get("engine") or "auto").strip().lower()
        if engine_val not in VALID_ENGINES:
            engine_val = "auto"

        cls_mode = str(cfg.get("classification_mode") or "smart").strip().lower()
        if cls_mode not in CLASSIFICATION_MODES:
            cls_mode = "smart"

        media_mode = str(cfg.get("media_mode") or "all").strip().lower()
        if media_mode not in VALID_MEDIA_MODES:
            media_mode = "all"

        quota_scope = str(cfg.get("quota_scope") or "session").strip().lower()
        if quota_scope not in VALID_QUOTA_SCOPES:
            quota_scope = "session"

        quota_action = str(cfg.get("quota_action") or "stop_all").strip().lower()
        if quota_action not in VALID_QUOTA_ACTIONS:
            quota_action = "stop_all"

        try:
            max_download_gb = max(0.0, float(cfg.get("max_download_gb") or 0.0))
        except (TypeError, ValueError):
            max_download_gb = 0.0

        try:
            max_download_files = max(0, int(float(cfg.get("max_download_files") or 0)))
        except (TypeError, ValueError):
            max_download_files = 0

        output_dir = self._resolve_job_output_dir(cfg, ov)

        return DownloadOptions(
            output_dir=output_dir,
            proxy=normalize_proxy_url(str(cfg.get("proxy") or "")),
            include_cover=bool(cfg.get("include_cover", True)),
            only_images_and_comics=bool(cfg.get("only_images_and_comics", True)),
            include_archives=bool(cfg.get("include_archives", True)),
            only_main_uploader=bool(cfg.get("only_main_uploader", False)),
            dedup_images=bool(cfg.get("dedup_images", True)),
            skip_downloaded=bool(cfg.get("skip_downloaded", True)),
            make_cbz=bool(cfg.get("make_cbz", True)),
            make_pdf=bool(cfg.get("make_pdf", False)),
            keep_folder=bool(cfg.get("keep_folder", True)),
            threads=max(1, min(16, int(cfg.get("threads", 1)))),
            limit=max(1, min(16, int(cfg.get("limit", 4)))),
            use_takeout=bool(cfg.get("use_takeout", False)),
            custom_title=str(cfg.get("custom_title") or "").strip(),
            engine=engine_val,
            telethon_api_id=str(cfg.get("telethon_api_id") or "").strip(),
            telethon_api_hash=str(cfg.get("telethon_api_hash") or "").strip(),
            classification_mode=cls_mode,
            category_override=str(cfg.get("category_override") or "").strip(),
            force_redownload=bool(cfg.get("force_redownload", False)),
            media_mode=media_mode,
            max_download_gb=max_download_gb,
            max_download_files=max_download_files,
            quota_scope=quota_scope,
            quota_action=quota_action,
            locked_manifest=cfg.get("locked_manifest") if isinstance(cfg.get("locked_manifest"), dict) else None,
            scope=str(cfg.get("scope") or "").strip(),
            manifest_hash=str(cfg.get("manifest_hash") or "").strip(),
            unknown_size_policy=(
                str(cfg.get("unknown_size_policy") or "cancellable_chunk").strip().lower()
                if str(cfg.get("unknown_size_policy") or "").strip().lower() in ("strict_block", "cancellable_chunk")
                else "cancellable_chunk"
            ),
        )

    def enqueue(self, link: ParsedLink, overrides: Optional[Dict[str, Any]] = None) -> JobState:
        return self.enqueue_many([link], overrides)[0]

    def enqueue_many(
        self, links: Sequence[ParsedLink], overrides: Optional[Dict[str, Any]] = None,
    ) -> List[JobState]:
        """Register a batch atomically with idempotency support and mandatory persistence before dispatch (T01, T05)."""
        if not links:
            return []
        clean_overrides: Dict[str, Any] = {}
        if overrides:
            clean_overrides = {k: v for k, v in overrides.items() if v is not None}

        skip_active = bool(clean_overrides.pop("skip_active", False))
        idem_key = str(clean_overrides.pop("idempotency_key", "") or "").strip()

        if idem_key:
            with self._lock:
                existing_ids = self._idempotency_map.get(idem_key)
                if existing_ids:
                    existing_jobs = [self._jobs[jid] for jid in existing_ids if jid in self._jobs]
                    if existing_jobs:
                        return existing_jobs

        opts = self._build_download_options(clean_overrides)

        pending = [(self._new_job_state(link, opts), link) for link in links]
        added_ids: List[str] = []
        with self._lock:
            if skip_active:
                busy = self._active_source_keys_unlocked()
                pending = [(state, link) for state, link in pending if link.dedup_key not in busy]
                if not pending:
                    return []
            for state, link in pending:
                self._jobs[state.id] = state
                self._job_specs[state.id] = (link, dict(clean_overrides))
                self._cancel_events[state.id] = threading.Event()
                added_ids.append(state.id)
            self._job_order[:0] = [state.id for state, _ in reversed(pending)]
            if idem_key:
                self._idempotency_map[idem_key] = list(added_ids)

        try:
            self._save_history(raise_on_error=True)
        except Exception:
            # Roll back in-memory queue registration so UI NEVER falsely claims enqueue succeeded!
            with self._lock:
                added_set = set(added_ids)
                for jid in added_ids:
                    self._jobs.pop(jid, None)
                    self._job_specs.pop(jid, None)
                    self._cancel_events.pop(jid, None)
                self._job_order = [jid for jid in self._job_order if jid not in added_set]
                if idem_key:
                    self._idempotency_map.pop(idem_key, None)
            raise

        for state, link in pending:
            self._queue.put((state.id, link, replace(opts)))
        return [state for state, _ in pending]

    def _reconcile_job_delivery_locked_or_disk(
        self,
        job_id: str,
        *,
        job: JobState,
        opts: Optional[DownloadOptions],
        result: Optional[DownloadResult] = None,
        prior_delivery: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Run real per-item verification & reconciliation (`reconcile_manifest_delivery`) on disk (T07 & T08)."""
        locked_manifest = (
            opts.locked_manifest
            if (opts is not None and isinstance(opts.locked_manifest, dict))
            else None
        )
        folder_p = Path(result.folder_path) if (result and result.folder_path) else (Path(job.folder_path) if job.folder_path else None)
        cbz_p = Path(result.cbz_path) if (result and result.cbz_path) else (Path(job.cbz_path) if job.cbz_path else None)
        pdf_p = Path(result.pdf_path) if (result and result.pdf_path) else (Path(job.pdf_path) if job.pdf_path else None)

        # Scope verification (State 1)
        scope_verified = bool(
            locked_manifest.get("scope_verified", True)
            if locked_manifest is not None
            else (result.scope_verified if result is not None else job.scope_verified)
        )
        comment_scan_status = str(
            (locked_manifest.get("comment_scan_status") if locked_manifest is not None else "")
            or (result.comment_scan_status if result is not None else "")
            or job.comment_scan_status
            or ("verified" if scope_verified else "unverified")
        )
        confirm_main_only = bool(locked_manifest.get("confirm_main_only", False)) if locked_manifest else False
        scan_diag = dict(
            (locked_manifest.get("scan_diagnostics") if locked_manifest else None)
            or (result.scan_diagnostics if result is not None else None)
            or job.scan_diagnostics
            or {}
        )
        if result is not None and result.incomplete_reason and "评论" in result.incomplete_reason and not confirm_main_only:
            scope_verified = False
            if comment_scan_status == "verified":
                comment_scan_status = "unverified"
        if job.is_private_discussion_error:
            scope_verified = False
            comment_scan_status = "inaccessible"

        scope_label = (
            "仅存主帖（已确认）"
            if confirm_main_only
            else ("范围已核实" if scope_verified else "评论区未核实")
        )
        scope_reason = (
            str(locked_manifest.get("unverified_headline") or "") if (locked_manifest and not scope_verified) else ""
        ) or str(scan_diag.get("reason_detail") or scan_diag.get("incomplete_reason") or job.error or "")

        # Per-item media verification (State 2)
        locked_items: List[Dict[str, Any]] = []
        if locked_manifest is not None and isinstance(locked_manifest.get("items"), list):
            plan = opts.delivery_items or locked_manifest.get("assembly_items") or locked_manifest["items"]
            locked_items = [dict(x) for x in plan if isinstance(x, dict)]
        elif prior_delivery and isinstance((prior_delivery.get("selected_files") or {}).get("items"), list):
            locked_items = [dict(x) for x in (prior_delivery["selected_files"]["items"] or []) if isinstance(x, dict)]

        has_item_records = len(locked_items) > 0
        reused_ids: List[str] = []
        verified_new_ids: List[str] = []
        corrupt_reasons: Dict[str, str] = {}
        item_records: List[Dict[str, Any]] = []
        extra_files_count = 0

        published = getattr(result.package, "image_members", {}) if result else {}
        prior_files = (prior_delivery or {}).get("selected_files") or {}
        mapped_images = bool(published or prior_files.get("mapped_images") or (
            result and opts and any((it.get("kind") or "image") == "image" for it in opts.delivery_items)
        ))
        additional_images = prior_files.get("additional_images", [])
        if result and ((locked_manifest or {}).get("selected_sequel_urls") or
                       any(it.get("kind") == "telegraph" for it in locked_items)):
            additional_images = getattr(result.package, "additional_images", [])
        prior_members = {r["item_id"]: r for r in prior_files.get("items", []) if r.get("sha256")}
        if has_item_records:
            prior_verified_map: Dict[str, Dict[str, Any]] = {}
            if prior_delivery:
                for prev_rec in (prior_delivery.get("selected_files") or {}).get("items") or []:
                    if isinstance(prev_rec, dict) and prev_rec.get("result") in ("verified", "reused"):
                        prior_verified_map[str(prev_rec.get("item_id") or "")] = prev_rec

            # Discover candidate landed files in folder_p (and media subdirs)
            disk_files: List[Path] = []
            if folder_p and folder_p.is_dir():
                for p in sorted(folder_p.rglob("*")):
                    if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".tmp") and p.name.lower() != "comicinfo.xml":
                        disk_files.append(p)
            disk_by_mid: Dict[int, List[Path]] = {}
            disk_by_name: Dict[str, Path] = {}
            for fp in disk_files:
                disk_by_name[fp.name.lower()] = fp
                m_mid = re.match(r"^(?:src\d+_)?(\d+)_", fp.name)
                if m_mid:
                    disk_by_mid.setdefault(int(m_mid.group(1)), []).append(fp)

            # Build map from downloaded_assets (by msg_id / media_key)
            landed_mids: Set[int] = set()
            landed_mkeys: Set[str] = set()
            if result is not None:
                for a in result.downloaded_assets or []:
                    if int(a.get("msg_id") or 0) > 0:
                        landed_mids.add(int(a["msg_id"]))
                    if a.get("media_key"):
                        landed_mkeys.add(str(a["media_key"]).lower())

            # Map Telegraph item_outcomes by item_id
            outcome_by_id: Dict[str, Dict[str, Any]] = {}
            if result is not None:
                for oc in result.item_outcomes or []:
                    if isinstance(oc, dict) and oc.get("item_id"):
                        outcome_by_id[str(oc["item_id"])] = oc

            # Track which disk files have already been claimed so multi-slot sharing one file is detected!
            claimed_files: Set[str] = set()
            ordered_disk_images = [
                p for p in disk_files
                if p.parent == folder_p
                and not p.name.lower().startswith("000_cover")
                and "_reused_slot" not in p.name.lower()
            ]
            ordered_disk_covers = [
                p for p in disk_files
                if p.parent == folder_p and p.name.lower().startswith("000_cover")
            ]
            disk_img_cursor = 0
            disk_cov_cursor = 0

            for pos, it in enumerate(locked_items, 1):
                iid = str(it.get("item_id") or f"slot:{pos}")
                slot_idx = int(it.get("slot_index") or it.get("logical_slot_index") or (0 if it.get("is_cover") else pos))
                kind = str(it.get("kind") or "image")
                mid = int(it.get("msg_id") or 0)
                exp_sz = int(it.get("size_bytes") or 0)
                sz_known = bool(it.get("size_known", False))
                exp_sha = str(it.get("expected_sha256") or "")
                fname = str(it.get("filename") or "")
                origin = str(it.get("origin") or "comment")
                is_cov = bool(it.get("is_cover", False))

                matched_path: Optional[Path] = None
                is_reused = False
                prev_retries = 0
                verify_basis = ""
                err_reason = ""

                # 1. Check already-verified local file from item's existing_local_path or prior job record
                prev_rec = prior_verified_map.get(iid)
                cand_existing = str(it.get("existing_local_path") or (prev_rec.get("target_abspath") if prev_rec else "") or "").strip()
                if not cand_existing and prev_rec and prev_rec.get("target_relpath") and folder_p:
                    cand_existing = str(folder_p / str(prev_rec["target_relpath"]))
                if prev_rec:
                    prev_retries = int(prev_rec.get("retries") or 0)
                member = {}
                archive_only = False
                mapped = kind == "image" and mapped_images
                if mapped:
                    # An absent slot must stay missing, even if a later page is readable.
                    cand_existing = ""
                    member = (published if result else prior_members).get(iid, {})
                    member_name = member.get("name") or member.get("target_relpath")
                    checksum = member.get("sha256")
                    if not member_name or not checksum:
                        err_reason = "锁定页位缺失或图片未通过校验"
                    elif exp_sha and exp_sha.lower() != checksum:
                        err_reason = "页位摘要与锁定清单不符"
                    else:
                        exp_sha = checksum
                        is_reused = (iid in opts.reuse_paths) if result and opts else member.get("result") == "reused"
                        if folder_p:
                            matched_path = folder_p / member_name
                        elif cbz_p or pdf_p:
                            archive_only = True
                            matched_path = Path(member_name)
                            verify_basis = "archive"
                        else:
                            err_reason = "原件和归档均不存在"
                if kind != "image" and result and opts and iid in opts.reuse_paths:
                    cand_existing = ""
                    is_reused = True
                if cand_existing:
                    ep = Path(cand_existing)
                    if ep.is_file():
                        ok_e, basis_e, err_e = verify_media_file_item(
                            ep, kind=kind, expected_size=exp_sz, size_known=sz_known, expected_sha256=exp_sha,
                        )
                        if ok_e:
                            matched_path = ep
                            is_reused = True
                            verify_basis = f"local_reuse:{basis_e}"
                        else:
                            err_reason = err_e

                # 2. Check explicit outcome from Telegraph/engine
                if not mapped and matched_path is None and iid in outcome_by_id:
                    oc = outcome_by_id[iid]
                    if oc.get("status") != "verified":
                        err_reason = str(oc.get("error") or "下载或校验失败")
                    elif folder_p and oc.get("filename"):
                        cand_p = disk_by_name.get(str(oc["filename"]).lower())
                        if cand_p and str(cand_p.resolve()) not in claimed_files:
                            matched_path = cand_p

                # 3. Match freshly landed file on disk (by msg_id, exact filename, or positional slot)
                if matched_path is None and not err_reason:
                    if mid > 0 and mid in disk_by_mid:
                        for cand_p in disk_by_mid[mid]:
                            if str(cand_p.resolve()) not in claimed_files:
                                matched_path = cand_p
                                break
                    if matched_path is None and fname and fname.lower() in disk_by_name:
                        cand_p = disk_by_name[fname.lower()]
                        if str(cand_p.resolve()) not in claimed_files:
                            matched_path = cand_p
                    if matched_path is None:
                        if is_cov:
                            while disk_cov_cursor < len(ordered_disk_covers):
                                cand_p = ordered_disk_covers[disk_cov_cursor]
                                disk_cov_cursor += 1
                                if str(cand_p.resolve()) not in claimed_files:
                                    matched_path = cand_p
                                    break
                        elif kind == "image" and (mid == 0 or mid in landed_mids or (not landed_mids and not prior_verified_map)):
                            while disk_img_cursor < len(ordered_disk_images):
                                cand_p = ordered_disk_images[disk_img_cursor]
                                disk_img_cursor += 1
                                if str(cand_p.resolve()) not in claimed_files:
                                    matched_path = cand_p
                                    break
                        elif kind in ("video", "novel", "archive"):
                            for cand_p in disk_files:
                                if str(cand_p.resolve()) in claimed_files:
                                    continue
                                if (kind == "video" and cand_p.suffix.lower() in (".mp4", ".mkv", ".mov", ".avi", ".webm")) or (
                                    kind == "novel" and cand_p.suffix.lower() in (".txt", ".epub", ".mobi", ".pdf", ".md")
                                ) or (kind == "archive" and cand_p.suffix.lower() in (".zip", ".cbz", ".rar", ".7z", ".pdf")):
                                    matched_path = cand_p
                                    break

                if matched_path is not None and not archive_only:
                    resolved_str = str(matched_path.resolve())
                    if resolved_str in claimed_files:
                        err_reason = "同一文件被多个页位重复引用（拒绝冒充多页完整）"
                        matched_path = None
                    else:
                        ok_v, basis_v, err_v = verify_media_file_item(
                            matched_path,
                            kind=kind,
                            expected_size=exp_sz,
                            size_known=sz_known,
                            expected_sha256=exp_sha,
                        )
                        if ok_v:
                            claimed_files.add(resolved_str)
                            verify_basis = basis_v
                        else:
                            err_reason = err_v
                            matched_path = None

                if matched_path is not None:
                    if kind != "image" and it.get("reuse_transfer_key"):
                        member["sha256"] = _sha256_file(matched_path)
                    if is_reused:
                        reused_ids.append(iid)
                        st_item = "reused"
                    else:
                        verified_new_ids.append(iid)
                        st_item = "verified"
                    try:
                        rel_p = str(matched_path.relative_to(folder_p)) if (folder_p and matched_path.is_relative_to(folder_p)) else matched_path.name
                    except Exception:
                        rel_p = matched_path.name
                    item_records.append(
                        {
                            "item_id": iid,
                            "slot_index": slot_idx,
                            "is_cover": is_cov,
                            "origin": origin,
                            "kind": kind,
                            "source_chat_id": int(it.get("source_chat_id") or 0),
                            "msg_id": mid,
                            "url": str(it.get("url") or ""),
                            "filename": fname or matched_path.name,
                            "target_relpath": rel_p,
                            "target_abspath": "" if archive_only else str(matched_path),
                            "sha256": member.get("sha256", ""),
                            "transfer_key": it.get("reuse_transfer_key", ""),
                            "expected_size": exp_sz,
                            "size_bytes": (member.get("size") or member.get("size_bytes")) if archive_only else matched_path.stat().st_size,
                            "size_known": sz_known,
                            "verify_basis": verify_basis,
                            "result": st_item,
                            "retries": prev_retries,
                            "error": "",
                        }
                    )
                else:
                    final_err = err_reason or "文件缺失或未通过解码/完整性校验"
                    corrupt_reasons[iid] = final_err
                    item_records.append(
                        {
                            "item_id": iid,
                            "slot_index": slot_idx,
                            "is_cover": is_cov,
                            "origin": origin,
                            "kind": kind,
                            "source_chat_id": int(it.get("source_chat_id") or 0),
                            "msg_id": mid,
                            "url": str(it.get("url") or ""),
                            "filename": fname,
                            "target_relpath": member.get("name") or member.get("target_relpath", ""),
                            "sha256": member.get("sha256", ""),
                            "target_abspath": "",
                            "expected_size": exp_sz,
                            "size_bytes": 0,
                            "size_known": sz_known,
                            "verify_basis": "failed",
                            "result": "missing",
                            "retries": prev_retries + (1 if result is not None else 0),
                            "error": final_err,
                        }
                    )

            extra_files_count = max(0, len(disk_files) - len(claimed_files))
            recon = reconcile_manifest_delivery(
                locked_items,
                verified_new_ids=verified_new_ids,
                verified_reused_ids=reused_ids,
                corrupt_reasons=corrupt_reasons,
                extra_files_count=extra_files_count,
            )
            media_verified = bool(recon["complete"])
            selected_files_block: Dict[str, Any] = {
                "status": "complete" if media_verified else "incomplete",
                "verified": recon["verified_total"],
                "expected": recon["expected_total"],
                "reused": recon["reused_count"],
                "saved": recon["verified_new_count"] + recon["reused_count"],
                "missing_count": recon["missing_count"],
                "missing_slots": recon["missing_slots"],
                "missing_items": recon["missing_items"],
                "body_total": recon["body_total"],
                "body_verified": recon["body_verified"],
                "cover_total": recon["cover_total"],
                "cover_verified": recon["cover_verified"],
                "extra_unmatched_count": recon["extra_unmatched_count"],
                "has_item_records": True,
                "needs_reconcile": False,
                "summary": recon["summary"],
                "items": item_records,
                "mapped_images": mapped_images,
                "additional_images": additional_images,
            }
            if not media_verified and len(recon["missing_slots"]) == 1:
                selected_files_block["short_summary"] = f"已核验 {recon['verified_total']}/{recon['expected_total']}，缺第 {recon['missing_slots'][0]} 页"
            elif not media_verified:
                selected_files_block["short_summary"] = recon["summary"]
            else:
                selected_files_block["short_summary"] = recon["summary"]
        else:
            # Legacy job without per-item locked manifest records: NEVER fabricate missing_items or auto-fallback to full redownload!
            expected_n = max(int(job.expected_pages or 0), int(result.expected_pages if result else 0))
            verified_n = int(result.downloaded_pages if result else job.downloaded_pages)
            is_completed_run = (result is not None and not result.incomplete_reason and not result.quota_stopped) or job.status == "done"
            files_ok = is_completed_run and (expected_n <= 0 or verified_n >= expected_n)
            media_verified = bool(files_ok and not (result and (result.incomplete_reason or result.quota_stopped)))
            needs_rec = bool(expected_n > 0 and verified_n < expected_n)
            selected_files_block = {
                "status": "complete" if media_verified else "incomplete",
                "verified": verified_n,
                "expected": expected_n,
                "reused": 0,
                "saved": verified_n,
                "missing_count": max(0, expected_n - verified_n),
                "missing_slots": [],
                "missing_items": [],
                "has_item_records": False,
                "needs_reconcile": needs_rec,
                "summary": (
                    "旧任务缺少逐页记录，先重新核对"
                    if needs_rec
                    else (f"已核验 {verified_n}/{expected_n or verified_n} 项" if media_verified else "媒体尚未核验完成")
                ),
                "items": [],
            }

        # Packaging verification (State 3)
        want_cbz = bool(opts.make_cbz) if opts is not None else bool(cbz_p)
        want_pdf = bool(opts.make_pdf) if opts is not None else bool(pdf_p)
        # Only expect CBZ/PDF if images exist (e.g., video/novel/archive-only jobs produce no CBZ/PDF!)
        has_images = (result.image_count > 0 or result.cover_count > 0) if result is not None else (job.image_count > 0 or job.cover_count > 0)
        if not has_images:
            want_cbz = False
            want_pdf = False
        image_records = sorted((r for r in item_records if r["kind"] == "image"),
                               key=lambda r: (not r["is_cover"], 0 if r["is_cover"] else r["slot_index"]))
        expected_members = [(r["target_relpath"], r["sha256"]) for r in image_records] if mapped_images else None
        if expected_members is not None:
            expected_members.extend(additional_images)
        cbz_chk = verify_cbz_archive(
            cbz_p, require_comicinfo=mapped_images, expected_pages=len(image_records) or None,
            expected_members=expected_members,
        ) if (cbz_p and cbz_p.is_file()) else None
        pdf_chk = verify_pdf_file(pdf_p) if (pdf_p and pdf_p.is_file()) else None
        # PDF compression changes the image bytes. Bind future checks to the delivered file instead.
        pdf_digest = ((prior_delivery or {}).get("packaging") or {}).get("pdf_sha256", "")
        if pdf_chk and pdf_chk["ok"] and mapped_images:
            actual_pdf = _sha256_file(pdf_p)
            if pdf_digest and actual_pdf != pdf_digest:
                pdf_chk = {"ok": False, "error": "PDF 与已核验的归档不一致"}
            else:
                pdf_digest = actual_pdf
        cbz_status = ("ok" if (cbz_chk and cbz_chk["ok"]) else ("failed" if want_cbz else "skipped"))
        pdf_status = ("ok" if (pdf_chk and pdf_chk["ok"]) else ("failed" if want_pdf else "skipped"))
        archive_err = ""
        if cbz_status == "failed":
            archive_err = (cbz_chk["error"] if cbz_chk else "CBZ 未生成或已损坏")
        if pdf_status == "failed":
            pdf_err = (pdf_chk["error"] if pdf_chk else "PDF 未生成或已损坏")
            archive_err = f"{archive_err}；{pdf_err}" if archive_err else pdf_err
        archive_built = bool((not want_cbz or cbz_status == "ok") and (not want_pdf or pdf_status == "ok"))

        # Full book complete ONLY when ALL 3 states pass AND not main-only override on unverified comments!
        full_book_complete = bool(
            scope_verified
            and not confirm_main_only
            and media_verified
            and archive_built
            and not (result and (result.quota_stopped or result.incomplete_reason))
        )
        if full_book_complete:
            delivery_badge = "正文核验通过 · 打开阅读"
        elif confirm_main_only and media_verified:
            delivery_badge = "仅存主帖已核验（评论区未核实）"
        elif not scope_verified:
            delivery_badge = str(scope_reason or "评论区未核实")
        elif not media_verified:
            delivery_badge = str(selected_files_block.get("short_summary") or selected_files_block.get("summary") or "媒体核验未通过")
        elif not archive_built:
            delivery_badge = f"原件已核验，归档失败（可本地重打包）：{archive_err}"
        else:
            delivery_badge = "未完成"

        scope_check_obj = {
            "status": "ok" if scope_verified else ("main_only" if confirm_main_only else "unverified"),
            "verified": scope_verified,
            "comment_scan_status": comment_scan_status,
            "label": scope_label,
            "scope": str((locked_manifest.get("scope") if locked_manifest else "") or job.scope or ""),
            "reason": scope_reason,
            "note": scope_reason or scope_label,
            "scan_diagnostics": scan_diag,
        }
        return {
            "job_id": job_id,
            "scope_verified": scope_verified,
            "media_verified": media_verified,
            "archive_built": archive_built,
            "full_book_complete": full_book_complete,
            "delivery_badge": delivery_badge,
            "scope_check": scope_check_obj,
            "source_check": scope_check_obj,
            "selected_files": selected_files_block,
            "packaging": {
                "cbz_status": cbz_status,
                "pdf_status": pdf_status,
                "pdf_sha256": pdf_digest,
                "cbz_path": str(cbz_p) if cbz_p else None,
                "pdf_path": str(pdf_p) if pdf_p else None,
                "archive_verified": archive_built,
                "old_archive_preserved": bool(cbz_p and cbz_p.is_file() and (cbz_chk and cbz_chk["ok"])),
                "error": archive_err,
            },
            "repairable": bool(not media_verified or not archive_built or job.status in ("error", "stopped_quota", "interrupted")),
            "reconciled_at": time.time(),
        }

    def get_job_delivery(self, job_id: str) -> Optional[Dict[str, Any]]:
        """Return 3-part completion breakdown (scope_check, selected_files, packaging) & repairable items."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            deliv = dict(self._job_delivery.get(job_id) or {})
            spec = self._job_specs.get(job_id)
        if not deliv:
            opts = self._build_download_options(spec[1]) if spec else None
            deliv = self._reconcile_job_delivery_locked_or_disk(job_id, job=job, opts=opts)
        return deliv

    def reconcile_job_delivery(self, job_id: str) -> Dict[str, Any]:
        """Explicitly run on-disk reconciliation for any job (including legacy jobs lacking per-item records, T07)."""
        with self._lock:
            job = self._jobs.get(job_id)
            spec = self._job_specs.get(job_id)
            prior = dict(self._job_delivery.get(job_id) or {}) or None
        if job is None:
            return {"ok": False, "error": "未找到对应任务"}
        opts = self._build_download_options(spec[1]) if spec else None
        deliv = self._reconcile_job_delivery_locked_or_disk(job_id, job=job, opts=opts, prior_delivery=prior)
        with self._lock:
            self._job_delivery[job_id] = deliv
            job.scope_verified = bool(deliv["scope_verified"])
            job.media_verified = bool(deliv["media_verified"])
            job.archive_built = bool(deliv["archive_built"])
            job.full_book_complete = bool(deliv["full_book_complete"])
            job.delivery_badge = str(deliv["delivery_badge"])
        self._save_history()
        return {"ok": True, "delivery": deliv, "job": job.to_dict()}

    def record_job_delivery(self, job_id: str, delivery: Dict[str, Any]) -> None:
        with self._lock:
            self._job_delivery[job_id] = dict(delivery)
        self._save_history()

    def retry_missing_items(
        self,
        job_id: str,
        *,
        reconcile_only: bool = False,
    ) -> Dict[str, Any]:
        """Enqueue a surgical repair job containing ONLY the missing/corrupt locked items (e.g., ONLY Page 73, T07).

        CRITICAL (T07): If per-item records are missing on an old job (e.g., 119/120 with no item records),
        NEVER auto-fallback to full redownload! Run reconciliation first and return explicit
        `needs_reconcile=True` with `"旧任务缺少逐页记录，先重新核对"`.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            spec = self._job_specs.get(job_id)
            deliv = dict(self._job_delivery.get(job_id) or {})
        if job is None:
            return {"ok": False, "status": 404, "error": "未找到可补取的任务"}

        if not deliv or reconcile_only:
            rec_res = self.reconcile_job_delivery(job_id)
            if not rec_res.get("ok"):
                return {"ok": False, "status": 404, "error": rec_res.get("error") or "核对失败"}
            deliv = rec_res["delivery"]
            if reconcile_only:
                return {"ok": True, "reconciled": True, "delivery": deliv}

        sel_block = deliv.get("selected_files") or {}
        has_records = bool(sel_block.get("has_item_records")) or bool(sel_block.get("items"))
        missing_items = list(sel_block.get("missing_items") or [])

        if not missing_items:
            if not has_records or sel_block.get("needs_reconcile"):
                return {
                    "ok": False,
                    "status": 400,
                    "needs_reconcile": True,
                    "has_item_records": False,
                    "requires_explicit_full_redownload": True,
                    "expected_pages": int(sel_block.get("expected") or job.expected_pages or 0),
                    "verified_pages": int(sel_block.get("verified") or job.downloaded_pages or 0),
                    "delivery": deliv,
                    "error": "旧任务缺少逐页记录，先重新核对（未自动全量重下；如确需全量重下请点击单独的「确认全量重下」）。",
                }
            return {
                "ok": False,
                "status": 400,
                "already_complete": True,
                "delivery": deliv,
                "error": "所有锁定页位均已核验通过，无需补取缺页。",
            }

        link = spec[0] if spec else _parse_job_url(job.url)
        if link is None:
            return {"ok": False, "status": 400, "error": "任务链接格式无效，无法创建补取任务。"}

        orig_ov = dict(spec[1]) if spec else {}
        orig_manifest = orig_ov.get("locked_manifest") if isinstance(orig_ov.get("locked_manifest"), dict) else {}
        narrow_manifest = dict(orig_manifest)
        narrow_manifest["items"] = missing_items
        narrow_manifest["total_items"] = len(missing_items)
        narrow_manifest["scope"] = "custom_files"
        narrow_manifest["repair_of_job_id"] = job_id
        narrow_manifest["assembly_items"] = (orig_manifest.get("assembly_items") or orig_manifest.get("items")
                                                or sel_block.get("items") or missing_items)
        orig_ov["locked_manifest"] = narrow_manifest
        orig_ov["scope"] = "custom_files"
        orig_ov["force_redownload"] = True
        new_job = self.enqueue(link, overrides=orig_ov)
        return {"ok": True, "job": new_job.to_dict(), "repair_count": len(missing_items), "missing_slots": sel_block.get("missing_slots") or []}

    def repackage_job_artifact(self, job_id: str, *, target: str = "pdf") -> Dict[str, Any]:
        """Rebuild ONLY CBZ or PDF without re-downloading originals, preserving existing valid packages (T09)."""
        tgt = str(target or "pdf").strip().lower()
        if tgt not in ("pdf", "cbz"):
            return {"ok": False, "error": f"不支持的打包格式：{target}"}
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return {"ok": False, "error": "未找到对应任务"}
        lib = self.get_library()
        rec = lib.get_comic(job.comic_id) if job.comic_id else None
        folder_p = Path(job.folder_path) if job.folder_path else (Path(rec.folder_path) if (rec and rec.folder_path) else None)
        cbz_p = Path(job.cbz_path) if job.cbz_path else (Path(rec.cbz_path) if (rec and rec.cbz_path) else None)
        meta = ComicMetadata(
            title=job.title or (rec.title if rec else "comic"),
            series=job.series_name or (rec.series_name if rec else "") or "",
            writer=job.author or (rec.author if rec else "") or "",
            genre=job.category or (rec.category if rec else "") or "",
            tags=job.tags or (rec.tags if rec else []),
        )

        def remember_pdf(path: Path) -> None:
            digest = _sha256_file(Path(path))
            with self._lock:
                job.pdf_path = str(path)
                for entry in self._job_delivery.values():
                    packaging = entry.get("packaging") or {}
                    if entry.get("job_id") == job_id or packaging.get("pdf_path") == str(path):
                        packaging.update(pdf_path=str(path), pdf_sha256=digest)

        if tgt == "pdf":
            if folder_p and folder_p.is_dir():
                pdf_dest = folder_p.parent / f"{folder_p.name}.pdf"
                try:
                    pkg = repackage_folder(
                        folder_p,
                        make_cbz=False,
                        make_pdf=True,
                        metadata=meta,
                        output_dir=folder_p.parent,
                        output_name=folder_p.name,
                    )
                    if pkg.pdf_path and verify_pdf_file(pkg.pdf_path)["ok"]:
                        remember_pdf(pkg.pdf_path)
                        if rec:
                            lib.update_comic(rec.id, pdf_path=str(pkg.pdf_path))
                        self._save_history()
                        return {"ok": True, "target": "pdf", "pdf_path": str(pkg.pdf_path), "source": "folder"}
                    return {"ok": False, "error": "PDF 校验未通过（原件与 CBZ 完好）"}
                except Exception as exc:
                    return {"ok": False, "error": f"PDF 重新生成失败（原件与 CBZ 完好）：{exc}"}
            if cbz_p and cbz_p.is_file():
                pdf_dest = cbz_p.with_suffix(".pdf")
                res = rebuild_pdf_from_verified_cbz(cbz_p, pdf_dest, metadata=meta)
                if res["ok"]:
                    remember_pdf(Path(res["pdf_path"]))
                    if rec:
                        lib.update_comic(rec.id, pdf_path=str(res["pdf_path"]))
                    self._save_history()
                return {**res, "target": "pdf", "source": "verified_cbz"}
            return {"ok": False, "error": "原图目录和 CBZ 均不可用，无法重做 PDF（请重新补取缺失项）"}

        # tgt == "cbz"
        if not (folder_p and folder_p.is_dir()):
            return {"ok": False, "error": "原图目录不存在，无法重建 CBZ"}
        try:
            pkg = repackage_folder(
                folder_p,
                make_cbz=True,
                make_pdf=False,
                metadata=meta,
                output_dir=folder_p.parent,
                output_name=folder_p.name,
            )
            if pkg.cbz_path:
                chk = verify_cbz_archive(pkg.cbz_path, require_comicinfo=True)
                if chk["ok"]:
                    with self._lock:
                        job.cbz_path = str(pkg.cbz_path)
                    if rec:
                        lib.update_comic(rec.id, cbz_path=str(pkg.cbz_path))
                    self._save_history()
                    return {"ok": True, "target": "cbz", "cbz_path": str(pkg.cbz_path), "page_count": chk["page_count"]}
                return {"ok": False, "error": f"CBZ 校验失败：{chk['error']}"}
            return {"ok": False, "error": "未能生成 CBZ 文件"}
        except Exception as exc:
            return {"ok": False, "error": f"CBZ 重建失败：{exc}"}

    @staticmethod
    def _new_job_state(link: ParsedLink, opts: DownloadOptions) -> JobState:
        job_id = uuid.uuid4().hex[:10]
        is_saved = _is_saved_direct_link(link)
        initial_source_kind = "telegraph" if link.is_telegraph else ("saved_messages" if is_saved else "telegram")
        default_title = (
            link.telegraph_path
            if link.is_telegraph
            else (f"收藏夹 #{link.post_id}" if is_saved else f"{link.chat} #{link.post_id}")
        )
        locked_manifest = opts.locked_manifest if isinstance(opts.locked_manifest, dict) else None
        locked_cnt = len(locked_manifest.get("items") or []) if locked_manifest else 0
        m_hash = opts.manifest_hash or (str(locked_manifest.get("manifest_hash") or "") if locked_manifest else "")
        eff_scope = opts.scope or (str(locked_manifest.get("scope") or "") if locked_manifest else ("single_comment" if link.comment_id else ""))
        return JobState(
            id=job_id,
            url=_canonical_job_url(link),
            chat=link.chat,
            post_id=link.post_id,
            engine="telegraph" if link.is_telegraph else opts.engine,
            title=opts.custom_title or default_title,
            category=opts.category_override or "",
            source_kind=initial_source_kind,
            media_mode=opts.media_mode,
            comment_id=int(link.comment_id) if link.comment_id else None,
            scope=eff_scope,
            manifest_hash=m_hash,
            locked_item_count=locked_cnt,
        )

    def retry_job(
        self,
        job_id: str,
        *,
        force_redownload: bool = True,
        engine_override: Optional[str] = None,
    ) -> Optional[JobState]:
        """Retry an existing job (including persisted failed/cancelled/interrupted jobs) with optional engine override."""
        with self._lock:
            old_job = self._jobs.get(job_id)
            spec = self._job_specs.get(job_id)
            if old_job is None and spec is None:
                return None

        if spec is not None:
            link, orig_overrides = spec[0], dict(spec[1])
        else:
            assert old_job is not None
            parsed = _parse_job_url(old_job.url)
            if parsed is None:
                return None
            link = parsed
            orig_overrides = {}
            if old_job.category:
                orig_overrides["category_override"] = old_job.category
            if old_job.media_mode and old_job.media_mode in VALID_MEDIA_MODES:
                orig_overrides["media_mode"] = old_job.media_mode

        orig_overrides["force_redownload"] = bool(force_redownload)
        if engine_override:
            eng = str(engine_override).strip().lower()
            if eng in VALID_ENGINES:
                orig_overrides["engine"] = eng

        new_job = self.enqueue(link, overrides=orig_overrides)
        cleared_interrupted = False
        with self._lock:
            prev = self._jobs.get(job_id)
            if prev and prev.status == "interrupted" and prev.resumable:
                prev.resumable = False
                prev.stage = f"已恢复至新任务 #{new_job.id}"
                if prev.finished_at is None:
                    prev.finished_at = time.time()
                cleared_interrupted = True
        if cleared_interrupted:
            self._save_history()
        return new_job

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.to_dict() if job else None

    def list_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [self._jobs[jid].to_dict() for jid in self._job_order if jid in self._jobs]

    def cancel_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            ev = self._cancel_events.get(job_id)
            if not job:
                return False
            if job.status in ("done", "stopped_quota", "error", "cancelled"):
                return False
            if job.status == "interrupted":
                job.status = "cancelled"
                job.stage = "已取消"
                job.resumable = False
                job.speed_bps = 0.0
                job.eta_seconds = None
                job.finished_at = time.time()
            else:
                if not ev:
                    return False
                ev.set()
                if job.status == "queued":
                    job.status = "cancelled"
                    job.stage = "已取消"
                    job.speed_bps = 0.0
                    job.eta_seconds = None
                    job.resumable = False
                    job.finished_at = time.time()
                else:
                    job.stage = "正在取消..."
        self._save_history()
        return True

    def clear_finished(self) -> int:
        with self._lock:
            keep: List[str] = []
            removed = 0
            for jid in self._job_order:
                st = self._jobs.get(jid)
                if st and (st.status in ("queued", "running") or (st.status == "interrupted" and st.resumable)):
                    keep.append(jid)
                else:
                    self._jobs.pop(jid, None)
                    self._job_specs.pop(jid, None)
                    self._cancel_events.pop(jid, None)
                    removed += 1
            self._job_order = keep
        self._save_history()
        return removed

    def wait_idle(self) -> None:
        """Block until all currently queued jobs finish processing."""
        self._queue.join()

    def _append_log(self, job_id: str, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job.logs.append(f"[{ts}] {msg}")
                if len(job.logs) > 400:
                    job.logs = job.logs[-300:]

    def _set_progress(self, job_id: str, stage: str, percent: int) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job.stage = stage
                job.percent = max(0, min(100, int(percent)))

    def _set_page_progress(self, job_id: str, done: int, expected: int) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job.downloaded_pages = max(0, int(done))
                job.expected_pages = max(0, int(expected))

    def _set_speed(
        self,
        job_id: str,
        speed_bps: float,
        eta_seconds: Optional[int],
        total_bytes: int,
    ) -> None:
        spd = max(0.0, float(speed_bps or 0.0))
        eta = max(0, int(eta_seconds)) if eta_seconds is not None and eta_seconds >= 0 else None
        tb = max(0, int(total_bytes or 0))
        with self._lock:
            job = self._jobs.get(job_id)
            if job and job.status == "running":
                job.speed_bps = spd
                job.eta_seconds = eta
                if tb > job.downloaded_bytes:
                    job.downloaded_bytes = tb
                if tb > self._active_job_bytes:
                    self._active_job_bytes = tb

    @staticmethod
    def _call_engine_fn(
        fn: Callable[..., DownloadResult],
        *,
        project_root: Path,
        link: ParsedLink,
        opts: DownloadOptions,
        log: Callable[[str], None],
        on_progress: Callable[[str, int], None],
        on_page_progress: Optional[Callable[[int, int], None]],
        cancel_event: threading.Event,
        on_quota_tick: Optional[Callable[[int, int], Optional[str]]],
        quota_guard: Optional[QuotaGuard],
        on_speed_tick: Optional[Callable[[float, Optional[int], int], None]] = None,
    ) -> DownloadResult:
        kwargs: Dict[str, Any] = {
            "project_root": project_root,
            "link": link,
            "opts": opts,
            "log": log,
            "on_progress": on_progress,
            "on_page_progress": on_page_progress,
            "cancel_event": cancel_event,
        }
        try:
            target_fn: Any = fn
            se = getattr(fn, "side_effect", None)
            if callable(se):
                target_fn = se
            params = inspect.signature(target_fn).parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if accepts_var_kw or "on_quota_tick" in params:
                kwargs["on_quota_tick"] = on_quota_tick
            if accepts_var_kw or "quota_guard" in params:
                kwargs["quota_guard"] = quota_guard
            if accepts_var_kw or "on_speed_tick" in params:
                kwargs["on_speed_tick"] = on_speed_tick
        except (TypeError, ValueError):
            pass
        return fn(**kwargs)

    @staticmethod
    def _read_shared_image(rec: Dict[str, Any], root: Path, temps: ExitStack) -> Optional[Path]:
        """Recover a shared page when the first job retained only a CBZ."""
        archive = Path(rec["cbz_path"]).resolve()
        name = rec["target_relpath"]
        if not archive.is_relative_to(root) or not archive.is_file() or Path(name).name != name:
            return None
        try:
            with zipfile.ZipFile(archive) as z:
                member = z.getinfo(name)
                if member.file_size != rec["size_bytes"]:
                    return None
                directory = temps.enter_context(tempfile.TemporaryDirectory(dir=root))
                candidate = Path(directory) / ("shared" + Path(name).suffix)
                with z.open(member) as stream, candidate.open("xb") as out:
                    shutil.copyfileobj(stream, out)
                return candidate
        except (OSError, KeyError, RuntimeError, zipfile.BadZipFile):
            return None

    def _prepare_delivery(self, opts: DownloadOptions, temps: ExitStack) -> DownloadOptions:
        """Separate immutable book membership from this attempt's network requests."""
        manifest = opts.locked_manifest or {}
        plan = list(manifest.get("assembly_items") or manifest.get("items") or [])
        if not plan:
            return opts
        parent = manifest.get("repair_of_job_id")
        batch = manifest.get("transfer_batch_id")
        shared = {}
        with self._lock:
            previous = (self._job_delivery.get(parent, {}).get("selected_files") or {}).get("items", [])
            if batch and any(it.get("shared_transfer") for it in plan):
                for jid, (_, overrides) in self._job_specs.items():
                    if (overrides.get("locked_manifest") or {}).get("transfer_batch_id") != batch:
                        continue
                    delivery = self._job_delivery.get(jid, {})
                    archive = (delivery.get("packaging") or {}).get("cbz_path")
                    for rec in (delivery.get("selected_files") or {}).get("items", []):
                        if rec.get("transfer_key") and rec.get("sha256") and rec.get("result") in ("verified", "reused"):
                            shared[rec["transfer_key"]] = {**rec, "cbz_path": archive}

        prior = {it["item_id"]: it for it in previous if it.get("result") in ("verified", "reused")}
        requested = {it.get("item_id") for it in manifest.get("items") or []}
        root = Path(opts.output_dir).resolve()
        fetch, reuse = [], {}
        for pos, it in enumerate(plan, 1):
            iid = str(it.get("item_id") or f"slot:{pos}")
            must_reuse = bool(parent and iid not in requested)
            rec = prior.get(iid) if must_reuse else None
            if not parent and it.get("shared_transfer"):
                rec = shared.get(it.get("reuse_transfer_key"))
            local = rec.get("target_abspath") if rec else None
            if not local and rec and rec.get("cbz_path"):
                local = self._read_shared_image(rec, root, temps)
            if not parent and not local and it.get("already_downloaded"):
                local = it.get("existing_local_path")
            if local:
                candidate = Path(local).resolve()
                if candidate.is_relative_to(root) and candidate.is_file():
                    valid, _, _ = verify_media_file_item(
                        candidate, kind=str(it.get("kind") or "image"),
                        expected_size=int(it.get("size_bytes") or 0), size_known=bool(it.get("size_known")),
                        expected_sha256=str(it.get("expected_sha256") or (rec or {}).get("sha256") or ""),
                    )
                    if valid:
                        reuse[iid] = candidate
                        continue
            if must_reuse:
                raise ValueError("已核验原件发生变化，请重新核对缺页后补取")
            fetch.append(it)
        return replace(opts, delivery_items=plan, reuse_paths=reuse,
                       locked_manifest={**manifest, "items": fetch, "total_items": len(fetch)})

    def _run_download(
        self,
        job_id: str,
        link: ParsedLink,
        opts: DownloadOptions,
        log_fn,
        prog_fn,
        page_prog_fn,
        cancel_ev: threading.Event,
        on_quota_tick: Optional[Callable[[int, int], Optional[str]]] = None,
        quota_guard: Optional[QuotaGuard] = None,
        on_speed_tick: Optional[Callable[[float, Optional[int], int], None]] = None,
    ) -> DownloadResult:
        if link.is_telegraph:
            return self._call_engine_fn(
                download_comic_from_telegraph,
                project_root=self.project_root,
                link=link,
                opts=opts,
                log=log_fn,
                on_progress=prog_fn,
                on_page_progress=page_prog_fn,
                cancel_event=cancel_ev,
                on_quota_tick=on_quota_tick,
                quota_guard=quota_guard,
                on_speed_tick=on_speed_tick,
            )

        if opts.engine == "telethon":
            return self._call_engine_fn(
                download_comic_with_telethon,
                project_root=self.project_root,
                link=link,
                opts=opts,
                log=log_fn,
                on_progress=prog_fn,
                on_page_progress=page_prog_fn,
                cancel_event=cancel_ev,
                on_quota_tick=on_quota_tick,
                quota_guard=quota_guard,
                on_speed_tick=on_speed_tick,
            )

        if opts.engine == "tdl":
            return self._call_engine_fn(
                download_comic_with_tdl,
                project_root=self.project_root,
                link=link,
                opts=opts,
                log=log_fn,
                on_progress=prog_fn,
                on_page_progress=page_prog_fn,
                cancel_event=cancel_ev,
                on_quota_tick=on_quota_tick,
                quota_guard=quota_guard,
                on_speed_tick=on_speed_tick,
            )

        # engine == "auto": run tdl first, seamlessly fall back to Telethon on NotLoggedInError/PrivateDiscussionError if configured
        try:
            return self._call_engine_fn(
                download_comic_with_tdl,
                project_root=self.project_root,
                link=link,
                opts=opts,
                log=log_fn,
                on_progress=prog_fn,
                on_page_progress=page_prog_fn,
                cancel_event=cancel_ev,
                on_quota_tick=on_quota_tick,
                quota_guard=quota_guard,
                on_speed_tick=on_speed_tick,
            )
        except (NotLoggedInError, PrivateDiscussionError) as exc:
            can_fallback = bool(
                opts.telethon_api_id
                and opts.telethon_api_hash
                and has_telethon_session(self.project_root)
            )
            if not can_fallback:
                raise
            cause = "tdl 未登录" if isinstance(exc, NotLoggedInError) else "未加入的私密讨论组"
            log_fn(f"检测到{cause}，已自动切换 Telethon 评论直连模式继续下载...")
            with self._lock:
                job = self._jobs.get(job_id)
                if job:
                    job.engine = "telethon"
                    job.stage = "自动切换 Telethon 直连模式..."
                    job.percent = 15
                    job.speed_bps = 0.0
                    job.eta_seconds = None
            return self._call_engine_fn(
                download_comic_with_telethon,
                project_root=self.project_root,
                link=link,
                opts=opts,
                log=log_fn,
                on_progress=prog_fn,
                on_page_progress=page_prog_fn,
                cancel_event=cancel_ev,
                on_quota_tick=on_quota_tick,
                quota_guard=quota_guard,
                on_speed_tick=on_speed_tick,
            )

    def _worker_loop(self) -> None:
        while True:
            job_id, link, opts = self._queue.get()
            did_real_download = False
            try:
                pre_quota_reason: Optional[str] = None
                with self._lock:
                    job = self._jobs.get(job_id)
                    cancel_ev = self._cancel_events.get(job_id)
                    if not job or not cancel_ev or cancel_ev.is_set() or job.status == "cancelled":
                        continue

                    if opts.quota_scope == "session" and (opts.max_download_gb > 0 or opts.max_download_files > 0):
                        probe_guard = QuotaGuard.from_options(
                            opts,
                            base_bytes=self._session_bytes,
                            base_files=self._session_files,
                        )
                        pre_quota_reason = probe_guard.check_totals(self._session_bytes, self._session_files)
                        if pre_quota_reason:
                            self._quota_triggered = True
                            self._quota_reason = pre_quota_reason
                            job.status = "cancelled"
                            job.stage = "因达到下载上限自动停止"
                            job.quota_stopped = True
                            job.quota_reason = pre_quota_reason
                            job.speed_bps = 0.0
                            job.eta_seconds = None
                            job.resumable = False
                            job.finished_at = time.time()
                            ts = time.strftime("%H:%M:%S")
                            job.logs.append(f"[{ts}] 因达到下载上限自动停止：{pre_quota_reason}")
                    if not pre_quota_reason:
                        job.status = "running"
                        job.stage = "准备开始..."
                        job.percent = 5
                        job.speed_bps = 0.0
                        job.eta_seconds = None
                        job.resumable = False
                        self._active_job_bytes = 0
                        self._active_job_files = 0
                        base_bytes = self._session_bytes if opts.quota_scope == "session" else 0
                        base_files = self._session_files if opts.quota_scope == "session" else 0

                if pre_quota_reason:
                    self._cancel_queued_jobs_for_quota(pre_quota_reason)
                    self._save_history()
                    continue

                self._save_history()

                def log_fn(text: str) -> None:
                    self._append_log(job_id, text)

                def prog_fn(stage: str, pct: int) -> None:
                    self._set_progress(job_id, stage, pct)

                def page_prog_fn(done: int, expected: int) -> None:
                    self._set_page_progress(job_id, done, expected)

                def speed_tick_fn(speed_bps: float, eta_seconds: Optional[int], total_bytes: int) -> None:
                    self._set_speed(job_id, speed_bps, eta_seconds, total_bytes)

                tgph_fallback_tracker = SpeedEtaTracker() if link.is_telegraph else None

                def on_live_quota_update(cur_bytes: int, cur_files: int) -> None:
                    expected_items: Optional[int] = None
                    with self._lock:
                        self._active_job_bytes = max(0, int(cur_bytes))
                        self._active_job_files = max(0, int(cur_files))
                        cur_job = self._jobs.get(job_id)
                        if cur_job:
                            cur_job.downloaded_bytes = max(0, int(cur_bytes))
                            if cur_job.expected_pages > 0:
                                expected_items = cur_job.expected_pages
                    if tgph_fallback_tracker is not None:
                        spd, eta, b_now = tgph_fallback_tracker.update(
                            cur_bytes,
                            cur_files,
                            expected_total_items=expected_items,
                        )
                        self._set_speed(job_id, spd, eta, b_now)

                guard = QuotaGuard.from_options(
                    opts,
                    base_bytes=base_bytes,
                    base_files=base_files,
                    on_live_update=on_live_quota_update,
                )
                with self._lock:
                    self._active_guard = guard

                lib = self._get_library_for_dir(opts.output_dir)

                # Step 0: Pre-download SQLite library deduplication check
                # Locked manifests already underwent file-level dedup & explicit confirmation; comment links check per-comment ledger!
                if opts.skip_downloaded and not opts.force_redownload and opts.locked_manifest is None:
                    if link.comment_id:
                        existing = lib.has_downloaded_comment(link.chat, link.post_id, int(link.comment_id))
                    else:
                        existing = lib.find_by_source(link.chat, link.post_id)
                    if existing and lib.available_source(existing):
                        log_fn(
                            f"跳过重复下载：《{existing.title}》已在媒体库（分类：{existing.category}），"
                            "如需重新下载请勾选「强制重下」或点击「重试」。"
                        )
                        with self._lock:
                            job = self._jobs.get(job_id)
                            if job:
                                job.status = "done"
                                job.stage = "已在媒体库中（已跳过重复下载）"
                                job.percent = 100
                                job.finished_at = time.time()
                                job.skipped_duplicate = True
                                job.comic_id = existing.id
                                job.category = existing.category
                                job.series_name = existing.series_name
                                job.author = existing.author
                                job.tags = list(existing.tags)
                                job.title = existing.title
                                job.folder_path = existing.folder_path
                                job.cbz_path = existing.cbz_path
                                job.pdf_path = existing.pdf_path
                                job.image_count = existing.page_count
                                job.cover_count = existing.cover_count
                                job.attachment_count = existing.attachment_count
                                job.video_count = int(getattr(existing, "video_count", 0) or 0)
                                job.novel_count = int(getattr(existing, "novel_count", 0) or 0)
                                job.downloaded_bytes = 0
                                job.content_type = str(getattr(existing, "content_type", "") or "comic")
                                job.downloaded_pages = existing.page_count
                                job.expected_pages = existing.page_count
                                job.speed_bps = 0.0
                                job.eta_seconds = None
                                job.resumable = False
                        self._save_history()
                        continue

                did_real_download = True
                locked_m = opts.locked_manifest or None
                repair_parent_id = str((locked_m or {}).get("repair_of_job_id") or "")
                with ExitStack() as temps:
                    exec_opts = self._prepare_delivery(opts, temps)
                    if exec_opts.reuse_paths and not exec_opts.locked_manifest["items"]:
                        did_real_download = False
                        with tempfile.TemporaryDirectory(dir=opts.output_dir) as tmp:
                            raw = Path(tmp) / "pages"
                            raw.mkdir()
                            result = classify_and_package_comic(
                                project_root=self.project_root, link=link, opts=exec_opts,
                                raw_title=opts.custom_title or locked_m.get("title") or link.chat,
                                caption=locked_m.get("caption", ""), channel=link.chat,
                                raw_comments_dir=raw, raw_cover_dir=None,
                                source_kind="telegraph" if locked_m.get("is_telegraph") else "telegram",
                                engine_used="local", expected_pages=0, downloaded_pages=0, log=log_fn,
                            )
                            result.scope_used = opts.scope
                            result.manifest_hash = opts.manifest_hash
                    else:
                        result = self._run_download(
                            job_id=job_id, link=link, opts=exec_opts, log_fn=log_fn,
                            prog_fn=prog_fn, page_prog_fn=page_prog_fn, cancel_ev=cancel_ev,
                            on_quota_tick=guard.tick, quota_guard=guard, on_speed_tick=speed_tick_fn,
                        )

                # Run real per-item delivery reconciliation on disk (T07 & T08)!
                with self._lock:
                    cur_job_snap = self._jobs.get(job_id)
                delivery = self._reconcile_job_delivery_locked_or_disk(
                    job_id,
                    job=cur_job_snap or self._new_job_state(link, opts),
                    opts=exec_opts,
                    result=result,
                )
                sel_files = delivery.get("selected_files") or {}
                if sel_files.get("has_item_records") and not delivery["media_verified"]:
                    missing_slots = sel_files.get("missing_slots") or []
                    if len(missing_slots) == 1:
                        miss_msg = f"已核验 {sel_files['verified']}/{sel_files['expected']}，缺第 {missing_slots[0]} 页"
                    else:
                        miss_msg = str(sel_files.get("summary") or "部分文件校验未通过，可仅补取缺失项")
                    if not result.quota_stopped and not result.incomplete_reason:
                        result.incomplete_reason = miss_msg
                elif delivery["full_book_complete"] and result.incomplete_reason and repair_parent_id:
                    result.incomplete_reason = ""

                # Index into SQLite library & generate crisp _thumbs/<id>.jpg thumbnail
                classification = result.classification
                # T01 & T07: Keep salvaged files readable, but NEVER mark whole book complete/advance source cursor
                # unless ALL 3 states (scope_verified + media_verified + archive_built) passed!
                complete = bool(delivery["full_book_complete"]) and not (result.quota_stopped or result.incomplete_reason)
                is_partial_scope = bool(
                    link.comment_id
                    or (result.scope_used in ("single_comment", "single_message", "message_album", "custom_files"))
                    or (locked_m is not None and locked_m.get("confirm_main_only"))
                )
                record_kwargs: Dict[str, Any] = {
                    "title": result.title,
                    "category": classification.category if classification else "未分类",
                    "chat": (link.chat if (complete and not is_partial_scope) else ""),
                    "post_id": (link.post_id if (complete and not is_partial_scope) else None),
                    "source_url": _canonical_job_url(link),
                    "series_name": classification.series_name if classification else None,
                    "author": classification.author if classification else None,
                    "tags": classification.tags if classification else [],
                    "channel_name": result.channel or link.chat,
                    "page_count": max(result.image_count, int(sel_files.get("body_verified") or 0)) if sel_files.get("has_item_records") else result.image_count,
                    "cover_count": result.cover_count,
                    "attachment_count": result.attachment_count,
                    "folder_path": result.folder_path,
                    "cbz_path": result.cbz_path,
                    "pdf_path": result.pdf_path,
                    "classification": classification,
                    "regenerate_thumb": True,
                }
                try:
                    rec_params = inspect.signature(lib.record_comic).parameters
                    if "content_type" in rec_params:
                        record_kwargs["content_type"] = result.content_type
                    if "video_count" in rec_params:
                        record_kwargs["video_count"] = result.video_count
                    if "novel_count" in rec_params:
                        record_kwargs["novel_count"] = result.novel_count
                except (TypeError, ValueError):
                    pass

                record = lib.record_comic(**record_kwargs)
                # Populate local_path in downloaded_assets from reconciled item records so future reuse finds exact verified files!
                assets_to_record = list(result.downloaded_assets or [])
                if sel_files.get("items"):
                    rec_by_mid = {
                        int(r.get("msg_id") or 0): r
                        for r in sel_files["items"]
                        if r.get("result") in ("verified", "reused") and int(r.get("msg_id") or 0) > 0
                    }
                    for a in assets_to_record:
                        mrec = rec_by_mid.get(int(a.get("msg_id") or 0))
                        if mrec and mrec.get("target_abspath"):
                            a["local_path"] = str(mrec["target_abspath"])
                if assets_to_record:
                    try:
                        lib.record_downloaded_assets(record.id, assets_to_record)
                    except Exception:
                        pass
                log_fn(
                    f"已入库本地媒体库（ID: {record.id}，分类：{record.category}）"
                    + ("，已生成封面缩略图" if record.thumb_path else "")
                )

                job_bytes = max(0, int(result.downloaded_bytes or 0))
                if not exec_opts.reuse_paths and job_bytes == 0 and getattr(record, "total_bytes", 0):
                    job_bytes = int(record.total_bytes)
                job_files = int(result.saved_item_count or 0)
                if not exec_opts.reuse_paths and job_files == 0:
                    job_files = result.image_count + result.video_count + result.novel_count + result.attachment_count

                trigger_session_reason: Optional[str] = None
                with self._lock:
                    self._job_delivery[job_id] = delivery
                    if repair_parent_id in self._jobs and complete:
                        # Update parent job delivery & status if repair completed all missing items!
                        self._job_delivery[repair_parent_id] = {**delivery, "job_id": repair_parent_id}
                        pjob = self._jobs[repair_parent_id]
                        pjob.scope_verified = bool(delivery["scope_verified"])
                        pjob.media_verified = bool(delivery["media_verified"])
                        pjob.archive_built = bool(delivery["archive_built"])
                        pjob.full_book_complete = bool(delivery["full_book_complete"])
                        pjob.delivery_badge = str(delivery["delivery_badge"])
                        pjob.status = "done"
                        pjob.stage = pjob.delivery_badge
                        pjob.error = ""
                        pjob.folder_path = str(result.folder_path) if result.folder_path else None
                        pjob.cbz_path = str(result.cbz_path) if result.cbz_path else None
                        pjob.pdf_path = str(result.pdf_path) if result.pdf_path else None
                        pjob.comic_id = record.id
                        pjob.image_count = result.image_count
                        pjob.cover_count = result.cover_count
                        pjob.downloaded_pages = pjob.expected_pages = int(sel_files.get("verified") or 0)
                    # Include a discarded partial transfer in the budget, never in saved file counts.
                    self._session_bytes += max(job_bytes, guard.current_bytes) if result.quota_stopped else job_bytes
                    self._session_files += job_files
                    self._active_job_bytes = 0
                    self._active_job_files = 0

                    post_session_reason = (
                        guard.check_totals(self._session_bytes, self._session_files)
                        if opts.quota_scope == "session"
                        else None
                    )
                    if opts.quota_scope == "session" and (result.quota_stopped or post_session_reason):
                        trigger_session_reason = result.quota_reason or post_session_reason or "已达到自动停止上限"
                        self._quota_triggered = True
                        self._quota_reason = trigger_session_reason

                    job = self._jobs.get(job_id)
                    if job:
                        job.scope_verified = bool(delivery["scope_verified"])
                        job.comment_scan_status = str((delivery.get("scope_check") or {}).get("comment_scan_status") or "verified")
                        job.media_verified = bool(delivery["media_verified"])
                        job.archive_built = bool(delivery["archive_built"])
                        job.full_book_complete = bool(delivery["full_book_complete"])
                        job.delivery_badge = str(delivery["delivery_badge"])
                        job.scan_diagnostics = dict((delivery.get("scope_check") or {}).get("scan_diagnostics") or {})
                        job.quota_stopped_page = int(getattr(result, "quota_stopped_page", 0) or 0)
                        job.quota_remaining_items = int(getattr(result, "quota_remaining_items", 0) or 0)
                        if result.quota_stopped:
                            gb_val = job_bytes / BYTES_PER_GB
                            gb_str = f"{gb_val:.2f}" if gb_val >= 0.01 else f"{gb_val:.4f}"
                            job.status = "stopped_quota"
                            stop_suffix = f"，停在第 {job.quota_stopped_page} 页，剩余 {job.quota_remaining_items} 项" if job.quota_stopped_page else ""
                            job.stage = f"已达上限自动停止（已保存 {job_files} 项 / {gb_str} GB{stop_suffix}）"
                            job.quota_stopped = True
                            job.quota_reason = result.quota_reason or trigger_session_reason or "已达到自动停止上限"
                        elif result.incomplete_reason:
                            job.status = "error"
                            job.stage = str(delivery["delivery_badge"] or "下载不完整，可重试")
                            job.error = result.incomplete_reason
                        elif not delivery["archive_built"]:
                            job.status = "error"
                            job.stage = str(delivery["delivery_badge"])
                            job.error = str((delivery.get("packaging") or {}).get("error") or "归档生成失败（原件已核验，可本地重打包）")
                        else:
                            job.status = "done"
                            job.stage = str(delivery["delivery_badge"] or "下载完成")
                            job.quota_stopped = False
                            job.quota_reason = ""
                        job.percent = 100
                        job.finished_at = time.time()
                        job.engine = result.engine_used or job.engine
                        job.title = result.title
                        job.image_count = result.image_count
                        job.cover_count = result.cover_count
                        job.attachment_count = result.attachment_count
                        job.video_count = result.video_count
                        job.novel_count = result.novel_count
                        job.downloaded_bytes = job_bytes
                        job.content_type = result.content_type
                        job.media_mode = result.media_mode or opts.media_mode
                        job.folder_path = str(result.folder_path) if result.folder_path else None
                        job.cbz_path = str(result.cbz_path) if result.cbz_path else None
                        job.pdf_path = str(result.pdf_path) if result.pdf_path else None
                        job.category = record.category
                        job.series_name = record.series_name
                        job.author = record.author
                        job.tags = list(record.tags)
                        job.comic_id = record.id
                        job.skipped_duplicate = False
                        job.downloaded_pages = (
                            int(sel_files.get("verified") or result.downloaded_pages)
                            if sel_files.get("has_item_records")
                            else result.downloaded_pages
                        )
                        job.expected_pages = (
                            int(sel_files.get("expected") or result.expected_pages)
                            if sel_files.get("has_item_records")
                            else result.expected_pages
                        )
                        job.corrupt_skipped = result.corrupt_skipped
                        job.duplicate_skipped = result.duplicate_skipped
                        job.source_kind = result.source_kind
                        job.speed_bps = 0.0
                        job.eta_seconds = None
                        job.resumable = False

                if trigger_session_reason:
                    cancelled_n = self._cancel_queued_jobs_for_quota(trigger_session_reason)
                    log_fn(
                        f"已触发本轮下载上限自动停止：{trigger_session_reason}"
                        + (f"，已自动取消剩余 {cancelled_n} 个排队任务。" if cancelled_n else "。")
                    )
                self._save_history()
            except QuotaExceededError as exc:
                self._append_log(job_id, f"已达上限自动停止：{exc.reason}")
                with self._lock:
                    consumed = max(self._active_job_bytes, exc.downloaded_bytes)
                    self._session_bytes += consumed
                    self._session_files += max(0, exc.downloaded_files)
                    self._active_job_bytes = 0
                    self._active_job_files = 0
                    if opts.quota_scope == "session":
                        self._quota_triggered = True
                        self._quota_reason = exc.reason
                    job = self._jobs.get(job_id)
                    if job:
                        gb_val = consumed / BYTES_PER_GB
                        gb_str = f"{gb_val:.2f}" if gb_val >= 0.01 else f"{gb_val:.4f}"
                        job.status = "stopped_quota"
                        job.stage = f"已达上限自动停止（已保存 {exc.downloaded_files} 项，已传输 {gb_str} GB）"
                        job.percent = 100
                        job.downloaded_bytes = consumed
                        job.quota_stopped = True
                        job.quota_reason = exc.reason
                        job.speed_bps = 0.0
                        job.eta_seconds = None
                        job.resumable = False
                        job.finished_at = time.time()
                if opts.quota_scope == "session":
                    cancelled_n = self._cancel_queued_jobs_for_quota(exc.reason)
                    if cancelled_n:
                        self._append_log(job_id, f"已自动取消剩余 {cancelled_n} 个排队任务。")
                self._save_history()
            except PrivateDiscussionError as exc:
                self._append_log(job_id, f"错误：{exc}")
                with self._lock:
                    self._active_job_bytes = 0
                    self._active_job_files = 0
                    job = self._jobs.get(job_id)
                    if job:
                        job.status = "error"
                        job.stage = "讨论组需加群或切换直连模式"
                        job.error = str(exc)
                        job.is_private_discussion_error = True
                        job.speed_bps = 0.0
                        job.eta_seconds = None
                        job.resumable = False
                        job.finished_at = time.time()
                self._save_history()
            except Exception as exc:
                self._append_log(job_id, f"错误：{exc}")
                with self._lock:
                    self._active_job_bytes = 0
                    self._active_job_files = 0
                    job = self._jobs.get(job_id)
                    cancel_ev = self._cancel_events.get(job_id)
                    if job:
                        if cancel_ev and cancel_ev.is_set():
                            job.status = "cancelled"
                            job.stage = "已取消"
                        else:
                            job.status = "error"
                            job.stage = "下载失败"
                            job.error = str(exc)
                        job.speed_bps = 0.0
                        job.eta_seconds = None
                        job.resumable = False
                        job.finished_at = time.time()
                self._save_history()
            finally:
                with self._lock:
                    self._active_guard = None
                self._queue.task_done()
                if (
                    did_real_download
                    and self.batch_cooldown_sec > 0
                    and not self._quota_triggered
                    and not self._queue.empty()
                ):
                    time.sleep(self.batch_cooldown_sec)
