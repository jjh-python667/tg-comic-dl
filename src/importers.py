from __future__ import annotations

import csv
import io
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .parser import (
    decode_qr_image_offline,
    extract_links_from_html_offline,
    extract_links_from_text,
    inspect_links,
    parse_any_link,
    parse_url_shortcut_content,
)

_FORBIDDEN_PATH_RE = re.compile(r"(?:^[A-Za-z]:[\\/]|^\\\\|\.\.[\\/]|[\\/]\.\.|[\x00-\x1f])")
_FORBIDDEN_CMD_PREFIXES = ("--", "powershell", "cmd.exe", "sh -c", "javascript:", "file://")
_SUPPORTED_DROP_EXTS = {".txt", ".csv", ".json", ".html", ".htm", ".url"}


def _is_unsafe_meta_value(val: str) -> bool:
    s = (val or "").strip()
    if not s:
        return False
    low = s.lower()
    if _FORBIDDEN_PATH_RE.search(s):
        return True
    if any(low.startswith(p) for p in _FORBIDDEN_CMD_PREFIXES):
        return True
    return False


def _sanitize_meta_field(val: str, max_len: int = 120) -> Tuple[str, bool]:
    s = (val or "").strip()
    if _is_unsafe_meta_value(s):
        return "", True
    # Neutralize CSV spreadsheet formula prefixes
    if s and s[0] in ("=", "+", "@"):
        s = s.lstrip("=+@").strip()
    return s[:max_len], False


def parse_txt_manifest_detailed(content: str, *, source_file: str = "") -> Dict[str, Any]:
    """Workflow #07: TXT manifest with comments (`#`/`//`), blank lines, inline notes, and retryable failed lines."""
    items: List[Dict[str, Any]] = []
    failed_lines: List[Dict[str, Any]] = []
    seen = set()
    comment_count = 0
    repeat_count = 0
    src_name = Path(source_file).name if source_file else ""

    for lineno, raw_line in enumerate((content or "").splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith(("#", "//", ";")):
            comment_count += 1
            continue
        # Allow inline comment note after whitespace + `#`
        note = ""
        code_part = stripped
        if " #" in stripped:
            code_part, note = stripped.split(" #", 1)
            code_part = code_part.strip()
            note = note.strip()

        batch = inspect_links(code_part)
        if not batch.links:
            failed_lines.append(
                {
                    "source_file": src_name,
                    "line": lineno,
                    "raw": raw_line.strip()[:200],
                    "reason": "未识别有效 Telegram / 文章链接",
                }
            )
            continue
        for ln in batch.links:
            if ln.dedup_key in seen:
                repeat_count += 1
                continue
            seen.add(ln.dedup_key)
            items.append(
                {
                    "source_file": src_name,
                    "source_line": lineno,
                    "line": lineno,
                    "url": ln.canonical_url,
                    "chat": ln.chat,
                    "post_id": ln.post_id,
                    "comment_id": ln.comment_id,
                    "is_single": ln.is_single,
                    "title": note or ln.canonical_url,
                    "note": note,
                    "source": "txt",
                }
            )

    export_errors_text = "\n".join(
        f"{(x.get('source_file') or 'manifest.txt')}:{x['line']} | {x['reason']} | {x['raw']}"
        for x in failed_lines
    )

    return {
        "ok": True,
        "kind": "txt_manifest",
        "source_file": src_name,
        "items": items,
        "urls": [x["url"] for x in items],
        "failed_lines": failed_lines,
        "errors": list(failed_lines),
        "export_errors_text": export_errors_text,
        "failed_text_for_retry": "\n".join(x["raw"] for x in failed_lines),
        "comment_lines": comment_count,
        "repeat_count": repeat_count,
        "summary": (
            f"TXT 解析完成：提取 {len(items)} 条有效链接（跳过 {comment_count} 行注释、{repeat_count} 条重复，"
            f"{len(failed_lines)} 行无效可单独修正重试）。"
        ),
    }


def parse_csv_manifest_safe(content: str, *, source_file: str = "") -> Dict[str, Any]:
    """Workflow #08: Safe CSV importer with explicit column mapping preview & command/path injection blocking."""
    reader = csv.DictReader(io.StringIO(content or ""))
    headers = list(reader.fieldnames or [])
    items: List[Dict[str, Any]] = []
    rejected_rows: List[Dict[str, Any]] = []
    sanitized_warnings: List[str] = []
    seen = set()
    src_name = Path(source_file).name if source_file else ""

    url_cols = ("url", "link", "链接", "地址", "source_url")
    title_cols = ("title", "name", "标题", "名称")
    cat_cols = ("category", "分类")
    series_cols = ("series", "series_name", "系列")
    chapter_cols = ("chapter", "话数", "章节")
    profile_cols = ("profile", "preset", "方案", "预设")

    def _pick(row: Dict[str, Any], names: Tuple[str, ...]) -> str:
        low_map = {str(k).strip().lower(): str(v or "").strip() for k, v in row.items() if k is not None}
        for n in names:
            if low_map.get(n):
                return low_map[n]
        return ""

    detected_mapping = {
        "url": next((h for h in headers if h.strip().lower() in url_cols), ""),
        "title": next((h for h in headers if h.strip().lower() in title_cols), ""),
        "category": next((h for h in headers if h.strip().lower() in cat_cols), ""),
        "series": next((h for h in headers if h.strip().lower() in series_cols), ""),
        "chapter": next((h for h in headers if h.strip().lower() in chapter_cols), ""),
        "profile": next((h for h in headers if h.strip().lower() in profile_cols), ""),
    }

    for row_idx, row in enumerate(reader, 2):
        raw_url = _pick(row, url_cols)
        if not raw_url:
            for v in row.values():
                if v and extract_links_from_text(str(v)):
                    raw_url = str(v)
                    break
        parsed = parse_any_link(raw_url)
        if parsed is None:
            rejected_rows.append(
                {
                    "source_file": src_name,
                    "line": row_idx,
                    "row": row_idx,
                    "raw": str(raw_url or "")[:200],
                    "reason": "缺少有效的 Telegram / 文章链接",
                }
            )
            continue
        if parsed.dedup_key in seen:
            continue
        seen.add(parsed.dedup_key)

        title, bad_t = _sanitize_meta_field(_pick(row, title_cols))
        category, bad_c = _sanitize_meta_field(_pick(row, cat_cols), 48)
        series, bad_s = _sanitize_meta_field(_pick(row, series_cols), 80)
        chapter, bad_ch = _sanitize_meta_field(_pick(row, chapter_cols), 32)
        profile, bad_p = _sanitize_meta_field(_pick(row, profile_cols), 32)
        if any((bad_t, bad_c, bad_s, bad_ch, bad_p)):
            sanitized_warnings.append(f"第 {row_idx} 行包含疑似绝对路径或命令参数字段，已自动清空拦截。")

        items.append(
            {
                "source_file": src_name,
                "source_line": row_idx,
                "row": row_idx,
                "url": parsed.canonical_url,
                "title": title or parsed.canonical_url,
                "category": category,
                "series_name": series,
                "chapter": chapter,
                "profile": profile if profile in ("steady", "album", "video", "novel", "") else "",
                "source": "csv",
            }
        )

    export_errors_text = "\n".join(
        f"{(x.get('source_file') or 'manifest.csv')}:{x['line']} | {x['reason']} | {x.get('raw', '')}"
        for x in rejected_rows
    )

    return {
        "ok": True,
        "kind": "csv_manifest",
        "source_file": src_name,
        "headers": headers,
        "column_mapping": detected_mapping,
        "items": items,
        "urls": [x["url"] for x in items],
        "rejected_rows": rejected_rows,
        "errors": list(rejected_rows),
        "export_errors_text": export_errors_text,
        "security_warnings": sanitized_warnings,
        "summary": (
            f"CSV 映射解析完成：{len(items)} 条有效记录（拦截/跳过 {len(rejected_rows)} 行"
            + (f"，安全净化 {len(sanitized_warnings)} 处危险字段" if sanitized_warnings else "")
            + "）。"
        ),
    }


def parse_telegram_export_json_detailed(content: str, *, export_base_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Workflow #09: Telegram Desktop `result.json` distinguishing online-traceable vs local-only attachments."""
    try:
        data = json.loads(content or "")
    except Exception as exc:
        return {"ok": False, "error": f"JSON 解析失败：{exc}"}
    if not isinstance(data, dict):
        return {"ok": False, "error": "JSON 格式不受支持"}

    # Check if it's a saved `.tgcart.json` plan (Workflow #10)
    if data.get("format") == "tg-comic-dl-cart-plan" or ("entries" in data and isinstance(data["entries"], list)):
        sanitized_entries = []
        stripped_foreign = 0
        for e in data.get("entries") or []:
            if not isinstance(e, dict):
                continue
            clean_e = {
                k: v for k, v in e.items()
                if str(k).lower() not in ("proxy", "session", "token", "account_auth", "telethon_api_id", "telethon_api_hash", "local_root")
            }
            if len(clean_e) != len(e):
                stripped_foreign += 1
            sanitized_entries.append(clean_e)
        return {
            "ok": True,
            "kind": "cart_plan",
            "plan": {
                "format": "tg-comic-dl-cart-plan",
                "version": data.get("version", 1),
                "name": str(data.get("name") or "导入方案"),
                "entries": sanitized_entries,
            },
            "requires_diff_check": True,
            "stripped_foreign_auth_count": stripped_foreign,
            "items": [],
            "urls": [],
            "summary": f"检测到下载方案文件（{len(sanitized_entries)} 部作品，已剥离外来设备授权字段，导入后将自动核对差异）。",
        }

    messages = data.get("messages")
    if not isinstance(messages, list):
        return {"ok": False, "error": "JSON 中未找到 messages 列表。"}

    chat_id_raw = str(data.get("id") or "").strip()
    chat_username = str(data.get("username") or "").strip().lstrip("@")
    chat_name = str(data.get("name") or chat_username or chat_id_raw or "Telegram导出")

    online_items: List[Dict[str, Any]] = []
    local_only_items: List[Dict[str, Any]] = []
    seen = set()

    for m in messages:
        if not isinstance(m, dict):
            continue
        mid = m.get("id")
        txt_raw = m.get("text")
        if isinstance(txt_raw, list):
            parts = []
            for p in txt_raw:
                if isinstance(p, str):
                    parts.append(p)
                elif isinstance(p, dict):
                    parts.append(str(p.get("text") or ""))
                    if p.get("href"):
                        parts.append(str(p["href"]))
            txt = " ".join(parts)
        else:
            txt = str(txt_raw or "")

        # 1. Embedded text/entity links
        for ln in extract_links_from_text(txt):
            if ln.dedup_key not in seen:
                seen.add(ln.dedup_key)
                online_items.append(
                    {
                        "url": ln.canonical_url,
                        "title": txt.strip()[:80] or ln.canonical_url,
                        "availability": "online_traceable",
                        "source": "tg_export_embedded_link",
                    }
                )

        # 2. Message itself (online traceable if chat username or numeric channel id exists)
        has_media = bool(m.get("photo") or m.get("file"))
        local_rel = str(m.get("photo") or m.get("file") or "").strip()
        local_exists = False
        if local_rel and export_base_dir is not None and not _is_unsafe_meta_value(local_rel):
            try:
                cand = (export_base_dir / local_rel).resolve()
                if cand.is_relative_to(export_base_dir.resolve()) and cand.is_file():
                    local_exists = True
            except OSError:
                local_exists = False

        if has_media and isinstance(mid, int) and mid > 0:
            if chat_username:
                url = f"https://t.me/{chat_username}/{mid}"
                if ("online", url) not in seen:
                    seen.add(("online", url))
                    online_items.append(
                        {
                            "url": url,
                            "title": f"{chat_name} #{mid} {txt.strip()[:48]}".strip(),
                            "availability": "online_and_local" if local_exists else "online_traceable",
                            "local_attachment": local_rel if local_exists else "",
                            "source": "tg_export_message",
                        }
                    )
            elif chat_id_raw.isdigit():
                url = f"https://t.me/c/{chat_id_raw}/{mid}"
                if ("online", url) not in seen:
                    seen.add(("online", url))
                    online_items.append(
                        {
                            "url": url,
                            "title": f"{chat_name} #{mid} {txt.strip()[:48]}".strip(),
                            "availability": "online_and_local" if local_exists else "online_traceable",
                            "local_attachment": local_rel if local_exists else "",
                            "source": "tg_export_message",
                        }
                    )
            else:
                local_only_items.append(
                    {
                        "msg_id": mid,
                        "title": f"{chat_name} #{mid}",
                        "local_attachment": local_rel,
                        "local_exists": local_exists,
                        "availability": "local_only",
                    }
                )

    return {
        "ok": True,
        "kind": "telegram_export_json",
        "items": online_items,
        "local_only_items": local_only_items,
        "urls": [x["url"] for x in online_items],
        "summary": (
            f"Telegram 导出 JSON 解析完成：可在线定位 {len(online_items)} 项，"
            f"仅本地附件 {len(local_only_items)} 项（不混淆在线/本地状态）。"
        ),
    }


def parse_any_dropped_input(
    filename: str,
    content: str = "",
    *,
    raw_bytes: Optional[bytes] = None,
) -> Dict[str, Any]:
    """Unified safe dispatcher for TXT, CSV, Telegram JSON, .tgcart.json, Bookmark HTML, .url shortcut, and QR image."""
    src_name = Path(filename or "links.txt").name
    ext = Path(src_name).suffix.lower()
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
        res = decode_qr_image_offline(raw_bytes or b"")
        return {
            "kind": "qr_image",
            "source_file": src_name,
            "errors": [],
            "export_errors_text": "",
            **res,
        }
    if ext == ".url":
        res = parse_url_shortcut_content(content)
        items = [
            {"url": u, "title": u, "source": "url_shortcut", "source_file": src_name, "source_line": idx}
            for idx, u in enumerate(res["urls"], 1)
        ]
        errs = [] if items else [{"source_file": src_name, "line": 1, "raw": content[:200], "reason": "未找到有效 URL 字段"}]
        return {
            "kind": "url_shortcut",
            "source_file": src_name,
            "items": items,
            "errors": errs,
            "export_errors_text": "\n".join(f"{e['source_file']}:{e['line']} | {e['reason']}" for e in errs),
            **res,
        }
    if ext in (".html", ".htm"):
        res = extract_links_from_html_offline(content)
        html_items = [
            {**dict(it), "source_file": src_name, "source_line": int(it.get("source_line") or idx)}
            for idx, it in enumerate(res.get("items") or [], 1)
        ]
        return {
            "ok": True,
            "kind": "bookmark_html",
            "source_file": src_name,
            **res,
            "items": html_items,
            "errors": [],
            "export_errors_text": "",
        }
    if ext == ".csv":
        return parse_csv_manifest_safe(content, source_file=src_name)
    if ext == ".json":
        res = parse_telegram_export_json_detailed(content)
        json_items = [
            {**dict(it), "source_file": src_name, "source_line": int(it.get("source_line") or idx)}
            for idx, it in enumerate(res.get("items") or [], 1)
        ]
        errs = [] if res.get("ok") else [{"source_file": src_name, "line": 1, "raw": "", "reason": str(res.get("error") or "JSON 无效")}]
        return {
            **res,
            "source_file": src_name,
            "items": json_items,
            "errors": errs,
            "export_errors_text": "\n".join(f"{e['source_file']}:{e['line']} | {e['reason']}" for e in errs),
        }
    return parse_txt_manifest_detailed(content, source_file=src_name)


class LocalDropFolderWatcher:
    """
    Workflow #12 / T15: Read-only local drop folder watcher (opt-in, non-recursive, never deletes source files).
    Waits for file write completion (size/mtime stability) and atomically persists inbox items BEFORE marking seen.
    """

    def __init__(self, state_db_path: Path) -> None:
        self.db_path = Path(state_db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._watch_dir: Optional[Path] = None
        self._enabled: bool = False
        self._pending_sizes: Dict[str, Tuple[int, int]] = {}
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS drop_folder_seen (
                    file_key TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    mtime REAL NOT NULL,
                    imported_count INTEGER NOT NULL,
                    imported_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS drop_inbox (
                    inbox_id TEXT PRIMARY KEY,
                    file_key TEXT NOT NULL,
                    source_file TEXT NOT NULL,
                    line_no INTEGER NOT NULL DEFAULT 0,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_drop_inbox_status ON drop_inbox(status, created_at)")

    def configure(self, directory: str, *, enabled: bool = True) -> Dict[str, Any]:
        raw = (directory or "").strip()
        if not raw:
            with self._lock:
                self._watch_dir = None
                self._enabled = False
            return {"ok": True, "enabled": False, "directory": ""}
        p = Path(raw).resolve()
        if not p.is_dir():
            return {"ok": False, "error": f"投递目录不存在或不是文件夹：{p}"}
        # Guard against scanning drive root!
        if p == p.parent:
            return {"ok": False, "error": "安全拦截：禁止将整个磁盘根目录设为投递文件夹。"}
        with self._lock:
            self._watch_dir = p
            self._enabled = bool(enabled)
        return {"ok": True, "enabled": self._enabled, "directory": str(p)}

    def list_inbox(self, *, status: str = "pending") -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM drop_inbox WHERE status = ? ORDER BY created_at DESC, line_no ASC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM drop_inbox ORDER BY created_at DESC, line_no ASC"
                ).fetchall()
            return [
                {
                    "inbox_id": r["inbox_id"],
                    "file_key": r["file_key"],
                    "source_file": r["source_file"],
                    "source_line": int(r["line_no"] or 0),
                    "url": r["url"],
                    "title": r["title"],
                    "status": r["status"],
                    "error": r["error"],
                    "created_at": float(r["created_at"] or 0.0),
                }
                for r in rows
            ]

    def consume_inbox(self, inbox_ids: Optional[Sequence[str]] = None, *, status: str = "consumed") -> int:
        if status not in ("consumed", "dismissed", "pending"):
            raise ValueError(f"无效收件箱状态：{status}")
        with self._lock, self._connect() as conn:
            if inbox_ids:
                ids = [str(x) for x in inbox_ids if str(x).strip()]
                if not ids:
                    return 0
                slots = ",".join("?" for _ in ids)
                cur = conn.execute(f"UPDATE drop_inbox SET status = ? WHERE inbox_id IN ({slots})", [status, *ids])
                return cur.rowcount
            cur = conn.execute("UPDATE drop_inbox SET status = ? WHERE status = 'pending'", (status,))
            return cur.rowcount

    def status(self) -> Dict[str, Any]:
        inbox_items = self.list_inbox(status="pending")
        with self._lock:
            return {
                "enabled": self._enabled,
                "directory": str(self._watch_dir) if self._watch_dir else "",
                "recursive": False,
                "read_only": True,
                "deletes_source": False,
                "inbox_count": len(inbox_items),
                "inbox_items": inbox_items,
            }

    @staticmethod
    def _is_safe_drop_file(entry: Path, watch_root: Path) -> bool:
        try:
            if entry.is_dir() or entry.is_symlink():
                return False
            resolved = entry.resolve()
            root_resolved = watch_root.resolve()
            if not resolved.is_relative_to(root_resolved):
                return False
            # Reject Windows reparse points / junctions even when is_symlink is False on older Python
            lstat = os.lstat(str(entry))
            if getattr(lstat, "st_file_attributes", 0) & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
                return False
            return resolved.is_file()
        except OSError:
            return False

    def scan_once(self, *, stability_wait_sec: float = 0.0) -> Dict[str, Any]:
        """Scan ONLY immediate files in configured drop folder (non-recursive, read-only, wait-for-write-complete).

        Atomically persists extracted inbox rows AND `drop_folder_seen` in the SAME SQLite transaction so a crash
        or restart NEVER loses pending items while marking the source file seen (T15).
        """
        with self._lock:
            enabled = self._enabled
            wdir = self._watch_dir
        if not enabled or wdir is None or not wdir.is_dir():
            inbox_items = self.list_inbox(status="pending")
            return {
                "ok": True,
                "imported_files": 0,
                "items": [],
                "urls": [],
                "errors": [],
                "skipped_unstable_files": [],
                "inbox_items": inbox_items,
                "inbox_count": len(inbox_items),
            }

        imported_items: List[Dict[str, Any]] = []
        imported_errors: List[Dict[str, Any]] = []
        skipped_unstable: List[Dict[str, Any]] = []
        imported_files = 0
        seen_urls = set()
        now = time.time()

        for entry in sorted(wdir.iterdir(), key=lambda x: x.name.lower()):
            if entry.name.startswith(".") or entry.suffix.lower() not in _SUPPORTED_DROP_EXTS:
                continue
            if not self._is_safe_drop_file(entry, wdir):
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            if st.st_size <= 0 or st.st_size > 10 * 1024 * 1024:
                continue

            # Stability check: skip half-written / recently modified files until size+mtime stabilize
            if stability_wait_sec > 0:
                cur = (int(st.st_size), int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))))
                prev = self._pending_sizes.get(entry.name)
                if prev != cur:
                    self._pending_sizes[entry.name] = cur
                    skipped_unstable.append(
                        {"file": entry.name, "reason": "文件仍在写入或刚变动，等待下一次扫描确认写完"}
                    )
                    continue
                self._pending_sizes.pop(entry.name, None)

            fkey = f"{entry.name}|{st.st_size}|{int(st.st_mtime)}"
            with self._lock, self._connect() as conn:
                already = conn.execute("SELECT 1 FROM drop_folder_seen WHERE file_key = ?", (fkey,)).fetchone()
            if already:
                continue

            try:
                text = entry.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue

            parsed = parse_any_dropped_input(entry.name, text)
            file_items = list(parsed.get("items") or [])
            file_errors = list(parsed.get("errors") or [])
            imported_errors.extend(file_errors)

            # Atomic single-transaction persistence: insert drop_inbox rows FIRST, then drop_folder_seen!
            with self._lock, self._connect() as conn:
                for idx, it in enumerate(file_items, 1):
                    u = str(it.get("url") or "").strip()
                    if not u:
                        continue
                    line_no = int(it.get("source_line") or it.get("line") or it.get("row") or idx)
                    title = str(it.get("title") or u)
                    inbox_id = f"{fkey}|{line_no}|{idx}"
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO drop_inbox (
                            inbox_id, file_key, source_file, line_no, url, title, status, error, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'pending', '', ?)
                        """,
                        (inbox_id, fkey, entry.name, line_no, u, title, now),
                    )
                    if u not in seen_urls:
                        seen_urls.add(u)
                        imported_items.append(
                            {
                                **it,
                                "inbox_id": inbox_id,
                                "source_file": entry.name,
                                "source_line": line_no,
                                "from_drop_file": entry.name,
                            }
                        )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO drop_folder_seen (
                        file_key, filename, size_bytes, mtime, imported_count, imported_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (fkey, entry.name, st.st_size, st.st_mtime, len(file_items), now),
                )
            imported_files += 1

        inbox_items = self.list_inbox(status="pending")
        return {
            "ok": True,
            "imported_files": imported_files,
            "items": imported_items,
            "urls": [x["url"] for x in imported_items],
            "errors": imported_errors,
            "skipped_unstable_files": skipped_unstable,
            "inbox_items": inbox_items,
            "inbox_count": len(inbox_items),
        }
