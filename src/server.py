from __future__ import annotations

import argparse
import importlib
import inspect
import json
import math
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, quote, unquote, urlparse

from .cart import DownloadCartStore
from .catalog import (
    extract_catalog_entries_from_post,
    find_adjacent_series_episodes,
    organize_catalog_against_library,
)
from .demo_flow import LocalInteractiveDemoEngine
from .habit_rules import HabitRuleStore
from .importers import LocalDropFolderWatcher, parse_any_dropped_input
from .intent_parser import parse_chinese_intent
from .monitor import OldPostMonitorStore, SavedMessagesSyncStore
from .offline_pack import build_real_offline_pack_candidates, plan_budget_offline_pack
from .repair import compare_version_upgrade, inspect_local_book_pages, match_local_book_against_online_manifest
from .telegraph import redact_sensitive_text
from .share_export import (
    build_redacted_achievement_card,
    build_redacted_rule_template,
    translate_error_to_actionable,
)
from .categorizer import (
    CLASSIFICATION_MODES,
    DEFAULT_CATEGORY_NAMES,
    DEFAULT_LIBRARY_ROOT,
    CategoryRule,
    default_category_rules,
    get_category_names,
    load_category_rules,
    save_category_rules,
)
from .inspector import SnapshotStore, build_locked_manifest, inspect_resource_link
from .jobs import VALID_QUOTA_ACTIONS, VALID_QUOTA_SCOPES, ConfigStore, JobManager
from .library import ComicLibrary, ComicNotFoundError, ComicRecord
from .missing_episodes import analyze_local_missing_episodes, search_missing_episode_candidates
from .packager import ComicMetadata, repackage_folder
from .parser import VALID_MEDIA_MODES, extract_links_from_text, inspect_links, parse_any_link, sanitize_filename
from .proxy_detect import detect_windows_proxy, test_proxy_connectivity
from .search import ChannelIndexStore, parse_dropped_file_content, search_across_channels
from .shortcut import DEFAULT_SHORTCUT_NAME, create_desktop_shortcut, get_windows_desktop_dir
from .smart_rules import ChannelMediaStatsStore, VALID_DOWNLOAD_SCOPES, build_confirmation_summary, compute_scope_selection
from .subscriptions import SubscriptionStore
from .tdl_engine import (
    BYTES_PER_GB,
    DownloadOptions,
    NotLoggedInError,
    QuotaExceededError,
    QuotaGuard,
    PrivateDiscussionError,
    download_comic_with_tdl,
    invalidate_tdl_session_cache,
    tdl_login_state,
    tdl_login_status_detail,
    launch_tdl_login_terminal,
    verify_tdl_session,
)
from .telethon_engine import (
    download_comic_with_telethon,
    has_telethon_session,
    is_telethon_logged_in,
    launch_telethon_login_terminal,
)
from .thumbs import ThumbnailCache

try:
    from . import trial
except ImportError:
    trial = None  # type: ignore[assignment]


PROJECT_ROOT = Path(__file__).resolve().parent.parent

CLASSIFICATION_MODE_LABELS: Dict[str, str] = {
    "smart": "智能分类（推荐）",
    "channel": "按频道分类",
    "author": "按作者分类",
    "month": "按年月分类",
}

_CONFIG_DEFAULTS: Dict[str, Any] = {
    "output_dir": str(PROJECT_ROOT / DEFAULT_LIBRARY_ROOT),
    "classification_mode": "smart",
    "proxy": "",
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
    "unknown_size_policy": "cancellable_chunk",
    "clipboard_mode": "direct",
}

_TEXT_NOVEL_EXTS = {".txt", ".md"}
_READABLE_NOVEL_EXTS = {".txt", ".md", ".epub"}

_MEDIA_MIME_MAP: Dict[str, str] = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".flv": "video/x-flv",
    ".ts": "video/mp2t",
    ".wmv": "video/x-ms-wmv",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".epub": "application/epub+zip",
    ".mobi": "application/x-mobipocket-ebook",
    ".azw3": "application/vnd.amazon.ebook",
    ".fb2": "application/x-fictionbook+xml",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".rtf": "application/rtf",
    ".pdf": "application/pdf",
    ".cbz": "application/vnd.comicbook+zip",
    ".zip": "application/zip",
    ".rar": "application/vnd.rar",
    ".7z": "application/x-7z-compressed",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

# Compiled route regexes for library & job sub-resources
_JOB_CANCEL_RE = re.compile(r"^/api/jobs/([^/]+)/cancel$")
_JOB_RETRY_RE = re.compile(r"^/api/jobs/([^/]+)/retry$")
_COMIC_THUMB_RE = re.compile(r"^/api/library/comics/([^/]+)/thumb$")
_COMIC_PAGES_RE = re.compile(r"^/api/library/comics/([^/]+)/pages$")
_COMIC_PAGE_RE = re.compile(r"^/api/library/comics/([^/]+)/page/(\d+)$")
_COMIC_FILES_RE = re.compile(r"^/api/library/comics/([^/]+)/files$")
_COMIC_FILE_RE = re.compile(r"^/api/library/comics/([^/]+)/file/(\d+)$")
_COMIC_VIDEO_RE = re.compile(r"^/api/library/comics/([^/]+)/video/(\d+)$")
_COMIC_NOVEL_RE = re.compile(r"^/api/library/comics/([^/]+)/novel/(\d+)$")
_COMIC_EPUB_CHAPTERS_RE = re.compile(r"^/api/library/comics/([^/]+)/epub/(\d+)/chapters$")
_COMIC_PROGRESS_RE = re.compile(r"^/api/library/comics/([^/]+)/reading-progress$")
_DEMO_PAGE_RE = re.compile(r"^/api/demo/page/([^/]+)/(\d+)$")
_COMIC_DOWNLOAD_RE = re.compile(r"^/api/library/comics/([^/]+)/download$")
_COMIC_MOVE_RE = re.compile(r"^/api/library/comics/([^/]+)/move$")
_COMIC_REPACKAGE_RE = re.compile(r"^/api/library/comics/([^/]+)/repackage$")
_COMIC_DELETE_RE = re.compile(r"^/api/library/comics/([^/]+)/delete$")
_COMIC_ITEM_RE = re.compile(r"^/api/library/comics/([^/]+)$")
_INSPECT_GET_RE = re.compile(r"^/api/inspect/([A-Za-z0-9_-]+)$")
_JOB_DELIVERY_RE = re.compile(r"^/api/jobs/([^/]+)/delivery$")
_JOB_RECONCILE_RE = re.compile(r"^/api/jobs/([^/]+)/reconcile$")
_JOB_RETRY_MISSING_RE = re.compile(r"^/api/jobs/([^/]+)/retry-missing$")
_JOB_REPACKAGE_RE = re.compile(r"^/api/jobs/([^/]+)/repackage$")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$", re.IGNORECASE)
_ASSET_MIME_MAP: Dict[str, str] = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".webp": "image/webp",
}


# ---------------------------------------------------------------------------
# Pure-Python ISO/IEC 18004 QR Code SVG Generator (Versions 1-5, EC-L, Byte)
# Zero external dependencies or CDN required for LAN Wi-Fi QR sharing.
# ---------------------------------------------------------------------------

_QR_SPECS: Tuple[Tuple[int, int, int, int, Optional[int]], ...] = (
    # (version, size, data_codewords, ec_codewords, alignment_center)
    (1, 21, 19, 7, None),
    (2, 25, 34, 10, 18),
    (3, 29, 55, 15, 22),
    (4, 33, 80, 20, 26),
    (5, 37, 108, 26, 30),
)


def _gf_init_tables() -> Tuple[List[int], List[int]]:
    exp = [0] * 512
    log = [0] * 256
    val = 1
    for i in range(255):
        exp[i] = val
        log[val] = i
        val <<= 1
        if val & 0x100:
            val ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, log


_GF_EXP, _GF_LOG = _gf_init_tables()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(ec_len: int) -> List[int]:
    poly = [1]
    for i in range(ec_len):
        factor = [1, _GF_EXP[i]]
        nxt = [0] * (len(poly) + 1)
        for p_idx, p_val in enumerate(poly):
            for f_idx, f_val in enumerate(factor):
                nxt[p_idx + f_idx] ^= _gf_mul(p_val, f_val)
        poly = nxt
    return poly


def _rs_remainder(data: Sequence[int], ec_len: int) -> List[int]:
    gen = _rs_generator(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = rem[i]
        if coef != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data) :]


def _qr_format_bits(mask_id: int) -> int:
    # EC level L = 0b01
    data5 = (0b01 << 3) | (mask_id & 0x7)
    rem = data5 << 10
    for bit in range(14, 9, -1):
        if (rem >> bit) & 1:
            rem ^= 0x537 << (bit - 10)
    return ((data5 << 10) | rem) ^ 0x5412


def _qr_mask_bit(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _qr_penalty(grid: List[List[bool]]) -> int:
    n = len(grid)
    score = 0
    # Rule 1: runs of 5+ identical modules in rows/cols
    for r in range(n):
        run = 1
        for c in range(1, n):
            if grid[r][c] == grid[r][c - 1]:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run = 1
    for c in range(n):
        run = 1
        for r in range(1, n):
            if grid[r][c] == grid[r - 1][c]:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run = 1
    # Rule 2: 2x2 blocks
    for r in range(n - 1):
        for c in range(n - 1):
            v = grid[r][c]
            if v == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3
    # Rule 4: balance of dark modules
    dark = sum(1 for row in grid for cell in row if cell)
    ratio = abs((dark * 100) // (n * n) - 50)
    score += (ratio // 5) * 10
    return score


def build_qr_matrix(text: str) -> List[List[bool]]:
    """Build a standard ISO/IEC 18004 QR matrix (Versions 1-5, EC-L, Byte mode)."""
    payload = (text or "").encode("utf-8")
    spec = None
    for candidate in _QR_SPECS:
        # 4 bits mode + 8 bits byte-length = 12 bits -> 2 overhead bytes
        if len(payload) <= candidate[2] - 2:
            spec = candidate
            break
    if spec is None:
        # Truncate gracefully if unusually long
        payload = payload[: _QR_SPECS[-1][2] - 2]
        spec = _QR_SPECS[-1]

    version, n, data_cw, ec_cw, align_center = spec

    # Encode bit stream: Mode 0100 + 8-bit length + bytes + terminator + padding
    bits: List[int] = [0, 1, 0, 0]
    for shift in range(7, -1, -1):
        bits.append((len(payload) >> shift) & 1)
    for b in payload:
        for shift in range(7, -1, -1):
            bits.append((b >> shift) & 1)

    max_data_bits = data_cw * 8
    term_len = min(4, max_data_bits - len(bits))
    bits.extend([0] * term_len)
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords: List[int] = []
    for i in range(0, len(bits), 8):
        byte_val = 0
        for j in range(8):
            byte_val = (byte_val << 1) | bits[i + j]
        codewords.append(byte_val)

    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < data_cw:
        codewords.append(pad_bytes[pad_idx & 1])
        pad_idx += 1

    ec = _rs_remainder(codewords, ec_cw)
    all_cw = codewords + ec
    all_bits: List[int] = []
    for cw in all_cw:
        for shift in range(7, -1, -1):
            all_bits.append((cw >> shift) & 1)

    base = [[False] * n for _ in range(n)]
    func = [[False] * n for _ in range(n)]

    def _set_func(r: int, c: int, val: bool) -> None:
        if 0 <= r < n and 0 <= c < n:
            base[r][c] = val
            func[r][c] = True

    def _draw_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < n and 0 <= c < n):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    _set_func(r, c, False)
                elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                    _set_func(r, c, True)
                else:
                    _set_func(r, c, False)

    _draw_finder(0, 0)
    _draw_finder(0, n - 7)
    _draw_finder(n - 7, 0)

    # Alignment pattern (Versions 2-5)
    if align_center is not None:
        for dr in range(-2, 3):
            for dc in range(-2, 3):
                val = max(abs(dr), abs(dc)) != 1
                _set_func(align_center + dr, align_center + dc, val)

    # Timing patterns
    for i in range(8, n - 8):
        val = (i % 2) == 0
        if not func[6][i]:
            _set_func(6, i, val)
        if not func[i][6]:
            _set_func(i, 6, val)

    # Reserve format information areas & dark module
    for i in range(9):
        if i != 6:
            _set_func(8, i, False)
            _set_func(i, 8, False)
    for i in range(n - 8, n):
        _set_func(8, i, False)
    for i in range(n - 7, n):
        _set_func(i, 8, False)
    _set_func(4 * version + 9, 8, True)

    # Place data + EC bits in standard right-to-left 2-column zigzag
    bit_idx = 0
    col = n - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        row_iter = range(n - 1, -1, -1) if upward else range(n)
        for r in row_iter:
            for dc in (0, 1):
                c = col - dc
                if not func[r][c]:
                    bit = all_bits[bit_idx] if bit_idx < len(all_bits) else 0
                    base[r][c] = bool(bit)
                    bit_idx += 1
        col -= 2
        upward = not upward

    def _apply_mask_and_format(mask_id: int) -> List[List[bool]]:
        grid = [row[:] for row in base]
        for r in range(n):
            for c in range(n):
                if not func[r][c] and _qr_mask_bit(mask_id, r, c):
                    grid[r][c] = not grid[r][c]
        fmt = _qr_format_bits(mask_id)
        # Copy 1 around top-left finder
        tl_row_cols = (0, 1, 2, 3, 4, 5, 7, 8)
        for idx, c in enumerate(tl_row_cols):
            grid[8][c] = bool((fmt >> (14 - idx)) & 1)
        tl_col_rows = (7, 5, 4, 3, 2, 1, 0)
        for idx, r in enumerate(tl_col_rows):
            grid[r][8] = bool((fmt >> (6 - idx)) & 1)
        # Copy 2 around bottom-left & top-right finders
        for idx in range(7):
            grid[n - 1 - idx][8] = bool((fmt >> (14 - idx)) & 1)
        for idx in range(8):
            grid[8][n - 8 + idx] = bool((fmt >> (7 - idx)) & 1)
        grid[4 * version + 9][8] = True
        return grid

    best_grid: Optional[List[List[bool]]] = None
    best_penalty = 10**9
    for mask_id in range(8):
        cand = _apply_mask_and_format(mask_id)
        pen = _qr_penalty(cand)
        if pen < best_penalty:
            best_penalty = pen
            best_grid = cand

    assert best_grid is not None
    return best_grid


def generate_qr_svg(text: str, *, border: int = 3) -> str:
    """Render an inline self-contained SVG QR code string with zero external dependencies."""
    matrix = build_qr_matrix(text)
    n = len(matrix)
    vb = n + border * 2
    path_parts: List[str] = []
    for r, row in enumerate(matrix):
        y = r + border
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                w = c - start
                path_parts.append(f"M{start + border} {y}h{w}v1h-{w}z")
            else:
                c += 1
    d = "".join(path_parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vb} {vb}" '
        f'shape-rendering="crispEdges" role="img" aria-label="LAN QR Code">'
        f'<rect width="{vb}" height="{vb}" fill="#ffffff"/>'
        f'<path d="{d}" fill="#111827"/>'
        f"</svg>"
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _detect_lan_ip() -> str:
    """Best-effort detection of the local Wi-Fi / LAN IPv4 address."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.3)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
    except OSError:
        pass

    try:
        _hostname, _aliases, ips = socket.gethostbyname_ex(socket.gethostname())
        for ip in ips:
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
    except OSError:
        pass

    return "127.0.0.1"


def _merge_config_defaults(cfg: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(_CONFIG_DEFAULTS)
    merged.update(cfg or {})
    return merged


def _guess_media_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _MEDIA_MIME_MAP:
        return _MEDIA_MIME_MAP[ext]
    guessed, _enc = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _parse_single_byte_range(range_header: str, file_size: int) -> Tuple[Optional[Tuple[int, int]], bool]:
    """Parse HTTP `Range: bytes=start-end` header.

    Returns `((start, end), is_valid)`:
    - `(None, True)` when no valid Range header is supplied (caller should send 200 OK).
    - `((start, end), True)` for a satisfiable byte range (caller sends 206 Partial Content).
    - `(None, False)` for an unsatisfiable byte range (caller sends 416 Range Not Satisfiable).
    """
    raw = (range_header or "").strip()
    if not raw or not raw.lower().startswith("bytes="):
        return None, True
    # Only single range is needed for HTML5 video scrubbing; ignore multi-range politely
    spec = raw.split(",", 1)[0].strip()
    m = _RANGE_RE.match(spec)
    if not m:
        return None, False
    start_s, end_s = m.group(1), m.group(2)
    if max(len(start_s), len(end_s)) > 20:
        return None, False
    if not start_s and not end_s:
        return None, False
    if file_size <= 0:
        return None, False

    if not start_s:
        # Suffix range: bytes=-500 (last 500 bytes)
        suffix_len = int(end_s)
        if suffix_len <= 0:
            return None, False
        start = max(0, file_size - suffix_len)
        end = file_size - 1
        return (start, end), True

    start = int(start_s)
    if start >= file_size:
        return None, False
    if not end_s:
        end = file_size - 1
    else:
        end = min(int(end_s), file_size - 1)
    if end < start:
        return None, False
    return (start, end), True


def _get_quota_status_compat(job_manager: JobManager, config_store: ConfigStore) -> Dict[str, Any]:
    getter = getattr(job_manager, "get_quota_status", None)
    if callable(getter):
        try:
            data = getter()
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    cfg = _merge_config_defaults(config_store.get())
    return {
        "session_bytes": 0,
        "session_gb": 0.0,
        "session_files": 0,
        "max_download_gb": float(cfg.get("max_download_gb") or 0.0),
        "max_download_files": int(cfg.get("max_download_files") or 0),
        "quota_scope": str(cfg.get("quota_scope") or "session"),
        "quota_action": str(cfg.get("quota_action") or "stop_all"),
        "quota_triggered": False,
        "quota_reason": "",
    }


def _default_clipboard_status() -> Dict[str, Any]:
    return {
        "enabled": False,
        "captured_count": 0,
        "recent": [],
        "paused_by_quota": False,
        "pause_reason": "",
    }


def _get_clipboard_watcher_compat(job_manager: Any) -> Any:
    getter = getattr(job_manager, "get_clipboard_watcher", None)
    if callable(getter):
        try:
            return getter()
        except Exception:
            return None
    return getattr(job_manager, "clipboard_watcher", None)


def _get_clipboard_status_compat(job_manager: Any) -> Dict[str, Any]:
    watcher = _get_clipboard_watcher_compat(job_manager)
    if watcher is not None:
        status_fn = getattr(watcher, "status", None)
        if callable(status_fn):
            try:
                data = status_fn()
                if isinstance(data, dict):
                    merged = _default_clipboard_status()
                    merged.update(data)
                    return merged
            except Exception:
                pass
    return _default_clipboard_status()


def _get_interrupted_count_compat(job_manager: Any) -> int:
    list_fn = getattr(job_manager, "list_interrupted_jobs", None)
    if callable(list_fn):
        try:
            items = list_fn()
            return len(items) if items is not None else 0
        except Exception:
            return 0
    try:
        jobs = job_manager.list_jobs()
        return sum(
            1
            for j in (jobs or [])
            if isinstance(j, dict) and j.get("status") == "interrupted" and j.get("resumable")
        )
    except Exception:
        return 0


def _parse_optional_int(raw: Any, field_name: str, *, allow_zero: bool = False) -> Optional[int]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValueError(f"参数 {field_name} 必须为整数")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"参数 {field_name} 必须为整数") from exc
    if allow_zero:
        if val < 0:
            raise ValueError(f"参数 {field_name} 不能为负数")
    else:
        if val <= 0:
            raise ValueError(f"参数 {field_name} 必须为正整数")
    return val


def _get_channels_module() -> Any:
    pkg = __package__ or "src"
    try:
        return importlib.import_module(f"{pkg}.channels")
    except ImportError:
        return None


def _get_trial_module() -> Any:
    if trial is not None:
        return trial
    pkg = __package__ or "src"
    try:
        return importlib.import_module(f"{pkg}.trial")
    except ImportError:
        return None


def _get_trial_status_compat(lib: ComicLibrary) -> Dict[str, Any]:
    trial_mod = _get_trial_module()
    live_url_default = str(getattr(trial_mod, "LIVE_TRIAL_TELEGRAPH_URL", "") or "") if trial_mod else ""
    count_fn = getattr(trial_mod, "count_trial_items", None) if trial_mod else None
    if callable(count_fn):
        try:
            data = count_fn(lib)
            if isinstance(data, dict):
                return {
                    "trial_count": int(data.get("trial_count") or 0),
                    "trial_ids": list(data.get("trial_ids") or []),
                    "trial_bytes": int(data.get("trial_bytes") or 0),
                    "live_url": str(data.get("live_url") or live_url_default),
                }
        except Exception:
            pass
    return {
        "trial_count": 0,
        "trial_ids": [],
        "trial_bytes": 0,
        "live_url": live_url_default,
    }


def _is_not_logged_in_exc(exc: BaseException) -> bool:
    return isinstance(exc, NotLoggedInError) or exc.__class__.__name__ == "NotLoggedInError"


def _is_missing_tdl_exc(exc: BaseException) -> bool:
    msg = str(exc or "")
    return "未找到 tdl" in msg or ("tdl.exe" in msg.lower() and ("未找到" in msg or "not found" in msg.lower()))


def _clamp_scan_limit(raw: Any, default: int = 30, maximum: int = 200) -> int:
    try:
        val = int(raw if raw not in (None, "") else default)
    except (TypeError, ValueError):
        val = default
    return max(1, min(maximum, val))


def _desktop_shortcut_exists() -> bool:
    try:
        return (get_windows_desktop_dir() / f"{DEFAULT_SHORTCUT_NAME}.lnk").is_file()
    except Exception:
        return False


def _build_content_disposition(filename: str, fallback_ext: str) -> str:
    """Build RFC 5987 / RFC 6266 UTF-8 Content-Disposition header for phone & desktop downloads."""
    clean_name = filename.replace("\r", "").replace("\n", "").strip()
    ascii_stem = re.sub(r"[^A-Za-z0-9._-]", "_", Path(clean_name).stem).strip("._-") or "comic"
    ext = Path(clean_name).suffix.lower() or f".{fallback_ext.lstrip('.')}"
    ascii_fallback = f"{ascii_stem}{ext}"
    encoded_utf8 = quote(clean_name, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_utf8}'


def _build_comic_metadata(rec: ComicRecord) -> ComicMetadata:
    return ComicMetadata(
        title=rec.title,
        series=rec.series_name or "",
        writer=rec.author or "",
        genre=rec.category or "",
        tags=rec.tags,
        web=rec.source_url or "",
        publisher=rec.channel_name or "",
        language_iso="zh",
        page_count=rec.total_pages or None,
        manga="No" if rec.category == "全彩条漫" else "YesAndRightToLeft",
    )


def _is_within_root(path: Path, root: Path, *, allow_equal: bool = True) -> bool:
    """Return True if `path` resolves inside `root` (Windows case- and drive-safe)."""
    try:
        res_path = os.path.normcase(str(path.resolve()))
        res_root = os.path.normcase(str(root.resolve()))
        common = os.path.commonpath([res_root, res_path])
    except (OSError, ValueError):
        return False
    if common != res_root:
        return False
    if not allow_equal and res_path == res_root:
        return False
    return True


def _open_in_explorer(
    target_path: str,
    allowed_roots: Sequence[Path],
    *,
    auto_create_root: Optional[Path] = None,
) -> Tuple[bool, str, int]:
    raw = (target_path or "").strip()
    if not raw:
        return False, "路径不能为空", 400
    try:
        p = Path(raw).resolve()
    except OSError:
        return False, f"无效路径：{raw}", 400

    if not any(_is_within_root(p, root, allow_equal=True) for root in allowed_roots):
        return False, "拒绝访问：仅允许打开漫画库或程序目录内的路径", 403

    if not p.exists():
        if auto_create_root is not None:
            try:
                if os.path.normcase(str(p)) == os.path.normcase(str(auto_create_root.resolve())) and p.parent.exists():
                    p.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                return False, f"创建书库目录失败：{exc}", 500
        if not p.exists():
            return False, f"路径不存在：{p}", 404
    try:
        if p.is_file():
            subprocess.Popen(["explorer.exe", f"/select,{p}"])
        else:
            subprocess.Popen(["explorer.exe", str(p)])
        return True, "已在资源管理器中打开", 200
    except Exception as exc:
        return False, f"打开失败：{exc}", 500


def _pick_port(preferred: int = 18666, host: str = "127.0.0.1") -> int:
    bind_host = host or "127.0.0.1"
    for port in (preferred, *range(18667, 18690)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((bind_host, port))
                return port
            except OSError:
                continue
    return 0


def _repackage_record(
    lib: ComicLibrary,
    rec: ComicRecord,
    *,
    make_cbz: bool,
    make_pdf: bool,
) -> Tuple[ComicRecord, Optional[Path], Optional[Path], int, bool]:
    """Generate CBZ and/or PDF for an indexed comic (from folder or CBZ fallback) and update DB."""
    if not lib.record_is_local(rec):
        raise PermissionError("打包路径超出媒体库范围")
    meta = _build_comic_metadata(rec)

    if rec.folder_path and Path(rec.folder_path).is_dir():
        res = repackage_folder(
            Path(rec.folder_path),
            make_cbz=make_cbz,
            make_pdf=make_pdf,
            metadata=meta,
        )
        updated = lib.update_comic(
            rec.id,
            cbz_path=res.cbz_path if (make_cbz and res.cbz_path) else None,
            pdf_path=res.pdf_path if (make_pdf and res.pdf_path) else None,
        )
        return updated, res.cbz_path, res.pdf_path, res.corrupt_skipped, res.comic_info_written

    # Fallback: CBZ-only comic requesting PDF export
    if make_pdf and rec.cbz_path and Path(rec.cbz_path).is_file():
        cbz_file = Path(rec.cbz_path)
        pages = lib.get_comic_pages(rec.id, extract_cbz=True)
        if not pages:
            raise FileNotFoundError("未找到可用的漫画图片页，无法导出 PDF。")
        # The cache already contains a confined, ordered set of extracted pages.
        res = repackage_folder(
            pages[0].parent,
            make_cbz=False,
            make_pdf=True,
            metadata=meta,
            output_dir=cbz_file.parent,
            output_name=cbz_file.stem,
        )
        updated = lib.update_comic(
            rec.id,
            pdf_path=res.pdf_path if res.pdf_path else None,
        )
        return updated, Path(rec.cbz_path) if make_cbz else None, res.pdf_path, res.corrupt_skipped, res.comic_info_written

    if make_cbz and not make_pdf and rec.cbz_path and Path(rec.cbz_path).is_file():
        return rec, Path(rec.cbz_path), None, 0, False

    raise FileNotFoundError("漫画图片文件夹不存在，无法重新打包。")


def _retry_job_compat(
    job_manager: JobManager,
    job_id: str,
    *,
    force_redownload: bool = True,
    engine_override: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Call `JobManager.retry_job` when available, with a safe standalone fallback."""
    retry_fn = getattr(job_manager, "retry_job", None)
    if callable(retry_fn):
        sig = inspect.signature(retry_fn)
        kwargs: Dict[str, Any] = {}
        if "force_redownload" in sig.parameters:
            kwargs["force_redownload"] = force_redownload
        if "engine_override" in sig.parameters:
            kwargs["engine_override"] = engine_override
        elif "engine" in sig.parameters and engine_override:
            kwargs["engine"] = engine_override
        retried = retry_fn(job_id, **kwargs)
        if retried is None:
            return None
        return retried.to_dict() if hasattr(retried, "to_dict") else dict(retried)

    # Fallback when running against pre-Wave2 JobManager
    jobs = job_manager.list_jobs()
    target = next((j for j in jobs if j.get("id") == job_id), None)
    if not target:
        return None
    links = extract_links_from_text(str(target.get("url") or ""))
    if not links:
        return None
    overrides: Dict[str, Any] = {"force_redownload": force_redownload}
    if engine_override:
        overrides["engine"] = engine_override
    if target.get("category"):
        overrides["category_override"] = target["category"]
    new_job = job_manager.enqueue(links[0], overrides=overrides)
    return new_job.to_dict()


# ---------------------------------------------------------------------------
# HTTP Request Handler Factory
# ---------------------------------------------------------------------------

_PRIVATE_FIELDS = frozenset({
    "project_root", "output_dir", "library_root", "config_path", "folder_path", "cbz_path",
    "pdf_path", "thumb_path", "media_files", "telethon_api_id", "telethon_api_hash", "proxy",
})


def _reader_payload(data: Any) -> Any:
    """Reader clients need HTTP resource URLs, never server filesystem paths."""
    if isinstance(data, dict):
        return {k: _reader_payload(v) for k, v in data.items() if k not in _PRIVATE_FIELDS}
    if isinstance(data, list):
        return [_reader_payload(item) for item in data]
    return data


# Applied only to a pasted batch. User-selected quotas, credentials, proxy and
# destination always stay in effect, even when switching media workflows.
PASTE_LIMIT = 500
BATCH_PROFILES = {
    "steady": dict(threads=1, limit=1, keep_folder=True, make_pdf=False, make_cbz=False),
    "album": dict(media_mode="comic", threads=1, limit=3, keep_folder=True,
                  make_cbz=True, make_pdf=False, include_archives=True, dedup_images=True),
    "video": dict(media_mode="video", threads=2, limit=2, keep_folder=True, make_pdf=False, make_cbz=False),
    "novel": dict(media_mode="novel", threads=1, limit=2, keep_folder=True, make_pdf=False, make_cbz=False),
}


def make_handler(
    project_root: Path,
    config_store: ConfigStore,
    job_manager: JobManager,
    *,
    library: Optional[ComicLibrary] = None,
    subscription_store: Optional[SubscriptionStore] = None,
    bind_host: str = "127.0.0.1",
):
    index_html_path = project_root / "web" / "index.html"
    assets_dir = (project_root / "web" / "assets").resolve()
    favicon_path = project_root / "assets" / "app.ico"
    lib_lock = threading.Lock()
    sub_lock = threading.Lock()
    repackage_lock = threading.Lock()
    browser_state_lock = threading.Lock()
    lib_cache: Dict[str, ComicLibrary] = {}
    sub_store_holder: List[Optional[SubscriptionStore]] = [subscription_store]
    browser_db_path = project_root / "data" / "browser_state.db"
    v2_stores: Dict[str, Any] = {}

    def _get_v2_stores() -> Dict[str, Any]:
        with browser_state_lock:
            if not v2_stores:
                snap = SnapshotStore(browser_db_path)
                v2_stores["snapshots"] = snap
                v2_stores["cart"] = DownloadCartStore(browser_db_path, snapshot_store=snap)
                v2_stores["media_stats"] = ChannelMediaStatsStore(browser_db_path)
                v2_stores["search_index"] = ChannelIndexStore(browser_db_path)
                v2_stores["thumbs"] = ThumbnailCache(project_root / "data" / "thumb_cache")
                v2_stores["habits"] = HabitRuleStore(browser_db_path)
                v2_stores["drop_folder"] = LocalDropFolderWatcher(browser_db_path)
                v2_stores["saved_sync"] = SavedMessagesSyncStore(browser_db_path)
                v2_stores["post_monitor"] = OldPostMonitorStore(browser_db_path)
                v2_stores["demo30"] = LocalInteractiveDemoEngine(
                    sandbox_root=project_root / "data" / "demo_sandbox",
                    isolated_sandbox=True,
                )
            return v2_stores

    def _busy_sources() -> set:
        if callable(getattr(job_manager, "active_source_keys", None)):
            return job_manager.active_source_keys()
        return {(str(j.get("chat") or "").lower(), j.get("post_id"))
                for j in job_manager.list_jobs() if j.get("status") in ("queued", "running")}

    def _get_subscription_store() -> SubscriptionStore:
        with sub_lock:
            if sub_store_holder[0] is None:
                sub_store_holder[0] = SubscriptionStore(project_root)
            return sub_store_holder[0]

    def _get_library() -> ComicLibrary:
        if library is not None:
            return library
        getter = getattr(job_manager, "get_library", None)
        if callable(getter):
            try:
                mgr_lib = getter()
                if isinstance(mgr_lib, ComicLibrary):
                    return mgr_lib
            except Exception:
                pass
        cfg = _merge_config_defaults(config_store.get())
        out_dir = str(cfg.get("output_dir") or DEFAULT_LIBRARY_ROOT).strip() or str(DEFAULT_LIBRARY_ROOT)
        try:
            key = os.path.normcase(str(Path(out_dir).resolve()))
        except OSError:
            key = os.path.normcase(out_dir)
        with lib_lock:
            cached = lib_cache.get(key)
            if cached is None:
                cached = ComicLibrary(out_dir, project_root=project_root)
                lib_cache[key] = cached
            return cached

    def _build_lan_info(server_address: Tuple[str, int]) -> Dict[str, Any]:
        cfg = _merge_config_defaults(config_store.get())
        actual_host = str(server_address[0] if server_address else bind_host or "127.0.0.1")
        port = int(server_address[1] if server_address else 18666)
        lan_ip = _detect_lan_ip()
        listening_on_lan = actual_host in ("0.0.0.0", "::", "")
        cfg_enabled = bool(cfg.get("lan_share_enabled", False))
        lan_url = f"http://{lan_ip}:{port}"
        local_url = f"http://127.0.0.1:{port}"
        return {
            "ok": True,
            "lan_ip": lan_ip,
            "port": port,
            "bind_host": actual_host,
            "lan_url": lan_url,
            "local_url": local_url,
            "lan_share_enabled": bool(cfg_enabled or listening_on_lan),
            "listening_on_lan": listening_on_lan,
            "restart_required": bool(cfg_enabled and not listening_on_lan),
            "qr_svg": generate_qr_svg(lan_url),
        }

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _is_loopback_client(self) -> bool:
            ip = str(self.client_address[0] if self.client_address else "")
            host = self.headers.get("Host", "").lower()
            return ip in ("127.0.0.1", "::1", "localhost") and bool(
                re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?", host)
            )

        def _allow_control(self) -> bool:
            origin = self.headers.get("Origin")
            if (self._is_loopback_client() and self.headers.get("Sec-Fetch-Site") != "cross-site"
                    and (not origin or origin == "http://" + self.headers.get("Host", ""))):
                return True
            self._send_json({"ok": False, "error": "仅限本机操作，局域网共享仅支持阅读和下载"}, status=403, close=True)
            return False

        def _local_record(self, lib: ComicLibrary, comic_id: str) -> Optional[ComicRecord]:
            record = lib.get_comic(comic_id)
            if not record:
                self._send_json({"ok": False, "error": "资源不存在"}, status=404)
            elif not lib.record_is_local(record):
                self._send_json({"ok": False, "error": "拒绝访问：资源路径超出媒体库范围"}, status=403)
            else:
                return record
            return None

        def _send_bytes(
            self,
            data: bytes,
            content_type: str,
            status: int = 200,
            *,
            cache_control: str = "no-store",
            extra_headers: Optional[Dict[str, str]] = None,
            head_only: bool = False,
        ) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", cache_control)
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                if not head_only and self.command != "HEAD":
                    self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

        def _send_file_stream(
            self,
            file_path: Path,
            content_type: str,
            *,
            extra_headers: Optional[Dict[str, str]] = None,
            head_only: bool = False,
            support_range: bool = False,
            cache_control: str = "private, max-age=300",
        ) -> None:
            size = int(file_path.stat().st_size)
            range_header = str(self.headers.get("Range") or "").strip() if support_range else ""
            start = 0
            end = max(0, size - 1)
            status = HTTPStatus.OK

            if support_range and range_header:
                parsed_range, is_valid = _parse_single_byte_range(range_header, size)
                if not is_valid:
                    try:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        pass
                    return
                if parsed_range is not None:
                    start, end = parsed_range
                    status = HTTPStatus.PARTIAL_CONTENT

            content_length = 0 if size == 0 else (end - start + 1)
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(content_length))
                self.send_header("Cache-Control", cache_control)
                if support_range:
                    self.send_header("Accept-Ranges", "bytes")
                    if status == HTTPStatus.PARTIAL_CONTENT:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                if head_only or content_length <= 0:
                    return
                with file_path.open("rb") as fp:
                    if start > 0:
                        fp.seek(start)
                    remaining = content_length
                    while remaining > 0:
                        chunk = fp.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

        def _send_json(self, payload: Any, status: int = 200, *, close: bool = False) -> None:
            if not self._is_loopback_client():
                payload = _reader_payload(payload)
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            # Early rejections leave the request body unread. BaseHTTPRequestHandler
            # also disables keep-alive when it sends Connection: close.
            headers = {"Connection": "close"} if close else None
            self._send_bytes(body, "application/json; charset=utf-8", status=status, extra_headers=headers)

        def _read_json(self) -> Optional[Dict[str, Any]]:
            lengths = self.headers.get_all("Content-Length") or ["0"]
            if (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,12}", lengths[0])
                    or self.headers.get("Transfer-Encoding")):
                self._send_json({"ok": False, "error": "请求长度无效。"}, status=400, close=True)
                return None
            length = int(lengths[0])
            if length > 1024 * 1024:
                self._send_json({"ok": False, "error": "请求超过 1 MiB，请分批提交。"}, status=413, close=True)
                return None
            if not length:
                return {}
            try:
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                if len(raw) == length and isinstance(data, dict):
                    if "delete_files" in data and not isinstance(data["delete_files"], bool):
                        self._send_json({"ok": False, "error": "delete_files 必须为布尔值。"}, status=400)
                        return None
                    try:
                        for key in ("max_download_gb", "max_download_files"):
                            value = data.get(key)
                            if value not in (None, ""):
                                scale = BYTES_PER_GB if key == "max_download_gb" else 1
                                if not math.isfinite(float(value) * scale):
                                    raise ValueError
                    except (ValueError, TypeError, OverflowError):
                        self._send_json({"ok": False, "error": "下载上限必须是有效数字。"}, status=400)
                        return None
                    return data
            except (ValueError, RecursionError):
                pass
            self._send_json({"ok": False, "error": "请求内容必须是完整的 JSON 对象。"}, status=400)
            return None

        def _handle_get_or_head(self, head_only: bool = False) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            local = self._is_loopback_client()

            if path in ("/", "/index.html"):
                if not index_html_path.exists():
                    self._send_json({"error": "index.html missing"}, status=500)
                    return
                data = index_html_path.read_bytes()
                self._send_bytes(data, "text/html; charset=utf-8", status=HTTPStatus.OK, head_only=head_only)
                return

            if path.startswith("/assets/"):
                rel = unquote(path[len("/assets/"):]).lstrip("/")
                if not rel or ".." in rel.split("/") or "\\" in rel:
                    self._send_json({"error": "Invalid asset path"}, status=400)
                    return
                target_asset = (assets_dir / rel).resolve()
                try:
                    target_asset.relative_to(assets_dir)
                except ValueError:
                    self._send_json({"error": "Forbidden"}, status=403)
                    return
                if not target_asset.is_file():
                    self._send_json({"error": "Asset not found"}, status=404)
                    return
                ctype = _ASSET_MIME_MAP.get(target_asset.suffix.lower(), "application/octet-stream")
                self._send_bytes(
                    target_asset.read_bytes(),
                    ctype,
                    status=HTTPStatus.OK,
                    cache_control="no-cache",
                    head_only=head_only,
                )
                return

            if path == "/favicon.ico":
                if favicon_path.is_file():
                    self._send_bytes(
                        favicon_path.read_bytes(),
                        "image/x-icon",
                        status=HTTPStatus.OK,
                        cache_control="public, max-age=86400",
                        head_only=head_only,
                    )
                else:
                    try:
                        self.send_response(HTTPStatus.NO_CONTENT)
                        self.send_header("Content-Length", "0")
                        self.send_header("Cache-Control", "public, max-age=3600")
                        self.end_headers()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        pass
                return

            if path == "/api/status":
                cfg = _merge_config_defaults(config_store.get())
                lan = _build_lan_info(self.server.server_address)
                trial_count = 0
                try:
                    lib = _get_library()
                    lib_summary = lib.library_summary()
                    trial_count = int(_get_trial_status_compat(lib).get("trial_count") or 0)
                except Exception:
                    lib_summary = None
                if local:
                    state = tdl_login_state(project_root, str(cfg.get("proxy") or ""))
                    _st_raw, state_detail = tdl_login_status_detail(project_root, str(cfg.get("proxy") or ""))
                    if state != _st_raw:
                        state_detail = ""
                else:
                    state, state_detail = "unknown", ""
                if not local:
                    cfg = {key: val for key, val in cfg.items()
                           if key not in ("telethon_api_id", "telethon_api_hash", "proxy")}
                has_telethon_cfg = bool(cfg.get("telethon_api_id") and cfg.get("telethon_api_hash"))
                telethon_ok = bool(local and is_telethon_logged_in(project_root))
                if not local:
                    telethon_state = "not_configured"
                elif telethon_ok and has_telethon_cfg:
                    telethon_state = "verified"
                elif telethon_ok:
                    telethon_state = "session_present"
                elif has_telethon_cfg:
                    telethon_state = "logged_out"
                else:
                    telethon_state = "not_configured"
                cart_summary_brief = {"total_works": 0, "checked_works": 0, "unique_selected_files": 0, "estimated_bytes": 0}
                if local:
                    try:
                        c_sum = _get_v2_stores()["cart"].get_summary(Path(str(cfg.get("output_dir") or "")))
                        cart_summary_brief = {
                            "total_works": c_sum["total_works"],
                            "checked_works": c_sum["checked_works"],
                            "unique_selected_files": c_sum["unique_selected_files"],
                            "estimated_bytes": c_sum["estimated_bytes"],
                            "unknown_size_count": c_sum["unknown_size_count"],
                            "disk_free_bytes": c_sum["disk_free_bytes"],
                            "disk_warning": c_sum["disk_warning"],
                        }
                    except Exception:
                        pass
                self._send_json(
                    {
                        "tdl_logged_in": state == "logged_in",
                        "tdl_login_state": state,
                        "tdl_login_detail": state_detail,
                        "telethon_logged_in": telethon_ok,
                        "telethon_login_state": telethon_state,
                        "detected_proxy": detect_windows_proxy() if local else "",
                        "config": cfg,
                        "project_root": str(project_root),
                        "lan": lan,
                        "library_summary": lib_summary,
                        "trial_count": trial_count,
                        "quota": _get_quota_status_compat(job_manager, config_store),
                        "clipboard": _get_clipboard_status_compat(job_manager) if local else _default_clipboard_status(),
                        "clipboard_inbox_count": len(job_manager.list_clipboard_inbox()) if (local and callable(getattr(job_manager, "list_clipboard_inbox", None))) else 0,
                        "cart_summary": cart_summary_brief,
                        "interrupted_count": _get_interrupted_count_compat(job_manager) if local else 0,
                        "read_only": not local,
                        "desktop_shortcut_exists": local and _desktop_shortcut_exists(),
                    }
                )
                return

            if path == "/api/trial/status":
                lib = _get_library()
                info = _get_trial_status_compat(lib)
                self._send_json({"ok": True, **info})
                return

            if not local and (
                path in (
                    "/api/clipboard", "/api/clipboard/inbox", "/api/channels",
                    "/api/subscriptions", "/api/cart", "/api/cart/plans",
                    "/api/thumbs/telegram", "/api/library/missing-episodes",
                    "/api/habits", "/api/schedule", "/api/drop-folder",
                    "/api/monitor/posts", "/api/saved-messages/sync", "/api/home/hub",
                )
                or path.startswith("/api/inspect")
                or path.startswith("/api/demo")
                or _JOB_DELIVERY_RE.match(path) is not None
            ):
                self._send_json({"ok": False, "error": "仅限本机访问"}, status=403)
                return

            if path == "/api/demo/status":
                self._send_json(_get_v2_stores()["demo30"].sandbox_status())
                return

            m_demo_pg = _DEMO_PAGE_RE.match(path)
            if m_demo_pg:
                dsid = unquote(m_demo_pg.group(1))
                pidx = int(m_demo_pg.group(2))
                raw_jpg = _get_v2_stores()["demo30"].read_demo_page_bytes(dsid, pidx)
                if raw_jpg is None:
                    self._send_json({"ok": False, "error": "示例页不存在或已退出示例模式"}, status=404)
                    return
                self._send_bytes(raw_jpg, "image/jpeg", status=HTTPStatus.OK, cache_control="no-store", head_only=head_only)
                return

            if path == "/api/habits":
                chat_q = (qs.get("chat") or [""])[0].strip()
                self._send_json({"ok": True, "rules": _get_v2_stores()["habits"].list_rules(chat_key=chat_q)})
                return

            if path == "/api/schedule":
                getter = getattr(job_manager, "get_schedule_config", None)
                sc = getter() if callable(getter) else {"enabled": False, "paused": False}
                self._send_json({"ok": True, "schedule": sc})
                return

            if path == "/api/drop-folder":
                self._send_json({"ok": True, **_get_v2_stores()["drop_folder"].status()})
                return

            if path == "/api/monitor/posts":
                self._send_json({"ok": True, "watched": _get_v2_stores()["post_monitor"].list_watched()})
                return

            if path == "/api/saved-messages/sync":
                sync = _get_v2_stores()["saved_sync"]
                self._send_json({"ok": True, "cursor": sync.get_cursor(), "items": sync.list_items()})
                return

            if path == "/api/home/hub":
                lib = _get_library()
                all_comics = lib.list_comics(limit=120)
                continue_reading = [
                    {**c.to_dict(include_media=False), "last_read_page": int(getattr(c, "last_read_page", 0) or 1)}
                    for c in all_comics
                    if not c.is_cover_only
                ][:4]
                needs_attention = [
                    j for j in job_manager.list_jobs()
                    if j.get("status") in ("interrupted", "error", "stopped_quota")
                ][:5]
                sync_cursor = _get_v2_stores()["saved_sync"].get_cursor()
                self._send_json(
                    {
                        "ok": True,
                        "continue_reading": continue_reading,
                        "needs_attention": needs_attention,
                        "saved_pending_count": sync_cursor["pending_count"],
                        "has_active_jobs": any(j.get("status") in ("queued", "running") for j in job_manager.list_jobs()),
                    }
                )
                return

            m_deliv = _JOB_DELIVERY_RE.match(path)
            if m_deliv:
                jid = unquote(m_deliv.group(1))
                getter = getattr(job_manager, "get_job_delivery", None)
                deliv = getter(jid) if callable(getter) else None
                if deliv is None:
                    self._send_json({"ok": False, "error": "未找到该任务"}, status=404)
                    return
                self._send_json({"ok": True, "delivery": deliv})
                return

            if path == "/api/cart":
                cfg = _merge_config_defaults(config_store.get())
                out_dir = Path(str(cfg.get("output_dir") or (project_root / DEFAULT_LIBRARY_ROOT)))
                summary = _get_v2_stores()["cart"].get_summary(out_dir)
                self._send_json({"ok": True, **summary})
                return

            if path == "/api/cart/plans":
                plans = _get_v2_stores()["cart"].list_plans()
                self._send_json({"ok": True, "plans": plans})
                return

            if path == "/api/clipboard/inbox":
                inbox = job_manager.list_clipboard_inbox() if callable(getattr(job_manager, "list_clipboard_inbox", None)) else []
                self._send_json({"ok": True, "items": inbox})
                return

            if path == "/api/library/missing-episodes":
                lib = _get_library()
                report = analyze_local_missing_episodes(lib)
                self._send_json({"ok": True, **report})
                return

            m_insp = _INSPECT_GET_RE.match(path)
            if m_insp:
                sid = m_insp.group(1)
                snap = _get_v2_stores()["snapshots"].get(sid)
                if not snap:
                    self._send_json({"ok": False, "error": "未找到该解析快照或已过期，请重新解析。"}, status=404)
                    return
                self._send_json({"ok": True, "snapshot": snap})
                return

            if path == "/api/thumbs/telegram":
                chat_q = (qs.get("chat") or [""])[0].strip()
                msg_q = (qs.get("msg_id") or ["0"])[0].strip()
                origin_q = (qs.get("origin") or ["main_post"])[0].strip()
                anchor_q = (qs.get("anchor") or ["0"])[0].strip()
                priv_q = (qs.get("private") or ["0"])[0].strip() in ("1", "true", "yes")
                if not chat_q or not msg_q.isdigit():
                    self._send_json({"ok": False, "error": "无效缩略图参数"}, status=400)
                    return
                cfg = _merge_config_defaults(config_store.get())
                tcache: ThumbnailCache = _get_v2_stores()["thumbs"]
                raw_bytes, mime = tcache.fetch_telegram_hd_thumb(
                    project_root=project_root,
                    chat=chat_q,
                    msg_id=int(msg_q),
                    is_private=priv_q,
                    anchor_post_id=int(anchor_q) if anchor_q.isdigit() else 0,
                    origin=origin_q,
                    api_id=str(cfg.get("telethon_api_id") or ""),
                    api_hash=str(cfg.get("telethon_api_hash") or ""),
                    proxy=str(cfg.get("proxy") or ""),
                )
                if not raw_bytes:
                    self._send_bytes(b"", "image/jpeg", status=HTTPStatus.NOT_FOUND, head_only=head_only)
                    return
                self._send_bytes(
                    raw_bytes,
                    mime or "image/jpeg",
                    status=HTTPStatus.OK,
                    cache_control="private, max-age=3600",
                    head_only=head_only,
                )
                return

            if path == "/api/subscriptions":
                store = _get_subscription_store()
                self._send_json({"ok": True, "subscriptions": store.list_subscriptions()})
                return

            if path == "/api/clipboard":
                clip = _get_clipboard_status_compat(job_manager)
                inbox_cnt = len(job_manager.list_clipboard_inbox()) if callable(getattr(job_manager, "list_clipboard_inbox", None)) else 0
                self._send_json(
                    {
                        **clip,
                        "inbox_count": inbox_cnt,
                        "clipboard": {**clip, "inbox_count": inbox_cnt},
                    }
                )
                return

            if path == "/api/channels":
                channels_mod = _get_channels_module()
                list_fn = getattr(channels_mod, "list_subscribed_chats", None) if channels_mod else None
                if not callable(list_fn):
                    self._send_json({"ok": False, "error": "频道列表模块暂不可用，请检查程序完整性。"}, status=503)
                    return
                cfg = _merge_config_defaults(config_store.get())
                proxy_val = (qs.get("proxy") or [""])[0].strip() or str(cfg.get("proxy") or "")
                try:
                    channels = list_fn(project_root, proxy_val)
                except Exception as exc:
                    if _is_missing_tdl_exc(exc):
                        self._send_json(
                            {
                                "ok": False,
                                "missing_tdl": True,
                                "not_logged_in": True,
                                "error": str(exc),
                            },
                            status=400,
                        )
                        return
                    if _is_not_logged_in_exc(exc):
                        self._send_json(
                            {
                                "ok": False,
                                "not_logged_in": True,
                                "error": str(exc) or "尚未登录 Telegram，请先点击右上角「扫码登录」后再拉取频道列表。",
                            },
                            status=400,
                        )
                        return
                    if isinstance(exc, ValueError):
                        self._send_json({"ok": False, "error": str(exc)}, status=400)
                        return
                    self._send_json({"ok": False, "error": f"获取已订阅频道失败：{exc}"}, status=500)
                    return
                self._send_json({"ok": True, "channels": list(channels or [])})
                return

            if path == "/api/quota":
                self._send_json(_get_quota_status_compat(job_manager, config_store))
                return

            if path == "/api/jobs":
                self._send_json(
                    {
                        "jobs": job_manager.list_jobs() if local else [],
                        "interrupted_count": _get_interrupted_count_compat(job_manager) if local else 0,
                        "quota": _get_quota_status_compat(job_manager, config_store),
                        "clipboard": _get_clipboard_status_compat(job_manager) if local else _default_clipboard_status(),
                    }
                )
                return

            if path == "/api/lan-info":
                self._send_json(_build_lan_info(self.server.server_address))
                return

            if path == "/api/categories":
                lib = _get_library()
                rules = load_category_rules(project_root=project_root, library_root=lib.library_root)
                self._send_json(
                    {
                        "ok": True,
                        "categories": [r.to_dict() for r in rules],
                        "category_names": [r.name for r in rules],
                        "classification_modes": list(CLASSIFICATION_MODES),
                        "classification_mode_labels": CLASSIFICATION_MODE_LABELS,
                        "config_path": str(lib.library_root / "categories.json"),
                    }
                )
                return

            if path == "/api/library/summary":
                lib = _get_library()
                summary = lib.library_summary()
                cat_names = get_category_names(project_root=project_root, library_root=lib.library_root)
                summary["classification_modes"] = list(CLASSIFICATION_MODES)
                summary["classification_mode_labels"] = CLASSIFICATION_MODE_LABELS
                summary["category_names"] = cat_names
                summary["default_categories"] = list(DEFAULT_CATEGORY_NAMES)
                summary["trial_count"] = int(_get_trial_status_compat(lib).get("trial_count") or 0)
                self._send_json(summary)
                return

            if path == "/api/library/duplicates":
                lib = _get_library()
                groups = lib.find_duplicate_comics()
                self._send_json({"ok": True, "groups": groups, "group_count": len(groups)})
                return

            if path == "/api/library/comics":
                lib = _get_library()
                category = (qs.get("category") or [""])[0].strip() or None
                content_type = (qs.get("content_type") or [""])[0].strip().lower() or None
                q = (qs.get("q") or [""])[0].strip() or None
                sort = (qs.get("sort") or ["newest"])[0].strip() or "newest"
                series = (qs.get("series") or [""])[0].strip() or None
                author = (qs.get("author") or [""])[0].strip() or None
                limit_raw = (qs.get("limit") or [""])[0].strip()
                offset_raw = (qs.get("offset") or ["0"])[0].strip()
                if (not re.fullmatch(r"[0-9]{0,9}", limit_raw) or not re.fullmatch(r"[0-9]{0,9}", offset_raw)
                        or len(q or "") > 512 or len((q or "").split()) > 64):
                    self._send_json({"ok": False, "error": "分页或搜索参数过长，请缩小范围。"}, status=400)
                    return
                limit = int(limit_raw or 0) or None
                offset = int(offset_raw or 0)
                compact = (qs.get("compact") or [""])[0] == "1" or not local

                comics = lib.list_comics(
                    category=category,
                    query=q,
                    sort=sort,
                    series_name=series,
                    author=author,
                    content_type=content_type,
                    limit=limit + 1 if limit else None,
                    offset=offset,
                )
                has_more = bool(limit and len(comics) > limit)
                if has_more:
                    comics.pop()
                self._send_json({
                    "ok": True, "total": len(comics), "has_more": has_more,
                    "comics": [c.to_dict(include_media=not compact and lib.record_is_local(c)) for c in comics],
                })
                return

            m_thumb = _COMIC_THUMB_RE.match(path)
            if m_thumb:
                comic_id = unquote(m_thumb.group(1))
                lib = _get_library()
                rec = self._local_record(lib, comic_id)
                if not rec:
                    return
                thumb_path = Path(rec.thumb_path) if rec.thumb_path else None
                if local and (not thumb_path or not thumb_path.is_file()):
                    thumb_path = lib.ensure_thumbnail(comic_id)
                if thumb_path and thumb_path.is_file():
                    self._send_file_stream(
                        thumb_path,
                        "image/jpeg",
                        cache_control="public, max-age=3600",
                        head_only=head_only,
                    )
                    return
                # Fallback to page 0 if thumbnail could not be generated
                page0 = lib.read_comic_page_bytes(comic_id, 0)
                if page0:
                    data, mime = page0
                    self._send_bytes(
                        data,
                        mime,
                        status=HTTPStatus.OK,
                        cache_control="public, max-age=3600",
                        head_only=head_only,
                    )
                    return
                self._send_json({"error": "无可用封面缩略图"}, status=404)
                return

            m_pages = _COMIC_PAGES_RE.match(path)
            if m_pages:
                comic_id = unquote(m_pages.group(1))
                lib = _get_library()
                rec = self._local_record(lib, comic_id)
                if not rec:
                    return
                names = lib.list_comic_page_names(comic_id)
                encoded_id = quote(comic_id, safe="")
                pages_payload = [
                    {
                        "index": idx,
                        "name": name,
                        "url": f"/api/library/comics/{encoded_id}/page/{idx}",
                    }
                    for idx, name in enumerate(names)
                ]
                recommended_mode = "webtoon" if rec.category == "全彩条漫" else "paged"
                self._send_json(
                    {
                        "ok": True,
                        "comic": rec.to_dict(),
                        "recommended_mode": recommended_mode,
                        "reading_progress": lib.get_reading_progress(comic_id),
                        "reader_context": {
                            "comic_id": rec.id,
                            "work_id": rec.id,
                            "title": rec.title,
                            "source_url": rec.source_url,
                            "cbz_path": rec.cbz_path if local else "",
                        },
                        "total": len(pages_payload),
                        "pages": pages_payload,
                    }
                )
                return

            m_page = _COMIC_PAGE_RE.match(path)
            if m_page:
                comic_id = unquote(m_page.group(1))
                page_index = int(m_page.group(2))
                lib = _get_library()
                page = lib.read_comic_page_bytes(comic_id, page_index)
                if page is None:
                    self._send_json({"error": "页面不存在"}, status=404)
                    return
                data, mime = page
                self._send_bytes(
                    data,
                    mime,
                    status=HTTPStatus.OK,
                    cache_control="private, max-age=3600",
                    head_only=head_only,
                )
                return

            m_files = _COMIC_FILES_RE.match(path)
            if m_files:
                comic_id = unquote(m_files.group(1))
                lib = _get_library()
                rec = self._local_record(lib, comic_id)
                if not rec:
                    return
                encoded_id = quote(comic_id, safe="")
                raw_files = lib.list_media_files(comic_id)
                files_payload: List[Dict[str, Any]] = []
                for item in raw_files:
                    idx = int(item.get("index", 0))
                    name = str(item.get("name") or "")
                    ext = Path(name).suffix.lower()
                    is_readable_text = ext in _READABLE_NOVEL_EXTS
                    is_epub = ext == ".epub"
                    file_url = f"/api/library/comics/{encoded_id}/file/{idx}"
                    entry = dict(item)
                    entry["url"] = file_url
                    entry["download_url"] = f"{file_url}?download=1"
                    entry["novel_url"] = (
                        f"/api/library/comics/{encoded_id}/novel/{idx}" if is_readable_text else None
                    )
                    entry["epub_chapters_url"] = (
                        f"/api/library/comics/{encoded_id}/epub/{idx}/chapters" if is_epub else None
                    )
                    entry["readable_text"] = is_readable_text
                    files_payload.append(entry)
                self._send_json(
                    {
                        "ok": True,
                        "comic": rec.to_dict(),
                        "total": len(files_payload),
                        "files": files_payload,
                    }
                )
                return

            m_prog = _COMIC_PROGRESS_RE.match(path)
            if m_prog:
                comic_id = unquote(m_prog.group(1))
                lib = _get_library()
                rec = self._local_record(lib, comic_id)
                if not rec:
                    return
                self._send_json({"ok": True, "progress": lib.get_reading_progress(comic_id)})
                return

            m_file = _COMIC_FILE_RE.match(path) or _COMIC_VIDEO_RE.match(path)
            if m_file:
                comic_id = unquote(m_file.group(1))
                file_index = int(m_file.group(2))
                lib = _get_library()
                rec = self._local_record(lib, comic_id)
                if not rec:
                    return
                target_path = lib.get_media_file_path(comic_id, file_index)
                if not target_path:
                    self._send_json({"ok": False, "error": "媒体文件不存在或不可访问"}, status=404)
                    return

                as_download = (qs.get("download") or [""])[0].strip().lower() in ("1", "true", "yes")
                extra_headers: Dict[str, str] = {}
                if as_download:
                    fallback_ext = target_path.suffix.lstrip(".") or "bin"
                    extra_headers["Content-Disposition"] = _build_content_disposition(
                        target_path.name,
                        fallback_ext,
                    )
                self._send_file_stream(
                    target_path,
                    _guess_media_mime(target_path),
                    extra_headers=extra_headers or None,
                    head_only=head_only,
                    support_range=True,
                    cache_control="private, max-age=600",
                )
                return

            m_epub_ch = _COMIC_EPUB_CHAPTERS_RE.match(path)
            if m_epub_ch:
                comic_id = unquote(m_epub_ch.group(1))
                file_index = int(m_epub_ch.group(2))
                lib = _get_library()
                rec = self._local_record(lib, comic_id)
                if not rec:
                    return
                info = lib.list_epub_chapters(comic_id, file_index)
                if info is None:
                    self._send_json({"ok": False, "error": "未找到可解析的 EPUB 章节目录"}, status=404)
                    return
                self._send_json({"ok": True, "comic": rec.to_dict(), **info})
                return

            m_novel = _COMIC_NOVEL_RE.match(path)
            if m_novel:
                comic_id = unquote(m_novel.group(1))
                file_index = int(m_novel.group(2))
                max_chars_raw = (qs.get("max_chars") or [""])[0].strip()
                max_chars = int(max_chars_raw) if max_chars_raw.isdigit() and int(max_chars_raw) > 0 else 200000
                offset_raw = (qs.get("offset") or [""])[0].strip()
                limit_raw = (qs.get("limit") or [""])[0].strip()
                encoding_raw = (qs.get("encoding") or [""])[0].strip()
                offset_val = int(offset_raw) if offset_raw.isdigit() else 0
                limit_val = int(limit_raw) if limit_raw.isdigit() and int(limit_raw) > 0 else None
                chapter_raw = (qs.get("chapter") or [""])[0].strip()
                chapter_index = 0
                if chapter_raw:
                    try:
                        chapter_index = int(chapter_raw)
                    except ValueError:
                        self._send_json({"ok": False, "error": "章节编号必须为整数"}, status=400)
                        return
                    if chapter_index < 0:
                        self._send_json({"ok": False, "error": "章节编号不能为负数"}, status=400)
                        return
                lib = _get_library()
                rec = self._local_record(lib, comic_id)
                if not rec:
                    return
                encoded_id = quote(comic_id, safe="")
                files_meta = lib.list_media_files(comic_id)
                if file_index < 0 or file_index >= len(files_meta):
                    self._send_json({"ok": False, "error": "小说文件不存在"}, status=404)
                    return
                selected_meta = files_meta[file_index]
                selected_ext = Path(str(selected_meta.get("name") or "")).suffix.lower()
                download_url = f"/api/library/comics/{encoded_id}/file/{file_index}?download=1"
                if selected_ext not in _READABLE_NOVEL_EXTS:
                    self._send_json(
                        {
                            "ok": False,
                            "error": f"当前文件（{selected_ext or '未知格式'}）不支持网页直接阅读，请下载后在电子书阅读器中打开。",
                            "file": selected_meta,
                            "download_url": download_url,
                        },
                        status=400,
                    )
                    return
                novel_data = lib.read_novel_text(
                    comic_id,
                    file_index,
                    max_chars=max_chars,
                    chapter_index=chapter_index,
                    offset=offset_val,
                    limit=limit_val,
                    encoding_override=encoding_raw,
                )
                if novel_data is None:
                    if selected_ext == ".epub":
                        epub_info = lib.list_epub_chapters(comic_id, file_index)
                        if epub_info is not None and chapter_index > 0:
                            self._send_json(
                                {
                                    "ok": False,
                                    "error": f"章节不存在（第 {chapter_index + 1} 章超出目录范围）",
                                    "chapter_count": len(epub_info.get("chapters") or []),
                                    "download_url": download_url,
                                },
                                status=404,
                            )
                            return
                        self._send_json(
                            {
                                "ok": False,
                                "error": "无法解析该 EPUB 文件（可能已损坏或无可读文本），请下载后在电子书阅读器中打开。",
                                "file": selected_meta,
                                "download_url": download_url,
                            },
                            status=400,
                        )
                        return
                    self._send_json({"ok": False, "error": "无法读取该小说文件"}, status=404)
                    return
                actual_idx = int(novel_data.get("index", file_index))
                self._send_json(
                    {
                        "ok": True,
                        "comic": rec.to_dict(),
                        "download_url": f"/api/library/comics/{encoded_id}/file/{actual_idx}?download=1",
                        **novel_data,
                    }
                )
                return

            m_dl = _COMIC_DOWNLOAD_RE.match(path)
            if m_dl:
                comic_id = unquote(m_dl.group(1))
                fmt = (qs.get("format") or ["cbz"])[0].strip().lower()
                if fmt not in ("cbz", "pdf"):
                    self._send_json({"error": "不支持的下载格式，请使用 format=cbz 或 format=pdf"}, status=400)
                    return
                lib = _get_library()
                rec = self._local_record(lib, comic_id)
                if not rec:
                    return

                target_str = rec.cbz_path if fmt == "cbz" else rec.pdf_path
                target_path: Optional[Path] = Path(target_str) if target_str else None
                if not target_path or not target_path.is_file():
                    if not local:
                        self._send_json({"ok": False, "error": f"请先在电脑端生成 {fmt.upper()}，局域网仅读取现有文件。"}, status=403)
                        return
                    try:
                        with repackage_lock:
                            # Another client may have completed this export while we waited.
                            rec = self._local_record(lib, comic_id)
                            if not rec:
                                return
                            ready = rec.cbz_path if fmt == "cbz" else rec.pdf_path
                            if ready and Path(ready).is_file():
                                target_path = Path(ready)
                            else:
                                _updated, cbz_p, pdf_p, _c, _xml = _repackage_record(
                                    lib, rec, make_cbz=(fmt == "cbz"), make_pdf=(fmt == "pdf"),
                                )
                                target_path = cbz_p if fmt == "cbz" else pdf_p
                    except Exception as exc:
                        self._send_json({"error": f"即时生成 {fmt.upper()} 失败：{exc}"}, status=500)
                        return

                if not target_path or not target_path.is_file():
                    self._send_json({"error": f"未找到可下载的 {fmt.upper()} 文件"}, status=404)
                    return

                if not _is_within_root(target_path, lib.library_root, allow_equal=False):
                    self._send_json({"error": "拒绝访问：目标文件不在漫画书库目录内"}, status=403)
                    return

                content_type = "application/vnd.comicbook+zip" if fmt == "cbz" else "application/pdf"
                disposition = _build_content_disposition(target_path.name, fmt)
                self._send_file_stream(
                    target_path,
                    content_type,
                    extra_headers={"Content-Disposition": disposition},
                    head_only=head_only,
                    support_range=True,
                )
                return

            self._send_json({"error": "Not found"}, status=404)

        def do_GET(self) -> None:
            self._handle_get_or_head(head_only=False)

        def do_HEAD(self) -> None:
            self._handle_get_or_head(head_only=True)

        def do_DELETE(self) -> None:
            if not self._allow_control():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            m_item = _COMIC_ITEM_RE.match(path)
            if m_item:
                comic_id = unquote(m_item.group(1))
                body = self._read_json()
                if body is None:
                    return
                del_files_qs = (qs.get("delete_files") or [""])[0].strip().lower() in ("1", "true", "yes")
                delete_files = bool(body.get("delete_files", del_files_qs))
                lib = _get_library()
                deleted = lib.delete_comic(comic_id, delete_files=delete_files)
                if not deleted:
                    self._send_json({"ok": False, "error": "漫画不存在"}, status=404)
                    return
                self._send_json({"ok": True, "deleted": True, "id": comic_id, "delete_files": delete_files})
                return
            self._send_json({"error": "Not found"}, status=404)

        def do_POST(self) -> None:
            if not self._allow_control():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            body = self._read_json()
            if body is None:
                return

            if path == "/api/config":
                prev_proxy = str(config_store.get().get("proxy") or "")
                updated = _merge_config_defaults(config_store.update(body))
                if str(updated.get("proxy") or "") != prev_proxy:
                    invalidate_tdl_session_cache()
                upd_live = getattr(job_manager, "update_live_quota", None)
                live_quota_reason = upd_live() if callable(upd_live) else None
                lan = _build_lan_info(self.server.server_address)
                self._send_json(
                    {
                        "ok": True,
                        "config": updated,
                        "lan": lan,
                        "quota": _get_quota_status_compat(job_manager, config_store),
                        "live_quota_triggered": bool(live_quota_reason),
                        "live_quota_reason": live_quota_reason or "",
                        "restart_required_for_lan": lan["restart_required"],
                    }
                )
                return

            if path == "/api/proxy/detect":
                detected = detect_windows_proxy()
                self._send_json({"ok": True, "proxy": detected})
                return

            if path == "/api/proxy/test":
                proxy_val = str(body.get("proxy") or config_store.get().get("proxy") or "")
                ok, msg = test_proxy_connectivity(proxy_val)
                self._send_json({"ok": ok, "message": msg})
                return

            if path == "/api/login/tdl":
                mode = str(body.get("mode") or "qr")
                proxy_val = str(body.get("proxy") or config_store.get().get("proxy") or "")
                try:
                    invalidate_tdl_session_cache()
                    launch_tdl_login_terminal(project_root, proxy_val, mode=mode)
                    self._send_json({"ok": True, "message": "已弹出登录终端窗口，请按窗口提示完成登录。"})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=500)
                return

            if path == "/api/login/tdl/verify":
                proxy_val = str(body.get("proxy") or config_store.get().get("proxy") or "")
                force_probe = bool(body.get("force", True))
                ok, msg = verify_tdl_session(project_root, proxy_val, force=force_probe)
                st_now, st_det = tdl_login_status_detail(project_root, proxy_val)
                self._send_json(
                    {
                        "ok": ok,
                        "message": msg,
                        "tdl_logged_in": ok,
                        "tdl_login_state": st_now,
                        "tdl_login_detail": st_det or msg,
                    }
                )
                return

            if path == "/api/login/telethon":
                cfg = config_store.get()
                api_id = str(body.get("telethon_api_id") or cfg.get("telethon_api_id") or "").strip()
                api_hash = str(body.get("telethon_api_hash") or cfg.get("telethon_api_hash") or "").strip()
                proxy_val = str(body.get("proxy") or cfg.get("proxy") or "")
                if not api_id or not api_hash:
                    self._send_json({"ok": False, "error": "请先填写 api_id 和 api_hash。"}, status=400)
                    return
                config_store.update({"telethon_api_id": api_id, "telethon_api_hash": api_hash})
                launch_telethon_login_terminal(project_root, api_id, api_hash, proxy_val)
                self._send_json({"ok": True, "message": "已弹出 Telethon 登录窗口，请按提示输入手机号和验证码。"})
                return

            if path in ("/api/jobs/check-duplicates", "/api/jobs"):
                try:
                    batch = inspect_links(str(body.get("links") or ""),
                                          batch_limit=PASTE_LIMIT if body.get("preview") else 5000)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                links = batch.links

            if path == "/api/jobs/check-duplicates":
                lib = _get_library()
                busy = _busy_sources()
                rows = []
                duplicates: List[Dict[str, Any]] = []
                records = lib.find_sources([(ln.chat, ln.post_id) for ln in links])
                for line, ln in zip(batch.lines, links):
                    if ln.comment_id:
                        existing = lib.has_downloaded_comment(ln.chat, ln.post_id, int(ln.comment_id))
                    else:
                        existing = records.get(ln.post_key)
                    stored = bool(existing and lib.available_source(existing))
                    if body.get("preview"):
                        rows.append({
                            "line": line, "url": ln.canonical_url, "chat": ln.chat,
                            "post": ln.post_id, "comment": ln.comment_id, "topic": ln.topic_id,
                            "kind": "article" if ln.is_telegraph else "saved" if ln.is_saved_direct
                            else "private" if ln.is_private else "public",
                            "active": ln.dedup_key in busy, "stored": stored,
                        })
                    if existing and (stored or (not body.get("preview") and lib.available_source(existing, allow_metadata=True))):
                        if not body.get("preview") or len(duplicates) < 2:
                            duplicates.append(
                                {
                                    "url": ln.canonical_url,
                                    "chat": ln.chat,
                                    "post_id": ln.post_id,
                                    "comment_id": ln.comment_id,
                                    "comic": existing.to_dict(),
                                }
                            )
                self._send_json({"ok": True, "total_links": len(links), "duplicates": duplicates,
                                 "rows": rows, "repeats": batch.repeats, "invalid": batch.invalid,
                                 "clipped": batch.clipped, "warnings": batch.warnings})
                return

            if path == "/api/clipboard":
                watcher = _get_clipboard_watcher_compat(job_manager)
                if watcher is None:
                    self._send_json(
                        {"ok": False, "error": "当前服务未启用剪贴板监听模块。"},
                        status=503,
                    )
                    return

                if "mode" in body:
                    mode_val = str(body.get("mode") or "direct").strip().lower()
                    if mode_val in ("direct", "cart"):
                        config_store.update({"clipboard_mode": mode_val})
                        if "enabled" not in body and not body.get("action"):
                            self._send_json(
                                {
                                    "ok": True,
                                    "mode": mode_val,
                                    "clipboard": _get_clipboard_status_compat(job_manager),
                                    "message": "剪贴板监听已切换为「解析进待选清单」模式" if mode_val == "cart" else "剪贴板监听已切换为「直接加入队列」模式",
                                }
                            )
                            return

                action = str(body.get("action") or "").strip().lower()
                if "ignore_own_links" in body and callable(getattr(watcher, "set_ignore_own_links", None)):
                    watcher.set_ignore_own_links(bool(body.get("ignore_own_links")))

                def _clip_payload(message: str) -> Dict[str, Any]:
                    st = _get_clipboard_status_compat(job_manager)
                    inbox_cnt = len(job_manager.list_clipboard_inbox()) if callable(getattr(job_manager, "list_clipboard_inbox", None)) else 0
                    st_full = {**st, "inbox_count": inbox_cnt}
                    return {"ok": True, **st_full, "clipboard": st_full, "message": message}

                if action == "register_own_copy":
                    txt = str(body.get("text") or "").strip()
                    reg_fn = getattr(watcher, "register_own_copy", None)
                    if callable(reg_fn) and txt:
                        reg_fn(txt)
                    self._send_json(_clip_payload("已登记本应用复制内容，自动忽略回环捕获"))
                    return
                if action == "pause":
                    pause_fn = getattr(watcher, "pause", None)
                    if callable(pause_fn):
                        pause_fn()
                    self._send_json(_clip_payload("已暂停剪贴板捕获（保留已去重记录，随时可恢复）"))
                    return
                if action == "resume":
                    resume_fn = getattr(watcher, "resume", None)
                    if callable(resume_fn):
                        resume_fn()
                    self._send_json(_clip_payload("已恢复剪贴板捕获"))
                    return
                if action == "toggle":
                    cur = _get_clipboard_status_compat(job_manager)
                    if cur.get("enabled"):
                        if cur.get("paused") and callable(getattr(watcher, "resume", None)):
                            watcher.resume()
                            self._send_json(_clip_payload("已恢复剪贴板自动监听"))
                        elif callable(getattr(watcher, "stop", None)):
                            watcher.stop()
                            self._send_json(_clip_payload("已关闭剪贴板自动监听"))
                        else:
                            self._send_json(_clip_payload("已更新剪贴板状态"))
                    else:
                        if callable(getattr(watcher, "start", None)):
                            watcher.start()
                        self._send_json(_clip_payload("已开启剪贴板自动监听"))
                    return
                if action == "clear_inbox":
                    if callable(getattr(job_manager, "clear_clipboard_inbox", None)):
                        job_manager.clear_clipboard_inbox()
                    self._send_json({**_clip_payload("已清空剪贴板待选收件箱"), "items": []})
                    return
                if action in ("clear", "clear_seen"):
                    clear_fn = getattr(watcher, "clear_seen", None)
                    if callable(clear_fn):
                        try:
                            clear_fn()
                        except Exception as exc:
                            self._send_json({"ok": False, "error": f"清空剪贴板记录失败：{exc}"}, status=500)
                            return
                    self._send_json(_clip_payload("已清空剪贴板已捕获链接记录"))
                    return

                if "enabled" in body or action in ("start", "stop"):
                    want_enable = bool(body.get("enabled")) if "enabled" in body else (action == "start")
                    try:
                        if want_enable:
                            start_fn = getattr(watcher, "start", None)
                            if callable(start_fn):
                                start_fn()
                            msg = "已开启剪贴板自动监听：复制 Telegram / Telegraph 链接将自动加入下载队列"
                        else:
                            stop_fn = getattr(watcher, "stop", None)
                            if callable(stop_fn):
                                stop_fn()
                            msg = "已关闭剪贴板自动监听"
                    except Exception as exc:
                        self._send_json({"ok": False, "error": f"切换剪贴板监听失败：{exc}"}, status=500)
                        return
                    self._send_json(_clip_payload(msg))
                    return

                if "ignore_own_links" in body:
                    self._send_json(_clip_payload("已更新自复制回环忽略设置"))
                    return

                self._send_json(
                    {"ok": False, "error": "请提供 enabled (true/false) 或 action (start/stop/pause/resume/clear_seen/clear_inbox)。"},
                    status=400,
                )
                return

            if path == "/api/channels/posts":
                channels_mod = _get_channels_module()
                fetch_fn = getattr(channels_mod, "fetch_channel_posts", None) if channels_mod else None
                if not callable(fetch_fn):
                    self._send_json({"ok": False, "error": "频道帖子拉取模块暂不可用。"}, status=503)
                    return
                chat = str(body.get("chat") or "").strip()
                if not chat:
                    self._send_json({"ok": False, "error": "请输入频道 @用户名 或频道链接。"}, status=400)
                    return
                limit = _clamp_scan_limit(body.get("limit"), default=30, maximum=200)
                try:
                    before_id = _parse_optional_int(body.get("before_id"), "before_id")
                    min_id = _parse_optional_int(body.get("min_id"), "min_id")
                    max_id = _parse_optional_int(body.get("max_id"), "max_id")
                    since_days = _parse_optional_int(body.get("since_days"), "since_days")
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                keyword = str(body.get("keyword") or "").strip()
                media_filter = str(body.get("media_filter") or "all").strip().lower() or "all"
                size_filter = str(body.get("size_filter") or "").strip().lower()
                min_resolution = str(body.get("min_resolution") or "").strip()
                date_from = body.get("date_from")
                date_to = body.get("date_to")
                min_size_mb = float(body["min_size_mb"]) if body.get("min_size_mb") not in (None, "") else None
                max_size_mb = float(body["max_size_mb"]) if body.get("max_size_mb") not in (None, "") else None
                cfg = _merge_config_defaults(config_store.get())
                proxy_val = str(body.get("proxy") or cfg.get("proxy") or "")
                lib = _get_library()
                call_kwargs: Dict[str, Any] = {
                    "limit": limit,
                    "proxy": proxy_val,
                    "library": lib,
                }
                optional_params = {
                    "before_id": before_id,
                    "keyword": keyword,
                    "media_filter": media_filter,
                    "min_id": min_id,
                    "max_id": max_id,
                    "since_days": since_days,
                    "date_from": date_from,
                    "date_to": date_to,
                    "size_filter": size_filter,
                    "min_size_mb": min_size_mb,
                    "max_size_mb": max_size_mb,
                    "min_resolution": min_resolution,
                }
                try:
                    sig = inspect.signature(fetch_fn)
                    has_var_kw = any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    )
                    for opt_k, opt_v in optional_params.items():
                        if has_var_kw or opt_k in sig.parameters:
                            call_kwargs[opt_k] = opt_v
                except (TypeError, ValueError):
                    call_kwargs.update(optional_params)
                try:
                    result = fetch_fn(project_root, chat, **call_kwargs)
                except Exception as exc:
                    if _is_missing_tdl_exc(exc):
                        self._send_json({"ok": False, "missing_tdl": True, "not_logged_in": True, "error": str(exc)}, status=400)
                        return
                    if _is_not_logged_in_exc(exc):
                        self._send_json(
                            {
                                "ok": False,
                                "not_logged_in": True,
                                "error": str(exc) or "尚未登录 Telegram，请先点击右上角「扫码登录」后再拉取频道帖子。",
                            },
                            status=400,
                        )
                        return
                    if isinstance(exc, ValueError):
                        self._send_json({"ok": False, "error": str(exc)}, status=400)
                        return
                    self._send_json({"ok": False, "error": f"获取频道帖子失败：{exc}"}, status=500)
                    return
                payload = dict(result) if isinstance(result, dict) else {"chat": chat, "posts": list(result or [])}
                payload.setdefault("oldest_post_id", None)
                payload.setdefault("has_more", False)
                try:
                    _get_v2_stores()["search_index"].upsert_posts(
                        str(payload.get("chat") or chat),
                        list(payload.get("posts") or []),
                        is_private=bool(payload.get("is_private", False)),
                    )
                except Exception:
                    pass
                self._send_json({"ok": True, **payload})
                return

            if path == "/api/channels/range":
                channels_mod = _get_channels_module()
                range_fn = getattr(channels_mod, "fetch_channel_range", None) if channels_mod else None
                if not callable(range_fn):
                    self._send_json({"ok": False, "error": "范围拉取模块暂不可用。"}, status=503)
                    return
                chat = str(body.get("chat") or "").strip()
                if not chat:
                    self._send_json({"ok": False, "error": "请先选择或输入频道。"}, status=400)
                    return
                cfg = _merge_config_defaults(config_store.get())
                proxy_val = str(body.get("proxy") or cfg.get("proxy") or "")
                try:
                    start_id = _parse_optional_int(body.get("start_id"), "start_id")
                    end_id = _parse_optional_int(body.get("end_id"), "end_id")
                    anchor_id = _parse_optional_int(body.get("anchor_id"), "anchor_id")
                    count = _clamp_scan_limit(body.get("count"), default=30, maximum=200)
                    res = range_fn(
                        project_root,
                        chat,
                        mode=str(body.get("mode") or "id"),
                        start_id=start_id,
                        end_id=end_id,
                        start_date=body.get("start_date"),
                        end_date=body.get("end_date"),
                        anchor_id=anchor_id,
                        direction=str(body.get("direction") or "before"),
                        count=count,
                        media_filter=str(body.get("media_filter") or "all"),
                        keyword=str(body.get("keyword") or ""),
                        proxy=proxy_val,
                        library=_get_library(),
                    )
                except Exception as exc:
                    if _is_missing_tdl_exc(exc):
                        self._send_json({"ok": False, "missing_tdl": True, "not_logged_in": True, "error": str(exc)}, status=400)
                        return
                    if _is_not_logged_in_exc(exc):
                        self._send_json({"ok": False, "not_logged_in": True, "error": str(exc)}, status=400)
                        return
                    if isinstance(exc, ValueError):
                        self._send_json({"ok": False, "error": str(exc)}, status=400)
                        return
                    self._send_json({"ok": False, "error": f"范围查询失败：{exc}"}, status=500)
                    return
                try:
                    _get_v2_stores()["search_index"].upsert_posts(
                        str(res.get("chat") or chat),
                        list(res.get("posts") or []),
                        is_private=bool(res.get("is_private", False)),
                    )
                except Exception:
                    pass
                self._send_json({"ok": True, **res})
                return

            if path == "/api/subscriptions":
                chat = str(body.get("chat") or "").strip()
                if not chat:
                    self._send_json({"ok": False, "error": "请输入频道 @用户名 或频道链接。"}, status=400)
                    return
                title = str(body.get("title") or "").strip()
                default_category = str(body.get("default_category") or "").strip()
                raw_media_mode = str(body.get("media_mode") or "").strip().lower()
                try:
                    last_seen_post_id = _parse_optional_int(
                        body.get("last_seen_post_id"), "last_seen_post_id", allow_zero=True
                    )
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                store = _get_subscription_store()
                if raw_media_mode:
                    media_mode = raw_media_mode
                else:
                    existing_sub = store.get_subscription(chat)
                    media_mode = str((existing_sub or {}).get("media_mode") or "all").strip().lower() or "all"
                raw_kw = body.get("keywords")
                kw_list = [str(x).strip() for x in (raw_kw.split(",") if isinstance(raw_kw, str) else (raw_kw or [])) if str(x).strip()] if raw_kw is not None else None
                raw_ex = body.get("exclude_keywords")
                ex_list = [str(x).strip() for x in (raw_ex.split(",") if isinstance(raw_ex, str) else (raw_ex or [])) if str(x).strip()] if raw_ex is not None else None
                min_res = str(body.get("min_resolution") or "").strip().upper() if "min_resolution" in body else None
                auto_act = str(body.get("auto_action") or "").strip().lower() if "auto_action" in body else None
                try:
                    sub_kwargs: Dict[str, Any] = {
                        "title": title,
                        "default_category": default_category,
                        "media_mode": media_mode,
                        "last_seen_post_id": last_seen_post_id,
                    }
                    if kw_list is not None:
                        sub_kwargs["keywords"] = kw_list
                    if ex_list is not None:
                        sub_kwargs["exclude_keywords"] = ex_list
                    if min_res is not None:
                        sub_kwargs["min_resolution"] = min_res
                    if auto_act is not None:
                        sub_kwargs["auto_action"] = auto_act
                    if "paused" in body:
                        sub_kwargs["paused"] = bool(body.get("paused"))
                    sub = store.add_subscription(chat, **sub_kwargs)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"添加频道追更订阅失败：{exc}"}, status=500)
                    return
                self._send_json(
                    {
                        "ok": True,
                        "subscription": sub,
                        "subscriptions": store.list_subscriptions(),
                    }
                )
                return

            if path == "/api/subscriptions/toggle":
                chat = str(body.get("chat") or "").strip()
                if not chat:
                    self._send_json({"ok": False, "error": "请指定要切换暂停状态的频道。"}, status=400)
                    return
                store = _get_subscription_store()
                cur_sub = store.get_subscription(chat)
                if cur_sub is None:
                    self._send_json({"ok": False, "error": f"未找到订阅频道：{chat}"}, status=404)
                    return
                want_paused = bool(body["paused"]) if "paused" in body else (not bool(cur_sub.get("paused", False)))
                updated = store.set_paused(chat, want_paused)
                self._send_json(
                    {
                        "ok": True,
                        "subscription": updated,
                        "subscriptions": store.list_subscriptions(),
                    }
                )
                return

            if path == "/api/subscriptions/remove":
                chat = str(body.get("chat") or "").strip()
                if not chat:
                    self._send_json({"ok": False, "error": "请指定要移除的频道。"}, status=400)
                    return
                store = _get_subscription_store()
                removed = store.remove_subscription(chat)
                self._send_json(
                    {
                        "ok": True,
                        "removed": bool(removed),
                        "chat": chat,
                        "subscriptions": store.list_subscriptions(),
                    }
                )
                return

            if path == "/api/subscriptions/check":
                chat = str(body.get("chat") or "").strip() or None
                limit_per_channel = _clamp_scan_limit(
                    body.get("limit_per_channel") if body.get("limit_per_channel") not in (None, "") else body.get("limit"),
                    default=20,
                    maximum=200,
                )
                cfg = _merge_config_defaults(config_store.get())
                proxy_val = str(body.get("proxy") or cfg.get("proxy") or "")
                advance_cursor = bool(body.get("advance_cursor", False))
                read_only_flag = bool(body["read_only"]) if "read_only" in body else (not advance_cursor)
                if read_only_flag:
                    advance_cursor = False
                lib = _get_library()
                store = _get_subscription_store()
                try:
                    res = store.check_updates(
                        chat=chat,
                        limit_per_channel=limit_per_channel,
                        proxy=proxy_val,
                        library=lib,
                        advance_cursor=advance_cursor,
                        read_only=read_only_flag,
                    )
                except Exception as exc:
                    if _is_missing_tdl_exc(exc):
                        self._send_json({"ok": False, "missing_tdl": True, "not_logged_in": True, "error": str(exc)}, status=400)
                        return
                    if _is_not_logged_in_exc(exc):
                        self._send_json(
                            {
                                "ok": False,
                                "not_logged_in": True,
                                "error": str(exc) or "尚未登录 Telegram，请先点击右上角「扫码登录」后再检查频道更新。",
                            },
                            status=400,
                        )
                        return
                    if isinstance(exc, ValueError):
                        self._send_json({"ok": False, "error": str(exc)}, status=400)
                        return
                    self._send_json({"ok": False, "error": f"检查频道追更更新失败：{exc}"}, status=500)
                    return
                self._send_json(
                    {
                        "ok": True,
                        **res,
                        "subscriptions": store.list_subscriptions(),
                    }
                )
                return

            if path == "/api/saved-messages/scan":
                channels_mod = _get_channels_module()
                scan_fn = getattr(channels_mod, "fetch_saved_messages", None) if channels_mod else None
                if not callable(scan_fn):
                    self._send_json({"ok": False, "error": "收藏夹扫描模块暂不可用。"}, status=503)
                    return
                limit = _clamp_scan_limit(body.get("limit"), default=30, maximum=200)
                cfg = _merge_config_defaults(config_store.get())
                proxy_val = str(body.get("proxy") or cfg.get("proxy") or "")
                lib = _get_library()
                try:
                    result = scan_fn(project_root, limit=limit, proxy=proxy_val, library=lib)
                except Exception as exc:
                    if _is_missing_tdl_exc(exc):
                        self._send_json({"ok": False, "missing_tdl": True, "not_logged_in": True, "error": str(exc)}, status=400)
                        return
                    if _is_not_logged_in_exc(exc):
                        self._send_json(
                            {
                                "ok": False,
                                "not_logged_in": True,
                                "error": str(exc) or "尚未登录 Telegram，请先点击右上角「扫码登录」后再扫描收藏夹。",
                            },
                            status=400,
                        )
                        return
                    if isinstance(exc, ValueError):
                        self._send_json({"ok": False, "error": str(exc)}, status=400)
                        return
                    self._send_json({"ok": False, "error": f"扫描 Telegram 收藏夹失败：{exc}"}, status=500)
                    return
                payload = dict(result) if isinstance(result, dict) else {"items": list(result or [])}
                raw_items = list(payload.get("items") or [])
                normalized_saved: List[Dict[str, Any]] = []
                for it in raw_items:
                    row = dict(it)
                    row.setdefault("forward_source", None)
                    row.setdefault("cannot_trace_source", bool(row.get("is_direct_saved") and not row.get("forward_source")))
                    row.setdefault(
                        "untraceable_reason",
                        "收藏夹直存媒体无原帖出处，仅可处理收藏夹内原件" if row["cannot_trace_source"] else "",
                    )
                    normalized_saved.append(row)
                payload["items"] = normalized_saved
                if bool(body.get("sync_cursor", True)):
                    try:
                        sync_res = _get_v2_stores()["saved_sync"].ingest_scan_results(normalized_saved)
                        payload["sync"] = {
                            "new_count": len(sync_res.get("new_items") or []),
                            "edited_count": len(sync_res.get("edited_items") or []),
                            "skipped_duplicate": int(sync_res.get("skipped_duplicate") or 0),
                            "last_scanned_msg_id": int(sync_res.get("last_scanned_msg_id") or 0),
                        }
                    except Exception:
                        pass
                self._send_json({"ok": True, **payload})
                return

            if path == "/api/quota/reset":
                reset_fn = getattr(job_manager, "reset_session_quota", None)
                if callable(reset_fn):
                    quota = reset_fn()
                else:
                    quota = _get_quota_status_compat(job_manager, config_store)
                self._send_json({"ok": True, "quota": quota, "message": "已清零本轮下载计数"})
                return

            if path == "/api/shortcut/desktop":
                force_icon = bool(body.get("force_icon", False))
                try:
                    lnk_path = create_desktop_shortcut(project_root, force_icon=force_icon)
                    self._send_json(
                        {
                            "ok": True,
                            "path": str(lnk_path),
                            "desktop_shortcut_exists": True,
                            "message": f"已在桌面生成快捷方式：{lnk_path}",
                        }
                    )
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"生成桌面快捷方式失败：{exc}"}, status=500)
                return

            if path == "/api/trial/diagnostics":
                trial_mod = _get_trial_module()
                diag_fn = getattr(trial_mod, "run_diagnostics", None) if trial_mod else None
                if not callable(diag_fn):
                    self._send_json({"ok": False, "error": "环境体检模块暂不可用，请检查程序完整性。"}, status=503)
                    return
                lib = _get_library()
                try:
                    result = diag_fn(project_root, config_store, lib)
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"环境体检失败：{exc}"}, status=500)
                    return
                payload = dict(result) if isinstance(result, dict) else {}
                self._send_json({"ok": True, **payload})
                return

            if path == "/api/trial/seed":
                trial_mod = _get_trial_module()
                seed_fn = getattr(trial_mod, "seed_trial_library", None) if trial_mod else None
                if not callable(seed_fn):
                    self._send_json({"ok": False, "error": "试用体验库模块暂不可用，请检查程序完整性。"}, status=503)
                    return
                make_cbz = bool(body.get("make_cbz", True))
                make_pdf = bool(body.get("make_pdf", True))
                lib = _get_library()
                try:
                    result = seed_fn(lib, make_cbz=make_cbz, make_pdf=make_pdf)
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"生成全能体验库失败：{exc}"}, status=500)
                    return
                payload = dict(result) if isinstance(result, dict) else {}
                payload.setdefault("ok", True)
                self._send_json(payload)
                return

            if path == "/api/trial/live-download":
                trial_mod = _get_trial_module()
                live_fn = getattr(trial_mod, "start_live_trial_download", None) if trial_mod else None
                if not callable(live_fn):
                    self._send_json({"ok": False, "error": "实网试跑模块暂不可用，请检查程序完整性。"}, status=503)
                    return
                mode = str(body.get("mode") or "full").strip().lower() or "full"
                if mode not in ("full", "quota_demo"):
                    self._send_json(
                        {"ok": False, "error": "不支持的试跑模式，请使用 full 或 quota_demo。"},
                        status=400,
                    )
                    return
                proxy_val = str(config_store.get().get("proxy") or "")
                try:
                    result = live_fn(job_manager, mode=mode, proxy=proxy_val)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"启动实网试跑失败：{exc}"}, status=500)
                    return
                payload = dict(result) if isinstance(result, dict) else {}
                payload.setdefault("ok", True)
                self._send_json(payload)
                return

            if path == "/api/trial/cleanup":
                trial_mod = _get_trial_module()
                cleanup_fn = getattr(trial_mod, "cleanup_trial_items", None) if trial_mod else None
                if not callable(cleanup_fn):
                    self._send_json({"ok": False, "error": "试用清理模块暂不可用，请检查程序完整性。"}, status=503)
                    return
                lib = _get_library()
                try:
                    result = cleanup_fn(lib, job_manager)
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"清空试用数据失败：{exc}"}, status=500)
                    return
                payload = dict(result) if isinstance(result, dict) else {}
                payload.setdefault("ok", True)
                self._send_json(payload)
                return

            if path == "/api/jobs":
                profile = str(body.get("batch_profile") or "")
                if profile and profile not in BATCH_PROFILES:
                    self._send_json({"ok": False, "error": "未知下载方案。"}, status=400)
                    return
                if body.get("preview"):
                    selected = body.get("selected")
                    if (not isinstance(selected, list) or not selected or len(selected) > len(links)
                            or any(type(i) is not int or not 0 <= i < len(links) for i in selected)):
                        self._send_json({"ok": False, "error": "请重新预览并勾选要下载的帖子。"}, status=400)
                        return
                    links = [links[i] for i in sorted(set(selected))]
                if not links:
                    self._send_json(
                        {
                            "ok": False,
                            "error": (
                                "未识别到有效的 Telegram 或 Telegraph 链接。"
                                "请复制帖子链接（如 https://t.me/频道名/1234、范围链接 https://t.me/频道名/100-120、"
                                "私密链接 https://t.me/c/123456/789 或 https://telegra.ph/...）。"
                            ),
                        },
                        status=400,
                    )
                    return

                option_keys = (
                    "include_cover",
                    "only_images_and_comics",
                    "include_archives",
                    "only_main_uploader",
                    "dedup_images",
                    "skip_downloaded",
                    "make_cbz",
                    "make_pdf",
                    "keep_folder",
                    "engine",
                    "classification_mode",
                    "use_takeout",
                    "media_mode",
                    "max_download_gb",
                    "max_download_files",
                    "quota_scope",
                    "quota_action",
                )
                patch: Dict[str, Any] = {}
                for k in option_keys:
                    if k not in body:
                        continue
                    v = body[k]
                    if k == "media_mode":
                        val = str(v or "all").strip().lower()
                        if val in VALID_MEDIA_MODES:
                            patch[k] = val
                    elif k == "quota_scope":
                        val = str(v or "session").strip().lower()
                        if val in VALID_QUOTA_SCOPES:
                            patch[k] = val
                    elif k == "quota_action":
                        val = str(v or "stop_all").strip().lower()
                        if val in VALID_QUOTA_ACTIONS:
                            patch[k] = val
                    elif k == "max_download_gb":
                        try:
                            patch[k] = max(0.0, float(v if v not in (None, "") else 0.0))
                        except (TypeError, ValueError):
                            pass
                    elif k == "max_download_files":
                        try:
                            patch[k] = max(0, int(float(v if v not in (None, "") else 0)))
                        except (TypeError, ValueError):
                            pass
                    else:
                        patch[k] = v
                if patch and not profile:
                    config_store.update(patch)

                requested = len(links)
                custom_title = str(body.get("custom_title") or "").strip() if len(links) == 1 else ""
                category_override = str(body.get("category_override") or "").strip()
                force_redownload = bool(body.get("force_redownload", False))

                overrides: Dict[str, Any] = dict(patch)
                if profile:
                    overrides.update(BATCH_PROFILES[profile])
                if body.get("preview"):
                    busy = _busy_sources()
                    links = [ln for ln in links if ln.dedup_key not in busy]
                    if not force_redownload and patch.get("skip_downloaded", config_store.get().get("skip_downloaded", True)):
                        lib = _get_library()
                        existing = lib.find_sources([ln.post_key for ln in links])
                        filtered_links = []
                        for ln in links:
                            if ln.comment_id:
                                if lib.has_downloaded_comment(ln.chat, ln.post_id, int(ln.comment_id)):
                                    continue
                                filtered_links.append(ln)
                            else:
                                if ln.post_key in existing and lib.available_source(existing[ln.post_key]):
                                    continue
                                filtered_links.append(ln)
                        links = filtered_links
                    if callable(getattr(job_manager, "active_source_keys", None)):
                        overrides["skip_active"] = True
                if custom_title:
                    overrides["custom_title"] = custom_title
                if category_override and category_override not in ("auto", "自动", "自动智能分类"):
                    overrides["category_override"] = category_override
                if force_redownload:
                    overrides["force_redownload"] = True
                idem_key = str(body.get("idempotency_key") or "").strip()
                if idem_key:
                    overrides["idempotency_key"] = idem_key
                enqueue_many = getattr(job_manager, "enqueue_many", None)
                try:
                    if callable(enqueue_many):
                        queued = enqueue_many(links, overrides=overrides)
                    else:
                        queued = [job_manager.enqueue(ln, overrides=overrides) for ln in links]
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"任务入队持久化失败（草稿已保留）：{exc}"}, status=500)
                    return
                created = [job.to_dict() for job in queued]

                self._send_json(
                    {
                        "ok": True,
                        "count": len(created),
                        "skipped": requested - len(created),
                        "jobs": created,
                        "quota": _get_quota_status_compat(job_manager, config_store),
                    }
                )
                return

            if path == "/api/jobs/clear":
                removed = job_manager.clear_finished()
                self._send_json({"ok": True, "removed": removed})
                return

            if path == "/api/jobs/resume-interrupted":
                resume_fn = getattr(job_manager, "resume_interrupted_jobs", None)
                if not callable(resume_fn):
                    self._send_json({"ok": True, "resumed": 0, "jobs": []})
                    return
                try:
                    res = list(resume_fn() or [])
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"恢复中断队列失败：{exc}"}, status=500)
                    return
                self._send_json({"ok": True, "resumed": len(res), "jobs": res})
                return

            m_cancel = _JOB_CANCEL_RE.match(path)
            if m_cancel:
                job_id = unquote(m_cancel.group(1))
                ok = job_manager.cancel_job(job_id)
                self._send_json({"ok": ok})
                return

            m_retry = _JOB_RETRY_RE.match(path)
            if m_retry:
                job_id = unquote(m_retry.group(1))
                force_redownload = bool(body.get("force_redownload", True))
                engine_override = body.get("engine_override")
                if engine_override is None and body.get("engine"):
                    engine_override = body.get("engine")
                if engine_override is not None:
                    engine_override = str(engine_override).strip() or None
                try:
                    retried = _retry_job_compat(
                        job_manager,
                        job_id,
                        force_redownload=force_redownload,
                        engine_override=engine_override,
                    )
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"重试任务失败：{exc}"}, status=500)
                    return
                if not retried:
                    self._send_json({"ok": False, "error": f"未找到可重试的任务：{job_id}"}, status=404)
                    return
                self._send_json({"ok": True, "job": retried})
                return

            if path == "/api/open-folder":
                lib = _get_library()
                cfg = _merge_config_defaults(config_store.get())
                target = str(body.get("path") or cfg.get("output_dir") or lib.library_root)
                ok, msg, status_code = _open_in_explorer(
                    target,
                    allowed_roots=(lib.library_root, project_root),
                    auto_create_root=lib.library_root,
                )
                self._send_json({"ok": ok, "message": msg}, status=status_code)
                return

            if path == "/api/categories":
                lib = _get_library()
                cfg_path = lib.library_root / "categories.json"
                if body.get("reset"):
                    defaults = default_category_rules()
                    save_category_rules(cfg_path, defaults)
                    self._send_json(
                        {
                            "ok": True,
                            "categories": [r.to_dict() for r in defaults],
                            "config_path": str(cfg_path),
                            "message": "已恢复默认分类规则",
                        }
                    )
                    return

                raw_rules = body.get("categories")
                if not isinstance(raw_rules, list) or not raw_rules:
                    self._send_json({"ok": False, "error": "categories 必须为非空数组"}, status=400)
                    return

                parsed_rules: List[CategoryRule] = []
                seen_names = set()
                for item in raw_rules:
                    if not isinstance(item, dict):
                        continue
                    rule = CategoryRule.from_dict(item)
                    if not rule.name or rule.name in seen_names:
                        continue
                    seen_names.add(rule.name)
                    parsed_rules.append(rule)

                if not parsed_rules:
                    self._send_json({"ok": False, "error": "未解析到有效的分类规则"}, status=400)
                    return
                if "未分类" not in seen_names:
                    parsed_rules.append(CategoryRule(name="未分类", priority=0))

                save_category_rules(cfg_path, parsed_rules)
                reloaded = load_category_rules(project_root=project_root, library_root=lib.library_root)
                self._send_json(
                    {
                        "ok": True,
                        "categories": [r.to_dict() for r in reloaded],
                        "config_path": str(cfg_path),
                        "message": "分类规则已保存",
                    }
                )
                return

            if path == "/api/library/cleanup":
                lib = _get_library()
                max_age_raw = body.get("max_age_seconds")
                max_age_seconds: Optional[float] = None
                if max_age_raw not in (None, ""):
                    try:
                        val = float(max_age_raw)
                        if val > 0:
                            max_age_seconds = val
                    except (TypeError, ValueError):
                        self._send_json({"ok": False, "error": "max_age_seconds 必须为数字"}, status=400)
                        return
                stats = lib.cleanup_cache(max_age_seconds=max_age_seconds)
                self._send_json({"ok": True, **stats})
                return

            if path == "/api/library/scan":
                lib = _get_library()
                prune_missing = bool(body.get("prune_missing", False))
                result = lib.scan_library(prune_missing=prune_missing)
                self._send_json({"ok": True, **result, "summary": lib.library_summary()})
                return

            if path == "/api/library/organize":
                lib = _get_library()
                cfg = _merge_config_defaults(config_store.get())
                mode = str(body.get("mode") or cfg.get("classification_mode") or "smart").strip()
                dry_run = bool(body.get("dry_run", False))
                scan_first = bool(body.get("scan_first", True))
                result = lib.auto_organize_uncategorized(
                    mode=mode,
                    dry_run=dry_run,
                    scan_first=scan_first,
                )
                self._send_json({"ok": True, **result, "summary": lib.library_summary()})
                return

            m_move = _COMIC_MOVE_RE.match(path)
            if m_move:
                comic_id = unquote(m_move.group(1))
                new_category = str(body.get("category") or body.get("new_category") or "").strip()
                if not new_category:
                    self._send_json({"ok": False, "error": "请指定目标分类名称"}, status=400)
                    return
                new_series = body.get("series_name")
                if new_series is None and "new_series_name" in body:
                    new_series = body.get("new_series_name")
                keep_series = bool(body.get("keep_series", True))

                lib = _get_library()
                try:
                    updated = lib.move_comic_category(
                        comic_id,
                        new_category,
                        new_series_name=str(new_series) if new_series is not None else None,
                        keep_series=keep_series,
                    )
                except ComicNotFoundError:
                    self._send_json({"ok": False, "error": "漫画不存在"}, status=404)
                    return
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"移动分类失败：{exc}"}, status=500)
                    return
                self._send_json({"ok": True, "comic": updated.to_dict()})
                return

            m_repack = _COMIC_REPACKAGE_RE.match(path)
            if m_repack:
                comic_id = unquote(m_repack.group(1))
                make_cbz = bool(body.get("make_cbz", False))
                make_pdf = bool(body.get("make_pdf", False))
                if not make_cbz and not make_pdf:
                    self._send_json({"ok": False, "error": "请至少选择生成 CBZ 或 PDF"}, status=400)
                    return
                lib = _get_library()
                rec = self._local_record(lib, comic_id)
                if not rec:
                    return
                try:
                    with repackage_lock:
                        updated, cbz_p, pdf_p, corrupt_skipped, xml_written = _repackage_record(
                            lib, rec, make_cbz=make_cbz, make_pdf=make_pdf,
                        )
                except FileNotFoundError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"重新打包失败：{exc}"}, status=500)
                    return
                self._send_json(
                    {
                        "ok": True,
                        "comic": updated.to_dict(),
                        "cbz_path": str(cbz_p) if cbz_p else None,
                        "pdf_path": str(pdf_p) if pdf_p else None,
                        "corrupt_skipped": corrupt_skipped,
                        "comic_info_written": xml_written,
                    }
                )
                return

            m_del = _COMIC_DELETE_RE.match(path)
            if m_del:
                comic_id = unquote(m_del.group(1))
                delete_files = bool(body.get("delete_files", False))
                lib = _get_library()
                deleted = lib.delete_comic(comic_id, delete_files=delete_files)
                if not deleted:
                    self._send_json({"ok": False, "error": "漫画不存在"}, status=404)
                    return
                self._send_json({"ok": True, "deleted": True, "id": comic_id, "delete_files": delete_files})
                return

            # ------------------------------------------------------------------
            # v2 Visual Resource Browser APIs (Inspector, Cart, Search, Import, Missing Episodes)
            # ------------------------------------------------------------------

            if path == "/api/inspect":
                raw_url = str(body.get("url") or "").strip()
                demo = bool(body.get("demo", False))
                if not raw_url and not demo:
                    self._send_json({"ok": False, "error": "请输入要解析的 Telegram / Telegraph 链接。"}, status=400)
                    return
                cfg = _merge_config_defaults(config_store.get())
                out_dir = Path(str(cfg.get("output_dir") or (project_root / DEFAULT_LIBRARY_ROOT)))
                stores = _get_v2_stores()
                req_scope = str(body.get("scope") or "").strip() or None
                sel_senders = body.get("selected_senders") if isinstance(body.get("selected_senders"), list) else None
                inc_cover = bool(body.get("include_cover_with_comments", False))
                raw_cursor = body.get("resume_cursor")
                try:
                    resume_cursor = int(raw_cursor) if raw_cursor not in (None, "", 0, "0") else None
                except (TypeError, ValueError):
                    resume_cursor = None
                try:
                    snap = inspect_resource_link(
                        raw_url or "trial://qingkong",
                        project_root=project_root,
                        output_dir=out_dir,
                        proxy=str(body.get("proxy") or cfg.get("proxy") or ""),
                        engine=str(body.get("engine") or cfg.get("engine") or "auto"),
                        telethon_api_id=str(cfg.get("telethon_api_id") or ""),
                        telethon_api_hash=str(cfg.get("telethon_api_hash") or ""),
                        classification_mode=str(cfg.get("classification_mode") or "smart"),
                        library=_get_library(),
                        snapshot_store=stores["snapshots"],
                        media_stats_store=stores["media_stats"],
                        thumb_cache=stores["thumbs"],
                        requested_scope=req_scope,
                        selected_senders=sel_senders,
                        include_cover_with_comments=inc_cover,
                        resume_cursor=resume_cursor,
                        demo=demo,
                    )
                except Exception as exc:
                    if _is_missing_tdl_exc(exc):
                        self._send_json({"ok": False, "missing_tdl": True, "not_logged_in": True, "error": str(exc)}, status=400)
                        return
                    if _is_not_logged_in_exc(exc):
                        self._send_json({"ok": False, "not_logged_in": True, "error": str(exc)}, status=400)
                        return
                    if isinstance(exc, ValueError):
                        self._send_json({"ok": False, "error": str(exc)}, status=400)
                        return
                    self._send_json({"ok": False, "error": f"在线解析失败：{exc}"}, status=500)
                    return
                self._send_json({"ok": True, "snapshot": snap})
                return

            if path == "/api/inspect/batch":
                raw_text = str(body.get("text") or "")
                raw_urls = body.get("urls") if isinstance(body.get("urls"), list) else []
                retry_url = str(body.get("retry_url") or "").strip()
                if retry_url and not raw_text and not raw_urls:
                    raw_text = retry_url
                if raw_urls and not raw_text:
                    raw_text = "\n".join(str(u) for u in raw_urls if str(u).strip())
                if not raw_text.strip():
                    self._send_json({"ok": False, "error": "请粘贴至少 1 条链接或包含链接的文本。"}, status=400)
                    return

                max_range = max(1, min(200, int(body.get("max_range_expand") or 200)))
                budget = max(1, min(200, int(body.get("budget") or 50)))
                source_file = str(body.get("source_file") or "")

                cfg = _merge_config_defaults(config_store.get())
                proxy_val = str(body.get("proxy") or cfg.get("proxy") or "")
                tdl_st = tdl_login_state(project_root, proxy_val)
                tdl_logged_in = (tdl_st == "logged_in")

                candidates: List[Dict[str, Any]] = []
                errors: List[Dict[str, Any]] = []
                seen_keys: Dict[str, int] = {}
                range_capped = False
                range_cap_note = ""
                budget_stopped = False
                budget_reason = ""
                total_raw = 0
                dup_count = 0
                needs_login_count = 0

                # Extract line-by-line so invalid fragments keep exact line numbers without dropping valid links!
                for line_no, raw_line in enumerate(raw_text.splitlines(), 1):
                    s = raw_line.strip()
                    if not s or s.startswith(("#", "//", ";")):
                        continue
                    total_raw += 1
                    batch_line = inspect_links(s, max_expand=max_range)
                    if batch_line.clipped > 0:
                        range_capped = True
                        range_cap_note = (
                            f"第 {line_no} 行区间展开已达安全上限 {max_range} 条（超出 {batch_line.clipped} 条已截断提示，绝不静默丢弃）。"
                        )
                    if not batch_line.links:
                        errors.append(
                            {
                                "line": line_no,
                                "source_file": source_file,
                                "raw": s[:200],
                                "reason": "未识别有效 Telegram / Telegraph 链接（已保留其余有效链接）",
                            }
                        )
                        continue
                    for ln in batch_line.links:
                        dedup_id = f"{'tg' if not ln.is_telegraph else 'tl'}:{ln.chat.lower()}:{ln.post_id}:{ln.comment_id or 0}:{'s' if ln.is_single else 'f'}"
                        if dedup_id in seen_keys:
                            dup_count += 1
                            candidates.append(
                                {
                                    "url": ln.canonical_url,
                                    "canonical_url": ln.canonical_url,
                                    "source_line": line_no,
                                    "source_file": source_file,
                                    "chat": ln.chat,
                                    "post_id": ln.post_id,
                                    "is_private": bool(ln.is_private),
                                    "is_telegraph": bool(ln.is_telegraph),
                                    "status": "duplicate",
                                    "duplicate_reason": f"与第 {seen_keys[dedup_id]} 行重复",
                                    "title": ln.canonical_url,
                                }
                            )
                            continue
                        unique_so_far = len(seen_keys)
                        if unique_so_far >= budget:
                            budget_stopped = True
                            budget_reason = f"单批预检已达到请求预算上限（{budget} 条），已明确停止并保留前 {budget} 条；可分批继续。"
                            break
                        seen_keys[dedup_id] = line_no
                        needs_login = (not ln.is_telegraph) and (not tdl_logged_in)
                        if needs_login:
                            needs_login_count += 1
                        candidates.append(
                            {
                                "url": ln.canonical_url,
                                "canonical_url": ln.canonical_url,
                                "source_line": line_no,
                                "source_file": source_file,
                                "chat": ln.chat,
                                "post_id": ln.post_id,
                                "is_private": bool(ln.is_private),
                                "is_telegraph": bool(ln.is_telegraph),
                                "status": "needs_login" if needs_login else "ready",
                                "duplicate_reason": "",
                                "error": "需要先登录 Telegram 后再在线解析该链接（私密链接绝不外发搜索）" if needs_login else "",
                                "title": f"{'私有频道 ' if ln.is_private else ''}{ln.chat} #{ln.post_id}" if not ln.is_telegraph else ln.canonical_url,
                            }
                        )
                    if budget_stopped:
                        break

                ready_or_login = [c for c in candidates if c["status"] in ("ready", "needs_login")]
                self._send_json(
                    {
                        "ok": True,
                        "candidates": candidates,
                        "errors": errors,
                        "counts": {
                            "candidates": len(ready_or_login),
                            "duplicates": dup_count,
                            "invalid": len(errors),
                            "needs_login": needs_login_count,
                            "total_raw": total_raw,
                        },
                        "budget_stopped": budget_stopped,
                        "budget_reason": budget_reason,
                        "range_capped": range_capped,
                        "range_cap_note": range_cap_note,
                        "private_forwarded_to_search": False,
                    }
                )
                return

            if path == "/api/inspect/scope":
                sid = str(body.get("snapshot_id") or "").strip()
                scope = str(body.get("scope") or "").strip()
                stores = _get_v2_stores()
                snap = stores["snapshots"].get(sid)
                if not snap:
                    self._send_json({"ok": False, "error": "解析快照不存在或已过期，请重新解析。"}, status=404)
                    return
                if scope and scope not in VALID_DOWNLOAD_SCOPES:
                    self._send_json({"ok": False, "error": f"不支持的下载范围：{scope}"}, status=400)
                    return
                inc_cover_flag = bool(body.get("include_cover_with_comments", False))
                selection = compute_scope_selection(
                    snap.get("items") or [],
                    scope=scope or str(snap.get("default_scope") or "post_and_comments"),
                    target_post_id=int(snap.get("post_id") or 0),
                    target_comment_id=snap.get("comment_id"),
                    selected_senders=body.get("selected_senders") if isinstance(body.get("selected_senders"), list) else None,
                    custom_item_ids=body.get("selected_item_ids") if isinstance(body.get("selected_item_ids"), list) else None,
                    include_downloaded=bool(body.get("include_downloaded", False)),
                    include_duplicates=bool(body.get("include_duplicates", False)),
                    include_suspected_ads=bool(body.get("include_suspected_ads", False)),
                    include_cover_with_comments=inc_cover_flag,
                    include_external_articles=bool(body.get("include_external_articles", False)),
                )
                conf_sum = build_confirmation_summary(
                    snap.get("items") or [],
                    selection.get("selected_item_ids") or [],
                    scope=str(selection.get("scope") or ""),
                    include_cover=inc_cover_flag,
                )
                self._send_json({"ok": True, "snapshot_id": sid, "selection": selection, "confirmation_summary": conf_sum})
                return

            if path == "/api/inspect/direct-download":
                sid = str(body.get("snapshot_id") or "").strip()
                selected_ids = body.get("selected_item_ids")
                if not sid or not isinstance(selected_ids, list) or not selected_ids:
                    self._send_json({"ok": False, "error": "请先勾选至少 1 个文件再下载。"}, status=400)
                    return
                stores = _get_v2_stores()
                snap = stores["snapshots"].get(sid)
                if not snap:
                    self._send_json({"ok": False, "error": "解析快照不存在，请重新解析后再确认下载。"}, status=404)
                    return
                if snap.get("is_demo"):
                    self._send_json(
                        {
                            "ok": False,
                            "is_demo": True,
                            "error": "当前为免登录演示预览数据；可点击「加入待下载」体验清单流程，或登录 Telegram 后解析真实链接下载。",
                        },
                        status=400,
                    )
                    return
                scope = str(body.get("scope") or "custom_files")
                scope_override = str(body.get("scope_override") or "").strip()
                confirm_main_only = bool(body.get("confirm_main_only", False))
                follow_sequels = bool(body.get("follow_sequels", False))
                selected_sequel_urls = body.get("selected_sequel_urls") if isinstance(body.get("selected_sequel_urls"), list) else []
                # T01 guard: unverified comments require explicit scope_override="main_only" + confirm_main_only=true!
                if (
                    snap.get("scope_verified") is False
                    and not (scope_override == "main_only" or confirm_main_only)
                    and not any(
                        str(it.get("origin") or "") == "comment"
                        for it in (snap.get("items") or [])
                        if str(it.get("item_id") or "") in {str(x) for x in selected_ids}
                    )
                    and scope in ("post_and_comments", "main_post", "")
                ):
                    self._send_json(
                        {
                            "ok": False,
                            "requires_main_only_confirm": True,
                            "scope_verified": False,
                            "error": str(snap.get("unverified_headline") or "评论区未核实") + "。请先重试评论，或显式确认「仅存主帖」。",
                        },
                        status=400,
                    )
                    return
                custom_title = str(body.get("custom_title") or "").strip()
                category_override = str(body.get("category_override") or "").strip()
                manifest = build_locked_manifest(
                    snap,
                    selected_ids,
                    scope=scope,
                    scope_override=scope_override,
                    confirm_main_only=confirm_main_only,
                    follow_sequels=follow_sequels,
                    selected_sequel_urls=selected_sequel_urls,
                    custom_title=custom_title,
                    category_override=category_override,
                )
                if not manifest["items"]:
                    self._send_json({"ok": False, "error": "所选文件不在当前锁定快照中，请重新核对。"}, status=400)
                    return
                link = parse_any_link(str(snap.get("canonical_url") or ""))
                if link is None:
                    self._send_json({"ok": False, "error": "链接格式无效。"}, status=400)
                    return
                overrides: Dict[str, Any] = {
                    "locked_manifest": manifest,
                    "scope": manifest["scope"],
                    "manifest_hash": manifest["manifest_hash"],
                    "force_redownload": True,
                }
                if custom_title:
                    overrides["custom_title"] = custom_title
                elif snap.get("title"):
                    overrides["custom_title"] = str(snap["title"])
                if category_override and category_override not in ("auto", "自动", "自动智能分类"):
                    overrides["category_override"] = category_override
                profile = str(body.get("batch_profile") or "")
                if profile and profile in BATCH_PROFILES:
                    overrides.update(BATCH_PROFILES[profile])
                job = job_manager.enqueue(link, overrides=overrides)
                self._send_json(
                    {
                        "ok": True,
                        "job": job.to_dict(),
                        "locked_count": len(manifest["items"]),
                        "manifest_hash": manifest["manifest_hash"],
                    }
                )
                return

            if path == "/api/cart/add":
                sid = str(body.get("snapshot_id") or "").strip()
                selected_ids = body.get("selected_item_ids")
                stores = _get_v2_stores()
                snap = stores["snapshots"].get(sid) if sid else (body.get("snapshot") if isinstance(body.get("snapshot"), dict) else None)
                if not snap:
                    self._send_json({"ok": False, "error": "未找到解析快照，请重新解析后再加入待下载清单。"}, status=404)
                    return
                if not isinstance(selected_ids, list) or not selected_ids:
                    selected_ids = list((snap.get("selection") or {}).get("selected_item_ids") or [])
                cfg = _merge_config_defaults(config_store.get())
                out_dir = Path(str(cfg.get("output_dir") or (project_root / DEFAULT_LIBRARY_ROOT)))
                try:
                    entry = stores["cart"].add_or_update(
                        snap,
                        selected_ids,
                        scope=str(body.get("scope") or (snap.get("selection") or {}).get("scope") or "custom_files"),
                        scope_override=str(body.get("scope_override") or "").strip(),
                        confirm_main_only=bool(body.get("confirm_main_only", False)),
                        follow_sequels=bool(body.get("follow_sequels", False)),
                        selected_sequel_urls=body.get("selected_sequel_urls") if isinstance(body.get("selected_sequel_urls"), list) else (),
                        custom_title=str(body.get("custom_title") or ""),
                        category_override=str(body.get("category_override") or ""),
                        checked=bool(body.get("checked", True)),
                        cart_id=str(body.get("cart_id") or "") or None,
                    )
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                summary = stores["cart"].get_summary(out_dir)
                self._send_json({"ok": True, "entry": entry, "cart": summary})
                return

            if path == "/api/cart/undo":
                stores = _get_v2_stores()
                cfg = _merge_config_defaults(config_store.get())
                out_dir = Path(str(cfg.get("output_dir") or (project_root / DEFAULT_LIBRARY_ROOT)))
                res = stores["cart"].undo_last()
                self._send_json(
                    {**res, "cart": stores["cart"].get_summary(out_dir)},
                    status=200 if res.get("ok") else 400,
                )
                return

            if path == "/api/cart/toggle":
                stores = _get_v2_stores()
                cfg = _merge_config_defaults(config_store.get())
                out_dir = Path(str(cfg.get("output_dir") or (project_root / DEFAULT_LIBRARY_ROOT)))
                if body.get("all") is True:
                    stores["cart"].toggle_all(bool(body.get("checked", True)))
                else:
                    cid = str(body.get("cart_id") or "").strip()
                    if not cid:
                        self._send_json({"ok": False, "error": "请指定 cart_id。"}, status=400)
                        return
                    stores["cart"].toggle_entry(cid, bool(body.get("checked", True)))
                self._send_json({"ok": True, "cart": stores["cart"].get_summary(out_dir)})
                return

            if path == "/api/cart/remove":
                stores = _get_v2_stores()
                cfg = _merge_config_defaults(config_store.get())
                out_dir = Path(str(cfg.get("output_dir") or (project_root / DEFAULT_LIBRARY_ROOT)))
                if body.get("all") is True:
                    removed = stores["cart"].clear(checked_only=bool(body.get("checked_only", False)))
                else:
                    cid = str(body.get("cart_id") or "").strip()
                    if not cid:
                        self._send_json({"ok": False, "error": "请指定 cart_id。"}, status=400)
                        return
                    removed = 1 if stores["cart"].remove_entry(cid) else 0
                self._send_json({"ok": True, "removed": removed, "cart": stores["cart"].get_summary(out_dir)})
                return

            if path == "/api/cart/refresh":
                cid = str(body.get("cart_id") or "").strip()
                stores = _get_v2_stores()
                entry = stores["cart"].get_entry(cid)
                if not entry:
                    self._send_json({"ok": False, "error": "未找到对应的待下载条目。"}, status=404)
                    return
                cfg = _merge_config_defaults(config_store.get())
                out_dir = Path(str(cfg.get("output_dir") or (project_root / DEFAULT_LIBRARY_ROOT)))
                try:
                    fresh = inspect_resource_link(
                        entry["canonical_url"],
                        project_root=project_root,
                        output_dir=out_dir,
                        proxy=str(cfg.get("proxy") or ""),
                        engine=str(cfg.get("engine") or "auto"),
                        telethon_api_id=str(cfg.get("telethon_api_id") or ""),
                        telethon_api_hash=str(cfg.get("telethon_api_hash") or ""),
                        classification_mode=str(cfg.get("classification_mode") or "smart"),
                        library=_get_library(),
                        snapshot_store=stores["snapshots"],
                        media_stats_store=stores["media_stats"],
                        thumb_cache=stores["thumbs"],
                        demo=str(entry.get("snapshot_id") or "").startswith("demo_"),
                    )
                    drift = stores["cart"].record_drift_check(cid, fresh)
                except Exception as exc:
                    if _is_missing_tdl_exc(exc):
                        self._send_json({"ok": False, "missing_tdl": True, "not_logged_in": True, "error": str(exc)}, status=400)
                        return
                    if _is_not_logged_in_exc(exc):
                        self._send_json({"ok": False, "not_logged_in": True, "error": str(exc)}, status=400)
                        return
                    self._send_json({"ok": False, "error": f"刷新核对失败：{exc}"}, status=500)
                    return
                self._send_json(
                    {
                        "ok": True,
                        "drift": drift,
                        "source_diff": drift,
                        "requires_reconfirm": bool(drift.get("requires_reconfirm", drift.get("has_drift", False))),
                        "fresh_snapshot": fresh,
                        "cart": stores["cart"].get_summary(out_dir),
                    }
                )
                return

            if path == "/api/cart/commit":
                stores = _get_v2_stores()
                cfg = _merge_config_defaults(config_store.get())
                out_dir = Path(str(cfg.get("output_dir") or (project_root / DEFAULT_LIBRARY_ROOT)))
                profile = str(body.get("batch_profile") or "")
                if profile and profile not in BATCH_PROFILES:
                    self._send_json({"ok": False, "error": "未知下载方案。"}, status=400)
                    return
                try:
                    payloads, report = stores["cart"].prepare_commit_payloads(
                        out_dir, preserve_logical_slots=True,
                        allow_disk_override=bool(body.get("allow_disk_override", False)),
                        allow_drift_override=bool(body.get("allow_drift_override", False)),
                    )
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return

                # Separate demo items vs real Telegram/Telegraph items
                demo_skipped = 0
                created_jobs: List[Dict[str, Any]] = []
                committed_real_ids: List[str] = []
                entry_by_id = {e["cart_id"]: e for e in report.get("entries") or [] if e.get("checked")}
                entry_by_url = {e["canonical_url"]: e for e in report.get("entries") or [] if e.get("checked")}
                for ln, overrides in payloads:
                    cid_hint = str(overrides.get("cart_id") or "")
                    e_meta = entry_by_id.get(cid_hint) or entry_by_url.get(ln.canonical_url)
                    if e_meta and e_meta.get("is_demo"):
                        demo_skipped += 1
                        continue
                    if profile:
                        overrides = {**overrides, **BATCH_PROFILES[profile]}
                    job = job_manager.enqueue(ln, overrides=overrides)
                    created_jobs.append(job.to_dict())
                    if e_meta:
                        committed_real_ids.append(e_meta["cart_id"])

                if not created_jobs and demo_skipped > 0:
                    self._send_json(
                        {
                            "ok": False,
                            "is_demo": True,
                            "error": f"已选中的 {demo_skipped} 部作品为演示数据；请登录 Telegram 后解析真实链接加入清单即可开始下载。",
                        },
                        status=400,
                    )
                    return

                if bool(body.get("remove_committed", True)):
                    for cid in committed_real_ids:
                        stores["cart"].remove_entry(cid)

                self._send_json(
                    {
                        "ok": True,
                        "count": len(created_jobs),
                        "demo_skipped": demo_skipped,
                        "excluded_duplicates": report["excluded_duplicates"],
                        "jobs": created_jobs,
                        "cart": stores["cart"].get_summary(out_dir),
                    }
                )
                return

            if path == "/api/cart/plans/save":
                stores = _get_v2_stores()
                name = str(body.get("name") or "").strip()
                plan = stores["cart"].save_plan(name=name)
                export_payload = stores["cart"].export_plan_payload(name=plan["name"])
                self._send_json(
                    {
                        "ok": True,
                        "plan": plan,
                        "export_payload": export_payload,
                        "plans": stores["cart"].list_plans(),
                    }
                )
                return

            if path == "/api/cart/plans/load":
                pid = str(body.get("plan_id") or "").strip()
                if not pid:
                    self._send_json({"ok": False, "error": "请指定方案 ID。"}, status=400)
                    return
                stores = _get_v2_stores()
                cfg = _merge_config_defaults(config_store.get())
                out_dir = Path(str(cfg.get("output_dir") or (project_root / DEFAULT_LIBRARY_ROOT)))
                try:
                    cnt = stores["cart"].load_plan(pid, replace=bool(body.get("replace", False)))
                except KeyError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=404)
                    return
                self._send_json({"ok": True, "imported": cnt, "cart": stores["cart"].get_summary(out_dir)})
                return

            if path == "/api/cart/plans/delete":
                pid = str(body.get("plan_id") or "").strip()
                stores = _get_v2_stores()
                deleted = stores["cart"].delete_plan(pid)
                self._send_json({"ok": True, "deleted": deleted, "plans": stores["cart"].list_plans()})
                return

            if path == "/api/cart/plans/import":
                payload = body.get("plan") if isinstance(body.get("plan"), dict) else body
                stores = _get_v2_stores()
                cfg = _merge_config_defaults(config_store.get())
                out_dir = Path(str(cfg.get("output_dir") or (project_root / DEFAULT_LIBRARY_ROOT)))
                try:
                    cnt = stores["cart"].import_plan_payload(payload, replace=bool(body.get("replace", False)))
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                self._send_json({"ok": True, "imported": cnt, "cart": stores["cart"].get_summary(out_dir)})
                return

            if path == "/api/search":
                keyword = str(body.get("keyword") or "").strip()
                if not keyword:
                    self._send_json({"ok": False, "error": "请输入搜索关键词。"}, status=400)
                    return
                chats = body.get("chats") if isinstance(body.get("chats"), list) else None
                cfg = _merge_config_defaults(config_store.get())
                stores = _get_v2_stores()
                try:
                    res = search_across_channels(
                        keyword,
                        project_root=project_root,
                        chats=chats,
                        media_filter=str(body.get("media_filter") or "all"),
                        limit=_clamp_scan_limit(body.get("limit"), default=50, maximum=200),
                        live_scan=bool(body.get("live_scan", True)),
                        proxy=str(body.get("proxy") or cfg.get("proxy") or ""),
                        telethon_api_id=str(cfg.get("telethon_api_id") or ""),
                        telethon_api_hash=str(cfg.get("telethon_api_hash") or ""),
                        library=_get_library(),
                        index_store=stores["search_index"],
                    )
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"资源搜索失败：{exc}"}, status=500)
                    return
                self._send_json({"ok": True, **res})
                return

            if path == "/api/import/file":
                filename = str(body.get("filename") or "dropped.txt").strip()
                content = str(body.get("content") or "")
                raw_b64 = str(body.get("content_base64") or "").strip()
                raw_bytes: Optional[bytes] = None
                if raw_b64:
                    import base64 as _b64
                    try:
                        raw_bytes = _b64.b64decode(raw_b64, validate=True)
                    except Exception:
                        self._send_json({"ok": False, "error": "图片 Base64 数据无效。"}, status=400)
                        return
                if not content.strip() and not raw_bytes:
                    self._send_json({"ok": False, "error": "文件内容为空。"}, status=400)
                    return
                try:
                    parsed_res = parse_any_dropped_input(filename, content, raw_bytes=raw_bytes)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                self._send_json({"ok": bool(parsed_res.get("ok", True)), **parsed_res})
                return

            if path in ("/api/demo30/start", "/api/demo/start"):
                scenario = str(body.get("scenario") or "album_120").strip()
                demo_eng = _get_v2_stores()["demo30"]
                sess = demo_eng.start_session(scenario)
                self._send_json(
                    {
                        "ok": True,
                        "isolated_sandbox": True,
                        "writes_real_library": False,
                        "writes_real_jobs": False,
                        "session": sess,
                    }
                )
                return

            if path in ("/api/demo30/run", "/api/demo/run"):
                sid = str(body.get("session_id") or "").strip()
                if not sid:
                    self._send_json({"ok": False, "error": "缺少演示 session_id"}, status=400)
                    return
                res = _get_v2_stores()["demo30"].execute_step(
                    sid,
                    selected_group_ids=body.get("selected_group_ids") if isinstance(body.get("selected_group_ids"), list) else None,
                    file_limit=int(body.get("file_limit") or 0),
                    simulate_page73_damage=bool(body.get("simulate_page73_damage", True)),
                    repair_missing_only=bool(body.get("repair_missing_only", False)),
                    lift_quota=bool(body.get("lift_quota", False)),
                )
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path in ("/api/demo30/cleanup", "/api/demo/exit"):
                sid = str(body.get("session_id") or "").strip()
                demo_eng = _get_v2_stores()["demo30"]
                res = demo_eng.cleanup_session(sid) if sid else demo_eng.exit_all_sessions()
                self._send_json(res)
                return

            if path == "/api/intent/parse":
                text = str(body.get("text") or "").strip()
                trust = str(body.get("trust_level") or "user_input").strip()
                res = parse_chinese_intent(text, trust_level=trust)
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path == "/api/intent/execute":
                text = str(body.get("text") or "").strip()
                trust = str(body.get("trust_level") or "user_input").strip()
                parsed_intent = parse_chinese_intent(text, trust_level=trust)
                if not parsed_intent.get("ok"):
                    self._send_json(parsed_intent, status=400)
                    return

                constraints = parsed_intent.get("constraints") or {}
                plan = parsed_intent.get("plan") or {}
                action = str(constraints.get("action") or "")
                dry_run = bool(parsed_intent.get("dry_run", False))
                source = str(constraints.get("source") or "")
                cfg = _merge_config_defaults(config_store.get())
                proxy_val = str(body.get("proxy") or cfg.get("proxy") or "")
                lib = _get_library()

                # 1. Read-only update check ("只看有哪些更新，不要下载") -> REAL SubscriptionStore.check_updates(advance_cursor=False)
                if dry_run or action == "check_updates_only":
                    store = _get_subscription_store()
                    try:
                        chk = store.check_updates(
                            chat=str(body.get("chat") or "").strip() or None,
                            limit_per_channel=_clamp_scan_limit(body.get("limit_per_channel"), default=20, maximum=100),
                            proxy=proxy_val,
                            library=lib,
                            advance_cursor=False,
                            read_only=True,
                        )
                        self._send_json(
                            {
                                "ok": True,
                                "action": "check_updates_only",
                                "real_checked": True,
                                "advance_cursor": False,
                                "cursor_advanced": False,
                                "enqueued_count": 0,
                                "media_requests": 0,
                                "model_used": False,
                                "outbound_calls": 0,
                                "plan": plan,
                                "candidates": list(chk.get("new_posts") or []),
                                "errors": list(chk.get("errors") or []),
                                "searched_scope": chk.get("searched_scope") or "",
                                "result": chk,
                            }
                        )
                    except Exception as exc:
                        self._send_json(
                            {
                                "ok": False,
                                "action": "check_updates_only",
                                "real_checked": True,
                                "retryable": True,
                                "advance_cursor": False,
                                "cursor_advanced": False,
                                "enqueued_count": 0,
                                "media_requests": 0,
                                "model_used": False,
                                "outbound_calls": 0,
                                "plan": plan,
                                "candidates": [],
                                "error": redact_sensitive_text(str(exc)),
                            },
                            status=200,
                        )
                    return

                # 2. Yesterday / time-window favorites filter ("昨天收藏的漫画，只收没下过的")
                if source == "saved_messages":
                    saved_items = (
                        list(body.get("saved_items"))
                        if isinstance(body.get("saved_items"), list)
                        else _get_v2_stores()["saved_sync"].list_items()
                    )
                    tr = constraints.get("date_range") or {}
                    start_ts = int(tr.get("start_ts") or 0)
                    end_ts = int(tr.get("end_ts") or 0)
                    only_undl = bool(constraints.get("only_undownloaded", False))
                    want_types = set(constraints.get("media_types") or [])
                    filtered = []
                    for it in saved_items:
                        msg_date = int(it.get("date") or it.get("msg_date") or 0)
                        if start_ts > 0 and msg_date > 0 and msg_date < start_ts:
                            continue
                        if end_ts > 0 and msg_date > 0 and msg_date > end_ts:
                            continue
                        if only_undl and bool(it.get("already_downloaded")):
                            continue
                        if want_types and "comic" in want_types:
                            ms = str(it.get("media_summary") or it.get("title") or "").lower()
                            if "视频" in ms and "图" not in ms and "漫" not in ms:
                                continue
                        filtered.append(it)
                    self._send_json(
                        {
                            "ok": True,
                            "action": "filter_saved_messages",
                            "real_checked": True,
                            "advance_cursor": False,
                            "enqueued_count": 0,
                            "media_requests": 0,
                            "model_used": False,
                            "outbound_calls": 0,
                            "time_window": tr,
                            "plan": plan,
                            "candidates": filtered,
                        }
                    )
                    return

                # 3. Commute / budget offline pack ("2 GB 通勤包") -> real library + reading progress + remaining quota
                if action == "offline_pack":
                    budget_bytes = int(constraints.get("budget_bytes") or 0) or (2 * BYTES_PER_GB)
                    quota_st = _get_quota_status_compat(job_manager, config_store)
                    cart_entries = _get_v2_stores()["cart"].list_entries() if hasattr(_get_v2_stores()["cart"], "list_entries") else []
                    real_pack = build_real_offline_pack_candidates(
                        lib,
                        quota_status=quota_st,
                        reading_progress=lib.list_all_reading_progress(),
                        cart_entries=cart_entries,
                    )
                    eff_budget = budget_bytes
                    if real_pack.get("remaining_quota_bytes"):
                        eff_budget = min(eff_budget, int(real_pack["remaining_quota_bytes"]))
                    planned = plan_budget_offline_pack(
                        real_pack["candidates"],
                        budget_bytes=eff_budget,
                        max_files=int(constraints.get("max_files") or 0),
                        keep_originals_only=True,
                    )
                    self._send_json(
                        {
                            "ok": True,
                            "action": "offline_pack",
                            "real_checked": True,
                            "used_real_sources": True,
                            "demo_fallback_used": False,
                            "enqueued_count": 0,
                            "media_requests": 0,
                            "model_used": False,
                            "outbound_calls": 0,
                            "plan": plan,
                            "candidates": planned.get("selected") or [],
                            "offline_pack": planned,
                        }
                    )
                    return

                self._send_json(
                    {
                        "ok": True,
                        "action": action,
                        "preview_only": True,
                        "real_checked": True,
                        "advance_cursor": False,
                        "enqueued_count": 0,
                        "media_requests": 0,
                        "model_used": False,
                        "outbound_calls": 0,
                        "plan": plan,
                        "parsed": parsed_intent,
                        "candidates": [],
                    }
                )
                return

            if path == "/api/catalog/organize":
                post_text = str(body.get("text") or "")
                entities = body.get("entities") if isinstance(body.get("entities"), list) else ()
                buttons = body.get("inline_buttons") if isinstance(body.get("inline_buttons"), list) else ()
                extracted = extract_catalog_entries_from_post(
                    post_text,
                    entities=entities,
                    inline_buttons=buttons,
                    source_chat=str(body.get("source_chat") or ""),
                    max_links=min(200, max(1, int(body.get("max_links") or 200))),
                )
                organized = organize_catalog_against_library(
                    extracted["entries"],
                    library=_get_library(),
                    access_map=body.get("access_map") if isinstance(body.get("access_map"), dict) else None,
                    series_name=str(body.get("series_name") or ""),
                )
                self._send_json({"ok": True, "extracted": extracted, "organized": organized, **organized})
                return

            if path == "/api/catalog/adjacent":
                title = str(body.get("title") or "").strip()
                posts = body.get("posts") if isinstance(body.get("posts"), list) else []
                res = find_adjacent_series_episodes(
                    title,
                    posts,
                    target_post_id=int(body.get("post_id") or 0),
                )
                self._send_json({"ok": True, **res})
                return

            if path == "/api/repair/inspect":
                local_path_raw = str(body.get("local_path") or "").strip()
                if not local_path_raw:
                    self._send_json({"ok": False, "error": "请指定本地旧漫画 CBZ 或文件夹路径。"}, status=400)
                    return
                lib = _get_library()
                try:
                    raw_p = Path(local_path_raw)
                    # Reject symlinks / Windows reparse points / junctions pointing outside allowed roots (T21)
                    if raw_p.is_symlink():
                        self._send_json({"ok": False, "error": "安全拦截：禁止通过符号链接或目录联接访问本地路径。"}, status=403)
                        return
                    try:
                        lst = os.lstat(str(raw_p))
                        if getattr(lst, "st_file_attributes", 0) & 0x400:
                            self._send_json({"ok": False, "error": "安全拦截：禁止通过 Windows 目录联接访问本地路径。"}, status=403)
                            return
                    except OSError:
                        pass
                    p = raw_p.resolve()
                    allowed_roots = (lib.library_root.resolve(), project_root.resolve())
                    if not any(p.is_relative_to(r) for r in allowed_roots):
                        self._send_json({"ok": False, "error": "安全拦截：仅允许检查媒体库或项目目录内的本地漫画文件。"}, status=403)
                        return
                except OSError:
                    self._send_json({"ok": False, "error": "路径无效。"}, status=400)
                    return
                local_info = inspect_local_book_pages(p)
                if not local_info.get("ok"):
                    self._send_json(local_info, status=400)
                    return

                online_items = body.get("online_items") if isinstance(body.get("online_items"), list) else []
                reference_work: Optional[Dict[str, Any]] = None
                ref_sid = str(body.get("reference_snapshot_id") or "").strip()
                ref_url = str(body.get("reference_url") or "").strip()
                if not online_items and ref_sid:
                    snap = _get_v2_stores()["snapshots"].get(ref_sid)
                    if snap:
                        reference_work = {
                            "snapshot_id": ref_sid,
                            "title": snap.get("title") or "",
                            "url": snap.get("canonical_url") or snap.get("url") or ref_url,
                        }
                        online_items = [
                            {
                                "item_id": it.get("item_id"),
                                "filename": it.get("filename") or "",
                                "size_bytes": int(it.get("size_bytes") or 0),
                                "sha256": it.get("sha256") or "",
                                "dhash": it.get("dhash"),
                            }
                            for it in (snap.get("items") or [])
                            if it.get("kind") == "image"
                        ]
                elif ref_url and reference_work is None:
                    reference_work = {"url": ref_url, "title": ref_url}

                match_res = (
                    match_local_book_against_online_manifest(local_info["pages"], online_items)
                    if online_items
                    else None
                )
                self._send_json(
                    {
                        "ok": True,
                        "local": local_info,
                        "reference_work": reference_work,
                        "match": match_res,
                        "aligned_reusable": list((match_res or {}).get("aligned_reusable") or []),
                        "likely_missing": list((match_res or {}).get("likely_missing") or []),
                        "out_of_order": list((match_res or {}).get("out_of_order") or []),
                        "uncertain": list((match_res or {}).get("uncertain") or []),
                        "estimated_new_bytes": int((match_res or {}).get("estimated_new_bytes") or 0),
                        "unknown_size_count": int((match_res or {}).get("unknown_size_count") or 0),
                        "files_to_replace": list((match_res or {}).get("files_to_replace") or []),
                    }
                )
                return

            if path == "/api/offline-pack/plan":
                chapters = body.get("chapters") if isinstance(body.get("chapters"), list) else []
                use_real = bool(body.get("use_real_candidates", not chapters))
                used_real_sources = False
                rem_quota_bytes: Optional[int] = None
                if use_real and not chapters:
                    lib = _get_library()
                    quota_st = _get_quota_status_compat(job_manager, config_store)
                    cart_store = _get_v2_stores()["cart"]
                    cart_entries = cart_store.list_entries() if hasattr(cart_store, "list_entries") else []
                    real_pack = build_real_offline_pack_candidates(
                        lib,
                        quota_status=quota_st,
                        reading_progress=lib.list_all_reading_progress(),
                        cart_entries=cart_entries,
                    )
                    chapters = real_pack["candidates"]
                    used_real_sources = True
                    rem_quota_bytes = real_pack.get("remaining_quota_bytes")
                budget_bytes = int(body.get("budget_bytes") or 0)
                if budget_bytes <= 0 and body.get("budget_gb"):
                    budget_bytes = int(float(body["budget_gb"]) * BYTES_PER_GB)
                if rem_quota_bytes and (budget_bytes <= 0 or rem_quota_bytes < budget_bytes):
                    budget_bytes = int(rem_quota_bytes)
                res = plan_budget_offline_pack(
                    chapters,
                    budget_bytes=budget_bytes,
                    max_files=int(body.get("max_files") or 0),
                    keep_originals_only=bool(body.get("keep_originals_only", True)),
                    exclude_already_read=bool(body.get("exclude_already_read", True)),
                )
                self._send_json(
                    {
                        "ok": True,
                        "used_real_sources": used_real_sources,
                        "demo_fallback_used": False,
                        **res,
                    }
                )
                return

            if path == "/api/habits":
                try:
                    rule = _get_v2_stores()["habits"].save_rule(
                        str(body.get("chat_key") or ""),
                        body.get("actions") if isinstance(body.get("actions"), dict) else {},
                        title=str(body.get("title") or ""),
                        scope_desc=str(body.get("scope_desc") or ""),
                    )
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                self._send_json({"ok": True, "rule": rule, "rules": _get_v2_stores()["habits"].list_rules()})
                return

            if path == "/api/habits/toggle":
                rid = str(body.get("rule_id") or "").strip()
                updated = _get_v2_stores()["habits"].set_enabled(rid, bool(body.get("enabled", True)))
                self._send_json({"ok": updated is not None, "rule": updated, "rules": _get_v2_stores()["habits"].list_rules()})
                return

            if path == "/api/habits/delete":
                rid = str(body.get("rule_id") or "").strip()
                deleted = _get_v2_stores()["habits"].delete_rule(rid)
                self._send_json({"ok": True, "deleted": deleted, "rules": _get_v2_stores()["habits"].list_rules()})
                return

            if path == "/api/habits/clear":
                cnt = _get_v2_stores()["habits"].clear_all()
                self._send_json({"ok": True, "cleared": cnt, "rules": []})
                return

            if path == "/api/habits/undo":
                res = _get_v2_stores()["habits"].undo_last()
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path == "/api/habits/preview":
                res = _get_v2_stores()["habits"].resolve_effective_actions(
                    str(body.get("chat_key") or ""),
                    adhoc_overrides=body.get("adhoc_overrides") if isinstance(body.get("adhoc_overrides"), dict) else None,
                    dry_run=True,
                )
                self._send_json({"ok": True, **res})
                return

            if path == "/api/schedule":
                setter = getattr(job_manager, "set_schedule_config", None)
                sc = setter(body) if callable(setter) else {}
                self._send_json({"ok": True, "schedule": sc})
                return

            if path == "/api/drop-folder/config":
                res = _get_v2_stores()["drop_folder"].configure(
                    str(body.get("directory") or ""),
                    enabled=bool(body.get("enabled", True)),
                )
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path == "/api/drop-folder/scan":
                wait_sec = float(body.get("stability_wait_sec") or 0.0)
                res = _get_v2_stores()["drop_folder"].scan_once(stability_wait_sec=wait_sec)
                self._send_json(res)
                return

            if path == "/api/drop-folder/inbox/consume":
                ids = body.get("inbox_ids") if isinstance(body.get("inbox_ids"), list) else None
                st = str(body.get("status") or "consumed").strip()
                try:
                    cnt = _get_v2_stores()["drop_folder"].consume_inbox(ids, status=st)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                self._send_json({"ok": True, "updated": cnt, **_get_v2_stores()["drop_folder"].status()})
                return

            m_prog_post = _COMIC_PROGRESS_RE.match(path)
            if m_prog_post:
                comic_id = unquote(m_prog_post.group(1))
                lib = _get_library()
                rec = self._local_record(lib, comic_id)
                if not rec:
                    return
                prog = lib.save_reading_progress(
                    comic_id,
                    page_index=int(body["page_index"]) if body.get("page_index") is not None else None,
                    file_index=int(body["file_index"]) if body.get("file_index") is not None else None,
                    char_offset=int(body["char_offset"]) if body.get("char_offset") is not None else None,
                    bookmark_note=str(body["bookmark_note"]) if "bookmark_note" in body else None,
                    encoding=str(body["encoding"]) if "encoding" in body else None,
                )
                self._send_json({"ok": True, "progress": prog})
                return

            if path == "/api/monitor/watch":
                url = str(body.get("url") or "").strip()
                snap = body.get("snapshot") if isinstance(body.get("snapshot"), dict) else {}
                if not url:
                    self._send_json({"ok": False, "error": "缺少帖子链接"}, status=400)
                    return
                res = _get_v2_stores()["post_monitor"].watch_post(
                    url,
                    title=str(body.get("title") or snap.get("title") or url),
                    baseline_snapshot=snap,
                )
                self._send_json(res)
                return

            if path == "/api/monitor/check":
                url = str(body.get("url") or "").strip()
                fresh = body.get("fresh_snapshot") if isinstance(body.get("fresh_snapshot"), dict) else {}
                res = _get_v2_stores()["post_monitor"].check_diff_without_mutating_baseline(url, fresh)
                self._send_json(res, status=200 if res.get("ok") else 404)
                return

            if path == "/api/saved-messages/triage":
                mids = body.get("msg_ids") if isinstance(body.get("msg_ids"), list) else []
                st = str(body.get("status") or "done").strip()
                try:
                    cnt = _get_v2_stores()["saved_sync"].mark_status(mids, st)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                self._send_json({"ok": True, "updated": cnt})
                return

            if path in ("/api/share/export-rules", "/api/share/export"):
                raw_rules = body.get("rules") if isinstance(body.get("rules"), list) else None
                rules = raw_rules if raw_rules is not None else _get_v2_stores()["habits"].list_rules()
                res = build_redacted_rule_template(rules, template_name=str(body.get("name") or "我的纸飞机筛选规则模板"))
                self._send_json(res)
                return

            if path == "/api/share/achievement-card":
                res = build_redacted_achievement_card(
                    reused_files=int(body.get("reused_files") or 0),
                    repaired_items=int(body.get("repaired_items") or 0),
                    saved_bytes=int(body.get("saved_bytes") or 0),
                    added_works=int(body.get("added_works") or 0),
                )
                self._send_json(res)
                return

            if path == "/api/diagnostics/explain":
                res = translate_error_to_actionable(
                    str(body.get("error") or ""),
                    verified_count=int(body.get("verified_count") or 0),
                    expected_count=int(body.get("expected_count") or 0),
                    missing_slots=body.get("missing_slots") if isinstance(body.get("missing_slots"), list) else (),
                )
                self._send_json({"ok": True, **res})
                return

            m_reconcile = _JOB_RECONCILE_RE.match(path)
            if m_reconcile:
                jid = unquote(m_reconcile.group(1))
                fn = getattr(job_manager, "reconcile_job_delivery", None)
                if not callable(fn):
                    self._send_json({"ok": False, "error": "任务核对模块暂不可用"}, status=503)
                    return
                res = fn(jid)
                self._send_json(res, status=200 if res.get("ok") else 404)
                return

            m_retry_miss = _JOB_RETRY_MISSING_RE.match(path)
            if m_retry_miss:
                jid = unquote(m_retry_miss.group(1))
                fn = getattr(job_manager, "retry_missing_items", None)
                if not callable(fn):
                    self._send_json({"ok": False, "error": "补取缺页功能暂不可用"}, status=503)
                    return
                res = fn(jid, reconcile_only=bool(body.get("reconcile_only", False)))
                if res is None:
                    self._send_json({"ok": False, "error": "未找到可补取的任务"}, status=404)
                    return
                if isinstance(res, dict):
                    status_code = int(res.get("status") or (200 if res.get("ok") else 400))
                    self._send_json(res, status=status_code)
                    return
                self._send_json({"ok": True, "job": res.to_dict()})
                return

            m_repack = _JOB_REPACKAGE_RE.match(path)
            if m_repack:
                jid = unquote(m_repack.group(1))
                tgt = str(body.get("target") or "pdf").strip().lower()
                fn = getattr(job_manager, "repackage_job_artifact", None)
                if not callable(fn):
                    self._send_json({"ok": False, "error": "打包修复模块暂不可用"}, status=503)
                    return
                res = fn(jid, target=tgt)
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path == "/api/library/missing-episodes/search":
                series_name = str(body.get("series_name") or "").strip()
                missing = body.get("missing_chapters")
                if not series_name or not isinstance(missing, list):
                    self._send_json({"ok": False, "error": "请指定作品系列名和缺失章节列表。"}, status=400)
                    return
                chats = body.get("chats") if isinstance(body.get("chats"), list) else None
                cfg = _merge_config_defaults(config_store.get())
                stores = _get_v2_stores()
                try:
                    res = search_missing_episode_candidates(
                        series_name,
                        missing,
                        project_root=project_root,
                        chats=chats,
                        proxy=str(cfg.get("proxy") or ""),
                        telethon_api_id=str(cfg.get("telethon_api_id") or ""),
                        telethon_api_hash=str(cfg.get("telethon_api_hash") or ""),
                        library=_get_library(),
                        index_store=stores["search_index"],
                    )
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"寻源补全失败：{exc}"}, status=500)
                    return
                self._send_json({"ok": True, **res})
                return

            self._send_json({"error": "Not found"}, status=404)

    return Handler


def run_cli(
    urls: List[str],
    title: str,
    make_pdf: bool,
    make_cbz: bool,
    *,
    max_gb: Optional[float] = None,
    max_files: Optional[int] = None,
    media_mode: Optional[str] = None,
) -> int:
    cfg_store = ConfigStore(PROJECT_ROOT)
    cfg = _merge_config_defaults(cfg_store.get())
    links = extract_links_from_text("\n".join(urls))
    if not links:
        print("未识别到有效的 Telegram / Telegraph 链接。")
        return 1

    eff_media_mode = str(media_mode or cfg.get("media_mode") or "all").strip().lower()
    if eff_media_mode not in VALID_MEDIA_MODES:
        eff_media_mode = "all"
    eff_max_gb = max(0.0, float(max_gb)) if max_gb is not None else max(0.0, float(cfg.get("max_download_gb") or 0.0))
    eff_max_files = max(0, int(max_files)) if max_files is not None else max(0, int(cfg.get("max_download_files") or 0))

    opts_kwargs: Dict[str, Any] = {
        "output_dir": Path(cfg["output_dir"]),
        "proxy": cfg["proxy"],
        "include_cover": bool(cfg.get("include_cover", True)),
        "only_images_and_comics": bool(cfg.get("only_images_and_comics", True)),
        "include_archives": bool(cfg.get("include_archives", True)),
        "only_main_uploader": bool(cfg.get("only_main_uploader", False)),
        "dedup_images": bool(cfg.get("dedup_images", True)),
        "skip_downloaded": bool(cfg.get("skip_downloaded", True)),
        "make_cbz": make_cbz,
        "make_pdf": make_pdf,
        "keep_folder": bool(cfg.get("keep_folder", True)),
        "threads": int(cfg.get("threads", 1)),
        "limit": int(cfg.get("limit", 4)),
        "use_takeout": bool(cfg.get("use_takeout", False)),
        "classification_mode": str(cfg.get("classification_mode") or "smart"),
        "custom_title": title if len(links) == 1 else "",
        "engine": str(cfg.get("engine") or "auto"),
        "telethon_api_id": str(cfg.get("telethon_api_id") or ""),
        "telethon_api_hash": str(cfg.get("telethon_api_hash") or ""),
        "media_mode": eff_media_mode,
        "max_download_gb": eff_max_gb,
        "max_download_files": eff_max_files,
        "quota_scope": str(cfg.get("quota_scope") or "session"),
        "quota_action": str(cfg.get("quota_action") or "stop_all"),
    }
    valid_fields = set(inspect.signature(DownloadOptions).parameters.keys())
    opts = DownloadOptions(**{k: v for k, v in opts_kwargs.items() if k in valid_fields})

    from .telegraph import download_comic_from_telegraph

    session_bytes = session_files = 0
    exit_code = 0
    for idx, ln in enumerate(links, start=1):
        print(f"\n=== [{idx}/{len(links)}] {ln.canonical_url} ===")
        if getattr(ln, "is_telegraph", False):
            runner = download_comic_from_telegraph
        elif opts.engine == "telethon":
            runner = download_comic_with_telethon
        else:
            runner = download_comic_with_tdl
        guard = QuotaGuard.from_options(opts, base_bytes=session_bytes, base_files=session_files)
        kwargs = dict(
            project_root=PROJECT_ROOT, link=ln, opts=opts, quota_guard=guard,
            log=lambda s: print(s, flush=True),
            on_progress=lambda st, pct: print(f"  -> ({pct}%) {st}", flush=True),
        )
        try:
            try:
                result = runner(**kwargs)
            except (NotLoggedInError, PrivateDiscussionError):
                if (runner != download_comic_with_tdl or opts.engine != "auto"
                        or not opts.telethon_api_id or not opts.telethon_api_hash
                        or not is_telethon_logged_in(PROJECT_ROOT)):
                    raise
                result = download_comic_with_telethon(**kwargs)
        except QuotaExceededError as exc:
            print(f"\n[自动停止] 已达下载上限：{exc.reason}", flush=True)
            if opts.quota_scope == "session":
                break
            continue
        if result is None:
            continue
        if result.incomplete_reason:
            exit_code = 1
        session_bytes += result.downloaded_bytes
        session_files += result.saved_item_count
        if opts.quota_scope == "session" and (
            result.quota_stopped or guard.check_totals(session_bytes, session_files)
        ):
            print("已达本轮下载上限，停止后续任务。", flush=True)
            break
    return exit_code


def main() -> None:
    parser = argparse.ArgumentParser(description="纸飞机资源一键下载器（漫画 / 动漫 / 视频 / 小说）")
    parser.add_argument("--host", default="", help="监听地址（默认 127.0.0.1；传 0.0.0.0 允许局域网手机访问）")
    parser.add_argument("--lan", action="store_true", help="开启局域网手机访问（绑定 0.0.0.0）")
    parser.add_argument("--port", type=int, default=18666, help="Web UI 端口")
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    parser.add_argument("--cli", nargs="+", help="命令行直接下载一个或多个帖子链接")
    parser.add_argument("--title", default="", help="单条下载时指定资源名称")
    parser.add_argument("--pdf", action="store_true", help="CLI 模式下同时导出 PDF")
    parser.add_argument("--no-cbz", action="store_true", help="CLI 模式下不打包 CBZ")
    parser.add_argument("--max-gb", type=float, default=None, help="CLI 模式下达到指定 GB 后自动停止（0 = 不限）")
    parser.add_argument("--max-files", type=int, default=None, help="CLI 模式下达到指定文件数/张数后自动停止（0 = 不限）")
    parser.add_argument(
        "--media-mode",
        choices=list(VALID_MEDIA_MODES),
        default=None,
        help="CLI 模式下内容筛选模式：all / comic / video / novel",
    )
    parser.add_argument("--print-proxy", action="store_true", help="输出当前已配置或自动检测到的代理地址并退出")
    args = parser.parse_args()

    if args.print_proxy:
        proxy_val = ""
        cfg_file = PROJECT_ROOT / "config.json"
        if cfg_file.is_file():
            try:
                saved = json.loads(cfg_file.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    proxy_val = str(saved.get("proxy") or "").strip()
            except Exception:
                proxy_val = ""
        if not proxy_val:
            proxy_val = detect_windows_proxy()
        print(proxy_val)
        return

    if args.cli:
        sys.exit(
            run_cli(
                args.cli,
                args.title,
                make_pdf=args.pdf,
                make_cbz=not args.no_cbz,
                max_gb=args.max_gb,
                max_files=args.max_files,
                media_mode=args.media_mode,
            )
        )

    cfg_store = ConfigStore(PROJECT_ROOT)
    cfg = _merge_config_defaults(cfg_store.get())
    job_manager = JobManager(PROJECT_ROOT, cfg_store)

    if args.host:
        bind_host = args.host.strip()
    elif args.lan or bool(cfg.get("lan_share_enabled", False)):
        bind_host = "0.0.0.0"
    else:
        bind_host = "127.0.0.1"

    port = _pick_port(args.port, host=bind_host)
    server = ThreadingHTTPServer(
        (bind_host, port),
        make_handler(PROJECT_ROOT, cfg_store, job_manager, bind_host=bind_host),
    )
    local_url = f"http://127.0.0.1:{server.server_port}"
    lan_ip = _detect_lan_ip()
    lan_url = f"http://{lan_ip}:{server.server_port}"

    print("=" * 64)
    print("  纸飞机评论区漫画一键下载器 & 本地资源库 已启动")
    print(f"  本机访问: {local_url}")
    if bind_host in ("0.0.0.0", "::"):
        print(f"  手机局域网访问: {lan_url}  (同一 Wi-Fi 下扫码或输入即可看漫/下载)")
    print(f"  漫画书库: {cfg.get('output_dir')}")
    print(f"  当前代理: {cfg.get('proxy') or '直连'}")
    print("  按 Ctrl+C 可关闭服务")
    print("=" * 64, flush=True)

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(local_url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务...")
    finally:
        watcher = _get_clipboard_watcher_compat(job_manager)
        if watcher is not None and callable(getattr(watcher, "stop", None)):
            try:
                watcher.stop()
            except Exception:
                pass
        server.server_close()


if __name__ == "__main__":
    main()
