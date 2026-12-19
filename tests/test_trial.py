from __future__ import annotations

import shutil
import socket
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Dict, List, Tuple
from unittest import mock

from PIL import Image

from src.jobs import ConfigStore, JobManager
from src.library import ComicLibrary
from src.packager import ComicMetadata, organize_and_package
from src.parser import ParsedLink
from src.tdl_engine import DownloadOptions, TdlError
from src.trial import (
    LIVE_TRIAL_TELEGRAPH_URL,
    TRIAL_CHAT,
    TRIAL_TAG,
    build_playable_demo_mp4,
    cleanup_trial_items,
    count_trial_items,
    is_trial_record,
    run_diagnostics,
    seed_trial_library,
    start_live_trial_download,
)


def _iter_mp4_boxes(data: bytes, start: int = 0, end: int = -1) -> List[Tuple[str, int, int, int]]:
    """Parse ISO BMFF boxes in `[start, end)` returning `(fourcc, box_start, payload_start, box_end)`."""
    if end < 0:
        end = len(data)
    boxes: List[Tuple[str, int, int, int]] = []
    pos = start
    while pos + 8 <= end:
        size, btype = struct.unpack(">I4s", data[pos : pos + 8])
        header_len = 8
        if size == 1:
            size = struct.unpack(">Q", data[pos + 8 : pos + 16])[0]
            header_len = 16
        elif size == 0:
            size = end - pos
        if size < header_len or pos + size > end:
            raise AssertionError(f"Malformed MP4 box {btype!r} at offset {pos}: size={size}, end={end}")
        boxes.append((btype.decode("latin-1"), pos, pos + header_len, pos + size))
        pos += size
    if pos != end:
        raise AssertionError(f"Trailing unparsed bytes in MP4 container: pos={pos}, end={end}")
    return boxes


def _find_box(data: bytes, path: Tuple[str, ...]) -> Tuple[int, int, int]:
    """Traverse a nested ISO BMFF box path like `('moov', 'trak', 'mdia', 'minf', 'stbl', 'stsz')`."""
    cur_start, cur_end = 0, len(data)
    found: Tuple[int, int, int] = (0, 0, 0)
    for idx, target in enumerate(path):
        boxes = _iter_mp4_boxes(data, cur_start, cur_end)
        match = next((b for b in boxes if b[0] == target), None)
        if match is None:
            raise AssertionError(f"Missing MP4 box {target!r} along path {path}")
        _name, b_start, p_start, b_end = match
        found = (b_start, p_start, b_end)
        if idx < len(path) - 1:
            # Step into container boxes (handling stsd FullBox + entry_count and avc1 78-byte sample entry header)
            if target == "stsd":
                cur_start, cur_end = p_start + 8, b_end
            elif target == "avc1":
                cur_start, cur_end = p_start + 78, b_end
            else:
                cur_start, cur_end = p_start, b_end
    return found


class TestPlayableDemoMp4(unittest.TestCase):
    def test_build_playable_demo_mp4_structure_and_avcc_nalus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mp4_a = Path(tmp) / "ep01.mp4"
            mp4_b = Path(tmp) / "ep02.mp4"

            out_a = build_playable_demo_mp4(mp4_a, width=160, height=96, fps=10, duration_sec=3.0, seed=0)
            out_b = build_playable_demo_mp4(mp4_b, width=160, height=96, fps=10, duration_sec=3.0, seed=1)

            self.assertEqual(out_a, mp4_a)
            self.assertTrue(mp4_a.is_file())
            raw = mp4_a.read_bytes()
            self.assertGreater(len(raw), 100_000)
            self.assertNotEqual(raw, out_b.read_bytes())

            # Top-level faststart boxes: ftyp -> moov -> mdat
            top_boxes = _iter_mp4_boxes(raw)
            self.assertEqual([b[0] for b in top_boxes], ["ftyp", "moov", "mdat"])

            ftyp_start, ftyp_pay, ftyp_end = top_boxes[0][1:]
            self.assertEqual(raw[ftyp_pay : ftyp_pay + 4], b"isom")
            self.assertIn(b"avc1", raw[ftyp_pay + 8 : ftyp_end])

            # Verify mvhd, tkhd, mdhd, hdlr exist cleanly
            _find_box(raw, ("moov", "mvhd"))
            _find_box(raw, ("moov", "trak", "tkhd"))
            _, mdhd_pay, _ = _find_box(raw, ("moov", "trak", "mdia", "mdhd"))
            _ver_flags, _c, _m, timescale, duration = struct.unpack(">IIIII", raw[mdhd_pay : mdhd_pay + 20])
            self.assertEqual(timescale, 10_000)
            self.assertAlmostEqual(duration / timescale, 3.0, places=4)

            # Verify avcC decoder configuration record (Constrained Baseline profile_idc=66, SPS & PPS)
            _, avcc_pay, avcc_end = _find_box(
                raw, ("moov", "trak", "mdia", "minf", "stbl", "stsd", "avc1", "avcC")
            )
            avcc = raw[avcc_pay:avcc_end]
            self.assertEqual(avcc[0], 1)       # configurationVersion
            self.assertEqual(avcc[1], 0x42)    # profile_idc == 66 (Baseline)
            self.assertEqual(avcc[2] & 0xC0, 0xC0)  # constrained baseline flags
            self.assertEqual(avcc[4] & 0x03, 3)     # 4-byte AVCC NALU length prefix
            num_sps = avcc[5] & 0x1F
            self.assertEqual(num_sps, 1)
            sps_len = struct.unpack(">H", avcc[6:8])[0]
            sps_nal = avcc[8 : 8 + sps_len]
            self.assertEqual(sps_nal[0] & 0x1F, 7)  # SPS NALU type 7
            self.assertEqual(sps_nal[1], 66)        # profile_idc=66

            pps_off = 8 + sps_len
            self.assertEqual(avcc[pps_off], 1)      # numOfPictureParameterSets
            pps_len = struct.unpack(">H", avcc[pps_off + 1 : pps_off + 3])[0]
            pps_nal = avcc[pps_off + 3 : pps_off + 3 + pps_len]
            self.assertEqual(pps_nal[0] & 0x1F, 8)  # PPS NALU type 8

            # Verify stsz sample count == 30 and sizes match mdat AVCC samples
            _, stsz_pay, stsz_end = _find_box(raw, ("moov", "trak", "mdia", "minf", "stbl", "stsz"))
            _vf, fixed_size, sample_count = struct.unpack(">III", raw[stsz_pay : stsz_pay + 12])
            self.assertEqual(fixed_size, 0)
            self.assertEqual(sample_count, 30)
            sample_sizes = list(struct.unpack(f">{sample_count}I", raw[stsz_pay + 12 : stsz_end]))

            # Verify stss lists all 30 IDR sync samples
            _, stss_pay, stss_end = _find_box(raw, ("moov", "trak", "mdia", "minf", "stbl", "stss"))
            _vf, sync_count = struct.unpack(">II", raw[stss_pay : stss_pay + 8])
            self.assertEqual(sync_count, 30)
            sync_nums = list(struct.unpack(f">{sync_count}I", raw[stss_pay + 8 : stss_end]))
            self.assertEqual(sync_nums, list(range(1, 31)))

            # Verify stco points directly to mdat payload and walk all 30 AVCC IDR samples
            _, stco_pay, _ = _find_box(raw, ("moov", "trak", "mdia", "minf", "stbl", "stco"))
            _vf, chunk_count, chunk_offset = struct.unpack(">III", raw[stco_pay : stco_pay + 12])
            self.assertEqual(chunk_count, 1)

            mdat_start, mdat_pay, mdat_end = top_boxes[2][1:]
            self.assertEqual(chunk_offset, mdat_pay)
            self.assertEqual(sum(sample_sizes), mdat_end - mdat_pay)

            cursor = chunk_offset
            seen_frames = set()
            for sz in sample_sizes:
                nal_len = struct.unpack(">I", raw[cursor : cursor + 4])[0]
                self.assertEqual(nal_len + 4, sz)
                nal_hdr = raw[cursor + 4]
                self.assertEqual(nal_hdr & 0x1F, 5)  # IDR slice NALU type 5
                seen_frames.add(raw[cursor + 4 : cursor + sz])
                cursor += sz
            self.assertEqual(cursor, mdat_end)
            self.assertGreater(len(seen_frames), 10)  # Truly animated multi-frame stream

    def test_build_playable_demo_mp4_rounds_dimensions_to_macroblock_multiple(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = build_playable_demo_mp4(Path(tmp) / "odd.mp4", width=150, height=90, fps=5, duration_sec=1.0)
            raw = out.read_bytes()
            _, avc1_pay, _ = _find_box(raw, ("moov", "trak", "mdia", "minf", "stbl", "stsd", "avc1"))
            w, h = struct.unpack(">HH", raw[avc1_pay + 24 : avc1_pay + 28])
            self.assertEqual((w, h), (160, 96))


class TestSeedAndCleanupTrialLibrary(unittest.TestCase):
    def _create_real_user_comic(self, lib: ComicLibrary) -> Tuple[str, Path, Path]:
        with tempfile.TemporaryDirectory() as raw_tmp:
            raw_dir = Path(raw_tmp) / "pages"
            raw_dir.mkdir(parents=True, exist_ok=True)
            for idx in range(1, 3):
                im = Image.new("RGB", (320, 440), (40 * idx, 120, 200))
                im.save(str(raw_dir / f"{idx}_p.jpg"), "JPEG")
                im.close()
            pkg = organize_and_package(
                output_root=lib.library_root / "短篇漫画",
                title="用户真实收藏漫画",
                post_id=55555,
                comment_raw_dir=raw_dir,
                make_cbz=True,
                make_pdf=False,
                keep_folder=True,
                metadata=ComicMetadata(title="用户真实收藏漫画", genre="短篇漫画"),
            )
        rec = lib.record_comic(
            title="用户真实收藏漫画",
            category="短篇漫画",
            chat="real_user_channel",
            post_id=55555,
            source_url="https://t.me/real_user_channel/55555",
            tags=["用户收藏"],
            folder_path=pkg.folder_path,
            cbz_path=pkg.cbz_path,
        )
        assert pkg.folder_path is not None and pkg.cbz_path is not None
        return rec.id, pkg.folder_path, pkg.cbz_path

    def test_seed_idempotency_content_and_safe_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = ComicLibrary(Path(tmp) / "lib")
            real_id, real_folder, real_cbz = self._create_real_user_comic(lib)
            real_rec = lib.get_comic(real_id)
            assert real_rec is not None
            self.assertFalse(is_trial_record(real_rec))

            # First seed creates all 4 works
            res1 = seed_trial_library(lib, make_cbz=True, make_pdf=True)
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["created"], 4)
            self.assertEqual(res1["existing"], 0)
            self.assertEqual(res1["total_trial"], 4)
            self.assertEqual(len(res1["comics"]), 4)

            by_post = {c["post_id"]: c for c in res1["comics"]}
            self.assertEqual(set(by_post.keys()), {900001, 900002, 900003, 900004})

            # 1. 同人本 (1 cover + 6 pages, CBZ + ComicInfo.xml + PDF + thumb)
            comic = by_post[900001]
            self.assertEqual(comic["category"], "同人本")
            self.assertEqual(comic["chat"], TRIAL_CHAT)
            self.assertIn(TRIAL_TAG, comic["tags"])
            self.assertEqual(comic["cover_count"], 1)
            self.assertEqual(comic["page_count"], 6)
            self.assertTrue(comic["has_cbz"])
            self.assertTrue(comic["has_pdf"])
            self.assertTrue(comic["has_thumb"])
            with zipfile.ZipFile(comic["cbz_path"], "r") as zf:
                names = zf.namelist()
                self.assertIn("ComicInfo.xml", names)
                self.assertEqual(len([n for n in names if n.lower().endswith(".jpg")]), 7)
            self.assertTrue(Path(comic["pdf_path"]).read_bytes().startswith(b"%PDF-"))

            # 2. 全彩条漫 (3 tall 800x2000 vertical strips + CBZ + thumb)
            webtoon = by_post[900002]
            self.assertEqual(webtoon["category"], "全彩条漫")
            self.assertEqual(webtoon["series_name"], "霓虹都市夜行")
            self.assertEqual(webtoon["page_count"], 3)
            self.assertTrue(webtoon["has_cbz"])
            self.assertTrue(webtoon["has_thumb"])
            wt_pages = lib.get_comic_pages(webtoon["id"])
            self.assertEqual(len(wt_pages), 3)
            with Image.open(wt_pages[0]) as im:
                self.assertEqual(im.size, (800, 2000))

            # 3. 动漫番剧 (cover + 2 genuine playable MP4 episodes)
            anime = by_post[900003]
            self.assertEqual(anime["category"], "动漫番剧")
            self.assertEqual(anime["series_name"], "时光旅人")
            self.assertEqual(anime["content_type"], "anime")
            self.assertEqual(anime["video_count"], 2)
            self.assertEqual(anime["cover_count"], 1)
            self.assertTrue(anime["has_thumb"])
            anime_files = lib.list_media_files(anime["id"])
            self.assertEqual(
                [f["name"] for f in anime_files],
                ["01_时光旅人_S01E01_1080P.mp4", "02_时光旅人_S01E02_1080P.mp4"],
            )
            ep1_path = lib.get_media_file_path(anime["id"], 0)
            assert ep1_path is not None
            self.assertEqual([b[0] for b in _iter_mp4_boxes(ep1_path.read_bytes())], ["ftyp", "moov", "mdat"])

            # 4. 电子小说 (4-chapter EPUB with embedded PNG cover extracted to _thumbs + UTF-8 TXT)
            novel = by_post[900004]
            self.assertEqual(novel["category"], "电子小说")
            self.assertEqual(novel["content_type"], "novel")
            self.assertEqual(novel["novel_count"], 2)
            self.assertTrue(novel["has_thumb"])
            # Confirm no loose images inside folder (cover came from EPUB embedded PNG!)
            self.assertEqual(lib.get_comic_pages(novel["id"]), [])
            with Image.open(novel["thumb_path"]) as thumb_im:
                self.assertGreater(thumb_im.width, 50)
                self.assertGreater(thumb_im.height, 50)

            epub_info = lib.list_epub_chapters(novel["id"], file_index=0)
            assert epub_info is not None
            self.assertEqual(len(epub_info["chapters"]), 4)
            ch1 = lib.read_epub_chapter(novel["id"], file_index=0, chapter_index=0)
            assert ch1 is not None
            self.assertIn("浮空书塔", ch1["text"])

            txt_extra = lib.read_novel_text(novel["id"], file_index=1)
            assert txt_extra is not None
            self.assertEqual(txt_extra["format"], "text")
            self.assertIn("星夜茶话会", txt_extra["text"])

            # Second seed is 100% idempotent
            res2 = seed_trial_library(lib, make_cbz=True, make_pdf=True)
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["created"], 0)
            self.assertEqual(res2["existing"], 4)
            self.assertEqual(res2["total_trial"], 4)
            self.assertEqual(len(lib.list_comics()), 5)

            # Also add a live-trial record using the UNENCODED UTF-8 Telegraph URL form
            live_dir = lib.library_root / "图集画册" / "纸飞机官方画集演示"
            live_dir.mkdir(parents=True, exist_ok=True)
            img = Image.new("RGB", (200, 200), (100, 180, 240))
            img.save(str(live_dir / "001.jpg"), "JPEG")
            img.close()
            live_rec = lib.record_comic(
                title="纸飞机官方画集演示 第01话",
                category="图集画册",
                chat="telegra.ph",
                post_id=777777,
                source_url="https://telegra.ph/纸飞机官方画集演示-第01话-12-18",
                folder_path=live_dir,
            )
            self.assertTrue(is_trial_record(live_rec))

            counts = count_trial_items(lib)
            self.assertEqual(counts["trial_count"], 5)
            self.assertGreater(counts["trial_bytes"], 0)
            self.assertEqual(counts["live_url"], LIVE_TRIAL_TELEGRAPH_URL)

            # Cleanup deletes ONLY the 5 trial records & their files, leaving real comic 100% untouched!
            fake_jm = mock.MagicMock()
            cleaned = cleanup_trial_items(lib, job_manager=fake_jm)
            self.assertTrue(cleaned["ok"])
            self.assertEqual(cleaned["removed_comics"], 5)
            self.assertGreater(cleaned["freed_bytes"], 0)
            self.assertIsInstance(cleaned["cache_cleaned"], dict)
            fake_jm.reset_session_quota.assert_called_once()

            self.assertEqual(count_trial_items(lib)["trial_count"], 0)
            remaining = lib.list_comics()
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0].id, real_id)
            self.assertTrue(real_folder.is_dir())
            self.assertTrue(real_cbz.is_file())
            self.assertTrue(Path(remaining[0].thumb_path or "").is_file())

    def test_is_trial_record_distinguishes_other_telegraph_urls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = ComicLibrary(Path(tmp) / "lib")
            other_rec = lib.record_comic(
                title="其他画集",
                category="图集画册",
                chat="telegra.ph",
                post_id=123456,
                source_url="https://telegra.ph/Some-Other-Gallery-01-01",
            )
            self.assertFalse(is_trial_record(other_rec))

            encoded_rec = lib.record_comic(
                title="官方演示编码URL",
                category="图集画册",
                chat="",
                post_id=None,
                source_url=LIVE_TRIAL_TELEGRAPH_URL,
            )
            self.assertTrue(is_trial_record(encoded_rec))


class TestStartLiveTrialDownload(unittest.TestCase):
    def test_live_trial_full_and_quota_demo_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            root.mkdir(parents=True, exist_ok=True)
            lib = ComicLibrary(Path(tmp) / "lib")
            cfg_store = ConfigStore(root)
            cfg_store.update({"output_dir": str(lib.library_root), "proxy": "http://127.0.0.1:7897"})

            captured: List[Tuple[ParsedLink, DownloadOptions]] = []

            with mock.patch.object(JobManager, "_worker_loop", return_value=None):
                jm = JobManager(root, cfg_store, library=lib)

                # Intercept queue puts by peeking directly after enqueue
                res_full = start_live_trial_download(jm, mode="full", proxy="http://127.0.0.1:7897")
                self.assertTrue(res_full["ok"])
                self.assertEqual(res_full["mode"], "full")
                self.assertEqual(res_full["url"], LIVE_TRIAL_TELEGRAPH_URL)
                self.assertEqual(res_full["job"]["source_kind"], "telegraph")
                self.assertTrue(res_full["message"])

                _jid1, link1, opts1 = jm._queue.get_nowait()
                captured.append((link1, opts1))
                self.assertTrue(link1.is_telegraph)
                self.assertEqual(link1.canonical_url, LIVE_TRIAL_TELEGRAPH_URL)
                self.assertTrue(opts1.make_cbz)
                self.assertTrue(opts1.make_pdf)
                self.assertTrue(opts1.keep_folder)
                self.assertTrue(opts1.force_redownload)
                self.assertEqual(opts1.max_download_files, 0)
                self.assertEqual(opts1.proxy, "http://127.0.0.1:7897")

                # Seed dirty session quota to verify quota_demo resets it cleanly
                jm._session_files = 99
                jm._quota_triggered = True
                res_quota = start_live_trial_download(jm, mode="quota_demo")
                self.assertTrue(res_quota["ok"])
                self.assertEqual(res_quota["mode"], "quota_demo")
                self.assertEqual(res_quota["url"], LIVE_TRIAL_TELEGRAPH_URL)
                self.assertEqual(jm.get_quota_status()["session_files"], 0)
                self.assertFalse(jm.get_quota_status()["quota_triggered"])

                _jid2, link2, opts2 = jm._queue.get_nowait()
                self.assertEqual(link2.canonical_url, LIVE_TRIAL_TELEGRAPH_URL)
                self.assertEqual(opts2.max_download_files, 2)
                self.assertEqual(opts2.quota_scope, "session")
                self.assertEqual(opts2.quota_action, "stop_all")
                self.assertTrue(opts2.make_cbz)
                self.assertFalse(opts2.make_pdf)
                self.assertTrue(opts2.force_redownload)

                with self.assertRaises(ValueError):
                    start_live_trial_download(jm, mode="invalid_mode")


class TestRunDiagnostics(unittest.TestCase):
    def test_diagnostics_needs_login_ready_and_attention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            root.mkdir(parents=True, exist_ok=True)
            fake_desktop = Path(tmp) / "desktop"
            fake_desktop.mkdir(parents=True, exist_ok=True)
            lib = ComicLibrary(Path(tmp) / "lib")
            cfg = ConfigStore(root)

            # Bind a local ephemeral TCP listener to simulate a healthy local proxy with 0 external calls
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(5)
            proxy_port = srv.getsockname()[1]
            cfg.update({"output_dir": str(lib.library_root), "proxy": f"http://127.0.0.1:{proxy_port}"})

            fake_tdl = root / "bin" / "tdl.exe"
            fake_tdl.parent.mkdir(parents=True, exist_ok=True)
            fake_tdl.write_bytes(b"stub")

            fake_proc = mock.MagicMock(returncode=0, stdout="Version: 0.20.0\n", stderr="")

            try:
                # 1. All core healthy, not logged in, no shortcut -> overall == "needs_login"
                with mock.patch("src.trial.find_tdl_binary", return_value=fake_tdl), \
                     mock.patch("src.trial.subprocess.run", return_value=fake_proc), \
                     mock.patch("src.trial.tdl_login_state", return_value="logged_out"), \
                     mock.patch("src.trial.is_telethon_logged_in", return_value=False), \
                     mock.patch("src.trial.get_windows_desktop_dir", return_value=fake_desktop), \
                     mock.patch("src.trial.importlib.util.find_spec", return_value=object()):
                    diag = run_diagnostics(root, cfg, lib)

                self.assertEqual(diag["overall"], "needs_login")
                self.assertTrue(diag["summary"])
                checks: Dict[str, dict] = {c["id"]: c for c in diag["checks"]}
                self.assertEqual(
                    [c["id"] for c in diag["checks"]],
                    ["proxy", "tdl", "storage", "packages", "login", "shortcut"],
                )
                for chk in diag["checks"]:
                    self.assertEqual(set(chk.keys()), {"id", "label", "status", "detail", "latency_ms", "action"})
                self.assertEqual(checks["proxy"]["status"], "ok")
                self.assertEqual(checks["tdl"]["status"], "ok")
                self.assertIn("0.20.0", checks["tdl"]["detail"])
                self.assertEqual(checks["storage"]["status"], "ok")
                self.assertEqual(checks["packages"]["status"], "ok")
                self.assertEqual(checks["login"]["status"], "warn")
                self.assertEqual(checks["login"]["action"], "login")
                self.assertEqual(checks["shortcut"]["status"], "warn")
                self.assertEqual(checks["shortcut"]["action"], "shortcut")
                # Confirm zero leftover diagnostic probe files inside library_root
                self.assertEqual(list(lib.library_root.glob(".diag_probe_*")), [])

                # 2. Logged in + desktop shortcut present -> overall == "ready"
                (fake_desktop / "纸飞机资源一键下载器.lnk").write_bytes(b"lnk")
                with mock.patch("src.trial.find_tdl_binary", return_value=fake_tdl), \
                     mock.patch("src.trial.subprocess.run", return_value=fake_proc), \
                     mock.patch("src.trial.tdl_login_state", return_value="logged_in"), \
                     mock.patch("src.trial.is_telethon_logged_in", return_value=False), \
                     mock.patch("src.trial.get_windows_desktop_dir", return_value=fake_desktop), \
                     mock.patch("src.trial.importlib.util.find_spec", return_value=object()):
                    diag_ready = run_diagnostics(root, cfg, lib)

                self.assertEqual(diag_ready["overall"], "ready")
                ready_checks = {c["id"]: c for c in diag_ready["checks"]}
                self.assertEqual(ready_checks["login"]["status"], "ok")
                self.assertIsNone(ready_checks["login"]["action"])
                self.assertEqual(ready_checks["shortcut"]["status"], "ok")

                # 3. Missing tdl binary -> overall == "attention"
                with mock.patch("src.trial.find_tdl_binary", side_effect=TdlError("未找到 tdl.exe")), \
                     mock.patch("src.trial.tdl_login_state", return_value="logged_in"), \
                     mock.patch("src.trial.is_telethon_logged_in", return_value=False), \
                     mock.patch("src.trial.get_windows_desktop_dir", return_value=fake_desktop), \
                     mock.patch("src.trial.importlib.util.find_spec", return_value=object()):
                    diag_err = run_diagnostics(root, cfg, lib)

                self.assertEqual(diag_err["overall"], "attention")
                err_checks = {c["id"]: c for c in diag_err["checks"]}
                self.assertEqual(err_checks["tdl"]["status"], "error")
            finally:
                srv.close()


if __name__ == "__main__":
    unittest.main()
