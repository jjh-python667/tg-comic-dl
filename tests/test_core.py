from __future__ import annotations

import json
import tempfile
import threading
import unittest
from unittest import mock
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image

from src.jobs import ConfigStore, JobManager
from src.packager import organize_and_package
from src.parser import (
    extract_cover_info,
    extract_links_from_text,
    filter_comment_messages,
    parse_telegram_link,
    sanitize_filename,
)
from src.proxy_detect import normalize_proxy_url
from src.server import make_handler


class TestParser(unittest.TestCase):
    def test_parse_public_and_private_links(self) -> None:
        l1 = parse_telegram_link("https://t.me/comic_chan/1234")
        assert l1 is not None
        self.assertEqual((l1.chat, l1.post_id, l1.is_private), ("comic_chan", 1234, False))

        l2 = parse_telegram_link("https://t.me/comic_chan/1234?comment=5678")
        assert l2 is not None
        self.assertEqual((l2.chat, l2.post_id, l2.comment_id), ("comic_chan", 1234, 5678))

        l3 = parse_telegram_link("https://t.me/c/1924435530/48334?single")
        assert l3 is not None
        self.assertEqual((l3.chat, l3.post_id, l3.is_private, l3.is_single), ("1924435530", 48334, True, True))
        self.assertEqual(l3.canonical_url, "https://t.me/c/1924435530/48334?single")

        l4 = parse_telegram_link("t.me/s/my_chan/99")
        assert l4 is not None
        self.assertEqual((l4.chat, l4.post_id, l4.is_private), ("my_chan", 99, False))

        l5 = parse_telegram_link("https://t.me/c/1492447836/251015/251021")
        assert l5 is not None
        self.assertEqual((l5.chat, l5.post_id, l5.topic_id), ("1492447836", 251021, 251015))
        self.assertEqual(l5.canonical_url, "https://t.me/c/1492447836/251021?thread=251015")

    def test_extract_and_dedup_links(self) -> None:
        text = """
        第一本 https://t.me/comic_a/100
        单条相册成员 https://t.me/comic_a/100?single
        独立评论链接 https://t.me/comic_a/100?comment=999
        https://t.me/c/123456789/42?single
        无效文字
        """
        links = extract_links_from_text(text)
        # Whole post, single album member (?single), and specific comment (?comment=) all remain distinct
        self.assertEqual(len(links), 4)
        self.assertEqual(links[0].canonical_url, "https://t.me/comic_a/100")
        self.assertEqual(links[1].canonical_url, "https://t.me/comic_a/100?single")
        self.assertEqual(links[2].canonical_url, "https://t.me/comic_a/100?comment=999")
        self.assertEqual(links[3].canonical_url, "https://t.me/c/123456789/42?single")

    def test_sanitize_filename_windows(self) -> None:
        self.assertEqual(sanitize_filename('【汉化】测试:漫画/第一话?*...  '), "【汉化】测试 漫画 第一话")
        self.assertEqual(sanitize_filename("CON", fallback="comic_1"), "comic_1")

    def test_extract_cover_info_album(self) -> None:
        export_data = {
            "id": 999888,
            "messages": [
                {
                    "id": 100,
                    "type": "message",
                    "file": "cover1.jpg",
                    "text": "#漫画 #完结\n[作者名] 示例漫画第一卷\n更多介绍",
                    "raw": {
                        "GroupedID": 55555,
                        "Media": {"Photo": {"ID": 1}},
                        "Replies": {"Comments": True, "Replies": 42},
                    },
                },
                {
                    "id": 101,
                    "type": "message",
                    "file": "cover2.jpg",
                    "text": "",
                    "raw": {
                        "GroupedID": 55555,
                        "Media": {"Photo": {"ID": 2}},
                    },
                },
            ],
        }
        # User copied the link of the 2nd photo (id=101), not id=100
        info = extract_cover_info(export_data, 101, "fallback")
        self.assertEqual(info.title, "[作者名] 示例漫画第一卷")
        self.assertEqual(info.reply_anchor_ids[0], 100)
        self.assertEqual(info.expected_replies, 42)
        self.assertEqual(info.cover_media_ids, [100, 101])

    def test_filter_comment_messages_uploader_and_stickers(self) -> None:
        # 10 pages from uploader + 1 reader meme + 1 sticker
        msgs = [
            {"id": 200 + i, "type": "message", "file": f"p{i}.jpg", "raw": {"FromID": {"UserID": 1}, "Media": {"Photo": {}}}}
            for i in range(10, 0, -1)
        ]
        msgs.append({"id": 205, "type": "message", "file": "meme.jpg", "raw": {"FromID": {"UserID": 99}, "Media": {"Photo": {}}}})
        msgs.append({"id": 206, "type": "message", "file": "sticker.webp", "raw": {"FromID": {"UserID": 1}, "Media": {"Document": {"MimeType": "image/webp", "Attributes": [{"Stickerset": {}}]}}}})
        export_data = {"id": 777777, "messages": msgs}

        # Default keeps ALL non-sticker images so chapters from multiple uploaders are never dropped
        res_default = filter_comment_messages(export_data, only_images_and_comics=True)
        self.assertEqual(res_default.image_count, 11)
        self.assertEqual(res_default.dropped_by_type, 1)
        self.assertEqual(res_default.dropped_by_uploader, 0)

        # Explicit only_main_uploader=True filters out stray reader meme when uploader dominates (>=85%)
        res_strict = filter_comment_messages(export_data, only_images_and_comics=True, only_main_uploader=True)
        self.assertEqual(res_strict.image_count, 10)
        self.assertEqual(res_strict.dropped_by_type, 1)
        self.assertEqual(res_strict.dropped_by_uploader, 1)
        self.assertEqual([m["id"] for m in res_strict.kept_messages], [200 + i for i in range(1, 11)])

    def test_extract_cover_info_adjacent_timestamp_fallback(self) -> None:
        # Opening post has 2 images without GroupedID; user copied 2nd image (#101), comments live on #100
        export_data = {
            "id": 999888,
            "messages": [
                {
                    "id": 100,
                    "type": "message",
                    "file": "open1.jpg",
                    "date": 1700000000,
                    "text": "完整漫画标题",
                    "raw": {"Media": {"Photo": {}}, "Replies": {"Comments": True, "Replies": 42}},
                },
                {
                    "id": 101,
                    "type": "message",
                    "file": "open2.jpg",
                    "date": 1700000001,
                    "text": "",
                    "raw": {"Media": {"Photo": {}}},
                },
            ],
        }
        info = extract_cover_info(export_data, 101, "fallback")
        self.assertEqual(info.reply_anchor_ids[0], 100)
        self.assertEqual(info.expected_replies, 42)

    def test_proxy_normalize(self) -> None:
        self.assertEqual(normalize_proxy_url("127.0.0.1:7897"), "http://127.0.0.1:7897")
        self.assertEqual(normalize_proxy_url("http=127.0.0.1:7897;https=127.0.0.1:7897"), "http://127.0.0.1:7897")
        self.assertEqual(normalize_proxy_url("socks5://127.0.0.1:10808"), "socks5://127.0.0.1:10808")


class TestPackagerAndServer(unittest.TestCase):
    def test_sort_rename_cbz_and_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_comments = root / "raw_comments"
            raw_cover = root / "raw_cover"
            out_dir = root / "out"
            raw_comments.mkdir()
            raw_cover.mkdir()

            # Create cover + 3 pages with non-lexicographic message IDs (9, 10, 100)
            Image.new("RGB", (60, 80), (200, 50, 50)).save(raw_cover / "50_cover.jpg")
            Image.new("RGB", (60, 80), (50, 200, 50)).save(raw_comments / "9_page.jpg")
            Image.new("RGBA", (60, 80), (50, 50, 200, 180)).save(raw_comments / "10_page.png")
            Image.new("RGB", (60, 80), (220, 220, 50)).save(raw_comments / "100_page.webp")

            res = organize_and_package(
                output_root=out_dir,
                title="测试漫画:第一卷",
                post_id=50,
                comment_raw_dir=raw_comments,
                cover_raw_dir=raw_cover,
                make_cbz=True,
                make_pdf=True,
                keep_folder=True,
            )

            self.assertEqual(res.image_count, 3)
            self.assertEqual(res.cover_count, 1)
            assert res.folder_path is not None and res.folder_path.exists()
            saved = sorted(p.name for p in res.folder_path.iterdir())
            self.assertEqual(saved, ["000_cover.jpg", "001.jpg", "002.png", "003.webp"])

            assert res.cbz_path is not None and res.cbz_path.exists()
            with zipfile.ZipFile(res.cbz_path, "r") as zf:
                self.assertEqual(zf.namelist(), ["000_cover.jpg", "001.jpg", "002.png", "003.webp"])

            assert res.pdf_path is not None and res.pdf_path.exists()
            self.assertGreater(res.pdf_path.stat().st_size, 500)

    def test_full_42_comment_pages_plus_2_opening_covers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_comments = root / "raw_comments"
            raw_cover = root / "raw_cover"
            out_dir = root / "out"
            raw_comments.mkdir()
            raw_cover.mkdir()

            # 2 opening cover images + 42 comment pages across multiple albums
            for cid in (100, 101):
                Image.new("RGB", (40, 60), (200, 100, 100)).save(raw_cover / f"{cid}_open.jpg")
            for idx in range(1, 43):
                Image.new("RGB", (40, 60), (100, 150, 200)).save(raw_comments / f"{5000 + idx}_page.jpg")

            res = organize_and_package(
                output_root=out_dir,
                title="四十二页完整漫画",
                post_id=100,
                comment_raw_dir=raw_comments,
                cover_raw_dir=raw_cover,
                make_cbz=True,
                make_pdf=False,
                keep_folder=True,
            )
            self.assertEqual(res.cover_count, 2)
            self.assertEqual(res.image_count, 42)
            assert res.cbz_path is not None
            with zipfile.ZipFile(res.cbz_path, "r") as zf:
                names = zf.namelist()
                self.assertEqual(len(names), 44)
                self.assertEqual(names[0], "000_cover_01.jpg")
                self.assertEqual(names[1], "000_cover_02.jpg")
                self.assertEqual(names[2], "001.jpg")
                self.assertEqual(names[-1], "042.jpg")

    def test_http_server_endpoints(self) -> None:
        proj = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            tmp_proj = Path(tmp)
            (tmp_proj / "web").mkdir()
            (tmp_proj / "web" / "index.html").write_text((proj / "web" / "index.html").read_text(encoding="utf-8"), encoding="utf-8")

            cfg = ConfigStore(tmp_proj)
            cfg.update({"output_dir": str(tmp_proj / "test_library")})
            mgr = JobManager(tmp_proj, cfg)
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(tmp_proj, cfg, mgr))
            port = server.server_port
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as resp:
                    html = resp.read().decode("utf-8")
                    self.assertIn("纸飞机评论区漫画一键下载器", html)

                with mock.patch("src.server.tdl_login_state", return_value="logged_out"), \
                     urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status") as resp:
                    st = json.loads(resp.read().decode("utf-8"))
                    self.assertIn("config", st)
                    self.assertIn("tdl_logged_in", st)

                # Invalid link returns 400 with friendly Chinese error
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/jobs",
                    data=json.dumps({"links": "not a link"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req)
                self.assertEqual(ctx.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
