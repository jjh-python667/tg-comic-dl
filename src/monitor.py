from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence


class SavedMessagesSyncStore:
    """
    Workflows #25 & #26: Incremental Saved Messages sync cursor + triage state.

    - Tracks last scanned msg_id & processed item hashes so restarts NEVER duplicate items or silently skip unprocessed ones.
    - Classifies items into `direct_media`, `forwarded_post`, `text_link`, and `origin_inaccessible_with_local_copy`.
    - Detects edited old messages cleanly.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS saved_sync_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS saved_sync_items (
                    msg_id INTEGER PRIMARY KEY,
                    url TEXT NOT NULL,
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    msg_date INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    origin_accessible INTEGER NOT NULL DEFAULT 1,
                    has_local_copy INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )

    def get_cursor(self) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM saved_sync_state WHERE key = 'last_scanned_msg_id'").fetchone()
            last_id = int(row["value"]) if row else 0
            row_ts = conn.execute("SELECT value FROM saved_sync_state WHERE key = 'last_synced_at'").fetchone()
            last_ts = float(row_ts["value"]) if row_ts else 0.0
            pending = conn.execute("SELECT COUNT(*) AS c FROM saved_sync_items WHERE status = 'pending'").fetchone()["c"]
            return {
                "last_scanned_msg_id": last_id,
                "last_synced_at": last_ts,
                "pending_count": int(pending or 0),
            }

    @staticmethod
    def _content_hash(item: Dict[str, Any]) -> str:
        raw = json.dumps(
            {
                "url": item.get("url") or "",
                "title": item.get("title") or "",
                "category": item.get("item_category") or item.get("category") or "",
                "size": item.get("estimated_size_bytes") or 0,
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def ingest_scan_results(
        self,
        raw_items: Sequence[Dict[str, Any]],
        *,
        backfill_since_ts: int = 0,
    ) -> Dict[str, Any]:
        """Incrementally merge newly scanned Saved Messages items, detecting edits and avoiding duplicates (T11)."""
        now = time.time()
        new_items: List[Dict[str, Any]] = []
        edited_items: List[Dict[str, Any]] = []
        skipped_duplicate = 0
        max_seen_id = 0

        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM saved_sync_state WHERE key = 'last_scanned_msg_id'").fetchone()
            prev_cursor = int(row["value"]) if row else 0
            max_seen_id = prev_cursor

            existing_rows = {
                int(r["msg_id"]): dict(r)
                for r in conn.execute("SELECT * FROM saved_sync_items").fetchall()
            }
            seen_urls = {str(r["url"]).lower() for r in existing_rows.values() if r["status"] in ("pending", "enqueued", "done")}

            for raw in raw_items:
                mid = int(raw.get("saved_msg_id") or raw.get("msg_id") or raw.get("post_id") or 0)
                if mid <= 0:
                    continue
                msg_date = int(raw.get("date") or 0)
                if backfill_since_ts > 0 and msg_date > 0 and msg_date < backfill_since_ts:
                    continue

                if mid > max_seen_id:
                    max_seen_id = mid

                cat = str(raw.get("item_category") or raw.get("category") or "link")
                origin_ok = bool(raw.get("origin_accessible", not bool(raw.get("cannot_trace_source", False))))
                has_local = bool(raw.get("has_local_copy", cat == "direct_media"))
                cannot_trace = bool(raw.get("cannot_trace_source", not origin_ok))
                untraceable_reason = str(raw.get("untraceable_reason") or "")
                forward_source = raw.get("forward_source")
                if not origin_ok and has_local:
                    cat = "origin_inaccessible_with_local_copy"
                    if not untraceable_reason:
                        untraceable_reason = "原帖已失效、隐藏出处或无权限，无法追溯原帖评论区，仅可处理收藏夹内原件"

                url = str(raw.get("url") or f"tg://saved/{mid}")
                title = str(raw.get("title") or url)
                chash = self._content_hash(raw)

                prev = existing_rows.get(mid)
                if prev is not None:
                    if prev["content_hash"] != chash:
                        # Old message was edited! Surface as edited diff without duplicating!
                        conn.execute(
                            """
                            UPDATE saved_sync_items
                            SET url=?, category=?, title=?, content_hash=?, payload_json=?, updated_at=?, status='pending'
                            WHERE msg_id=?
                            """,
                            (url, cat, title, chash, json.dumps(raw, ensure_ascii=False), now, mid),
                        )
                        edited_items.append({**dict(raw), "msg_id": mid, "triage_category": cat, "edited": True})
                    else:
                        skipped_duplicate += 1
                    continue

                if url.lower() in seen_urls:
                    skipped_duplicate += 1
                    continue
                seen_urls.add(url.lower())

                conn.execute(
                    """
                    INSERT INTO saved_sync_items (
                        msg_id, url, category, title, content_hash, msg_date,
                        status, origin_accessible, has_local_copy, payload_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                    """,
                    (
                        mid,
                        url,
                        cat,
                        title,
                        chash,
                        msg_date,
                        1 if origin_ok else 0,
                        1 if has_local else 0,
                        json.dumps(raw, ensure_ascii=False),
                        now,
                    ),
                )
                new_items.append(
                    {
                        **dict(raw),
                        "msg_id": mid,
                        "triage_category": cat,
                        "forward_source": forward_source,
                        "cannot_trace_source": cannot_trace,
                        "untraceable_reason": untraceable_reason,
                        "fallback_note": (
                            untraceable_reason or "原帖已失效或无权限，但收藏夹内原件仍可单独保存"
                            if cat == "origin_inaccessible_with_local_copy" or cannot_trace
                            else ""
                        ),
                    }
                )

            conn.execute(
                "INSERT OR REPLACE INTO saved_sync_state (key, value) VALUES ('last_scanned_msg_id', ?)",
                (str(max_seen_id),),
            )
            conn.execute(
                "INSERT OR REPLACE INTO saved_sync_state (key, value) VALUES ('last_synced_at', ?)",
                (str(now),),
            )

        return {
            "new_items": new_items,
            "edited_items": edited_items,
            "skipped_duplicate": skipped_duplicate,
            "last_scanned_msg_id": max_seen_id,
            "pending_items": self.list_items(status="pending"),
        }

    def mark_status(self, msg_ids: Sequence[int], status: str) -> int:
        if status not in ("pending", "enqueued", "done", "dismissed"):
            raise ValueError(f"无效状态：{status}")
        mids = [int(m) for m in msg_ids if int(m) > 0]
        if not mids:
            return 0
        with self._lock, self._connect() as conn:
            slots = ",".join("?" for _ in mids)
            cur = conn.execute(
                f"UPDATE saved_sync_items SET status = ?, updated_at = ? WHERE msg_id IN ({slots})",
                [status, time.time(), *mids],
            )
            return cur.rowcount

    def list_items(self, *, status: str = "") -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM saved_sync_items WHERE status = ? ORDER BY msg_id DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM saved_sync_items ORDER BY msg_id DESC").fetchall()
            out = []
            for r in rows:
                payload = json.loads(r["payload_json"] or "{}")
                out.append(
                    {
                        **payload,
                        "msg_id": int(r["msg_id"]),
                        "url": r["url"],
                        "triage_category": r["category"],
                        "title": r["title"],
                        "status": r["status"],
                        "origin_accessible": bool(r["origin_accessible"]),
                        "has_local_copy": bool(r["has_local_copy"]),
                    }
                )
            return out


class OldPostMonitorStore:
    """
    Workflow #29 & T11: Watchlist for old-post supplement monitoring (diff-only; NEVER overwrites locked snapshots!).
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS post_monitors (
                    url TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    baseline_snapshot_json TEXT NOT NULL,
                    last_diff_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    last_checked_at REAL NOT NULL DEFAULT 0
                )
                """
            )

    def watch_post(self, url: str, *, title: str, baseline_snapshot: Dict[str, Any]) -> Dict[str, Any]:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO post_monitors (
                    url, title, baseline_snapshot_json, last_diff_json, created_at, last_checked_at
                ) VALUES (?, ?, ?, '{}', ?, 0)
                """,
                (url, title, json.dumps(baseline_snapshot, ensure_ascii=False), now),
            )
        return {"ok": True, "url": url, "title": title}

    def list_watched(self) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM post_monitors ORDER BY created_at DESC").fetchall()
            return [
                {
                    "url": r["url"],
                    "title": r["title"],
                    "last_diff": json.loads(r["last_diff_json"] or "{}"),
                    "created_at": float(r["created_at"] or 0.0),
                    "last_checked_at": float(r["last_checked_at"] or 0.0),
                    "baseline_item_count": len(json.loads(r["baseline_snapshot_json"] or "{}").get("items") or []),
                }
                for r in rows
            ]

    def check_diff_without_mutating_baseline(self, url: str, fresh_snapshot: Dict[str, Any]) -> Dict[str, Any]:
        """Compute newly added comments, replaced media, and removed items WITHOUT overwriting the original baseline snapshot!"""
        from .inspector import diff_snapshots

        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM post_monitors WHERE url = ?", (url,)).fetchone()
            if row is None:
                return {"ok": False, "error": "该帖子未在补档监测列表中"}
            baseline = json.loads(row["baseline_snapshot_json"] or "{}")
            baseline_ids = [str(it.get("item_id") or "") for it in (baseline.get("items") or [])]
            diff = diff_snapshots(baseline, fresh_snapshot, baseline_ids)
            diff["baseline_preserved"] = True
            diff["checked_at"] = time.time()
            # Store ONLY last_diff_json; baseline_snapshot_json remains IMMUTABLE!
            conn.execute(
                "UPDATE post_monitors SET last_diff_json = ?, last_checked_at = ? WHERE url = ?",
                (json.dumps(diff, ensure_ascii=False), diff["checked_at"], url),
            )
            return {"ok": True, "url": url, "diff": diff}
