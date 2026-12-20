from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional, Sequence

from .tdl_engine import BYTES_PER_GB

_PRIVATE_PATTERNS = (
    (re.compile(r"https?://(?:t\.me|telegram\.me|telegram\.dog|telegra\.ph|graph\.org|teletype\.in)/\S+", re.IGNORECASE), "[已脱敏链接]"),
    (re.compile(r"tg://\S+", re.IGNORECASE), "[已脱敏深链]"),
    (re.compile(r"@[A-Za-z0-9_]{3,32}"), "[已脱敏频道/用户]"),
    (re.compile(r"(?<!\d)-100\d{7,15}(?!\d)"), "[已脱敏私有频道ID]"),
    (re.compile(r"(?:\+\d{1,3}[-\s]?)?\b1[3-9]\d{9}\b|\+\d{8,15}"), "[已脱敏手机号]"),
    (re.compile(r"[A-Za-z]:[\\/][^\s\"'<>|]+"), "[已脱敏本机路径]"),
    (re.compile(r"\\\\[^\s\"'<>|]+"), "[已脱敏网络路径]"),
    (re.compile(r"/(?:Users|home|mnt|var|tmp|opt|etc)/[^\s\"'<>|]+"), "[已脱敏路径]"),
    (re.compile(r"(?:socks5h?|socks4|https?)://[^\s\"']+", re.IGNORECASE), "[已脱敏代理]"),
    (re.compile(r"(?i)(?:api_hash|api_id|bot_token|session|password|passwd|secret|token|phone)\s*[:=]\s*[^\s,;'\"]+"), "[已脱敏凭证]"),
)

_FORBIDDEN_EXPORT_KEYS = {
    "chat",
    "chat_key",
    "channel",
    "channel_id",
    "url",
    "source_url",
    "author",
    "output_dir",
    "library_root",
    "local_path",
    "proxy",
    "session",
    "account",
    "phone",
    "phone_number",
    "api_id",
    "api_hash",
    "telethon_api_id",
    "telethon_api_hash",
    "token",
    "password",
    "thumb",
    "avatar",
}


def redact_sensitive_text(text: str) -> str:
    out = str(text or "")
    for pat, repl in _PRIVATE_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _scan_leaks(text: str) -> List[str]:
    found: List[str] = []
    for pat, label in _PRIVATE_PATTERNS:
        if pat.search(text or ""):
            found.append(label)
    return found


def build_redacted_rule_template(
    rules: Sequence[Dict[str, Any]],
    *,
    template_name: str = "我的纸飞机筛选规则模板",
) -> Dict[str, Any]:
    """
    Section 10 #4 / T23: Export strictly redacted rule templates with full plain-text preview before user saves.
    Strips accounts, phones, channel names/IDs, message links, authors, private titles, thumbnails, avatars, local paths, sessions, and proxies.
    """
    clean_rules: List[Dict[str, Any]] = []
    stripped_keys: List[str] = []
    for idx, r in enumerate(rules, 1):
        actions = r.get("actions") if isinstance(r.get("actions"), dict) else {}
        safe_actions = {}
        for k, v in actions.items():
            kl = str(k).lower()
            if kl in _FORBIDDEN_EXPORT_KEYS:
                if kl not in stripped_keys:
                    stripped_keys.append(kl)
                continue
            if isinstance(v, str):
                safe_actions[k] = redact_sensitive_text(v)
            elif isinstance(v, list):
                safe_actions[k] = [redact_sensitive_text(str(x)) for x in v]
            elif isinstance(v, dict):
                safe_actions[k] = {
                    sk: redact_sensitive_text(str(sv)) if isinstance(sv, str) else sv
                    for sk, sv in v.items()
                    if str(sk).lower() not in _FORBIDDEN_EXPORT_KEYS
                }
            else:
                safe_actions[k] = v
        clean_rules.append(
            {
                "slot": f"示例来源 #{idx}",
                "enabled": bool(r.get("enabled", True)),
                "actions": safe_actions,
            }
        )

    redacted_fields = sorted(
        set(
            [
                "account",
                "phone",
                "session",
                "proxy",
                "channel_url",
                "channel_id",
                "local_path",
                "thumbnail",
                "avatar",
                *stripped_keys,
            ]
        )
    )
    payload = {
        "format": "tg-comic-dl-redacted-rules",
        "version": 1,
        "template_name": redact_sensitive_text(template_name),
        "exported_at": time.strftime("%Y-%m-%d"),
        "privacy_guarantee": "已移除账号/手机号、会话、频道名与链接、作者、私有标题、缩略图、头像、本机路径与代理凭证。",
        "redacted_fields": redacted_fields,
        "rules": clean_rules,
    }
    preview_text = _format_rule_preview_markdown(payload)
    leaks = _scan_leaks(preview_text)
    return {
        "ok": True,
        "payload": payload,
        "preview_text": preview_text,
        "redacted_fields": redacted_fields,
        "privacy_verified": len(leaks) == 0,
        "leaks_detected": len(leaks),
    }


def _format_rule_preview_markdown(payload: Dict[str, Any]) -> str:
    lines = [
        f"# {payload['template_name']}",
        f"> {payload['privacy_guarantee']}",
        f"- 导出日期：{payload['exported_at']}",
        f"- 包含规则数：{len(payload['rules'])} 条",
        "",
    ]
    for r in payload["rules"]:
        lines.append(f"- **{r['slot']}**（{'启用' if r['enabled'] else '已停用'}）：`{r['actions']}`")
    return "\n".join(lines)


def build_redacted_achievement_card(
    *,
    reused_files: int,
    repaired_items: int,
    saved_bytes: int,
    added_works: int,
) -> Dict[str, Any]:
    """Build a strictly factual, zero-PII local achievement card preview (no auto-upload, no fake estimates)."""
    mib = saved_bytes / (1024 * 1024) if saved_bytes > 0 else 0.0
    gb = saved_bytes / BYTES_PER_GB if saved_bytes > 0 else 0.0
    size_str = f"{gb:.2f} GiB" if gb >= 1.0 else (f"{mib:.1f} MiB" if mib > 0 else "0 B（无估算）")
    card = {
        "format": "tg-comic-dl-local-card",
        "privacy_note": "仅含脱敏计数，不含任何频道、标题、路径、缩略图或账号信息。",
        "reused_files": max(0, int(reused_files)),
        "repaired_items": max(0, int(repaired_items)),
        "verified_saved_bytes": max(0, int(saved_bytes)),
        "verified_saved_label": size_str,
        "added_works": max(0, int(added_works)),
    }
    preview_md = (
        "【纸飞机资源下载器 · 本地整理记录（已脱敏）】\n"
        f"- 核验复用文件：{card['reused_files']} 项\n"
        f"- 精准补取缺页/失败项：{card['repaired_items']} 项\n"
        f"- 实测节省重复下载流量：{card['verified_saved_label']}\n"
        f"- 本次新增入库作品：{card['added_works']} 部\n"
        "（本卡片不含任何频道名、链接、私有标题、本机路径或账号信息）"
    )
    return {"ok": True, "card": card, "preview_text": preview_md}


def translate_error_to_actionable(
    raw_error: str,
    *,
    verified_count: int = 0,
    expected_count: int = 0,
    missing_slots: Sequence[int] = (),
) -> Dict[str, Any]:
    """Section 05 #8: Translate raw technical errors into clear 4-part human diagnostics with real recovery actions."""
    msg = str(raw_error or "").strip()
    low = msg.lower()

    kept_note = f"已核验并保留 {verified_count} 项完整文件，未覆盖旧版本。" if verified_count > 0 else "当前尚未覆盖任何已有文件。"
    miss_note = (
        f"尚缺 {len(missing_slots)} 项（位置：{', '.join(str(x) for x in missing_slots[:6])}）"
        if missing_slots
        else (f"还差 {max(0, expected_count - verified_count)} 项未完成" if expected_count > verified_count else "无已知缺页")
    )

    if any(k in low for k in ("not logged", "未登录", "auth_key", "session", "重新授权")):
        return {
            "category": "auth_expired",
            "what_happened": "Telegram 会话未授权或已过期。",
            "what_is_safe": kept_note + " 已粘贴的链接与勾选清单已保留，无需重新输入。",
            "what_is_missing": miss_note,
            "next_actions": [{"id": "login_qr", "label": "扫码重新授权并回到原任务"}],
        }
    if any(k in low for k in ("floodwait", "flood_wait", "限流", "too many requests")):
        return {
            "category": "rate_limited",
            "what_happened": "触发 Telegram 服务端频率限制（FloodWait），已按要求暂停当前账号请求。",
            "what_is_safe": kept_note,
            "what_is_missing": miss_note,
            "next_actions": [{"id": "wait_and_resume", "label": "等待冷却结束后自动继续"}],
        }
    if any(k in low for k in ("channel_private", "私密", "无权限", "申请加入", "private discussion")):
        return {
            "category": "permission_denied",
            "what_happened": "当前账号无权访问该私有频道或关联讨论组。",
            "what_is_safe": "仅保留已读到的主帖信息，未误标为整本完成。",
            "what_is_missing": "评论区正文尚未核实",
            "next_actions": [
                {"id": "check_access", "label": "检查账号权限 / 切换 Telethon 直连"},
                {"id": "save_cover_only", "label": "显式仅保存封面"},
            ],
        }
    if any(k in low for k in ("deleted", "已删除", "未找到消息", "message_id_invalid")):
        return {
            "category": "message_deleted",
            "what_happened": "目标消息或评论已被作者删除，禁止擅自扩大到整帖。",
            "what_is_safe": kept_note,
            "what_is_missing": "失效消息无法拉取",
            "next_actions": [{"id": "refresh_snapshot", "label": "重新核对帖子当前列表"}],
        }
    if any(k in low for k in ("file_reference_expired", "引用过期")):
        return {
            "category": "reference_expired",
            "what_happened": "Telegram 临时媒体访问引用已过期。",
            "what_is_safe": kept_note,
            "what_is_missing": miss_note,
            "next_actions": [{"id": "refresh_and_retry_missing", "label": "刷新同消息引用并只补缺项"}],
        }
    if any(k in low for k in ("no space", "磁盘空间不足", "disk full", "errno 28")):
        return {
            "category": "disk_full",
            "what_happened": "目标磁盘可用空间不足。",
            "what_is_safe": kept_note,
            "what_is_missing": miss_note,
            "next_actions": [
                {"id": "originals_only", "label": "改用仅保留原件（省去打包临时空间）"},
                {"id": "pause_queue", "label": "暂停队列并清理空间"},
            ],
        }
    if any(k in low for k in ("permissionerror", "winerror 32", "被占用", "being used by another process")):
        return {
            "category": "file_locked",
            "what_happened": "本地文件正被其他程序占用（如阅读器、资源管理器或杀毒软件）。",
            "what_is_safe": kept_note,
            "what_is_missing": "待替换或打包的本地文件",
            "next_actions": [{"id": "retry_packaging", "label": "关闭占用窗口后仅重做打包"}],
        }
    if any(k in low for k in ("坏图", "图片校验失败", "corrupt", "truncated", "cannot identify image")):
        return {
            "category": "corrupt_image",
            "what_happened": "个别图片下载截断或解码损坏，已隔离坏文件。",
            "what_is_safe": kept_note,
            "what_is_missing": miss_note,
            "next_actions": [
                {"id": "retry_missing_only", "label": "只补缺失/损坏页"},
                {"id": "read_existing", "label": "先读已有页"},
            ],
        }
    if any(k in low for k in ("badzipfile", "cbz", "pdf", "归档")):
        return {
            "category": "archive_failed",
            "what_happened": "归档打包（CBZ/PDF）校验未通过，旧包未被覆盖。",
            "what_is_safe": kept_note,
            "what_is_missing": "仅待重新生成归档包",
            "next_actions": [{"id": "repackage_only", "label": "不重下原图，仅重做 CBZ/PDF"}],
        }
    if any(k in low for k in ("timeout", "停滞", "proxy", "代理", "connection", "network")):
        return {
            "category": "network_timeout",
            "what_happened": "网络连接超时、停滞或本地代理不可达。",
            "what_is_safe": kept_note,
            "what_is_missing": miss_note,
            "next_actions": [
                {"id": "detect_proxy", "label": "检测本机代理设置"},
                {"id": "retry_missing_only", "label": "网络恢复后仅补未完成项"},
            ],
        }
    return {
        "category": "unsupported_or_other",
        "what_happened": msg or "发生未分类异常。",
        "what_is_safe": kept_note,
        "what_is_missing": miss_note,
        "next_actions": [{"id": "retry_missing_only", "label": "仅重试未完成项"}],
    }
