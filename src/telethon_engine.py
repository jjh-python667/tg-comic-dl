from __future__ import annotations

import asyncio
import inspect
import shutil
import sqlite3
import subprocess
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .packager import ImageChecks, download_workspace
from .parser import (
    ARCHIVE_EXTS,
    ARCHIVE_MIMES,
    IMAGE_EXTS,
    NON_IMAGE_MEDIA_EXTS,
    NOVEL_EXTS,
    NOVEL_MIMES,
    SMALL_ANIMATION_MAX_BYTES,
    VIDEO_EXTS,
    ParsedLink,
    _pick_title_from_caption,
    extract_telegraph_urls,
    media_kind_allowed,
    sanitize_filename,
)
from .proxy_detect import normalize_proxy_url, parse_proxy_for_telethon
from .tdl_engine import (
    BYTES_PER_GB,
    DownloadOptions,
    DownloadResult,
    NotLoggedInError,
    QuotaExceededError,
    QuotaGuard,
    SpeedEtaTracker,
    TdlError,
    _clean_and_collect_downloaded_ids,
    _filter_article_urls,
    _is_saved_direct_link,
    _measure_live_dir,
    _media_stage_labels,
    _merge_unique_urls,
    classify_and_package_comic,
)
from .telegraph import download_telegraph_images


TELETHON_RETRY_BACKOFF_BASE = 2.0
TELETHON_DOWNLOAD_TIMEOUT = 120.0
TELETHON_LARGE_DOWNLOAD_TIMEOUT = 1800.0


def has_cryptg() -> bool:
    try:
        import cryptg  # type: ignore  # noqa: F401
        return True
    except ImportError:
        return False


def get_telethon_session_path(project_root: Path) -> Path:
    return project_root / "data" / "telethon_comic"


def has_telethon_session(project_root: Path) -> bool:
    """Allow the engine to try a session even when an offline probe is inconclusive."""
    session = get_telethon_session_path(project_root).with_suffix(".session")
    try:
        return session.is_file() and session.stat().st_size > 0
    except OSError:
        return False


def is_telethon_logged_in(project_root: Path) -> bool:
    """Local session hint only. Server authorization is checked by the downloader."""
    session = get_telethon_session_path(project_root).with_suffix(".session")
    if not has_telethon_session(project_root):
        return False
    try:
        conn = sqlite3.connect(session.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
        try:
            return conn.execute("SELECT 1 FROM sessions WHERE length(auth_key) > 0 LIMIT 1").fetchone() is not None
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return False


def launch_telethon_login_terminal(
    project_root: Path,
    api_id: str,
    api_hash: str,
    proxy: str,
) -> None:
    """Open a console window to interactively log in Telethon (supports phone code & 2FA)."""
    py_exe = project_root / ".venv" / "Scripts" / "python.exe"
    if not py_exe.exists():
        py_exe = Path("python")
    norm_proxy = normalize_proxy_url(proxy)
    session_base = get_telethon_session_path(project_root)
    session_base.parent.mkdir(parents=True, exist_ok=True)

    subprocess.Popen(
        [str(py_exe), "-m", "src.telethon_engine", "--login", "--api-id", api_id,
         "--api-hash", api_hash, "--session", str(session_base), "--proxy", norm_proxy],
        cwd=str(project_root),
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )


def _classify_telethon_msg(msg: Any) -> str:
    if getattr(msg, "sticker", None):
        return "other"
    if getattr(msg, "voice", None):
        return "other"
    if getattr(msg, "photo", None):
        return "image"

    doc = getattr(msg, "document", None)
    file_obj = getattr(msg, "file", None)
    if doc is not None:
        mime = (
            getattr(doc, "mime_type", "") or getattr(file_obj, "mime_type", "") or ""
        ).split(";", 1)[0].strip().lower()
        name = str(getattr(file_obj, "name", "") or "")
        ext = Path(name).suffix.lower() if name else str(getattr(file_obj, "ext", "") or "").lower()
        try:
            size = int(getattr(doc, "size", 0) or getattr(file_obj, "size", 0) or 0)
        except (TypeError, ValueError):
            size = 0

        attrs = getattr(doc, "attributes", None) or []
        has_animated = bool(getattr(msg, "gif", None))
        has_video_attr = bool(getattr(msg, "video", None))
        has_audio_attr = False
        for attr in attrs:
            cls_name = type(attr).__name__.lower()
            if "sticker" in cls_name:
                return "other"
            if "animated" in cls_name:
                has_animated = True
            if "video" in cls_name:
                has_video_attr = True
            if "audio" in cls_name or getattr(attr, "voice", False):
                has_audio_attr = True
            if not name and getattr(attr, "file_name", None):
                name = str(attr.file_name)
                ext = Path(name).suffix.lower()

        if mime.startswith("audio/") or (has_audio_attr and not has_video_attr and not mime.startswith("video/")):
            return "other"

        if mime.startswith("image/"):
            if mime == "image/gif" and has_animated:
                return "other"
            return "image"

        # Novels / ebooks checked before archives so .epub routes to "novel"
        if ext in NOVEL_EXTS or mime in NOVEL_MIMES or mime.startswith("text/plain"):
            return "novel"

        if ext in (ARCHIVE_EXTS - NOVEL_EXTS) or mime in ARCHIVE_MIMES:
            return "archive"

        if mime.startswith("video/") or has_video_attr or ext in VIDEO_EXTS:
            if has_animated:
                if size >= SMALL_ANIMATION_MAX_BYTES:
                    return "video"
                if ext in VIDEO_EXTS and ext != ".mp4" and not getattr(msg, "gif", None):
                    return "video"
                return "other"
            return "video"

        if ext in IMAGE_EXTS and not has_animated:
            return "image"
        return "other"

    if getattr(msg, "gif", None):
        return "other"
    if getattr(msg, "video", None):
        return "video"
    return "none"


def _sender_key_telethon(msg: Any) -> str:
    fid = getattr(msg, "from_id", None)
    if fid is None:
        return "anon_channel"
    for attr, prefix in (("user_id", "user"), ("channel_id", "channel"), ("chat_id", "chat")):
        val = getattr(fid, attr, None)
        if val is not None:
            return f"{prefix}:{val}"
    return "unknown"


def _media_key(msg: Any) -> Optional[Tuple[str, int]]:
    for kind in ("photo", "document"):
        mid = getattr(getattr(msg, kind, None), "id", None)
        if mid:
            return kind, mid
    return None


def _extract_telegraph_urls_from_telethon_msg(msg: Any) -> List[str]:
    found: List[str] = []
    seen: Set[str] = set()

    def _add(val: Any) -> None:
        if not isinstance(val, str) or not val:
            return
        for u in extract_telegraph_urls(val):
            key = u.lower()
            if key not in seen:
                seen.add(key)
                found.append(u)

    _add(getattr(msg, "raw_text", None) or getattr(msg, "message", None))
    entities = getattr(msg, "entities", None) or []
    for ent in entities:
        _add(getattr(ent, "url", None))
    media = getattr(msg, "media", None)
    webpage = getattr(media, "webpage", None) if media is not None else None
    if webpage is not None:
        _add(getattr(webpage, "url", None))
        _add(getattr(webpage, "display_url", None))
    return found


def _extract_inline_button_urls_from_telethon_msg(msg: Any) -> List[str]:
    found: List[str] = []
    seen: Set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str):
            u = val.strip()
            if u and u.lower() not in seen:
                seen.add(u.lower())
                found.append(u)

    buttons = getattr(msg, "buttons", None)
    if buttons:
        try:
            for row in buttons:
                if not row:
                    continue
                for btn in row:
                    _add(getattr(btn, "url", None))
        except TypeError:
            pass

    markup = getattr(msg, "reply_markup", None)
    rows = getattr(markup, "rows", None) if markup is not None else None
    if rows:
        try:
            for row in rows:
                for btn in getattr(row, "buttons", None) or ():
                    _add(getattr(btn, "url", None))
        except TypeError:
            pass
    return found


def _estimate_telethon_expected_bytes(candidates: List[Tuple[Any, str]]) -> Optional[int]:
    if not candidates:
        return None
    total = 0
    for msg, _ in candidates:
        doc = getattr(msg, "document", None)
        file_obj = getattr(msg, "file", None)
        raw_sz = getattr(doc, "size", None) or getattr(file_obj, "size", None) or 0
        try:
            sz = int(raw_sz)
        except (TypeError, ValueError):
            sz = 0
        if sz <= 0:
            return None
        total += sz
    return total if total > 0 else None


async def _async_cancellable_sleep(
    seconds: float,
    cancel_event: Optional[threading.Event],
) -> None:
    if seconds <= 0:
        return
    deadline = time.monotonic() + seconds
    while True:
        if cancel_event and cancel_event.is_set():
            raise TdlError("任务已被用户取消。")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        await asyncio.sleep(min(0.25, remaining))


async def _refresh_telethon_message(
    client: Any,
    entity: Any,
    used_anchor: int,
    msg_id: int,
    *,
    is_main_post: bool = False,
) -> Any:
    if is_main_post:
        try:
            refreshed = await client.get_messages(entity, ids=msg_id)
            if refreshed is not None:
                return refreshed
        except Exception:
            return None
    try:
        async for refreshed in client.iter_messages(
            entity,
            reply_to=used_anchor,
            min_id=msg_id - 1,
            max_id=msg_id + 1,
        ):
            if getattr(refreshed, "id", None) == msg_id:
                return refreshed
    except Exception:
        pass
    try:
        async for refreshed in client.iter_messages(
            entity,
            reply_to=used_anchor,
            offset_id=msg_id + 1,
            limit=3,
        ):
            if getattr(refreshed, "id", None) == msg_id:
                return refreshed
    except Exception:
        pass
    return None


def _supports_progress_callback(fn: Any) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "progress_callback":
            return True
    return False


async def _download_with_telethon_async(
    *,
    project_root: Path,
    link: ParsedLink,
    opts: DownloadOptions,
    log: Callable[[str], None],
    on_progress: Callable[[str, int], None],
    on_page_progress: Optional[Callable[[int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    on_quota_tick: Optional[Callable[[int, int], Optional[str]]] = None,
    quota_guard: Optional[QuotaGuard] = None,
    on_speed_tick: Optional[Callable[[float, Optional[int], int], None]] = None,
) -> DownloadResult:
    from telethon import TelegramClient  # type: ignore
    from telethon.errors import (  # type: ignore
        FileReferenceExpiredError,
        FloodWaitError,
        RPCError,
    )
    from telethon.tl.types import PeerChannel  # type: ignore

    if not opts.telethon_api_id or not opts.telethon_api_hash:
        raise TdlError("使用 Telethon 模式需要先在设置中填写 Telegram api_id 和 api_hash（可在 my.telegram.org 免费申请）。")

    eff_guard: Optional[QuotaGuard] = quota_guard
    if eff_guard is None and (opts.max_download_gb > 0 or opts.max_download_files > 0):
        eff_guard = QuotaGuard.from_options(opts)

    if has_cryptg():
        log("[Telethon] 已启用 cryptg 原生加速解密。")
    else:
        log("[Telethon] 未检测到 cryptg，将使用纯 Python 解密（可安装 cryptg<0.6 提速）。")

    session_base = get_telethon_session_path(project_root)
    session_base.parent.mkdir(parents=True, exist_ok=True)
    proxy_tuple = parse_proxy_for_telethon(opts.proxy)

    client = TelegramClient(
        str(session_base),
        int(opts.telethon_api_id),
        opts.telethon_api_hash.strip(),
        proxy=proxy_tuple,
        flood_sleep_threshold=30,
        connection_retries=5,
        retry_delay=2,
        request_retries=5,
    )

    work_dir = download_workspace(opts.output_dir)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise NotLoggedInError("Telethon 尚未登录，请先点击「登录 Telethon」完成验证。")

        is_saved_direct = _is_saved_direct_link(link)
        allow_telegraph = opts.media_mode in ("all", "comic")

        if is_saved_direct:
            on_progress("连接收藏夹 (Saved Messages) 并读取消息", 12)
            entity = await client.get_entity("me")
            channel_name = "收藏夹"
        else:
            on_progress("连接频道并读取封面", 12)
            if link.is_private:
                try:
                    entity = await client.get_entity(PeerChannel(int(link.chat)))
                except Exception:
                    log("正在刷新对话列表以定位私有频道...")
                    await client.get_dialogs()
                    entity = await client.get_entity(PeerChannel(int(link.chat)))
            else:
                entity = await client.get_entity(link.chat)

            channel_name = (
                getattr(entity, "title", None)
                or getattr(entity, "username", None)
                or link.chat
            )

        post = await client.get_messages(entity, ids=link.post_id)
        if is_saved_direct and post is None:
            raise TdlError(f"在收藏夹中未找到消息 #{link.post_id}，可能已被删除。")

        caption = ""
        cover_msgs = []
        main_post_payload_msgs: List[Tuple[Any, str]] = []
        saved_direct_msgs: List[Tuple[Any, str]] = []
        cover_telegraph_urls: List[str] = []
        cover_inline_btn_urls: List[str] = []
        anchor_ids: List[int] = [link.post_id]
        expected_replies = 0

        if post is not None:
            if getattr(post, "grouped_id", None):
                nearby = await client.get_messages(
                    entity,
                    ids=list(range(max(1, link.post_id - 10), link.post_id + 11)),
                )
                siblings = [m for m in (nearby or []) if m and getattr(m, "grouped_id", None) == post.grouped_id]
                if not any(m.id == post.id for m in siblings):
                    siblings.append(post)
                siblings.sort(key=lambda m: m.id)
            else:
                siblings = [post]

            anchors_with_comments: List[Tuple[int, int]] = []
            for m in siblings:
                if not caption and (getattr(m, "raw_text", None) or "").strip():
                    caption = (m.raw_text or "").strip()
                cover_telegraph_urls = _merge_unique_urls(
                    cover_telegraph_urls,
                    _extract_telegraph_urls_from_telethon_msg(m),
                )
                cover_inline_btn_urls = _merge_unique_urls(
                    cover_inline_btn_urls,
                    _extract_inline_button_urls_from_telethon_msg(m),
                )
                mkind = _classify_telethon_msg(m)
                if is_saved_direct:
                    if media_kind_allowed(
                        mkind,
                        media_mode=opts.media_mode,
                        include_archives=opts.include_archives,
                        only_images_and_comics=opts.only_images_and_comics,
                    ):
                        saved_direct_msgs.append((m, mkind))
                else:
                    if mkind == "image":
                        cover_msgs.append(m)
                    elif mkind in ("video", "novel", "archive") and media_kind_allowed(
                        mkind,
                        media_mode=opts.media_mode,
                        include_archives=opts.include_archives,
                        only_images_and_comics=opts.only_images_and_comics,
                    ):
                        main_post_payload_msgs.append((m, mkind))
                    rep = getattr(m, "replies", None)
                    if rep and getattr(rep, "comments", False):
                        anchors_with_comments.append((getattr(rep, "replies", 0) or 0, m.id))

            if not is_saved_direct:
                anchors_with_comments.sort(key=lambda x: (-x[0], x[1]))
                anchor_ids = [mid for _, mid in anchors_with_comments]
                if anchors_with_comments:
                    expected_replies = anchors_with_comments[0][0]
                for m in siblings:
                    if m.id not in anchor_ids:
                        anchor_ids.append(m.id)

        fallback_title = f"saved_{link.post_id}" if is_saved_direct else f"{link.chat}_{link.post_id}"
        raw_title = opts.custom_title.strip() or _pick_title_from_caption(caption, fallback_title)
        log(f"已识别标题：《{raw_title}》（频道：{channel_name}，媒体模式：{opts.media_mode}）")

        all_replies = []
        used_anchor = link.post_id
        telegraph_urls = list(cover_telegraph_urls) if allow_telegraph else []
        candidates: List[Tuple[Any, str]] = []
        use_main_post_payload = False

        if is_saved_direct:
            use_main_post_payload = True
            candidates = list(saved_direct_msgs)
            if allow_telegraph and not candidates and not telegraph_urls and cover_inline_btn_urls:
                btn_urls = _filter_article_urls(cover_inline_btn_urls)
                if btn_urls:
                    telegraph_urls = btn_urls
                    log(f"[Telethon] 在收藏夹内联按钮中检测到 {len(telegraph_urls)} 个 Telegraph/Teletype 链接，将自动拉取...")
            if not candidates and not telegraph_urls:
                raise TdlError(f"收藏夹消息 #{link.post_id} 中未找到可下载的媒体文件或 Telegraph 链接。")
            log(f"[Telethon] 已从收藏夹定位到 {len(candidates)} 项媒体" + (f"、{len(telegraph_urls)} 个外链" if telegraph_urls else ""))
        else:
            # Pull replies directly via messages.GetReplies (works even without joining private discussion group!)
            on_progress("通过评论接口直连拉取全部消息", 28)
            comment_inline_btn_urls: List[str] = []
            cover_keys = {key for m in cover_msgs if (key := _media_key(m))}
            for aid in anchor_ids:
                # A server cooldown applies to this account, including sibling anchors.
                for attempt in range(2):
                    replies_by_id = {}
                    try:
                        async for m in client.iter_messages(entity, reply_to=aid, reverse=True):
                            if cancel_event and cancel_event.is_set():
                                raise TdlError("任务已被用户取消。")
                            replies_by_id[m.id] = m
                        break
                    except FloodWaitError as exc:
                        wait_s = int(getattr(exc, "seconds", 5) or 5) + 1
                        if attempt:
                            raise TdlError(f"读取评论仍受限，请在 {wait_s} 秒后重试。") from exc
                        log(f"[Telethon] 读取评论触发限流，等待 {wait_s} 秒再读帖子 #{aid}。")
                        await _async_cancellable_sleep(wait_s, cancel_event)
                    except TdlError:
                        raise
                    except Exception as exc:
                        log(f"尝试读取帖子 #{aid} 评论失败：{exc}")
                        replies_by_id.clear()
                        break
                buf = list(replies_by_id.values())
                current = []
                for m in buf:
                    if allow_telegraph:
                        telegraph_urls = _merge_unique_urls(telegraph_urls, _extract_telegraph_urls_from_telethon_msg(m))
                        comment_inline_btn_urls = _merge_unique_urls(
                            comment_inline_btn_urls,
                            _extract_inline_button_urls_from_telethon_msg(m),
                        )
                    kind = _classify_telethon_msg(m)
                    if media_kind_allowed(
                        kind, media_mode=opts.media_mode, include_archives=opts.include_archives,
                        only_images_and_comics=opts.only_images_and_comics,
                    ):
                        current.append((m, kind))
                if cover_keys and current and all(
                    kind == "image" and _media_key(m) in cover_keys for m, kind in current
                ):
                    current = []
                if len(current) > len(candidates) or not all_replies:
                    all_replies, candidates, used_anchor = buf, current, aid
                if ((len(candidates) >= 3 and len(all_replies) >= expected_replies)
                        or (candidates and all(k != "image" for _, k in candidates))):
                    break

            dropped_type = len(all_replies) - len(candidates)

            dropped_uploader = 0
            if opts.only_main_uploader and candidates:
                counts = Counter(_sender_key_telethon(m) for m, _ in candidates)
                if len(counts) > 1:
                    top_sender, top_count = counts.most_common(1)[0]
                    if top_count >= 10 and (top_count / len(candidates)) >= 0.85:
                        kept = []
                        for item in candidates:
                            if _sender_key_telethon(item[0]) == top_sender:
                                kept.append(item)
                            else:
                                dropped_uploader += 1
                        candidates = kept

            candidates.sort(key=lambda item: item[0].id)

            # Inline-button chained link fallback when there is no direct comment media and no Telegraph URL in text
            if allow_telegraph and len(candidates) <= 2 and all(k == "image" for _, k in candidates):
                btn_candidates = _merge_unique_urls(cover_inline_btn_urls, comment_inline_btn_urls)
                btn_article_urls = _filter_article_urls(btn_candidates)
                if btn_article_urls:
                    telegraph_urls = _merge_unique_urls(telegraph_urls, btn_article_urls)
                    log(f"[Telethon] 在帖子内联按钮中检测到 {len(telegraph_urls)} 个 Telegraph/Teletype 漫画链接，将自动拉取...")

            if (main_post_payload_msgs and not telegraph_urls
                    and len(candidates) <= 2 and all(k == "image" for _, k in candidates)):
                use_main_post_payload = True
                candidates = list(main_post_payload_msgs)
                log(f"[Telethon] 检测到主贴包含 {len(candidates)} 项视频/小说/文件，优先下载主贴内容...")

            if not candidates and not telegraph_urls:
                if not all_replies:
                    raise TdlError("评论区没有找到任何消息、媒体或 Telegraph 链接。")
                raise TdlError("过滤后没有剩余可下载的媒体文件。")

            if not use_main_post_payload:
                log(
                    f"评论区共 {len(all_replies)} 条消息 -> 保留 {len(candidates)} 项媒体"
                    f"（过滤杂项 {dropped_type}，过滤路人图 {dropped_uploader}"
                    + (f"，Telegraph 链接 {len(telegraph_urls)} 个" if telegraph_urls else "")
                    + "）"
                )

        # Pre-download quota check & ascending file-count truncation
        truncated_by_quota = False
        truncated_reason = ""
        quota_stopped = False
        quota_reason = ""

        if eff_guard is not None and eff_guard.enforce_live:
            rem_bytes = eff_guard.remaining_bytes()
            if rem_bytes is not None and rem_bytes <= 0:
                pre_reason = eff_guard.check_totals(eff_guard.base_bytes, eff_guard.base_files) or "已达到容量上限"
                raise QuotaExceededError(pre_reason, downloaded_bytes=0, downloaded_files=0)
            rem_files = eff_guard.remaining_files()
            if rem_files is not None and candidates:
                if rem_files <= 0:
                    pre_reason = (
                        eff_guard.check_totals(eff_guard.base_bytes, eff_guard.base_files)
                        or f"已达到文件数上限（上限 {eff_guard.max_download_files} 项）"
                    )
                    raise QuotaExceededError(pre_reason, downloaded_bytes=0, downloaded_files=0)
                if rem_files < len(candidates):
                    log(
                        f"[Telethon] 根据自动停止设置（上限 {eff_guard.max_download_files} 张/个），"
                        f"本次截取前 {rem_files} 项下载（原共 {len(candidates)} 项）..."
                    )
                    candidates = candidates[:rem_files]
                    truncated_by_quota = True
                    truncated_reason = (
                        f"已达到文件数上限（{eff_guard.base_files + rem_files} 项 / 上限 {eff_guard.max_download_files} 项）"
                    )

        raw_comments_dir = work_dir / "raw_comments"
        raw_comments_dir.mkdir(parents=True, exist_ok=True)

        image_checks = ImageChecks()
        staging = work_dir / "in_progress"
        staging.mkdir()
        done_ids: Set[int] = set()
        total_count = len(candidates)
        expected_total = total_count
        source_kind = (
            "saved_messages"
            if is_saved_direct
            else ("telegram_post" if use_main_post_payload else "telegram")
        )
        telegraph_author_hint = ""
        telegraph_title_hint = ""

        batch_img = sum(1 for _, k in candidates if k == "image")
        batch_vid = sum(1 for _, k in candidates if k == "video")
        batch_nov = sum(1 for _, k in candidates if k == "novel")
        batch_arc = sum(1 for _, k in candidates if k == "archive")
        stage_prefix, unit_label = _media_stage_labels(
            batch_img,
            batch_vid,
            batch_nov,
            batch_arc,
            is_main_post=use_main_post_payload,
        )
        if is_saved_direct:
            stage_prefix = "正在下载收藏夹媒体" if (batch_vid or batch_nov or batch_arc) else "正在下载收藏夹漫画"

        completed_bytes = 0
        in_flight_bytes: Dict[int, int] = {}
        quota_stop_event = threading.Event()
        quota_reason_box: List[str] = []
        supports_prog_cb = _supports_progress_callback(client.download_media)
        expected_total_bytes = _estimate_telethon_expected_bytes(candidates)
        speed_tracker = (
            SpeedEtaTracker(
                expected_total_bytes=expected_total_bytes,
                expected_total_items=total_count,
            )
            if on_speed_tick is not None
            else None
        )
        last_speed_emit = [0.0]

        def _emit_speed(cur_bytes: int, cur_files: int, *, force: bool = False) -> None:
            if on_speed_tick is None or speed_tracker is None:
                return
            now_ts = time.monotonic()
            if not force and (now_ts - last_speed_emit[0]) < 0.2:
                return
            last_speed_emit[0] = now_ts
            try:
                spd, eta, b_so_far = speed_tracker.update(
                    cur_bytes,
                    cur_files,
                    expected_total_bytes=expected_total_bytes,
                    expected_total_items=total_count,
                )
                on_speed_tick(spd, eta, b_so_far)
            except Exception:
                pass

        file_cap_bounded = bool(
            eff_guard is not None
            and eff_guard.enforce_live
            and eff_guard.remaining_files() is not None
            and len(candidates) <= (eff_guard.remaining_files() or 0)
        )

        def _check_live_quota(
            mid: Optional[int] = None,
            received: Optional[int] = None,
            *,
            force_speed: bool = False,
        ) -> Optional[str]:
            if mid is not None and received is not None:
                in_flight_bytes[mid] = max(0, int(received))
            if quota_stop_event.is_set():
                return quota_reason_box[0] if quota_reason_box else "已达到自动停止上限"
            cur_bytes = completed_bytes + sum(in_flight_bytes.values())
            cur_files = len(done_ids)
            _emit_speed(cur_bytes, cur_files, force=force_speed)
            reason: Optional[str] = None
            if eff_guard is not None:
                reason = eff_guard.tick(cur_bytes, cur_files, check_files=not file_cap_bounded)
            if not reason and on_quota_tick is not None and (eff_guard is None or on_quota_tick != eff_guard.tick):
                try:
                    reason = on_quota_tick(cur_bytes, cur_files)
                except Exception:
                    reason = None
            if reason:
                if not quota_reason_box:
                    quota_reason_box.append(reason)
                quota_stop_event.set()
                return reason
            return None

        def _make_target_path(msg: Any, kind: str) -> Path:
            default_ext = {"video": ".mp4", "novel": ".txt", "archive": ".zip"}.get(kind, ".jpg")
            default_stem = {"video": "video", "novel": "novel", "archive": "file"}.get(kind, "page")
            ext = default_ext
            orig_name = default_stem
            if getattr(msg, "file", None):
                if getattr(msg.file, "name", None):
                    p_name = Path(str(msg.file.name))
                    if p_name.stem:
                        orig_name = p_name.stem
                    if p_name.suffix:
                        ext = p_name.suffix.lower()
                if getattr(msg.file, "ext", None) and ext == default_ext:
                    ext = str(msg.file.ext)
            if ext.lower() not in IMAGE_EXTS | NON_IMAGE_MEDIA_EXTS:
                ext = default_ext
            return staging / f"{msg.id}_{sanitize_filename(orig_name, fallback=default_stem)}{ext}"

        # A FloodWait applies to the client, including queued items and the
        # second pass. Concurrent responses may extend, never shorten, the wait.
        flood_until = 0.0

        async def _wait_for_flood() -> None:
            while flood_until > time.monotonic():
                deadline = flood_until
                await _async_cancellable_sleep(deadline - time.monotonic(), cancel_event)
                if deadline == flood_until:
                    return

        async def _dl_one(
            msg: Any,
            kind: str,
            *,
            max_attempts: int = 3,
        ) -> Tuple[Any, bool, str]:
            nonlocal completed_bytes, flood_until
            if cancel_event and cancel_event.is_set():
                return msg, False, "cancelled"
            if _check_live_quota():
                return msg, False, "quota"

            target_path = _make_target_path(msg, kind)
            cur_msg = msg
            last_err = ""
            dl_timeout = TELETHON_LARGE_DOWNLOAD_TIMEOUT if kind in ("video", "novel", "archive") else TELETHON_DOWNLOAD_TIMEOUT

            def _prog_cb(received: int, _total: int) -> None:
                if cancel_event and cancel_event.is_set():
                    raise TdlError("任务已被用户取消。")
                stop_r = _check_live_quota(int(msg.id), int(received))
                if stop_r and not (_total and received == _total and eff_guard
                                   and eff_guard.current_bytes + eff_guard.base_bytes == eff_guard.max_bytes):
                    raise QuotaExceededError(stop_r)

            for attempt in range(1, max(1, max_attempts) + 1):
                if cancel_event and cancel_event.is_set():
                    return msg, False, "cancelled"
                if _check_live_quota():
                    return msg, False, "quota"

                # Remove any stale 0-byte or partial file from a previous attempt
                if target_path.exists():
                    try:
                        target_path.unlink()
                    except OSError:
                        pass

                try:
                    await _wait_for_flood()
                    if cancel_event and cancel_event.is_set():
                        return msg, False, "cancelled"
                    if _check_live_quota():
                        return msg, False, "quota"
                    dl_kwargs: Dict[str, Any] = {"file": str(target_path)}
                    if supports_prog_cb and (cancel_event or eff_guard or on_quota_tick or on_speed_tick):
                        dl_kwargs["progress_callback"] = _prog_cb
                    saved = await asyncio.wait_for(
                        client.download_media(cur_msg, **dl_kwargs),
                        timeout=dl_timeout,
                    )
                    in_flight_bytes.pop(int(msg.id), None)
                    actual_path = Path(saved) if saved else target_path
                    if actual_path.resolve().parent != staging.resolve():
                        raise OSError("下载路径超出临时目录")
                    if not actual_path.exists() or actual_path.stat().st_size <= 0:
                        if actual_path.exists():
                            try:
                                actual_path.unlink()
                            except OSError:
                                pass
                        raise OSError("下载文件为空 (0 字节)")

                    if actual_path.suffix.lower() not in NON_IMAGE_MEDIA_EXTS:
                        ok, _norm_ext, _, reason = image_checks.inspect(actual_path)
                        if not ok:
                            try:
                                actual_path.unlink()
                            except OSError:
                                pass
                            raise OSError(f"图片校验失败: {reason}")

                    file_size = actual_path.stat().st_size
                    actual_path.replace(raw_comments_dir / actual_path.name)
                    completed_bytes += file_size
                    done_ids.add(int(msg.id))
                    cur_done = len(done_ids)
                    pct = 35 + int(47 * min(cur_done, total_count) / max(total_count, 1))
                    on_progress(f"{stage_prefix} ({cur_done}/{total_count} {unit_label})", pct)
                    if on_page_progress:
                        on_page_progress(cur_done, total_count)
                    if cur_done % 5 == 0 or cur_done == total_count:
                        log(f"[Telethon] 进度 {cur_done}/{total_count}")
                    _check_live_quota(force_speed=True)
                    return msg, True, ""

                except QuotaExceededError as exc:
                    in_flight_bytes.pop(int(msg.id), None)
                    if target_path.exists():
                        try:
                            target_path.unlink()
                        except OSError:
                            pass
                    if not quota_reason_box:
                        quota_reason_box.append(exc.reason)
                    quota_stop_event.set()
                    return msg, False, "quota"

                except FloodWaitError as exc:
                    in_flight_bytes.pop(int(msg.id), None)
                    wait_s = int(getattr(exc, "seconds", 5) or 5) + 1
                    last_err = f"FloodWait({wait_s}s)"
                    log(f"[Telethon] 触发限流，等待 {wait_s}s 后重试 #{msg.id} (第 {attempt}/{max_attempts} 次)...")
                    flood_until = max(flood_until, time.monotonic() + wait_s)

                except FileReferenceExpiredError:
                    in_flight_bytes.pop(int(msg.id), None)
                    last_err = "FileReferenceExpired"
                    log(f"[Telethon] #{msg.id} 文件引用过期，正在刷新消息...")
                    refreshed = await _refresh_telethon_message(
                        client,
                        entity,
                        used_anchor,
                        int(msg.id),
                        is_main_post=use_main_post_payload,
                    )
                    if refreshed is not None:
                        cur_msg = refreshed
                    elif attempt >= max_attempts:
                        return msg, False, last_err

                except (TimeoutError, asyncio.TimeoutError, OSError, RPCError) as exc:
                    in_flight_bytes.pop(int(msg.id), None)
                    last_err = f"{type(exc).__name__}: {exc}"
                    if target_path.exists():
                        try:
                            target_path.unlink()
                        except OSError:
                            pass
                    if attempt < max_attempts and not quota_stop_event.is_set():
                        backoff = TELETHON_RETRY_BACKOFF_BASE * (2 ** (attempt - 1))
                        log(
                            f"[Telethon] #{msg.id} 下载失败（第 {attempt}/{max_attempts} 次），"
                            f"{backoff:.1f}s 后重试：{last_err}"
                        )
                        await _async_cancellable_sleep(backoff, cancel_event)

                except TdlError:
                    in_flight_bytes.pop(int(msg.id), None)
                    raise
                except Exception as exc:
                    in_flight_bytes.pop(int(msg.id), None)
                    last_err = f"{type(exc).__name__}: {exc}"
                    if attempt < max_attempts and not quota_stop_event.is_set():
                        backoff = TELETHON_RETRY_BACKOFF_BASE * (2 ** (attempt - 1))
                        await _async_cancellable_sleep(backoff, cancel_event)

            return msg, False, last_err

        async def _run_pass(items: List[Tuple[Any, str]], workers: int, attempts: int) -> List[Any]:
            # Keep only worker-count coroutines alive, including for long albums.
            remaining = iter(enumerate(items))
            results: List[Any] = [None] * len(items)

            async def worker() -> None:
                for idx, (msg, kind) in remaining:
                    if quota_stop_event.is_set() or (cancel_event and cancel_event.is_set()):
                        return
                    try:
                        results[idx] = await _dl_one(msg, kind, max_attempts=attempts)
                    except Exception as exc:
                        results[idx] = exc

            await asyncio.gather(*(worker() for _ in range(min(workers, len(items)))))
            return results

        if candidates:
            on_progress(f"{stage_prefix} (0/{total_count} {unit_label})", 35)
            if on_page_progress:
                on_page_progress(0, total_count)
            _emit_speed(0, 0, force=True)

            concurrency = max(1, min(6, opts.limit or opts.threads or 4))
            if (eff_guard is not None and eff_guard.enforce_live and eff_guard.max_bytes > 0) or (
                eff_guard is None and on_quota_tick is not None
            ):
                concurrency = 1
            elif batch_vid > 0 or batch_arc > 0:
                concurrency = min(2, concurrency)

            pass1_results = await _run_pass(candidates, concurrency, 3)
            if cancel_event and cancel_event.is_set():
                raise TdlError("任务已被用户取消。")

            if quota_reason_box:
                quota_stopped = True
                quota_reason = quota_reason_box[0]
                log(f"[Telethon] 已达到自动停止上限：{quota_reason}，已保留已完成的完整文件。")

            if not quota_stopped:
                failed_items: List[Tuple[Any, str]] = []
                for (orig_msg, orig_kind), res in zip(candidates, pass1_results):
                    if isinstance(res, Exception):
                        log(f"[Telethon] #{orig_msg.id} 首轮异常：{res}")
                        failed_items.append((orig_msg, orig_kind))
                    else:
                        _, ok, err_reason = res
                        if not ok and err_reason != "quota":
                            log(f"[Telethon] #{orig_msg.id} 首轮未成功：{err_reason}")
                            failed_items.append((orig_msg, orig_kind))

                # Cleanup pass for any items that failed during pass 1
                if failed_items:
                    log(f"[Telethon] 检测到 {len(failed_items)} 项首轮失败，正在以低并发进行补漏重试...")
                    pass2_results = await _run_pass(failed_items, min(2, concurrency), 2)
                    if cancel_event and cancel_event.is_set():
                        raise TdlError("任务已被用户取消。")
                    if quota_reason_box:
                        quota_stopped = True
                        quota_reason = quota_reason_box[0]
                    else:
                        still_failed = 0
                        for (orig_msg, _), res in zip(failed_items, pass2_results):
                            if isinstance(res, Exception) or not res[1]:
                                still_failed += 1
                        if still_failed:
                            log(
                                f"[Telethon] 补漏重试完成：仍有 {still_failed} 项未能下载"
                                f"（已成功 {len(done_ids)}/{total_count} 项）。"
                            )
                        else:
                            log(f"[Telethon] 补漏重试全部成功！共 {total_count} 项完整落盘。")

        downloaded_ids = done_ids
        valid_comment_files = list(raw_comments_dir.iterdir())

        if truncated_by_quota and not quota_stopped and valid_comment_files:
            quota_stopped = True
            quota_reason = truncated_reason
            if eff_guard is not None:
                eff_guard.mark_triggered(truncated_reason)

        # Telegraph fallback/supplement when comment media is empty or sparse (< 3)
        should_fetch_telegraph = (
            not quota_stopped
            and bool(telegraph_urls)
            and (
                (is_saved_direct and not valid_comment_files)
                or (not is_saved_direct and not use_main_post_payload and len(valid_comment_files) < 3)
            )
        )
        if should_fetch_telegraph:
            on_progress("正在解析并下载 Telegraph 漫画图片", 65)
            log(f"[Telethon] 开始拉取 {len(telegraph_urls)} 个 Telegraph 漫画页面...")
            start_idx = (max(downloaded_ids) + 1) if downloaded_ids else 1
            base_done = len(valid_comment_files)
            base_bytes_now, _ = _measure_live_dir(raw_comments_dir)

            def _tgph_progress(done: int, total: int) -> None:
                cur_done = base_done + done
                cur_total = base_done + total
                pct = 60 + int(22 * min(cur_done, cur_total) / max(cur_total, 1))
                on_progress(f"正在下载 Telegraph 漫画 ({cur_done}/{cur_total} 页)", pct)
                if on_page_progress:
                    on_page_progress(cur_done, cur_total)

            loop = asyncio.get_running_loop()
            tgph_stats = await loop.run_in_executor(
                None,
                lambda: download_telegraph_images(
                    telegraph_urls,
                    raw_comments_dir,
                    proxy=opts.proxy,
                    concurrency=max(2, min(8, opts.limit or 4)),
                    retries=3,
                    start_index=start_idx,
                    log=log,
                    on_progress=_tgph_progress,
                    cancel_event=cancel_event,
                    on_quota_tick=on_quota_tick,
                    quota_guard=eff_guard,
                    base_bytes=base_bytes_now,
                    base_files=base_done,
                    image_checks=image_checks,
                ),
            )
            if tgph_stats.quota_stopped:
                quota_stopped = True
                quota_reason = tgph_stats.quota_reason
            if not tgph_stats.downloaded_images and not quota_stopped:
                raise TdlError("Telegraph 正文下载失败，已阻止仅保存预览图。")
            if tgph_stats.downloaded_images > 0:
                source_kind = "telegram+telegraph" if valid_comment_files else "telegraph"
                expected_total = len(candidates) + tgph_stats.expected_images
                if tgph_stats.authors:
                    telegraph_author_hint = tgph_stats.authors[0]
                if tgph_stats.titles:
                    telegraph_title_hint = tgph_stats.titles[0]
                _, valid_comment_files, _ = _clean_and_collect_downloaded_ids(
                    raw_comments_dir,
                    log=log, image_checks=image_checks,
                )

        if quota_stopped and not valid_comment_files:
            raise QuotaExceededError(
                quota_reason or "已达到自动停止上限",
                downloaded_bytes=max(completed_bytes, eff_guard.current_bytes if eff_guard else 0),
                downloaded_files=0,
            )

        if not valid_comment_files:
            raise TdlError("未成功下载任何有效媒体文件，已阻止只保存开头封面图。")

        if raw_title == fallback_title and telegraph_title_hint and not opts.custom_title.strip():
            raw_title = telegraph_title_hint

        raw_cover_dir: Optional[Path] = None
        if eff_guard and eff_guard.enforce_live:
            cover_msgs = cover_msgs[:eff_guard.remaining_files()]
        if not quota_stopped and opts.include_cover and cover_msgs:
            on_progress("下载开头封面图", 84)
            raw_cover_dir = work_dir / "raw_cover"
            raw_cover_dir.mkdir(parents=True, exist_ok=True)
            body_bytes, body_files = _measure_live_dir(raw_comments_dir)

            def cover_progress(received: int, total: int) -> None:
                if cancel_event and cancel_event.is_set():
                    raise TdlError("任务已被用户取消。")
                if eff_guard and eff_guard.tick(body_bytes + received, body_files, check_files=False):
                    raise QuotaExceededError(eff_guard.reason)

            for cm in cover_msgs:
                if cancel_event and cancel_event.is_set():
                    raise TdlError("任务已被用户取消。")
                target = staging / f"{cm.id}_cover.jpg"
                kwargs = {"progress_callback": cover_progress} if supports_prog_cb else {}
                try:
                    await _wait_for_flood()
                    await asyncio.wait_for(client.download_media(cm, file=str(target), **kwargs), timeout=60.0)
                    body_bytes += target.stat().st_size
                    target.replace(raw_cover_dir / target.name)
                    body_files += 1
                    if eff_guard and eff_guard.tick(body_bytes, body_files, check_files=False):
                        quota_stopped, quota_reason = True, eff_guard.reason
                        break
                except QuotaExceededError as exc:
                    quota_stopped, quota_reason = True, exc.reason
                    break
                except FloodWaitError as exc:
                    log(f"[Telethon] 下载封面触发限流，跳过其余封面：{exc}")
                    break
                except TdlError:
                    raise
                except Exception as exc:
                    log(f"[Telethon] 封面图 #{cm.id} 下载跳过（不影响正文）：{exc}")

        if on_speed_tick is not None:
            try:
                final_b, _ = _measure_live_dir(raw_comments_dir)
                if raw_cover_dir:
                    cov_b, _ = _measure_live_dir(raw_cover_dir)
                    final_b += cov_b
                on_speed_tick(0.0, None, final_b)
            except Exception:
                pass

        on_progress("智能分类并整理文件", 90)
        result = classify_and_package_comic(
            project_root=project_root,
            link=link,
            opts=opts,
            raw_title=raw_title,
            caption=caption,
            channel=str(channel_name),
            raw_comments_dir=raw_comments_dir,
            raw_cover_dir=raw_cover_dir,
            source_kind=source_kind,
            engine_used="telethon",
            image_checks=image_checks,
            expected_pages=expected_total or len(valid_comment_files),
            downloaded_pages=len(valid_comment_files),
            author_hint=telegraph_author_hint,
            log=log,
            quota_stopped=quota_stopped,
            quota_reason=quota_reason,
        )
        if (not quota_stopped and source_kind == "telegram" and batch_img
                and not result.incomplete_reason
                and expected_replies > len(all_replies)):
            result.incomplete_reason = "评论区导出数量不足，可能有遗漏，请核对正文并重试。"
        if should_fetch_telegraph and tgph_stats.failed_pages and not quota_stopped:
            result.incomplete_reason = f"有 {tgph_stats.failed_pages} 个 Telegraph 页面无法读取，请重试。"
        if result.incomplete_reason:
            on_progress("下载不完整，可重试", 100)
            log(result.incomplete_reason)
        elif quota_stopped:
            gb_val = result.downloaded_bytes / BYTES_PER_GB
            gb_str = f"{gb_val:.2f}" if gb_val >= 0.01 else f"{gb_val:.4f}"
            on_progress(f"已达上限自动停止（已保存 {result.saved_item_count} 项 / {gb_str} GB）", 100)
            log(f"已达上限自动停止！《{result.title}》已保存 {result.saved_item_count} 项（{quota_reason}）")
        else:
            total_pages = result.cover_count + result.image_count
            on_progress("下载完成", 100)
            log(
                f"全部完成！《{result.title}》共 {total_pages} 页"
                f"（开头封面 {result.cover_count} 张 + 正文 {result.image_count} 页"
                + (f" + 视频 {result.video_count} 个" if result.video_count else "")
                + (f" + 小说 {result.novel_count} 本" if result.novel_count else "")
                + (f" + 附件 {result.attachment_count} 个" if result.attachment_count and not (result.video_count or result.novel_count) else "")
                + "）"
                + (
                    f" -> 已归类至「{result.classification.category}」"
                    if result.classification
                    else ""
                )
            )
        return result
    finally:
        try:
            await client.disconnect()
        except Exception as exc:
            log(f"[Telethon] 断开连接时出错：{exc}")
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)


def download_comic_with_telethon(
    *,
    project_root: Path,
    link: ParsedLink,
    opts: DownloadOptions,
    log: Callable[[str], None],
    on_progress: Callable[[str, int], None],
    on_page_progress: Optional[Callable[[int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    on_quota_tick: Optional[Callable[[int, int], Optional[str]]] = None,
    quota_guard: Optional[QuotaGuard] = None,
    on_speed_tick: Optional[Callable[[float, Optional[int], int], None]] = None,
) -> DownloadResult:
    return asyncio.run(
        _download_with_telethon_async(
            project_root=project_root,
            link=link,
            opts=opts,
            log=log,
            on_progress=on_progress,
            on_page_progress=on_page_progress,
            cancel_event=cancel_event,
            on_quota_tick=on_quota_tick,
            quota_guard=quota_guard,
            on_speed_tick=on_speed_tick,
        )
    )


def _interactive_login_cli() -> None:
    import argparse
    from telethon import TelegramClient  # type: ignore

    ap = argparse.ArgumentParser()
    ap.add_argument("--login", action="store_true")
    ap.add_argument("--api-id", required=True)
    ap.add_argument("--api-hash", required=True)
    ap.add_argument("--session", required=True)
    ap.add_argument("--proxy", default="")
    args = ap.parse_args()

    proxy_tuple = parse_proxy_for_telethon(args.proxy)
    print(f"使用代理：{args.proxy or '直连'}")
    print("请按提示输入带国际区号的手机号（如 +8613800138000）及 Telegram 验证码：")

    async def _run() -> None:
        client = TelegramClient(
            args.session,
            int(args.api_id),
            args.api_hash.strip(),
            proxy=proxy_tuple,
            flood_sleep_threshold=30,
        )
        await client.start()
        me = await client.get_me()
        print(f"\n登录成功！当前账号：{me.first_name or ''} (@{me.username or me.id})")
        await client.disconnect()

    asyncio.run(_run())


if __name__ == "__main__":
    _interactive_login_cli()
