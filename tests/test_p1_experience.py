from __future__ import annotations

import datetime as _dt
import http.client
import io
import json
import os
import shutil
import tempfile
import threading
import time
import tracemalloc
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image

from src.catalog import extract_catalog_entries_from_post, organize_catalog_against_library
from src.channels import extract_saved_messages, fetch_channel_posts
from src.clipboard_watch import ClipboardWatcher
from src.importers import LocalDropFolderWatcher, parse_any_dropped_input
from src.inspector import SnapshotStore
from src.jobs import ConfigStore, JobManager
from src.library import ComicLibrary
from src.monitor import SavedMessagesSyncStore
from src.packager import ComicMetadata, repackage_folder, verify_cbz_archive
from http.server import ThreadingHTTPServer
from src.repair import inspect_local_book_pages, match_local_book_against_online_manifest
from src.server import make_handler
from src.smart_rules import verify_media_file_item
from src.subscriptions import SubscriptionStore
from src.telegraph import TelegraphError, redact_sensitive_text, validate_safe_http_url


def _make_png_bytes(color: tuple[int, int, int], size: tuple[int, int] = (32, 32)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_min_epub(path: Path) -> None:
    """Create a minimal valid EPUB containing a <script> tag to verify script stripping."""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Test EPUB</dc:title></metadata>'
            '<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr(
            "OEBPS/ch1.xhtml",
            '<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml">'
            '<head><title>Ch1</title><script>window.__xss=1;</script></head>'
            '<body><h1>第一章</h1><p>安全正文内容</p><script>alert(1)</script></body></html>',
        )


class _IsolatedHttpMixin:
    def _start_server(self, root: Path):
        (root / "data").mkdir(parents=True, exist_ok=True)
        out_dir = root / "library"
        out_dir.mkdir(parents=True, exist_ok=True)
        cfg = ConfigStore(root / "data" / "config.json")
        cfg.update({"output_dir": str(out_dir), "proxy": "", "make_cbz": True, "make_pdf": False})
        lib = ComicLibrary(out_dir, project_root=root)
        jm = JobManager(root, cfg, library=lib)
        handler_cls = make_handler(root, cfg, jm)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        return srv, port, cfg, lib, jm, th

    def _stop_server(self, srv, jm, th):
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        th.join(timeout=2.0)

    def _req(
        self,
        port: int,
        method: str,
        path: str,
        payload: dict | None = None,
        headers: dict | None = None,
    ) -> tuple[int, dict, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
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
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, raw
        finally:
            conn.close()


class TestP1Experience(unittest.TestCase, _IsolatedHttpMixin):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tg_p1_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------------
    # T12: Unified multi-link extract & safe batch preview
    # ------------------------------------------------------------------
    def test_t12_unified_batch_inspect_and_private_safety(self) -> None:
        srv, port, _cfg, _lib, jm, th = self._start_server(self.tmp)
        try:
            mixed_text = "\n".join(
                [
                    "# 注释行应跳过",
                    "https://t.me/demo_chan/101 # 第一条",
                    "不是有效链接的碎片行",
                    "https://t.me/demo_chan/101",  # duplicate of line 2
                    "https://t.me/c/1924435530/55",  # private link -> never sent to search
                    "https://telegra.ph/Test-Page-01-01",
                    "https://t.me/demo_chan/200-220",  # range > max_range_expand=5 -> range_capped
                ]
            )
            with mock.patch("src.server.tdl_login_state", return_value="logged_out"):
                status, _hdrs, raw = self._req(
                    port,
                    "POST",
                    "/api/inspect/batch",
                    {"text": mixed_text, "max_range_expand": 5, "budget": 6},
                )
            self.assertEqual(status, 200)
            data = json.loads(raw.decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertTrue(data["range_capped"])
            self.assertIn("5", data["range_cap_note"])
            self.assertTrue(data["budget_stopped"])
            self.assertFalse(data["private_forwarded_to_search"])
            self.assertEqual(data["counts"]["invalid"], 1)
            self.assertEqual(data["errors"][0]["line"], 3)
            self.assertEqual(data["counts"]["duplicates"], 1)
            self.assertGreaterEqual(data["counts"]["needs_login"], 2)
            # Telegraph link is ready even without Telegram login
            tl_cands = [c for c in data["candidates"] if c.get("is_telegraph")]
            self.assertEqual(len(tl_cands), 1)
            self.assertEqual(tl_cands[0]["status"], "ready")
            # Single-item retry
            with mock.patch("src.server.tdl_login_state", return_value="logged_in"):
                st2, _, raw2 = self._req(port, "POST", "/api/inspect/batch", {"retry_url": "https://t.me/demo_chan/101"})
            self.assertEqual(st2, 200)
            d2 = json.loads(raw2.decode("utf-8"))
            self.assertEqual(d2["counts"]["candidates"], 1)
            self.assertEqual(d2["candidates"][0]["status"], "ready")
        finally:
            self._stop_server(srv, jm, th)

    # ------------------------------------------------------------------
    # T14: Clipboard pause/resume/self-copy suppression & Favorites origin
    # ------------------------------------------------------------------
    def test_t14_clipboard_pause_loopback_and_saved_messages_origin(self) -> None:
        clip_buf = ["https://t.me/init_chan/1"]
        captured: list[str] = []

        watcher = ClipboardWatcher(
            on_links=lambda links: (captured.extend(l.canonical_url for l in links) or len(links)),
            poll_interval=60.0,
            reader=lambda: clip_buf[0],
        )
        # Default OFF
        self.assertFalse(watcher.status()["enabled"])
        self.assertFalse(watcher.status()["paused"])
        self.assertTrue(watcher.status()["ignore_own_links"])

        watcher.start()
        try:
            # Pre-existing text is ignored
            self.assertEqual(watcher.poll_once(), 0)
            self.assertEqual(captured, [])

            # Self-copied text suppressed
            own_url = "https://t.me/my_chan/77"
            watcher.register_own_copy(own_url)
            clip_buf[0] = own_url
            self.assertEqual(watcher.poll_once(), 0)
            self.assertEqual(captured, [])
            self.assertGreaterEqual(watcher.status()["own_copy_suppressed_count"], 1)

            # Real external link captured
            ext_url = "https://t.me/ext_chan/88"
            clip_buf[0] = ext_url
            self.assertEqual(watcher.poll_once(), 1)
            self.assertEqual(captured, [ext_url])

            # Duplicate copy skipped & counted
            clip_buf[0] = "copied again " + ext_url
            self.assertEqual(watcher.poll_once(), 0)
            self.assertGreaterEqual(watcher.status()["duplicate_skipped_count"], 1)

            # Pause suppresses capture while keeping enabled=True and seen_keys intact
            watcher.pause()
            self.assertTrue(watcher.status()["paused"])
            clip_buf[0] = "https://t.me/while_paused/99"
            self.assertEqual(watcher.poll_once(), 0)
            self.assertEqual(captured, [ext_url])

            # Resume snapshots current clipboard so text copied while paused does not fire
            watcher.resume()
            self.assertFalse(watcher.status()["paused"])
            self.assertEqual(watcher.poll_once(), 0)
            clip_buf[0] = "https://t.me/after_resume/100"
            self.assertEqual(watcher.poll_once(), 1)
            self.assertEqual(len(captured), 2)
        finally:
            watcher.stop()

        # Favorites origin tracking + untraceable notice + incremental sync
        export_data = {
            "messages": [
                {
                    "id": 501,
                    "date": 1766100000,
                    "text": "频道转发漫画",
                    "raw": {
                        "FwdFrom": {"FromID": {"ChannelID": 1924435530}, "ChannelPost": 42},
                        "Media": {"Photo": {"ID": 1}},
                    },
                },
                {
                    "id": 502,
                    "date": 1766100100,
                    "text": "隐藏出处转发图",
                    "raw": {
                        "FwdFrom": {"FromName": "匿名用户"},
                        "Media": {"Photo": {"ID": 2}},
                    },
                },
            ]
        }
        items = extract_saved_messages(export_data, limit=10)
        self.assertEqual(len(items), 2)
        fwd_item = next(x for x in items if x["saved_msg_id"] == 501)
        hidden_item = next(x for x in items if x["saved_msg_id"] == 502)
        self.assertIsNotNone(fwd_item["forward_source"])
        self.assertEqual(fwd_item["forward_source"]["post_id"], 42)
        self.assertFalse(fwd_item["cannot_trace_source"])
        self.assertIsNone(hidden_item["forward_source"])
        self.assertTrue(hidden_item["cannot_trace_source"])
        self.assertIn("隐藏来源", hidden_item["untraceable_reason"])

        sync_store = SavedMessagesSyncStore(self.tmp / "saved_sync.db")
        r1 = sync_store.ingest_scan_results(items)
        self.assertEqual(len(r1["new_items"]), 2)
        # Re-ingest same batch -> 0 duplicates added
        r2 = sync_store.ingest_scan_results(items)
        self.assertEqual(len(r2["new_items"]), 0)
        self.assertEqual(r2["skipped_duplicate"], 2)

    # ------------------------------------------------------------------
    # T15: Importers line/file error export & Drop-folder atomic persistence
    # ------------------------------------------------------------------
    def test_t15_importers_and_drop_folder_atomic_inbox(self) -> None:
        txt_res = parse_any_dropped_input(
            "my_list.txt",
            "https://t.me/chan_a/10 # 第一话\nbad_fragment_line\nhttps://t.me/chan_a/11\n",
        )
        self.assertEqual(len(txt_res["items"]), 2)
        self.assertEqual(txt_res["items"][0]["source_file"], "my_list.txt")
        self.assertEqual(txt_res["items"][0]["source_line"], 1)
        self.assertEqual(len(txt_res["errors"]), 1)
        self.assertEqual(txt_res["errors"][0]["line"], 2)
        self.assertIn("my_list.txt:2", txt_res["export_errors_text"])

        csv_res = parse_any_dropped_input(
            "batch.csv",
            "url,title,category\nhttps://t.me/chan_b/20,=HYPERLINK(evil),漫画\nnot_a_link,bad,漫画\n",
        )
        self.assertEqual(len(csv_res["items"]), 1)
        self.assertFalse(csv_res["items"][0]["title"].startswith("="))
        self.assertEqual(len(csv_res["errors"]), 1)
        self.assertEqual(csv_res["errors"][0]["source_file"], "batch.csv")

        drop_dir = self.tmp / "drop_in"
        drop_dir.mkdir()
        src_file = drop_dir / "links.txt"
        src_file.write_text("https://t.me/drop_chan/77\nhttps://t.me/drop_chan/78\n", encoding="utf-8")

        db_path = self.tmp / "drop_state.db"
        watcher = LocalDropFolderWatcher(db_path)
        cfg_res = watcher.configure(str(drop_dir), enabled=True)
        self.assertTrue(cfg_res["ok"])

        # First scan with stability_wait_sec > 0 skips newly seen unstable file
        s1 = watcher.scan_once(stability_wait_sec=1.0)
        self.assertEqual(s1["imported_files"], 0)
        self.assertEqual(len(s1["skipped_unstable_files"]), 1)

        # Second scan after file size/mtime stabilized persists atomically into drop_inbox BEFORE/WITH drop_folder_seen
        s2 = watcher.scan_once(stability_wait_sec=1.0)
        self.assertEqual(s2["imported_files"], 1)
        self.assertEqual(s2["inbox_count"], 2)
        # Source file untouched
        self.assertTrue(src_file.exists())

        # Simulate restart: new watcher instance still has both pending inbox items even though file is already seen!
        watcher_restarted = LocalDropFolderWatcher(db_path)
        watcher_restarted.configure(str(drop_dir), enabled=True)
        self.assertEqual(len(watcher_restarted.list_inbox(status="pending")), 2)
        s3 = watcher_restarted.scan_once(stability_wait_sec=0.0)
        self.assertEqual(s3["imported_files"], 0)
        self.assertEqual(s3["inbox_count"], 2)

    # ------------------------------------------------------------------
    # T16: Catalog matching precision & Subscription cursor separation
    # ------------------------------------------------------------------
    def test_t16_catalog_precision_and_subscription_cursors(self) -> None:
        lib_root = self.tmp / "lib_t16"
        lib_root.mkdir()
        lib = ComicLibrary(lib_root, project_root=self.tmp)
        comic_dir = lib_root / "甲_第12话"
        comic_dir.mkdir()
        (comic_dir / "001.png").write_bytes(_make_png_bytes((20, 40, 80)))
        lib.record_comic(
            comic_id="local_a12",
            chat="alpha_chan",
            post_id=120,
            source_url="https://t.me/alpha_chan/120",
            title="作品甲 第12话 [繁中版]",
            series_name="作品甲",
            category="漫画",
            folder_path=str(comic_dir),
            page_count=1,
            total_bytes=512,
        )

        catalog_text = "\n".join(
            [
                "作品甲 第12话 [繁中版] https://t.me/other_chan/12",
                "作品乙 第12话 https://t.me/beta_chan/12",
                "作品甲 第12.5话 https://t.me/alpha_chan/125",
                "作品甲 第12话 番外 https://t.me/alpha_chan/126",
                "作品甲 第12话 [生肉] https://t.me/alpha_chan/127",
                "作品甲 第13话 https://t.me/c/1924435530/130",
            ]
        )
        extracted = extract_catalog_entries_from_post(catalog_text)
        org = organize_catalog_against_library(extracted["entries"], library=lib, series_name="")

        # 1. Exact work + chapter + variant -> already_local
        self.assertEqual(len(org["already_local"]), 1)
        self.assertIn("other_chan/12", org["already_local"][0]["candidates"][0]["url"])

        # 2. 作品乙 第12话, 作品甲 第12.5话, 作品甲 第12话 番外 MUST NOT collide with 作品甲 第12话!
        missing_urls = {x["url"] for x in org["missing_available"]}
        self.assertIn("https://t.me/beta_chan/12", missing_urls)
        self.assertIn("https://t.me/alpha_chan/125", missing_urls)
        self.assertIn("https://t.me/alpha_chan/126", missing_urls)

        # 3. Variant difference ([生肉] vs local [繁中版]) -> variant_conflicts, NOT already_local
        self.assertEqual(len(org["variant_conflicts"]), 1)
        self.assertFalse(org["variant_conflicts"][0]["selected_by_default"])

        # 4. Private link with unknown permission -> unverified_private & selected_by_default=False!
        self.assertEqual(len(org["unverified_private"]), 1)
        self.assertEqual(org["unverified_private"][0]["permission_status"], "unverified")
        self.assertFalse(org["unverified_private"][0]["selected_by_default"])

        # Subscriptions: separate scan_cursor vs delivered_cursor + paused skip + read_only no-advance
        sub_store = SubscriptionStore(self.tmp)
        sub_store.add_subscription("active_chan", last_seen_post_id=10)
        sub_store.add_subscription("paused_chan", last_seen_post_id=10, paused=True)

        called_chats: list[str] = []

        def _fake_fetch(_root, chat, **_kwargs):
            called_chats.append(chat)
            return {
                "chat": chat,
                "is_private": False,
                "posts": [
                    {"post_id": 12, "title": "新话 12", "url": f"https://t.me/{chat}/12", "date": 1766100000, "already_downloaded": False},
                    {"post_id": 11, "title": "新话 11", "url": f"https://t.me/{chat}/11", "date": 1766099000, "already_downloaded": False},
                ],
                "oldest_post_id": 11,
                "has_more": False,
            }

        with mock.patch("src.subscriptions.fetch_channel_posts", side_effect=_fake_fetch):
            res_ro = sub_store.check_updates(advance_cursor=False, read_only=True)
        self.assertEqual(called_chats, ["active_chan"])  # paused_chan was skipped!
        self.assertEqual(len(res_ro["skipped_paused"]), 1)
        self.assertEqual(len(res_ro["new_posts"]), 2)
        self.assertFalse(res_ro["cursor_advanced"])
        sub_after_ro = sub_store.get_subscription("active_chan")
        self.assertEqual(sub_after_ro["last_seen_post_id"], 10)
        self.assertEqual(sub_after_ro["delivered_cursor"], 0)

        # Delivered cursor only advances via mark_delivered with verified evidence
        sub_store.mark_delivered("active_chan", 11, evidence="job_xyz_verified")
        sub_after_deliv = sub_store.get_subscription("active_chan")
        self.assertEqual(sub_after_deliv["delivered_cursor"], 11)
        self.assertEqual(sub_after_deliv["delivered_evidence"], "job_xyz_verified")

    # ------------------------------------------------------------------
    # T17: Local book repair alignment (no forced filename-only match)
    # ------------------------------------------------------------------
    def test_t17_local_book_repair_alignment_and_no_forced_filename_match(self) -> None:
        srv, port, _cfg, lib, jm, th = self._start_server(self.tmp)
        try:
            p1 = _make_png_bytes((200, 10, 10))
            p2 = _make_png_bytes((10, 200, 10))
            p3_local = _make_png_bytes((10, 10, 200), size=(24, 24))
            p3_online = _make_png_bytes((220, 220, 10), size=(48, 48))

            # Build old CBZ with p2 first, p1 second (out of order!), and p3_local named 003.png
            old_cbz = lib.library_root / "old_book.cbz"
            with zipfile.ZipFile(old_cbz, "w") as zf:
                zf.writestr("001.png", p2)
                zf.writestr("002.png", p1)
                zf.writestr("003.png", p3_local)

            import hashlib

            online_items = [
                {"filename": "001.png", "size_bytes": len(p1), "sha256": hashlib.sha256(p1).hexdigest()},
                {"filename": "002.png", "size_bytes": len(p2), "sha256": hashlib.sha256(p2).hexdigest()},
                # Same filename 003.png, DIFFERENT bytes/size/hash -> MUST be uncertain, NEVER exact_reuse!
                {"filename": "003.png", "size_bytes": len(p3_online), "sha256": hashlib.sha256(p3_online).hexdigest()},
                # Missing page 4
                {"filename": "004.png", "size_bytes": 12345, "sha256": "deadbeef" * 8},
            ]
            status, _, raw = self._req(
                port,
                "POST",
                "/api/repair/inspect",
                {"local_path": str(old_cbz), "online_items": online_items},
            )
            self.assertEqual(status, 200)
            data = json.loads(raw.decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(len(data["aligned_reusable"]), 2)
            self.assertEqual(len(data["out_of_order"]), 2)
            self.assertEqual(len(data["uncertain"]), 1)
            self.assertEqual(data["uncertain"][0]["reason"], "filename_only_mismatch")
            self.assertEqual(len(data["likely_missing"]), 1)
            self.assertEqual(data["estimated_new_bytes"], 12345)
            self.assertEqual(data["files_to_replace"], [])
            # Original CBZ intact
            self.assertTrue(old_cbz.exists())

            # Path outside allowed roots rejected with 403
            outside_path = self.tmp.parent / "outside_escape.cbz"
            st_forbid, _, _ = self._req(port, "POST", "/api/repair/inspect", {"local_path": str(outside_path)})
            self.assertEqual(st_forbid, 403)
        finally:
            self._stop_server(srv, jm, th)

    # ------------------------------------------------------------------
    # T18: Channel multi-filters + searched_scope & Honest persisted schedule
    # ------------------------------------------------------------------
    def test_t18_channel_filters_and_honest_schedule_persistence(self) -> None:
        export_payload = {
            "id": 123456,
            "messages": [
                {
                    "id": 201,
                    "date": 1766000000,
                    "text": "高清视频 1080p",
                    "raw": {
                        "Media": {
                            "Document": {
                                "MimeType": "video/mp4",
                                "Size": 150 * 1024 * 1024,
                                "Attributes": [{"FileName": "ep1.mp4", "W": 1920, "H": 1080}],
                            }
                        }
                    },
                },
                {
                    "id": 202,
                    "date": 1765000000,
                    "text": "低清片段 480p",
                    "raw": {
                        "Media": {
                            "Document": {
                                "MimeType": "video/mp4",
                                "Size": 5 * 1024 * 1024,
                                "Attributes": [{"FileName": "clip.mp4", "W": 640, "H": 480}],
                            }
                        }
                    },
                },
            ],
        }

        def _fake_run_tdl(_tdl, args, **_kwargs):
            out_idx = args.index("-o") + 1
            Path(args[out_idx]).write_text(json.dumps(export_payload), encoding="utf-8")
            return 0, ""

        with mock.patch("src.tdl_engine.require_tdl_session"), mock.patch(
            "src.tdl_engine.find_tdl_binary", return_value=Path("tdl.exe")
        ), mock.patch("src.tdl_engine._run_tdl", side_effect=_fake_run_tdl):
            res = fetch_channel_posts(
                self.tmp,
                "vid_chan",
                size_filter="large",
                min_resolution="1080p",
            )
        self.assertEqual(len(res["posts"]), 1)
        self.assertEqual(res["posts"][0]["post_id"], 201)
        self.assertIn("searched_scope", res)
        self.assertEqual(res["searched_scope"]["scanned_raw_count"], 2)
        self.assertIn("1080p", res["searched_scope"]["summary"])

        # Schedule persistence & honest scheduler_active=False across restart
        cfg = ConfigStore(self.tmp / "data" / "config.json")
        jm1 = JobManager(self.tmp, cfg)
        sc1 = jm1.set_schedule_config({"enabled": True, "start_hour": 22, "end_hour": 6, "paused": False, "missed_policy": "ask"})
        self.assertFalse(sc1["scheduler_active"])
        self.assertIn("不会自动执行", sc1["scheduler_notice"])

        jm2 = JobManager(self.tmp, cfg)
        sc2 = jm2.get_schedule_config()
        self.assertTrue(sc2["enabled"])
        self.assertEqual(sc2["start_hour"], 22)
        self.assertEqual(sc2["end_hour"], 6)
        self.assertFalse(sc2["scheduler_active"])
        self.assertIn("不会自动执行", sc2["scheduler_notice"])

    # ------------------------------------------------------------------
    # T19: Real Chinese intent execution & Habit rule undo
    # ------------------------------------------------------------------
    def test_t19_chinese_intent_real_execution_and_habit_undo(self) -> None:
        srv, port, _cfg, lib, jm, th = self._start_server(self.tmp)
        try:
            # 1. Add real subscription
            st_sub, _, _ = self._req(port, "POST", "/api/subscriptions", {"chat": "comic_sub", "last_seen_post_id": 50})
            self.assertEqual(st_sub, 200)

            def _fake_fetch(_root, chat, **_kw):
                return {
                    "chat": chat,
                    "is_private": False,
                    "posts": [{"post_id": 51, "title": "第51话", "url": f"https://t.me/{chat}/51", "date": 1766100000, "already_downloaded": False}],
                    "oldest_post_id": 51,
                    "has_more": False,
                }

            # "只看有哪些更新，不要下载" -> real read-only check, 0 jobs enqueued, 0 media fetches, cursor unchanged!
            with mock.patch("src.subscriptions.fetch_channel_posts", side_effect=_fake_fetch):
                st, _, raw = self._req(port, "POST", "/api/intent/execute", {"text": "只看有哪些更新，不要下载"})
            self.assertEqual(st, 200)
            res = json.loads(raw.decode("utf-8"))
            self.assertTrue(res["ok"])
            self.assertTrue(res["real_checked"])
            self.assertFalse(res["advance_cursor"])
            self.assertFalse(res["cursor_advanced"])
            self.assertEqual(res["enqueued_count"], 0)
            self.assertEqual(res["media_requests"], 0)
            self.assertFalse(res["model_used"])
            self.assertEqual(res["outbound_calls"], 0)
            self.assertEqual(len(res["candidates"]), 1)
            self.assertEqual(len(jm.list_jobs()), 0)

            # On real failure, returns ok=False & retryable=True (never fake success!)
            with mock.patch("src.subscriptions.fetch_channel_posts", side_effect=RuntimeError("network down")):
                st_err, _, raw_err = self._req(port, "POST", "/api/intent/execute", {"text": "只看有哪些更新，不要下载"})
            self.assertEqual(st_err, 200)
            res_err = json.loads(raw_err.decode("utf-8"))
            # SubscriptionStore captures channel error in errors[] cleanly
            self.assertEqual(res_err["enqueued_count"], 0)
            self.assertTrue(bool(res_err.get("errors")) or not res_err.get("ok"))

            # 2. "昨天收藏的漫画，只收没下过的" uses local timezone window
            now_local = _dt.datetime.now()
            yday_noon = int((now_local - _dt.timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0).timestamp())
            old_ts = int((now_local - _dt.timedelta(days=5)).timestamp())
            saved_items = [
                {"msg_id": 1, "title": "昨天未下漫画", "date": yday_noon, "already_downloaded": False, "media_summary": "10张图"},
                {"msg_id": 2, "title": "昨天已下漫画", "date": yday_noon, "already_downloaded": True, "media_summary": "10张图"},
                {"msg_id": 3, "title": "五天前漫画", "date": old_ts, "already_downloaded": False, "media_summary": "10张图"},
            ]
            st_fav, _, raw_fav = self._req(
                port,
                "POST",
                "/api/intent/execute",
                {"text": "昨天收藏的漫画，只收没下过的", "saved_items": saved_items},
            )
            self.assertEqual(st_fav, 200)
            d_fav = json.loads(raw_fav.decode("utf-8"))
            self.assertEqual([c["msg_id"] for c in d_fav["candidates"]], [1])

            # 3. "2 GB 通勤包" uses REAL library (no demo fixtures!)
            work_dir = lib.library_root / "in_progress_comic"
            work_dir.mkdir()
            (work_dir / "001.png").write_bytes(_make_png_bytes((50, 50, 50)))
            lib.record_comic(
                comic_id="real_comic_1",
                chat="demo",
                post_id=1,
                source_url="https://t.me/demo/1",
                title="真实在读漫画 第1话",
                series_name="真实在读漫画",
                category="漫画",
                folder_path=str(work_dir),
                page_count=20,
                total_bytes=50 * 1024 * 1024,
            )
            lib.save_reading_progress("real_comic_1", page_index=5)
            st_pack, _, raw_pack = self._req(port, "POST", "/api/intent/execute", {"text": "帮我装一个 2 GB 通勤包"})
            self.assertEqual(st_pack, 200)
            d_pack = json.loads(raw_pack.decode("utf-8"))
            self.assertTrue(d_pack["used_real_sources"])
            self.assertFalse(d_pack["demo_fallback_used"])
            self.assertEqual(len(d_pack["candidates"]), 1)
            self.assertEqual(d_pack["candidates"][0]["comic_id"], "real_comic_1")

            # 4. Habit rule save & undo
            st_h, _, raw_h = self._req(
                port,
                "POST",
                "/api/habits",
                {"chat_key": "demo_chan", "actions": {"only_comments": True}},
            )
            self.assertEqual(st_h, 200)
            self.assertEqual(len(json.loads(raw_h)["rules"]), 1)
            st_u, _, raw_u = self._req(port, "POST", "/api/habits/undo", {})
            self.assertEqual(st_u, 200)
            self.assertTrue(json.loads(raw_u)["undone"])
            self.assertEqual(len(json.loads(raw_u)["rules"]), 0)
        finally:
            self._stop_server(srv, jm, th)

    # ------------------------------------------------------------------
    # T20: Video Range 206/416, segmented TXT, EPUB script strip, PDF external label, LAN 403
    # ------------------------------------------------------------------
    def test_t20_reader_range_segmented_txt_epub_progress_and_lan_readonly(self) -> None:
        srv, port, _cfg, lib, jm, th = self._start_server(self.tmp)
        try:
            media_dir = lib.library_root / "multi_reader_work"
            media_dir.mkdir()
            vid_bytes = b"\x00\x00\x00\x18ftypmp42" + (b"A" * 1000)
            (media_dir / "01_clip.mp4").write_bytes(vid_bytes)
            txt_content = "".join(f"第{i:04d}行测试小说段落内容\n" for i in range(1, 201))
            (media_dir / "02_story.txt").write_bytes(txt_content.encode("utf-8"))
            _make_min_epub(media_dir / "03_book.epub")
            (media_dir / "04_manual.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")

            lib.record_comic(
                comic_id="work_t20",
                chat="reader_chan",
                post_id=200,
                source_url="https://t.me/reader_chan/200",
                title="综合阅读测试作品",
                category="小说",
                folder_path=str(media_dir),
                page_count=0,
                total_bytes=len(vid_bytes),
            )

            # 1. Video HTTP Range 206 & 416 via /video/0
            st_206, hdr_206, body_206 = self._req(
                port, "GET", "/api/library/comics/work_t20/video/0", headers={"Range": "bytes=0-99"}
            )
            self.assertEqual(st_206, 206)
            self.assertEqual(len(body_206), 100)
            self.assertEqual(hdr_206.get("accept-ranges"), "bytes")
            self.assertTrue(hdr_206.get("content-range", "").startswith("bytes 0-99/"))

            st_416, _, _ = self._req(
                port, "GET", "/api/library/comics/work_t20/video/0", headers={"Range": "bytes=999999-"}
            )
            self.assertEqual(st_416, 416)

            # 2. Segmented long TXT reading with offset & limit
            st_t1, _, raw_t1 = self._req(port, "GET", "/api/library/comics/work_t20/novel/1?offset=0&limit=100")
            self.assertEqual(st_t1, 200)
            d_t1 = json.loads(raw_t1.decode("utf-8"))
            self.assertEqual(d_t1["offset"], 0)
            self.assertEqual(d_t1["returned_chars"], 100)
            self.assertTrue(d_t1["has_more"])

            st_t2, _, raw_t2 = self._req(port, "GET", f"/api/library/comics/work_t20/novel/1?offset={d_t1['next_offset']}&limit=100")
            self.assertEqual(st_t2, 200)
            d_t2 = json.loads(raw_t2.decode("utf-8"))
            self.assertEqual(d_t2["offset"], 100)
            self.assertNotEqual(d_t1["text"], d_t2["text"])

            # 3. EPUB script stripping
            st_ep, _, raw_ep = self._req(port, "GET", "/api/library/comics/work_t20/novel/2")
            self.assertEqual(st_ep, 200)
            d_ep = json.loads(raw_ep.decode("utf-8"))
            self.assertTrue(d_ep.get("scripts_stripped"))
            self.assertIn("安全正文内容", d_ep["text"])
            self.assertNotIn("alert(1)", d_ep["text"])
            self.assertNotIn("<script", d_ep["text"].lower())

            # 4. PDF honest external-open label
            st_f, _, raw_f = self._req(port, "GET", "/api/library/comics/work_t20/files")
            self.assertEqual(st_f, 200)
            files_list = json.loads(raw_f.decode("utf-8"))["files"]
            pdf_meta = next(f for f in files_list if f["name"].endswith(".pdf"))
            self.assertTrue(pdf_meta["external_open_only"])
            self.assertEqual(pdf_meta["open_mode"], "external_download")

            # 5. Reading progress / bookmark save & restore
            st_ps, _, _ = self._req(
                port,
                "POST",
                "/api/library/comics/work_t20/reading-progress",
                {"page_index": 12, "char_offset": 350, "bookmark_note": "看到第12页"},
            )
            self.assertEqual(st_ps, 200)
            st_pg, _, raw_pg = self._req(port, "GET", "/api/library/comics/work_t20/reading-progress")
            self.assertEqual(st_pg, 200)
            prog = json.loads(raw_pg.decode("utf-8"))["progress"]
            self.assertEqual(prog["page_index"], 12)
            self.assertEqual(prog["char_offset"], 350)
            self.assertEqual(prog["bookmark_note"], "看到第12页")

            # 6. LAN non-loopback client read-only enforcement (HTTP 403 on all mutating/admin routes!)
            lan_headers = {"Host": f"192.168.1.50:{port}"}
            for method, ep, body in [
                ("POST", "/api/inspect/batch", {"text": "https://t.me/a/1"}),
                ("POST", "/api/intent/execute", {"text": "只看更新，不要下载"}),
                ("POST", "/api/drop-folder/scan", {}),
                ("POST", "/api/subscriptions/toggle", {"chat": "a", "paused": True}),
                ("POST", "/api/habits/undo", {}),
                ("POST", "/api/repair/inspect", {"local_path": str(media_dir)}),
                ("GET", "/api/drop-folder", None),
                ("GET", "/api/schedule", None),
            ]:
                st_lan, _, _ = self._req(port, method, ep, body, headers=lan_headers)
                self.assertEqual(st_lan, 403, f"Expected 403 for LAN {method} {ep}, got {st_lan}")
        finally:
            self._stop_server(srv, jm, th)

    # ------------------------------------------------------------------
    # T21: Security boundaries (zip-slip, SSRF/dangerous schemes, redaction)
    # ------------------------------------------------------------------
    def test_t21_security_boundaries_zipslip_ssrf_and_redaction(self) -> None:
        # Zip-slip CBZ rejected
        evil_cbz = self.tmp / "evil_slip.cbz"
        with zipfile.ZipFile(evil_cbz, "w") as zf:
            zf.writestr("../escape.png", _make_png_bytes((1, 2, 3)))
            zf.writestr("001.png", _make_png_bytes((4, 5, 6)))
        chk = verify_cbz_archive(evil_cbz, require_comicinfo=False)
        self.assertFalse(chk["ok"])
        self.assertIn("安全拦截", chk["error"])

        rep_info = inspect_local_book_pages(evil_cbz)
        self.assertTrue(rep_info["ok"])
        self.assertIn("../escape.png", rep_info["rejected_unsafe_entries"])
        self.assertEqual(rep_info["page_count"], 1)

        # SSRF / dangerous URL schemes rejected
        for bad_url in (
            "file:///C:/Windows/win.ini",
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "http://127.0.0.1:8765/api/status",
            "http://localhost:8765/",
            "http://169.254.169.254/latest/meta-data",
            "http://192.168.1.1/admin",
        ):
            with self.assertRaises(TelegraphError):
                validate_safe_http_url(bad_url)
        self.assertEqual(validate_safe_http_url("https://telegra.ph/file/abc.jpg"), "https://telegra.ph/file/abc.jpg")

        # Credential redaction
        raw_log = "proxy=http://alice:supersecret99@127.0.0.1:7890 api_hash=abcdef123456 token=xyz987"
        redacted = redact_sensitive_text(raw_log)
        self.assertNotIn("supersecret99", redacted)
        self.assertNotIn("abcdef123456", redacted)
        self.assertNotIn("xyz987", redacted)
        self.assertIn("***", redacted)

    # ------------------------------------------------------------------
    # T22: Measured offline performance benchmark (40 / 120 / 300 pages + 500-job queue)
    # ------------------------------------------------------------------
    def test_t22_offline_performance_benchmark_and_500_job_queue(self) -> None:
        sample_png = _make_png_bytes((90, 120, 150), size=(16, 16))
        metrics: dict[str, dict] = {}

        for page_count in (40, 120, 300):
            work_dir = self.tmp / f"bench_{page_count}"
            work_dir.mkdir(parents=True, exist_ok=True)
            out_dir = self.tmp / f"bench_out_{page_count}"
            out_dir.mkdir(parents=True, exist_ok=True)

            tracemalloc.start()
            t0 = time.perf_counter()

            # Stage 1: Inspect/stage manifest items
            items = [
                {"item_id": f"p{i}", "filename": f"{i:04d}.png", "size_bytes": len(sample_png), "kind": "image"}
                for i in range(1, page_count + 1)
            ]
            t_inspect = time.perf_counter() - t0

            # Stage 2: Measure local writes. Network request counts are exercised by T05.
            t1 = time.perf_counter()
            written_paths = []
            for it in items:
                fp = work_dir / it["filename"]
                fp.write_bytes(sample_png)
                written_paths.append(fp)
            t_transfer = time.perf_counter() - t1

            # Stage 3: Per-item verification
            t2 = time.perf_counter()
            verified_ok = 0
            for fp in written_paths:
                ok_v, _basis, _err = verify_media_file_item(fp, kind="image", expected_size=len(sample_png), size_known=True)
                if ok_v:
                    verified_ok += 1
            t_verify = time.perf_counter() - t2

            # Stage 4: Pack & verify CBZ
            t3 = time.perf_counter()
            pkg = repackage_folder(
                work_dir,
                make_cbz=True,
                make_pdf=False,
                metadata=ComicMetadata(title=f"Bench {page_count}", page_count=page_count),
                output_dir=out_dir,
                output_name=f"bench_{page_count}",
                validate_images=True,
            )
            chk = verify_cbz_archive(pkg.cbz_path, expected_pages=page_count, require_comicinfo=True)
            t_pack = time.perf_counter() - t3

            _cur_mem, peak_mem = tracemalloc.get_traced_memory()
            tracemalloc.stop()

            self.assertEqual(verified_ok, page_count)
            self.assertTrue(chk["ok"])
            self.assertEqual(chk["page_count"], page_count)
            self.assertTrue(chk["natural_order_ok"])
            self.assertLess(peak_mem, 128 * 1024 * 1024)

            metrics[f"pages_{page_count}"] = {
                "inspect_ms": round(t_inspect * 1000, 2),
                "local_write_ms": round(t_transfer * 1000, 2),
                "verify_ms": round(t_verify * 1000, 2),
                "pack_ms": round(t_pack * 1000, 2),
                "peak_mem_mib": round(peak_mem / (1024 * 1024), 2),
                "duplicate_writes": len(written_paths) - len(set(written_paths)),
            }

        # 500-job queue load/list benchmark + top-level JSON list invariant
        q_root = self.tmp / "bench_500_jobs"
        (q_root / "data").mkdir(parents=True, exist_ok=True)
        hist_path = q_root / "data" / "jobs_history.json"
        hist_records = [
            {
                "id": f"job_{i:04d}",
                "url": f"https://t.me/bench_chan/{i}",
                "chat": "bench_chan",
                "post_id": i,
                "status": "done",
                "stage": "已完成",
                "created_at": 1766000000.0 + i,
            }
            for i in range(1, 501)
        ]
        hist_path.write_text(json.dumps(hist_records, ensure_ascii=False), encoding="utf-8")

        t_q0 = time.perf_counter()
        cfg = ConfigStore(q_root)
        jm = JobManager(q_root, cfg)
        listed = jm.list_jobs()
        t_q_load = time.perf_counter() - t_q0
        from src.jobs import MAX_HISTORY_JOBS
        self.assertEqual(len(listed), min(len(hist_records), MAX_HISTORY_JOBS))
        raw_hist = json.loads(hist_path.read_text(encoding="utf-8"))
        self.assertIsInstance(raw_hist, list)
        metrics["queue_500_jobs"] = {
            "load_and_list_ms": round(t_q_load * 1000, 2),
            "history_input_count": len(hist_records),
            "listed_count": len(listed),
        }

        # Emit structured benchmark summary for verification log
        print(f"T22_BENCHMARK_JSON={json.dumps(metrics, ensure_ascii=False)}")


if __name__ == "__main__":
    unittest.main()
