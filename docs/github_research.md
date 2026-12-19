# GitHub & Best-Practices Engineering Research Report (`tg-comic-dl`)

> **Target project**: `<PROJECT_ROOT>` (Python 3.9 venv, Windows, proxy `http://127.0.0.1:7897`, target library `E:\TG_Comics`)
> **Scope**: Actionable findings from top open-source Telegram downloaders, comic archivers, metadata standards, and self-hosted comic managers, paired with a direct audit of the current `src/` & `web/` codebase and prioritized P0/P1/P2 checklists for the **`engine`** and **`webui`** workers.

---

## 1. Open-Source GitHub Repositories Reviewed

| Project | Repository URL | Core Strength / What to Adopt |
| :--- | :--- | :--- |
| **tdl** (`iyear`) | https://github.com/iyear/tdl | Go MTProto (`gotd/td` v0.140) downloader. Zero `api_id` setup (`qr`, `code`, AND `-T desktop` `tdata` import), `--reply` comment export, separate `-t` (per-file threads) vs `-l` (concurrent tasks), `--pool` (DC pool), `--delay`, `--skip-same`, `--continue`, `--takeout`. |
| **telegram_media_downloader** (`tangyoha`) | https://github.com/tangyoha/telegram_media_downloader | WebUI + comment-area & album (`media_group`) downloading, persistent `ids_to_retry` failed-message tracking, `max_concurrent_downloads` & `download_delay` pacing to avoid `FLOOD_WAIT`. |
| **telegram_media_downloader** (`Dineshkarthik`) | https://github.com/Dineshkarthik/telegram_media_downloader | Pioneered config-tracked resume & `ids_to_retry`; documents the classic MTProto **0-byte / truncated file trap** when `FloodWait` interrupts media streaming. |
| **gallery-dl** (`mikf`) | https://github.com/mikf/gallery-dl | Gold standard for SQLite download-archive deduplication (`--download-archive`), native `telegra.ph` comic extraction, content-hash dedup, and postprocessor pipelines (metadata + CBZ packaging). |
| **Telethon** (`LonamiWebs`) | https://github.com/LonamiWebs/Telethon | Python MTProto client supporting `messages.GetRepliesRequest` (`iter_messages(channel, reply_to=post_id)`), which reads **unjoined private discussion groups** where `tdl dl` fails with `CHANNEL_PRIVATE`; `flood_sleep_threshold` & `FileReferenceExpiredError` recovery. |
| **cryptg** (`cher-nov`) | https://github.com/cher-nov/cryptg | Native Rust/C AES-IGE extension for Telethon (~10–20× faster decryption than pure-Python `pyaes`). **Crucial Windows Py3.9 note**: pin `cryptg<0.6` (`0.4.0` has prebuilt `cp39-win_amd64` wheel; `>=0.6.1` requires Python ≥3.11). |
| **FastTelethonhelper** (`MiyukiKun`) | https://github.com/MiyukiKun/FastTelethonhelper | Parallel multi-connection chunk downloader for Telethon. Great for **large (>10 MB) archive/PDF attachments**, but **avoid** for small 150–500 KB comic JPEGs (connection overhead triggers `FloodWait` faster than single-connection concurrent downloads + `cryptg`). |
| **Telegraph-Image-Downloader** (`Artezon`) | https://github.com/Artezon/Telegraph-Image-Downloader | Purpose-built for `telegra.ph` / `graph.org` / `teletype.in` multi-page manga/comics; pairs cleanly with the official public JSON API (`https://api.telegra.ph/getPage/{path}?return_content=true`). |
| **ComicInfo.xml** (`anansi-project`) | https://github.com/anansi-project/comicinfo | Community v2.0 XSD metadata standard supported by Kavita, Komga, Mihon, Panels, Paperback, CDisplayEx, Perfect Viewer (`Manga`, `Pages`/`FrontCover`, `Tags`, `Genre`, `Web`, `LanguageISO`, `Writer`). |
| **Komga** (`gotson`) | https://github.com/gotson/komga | Clean responsive library UI, **One Folder = One Series** convention, `ZIP_STORED` CBZ instant byte-range streaming, and DIVINA web reader (LTR/RTL/Vertical/seamless **Webtoon** mode + keyboard nav + page slider). |
| **Kavita** (`Kareadita`) | https://github.com/Kareadita/Kavita | Polished cover-card library UX, smart filters, `ComicInfo.xml` priority over filenames, infinite-scroll Webtoon reader, reading progress tracking, and double-page spread handling. |
| **LANraragi** (`Difegue`) | https://github.com/Difegue/LANraragi | Fast tag-centric manga/doujinshi archive UX (instant keyword/tag search, category pills, lightweight archive streaming without unpacking). |
| **img2pdf** (`josch`) | https://github.com/josch/img2pdf | Lossless JPEG/PNG-to-PDF muxing with zero pixel recompression and tiny RAM usage (vs Pillow's decode-all-into-RAM `save_all=True`). |

---

## 2. Audit of Current Codebase (`src/` & `web/`) — Specific Gaps Found

Direct inspection of `bin\tdl.exe` (v0.20.4), `.venv` (Python 3.9, `Pillow 11.3.0`, `Telethon 1.46.0`, `pyaes 1.6.1`, **no `cryptg`**, **no `img2pdf`**), and `src/*.py` revealed concrete bottlenecks we should fix immediately:

1. **Inverted `tdl` concurrency parameters (`src/tdl_engine.py:433-436`, `web/index.html:697-698`)**:
   - Verified via `bin\tdl.exe dl --help`: `-t/--threads` is **per-file chunk threads** (default 4, built for big videos), while `-l/--limit` is **max concurrent files** (default 2), and `--pool` is **DC connection pool** (default 8).
   - Currently `web/index.html` sets `threads = N, limit = N` identically (`-t 4 -l 4` = 16 parallel chunk streams for tiny ~250 KB JPEGs), causing unnecessary connection churn and elevated `FLOOD_WAIT` risk.
2. **No missing-page detection or delta retry (`src/tdl_engine.py:458-471`)**:
   - Currently `tdl dl` hardcodes `--restart` and, when `len(downloaded_comment_files) < len(filtered.kept_messages)`, merely logs a warning and packages an incomplete comic!
   - It also does not filter out 0-byte files before counting completeness.
3. **Stuck progress bar during `tdl dl` (`src/tdl_engine.py:419-445`)**:
   - `on_progress` jumps to `45%` before `tdl dl` starts and stays frozen at `45%` until the entire 50–300 page batch finishes (`82%`), giving no real-time `downloaded / total` feedback.
4. **No `tdl` → `Telethon` auto-fallback & missing `tdl login -T desktop` (`src/jobs.py:281-316`, `src/tdl_engine.py:88-97`)**:
   - When `tdl dl` hits `PrivateDiscussionError` (`CHANNEL_PRIVATE` / `failed to get result from`), the job fails even if the user already configured Telethon.
   - Also `bin\tdl.exe login --help` confirms `-T desktop` is supported (imports local Telegram Desktop `tdata` session directly without scanning QR).
5. **Unprotected Telethon downloads + slow pure-Python crypto (`src/telethon_engine.py:114-270`)**:
   - `telethon_engine.py` uses pure-Python `pyaes` (no `cryptg`), has **no `FloodWaitError` / timeout / connection-reset handling**, runs raw `asyncio.gather(...)` without `return_exceptions=True` (1 transient error aborts a 200-page download!), and has no second-pass retry for missed pages.
6. **Blind to Telegraph (`telegra.ph` / `graph.org`) comics (`src/tdl_engine.py:356-367`, `src/parser.py`)**:
   - Many Telegram comic channels post a cover image + a `telegra.ph/...` or `graph.org/...` link in the **cover caption** or in the **first comment** (text-only message).
   - Currently `tdl chat export --reply` omits `--all`, so text-only comments with Telegraph links aren't even exported, and pasting a Telegraph URL directly is rejected by `extract_links_from_text()`.
7. **In-memory-only job queue & no pre-download deduplication (`src/jobs.py`)**:
   - Restarting the server wipes all job history & failed jobs; no `retry` endpoint; no check against the local library DB before re-downloading an already-archived `(chat, post_id)`.
8. **Output directory still defaults to `.\downloads` (`src/jobs.py:81`, `config.json:3`)**:
   - Needs migration/defaulting to `E:\TG_Comics` and wiring to `src/categorizer.py` + `src/library.py` + enhanced `src/packager.py`.

---

## 3. Reliability & Speed Techniques for Telegram Comment & Album Downloading

### 3.1 Tuning `tdl` v0.20.4 for 40–300 Page Comic Comments
- **Separate `-t` and `-l` by payload profile**:
  - When downloading **comic images** (typical 150 KB–2 MB): use **`-t 1 -l 4`** (or `-l 6` max when user raises concurrency) with **`--pool 8`** and **`--reconnect-timeout 2m`**. Each JPEG completes in a single MTProto chunk request—multi-threading a 300 KB image wastes connections and increases `FLOOD_WAIT` probability.
  - When the filtered batch includes **large archive/PDF attachments** (`archive_count > 0`): either split archives into a second `tdl dl` call with `-t 4 -l 2` or bump `-t 2`.
- **Do NOT enable `--takeout` by default**:
  - While `tdl dl --takeout` lowers FloodWait limits for bulk history exports, Telegram enforces `TAKEOUT_INIT_DELAY` (a 24-hour security cooldown + confirmation message in Telegram app) the first time an account starts a takeout session. Expose `--takeout` strictly as an **opt-in Advanced toggle** (`use_takeout: bool = False`) with a tooltip explaining Telegram's 24h security confirmation.
- **Anti-FloodWait pacing**:
  - For large comics (`>80` pages) or multi-link batch queues, pass **`--delay 150ms`** (or `200ms`) to `tdl dl`, and add a short **2–4s inter-job cooldown** in `JobManager` when processing multiple queued links consecutively.
- **Live progress during `tdl dl`**:
  - While `_run_tdl` executes `tdl dl`, run a lightweight 0.5s polling watcher thread (or count completed non-`.tmp`, non-0-byte files in `raw_comments_dir` matching `^\d+_`) to update `on_progress(f"正在下载评论区漫画 ({done}/{total} 页)", 45 + int(35 * done / total))`. This requires zero brittle parsing of `tdl`'s stripped TUI output and gives smooth, accurate progress!

### 3.2 Missing-Page Verification & Targeted Delta Retry (Both Engines)
Adopt the `ids_to_retry` pattern from `tangyoha` / `Dineshkarthik`:
1. After the main download pass, scan `raw_comments_dir` and extract the set of **valid downloaded message IDs**: files matching `^(\d+)_` whose size is `> 0` bytes (and not `.tmp`). Delete any 0-byte / `.tmp` leftovers immediately.
2. Compute `missing_msgs = [m for m in filtered.kept_messages if int(m["id"]) not in downloaded_ids]`.
3. If `missing_msgs` is non-empty, run up to **2 targeted delta-retry passes**:
   - Write `comments_retry_{attempt}.json` containing **only** `missing_msgs`.
   - Re-run `tdl dl` with **`--skip-same`**, reduced concurrency **`-t 1 -l 2`**, and increasing **`--delay`** (`500ms` on pass 1, `1500ms` on pass 2), after a short cooldown sleep (`3s` / `8s`).
   - Log explicitly: `"检测到缺失 N 页（ID: ...），正在进行第 1/2 次补漏重试..."`.
4. After retries, record `expected_count` vs `actual_count` in the job result/UI warning if any pages remain genuinely unavailable (e.g., deleted by uploader), rather than silently hiding gaps.

### 3.3 Handling `tdl` vs `Telethon` on Unjoined Private Discussion Groups
**Why `tdl` fails when the discussion group says "Request to join group"**:
- `tdl chat export -c <channel> --reply <post_id>` succeeds because MTProto's `messages.GetReplies` operates on the **broadcast channel's** `InputPeerChannel` (which you can view).
- However, `tdl chat export` writes the **linked discussion supergroup's `chat_id`** into `comments_raw.json`. When `tdl dl -f comments_filtered.json` runs next, `tdl` tries to fetch those messages directly from the discussion supergroup via `channels.GetMessages`—which Telegram rejects with `CHANNEL_PRIVATE` / `failed to get result from` because your account is not a member of that private group.
- By contrast, **Telethon's `client.iter_messages(channel_entity, reply_to=anchor_id)`** calls `messages.GetRepliesRequest` directly against the channel peer, returning the full message objects with valid `file_reference`s so `download_media(msg)` succeeds **without joining the group**.

**Best-practice architecture (`engine = "auto"`)**:
- Make `"auto"` the recommended default engine (keeping explicit `"tdl"` and `"telethon"` options):
  1. Run `tdl` first (zero `api_id`, fast Go runtime, QR / Desktop login).
  2. On `PrivateDiscussionError`:
     - If Telethon is configured (`api_id`, `api_hash`) AND `.session` exists → **automatically fall back to Telethon** in the same job, logging `"检测到未加入的私密讨论组，已自动切换 Telethon 评论直连模式继续下载..."`.
     - Otherwise → fail cleanly with `is_private_discussion_error=True` and actionable 1-click guidance ("在纸飞机里申请加群" OR "配置 Telethon 直连模式").
- **Hardening `src/telethon_engine.py`**:
  1. **Install `cryptg`**: run `.venv\Scripts\pip.exe install "cryptg<0.6"` (installs `cryptg-0.4.0-cp39-cp39-win_amd64.whl` prebuilt binary — no compiler needed!). Log at startup whether `cryptg` is active.
  2. **Client rate-limit config**: instantiate `TelegramClient(..., flood_sleep_threshold=30, connection_retries=5, retry_delay=2, request_retries=5)`.
  3. **Per-page resilient downloader**: wrap each `_dl_one(msg)` in a retry loop (max 3 attempts):
     - Catch `FloodWaitError as e`: log `"触发 Telegram 限流，等待 {e.seconds + 1}s..."`, sleep in cancellable 1s chunks (`cancel_event`), then retry.
     - Catch `FileReferenceExpiredError`: refresh via `iter_messages(entity, reply_to=used_anchor, min_id=msg.id - 1, max_id=msg.id + 1)` (fallback `offset_id=msg.id + 1, limit=1`).
     - Catch `(TimeoutError, OSError, asyncio.TimeoutError, RPCError)`: exponential backoff (`2s`, `5s`, `10s`) and delete partial/0-byte target file before retrying.
  4. **Never crash the whole comic on 1 bad page**: use `asyncio.gather(..., return_exceptions=True)` with `Semaphore(min(6, opts.threads))`, collect failed messages, and run a slower sequential/2-concurrency cleanup retry pass before packaging.
  5. **Keep single-connection downloads for photos**: do NOT use `FastTelethon` multi-connection chunking for <5 MB comic pages (causes `ExportAuthorizationRequest` flood waits). Only consider multi-part downloading if downloading huge (>20 MB) comic archive attachments.

### 3.4 Telegraph (`telegra.ph` / `graph.org`) & Embedded Comic Link Support
Many Chinese/Japanese Telegram comic channels post a 1-image cover in the channel + a `https://telegra.ph/...` or `https://graph.org/...` link either in the cover caption or in the first comment.
- **Detection**:
  1. In `src/parser.py`, support parsing direct `telegra.ph/<path>` and `graph.org/<path>` URLs alongside `t.me/...` links, AND add a helper `extract_telegraph_urls(text)` that scans captions and comment text.
  2. In `tdl_engine.py` Step 2 (`chat export --reply`), pass `--all` (so text-only comments are included in `comments_raw.json`; `filter_comment_messages()` already skips `kind == "none"` media messages!). If direct media count is 0 (or < 3 while a Telegraph link is present in cover caption or comments), automatically extract the Telegraph URL(s) and download them!
- **Fast, clean extraction via Official Telegraph JSON API**:
  - Call `https://api.telegra.ph/getPage/{url_path}?return_content=true` (or `https://api.graph.org/getPage/{url_path}?return_content=true` for `graph.org` links) using Python's stdlib `urllib.request` (or `httpx`/`requests`) routed through `opts.proxy` (`http://127.0.0.1:7897`).
  - Recursively walk `result["content"]` nodes to collect every `{"tag": "img", "attrs": {"src": ...}}` in exact document order; prepend `https://telegra.ph` (or `https://graph.org`) to relative `/file/...` paths.
  - Fallback to regex/HTML `<img[^>]+src=` parsing if the JSON API fails or returns `PAGE_NOT_FOUND`.
  - Download images with a thread pool (4 workers, retries + proxy + User-Agent, 0-byte check) named `00001_tgph.jpg`, `00002_tgph.jpg`, ... into `raw_comments/` and feed directly into the **exact same `categorizer` → `packager` → `library` pipeline**!

### 3.5 Three-Layer Deduplication Strategy
1. **Job/Source Layer (SQLite archive — `gallery-dl` style)**: Before downloading a `(chat, post_id)`, check `library.find_by_source(chat, post_id)`. By default skip/warn with a link to the existing comic in `E:\TG_Comics`, while supporting an explicit `force_redownload=True` flag.
2. **Download-Resume Layer**: Track completed valid `{msg_id}_*` files in `raw_comments_dir` during delta retries (and pass `--skip-same` to `tdl dl`).
3. **Page Image Layer** *(owned by `packager`)*: SHA-256 hash dedup removes accidental duplicate pages (e.g., when cover image is reposted as comment page #1 or uploader double-sent an album).

---

## 4. Best-Practice `E:\TG_Comics` Library Organization & `ComicInfo.xml` Schema

### 4.1 Directory Layout (Komga / Kavita Compatible + Auto-Categorized)
Aligned with `categorizer` + `library` (`E:\TG_Comics`):
```text
E:\TG_Comics\
├── _library.db                 # SQLite WAL index (ignored by scanners)
├── _thumbs\                    # Crisp 360x500 JPEG cover thumbnails (<id>.jpg)
├── categories.json             # Optional user-editable category keyword rules
├── 全彩条漫\
│   └── <标题>\ (and/or <标题>.cbz, <标题>.pdf)
├── 同人本\
│   └── <[社团 (作者)] 标题>\
├── 图集画册\
├── 连载漫画\                   # Komga/Kavita "One Folder = One Series" compatible!
│   └── <系列名>\
│       ├── <系列名> 第01话.cbz
│       └── <系列名> 第02话.cbz
├── 单行本\
├── 短篇漫画\
└── 未分类\
```

**Windows & Scanner Rules to Enforce**:
- **Windows `MAX_PATH` guard**: Keep sanitized folder/series/file names ≤ 75–80 chars each so `E:\TG_Comics\连载漫画\<series>\<title>\000_cover.jpg` stays safely below 260 characters without needing Windows LongPaths registry edits.
- **Komga/Kavita compatibility**: Never dump loose `.cbz` files directly at `E:\TG_Comics\` root; placing serialized chapters inside `连载漫画\<series_name>\` allows users to point Kavita or Komga directly at `E:\TG_Comics\连载漫画` and get automatic series grouping!
- **Archive compression (`ZIP_STORED`)**: Always store already-compressed images (`.jpg`/`.png`/`.webp`) inside `.cbz` with `ZIP_STORED` (Method 0) for instant zero-CPU byte-range seeking in Komga, Kavita, Mihon, and our own Web Reader; compress only `ComicInfo.xml` with `ZIP_DEFLATED`.
- **PDF generation**: Install `img2pdf` in `.venv` (`pip install img2pdf`) so `packager.py` takes the lossless, low-RAM fast path for 200–500 page comics instead of decoding 500 PIL Images into RAM at once.

### 4.2 Recommended `ComicInfo.xml` v2.0 Mapping (Anansi Project Standard)
Every `.cbz` generated by `packager` embeds a root-level UTF-8 `ComicInfo.xml`. The `engine` worker should populate `ComicMetadata` from `CoverInfo` + `ClassificationResult`:

| `ComicInfo.xml` Element | Source in `tg-comic-dl` | Notes / Standard Rules |
| :--- | :--- | :--- |
| `<Title>` | `classification.clean_title` (or `custom_title`) | Clean comic / chapter title |
| `<Series>` | `classification.series_name` or `clean_title` | Required by Kavita/Komga for grouping |
| `<Number>` | Parsed chapter/vol number if `连载漫画` (optional) | Enables numeric chapter sorting |
| `<Writer>` / `<Penciller>` | `classification.author` | Extracted from `[社团 (作者)]`, `作者：`, `画师：` |
| `<Genre>` | `classification.category` | Broad shelf (`全彩条漫`, `同人本`, etc.) |
| `<Tags>` | `", ".join(classification.tags)` | Comma-separated `#hashtags` & `【tags】` |
| `<Summary>` | `cover_info.caption` (cleaned) | Original Telegram cover post description |
| `<Web>` | `link.canonical_url` | Canonical `https://t.me/...` source link for traceability |
| `<LanguageISO>` | `"zh"` (default, or auto-detect `"ja"`/`"en"`) | ISO 639-1 2-letter code |
| `<PageCount>` | `cover_count + image_count` | Total image count |
| `<Manga>` | `"No"` if `全彩条漫` else `"YesAndRightToLeft"` | Auto-configures reading direction in Komga/Kavita/Panels |
| `<Format>` | `"Webtoon"` (`全彩条漫`) / `"Doujinshi"` (`同人本`) | Recognized by Kavita/Komga format badges |
| `<Pages>` | `<Page Image="0" Type="FrontCover"/>` + `Story` | 0-based index; marks `000_cover*` as `FrontCover` |

---

## 5. UX Patterns Worth Adopting (Keeping Download Dead Simple)

Borrow the best patterns from **Komga**, **Kavita**, and **LANraragi** without bloating the main download flow:

### 5.1 Two-Tab Layout (Zero Clutter on Landing Screen)
- **Tab 1 — `📥 一键下载` (Default landing screen)**:
  - Keep the exact minimal workflow: Paste links → optional format toggles (`图片文件夹` / `CBZ` / `PDF`) + compact category selector (`✨ 智能自动分类` default, or force a category) → big primary CTA button → Live Queue on the right.
  - Keep proxy, threads/limit, `tdl`/`auto`/`Telethon` engine, `--takeout`, and E: drive root path tucked inside the collapsed `⚙️ 高级设置` drawer.
  - **Smart additions that don't add clutter**:
    - **Duplicate badge/guard**: If pasted link `(chat, post_id)` already exists in `E:\TG_Comics`, show a subtle warning chip (`已在书库中：《标题》`) with an option to skip or force re-download.
    - **Retry buttons on failed jobs**: Add **`重试`** (and on `PrivateDiscussionError`, **`用 Telethon 重试`**) right on the job card.
    - **Live page counter**: Show `42 / 128 页` live during download, plus post-completion category chip (`已自动归类到：E:\TG_Comics\同人本`) with quick **`立即阅读`** button!

### 5.2 Tab 2 — `📚 E盘漫画库` (Komga / LANraragi Inspired)
- **Top Filter & Search Bar**:
  - Category pill bar with live counts (`全部 (128)`, `全彩条漫 (34)`, `同人本 (41)`, `连载漫画 (22)`, ..., `未分类 (3)`).
  - Instant search box (searches `title`, `series_name`, `author`, `tags` via `/api/library?category=...&q=...&sort=...`).
  - Sort selector (`最新下载` / `标题 A-Z` / `页数最多` / `体积最大`) + toolbar buttons: **`🔄 扫描书库`**, **`✨ 整理未分类`**, and an **`E:\ 可用空间`** pill.
- **Responsive Cover Card Grid**:
  - `3:4` aspect-ratio cover cards backed by lazy-loaded `/api/library/<id>/thumb` (`_thumbs/<id>.jpg`, browser-cached).
  - Clean visual badges on hover/corner: category tag, page count (`68P`), format chips (`CBZ` / `PDF`), and `"上次看到 P.14"` resume pill if reading progress exists in `localStorage`.
  - Card click → opens **Built-in Web Comic Reader** immediately; compact action menu for: **改分类** (instant dropdown calling `move_comic_category`), **导出 CBZ / 导出 PDF** (1-click `repackage_folder`), **打开位置** (`explorer /select`), and **删除** (confirmation modal with checkbox "同时删除本地文件").

### 5.3 Built-in Web Comic Reader Overlay (Komga DIVINA / Kavita Inspired)
- **Two reading modes** (auto-selected per category, toggleable anytime):
  1. **条漫连续模式 (Webtoon / Vertical Scroll)** — auto-default for `全彩条漫`: seamless `0px` gap vertical images, width presets (`适屏 820px` / `铺满 100%` / `原图`), native lazy-loading + `IntersectionObserver` updating current page indicator.
  2. **翻页模式 (Single Page — LTR / Manga RTL)**: click left/right screen halves to turn pages, fit-height (`100vh`) default, preload next 2 pages in memory so turning pages feels instantaneous.
- **Essential controls**:
  - Keyboard shortcuts: `← / →` or `A / D` (turn page), `Space` (next / scroll down), `M` (toggle Webtoon/Paged), `F` (fullscreen), `Esc` (close reader).
  - Auto-hiding translucent top/bottom HUD bar with comic title, page scrubber slider (`12 / 68`), reading mode switch, and `localStorage` reading-position persistence keyed by `comic_id`.
- **Direct CBZ + Folder Streaming API**:
  - Serve pages via `GET /api/library/<id>/page/<index>` directly from the comic folder OR from inside its `.cbz` (`zipfile.ZipFile` + `ZIP_STORED` instant read!) with proper MIME `Content-Type` and `Cache-Control: private, max-age=3600`. Works seamlessly even when the user disables `keep_folder`!

---

## 6. Prioritized Implementation Checklist

> **Coordination note**: `src/categorizer.py` + `src/library.py` are owned by `categorizer`, and `src/packager.py` (image integrity, SHA-256 dedup, `ComicInfo.xml`, low-RAM `img2pdf`/Pillow PDF, `repackage_folder`, `generate_cover_thumbnail`) is owned by `packager`. The checklists below target the **`engine`** and **`webui`** workers integrating with those modules.

### A. Checklist for `engine` Worker (`src/tdl_engine.py`, `src/telethon_engine.py`, `src/parser.py`, `src/jobs.py`, optional `src/telegraph_engine.py`)

#### **P0 — Must-Have Reliability, E: Drive Integration & Core Fixes**
- [ ] **Default storage to `E:\TG_Comics` & integrate `categorizer` + `library` + `packager` metadata**:
  - Update `ConfigStore._defaults()` in `src/jobs.py` so `output_dir` defaults to `E:\TG_Comics` (falling back to `project_root / "downloads"` only if `E:\` does not exist), plus add config keys: `classify_mode="smart"`, `skip_duplicates=True`, `use_takeout=False`, `delay_ms=150`.
  - After fetching `CoverInfo` + comment count, invoke `categorizer.classify_comic(...)` & `resolve_target_dir(...)` so comics save directly into `E:\TG_Comics\<category>\...` (and `连载漫画\<series_name>\...`), build `ComicMetadata` (with `title`, `series`, `writer`, `genre`, `tags`, `summary`, `web`, `language_iso`, `manga`), pass it into `organize_and_package(...)`, and call `library.record_comic(...)` upon completion.
- [ ] **Fix `tdl` concurrency flags (`-t` vs `-l` vs `--pool`)**:
  - Separate `threads` (default `1` for image batches, `2–4` for archive attachments) from `limit` (concurrent files, default `4`, max `8`), and pass `--pool 8` + `--reconnect-timeout 2m` + `--delay <delay_ms>ms` (when `>0` or page count `>80`).
- [ ] **Add missing-page verification & 2-pass delta retry in `tdl_engine.py`**:
  - Scan `raw_comments_dir` for valid non-0-byte `{MessageID}_*` files (remove any 0-byte / `.tmp` files).
  - Diff against `filtered.kept_messages`; if any IDs are missing, write a delta JSON of only missing messages and retry up to 2 times with `--skip-same -t 1 -l 2 --delay 500ms` (then `1500ms`) after a short backoff.
  - Record/expose `expected_pages` vs `downloaded_pages` if any pages still fail so the UI shows a transparent partial-download note instead of silent data loss.
- [ ] **Add live page-count progress reporting during `tdl dl`**:
  - While `_run_tdl` runs `tdl dl`, monitor completed files in `raw_comments_dir` every ~0.5s to emit real `on_progress(f"下载中 {done}/{total} 页", pct)` updates between 45% and 82%.
- [ ] **Harden `telethon_engine.py` against `FloodWaitError` & partial failures**:
  - Set `flood_sleep_threshold=30`, `connection_retries=5`, `request_retries=5`.
  - Wrap `_dl_one` with per-file try/retry (up to 3×): cancellable sleep on `FloodWaitError(e.seconds + 1)`, `FileReferenceExpiredError` refresh via `GetReplies`, backoff on network/timeout errors, 0-byte cleanup.
  - Replace raw `asyncio.gather(...)` with `return_exceptions=True` + a slower cleanup retry pass for any failed message IDs.
- [ ] **Add `engine="auto"` seamless `tdl` → `Telethon` fallback**:
  - In `JobManager._worker_loop` (`src/jobs.py`), support `engine="auto"` (recommended default): try `tdl` first; if `PrivateDiscussionError` is raised AND Telethon has valid `api_id`/`api_hash` + existing `.session`, automatically fall back to `download_comic_with_telethon` inside the same job.
- [ ] **Pre-download deduplication & job retry**:
  - Query `library.find_by_source(link.chat, link.post_id)` before running (respecting `skip_duplicates` / per-job `force_redownload` override).
  - Add `JobManager.retry_job(job_id, engine_override=None)` and persist job history/failed jobs across restarts (`data/jobs_history.json`).

#### **P1 — High-Value Capabilities & Speedups**
- [ ] **Install speed & packaging dependencies in `.venv`**:
  - Install `cryptg<0.6` (`cryptg==0.4.0` cp39-win_amd64 wheel) for 10–20× faster Telethon decryption, and `img2pdf` for lossless low-RAM PDF generation. Keep graceful fallback if absent.
- [ ] **Telegraph (`telegra.ph` / `graph.org`) comic support**:
  - Pass `--all` to `tdl chat export --reply` so text-only comments are exported; detect `telegra.ph` / `graph.org` URLs in pasted links, cover captions, and comment replies.
  - Implement a compact `src/telegraph_engine.py` using `https://api.telegra.ph/getPage/{path}?return_content=true` (and `api.graph.org` + HTML fallback) routed through `opts.proxy`, feeding downloaded images into the standard categorizer/packager/library pipeline.
- [ ] **Add `tdl login -T desktop` mode & inter-job batch pacing**:
  - Support `mode="desktop"` in `launch_tdl_login_terminal` alongside `qr` and `code`.
  - Add a 2–3s cooldown between consecutive jobs in a multi-link batch queue to prevent `chat export` flood waits.

#### **P2 — Nice-to-Have Power Features**
- [ ] **Optional `--takeout` flag** (default `False`, opt-in in Advanced Settings) with clear handling/message if `TAKEOUT_INIT_DELAY` is returned.
- [ ] **Optional `channel_name` / real Telegram channel title extraction** from `tdl chat ls` cache or Telethon `entity.title` so `channel` classification mode and `ComicInfo.xml` `<Publisher>` use human-readable channel names instead of numeric IDs.

---

### B. Checklist for `webui` Worker (`src/server.py`, `web/index.html`)

#### **P0 — Must-Have API Endpoints & Clean Two-Tab UI**
- [ ] **Library & Reader REST API in `src/server.py`**:
  - `GET /api/library` — query params `category`, `q`, `sort`; returns `{comics, stats, disk_free_bytes, library_root}`.
  - `GET /api/library/<id>/thumb` — streams `_thumbs/<id>.jpg` (fallback to page 0) with `Cache-Control: private, max-age=3600`.
  - `GET /api/library/<id>/pages` — returns `{id, title, category, page_count, recommended_mode, pages: [{index, name}]}`.
  - `GET /api/library/<id>/page/<index>` — streams image directly from folder OR from inside `.cbz` (`zipfile`) with correct `Content-Type` and caching headers (strict path-traversal checks!).
  - `POST /api/library/<id>/category` — calls `library.move_comic_category(id, new_category)`.
  - `POST /api/library/<id>/repackage` — 1-click on-demand `{make_cbz, make_pdf}` using `packager.repackage_folder(...)` and updates DB paths.
  - `DELETE /api/library/<id>` (or `POST /api/library/<id>/delete`) — calls `library.delete_comic(id, delete_files=...)`.
  - `POST /api/library/scan` and `POST /api/library/auto-organize` — triggers `scan_library()` and `auto_organize_uncategorized()`.
  - `POST /api/jobs/<id>/retry` — retries failed/cancelled job (accepts optional `{engine: "telethon"}` for 1-click private-discussion retry!).
  - `POST /api/jobs/check-duplicates` — lightweight pre-check for pasted links against `library.find_by_source(...)`.
- [ ] **Keep Download Tab (`📥 一键下载`) dead simple while wiring new features**:
  - Clean top tab switch: **`📥 一键下载`** | **`📚 E盘漫画库 (N)`**.
  - On Download tab: add compact category dropdown (`✨ 智能自动分类` + manual categories), duplicate warning pill if link is already in library, real-time `downloaded/total` progress display, category badge + **`立即阅读`** button on finished jobs, and **`重试` / `用 Telethon 重试`** on failed jobs.
  - In collapsed `⚙️ 高级设置`: separate `并发文件数 (-l)` cleanly, expose `engine` options (`自动模式：优先 tdl，私密讨论组自动切 Telethon` / `仅 tdl` / `仅 Telethon`), `classify_mode` (`智能分类` / `按频道` / `按作者` / `按月份`), and `E:\TG_Comics` library path.
- [ ] **Build `📚 E盘漫画库` Cover Grid View**:
  - Category filter pills with counts & sizes, instant search input (debounced 200ms), sort selector, `扫描书库` & `一键整理未分类` buttons, and `E:\ 剩余空间` indicator.
  - Responsive 3:4 cover cards (`loading="lazy"`) with page count badge, category pill, CBZ/PDF/Folder badges, and quick actions: **阅读** / **改分类** / **导出 CBZ/PDF** / **打开文件夹** / **删除确认**.

#### **P1 — Built-in Web Comic Reader & Polish**
- [ ] **Built-in Fullscreen Web Comic Reader modal/overlay**:
  - **Webtoon Continuous Scroll mode** (auto-default when `category === "全彩条漫"`): seamless vertical strip, width toggle (`适屏 820px` / `铺满` / `原图`), `IntersectionObserver` live page tracking.
  - **Paged mode** (auto-default for manga/doujinshi/tankobon): single-page fit-height, LTR / RTL toggle, click left/right edges to turn pages, preload `index + 1` and `index + 2`.
  - Keyboard shortcuts (`←/→`, `A/D`, `Space`, `M`, `F`, `Esc`), auto-hiding top/bottom HUD with page range slider, and `localStorage` reading progress persistence (displaying a `"继续看到 P.X"` resume indicator on library cards).
- [ ] **Smarter polling & job UX**:
  - Poll `/api/jobs` at `1000ms` when a job is active and back off to `4000ms` when idle (less local CPU/DOM thrash while preserving scroll position inside open log boxes!).
  - Preserve open log `<details>` scroll position rather than wiping the whole DOM on every poll when logs haven't changed (simple JSON diff/hash check).
  - Support `tdl` Desktop 1-click session import button alongside QR & Phone Code in the login banner.

#### **P2 — Nice-to-Have UX Delights**
- [ ] **Batch category move** (multi-select checkboxes in library view to move multiple comics to a category at once).
- [ ] **Customizable `categories.json` rule editor modal** in Advanced Settings so power users can add custom keywords/authors without editing JSON by hand.
- [ ] **Clipboard paste shortcut & drag-and-drop `.txt` link list** onto the download textarea.
