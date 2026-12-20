from __future__ import annotations

import http.client
import io
import json
import shutil
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from PIL import Image

from src.jobs import ConfigStore, JobManager
from src.library import ComicLibrary
from src.server import make_handler


def _make_png(rgb: tuple[int, int, int] = (40, 80, 120)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), rgb).save(buf, format="PNG")
    return buf.getvalue()


class TestP2Enhancements(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tg_p2_test_"))
        (self.tmp / "data").mkdir(parents=True, exist_ok=True)
        self.out_dir = self.tmp / "real_library"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.cfg = ConfigStore(self.tmp / "data" / "config.json")
        self.cfg.update({"output_dir": str(self.out_dir), "proxy": "", "make_cbz": True, "make_pdf": False})
        self.lib = ComicLibrary(self.out_dir, project_root=self.tmp)
        self.jm = JobManager(self.tmp, self.cfg, library=self.lib)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.tmp, self.cfg, self.jm))
        self.port = self.srv.server_address[1]
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()

    def tearDown(self) -> None:
        try:
            self.srv.shutdown()
            self.srv.server_close()
        except Exception:
            pass
        self.th.join(timeout=2.0)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _req(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        headers: dict | None = None,
    ) -> tuple[int, dict, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            hdrs = dict(headers or {})
            body = None
            if payload is not None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
                hdrs["Content-Length"] = str(len(body))
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # T23 (Part A): Commute pack with already-read & unknown-size items (no auto-download!)
    # ------------------------------------------------------------------
    def test_t23_commute_pack_already_read_unknown_size_and_no_auto_download(self) -> None:
        # Create 4 real works in library with distinct states
        specs = [
            ("w_reading", "在读漫画 第1话", 20, 600 * 1024 * 1024, 5),      # currently reading -> priority #1
            ("w_done", "已读完漫画 第1话", 30, 500 * 1024 * 1024, 30),       # already read -> excluded by default
            ("w_unread", "未读漫画 第1话", 25, 900 * 1024 * 1024, 0),       # unread -> fits remaining budget
            ("w_unknown", "未知体积漫画 第1话", 15, 0, 0),                   # size_known=False -> unknown_pending, NEVER auto-selected
            ("w_too_big", "超大漫画 第1话", 40, 1600 * 1024 * 1024, 0),     # exceeds remaining budget (600+1600 > 2048 MiB) -> skipped
        ]
        for cid, title, pages, sz, read_p in specs:
            d = self.out_dir / cid
            d.mkdir(parents=True, exist_ok=True)
            (d / "001.png").write_bytes(_make_png())
            self.lib.record_comic(
                comic_id=cid,
                chat="commute_chan",
                post_id=abs(hash(cid)) % 100000 + 1,
                source_url=f"https://t.me/commute_chan/{abs(hash(cid)) % 100000 + 1}",
                title=title,
                series_name=title,
                category="漫画",
                folder_path=str(d),
                page_count=pages,
                total_bytes=sz,
            )
            if read_p > 0:
                self.lib.save_reading_progress(cid, page_index=read_p)

        st, _, raw = self._req(
            "POST",
            "/api/offline-pack/plan",
            {"budget_gb": 2.0, "use_real_candidates": True, "exclude_already_read": True},
        )
        self.assertEqual(st, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertTrue(data["used_real_sources"])
        self.assertFalse(data["demo_fallback_used"])
        self.assertFalse(data["auto_download_triggered"])
        self.assertFalse(data["auto_queued"])
        self.assertTrue(data["requires_confirm"])
        # Zero jobs auto-enqueued!
        self.assertEqual(len(self.jm.list_jobs()), 0)

        selected_ids = [x["comic_id"] for x in data["selected"]]
        self.assertEqual(selected_ids[0], "w_reading")
        self.assertIn("w_unread", selected_ids)
        self.assertNotIn("w_done", selected_ids)
        self.assertNotIn("w_unknown", selected_ids)
        self.assertNotIn("w_too_big", selected_ids)
        for item in data["selected"]:
            self.assertTrue(bool(item.get("selection_reason")))

        self.assertEqual(data["already_read_count"], 1)
        self.assertEqual(data["already_read"][0]["comic_id"], "w_done")
        self.assertIn("已读完", data["already_read"][0]["reason"])

        self.assertEqual(data["unknown_size_count"], 1)
        self.assertEqual(data["unknown_size_items"][0]["comic_id"], "w_unknown")
        self.assertTrue(data["has_unknown_warning"])

    # ------------------------------------------------------------------
    # T23 (Part B): Redacted rule template export (zero leaks!)
    # ------------------------------------------------------------------
    def test_t23_redacted_rule_template_share_zero_leaks(self) -> None:
        st_h, _, _ = self._req(
            "POST",
            "/api/habits",
            {
                "chat_key": "secret_vip_channel",
                "actions": {
                    "only_comments": True,
                    "note": (
                        "来源 @secret_vip_channel https://t.me/c/1924435530/42 "
                        "频道 -1001924435530 手机 +8613800138000 "
                        "代理 socks5://alice:topsecret99@127.0.0.1:7890 "
                        "目录 E:\\TG_Comics\\Private\\Book1 C:\\Users\\HP\\Desktop\\secret.txt "
                        "api_hash=deadbeef1234567890"
                    ),
                    "phone": "+8613800138000",
                    "local_path": "E:\\TG_Comics\\Private",
                },
            },
        )
        self.assertEqual(st_h, 200)

        for endpoint in ("/api/share/export", "/api/share/export-rules"):
            st, _, raw = self._req(
                "POST",
                endpoint,
                {"name": "我的规则 @secret_vip_channel E:\\TG_Comics"},
            )
            self.assertEqual(st, 200)
            res = json.loads(raw.decode("utf-8"))
            self.assertTrue(res["ok"])
            self.assertTrue(res["privacy_verified"])
            self.assertEqual(res["leaks_detected"], 0)
            self.assertIsInstance(res["redacted_fields"], list)
            self.assertIn("account", res["redacted_fields"])
            self.assertIn("local_path", res["redacted_fields"])

            blob = json.dumps(res["payload"], ensure_ascii=False) + "\n" + res["preview_text"]
            for secret in (
                "secret_vip_channel",
                "1924435530",
                "13800138000",
                "topsecret99",
                "TG_Comics",
                "Users\\HP",
                "deadbeef1234567890",
                "socks5://",
                "t.me/c/",
            ):
                self.assertNotIn(secret, blob, f"Sensitive leak '{secret}' found in {endpoint} output!")

    # ------------------------------------------------------------------
    # T24: Offline zero-login demo sandbox strict isolation & LAN 403
    # ------------------------------------------------------------------
    def test_t24_offline_zero_login_demo_sandbox_strict_isolation_and_lan_403(self) -> None:
        hist_path = self.tmp / "data" / "jobs_history.json"
        before_real_files = sorted(str(p) for p in self.out_dir.rglob("*"))
        self.assertEqual(self.lib.list_comics(), [])
        self.assertEqual(self.jm.list_jobs(), [])

        with mock.patch("src.server.tdl_login_state", return_value="logged_out"):
            # 1. Start demo without any Telegram login
            st_s, _, raw_s = self._req("POST", "/api/demo/start", {"scenario": "album_120"})
            self.assertEqual(st_s, 200)
            d_s = json.loads(raw_s.decode("utf-8"))
            self.assertTrue(d_s["ok"])
            self.assertTrue(d_s["isolated_sandbox"])
            self.assertFalse(d_s["writes_real_library"])
            self.assertFalse(d_s["writes_real_jobs"])
            sid = d_s["session"]["session_id"]

            # 2. First pass: 119/120 verified, page 73 simulated corrupt
            st_r1, _, raw_r1 = self._req(
                "POST",
                "/api/demo/run",
                {"session_id": sid, "selected_group_ids": ["main_body", "co_admin_supp"], "simulate_page73_damage": True},
            )
            self.assertEqual(st_r1, 200)
            d_r1 = json.loads(raw_r1.decode("utf-8"))
            self.assertEqual(d_r1["session"]["reconciliation"]["verified_total"], 119)
            self.assertEqual(d_r1["session"]["reconciliation"]["missing_slots"], [73])
            self.assertFalse(d_r1["session"]["delivery_status"]["full_book_complete"])

            # 3. Repair ONLY page 73 -> 120/120 verified + CBZ built inside demo_sandbox
            st_r2, _, raw_r2 = self._req(
                "POST",
                "/api/demo/run",
                {"session_id": sid, "repair_missing_only": True},
            )
            self.assertEqual(st_r2, 200)
            d_r2 = json.loads(raw_r2.decode("utf-8"))
            self.assertEqual(d_r2["session"]["delivery_status"]["repaired_only_count"], 1)
            self.assertTrue(d_r2["session"]["delivery_status"]["full_book_complete"])
            self.assertTrue(d_r2["session"]["cbz_verified"])

            # 4. Sandbox page preview works directly from isolated sandbox
            st_pg, hdr_pg, body_pg = self._req("GET", f"/api/demo/page/{sid}/0")
            self.assertEqual(st_pg, 200)
            self.assertEqual(hdr_pg.get("content-type"), "image/jpeg")
            self.assertTrue(body_pg.startswith(b"\xff\xd8"))

            # Verify ZERO pollution to real library, real output_dir, or real jobs_history!
            after_real_files = sorted(str(p) for p in self.out_dir.rglob("*"))
            self.assertEqual(before_real_files, after_real_files)
            self.assertEqual(self.lib.list_comics(), [])
            self.assertEqual(self.jm.list_jobs(), [])
            if hist_path.exists():
                self.assertEqual(json.loads(hist_path.read_text(encoding="utf-8")), [])

            # 5. Exit demo cleans sandbox state completely
            st_ex, _, raw_ex = self._req("POST", "/api/demo/exit", {"session_id": sid})
            self.assertEqual(st_ex, 200)
            d_ex = json.loads(raw_ex.decode("utf-8"))
            self.assertTrue(d_ex["sandbox_cleaned"])
            self.assertTrue(d_ex["real_library_untouched"])
            self.assertTrue(d_ex["real_jobs_untouched"])

            st_stat, _, raw_stat = self._req("GET", "/api/demo/status")
            self.assertEqual(st_stat, 200)
            self.assertEqual(json.loads(raw_stat.decode("utf-8"))["active_count"], 0)
            st_pg_after, _, _ = self._req("GET", f"/api/demo/page/{sid}/0")
            self.assertEqual(st_pg_after, 404)

        # 6. Unauthorized LAN / non-loopback device gets HTTP 403 on ALL demo/share/offline-pack/admin endpoints!
        lan_headers = {"Host": f"192.168.1.99:{self.port}"}
        for method, ep, body in [
            ("GET", "/api/demo/status", None),
            ("GET", "/api/demo/page/any/0", None),
            ("POST", "/api/demo/start", {"scenario": "album_120"}),
            ("POST", "/api/demo/run", {"session_id": "any"}),
            ("POST", "/api/demo/exit", {}),
            ("POST", "/api/share/export", {}),
            ("POST", "/api/offline-pack/plan", {"budget_gb": 2.0}),
        ]:
            st_lan, _, _ = self._req(method, ep, body, headers=lan_headers)
            self.assertEqual(st_lan, 403, f"Expected 403 for LAN {method} {ep}, got {st_lan}")


if __name__ == "__main__":
    unittest.main()
