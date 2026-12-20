from __future__ import annotations

import io
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import unicodedata
import uuid
import xml.etree.ElementTree as ET
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

from .categorizer import (
    CategoryRule,
    ClassificationResult,
    DEFAULT_CATEGORY_NAMES,
    DEFAULT_LIBRARY_ROOT,
    classify_comic,
    load_category_rules,
    resolve_target_dir,
)
from .epub_reader import (
    extract_epub_cover_bytes,
    read_epub_book_info,
    read_epub_chapter_with_info,
)
from .packager import NOVEL_EXTS, VIDEO_EXTS
from .parser import ARCHIVE_EXTS, IMAGE_EXTS, sanitize_filename


MAX_CBZ_PAGE_BYTES = 96 * 1024 * 1024
MAX_CBZ_CACHE_BYTES = 4 * 1024 ** 3
_PATH_COLUMNS = ("folder_path", "cbz_path", "pdf_path")
_PATH_COLLATION = "NOCASE" if os.name == "nt" else "BINARY"
_SOURCE_FILTER = "chat != '' AND post_id IS NOT NULL AND post_id > 0"
_SOURCE_QUERY = f"SELECT * FROM comics WHERE {_SOURCE_FILTER} AND LOWER(chat) = LOWER(?) AND post_id = ? LIMIT 1"

THUMB_MAX_SIZE: Tuple[int, int] = (360, 500)
_COVER_NAME_RE = re.compile(r"^(?:000_)?cover", re.IGNORECASE)
_ATTACHMENT_DIR_NAMES = {"附件", "attachments", "attachment"}
_VIDEO_DIR_NAMES = {"视频", "videos", "video"}
_NOVEL_DIR_NAMES = {"小说", "novels", "novel"}
_MEDIA_SUBDIR_NAMES = _ATTACHMENT_DIR_NAMES | _VIDEO_DIR_NAMES | _NOVEL_DIR_NAMES
_IGNORED_FILENAMES = {".ds_store", "thumbs.db", "desktop.ini", "comicinfo.xml", ".post_id", ".cache_meta.json"}
_TEXT_NOVEL_EXTS = {".txt", ".md"}
_READABLE_NOVEL_EXTS = _TEXT_NOVEL_EXTS | {".epub"}
_VALID_CONTENT_TYPES = {"comic", "anime", "video", "novel", "mixed"}
_MEDIA_KIND_RANK = {"video": 0, "novel": 1, "archive": 2, "attachment": 3}

_SOURCE_TG_URL_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/(?:c/)?([^/?#]+)/(\d+)",
    re.IGNORECASE,
)
_SOURCE_TELEGRAPH_RE = re.compile(
    r"(?:https?://)?(?:telegra\.ph|graph\.org)/([^/?#]+)",
    re.IGNORECASE,
)
_DEDUP_FILE_EXT_RE = re.compile(
    r"\.(?:cbz|cbr|pdf|epub|mobi|azw3|fb2|txt|md|mp4|mkv|mov|avi|webm|zip|rar|7z)$",
    re.IGNORECASE,
)
_DEDUP_BRACKET_RE = re.compile(r"[\[\(【（]([^\]\)】）]{1,40})[\]\)】）]")
_DEDUP_NOISE_TOKEN_RE = re.compile(
    r"^(?:汉化|中文|中国翻訳|中国翻译|翻訳|翻译|无修|无删减|去码|全彩|彩页|高清|重制|修正|完结|完本|完整版|精校|校对|"
    r"韩漫|日漫|国漫|同人|单行本|短篇|条漫|熟肉|生肉|字幕组|典藏|收藏|合集|更新|"
    r"digital|dl版|dl|cn|zh|chs|cht|raw|uncensored|chinese|eng|english|"
    r"1080p|2160p|4k|720p|bdrip|webrip|hevc|x265|x264|copy|副本|重复|重制版)$",
    re.IGNORECASE,
)
_DEDUP_LEADING_ZERO_RE = re.compile(r"(?<!\d)0+(\d+)")
_DEDUP_NON_WORD_RE = re.compile(r"[\W_]+")

_IMAGE_MIME_MAP = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".gif": "image/gif",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".avif": "image/avif",
}

_VIDEO_MIME_MAP = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".webm": "video/webm",
    ".flv": "video/x-flv",
    ".ts": "video/mp2t",
    ".wmv": "video/x-ms-wmv",
}

_NOVEL_MIME_MAP = {
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".epub": "application/epub+zip",
    ".mobi": "application/x-mobipocket-ebook",
    ".azw3": "application/vnd.amazon.ebook",
    ".fb2": "application/x-fictionbook+xml",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".rtf": "application/rtf",
}

_ARCHIVE_MIME_MAP = {
    ".pdf": "application/pdf",
    ".cbz": "application/vnd.comicbook+zip",
    ".cbr": "application/vnd.comicbook-rar",
    ".zip": "application/zip",
    ".rar": "application/vnd.rar",
    ".7z": "application/x-7z-compressed",
}


class ComicNotFoundError(KeyError):
    """Raised when a comic ID does not exist in the library index."""


@dataclass
class ComicRecord:
    id: str
    chat: str
    post_id: Optional[int]
    source_url: str
    title: str
    category: str
    series_name: Optional[str]
    author: Optional[str]
    tags_json: str
    channel_name: str
    page_count: int
    cover_count: int
    attachment_count: int
    folder_path: Optional[str]
    cbz_path: Optional[str]
    pdf_path: Optional[str]
    thumb_path: Optional[str]
    total_bytes: int
    created_at: float
    updated_at: float
    content_type: str = "comic"
    video_count: int = 0
    novel_count: int = 0

    @property
    def tags(self) -> List[str]:
        try:
            data = json.loads(self.tags_json or "[]")
            if isinstance(data, list):
                return [str(x) for x in data if str(x).strip()]
        except Exception:
            pass
        return []

    @property
    def is_cover_only(self) -> bool:
        return self.cover_count > 0 and not (
            self.page_count or self.video_count or self.novel_count or self.attachment_count
        )

    @property
    def total_pages(self) -> int:
        return int(self.page_count or 0) + int(self.cover_count or 0)

    def to_dict(self, *, include_media: bool = True) -> Dict[str, Any]:
        media_file_paths: List[str] = []
        if include_media and self.folder_path:
            fp = Path(self.folder_path)
            if fp.is_dir():
                media_file_paths = [str(p) for p, _kind, _rel in _list_folder_media_files(fp)]
        elif include_media and self.pdf_path:
            pp = Path(self.pdf_path)
            if pp.is_file():
                media_file_paths = [str(pp)]

        return {
            "id": self.id,
            "chat": self.chat,
            "post_id": self.post_id,
            "source_url": self.source_url,
            "title": self.title,
            "category": self.category,
            "series_name": self.series_name,
            "author": self.author,
            "tags": self.tags,
            "tags_json": self.tags_json,
            "channel_name": self.channel_name,
            "page_count": self.page_count,
            "cover_count": self.cover_count,
            "total_pages": self.total_pages,
            "attachment_count": self.attachment_count,
            "content_type": self.content_type,
            "video_count": self.video_count,
            "novel_count": self.novel_count,
            "media_files": media_file_paths,
            "folder_path": self.folder_path,
            "cbz_path": self.cbz_path,
            "pdf_path": self.pdf_path,
            "thumb_path": self.thumb_path,
            "total_bytes": self.total_bytes,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "has_folder": bool(self.folder_path and Path(self.folder_path).is_dir()),
            "has_cbz": bool(self.cbz_path and Path(self.cbz_path).is_file()),
            "has_pdf": bool(self.pdf_path and Path(self.pdf_path).is_file()),
            "has_thumb": bool(self.thumb_path and Path(self.thumb_path).is_file()),
            "has_videos": self.video_count > 0,
            "has_novels": self.novel_count > 0,
        }


def _norm_path_key(path: Optional[Union[str, Path]]) -> str:
    if not path:
        return ""
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except OSError:
        return os.path.normcase(str(path))


def _is_within_root(path: Path, root: Path, *, allow_equal: bool = False) -> bool:
    """Return True if `path` is strictly inside `root` (Windows case- & drive-safe)."""
    try:
        res_path = os.path.normcase(str(path.resolve()))
        res_root = os.path.normcase(str(root.resolve()))
        common = os.path.commonpath([res_root, res_path])
    except (OSError, ValueError, RuntimeError):
        return False
    if common != res_root:
        return False
    if not allow_equal and res_path == res_root:
        return False
    return True


def _is_image_name(name: str) -> bool:
    if not name:
        return False
    base = Path(name).name
    if not base or base.startswith(".") or base.lower() in _IGNORED_FILENAMES:
        return False
    if "__macosx" in name.lower().replace("\\", "/").split("/"):
        return False
    return Path(base).suffix.lower() in IMAGE_EXTS


def _natural_tokens(text: str) -> List[Tuple[int, Any]]:
    parts = re.split(r"(\d+)", (text or "").lower())
    tokens: List[Tuple[int, Any]] = []
    for part in parts:
        if not part:
            continue
        if part.isdigit():
            tokens.append((0, int(part)))
        else:
            tokens.append((1, part))
    return tokens


def _natural_page_sort_key(
    name: str,
) -> Tuple[List[List[Tuple[int, Any]]], int, List[Tuple[int, Any]], str]:
    norm = (name or "").replace("\\", "/").lstrip("/")
    segs = [s for s in norm.split("/") if s]
    if not segs:
        return ([], 1, [], "")
    parent_tokens = [_natural_tokens(seg) for seg in segs[:-1]]
    base = segs[-1]
    cover_rank = 0 if _COVER_NAME_RE.match(base) else 1
    file_tokens = _natural_tokens(Path(base).stem)
    return (parent_tokens, cover_rank, file_tokens, norm.lower())


def _mime_for_image(name: str) -> str:
    return _IMAGE_MIME_MAP.get(Path(name).suffix.lower(), "application/octet-stream")


def _mime_for_media(name: str) -> str:
    ext = Path(name).suffix.lower()
    if ext in _VIDEO_MIME_MAP:
        return _VIDEO_MIME_MAP[ext]
    if ext in _NOVEL_MIME_MAP:
        return _NOVEL_MIME_MAP[ext]
    if ext in _ARCHIVE_MIME_MAP:
        return _ARCHIVE_MIME_MAP[ext]
    if ext in _IMAGE_MIME_MAP:
        return _IMAGE_MIME_MAP[ext]
    return "application/octet-stream"


def _classify_media_file_kind(
    path: Path,
    *,
    allow_generic_attachment: bool = False,
) -> Optional[str]:
    base = path.name
    if not base or base.startswith(".") or base.endswith(".tmp") or base.lower() in _IGNORED_FILENAMES:
        return None
    ext = path.suffix.lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in NOVEL_EXTS:
        return "novel"
    if ext in ARCHIVE_EXTS:
        return "archive"
    if allow_generic_attachment and not _is_image_name(base):
        return "attachment"
    return None


def _list_folder_media_files(folder: Path, *, pdf_as_novel: bool = False) -> List[Tuple[Path, str, str]]:
    """Return ordered `(path, kind, rel_path_posix)` for videos, novels, and attachments in `folder`."""
    if not folder.is_dir():
        return []
    entries: List[Tuple[Path, str, str]] = []
    try:
        children = list(folder.iterdir())
    except OSError:
        return []

    for child in children:
        if child.name.startswith(".") or _is_image_name(child.name):
            continue
        if not _is_within_root(child, folder):
            continue
        if child.is_file():
            kind = _classify_media_file_kind(child, allow_generic_attachment=False)
            if pdf_as_novel and child.suffix.lower() == ".pdf":
                kind = "novel"
            if kind is not None:
                entries.append((child, kind, child.name))
        elif child.is_dir() and child.name.lower() in _MEDIA_SUBDIR_NAMES:
            in_attach = child.name.lower() in _ATTACHMENT_DIR_NAMES
            for sub_file in child.rglob("*"):
                if (not sub_file.is_file() or sub_file.name.startswith(".") or sub_file.name.endswith(".tmp")
                        or not _is_within_root(sub_file, folder)):
                    continue
                kind = _classify_media_file_kind(sub_file, allow_generic_attachment=in_attach)
                if kind is not None:
                    try:
                        rel = sub_file.relative_to(folder).as_posix()
                    except ValueError:
                        rel = sub_file.name
                    entries.append((sub_file, kind, rel))

    entries.sort(key=lambda item: (_MEDIA_KIND_RANK.get(item[1], 9), _natural_page_sort_key(item[2])))
    return entries


def _infer_record_content_type(
    category: str,
    page_count: int,
    video_count: int,
    novel_count: int,
) -> str:
    has_comic = page_count > 0
    has_video = video_count > 0
    has_novel = novel_count > 0
    modalities = int(has_comic) + int(has_video) + int(has_novel)
    if modalities >= 2:
        return "mixed"
    if category == "动漫番剧":
        return "anime"
    if category == "视频影视" or has_video:
        return "video"
    if category == "电子小说" or has_novel:
        return "novel"
    return "comic"


def _decode_novel_bytes(raw: bytes) -> Tuple[str, str]:
    """Decode Chinese/English novel text bytes reliably across UTF-8, GB18030, GBK, Big5, and UTF-16."""
    if not raw:
        return "", "utf-8"

    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace"), "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16"), "utf-16"
        except UnicodeDecodeError:
            return raw.decode("utf-16", errors="replace"), "utf-16"

    # Detect BOM-less UTF-16LE / UTF-16BE by checking null-byte alignment in the sample
    sample = raw[:4096]
    if len(sample) >= 4 and len(sample) % 2 == 0:
        odd_nulls = sample[1::2].count(0)
        even_nulls = sample[0::2].count(0)
        half = len(sample) // 2
        if odd_nulls > half * 0.3 and even_nulls < half * 0.1:
            try:
                return raw.decode("utf-16-le"), "utf-16-le"
            except UnicodeDecodeError:
                pass
        elif even_nulls > half * 0.3 and odd_nulls < half * 0.1:
            try:
                return raw.decode("utf-16-be"), "utf-16-be"
            except UnicodeDecodeError:
                pass

    for enc in ("utf-8", "gb18030", "gbk", "big5", "utf-16"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue

    # Last-resort lossy fallback: pick whichever of utf-8 / gb18030 produces fewer replacement chars
    utf8_txt = raw.decode("utf-8", errors="replace")
    gb_txt = raw.decode("gb18030", errors="replace")
    if utf8_txt.count("\ufffd") <= gb_txt.count("\ufffd"):
        return utf8_txt, "utf-8"
    return gb_txt, "gb18030"


def _list_folder_images(folder: Path) -> List[Path]:
    if not folder.is_dir():
        return []
    try:
        with os.scandir(folder) as entries:
            images = [Path(e.path) for e in entries if _is_image_name(e.name)
                      and e.is_file(follow_symlinks=False)
                      and not getattr(e.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400]
    except OSError:
        return []
    images.sort(key=lambda p: _natural_page_sort_key(p.name))
    return images


@lru_cache(maxsize=24)
def _cached_folder_pages(folder: Path, inode: int, mtime_ns: int) -> Tuple[Path, ...]:
    # Cache only the ordering, never image bytes or open handles.
    return tuple(_list_folder_images(folder))


def _reader_folder_pages(folder: Path) -> Tuple[Path, ...]:
    try:
        stat = folder.stat()
    except OSError:
        return ()
    return _cached_folder_pages(folder, stat.st_ino, stat.st_mtime_ns)


def _sorted_cbz_images(zf: zipfile.ZipFile) -> List[zipfile.ZipInfo]:
    # Name-based ZipFile.read silently picks the last duplicate entry.
    entries = [info for info in zf.infolist() if not info.is_dir() and _is_image_name(info.filename)]
    if any(info.file_size > MAX_CBZ_PAGE_BYTES or info.flag_bits & 1 for info in entries):
        return []  # Never silently drop a page from the middle of a book.
    entries.sort(key=lambda info: _natural_page_sort_key(info.filename))
    return entries


def _list_cbz_image_entries(cbz_path: Path) -> List[zipfile.ZipInfo]:
    try:
        with zipfile.ZipFile(cbz_path, "r") as zf:
            return _sorted_cbz_images(zf)
    except (OSError, zipfile.BadZipFile):
        return []


def _count_folder_media(folder: Path, *, pdf_as_novel: bool = False) -> Tuple[int, int, int, int, int]:
    """Return `(page_count, cover_count, attachment_count, video_count, novel_count)` for a media folder."""
    images = _list_folder_images(folder)
    cover_count = sum(1 for p in images if _COVER_NAME_RE.match(p.name))
    page_count = len(images) - cover_count

    media_files = _list_folder_media_files(folder, pdf_as_novel=pdf_as_novel)
    video_count = sum(1 for _, kind, _ in media_files if kind == "video")
    novel_count = sum(1 for _, kind, _ in media_files if kind == "novel")
    attachment_count = sum(1 for _, kind, _ in media_files if kind in ("archive", "attachment"))
    return page_count, cover_count, attachment_count, video_count, novel_count


def _count_cbz_media(cbz_path: Path) -> Tuple[int, int]:
    entries = _list_cbz_image_entries(cbz_path)
    cover_count = sum(1 for e in entries if _COVER_NAME_RE.match(Path(e.filename).name))
    page_count = len(entries) - cover_count
    return page_count, cover_count


def _compute_total_bytes(
    folder_path: Optional[Path],
    cbz_path: Optional[Path],
    pdf_path: Optional[Path],
) -> int:
    total = 0
    counted = set()

    if folder_path and folder_path.is_dir():
        for p in folder_path.rglob("*"):
            if p.is_file():
                try:
                    key = _norm_path_key(p)
                    if key not in counted:
                        counted.add(key)
                        total += p.stat().st_size
                except OSError:
                    pass

    for single in (cbz_path, pdf_path):
        if single and single.is_file():
            try:
                key = _norm_path_key(single)
                if key not in counted:
                    counted.add(key)
                    total += single.stat().st_size
            except OSError:
                pass

    return total


def _parse_comicinfo_from_cbz(cbz_path: Path) -> Dict[str, Any]:
    """Best-effort parse of `ComicInfo.xml` inside a `.cbz` archive."""
    if not cbz_path.is_file():
        return {}
    try:
        with zipfile.ZipFile(cbz_path, "r") as zf:
            xml_name = next(
                (n for n in zf.namelist() if Path(n).name.lower() == "comicinfo.xml"),
                None,
            )
            if not xml_name or zf.getinfo(xml_name).file_size > 4 * 1024 * 1024:
                return {}
            raw = zf.read(xml_name)
            if b"<!ENTITY" in raw.upper():
                return {}
        root = ET.fromstring(raw)
    except Exception:
        return {}

    def _txt(tag: str) -> str:
        el = root.find(tag)
        if el is not None and el.text:
            return el.text.strip()
        return ""

    info: Dict[str, Any] = {}
    if _txt("Title"):
        info["title"] = _txt("Title")
    if _txt("Series"):
        info["series_name"] = _txt("Series")
    if _txt("Writer"):
        info["author"] = _txt("Writer")
    if _txt("Genre"):
        info["category"] = _txt("Genre")
    if _txt("Web"):
        info["source_url"] = _txt("Web")
    raw_tags = _txt("Tags")
    if raw_tags:
        info["tags"] = [t.strip() for t in re.split(r"[,，;；]", raw_tags) if t.strip()]
    return info


def _build_jpeg_thumbnail(
    source: Union[Path, bytes],
    thumb_path: Path,
    max_size: Tuple[int, int] = THUMB_MAX_SIZE,
) -> Optional[Path]:
    """Create a crisp RGB JPEG thumbnail (max 360x500) using Pillow."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None

    # Allow legitimate tall Webtoon strips without DecompressionBombError
    if Image.MAX_IMAGE_PIXELS is not None and Image.MAX_IMAGE_PIXELS < 300_000_000:
        Image.MAX_IMAGE_PIXELS = 300_000_000

    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = thumb_path.with_suffix(f".{uuid.uuid4().hex[:12]}.jpg.tmp")

    try:
        handle: Any = io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else source
        with Image.open(handle) as im:
            # Decode a reduced JPEG before allocating the transposed RGB copy.
            im.draft("RGB", max_size)
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                bg = Image.new("RGB", im.size, (255, 255, 255))
                rgba = im.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[3])
                rgb = bg
            else:
                rgb = im.convert("RGB")

            # For ultra-tall webtoon strips, crop the top portrait section so the cover stays legible
            w, h = rgb.size
            if w > 0 and h > int(w * 3.5):
                crop_h = min(h, max(1, int(w * 1.5)))
                rgb = rgb.crop((0, 0, w, crop_h))

            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
            rgb.thumbnail(max_size, resample)
            rgb.save(str(tmp_path), "JPEG", quality=86, optimize=True)

        os.replace(str(tmp_path), str(thumb_path))
        return thumb_path
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        return None


def _extract_first_cover_source(
    folder_path: Optional[Path],
    cbz_path: Optional[Path],
) -> Optional[Union[Path, bytes]]:
    if folder_path and folder_path.is_dir():
        imgs = _list_folder_images(folder_path)
        if imgs:
            return imgs[0]

    if cbz_path and cbz_path.is_file():
        try:
            with zipfile.ZipFile(cbz_path, "r") as zf:
                entries = _sorted_cbz_images(zf)
                return zf.read(entries[0]) if entries else None
        except (OSError, zipfile.BadZipFile, KeyError, RuntimeError):
            return None

    if folder_path and folder_path.is_dir():
        for media_path, _kind, _rel in _list_folder_media_files(folder_path):
            if media_path.suffix.lower() != ".epub":
                continue
            cover = extract_epub_cover_bytes(media_path)
            if cover:
                return cover[0]

    return None


def _extract_dedup_source_key(rec: ComicRecord) -> str:
    """Return canonical source key (`tg:<chat>:<post_id>` or `telegraph:<slug>`) when available."""
    chat = (rec.chat or "").strip().lstrip("@").lower()
    if chat and rec.post_id is not None and int(rec.post_id) > 0:
        return f"tg:{chat}:{int(rec.post_id)}"
    url = (rec.source_url or "").strip()
    if not url:
        return ""
    m_tg = _SOURCE_TG_URL_RE.search(url)
    if m_tg:
        c_name = m_tg.group(1).strip().lstrip("@").lower()
        p_id = int(m_tg.group(2))
        if c_name and p_id > 0:
            return f"tg:{c_name}:{p_id}"
    m_tele = _SOURCE_TELEGRAPH_RE.search(url)
    if m_tele:
        slug = m_tele.group(1).strip().lower()
        if slug:
            return f"telegraph:{slug}"
    return ""


def _normalize_title_for_dedup(title: str) -> str:
    """Normalize a comic/video/novel title for duplicate detection while preserving chapter numbers."""
    text = unicodedata.normalize("NFKC", (title or "").strip()).lower()
    if not text:
        return ""
    text = _DEDUP_FILE_EXT_RE.sub("", text).strip()

    def _strip_noise_bracket(match: re.Match) -> str:
        inner = match.group(1).strip()
        if not inner:
            return " "
        parts = [p.strip() for p in re.split(r"[\s/|,，、·+]+", inner) if p.strip()]
        if parts and all(_DEDUP_NOISE_TOKEN_RE.match(p) for p in parts):
            return " "
        return match.group(0)

    stripped = _DEDUP_BRACKET_RE.sub(_strip_noise_bracket, text).strip()
    candidate = stripped if _DEDUP_NON_WORD_RE.sub("", stripped) else text
    candidate = _DEDUP_LEADING_ZERO_RE.sub(r"\1", candidate)
    return _DEDUP_NON_WORD_RE.sub("", candidate)


class ComicLibrary:
    """Thread-safe SQLite-backed local comic library manager (defaults to downloads)."""

    def __init__(
        self,
        library_root: Union[str, Path] = DEFAULT_LIBRARY_ROOT,
        *,
        project_root: Optional[Path] = None,
    ) -> None:
        self.library_root = Path(library_root).resolve()
        self.project_root = Path(project_root).resolve() if project_root else None
        self.db_path = self.library_root / "_library.db"
        self.thumbs_dir = self.library_root / "_thumbs"
        self.cache_dir = self.library_root / "_cache" / "reader"
        self._lock = threading.RLock()
        self._thumbnail_locks = [threading.Lock() for _ in range(16)]

        self.library_root.mkdir(parents=True, exist_ok=True)
        if not all(_is_within_root(p, self.library_root) for p in (self.db_path, self.thumbs_dir, self.cache_dir)):
            raise PermissionError("媒体库内部目录指向库外")
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=10000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS comics (
                    id TEXT PRIMARY KEY,
                    chat TEXT NOT NULL DEFAULT '',
                    post_id INTEGER,
                    source_url TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '未分类',
                    series_name TEXT,
                    author TEXT,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    channel_name TEXT NOT NULL DEFAULT '',
                    page_count INTEGER NOT NULL DEFAULT 0,
                    cover_count INTEGER NOT NULL DEFAULT 0,
                    attachment_count INTEGER NOT NULL DEFAULT 0,
                    content_type TEXT NOT NULL DEFAULT 'comic',
                    video_count INTEGER NOT NULL DEFAULT 0,
                    novel_count INTEGER NOT NULL DEFAULT 0,
                    folder_path TEXT,
                    cbz_path TEXT,
                    pdf_path TEXT,
                    thumb_path TEXT,
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )

            # Safe schema migration for existing pre-multimedia SQLite databases
            existing_cols = {
                str(row["name"]).lower()
                for row in conn.execute("PRAGMA table_info(comics)").fetchall()
            }
            for col_name, col_def in (
                ("content_type", "TEXT NOT NULL DEFAULT 'comic'"),
                ("video_count", "INTEGER NOT NULL DEFAULT 0"),
                ("novel_count", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in existing_cols:
                    try:
                        conn.execute(f"ALTER TABLE comics ADD COLUMN {col_name} {col_def}")
                    except sqlite3.OperationalError:
                        pass

            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_comics_source
                ON comics (LOWER(chat), post_id)
                WHERE chat != '' AND post_id IS NOT NULL AND post_id > 0
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_comics_category ON comics (category)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_comics_content_type ON comics (content_type)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_comics_created ON comics (created_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_comics_updated ON comics (updated_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_comics_series ON comics (series_name)")
            # Paths are resolved at write time. Match those stored strings without
            # a filesystem lookup for every unrelated book on every insertion.
            for col in _PATH_COLUMNS:
                conn.execute(f"CREATE INDEX IF NOT EXISTS idx_comics_{col} ON comics ({col} COLLATE {_PATH_COLLATION})")

            # File-level downloaded asset ledger (supports per-comment & cross-channel media_key dedup)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS downloaded_assets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_key TEXT NOT NULL DEFAULT '',
                    source_chat_id TEXT NOT NULL DEFAULT '',
                    post_id INTEGER NOT NULL DEFAULT 0,
                    msg_id INTEGER NOT NULL DEFAULT 0,
                    origin TEXT NOT NULL DEFAULT 'comment',
                    media_key TEXT NOT NULL DEFAULT '',
                    file_size INTEGER NOT NULL DEFAULT 0,
                    filename TEXT NOT NULL DEFAULT '',
                    comic_id TEXT NOT NULL DEFAULT '',
                    local_path TEXT NOT NULL DEFAULT '',
                    downloaded_at REAL NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assets_chat_msg ON downloaded_assets (LOWER(chat_key), msg_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assets_source_msg ON downloaded_assets (source_chat_id, msg_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assets_media_key ON downloaded_assets (media_key)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assets_comic_id ON downloaded_assets (comic_id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS reading_progress (
                    comic_id TEXT PRIMARY KEY,
                    page_index INTEGER NOT NULL DEFAULT 0,
                    file_index INTEGER NOT NULL DEFAULT 0,
                    char_offset INTEGER NOT NULL DEFAULT 0,
                    bookmark_note TEXT NOT NULL DEFAULT '',
                    encoding TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL DEFAULT 0
                )
                """
            )

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> ComicRecord:
        keys = set(row.keys())
        return ComicRecord(
            id=str(row["id"]),
            chat=str(row["chat"] or ""),
            post_id=int(row["post_id"]) if row["post_id"] is not None else None,
            source_url=str(row["source_url"] or ""),
            title=str(row["title"] or ""),
            category=str(row["category"] or "未分类"),
            series_name=str(row["series_name"]) if row["series_name"] else None,
            author=str(row["author"]) if row["author"] else None,
            tags_json=str(row["tags_json"] or "[]"),
            channel_name=str(row["channel_name"] or ""),
            page_count=int(row["page_count"] or 0),
            cover_count=int(row["cover_count"] or 0),
            attachment_count=int(row["attachment_count"] or 0),
            folder_path=str(row["folder_path"]) if row["folder_path"] else None,
            cbz_path=str(row["cbz_path"]) if row["cbz_path"] else None,
            pdf_path=str(row["pdf_path"]) if row["pdf_path"] else None,
            thumb_path=str(row["thumb_path"]) if row["thumb_path"] else None,
            total_bytes=int(row["total_bytes"] or 0),
            created_at=float(row["created_at"] or 0.0),
            updated_at=float(row["updated_at"] or 0.0),
            content_type=str(row["content_type"] or "comic") if "content_type" in keys else "comic",
            video_count=int(row["video_count"] or 0) if "video_count" in keys else 0,
            novel_count=int(row["novel_count"] or 0) if "novel_count" in keys else 0,
        )

    def get_comic(self, comic_id: str) -> Optional[ComicRecord]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM comics WHERE id = ?", (str(comic_id),)).fetchone()
            return self._row_to_record(row) if row else None

    def find_by_source(self, chat: str, post_id: int) -> Optional[ComicRecord]:
        clean_chat = (chat or "").strip().lstrip("@")
        if not clean_chat or not post_id:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                _SOURCE_QUERY,
                (clean_chat, int(post_id)),
            ).fetchone()
            return self._row_to_record(row) if row else None

    def find_sources(self, keys: Sequence[Tuple[str, int]]) -> Dict[Tuple[str, int], ComicRecord]:
        """One connection per export, preserving the partial source index predicate."""
        unique = list(dict.fromkeys((chat.strip().lstrip("@").lower(), int(pid))
                                    for chat, pid in keys if chat and pid))
        found: Dict[Tuple[str, int], ComicRecord] = {}
        if not unique:
            return found
        with self._lock, self._connect() as conn:
            for start in range(0, len(unique), 400):
                batch = unique[start:start + 400]
                values = ",".join(["(?,?)"] * len(batch))
                rows = conn.execute(
                    f"WITH wanted(name, pid) AS (VALUES {values}) "
                    "SELECT c.* FROM wanted JOIN comics c ON LOWER(c.chat)=wanted.name "
                    f"AND c.post_id=wanted.pid WHERE {_SOURCE_FILTER}",
                    [v for key in batch for v in key],
                )
                for row in rows:
                    rec = self._row_to_record(row)
                    found[(rec.chat.lower(), rec.post_id)] = rec
        return found

    def record_downloaded_assets(
        self,
        comic_id: str,
        assets: Sequence[Dict[str, Any]],
    ) -> int:
        """Persist file-level downloaded message/media ledger rows linked to `comic_id`."""
        if not comic_id or not assets:
            return 0
        now = time.time()
        rows_to_insert: List[Tuple[Any, ...]] = []
        seen = set()
        for item in assets:
            if not isinstance(item, dict):
                continue
            chat_key = str(item.get("chat_key") or item.get("chat") or "").strip().lstrip("@").lower()
            source_chat_id = str(item.get("source_chat_id") or item.get("chat_id") or "").strip()
            try:
                post_id = max(0, int(item.get("post_id") or 0))
            except (TypeError, ValueError):
                post_id = 0
            try:
                msg_id = max(0, int(item.get("msg_id") or 0))
            except (TypeError, ValueError):
                msg_id = 0
            origin = str(item.get("origin") or "comment").strip().lower() or "comment"
            media_key = str(item.get("media_key") or "").strip()
            try:
                file_size = max(0, int(item.get("file_size") or item.get("size_bytes") or 0))
            except (TypeError, ValueError):
                file_size = 0
            filename = str(item.get("filename") or "").strip()
            local_path = str(item.get("local_path") or "").strip()
            if not (msg_id or media_key):
                continue
            dedup = (chat_key, source_chat_id, post_id, msg_id, media_key)
            if dedup in seen:
                continue
            seen.add(dedup)
            rows_to_insert.append(
                (
                    chat_key,
                    source_chat_id,
                    post_id,
                    msg_id,
                    origin,
                    media_key,
                    file_size,
                    filename,
                    str(comic_id),
                    local_path,
                    now,
                )
            )
        if not rows_to_insert:
            return 0
        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO downloaded_assets (
                    chat_key, source_chat_id, post_id, msg_id, origin,
                    media_key, file_size, filename, comic_id, local_path, downloaded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )
        return len(rows_to_insert)

    def find_downloaded_assets(
        self,
        *,
        chat_keys: Sequence[str] = (),
        source_chat_ids: Sequence[str] = (),
        msg_ids: Sequence[int] = (),
        media_keys: Sequence[str] = (),
    ) -> Dict[str, Dict[Any, Dict[str, Any]]]:
        """Look up already-downloaded file records verified against still-present local comics."""
        clean_chats = [str(c).strip().lstrip("@").lower() for c in chat_keys if str(c or "").strip()]
        clean_src_ids = [str(c).strip() for c in source_chat_ids if str(c or "").strip()]
        clean_mids = sorted({int(m) for m in msg_ids if m and int(m) > 0})
        clean_mkeys = sorted({str(k).strip() for k in media_keys if str(k or "").strip()})

        by_msg: Dict[int, Dict[str, Any]] = {}
        by_source_msg: Dict[Tuple[str, int], Dict[str, Any]] = {}
        by_media_key: Dict[str, Dict[str, Any]] = {}
        if not clean_mids and not clean_mkeys:
            return {"by_msg": by_msg, "by_source_msg": by_source_msg, "by_media_key": by_media_key}

        comic_cache: Dict[str, Optional[ComicRecord]] = {}
        avail_cache: Dict[str, bool] = {}

        def _comic_if_available(cid: str) -> Optional[ComicRecord]:
            if cid not in comic_cache:
                comic_cache[cid] = self.get_comic(cid)
                rec = comic_cache[cid]
                avail_cache[cid] = bool(rec and self.available_source(rec, allow_metadata=True))
            return comic_cache[cid] if avail_cache.get(cid) else None

        def _asset_file_verified(rec: ComicRecord, local_path_str: str) -> bool:
            """Verify that a recorded local asset file or its parent archive is actually present on disk."""
            lp = (local_path_str or "").strip()
            if lp:
                try:
                    p = Path(lp)
                    if p.is_file() and p.stat().st_size > 0:
                        return True
                    # If the raw image was deleted after CBZ packaging, check CBZ member presence
                    if rec.cbz_path and Path(rec.cbz_path).is_file():
                        import zipfile
                        with zipfile.ZipFile(rec.cbz_path, "r") as zf:
                            names = set(zf.namelist())
                            if p.name in names:
                                return True
                    return False
                except OSError:
                    return False
            return self.available_source(rec, allow_metadata=False) or not (rec.folder_path or rec.cbz_path or rec.pdf_path)

        with self._lock, self._connect() as conn:
            if clean_mids and (clean_chats or clean_src_ids):
                for start in range(0, len(clean_mids), 400):
                    batch = clean_mids[start : start + 400]
                    mid_slots = ",".join("?" for _ in batch)
                    clauses: List[str] = []
                    params: List[Any] = []
                    if clean_src_ids:
                        s_slots = ",".join("?" for _ in clean_src_ids)
                        clauses.append(f"source_chat_id IN ({s_slots})")
                        params.extend(clean_src_ids)
                        if clean_chats:
                            # Only fall back to chat_key for legacy rows lacking source_chat_id;
                            # never cross-match two different discussion groups with the same msg_id!
                            c_slots = ",".join("?" for _ in clean_chats)
                            clauses.append(f"(COALESCE(source_chat_id, '') = '' AND LOWER(chat_key) IN ({c_slots}))")
                            params.extend(clean_chats)
                    elif clean_chats:
                        c_slots = ",".join("?" for _ in clean_chats)
                        clauses.append(f"LOWER(chat_key) IN ({c_slots})")
                        params.extend(clean_chats)
                    params.extend(batch)
                    rows = conn.execute(
                        f"SELECT * FROM downloaded_assets WHERE ({' OR '.join(clauses)}) "
                        f"AND msg_id IN ({mid_slots}) ORDER BY downloaded_at DESC",
                        params,
                    ).fetchall()
                    for row in rows:
                        mid = int(row["msg_id"] or 0)
                        src_cid = str(row["source_chat_id"] or "").strip()
                        if mid <= 0:
                            continue
                        rec = _comic_if_available(str(row["comic_id"] or ""))
                        if rec is None:
                            continue
                        lp_str = str(row["local_path"] or "")
                        if not _asset_file_verified(rec, lp_str):
                            continue
                        info = {
                            "comic_id": rec.id,
                            "title": rec.title,
                            "category": rec.category,
                            "local_path": lp_str,
                            "source_chat_id": src_cid,
                            "match_type": "msg_id",
                            "verified_on_disk": True,
                        }
                        if (src_cid, mid) not in by_source_msg:
                            by_source_msg[(src_cid, mid)] = info
                        if mid not in by_msg:
                            by_msg[mid] = info

            if clean_mkeys:
                for start in range(0, len(clean_mkeys), 400):
                    batch = clean_mkeys[start : start + 400]
                    k_slots = ",".join("?" for _ in batch)
                    rows = conn.execute(
                        f"SELECT * FROM downloaded_assets WHERE media_key IN ({k_slots}) "
                        "ORDER BY downloaded_at DESC",
                        batch,
                    ).fetchall()
                    for row in rows:
                        mk = str(row["media_key"] or "").strip()
                        if not mk or mk in by_media_key:
                            continue
                        rec = _comic_if_available(str(row["comic_id"] or ""))
                        if rec is None:
                            continue
                        lp_str = str(row["local_path"] or "")
                        if not _asset_file_verified(rec, lp_str):
                            continue
                        by_media_key[mk] = {
                            "comic_id": rec.id,
                            "title": rec.title,
                            "category": rec.category,
                            "local_path": lp_str,
                            "source_chat_id": str(row["source_chat_id"] or "").strip(),
                            "match_type": "media_key",
                            "verified_on_disk": True,
                        }

        return {"by_msg": by_msg, "by_source_msg": by_source_msg, "by_media_key": by_media_key}

    def has_downloaded_comment(
        self,
        chat: str,
        post_id: int,
        comment_id: int,
        *,
        source_chat_id: str = "",
    ) -> Optional[ComicRecord]:
        """Return the ComicRecord if a specific comment message has already been downloaded locally."""
        clean_chat = (chat or "").strip().lstrip("@").lower()
        clean_src = str(source_chat_id or "").strip()
        if not clean_chat or not comment_id:
            return None
        with self._lock, self._connect() as conn:
            if clean_src:
                row = conn.execute(
                    "SELECT comic_id FROM downloaded_assets "
                    "WHERE source_chat_id = ? AND msg_id = ? "
                    "ORDER BY downloaded_at DESC LIMIT 1",
                    (clean_src, int(comment_id)),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT comic_id FROM downloaded_assets "
                    "WHERE LOWER(chat_key) = ? AND msg_id = ? "
                    "AND (post_id = ? OR post_id = 0) "
                    "ORDER BY downloaded_at DESC LIMIT 1",
                    (clean_chat, int(comment_id), int(post_id or 0)),
                ).fetchone()
            if row and row["comic_id"]:
                rec = self.get_comic(str(row["comic_id"]))
                if rec and self.available_source(rec):
                    return rec
            # Also check source_url match for comment-scoped entries
            suffix = f"?comment={int(comment_id)}"
            row2 = conn.execute(
                "SELECT * FROM comics WHERE LOWER(source_url) LIKE ? ORDER BY updated_at DESC LIMIT 1",
                (f"%/{clean_chat}/{int(post_id)}{suffix}",),
            ).fetchone()
            if row2:
                rec2 = self._row_to_record(row2)
                if self.available_source(rec2):
                    return rec2
        return None

    def verify_comic_artifacts(self, comic_id: str) -> Dict[str, Any]:
        """Verify actual on-disk files, CBZ members + ComicInfo.xml, and PDF integrity for a comic."""
        rec = self.get_comic(comic_id)
        if rec is None:
            return {"ok": False, "exists": False, "error": "未找到该作品记录"}
        folder_ok = False
        folder_images = 0
        if rec.folder_path:
            fp = Path(rec.folder_path)
            if fp.is_dir():
                folder_images = sum(
                    1 for p in fp.iterdir()
                    if p.is_file() and p.suffix.lower() in IMAGE_EXTS and p.stat().st_size > 0
                )
                folder_ok = folder_images > 0 or any(p.is_file() and p.stat().st_size > 0 for p in fp.iterdir())
        cbz_ok = False
        cbz_members = 0
        cbz_has_meta = False
        cbz_error = ""
        if rec.cbz_path:
            cp = Path(rec.cbz_path)
            if cp.is_file() and cp.stat().st_size > 0:
                try:
                    import zipfile
                    with zipfile.ZipFile(cp, "r") as zf:
                        bad = zf.testzip()
                        if bad is not None:
                            cbz_error = f"CBZ 成员损坏：{bad}"
                        else:
                            names = zf.namelist()
                            cbz_has_meta = "ComicInfo.xml" in names
                            cbz_members = sum(1 for n in names if Path(n).suffix.lower() in IMAGE_EXTS)
                            cbz_ok = cbz_members > 0
                except Exception as exc:
                    cbz_error = f"CBZ 无法打开：{exc}"
            else:
                cbz_error = "CBZ 文件缺失或为空"
        pdf_ok = False
        pdf_error = ""
        if rec.pdf_path:
            pp = Path(rec.pdf_path)
            if pp.is_file() and pp.stat().st_size > 8:
                try:
                    with pp.open("rb") as fh:
                        head = fh.read(5)
                    pdf_ok = head == b"%PDF-"
                    if not pdf_ok:
                        pdf_error = "PDF 文件头无效"
                except OSError as exc:
                    pdf_error = f"PDF 读取失败：{exc}"
            else:
                pdf_error = "PDF 文件缺失或为空"
        return {
            "ok": folder_ok or cbz_ok or pdf_ok,
            "exists": True,
            "comic_id": rec.id,
            "folder_ok": folder_ok,
            "folder_images": folder_images,
            "cbz_ok": cbz_ok,
            "cbz_members": cbz_members,
            "cbz_has_comicinfo": cbz_has_meta,
            "cbz_error": cbz_error,
            "pdf_ok": pdf_ok,
            "pdf_error": pdf_error,
        }

    def available_source(self, rec: ComicRecord, *, allow_metadata: bool = False) -> bool:
        """Picker hints may include metadata-only rows. Never skip missing artifacts."""
        if rec.is_cover_only or not self.record_is_local(rec):
            return False
        if not (rec.folder_path or rec.cbz_path or rec.pdf_path):
            return allow_metadata
        for name in (rec.cbz_path, rec.pdf_path):
            if name:
                try:
                    path = Path(name)
                    if path.is_file() and path.stat().st_size > 0:
                        return True
                except OSError:
                    pass
        if rec.folder_path:
            try:
                has_media_dir = False
                with os.scandir(rec.folder_path) as entries:
                    for entry in entries:
                        if entry.is_symlink() or entry.name.startswith("."):
                            continue
                        if entry.is_file(follow_symlinks=False) and entry.stat().st_size:
                            if _is_image_name(entry.name):
                                if not _COVER_NAME_RE.match(entry.name):
                                    return True
                            elif _classify_media_file_kind(Path(entry.name)):
                                return True
                        elif entry.is_dir(follow_symlinks=False) and entry.name.lower() in _MEDIA_SUBDIR_NAMES:
                            has_media_dir = True
                if has_media_dir:
                    return any(p.stat().st_size for p, _, _ in _list_folder_media_files(Path(rec.folder_path)))
            except OSError:
                pass
        return False

    def trial_candidates(self, chat: str, tag: str, host: str) -> List[ComicRecord]:
        """Cheap prefilter only. Exact URL and JSON tag checks stay in trial.py."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM comics WHERE LOWER(TRIM(chat)) = LOWER(?) OR instr(tags_json, ?) "
                "OR instr(tags_json, ?) OR source_url LIKE ? ORDER BY created_at DESC, updated_at DESC",
                (chat, tag, json.dumps(tag, ensure_ascii=True)[1:-1], f"%{host}%"),
            )
            return [self._row_to_record(row) for row in rows]

    def _find_by_paths_unlocked(
        self,
        conn: sqlite3.Connection,
        folder_path: Optional[Path],
        cbz_path: Optional[Path],
        pdf_path: Optional[Path],
    ) -> Optional[ComicRecord]:
        paths = [str(p) for p in (folder_path, cbz_path, pdf_path) if p is not None]
        if not paths:
            return None
        slots = ",".join("?" for _ in paths)
        where = " OR ".join(f"{col} COLLATE {_PATH_COLLATION} IN ({slots})" for col in _PATH_COLUMNS)
        row = conn.execute(f"SELECT * FROM comics WHERE {where} LIMIT 1", paths * len(_PATH_COLUMNS)).fetchone()
        return self._row_to_record(row) if row else None

    def record_comic(
        self,
        *,
        title: str,
        category: Optional[str] = None,
        chat: str = "",
        post_id: Optional[int] = None,
        source_url: str = "",
        series_name: Optional[str] = None,
        author: Optional[str] = None,
        tags: Optional[Sequence[str]] = None,
        channel_name: str = "",
        page_count: Optional[int] = None,
        cover_count: Optional[int] = None,
        attachment_count: Optional[int] = None,
        content_type: Optional[str] = None,
        video_count: Optional[int] = None,
        novel_count: Optional[int] = None,
        folder_path: Optional[Union[str, Path]] = None,
        cbz_path: Optional[Union[str, Path]] = None,
        pdf_path: Optional[Union[str, Path]] = None,
        thumb_path: Optional[Union[str, Path]] = None,
        total_bytes: Optional[int] = None,
        comic_id: Optional[str] = None,
        classification: Optional[ClassificationResult] = None,
        regenerate_thumb: bool = False,
    ) -> ComicRecord:
        """Upsert a comic/video/novel record into SQLite and auto-generate its JPEG cover thumbnail."""
        f_path = Path(folder_path).resolve() if folder_path else None
        c_path = Path(cbz_path).resolve() if cbz_path else None
        p_path = Path(pdf_path).resolve() if pdf_path else None

        clean_chat = (chat or "").strip().lstrip("@")
        clean_post_id = int(post_id) if post_id is not None and int(post_id) > 0 else None

        eff_category = category
        eff_series = series_name
        eff_author = author
        eff_tags: List[str] = list(tags) if tags is not None else []
        if classification is not None:
            if not eff_category:
                eff_category = classification.category
            if eff_series is None:
                eff_series = classification.series_name
            if eff_author is None:
                eff_author = classification.author
            if tags is None:
                eff_tags = list(classification.tags)

        eff_category = (eff_category or "未分类").strip() or "未分类"
        eff_title = (title or (classification.clean_title if classification else "") or "未命名资源").strip()

        # Infer page / video / novel / attachment counts from disk if not explicitly given
        inferred_pages = 0
        inferred_covers = 0
        inferred_attach = 0
        inferred_videos = 0
        inferred_novels = 0
        local_files = all(_is_within_root(p, self.library_root) for p in (f_path, c_path, p_path) if p)
        if local_files and (
            page_count is None
            or cover_count is None
            or attachment_count is None
            or video_count is None
            or novel_count is None
        ):
            if f_path and f_path.is_dir():
                (
                    inferred_pages,
                    inferred_covers,
                    inferred_attach,
                    inferred_videos,
                    inferred_novels,
                ) = _count_folder_media(f_path, pdf_as_novel=content_type == "novel" or eff_category == "电子小说")
            elif c_path and c_path.is_file():
                inferred_pages, inferred_covers = _count_cbz_media(c_path)

        eff_page_count = int(page_count) if page_count is not None else inferred_pages
        eff_cover_count = int(cover_count) if cover_count is not None else inferred_covers
        eff_attach_count = int(attachment_count) if attachment_count is not None else inferred_attach
        eff_video_count = int(video_count) if video_count is not None else inferred_videos
        eff_novel_count = int(novel_count) if novel_count is not None else inferred_novels

        norm_ct = (content_type or "").strip().lower()
        if norm_ct in _VALID_CONTENT_TYPES:
            eff_content_type = norm_ct
        elif classification is not None and getattr(classification, "content_type", "") in _VALID_CONTENT_TYPES:
            eff_content_type = str(classification.content_type)
        else:
            eff_content_type = _infer_record_content_type(
                eff_category,
                eff_page_count,
                eff_video_count,
                eff_novel_count,
            )

        eff_bytes = (
            int(total_bytes)
            if total_bytes is not None
            else (_compute_total_bytes(f_path, c_path, p_path) if local_files else 0)
        )

        now = time.time()

        with self._lock, self._connect() as conn:
            existing: Optional[ComicRecord] = None
            if comic_id:
                row = conn.execute("SELECT * FROM comics WHERE id = ?", (str(comic_id),)).fetchone()
                if row:
                    existing = self._row_to_record(row)
            if existing is None and clean_chat and clean_post_id:
                row = conn.execute(
                    _SOURCE_QUERY,
                    (clean_chat, clean_post_id),
                ).fetchone()
                if row:
                    existing = self._row_to_record(row)
            if existing is None:
                existing = self._find_by_paths_unlocked(conn, f_path, c_path, p_path)

            rec_id = existing.id if existing else (comic_id or uuid.uuid4().hex[:12])
            created_at = existing.created_at if existing else now

            # Preserve existing fields when upserting partial updates
            if existing:
                if not clean_chat and existing.chat:
                    clean_chat = existing.chat
                if clean_post_id is None and existing.post_id is not None:
                    clean_post_id = existing.post_id
                if not source_url and existing.source_url:
                    source_url = existing.source_url
                if not channel_name and existing.channel_name:
                    channel_name = existing.channel_name
                if eff_author is None and existing.author:
                    eff_author = existing.author
                if eff_series is None and existing.series_name:
                    eff_series = existing.series_name
                if tags is None and classification is None and existing.tags:
                    eff_tags = existing.tags

            # Deduplicate tags preserving order
            dedup_tags: List[str] = []
            seen_tags = set()
            for t in eff_tags:
                t_clean = str(t).strip()
                if t_clean and t_clean.lower() not in seen_tags:
                    seen_tags.add(t_clean.lower())
                    dedup_tags.append(t_clean)
            tags_json = json.dumps(dedup_tags, ensure_ascii=False)

            # Generate or retain cover thumbnail
            final_thumb: Optional[Path] = Path(thumb_path).resolve() if thumb_path else None
            if final_thumb is None and local_files:
                default_thumb = self.thumbs_dir / f"{rec_id}.jpg"
                if (sanitize_filename(rec_id, fallback="") != rec_id
                        or not _is_within_root(default_thumb, self.library_root)):
                    raise PermissionError("缩略图路径超出媒体库范围")
                if default_thumb.is_file() and not regenerate_thumb:
                    final_thumb = default_thumb
                else:
                    cover_src = _extract_first_cover_source(f_path, c_path)
                    if cover_src is not None:
                        final_thumb = _build_jpeg_thumbnail(cover_src, default_thumb)

            conn.execute(
                """
                INSERT INTO comics (
                    id, chat, post_id, source_url, title, category, series_name,
                    author, tags_json, channel_name, page_count, cover_count,
                    attachment_count, content_type, video_count, novel_count,
                    folder_path, cbz_path, pdf_path, thumb_path,
                    total_bytes, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?
                )
                ON CONFLICT(id) DO UPDATE SET
                    chat = excluded.chat,
                    post_id = excluded.post_id,
                    source_url = excluded.source_url,
                    title = excluded.title,
                    category = excluded.category,
                    series_name = excluded.series_name,
                    author = excluded.author,
                    tags_json = excluded.tags_json,
                    channel_name = excluded.channel_name,
                    page_count = excluded.page_count,
                    cover_count = excluded.cover_count,
                    attachment_count = excluded.attachment_count,
                    content_type = excluded.content_type,
                    video_count = excluded.video_count,
                    novel_count = excluded.novel_count,
                    folder_path = excluded.folder_path,
                    cbz_path = excluded.cbz_path,
                    pdf_path = excluded.pdf_path,
                    thumb_path = excluded.thumb_path,
                    total_bytes = excluded.total_bytes,
                    updated_at = excluded.updated_at
                """,
                (
                    rec_id,
                    clean_chat,
                    clean_post_id,
                    (source_url or "").strip(),
                    eff_title,
                    eff_category,
                    eff_series,
                    eff_author,
                    tags_json,
                    (channel_name or clean_chat).strip(),
                    eff_page_count,
                    eff_cover_count,
                    eff_attach_count,
                    eff_content_type,
                    eff_video_count,
                    eff_novel_count,
                    str(f_path) if f_path else None,
                    str(c_path) if c_path else None,
                    str(p_path) if p_path else None,
                    str(final_thumb) if final_thumb else None,
                    eff_bytes,
                    created_at,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM comics WHERE id = ?", (rec_id,)).fetchone()
            assert row is not None
            return self._row_to_record(row)

    def update_comic(
        self,
        comic_id: str,
        *,
        title: Optional[str] = None,
        author: Optional[str] = None,
        series_name: Optional[str] = None,
        tags: Optional[Sequence[str]] = None,
        folder_path: Optional[Union[str, Path]] = None,
        cbz_path: Optional[Union[str, Path]] = None,
        pdf_path: Optional[Union[str, Path]] = None,
        page_count: Optional[int] = None,
        cover_count: Optional[int] = None,
        attachment_count: Optional[int] = None,
        content_type: Optional[str] = None,
        video_count: Optional[int] = None,
        novel_count: Optional[int] = None,
    ) -> ComicRecord:
        """Update editable metadata or artifact paths (e.g., after on-demand CBZ/PDF export)."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM comics WHERE id = ?", (str(comic_id),)).fetchone()
            if not row:
                raise ComicNotFoundError(f"Comic not found: {comic_id}")
            rec = self._row_to_record(row)

            new_title = title.strip() if title is not None and title.strip() else rec.title
            new_author = author if author is not None else rec.author
            new_series = series_name if series_name is not None else rec.series_name
            new_tags_json = (
                json.dumps([str(t).strip() for t in tags if str(t).strip()], ensure_ascii=False)
                if tags is not None
                else rec.tags_json
            )
            new_folder = str(Path(folder_path).resolve()) if folder_path is not None else rec.folder_path
            new_cbz = str(Path(cbz_path).resolve()) if cbz_path is not None else rec.cbz_path
            new_pdf = str(Path(pdf_path).resolve()) if pdf_path is not None else rec.pdf_path
            new_pages = int(page_count) if page_count is not None else rec.page_count
            new_covers = int(cover_count) if cover_count is not None else rec.cover_count
            new_attach = int(attachment_count) if attachment_count is not None else rec.attachment_count
            new_videos = int(video_count) if video_count is not None else rec.video_count
            new_novels = int(novel_count) if novel_count is not None else rec.novel_count
            norm_ct = (content_type or "").strip().lower()
            new_ct = norm_ct if norm_ct in _VALID_CONTENT_TYPES else rec.content_type

            new_bytes = _compute_total_bytes(
                Path(new_folder) if new_folder else None,
                Path(new_cbz) if new_cbz else None,
                Path(new_pdf) if new_pdf else None,
            )
            now = time.time()

            conn.execute(
                """
                UPDATE comics SET
                    title = ?, author = ?, series_name = ?, tags_json = ?,
                    folder_path = ?, cbz_path = ?, pdf_path = ?,
                    page_count = ?, cover_count = ?, attachment_count = ?,
                    content_type = ?, video_count = ?, novel_count = ?,
                    total_bytes = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_title,
                    new_author,
                    new_series,
                    new_tags_json,
                    new_folder,
                    new_cbz,
                    new_pdf,
                    new_pages,
                    new_covers,
                    new_attach,
                    new_ct,
                    new_videos,
                    new_novels,
                    new_bytes,
                    now,
                    rec.id,
                ),
            )
            updated = conn.execute("SELECT * FROM comics WHERE id = ?", (rec.id,)).fetchone()
            assert updated is not None
            return self._row_to_record(updated)

    def record_is_local(self, rec: ComicRecord) -> bool:
        paths = (rec.folder_path, rec.cbz_path, rec.pdf_path, rec.thumb_path)
        return (sanitize_filename(rec.id, fallback="") == rec.id
                and all(_is_within_root(Path(p), self.library_root) for p in paths if p)
                and _is_within_root(self.thumbs_dir / f"{rec.id}.jpg", self.library_root))

    def ensure_thumbnail(self, comic_id: str, *, force: bool = False) -> Optional[Path]:
        with self._thumbnail_locks[hash(comic_id) % len(self._thumbnail_locks)]:
            return self._ensure_thumbnail(comic_id, force=force)

    def _ensure_thumbnail(self, comic_id: str, *, force: bool) -> Optional[Path]:
        rec = self.get_comic(comic_id)
        if not rec or not self.record_is_local(rec):
            return None
        existing_thumb = Path(rec.thumb_path) if rec.thumb_path else (self.thumbs_dir / f"{rec.id}.jpg")
        if existing_thumb.is_file() and not force:
            return existing_thumb

        f_path = Path(rec.folder_path) if rec.folder_path else None
        c_path = Path(rec.cbz_path) if rec.cbz_path else None
        cover_src = _extract_first_cover_source(f_path, c_path)
        if cover_src is None:
            return None

        target = self.thumbs_dir / f"{rec.id}.jpg"
        built = _build_jpeg_thumbnail(cover_src, target)
        if built:
            with self._lock, self._connect() as conn:
                conn.execute(
                    "UPDATE comics SET thumb_path = ?, updated_at = ? WHERE id = ?",
                    (str(built), time.time(), rec.id),
                )
        return built

    def list_comics(
        self,
        category: Optional[str] = None,
        query: Optional[str] = None,
        sort: str = "newest",
        *,
        series_name: Optional[str] = None,
        author: Optional[str] = None,
        content_type: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> List[ComicRecord]:
        clauses: List[str] = []
        params: List[Any] = []

        if category and category.strip() not in ("全部", "all", "*"):
            clauses.append("category = ?")
            params.append(category.strip())

        if content_type and content_type.strip().lower() not in ("全部", "all", "*"):
            clauses.append("content_type = ?")
            params.append(content_type.strip().lower())

        if series_name:
            clauses.append("series_name = ?")
            params.append(series_name.strip())

        if author:
            clauses.append("author = ?")
            params.append(author.strip())

        if query and query.strip():
            tokens = [tok for tok in query.strip().split() if tok]
            for tok in tokens:
                like = f"%{tok}%"
                clauses.append(
                    "("
                    "title LIKE ? COLLATE NOCASE OR "
                    "COALESCE(author, '') LIKE ? COLLATE NOCASE OR "
                    "COALESCE(series_name, '') LIKE ? COLLATE NOCASE OR "
                    "tags_json LIKE ? COLLATE NOCASE OR "
                    "channel_name LIKE ? COLLATE NOCASE OR "
                    "category LIKE ? COLLATE NOCASE OR "
                    "chat LIKE ? COLLATE NOCASE"
                    ")"
                )
                params.extend([like] * 7)

        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        sort_map = {
            "newest": "created_at DESC, updated_at DESC",
            "oldest": "created_at ASC, updated_at ASC",
            "updated": "updated_at DESC, created_at DESC",
            "title": "LOWER(title) ASC, created_at DESC",
            "title_asc": "LOWER(title) ASC, created_at DESC",
            "title_desc": "LOWER(title) DESC, created_at DESC",
            "pages": "(page_count + cover_count) DESC, created_at DESC",
            "pages_desc": "(page_count + cover_count) DESC, created_at DESC",
            "size": "total_bytes DESC, created_at DESC",
            "size_desc": "total_bytes DESC, created_at DESC",
        }
        order_sql = sort_map.get((sort or "newest").strip().lower(), sort_map["newest"])

        sql = f"SELECT * FROM comics {where_sql} ORDER BY {order_sql}, id ASC"
        if limit is not None and limit > 0:
            sql += " LIMIT ? OFFSET ?"
            params.extend([int(limit), max(0, int(offset))])

        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_record(r) for r in rows]

    def category_stats(self) -> List[Dict[str, Any]]:
        """Return item counts, total pages/videos/novels, and total size in bytes per category."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    category,
                    COUNT(*) AS cnt,
                    COALESCE(SUM(total_bytes), 0) AS total_bytes,
                    COALESCE(SUM(page_count + cover_count), 0) AS total_pages,
                    COALESCE(SUM(video_count), 0) AS total_videos,
                    COALESCE(SUM(novel_count), 0) AS total_novels
                FROM comics
                GROUP BY category
                ORDER BY cnt DESC, category ASC
                """
            ).fetchall()
            return [
                {
                    "category": str(r["category"]),
                    "count": int(r["cnt"]),
                    "total_bytes": int(r["total_bytes"]),
                    "total_pages": int(r["total_pages"]),
                    "total_videos": int(r["total_videos"]),
                    "total_novels": int(r["total_novels"]),
                }
                for r in rows
            ]

    def library_summary(self) -> Dict[str, Any]:
        """Return overall library stats plus disk free space for dashboard display."""
        stats = self.category_stats()
        total_comics = sum(s["count"] for s in stats)
        total_bytes = sum(s["total_bytes"] for s in stats)
        total_pages = sum(s["total_pages"] for s in stats)
        total_videos = sum(s["total_videos"] for s in stats)
        total_novels = sum(s["total_novels"] for s in stats)
        free_bytes = 0
        try:
            free_bytes = int(shutil.disk_usage(str(self.library_root)).free)
        except OSError:
            pass
        return {
            "library_root": str(self.library_root),
            "total_comics": total_comics,
            "total_pages": total_pages,
            "total_videos": total_videos,
            "total_novels": total_novels,
            "total_bytes": total_bytes,
            "disk_free_bytes": free_bytes,
            "categories": stats,
        }

    def _cleanup_empty_ancestors(self, start_dir: Optional[Path]) -> None:
        if not start_dir:
            return
        cur = start_dir
        while _is_within_root(cur, self.library_root, allow_equal=False):
            if cur.name.startswith("_"):
                break
            try:
                if any(cur.iterdir()):
                    break
                cur.rmdir()
            except OSError:
                break
            cur = cur.parent

    @staticmethod
    def _resolve_non_colliding_destinations(
        dest_dir: Path,
        src_folder: Optional[Path],
        src_cbz: Optional[Path],
        src_pdf: Optional[Path],
    ) -> Tuple[Optional[Path], Optional[Path], Optional[Path]]:
        """Choose collision-free destination paths, keeping folder/CBZ/PDF stems aligned."""
        # Determine shared base stem if artifacts share one
        primary_stem: Optional[str] = None
        if src_folder and src_folder.exists():
            primary_stem = src_folder.name
        elif src_cbz and src_cbz.exists():
            primary_stem = src_cbz.stem
        elif src_pdf and src_pdf.exists():
            primary_stem = src_pdf.stem

        def _same(a: Path, b: Path) -> bool:
            return _norm_path_key(a) == _norm_path_key(b)

        def _matches_primary(p: Optional[Path], is_dir: bool) -> bool:
            if not p or not p.exists() or primary_stem is None:
                return False
            name_part = p.name if is_dir else p.stem
            return name_part.lower() == primary_stem.lower()

        folder_grouped = _matches_primary(src_folder, True)
        cbz_grouped = _matches_primary(src_cbz, False)
        pdf_grouped = _matches_primary(src_pdf, False)

        dst_folder: Optional[Path] = None
        dst_cbz: Optional[Path] = None
        dst_pdf: Optional[Path] = None

        if primary_stem is not None:
            counter = 1
            while True:
                cand_stem = primary_stem if counter == 1 else f"{primary_stem}_{counter}"
                cand_f = (dest_dir / cand_stem) if folder_grouped else None
                cand_c = (dest_dir / f"{cand_stem}{src_cbz.suffix}") if (cbz_grouped and src_cbz) else None
                cand_p = (dest_dir / f"{cand_stem}{src_pdf.suffix}") if (pdf_grouped and src_pdf) else None

                collision = False
                if cand_f and cand_f.exists() and src_folder and not _same(src_folder, cand_f):
                    collision = True
                if cand_c and cand_c.exists() and src_cbz and not _same(src_cbz, cand_c):
                    collision = True
                if cand_p and cand_p.exists() and src_pdf and not _same(src_pdf, cand_p):
                    collision = True

                if not collision:
                    dst_folder = cand_f
                    dst_cbz = cand_c
                    dst_pdf = cand_p
                    break
                counter += 1

        # Independently resolve any artifact whose stem differed from primary
        def _unique_single(src: Optional[Path], is_dir: bool) -> Optional[Path]:
            if not src or not src.exists():
                return None
            counter = 1
            while True:
                if is_dir:
                    cand = dest_dir / (src.name if counter == 1 else f"{src.name}_{counter}")
                else:
                    cand = dest_dir / (src.name if counter == 1 else f"{src.stem}_{counter}{src.suffix}")
                if not cand.exists() or _same(src, cand):
                    return cand
                counter += 1

        if src_folder and src_folder.exists() and not folder_grouped:
            dst_folder = _unique_single(src_folder, True)
        if src_cbz and src_cbz.exists() and not cbz_grouped:
            dst_cbz = _unique_single(src_cbz, False)
        if src_pdf and src_pdf.exists() and not pdf_grouped:
            dst_pdf = _unique_single(src_pdf, False)

        return dst_folder, dst_cbz, dst_pdf

    def _move_comic_to_dir(
        self,
        comic_id: str,
        dest_dir: Path,
        new_category: str,
        *,
        new_series_name: Optional[str] = None,
        update_series: bool = False,
        new_author: Optional[str] = None,
        new_tags: Optional[List[str]] = None,
        new_content_type: Optional[str] = None,
    ) -> ComicRecord:
        with self._lock:
            rec = self.get_comic(comic_id)
            if not rec:
                raise ComicNotFoundError(f"Comic not found: {comic_id}")

            dest_dir = dest_dir.resolve()
            if not self.record_is_local(rec) or not _is_within_root(dest_dir, self.library_root, allow_equal=True):
                raise PermissionError("拒绝移动媒体库范围外的文件")
            dest_dir.mkdir(parents=True, exist_ok=True)

            src_folder = Path(rec.folder_path) if rec.folder_path else None
            src_cbz = Path(rec.cbz_path) if rec.cbz_path else None
            src_pdf = Path(rec.pdf_path) if rec.pdf_path else None

            dst_folder, dst_cbz, dst_pdf = self._resolve_non_colliding_destinations(
                dest_dir, src_folder, src_cbz, src_pdf
            )

            move_plan: List[Tuple[Path, Path]] = []
            for src, dst in ((src_folder, dst_folder), (src_cbz, dst_cbz), (src_pdf, dst_pdf)):
                if src and dst and src.exists() and _norm_path_key(src) != _norm_path_key(dst):
                    move_plan.append((src, dst))

            old_parents = {
                src.parent for src, _ in move_plan if _is_within_root(src.parent, self.library_root)
            }

            moved: List[Tuple[Path, Path]] = []
            try:
                for src, dst in move_plan:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(dst))
                    moved.append((src, dst))

                final_folder = str(dst_folder.resolve()) if dst_folder else (rec.folder_path if (src_folder and src_folder.exists()) else None)
                final_cbz = str(dst_cbz.resolve()) if dst_cbz else (rec.cbz_path if (src_cbz and src_cbz.exists()) else None)
                final_pdf = str(dst_pdf.resolve()) if dst_pdf else (rec.pdf_path if (src_pdf and src_pdf.exists()) else None)

                final_series = new_series_name if update_series else rec.series_name
                final_author = new_author if (new_author and not rec.author) else rec.author
                final_tags_json = rec.tags_json
                if new_tags and not rec.tags:
                    final_tags_json = json.dumps(new_tags, ensure_ascii=False)
                norm_ct = (new_content_type or "").strip().lower()
                final_ct = norm_ct if norm_ct in _VALID_CONTENT_TYPES else rec.content_type

                with self._connect() as conn:
                    conn.execute(
                        """
                        UPDATE comics SET
                            category = ?,
                            series_name = ?,
                            author = ?,
                            tags_json = ?,
                            content_type = ?,
                            folder_path = ?,
                            cbz_path = ?,
                            pdf_path = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            new_category,
                            final_series,
                            final_author,
                            final_tags_json,
                            final_ct,
                            final_folder,
                            final_cbz,
                            final_pdf,
                            time.time(),
                            rec.id,
                        ),
                    )
                    row = conn.execute("SELECT * FROM comics WHERE id = ?", (rec.id,)).fetchone()
                    assert row is not None
                    updated_rec = self._row_to_record(row)
            except Exception:
                # Roll back any already-moved files on error to preserve consistency
                for orig_src, moved_dst in reversed(moved):
                    try:
                        if moved_dst.exists() and not orig_src.exists():
                            orig_src.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(moved_dst), str(orig_src))
                    except Exception:
                        pass
                raise

            for parent in old_parents:
                self._cleanup_empty_ancestors(parent)

            return updated_rec

    def move_comic_category(
        self,
        comic_id: str,
        new_category: str,
        *,
        new_series_name: Optional[str] = None,
        keep_series: bool = True,
    ) -> ComicRecord:
        """Safely move comic/media folder/.cbz/.pdf to `<library_root>/<new_category>[/<series>]` and update DB atomically."""
        rec = self.get_comic(comic_id)
        if not rec:
            raise ComicNotFoundError(f"Comic not found: {comic_id}")

        safe_cat = sanitize_filename(new_category or "未分类", fallback="未分类", max_len=40)
        dest_dir = self.library_root / safe_cat

        series_cats = {"连载漫画", "全彩条漫", "动漫番剧", "电子小说"}
        try:
            rules = load_category_rules(project_root=self.project_root, library_root=self.library_root)
            series_cats = {r.name for r in rules if r.enabled and r.group_by_series}
        except Exception:
            pass

        eff_series: Optional[str] = rec.series_name
        update_series = False
        if new_series_name is not None:
            cleaned = sanitize_filename(new_series_name, fallback="", max_len=60) if new_series_name.strip() else ""
            eff_series = cleaned or None
            update_series = True
            if eff_series:
                dest_dir = dest_dir / eff_series
        elif keep_series and rec.series_name and safe_cat in series_cats:
            safe_series = sanitize_filename(rec.series_name, fallback="", max_len=60)
            if safe_series:
                dest_dir = dest_dir / safe_series

        return self._move_comic_to_dir(
            comic_id,
            dest_dir,
            safe_cat,
            new_series_name=eff_series,
            update_series=update_series,
        )

    def delete_comic(self, comic_id: str, delete_files: bool = False) -> bool:
        """Delete a comic from the DB index and optionally remove its files safely inside `library_root`."""
        with self._lock:
            rec = self.get_comic(comic_id)
            if not rec:
                return False

            if delete_files:
                parents_to_clean = set()
                if rec.folder_path:
                    fp = Path(rec.folder_path)
                    if fp.exists() and _is_within_root(fp, self.library_root, allow_equal=False):
                        parents_to_clean.add(fp.parent)
                        shutil.rmtree(fp, ignore_errors=True)
                for file_str in (rec.cbz_path, rec.pdf_path):
                    if not file_str:
                        continue
                    fp = Path(file_str)
                    if fp.is_file() and _is_within_root(fp, self.library_root, allow_equal=False):
                        parents_to_clean.add(fp.parent)
                        try:
                            fp.unlink()
                        except OSError:
                            pass
                for parent in parents_to_clean:
                    self._cleanup_empty_ancestors(parent)

            # Remove cached thumbnail & reader extraction cache for this comic
            if rec.thumb_path:
                tp = Path(rec.thumb_path)
                if tp.is_file() and _is_within_root(tp, self.thumbs_dir, allow_equal=False):
                    try:
                        tp.unlink()
                    except OSError:
                        pass
            reader_cache = self.cache_dir / sanitize_filename(rec.id, fallback="comic")
            if (reader_cache.exists() and _is_within_root(reader_cache, self.cache_dir)
                    and _is_within_root(reader_cache, self.library_root)):
                shutil.rmtree(reader_cache, ignore_errors=True)

            with self._connect() as conn:
                conn.execute("DELETE FROM downloaded_assets WHERE comic_id = ?", (rec.id,))
                conn.execute("DELETE FROM comics WHERE id = ?", (rec.id,))
            return True

    def _is_comic_folder(self, directory: Path) -> bool:
        """Return True if `directory` is a leaf media folder (comic images, videos, novels, or media subdirs)."""
        try:
            entries = list(directory.iterdir())
        except OSError:
            return False
        if not entries:
            return False

        has_direct_images = any(p.is_file() and _is_image_name(p.name) for p in entries)
        if has_direct_images:
            return True

        # Subdirectories that are NOT reserved media subdirs (附件/视频/小说) indicate a container dir (category/series)
        subdirs = [p for p in entries if p.is_dir() and not p.name.startswith((".", "_"))]
        other_subdirs = [d for d in subdirs if d.name.lower() not in _MEDIA_SUBDIR_NAMES]
        if other_subdirs:
            return False

        # Direct video or novel files inside a leaf folder
        has_direct_media = any(
            p.is_file()
            and not p.name.startswith(".")
            and not p.name.endswith(".tmp")
            and (p.suffix.lower() in VIDEO_EXTS or p.suffix.lower() in NOVEL_EXTS)
            for p in entries
        )
        if has_direct_media:
            return True

        # Attachment / video / novel subdir-only leaf folder (e.g. `附件/` with PDF/ZIP)
        if subdirs and all(d.name.lower() in _MEDIA_SUBDIR_NAMES for d in subdirs):
            return any(
                f.is_file() and not f.name.startswith(".")
                for d in subdirs
                for f in d.rglob("*")
            )
        return False

    def _discover_disk_comics(
        self,
        category_names: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Walk `library_root` and group sibling folder/.cbz/.pdf artifacts into candidate library items."""
        known_categories = {str(n).strip().lower() for n in DEFAULT_CATEGORY_NAMES}
        if category_names:
            known_categories.update(str(n).strip().lower() for n in category_names if str(n).strip())

        # Keyed by (norm_parent_dir, stem_lower)
        grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}

        def _register(parent: Path, stem: str, kind: str, path: Path) -> None:
            key = (_norm_path_key(parent), stem.lower())
            item = grouped.get(key)
            if item is None:
                item = {
                    "parent": parent,
                    "title": stem,
                    "folder_path": None,
                    "cbz_path": None,
                    "pdf_path": None,
                }
                grouped[key] = item
            item[kind] = path

        def _walk(cur: Path, depth: int) -> None:
            if depth > 4:
                return
            try:
                children = sorted(cur.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                return

            for child in children:
                name = child.name
                if name.startswith(".") or name.startswith("_") or not _is_within_root(child, self.library_root):
                    continue

                if child.is_dir():
                    if name.lower() in _MEDIA_SUBDIR_NAMES:
                        continue
                    # Never mistake a top-level category directory itself for a single media item
                    if depth == 0 and name.lower() in known_categories:
                        _walk(child, depth + 1)
                        continue
                    if self._is_comic_folder(child):
                        _register(cur, child.name, "folder_path", child)
                    else:
                        _walk(child, depth + 1)
                elif child.is_file():
                    ext = child.suffix.lower()
                    if ext == ".cbz":
                        _register(cur, child.stem, "cbz_path", child)
                    elif ext == ".pdf":
                        _register(cur, child.stem, "pdf_path", child)

        _walk(self.library_root, 0)
        return list(grouped.values())

    def scan_library(
        self,
        *,
        prune_missing: bool = False,
        rules: Optional[List[CategoryRule]] = None,
    ) -> Dict[str, Any]:
        """Scan `<library_root>` for comic/video/novel folders, CBZs, and PDFs and sync them into SQLite."""
        active_rules = (
            rules
            if rules is not None
            else load_category_rules(
                project_root=self.project_root,
                library_root=self.library_root,
            )
        )

        added = 0
        updated = 0
        skipped = 0
        pruned = 0

        with self._lock:
            candidates = self._discover_disk_comics(category_names=[r.name for r in active_rules])

            # Build lookup of existing records by normalized artifact paths
            existing_all = self.list_comics()
            by_path: Dict[str, ComicRecord] = {}
            for rec in existing_all:
                for p in (rec.folder_path, rec.cbz_path, rec.pdf_path):
                    if p:
                        by_path[_norm_path_key(p)] = rec

            seen_ids = set()

            for item in candidates:
                f_path: Optional[Path] = item["folder_path"]
                c_path: Optional[Path] = item["cbz_path"]
                p_path: Optional[Path] = item["pdf_path"]
                parent: Path = item["parent"]
                stem: str = item["title"]

                matched_rec: Optional[ComicRecord] = None
                for p in (f_path, c_path, p_path):
                    if p:
                        found = by_path.get(_norm_path_key(p))
                        if found:
                            matched_rec = found
                            break

                # Determine category & series from relative path under library_root
                try:
                    rel_parts = parent.resolve().relative_to(self.library_root).parts
                except ValueError:
                    rel_parts = ()

                if len(rel_parts) == 0:
                    disk_category = "未分类"
                    disk_series: Optional[str] = None
                elif len(rel_parts) == 1:
                    disk_category = rel_parts[0]
                    disk_series = None
                else:
                    disk_category = rel_parts[0]
                    disk_series = rel_parts[1]

                # Count pages, videos, novels, attachments
                if f_path and f_path.is_dir():
                    is_novel = matched_rec.content_type == "novel" if matched_rec else disk_category == "电子小说"
                    page_count, cover_count, attach_count, video_count, novel_count = _count_folder_media(
                        f_path, pdf_as_novel=is_novel,
                    )
                elif c_path and c_path.is_file():
                    page_count, cover_count = _count_cbz_media(c_path)
                    attach_count, video_count, novel_count = 0, 0, 0
                else:
                    page_count, cover_count, attach_count, video_count, novel_count = 0, 0, 0, 0, 0

                total_bytes = _compute_total_bytes(f_path, c_path, p_path)

                if matched_rec is not None:
                    seen_ids.add(matched_rec.id)
                    new_f = str(f_path.resolve()) if f_path else matched_rec.folder_path
                    new_c = str(c_path.resolve()) if c_path else matched_rec.cbz_path
                    new_p = str(p_path.resolve()) if p_path else matched_rec.pdf_path
                    eff_ct = _infer_record_content_type(
                        matched_rec.category,
                        page_count,
                        video_count,
                        novel_count,
                    )
                    needs_update = (
                        new_f != matched_rec.folder_path
                        or new_c != matched_rec.cbz_path
                        or new_p != matched_rec.pdf_path
                        or page_count != matched_rec.page_count
                        or cover_count != matched_rec.cover_count
                        or video_count != matched_rec.video_count
                        or novel_count != matched_rec.novel_count
                        or total_bytes != matched_rec.total_bytes
                        or (not matched_rec.thumb_path or not Path(matched_rec.thumb_path).is_file())
                    )
                    if needs_update:
                        self.record_comic(
                            comic_id=matched_rec.id,
                            title=matched_rec.title,
                            category=matched_rec.category,
                            series_name=matched_rec.series_name or disk_series,
                            author=matched_rec.author,
                            page_count=page_count,
                            cover_count=cover_count,
                            attachment_count=attach_count,
                            content_type=eff_ct,
                            video_count=video_count,
                            novel_count=novel_count,
                            folder_path=new_f,
                            cbz_path=new_c,
                            pdf_path=new_p,
                            total_bytes=total_bytes,
                        )
                        updated += 1
                    else:
                        skipped += 1
                    continue

                # Brand-new item found on disk: extract metadata from ComicInfo.xml + categorizer
                comic_info = _parse_comicinfo_from_cbz(c_path) if c_path else {}
                title_val = comic_info.get("title") or stem
                cls_res = classify_comic(
                    title=title_val,
                    caption="",
                    channel="",
                    page_count=page_count,
                    video_count=video_count,
                    novel_count=novel_count,
                    archive_count=attach_count,
                    rules=active_rules,
                )

                # Respect the item's current folder location for category (so manual folder placement is preserved!)
                final_category = disk_category
                final_series = disk_series or comic_info.get("series_name") or cls_res.series_name
                final_author = comic_info.get("author") or cls_res.author
                final_tags = comic_info.get("tags") or cls_res.tags
                final_url = comic_info.get("source_url") or ""
                final_content_type = _infer_record_content_type(
                    final_category,
                    page_count,
                    video_count,
                    novel_count,
                )

                rec = self.record_comic(
                    title=title_val,
                    category=final_category,
                    source_url=final_url,
                    series_name=final_series,
                    author=final_author,
                    tags=final_tags,
                    page_count=page_count,
                    cover_count=cover_count,
                    attachment_count=attach_count,
                    content_type=final_content_type,
                    video_count=video_count,
                    novel_count=novel_count,
                    folder_path=f_path,
                    cbz_path=c_path,
                    pdf_path=p_path,
                    total_bytes=total_bytes,
                )
                seen_ids.add(rec.id)
                added += 1

            if prune_missing:
                for rec in existing_all:
                    if rec.id in seen_ids:
                        continue
                    has_any = any(
                        p and Path(p).exists()
                        for p in (rec.folder_path, rec.cbz_path, rec.pdf_path)
                    )
                    if not has_any:
                        self.delete_comic(rec.id, delete_files=False)
                        pruned += 1

            with self._connect() as conn:
                total = conn.execute("SELECT COUNT(*) FROM comics").fetchone()[0]
            return {
                "added": added,
                "updated": updated,
                "skipped": skipped,
                "pruned": pruned,
                "total": total,
            }

    def auto_organize_uncategorized(
        self,
        *,
        mode: str = "smart",
        rules: Optional[List[CategoryRule]] = None,
        dry_run: bool = False,
        scan_first: bool = True,
    ) -> Dict[str, Any]:
        """Re-classify and relocate comics sitting at library root or in `未分类`."""
        active_rules = (
            rules
            if rules is not None
            else load_category_rules(
                project_root=self.project_root,
                library_root=self.library_root,
            )
        )

        if scan_first and not dry_run:
            self.scan_library(rules=active_rules)

        comics = self.list_comics()
        candidates: List[ComicRecord] = []
        root_key = _norm_path_key(self.library_root)

        for rec in comics:
            at_root = False
            for p_str in (rec.folder_path, rec.cbz_path, rec.pdf_path):
                if p_str and Path(p_str).exists():
                    if _norm_path_key(Path(p_str).parent) == root_key:
                        at_root = True
                        break
            if rec.category == "未分类" or at_root:
                candidates.append(rec)

        checked = len(candidates)
        moved = 0
        unchanged = 0
        errors: List[str] = []
        moves: List[Dict[str, str]] = []

        for rec in candidates:
            cls_res = classify_comic(
                title=rec.title,
                caption="",
                channel=rec.channel_name,
                page_count=rec.page_count,
                video_count=rec.video_count,
                novel_count=rec.novel_count,
                archive_count=rec.attachment_count,
                rules=active_rules,
            )
            norm_mode = (mode or "smart").strip().lower()
            target_dir = resolve_target_dir(
                self.library_root,
                cls_res,
                mode=norm_mode,
                channel=rec.channel_name,
                timestamp=rec.created_at,
            )

            # In smart mode, skip moving if still classified as 未分类 and already inside 未分类 (or unclassifiable at root)
            if norm_mode == "smart" and cls_res.category == "未分类":
                unchanged += 1
                continue

            # Determine current parent dir
            cur_parent: Optional[Path] = None
            for p_str in (rec.folder_path, rec.cbz_path, rec.pdf_path):
                if p_str and Path(p_str).exists():
                    cur_parent = Path(p_str).parent
                    break

            target_cat = cls_res.category if norm_mode == "smart" else target_dir.name
            if cur_parent and _norm_path_key(cur_parent) == _norm_path_key(target_dir) and rec.category == target_cat:
                unchanged += 1
                continue

            move_info = {
                "id": rec.id,
                "title": rec.title,
                "from_category": rec.category,
                "to_category": target_cat,
                "target_dir": str(target_dir),
                "reason": cls_res.matched_reason,
            }

            if dry_run:
                moves.append(move_info)
                moved += 1
                continue

            try:
                self._move_comic_to_dir(
                    rec.id,
                    target_dir,
                    target_cat,
                    new_series_name=cls_res.series_name,
                    update_series=bool(cls_res.series_name and not rec.series_name),
                    new_author=cls_res.author,
                    new_tags=cls_res.tags,
                    new_content_type=cls_res.content_type,
                )
                moves.append(move_info)
                moved += 1
            except Exception as exc:
                errors.append(f"{rec.title}: {exc}")

        return {
            "checked": checked,
            "moved": moved,
            "unchanged": unchanged,
            "errors": errors,
            "moves": moves,
        }

    def _extract_cbz_to_cache(self, comic_id: str, cbz_path: Path) -> List[Path]:
        """Safely extract CBZ images to `_cache/reader/<comic_id>` with mtime/size cache validation."""
        entries = _list_cbz_image_entries(cbz_path)
        if not entries or sum(e.file_size for e in entries) > MAX_CBZ_CACHE_BYTES:
            return []

        stat = cbz_path.stat()
        sig = {"version": 2, "cbz": str(cbz_path.resolve()), "mtime_ns": stat.st_mtime_ns, "size": stat.st_size}

        comic_cache = self.cache_dir / sanitize_filename(comic_id, fallback="comic")
        meta_file = comic_cache / ".cache_meta.json"
        if not _is_within_root(comic_cache, self.library_root) or not _is_within_root(meta_file, comic_cache):
            return []

        if comic_cache.is_dir() and meta_file.is_file():
            try:
                cached_sig = json.loads(meta_file.read_text(encoding="utf-8"))
                if cached_sig == sig:
                    cached_imgs = _list_folder_images(comic_cache)
                    if len(cached_imgs) == len(entries):
                        return cached_imgs
            except Exception:
                pass

        # Rebuild cache directory cleanly
        if comic_cache.exists():
            shutil.rmtree(comic_cache, ignore_errors=True)
        comic_cache.mkdir(parents=True, exist_ok=True)

        extracted: List[Path] = []
        pad = max(3, len(str(len(entries))))
        try:
            with zipfile.ZipFile(cbz_path, "r") as zf:
                for idx, entry in enumerate(entries, start=1):
                    orig_name = Path(entry.filename).name
                    ext = Path(orig_name).suffix.lower() or ".jpg"
                    safe_stem = sanitize_filename(Path(orig_name).stem, fallback="page", max_len=40)
                    if idx == 1 and _COVER_NAME_RE.match(orig_name):
                        out_name = f"000_cover{ext}"
                    else:
                        out_name = f"{idx:0{pad}d}_{safe_stem}{ext}"
                    out_path = comic_cache / out_name
                    # Prevent zip-slip even though we use sanitized flat names
                    if not _is_within_root(out_path, comic_cache, allow_equal=False):
                        continue
                    with zf.open(entry, "r") as src_f, out_path.open("wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
                    extracted.append(out_path)
            meta_file.write_text(json.dumps(sig, ensure_ascii=False), encoding="utf-8")
        except (OSError, zipfile.BadZipFile, RuntimeError):
            return []

        extracted.sort(key=lambda p: _natural_page_sort_key(p.name))
        return extracted

    def get_comic_pages(self, comic_id: str, *, extract_cbz: bool = True) -> List[Path]:
        """Return ordered list of image `Path`s for a comic (from folder or extracted from CBZ)."""
        rec = self.get_comic(comic_id)
        if not rec or not self.record_is_local(rec):
            return []

        if rec.folder_path:
            f_path = Path(rec.folder_path)
            if f_path.is_dir():
                imgs = _reader_folder_pages(f_path)
                if imgs:
                    return list(imgs)

        if rec.cbz_path:
            c_path = Path(rec.cbz_path)
            if c_path.is_file() and extract_cbz:
                with self._lock:
                    return self._extract_cbz_to_cache(rec.id, c_path)

        return []

    def list_comic_page_names(self, comic_id: str) -> List[str]:
        """Lightweight page name listing for Web Comic Reader without extracting CBZ."""
        rec = self.get_comic(comic_id)
        if not rec or not self.record_is_local(rec):
            return []

        if rec.folder_path:
            f_path = Path(rec.folder_path)
            if f_path.is_dir():
                imgs = _reader_folder_pages(f_path)
                if imgs:
                    return [p.name for p in imgs]

        if rec.cbz_path:
            c_path = Path(rec.cbz_path)
            if c_path.is_file():
                return [Path(e.filename).name for e in _list_cbz_image_entries(c_path)]

        return []

    def read_comic_page_bytes(self, comic_id: str, page_index: int) -> Optional[Tuple[bytes, str]]:
        """Read raw `(image_bytes, mime_type)` for a 0-based page index from folder or CBZ."""
        if page_index < 0:
            return None
        rec = self.get_comic(comic_id)
        if not rec or not self.record_is_local(rec):
            return None

        if rec.folder_path:
            f_path = Path(rec.folder_path)
            if f_path.is_dir():
                imgs = _reader_folder_pages(f_path)
                if imgs:
                    if page_index >= len(imgs):
                        return None
                    target = imgs[page_index]
                    if target.is_symlink() or not _is_within_root(target, self.library_root):
                        return None
                    try:
                        return target.read_bytes(), _mime_for_image(target.name)
                    except OSError:
                        return None

        if rec.cbz_path:
            c_path = Path(rec.cbz_path)
            if c_path.is_file():
                try:
                    with zipfile.ZipFile(c_path, "r") as zf:
                        entries = _sorted_cbz_images(zf)
                        if page_index >= len(entries):
                            return None
                        entry = entries[page_index]
                        return zf.read(entry), _mime_for_image(entry.filename)
                except (OSError, zipfile.BadZipFile, KeyError, RuntimeError):
                    return None

        return None

    def _collect_record_media_entries(self, rec: ComicRecord) -> List[Tuple[Path, str, str]]:
        """Collect ordered `(path, kind, rel_path)` media files for a record."""
        if not self.record_is_local(rec):
            return []
        if rec.folder_path:
            f_path = Path(rec.folder_path)
            if f_path.is_dir():
                return _list_folder_media_files(f_path, pdf_as_novel=rec.content_type == "novel")
        if rec.pdf_path:
            p_path = Path(rec.pdf_path)
            if p_path.is_file():
                return [(p_path, "archive", p_path.name)]
        return []

    def get_reading_progress(self, comic_id: str) -> Dict[str, Any]:
        """Return persisted reading progress / bookmark for `comic_id` (T20)."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM reading_progress WHERE comic_id = ?", (str(comic_id),)).fetchone()
            if row is None:
                return {
                    "comic_id": str(comic_id),
                    "page_index": 0,
                    "file_index": 0,
                    "char_offset": 0,
                    "bookmark_note": "",
                    "encoding": "",
                    "updated_at": 0.0,
                }
            return {
                "comic_id": str(row["comic_id"]),
                "page_index": int(row["page_index"] or 0),
                "file_index": int(row["file_index"] or 0),
                "char_offset": int(row["char_offset"] or 0),
                "bookmark_note": str(row["bookmark_note"] or ""),
                "encoding": str(row["encoding"] or ""),
                "updated_at": float(row["updated_at"] or 0.0),
            }

    def list_all_reading_progress(self) -> Dict[str, Dict[str, Any]]:
        """Return map of comic_id -> reading progress for real offline-pack planning (T19/T20)."""
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM reading_progress").fetchall()
            return {
                str(r["comic_id"]): {
                    "comic_id": str(r["comic_id"]),
                    "page_index": int(r["page_index"] or 0),
                    "file_index": int(r["file_index"] or 0),
                    "char_offset": int(r["char_offset"] or 0),
                    "bookmark_note": str(r["bookmark_note"] or ""),
                    "encoding": str(r["encoding"] or ""),
                    "updated_at": float(r["updated_at"] or 0.0),
                }
                for r in rows
            }

    def save_reading_progress(
        self,
        comic_id: str,
        *,
        page_index: Optional[int] = None,
        file_index: Optional[int] = None,
        char_offset: Optional[int] = None,
        bookmark_note: Optional[str] = None,
        encoding: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Persist reading position / bookmark for `comic_id` cleanly (T20)."""
        cur = self.get_reading_progress(comic_id)
        new_page = max(0, int(page_index)) if page_index is not None else cur["page_index"]
        new_file = max(0, int(file_index)) if file_index is not None else cur["file_index"]
        new_off = max(0, int(char_offset)) if char_offset is not None else cur["char_offset"]
        new_note = str(bookmark_note)[:240] if bookmark_note is not None else cur["bookmark_note"]
        new_enc = str(encoding)[:32] if encoding is not None else cur["encoding"]
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO reading_progress (
                    comic_id, page_index, file_index, char_offset, bookmark_note, encoding, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (str(comic_id), new_page, new_file, new_off, new_note, new_enc, now),
            )
        return self.get_reading_progress(comic_id)

    def list_media_files(self, comic_id: str) -> List[Dict[str, Any]]:
        """Return ordered metadata for video, novel, and attachment files belonging to `comic_id`."""
        rec = self.get_comic(comic_id)
        if not rec:
            return []

        entries = self._collect_record_media_entries(rec)
        result: List[Dict[str, Any]] = []
        for idx, (path, kind, rel_path) in enumerate(entries):
            try:
                size_bytes = int(path.stat().st_size)
            except OSError:
                size_bytes = 0
            ext = path.suffix.lower()
            inline_ok = ext in _READABLE_NOVEL_EXTS or kind in ("video", "image")
            ext_only = not inline_ok
            result.append(
                {
                    "index": idx,
                    "name": path.name,
                    "kind": kind,
                    "size_bytes": size_bytes,
                    "mime": _mime_for_media(path.name),
                    "rel_path": rel_path,
                    "external_open_only": ext_only,
                    "open_mode": "external_download" if ext_only else "inline",
                    "open_hint": (
                        "此格式不支持网页内直读，请下载后使用系统外部阅读器打开"
                        if ext_only
                        else ""
                    ),
                }
            )
        return result

    def get_media_file_path(self, comic_id: str, file_index: int) -> Optional[Path]:
        """Return resolved media file `Path` strictly confined inside `library_root` for streaming/download."""
        if file_index < 0:
            return None
        rec = self.get_comic(comic_id)
        if not rec:
            return None

        entries = self._collect_record_media_entries(rec)
        if file_index >= len(entries):
            return None

        raw_path = entries[file_index][0]
        try:
            resolved = raw_path.resolve()
        except OSError:
            return None

        if not resolved.is_file():
            return None
        if not _is_within_root(resolved, self.library_root, allow_equal=False):
            return None
        return resolved

    def _resolve_epub_entry(
        self,
        comic_id: str,
        file_index: int = 0,
    ) -> Optional[Tuple[ComicRecord, int, Path, str]]:
        """Resolve an `.epub` media entry strictly confined inside `library_root`."""
        if file_index < 0:
            return None
        rec = self.get_comic(comic_id)
        if not rec or not self.record_is_local(rec):
            return None

        entries = self._collect_record_media_entries(rec)
        if not entries:
            return None

        chosen: Optional[Tuple[int, Path, str]] = None
        if file_index < len(entries) and entries[file_index][0].suffix.lower() == ".epub":
            chosen = (file_index, entries[file_index][0], entries[file_index][2])
        else:
            epub_entries = [
                (idx, p, rel)
                for idx, (p, _kind, rel) in enumerate(entries)
                if p.suffix.lower() == ".epub"
            ]
            if file_index < len(epub_entries):
                chosen = epub_entries[file_index]

        if chosen is None:
            return None

        actual_index, raw_path, rel_path = chosen
        try:
            target = raw_path.resolve()
        except OSError:
            return None

        if not target.is_file() or not _is_within_root(target, self.library_root, allow_equal=False):
            return None
        return rec, actual_index, target, rel_path

    def list_epub_chapters(
        self,
        comic_id: str,
        file_index: int = 0,
    ) -> Optional[Dict[str, Any]]:
        """List metadata and ordered spine chapters for an `.epub` file inside `library_root`."""
        resolved = self._resolve_epub_entry(comic_id, file_index=file_index)
        if resolved is None:
            return None
        rec, actual_index, target, rel_path = resolved
        book_info = read_epub_book_info(target)
        if book_info is None:
            return None
        return {
            "comic_id": rec.id,
            "file_index": actual_index,
            "name": target.name,
            "rel_path": rel_path,
            "metadata": book_info["metadata"],
            "chapters": book_info["chapters"],
        }

    def read_epub_chapter(
        self,
        comic_id: str,
        file_index: int = 0,
        chapter_index: int = 0,
        *,
        max_chars: int = 200000,
    ) -> Optional[Dict[str, Any]]:
        """Read clean plain text for a chapter of an `.epub` file inside `library_root`."""
        if chapter_index < 0:
            return None
        resolved = self._resolve_epub_entry(comic_id, file_index=file_index)
        if resolved is None:
            return None
        rec, actual_index, target, rel_path = resolved
        bundle = read_epub_chapter_with_info(target, chapter_index=chapter_index, max_chars=max_chars)
        if bundle is None:
            return None
        try:
            size_bytes = int(target.stat().st_size)
        except OSError:
            size_bytes = 0
        chapter = bundle["chapter"]
        return {
            "comic_id": rec.id,
            "file_index": actual_index,
            "index": chapter["index"],
            "name": target.name,
            "rel_path": rel_path,
            "format": "epub",
            "encoding": "utf-8",
            "size_bytes": size_bytes,
            "chapter_index": chapter["index"],
            "title": chapter["title"],
            "chapter_title": chapter["title"],
            "chapter_count": chapter["chapter_count"],
            "metadata": bundle["metadata"],
            "chapters": bundle["chapters"],
            "total_chars": chapter["total_chars"],
            "returned_chars": chapter["returned_chars"],
            "truncated": chapter["truncated"],
            "text": chapter["text"],
        }

    def read_novel_text(
        self,
        comic_id: str,
        file_index: int = 0,
        max_chars: int = 200000,
        chapter_index: int = 0,
        *,
        offset: int = 0,
        limit: Optional[int] = None,
        encoding_override: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Read a `.txt`, `.md`, or `.epub` novel file with segmented offset/limit, encoding preview, and chapter support."""
        if file_index < 0:
            return None
        rec = self.get_comic(comic_id)
        if not rec or not self.record_is_local(rec):
            return None

        entries = self._collect_record_media_entries(rec)
        if not entries:
            return None

        chosen: Optional[Tuple[int, Path, str]] = None
        if file_index < len(entries) and entries[file_index][0].suffix.lower() in _READABLE_NOVEL_EXTS:
            chosen = (file_index, entries[file_index][0], entries[file_index][2])
        else:
            readable_entries = [
                (idx, p, rel)
                for idx, (p, _kind, rel) in enumerate(entries)
                if p.suffix.lower() in _READABLE_NOVEL_EXTS
            ]
            if file_index < len(readable_entries):
                chosen = readable_entries[file_index]

        if chosen is None:
            return None

        actual_index, raw_path, rel_path = chosen
        if raw_path.suffix.lower() == ".epub":
            epub_data = self.read_epub_chapter(
                rec.id,
                file_index=actual_index,
                chapter_index=chapter_index,
                max_chars=max_chars,
            )
            if epub_data is None:
                return None
            return {
                **epub_data,
                "index": actual_index,
                "file_index": actual_index,
                "format": "epub",
                "scripts_stripped": True,
            }

        try:
            target = raw_path.resolve()
        except OSError:
            return None

        if not target.is_file() or not _is_within_root(target, self.library_root, allow_equal=False):
            return None

        eff_offset = max(0, int(offset or 0))
        eff_limit = max(1, int(limit)) if (limit is not None and int(limit) > 0) else (
            max(1, int(max_chars)) if max_chars and max_chars > 0 else 0
        )

        try:
            size_bytes = int(target.stat().st_size)
            # Read bounded prefix for gigantic (>30MB) files while reading normal novels completely
            max_read_bytes = 30 * 1024 * 1024
            partial_read = False
            if size_bytes > max_read_bytes and eff_limit > 0:
                read_limit = min(size_bytes, max((eff_offset + eff_limit) * 4 + 8192, 1024 * 1024))
                with target.open("rb") as f:
                    raw_bytes = f.read(read_limit)
                partial_read = True
            else:
                raw_bytes = target.read_bytes()
        except OSError:
            return None

        allowed_encodings = ("utf-8", "utf-8-sig", "gb18030", "gbk", "big5", "shift_jis", "utf-16")
        req_enc = (encoding_override or "").strip().lower()
        if req_enc in allowed_encodings:
            try:
                decoded = raw_bytes.decode(req_enc, errors="replace")
                encoding = req_enc
            except Exception:
                decoded, encoding = _decode_novel_bytes(raw_bytes)
        else:
            decoded, encoding = _decode_novel_bytes(raw_bytes)

        normalized = decoded.replace("\r\n", "\n").replace("\r", "\n")
        total_chars = len(normalized)
        start_pos = min(eff_offset, total_chars)
        if eff_limit > 0:
            end_pos = min(total_chars, start_pos + eff_limit)
            text_out = normalized[start_pos:end_pos]
            has_more = (end_pos < total_chars) or partial_read
            truncated = (start_pos == 0 and has_more) or (end_pos < total_chars) or partial_read
        else:
            end_pos = total_chars
            text_out = normalized[start_pos:]
            has_more = partial_read
            truncated = partial_read

        return {
            "comic_id": rec.id,
            "index": actual_index,
            "name": target.name,
            "rel_path": rel_path,
            "format": "text",
            "encoding": encoding,
            "available_encodings": list(allowed_encodings),
            "size_bytes": size_bytes,
            "total_chars": total_chars,
            "offset": start_pos,
            "next_offset": end_pos,
            "has_more": has_more,
            "returned_chars": len(text_out),
            "truncated": truncated,
            "text": text_out,
        }

    def cleanup_cache(self, *, max_age_seconds: Optional[float] = None) -> Dict[str, Any]:
        """Safely remove stale reader cache files under `_cache` and orphan thumbnails under `_thumbs`."""
        removed_cache_files = 0
        removed_orphan_thumbs = 0
        freed_bytes = 0

        cutoff: Optional[float] = None
        if max_age_seconds is not None and max_age_seconds > 0:
            cutoff = time.time() - float(max_age_seconds)

        with self._lock:
            # 1. Clean extracted reader cache & stale subdirectories under <library_root>/_cache
            cache_root = self.library_root / "_cache"
            if (
                cache_root.is_dir()
                and not cache_root.is_symlink()
                and _is_within_root(cache_root, self.library_root, allow_equal=False)
            ):
                for dirpath, dirnames, filenames in os.walk(str(cache_root), topdown=False, followlinks=False):
                    cur_dir = Path(dirpath)
                    for fname in filenames:
                        fp = cur_dir / fname
                        if fp.is_symlink() or not _is_within_root(fp, cache_root, allow_equal=False):
                            continue
                        try:
                            st = fp.stat()
                        except OSError:
                            continue
                        if cutoff is not None and st.st_mtime > cutoff:
                            continue
                        try:
                            fp.unlink()
                            removed_cache_files += 1
                            freed_bytes += int(st.st_size)
                        except OSError:
                            pass
                    for dname in dirnames:
                        dp = cur_dir / dname
                        if dp.is_symlink() or not _is_within_root(dp, cache_root, allow_equal=False):
                            continue
                        try:
                            dp.rmdir()
                        except OSError:
                            pass

            # 2. Clean orphan thumbnails under <library_root>/_thumbs not referenced by any DB row
            if (
                self.thumbs_dir.is_dir()
                and not self.thumbs_dir.is_symlink()
                and _is_within_root(self.thumbs_dir, self.library_root, allow_equal=False)
            ):
                active_thumb_keys = set()
                with self._connect() as conn:
                    for row in conn.execute("SELECT id, thumb_path FROM comics").fetchall():
                        if row["thumb_path"]:
                            active_thumb_keys.add(_norm_path_key(row["thumb_path"]))
                        rec_id = str(row["id"] or "")
                        if rec_id and sanitize_filename(rec_id, fallback="") == rec_id:
                            active_thumb_keys.add(_norm_path_key(self.thumbs_dir / f"{rec_id}.jpg"))

                try:
                    thumb_entries = list(self.thumbs_dir.iterdir())
                except OSError:
                    thumb_entries = []

                for entry in thumb_entries:
                    if (
                        entry.is_symlink()
                        or not entry.is_file()
                        or not _is_within_root(entry, self.thumbs_dir, allow_equal=False)
                    ):
                        continue
                    if _norm_path_key(entry) in active_thumb_keys:
                        continue
                    try:
                        size = int(entry.stat().st_size)
                        entry.unlink()
                        removed_orphan_thumbs += 1
                        freed_bytes += size
                    except OSError:
                        pass

        return {
            "removed_cache_files": removed_cache_files,
            "removed_orphan_thumbs": removed_orphan_thumbs,
            "freed_bytes": freed_bytes,
        }

    def find_duplicate_comics(self) -> List[Dict[str, Any]]:
        """Group potentially duplicated library entries by normalized title or `(chat, post_id)` source."""
        records = self.list_comics()
        if len(records) < 2:
            return []

        parent = list(range(len(records)))

        def _find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def _union(a: int, b: int) -> None:
            ra, rb = _find(a), _find(b)
            if ra != rb:
                parent[rb] = ra

        source_keys: List[str] = []
        title_keys: List[str] = []
        by_source: Dict[str, int] = {}
        by_title: Dict[str, int] = {}

        for idx, rec in enumerate(records):
            s_key = _extract_dedup_source_key(rec)
            t_key = _normalize_title_for_dedup(rec.title)
            source_keys.append(s_key)
            title_keys.append(t_key)

            if s_key:
                if s_key in by_source:
                    _union(by_source[s_key], idx)
                else:
                    by_source[s_key] = idx

            if len(t_key) >= 2:
                if t_key in by_title:
                    _union(by_title[t_key], idx)
                else:
                    by_title[t_key] = idx

        components: Dict[int, List[int]] = {}
        for idx in range(len(records)):
            root = _find(idx)
            components.setdefault(root, []).append(idx)

        groups: List[Dict[str, Any]] = []
        for idxs in components.values():
            if len(idxs) < 2:
                continue

            # Determine match reason(s) inside this component
            seen_src: Dict[str, int] = {}
            seen_ttl: Dict[str, int] = {}
            for i in idxs:
                if source_keys[i]:
                    seen_src[source_keys[i]] = seen_src.get(source_keys[i], 0) + 1
                if len(title_keys[i]) >= 2:
                    seen_ttl[title_keys[i]] = seen_ttl.get(title_keys[i], 0) + 1

            has_same_source = any(cnt >= 2 for cnt in seen_src.values())
            has_same_title = any(cnt >= 2 for cnt in seen_ttl.values())
            if has_same_source and has_same_title:
                reason = "same_source_and_title"
            elif has_same_source:
                reason = "same_source"
            else:
                reason = "same_title"

            group_recs = [records[i] for i in idxs]
            group_recs.sort(
                key=lambda r: (
                    1 if r.is_cover_only else 0,
                    -(r.total_pages + r.video_count + r.novel_count),
                    -int(r.total_bytes or 0),
                    r.created_at,
                    r.id,
                )
            )

            best_key = next((k for k, cnt in seen_ttl.items() if cnt >= 2), "")
            if not best_key:
                best_key = next((k for k, cnt in seen_src.items() if cnt >= 2), group_recs[0].title)

            total_bytes = sum(int(r.total_bytes or 0) for r in group_recs)
            reclaimable_bytes = sum(int(r.total_bytes or 0) for r in group_recs[1:])

            groups.append(
                {
                    "key": best_key,
                    "reason": reason,
                    "count": len(group_recs),
                    "total_bytes": total_bytes,
                    "reclaimable_bytes": reclaimable_bytes,
                    "recommended_keep_id": group_recs[0].id,
                    "items": [r.to_dict() for r in group_recs],
                }
            )

        groups.sort(key=lambda g: (-int(g["reclaimable_bytes"]), -int(g["count"]), str(g["key"])))
        return groups
