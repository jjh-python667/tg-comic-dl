from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest import mock

from PIL import Image

from src import channels, clipboard_watch, epub_reader, jobs, packager, parser, server
from src import subscriptions, tdl_engine as tdl, telegraph, telethon_engine as tl, trial
from src.library import ComicLibrary


def jpg(i):
    out = io.BytesIO()
    Image.new("RGB", (16, 16), (i * 9 % 255, i * 13 % 255, 190)).save(out, "JPEG")
    return out.getvalue()


class TempTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.library = self.root / "books"


class TransferTests(TempTest):
    def setUp(self):
        super().setUp()
        self.options = tdl.DownloadOptions(self.library, telethon_api_id="1", telethon_api_hash="dummy")
        self.args = dict(project_root=self.root, opts=self.options, link=parser.parse_any_link("https://t.me/test_abc/10"),
                         log=lambda s: None, on_progress=lambda s, p: None)
        self.calls = []

    def download_tdl(self, album, replies, omit=(), download=None):
        def run(binary, args, **kwargs):
            if args[0] == "dl":
                out = Path(args[args.index("-d") + 1])
                batch = json.loads(Path(args[args.index("-f") + 1]).read_text(encoding="utf8"))
                if download:
                    return download(args, out, batch["messages"])
                for m in batch["messages"]:
                    if m["id"] not in omit:
                        (out / f"{m['id']}_p.jpg").write_bytes(jpg(m["id"]))
                return 0, ""
            messages = album
            if "--reply" in args:
                mid = int(args[args.index("--reply") + 1])
                self.calls.append(mid)
                messages = replies[mid]
                if messages == "broken":
                    Path(args[-1]).write_text("{", encoding="utf8")
                    return 0, ""
                if messages is None:
                    return 0, ""
            Path(args[-1]).write_text(json.dumps({"id": 550, "messages": messages}), encoding="utf8")
            return 0, ""

        with mock.patch.object(tdl, "find_tdl_binary", return_value=self.root / "tdl.exe"), \
             mock.patch.object(tdl, "require_tdl_session"), mock.patch.object(tdl, "_run_tdl", side_effect=run), \
             mock.patch.object(tdl, "_cancellable_sleep"):
            return tdl.download_comic_with_tdl(**self.args)

    @staticmethod
    def album():
        return [{"id": n, "file": "preview.jpg", "raw": {"GroupedID": 7,
                 "Media": {"Photo": {"ID": 600 + n}}, "Replies": {"Comments": True, "Replies": 9}}}
                for n in (10, 11)]

    def test_aborted_batch_retries_short_video_instead_of_publishing_it(self):
        self.options.include_cover = False
        self.options.make_cbz = False
        calls = []
        def download(args, out, batch):
            calls.append([m["id"] for m in batch])
            (out / "42_movie.mp4").write_bytes(b"x" * (8 if len(calls) == 1 else 120))
            return (1, "interrupted") if len(calls) == 1 else (0, "ok")

        replies = [{"id": 42, "file": "movie.mp4", "raw": {
            "Media": {"Document": {"MimeType": "video/mp4", "Size": 120}}}}]
        result = self.download_tdl([{"id": 10}], {10: replies}, download=download)
        self.assertEqual(calls, [[42], [42]])
        self.assertEqual(next(result.folder_path.rglob("*.mp4")).stat().st_size, 120)

    def test_quota_stop_retains_inflight_bytes_after_temporary_file_cleanup(self):
        self.options.max_download_gb = 100 / tdl.BYTES_PER_GB
        limits = []
        def download(args, out, batch):
            limits.append(args[args.index("-l") + 1])
            (out / "22_page.jpg.tmp").write_bytes(b"x" * 110)
            return 0, ""
        with self.assertRaises(tdl.QuotaExceededError) as stopped:
            self.download_tdl([{"id": 10}], {10: [{"id": 22, "file": "page.jpg"}]}, download=download)
        self.assertEqual(stopped.exception.downloaded_bytes, 110)
        self.assertEqual(stopped.exception.downloaded_files, 0)
        self.assertEqual(limits, ["1"])

    def test_quota_session_cannot_start_another_task_after_discarding_partial_file(self):
        with mock.patch.object(jobs, "detect_windows_proxy", return_value=""):
            cfg = jobs.ConfigStore(self.root)
        cfg.update({"output_dir": str(self.library), "max_download_gb": 100 / tdl.BYTES_PER_GB})
        manager = jobs.JobManager(self.root, cfg, ComicLibrary(self.library))
        manager.batch_cooldown_sec = 0

        def stop(*args, quota_guard, **kwargs):
            reason = quota_guard.tick(110, 0)
            raise tdl.QuotaExceededError(reason)

        with mock.patch.object(manager, "_run_download", side_effect=stop) as transfer:
            manager.enqueue(self.args["link"])
            manager.wait_idle()
            manager.enqueue(parser.parse_any_link("https://t.me/test_abc/20"))
            manager.wait_idle()
        self.assertEqual(manager.get_quota_status()["session_bytes"], 110)
        self.assertEqual(transfer.call_count, 1)

    def test_duplicate_reply_ids_cannot_spend_quota_or_displace_a_page(self):
        self.options.max_download_files = 3
        self.options.include_cover = False
        replies = [{"id": i, "file": "a.jpg"} for i in [20, 20, 21, 22]]
        result = self.download_tdl([{"id": 10}], {10: replies})
        self.assertEqual(result.image_count, 3)
        self.assertFalse(result.quota_stopped)

    def test_sibling_beats_three_teasers_when_advertised_thread_is_longer(self):
        pages = [{"id": i, "file": "a.jpg"} for i in range(20, 29)]
        result = self.download_tdl(self.album(), {10: pages[:3], 11: pages})
        self.assertEqual(result.image_count, 9)
        self.assertEqual(self.calls, [10, 11])

    def test_empty_export_does_not_hide_other_album_anchor(self):
        pages = [{"id": i, "file": "a.jpg"} for i in range(20, 29)]
        result = self.download_tdl(self.album(), {10: None, 11: pages})
        self.assertEqual(result.image_count, 9)

    def test_copied_preview_media_ids_are_not_a_book_even_if_covers_disabled(self):
        self.options.include_cover = False
        self.options.dedup_images = False
        copies = [dict(m, id=m["id"] + 100) for m in self.album()]
        with self.assertRaises(tdl.TdlError):
            self.download_tdl(self.album(), {10: copies, 11: []})
        self.assertFalse(list(self.library.rglob("*.cbz")))

    def test_empty_thread_cannot_publish_two_covers(self):
        with self.assertRaises(tdl.TdlError):
            self.download_tdl(self.album(), {10: [], 11: []})
        self.assertFalse(list(self.library.rglob("*.jpg")))

    def test_long_download_log_keeps_early_auth_and_fallback_signals(self):
        for signal in ("SESSION_REVOKED", "CHANNEL_PRIVATE", "TAKEOUT_INIT_DELAY"):
            proc = mock.Mock(stdout=io.StringIO(signal + "\n" + "progress\n" * 400))
            proc.wait.return_value = 1
            with mock.patch.object(tdl.subprocess, "Popen", return_value=proc), \
                 mock.patch.object(tdl, "_remember_session"):
                if signal == "SESSION_REVOKED":
                    with self.assertRaises(tdl.NotLoggedInError):
                        tdl._run_tdl(Path("tdl.exe"), ["dl"], proxy="", cwd=self.root)
                else:
                    code, output = tdl._run_tdl(Path("tdl.exe"), ["dl"], proxy="", cwd=self.root)
                    self.assertIn(signal, output)
                    self.assertLessEqual(len(output.splitlines()), 259)

    def test_malformed_first_anchor_does_not_abort_second(self):
        replies = [{"id": i, "file": "p.jpg"} for i in range(40, 50)]
        self.options.include_cover = False
        result = self.download_tdl(self.album(), {10: "broken", 11: replies})
        self.assertEqual(result.image_count, 10)
        self.assertEqual(self.calls, [10, 11])

    def test_cancel_before_process_does_not_launch_tdl(self):
        cancel = threading.Event()
        cancel.set()
        with mock.patch.object(tdl.subprocess, "Popen") as popen:
            with self.assertRaises(tdl.TdlError):
                tdl._run_tdl(Path("tdl.exe"), ["dl"], proxy="", cwd=self.root, cancel_event=cancel)
            popen.assert_not_called()

    def test_telegraph_quota_includes_telegram_prefix_even_without_prior_tick(self):
        page = telegraph.TelegraphPage("https://graph.org/demo-01", "graph.org", "demo-01", "book",
                                       image_urls=[f"https://graph.org/file/{i}.jpg" for i in range(4)])
        with mock.patch.object(telegraph, "fetch_telegraph_page", return_value=page), \
             mock.patch.object(telegraph, "_http_get_bytes", return_value=(jpg(6), "image/jpeg")):
            state = telegraph.download_telegraph_images(
                [page.url], self.library, base_files=2, quota_guard=tdl.QuotaGuard(max_download_files=3))
        self.assertTrue(state.quota_stopped)
        self.assertEqual(state.downloaded_images, 1)

    def test_http_response_with_short_content_length_is_retried(self):
        response = io.BytesIO(b"truncated")
        response.headers = {"Content-Length": "2048"}
        with self.assertRaises(OSError):
            telegraph._http_get_bytes(Obj(open=lambda *a, **k: response), "https://graph.org/test", timeout=2)

    def telethon_client(self, replies, transfer, post=None):
        class Client:
            def __init__(self, *args, **kwargs):
                pass

            async def connect(self):
                pass

            async def disconnect(self):
                pass

            async def is_user_authorized(self):
                return True

            async def get_entity(self, name):
                return Obj(title="channel")

            async def get_messages(self, entity, ids):
                return post or Obj(id=10, raw_text="title")

            async def iter_messages(self, entity, reply_to, **kwargs):
                for r in (replies() if callable(replies) else replies):
                    yield r

            async def download_media(self, msg, file, progress_callback=None):
                await transfer(msg, Path(file))
                return file
        return mock.patch("telethon.TelegramClient", Client)

    def test_telethon_comment_flood_wait_retries_same_anchor(self):
        from telethon.errors import FloodWaitError
        order = []

        def replies():
            order.append("scan")
            if len(order) == 1:
                raise FloodWaitError(request=None, capture=7)
            return [Obj(id=21, photo=True)]

        async def transfer(msg, path):
            path.write_bytes(jpg(msg.id))

        async def sleep(seconds, cancel):
            order.append(seconds)

        with self.telethon_client(replies, transfer), \
             mock.patch.object(tl, "_async_cancellable_sleep", new=sleep):
            result = tl.download_comic_with_telethon(**self.args)
        self.assertEqual(order, ["scan", 8, "scan"])
        self.assertEqual(result.image_count, 1)

    def test_telethon_button_body_survives_two_preview_replies(self):
        post = Obj(id=10, buttons=[[Obj(url="https://graph.org/demo-01")]])

        async def transfer(msg, path):
            path.write_bytes(jpg(msg.id))

        def article(urls, raw, **kwargs):
            for i in range(30, 35):
                (raw / f"{i}_tgph.jpg").write_bytes(jpg(i))
            return telegraph.TelegraphDownloadStats(expected_images=5, downloaded_images=5)

        with self.telethon_client([Obj(id=i, photo=True) for i in (21, 22)], transfer, post), \
             mock.patch.object(tl, "download_telegraph_images", side_effect=article):
            result = tl.download_comic_with_telethon(**self.args)
        self.assertEqual(result.image_count, 7)
        self.assertEqual(result.source_kind, "telegram+telegraph")

    def test_telethon_flood_wait_blocks_the_next_queued_message(self):
        from telethon.errors import FloodWaitError

        self.options.limit = 1
        order = []

        async def transfer(msg, path):
            order.append(msg.id)
            if len(order) == 1:
                raise FloodWaitError(request=None, capture=7)
            path.write_bytes(jpg(msg.id))

        async def sleep(seconds, cancel):
            await asyncio.sleep(0.01)
            order.append("ready")

        with self.telethon_client([Obj(id=i, photo=True) for i in (21, 22)], transfer), \
             mock.patch.object(tl, "_async_cancellable_sleep", new=sleep):
            result = tl.download_comic_with_telethon(**self.args)
        self.assertEqual(result.image_count, 2)
        self.assertEqual(order[:2], [21, "ready"])

    def test_telegraph_long_album_does_not_submit_all_requests_on_cancel(self):
        page = telegraph.TelegraphPage("https://graph.org/demo-01", "graph.org", "demo-01", "book",
                                       image_urls=[f"https://graph.org/file/{i}.jpg" for i in range(350)])
        stop = threading.Event()
        from concurrent.futures import ThreadPoolExecutor

        class Pool(ThreadPoolExecutor):
            submitted = 0

            def submit(self, *args, **kwargs):
                Pool.submitted += 1
                return super().submit(*args, **kwargs)

        def get(*a, **k):
            stop.set()
            return jpg(1), "image/jpeg"

        with mock.patch.object(telegraph, "fetch_telegraph_page", return_value=page), \
             mock.patch.object(telegraph, "_http_get_bytes", side_effect=get), \
             mock.patch.object(telegraph.concurrent.futures, "ThreadPoolExecutor", Pool):
            with self.assertRaises(telegraph.TelegraphError):
                telegraph.download_telegraph_images([page.url], self.library, cancel_event=stop, concurrency=3)
        self.assertLessEqual(Pool.submitted, 6)

    def test_telegraph_oversize_response_is_bounded_even_without_user_quota(self):
        response = io.BytesIO(b"123456789")
        response.headers = {}
        with mock.patch.object(telegraph, "MAX_RESPONSE_BYTES", 8, create=True):
            with self.assertRaises(OSError):
                telegraph._http_get_bytes(Obj(open=lambda *a, **k: response), "https://graph.org/test", timeout=2)

class LibraryWorkflowTests(TempTest):
    def setUp(self):
        super().setUp()
        self.lib = ComicLibrary(self.library)

    def test_unrelated_files_or_previews_cannot_cause_a_download_skip(self):
        folder = self.library / "old"
        folder.mkdir()
        (folder / "cover.jpg").write_bytes(jpg(1))
        (folder / "debug.log").write_bytes(b"unrelated")
        (folder / "video.mp4.tmp").write_bytes(b"in progress")
        rec = self.lib.record_comic(title="old", folder_path=folder, page_count=9)
        self.assertFalse(self.lib.available_source(rec))
        (folder / "p03.jpg").write_bytes(jpg(3))
        self.assertTrue(self.lib.available_source(rec))

    def test_folder_page_turn_reuses_order_and_invalidates_on_change(self):
        import os
        from src import library
        folder = self.library / "pages"
        folder.mkdir()
        for i in [2, 10]:
            (folder / f"{i}.jpg").write_bytes(jpg(i))
        rec = self.lib.record_comic(title="images", folder_path=folder)
        with mock.patch.object(library, "_natural_page_sort_key", wraps=library._natural_page_sort_key) as key:
            self.assertEqual(self.lib.read_comic_page_bytes(rec.id, 0)[0], jpg(2))
            self.assertEqual(self.lib.read_comic_page_bytes(rec.id, 1)[0], jpg(10))
            self.assertLessEqual(key.call_count, 2)
        stamp = folder.stat().st_mtime_ns
        (folder / "1.jpg").write_bytes(jpg(1))
        os.utime(folder, ns=(stamp, stamp + 2_000_000_000))
        self.assertEqual(self.lib.read_comic_page_bytes(rec.id, 0)[0], jpg(1))

    def test_bulk_channel_and_saved_dedup_share_one_connection_per_scan(self):
        rec = self.lib.record_comic(chat="Test_abc", post_id=20, page_count=9, title="book")
        self.lib.record_comic(chat="saved", post_id=12, page_count=3, title="saved")
        data = {"id": 12345678, "messages": [{"id": i, "file": "a.jpg"} for i in range(1, 61)]}
        with mock.patch.object(self.lib, "_connect", wraps=self.lib._connect) as connect:
            posts = channels.extract_channel_posts(data, "test_abc", library=self.lib, limit=60)
            saved = channels.extract_saved_messages(data, library=self.lib, limit=60)
        self.assertEqual([p["existing_comic_id"] for p in posts if p["already_downloaded"]], [rec.id])
        self.assertEqual([p["url"] for p in saved if p["already_downloaded"]], ["tg://saved/12"])
        self.assertLessEqual(connect.call_count, 2)

    def test_missing_or_outside_artifact_not_treated_as_local_by_channel(self):
        self.lib.record_comic(chat="test_abc", post_id=13, title="lost", cbz_path=self.library / "missing.cbz")
        outside = self.root / "other.pdf"
        outside.write_bytes(b"unrelated")
        self.lib.record_comic(chat="test_abc", post_id=14, title="outside", pdf_path=outside)
        data = {"messages": [{"id": i, "file": "a.jpg"} for i in [13, 14]]}
        posts = channels.extract_channel_posts(data, "test_abc", library=self.lib)
        self.assertEqual(len(posts), 2)
        self.assertFalse(any(p["already_downloaded"] for p in posts))

    def test_upsert_path_does_not_resolve_every_unrelated_book(self):
        from src import library
        with self.lib._connect() as conn:
            conn.executemany("INSERT INTO comics(id,title,folder_path,created_at,updated_at) VALUES (?,?,?,0,0)",
                             [(str(i), "title", str(self.library / str(i))) for i in range(50)])
        with mock.patch.object(library, "_norm_path_key", wraps=library._norm_path_key) as norm:
            entry = self.lib.record_comic(title="new", folder_path=self.library / "new")
            same = self.lib.record_comic(title="rename", folder_path=self.library / "new")
        self.assertEqual(same.id, entry.id)
        self.assertLess(norm.call_count, 12)

    def test_trial_status_only_materializes_possible_trial_rows(self):
        with self.lib._connect() as conn:
            conn.executemany("INSERT INTO comics(id,title,chat,created_at,updated_at) VALUES (?,?,?,0,0)",
                             [(str(i), "title", "abc") for i in range(80)])
        self.lib.record_comic(title="tag", tags=[trial.TRIAL_TAG])
        self.lib.record_comic(title="live", source_url=trial.LIVE_TRIAL_TELEGRAPH_URL)
        self.lib.record_comic(title="chat", chat=trial.TRIAL_CHAT)
        with mock.patch.object(self.lib, "_row_to_record", wraps=self.lib._row_to_record) as convert:
            self.assertEqual(trial.count_trial_items(self.lib)["trial_count"], 3)
        self.assertLessEqual(convert.call_count, 3)

    def test_subscription_gap_pages_are_deduped_and_backlog_is_oldest_first(self):
        store = subscriptions.SubscriptionStore(self.root)
        store.add_subscription("test_abc", last_seen_post_id=100)
        pages = {None: [106, 105], 105: [105, 104, 103], 103: [102, 101], 101: [100]}

        def fetch(*args, **kwargs):
            ids = pages[kwargs.get("before_id")]
            return {"posts": [{"post_id": pid, "already_downloaded": pid == 102} for pid in ids],
                    "oldest_post_id": min(ids), "has_more": min(ids) > 100}

        with mock.patch.object(subscriptions, "fetch_channel_posts", side_effect=fetch):
            result = store.check_updates(limit_per_channel=2, advance_cursor=True)
            self.assertEqual([p["post_id"] for p in result["new_posts"]], [103, 101])
            self.assertEqual(store.get_subscription("test_abc")["last_seen_post_id"], 103)
            result = store.check_updates(limit_per_channel=2, advance_cursor=True)
            self.assertEqual([p["post_id"] for p in result["new_posts"]], [105, 104])

    def test_stalled_pagination_cannot_advance_or_overwrite_cursor(self):
        store = subscriptions.SubscriptionStore(self.root)
        store.add_subscription("test_abc", last_seen_post_id=10)
        repeated = {"posts": [{"post_id": 50}], "has_more": True, "oldest_post_id": 50}
        with mock.patch.object(subscriptions, "fetch_channel_posts", return_value=repeated):
            result = store.check_updates(advance_cursor=True)
        self.assertTrue(result["errors"])
        self.assertEqual(store.get_subscription("test_abc")["last_seen_post_id"], 10)

    def test_cursor_only_save_cannot_roll_back_a_newer_tab(self):
        store = subscriptions.SubscriptionStore(self.root)
        store.add_subscription("test_abc", last_seen_post_id=40)
        store.add_subscription("test_abc", last_seen_post_id=23)
        self.assertEqual(store.get_subscription("test_abc")["last_seen_post_id"], 40)

class ReaderPackagingTests(TempTest):
    def test_same_named_cbz_members_keep_distinct_pages_and_cache(self):
        import warnings
        lib = ComicLibrary(self.library)
        archive = self.library / "same.cbz"
        with warnings.catch_warnings(), zipfile.ZipFile(archive, "w") as zf:
            warnings.filterwarnings("ignore", message="Duplicate name")
            zf.writestr("001.jpg", jpg(1))
            zf.writestr("001.jpg", jpg(2))
        rec = lib.record_comic(title="same", cbz_path=archive)
        self.assertEqual([lib.read_comic_page_bytes(rec.id, i)[0] for i in (0, 1)], [jpg(1), jpg(2)])
        pages = lib.get_comic_pages(rec.id, extract_cbz=True)
        self.assertEqual([p.read_bytes() for p in pages], [jpg(1), jpg(2)])

    def test_oversized_cbz_member_never_reaches_thumbnail_or_disk_cache(self):
        from src import library
        lib = ComicLibrary(self.library)
        archive = self.library / "large.cbz"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("001.jpg", jpg(1))
        with mock.patch.object(library, "MAX_CBZ_PAGE_BYTES", 128, create=True):
            rec = lib.record_comic(title="large", cbz_path=archive)
            self.assertFalse(rec.thumb_path)
            self.assertIsNone(lib.read_comic_page_bytes(rec.id, 0))
            self.assertEqual(lib.get_comic_pages(rec.id, extract_cbz=True), [])

    def test_epub_chapter_cache_reuses_spine_isolated_from_client_and_invalidates(self):
        path = self.root / "book.epub"

        def create(label):
            with zipfile.ZipFile(path, "w") as zf:
                zf.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>')
                zf.writestr("book.opf", '<package><metadata><title>Book</title></metadata><manifest>'
                            '<item id="c" href="one.xhtml" media-type="application/xhtml+xml"/>'
                            '<item id="d" href="two.xhtml" media-type="application/xhtml+xml"/></manifest>'
                            '<spine><itemref idref="c"/><itemref idref="d"/></spine></package>')
                zf.writestr("one.xhtml", f"<html><body><h1>{label}</h1></body></html>")
                zf.writestr("two.xhtml", "<html><body><h1>Second</h1><p>new text</p></body></html>")

        create("First")
        with mock.patch.object(epub_reader, "_sniff_chapter_title", wraps=epub_reader._sniff_chapter_title) as sniff:
            ch = epub_reader.list_epub_chapters(path)
            ch[0]["title"] = "modified"
            page = epub_reader.read_epub_chapter_with_info(path, 1)
            self.assertEqual(page["chapters"][0]["title"], "First")
            self.assertIn("new text", page["chapter"]["text"])
            self.assertEqual(sniff.call_count, 2)
            create("Replacement")
            self.assertEqual(epub_reader.list_epub_chapters(path)[0]["title"], "Replacement")

    def test_packaging_preserves_old_timestamps_in_files_but_allows_early_zip_dates(self):
        import os
        folder = self.root / "book"
        folder.mkdir()
        page = folder / "1.jpg"
        page.write_bytes(jpg(2))
        os.utime(page, (86400, 86400))
        result = packager.repackage_folder(folder, make_cbz=True)
        with zipfile.ZipFile(result.cbz_path) as zf:
            self.assertEqual(zf.read("1.jpg"), jpg(2))
            self.assertEqual(zf.getinfo("1.jpg").date_time[0], 1980)
        self.assertEqual(page.stat().st_mtime, 86400)

    def test_large_media_staged_by_engine_is_not_copied_on_same_drive(self):
        self.library.mkdir()
        tmp = self.library / ".download"
        tmp.mkdir()
        raw = tmp / "raw_comments"
        raw.mkdir()
        media = raw / "55_episode.mp4"
        media.write_bytes(b"completed")
        opts = tdl.DownloadOptions(output_dir=self.library, make_cbz=False)
        with mock.patch.object(packager.shutil, "copy2", wraps=packager.shutil.copy2) as copies:
            result = tdl.classify_and_package_comic(
                project_root=self.root, link=parser.parse_any_link("https://t.me/test_abc/10"), opts=opts,
                raw_title="Video", caption="", channel="abc", raw_comments_dir=raw, raw_cover_dir=None,
                source_kind="telegram", engine_used="tdl", expected_pages=1, downloaded_pages=1)
        self.assertEqual(result.video_count, 1)
        self.assertEqual(copies.call_count, 0)
        self.assertEqual(next(result.folder_path.glob("*.mp4")).read_bytes(), b"completed")

    def test_failed_copy_does_not_publish_partial_video_as_complete(self):
        raw = self.root / "raw"
        raw.mkdir()
        media = raw / "20_episode.mp4"
        media.write_bytes(b"completed")

        def interrupted(src, dst, *a, **k):
            Path(dst).write_bytes(b"half")
            raise OSError("simulated device error")

        with mock.patch.object(packager.shutil, "copy2", side_effect=interrupted):
            with self.assertRaises(OSError):
                packager.organize_and_package(output_root=self.library, title="movie", post_id=9,
                                              comment_raw_dir=raw)
        self.assertFalse(list(self.library.rglob("*.mp4")))
        self.assertFalse(list(self.library.rglob("*.tmp")))
        self.assertEqual(media.read_bytes(), b"completed")

class PersistenceTests(TempTest):
    def test_batch_enqueue_saves_once_before_dispatch_and_preserves_order(self):
        with mock.patch.object(jobs, "detect_windows_proxy", return_value=""):
            cfg = jobs.ConfigStore(self.root)
        cfg.update({"output_dir": str(self.library)})
        manager = jobs.JobManager(self.root, cfg, ComicLibrary(self.library))
        links = [parser.parse_any_link(f"https://t.me/test_abc/{i}") for i in range(1, 81)]
        def check_history(item):
            self.assertTrue(manager.history_path.is_file())
        with mock.patch.object(manager, "_write_history", wraps=manager._write_history) as save, \
             mock.patch.object(manager._queue, "put", side_effect=check_history) as put:
            created = manager.enqueue_many(links, overrides={"engine": "tdl"})
        save.assert_called_once()
        self.assertEqual([call.args[0][1] for call in put.call_args_list], links)
        self.assertEqual([s.post_id for s in created], list(range(1, 81)))
        history = json.loads(manager.history_path.read_text(encoding="utf8"))
        self.assertEqual([row["post_id"] for row in history], list(range(80, 0, -1)))
        self.assertTrue(all(row["engine"] == "tdl" for row in history))

    def test_category_save_failure_keeps_previous_valid_rules_and_removes_temp(self):
        from src.categorizer import save_category_rules
        target = self.root / "categories.json"
        target.write_text('{"version": 1}', encoding="utf8")
        with mock.patch("os.replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            save_category_rules(target)
        self.assertEqual(json.loads(target.read_text(encoding="utf8")), {"version": 1})
        self.assertEqual(list(self.root.iterdir()), [target])


class SystemTests(TempTest):
    def test_clipboard_uses_handle_size_even_without_nul_terminator(self):
        import ctypes
        text = "漫画链接"
        buf = ctypes.create_unicode_buffer(text + "must-not-be-read")
        user = mock.Mock()
        user.GetClipboardData.return_value = 2 ** 42
        kernel = mock.Mock()
        kernel.GlobalLock.return_value = ctypes.addressof(buf)
        kernel.GlobalSize.return_value = len(text) * ctypes.sizeof(ctypes.c_wchar)
        with mock.patch.object(clipboard_watch, "_get_win32_clipboard_dlls", return_value=(user, kernel)):
            self.assertEqual(clipboard_watch.read_windows_clipboard_text(), text)
        kernel.GlobalUnlock.assert_called_once_with(2 ** 42)
        user.CloseClipboard.assert_called_once()

    def test_empty_or_corrupt_telethon_session_is_not_reported_as_logged_in(self):
        session = tl.get_telethon_session_path(self.root).with_suffix(".session")
        session.parent.mkdir()
        session.touch()
        self.assertFalse(tl.is_telethon_logged_in(self.root))
        session.write_bytes(b"not sqlite")
        self.assertFalse(tl.is_telethon_logged_in(self.root))
        session.unlink()
        db = sqlite3.connect(session)
        with db:
            db.execute("CREATE TABLE sessions(auth_key BLOB)")
            db.execute("INSERT INTO sessions VALUES (NULL)")
        db.close()
        self.assertFalse(tl.is_telethon_logged_in(self.root))

    def test_diagnostics_never_claim_remote_auth_for_offline_telethon(self):
        with mock.patch.object(trial, "tdl_login_state", return_value="logged_out"), \
             mock.patch.object(trial, "is_telethon_logged_in", return_value=True):
            info = trial._check_login(self.root, "")
        self.assertEqual(info["status"], "warn")
        self.assertIn("验证", info["detail"])

    def test_range_with_extreme_digits_fails_closed(self):
        self.assertEqual(server._parse_single_byte_range("bytes=1-" + "9" * 5000, 1024), (None, False))
