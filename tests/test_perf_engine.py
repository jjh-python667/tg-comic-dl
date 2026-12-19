from __future__ import annotations

import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from PIL import Image

from src import jobs as jobs_mod
from src import tdl_engine, telegraph, telethon_engine
from src.jobs import ConfigStore, JobManager, JobState, _parse_job_url
from src.parser import CoverInfo, ParsedLink, parse_any_link
from src.tdl_engine import (
    LARGE_MEDIA_SIZE_THRESHOLD,
    DownloadOptions,
    SpeedEtaTracker,
    _partition_download_batches,
    download_comic_with_tdl,
)


def _make_jpeg_bytes(seed: int, size: Tuple[int, int] = (48, 64)) -> bytes:
    im = Image.new("RGB", size, ((seed * 37) % 256, (seed * 73) % 256, (seed * 109) % 256))
    im.putpixel((seed % size[0], (seed // size[0]) % size[1]), (255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _write_unique_jpeg(path: Path, seed: int, size: Tuple[int, int] = (48, 64)) -> int:
    data = _make_jpeg_bytes(seed, size=size)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return len(data)


def _make_fake_project(tmp_root: Path) -> Path:
    proj = tmp_root / "proj"
    (proj / "bin").mkdir(parents=True, exist_ok=True)
    (proj / "bin" / "tdl.exe").write_bytes(b"fake-tdl")
    return proj


def _make_saved_link(msg_id: int) -> ParsedLink:
    link = _parse_job_url(f"tg://saved/{msg_id}")
    assert link is not None
    return link


class TestSpeedEtaTelemetry(unittest.TestCase):
    def test_sliding_window_speed_eta_and_idle_decay(self) -> None:
        clock_now = [0.0]
        tracker = SpeedEtaTracker(
            window_seconds=5.0,
            idle_decay_seconds=5.0,
            expected_total_bytes=10_000_000,
            clock=lambda: clock_now[0],
        )

        # Initial sample & zero-dt sample must never divide by zero
        spd0, eta0, b0 = tracker.update(0, 0)
        self.assertEqual((spd0, eta0, b0), (0.0, None, 0))
        spd0b, eta0b, b0b = tracker.update(0, 0)
        self.assertEqual((spd0b, eta0b, b0b), (0.0, None, 0))

        # Steady 1 MB/s over 6 seconds -> sliding window holds last 5s accurately
        for sec in range(1, 7):
            clock_now[0] = float(sec)
            spd, eta, cur_b = tracker.update(sec * 1_000_000, sec)
            self.assertAlmostEqual(spd, 1_000_000.0, delta=1.0)
            self.assertEqual(cur_b, sec * 1_000_000)
            self.assertEqual(eta, 10 - sec)

        # Idle decay: no new bytes over t=7..10 -> speed smoothly decreases
        prev_spd = 1_000_000.0
        for sec in (7.0, 8.0, 9.0, 10.0):
            clock_now[0] = sec
            spd, eta, cur_b = tracker.update(6_000_000, 6)
            self.assertLess(spd, prev_spd)
            self.assertGreater(spd, 0.0)
            self.assertIsNotNone(eta)
            self.assertEqual(cur_b, 6_000_000)
            prev_spd = spd

        # At t=11.0 (idle == 5.0s >= window_seconds), speed cleanly decays to 0.0 and ETA to None
        clock_now[0] = 11.0
        spd_idle, eta_idle, cur_idle = tracker.update(6_000_000, 6)
        self.assertEqual(spd_idle, 0.0)
        self.assertIsNone(eta_idle)
        self.assertEqual(cur_idle, 6_000_000)

        # Dip in raw bytes (e.g. .tmp file unlinked) never produces negative speed
        clock_now[0] = 12.0
        spd_dip, eta_dip, cur_dip = tracker.update(5_500_000, 6)
        self.assertEqual(spd_dip, 0.0)
        self.assertIsNone(eta_dip)
        self.assertEqual(cur_dip, 5_500_000)

    def test_item_average_eta_estimation_without_known_total_bytes(self) -> None:
        clock_now = [0.0]
        tracker = SpeedEtaTracker(
            window_seconds=5.0,
            expected_total_bytes=None,
            expected_total_items=10,
            clock=lambda: clock_now[0],
        )
        tracker.update(0, 0)
        clock_now[0] = 2.0
        # 2 of 10 items completed totaling 200 KB in 2s -> 100 KB/s, ~800 KB left -> ETA 8s
        spd, eta, cur_b = tracker.update(200_000, 2)
        self.assertAlmostEqual(spd, 100_000.0, delta=1.0)
        self.assertEqual(eta, 8)
        self.assertEqual(cur_b, 200_000)

        # When all 10 items finish, ETA is 0
        clock_now[0] = 4.0
        spd2, eta2, _ = tracker.update(400_000, 10)
        self.assertGreater(spd2, 0.0)
        self.assertEqual(eta2, 0)

    def test_tdl_and_jobs_live_speed_telemetry_and_terminal_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            cfg = ConfigStore(proj)
            cfg.update({"output_dir": str(lib_dir), "proxy": "", "make_cbz": False, "keep_folder": True})
            mgr = JobManager(proj, cfg)
            mgr.batch_cooldown_sec = 0.0

            observed_running_speeds: List[Tuple[float, Optional[int], int]] = []
            orig_set_speed = mgr._set_speed

            def spy_set_speed(job_id: str, spd: float, eta: Optional[int], total_b: int) -> None:
                orig_set_speed(job_id, spd, eta, total_b)
                if spd > 0:
                    observed_running_speeds.append((spd, eta, total_b))

            def fake_run_tdl(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                if args[:2] == ["chat", "export"] and "--reply" not in args:
                    Path(args[args.index("-o") + 1]).write_text(
                        json.dumps(
                            {
                                "id": 1001,
                                "messages": [
                                    {"id": 10, "text": "测速漫画 #短篇", "raw": {"Replies": {"Comments": True, "Replies": 4}}}
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return 0, "ok"
                if args[:2] == ["chat", "export"] and "--reply" in args:
                    msgs = [
                        {"id": 200 + i, "type": "message", "file": f"p{i}.jpg", "raw": {"Media": {"Photo": {"ID": i}}}}
                        for i in range(1, 5)
                    ]
                    Path(args[args.index("-o") + 1]).write_text(json.dumps({"id": 2002, "messages": msgs}), encoding="utf-8")
                    return 0, "ok"
                if args[0] == "dl":
                    in_json = Path(args[args.index("-f") + 1])
                    out_dir = Path(args[args.index("-d") + 1])
                    payload = json.loads(in_json.read_text(encoding="utf-8"))
                    for m in payload["messages"]:
                        _write_unique_jpeg(out_dir / f"{m['id']}_{m['file']}", seed=int(m["id"]), size=(320, 320))
                        time.sleep(0.05)
                    return 0, "done"
                return 0, ""

            link = parse_any_link("https://t.me/speed_chan/10")
            assert link is not None

            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "WATCHER_POLL_INTERVAL", 0.02), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl), \
                 mock.patch.object(mgr, "_set_speed", side_effect=spy_set_speed):
                job = mgr.enqueue(link)
                mgr.wait_idle()

            self.assertTrue(observed_running_speeds, "Expected positive live speed ticks during download")
            self.assertTrue(any(spd > 0 and b > 0 for spd, _eta, b in observed_running_speeds))

            # Terminal state MUST reset speed_bps=0.0 and eta_seconds=None
            final_st = mgr.get_job(job.id)
            assert final_st is not None
            self.assertEqual(final_st["status"], "done", final_st.get("error"))
            self.assertEqual(final_st["speed_bps"], 0.0)
            self.assertIsNone(final_st["eta_seconds"])
            self.assertFalse(final_st["resumable"])

    def test_telethon_on_speed_tick_emits_live_speed_and_resets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            cover_msg = SimpleNamespace(
                id=10, photo=object(), document=None, sticker=None, gif=None, video=None, voice=None,
                raw_text="Telethon测速测试 #动漫", message="", entities=[], media=None, grouped_id=None,
                replies=SimpleNamespace(comments=True, replies=2), from_id=SimpleNamespace(user_id=1),
                file=SimpleNamespace(ext=".jpg", name="cover.jpg", size=1000),
            )
            vid_msgs = [
                SimpleNamespace(
                    id=301, photo=None,
                    document=SimpleNamespace(mime_type="video/mp4", size=50_000, attributes=[]),
                    sticker=None, gif=None, video=object(), voice=None, raw_text="", message="",
                    entities=[], media=None, grouped_id=None, replies=None,
                    from_id=SimpleNamespace(user_id=1),
                    file=SimpleNamespace(ext=".mp4", name="ep01.mp4", size=50_000),
                ),
                SimpleNamespace(
                    id=302, photo=None,
                    document=SimpleNamespace(mime_type="video/mp4", size=50_000, attributes=[]),
                    sticker=None, gif=None, video=object(), voice=None, raw_text="", message="",
                    entities=[], media=None, grouped_id=None, replies=None,
                    from_id=SimpleNamespace(user_id=1),
                    file=SimpleNamespace(ext=".mp4", name="ep02.mp4", size=50_000),
                ),
            ]

            class FakeClient:
                def __init__(self, *args, **kwargs):
                    pass

                async def connect(self):
                    pass

                async def disconnect(self):
                    pass

                async def is_user_authorized(self):
                    return True

                async def get_entity(self, target):
                    return SimpleNamespace(title="测速频道", username="tl_speed")

                async def get_messages(self, entity, ids=None):
                    return cover_msg

                async def iter_messages(self, entity, reply_to=None, **kwargs):
                    for m in vid_msgs:
                        yield m

                async def download_media(self, msg, file=None, progress_callback=None):
                    target = Path(str(file))
                    data = b"\x00\x00\x00\x18ftypmp42" + (b"V" * 49_988)
                    if progress_callback:
                        progress_callback(25_000, len(data))
                    time.sleep(0.03)
                    target.write_bytes(data)
                    if progress_callback:
                        progress_callback(len(data), len(data))
                    return str(target)

            ticks: List[Tuple[float, Optional[int], int]] = []
            opts = DownloadOptions(
                output_dir=lib_dir, include_cover=False, make_cbz=False, keep_folder=True,
                engine="telethon", telethon_api_id="12345", telethon_api_hash="hash123",
            )
            link = parse_any_link("https://t.me/tl_speed/10")
            assert link is not None

            with mock.patch("telethon.TelegramClient", FakeClient):
                res = telethon_engine.download_comic_with_telethon(
                    project_root=proj,
                    link=link,
                    opts=opts,
                    log=lambda _s: None,
                    on_progress=lambda _s, _p: None,
                    on_speed_tick=lambda s, e, b: ticks.append((s, e, b)),
                )

            self.assertEqual(res.video_count, 2)
            self.assertTrue(any(s > 0 for s, _e, _b in ticks), f"Expected positive speed tick, got {ticks}")
            self.assertEqual(ticks[-1][0], 0.0)
            self.assertIsNone(ticks[-1][1])


class TestSmartSplitBatchConcurrency(unittest.TestCase):
    def test_mixed_comic_and_large_video_splits_into_optimal_tdl_batches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            recorded_dl_batches: List[Tuple[str, List[int], List[str]]] = []

            def fake_run_tdl(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                if args[:2] == ["chat", "export"] and "--reply" not in args:
                    Path(args[args.index("-o") + 1]).write_text(
                        json.dumps(
                            {
                                "id": 1000,
                                "messages": [
                                    {
                                        "id": 88,
                                        "type": "message",
                                        "text": "混合漫画+番剧合集 #同人",
                                        "raw": {"Replies": {"Comments": True, "Replies": 7}},
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return 0, "ok"

                if args[:2] == ["chat", "export"] and "--reply" in args:
                    msgs: List[Dict[str, Any]] = [
                        {
                            "id": 1000 + i,
                            "type": "message",
                            "file": f"page_{i:02d}.jpg",
                            "raw": {"Media": {"Photo": {"ID": i}}},
                        }
                        for i in range(1, 6)
                    ]
                    msgs.append(
                        {
                            "id": 2001,
                            "type": "message",
                            "file": "episode_01_1080p.mp4",
                            "raw": {
                                "Media": {
                                    "Document": {
                                        "MimeType": "video/mp4",
                                        "Size": 520 * 1024 * 1024,
                                        "Attributes": [{"_": "DocumentAttributeVideo", "Duration": 1440}],
                                    }
                                }
                            },
                        }
                    )
                    msgs.append(
                        {
                            "id": 2002,
                            "type": "message",
                            "file": "bonus_artbook.zip",
                            "raw": {
                                "Media": {
                                    "Document": {
                                        "MimeType": "application/zip",
                                        "Size": 12 * 1024 * 1024,
                                    }
                                }
                            },
                        }
                    )
                    Path(args[args.index("-o") + 1]).write_text(
                        json.dumps({"id": 2000, "messages": msgs}, ensure_ascii=False),
                        encoding="utf-8",
                    )
                    return 0, "ok"

                if args[0] == "dl":
                    in_json = Path(args[args.index("-f") + 1])
                    out_dir = Path(args[args.index("-d") + 1])
                    payload = json.loads(in_json.read_text(encoding="utf-8"))
                    ids = [int(m["id"]) for m in payload["messages"]]
                    recorded_dl_batches.append((in_json.name, ids, list(args)))
                    for m in payload["messages"]:
                        mid = int(m["id"])
                        fname = m["file"]
                        if fname.endswith(".jpg"):
                            _write_unique_jpeg(out_dir / f"{mid}_{fname}", seed=mid)
                        elif fname.endswith(".mp4"):
                            (out_dir / f"{mid}_{fname}").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"V" * 2048)
                        else:
                            (out_dir / f"{mid}_{fname}").write_bytes(b"PK\x03\x04archive" + b"Z" * 1024)
                    return 0, "done"
                return 0, ""

            opts = DownloadOptions(output_dir=lib_dir, include_cover=False, make_cbz=False, keep_folder=True)
            link = parse_any_link("https://t.me/mixed_chan/88")
            assert link is not None

            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "WATCHER_POLL_INTERVAL", 0.02), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl):
                res = download_comic_with_tdl(
                    project_root=proj,
                    link=link,
                    opts=opts,
                    log=lambda _s: None,
                    on_progress=lambda _s, _p: None,
                )

            self.assertEqual(len(recorded_dl_batches), 2)
            small_name, small_ids, small_args = recorded_dl_batches[0]
            large_name, large_ids, large_args = recorded_dl_batches[1]

            self.assertEqual(small_name, "comments_small_batch.json")
            self.assertEqual(small_ids, [1001, 1002, 1003, 1004, 1005])
            self.assertEqual(small_args[small_args.index("-t") + 1], "1")
            self.assertEqual(small_args[small_args.index("-l") + 1], "4")
            self.assertEqual(small_args[small_args.index("--pool") + 1], "8")
            self.assertEqual(small_args[small_args.index("--delay") + 1], "150ms")

            self.assertEqual(large_name, "comments_large_batch.json")
            self.assertEqual(large_ids, [2001, 2002])
            self.assertEqual(large_args[large_args.index("-t") + 1], "4")
            self.assertEqual(large_args[large_args.index("-l") + 1], "2")
            self.assertEqual(large_args[large_args.index("--pool") + 1], "8")
            self.assertNotIn("--delay", large_args)

            self.assertEqual(res.image_count, 5)
            self.assertEqual(res.video_count, 1)
            self.assertEqual(res.content_type, "mixed")

    def test_partition_routes_large_document_size_above_5mb_to_large_batch(self) -> None:
        msgs = [
            {"id": 1, "type": "message", "file": "small.jpg"},
            {"id": 2, "type": "message", "file": "huge_scan.png"},
        ]
        raw_by_id = {
            1: {"id": 1, "file": "small.jpg", "raw": {"Media": {"Photo": {"ID": 1}}}},
            2: {
                "id": 2,
                "file": "huge_scan.png",
                "raw": {"Media": {"Document": {"MimeType": "image/png", "Size": LARGE_MEDIA_SIZE_THRESHOLD}}},
            },
        }
        small, large = _partition_download_batches(msgs, raw_by_id)
        self.assertEqual([m["id"] for m in small], [1])
        self.assertEqual([m["id"] for m in large], [2])


class TestDirectSavedMessagesDownload(unittest.TestCase):
    def test_tdl_saved_direct_omits_chat_flag_groups_album_and_dedups_in_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            cfg = ConfigStore(proj)
            cfg.update({"output_dir": str(lib_dir), "proxy": "", "make_cbz": True, "keep_folder": True})
            mgr = JobManager(proj, cfg)
            mgr.batch_cooldown_sec = 0.0

            export_calls: List[List[str]] = []
            dl_payloads: List[Dict[str, Any]] = []

            def fake_run_tdl(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                if args[:2] == ["chat", "export"]:
                    export_calls.append(list(args))
                    # Must NEVER pass -c or --reply when targeting Saved Messages!
                    self.assertNotIn("-c", args)
                    self.assertNotIn("--reply", args)
                    self.assertIn("-T", args)
                    self.assertEqual(args[args.index("-T") + 1], "id")
                    self.assertEqual(args[args.index("-i") + 1], "510,530")
                    self.assertIn("--all", args)
                    self.assertIn("--with-content", args)
                    self.assertIn("--raw", args)

                    out_path = Path(args[args.index("-o") + 1])
                    out_path.write_text(
                        json.dumps(
                            {
                                "id": 987654321,
                                "messages": [
                                    {"id": 518, "type": "message", "file": "unrelated.jpg", "raw": {"Media": {"Photo": {"ID": 1}}}},
                                    {
                                        "id": 519,
                                        "type": "message",
                                        "file": "album_1.jpg",
                                        "text": "收藏夹精选画册 #图集",
                                        "raw": {"GroupedID": 424242, "Media": {"Photo": {"ID": 2}}},
                                    },
                                    {
                                        "id": 520,
                                        "type": "message",
                                        "file": "album_2.jpg",
                                        "raw": {"GroupedID": 424242, "Media": {"Photo": {"ID": 3}}},
                                    },
                                    {
                                        "id": 521,
                                        "type": "message",
                                        "file": "album_3.jpg",
                                        "raw": {"GroupedID": 424242, "Media": {"Photo": {"ID": 4}}},
                                    },
                                    {"id": 522, "type": "message", "file": "other.jpg", "raw": {"Media": {"Photo": {"ID": 5}}}},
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
                    dl_payloads.append(payload)
                    for m in payload["messages"]:
                        mid = int(m["id"])
                        _write_unique_jpeg(out_dir / f"{mid}_{m['file']}", seed=mid)
                    return 0, "done"

                return 0, ""

            saved_link = _make_saved_link(520)

            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "WATCHER_POLL_INTERVAL", 0.02), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl):
                job1 = mgr.enqueue(saved_link)
                mgr.wait_idle()

                st1 = mgr.get_job(job1.id)
                assert st1 is not None
                self.assertEqual(st1["status"], "done", st1.get("error"))
                self.assertEqual(st1["url"], "tg://saved/520")
                self.assertEqual(st1["source_kind"], "saved_messages")
                self.assertEqual(st1["image_count"], 3)
                self.assertEqual(st1["cover_count"], 0)
                self.assertIsNotNone(st1["comic_id"])
                self.assertTrue(st1["cbz_path"] and Path(st1["cbz_path"]).is_file())

                self.assertEqual(len(export_calls), 1)
                self.assertEqual(len(dl_payloads), 1)
                self.assertEqual(dl_payloads[0]["id"], 987654321)
                self.assertEqual([m["id"] for m in dl_payloads[0]["messages"]], [519, 520, 521])

                # Indexed in ComicLibrary under ("saved", 520)
                rec = mgr.get_library().find_by_source("saved", 520)
                assert rec is not None
                self.assertEqual(rec.id, st1["comic_id"])

                # Deduplication skips second enqueue without calling tdl again
                job2 = mgr.enqueue(saved_link)
                mgr.wait_idle()
                st2 = mgr.get_job(job2.id)
                assert st2 is not None
                self.assertEqual(st2["status"], "done")
                self.assertTrue(st2["skipped_duplicate"])
                self.assertEqual(len(export_calls), 1)

                # Persisted retry works seamlessly for tg://saved/520
                mgr._job_specs.pop(job1.id, None)
                retried = mgr.retry_job(job1.id, force_redownload=True)
                assert retried is not None
                mgr.wait_idle()
                st_r = mgr.get_job(retried.id)
                assert st_r is not None
                self.assertEqual(st_r["status"], "done", st_r.get("error"))
                self.assertFalse(st_r["skipped_duplicate"])
                self.assertEqual(len(export_calls), 2)

    def test_telethon_saved_direct_fetches_me_and_album_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            entities_requested: List[Any] = []
            iter_called = [False]

            def _photo_msg(mid: int, gid: Optional[int], text: str = ""):
                return SimpleNamespace(
                    id=mid, photo=object(), document=None, sticker=None, gif=None, video=None, voice=None,
                    raw_text=text, message=text, entities=[], media=None, grouped_id=gid,
                    replies=None, from_id=SimpleNamespace(user_id=1),
                    file=SimpleNamespace(ext=".jpg", name=f"s{mid}.jpg", size=2048),
                )

            m_prev = _photo_msg(518, None)
            m1 = _photo_msg(519, 9001, "收藏夹直存同人本 #同人")
            m2 = _photo_msg(520, 9001)
            m3 = _photo_msg(521, 9001)
            m_next = _photo_msg(522, None)

            class FakeMeClient:
                def __init__(self, *args, **kwargs):
                    pass

                async def connect(self):
                    pass

                async def disconnect(self):
                    pass

                async def is_user_authorized(self):
                    return True

                async def get_entity(self, target):
                    entities_requested.append(target)
                    return SimpleNamespace(id=123456, username="myself")

                async def get_messages(self, entity, ids=None):
                    if isinstance(ids, list):
                        return [m_prev, m1, m2, m3, m_next]
                    return m2

                async def iter_messages(self, *args, **kwargs):
                    iter_called[0] = True
                    if False:
                        yield None

                async def download_media(self, msg, file=None, progress_callback=None):
                    target = Path(str(file))
                    sz = _write_unique_jpeg(target, seed=int(msg.id))
                    if progress_callback:
                        progress_callback(sz, sz)
                    return str(target)

            opts = DownloadOptions(
                output_dir=lib_dir, include_cover=True, make_cbz=False, keep_folder=True,
                engine="telethon", telethon_api_id="12345", telethon_api_hash="hash123",
            )
            saved_link = _make_saved_link(520)

            with mock.patch("telethon.TelegramClient", FakeMeClient):
                res = telethon_engine.download_comic_with_telethon(
                    project_root=proj,
                    link=saved_link,
                    opts=opts,
                    log=lambda _s: None,
                    on_progress=lambda _s, _p: None,
                )

            self.assertEqual(entities_requested, ["me"])
            self.assertFalse(iter_called[0])
            self.assertEqual(res.source_kind, "saved_messages")
            self.assertEqual(res.image_count, 3)
            self.assertEqual(res.cover_count, 0)


class TestInlineButtonChainedLinks(unittest.TestCase):
    def test_tdl_fetches_telegraph_and_teletype_from_inline_buttons_when_no_comment_media(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            # 1) Raw ReplyMarkup button with telegra.ph link + channel has no linked group
            captured_urls: List[List[str]] = []

            def fake_run_tdl(tdl, args, *, proxy, cwd, log=None, cancel_event=None, echo_output=True):
                if args[:2] == ["chat", "export"] and "--reply" not in args:
                    Path(args[args.index("-o") + 1]).write_text(
                        json.dumps(
                            {
                                "id": 500,
                                "messages": [
                                    {
                                        "id": 77,
                                        "type": "message",
                                        "text": "点下方按钮阅读完整漫画 #短篇",
                                        "raw": {
                                            "ReplyMarkup": {
                                                "Rows": [
                                                    {
                                                        "Buttons": [
                                                            {"Text": "加入频道", "URL": "https://t.me/promo_chan"},
                                                            {"Text": "点击阅读", "URL": "https://telegra.ph/Inline-Btn-Comic-01"},
                                                        ]
                                                    }
                                                ]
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
                    return 1, "no linked group"
                return 0, ""

            def fake_dl_tgph(urls, dest_dir, **kwargs):
                captured_urls.append(list(urls))
                _write_unique_jpeg(Path(dest_dir) / "000001_tgph.jpg", seed=1)
                _write_unique_jpeg(Path(dest_dir) / "000002_tgph.jpg", seed=2)
                return telegraph.TelegraphDownloadStats(
                    pages_fetched=1,
                    expected_images=2,
                    downloaded_images=2,
                    titles=["内联按钮漫画"],
                )

            opts = DownloadOptions(output_dir=lib_dir, include_cover=False, make_cbz=False, keep_folder=True)
            link = parse_any_link("https://t.me/btn_chan/77")
            assert link is not None

            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl), \
                 mock.patch.object(tdl_engine, "download_telegraph_images", side_effect=fake_dl_tgph):
                res = download_comic_with_tdl(
                    project_root=proj, link=link, opts=opts,
                    log=lambda _s: None, on_progress=lambda _s, _p: None,
                )

            self.assertEqual(res.source_kind, "telegraph")
            self.assertEqual(res.image_count, 2)
            self.assertEqual(captured_urls[0], ["https://telegra.ph/Inline-Btn-Comic-01"])

            # 2) CoverInfo.inline_button_urls carrying a teletype.in URL
            fake_cover = CoverInfo(title="Teletype按钮漫画", reply_anchor_ids=[78], cover_media_ids=[], chat_id=501)
            setattr(fake_cover, "inline_button_urls", ["https://teletype.in/@artist/comic-ch1"])

            link2 = parse_any_link("https://t.me/btn_chan/78")
            assert link2 is not None
            with mock.patch.object(tdl_engine, "_cached_session", return_value="logged_in"), \
                 mock.patch.object(tdl_engine, "_run_tdl", side_effect=fake_run_tdl), \
                 mock.patch.object(tdl_engine, "extract_cover_info", return_value=fake_cover), \
                 mock.patch.object(tdl_engine, "download_telegraph_images", side_effect=fake_dl_tgph):
                res2 = download_comic_with_tdl(
                    project_root=proj, link=link2, opts=opts,
                    log=lambda _s: None, on_progress=lambda _s, _p: None,
                )

            self.assertEqual(res2.image_count, 2)
            self.assertEqual(captured_urls[1], ["https://teletype.in/@artist/comic-ch1"])

    def test_telethon_fetches_inline_button_graph_url_when_no_comment_media(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            captured_urls: List[List[str]] = []
            cover_msg = SimpleNamespace(
                id=90, photo=None, document=None, sticker=None, gif=None, video=None, voice=None,
                raw_text="Telethon按钮测试", message="Telethon按钮测试", entities=[], media=None,
                grouped_id=None, replies=None, from_id=SimpleNamespace(user_id=1), file=None,
                buttons=[[SimpleNamespace(url="https://graph.org/TL-Btn-Comic-02")]],
            )

            class FakeBtnClient:
                def __init__(self, *args, **kwargs):
                    pass

                async def connect(self):
                    pass

                async def disconnect(self):
                    pass

                async def is_user_authorized(self):
                    return True

                async def get_entity(self, target):
                    return SimpleNamespace(title="按钮频道", username="tl_btn")

                async def get_messages(self, entity, ids=None):
                    return cover_msg

                async def iter_messages(self, *args, **kwargs):
                    if False:
                        yield None

                async def download_media(self, *args, **kwargs):
                    return None

            def fake_dl_tgph(urls, dest_dir, **kwargs):
                captured_urls.append(list(urls))
                _write_unique_jpeg(Path(dest_dir) / "000001_tgph.jpg", seed=9)
                return telegraph.TelegraphDownloadStats(
                    pages_fetched=1, expected_images=1, downloaded_images=1, titles=["TL按钮漫画"],
                )

            opts = DownloadOptions(
                output_dir=lib_dir, include_cover=False, make_cbz=False, keep_folder=True,
                engine="telethon", telethon_api_id="12345", telethon_api_hash="hash123",
            )
            link = parse_any_link("https://t.me/tl_btn/90")
            assert link is not None

            with mock.patch("telethon.TelegramClient", FakeBtnClient), \
                 mock.patch.object(telethon_engine, "download_telegraph_images", side_effect=fake_dl_tgph):
                res = telethon_engine.download_comic_with_telethon(
                    project_root=proj, link=link, opts=opts,
                    log=lambda _s: None, on_progress=lambda _s, _p: None,
                )

            self.assertEqual(res.source_kind, "telegraph")
            self.assertEqual(res.image_count, 1)
            self.assertEqual(captured_urls, [["https://graph.org/TL-Btn-Comic-02"]])


class TestCrashSafeQueueRecovery(unittest.TestCase):
    def test_crash_recovery_loads_interrupted_and_resumes_in_original_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = _make_fake_project(root)
            lib_dir = root / "lib"

            # Simulate persisted jobs_history.json left behind by an abrupt crash (newest-first order)
            history_path = proj / "data" / "jobs_history.json"
            history_path.parent.mkdir(parents=True, exist_ok=True)
            crashed_history = [
                {
                    "id": "job_q2",
                    "url": "tg://saved/520",
                    "chat": "saved",
                    "post_id": 520,
                    "engine": "auto",
                    "status": "queued",
                    "stage": "等待开始",
                    "percent": 0,
                    "created_at": 1002.0,
                    "media_mode": "all",
                    "speed_bps": 12345.0,
                    "eta_seconds": 99,
                },
                {
                    "id": "job_q1",
                    "url": "https://t.me/recover_chan/11",
                    "chat": "recover_chan",
                    "post_id": 11,
                    "engine": "tdl",
                    "status": "queued",
                    "stage": "等待开始",
                    "percent": 0,
                    "created_at": 1001.0,
                    "media_mode": "all",
                },
                {
                    "id": "job_run",
                    "url": "https://t.me/recover_chan/10",
                    "chat": "recover_chan",
                    "post_id": 10,
                    "engine": "auto",
                    "status": "running",
                    "stage": "正在下载评论区漫画 (12/40 页)",
                    "percent": 55,
                    "created_at": 1000.0,
                    "category": "同人本",
                    "media_mode": "comic",
                    "speed_bps": 500000.0,
                    "eta_seconds": 12,
                },
                {
                    "id": "job_err",
                    "url": "https://t.me/recover_chan/9",
                    "chat": "recover_chan",
                    "post_id": 9,
                    "engine": "auto",
                    "status": "error",
                    "stage": "下载失败",
                    "error": "network error",
                    "created_at": 999.0,
                },
                {
                    "id": "job_done",
                    "url": "https://t.me/recover_chan/8",
                    "chat": "recover_chan",
                    "post_id": 8,
                    "engine": "auto",
                    "status": "done",
                    "stage": "下载完成",
                    "percent": 100,
                    "created_at": 998.0,
                },
            ]
            history_path.write_text(json.dumps(crashed_history, ensure_ascii=False, indent=2), encoding="utf-8")

            cfg = ConfigStore(proj)
            cfg.update({"output_dir": str(lib_dir), "proxy": "", "make_cbz": False, "keep_folder": True})
            mgr = JobManager(proj, cfg)
            mgr.batch_cooldown_sec = 0.0

            # Verify startup conversion: queued/running -> interrupted + resumable=True + speed/eta reset
            for jid in ("job_run", "job_q1", "job_q2"):
                st = mgr.get_job(jid)
                assert st is not None
                self.assertEqual(st["status"], "interrupted")
                self.assertEqual(st["stage"], "上次运行中断（可一键恢复）")
                self.assertTrue(st["resumable"])
                self.assertEqual(st["speed_bps"], 0.0)
                self.assertIsNone(st["eta_seconds"])

            st_err = mgr.get_job("job_err")
            st_done = mgr.get_job("job_done")
            assert st_err is not None and st_done is not None
            self.assertEqual(st_err["status"], "error")
            self.assertFalse(st_err["resumable"])
            self.assertEqual(st_done["status"], "done")
            self.assertFalse(st_done["resumable"])

            # list_interrupted_jobs() returns all 3 in original chronological order
            interrupted = mgr.list_interrupted_jobs()
            self.assertEqual([j["id"] for j in interrupted], ["job_run", "job_q1", "job_q2"])

            # clear_finished() keeps resumable interrupted jobs intact while removing done/error
            removed = mgr.clear_finished()
            self.assertEqual(removed, 2)
            self.assertEqual([j["id"] for j in mgr.list_interrupted_jobs()], ["job_run", "job_q1", "job_q2"])

            # resume_interrupted_jobs() re-enqueues all 3 in original order and prevents duplicates
            executed_order: List[Tuple[str, str, str]] = []

            def fake_tdl_download(*, project_root, link, opts, log, on_progress, on_page_progress=None, cancel_event=None, on_speed_tick=None, **kwargs):
                url_str = f"tg://saved/{link.post_id}" if getattr(link, "is_saved_direct", False) else link.canonical_url
                executed_order.append((url_str, opts.category_override, opts.media_mode))
                with tempfile.TemporaryDirectory() as raw_tmp:
                    rc = Path(raw_tmp) / "c"
                    rc.mkdir()
                    _write_unique_jpeg(rc / f"{link.post_id}_p1.jpg", seed=link.post_id)
                    return tdl_engine.classify_and_package_comic(
                        project_root=project_root,
                        link=link,
                        opts=opts,
                        raw_title=f"恢复任务_{link.post_id}",
                        caption="",
                        channel=link.chat,
                        raw_comments_dir=rc,
                        raw_cover_dir=None,
                        source_kind="saved_messages" if getattr(link, "is_saved_direct", False) else "telegram",
                        engine_used="tdl",
                        expected_pages=1,
                        downloaded_pages=1,
                        log=log,
                    )

            with mock.patch.object(jobs_mod, "download_comic_with_tdl", side_effect=fake_tdl_download):
                resumed = mgr.resume_interrupted_jobs()
                mgr.wait_idle()

            self.assertEqual(len(resumed), 3)
            self.assertEqual(
                [j["url"] for j in resumed],
                [
                    "https://t.me/recover_chan/10",
                    "https://t.me/recover_chan/11",
                    "tg://saved/520",
                ],
            )
            self.assertEqual(
                executed_order,
                [
                    ("https://t.me/recover_chan/10", "同人本", "comic"),
                    ("https://t.me/recover_chan/11", "", "all"),
                    ("tg://saved/520", "", "all"),
                ],
            )

            # Old interrupted entries now have resumable=False and calling resume again is a no-op
            self.assertEqual(mgr.list_interrupted_jobs(), [])
            for jid in ("job_run", "job_q1", "job_q2"):
                old_st = mgr.get_job(jid)
                assert old_st is not None
                self.assertFalse(old_st["resumable"])
            self.assertEqual(mgr.resume_interrupted_jobs(), [])

            # All 3 resumed jobs completed cleanly
            for rj in resumed:
                fin = mgr.get_job(rj["id"])
                assert fin is not None
                self.assertEqual(fin["status"], "done", fin.get("error"))
                self.assertEqual(fin["speed_bps"], 0.0)
                self.assertIsNone(fin["eta_seconds"])

            # Verify restarting JobManager again does NOT resurrect already-resumed interrupted jobs
            mgr2 = JobManager(proj, cfg)
            self.assertEqual(mgr2.list_interrupted_jobs(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
