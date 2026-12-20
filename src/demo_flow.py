from __future__ import annotations

import base64
import io
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .library import ComicLibrary
from .packager import ComicMetadata, repackage_folder, verify_cbz_archive
from .smart_rules import reconcile_manifest_delivery


def _render_synthetic_page_jpeg(
    *,
    page_num: int,
    label: str,
    accent_rgb: tuple = (79, 70, 229),
    width: int = 360,
    height: int = 510,
) -> bytes:
    """Generate a lightweight, deterministic synthetic manga page JPEG entirely locally (Pillow)."""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (width, height), color=(248, 250, 252))
    draw = ImageDraw.Draw(img)
    pad = max(4, min(14, width // 22))
    inner = max(8, min(28, width // 11))
    top_h = max(36, int(height * 0.22))
    mid_top = inner + top_h + max(6, height // 36)
    mid_bot = int(height * 0.62)
    bot_top = mid_bot + max(6, height // 36)
    bot_bot = max(bot_top + 12, height - max(18, height // 12))

    # Proportional border & comic panel frames (safe at any thumbnail or page resolution)
    draw.rectangle((pad, pad, width - pad, height - pad), outline=accent_rgb, width=max(2, pad // 3))
    draw.rectangle((inner, inner, width - inner, inner + top_h), fill=accent_rgb)
    if mid_bot > mid_top + 8 and width > inner * 2 + 20:
        mid_x = width // 2
        draw.rectangle((inner, mid_top, mid_x - 4, mid_bot), fill=(226, 232, 240), outline=(148, 163, 184), width=1)
        draw.rectangle((mid_x + 4, mid_top, width - inner, mid_bot), fill=(241, 245, 249), outline=(148, 163, 184), width=1)
    if bot_bot > bot_top + 8:
        draw.rectangle((inner, bot_top, width - inner, bot_bot), fill=(224, 242, 254), outline=accent_rgb, width=1)

    draw.text((inner + 6, inner + 8), f"DEMO - {label}", fill=(255, 255, 255))
    if top_h >= 48:
        draw.text((inner + 6, inner + 28), f"PAGE {page_num:03d}", fill=(224, 231, 255))
    if bot_bot > bot_top + 22:
        draw.text((inner + 6, bot_top + 8), f"SLOT #{page_num:03d}", fill=(30, 41, 59))
    draw.text((inner + 4, height - max(16, height // 14)), "SYNTHETIC DEMO", fill=(100, 116, 139))

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=72, optimize=False)
    return buf.getvalue()


def _data_url(jpeg_bytes: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii")


class LocalInteractiveDemoEngine:
    """
    Pure-local 30-second interactive synthetic demo running REAL reconciliation, CBZ packaging,
    verification, and ComicLibrary reader registration inside an isolated trial namespace.

    Zero Telegram network access. Zero pollution to user real quota, history, or real comics.
    """

    SCENARIOS = {
        "album_120": {
            "id": "album_120",
            "title": "晴空物语 第12话（合成演示 · 双管理员接力 120 页）",
            "source": "模拟频道主帖 #8801",
            "badge": "已读到两组正文",
            "note": "主帖有 2 张封面，评论区主发布者传了 96 页，补档管理员续传了 24 页；第 57 页本地已核验可复用。勾选「模拟第 73 页损坏」即可亲身体验只补 1 页并直接阅读。",
        },
        "blocked": {
            "id": "blocked",
            "title": "晴空物语 第13话（合成演示 · 评论区无权限）",
            "source": "模拟频道主帖 #8802",
            "badge": "正文未核实",
            "note": "仅看到主帖 2 张封面，关联私密讨论组无访问权限。系统拒绝误报整本完成，可选择「检查访问权限」或显式「仅保存封面」。",
        },
        "single_comment": {
            "id": "single_comment",
            "title": "晴空物语 第14话（合成演示 · 精准单条评论）",
            "source": "模拟频道主帖 #8803 · 评论 #555",
            "badge": "仅指定评论",
            "note": "复制的是评论 #555（位于 10 张图相册中）。默认仅选中这 1 条评论，绝不擅自扩组；可一键勾选扩展为整组 10 项。",
        },
        "article_button": {
            "id": "article_button",
            "title": "晴空物语 第15话（合成演示 · 外链按钮正文）",
            "source": "模拟频道主帖 #8804 · 按钮文章",
            "badge": "外链待确认",
            "note": "主帖有 3 张预览图，按钮指向 2 篇 Telegraph 文章（共 80 页）。外链需显式选择后才拉取；若第 2 篇失败可单独补取。",
        },
    }

    def __init__(
        self,
        library: Optional[ComicLibrary] = None,
        *,
        sandbox_root: Optional[Path] = None,
        isolated_sandbox: bool = False,
    ) -> None:
        self._isolated_sandbox = bool(isolated_sandbox)
        self._sandbox_root: Optional[Path] = Path(sandbox_root) if sandbox_root is not None else None
        if self._isolated_sandbox:
            if self._sandbox_root is None:
                self._sandbox_root = Path(tempfile.mkdtemp(prefix="tg_demo_sandbox_"))
            else:
                self._sandbox_root.mkdir(parents=True, exist_ok=True)
            # Dedicated sandbox library: NEVER writes to real output_dir, real library.db, or real jobs_history.json!
            self._library = ComicLibrary(self._sandbox_root / "sandbox_lib", project_root=self._sandbox_root)
        else:
            assert library is not None
            self._library = library
        self._lock = threading.Lock()
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._thumb_cache: Dict[str, str] = {}

    def sandbox_status(self) -> Dict[str, Any]:
        with self._lock:
            active_ids = list(self._sessions.keys())
        return {
            "ok": True,
            "isolated_sandbox": self._isolated_sandbox,
            "writes_real_library": not self._isolated_sandbox,
            "writes_real_jobs": False,
            "active_sessions": active_ids,
            "active_count": len(active_ids),
        }

    def read_demo_page_bytes(self, session_id: str, page_index: int) -> Optional[bytes]:
        """Serve a synthetic page JPEG directly from the isolated demo sandbox without touching real library."""
        with self._lock:
            sess = self._sessions.get(session_id)
        if not sess:
            return None
        cid = sess.get("comic_id")
        if cid:
            page = self._library.read_comic_page_bytes(str(cid), max(0, int(page_index)))
            if page is not None:
                return page[0]
        return None

    def exit_all_sessions(self) -> Dict[str, Any]:
        """Cleanly exit and wipe ALL active demo sessions and sandbox temporary directories (T24)."""
        with self._lock:
            sids = list(self._sessions.keys())
        removed = 0
        for sid in sids:
            self.cleanup_session(sid)
            removed += 1
        sandbox_cleaned = False
        if self._isolated_sandbox and self._sandbox_root is not None:
            trial_dir = self._sandbox_root / "sandbox_lib" / ".trial_demo"
            if trial_dir.exists():
                shutil.rmtree(trial_dir, ignore_errors=True)
            sandbox_cleaned = True
        return {
            "ok": True,
            "removed_sessions": removed,
            "sandbox_cleaned": sandbox_cleaned or removed > 0,
            "isolated_sandbox": self._isolated_sandbox,
            "real_library_untouched": self._isolated_sandbox,
            "real_jobs_untouched": True,
        }

    def _get_thumb(self, key: str, page_num: int, label: str, rgb: tuple) -> str:
        if key not in self._thumb_cache:
            self._thumb_cache[key] = _data_url(
                _render_synthetic_page_jpeg(page_num=page_num, label=label, accent_rgb=rgb, width=140, height=196)
            )
        return self._thumb_cache[key]

    def start_session(self, scenario_id: str = "album_120") -> Dict[str, Any]:
        sid_key = scenario_id if scenario_id in self.SCENARIOS else "album_120"
        meta = self.SCENARIOS[sid_key]
        session_id = f"demo30_{uuid.uuid4().hex[:10]}"

        groups: List[Dict[str, Any]] = []
        items: List[Dict[str, Any]] = []

        if sid_key == "album_120":
            c_thumb = self._get_thumb("cover", 0, "COVER", (99, 102, 241))
            b_thumb = self._get_thumb("main", 1, "MAIN-96P", (14, 165, 233))
            s_thumb = self._get_thumb("supp", 97, "ADMIN2-24P", (16, 185, 129))
            for i in range(1, 3):
                items.append(
                    {
                        "item_id": f"main_post:{8800 + i}",
                        "slot_index": 0,
                        "is_cover": True,
                        "origin": "main_post",
                        "group_id": "covers",
                        "msg_id": 8800 + i,
                        "filename": f"cover_{i:02d}.jpg",
                        "size_bytes": 1_850_000,
                        "size_known": True,
                        "sender_label": "示例漫画频道（主帖）",
                        "reusable": False,
                        "thumb_url": c_thumb,
                    }
                )
            for p in range(1, 97):
                items.append(
                    {
                        "item_id": f"comment:{90000 + p}",
                        "slot_index": p,
                        "is_cover": False,
                        "origin": "comment",
                        "group_id": "main_body",
                        "msg_id": 90000 + p,
                        "filename": f"page_{p:03d}.jpg",
                        "size_bytes": 420_000 + (p % 7) * 18_000,
                        "size_known": True,
                        "sender_label": "主发布者（汉化组）",
                        "reusable": (p == 57),
                        "thumb_url": b_thumb if p in (1, 48, 57, 73, 96) else "",
                    }
                )
            for p in range(97, 121):
                items.append(
                    {
                        "item_id": f"comment:{91000 + p}",
                        "slot_index": p,
                        "is_cover": False,
                        "origin": "comment",
                        "group_id": "co_admin_supp",
                        "msg_id": 91000 + p,
                        "filename": f"page_{p:03d}.jpg",
                        "size_bytes": 435_000 + (p % 5) * 15_000,
                        "size_known": True,
                        "sender_label": "补档管理员 #2",
                        "reusable": False,
                        "thumb_url": s_thumb if p in (97, 108, 120) else "",
                    }
                )
            groups = [
                {
                    "id": "main_body",
                    "title": "主发布者正文（评论区 第 1–96 页）",
                    "subtitle": "第 57 页本地已核验可直接复用",
                    "count": 96,
                    "default_checked": True,
                    "is_body": True,
                    "ambiguity_question": "",
                },
                {
                    "id": "co_admin_supp",
                    "title": "补档管理员续传（评论区 第 97–120 页）",
                    "subtitle": "与主发布者页码连续衔接，建议加入正文",
                    "count": 24,
                    "default_checked": True,
                    "is_body": True,
                    "ambiguity_question": "这 24 张来自另一位补档管理员（第 97–120 页），是否加入正文？",
                },
                {
                    "id": "covers",
                    "title": "主帖封面（2 张）",
                    "subtitle": "另存封面，不计入正文完成页数",
                    "count": 2,
                    "default_checked": False,
                    "is_body": False,
                    "ambiguity_question": "",
                },
            ]
        elif sid_key == "blocked":
            c_thumb = self._get_thumb("cover", 0, "COVER", (245, 158, 11))
            for i in range(1, 3):
                items.append(
                    {
                        "item_id": f"main_post:{8900 + i}",
                        "slot_index": 0,
                        "is_cover": True,
                        "origin": "main_post",
                        "group_id": "covers",
                        "msg_id": 8900 + i,
                        "filename": f"cover_{i:02d}.jpg",
                        "size_bytes": 1_600_000,
                        "size_known": True,
                        "sender_label": "示例漫画频道",
                        "reusable": False,
                        "thumb_url": c_thumb,
                    }
                )
            groups = [
                {
                    "id": "covers",
                    "title": "仅保存主帖封面（2 张）",
                    "subtitle": "不会标记为整本完成，也不阻止以后补正文",
                    "count": 2,
                    "default_checked": False,
                    "is_body": False,
                    "ambiguity_question": "",
                }
            ]
        elif sid_key == "single_comment":
            s_thumb = self._get_thumb("single", 555, "COMMENT-555", (139, 92, 246))
            items.append(
                {
                    "item_id": "comment:555",
                    "slot_index": 1,
                    "is_cover": False,
                    "origin": "comment",
                    "group_id": "target_comment",
                    "msg_id": 555,
                    "filename": "comment_555.jpg",
                    "size_bytes": 620_000,
                    "size_known": True,
                    "sender_label": "评论者 #A",
                    "reusable": False,
                    "thumb_url": s_thumb,
                }
            )
            for idx in range(2, 11):
                items.append(
                    {
                        "item_id": f"comment:{554 + idx}",
                        "slot_index": idx,
                        "is_cover": False,
                        "origin": "comment",
                        "group_id": "album_siblings",
                        "msg_id": 554 + idx,
                        "filename": f"comment_{554 + idx}.jpg",
                        "size_bytes": 580_000,
                        "size_known": True,
                        "sender_label": "评论者 #A",
                        "reusable": False,
                        "thumb_url": "",
                    }
                )
            groups = [
                {
                    "id": "target_comment",
                    "title": "评论 #555（当前指定消息）",
                    "subtitle": "防误下规则：默认仅取此 1 条",
                    "count": 1,
                    "default_checked": True,
                    "is_body": True,
                    "ambiguity_question": "",
                },
                {
                    "id": "album_siblings",
                    "title": "同相册其余 9 条评论",
                    "subtitle": "需手动勾选才扩展至整组 10 项",
                    "count": 9,
                    "default_checked": False,
                    "is_body": True,
                    "ambiguity_question": "",
                },
            ]
        else:  # article_button
            a_thumb = self._get_thumb("art", 1, "TELEGRAPH", (56, 189, 248))
            for i in range(1, 4):
                items.append(
                    {
                        "item_id": f"main_post:{9200 + i}",
                        "slot_index": 0,
                        "is_cover": True,
                        "origin": "main_post",
                        "group_id": "previews",
                        "msg_id": 9200 + i,
                        "filename": f"preview_{i:02d}.jpg",
                        "size_bytes": 510_000,
                        "size_known": True,
                        "sender_label": "频道主帖",
                        "reusable": False,
                        "thumb_url": a_thumb,
                    }
                )
            for p in range(1, 81):
                items.append(
                    {
                        "item_id": f"telegraph:p{p:03d}",
                        "slot_index": p,
                        "is_cover": False,
                        "origin": "telegraph",
                        "group_id": "article_body",
                        "msg_id": p,
                        "filename": f"article_p{p:03d}.jpg",
                        "size_bytes": 0,
                        "size_known": False,
                        "sender_label": "Telegraph 按钮正文",
                        "reusable": False,
                        "thumb_url": a_thumb if p in (1, 40, 80) else "",
                    }
                )
            groups = [
                {
                    "id": "article_body",
                    "title": "Telegraph 按钮文章正文（80 页，体积下载前未知）",
                    "subtitle": "外链正文默认不自动请求，勾选确认后才拉取",
                    "count": 80,
                    "default_checked": False,
                    "is_body": True,
                    "ambiguity_question": "",
                },
                {
                    "id": "previews",
                    "title": "主帖预览图（3 张）",
                    "subtitle": "单独保存，不计入文章正文页数",
                    "count": 3,
                    "default_checked": False,
                    "is_body": False,
                    "ambiguity_question": "",
                },
            ]

        sess: Dict[str, Any] = {
            "session_id": session_id,
            "scenario_id": sid_key,
            "is_synthetic_demo": True,
            "created_at": time.time(),
            "meta": dict(meta),
            "groups": groups,
            "items": items,
            "locked": False,
            "selected_group_ids": [g["id"] for g in groups if g["default_checked"]],
            "verified_new_ids": [],
            "verified_reused_ids": [],
            "corrupt_reasons": {},
            "quota_paused": False,
            "file_limit": 0,
            "simulate_page73_damage": True,
            "page73_failed_once": False,
            "work_dir": "",
            "comic_id": None,
            "cbz_path": None,
            "cbz_verified": False,
            "reconciliation": None,
            "delivery_status": None,
            "total_new_saved_count": 0,
            "reused_saved_bytes": 0,
            "elapsed_sec": 0.0,
        }
        with self._lock:
            self._sessions[session_id] = sess
        return self._serialize_session(sess)

    def _serialize_session(self, sess: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "session_id": sess["session_id"],
            "scenario_id": sess["scenario_id"],
            "is_synthetic_demo": True,
            "meta": sess["meta"],
            "groups": sess["groups"],
            "items_count": len(sess["items"]),
            "sample_thumbs": [
                {"item_id": it["item_id"], "filename": it["filename"], "slot_index": it["slot_index"], "sender_label": it["sender_label"], "thumb_url": it["thumb_url"]}
                for it in sess["items"]
                if it.get("thumb_url")
            ][:10],
            "locked": sess["locked"],
            "selected_group_ids": list(sess["selected_group_ids"]),
            "quota_paused": sess["quota_paused"],
            "file_limit": sess["file_limit"],
            "simulate_page73_damage": sess["simulate_page73_damage"],
            "reconciliation": sess["reconciliation"],
            "delivery_status": sess["delivery_status"],
            "comic_id": sess["comic_id"],
            "recommended_read_page": int(sess.get("recommended_read_page") or 1),
            "cbz_path": sess["cbz_path"],
            "cbz_verified": sess["cbz_verified"],
            "total_new_saved_count": sess["total_new_saved_count"],
            "reused_saved_bytes": sess["reused_saved_bytes"],
            "elapsed_sec": round(float(sess.get("elapsed_sec") or 0.0), 3),
        }

    def execute_step(
        self,
        session_id: str,
        *,
        selected_group_ids: Optional[Sequence[str]] = None,
        file_limit: int = 0,
        simulate_page73_damage: bool = True,
        repair_missing_only: bool = False,
        lift_quota: bool = False,
    ) -> Dict[str, Any]:
        """Execute REAL local file generation, slot reconciliation, CBZ verification, and trial library registration."""
        t0 = time.perf_counter()
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                return {"ok": False, "error": "演示会话不存在或已清理，请重新开启演示。"}

        if not sess["locked"]:
            if selected_group_ids is not None:
                sess["selected_group_ids"] = [str(g) for g in selected_group_ids]
            sess["file_limit"] = max(0, int(file_limit or 0))
            sess["simulate_page73_damage"] = bool(simulate_page73_damage)
            sess["locked"] = True
        elif lift_quota:
            sess["file_limit"] = 0
            sess["quota_paused"] = False

        sel_groups = set(sess["selected_group_ids"])
        locked_items = [it for it in sess["items"] if it["group_id"] in sel_groups]
        if not locked_items:
            sess["locked"] = False
            return {
                "ok": False,
                "error": (
                    "只看到 2 张主帖封面，未能读取评论区。没有标记整本完成。请检查访问权限，或显式勾选「仅保存封面」。"
                    if sess["scenario_id"] == "blocked"
                    else "尚未选择任何文件分组。"
                ),
                "session": self._serialize_session(sess),
            }

        # Isolated trial directory inside library root (clearly tagged for clean removal!)
        demo_root = self._library.library_root / ".trial_demo" / session_id
        folder_dir = demo_root / "pages"
        folder_dir.mkdir(parents=True, exist_ok=True)
        sess["work_dir"] = str(demo_root)

        verified_new = set(sess["verified_new_ids"])
        verified_reused = set(sess["verified_reused_ids"])
        corrupt_reasons = dict(sess["corrupt_reasons"])

        cap = sess["file_limit"] if (sess["file_limit"] > 0 and not lift_quota and not repair_missing_only) else 10**9
        saved_this_step = 0
        quota_paused = False
        repaired_ids: List[str] = []

        # Reusable baseline synthetic JPEG bytes (fast <100ms for all 120 pages while still genuine valid JPEG files!)
        base_body_jpg = _render_synthetic_page_jpeg(page_num=1, label="BODY", accent_rgb=(14, 165, 233), width=260, height=360)
        base_cover_jpg = _render_synthetic_page_jpeg(page_num=0, label="COVER", accent_rgb=(99, 102, 241), width=260, height=360)

        for item in locked_items:
            iid = item["item_id"]
            if iid in verified_new or iid in verified_reused:
                continue
            if repair_missing_only and iid not in corrupt_reasons and sess["reconciliation"] is not None:
                missing_set = {x["item_id"] for x in sess["reconciliation"]["missing_items"]}
                if iid not in missing_set:
                    continue

            if item.get("reusable"):
                # Verified local reuse (e.g. Page 57) — zero new download quota consumed!
                target_f = folder_dir / f"{item['slot_index']:04d}_{item['filename']}"
                if not target_f.is_file():
                    target_f.write_bytes(
                        _render_synthetic_page_jpeg(page_num=57, label="REUSED-P57", accent_rgb=(59, 130, 246), width=260, height=360)
                    )
                verified_reused.add(iid)
                sess["reused_saved_bytes"] += int(item.get("size_bytes") or 0)
                continue

            if saved_this_step >= cap:
                quota_paused = True
                break

            # Intentional realistic Page 73 corrupt-image fault on first pass
            if (
                sess["scenario_id"] == "album_120"
                and item.get("slot_index") == 73
                and sess["simulate_page73_damage"]
                and not sess["page73_failed_once"]
                and not repair_missing_only
            ):
                sess["page73_failed_once"] = True
                corrupt_reasons[iid] = "第 73 页图片解码校验失败（CRC/截断损坏），已隔离坏文件并保留其余页"
                continue

            # Write genuine valid JPEG file at exact reading slot position!
            prefix = f"0000_cover_{item['msg_id']}" if item.get("is_cover") else f"{item['slot_index']:04d}"
            target_f = folder_dir / f"{prefix}_{item['filename']}"
            if item.get("slot_index") in (1, 37, 73, 97, 120) or item.get("is_cover"):
                jpg = _render_synthetic_page_jpeg(
                    page_num=int(item.get("slot_index") or 0),
                    label="COVER" if item.get("is_cover") else f"P{item['slot_index']}",
                    accent_rgb=(16, 185, 129) if item.get("slot_index") == 73 else (99, 102, 241),
                    width=260,
                    height=360,
                )
            else:
                jpg = base_cover_jpg if item.get("is_cover") else base_body_jpg
            target_f.write_bytes(jpg)
            verified_new.add(iid)
            corrupt_reasons.pop(iid, None)
            saved_this_step += 1
            if repair_missing_only:
                repaired_ids.append(iid)

        sess["verified_new_ids"] = sorted(verified_new)
        sess["verified_reused_ids"] = sorted(verified_reused)
        sess["corrupt_reasons"] = corrupt_reasons
        sess["quota_paused"] = quota_paused
        sess["total_new_saved_count"] = len(verified_new)

        recon = reconcile_manifest_delivery(
            locked_items,
            verified_new_ids=sess["verified_new_ids"],
            verified_reused_ids=sess["verified_reused_ids"],
            corrupt_reasons=corrupt_reasons,
        )
        sess["reconciliation"] = recon

        is_blocked = sess["scenario_id"] == "blocked"
        is_cover_only = recon["body_total"] == 0 and recon["cover_total"] > 0
        is_partial_album = sess["scenario_id"] == "album_120" and recon["body_total"] < 120

        # Build & verify real CBZ + ComicInfo.xml ONLY when body is complete (or register readable partial preview!)
        cbz_status = "pending"
        cbz_error = ""
        comic_id = sess.get("comic_id")

        if recon["verified_total"] > 0:
            meta = ComicMetadata(
                title=sess["meta"]["title"],
                series="晴空物语",
                writer="合成演示作者",
                genre="连载漫画",
                tags=["演示样本", "离线校验"],
                language_iso="zh",
                page_count=recon["verified_total"],
            )
            if recon["complete"] and not is_blocked and not is_cover_only and not is_partial_album:
                pkg = repackage_folder(
                    folder_dir,
                    make_cbz=True,
                    make_pdf=False,
                    metadata=meta,
                    output_dir=demo_root,
                    output_name="qingkong_demo_ch12",
                    validate_images=False,
                )
                if pkg.cbz_path:
                    chk = verify_cbz_archive(pkg.cbz_path, expected_pages=recon["verified_total"], require_comicinfo=True)
                    sess["cbz_path"] = str(pkg.cbz_path)
                    sess["cbz_verified"] = bool(chk["ok"])
                    cbz_status = "ok" if chk["ok"] else "failed"
                    cbz_error = chk["error"]

            # Register / update trial comic record so user can click "立即阅读" / "先读已有页" in the REAL Reader!
            rec = self._library.record_comic(
                comic_id=comic_id,
                title=sess["meta"]["title"],
                series_name="晴空物语",
                author="合成演示作者",
                category="连载漫画",
                tags=["30秒演示", "模拟数据", "试用示例"],
                chat="demo_synthetic",
                post_id=None,
                source_url=f"trial://{sess['scenario_id']}/{session_id}",
                folder_path=str(folder_dir),
                cbz_path=sess.get("cbz_path"),
                page_count=0 if is_cover_only else (recon["body_verified"] or recon["verified_total"]),
                cover_count=recon["cover_verified"],
            )
            sess["comic_id"] = rec.id
            sess["recommended_read_page"] = 73 if (recon["complete"] and sess["scenario_id"] == "album_120") else 1

        # Build crisp 3-part completion status & human-first UX copy
        if is_blocked:
            headline = "只看到 2 张主帖封面，未能读取评论区。没有标记整本完成。"
            primary_action = {"id": "check_access", "label": "检查访问权限"}
            secondary_action = {"id": "read_existing", "label": "查看已存封面"}
        elif quota_paused:
            headline = f"已达本轮文件限额（保留已核验 {recon['verified_total']} 项，剩余 {recon['missing_count']} 项待继续）。"
            primary_action = {"id": "lift_quota", "label": "解除本轮限额并继续"}
            secondary_action = {"id": "read_existing", "label": "先读已有页"}
        elif recon["missing_count"] > 0:
            p_list = recon["missing_slots"]
            p_lbl = f"第 {p_list[0]} 页" if len(p_list) == 1 else f"缺失 {len(p_list)} 页"
            headline = f"已核验 {recon['verified_total']}/{recon['expected_total']} 页。{p_lbl}损坏，其余文件已保留。"
            primary_action = {"id": "repair_missing", "label": f"只补{p_lbl}"}
            secondary_action = {"id": "read_existing", "label": "先读已有页"}
        elif is_partial_album:
            headline = f"所选 {recon['body_verified']} 页已核验保存（整本尚缺 {120 - recon['body_verified']} 页，未标为整本完成）。"
            primary_action = {"id": "read_existing", "label": "先读已有页"}
            secondary_action = None
        else:
            headline = (
                f"正文 {recon['body_verified']} 页已核验，复用 {recon['reused_count']} 页，新下 {recon['verified_new_count']} 页。"
                + ("CBZ 已生成。继续读第 73 页。" if sess["cbz_verified"] else "已核验完成，可直接阅读。")
            )
            primary_action = {"id": "open_reader", "label": "立即进入阅读器（第 73 页）" if sess["scenario_id"] == "album_120" else "打开阅读器"}
            secondary_action = None

        sess["delivery_status"] = {
            "source_check": {
                "status": "blocked" if is_blocked else "ok",
                "label": "评论区无权限" if is_blocked else "来源已核对（含双管理员补档）",
            },
            "selected_files": {
                "status": "complete" if recon["complete"] else ("quota_paused" if quota_paused else "incomplete"),
                "verified": recon["verified_total"],
                "expected": recon["expected_total"],
                "reused": recon["reused_count"],
                "new_downloaded": recon["verified_new_count"],
                "missing_slots": recon["missing_slots"],
            },
            "packaging": {
                "cbz_status": cbz_status,
                "cbz_verified": sess["cbz_verified"],
                "cbz_error": cbz_error,
            },
            "full_book_complete": bool(recon["complete"] and not is_blocked and not is_cover_only and not is_partial_album),
            "headline": headline,
            "primary_action": primary_action,
            "secondary_action": secondary_action,
            "repaired_only_count": len(repaired_ids),
            "repaired_item_ids": repaired_ids,
        }
        sess["elapsed_sec"] = time.perf_counter() - t0
        sess["isolated_sandbox"] = self._isolated_sandbox
        sess["writes_real_library"] = not self._isolated_sandbox
        sess["writes_real_jobs"] = False
        return {
            "ok": True,
            "isolated_sandbox": self._isolated_sandbox,
            "writes_real_library": not self._isolated_sandbox,
            "writes_real_jobs": False,
            "session": self._serialize_session(sess),
        }

    def cleanup_session(self, session_id: str) -> Dict[str, Any]:
        """Remove ONLY the files and trial comic record created by this exact demo session."""
        with self._lock:
            sess = self._sessions.pop(session_id, None)
        if sess is None:
            return {
                "ok": True,
                "removed_files": False,
                "removed_comic": False,
                "sandbox_cleaned": True,
                "isolated_sandbox": self._isolated_sandbox,
                "real_library_untouched": self._isolated_sandbox,
                "real_jobs_untouched": True,
            }
        removed_comic = False
        if sess.get("comic_id"):
            try:
                self._library.delete_comic(str(sess["comic_id"]), delete_files=False)
                removed_comic = True
            except Exception:
                pass
        removed_files = False
        wd = sess.get("work_dir")
        if wd:
            p = Path(wd)
            # Strict containment check: ONLY delete inside `.trial_demo`!
            if p.exists() and ".trial_demo" in p.parts:
                shutil.rmtree(p, ignore_errors=True)
                removed_files = True
        return {
            "ok": True,
            "removed_files": removed_files,
            "removed_comic": removed_comic,
            "sandbox_cleaned": True,
            "isolated_sandbox": self._isolated_sandbox,
            "real_library_untouched": self._isolated_sandbox,
            "real_jobs_untouched": True,
        }
