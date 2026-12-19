from __future__ import annotations

import html
import os
import threading
from collections import OrderedDict
import posixpath
import re
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union


# Defensive read limits against zip bombs and oversized entries
MAX_XML_BYTES = 4 * 1024 * 1024        # 4 MiB for container.xml / OPF / NCX / NAV
MAX_CHAPTER_BYTES = 16 * 1024 * 1024   # 16 MiB for a single XHTML chapter
MAX_COVER_BYTES = 25 * 1024 * 1024     # 25 MiB for cover image bytes

_ENTITY_DECL_RE = re.compile(rb"<!\s*ENTITY\b", re.IGNORECASE)
_XML_ENCODING_RE = re.compile(rb'encoding\s*=\s*["\']([A-Za-z0-9._-]+)["\']', re.IGNORECASE)
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WS_RUN_RE = re.compile(r"[ \t\r\n]+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_COVER_ID_CANDIDATES = {
    "cover",
    "cover-image",
    "cover_image",
    "cover-img",
    "cover_img",
    "coverimage",
    "book-cover",
    "book_cover",
    "frontcover",
    "front-cover",
    "front_cover",
}

_COVER_STEM_CANDIDATES = {
    "cover",
    "cover-image",
    "cover_image",
    "cover-img",
    "cover_img",
    "coverimage",
    "frontcover",
    "front-cover",
    "front_cover",
    "000_cover",
    "bookcover",
}

_IMAGE_EXT_MIME: Dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".avif": "image/avif",
}

_XHTML_MEDIA_TYPES = {
    "application/xhtml+xml",
    "text/html",
    "application/x-dtbook+xml",
    "text/plain",
}
_XHTML_EXTS = {".xhtml", ".html", ".htm", ".xml", ".xht"}

_IGNORED_TEXT_TAGS = {"head", "script", "style", "noscript", "svg", "title"}
_PARAGRAPH_BREAK_TAGS = {
    "p",
    "div",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "li",
    "blockquote",
    "pre",
    "section",
    "article",
    "header",
    "footer",
    "aside",
    "hr",
    "tr",
    "dt",
    "dd",
    "figcaption",
}
_GENERIC_TITLES = {
    "unknown",
    "untitled",
    "document",
    "index",
    "cover",
    "contents",
    "toc",
}


def _local_name(tag: str) -> str:
    """Return XML local tag name stripped of `{namespace}` prefix."""
    if not tag:
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    if ":" in tag:
        return tag.rsplit(":", 1)[1].lower()
    return tag.lower()


def _get_attr_ci(elem: ET.Element, name: str) -> str:
    """Lookup XML attribute by case-insensitive local name."""
    target = name.lower()
    for k, v in elem.attrib.items():
        if _local_name(k) == target:
            return (v or "").strip()
    return ""


def _is_safe_zip_member_name(name: str) -> bool:
    """Return True if a ZIP entry name is strictly relative and free of path traversal."""
    if not name or "\x00" in name:
        return False
    norm = name.replace("\\", "/")
    if norm.startswith("/") or _WIN_DRIVE_RE.match(norm):
        return False
    segments = norm.split("/")
    for seg in segments:
        if seg == "..":
            return False
    return any(seg and seg != "." for seg in segments)


def _canonical_zip_key(name: str) -> str:
    """Canonicalize a validated ZIP member path into clean POSIX form."""
    parts = [seg for seg in name.replace("\\", "/").split("/") if seg and seg != "."]
    return "/".join(parts)


def _resolve_epub_href(base_dir: str, rel_href: str) -> Optional[str]:
    """Safely resolve a relative EPUB href against `base_dir` without allowing root escape."""
    raw = (rel_href or "").strip()
    if not raw or "\x00" in raw:
        return None
    # Strip fragment (#id) and query (?foo=bar)
    raw = raw.split("#", 1)[0].split("?", 1)[0].strip()
    if not raw:
        return None
    if _URI_SCHEME_RE.match(raw) or _WIN_DRIVE_RE.match(raw):
        return None

    for candidate in (raw, urllib.parse.unquote(raw)):
        norm_cand = candidate.replace("\\", "/")
        if "\x00" in norm_cand or norm_cand.startswith("/") or _WIN_DRIVE_RE.match(norm_cand):
            return None

    unquoted = urllib.parse.unquote(raw).replace("\\", "/")
    base_clean = (base_dir or "").replace("\\", "/")
    if base_clean.startswith("/") or _WIN_DRIVE_RE.match(base_clean):
        return None

    stack: List[str] = []
    for seg in base_clean.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            return None
        stack.append(seg)

    for seg in unquoted.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if not stack:
                return None  # Zip-slip attempt escaping archive root
            stack.pop()
        else:
            stack.append(seg)

    if not stack:
        return None
    return "/".join(stack)


class _SafeZipIndex:
    """Safe, zip-slip-filtered member index over an open EPUB ZipFile."""

    def __init__(self, zf: zipfile.ZipFile) -> None:
        self.zf = zf
        self.exact: Dict[str, zipfile.ZipInfo] = {}
        self.lower: Dict[str, zipfile.ZipInfo] = {}
        self.ordered_paths: List[str] = []

        for info in zf.infolist():
            if info.is_dir():
                continue
            if not _is_safe_zip_member_name(info.filename):
                continue
            key = _canonical_zip_key(info.filename)
            if not key:
                continue
            if key not in self.exact:
                self.exact[key] = info
                self.ordered_paths.append(key)
            low = key.lower()
            if low not in self.lower:
                self.lower[low] = info

    def find(self, path: Optional[str]) -> Optional[Tuple[str, zipfile.ZipInfo]]:
        if not path:
            return None
        key = _canonical_zip_key(path)
        if not key:
            return None
        info = self.exact.get(key)
        if info is not None:
            return key, info
        info_ci = self.lower.get(key.lower())
        if info_ci is not None:
            return _canonical_zip_key(info_ci.filename), info_ci
        return None

    def read_bytes(
        self,
        path: Optional[str],
        *,
        max_bytes: int,
        allow_truncate: bool = False,
    ) -> Optional[Tuple[bytes, bool]]:
        """Read bounded bytes from a safe member; returns `(data, was_truncated)` or `None`."""
        found = self.find(path)
        if found is None:
            return None
        _key, info = found
        if max_bytes <= 0:
            return b"", False
        try:
            with self.zf.open(info, "r") as stream:
                chunks: List[bytes] = []
                total = 0
                limit = max_bytes + 1
                while total < limit:
                    chunk = stream.read(min(65536, limit - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
        except (OSError, zipfile.BadZipFile, RuntimeError, KeyError):
            return None

        raw = b"".join(chunks)
        if len(raw) > max_bytes:
            if allow_truncate:
                return raw[:max_bytes], True
            return None
        return raw, False


def _parse_xml_safe(raw: bytes) -> Optional[ET.Element]:
    """Parse bounded XML bytes while blocking DOCTYPE ENTITY expansion bombs."""
    if not raw or len(raw) > MAX_XML_BYTES:
        return None
    if _ENTITY_DECL_RE.search(raw):
        return None
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        # Retry after stripping UTF-8 BOM or invalid leading bytes if needed
        stripped = raw.lstrip(b"\xef\xbb\xbf \t\r\n")
        if not stripped or _ENTITY_DECL_RE.search(stripped):
            return None
        try:
            return ET.fromstring(stripped)
        except ET.ParseError:
            return None


def _decode_markup_bytes(raw: bytes) -> str:
    """Decode XHTML/HTML bytes honoring BOM, XML encoding declaration, UTF-8, and GB18030."""
    if not raw:
        return ""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")

    head = raw[:512]
    m_enc = _XML_ENCODING_RE.search(head)
    if m_enc:
        declared = m_enc.group(1).decode("ascii", errors="ignore").strip()
        if declared:
            try:
                return raw.decode(declared)
            except (LookupError, UnicodeDecodeError):
                pass

    for enc in ("utf-8", "gb18030", "gbk", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _detect_image_mime_from_bytes(data: bytes) -> Optional[str]:
    if not data or len(data) < 4:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"BM"):
        return "image/bmp"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        major = data[8:12]
        if major in (b"avif", b"avis") or (
            major in (b"mif1", b"msf1") and (b"avif" in data[16:32] or b"avis" in data[16:32])
        ):
            return "image/avif"
    return None


def _is_image_manifest_item(item: Dict[str, Any]) -> bool:
    mt = str(item.get("media_type") or "").lower()
    if mt.startswith("image/") and "svg" not in mt:
        return True
    ext = posixpath.splitext(str(item.get("path") or "").lower())[1]
    return ext in _IMAGE_EXT_MIME


def _is_xhtml_manifest_item(item: Dict[str, Any]) -> bool:
    mt = str(item.get("media_type") or "").lower()
    if mt in _XHTML_MEDIA_TYPES:
        return True
    ext = posixpath.splitext(str(item.get("path") or "").lower())[1]
    return ext in _XHTML_EXTS


def _find_opf_path(index: _SafeZipIndex) -> Optional[str]:
    """Locate the OPF package document path via `META-INF/container.xml` (with safe fallback)."""
    container_res = index.read_bytes("META-INF/container.xml", max_bytes=MAX_XML_BYTES)
    if container_res is not None:
        root = _parse_xml_safe(container_res[0])
        if root is not None:
            preferred: Optional[str] = None
            fallback: Optional[str] = None
            for elem in root.iter():
                if _local_name(elem.tag) != "rootfile":
                    continue
                full_path = _get_attr_ci(elem, "full-path")
                resolved = _resolve_epub_href("", full_path)
                if not resolved or index.find(resolved) is None:
                    continue
                media_type = _get_attr_ci(elem, "media-type").lower()
                if media_type == "application/oebps-package+xml" and preferred is None:
                    preferred = resolved
                elif fallback is None:
                    fallback = resolved
            if preferred:
                return preferred
            if fallback:
                return fallback

    # Fallback: first `.opf` file among safe zip members
    for path in index.ordered_paths:
        if path.lower().endswith(".opf"):
            return path
    return None


def _clean_inline_text(text: str) -> str:
    if not text:
        return ""
    cleaned = _WS_RUN_RE.sub(" ", html.unescape(text)).strip()
    return cleaned


def _parse_opf_document(index: _SafeZipIndex) -> Optional[Dict[str, Any]]:
    """Parse OPF metadata, manifest, spine, and guide from an indexed EPUB archive."""
    opf_path = _find_opf_path(index)
    if not opf_path:
        return None
    opf_res = index.read_bytes(opf_path, max_bytes=MAX_XML_BYTES)
    if opf_res is None:
        return None
    root = _parse_xml_safe(opf_res[0])
    if root is None:
        return None

    opf_dir = posixpath.dirname(opf_path)

    titles: List[str] = []
    creators: List[str] = []
    languages: List[str] = []
    descriptions: List[str] = []
    cover_meta_values: List[str] = []

    manifest: Dict[str, Dict[str, Any]] = {}
    manifest_order: List[Dict[str, Any]] = []
    spine_items: List[Tuple[str, bool]] = []
    spine_toc_id = ""
    guide_cover_href = ""

    for child in root:
        lname = _local_name(child.tag)
        if lname == "metadata":
            for meta_el in child.iter():
                ml = _local_name(meta_el.tag)
                text_val = _clean_inline_text("".join(meta_el.itertext()))
                if ml == "title" and text_val:
                    titles.append(text_val)
                elif ml == "creator" and text_val:
                    if text_val not in creators:
                        creators.append(text_val)
                elif ml == "language" and text_val:
                    languages.append(text_val)
                elif ml == "description" and text_val:
                    plain_desc = _clean_inline_text(_HTML_TAG_RE.sub(" ", text_val))
                    if plain_desc:
                        descriptions.append(plain_desc)
                elif ml == "meta":
                    m_name = _get_attr_ci(meta_el, "name").lower()
                    m_prop = _get_attr_ci(meta_el, "property").lower()
                    m_content = _get_attr_ci(meta_el, "content")
                    if m_name == "cover" and m_content:
                        cover_meta_values.append(m_content)
                    elif m_prop == "cover" and (m_content or text_val):
                        cover_meta_values.append(m_content or text_val)

        elif lname == "manifest":
            for item_el in child:
                if _local_name(item_el.tag) != "item":
                    continue
                item_id = _get_attr_ci(item_el, "id")
                href = _get_attr_ci(item_el, "href")
                media_type = _get_attr_ci(item_el, "media-type").lower()
                props_raw = _get_attr_ci(item_el, "properties")
                props = {p.lower() for p in props_raw.split() if p.strip()}
                resolved = _resolve_epub_href(opf_dir, href)
                if not resolved:
                    continue
                entry = {
                    "id": item_id,
                    "href": href,
                    "path": resolved,
                    "media_type": media_type,
                    "properties": props,
                }
                if item_id:
                    manifest[item_id] = entry
                manifest_order.append(entry)

        elif lname == "spine":
            spine_toc_id = _get_attr_ci(child, "toc")
            for ref_el in child:
                if _local_name(ref_el.tag) != "itemref":
                    continue
                idref = _get_attr_ci(ref_el, "idref")
                linear = _get_attr_ci(ref_el, "linear").lower() != "no"
                if idref:
                    spine_items.append((idref, linear))

        elif lname == "guide":
            for ref_el in child:
                if _local_name(ref_el.tag) != "reference":
                    continue
                if _get_attr_ci(ref_el, "type").lower() == "cover":
                    href = _get_attr_ci(ref_el, "href")
                    resolved = _resolve_epub_href(opf_dir, href)
                    if resolved and not guide_cover_href:
                        guide_cover_href = resolved

    return {
        "opf_path": opf_path,
        "opf_dir": opf_dir,
        "title": titles[0] if titles else "",
        "author": ", ".join(creators),
        "language": languages[0] if languages else "",
        "description": descriptions[0] if descriptions else "",
        "cover_meta_values": cover_meta_values,
        "manifest": manifest,
        "manifest_order": manifest_order,
        "spine_items": spine_items,
        "spine_toc_id": spine_toc_id,
        "guide_cover_href": guide_cover_href,
    }


class _FirstImageExtractor(HTMLParser):
    """Extract first `<img src=...>` or SVG `<image href=...>` from a cover wrapper XHTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.image_href: Optional[str] = None

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if self.image_href is not None:
            return
        t = tag.lower()
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs}
        if t == "img" and attr_map.get("src"):
            self.image_href = attr_map["src"]
        elif t == "image":
            for key in ("xlink:href", "href"):
                if attr_map.get(key):
                    self.image_href = attr_map[key]
                    return


def _extract_cover_from_xhtml_wrapper(index: _SafeZipIndex, xhtml_path: str) -> Optional[str]:
    res = index.read_bytes(xhtml_path, max_bytes=MAX_XML_BYTES, allow_truncate=True)
    if res is None:
        return None
    parser = _FirstImageExtractor()
    try:
        parser.feed(_decode_markup_bytes(res[0]))
        parser.close()
    except Exception:
        return None
    if not parser.image_href:
        return None
    resolved = _resolve_epub_href(posixpath.dirname(xhtml_path), parser.image_href)
    if resolved and index.find(resolved) is not None:
        return resolved
    return None


def _resolve_cover_path(index: _SafeZipIndex, opf: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """Find the best internal cover image path and declared MIME type."""
    manifest: Dict[str, Dict[str, Any]] = opf["manifest"]
    manifest_order: List[Dict[str, Any]] = opf["manifest_order"]

    def _check_item(item: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        path = str(item.get("path") or "")
        if not path or index.find(path) is None:
            return None
        if _is_image_manifest_item(item):
            return path, str(item.get("media_type") or "")
        if _is_xhtml_manifest_item(item):
            inner_img = _extract_cover_from_xhtml_wrapper(index, path)
            if inner_img:
                ext = posixpath.splitext(inner_img.lower())[1]
                return inner_img, _IMAGE_EXT_MIME.get(ext, "")
        return None

    # 1. EPUB3 manifest item with `properties="cover-image"`
    for item in manifest_order:
        if "cover-image" in item["properties"]:
            hit = _check_item(item)
            if hit:
                return hit

    # 2. EPUB2 `<meta name="cover" content="...">` (matching id, href, or basename)
    for cover_val in opf["cover_meta_values"]:
        val_clean = cover_val.strip()
        if not val_clean:
            continue
        direct = manifest.get(val_clean)
        if direct:
            hit = _check_item(direct)
            if hit:
                return hit
        val_low = val_clean.lower()
        for item in manifest_order:
            if (
                item["id"].lower() == val_low
                or item["href"].lower() == val_low
                or posixpath.basename(item["path"]).lower() == val_low
            ):
                hit = _check_item(item)
                if hit:
                    return hit

    # 3. OPF2 `<guide><reference type="cover" href="..."/>`
    guide_href = opf.get("guide_cover_href") or ""
    if guide_href and index.find(guide_href) is not None:
        ext = posixpath.splitext(guide_href.lower())[1]
        if ext in _IMAGE_EXT_MIME:
            return guide_href, _IMAGE_EXT_MIME[ext]
        inner_img = _extract_cover_from_xhtml_wrapper(index, guide_href)
        if inner_img:
            inner_ext = posixpath.splitext(inner_img.lower())[1]
            return inner_img, _IMAGE_EXT_MIME.get(inner_ext, "")

    # 4. Manifest image item with cover-like ID or filename
    for item in manifest_order:
        if not _is_image_manifest_item(item):
            continue
        item_id = item["id"].lower()
        stem = posixpath.splitext(posixpath.basename(item["path"]))[0].lower()
        if item_id in _COVER_ID_CANDIDATES or stem in _COVER_STEM_CANDIDATES:
            hit = _check_item(item)
            if hit:
                return hit

    for item in manifest_order:
        if not _is_image_manifest_item(item):
            continue
        item_id = item["id"].lower()
        stem = posixpath.splitext(posixpath.basename(item["path"]))[0].lower()
        if "cover" in item_id or "cover" in stem:
            hit = _check_item(item)
            if hit:
                return hit

    # 5. Last fallback: safe image entry in archive named *cover*
    cover_candidates: List[str] = []
    for path in index.ordered_paths:
        ext = posixpath.splitext(path.lower())[1]
        if ext not in _IMAGE_EXT_MIME:
            continue
        stem = posixpath.splitext(posixpath.basename(path))[0].lower()
        if stem in _COVER_STEM_CANDIDATES or stem.startswith("cover"):
            cover_candidates.append(path)
    if cover_candidates:
        cover_candidates.sort(key=lambda p: (p.count("/"), len(p), p.lower()))
        chosen = cover_candidates[0]
        ext = posixpath.splitext(chosen.lower())[1]
        return chosen, _IMAGE_EXT_MIME.get(ext, "")

    return None, ""


def _read_cover_from_index(index: _SafeZipIndex, opf: Dict[str, Any]) -> Optional[Tuple[bytes, str]]:
    cover_path, declared_mime = _resolve_cover_path(index, opf)
    if not cover_path:
        return None
    res = index.read_bytes(cover_path, max_bytes=MAX_COVER_BYTES, allow_truncate=False)
    if res is None:
        return None
    raw_bytes, _trunc = res
    if not raw_bytes:
        return None
    magic_mime = _detect_image_mime_from_bytes(raw_bytes)
    ext = posixpath.splitext(cover_path.lower())[1]
    mime = magic_mime or (declared_mime if declared_mime.startswith("image/") else "") or _IMAGE_EXT_MIME.get(ext, "")
    if not mime or not mime.startswith("image/"):
        return None
    return raw_bytes, mime


class _NavTocParser(HTMLParser):
    """Parse EPUB3 NAV XHTML `<nav epub:type="toc">` anchor titles."""

    def __init__(self, base_dir: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_dir = base_dir
        self._in_toc_nav = False
        self._nav_depth = 0
        self._in_any_nav = False
        self._any_nav_depth = 0
        self._cur_href: Optional[str] = None
        self._cur_text: List[str] = []
        self.toc_entries: List[Tuple[str, str]] = []
        self.fallback_entries: List[Tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs}
        if t == "nav":
            nav_type = (attr_map.get("epub:type") or attr_map.get("type") or attr_map.get("role") or "").lower()
            nav_types = set(nav_type.split())
            if self._in_toc_nav:
                self._nav_depth += 1
            elif "toc" in nav_types or "doc-toc" in nav_types:
                self._in_toc_nav = True
                self._nav_depth = 1

            if self._in_any_nav:
                self._any_nav_depth += 1
            else:
                self._in_any_nav = True
                self._any_nav_depth = 1
        elif t == "a" and (self._in_toc_nav or self._in_any_nav):
            href = attr_map.get("href") or ""
            resolved = _resolve_epub_href(self.base_dir, href)
            if resolved:
                self._cur_href = resolved
                self._cur_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "a" and self._cur_href is not None:
            label = _clean_inline_text("".join(self._cur_text))
            if label:
                if self._in_toc_nav:
                    self.toc_entries.append((self._cur_href, label))
                elif self._in_any_nav:
                    self.fallback_entries.append((self._cur_href, label))
            self._cur_href = None
            self._cur_text = []
        elif t == "nav":
            if self._in_toc_nav:
                self._nav_depth -= 1
                if self._nav_depth <= 0:
                    self._in_toc_nav = False
                    self._nav_depth = 0
            if self._in_any_nav:
                self._any_nav_depth -= 1
                if self._any_nav_depth <= 0:
                    self._in_any_nav = False
                    self._any_nav_depth = 0

    def handle_data(self, data: str) -> None:
        if self._cur_href is not None:
            self._cur_text.append(data)


def _parse_toc_titles(index: _SafeZipIndex, opf: Dict[str, Any]) -> Dict[str, str]:
    """Extract `normalized_zip_path -> chapter_title` from EPUB3 NAV and EPUB2 NCX."""
    titles: Dict[str, str] = {}
    titles_lower: Dict[str, str] = {}

    def _add(path: str, label: str) -> None:
        clean_label = _clean_inline_text(label)
        if not path or not clean_label:
            return
        if path not in titles:
            titles[path] = clean_label
        low = path.lower()
        if low not in titles_lower:
            titles_lower[low] = clean_label

    manifest: Dict[str, Dict[str, Any]] = opf["manifest"]
    manifest_order: List[Dict[str, Any]] = opf["manifest_order"]

    # 1. EPUB3 NAV document (`properties="nav"`)
    for item in manifest_order:
        if "nav" not in item["properties"]:
            continue
        nav_path = item["path"]
        nav_res = index.read_bytes(nav_path, max_bytes=MAX_XML_BYTES)
        if nav_res is None:
            continue
        parser = _NavTocParser(posixpath.dirname(nav_path))
        try:
            parser.feed(_decode_markup_bytes(nav_res[0]))
            parser.close()
        except Exception:
            continue
        entries = parser.toc_entries or parser.fallback_entries
        for href_path, label in entries:
            _add(href_path, label)
        break

    # 2. EPUB2 NCX document (`<spine toc="...">` or `application/x-dtbncx+xml`)
    ncx_path: Optional[str] = None
    toc_id = opf.get("spine_toc_id") or ""
    if toc_id and toc_id in manifest:
        ncx_path = manifest[toc_id]["path"]
    if not ncx_path:
        for item in manifest_order:
            if item["media_type"] == "application/x-dtbncx+xml" or item["path"].lower().endswith(".ncx"):
                ncx_path = item["path"]
                break

    if ncx_path:
        ncx_res = index.read_bytes(ncx_path, max_bytes=MAX_XML_BYTES)
        if ncx_res is not None:
            ncx_root = _parse_xml_safe(ncx_res[0])
            if ncx_root is not None:
                ncx_dir = posixpath.dirname(ncx_path)
                for elem in ncx_root.iter():
                    if _local_name(elem.tag) != "navpoint":
                        continue
                    label_text = ""
                    src_href = ""
                    for child in elem:
                        cl = _local_name(child.tag)
                        if cl == "navlabel" and not label_text:
                            for sub in child.iter():
                                if _local_name(sub.tag) == "text":
                                    label_text = _clean_inline_text("".join(sub.itertext()))
                                    if label_text:
                                        break
                        elif cl == "content" and not src_href:
                            src_href = _get_attr_ci(child, "src")
                    if label_text and src_href:
                        resolved = _resolve_epub_href(ncx_dir, src_href)
                        if resolved:
                            _add(resolved, label_text)

    # Merge lowercase keys without overwriting exact paths
    merged = dict(titles)
    for k_low, v in titles_lower.items():
        if k_low not in merged:
            merged[k_low] = v
    return merged


class _HeadingSniffer(HTMLParser):
    """Lightweight sniffer to extract `<title>` or `<h1>`-`<h3>` from an XHTML chapter."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._capture_tag: Optional[str] = None
        self._buf: List[str] = []
        self.heading: str = ""
        self.doc_title: str = ""

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in ("h1", "h2", "h3") and not self.heading:
            self._capture_tag = t
            self._buf = []
        elif t == "title" and not self.doc_title:
            self._capture_tag = "title"
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._capture_tag == t:
            text = _clean_inline_text("".join(self._buf))
            if text:
                if t == "title" and not self.doc_title:
                    self.doc_title = text
                elif t in ("h1", "h2", "h3") and not self.heading:
                    self.heading = text
            self._capture_tag = None
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._capture_tag is not None:
            self._buf.append(data)


def _sniff_chapter_title(index: _SafeZipIndex, chapter_path: str) -> str:
    """Peek at the start of an XHTML chapter to recover an `<h1>` or `<title>` heading."""
    res = index.read_bytes(chapter_path, max_bytes=65536, allow_truncate=True)
    if res is None:
        return ""
    sniffer = _HeadingSniffer()
    try:
        sniffer.feed(_decode_markup_bytes(res[0]))
        sniffer.close()
    except Exception:
        return ""
    for cand in (sniffer.heading, sniffer.doc_title):
        clean = _clean_inline_text(cand)
        if clean and clean.lower() not in _GENERIC_TITLES:
            return clean[:120]
    return ""


def _resolve_spine_chapters(index: _SafeZipIndex, opf: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Build ordered spine chapter descriptors with TOC/heading titles."""
    manifest: Dict[str, Dict[str, Any]] = opf["manifest"]
    spine_items: List[Tuple[str, bool]] = opf["spine_items"]

    linear_entries: List[Dict[str, Any]] = []
    all_entries: List[Dict[str, Any]] = []
    seen_paths: Set[str] = set()

    for idref, is_linear in spine_items:
        item = manifest.get(idref)
        if not item:
            continue
        path = item["path"]
        if not _is_xhtml_manifest_item(item):
            continue
        if index.find(path) is None:
            continue
        if path.lower() in seen_paths:
            continue
        seen_paths.add(path.lower())
        all_entries.append(item)
        if is_linear:
            linear_entries.append(item)

    chosen_items = linear_entries if linear_entries else all_entries
    if not chosen_items:
        return []

    toc_titles = _parse_toc_titles(index, opf)
    chapters: List[Dict[str, Any]] = []
    for idx, item in enumerate(chosen_items):
        path = item["path"]
        title = toc_titles.get(path) or toc_titles.get(path.lower()) or ""
        if not title:
            title = _sniff_chapter_title(index, path)
        if not title:
            title = f"第 {idx + 1} 章"
        chapters.append(
            {
                "index": idx,
                "title": title,
                "href": path,
            }
        )
    return chapters


class _XHTMLTextExtractor(HTMLParser):
    """Strip XHTML tags cleanly into well-paragraphed plain text (`\\n\\n` between blocks)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_stack: List[str] = []
        self._pre_depth: int = 0
        self._chunks: List[str] = []

    def _emit_break(self) -> None:
        self._chunks.append("\n\n")

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _IGNORED_TEXT_TAGS:
            self._skip_stack.append(t)
            return
        if self._skip_stack:
            return
        if t == "pre":
            self._pre_depth += 1
            self._emit_break()
        elif t == "br":
            self._emit_break()
        elif t in _PARAGRAPH_BREAK_TAGS:
            self._emit_break()

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if self._skip_stack:
            return
        if t in ("br", "hr") or t in _PARAGRAPH_BREAK_TAGS:
            self._emit_break()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._skip_stack:
            if t in self._skip_stack:
                while self._skip_stack:
                    popped = self._skip_stack.pop()
                    if popped == t:
                        break
            return
        if t == "pre":
            self._pre_depth = max(0, self._pre_depth - 1)
            self._emit_break()
        elif t in _PARAGRAPH_BREAK_TAGS:
            self._emit_break()

    def handle_data(self, data: str) -> None:
        if self._skip_stack or not data:
            return
        if self._pre_depth > 0:
            self._chunks.append(data.replace("\r\n", "\n").replace("\r", "\n"))
            return
        # Collapse XML pretty-print newlines/tabs inside inline text while keeping text clean
        cleaned = data.replace("\r\n", "\n").replace("\r", "\n")
        cleaned = re.sub(r"[ \t\n]+", " ", cleaned)
        self._chunks.append(cleaned)

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        paragraphs: List[str] = []
        for block in raw.split("\n\n"):
            lines = [line.strip(" \t\xa0") for line in block.split("\n")]
            non_empty = [ln for ln in lines if ln.strip()]
            if non_empty:
                paragraphs.append("\n".join(non_empty))
        return "\n\n".join(paragraphs)


def _xhtml_bytes_to_text(raw: bytes) -> str:
    markup = _decode_markup_bytes(raw)
    if not markup:
        return ""
    extractor = _XHTMLTextExtractor()
    try:
        extractor.feed(markup)
        extractor.close()
    except Exception:
        # Fallback regex strip if HTMLParser encounters pathological markup
        stripped = _HTML_TAG_RE.sub("\n\n", markup)
        return _clean_inline_text(stripped)
    return extractor.get_text()


def _open_epub_and_parse(
    epub_path: Union[str, Path],
) -> Optional[Tuple[zipfile.ZipFile, _SafeZipIndex, Dict[str, Any]]]:
    path = Path(epub_path)
    if not path.is_file():
        return None
    try:
        zf = zipfile.ZipFile(path, "r")
    except (OSError, zipfile.BadZipFile):
        return None
    try:
        index = _SafeZipIndex(zf)
        opf = _parse_opf_document(index)
        if opf is None:
            zf.close()
            return None
        return zf, index, opf
    except Exception:
        zf.close()
        return None


def _build_metadata_dict(index: _SafeZipIndex, opf: Dict[str, Any], chapters: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    cover_path, _mime = _resolve_cover_path(index, opf)
    has_cover = False
    if cover_path:
        found = index.find(cover_path)
        if found is not None and 0 < found[1].file_size <= MAX_COVER_BYTES:
            has_cover = True
    return {
        "title": opf["title"],
        "author": opf["author"],
        "language": opf["language"],
        "description": opf["description"],
        "chapter_count": len(chapters),
        "has_cover": has_cover,
    }


# Keep only small immutable chapter descriptors, never file handles or text.
_SPINE_CACHE: OrderedDict = OrderedDict()
_SPINE_LOCK = threading.Lock()


def _chapter_index(index: _SafeZipIndex, opf: Dict[str, Any]) -> List[Dict[str, Any]]:
    try:
        stat = os.fstat(index.zf.fp.fileno())
        key = (index.zf.filename, stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
    except (AttributeError, OSError, ValueError):
        return _resolve_spine_chapters(index, opf)
    with _SPINE_LOCK:
        hit = _SPINE_CACHE.get(key)
        if hit is not None:
            _SPINE_CACHE.move_to_end(key)
            return [dict(index=i, title=title, href=href) for i, (title, href) in enumerate(hit)]
    chapters = _resolve_spine_chapters(index, opf)
    if len(chapters) <= 4096 and sum(len(c["title"]) + len(c["href"]) for c in chapters) <= 256_000:
        with _SPINE_LOCK:
            _SPINE_CACHE[key] = tuple((c["title"], c["href"]) for c in chapters)
            if len(_SPINE_CACHE) > 16:
                _SPINE_CACHE.popitem(last=False)
    return chapters


def read_epub_book_info(epub_path: Union[str, Path]) -> Optional[Dict[str, Any]]:
    """Open an EPUB once and return `{"metadata": ..., "chapters": [...]}` or `None` if invalid."""
    opened = _open_epub_and_parse(epub_path)
    if opened is None:
        return None
    zf, index, opf = opened
    try:
        chapters = _chapter_index(index, opf)
        metadata = _build_metadata_dict(index, opf, chapters)
        return {"metadata": metadata, "chapters": chapters}
    finally:
        zf.close()


def read_epub_chapter_with_info(
    epub_path: Union[str, Path],
    chapter_index: int = 0,
    *,
    max_chars: int = 200000,
) -> Optional[Dict[str, Any]]:
    """Open an EPUB once and return metadata, chapters, and the requested chapter's plain text."""
    if chapter_index < 0:
        return None
    opened = _open_epub_and_parse(epub_path)
    if opened is None:
        return None
    zf, index, opf = opened
    try:
        chapters = _chapter_index(index, opf)
        if chapter_index >= len(chapters):
            return None
        chapter_info = chapters[chapter_index]
        raw_res = index.read_bytes(
            chapter_info["href"],
            max_bytes=MAX_CHAPTER_BYTES,
            allow_truncate=True,
        )
        if raw_res is None:
            return None
        raw_bytes, bytes_truncated = raw_res
        full_text = _xhtml_bytes_to_text(raw_bytes)
        total_chars = len(full_text)
        limit = int(max_chars) if max_chars and max_chars > 0 else 0
        truncated = bytes_truncated
        if limit > 0 and total_chars > limit:
            text_out = full_text[:limit]
            truncated = True
        else:
            text_out = full_text

        metadata = _build_metadata_dict(index, opf, chapters)
        return {
            "metadata": metadata,
            "chapters": chapters,
            "chapter": {
                "index": chapter_info["index"],
                "title": chapter_info["title"],
                "chapter_count": len(chapters),
                "total_chars": total_chars,
                "returned_chars": len(text_out),
                "truncated": truncated,
                "text": text_out,
            },
        }
    finally:
        zf.close()


def parse_epub_metadata(epub_path: Union[str, Path]) -> Dict[str, Any]:
    """Parse EPUB metadata from `META-INF/container.xml` -> OPF `<metadata>` + `<spine>`."""
    info = read_epub_book_info(epub_path)
    if info is None:
        return {
            "title": "",
            "author": "",
            "language": "",
            "description": "",
            "chapter_count": 0,
            "has_cover": False,
        }
    return info["metadata"]


def extract_epub_cover_bytes(epub_path: Union[str, Path]) -> Optional[Tuple[bytes, str]]:
    """Extract embedded EPUB cover image bytes and MIME type safely, or `None` if unavailable."""
    opened = _open_epub_and_parse(epub_path)
    if opened is None:
        return None
    zf, index, opf = opened
    try:
        return _read_cover_from_index(index, opf)
    finally:
        zf.close()


def list_epub_chapters(epub_path: Union[str, Path]) -> List[Dict[str, Any]]:
    """Return ordered EPUB spine chapters `[{"index": 0, "title": "...", "href": "..."}]`."""
    info = read_epub_book_info(epub_path)
    if info is None:
        return []
    return info["chapters"]


def read_epub_chapter_text(
    epub_path: Union[str, Path],
    chapter_index: int = 0,
    *,
    max_chars: int = 200000,
) -> Optional[Dict[str, Any]]:
    """Read and cleanly strip an EPUB spine chapter's XHTML into well-paragraphed plain text."""
    bundle = read_epub_chapter_with_info(epub_path, chapter_index=chapter_index, max_chars=max_chars)
    if bundle is None:
        return None
    return bundle["chapter"]
