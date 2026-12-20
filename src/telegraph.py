from __future__ import annotations

import concurrent.futures
import html
from html.parser import HTMLParser
import io
import ipaddress
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple

from .packager import ImageChecks, download_workspace
from .parser import IMAGE_EXTS, ParsedLink, normalize_telegraph_url, sanitize_filename
from .proxy_detect import build_urllib_proxy_opener

if TYPE_CHECKING:
    from .tdl_engine import DownloadOptions, DownloadResult, QuotaGuard


# Hard per-response bound, independent of the optional session quota.
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_CONTENT_TYPE_TO_EXT: Dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/tiff": ".tif",
    "image/avif": ".avif",
}

_ARTICLE_RE = re.compile(r"<article\b[^>]*>(.*?)</article>", re.IGNORECASE | re.DOTALL)
_IMG_SRC_RE = re.compile(
    r"""<img\b[^>]*?\bsrc\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s>]+))""",
    re.IGNORECASE,
)
_OG_TITLE_RE = re.compile(
    r"""<meta\b[^>]*?(?:property\s*=\s*["']og:title["'][^>]*?content\s*=\s*["']([^"']+)["']|content\s*=\s*["']([^"']+)["'][^>]*?property\s*=\s*["']og:title["'])""",
    re.IGNORECASE,
)
_OG_DESC_RE = re.compile(
    r"""<meta\b[^>]*?(?:(?:property\s*=\s*["']og:description["']|name\s*=\s*["']description["'])[^>]*?content\s*=\s*["']([^"']+)["']|content\s*=\s*["']([^"']+)["'][^>]*?(?:property\s*=\s*["']og:description["']|name\s*=\s*["']description["']))""",
    re.IGNORECASE,
)
_META_AUTHOR_RE = re.compile(
    r"""<meta\b[^>]*?(?:(?:name\s*=\s*["']author["']|property\s*=\s*["']article:author["'])[^>]*?content\s*=\s*["']([^"']+)["']|content\s*=\s*["']([^"']+)["'][^>]*?(?:name\s*=\s*["']author["']|property\s*=\s*["']article:author["']))""",
    re.IGNORECASE,
)
_H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_ANCHOR_RE = re.compile(
    r"""<a\b[^>]*?\bhref\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s>]+))[^>]*>(.*?)</a>""",
    re.IGNORECASE | re.DOTALL,
)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")

_CHAIN_EXCLUDE_RE = re.compile(
    r"(?:上一[部页篇话章集回节]|上[部页篇话章集]|前[部页篇]|目录|合集|索引|导航|主页|首页|返回|全部作品|\bprev(?:ious)?\b|\bback\b|\bindex\b|\bcatalog(?:ue)?\b|\bhome\b|\bmenu\b)",
    re.IGNORECASE,
)
_CHAIN_INCLUDE_RE = re.compile(
    r"(?:下一[部页篇话章集回节]|下[部页篇话章集]|后半|后续|续[篇集部页]?|继续|接下|完整[版篇]?|分\s*[pP]\s*\d*|第\s*[0-9０-９一二三四五六七八九十百]+\s*[部页篇话章集回节]|[（(【\[]\s*(?:下|中|续|part\s*\d+|p\d+|\d+)\s*[）)】\]]|\bpart\s*\d+\b|\bpt\.?\s*\d+\b|\bp\.?\s*\d+\b|\bnext\b|\bcontinu(?:e|ed|ation)\b|\bvol\.?\s*\d+\b|\bch(?:ap(?:ter)?)?\.?\s*\d+\b|\bep\.?\s*\d+\b|\bpage\s*\d+\b|\b\d+\s*/\s*\d+\b|->|→|>>|»)",
    re.IGNORECASE,
)
_PART_NUM_RE = re.compile(r"(?:part|pt|p|第)\s*[-_.]?\s*(\d+)", re.IGNORECASE)
_SLUG_PART_HINT_RE = re.compile(r"(?:part|pt|next|cont|续|下|p\d+|[-_]\d+$)", re.IGNORECASE)
_TELETYPE_IGNORE_IMG_CLASS_TOKENS = {"avatar", "userpic", "emoji", "favicon", "logo", "icon"}


class TelegraphError(RuntimeError):
    """Raised when Telegraph page retrieval or image downloading fails."""


@dataclass
class TelegraphPage:
    url: str
    host: str
    path: str
    title: str
    author_name: str = ""
    description: str = ""
    image_urls: List[str] = field(default_factory=list)
    chained_urls: List[str] = field(default_factory=list)


@dataclass
class TelegraphDownloadStats:
    pages_fetched: int = 0
    failed_pages: int = 0
    expected_images: int = 0
    downloaded_images: int = 0
    failed_images: int = 0
    titles: List[str] = field(default_factory=list)
    authors: List[str] = field(default_factory=list)
    descriptions: List[str] = field(default_factory=list)
    downloaded_bytes: int = 0
    quota_stopped: bool = False
    quota_reason: str = ""
    chained_pages_followed: int = 0
    mirror_failovers: int = 0
    item_outcomes: List[Dict[str, Any]] = field(default_factory=list)
    quota_stopped_page: int = 0
    quota_remaining_items: int = 0


def _cancellable_sleep(seconds: float, cancel_event: Optional[threading.Event]) -> None:
    if seconds <= 0:
        return
    if cancel_event is None:
        time.sleep(seconds)
        return
    deadline = time.monotonic() + seconds
    while True:
        if cancel_event.is_set():
            raise TelegraphError("任务已被用户取消。")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        cancel_event.wait(min(0.2, remaining))


def _resolve_telegraph_img_url(src: str, host: str) -> Optional[str]:
    val = html.unescape((src or "").strip())
    if not val or val.lower().startswith("data:"):
        return None
    if val.startswith("//"):
        return f"https:{val}"
    if val.startswith("/"):
        return f"https://{host}{val}"
    if re.match(r"^https?://", val, re.IGNORECASE):
        return val
    return f"https://{host}/{val.lstrip('/')}"


def get_telegraph_mirror_url(url: str) -> Optional[str]:
    """Return the cross-mirror CDN URL for a `/file/...` asset (`telegra.ph` <-> `graph.org`), or None."""
    parsed = urllib.parse.urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path or ""
    if not path.startswith("/file/"):
        return None
    if host == "telegra.ph":
        mirror_host = "graph.org"
    elif host == "graph.org":
        mirror_host = "telegra.ph"
    else:
        return None
    scheme = parsed.scheme or "https"
    return urllib.parse.urlunparse(parsed._replace(scheme=scheme, netloc=mirror_host))


def _resolve_telegraph_link_url(href: str, host: str) -> str:
    val = html.unescape((href or "").strip())
    if not val:
        return ""
    if val.startswith("//"):
        return f"https:{val}"
    if val.startswith("/"):
        return f"https://{host}{val}"
    return val


def _extract_part_number(text: str) -> Optional[int]:
    m = _PART_NUM_RE.search(text or "")
    if not m:
        return None
    try:
        return int(m.group(1))
    except (TypeError, ValueError):
        return None


def _strip_telegraph_slug_suffix(path: str) -> str:
    decoded = urllib.parse.unquote(path or "").strip("/").lower()
    # Strip trailing Telegraph date suffix like -01-23
    decoded = re.sub(r"-\d{2}-\d{2}$", "", decoded)
    # Strip trailing part markers like -part-2, -p2, -2
    decoded = re.sub(r"(?:[-_](?:part|pt|p)?[-_]?\d+)$", "", decoded)
    return decoded.strip("-_ ")


def extract_chained_telegraph_urls(
    links: Sequence[Tuple[str, str, str]],
    current_url: str,
    *,
    host: str = "telegra.ph",
) -> List[str]:
    """Select deduplicated continuation Telegraph/Graph/Teletype URLs from `(href, anchor_text, context)` items."""
    cur_norm = normalize_telegraph_url(current_url)
    cur_canon = cur_norm[0] if cur_norm else current_url
    cur_path = cur_norm[2] if cur_norm else ""
    cur_part = _extract_part_number(urllib.parse.unquote(cur_path))
    cur_stem = _strip_telegraph_slug_suffix(cur_path)

    results: List[str] = []
    seen = {cur_canon.lower()}

    for raw_href, raw_anchor, raw_context in links:
        resolved = _resolve_telegraph_link_url(raw_href, host)
        norm = normalize_telegraph_url(resolved)
        if not norm:
            continue
        cand_url, _cand_host, cand_path = norm
        key = cand_url.lower()
        if key in seen:
            continue

        anchor = re.sub(r"\s+", " ", (raw_anchor or "")).strip()
        context = re.sub(r"\s+", " ", (raw_context or "")).strip()

        has_include = bool(_CHAIN_INCLUDE_RE.search(anchor))
        has_exclude = bool(_CHAIN_EXCLUDE_RE.search(anchor))
        if has_exclude and not has_include:
            continue

        # Skip explicit backward part numbers (e.g. "Part 1" linked from a "Part 2" page)
        cand_part = _extract_part_number(anchor) or _extract_part_number(urllib.parse.unquote(cand_path))
        if cur_part is not None and cand_part is not None and cand_part < cur_part:
            continue

        is_bare_url_anchor = (not anchor) or (normalize_telegraph_url(anchor) is not None) or anchor.lower().startswith(("http://", "https://"))
        cand_stem = _strip_telegraph_slug_suffix(cand_path)
        shares_stem = bool(cur_stem and len(cur_stem) >= 5 and cand_stem == cur_stem)

        accepted = False
        if has_include:
            accepted = True
        elif shares_stem:
            accepted = True
        elif is_bare_url_anchor:
            ctx_include = bool(_CHAIN_INCLUDE_RE.search(context))
            ctx_exclude = bool(_CHAIN_EXCLUDE_RE.search(context))
            if (ctx_include and not ctx_exclude) or _SLUG_PART_HINT_RE.search(urllib.parse.unquote(cand_path)):
                accepted = True

        if accepted:
            seen.add(key)
            results.append(cand_url)

    return results


def _flatten_content_node_text(node: Any) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(_flatten_content_node_text(item) for item in node)
    if isinstance(node, dict):
        return _flatten_content_node_text(node.get("children"))
    return ""


def _collect_from_content_nodes(
    nodes: Any,
    host: str,
    images_out: List[str],
    text_out: List[str],
    links_out: Optional[List[Tuple[str, str, str]]] = None,
    context_hint: str = "",
) -> None:
    if isinstance(nodes, str):
        cleaned = nodes.strip()
        if cleaned and len(text_out) < 20:
            text_out.append(cleaned)
        return
    if isinstance(nodes, list):
        running_ctx = context_hint
        for item in nodes:
            if isinstance(item, str):
                _collect_from_content_nodes(item, host, images_out, text_out, links_out, running_ctx)
                snippet = item.strip()
                if snippet:
                    running_ctx = (running_ctx + " " + snippet)[-80:].strip()
            else:
                _collect_from_content_nodes(item, host, images_out, text_out, links_out, running_ctx)
                flat = _flatten_content_node_text(item).strip()
                if flat:
                    running_ctx = (running_ctx + " " + flat)[-80:].strip()
        return
    if isinstance(nodes, dict):
        tag = str(nodes.get("tag") or "").lower()
        attrs = nodes.get("attrs")
        if tag == "img" and isinstance(attrs, dict):
            resolved = _resolve_telegraph_img_url(str(attrs.get("src") or ""), host)
            if resolved:
                images_out.append(resolved)
        elif tag == "a" and isinstance(attrs, dict) and links_out is not None:
            href = str(attrs.get("href") or "").strip()
            if href:
                anchor_txt = _flatten_content_node_text(nodes.get("children")).strip()
                links_out.append((href, anchor_txt, context_hint))
        children = nodes.get("children")
        if children is not None:
            _collect_from_content_nodes(children, host, images_out, text_out, links_out, context_hint)


def _detect_ext_from_bytes_and_headers(
    url: str,
    content_type: str,
    data: bytes,
) -> str:
    head = data[:32]
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if head.startswith(b"BM"):
        return ".bmp"

    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct in _CONTENT_TYPE_TO_EXT:
        return _CONTENT_TYPE_TO_EXT[ct]

    parsed = urllib.parse.urlparse(url)
    ext = Path(parsed.path).suffix.lower()
    if ext == ".jpeg":
        return ".jpg"
    if ext in IMAGE_EXTS or ext == ".gif":
        return ext
    return ".jpg"


def validate_safe_http_url(url: str, *, allow_private_hosts: bool = False) -> str:
    """Validate URL scheme & host against SSRF / dangerous schemes (`file://`, `javascript:`, `data:`, private IPs) (T21)."""
    raw = (url or "").strip()
    parsed = urllib.parse.urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise TelegraphError(f"安全拦截：不允许的 URL 协议（{scheme or '无'}）")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise TelegraphError("安全拦截：URL 缺少有效主机名")
    if not allow_private_hosts:
        if host in ("localhost", "localhost.localdomain") or host.endswith(".local") or host.endswith(".internal"):
            raise TelegraphError(f"安全拦截：禁止访问本地或内网主机（{host}）")
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                raise TelegraphError(f"安全拦截：禁止访问私有或回环地址（{host}）")
        except ValueError:
            pass
    return raw


def redact_sensitive_text(text: str) -> str:
    """Redact proxy credentials, auth tokens, and API secrets from log/error text (T21)."""
    s = str(text or "")
    s = re.sub(r"((?:https?|socks5h?|socks4)://[^:\s/@]+:)([^@\s/]+)(@)", r"\1***\3", s, flags=re.IGNORECASE)
    s = re.sub(r"(?i)(api_hash|bot_token|authorization|password|passwd|secret|token)\s*[:=]\s*([^\s,;'\"]+)", r"\1=***", s)
    return s


def _http_get_bytes(
    opener: urllib.request.OpenerDirector,
    url: str,
    *,
    timeout: float,
    referer: Optional[str] = None,
    byte_limit: Optional[int] = None,
) -> Tuple[bytes, str]:
    validate_safe_http_url(url)
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
    }
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers, method="GET")
    with opener.open(req, timeout=timeout) as resp:
        final_url = ""
        try:
            final_url = str(resp.geturl() or "")
        except Exception:
            final_url = ""
        if final_url and final_url != url:
            validate_safe_http_url(final_url)
        limit = MAX_RESPONSE_BYTES if byte_limit is None else min(byte_limit, MAX_RESPONSE_BYTES)
        headers = getattr(resp, "headers", None) or {}
        declared = str(headers.get("Content-Length", ""))
        expected = int(declared) if declared.isdecimal() and len(declared) < 20 else None
        # Keep one sentinel byte for quota accounting, including chunked responses.
        if expected is not None and expected > MAX_RESPONSE_BYTES and limit == MAX_RESPONSE_BYTES:
            raise OSError("响应超过单文件安全上限")
        data = io.BytesIO()
        left = limit + 1
        while left:
            chunk = resp.read(min(left, 64 * 1024))
            if not chunk:
                break
            data.write(chunk)
            left -= len(chunk)
        if data.tell() > MAX_RESPONSE_BYTES:
            raise OSError("响应超过单文件安全上限")
        if left and expected is not None and data.tell() != expected:
            raise OSError(f"响应不完整，收到 {data.tell()} / {expected} 字节")
        return data.getvalue(), headers.get("Content-Type", "")


def _extract_html_links(scope_html: str) -> List[Tuple[str, str, str]]:
    links: List[Tuple[str, str, str]] = []
    for m in _ANCHOR_RE.finditer(scope_html):
        href = m.group(1) or m.group(2) or m.group(3) or ""
        anchor_text = html.unescape(_TAG_STRIP_RE.sub("", m.group(4) or "")).strip()
        prefix_raw = scope_html[max(0, m.start() - 160) : m.start()]
        context_text = html.unescape(_TAG_STRIP_RE.sub(" ", prefix_raw))
        context_text = re.sub(r"\s+", " ", context_text).strip()[-80:]
        if href:
            links.append((href, anchor_text, context_text))
    return links


def _pick_meta_match(pat: re.Pattern, html_text: str) -> str:
    m = pat.search(html_text)
    if not m:
        return ""
    for grp in m.groups():
        if grp:
            return html.unescape(_TAG_STRIP_RE.sub("", grp)).strip()
    return ""


def _pick_srcset_best_url(srcset: str) -> str:
    best_url = ""
    best_score = -1.0
    for entry in (srcset or "").split(","):
        parts = entry.strip().split()
        if not parts:
            continue
        url = parts[0].strip()
        if not url or url.lower().startswith("data:"):
            continue
        score = 0.0
        if len(parts) >= 2:
            desc = parts[1].strip().lower()
            m_num = re.match(r"^(\d+(?:\.\d+)?)[wx]$", desc)
            if m_num:
                score = float(m_num.group(1))
        if score >= best_score:
            best_score = score
            best_url = url
    return best_url


class _TeletypeArticleHTMLParser(HTMLParser):
    """Minimal stdlib HTML parser for extracting ordered article images from teletype.in."""

    def __init__(self, host: str) -> None:
        super().__init__(convert_charrefs=True)
        self.host = host
        self.image_urls: List[str] = []
        self._seen_images = set()

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "img":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}
        cls_val = attr_map.get("class", "").lower()
        cls_tokens = set(re.split(r"[\s\-_]+", cls_val)) if cls_val else set()
        if cls_tokens & _TELETYPE_IGNORE_IMG_CLASS_TOKENS:
            return

        candidate = ""
        for key in ("data-original", "data-src", "data-lazy-src", "src"):
            val = attr_map.get(key, "").strip()
            if val and not val.lower().startswith("data:"):
                candidate = val
                break
        if not candidate and attr_map.get("srcset"):
            candidate = _pick_srcset_best_url(attr_map["srcset"])
        if not candidate:
            return

        resolved = _resolve_telegraph_img_url(candidate, self.host)
        if not resolved:
            return
        parsed = urllib.parse.urlparse(resolved)
        if (parsed.path or "").lower().endswith(".svg"):
            return
        if resolved not in self._seen_images:
            self._seen_images.add(resolved)
            self.image_urls.append(resolved)


def _parse_teletype_html(
    html_text: str,
    canonical_url: str,
    host: str,
    path: str,
) -> TelegraphPage:
    title = ""
    for candidate in (
        _pick_meta_match(_OG_TITLE_RE, html_text),
        _pick_meta_match(_H1_RE, html_text),
        _pick_meta_match(_TITLE_RE, html_text),
    ):
        cleaned = re.sub(r"\s*[–—|\-]\s*(?:Teletype|teletype\.in)\s*$", "", candidate, flags=re.IGNORECASE).strip()
        if cleaned:
            title = cleaned
            break

    if not title:
        slug_part = path.split("/")[-1] if "/" in path else path
        title = urllib.parse.unquote(slug_part).replace("-", " ").strip() or "teletype_comic"

    author = _pick_meta_match(_META_AUTHOR_RE, html_text)
    if not author:
        first_seg = path.split("/", 1)[0]
        if first_seg.startswith("@") and len(first_seg) > 1:
            author = urllib.parse.unquote(first_seg[1:])

    description = _pick_meta_match(_OG_DESC_RE, html_text)[:600]

    art_m = _ARTICLE_RE.search(html_text)
    scope = art_m.group(1) if art_m else html_text

    parser = _TeletypeArticleHTMLParser(host)
    parser.feed(scope)
    parser.close()

    chained = extract_chained_telegraph_urls(_extract_html_links(scope), canonical_url, host=host)

    return TelegraphPage(
        url=canonical_url,
        host=host,
        path=path,
        title=title,
        author_name=author,
        description=description,
        image_urls=parser.image_urls,
        chained_urls=chained,
    )


def _parse_html_fallback(
    html_text: str,
    canonical_url: str,
    host: str,
    path: str,
) -> TelegraphPage:
    title = ""
    for pat in (_OG_TITLE_RE, _H1_RE, _TITLE_RE):
        raw_t = _pick_meta_match(pat, html_text)
        if raw_t:
            raw_t = re.sub(
                r"\s*[–—-]\s*(?:Telegraph|telegra\.ph|graph\.org|Teletype|teletype\.in)\s*$",
                "",
                raw_t,
                flags=re.IGNORECASE,
            ).strip()
            if raw_t:
                title = raw_t
                break

    if not title:
        title = urllib.parse.unquote(path).replace("-", " ").strip() or "telegraph_comic"

    art_m = _ARTICLE_RE.search(html_text)
    scope = art_m.group(1) if art_m else html_text

    image_urls: List[str] = []
    for m in _IMG_SRC_RE.finditer(scope):
        src = m.group(1) or m.group(2) or m.group(3) or ""
        resolved = _resolve_telegraph_img_url(src, host)
        if resolved:
            image_urls.append(resolved)

    chained = extract_chained_telegraph_urls(_extract_html_links(scope), canonical_url, host=host)

    return TelegraphPage(
        url=canonical_url,
        host=host,
        path=path,
        title=title,
        image_urls=image_urls,
        chained_urls=chained,
    )


def fetch_telegraph_page(
    url: str,
    *,
    proxy: str = "",
    timeout: float = 20.0,
    retries: int = 3,
    retry_backoff_base: float = 1.0,
    log: Optional[Callable[[str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> TelegraphPage:
    """Fetch a telegra.ph / graph.org page (JSON API + HTML fallback) or teletype.in article HTML."""
    norm = normalize_telegraph_url(url)
    if not norm:
        raise TelegraphError(f"无效的 Telegraph 链接：{url}")
    canonical_url, host, encoded_path = norm

    opener = build_urllib_proxy_opener(proxy)
    last_err: Optional[Exception] = None

    # Teletype.in does not expose a Telegraph JSON API -> fetch article HTML directly
    if host == "teletype.in":
        for attempt in range(1, max(1, retries) + 1):
            if cancel_event and cancel_event.is_set():
                raise TelegraphError("任务已被用户取消。")
            try:
                raw_html, _ = _http_get_bytes(opener, canonical_url, timeout=timeout)
                page = _parse_teletype_html(
                    raw_html.decode("utf-8", errors="replace"),
                    canonical_url,
                    host,
                    encoded_path,
                )
                if page.image_urls or page.chained_urls:
                    return page
                last_err = TelegraphError("Teletype 页面未找到任何图片")
                break
            except Exception as exc:
                last_err = exc
                if attempt < retries:
                    if log:
                        log(f"[Teletype] 页面请求失败（第 {attempt}/{retries} 次），稍后重试：{exc}")
                    _cancellable_sleep(retry_backoff_base * (2 ** (attempt - 1)), cancel_event)
        raise TelegraphError(f"无法读取 Teletype 页面 ({canonical_url})：{last_err}")

    api_host = "api.graph.org" if host == "graph.org" else "api.telegra.ph"
    api_url = f"https://{api_host}/getPage/{encoded_path}?return_content=true"

    for attempt in range(1, max(1, retries) + 1):
        if cancel_event and cancel_event.is_set():
            raise TelegraphError("任务已被用户取消。")
        try:
            raw_bytes, _ = _http_get_bytes(opener, api_url, timeout=timeout)
            payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
            if isinstance(payload, dict) and payload.get("ok") and isinstance(payload.get("result"), dict):
                result = payload["result"]
                images: List[str] = []
                texts: List[str] = []
                raw_links: List[Tuple[str, str, str]] = []
                _collect_from_content_nodes(result.get("content"), host, images, texts, raw_links)
                chained_urls = extract_chained_telegraph_urls(raw_links, canonical_url, host=host)
                title = str(result.get("title") or "").strip()
                if not title:
                    title = urllib.parse.unquote(encoded_path).replace("-", " ").strip() or "telegraph_comic"
                author = str(result.get("author_name") or "").strip()
                desc = str(result.get("description") or "").strip()
                if not desc and texts:
                    desc = "\n".join(texts[:6])[:600]
                if images:
                    return TelegraphPage(
                        url=canonical_url,
                        host=host,
                        path=encoded_path,
                        title=title,
                        author_name=author,
                        description=desc,
                        image_urls=images,
                        chained_urls=chained_urls,
                    )
                # API succeeded but returned 0 images -> try HTML fallback once
                last_err = TelegraphError("Telegraph API 未返回任何图片")
                break
            err_msg = payload.get("error") if isinstance(payload, dict) else "unknown response"
            last_err = TelegraphError(f"Telegraph API 返回错误：{err_msg}")
            if str(err_msg).upper() == "PAGE_NOT_FOUND":
                break
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                if log:
                    log(f"[Telegraph] API 请求失败（第 {attempt}/{retries} 次），稍后重试：{exc}")
                _cancellable_sleep(retry_backoff_base * (2 ** (attempt - 1)), cancel_event)

    # HTML fallback
    for attempt in range(1, max(1, min(2, retries)) + 1):
        if cancel_event and cancel_event.is_set():
            raise TelegraphError("任务已被用户取消。")
        try:
            raw_html, _ = _http_get_bytes(opener, canonical_url, timeout=timeout)
            page = _parse_html_fallback(
                raw_html.decode("utf-8", errors="replace"),
                canonical_url,
                host,
                encoded_path,
            )
            if page.image_urls or page.chained_urls:
                return page
            last_err = TelegraphError("Telegraph 页面未找到任何图片")
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                _cancellable_sleep(retry_backoff_base, cancel_event)

    raise TelegraphError(f"无法读取 Telegraph 页面 ({canonical_url})：{last_err}")


def download_telegraph_images(
    urls: Sequence[str],
    dest_dir: Path,
    *,
    proxy: str = "",
    concurrency: int = 4,
    retries: int = 3,
    timeout: float = 25.0,
    start_index: int = 1,
    retry_backoff_base: float = 1.0,
    log: Optional[Callable[[str], None]] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    on_quota_tick: Optional[Callable[[int, int], Optional[str]]] = None,
    quota_guard: Optional["QuotaGuard"] = None,
    base_bytes: int = 0,
    base_files: int = 0,
    image_checks: Optional[ImageChecks] = None,
    follow_chained_links: bool = True,
    max_chain: int = 5,
    direct_image_entries: Optional[Sequence[Dict[str, Any]]] = None,
    strict_unknown_quota: bool = False,
) -> TelegraphDownloadStats:
    """Fetch one or more Telegraph/Teletype pages (or strictly execute direct_image_entries) and download images."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    stats = TelegraphDownloadStats()
    checks = image_checks or ImageChecks()
    if quota_guard is not None and quota_guard.enforce_live:
        reason = quota_guard.tick(base_bytes, base_files)
        if reason:
            stats.quota_stopped = True
            stats.quota_reason = reason
            return stats
    tasks: List[Tuple[int, str, str, str, int]] = []  # (seq_index, img_url, referer, item_id, logical_slot)
    seq_cursor = max(1, int(start_index))

    if direct_image_entries is not None:
        # T04: Strictly execute ONLY the locked selected image URLs — ZERO article refetch / ZERO sequel crawling!
        default_referer = str(urls[0]) if urls else ""
        for idx, entry in enumerate(direct_image_entries, 1):
            img_url = str(entry.get("url") or "").strip()
            if not img_url:
                continue
            ref = str(entry.get("article_url") or default_referer)
            iid = str(entry.get("item_id") or f"tgph_img:{idx}")
            slot = int(entry.get("slot_index") or entry.get("logical_slot_index") or idx)
            tasks.append((seq_cursor, img_url, ref, iid, slot))
            seq_cursor += 1
        stats.pages_fetched = 1 if tasks else 0
    else:
        seen_pages = set()
        page_queue: Deque[Tuple[str, bool]] = deque()  # (canonical_url, is_chained)
        for raw_url in urls:
            norm = normalize_telegraph_url(raw_url)
            if not norm:
                continue
            canon = norm[0]
            if canon.lower() in seen_pages:
                continue
            seen_pages.add(canon.lower())
            page_queue.append((canon, False))

        chain_cap = max(0, int(max_chain)) if follow_chained_links else 0
        chained_enqueued = 0

        while page_queue:
            canon, is_chained = page_queue.popleft()

            if cancel_event and cancel_event.is_set():
                raise TelegraphError("任务已被用户取消。")

            try:
                page = fetch_telegraph_page(
                    canon,
                    proxy=proxy,
                    timeout=timeout,
                    retries=retries,
                    retry_backoff_base=retry_backoff_base,
                    log=log,
                    cancel_event=cancel_event,
                )
            except TelegraphError as exc:
                if cancel_event and cancel_event.is_set():
                    raise
                stats.failed_pages += 1
                if log:
                    log(f"[Telegraph] 跳过页面 {canon}：{exc}")
                continue

            stats.pages_fetched += 1
            if is_chained:
                stats.chained_pages_followed += 1
            if page.title:
                stats.titles.append(page.title)
            if page.author_name:
                stats.authors.append(page.author_name)
            if page.description:
                stats.descriptions.append(page.description)

            if log:
                log(f"[Telegraph] 已解析页面《{page.title}》，发现 {len(page.image_urls)} 张图片")

            for img_url in page.image_urls:
                tasks.append((seq_cursor, img_url, page.url, f"tgph:{seq_cursor}", seq_cursor))
                seq_cursor += 1

            if follow_chained_links and chained_enqueued < chain_cap:
                raw_chained = getattr(page, "chained_urls", None) or []
                to_prepend: List[Tuple[str, bool]] = []
                for chained_raw in raw_chained:
                    if chained_enqueued >= chain_cap:
                        break
                    c_norm = normalize_telegraph_url(chained_raw)
                    if not c_norm:
                        continue
                    c_canon = c_norm[0]
                    if c_canon.lower() in seen_pages:
                        continue
                    seen_pages.add(c_canon.lower())
                    chained_enqueued += 1
                    to_prepend.append((c_canon, True))
                    if log:
                        log(f"[Telegraph] 发现多P续篇链接，自动排队追踪：{c_canon}")
                # Prepend in original order so each seed comic's parts remain contiguous
                for item in reversed(to_prepend):
                    page_queue.appendleft(item)

    # Pre-download quota truncation in ascending page order
    truncated_by_quota = False
    truncated_reason = ""
    if quota_guard is not None and quota_guard.enforce_live:
        rem_bytes = quota_guard.remaining_bytes()
        if rem_bytes is not None and rem_bytes <= 0:
            stats.quota_stopped = True
            stats.quota_reason = (
                quota_guard.check_totals(quota_guard.base_bytes + base_bytes, quota_guard.base_files + base_files)
                or "已达到容量上限"
            )
            return stats
        rem_files = quota_guard.remaining_files()
        if rem_files is not None and tasks:
            if rem_files <= 0:
                stats.quota_stopped = True
                stats.quota_reason = (
                    quota_guard.check_totals(quota_guard.base_bytes + base_bytes, quota_guard.base_files + base_files)
                    or f"已达到文件数上限（上限 {quota_guard.max_download_files} 项）"
                )
                return stats
            if rem_files < len(tasks):
                if log:
                    log(
                        f"[Telegraph] 根据自动停止设置（上限 {quota_guard.max_download_files} 张/个），"
                        f"本次截取前 {rem_files} 张下载（原共 {len(tasks)} 张）..."
                    )
                tasks = tasks[:rem_files]
                truncated_by_quota = True
                truncated_reason = (
                    f"已达到文件数上限（{quota_guard.base_files + base_files + rem_files} 项 / "
                    f"上限 {quota_guard.max_download_files} 项）"
                )

    stats.expected_images = len(tasks)
    if not tasks:
        return stats

    if on_progress:
        on_progress(0, len(tasks))

    opener = build_urllib_proxy_opener(proxy)
    progress_lock = threading.Lock()
    quota_stop_event = threading.Event()
    quota_reason_box: List[str] = []
    done_count = 0
    failed_count = 0
    total_bytes = 0
    mirror_failover_count = 0

    file_cap_bounded = bool(
        quota_guard is not None
        and quota_guard.enforce_live
        and quota_guard.remaining_files() is not None
        and len(tasks) <= (quota_guard.remaining_files() or 0)
    )

    def _check_quota_locked() -> bool:
        if quota_stop_event.is_set():
            return True
        cur_bytes = base_bytes + total_bytes
        cur_files = base_files + done_count
        reason: Optional[str] = None
        if quota_guard is not None:
            reason = quota_guard.tick(cur_bytes, cur_files, check_files=not file_cap_bounded)
        if not reason and on_quota_tick is not None and (quota_guard is None or on_quota_tick != quota_guard.tick):
            try:
                reason = on_quota_tick(cur_bytes, cur_files)
            except Exception:
                reason = None
        if reason:
            if not quota_reason_box:
                quota_reason_box.append(reason)
            quota_stop_event.set()
            return True
        return False

    def _download_single(item: Tuple[int, str, str, str, int]) -> bool:
        nonlocal done_count, failed_count, total_bytes, mirror_failover_count
        seq_id, img_url, referer, item_id, logical_slot = item
        last_exc: Optional[Exception] = None
        mirror_url = get_telegraph_mirror_url(img_url)
        eff_retries = max(1, int(retries))

        # Alternate primary and CDN mirror (`telegra.ph` <-> `graph.org`) on failure;
        # even when retries == 1, still attempt one mirror failover before giving up.
        if mirror_url:
            if eff_retries == 1:
                candidate_urls = [img_url, mirror_url]
            else:
                candidate_urls = [img_url if idx % 2 == 0 else mirror_url for idx in range(eff_retries)]
        else:
            candidate_urls = [img_url] * eff_retries

        # T09: Atomically reserve slot BEFORE issuing any network request!
        res_id = 0
        if quota_guard is not None:
            ok_res, res_reason, res_id = quota_guard.reserve_slot(
                0,
                unknown_size=True,
                strict_unknown=bool(strict_unknown_quota),
            )
            if not ok_res:
                with progress_lock:
                    if not quota_reason_box:
                        quota_reason_box.append(res_reason)
                    quota_stop_event.set()
                    if not stats.quota_stopped_page:
                        stats.quota_stopped_page = logical_slot
                    stats.item_outcomes.append(
                        {
                            "item_id": item_id,
                            "slot_index": logical_slot,
                            "url": img_url,
                            "status": "quota_stopped",
                            "error": res_reason,
                            "retries": 0,
                        }
                    )
                return False

        committed_or_released = False
        observed_bytes = 0
        total_attempts = len(candidate_urls)
        try:
            for attempt, attempt_url in enumerate(candidate_urls, start=1):
                if cancel_event and cancel_event.is_set():
                    return False
                with progress_lock:
                    if _check_quota_locked():
                        return False
                tmp_path: Optional[Path] = None
                try:
                    remaining = quota_guard.remaining_bytes() if quota_guard else None
                    limits = {"byte_limit": remaining} if remaining is not None else {}
                    data, content_type = _http_get_bytes(
                        opener, attempt_url, timeout=timeout, referer=referer, **limits,
                    )
                    observed_bytes = max(observed_bytes, len(data))
                    if cancel_event and cancel_event.is_set():
                        return False
                    if remaining is not None and len(data) > remaining:
                        with progress_lock:
                            total_bytes += remaining
                            if quota_guard is not None and res_id:
                                quota_guard.release_slot(res_id, observed_bytes=remaining)
                                committed_or_released = True
                            if not stats.quota_stopped_page:
                                stats.quota_stopped_page = logical_slot
                            _check_quota_locked()
                        return False
                    if not data:
                        raise OSError("空响应 (0 字节)")
                    head_low = data[:64].lstrip().lower()
                    if head_low.startswith((b"<!doctype", b"<html", b"<head")):
                        raise OSError("服务器返回了 HTML 错误页而非图片")

                    if quota_stop_event.is_set():
                        return False

                    ext = _detect_ext_from_bytes_and_headers(attempt_url, content_type, data)
                    final_path = dest_dir / f"{seq_id:06d}_tgph{ext}"
                    tmp_path = final_path.with_name(final_path.name + ".tmp")
                    tmp_path.write_bytes(data)
                    valid, _, _, reason = checks.inspect(tmp_path)
                    if not valid:
                        raise OSError(reason)
                    with progress_lock:
                        if quota_stop_event.is_set() or (cancel_event and cancel_event.is_set()):
                            tmp_path.unlink()
                            return False
                        os.replace(str(tmp_path), str(final_path))
                        done_count += 1
                        total_bytes += len(data)
                        if quota_guard is not None and res_id:
                            # Commit exact bytes for this slot without double-counting with tick()
                            with quota_guard._lock:
                                quota_guard._reservations.pop(int(res_id), None)
                                quota_guard.current_bytes = max(quota_guard.current_bytes, base_bytes + total_bytes)
                                if quota_guard.current_bytes > quota_guard.observed_floor_bytes:
                                    quota_guard.observed_floor_bytes = quota_guard.current_bytes
                                quota_guard.current_files = max(quota_guard.current_files, base_files + done_count)
                            committed_or_released = True
                        if mirror_url and attempt_url == mirror_url:
                            mirror_failover_count += 1
                        stats.item_outcomes.append(
                            {
                                "item_id": item_id,
                                "slot_index": logical_slot,
                                "url": img_url,
                                "status": "verified",
                                "filename": final_path.name,
                                "size_bytes": len(data),
                                "verify_basis": "image_decode",
                                "retries": attempt - 1,
                                "error": "",
                            }
                        )
                        _check_quota_locked()
                        if on_progress:
                            on_progress(done_count, len(tasks))
                    return True
                except Exception as exc:
                    last_exc = exc
                    if tmp_path and tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass
                    if quota_stop_event.is_set():
                        return False
                    if attempt < total_attempts:
                        next_url = candidate_urls[attempt]
                        if log and mirror_url and next_url != attempt_url:
                            log(f"[Telegraph] 第 {seq_id} 张图片主节点异常，切换镜像重试：{next_url} ({exc})")
                        _cancellable_sleep(retry_backoff_base * (2 ** (attempt - 1)), cancel_event)
        finally:
            if quota_guard is not None and res_id and not committed_or_released:
                quota_guard.release_slot(res_id, observed_bytes=observed_bytes)

        if quota_stop_event.is_set():
            return False
        with progress_lock:
            failed_count += 1
            stats.item_outcomes.append(
                {
                    "item_id": item_id,
                    "slot_index": logical_slot,
                    "url": img_url,
                    "status": "failed",
                    "error": str(last_exc or "下载失败"),
                    "retries": total_attempts,
                }
            )
        if log:
            log(f"[Telegraph] 第 {seq_id} 张图片下载失败（已尝试 {total_attempts} 次）：{img_url} ({last_exc})")
        return False

    workers = max(1, min(8, int(concurrency or 4)))
    if (quota_guard is not None and quota_guard.enforce_live and quota_guard.max_bytes > 0) or (
        quota_guard is None and on_quota_tick is not None
    ):
        workers = 1

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        # Bound the queue too. A long article can stop without allocating or
        # cancelling one Future for every remaining page.
        pending = set()
        work = iter(tasks)
        try:
            while not quota_stop_event.is_set():
                if cancel_event and cancel_event.is_set():
                    raise TelegraphError("任务已被用户取消。")
                while len(pending) < workers * 2:
                    task = next(work, None)
                    if task is None:
                        break
                    pending.add(pool.submit(_download_single, task))
                if not pending:
                    break
                finished, pending = concurrent.futures.wait(
                    pending, return_when=concurrent.futures.FIRST_COMPLETED,
                )
                for future in finished:
                    future.result()
        finally:
            for future in pending:
                future.cancel()

    if cancel_event and cancel_event.is_set():
        raise TelegraphError("任务已被用户取消。")

    stats.downloaded_images = done_count
    stats.failed_images = failed_count
    stats.downloaded_bytes = total_bytes
    stats.mirror_failovers = mirror_failover_count
    if quota_reason_box:
        stats.quota_stopped = True
        stats.quota_reason = quota_reason_box[0]
        stats.quota_remaining_items = max(0, len(tasks) - done_count)
        if not stats.quota_stopped_page:
            stats.quota_stopped_page = done_count + 1
    elif truncated_by_quota and done_count > 0:
        stats.quota_stopped = True
        stats.quota_reason = truncated_reason
        stats.quota_remaining_items = max(0, len(tasks) - done_count)
        if not stats.quota_stopped_page:
            stats.quota_stopped_page = done_count + 1
        if quota_guard is not None:
            quota_guard.mark_triggered(truncated_reason)
    return stats


def download_comic_from_telegraph(
    *,
    project_root: Path,
    link: ParsedLink,
    opts: "DownloadOptions",
    log: Callable[[str], None],
    on_progress: Callable[[str, int], None],
    on_page_progress: Optional[Callable[[int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    on_quota_tick: Optional[Callable[[int, int], Optional[str]]] = None,
    quota_guard: Optional["QuotaGuard"] = None,
    follow_chained_links: bool = True,
    max_chain: int = 5,
) -> "DownloadResult":
    """Download a direct telegra.ph / graph.org comic URL (honoring locked_manifest selective items!) and feed into packager."""
    from .tdl_engine import (
        BYTES_PER_GB,
        QuotaExceededError,
        QuotaGuard,
        TdlError,
        classify_and_package_comic,
    )

    if not link.is_telegraph or not link.canonical_url:
        raise TelegraphError(f"非 Telegraph 链接：{link.raw_url}")

    eff_guard: Optional[QuotaGuard] = quota_guard
    if eff_guard is None and (opts.max_download_gb > 0 or opts.max_download_files > 0):
        eff_guard = QuotaGuard.from_options(opts)

    locked_manifest = opts.locked_manifest if isinstance(opts.locked_manifest, dict) else None
    direct_entries: Optional[List[Dict[str, Any]]] = None
    eff_follow_chained = follow_chained_links
    eff_max_chain = max_chain
    seed_urls: List[str] = [link.canonical_url]

    if locked_manifest is not None:
        locked_items = [x for x in (locked_manifest.get("items") or []) if isinstance(x, dict)]
        if not locked_items:
            raise TdlError("锁定清单为空，未执行 Telegraph 下载。")
        # T04: When executing a locked manifest, download ONLY the explicitly locked image URLs
        # and NEVER auto-crawl sequels unless user explicitly selected sequel URLs!
        direct_entries = locked_items
        eff_follow_chained = bool(locked_manifest.get("follow_sequels", False))
        selected_sequels = [
            str(u).strip()
            for u in (locked_manifest.get("selected_sequel_urls") or [])
            if str(u or "").strip()
        ]
        if not eff_follow_chained:
            eff_max_chain = 0

    work_dir = download_workspace(opts.output_dir)
    try:
        on_progress("解析 Telegraph 页面图片列表", 15)
        if direct_entries is not None:
            log(f"[清单锁定] 严格下载已选定的 {len(direct_entries)} 张 Telegraph 图片（不追踪未选续篇）")
        else:
            log(f"开始处理 Telegraph 漫画：{link.canonical_url}")
        raw_comments_dir = work_dir / "raw_comments"
        raw_comments_dir.mkdir(parents=True, exist_ok=True)

        def _page_cb(done: int, total: int) -> None:
            pct = 25 + int(60 * min(done, total) / max(total, 1))
            on_progress(f"正在下载 Telegraph 漫画 ({done}/{total} 页)", pct)
            if on_page_progress:
                on_page_progress(done, total)

        checks = ImageChecks()
        strict_unk = str(getattr(opts, "unknown_size_policy", "") or "") == "strict_block"
        stats = download_telegraph_images(
            seed_urls,
            raw_comments_dir,
            image_checks=checks,
            proxy=opts.proxy,
            concurrency=max(2, min(8, opts.limit or 4)),
            retries=3,
            log=log,
            on_progress=_page_cb,
            cancel_event=cancel_event,
            on_quota_tick=on_quota_tick,
            quota_guard=eff_guard,
            follow_chained_links=eff_follow_chained,
            max_chain=eff_max_chain,
            direct_image_entries=direct_entries,
            strict_unknown_quota=strict_unk,
        )

        # If user explicitly selected additional sequel URLs in locked_manifest, fetch them separately
        if locked_manifest is not None and not stats.quota_stopped:
            selected_sequels = [
                str(u).strip()
                for u in (locked_manifest.get("selected_sequel_urls") or [])
                if str(u or "").strip() and str(u).strip().lower() != link.canonical_url.lower()
            ]
            if selected_sequels:
                seq_stats = download_telegraph_images(
                    selected_sequels,
                    raw_comments_dir,
                    image_checks=checks,
                    proxy=opts.proxy,
                    concurrency=max(2, min(8, opts.limit or 4)),
                    retries=3,
                    start_index=stats.expected_images + 1,
                    log=log,
                    on_progress=_page_cb,
                    cancel_event=cancel_event,
                    on_quota_tick=on_quota_tick,
                    quota_guard=eff_guard,
                    base_bytes=stats.downloaded_bytes,
                    base_files=stats.downloaded_images,
                    follow_chained_links=False,
                    max_chain=0,
                    strict_unknown_quota=strict_unk,
                )
                stats.expected_images += seq_stats.expected_images
                stats.downloaded_images += seq_stats.downloaded_images
                stats.failed_images += seq_stats.failed_images
                stats.downloaded_bytes += seq_stats.downloaded_bytes
                stats.item_outcomes.extend(seq_stats.item_outcomes)
                if seq_stats.quota_stopped:
                    stats.quota_stopped = True
                    stats.quota_reason = seq_stats.quota_reason
                    stats.quota_stopped_page = seq_stats.quota_stopped_page
                    stats.quota_remaining_items = seq_stats.quota_remaining_items

        if stats.downloaded_images == 0:
            if stats.quota_stopped:
                raise QuotaExceededError(
                    stats.quota_reason or "已达到自动停止上限",
                    downloaded_bytes=stats.downloaded_bytes,
                    downloaded_files=0,
                )
            raise TdlError(f"未能从 Telegraph 页面下载到任何有效图片：{link.canonical_url}")

        fallback_title = sanitize_filename(
            urllib.parse.unquote(link.telegraph_path).replace("-", " "),
            fallback=f"telegraph_{link.post_id}",
        )
        raw_title = (
            opts.custom_title.strip()
            or (str(locked_manifest.get("title") or "").strip() if locked_manifest else "")
            or (stats.titles[0] if stats.titles else "")
            or fallback_title
        )
        caption = "\n".join(stats.descriptions) or (str(locked_manifest.get("caption") or "") if locked_manifest else "")
        author_hint = (
            (stats.authors[0] if stats.authors else "")
            or (str(locked_manifest.get("author_name") or "") if locked_manifest else "")
        )

        on_progress("智能分类并打包漫画", 90)
        result = classify_and_package_comic(
            project_root=project_root,
            link=link,
            opts=opts,
            raw_title=raw_title,
            caption=caption,
            channel=link.telegraph_host or "telegra.ph",
            raw_comments_dir=raw_comments_dir,
            raw_cover_dir=None,
            source_kind="telegraph",
            engine_used="telegraph",
            image_checks=checks,
            image_outcomes=stats.item_outcomes,
            expected_pages=stats.expected_images,
            downloaded_pages=stats.downloaded_images,
            author_hint=author_hint,
            log=log,
            quota_stopped=stats.quota_stopped,
            quota_reason=stats.quota_reason,
        )
        if locked_manifest is not None:
            result.scope_used = str(locked_manifest.get("scope") or opts.scope or "custom_files")
            result.manifest_hash = str(locked_manifest.get("manifest_hash") or opts.manifest_hash or "")
        result.item_outcomes = list(stats.item_outcomes)
        result.quota_stopped_page = int(stats.quota_stopped_page or 0)
        result.quota_remaining_items = int(stats.quota_remaining_items or 0)
        if stats.failed_images > 0 and not stats.quota_stopped and not result.incomplete_reason:
            result.incomplete_reason = f"有 {stats.failed_images} 张 Telegraph 图片下载失败，可仅补取缺失项。"
        total_pages = result.cover_count + result.image_count
        if result.incomplete_reason:
            on_progress("下载不完整，可重试", 100)
            log(result.incomplete_reason)
        elif stats.quota_stopped:
            gb_val = result.downloaded_bytes / BYTES_PER_GB
            gb_str = f"{gb_val:.2f}" if gb_val >= 0.01 else f"{gb_val:.4f}"
            on_progress(f"已达上限自动停止（已保存 {result.saved_item_count} 项 / {gb_str} GB）", 100)
            log(f"已达上限自动停止！《{result.title}》已保存 {total_pages} 页（{stats.quota_reason}）")
        else:
            on_progress("下载完成", 100)
            log(
                f"全部完成！《{result.title}》共 {total_pages} 页"
                + (
                    f" -> 已归类至「{result.classification.category}」"
                    if result.classification
                    else ""
                )
            )
        return result
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
