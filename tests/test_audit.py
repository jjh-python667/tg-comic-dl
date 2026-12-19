from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from src import channels, jobs, packager, server, tdl_engine as tdl, telegraph, telethon_engine
from src.library import ComicLibrary
from src.parser import extract_cover_info, parse_any_link, sanitize_filename


def jpeg(n):
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (n * 7 % 256, n * 17 % 256, n * 43 % 256)).save(buf, "JPEG")
    return buf.getvalue()


class AuditTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lib = self.root / "library"
        self.bin = self.root / "bin" / "tdl.exe"
        self.bin.parent.mkdir()
        self.bin.touch()
        self.storage = self.root / "storage"
        self.storage.mkdir()
        self.link = parse_any_link("https://t.me/comic_example/10")
        self.options = tdl.DownloadOptions(output_dir=self.lib)
        self.args = dict(project_root=self.root, link=self.link, opts=self.options,
                         log=lambda s: None, on_progress=lambda s, p: None)
        for patch in (mock.patch.object(tdl, "get_tdl_data_dir", return_value=self.storage),
                      mock.patch.object(tdl, "_session_cache", None),
                      mock.patch.object(jobs, "DEFAULT_LIBRARY_ROOT", self.lib),
                      mock.patch.object(jobs, "detect_windows_proxy", return_value="")):
            patch.start()
            self.addCleanup(patch.stop)

    def test_missing_tdl_offers_setup_before_checking_any_session(self):
        self.bin.unlink()
        with mock.patch.object(tdl.shutil, "which", return_value=None):
            self.assertEqual(tdl.tdl_login_state(self.root, ""), "missing")
            with self.assertRaisesRegex(tdl.TdlError, "setup[.]ps1"):
                tdl.find_tdl_binary(self.root)

    def test_auth_is_not_storage_size_and_errors_are_distinct(self):
        (self.storage / "another_namespace").write_bytes(bytes(65536))
        with mock.patch.object(tdl, "_run_tdl") as run:
            self.assertFalse(tdl.is_tdl_probably_logged_in(self.root))
            run.assert_not_called()
            db = self.storage / "default"
            db.write_bytes(bytes(65536))
            run.side_effect = tdl.NotLoggedInError("尚未登录")
            self.assertFalse(tdl.is_tdl_probably_logged_in(self.root))
            self.assertEqual(tdl.tdl_login_state(self.root, ""), "logged_out")
            for call in (channels.list_subscribed_chats, channels.fetch_saved_messages,
                         lambda p: channels.fetch_channel_posts(p, "comic_example"),
                         lambda p: tdl.download_comic_with_tdl(**self.args)):
                with self.assertRaises(tdl.NotLoggedInError):
                    call(self.root)
            self.assertEqual(run.call_count, 1)
            run.side_effect = None
            run.return_value = (0, "")
            self.assertTrue(tdl.verify_tdl_session(self.root, "")[0])
            self.assertTrue(tdl.is_tdl_probably_logged_in(self.root))
            self.assertEqual(tdl.tdl_login_state(self.root, ""), "logged_in")
            self.assertEqual(run.call_count, 2)
            self.assertIsNone(tdl._cached_session("http://127.0.0.1:7897"))
            db.write_bytes(b"changed")
            run.return_value = (1, "proxy offline")
            self.assertFalse(tdl.is_tdl_probably_logged_in(self.root))
            self.assertEqual(tdl.tdl_login_state(self.root, ""), "unknown")
            tdl.require_tdl_session("")
            db.unlink()
            self.assertEqual(tdl.tdl_login_state(self.root, ""), "logged_out")

    def test_single_background_probe_and_expiry(self):
        (self.storage / "default").write_bytes(b"x")
        entered, release = threading.Event(), threading.Event()

        def check(*args, **kwargs):
            entered.set()
            release.wait(3)
            return 0, ""

        with mock.patch.object(tdl, "_run_tdl", side_effect=check) as run:
            self.assertEqual(tdl.tdl_login_state(self.root, ""), "checking")
            self.assertTrue(entered.wait(2))
            for _ in range(10):
                self.assertEqual(tdl.tdl_login_state(self.root, ""), "checking")
            release.set()
            for _ in range(200):
                if not tdl._probe_pending:
                    break
                time.sleep(0.01)
            self.assertEqual(tdl.tdl_login_state(self.root, ""), "logged_in")
            self.assertEqual(run.call_count, 1)
            with mock.patch.object(tdl.time, "monotonic", return_value=time.monotonic() + 301):
                self.assertIsNone(tdl._cached_session(""))

    def test_process_timeout_and_revoked_session(self):
        (self.storage / "default").write_bytes(b"x")
        for command, error in (("import time; time.sleep(15)", tdl.TdlError),
                               ("print('SESSION_REVOKED'); exit(1)", tdl.NotLoggedInError)):
            before = time.monotonic()
            with self.assertRaises(error):
                tdl._run_tdl(Path(sys.executable), ["-c", command], cwd=self.root, proxy="", timeout=1)
            self.assertLess(time.monotonic() - before, 5)
        self.assertEqual(tdl._cached_session(""), "logged_out")

    def test_login_windows_use_literal_arguments(self):
        proxy = "http://localhost:1234"
        with mock.patch("subprocess.Popen") as popen:
            tdl.launch_tdl_login_terminal(self.root, proxy, "desktop")
            telethon_engine.launch_telethon_login_terminal(self.root, "100", "hash", proxy)
        for call in popen.call_args_list:
            argv = call.args[0]
            self.assertNotIn("cmd.exe", argv)
            self.assertEqual(argv[-2:], ["--proxy", proxy])
            self.assertFalse(call.kwargs.get("shell"))

    def test_repeated_covers_fail_with_and_without_dedup(self):
        pages, covers = self.root / "pages", self.root / "covers"
        for directory in (pages, covers):
            directory.mkdir()
            for i in (1, 2):
                (directory / f"{i}_p.jpg").write_bytes(jpeg(i))
        for enabled in (True, False):
            self.options.dedup_images = enabled
            with self.assertRaisesRegex(tdl.TdlError, "封面"):
                tdl.classify_and_package_comic(
                    project_root=self.root, link=self.link, opts=self.options, raw_title="预览",
                    caption="", channel="example", raw_comments_dir=pages, raw_cover_dir=covers,
                    source_kind="telegram", engine_used="tdl", expected_pages=2, downloaded_pages=2,
                )
            self.assertFalse(list(self.lib.rglob("*.cbz")))
            self.assertFalse(list(self.lib.rglob("*.jpg")))

    def test_repeated_titles_do_not_overwrite_archives_or_folders(self):
        pages = self.root / "pages"
        pages.mkdir()
        (pages / "1.jpg").write_bytes(jpeg(1))
        self.lib.mkdir()
        old = self.lib / "Title.cbz"
        old.write_bytes(b"unrelated")
        args = dict(output_root=self.lib, title="Title", post_id=10, comment_raw_dir=pages)
        results = [packager.organize_and_package(keep_folder=i != 0, **args) for i in range(3)]
        self.assertEqual(old.read_bytes(), b"unrelated")
        self.assertEqual(len({r.cbz_path for r in results}), 3)
        self.assertTrue(all(r.cbz_path.is_file() for r in results))
        self.assertNotEqual(results[1].folder_path, results[2].folder_path)
        self.assertEqual(sanitize_filename("NUL.txt"), "comic")

    def test_adjacent_popular_post_does_not_supplant_known_thread(self):
        messages = [{"id": i, "date": 1000 + i, "text": "title", "file": "cover.jpg",
                     "raw": {"Replies": {"Comments": True, "Replies": i}}} for i in (10, 11)]
        info = extract_cover_info({"messages": messages}, 10, "fallback")
        self.assertEqual(info.reply_anchor_ids, [10])
        self.assertEqual(info.expected_replies, 10)

    def test_album_sparse_first_anchor_and_one_decode_per_page(self):
        (self.storage / "default").write_bytes(b"x")
        anchors = []

        def fake_run(binary, args, **kwargs):
            if args[0] == "dl":
                entries = json.loads(Path(args[args.index("-f") + 1]).read_text(encoding="utf8"))
                for m in entries["messages"]:
                    (Path(args[args.index("-d") + 1]) / f"{m['id']}_p.jpg").write_bytes(jpeg(m["id"]))
                return 0, ""
            if "--reply" in args:
                anchors.append(int(args[args.index("--reply") + 1]))
                ids = [31, 32] if anchors[-1] == 10 else range(101, 143)
                messages = [{"id": i, "file": "page.jpg"} for i in ids]
            else:
                messages = [{"id": i, "file": "cover.jpg", "raw": {"GroupedID": 12}} for i in (10, 11)]
            Path(args[-1]).write_text(json.dumps({"id": 500, "messages": messages}), encoding="utf8")
            return 0, ""

        with mock.patch.object(tdl, "_run_tdl", side_effect=fake_run), \
             mock.patch.object(packager, "_inspect_image", wraps=packager._inspect_image) as inspect:
            result = tdl.download_comic_with_tdl(**self.args)
        self.assertEqual(anchors, [10, 11])
        self.assertEqual((result.cover_count, result.image_count), (2, 42))
        self.assertEqual(inspect.call_count, 44)
        self.assertFalse(result.incomplete_reason)
        self.options.max_download_files = 43
        anchors.clear()
        with mock.patch.object(tdl, "_run_tdl", side_effect=fake_run):
            limited = tdl.download_comic_with_tdl(**self.args)
        self.assertEqual((limited.cover_count, limited.image_count, limited.saved_item_count), (1, 42, 43))

    def test_export_private_error_preserved(self):
        (self.storage / "default").write_bytes(b"x")
        with mock.patch.object(tdl, "_run_tdl", return_value=(1, "CHANNEL_PRIVATE")):
            with self.assertRaises(tdl.PrivateDiscussionError):
                tdl.download_comic_with_tdl(**self.args)

    def test_partial_or_quota_result_does_not_poison_dedup(self):
        config = jobs.ConfigStore(self.root)
        manager = jobs.JobManager(self.root, config)
        manager.batch_cooldown_sec = 0
        raw = self.root / "raw"
        raw.mkdir()
        (raw / "1.jpg").write_bytes(jpeg(1))
        for stopped in (False, True):
            result = tdl.classify_and_package_comic(
                project_root=self.root, link=self.link, opts=self.options, raw_title="partial",
                caption="", channel="example", raw_comments_dir=raw, raw_cover_dir=None,
                source_kind="telegram", engine_used="tdl", expected_pages=40, downloaded_pages=1,
                quota_stopped=stopped,
            )
            with mock.patch.object(manager, "_run_download", return_value=result):
                job = manager.enqueue(self.link)
                manager.wait_idle()
            state = manager.get_job(job.id)
            self.assertEqual(state["status"], "stopped_quota" if stopped else "error")
            self.assertTrue(state["comic_id"])
            self.assertIsNone(manager.get_library().find_by_source(self.link.chat, self.link.post_id))
            if not stopped:
                self.assertIn("1/40", state["error"])

    def test_old_cover_only_record_is_retryable_across_workflows(self):
        manager = jobs.JobManager(self.root, jobs.ConfigStore(self.root))
        library = manager.get_library()
        folder = self.lib / "old"
        folder.mkdir()
        for n in (1, 2):
            (folder / f"000_cover_{n:02d}.jpg").write_bytes(jpeg(n))
        rec = library.record_comic(title="old", folder_path=folder, chat=self.link.chat, post_id=10)
        self.assertTrue(rec.is_cover_only)
        self.assertEqual(manager.check_duplicates([self.link]), [])
        self.assertFalse(channels._lookup_library_match(library, [self.link.chat], [10])[0])
        with mock.patch.object(manager, "_run_download", side_effect=tdl.TdlError("retry")) as run:
            manager.enqueue(self.link)
            manager.wait_idle()
            run.assert_called_once()

    def test_telethon_tries_sibling_and_keeps_failed_video_out_of_package(self):
        self.options.telethon_api_id = "1234"
        self.options.telethon_api_hash = "test"
        self.options.media_mode = "video"
        self.options.include_cover = False
        post = SimpleNamespace(id=10, grouped_id=3, photo=True, raw_text="https://telegra.ph/title-01")
        sibling = SimpleNamespace(id=11, grouped_id=3, photo=True)
        visited = []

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
                return SimpleNamespace(title="channel")

            async def get_messages(self, entity, ids):
                return [post, sibling] if isinstance(ids, list) else post

            async def iter_messages(self, entity, reply_to, **kwargs):
                visited.append(reply_to)
                if reply_to == 10:
                    yield SimpleNamespace(id=20, raw_text="text only")
                else:
                    for mid in (21, 22):
                        yield SimpleNamespace(id=mid, file=SimpleNamespace(name=f"episode{mid}.mp4"),
                                              document=SimpleNamespace(mime_type="video/mp4"))

            async def download_media(self, msg, file, progress_callback=None):
                Path(file).write_bytes(b"complete" if msg.id == 21 else b"partial")
                if msg.id == 22:
                    raise RuntimeError("transfer interrupted")
                return file

        with mock.patch("telethon.TelegramClient", Client), \
             mock.patch.object(telethon_engine, "TELETHON_RETRY_BACKOFF_BASE", 0), \
             mock.patch.object(telethon_engine, "download_telegraph_images") as tele:
            result = telethon_engine.download_comic_with_telethon(**self.args)
        tele.assert_not_called()
        self.assertEqual(visited, [10, 11])
        self.assertEqual(result.video_count, 1)
        self.assertIn("1/2", result.incomplete_reason)
        self.assertEqual([p.read_bytes() for p in self.lib.rglob("*.mp4")], [b"complete"])

    def test_telegraph_corrupt_response_retried_and_byte_limit_bounded(self):
        page = telegraph.TelegraphPage("https://graph.org/test-01", "graph.org", "test-01", "title",
                                       image_urls=["https://graph.org/file/a.jpg"])
        with mock.patch.object(telegraph, "fetch_telegraph_page", return_value=page):
            responses = [(b"broken", "image/jpeg"), (jpeg(1), "image/jpeg")]
            with mock.patch.object(telegraph, "_http_get_bytes", side_effect=responses) as fetch:
                stats = telegraph.download_telegraph_images([page.url], self.lib, retry_backoff_base=0)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(stats.downloaded_images, 1)
            self.assertFalse(list(self.lib.glob("*.tmp")))

            guard = tdl.QuotaGuard(max_download_gb=150 / tdl.BYTES_PER_GB, base_bytes=50)
            response = io.BytesIO(jpeg(2))
            response.headers = {}
            with mock.patch.object(telegraph, "build_urllib_proxy_opener") as opener, \
                 mock.patch.object(response, "read", wraps=response.read) as read:
                opener.return_value.open.return_value = response
                stats = telegraph.download_telegraph_images([page.url], self.root / "small", quota_guard=guard)
                read.assert_called_once_with(101)
            self.assertTrue(stats.quota_stopped)
            self.assertEqual(stats.downloaded_images, 0)
            self.assertEqual(list((self.root / "small").iterdir()), [])

    def test_telegraph_failure_does_not_succeed_as_two_previews(self):
        (self.storage / "default").write_bytes(b"x")

        def fake_run(binary, args, **kwargs):
            if args[0] == "dl":
                for i in (20, 21):
                    (Path(args[args.index("-d") + 1]) / f"{i}_p.jpg").write_bytes(jpeg(i))
            else:
                messages = [{"id": 10, "text": "https://graph.org/chapter-01"}]
                if "--reply" in args:
                    messages = [{"id": i, "file": "preview.jpg"} for i in (20, 21)]
                Path(args[-1]).write_text(json.dumps({"id": 100, "messages": messages}), encoding="utf8")
            return 0, ""

        with mock.patch.object(tdl, "_run_tdl", side_effect=fake_run), \
             mock.patch.object(telegraph, "fetch_telegraph_page", side_effect=telegraph.TelegraphError("offline")):
            with self.assertRaisesRegex(tdl.TdlError, "Telegraph"):
                tdl.download_comic_with_tdl(**self.args)
        self.assertFalse(self.lib.exists())

    def test_cli_session_quota_spans_links_and_auto_falls_back(self):
        config = jobs.ConfigStore(self.root)
        config.update({"telethon_api_id": "100", "telethon_api_hash": "test"})
        urls = [f"https://t.me/comic_example/{i}" for i in (10, 11, 12)]
        bases = []

        def runner(**kwargs):
            bases.append(kwargs["quota_guard"].base_files)
            return SimpleNamespace(saved_item_count=2, downloaded_bytes=200,
                                   quota_stopped=False, incomplete_reason="")

        with mock.patch.object(server, "PROJECT_ROOT", self.root), \
             mock.patch.object(server, "is_telethon_logged_in", return_value=True), \
             mock.patch.object(server, "download_comic_with_tdl", side_effect=tdl.NotLoggedInError()), \
             mock.patch.object(server, "download_comic_with_telethon", side_effect=runner):
            self.assertEqual(server.run_cli(urls, "", False, False, max_files=4), 0)
        self.assertEqual(bases, [0, 2])

    def test_cbz_single_open_and_outside_library_paths(self):
        library = ComicLibrary(self.lib)
        for folder in (self.root, self.lib):
            archive = folder / "book.cbz"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("10.jpg", jpeg(10))
                z.writestr("2.jpg", jpeg(2))
            rec = library.record_comic(title="book", cbz_path=archive)
            if folder == self.root:
                self.assertIsNone(library.ensure_thumbnail(rec.id))
                self.assertEqual(library.list_comic_page_names(rec.id), [])
                self.assertEqual(library.get_comic_pages(rec.id), [])
                self.assertIsNone(library.read_comic_page_bytes(rec.id, 0))
                with self.assertRaises(PermissionError):
                    library.move_comic_category(rec.id, "test")
                with self.assertRaises(PermissionError):
                    server._repackage_record(library, rec, make_cbz=False, make_pdf=True)
                self.assertTrue(archive.exists())
            else:
                with mock.patch("src.library.zipfile.ZipFile", wraps=zipfile.ZipFile) as opened:
                    self.assertEqual(library.read_comic_page_bytes(rec.id, 0)[0], jpeg(2))
                    self.assertEqual(opened.call_count, 1)

    def test_concurrent_history_saves_are_serialized(self):
        manager = jobs.JobManager(self.root, jobs.ConfigStore(self.root))
        entered = threading.Event()
        release = threading.Event()
        original = manager._write_history
        calls = []

        def write():
            calls.append(len(calls))
            entered.set()
            release.wait(2)
            original()

        with mock.patch.object(manager, "_write_history", side_effect=write):
            threads = [threading.Thread(target=manager._save_history) for _ in range(2)]
            for t in threads:
                t.start()
            self.assertTrue(entered.wait(2))
            self.assertTrue(manager._history_lock.locked())
            release.set()
            for t in threads:
                t.join(3)
        self.assertEqual(calls, [0, 1])
        self.assertEqual(json.loads(manager.history_path.read_text(encoding="utf8")), [])

    def test_pdf_novel_is_exposed_as_a_book_and_mixed_comments_do_not_replace_video(self):
        (self.storage / "default").write_bytes(b"x")
        pdf = b"%PDF-1.5\n%%EOF\n"
        media = {"chapter.pdf": pdf, "episode.mp4": b"movie"}

        def fake_run(binary, args, **kwargs):
            if args[0] == "dl":
                entries = json.loads(Path(args[args.index("-f") + 1]).read_text(encoding="utf8"))
                for msg in entries["messages"]:
                    dst = Path(args[args.index("-d") + 1]) / f"10_{msg['file']}"
                    dst.write_bytes(media[msg["file"]])
                return 0, ""
            messages = [{"id": 10, "file": name}]
            if "--reply" in args:
                messages = [{"id": 11, "file": "reaction.jpg"}]
            Path(args[-1]).write_text(json.dumps({"id": 100, "messages": messages}), encoding="utf8")
            return 0, ""

        with mock.patch.object(tdl, "_run_tdl", side_effect=fake_run):
            name = "chapter.pdf"
            self.options.media_mode = "novel"
            result = tdl.download_comic_with_tdl(**self.args)
            self.assertEqual(result.content_type, "novel")
            self.assertEqual(result.novel_count, 1)
            self.assertEqual(result.classification.category, "电子小说")
            lib = ComicLibrary(self.lib)
            rec = lib.record_comic(title=result.title, folder_path=result.folder_path, content_type="novel")
            self.assertEqual(lib.list_media_files(rec.id)[0]["kind"], "novel")
            self.assertEqual(lib.get_media_file_path(rec.id, 0).read_bytes(), pdf)
            lib.scan_library()
            self.assertEqual(lib.get_comic(rec.id).novel_count, 1)

            name = "episode.mp4"
            self.options.media_mode = "all"
            movie = tdl.download_comic_with_tdl(**self.args)
            self.assertEqual(movie.video_count, 1)
            self.assertEqual(movie.image_count, 0)
