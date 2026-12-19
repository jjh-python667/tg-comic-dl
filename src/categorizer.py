from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .parser import sanitize_filename
from .storage import write_json_atomic


DEFAULT_LIBRARY_ROOT = Path(r"E:\TG_Comics")

DEFAULT_CATEGORY_NAMES: Tuple[str, ...] = (
    "动漫番剧",
    "视频影视",
    "电子小说",
    "全彩条漫",
    "同人本",
    "图集画册",
    "连载漫画",
    "单行本",
    "短篇漫画",
    "未分类",
)

_COMIC_ONLY_CATEGORIES = {
    "全彩条漫",
    "同人本",
    "图集画册",
    "连载漫画",
    "单行本",
    "短篇漫画",
}

_MEDIA_NON_COMIC_CATEGORIES = {
    "动漫番剧",
    "视频影视",
    "电子小说",
}

CLASSIFICATION_MODES: Tuple[str, ...] = ("smart", "channel", "author", "month")

# Pre-compiled patterns for metadata extraction & structural classification
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_HASHTAG_RE = re.compile(r"#([^\s#\[\]【】\(\)（）,，;；。!！?？/\\]{1,30})")
_CJK_BRACKET_TAG_RE = re.compile(r"【([^【】]{1,40})】")
_TITLE_PREFIX_RE = re.compile(
    r"^(?:标题|名称|漫画名|作品名|书名|Title|Name)\s*[:：]\s*",
    re.IGNORECASE,
)

# Doujinshi `[Circle (Author)]` naming convention
_DOUJIN_CIRCLE_AUTHOR_RE = re.compile(
    r"\[\s*([^\]\[\(\)（）]{1,40}?)\s*[\(（]\s*([^\]\[\(\)（）]{1,40}?)\s*[\)）]\s*\]"
)

# Explicit author declarations in captions/titles
_EXPLICIT_AUTHOR_RE = re.compile(
    r"(?:^|[\s\|/，,；;【\[])"
    r"(?:作者|画师|畫師|绘师|繪師|作画|作畫|编绘|編繪|Author|Artist)"
    r"\s*[:：]\s*"
    r"([^\r\n#【】\]\[（\(）\)，,；;/|]{1,40})",
    re.IGNORECASE | re.MULTILINE,
)

# Leading `[Author]` bracket fallback (after skipping tags/event brackets)
_LEADING_EVENT_OR_TAG_RE = re.compile(
    r"^(?:[\(（][^\(\)（）]{1,30}[\)）]|【[^【】]{1,40}】)\s*"
)
_LEADING_SQUARE_BRACKET_RE = re.compile(r"^\[([^\[\]]{1,35})\]\s*(?=\S)")

# Serialized chapter / volume patterns
_CHAPTER_CJK_EXPLICIT_RE = re.compile(
    r"(?:更新至\s*)?第\s*"
    r"(?:\d+(?:\.\d+)?(?:\s*[-~～至到]\s*\d+(?:\.\d+)?)?|[一二三四五六七八九十百千两]+)"
    r"\s*(?:话|話|回|章|卷|集|册|冊|期)"
)
_CHAPTER_EN_EXPLICIT_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:Ch(?:apter)?|Vol(?:ume)?|Ep(?:isode)?)"
    r"\.?\s*\d+(?:\.\d+)?(?:\s*[-~～]\s*\d+(?:\.\d+)?)?"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_CHAPTER_CJK_BARE_NUM_RE = re.compile(
    r"(?:^|[\s\-_—–·:：])"
    r"0*\d{1,4}(?:\.\d+)?(?:\s*[-~～]\s*0*\d{1,4}(?:\.\d+)?)?"
    r"\s*(?:话|話|回|章|卷|集)"
    r"(?![A-Za-z0-9])"
)
_CHAPTER_PATTERNS: Tuple[re.Pattern[str], ...] = (
    _CHAPTER_CJK_EXPLICIT_RE,
    _CHAPTER_EN_EXPLICIT_RE,
    _CHAPTER_CJK_BARE_NUM_RE,
)

# Anime / TV episode patterns (kept separate from manga _CHAPTER_PATTERNS so S01E01/EP01/第X集 route to 动漫番剧)
_EPISODE_SE_RE = re.compile(
    r"(?<![A-Za-z0-9])S\d{1,2}E\d{1,3}(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_EPISODE_EP_NODOT_RE = re.compile(
    r"(?<![A-Za-z0-9])EP\d{2,3}(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_EPISODE_CJK_JI_RE = re.compile(
    r"第\s*(?:\d+(?:\s*[-~～至到]\s*\d+)?|[一二三四五六七八九十百千两]+)\s*集"
)
_SERIES_SPLIT_PATTERNS: Tuple[re.Pattern[str], ...] = (
    _EPISODE_SE_RE,
    _EPISODE_EP_NODOT_RE,
    *_CHAPTER_PATTERNS,
)

# Non-author bracket terms so `[中国翻訳]` or `[XX汉化组]` are not mistaken for authors
_NON_AUTHOR_SUBSTRINGS: Tuple[str, ...] = (
    "汉化", "漢化", "翻译", "翻譯", "翻訳", "嵌字", "修图", "修圖", "扫图", "掃圖",
    "校对", "校對", "润色", "潤色", "个人", "個人", "机翻", "機翻", "自购", "自購",
    "无修", "無修", "无删", "無刪", "无圣光", "去码", "去碼", "步兵", "骑兵", "修正",
    "全彩", "彩漫", "韩漫", "韓漫", "条漫", "條漫", "日漫", "国漫", "國漫", "美漫",
    "连载", "連載", "完结", "完結", "合集", "单行本", "單行本", "同人", "短篇",
    "图集", "圖集", "画集", "畫集", "画册", "畫冊", "设定集", "設定集", "写真",
    "中国", "中國", "中文", "简体", "簡體", "繁体", "繁體", "日文", "生肉", "熟肉",
    "dl版", "digital", "chinese", "english", "japanese", "decensored", "uncensored",
    "ongoing", "complete", "translated", "scan", "raw", "ai翻", "ai译", "cg",
    "comic1", "例大祭", "红楼梦", "pixiv", "fanbox", "fantia", "patreon",
    "webtoon", "toomics", "lezhin", "toptoon", "bomtoon",
    "字幕组", "字幕組", "1080p", "2160p", "720p", "4k", "bdrip", "webrip", "web-dl",
    "mp4", "mkv", "mov", "avi", "webm", "hevc", "x264", "x265", "10bit",
    "动漫", "動漫", "番剧", "番劇", "动画", "動畫", "里番", "裏番", "肉番", "新番",
    "ova", "oad", "视频", "視頻", "电影", "電影", "小说", "小說", "轻小说", "輕小說",
    "电子书", "電子書", "epub", "txt", "mobi", "azw3",
)
_COMIKET_ONLY_RE = re.compile(r"^c(?:9\d|1[0-2]\d)$", re.IGNORECASE)
_ASCII_ONLY_RE = re.compile(r"^[A-Za-z0-9_.+-]+$")


@dataclass
class CategoryRule:
    name: str
    keywords: List[str] = field(default_factory=list)
    weak_keywords: List[str] = field(default_factory=list)
    patterns: List[str] = field(default_factory=list)
    priority: int = 50
    min_pages: Optional[int] = None
    max_pages: Optional[int] = None
    group_by_series: bool = False
    enabled: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "keywords": list(self.keywords),
            "weak_keywords": list(self.weak_keywords),
            "patterns": list(self.patterns),
            "priority": self.priority,
            "min_pages": self.min_pages,
            "max_pages": self.max_pages,
            "group_by_series": self.group_by_series,
            "enabled": self.enabled,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CategoryRule":
        return cls(
            name=str(data.get("name") or "").strip(),
            keywords=[str(k).strip() for k in (data.get("keywords") or []) if str(k).strip()],
            weak_keywords=[str(k).strip() for k in (data.get("weak_keywords") or []) if str(k).strip()],
            patterns=[str(p).strip() for p in (data.get("patterns") or []) if str(p).strip()],
            priority=int(data.get("priority", 50)),
            min_pages=int(data["min_pages"]) if data.get("min_pages") is not None else None,
            max_pages=int(data["max_pages"]) if data.get("max_pages") is not None else None,
            group_by_series=bool(data.get("group_by_series", False)),
            enabled=bool(data.get("enabled", True)),
        )


@dataclass
class ClassificationResult:
    category: str
    series_name: Optional[str] = None
    author: Optional[str] = None
    tags: List[str] = field(default_factory=list)
    clean_title: str = ""
    confidence: float = 0.0
    matched_reason: str = ""
    circle: Optional[str] = None
    content_type: str = "comic"  # "comic" | "anime" | "video" | "novel" | "mixed"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "category": self.category,
            "series_name": self.series_name,
            "author": self.author,
            "circle": self.circle,
            "tags": list(self.tags),
            "clean_title": self.clean_title,
            "confidence": round(float(self.confidence), 3),
            "matched_reason": self.matched_reason,
            "content_type": self.content_type,
        }


def default_category_rules() -> List[CategoryRule]:
    """Return the built-in category rules tailored for CN/JP/EN Telegram media & comic channels."""
    return [
        CategoryRule(
            name="动漫番剧",
            priority=115,
            keywords=[
                "动漫", "動漫", "番剧", "番劇", "动画", "動畫", "里番", "裏番", "肉番", "新番",
                "OVA", "OAD", "BDRip", "1080P", "2160P", "4K",
                "字幕组", "字幕組", "生肉", "熟肉", "番外篇",
                "anime", "hentai", "3D动画", "3D動畫", "3D动漫", "3D動漫",
                "国漫动画", "國漫動畫",
            ],
            weak_keywords=["MP4", "MKV"],
            patterns=[
                _EPISODE_SE_RE.pattern,
                _EPISODE_EP_NODOT_RE.pattern,
                _EPISODE_CJK_JI_RE.pattern,
            ],
            group_by_series=True,
        ),
        CategoryRule(
            name="视频影视",
            priority=110,
            keywords=[
                "视频", "視頻", "影片", "电影", "電影", "剧集", "劇集",
                "短视频", "短視頻", "实拍", "實拍", "录制", "錄製", "直播", "剪辑", "剪輯",
                "合集视频", "合集視頻", "mp4", "mkv", "mov", "avi", "webm", "video", "movie",
            ],
            weak_keywords=[],
            patterns=[],
            group_by_series=False,
        ),
        CategoryRule(
            name="电子小说",
            priority=105,
            keywords=[
                "小说", "小說", "轻小说", "輕小說", "文库", "文庫", "电子书", "電子書",
                "TXT", "EPUB", "MOBI", "AZW3", "完本",
                "长篇小说", "長篇小說", "短篇小说", "短篇小說",
                "耽美", "言情", "仙侠", "仙俠", "玄幻", "科幻小说", "科幻小說",
                "剧本", "劇本", "novel", "light novel", "ebook",
            ],
            weak_keywords=["番外"],
            patterns=[],
            group_by_series=True,
        ),
        CategoryRule(
            name="全彩条漫",
            priority=100,
            keywords=[
                "韩漫", "韓漫", "条漫", "條漫", "彩漫", "彩色条漫", "长条漫画",
                "webtoon", "韩国", "韓國", "顶通", "頂通", "toomics", "lezhin",
                "toptoon", "bomtoon", "kakao", "naver", "漫蛙", "韩漫无删",
            ],
            weak_keywords=["全彩"],
            patterns=[],
            group_by_series=True,
        ),
        CategoryRule(
            name="同人本",
            priority=95,
            keywords=[
                "同人", "同人本", "同人志", "同人誌", "doujin", "doujinshi",
                "COMIC1", "例大祭", "红楼梦", "紅樓夢",
                "碧蓝", "碧藍", "蔚蓝档案", "蔚藍檔案", "Blue Archive",
                "原神", "Genshin", "崩坏", "崩壞", "星穹铁道", "星穹鐵道", "绝区零", "絕區零",
                "档案", "檔案", "舰队", "艦隊", "舰C", "舰B", "FGO", "Fate",
                "明日方舟", "少女前线", "少女前線", "赛马娘", "賽馬娘",
                "NIKKE", "妮姬", "胜利女神", "東方Project", "东方Project",
                "本子",
            ],
            weak_keywords=[],
            patterns=[
                r"(?<![A-Za-z0-9])C(?:9\d|1[0-2]\d)(?![A-Za-z0-9])",
            ],
            max_pages=90,  # Applied to structural [Circle (Author)] detection
            group_by_series=False,
        ),
        CategoryRule(
            name="图集画册",
            priority=90,
            keywords=[
                "画集", "畫集", "画册", "畫冊", "图集", "圖集", "CG", "CG包", "图包", "圖包",
                "插画", "插畫", "插画集", "设定集", "設定集", "原画集", "公式书", "公式書",
                "artbook", "illustration", "illustrations",
                "pixiv", "fanbox", "fantia", "patreon", "gumroad", "skeb",
                "写真", "寫真", "cosplay", "COS", "壁纸", "壁紙",
            ],
            weak_keywords=[],
            patterns=[],
            group_by_series=False,
        ),
        CategoryRule(
            name="连载漫画",
            priority=85,
            keywords=[
                "连载", "連載", "连载中", "更新至", "持续更新", "連載中",
            ],
            weak_keywords=[],
            patterns=[
                _CHAPTER_CJK_EXPLICIT_RE.pattern,
                _CHAPTER_EN_EXPLICIT_RE.pattern,
                _CHAPTER_CJK_BARE_NUM_RE.pattern,
            ],
            group_by_series=True,
        ),
        CategoryRule(
            name="单行本",
            priority=80,
            keywords=[
                "单行本", "單行本", "全一册", "全一冊", "全一卷",
                "合集", "完结", "完結", "完全版", "典藏版", "爱藏版", "愛藏版",
                "精选集", "精選集", "tankobon", "omnibus", "anthology",
            ],
            weak_keywords=[],
            patterns=[
                r"全\s*(?:\d+|[一二三四五六七八九十百]+)\s*(?:卷|册|冊|话|話|集)",
            ],
            min_pages=100,
            group_by_series=False,
        ),
        CategoryRule(
            name="短篇漫画",
            priority=70,
            keywords=[
                "短篇", "短漫", "短篇集", "oneshot", "one-shot",
            ],
            weak_keywords=["汉化", "漢化", "漫画", "漫畫"],
            patterns=[],
            min_pages=1,
            max_pages=80,
            group_by_series=False,
        ),
        CategoryRule(
            name="未分类",
            priority=0,
            keywords=[],
            weak_keywords=[],
            patterns=[],
            group_by_series=False,
        ),
    ]


def _parse_rules_payload(payload: Any) -> List[CategoryRule]:
    """Parse either full schema `{"categories": [...]}` or simple `{"分类": ["关键词"]}`."""
    parsed: List[CategoryRule] = []
    if isinstance(payload, dict):
        if isinstance(payload.get("categories"), list):
            for item in payload["categories"]:
                if isinstance(item, dict) and str(item.get("name") or "").strip():
                    parsed.append(CategoryRule.from_dict(item))
        else:
            # Simple mapping fallback: {"自定义分类": ["kw1", "kw2"], ...}
            for key, val in payload.items():
                if key in ("version", "comment", "_comment"):
                    continue
                if isinstance(val, list):
                    parsed.append(
                        CategoryRule(
                            name=str(key).strip(),
                            keywords=[str(k).strip() for k in val if str(k).strip()],
                            priority=92,
                        )
                    )
                elif isinstance(val, dict):
                    merged = dict(val)
                    merged.setdefault("name", str(key).strip())
                    parsed.append(CategoryRule.from_dict(merged))
    elif isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict) and str(item.get("name") or "").strip():
                parsed.append(CategoryRule.from_dict(item))
    return [r for r in parsed if r.name]


def _merge_rules(base: List[CategoryRule], overrides: List[CategoryRule]) -> List[CategoryRule]:
    by_name: Dict[str, CategoryRule] = {r.name: r for r in base}
    order: List[str] = [r.name for r in base]

    for ov in overrides:
        if ov.name in by_name:
            by_name[ov.name] = ov
        else:
            by_name[ov.name] = ov
            # Insert custom categories before fallback "未分类"
            if "未分类" in order:
                order.insert(order.index("未分类"), ov.name)
            else:
                order.append(ov.name)

    return [by_name[name] for name in order if by_name[name].enabled]


def load_category_rules(
    project_root: Optional[Path] = None,
    library_root: Optional[Path] = None,
    config_path: Optional[Path] = None,
) -> List[CategoryRule]:
    """Load category rules with optional overrides from `categories.json`.

    Precedence (highest wins):
      1. Explicit `config_path` (if provided and exists)
      2. `<library_root>/categories.json`
      3. `<project_root>/categories.json`
      4. Built-in `default_category_rules()`
    """
    rules = default_category_rules()
    candidate_paths: List[Path] = []
    if project_root is not None:
        candidate_paths.append(Path(project_root) / "categories.json")
    if library_root is not None:
        lib_cfg = Path(library_root) / "categories.json"
        if lib_cfg not in candidate_paths:
            candidate_paths.append(lib_cfg)
    if config_path is not None:
        explicit_cfg = Path(config_path)
        if explicit_cfg not in candidate_paths:
            candidate_paths.append(explicit_cfg)

    for path in candidate_paths:
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        overrides = _parse_rules_payload(payload)
        if overrides:
            rules = _merge_rules(rules, overrides)

    return rules


def save_category_rules(
    config_path: Path,
    rules: Optional[List[CategoryRule]] = None,
) -> Path:
    """Write category rules to `categories.json` so users can customize them cleanly."""
    target = Path(config_path)
    active = rules if rules is not None else default_category_rules()
    payload = {
        "version": 1,
        "categories": [r.to_dict() for r in active],
    }
    write_json_atomic(target, payload)
    return target


def get_category_names(
    project_root: Optional[Path] = None,
    library_root: Optional[Path] = None,
    config_path: Optional[Path] = None,
) -> List[str]:
    """Return ordered list of active category names (always ending with 未分类)."""
    rules = load_category_rules(
        project_root=project_root,
        library_root=library_root,
        config_path=config_path,
    )
    names = [r.name for r in rules if r.enabled]
    if "未分类" not in names:
        names.append("未分类")
    return names


def _is_non_author_token(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return True
    low = s.lower()
    if low.isdigit() or _COMIKET_ONLY_RE.match(low):
        return True
    for term in _NON_AUTHOR_SUBSTRINGS:
        if term in low:
            return True
    return False


def _clean_person_name(name: str) -> Optional[str]:
    s = (name or "").strip().lstrip("@").strip(" \t-—–:：,，;；/\\|·")
    s = re.sub(r"\s+", " ", s)
    if not s or len(s) > 40 or _is_non_author_token(s):
        return None
    return s


def extract_author(title: str, caption: str = "") -> Tuple[Optional[str], Optional[str]]:
    """Extract `(author, circle)` from title and caption.

    Supports:
      - `[Circle (Author)]` doujinshi bracket convention
      - `作者：...` / `画师：...` / `Author: ...` / `Artist: ...`
      - Leading `[Author]` bracket when not a translation group or tag
    """
    title_str = (title or "").strip()
    caption_str = (caption or "").strip()
    combined = f"{title_str}\n{caption_str}".strip()

    # 1. Explicit `[Circle (Author)]` pattern (highest structural precision)
    for text in (title_str, caption_str):
        for m in _DOUJIN_CIRCLE_AUTHOR_RE.finditer(text):
            circle_raw = m.group(1).strip()
            author_raw = m.group(2).strip()
            if _is_non_author_token(circle_raw) or _is_non_author_token(author_raw):
                continue
            author_clean = _clean_person_name(author_raw)
            circle_clean = _clean_person_name(circle_raw)
            if author_clean:
                return author_clean, circle_clean

    # 2. Explicit `作者：` / `画师：` / `Author:` declarations
    for text in (caption_str, title_str):
        m = _EXPLICIT_AUTHOR_RE.search(text)
        if m:
            author_clean = _clean_person_name(m.group(1))
            if author_clean:
                return author_clean, None

    # 3. Leading `[Author]` bracket in title (after skipping `(C104)` / `【...】` prefixes)
    probe = title_str
    for _ in range(4):
        nxt = _LEADING_EVENT_OR_TAG_RE.sub("", probe, count=1).strip()
        if nxt == probe:
            break
        probe = nxt
    m = _LEADING_SQUARE_BRACKET_RE.match(probe)
    if m:
        candidate = m.group(1).strip()
        if not _is_non_author_token(candidate):
            author_clean = _clean_person_name(candidate)
            if author_clean:
                return author_clean, None

    # Also check first non-empty line of caption if title had none
    if not title_str and combined:
        first_line = next((ln.strip() for ln in combined.splitlines() if ln.strip()), "")
        m = _LEADING_SQUARE_BRACKET_RE.match(first_line)
        if m:
            candidate = m.group(1).strip()
            if not _is_non_author_token(candidate):
                author_clean = _clean_person_name(candidate)
                if author_clean:
                    return author_clean, None

    return None, None


def extract_tags(title: str, caption: str = "") -> List[str]:
    """Extract normalized tags from `#hashtags` and `【...】` brackets."""
    combined = f"{title or ''}\n{caption or ''}"
    tags: List[str] = []
    seen = set()

    def _add(raw: str) -> None:
        cleaned = raw.strip().strip(".,;:!?，。；：！？")
        if not cleaned or len(cleaned) > 30:
            return
        if _URL_RE.search(cleaned):
            return
        # Skip `作者：xxx` inside `【作者：xxx】`
        if re.match(r"^(?:作者|画师|绘师|Author|Artist)\s*[:：]", cleaned, re.IGNORECASE):
            return
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            tags.append(cleaned)

    for m in _HASHTAG_RE.finditer(combined):
        _add(m.group(1))

    for m in _CJK_BRACKET_TAG_RE.finditer(combined):
        inside = m.group(1).strip()
        if not inside:
            continue
        if re.search(r"[/|、]", inside):
            parts = [p.strip() for p in re.split(r"[/|、]", inside) if p.strip()]
            if parts and all(len(p) <= 20 for p in parts):
                for p in parts:
                    _add(p)
                continue
        _add(inside)

    return tags


def _strip_title_decorators(text: str) -> str:
    """Strip hashtags, URLs, and leading decorative brackets for series extraction."""
    s = _URL_RE.sub("", text or "")
    s = _HASHTAG_RE.sub("", s)
    s = _TITLE_PREFIX_RE.sub("", s.strip())
    # Repeatedly strip leading `(Event)`, `【Tag】`, `[Author/Group]` when text follows
    for _ in range(6):
        m = re.match(
            r"^(?:【[^【】]{1,40}】|\[[^\[\]]{1,60}\]|[\(（][^\(\)（）]{1,35}[\)）])\s*(?=\S)",
            s,
        )
        if not m:
            break
        rest = s[m.end() :].strip()
        if not rest:
            break
        s = rest
    return s.strip()


def _clean_series_candidate(raw: str) -> Optional[str]:
    s = (raw or "").strip()
    # Strip trailing bracketed tags before separator cleanup
    for _ in range(3):
        s = re.sub(
            r"(?:\s*(?:【[^【】]{1,30}】|\[[^\[\]]{1,40}\]|[\(（][^\(\)（）]{1,25}[\)）]))+$",
            "",
            s,
        ).strip()
    s = re.sub(r"[\s\-_—–:：·~～|/(\[（【《「『.]+$", "", s).strip()
    s = re.sub(r"^[\s\-_—–:：·~～|/《「『.]+", "", s).strip()
    s = s.rstrip("》」』").strip()
    if not s:
        return None
    # Reject purely numeric or single-character punctuation remnants
    if re.fullmatch(r"[\d\W_]+", s):
        return None
    safe = sanitize_filename(s, fallback="", max_len=60)
    if not safe or safe.isdigit():
        return None
    return safe


def extract_series_name(title: str, caption: str = "") -> Optional[str]:
    """Extract clean series name if a chapter/volume marker is present in title or caption."""
    lines: List[str] = []
    if (title or "").strip():
        lines.append(title.strip())
    for ln in (caption or "").splitlines():
        ln = ln.strip()
        if ln and ln not in lines:
            lines.append(ln)

    for idx, raw_line in enumerate(lines):
        stripped = _strip_title_decorators(raw_line)
        if not stripped:
            continue
        for pat in _SERIES_SPLIT_PATTERNS:
            m = pat.search(stripped)
            if not m:
                continue
            # Prefer text before the chapter/volume marker
            before = stripped[: m.start()].strip()
            candidate = _clean_series_candidate(before)
            if candidate:
                return candidate
            # Fallback: text immediately after marker (e.g. `更新至第45话 某漫画`)
            after = stripped[m.end() :].strip()
            candidate = _clean_series_candidate(after)
            if candidate:
                return candidate
            # Fallback: if line 2 had just `第12话`, use line 1 as series name
            if idx > 0 and lines:
                first_clean = _clean_series_candidate(_strip_title_decorators(lines[0]))
                if first_clean:
                    return first_clean
    return None


def clean_comic_title(title: str, caption: str = "", fallback: str = "comic") -> str:
    """Produce a clean, Windows-safe display/folder title from title and cover caption."""
    chosen = (title or "").strip()
    if not chosen and caption:
        for ln in caption.splitlines():
            ln_clean = _URL_RE.sub("", ln).strip()
            no_tags = _HASHTAG_RE.sub("", ln_clean).strip()
            if no_tags:
                chosen = no_tags
                break
        if not chosen:
            chosen = next((ln.strip() for ln in caption.splitlines() if ln.strip()), "")

    chosen = _URL_RE.sub("", chosen)
    chosen = _HASHTAG_RE.sub("", chosen)
    chosen = _TITLE_PREFIX_RE.sub("", chosen.strip())
    chosen = re.sub(r"\s+", " ", chosen).strip()
    return sanitize_filename(chosen, fallback=fallback, max_len=80)


def _keyword_matches(keyword: str, text: str) -> bool:
    if not keyword or not text:
        return False
    if _ASCII_ONLY_RE.match(keyword):
        # Match ASCII tokens cleanly even when adjacent to CJK characters (e.g. `pixiv画集`, `原神CG包`)
        pat = r"(?<![A-Za-z0-9])" + re.escape(keyword) + r"(?![A-Za-z0-9])"
        return re.search(pat, text, re.IGNORECASE) is not None
    return keyword.lower() in text.lower()


def _has_doujin_bracket_pattern(title: str, caption: str) -> bool:
    for text in (title, caption):
        for m in _DOUJIN_CIRCLE_AUTHOR_RE.finditer(text or ""):
            if not _is_non_author_token(m.group(1)) and not _is_non_author_token(m.group(2)):
                return True
    return False


def _infer_content_type(
    category: str,
    *,
    page_count: int = 0,
    video_count: int = 0,
    novel_count: int = 0,
    media_types: Optional[Sequence[str]] = None,
    media_profile: Optional[str] = None,
) -> str:
    mt = {str(t).strip().lower() for t in (media_types or []) if str(t).strip()}
    prof = (media_profile or "").strip().lower()
    has_comic = page_count > 0 or "image" in mt or "comic" in mt
    has_video = video_count > 0 or "video" in mt or prof in ("video", "anime")
    has_novel = novel_count > 0 or "novel" in mt or prof == "novel"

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


def classify_comic(
    title: str = "",
    caption: str = "",
    channel: str = "",
    page_count: int = 0,
    *,
    rules: Optional[List[CategoryRule]] = None,
    project_root: Optional[Path] = None,
    library_root: Optional[Path] = None,
    config_path: Optional[Path] = None,
    video_count: int = 0,
    novel_count: int = 0,
    archive_count: int = 0,
    media_types: Optional[Sequence[str]] = None,
    media_profile: Optional[str] = None,
) -> ClassificationResult:
    """Classify media/comics and extract rich metadata (category, series, author, tags, content_type)."""
    active_rules = (
        rules
        if rules is not None
        else load_category_rules(
            project_root=project_root,
            library_root=library_root,
            config_path=config_path,
        )
    )

    title_str = (title or "").strip()
    caption_str = (caption or "").strip()
    channel_str = (channel or "").strip()
    pages = max(0, int(page_count or 0))
    videos = max(0, int(video_count or 0))
    novels = max(0, int(novel_count or 0))
    archives = max(0, int(archive_count or 0))
    media_type_set = {str(t).strip().lower() for t in (media_types or []) if str(t).strip()}
    profile = (media_profile or "").strip().lower()

    has_video = videos > 0 or "video" in media_type_set or profile in ("video", "anime")
    has_novel = novels > 0 or "novel" in media_type_set or profile == "novel"
    has_image = pages > 0 or "image" in media_type_set or "comic" in media_type_set or profile == "comic"

    is_pure_video = has_video and not has_image and not has_novel
    is_pure_novel = has_novel and not has_image and not has_video
    is_pure_image = has_image and not has_video and not has_novel

    author, circle = extract_author(title_str, caption_str)
    tags = extract_tags(title_str, caption_str)
    series_name = extract_series_name(title_str, caption_str)
    clean_title = clean_comic_title(title_str, caption_str, fallback="comic")

    # Separate caption remainder so title matches are not double-counted when title came from caption
    caption_extra = caption_str
    if title_str and title_str in caption_str:
        caption_extra = caption_str.replace(title_str, " ", 1)

    has_doujin_bracket = _has_doujin_bracket_pattern(title_str, caption_str)

    # Score every enabled non-fallback rule
    scored: List[Tuple[float, int, str, List[str]]] = []

    for rule in active_rules:
        if not rule.enabled or rule.name == "未分类":
            continue

        # Prevent built-in comic-only rules from hijacking pure video/novel payloads
        if (is_pure_video or is_pure_novel) and rule.name in _COMIC_ONLY_CATEGORIES:
            continue

        score = 0.0
        reasons: List[str] = []
        strong_or_pattern_hit = False

        # Strong keywords
        for kw in rule.keywords:
            if _keyword_matches(kw, title_str):
                score += 3.0
                reasons.append(f"标题关键词:{kw}")
                strong_or_pattern_hit = True
            elif _keyword_matches(kw, caption_extra):
                score += 2.0
                reasons.append(f"文案关键词:{kw}")
                strong_or_pattern_hit = True
            elif _keyword_matches(kw, channel_str):
                score += 1.0
                reasons.append(f"频道关键词:{kw}")
                strong_or_pattern_hit = True

        # Weak / shared keywords (do not dominate specific signals or channel-only noise)
        for kw in rule.weak_keywords:
            # For 短篇漫画, weak keywords like 汉化/漫画 shouldn't override >=100 page tankobon
            if rule.name == "短篇漫画" and pages >= 100:
                continue
            # For confirmed image-only comics, skip non-comic weak keywords (MP4/MKV/番外)
            if is_pure_image and rule.name in _MEDIA_NON_COMIC_CATEGORIES:
                continue
            if _keyword_matches(kw, title_str):
                score += 1.5 if rule.name == "全彩条漫" else 0.8
                reasons.append(f"标题弱关键词:{kw}")
            elif _keyword_matches(kw, caption_extra):
                score += 1.2 if rule.name == "全彩条漫" else 0.6
                reasons.append(f"文案弱关键词:{kw}")

        # Regex patterns
        for pat_str in rule.patterns:
            try:
                pat = re.compile(pat_str, re.IGNORECASE)
            except re.error:
                continue
            m_title = pat.search(title_str)
            if m_title:
                score += 3.5
                reasons.append(f"标题模式:{m_title.group(0).strip()}")
                strong_or_pattern_hit = True
            else:
                m_cap = pat.search(caption_extra)
                if m_cap:
                    score += 2.5
                    reasons.append(f"文案模式:{m_cap.group(0).strip()}")
                    strong_or_pattern_hit = True

        # Special structural rule: `[社团 (作者)]` doujinshi pattern when <= max_pages (default 90)
        if rule.name == "同人本" and has_doujin_bracket:
            max_p = rule.max_pages if rule.max_pages is not None else 90
            if pages == 0 or pages <= max_p:
                score += 3.5
                reasons.append("[社团(作者)]格式")

        # Media-profile / media-count boosts for anime, video, and novel rules
        if rule.name == "动漫番剧":
            if has_video:
                # For video downloads, general episode markers like `EP.01` also signal anime episodes
                if not strong_or_pattern_hit:
                    m_ep = _CHAPTER_EN_EXPLICIT_RE.search(title_str) or _CHAPTER_EN_EXPLICIT_RE.search(caption_extra)
                    if m_ep and m_ep.group(0).strip().lower().startswith("ep"):
                        score += 3.0
                        reasons.append(f"剧集模式:{m_ep.group(0).strip()}")
                        strong_or_pattern_hit = True
                if strong_or_pattern_hit or profile == "anime":
                    score += 6.5
                    reasons.append("视频+动漫特征加权")
            elif is_pure_image and score > 0:
                score *= 0.45

        elif rule.name == "视频影视":
            if is_pure_video:
                score += 5.5
                label = f"视频媒体自动识别({videos}个视频)" if videos > 0 else "视频媒体自动识别"
                reasons.append(label)
            elif has_video and not has_image:
                score += 3.5
                reasons.append("视频媒体特征")
            elif is_pure_image and score > 0:
                score *= 0.45

        elif rule.name == "电子小说":
            if is_pure_novel:
                score += 6.0
                label = f"小说文本自动识别({novels}个文件)" if novels > 0 else "小说文本自动识别"
                reasons.append(label)
            elif has_novel and not has_image:
                score += 3.5
                reasons.append("小说文本特征")
            elif is_pure_image and score > 0:
                score *= 0.45

        if score > 0:
            scored.append((score, rule.priority, rule.name, reasons))

    # Pick winning rule if any keyword/pattern/media rule matched
    if scored:
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        best_score, _, best_name, best_reasons = scored[0]
        # Map score to intuitive confidence in [0.5, 0.99]
        confidence = min(0.99, 0.45 + 0.12 * best_score)
        reason_text = "、".join(best_reasons[:4])
        content_type = _infer_content_type(
            best_name,
            page_count=pages,
            video_count=videos,
            novel_count=novels,
            media_types=media_types,
            media_profile=media_profile,
        )
        return ClassificationResult(
            category=best_name,
            series_name=series_name,
            author=author,
            circle=circle,
            tags=tags,
            clean_title=clean_title,
            confidence=round(confidence, 3),
            matched_reason=reason_text,
            content_type=content_type,
        )

    # Media-type fallback guards (never fall back pure video/novel to 短篇漫画/单行本)
    if is_pure_video:
        return ClassificationResult(
            category="视频影视",
            series_name=series_name,
            author=author,
            circle=circle,
            tags=tags,
            clean_title=clean_title,
            confidence=0.85,
            matched_reason=f"视频媒体自动归类({videos}个视频)" if videos > 0 else "视频媒体自动归类",
            content_type="video",
        )

    if is_pure_novel:
        return ClassificationResult(
            category="电子小说",
            series_name=series_name,
            author=author,
            circle=circle,
            tags=tags,
            clean_title=clean_title,
            confidence=0.85,
            matched_reason=f"小说文本自动归类({novels}个文件)" if novels > 0 else "小说文本自动归类",
            content_type="novel",
        )

    # Page-count fallbacks when no keyword/pattern matched (comic images only)
    by_name = {r.name: r for r in active_rules if r.enabled}

    if "单行本" in by_name and not has_video and not has_novel:
        min_p = by_name["单行本"].min_pages if by_name["单行本"].min_pages is not None else 100
        if pages >= min_p:
            return ClassificationResult(
                category="单行本",
                series_name=series_name,
                author=author,
                circle=circle,
                tags=tags,
                clean_title=clean_title,
                confidence=0.6,
                matched_reason=f"页数判定({pages}页 >= {min_p}页)",
                content_type="comic",
            )

    if "短篇漫画" in by_name and not has_video and not has_novel:
        min_p = by_name["短篇漫画"].min_pages if by_name["短篇漫画"].min_pages is not None else 1
        max_p = by_name["短篇漫画"].max_pages if by_name["短篇漫画"].max_pages is not None else 80
        if min_p <= pages <= max_p:
            return ClassificationResult(
                category="短篇漫画",
                series_name=series_name,
                author=author,
                circle=circle,
                tags=tags,
                clean_title=clean_title,
                confidence=0.5,
                matched_reason=f"页数判定({pages}页 <= {max_p}页)",
                content_type="comic",
            )

    fallback_type = _infer_content_type(
        "未分类",
        page_count=pages,
        video_count=videos,
        novel_count=novels,
        media_types=media_types,
        media_profile=media_profile,
    )
    return ClassificationResult(
        category="未分类",
        series_name=series_name,
        author=author,
        circle=circle,
        tags=tags,
        clean_title=clean_title,
        confidence=0.0,
        matched_reason="未命中规则，归入默认分类" if archives == 0 else f"未命中规则({archives}个附件)，归入默认分类",
        content_type=fallback_type,
    )


def resolve_target_dir(
    library_root: Path,
    classification: ClassificationResult,
    mode: str = "smart",
    channel: str = "",
    *,
    timestamp: Optional[float] = None,
) -> Path:
    """Resolve the parent target directory under `library_root` for `organize_and_package`.

    Modes:
      - `smart` (default): `<library_root>/<category>[/<series_name>]`
      - `channel`: `<library_root>/<channel>`
      - `author`: `<library_root>/<author or 未署名>`
      - `month`: `<library_root>/<YYYY-MM>`
    """
    root = Path(library_root)
    norm_mode = (mode or "smart").strip().lower()

    if norm_mode == "channel":
        chan_dir = sanitize_filename(channel or "", fallback="未知频道", max_len=60)
        return root / chan_dir

    if norm_mode == "author":
        author_dir = sanitize_filename(classification.author or "", fallback="未署名", max_len=60)
        return root / author_dir

    if norm_mode == "month":
        dt = datetime.fromtimestamp(timestamp) if timestamp is not None else datetime.now()
        return root / dt.strftime("%Y-%m")

    if norm_mode in ("flat", "none"):
        return root

    # Default: smart mode (category + optional series subfolder)
    cat_dir = sanitize_filename(classification.category or "未分类", fallback="未分类", max_len=40)
    if classification.series_name:
        series_dir = sanitize_filename(classification.series_name, fallback="", max_len=60)
        if series_dir:
            return root / cat_dir / series_dir
    return root / cat_dir
