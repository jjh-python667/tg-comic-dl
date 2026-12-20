from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import List, Optional
from unittest import mock

from src import channels, tdl_engine
from src.channels import (
    extract_channel_posts,
    extract_saved_messages,
    fetch_channel_posts,
    fetch_saved_messages,
    list_subscribed_chats,
    normalize_chat_input,
    parse_chat_list_output,
)
from src.clipboard_watch import ClipboardWatcher, read_windows_clipboard_text
from src.jobs import ConfigStore, JobManager
from src.library import ComicLibrary
from src.parser import (
    MAX_RANGE_EXPAND,
    ParsedLink,
    extract_links_from_text,
    parse_range_links,
    inspect_links,
)
from src.tdl_engine import NotLoggedInError


def _make_fake_project(tmp_root: Path) -> Path:
    proj = tmp_root / "proj"
    (proj / "bin").mkdir(parents=True, exist_ok=True)
    (proj / "bin" / "tdl.exe").write_bytes(b"fake-tdl")
    return proj


def _wait_until(predicate, timeout: float = 2.0, step: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


class TestRangeLinkExpansion(unittest.TestCase):
    def test_deep_links_and_preview_diagnostics(self) -> None:
        batch = inspect_links(
            "tg://resolve?domain=Public_Chan&post=41&thread=7&comment=5\n"
            "tg://privatepost?channel=12345678&post=80 t.me/s/public_chan/41 t.me/public_chan/41?comment=5\n"
            "tg://resolve?domain=somebot&start=1\n"
            "t.me/example/5-500\n"
            "https://nott.me/fake/8\nt.me/example/0\n"
            "tg://resolve?domain=abc&post=1&post=2", batch_limit=500)
        # Main post #41 and comment #5 under #41 remain distinct; duplicate comment #5 is counted in repeats
        self.assertEqual(len(batch.links), 203)
        self.assertEqual(batch.lines[:4], [1, 2, 2, 4])
        self.assertEqual(batch.links[0].topic_id, 7)
        self.assertEqual(batch.links[0].comment_id, 5)
        self.assertEqual(batch.links[1].canonical_url, "https://t.me/c/12345678/80")
        self.assertEqual((batch.repeats, batch.clipped, batch.invalid), (1, 1, 4))
        self.assertEqual(batch.links[-1].post_id, 204)
        with self.assertRaises(ValueError):
            inspect_links("t.me/alpha/1-5", batch_limit=4)

    def test_paste_registration_excludes_active_entries_under_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(JobManager, "_worker_loop"):
            root = _make_fake_project(Path(tmp))
            mgr = JobManager(root, ConfigStore(root))
            args = {"skip_active": True}
            mgr.enqueue_many(parse_range_links("t.me/demo/5"), args)
            pending = mgr.enqueue_many(parse_range_links("t.me/DEMO/4-6"), args)
            self.assertEqual([j.post_id for j in pending], [4, 6])
            self.assertEqual(len(mgr.active_source_keys()), 3)
            self.assertFalse(mgr.enqueue_many(parse_range_links("t.me/demo/4-6"), args))

    def test_public_ascending_and_reversed_ranges(self) -> None:
        asc = parse_range_links("https://t.me/comic_chan/100-105")
        self.assertEqual([x.post_id for x in asc], [100, 101, 102, 103, 104, 105])
        self.assertTrue(all(x.chat == "comic_chan" and not x.is_private for x in asc))
        self.assertEqual(asc[0].canonical_url, "https://t.me/comic_chan/100")
        self.assertEqual(asc[-1].canonical_url, "https://t.me/comic_chan/105")

        rev = parse_range_links("https://t.me/comic_chan/105-100")
        self.assertEqual([x.post_id for x in rev], [100, 101, 102, 103, 104, 105])

        same = parse_range_links("https://t.me/comic_chan/100-100")
        self.assertEqual([x.post_id for x in same], [100])

    def test_private_web_topic_and_shorthand_ranges(self) -> None:
        priv = parse_range_links("https://t.me/c/123456/10-12")
        self.assertEqual([x.post_id for x in priv], [10, 11, 12])
        self.assertTrue(all(x.chat == "123456" and x.is_private for x in priv))
        self.assertEqual(priv[0].canonical_url, "https://t.me/c/123456/10")

        web_preview = parse_range_links("t.me/s/my_chan/50-52")
        self.assertEqual([x.post_id for x in web_preview], [50, 51, 52])
        self.assertEqual(web_preview[0].chat, "my_chan")

        topic_priv = parse_range_links("https://t.me/c/123456/88/10-12")
        self.assertEqual([x.post_id for x in topic_priv], [10, 11, 12])
        self.assertTrue(all(x.topic_id == 88 and x.is_private for x in topic_priv))

        shorthand = parse_range_links("@comic_chan 20-22")
        self.assertEqual([x.post_id for x in shorthand], [20, 21, 22])

    def test_cap_guard_and_dedup_in_extract_links_from_text(self) -> None:
        capped = parse_range_links("https://t.me/comic_chan/1-99999")
        self.assertEqual(len(capped), MAX_RANGE_EXPAND)
        self.assertEqual(capped[0].post_id, 1)
        self.assertEqual(capped[-1].post_id, MAX_RANGE_EXPAND)

        capped_rev = parse_range_links("https://t.me/comic_chan/99999-1")
        self.assertEqual(len(capped_rev), MAX_RANGE_EXPAND)
        self.assertEqual(capped_rev[0].post_id, 1)
        self.assertEqual(capped_rev[-1].post_id, MAX_RANGE_EXPAND)

        # Overlapping ranges + duplicate single post + distinct comment link + Telegraph URL
        mixed_text = """
        批量下载：https://t.me/comic_a/100-103
        重复范围 https://t.me/comic_a/102-105
        单帖重复 https://t.me/comic_a/101?single
        独立评论 https://t.me/comic_a/101?comment=777
        私有范围 https://t.me/c/987654/5-7
        外链漫画 https://telegra.ph/My-Comic-01-01
        非法范围 https://t.me/comic_a/0-5
        """
        links = extract_links_from_text(mixed_text)
        tg_public_posts = [x.post_id for x in links if not x.is_private and not x.is_telegraph and not x.comment_id and not x.is_single]
        tg_public_single = [x.post_id for x in links if x.is_single]
        tg_public_comments = [(x.post_id, x.comment_id) for x in links if x.comment_id]
        tg_priv = [x.post_id for x in links if x.is_private]
        tgph = [x for x in links if x.is_telegraph]

        self.assertEqual(tg_public_posts, [100, 101, 102, 103, 104, 105])
        self.assertEqual(tg_public_single, [101])
        self.assertEqual(tg_public_comments, [(101, 777)])
        self.assertEqual(tg_priv, [5, 6, 7])
        self.assertEqual(len(tgph), 1)
        self.assertEqual(tgph[0].canonical_url, "https://telegra.ph/My-Comic-01-01")


class TestChannelsAndSavedMessages(unittest.TestCase):
    def test_normalize_chat_input(self) -> None:
        self.assertEqual(normalize_chat_input("@comic_chan"), ("comic_chan", False))
        self.assertEqual(normalize_chat_input("comic_chan"), ("comic_chan", False))
        self.assertEqual(normalize_chat_input("https://t.me/comic_chan"), ("comic_chan", False))
        self.assertEqual(normalize_chat_input("https://t.me/s/comic_chan/123"), ("comic_chan", False))
        self.assertEqual(normalize_chat_input("https://t.me/c/1924435530/48334"), ("1924435530", True))
        self.assertEqual(normalize_chat_input("https://t.me/c/1924435530"), ("1924435530", True))
        self.assertEqual(normalize_chat_input("-1001924435530"), ("1924435530", True))
        self.assertEqual(normalize_chat_input("1924435530"), ("1924435530", True))

        with self.assertRaises(ValueError):
            normalize_chat_input("https://t.me/+invitehash123")
        with self.assertRaises(ValueError):
            normalize_chat_input("   ")

    def test_parse_chat_list_output_json_noisy_and_tables(self) -> None:
        # 1) JSON array with leading warning & ANSI codes
        raw_json = (
            "\x1b[33mWARN: loading chats...\x1b[0m\n"
            + json.dumps(
                [
                    {"id": 555001, "type": "private", "visible_name": "Friend Bob", "username": "bob_user"},
                    {"id": -1001924435530, "type": "channel", "visible_name": "私有漫画仓库", "username": ""},
                    {"id": 100200300, "type": "channel", "visible_name": "Anime Comics", "username": "@anime_comics"},
                    {"id": 777888, "type": "supergroup", "visible_name": "Comic Discussion", "username": "comic_disc"},
                    {"id": 999111, "type": "bot", "visible_name": "HelperBot", "username": "helper_bot"},
                ],
                ensure_ascii=False,
            )
        )
        chats = parse_chat_list_output(raw_json)
        self.assertEqual(len(chats), 5)
        # Channels first, then supergroup, then private, then bot
        self.assertEqual([c["type"] for c in chats], ["channel", "channel", "supergroup", "private", "bot"])
        by_id = {c["id"]: c for c in chats}
        self.assertEqual(by_id["100200300"]["chat_arg"], "anime_comics")
        self.assertEqual(by_id["100200300"]["username"], "anime_comics")
        self.assertEqual(by_id["1924435530"]["chat_arg"], "1924435530")
        self.assertEqual(by_id["1924435530"]["username"], "")

        # 2) Pipe-delimited table fallback
        pipe_table = """
        +------------+------------+------------------+--------------+
        | ID         | Type       | VisibleName      | Username     |
        +------------+------------+------------------+--------------+
        | 333444     | group      | Regular Group    |              |
        | 111222     | channel    | Public Comics    | pub_comics   |
        | 222333     | channel    | Private Vault    | -            |
        +------------+------------+------------------+--------------+
        """
        t_chats = parse_chat_list_output(pipe_table)
        self.assertEqual(len(t_chats), 3)
        self.assertEqual(t_chats[0]["chat_arg"], "222333")
        self.assertEqual(t_chats[1]["chat_arg"], "pub_comics")
        self.assertEqual(t_chats[2]["type"], "group")

        # 3) Whitespace-aligned table fallback
        ws_table = """
        ID          Type        VisibleName         Username
        888999      private     Alice               alice_tg
        444555      channel     Manga Daily         manga_daily
        666777      channel     Secret Archive
        """
        w_chats = parse_chat_list_output(ws_table)
        self.assertEqual(len(w_chats), 3)
        self.assertEqual(w_chats[0]["chat_arg"], "manga_daily")
        self.assertEqual(w_chats[1]["chat_arg"], "666777")
        self.assertEqual(w_chats[1]["username"], "")
        self.assertEqual(w_chats[2]["type"], "private")

    def test_extract_channel_posts_album_replies_and_library_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = ComicLibrary(Path(tmp) / "lib")
            rec = lib.record_comic(
                title="已下载同人本",
                category="同人本",
                chat="comic_hub",
                post_id=100,
                source_url="https://t.me/comic_hub/100",
                page_count=20,
            )

            export_data = {
                "id": 1924435530,
                "messages": [
                    {"id": 99, "type": "service", "text": "Pinned message"},
                    # Album (GroupedID 9001): 3 photos collapsed into ONE post (#100)
                    {
                        "id": 100,
                        "type": "message",
                        "date": 1700001000,
                        "file": "cover1.jpg",
                        "text": "#同人 #全彩\n标题：[猫社] 碧蓝档案夏日特刊",
                        "raw": {
                            "GroupedID": 9001,
                            "Media": {"Photo": {"ID": 1}},
                            "Replies": {"Comments": True, "Replies": 42},
                        },
                    },
                    {
                        "id": 101,
                        "type": "message",
                        "date": 1700001000,
                        "file": "cover2.jpg",
                        "text": "",
                        "raw": {"GroupedID": 9001, "Media": {"Photo": {"ID": 2}}},
                    },
                    {
                        "id": 102,
                        "type": "message",
                        "date": 1700001000,
                        "file": "cover3.jpg",
                        "text": "",
                        "raw": {"GroupedID": 9001, "Media": {"Photo": {"ID": 3}}},
                    },
                    # Video post (#110)
                    {
                        "id": 110,
                        "type": "message",
                        "date": 1700002000,
                        "file": "episode01.mp4",
                        "text": "葬送的芙莉莲 第01集 1080P",
                        "raw": {
                            "Media": {
                                "Document": {
                                    "MimeType": "video/mp4",
                                    "Size": 50_000_000,
                                    "Attributes": [{"Duration": 1440, "W": 1920, "H": 1080}],
                                }
                            },
                            "Replies": {"Comments": True, "Replies": 5},
                        },
                    },
                    # Telegraph-only post (#120)
                    {
                        "id": 120,
                        "type": "message",
                        "date": 1700003000,
                        "text": "全彩条漫最新话 https://telegra.ph/Webtoon-Ch12-03-01",
                        "raw": {
                            "Message": "全彩条漫最新话 https://telegra.ph/Webtoon-Ch12-03-01",
                        },
                    },
                ],
            }

            posts = extract_channel_posts(
                export_data,
                "comic_hub",
                is_private=False,
                limit=10,
                library=lib,
            )
            self.assertEqual(len(posts), 3)
            # Sorted newest first: #120, #110, #100
            self.assertEqual([p["post_id"] for p in posts], [120, 110, 100])

            p120, p110, p100 = posts
            self.assertEqual(p120["telegraph_urls"], ["https://telegra.ph/Webtoon-Ch12-03-01"])
            self.assertIn("telegraph", p120["media_kinds"])
            self.assertFalse(p120["already_downloaded"])

            self.assertEqual(p110["reply_count"], 5)
            self.assertTrue(p110["has_comments"])
            self.assertEqual(p110["media_kinds"], ["video"])
            self.assertEqual(p110["url"], "https://t.me/comic_hub/110")

            # Collapsed album post #100 matched against library
            self.assertEqual(p100["title"], "[猫社] 碧蓝档案夏日特刊")
            self.assertEqual(p100["reply_count"], 42)
            self.assertTrue(p100["has_comments"])
            self.assertEqual(p100["media_kinds"], ["image"])
            self.assertIn("3张图", p100["media_summary"])
            self.assertTrue(p100["already_downloaded"])
            self.assertEqual(p100["existing_comic_id"], rec.id)
            self.assertEqual(p100["existing_category"], "同人本")

    def test_extract_saved_messages_forwarded_links_direct_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = ComicLibrary(Path(tmp) / "lib")
            rec = lib.record_comic(
                title="已收藏过的漫画",
                category="短篇单行本",
                chat="1924435530",
                post_id=48334,
                source_url="https://t.me/c/1924435530/48334",
                page_count=18,
            )

            export_data = {
                "id": 999000111,
                "messages": [
                    # (b) Forwarded channel post album (2 photos with same GroupedID -> 1 item!)
                    {
                        "id": 501,
                        "type": "message",
                        "date": 1700010000,
                        "file": "cov1.jpg",
                        "text": "手机上转发的精品漫画 #完结",
                        "raw": {
                            "GroupedID": 888001,
                            "Media": {"Photo": {"ID": 1}},
                            "FwdFrom": {
                                "FromID": {"ChannelID": 1924435530},
                                "ChannelPost": 48334,
                            },
                        },
                    },
                    {
                        "id": 502,
                        "type": "message",
                        "date": 1700010000,
                        "file": "cov2.jpg",
                        "text": "",
                        "raw": {
                            "GroupedID": 888001,
                            "Media": {"Photo": {"ID": 2}},
                            "FwdFrom": {
                                "FromID": {"ChannelID": 1924435530},
                                "ChannelPost": 48334,
                            },
                        },
                    },
                    # Duplicate link to the exact same channel post (should be deduplicated!)
                    {
                        "id": 490,
                        "type": "message",
                        "date": 1700009000,
                        "text": "备忘 https://t.me/c/1924435530/48334",
                    },
                    # (a) Text message with public Telegram link + hidden entity Telegraph link
                    {
                        "id": 510,
                        "type": "message",
                        "date": 1700011000,
                        "text": "好看的连载 https://t.me/public_comics/777",
                        "raw": {
                            "Message": "好看的连载 https://t.me/public_comics/777",
                            "Entities": [{"URL": "https://graph.org/Hidden-Doujin-04-05"}],
                        },
                    },
                    # (c) Direct media sent to Saved Messages with no channel origin
                    {
                        "id": 520,
                        "type": "message",
                        "date": 1700012000,
                        "file": "my_novel.txt",
                        "text": "随手存的小说文件",
                        "raw": {
                            "Media": {
                                "Document": {
                                    "MimeType": "text/plain",
                                    "Attributes": [{"FileName": "my_novel.txt"}],
                                }
                            }
                        },
                    },
                ],
            }

            items = extract_saved_messages(export_data, limit=30, library=lib)
            # Expected newest-first: direct media (#520), public link + graph.org (#510), forwarded post (#501); #490 deduped!
            self.assertEqual(len(items), 4)

            direct_item = items[0]
            self.assertTrue(direct_item["is_direct_saved"])
            self.assertEqual(direct_item["url"], "tg://saved/520")
            self.assertTrue(direct_item["actionable"])
            self.assertEqual(direct_item["source_note"], "收藏夹直存媒体（可直接下载原文件）")
            self.assertIn("小说", direct_item["media_summary"])

            pub_item = items[1]
            self.assertEqual(pub_item["url"], "https://t.me/public_comics/777")
            self.assertFalse(pub_item["is_direct_saved"])
            self.assertFalse(pub_item["already_downloaded"])

            graph_item = items[2]
            self.assertEqual(graph_item["url"], "https://graph.org/Hidden-Doujin-04-05")
            self.assertFalse(graph_item["is_direct_saved"])

            fwd_item = items[3]
            self.assertEqual(fwd_item["url"], "https://t.me/c/1924435530/48334")
            self.assertEqual(fwd_item["source_note"], "转发自频道（将自动抓取原帖评论区）")
            self.assertFalse(fwd_item["is_direct_saved"])
            self.assertIn("2张图", fwd_item["media_summary"])
            self.assertTrue(fwd_item["already_downloaded"])
            self.assertEqual(fwd_item["existing_comic_id"], rec.id)

    def test_fetch_wrappers_flags_peer_retry_and_not_logged_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _make_fake_project(Path(tmp))

            # Not logged in raises NotLoggedInError across all 3 fetch APIs
            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_out"):
                with self.assertRaises(NotLoggedInError):
                    list_subscribed_chats(proj)
                with self.assertRaises(NotLoggedInError):
                    fetch_channel_posts(proj, "@comic_chan")
                with self.assertRaises(NotLoggedInError):
                    fetch_saved_messages(proj)

            # Private channel fetch_channel_posts retries once after peer-cache sync
            recorded: List[List[str]] = []
            export_attempts = [0]

            def fake_run_tdl(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                recorded.append(list(args))
                if args[:2] == ["chat", "ls"] and "-o" in args:
                    return 0, json.dumps(
                        [{"id": 1924435530, "type": "channel", "visible_name": "私密库", "username": ""}],
                        ensure_ascii=False,
                    )
                if args[:2] == ["chat", "ls"] and "-f" in args:
                    return 0, ""
                if args[:2] == ["chat", "export"] and "-c" in args:
                    export_attempts[0] += 1
                    if export_attempts[0] == 1:
                        return 1, "failed to get peer: channel_invalid"
                    out_p = Path(args[args.index("-o") + 1])
                    out_p.write_text(
                        json.dumps(
                            {
                                "id": 1924435530,
                                "messages": [
                                    {
                                        "id": 77,
                                        "type": "message",
                                        "date": 1700005000,
                                        "text": "私密频道帖子",
                                        "raw": {"Replies": {"Comments": True, "Replies": 12}},
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                if args[:2] == ["chat", "export"] and "-c" not in args:
                    out_p = Path(args[args.index("-o") + 1])
                    out_p.write_text(
                        json.dumps(
                            {
                                "id": 12345,
                                "messages": [
                                    {
                                        "id": 10,
                                        "type": "message",
                                        "date": 1700006000,
                                        "text": "保存的链接 https://t.me/saved_chan/88",
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                return 0, ""

            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl):
                chats = list_subscribed_chats(proj, proxy="http://127.0.0.1:7897")
                self.assertEqual(len(chats), 1)
                self.assertEqual(chats[0]["chat_arg"], "1924435530")

                ch_res = fetch_channel_posts(proj, "https://t.me/c/1924435530/48334", limit=20)
                self.assertEqual(ch_res["chat"], "1924435530")
                self.assertTrue(ch_res["is_private"])
                self.assertEqual(len(ch_res["posts"]), 1)
                self.assertEqual(ch_res["posts"][0]["url"], "https://t.me/c/1924435530/77")
                # Confirm -T last -i 80 and peer-sync retry occurred
                export_calls = [c for c in recorded if c[:2] == ["chat", "export"] and "-c" in c]
                self.assertEqual(len(export_calls), 2)
                self.assertIn("-T", export_calls[0])
                self.assertEqual(export_calls[0][export_calls[0].index("-i") + 1], "80")
                sync_calls = [c for c in recorded if c == ["chat", "ls", "-f", "false"]]
                self.assertEqual(len(sync_calls), 1)

                saved_res = fetch_saved_messages(proj, limit=25)
                self.assertEqual(len(saved_res["items"]), 1)
                self.assertEqual(saved_res["items"][0]["url"], "https://t.me/saved_chan/88")
                saved_calls = [c for c in recorded if c[:2] == ["chat", "export"] and "-c" not in c]
                self.assertEqual(len(saved_calls), 1)
                self.assertEqual(saved_calls[0][saved_calls[0].index("-i") + 1], "75")


class TestClipboardWatcher(unittest.TestCase):
    def test_failed_and_partial_capture_can_be_copied_again(self) -> None:
        text = [""]
        callback = mock.Mock(side_effect=[RuntimeError("busy"), 1, 1])
        watcher = ClipboardWatcher(on_links=callback, reader=lambda: text[0], poll_interval=60)
        watcher.start()
        self.addCleanup(watcher.stop)
        for suffix, count in (("a", 0), ("b", 1), ("c", 1)):
            text[0] = "https://t.me/example_chan/10-11 " + suffix
            self.assertEqual(watcher.poll_once(), count)
        self.assertEqual([ln.post_id for ln in callback.call_args.args[0]], [11])
        self.assertEqual(watcher.status()["captured_count"], 2)
        self.assertEqual([r["post_id"] for r in watcher.status()["recent"]], [11, 10])

    def test_snapshot_capture_dedup_quota_pause_and_stop(self) -> None:
        clip_box = ["https://t.me/preexisting_chan/999"]
        paused_reason: List[Optional[str]] = [None]
        captured: List[ParsedLink] = []

        def on_links(links: List[ParsedLink]) -> int:
            captured.extend(links)
            return len(links)

        def should_pause() -> Optional[str]:
            return paused_reason[0]

        watcher = ClipboardWatcher(
            on_links=on_links,
            should_pause=should_pause,
            poll_interval=0.03,
            reader=lambda: clip_box[0],
        )

        st0 = watcher.start()
        self.assertTrue(st0["enabled"])
        self.assertEqual(st0["captured_count"], 0)
        self.assertFalse(st0["paused_by_quota"])

        try:
            # 1) Pre-existing clipboard text MUST NOT trigger download
            time.sleep(0.12)
            self.assertEqual(len(captured), 0)

            # 2) Newly copied Telegram + Telegraph links are captured
            clip_box[0] = "快看 https://t.me/new_chan/101 和 https://telegra.ph/Comic-Page-01-02"
            ok = _wait_until(lambda: len(captured) == 2)
            self.assertTrue(ok)
            self.assertEqual(
                [x.canonical_url for x in captured],
                ["https://t.me/new_chan/101", "https://telegra.ph/Comic-Page-01-02"],
            )
            st1 = watcher.status()
            self.assertEqual(st1["captured_count"], 2)
            self.assertEqual(len(st1["recent"]), 2)

            # 3) Copying unrelated text then re-copying the exact same post link is deduplicated in-session
            clip_box[0] = "普通文字没有链接"
            time.sleep(0.08)
            clip_box[0] = "https://t.me/s/new_chan/101"
            time.sleep(0.10)
            self.assertEqual(len(captured), 2)

            # 4) clear_seen() resets seen_keys & counters so a re-copied link works again
            st_clr = watcher.clear_seen()
            self.assertEqual(st_clr["captured_count"], 0)
            self.assertEqual(st_clr["recent"], [])
            clip_box[0] = "https://t.me/new_chan/200-201"
            ok_rng = _wait_until(lambda: len(captured) == 4)
            self.assertTrue(ok_rng)
            self.assertEqual(captured[-2].post_id, 200)
            self.assertEqual(captured[-1].post_id, 201)

            # 5) Auto-pauses when quota triggers and does NOT capture further links
            paused_reason[0] = "已达到容量上限（2.00 GB / 上限 2 GB）"
            clip_box[0] = "https://t.me/blocked_chan/300"
            ok_pause = _wait_until(lambda: watcher.status()["paused_by_quota"])
            self.assertTrue(ok_pause)
            st_paused = watcher.status()
            self.assertFalse(st_paused["enabled"])
            self.assertTrue(st_paused["paused_by_quota"])
            self.assertIn("容量上限", st_paused["pause_reason"])
            self.assertEqual(len(captured), 4)
        finally:
            st_end = watcher.stop()
            self.assertFalse(st_end["enabled"])

    def test_reader_exception_resilience_and_native_smoke(self) -> None:
        calls = [0]
        captured: List[ParsedLink] = []

        def flaky_reader() -> str:
            calls[0] += 1
            if calls[0] == 2:
                raise OSError("Clipboard temporarily locked")
            if calls[0] >= 3:
                return "https://t.me/recover_chan/42"
            return ""

        watcher = ClipboardWatcher(
            on_links=lambda links: (captured.extend(links) or len(links)),
            poll_interval=0.02,
            reader=flaky_reader,
        )
        watcher.start()
        try:
            self.assertTrue(_wait_until(lambda: len(captured) == 1))
            self.assertEqual(captured[0].canonical_url, "https://t.me/recover_chan/42")
        finally:
            watcher.stop()

        # Native ctypes Windows clipboard reader must never raise
        native_text = read_windows_clipboard_text()
        self.assertIsInstance(native_text, str)

    def test_job_manager_clipboard_watcher_wiring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            cfg = ConfigStore(proj)
            cfg.update({"output_dir": str(root / "lib"), "proxy": ""})
            mgr = JobManager(proj, cfg)

            w1 = mgr.get_clipboard_watcher()
            w2 = mgr.get_clipboard_watcher()
            self.assertIs(w1, w2)
            self.assertFalse(w1.status()["enabled"])

            # Verify on_links delegates to JobManager.enqueue
            enqueued_urls: List[str] = []
            with mock.patch.object(
                mgr,
                "enqueue",
                side_effect=lambda ln, overrides=None: enqueued_urls.append(ln.canonical_url),
            ):
                clip_state = ["initial"]
                w1._custom_reader = lambda: clip_state[0]
                w1.poll_interval = 0.02
                w1.start()
                try:
                    clip_state[0] = "https://t.me/wired_chan/555"
                    self.assertTrue(_wait_until(lambda: len(enqueued_urls) == 1))
                    self.assertEqual(enqueued_urls, ["https://t.me/wired_chan/555"])

                    # Simulate quota trigger -> watcher auto-pauses
                    with mgr._lock:
                        mgr._quota_triggered = True
                        mgr._quota_reason = "已达到文件数上限"
                    clip_state[0] = "https://t.me/wired_chan/556"
                    self.assertTrue(_wait_until(lambda: w1.status()["paused_by_quota"]))
                    self.assertEqual(enqueued_urls, ["https://t.me/wired_chan/555"])
                finally:
                    w1.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
