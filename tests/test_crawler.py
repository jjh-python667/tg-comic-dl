from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest import mock

from PIL import Image

from src import channels, subscriptions, tdl_engine, telegraph
from src.channels import extract_channel_posts, extract_saved_messages, fetch_channel_posts
from src.library import ComicLibrary
from src.parser import (
    extract_cover_info,
    extract_inline_button_urls,
    extract_links_from_text,
    extract_telegraph_urls,
    extract_telegraph_urls_from_message,
    filter_comment_messages,
    normalize_telegraph_url,
    parse_any_link,
    parse_saved_link,
    parse_telegraph_link,
)
from src.subscriptions import SubscriptionStore
from src.tdl_engine import NotLoggedInError, TdlError


def _make_jpeg_bytes(seed: int, size: Tuple[int, int] = (32, 32)) -> bytes:
    im = Image.new("RGB", size, ((seed * 41) % 256, (seed * 79) % 256, (seed * 113) % 256))
    im.putpixel((seed % size[0], (seed // size[0]) % size[1]), (255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _make_fake_project(tmp_root: Path) -> Path:
    proj = tmp_root / "proj"
    (proj / "bin").mkdir(parents=True, exist_ok=True)
    (proj / "bin" / "tdl.exe").write_bytes(b"fake-tdl")
    return proj


class TestParserEnhancements(unittest.TestCase):
    def test_saved_direct_link_parsing_and_extraction(self) -> None:
        link = parse_any_link("tg://saved/520")
        assert link is not None
        self.assertEqual(link.chat, "saved")
        self.assertEqual(link.post_id, 520)
        self.assertTrue(link.is_saved_direct)
        self.assertFalse(link.is_private)
        self.assertFalse(link.is_telegraph)
        self.assertEqual(link.canonical_url, "tg://saved/520")
        self.assertEqual(link.dedup_key, ("saved", 520))

        with_punct = parse_saved_link("直接下载 tg://saved/888。")
        assert with_punct is not None
        self.assertEqual(with_punct.post_id, 888)
        self.assertEqual(with_punct.canonical_url, "tg://saved/888")

        self.assertIsNone(parse_any_link("tg://saved/0"))
        self.assertIsNone(parse_any_link("tg://saved/abc"))
        self.assertIsNone(parse_any_link("tg://saved/"))

        mixed = """
        收藏夹直存：tg://saved/520，重复 tg://saved/520
        普通范围：https://t.me/comic_hub/10-11
        文章外链：https://teletype.in/@manga_artist/summer-ch1
        老外链：https://telegra.ph/Old-Comic-01-01
        """
        links = extract_links_from_text(mixed)
        self.assertEqual(
            [ln.canonical_url for ln in links],
            [
                "tg://saved/520",
                "https://t.me/comic_hub/10",
                "https://t.me/comic_hub/11",
                "https://teletype.in/@manga_artist/summer-ch1",
                "https://telegra.ph/Old-Comic-01-01",
            ],
        )
        self.assertTrue(links[0].is_saved_direct)
        self.assertTrue(links[3].is_telegraph)
        self.assertEqual(links[3].telegraph_host, "teletype.in")

    def test_teletype_url_recognition_and_normalization(self) -> None:
        ln = parse_any_link("https://www.teletype.in/@artist_cn/chapter-01?ref=tg")
        assert ln is not None
        self.assertTrue(ln.is_telegraph)
        self.assertEqual(ln.chat, "teletype.in")
        self.assertEqual(ln.telegraph_host, "teletype.in")
        self.assertEqual(ln.telegraph_path, "@artist_cn/chapter-01")
        self.assertEqual(ln.canonical_url, "https://teletype.in/@artist_cn/chapter-01")
        self.assertGreater(ln.post_id, 0)
        self.assertLess(ln.post_id, 1 << 48)

        # Deterministic post_id regardless of scheme / www / query
        ln2 = parse_telegraph_link("teletype.in/@artist_cn/chapter-01。")
        assert ln2 is not None
        self.assertEqual(ln.post_id, ln2.post_id)

        # Reject non-article teletype URLs (root, profile page, static assets)
        self.assertIsNone(normalize_telegraph_url("https://teletype.in/"))
        self.assertIsNone(normalize_telegraph_url("https://teletype.in/@artist_cn"))
        self.assertIsNone(normalize_telegraph_url("https://teletype.in/static/app.js"))

        urls = extract_telegraph_urls(
            "看这三篇 https://teletype.in/@u1/p1 和 https://telegra.ph/P2-01 和 https://graph.org/P3-02"
        )
        self.assertEqual(
            urls,
            [
                "https://teletype.in/@u1/p1",
                "https://telegra.ph/P2-01",
                "https://graph.org/P3-02",
            ],
        )

    def test_inline_button_url_extraction_and_cover_comment_exposure(self) -> None:
        # 1) Standard Go gotd/td ReplyMarkup shape
        msg_go = {
            "id": 100,
            "type": "message",
            "file": "cover.jpg",
            "text": "完整版请点击下方按钮",
            "raw": {
                "Media": {"Photo": {"ID": 1}},
                "Replies": {"Comments": True, "Replies": 3},
                "ReplyMarkup": {
                    "Rows": [
                        {
                            "Buttons": [
                                {"Text": "点击阅读完整版", "URL": "https://telegra.ph/Button-Comic-01-01"},
                                {"Text": "备用通道", "URL": "https://teletype.in/@studio/full-ver"},
                            ]
                        },
                        {
                            "Buttons": [
                                {"Text": "点赞", "Data": "like_1"},
                                {"Text": "加入主频道", "URL": "https://t.me/main_channel/888"},
                                {"Text": "重复链接", "URL": "https://telegra.ph/Button-Comic-01-01"},
                            ]
                        },
                    ]
                },
            },
        }
        btn_urls = extract_inline_button_urls(msg_go)
        self.assertEqual(
            btn_urls,
            [
                "https://telegra.ph/Button-Comic-01-01",
                "https://teletype.in/@studio/full-ver",
                "https://t.me/main_channel/888",
            ],
        )

        # Telegraph extractor automatically captures inline button Telegraph/Teletype URLs
        self.assertEqual(
            extract_telegraph_urls_from_message(msg_go),
            [
                "https://telegra.ph/Button-Comic-01-01",
                "https://teletype.in/@studio/full-ver",
            ],
        )

        # 2) Wrapped Go JSON / snake_case shape
        msg_wrapped = {
            "id": 200,
            "type": "message",
            "text": "评论区按钮",
            "raw": {
                "reply_markup": {
                    "ReplyInlineMarkup": {
                        "rows": [
                            {
                                "buttons": [
                                    {"KeyboardButtonURL": {"url": "https://graph.org/Wrapped-Btn-02-02"}},
                                ]
                            }
                        ]
                    }
                }
            },
        }
        self.assertEqual(extract_inline_button_urls(msg_wrapped), ["https://graph.org/Wrapped-Btn-02-02"])

        # 3) CoverInfo and FilteredComments both expose inline_button_urls & telegraph_urls
        cover = extract_cover_info({"id": 555, "messages": [msg_go]}, 100, "fallback")
        self.assertEqual(cover.inline_button_urls, btn_urls)
        self.assertEqual(
            cover.telegraph_urls,
            ["https://telegra.ph/Button-Comic-01-01", "https://teletype.in/@studio/full-ver"],
        )

        filtered = filter_comment_messages({"id": 777, "messages": [msg_wrapped]})
        self.assertEqual(filtered.inline_button_urls, ["https://graph.org/Wrapped-Btn-02-02"])
        self.assertEqual(filtered.telegraph_urls, ["https://graph.org/Wrapped-Btn-02-02"])


class TestTelegraphResilienceAndTeletype(unittest.TestCase):
    def test_teletype_html_extraction(self) -> None:
        html_doc = """
        <!doctype html>
        <html>
        <head>
          <meta property="og:title" content="夏日特刊 第1话 — Teletype" />
          <meta property="og:description" content="全彩条漫测试简介" />
          <title>夏日特刊 第1话 — Teletype</title>
        </head>
        <body>
          <header><img src="/assets/logo.png" class="site-logo" /></header>
          <article>
            <img class="author-avatar" src="https://img.teletype.in/avatar.jpg" />
            <figure>
              <img data-src="https://img.teletype.in/files/page1.jpg" src="data:image/gif;base64,R0lGODlhAQAB" />
              <noscript><img src="https://img.teletype.in/files/page1.jpg" /></noscript>
            </figure>
            <figure>
              <img srcset="https://img.teletype.in/files/page2_sm.jpg 480w, https://img.teletype.in/files/page2_hd.jpg 1280w" />
            </figure>
            <img src="/static/share.svg" />
            <p><a href="https://teletype.in/@comic_studio/summer-ch2">下一部分</a></p>
            <p><a href="https://teletype.in/@comic_studio/index">目录索引</a></p>
          </article>
        </body>
        </html>
        """
        called_urls: List[str] = []

        def fake_get(opener, url, *, timeout, referer=None):
            called_urls.append(url)
            return html_doc.encode("utf-8"), "text/html; charset=utf-8"

        with mock.patch.object(telegraph, "_http_get_bytes", side_effect=fake_get):
            page = telegraph.fetch_telegraph_page("https://teletype.in/@comic_studio/summer-ch1", retry_backoff_base=0)

        self.assertEqual(called_urls, ["https://teletype.in/@comic_studio/summer-ch1"])
        self.assertEqual(page.host, "teletype.in")
        self.assertEqual(page.title, "夏日特刊 第1话")
        self.assertEqual(page.author_name, "comic_studio")
        self.assertEqual(page.description, "全彩条漫测试简介")
        self.assertEqual(
            page.image_urls,
            [
                "https://img.teletype.in/files/page1.jpg",
                "https://img.teletype.in/files/page2_hd.jpg",
            ],
        )
        self.assertEqual(page.chained_urls, ["https://teletype.in/@comic_studio/summer-ch2"])

        # End-to-end download_comic_from_telegraph works seamlessly on teletype.in links
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            def fake_e2e_get(opener, url, *, timeout, referer=None):
                if url == "https://teletype.in/@comic_studio/summer-ch1":
                    return html_doc.encode("utf-8"), "text/html; charset=utf-8"
                if url == "https://teletype.in/@comic_studio/summer-ch2":
                    ch2 = '<article><img src="https://img.teletype.in/files/page3.jpg" /></article>'
                    return ch2.encode("utf-8"), "text/html; charset=utf-8"
                if "page1" in url:
                    return _make_jpeg_bytes(1), "image/jpeg"
                if "page2_hd" in url:
                    return _make_jpeg_bytes(2), "image/jpeg"
                if "page3" in url:
                    return _make_jpeg_bytes(3), "image/jpeg"
                raise OSError(f"Unexpected: {url}")

            link = parse_any_link("https://teletype.in/@comic_studio/summer-ch1")
            assert link is not None and link.is_telegraph
            opts = tdl_engine.DownloadOptions(output_dir=lib_dir, make_cbz=True, keep_folder=True)
            with mock.patch.object(telegraph, "_http_get_bytes", side_effect=fake_e2e_get):
                res = telegraph.download_comic_from_telegraph(
                    project_root=proj,
                    link=link,
                    opts=opts,
                    log=lambda _s: None,
                    on_progress=lambda _s, _p: None,
                )
            self.assertEqual(res.source_kind, "telegraph")
            self.assertEqual(res.image_count, 3)
            self.assertTrue(res.cbz_path and res.cbz_path.is_file())

    def test_cdn_mirror_failover_bidirectional(self) -> None:
        self.assertEqual(
            telegraph.get_telegraph_mirror_url("https://telegra.ph/file/abc123.jpg"),
            "https://graph.org/file/abc123.jpg",
        )
        self.assertEqual(
            telegraph.get_telegraph_mirror_url("https://graph.org/file/xyz999.png"),
            "https://telegra.ph/file/xyz999.png",
        )
        self.assertIsNone(telegraph.get_telegraph_mirror_url("https://img.teletype.in/files/a.jpg"))

        with tempfile.TemporaryDirectory() as tmp:
            dest1 = Path(tmp) / "out1"
            page1 = telegraph.TelegraphPage(
                url="https://telegra.ph/Mirror-Test-01",
                host="telegra.ph",
                path="Mirror-Test-01",
                title="镜像测试",
                image_urls=[
                    "https://telegra.ph/file/p1.jpg",
                    "https://telegra.ph/file/p2.jpg",
                ],
            )
            requested: List[str] = []

            def fake_get_1(opener, url, *, timeout, referer=None):
                requested.append(url)
                if url.startswith("https://telegra.ph/file/p1.jpg"):
                    raise TimeoutError("timed out")
                if url.startswith("https://telegra.ph/file/p2.jpg"):
                    raise urllib.error.HTTPError(url, 502, "Bad Gateway", hdrs=None, fp=None)
                if url == "https://graph.org/file/p1.jpg":
                    return _make_jpeg_bytes(11), "image/jpeg"
                if url == "https://graph.org/file/p2.jpg":
                    return _make_jpeg_bytes(22), "image/jpeg"
                raise OSError(f"Unexpected: {url}")

            with mock.patch.object(telegraph, "fetch_telegraph_page", return_value=page1), \
                 mock.patch.object(telegraph, "_http_get_bytes", side_effect=fake_get_1):
                stats1 = telegraph.download_telegraph_images(
                    [page1.url], dest1, concurrency=1, retries=3, retry_backoff_base=0
                )

            self.assertEqual(stats1.downloaded_images, 2)
            self.assertEqual(stats1.failed_images, 0)
            self.assertEqual(stats1.mirror_failovers, 2)
            self.assertIn("https://graph.org/file/p1.jpg", requested)
            self.assertIn("https://graph.org/file/p2.jpg", requested)
            self.assertEqual(len(list(dest1.glob("*.jpg"))), 2)

            # Reverse failover (graph.org -> telegra.ph) works even when retries=1
            dest2 = Path(tmp) / "out2"
            page2 = telegraph.TelegraphPage(
                url="https://graph.org/Mirror-Rev-01",
                host="graph.org",
                path="Mirror-Rev-01",
                title="反向镜像测试",
                image_urls=["https://graph.org/file/rev.jpg"],
            )

            def fake_get_2(opener, url, *, timeout, referer=None):
                if url == "https://graph.org/file/rev.jpg":
                    raise ConnectionResetError("connection dropped")
                if url == "https://telegra.ph/file/rev.jpg":
                    return _make_jpeg_bytes(33), "image/jpeg"
                raise OSError(f"Unexpected: {url}")

            with mock.patch.object(telegraph, "fetch_telegraph_page", return_value=page2), \
                 mock.patch.object(telegraph, "_http_get_bytes", side_effect=fake_get_2):
                stats2 = telegraph.download_telegraph_images(
                    [page2.url], dest2, concurrency=1, retries=1, retry_backoff_base=0
                )

            self.assertEqual(stats2.downloaded_images, 1)
            self.assertEqual(stats2.failed_images, 0)
            self.assertEqual(stats2.mirror_failovers, 1)

    def test_chained_multipart_following_dedup_and_max_chain_cap(self) -> None:
        api_pages: Dict[str, Dict[str, Any]] = {
            "Multi-Part-1-01-01": {
                "title": "长篇全彩漫画 Part 1",
                "content": [
                    {"tag": "img", "attrs": {"src": "/file/m1.jpg"}},
                    {"tag": "img", "attrs": {"src": "/file/m2.jpg"}},
                    {
                        "tag": "p",
                        "children": [
                            {"tag": "a", "attrs": {"href": "https://graph.org/Multi-Part-2-01-01"}, "children": ["下一部分 →"]},
                            " | ",
                            {"tag": "a", "attrs": {"href": "https://telegra.ph/Channel-Index-01-01"}, "children": ["频道目录合集"]},
                        ],
                    },
                ],
            },
            "Multi-Part-2-01-01": {
                "title": "长篇全彩漫画 Part 2",
                "content": [
                    {"tag": "img", "attrs": {"src": "/file/m3.jpg"}},
                    {
                        "tag": "p",
                        "children": [
                            {"tag": "a", "attrs": {"href": "https://telegra.ph/Multi-Part-1-01-01"}, "children": ["上一部分"]},
                            " | ",
                            {"tag": "a", "attrs": {"href": "https://telegra.ph/Multi-Part-3-01-01"}, "children": ["Part 3"]},
                        ],
                    },
                ],
            },
            "Multi-Part-3-01-01": {
                "title": "长篇全彩漫画 Part 3",
                "content": [
                    {"tag": "img", "attrs": {"src": "/file/m4.jpg"}},
                    # Self-cycle back to Part 1 should be ignored
                    {"tag": "a", "attrs": {"href": "https://telegra.ph/Multi-Part-1-01-01"}, "children": ["Part 1"]},
                ],
            },
        }
        fetched_api_paths: List[str] = []

        def fake_get(opener, url, *, timeout, referer=None):
            if "/getPage/" in url:
                slug = url.split("/getPage/", 1)[1].split("?", 1)[0]
                fetched_api_paths.append(slug)
                res = api_pages[slug]
                return json.dumps({"ok": True, "result": res}, ensure_ascii=False).encode("utf-8"), "application/json"
            if "/file/m" in url:
                num = int(url.split("/file/m", 1)[1].split(".", 1)[0])
                return _make_jpeg_bytes(num), "image/jpeg"
            raise OSError(f"Unexpected URL: {url}")

        with tempfile.TemporaryDirectory() as tmp:
            dest_follow = Path(tmp) / "follow"
            with mock.patch.object(telegraph, "_http_get_bytes", side_effect=fake_get):
                stats = telegraph.download_telegraph_images(
                    ["https://telegra.ph/Multi-Part-1-01-01"],
                    dest_follow,
                    concurrency=2,
                    retry_backoff_base=0,
                    follow_chained_links=True,
                    max_chain=5,
                )

            self.assertEqual(
                fetched_api_paths,
                ["Multi-Part-1-01-01", "Multi-Part-2-01-01", "Multi-Part-3-01-01"],
            )
            self.assertEqual(stats.pages_fetched, 3)
            self.assertEqual(stats.chained_pages_followed, 2)
            self.assertEqual(stats.downloaded_images, 4)
            saved_files = sorted(p.name for p in dest_follow.glob("*.jpg"))
            self.assertEqual(
                saved_files,
                ["000001_tgph.jpg", "000002_tgph.jpg", "000003_tgph.jpg", "000004_tgph.jpg"],
            )

            # follow_chained_links=False fetches ONLY Part 1
            fetched_api_paths.clear()
            dest_no_follow = Path(tmp) / "no_follow"
            with mock.patch.object(telegraph, "_http_get_bytes", side_effect=fake_get):
                stats_nf = telegraph.download_telegraph_images(
                    ["https://telegra.ph/Multi-Part-1-01-01"],
                    dest_no_follow,
                    concurrency=1,
                    retry_backoff_base=0,
                    follow_chained_links=False,
                )
            self.assertEqual(fetched_api_paths, ["Multi-Part-1-01-01"])
            self.assertEqual(stats_nf.pages_fetched, 1)
            self.assertEqual(stats_nf.downloaded_images, 2)

            # Verify max_chain=5 cap stops safely on an 8-page chain
            chain_pages = {
                f"https://telegra.ph/Long-Part-{i}-01-01": telegraph.TelegraphPage(
                    url=f"https://telegra.ph/Long-Part-{i}-01-01",
                    host="telegra.ph",
                    path=f"Long-Part-{i}-01-01",
                    title=f"Long Part {i}",
                    image_urls=[f"https://telegra.ph/file/long_{i}.jpg"],
                    chained_urls=(
                        [f"https://telegra.ph/Long-Part-{i + 1}-01-01"] if i < 8 else []
                    ),
                )
                for i in range(1, 9)
            }
            dest_cap = Path(tmp) / "cap"
            with mock.patch.object(
                telegraph,
                "fetch_telegraph_page",
                side_effect=lambda u, **kw: chain_pages[u],
            ), mock.patch.object(
                telegraph,
                "_http_get_bytes",
                side_effect=lambda opener, url, **kw: (_make_jpeg_bytes(len(url)), "image/jpeg"),
            ):
                stats_cap = telegraph.download_telegraph_images(
                    ["https://telegra.ph/Long-Part-1-01-01"],
                    dest_cap,
                    concurrency=1,
                    retry_backoff_base=0,
                    follow_chained_links=True,
                    max_chain=5,
                )
            self.assertEqual(stats_cap.chained_pages_followed, 5)
            self.assertEqual(stats_cap.pages_fetched, 6)
            self.assertEqual(stats_cap.downloaded_images, 6)


class TestDeepChannelCrawlerAndSavedDirect(unittest.TestCase):
    def test_extract_channel_posts_filters_size_and_inline_buttons(self) -> None:
        export_data = {
            "id": 1924435530,
            "messages": [
                # Album comic (#100, #101) with Document.Size and inline button Telegraph URL
                {
                    "id": 100,
                    "type": "message",
                    "date": 1700001000,
                    "file": "p1.png",
                    "text": "#全彩 #同人\n碧蓝档案夏日特刊",
                    "raw": {
                        "GroupedID": 7001,
                        "Media": {"Document": {"MimeType": "image/png", "Size": 1_500_000}},
                        "Replies": {"Comments": True, "Replies": 15},
                        "ReplyMarkup": {
                            "Rows": [
                                {"Buttons": [{"Text": "完整阅读", "URL": "https://telegra.ph/BA-Summer-01-01"}]}
                            ]
                        },
                    },
                },
                {
                    "id": 101,
                    "type": "message",
                    "date": 1700001000,
                    "file": "p2.png",
                    "text": "",
                    "raw": {
                        "GroupedID": 7001,
                        "Media": {"Document": {"MimeType": "image/png", "Size": 2_000_000}},
                    },
                },
                # Video post (#110) without comments
                {
                    "id": 110,
                    "type": "message",
                    "date": 1700002000,
                    "file": "frieren_01.mp4",
                    "text": "葬送的芙莉莲 第01集 1080P",
                    "raw": {
                        "Media": {
                            "Document": {
                                "MimeType": "video/mp4",
                                "Size": 120_000_000,
                                "Attributes": [{"Duration": 1440, "W": 1920, "H": 1080}],
                            }
                        }
                    },
                },
                # Novel post (#120)
                {
                    "id": 120,
                    "type": "message",
                    "date": 1700003000,
                    "file": "rezero_vol1.epub",
                    "text": "Re:从零开始的异世界生活 第一卷 #轻小说",
                    "raw": {
                        "Media": {
                            "Document": {
                                "MimeType": "application/epub+zip",
                                "Size": 2_500_000,
                                "Attributes": [{"FileName": "rezero_vol1.epub"}],
                            }
                        },
                        "Replies": {"Comments": True, "Replies": 2},
                    },
                },
            ],
        }

        all_posts = extract_channel_posts(export_data, "demo_chan", limit=10)
        self.assertEqual([p["post_id"] for p in all_posts], [120, 110, 100])
        by_id = {p["post_id"]: p for p in all_posts}

        # Estimated size & inline button URLs
        self.assertEqual(by_id[100]["estimated_size_bytes"], 3_500_000)
        self.assertEqual(by_id[100]["inline_button_urls"], ["https://telegra.ph/BA-Summer-01-01"])
        self.assertEqual(by_id[100]["telegraph_urls"], ["https://telegra.ph/BA-Summer-01-01"])
        self.assertEqual(by_id[110]["estimated_size_bytes"], 120_000_000)
        self.assertEqual(by_id[120]["estimated_size_bytes"], 2_500_000)

        # media_filter checks
        self.assertEqual(
            [p["post_id"] for p in extract_channel_posts(export_data, "demo_chan", media_filter="comic")],
            [100],
        )
        self.assertEqual(
            [p["post_id"] for p in extract_channel_posts(export_data, "demo_chan", media_filter="video")],
            [110],
        )
        self.assertEqual(
            [p["post_id"] for p in extract_channel_posts(export_data, "demo_chan", media_filter="novel")],
            [120],
        )
        self.assertEqual(
            [p["post_id"] for p in extract_channel_posts(export_data, "demo_chan", media_filter="has_comments")],
            [120, 100],
        )

        # keyword filter (case-insensitive & multi-token)
        self.assertEqual(
            [p["post_id"] for p in extract_channel_posts(export_data, "demo_chan", keyword="rezero")],
            [120],
        )
        self.assertEqual(
            [p["post_id"] for p in extract_channel_posts(export_data, "demo_chan", keyword="碧蓝 同人")],
            [100],
        )

    def test_fetch_channel_posts_pagination_before_id_since_days_and_has_more(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _make_fake_project(Path(tmp))
            recorded: List[List[str]] = []

            def fake_run_tdl(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                recorded.append(list(args))
                out_p = Path(args[args.index("-o") + 1])
                t_mode = args[args.index("-T") + 1]
                i_val = args[args.index("-i") + 1]

                if t_mode == "last":
                    msgs = [
                        {"id": pid, "type": "message", "date": 1700000000 + pid, "text": f"帖子 {pid}"}
                        for pid in (501, 502, 503, 504, 505)
                    ]
                elif t_mode == "id":
                    lo, hi = (int(x) for x in i_val.split(","))
                    msgs = [
                        {"id": pid, "type": "message", "date": 1700000000 + pid, "text": f"历史帖子 {pid}"}
                        for pid in (max(lo, hi - 2), max(lo, hi - 1), hi)
                        if lo <= pid <= hi
                    ]
                else:
                    msgs = [
                        {"id": 600, "type": "message", "date": 1700100000, "text": "近七天新帖"}
                    ]
                out_p.write_text(json.dumps({"id": 123456, "messages": msgs}, ensure_ascii=False), encoding="utf-8")
                return 0, "ok"

            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl):
                # 1) Initial fetch truncated by limit=2 -> has_more=True, oldest_post_id=504
                page1 = fetch_channel_posts(proj, "@demo_chan", limit=2)
                self.assertEqual([p["post_id"] for p in page1["posts"]], [505, 504])
                self.assertEqual(page1["oldest_post_id"], 504)
                self.assertTrue(page1["has_more"])

                # 2) Pagination with before_id=504 uses -T id -i {lower},503
                page2 = fetch_channel_posts(proj, "@demo_chan", limit=20, before_id=504)
                id_call = recorded[-1]
                self.assertEqual(id_call[id_call.index("-T") + 1], "id")
                lo_s, hi_s = id_call[id_call.index("-i") + 1].split(",")
                self.assertEqual(int(hi_s), 503)
                self.assertGreaterEqual(int(lo_s), 1)
                self.assertTrue(all(p["post_id"] < 504 for p in page2["posts"]))
                self.assertEqual(page2["oldest_post_id"], 501)
                self.assertTrue(page2["has_more"])

                # 3) before_id <= 1 short-circuits cleanly without calling tdl
                calls_before = len(recorded)
                page_end = fetch_channel_posts(proj, "@demo_chan", before_id=1)
                self.assertEqual(len(recorded), calls_before)
                self.assertEqual(page_end["posts"], [])
                self.assertIsNone(page_end["oldest_post_id"])
                self.assertFalse(page_end["has_more"])

                # 4) since_days=7 uses -T time -i {start_ts},{now_ts}
                with mock.patch.object(channels.time, "time", return_value=1700700000.0):
                    recent = fetch_channel_posts(proj, "@demo_chan", since_days=7)
                time_call = recorded[-1]
                self.assertEqual(time_call[time_call.index("-T") + 1], "time")
                self.assertEqual(
                    time_call[time_call.index("-i") + 1],
                    f"{1700700000 - 7 * 86400},1700700000",
                )
                self.assertEqual([p["post_id"] for p in recent["posts"]], [600])
                self.assertFalse(recent["has_more"])

                # 5) Explicit min_id + max_id uses -T id -i min_id,max_id
                ranged = fetch_channel_posts(proj, "@demo_chan", min_id=100, max_id=120)
                rng_call = recorded[-1]
                self.assertEqual(rng_call[rng_call.index("-T") + 1], "id")
                self.assertEqual(rng_call[rng_call.index("-i") + 1], "100,120")
                self.assertFalse(ranged["has_more"])

    def test_saved_messages_direct_media_actionable_and_library_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = ComicLibrary(Path(tmp) / "lib")
            rec = lib.record_comic(
                title="已下载的收藏夹直存图集",
                category="图集画册",
                chat="saved",
                post_id=601,
                source_url="tg://saved/601",
                page_count=5,
            )
            export_data = {
                "id": 88888,
                "messages": [
                    {
                        "id": 601,
                        "type": "message",
                        "date": 1700020000,
                        "file": "img1.jpg",
                        "text": "私存图集",
                        "raw": {
                            "GroupedID": 4444,
                            "Media": {"Document": {"MimeType": "image/jpeg", "Size": 1_200_000}},
                        },
                    },
                    {
                        "id": 602,
                        "type": "message",
                        "date": 1700020000,
                        "file": "img2.jpg",
                        "text": "",
                        "raw": {
                            "GroupedID": 4444,
                            "Media": {"Document": {"MimeType": "image/jpeg", "Size": 800_000}},
                        },
                    },
                    {
                        "id": 610,
                        "type": "message",
                        "date": 1700021000,
                        "text": "收藏的按钮帖",
                        "raw": {
                            "ReplyMarkup": {
                                "Rows": [
                                    {"Buttons": [{"Text": "去阅读", "URL": "https://teletype.in/@author/saved-story"}]}
                                ]
                            }
                        },
                    },
                ],
            }

            items = extract_saved_messages(export_data, limit=20, library=lib)
            self.assertEqual(len(items), 2)

            btn_item, direct_item = items
            self.assertEqual(btn_item["url"], "https://teletype.in/@author/saved-story")
            self.assertTrue(btn_item["actionable"])
            self.assertFalse(btn_item["is_direct_saved"])

            self.assertEqual(direct_item["url"], "tg://saved/601")
            self.assertTrue(direct_item["actionable"])
            self.assertTrue(direct_item["is_direct_saved"])
            self.assertEqual(direct_item["source_note"], "收藏夹直存媒体（可直接下载原文件）")
            self.assertEqual(direct_item["estimated_size_bytes"], 2_000_000)
            self.assertTrue(direct_item["already_downloaded"])
            self.assertEqual(direct_item["existing_comic_id"], rec.id)
            self.assertEqual(direct_item["existing_category"], "图集画册")


class TestSubscriptionStore(unittest.TestCase):
    def test_crud_normalization_dedup_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _make_fake_project(Path(tmp))
            store = SubscriptionStore(proj)
            self.assertEqual(store.list_subscriptions(), [])

            s1 = store.add_subscription(
                "@Comic_Hub",
                title="漫画大本营",
                default_category="同人本",
                media_mode="comic",
            )
            self.assertEqual(s1["chat"], "Comic_Hub")
            self.assertFalse(s1["is_private"])
            self.assertEqual(s1["title"], "漫画大本营")
            self.assertEqual(s1["default_category"], "同人本")
            self.assertEqual(s1["media_mode"], "comic")
            self.assertEqual(s1["last_seen_post_id"], 0)

            # Re-adding via URL with different casing deduplicates and updates cleanly
            s1_dup = store.add_subscription(
                "https://t.me/comic_hub/999",
                title="漫画大本营（更新）",
                media_mode="all",
            )
            self.assertEqual(len(store.list_subscriptions()), 1)
            self.assertEqual(s1_dup["title"], "漫画大本营（更新）")
            self.assertEqual(s1_dup["default_category"], "同人本")
            self.assertEqual(s1_dup["media_mode"], "all")

            # Private channel normalization
            s2 = store.add_subscription("-1001924435530", title="私有宝库")
            self.assertEqual(s2["chat"], "1924435530")
            self.assertTrue(s2["is_private"])

            store.update_last_seen("@comic_hub", 150)

            # Verify atomic persistence & no leftover temp files
            sub_file = proj / "data" / "subscriptions.json"
            self.assertTrue(sub_file.is_file())
            self.assertEqual(list(sub_file.parent.glob("*.tmp")), [])

            reloaded = SubscriptionStore(proj)
            subs = reloaded.list_subscriptions()
            self.assertEqual(len(subs), 2)
            self.assertEqual(reloaded.get_subscription("comic_hub")["last_seen_post_id"], 150)

            self.assertTrue(reloaded.remove_subscription("https://t.me/comic_hub"))
            self.assertFalse(reloaded.remove_subscription("comic_hub"))
            self.assertEqual(len(reloaded.list_subscriptions()), 1)

    def test_incremental_check_updates_cursor_library_and_error_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib = ComicLibrary(root / "lib")

            store = SubscriptionStore(proj)
            store.add_subscription("chan_ok", title="正常频道", default_category="全彩条漫", media_mode="comic")
            store.update_last_seen("chan_ok", 100)
            store.add_subscription("chan_lib", title="已下过滤频道")
            store.update_last_seen("chan_lib", 50)
            store.add_subscription("chan_err", title="失效频道")

            fake_feeds: Dict[str, List[Dict[str, Any]]] = {
                "chan_ok": [
                    {"post_id": 105, "url": "https://t.me/chan_ok/105", "title": "新话 105", "date": 1700005000, "already_downloaded": False},
                    {"post_id": 102, "url": "https://t.me/chan_ok/102", "title": "新话 102", "date": 1700002000, "already_downloaded": False},
                    {"post_id": 100, "url": "https://t.me/chan_ok/100", "title": "旧话 100", "date": 1700001000, "already_downloaded": False},
                    {"post_id": 98, "url": "https://t.me/chan_ok/98", "title": "更旧 98", "date": 1700000500, "already_downloaded": False},
                ],
                "chan_lib": [
                    {"post_id": 62, "url": "https://t.me/chan_lib/62", "title": "未下载 62", "date": 1700004000, "already_downloaded": False},
                    {"post_id": 60, "url": "https://t.me/chan_lib/60", "title": "已下载 60", "date": 1700003000, "already_downloaded": True},
                    {"post_id": 45, "url": "https://t.me/chan_lib/45", "title": "旧帖 45", "date": 1700000100, "already_downloaded": False},
                ],
            }
            seen_media_filters: Dict[str, str] = {}

            def fake_fetch(project_root, chat, *, limit=30, proxy="", library=None, media_filter="all", **kwargs):
                seen_media_filters[chat] = media_filter
                if chat == "chan_err":
                    raise TdlError("CHANNEL_PRIVATE")
                return {
                    "chat": chat,
                    "is_private": False,
                    "posts": list(fake_feeds[chat]),
                    "oldest_post_id": min(p["post_id"] for p in fake_feeds[chat]),
                    "has_more": False,
                }

            with mock.patch.object(subscriptions, "fetch_channel_posts", side_effect=fake_fetch):
                # 1) Full scan without advancing cursor
                res = store.check_updates(limit_per_channel=20, library=lib, advance_cursor=False)
                self.assertEqual(res["checked_channels"], 3)
                self.assertEqual(res["total_new_posts"], 3)
                self.assertEqual([p["post_id"] for p in res["new_posts"]], [105, 62, 102])
                self.assertEqual(res["new_posts"][0]["default_category"], "全彩条漫")
                self.assertEqual(seen_media_filters["chan_ok"], "comic")
                self.assertEqual(len(res["errors"]), 1)
                self.assertEqual(res["errors"][0]["chat"], "chan_err")
                self.assertEqual(store.get_subscription("chan_ok")["last_seen_post_id"], 100)
                self.assertGreater(store.get_subscription("chan_ok")["last_checked_at"], 0.0)

                # 2) Single-channel scan with advance_cursor=True moves cursor to 105
                res_one = store.check_updates(chat="chan_ok", advance_cursor=True)
                self.assertEqual(res_one["checked_channels"], 1)
                self.assertEqual(res_one["total_new_posts"], 2)
                self.assertEqual(store.get_subscription("chan_ok")["last_seen_post_id"], 105)

                # 3) Subsequent scan returns 0 new posts
                res_again = store.check_updates(chat="chan_ok", advance_cursor=True)
                self.assertEqual(res_again["total_new_posts"], 0)

            # 4) NotLoggedInError propagates directly
            with mock.patch.object(
                subscriptions,
                "fetch_channel_posts",
                side_effect=NotLoggedInError("尚未登录"),
            ):
                with self.assertRaises(NotLoggedInError):
                    store.check_updates(chat="chan_ok")


if __name__ == "__main__":
    unittest.main(verbosity=2)
