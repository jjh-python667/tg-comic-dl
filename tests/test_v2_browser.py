from __future__ import annotations

import base64
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from src.cart import DownloadCartStore
from src.inspector import (
    SnapshotStore,
    build_demo_inspection,
    build_locked_manifest,
    diff_snapshots,
    inspect_resource_link,
)
from src.jobs import ConfigStore, JobManager
from src.library import ComicLibrary
from src.missing_episodes import analyze_local_missing_episodes, search_missing_episode_candidates
from src.parser import (
    ParsedLink,
    build_comment_jump_url,
    expand_stripped_thumb,
    extract_message_size_bytes,
    extract_stripped_thumb_bytes,
    inspect_links,
    parse_telegram_link,
)
from src.search import ChannelIndexStore, parse_dropped_file_content, search_across_channels
from src.server import make_handler
from src.smart_rules import (
    ChannelMediaStatsStore,
    annotate_and_group_items,
    compute_scope_selection,
    parse_chapter_info,
)
from src.subscriptions import SubscriptionStore
from src.tdl_engine import DownloadOptions, download_comic_with_tdl
from src.telethon_engine import download_comic_with_telethon


def _make_sample_jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 96), (70, 130, 220)).save(buf, format="JPEG")
    return buf.getvalue()


def _make_stripped_thumb_b64() -> str:
    # Telegram PhotoStrippedSize format: byte 0 = 0x01, byte 1 = height, byte 2 = width, rest = scan payload
    payload = bytes([1, 20, 15, 0xA5, 0x5A, 0x00, 0x3F])
    return base64.b64encode(payload).decode("ascii")


class TestCommentLinkSeparationAndMetadata(unittest.TestCase):
    def test_distinct_comments_under_same_post_never_merge(self) -> None:
        batch = inspect_links(
            "https://t.me/comic_chan/100\n"
            "https://t.me/comic_chan/100?comment=555\n"
            "https://t.me/comic_chan/100?comment=666\n"
            "https://t.me/comic_chan/100?comment=555\n"
        )
        self.assertEqual(len(batch.links), 3)
        self.assertEqual(batch.repeats, 1)
        self.assertEqual(
            [ln.canonical_url for ln in batch.links],
            [
                "https://t.me/comic_chan/100",
                "https://t.me/comic_chan/100?comment=555",
                "https://t.me/comic_chan/100?comment=666",
            ],
        )
        self.assertEqual(batch.links[0].dedup_key, ("comic_chan", 100))
        self.assertEqual(batch.links[1].dedup_key, ("comic_chan", 100, 555))
        self.assertEqual(batch.links[2].dedup_key, ("comic_chan", 100, 666))

    def test_photo_size_and_stripped_thumb_decoding(self) -> None:
        msg = {
            "id": 201,
            "raw": {
                "Media": {
                    "Photo": {
                        "ID": 998877,
                        "Sizes": [
                            {"Bytes": _make_stripped_thumb_b64(), "Type": "i"},
                            {"W": 800, "H": 1200, "Sizes": [12000, 45000, 245760], "Type": "y"},
                        ],
                    }
                }
            },
        }
        sz, known = extract_message_size_bytes(msg)
        self.assertTrue(known)
        self.assertEqual(sz, 245760)

        jpg = extract_stripped_thumb_bytes(msg)
        self.assertIsNotNone(jpg)
        assert jpg is not None
        self.assertTrue(jpg.startswith(b"\xff\xd8"))
        self.assertTrue(jpg.endswith(b"\xff\xd9"))

        # Direct valid JPEG passes through expand_stripped_thumb intact
        real_jpg = _make_sample_jpeg_bytes()
        self.assertEqual(expand_stripped_thumb(real_jpg), real_jpg)

    def test_build_comment_jump_url(self) -> None:
        self.assertEqual(
            build_comment_jump_url("my_chan", 100, 505, is_private=False),
            "https://t.me/my_chan/100?comment=505",
        )
        self.assertEqual(
            build_comment_jump_url("1924435530", 100, 505, is_private=True),
            "https://t.me/c/1924435530/100?comment=505",
        )


class TestSmartRulesAndEightScopes(unittest.TestCase):
    def test_chapter_parser_variants(self) -> None:
        c1 = parse_chapter_info("晴空物语 第01-12话 [全彩]")
        self.assertEqual(c1.series_name, "晴空物语")
        self.assertEqual(c1.chapters, [float(i) for i in range(1, 13)])
        self.assertEqual(c1.label, "第01-12话")

        c2 = parse_chapter_info("葬送的芙莉莲 第十五集 1080P")
        self.assertEqual(c2.chapters, [15.0])
        self.assertEqual(c2.label, "第15话")

        c3 = parse_chapter_info("示例漫画 Ch.8.5 番外")
        self.assertEqual(c3.chapters, [8.5])
        self.assertTrue(c3.is_extra)

    def test_channel_ad_fingerprint_and_all_8_scopes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.db"
            stats = ChannelMediaStatsStore(db)
            # Simulate same ad QR appearing in 3 distinct posts
            for pid in (10, 11, 12):
                counts = stats.record_and_count("chan_a", pid, ["Photo:AD_QR_999", f"Photo:PAGE_{pid}"])
            self.assertEqual(counts["Photo:AD_QR_999"], 3)
            self.assertEqual(counts["Photo:PAGE_12"], 1)

            snap = build_demo_inspection("trial://qingkong", output_dir=Path(tmp) / "out")
            items = snap["items"]

            # 1) single_comment selects strictly 1 comment message (never expands album!)
            sel_sc = compute_scope_selection(items, scope="single_comment", target_post_id=8801, target_comment_id=50001)
            self.assertEqual(sel_sc["selected_item_ids"], ["comment:50001"])

            # 2) message_album expands to all 6 messages in demo_comic_album_1
            sel_alb = compute_scope_selection(items, scope="message_album", target_post_id=8801, target_comment_id=50001)
            self.assertEqual(len(sel_alb["selected_item_ids"]), 6)

            # 3) main_post selects only the 3 cover items in main post
            sel_mp = compute_scope_selection(items, scope="main_post", target_post_id=8801)
            self.assertEqual(len(sel_mp["selected_item_ids"]), 3)
            self.assertTrue(all(i.startswith("main_post:") for i in sel_mp["selected_item_ids"]))

            # 4) by_sender selects only the co-uploader's 6 supplement pages
            sel_snd = compute_scope_selection(items, scope="by_sender", selected_senders=["user:10086"])
            self.assertEqual(len(sel_snd["selected_item_ids"]), 6)

            # 5) post_and_comments excludes suspected promo video & reader memes by default
            sel_rec = compute_scope_selection(items, scope="post_and_comments", target_post_id=8801)
            self.assertNotIn("comment:50301", sel_rec["selected_item_ids"])  # promo video excluded
            self.assertNotIn("comment:50201", sel_rec["selected_item_ids"])  # reader meme excluded
            self.assertIn("comment:50001", sel_rec["selected_item_ids"])

            # 6) custom_files honors exact manual override (even if user explicitly picks promo video)
            sel_cust = compute_scope_selection(items, scope="custom_files", custom_item_ids=["comment:50301", "main_post:8801"])
            self.assertEqual(sel_cust["selected_item_ids"], ["comment:50301", "main_post:8801"])


class TestCommentJumpPenetrationAndManifestLocking(unittest.TestCase):
    def test_online_inspect_comment_link_and_downloaded_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            (root / "bin" / "tdl.exe").write_bytes(b"fake")
            out_dir = root / "lib"
            lib = ComicLibrary(out_dir, project_root=root)

            # Pre-record one downloaded asset in file-level ledger
            rec = lib.record_comic(title="已存作品", category="同人本", page_count=1)
            lib.record_downloaded_assets(
                rec.id,
                [{"chat_key": "comic_hub", "source_chat_id": "9901", "post_id": 100, "msg_id": 502, "media_key": "Photo:502"}],
            )

            cover_payload = {
                "id": 1001,
                "messages": [
                    {
                        "id": 100,
                        "type": "message",
                        "date": 1700000100,
                        "file": "cover.jpg",
                        "text": "测试漫画 第01话",
                        "raw": {
                            "Media": {"Photo": {"ID": 100, "Sizes": [{"Bytes": _make_stripped_thumb_b64()}, {"W": 900, "H": 1200, "Size": 180000}]}},
                            "Replies": {"Comments": True, "Replies": 3},
                        },
                    }
                ],
            }
            comments_payload = {
                "id": 9901,
                "messages": [
                    {
                        "id": 501,
                        "type": "message",
                        "date": 1700000200,
                        "file": "p1.jpg",
                        "raw": {"GroupedID": 777, "FromID": {"UserID": 1}, "Media": {"Photo": {"ID": 501, "Sizes": [{"W": 1000, "H": 1400, "Size": 250000}]}}},
                    },
                    {
                        "id": 502,
                        "type": "message",
                        "date": 1700000201,
                        "file": "p2.jpg",
                        "raw": {"GroupedID": 777, "FromID": {"UserID": 1}, "Media": {"Photo": {"ID": 502, "Sizes": [{"W": 1000, "H": 1400, "Size": 260000}]}}},
                    },
                ],
            }

            def fake_run_tdl(_tdl, args, **_kw):
                out_idx = args.index("-o") + 1
                target_file = Path(args[out_idx])
                if "--reply" in args:
                    target_file.write_text(json.dumps(comments_payload), encoding="utf-8")
                else:
                    target_file.write_text(json.dumps(cover_payload), encoding="utf-8")
                return 0, ""

            with mock.patch("src.tdl_engine.require_tdl_session"), \
                 mock.patch("src.tdl_engine._run_tdl", side_effect=fake_run_tdl):
                snap = inspect_resource_link(
                    "https://t.me/comic_hub/100?comment=501",
                    project_root=root,
                    output_dir=out_dir,
                    library=lib,
                )

            # Safety Guard #3: `?comment=501` defaults strictly to single_comment (ONLY 501), AND surfaces album hint!
            self.assertEqual(snap["default_scope"], "single_comment")
            self.assertEqual(snap["selection"]["selected_item_ids"], ["comment:501"])
            self.assertIsNotNone(snap["comment_album_hint"])
            self.assertEqual(snap["comment_album_hint"]["album_count"], 2)

            # Safety Guard #4: comment:502 is flagged already_downloaded via file-level ledger!
            by_id = {it["item_id"]: it for it in snap["items"]}
            self.assertTrue(by_id["comment:502"]["already_downloaded"])
            self.assertFalse(by_id["comment:501"]["already_downloaded"])
            self.assertTrue(by_id["main_post:100"]["thumb_url"].startswith("data:image/jpeg;base64,"))

    def test_tdl_tier2_comment_jump_url_penetration_and_strict_locked_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            (root / "bin" / "tdl.exe").write_bytes(b"fake")
            out_dir = root / "lib"

            # Build a locked manifest containing ONLY comment #501 and #502 (even if server has more!)
            locked_manifest = {
                "snapshot_id": "snap_test",
                "manifest_hash": "abc123456789",
                "canonical_url": "https://t.me/priv_comic/100",
                "chat": "priv_comic",
                "channel_title": "私密漫画频道",
                "is_private": False,
                "post_id": 100,
                "anchor_post_id": 100,
                "source_chat_id": 1001,
                "discussion_chat_id": 9901,
                "scope": "custom_files",
                "title": "穿透测试漫画",
                "caption": "",
                "items": [
                    {"item_id": "comment:501", "origin": "comment", "source_chat_id": 9901, "msg_id": 501, "kind": "image", "filename": "p1.jpg", "size_bytes": 1000, "size_known": True, "media_key": "Photo:501", "url": "https://t.me/priv_comic/100?comment=501"},
                    {"item_id": "comment:502", "origin": "comment", "source_chat_id": 9901, "msg_id": 502, "kind": "image", "filename": "p2.jpg", "size_bytes": 1000, "size_known": True, "media_key": "Photo:502", "url": "https://t.me/priv_comic/100?comment=502"},
                ],
            }
            calls = []

            def fake_run_tdl(_tdl, args, **_kw):
                calls.append(list(args))
                # Step 1: `-f` batch hits CHANNEL_PRIVATE (simulating "申请加入群组" unjoined discussion group!)
                if "dl" in args and "-f" in args:
                    return 1, "CHANNEL_PRIVATE: failed to get result from discussion group"
                # Step 2: Tier-2 automatic `-u https://t.me/priv_comic/100?comment=...` succeeds!
                if "dl" in args and "-u" in args:
                    d_idx = args.index("-d") + 1
                    target_dir = Path(args[d_idx])
                    for i, tok in enumerate(args):
                        if tok == "-u":
                            u = args[i + 1]
                            cid = int(u.split("?comment=")[1])
                            color = (220, 50, 50) if cid % 2 else (50, 200, 80)
                            Image.new("RGB", (80, 100), color).save(target_dir / f"{cid}_page.jpg")
                    return 0, "ok"
                raise AssertionError(f"Locked manifest must NEVER run chat export! Got: {args}")

            link = ParsedLink(raw_url="https://t.me/priv_comic/100", chat="priv_comic", post_id=100)
            opts = DownloadOptions(
                output_dir=out_dir,
                locked_manifest=locked_manifest,
                scope="custom_files",
                manifest_hash="abc123456789",
                make_cbz=False,
                keep_folder=True,
            )
            logs = []
            with mock.patch("src.tdl_engine.require_tdl_session"), \
                 mock.patch("src.tdl_engine._run_tdl", side_effect=fake_run_tdl):
                res = download_comic_with_tdl(
                    project_root=root,
                    link=link,
                    opts=opts,
                    log=logs.append,
                    on_progress=lambda _s, _p: None,
                )

            # Confirmed: zero `chat export` calls occurred (strictly manifest-locked!)
            self.assertFalse(any("export" in c for c in calls))
            # Confirmed: Tier-2 comment-jump `-u` URLs were invoked with exact locked comment IDs!
            url_calls = [c for c in calls if "-u" in c]
            self.assertEqual(len(url_calls), 1)
            self.assertIn("https://t.me/priv_comic/100?comment=501", url_calls[0])
            self.assertIn("https://t.me/priv_comic/100?comment=502", url_calls[0])
            self.assertNotIn("--group", url_calls[0])
            self.assertEqual(res.image_count, 2)
            self.assertEqual(len(res.downloaded_assets), 2)

    def test_telethon_locked_manifest_ignores_new_comments_and_catches_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "lib"

            # User locked ONLY 501 (unchanged) and 502 (drifted media_key!), while server added 503..522 (20 new comments!)
            locked_manifest = {
                "snapshot_id": "snap_telethon",
                "manifest_hash": "hash999",
                "canonical_url": "https://t.me/chan_t/100",
                "chat": "chan_t",
                "channel_title": "直连测试频道",
                "is_private": False,
                "post_id": 100,
                "anchor_post_id": 100,
                "scope": "custom_files",
                "title": "锁定防漂移测试",
                "caption": "",
                "items": [
                    {"item_id": "comment:501", "origin": "comment", "source_chat_id": 9901, "msg_id": 501, "kind": "image", "filename": "p1.jpg", "size_bytes": 500, "size_known": True, "media_key": "Photo:501"},
                    {"item_id": "comment:502", "origin": "comment", "source_chat_id": 9901, "msg_id": 502, "kind": "image", "filename": "p2.jpg", "size_bytes": 500, "size_known": True, "media_key": "Photo:502"},
                ],
            }

            def _fake_msg(mid: int, photo_id: int):
                return SimpleNamespace(
                    id=mid,
                    photo=SimpleNamespace(id=photo_id),
                    document=None,
                    sticker=None,
                    voice=None,
                    gif=None,
                    video=None,
                    file=SimpleNamespace(name=f"p{mid}.jpg", ext=".jpg", size=500),
                    raw_text="",
                    message="",
                    entities=[],
                    media=None,
                    buttons=None,
                    reply_markup=None,
                    grouped_id=None,
                    from_id=SimpleNamespace(user_id=1),
                    peer_id=SimpleNamespace(channel_id=9901),
                    replies=None,
                )

            # Server returns 501 (valid), 502 (DRIFTED photo_id 9999 != 502!), and 503..522 (20 newly added comments!)
            server_replies = [_fake_msg(501, 501), _fake_msg(502, 9999)] + [_fake_msg(503 + i, 503 + i) for i in range(20)]
            downloaded_mids = []

            class FakeClient:
                def __init__(self, *a, **kw):
                    pass
                async def connect(self):
                    pass
                async def disconnect(self):
                    pass
                async def is_user_authorized(self):
                    return True
                async def get_entity(self, _chat):
                    return SimpleNamespace(id=1001, title="直连测试频道", username="chan_t")
                async def get_messages(self, _ent, ids=None):
                    return _fake_msg(100, 100)
                async def iter_messages(self, _ent, reply_to=None, reverse=False, **_kw):
                    for m in server_replies:
                        yield m
                async def download_media(self, msg, file=None, **_kw):
                    downloaded_mids.append(msg.id)
                    Image.new("RGB", (50, 70), (50, 180, 90)).save(file)
                    return file

            link = ParsedLink(raw_url="https://t.me/chan_t/100", chat="chan_t", post_id=100)
            opts = DownloadOptions(
                output_dir=out_dir,
                engine="telethon",
                telethon_api_id="12345",
                telethon_api_hash="abcdef",
                locked_manifest=locked_manifest,
                make_cbz=False,
                keep_folder=True,
            )

            import telethon  # type: ignore

            with mock.patch.object(telethon, "TelegramClient", FakeClient):
                res = download_comic_with_telethon(
                    project_root=root,
                    link=link,
                    opts=opts,
                    log=lambda _m: None,
                    on_progress=lambda _s, _p: None,
                )

            # Strictly downloaded ONLY 501! Blocked drifted 502 AND ignored all 20 new comments (503..522)!
            self.assertEqual(downloaded_mids, [501])
            self.assertEqual(res.image_count, 1)
            self.assertIn("已变更", res.incomplete_reason)


class TestCartSearchImportAndMissingEpisodes(unittest.TestCase):
    def test_cart_dedup_unknown_size_drift_and_plans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "browser.db"
            snaps = SnapshotStore(db)
            cart = DownloadCartStore(db, snapshot_store=snaps)

            snap1 = {
                "snapshot_id": "s1",
                "target_key": "c1:10:0:0",
                "canonical_url": "https://t.me/c1/10",
                "title": "作品A",
                "channel_title": "频道1",
                "chat": "c1",
                "post_id": 10,
                "anchor_post_id": 10,
                "source_chat_id": 1,
                "discussion_chat_id": 2,
                "items": [
                    {"item_id": "comment:1", "origin": "comment", "source_chat_id": 2, "msg_id": 1, "kind": "image", "filename": "1.jpg", "size_bytes": 1000, "size_known": True, "media_key": "Photo:SHARED"},
                    {"item_id": "comment:2", "origin": "comment", "source_chat_id": 2, "msg_id": 2, "kind": "image", "filename": "2.jpg", "size_bytes": 0, "size_known": False, "media_key": "Photo:UNK"},
                ],
            }
            snap2 = {
                "snapshot_id": "s2",
                "target_key": "c2:20:0:0",
                "canonical_url": "https://t.me/c2/20",
                "title": "作品B（转发含同图）",
                "channel_title": "频道2",
                "chat": "c2",
                "post_id": 20,
                "anchor_post_id": 20,
                "source_chat_id": 3,
                "discussion_chat_id": 4,
                "items": [
                    {"item_id": "comment:9", "origin": "comment", "source_chat_id": 4, "msg_id": 9, "kind": "image", "filename": "dup.jpg", "size_bytes": 1000, "size_known": True, "media_key": "Photo:SHARED"},
                    {"item_id": "comment:10", "origin": "comment", "source_chat_id": 4, "msg_id": 10, "kind": "image", "filename": "new.jpg", "size_bytes": 2500, "size_known": True, "media_key": "Photo:UNIQUE2"},
                ],
            }
            e1 = cart.add_or_update(snap1, ["comment:1", "comment:2"], scope="all_comments")
            cart.add_or_update(snap2, ["comment:9", "comment:10"], scope="all_comments")

            summary = cart.get_summary(root)
            self.assertEqual(summary["checked_works"], 2)
            self.assertEqual(summary["raw_selected_files"], 4)
            self.assertEqual(summary["unique_selected_files"], 3)
            self.assertEqual(summary["excluded_duplicates"], 1)
            self.assertEqual(summary["unknown_size_count"], 1)
            self.assertEqual(summary["estimated_bytes"], 3500)
            self.assertGreater(summary["disk_free_bytes"], 0)

            # Drift check: fresh snapshot has 20 extra comments -> flagged new_available, NOT auto-checked!
            fresh_snap1 = {
                **snap1,
                "items": snap1["items"] + [
                    {"item_id": f"comment:{100 + i}", "origin": "comment", "msg_id": 100 + i, "media_key": f"Photo:NEW{i}", "size_bytes": 100, "size_known": True}
                    for i in range(20)
                ],
            }
            drift = cart.record_drift_check(e1["cart_id"], fresh_snap1)
            self.assertFalse(drift["has_drift"])
            self.assertEqual(drift["added_count"], 20)
            self.assertEqual(len(cart.get_entry(e1["cart_id"])["selected_item_ids"]), 2)

            # Save plan -> clear -> reload plan
            plan = cart.save_plan("测试方案")
            cart.clear()
            self.assertEqual(cart.get_summary(root)["total_works"], 0)
            restored = cart.load_plan(plan["plan_id"])
            self.assertEqual(restored, 2)

            # Commit payloads deduplicate cross-work `Photo:SHARED` automatically
            payloads, _report = cart.prepare_commit_payloads(root)
            self.assertEqual(len(payloads), 2)
            self.assertEqual(len(payloads[0][1]["locked_manifest"]["items"]), 2)
            self.assertEqual(len(payloads[1][1]["locked_manifest"]["items"]), 1)

    def test_file_drop_formats_and_missing_episodes(self) -> None:
        # 1) CSV drop
        csv_res = parse_dropped_file_content(
            "list.csv",
            "标题,链接\n第一话,https://t.me/my_chan/101?comment=501\n第二话,https://t.me/my_chan/101?comment=502\n",
        )
        self.assertEqual(csv_res["kind"], "links")
        self.assertEqual(len(csv_res["urls"]), 2)

        # 2) Telegram Desktop export JSON drop
        tg_export = json.dumps(
            {
                "id": 123456,
                "username": "comic_src",
                "messages": [
                    {"id": 10, "text": "主帖", "photo": "photos/1.jpg"},
                    {"id": 50, "reply_to_message_id": 10, "file": "p1.jpg", "text": "评论图"},
                ],
            }
        )
        json_res = parse_dropped_file_content("result.json", tg_export)
        self.assertEqual(json_res["kind"], "links")
        self.assertIn("https://t.me/comic_src/10", json_res["urls"])
        self.assertIn("https://t.me/comic_src/10?comment=50", json_res["urls"])

        # 3) Missing episodes detection & local index matching
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = ComicLibrary(root / "lib", project_root=root)
            for ch in (1, 2, 4, 5, 5):  # Missing #3, duplicate #5!
                lib.record_comic(
                    title=f"星辰冒险 第{ch:02d}话",
                    series_name="星辰冒险",
                    category="连载漫画",
                    chat="star_chan" if ch != 5 else "",
                    post_id=(100 + ch) if ch != 5 else None,
                    page_count=12,
                )
            report = analyze_local_missing_episodes(lib)
            self.assertEqual(report["series_with_gaps"], 1)
            s = report["series"][0]
            self.assertEqual(s["missing_chapters"], [3])
            self.assertEqual(s["duplicate_count"], 1)

            idx = ChannelIndexStore(root / "browser.db")
            idx.upsert_posts(
                "star_chan",
                [
                    {"post_id": 103, "url": "https://t.me/star_chan/103", "title": "星辰冒险 第03话 高清完整版", "date": 1700000300, "has_comments": True, "reply_count": 30},
                ],
            )
            found = search_missing_episode_candidates(
                "星辰冒险",
                [3],
                project_root=root,
                chats=["star_chan"],
                library=lib,
                index_store=idx,
            )
            self.assertEqual(found["found_missing"], [3])
            self.assertTrue(found["candidates"][0]["is_exact_missing_match"])

    def test_v2_http_endpoints_and_lan_isolation(self) -> None:
        proj = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            tmp_proj = Path(tmp)
            (tmp_proj / "web" / "assets").mkdir(parents=True)
            (tmp_proj / "web" / "index.html").write_text((proj / "web" / "index.html").read_text(encoding="utf-8"), encoding="utf-8")
            (tmp_proj / "web" / "assets" / "v2.css").write_text((proj / "web" / "assets" / "v2.css").read_text(encoding="utf-8"), encoding="utf-8")
            (tmp_proj / "web" / "assets" / "v2_browser.js").write_text((proj / "web" / "assets" / "v2_browser.js").read_text(encoding="utf-8"), encoding="utf-8")

            cfg = ConfigStore(tmp_proj)
            cfg.update({"output_dir": str(tmp_proj / "lib"), "proxy": ""})
            mgr = JobManager(tmp_proj, cfg)
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(tmp_proj, cfg, mgr))
            port = server.server_port
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # Static v2 assets served cleanly
                with urllib.request.urlopen(f"{base}/assets/v2.css") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn(".v2-shell", resp.read().decode("utf-8"))

                # Demo inspect -> add to cart -> verify cart summary
                req_insp = urllib.request.Request(
                    f"{base}/api/inspect",
                    data=json.dumps({"url": "trial://qingkong", "demo": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_insp) as resp:
                    insp_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(insp_data["ok"])
                snap = insp_data["snapshot"]
                self.assertEqual(snap["title"], "晴空物语 第01-12话")

                req_add = urllib.request.Request(
                    f"{base}/api/cart/add",
                    data=json.dumps({
                        "snapshot_id": snap["snapshot_id"],
                        "selected_item_ids": snap["selection"]["selected_item_ids"],
                        "scope": "post_and_comments",
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_add) as resp:
                    add_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(add_data["ok"])
                self.assertEqual(add_data["cart"]["checked_works"], 1)

                # Missing episodes endpoint works
                with urllib.request.urlopen(f"{base}/api/library/missing-episodes") as resp:
                    me = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(me["ok"])
                self.assertIn("series", me)

                # Clipboard mode toggle to "cart" works
                req_clip = urllib.request.Request(
                    f"{base}/api/clipboard",
                    data=json.dumps({"mode": "cart"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_clip) as resp:
                    clip_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(clip_data["ok"])
                self.assertEqual(clip_data["mode"], "cart")

                # Subscription with work-level keywords rule
                req_sub = urllib.request.Request(
                    f"{base}/api/subscriptions",
                    data=json.dumps({"chat": "demo_chan", "keywords": "晴空物语,星辰", "min_resolution": "1080P", "auto_action": "cart"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_sub) as resp:
                    sub_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(sub_data["ok"])
                self.assertEqual(sub_data["subscription"]["keywords"], ["晴空物语", "星辰"])
                self.assertEqual(sub_data["subscription"]["auto_action"], "cart")

                # Path traversal on /assets/ must be rejected (400/403)
                with self.assertRaises(urllib.error.HTTPError) as ctx_trav:
                    urllib.request.urlopen(f"{base}/assets/../index.html")
                self.assertIn(ctx_trav.exception.code, (400, 403, 404))

                # Missing tdl.exe must return clean HTTP 400 (missing_tdl=True), never 500
                with mock.patch("shutil.which", return_value=None):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_tdl:
                        urllib.request.urlopen(f"{base}/api/channels")
                    self.assertEqual(ctx_tdl.exception.code, 400)
                    body_tdl = json.loads(ctx_tdl.exception.read().decode("utf-8"))
                    self.assertFalse(body_tdl["ok"])
                    self.assertTrue(body_tdl.get("missing_tdl"))
            finally:
                server.shutdown()
                server.server_close()

    def test_lan_readonly_isolation_on_v2_routes(self) -> None:
        proj = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            tmp_proj = Path(tmp)
            (tmp_proj / "web" / "assets").mkdir(parents=True)
            (tmp_proj / "web" / "index.html").write_text((proj / "web" / "index.html").read_text(encoding="utf-8"), encoding="utf-8")
            (tmp_proj / "web" / "assets" / "v2.css").write_text((proj / "web" / "assets" / "v2.css").read_text(encoding="utf-8"), encoding="utf-8")

            cfg = ConfigStore(tmp_proj)
            cfg.update({"output_dir": str(tmp_proj / "lib"), "proxy": ""})
            mgr = JobManager(tmp_proj, cfg)
            handler_cls = make_handler(tmp_proj, cfg, mgr, bind_host="0.0.0.0")
            # Simulate a LAN remote phone client (non-loopback)
            with mock.patch.object(handler_cls, "_is_loopback_client", return_value=False):
                server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
                port = server.server_port
                t = threading.Thread(target=server.serve_forever, daemon=True)
                t.start()
                try:
                    base = f"http://127.0.0.1:{port}"
                    # Static CSS stays readable for LAN reader UI
                    with urllib.request.urlopen(f"{base}/assets/v2.css") as resp:
                        self.assertEqual(resp.status, 200)
                    # Private v2 GET endpoints strictly blocked (403)
                    for private_get in (
                        "/api/cart",
                        "/api/cart/plans",
                        "/api/clipboard/inbox",
                        "/api/library/missing-episodes",
                        "/api/inspect/demo123",
                        "/api/thumbs/telegram?chat=a&msg_id=1",
                    ):
                        with self.assertRaises(urllib.error.HTTPError, msg=private_get) as ctx:
                            urllib.request.urlopen(f"{base}{private_get}")
                        self.assertEqual(ctx.exception.code, 403)
                    # All v2 POST endpoints strictly blocked (403)
                    for private_post in ("/api/inspect", "/api/cart/commit", "/api/search", "/api/channels/range"):
                        req = urllib.request.Request(
                            f"{base}{private_post}",
                            data=b"{}",
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        with self.assertRaises(urllib.error.HTTPError, msg=private_post) as ctx:
                            urllib.request.urlopen(req)
                        self.assertEqual(ctx.exception.code, 403)
                finally:
                    server.shutdown()
                    server.server_close()

    def test_visual_range_modes_and_subscription_keyword_filters(self) -> None:
        from src.channels import fetch_channel_range

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            (root / "bin" / "tdl.exe").write_bytes(b"fake")
            recorded_args = []

            sample_export = {
                "id": 555,
                "messages": [
                    {"id": 101, "type": "message", "date": 1700001000, "text": "晴空物语 第01话", "raw": {"Media": {"Photo": {"ID": 1, "Sizes": [{"Bytes": _make_stripped_thumb_b64()}, {"W": 800, "H": 1200, "Size": 120000}]}}, "Replies": {"Comments": True, "Replies": 20}}},
                    {"id": 102, "type": "message", "date": 1700002000, "text": "其他作品 生肉预览", "raw": {"Media": {"Photo": {"ID": 2, "Sizes": [{"W": 800, "H": 1200, "Size": 110000}]}}}},
                ],
            }

            def fake_tdl(_tdl, args, **_kw):
                recorded_args.append(list(args))
                Path(args[args.index("-o") + 1]).write_text(json.dumps(sample_export), encoding="utf-8")
                return 0, ""

            with mock.patch("src.tdl_engine.require_tdl_session"), \
                 mock.patch("src.tdl_engine._run_tdl", side_effect=fake_tdl):
                r_id = fetch_channel_range(root, "demo_chan", mode="id", start_id=100, end_id=120)
                self.assertEqual(r_id["total"], 2)
                self.assertTrue(r_id["posts"][1]["cover_thumb_url"].startswith("data:image/jpeg;base64,"))
                self.assertEqual(r_id["posts"][1]["estimated_size_bytes"], 120000)

                r_date = fetch_channel_range(root, "demo_chan", mode="date", start_date="2026-12-01", end_date="2026-12-20")
                self.assertIn("time", recorded_args[-1])
                self.assertEqual(r_date["mode"], "date")

                r_anc = fetch_channel_range(root, "demo_chan", mode="anchor", anchor_id=105, direction="before", count=10)
                self.assertEqual(r_anc["mode"], "anchor")

            # Rule-based Subscription filtering (keywords + exclude_keywords)
            subs = SubscriptionStore(root)
            subs.add_subscription(
                "demo_chan",
                keywords=["晴空物语"],
                exclude_keywords=["生肉"],
                auto_action="cart",
            )
            with mock.patch("src.subscriptions.fetch_channel_posts", return_value={"chat": "demo_chan", "posts": r_id["posts"], "has_more": False}):
                upd = subs.check_updates()
            self.assertEqual(upd["total_new_posts"], 1)
            self.assertIn("晴空物语", upd["new_posts"][0]["title"])
            self.assertEqual(upd["new_posts"][0]["auto_action"], "cart")


if __name__ == "__main__":
    unittest.main(verbosity=2)
