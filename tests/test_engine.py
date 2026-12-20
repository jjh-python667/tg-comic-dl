from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
import urllib.parse
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from PIL import Image

from src import jobs as jobs_mod
from src import tdl_engine, telegraph, telethon_engine
from src.jobs import ConfigStore, JobManager, QuotaExceededError, QuotaGuard
from src.library import ComicLibrary
from src.packager import parse_comic_info_xml
from src.parser import (
    classify_media_message,
    extract_cover_info,
    extract_links_from_text,
    extract_telegraph_urls,
    extract_telegraph_urls_from_message,
    filter_comment_messages,
    parse_any_link,
    parse_telegraph_link,
)
from src.tdl_engine import (
    DownloadOptions,
    PrivateDiscussionError,
    TdlError,
    download_comic_with_tdl,
)


def _make_jpeg_bytes(seed: int, size: Tuple[int, int] = (48, 64)) -> bytes:
    """Create a unique valid JPEG byte payload per seed so SHA-256 dedup treats distinct pages distinctly."""
    im = Image.new("RGB", size, ((seed * 37) % 256, (seed * 73) % 256, (seed * 109) % 256))
    # Draw distinct pixel strip so even seeds wrapping mod 256 stay unique
    im.putpixel((seed % size[0], (seed // size[0]) % size[1]), (255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _write_unique_jpeg(path: Path, seed: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_make_jpeg_bytes(seed))


def _make_fake_project(tmp_root: Path) -> Path:
    proj = tmp_root / "proj"
    (proj / "bin").mkdir(parents=True, exist_ok=True)
    (proj / "bin" / "tdl.exe").write_bytes(b"fake-tdl")
    return proj


class TestConfigStoreAndMigration(unittest.TestCase):
    def test_clean_install_and_explicit_location(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            jobs_mod, "detect_windows_proxy", return_value=""
        ) as detect:
            project = Path(tmp).resolve()
            store = ConfigStore(project)
            self.assertEqual(store.get()["output_dir"], str(project / "downloads"))
            custom = project / "other" / "tg-comic-dl" / "downloads"
            store.update({"output_dir": str(custom)})
            detect.assert_called_once_with()  # no proxy probes when validating update keys
            self.assertEqual(ConfigStore(project).get()["output_dir"], str(custom))

    def test_legacy_options_and_portable_downloads_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)

            # 1) Keep the selected library when upgrading v1 engine options.
            legacy_cfg = {
                "proxy": "http://127.0.0.1:7897",
                "output_dir": str(proj / "downloads"),
                "include_cover": True,
                "only_images_and_comics": True,
                "include_archives": True,
                "only_main_uploader": False,
                "make_cbz": True,
                "make_pdf": False,
                "keep_folder": True,
                "threads": 4,
                "limit": 4,
                "engine": "tdl",
                "telethon_api_id": "",
                "telethon_api_hash": "",
            }
            (proj / "config.json").write_text(json.dumps(legacy_cfg, indent=2), encoding="utf-8")

            with mock.patch.object(jobs_mod, "detect_windows_proxy", return_value="http://127.0.0.1:7897"):
                store = ConfigStore(proj)
                cfg = store.get()

            # Windows can spell the same temporary directory with an 8.3 alias.
            self.assertEqual(Path(cfg["output_dir"]).resolve(), (proj / "downloads").resolve())
            self.assertEqual(cfg["classification_mode"], "smart")
            self.assertEqual(cfg["threads"], 1)
            self.assertEqual(cfg["limit"], 4)
            self.assertEqual(cfg["engine"], "auto")
            self.assertTrue(cfg["dedup_images"])
            self.assertTrue(cfg["skip_downloaded"])
            self.assertFalse(cfg["use_takeout"])
            self.assertFalse(cfg["lan_share_enabled"])

            # Verify every required key is present
            required_keys = {
                "output_dir",
                "classification_mode",
                "proxy",
                "include_cover",
                "only_images_and_comics",
                "include_archives",
                "only_main_uploader",
                "dedup_images",
                "skip_downloaded",
                "make_cbz",
                "make_pdf",
                "keep_folder",
                "threads",
                "limit",
                "engine",
                "use_takeout",
                "telethon_api_id",
                "telethon_api_hash",
                "lan_share_enabled",
                "media_mode",
                "max_download_gb",
                "max_download_files",
                "quota_scope",
                "quota_action",
            }
            self.assertTrue(required_keys.issubset(set(cfg.keys())))
            self.assertEqual(cfg["media_mode"], "all")
            self.assertEqual(cfg["max_download_gb"], 0.0)
            self.assertEqual(cfg["max_download_files"], 0)
            self.assertEqual(cfg["quota_scope"], "session")
            self.assertEqual(cfg["quota_action"], "stop_all")

            # Verify update() handles all enum & bool keys cleanly
            updated = store.update(
                {
                    "classification_mode": "author",
                    "engine": "telethon",
                    "use_takeout": True,
                    "lan_share_enabled": True,
                    "dedup_images": False,
                    "skip_downloaded": False,
                    "threads": 2,
                    "limit": 6,
                    "media_mode": "video",
                    "max_download_gb": 5.5,
                    "max_download_files": 200,
                    "quota_scope": "per_job",
                    "quota_action": "finish_current",
                }
            )
            self.assertEqual(updated["classification_mode"], "author")
            self.assertEqual(updated["engine"], "telethon")
            self.assertTrue(updated["use_takeout"])
            self.assertTrue(updated["lan_share_enabled"])
            self.assertFalse(updated["dedup_images"])
            self.assertFalse(updated["skip_downloaded"])
            self.assertEqual(updated["threads"], 2)
            self.assertEqual(updated["limit"], 6)
            self.assertEqual(updated["media_mode"], "video")
            self.assertAlmostEqual(updated["max_download_gb"], 5.5)
            self.assertEqual(updated["max_download_files"], 200)
            self.assertEqual(updated["quota_scope"], "per_job")
            self.assertEqual(updated["quota_action"], "finish_current")

            # Custom non-legacy output_dir is NOT overwritten on reload
            custom_dir = str((root / "custom_lib").resolve())
            store.update({"output_dir": custom_dir})
            store2 = ConfigStore(proj)
            self.assertEqual(store2.get()["output_dir"], custom_dir)


class TestTelegraphParsingAndDownload(unittest.TestCase):
    def test_telegraph_url_parsing_and_extraction(self) -> None:
        l1 = parse_telegraph_link("https://telegra.ph/My-Doujin-Comic-01-01")
        assert l1 is not None
        self.assertTrue(l1.is_telegraph)
        self.assertEqual(l1.telegraph_host, "telegra.ph")
        self.assertEqual(l1.telegraph_path, "My-Doujin-Comic-01-01")
        self.assertEqual(l1.canonical_url, "https://telegra.ph/My-Doujin-Comic-01-01")
        self.assertGreater(l1.post_id, 0)

        l2 = parse_telegraph_link("graph.org/%E6%BC%AB%E7%94%BB-02-03。")
        assert l2 is not None
        self.assertTrue(l2.is_telegraph)
        self.assertEqual(l2.telegraph_host, "graph.org")

        mixed = """
        看漫画 https://t.me/my_comics/123
        外链1：https://telegra.ph/My-Doujin-Comic-01-01，
        重复外链：https://telegra.ph/My-Doujin-Comic-01-01
        外链2：https://graph.org/Artbook-05-06
        无效根域名：https://telegra.ph/
        """
        links = extract_links_from_text(mixed)
        self.assertEqual(len(links), 3)
        self.assertFalse(links[0].is_telegraph)
        self.assertTrue(links[1].is_telegraph)
        self.assertTrue(links[2].is_telegraph)

        urls = extract_telegraph_urls("正文见 https://telegra.ph/Page-A-01 和 https://graph.org/Page-B-02!")
        self.assertEqual(urls, ["https://telegra.ph/Page-A-01", "https://graph.org/Page-B-02"])

        # Extraction from Telegram raw message entities (hidden hyperlink) + WebPage preview
        msg = {
            "id": 999,
            "text": "点我阅读",
            "raw": {
                "Message": "点我阅读",
                "Entities": [{"URL": "https://telegra.ph/Hidden-Link-07-08"}],
                "Media": {"WebPage": {"URL": "https://graph.org/Preview-Link-09-10"}},
            },
        }
        ent_urls = extract_telegraph_urls_from_message(msg)
        self.assertEqual(
            ent_urls,
            ["https://telegra.ph/Hidden-Link-07-08", "https://graph.org/Preview-Link-09-10"],
        )

    def test_direct_telegraph_job_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "E_TG_Comics"

            cfg = ConfigStore(proj)
            cfg.update({"output_dir": str(lib_dir), "proxy": "", "make_cbz": True, "keep_folder": True})
            mgr = JobManager(proj, cfg)
            mgr.batch_cooldown_sec = 0.0

            api_payload = {
                "ok": True,
                "result": {
                    "title": "[社团X (画师Y)] 蔚蓝档案同人本 #同人 #全彩",
                    "author_name": "画师Y",
                    "description": "同人本示例",
                    "content": [
                        {"tag": "p", "children": ["封面介绍"]},
                        {
                            "tag": "figure",
                            "children": [
                                {"tag": "img", "attrs": {"src": "/file/page1.jpg"}},
                                {"tag": "img", "attrs": {"src": "/file/page2.jpg"}},
                                {"tag": "img", "attrs": {"src": "https://telegra.ph/file/page3.jpg"}},
                            ],
                        },
                    ],
                },
            }
            img_map = {
                "https://telegra.ph/file/page1.jpg": (_make_jpeg_bytes(101), "image/jpeg"),
                "https://telegra.ph/file/page2.jpg": (_make_jpeg_bytes(102), "image/jpeg"),
                "https://telegra.ph/file/page3.jpg": (_make_jpeg_bytes(103), "image/jpeg"),
            }

            def fake_http_get(opener, url, *, timeout, referer=None):
                if "api.telegra.ph/getPage/" in url:
                    return json.dumps(api_payload, ensure_ascii=False).encode("utf-8"), "application/json"
                if url in img_map:
                    return img_map[url]
                raise OSError(f"Unexpected URL: {url}")

            link = parse_any_link("https://telegra.ph/BlueArchive-Doujin-01-01")
            assert link is not None and link.is_telegraph

            with mock.patch.object(telegraph, "_http_get_bytes", side_effect=fake_http_get):
                job = mgr.enqueue(link)
                mgr.wait_idle()

            st = mgr.get_job(job.id)
            assert st is not None
            self.assertEqual(st["status"], "done", st.get("error"))
            self.assertEqual(st["source_kind"], "telegraph")
            self.assertEqual(st["category"], "同人本")
            self.assertEqual(st["image_count"], 3)
            self.assertIsNotNone(st["comic_id"])
            self.assertTrue(Path(st["cbz_path"]).is_file())

            # Verify CBZ contains ComicInfo.xml and 3 ordered pages
            with zipfile.ZipFile(st["cbz_path"], "r") as zf:
                names = zf.namelist()
                self.assertIn("ComicInfo.xml", names)
                self.assertEqual([n for n in names if n != "ComicInfo.xml"], ["001.jpg", "002.jpg", "003.jpg"])
                meta = parse_comic_info_xml(zf.read("ComicInfo.xml"))
                assert meta is not None
                self.assertEqual(meta.genre, "同人本")
                self.assertEqual(meta.writer, "画师Y")
                self.assertEqual(meta.web, link.canonical_url)

            # Verify recorded in SQLite library with thumbnail
            lib = mgr.get_library()
            rec = lib.find_by_source(link.chat, link.post_id)
            assert rec is not None
            self.assertEqual(rec.category, "同人本")
            self.assertTrue(rec.thumb_path and Path(rec.thumb_path).is_file())


class TestFullPipelineRetryDedupFallback(unittest.TestCase):
    def test_full_42_page_pipeline_categorized_comicinfo_library_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "E_TG_Comics"

            cfg = ConfigStore(proj)
            cfg.update({"output_dir": str(lib_dir), "proxy": "http://127.0.0.1:7897", "make_cbz": True, "keep_folder": True})
            mgr = JobManager(proj, cfg)
            mgr.batch_cooldown_sec = 0.0

            recorded_tdl_calls: List[List[str]] = []

            def fake_run_tdl(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                recorded_tdl_calls.append(list(args))
                if args[:2] == ["chat", "export"] and "--reply" not in args:
                    out_path = Path(args[args.index("-o") + 1])
                    cover_data = {
                        "id": 999888,
                        "messages": [
                            {
                                "id": 100,
                                "type": "message",
                                "file": "cover.jpg",
                                "text": "[月下社 (猫尾)] 碧蓝档案夏日同人本 #同人 #全彩",
                                "raw": {
                                    "Media": {"Photo": {"ID": 1}},
                                    "Replies": {"Comments": True, "Replies": 42},
                                },
                            }
                        ],
                    }
                    out_path.write_text(json.dumps(cover_data, ensure_ascii=False), encoding="utf-8")
                    return 0, "ok"

                if args[:2] == ["chat", "export"] and "--reply" in args:
                    # Assert --all is passed so text-only Telegraph links are captured!
                    self.assertIn("--all", args)
                    out_path = Path(args[args.index("-o") + 1])
                    msgs = [
                        {
                            "id": 5000 + i,
                            "type": "message",
                            "file": f"page_{i:02d}.jpg",
                            "raw": {"FromID": {"UserID": 7}, "Media": {"Photo": {"ID": i}}},
                        }
                        for i in range(1, 43)
                    ]
                    out_path.write_text(json.dumps({"id": 777666, "messages": msgs}, ensure_ascii=False), encoding="utf-8")
                    return 0, "ok"

                if args[0] == "dl":
                    in_json = Path(args[args.index("-f") + 1])
                    out_dir = Path(args[args.index("-d") + 1])
                    payload = json.loads(in_json.read_text(encoding="utf-8"))
                    for msg in payload["messages"]:
                        mid = int(msg["id"])
                        _write_unique_jpeg(out_dir / f"{mid}_{msg['file']}", seed=mid)
                    return 0, "done"

                return 0, ""

            link = parse_any_link("https://t.me/comic_channel/100")
            assert link is not None

            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl):
                job1 = mgr.enqueue(link)
                mgr.wait_idle()

                st1 = mgr.get_job(job1.id)
                assert st1 is not None
                self.assertEqual(st1["status"], "done", st1.get("error"))
                self.assertEqual(st1["cover_count"], 1)
                self.assertEqual(st1["image_count"], 42)
                self.assertEqual(st1["category"], "同人本")
                self.assertEqual(st1["author"], "猫尾")
                self.assertFalse(st1["skipped_duplicate"])
                self.assertIsNotNone(st1["comic_id"])
                self.assertEqual(st1["source_kind"], "telegram")

                # Verify ALL 54 JobState.to_dict() keys are present (including P0 3-state verification fields)
                expected_state_keys = {
                    "id", "url", "chat", "post_id", "engine", "status", "stage", "percent",
                    "created_at", "finished_at", "title", "image_count", "cover_count",
                    "attachment_count", "folder_path", "cbz_path", "pdf_path", "error",
                    "is_private_discussion_error", "logs", "category", "series_name",
                    "author", "tags", "comic_id", "skipped_duplicate", "downloaded_pages",
                    "expected_pages", "corrupt_skipped", "duplicate_skipped", "source_kind",
                    "video_count", "novel_count", "downloaded_bytes", "quota_stopped",
                    "quota_reason", "content_type", "media_mode",
                    "speed_bps", "eta_seconds", "resumable",
                    "comment_id", "scope", "manifest_hash", "locked_item_count",
                    "scope_verified", "comment_scan_status", "media_verified",
                    "archive_built", "full_book_complete", "delivery_badge",
                    "quota_stopped_page", "quota_remaining_items", "scan_diagnostics",
                }
                self.assertEqual(set(st1.keys()), expected_state_keys)

                # Verify optimal tdl dl flags (-t 1 -l 4 --pool 8 --delay 150ms)
                comment_dl_call = next(c for c in recorded_tdl_calls if c[0] == "dl" and "comments_filtered.json" in " ".join(c))
                self.assertEqual(comment_dl_call[comment_dl_call.index("-t") + 1], "1")
                self.assertEqual(comment_dl_call[comment_dl_call.index("-l") + 1], "4")
                self.assertEqual(comment_dl_call[comment_dl_call.index("--pool") + 1], "8")
                self.assertEqual(comment_dl_call[comment_dl_call.index("--delay") + 1], "150ms")

                # Verify folder is auto-categorized under <lib_dir>\同人本\...
                folder_p = Path(st1["folder_path"])
                self.assertTrue(folder_p.is_dir())
                self.assertEqual(folder_p.parent.name, "同人本")
                self.assertEqual(folder_p.parent.parent.resolve(), lib_dir.resolve())

                # Verify ComicInfo.xml in CBZ
                cbz_p = Path(st1["cbz_path"])
                self.assertTrue(cbz_p.is_file())
                with zipfile.ZipFile(cbz_p, "r") as zf:
                    self.assertIn("ComicInfo.xml", zf.namelist())
                    self.assertEqual(len(zf.namelist()), 44)  # 1 cover + 42 pages + ComicInfo.xml
                    xml_bytes = zf.read("ComicInfo.xml")
                    meta = parse_comic_info_xml(xml_bytes)
                    assert meta is not None
                    self.assertEqual(meta.genre, "同人本")
                    self.assertEqual(meta.writer, "猫尾")
                    self.assertEqual(meta.web, "https://t.me/comic_channel/100")
                    self.assertEqual(meta.page_count, 43)

                # Verify SQLite library record + thumbnail
                lib = mgr.get_library()
                rec = lib.find_by_source("comic_channel", 100)
                assert rec is not None
                self.assertEqual(rec.id, st1["comic_id"])
                self.assertEqual(rec.page_count, 42)
                self.assertEqual(rec.cover_count, 1)
                self.assertTrue(rec.thumb_path and Path(rec.thumb_path).is_file())

                # 2) Deduplication: second enqueue skips download immediately!
                call_count_before = len(recorded_tdl_calls)
                job2 = mgr.enqueue(link)
                mgr.wait_idle()
                st2 = mgr.get_job(job2.id)
                assert st2 is not None
                self.assertEqual(st2["status"], "done")
                self.assertTrue(st2["skipped_duplicate"])
                self.assertEqual(st2["comic_id"], rec.id)
                self.assertEqual(st2["category"], "同人本")
                self.assertEqual(st2["image_count"], 42)
                self.assertEqual(st2["cover_count"], 1)
                self.assertEqual(len(recorded_tdl_calls), call_count_before)

                # 3) force_redownload=True + category_override bypasses dedup and saves under overridden category!
                job3 = mgr.enqueue(link, overrides={"force_redownload": True, "category_override": "图集画册"})
                mgr.wait_idle()
                st3 = mgr.get_job(job3.id)
                assert st3 is not None
                self.assertEqual(st3["status"], "done", st3.get("error"))
                self.assertFalse(st3["skipped_duplicate"])
                self.assertEqual(st3["category"], "图集画册")
                self.assertEqual(Path(st3["folder_path"]).parent.name, "图集画册")
                self.assertGreater(len(recorded_tdl_calls), call_count_before)

    def test_two_pass_missing_id_delta_retry_and_corrupt_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            dl_attempts: List[Tuple[List[int], List[str]]] = []

            def fake_run_tdl(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                if args[:2] == ["chat", "export"] and "--reply" not in args:
                    out_path = Path(args[args.index("-o") + 1])
                    out_path.write_text(
                        json.dumps(
                            {
                                "id": 111,
                                "messages": [
                                    {
                                        "id": 10,
                                        "type": "message",
                                        "text": "测试短篇漫画",
                                        "raw": {"Replies": {"Comments": True, "Replies": 6}},
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return 0, "ok"

                if args[:2] == ["chat", "export"] and "--reply" in args:
                    out_path = Path(args[args.index("-o") + 1])
                    msgs = [
                        {
                            "id": 200 + i,
                            "type": "message",
                            "file": f"p{i}.jpg",
                            "raw": {"Media": {"Photo": {"ID": i}}},
                        }
                        for i in range(1, 7)
                    ]
                    out_path.write_text(json.dumps({"id": 222, "messages": msgs}), encoding="utf-8")
                    return 0, "ok"

                if args[0] == "dl":
                    in_json = Path(args[args.index("-f") + 1])
                    out_dir = Path(args[args.index("-d") + 1])
                    payload = json.loads(in_json.read_text(encoding="utf-8"))
                    ids = [int(m["id"]) for m in payload["messages"]]
                    dl_attempts.append((ids, list(args)))
                    attempt_num = len(dl_attempts)

                    if attempt_num == 1:
                        # Pass 0: write 201, 202 valid; 203 is 0-byte; 204 is corrupt/truncated; 205 & 206 missing!
                        _write_unique_jpeg(out_dir / "201_p1.jpg", seed=1)
                        _write_unique_jpeg(out_dir / "202_p2.jpg", seed=2)
                        (out_dir / "203_p3.jpg").write_bytes(b"")
                        (out_dir / "204_p4.jpg").write_bytes(b"\xff\xd8\xff\xe0corrupt-truncated")
                        return 0, "partial"
                    elif attempt_num == 2:
                        # Retry pass 1: recover 203 & 204 & 205, still miss 206
                        for mid in (203, 204, 205):
                            if mid in ids:
                                _write_unique_jpeg(out_dir / f"{mid}_p.jpg", seed=mid)
                        return 0, "retry1"
                    else:
                        # Retry pass 2: recover final missing page 206!
                        for mid in ids:
                            _write_unique_jpeg(out_dir / f"{mid}_p.jpg", seed=mid)
                        return 0, "retry2"
                return 0, ""

            opts = DownloadOptions(output_dir=lib_dir, include_cover=False, make_cbz=True, keep_folder=True)
            link = parse_any_link("https://t.me/test_chan/10")
            assert link is not None
            logs: List[str] = []
            page_updates: List[Tuple[int, int]] = []

            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "DELTA_RETRY_COOLDOWNS", (0.0, 0.0)), \
                 mock.patch.object(tdl_engine, "WATCHER_POLL_INTERVAL", 0.05), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl):
                res = download_comic_with_tdl(
                    project_root=proj,
                    link=link,
                    opts=opts,
                    log=logs.append,
                    on_progress=lambda _s, _p: None,
                    on_page_progress=lambda d, t: page_updates.append((d, t)),
                )

            self.assertEqual(res.image_count, 6)
            self.assertEqual(len(dl_attempts), 3)
            # Initial pass had all 6 IDs
            self.assertEqual(dl_attempts[0][0], [201, 202, 203, 204, 205, 206])
            # Retry pass 1 requested ONLY the 4 missing/0-byte/corrupt IDs with --skip-same -t 1 -l 2 --delay 300ms
            self.assertEqual(dl_attempts[1][0], [203, 204, 205, 206])
            retry1_args = dl_attempts[1][1]
            self.assertIn("--skip-same", retry1_args)
            self.assertIn("--restart", retry1_args)
            self.assertEqual(retry1_args[retry1_args.index("-t") + 1], "1")
            self.assertEqual(retry1_args[retry1_args.index("-l") + 1], "2")
            self.assertEqual(retry1_args[retry1_args.index("--delay") + 1], "300ms")
            # Retry pass 2 requested ONLY the 1 remaining missing ID
            self.assertEqual(dl_attempts[2][0], [206])
            self.assertTrue(any(d == 6 and t == 6 for d, t in page_updates))

    def test_tdl_extracts_telegraph_link_from_text_only_comment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            def fake_run_tdl(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                if args[:2] == ["chat", "export"] and "--reply" not in args:
                    out_path = Path(args[args.index("-o") + 1])
                    out_path.write_text(
                        json.dumps(
                            {
                                "id": 111,
                                "messages": [
                                    {
                                        "id": 55,
                                        "type": "message",
                                        "file": "cover.jpg",
                                        "text": "韩漫全彩条漫测试 #韩漫",
                                        "raw": {
                                            "Media": {"Photo": {"ID": 1}},
                                            "Replies": {"Comments": True, "Replies": 1},
                                        },
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                if args[:2] == ["chat", "export"] and "--reply" in args:
                    self.assertIn("--all", args)
                    out_path = Path(args[args.index("-o") + 1])
                    # Text-only comment containing a telegra.ph link!
                    out_path.write_text(
                        json.dumps(
                            {
                                "id": 222,
                                "messages": [
                                    {
                                        "id": 900,
                                        "type": "message",
                                        "text": "完整正文请看 https://telegra.ph/Webtoon-Ch1-01-02",
                                        "raw": {"Message": "完整正文请看 https://telegra.ph/Webtoon-Ch1-01-02"},
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                if args[0] == "dl":
                    # Cover photo download
                    out_dir = Path(args[args.index("-d") + 1])
                    _write_unique_jpeg(out_dir / "55_cover.jpg", seed=55)
                    return 0, "ok"
                return 0, ""

            def fake_tgph_http(opener, url, *, timeout, referer=None):
                if "api.telegra.ph/getPage/" in url:
                    return (
                        json.dumps(
                            {
                                "ok": True,
                                "result": {
                                    "title": "Webtoon Ch1",
                                    "content": [
                                        {"tag": "img", "attrs": {"src": "/file/w1.jpg"}},
                                        {"tag": "img", "attrs": {"src": "/file/w2.jpg"}},
                                    ],
                                },
                            }
                        ).encode("utf-8"),
                        "application/json",
                    )
                seed = 701 if "w1" in url else 702
                return _make_jpeg_bytes(seed), "image/jpeg"

            opts = DownloadOptions(output_dir=lib_dir, include_cover=True, make_cbz=True, keep_folder=True)
            link = parse_any_link("https://t.me/webtoon_chan/55")
            assert link is not None

            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl), \
                 mock.patch.object(telegraph, "_http_get_bytes", side_effect=fake_tgph_http):
                res = download_comic_with_tdl(
                    project_root=proj,
                    link=link,
                    opts=opts,
                    log=lambda _s: None,
                    on_progress=lambda _s, _p: None,
                )

            self.assertEqual(res.source_kind, "telegraph")
            self.assertEqual(res.cover_count, 1)
            self.assertEqual(res.image_count, 2)
            assert res.classification is not None
            self.assertEqual(res.classification.category, "全彩条漫")

    def test_auto_engine_fallback_to_telethon_on_private_discussion_and_retry_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            cfg = ConfigStore(proj)
            cfg.update(
                {
                    "output_dir": str(lib_dir),
                    "engine": "auto",
                    "telethon_api_id": "",
                    "telethon_api_hash": "",
                }
            )
            mgr = JobManager(proj, cfg)
            mgr.batch_cooldown_sec = 0.0

            link = parse_any_link("https://t.me/private_disc_chan/88")
            assert link is not None

            # Case 1: Telethon NOT configured -> PrivateDiscussionError fails job cleanly
            with mock.patch.object(
                jobs_mod,
                "download_comic_with_tdl",
                side_effect=PrivateDiscussionError("CHANNEL_PRIVATE"),
            ):
                job_fail = mgr.enqueue(link)
                mgr.wait_idle()

            st_fail = mgr.get_job(job_fail.id)
            assert st_fail is not None
            self.assertEqual(st_fail["status"], "error")
            self.assertTrue(st_fail["is_private_discussion_error"])

            # Case 2: Configure Telethon + fake session -> engine="auto" seamlessly falls back!
            cfg.update({"telethon_api_id": "12345", "telethon_api_hash": "abcdef123456"})
            session_file = telethon_engine.get_telethon_session_path(proj).with_suffix(".session")
            session_file.parent.mkdir(parents=True, exist_ok=True)
            session_file.write_bytes(b"fake-session")

            def fake_telethon_download(*, project_root, link, opts, log, on_progress, on_page_progress=None, cancel_event=None):
                with tempfile.TemporaryDirectory() as raw_tmp:
                    raw_c = Path(raw_tmp) / "c"
                    raw_c.mkdir()
                    _write_unique_jpeg(raw_c / "101_p1.jpg", seed=11)
                    _write_unique_jpeg(raw_c / "102_p2.jpg", seed=12)
                    return tdl_engine.classify_and_package_comic(
                        project_root=project_root,
                        link=link,
                        opts=opts,
                        raw_title="私密群直连漫画 #短篇",
                        caption="",
                        channel="私密漫画频道",
                        raw_comments_dir=raw_c,
                        raw_cover_dir=None,
                        source_kind="telegram",
                        engine_used="telethon",
                        expected_pages=2,
                        downloaded_pages=2,
                        log=log,
                    )

            with mock.patch.object(
                jobs_mod,
                "download_comic_with_tdl",
                side_effect=PrivateDiscussionError("CHANNEL_PRIVATE"),
            ), mock.patch.object(
                jobs_mod,
                "download_comic_with_telethon",
                side_effect=fake_telethon_download,
            ) as mock_tl:
                job_ok = mgr.enqueue(link)
                mgr.wait_idle()

            st_ok = mgr.get_job(job_ok.id)
            assert st_ok is not None
            self.assertEqual(st_ok["status"], "done", st_ok.get("error"))
            self.assertEqual(st_ok["engine"], "telethon")
            self.assertEqual(st_ok["image_count"], 2)
            self.assertIsNotNone(st_ok["comic_id"])
            self.assertEqual(mock_tl.call_count, 1)

            with mock.patch.object(jobs_mod, "download_comic_with_tdl", side_effect=tdl_engine.NotLoggedInError()), \
                 mock.patch.object(jobs_mod, "download_comic_with_telethon", side_effect=fake_telethon_download):
                no_tdl = mgr.enqueue(link, {"force_redownload": True})
                mgr.wait_idle()
                self.assertEqual(mgr.get_job(no_tdl.id)["engine"], "telethon")
                self.assertEqual(mgr.get_job(no_tdl.id)["status"], "done")

            # Case 3: retry_job with engine_override="telethon" & force_redownload=True
            with mock.patch.object(
                jobs_mod,
                "download_comic_with_telethon",
                side_effect=fake_telethon_download,
            ) as mock_tl_retry:
                retried = mgr.retry_job(job_fail.id, force_redownload=True, engine_override="telethon")
                assert retried is not None
                mgr.wait_idle()

            st_retry = mgr.get_job(retried.id)
            assert st_retry is not None
            self.assertEqual(st_retry["status"], "done", st_retry.get("error"))
            self.assertEqual(st_retry["engine"], "telethon")
            self.assertFalse(st_retry["skipped_duplicate"])
            self.assertEqual(mock_tl_retry.call_count, 1)

            # Case 4: get_library() cleanly re-initializes when output_dir changes
            lib_dir_2 = root / "lib_other"
            cfg.update({"output_dir": str(lib_dir_2)})
            lib2 = mgr.get_library()
            self.assertEqual(lib2.library_root.resolve(), lib_dir_2.resolve())

    def test_completeness_guard_takeout_fallback_and_desktop_login(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            # 1) Completeness guard: if 0 comment files land, raise TdlError (never cover-only!)
            def fake_run_tdl_zero(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                if args[:2] == ["chat", "export"] and "--reply" not in args:
                    out_path = Path(args[args.index("-o") + 1])
                    out_path.write_text(
                        json.dumps(
                            {
                                "id": 111,
                                "messages": [
                                    {
                                        "id": 1,
                                        "type": "message",
                                        "file": "cover.jpg",
                                        "text": "零正文测试",
                                        "raw": {"Media": {"Photo": {}}, "Replies": {"Comments": True, "Replies": 3}},
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                if args[:2] == ["chat", "export"] and "--reply" in args:
                    out_path = Path(args[args.index("-o") + 1])
                    out_path.write_text(
                        json.dumps(
                            {
                                "id": 222,
                                "messages": [
                                    {"id": 10, "type": "message", "file": "p1.jpg", "raw": {"Media": {"Photo": {}}}}
                                ],
                            }
                        ),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                if args[0] == "dl":
                    # Simulate 0 files landing even with exit 0
                    return 0, "no files written"
                return 0, ""

            opts = DownloadOptions(output_dir=lib_dir, include_cover=True, make_cbz=True, keep_folder=True)
            link = parse_any_link("https://t.me/zero_chan/1")
            assert link is not None
            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "DELTA_RETRY_COOLDOWNS", (0.0, 0.0)), \
                 mock.patch.object(tdl_engine, "WATCHER_POLL_INTERVAL", 0.05), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl_zero):
                with self.assertRaises(TdlError):
                    download_comic_with_tdl(
                        project_root=proj,
                        link=link,
                        opts=opts,
                        log=lambda _s: None,
                        on_progress=lambda _s, _p: None,
                    )
            self.assertFalse(lib_dir.exists())

            # 2) --takeout opt-in gracefully retries without --takeout on TAKEOUT_INIT_DELAY
            seen_dl_args: List[List[str]] = []

            def fake_run_tdl_takeout(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                if args[:2] == ["chat", "export"] and "--reply" not in args:
                    Path(args[args.index("-o") + 1]).write_text(
                        json.dumps({"id": 111, "messages": [{"id": 2, "text": "Takeout测试", "raw": {"Replies": {"Comments": True, "Replies": 1}}}]}),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                if args[:2] == ["chat", "export"] and "--reply" in args:
                    Path(args[args.index("-o") + 1]).write_text(
                        json.dumps({"id": 222, "messages": [{"id": 20, "type": "message", "file": "p1.jpg", "raw": {"Media": {"Photo": {}}}}]}),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                if args[0] == "dl":
                    seen_dl_args.append(list(args))
                    if "--takeout" in args:
                        return 1, "rpcDoRequest: rpc error code 420: TAKEOUT_INIT_DELAY_86400"
                    out_dir = Path(args[args.index("-d") + 1])
                    _write_unique_jpeg(out_dir / "20_p1.jpg", seed=20)
                    return 0, "ok"
                return 0, ""

            opts_takeout = DownloadOptions(output_dir=lib_dir, include_cover=False, use_takeout=True)
            link2 = parse_any_link("https://t.me/takeout_chan/2")
            assert link2 is not None
            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "WATCHER_POLL_INTERVAL", 0.05), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl_takeout):
                res = download_comic_with_tdl(
                    project_root=proj,
                    link=link2,
                    opts=opts_takeout,
                    log=lambda _s: None,
                    on_progress=lambda _s, _p: None,
                )
            self.assertEqual(res.image_count, 1)
            self.assertEqual(len(seen_dl_args), 2)
            self.assertIn("--takeout", seen_dl_args[0])
            self.assertNotIn("--takeout", seen_dl_args[1])

            # 3) launch_tdl_login_terminal supports mode="desktop"
            with mock.patch("subprocess.Popen") as mock_popen:
                tdl_engine.launch_tdl_login_terminal(proj, "http://127.0.0.1:7897", mode="desktop")
                self.assertEqual(mock_popen.call_count, 1)
                cmd_str = " ".join(mock_popen.call_args[0][0])
                self.assertIn("login -T desktop", cmd_str)

    def test_telegraph_html_fallback_and_job_history_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            # 1) Telegraph HTML fallback when JSON API fails
            sample_html = (
                "<html><head><meta property='og:title' content='HTML回退画册'></head>"
                "<body><article><img src='/file/h1.jpg'><img src='/file/h2.jpg'></article></body></html>"
            )

            def fake_html_get(opener, url, *, timeout, referer=None):
                if "api.graph.org/getPage/" in url:
                    return json.dumps({"ok": False, "error": "PAGE_NOT_FOUND"}).encode("utf-8"), "application/json"
                if url == "https://graph.org/Fallback-Artbook-01":
                    return sample_html.encode("utf-8"), "text/html"
                raise OSError(f"Unexpected: {url}")

            with mock.patch.object(telegraph, "_http_get_bytes", side_effect=fake_html_get):
                page = telegraph.fetch_telegraph_page(
                    "https://graph.org/Fallback-Artbook-01",
                    retry_backoff_base=0.0,
                )
            self.assertEqual(page.title, "HTML回退画册")
            self.assertEqual(
                page.image_urls,
                ["https://graph.org/file/h1.jpg", "https://graph.org/file/h2.jpg"],
            )

            # 2) Explicit ComicLibrary injection + Job history persistence across restarts
            explicit_lib = ComicLibrary(lib_dir, project_root=proj)
            cfg = ConfigStore(proj)
            mgr1 = JobManager(proj, cfg, library=explicit_lib)
            mgr1.batch_cooldown_sec = 0.0
            self.assertIs(mgr1.get_library(), explicit_lib)

            link = parse_any_link("https://t.me/history_chan/77")
            assert link is not None
            with mock.patch.object(jobs_mod, "download_comic_with_tdl", side_effect=TdlError("network glitch")):
                failed = mgr1.enqueue(link)
                mgr1.wait_idle()

            self.assertTrue((proj / "data" / "jobs_history.json").is_file())

            # Simulate server restart -> new JobManager reloads failed job and can retry_job() it!
            mgr2 = JobManager(proj, cfg, library=explicit_lib)
            mgr2.batch_cooldown_sec = 0.0
            reloaded = mgr2.get_job(failed.id)
            assert reloaded is not None
            self.assertEqual(reloaded["status"], "error")
            self.assertEqual(reloaded["url"], "https://t.me/history_chan/77")

            def fake_ok_tdl(*, project_root, link, opts, log, on_progress, on_page_progress=None, cancel_event=None):
                with tempfile.TemporaryDirectory() as raw_tmp:
                    rc = Path(raw_tmp) / "c"
                    rc.mkdir()
                    _write_unique_jpeg(rc / "1_p1.jpg", seed=1)
                    return tdl_engine.classify_and_package_comic(
                        project_root=project_root,
                        link=link,
                        opts=opts,
                        raw_title="重启恢复重试漫画",
                        caption="",
                        channel="history_chan",
                        raw_comments_dir=rc,
                        raw_cover_dir=None,
                        source_kind="telegram",
                        engine_used="tdl",
                        expected_pages=1,
                        downloaded_pages=1,
                        log=log,
                    )

            with mock.patch.object(jobs_mod, "download_comic_with_tdl", side_effect=fake_ok_tdl):
                retried = mgr2.retry_job(failed.id)
                assert retried is not None
                mgr2.wait_idle()
            st_r = mgr2.get_job(retried.id)
            assert st_r is not None
            self.assertEqual(st_r["status"], "done", st_r.get("error"))
            self.assertEqual(st_r["image_count"], 1)


class TestTelethonHardening(unittest.TestCase):
    def test_telethon_retry_floodwait_and_partial_page_isolation(self) -> None:
        from telethon.errors import FileReferenceExpiredError, FloodWaitError  # type: ignore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            created_client_kwargs: Dict[str, Any] = {}
            attempts_by_id: Dict[int, int] = {}

            def _make_msg(mid: int, is_photo: bool = True, text: str = ""):
                return SimpleNamespace(
                    id=mid,
                    photo=object() if is_photo else None,
                    document=None,
                    sticker=None,
                    gif=None,
                    video=None,
                    voice=None,
                    raw_text=text,
                    message=text,
                    entities=[],
                    media=None,
                    grouped_id=None,
                    replies=SimpleNamespace(comments=True, replies=4) if mid == 10 else None,
                    from_id=SimpleNamespace(user_id=1),
                    file=SimpleNamespace(ext=".jpg", name=f"p{mid}.jpg") if is_photo else None,
                )

            cover_msg = _make_msg(10, is_photo=True, text="连载漫画测试 第03话")
            reply_msgs = [_make_msg(101), _make_msg(102), _make_msg(103), _make_msg(104)]

            class FakeTelegramClient:
                def __init__(self, session, api_id, api_hash, **kwargs):
                    created_client_kwargs.update(kwargs)

                async def connect(self) -> None:
                    return None

                async def disconnect(self) -> None:
                    return None

                async def is_user_authorized(self) -> bool:
                    return True

                async def get_entity(self, target):
                    return SimpleNamespace(title="测试漫画大频道", username="test_chan")

                async def get_messages(self, entity, ids=None):
                    return cover_msg

                async def iter_messages(self, entity, reply_to=None, reverse=False, min_id=None, max_id=None, offset_id=None, limit=None):
                    for m in reply_msgs:
                        if min_id is not None and m.id <= min_id:
                            continue
                        if max_id is not None and m.id >= max_id:
                            continue
                        yield m

                async def download_media(self, msg, file=None):
                    mid = int(msg.id)
                    attempts_by_id[mid] = attempts_by_id.get(mid, 0) + 1
                    n = attempts_by_id[mid]
                    target = Path(str(file))
                    if mid == 10:
                        _write_unique_jpeg(target, seed=10)
                        return str(target)
                    if mid == 101:
                        if n == 1:
                            raise FloodWaitError(request=None, capture=0)
                        _write_unique_jpeg(target, seed=101)
                        return str(target)
                    if mid == 102:
                        if n == 1:
                            raise FileReferenceExpiredError(request=None)
                        _write_unique_jpeg(target, seed=102)
                        return str(target)
                    if mid == 103:
                        if n == 1:
                            raise TimeoutError("transient timeout")
                        _write_unique_jpeg(target, seed=103)
                        return str(target)
                    if mid == 104:
                        # Permanently fails -> must NOT abort the rest of the comic!
                        raise OSError("permanently unavailable")
                    return str(target)

            opts = DownloadOptions(
                output_dir=lib_dir,
                proxy="",
                include_cover=True,
                make_cbz=True,
                keep_folder=True,
                limit=4,
                engine="telethon",
                telethon_api_id="12345",
                telethon_api_hash="hash123",
            )
            link = parse_any_link("https://t.me/test_chan/10")
            assert link is not None

            page_progress: List[Tuple[int, int]] = []
            with mock.patch("telethon.TelegramClient", FakeTelegramClient), \
                 mock.patch.object(telethon_engine, "TELETHON_RETRY_BACKOFF_BASE", 0.0), \
                 mock.patch.object(telethon_engine, "_async_cancellable_sleep", new=mock.AsyncMock()):
                res = telethon_engine.download_comic_with_telethon(
                    project_root=proj,
                    link=link,
                    opts=opts,
                    log=lambda _s: None,
                    on_progress=lambda _s, _p: None,
                    on_page_progress=lambda d, t: page_progress.append((d, t)),
                )

            # Verified flood_sleep_threshold=30 set on TelegramClient
            self.assertEqual(created_client_kwargs.get("flood_sleep_threshold"), 30)
            # Pages 101, 102, 103 succeeded after retries; permanently failing 104 did not crash the comic!
            self.assertEqual(res.cover_count, 1)
            self.assertEqual(res.image_count, 3)
            self.assertIn("3/4", res.incomplete_reason)
            self.assertEqual(res.channel, "测试漫画大频道")
            assert res.classification is not None
            self.assertEqual(res.classification.category, "连载漫画")
            self.assertEqual(res.classification.series_name, "连载漫画测试")
            self.assertTrue(any(d == 3 and t == 4 for d, t in page_progress))
            # Page 104 attempted both pass 1 (3 attempts) and pass 2 (2 attempts)
            self.assertEqual(attempts_by_id[104], 5)


class TestMultiMediaClassificationAndDirectPost(unittest.TestCase):
    def test_video_anime_novel_classification_and_media_mode_filtering(self) -> None:
        # 1) Real MP4 video with DocumentAttributeVideo (NO Animated) -> "video"
        real_mp4 = {
            "id": 1,
            "file": "Anime_EP01.mp4",
            "raw": {
                "Media": {
                    "Document": {
                        "MimeType": "video/mp4",
                        "Size": 1_200_000,  # Even < 3MB, without Animated attr it is a real video!
                        "Attributes": [{"_": "DocumentAttributeVideo", "Duration": 1440, "W": 1920, "H": 1080}],
                    }
                }
            },
        }
        self.assertEqual(classify_media_message(real_mp4), "video")

        # 2) Anime MKV sent as generic document -> "video"
        anime_mkv = {
            "id": 2,
            "file": "Frieren_01_1080p.mkv",
            "raw": {
                "Media": {
                    "Document": {
                        "MimeType": "application/octet-stream",
                        "Size": 450_000_000,
                        "Attributes": [{"_": "DocumentAttributeFilename", "FileName": "Frieren_01_1080p.mkv"}],
                    }
                }
            },
        }
        self.assertEqual(classify_media_message(anime_mkv), "video")

        # 3) Large video (>= 3MB) even with Animated attribute -> "video"
        large_anim_mp4 = {
            "id": 3,
            "file": "loop_hq.mp4",
            "raw": {
                "Media": {
                    "Document": {
                        "MimeType": "video/mp4",
                        "Size": 5 * 1024 * 1024,
                        "Attributes": [
                            {"_": "DocumentAttributeAnimated"},
                            {"_": "DocumentAttributeVideo", "Duration": 15, "W": 1280, "H": 720},
                        ],
                    }
                }
            },
        }
        self.assertEqual(classify_media_message(large_anim_mp4), "video")

        # 4) Small silent GIF animation (video/mp4 + Animated + < 3MB) -> "other"
        tiny_gif = {
            "id": 4,
            "file": "reaction.mp4",
            "raw": {
                "Media": {
                    "Document": {
                        "MimeType": "video/mp4",
                        "Size": 400_000,
                        "Attributes": [
                            {"_": "DocumentAttributeAnimated"},
                            {"_": "DocumentAttributeVideo", "Duration": 3, "W": 320, "H": 240},
                        ],
                    }
                }
            },
        }
        self.assertEqual(classify_media_message(tiny_gif), "other")

        # 5) Sticker & voice note -> "other"
        sticker_msg = {
            "id": 5,
            "file": "st.webp",
            "raw": {"Media": {"Document": {"MimeType": "image/webp", "Attributes": [{"Stickerset": {}}]}}},
        }
        voice_msg = {
            "id": 6,
            "file": "voice.ogg",
            "raw": {"Media": {"Document": {"MimeType": "audio/ogg", "Attributes": [{"Voice": True, "Duration": 5}]}}},
        }
        self.assertEqual(classify_media_message(sticker_msg), "other")
        self.assertEqual(classify_media_message(voice_msg), "other")

        # 6) Novels (.txt, .epub, .mobi, .azw3) -> "novel"
        txt_novel = {
            "id": 7,
            "file": "斗破苍穹全集.txt",
            "raw": {"Media": {"Document": {"MimeType": "text/plain", "Size": 8_000_000}}},
        }
        epub_novel = {
            "id": 8,
            "file": "诡秘之主.epub",
            "raw": {"Media": {"Document": {"MimeType": "application/epub+zip", "Size": 4_000_000}}},
        }
        azw3_novel = {
            "id": 9,
            "file": "三体.azw3",
            "raw": {"Media": {"Document": {"MimeType": "application/vnd.amazon.ebook", "Size": 3_000_000}}},
        }
        self.assertEqual(classify_media_message(txt_novel), "novel")
        self.assertEqual(classify_media_message(epub_novel), "novel")
        self.assertEqual(classify_media_message(azw3_novel), "novel")

        # 7) PDF & ZIP archives -> "archive"; Photo -> "image"
        pdf_msg = {
            "id": 10,
            "file": "light_novel.pdf",
            "raw": {"Media": {"Document": {"MimeType": "application/pdf", "Size": 2_000_000}}},
        }
        photo_msg = {"id": 11, "file": "p1.jpg", "raw": {"Media": {"Photo": {"ID": 1}}}}
        self.assertEqual(classify_media_message(pdf_msg), "archive")
        self.assertEqual(classify_media_message(photo_msg), "image")

        # 8) filter_comment_messages across media_modes
        export_data = {
            "id": 555,
            "messages": [
                real_mp4, anime_mkv, large_anim_mp4, tiny_gif, sticker_msg,
                voice_msg, txt_novel, epub_novel, azw3_novel, pdf_msg, photo_msg,
            ],
        }

        res_all = filter_comment_messages(export_data, media_mode="all")
        self.assertEqual(res_all.image_count, 1)
        self.assertEqual(res_all.video_count, 3)
        self.assertEqual(res_all.novel_count, 3)
        self.assertEqual(res_all.archive_count, 1)
        self.assertEqual(res_all.dropped_by_type, 3)  # tiny_gif, sticker, voice dropped!

        res_comic = filter_comment_messages(export_data, media_mode="comic")
        self.assertEqual(res_comic.image_count, 1)
        self.assertEqual(res_comic.video_count, 0)
        self.assertEqual(res_comic.novel_count, 0)
        self.assertEqual(res_comic.archive_count, 1)

        res_video = filter_comment_messages(export_data, media_mode="video")
        self.assertEqual(res_video.video_count, 3)
        self.assertEqual(len(res_video.kept_messages), 3)

        res_novel = filter_comment_messages(export_data, media_mode="novel")
        self.assertEqual(res_novel.novel_count, 3)
        self.assertEqual(res_novel.archive_count, 1)  # PDF/ZIP kept for novels
        self.assertEqual(res_novel.video_count, 0)
        self.assertEqual(res_novel.image_count, 0)

        # 9) extract_cover_info extracts cover_video_ids, cover_novel_ids, cover_archive_ids separately
        cover_export = {
            "id": 888,
            "messages": [
                {
                    "id": 50,
                    "file": "poster.jpg",
                    "text": "葬送的芙莉莲 第01集 #动漫",
                    "raw": {"GroupedID": 999, "Media": {"Photo": {}}},
                },
                {
                    "id": 51,
                    "file": "Frieren_01.mkv",
                    "raw": {"GroupedID": 999, "Media": {"Document": {"MimeType": "video/x-matroska", "Size": 300_000_000}}},
                },
                {
                    "id": 52,
                    "file": "原作轻小说.epub",
                    "raw": {"GroupedID": 999, "Media": {"Document": {"MimeType": "application/epub+zip", "Size": 2_000_000}}},
                },
            ],
        }
        cinfo = extract_cover_info(cover_export, 50, "fallback")
        self.assertEqual(cinfo.cover_media_ids, [50])
        self.assertEqual(cinfo.cover_video_ids, [51])
        self.assertEqual(cinfo.cover_novel_ids, [52])
        self.assertEqual(cinfo.cover_file_names[51], "Frieren_01.mkv")
        self.assertEqual(cinfo.cover_file_names[52], "原作轻小说.epub")

    def test_direct_main_post_video_and_novel_download_plus_tdl_thread_tuning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            recorded_dl_args: List[List[str]] = []

            def fake_run_tdl_video(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                if args[:2] == ["chat", "export"] and "--reply" not in args:
                    out_path = Path(args[args.index("-o") + 1])
                    out_path.write_text(
                        json.dumps(
                            {
                                "id": 10001,
                                "messages": [
                                    {
                                        "id": 500,
                                        "type": "message",
                                        "file": "Anime_EP01.mp4",
                                        "text": "葬送的芙莉莲 第01集 1080P #动漫 #番剧",
                                        "raw": {
                                            "Media": {
                                                "Document": {
                                                    "MimeType": "video/mp4",
                                                    "Size": 150_000_000,
                                                    "Attributes": [{"_": "DocumentAttributeVideo", "Duration": 1440}],
                                                }
                                            }
                                        },
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                if args[:2] == ["chat", "export"] and "--reply" in args:
                    # Channel has NO linked discussion group at all!
                    return 1, "no linked group"
                if args[0] == "dl":
                    recorded_dl_args.append(list(args))
                    in_json = Path(args[args.index("-f") + 1])
                    out_dir = Path(args[args.index("-d") + 1])
                    payload = json.loads(in_json.read_text(encoding="utf-8"))
                    for m in payload["messages"]:
                        (out_dir / f"{m['id']}_{m['file']}").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"V" * 4096)
                    return 0, "done"
                return 0, ""

            opts = DownloadOptions(output_dir=lib_dir, include_cover=True, make_cbz=False, keep_folder=True)
            link = parse_any_link("https://t.me/anime_direct_chan/500")
            assert link is not None

            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "WATCHER_POLL_INTERVAL", 0.02), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl_video):
                res = download_comic_with_tdl(
                    project_root=proj,
                    link=link,
                    opts=opts,
                    log=lambda _s: None,
                    on_progress=lambda _s, _p: None,
                )

            self.assertEqual(res.video_count, 1)
            self.assertEqual(res.source_kind, "telegram_post")
            self.assertIn(res.content_type, ("video", "anime"))
            self.assertGreater(res.downloaded_bytes, 4000)
            # Verify tdl automatically switched to -t 4 -l 2 for video batch!
            self.assertEqual(len(recorded_dl_args), 1)
            dl_call = recorded_dl_args[0]
            self.assertEqual(dl_call[dl_call.index("-t") + 1], "4")
            self.assertEqual(dl_call[dl_call.index("-l") + 1], "2")
            assert res.folder_path is not None and res.folder_path.is_dir()
            mp4_files = list(res.folder_path.rglob("*.mp4"))
            self.assertEqual(len(mp4_files), 1)

            # 2) Direct main-post novel (.epub) when comments contain ONLY text replies (no media)
            def fake_run_tdl_novel(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                if args[:2] == ["chat", "export"] and "--reply" not in args:
                    out_path = Path(args[args.index("-o") + 1])
                    out_path.write_text(
                        json.dumps(
                            {
                                "id": 10002,
                                "messages": [
                                    {
                                        "id": 600,
                                        "type": "message",
                                        "file": "诡秘之主全本.epub",
                                        "text": "诡秘之主 精校完结版 #小说 #轻小说",
                                        "raw": {
                                            "Replies": {"Comments": True, "Replies": 2},
                                            "Media": {
                                                "Document": {
                                                    "MimeType": "application/epub+zip",
                                                    "Size": 5_000_000,
                                                }
                                            },
                                        },
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                if args[:2] == ["chat", "export"] and "--reply" in args:
                    out_path = Path(args[args.index("-o") + 1])
                    # Only text comments ("感谢分享"), no media in comments!
                    out_path.write_text(
                        json.dumps(
                            {
                                "id": 20002,
                                "messages": [
                                    {"id": 9001, "type": "message", "text": "感谢大佬分享！"},
                                    {"id": 9002, "type": "message", "text": "好书收藏了"},
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                if args[0] == "dl":
                    in_json = Path(args[args.index("-f") + 1])
                    out_dir = Path(args[args.index("-d") + 1])
                    payload = json.loads(in_json.read_text(encoding="utf-8"))
                    for m in payload["messages"]:
                        (out_dir / f"{m['id']}_{m['file']}").write_bytes(b"PK\x03\x04fake-epub-content" * 200)
                    return 0, "done"
                return 0, ""

            link_novel = parse_any_link("https://t.me/novel_direct_chan/600")
            assert link_novel is not None
            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "WATCHER_POLL_INTERVAL", 0.02), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl_novel):
                res_nov = download_comic_with_tdl(
                    project_root=proj,
                    link=link_novel,
                    opts=opts,
                    log=lambda _s: None,
                    on_progress=lambda _s, _p: None,
                )

            self.assertEqual(res_nov.novel_count, 1)
            self.assertEqual(res_nov.content_type, "novel")
            self.assertEqual(res_nov.source_kind, "telegram_post")
            assert res_nov.folder_path is not None
            self.assertEqual(len(list(res_nov.folder_path.rglob("*.epub"))), 1)

            # 3) Anti-regression: comic post with ONLY cover images + text comments MUST still fail (never cover-only!)
            def fake_run_tdl_cover_only(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                if args[:2] == ["chat", "export"] and "--reply" not in args:
                    out_path = Path(args[args.index("-o") + 1])
                    out_path.write_text(
                        json.dumps(
                            {
                                "id": 10003,
                                "messages": [
                                    {
                                        "id": 700,
                                        "type": "message",
                                        "file": "open1.jpg",
                                        "text": "普通漫画封面",
                                        "raw": {"Media": {"Photo": {}}, "Replies": {"Comments": True, "Replies": 5}},
                                    },
                                    {
                                        "id": 701,
                                        "type": "message",
                                        "file": "open2.jpg",
                                        "raw": {"Media": {"Photo": {}}},
                                    },
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                if args[:2] == ["chat", "export"] and "--reply" in args:
                    out_path = Path(args[args.index("-o") + 1])
                    out_path.write_text(
                        json.dumps({"id": 20003, "messages": [{"id": 9100, "text": "求资源"}]}),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                return 0, ""

            link_comic = parse_any_link("https://t.me/comic_guard_chan/700")
            assert link_comic is not None
            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl_cover_only):
                with self.assertRaises(TdlError):
                    download_comic_with_tdl(
                        project_root=proj,
                        link=link_comic,
                        opts=opts,
                        log=lambda _s: None,
                        on_progress=lambda _s, _p: None,
                    )


class TestAutoStopQuotas(unittest.TestCase):
    @staticmethod
    def _make_multi_post_tdl_mock(
        pages_per_post: Dict[int, int],
        *,
        img_size: Tuple[int, int] = (48, 64),
        per_file_delay: float = 0.0,
        written_log: Optional[List[Tuple[int, int]]] = None,
        write_trailing_tmp: bool = False,
    ):
        def fake_run_tdl(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
            if args[:2] == ["chat", "export"] and "--reply" not in args:
                id_range = args[args.index("-i") + 1]
                lo, hi = (int(x) for x in id_range.split(","))
                post_id = next((pid for pid in pages_per_post if lo <= pid <= hi), lo + 10)
                n_pages = pages_per_post.get(post_id, 5)
                out_path = Path(args[args.index("-o") + 1])
                out_path.write_text(
                    json.dumps(
                        {
                            "id": 50000 + post_id,
                            "messages": [
                                {
                                    "id": post_id,
                                    "type": "message",
                                    "file": f"cover_{post_id}.jpg",
                                    "text": f"配额测试漫画 #{post_id} #短篇",
                                    "raw": {
                                        "Media": {"Photo": {"ID": post_id}},
                                        "Replies": {"Comments": True, "Replies": n_pages},
                                    },
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                return 0, "ok"

            if args[:2] == ["chat", "export"] and "--reply" in args:
                anchor_id = int(args[args.index("--reply") + 1])
                n_pages = pages_per_post.get(anchor_id, 5)
                out_path = Path(args[args.index("-o") + 1])
                base_mid = anchor_id * 100
                msgs = [
                    {
                        "id": base_mid + i,
                        "type": "message",
                        "file": f"page_{i:02d}.jpg",
                        "raw": {"Media": {"Photo": {"ID": base_mid + i}}},
                    }
                    for i in range(1, n_pages + 1)
                ]
                out_path.write_text(
                    json.dumps({"id": 70000 + anchor_id, "messages": msgs}, ensure_ascii=False),
                    encoding="utf-8",
                )
                return 0, "ok"

            if args[0] == "dl":
                in_json = Path(args[args.index("-f") + 1])
                out_dir = Path(args[args.index("-d") + 1])
                payload = json.loads(in_json.read_text(encoding="utf-8"))
                for m in payload["messages"]:
                    if cancel_event and cancel_event.is_set():
                        raise TdlError("任务已被用户取消。")
                    mid = int(m["id"])
                    target = out_dir / f"{mid}_{m['file']}"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(_make_jpeg_bytes(mid, size=img_size))
                    if written_log is not None:
                        written_log.append((int(payload["id"]), mid))
                    if per_file_delay > 0:
                        deadline = time.monotonic() + per_file_delay
                        while time.monotonic() < deadline:
                            if cancel_event and cancel_event.is_set():
                                if write_trailing_tmp:
                                    (out_dir / f"{mid + 1}_partial.jpg.tmp").write_bytes(b"partial-bytes")
                                raise TdlError("任务已被用户取消。")
                            time.sleep(0.01)
                return 0, "done"

            return 0, ""

        return fake_run_tdl

    def test_max_files_auto_stop_truncates_and_cancels_remaining_queue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            cfg = ConfigStore(proj)
            cfg.update(
                {
                    "output_dir": str(lib_dir),
                    "proxy": "",
                    "include_cover": True,
                    "make_cbz": True,
                    "keep_folder": True,
                    "max_download_files": 3,
                    "max_download_gb": 0.0,
                    "quota_scope": "session",
                    "quota_action": "stop_all",
                }
            )
            mgr = JobManager(proj, cfg)
            mgr.batch_cooldown_sec = 0.0

            written: List[Tuple[int, int]] = []
            fake_tdl = self._make_multi_post_tdl_mock({10: 10, 20: 8}, written_log=written)

            l1 = parse_any_link("https://t.me/quota_chan/10")
            l2 = parse_any_link("https://t.me/quota_chan/20")
            assert l1 is not None and l2 is not None

            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "WATCHER_POLL_INTERVAL", 0.02), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_tdl):
                j1 = mgr.enqueue(l1)
                j2 = mgr.enqueue(l2)
                mgr.wait_idle()

            st1 = mgr.get_job(j1.id)
            st2 = mgr.get_job(j2.id)
            assert st1 is not None and st2 is not None

            # Job 1 truncated from 10 -> 3 pages, saved cleanly, marked stopped_quota
            self.assertEqual(st1["status"], "stopped_quota")
            self.assertTrue(st1["quota_stopped"])
            self.assertIn("已达上限自动停止", st1["stage"])
            self.assertEqual(st1["image_count"], 3)
            self.assertIsNotNone(st1["comic_id"])
            self.assertTrue(st1["cbz_path"] and Path(st1["cbz_path"]).is_file())
            self.assertEqual([mid for _, mid in written], [1001, 1002, 1003])

            # Job 2 automatically cancelled!
            self.assertEqual(st2["status"], "cancelled")
            self.assertEqual(st2["stage"], "因达到下载上限自动停止")

            q_status = mgr.get_quota_status()
            self.assertTrue(q_status["quota_triggered"])
            self.assertEqual(q_status["session_files"], 3)
            self.assertEqual(q_status["max_download_files"], 3)

    def test_max_gb_live_mid_batch_stop_salvages_completed_and_reset_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            # Each 800x800 high-entropy JPEG is ~40-60KB -> 0.0001 GB (~107KB) triggers mid-batch around page 2-4!
            def _make_noisy_jpeg(seed: int) -> bytes:
                im = Image.new("RGB", (640, 640))
                px = im.load()
                assert px is not None
                for y in range(0, 640, 4):
                    for x in range(0, 640, 4):
                        v = (x * 13 + y * 29 + seed * 97) & 255
                        px[x, y] = (v, (v * 3) & 255, (v * 7) & 255)
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=95)
                return buf.getvalue()

            sample_sz = len(_make_noisy_jpeg(1))
            self.assertGreater(sample_sz, 25_000)

            cfg = ConfigStore(proj)
            cfg.update(
                {
                    "output_dir": str(lib_dir),
                    "proxy": "",
                    "include_cover": False,
                    "make_cbz": True,
                    "keep_folder": True,
                    "max_download_gb": 0.0001,  # ~107 KB
                    "max_download_files": 0,
                    "quota_scope": "session",
                    "quota_action": "stop_all",
                }
            )
            mgr = JobManager(proj, cfg)
            mgr.batch_cooldown_sec = 0.0

            written_mids: List[int] = []

            def fake_run_tdl_gb(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                if args[:2] == ["chat", "export"] and "--reply" not in args:
                    id_range = args[args.index("-i") + 1]
                    lo, hi = (int(x) for x in id_range.split(","))
                    pid = 30 if lo <= 30 <= hi else (40 if lo <= 40 <= hi else 50)
                    Path(args[args.index("-o") + 1]).write_text(
                        json.dumps(
                            {
                                "id": 60000 + pid,
                                "messages": [
                                    {
                                        "id": pid,
                                        "text": f"容量限制测试 #{pid} #短篇",
                                        "raw": {"Replies": {"Comments": True, "Replies": 10}},
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                if args[:2] == ["chat", "export"] and "--reply" in args:
                    aid = int(args[args.index("--reply") + 1])
                    msgs = [
                        {"id": aid * 100 + i, "type": "message", "file": f"p{i}.jpg", "raw": {"Media": {"Photo": {}}}}
                        for i in range(1, 11)
                    ]
                    Path(args[args.index("-o") + 1]).write_text(
                        json.dumps({"id": 70000 + aid, "messages": msgs}),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                if args[0] == "dl":
                    in_json = Path(args[args.index("-f") + 1])
                    out_dir = Path(args[args.index("-d") + 1])
                    payload = json.loads(in_json.read_text(encoding="utf-8"))
                    for m in payload["messages"]:
                        if cancel_event and cancel_event.is_set():
                            raise TdlError("任务已被用户取消。")
                        mid = int(m["id"])
                        (out_dir / f"{mid}_{m['file']}").write_bytes(_make_noisy_jpeg(mid))
                        written_mids.append(mid)
                        # Pause briefly so watcher scans and enforces GB limit mid-batch!
                        deadline = time.monotonic() + 0.08
                        while time.monotonic() < deadline:
                            if cancel_event and cancel_event.is_set():
                                (out_dir / f"{mid + 1}_inflight.jpg.tmp").write_bytes(b"incomplete")
                                raise TdlError("任务已被用户取消。")
                            time.sleep(0.01)
                    return 0, "done"
                return 0, ""

            l1 = parse_any_link("https://t.me/gb_chan/30")
            l2 = parse_any_link("https://t.me/gb_chan/40")
            l3 = parse_any_link("https://t.me/gb_chan/50")
            assert l1 is not None and l2 is not None and l3 is not None

            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "WATCHER_POLL_INTERVAL", 0.02), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl_gb):
                j1 = mgr.enqueue(l1)
                j2 = mgr.enqueue(l2)
                mgr.wait_idle()

                st1 = mgr.get_job(j1.id)
                st2 = mgr.get_job(j2.id)
                assert st1 is not None and st2 is not None

                # Stopped mid-batch (< 10 pages!), salvaged completed pages cleanly, cleaned .tmp!
                self.assertEqual(st1["status"], "stopped_quota")
                self.assertTrue(st1["quota_stopped"])
                self.assertGreaterEqual(st1["image_count"], 1)
                self.assertLess(st1["image_count"], 10)
                self.assertGreaterEqual(st1["downloaded_bytes"], int(0.0001 * tdl_engine.BYTES_PER_GB))
                self.assertTrue(st1["folder_path"] and Path(st1["folder_path"]).is_dir())
                self.assertEqual(list(Path(st1["folder_path"]).rglob("*.tmp")), [])

                # Queued job 2 cancelled
                self.assertEqual(st2["status"], "cancelled")
                self.assertEqual(st2["stage"], "因达到下载上限自动停止")

                q1 = mgr.get_quota_status()
                self.assertTrue(q1["quota_triggered"])
                self.assertGreater(q1["session_bytes"], 0)
                self.assertGreater(q1["session_files"], 0)

                # reset_session_quota() clears counters & allows subsequent downloads cleanly!
                q_reset = mgr.reset_session_quota()
                self.assertEqual(q_reset["session_bytes"], 0)
                self.assertEqual(q_reset["session_files"], 0)
                self.assertFalse(q_reset["quota_triggered"])
                self.assertEqual(q_reset["quota_reason"], "")

                cfg.update({"max_download_gb": 0.0})
                j3 = mgr.enqueue(l3)
                mgr.wait_idle()
                st3 = mgr.get_job(j3.id)
                assert st3 is not None
                self.assertEqual(st3["status"], "done", st3.get("error"))
                self.assertEqual(st3["image_count"], 10)
                self.assertFalse(st3["quota_stopped"])

    def test_quota_action_finish_current_vs_stop_all_and_per_job_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            # 1) quota_action = "finish_current": Job 1 (6 pages) finishes all 6, then Job 2 is cancelled!
            cfg = ConfigStore(proj)
            cfg.update(
                {
                    "output_dir": str(lib_dir),
                    "proxy": "",
                    "include_cover": False,
                    "make_cbz": False,
                    "keep_folder": True,
                    "max_download_files": 4,
                    "max_download_gb": 0.0,
                    "quota_scope": "session",
                    "quota_action": "finish_current",
                }
            )
            mgr = JobManager(proj, cfg)
            mgr.batch_cooldown_sec = 0.0

            fake_tdl = self._make_multi_post_tdl_mock({10: 6, 20: 6, 30: 5, 40: 5})
            l1 = parse_any_link("https://t.me/mode_chan/10")
            l2 = parse_any_link("https://t.me/mode_chan/20")
            l3 = parse_any_link("https://t.me/mode_chan/30")
            l4 = parse_any_link("https://t.me/mode_chan/40")
            assert l1 and l2 and l3 and l4

            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "WATCHER_POLL_INTERVAL", 0.02), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_tdl):
                j1 = mgr.enqueue(l1)
                j2 = mgr.enqueue(l2)
                mgr.wait_idle()

                st1 = mgr.get_job(j1.id)
                st2 = mgr.get_job(j2.id)
                assert st1 is not None and st2 is not None

                self.assertEqual(st1["status"], "done")
                self.assertFalse(st1["quota_stopped"])
                self.assertEqual(st1["image_count"], 6)  # Finished current completely!
                self.assertEqual(st2["status"], "cancelled")
                self.assertEqual(st2["stage"], "因达到下载上限自动停止")
                self.assertTrue(mgr.get_quota_status()["quota_triggered"])
                self.assertEqual(mgr.get_quota_status()["session_files"], 6)

                # 2) quota_scope = "per_job" + quota_action = "stop_all": each job capped independently at 2!
                mgr.reset_session_quota()
                cfg.update(
                    {
                        "max_download_files": 2,
                        "quota_scope": "per_job",
                        "quota_action": "stop_all",
                    }
                )
                j3 = mgr.enqueue(l3)
                j4 = mgr.enqueue(l4)
                mgr.wait_idle()

                st3 = mgr.get_job(j3.id)
                st4 = mgr.get_job(j4.id)
                assert st3 is not None and st4 is not None
                self.assertEqual(st3["status"], "stopped_quota")
                self.assertEqual(st3["image_count"], 2)
                self.assertTrue(st3["quota_stopped"])
                self.assertEqual(st4["status"], "stopped_quota")
                self.assertEqual(st4["image_count"], 2)
                self.assertTrue(st4["quota_stopped"])

    def test_telethon_progress_callback_gb_stop_and_telegraph_file_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            # 1) Telethon progress_callback aborts huge video mid-stream when GB cap hits, keeping finished video 1!
            def _make_vid_msg(mid: int, name: str, size: int):
                return SimpleNamespace(
                    id=mid,
                    photo=None,
                    document=SimpleNamespace(mime_type="video/mp4", size=size, attributes=[]),
                    sticker=None,
                    gif=None,
                    video=object(),
                    voice=None,
                    raw_text="动漫视频合集 #动漫" if mid == 10 else "",
                    message="",
                    entities=[],
                    media=None,
                    grouped_id=None,
                    replies=SimpleNamespace(comments=True, replies=2) if mid == 10 else None,
                    from_id=SimpleNamespace(user_id=1),
                    file=SimpleNamespace(ext=".mp4", name=name, size=size),
                )

            cover_msg = _make_vid_msg(10, "ep0.mp4", 10_000)
            cover_msg.photo = object()
            cover_msg.document = None
            cover_msg.video = None
            reply_msgs = [
                _make_vid_msg(201, "ep01.mp4", 60_000),
                _make_vid_msg(202, "ep02.mp4", 500_000),
            ]
            aborted_mid_stream = [False]

            class FakeVideoClient:
                def __init__(self, *args, **kwargs):
                    pass

                async def connect(self):
                    return None

                async def disconnect(self):
                    return None

                async def is_user_authorized(self):
                    return True

                async def get_entity(self, target):
                    return SimpleNamespace(title="动漫视频频道", username="anime_tl")

                async def get_messages(self, entity, ids=None):
                    return cover_msg

                async def iter_messages(self, entity, reply_to=None, reverse=False, **kwargs):
                    for m in reply_msgs:
                        yield m

                async def download_media(self, msg, file=None, progress_callback=None):
                    target = Path(str(file))
                    if int(msg.id) == 201:
                        data = b"\x00\x00\x00\x18ftypmp42" + b"A" * 60_000
                        if progress_callback:
                            progress_callback(len(data), len(data))
                        target.write_bytes(data)
                        return str(target)
                    # Video 202 streams 200KB -> progress_callback triggers QuotaExceededError at ~107KB!
                    target.write_bytes(b"partial")
                    try:
                        if progress_callback:
                            progress_callback(200_000, 500_000)
                    except QuotaExceededError:
                        aborted_mid_stream[0] = True
                        raise
                    return str(target)

            opts = DownloadOptions(
                output_dir=lib_dir,
                include_cover=False,
                make_cbz=False,
                keep_folder=True,
                engine="telethon",
                telethon_api_id="12345",
                telethon_api_hash="hash123",
                max_download_gb=0.0001,  # ~107 KB
                quota_scope="session",
                quota_action="stop_all",
            )
            link = parse_any_link("https://t.me/anime_tl/10")
            assert link is not None

            with mock.patch("telethon.TelegramClient", FakeVideoClient):
                res = telethon_engine.download_comic_with_telethon(
                    project_root=proj,
                    link=link,
                    opts=opts,
                    log=lambda _s: None,
                    on_progress=lambda _s, _p: None,
                )

            self.assertTrue(aborted_mid_stream[0])
            self.assertTrue(res.quota_stopped)
            self.assertEqual(res.video_count, 1)  # Video 201 salvaged; partial 202 discarded!

            # 2) Telegraph file-count auto-stop truncates 5 images to 2
            api_payload = {
                "ok": True,
                "result": {
                    "title": "Telegraph配额测试",
                    "content": [
                        {"tag": "img", "attrs": {"src": f"/file/p{i}.jpg"}} for i in range(1, 6)
                    ],
                },
            }

            def fake_tgph_http(opener, url, *, timeout, referer=None):
                if "api.telegra.ph/getPage/" in url:
                    return json.dumps(api_payload).encode("utf-8"), "application/json"
                idx = int(url.rsplit("/p", 1)[1].split(".")[0])
                return _make_jpeg_bytes(500 + idx), "image/jpeg"

            tgph_link = parse_any_link("https://telegra.ph/Quota-Test-01")
            assert tgph_link is not None
            opts_tgph = DownloadOptions(
                output_dir=lib_dir,
                make_cbz=False,
                keep_folder=True,
                max_download_files=2,
                quota_scope="session",
                quota_action="stop_all",
            )
            with mock.patch.object(telegraph, "_http_get_bytes", side_effect=fake_tgph_http):
                res_tgph = telegraph.download_comic_from_telegraph(
                    project_root=proj,
                    link=tgph_link,
                    opts=opts_tgph,
                    log=lambda _s: None,
                    on_progress=lambda _s, _p: None,
                )

            self.assertTrue(res_tgph.quota_stopped)
            self.assertEqual(res_tgph.image_count, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
