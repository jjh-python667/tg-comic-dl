from __future__ import annotations

import json
import os
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image

from src.categorizer import (
    DEFAULT_CATEGORY_NAMES,
    CategoryRule,
    ClassificationResult,
    classify_comic,
    clean_comic_title,
    default_category_rules,
    extract_author,
    extract_series_name,
    extract_tags,
    get_category_names,
    load_category_rules,
    resolve_target_dir,
    save_category_rules,
)
from src.library import ComicLibrary, ComicNotFoundError
from src.packager import organize_and_package
from src.shortcut import (
    DEFAULT_SHORTCUT_DESCRIPTION,
    DEFAULT_SHORTCUT_NAME,
    create_desktop_shortcut,
    inspect_shortcut,
)


def _make_img(path: Path, size: tuple[int, int] = (400, 600), color: tuple[int, ...] = (120, 160, 220), mode: str = "RGB") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new(mode, size, color)
    im.save(path)
    im.close()
    return path


def _make_cbz(
    cbz_path: Path,
    page_names: list[str],
    *,
    comic_info_xml: str | None = None,
    img_size: tuple[int, int] = (300, 450),
) -> Path:
    cbz_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        with zipfile.ZipFile(cbz_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for idx, name in enumerate(page_names):
                p = tmp_dir / f"img_{idx}{Path(name).suffix or '.jpg'}"
                _make_img(p, size=img_size, color=((idx * 37) % 255, 100, 180))
                zf.write(p, arcname=name)
            if comic_info_xml:
                zf.writestr("ComicInfo.xml", comic_info_xml.encode("utf-8"))
    return cbz_path


class TestCategorizer(unittest.TestCase):
    def test_webtoon_full_color_category_and_series(self) -> None:
        res = classify_comic(
            title="【韩漫】漂亮干姐姐 第28话 全彩条漫",
            caption="#韩漫 #无删减 #Toomics\n作者：金老师",
            channel="webtoon_daily",
            page_count=65,
        )
        self.assertEqual(res.category, "全彩条漫")
        self.assertEqual(res.series_name, "漂亮干姐姐")
        self.assertEqual(res.author, "金老师")
        self.assertIn("韩漫", res.tags)
        self.assertIn("无删减", res.tags)
        self.assertGreater(res.confidence, 0.7)

        res2 = classify_comic(title="Lezhin Exclusive Webtoon Ch.05", page_count=40)
        self.assertEqual(res2.category, "全彩条漫")
        self.assertEqual(res2.series_name, "Lezhin Exclusive Webtoon")

        # Channel-only signal fallback when title has no keywords
        res_chan = classify_comic(title="周末新作", channel="韩漫条漫精选", page_count=30)
        self.assertEqual(res_chan.category, "全彩条漫")

    def test_doujinshi_keywords_and_bracket_rule(self) -> None:
        res = classify_comic(
            title="(C104) [白玉亭 (しろたま)] 蔚蓝档案午后时光 [中国翻訳]",
            caption="#同人 #碧蓝档案 #C104",
            page_count=32,
        )
        self.assertEqual(res.category, "同人本")
        self.assertEqual(res.author, "しろたま")
        self.assertEqual(res.circle, "白玉亭")
        self.assertIn("同人", res.tags)

        # Pure [Circle (Author)] with <= 90 pages classifies as 同人本 even without explicit keywords
        res_bracket = classify_comic(
            title="[Pink Club (Yamada Taro)] Summer Memories [Digital]",
            page_count=44,
        )
        self.assertEqual(res_bracket.category, "同人本")
        self.assertEqual(res_bracket.author, "Yamada Taro")
        self.assertEqual(res_bracket.circle, "Pink Club")

        # Same [Circle (Author)] with > 90 pages and no doujin keywords falls through to 单行本
        res_thick = classify_comic(
            title="[Pink Club (Yamada Taro)] Complete Anthology Story",
            page_count=160,
        )
        self.assertEqual(res_thick.category, "单行本")

        # Comiket / FGO / COMIC1 / 例大祭
        for sample in (
            "COMIC1☆23 新刊",
            "例大祭 幻想乡日常",
            "FGO 迦勒底物语",
            "原神 稻妻外传",
            "崩坏 星穹铁道小剧场",
            "舰队Collection 镇守府日记",
            "C99 限量本",
        ):
            r = classify_comic(title=sample, page_count=28)
            self.assertEqual(r.category, "同人本", f"Expected 同人本 for {sample!r}, got {r}")

    def test_artbook_cg_category(self) -> None:
        for sample in (
            "画师个人画集 2024 设定集",
            "Pixiv Fanbox 2024-08 插画图集",
            "原神 雷电将军 CG包 图包",
            "Fantia 会员限定写真 Cosplay",
            "Official Artbook Vol Collection",
        ):
            r = classify_comic(title=sample, page_count=50)
            self.assertEqual(r.category, "图集画册", f"Expected 图集画册 for {sample!r}, got {r}")

        # ASCII word boundary: 'CG' must not match inside 'McGuffin'
        r_non_cg = classify_comic(title="McGuffin Adventure", page_count=0)
        self.assertEqual(r_non_cg.category, "未分类")

    def test_serialized_manga_and_series_extraction(self) -> None:
        cases = [
            ("【汉化】电锯人 第155话", "电锯人"),
            ("海贼王 第1100话 谢谢你父亲", "海贼王"),
            ("葬送的芙莉莲 120话", "葬送的芙莉莲"),
            ("进击的巨人 Vol.34", "进击的巨人"),
            ("Solo Leveling EP.179", "Solo Leveling"),
            ("[藤本树] 炎拳 Ch.42 [中文]", "炎拳"),
            ("鬼灭之刃 第一卷 残酷", "鬼灭之刃"),
            ("更新至第45话 咒术回战", "咒术回战"),
        ]
        for title, expected_series in cases:
            res = classify_comic(title=title, page_count=22)
            self.assertEqual(res.category, "连载漫画", f"Failed category for {title!r}: {res}")
            self.assertEqual(res.series_name, expected_series, f"Failed series for {title!r}: {res}")

    def test_tankobon_short_and_uncategorized_boundaries(self) -> None:
        # Keyword tankobon
        res_tk = classify_comic(title="怪物 完全版 全一册 单行本 完结", page_count=40)
        self.assertEqual(res_tk.category, "单行本")
        self.assertIsNone(res_tk.series_name)

        # Page count >= 100 fallback (even with weak 汉化 tag!)
        res_pages_tk = classify_comic(title="【汉化】无名大长篇", page_count=180)
        self.assertEqual(res_pages_tk.category, "单行本")

        # Keyword short manga
        res_short_kw = classify_comic(title="春日午后 短篇漫画", page_count=0)
        self.assertEqual(res_short_kw.category, "短篇漫画")

        # Page count 1..80 fallback
        res_short_pg = classify_comic(title="无关键词作品", page_count=36)
        self.assertEqual(res_short_pg.category, "短篇漫画")

        # Uncategorized when 0 pages or 81..99 pages with no matching keywords
        res_uncat_0 = classify_comic(title="Mystery Title", page_count=0)
        self.assertEqual(res_uncat_0.category, "未分类")

        res_uncat_88 = classify_comic(title="Mystery Title", page_count=88)
        self.assertEqual(res_uncat_88.category, "未分类")

    def test_metadata_extraction_helpers(self) -> None:
        # Explicit author/artist in caption
        author, circle = extract_author("电锯人 第155话", "作者：藤本树 / 汉化：个人")
        self.assertEqual(author, "藤本树")
        self.assertIsNone(circle)

        author2, _ = extract_author("画集2024", "画师：@mika_pikazo\n#画集")
        self.assertEqual(author2, "mika_pikazo")

        # Non-author bracket ignored
        author3, _ = extract_author("[中国翻訳] [无修] 某作品", "")
        self.assertIsNone(author3)

        # Single author bracket accepted
        author4, _ = extract_author("[石恵] 秘汤物语", "")
        self.assertEqual(author4, "石恵")

        # Tags from #hashtags and 【...】 (with slash split)
        tags = extract_tags("【全彩/无修】测试标题 #韩漫 #条漫", "【汉化】 #全彩 https://t.me/abc/1")
        self.assertEqual(tags, ["韩漫", "条漫", "全彩", "无修", "汉化"])

        # Clean title strips URLs, hashtags, and 标题： prefix
        ct = clean_comic_title("", "#韩漫 #完结\n标题：测试:漫画/第一话 #测试\nhttps://t.me/a/1")
        self.assertEqual(ct, "测试 漫画 第一话")

    def test_custom_categories_json_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proj_root = tmp_path / "proj"
            lib_root = tmp_path / "lib"
            proj_root.mkdir()
            lib_root.mkdir()

            # Save default + custom category in project root
            rules = default_category_rules()
            rules.append(CategoryRule(name="机甲科幻", keywords=["高达", "机甲"], priority=98))
            save_category_rules(proj_root / "categories.json", rules)

            loaded_proj = load_category_rules(project_root=proj_root)
            self.assertIn("机甲科幻", [r.name for r in loaded_proj])
            res1 = classify_comic(title="机动战士高达 外传", project_root=proj_root)
            self.assertEqual(res1.category, "机甲科幻")

            # Library root simple-dict override takes precedence over project root
            (lib_root / "categories.json").write_text(
                json.dumps({"美食番外": ["料理", "拉面"]}, ensure_ascii=False),
                encoding="utf-8",
            )
            res2 = classify_comic(title="深夜拉面料理物语", project_root=proj_root, library_root=lib_root)
            self.assertEqual(res2.category, "美食番外")
            names = get_category_names(project_root=proj_root, library_root=lib_root)
            self.assertIn("美食番外", names)
            self.assertEqual(names[-1], "未分类")

    def test_resolve_target_dir_all_four_modes(self) -> None:
        root = Path("library").resolve()

        # 1. smart mode with series_name
        cls_serial = ClassificationResult(
            category="连载漫画",
            series_name="电锯人:第二部?",
            author="藤本树",
            clean_title="电锯人 第155话",
        )
        p_smart_series = resolve_target_dir(root, cls_serial, mode="smart", channel="manga_ch")
        self.assertEqual(p_smart_series, root / "连载漫画" / "电锯人 第二部")

        # smart mode without series_name
        cls_plain = ClassificationResult(category="同人本", author=None, clean_title="测试本")
        p_smart_plain = resolve_target_dir(root, cls_plain, mode="smart", channel="doujin_ch")
        self.assertEqual(p_smart_plain, root / "同人本")

        # 2. channel mode
        p_chan = resolve_target_dir(root, cls_serial, mode="channel", channel="my:chan/name")
        self.assertEqual(p_chan, root / "my chan name")

        # 3. author mode (with author & missing author fallback)
        p_author = resolve_target_dir(root, cls_serial, mode="author", channel="manga_ch")
        self.assertEqual(p_author, root / "藤本树")

        p_no_author = resolve_target_dir(root, cls_plain, mode="author", channel="doujin_ch")
        self.assertEqual(p_no_author, root / "未署名")

        # 4. month mode (deterministic timestamp: 2025-07-15)
        ts = time.mktime((2025, 7, 15, 12, 0, 0, 0, 0, -1))
        p_month = resolve_target_dir(root, cls_serial, mode="month", channel="manga_ch", timestamp=ts)
        self.assertEqual(p_month, root / "2025-07")

    def test_anime_video_and_novel_categories(self) -> None:
        # Built-in category list contains all 3 new media categories plus all 7 comic categories
        for expected_cat in ("动漫番剧", "视频影视", "电子小说", "全彩条漫", "同人本", "图集画册", "连载漫画", "单行本", "短篇漫画", "未分类"):
            self.assertIn(expected_cat, DEFAULT_CATEGORY_NAMES)
        self.assertEqual(DEFAULT_CATEGORY_NAMES[-1], "未分类")

        # 1. Anime series with S01E01 / EP01 / 第X集 / OVA / BDRip / 字幕组
        res_anime = classify_comic(
            title="[字幕组] 葬送的芙莉莲 S01E05 1080P BDRip.mkv",
            caption="#新番 #动漫 #熟肉",
            video_count=1,
            page_count=0,
        )
        self.assertEqual(res_anime.category, "动漫番剧")
        self.assertEqual(res_anime.content_type, "anime")
        self.assertEqual(res_anime.series_name, "葬送的芙莉莲")
        self.assertIsNone(res_anime.author)  # 字幕组 must NOT be extracted as author

        res_anime_ep = classify_comic(title="鬼灭之刃 第01集 2160P 4K 动画", video_count=1)
        self.assertEqual(res_anime_ep.category, "动漫番剧")
        self.assertEqual(res_anime_ep.series_name, "鬼灭之刃")
        self.assertEqual(res_anime_ep.content_type, "anime")

        # Video + anime keyword beats comic franchise keywords (e.g. 蔚蓝档案 in 同人本)
        res_3d = classify_comic(title="蔚蓝档案 3D动画 OVA.mp4", video_count=1, page_count=0)
        self.assertEqual(res_3d.category, "动漫番剧")
        self.assertEqual(res_3d.content_type, "anime")

        # media_profile="video" boosts anime signals too
        res_prof = classify_comic(title="某异世界物语 EP08", caption="#番剧 #新番", media_profile="video")
        self.assertEqual(res_prof.category, "动漫番剧")
        self.assertEqual(res_prof.series_name, "某异世界物语")

        # 2. General videos & pure-video auto-match (NEVER falls back to 短篇漫画/单行本)
        res_vid_kw = classify_comic(title="夏日旅行实拍 短视频剪辑.mp4", video_count=1, page_count=0)
        self.assertEqual(res_vid_kw.category, "视频影视")
        self.assertEqual(res_vid_kw.content_type, "video")

        res_vid_auto = classify_comic(title="无关键词标题", video_count=3, page_count=0)
        self.assertEqual(res_vid_auto.category, "视频影视")
        self.assertEqual(res_vid_auto.content_type, "video")

        res_vid_only_mp4 = classify_comic(title="海边日落.mp4", page_count=0)
        self.assertEqual(res_vid_only_mp4.category, "视频影视")
        self.assertEqual(res_vid_only_mp4.content_type, "video")

        # 3. Novels & pure-novel auto-match (NEVER falls back to 短篇漫画)
        res_nov_kw = classify_comic(
            title="诡秘之主 第一卷 小丑 完本 轻小说.epub",
            caption="#小说 #玄幻",
            novel_count=1,
            page_count=0,
        )
        self.assertEqual(res_nov_kw.category, "电子小说")
        self.assertEqual(res_nov_kw.content_type, "novel")
        self.assertEqual(res_nov_kw.series_name, "诡秘之主")

        res_nov_auto = classify_comic(title="无关键词作品", novel_count=2, page_count=0)
        self.assertEqual(res_nov_auto.category, "电子小说")
        self.assertEqual(res_nov_auto.content_type, "novel")

        res_nov_short = classify_comic(title="春日短篇小说合集.txt", novel_count=1, page_count=0)
        self.assertEqual(res_nov_short.category, "电子小说")
        self.assertEqual(res_nov_short.content_type, "novel")

        # 4. Mixed content (both comic pages and videos)
        res_mixed = classify_comic(
            title="海贼王 第1100话",
            page_count=20,
            video_count=1,
            media_types=["image", "video"],
        )
        self.assertEqual(res_mixed.content_type, "mixed")
        self.assertEqual(res_mixed.to_dict()["content_type"], "mixed")


class TestComicLibrary(unittest.TestCase):
    def test_init_wal_mode_and_dedup_record_with_thumbnails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib_root = Path(tmp) / "TG_Comics"
            lib = ComicLibrary(lib_root)

            self.assertTrue(lib_root.is_dir())
            self.assertTrue((lib_root / "_thumbs").is_dir())
            self.assertTrue((lib_root / "_library.db").is_file())

            # Verify WAL journal mode
            conn = sqlite3.connect(str(lib.db_path))
            try:
                mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
                self.assertEqual(str(mode).lower(), "wal")
            finally:
                conn.close()

            # Create comic folder with RGBA cover + 2 pages + CBZ
            folder = lib_root / "连载漫画" / "电锯人" / "电锯人 第155话"
            _make_img(folder / "000_cover.png", size=(800, 1200), color=(255, 80, 80, 200), mode="RGBA")
            _make_img(folder / "001.jpg", size=(800, 1200), color=(80, 200, 80))
            _make_img(folder / "002.jpg", size=(800, 1200), color=(80, 80, 220))
            cbz = _make_cbz(lib_root / "连载漫画" / "电锯人" / "电锯人 第155话.cbz", ["000_cover.jpg", "001.jpg", "002.jpg"])

            cls_res = classify_comic(title="电锯人 第155话", caption="作者：藤本树 #热血 #连载", page_count=2)
            rec1 = lib.record_comic(
                title="电锯人 第155话",
                chat="Manga_Chan",
                post_id=12345,
                source_url="https://t.me/Manga_Chan/12345",
                folder_path=folder,
                cbz_path=cbz,
                classification=cls_res,
            )

            self.assertEqual(rec1.category, "连载漫画")
            self.assertEqual(rec1.series_name, "电锯人")
            self.assertEqual(rec1.author, "藤本树")
            self.assertEqual(rec1.page_count, 2)
            self.assertEqual(rec1.cover_count, 1)
            self.assertGreater(rec1.total_bytes, 0)

            # Verify thumbnail generated <= 360x500 RGB JPEG
            assert rec1.thumb_path is not None
            thumb = Path(rec1.thumb_path)
            self.assertTrue(thumb.is_file())
            with Image.open(thumb) as im:
                self.assertEqual(im.format, "JPEG")
                self.assertEqual(im.mode, "RGB")
                self.assertLessEqual(im.width, 360)
                self.assertLessEqual(im.height, 500)

            # Case-insensitive & @-prefixed source lookup
            found = lib.find_by_source("@manga_chan", 12345)
            assert found is not None
            self.assertEqual(found.id, rec1.id)

            # Upsert same (chat, post_id) preserves id & created_at without duplicating
            pdf = lib_root / "连载漫画" / "电锯人" / "电锯人 第155话.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake pdf content")
            rec2 = lib.record_comic(
                title="电锯人 第155话 (重制)",
                chat="manga_chan",
                post_id=12345,
                folder_path=folder,
                cbz_path=cbz,
                pdf_path=pdf,
                category="连载漫画",
            )
            self.assertEqual(rec2.id, rec1.id)
            self.assertEqual(rec2.created_at, rec1.created_at)
            self.assertEqual(rec2.title, "电锯人 第155话 (重制)")
            self.assertEqual(len(lib.list_comics()), 1)

            # Ultra-tall Webtoon strip thumbnail cropping test
            webtoon_dir = lib_root / "全彩条漫" / "长条测试"
            _make_img(webtoon_dir / "001.jpg", size=(600, 4800), color=(40, 120, 200))
            wt_rec = lib.record_comic(title="长条测试", category="全彩条漫", folder_path=webtoon_dir)
            assert wt_rec.thumb_path is not None
            with Image.open(wt_rec.thumb_path) as im:
                # Cropped top 600x900 -> scaled to ~333x500 instead of microscopic 62x500 sliver!
                self.assertGreater(im.width, 250)
                self.assertLessEqual(im.height, 500)

    def test_list_filter_sort_and_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = ComicLibrary(Path(tmp) / "TG_Comics")

            lib.record_comic(
                title="Alpha 漫画",
                category="连载漫画",
                author="作者A",
                series_name="系列A",
                tags=["热血", "冒险"],
                page_count=20,
                total_bytes=1000,
            )
            time.sleep(0.02)
            lib.record_comic(
                title="Beta 同人",
                category="同人本",
                author="作者B",
                tags=["C104", "原神"],
                page_count=45,
                total_bytes=5000,
            )
            time.sleep(0.02)
            lib.record_comic(
                title="Gamma 画集",
                category="图集画册",
                author="作者A",
                tags=["Pixiv"],
                page_count=100,
                total_bytes=3000,
            )

            # Sort checks
            self.assertEqual([c.title for c in lib.list_comics(sort="newest")], ["Gamma 画集", "Beta 同人", "Alpha 漫画"])
            self.assertEqual([c.title for c in lib.list_comics(sort="oldest")], ["Alpha 漫画", "Beta 同人", "Gamma 画集"])
            self.assertEqual([c.title for c in lib.list_comics(sort="title")], ["Alpha 漫画", "Beta 同人", "Gamma 画集"])
            self.assertEqual([c.title for c in lib.list_comics(sort="pages")], ["Gamma 画集", "Beta 同人", "Alpha 漫画"])
            self.assertEqual([c.title for c in lib.list_comics(sort="size")], ["Beta 同人", "Gamma 画集", "Alpha 漫画"])

            # Category + query filters
            self.assertEqual(len(lib.list_comics(category="同人本")), 1)
            self.assertEqual(len(lib.list_comics(query="作者A")), 2)
            self.assertEqual(len(lib.list_comics(query="作者A 热血")), 1)
            self.assertEqual(len(lib.list_comics(query="C104")), 1)

            # Stats
            stats = {s["category"]: s for s in lib.category_stats()}
            self.assertEqual(stats["同人本"]["count"], 1)
            self.assertEqual(stats["同人本"]["total_bytes"], 5000)
            summary = lib.library_summary()
            self.assertEqual(summary["total_comics"], 3)
            self.assertEqual(summary["total_bytes"], 9000)

    def test_move_comic_category_and_collision_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib_root = Path(tmp) / "TG_Comics"
            lib = ComicLibrary(lib_root)

            # Comic 1 in 未分类 with folder + cbz + pdf
            src_dir = lib_root / "未分类"
            f1 = src_dir / "示例漫画"
            _make_img(f1 / "001.jpg")
            c1 = _make_cbz(src_dir / "示例漫画.cbz", ["001.jpg"])
            p1 = src_dir / "示例漫画.pdf"
            p1.write_bytes(b"%PDF-1.4 one")

            rec1 = lib.record_comic(
                title="示例漫画",
                category="未分类",
                folder_path=f1,
                cbz_path=c1,
                pdf_path=p1,
            )

            # Pre-create a colliding item in target category 单行本!
            collide_dir = lib_root / "单行本"
            _make_img(collide_dir / "示例漫画" / "001.jpg")
            _make_cbz(collide_dir / "示例漫画.cbz", ["001.jpg"])

            moved = lib.move_comic_category(rec1.id, "单行本")
            self.assertEqual(moved.category, "单行本")
            assert moved.folder_path and moved.cbz_path and moved.pdf_path

            # All 3 moved cleanly with aligned `_2` suffix and no overwrite!
            self.assertEqual(Path(moved.folder_path).name, "示例漫画_2")
            self.assertEqual(Path(moved.cbz_path).name, "示例漫画_2.cbz")
            self.assertEqual(Path(moved.pdf_path).name, "示例漫画_2.pdf")
            self.assertTrue(Path(moved.folder_path).is_dir())
            self.assertTrue(Path(moved.cbz_path).is_file())
            self.assertTrue(Path(moved.pdf_path).is_file())

            # Original files are gone, colliding files untouched, empty old category cleaned up
            self.assertFalse(f1.exists())
            self.assertFalse(c1.exists())
            self.assertFalse(p1.exists())
            self.assertTrue((collide_dir / "示例漫画" / "001.jpg").is_file())
            self.assertFalse(src_dir.exists())

            # Non-existent comic raises ComicNotFoundError (subclass of KeyError)
            with self.assertRaises(ComicNotFoundError):
                lib.move_comic_category("nonexistent", "同人本")

    def test_delete_comic_and_outside_root_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lib_root = tmp_path / "TG_Comics"
            outside_dir = tmp_path / "outside_precious"
            lib = ComicLibrary(lib_root)

            # 1. DB-only delete preserves files inside library_root
            f1 = lib_root / "短篇漫画" / "保留文件测试"
            _make_img(f1 / "001.jpg")
            r1 = lib.record_comic(title="保留文件测试", category="短篇漫画", folder_path=f1)
            self.assertTrue(lib.delete_comic(r1.id, delete_files=False))
            self.assertIsNone(lib.get_comic(r1.id))
            self.assertTrue(f1.is_dir())

            # 2. Delete with delete_files=True removes files inside library_root & empty parent
            f2 = lib_root / "同人本" / "彻底删除测试"
            _make_img(f2 / "001.jpg")
            c2 = _make_cbz(lib_root / "同人本" / "彻底删除测试.cbz", ["001.jpg"])
            r2 = lib.record_comic(title="彻底删除测试", category="同人本", folder_path=f2, cbz_path=c2)
            assert r2.thumb_path is not None
            thumb2 = Path(r2.thumb_path)
            self.assertTrue(thumb2.is_file())

            self.assertTrue(lib.delete_comic(r2.id, delete_files=True))
            self.assertFalse(f2.exists())
            self.assertFalse(c2.exists())
            self.assertFalse(thumb2.exists())
            self.assertFalse((lib_root / "同人本").exists())

            # 3. Safety guard: NEVER delete files outside library_root!
            _make_img(outside_dir / "001.jpg")
            r3 = lib.record_comic(title="外部目录测试", category="未分类", folder_path=outside_dir)
            self.assertTrue(lib.delete_comic(r3.id, delete_files=True))
            self.assertTrue((outside_dir / "001.jpg").is_file())

            self.assertFalse(lib.delete_comic("missing_id"))

    def test_scan_library_and_auto_organize_uncategorized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib_root = Path(tmp) / "TG_Comics"
            lib = ComicLibrary(lib_root)

            # 1. Already categorized serialized comic (folder + sibling CBZ)
            ser_folder = lib_root / "连载漫画" / "海贼王" / "海贼王 第1100话"
            _make_img(ser_folder / "000_cover.jpg")
            _make_img(ser_folder / "001.jpg")
            _make_img(ser_folder / "002.jpg")
            _make_cbz(lib_root / "连载漫画" / "海贼王" / "海贼王 第1100话.cbz", ["000_cover.jpg", "001.jpg", "002.jpg"])

            # 2. CBZ-only comic in 同人本 with ComicInfo.xml
            comic_xml = (
                "<ComicInfo>"
                "<Title>碧蓝档案同人</Title>"
                "<Writer>白玉</Writer>"
                "<Genre>同人本</Genre>"
                "<Tags>C104, 碧蓝档案</Tags>"
                "<Web>https://t.me/test/99</Web>"
                "</ComicInfo>"
            )
            _make_cbz(lib_root / "同人本" / "ba_c104.cbz", ["000_cover.jpg", "001.jpg", "002.jpg"], comic_info_xml=comic_xml)

            # 3. Uncategorized webtoon sitting directly at library_root
            root_wt = lib_root / "【韩漫】全彩恋爱 第05话"
            _make_img(root_wt / "001.jpg")
            _make_img(root_wt / "002.jpg")

            # 4. Uncategorized serialized comic sitting in 未分类
            uncat_ser = lib_root / "未分类" / "葬送的芙莉莲 第120话"
            _make_img(uncat_ser / "001.jpg")

            # 5. Truly unclassifiable comic sitting in 未分类 (0 images? No, put PDF only so 0 image pages)
            (lib_root / "未分类" / "MysteryBook.pdf").write_bytes(b"%PDF-1.4 mystery")

            # Hidden dir should be ignored
            _make_img(lib_root / ".hidden_dir" / "001.jpg")

            scan1 = lib.scan_library()
            self.assertEqual(scan1["added"], 5)
            self.assertEqual(scan1["total"], 5)

            # Verify ComicInfo.xml parsed on CBZ-only comic
            ba_matches = lib.list_comics(query="白玉")
            self.assertEqual(len(ba_matches), 1)
            self.assertEqual(ba_matches[0].title, "碧蓝档案同人")
            self.assertEqual(ba_matches[0].source_url, "https://t.me/test/99")
            self.assertEqual(ba_matches[0].page_count, 2)
            self.assertEqual(ba_matches[0].cover_count, 1)

            # Re-scanning is idempotent (no duplicates!)
            scan2 = lib.scan_library()
            self.assertEqual(scan2["added"], 0)
            self.assertEqual(scan2["total"], 5)

            # Dry run auto-organize previews without moving
            dry = lib.auto_organize_uncategorized(dry_run=True)
            self.assertEqual(dry["checked"], 3)
            self.assertEqual(dry["moved"], 2)
            self.assertEqual(dry["unchanged"], 1)
            self.assertTrue(root_wt.is_dir())

            # Real auto-organize relocates root webtoon & 未分类 serialized chapter into proper dirs!
            org = lib.auto_organize_uncategorized()
            self.assertEqual(org["moved"], 2)
            self.assertEqual(org["unchanged"], 1)
            self.assertEqual(org["errors"], [])
            self.assertFalse(root_wt.exists())
            self.assertTrue((lib_root / "全彩条漫" / "全彩恋爱" / "【韩漫】全彩恋爱 第05话").is_dir())
            self.assertTrue((lib_root / "连载漫画" / "葬送的芙莉莲" / "葬送的芙莉莲 第120话").is_dir())

    def test_get_comic_pages_folder_and_cbz_reader(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib_root = Path(tmp) / "TG_Comics"
            lib = ComicLibrary(lib_root)

            # 1. Folder comic with natural ordering (cover first, then 1, 2, 10)
            folder = lib_root / "短篇漫画" / "自然排序测试"
            for name in ("10.jpg", "2.png", "1.jpg", "000_cover.jpg"):
                _make_img(folder / name, size=(120, 180))
            (folder / "notes.txt").write_text("ignore me", encoding="utf-8")

            rec_folder = lib.record_comic(title="自然排序测试", category="短篇漫画", folder_path=folder)
            pages = lib.get_comic_pages(rec_folder.id)
            self.assertEqual([p.name for p in pages], ["000_cover.jpg", "1.jpg", "2.png", "10.jpg"])
            self.assertEqual(lib.list_comic_page_names(rec_folder.id), ["000_cover.jpg", "1.jpg", "2.png", "10.jpg"])

            raw_res = lib.read_comic_page_bytes(rec_folder.id, 2)
            assert raw_res is not None
            self.assertEqual(raw_res[1], "image/png")
            self.assertGreater(len(raw_res[0]), 50)

            # 2. CBZ-only comic extracted into _cache/reader/<id> and cached across calls
            cbz = _make_cbz(
                lib_root / "同人本" / "cbz_reader.cbz",
                ["page_10.jpg", "page_2.webp", "000_cover.jpg", "page_1.jpg"],
                comic_info_xml="<ComicInfo><Title>CBZ Reader</Title></ComicInfo>",
            )
            rec_cbz = lib.record_comic(title="CBZ Reader", category="同人本", cbz_path=cbz)
            self.assertEqual(
                lib.list_comic_page_names(rec_cbz.id),
                ["000_cover.jpg", "page_1.jpg", "page_2.webp", "page_10.jpg"],
            )

            cbz_pages_1 = lib.get_comic_pages(rec_cbz.id)
            self.assertEqual(len(cbz_pages_1), 4)
            self.assertTrue(all(p.is_file() for p in cbz_pages_1))
            self.assertTrue(cbz_pages_1[0].name.startswith("000_cover"))

            # Second call hits cache identically
            cbz_pages_2 = lib.get_comic_pages(rec_cbz.id)
            self.assertEqual(cbz_pages_1, cbz_pages_2)

            # Direct byte streaming from CBZ
            cbz_page_bytes = lib.read_comic_page_bytes(rec_cbz.id, 2)
            assert cbz_page_bytes is not None
            self.assertEqual(cbz_page_bytes[1], "image/webp")
            self.assertIsNone(lib.read_comic_page_bytes(rec_cbz.id, 99))

            # Scan ignores `_cache` extracted reader files!
            scan_after = lib.scan_library()
            self.assertEqual(scan_after["added"], 0)
            self.assertEqual(scan_after["total"], 2)

            # 3. Nested multi-chapter CBZ preserves natural chapter + cover ordering
            nested_cbz = _make_cbz(
                lib_root / "连载漫画" / "nested_chapters.cbz",
                ["ch10/1.jpg", "ch2/1.jpg", "ch2/000_cover.jpg", "ch1/2.jpg", "ch1/1.jpg", "ch1/000_cover.jpg"],
            )
            rec_nested = lib.record_comic(title="Nested CBZ", category="连载漫画", cbz_path=nested_cbz)
            nested_pages = lib.get_comic_pages(rec_nested.id)
            self.assertEqual(len(nested_pages), 6)
            self.assertEqual(
                [p.name for p in nested_pages],
                ["000_cover.jpg", "002_1.jpg", "003_2.jpg", "004_000_cover.jpg", "005_1.jpg", "006_1.jpg"],
            )

    def test_update_comic_ensure_thumbnail_series_move_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib_root = Path(tmp) / "TG_Comics"
            lib = ComicLibrary(lib_root)

            f = lib_root / "未分类" / "海贼王 第1101话"
            _make_img(f / "001.jpg")
            rec = lib.record_comic(
                title="海贼王 第1101话",
                category="未分类",
                series_name="海贼王",
                folder_path=f,
            )

            # Move to 连载漫画 preserves series subfolder automatically
            moved_ser = lib.move_comic_category(rec.id, "连载漫画")
            assert moved_ser.folder_path is not None
            self.assertEqual(Path(moved_ser.folder_path), (lib_root / "连载漫画" / "海贼王" / "海贼王 第1101话").resolve())

            # Update metadata + attach generated PDF
            pdf = Path(moved_ser.folder_path).parent / "海贼王 第1101话.pdf"
            pdf.write_bytes(b"%PDF-1.4 generated")
            updated = lib.update_comic(rec.id, author="尾田荣一郎", tags=["热血", "航海"], pdf_path=pdf)
            self.assertEqual(updated.author, "尾田荣一郎")
            self.assertEqual(updated.tags, ["热血", "航海"])
            self.assertEqual(updated.pdf_path, str(pdf.resolve()))

            # Delete thumbnail externally and verify ensure_thumbnail regenerates it
            assert updated.thumb_path is not None
            Path(updated.thumb_path).unlink()
            self.assertFalse(Path(updated.thumb_path).exists())
            rebuilt = lib.ensure_thumbnail(rec.id)
            self.assertIsNotNone(rebuilt)
            assert rebuilt is not None
            self.assertTrue(rebuilt.is_file())

            # Move from 连载漫画 to 单行本 flattens out of series folder and cleans up empty dirs
            moved_tk = lib.move_comic_category(rec.id, "单行本")
            assert moved_tk.folder_path is not None and moved_tk.pdf_path is not None
            self.assertEqual(Path(moved_tk.folder_path).parent, (lib_root / "单行本").resolve())
            self.assertFalse((lib_root / "连载漫画").exists())

            # External deletion on disk + scan_library(prune_missing=True) cleans stale DB row
            import shutil
            shutil.rmtree(moved_tk.folder_path)
            Path(moved_tk.pdf_path).unlink()
            res_keep = lib.scan_library(prune_missing=False)
            self.assertEqual(res_keep["pruned"], 0)
            self.assertEqual(res_keep["total"], 1)
            res_prune = lib.scan_library(prune_missing=True)
            self.assertEqual(res_prune["pruned"], 1)
            self.assertEqual(res_prune["total"], 0)

    def test_thread_safety_concurrent_reads_and_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = ComicLibrary(Path(tmp) / "TG_Comics")
            errors: list[Exception] = []

            def worker(idx: int) -> None:
                try:
                    lib.record_comic(
                        title=f"并发测试漫画 第{idx}话",
                        chat="concurrent_chan",
                        post_id=1000 + idx,
                        category="连载漫画",
                        series_name="并发测试漫画",
                        page_count=20 + idx,
                        total_bytes=1024 * (idx + 1),
                    )
                    _ = lib.list_comics(query="并发")
                    _ = lib.category_stats()
                except Exception as exc:
                    errors.append(exc)

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(worker, range(24)))

            self.assertEqual(errors, [])
            self.assertEqual(len(lib.list_comics()), 24)

    def test_schema_migration_from_legacy_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib_root = Path(tmp) / "TG_Comics"
            lib_root.mkdir(parents=True)
            db_path = lib_root / "_library.db"

            # Create legacy DB schema lacking content_type, video_count, novel_count
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    """
                    CREATE TABLE comics (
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
                conn.execute(
                    """
                    INSERT INTO comics (
                        id, chat, post_id, title, category, page_count, created_at, updated_at
                    ) VALUES ('legacy01', 'old_chan', 42, '旧版漫画记录', '短篇漫画', 18, 1000.0, 1000.0)
                    """
                )
                conn.commit()
            finally:
                conn.close()

            # Opening with updated ComicLibrary migrates cleanly without losing existing data
            lib = ComicLibrary(lib_root)
            legacy = lib.get_comic("legacy01")
            assert legacy is not None
            self.assertEqual(legacy.title, "旧版漫画记录")
            self.assertEqual(legacy.content_type, "comic")
            self.assertEqual(legacy.video_count, 0)
            self.assertEqual(legacy.novel_count, 0)

            vid_rec = lib.record_comic(
                title="新番测试 S01E01",
                category="动漫番剧",
                content_type="anime",
                video_count=1,
            )
            self.assertEqual(vid_rec.content_type, "anime")
            self.assertEqual(vid_rec.video_count, 1)

    def test_video_and_novel_library_indexing_streaming_and_reader(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lib_root = tmp_path / "TG_Comics"
            outside_dir = tmp_path / "outside_secret"
            lib = ComicLibrary(lib_root)

            # 1. Anime video folder under 动漫番剧/<series>/<ep>
            anime_dir = lib_root / "动漫番剧" / "葬送的芙莉莲" / "葬送的芙莉莲 第01集"
            _make_img(anime_dir / "000_cover.jpg", size=(320, 480))
            (anime_dir / "S01E01.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 100)
            (anime_dir / "S01E02.mkv").write_bytes(b"\x1a\x45\xdf\xa3" + b"1" * 120)

            # 2. Novel folder with UTF-8, GB18030/GBK, UTF-16, Markdown, and EPUB files
            novel_dir = lib_root / "电子小说" / "诡秘之主" / "诡秘之主全集"
            novel_dir.mkdir(parents=True)
            (novel_dir / "01_utf8.txt").write_bytes(("第一章 绯红\r\n痛！太痛了！\n" + "内容" * 30).encode("utf-8"))
            (novel_dir / "02_gbk.txt").write_bytes("第二章 情况\n这是一段GBK中文小说内容。".encode("gb18030"))
            (novel_dir / "03_utf16.txt").write_bytes("第三章 梅丽莎\nUTF-16编码测试。".encode("utf-16"))
            (novel_dir / "04_notes.md").write_text("# 设定集\n序列途径列表", encoding="utf-8-sig")
            (novel_dir / "05_book.epub").write_bytes(b"PK\x03\x04fake-epub")

            # 3. Uncategorized video & novel folders to test auto_organize_uncategorized
            uncat_vid = lib_root / "未分类" / "旅行vlog实拍"
            uncat_vid.mkdir(parents=True)
            (uncat_vid / "clip.mp4").write_bytes(b"fake-video-payload")

            uncat_nov = lib_root / "未分类" / "斗破苍穹 第一卷"
            uncat_nov.mkdir(parents=True)
            (uncat_nov / "vol1.txt").write_text("三十年河东，三十年河西！", encoding="utf-8")

            scan = lib.scan_library()
            self.assertEqual(scan["added"], 4)
            self.assertEqual(scan["total"], 4)

            # Verify anime record metadata & media_files
            animes = lib.list_comics(content_type="anime")
            self.assertEqual(len(animes), 1)
            anime_rec = animes[0]
            self.assertEqual(anime_rec.category, "动漫番剧")
            self.assertEqual(anime_rec.series_name, "葬送的芙莉莲")
            self.assertEqual(anime_rec.video_count, 2)
            self.assertEqual(anime_rec.cover_count, 1)
            self.assertEqual(anime_rec.page_count, 0)
            anime_dict = anime_rec.to_dict()
            self.assertEqual(anime_dict["content_type"], "anime")
            self.assertEqual(anime_dict["video_count"], 2)
            self.assertEqual(len(anime_dict["media_files"]), 2)

            anime_media = lib.list_media_files(anime_rec.id)
            self.assertEqual([m["name"] for m in anime_media], ["S01E01.mp4", "S01E02.mkv"])
            self.assertEqual(anime_media[0]["kind"], "video")
            self.assertEqual(anime_media[0]["mime"], "video/mp4")
            self.assertEqual(anime_media[1]["mime"], "video/x-matroska")
            self.assertEqual(anime_media[0]["index"], 0)
            self.assertEqual(anime_media[1]["index"], 1)

            stream_path = lib.get_media_file_path(anime_rec.id, 0)
            self.assertEqual(stream_path, (anime_dir / "S01E01.mp4").resolve())
            self.assertIsNone(lib.get_media_file_path(anime_rec.id, -1))
            self.assertIsNone(lib.get_media_file_path(anime_rec.id, 99))

            # Verify novel record, list_media_files, and read_novel_text across encodings & truncation
            novels = lib.list_comics(category="电子小说")
            self.assertEqual(len(novels), 1)
            nov_rec = novels[0]
            self.assertEqual(nov_rec.content_type, "novel")
            self.assertEqual(nov_rec.novel_count, 5)
            nov_files = lib.list_media_files(nov_rec.id)
            self.assertEqual(len(nov_files), 5)
            self.assertTrue(all(f["kind"] == "novel" for f in nov_files))

            t_utf8 = lib.read_novel_text(nov_rec.id, file_index=0, max_chars=15)
            assert t_utf8 is not None
            self.assertEqual(t_utf8["name"], "01_utf8.txt")
            self.assertEqual(t_utf8["encoding"], "utf-8")
            self.assertTrue(t_utf8["truncated"])
            self.assertEqual(t_utf8["returned_chars"], 15)
            self.assertIn("第一章 绯红\n痛！", t_utf8["text"])

            t_gbk = lib.read_novel_text(nov_rec.id, file_index=1)
            assert t_gbk is not None
            self.assertEqual(t_gbk["name"], "02_gbk.txt")
            self.assertIn("gb", t_gbk["encoding"].lower())
            self.assertFalse(t_gbk["truncated"])
            self.assertIn("GBK中文小说内容", t_gbk["text"])

            t_utf16 = lib.read_novel_text(nov_rec.id, file_index=2)
            assert t_utf16 is not None
            self.assertIn("UTF-16编码测试", t_utf16["text"])

            t_md = lib.read_novel_text(nov_rec.id, file_index=3)
            assert t_md is not None
            self.assertEqual(t_md["name"], "04_notes.md")
            self.assertIn("# 设定集", t_md["text"])

            # EPUB at index 4 is binary; text reader falls back only if index < len(text_entries), else returns None
            self.assertIsNone(lib.read_novel_text(nov_rec.id, file_index=4))

            # Security boundary: get_media_file_path and read_novel_text NEVER escape library_root!
            outside_dir.mkdir(parents=True)
            (outside_dir / "secret.txt").write_text("TOP SECRET", encoding="utf-8")
            outside_rec = lib.record_comic(
                title="外部路径测试",
                category="电子小说",
                folder_path=outside_dir,
            )
            self.assertIsNone(lib.get_media_file_path(outside_rec.id, 0))
            self.assertIsNone(lib.read_novel_text(outside_rec.id, 0))
            lib.delete_comic(outside_rec.id, delete_files=False)

            # Auto-organize relocates uncategorized video & novel folders accurately
            org = lib.auto_organize_uncategorized()
            self.assertEqual(org["moved"], 2)
            self.assertEqual(org["errors"], [])
            self.assertTrue((lib_root / "视频影视" / "旅行vlog实拍" / "clip.mp4").is_file())
            self.assertTrue((lib_root / "电子小说" / "斗破苍穹" / "斗破苍穹 第一卷" / "vol1.txt").is_file())

            # Summary includes video & novel totals
            summary = lib.library_summary()
            self.assertEqual(summary["total_videos"], 3)
            self.assertEqual(summary["total_novels"], 6)


class TestMultiMediaPackagerAndShortcut(unittest.TestCase):
    def test_video_only_and_novel_only_packaging_no_empty_cbz_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "out"

            # 1. Video-only with cover image + numbered episodes: no CBZ/PDF, placed directly in target_dir
            raw_cover = root / "vid_cover"
            raw_vid = root / "vid_comments"
            raw_cover.mkdir()
            raw_vid.mkdir()
            _make_img(raw_cover / "50_cover.jpg", size=(300, 420))
            (raw_vid / "100_葬送的芙莉莲_EP01.mp4").write_bytes(b"video-ep1-payload")
            (raw_vid / "101_葬送的芙莉莲_EP02.mkv").write_bytes(b"video-ep2-payload-longer")

            thumb_out = root / "vid_thumb.jpg"
            res_vid = organize_and_package(
                output_root=out_dir,
                title="葬送的芙莉莲 合集",
                post_id=50,
                comment_raw_dir=raw_vid,
                cover_raw_dir=raw_cover,
                make_cbz=True,
                make_pdf=True,
                keep_folder=False,  # Must still keep folder since videos exist!
                thumb_path=thumb_out,
            )
            self.assertIsNone(res_vid.cbz_path)
            self.assertIsNone(res_vid.pdf_path)
            self.assertFalse(res_vid.comic_info_written)
            self.assertEqual(res_vid.cover_count, 1)
            self.assertEqual(res_vid.image_count, 0)
            self.assertEqual(res_vid.video_count, 2)
            self.assertEqual(res_vid.novel_count, 0)
            self.assertEqual(res_vid.attachment_count, 0)
            self.assertGreater(res_vid.total_bytes, 0)
            self.assertEqual(res_vid.thumb_path, thumb_out)
            self.assertTrue(thumb_out.is_file())
            assert res_vid.folder_path is not None and res_vid.folder_path.is_dir()
            saved_names = sorted(p.name for p in res_vid.folder_path.iterdir() if p.is_file())
            self.assertEqual(saved_names, ["000_cover.jpg", "葬送的芙莉莲_EP01.mp4", "葬送的芙莉莲_EP02.mkv"])
            self.assertFalse((res_vid.folder_path / "附件").exists())

            # 2. Multiple unnumbered videos keep Telegram message-ID order via numeric prefix
            raw_unnum = root / "vid_unnum"
            raw_unnum.mkdir()
            (raw_unnum / "200_结尾片段.mp4").write_bytes(b"part-one")
            (raw_unnum / "201_开头片段.mp4").write_bytes(b"part-two")
            res_unnum = organize_and_package(
                output_root=out_dir,
                title="未编号多视频测试",
                post_id=200,
                comment_raw_dir=raw_unnum,
                make_cbz=True,
                make_pdf=False,
            )
            assert res_unnum.folder_path is not None
            self.assertEqual(
                [p.name for p in res_unnum.media_files],
                ["01_结尾片段.mp4", "02_开头片段.mp4"],
            )

            # 3. Novel-only download (TXT + EPUB): no CBZ/PDF, directly in target_dir
            raw_nov = root / "nov_comments"
            raw_nov.mkdir()
            (raw_nov / "300_星河传说.txt").write_text("第一章 启航", encoding="utf-8")
            res_nov = organize_and_package(
                output_root=out_dir,
                title="星河传说",
                post_id=300,
                comment_raw_dir=raw_nov,
                make_cbz=True,
                make_pdf=True,
                keep_folder=False,
            )
            self.assertIsNone(res_nov.cbz_path)
            self.assertIsNone(res_nov.pdf_path)
            self.assertEqual(res_nov.novel_count, 1)
            self.assertEqual(res_nov.video_count, 0)
            assert res_nov.folder_path is not None
            self.assertTrue((res_nov.folder_path / "星河传说.txt").is_file())

    def test_mixed_comic_video_novel_packaging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_mix = root / "mix_comments"
            out_dir = root / "out"
            raw_mix.mkdir()

            _make_img(raw_mix / "100_p1.jpg", size=(100, 140), color=(200, 60, 60))
            _make_img(raw_mix / "101_p2.png", size=(100, 140), color=(60, 200, 60))
            (raw_mix / "102_bonus_pv.mp4").write_bytes(b"pv-video-data")
            (raw_mix / "103_后记番外.txt").write_text("作者后记内容", encoding="utf-8")
            (raw_mix / "104_extra.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)

            res = organize_and_package(
                output_root=out_dir,
                title="混合资源测试",
                post_id=100,
                comment_raw_dir=raw_mix,
                make_cbz=True,
                make_pdf=True,
                keep_folder=False,  # Folder kept because videos/novels/attachments exist!
            )
            self.assertEqual(res.image_count, 2)
            self.assertEqual(res.video_count, 1)
            self.assertEqual(res.novel_count, 1)
            self.assertEqual(res.attachment_count, 1)
            self.assertEqual(len(res.media_files), 3)
            self.assertGreater(res.total_bytes, 0)
            assert res.cbz_path is not None and res.cbz_path.is_file()
            assert res.pdf_path is not None and res.pdf_path.is_file()
            assert res.folder_path is not None and res.folder_path.is_dir()
            self.assertTrue((res.folder_path / "001.jpg").is_file())
            self.assertTrue((res.folder_path / "002.png").is_file())
            self.assertTrue((res.folder_path / "视频" / "bonus_pv.mp4").is_file())
            self.assertTrue((res.folder_path / "小说" / "后记番外.txt").is_file())
            self.assertTrue((res.folder_path / "附件" / "extra.zip").is_file())

    def test_create_desktop_shortcut_and_multi_size_ico(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows-only shortcut (.lnk) creation test")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proj_dir = tmp_path / "tg-comic-dl"
            fake_desktop = tmp_path / "Desktop"
            proj_dir.mkdir()
            (proj_dir / "启动漫画下载器.bat").write_text("@echo off\r\n", encoding="utf-8")

            lnk_path = create_desktop_shortcut(
                proj_dir,
                desktop_dir=fake_desktop,
                force_icon=True,
            )
            self.assertTrue(lnk_path.is_file())
            self.assertEqual(lnk_path.name, f"{DEFAULT_SHORTCUT_NAME}.lnk")

            # Verify multi-size ICO header contains all 6 sizes (256/128/64/48/32/16)
            ico_path = proj_dir / "assets" / "app.ico"
            self.assertTrue(ico_path.is_file())
            ico_bytes = ico_path.read_bytes()
            reserved, ico_type, count = struct.unpack_from("<HHH", ico_bytes, 0)
            self.assertEqual((reserved, ico_type, count), (0, 1, 6))
            embedded_sizes = {
                (ico_bytes[6 + i * 16] or 256, ico_bytes[7 + i * 16] or 256)
                for i in range(count)
            }
            self.assertEqual(
                embedded_sizes,
                {(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)},
            )

            # Verify .lnk properties & UTF-8 Chinese metadata round-trip cleanly
            info = inspect_shortcut(lnk_path)
            self.assertEqual(Path(info["TargetPath"]).resolve(), (proj_dir / "启动漫画下载器.bat").resolve())
            self.assertEqual(Path(info["WorkingDirectory"]).resolve(), proj_dir.resolve())
            self.assertEqual(info["IconLocation"], f"{ico_path.resolve()},0")
            self.assertEqual(info["Description"], DEFAULT_SHORTCUT_DESCRIPTION)


if __name__ == "__main__":
    unittest.main(verbosity=2)
