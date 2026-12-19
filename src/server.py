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
from .jobs import VALID_QUOTA_ACTIONS, VALID_QUOTA_SCOPES, ConfigStore, JobManager
from .library import ComicLibrary, ComicNotFoundError, ComicRecord
from .packager import ComicMetadata, repackage_folder
from .parser import VALID_MEDIA_MODES, extract_links_from_text, sanitize_filename
from .proxy_detect import detect_windows_proxy, test_proxy_connectivity
from .shortcut import DEFAULT_SHORTCUT_NAME, create_desktop_shortcut, get_windows_desktop_dir
from .subscriptions import SubscriptionStore
from .tdl_engine import (
    BYTES_PER_GB,
    DownloadOptions,
    NotLoggedInError,
    QuotaExceededError,
    QuotaGuard,
    PrivateDiscussionError,
    download_comic_with_tdl,
    tdl_login_state,
    launch_tdl_login_terminal,
    verify_tdl_session,
)
from .telethon_engine import (
    download_comic_with_telethon,
    is_telethon_logged_in,
    launch_telethon_login_terminal,
)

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
_COMIC_NOVEL_RE = re.compile(r"^/api/library/comics/([^/]+)/novel/(\d+)$")
_COMIC_EPUB_CHAPTERS_RE = re.compile(r"^/api/library/comics/([^/]+)/epub/(\d+)/chapters$")
_COMIC_DOWNLOAD_RE = re.compile(r"^/api/library/comics/([^/]+)/download$")
_COMIC_MOVE_RE = re.compile(r"^/api/library/comics/([^/]+)/move$")
_COMIC_REPACKAGE_RE = re.compile(r"^/api/library/comics/([^/]+)/repackage$")
_COMIC_DELETE_RE = re.compile(r"^/api/library/comics/([^/]+)/delete$")
_COMIC_ITEM_RE = re.compile(r"^/api/library/comics/([^/]+)$")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$", re.IGNORECASE)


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
    favicon_path = project_root / "assets" / "app.ico"
    lib_lock = threading.Lock()
    sub_lock = threading.Lock()
    repackage_lock = threading.Lock()
    lib_cache: Dict[str, ComicLibrary] = {}
    sub_store_holder: List[Optional[SubscriptionStore]] = [subscription_store]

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
                state = tdl_login_state(project_root, str(cfg.get("proxy") or "")) if local else "unknown"
                if not local:
                    cfg = {key: val for key, val in cfg.items()
                           if key not in ("telethon_api_id", "telethon_api_hash", "proxy")}
                self._send_json(
                    {
                        "tdl_logged_in": state == "logged_in",
                        "tdl_login_state": state,
                        "telethon_logged_in": local and is_telethon_logged_in(project_root),
                        "detected_proxy": detect_windows_proxy() if local else "",
                        "config": cfg,
                        "project_root": str(project_root),
                        "lan": lan,
                        "library_summary": lib_summary,
                        "trial_count": trial_count,
                        "quota": _get_quota_status_compat(job_manager, config_store),
                        "clipboard": _get_clipboard_status_compat(job_manager) if local else _default_clipboard_status(),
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

            if not local and path in ("/api/clipboard", "/api/channels", "/api/subscriptions"):
                self._send_json({"ok": False, "error": "仅限本机访问"}, status=403)
                return

            if path == "/api/subscriptions":
                store = _get_subscription_store()
                self._send_json({"ok": True, "subscriptions": store.list_subscriptions()})
                return

            if path == "/api/clipboard":
                self._send_json(_get_clipboard_status_compat(job_manager))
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

            m_file = _COMIC_FILE_RE.match(path)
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
                updated = _merge_config_defaults(config_store.update(body))
                lan = _build_lan_info(self.server.server_address)
                self._send_json(
                    {
                        "ok": True,
                        "config": updated,
                        "lan": lan,
                        "quota": _get_quota_status_compat(job_manager, config_store),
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
                    launch_tdl_login_terminal(project_root, proxy_val, mode=mode)
                    self._send_json({"ok": True, "message": "已弹出登录终端窗口，请按窗口提示完成登录。"})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=500)
                return

            if path == "/api/login/tdl/verify":
                proxy_val = str(body.get("proxy") or config_store.get().get("proxy") or "")
                ok, msg = verify_tdl_session(project_root, proxy_val)
                self._send_json({"ok": ok, "message": msg, "tdl_logged_in": ok})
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

            if path == "/api/jobs/check-duplicates":
                raw_text = str(body.get("links") or "")
                links = extract_links_from_text(raw_text)
                lib = _get_library()
                duplicates: List[Dict[str, Any]] = []
                records = lib.find_sources([(ln.chat, ln.post_id) for ln in links])
                for ln in links:
                    if ln.chat and ln.post_id:
                        existing = records.get((ln.chat.lower(), ln.post_id))
                        if existing and lib.available_source(existing, allow_metadata=True):
                            duplicates.append(
                                {
                                    "url": ln.canonical_url,
                                    "chat": ln.chat,
                                    "post_id": ln.post_id,
                                    "comic": existing.to_dict(),
                                }
                            )
                self._send_json({"ok": True, "total_links": len(links), "duplicates": duplicates})
                return

            if path == "/api/clipboard":
                watcher = _get_clipboard_watcher_compat(job_manager)
                if watcher is None:
                    self._send_json(
                        {"ok": False, "error": "当前服务未启用剪贴板监听模块。"},
                        status=503,
                    )
                    return

                action = str(body.get("action") or "").strip().lower()
                if action == "clear":
                    clear_fn = getattr(watcher, "clear_seen", None)
                    if callable(clear_fn):
                        try:
                            clear_fn()
                        except Exception as exc:
                            self._send_json({"ok": False, "error": f"清空剪贴板记录失败：{exc}"}, status=500)
                            return
                    self._send_json(
                        {
                            "ok": True,
                            "clipboard": _get_clipboard_status_compat(job_manager),
                            "message": "已清空剪贴板已捕获链接记录",
                        }
                    )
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
                    self._send_json(
                        {
                            "ok": True,
                            "clipboard": _get_clipboard_status_compat(job_manager),
                            "message": msg,
                        }
                    )
                    return

                self._send_json(
                    {"ok": False, "error": "请提供 enabled (true/false) 或 action=\"clear\"。"},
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
                self._send_json({"ok": True, **payload})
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
                try:
                    sub = store.add_subscription(
                        chat,
                        title=title,
                        default_category=default_category,
                        media_mode=media_mode,
                        last_seen_post_id=last_seen_post_id,
                    )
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
                lib = _get_library()
                store = _get_subscription_store()
                try:
                    res = store.check_updates(
                        chat=chat,
                        limit_per_channel=limit_per_channel,
                        proxy=proxy_val,
                        library=lib,
                        advance_cursor=advance_cursor,
                    )
                except Exception as exc:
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
                raw_text = str(body.get("links") or "")
                links = extract_links_from_text(raw_text)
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
                if patch:
                    config_store.update(patch)

                custom_title = str(body.get("custom_title") or "").strip() if len(links) == 1 else ""
                category_override = str(body.get("category_override") or "").strip()
                force_redownload = bool(body.get("force_redownload", False))

                overrides: Dict[str, Any] = dict(patch)
                if custom_title:
                    overrides["custom_title"] = custom_title
                if category_override and category_override not in ("auto", "自动", "自动智能分类"):
                    overrides["category_override"] = category_override
                if force_redownload:
                    overrides["force_redownload"] = True
                enqueue_many = getattr(job_manager, "enqueue_many", None)
                if callable(enqueue_many):
                    queued = enqueue_many(links, overrides=overrides)
                else:
                    queued = [job_manager.enqueue(ln, overrides=overrides) for ln in links]
                created = [job.to_dict() for job in queued]

                self._send_json(
                    {
                        "ok": True,
                        "count": len(created),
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
