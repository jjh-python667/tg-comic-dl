from __future__ import annotations

import io
import random
import re
import sys
import tempfile
import types
import unittest
import warnings
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image

from src.packager import (
    MAX_SAFE_IMAGE_PIXELS,
    ComicMetadata,
    PackageResult,
    _build_pdf_batched_pillow,
    _build_pdf_streaming_pillow,
    build_comic_info_xml,
    detect_image_format,
    generate_cover_thumbnail,
    organize_and_package,
    parse_comic_info_xml,
    repackage_folder,
    validate_image_file,
)


def _make_noisy_image(size: tuple[int, int] = (240, 240), seed: int = 42) -> Image.Image:
    """Create a non-trivial multi-block RGB image so JPEG/PNG streams are realistic."""
    w, h = size
    im = Image.new("RGB", (w, h))
    px = im.load()
    rng = random.Random(seed)
    step = 8
    for y in range(0, h, step):
        for x in range(0, w, step):
            color = (rng.randint(0, 255), rng.randint(0, 255), rng.randint(0, 255))
            for dy in range(min(step, h - y)):
                for dx in range(min(step, w - x)):
                    px[x + dx, y + dy] = color
    return im


def _inspect_pdf_summary(pdf_path: Path) -> tuple[int, list[tuple[float, float]]]:
    """Read page count and (width_pt, height_pt) MediaBoxes from a PDF without leaking handles."""
    raw = pdf_path.read_bytes()
    assert raw.startswith(b"%PDF-"), "Missing PDF header"
    assert raw.rstrip().endswith(b"%%EOF"), "Missing PDF EOF marker"

    try:
        import pikepdf  # type: ignore

        with pikepdf.open(pdf_path) as pdf:
            boxes: list[tuple[float, float]] = []
            for page in pdf.pages:
                mb = [float(v) for v in page.MediaBox]
                boxes.append((mb[2] - mb[0], mb[3] - mb[1]))
            return len(pdf.pages), boxes
    except ImportError:
        pass

    counts = [int(m) for m in re.findall(rb"/Count\s+(\d+)", raw)]
    page_count = counts[-1] if counts else 0

    boxes = []
    for m in re.finditer(
        rb"/MediaBox\s*\[\s*([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s*\]",
        raw,
    ):
        x0, y0, x1, y1 = (float(m.group(i)) for i in range(1, 5))
        boxes.append((x1 - x0, y1 - y0))

    return page_count, boxes


class TestImageValidationAndFormatRepair(unittest.TestCase):
    def test_corrupt_truncated_and_zero_byte_images_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_cover = root / "cover"
            raw_comments = root / "comments"
            out_dir = root / "out"
            raw_cover.mkdir()
            raw_comments.mkdir()

            # Valid cover + 0-byte corrupt cover
            _make_noisy_image((120, 160), seed=1).save(raw_cover / "10_cover.jpg", "JPEG", quality=90)
            (raw_cover / "11_empty_cover.jpg").write_bytes(b"")

            # Valid page 1
            valid_jpg = _make_noisy_image((240, 240), seed=2)
            buf_jpg = io.BytesIO()
            valid_jpg.save(buf_jpg, "JPEG", quality=90)
            full_jpg_bytes = buf_jpg.getvalue()
            (raw_comments / "100_p1.jpg").write_bytes(full_jpg_bytes)

            # Corrupt: 0-byte jpg
            (raw_comments / "101_zero.jpg").write_bytes(b"")

            # Corrupt: random garbage bytes with .png extension
            (raw_comments / "102_garbage.png").write_bytes(b"not-a-valid-image-payload-12345")

            # Corrupt: truncated JPEG (cut in half)
            (raw_comments / "103_trunc.jpg").write_bytes(full_jpg_bytes[: len(full_jpg_bytes) // 2])

            # Corrupt: truncated PNG (cut in half)
            buf_png = io.BytesIO()
            _make_noisy_image((200, 200), seed=3).save(buf_png, "PNG")
            full_png_bytes = buf_png.getvalue()
            (raw_comments / "104_trunc.png").write_bytes(full_png_bytes[: len(full_png_bytes) // 2])

            # Valid page 2
            (raw_comments / "105_p2.png").write_bytes(full_png_bytes)

            # Real archive attachment (should remain in 附件/, not counted as corrupt image)
            (raw_comments / "106_extra.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)

            logs: list[str] = []
            res = organize_and_package(
                output_root=out_dir,
                title="损坏图过滤测试",
                post_id=77,
                comment_raw_dir=raw_comments,
                cover_raw_dir=raw_cover,
                make_cbz=True,
                make_pdf=False,
                keep_folder=True,
                log=logs.append,
            )

            self.assertEqual(res.cover_count, 1)
            self.assertEqual(res.image_count, 2)
            self.assertEqual(res.corrupt_skipped, 5)
            self.assertEqual(res.attachment_count, 1)
            assert res.folder_path is not None
            saved_imgs = sorted(p.name for p in res.folder_path.iterdir() if p.is_file())
            self.assertEqual(saved_imgs, ["000_cover.jpg", "001.jpg", "002.png"])
            self.assertTrue((res.folder_path / "附件" / "extra.zip").exists())
            self.assertTrue(any("跳过损坏" in msg for msg in logs))

    def test_real_format_detection_and_extension_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_comments = root / "comments"
            out_dir = root / "out"
            raw_comments.mkdir()

            # Create all 6 formats with WRONG or missing extensions
            Image.new("RGB", (64, 64), (200, 10, 10)).save(raw_comments / "1_img.png", "JPEG")  # real JPG
            Image.new("RGBA", (64, 64), (10, 200, 10, 180)).save(raw_comments / "2_img.jpg", "PNG")  # real PNG
            Image.new("RGB", (64, 64), (10, 10, 200)).save(raw_comments / "3_noext", "WEBP")  # extensionless WEBP
            Image.new("RGB", (64, 64), (200, 200, 10)).save(raw_comments / "4_img.jpeg", "BMP")  # real BMP
            Image.new("P", (64, 64), 3).save(raw_comments / "5_img.bin", "GIF")  # misnamed GIF
            Image.new("RGB", (64, 64), (10, 200, 200)).save(raw_comments / "6_img.dat", "AVIF")  # misnamed AVIF

            self.assertEqual(detect_image_format(raw_comments / "1_img.png"), ".jpg")
            self.assertEqual(detect_image_format(raw_comments / "2_img.jpg"), ".png")
            self.assertEqual(detect_image_format(raw_comments / "3_noext"), ".webp")
            self.assertEqual(detect_image_format(raw_comments / "4_img.jpeg"), ".bmp")
            self.assertEqual(detect_image_format(raw_comments / "5_img.bin"), ".gif")
            self.assertEqual(detect_image_format(raw_comments / "6_img.dat"), ".avif")

            ok, ext, reason = validate_image_file(raw_comments / "6_img.dat")
            self.assertTrue(ok, reason)
            self.assertEqual(ext, ".avif")

            res = organize_and_package(
                output_root=out_dir,
                title="格式修复测试",
                post_id=88,
                comment_raw_dir=raw_comments,
                make_cbz=True,
                make_pdf=False,
                keep_folder=True,
            )
            self.assertEqual(res.image_count, 6)
            self.assertEqual(res.corrupt_skipped, 0)
            assert res.folder_path is not None
            saved = sorted(p.name for p in res.folder_path.iterdir())
            self.assertEqual(saved, ["001.jpg", "002.png", "003.webp", "004.bmp", "005.gif", "006.avif"])

    def test_sha256_duplicate_deduplication_and_cover_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_cover = root / "cover"
            raw_comments = root / "comments"
            out_dir = root / "out"
            raw_cover.mkdir()
            raw_comments.mkdir()

            # Cover image bytes
            buf_cover = io.BytesIO()
            _make_noisy_image((80, 100), seed=10).save(buf_cover, "JPEG", quality=92)
            cover_bytes = buf_cover.getvalue()

            buf_p1 = io.BytesIO()
            _make_noisy_image((80, 100), seed=20).save(buf_p1, "JPEG", quality=92)
            p1_bytes = buf_p1.getvalue()

            buf_p2 = io.BytesIO()
            _make_noisy_image((80, 100), seed=30).save(buf_p2, "JPEG", quality=92)
            p2_bytes = buf_p2.getvalue()

            # 2 identical covers
            (raw_cover / "10_cover_a.jpg").write_bytes(cover_bytes)
            (raw_cover / "11_cover_dup.jpg").write_bytes(cover_bytes)

            # Comment page 1 duplicates cover! Page 3 duplicates page 2!
            (raw_comments / "100_overlap_cover.jpg").write_bytes(cover_bytes)
            (raw_comments / "101_real_p1.jpg").write_bytes(p1_bytes)
            (raw_comments / "102_real_p1_dup.jpg").write_bytes(p1_bytes)
            (raw_comments / "103_real_p2.jpg").write_bytes(p2_bytes)

            logs: list[str] = []
            res = organize_and_package(
                output_root=out_dir,
                title="重复图去重测试",
                post_id=99,
                comment_raw_dir=raw_comments,
                cover_raw_dir=raw_cover,
                make_cbz=True,
                keep_folder=True,
                dedup_images=True,
                log=logs.append,
            )

            self.assertEqual(res.cover_count, 1)
            self.assertEqual(res.image_count, 2)
            self.assertEqual(res.duplicate_skipped, 3)
            self.assertEqual(res.corrupt_skipped, 0)
            assert res.folder_path is not None
            saved = sorted(p.name for p in res.folder_path.iterdir())
            self.assertEqual(saved, ["000_cover.jpg", "001.jpg", "002.jpg"])
            self.assertTrue(any("去重" in msg or "重复" in msg for msg in logs))


class TestComicInfoXmlAndCbz(unittest.TestCase):
    def test_comic_info_xml_structure_front_cover_and_compression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_cover = root / "cover"
            raw_comments = root / "comments"
            out_dir = root / "out"
            raw_cover.mkdir()
            raw_comments.mkdir()

            Image.new("RGB", (300, 420), (220, 60, 60)).save(raw_cover / "50_c1.jpg", "JPEG")
            Image.new("RGB", (300, 420), (60, 220, 60)).save(raw_cover / "51_c2.jpg", "JPEG")
            Image.new("RGB", (600, 900), (60, 60, 220)).save(raw_comments / "100_p1.png", "PNG")
            Image.new("RGB", (600, 900), (200, 200, 60)).save(raw_comments / "101_p2.webp", "WEBP")

            meta = ComicMetadata(
                title="测试系列 第01话",
                series="测试系列",
                author="画师A & 社团<B>",
                category="连载漫画",
                tags=["#全彩", "汉化", "全彩", "校园"],
                summary="简介含特殊字符 <&> 与控制符\x00\x0b测试",
                web="https://t.me/test_chan/50?comment=100&single=1",
                language_iso="zh",
                publisher="test_chan",
            )
            self.assertEqual(meta.writer, "画师A & 社团<B>")
            self.assertEqual(meta.genre, "连载漫画")
            self.assertEqual(meta.tags, ["全彩", "汉化", "校园"])

            res = organize_and_package(
                output_root=out_dir,
                title="测试系列 第01话",
                post_id=50,
                comment_raw_dir=raw_comments,
                cover_raw_dir=raw_cover,
                make_cbz=True,
                make_pdf=False,
                keep_folder=True,
                metadata=meta,
            )

            self.assertTrue(res.comic_info_written)
            assert res.cbz_path is not None and res.cbz_path.exists()
            assert res.folder_path is not None
            self.assertTrue((res.folder_path / "ComicInfo.xml").exists())

            with zipfile.ZipFile(res.cbz_path, "r") as zf:
                names = zf.namelist()
                self.assertEqual(
                    names,
                    ["000_cover_01.jpg", "000_cover_02.jpg", "001.png", "002.webp", "ComicInfo.xml"],
                )
                # Verify ZIP_STORED for images and ZIP_DEFLATED for ComicInfo.xml
                for img_name in names[:-1]:
                    self.assertEqual(zf.getinfo(img_name).compress_type, zipfile.ZIP_STORED)
                self.assertEqual(zf.getinfo("ComicInfo.xml").compress_type, zipfile.ZIP_DEFLATED)

                xml_bytes = zf.read("ComicInfo.xml")

            xml_text = xml_bytes.decode("utf-8")
            self.assertTrue(xml_text.startswith('<?xml version="1.0" encoding="utf-8"?>'))
            self.assertIn("测试系列 第01话", xml_text)
            self.assertNotIn("\x00", xml_text)
            self.assertNotIn("\x0b", xml_text)

            xml_root = ET.fromstring(xml_bytes)
            self.assertEqual(xml_root.tag, "ComicInfo")
            self.assertEqual(xml_root.findtext("Title"), "测试系列 第01话")
            self.assertEqual(xml_root.findtext("Series"), "测试系列")
            self.assertEqual(xml_root.findtext("Writer"), "画师A & 社团<B>")
            self.assertEqual(xml_root.findtext("Genre"), "连载漫画")
            self.assertEqual(xml_root.findtext("Tags"), "全彩, 汉化, 校园")
            self.assertEqual(xml_root.findtext("Summary"), "简介含特殊字符 <&> 与控制符测试")
            self.assertEqual(xml_root.findtext("Web"), "https://t.me/test_chan/50?comment=100&single=1")
            self.assertEqual(xml_root.findtext("LanguageISO"), "zh")
            self.assertEqual(xml_root.findtext("PageCount"), "4")
            self.assertEqual(xml_root.findtext("Publisher"), "test_chan")

            pages = xml_root.findall("./Pages/Page")
            self.assertEqual(len(pages), 4)
            # Both 000_cover* files are marked Type="FrontCover"
            self.assertEqual(pages[0].attrib["Image"], "0")
            self.assertEqual(pages[0].attrib.get("Type"), "FrontCover")
            self.assertEqual(pages[0].attrib.get("ImageWidth"), "300")
            self.assertEqual(pages[0].attrib.get("ImageHeight"), "420")
            self.assertGreater(int(pages[0].attrib["ImageSize"]), 0)

            self.assertEqual(pages[1].attrib["Image"], "1")
            self.assertEqual(pages[1].attrib.get("Type"), "FrontCover")

            # Body pages do NOT have Type="FrontCover"
            self.assertEqual(pages[2].attrib["Image"], "2")
            self.assertNotIn("Type", pages[2].attrib)
            self.assertEqual(pages[2].attrib.get("ImageWidth"), "600")
            self.assertEqual(pages[2].attrib.get("ImageHeight"), "900")
            self.assertEqual(pages[3].attrib["Image"], "3")
            self.assertNotIn("Type", pages[3].attrib)

            # Round-trip parse_comic_info_xml
            parsed = parse_comic_info_xml(xml_bytes)
            assert parsed is not None
            self.assertEqual(parsed.title, "测试系列 第01话")
            self.assertEqual(parsed.series, "测试系列")
            self.assertEqual(parsed.author, "画师A & 社团<B>")
            self.assertEqual(parsed.category, "连载漫画")
            self.assertEqual(parsed.tags, ["全彩", "汉化", "校园"])
            self.assertEqual(parsed.page_count, 4)

    def test_dict_metadata_and_include_comic_info_explicit_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_comments = root / "comments"
            out_dir = root / "out"
            raw_comments.mkdir()
            Image.new("RGB", (80, 120), (100, 120, 140)).save(raw_comments / "1_p.jpg", "JPEG")

            # 1) Dict metadata with alias keys
            res1 = organize_and_package(
                output_root=out_dir / "case1",
                title="字典元数据漫画",
                post_id=1,
                comment_raw_dir=raw_comments,
                make_cbz=True,
                metadata={
                    "series_name": "某长篇系列",
                    "author": "佚名画师",
                    "category": "同人本",
                    "tags": "同人, C104",
                    "source_url": "https://t.me/c/12345/1",
                },
            )
            assert res1.cbz_path is not None
            with zipfile.ZipFile(res1.cbz_path, "r") as zf:
                meta1 = parse_comic_info_xml(zf.read("ComicInfo.xml"))
            assert meta1 is not None
            self.assertEqual(meta1.title, "字典元数据漫画")
            self.assertEqual(meta1.series, "某长篇系列")
            self.assertEqual(meta1.writer, "佚名画师")
            self.assertEqual(meta1.genre, "同人本")
            self.assertEqual(meta1.web, "https://t.me/c/12345/1")

            # 2) include_comic_info=True with metadata=None auto-populates title & page_count
            res2 = organize_and_package(
                output_root=out_dir / "case2",
                title="自动元数据漫画",
                post_id=2,
                comment_raw_dir=raw_comments,
                make_cbz=True,
                include_comic_info=True,
            )
            assert res2.cbz_path is not None
            self.assertTrue(res2.comic_info_written)
            with zipfile.ZipFile(res2.cbz_path, "r") as zf:
                self.assertIn("ComicInfo.xml", zf.namelist())
                meta2 = parse_comic_info_xml(zf.read("ComicInfo.xml"))
            assert meta2 is not None
            self.assertEqual(meta2.title, "自动元数据漫画")
            self.assertEqual(meta2.language_iso, "zh")
            self.assertEqual(meta2.page_count, 1)


class TestPdfBuilderAndWebtoonStrips(unittest.TestCase):
    def test_pdf_exif_orientation_alpha_and_grayscale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_comments = root / "comments"
            out_dir = root / "out"
            raw_comments.mkdir()

            # Page 1: 180x90 landscape JPEG with EXIF Orientation=6 (90 deg CW -> should become 90x180 portrait!)
            im_exif = Image.new("RGB", (180, 90), (220, 40, 40))
            exif = im_exif.getexif()
            exif[274] = 6
            im_exif.save(raw_comments / "1_exif.jpg", "JPEG", exif=exif)

            # Page 2: RGBA PNG with transparency
            Image.new("RGBA", (100, 150), (0, 128, 255, 80)).save(raw_comments / "2_rgba.png", "PNG")

            # Page 3: LA PNG with transparency
            Image.new("LA", (100, 150), (120, 100)).save(raw_comments / "3_la.png", "PNG")

            # Page 4: Palette PNG with transparency
            pal = Image.new("P", (100, 150), 0)
            pal.putpalette([255, 0, 0, 0, 255, 0] + [0] * (768 - 6))
            pal.save(raw_comments / "4_pal.png", "PNG", transparency=0)

            # Page 5: Grayscale L JPEG (passthrough candidate)
            Image.new("L", (100, 150), 180).save(raw_comments / "5_gray.jpg", "JPEG")

            res = organize_and_package(
                output_root=out_dir,
                title="PDF方向与透明测试",
                post_id=300,
                comment_raw_dir=raw_comments,
                make_cbz=False,
                make_pdf=True,
                keep_folder=True,
                metadata=ComicMetadata(title="PDF方向与透明测试", author="测试作者"),
            )
            assert res.pdf_path is not None and res.pdf_path.exists()
            count, boxes = _inspect_pdf_summary(res.pdf_path)
            self.assertEqual(count, 5)
            self.assertEqual(len(boxes), 5)
            # First page must be transposed to portrait (width < height)
            w0, h0 = boxes[0]
            self.assertLess(w0, h0)
            self.assertAlmostEqual(w0, 90 * 72.0 / 150.0, delta=0.5)
            self.assertAlmostEqual(h0, 180 * 72.0 / 150.0, delta=0.5)

    def test_tall_webtoon_strip_pdf_and_decompression_bomb_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_comments = root / "comments"
            out_dir = root / "out"
            raw_comments.mkdir()

            # 1) Normal tall Webtoon strip (500 x 14,000 = 7M px): stays 1 intact page
            Image.new("RGB", (500, 14_000), (240, 235, 220)).save(raw_comments / "1_tall.png", "PNG")
            # 2) Ultra-tall Webtoon strip (400 x 35,000 = 14M px > 28,000 px): cleanly sliced into 2 full-res pages
            Image.new("RGB", (400, 35_000), (220, 240, 250)).save(raw_comments / "2_ultratall.png", "PNG")

            orig_limit = Image.MAX_IMAGE_PIXELS
            try:
                # Artificially lower limit below 14M px to verify our guard raises it cleanly with zero warnings
                Image.MAX_IMAGE_PIXELS = 5_000_000
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    res = organize_and_package(
                        output_root=out_dir,
                        title="超长全彩条漫测试",
                        post_id=400,
                        comment_raw_dir=raw_comments,
                        make_cbz=True,
                        make_pdf=True,
                        keep_folder=True,
                    )
                bomb_warnings = [
                    w for w in caught if issubclass(w.category, Image.DecompressionBombWarning)
                ]
                self.assertEqual(bomb_warnings, [])
                self.assertGreaterEqual(Image.MAX_IMAGE_PIXELS or 0, MAX_SAFE_IMAGE_PIXELS)
            finally:
                Image.MAX_IMAGE_PIXELS = orig_limit

            self.assertEqual(res.image_count, 2)
            assert res.pdf_path is not None and res.pdf_path.exists()
            count, boxes = _inspect_pdf_summary(res.pdf_path)
            # 1 page for 14,000px strip + 2 slices (20,000 + 15,000) for 35,000px strip = 3 pages total
            self.assertEqual(count, 3)
            self.assertEqual(len(boxes), 3)
            for _w_pt, h_pt in boxes:
                self.assertLessEqual(h_pt, 14_400.0)

    def test_large_210_page_low_ram_streaming_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_comments = root / "comments"
            out_dir = root / "out"
            raw_comments.mkdir()

            # Reuse a single encoded JPEG payload across 210 pages for fast test setup
            buf = io.BytesIO()
            Image.new("RGB", (120, 180), (140, 160, 180)).save(buf, "JPEG", quality=85)
            jpg_bytes = buf.getvalue()
            for i in range(1, 211):
                (raw_comments / f"{1000 + i}_p.jpg").write_bytes(jpg_bytes)

            res = organize_and_package(
                output_root=out_dir,
                title="两百一十页长篇单行本",
                post_id=500,
                comment_raw_dir=raw_comments,
                make_cbz=False,
                make_pdf=True,
                keep_folder=False,
                dedup_images=False,
            )
            self.assertEqual(res.image_count, 210)
            self.assertIsNone(res.folder_path)
            assert res.pdf_path is not None and res.pdf_path.exists()
            count, boxes = _inspect_pdf_summary(res.pdf_path)
            self.assertEqual(count, 210)
            self.assertEqual(len(boxes), 210)

    def test_img2pdf_fast_path_and_fallback_to_pillow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_comments = root / "comments"
            out_dir = root / "out"
            raw_comments.mkdir()

            p1 = raw_comments / "1_plain.jpg"
            p2 = raw_comments / "2_alpha.png"
            Image.new("RGB", (80, 120), (200, 100, 50)).save(p1, "JPEG")
            Image.new("RGBA", (80, 120), (50, 100, 200, 128)).save(p2, "PNG")

            captured_inputs: list[str] = []
            fake_img2pdf = types.ModuleType("img2pdf")

            def _fake_convert(paths, **kwargs):
                captured_inputs.extend(paths)
                return b"%PDF-1.4\n%fake-img2pdf\n%%EOF\n"

            fake_img2pdf.convert = _fake_convert  # type: ignore[attr-defined]

            with mock.patch.dict(sys.modules, {"img2pdf": fake_img2pdf}):
                res_fast = organize_and_package(
                    output_root=out_dir / "fast",
                    title="img2pdf直通测试",
                    post_id=601,
                    comment_raw_dir=raw_comments,
                    make_cbz=False,
                    make_pdf=True,
                    keep_folder=True,
                )

            assert res_fast.pdf_path is not None and res_fast.pdf_path.exists()
            self.assertIn(b"%fake-img2pdf", res_fast.pdf_path.read_bytes())
            self.assertEqual(len(captured_inputs), 2)
            # Plain JPEG was passed directly without staging, RGBA PNG was staged to temp JPEG
            self.assertTrue(captured_inputs[0].endswith("001.jpg"))
            self.assertTrue(captured_inputs[1].endswith(".jpg"))
            self.assertNotEqual(Path(captured_inputs[1]).name, "002.png")

            # Now simulate img2pdf failing -> must fall back smoothly to streaming Pillow PDF
            def _failing_convert(paths, **kwargs):
                raise RuntimeError("simulated img2pdf failure")

            fake_img2pdf.convert = _failing_convert  # type: ignore[attr-defined]
            logs: list[str] = []
            with mock.patch.dict(sys.modules, {"img2pdf": fake_img2pdf}):
                res_fb = organize_and_package(
                    output_root=out_dir / "fallback",
                    title="img2pdf回退测试",
                    post_id=602,
                    comment_raw_dir=raw_comments,
                    make_cbz=False,
                    make_pdf=True,
                    keep_folder=True,
                    log=logs.append,
                )

            assert res_fb.pdf_path is not None and res_fb.pdf_path.exists()
            count, _ = _inspect_pdf_summary(res_fb.pdf_path)
            self.assertEqual(count, 2)
            self.assertTrue(any("回退" in m for m in logs))

    def test_streaming_and_batched_pillow_pdf_fallbacks_direct(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            imgs: list[Path] = []
            for i in range(20):
                p = root / f"{i:03d}.jpg"
                Image.new("RGB", (60, 90), ((i * 12) % 255, 80, 140)).save(p, "JPEG")
                imgs.append(p)
            # Also add an RGBA PNG to exercise non-passthrough path in streaming Pillow
            p_rgba = root / "020.png"
            Image.new("RGBA", (60, 90), (50, 120, 220, 128)).save(p_rgba, "PNG")
            imgs.append(p_rgba)

            stream_pdf = root / "streaming.pdf"
            built_stream = _build_pdf_streaming_pillow(
                imgs, stream_pdf, metadata=ComicMetadata(title="流式引擎测试", author="测试作者")
            )
            assert built_stream is not None and built_stream.exists()
            s_count, s_boxes = _inspect_pdf_summary(built_stream)
            self.assertEqual(s_count, 21)
            self.assertAlmostEqual(s_boxes[0][0], 60 * 72.0 / 150.0, delta=0.5)
            self.assertAlmostEqual(s_boxes[0][1], 90 * 72.0 / 150.0, delta=0.5)

            batch_pdf = root / "batched.pdf"
            built_batch = _build_pdf_batched_pillow(
                imgs, batch_pdf, metadata=ComicMetadata(title="分批回退测试")
            )
            assert built_batch is not None and built_batch.exists()
            b_count, _ = _inspect_pdf_summary(built_batch)
            self.assertEqual(b_count, 21)


class TestRepackageFolderAndThumbnails(unittest.TestCase):
    def test_repackage_existing_folder_to_cbz_and_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            comic_dir = root / "我的收藏漫画"
            export_dir = root / "exports"
            comic_dir.mkdir()

            # Natural ordering test + cover + corrupt file + existing ComicInfo.xml + attachment
            Image.new("RGB", (200, 300), (240, 80, 80)).save(comic_dir / "000_cover.jpg", "JPEG")
            Image.new("RGB", (200, 300), (80, 240, 80)).save(comic_dir / "1.jpg", "JPEG")
            Image.new("RGB", (200, 300), (80, 80, 240)).save(comic_dir / "2.png", "PNG")
            Image.new("RGB", (200, 300), (200, 200, 80)).save(comic_dir / "10.webp", "WEBP")
            (comic_dir / "3_corrupt.jpg").write_bytes(b"")  # corrupt 0-byte

            attach_dir = comic_dir / "附件"
            attach_dir.mkdir()
            (attach_dir / "bonus.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")

            existing_meta = ComicMetadata(
                title="已有元数据漫画",
                series="收藏系列",
                writer="原画师",
                genre="单行本",
                tags=["完结", "高清"],
                web="https://t.me/comic_lib/888",
            )
            (comic_dir / "ComicInfo.xml").write_bytes(
                build_comic_info_xml(existing_meta, [comic_dir / "000_cover.jpg"])
            )

            res = repackage_folder(
                comic_dir,
                make_cbz=True,
                make_pdf=True,
                output_dir=export_dir,
            )

            self.assertEqual(res.title, "我的收藏漫画")
            self.assertEqual(res.folder_path, comic_dir)
            self.assertEqual(res.cover_count, 1)
            self.assertEqual(res.image_count, 3)
            self.assertEqual(res.corrupt_skipped, 1)
            self.assertEqual(res.attachment_count, 1)
            self.assertTrue(res.comic_info_written)
            # Source folder must remain untouched (corrupt file not deleted)
            self.assertTrue((comic_dir / "3_corrupt.jpg").exists())

            assert res.cbz_path is not None and res.cbz_path.exists()
            self.assertEqual(res.cbz_path.parent, export_dir)
            with zipfile.ZipFile(res.cbz_path, "r") as zf:
                names = zf.namelist()
                # Natural sort: 000_cover.jpg, 1.jpg, 2.png, 10.webp (NOT 1, 10, 2!)
                self.assertEqual(names, ["000_cover.jpg", "1.jpg", "2.png", "10.webp", "ComicInfo.xml"])
                parsed = parse_comic_info_xml(zf.read("ComicInfo.xml"))
            assert parsed is not None
            self.assertEqual(parsed.title, "已有元数据漫画")
            self.assertEqual(parsed.writer, "原画师")
            self.assertEqual(parsed.genre, "单行本")
            self.assertEqual(parsed.page_count, 4)

            assert res.pdf_path is not None and res.pdf_path.exists()
            self.assertEqual(res.pdf_path.parent, export_dir)
            pdf_pages, _ = _inspect_pdf_summary(res.pdf_path)
            self.assertEqual(pdf_pages, 4)

    def test_repackage_nested_chapters_no_duplicate_zip_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            comic_dir = root / "嵌套章节测试"
            (comic_dir / "ch1").mkdir(parents=True)
            (comic_dir / "ch2").mkdir(parents=True)
            Image.new("RGB", (60, 80), (200, 100, 100)).save(comic_dir / "ch1" / "001.jpg", "JPEG")
            Image.new("RGB", (60, 80), (100, 200, 100)).save(comic_dir / "ch2" / "001.jpg", "JPEG")

            res = repackage_folder(comic_dir, make_cbz=True, make_pdf=False)
            assert res.cbz_path is not None and res.cbz_path.exists()
            with zipfile.ZipFile(res.cbz_path, "r") as zf:
                names = zf.namelist()
                self.assertEqual(names, ["ch1/001.jpg", "ch2/001.jpg", "ComicInfo.xml"])

            with self.assertRaises(FileNotFoundError):
                repackage_folder(root / "does_not_exist", make_cbz=True)

    def test_generate_cover_thumbnail_normal_rgba_exif_webtoon_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1) Standard high-res RGB cover -> scales proportionally into (360, 500)
            src_rgb = root / "rgb.jpg"
            Image.new("RGB", (1000, 1500), (180, 90, 40)).save(src_rgb, "JPEG")
            t_rgb = generate_cover_thumbnail(src_rgb, root / "thumbs" / "rgb.jpg", max_size=(360, 500))
            assert t_rgb is not None and t_rgb.exists()
            with Image.open(t_rgb) as im:
                self.assertEqual(im.format, "JPEG")
                self.assertEqual(im.mode, "RGB")
                self.assertLessEqual(im.width, 360)
                self.assertLessEqual(im.height, 500)
                self.assertEqual(im.size, (333, 500))

            # 2) Transparent RGBA PNG -> composited onto white background
            src_rgba = root / "rgba.png"
            rgba_im = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
            rgba_im.save(src_rgba, "PNG")
            t_rgba = generate_cover_thumbnail(src_rgba, root / "thumbs" / "rgba.jpg")
            assert t_rgba is not None and t_rgba.exists()
            with Image.open(t_rgba) as im:
                self.assertEqual(im.mode, "RGB")
                r, g, b = im.getpixel((10, 10))
                self.assertGreaterEqual(min(r, g, b), 250)

            # 3) EXIF rotated JPEG (600x300 with Orientation=6 -> portrait thumbnail)
            src_exif = root / "exif.jpg"
            ex_im = Image.new("RGB", (600, 300), (60, 120, 200))
            exif = ex_im.getexif()
            exif[274] = 6
            ex_im.save(src_exif, "JPEG", exif=exif)
            t_exif = generate_cover_thumbnail(src_exif, root / "thumbs" / "exif.jpg")
            assert t_exif is not None and t_exif.exists()
            with Image.open(t_exif) as im:
                self.assertLess(im.width, im.height)

            # 4) Extreme tall Webtoon strip (800 x 12,000) -> top-cropped so width isn't a thin 33px sliver
            src_strip = root / "strip.png"
            Image.new("RGB", (800, 12_000), (120, 180, 220)).save(src_strip, "PNG")
            t_strip = generate_cover_thumbnail(src_strip, root / "thumbs" / "strip.jpg", max_size=(360, 500))
            assert t_strip is not None and t_strip.exists()
            with Image.open(t_strip) as im:
                self.assertEqual(im.mode, "RGB")
                self.assertGreaterEqual(im.width, 200)
                self.assertLessEqual(im.height, 500)

            # 5) Invalid / missing inputs return None cleanly
            self.assertIsNone(generate_cover_thumbnail(root / "missing.jpg", root / "thumbs" / "m.jpg"))
            corrupt = root / "corrupt.jpg"
            corrupt.write_bytes(b"corrupt")
            self.assertIsNone(generate_cover_thumbnail(corrupt, root / "thumbs" / "c.jpg"))

            # 6) Integrated thumb_path argument in organize_and_package
            raw_c = root / "raw_c"
            raw_c.mkdir()
            Image.new("RGB", (800, 1200), (50, 150, 250)).save(raw_c / "1_p.jpg", "JPEG")
            thumb_out = root / "integrated_thumb.jpg"
            res = organize_and_package(
                output_root=root / "out_thumb",
                title="内置缩略图测试",
                post_id=700,
                comment_raw_dir=raw_c,
                make_cbz=False,
                thumb_path=thumb_out,
            )
            self.assertEqual(res.thumb_path, thumb_out)
            self.assertTrue(thumb_out.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
