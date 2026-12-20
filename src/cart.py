from __future__ import annotations

import json
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .inspector import SnapshotStore, build_locked_manifest, compute_manifest_hash, diff_snapshots
from .parser import ParsedLink, parse_any_link
from .smart_rules import SCOPE_LABELS


def _safe_disk_usage(target_dir: Path) -> Tuple[int, int]:
    """Return `(free_bytes, total_bytes)` for `target_dir` (walking up to existing ancestor if needed)."""
    probe = Path(target_dir)
    try:
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        usage = shutil.disk_usage(probe)
        return int(usage.free), int(usage.total)
    except OSError:
        return 0, 0


class DownloadCartStore:
    """Unified SQLite-backed download cart (待下载清单) shared by all 10 discovery entry points."""

    def __init__(self, db_path: Path, snapshot_store: Optional[SnapshotStore] = None) -> None:
        self.db_path = Path(db_path)
        self.snapshot_store = snapshot_store
        self._lock = threading.RLock()
        self._undo_stack: List[Dict[str, Any]] = []
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS cart_entries (
                        cart_id TEXT PRIMARY KEY,
                        snapshot_id TEXT NOT NULL DEFAULT '',
                        target_key TEXT NOT NULL DEFAULT '',
                        canonical_url TEXT NOT NULL,
                        title TEXT NOT NULL,
                        channel_title TEXT NOT NULL DEFAULT '',
                        scope TEXT NOT NULL DEFAULT 'post_and_comments',
                        scope_label TEXT NOT NULL DEFAULT '',
                        selected_item_ids_json TEXT NOT NULL DEFAULT '[]',
                        custom_title TEXT NOT NULL DEFAULT '',
                        category_override TEXT NOT NULL DEFAULT '',
                        checked INTEGER NOT NULL DEFAULT 1,
                        manifest_hash TEXT NOT NULL DEFAULT '',
                        locked_manifest_json TEXT NOT NULL DEFAULT '{}',
                        drift_status TEXT NOT NULL DEFAULT 'clean',
                        drift_summary TEXT NOT NULL DEFAULT '',
                        added_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_cart_added ON cart_entries (added_at ASC)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_cart_target ON cart_entries (target_key)")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS saved_cart_plans (
                        plan_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        work_count INTEGER NOT NULL DEFAULT 0,
                        file_count INTEGER NOT NULL DEFAULT 0,
                        created_at REAL NOT NULL,
                        payload_json TEXT NOT NULL
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> Dict[str, Any]:
        try:
            selected_ids = json.loads(str(row["selected_item_ids_json"] or "[]"))
        except Exception:
            selected_ids = []
        try:
            locked_manifest = json.loads(str(row["locked_manifest_json"] or "{}"))
        except Exception:
            locked_manifest = {}
        return {
            "cart_id": str(row["cart_id"]),
            "snapshot_id": str(row["snapshot_id"] or ""),
            "target_key": str(row["target_key"] or ""),
            "canonical_url": str(row["canonical_url"] or ""),
            "title": str(row["title"] or ""),
            "channel_title": str(row["channel_title"] or ""),
            "scope": str(row["scope"] or "post_and_comments"),
            "scope_label": str(row["scope_label"] or SCOPE_LABELS.get(str(row["scope"] or ""), "")),
            "selected_item_ids": [str(x) for x in selected_ids if x],
            "custom_title": str(row["custom_title"] or ""),
            "category_override": str(row["category_override"] or ""),
            "checked": bool(row["checked"]),
            "manifest_hash": str(row["manifest_hash"] or ""),
            "locked_manifest": locked_manifest if isinstance(locked_manifest, dict) else {},
            "drift_status": str(row["drift_status"] or "clean"),
            "drift_summary": str(row["drift_summary"] or ""),
            "added_at": float(row["added_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
        }

    @staticmethod
    def _item_transfer_key(it: Dict[str, Any], manifest: Dict[str, Any]) -> Tuple[str, str]:
        """Return `(transfer_key, key_kind)` for network-transfer deduplication across books.

        IMPORTANT (T05):
        - Telegraph items MUST NEVER be keyed by `(host, page_index)` — that collides different articles on the same domain!
          Key Telegraph transfers by canonical media URL / media_key (`TelegraphImg:<url>`).
        - Telegram items use `media_key` if available, else `(source_chat_id, msg_id)` when `source_chat_id` is real.
        """
        is_tgph = bool(manifest.get("is_telegraph")) or str(it.get("item_id") or "").startswith("tgph")
        mk = str(it.get("media_key") or "").strip()
        url_val = str(it.get("url") or "").strip()
        if is_tgph and url_val:
            return f"url:{url_val}", "url"
        if mk:
            return f"mk:{mk}", "media_key"
        src_cid = str(it.get("source_chat_id") or "").strip()
        mid = int(it.get("msg_id") or 0)
        if not is_tgph and mid > 0:
            if src_cid and src_cid != "0":
                return f"tg:{src_cid}:{mid}", "source_msg"
            chat_part = str(manifest.get("chat") or "").strip().lower()
            post_part = int(manifest.get("post_id") or 0)
            origin_part = str(it.get("origin") or "comment")
            if chat_part:
                return f"tg_post:{chat_part}:{post_part}:{origin_part}:{mid}", "post_msg"
        sid = str(it.get("source_identity") or it.get("item_id") or "")
        return (f"id:{sid}", "item_id") if sid else ("", "")

    def _push_undo_snapshot(self, label: str) -> None:
        with self._lock:
            self._undo_stack.append({"label": label, "entries": self.list_raw_entries(), "at": time.time()})
            if len(self._undo_stack) > 15:
                self._undo_stack = self._undo_stack[-15:]

    def undo_last(self) -> Dict[str, Any]:
        """Restore the cart to its state before the last mutation (T05 undo support)."""
        with self._lock:
            if not self._undo_stack:
                return {"ok": False, "error": "没有可撤销的清单操作。"}
            snap = self._undo_stack.pop()
            entries = snap["entries"]
            conn = self._connect()
            try:
                conn.execute("DELETE FROM cart_entries")
                for e in entries:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO cart_entries (
                            cart_id, snapshot_id, target_key, canonical_url, title, channel_title,
                            scope, scope_label, selected_item_ids_json, custom_title, category_override,
                            checked, manifest_hash, locked_manifest_json, drift_status, drift_summary,
                            added_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            e["cart_id"],
                            e["snapshot_id"],
                            e["target_key"],
                            e["canonical_url"],
                            e["title"],
                            e["channel_title"],
                            e["scope"],
                            e["scope_label"],
                            json.dumps(e["selected_item_ids"], ensure_ascii=False),
                            e["custom_title"],
                            e["category_override"],
                            1 if e["checked"] else 0,
                            e["manifest_hash"],
                            json.dumps(e["locked_manifest"], ensure_ascii=False),
                            e["drift_status"],
                            e["drift_summary"],
                            e["added_at"],
                            e["updated_at"],
                        ),
                    )
                conn.commit()
            finally:
                conn.close()
        return {"ok": True, "undone_action": snap["label"], "restored_count": len(entries)}

    def add_or_update(
        self,
        snapshot: Dict[str, Any],
        selected_item_ids: Sequence[str],
        *,
        scope: str = "",
        scope_override: str = "",
        confirm_main_only: bool = False,
        follow_sequels: bool = False,
        selected_sequel_urls: Sequence[str] = (),
        custom_title: str = "",
        category_override: str = "",
        checked: bool = True,
        cart_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Add an inspected work to the persistent Cart with an immutable locked manifest."""
        sel_ids = list(dict.fromkeys(str(x) for x in selected_item_ids if str(x or "").strip()))
        if not sel_ids:
            raise ValueError("请至少勾选 1 个文件再加入待下载清单。")

        eff_scope = scope or str((snapshot.get("selection") or {}).get("scope") or "custom_files")
        # T01 guard: if comments are unverified and user tries to add main-post-only without explicit confirmation, require confirm!
        if (
            snapshot.get("scope_verified") is False
            and not (scope_override == "main_only" or confirm_main_only)
            and not any(
                str(it.get("origin") or "") == "comment"
                for it in (snapshot.get("items") or [])
                if str(it.get("item_id") or "") in set(sel_ids)
            )
            and eff_scope in ("post_and_comments", "main_post", "")
        ):
            headline = str(snapshot.get("unverified_headline") or "评论区未核实")
            raise ValueError(f"{headline}。请先重试评论，或显式确认「仅存主帖」(scope_override='main_only')。")

        manifest = build_locked_manifest(
            snapshot,
            sel_ids,
            scope=eff_scope,
            scope_override=scope_override,
            confirm_main_only=confirm_main_only,
            follow_sequels=follow_sequels,
            selected_sequel_urls=selected_sequel_urls,
            custom_title=custom_title,
            category_override=category_override,
        )
        if not manifest["items"]:
            raise ValueError("勾选的文件在当前解析结果中不存在，请重新核对。")

        now = time.time()
        target_key = str(snapshot.get("target_key") or "")
        canonical_url = str(snapshot.get("canonical_url") or "")
        display_title = (custom_title or "").strip() or str(snapshot.get("title") or canonical_url)
        channel_title = str(snapshot.get("channel_title") or snapshot.get("chat") or "")
        snapshot_id = str(snapshot.get("snapshot_id") or "")

        if self.snapshot_store is not None and snapshot_id:
            self.snapshot_store.save(snapshot)

        self._push_undo_snapshot(f"加入/更新《{display_title}》")
        with self._lock:
            conn = self._connect()
            try:
                existing_id = cart_id
                if not existing_id and target_key:
                    row = conn.execute(
                        "SELECT cart_id FROM cart_entries WHERE target_key = ? LIMIT 1",
                        (target_key,),
                    ).fetchone()
                    if row:
                        existing_id = str(row["cart_id"])

                cid = existing_id or f"cart_{uuid.uuid4().hex[:10]}"
                prev_added = now
                if existing_id:
                    row_a = conn.execute(
                        "SELECT added_at FROM cart_entries WHERE cart_id = ?",
                        (cid,),
                    ).fetchone()
                    if row_a:
                        prev_added = float(row_a["added_at"] or now)

                conn.execute(
                    """
                    INSERT OR REPLACE INTO cart_entries (
                        cart_id, snapshot_id, target_key, canonical_url, title, channel_title,
                        scope, scope_label, selected_item_ids_json, custom_title, category_override,
                        checked, manifest_hash, locked_manifest_json, drift_status, drift_summary,
                        added_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid,
                        snapshot_id,
                        target_key,
                        canonical_url,
                        display_title,
                        channel_title,
                        manifest["scope"],
                        SCOPE_LABELS.get(manifest["scope"], manifest["scope"]),
                        json.dumps(sel_ids, ensure_ascii=False),
                        (custom_title or "").strip(),
                        (category_override or "").strip(),
                        1 if checked else 0,
                        manifest["manifest_hash"],
                        json.dumps(manifest, ensure_ascii=False),
                        "clean",
                        "",
                        prev_added,
                        now,
                    ),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM cart_entries WHERE cart_id = ?", (cid,)).fetchone()
                assert row is not None
                return self._row_to_entry(row)
            finally:
                conn.close()

    def get_entry(self, cart_id: str) -> Optional[Dict[str, Any]]:
        if not cart_id:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM cart_entries WHERE cart_id = ?", (str(cart_id),)).fetchone()
                return self._row_to_entry(row) if row else None
            finally:
                conn.close()

    def list_raw_entries(self) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM cart_entries ORDER BY added_at ASC").fetchall()
                return [self._row_to_entry(r) for r in rows]
            finally:
                conn.close()

    def toggle_entry(self, cart_id: str, checked: bool) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE cart_entries SET checked = ?, updated_at = ? WHERE cart_id = ?",
                    (1 if checked else 0, time.time(), str(cart_id)),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def toggle_all(self, checked: bool) -> int:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE cart_entries SET checked = ?, updated_at = ?",
                    (1 if checked else 0, time.time()),
                )
                conn.commit()
                return int(cur.rowcount or 0)
            finally:
                conn.close()

    def remove_entry(self, cart_id: str) -> bool:
        self._push_undo_snapshot("移除清单条目")
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM cart_entries WHERE cart_id = ?", (str(cart_id),))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def clear(self, *, checked_only: bool = False) -> int:
        self._push_undo_snapshot("清空清单")
        with self._lock:
            conn = self._connect()
            try:
                if checked_only:
                    cur = conn.execute("DELETE FROM cart_entries WHERE checked = 1")
                else:
                    cur = conn.execute("DELETE FROM cart_entries")
                conn.commit()
                return int(cur.rowcount or 0)
            finally:
                conn.close()

    def record_drift_check(self, cart_id: str, fresh_snapshot: Dict[str, Any]) -> Dict[str, Any]:
        """Compare a cart item's locked manifest against a fresh online snapshot without auto-checking new items."""
        entry = self.get_entry(cart_id)
        if not entry:
            raise KeyError("未找到对应的待下载条目。")
        old_snap = (
            self.snapshot_store.get(entry["snapshot_id"])
            if (self.snapshot_store and entry["snapshot_id"])
            else None
        )
        if old_snap is None:
            # Reconstruct minimal snapshot from locked manifest for diffing
            old_snap = {"items": list((entry.get("locked_manifest") or {}).get("items") or [])}

        diff = diff_snapshots(old_snap, fresh_snapshot, entry["selected_item_ids"])
        if diff["has_drift"]:
            status = "drifted"
        elif diff["added_count"] > 0:
            status = "new_available"
        else:
            status = "clean"

        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE cart_entries SET drift_status = ?, drift_summary = ?, updated_at = ? WHERE cart_id = ?",
                    (status, diff["summary"], time.time(), str(cart_id)),
                )
                conn.commit()
            finally:
                conn.close()
        return {"cart_id": cart_id, "drift_status": status, **diff}

    def get_summary(self, output_dir: Path) -> Dict[str, Any]:
        """Compute complete Cart view separating logical book slots vs unique network transfers (T05)."""
        raw_entries = self.list_raw_entries()
        seen_transfers: Dict[str, Tuple[str, str]] = {}  # transfer_key -> (first_work_title, first_item_id)

        checked_works = 0
        raw_selected_files = 0
        unique_selected_files = 0
        excluded_duplicates = 0
        unknown_size_count = 0
        estimated_bytes = 0
        drifted_works = 0
        dedup_reasons: List[Dict[str, Any]] = []

        enriched_entries: List[Dict[str, Any]] = []
        for entry in raw_entries:
            manifest = entry.get("locked_manifest") or {}
            items = list(manifest.get("items") or [])
            work_dup_count = 0
            work_eff_count = 0
            work_eff_bytes = 0
            work_unknown = 0
            work_dedup_reasons: List[Dict[str, Any]] = []

            if entry["checked"]:
                checked_works += 1
                if entry.get("drift_status") == "drifted":
                    drifted_works += 1
                for idx, it in enumerate(items, 1):
                    raw_selected_files += 1
                    tkey, key_kind = self._item_transfer_key(it, manifest)
                    is_dup = bool(tkey and tkey in seen_transfers)

                    if is_dup:
                        first_title, first_iid = seen_transfers[tkey]
                        excluded_duplicates += 1
                        work_dup_count += 1
                        reason_obj = {
                            "cart_id": entry["cart_id"],
                            "work_title": entry["title"],
                            "item_id": str(it.get("item_id") or ""),
                            "logical_slot_index": int(it.get("logical_slot_index") or it.get("slot_index") or idx),
                            "matched_work_title": first_title,
                            "matched_item_id": first_iid,
                            "match_basis": key_kind,
                            "reason": f"与《{first_title}》共享同一媒体源（{key_kind}），网络传输可复用，本书逻辑页位 #{idx} 仍完整保留",
                        }
                        dedup_reasons.append(reason_obj)
                        work_dedup_reasons.append(reason_obj)
                        continue

                    if tkey:
                        seen_transfers[tkey] = (str(entry.get("title") or entry["cart_id"]), str(it.get("item_id") or ""))

                    unique_selected_files += 1
                    work_eff_count += 1
                    if it.get("size_known"):
                        sz = int(it.get("size_bytes") or 0)
                        estimated_bytes += sz
                        work_eff_bytes += sz
                    else:
                        unknown_size_count += 1
                        work_unknown += 1
            else:
                work_eff_count = len(items)
                work_eff_bytes = sum(int(x.get("size_bytes") or 0) for x in items if x.get("size_known"))
                work_unknown = sum(1 for x in items if not x.get("size_known"))

            enriched_entries.append(
                {
                    **entry,
                    "file_count": len(items),
                    "logical_page_count": len(items),
                    "effective_file_count": work_eff_count,
                    "network_request_count": work_eff_count,
                    "duplicate_in_cart_count": work_dup_count,
                    "dedup_reasons": work_dedup_reasons,
                    "estimated_bytes": work_eff_bytes,
                    "unknown_size_count": work_unknown,
                    "is_demo": bool(str(entry.get("snapshot_id") or "").startswith("demo_")),
                }
            )

        free_bytes, total_bytes = _safe_disk_usage(output_dir)
        disk_warning = ""
        disk_warning_msg = ""
        if free_bytes > 0 and estimated_bytes > 0:
            if estimated_bytes >= free_bytes:
                disk_warning = "insufficient"
                disk_warning_msg = "预计占用已超过目标磁盘剩余空间，请清理空间或取消部分勾选！"
            elif estimated_bytes >= int(free_bytes * 0.85):
                disk_warning = "low"
                disk_warning_msg = "预计占用超过目标磁盘剩余空间的 85%，请留意可用容量。"

        return {
            "entries": enriched_entries,
            "total_works": len(enriched_entries),
            "checked_works": checked_works,
            "raw_selected_files": raw_selected_files,
            "logical_page_count": raw_selected_files,
            "unique_selected_files": unique_selected_files,
            "network_request_count": unique_selected_files,
            "excluded_duplicates": excluded_duplicates,
            "dedup_reasons": dedup_reasons,
            "can_undo": len(self._undo_stack) > 0,
            "unknown_size_count": unknown_size_count,
            "estimated_bytes": estimated_bytes,
            "disk_free_bytes": free_bytes,
            "disk_total_bytes": total_bytes,
            "disk_warning": disk_warning,
            "disk_warning_msg": disk_warning_msg,
            "drifted_works": drifted_works,
            "output_dir": str(output_dir),
        }

    def prepare_commit_payloads(
        self,
        output_dir: Path,
        *,
        allow_disk_override: bool = False,
        allow_drift_override: bool = False,
        preserve_logical_slots: bool = False,
    ) -> Tuple[List[Tuple[ParsedLink, Dict[str, Any]]], Dict[str, Any]]:
        """Build manifest-locked download job payloads from all checked cart entries.

        T05:
        - Distinct articles on the same Telegraph domain NEVER collide (transfer key uses canonical media URL/media_key, NOT domain+page).
        - For shared assets across books (e.g. shared cover), `logical_items` preserves ALL logical page slots in each book
          while tagging shared transfers with `reuse_from_transfer_key` / `shared_transfer=True`, and `network_items` (or `items`)
          tracks the deduplicated transfer set. When `preserve_logical_slots=True` (or for Telegraph books sharing a cover),
          every book keeps its full logical slot count while marking shared items as reusable transfers!
        """
        summary = self.get_summary(output_dir)
        if summary["checked_works"] <= 0:
            raise ValueError("待下载清单中没有已勾选的作品。")
        if summary["disk_warning"] == "insufficient" and not allow_disk_override:
            raise ValueError(f"磁盘容量不足保护：{summary['disk_warning_msg']}")
        if summary["drifted_works"] > 0 and not allow_drift_override:
            raise ValueError("清单中存在原帖内容已变更的作品，请先重新核对后再确认下载。")

        batch_id = uuid.uuid4().hex
        seen_transfers: Dict[str, Tuple[str, str]] = {}
        payloads: List[Tuple[ParsedLink, Dict[str, Any]]] = []
        committed_cart_ids: List[str] = []

        for entry in summary["entries"]:
            if not entry["checked"]:
                continue
            manifest = dict(entry.get("locked_manifest") or {})
            items = list(manifest.get("items") or [])
            deduped_items: List[Dict[str, Any]] = []
            logical_items: List[Dict[str, Any]] = []
            reused_transfer_items: List[Dict[str, Any]] = []
            for idx, it in enumerate(items, 1):
                tkey, key_kind = self._item_transfer_key(it, manifest)
                slot_it = dict(it)
                slot_it.setdefault("logical_slot_index", int(it.get("slot_index") or idx))
                if tkey and tkey in seen_transfers:
                    first_title, first_iid = seen_transfers[tkey]
                    slot_it["shared_transfer"] = True
                    slot_it["reuse_transfer_key"] = tkey
                    slot_it["dedup_reason"] = f"复用《{first_title}》同源传输（{key_kind}），保留本书第 {slot_it['logical_slot_index']} 页"
                    logical_items.append(slot_it)
                    reused_transfer_items.append(slot_it)
                    continue
                if tkey:
                    seen_transfers[tkey] = (str(entry.get("title") or entry["cart_id"]), str(it.get("item_id") or ""))
                slot_it["shared_transfer"] = False
                slot_it["reuse_transfer_key"] = tkey
                logical_items.append(slot_it)
                deduped_items.append(slot_it)

            effective_items = logical_items if (preserve_logical_slots or manifest.get("is_telegraph")) else deduped_items
            if not effective_items:
                committed_cart_ids.append(entry["cart_id"])
                continue

            link = parse_any_link(entry["canonical_url"])
            if link is None:
                continue

            final_manifest = {
                **manifest,
                "transfer_batch_id": batch_id,
                "items": effective_items,
                "logical_items": logical_items,
                "network_items": deduped_items,
                "reused_transfer_items": reused_transfer_items,
                "logical_page_count": len(logical_items),
                "network_request_count": len(deduped_items),
                "total_items": len(effective_items),
                "manifest_hash": compute_manifest_hash(effective_items),
            }
            overrides: Dict[str, Any] = {
                "locked_manifest": final_manifest,
                "scope": entry["scope"],
                "manifest_hash": final_manifest["manifest_hash"],
                "force_redownload": True,
                "cart_id": entry["cart_id"],
            }
            if entry.get("custom_title"):
                overrides["custom_title"] = entry["custom_title"]
            elif entry.get("title"):
                overrides["custom_title"] = entry["title"]
            if entry.get("category_override") and entry["category_override"] not in ("auto", "自动", "自动智能分类"):
                overrides["category_override"] = entry["category_override"]

            payloads.append((link, overrides))
            committed_cart_ids.append(entry["cart_id"])

        return payloads, {
            **summary,
            "committed_cart_ids": committed_cart_ids,
            "job_count": len(payloads),
        }

    # ------------------------------------------------------------------
    # Save / Load / Export / Import Cart Plans (".tgcart.json")
    # ------------------------------------------------------------------

    def export_plan_payload(self, name: str = "") -> Dict[str, Any]:
        entries = self.list_raw_entries()
        return {
            "format": "tg-comic-dl-cart-plan",
            "version": 2,
            "name": (name or "").strip() or f"下载方案_{time.strftime('%Y%m%d_%H%M')}",
            "exported_at": time.time(),
            "entries": entries,
        }

    def save_plan(self, name: str = "") -> Dict[str, Any]:
        payload = self.export_plan_payload(name=name)
        plan_id = f"plan_{uuid.uuid4().hex[:10]}"
        work_cnt = len(payload["entries"])
        file_cnt = sum(len(e.get("selected_item_ids") or []) for e in payload["entries"])
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO saved_cart_plans (plan_id, name, work_count, file_count, created_at, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (plan_id, payload["name"], work_cnt, file_cnt, now, json.dumps(payload, ensure_ascii=False)),
                )
                conn.commit()
            finally:
                conn.close()
        return {
            "plan_id": plan_id,
            "name": payload["name"],
            "work_count": work_cnt,
            "file_count": file_cnt,
            "created_at": now,
        }

    def list_plans(self) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT plan_id, name, work_count, file_count, created_at "
                    "FROM saved_cart_plans ORDER BY created_at DESC LIMIT 50"
                ).fetchall()
                return [
                    {
                        "plan_id": str(r["plan_id"]),
                        "name": str(r["name"]),
                        "work_count": int(r["work_count"] or 0),
                        "file_count": int(r["file_count"] or 0),
                        "created_at": float(r["created_at"] or 0.0),
                    }
                    for r in rows
                ]
            finally:
                conn.close()

    def load_plan(self, plan_id: str, *, replace: bool = False) -> int:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT payload_json FROM saved_cart_plans WHERE plan_id = ?",
                    (str(plan_id),),
                ).fetchone()
                if not row:
                    raise KeyError("未找到指定下载方案。")
                payload = json.loads(str(row["payload_json"]))
            finally:
                conn.close()
        return self.import_plan_payload(payload, replace=replace)

    def delete_plan(self, plan_id: str) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM saved_cart_plans WHERE plan_id = ?", (str(plan_id),))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def import_plan_payload(self, payload: Dict[str, Any], *, replace: bool = False) -> int:
        if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
            raise ValueError("无效的下载方案文件格式。")
        if replace:
            self.clear()
        imported = 0
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                for raw_e in payload["entries"]:
                    if not isinstance(raw_e, dict) or not raw_e.get("canonical_url"):
                        continue
                    cid = f"cart_{uuid.uuid4().hex[:10]}"
                    sel_ids = [str(x) for x in (raw_e.get("selected_item_ids") or []) if x]
                    manifest = raw_e.get("locked_manifest") if isinstance(raw_e.get("locked_manifest"), dict) else {}
                    scope = str(raw_e.get("scope") or "custom_files")
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO cart_entries (
                            cart_id, snapshot_id, target_key, canonical_url, title, channel_title,
                            scope, scope_label, selected_item_ids_json, custom_title, category_override,
                            checked, manifest_hash, locked_manifest_json, drift_status, drift_summary,
                            added_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            cid,
                            str(raw_e.get("snapshot_id") or ""),
                            str(raw_e.get("target_key") or ""),
                            str(raw_e.get("canonical_url") or ""),
                            str(raw_e.get("title") or raw_e.get("canonical_url")),
                            str(raw_e.get("channel_title") or ""),
                            scope,
                            SCOPE_LABELS.get(scope, scope),
                            json.dumps(sel_ids, ensure_ascii=False),
                            str(raw_e.get("custom_title") or ""),
                            str(raw_e.get("category_override") or ""),
                            1 if raw_e.get("checked", True) else 0,
                            str(raw_e.get("manifest_hash") or manifest.get("manifest_hash") or ""),
                            json.dumps(manifest, ensure_ascii=False),
                            "clean",
                            "",
                            now,
                            now,
                        ),
                    )
                    imported += 1
                conn.commit()
            finally:
                conn.close()
        return imported
