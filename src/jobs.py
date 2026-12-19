from __future__ import annotations

import inspect
import json
import os
import queue
import re
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .categorizer import CLASSIFICATION_MODES, DEFAULT_LIBRARY_ROOT
from .clipboard_watch import ClipboardWatcher
from .library import ComicLibrary
from .parser import VALID_MEDIA_MODES, ParsedLink, parse_any_link
from .proxy_detect import detect_windows_proxy, normalize_proxy_url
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
    """Default storage directory: E:\\TG_Comics (fallback to project/downloads only if E: is absent)."""
    target = Path(DEFAULT_LIBRARY_ROOT)
    drive = target.drive
    if drive:
        drive_root = Path(drive + os.sep)
        if drive_root.exists():
            return str(target)
    elif target.parent.exists():
        return str(target)
    return str((project_root / "downloads").resolve())


def _is_legacy_downloads_path(raw_output_dir: str, project_root: Path) -> bool:
    """Detect legacy `<project>/downloads` paths so existing config.json auto-migrates to E:\\TG_Comics."""
    val = (raw_output_dir or "").strip()
    if not val:
        return True
    low_raw = val.replace("/", "\\").rstrip("\\").lower()
    if low_raw in ("downloads", ".\\downloads"):
        return True
    p = Path(val)
    if not p.is_absolute():
        p = (project_root / p).resolve()
    else:
        try:
            p = p.resolve()
        except OSError:
            pass
    legacy_local = _norm_path_key(project_root / "downloads")
    if _norm_path_key(p) == legacy_local:
        return True
    norm_str = str(p).replace("/", "\\").rstrip("\\").lower()
    if norm_str.endswith("\\tg-comic-dl\\downloads"):
        return True
    return False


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
            "proxy": detect_windows_proxy(),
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

        # Auto-migrate legacy `<project>/downloads` output_dir to `E:\TG_Comics`
        raw_out = str(defaults.get("output_dir") or "").strip()
        if _is_legacy_downloads_path(raw_out, self.project_root):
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
        self.batch_cooldown_sec: float = 2.0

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
        self._cancel_events: Dict[str, threading.Event] = {}
        self._queue: "queue.Queue[Tuple[str, ParsedLink, DownloadOptions]]" = queue.Queue()

        # Live session quota accounting ("下多少G或者多少张自动停止")
        self._session_bytes: int = 0
        self._session_files: int = 0
        self._active_job_bytes: int = 0
        self._active_job_files: int = 0
        self._quota_triggered: bool = False
        self._quota_reason: str = ""

        self._clipboard_lock = threading.Lock()
        self._clipboard_watcher: Optional[ClipboardWatcher] = None

        self._load_history()
        self._worker = threading.Thread(target=self._worker_loop, daemon=True)
        self._worker.start()

    def get_clipboard_watcher(self) -> ClipboardWatcher:
        """Lazily create and return a ClipboardWatcher wired to enqueue links and pause on quota."""
        if self._clipboard_watcher is not None:
            return self._clipboard_watcher
        with self._clipboard_lock:
            if self._clipboard_watcher is None:
                def _on_links(links: List[ParsedLink]) -> int:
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
        """Return live cumulative session quota usage and active auto-stop limits."""
        cfg = self.config_store.get()
        with self._lock:
            total_bytes = self._session_bytes + self._active_job_bytes
            total_files = self._session_files + self._active_job_files
            triggered = self._quota_triggered
            reason = self._quota_reason
        return {
            "session_bytes": total_bytes,
            "session_gb": round(total_bytes / BYTES_PER_GB, 4),
            "session_files": total_files,
            "max_download_gb": float(cfg.get("max_download_gb") or 0.0),
            "max_download_files": int(cfg.get("max_download_files") or 0),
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

    def _load_history(self) -> None:
        if not self.history_path.is_file():
            return
        try:
            payload = json.loads(self.history_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(payload, list):
            return
        migrated_interrupted = False
        for item in payload[:MAX_HISTORY_JOBS]:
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
            self._jobs[st.id] = st
            self._job_order.append(st.id)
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
        """Re-enqueue all resumable interrupted jobs in original order and clear their resumable flag."""
        with self._lock:
            items: List[Tuple[int, JobState]] = []
            for idx, jid in enumerate(self._job_order):
                st = self._jobs.get(jid)
                if st and st.status == "interrupted" and st.resumable:
                    items.append((idx, st))
            items.sort(key=lambda pair: (pair[1].created_at, pair[0]))
            pending: List[Tuple[str, str, Dict[str, Any]]] = []
            for _, st in items:
                st.resumable = False
                overrides: Dict[str, Any] = {}
                if st.category:
                    overrides["category_override"] = st.category
                if st.media_mode and st.media_mode in VALID_MEDIA_MODES:
                    overrides["media_mode"] = st.media_mode
                if st.engine and st.engine in VALID_ENGINES:
                    overrides["engine"] = st.engine
                pending.append((st.id, st.url, overrides))

        resumed: List[Dict[str, Any]] = []
        for old_id, url, overrides in pending:
            link = _parse_job_url(url)
            if link is None:
                with self._lock:
                    old_st = self._jobs.get(old_id)
                    if old_st:
                        old_st.stage = "无法恢复（链接格式无效）"
                        if old_st.finished_at is None:
                            old_st.finished_at = time.time()
                continue
            new_job = self.enqueue(link, overrides=overrides)
            with self._lock:
                old_st = self._jobs.get(old_id)
                if old_st:
                    old_st.stage = f"已恢复至新任务 #{new_job.id}"
                    if old_st.finished_at is None:
                        old_st.finished_at = time.time()
            resumed.append(new_job.to_dict())

        if pending:
            self._save_history()
        return resumed

    def _save_history(self) -> None:
        # Serialize snapshot + replacement so an older writer cannot win a race.
        with self._history_lock:
            self._write_history()

    def _write_history(self) -> None:
        try:
            with self._lock:
                snapshot = [
                    self._jobs[jid].to_dict()
                    for jid in self._job_order[:MAX_HISTORY_JOBS]
                    if jid in self._jobs
                ]
            write_json_atomic(self.history_path, snapshot)
        except Exception:
            pass

    def check_duplicates(self, links: Sequence[ParsedLink]) -> List[Dict[str, Any]]:
        """Check which links already exist in the local library with files present on disk."""
        lib = self.get_library()
        matches: List[Dict[str, Any]] = []
        records = lib.find_sources([(ln.chat, ln.post_id) for ln in links])
        for ln in links:
            rec = records.get((ln.chat.lower(), ln.post_id))
            if rec and lib.available_source(rec):
                matches.append(
                    {
                        "url": _canonical_job_url(ln),
                        "chat": ln.chat,
                        "post_id": ln.post_id,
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

    def enqueue(self, link: ParsedLink, overrides: Optional[Dict[str, Any]] = None) -> JobState:
        return self.enqueue_many([link], overrides)[0]

    def enqueue_many(
        self, links: Sequence[ParsedLink], overrides: Optional[Dict[str, Any]] = None,
    ) -> List[JobState]:
        """Register a batch before dispatch so quota cancellation sees every queued job."""
        if not links:
            return []
        cfg = self.config_store.get()
        clean_overrides: Dict[str, Any] = {}
        if overrides:
            clean_overrides = {k: v for k, v in overrides.items() if v is not None}
            cfg.update(clean_overrides)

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

        output_dir = self._resolve_job_output_dir(cfg, clean_overrides)

        opts = DownloadOptions(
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
        )

        pending = [(self._new_job_state(link, opts), link) for link in links]
        with self._lock:
            for state, link in pending:
                self._jobs[state.id] = state
                self._job_specs[state.id] = (link, dict(clean_overrides))
                self._cancel_events[state.id] = threading.Event()
            self._job_order[:0] = [state.id for state, _ in reversed(pending)]
        self._save_history()
        for state, link in pending:
            self._queue.put((state.id, link, replace(opts)))
        return [state for state, _ in pending]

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

                lib = self._get_library_for_dir(opts.output_dir)

                # Step 0: Pre-download SQLite library deduplication check
                if opts.skip_downloaded and not opts.force_redownload:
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
                result = self._run_download(
                    job_id=job_id,
                    link=link,
                    opts=opts,
                    log_fn=log_fn,
                    prog_fn=prog_fn,
                    page_prog_fn=page_prog_fn,
                    cancel_ev=cancel_ev,
                    on_quota_tick=guard.tick,
                    quota_guard=guard,
                    on_speed_tick=speed_tick_fn,
                )

                # Index into SQLite library & generate crisp _thumbs/<id>.jpg thumbnail
                classification = result.classification
                # Keep salvaged files readable without marking their source as fully downloaded.
                complete = not (result.quota_stopped or result.incomplete_reason)
                record_kwargs: Dict[str, Any] = {
                    "title": result.title,
                    "category": classification.category if classification else "未分类",
                    "chat": link.chat if complete else "",
                    "post_id": link.post_id if complete else None,
                    "source_url": _canonical_job_url(link),
                    "series_name": classification.series_name if classification else None,
                    "author": classification.author if classification else None,
                    "tags": classification.tags if classification else [],
                    "channel_name": result.channel or link.chat,
                    "page_count": result.image_count,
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
                log_fn(
                    f"已入库本地媒体库（ID: {record.id}，分类：{record.category}）"
                    + ("，已生成封面缩略图" if record.thumb_path else "")
                )

                job_bytes = max(0, int(result.downloaded_bytes or 0))
                if job_bytes == 0 and getattr(record, "total_bytes", 0):
                    job_bytes = int(record.total_bytes)
                job_files = int(result.saved_item_count or 0)
                if job_files == 0:
                    job_files = result.image_count + result.video_count + result.novel_count + result.attachment_count

                trigger_session_reason: Optional[str] = None
                with self._lock:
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
                        if result.quota_stopped:
                            gb_val = job_bytes / BYTES_PER_GB
                            gb_str = f"{gb_val:.2f}" if gb_val >= 0.01 else f"{gb_val:.4f}"
                            job.status = "stopped_quota"
                            job.stage = f"已达上限自动停止（已保存 {job_files} 项 / {gb_str} GB）"
                            job.quota_stopped = True
                            job.quota_reason = result.quota_reason or trigger_session_reason or "已达到自动停止上限"
                        elif result.incomplete_reason:
                            job.status = "error"
                            job.stage = "下载不完整，可重试"
                            job.error = result.incomplete_reason
                        else:
                            job.status = "done"
                            job.stage = "下载完成"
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
                        job.downloaded_pages = result.downloaded_pages
                        job.expected_pages = result.expected_pages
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
                self._queue.task_done()
                if (
                    did_real_download
                    and self.batch_cooldown_sec > 0
                    and not self._quota_triggered
                    and not self._queue.empty()
                ):
                    time.sleep(self.batch_cooldown_sec)
