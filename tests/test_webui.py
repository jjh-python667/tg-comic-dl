from __future__ import annotations

import http.client
import io
import json
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from PIL import Image

from src.library import ComicLibrary
from src.packager import ComicMetadata, build_comic_info_xml
from src.server import build_qr_matrix, generate_qr_svg, make_handler
from src.subscriptions import SubscriptionStore
from src.tdl_engine import NotLoggedInError


def _make_synthetic_epub(epub_path: Path) -> Path:
    """Create a minimal valid EPUB3 archive with cover image and 3 chapters for WebUI tests."""
    epub_path.parent.mkdir(parents=True, exist_ok=True)
    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        "<rootfiles>"
        '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
        "</rootfiles>"
        "</container>"
    )
    content_opf = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>星海轻小说</dc:title>"
        "<dc:creator>测试作者</dc:creator>"
        "<dc:language>zh-CN</dc:language>"
        '<meta name="cover" content="cover-img"/>'
        "</metadata>"
        "<manifest>"
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        '<item id="cover-img" href="images/cover.jpg" media-type="image/jpeg" properties="cover-image"/>'
        '<item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="c2" href="ch2.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="c3" href="ch3.xhtml" media-type="application/xhtml+xml"/>'
        "</manifest>"
        "<spine>"
        '<itemref idref="c1"/>'
        '<itemref idref="c2"/>'
        '<itemref idref="c3"/>'
        "</spine>"
        "</package>"
    )
    nav_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        "<body><nav epub:type=\"toc\"><ol>"
        '<li><a href="ch1.xhtml">第一章 启航</a></li>'
        '<li><a href="ch2.xhtml">第二章 星门</a></li>'
        '<li><a href="ch3.xhtml">第三章 彼岸</a></li>'
        "</ol></nav></body></html>"
    )
    chapters = {
        "OEBPS/ch1.xhtml": "<html><body><h1>第一章 启航</h1><p>星舰缓缓离开轨道船坞。</p></body></html>",
        "OEBPS/ch2.xhtml": "<html><body><h1>第二章 星门</h1><p>跃迁引擎发出低沉共鸣，星门在前方展开。</p></body></html>",
        "OEBPS/ch3.xhtml": "<html><body><h1>第三章 彼岸</h1><p>遥远星系的第一缕微光映入舷窗。</p></body></html>",
    }
    with zipfile.ZipFile(epub_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml)
        zf.writestr("OEBPS/content.opf", content_opf)
        zf.writestr("OEBPS/nav.xhtml", nav_xhtml)
        zf.writestr("OEBPS/images/cover.jpg", _make_jpeg_bytes((40, 110, 210)), compress_type=zipfile.ZIP_STORED)
        for name, html in chapters.items():
            zf.writestr(name, html)
    return epub_path


def _make_jpeg_bytes(color: Tuple[int, int, int] = (80, 120, 220), size: Tuple[int, int] = (240, 320)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _make_png_bytes(color: Tuple[int, int, int] = (200, 90, 110), size: Tuple[int, int] = (200, 280)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeConfigStore:
    """Isolated in-memory ConfigStore for tests (never writes to project config.json)."""

    def __init__(self, output_dir: Path, lan_share_enabled: bool = False) -> None:
        self._data: Dict[str, Any] = {
            "output_dir": str(output_dir),
            "classification_mode": "smart",
            "proxy": "",
            "include_cover": True,
            "only_images_and_comics": True,
            "include_archives": True,
            "only_main_uploader": False,
            "dedup_images": True,
            "skip_downloaded": True,
            "make_cbz": True,
            "make_pdf": False,
            "keep_folder": True,
            "threads": 1,
            "limit": 4,
            "engine": "auto",
            "use_takeout": False,
            "telethon_api_id": "",
            "telethon_api_hash": "",
            "lan_share_enabled": lan_share_enabled,
            "media_mode": "all",
            "max_download_gb": 0.0,
            "max_download_files": 0,
            "quota_scope": "session",
            "quota_action": "stop_all",
        }

    def get(self) -> Dict[str, Any]:
        return dict(self._data)

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        for k, v in (patch or {}).items():
            if k in self._data:
                self._data[k] = v
        return dict(self._data)


@dataclass
class _FakeJob:
    id: str
    url: str
    chat: str
    post_id: int
    engine: str = "auto"
    status: str = "error"
    stage: str = "测试失败"
    percent: int = 35
    title: str = "测试任务"
    overrides: Dict[str, Any] = field(default_factory=dict)
    speed_bps: float = 0.0
    eta_seconds: Optional[int] = None
    resumable: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "chat": self.chat,
            "post_id": self.post_id,
            "engine": self.engine,
            "status": self.status,
            "stage": self.stage,
            "percent": self.percent,
            "title": self.title,
            "image_count": 0,
            "cover_count": 0,
            "attachment_count": 0,
            "folder_path": None,
            "cbz_path": None,
            "pdf_path": None,
            "error": "",
            "is_private_discussion_error": False,
            "logs": [],
            "overrides": self.overrides,
            "speed_bps": self.speed_bps,
            "eta_seconds": self.eta_seconds,
            "resumable": self.resumable,
        }


class _FakeClipboardWatcher:
    """In-memory ClipboardWatcher stub matching the shared contract."""

    def __init__(self) -> None:
        self.enabled: bool = False
        self.captured_count: int = 0
        self.recent: List[Dict[str, Any]] = []
        self.paused_by_quota: bool = False
        self.pause_reason: str = ""
        self.start_calls: int = 0
        self.stop_calls: int = 0
        self.clear_calls: int = 0

    def start(self) -> None:
        self.start_calls += 1
        self.enabled = True
        self.paused_by_quota = False
        self.pause_reason = ""

    def stop(self) -> None:
        self.stop_calls += 1
        self.enabled = False

    def clear_seen(self) -> None:
        self.clear_calls += 1
        self.captured_count = 0
        self.recent = []

    def status(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "captured_count": self.captured_count,
            "recent": list(self.recent),
            "paused_by_quota": self.paused_by_quota,
            "pause_reason": self.pause_reason,
        }


class _FakeJobManager:
    """In-memory JobManager stub implementing the shared contract without real downloads."""

    def __init__(self, lib: ComicLibrary) -> None:
        self._lib = lib
        self._clipboard_watcher = _FakeClipboardWatcher()
        self._jobs: Dict[str, _FakeJob] = {
            "job_fail_1": _FakeJob(
                id="job_fail_1",
                url="https://t.me/sample_channel/999",
                chat="sample_channel",
                post_id=999,
                engine="tdl",
                status="error",
                title="失败测试任务",
            )
        }
        self._seq = 1
        self.retry_calls: List[Tuple[str, bool, Optional[str]]] = []
        self._quota: Dict[str, Any] = {
            "session_bytes": 2 * 1024 * 1024 * 1024,
            "session_gb": 2.0,
            "session_files": 42,
            "max_download_gb": 5.0,
            "max_download_files": 100,
            "quota_scope": "session",
            "quota_action": "stop_all",
            "quota_triggered": False,
            "quota_reason": "",
        }
        self.reset_quota_calls: int = 0

    def get_library(self) -> ComicLibrary:
        return self._lib

    def get_clipboard_watcher(self) -> _FakeClipboardWatcher:
        return self._clipboard_watcher

    def get_quota_status(self) -> Dict[str, Any]:
        return dict(self._quota)

    def reset_session_quota(self) -> Dict[str, Any]:
        self.reset_quota_calls += 1
        self._quota["session_bytes"] = 0
        self._quota["session_gb"] = 0.0
        self._quota["session_files"] = 0
        self._quota["quota_triggered"] = False
        self._quota["quota_reason"] = ""
        return dict(self._quota)

    def list_jobs(self) -> List[Dict[str, Any]]:
        return [j.to_dict() for j in self._jobs.values()]

    def enqueue(self, link: Any, overrides: Optional[Dict[str, Any]] = None) -> _FakeJob:
        self._seq += 1
        jid = f"job_new_{self._seq}"
        job = _FakeJob(
            id=jid,
            url=link.canonical_url,
            chat=link.chat,
            post_id=link.post_id,
            engine=str((overrides or {}).get("engine") or "auto"),
            status="queued",
            stage="排队中",
            percent=0,
            title=str((overrides or {}).get("custom_title") or f"{link.chat} #{link.post_id}"),
            overrides=dict(overrides or {}),
        )
        self._jobs[jid] = job
        return job

    def cancel_job(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if not job:
            return False
        job.status = "cancelled"
        return True

    def clear_finished(self) -> int:
        before = len(self._jobs)
        self._jobs = {k: v for k, v in self._jobs.items() if v.status in ("queued", "running")}
        return before - len(self._jobs)

    def retry_job(
        self,
        job_id: str,
        force_redownload: bool = True,
        engine_override: Optional[str] = None,
    ) -> Optional[_FakeJob]:
        self.retry_calls.append((job_id, force_redownload, engine_override))
        orig = self._jobs.get(job_id)
        if not orig:
            return None
        self._seq += 1
        new_id = f"job_retry_{self._seq}"
        retried = _FakeJob(
            id=new_id,
            url=orig.url,
            chat=orig.chat,
            post_id=orig.post_id,
            engine=engine_override or orig.engine,
            status="queued",
            stage="等待重试",
            percent=0,
            title=orig.title,
            overrides={"force_redownload": force_redownload, "engine_override": engine_override},
        )
        self._jobs[new_id] = retried
        return retried

    def list_interrupted_jobs(self) -> List[Dict[str, Any]]:
        return [
            j.to_dict()
            for j in self._jobs.values()
            if j.status == "interrupted" and j.resumable
        ]

    def resume_interrupted_jobs(self) -> List[Dict[str, Any]]:
        resumed: List[Dict[str, Any]] = []
        for j in list(self._jobs.values()):
            if j.status == "interrupted" and j.resumable:
                j.resumable = False
                self._seq += 1
                new_id = f"job_resumed_{self._seq}"
                nj = _FakeJob(
                    id=new_id,
                    url=j.url,
                    chat=j.chat,
                    post_id=j.post_id,
                    engine=j.engine,
                    status="queued",
                    stage="已从中断恢复",
                    percent=0,
                    title=j.title,
                )
                self._jobs[new_id] = nj
                resumed.append(nj.to_dict())
        return resumed


class TestWebUIServer(unittest.TestCase):
    def setUp(self) -> None:
        login = mock.patch("src.server.tdl_login_state", return_value="logged_out")
        self.login_state = login.start()
        self.addCleanup(login.stop)
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="tg_webui_test_")
        self.root = Path(self.tmp_dir.name)
        self.lib_root = self.root / "TG_Comics"
        self.lib_root.mkdir(parents=True, exist_ok=True)
        self.project_root = Path(__file__).resolve().parent.parent

        # 1. Create folder-based comic under 全彩条漫
        self.folder_comic_dir = self.lib_root / "全彩条漫" / "测试韩漫 第一话"
        self.folder_comic_dir.mkdir(parents=True, exist_ok=True)
        (self.folder_comic_dir / "000_cover.jpg").write_bytes(_make_jpeg_bytes((30, 90, 210)))
        (self.folder_comic_dir / "001.jpg").write_bytes(_make_jpeg_bytes((50, 180, 120)))
        (self.folder_comic_dir / "002.png").write_bytes(_make_png_bytes((220, 80, 90)))

        # 2. Create CBZ-only comic under 同人本 with full ComicInfo.xml
        doujin_dir = self.lib_root / "同人本"
        doujin_dir.mkdir(parents=True, exist_ok=True)
        self.cbz_comic_path = doujin_dir / "[社团A (画师B)] 测试同人本.cbz"
        meta = ComicMetadata(
            title="测试同人本",
            series="测试同人系列",
            writer="画师B",
            genre="同人本",
            tags=["同人", "全彩", "碧蓝"],
            web="https://t.me/doujin_chan/4242",
            language_iso="zh",
            page_count=3,
            manga="YesAndRightToLeft",
        )
        xml_bytes = build_comic_info_xml(meta, [Path("000_cover.jpg"), Path("001.jpg"), Path("002.jpg")])
        with zipfile.ZipFile(self.cbz_comic_path, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("000_cover.jpg", _make_jpeg_bytes((180, 50, 140)))
            zf.writestr("001.jpg", _make_jpeg_bytes((120, 60, 190)))
            zf.writestr("002.jpg", _make_jpeg_bytes((90, 140, 200)))
            zf.writestr("ComicInfo.xml", xml_bytes, compress_type=zipfile.ZIP_DEFLATED)

        # 3. Create uncategorized comic under 未分类 for scan + organize testing
        self.uncat_dir = self.lib_root / "未分类" / "【韩漫】未整理条漫测试"
        self.uncat_dir.mkdir(parents=True, exist_ok=True)
        (self.uncat_dir / "000_cover.jpg").write_bytes(_make_jpeg_bytes((240, 180, 40)))
        (self.uncat_dir / "001.jpg").write_bytes(_make_jpeg_bytes((220, 150, 60)))

        self.library = ComicLibrary(self.lib_root, project_root=self.project_root)
        self.subscription_store = SubscriptionStore(self.root)
        self.config_store = _FakeConfigStore(self.lib_root)
        self.job_manager = _FakeJobManager(self.library)

        handler_cls = make_handler(
            self.project_root,
            self.config_store,
            self.job_manager,
            library=self.library,
            subscription_store=self.subscription_store,
            bind_host="127.0.0.1",
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.server.server_port
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.tmp_dir.cleanup()

    def _req(
        self,
        path: str,
        *,
        method: str = "GET",
        json_body: Optional[Dict[str, Any]] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, Dict[str, str], bytes]:
        url = self.base_url + path
        data = json.dumps(json_body).encode("utf-8") if json_body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, hdrs, resp.read()
        except urllib.error.HTTPError as err:
            hdrs = {k.lower(): v for k, v in err.headers.items()}
            return err.code, hdrs, err.read()

    def _json(
        self,
        path: str,
        *,
        method: str = "GET",
        json_body: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        status, _hdrs, raw = self._req(path, method=method, json_body=json_body)
        return status, json.loads(raw.decode("utf-8"))

    def _scan_and_get_ids(self) -> Dict[str, Dict[str, Any]]:
        status, scan_res = self._json("/api/library/scan", method="POST", json_body={})
        self.assertEqual(status, 200)
        self.assertTrue(scan_res["ok"])
        self.assertGreaterEqual(scan_res["total"], 3)

        status, list_res = self._json("/api/library/comics")
        self.assertEqual(status, 200)
        by_title: Dict[str, Dict[str, Any]] = {}
        for item in list_res["comics"]:
            by_title[item["title"]] = item
        return by_title

    def test_index_html_self_contained(self) -> None:
        status, hdrs, raw = self._req("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", hdrs.get("content-type", ""))
        html = raw.decode("utf-8")
        # Both tabs, core branding, quota controls, and all 3 overlays exist
        self.assertIn("纸飞机评论区漫画一键下载器", html)
        self.assertIn("一键下载", html)
        self.assertIn("本地资源库", html)
        self.assertIn("setup.ps1", html)
        self.assertNotIn("E盘", html)
        self.assertIn("readerOverlay", html)
        self.assertIn("videoOverlay", html)
        self.assertIn("novelOverlay", html)
        self.assertIn("quotaBar", html)
        self.assertIn("shortcutBtn", html)
        # Quick Workflow Bar + Saved Messages & Channel Batch Picker modals + range hint
        self.assertIn("quickWorkflowBar", html)
        self.assertIn("clipboardWatchBtn", html)
        self.assertIn("savedMessagesModal", html)
        self.assertIn("channelPickerModal", html)
        self.assertIn("quickGuidePanel", html)
        self.assertIn("100-120", html)
        # Phase 2 UI elements: favicon, interrupted banner, subscriptions, pagination, EPUB chapters, library hygiene
        self.assertIn("/favicon.ico", html)
        self.assertIn("interruptedBanner", html)
        self.assertIn("subscriptionsBtn", html)
        self.assertIn("subscriptionsModal", html)
        self.assertIn("channelLoadMoreBtn", html)
        self.assertIn("channelMediaFilter", html)
        self.assertIn("channelBookmarkBtn", html)
        self.assertIn("novelChapterSelect", html)
        self.assertIn("cleanupCacheBtn", html)
        self.assertIn("findDuplicatesBtn", html)
        self.assertIn("duplicatesModal", html)
        # Interactive Tryout Center, Empty-State Quick-Tryout, Safe-Cleanup Bar & Diagnostics Drawer
        self.assertIn("trialCenterBtn", html)
        self.assertIn("trialModal", html)
        self.assertIn("trialCleanupBar", html)
        self.assertIn("trialSeedBtn", html)
        self.assertIn("trialLiveFullBtn", html)
        self.assertIn("trialLiveQuotaBtn", html)
        self.assertIn("trialCleanupModalBtn", html)
        self.assertIn("trialDiagList", html)
        self.assertIn("一键试用", html)
        self.assertIn("免登录实网试下漫画", html)
        self.assertIn("加载本地示例包", html)
        self.assertIn('data-trial-seed onclick="seedTrialLibrary()"', html)
        self.assertIn("一键清空全部试用", html)
        self.assertIn("环境一键体检诊断", html)
        # Strictly zero external CDN dependencies
        for forbidden in ("cdn.jsdelivr.net", "unpkg.com", "cdnjs.cloudflare.com", "fonts.googleapis.com"):
            self.assertNotIn(forbidden, html)

    def test_status_and_config(self) -> None:
        status, data = self._json("/api/status")
        self.assertEqual(status, 200)
        self.assertIn("tdl_logged_in", data)
        for state in ("checking", "unknown", "logged_out", "logged_in"):
            self.login_state.return_value = state
            status, data = self._json("/api/status")
            self.assertEqual(data["tdl_login_state"], state)
            self.assertEqual(data["tdl_logged_in"], state == "logged_in")
        self.assertIn("telethon_logged_in", data)
        self.assertIn("config", data)
        self.assertIn("lan", data)
        self.assertIn("library_summary", data)

        status, upd = self._json(
            "/api/config",
            method="POST",
            json_body={"classification_mode": "author", "lan_share_enabled": True},
        )
        self.assertEqual(status, 200)
        self.assertTrue(upd["ok"])
        self.assertEqual(upd["config"]["classification_mode"], "author")
        self.assertTrue(upd["restart_required_for_lan"])

    def test_scan_summary_and_comics_filtering(self) -> None:
        by_title = self._scan_and_get_ids()
        self.assertIn("测试韩漫 第一话", by_title)
        self.assertIn("测试同人本", by_title)
        self.assertIn("【韩漫】未整理条漫测试", by_title)

        # Summary endpoint
        status, summary = self._json("/api/library/summary")
        self.assertEqual(status, 200)
        self.assertEqual(summary["total_comics"], 3)
        self.assertGreaterEqual(summary["total_pages"], 8)
        self.assertGreater(summary["disk_free_bytes"], 0)
        self.assertIn("smart", summary["classification_modes"])
        self.assertIn("全彩条漫", summary["category_names"])

        # Filter by category
        cat_q = urllib.parse.quote("同人本")
        status, filtered = self._json(f"/api/library/comics?category={cat_q}")
        self.assertEqual(status, 200)
        self.assertEqual(len(filtered["comics"]), 1)
        self.assertEqual(filtered["comics"][0]["author"], "画师B")

        # Search by author/tag & sort by pages
        q_str = urllib.parse.quote("画师B")
        status, searched = self._json(f"/api/library/comics?q={q_str}&sort=pages")
        self.assertEqual(status, 200)
        self.assertEqual(len(searched["comics"]), 1)
        self.assertEqual(searched["comics"][0]["title"], "测试同人本")

    def test_thumbnail_auto_generation_and_caching(self) -> None:
        by_title = self._scan_and_get_ids()
        comic = by_title["测试同人本"]
        cid = comic["id"]

        # Remove existing thumb to verify ensure_thumbnail regenerates it automatically
        thumb_file = self.library.thumbs_dir / f"{cid}.jpg"
        if thumb_file.exists():
            thumb_file.unlink()
        self.assertFalse(thumb_file.exists())

        status, hdrs, raw = self._req(f"/api/library/comics/{cid}/thumb")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("content-type"), "image/jpeg")
        self.assertIn("max-age=3600", hdrs.get("cache-control", ""))
        self.assertTrue(raw.startswith(b"\xff\xd8\xff"))
        self.assertTrue(thumb_file.is_file())

    def test_pages_and_zero_extraction_cbz_streaming(self) -> None:
        by_title = self._scan_and_get_ids()

        # 1. Folder comic (全彩条漫 -> webtoon recommended)
        folder_cid = by_title["测试韩漫 第一话"]["id"]
        status, pdata = self._json(f"/api/library/comics/{folder_cid}/pages")
        self.assertEqual(status, 200)
        self.assertEqual(pdata["recommended_mode"], "webtoon")
        self.assertEqual(len(pdata["pages"]), 3)
        self.assertEqual(pdata["pages"][0]["url"], f"/api/library/comics/{folder_cid}/page/0")

        # Stream JPEG page 0 and PNG page 2
        st0, h0, b0 = self._req(f"/api/library/comics/{folder_cid}/page/0")
        self.assertEqual(st0, 200)
        self.assertEqual(h0.get("content-type"), "image/jpeg")
        self.assertTrue(b0.startswith(b"\xff\xd8\xff"))

        st2, h2, b2 = self._req(f"/api/library/comics/{folder_cid}/page/2")
        self.assertEqual(st2, 200)
        self.assertEqual(h2.get("content-type"), "image/png")
        self.assertTrue(b2.startswith(b"\x89PNG"))

        # 2. CBZ-only comic (同人本 -> paged recommended, zero-extraction streaming)
        cbz_cid = by_title["测试同人本"]["id"]
        status, cbz_pages = self._json(f"/api/library/comics/{cbz_cid}/pages")
        self.assertEqual(status, 200)
        self.assertEqual(cbz_pages["recommended_mode"], "paged")
        self.assertEqual(len(cbz_pages["pages"]), 3)

        st_c0, h_c0, b_c0 = self._req(f"/api/library/comics/{cbz_cid}/page/0")
        self.assertEqual(st_c0, 200)
        self.assertEqual(h_c0.get("content-type"), "image/jpeg")
        self.assertTrue(b_c0.startswith(b"\xff\xd8\xff"))
        # Verify zero extraction occurred
        self.assertFalse((self.library.cache_dir / cbz_cid).exists())

        # Out-of-range page returns 404
        st_oob, _, _ = self._req(f"/api/library/comics/{cbz_cid}/page/99")
        self.assertEqual(st_oob, 404)

    def test_concurrent_exports_share_a_single_archive(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from src import server

        cid = self._scan_and_get_ids()["测试韩漫 第一话"]["id"]
        url = f"/api/library/comics/{cid}/download?format=cbz"
        with mock.patch.object(server, "repackage_folder", wraps=server.repackage_folder) as generate:
            with ThreadPoolExecutor(max_workers=4) as pool:
                replies = list(pool.map(self._req, [url] * 4))
        self.assertEqual(generate.call_count, 1)
        self.assertEqual([status for status, _, _ in replies], [200] * 4)
        self.assertEqual(len({payload for _, _, payload in replies}), 1)

    def test_download_on_the_fly_and_repackage(self) -> None:
        by_title = self._scan_and_get_ids()
        folder_comic = by_title["测试韩漫 第一话"]
        cid = folder_comic["id"]
        self.assertFalse(folder_comic["has_cbz"])
        self.assertFalse(folder_comic["has_pdf"])

        # Download CBZ on the fly (generates CBZ + updates DB + RFC 5987 UTF-8 header)
        status, hdrs, cbz_bytes = self._req(f"/api/library/comics/{cid}/download?format=cbz")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("content-type"), "application/vnd.comicbook+zip")
        disp = hdrs.get("content-disposition", "")
        self.assertIn("attachment;", disp)
        self.assertIn("filename*=UTF-8''", disp)
        self.assertTrue(cbz_bytes.startswith(b"PK\x03\x04"))
        with zipfile.ZipFile(io.BytesIO(cbz_bytes), "r") as zf:
            names = zf.namelist()
            self.assertIn("ComicInfo.xml", names)
            self.assertIn("000_cover.jpg", names)

        # Explicit repackage to PDF
        status, rep = self._json(
            f"/api/library/comics/{cid}/repackage",
            method="POST",
            json_body={"make_cbz": False, "make_pdf": True},
        )
        self.assertEqual(status, 200)
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["comic"]["has_pdf"])
        self.assertTrue(Path(rep["pdf_path"]).is_file())

        # Download generated PDF
        status, hdrs, pdf_bytes = self._req(f"/api/library/comics/{cid}/download?format=pdf")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("content-type"), "application/pdf")
        self.assertTrue(pdf_bytes.startswith(b"%PDF-"))

    def test_move_organize_and_delete(self) -> None:
        by_title = self._scan_and_get_ids()
        folder_cid = by_title["测试韩漫 第一话"]["id"]

        # Move category
        status, mv = self._json(
            f"/api/library/comics/{folder_cid}/move",
            method="POST",
            json_body={"category": "短篇漫画"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(mv["ok"])
        self.assertEqual(mv["comic"]["category"], "短篇漫画")
        moved_folder = Path(mv["comic"]["folder_path"])
        self.assertTrue(moved_folder.is_dir())
        self.assertIn("短篇漫画", moved_folder.parts)

        # Auto-organize uncategorized comic
        status, org = self._json(
            "/api/library/organize",
            method="POST",
            json_body={"mode": "smart"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(org["ok"])
        self.assertGreaterEqual(org["moved"], 1)
        uncat_rec = self.library.get_comic(by_title["【韩漫】未整理条漫测试"]["id"])
        self.assertIsNotNone(uncat_rec)
        assert uncat_rec is not None
        self.assertEqual(uncat_rec.category, "全彩条漫")

        # Delete comic with delete_files=True
        status, del_res = self._json(
            f"/api/library/comics/{folder_cid}/delete",
            method="POST",
            json_body={"delete_files": True},
        )
        self.assertEqual(status, 200)
        self.assertTrue(del_res["deleted"])
        self.assertIsNone(self.library.get_comic(folder_cid))
        self.assertFalse(moved_folder.exists())

    def test_categories_crud_and_reset(self) -> None:
        status, initial = self._json("/api/categories")
        self.assertEqual(status, 200)
        self.assertTrue(initial["ok"])
        rules = initial["categories"]
        self.assertGreaterEqual(len(rules), 6)

        # Add a custom category rule
        custom_rules = list(rules) + [
            {
                "name": "机甲科幻",
                "keywords": ["高达", "机甲", "gundam"],
                "priority": 96,
                "enabled": True,
            }
        ]
        status, saved = self._json(
            "/api/categories",
            method="POST",
            json_body={"categories": custom_rules},
        )
        self.assertEqual(status, 200)
        self.assertTrue(saved["ok"])
        self.assertTrue((self.lib_root / "categories.json").is_file())

        status, reloaded = self._json("/api/categories")
        self.assertEqual(status, 200)
        names = [r["name"] for r in reloaded["categories"]]
        self.assertIn("机甲科幻", names)

        # Reset back to defaults
        status, reset_res = self._json("/api/categories", method="POST", json_body={"reset": True})
        self.assertEqual(status, 200)
        self.assertNotIn("机甲科幻", [r["name"] for r in reset_res["categories"]])

    def test_lan_info_and_inline_qr_svg(self) -> None:
        status, info = self._json("/api/lan-info")
        self.assertEqual(status, 200)
        self.assertTrue(info["ok"])
        self.assertEqual(info["port"], self.port)
        self.assertIn(f":{self.port}", info["lan_url"])
        self.assertFalse(info["listening_on_lan"])

        svg = info["qr_svg"]
        self.assertTrue(svg.startswith("<svg "))
        self.assertTrue(svg.endswith("</svg>"))
        self.assertIn("<path ", svg)

        # Verify QR matrix finder pattern at top-left (7x7 outer ring dark, inner 3x3 dark)
        matrix = build_qr_matrix("http://192.168.1.88:18666")
        self.assertEqual(len(matrix), 25)  # Version 2 for 25-byte URL
        for i in range(7):
            self.assertTrue(matrix[0][i])
            self.assertTrue(matrix[6][i])
            self.assertTrue(matrix[i][0])
            self.assertTrue(matrix[i][6])
        for r in range(2, 5):
            for c in range(2, 5):
                self.assertTrue(matrix[r][c])
        self.assertIn("viewBox=", generate_qr_svg("http://127.0.0.1:18666"))

    def test_batch_preview_selection_local_files_and_temporary_profiles(self) -> None:
        self.library.record_comic(title="本地", category="全彩条漫", chat="alpha", post_id=10,
                                  folder_path=str(self.folder_comic_dir))
        self.library.record_comic(title="无文件", chat="alpha", post_id=11, category="全彩条漫")
        data = {"links": "t.me/alpha/10-12\ntg://resolve?domain=ALPHA&post=11\n错误行", "preview": True}
        before = self.config_store.get()
        status, preview = self._json("/api/jobs/check-duplicates", method="POST", json_body=data)
        self.assertEqual(status, 200)
        self.assertEqual([r["stored"] for r in preview["rows"]], [True, False, False])
        self.assertEqual((preview["repeats"], preview["invalid"]), (1, 1))
        data.update(selected=[0, 1], batch_profile="video", max_download_files=24)
        status, result = self._json("/api/jobs", method="POST", json_body=data)
        self.assertEqual(status, 200)
        self.assertEqual((result["count"], result["skipped"]), (1, 1))
        self.assertEqual(result["jobs"][0]["post_id"], 11)
        opts = result["jobs"][0]["overrides"]
        self.assertEqual((opts["media_mode"], opts["threads"], opts["max_download_files"]), ("video", 2, 24))
        self.assertFalse(opts["make_cbz"])
        self.assertEqual(self.config_store.get(), before)
        _, preview = self._json("/api/jobs/check-duplicates", method="POST", json_body=data)
        self.assertTrue(preview["rows"][1]["active"])
        _, retry = self._json("/api/jobs", method="POST", json_body=data)
        self.assertEqual(retry["count"], 0)
        for patch in ({"selected": [-1]}, {"selected": [True]}, {"selected": []}, {"batch_profile": "invalid"}):
            status, _ = self._json("/api/jobs", method="POST", json_body={**data, **patch})
            self.assertEqual(status, 400)
        self.assertEqual(self.config_store.get(), before)

    def test_jobs_retry_and_duplicate_check(self) -> None:
        # Record a comic with known Telegram source (chat, post_id)
        self.library.record_comic(
            title="已存在漫画",
            category="短篇漫画",
            chat="demo_chan",
            post_id=777,
            source_url="https://t.me/demo_chan/777",
        )

        self.library.record_comic(
            title="封面未完成", chat="demo_chan", post_id=888, page_count=0, cover_count=2,
        )
        status, dup_res = self._json(
            "/api/jobs/check-duplicates",
            method="POST",
            json_body={"links": "https://t.me/demo_chan/777\nhttps://t.me/demo_chan/888"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(dup_res["total_links"], 2)
        self.assertEqual(len(dup_res["duplicates"]), 1)
        self.assertEqual(dup_res["duplicates"][0]["comic"]["title"], "已存在漫画")

        # Enqueue job with category_override & force_redownload
        status, enq = self._json(
            "/api/jobs",
            method="POST",
            json_body={
                "links": "https://t.me/demo_chan/777",
                "category_override": "同人本",
                "force_redownload": True,
                "make_cbz": True,
                "make_pdf": False,
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(enq["ok"])
        self.assertEqual(enq["count"], 1)
        self.assertEqual(enq["jobs"][0]["overrides"]["category_override"], "同人本")
        self.assertTrue(enq["jobs"][0]["overrides"]["force_redownload"])

        # Retry existing failed job with engine_override
        status, ret = self._json(
            "/api/jobs/job_fail_1/retry",
            method="POST",
            json_body={"force_redownload": True, "engine_override": "telethon"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(ret["ok"])
        self.assertEqual(ret["job"]["engine"], "telethon")
        self.assertEqual(self.job_manager.retry_calls[-1], ("job_fail_1", True, "telethon"))

    def test_cbz_only_pdf_export_head_and_rest_delete(self) -> None:
        by_title = self._scan_and_get_ids()
        cbz_cid = by_title["测试同人本"]["id"]

        # HEAD on thumbnail returns 200 with empty body and Content-Length > 0
        st_h, hdrs_h, body_h = self._req(f"/api/library/comics/{cbz_cid}/thumb", method="HEAD")
        self.assertEqual(st_h, 200)
        self.assertEqual(body_h, b"")
        self.assertGreater(int(hdrs_h.get("content-length", "0")), 0)

        # On-the-fly PDF generation directly from a CBZ-only comic
        st_pdf, hdrs_pdf, pdf_bytes = self._req(f"/api/library/comics/{cbz_cid}/download?format=pdf")
        self.assertEqual(st_pdf, 200)
        self.assertEqual(hdrs_pdf.get("content-type"), "application/pdf")
        self.assertTrue(pdf_bytes.startswith(b"%PDF-"))
        updated_rec = self.library.get_comic(cbz_cid)
        self.assertIsNotNone(updated_rec)
        assert updated_rec is not None
        self.assertTrue(updated_rec.pdf_path and Path(updated_rec.pdf_path).is_file())

        # REST DELETE endpoint (keep files on disk when delete_files=false)
        st_del, del_data = self._json(
            f"/api/library/comics/{cbz_cid}?delete_files=false",
            method="DELETE",
        )
        self.assertEqual(st_del, 200)
        self.assertTrue(del_data["deleted"])
        self.assertIsNone(self.library.get_comic(cbz_cid))
        self.assertTrue(self.cbz_comic_path.is_file())

    def test_security_path_confinement_open_folder_and_download(self) -> None:
        # 1. Use a native absolute path outside both allowed roots on every OS.
        outside_file = self.root / "outside.txt"
        outside_file.write_text("fixture", encoding="utf-8")
        st_sys, res_sys = self._json(
            "/api/open-folder",
            method="POST",
            json_body={"path": str(outside_file.resolve())},
        )
        self.assertEqual(st_sys, 403)
        self.assertFalse(res_sys["ok"])

        # 2. Traversal outside library_root must be rejected and MUST NOT create directories
        outside_new = self.root / "outside_should_not_exist"
        traversal = str(self.lib_root / ".." / "outside_should_not_exist")
        st_tr, res_tr = self._json(
            "/api/open-folder",
            method="POST",
            json_body={"path": traversal},
        )
        self.assertEqual(st_tr, 403)
        self.assertFalse(res_tr["ok"])
        self.assertFalse(outside_new.exists())

        # 3. Non-existent directory INSIDE library_root must NOT be arbitrarily auto-created
        sub_new = self.lib_root / "nonexistent_subdir"
        st_ne, res_ne = self._json(
            "/api/open-folder",
            method="POST",
            json_body={"path": str(sub_new)},
        )
        self.assertEqual(st_ne, 404)
        self.assertFalse(res_ne["ok"])
        self.assertFalse(sub_new.exists())

        # 4. Download endpoint must refuse any file outside library_root with 403
        outside_cbz = self.root / "escape.cbz"
        with zipfile.ZipFile(outside_cbz, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("001.jpg", _make_jpeg_bytes())
        escaped = self.library.record_comic(
            title="外部路径测试",
            category="未分类",
            cbz_path=outside_cbz,
        )
        st_dl, _, _ = self._req(f"/api/library/comics/{escaped.id}/download?format=cbz")
        self.assertEqual(st_dl, 403)
        for resource in ("thumb", "pages", "page/0", "download?format=pdf"):
            code, _, _ = self._req(f"/api/library/comics/{escaped.id}/{resource}")
            self.assertIn(code, (403, 404))
        status, _ = self._json(f"/api/library/comics/{escaped.id}/repackage", method="POST",
                               json_body={"make_pdf": True})
        self.assertEqual(status, 403)
        self.assertFalse(outside_cbz.with_suffix(".pdf").exists())

    def _assert_post_forbidden(self, path: str, **headers: str) -> None:
        # A rejected request must get its response before the upload starts.
        # Sending a body after the server closes can reset the socket on Windows.
        code, response_headers, raw = self._req(
            path, method="POST",
            extra_headers={"Content-Type": "application/json", "Content-Length": "2", **headers},
        )
        self.assertEqual(code, 403, path)
        self.assertFalse(json.loads(raw)["ok"], path)
        self.assertEqual(response_headers.get("connection"), "close", path)

    def test_early_rejection_closes_http11_connection_before_body(self) -> None:
        for headers, expected in (
            ({"Content-Length": "2", "Sec-Fetch-Site": "cross-site"}, 403),
            ({"Content-Length": "invalid"}, 400),
            ({"Content-Length": "1048577"}, 413),
        ):
            with self.subTest(status=expected):
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
                try:
                    conn.request("POST", "/api/jobs", headers=headers)
                    with conn.getresponse() as response:
                        self.assertEqual(response.status, expected)
                        self.assertFalse(json.loads(response.read())["ok"])
                        self.assertTrue(response.will_close)
                finally:
                    conn.close()

    def test_read_only_lan_and_cross_origin_guard(self) -> None:
        self.config_store.update({"telethon_api_hash": "test", "proxy": "http://localhost:1234"})
        with mock.patch.object(self.server.RequestHandlerClass, "_is_loopback_client", return_value=False):
            _, status = self._json("/api/status")
            self.assertTrue(status["read_only"])
            for key in ("telethon_api_id", "telethon_api_hash", "proxy"):
                self.assertNotIn(key, status["config"])
            self.assertFalse(status["clipboard"]["recent"])
            self.assertFalse(self._json("/api/jobs")[1]["jobs"])
            self.assertEqual(self._json("/api/jobs")[1]["interrupted_count"], 0)
            self.assertEqual(status["interrupted_count"], 0)
            for path in (
                "/api/config",
                "/api/login/tdl",
                "/api/saved-messages/scan",
                "/api/jobs",
                "/api/jobs/resume-interrupted",
                "/api/subscriptions",
                "/api/subscriptions/remove",
                "/api/subscriptions/check",
                "/api/library/cleanup",
                "/api/trial/diagnostics",
                "/api/trial/seed",
                "/api/trial/live-download",
                "/api/trial/cleanup",
            ):
                self._assert_post_forbidden(path)
            self.assertEqual(self._req("/api/channels")[0], 403)
            self.assertEqual(self._req("/api/subscriptions")[0], 403)
            self.assertEqual(self._req("/api/library/comics/a", method="DELETE")[0], 403)
            self.assertEqual(self._req("/api/library/summary")[0], 200)
        self._assert_post_forbidden("/api/config", Origin="https://example.org")

    def test_lan_get_never_creates_archives_or_exposes_local_paths(self) -> None:
        rec = self.library.record_comic(title="folder", folder_path=self.folder_comic_dir)
        url = f"/api/library/comics/{rec.id}/download?format=cbz"
        with mock.patch.object(self.server.RequestHandlerClass, "_is_loopback_client", return_value=False):
            for method in ("GET", "HEAD"):
                self.assertEqual(self._req(url, method=method)[0], 403)
            self.assertFalse(self.folder_comic_dir.with_suffix(".cbz").exists())
            _, status = self._json("/api/status")
            self.assertNotIn("output_dir", status["config"])
            self.assertNotIn("project_root", status)
            _, rows = self._json("/api/library/comics")
            self.assertNotIn("folder_path", rows["comics"][0])
            _, summary = self._json("/api/library/summary")
            self.assertNotIn("library_root", summary)
            self.assertEqual(self._req(f"/api/library/comics/{rec.id}/page/0")[0], 200)
        self.assertEqual(self._req(url)[0], 200)
        with mock.patch.object(self.server.RequestHandlerClass, "_is_loopback_client", return_value=False):
            self.assertEqual(self._req(url)[0], 200)

    def test_nonlocal_host_cannot_control_jobs_even_on_loopback(self) -> None:
        headers = {"Host": "not-local.invalid", "Origin": "http://not-local.invalid"}
        self._assert_post_forbidden("/api/jobs/clear", **headers)

    def test_ambiguous_delete_flag_cannot_delete_files_or_records(self) -> None:
        rec = self.library.record_comic(title="book", folder_path=self.folder_comic_dir)
        for method, suffix in [("POST", "/delete"), ("DELETE", "")]:
            path = f"/api/library/comics/{rec.id}{suffix}"
            self.assertEqual(self._json(path, method=method, json_body={"delete_files": "false"})[0], 400)
            self.assertIsNotNone(self.library.get_comic(rec.id))
            self.assertTrue(self.folder_comic_dir.exists())

    def test_invalid_quota_is_rejected_before_config_update(self) -> None:
        for key, val in (("max_download_gb", "inf"), ("max_download_files", "1e999"),
                         ("max_download_gb", 1e308), ("max_download_gb", "NaN")):
            self.assertEqual(self._json("/api/config", method="POST", json_body={key: val})[0], 400)

    def test_invalid_and_huge_request_bodies_do_not_execute_commands(self) -> None:
        # The server rejects oversize requests from the headers alone. If we also send
        # the body, Windows can reset the socket while the client is still writing.
        cases = (
            (b"[1,2]", {}, 400),
            (b"{", {}, 400),
            (b"", {"Content-Length": str(2 ** 20 + 16)}, 413),
        )
        for data, headers, expected in cases:
            req = urllib.request.Request(self.base_url + "/api/jobs/clear", data=data, headers=headers, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(req, timeout=4).close()
            self.assertEqual(caught.exception.code, expected)
            caught.exception.close()

    def test_gallery_page_does_not_walk_all_media_and_has_more_is_precise(self) -> None:
        self.library.scan_library()
        with mock.patch("src.library._list_folder_media_files", return_value=[]) as walk:
            code, page1 = self._json("/api/library/comics?compact=1&limit=2")
            self.assertEqual(code, 200)
            self.assertEqual(len(page1["comics"]), 2)
            walk.assert_not_called()
            self.assertTrue(page1["has_more"])
            _, page2 = self._json("/api/library/comics?compact=1&limit=2&offset=2")
            self.assertFalse(page2["has_more"])
            ids = [r["id"] for r in page1["comics"] + page2["comics"]]
            self.assertEqual(len(ids), len(set(ids)))

    def test_bat_launchers_pure_crlf_no_bom(self) -> None:
        for fname in ("启动漫画下载器.bat", "首次登录Telegram(扫码).bat"):
            raw = (self.project_root / fname).read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{fname} must not have UTF-8 BOM")
            self.assertIn(b"\r\n", raw, f"{fname} must use Windows CRLF")
            self.assertNotIn(b"\n", raw.replace(b"\r\n", b""), f"{fname} contains bare LF")

    def test_run_cli_routes_telegraph_links(self) -> None:
        from unittest import mock
        from src import server as srv_mod
        from src import telegraph as tgph_mod

        called: List[Tuple[str, Any]] = []

        def _fake_tgph(**kwargs: Any) -> None:
            called.append((kwargs["link"].canonical_url, kwargs["opts"]))

        with mock.patch.object(srv_mod, "ConfigStore", return_value=_FakeConfigStore(self.lib_root)):
            with mock.patch.object(tgph_mod, "download_comic_from_telegraph", side_effect=_fake_tgph):
                rc = srv_mod.run_cli(
                    ["https://telegra.ph/Sample-Comic-01"],
                    title="测试",
                    make_pdf=False,
                    make_cbz=True,
                    max_gb=2.5,
                    max_files=80,
                    media_mode="video",
                )

        self.assertEqual(rc, 0)
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0][0], "https://telegra.ph/Sample-Comic-01")
        self.assertTrue(called[0][1].dedup_images)
        self.assertEqual(called[0][1].classification_mode, "smart")
        self.assertEqual(called[0][1].max_download_gb, 2.5)
        self.assertEqual(called[0][1].max_download_files, 80)
        self.assertEqual(called[0][1].media_mode, "video")

    def test_quota_endpoints_and_jobs_forwarding(self) -> None:
        # 1. GET /api/status and GET /api/jobs include live quota object
        st_s, status_data = self._json("/api/status")
        self.assertEqual(st_s, 200)
        self.assertIn("quota", status_data)
        self.assertIn("desktop_shortcut_exists", status_data)
        self.assertEqual(status_data["quota"]["session_files"], 42)
        self.assertEqual(status_data["quota"]["session_gb"], 2.0)

        st_j, jobs_data = self._json("/api/jobs")
        self.assertEqual(st_j, 200)
        self.assertIn("quota", jobs_data)
        self.assertEqual(jobs_data["quota"]["session_files"], 42)

        # 2. GET /api/quota and POST /api/quota/reset
        st_q, q_data = self._json("/api/quota")
        self.assertEqual(st_q, 200)
        self.assertEqual(q_data["max_download_gb"], 5.0)
        self.assertEqual(q_data["max_download_files"], 100)

        st_r, r_data = self._json("/api/quota/reset", method="POST", json_body={})
        self.assertEqual(st_r, 200)
        self.assertTrue(r_data["ok"])
        self.assertEqual(self.job_manager.reset_quota_calls, 1)
        self.assertEqual(r_data["quota"]["session_files"], 0)
        self.assertEqual(r_data["quota"]["session_gb"], 0.0)

        # 3. POST /api/jobs persists and forwards media_mode & quota fields
        st_enq, enq = self._json(
            "/api/jobs",
            method="POST",
            json_body={
                "links": "https://t.me/anime_chan/101",
                "media_mode": "video",
                "max_download_gb": 3.5,
                "max_download_files": 25,
                "quota_scope": "per_job",
                "quota_action": "finish_current",
            },
        )
        self.assertEqual(st_enq, 200)
        self.assertTrue(enq["ok"])
        overrides = enq["jobs"][0]["overrides"]
        self.assertEqual(overrides["media_mode"], "video")
        self.assertEqual(overrides["max_download_gb"], 3.5)
        self.assertEqual(overrides["max_download_files"], 25)
        self.assertEqual(overrides["quota_scope"], "per_job")
        self.assertEqual(overrides["quota_action"], "finish_current")
        persisted = self.config_store.get()
        self.assertEqual(persisted["media_mode"], "video")
        self.assertEqual(persisted["max_download_gb"], 3.5)
        self.assertEqual(persisted["max_download_files"], 25)
        self.assertEqual(persisted["quota_scope"], "per_job")
        self.assertEqual(persisted["quota_action"], "finish_current")

    def test_video_range_streaming_files_list_and_traversal_guard(self) -> None:
        # Create an anime folder with 2 MP4 video episodes inside library_root
        anime_dir = self.lib_root / "动漫番剧" / "测试番剧"
        anime_dir.mkdir(parents=True, exist_ok=True)
        ep1_payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        ep2_payload = b"EPISODE_TWO_DATA_PAYLOAD_1234567890"
        (anime_dir / "01_第一集.mp4").write_bytes(ep1_payload)
        (anime_dir / "02_第二集.mp4").write_bytes(ep2_payload)

        anime_rec = self.library.record_comic(
            title="测试番剧",
            category="动漫番剧",
            content_type="anime",
            folder_path=anime_dir,
        )

        # Filter /api/library/comics?content_type=anime
        st_ct, ct_res = self._json("/api/library/comics?content_type=anime")
        self.assertEqual(st_ct, 200)
        self.assertEqual(len(ct_res["comics"]), 1)
        self.assertEqual(ct_res["comics"][0]["id"], anime_rec.id)
        self.assertEqual(ct_res["comics"][0]["video_count"], 2)

        # GET /api/library/comics/<id>/files
        st_fl, fl_res = self._json(f"/api/library/comics/{anime_rec.id}/files")
        self.assertEqual(st_fl, 200)
        self.assertTrue(fl_res["ok"])
        self.assertEqual(len(fl_res["files"]), 2)
        self.assertEqual(fl_res["files"][0]["kind"], "video")
        self.assertEqual(fl_res["files"][0]["url"], f"/api/library/comics/{anime_rec.id}/file/0")

        # Full GET returns 200 + Accept-Ranges: bytes
        st_full, hdrs_full, body_full = self._req(f"/api/library/comics/{anime_rec.id}/file/0")
        self.assertEqual(st_full, 200)
        self.assertEqual(hdrs_full.get("accept-ranges"), "bytes")
        self.assertEqual(hdrs_full.get("content-type"), "video/mp4")
        self.assertEqual(body_full, ep1_payload)

        # HTTP Range: bytes=0-9 -> 206 Partial Content
        st_r, hdrs_r, body_r = self._req(
            f"/api/library/comics/{anime_rec.id}/file/0",
            extra_headers={"Range": "bytes=0-9"},
        )
        self.assertEqual(st_r, 206)
        self.assertEqual(hdrs_r.get("accept-ranges"), "bytes")
        self.assertEqual(hdrs_r.get("content-range"), f"bytes 0-9/{len(ep1_payload)}")
        self.assertEqual(hdrs_r.get("content-length"), "10")
        self.assertEqual(body_r, ep1_payload[:10])

        # Suffix range bytes=-6 -> last 6 bytes
        st_suf, hdrs_suf, body_suf = self._req(
            f"/api/library/comics/{anime_rec.id}/file/0",
            extra_headers={"Range": "bytes=-6"},
        )
        self.assertEqual(st_suf, 206)
        self.assertEqual(body_suf, ep1_payload[-6:])
        self.assertEqual(
            hdrs_suf.get("content-range"),
            f"bytes {len(ep1_payload) - 6}-{len(ep1_payload) - 1}/{len(ep1_payload)}",
        )

        # Out-of-bounds range -> 416 Range Not Satisfiable
        st_416, hdrs_416, _ = self._req(
            f"/api/library/comics/{anime_rec.id}/file/0",
            extra_headers={"Range": "bytes=9999-10050"},
        )
        self.assertEqual(st_416, 416)
        self.assertEqual(hdrs_416.get("content-range"), f"bytes */{len(ep1_payload)}")

        # HEAD with Range returns 206 with empty body and Content-Length=10
        st_hr, hdrs_hr, body_hr = self._req(
            f"/api/library/comics/{anime_rec.id}/file/0",
            method="HEAD",
            extra_headers={"Range": "bytes=0-9"},
        )
        self.assertEqual(st_hr, 206)
        self.assertEqual(body_hr, b"")
        self.assertEqual(hdrs_hr.get("content-length"), "10")

        # ?download=1 sets RFC 5987 UTF-8 Content-Disposition attachment header
        st_dl, hdrs_dl, body_dl = self._req(f"/api/library/comics/{anime_rec.id}/file/0?download=1")
        self.assertEqual(st_dl, 200)
        self.assertIn("attachment;", hdrs_dl.get("content-disposition", ""))
        self.assertIn("filename*=UTF-8''", hdrs_dl.get("content-disposition", ""))
        self.assertEqual(body_dl, ep1_payload)

        # Traversal / outside-library_root guard -> 403 Forbidden
        outside_dir = self.root / "outside_video_dir"
        outside_dir.mkdir(parents=True, exist_ok=True)
        (outside_dir / "secret.mp4").write_bytes(b"SECRET_OUTSIDE_VIDEO")
        escaped_vid = self.library.record_comic(
            title="外部视频测试",
            category="视频影视",
            content_type="video",
            folder_path=outside_dir,
        )
        st_esc, _, _ = self._req(f"/api/library/comics/{escaped_vid.id}/file/0")
        self.assertEqual(st_esc, 403)

    def test_novel_reader_utf8_gbk_and_non_text_epub(self) -> None:
        novel_dir = self.lib_root / "电子小说" / "轻小说合集"
        novel_dir.mkdir(parents=True, exist_ok=True)
        utf8_text = "第一章 异世界启程\n你好，这是 UTF-8 编码的小说正文。"
        gbk_text = "第二章 归途\n你好，这是 GBK 编码的中文小说正文。"
        (novel_dir / "01_utf8.txt").write_bytes(utf8_text.encode("utf-8"))
        (novel_dir / "02_gbk.txt").write_bytes(gbk_text.encode("gbk"))
        (novel_dir / "03_ebook.epub").write_bytes(b"PK\x03\x04FAKE_EPUB_CONTENT")

        novel_rec = self.library.record_comic(
            title="轻小说合集",
            category="电子小说",
            content_type="novel",
            folder_path=novel_dir,
        )

        # UTF-8 TXT
        st0, n0 = self._json(f"/api/library/comics/{novel_rec.id}/novel/0")
        self.assertEqual(st0, 200)
        self.assertTrue(n0["ok"])
        self.assertIn("UTF-8 编码的小说正文", n0["text"])
        self.assertIn("?download=1", n0["download_url"])

        # GBK TXT
        st1, n1 = self._json(f"/api/library/comics/{novel_rec.id}/novel/1")
        self.assertEqual(st1, 200)
        self.assertTrue(n1["ok"])
        self.assertIn("GBK 编码的中文小说正文", n1["text"])
        self.assertIn("gb", n1["encoding"].lower())

        # Non-text EPUB returns graceful 400 with download_url hint
        st2, n2 = self._json(f"/api/library/comics/{novel_rec.id}/novel/2")
        self.assertEqual(st2, 400)
        self.assertFalse(n2["ok"])
        self.assertIn("download_url", n2)
        self.assertIn(f"/api/library/comics/{novel_rec.id}/file/2?download=1", n2["download_url"])

    def test_desktop_shortcut_endpoint_monkeypatched_temp_dir(self) -> None:
        from unittest import mock
        from src import server as srv_mod

        fake_desktop = self.root / "FakeDesktop"
        fake_desktop.mkdir(parents=True, exist_ok=True)
        fake_lnk = fake_desktop / "纸飞机资源一键下载器.lnk"

        def _fake_create(project_root: Path, *, force_icon: bool = False) -> Path:
            fake_lnk.write_bytes(b"FAKE_LNK_CONTENT")
            return fake_lnk

        with mock.patch.object(srv_mod, "get_windows_desktop_dir", return_value=fake_desktop):
            with mock.patch.object(srv_mod, "create_desktop_shortcut", side_effect=_fake_create) as m_create:
                # Before creating, /api/status reports desktop_shortcut_exists=False
                st_before, s_before = self._json("/api/status")
                self.assertEqual(st_before, 200)
                self.assertFalse(s_before["desktop_shortcut_exists"])

                # POST /api/shortcut/desktop creates shortcut in temp dir (never touching real Desktop)
                st_post, post_res = self._json("/api/shortcut/desktop", method="POST", json_body={})
                self.assertEqual(st_post, 200)
                self.assertTrue(post_res["ok"])
                self.assertEqual(post_res["path"], str(fake_lnk))
                self.assertIn("已在桌面生成快捷方式", post_res["message"])
                self.assertTrue(fake_lnk.is_file())
                m_create.assert_called_once()

                # After creating, /api/status reports desktop_shortcut_exists=True
                st_after, s_after = self._json("/api/status")
                self.assertEqual(st_after, 200)
                self.assertTrue(s_after["desktop_shortcut_exists"])

    def test_clipboard_endpoints_and_loopback_guard(self) -> None:
        watcher = self.job_manager.get_clipboard_watcher()
        watcher.captured_count = 2
        watcher.recent = [{"url": "https://t.me/demo/101", "time": "12:00:01"}]

        # 1. GET /api/status, /api/jobs, and /api/clipboard expose clipboard status
        st_s, s_data = self._json("/api/status")
        self.assertEqual(st_s, 200)
        self.assertIn("clipboard", s_data)
        self.assertFalse(s_data["clipboard"]["enabled"])
        self.assertEqual(s_data["clipboard"]["captured_count"], 2)

        st_j, j_data = self._json("/api/jobs")
        self.assertEqual(st_j, 200)
        self.assertIn("clipboard", j_data)
        self.assertEqual(j_data["clipboard"]["captured_count"], 2)

        st_c, c_data = self._json("/api/clipboard")
        self.assertEqual(st_c, 200)
        self.assertFalse(c_data["enabled"])
        self.assertEqual(c_data["captured_count"], 2)

        # 2. POST /api/clipboard start, clear, stop on loopback
        st_on, on_data = self._json("/api/clipboard", method="POST", json_body={"enabled": True})
        self.assertEqual(st_on, 200)
        self.assertTrue(on_data["ok"])
        self.assertTrue(on_data["clipboard"]["enabled"])
        self.assertEqual(watcher.start_calls, 1)

        st_clr, clr_data = self._json("/api/clipboard", method="POST", json_body={"action": "clear"})
        self.assertEqual(st_clr, 200)
        self.assertTrue(clr_data["ok"])
        self.assertEqual(clr_data["clipboard"]["captured_count"], 0)
        self.assertEqual(clr_data["clipboard"]["recent"], [])
        self.assertEqual(watcher.clear_calls, 1)

        st_off, off_data = self._json("/api/clipboard", method="POST", json_body={"enabled": False})
        self.assertEqual(st_off, 200)
        self.assertTrue(off_data["ok"])
        self.assertFalse(off_data["clipboard"]["enabled"])
        self.assertEqual(watcher.stop_calls, 1)

        # 3. Missing action/enabled returns 400
        st_bad, bad_data = self._json("/api/clipboard", method="POST", json_body={})
        self.assertEqual(st_bad, 400)
        self.assertFalse(bad_data["ok"])

        # 4. Non-loopback LAN client must be rejected with 403 Forbidden
        base_handler = make_handler(
            self.project_root,
            self.config_store,
            self.job_manager,
            library=self.library,
            bind_host="0.0.0.0",
        )

        class _LanClientHandler(base_handler):  # type: ignore[valid-type, misc]
            def __init__(self, request: Any, client_address: Any, server: Any) -> None:
                super().__init__(request, ("192.168.1.99", client_address[1]), server)

        lan_server = ThreadingHTTPServer(("127.0.0.1", 0), _LanClientHandler)
        lan_thread = threading.Thread(target=lan_server.serve_forever, daemon=True)
        lan_thread.start()
        try:
            lan_req = urllib.request.Request(
                f"http://127.0.0.1:{lan_server.server_port}/api/clipboard",
                headers={"Content-Type": "application/json", "Content-Length": "17"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(lan_req, timeout=4)
            self.assertEqual(ctx.exception.code, 403)
            self.assertEqual(ctx.exception.headers.get("Connection"), "close")
            err_body = json.loads(ctx.exception.read().decode("utf-8"))
            self.assertFalse(err_body["ok"])
            self.assertFalse(watcher.enabled)
        finally:
            lan_server.shutdown()
            lan_server.server_close()
            lan_thread.join(timeout=3)

    def test_channels_and_saved_messages_endpoints_mocked(self) -> None:
        calls: Dict[str, Any] = {}

        def _fake_list_chats(project_root: Path, proxy: str = "") -> List[Dict[str, Any]]:
            calls["list_chats"] = (project_root, proxy)
            return [
                {
                    "id": 1001,
                    "username": "comic_hub",
                    "title": "韩漫精选频道",
                    "type": "channel",
                    "chat_arg": "comic_hub",
                }
            ]

        def _fake_fetch_posts(
            project_root: Path,
            chat: str,
            *,
            limit: int = 30,
            proxy: str = "",
            library: Any = None,
        ) -> Dict[str, Any]:
            calls["fetch_posts"] = (project_root, chat, limit, proxy, library)
            return {
                "chat": chat,
                "is_private": False,
                "posts": [
                    {
                        "post_id": 501,
                        "url": f"https://t.me/{chat}/501",
                        "title": "第 1 话 试看",
                        "date": "2026-12-18 20:00",
                        "reply_count": 42,
                        "has_comments": True,
                        "media_kinds": ["comic"],
                        "media_summary": "漫画图集",
                        "telegraph_urls": [],
                        "already_downloaded": False,
                        "existing_comic_id": None,
                        "existing_category": None,
                    }
                ],
            }

        def _fake_saved_messages(
            project_root: Path,
            *,
            limit: int = 30,
            proxy: str = "",
            library: Any = None,
        ) -> Dict[str, Any]:
            calls["saved_messages"] = (project_root, limit, proxy, library)
            return {
                "items": [
                    {
                        "url": "https://t.me/anime_hub/88",
                        "title": "新番第一集 1080p",
                        "date": "2026-12-18 21:00",
                        "source_note": "转发自 番剧频道",
                        "media_summary": "视频",
                        "already_downloaded": False,
                        "existing_comic_id": None,
                    }
                ]
            }

        fake_channels_mod = types.ModuleType("src.channels")
        fake_channels_mod.list_subscribed_chats = _fake_list_chats  # type: ignore[attr-defined]
        fake_channels_mod.fetch_channel_posts = _fake_fetch_posts  # type: ignore[attr-defined]
        fake_channels_mod.fetch_saved_messages = _fake_saved_messages  # type: ignore[attr-defined]

        self.config_store.update({"proxy": "http://127.0.0.1:7897"})

        with mock.patch.dict(sys.modules, {"src.channels": fake_channels_mod}):
            # 1. GET /api/channels
            st_ch, ch_data = self._json("/api/channels")
            self.assertEqual(st_ch, 200)
            self.assertTrue(ch_data["ok"])
            self.assertEqual(len(ch_data["channels"]), 1)
            self.assertEqual(ch_data["channels"][0]["username"], "comic_hub")
            self.assertEqual(calls["list_chats"], (self.project_root, "http://127.0.0.1:7897"))

            # 2. POST /api/channels/posts (passes job_manager.get_library() -> self.library)
            st_p, p_data = self._json(
                "/api/channels/posts",
                method="POST",
                json_body={"chat": "comic_hub", "limit": 50},
            )
            self.assertEqual(st_p, 200)
            self.assertTrue(p_data["ok"])
            self.assertEqual(p_data["chat"], "comic_hub")
            self.assertEqual(len(p_data["posts"]), 1)
            self.assertEqual(p_data["posts"][0]["reply_count"], 42)
            self.assertEqual(
                calls["fetch_posts"],
                (self.project_root, "comic_hub", 50, "http://127.0.0.1:7897", self.library),
            )

            # Empty chat returns 400
            st_empty, empty_data = self._json("/api/channels/posts", method="POST", json_body={"chat": ""})
            self.assertEqual(st_empty, 400)
            self.assertFalse(empty_data["ok"])

            # 3. POST /api/saved-messages/scan (passes self.library)
            st_sm, sm_data = self._json(
                "/api/saved-messages/scan",
                method="POST",
                json_body={"limit": 25},
            )
            self.assertEqual(st_sm, 200)
            self.assertTrue(sm_data["ok"])
            self.assertEqual(len(sm_data["items"]), 1)
            self.assertEqual(sm_data["items"][0]["url"], "https://t.me/anime_hub/88")
            self.assertEqual(
                calls["saved_messages"],
                (self.project_root, 25, "http://127.0.0.1:7897", self.library),
            )

            # 4. NotLoggedInError -> HTTP 400 with friendly Chinese message
            def _raise_not_logged_in(*_args: Any, **_kwargs: Any) -> Any:
                raise NotLoggedInError("尚未登录 Telegram")

            fake_channels_mod.list_subscribed_chats = _raise_not_logged_in  # type: ignore[attr-defined]
            fake_channels_mod.fetch_channel_posts = _raise_not_logged_in  # type: ignore[attr-defined]
            fake_channels_mod.fetch_saved_messages = _raise_not_logged_in  # type: ignore[attr-defined]

            st_e1, e1 = self._json("/api/channels")
            self.assertEqual(st_e1, 400)
            self.assertFalse(e1["ok"])
            self.assertTrue(e1["not_logged_in"])
            self.assertIn("登录", e1["error"])

            st_e2, e2 = self._json("/api/channels/posts", method="POST", json_body={"chat": "@demo"})
            self.assertEqual(st_e2, 400)
            self.assertFalse(e2["ok"])
            self.assertTrue(e2["not_logged_in"])

            st_e3, e3 = self._json("/api/saved-messages/scan", method="POST", json_body={"limit": 10})
            self.assertEqual(st_e3, 400)
            self.assertFalse(e3["ok"])
            self.assertTrue(e3["not_logged_in"])

    def test_favicon_get_head_and_missing_204(self) -> None:
        # 1. Existing assets/app.ico serves 200 image/x-icon with 86400s cache
        st, hdrs, raw = self._req("/favicon.ico")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-type"), "image/x-icon")
        self.assertIn("max-age=86400", hdrs.get("cache-control", ""))
        self.assertGreater(len(raw), 100)

        # HEAD returns 200 with empty body and Content-Length == len(raw)
        st_h, hdrs_h, body_h = self._req("/favicon.ico", method="HEAD")
        self.assertEqual(st_h, 200)
        self.assertEqual(body_h, b"")
        self.assertEqual(int(hdrs_h.get("content-length", "0")), len(raw))

        # 2. Missing assets/app.ico returns 204 No Content (no 404 console noise)
        empty_proj = self.root / "no_icon_proj"
        empty_proj.mkdir(parents=True, exist_ok=True)
        h_cls = make_handler(
            empty_proj,
            self.config_store,
            self.job_manager,
            library=self.library,
            subscription_store=self.subscription_store,
        )
        srv = ThreadingHTTPServer(("127.0.0.1", 0), h_cls)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            for method in ("GET", "HEAD"):
                req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/favicon.ico", method=method)
                with urllib.request.urlopen(req, timeout=10) as resp:
                    self.assertEqual(resp.status, 204)
                    self.assertEqual(resp.read(), b"")
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3)

    def test_interrupted_jobs_count_and_resume_endpoint(self) -> None:
        self.job_manager._jobs["job_int_1"] = _FakeJob(
            id="job_int_1",
            url="https://t.me/demo_chan/101",
            chat="demo_chan",
            post_id=101,
            status="interrupted",
            stage="上次运行中断（可一键恢复）",
            resumable=True,
        )
        self.job_manager._jobs["job_int_2"] = _FakeJob(
            id="job_int_2",
            url="tg://saved/55",
            chat="saved",
            post_id=55,
            status="interrupted",
            stage="上次运行中断（可一键恢复）",
            resumable=True,
        )

        st_s, s_data = self._json("/api/status")
        self.assertEqual(st_s, 200)
        self.assertEqual(s_data["interrupted_count"], 2)

        st_j, j_data = self._json("/api/jobs")
        self.assertEqual(st_j, 200)
        self.assertEqual(j_data["interrupted_count"], 2)

        st_r, r_data = self._json("/api/jobs/resume-interrupted", method="POST", json_body={})
        self.assertEqual(st_r, 200)
        self.assertTrue(r_data["ok"])
        self.assertEqual(r_data["resumed"], 2)
        self.assertEqual(len(r_data["jobs"]), 2)

        # After resume, interrupted_count drops back to 0
        _, s_after = self._json("/api/status")
        self.assertEqual(s_after["interrupted_count"], 0)

    def test_channel_posts_deep_crawler_params_and_pagination(self) -> None:
        captured: List[Dict[str, Any]] = []

        def _fake_fetch_deep(
            project_root: Path,
            chat: str,
            *,
            limit: int = 30,
            proxy: str = "",
            library: Any = None,
            before_id: Optional[int] = None,
            keyword: str = "",
            media_filter: str = "all",
            min_id: Optional[int] = None,
            max_id: Optional[int] = None,
            since_days: Optional[int] = None,
        ) -> Dict[str, Any]:
            captured.append(
                {
                    "chat": chat,
                    "limit": limit,
                    "before_id": before_id,
                    "keyword": keyword,
                    "media_filter": media_filter,
                    "min_id": min_id,
                    "max_id": max_id,
                    "since_days": since_days,
                }
            )
            return {
                "chat": chat,
                "is_private": False,
                "posts": [
                    {
                        "post_id": 200,
                        "url": f"https://t.me/{chat}/200",
                        "title": "深扒漫画测试",
                        "date": 1734500000,
                        "reply_count": 15,
                        "has_comments": True,
                        "media_kinds": ["image"],
                        "media_summary": "图片",
                        "telegraph_urls": [],
                        "inline_button_urls": ["https://teletype.in/@artist/ch1"],
                        "estimated_size_bytes": 12_500_000,
                        "already_downloaded": False,
                        "existing_comic_id": None,
                        "existing_category": None,
                    }
                ],
                "oldest_post_id": 200,
                "has_more": True,
            }

        fake_mod = types.ModuleType("src.channels")
        fake_mod.fetch_channel_posts = _fake_fetch_deep  # type: ignore[attr-defined]

        with mock.patch.dict(sys.modules, {"src.channels": fake_mod}):
            st, res = self._json(
                "/api/channels/posts",
                method="POST",
                json_body={
                    "chat": "deep_chan",
                    "limit": 40,
                    "before_id": 250,
                    "keyword": "漫画",
                    "media_filter": "comic",
                    "min_id": 100,
                    "max_id": 249,
                    "since_days": 7,
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(res["ok"])
            self.assertEqual(res["oldest_post_id"], 200)
            self.assertTrue(res["has_more"])
            self.assertEqual(len(res["posts"]), 1)
            self.assertEqual(captured[-1], {
                "chat": "deep_chan",
                "limit": 40,
                "before_id": 250,
                "keyword": "漫画",
                "media_filter": "comic",
                "min_id": 100,
                "max_id": 249,
                "since_days": 7,
            })

            # Invalid integer param returns 400
            st_bad, bad = self._json(
                "/api/channels/posts",
                method="POST",
                json_body={"chat": "deep_chan", "before_id": "abc"},
            )
            self.assertEqual(st_bad, 400)
            self.assertFalse(bad["ok"])

    def test_subscriptions_crud_check_and_not_logged_in(self) -> None:
        # 1. Initially empty
        st0, d0 = self._json("/api/subscriptions")
        self.assertEqual(st0, 200)
        self.assertTrue(d0["ok"])
        self.assertEqual(d0["subscriptions"], [])

        # 2. Add subscription
        st1, d1 = self._json(
            "/api/subscriptions",
            method="POST",
            json_body={
                "chat": "@manga_weekly",
                "title": "每周漫画精选",
                "default_category": "全彩条漫",
                "media_mode": "comic",
            },
        )
        self.assertEqual(st1, 200)
        self.assertTrue(d1["ok"])
        self.assertEqual(d1["subscription"]["chat"], "manga_weekly")
        self.assertEqual(d1["subscription"]["title"], "每周漫画精选")
        self.assertEqual(d1["subscription"]["media_mode"], "comic")
        self.assertEqual(len(d1["subscriptions"]), 1)

        # 2b. Partial cursor update omitting media_mode must preserve existing media_mode/title/category
        st1b, d1b = self._json(
            "/api/subscriptions",
            method="POST",
            json_body={"chat": "manga_weekly", "last_seen_post_id": 250},
        )
        self.assertEqual(st1b, 200)
        self.assertTrue(d1b["ok"])
        self.assertEqual(d1b["subscription"]["last_seen_post_id"], 250)
        self.assertEqual(d1b["subscription"]["media_mode"], "comic")
        self.assertEqual(d1b["subscription"]["title"], "每周漫画精选")
        self.assertEqual(d1b["subscription"]["default_category"], "全彩条漫")

        # Reset cursor back to 0 for check_updates assertions below
        st1c, d1c = self._json(
            "/api/subscriptions",
            method="POST",
            json_body={"chat": "manga_weekly", "last_seen_post_id": 0},
        )
        self.assertEqual(st1c, 200)
        self.assertEqual(d1c["subscription"]["media_mode"], "comic")
        self.assertEqual(d1c["subscription"]["last_seen_post_id"], 0)

        # 3. Check updates (mocking subscriptions.fetch_channel_posts)
        def _fake_fetch(project_root: Path, chat: str, **_kwargs: Any) -> Dict[str, Any]:
            return {
                "chat": chat,
                "is_private": False,
                "posts": [
                    {
                        "post_id": 310,
                        "url": f"https://t.me/{chat}/310",
                        "title": "最新第 310 话",
                        "date": 1734600000,
                        "reply_count": 20,
                        "has_comments": True,
                        "media_kinds": ["image"],
                        "media_summary": "图片",
                        "already_downloaded": False,
                    }
                ],
                "oldest_post_id": 310,
                "has_more": False,
            }

        with mock.patch("src.subscriptions.fetch_channel_posts", side_effect=_fake_fetch):
            st_chk, chk = self._json(
                "/api/subscriptions/check",
                method="POST",
                json_body={"limit_per_channel": 15, "advance_cursor": False},
            )
            self.assertEqual(st_chk, 200)
            self.assertTrue(chk["ok"])
            self.assertEqual(chk["total_new_posts"], 1)
            self.assertEqual(chk["new_posts"][0]["post_id"], 310)
            # Cursor did not advance when advance_cursor=False
            self.assertEqual(chk["subscriptions"][0]["last_seen_post_id"], 0)

            st_adv, adv = self._json(
                "/api/subscriptions/check",
                method="POST",
                json_body={"advance_cursor": True},
            )
            self.assertEqual(st_adv, 200)
            self.assertEqual(adv["subscriptions"][0]["last_seen_post_id"], 310)

        # 4. NotLoggedInError -> HTTP 400 friendly Chinese error
        with mock.patch("src.subscriptions.fetch_channel_posts", side_effect=NotLoggedInError("尚未登录 Telegram")):
            st_nl, nl = self._json("/api/subscriptions/check", method="POST", json_body={})
            self.assertEqual(st_nl, 400)
            self.assertFalse(nl["ok"])
            self.assertTrue(nl["not_logged_in"])
            self.assertIn("登录", nl["error"])

        # 5. Remove subscription
        st_rm, rm = self._json(
            "/api/subscriptions/remove",
            method="POST",
            json_body={"chat": "manga_weekly"},
        )
        self.assertEqual(st_rm, 200)
        self.assertTrue(rm["ok"])
        self.assertTrue(rm["removed"])
        self.assertEqual(rm["subscriptions"], [])

    def test_epub_chapter_reader_and_chapters_endpoint(self) -> None:
        epub_dir = self.lib_root / "电子小说" / "星海轻小说"
        epub_file = _make_synthetic_epub(epub_dir / "星海轻小说.epub")
        rec = self.library.record_comic(
            title="星海轻小说",
            category="电子小说",
            content_type="novel",
            folder_path=epub_dir,
        )
        self.assertTrue(epub_file.is_file())

        # /files exposes readable_text=True and epub_chapters_url for .epub
        st_f, f_data = self._json(f"/api/library/comics/{rec.id}/files")
        self.assertEqual(st_f, 200)
        self.assertEqual(len(f_data["files"]), 1)
        self.assertTrue(f_data["files"][0]["readable_text"])
        self.assertIn(f"/api/library/comics/{rec.id}/epub/0/chapters", f_data["files"][0]["epub_chapters_url"])

        # /epub/0/chapters returns TOC & metadata
        st_ch, ch_data = self._json(f"/api/library/comics/{rec.id}/epub/0/chapters")
        self.assertEqual(st_ch, 200)
        self.assertTrue(ch_data["ok"])
        self.assertEqual(len(ch_data["chapters"]), 3)
        self.assertEqual(ch_data["chapters"][1]["title"], "第二章 星门")

        # /novel/0?chapter=1 reads Chapter 2 seamlessly
        st_n1, n1 = self._json(f"/api/library/comics/{rec.id}/novel/0?chapter=1")
        self.assertEqual(st_n1, 200)
        self.assertTrue(n1["ok"])
        self.assertEqual(n1["format"], "epub")
        self.assertEqual(n1["chapter_index"], 1)
        self.assertEqual(n1["chapter_title"], "第二章 星门")
        self.assertEqual(len(n1["chapters"]), 3)
        self.assertIn("星门在前方展开", n1["text"])
        self.assertIn("?download=1", n1["download_url"])

        # Out-of-range chapter -> 404, non-integer chapter -> 400
        st_oob, _ = self._json(f"/api/library/comics/{rec.id}/novel/0?chapter=99")
        self.assertEqual(st_oob, 404)
        st_bad, _ = self._json(f"/api/library/comics/{rec.id}/novel/0?chapter=xyz")
        self.assertEqual(st_bad, 400)

        # EPUB cover thumbnail is served via /thumb
        st_t, hdrs_t, raw_t = self._req(f"/api/library/comics/{rec.id}/thumb")
        self.assertEqual(st_t, 200)
        self.assertEqual(hdrs_t.get("content-type"), "image/jpeg")
        self.assertTrue(raw_t.startswith(b"\xff\xd8\xff"))

        # /epub/0/chapters on non-EPUB comic -> 404
        by_title = self._scan_and_get_ids()
        folder_cid = by_title["测试韩漫 第一话"]["id"]
        st_none, _ = self._json(f"/api/library/comics/{folder_cid}/epub/0/chapters")
        self.assertEqual(st_none, 404)

    def test_library_cleanup_and_duplicates_endpoints(self) -> None:
        by_title = self._scan_and_get_ids()
        active_cid = by_title["测试韩漫 第一话"]["id"]
        active_thumb = self.library.thumbs_dir / f"{active_cid}.jpg"
        self.assertTrue(active_thumb.is_file())

        # Create stale cache file and orphan thumb
        cache_sub = self.library.cache_dir / "stale_comic"
        cache_sub.mkdir(parents=True, exist_ok=True)
        (cache_sub / "page1.jpg").write_bytes(b"X" * 2048)
        orphan_thumb = self.library.thumbs_dir / "orphan_deleted_id.jpg"
        orphan_thumb.write_bytes(b"Y" * 1024)

        st_cl, cl = self._json("/api/library/cleanup", method="POST", json_body={})
        self.assertEqual(st_cl, 200)
        self.assertTrue(cl["ok"])
        self.assertEqual(cl["removed_cache_files"], 1)
        self.assertEqual(cl["removed_orphan_thumbs"], 1)
        self.assertGreaterEqual(cl["freed_bytes"], 3072)
        self.assertFalse(orphan_thumb.exists())
        self.assertTrue(active_thumb.is_file())

        # Create duplicate comic pair with same normalized title
        dup_dir1 = self.lib_root / "短篇漫画" / "重复漫画测试A"
        dup_dir2 = self.lib_root / "未分类" / "重复漫画测试B"
        dup_dir1.mkdir(parents=True, exist_ok=True)
        dup_dir2.mkdir(parents=True, exist_ok=True)
        (dup_dir1 / "001.jpg").write_bytes(_make_jpeg_bytes((10, 20, 30)))
        (dup_dir1 / "002.jpg").write_bytes(_make_jpeg_bytes((20, 30, 40)))
        (dup_dir2 / "001.jpg").write_bytes(_make_jpeg_bytes((30, 40, 50)))
        r1 = self.library.record_comic(title="【全彩】重复测试作品", category="短篇漫画", folder_path=dup_dir1)
        r2 = self.library.record_comic(title="重复测试作品", category="未分类", folder_path=dup_dir2)

        st_dup, dup_res = self._json("/api/library/duplicates")
        self.assertEqual(st_dup, 200)
        self.assertTrue(dup_res["ok"])
        self.assertGreaterEqual(dup_res["group_count"], 1)
        matched = [g for g in dup_res["groups"] if any(it["id"] == r1.id for it in g["items"])]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["recommended_keep_id"], r1.id)
        self.assertEqual({it["id"] for it in matched[0]["items"]}, {r1.id, r2.id})

    def test_trial_endpoints_and_loopback_guards(self) -> None:
        from src import server as srv_mod

        calls: List[Tuple[str, Any]] = []
        state: Dict[str, Any] = {
            "trial_ids": [],
            "trial_bytes": 0,
            "live_url": "https://telegra.ph/Trial-Comic-Demo-01",
        }

        fake_trial = types.ModuleType("src.trial")
        fake_trial.TRIAL_TAG = "试用示例"  # type: ignore[attr-defined]
        fake_trial.LIVE_TRIAL_TELEGRAPH_URL = state["live_url"]  # type: ignore[attr-defined]

        def _count_trial_items(lib: ComicLibrary) -> Dict[str, Any]:
            self.assertIs(lib, self.library)
            return {
                "trial_count": len(state["trial_ids"]),
                "trial_ids": list(state["trial_ids"]),
                "trial_bytes": int(state["trial_bytes"]),
                "live_url": state["live_url"],
            }

        def _run_diagnostics(project_root: Path, cfg_store: Any, lib: ComicLibrary) -> Dict[str, Any]:
            calls.append(("diagnostics", (project_root, cfg_store, lib)))
            return {
                "overall": "needs_login",
                "summary": "代理与磁盘正常，未登录 Telegram（可免登录试用）",
                "checks": [
                    {
                        "id": "proxy",
                        "label": "代理连通性",
                        "status": "ok",
                        "detail": "http://127.0.0.1:7897 正常",
                        "latency_ms": 38,
                        "action": None,
                    },
                    {
                        "id": "telegram_login",
                        "label": "Telegram 登录状态",
                        "status": "warn",
                        "detail": "尚未登录 tdl，可先免登录试用或扫码登录",
                        "latency_ms": None,
                        "action": "login_qr",
                    },
                    {
                        "id": "desktop_shortcut",
                        "label": "桌面快捷方式",
                        "status": "warn",
                        "detail": "尚未创建桌面快捷方式",
                        "latency_ms": None,
                        "action": "create_shortcut",
                    },
                ],
            }

        def _seed_trial_library(lib: ComicLibrary, make_cbz: bool = True, make_pdf: bool = True) -> Dict[str, Any]:
            calls.append(("seed", (lib, make_cbz, make_pdf)))
            state["trial_ids"] = ["trial_comic_1", "trial_webtoon_2", "trial_anime_3", "trial_novel_4"]
            state["trial_bytes"] = 4_200_000
            return {
                "ok": True,
                "created": 4,
                "existing": 0,
                "total_trial": 4,
                "comics": [{"id": cid, "tags": ["试用示例"]} for cid in state["trial_ids"]],
            }

        def _start_live_trial(job_mgr: Any, mode: str = "full", proxy: str = "") -> Dict[str, Any]:
            calls.append(("live", (job_mgr, mode, proxy)))
            return {
                "ok": True,
                "mode": mode,
                "url": state["live_url"],
                "job": {
                    "id": f"job_trial_{mode}",
                    "url": state["live_url"],
                    "status": "queued",
                },
                "message": "已启动实网试跑" if mode == "full" else "已启动自动停止限额演示（上限 2 张）",
            }

        def _cleanup_trial_items(lib: ComicLibrary, job_mgr: Any = None) -> Dict[str, Any]:
            calls.append(("cleanup", (lib, job_mgr)))
            removed = len(state["trial_ids"])
            freed = int(state["trial_bytes"])
            state["trial_ids"] = []
            state["trial_bytes"] = 0
            return {
                "ok": True,
                "removed_comics": removed,
                "freed_bytes": freed,
                "cache_cleaned": {"removed_cache_files": 1, "removed_orphan_thumbs": 2, "freed_bytes": 1024},
            }

        fake_trial.count_trial_items = _count_trial_items  # type: ignore[attr-defined]
        fake_trial.run_diagnostics = _run_diagnostics  # type: ignore[attr-defined]
        fake_trial.seed_trial_library = _seed_trial_library  # type: ignore[attr-defined]
        fake_trial.start_live_trial_download = _start_live_trial  # type: ignore[attr-defined]
        fake_trial.cleanup_trial_items = _cleanup_trial_items  # type: ignore[attr-defined]

        self.config_store.update({"proxy": "http://127.0.0.1:7897"})

        with mock.patch.object(srv_mod, "trial", fake_trial):
            # 1. Initial GET /api/trial/status & GET /api/status["trial_count"]
            st0, ts0 = self._json("/api/trial/status")
            self.assertEqual(st0, 200)
            self.assertEqual(ts0["trial_count"], 0)
            self.assertEqual(ts0["trial_ids"], [])
            self.assertEqual(ts0["trial_bytes"], 0)
            self.assertEqual(ts0["live_url"], state["live_url"])

            st_s0, s0 = self._json("/api/status")
            self.assertEqual(st_s0, 200)
            self.assertEqual(s0["trial_count"], 0)

            # 2. POST /api/trial/diagnostics
            st_d, diag = self._json("/api/trial/diagnostics", method="POST", json_body={})
            self.assertEqual(st_d, 200)
            self.assertTrue(diag["ok"])
            self.assertEqual(diag["overall"], "needs_login")
            self.assertEqual(len(diag["checks"]), 3)
            self.assertEqual(calls[-1], ("diagnostics", (self.project_root, self.config_store, self.library)))

            # 3. POST /api/trial/seed (forwards make_cbz / make_pdf & updates trial_count)
            st_seed, seeded = self._json(
                "/api/trial/seed",
                method="POST",
                json_body={"make_cbz": True, "make_pdf": False},
            )
            self.assertEqual(st_seed, 200)
            self.assertTrue(seeded["ok"])
            self.assertEqual(seeded["created"], 4)
            self.assertEqual(seeded["total_trial"], 4)
            self.assertEqual(calls[-1], ("seed", (self.library, True, False)))

            _, ts1 = self._json("/api/trial/status")
            self.assertEqual(ts1["trial_count"], 4)
            self.assertEqual(len(ts1["trial_ids"]), 4)
            self.assertEqual(ts1["trial_bytes"], 4_200_000)

            _, s1 = self._json("/api/status")
            self.assertEqual(s1["trial_count"], 4)
            _, sum1 = self._json("/api/library/summary")
            self.assertEqual(sum1["trial_count"], 4)

            # 4. POST /api/trial/live-download for full, quota_demo, and invalid mode
            st_lf, lf = self._json("/api/trial/live-download", method="POST", json_body={"mode": "full"})
            self.assertEqual(st_lf, 200)
            self.assertTrue(lf["ok"])
            self.assertEqual(lf["mode"], "full")
            self.assertEqual(lf["job"]["id"], "job_trial_full")
            self.assertEqual(calls[-1], ("live", (self.job_manager, "full", "http://127.0.0.1:7897")))

            st_lq, lq = self._json("/api/trial/live-download", method="POST", json_body={"mode": "quota_demo"})
            self.assertEqual(st_lq, 200)
            self.assertTrue(lq["ok"])
            self.assertEqual(lq["mode"], "quota_demo")
            self.assertEqual(lq["job"]["id"], "job_trial_quota_demo")
            self.assertEqual(calls[-1], ("live", (self.job_manager, "quota_demo", "http://127.0.0.1:7897")))

            st_bad, bad = self._json("/api/trial/live-download", method="POST", json_body={"mode": "invalid_mode"})
            self.assertEqual(st_bad, 400)
            self.assertFalse(bad["ok"])

            # 5. POST /api/trial/cleanup
            st_cl, cl = self._json("/api/trial/cleanup", method="POST", json_body={})
            self.assertEqual(st_cl, 200)
            self.assertTrue(cl["ok"])
            self.assertEqual(cl["removed_comics"], 4)
            self.assertEqual(cl["freed_bytes"], 4_200_000)
            self.assertEqual(calls[-1], ("cleanup", (self.library, self.job_manager)))

            _, ts2 = self._json("/api/trial/status")
            self.assertEqual(ts2["trial_count"], 0)
            _, s2 = self._json("/api/status")
            self.assertEqual(s2["trial_count"], 0)

            # 6. Non-loopback LAN client and cross-origin requests get 403 on all 4 POST /api/trial/* routes
            calls_before_guard = len(calls)
            trial_post_routes = (
                "/api/trial/diagnostics",
                "/api/trial/seed",
                "/api/trial/live-download",
                "/api/trial/cleanup",
            )
            with mock.patch.object(self.server.RequestHandlerClass, "_is_loopback_client", return_value=False):
                for route in trial_post_routes:
                    self._assert_post_forbidden(route)
            for route in trial_post_routes:
                self._assert_post_forbidden(route, Origin="https://evil.example")
            self.assertEqual(len(calls), calls_before_guard)


class TestFallbackWithoutWave2JobManager(unittest.TestCase):
    """Ensure server.py works cleanly even if JobManager lacks get_library() / retry_job()."""

    def test_minimal_job_manager_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tg_webui_fb_") as tmp:
            lib_root = Path(tmp) / "lib"
            lib_root.mkdir(parents=True, exist_ok=True)
            cfg = _FakeConfigStore(lib_root)
            project_root = Path(__file__).resolve().parent.parent

            class _LegacyManager:
                def __init__(self) -> None:
                    self._jobs = [
                        {
                            "id": "old_1",
                            "url": "https://t.me/legacy_chan/55",
                            "chat": "legacy_chan",
                            "post_id": 55,
                            "engine": "tdl",
                            "status": "error",
                        }
                    ]
                    self.enqueued: List[Tuple[str, Dict[str, Any]]] = []

                def list_jobs(self) -> List[Dict[str, Any]]:
                    return list(self._jobs)

                def enqueue(self, link: Any, overrides: Optional[Dict[str, Any]] = None) -> _FakeJob:
                    self.enqueued.append((link.canonical_url, dict(overrides or {})))
                    return _FakeJob(
                        id="retried_1",
                        url=link.canonical_url,
                        chat=link.chat,
                        post_id=link.post_id,
                        engine=str((overrides or {}).get("engine") or "tdl"),
                        status="queued",
                    )

                def cancel_job(self, job_id: str) -> bool:
                    return True

                def clear_finished(self) -> int:
                    return 0

            mgr = _LegacyManager()
            server = ThreadingHTTPServer(
                ("127.0.0.1", 0),
                make_handler(project_root, cfg, mgr),  # type: ignore[arg-type]
            )
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                # Library summary should auto-create ComicLibrary from config_store["output_dir"]
                with urllib.request.urlopen(base + "/api/library/summary", timeout=10) as r:
                    summary = json.loads(r.read().decode("utf-8"))
                self.assertEqual(summary["total_comics"], 0)
                self.assertTrue((lib_root / "_library.db").is_file())

                # Retry should fall back to extract_links_from_text + enqueue
                req = urllib.request.Request(
                    base + "/api/jobs/old_1/retry",
                    data=json.dumps({"engine_override": "telethon", "force_redownload": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    ret = json.loads(r.read().decode("utf-8"))
                self.assertTrue(ret["ok"])
                self.assertEqual(ret["job"]["engine"], "telethon")
                self.assertEqual(len(mgr.enqueued), 1)
                self.assertEqual(mgr.enqueued[0][0], "https://t.me/legacy_chan/55")

                # Clipboard GET endpoint falls back gracefully when JobManager has no watcher
                with urllib.request.urlopen(base + "/api/clipboard", timeout=10) as r:
                    clip = json.loads(r.read().decode("utf-8"))
                self.assertFalse(clip["enabled"])
                self.assertEqual(clip["captured_count"], 0)
            finally:
                server.shutdown()
                server.server_close()
                t.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
