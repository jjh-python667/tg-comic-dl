from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional


class HabitRuleStore:
    """
    Reversible, auditable per-channel/source habit rules (Section 05 #7).

    - Saved ONLY when the user explicitly selects "以后对此频道沿用".
    - Records scope, source, enabled flag, and recent hit history.
    - Precedence: Account/Disk/Quota Boundaries > Ad-hoc Intent > Channel Habit Rule.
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
                CREATE TABLE IF NOT EXISTS habit_rules (
                    rule_id TEXT PRIMARY KEY,
                    chat_key TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    scope_desc TEXT NOT NULL DEFAULT '',
                    rule_source TEXT NOT NULL DEFAULT 'explicit_user_choice',
                    actions_json TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    hits_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_habit_chat ON habit_rules(chat_key, enabled)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS habit_undo_log (
                    undo_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    op TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    prev_row_json TEXT,
                    created_at REAL NOT NULL
                )
                """
            )

    def _row_to_dict(self, row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "rule_id": row["rule_id"],
            "chat_key": row["chat_key"],
            "title": row["title"],
            "scope_desc": row["scope_desc"],
            "rule_source": row["rule_source"],
            "actions": json.loads(row["actions_json"] or "{}"),
            "enabled": bool(row["enabled"]),
            "recent_hits": json.loads(row["hits_json"] or "[]")[-20:],
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
        }

    def save_rule(
        self,
        chat_key: str,
        actions: Dict[str, Any],
        *,
        title: str = "",
        scope_desc: str = "",
        rule_source: str = "用户勾选「以后对此频道沿用」",
    ) -> Dict[str, Any]:
        ck = (chat_key or "").strip().lstrip("@").lower()
        if not ck:
            raise ValueError("缺少频道标识")
        # Strip any forbidden boundary keys so a habit rule can NEVER override account/disk/quota/path limits!
        forbidden = {"output_dir", "max_download_gb", "max_download_files", "proxy", "account", "delete_files"}
        safe_actions = {k: v for k, v in (actions or {}).items() if str(k).lower() not in forbidden}
        now = time.time()
        rid = f"rule_{uuid.uuid4().hex[:10]}"
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO habit_rules (
                    rule_id, chat_key, title, scope_desc, rule_source,
                    actions_json, enabled, hits_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, '[]', ?, ?)
                """,
                (
                    rid,
                    ck,
                    title or f"频道 @{ck} 偏好规则",
                    scope_desc or f"仅作用于频道 @{ck}",
                    rule_source,
                    json.dumps(safe_actions, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM habit_rules WHERE rule_id = ?", (rid,)).fetchone()
            assert row is not None
            conn.execute(
                "INSERT INTO habit_undo_log (op, rule_id, prev_row_json, created_at) VALUES ('create', ?, NULL, ?)",
                (rid, now),
            )
            return self._row_to_dict(row)

    def list_rules(self, *, chat_key: str = "") -> List[Dict[str, Any]]:
        ck = (chat_key or "").strip().lstrip("@").lower()
        with self._lock, self._connect() as conn:
            if ck:
                rows = conn.execute(
                    "SELECT * FROM habit_rules WHERE chat_key = ? ORDER BY updated_at DESC",
                    (ck,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM habit_rules ORDER BY updated_at DESC").fetchall()
            return [self._row_to_dict(r) for r in rows]

    def set_enabled(self, rule_id: str, enabled: bool) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            prev = conn.execute("SELECT * FROM habit_rules WHERE rule_id = ?", (str(rule_id),)).fetchone()
            if prev is None:
                return None
            now = time.time()
            conn.execute(
                "INSERT INTO habit_undo_log (op, rule_id, prev_row_json, created_at) VALUES ('update', ?, ?, ?)",
                (str(rule_id), json.dumps(dict(prev), ensure_ascii=False), now),
            )
            conn.execute(
                "UPDATE habit_rules SET enabled = ?, updated_at = ? WHERE rule_id = ?",
                (1 if enabled else 0, now, str(rule_id)),
            )
            row = conn.execute("SELECT * FROM habit_rules WHERE rule_id = ?", (str(rule_id),)).fetchone()
            return self._row_to_dict(row) if row else None

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock, self._connect() as conn:
            prev = conn.execute("SELECT * FROM habit_rules WHERE rule_id = ?", (str(rule_id),)).fetchone()
            if prev is None:
                return False
            conn.execute(
                "INSERT INTO habit_undo_log (op, rule_id, prev_row_json, created_at) VALUES ('delete', ?, ?, ?)",
                (str(rule_id), json.dumps(dict(prev), ensure_ascii=False), time.time()),
            )
            cur = conn.execute("DELETE FROM habit_rules WHERE rule_id = ?", (str(rule_id),))
            return cur.rowcount > 0

    def undo_last(self) -> Dict[str, Any]:
        """Undo the most recent habit rule create/update/delete operation (T19)."""
        with self._lock, self._connect() as conn:
            entry = conn.execute("SELECT * FROM habit_undo_log ORDER BY undo_id DESC LIMIT 1").fetchone()
            if entry is None:
                return {"ok": False, "undone": False, "error": "没有可撤销的偏好规则改动"}
            uid = int(entry["undo_id"])
            op = str(entry["op"])
            rid = str(entry["rule_id"])
            prev_raw = entry["prev_row_json"]
            if op == "create":
                conn.execute("DELETE FROM habit_rules WHERE rule_id = ?", (rid,))
            elif op in ("update", "delete") and prev_raw:
                prev = json.loads(prev_raw)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO habit_rules (
                        rule_id, chat_key, title, scope_desc, rule_source,
                        actions_json, enabled, hits_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        prev["rule_id"],
                        prev["chat_key"],
                        prev["title"],
                        prev["scope_desc"],
                        prev["rule_source"],
                        prev["actions_json"],
                        prev["enabled"],
                        prev["hits_json"],
                        prev["created_at"],
                        prev["updated_at"],
                    ),
                )
            conn.execute("DELETE FROM habit_undo_log WHERE undo_id = ?", (uid,))
        return {"ok": True, "undone": True, "op": op, "rule_id": rid, "rules": self.list_rules()}

    def clear_all(self) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM habit_rules")
            return cur.rowcount

    def resolve_effective_actions(
        self,
        chat_key: str,
        *,
        adhoc_overrides: Optional[Dict[str, Any]] = None,
        dry_run: bool = False,
        context_note: str = "",
    ) -> Dict[str, Any]:
        """Resolve effective channel rules with ad-hoc intent strictly overriding saved habit rules."""
        ck = (chat_key or "").strip().lstrip("@").lower()
        applied: Dict[str, Any] = {}
        matched_rule_ids: List[str] = []
        rules = [r for r in self.list_rules(chat_key=ck) if r["enabled"]]
        for r in reversed(rules):  # oldest first -> newest wins among saved rules
            applied.update(r["actions"])
            matched_rule_ids.append(r["rule_id"])

        overridden_keys: List[str] = []
        if adhoc_overrides:
            for k, v in adhoc_overrides.items():
                if v is not None and v != "":
                    if k in applied and applied[k] != v:
                        overridden_keys.append(k)
                    applied[k] = v

        if not dry_run and matched_rule_ids:
            hit_rec = {"ts": time.time(), "context": context_note[:120], "overridden": overridden_keys}
            with self._lock, self._connect() as conn:
                for rid in matched_rule_ids:
                    row = conn.execute("SELECT hits_json FROM habit_rules WHERE rule_id = ?", (rid,)).fetchone()
                    if row:
                        hits = json.loads(row["hits_json"] or "[]")
                        hits.append(hit_rec)
                        conn.execute(
                            "UPDATE habit_rules SET hits_json = ?, updated_at = ? WHERE rule_id = ?",
                            (json.dumps(hits[-50:], ensure_ascii=False), time.time(), rid),
                        )

        return {
            "chat_key": ck,
            "dry_run": dry_run,
            "matched_rule_ids": matched_rule_ids,
            "overridden_by_adhoc": overridden_keys,
            "effective_actions": applied,
        }
