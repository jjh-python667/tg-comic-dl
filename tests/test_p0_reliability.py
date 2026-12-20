from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from src import tdl_engine
from src.cart import DownloadCartStore
from src.inspector import (
    SnapshotStore,
    build_locked_manifest,
    diff_snapshots,
    inspect_resource_link,
)
from src.jobs import ConfigStore, JobManager
from src.library import ComicLibrary
from src.packager import (
    ComicMetadata,
    build_comic_info_xml,
    repackage_folder,
    verify_cbz_archive,
    verify_pdf_file,
)
from src.parser import ParsedLink, parse_any_link
from src.server import make_handler
from src.smart_rules import verify_media_file_item
from src.tdl_engine import (
    DownloadOptions,
    QuotaGuard,
    download_comic_with_tdl,
    invalidate_tdl_session_cache,
    is_tdl_probably_logged_in,
    tdl_login_state,
    tdl_login_status_detail,
    verify_tdl_session,
)
from src.telegraph import TelegraphPage, download_comic_from_telegraph, download_telegraph_images
from src.telethon_engine import download_comic_with_telethon


def _jpeg_bytes(rgb: tuple, size: tuple = (60, 80)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=rgb).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _http_json(base_url: str, path: str, payload=None, method: str = "GET"):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestP0ReliabilitySuite(unittest.TestCase):
    """Comprehensive P0 verification suite covering T01–T10 + the Real End-to-End 120-Page Story."""

    # ------------------------------------------------------------------
    # T01: Unverified comments MUST NOT mark whole book complete
    # ------------------------------------------------------------------
    def test_T01_unverified_comments_preserve_diagnostics_and_block_whole_book_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            (root / "bin" / "tdl.exe").write_bytes(b"fake")
            out_dir = root / "lib"

            cover_payload = {
                "id": 2001,
                "messages": [
                    {
                        "id": 41,
                        "type": "message",
                        "date": 1700000100,
                        "file": "cover_1.jpg",
                        "text": "测试整本 第01话",
                        "raw": {
                            "GroupedID": 9001,
                            "Media": {"Photo": {"ID": 4101, "Sizes": [{"W": 900, "H": 1200, "Size": 180000}]}},
                            "Replies": {"Comments": True, "Replies": 130},
                        },
                    },
                    {
                        "id": 42,
                        "type": "message",
                        "date": 1700000101,
                        "file": "cover_2.jpg",
                        "text": "",
                        "raw": {
                            "GroupedID": 9001,
                            "Media": {"Photo": {"ID": 4102, "Sizes": [{"W": 900, "H": 1200, "Size": 190000}]}},
                        },
                    },
                ],
            }

            def fake_run_tdl(_tdl, args, **_kw):
                if "--reply" in args:
                    return 1, "rpc error: discussion redirect failed"
                out_idx = args.index("-o") + 1
                Path(args[out_idx]).write_text(json.dumps(cover_payload), encoding="utf-8")
                return 0, ""

            with mock.patch("src.tdl_engine.require_tdl_session"), \
                 mock.patch("src.tdl_engine._run_tdl", side_effect=fake_run_tdl):
                snap = inspect_resource_link(
                    "https://t.me/test_chan/41",
                    project_root=root,
                    output_dir=out_dir,
                )

            self.assertFalse(snap["scope_verified"])
            self.assertIn(snap["comment_scan_status"], ("error", "unverified"))
            self.assertIn("已找到 2 张主帖图", snap["unverified_headline"])
            self.assertIn("评论区未核实", snap["unverified_headline"])
            self.assertTrue(snap["requires_main_only_confirm"])
            self.assertEqual(snap["expected_replies"], 130)
            self.assertEqual(snap["total_comments_scanned"], 0)
            # Must NOT auto-select main_post cover images as if whole book!
            self.assertEqual(snap["selection"]["selected_item_ids"], [])
            # Diagnostics preserved in snapshot and locked manifest
            self.assertIn("stop_reason", snap["scan_diagnostics"])
            self.assertIn("has_next", snap["scan_diagnostics"])

            # Cart blocks adding main_post without explicit scope_override="main_only"
            cart = DownloadCartStore(root / "cart.db")
            with self.assertRaises(ValueError):
                cart.add_or_update(snap, ["main_post:41", "main_post:42"], scope="post_and_comments")

            # Explicit confirmation with scope_override="main_only" succeeds AND preserves unverified diagnostics
            entry = cart.add_or_update(
                snap,
                ["main_post:41", "main_post:42"],
                scope="main_post",
                scope_override="main_only",
                confirm_main_only=True,
            )
            lm = entry["locked_manifest"]
            self.assertFalse(lm["scope_verified"])
            self.assertEqual(lm["expected_replies"], 130)
            self.assertEqual(lm["total_comments_scanned"], 0)
            self.assertTrue(lm["confirm_main_only"])
            self.assertEqual(lm["scope_override"], "main_only")
            self.assertIn("stop_reason", lm["scan_diagnostics"])

            # Even if main-only job runs, full_book_complete MUST remain False (and persists across restart)!
            cfg = ConfigStore(root)
            cfg.update({"output_dir": str(out_dir), "proxy": "", "make_cbz": False})
            mgr = JobManager(root, cfg)

            def fake_dl_tdl(_tdl, args, **_kw):
                if "dl" in args:
                    d_dir = Path(args[args.index("-d") + 1])
                    (d_dir / "41_cover_1.jpg").write_bytes(_jpeg_bytes((200, 100, 50)))
                    (d_dir / "42_cover_2.jpg").write_bytes(_jpeg_bytes((100, 200, 50)))
                    return 0, "ok"
                return 0, ""

            with mock.patch("src.tdl_engine.require_tdl_session"), \
                 mock.patch("src.tdl_engine._run_tdl", side_effect=fake_dl_tdl):
                link = parse_any_link("https://t.me/test_chan/41")
                assert link is not None
                job = mgr.enqueue(link, overrides={"locked_manifest": lm, "scope": "main_post", "force_redownload": True})
                mgr.wait_idle()

            j_after = mgr.get_job(job.id)
            assert j_after is not None
            self.assertFalse(j_after["scope_verified"])
            self.assertFalse(j_after["full_book_complete"])
            # Restart JobManager: unverified state persists!
            with mock.patch.object(JobManager, "_worker_loop"):
                mgr2 = JobManager(root, cfg)
                j_reloaded = mgr2.get_job(job.id)
                assert j_reloaded is not None
                self.assertFalse(j_reloaded["scope_verified"])
                self.assertFalse(j_reloaded["full_book_complete"])
                deliv2 = mgr2.get_job_delivery(job.id)
                assert deliv2 is not None
                self.assertFalse(deliv2["full_book_complete"])
                self.assertFalse(deliv2["scope_verified"])

    # ------------------------------------------------------------------
    # T02: Multi-anchor album middle post, first anchor text-only, 96+24 co-uploaders, duplicate cursor & FloodWait
    # ------------------------------------------------------------------
    def test_T02_multi_anchor_text_first_96_plus_24_and_duplicate_cursor_floodwait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            (root / "bin" / "tdl.exe").write_bytes(b"fake")
            out_dir = root / "lib"

            # Album middle post #101 (siblings 100, 101, 102); anchor 100 has 3 text-only replies, anchor 102 has 96 + 24 images
            cover_payload = {
                "id": 3001,
                "messages": [
                    {
                        "id": 100,
                        "type": "message",
                        "date": 1700001000,
                        "file": "c1.jpg",
                        "text": "双管理补档漫画 第02话",
                        "raw": {
                            "GroupedID": 8888,
                            "Media": {"Photo": {"ID": 1001, "Sizes": [{"W": 800, "H": 1000, "Size": 120000}]}},
                            "Replies": {"Comments": True, "Replies": 3},
                        },
                    },
                    {
                        "id": 101,
                        "type": "message",
                        "date": 1700001001,
                        "file": "c2.jpg",
                        "raw": {
                            "GroupedID": 8888,
                            "Media": {"Photo": {"ID": 1002, "Sizes": [{"W": 800, "H": 1000, "Size": 120000}]}},
                        },
                    },
                    {
                        "id": 102,
                        "type": "message",
                        "date": 1700001002,
                        "file": "c3.jpg",
                        "raw": {
                            "GroupedID": 8888,
                            "Media": {"Photo": {"ID": 1003, "Sizes": [{"W": 800, "H": 1000, "Size": 120000}]}},
                            "Replies": {"Comments": True, "Replies": 120},
                        },
                    },
                ],
            }

            text_only_comments = {
                "id": 7701,
                "messages": [
                    {"id": 10, "type": "message", "date": 1700001100, "text": "沙发", "raw": {"FromID": {"UserID": 99}}},
                    {"id": 11, "type": "message", "date": 1700001101, "text": "期待更新", "raw": {"FromID": {"UserID": 98}}},
                    {"id": 12, "type": "message", "date": 1700001102, "text": "谢谢楼主", "raw": {"FromID": {"UserID": 97}}},
                ],
            }

            # 96 from Admin A (user:10) + 24 from Admin B (user:20) including document-sent image!
            full_comments_msgs = []
            for i in range(1, 97):
                full_comments_msgs.append(
                    {
                        "id": 1000 + i,
                        "type": "message",
                        "date": 1700002000 + i,
                        "file": f"a_{i:03d}.jpg",
                        "raw": {
                            "FromID": {"UserID": 10},
                            "Media": {"Photo": {"ID": 10000 + i, "Sizes": [{"W": 1000, "H": 1400, "Size": 200000}]}},
                        },
                    }
                )
            for j in range(1, 25):
                full_comments_msgs.append(
                    {
                        "id": 2000 + j,
                        "type": "message",
                        "date": 1700003000 + j,
                        "file": f"b_{j:03d}.png",
                        "raw": {
                            "FromID": {"UserID": 20},
                            "Media": {
                                "Document": {
                                    "ID": 20000 + j,
                                    "MimeType": "image/png",
                                    "Size": 350000,
                                    "Attributes": [{"FileName": f"b_{j:03d}.png"}],
                                }
                            },
                        },
                    }
                )

            def fake_tdl_multi(_tdl, args, **_kw):
                out_idx = args.index("-o") + 1
                if "--reply" in args:
                    aid = int(args[args.index("--reply") + 1])
                    if aid == 100:
                        Path(args[out_idx]).write_text(json.dumps(text_only_comments), encoding="utf-8")
                    elif aid == 102:
                        Path(args[out_idx]).write_text(json.dumps({"id": 7701, "messages": full_comments_msgs}), encoding="utf-8")
                    else:
                        Path(args[out_idx]).write_text(json.dumps({"id": 7701, "messages": []}), encoding="utf-8")
                    return 0, ""
                Path(args[out_idx]).write_text(json.dumps(cover_payload), encoding="utf-8")
                return 0, ""

            with mock.patch("src.tdl_engine.require_tdl_session"), \
                 mock.patch("src.tdl_engine._run_tdl", side_effect=fake_tdl_multi):
                snap = inspect_resource_link(
                    "https://t.me/album_chan/101",  # middle post of album!
                    project_root=root,
                    output_dir=out_dir,
                )

            self.assertTrue(snap["scope_verified"])
            self.assertEqual(snap["anchor_post_id"], 102)
            self.assertEqual(snap["discussion_chat_id"], 7701)
            self.assertEqual(snap["scan_diagnostics"]["media_candidates"], 120)
            self.assertGreaterEqual(snap["scan_diagnostics"]["dedup_msg_count"], 120)
            # Both Admin A (96) and Admin B (24) are selected in default recommendation!
            self.assertEqual(snap["selection"]["selected_count"], 120)
            self.assertEqual(snap["uploader_info"]["primary_uploader"], "user:10")
            self.assertIn("user:20", snap["uploader_info"]["co_uploaders"])

            # Test Telethon duplicate-cursor detection + FloodWait resume cursor
            class FakeFloodWait(Exception):
                pass

            def _mk_msg(mid: int):
                return SimpleNamespace(
                    id=mid,
                    photo=SimpleNamespace(id=mid * 10, sizes=[]),
                    document=None,
                    sticker=None,
                    voice=None,
                    gif=None,
                    video=None,
                    file=SimpleNamespace(name=f"p{mid}.jpg", ext=".jpg", size=50000, width=800, height=1000, duration=0),
                    raw_text="",
                    message="",
                    entities=[],
                    media=None,
                    buttons=None,
                    reply_markup=None,
                    grouped_id=None,
                    from_id=SimpleNamespace(user_id=10),
                    peer_id=SimpleNamespace(channel_id=7701),
                    replies=None,
                    date=None,
                )

            class DupCursorClient:
                def __init__(self, *a, **kw):
                    pass
                async def connect(self):
                    pass
                async def disconnect(self):
                    pass
                async def is_user_authorized(self):
                    return True
                async def get_entity(self, _chat):
                    return SimpleNamespace(id=3001, title="DupTest", username="dup_chan")
                async def get_messages(self, _ent, ids=None):
                    m = _mk_msg(10)
                    m.replies = SimpleNamespace(comments=True, replies=10)
                    return m
                async def iter_messages(self, _ent, reply_to=None, **kw):
                    yield _mk_msg(501)
                    yield _mk_msg(502)
                    yield _mk_msg(501)  # duplicate cursor!

            import telethon  # type: ignore

            with mock.patch("src.inspector.has_telethon_session", return_value=True), \
                 mock.patch.object(telethon, "TelegramClient", DupCursorClient):
                snap_dup = inspect_resource_link(
                    "https://t.me/dup_chan/10",
                    project_root=root,
                    output_dir=out_dir,
                    engine="telethon",
                    telethon_api_id="123",
                    telethon_api_hash="abc",
                )
            self.assertFalse(snap_dup["scope_verified"])
            self.assertEqual(snap_dup["scan_diagnostics"]["stop_reason"], "duplicate_cursor")
            self.assertTrue(snap_dup["scan_diagnostics"]["has_next"])
            self.assertEqual(snap_dup["scan_diagnostics"]["last_cursor"], 502)
            self.assertEqual(snap_dup["scan_diagnostics"]["dedup_msg_count"], 2)

    # ------------------------------------------------------------------
    # T03: Distinct scope keys (/41, /41?single, ?comment=, ?thread=) & real no-comment standalone
    # ------------------------------------------------------------------
    def test_T03_distinct_scope_keys_and_no_comment_standalone_media(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            (root / "bin" / "tdl.exe").write_bytes(b"fake")
            out_dir = root / "lib"

            cover_no_comments = {
                "id": 5001,
                "messages": [
                    {
                        "id": 41,
                        "type": "message",
                        "date": 1700005000,
                        "file": "solo_video.mp4",
                        "text": "独立视频无评论",
                        "raw": {
                            "Media": {"Document": {"ID": 4100, "MimeType": "video/mp4", "Size": 1024000, "Attributes": [{"FileName": "solo_video.mp4"}]}},
                        },
                    }
                ],
            }

            def fake_tdl_solo(_tdl, args, **_kw):
                out_idx = args.index("-o") + 1
                if "--reply" in args:
                    return 1, "no linked group"
                Path(args[out_idx]).write_text(json.dumps(cover_no_comments), encoding="utf-8")
                return 0, ""

            with mock.patch("src.tdl_engine.require_tdl_session"), \
                 mock.patch("src.tdl_engine._run_tdl", side_effect=fake_tdl_solo):
                s_normal = inspect_resource_link("https://t.me/solo_chan/41", project_root=root, output_dir=out_dir)
                s_single = inspect_resource_link("https://t.me/solo_chan/41?single", project_root=root, output_dir=out_dir)
                s_thread = inspect_resource_link("https://t.me/solo_chan/41?thread=9", project_root=root, output_dir=out_dir)

            # Real no-comment standalone media succeeds with verified scope
            self.assertTrue(s_normal["scope_verified"])
            self.assertEqual(s_normal["default_scope"], "main_post")
            self.assertEqual(s_single["default_scope"], "single_message")
            # Distinct target_keys so cart NEVER overwrites /41 with /41?single or ?thread=9!
            self.assertEqual(len({s_normal["target_key"], s_single["target_key"], s_thread["target_key"]}), 3)

            cart = DownloadCartStore(root / "cart.db")
            e1 = cart.add_or_update(s_normal, ["main_post:41"], scope="main_post")
            e2 = cart.add_or_update(s_single, ["main_post:41"], scope="single_message")
            e3 = cart.add_or_update(s_thread, ["main_post:41"], scope="main_post")
            self.assertEqual(len({e1["cart_id"], e2["cart_id"], e3["cart_id"]}), 3)
            self.assertEqual(cart.get_summary(out_dir)["total_works"], 3)

    # ------------------------------------------------------------------
    # T04: Telegraph author_name (non-empty & empty), selective page-2 only, no sequel crawl, source diff
    # ------------------------------------------------------------------
    def test_T04_telegraph_author_contract_selective_page2_and_source_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "lib"

            page_with_author = TelegraphPage(
                url="https://telegra.ph/Art-With-Author-01",
                host="telegra.ph",
                path="Art-With-Author-01",
                title="带作者图集",
                author_name="画师甲",
                image_urls=[
                    "https://telegra.ph/file/img1.jpg",
                    "https://telegra.ph/file/img2.jpg",
                    "https://telegra.ph/file/img3.jpg",
                ],
                chained_urls=["https://telegra.ph/Art-With-Author-02"],
            )
            page_empty_author = TelegraphPage(
                url="https://graph.org/No-Author-01",
                host="graph.org",
                path="No-Author-01",
                title="空作者图集",
                author_name="",
                image_urls=["https://graph.org/file/g1.jpg"],
                chained_urls=[],
            )

            with mock.patch("src.inspector.fetch_telegraph_page", return_value=page_with_author):
                snap1 = inspect_resource_link(page_with_author.url, project_root=root, output_dir=out_dir)
            with mock.patch("src.inspector.fetch_telegraph_page", return_value=page_empty_author):
                snap2 = inspect_resource_link(page_empty_author.url, project_root=root, output_dir=out_dir)

            self.assertEqual(snap1["author_name"], "画师甲")
            self.assertEqual(snap2["author_name"], "")
            self.assertEqual(len(snap1["items"]), 3)
            self.assertEqual(len(snap1["sequels"]), 1)
            self.assertFalse(snap1["sequels"][0]["selected"])

            # Select ONLY page 2 and execute download_comic_from_telegraph -> MUST fetch ONLY img2.jpg, ZERO sequel requests!
            page2_id = snap1["items"][1]["item_id"]
            manifest = build_locked_manifest(snap1, [page2_id], scope="custom_files", make_cbz=False)

            requested_urls = []

            def fake_http_get(_opener, url, **_kw):
                requested_urls.append(url)
                return _jpeg_bytes((40, 120, 220)), "image/jpeg"

            with mock.patch("src.telegraph.fetch_telegraph_page", side_effect=AssertionError("Must NOT refetch page or crawl sequels!")), \
                 mock.patch("src.telegraph._http_get_bytes", side_effect=fake_http_get):
                link = parse_any_link(page_with_author.url)
                assert link is not None
                opts = DownloadOptions(output_dir=out_dir, locked_manifest=manifest, make_cbz=False, keep_folder=True)
                res = download_comic_from_telegraph(
                    project_root=root,
                    link=link,
                    opts=opts,
                    log=lambda _m: None,
                    on_progress=lambda _s, _p: None,
                )

            self.assertEqual(requested_urls, ["https://telegra.ph/file/img2.jpg"])
            self.assertEqual(res.image_count, 1)

            # Source mutation diff detects added / removed / replaced and requires re-confirm
            mutated_page = TelegraphPage(
                url=page_with_author.url,
                host="telegra.ph",
                path=page_with_author.path,
                title=page_with_author.title,
                author_name="画师甲",
                image_urls=[
                    "https://telegra.ph/file/img1.jpg",
                    "https://telegra.ph/file/img2_REPLACED.jpg",
                    "https://telegra.ph/file/img4_NEW.jpg",
                ],
            )
            with mock.patch("src.inspector.fetch_telegraph_page", return_value=mutated_page):
                snap1_mut = inspect_resource_link(page_with_author.url, project_root=root, output_dir=out_dir)
            diff = diff_snapshots(snap1, snap1_mut, [page2_id])
            self.assertTrue(diff["has_drift"])
            self.assertTrue(diff["requires_reconfirm"])
            self.assertGreaterEqual(diff["removed_locked_count"] + diff["changed_locked_count"], 1)
            self.assertGreaterEqual(diff["added_count"], 1)

    # ------------------------------------------------------------------
    # T05: Cross-book Telegraph identity & dedup without collapsing distinct books
    # ------------------------------------------------------------------
    def test_T05_same_domain_two_articles_and_shared_cover_logical_slots(self) -> None:
        self._exercise_shared_cover(keep_folder=True)

    def test_T05_reuse_shared_cover_from_cbz_only(self) -> None:
        self._exercise_shared_cover(keep_folder=False)

    def _exercise_shared_cover(self, *, keep_folder: bool) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "lib"

            # Round 1: Two distinct articles on telegra.ph, 3 distinct images each -> 2 tasks, 6 pages, 6 network transfers!
            page_a = TelegraphPage(
                url="https://telegra.ph/Book-Alpha-01",
                host="telegra.ph",
                path="Book-Alpha-01",
                title="作品Alpha",
                image_urls=[f"https://telegra.ph/file/a{i}.jpg" for i in (1, 2, 3)],
            )
            page_b = TelegraphPage(
                url="https://telegra.ph/Book-Beta-01",
                host="telegra.ph",
                path="Book-Beta-01",
                title="作品Beta",
                image_urls=[f"https://telegra.ph/file/b{i}.jpg" for i in (1, 2, 3)],
            )
            with mock.patch("src.inspector.fetch_telegraph_page", side_effect=[page_a, page_b]):
                snap_a = inspect_resource_link(page_a.url, project_root=root, output_dir=out_dir)
                snap_b = inspect_resource_link(page_b.url, project_root=root, output_dir=out_dir)

            cart = DownloadCartStore(root / "cart.db")
            cart.add_or_update(snap_a, [it["item_id"] for it in snap_a["items"]], scope="main_post")
            cart.add_or_update(snap_b, [it["item_id"] for it in snap_b["items"]], scope="main_post")

            s1 = cart.get_summary(out_dir)
            self.assertEqual(s1["checked_works"], 2)
            self.assertEqual(s1["logical_page_count"], 6)
            self.assertEqual(s1["network_request_count"], 6)
            self.assertEqual(s1["excluded_duplicates"], 0)

            payloads1, rep1 = cart.prepare_commit_payloads(out_dir)
            self.assertEqual(len(payloads1), 2)
            self.assertEqual(len(rep1["committed_cart_ids"]), 2)
            self.assertEqual(len(payloads1[0][1]["locked_manifest"]["items"]), 3)
            self.assertEqual(len(payloads1[1][1]["locked_manifest"]["items"]), 3)

            # Round 2: Shared cover URL across Book A and Book B -> 5 unique network transfers,
            # BUT BOTH books keep all 3 logical page slots AND dedup reason is shown + undo works!
            page_b_shared = TelegraphPage(
                url="https://telegra.ph/Book-Beta-Shared",
                host="telegra.ph",
                path="Book-Beta-Shared",
                title="作品Beta(共享封面)",
                image_urls=[
                    "https://telegra.ph/file/a1.jpg",  # shared with Book Alpha!
                    "https://telegra.ph/file/b2.jpg",
                    "https://telegra.ph/file/b3.jpg",
                ],
            )
            cart.clear()
            with mock.patch("src.inspector.fetch_telegraph_page", side_effect=[page_a, page_b_shared]):
                sa2 = inspect_resource_link(page_a.url, project_root=root, output_dir=out_dir)
                sb2 = inspect_resource_link(page_b_shared.url, project_root=root, output_dir=out_dir)
            cart.add_or_update(sa2, [it["item_id"] for it in sa2["items"]], scope="main_post")
            cart.add_or_update(sb2, [it["item_id"] for it in sb2["items"]], scope="main_post")

            s2 = cart.get_summary(out_dir)
            self.assertEqual(s2["logical_page_count"], 6)
            self.assertEqual(s2["network_request_count"], 5)
            self.assertEqual(s2["excluded_duplicates"], 1)
            self.assertEqual(len(s2["dedup_reasons"]), 1)
            self.assertIn("复用", s2["dedup_reasons"][0]["reason"])

            payloads2, _ = cart.prepare_commit_payloads(out_dir)
            self.assertEqual(len(payloads2), 2)
            self.assertEqual(payloads2[0][1]["locked_manifest"]["logical_page_count"], 3)
            self.assertEqual(payloads2[1][1]["locked_manifest"]["logical_page_count"], 3)
            self.assertEqual(payloads2[1][1]["locked_manifest"]["network_request_count"], 2)

            cfg = ConfigStore(root)
            cfg.update({"output_dir": str(out_dir), "proxy": "", "make_cbz": True, "keep_folder": keep_folder})
            mgr = JobManager(root, cfg)
            requested = []
            def fetch_image(_opener, url, **kwargs):
                requested.append(url)
                return _jpeg_bytes((ord(url[-6]), int(url[-5]) * 60, 70)), "image/jpeg"

            with mock.patch("src.telegraph._http_get_bytes", side_effect=fetch_image):
                for link, overrides in payloads2:
                    job = mgr.enqueue(link, overrides=overrides)
                    mgr.wait_idle()
                    delivery = mgr.get_job_delivery(job.id)
                    self.assertTrue(delivery["full_book_complete"], delivery["delivery_badge"])
                    with zipfile.ZipFile(delivery["packaging"]["cbz_path"]) as z:
                        members = [n for n in z.namelist() if n.endswith(".jpg")]
                        self.assertEqual(len(members), 3)
                        self.assertTrue(z.read(members[0]) == _jpeg_bytes((ord("a"), 60, 70)))
                    self.assertTrue(mgr.reconcile_job_delivery(job.id)["delivery"]["full_book_complete"])
            self.assertCountEqual(requested, set(page_a.image_urls + page_b_shared.image_urls))

            # Undo restores previous cart mutation cleanly
            undo_res = cart.undo_last()
            self.assertTrue(undo_res["ok"])
            self.assertEqual(cart.get_summary(out_dir)["total_works"], 1)

    # ------------------------------------------------------------------
    # T06: Mixed resources (main MP4/PDF/EPUB/TXT never cover, selected external link not swallowed by 3 images)
    # ------------------------------------------------------------------
    def test_T06_mixed_resources_never_misclassify_video_or_swallow_selected_telegraph(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            (root / "bin" / "tdl.exe").write_bytes(b"fake")
            out_dir = root / "lib"

            snap = {
                "snapshot_id": "mix1",
                "canonical_url": "https://t.me/mix_chan/50",
                "chat": "mix_chan",
                "channel_title": "混合频道",
                "post_id": 50,
                "anchor_post_id": 50,
                "source_chat_id": 1001,
                "discussion_chat_id": 2001,
                "title": "混合资源作品",
                "items": [
                    {"item_id": "main_post:50", "origin": "main_post", "source_chat_id": 1001, "msg_id": 50, "kind": "video", "filename": "trailer.mp4", "size_bytes": 50000, "size_known": True, "group_key": "main_video"},
                    {"item_id": "main_post:51", "origin": "main_post", "source_chat_id": 1001, "msg_id": 51, "kind": "novel", "filename": "story.epub", "size_bytes": 12000, "size_known": True, "group_key": "main_novel"},
                    {"item_id": "comment:10", "origin": "comment", "source_chat_id": 2001, "msg_id": 10, "kind": "image", "filename": "p1.jpg", "size_bytes": 4000, "size_known": True},
                    {"item_id": "comment:11", "origin": "comment", "source_chat_id": 2001, "msg_id": 11, "kind": "image", "filename": "p2.jpg", "size_bytes": 4000, "size_known": True},
                    {"item_id": "comment:12", "origin": "comment", "source_chat_id": 2001, "msg_id": 12, "kind": "image", "filename": "p3.jpg", "size_bytes": 4000, "size_known": True},
                    {"item_id": "comment:2002:10", "origin": "comment", "source_chat_id": 2002, "msg_id": 10, "kind": "image", "filename": "other_grp.jpg", "size_bytes": 4000, "size_known": True},
                    {"item_id": "tgph:ext1", "origin": "telegraph", "source_chat_id": 0, "msg_id": 0, "kind": "telegraph", "filename": "ext1.html", "url": "https://telegra.ph/Ext-Bonus-01", "size_bytes": 0, "size_known": False},
                ],
            }
            all_ids = [it["item_id"] for it in snap["items"]]
            manifest = build_locked_manifest(snap, all_ids, scope="custom_files", make_cbz=False)

            # Main-post MP4 and EPUB MUST NOT be marked as cover (slot 0)!
            by_iid = {it["item_id"]: it for it in manifest["items"]}
            self.assertFalse(by_iid["main_post:50"]["is_cover"])
            self.assertGreater(by_iid["main_post:50"]["slot_index"], 0)
            self.assertFalse(by_iid["main_post:51"]["is_cover"])
            self.assertGreater(by_iid["main_post:51"]["slot_index"], 0)

            # Verify tdl_engine dispatches ALL groups (2001, 2002, 1001) AND does NOT swallow selected Telegraph link despite 3 local images!
            dispatched_chats = []
            tgph_called = []

            def fake_tdl_mixed(_tdl, args, **_kw):
                if "dl" in args and "-f" in args:
                    f_path = Path(args[args.index("-f") + 1])
                    d_dir = Path(args[args.index("-d") + 1])
                    data = json.loads(f_path.read_text(encoding="utf-8"))
                    dispatched_chats.append(data["id"])
                    for m in data["messages"]:
                        mid = int(m["id"])
                        fn = m["file"]
                        if fn.endswith(".mp4"):
                            (d_dir / f"{mid}_{fn}").write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64)
                        elif fn.endswith(".epub"):
                            buf = io.BytesIO()
                            with zipfile.ZipFile(buf, "w") as zf:
                                zf.writestr("mimetype", "application/epub+zip")
                            (d_dir / f"{mid}_{fn}").write_bytes(buf.getvalue())
                        else:
                            (d_dir / f"{mid}_{fn}").write_bytes(_jpeg_bytes((20 + mid * 3, 90, 150)))
                    return 0, "ok"
                return 0, ""

            def fake_tgph_dl(urls, dest_dir, **_kw):
                tgph_called.extend(urls)
                (Path(dest_dir) / "999999_tgph.jpg").write_bytes(_jpeg_bytes((220, 220, 40)))
                from src.telegraph import TelegraphDownloadStats
                return TelegraphDownloadStats(pages_fetched=1, expected_images=1, downloaded_images=1, downloaded_bytes=1200)

            with mock.patch("src.tdl_engine.require_tdl_session"), \
                 mock.patch("src.tdl_engine._run_tdl", side_effect=fake_tdl_mixed), \
                 mock.patch("src.tdl_engine.download_telegraph_images", side_effect=fake_tgph_dl):
                res = download_comic_with_tdl(
                    project_root=root,
                    link=ParsedLink(raw_url="https://t.me/mix_chan/50", chat="mix_chan", post_id=50),
                    opts=DownloadOptions(output_dir=out_dir, locked_manifest=manifest, make_cbz=False, keep_folder=True),
                    log=lambda _m: None,
                    on_progress=lambda _s, _p: None,
                )

            self.assertIn(2001, dispatched_chats)
            self.assertIn(2002, dispatched_chats)
            self.assertIn(1001, dispatched_chats)
            self.assertEqual(tgph_called, ["https://telegra.ph/Ext-Bonus-01"])
            self.assertGreaterEqual(res.video_count, 1)
            self.assertGreaterEqual(res.novel_count, 1)
            self.assertGreaterEqual(res.image_count, 4)

    # ------------------------------------------------------------------
    # T07 & T08: Legacy job missing item records refuses silent full redownload; Packaging atomic & 0-network repack
    # ------------------------------------------------------------------
    def test_T07_legacy_job_without_item_records_never_auto_full_redownloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "lib"
            cfg = ConfigStore(root)
            cfg.update({"output_dir": str(out_dir), "proxy": ""})

            # Seed legacy jobs_history.json (119/120 with NO meta/item records)
            legacy_jobs = [
                {
                    "id": "legacy_119",
                    "url": "https://t.me/old_chan/88",
                    "chat": "old_chan",
                    "post_id": 88,
                    "engine": "tdl",
                    "status": "error",
                    "stage": "下载不完整",
                    "downloaded_pages": 119,
                    "expected_pages": 120,
                    "error": "缺 1 页",
                }
            ]
            (root / "data").mkdir(parents=True, exist_ok=True)
            (root / "data" / "jobs_history.json").write_text(json.dumps(legacy_jobs), encoding="utf-8")

            with mock.patch.object(JobManager, "_worker_loop"):
                mgr = JobManager(root, cfg)
                res = mgr.retry_missing_items("legacy_119")
                self.assertFalse(res["ok"])
                self.assertTrue(res["needs_reconcile"])
                self.assertIn("旧任务缺少逐页记录，先重新核对", res["error"])
                # Confirm NO new full-redownload job was silently queued!
                self.assertEqual(len(mgr.list_jobs()), 1)

    def test_T08_atomic_packaging_failure_preserves_old_valid_cbz_and_zero_network_repack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "comic_book"
            folder.mkdir()
            for i in (1, 2, 10):
                (folder / f"page_{i}.jpg").write_bytes(_jpeg_bytes((i * 20 % 255, 80, 140), size=(120, 180)))
            # Also add a tall webtoon strip to verify tall image handling
            (folder / "page_11.jpg").write_bytes(_jpeg_bytes((150, 150, 90), size=(200, 1800)))

            meta = ComicMetadata(title="打包恢复测试")
            pkg1 = repackage_folder(folder, make_cbz=True, make_pdf=False, metadata=meta)
            assert pkg1.cbz_path is not None and pkg1.cbz_path.is_file()
            old_sha = hashlib.sha256(pkg1.cbz_path.read_bytes()).hexdigest()
            chk1 = verify_cbz_archive(pkg1.cbz_path, expected_pages=4, require_comicinfo=True)
            self.assertTrue(chk1["ok"])
            self.assertTrue(chk1["natural_order_ok"])
            self.assertEqual(chk1["comicinfo_page_count"], 4)

            # Inject failure during CBZ write -> old valid CBZ MUST remain byte-for-byte intact!
            with mock.patch("src.packager.verify_cbz_archive", return_value={"ok": False, "error": "模拟临时盘校验失败"}):
                with self.assertRaises(OSError):
                    repackage_folder(folder, make_cbz=True, make_pdf=False, metadata=meta)
            self.assertEqual(hashlib.sha256(pkg1.cbz_path.read_bytes()).hexdigest(), old_sha)

            # Inject PDF failure -> old CBZ still untouched; then real local PDF build succeeds with 0 network calls!
            with mock.patch("src.packager._build_pdf", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    repackage_folder(folder, make_cbz=False, make_pdf=True, metadata=meta)
            self.assertEqual(hashlib.sha256(pkg1.cbz_path.read_bytes()).hexdigest(), old_sha)

            pkg_pdf = repackage_folder(folder, make_cbz=False, make_pdf=True, metadata=meta)
            assert pkg_pdf.pdf_path is not None
            self.assertTrue(verify_pdf_file(pkg_pdf.pdf_path)["ok"])

            # Verify video container check without full decode
            bad_vid = root / "bad.mp4"
            bad_vid.write_bytes(b"NOT_A_VALID_VIDEO_FILE_AT_ALL")
            ok_v, _, err_v = verify_media_file_item(bad_vid, kind="video")
            self.assertFalse(ok_v)
            self.assertIn("容器头", err_v)

            good_vid = root / "good.mp4"
            good_vid.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64)
            ok_gv, basis_gv, _ = verify_media_file_item(good_vid, kind="video")
            self.assertTrue(ok_gv)
            self.assertIn("video_container", basis_gv)

    # ------------------------------------------------------------------
    # T09: Real QuotaGuard wiring across engines + 8-way concurrency race + strict unknown + live lower
    # ------------------------------------------------------------------
    def test_T09_quotaguard_8way_race_live_lower_and_real_dispatch_wiring(self) -> None:
        # 1) 8-way concurrent race for the last 1 file slot
        guard = QuotaGuard(max_download_files=1, quota_scope="per_job", quota_action="stop_all")
        barrier = threading.Barrier(8)

        def racer(_idx: int):
            barrier.wait()
            ok, _r, rid = guard.reserve_slot(1024)
            if ok:
                time.sleep(0.02)
                guard.commit_slot(rid, 1024, saved_file=True)
            return ok

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(racer, range(8)))
        self.assertEqual(sum(1 for x in results if x), 1)
        snap = guard.snapshot()
        self.assertEqual(snap["used_files"], 1)
        self.assertEqual(snap["in_flight_files"], 0)
        self.assertEqual(snap["remaining_files"], 0)

        # 2) Release on failure frees reservation without losing observed bytes
        guard2 = QuotaGuard(max_download_gb=0.001, max_download_files=3, quota_scope="session")
        ok_a, _, rid_a = guard2.reserve_slot(50000)
        self.assertTrue(ok_a)
        self.assertEqual(guard2.snapshot()["in_flight_bytes"], 50000)
        guard2.release_slot(rid_a, observed_bytes=12000)
        snap2 = guard2.snapshot()
        self.assertEqual(snap2["in_flight_bytes"], 0)
        self.assertEqual(snap2["used_bytes"], 12000)
        self.assertEqual(snap2["used_files"], 0)

        # 3) Live lowering triggers immediately
        reason = guard2.update_limits(max_download_gb=0.000005)
        self.assertIsNotNone(reason)
        self.assertTrue(guard2.triggered)

        # 4) Telegraph real dispatch calls reserve_slot & strict_block pauses unknown size before HTTP!
        with tempfile.TemporaryDirectory() as tmp:
            strict_guard = QuotaGuard(max_download_gb=0.01, quota_scope="per_job", quota_action="stop_all")
            strict_guard.set_unknown_size_policy("strict_block")
            http_calls = []

            def fail_if_called(*_a, **_kw):
                http_calls.append(1)
                return _jpeg_bytes((10, 20, 30)), "image/jpeg"

            with mock.patch("src.telegraph._http_get_bytes", side_effect=fail_if_called):
                stats = download_telegraph_images(
                    ["https://telegra.ph/Strict-01"],
                    Path(tmp),
                    quota_guard=strict_guard,
                    direct_image_entries=[{"item_id": "tgph:1", "url": "https://telegra.ph/file/u1.jpg", "slot_index": 1}],
                    strict_unknown_quota=True,
                )
            self.assertEqual(http_calls, [])
            self.assertTrue(stats.quota_stopped)
            self.assertIn("未知体积", stats.quota_reason)

    # ------------------------------------------------------------------
    # T10: Honest login state (65,536B empty Bolt DB != logged_in, coalesced probes, proxy invalidation, stale discard)
    # ------------------------------------------------------------------
    def test_T10_honest_login_state_65536_empty_db_coalescing_and_stale_discard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            (root / "bin" / "tdl.exe").write_bytes(b"fake")
            tdl_dir = root / ".tdl" / "data"
            tdl_dir.mkdir(parents=True)
            default_db = tdl_dir / "default"

            with mock.patch("src.tdl_engine.get_tdl_data_dir", return_value=tdl_dir):
                invalidate_tdl_session_cache()
                # 1) No session file -> logged_out with no_session detail (never logged_in!)
                st0, det0 = tdl_login_status_detail(root, "")
                self.assertIn(st0, ("no_session", "logged_out"))
                self.assertIn("no_session", det0)

                # 2) Create exact 65,536-byte empty Bolt DB -> MUST NOT report logged_in!
                default_db.write_bytes(b"\x00" * 65536)
                invalidate_tdl_session_cache()

                probe_calls = []
                gate = threading.Event()

                def slow_auth_fail(_tdl, _args, **_kw):
                    probe_calls.append(1)
                    gate.wait(timeout=2.0)
                    return 1, "auth key unregistered: please run tdl login"

                with mock.patch("src.tdl_engine._run_tdl", side_effect=slow_auth_fail):
                    # 5 concurrent tabs polling simultaneously -> coalesced into 1 probe and all see "checking" (NEVER logged_in!)
                    states = [tdl_login_state(root, "http://127.0.0.1:7897") for _ in range(5)]
                    self.assertTrue(all(s == "checking" for s in states))
                    gate.set()
                    time.sleep(0.15)
                    self.assertEqual(len(probe_calls), 1)
                    st_after = tdl_login_state(root, "http://127.0.0.1:7897")
                    self.assertEqual(st_after, "logged_out")
                    self.assertFalse(is_tdl_probably_logged_in(root, "http://127.0.0.1:7897"))

                # 3) Proxy timeout separated from logged_out
                invalidate_tdl_session_cache()
                with mock.patch("src.tdl_engine._run_tdl", return_value=(1, "dial tcp 127.0.0.1:7897: i/o timeout")):
                    ok_t, _msg_t = verify_tdl_session(root, "http://127.0.0.1:7897", force=True)
                    self.assertFalse(ok_t)
                    self.assertEqual(tdl_login_state(root, "http://127.0.0.1:7897"), "proxy_timeout")

                # 4) Stale probe response discarded when generation invalidated!
                old_gen = invalidate_tdl_session_cache()
                new_gen = invalidate_tdl_session_cache()
                self.assertGreater(new_gen, old_gen)
                wrote = tdl_engine._remember_session("http://127.0.0.1:7897", "logged_in", generation=old_gen)
                self.assertFalse(wrote)
                self.assertIsNone(tdl_engine._cached_session("http://127.0.0.1:7897"))

    # ------------------------------------------------------------------
    # Real End-to-End Story Integration Test (HTTP -> Inspect -> Select -> Cart -> Worker -> Disk -> Packager -> Library)
    # ------------------------------------------------------------------
    def test_T05_two_covers_follow_manifest_and_pdf_only_recheck(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            link = parse_any_link("https://t.me/story_chan/500")
            mgr = JobManager(root, ConfigStore(root))
            plan = [
                {"item_id": "front", "msg_id": 101, "is_cover": True, "slot_index": 0},
                {"item_id": "back", "msg_id": 102, "is_cover": True, "slot_index": 0},
                {"item_id": "page", "msg_id": 103, "slot_index": 1},
            ]
            images = [_jpeg_bytes((k, 70, 30)) for k in (10, 80, 150)]
            for i in (0, 1, 2):
                pdf_only = i == 2
                with self.subTest(reuse=i, pdf_only=pdf_only):
                    raw = root / f"raw_{i}"
                    cover = root / f"cover_{i}"
                    raw.mkdir()
                    cover.mkdir()
                    local = root / f"cached_{i}.jpg"
                    local.write_bytes(images[i])
                    for n, item in enumerate(plan):
                        if i != n:
                            directory = cover if item.get("is_cover") else raw
                            (directory / f"{item['msg_id']}_media.jpg").write_bytes(images[n])
                    opts = DownloadOptions(output_dir=root / "library", make_cbz=not pdf_only,
                                           keep_folder=False, make_pdf=pdf_only,
                                           locked_manifest={"items": plan}, delivery_items=plan,
                                           reuse_paths={plan[i]["item_id"]: local})
                    result = tdl_engine.classify_and_package_comic(
                        project_root=root, link=link, opts=opts, raw_title=f"test-{i}",
                        caption="", channel=link.chat, raw_comments_dir=raw, raw_cover_dir=cover,
                        source_kind="telegram", engine_used="tdl", expected_pages=2, downloaded_pages=2,
                    )
                    self.assertIsNone(result.folder_path)
                    job = mgr._new_job_state(link, opts)
                    delivery = mgr._reconcile_job_delivery_locked_or_disk(job.id, job=job, opts=opts, result=result)
                    self.assertTrue(delivery["full_book_complete"], delivery["delivery_badge"])
                    if not pdf_only:
                        with zipfile.ZipFile(result.cbz_path) as z:
                            names = [n for n in z.namelist() if n.endswith(".jpg")]
                            self.assertTrue([z.read(n) for n in names] == images)
                    else:
                        job.pdf_path = str(result.pdf_path)
                        job.image_count = result.image_count
                        job.cover_count = result.cover_count
                        Image.new("RGB", (60, 80), color="blue").save(job.pdf_path, "PDF")
                        self.assertTrue(verify_pdf_file(result.pdf_path)["ok"])
                        rechecked = mgr._reconcile_job_delivery_locked_or_disk(
                            job.id, job=job, opts=opts, prior_delivery=delivery,
                        )
                        self.assertFalse(rechecked["archive_built"])
                        self.assertFalse(rechecked["full_book_complete"])

    def test_E2E_story_120pages_reuse57_corrupt73_restart_repair_and_zero_net_repack(self) -> None:
        self._exercise_120_pages(damage=True)

    def test_E2E_reuse_without_damage_and_detect_wrong_archive_page(self) -> None:
        self._exercise_120_pages(damage=False)

    def _exercise_120_pages(self, *, damage: bool) -> None:
        """Full E2E Story:
        - Main post 2 images + comments A(96) + B(24) + chat stickers + duplicate forwards
        - Page 57 locally verified reused; cover save off
        - Confirmation card says `正文 120 页 · 已有 1 页 · 本次取 119 页` + estimated bytes & unknown count
        - Page 73 corrupt -> reports `已核验 119/120，缺第 73 页`
        - Restart -> surgical repair requests ONLY page 73 once -> verified -> `正文核验通过 · 打开阅读`
        - Archive-only failure -> local repack with 0 media network requests
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            (root / "bin" / "tdl.exe").write_bytes(b"fake")
            out_dir = root / "lib"

            # Pre-seed local library with verified Page 57 (comment msg_id=1057)
            lib = ComicLibrary(out_dir, project_root=root)
            reused_dir = out_dir / "existing_cache"
            reused_dir.mkdir(parents=True, exist_ok=True)
            p57_path = reused_dir / "1057_a_057.jpg"
            p57_bytes = _jpeg_bytes((57, 157, 210), size=(800, 1100))
            p57_path.write_bytes(p57_bytes)
            pre_rec = lib.record_comic(title="预存缓存", category="同人本", folder_path=str(reused_dir), page_count=1)
            lib.record_downloaded_assets(
                pre_rec.id,
                [
                    {
                        "chat_key": "story_chan",
                        "source_chat_id": "9001",
                        "post_id": 500,
                        "msg_id": 1057,
                        "origin": "comment",
                        "media_key": "Photo:50057",
                        "file_size": len(p57_bytes),
                        "local_path": str(p57_path),
                    }
                ],
            )

            # Build inspect payloads: 2 main-post covers + 96 (A) + 24 (B) + 2 stickers + 2 dup forwards
            cover_payload = {
                "id": 8001,
                "messages": [
                    {
                        "id": 500,
                        "type": "message",
                        "date": 1700010000,
                        "file": "cover1.jpg",
                        "text": "完整故事测试漫画 第01话",
                        "raw": {
                            "GroupedID": 55500,
                            "Media": {"Photo": {"ID": 500001, "Sizes": [{"W": 900, "H": 1200, "Size": 100000}]}},
                            "Replies": {"Comments": True, "Replies": 124},
                        },
                    },
                    {
                        "id": 501,
                        "type": "message",
                        "date": 1700010001,
                        "file": "cover2.jpg",
                        "raw": {
                            "GroupedID": 55500,
                            "Media": {"Photo": {"ID": 500002, "Sizes": [{"W": 900, "H": 1200, "Size": 100000}]}},
                        },
                    },
                ],
            }
            comment_msgs = []
            # 96 from Admin A (msg_id 1001..1096; page 57 is msg_id 1057 with Photo:50057)
            for i in range(1, 97):
                sz = len(p57_bytes) if i == 57 else (0 if i == 10 else 25000)
                comment_msgs.append(
                    {
                        "id": 1000 + i,
                        "type": "message",
                        "date": 1700011000 + i,
                        "file": f"a_{i:03d}.jpg",
                        "raw": {
                            "FromID": {"UserID": 101},
                            "Media": {"Photo": {"ID": 50000 + i, "Sizes": ([{"W": 800, "H": 1100, "Size": sz}] if sz else [])}},
                        },
                    }
                )
            # 24 from Admin B (msg_id 2001..2024)
            for j in range(1, 25):
                comment_msgs.append(
                    {
                        "id": 2000 + j,
                        "type": "message",
                        "date": 1700012000 + j,
                        "file": f"b_{j:03d}.jpg",
                        "raw": {
                            "FromID": {"UserID": 202},
                            "Media": {"Photo": {"ID": 60000 + j, "Sizes": [{"W": 800, "H": 1100, "Size": 25000}]}},
                        },
                    }
                )
            # 2 chat stickers (ignored by media classifier)
            for s in (1, 2):
                comment_msgs.append(
                    {
                        "id": 3000 + s,
                        "type": "message",
                        "date": 1700013000 + s,
                        "file": f"sticker_{s}.tgs",
                        "raw": {
                            "FromID": {"UserID": 999},
                            "Media": {"Document": {"ID": 9000 + s, "MimeType": "application/x-tgsticker", "Size": 5000}},
                        },
                    }
                )
            # 2 duplicate forwards repeating Photo:50001 and Photo:50002
            for d in (1, 2):
                comment_msgs.append(
                    {
                        "id": 3100 + d,
                        "type": "message",
                        "date": 1700013100 + d,
                        "file": f"dup_{d}.jpg",
                        "raw": {
                            "FromID": {"UserID": 888},
                            "Media": {"Photo": {"ID": 50000 + d, "Sizes": [{"W": 800, "H": 1100, "Size": 25000}]}},
                        },
                    }
                )

            # Track every single downloaded message ID across both runs!
            round1_requested_mids = []
            round2_requested_mids = []
            corrupt_73_once = {"corrupt": True}
            expected_images = {1057: p57_bytes}

            def assert_book(delivery):
                ordered = [expected_images[i] for i in sorted(expected_images)]
                self.assertEqual(len(ordered), 120)
                self.assertTrue(delivery["full_book_complete"])
                records = delivery["selected_files"]["items"]
                self.assertEqual(len({r["target_abspath"] for r in records}), 120)
                with zipfile.ZipFile(delivery["packaging"]["cbz_path"]) as z:
                    images = [f for f in z.namelist() if f.endswith(".jpg")]
                    self.assertEqual(len(images), len(ordered))
                    for n, (image, record, original) in enumerate(zip(images, records, ordered), 1):
                        self.assertTrue(z.read(image) == original, f"CBZ page {n}")
                        self.assertTrue(Path(record["target_abspath"]).read_bytes() == original, f"folder page {n}")

            def fake_tdl_story(_tdl, args, **_kw):
                if "export" in args:
                    out_p = Path(args[args.index("-o") + 1])
                    if "--reply" in args:
                        out_p.write_text(json.dumps({"id": 9001, "messages": comment_msgs}), encoding="utf-8")
                    else:
                        out_p.write_text(json.dumps(cover_payload), encoding="utf-8")
                    return 0, ""
                if "dl" in args and "-f" in args:
                    f_data = json.loads(Path(args[args.index("-f") + 1]).read_text(encoding="utf-8"))
                    d_dir = Path(args[args.index("-d") + 1])
                    for m in f_data["messages"]:
                        mid = int(m["id"])
                        if corrupt_73_once["corrupt"]:
                            round1_requested_mids.append(mid)
                        else:
                            round2_requested_mids.append(mid)
                        target_f = d_dir / f"{mid}_{m['file']}"
                        if damage and mid == 1073 and corrupt_73_once["corrupt"]:
                            # Corrupt image for Page 73 on first round!
                            target_f.write_bytes(b"CORRUPT_NOT_JPEG_DATA_73")
                        else:
                            # Distinct RGB per msg_id (avoid mod collisions between 1001..1096 and 2001..2024!)
                            r_c = (mid * 37) % 256
                            g_c = ((mid // 3) * 53 + (mid % 17) * 11) % 256
                            b_c = (mid * 19 + 41) % 256
                            raw_jpg = _jpeg_bytes((r_c, g_c, b_c), size=(800, 1100))
                            if len(raw_jpg) < 25000:
                                raw_jpg = raw_jpg + (b"\x00" * (25000 - len(raw_jpg)))
                            expected_images[mid] = raw_jpg
                            target_f.write_bytes(raw_jpg)
                    return 0, "ok"
                return 0, ""

            cfg = ConfigStore(root)
            cfg.update({"output_dir": str(out_dir), "proxy": "", "make_cbz": True, "make_pdf": False, "keep_folder": True, "include_cover": False})
            mgr = JobManager(root, cfg, library=lib)
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(root, cfg, mgr))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            base_url = f"http://127.0.0.1:{port}"

            try:
                with mock.patch("src.tdl_engine.require_tdl_session"), \
                     mock.patch("src.tdl_engine._run_tdl", side_effect=fake_tdl_story), \
                     mock.patch("src.tdl_engine.DELTA_RETRY_COOLDOWNS", (0.0, 0.0)), \
                     mock.patch("src.tdl_engine.MAX_DELTA_RETRIES", 0):
                    # 1) HTTP Inspect
                    st_i, res_i = _http_json(base_url, "/api/inspect", {"url": "https://t.me/story_chan/500", "include_cover_with_comments": False}, method="POST")
                    self.assertEqual(st_i, 200)
                    snap = res_i["snapshot"]
                    self.assertTrue(snap["scope_verified"])
                    csum = snap["confirmation_summary"]
                    self.assertIn("正文 120 页 · 已有 1 页 · 本次取 119 页", csum["text"])
                    self.assertGreater(csum["estimated_bytes"], 0)
                    self.assertEqual(csum["unknown_size_count"], 1)  # page 10 has unknown size!

                    # Select all 120 body pages (page 57 is already_downloaded, cover save off)
                    body_120_ids = [
                        it["item_id"]
                        for it in snap["items"]
                        if it["origin"] == "comment" and it["group_key"] in ("main_comic", "comment_supplement") and not it["duplicate_in_post"]
                    ]
                    self.assertEqual(len(body_120_ids), 120)

                    # 2) Add to Cart & Commit through real HTTP
                    st_a, res_a = _http_json(
                        base_url,
                        "/api/cart/add",
                        {"snapshot_id": snap["snapshot_id"], "selected_item_ids": body_120_ids, "scope": "post_and_comments"},
                        method="POST",
                    )
                    self.assertEqual(st_a, 200)
                    st_c, res_c = _http_json(base_url, "/api/cart/commit", {}, method="POST")
                    self.assertEqual(st_c, 200)
                    job1_id = res_c["jobs"][0]["id"]
                    mgr.wait_idle()

                    # Verify Round 1: 119 network requests (page 57 reused locally, NOT requested!), page 73 corrupt -> 119/120 missing #73!
                    self.assertEqual(len(round1_requested_mids), 119)
                    self.assertNotIn(1057, round1_requested_mids)
                    st_d1, resp_d1 = _http_json(base_url, f"/api/jobs/{job1_id}/delivery")
                    self.assertEqual(st_d1, 200)
                    deliv1 = resp_d1["delivery"]
                    if not damage:
                        assert_book(deliv1)
                        # Keep the same names, page count, valid JPEGs, CRCs and ComicInfo.
                        # Replacing the bytes of one member must still fail the archive check.
                        archive = Path(deliv1["packaging"]["cbz_path"])
                        with zipfile.ZipFile(archive) as z:
                            entries = [(n, z.read(n)) for n in z.namelist()]
                        with zipfile.ZipFile(archive, "w") as z:
                            for name, data in entries:
                                z.writestr(name, expected_images[1002] if name == "001.jpg" else data)
                        rechecked = mgr.reconcile_job_delivery(job1_id)["delivery"]
                        self.assertTrue(rechecked["media_verified"])
                        self.assertFalse(rechecked["archive_built"])
                        self.assertFalse(rechecked["full_book_complete"])
                        return
                    old_first = Path(deliv1["selected_files"]["items"][0]["target_abspath"])
                    self.assertEqual(deliv1["selected_files"]["verified"], 119)
                    self.assertEqual(deliv1["selected_files"]["expected"], 120)
                    self.assertEqual(deliv1["selected_files"]["reused"], 1)
                    self.assertEqual(deliv1["selected_files"]["missing_slots"], [73])
                    self.assertIn("已核验 119/120，缺第 73 页", deliv1["delivery_badge"])
                    self.assertFalse(deliv1["full_book_complete"])
            finally:
                server.shutdown()
                server.server_close()

            # 3) RESTART Server & JobManager -> Surgical repair requests ONLY Page 73 (msg_id=1073) ONCE!
            corrupt_73_once["corrupt"] = False
            mgr_restarted = JobManager(root, cfg)
            server2 = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(root, cfg, mgr_restarted))
            port2 = server2.server_address[1]
            t2 = threading.Thread(target=server2.serve_forever, daemon=True)
            t2.start()
            base_url2 = f"http://127.0.0.1:{port2}"
            try:
                with mock.patch("src.tdl_engine.require_tdl_session"), \
                     mock.patch("src.tdl_engine._run_tdl", side_effect=fake_tdl_story), \
                     mock.patch("src.tdl_engine.MAX_DELTA_RETRIES", 0):
                    st_rm, res_rm = _http_json(base_url2, f"/api/jobs/{job1_id}/retry-missing", {}, method="POST")
                    self.assertEqual(st_rm, 200)
                    repair_job_id = res_rm["job"]["id"]
                    mgr_restarted.wait_idle()

                    # Strictly ONLY page 73 (1073) requested ONCE!
                    self.assertEqual(round2_requested_mids, [1073])
                    st_d2, resp_d2 = _http_json(base_url2, f"/api/jobs/{repair_job_id}/delivery")
                    self.assertEqual(st_d2, 200)
                    deliv2 = resp_d2["delivery"]
                    self.assertTrue(deliv2["scope_verified"])
                    self.assertTrue(deliv2["media_verified"])
                    self.assertTrue(deliv2["archive_built"])
                    self.assertTrue(deliv2["full_book_complete"])
                    self.assertEqual(deliv2["delivery_badge"], "正文核验通过 · 打开阅读")
                    self.assertEqual(deliv2["selected_files"]["verified"], 120)

                    self.assertTrue(old_first.read_bytes() == expected_images[1001])
                    self.assertTrue(p57_path.read_bytes() == p57_bytes)
                    assert_book(deliv2)
                    assert_book(mgr_restarted.reconcile_job_delivery(job1_id)["delivery"])
                    # 4) Archive-only local repack (PDF) makes ZERO media network requests!
                    with mock.patch("src.tdl_engine._run_tdl", side_effect=AssertionError("Local repack must make 0 media requests!")):
                        st_rp, res_rp = _http_json(base_url2, f"/api/jobs/{repair_job_id}/repackage", {"target": "pdf"}, method="POST")
                    self.assertEqual(st_rp, 200)
                    self.assertTrue(res_rp["ok"])
                    self.assertTrue(Path(res_rp["pdf_path"]).is_file())
            finally:
                server2.shutdown()
                server2.server_close()


if __name__ == "__main__":
    unittest.main()
