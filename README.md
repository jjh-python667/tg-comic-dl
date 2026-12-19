# 纸飞机资源一键下载器 & E盘资源库 (`tg-comic-dl`)

> **One-stop Telegram comment-section comic, anime/video, novel & Telegraph/Teletype downloader with a 10-category SQLite local library, CBZ (`ComicInfo.xml`) / low-RAM PDF packager, and built-in Comic / EPUB / HTTP-Range Video web readers.**

[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform Windows](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?logo=windows&logoColor=white)](#快速部署与安装)
[![Tests 201 Py + 4 JS](https://img.shields.io/badge/Tests-201%20Python%20%2B%204%20JS%20Passing-2ea44f)](#审计优化与本地性能基准)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

专为 **Telegram 频道与评论区** 打造的 Windows 一站式资源下载器与本地媒体库：支持 **评论区漫画图集、动漫番剧、影视视频、电子小说（TXT / MD / EPUB / MOBI / AZW3）** 以及 **`telegra.ph` / `graph.org` / `teletype.in`** 连载链接抓取。下载完成后自动智能归类入库至 **`E:\TG_Comics`**（可自定义目录），自带零前端构建的单页 Web UI、全屏漫画阅读器、EPUB 分章小说阅读器、支持进度条拖动的视频播放器与手机局域网扫码观看。

---

## 核心特性 / Key Features

### 1. 多源多媒体抓取 + 双引擎自动回退
- **全格式覆盖**：支持一键切换内容模式（`全部资源` / `仅漫画图集` / `仅动漫视频` / `仅电子小说`），自动过滤小尺寸贴纸、表情包与语音，同时支持有评论区帖子自动抓全评论、主帖直发视频/小说直接下载。
- **双引擎协作（`auto` 推荐模式）**：优先调用 [`iyear/tdl`](https://github.com/iyear/tdl) 极速并发下载（免填 API，支持二维码 / 手机号 / 导入 Telegram Desktop `tdata`）；遇未加入的私密讨论组（`CHANNEL_PRIVATE`）时，若已配置 Telethon 会自动无感切换接管，并支持 `cryptg` 硬件级 AES-IGE 加速与 `FloodWait` 可取消退避。
- **Telegraph / Teletype 连载爬虫**：原生支持直接粘贴或从频道封面/评论正文/内联按钮中自动提取 `telegra.ph`、`graph.org`、`teletype.in` 链接，自动跟随「下一话」连载链并在 `telegra.ph` ↔ `graph.org` 之间故障切换。
- **稳健防漏页机制**：大小文件（≥5 MB）自动分批调优并发（小图低线程防限流、大文件多线程提速），支持相册多锚点探测、0 字节/短文件清理与按缺失消息 ID 增量补漏重试。

### 2. `E:\TG_Comics` 10 分类本地 SQLite 资源库
- 基于 SQLite WAL 索引（`_library.db`）与自动封面缩略图（`_thumbs/`），下载即入库，默认按内容类型、标题、系列与关键词智能归入 **10 大分类**：
  - `动漫番剧\` · `视频影视\` · `电子小说\` · `全彩条漫\` · `同人本\` · `图集画册\` · `连载漫画\<系列名>\` · `单行本\` · `短篇漫画\` · `未分类\`
- 支持 **4 种归类策略**（智能分类 / 按频道 / 按作者 / 按年月），可在 Web 设置里自定义 `categories.json` 规则。
- 内置 **扫描存量目录入库**、**一键整理未分类**、**按来源与规范化标题查重** 与 **孤立缓存/缩略图清理**；目录结构兼容 Komga / Kavita / Mihon。

### 3. CBZ（`ComicInfo.xml`）与低内存无损 PDF 打包
- **图片文件夹 / CBZ / PDF 任选**：漫画支持保留原图文件夹、打包 `ZIP_STORED` 零解压 `.cbz`（内嵌 Anansi v2.0 标准 `ComicInfo.xml`，自动写入标题/系列/作者/标签/阅读方向与封面标记）及基于 `img2pdf` 的低内存无损 `.pdf`（无重压缩，大部头漫画不爆内存，缺包时自动回退 Pillow）。
- **SHA-256 页面去重 + 原子落盘**：自动剔除重复页与损坏图片；大视频优先同卷硬链接、跨卷临时复制后原子发布，避免二次拷贝或残缺半成品；视频与小说原样保存，不生成空 CBZ/PDF。

### 4. 内置三大 Web 阅读器 / 播放器 & 手机扫码看漫
- **全屏漫画阅读器**：支持目录与 `.cbz` 零解压直读，提供 **条漫无缝竖滚** / **单页翻页（左→右 / 日漫右→左）**、快捷键（`←/→`、`A/D`、`Space`、`M`、`F`、`Esc`）与本地页码记忆。
- **HTML5 流式视频播放器**：后端完整实现 HTTP `Range` (`206 Partial Content`) 与 `HEAD`，电脑及同 Wi-Fi 手机浏览器均可流畅拖动进度条，支持多集选集与原文件下载。
- **在线小说阅读器（TXT / MD / EPUB）**：自动识别 UTF-8 / GB18030 / GBK / Big5 / UTF-16 编码；纯 Python 内置 `.epub` 解析器自动提取封面与章节目录，支持主题/字号调节与键盘切章。
- **手机局域网扫码看片/看漫**：默认仅监听本机 `127.0.0.1:18666`；按需开启「局域网共享」或 `--lan` 后，可生成二维码供同 Wi-Fi 手机/平板只读访问。

### 5. 实时 GB / 数量自动停止限额 & 断电队列恢复
- 主界面直接配置 **下满指定 GB 自动停**（快捷 `1G / 5G / 10G`）与 **下满指定张数/个数自动停**（快捷 `100 / 300`），支持 `立即停全部` / `下完当前这部再停` 及 `整轮累计` / `单任务` 作用域，触达限额安全保留完整文件并暂停队列。
- 任务卡片实时显示下载速率（`MB/s`）与 ETA；异常退出或断电时自动保存未完成队列，重启后一键恢复。

### 6. 4 种高效下载工作流
1. **📋 剪贴板自动监听**：开启监听后在 Telegram 桌面端右键「复制消息链接」，后台自动识别并入队，触达限额自动暂停。
2. **⭐ 手机收藏夹同步**：手机端刷到资源转发或直发至 Saved Messages，电脑端一键拉取未下载项（兼容转发链接与 `tg://saved/<id>` 直存媒体）批量入队。
3. **📡 频道批量选下 & 追更订阅**：按条数（30/60/100）或时间（7/30 天）翻页深扒频道帖子，支持类型筛选与已下载标记；收藏常追频道至 `data/subscriptions.json`，一键检查增量新帖。
4. **✏️ 批量 / 范围链接直贴**：支持多行粘贴、拖入 `.txt` 清单及范围语法 `https://t.me/channel/100-120`（私密频道 `https://t.me/c/123456/10-20`）与 Telegraph/Teletype 链接。

### 7. 免登录「一键试用中心」
首次启动无需登录 Telegram，点击顶部 **「🎯 一键试用」** 即可体验完整闭环：
- **1 秒生成全能体验库**：合成高清漫画、全彩条漫、2 集可播放 MP4 番剧与带封面 4 章 EPUB/TXT 小说，立即体验阅读器与播放器。
- **公网 Telegraph 实网试跑 & 2 张自动停限额演练**：通过当前代理验证真实下载、分类、CBZ+PDF 打包与防爆盘限额。
- **环境一键体检 & 隔离清空**：自动检测代理、`tdl`、E 盘空间、加速包与登录态；所有试用作品带独立标签，一键清空绝不误删真实下载内容。

---

## 项目架构 / Architecture

```text
tg-comic-dl/
├── 启动漫画下载器.bat             # Windows 一键启动 Web UI（默认 http://127.0.0.1:18666）
├── 首次登录Telegram(扫码).bat     # 首次引导 tdl 扫码 / 验证码 / Desktop 导入登录
├── requirements.txt               # Python 依赖清单
├── config.example.json            # 脱敏配置模板（首次启动自动生成本地 config.json）
├── LICENSE                        # MIT 协议
├── assets/
│   └── app.ico                    # 桌面快捷方式自定义图标
├── bin/
│   └── .gitkeep                   # 将下载的 iyear/tdl 二进制放置于 bin/tdl.exe
├── web/
│   └── index.html                 # 零外部依赖单文件 Web UI（下载队列 / 资源库 / 三大阅读器 / 试用中心）
├── src/
│   ├── server.py                  # 本地 HTTP 服务、REST API、HTTP Range 流式服务与 CLI 入口
│   ├── jobs.py                    # 配置持久化、队列调度、速率/ETA、GB/数量限额与中断恢复
│   ├── tdl_engine.py              # tdl 内核调用、评论锚点探测、分批并发与按消息增量补漏
│   ├── telethon_engine.py         # Telethon 回退引擎（支持未加入私密讨论组与 FloodWait 退避）
│   ├── telegraph.py               # telegra.ph / graph.org / teletype.in 连载抓取与镜像切换
│   ├── parser.py                  # 链接/范围/按钮 URL 提取、评论媒体筛选与封面识别
│   ├── categorizer.py             # 10 分类智能规则引擎（支持 4 种模式与自定义 categories.json）
│   ├── packager.py                # 图像完整性校验、SHA-256 去重、CBZ(ComicInfo.xml) 与低内存 PDF
│   ├── library.py                 # SQLite WAL 索引、封面缩略图、CBZ/目录分页直读与查重清理
│   ├── epub_reader.py             # 纯 Python EPUB 分章解析器与多编码 TXT/MD 阅读引擎
│   ├── channels.py                # 已订阅频道批量浏览、服务端筛选与收藏夹同步
│   ├── subscriptions.py           # 频道追更游标管理与增量查新
│   ├── clipboard_watch.py         # Windows 剪贴板自动监听（含 64 位长度与 4 MiB 安全上限）
│   ├── trial.py                   # 免登录试用中心（体验库生成、实网试跑、环境诊断与安全清理）
│   ├── proxy_detect.py            # Windows 系统代理自动检测
│   ├── shortcut.py                # Windows 桌面快捷方式一键生成
│   └── storage.py                 # 同目录临时文件原子替换工具
├── tests/                         # 201 项 Python 单元测试 + 4 项 Node.js UI 测试 + 本地性能基准
└── docs/
    ├── audit-2026-12-19.md        # 深度代码审计、稳定性修复与基准验收报告
    └── github_research.md         # 开源下载器/漫画库调研与架构设计文档
```

---

## 快速部署与安装 / Setup

### 环境要求
- **操作系统**：Windows 10 / 11 (x64)
- **Python**：3.9+（推荐 3.9 – 3.12）
- **下载内核**：[`iyear/tdl`](https://github.com/iyear/tdl/releases) Windows x64 可执行文件
- **可选**：Node.js 18+（仅运行前端行为测试 `tests/test_ui.js` 时需要）

### 1. 克隆仓库并安装 Python 依赖

```powershell
git clone https://github.com/jjh-python667/tg-comic-dl.git
cd tg-comic-dl

# 创建并激活项目虚拟环境
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\pip.exe install -r requirements.txt
```

> **提示**：Windows + Python 3.9/3.10 会通过 `requirements.txt` 自动安装 `cryptg<0.6` 预编译加速轮子；若使用 Python 3.11+，可按需运行 `.\.venv\Scripts\pip.exe install cryptg` 加速 Telethon。

### 2. 下载 `tdl.exe` 放入 `bin/`

1. 前往 [`iyear/tdl` Releases](https://github.com/iyear/tdl/releases) 下载最新 Windows 压缩包（例如 `tdl_Windows_64bit.zip`）。
2. 将其中的 `tdl.exe` 解压放置到项目目录的 **`bin\tdl.exe`**（也可将其加入系统 `PATH`）。

### 3. （可选）初始化配置文件

首次启动会自动检测 Windows 系统代理（如 `http://127.0.0.1:7897`）并生成本地 `config.json`。如需提前自定义：

```powershell
Copy-Item config.example.json config.json
```

### 4. 登录 Telegram 并启动

1. **免登录体验**：直接双击 [`启动漫画下载器.bat`](启动漫画下载器.bat)，浏览器打开 `http://127.0.0.1:18666` 后点击右上角 **「🎯 一键试用」**。
2. **首次登录 Telegram**：双击 [`首次登录Telegram(扫码).bat`](首次登录Telegram(扫码).bat)（或在网页右上角点「扫码登录」），用手机 Telegram → **设置 → 设备 → 连接桌面设备** 扫码授权（只需一次，免填 API；也支持传参 `code` 手机号验证或 `desktop` 直接导入 Telegram Desktop 会话）。
3. **创建桌面快捷方式**：在网页右上角点击 **「🖥 桌面快捷方式」**，或执行：
   ```powershell
   .\.venv\Scripts\python.exe -m src.shortcut
   ```
4. **命令行模式（CLI）**：
   ```powershell
   # 开启局域网手机扫码看漫（监听 0.0.0.0:18666）
   .\.venv\Scripts\python.exe -m src.server --lan

   # 直接命令行下载并设置 5 GB / 200 文件自动停限额
   .\.venv\Scripts\python.exe -m src.server --cli "https://t.me/your_channel/100-105" --max-gb 5 --max-files 200 --media-mode all
   ```

---

## 审计优化与本地性能基准 / Audit & Benchmarks

项目经过一轮系统性代码审计与 Codex 深度优化（详见 [docs/audit-2026-12-19.md](docs/audit-2026-12-19.md)），涵盖评论空锚点与相册封面去误判、FloodWait 冷却共享、SQLite 路径索引与分页查询、目录/EPUB 缓存、原子写入落盘、局域网只读隔离与前端弹窗无障碍焦点管理。

### 自动化测试验证

```powershell
# 运行 201 项 Python 单元测试 / 集成测试 / 回归测试（默认开启警告检查，0 警告通过）
.\.venv\Scripts\python.exe -W default -m unittest discover -s tests

# 运行 4 项前端交互行为测试
node --test tests/test_ui.js

# 运行可复现本地性能基准
.\.venv\Scripts\python.exe -m tests.bench_local
```

### 本地性能基准（3,000 条库记录 / 350 个文件，取中位数）

| 本地操作 | 优化前 (ms) | 优化后 (ms) | 提升倍数 |
| :--- | ---: | ---: | ---: |
| 200 条频道来源未命中查询 | 1818.94 | **21.04** | **86.5×** |
| 试用项统计 | 55.92 | **7.05** | **7.9×** |
| 新路径入库 | 984.48 | **9.18** | **107.2×** |
| 350 文件下载进度快照 | 101.62 | **1.20** | **84.7×** |
| 连续读取其中 12 页 | 1326.27 | **59.64** | **22.2×** |

---

## 安全与隐私说明 / Security Notes

- **默认仅本机访问**：Web 服务默认绑定 `127.0.0.1:18666`。仅在主动勾选「局域网共享」或使用 `--lan` 时开放局域网访问；局域网模式严格执行 **只读边界**——隐藏本机绝对路径与凭证字段、校验来源与 `Host`、禁止远程触发重新打包（返回 `403`）或修改/删除本地库。
- **输入与归档安全**：删除接口严格校验布尔值 `delete_files`；拒绝超过 `1 MiB` 的 API 请求体与超过 `4 MiB` 的剪贴板内容；针对异常压缩包实施单图 `96 MiB`、整本解包缓存 `4 GiB`、`ComicInfo.xml` `4 MiB` 限制及路径穿越防护。
- **本地隐私隔离**：`.gitignore` 已默认排除 `config.json`、`*.session*`、`data/`、`downloads/`、`*.db*`、`.venv/` 与 `bin/*.exe`，请勿将个人代理配置、Telegram 会话或 `telethon_api_hash` 提交到公共仓库。

---

## 致谢与协议 / Credits & License

- 底层下载与协议生态致谢：[`iyear/tdl`](https://github.com/iyear/tdl)、[`Telethon`](https://github.com/LonamiWebs/Telethon)、[`img2pdf`](https://gitlab.mister-muffin.de/josch/img2pdf)、[`Anansi ComicInfo.xml`](https://github.com/anansi-project/comicinfo)。
- 本项目基于 [MIT License](LICENSE) 开源；仅供个人学习与本地媒体整理归档使用，请遵守所在地区法律法规及目标频道/平台的服务条款。
