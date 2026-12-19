from __future__ import annotations

import io
import json
import os
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image

from src import epub_reader
from src.epub_reader import (
    extract_epub_cover_bytes,
    list_epub_chapters,
    parse_epub_metadata,
    read_epub_chapter_text,
)
from src.library import ComicLibrary
from src.packager import organize_and_package
from src.shortcut import (
    DEFAULT_SHORTCUT_DESCRIPTION,
    DEFAULT_SHORTCUT_NAME,
    create_start_menu_shortcut,
    generate_app_icon,
    inspect_shortcut,
    main as shortcut_main,
)


def _png_bytes(size: tuple[int, int] = (320, 480), color: tuple[int, int, int] = (220, 75, 110)) -> bytes:
    buf = io.BytesIO()
    im = Image.new("RGB", size, color)
    try:
        im.save(buf, format="PNG")
    finally:
        im.close()
    return buf.getvalue()


def _jpg_bytes(size: tuple[int, int] = (300, 420), color: tuple[int, int, int] = (50, 140, 210)) -> bytes:
    buf = io.BytesIO()
    im = Image.new("RGB", size, color)
    try:
        im.save(buf, format="JPEG", quality=90)
    finally:
        im.close()
    return buf.getvalue()


def _make_synthetic_epub(
    epub_path: Path,
    *,
    title: str = "诡秘之主",
    author: str = "爱潜水的乌贼",
    language: str = "zh-CN",
    description: str = "蒸汽与机械的浪潮中，谁能触及非凡？",
    cover_mode: str = "meta",  # "meta" | "epub3" | "xhtml_wrapper" | "filename_only" | "none"
    toc_mode: str = "ncx",     # "ncx" | "nav" | "none"
    chapters: list[tuple[str, str]] | None = None,
) -> Path:
    """Create a standards-compliant synthetic EPUB inside `epub_path`."""
    epub_path.parent.mkdir(parents=True, exist_ok=True)
    ch_list = chapters or [
        (
            "第一章 绯红",
            "<h1>第一章 绯红</h1>"
            "<p>痛！太痛了！&ldquo;头好痛……&rdquo;</p>"
            "<p>&nbsp;</p>"
            "<div>克莱恩猛地坐起身来，窗外是一轮绯红之月。</div>"
            "<p>书桌上的笔记静静摊开。<br/>墨迹未干。</p>",
        ),
        (
            "第二章 情况",
            "<h1>第二章 情况</h1>"
            "<p>他走到穿衣镜前，打量着镜中瘦削的青年。</p>"
            "<p>贝克兰德的雾气在记忆深处翻涌。</p>",
        ),
        (
            "第三章 梅丽莎",
            "<h1>第三章 梅丽莎</h1>"
            "<p>清晨的面包香气从厨房飘了过来。</p>"
            "<p>妹妹梅丽莎已经背起书包准备出门。</p>",
        ),
    ]

    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        "<rootfiles>"
        '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
        "</rootfiles>"
        "</container>"
    )

    manifest_lines: list[str] = []
    spine_lines: list[str] = []
    meta_extra = ""
    spine_attr = ""

    if toc_mode == "ncx":
        manifest_lines.append('<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>')
        spine_attr = ' toc="ncx"'
    elif toc_mode == "nav":
        manifest_lines.append(
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        )

    cover_bytes: bytes | None = None
    cover_entry_name = "OEBPS/images/cover.png"
    cover_mime = "image/png"
    if cover_mode == "meta":
        cover_bytes = _png_bytes()
        meta_extra = '<meta name="cover" content="cover-img"/>'
        manifest_lines.append('<item id="cover-img" href="images/cover.png" media-type="image/png"/>')
    elif cover_mode == "epub3":
        cover_bytes = _jpg_bytes()
        cover_entry_name = "OEBPS/images/book_front.jpg"
        cover_mime = "image/jpeg"
        manifest_lines.append(
            '<item id="front" href="images/book_front.jpg" media-type="image/jpeg" properties="cover-image"/>'
        )
    elif cover_mode == "xhtml_wrapper":
        cover_bytes = _png_bytes(color=(30, 190, 140))
        meta_extra = '<meta name="cover" content="cover-page"/>'
        manifest_lines.append('<item id="cover-page" href="text/cover.xhtml" media-type="application/xhtml+xml"/>')
        manifest_lines.append('<item id="hero-art" href="images/art.png" media-type="image/png"/>')
        cover_entry_name = "OEBPS/images/art.png"
    elif cover_mode == "filename_only":
        cover_bytes = _png_bytes(color=(180, 120, 40))
        manifest_lines.append('<item id="img01" href="images/cover.png" media-type="image/png"/>')

    for idx in range(len(ch_list)):
        item_id = f"ch{idx + 1}"
        manifest_lines.append(
            f'<item id="{item_id}" href="text/ch{idx + 1}.xhtml" media-type="application/xhtml+xml"/>'
        )
        spine_lines.append(f'<itemref idref="{item_id}"/>')

    opf_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>{title}</dc:title>"
        f"<dc:creator>{author}</dc:creator>"
        f"<dc:language>{language}</dc:language>"
        f"<dc:description>{description}</dc:description>"
        f"{meta_extra}"
        "</metadata>"
        "<manifest>"
        + "".join(manifest_lines)
        + "</manifest>"
        f"<spine{spine_attr}>"
        + "".join(spine_lines)
        + "</spine>"
        "</package>"
    )

    with zipfile.ZipFile(epub_path, "w") as zf:
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", opf_xml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)

        if cover_bytes is not None:
            zf.writestr(cover_entry_name, cover_bytes, compress_type=zipfile.ZIP_STORED)
        if cover_mode == "xhtml_wrapper":
            cover_xhtml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
                '<img src="../images/art.png" alt="Cover"/>'
                "</body></html>"
            )
            zf.writestr("OEBPS/text/cover.xhtml", cover_xhtml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)

        if toc_mode == "ncx":
            nav_points = []
            for idx, (ch_title, _body) in enumerate(ch_list, start=1):
                nav_points.append(
                    f'<navPoint id="np{idx}" playOrder="{idx}">'
                    f"<navLabel><text>{ch_title}</text></navLabel>"
                    f'<content src="text/ch{idx}.xhtml"/>'
                    "</navPoint>"
                )
            ncx_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
                "<navMap>" + "".join(nav_points) + "</navMap>"
                "</ncx>"
            )
            zf.writestr("OEBPS/toc.ncx", ncx_xml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        elif toc_mode == "nav":
            li_items = "".join(
                f'<li><a href="text/ch{idx}.xhtml">{ch_title}</a></li>'
                for idx, (ch_title, _body) in enumerate(ch_list, start=1)
            )
            nav_xhtml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
                '<body><nav epub:type="toc"><ol>'
                + li_items
                + "</ol></nav></body></html>"
            )
            zf.writestr("OEBPS/nav.xhtml", nav_xhtml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)

        for idx, (ch_title, body_html) in enumerate(ch_list, start=1):
            xhtml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml">'
                "<head>"
                f"<title>{ch_title}</title>"
                "<style>body { font-family: serif; }</style>"
                "<script>console.log('ignore');</script>"
                "</head>"
                f"<body>{body_html}</body>"
                "</html>"
            )
            zf.writestr(f"OEBPS/text/ch{idx}.xhtml", xhtml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)

    return epub_path


class TestEpubReader(unittest.TestCase):
    def test_metadata_cover_chapters_and_text_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            epub_path = _make_synthetic_epub(Path(tmp) / "lotm.epub")

            meta = parse_epub_metadata(epub_path)
            self.assertEqual(meta["title"], "诡秘之主")
            self.assertEqual(meta["author"], "爱潜水的乌贼")
            self.assertEqual(meta["language"], "zh-CN")
            self.assertIn("蒸汽与机械", meta["description"])
            self.assertEqual(meta["chapter_count"], 3)
            self.assertTrue(meta["has_cover"])

            cover = extract_epub_cover_bytes(epub_path)
            assert cover is not None
            cover_bytes, cover_mime = cover
            self.assertEqual(cover_mime, "image/png")
            with Image.open(io.BytesIO(cover_bytes)) as im:
                self.assertEqual(im.size, (320, 480))

            chapters = list_epub_chapters(epub_path)
            self.assertEqual(len(chapters), 3)
            self.assertEqual([c["index"] for c in chapters], [0, 1, 2])
            self.assertEqual(
                [c["title"] for c in chapters],
                ["第一章 绯红", "第二章 情况", "第三章 梅丽莎"],
            )
            self.assertEqual(chapters[0]["href"], "OEBPS/text/ch1.xhtml")

            ch0 = read_epub_chapter_text(epub_path, 0)
            assert ch0 is not None
            self.assertEqual(ch0["index"], 0)
            self.assertEqual(ch0["title"], "第一章 绯红")
            self.assertEqual(ch0["chapter_count"], 3)
            self.assertFalse(ch0["truncated"])
            self.assertEqual(ch0["total_chars"], ch0["returned_chars"])
            # Clean paragraph breaks, entities decoded, <style>/<script>/&nbsp; spacers stripped
            self.assertNotIn("font-family", ch0["text"])
            self.assertNotIn("console.log", ch0["text"])
            self.assertIn("“头好痛……”", ch0["text"])
            self.assertIn("第一章 绯红\n\n痛！太痛了！“头好痛……”\n\n克莱恩猛地坐起身来，窗外是一轮绯红之月。", ch0["text"])
            self.assertIn("书桌上的笔记静静摊开。\n\n墨迹未干。", ch0["text"])

            # Truncation support
            ch0_short = read_epub_chapter_text(epub_path, 0, max_chars=12)
            assert ch0_short is not None
            self.assertTrue(ch0_short["truncated"])
            self.assertEqual(ch0_short["returned_chars"], 12)
            self.assertGreater(ch0_short["total_chars"], 12)
            self.assertEqual(len(ch0_short["text"]), 12)

            # Out-of-range chapter index returns None
            self.assertIsNone(read_epub_chapter_text(epub_path, -1))
            self.assertIsNone(read_epub_chapter_text(epub_path, 3))

    def test_cover_strategies_and_nav_toc_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. EPUB3 properties="cover-image" + EPUB3 NAV TOC
            e3 = _make_synthetic_epub(root / "epub3.epub", cover_mode="epub3", toc_mode="nav")
            cov3 = extract_epub_cover_bytes(e3)
            assert cov3 is not None
            self.assertEqual(cov3[1], "image/jpeg")
            chs3 = list_epub_chapters(e3)
            self.assertEqual([c["title"] for c in chs3], ["第一章 绯红", "第二章 情况", "第三章 梅丽莎"])

            # 2. Cover XHTML wrapper (<meta name="cover"> -> cover.xhtml -> <img src="../images/art.png">)
            ew = _make_synthetic_epub(root / "wrapper.epub", cover_mode="xhtml_wrapper", toc_mode="none")
            cov_w = extract_epub_cover_bytes(ew)
            assert cov_w is not None
            self.assertEqual(cov_w[1], "image/png")

            # 3. Filename-only fallback + no TOC -> falls back to <h1> and 第 N 章
            ef = _make_synthetic_epub(
                root / "fallback.epub",
                cover_mode="filename_only",
                toc_mode="none",
                chapters=[
                    ("Unknown", "<p>没有标题标签的正文段落。</p>"),
                    ("Untitled", "<h2>自定义副标题</h2><p>第二章正文。</p>"),
                ],
            )
            cov_f = extract_epub_cover_bytes(ef)
            assert cov_f is not None
            self.assertEqual(cov_f[1], "image/png")
            chs_f = list_epub_chapters(ef)
            self.assertEqual([c["title"] for c in chs_f], ["第 1 章", "自定义副标题"])

            # 4. No cover at all
            en = _make_synthetic_epub(root / "nocover.epub", cover_mode="none")
            self.assertFalse(parse_epub_metadata(en)["has_cover"])
            self.assertIsNone(extract_epub_cover_bytes(en))

    def test_zip_slip_entity_bomb_and_size_bounds_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Zip-slip inside container.xml, OPF manifest, and zip entry names
            evil_epub = root / "zip_slip.epub"
            evil_container = (
                '<?xml version="1.0"?>'
                '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                "<rootfiles>"
                '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                "</rootfiles>"
                "</container>"
            )
            evil_opf = (
                '<?xml version="1.0"?>'
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<dc:title>安全测试书</dc:title>"
                '<meta name="cover" content="bad-cover"/>'
                "</metadata>"
                "<manifest>"
                '<item id="bad-cover" href="../../outside_cover.png" media-type="image/png"/>'
                '<item id="bad-ch" href="../../etc/passwd" media-type="application/xhtml+xml"/>'
                '<item id="bad-enc" href="%2e%2e/%2e%2e/secret.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="good-ch" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
                "</manifest>"
                "<spine>"
                '<itemref idref="bad-ch"/>'
                '<itemref idref="bad-enc"/>'
                '<itemref idref="good-ch"/>'
                "</spine>"
                "</package>"
            )
            with zipfile.ZipFile(evil_epub, "w") as zf:
                zf.writestr("META-INF/container.xml", evil_container.encode("utf-8"))
                zf.writestr("OEBPS/content.opf", evil_opf.encode("utf-8"))
                zf.writestr("../outside_cover.png", _png_bytes())
                zf.writestr("../../etc/passwd", b"<p>TOP_SECRET</p>")
                zf.writestr("OEBPS/ch1.xhtml", "<html><body><p>安全章节内容</p></body></html>".encode("utf-8"))

            self.assertIsNone(extract_epub_cover_bytes(evil_epub))
            chapters = list_epub_chapters(evil_epub)
            self.assertEqual(len(chapters), 1)
            self.assertEqual(chapters[0]["href"], "OEBPS/ch1.xhtml")
            ch_txt = read_epub_chapter_text(evil_epub, 0)
            assert ch_txt is not None
            self.assertEqual(ch_txt["text"], "安全章节内容")

            # 2. Container.xml pointing exclusively outside archive
            escape_container_epub = root / "escape_container.epub"
            with zipfile.ZipFile(escape_container_epub, "w") as zf:
                zf.writestr(
                    "META-INF/container.xml",
                    b'<container><rootfiles><rootfile full-path="../../evil.opf"/></rootfiles></container>',
                )
                zf.writestr("../../evil.opf", b"<package/>")
            self.assertEqual(list_epub_chapters(escape_container_epub), [])
            self.assertEqual(parse_epub_metadata(escape_container_epub)["chapter_count"], 0)

            # 3. XML Billion Laughs <!ENTITY> rejection
            entity_epub = root / "entity_bomb.epub"
            with zipfile.ZipFile(entity_epub, "w") as zf:
                zf.writestr(
                    "META-INF/container.xml",
                    b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY lol "lol">]><container/>',
                )
            self.assertEqual(list_epub_chapters(entity_epub), [])

            # 4. Bounded read size protection on huge chapter & huge cover
            big_epub = _make_synthetic_epub(root / "bounded.epub")
            with mock.patch.object(epub_reader, "MAX_COVER_BYTES", 64):
                self.assertIsNone(extract_epub_cover_bytes(big_epub))
            with mock.patch.object(epub_reader, "MAX_CHAPTER_BYTES", 120):
                ch_capped = read_epub_chapter_text(big_epub, 0)
                assert ch_capped is not None
                self.assertTrue(ch_capped["truncated"])

            # 5. Corrupt & nonexistent files degrade gracefully
            corrupt = root / "bad.epub"
            corrupt.write_bytes(b"not-a-zip")
            self.assertEqual(parse_epub_metadata(corrupt)["chapter_count"], 0)
            self.assertIsNone(extract_epub_cover_bytes(corrupt))
            self.assertEqual(list_epub_chapters(corrupt), [])
            self.assertIsNone(read_epub_chapter_text(root / "missing.epub", 0))


class TestLibraryEpubCleanupDedupAndShortcut(unittest.TestCase):
    def test_library_epub_thumbnail_reader_and_confinement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lib_root = tmp_path / "TG_Comics"
            outside_dir = tmp_path / "outside_books"
            lib = ComicLibrary(lib_root)

            # EPUB-only novel folder (no standalone cover jpg!)
            novel_dir = lib_root / "电子小说" / "诡秘之主" / "诡秘之主 第一卷"
            epub_file = _make_synthetic_epub(novel_dir / "诡秘之主.epub")

            rec = lib.record_comic(
                title="诡秘之主 第一卷",
                category="电子小说",
                series_name="诡秘之主",
                folder_path=novel_dir,
            )
            self.assertEqual(rec.content_type, "novel")
            self.assertEqual(rec.novel_count, 1)

            # Real JPEG cover thumbnail was auto-extracted from the EPUB!
            assert rec.thumb_path is not None
            thumb = Path(rec.thumb_path)
            self.assertTrue(thumb.is_file())
            self.assertEqual(thumb.parent.resolve(), lib.thumbs_dir.resolve())
            with Image.open(thumb) as im:
                self.assertEqual(im.format, "JPEG")
                self.assertEqual(im.mode, "RGB")
                self.assertLessEqual(im.width, 360)
                self.assertLessEqual(im.height, 500)

            # Delete thumbnail and verify ensure_thumbnail regenerates it from EPUB!
            thumb.unlink()
            self.assertFalse(thumb.exists())
            rebuilt = lib.ensure_thumbnail(rec.id)
            assert rebuilt is not None
            self.assertTrue(rebuilt.is_file())

            # list_epub_chapters
            toc = lib.list_epub_chapters(rec.id, file_index=0)
            assert toc is not None
            self.assertEqual(toc["comic_id"], rec.id)
            self.assertEqual(toc["file_index"], 0)
            self.assertEqual(toc["name"], epub_file.name)
            self.assertEqual(toc["metadata"]["title"], "诡秘之主")
            self.assertEqual(toc["metadata"]["author"], "爱潜水的乌贼")
            self.assertEqual(toc["metadata"]["chapter_count"], 3)
            self.assertTrue(toc["metadata"]["has_cover"])
            self.assertEqual([c["title"] for c in toc["chapters"]], ["第一章 绯红", "第二章 情况", "第三章 梅丽莎"])

            # read_epub_chapter
            ch1 = lib.read_epub_chapter(rec.id, file_index=0, chapter_index=1)
            assert ch1 is not None
            self.assertEqual(ch1["chapter_index"], 1)
            self.assertEqual(ch1["title"], "第二章 情况")
            self.assertEqual(ch1["format"], "epub")
            self.assertIn("穿衣镜前", ch1["text"])
            self.assertEqual(len(ch1["chapters"]), 3)

            # read_novel_text seamlessly delegates to EPUB with chapter_index support!
            nov_ch2 = lib.read_novel_text(rec.id, file_index=0, max_chars=200000, chapter_index=2)
            assert nov_ch2 is not None
            self.assertEqual(nov_ch2["format"], "epub")
            self.assertEqual(nov_ch2["index"], 0)
            self.assertEqual(nov_ch2["chapter_index"], 2)
            self.assertEqual(nov_ch2["title"], "第三章 梅丽莎")
            self.assertEqual(len(nov_ch2["chapters"]), 3)
            self.assertIn("妹妹梅丽莎", nov_ch2["text"])

            # Mixed TXT + EPUB folder: index 0 reads TXT, index 1 reads EPUB
            mixed_dir = lib_root / "电子小说" / "混合小说集"
            mixed_dir.mkdir(parents=True)
            (mixed_dir / "01_前言.txt").write_text("这是前言文本。", encoding="utf-8")
            _make_synthetic_epub(mixed_dir / "02_正文.epub", title="正文电子书")
            mix_rec = lib.record_comic(title="混合小说集", category="电子小说", folder_path=mixed_dir)

            txt_part = lib.read_novel_text(mix_rec.id, file_index=0)
            assert txt_part is not None
            self.assertEqual(txt_part["format"], "text")
            self.assertEqual(txt_part["text"], "这是前言文本。")

            epub_part = lib.read_novel_text(mix_rec.id, file_index=1, chapter_index=0)
            assert epub_part is not None
            self.assertEqual(epub_part["format"], "epub")
            self.assertEqual(epub_part["index"], 1)
            self.assertEqual(epub_part["name"], "02_正文.epub")
            self.assertIn("绯红之月", epub_part["text"])

            # Strict library_root confinement: outside EPUB must NEVER be read or thumbnailed
            _make_synthetic_epub(outside_dir / "secret.epub", title="外部机密书")
            out_rec = lib.record_comic(title="外部机密书", category="电子小说", folder_path=outside_dir)
            self.assertIsNone(lib.ensure_thumbnail(out_rec.id))
            self.assertIsNone(lib.list_epub_chapters(out_rec.id, 0))
            self.assertIsNone(lib.read_epub_chapter(out_rec.id, 0, 0))
            self.assertIsNone(lib.read_novel_text(out_rec.id, 0))

            # Packager also extracts EPUB cover thumbnail during organize_and_package
            raw_nov = tmp_path / "raw_epub"
            raw_nov.mkdir()
            _make_synthetic_epub(raw_nov / "100_封装测试.epub")
            pkg_thumb = tmp_path / "pkg_epub_thumb.jpg"
            pkg_res = organize_and_package(
                output_root=tmp_path / "pkg_out",
                title="封装测试",
                post_id=100,
                comment_raw_dir=raw_nov,
                make_cbz=True,
                thumb_path=pkg_thumb,
            )
            self.assertEqual(pkg_res.novel_count, 1)
            self.assertEqual(pkg_res.thumb_path, pkg_thumb)
            self.assertTrue(pkg_thumb.is_file())

    def test_cleanup_cache_preserves_active_thumbs_and_cleans_orphans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib_root = Path(tmp) / "TG_Comics"
            lib = ComicLibrary(lib_root)

            # Create 1 active CBZ comic so both an active thumb AND _cache/reader/<id> exist
            cbz_path = lib_root / "同人本" / "cache_test.cbz"
            cbz_path.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(cbz_path, "w") as zf:
                zf.writestr("000_cover.jpg", _jpg_bytes())
                zf.writestr("001.jpg", _jpg_bytes(color=(100, 200, 50)))

            rec = lib.record_comic(title="缓存测试漫", category="同人本", cbz_path=cbz_path)
            assert rec.thumb_path is not None
            active_thumb = Path(rec.thumb_path)
            self.assertTrue(active_thumb.is_file())

            # Trigger CBZ cache extraction into _cache/reader/<id>
            extracted = lib.get_comic_pages(rec.id)
            self.assertEqual(len(extracted), 2)
            self.assertTrue(all(p.is_file() for p in extracted))

            # Add stale cache junk & orphan thumbnails
            stale_dir = lib_root / "_cache" / "stale_orphan_job"
            stale_dir.mkdir(parents=True)
            stale_file = stale_dir / "temp_dump.bin"
            stale_file.write_bytes(b"X" * 4096)

            orphan_1 = lib.thumbs_dir / "deleted_comic_abc.jpg"
            orphan_2 = lib.thumbs_dir / "stale_thumb.jpg.tmp"
            orphan_1.write_bytes(b"O" * 1024)
            orphan_2.write_bytes(b"T" * 512)

            report = lib.cleanup_cache()
            # 2 extracted pages + .cache_meta.json + temp_dump.bin = 4 cache files
            self.assertGreaterEqual(report["removed_cache_files"], 4)
            self.assertEqual(report["removed_orphan_thumbs"], 2)
            self.assertGreater(report["freed_bytes"], 4096 + 1024 + 512)

            # Orphans and stale cache are gone; active thumbnail & CBZ are completely intact!
            self.assertFalse(orphan_1.exists())
            self.assertFalse(orphan_2.exists())
            self.assertFalse(stale_file.exists())
            self.assertFalse(stale_dir.exists())
            self.assertTrue(active_thumb.is_file())
            self.assertTrue(cbz_path.is_file())

            # Second cleanup pass is a clean no-op
            report2 = lib.cleanup_cache()
            self.assertEqual(
                report2,
                {"removed_cache_files": 0, "removed_orphan_thumbs": 0, "freed_bytes": 0},
            )

    def test_find_duplicate_comics_normalized_title_and_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = ComicLibrary(Path(tmp) / "TG_Comics")

            # Duplicate pair A: normalized title match (brackets, full-width spaces, leading zero)
            a_rich = lib.record_comic(
                title="【汉化】电锯人 第01话",
                category="连载漫画",
                page_count=45,
                total_bytes=8000,
            )
            a_small = lib.record_comic(
                title="电锯人　第1话 [无修]",
                category="未分类",
                page_count=12,
                total_bytes=2000,
            )

            # Distinct chapter MUST NOT be flagged as duplicate of chapter 1!
            lib.record_comic(
                title="电锯人 第2话",
                category="连载漫画",
                page_count=40,
                total_bytes=7500,
            )

            # Duplicate pair B: same Telegram (chat, post_id) via source_url vs chat/post_id
            b_db = lib.record_comic(
                title="夏日海滩物语",
                chat="doujin_ch",
                post_id=888,
                source_url="https://t.me/doujin_ch/888",
                category="同人本",
                page_count=30,
                total_bytes=6000,
            )
            b_scanned = lib.record_comic(
                title="Summer Beach Special",
                source_url="https://t.me/doujin_ch/888",
                category="未分类",
                cover_count=1,
                page_count=0,
                total_bytes=500,
            )

            # Completely unrelated unique novel
            lib.record_comic(
                title="三体 完整版",
                category="电子小说",
                novel_count=1,
                total_bytes=3000,
            )

            groups = lib.find_duplicate_comics()
            self.assertEqual(len(groups), 2)

            by_reason = {g["reason"]: g for g in groups}
            self.assertIn("same_title", by_reason)
            self.assertIn("same_source", by_reason)

            g_title = by_reason["same_title"]
            self.assertEqual(g_title["count"], 2)
            self.assertEqual(g_title["recommended_keep_id"], a_rich.id)
            self.assertEqual({it["id"] for it in g_title["items"]}, {a_rich.id, a_small.id})
            self.assertEqual(g_title["reclaimable_bytes"], 2000)

            g_src = by_reason["same_source"]
            self.assertEqual(g_src["count"], 2)
            # Non-cover-only richer record is preferred over cover-only duplicate
            self.assertEqual(g_src["recommended_keep_id"], b_db.id)
            self.assertEqual({it["id"] for it in g_src["items"]}, {b_db.id, b_scanned.id})
            self.assertEqual(g_src["reclaimable_bytes"], 500)

    def test_start_menu_shortcut_and_polished_icon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "tg-comic-dl"
            proj_dir.mkdir()
            (proj_dir / "启动漫画下载器.bat").write_text("@echo off\r\n", encoding="utf-8")

            # Verify polished 6-size ICO generation works on any OS
            ico_path = generate_app_icon(proj_dir / "assets" / "app.ico")
            self.assertTrue(ico_path.is_file())
            ico_bytes = ico_path.read_bytes()
            reserved, ico_type, count = struct.unpack_from("<HHH", ico_bytes, 0)
            self.assertEqual((reserved, ico_type, count), (0, 1, 6))
            sizes = {
                (ico_bytes[6 + i * 16] or 256, ico_bytes[7 + i * 16] or 256)
                for i in range(count)
            }
            self.assertEqual(
                sizes,
                {(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)},
            )

            if os.name != "nt":
                return

            # Explicit Start Menu helper creates shortcut inside specified start_menu_dir/subfolder
            fake_start_menu = root / "StartMenuPrograms"
            sm_lnk = create_start_menu_shortcut(
                proj_dir,
                start_menu_dir=fake_start_menu,
                subfolder="TG下载工具",
            )
            self.assertTrue(sm_lnk.is_file())
            self.assertEqual(sm_lnk.parent, (fake_start_menu / "TG下载工具").resolve())
            self.assertEqual(sm_lnk.name, f"{DEFAULT_SHORTCUT_NAME}.lnk")
            info = inspect_shortcut(sm_lnk)
            self.assertEqual(Path(info["TargetPath"]).resolve(), (proj_dir / "启动漫画下载器.bat").resolve())
            self.assertEqual(info["Description"], DEFAULT_SHORTCUT_DESCRIPTION)

            # CLI default creates ONLY desktop shortcut (never touches Start Menu unless --start-menu is passed)
            fake_desktop = root / "Desktop"
            with mock.patch("src.shortcut.create_start_menu_shortcut") as sm_mock:
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = shortcut_main(
                        [
                            "--project-root",
                            str(proj_dir),
                            "--desktop-dir",
                            str(fake_desktop),
                            "--force-icon",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                sm_mock.assert_not_called()
                out = json.loads(buf.getvalue())
                self.assertTrue(out["ok"])
                self.assertTrue(Path(out["shortcut_path"]).is_file())
                self.assertNotIn("start_menu_shortcut_path", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
