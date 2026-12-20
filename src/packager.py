from __future__ import annotations

import gc
import hashlib
import io
import os
import re
import shutil
import tempfile
import time
import warnings
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from .parser import ARCHIVE_EXTS, IMAGE_EXTS, sanitize_filename

MSG_ID_PREFIX_RE = re.compile(r"^(\d+)_")
NATURAL_SPLIT_RE = re.compile(r"(\d+)")
XML_INVALID_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

SUPPORTED_IMAGE_EXTS = IMAGE_EXTS | {".gif"}
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".flv", ".ts", ".wmv"}
NOVEL_EXTS = {".txt", ".epub", ".mobi", ".azw3", ".fb2", ".docx", ".rtf", ".md"}

_EXPLICIT_NUM_RE = re.compile(
    r"(?:\d+|第\s*[一二三四五六七八九十百千两]+|[一二三四五六七八九十]+[话話回章卷集部期])"
)
_MEDIA_SUBDIR_NAMES = {"附件", "视频", "小说", "attachments", "attachment", "videos", "video", "novels", "novel"}

PIL_FORMAT_TO_EXT: Dict[str, str] = {
    "JPEG": ".jpg",
    "JPG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
    "BMP": ".bmp",
    "GIF": ".gif",
    "TIFF": ".tif",
    "AVIF": ".avif",
}

# Raised safely above Pillow's default (~89M px) for legitimate tall Webtoon/条漫 strips.
MAX_SAFE_IMAGE_PIXELS = 300_000_000
# At 150 DPI, 28,000 px = 13,440 pt, safely below the PDF 1.4/1.7 14,400 pt page ceiling
# and well below JPEG's 65,535 px hard dimension limit.
MAX_PDF_STRIP_HEIGHT = 28_000
WEBTOON_SLICE_HEIGHT = 20_000
MAX_PDF_NORMAL_EDGE = 12_000
PDF_FALLBACK_BATCH_SIZE = 16


def _configure_pillow() -> Any:
    """Import Pillow and safely configure pixel limits for tall Webtoon strips."""
    from PIL import Image

    if Image.MAX_IMAGE_PIXELS is not None and Image.MAX_IMAGE_PIXELS < MAX_SAFE_IMAGE_PIXELS:
        Image.MAX_IMAGE_PIXELS = MAX_SAFE_IMAGE_PIXELS
    return Image


def _sanitize_xml_text(value: Any) -> str:
    if value is None:
        return ""
    return XML_INVALID_CHARS_RE.sub("", str(value)).strip()


def _normalize_tags(raw_tags: Any) -> List[str]:
    if not raw_tags:
        return []
    if isinstance(raw_tags, str):
        items = re.split(r"[,，、;；]+", raw_tags)
    elif isinstance(raw_tags, (list, tuple, set)):
        items = [str(x) for x in raw_tags]
    else:
        items = [str(raw_tags)]
    cleaned: List[str] = []
    seen = set()
    for item in items:
        tag = _sanitize_xml_text(item).lstrip("#").strip()
        if tag and tag.lower() not in seen:
            seen.add(tag.lower())
            cleaned.append(tag)
    return cleaned


def _to_optional_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass(init=False)
class ComicMetadata:
    """ComicInfo.xml v2.0 (Anansi Project / ComicRack) metadata model."""

    title: str = ""
    series: str = ""
    writer: str = ""
    genre: str = ""
    tags: List[str] = field(default_factory=list)
    summary: str = ""
    web: str = ""
    language_iso: str = "zh"
    page_count: Optional[int] = None
    number: str = ""
    volume: str = ""
    penciller: str = ""
    publisher: str = ""
    manga: str = ""
    notes: str = ""
    year: Optional[int] = None
    month: Optional[int] = None
    day: Optional[int] = None

    def __init__(
        self,
        title: str = "",
        series: str = "",
        writer: str = "",
        genre: str = "",
        tags: Optional[Union[Sequence[str], str]] = None,
        summary: str = "",
        web: str = "",
        language_iso: str = "zh",
        page_count: Optional[int] = None,
        *,
        author: str = "",
        category: str = "",
        series_name: str = "",
        source_url: str = "",
        channel_name: str = "",
        number: str = "",
        volume: str = "",
        penciller: str = "",
        publisher: str = "",
        manga: str = "",
        notes: str = "",
        year: Optional[int] = None,
        month: Optional[int] = None,
        day: Optional[int] = None,
    ) -> None:
        self.title = _sanitize_xml_text(title)
        self.series = _sanitize_xml_text(series or series_name)
        self.writer = _sanitize_xml_text(writer or author)
        self.genre = _sanitize_xml_text(genre or category)
        self.tags = _normalize_tags(tags)
        self.summary = _sanitize_xml_text(summary)
        self.web = _sanitize_xml_text(web or source_url)
        self.language_iso = _sanitize_xml_text(language_iso) or "zh"
        self.page_count = _to_optional_int(page_count)
        self.number = _sanitize_xml_text(number)
        self.volume = _sanitize_xml_text(volume)
        self.penciller = _sanitize_xml_text(penciller)
        self.publisher = _sanitize_xml_text(publisher or channel_name)
        self.manga = _sanitize_xml_text(manga)
        self.notes = _sanitize_xml_text(notes)
        self.year = _to_optional_int(year)
        self.month = _to_optional_int(month)
        self.day = _to_optional_int(day)

    @property
    def author(self) -> str:
        return self.writer

    @author.setter
    def author(self, value: str) -> None:
        self.writer = _sanitize_xml_text(value)

    @property
    def category(self) -> str:
        return self.genre

    @category.setter
    def category(self, value: str) -> None:
        self.genre = _sanitize_xml_text(value)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], *, fallback_title: str = "") -> ComicMetadata:
        return cls(
            title=str(data.get("title") or data.get("clean_title") or fallback_title or ""),
            series=str(data.get("series") or data.get("series_name") or ""),
            writer=str(data.get("writer") or data.get("author") or ""),
            genre=str(data.get("genre") or data.get("category") or ""),
            tags=data.get("tags"),
            summary=str(data.get("summary") or data.get("caption") or ""),
            web=str(data.get("web") or data.get("source_url") or data.get("url") or ""),
            language_iso=str(data.get("language_iso") or data.get("language") or "zh"),
            page_count=_to_optional_int(data.get("page_count")),
            number=str(data.get("number") or ""),
            volume=str(data.get("volume") or ""),
            penciller=str(data.get("penciller") or ""),
            publisher=str(data.get("publisher") or data.get("channel_name") or data.get("channel") or ""),
            manga=str(data.get("manga") or ""),
            notes=str(data.get("notes") or ""),
            year=_to_optional_int(data.get("year")),
            month=_to_optional_int(data.get("month")),
            day=_to_optional_int(data.get("day")),
        )


def coerce_metadata(
    metadata: Optional[Union[ComicMetadata, Mapping[str, Any]]],
    *,
    fallback_title: str = "",
) -> Optional[ComicMetadata]:
    """Normalize a ComicMetadata instance or dict into a fresh ComicMetadata copy."""
    if metadata is None:
        return None
    if isinstance(metadata, ComicMetadata):
        return ComicMetadata(
            title=metadata.title or fallback_title,
            series=metadata.series,
            writer=metadata.writer,
            genre=metadata.genre,
            tags=list(metadata.tags),
            summary=metadata.summary,
            web=metadata.web,
            language_iso=metadata.language_iso or "zh",
            page_count=metadata.page_count,
            number=metadata.number,
            volume=metadata.volume,
            penciller=metadata.penciller,
            publisher=metadata.publisher,
            manga=metadata.manga,
            notes=metadata.notes,
            year=metadata.year,
            month=metadata.month,
            day=metadata.day,
        )
    if isinstance(metadata, Mapping):
        return ComicMetadata.from_mapping(metadata, fallback_title=fallback_title)
    raise TypeError(f"Unsupported metadata type: {type(metadata).__name__}")


@dataclass
class PackageResult:
    title: str
    folder_path: Optional[Path]
    cbz_path: Optional[Path]
    pdf_path: Optional[Path]
    image_count: int
    cover_count: int
    attachment_count: int
    attachments: List[Path] = field(default_factory=list)
    corrupt_skipped: int = 0
    duplicate_skipped: int = 0
    comic_info_written: bool = False
    thumb_path: Optional[Path] = None
    video_count: int = 0
    novel_count: int = 0
    total_bytes: int = 0
    media_files: List[Path] = field(default_factory=list)
    # Locked item ID -> actual published member. Never infer missing pages from a directory position.
    image_members: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    additional_images: List[Tuple[str, str]] = field(default_factory=list)


def _extract_sort_key(path: Path) -> Tuple[int, int, str]:
    m = MSG_ID_PREFIX_RE.match(path.name)
    if m:
        return (0, int(m.group(1)), path.name.lower())
    nums = re.findall(r"\d+", path.stem)
    if nums:
        return (1, int(nums[0]), path.name.lower())
    return (2, 0, path.name.lower())


def _natural_page_sort_key(
    path: Path,
    base_dir: Optional[Path] = None,
) -> Tuple[int, Tuple[Tuple[int, Union[int, str]], ...]]:
    """Sort already-organized comic pages naturally, placing 000_cover* first."""
    low_name = path.name.lower()
    priority = 0 if low_name.startswith("000_cover") else 1
    if base_dir is not None:
        try:
            key_str = path.relative_to(base_dir).as_posix().lower()
        except ValueError:
            key_str = low_name
    else:
        key_str = low_name
    parts: List[Tuple[int, Union[int, str]]] = []
    for chunk in NATURAL_SPLIT_RE.split(key_str):
        if not chunk:
            continue
        if chunk.isdigit():
            parts.append((0, int(chunk)))
        else:
            parts.append((1, chunk))
    return (priority, tuple(parts))


def _detect_ext_from_magic(head: bytes) -> Optional[str]:
    if not head:
        return None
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
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return ".tif"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        major = head[8:12]
        if major in (b"avif", b"avis"):
            return ".avif"
        if major in (b"mif1", b"msf1") and (b"avif" in head[16:32] or b"avis" in head[16:32]):
            return ".avif"
    return None


def _read_magic_head(path: Path, nbytes: int = 32) -> bytes:
    try:
        with path.open("rb") as f:
            return f.read(nbytes)
    except OSError:
        return b""


def detect_image_format(path: Path) -> Optional[str]:
    """Detect real image file extension via magic bytes first, then Pillow."""
    head = _read_magic_head(path, 32)
    magic_ext = _detect_ext_from_magic(head)
    if magic_ext:
        return magic_ext
    try:
        Image = _configure_pillow()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(path) as im:
                fmt = (im.format or "").upper()
                if fmt in PIL_FORMAT_TO_EXT:
                    return PIL_FORMAT_TO_EXT[fmt]
    except Exception:
        pass
    return None


def _is_video_file(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTS


def _is_novel_file(path: Path) -> bool:
    return path.suffix.lower() in NOVEL_EXTS


def _is_image_file(path: Path) -> bool:
    ext = path.suffix.lower()
    if ext in VIDEO_EXTS or ext in NOVEL_EXTS or ext in ARCHIVE_EXTS:
        return False
    if ext in SUPPORTED_IMAGE_EXTS:
        return True
    return _detect_ext_from_magic(_read_magic_head(path, 32)) is not None


def _detect_image_ext(path: Path) -> str:
    real_ext = detect_image_format(path)
    if real_ext:
        return real_ext
    ext = path.suffix.lower()
    if ext == ".jpeg":
        return ".jpg"
    if ext == ".tiff":
        return ".tif"
    if ext in SUPPORTED_IMAGE_EXTS:
        return ext
    return ext or ".jpg"


def _inspect_image(path: Path) -> Tuple[bool, Optional[str], Optional[Tuple[int, int]], str]:
    """Validate an image file thoroughly and return (is_valid, ext, (w, h), reason)."""
    try:
        st = path.stat()
    except OSError as exc:
        return False, None, None, f"无法读取文件状态: {exc}"

    if not path.is_file():
        return False, None, None, "非普通文件"
    if st.st_size == 0:
        return False, None, None, "0字节空文件"

    head = _read_magic_head(path, 32)
    magic_ext = _detect_ext_from_magic(head)

    try:
        Image = _configure_pillow()
        from PIL import features
    except ImportError:
        if magic_ext:
            return True, magic_ext, None, ""
        ext = path.suffix.lower()
        if ext in SUPPORTED_IMAGE_EXTS:
            return True, ".jpg" if ext == ".jpeg" else ext, None, ""
        return False, None, None, "无法识别图片格式"

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(path) as im:
                fmt = (im.format or "").upper()
                width, height = im.size
                if width <= 0 or height <= 0:
                    return False, None, None, "图片尺寸无效"
                im.verify()

            # Re-open and decode pixel stream to catch truncated JPEGs/WebPs/PNGs
            with Image.open(path) as im_decode:
                im_decode.load()
                width, height = im_decode.size
                if not fmt:
                    fmt = (im_decode.format or "").upper()
    except Exception as exc:
        # Allow valid AVIF header if runtime Pillow build lacks libavif codec
        if magic_ext == ".avif" and not features.check("avif") and st.st_size > 64:
            return True, ".avif", None, ""
        return False, None, None, f"图片损坏或截断 ({type(exc).__name__}: {exc})"

    detected_ext = magic_ext or PIL_FORMAT_TO_EXT.get(fmt)
    if not detected_ext:
        ext = path.suffix.lower()
        if ext == ".jpeg":
            detected_ext = ".jpg"
        elif ext == ".tiff":
            detected_ext = ".tif"
        elif ext in SUPPORTED_IMAGE_EXTS:
            detected_ext = ext
        else:
            detected_ext = ".jpg"

    return True, detected_ext, (width, height), ""


class ImageChecks:
    """Reuse successful decodes within one job, including after a staging rename."""

    def __init__(self) -> None:
        self._validated: Dict[Tuple[int, int, int, int], Tuple[bool, Optional[str], Optional[Tuple[int, int]], str]] = {}

    def inspect(self, path: Path) -> Tuple[bool, Optional[str], Optional[Tuple[int, int]], str]:
        try:
            st = path.stat()
        except OSError:
            return _inspect_image(path)
        if not st.st_ino:
            return _inspect_image(path)
        key = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
        if key in self._validated:
            return self._validated[key]
        result = _inspect_image(path)
        if result[0]:
            self._validated[key] = result
        return result


def validate_image_file(path: Path) -> Tuple[bool, Optional[str], str]:
    """Validate an image file and return (is_valid, normalized_ext, error_reason)."""
    ok, ext, _size, reason = _inspect_image(path)
    return ok, ext, reason


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_sorted_files(raw_dir: Path) -> Tuple[List[Path], List[Path]]:
    """Collect downloaded files from raw_dir, sorted ascending by Telegram message ID."""
    if not raw_dir.exists():
        return [], []

    files = [
        p
        for p in raw_dir.rglob("*")
        if p.is_file() and not p.name.endswith(".tmp") and not p.name.startswith(".")
    ]
    files.sort(key=_extract_sort_key)

    images: List[Path] = []
    attachments: List[Path] = []
    for p in files:
        if _is_image_file(p):
            images.append(p)
        else:
            attachments.append(p)

    return images, attachments


def _get_image_dimensions_header(path: Path) -> Optional[Tuple[int, int]]:
    try:
        Image = _configure_pillow()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(path) as im:
                return im.size
    except Exception:
        return None


def build_comic_info_xml(
    metadata: ComicMetadata,
    image_paths: Sequence[Path],
    *,
    image_dimensions: Optional[Dict[Path, Tuple[int, int]]] = None,
) -> bytes:
    """Build clean UTF-8 Anansi Project / ComicRack v2.0 ComicInfo.xml bytes."""
    root = ET.Element(
        "ComicInfo",
        {
            "xmlns:xsd": "http://www.w3.org/2001/XMLSchema",
            "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
        },
    )

    def _add_text(tag: str, val: Optional[str]) -> None:
        cleaned = _sanitize_xml_text(val)
        if cleaned:
            el = ET.SubElement(root, tag)
            el.text = cleaned

    def _add_int(tag: str, val: Optional[int]) -> None:
        if val is not None:
            el = ET.SubElement(root, tag)
            el.text = str(int(val))

    _add_text("Title", metadata.title)
    _add_text("Series", metadata.series)
    _add_text("Number", metadata.number)
    _add_text("Volume", metadata.volume)
    _add_text("Summary", metadata.summary)
    _add_text("Notes", metadata.notes)
    _add_int("Year", metadata.year)
    _add_int("Month", metadata.month)
    _add_int("Day", metadata.day)
    _add_text("Writer", metadata.writer)
    _add_text("Penciller", metadata.penciller)
    _add_text("Publisher", metadata.publisher)
    _add_text("Genre", metadata.genre)
    if metadata.tags:
        _add_text("Tags", ", ".join(metadata.tags))
    _add_text("Web", metadata.web)

    page_count = metadata.page_count if metadata.page_count is not None else len(image_paths)
    _add_int("PageCount", page_count)
    _add_text("LanguageISO", metadata.language_iso or "zh")
    _add_text("Manga", metadata.manga)

    if image_paths:
        pages_el = ET.SubElement(root, "Pages")
        dims_map = image_dimensions or {}
        for idx, img_path in enumerate(image_paths):
            attrs: Dict[str, str] = {"Image": str(idx)}
            if img_path.name.lower().startswith("000_cover"):
                attrs["Type"] = "FrontCover"
            try:
                if img_path.exists():
                    attrs["ImageSize"] = str(img_path.stat().st_size)
            except OSError:
                pass
            dims = dims_map.get(img_path)
            if dims is None and img_path.exists():
                dims = _get_image_dimensions_header(img_path)
            if dims and dims[0] > 0 and dims[1] > 0:
                attrs["ImageWidth"] = str(dims[0])
                attrs["ImageHeight"] = str(dims[1])
            ET.SubElement(pages_el, "Page", attrs)

    if hasattr(ET, "indent"):
        ET.indent(root, space="  ")

    body = ET.tostring(root, encoding="utf-8", xml_declaration=False)
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + body + b"\n"


def parse_comic_info_xml(source: Union[Path, bytes, str]) -> Optional[ComicMetadata]:
    """Parse an existing ComicInfo.xml file or payload into ComicMetadata."""
    try:
        if isinstance(source, Path):
            raw = source.read_bytes()
        elif isinstance(source, str):
            raw = source.encode("utf-8")
        else:
            raw = source
        root = ET.fromstring(raw)
    except Exception:
        return None

    def _txt(tag: str) -> str:
        el = root.find(tag)
        return (el.text or "").strip() if el is not None and el.text else ""

    return ComicMetadata(
        title=_txt("Title"),
        series=_txt("Series"),
        writer=_txt("Writer"),
        genre=_txt("Genre"),
        tags=_normalize_tags(_txt("Tags")),
        summary=_txt("Summary"),
        web=_txt("Web"),
        language_iso=_txt("LanguageISO") or "zh",
        page_count=_to_optional_int(_txt("PageCount")),
        number=_txt("Number"),
        volume=_txt("Volume"),
        penciller=_txt("Penciller"),
        publisher=_txt("Publisher"),
        manga=_txt("Manga"),
        notes=_txt("Notes"),
        year=_to_optional_int(_txt("Year")),
        month=_to_optional_int(_txt("Month")),
        day=_to_optional_int(_txt("Day")),
    )


def _build_cbz(
    image_paths: Sequence[Path],
    cbz_path: Path,
    *,
    comic_info_xml: Optional[bytes] = None,
    base_dir: Optional[Path] = None,
) -> Path:
    """Build CBZ in a unique same-volume temporary path, verify archive integrity, then atomically replace target (T08)."""
    cbz_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cbz_path.parent / f".{cbz_path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    used_names = set()
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED, strict_timestamps=False) as zf:
            for idx, img in enumerate(image_paths, start=1):
                if base_dir is not None and img.parent != base_dir:
                    try:
                        arcname = img.relative_to(base_dir).as_posix()
                    except ValueError:
                        arcname = img.name
                else:
                    arcname = img.name
                if arcname.lower() in used_names:
                    arcname = f"{Path(arcname).stem}_{idx}{Path(arcname).suffix}"
                used_names.add(arcname.lower())
                zf.write(img, arcname=arcname, compress_type=zipfile.ZIP_STORED)
            if comic_info_xml is not None:
                zf.writestr("ComicInfo.xml", comic_info_xml, compress_type=zipfile.ZIP_DEFLATED)
        # Validate temp archive BEFORE replacing any existing valid CBZ!
        chk = verify_cbz_archive(
            tmp_path,
            expected_pages=len(image_paths),
            require_comicinfo=(comic_info_xml is not None),
        )
        if not chk["ok"]:
            raise OSError(f"临时 CBZ 校验失败（已保留旧归档）：{chk['error']}")
        os.replace(tmp_path, cbz_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return cbz_path


def _get_exif_orientation(im: Any) -> int:
    try:
        exif = im.getexif()
        if exif:
            return int(exif.get(274, 1) or 1)
    except Exception:
        pass
    return 1


def _to_opaque_pdf_image(im: Any, Image: Any) -> Any:
    """Convert any Pillow image mode into opaque RGB or grayscale L (compositing alpha on white)."""
    if im.mode in ("RGB", "L"):
        return im
    if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        if rgba is not im:
            rgba.close()
        return bg
    return im.convert("RGB")


def _normalize_for_pdf_pages(im: Any, Image: Any) -> List[Any]:
    """
    Prepare a single decoded image into 1+ PDF-safe page image(s):
    - Normal comic pages & standard tall Webtoon strips (<= 28,000 px) are kept untouched.
    - Extreme tall Webtoon strips (> 28,000 px, aspect >= 4:1) are sliced vertically at full
      resolution so text stays crisp and PDF's 14,400 pt / JPEG's 65,535 px limits are respected.
    - Colossal non-strip images (> 12,000 px edge) are downscaled proportionally.
    """
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
    w, h = im.size
    aspect = h / max(w, 1)

    if h > MAX_PDF_STRIP_HEIGHT and aspect >= 4.0:
        working = im
        if w > MAX_PDF_NORMAL_EDGE:
            scale = MAX_PDF_NORMAL_EDGE / float(w)
            working = im.resize(
                (MAX_PDF_NORMAL_EDGE, max(1, int(round(h * scale)))),
                resample=resample,
            )
            w, h = working.size
        slices: List[Any] = []
        top = 0
        while top < h:
            bottom = min(h, top + WEBTOON_SLICE_HEIGHT)
            slices.append(working.crop((0, top, w, bottom)))
            top = bottom
        if working is not im:
            working.close()
        return slices

    if max(w, h) > MAX_PDF_NORMAL_EDGE and aspect < 4.0:
        scale = MAX_PDF_NORMAL_EDGE / float(max(w, h))
        new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
        return [im.resize(new_size, resample=resample)]

    return [im]


def _can_passthrough_jpeg_to_pdf(im: Any) -> bool:
    """Check if a JPEG file can be embedded verbatim as PDF DCTDecode without re-encoding."""
    if (im.format or "").upper() != "JPEG":
        return False
    if im.mode not in ("RGB", "L"):
        return False
    if im.info.get("progressive"):
        return False
    if _get_exif_orientation(im) != 1:
        return False
    w, h = im.size
    if h > MAX_PDF_STRIP_HEIGHT:
        return False
    if max(w, h) > MAX_PDF_NORMAL_EDGE and (h / max(w, 1)) < 4.0:
        return False
    return True


def _build_pdf_with_img2pdf(
    image_paths: Sequence[Path],
    pdf_path: Path,
    *,
    metadata: Optional[ComicMetadata] = None,
    log: Optional[Callable[[str], None]] = None,
    dpi: float = 150.0,
    jpeg_quality: int = 92,
) -> Optional[Path]:
    """Fast lossless streaming PDF path using img2pdf when installed."""
    try:
        import img2pdf  # type: ignore
    except ImportError:
        return None

    Image = _configure_pillow()
    from PIL import ImageOps

    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = pdf_path.with_suffix(".pdf.tmp")
    effective_dpi = max(36.0, float(dpi))
    max_strip_px = min(MAX_PDF_STRIP_HEIGHT, int(14_000.0 * effective_dpi / 72.0))

    with tempfile.TemporaryDirectory(prefix="tg_pdf_stage_") as stage_dir:
        stage = Path(stage_dir)
        prepared_paths: List[str] = []
        stage_idx = 0

        for img_path in image_paths:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                    with Image.open(img_path) as im:
                        fmt = (im.format or "").upper()
                        w, h = im.size
                        orientation = _get_exif_orientation(im)
                        needs_resize = (h > max_strip_px) or (
                            max(w, h) > MAX_PDF_NORMAL_EDGE and (h / max(w, 1)) < 4.0
                        )
                        is_plain_img2pdf = (
                            fmt in ("JPEG", "PNG")
                            and im.mode in ("RGB", "L", "1")
                            and orientation == 1
                            and not needs_resize
                            and "transparency" not in im.info
                        )
                        if is_plain_img2pdf:
                            prepared_paths.append(str(img_path))
                            continue

                        transposed = ImageOps.exif_transpose(im)
                        opaque = _to_opaque_pdf_image(transposed, Image)
                        pages = _normalize_for_pdf_pages(opaque, Image)
                        try:
                            for page_im in pages:
                                stage_idx += 1
                                out_jpg = stage / f"p_{stage_idx:06d}.jpg"
                                page_im.save(str(out_jpg), "JPEG", quality=jpeg_quality)
                                prepared_paths.append(str(out_jpg))
                        finally:
                            for page_im in pages:
                                if page_im is not opaque and page_im is not transposed and page_im is not im:
                                    page_im.close()
                            if opaque is not transposed and opaque is not im:
                                opaque.close()
                            if transposed is not im:
                                transposed.close()
            except Exception as exc:
                if log:
                    log(f"跳过无法写入 PDF 的图片 ({img_path.name}): {exc}")

        if not prepared_paths:
            return None

        kwargs: Dict[str, Any] = {"creator": "tg-comic-dl"}
        if hasattr(img2pdf, "get_fixed_dpi_layout_fun"):
            kwargs["layout_fun"] = img2pdf.get_fixed_dpi_layout_fun((effective_dpi, effective_dpi))
        if metadata:
            if metadata.title:
                kwargs["title"] = metadata.title
            if metadata.writer:
                kwargs["author"] = metadata.writer
            if metadata.summary:
                kwargs["subject"] = metadata.summary[:300]

        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                with tmp_path.open("wb") as fp:
                    data = img2pdf.convert(prepared_paths, outputstream=fp, **kwargs)
                    if data and fp.tell() == 0:
                        fp.write(data)
            if not tmp_path.exists() or tmp_path.stat().st_size == 0:
                raise RuntimeError("img2pdf generated an empty file")
            tmp_path.replace(pdf_path)
            return pdf_path
        except Exception as exc:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            if log:
                log(f"img2pdf 打包回退至 Pillow 流式引擎: {exc}")
            return None


def _build_pdf_streaming_pillow(
    image_paths: Sequence[Path],
    pdf_path: Path,
    *,
    metadata: Optional[ComicMetadata] = None,
    log: Optional[Callable[[str], None]] = None,
    dpi: float = 150.0,
    jpeg_quality: int = 92,
) -> Optional[Path]:
    """
    O(1)-RAM streaming multi-page PDF builder using Pillow's PdfParser.
    Processes one image at a time and passes unmodified JPEGs through verbatim.
    """
    Image = _configure_pillow()
    from PIL import ImageOps, PdfParser

    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = pdf_path.with_suffix(".pdf.tmp")
    written_pages = 0

    try:
        with tmp_path.open("wb") as fp:
            pdf = PdfParser.PdfParser(f=fp, filename=str(tmp_path), mode="w+b")
            try:
                title = (metadata.title if metadata and metadata.title else pdf_path.stem)
                pdf.info["Title"] = title
                if metadata and metadata.writer:
                    pdf.info["Author"] = metadata.writer
                if metadata and metadata.summary:
                    pdf.info["Subject"] = metadata.summary[:300]
                pdf.info["Creator"] = "tg-comic-dl"
                pdf.info["CreationDate"] = time.gmtime()
                pdf.info["ModDate"] = time.gmtime()

                pdf.start_writing()
                pdf.write_header()
                pdf.write_comment("created by tg-comic-dl streaming PDF builder")

                root_ref = pdf.next_object_id(0)
                pages_ref = pdf.next_object_id(0)
                pdf.root_ref = root_ref
                pdf.pages_ref = pages_ref

                def _emit_page(jpeg_bytes: bytes, w: int, h: int, is_gray: bool) -> None:
                    nonlocal written_pages
                    img_ref = pdf.next_object_id(0)
                    contents_ref = pdf.next_object_id(0)
                    page_ref = pdf.next_object_id(0)
                    pdf.pages.append(page_ref)

                    colorspace = PdfParser.PdfName("DeviceGray" if is_gray else "DeviceRGB")
                    procset = PdfParser.PdfName("ImageB" if is_gray else "ImageC")

                    pdf.write_obj(
                        img_ref,
                        stream=jpeg_bytes,
                        Type=PdfParser.PdfName("XObject"),
                        Subtype=PdfParser.PdfName("Image"),
                        Width=w,
                        Height=h,
                        BitsPerComponent=8,
                        ColorSpace=colorspace,
                        Filter=PdfParser.PdfName("DCTDecode"),
                    )

                    w_pt = w * 72.0 / dpi
                    h_pt = h * 72.0 / dpi
                    content_stream = b"q %.4f 0 0 %.4f 0 0 cm /image Do Q\n" % (w_pt, h_pt)
                    pdf.write_obj(contents_ref, stream=content_stream)
                    pdf.write_page(
                        page_ref,
                        Resources=PdfParser.PdfDict(
                            ProcSet=[PdfParser.PdfName("PDF"), procset],
                            XObject=PdfParser.PdfDict(image=img_ref),
                        ),
                        MediaBox=[0, 0, w_pt, h_pt],
                        Contents=contents_ref,
                    )
                    written_pages += 1

                for idx, img_path in enumerate(image_paths, start=1):
                    try:
                        with warnings.catch_warnings():
                            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                            with Image.open(img_path) as im:
                                if _can_passthrough_jpeg_to_pdf(im):
                                    w, h = im.size
                                    is_gray = im.mode == "L"
                                    raw_jpeg = img_path.read_bytes()
                                    _emit_page(raw_jpeg, w, h, is_gray)
                                    continue

                                transposed = ImageOps.exif_transpose(im)
                                opaque = _to_opaque_pdf_image(transposed, Image)
                                pages = _normalize_for_pdf_pages(opaque, Image)
                                try:
                                    for page_im in pages:
                                        buf = io.BytesIO()
                                        page_im.save(buf, "JPEG", quality=jpeg_quality)
                                        _emit_page(
                                            buf.getvalue(),
                                            page_im.width,
                                            page_im.height,
                                            page_im.mode == "L",
                                        )
                                finally:
                                    for page_im in pages:
                                        if page_im is not opaque and page_im is not transposed and page_im is not im:
                                            page_im.close()
                                    if opaque is not transposed and opaque is not im:
                                        opaque.close()
                                    if transposed is not im:
                                        transposed.close()
                    except Exception as exc:
                        if log:
                            log(f"跳过无法写入 PDF 的图片 ({img_path.name}): {exc}")

                    if idx % 50 == 0:
                        gc.collect()

                if written_pages > 0:
                    pdf.write_obj(root_ref, Type=PdfParser.PdfName(b"Catalog"), Pages=pages_ref)
                    pdf.write_obj(
                        pages_ref,
                        Type=PdfParser.PdfName(b"Pages"),
                        Count=len(pdf.pages),
                        Kids=pdf.pages,
                    )
                    pdf.write_xref_and_trailer()
                    fp.flush()
            finally:
                pdf.close()

        if written_pages == 0:
            if tmp_path.exists():
                tmp_path.unlink()
            return None

        tmp_path.replace(pdf_path)
        return pdf_path
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _build_pdf_batched_pillow(
    image_paths: Sequence[Path],
    pdf_path: Path,
    *,
    metadata: Optional[ComicMetadata] = None,
    log: Optional[Callable[[str], None]] = None,
    dpi: float = 150.0,
    jpeg_quality: int = 92,
) -> Optional[Path]:
    """Secondary fallback using Pillow save_all in small RAM-bounded batches."""
    Image = _configure_pillow()
    from PIL import ImageOps

    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = pdf_path.with_suffix(".pdf.tmp")
    first_batch = True
    total_written = 0

    try:
        batch: List[Any] = []

        def _flush_batch() -> None:
            nonlocal first_batch, total_written
            if not batch:
                return
            try:
                save_kwargs: Dict[str, Any] = {
                    "resolution": dpi,
                    "quality": jpeg_quality,
                    "save_all": True,
                    "append_images": batch[1:],
                    "append": not first_batch,
                }
                if first_batch:
                    save_kwargs["title"] = metadata.title if metadata and metadata.title else pdf_path.stem
                    if metadata and metadata.writer:
                        save_kwargs["author"] = metadata.writer
                batch[0].save(str(tmp_path), "PDF", **save_kwargs)
                first_batch = False
                total_written += len(batch)
            finally:
                for im in batch:
                    try:
                        im.close()
                    except Exception:
                        pass
                batch.clear()

        for img_path in image_paths:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                    with Image.open(img_path) as im:
                        transposed = ImageOps.exif_transpose(im)
                        opaque = _to_opaque_pdf_image(transposed, Image)
                        pages = _normalize_for_pdf_pages(opaque, Image)
                        for page_im in pages:
                            # Copy into standalone image so closing `im` does not invalidate batch entry
                            batch.append(page_im.copy())
                            if page_im is not opaque and page_im is not transposed and page_im is not im:
                                page_im.close()
                        if opaque is not transposed and opaque is not im:
                            opaque.close()
                        if transposed is not im:
                            transposed.close()
            except Exception as exc:
                if log:
                    log(f"跳过无法写入 PDF 的图片 ({img_path.name}): {exc}")

            if len(batch) >= PDF_FALLBACK_BATCH_SIZE:
                _flush_batch()

        _flush_batch()

        if total_written == 0:
            if tmp_path.exists():
                tmp_path.unlink()
            return None

        tmp_path.replace(pdf_path)
        return pdf_path
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _build_pdf(
    image_paths: Sequence[Path],
    pdf_path: Path,
    log: Optional[Callable[[str], None]] = None,
    *,
    metadata: Optional[ComicMetadata] = None,
    dpi: float = 150.0,
    jpeg_quality: int = 92,
) -> Optional[Path]:
    if not image_paths:
        return None
    try:
        _configure_pillow()
    except ImportError:
        if log:
            log("警告：未安装 Pillow，已跳过 PDF 合并。")
        return None

    # 1) Fast lossless img2pdf path when installed
    res = _build_pdf_with_img2pdf(
        image_paths,
        pdf_path,
        metadata=metadata,
        log=log,
        dpi=dpi,
        jpeg_quality=jpeg_quality,
    )
    if res is not None:
        return res

    # 2) O(1)-RAM streaming Pillow PdfParser path
    try:
        return _build_pdf_streaming_pillow(
            image_paths,
            pdf_path,
            metadata=metadata,
            log=log,
            dpi=dpi,
            jpeg_quality=jpeg_quality,
        )
    except Exception as exc:
        if log:
            log(f"流式 PDF 构建回退至分批模式: {exc}")
        return _build_pdf_batched_pillow(
            image_paths,
            pdf_path,
            metadata=metadata,
            log=log,
            dpi=dpi,
            jpeg_quality=jpeg_quality,
        )


def _generate_cover_thumbnail_from_source(
    source: Union[Path, bytes, bytearray],
    thumb_path: Path,
    max_size: Tuple[int, int] = (360, 500),
    quality: int = 85,
) -> Optional[Path]:
    dst = Path(thumb_path)
    try:
        if isinstance(source, (bytes, bytearray)):
            if not source:
                return None
            handle: Any = io.BytesIO(source)
        else:
            src = Path(source)
            if not src.is_file() or src.stat().st_size == 0:
                return None
            handle = src
        Image = _configure_pillow()
        from PIL import ImageOps
    except (OSError, ImportError):
        return None

    max_w = max(16, int(max_size[0]))
    max_h = max(16, int(max_size[1]))
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst.with_name(f"{dst.name}.tmp")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(handle) as im:
                transposed = ImageOps.exif_transpose(im)
                # For extreme tall Webtoon strips, crop the top title band so the card isn't a thin sliver
                working = transposed
                w, h = working.size
                if w > 0 and h > w * 3.5:
                    crop_h = min(h, max(w, int(round(w * (max_h / float(max_w)) * 1.4))))
                    working = working.crop((0, 0, w, crop_h))

                if working.mode in ("RGBA", "LA", "PA") or (
                    working.mode == "P" and "transparency" in working.info
                ):
                    rgba = working.convert("RGBA")
                    rgb = Image.new("RGB", rgba.size, (255, 255, 255))
                    rgb.paste(rgba, mask=rgba.split()[3])
                    if rgba is not working:
                        rgba.close()
                elif working.mode == "RGB":
                    rgb = working.copy()
                else:
                    rgb = working.convert("RGB")

                try:
                    rgb.thumbnail((max_w, max_h), resample=resample)
                    rgb.save(
                        str(tmp_dst),
                        "JPEG",
                        quality=max(50, min(98, int(quality))),
                        optimize=True,
                        progressive=True,
                    )
                finally:
                    rgb.close()
                    if working is not transposed and working is not im:
                        working.close()
                    if transposed is not im:
                        transposed.close()

        tmp_dst.replace(dst)
        return dst
    except Exception:
        if tmp_dst.exists():
            try:
                tmp_dst.unlink()
            except OSError:
                pass
        return None


def generate_cover_thumbnail(
    image_path: Path,
    thumb_path: Path,
    max_size: Tuple[int, int] = (360, 500),
    quality: int = 85,
) -> Optional[Path]:
    """Generate a crisp RGB JPEG cover thumbnail, handling EXIF, alpha, and tall Webtoon strips."""
    return _generate_cover_thumbnail_from_source(
        Path(image_path),
        thumb_path,
        max_size=max_size,
        quality=quality,
    )


def generate_cover_thumbnail_bytes(
    image_bytes: bytes,
    thumb_path: Path,
    max_size: Tuple[int, int] = (360, 500),
    quality: int = 85,
) -> Optional[Path]:
    """Generate a crisp RGB JPEG cover thumbnail directly from raw image bytes (e.g., EPUB cover)."""
    return _generate_cover_thumbnail_from_source(
        image_bytes,
        thumb_path,
        max_size=max_size,
        quality=quality,
    )


def _filter_and_dedup_images(
    raw_images: Sequence[Path],
    *,
    validate_images: bool,
    dedup_images: bool,
    seen_hashes: set,
    log: Optional[Callable[[str], None]],
    role_label: str,
    image_checks: Optional[ImageChecks] = None,
) -> Tuple[List[Tuple[Path, str, Optional[Tuple[int, int]]]], int, int]:
    """Validate and optionally SHA-256 deduplicate candidate images."""
    kept: List[Tuple[Path, str, Optional[Tuple[int, int]]]] = []
    corrupt_skipped = 0
    duplicate_skipped = 0

    for src in raw_images:
        if validate_images:
            ok, ext, dims, reason = image_checks.inspect(src) if image_checks else _inspect_image(src)
            if not ok or not ext:
                corrupt_skipped += 1
                if log:
                    log(f"跳过损坏{role_label} ({src.name}): {reason}")
                continue
        else:
            ext = _detect_image_ext(src)
            dims = None

        if dedup_images:
            try:
                digest = _sha256_file(src)
            except OSError as exc:
                corrupt_skipped += 1
                if log:
                    log(f"跳过无法读取的{role_label} ({src.name}): {exc}")
                continue
            if digest in seen_hashes:
                duplicate_skipped += 1
                if log:
                    log(f"跳过重复{role_label} ({src.name}) [SHA-256 重复]")
                continue
            seen_hashes.add(digest)

        kept.append((src, ext, dims))

    return kept, corrupt_skipped, duplicate_skipped


def _resolve_unique_base(output_root: Path, title: str, post_id: int) -> str:
    safe = sanitize_filename(title, fallback=f"comic_{post_id}")
    return f"{safe} [{post_id}]" if safe == f"comic_{post_id}" else safe


def _split_non_image_media(
    non_images: Sequence[Path], *, pdf_as_novel: bool = False,
) -> Tuple[List[Path], List[Path], List[Path]]:
    """Split non-image downloaded files into `(videos, novels, other_attachments)` preserving order."""
    videos: List[Path] = []
    novels: List[Path] = []
    other_attachments: List[Path] = []
    for p in non_images:
        if _is_video_file(p):
            videos.append(p)
        elif _is_novel_file(p) or (pdf_as_novel and p.suffix.lower() == ".pdf"):
            novels.append(p)
        else:
            other_attachments.append(p)
    return videos, novels, other_attachments


def download_workspace(output_dir: Path) -> Path:
    """Keep private staging and published media on the same volume where possible."""
    root = Path(output_dir).resolve()
    # Do not create a library on failed metadata lookup or an empty discussion.
    return Path(tempfile.mkdtemp(prefix=".tg-download-", dir=str(root) if root.is_dir() else None))


def _publish_file(src: Path, dst: Path, *, temporary_source: bool) -> None:
    """Publish a complete file. Only engine-owned scratch files may share an inode."""
    if temporary_source and not src.is_symlink():
        try:
            os.link(src, dst)
            return
        except FileExistsError:
            raise
        except OSError:
            pass  # FAT/exFAT, network drives and cross-volume exports
    with tempfile.NamedTemporaryFile(dir=dst.parent, prefix=".copy-", suffix=".tmp", delete=False) as tmp:
        stage = Path(tmp.name)
    try:
        shutil.copy2(src, stage)
        stage.replace(dst)
    finally:
        stage.unlink(missing_ok=True)


def _save_media_files(
    sources: Sequence[Path],
    dest_dir: Path,
    *,
    fallback_stem: str = "media",
    preserve_order_prefix: bool = True,
    temporary_source: bool = False,
) -> List[Path]:
    """Copy videos/novels/attachments with clean Windows-safe names while preserving message-ID order."""
    if not sources:
        return []

    dest_dir.mkdir(parents=True, exist_ok=True)
    prepared: List[Tuple[Path, str, str]] = []
    for src in sources:
        stripped = MSG_ID_PREFIX_RE.sub("", src.name) or src.name
        ext = src.suffix.lower()
        clean_stem = sanitize_filename(Path(stripped).stem, fallback=fallback_stem, max_len=120)
        prepared.append((src, clean_stem, ext))

    add_index_prefix = False
    if preserve_order_prefix and len(prepared) > 1:
        lower_stems = [stem.lower() for _, stem, _ in prepared]
        all_unique = len(set(lower_stems)) == len(lower_stems)
        all_numbered = all(_EXPLICIT_NUM_RE.search(stem) is not None for _, stem, _ in prepared)
        add_index_prefix = not (all_unique and all_numbered)

    pad = max(2, len(str(len(prepared))))
    saved: List[Path] = []
    for idx, (src, clean_stem, ext) in enumerate(prepared, start=1):
        base_stem = f"{idx:0{pad}d}_{clean_stem}" if add_index_prefix else clean_stem
        dst = dest_dir / f"{base_stem}{ext}"
        counter = 1
        while dst.exists():
            dst = dest_dir / f"{base_stem}_{counter}{ext}"
            counter += 1
        _publish_file(src, dst, temporary_source=temporary_source)
        saved.append(dst)
    return saved


def _compute_package_bytes(
    folder_path: Optional[Path],
    cbz_path: Optional[Path],
    pdf_path: Optional[Path],
) -> int:
    total = 0
    seen = set()
    if folder_path and folder_path.is_dir():
        for p in folder_path.rglob("*"):
            if p.is_file():
                try:
                    key = str(p.resolve()).lower()
                    if key not in seen:
                        seen.add(key)
                        total += p.stat().st_size
                except OSError:
                    pass
    for single in (cbz_path, pdf_path):
        if single and single.is_file():
            try:
                key = str(single.resolve()).lower()
                if key not in seen:
                    seen.add(key)
                    total += single.stat().st_size
            except OSError:
                pass
    return total


def organize_and_package(
    *,
    output_root: Path,
    title: str,
    post_id: int,
    comment_raw_dir: Path,
    cover_raw_dir: Optional[Path] = None,
    make_cbz: bool = True,
    make_pdf: bool = False,
    keep_folder: bool = True,
    log: Optional[Callable[[str], None]] = None,
    metadata: Optional[Union[ComicMetadata, Mapping[str, Any]]] = None,
    dedup_images: bool = False,
    include_comic_info: Optional[bool] = None,
    validate_images: bool = True,
    thumb_path: Optional[Path] = None,
    image_checks: Optional[ImageChecks] = None,
    require_payload: bool = False,
    temporary_source: bool = False,
    pdf_as_novel: bool = False,
    image_slots: Optional[Dict[Path, Tuple[str, int]]] = None,
    expected_images: int = 0,
) -> PackageResult:
    """Sort, verify, rename, and package downloaded comics, videos, novels, and attachments."""
    output_root = Path(output_root)
    comment_raw_dir = Path(comment_raw_dir)
    cover_raw_dir = Path(cover_raw_dir) if cover_raw_dir is not None else None

    output_root.mkdir(parents=True, exist_ok=True)
    base_name = _resolve_unique_base(output_root, title, post_id)
    # Reserve a fresh directory, even for archive-only jobs and repeated retries.
    # The failure cleanup must never operate on a pre-existing destination.
    suffix = 0
    while True:
        name = base_name if not suffix else f"{base_name}_{post_id}"
        if suffix > 1:
            name += f"_{suffix}"
        target_dir = output_root / name
        suffix += 1
        if any((output_root / (name + ext)).exists() for ext in (".cbz", ".pdf", ".cbz.tmp", ".pdf.tmp")):
            continue
        try:
            target_dir.mkdir()
        except FileExistsError:
            continue
        base_name = name
        break

    raw_cover_images: List[Path] = []
    cover_media: List[Path] = []
    if cover_raw_dir and cover_raw_dir.exists():
        raw_cover_images, raw_cover_other = collect_sorted_files(cover_raw_dir)
        cover_media = [
            p
            for p in raw_cover_other
            if _is_video_file(p) or _is_novel_file(p) or p.suffix.lower() in ARCHIVE_EXTS
        ]

    raw_page_images, comment_non_images = collect_sorted_files(comment_raw_dir)

    # Combine non-image payloads (preserving message-ID sort order and avoiding duplicate source paths)
    seen_non_img = set()
    all_non_images: List[Path] = []
    for p in [*cover_media, *comment_non_images]:
        try:
            key = str(p.resolve()).lower()
        except OSError:
            key = str(p).lower()
        if key not in seen_non_img:
            seen_non_img.add(key)
            all_non_images.append(p)
    all_non_images.sort(key=_extract_sort_key)

    raw_videos, raw_novels, raw_other_attachments = _split_non_image_media(all_non_images, pdf_as_novel=pdf_as_novel)

    if image_slots:
        # Names in a transport batch are message IDs or relative sequence numbers.
        # Only the original selection determines page order, including after a retry.
        raw_page_images.sort(key=lambda p: image_slots.get(p, ("", expected_images + 1))[1])
        raw_cover_images.sort(key=lambda p: image_slots.get(p, ("", expected_images + 1))[1])
    seen_hashes: set = set()
    valid_covers, cover_corrupt, cover_dups = _filter_and_dedup_images(
        raw_cover_images,
        validate_images=validate_images,
        dedup_images=dedup_images,
        seen_hashes=seen_hashes,
        log=log,
        role_label="封面图",
    )
    valid_pages, page_corrupt, page_dups = _filter_and_dedup_images(
        raw_page_images,
        validate_images=validate_images,
        dedup_images=dedup_images,
        seen_hashes=seen_hashes,
        log=log,
        role_label="漫画页",
        image_checks=image_checks,
    )
    # Disabling deduplication must not turn repeated previews into a comic.
    if valid_covers and valid_pages and not dedup_images and require_payload:
        cover_hashes = {_sha256_file(p) for p, _, _ in valid_covers}
        if all(_sha256_file(p) in cover_hashes for p, _, _ in valid_pages):
            valid_pages = []
    corrupt_skipped = cover_corrupt + page_corrupt
    duplicate_skipped = cover_dups + page_dups

    if log and (corrupt_skipped or duplicate_skipped):
        parts: List[str] = []
        if corrupt_skipped:
            parts.append(f"跳过损坏图 {corrupt_skipped} 张")
        if duplicate_skipped:
            parts.append(f"去重重复图 {duplicate_skipped} 张")
        log("图片校验汇总：" + "，".join(parts))

    final_images: List[Path] = []
    image_dimensions: Dict[Path, Tuple[int, int]] = {}

    published = {}

    additional_images: List[Tuple[str, str]] = []

    def record_image(source: Path, target: Path) -> None:
        if image_slots and source in image_slots:
            iid, _ = image_slots[source]
            published[iid] = {"name": target.name, "size": target.stat().st_size, "sha256": _sha256_file(target)}
        elif expected_images:
            additional_images.append((target.name, _sha256_file(target)))

    # Copy validated cover images first: 000_cover.jpg (or 000_cover_01.jpg)
    for idx, (src, ext, dims) in enumerate(valid_covers, start=1):
        if len(valid_covers) == 1:
            dst_name = f"000_cover{ext}"
        else:
            dst_name = f"000_cover_{idx:02d}{ext}"
        dst = target_dir / dst_name
        _publish_file(src, dst, temporary_source=temporary_source)
        final_images.append(dst)
        record_image(src, dst)
        if dims:
            image_dimensions[dst] = dims

    # Copy validated sorted comment comic pages: 001.jpg, 002.jpg, ...
    max_slot = max((slot for _, slot in (image_slots or {}).values()), default=0)
    pad = max(3, len(str(max(1, len(valid_pages), max_slot))))
    for idx, (src, ext, dims) in enumerate(valid_pages, start=1):
        slot = image_slots[src][1] if image_slots and src in image_slots else max_slot + idx
        dst = target_dir / f"{slot:0{pad}d}{ext}"
        _publish_file(src, dst, temporary_source=temporary_source)
        final_images.append(dst)
        record_image(src, dst)
        if dims:
            image_dimensions[dst] = dims

    has_comic_pages = len(valid_pages) > 0
    is_media_only = (not has_comic_pages) and bool(raw_videos or raw_novels)

    # Save videos, novels, and archive attachments cleanly:
    # - Video/novel-only download (0 comic pages, optional cover): place directly inside target_dir
    # - Mixed download (comic pages + videos/novels): place in target_dir/视频/ and target_dir/小说/
    saved_videos: List[Path] = []
    saved_novels: List[Path] = []
    saved_attachments: List[Path] = []

    if raw_videos:
        video_dir = target_dir if is_media_only else (target_dir / "视频")
        saved_videos = _save_media_files(raw_videos, video_dir, fallback_stem="video", temporary_source=temporary_source)
        if log:
            log(f"已整理视频文件 {len(saved_videos)} 个")

    if raw_novels:
        novel_dir = target_dir if is_media_only else (target_dir / "小说")
        saved_novels = _save_media_files(raw_novels, novel_dir, fallback_stem="novel", temporary_source=temporary_source)
        if log:
            log(f"已整理小说文件 {len(saved_novels)} 个")

    if raw_other_attachments:
        attach_dir = (target_dir / "附件") if (final_images or saved_videos or saved_novels) else target_dir
        saved_attachments = _save_media_files(
            raw_other_attachments,
            attach_dir,
            fallback_stem="attachment",
            preserve_order_prefix=False,
            temporary_source=temporary_source,
        )

    # Determine whether to generate ComicInfo.xml & CBZ/PDF (skip for video/novel-only downloads!)
    should_package_comic = has_comic_pages
    should_write_comic_info = (metadata is not None) if include_comic_info is None else bool(include_comic_info)
    resolved_meta: Optional[ComicMetadata] = None
    comic_info_bytes: Optional[bytes] = None
    comic_info_written = False

    if should_package_comic and should_write_comic_info:
        resolved_meta = coerce_metadata(metadata, fallback_title=base_name) or ComicMetadata(title=base_name)
        if not resolved_meta.title:
            resolved_meta.title = base_name
        resolved_meta.page_count = len(final_images)
        comic_info_bytes = build_comic_info_xml(
            resolved_meta,
            final_images,
            image_dimensions=image_dimensions,
        )
        if keep_folder:
            (target_dir / "ComicInfo.xml").write_bytes(comic_info_bytes)
            comic_info_written = True
    elif metadata is not None:
        resolved_meta = coerce_metadata(metadata, fallback_title=base_name)

    cbz_path: Optional[Path] = None
    pdf_path: Optional[Path] = None

    if should_package_comic and make_cbz:
        if log:
            log(f"正在打包 CBZ 漫画包 ({len(final_images)} 页)...")
        cbz_path = _build_cbz(
            final_images,
            output_root / f"{base_name}.cbz",
            comic_info_xml=comic_info_bytes,
        )
        if comic_info_bytes is not None:
            comic_info_written = True
        if log:
            log(f"已生成 CBZ：{cbz_path.name}")

    if should_package_comic and make_pdf:
        if log:
            log(f"正在合并 PDF ({len(final_images)} 页)...")
        pdf_meta = resolved_meta or ComicMetadata(title=base_name, page_count=len(final_images))
        pdf_path = _build_pdf(
            final_images,
            output_root / f"{base_name}.pdf",
            log=log,
            metadata=pdf_meta,
        )
        if pdf_path and log:
            log(f"已生成 PDF：{pdf_path.name}")

    generated_thumb: Optional[Path] = None
    if thumb_path is not None:
        if final_images:
            generated_thumb = generate_cover_thumbnail(final_images[0], Path(thumb_path))
        elif saved_novels:
            for nov_path in saved_novels:
                if nov_path.suffix.lower() != ".epub":
                    continue
                try:
                    from .epub_reader import extract_epub_cover_bytes

                    cover_info = extract_epub_cover_bytes(nov_path)
                    if cover_info:
                        generated_thumb = generate_cover_thumbnail_bytes(cover_info[0], Path(thumb_path))
                        if generated_thumb is not None:
                            break
                except Exception:
                    pass

    has_non_image_payload = bool(saved_videos or saved_novels or saved_attachments)
    final_folder: Optional[Path] = target_dir
    if not keep_folder and not has_non_image_payload and (cbz_path or pdf_path) and len(published) >= expected_images:
        shutil.rmtree(target_dir, ignore_errors=True)
        final_folder = None

    media_files: List[Path] = [*saved_videos, *saved_novels, *saved_attachments]
    total_bytes = _compute_package_bytes(final_folder, cbz_path, pdf_path)

    return PackageResult(
        title=base_name,
        folder_path=final_folder,
        cbz_path=cbz_path,
        pdf_path=pdf_path,
        image_count=len(valid_pages),
        cover_count=len(valid_covers),
        attachment_count=len(saved_attachments),
        attachments=saved_attachments,
        corrupt_skipped=corrupt_skipped,
        duplicate_skipped=duplicate_skipped,
        comic_info_written=comic_info_written,
        thumb_path=generated_thumb,
        video_count=len(saved_videos),
        novel_count=len(saved_novels),
        total_bytes=total_bytes,
        media_files=media_files,
        image_members=published,
        additional_images=additional_images,
    )


def repackage_folder(
    folder_path: Path,
    *,
    make_cbz: bool = False,
    make_pdf: bool = False,
    metadata: Optional[Union[ComicMetadata, Mapping[str, Any]]] = None,
    output_dir: Optional[Path] = None,
    output_name: Optional[str] = None,
    include_comic_info: bool = True,
    validate_images: bool = True,
    log: Optional[Callable[[str], None]] = None,
) -> PackageResult:
    """
    On-demand export of an already-downloaded comic folder into CBZ (with ComicInfo.xml) and/or PDF.
    Never modifies or deletes the source folder's files.
    """
    src_dir = Path(folder_path)
    if not src_dir.exists():
        raise FileNotFoundError(f"漫画目录不存在: {src_dir}")
    if not src_dir.is_dir():
        raise NotADirectoryError(f"路径不是目录: {src_dir}")

    dest_dir = Path(output_dir) if output_dir is not None else src_dir.parent
    dest_dir.mkdir(parents=True, exist_ok=True)
    base_name = sanitize_filename(output_name or src_dir.name, fallback="comic")
    for ext in (".cbz", ".pdf", ".cbz.tmp", ".pdf.tmp"):
        if not (dest_dir / (base_name + ext)).resolve().is_relative_to(dest_dir.resolve()):
            raise PermissionError("打包路径超出目标目录")

    # Prefer direct image files in folder_path so attachments/subfolders are not mixed in
    direct_files = [
        p
        for p in src_dir.iterdir()
        if p.is_file()
        and not p.name.startswith(".")
        and not p.name.endswith(".tmp")
        and p.name.lower() != "comicinfo.xml"
    ]
    source_root = src_dir.resolve()
    direct_files = [p for p in direct_files if p.resolve().is_relative_to(source_root)]
    candidate_images = [p for p in direct_files if _is_image_file(p)]

    if not candidate_images:
        # Fallback for nested single-folder layouts (excluding media/attachment and hidden directories)
        candidate_images = [
            p
            for p in src_dir.rglob("*")
            if p.is_file() and p.resolve().is_relative_to(source_root)
            and not p.name.startswith(".")
            and not p.name.endswith(".tmp")
            and p.name.lower() != "comicinfo.xml"
            and not any(part.lower() in _MEDIA_SUBDIR_NAMES for part in p.relative_to(src_dir).parts[:-1])
            and not any(part.startswith(".") for part in p.relative_to(src_dir).parts)
            and _is_image_file(p)
        ]

    candidate_images.sort(key=lambda p: _natural_page_sort_key(p, base_dir=src_dir))

    valid_images: List[Path] = []
    image_dimensions: Dict[Path, Tuple[int, int]] = {}
    corrupt_skipped = 0

    for img_path in candidate_images:
        if validate_images:
            ok, _ext, dims, reason = _inspect_image(img_path)
            if not ok:
                corrupt_skipped += 1
                if log:
                    log(f"跳过损坏图片 ({img_path.name}): {reason}")
                continue
            if dims:
                image_dimensions[img_path] = dims
        valid_images.append(img_path)

    cover_count = sum(1 for p in valid_images if p.name.lower().startswith("000_cover"))
    page_count_only = len(valid_images) - cover_count

    # Detect existing videos, novels, and attachments in src_dir and media subdirs
    videos: List[Path] = []
    novels: List[Path] = []
    attachments: List[Path] = []
    for p in sorted(direct_files, key=lambda x: _natural_page_sort_key(x, base_dir=src_dir)):
        if _is_video_file(p):
            videos.append(p)
        elif _is_novel_file(p):
            novels.append(p)
        elif p.suffix.lower() in ARCHIVE_EXTS:
            attachments.append(p)

    for sub in sorted(src_dir.iterdir(), key=lambda x: x.name.lower()):
        if (not sub.is_dir() or sub.name.lower() not in _MEDIA_SUBDIR_NAMES
                or not sub.resolve().is_relative_to(source_root)):
            continue
        for f in sorted(sub.rglob("*"), key=lambda x: _natural_page_sort_key(x, base_dir=src_dir)):
            if (not f.is_file() or f.name.startswith(".") or f.name.endswith(".tmp")
                    or not f.resolve().is_relative_to(source_root)):
                continue
            if _is_video_file(f):
                videos.append(f)
            elif _is_novel_file(f):
                novels.append(f)
            else:
                attachments.append(f)

    # Resolve metadata: explicit arg > existing ComicInfo.xml in folder > folder name fallback
    resolved_meta = coerce_metadata(metadata, fallback_title=base_name)
    if resolved_meta is None:
        existing_xml = src_dir / "ComicInfo.xml"
        if existing_xml.is_file() and existing_xml.resolve().is_relative_to(source_root):
            resolved_meta = parse_comic_info_xml(existing_xml)
    if resolved_meta is None:
        resolved_meta = ComicMetadata(title=base_name)
    if not resolved_meta.title:
        resolved_meta.title = base_name
    resolved_meta.page_count = len(valid_images)

    comic_info_bytes: Optional[bytes] = None
    if include_comic_info and valid_images:
        comic_info_bytes = build_comic_info_xml(
            resolved_meta,
            valid_images,
            image_dimensions=image_dimensions,
        )

    cbz_path: Optional[Path] = None
    pdf_path: Optional[Path] = None
    comic_info_written = False

    if make_cbz and valid_images:
        if log:
            log(f"正在重新打包 CBZ ({len(valid_images)} 页)...")
        cbz_path = _build_cbz(
            valid_images,
            dest_dir / f"{base_name}.cbz",
            comic_info_xml=comic_info_bytes,
            base_dir=src_dir,
        )
        comic_info_written = comic_info_bytes is not None
        if log:
            log(f"已生成 CBZ：{cbz_path.name}")

    if make_pdf and valid_images:
        if log:
            log(f"正在重新合并 PDF ({len(valid_images)} 页)...")
        pdf_path = _build_pdf(
            valid_images,
            dest_dir / f"{base_name}.pdf",
            log=log,
            metadata=resolved_meta,
        )
        if pdf_path and log:
            log(f"已生成 PDF：{pdf_path.name}")

    media_files = [*videos, *novels, *attachments]
    total_bytes = _compute_package_bytes(src_dir, cbz_path, pdf_path)

    return PackageResult(
        title=base_name,
        folder_path=src_dir,
        cbz_path=cbz_path,
        pdf_path=pdf_path,
        image_count=page_count_only,
        cover_count=cover_count,
        attachment_count=len(attachments),
        attachments=attachments,
        corrupt_skipped=corrupt_skipped,
        duplicate_skipped=0,
        comic_info_written=comic_info_written,
        video_count=len(videos),
        novel_count=len(novels),
        total_bytes=total_bytes,
        media_files=media_files,
    )


def verify_cbz_archive(
    cbz_path: Path,
    *,
    expected_pages: Optional[int] = None,
    require_comicinfo: bool = True,
    expected_members: Optional[Sequence[Tuple[str, str]]] = None,
) -> Dict[str, Any]:
    """Verify a CBZ archive by opening it, checking CRC, member order, page count, and ComicInfo.xml."""
    p = Path(cbz_path)
    if not p.is_file() or p.stat().st_size <= 0:
        return {"ok": False, "error": "CBZ 文件不存在或为空", "page_count": 0, "has_comicinfo": False, "members": []}
    try:
        with zipfile.ZipFile(p, "r") as zf:
            # Reading expected images below already checks their CRCs. Include every other member too.
            bad = zf.testzip() if expected_members is None else None
            if bad is not None:
                return {"ok": False, "error": f"CBZ 成员校验失败：{bad}", "page_count": 0, "has_comicinfo": False, "members": []}
            names = zf.namelist()
            # Reject zip-slip traversal or absolute archive entries (T21)
            for member_name in names:
                norm_m = str(member_name or "").replace("\\", "/")
                if "\x00" in norm_m or norm_m.startswith("/") or re.match(r"^[A-Za-z]:", norm_m) or ".." in norm_m.split("/"):
                    return {
                        "ok": False,
                        "error": f"安全拦截：CBZ 包含危险路径成员（{member_name}）",
                        "page_count": 0,
                        "has_comicinfo": False,
                        "members": [],
                    }
            image_members = [n for n in names if Path(n).suffix.lower() in SUPPORTED_IMAGE_EXTS]
            if expected_members is not None:
                for entry in zf.infolist():
                    if Path(entry.filename).suffix.lower() not in SUPPORTED_IMAGE_EXTS and entry.filename != "ComicInfo.xml":
                        with zf.open(entry) as other:
                            while other.read(1024 * 1024):
                                pass
                if image_members != [name for name, _ in expected_members] or len(set(image_members)) != len(image_members):
                    return {"ok": False, "page_count": len(image_members), "error": "CBZ 页位与锁定清单不一致"}
                for name, expected in expected_members:
                    digest = hashlib.sha256()
                    with zf.open(name) as member:
                        for chunk in iter(lambda: member.read(1024 * 1024), b""):
                            digest.update(chunk)
                    if digest.hexdigest() != expected:
                        return {"ok": False, "page_count": len(image_members), "error": f"CBZ 图片校验失败：{name}"}
            has_ci = "ComicInfo.xml" in names
            ci_valid = False
            ci_page_count: Optional[int] = None
            cover_marked = False
            if has_ci:
                try:
                    raw_xml = zf.read("ComicInfo.xml")
                    meta = parse_comic_info_xml(raw_xml)
                    ci_valid = meta is not None
                    if meta is not None:
                        ci_page_count = meta.page_count
                    cover_marked = b'Type="FrontCover"' in raw_xml or b"Type='FrontCover'" in raw_xml
                except Exception:
                    ci_valid = False
            if not image_members:
                return {"ok": False, "error": "CBZ 中无有效图片页", "page_count": 0, "has_comicinfo": has_ci, "members": []}
            # Check natural page order of image members
            natural_sorted = sorted(image_members, key=lambda n: _natural_page_sort_key(Path(n)))
            natural_order_ok = (image_members == natural_sorted)
            if require_comicinfo and not ci_valid:
                return {"ok": False, "error": "ComicInfo.xml 缺失或格式无效", "page_count": len(image_members), "has_comicinfo": has_ci, "members": image_members}
            if require_comicinfo and ci_page_count is not None and ci_page_count != len(image_members):
                return {
                    "ok": False,
                    "error": f"ComicInfo.xml PageCount ({ci_page_count}) 与实际图片页数 ({len(image_members)}) 不一致",
                    "page_count": len(image_members),
                    "has_comicinfo": ci_valid,
                    "members": image_members,
                }
            if expected_pages is not None and len(image_members) < int(expected_pages):
                return {
                    "ok": False,
                    "error": f"CBZ 页数不足（仅 {len(image_members)}/{expected_pages} 页）",
                    "page_count": len(image_members),
                    "has_comicinfo": ci_valid,
                    "members": image_members,
                }
            return {
                "ok": True,
                "error": "",
                "page_count": len(image_members),
                "comicinfo_page_count": ci_page_count,
                "has_comicinfo": ci_valid,
                "cover_marked": cover_marked,
                "natural_order_ok": natural_order_ok,
                "members": image_members,
                "size_bytes": p.stat().st_size,
            }
    except Exception as exc:
        return {"ok": False, "error": f"CBZ 打开失败：{exc}", "page_count": 0, "has_comicinfo": False, "members": []}


def verify_pdf_file(pdf_path: Path) -> Dict[str, Any]:
    """Verify PDF header, non-zero size, and EOF marker before publishing."""
    p = Path(pdf_path)
    if not p.is_file():
        return {"ok": False, "error": "PDF 文件不存在", "size_bytes": 0}
    size = p.stat().st_size
    if size < 32:
        return {"ok": False, "error": "PDF 文件过小或为空", "size_bytes": size}
    try:
        with p.open("rb") as fh:
            head = fh.read(5)
            fh.seek(max(0, size - 1024))
            tail = fh.read(1024)
        if head != b"%PDF-":
            return {"ok": False, "error": "PDF 文件头无效", "size_bytes": size}
        if b"%%EOF" not in tail:
            return {"ok": False, "error": "PDF 结尾截断（缺少 %%EOF）", "size_bytes": size}
        return {"ok": True, "error": "", "size_bytes": size}
    except OSError as exc:
        return {"ok": False, "error": f"PDF 读取异常：{exc}", "size_bytes": size}


def rebuild_pdf_from_verified_cbz(
    cbz_path: Path,
    pdf_out: Path,
    *,
    metadata: Optional[ComicMetadata] = None,
    log: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Rebuild ONLY the PDF from an already-verified CBZ (e.g. after raw folder deletion) without touching existing valid archives."""
    cbz_check = verify_cbz_archive(cbz_path, require_comicinfo=False)
    if not cbz_check["ok"]:
        return {"ok": False, "error": f"无法从 CBZ 生成 PDF：{cbz_check['error']}", "pdf_path": None}

    pdf_target = Path(pdf_out)
    pdf_target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="tg_pdf_rebuild_") as tmp:
        tmp_dir = Path(tmp)
        extracted: List[Path] = []
        parsed_meta = metadata
        with zipfile.ZipFile(cbz_path, "r") as zf:
            if parsed_meta is None and "ComicInfo.xml" in zf.namelist():
                try:
                    parsed_meta = parse_comic_info_xml(zf.read("ComicInfo.xml"))
                except Exception:
                    parsed_meta = None
            members = sorted(cbz_check["members"], key=lambda n: _natural_page_sort_key(Path(n)))
            for idx, mname in enumerate(members, 1):
                ext = Path(mname).suffix.lower() or ".jpg"
                out_img = tmp_dir / f"{idx:05d}{ext}"
                out_img.write_bytes(zf.read(mname))
                extracted.append(out_img)
        if not extracted:
            return {"ok": False, "error": "CBZ 中未提取到有效图片", "pdf_path": None}

        tmp_pdf = pdf_target.parent / f".{pdf_target.name}.{os.getpid()}.{int(time.time() * 1000)}.tmp"
        try:
            built = _build_pdf(extracted, tmp_pdf, log=log, metadata=parsed_meta)
            if not built or not tmp_pdf.is_file():
                raise RuntimeError("PDF 构建未输出文件")
            chk = verify_pdf_file(tmp_pdf)
            if not chk["ok"]:
                raise RuntimeError(chk["error"])
            os.replace(tmp_pdf, pdf_target)
            return {"ok": True, "error": "", "pdf_path": str(pdf_target), "size_bytes": chk["size_bytes"], "page_count": len(extracted)}
        except Exception as exc:
            if tmp_pdf.exists():
                try:
                    tmp_pdf.unlink()
                except OSError:
                    pass
            return {"ok": False, "error": f"PDF 生成失败（原 CBZ 与旧文件保持完好）：{exc}", "pdf_path": None}
