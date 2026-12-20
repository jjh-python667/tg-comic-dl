from __future__ import annotations

import inspect
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .categorizer import ClassificationResult, classify_comic, resolve_target_dir
from .packager import (
    ComicMetadata,
    _is_image_file,
    PackageResult,
    organize_and_package,
    download_workspace,
    ImageChecks,
)
from .parser import (
    ARCHIVE_EXTS,
    NON_IMAGE_MEDIA_EXTS,
    NOVEL_EXTS,
    VIDEO_EXTS,
    CoverInfo,
    ParsedLink,
    build_comment_jump_url,
    classify_media_message,
    extract_cover_info,
    exported_media_key,
    extract_message_size_bytes,
    extract_telegraph_urls,
    filter_comment_messages,
    media_kind_allowed,
)
from .proxy_detect import normalize_proxy_url
from .telegraph import download_telegraph_images


BYTES_PER_GB = 1024 * 1024 * 1024
LARGE_MEDIA_SIZE_THRESHOLD = 5 * 1024 * 1024  # 5 MB split-batch threshold
SPEED_WINDOW_SECONDS = 5.0


class TdlError(RuntimeError):
    """Base error for tdl execution failures."""


class NotLoggedInError(TdlError):
    """Raised when tdl has not been logged into Telegram yet."""


class PrivateDiscussionError(TdlError):
    """Raised when tdl dl cannot read an unjoined strictly-private discussion group."""


class QuotaExceededError(RuntimeError):
    """Raised when a download reaches configured GB or file-count auto-stop limits."""

    def __init__(
        self,
        reason: str,
        *,
        downloaded_bytes: int = 0,
        downloaded_files: int = 0,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.downloaded_bytes = max(0, int(downloaded_bytes))
        self.downloaded_files = max(0, int(downloaded_files))


class QuotaGuard:
    """Thread-safe live quota checker for a single job (optionally backed by session totals)."""

    def __init__(
        self,
        *,
        max_download_gb: float = 0.0,
        max_download_files: int = 0,
        quota_scope: str = "session",
        quota_action: str = "stop_all",
        base_bytes: int = 0,
        base_files: int = 0,
        on_live_update: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        self.max_download_gb = max(0.0, float(max_download_gb or 0.0))
        self.max_download_files = max(0, int(max_download_files or 0))
        self.quota_scope = quota_scope if quota_scope in ("session", "per_job") else "session"
        self.quota_action = quota_action if quota_action in ("stop_all", "finish_current") else "stop_all"
        self.base_bytes = max(0, int(base_bytes)) if self.quota_scope == "session" else 0
        self.base_files = max(0, int(base_files)) if self.quota_scope == "session" else 0
        self._on_live_update = on_live_update
        self._lock = threading.Lock()
        self.current_bytes: int = 0
        self.current_files: int = 0
        self.observed_floor_bytes: int = 0
        self._reservations: Dict[int, Tuple[int, bool]] = {}
        self._next_res_id: int = 1
        self.triggered: bool = False
        self.reason: str = ""
        self.unknown_size_policy: str = "cancellable_chunk"  # "strict_block" | "cancellable_chunk"
        self.tdl_overshoot_bound_bytes: int = 0
        self.tdl_overshoot_observed_bytes: int = 0
        self.tdl_overshoot_note: str = (
            "tdl 子进程按 100ms 轮询采样停止，单文件极限超量受限于单文件体积与 100ms 带宽乘积"
        )

    @classmethod
    def from_options(
        cls,
        opts: "DownloadOptions",
        *,
        base_bytes: int = 0,
        base_files: int = 0,
        on_live_update: Optional[Callable[[int, int], None]] = None,
    ) -> "QuotaGuard":
        return cls(
            max_download_gb=opts.max_download_gb,
            max_download_files=opts.max_download_files,
            quota_scope=opts.quota_scope,
            quota_action=opts.quota_action,
            base_bytes=base_bytes,
            base_files=base_files,
            on_live_update=on_live_update,
        )

    def set_unknown_size_policy(self, policy: str) -> None:
        p = str(policy or "").strip().lower()
        if p in ("strict_block", "cancellable_chunk"):
            with self._lock:
                self.unknown_size_policy = p

    def record_tdl_overshoot(self, overshoot_bytes: int, bound_bytes: int = 0) -> None:
        with self._lock:
            self.tdl_overshoot_observed_bytes = max(self.tdl_overshoot_observed_bytes, max(0, int(overshoot_bytes or 0)))
            if bound_bytes > 0:
                self.tdl_overshoot_bound_bytes = max(self.tdl_overshoot_bound_bytes, int(bound_bytes))

    @property
    def max_bytes(self) -> int:
        return int(self.max_download_gb * BYTES_PER_GB) if self.max_download_gb > 0 else 0

    @property
    def has_limits(self) -> bool:
        return self.max_bytes > 0 or self.max_download_files > 0

    @property
    def enforce_live(self) -> bool:
        """True when limits should truncate/interrupt the active job immediately."""
        if not self.has_limits:
            return False
        if self.quota_scope == "per_job":
            return True
        return self.quota_action == "stop_all"

    def remaining_files(self) -> Optional[int]:
        if not self.enforce_live or self.max_download_files <= 0:
            return None
        with self._lock:
            used = self.base_files + self.current_files
            return max(0, self.max_download_files - used)

    def remaining_bytes(self) -> Optional[int]:
        if not self.enforce_live or self.max_bytes <= 0:
            return None
        with self._lock:
            used = self.base_bytes + self.current_bytes
            return max(0, self.max_bytes - used)

    def check_totals(
        self,
        total_bytes: int,
        total_files: int,
        *,
        check_files: bool = True,
    ) -> Optional[str]:
        if self.max_bytes > 0 and total_bytes >= self.max_bytes:
            used_gb = total_bytes / BYTES_PER_GB
            return f"已达到容量上限（{used_gb:.4f} GB / 上限 {self.max_download_gb:g} GB）"
        if check_files and self.max_download_files > 0 and total_files >= self.max_download_files:
            return f"已达到文件数上限（{total_files} 项 / 上限 {self.max_download_files} 项）"
        return None

    def tick(
        self,
        job_bytes: int,
        job_files: int,
        *,
        check_files: bool = True,
    ) -> Optional[str]:
        jb = max(0, int(job_bytes))
        jf = max(0, int(job_files))
        with self._lock:
            self.current_bytes = jb
            self.current_files = jf
            if self._on_live_update:
                try:
                    self._on_live_update(jb, jf)
                except Exception:
                    pass
            if not self.enforce_live:
                return None
            if self.triggered:
                return self.reason
            reason = self.check_totals(
                self.base_bytes + jb,
                self.base_files + jf,
                check_files=check_files,
            )
            if reason:
                self.triggered = True
                self.reason = reason
                return reason
            return None

    def mark_triggered(self, reason: str) -> None:
        with self._lock:
            self.triggered = True
            if not self.reason:
                self.reason = reason

    def reserve_slot(
        self,
        expected_bytes: int = 0,
        *,
        unknown_size: bool = False,
        strict_unknown: bool = False,
    ) -> Tuple[bool, str, int]:
        """Atomically reserve one file slot (and known expected bytes) under lock so concurrent workers never oversubscribe."""
        exp_b = max(0, int(expected_bytes or 0))
        with self._lock:
            if self.triggered:
                return False, self.reason or "已达到自动停止上限", 0
            if strict_unknown and unknown_size and self.max_bytes > 0 and self.enforce_live:
                return False, "严格容量预算下存在未知体积文件，已暂停待用户确认。", 0
            if not strict_unknown and self.unknown_size_policy == "strict_block" and unknown_size and self.max_bytes > 0 and self.enforce_live:
                return False, "严格容量预算下存在未知体积文件，已暂停待用户确认。", 0
            if self.enforce_live:
                reserved_files = len(self._reservations)
                reserved_bytes = sum(b for b, _ in self._reservations.values())
                if self.max_download_files > 0:
                    if (self.base_files + self.current_files + reserved_files + 1) > self.max_download_files:
                        reason = f"已达到文件数上限（{self.base_files + self.current_files + reserved_files} 项 / 上限 {self.max_download_files} 项）"
                        self.triggered = True
                        self.reason = reason
                        return False, reason, 0
                if self.max_bytes > 0:
                    used_b = self.base_bytes + max(self.current_bytes, self.observed_floor_bytes) + reserved_bytes
                    if (used_b + exp_b) > self.max_bytes and (used_b >= self.max_bytes or exp_b > 0):
                        used_gb = used_b / BYTES_PER_GB
                        reason = f"已达到容量上限（已用/预留 {used_gb:.4f} GB / 上限 {self.max_download_gb:g} GB）"
                        self.triggered = True
                        self.reason = reason
                        return False, reason, 0
            rid = self._next_res_id
            self._next_res_id += 1
            self._reservations[rid] = (exp_b, bool(unknown_size))
            return True, "", rid

    def commit_slot(self, reservation_id: int, actual_bytes: int, *, saved_file: bool = True) -> None:
        """Convert an in-flight reservation into consumed bytes/files (observed bytes never roll back)."""
        act_b = max(0, int(actual_bytes or 0))
        with self._lock:
            self._reservations.pop(int(reservation_id), None)
            self.current_bytes += act_b
            if self.current_bytes > self.observed_floor_bytes:
                self.observed_floor_bytes = self.current_bytes
            if saved_file:
                self.current_files += 1
            if self._on_live_update:
                try:
                    self._on_live_update(self.current_bytes, self.current_files)
                except Exception:
                    pass

    def release_slot(self, reservation_id: int, observed_bytes: int = 0) -> None:
        """Release an unused slot on failure/cancel while preserving actually observed transferred bytes."""
        obs_b = max(0, int(observed_bytes or 0))
        with self._lock:
            self._reservations.pop(int(reservation_id), None)
            if obs_b > 0:
                self.current_bytes += obs_b
                if self.current_bytes > self.observed_floor_bytes:
                    self.observed_floor_bytes = self.current_bytes
            if self._on_live_update:
                try:
                    self._on_live_update(self.current_bytes, self.current_files)
                except Exception:
                    pass

    def update_limits(
        self,
        *,
        max_download_gb: Optional[float] = None,
        max_download_files: Optional[int] = None,
        quota_action: Optional[str] = None,
    ) -> Optional[str]:
        """Dynamically adjust limits on an active in-flight guard and immediately re-evaluate."""
        with self._lock:
            if max_download_gb is not None:
                self.max_download_gb = max(0.0, float(max_download_gb or 0.0))
            if max_download_files is not None:
                self.max_download_files = max(0, int(max_download_files or 0))
            if quota_action in ("stop_all", "finish_current"):
                self.quota_action = quota_action
            if not self.enforce_live:
                return None
            used_b = self.base_bytes + max(self.current_bytes, self.observed_floor_bytes)
            used_f = self.base_files + self.current_files
            reason = self.check_totals(used_b, used_f)
            if reason:
                self.triggered = True
                self.reason = reason
                return reason
            return None

    def snapshot(self) -> Dict[str, Any]:
        """Return transparent consumed / reserved / remaining budget metrics with explicit 1 GB = 1024^3 bytes unit."""
        with self._lock:
            reserved_bytes = sum(b for b, _ in self._reservations.values())
            reserved_files = len(self._reservations)
            unknown_pending = sum(1 for _, unk in self._reservations.values() if unk)
            consumed_bytes = self.base_bytes + max(self.current_bytes, self.observed_floor_bytes)
            consumed_files = self.base_files + self.current_files
            rem_bytes = max(0, self.max_bytes - consumed_bytes - reserved_bytes) if self.max_bytes > 0 else None
            rem_files = max(0, self.max_download_files - consumed_files - reserved_files) if self.max_download_files > 0 else None
            return {
                "used_bytes": consumed_bytes,
                "consumed_bytes": consumed_bytes,
                "in_flight_bytes": reserved_bytes,
                "reserved_bytes": reserved_bytes,
                "remaining_bytes": rem_bytes,
                "used_files": consumed_files,
                "consumed_files": consumed_files,
                "in_flight_files": reserved_files,
                "reserved_files": reserved_files,
                "remaining_files": rem_files,
                "unknown_size_count": unknown_pending,
                "unknown_pending_count": unknown_pending,
                "unknown_size_policy": self.unknown_size_policy,
                "max_bytes": self.max_bytes,
                "max_files": self.max_download_files,
                "quota_scope": self.quota_scope,
                "quota_action": self.quota_action,
                "triggered": self.triggered,
                "reason": self.reason,
                "tdl_overshoot_bound": {
                    "bound_bytes": self.tdl_overshoot_bound_bytes,
                    "observed_bytes": self.tdl_overshoot_observed_bytes,
                    "poll_interval_ms": int(min(0.1, WATCHER_POLL_INTERVAL) * 1000),
                    "note": self.tdl_overshoot_note,
                },
                "unit_note": "1 GB = 1 GiB = 1024^3 bytes (1,073,741,824 B)",
            }


def check_disk_space_budget(
    target_dir: Path,
    *,
    source_bytes: int,
    make_cbz: bool = True,
    make_pdf: bool = False,
    keep_folder: bool = True,
    safety_margin_bytes: int = 256 * 1024 * 1024,
    free_bytes_override: Optional[int] = None,
) -> Dict[str, Any]:
    """Separately estimate source, staging/packaging overhead, and safety margin against real target volume free space."""
    src_b = max(0, int(source_bytes or 0))
    cbz_b = int(src_b * 1.05) if make_cbz else 0
    pdf_b = int(src_b * 1.35) if make_pdf else 0
    staging_b = max(src_b, cbz_b, pdf_b)
    final_keep_b = (src_b if keep_folder else 0) + cbz_b + pdf_b
    peak_required = max(staging_b + final_keep_b, src_b + cbz_b + pdf_b) + max(0, int(safety_margin_bytes))

    if free_bytes_override is not None:
        free_b = max(0, int(free_bytes_override))
    else:
        probe = Path(target_dir)
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        try:
            free_b = int(shutil.disk_usage(probe).free)
        except OSError:
            free_b = 0

    enough = free_b >= peak_required if free_b > 0 else True
    can_originals_only = free_b >= (src_b + max(0, int(safety_margin_bytes))) if free_b > 0 else True
    suggestions: List[str] = []
    if not enough:
        if can_originals_only and (make_cbz or make_pdf):
            suggestions.append("改用「仅保留原件（关闭 CBZ/PDF 打包）」可省出打包临时空间")
        suggestions.append("缩小勾选范围或清理目标磁盘后再继续")
    return {
        "ok": enough,
        "free_bytes": free_b,
        "source_bytes": src_b,
        "cbz_overhead_bytes": cbz_b,
        "pdf_overhead_bytes": pdf_b,
        "safety_margin_bytes": max(0, int(safety_margin_bytes)),
        "peak_required_bytes": peak_required,
        "can_fit_originals_only": can_originals_only,
        "suggestions": suggestions,
    }


class SpeedEtaTracker:
    """Thread-safe sliding-window download speed (bytes/sec) and ETA estimator."""

    def __init__(
        self,
        *,
        window_seconds: float = SPEED_WINDOW_SECONDS,
        idle_decay_seconds: Optional[float] = None,
        expected_total_bytes: Optional[int] = None,
        expected_total_items: Optional[int] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.window_seconds = max(0.5, float(window_seconds))
        self.idle_decay_seconds = (
            max(0.5, float(idle_decay_seconds))
            if idle_decay_seconds is not None
            else self.window_seconds
        )
        self.expected_total_bytes = (
            int(expected_total_bytes) if expected_total_bytes and expected_total_bytes > 0 else None
        )
        self.expected_total_items = (
            int(expected_total_items) if expected_total_items and expected_total_items > 0 else None
        )
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._samples: deque[Tuple[float, int]] = deque()
        self._prev_raw_bytes: Optional[int] = None
        self._cum_bytes: int = 0
        self._last_progress_ts: Optional[float] = None
        self.last_speed_bps: float = 0.0
        self.last_eta_seconds: Optional[int] = None
        self.last_total_bytes: int = 0

    def update(
        self,
        total_bytes: int,
        completed_items: int = 0,
        *,
        expected_total_bytes: Optional[int] = None,
        expected_total_items: Optional[int] = None,
        now: Optional[float] = None,
    ) -> Tuple[float, Optional[int], int]:
        """Record a byte/item snapshot and return `(speed_bps, eta_seconds, total_bytes_so_far)`."""
        cur_raw = max(0, int(total_bytes or 0))
        done_items = max(0, int(completed_items or 0))
        ts = float(now) if now is not None else float(self._clock())

        with self._lock:
            if expected_total_bytes is not None:
                self.expected_total_bytes = int(expected_total_bytes) if expected_total_bytes > 0 else None
            if expected_total_items is not None:
                self.expected_total_items = int(expected_total_items) if expected_total_items > 0 else None

            if self._prev_raw_bytes is None:
                self._prev_raw_bytes = cur_raw
                self._cum_bytes = cur_raw
                delta = 0
            else:
                delta = max(0, cur_raw - self._prev_raw_bytes)
                self._prev_raw_bytes = cur_raw
                self._cum_bytes += delta

            if delta > 0:
                self._last_progress_ts = ts

            if self._samples and ts < self._samples[-1][0]:
                ts = self._samples[-1][0]
            if self._samples and ts == self._samples[-1][0]:
                self._samples[-1] = (ts, self._cum_bytes)
            else:
                self._samples.append((ts, self._cum_bytes))

            cutoff = ts - self.window_seconds
            while len(self._samples) >= 2 and self._samples[1][0] <= cutoff:
                self._samples.popleft()

            speed_bps = 0.0
            if (
                delta == 0
                and self._last_progress_ts is not None
                and (ts - self._last_progress_ts) >= self.idle_decay_seconds
            ):
                speed_bps = 0.0
            elif len(self._samples) >= 2:
                old_ts, old_bytes = self._samples[0]
                dt = ts - old_ts
                dbytes = max(0, self._cum_bytes - old_bytes)
                if dt > 1e-6 and dbytes > 0:
                    speed_bps = float(dbytes) / dt

            eta_seconds: Optional[int] = None
            if speed_bps > 1e-6:
                exp_b = self.expected_total_bytes
                exp_i = self.expected_total_items
                if exp_b is not None and exp_b > 0 and (
                    cur_raw < exp_b or exp_i is None or done_items >= exp_i
                ):
                    rem_bytes = max(0, exp_b - cur_raw)
                    eta_seconds = int(math.ceil(rem_bytes / speed_bps)) if rem_bytes > 0 else 0
                elif exp_i is not None and exp_i > 0 and done_items > 0:
                    rem_items = max(0, exp_i - done_items)
                    if rem_items == 0:
                        eta_seconds = 0
                    elif cur_raw > 0:
                        avg_item = float(cur_raw) / float(done_items)
                        eta_seconds = int(math.ceil((rem_items * avg_item) / speed_bps))

            if eta_seconds is not None:
                eta_seconds = max(0, min(eta_seconds, 7 * 86400))

            self.last_speed_bps = speed_bps
            self.last_eta_seconds = eta_seconds
            self.last_total_bytes = cur_raw
            return speed_bps, eta_seconds, cur_raw


@dataclass
class DownloadOptions:
    output_dir: Path
    proxy: str = ""
    include_cover: bool = True
    only_images_and_comics: bool = True
    include_archives: bool = True
    only_main_uploader: bool = False
    dedup_images: bool = True
    skip_downloaded: bool = True
    make_cbz: bool = True
    make_pdf: bool = False
    keep_folder: bool = True
    threads: int = 1
    limit: int = 4
    pool_size: int = 8
    delay_ms: int = 150
    use_takeout: bool = False
    custom_title: str = ""
    engine: str = "auto"  # "auto" | "tdl" | "telethon"
    telethon_api_id: str = ""
    telethon_api_hash: str = ""
    classification_mode: str = "smart"  # "smart" | "channel" | "author" | "month"
    category_override: str = ""
    force_redownload: bool = False
    media_mode: str = "all"  # "all" | "comic" | "video" | "novel"
    max_download_gb: float = 0.0
    max_download_files: int = 0
    quota_scope: str = "session"  # "session" | "per_job"
    quota_action: str = "stop_all"  # "stop_all" | "finish_current"
    locked_manifest: Optional[Dict[str, Any]] = None
    # The engine sees only the fetch list. Packaging also needs the complete ordered plan.
    delivery_items: List[Dict[str, Any]] = field(default_factory=list)
    reuse_paths: Dict[str, Path] = field(default_factory=dict)
    scope: str = ""
    manifest_hash: str = ""
    unknown_size_policy: str = "cancellable_chunk"  # "strict_block" | "cancellable_chunk"


@dataclass
class DownloadResult:
    """Rich download result wrapping PackageResult + classification & provenance metadata."""

    package: PackageResult
    title: str
    caption: str = ""
    channel: str = ""
    classification: Optional[ClassificationResult] = None
    source_kind: str = "telegram"  # "telegram" | "telegraph" | "telegram+telegraph"
    expected_pages: int = 0
    downloaded_pages: int = 0
    engine_used: str = "tdl"
    target_parent_dir: Optional[Path] = None
    video_count: int = 0
    novel_count: int = 0
    downloaded_bytes: int = 0
    content_type: str = "comic"
    media_mode: str = "all"
    quota_stopped: bool = False
    quota_reason: str = ""
    saved_item_count: int = 0
    incomplete_reason: str = ""
    downloaded_assets: List[Dict[str, Any]] = field(default_factory=list)
    scope_used: str = ""
    manifest_hash: str = ""
    item_outcomes: List[Dict[str, Any]] = field(default_factory=list)
    quota_stopped_page: int = 0
    quota_remaining_items: int = 0
    scope_verified: bool = True
    comment_scan_status: str = "verified"
    scan_diagnostics: Dict[str, Any] = field(default_factory=dict)

    @property
    def folder_path(self) -> Optional[Path]:
        return self.package.folder_path

    @property
    def cbz_path(self) -> Optional[Path]:
        return self.package.cbz_path

    @property
    def pdf_path(self) -> Optional[Path]:
        return self.package.pdf_path

    @property
    def image_count(self) -> int:
        return self.package.image_count

    @property
    def cover_count(self) -> int:
        return self.package.cover_count

    @property
    def attachment_count(self) -> int:
        return self.package.attachment_count

    @property
    def attachments(self) -> List[Path]:
        return self.package.attachments

    @property
    def corrupt_skipped(self) -> int:
        return self.package.corrupt_skipped

    @property
    def duplicate_skipped(self) -> int:
        return self.package.duplicate_skipped

    @property
    def comic_info_written(self) -> bool:
        return self.package.comic_info_written

    @property
    def thumb_path(self) -> Optional[Path]:
        return self.package.thumb_path


ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
MSG_ID_FILE_RE = re.compile(r"^(\d+)_")
_CHAPTER_NUM_RE = re.compile(
    r"(?:第\s*0*(\d+(?:\.\d+)?)\s*(?:话|話|回|章|卷|集|册|冊)|(?:Ch(?:apter)?|Ep(?:isode)?|Vol(?:ume)?)\.?\s*0*(\d+(?:\.\d+)?))",
    re.IGNORECASE,
)
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

WATCHER_POLL_INTERVAL = 0.5
DELTA_RETRY_COOLDOWNS: Tuple[float, ...] = (2.0, 5.0)
MAX_DELTA_RETRIES = 2


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def _detect_language_iso(title: str, caption: str) -> str:
    combined = f"{title}\n{caption}"
    has_cjk = bool(_CJK_RE.search(combined))
    has_kana = bool(_KANA_RE.search(combined))
    if has_kana and not has_cjk:
        return "ja"
    if has_cjk:
        return "zh"
    if any("a" <= ch.lower() <= "z" for ch in combined):
        return "en"
    return "zh"


def _extract_chapter_number(title: str) -> str:
    m = _CHAPTER_NUM_RE.search(title or "")
    if not m:
        return ""
    return m.group(1) or m.group(2) or ""


def _count_raw_media(raw_dir: Optional[Path], *, pdf_as_novel: bool = False) -> Tuple[int, int, int, int, int]:
    """Return `(image_count, video_count, novel_count, archive_count, total_bytes)` for raw_dir."""
    if not raw_dir or not raw_dir.exists():
        return 0, 0, 0, 0, 0
    images = 0
    videos = 0
    novels = 0
    archives = 0
    total_bytes = 0
    archive_only_exts = ARCHIVE_EXTS - NOVEL_EXTS
    for p in raw_dir.rglob("*"):
        if not p.is_file() or p.name.endswith(".tmp") or p.name.startswith("."):
            continue
        try:
            sz = p.stat().st_size
        except OSError:
            continue
        if sz <= 0:
            continue
        total_bytes += sz
        ext = p.suffix.lower()
        if ext in VIDEO_EXTS:
            videos += 1
        elif ext in NOVEL_EXTS or (pdf_as_novel and ext == ".pdf"):
            novels += 1
        elif ext in archive_only_exts:
            archives += 1
        else:
            images += 1
    return images, videos, novels, archives, total_bytes


def _count_raw_images(raw_dir: Optional[Path]) -> int:
    return _count_raw_media(raw_dir)[0]


def _infer_content_type(
    *,
    image_count: int,
    video_count: int,
    novel_count: int,
    archive_count: int,
    classification: Optional[ClassificationResult],
) -> str:
    cls_ct = str(getattr(classification, "content_type", "") or "").strip().lower()
    if cls_ct:
        return cls_ct
    cat = (classification.category if classification else "") or ""
    if video_count > 0 and image_count == 0 and novel_count == 0:
        if any(k in cat for k in ("动漫", "番剧", "动画")):
            return "anime"
        return "video"
    if novel_count > 0 and image_count == 0 and video_count == 0:
        return "novel"
    if image_count > 0 and video_count == 0 and novel_count == 0:
        return "comic"
    if video_count > 0 and video_count >= novel_count and video_count >= image_count:
        return "anime" if any(k in cat for k in ("动漫", "番剧", "动画")) else "video"
    if novel_count > 0 and novel_count >= image_count:
        return "novel"
    if video_count > 0 or novel_count > 0:
        return "mixed"
    if archive_count > 0 and any(k in cat for k in ("小说", "电子书")):
        return "novel"
    return "comic"


def _stage_locked_items(
    opts: DownloadOptions, pages: Path, covers: Optional[Path],
    outcomes: Sequence[Dict[str, Any]], primary_chat_id: int,
) -> Tuple[Optional[Path], Dict[Path, Tuple[str, int]], int, int]:
    """Bind raw files to locked identities before validation can remove a missing page."""
    images = {}
    by_message: Dict[Tuple[bool, int], List[Dict[str, Any]]] = {}
    by_filename = {o["filename"]: str(o["item_id"]) for o in outcomes if o.get("filename") and o.get("item_id")}
    slots: Dict[Path, Tuple[str, int]] = {}
    reused_bytes = 0
    occupied: Set[int] = set()
    cover_ids: Set[str] = set()
    for pos, item in enumerate(opts.delivery_items, 1):
        iid = str(item.get("item_id") or f"slot:{pos}")
        is_cover = bool(item.get("is_cover"))
        local = opts.reuse_paths.get(iid)
        if local:
            if is_cover and not covers:
                covers = pages.parent / "raw_cover"
                covers.mkdir(exist_ok=True)
            name = f"reuse_{pos:08d}{local.suffix}"
            if (item.get("kind") or "image") != "image":
                name = f"{int(item.get('msg_id') or pos)}_{local.name}"
            dest = (covers if is_cover else pages) / name
            # The packager may move staged files. Never move a file from a previous book.
            shutil.copyfile(local, dest)
            reused_bytes += dest.stat().st_size
        if (item.get("kind") or "image") != "image":
            continue
        # Cover records all have logical slot zero. Order them independently by manifest position.
        slot = pos if is_cover else int(item.get("slot_index") or item.get("logical_slot_index") or pos)
        if iid in images or (not is_cover and (slot < 1 or slot in occupied)):
            raise ValueError("锁定清单包含重复或无效的页位")
        if is_cover:
            cover_ids.add(iid)
        else:
            occupied.add(slot)
        images[iid] = (iid, slot)
        if local:
            slots[dest] = images[iid]
        else:
            by_message.setdefault((is_cover, int(item.get("msg_id") or 0)), []).append(item)

    if not images:
        return covers, slots, 0, reused_bytes
    for root, is_cover in ((pages, False), (covers, True)):
        if not root:
            continue
        for path in root.rglob("*"):
            if path in slots or not path.is_file() or not _is_image_file(path):
                continue
            iid = by_filename.get(path.name, "")
            match = re.match(r"^(?:src(-?\d+)_)?(\d+)(?:_|\.|$)", path.name)
            if not iid and match and not outcomes:
                cid, mid = match.groups()
                candidates = by_message.get((is_cover, int(mid)), [])
                if not candidates and not is_cover:
                    # Cover-only retries arrive in the engine's main-message directory.
                    candidates = by_message.get((True, int(mid)), [])
                if cid or (len(candidates) > 1 and primary_chat_id):
                    candidates = [it for it in candidates if str(it.get("source_chat_id")) == str(cid or primary_chat_id)]
                if len(candidates) == 1:
                    iid = str(candidates[0].get("item_id") or "")
            if iid in images:
                if iid in cover_ids and not is_cover:
                    covers = covers or pages.parent / "raw_cover"
                    covers.mkdir(exist_ok=True)
                    path = path.rename(covers / path.name)
                slots[path] = images[iid]
    if len({v[0] for v in slots.values()}) != len(slots):
        raise ValueError("同一锁定页位匹配到多个下载文件")
    return covers, slots, len(images), reused_bytes


def classify_and_package_comic(
    *,
    project_root: Path,
    link: ParsedLink,
    opts: DownloadOptions,
    raw_title: str,
    caption: str,
    channel: str,
    raw_comments_dir: Path,
    raw_cover_dir: Optional[Path],
    source_kind: str,
    engine_used: str,
    expected_pages: int,
    downloaded_pages: int,
    author_hint: str = "",
    log: Optional[Callable[[str], None]] = None,
    quota_stopped: bool = False,
    quota_reason: str = "",
    image_checks: Optional[ImageChecks] = None,
    image_outcomes: Sequence[Dict[str, Any]] = (),
    primary_chat_id: int = 0,
) -> DownloadResult:
    """Run categorizer, resolve library target folder, build ComicMetadata, and package."""
    pdf_as_novel = opts.media_mode == "novel"
    raw_cover_dir, slots, expected_images, reused_bytes = _stage_locked_items(
        opts, raw_comments_dir, raw_cover_dir, image_outcomes, primary_chat_id,
    )
    c_img, c_vid, c_nov, c_arc, c_bytes = _count_raw_media(raw_comments_dir, pdf_as_novel=pdf_as_novel)
    cov_img, cov_vid, cov_nov, cov_arc, cov_bytes = _count_raw_media(raw_cover_dir)
    estimated_videos = c_vid + cov_vid
    estimated_novels = c_nov + cov_nov
    estimated_archives = c_arc + cov_arc
    # Do not count a single poster cover image as comic pages when the payload is purely video/novel
    estimated_pages = c_img if (c_img == 0 and (estimated_videos > 0 or estimated_novels > 0)) else (c_img + cov_img)
    raw_total_bytes = c_bytes + cov_bytes

    cls_kwargs: Dict[str, Any] = {
        "title": raw_title,
        "caption": caption,
        "channel": channel,
        "page_count": estimated_pages,
        "project_root": project_root,
        "library_root": opts.output_dir,
    }
    cls_params = inspect.signature(classify_comic).parameters
    if "video_count" in cls_params:
        cls_kwargs["video_count"] = estimated_videos
    if "novel_count" in cls_params:
        cls_kwargs["novel_count"] = estimated_novels
    if "archive_count" in cls_params:
        cls_kwargs["archive_count"] = estimated_archives
    classification = classify_comic(**cls_kwargs)

    override_cat = (opts.category_override or "").strip()
    if override_cat and override_cat.lower() not in ("auto", "smart", "智能分类", "智能自动分类"):
        classification.category = override_cat
        classification.matched_reason = "用户手动指定分类"

    if author_hint and not classification.author:
        classification.author = author_hint.strip()

    target_parent_dir = resolve_target_dir(
        opts.output_dir,
        classification,
        mode=opts.classification_mode or "smart",
        channel=channel or link.chat,
    )

    if opts.custom_title.strip():
        final_title = opts.custom_title.strip()
    elif classification.clean_title and classification.clean_title != "comic":
        final_title = classification.clean_title
    else:
        final_title = raw_title or f"{link.chat}_{link.post_id}"

    if log:
        log(
            f"自动分类：「{classification.category}」"
            + (f"（系列：{classification.series_name}）" if classification.series_name else "")
            + (f"（作者：{classification.author}）" if classification.author else "")
            + f" -> {target_parent_dir}"
        )

    is_webtoon = classification.category == "全彩条漫"
    web_url = f"tg://saved/{link.post_id}" if _is_saved_direct_link(link) else link.canonical_url
    metadata = ComicMetadata(
        title=final_title,
        series=classification.series_name or final_title,
        writer=classification.author or "",
        penciller=classification.author or "",
        genre=classification.category,
        tags=list(classification.tags),
        summary=caption,
        web=web_url,
        language_iso=_detect_language_iso(final_title, caption),
        number=_extract_chapter_number(final_title),
        publisher=channel or link.chat,
        manga="No" if is_webtoon else "YesAndRightToLeft",
        notes=f"source={source_kind}; engine={engine_used}",
    )

    if not target_parent_dir.resolve().is_relative_to(Path(opts.output_dir).resolve()):
        raise TdlError("分类目录超出媒体库范围。")

    pkg = organize_and_package(
        output_root=target_parent_dir,
        title=final_title,
        post_id=link.post_id,
        comment_raw_dir=raw_comments_dir,
        cover_raw_dir=raw_cover_dir,
        make_cbz=opts.make_cbz,
        make_pdf=opts.make_pdf,
        keep_folder=opts.keep_folder,
        log=log,
        metadata=metadata,
        dedup_images=opts.dedup_images and not slots,
        image_slots=slots,
        expected_images=expected_images,
        include_comic_info=True,
        validate_images=True,
        image_checks=image_checks,
        require_payload=True,
        temporary_source=True,
        pdf_as_novel=pdf_as_novel,
    )

    # Extract video/novel counts defensively (works before & after packager.py multi-media upgrade)
    pkg_has_video_attr = hasattr(pkg, "video_count")
    pkg_has_novel_attr = hasattr(pkg, "novel_count")
    pkg_media_files = list(getattr(pkg, "media_files", []) or [])
    if pkg_has_video_attr:
        eff_video_count = int(getattr(pkg, "video_count", 0) or 0)
    else:
        eff_video_count = sum(1 for p in pkg.attachments if Path(p).suffix.lower() in VIDEO_EXTS)
    if pkg_has_novel_attr:
        eff_novel_count = int(getattr(pkg, "novel_count", 0) or 0)
    else:
        eff_novel_count = sum(1 for p in pkg.attachments if Path(p).suffix.lower() in NOVEL_EXTS)

    # Guard against saving a cover-only comic when every comment media item turned out corrupt
    has_any_content = (
        pkg.image_count > 0
        or pkg.attachment_count > 0
        or eff_video_count > 0
        or eff_novel_count > 0
        or len(pkg_media_files) > 0
    )
    if not has_any_content:
        for artifact in (pkg.cbz_path, pkg.pdf_path):
            if artifact and artifact.is_file():
                try:
                    artifact.unlink()
                except OSError:
                    pass
        if pkg.folder_path and pkg.folder_path.is_dir():
            shutil.rmtree(pkg.folder_path, ignore_errors=True)
        raise TdlError(
            "所有评论区图片或媒体均已损坏或无效，未生成有效内容（已阻止只保存开头封面图）。"
        )

    extra_attach = (
        sum(
            1
            for p in pkg.attachments
            if Path(p).suffix.lower() not in VIDEO_EXTS and Path(p).suffix.lower() not in NOVEL_EXTS
        )
        if pkg.attachments
        else (
            pkg.attachment_count
            if pkg_has_video_attr
            else max(0, pkg.attachment_count - eff_video_count - eff_novel_count)
        )
    )
    saved_item_count = pkg.cover_count + pkg.image_count + eff_video_count + eff_novel_count + extra_attach
    pkg_total_bytes = int(getattr(pkg, "total_bytes", 0) or 0)
    downloaded_bytes = max(0, (raw_total_bytes or pkg_total_bytes) - reused_bytes)
    saved_item_count = max(0, saved_item_count - len(opts.reuse_paths))
    content_type = _infer_content_type(
        image_count=pkg.image_count,
        video_count=eff_video_count,
        novel_count=eff_novel_count,
        archive_count=extra_attach,
        classification=classification,
    )

    incomplete_reason = ""
    if not quota_stopped and downloaded_pages < expected_pages:
        incomplete_reason = f"仅下载到 {downloaded_pages}/{expected_pages} 项，已保留成功文件，请重试。"
    return DownloadResult(
        package=pkg,
        incomplete_reason=incomplete_reason,
        title=pkg.title,
        caption=caption,
        channel=channel or link.chat,
        classification=classification,
        source_kind=source_kind,
        expected_pages=expected_images or expected_pages,
        downloaded_pages=len(pkg.image_members) if expected_images else (downloaded_pages or saved_item_count or pkg.image_count),
        engine_used=engine_used,
        target_parent_dir=target_parent_dir,
        video_count=eff_video_count,
        novel_count=eff_novel_count,
        downloaded_bytes=downloaded_bytes,
        content_type=content_type,
        media_mode=opts.media_mode or "all",
        quota_stopped=quota_stopped,
        quota_reason=quota_reason,
        saved_item_count=saved_item_count,
    )


def find_tdl_binary(project_root: Path) -> Path:
    local_bin = project_root / "bin" / "tdl.exe"
    if local_bin.exists():
        return local_bin
    in_path = shutil.which("tdl") or shutil.which("tdl.exe")
    if in_path:
        return Path(in_path)
    raise TdlError(r"未找到 tdl.exe。请在项目根目录运行 powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1，或使用免登录示例库。")


def get_tdl_data_dir() -> Path:
    return Path.home() / ".tdl" / "data"


# The default Bolt database is also created by unauthenticated commands (e.g., 65,536-byte empty Bolt DB).
# File metadata only invalidates a previous live result, never proves login.
_session_lock = threading.Lock()
_probe_lock = threading.Lock()
_session_cache: Optional[Tuple[Optional[Tuple[Path, int, int]], str, float, str, str, int]] = None
_probe_pending = False
_probe_generation = 0


def invalidate_tdl_session_cache() -> int:
    """Invalidate cached tdl login state and bump generation so stale in-flight probes cannot overwrite newer state."""
    global _session_cache, _probe_generation
    with _session_lock:
        _probe_generation += 1
        _session_cache = None
        return _probe_generation


def _tdl_storage_stamp() -> Optional[Tuple[Path, int, int]]:
    path = get_tdl_data_dir()
    if not path.is_file():
        path = path / "default"
    try:
        stat = path.stat()
        if path.is_file() and stat.st_size:
            return path, stat.st_mtime_ns, stat.st_size
    except OSError:
        pass
    return None


def _remember_session(proxy: str, state: str, *, detail: str = "", generation: Optional[int] = None) -> bool:
    """Persist probe state only if generation matches current (discards stale probe responses!)."""
    global _session_cache
    ttl_map = {
        "logged_in": 300,
        "logged_out": 120,
        "no_session": 60,
        "proxy_timeout": 20,
        "unknown": 30,
    }
    ttl = ttl_map.get(state, 30)
    with _session_lock:
        if generation is not None and generation != _probe_generation:
            return False
        _session_cache = (
            _tdl_storage_stamp(),
            normalize_proxy_url(proxy),
            time.monotonic() + ttl,
            state,
            detail,
            _probe_generation,
        )
        return True


def _cached_session_entry(proxy: str) -> Optional[Tuple[str, str]]:
    stamp = _tdl_storage_stamp()
    if stamp is None:
        return "logged_out", "本地未检测到 tdl 会话文件（no_session），请先扫码登录。"
    with _session_lock:
        if _session_cache:
            saved, route, expiry, state, detail, _gen = _session_cache
            if saved == stamp and route == normalize_proxy_url(proxy) and time.monotonic() < expiry:
                return state, detail
    return None


def _cached_session(proxy: str) -> Optional[str]:
    entry = _cached_session_entry(proxy)
    return entry[0] if entry else None


def tdl_login_status_detail(project_root: Path, proxy: str) -> Tuple[str, str]:
    """Return `(state, detail)` without blocking HTTP or probing once per tab.

    States (T10):
      - missing: tdl.exe binary not found
      - no_session: no ~/.tdl/data/default file yet
      - checking: session file exists (even 65,536-byte empty Bolt DB) and live probe is coalesced in background
      - logged_out: live probe explicitly rejected credentials
      - proxy_timeout: live probe timed out or proxy/network failed
      - unknown: live probe returned non-auth error
      - logged_in: live probe succeeded (code == 0)
    """
    global _probe_pending, _probe_generation
    try:
        find_tdl_binary(project_root)
    except TdlError as exc:
        return "missing", str(exc)
    entry = _cached_session_entry(proxy)
    if entry:
        return entry

    norm_proxy = normalize_proxy_url(proxy)
    with _session_lock:
        if not _probe_pending:
            _probe_pending = True
            gen = _probe_generation

            def check() -> None:
                global _probe_pending
                try:
                    if not _cached_session(norm_proxy):
                        verify_tdl_session(project_root, norm_proxy, expected_generation=gen)
                finally:
                    with _session_lock:
                        _probe_pending = False

            threading.Thread(target=check, daemon=True).start()
    return "checking", "正在验证 tdl 会话（未完成前不判定为已登录）..."


def tdl_login_state(project_root: Path, proxy: str) -> str:
    """Serve status polls without blocking HTTP or probing once per tab."""
    return tdl_login_status_detail(project_root, proxy)[0]


def is_tdl_probably_logged_in(project_root: Optional[Path] = None, proxy: Optional[str] = None) -> bool:
    """Synchronous compatibility helper. Only a successful tdl command proves login (65,536B empty DB never proves login)."""
    if proxy is None:
        with _session_lock:
            proxy = _session_cache[1] if _session_cache else ""
    state = _cached_session(proxy)
    if state:
        return state == "logged_in"
    return verify_tdl_session(project_root or Path(__file__).resolve().parent.parent, proxy)[0]


def require_tdl_session(proxy: str) -> None:
    # On a cold cache the actual export/list command is itself the live check.
    st = _cached_session(proxy)
    if st in ("logged_out", "no_session"):
        raise NotLoggedInError("尚未登录 Telegram，请先点击「扫码登录 Telegram」。")


def launch_tdl_login_terminal(project_root: Path, proxy: str, mode: str = "qr") -> None:
    """Open a Windows console window running `tdl login` for QR, phone-code, or desktop tdata import."""
    tdl = find_tdl_binary(project_root)
    norm_proxy = normalize_proxy_url(proxy)
    norm_mode = (mode or "qr").strip().lower()
    if norm_mode not in ("qr", "code", "desktop"):
        norm_mode = "qr"

    cmd = [str(tdl), "login", "-T", norm_mode]
    if norm_proxy:
        cmd.extend(["--proxy", norm_proxy])
    subprocess.Popen(
        cmd, cwd=str(project_root), creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )


def _is_auth_error(output: str) -> bool:
    low = output.lower()
    return any(err in low for err in (
        "not logged in", "auth_key_unregistered", "auth key unregistered", "login first", "unauthorized",
        "session_revoked", "session_expired", "auth_key_invalid", "run tdl login",
    ))


def _run_tdl(
    tdl: Path,
    args: List[str],
    *,
    proxy: str,
    cwd: Path,
    log: Optional[Callable[[str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    echo_output: bool = True,
    timeout: Optional[float] = None,
) -> Tuple[int, str]:
    if cancel_event and cancel_event.is_set():
        raise TdlError("任务已被用户取消。")
    full_cmd = [str(tdl), *args, "--disable-progress-ps"]
    norm_proxy = normalize_proxy_url(proxy)
    if norm_proxy:
        full_cmd.extend(["--proxy", norm_proxy])

    env = os.environ.copy()
    env["NO_COLOR"] = "1"
    env["CLICOLOR"] = "0"

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        full_cmd,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        creationflags=creation_flags,
    )

    # chat ls is parsed in full. Downloads only use the diagnostic tail.
    lines = deque(maxlen=256 if args and args[0] == "dl" else None)
    signals: Dict[str, str] = {}
    finished = threading.Event()
    timed_out = threading.Event()

    def _watcher() -> None:
        deadline = time.monotonic() + timeout if timeout else None
        while not finished.wait(0.1):
            if deadline and time.monotonic() >= deadline:
                timed_out.set()
            if timed_out.is_set() or (cancel_event and cancel_event.is_set()):
                try:
                    proc.terminate()
                except OSError:
                    pass
                break

    if cancel_event is not None or timeout:
        threading.Thread(target=_watcher, daemon=True).start()

    assert proc.stdout is not None
    try:
        with proc.stdout:
            for raw_line in proc.stdout:
                clean = strip_ansi(raw_line).strip()
                if not clean:
                    continue
                lines.append(clean)
                if lines.maxlen:
                    for check in (_is_auth_error, _is_private_discussion_error, _is_takeout_delay_error):
                        if check.__name__ not in signals and check(clean):
                            signals[check.__name__] = clean
                if echo_output and log:
                    if clean.startswith("WARN: Export only generates minimal JSON") or clean.startswith(
                        "Occasional suspensions are due to Telegram"
                    ):
                        continue
                    log(f"[tdl] {clean}")
        code = proc.wait()
    finally:
        finished.set()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if timed_out.is_set():
        raise TdlError("连接 Telegram 超时，请检查代理或稍后重试。")
    if cancel_event and cancel_event.is_set():
        raise TdlError("任务已被用户取消。")

    combined = "\n".join(lines)
    if code != 0:
        # Retain the first diagnostic of each kind even if progress displaced it.
        if signals:
            combined = "\n".join([*(s for s in signals.values() if s not in lines), combined])
        if _is_auth_error(combined):
            _remember_session(proxy, "logged_out")
            raise NotLoggedInError("尚未登录 Telegram，请先点击「扫码登录 Telegram」。")
    elif args and args[0] in ("chat", "dl"):
        _remember_session(proxy, "logged_in")
    return code, combined


def _measure_live_dir(raw_dir: Path) -> Tuple[int, int]:
    """Non-destructive snapshot of `(total_bytes_including_tmp, completed_file_count)` in raw_dir."""
    if not raw_dir.exists():
        return 0, 0
    total_bytes = 0
    seen_ids: Set[int] = set()
    other_count = 0
    # DirEntry reuses the size from FindFirstFile on Windows. Never follow
    # symlinks/junctions, and tolerate renames between scan and stat.
    pending = [raw_dir]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.name.startswith(".") or entry.is_symlink():
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:
                                pending.append(entry.path)
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        sz = entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
                    if sz <= 0:
                        continue
                    total_bytes += sz
                    if entry.name.lower().endswith(".tmp"):
                        continue
                    match = MSG_ID_FILE_RE.match(entry.name)
                    if match:
                        seen_ids.add(int(match.group(1)))
                    else:
                        other_count += 1
        except OSError:
            continue
    return total_bytes, len(seen_ids) + other_count


def _count_live_downloaded_files(raw_dir: Path) -> int:
    """Non-destructive snapshot count of completed non-0-byte files in raw_dir."""
    return _measure_live_dir(raw_dir)[1]


def _clean_and_collect_downloaded_ids(
    raw_dir: Path,
    *,
    log: Optional[Callable[[str], None]] = None,
    image_checks: Optional[ImageChecks] = None,
    expected_sizes: Optional[Dict[int, int]] = None,
) -> Tuple[Set[int], List[Path], int]:
    """Remove .tmp, 0-byte, and corrupt/truncated image files; return `(downloaded_ids, valid_files, removed_count)`."""
    downloaded_ids: Set[int] = set()
    valid_files: List[Path] = []
    removed_count = 0

    if not raw_dir.exists():
        return downloaded_ids, valid_files, removed_count

    checks = image_checks or ImageChecks()
    for p in list(raw_dir.rglob("*")):
        if not p.is_file():
            continue
        if p.name.startswith("."):
            continue
        if p.name.lower().endswith(".tmp"):
            try:
                p.unlink()
                removed_count += 1
            except OSError:
                pass
            continue

        try:
            size = p.stat().st_size
        except OSError:
            continue

        if size <= 0:
            try:
                p.unlink()
                removed_count += 1
                if log:
                    log(f"清理 0 字节残缺文件（将自动补漏重试）：{p.name}")
            except OSError:
                pass
            continue

        ext = p.suffix.lower()
        m = MSG_ID_FILE_RE.match(p.name)
        if ext in NON_IMAGE_MEDIA_EXTS and m and expected_sizes:
            expected = expected_sizes.get(int(m.group(1)), 0)
            if size < expected:
                # The packager enumerates the directory again. Fail closed if removal fails.
                p.unlink()
                removed_count += 1
                if log:
                    log(f"清理未写完的媒体（{size}/{expected} 字节），将按消息补漏：{p.name}")
                continue
        if ext not in NON_IMAGE_MEDIA_EXTS:
            ok, _norm_ext, _, reason = checks.inspect(p)
            if not ok:
                try:
                    p.unlink()
                    removed_count += 1
                    if log:
                        log(f"清理损坏图片（将自动补漏重试）：{p.name} ({reason})")
                except OSError:
                    pass
                continue

        valid_files.append(p)
        if m:
            downloaded_ids.add(int(m.group(1)))

    return downloaded_ids, valid_files, removed_count


def _run_tdl_dl_with_watcher(
    tdl: Path,
    args: List[str],
    *,
    raw_comments_dir: Path,
    expected_total: int,
    proxy: str,
    cwd: Path,
    log: Callable[[str], None],
    on_progress: Callable[[str, int], None],
    on_page_progress: Optional[Callable[[int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    stage_prefix: str = "正在下载评论区漫画",
    unit_label: str = "页",
    on_quota_tick: Optional[Callable[[int, int], Optional[str]]] = None,
    quota_stop_out: Optional[List[str]] = None,
    on_speed_tick: Optional[Callable[[float, Optional[int], int], None]] = None,
    speed_tracker: Optional[SpeedEtaTracker] = None,
    expected_total_bytes: Optional[int] = None,
    byte_limited: bool = False,
) -> Tuple[int, str]:
    """Watch the batch more closely when it could exhaust the remaining byte budget."""
    poll_interval = min(0.1, WATCHER_POLL_INTERVAL) if byte_limited else WATCHER_POLL_INTERVAL
    if cancel_event and cancel_event.is_set():
        raise TdlError("任务已被用户取消。")
    stop_event = threading.Event()
    quota_stop_event = threading.Event()
    stop_proc_event = threading.Event()
    last_reported = [-1]
    tracker: Optional[SpeedEtaTracker] = (
        speed_tracker
        if speed_tracker is not None
        else (
            SpeedEtaTracker(
                expected_total_bytes=expected_total_bytes,
                expected_total_items=expected_total,
            )
            if on_speed_tick is not None
            else None
        )
    )

    def _emit(done: int) -> None:
        if done == last_reported[0]:
            return
        last_reported[0] = done
        clamped = min(done, expected_total) if expected_total > 0 else done
        pct = 45 + int(37 * clamped / max(expected_total, 1))
        pct = max(45, min(82, pct))
        on_progress(f"{stage_prefix} ({clamped}/{expected_total} {unit_label})", pct)
        if on_page_progress:
            on_page_progress(clamped, expected_total)

    def _emit_speed(live_bytes: int, done: int) -> None:
        if on_speed_tick is None or tracker is None:
            return
        try:
            speed_bps, eta_sec, cur_bytes = tracker.update(
                live_bytes,
                done,
                expected_total_bytes=expected_total_bytes,
                expected_total_items=expected_total,
            )
            on_speed_tick(speed_bps, eta_sec, cur_bytes)
        except Exception:
            pass

    def _check_quota(live_bytes: int, done: int) -> bool:
        if on_quota_tick is None or quota_stop_event.is_set():
            return quota_stop_event.is_set()
        try:
            stop_reason = on_quota_tick(live_bytes, done)
        except Exception:
            stop_reason = None
        if stop_reason:
            if quota_stop_out is not None and not quota_stop_out:
                quota_stop_out.append(stop_reason)
            quota_stop_event.set()
            stop_proc_event.set()
            return True
        return False

    def _poll_loop() -> None:
        next_scan = time.monotonic() + poll_interval
        sleep_step = min(0.05, poll_interval)
        while not stop_event.is_set():
            if cancel_event and cancel_event.is_set():
                stop_proc_event.set()
                break
            now = time.monotonic()
            if now >= next_scan:
                live_bytes, done = _measure_live_dir(raw_comments_dir)
                _emit(done)
                _emit_speed(live_bytes, done)
                if _check_quota(live_bytes, done):
                    break
                next_scan = now + poll_interval
            stop_event.wait(sleep_step)

    init_bytes, init_done = _measure_live_dir(raw_comments_dir)
    _emit(init_done)
    _emit_speed(init_bytes, init_done)
    _check_quota(init_bytes, init_done)

    if quota_stop_event.is_set():
        return 0, "[quota_stopped]"

    poll_thread = threading.Thread(target=_poll_loop, daemon=True)
    poll_thread.start()
    try:
        return _run_tdl(
            tdl,
            args,
            proxy=proxy,
            cwd=cwd,
            log=log,
            cancel_event=stop_proc_event,
        )
    except TdlError:
        if quota_stop_event.is_set() and not (cancel_event and cancel_event.is_set()):
            return 0, "[quota_stopped]"
        raise
    finally:
        stop_event.set()
        poll_thread.join(timeout=1.5)
        final_bytes, final_done = _measure_live_dir(raw_comments_dir)
        _emit(final_done)
        _emit_speed(final_bytes, final_done)
        _check_quota(final_bytes, final_done)


def _build_tdl_dl_args(
    json_path: Path,
    out_dir: Path,
    *,
    threads: int,
    limit: int,
    pool_size: int = 8,
    delay_ms: int = 150,
    skip_same: bool = False,
    restart: bool = True,
    use_takeout: bool = False,
) -> List[str]:
    args: List[str] = [
        "dl",
        "-f",
        str(json_path),
        "-d",
        str(out_dir),
        "--template",
        "{{ .MessageID }}_{{ filenamify .FileName }}",
        "--rewrite-ext",
    ]
    if skip_same:
        args.append("--skip-same")
    if restart:
        args.append("--restart")
    args.extend(
        [
            "-t",
            str(max(1, min(16, int(threads)))),
            "-l",
            str(max(1, min(16, int(limit)))),
            "--pool",
            str(max(1, min(32, int(pool_size)))),
            "--reconnect-timeout",
            "2m",
        ]
    )
    if delay_ms > 0:
        args.extend(["--delay", f"{int(delay_ms)}ms"])
    if use_takeout:
        args.append("--takeout")
    return args


def _build_tdl_url_dl_args(
    urls: Sequence[str],
    out_dir: Path,
    *,
    threads: int,
    limit: int,
    pool_size: int = 8,
    delay_ms: int = 150,
    skip_same: bool = True,
    restart: bool = False,
    use_takeout: bool = False,
) -> List[str]:
    """Build `tdl dl -u ...` args for comment-jump URL penetration (never passes `--group`)."""
    args: List[str] = ["dl"]
    for u in urls:
        args.extend(["-u", str(u)])
    args.extend(
        [
            "-d",
            str(out_dir),
            "--template",
            "{{ .MessageID }}_{{ filenamify .FileName }}",
            "--rewrite-ext",
        ]
    )
    if skip_same:
        args.append("--skip-same")
    if restart:
        args.append("--restart")
    args.extend(
        [
            "-t",
            str(max(1, min(16, int(threads)))),
            "-l",
            str(max(1, min(16, int(limit)))),
            "--pool",
            str(max(1, min(32, int(pool_size)))),
            "--reconnect-timeout",
            "2m",
        ]
    )
    if delay_ms > 0:
        args.extend(["--delay", f"{int(delay_ms)}ms"])
    if use_takeout:
        args.append("--takeout")
    return args


def _cancellable_sleep(seconds: float, cancel_event: Optional[threading.Event]) -> None:
    if seconds <= 0:
        return
    if cancel_event is None:
        time.sleep(seconds)
        return
    deadline = time.monotonic() + seconds
    while True:
        if cancel_event.is_set():
            raise TdlError("任务已被用户取消。")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        cancel_event.wait(min(0.2, remaining))


def verify_tdl_session(
    project_root: Path,
    proxy: str,
    *,
    force: bool = False,
    expected_generation: Optional[int] = None,
) -> Tuple[bool, str]:
    """Force a bounded live check, distinguishing missing / no_session / logged_out / proxy_timeout / logged_in."""
    if force:
        expected_generation = invalidate_tdl_session_cache()
    with _probe_lock:
        if expected_generation is None:
            with _session_lock:
                expected_generation = _probe_generation
        try:
            tdl = find_tdl_binary(project_root)
        except TdlError as exc:
            return False, str(exc)
        if _tdl_storage_stamp() is None:
            _remember_session(proxy, "logged_out", detail="尚未登录（本地未检测到 tdl 会话文件）", generation=expected_generation)
            return False, "尚未登录（本地未检测到 tdl 登录凭证）"
        try:
            tmp_dir = Path(tempfile.mkdtemp(prefix="tdl_check_"))
            try:
                code, out = _run_tdl(
                    tdl, ["chat", "ls", "-f", "false"], proxy=proxy,
                    cwd=tmp_dir, echo_output=False, timeout=15,
                )
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            low_out = (out or "").lower()
            if code == 0:
                state, msg = "logged_in", "已登录且可正常连接 Telegram"
            elif _is_auth_error(out):
                state, msg = "logged_out", "tdl 会话未登录或已失效，请重新扫码登录。"
            elif any(tok in low_out for tok in ("timeout", "timed out", "deadline", "i/o timeout")):
                state, msg = "proxy_timeout", f"代理或网络连接超时，暂无法核验登录态：{out[:180]}"
            else:
                state, msg = "unknown", f"连接检查失败：{out[:200]}"
        except NotLoggedInError as exc:
            state, msg = "logged_out", str(exc)
        except Exception as exc:
            exc_low = str(exc).lower()
            if "timeout" in exc_low or "超时" in exc_low:
                state, msg = "proxy_timeout", f"代理连接超时：{exc}"
            else:
                state, msg = "unknown", f"检查失败：{exc}"
        _remember_session(proxy, state, detail=msg, generation=expected_generation)
        return state == "logged_in", msg

def _sync_peer_cache(
    tdl: Path,
    proxy: str,
    cwd: Path,
    log: Callable[[str], None],
    cancel_event: Optional[threading.Event],
) -> None:
    log("正在同步频道/群组列表缓存（用于识别私有频道链接）...")
    _run_tdl(
        tdl,
        ["chat", "ls", "-f", "false"],
        proxy=proxy,
        cwd=cwd,
        log=log,
        cancel_event=cancel_event,
        echo_output=False,
    )


def _is_peer_resolve_error(output: str) -> bool:
    low = (output or "").lower()
    return (
        "failed to get peer" in low
        or "failed to get result from" in low
        or "channel_invalid" in low
        or "peer_id_invalid" in low
    )


def _is_private_discussion_error(output: str) -> bool:
    low = (output or "").lower()
    return (
        "channel_private" in low
        or "chat_restricted" in low
        or "failed to get result from" in low
        or "input peer" in low
    )


def _is_takeout_delay_error(output: str) -> bool:
    low = (output or "").lower()
    return "takeout_init_delay" in low or "takeout" in low and "delay" in low


def _load_json(path: Path) -> dict:
    if not path.exists() or path.stat().st_size == 0:
        return {}
    return json.loads(path.read_text(encoding="utf-8", errors="replace"))


def _merge_unique_urls(*url_lists: Sequence[str]) -> List[str]:
    merged: List[str] = []
    seen: Set[str] = set()
    for lst in url_lists:
        for u in lst:
            key = u.lower()
            if key not in seen:
                seen.add(key)
                merged.append(u)
    return merged


def _build_main_post_payload_entries(
    cover_info: CoverInfo,
    opts: DownloadOptions,
) -> Tuple[List[Dict[str, Any]], int, int, int]:
    """Collect direct video/novel/archive entries from the main post (never opening cover photos)."""
    entries: List[Tuple[int, str, Dict[str, Any]]] = []
    if media_kind_allowed("video", media_mode=opts.media_mode, include_archives=opts.include_archives):
        for mid in cover_info.cover_video_ids:
            fname = cover_info.cover_file_names.get(mid) or f"video_{mid}.mp4"
            entries.append((mid, "video", {"id": mid, "type": "message", "file": fname}))
    if media_kind_allowed("novel", media_mode=opts.media_mode, include_archives=opts.include_archives):
        for mid in cover_info.cover_novel_ids:
            fname = cover_info.cover_file_names.get(mid) or f"novel_{mid}.txt"
            entries.append((mid, "novel", {"id": mid, "type": "message", "file": fname}))
    if media_kind_allowed("archive", media_mode=opts.media_mode, include_archives=opts.include_archives):
        for mid in cover_info.cover_archive_ids:
            fname = cover_info.cover_file_names.get(mid) or f"file_{mid}.zip"
            entries.append((mid, "archive", {"id": mid, "type": "message", "file": fname}))

    entries.sort(key=lambda item: item[0])
    msgs = [item[2] for item in entries]
    v_cnt = sum(1 for _, k, _ in entries if k == "video")
    n_cnt = sum(1 for _, k, _ in entries if k == "novel")
    a_cnt = sum(1 for _, k, _ in entries if k == "archive")
    return msgs, v_cnt, n_cnt, a_cnt


def _count_minimal_msg_kinds(messages: Sequence[Dict[str, Any]]) -> Tuple[int, int, int, int]:
    img = vid = nov = arc = 0
    for m in messages:
        k = classify_media_message(m)
        if k == "video":
            vid += 1
        elif k == "novel":
            nov += 1
        elif k == "archive":
            arc += 1
        else:
            img += 1
    return img, vid, nov, arc


def _media_stage_labels(
    image_count: int,
    video_count: int,
    novel_count: int,
    archive_count: int,
    *,
    is_main_post: bool = False,
) -> Tuple[str, str]:
    if video_count > 0 and image_count == 0 and novel_count == 0:
        return ("正在下载主贴视频/动漫" if is_main_post else "正在下载视频/动漫"), "个"
    if novel_count > 0 and image_count == 0 and video_count == 0:
        return ("正在下载主贴小说/电子书" if is_main_post else "正在下载小说/电子书"), "本"
    if video_count > 0 or novel_count > 0 or (archive_count > 0 and image_count == 0):
        return ("正在下载主贴媒体文件" if is_main_post else "正在下载评论区媒体"), "项"
    return "正在下载评论区漫画", "页"


_TELETYPE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?teletype\.in/[^\s<>\"'\]\)）】，。；：！？]+",
    re.IGNORECASE,
)
_ARTICLE_TRAILING_PUNCT = ".,;:!?，。；：！？)）]】'\""


def _is_saved_direct_link(link: ParsedLink) -> bool:
    """Return True if `link` targets a direct Saved Messages item (`tg://saved/<msg_id>`)."""
    if bool(getattr(link, "is_saved_direct", False)):
        return True
    raw = str(getattr(link, "raw_url", "") or "").strip().lower()
    if raw.startswith("tg://saved/"):
        return True
    return False


def _ci_get(obj: Any, *keys: str, default: Any = None) -> Any:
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


def _extract_raw_doc_size(raw_msg: Optional[Dict[str, Any]]) -> int:
    """Extract Document.Size in bytes from a raw exported tdl message dict (0 if unavailable)."""
    if not isinstance(raw_msg, dict):
        return 0
    raw = raw_msg.get("raw")
    if not isinstance(raw, dict):
        return 0
    media = _ci_get(raw, "Media", "media")
    if not isinstance(media, dict):
        return 0
    doc = _ci_get(media, "Document", "document")
    if not isinstance(doc, dict):
        return 0
    val = _ci_get(doc, "Size", "size", default=0)
    try:
        return max(0, int(val or 0))
    except (TypeError, ValueError):
        return 0


def _extract_inline_button_urls_from_raw_msg(msg: Dict[str, Any]) -> List[str]:
    """Defensive inline-keyboard URL extractor for raw tdl message dicts."""
    found: List[str] = []
    seen: Set[str] = set()
    if not isinstance(msg, dict):
        return found
    raw = msg.get("raw")
    if not isinstance(raw, dict):
        return found
    markup = _ci_get(raw, "ReplyMarkup", "reply_markup")
    if not isinstance(markup, dict):
        return found
    rows = _ci_get(markup, "Rows", "rows", default=[]) or []
    if not isinstance(rows, list):
        return found
    for row in rows:
        if not isinstance(row, dict):
            continue
        buttons = _ci_get(row, "Buttons", "buttons", default=[]) or []
        if not isinstance(buttons, list):
            continue
        for btn in buttons:
            if not isinstance(btn, dict):
                continue
            url = _ci_get(btn, "URL", "url", default="")
            if isinstance(url, str):
                u = url.strip()
                if u and u.lower() not in seen:
                    seen.add(u.lower())
                    found.append(u)
    return found


def _filter_article_urls(urls: Sequence[str]) -> List[str]:
    """Filter URLs to unique `telegra.ph`, `graph.org`, and `teletype.in` article links."""
    found: List[str] = []
    seen: Set[str] = set()

    def _add(u: str) -> None:
        key = u.lower()
        if key not in seen:
            seen.add(key)
            found.append(u)

    for raw_u in urls:
        if not isinstance(raw_u, str) or not raw_u.strip():
            continue
        for u in extract_telegraph_urls(raw_u):
            _add(u)
        for m in _TELETYPE_URL_RE.finditer(raw_u):
            cand = m.group(0).rstrip(_ARTICLE_TRAILING_PUNCT)
            if not re.match(r"^https?://", cand, re.IGNORECASE):
                cand = "https://" + cand
            parsed = urllib.parse.urlparse(cand)
            host = (parsed.hostname or "").lower()
            if host.startswith("www."):
                host = host[4:]
            path = (parsed.path or "").strip("/")
            if host == "teletype.in" and path and not path.lower().startswith(("api/", "static/", "assets/")):
                _add(f"https://teletype.in/{path}")
    return found


def _partition_download_batches(
    messages: Sequence[Dict[str, Any]],
    raw_by_id: Optional[Dict[int, Dict[str, Any]]] = None,
    *,
    large_size_threshold: int = LARGE_MEDIA_SIZE_THRESHOLD,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Split messages into `(small_msgs, large_msgs)` for smart split-batch concurrency.

    A message is routed to `large_msgs` when its classified media kind is `"video"` or
    `"archive"`, OR when its raw `Document.Size >= large_size_threshold` (default 5 MB).
    """
    small_msgs: List[Dict[str, Any]] = []
    large_msgs: List[Dict[str, Any]] = []
    raw_map = raw_by_id or {}

    for msg in messages:
        mid = int(msg["id"])
        raw_msg = raw_map.get(mid)
        kind = classify_media_message(raw_msg if raw_msg is not None else msg)
        doc_size = _extract_raw_doc_size(raw_msg if raw_msg is not None else msg)
        if kind in ("video", "archive") or doc_size >= large_size_threshold:
            large_msgs.append(msg)
        else:
            small_msgs.append(msg)
    return small_msgs, large_msgs


def _estimate_batch_expected_bytes(
    messages: Sequence[Dict[str, Any]],
    raw_by_id: Optional[Dict[int, Dict[str, Any]]] = None,
) -> Optional[int]:
    """Return total expected bytes when every message in `messages` has a known Document.Size."""
    if not messages or not raw_by_id:
        return None
    total = 0
    for msg in messages:
        sz = _extract_raw_doc_size(raw_by_id.get(int(msg["id"])))
        if sz <= 0:
            return None
        total += sz
    return total if total > 0 else None


def download_comic_with_tdl(
    *,
    project_root: Path,
    link: ParsedLink,
    opts: DownloadOptions,
    log: Callable[[str], None],
    on_progress: Callable[[str, int], None],
    on_page_progress: Optional[Callable[[int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    on_quota_tick: Optional[Callable[[int, int], Optional[str]]] = None,
    quota_guard: Optional[QuotaGuard] = None,
    on_speed_tick: Optional[Callable[[float, Optional[int], int], None]] = None,
) -> DownloadResult:
    """Download comics, videos/anime, or novels from a Telegram channel post or Saved Messages using tdl."""
    tdl = find_tdl_binary(project_root)

    require_tdl_session(opts.proxy)

    eff_guard: Optional[QuotaGuard] = quota_guard
    if eff_guard is None and (opts.max_download_gb > 0 or opts.max_download_files > 0):
        eff_guard = QuotaGuard.from_options(opts)
    if eff_guard is not None and getattr(opts, "unknown_size_policy", ""):
        eff_guard.set_unknown_size_policy(opts.unknown_size_policy)

    is_saved_direct = _is_saved_direct_link(link)
    locked_manifest = opts.locked_manifest if isinstance(opts.locked_manifest, dict) else None

    work_dir = download_workspace(opts.output_dir)
    try:
        cover_json_path = work_dir / "cover_raw.json"
        lo_id = max(1, link.post_id - 10)
        hi_id = link.post_id + 10

        cover_data: Dict[str, Any] = {}
        cover_raw_by_id: Dict[int, Dict[str, Any]] = {}
        comments_raw_by_id: Dict[int, Dict[str, Any]] = {}
        active_raw_by_id: Dict[int, Dict[str, Any]] = {}
        allow_telegraph = opts.media_mode in ("all", "comic")
        filtered = filter_comment_messages({})
        use_main_post_payload = False
        download_chat_id = 0
        download_messages: List[Dict[str, Any]] = []
        batch_image_count = 0
        batch_video_count = 0
        batch_novel_count = 0
        batch_archive_count = 0
        telegraph_urls: List[str] = []
        last_err_out = ""
        fallback_title = f"saved_{link.post_id}" if is_saved_direct else f"{link.chat}_{link.post_id}"
        used_anchor_id: int = int(link.post_id)
        locked_cover_ids: Optional[List[int]] = None
        locked_items_by_mid: Dict[int, Dict[str, Any]] = {}
        locked_extra_chat_batches: List[Tuple[int, List[Dict[str, Any]]]] = []
        locked_explicit_tgph: bool = False
        scope_used = str(opts.scope or "")
        manifest_hash_used = str(opts.manifest_hash or "")

        if locked_manifest is not None:
            # Safety Guard #7: Execute strictly against user-confirmed immutable manifest snapshot!
            locked_items = [x for x in (locked_manifest.get("items") or []) if isinstance(x, dict)]
            if not locked_items:
                raise TdlError("锁定清单为空，未执行下载。")
            scope_used = str(locked_manifest.get("scope") or scope_used or "custom_files")
            manifest_hash_used = str(locked_manifest.get("manifest_hash") or manifest_hash_used)
            used_anchor_id = int(locked_manifest.get("anchor_post_id") or link.post_id)
            src_cid = int(locked_manifest.get("source_chat_id") or 0)
            disc_cid = int(locked_manifest.get("discussion_chat_id") or 0)
            raw_title = (
                opts.custom_title.strip()
                or str(locked_manifest.get("title") or "").strip()
                or fallback_title
            )
            cover_info = CoverInfo(
                title=raw_title,
                reply_anchor_ids=[used_anchor_id],
                cover_media_ids=[],
                chat_id=src_cid or None,
                caption=str(locked_manifest.get("caption") or ""),
                channel_title=str(locked_manifest.get("channel_title") or link.chat),
            )
            locked_comment = [x for x in locked_items if str(x.get("origin") or "") == "comment" and int(x.get("msg_id") or 0) > 0]
            locked_main = [x for x in locked_items if str(x.get("origin") or "") == "main_post" and int(x.get("msg_id") or 0) > 0]
            locked_tgph = [str(x.get("url") or "").strip() for x in locked_items if str(x.get("origin") or "") == "telegraph" and str(x.get("url") or "").strip()]
            telegraph_urls = list(dict.fromkeys(locked_tgph))
            locked_explicit_tgph = bool(telegraph_urls)

            on_progress(f"按锁定清单准备下载（共 {len(locked_items)} 项，清单校验 {manifest_hash_used[:8]}）", 20)
            log(
                f"[清单锁定] 严格执行已确认快照 #{manifest_hash_used[:8]}："
                f"主帖 {len(locked_main)} 项 / 评论区 {len(locked_comment)} 项 / 外链 {len(telegraph_urls)} 个"
                "（不会自动抓取新增评论）"
            )

            # T06: Separate true main-post covers (image only when comment payload exists) from main-post videos/novels/archives!
            locked_main_covers = [
                x for x in locked_main
                if str(x.get("kind") or "image") == "image" and (bool(x.get("is_cover")) or bool(locked_comment))
            ]
            locked_main_non_covers = [x for x in locked_main if x not in locked_main_covers]

            if locked_comment:
                # Group comments by their actual source_chat_id so cross-group same-msg-id items never collide!
                by_src_chat: Dict[int, List[Dict[str, Any]]] = {}
                for it in locked_comment:
                    cid_it = int(it.get("source_chat_id") or disc_cid or src_cid or 0)
                    by_src_chat.setdefault(cid_it, []).append(it)
                ordered_chats = sorted(by_src_chat.keys(), key=lambda c: (0 if c == disc_cid else 1, c))
                primary_cid = ordered_chats[0]
                download_chat_id = primary_cid
                for idx_c, cid_grp in enumerate(ordered_chats):
                    grp_entries: List[Dict[str, Any]] = []
                    for it in sorted(by_src_chat[cid_grp], key=lambda x: int(x["msg_id"])):
                        mid = int(it["msg_id"])
                        fname = str(it.get("filename") or f"item_{mid}.jpg")
                        entry_m = {"id": mid, "type": "message", "file": fname}
                        grp_entries.append(entry_m)
                        locked_items_by_mid[mid] = it
                        active_raw_by_id[mid] = {
                            "id": mid,
                            "file": fname,
                            "raw": {"Media": {"Document": {"Size": int(it.get("size_bytes") or 0)}}},
                        }
                        k = str(it.get("kind") or "image")
                        if k == "video":
                            batch_video_count += 1
                        elif k == "novel":
                            batch_novel_count += 1
                        elif k == "archive":
                            batch_archive_count += 1
                        else:
                            batch_image_count += 1
                    if idx_c == 0:
                        download_messages.extend(grp_entries)
                    else:
                        locked_extra_chat_batches.append((cid_grp, grp_entries))
                # T06: Main-post non-image payloads (MP4/PDF/EPUB/TXT) MUST ALSO be dispatched as their own batch!
                if locked_main_non_covers and src_cid:
                    mp_entries: List[Dict[str, Any]] = []
                    for it in sorted(locked_main_non_covers, key=lambda x: int(x["msg_id"])):
                        mid = int(it["msg_id"])
                        fname = str(it.get("filename") or f"item_{mid}.bin")
                        mp_entries.append({"id": mid, "type": "message", "file": fname})
                        locked_items_by_mid[mid] = it
                        k = str(it.get("kind") or "other")
                        if k == "video":
                            batch_video_count += 1
                        elif k == "novel":
                            batch_novel_count += 1
                        elif k == "archive":
                            batch_archive_count += 1
                    locked_extra_chat_batches.append((src_cid, mp_entries))
                locked_cover_ids = [int(x["msg_id"]) for x in locked_main_covers]
                cover_info.cover_media_ids = list(locked_cover_ids)
                for it in locked_main_covers:
                    locked_items_by_mid[int(it["msg_id"])] = it
            elif locked_main:
                use_main_post_payload = True
                download_chat_id = src_cid or int(locked_main[0].get("source_chat_id") or 0)
                locked_cover_ids = []
                for it in sorted(locked_main, key=lambda x: int(x["msg_id"])):
                    mid = int(it["msg_id"])
                    fname = str(it.get("filename") or f"item_{mid}.jpg")
                    download_messages.append({"id": mid, "type": "message", "file": fname})
                    locked_items_by_mid[mid] = it
                    active_raw_by_id[mid] = {
                        "id": mid,
                        "file": fname,
                        "raw": {"Media": {"Document": {"Size": int(it.get("size_bytes") or 0)}}},
                    }
                    k = str(it.get("kind") or "image")
                    if k == "video":
                        batch_video_count += 1
                    elif k == "novel":
                        batch_novel_count += 1
                    elif k == "archive":
                        batch_archive_count += 1
                    else:
                        batch_image_count += 1
            else:
                locked_cover_ids = []

            if download_messages and not download_chat_id:
                raise TdlError("锁定清单缺少会话 ID，请重新在线解析后再下载。")

        elif is_saved_direct:
            on_progress("读取收藏夹 (Saved Messages) 媒体信息", 10)
            log(f"开始处理收藏夹直存媒体：tg://saved/{link.post_id} (消息ID={link.post_id}, 媒体模式={opts.media_mode})")

            # OMIT `-c` so `tdl chat export` targets Saved Messages directly!
            saved_export_args = [
                "chat",
                "export",
                "-T",
                "id",
                "-i",
                f"{lo_id},{hi_id}",
                "--all",
                "--with-content",
                "--raw",
                "-o",
                str(cover_json_path),
            ]
            code, out = _run_tdl(
                tdl,
                saved_export_args,
                proxy=opts.proxy,
                cwd=work_dir,
                log=log,
                cancel_event=cancel_event,
            )
            if code != 0 or not cover_json_path.exists():
                raise TdlError(f"无法读取收藏夹消息 #{link.post_id}：{out[-300:] or '导出失败'}")

            cover_data = _load_json(cover_json_path)
            saved_msgs = [
                m for m in (cover_data.get("messages") or [])
                if isinstance(m, dict) and isinstance(m.get("id"), int)
            ]
            by_id = {int(m["id"]): m for m in saved_msgs}
            target_msg = by_id.get(link.post_id)
            if target_msg is None:
                raise TdlError(f"在收藏夹中未找到消息 #{link.post_id}，可能已被删除。")

            target_raw = target_msg.get("raw") if isinstance(target_msg.get("raw"), dict) else {}
            grouped_id = _ci_get(target_raw, "GroupedID", "grouped_id", default=0) or 0
            if grouped_id:
                group_msgs = [
                    m for m in saved_msgs
                    if isinstance(m.get("raw"), dict)
                    and (_ci_get(m["raw"], "GroupedID", "grouped_id", default=0) == grouped_id)
                ]
                if not any(int(m["id"]) == link.post_id for m in group_msgs):
                    group_msgs.append(target_msg)
            else:
                group_msgs = [target_msg]
            group_msgs.sort(key=lambda m: int(m["id"]))

            cover_info = extract_cover_info(cover_data, link.post_id, fallback_title)
            raw_title = opts.custom_title.strip() or cover_info.title
            log(f"已识别收藏夹内容：《{raw_title}》（同组消息 {len(group_msgs)} 条）")

            self_chat_id = cover_info.chat_id or int(cover_data.get("id") or 0)
            if not self_chat_id:
                peer_id = _ci_get(target_raw, "PeerID", "peer_id")
                if isinstance(peer_id, dict):
                    self_chat_id = int(_ci_get(peer_id, "UserID", "user_id", default=0) or 0)
            download_chat_id = self_chat_id

            saved_btn_urls = list(getattr(cover_info, "inline_button_urls", []) or [])
            for m in group_msgs:
                mid = int(m["id"])
                active_raw_by_id[mid] = m
                if not saved_btn_urls:
                    saved_btn_urls = _merge_unique_urls(saved_btn_urls, _extract_inline_button_urls_from_raw_msg(m))
                kind = classify_media_message(m)
                if media_kind_allowed(
                    kind,
                    media_mode=opts.media_mode,
                    include_archives=opts.include_archives,
                    only_images_and_comics=opts.only_images_and_comics,
                ):
                    fname = cover_info.cover_file_names.get(mid) or str(m.get("file") or "").strip()
                    if not fname:
                        default_ext = {"video": ".mp4", "novel": ".txt", "archive": ".zip"}.get(kind, ".jpg")
                        fname = f"saved_{mid}{default_ext}"
                    entry: Dict[str, Any] = {
                        "id": mid,
                        "type": m.get("type") or "message",
                        "file": fname,
                    }
                    if m.get("date"):
                        entry["date"] = m["date"]
                    download_messages.append(entry)
                    if kind == "video":
                        batch_video_count += 1
                    elif kind == "novel":
                        batch_novel_count += 1
                    elif kind == "archive":
                        batch_archive_count += 1
                    else:
                        batch_image_count += 1

            if allow_telegraph:
                telegraph_urls = list(cover_info.telegraph_urls)
                if not download_messages and not telegraph_urls and saved_btn_urls:
                    btn_tgph = _filter_article_urls(saved_btn_urls)
                    if btn_tgph:
                        telegraph_urls = btn_tgph
                        log(f"在收藏夹内联按钮中检测到 {len(telegraph_urls)} 个 Telegraph/Teletype 链接，将自动拉取...")

            if not download_messages and not telegraph_urls:
                raise TdlError(f"收藏夹消息 #{link.post_id} 中未找到可下载的媒体文件或 Telegraph 链接。")
            if download_messages and not download_chat_id:
                raise TdlError(f"收藏夹导出结果缺少自身 Chat ID，无法下载消息 #{link.post_id}。")
        else:
            on_progress("解析封面帖子信息", 10)
            log(f"开始处理：{link.canonical_url} (频道={link.chat}, 帖子ID={link.post_id}, 媒体模式={opts.media_mode})")

            cover_args = [
                "chat",
                "export",
                "-c",
                link.chat,
                "-T",
                "id",
                "-i",
                f"{lo_id},{hi_id}",
                "--all",
                "--with-content",
                "--raw",
                "-o",
                str(cover_json_path),
            ]
            code, out = _run_tdl(
                tdl,
                cover_args,
                proxy=opts.proxy,
                cwd=work_dir,
                log=log,
                cancel_event=cancel_event,
            )

            # Retry once after syncing peer cache if private numeric channel wasn't cached yet
            if code != 0 and link.is_private and _is_peer_resolve_error(out):
                _sync_peer_cache(tdl, opts.proxy, work_dir, log, cancel_event)
                code, out = _run_tdl(
                    tdl,
                    cover_args,
                    proxy=opts.proxy,
                    cwd=work_dir,
                    log=log,
                    cancel_event=cancel_event,
                )

            if code == 0 and cover_json_path.exists():
                cover_data = _load_json(cover_json_path)
                for m in (cover_data.get("messages") or []):
                    if isinstance(m, dict) and isinstance(m.get("id"), int):
                        cover_raw_by_id[int(m["id"])] = m
                cover_info = extract_cover_info(cover_data, link.post_id, fallback_title)
                log(
                    f"已识别标题：《{cover_info.title}》"
                    + (f"（评论数约 {cover_info.expected_replies} 条）" if cover_info.expected_replies else "")
                )
                if cover_info.telegraph_urls:
                    log(f"在封面文案中检测到 {len(cover_info.telegraph_urls)} 个 Telegraph 漫画链接。")
            else:
                log("未能读取封面元数据，将直接尝试拉取评论区...")
                cover_info = CoverInfo(
                    title=fallback_title,
                    reply_anchor_ids=[link.post_id],
                    cover_media_ids=[],
                )

            raw_title = opts.custom_title.strip() or cover_info.title
            main_post_msgs, mp_vid, mp_nov, mp_arc = _build_main_post_payload_entries(cover_info, opts)

            cover_inline_btn_urls: List[str] = list(getattr(cover_info, "inline_button_urls", []) or [])
            if not cover_inline_btn_urls and cover_raw_by_id:
                target_m = cover_raw_by_id.get(link.post_id)
                if target_m is not None:
                    t_raw = target_m.get("raw") if isinstance(target_m.get("raw"), dict) else {}
                    gid = _ci_get(t_raw, "GroupedID", "grouped_id", default=0) or 0
                    if gid:
                        grp = [
                            m for m in cover_raw_by_id.values()
                            if isinstance(m.get("raw"), dict)
                            and (_ci_get(m["raw"], "GroupedID", "grouped_id", default=0) == gid)
                        ]
                    else:
                        grp = [target_m]
                    for m in sorted(grp, key=lambda item: int(item["id"])):
                        cover_inline_btn_urls = _merge_unique_urls(
                            cover_inline_btn_urls,
                            _extract_inline_button_urls_from_raw_msg(m),
                        )

            # Step 2: Export all replies/comments under the cover post (with --all to capture text-only Telegraph links!)
            on_progress("拉取评论区全部列表", 28)
            comments_json_path = work_dir / "comments_raw.json"
            telegraph_urls = list(cover_info.telegraph_urls) if allow_telegraph else []
            comment_inline_btn_urls: List[str] = []
            no_linked_group = False
            private_error = False

            cover_keys = [key for mid in cover_info.cover_media_ids
                          if (key := exported_media_key(cover_raw_by_id.get(mid, {})))]
            for anchor_id in cover_info.reply_anchor_ids:
                if comments_json_path.exists():
                    comments_json_path.unlink()
                log(f"正在读取帖子 #{anchor_id} 的评论区...")
                export_args = [
                    "chat",
                    "export",
                    "-c",
                    link.chat,
                    "--reply",
                    str(anchor_id),
                    "--all",
                    "--with-content",
                    "--raw",
                    "-o",
                    str(comments_json_path),
                ]
                c_code, c_out = _run_tdl(
                    tdl,
                    export_args,
                    proxy=opts.proxy,
                    cwd=work_dir,
                    log=log,
                    cancel_event=cancel_event,
                )
                if c_code != 0:
                    last_err_out = c_out
                    no_linked_group |= "no linked group" in c_out.lower()
                    private_error |= _is_private_discussion_error(c_out)
                    continue

                try:
                    data = _load_json(comments_json_path)
                    if not isinstance(data, dict) or not isinstance(data.get("messages", []), list):
                        raise ValueError("评论导出结构错误")
                except (OSError, ValueError) as exc:
                    last_err_out = f"读取帖子 #{anchor_id} 的评论导出失败：{exc}"
                    log(last_err_out)
                    continue
                if not data.get("messages"):
                    last_err_out = "评论区未返回任何消息"
                    continue
                # Dedup overlapping export pages before applying quotas or uploader thresholds.
                by_id = {int(m["id"]): m for m in data["messages"]
                         if isinstance(m, dict) and isinstance(m.get("id"), int)}
                current = filter_comment_messages(
                    {**data, "messages": list(by_id.values())}, only_images_and_comics=opts.only_images_and_comics,
                    include_archives=opts.include_archives, only_main_uploader=opts.only_main_uploader,
                    media_mode=opts.media_mode, cover_keys=cover_keys,
                )
                if allow_telegraph:
                    telegraph_urls = _merge_unique_urls(telegraph_urls, current.telegraph_urls)
                    cur_btns = list(getattr(current, "inline_button_urls", []) or [])
                    if not cur_btns:
                        for cm in sorted(
                            (m for m in (data.get("messages") or []) if isinstance(m, dict) and isinstance(m.get("id"), int)),
                            key=lambda item: int(item["id"]),
                        ):
                            cur_btns = _merge_unique_urls(cur_btns, _extract_inline_button_urls_from_raw_msg(cm))
                    if cur_btns:
                        comment_inline_btn_urls = _merge_unique_urls(comment_inline_btn_urls, cur_btns)
                if len(current.kept_messages) > len(filtered.kept_messages) or not filtered.total_exported:
                    filtered = current
                    comments_raw_by_id = by_id
                    used_anchor_id = int(anchor_id)

                if ((len(filtered.kept_messages) >= 3 and
                     filtered.total_exported >= (cover_info.expected_replies or 0))
                        or (filtered.kept_messages and not filtered.image_count)):
                    break

            # Inline-button chained link fallback when there is no direct comment media and no Telegraph URL in text
            if allow_telegraph and not filtered.kept_messages and not telegraph_urls:
                btn_candidates = _merge_unique_urls(cover_inline_btn_urls, comment_inline_btn_urls)
                btn_article_urls = _filter_article_urls(btn_candidates)
                if btn_article_urls:
                    telegraph_urls = btn_article_urls
                    log(f"在帖子内联按钮中检测到 {len(telegraph_urls)} 个 Telegraph/Teletype 漫画链接，将自动拉取...")

            if not filtered.kept_messages and not telegraph_urls and not main_post_msgs:
                if private_error:
                    raise PrivateDiscussionError("无法访问关联讨论组，请尝试 Telethon 直连模式。")
                if no_linked_group:
                    raise TdlError("该频道未开启评论区（没有关联讨论组）。")

            if filtered.total_exported:
                detail_parts: List[str] = []
                if filtered.image_count:
                    detail_parts.append(f"漫画图 {filtered.image_count} 张")
                if filtered.video_count:
                    detail_parts.append(f"视频/动漫 {filtered.video_count} 个")
                if filtered.novel_count:
                    detail_parts.append(f"小说/电子书 {filtered.novel_count} 本")
                if filtered.archive_count:
                    detail_parts.append(f"压缩包/PDF {filtered.archive_count} 个")
                if not detail_parts:
                    detail_parts.append("漫画图 0 张")
                log(
                    f"评论区共扫出 {filtered.total_exported} 条消息 -> 保留 {len(filtered.kept_messages)} 条媒体"
                    f"（{'，'.join(detail_parts)}"
                    + (f"；已过滤杂项/文本 {filtered.dropped_by_type} 条" if filtered.dropped_by_type else "")
                    + (f"；已过滤路人评论图 {filtered.dropped_by_uploader} 条" if filtered.dropped_by_uploader else "")
                    + (f"；检测到 Telegraph 链接 {len(telegraph_urls)} 个" if telegraph_urls else "")
                    + "）"
                )

            # A couple of reaction photos should not displace a direct video or ebook.
            download_chat_id = filtered.chat_id
            download_messages = list(filtered.kept_messages)
            batch_image_count = filtered.image_count
            batch_video_count = filtered.video_count
            batch_novel_count = filtered.novel_count
            batch_archive_count = filtered.archive_count
            active_raw_by_id = comments_raw_by_id

            # Safety Guard #3: When user copied a specific `?comment=X` link, restrict strictly to that comment (or its album if requested)
            if link.comment_id and opts.scope not in ("all_comments", "post_and_comments", "by_sender"):
                target_cid = int(link.comment_id)
                target_raw = comments_raw_by_id.get(target_cid)
                wanted_cids: Set[int] = {target_cid}
                if opts.scope == "message_album" and isinstance(target_raw, dict):
                    t_gid = _ci_get(target_raw.get("raw") or {}, "GroupedID", "grouped_id", default=0) or 0
                    if t_gid:
                        wanted_cids = {
                            int(mid)
                            for mid, mobj in comments_raw_by_id.items()
                            if (_ci_get(mobj.get("raw") or {}, "GroupedID", "grouped_id", default=0) == t_gid)
                        }
                scoped_msgs = [m for m in download_messages if int(m["id"]) in wanted_cids]
                if not scoped_msgs and isinstance(target_raw, dict):
                    kind_c = classify_media_message(target_raw)
                    if kind_c in ("image", "video", "novel", "archive"):
                        scoped_msgs = [
                            {
                                "id": target_cid,
                                "type": target_raw.get("type") or "message",
                                "file": str(target_raw.get("file") or f"comment_{target_cid}.jpg"),
                            }
                        ]
                download_messages = scoped_msgs
                batch_image_count, batch_video_count, batch_novel_count, batch_archive_count = (
                    _count_minimal_msg_kinds(download_messages)
                )
                scope_used = opts.scope or "single_comment"
                log(
                    f"[精准评论范围] 链接指定评论 #{target_cid}，已严格限定为 {len(download_messages)} 项（不擅自扩大整帖评论区）。"
                )
                if not download_messages and not telegraph_urls:
                    raise TdlError(f"未在评论区找到指定评论 #{target_cid} 的可下载媒体。")

            if (not link.comment_id and main_post_msgs and cover_info.chat_id and not telegraph_urls
                    and len(download_messages) <= 2 and len(download_messages) == batch_image_count):
                use_main_post_payload = True
                download_chat_id = cover_info.chat_id
                download_messages = list(main_post_msgs)
                batch_image_count = 0
                batch_video_count = mp_vid
                batch_novel_count = mp_nov
                batch_archive_count = mp_arc
                active_raw_by_id = cover_raw_by_id
                log(
                    f"检测到主贴本身包含可下载媒体（视频 {mp_vid} 个 / 小说 {mp_nov} 本 / 文件包 {mp_arc} 个），"
                    "优先下载主贴内容..."
                )

            if not download_messages and not telegraph_urls:
                if not filtered.total_exported:
                    raise TdlError(
                        f"评论区没有找到可下载的图片、视频、小说或 Telegraph 链接。({last_err_out or '请确认该帖子包含媒体或评论区有内容'})"
                    )
                raise TdlError("过滤后没有剩余可下载的媒体文件，可尝试将「媒体类型」切换为「全部媒体」或取消「过滤路人图」后重试。")

        # Pre-download quota check & ascending file-count truncation
        truncated_by_quota = False
        truncated_reason = ""
        quota_stopped = False
        quota_reason = ""

        if eff_guard is not None and eff_guard.enforce_live:
            rem_bytes = eff_guard.remaining_bytes()
            if rem_bytes is not None and rem_bytes <= 0:
                pre_reason = eff_guard.check_totals(eff_guard.base_bytes, eff_guard.base_files) or "已达到容量上限"
                raise QuotaExceededError(pre_reason, downloaded_bytes=0, downloaded_files=0)
            rem_files = eff_guard.remaining_files()
            if rem_files is not None and download_messages:
                if rem_files <= 0:
                    pre_reason = (
                        eff_guard.check_totals(eff_guard.base_bytes, eff_guard.base_files)
                        or f"已达到文件数上限（上限 {eff_guard.max_download_files} 项）"
                    )
                    raise QuotaExceededError(pre_reason, downloaded_bytes=0, downloaded_files=0)
                if rem_files < len(download_messages):
                    log(
                        f"根据自动停止设置（上限 {eff_guard.max_download_files} 张/个），"
                        f"本次截取前 {rem_files} 项下载（原共 {len(download_messages)} 项）..."
                    )
                    download_messages = download_messages[:rem_files]
                    truncated_by_quota = True
                    truncated_reason = (
                        f"已达到文件数上限（{eff_guard.base_files + rem_files} 项 / 上限 {eff_guard.max_download_files} 项）"
                    )
                    batch_image_count, batch_video_count, batch_novel_count, batch_archive_count = (
                        _count_minimal_msg_kinds(download_messages)
                    )

        image_checks = ImageChecks()
        raw_comments_dir = work_dir / "raw_comments"
        raw_comments_dir.mkdir(parents=True, exist_ok=True)

        expected_total = len(download_messages)
        downloaded_ids: Set[int] = set()
        valid_comment_files: List[Path] = []
        source_kind = (
            "saved_messages"
            if is_saved_direct
            else ("telegram_post" if use_main_post_payload else "telegram")
        )
        telegraph_author_hint = ""
        telegraph_title_hint = ""
        dl_code = 0
        dl_out = ""

        byte_limited = bool(eff_guard and eff_guard.enforce_live and eff_guard.max_bytes)
        file_cap_bounded_by_list = bool(
            eff_guard is not None
            and eff_guard.enforce_live
            and eff_guard.remaining_files() is not None
            and len(download_messages) <= (eff_guard.remaining_files() or 0)
        )

        def _live_quota_tick(cur_bytes: int, cur_files: int) -> Optional[str]:
            if eff_guard is not None:
                res_reason = eff_guard.tick(
                    cur_bytes,
                    cur_files,
                    check_files=not file_cap_bounded_by_list,
                )
                if res_reason:
                    return res_reason
            if on_quota_tick is not None and (eff_guard is None or on_quota_tick != eff_guard.tick):
                return on_quota_tick(cur_bytes, cur_files)
            return None

        # Step 3A: Download Telegram media with smart split-batch tuning + live watcher + speed/ETA + quota stop + 2-pass delta retry
        if download_messages:
            small_msgs, large_msgs = _partition_download_batches(download_messages, active_raw_by_id)
            is_mixed_batch = bool(small_msgs and large_msgs)
            has_large_media = bool(large_msgs) or batch_video_count > 0 or batch_archive_count > 0
            expected_total_bytes = _estimate_batch_expected_bytes(download_messages, active_raw_by_id)
            if byte_limited and expected_total_bytes and expected_total_bytes < eff_guard.remaining_bytes():
                byte_limited = False
            batch_limit = 1 if byte_limited else max(1, min(16, opts.limit))
            if byte_limited:
                log("本批可能触及容量上限，已改为逐文件下载并加快容量检查。")
            speed_tracker = (
                SpeedEtaTracker(
                    expected_total_bytes=expected_total_bytes,
                    expected_total_items=expected_total,
                )
                if on_speed_tick is not None
                else None
            )

            stage_prefix, unit_label = _media_stage_labels(
                batch_image_count,
                batch_video_count,
                batch_novel_count,
                batch_archive_count,
                is_main_post=use_main_post_payload or is_saved_direct,
            )
            if is_saved_direct:
                stage_prefix = "正在下载收藏夹媒体" if (batch_video_count or batch_novel_count or batch_archive_count) else "正在下载收藏夹漫画"

            on_progress(f"{stage_prefix} (0/{expected_total} {unit_label})", 45)
            if on_page_progress:
                on_page_progress(0, expected_total)

            quota_stop_out: List[str] = []
            eff_takeout = bool(opts.use_takeout)

            def _run_batch(
                batch_json_path: Path,
                batch_msgs: List[Dict[str, Any]],
                *,
                threads: int,
                limit: int,
                pool_size: int,
                delay_ms: int,
                batch_stage_prefix: str,
                target_chat_id: Optional[int] = None,
                dest_dir: Optional[Path] = None,
            ) -> Tuple[int, str]:
                nonlocal eff_takeout, quota_stopped, quota_reason
                eff_chat_id = int(target_chat_id) if target_chat_id is not None else download_chat_id
                eff_dest_dir = dest_dir if dest_dir is not None else raw_comments_dir

                # T09: Reserve slots via QuotaGuard BEFORE launching tdl subprocess!
                batch_reservations: List[int] = []
                allowed_msgs: List[Dict[str, Any]] = []
                if eff_guard is not None and eff_guard.enforce_live:
                    strict_unk = eff_guard.unknown_size_policy == "strict_block"
                    for bm in batch_msgs:
                        bmid = int(bm["id"])
                        est_sz = _extract_raw_doc_size(active_raw_by_id.get(bmid))
                        ok_r, r_reason, rid = eff_guard.reserve_slot(
                            est_sz,
                            unknown_size=(est_sz <= 0),
                            strict_unknown=strict_unk,
                        )
                        if not ok_r:
                            quota_stopped = True
                            quota_reason = r_reason
                            if not quota_stop_out:
                                quota_stop_out.append(r_reason)
                            break
                        batch_reservations.append(rid)
                        allowed_msgs.append(bm)
                    if not allowed_msgs:
                        for rid in batch_reservations:
                            eff_guard.release_slot(rid, 0)
                        return 0, "[quota_stopped]"
                    batch_msgs = allowed_msgs

                pre_bytes, pre_files = _measure_live_dir(eff_dest_dir)
                batch_json_path.write_text(
                    json.dumps({"id": eff_chat_id, "messages": batch_msgs}, ensure_ascii=False),
                    encoding="utf-8",
                )
                dl_args = _build_tdl_dl_args(
                    batch_json_path,
                    eff_dest_dir,
                    threads=threads,
                    limit=limit,
                    pool_size=pool_size,
                    delay_ms=delay_ms,
                    skip_same=False,
                    restart=True,
                    use_takeout=eff_takeout,
                )
                try:
                    b_code, b_out = _run_tdl_dl_with_watcher(
                        tdl,
                        dl_args,
                        raw_comments_dir=eff_dest_dir,
                        expected_total=expected_total,
                        proxy=opts.proxy,
                        cwd=work_dir,
                        log=log,
                        on_progress=on_progress,
                        on_page_progress=on_page_progress,
                        cancel_event=cancel_event,
                        stage_prefix=batch_stage_prefix,
                        unit_label=unit_label,
                        on_quota_tick=_live_quota_tick if (eff_guard is not None or on_quota_tick is not None) else None,
                        quota_stop_out=quota_stop_out,
                        on_speed_tick=on_speed_tick,
                        speed_tracker=speed_tracker,
                        expected_total_bytes=expected_total_bytes, byte_limited=byte_limited,
                    )
                finally:
                    if eff_guard is not None and batch_reservations:
                        post_bytes, post_files = _measure_live_dir(eff_dest_dir)
                        delta_b = max(0, post_bytes - pre_bytes)
                        delta_f = max(0, post_files - pre_files)
                        # Measure any sampling overshoot when byte_limited
                        if eff_guard.max_bytes > 0 and (eff_guard.base_bytes + post_bytes) > eff_guard.max_bytes:
                            overshoot = (eff_guard.base_bytes + post_bytes) - eff_guard.max_bytes
                            eff_guard.record_tdl_overshoot(overshoot, bound_bytes=max(overshoot, 1024 * 1024))
                        # Reconcile reservations without double-counting current_bytes (tick already observed live_bytes)
                        with eff_guard._lock:
                            for rid in batch_reservations:
                                eff_guard._reservations.pop(rid, None)
                            if post_bytes > eff_guard.current_bytes:
                                eff_guard.current_bytes = post_bytes
                            if eff_guard.current_bytes > eff_guard.observed_floor_bytes:
                                eff_guard.observed_floor_bytes = eff_guard.current_bytes
                            if post_files > eff_guard.current_files:
                                eff_guard.current_files = post_files
                            _ = delta_b, delta_f

                if quota_stop_out:
                    quota_stopped = True
                    quota_reason = quota_stop_out[0]
                    log(f"已达到自动停止上限：{quota_reason}，已立即终止下载并保留已完成的完整文件。")
                    return b_code, b_out

                # Graceful fallback if --takeout hit Telegram's 24h TAKEOUT_INIT_DELAY
                if b_code != 0 and eff_takeout and _is_takeout_delay_error(b_out):
                    eff_takeout = False
                    log("检测到 Telegram Takeout 24小时安全冷却限制 (TAKEOUT_INIT_DELAY)，已自动关闭 --takeout 并继续下载...")
                    dl_args_no_takeout = _build_tdl_dl_args(
                        batch_json_path,
                        raw_comments_dir,
                        threads=threads,
                        limit=limit,
                        pool_size=pool_size,
                        delay_ms=delay_ms,
                        skip_same=True,
                        restart=True,
                        use_takeout=False,
                    )
                    b_code, b_out = _run_tdl_dl_with_watcher(
                        tdl,
                        dl_args_no_takeout,
                        raw_comments_dir=raw_comments_dir,
                        expected_total=expected_total,
                        proxy=opts.proxy,
                        cwd=work_dir,
                        log=log,
                        on_progress=on_progress,
                        on_page_progress=on_page_progress,
                        cancel_event=cancel_event,
                        stage_prefix=batch_stage_prefix,
                        unit_label=unit_label,
                        on_quota_tick=_live_quota_tick if (eff_guard is not None or on_quota_tick is not None) else None,
                        quota_stop_out=quota_stop_out,
                        on_speed_tick=on_speed_tick,
                        speed_tracker=speed_tracker,
                        expected_total_bytes=expected_total_bytes, byte_limited=byte_limited,
                    )
                    if quota_stop_out:
                        quota_stopped = True
                        quota_reason = quota_stop_out[0]
                        return b_code, b_out

                if b_code != 0 and _is_private_discussion_error(b_out):
                    # Tier-2 Penetration: When `tdl dl -f` hits CHANNEL_PRIVATE on an unjoined private discussion group
                    # ("申请加入群组"), try `tdl dl -u https://t.me/<chat>/<anchor>?comment=<mid>` in bounded batches so tdl
                    # resolves through Telegram's official channel comment-jump (`messages.GetDiscussionMessage`)!
                    can_try_comment_jump = (
                        not is_saved_direct
                        and not use_main_post_payload
                        and used_anchor_id > 0
                        and bool(link.chat)
                        and bool(batch_msgs)
                    )
                    if can_try_comment_jump:
                        log(
                            "检测到未加入的私密讨论组（申请加入群组），"
                            f"正在尝试纯 tdl 跨越式评论跳转直链（共 {len(batch_msgs)} 项，按锁定编号分批）..."
                        )
                        jump_ok = True
                        jump_out = ""
                        chunk_size = 20
                        for idx in range(0, len(batch_msgs), chunk_size):
                            if quota_stop_out or (cancel_event and cancel_event.is_set()):
                                break
                            chunk = batch_msgs[idx : idx + chunk_size]
                            jump_urls = [
                                build_comment_jump_url(
                                    link.chat,
                                    used_anchor_id,
                                    int(m["id"]),
                                    is_private=link.is_private,
                                )
                                for m in chunk
                            ]
                            url_args = _build_tdl_url_dl_args(
                                jump_urls,
                                raw_comments_dir,
                                threads=threads,
                                limit=min(limit, 3),
                                pool_size=pool_size,
                                delay_ms=max(delay_ms, 150),
                                skip_same=True,
                                restart=False,
                                use_takeout=False,
                            )
                            j_code, j_out = _run_tdl_dl_with_watcher(
                                tdl,
                                url_args,
                                raw_comments_dir=raw_comments_dir,
                                expected_total=expected_total,
                                proxy=opts.proxy,
                                cwd=work_dir,
                                log=log,
                                on_progress=on_progress,
                                on_page_progress=on_page_progress,
                                cancel_event=cancel_event,
                                stage_prefix="评论跳转直链下载",
                                unit_label=unit_label,
                                on_quota_tick=_live_quota_tick if (eff_guard is not None or on_quota_tick is not None) else None,
                                quota_stop_out=quota_stop_out,
                                on_speed_tick=on_speed_tick,
                                speed_tracker=speed_tracker,
                                expected_total_bytes=expected_total_bytes,
                                byte_limited=byte_limited,
                            )
                            jump_out = j_out
                            if quota_stop_out:
                                quota_stopped = True
                                quota_reason = quota_stop_out[0]
                                return 0, "[quota_stopped]"
                            if j_code != 0 and _is_private_discussion_error(j_out):
                                jump_ok = False
                                break
                        if jump_ok:
                            landed_ids, _, _ = _clean_and_collect_downloaded_ids(raw_comments_dir)
                            if landed_ids:
                                log(f"跨越式评论跳转直链成功落盘 {len(landed_ids)} 项！")
                                return 0, jump_out

                    raise PrivateDiscussionError(
                        "评论区已成功读取到列表，但该频道的关联讨论组是「未加入的私密审核群」，"
                        "tdl 无法直接从该群拉取文件。\n"
                        "解决办法（任选其一）：\n"
                        "1) 在纸飞机里点一次底部的「申请加入群组」并通过后，即可直接用 tdl 高速下载；\n"
                        "2) 或在设置中启用「自动模式 / Telethon 直连模式」（无需加群，直接通过评论接口下载）。"
                    )
                return b_code, b_out

            if is_mixed_batch:
                small_threads = 1
                small_limit = batch_limit
                small_delay_ms = opts.delay_ms if opts.delay_ms > 0 else 150
                large_threads = max(4, min(16, opts.threads))
                large_limit = min(2, batch_limit)
                eff_pool = max(1, min(32, opts.pool_size))
                log(
                    f"检测到混合媒体（小图/小文件 {len(small_msgs)} 项 + 大文件/视频 {len(large_msgs)} 项），"
                    f"已自动启用智能分批并发：小图批次 (-t {small_threads} -l {small_limit} --pool {eff_pool} --delay {small_delay_ms}ms) "
                    f"+ 大文件批次 (-t {large_threads} -l {large_limit} --pool {eff_pool})"
                )
                s_code, s_out = _run_batch(
                    work_dir / "comments_small_batch.json",
                    small_msgs,
                    threads=small_threads,
                    limit=small_limit,
                    pool_size=eff_pool,
                    delay_ms=small_delay_ms,
                    batch_stage_prefix=stage_prefix,
                )
                dl_code, dl_out = s_code, s_out
                if not quota_stopped and not (cancel_event and cancel_event.is_set()):
                    l_code, l_out = _run_batch(
                        work_dir / "comments_large_batch.json",
                        large_msgs,
                        threads=large_threads,
                        limit=large_limit,
                        pool_size=eff_pool,
                        delay_ms=0,
                        batch_stage_prefix=stage_prefix,
                    )
                    if l_code != 0:
                        dl_code, dl_out = l_code, l_out
            else:
                eff_threads = max(1, min(16, opts.threads))
                eff_limit = batch_limit
                if has_large_media:
                    eff_threads = max(4, eff_threads)
                    eff_limit = min(2, eff_limit)
                    log(
                        f"检测到视频/文件包媒体（视频 {batch_video_count} 个，文件包 {batch_archive_count} 个），"
                        f"自动切换高速分片参数：-t {eff_threads} -l {eff_limit}"
                    )
                dl_code, dl_out = _run_batch(
                    work_dir / "comments_filtered.json",
                    download_messages,
                    threads=eff_threads,
                    limit=eff_limit,
                    pool_size=opts.pool_size,
                    delay_ms=opts.delay_ms,
                    batch_stage_prefix=stage_prefix,
                )

            # T06: Dispatch any extra locked source_chat_id batches (cross-group same-msg-id or main-post MP4/novel/archive)
            if locked_extra_chat_batches and not quota_stopped and not (cancel_event and cancel_event.is_set()):
                for extra_idx, (extra_cid, extra_msgs) in enumerate(locked_extra_chat_batches, 1):
                    if quota_stopped or (cancel_event and cancel_event.is_set()):
                        break
                    extra_dir = work_dir / f"raw_extra_{extra_idx}"
                    extra_dir.mkdir(parents=True, exist_ok=True)
                    _run_batch(
                        work_dir / f"extra_batch_{extra_idx}.json",
                        extra_msgs,
                        threads=max(1, min(4, opts.threads)),
                        limit=batch_limit,
                        pool_size=opts.pool_size,
                        delay_ms=opts.delay_ms,
                        batch_stage_prefix="正在下载跨来源锁定媒体",
                        target_chat_id=extra_cid,
                        dest_dir=extra_dir,
                    )
                    for ef in sorted(extra_dir.iterdir()):
                        if ef.is_file():
                            # Disambiguate message IDs across chats even if filenames differ.
                            needs_prefix = (raw_comments_dir / ef.name).exists() or (
                                bool(opts.delivery_items) and _is_image_file(ef)
                            )
                            dest_name = f"src{extra_cid}_{ef.name}" if needs_prefix else ef.name
                            ef.replace(raw_comments_dir / dest_name)

            if not quota_stopped and dl_code != 0:
                # Even if exit code was non-zero due to partial failures, inspect landed files before giving up!
                log(f"注意：首轮 tdl 下载返回状态码 {dl_code}，将检查已落盘文件并对缺失项执行补漏重试...")

            # A failed/terminated tdl process can leave a nonempty document under its final name.
            expected_sizes = {int(m["id"]): _extract_raw_doc_size(active_raw_by_id.get(int(m["id"])))
                              for m in download_messages}
            downloaded_ids, valid_comment_files, _ = _clean_and_collect_downloaded_ids(
                raw_comments_dir, log=log, image_checks=image_checks,
                expected_sizes=expected_sizes if dl_code or quota_stopped else None,
            )
            missing_msgs = [
                m for m in download_messages if int(m["id"]) not in downloaded_ids
            ]

            # 2-pass missing-ID delta retry (skipped when intentionally stopped by quota!)
            if not quota_stopped:
                for attempt in range(1, MAX_DELTA_RETRIES + 1):
                    if not missing_msgs:
                        break
                    if cancel_event and cancel_event.is_set():
                        raise TdlError("任务已被用户取消。")

                    sample_ids = ", ".join(str(m["id"]) for m in missing_msgs[:8])
                    if len(missing_msgs) > 8:
                        sample_ids += f" ... 等共 {len(missing_msgs)} 项"
                    log(
                        f"检测到缺失 {len(missing_msgs)} {unit_label}（ID: {sample_ids}），"
                        f"正在进行第 {attempt}/{MAX_DELTA_RETRIES} 次补漏重试..."
                    )

                    cooldown = (
                        DELTA_RETRY_COOLDOWNS[attempt - 1]
                        if attempt - 1 < len(DELTA_RETRY_COOLDOWNS)
                        else 5.0
                    )
                    _cancellable_sleep(cooldown, cancel_event)

                    retry_json_path = work_dir / f"comments_retry_{attempt}.json"
                    retry_json_path.write_text(
                        json.dumps({"id": download_chat_id, "messages": missing_msgs}, ensure_ascii=False),
                        encoding="utf-8",
                    )
                    retry_delay_ms = 300 if attempt == 1 else 600
                    retry_has_large = bool(_partition_download_batches(missing_msgs, active_raw_by_id)[1])
                    retry_threads = 2 if retry_has_large else 1
                    retry_limit = 1 if retry_has_large or byte_limited else 2
                    retry_args = _build_tdl_dl_args(
                        retry_json_path,
                        raw_comments_dir,
                        threads=retry_threads,
                        limit=retry_limit,
                        pool_size=opts.pool_size,
                        delay_ms=retry_delay_ms,
                        skip_same=True,
                        restart=True,
                        use_takeout=False,
                    )
                    r_code, r_out = _run_tdl_dl_with_watcher(
                        tdl,
                        retry_args,
                        raw_comments_dir=raw_comments_dir,
                        expected_total=expected_total,
                        proxy=opts.proxy,
                        cwd=work_dir,
                        log=log,
                        on_progress=on_progress,
                        on_page_progress=on_page_progress,
                        cancel_event=cancel_event,
                        stage_prefix=f"第 {attempt}/{MAX_DELTA_RETRIES} 次补漏重试",
                        unit_label=unit_label,
                        on_quota_tick=_live_quota_tick if (eff_guard is not None or on_quota_tick is not None) else None,
                        quota_stop_out=quota_stop_out,
                        on_speed_tick=on_speed_tick,
                        speed_tracker=speed_tracker,
                        expected_total_bytes=expected_total_bytes, byte_limited=byte_limited,
                    )
                    if quota_stop_out:
                        quota_stopped = True
                        quota_reason = quota_stop_out[0]
                        log(f"补漏阶段达到自动停止上限：{quota_reason}，停止继续下载。")
                        downloaded_ids, valid_comment_files, _ = _clean_and_collect_downloaded_ids(
                            raw_comments_dir,
                            log=log, image_checks=image_checks, expected_sizes=expected_sizes,
                        )
                        break
                    if r_code != 0 and _is_private_discussion_error(r_out):
                        raise PrivateDiscussionError(
                            "补漏重试时遇到未加入的私密讨论组权限限制，建议切换 Telethon 直连模式。"
                        )

                    downloaded_ids, valid_comment_files, _ = _clean_and_collect_downloaded_ids(
                        raw_comments_dir,
                        log=log, image_checks=image_checks,
                        expected_sizes=expected_sizes if dl_code or r_code else None,
                    )
                    missing_msgs = [
                        m for m in download_messages if int(m["id"]) not in downloaded_ids
                    ]
                    if not missing_msgs:
                        log(f"补漏重试成功！全部 {expected_total} {unit_label}均已完整落盘。")

                if not quota_stopped:
                    if missing_msgs:
                        log(
                            f"注意：经过 {MAX_DELTA_RETRIES} 轮补漏重试后，仍有 {len(missing_msgs)} 项未落盘"
                            f"（已成功 {len(valid_comment_files)}/{expected_total} 项；少数消息可能已被原作者删除或网络超时）。"
                        )
                    elif dl_code != 0 and not valid_comment_files:
                        raise TdlError(f"tdl 下载失败：{dl_out[-400:]}")

        if truncated_by_quota and not quota_stopped and valid_comment_files:
            quota_stopped = True
            quota_reason = truncated_reason
            if eff_guard is not None:
                eff_guard.mark_triggered(truncated_reason)

        # Step 3B: Telegraph comic download — T06: NEVER swallow explicitly locked Telegraph URLs when >= 3 local images exist!
        should_fetch_telegraph = (
            not quota_stopped
            and bool(telegraph_urls)
            and (
                locked_explicit_tgph
                or (
                    not use_main_post_payload
                    and (
                        (is_saved_direct and not valid_comment_files)
                        or (not is_saved_direct and (not valid_comment_files or len(valid_comment_files) < 3))
                    )
                )
            )
        )
        if should_fetch_telegraph:
            on_progress("正在解析并下载 Telegraph 漫画图片", 60)
            log(f"开始拉取 {len(telegraph_urls)} 个 Telegraph 漫画页面...")
            start_idx = (max(downloaded_ids) + 1) if downloaded_ids else 1
            base_done = len(valid_comment_files)

            def _tgph_progress(done: int, total: int) -> None:
                cur_done = base_done + done
                cur_total = base_done + total
                pct = 55 + int(27 * min(cur_done, cur_total) / max(cur_total, 1))
                on_progress(f"正在下载 Telegraph 漫画 ({cur_done}/{cur_total} 页)", pct)
                if on_page_progress:
                    on_page_progress(cur_done, cur_total)

            base_bytes_now, _ = _measure_live_dir(raw_comments_dir)
            tgph_stats = download_telegraph_images(
                telegraph_urls,
                raw_comments_dir,
                proxy=opts.proxy,
                concurrency=max(2, min(8, opts.limit or 4)),
                retries=3,
                start_index=start_idx,
                log=log,
                on_progress=_tgph_progress,
                cancel_event=cancel_event,
                on_quota_tick=on_quota_tick,
                quota_guard=eff_guard,
                base_bytes=base_bytes_now,
                base_files=base_done,
                image_checks=image_checks,
            )
            if tgph_stats.quota_stopped:
                quota_stopped = True
                quota_reason = tgph_stats.quota_reason
            if not tgph_stats.downloaded_images and not quota_stopped:
                raise TdlError("Telegraph 正文下载失败，已阻止仅保存预览图。")
            if tgph_stats.downloaded_images > 0:
                source_kind = "telegram+telegraph" if valid_comment_files else "telegraph"
                expected_total = len(download_messages) + tgph_stats.expected_images
                if tgph_stats.authors:
                    telegraph_author_hint = tgph_stats.authors[0]
                if tgph_stats.titles:
                    telegraph_title_hint = tgph_stats.titles[0]
                _, valid_comment_files, _ = _clean_and_collect_downloaded_ids(
                    raw_comments_dir,
                    log=log, image_checks=image_checks,
                )

        if quota_stopped and not valid_comment_files:
            live_bytes_now, _ = _measure_live_dir(raw_comments_dir)
            raise QuotaExceededError(
                quota_reason or "已达到自动停止上限",
                downloaded_bytes=max(live_bytes_now, eff_guard.current_bytes if eff_guard else 0),
                downloaded_files=0,
            )

        # Completeness guard: never silently finish with only opening cover images!
        if not valid_comment_files:
            detail = f" ({dl_out[-250:]})" if download_messages and dl_code != 0 and dl_out else ""
            raise TdlError(
                f"原本识别到 {len(download_messages)} 个媒体"
                + (f"及 {len(telegraph_urls)} 个 Telegraph 链接" if telegraph_urls else "")
                + "，但实际未下载到任何有效文件（已阻止只保存开头封面图）。"
                "请查看上方日志，确认代理连接、讨论组权限或尝试切换 Telethon 直连模式。"
                + detail
            )

        if raw_title == fallback_title and telegraph_title_hint and not opts.custom_title.strip():
            raw_title = telegraph_title_hint

        # Optional: download cover photo(s) from the channel post itself (skip for Saved Messages or if quota already triggered!)
        raw_cover_dir: Optional[Path] = None
        if locked_cover_ids is not None:
            cover_ids = list(locked_cover_ids)
        elif link.comment_id and opts.scope not in ("post_and_comments",):
            cover_ids = []
        else:
            cover_ids = [] if is_saved_direct else cover_info.cover_media_ids
        if eff_guard and eff_guard.enforce_live:
            cover_ids = cover_ids[:eff_guard.remaining_files()]
        want_cover = bool(locked_cover_ids) if locked_cover_ids is not None else bool(opts.include_cover)
        if not quota_stopped and want_cover and cover_ids and cover_info.chat_id:
            on_progress("下载开头封面图", 84)
            raw_cover_dir = work_dir / "raw_cover"
            raw_cover_dir.mkdir(parents=True, exist_ok=True)
            cover_dl_json = work_dir / "cover_filtered.json"
            cover_dl_json.write_text(
                json.dumps(
                    {
                        "id": cover_info.chat_id,
                        "messages": [
                            {"id": mid, "type": "message", "file": f"cover_{mid}.jpg"}
                            for mid in cover_ids
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            cover_dl_args = _build_tdl_dl_args(
                cover_dl_json,
                raw_cover_dir,
                threads=1,
                limit=1 if eff_guard and eff_guard.enforce_live and eff_guard.max_bytes else 2,
                pool_size=opts.pool_size,
                delay_ms=0,
                skip_same=False,
                restart=True,
                use_takeout=False,
            )
            if eff_guard and eff_guard.enforce_live and eff_guard.max_bytes:
                body_bytes, body_files = _measure_live_dir(raw_comments_dir)
                cover_stop: List[str] = []
                c_dl_code, _ = _run_tdl_dl_with_watcher(
                    tdl, cover_dl_args, raw_comments_dir=raw_cover_dir, expected_total=len(cover_ids), byte_limited=True,
                    proxy=opts.proxy, cwd=work_dir, log=log, cancel_event=cancel_event,
                    on_progress=lambda stage, pct: None,
                    on_quota_tick=lambda size, count: _live_quota_tick(body_bytes + size, body_files + count),
                    quota_stop_out=cover_stop,
                )
                if cover_stop:
                    quota_stopped, quota_reason = True, cover_stop[0]
            else:
                c_dl_code, _ = _run_tdl(
                    tdl, cover_dl_args, proxy=opts.proxy, cwd=work_dir, log=log,
                    cancel_event=cancel_event, echo_output=False,
                )
            if c_dl_code != 0:
                log("封面图下载跳过（不影响正文下载）。")
                raw_cover_dir = None

        if on_speed_tick is not None:
            try:
                final_b, _ = _measure_live_dir(raw_comments_dir)
                if raw_cover_dir:
                    cov_b, _ = _measure_live_dir(raw_cover_dir)
                    final_b += cov_b
                on_speed_tick(0.0, None, final_b)
            except Exception:
                pass

        # Step 4: Classify, sort, validate, deduplicate, and package
        on_progress("智能分类并整理文件", 90)
        result = classify_and_package_comic(
            project_root=project_root,
            link=link,
            opts=opts,
            raw_title=raw_title,
            caption=cover_info.caption,
            channel=("收藏夹" if is_saved_direct else (cover_info.channel_title or link.chat)),
            raw_comments_dir=raw_comments_dir,
            raw_cover_dir=raw_cover_dir,
            source_kind=source_kind,
            engine_used="tdl",
            image_checks=image_checks,
            primary_chat_id=download_chat_id,
            expected_pages=expected_total or len(valid_comment_files),
            downloaded_pages=len(valid_comment_files),
            author_hint=telegraph_author_hint,
            log=log,
            quota_stopped=quota_stopped,
            quota_reason=quota_reason,
        )
        # Build file-level asset ledger entries for all landed items
        landed_assets: List[Dict[str, Any]] = []
        for mid in sorted(downloaded_ids):
            locked_it = locked_items_by_mid.get(mid)
            raw_m = active_raw_by_id.get(mid)
            if locked_it:
                mkey_str = str(locked_it.get("media_key") or "")
                sz_val = int(locked_it.get("size_bytes") or 0)
                fname_val = str(locked_it.get("filename") or "")
                orig_val = str(locked_it.get("origin") or ("main_post" if use_main_post_payload else "comment"))
                src_cid_val = str(locked_it.get("source_chat_id") or download_chat_id or "")
            else:
                mk_t = exported_media_key(raw_m) if isinstance(raw_m, dict) else None
                mkey_str = f"{mk_t[0]}:{mk_t[1]}" if mk_t else ""
                sz_val = extract_message_size_bytes(raw_m)[0] if isinstance(raw_m, dict) else 0
                fname_val = str(raw_m.get("file") or "") if isinstance(raw_m, dict) else ""
                orig_val = "main_post" if (use_main_post_payload or is_saved_direct) else "comment"
                src_cid_val = str(download_chat_id or "")
            landed_assets.append(
                {
                    "chat_key": link.chat,
                    "source_chat_id": src_cid_val,
                    "post_id": int(used_anchor_id or link.post_id),
                    "msg_id": int(mid),
                    "origin": orig_val,
                    "media_key": mkey_str,
                    "file_size": sz_val,
                    "filename": fname_val,
                }
            )
        result.downloaded_assets = landed_assets
        result.scope_used = scope_used
        result.manifest_hash = manifest_hash_used
        if locked_manifest is not None:
            result.scope_verified = bool(locked_manifest.get("scope_verified", True))
            result.comment_scan_status = str(locked_manifest.get("comment_scan_status") or ("verified" if result.scope_verified else "unverified"))
            result.scan_diagnostics = dict(locked_manifest.get("scan_diagnostics") or {})
            if (
                not result.scope_verified
                and not locked_manifest.get("confirm_main_only")
                and not result.incomplete_reason
            ):
                result.incomplete_reason = str(
                    locked_manifest.get("unverified_headline")
                    or "评论区未核实，不得标记整本完成，请重试评论或明确确认仅存主帖。"
                )
        if quota_stopped:
            result.quota_stopped_page = max(1, len(valid_comment_files) + 1)
            result.quota_remaining_items = max(0, expected_total - len(valid_comment_files))
        if (locked_manifest is None and not link.comment_id and not quota_stopped and source_kind == "telegram" and filtered.image_count
                and not result.incomplete_reason
                and (cover_info.expected_replies or 0) > filtered.total_exported):
            result.incomplete_reason = "评论区导出数量不足，可能有遗漏，请核对正文并重试。"
        summary_parts: List[str] = []
        if result.cover_count:
            summary_parts.append(f"封面 {result.cover_count} 张")
        if result.image_count:
            summary_parts.append(f"漫画 {result.image_count} 页")
        if result.video_count:
            summary_parts.append(f"视频/动漫 {result.video_count} 个")
        if result.novel_count:
            summary_parts.append(f"小说 {result.novel_count} 本")
        if result.attachment_count and not (result.video_count or result.novel_count):
            summary_parts.append(f"附件 {result.attachment_count} 个")
        if should_fetch_telegraph and tgph_stats.failed_pages and not quota_stopped:
            result.incomplete_reason = f"有 {tgph_stats.failed_pages} 个 Telegraph 页面无法读取，请重试。"
        if result.incomplete_reason:
            on_progress("下载不完整，可重试", 100)
            log(result.incomplete_reason)
        elif quota_stopped:
            gb_val = result.downloaded_bytes / BYTES_PER_GB
            gb_str = f"{gb_val:.2f}" if gb_val >= 0.01 else f"{gb_val:.4f}"
            on_progress(f"已达上限自动停止（已保存 {result.saved_item_count} 项 / {gb_str} GB）", 100)
            log(
                f"已达上限自动停止！《{result.title}》已保存：{' + '.join(summary_parts) or f'{result.saved_item_count} 项'}"
                f"（{quota_reason}）"
            )
        else:
            on_progress("下载完成", 100)
            log(
                f"全部完成！《{result.title}》（{' + '.join(summary_parts) or f'{result.saved_item_count} 项'}）"
                + (
                    f" -> 已归类至「{result.classification.category}」"
                    if result.classification
                    else ""
                )
            )
        return result
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
