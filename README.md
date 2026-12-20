# tg-comic-dl · 纸飞机资源下载器

[![CI](https://github.com/jjh-python667/tg-comic-dl/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/jjh-python667/tg-comic-dl/actions/workflows/ci.yml)
[![License MIT](https://img.shields.io/badge/license-MIT-238636.svg)](LICENSE)
[![Python 3.9 and 3.11](https://img.shields.io/badge/Python-3.9%20%7C%203.11-3776AB.svg)](.github/workflows/ci.yml)
[![Node.js 22 UI tests](https://img.shields.io/badge/Node.js-22%20UI%20tests-43853d.svg)](tests/test_ui.js)

把 Telegram 帖子和评论区里的漫画、视频和小说整理成带封面的本地资源库。先用内置示例包翻几页，再决定是否登录。

*Windows downloader and local media library for Telegram threads and Telegraph series. Try the built-in sample library without an account.*

**[在线试读《晴空物语》](https://jjh-python667.github.io/projects/tg-comic-dl.html#read)** · [下载源码 ZIP](https://github.com/jjh-python667/tg-comic-dl/archive/refs/heads/main.zip) · [安装脚本](scripts/setup.ps1) · [更新日志](CHANGELOG.md) · [报告问题](https://github.com/jjh-python667/tg-comic-dl/issues/new/choose)

网页试读展示内置示例包的 6 页漫画，无需安装或登录。想试视频、小说和本地书架，按下方步骤启动桌面端。

![下载页中已选择 5 GB 和 300 项限额，可使用剪贴板、收藏夹、频道与范围链接](docs/screenshots/download.webp)

## 第一次运行

准备 Windows 10/11、[Python](https://www.python.org/downloads/windows/) 和 Git。推荐 64 位 Python 3.11，兼容 3.9。打开 PowerShell 执行以下命令。首次安装需要联网。

```powershell
git clone https://github.com/jjh-python667/tg-comic-dl.git
cd tg-comic-dl
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup.ps1
.\.venv\Scripts\python.exe -m src.server
```

以后可双击 [启动漫画下载器.bat](启动漫画下载器.bat)。浏览器默认打开 [127.0.0.1:18666](http://127.0.0.1:18666)，端口占用时以终端打印的地址为准。

1. **先试读。** 在空队列中选「加载本地示例包」，或点「一键试用 → 生成本地示例包」。点《晴空物语》的封面，用左右键翻页，按 `Esc` 返回。「一键清空全部试用」只处理标记为试用的项目。
2. **选好目录。** 首次启动使用项目下的 `downloads/`。可在「高级设置」更改，新设置不会自动搬迁已有文件。程序会生成 `config.json`，无需手动复制[示例配置](config.example.json)。
3. **按需登录。** 用「扫码登录」或双击 [首次登录Telegram(扫码).bat](首次登录Telegram%28扫码%29.bat)，在手机「设置 → 设备 → 连接桌面设备」授权。只处理有权访问和保存的内容。

安装脚本仅在缺少对应文件时创建 `.venv`、安装 [Python 依赖](requirements.txt)、下载并校验 [iyear/tdl v0.20.4](https://github.com/iyear/tdl/releases/tag/v0.20.4)。已有虚拟环境只检查导入。Windows 新安装使用 pywin32 创建中文快捷方式，旧环境仍可使用原有的 PowerShell 方式。已有 `bin/tdl.exe` 和 `config.json` 保持原样。可追加 `-SkipTdl` 仅安装 Python 环境，或用 `-Python "python.exe"` 选择解释器。

## v2.0 可视化资源浏览器：看得见，选得准，锁定下载

桌面端已升级为**侧边栏 11 视图 + 顶部全局搜索/粘贴栏 + 底部持久待下载清单**布局，所有 10 种下载与资源发现方式统一汇聚至**下载前可视化预览（Visual Inspector）→ 统一待下载清单（Cart）→ 清单快照锁定下载**，同时完整保留原有快捷直下方式：

| 下载方式 | 入口与能力 |
| --- | --- |
| 🔗 链接解析 & 💬 评论区精准下载 | 在线展开主帖与评论区真实文件、零流量 `PhotoStrippedSize` 缩略图与体积；支持 **8 种独立下载范围**，单条 `?comment=` 链接默认仅选该评论、同帖不同评论互不合并 |
| ⚡ 跨越式评论跳转穿透 | 针对主帖仅放封面、必须点「N 条评论 >」跳入未加入审批制私密讨论组（`申请加入群组`）的场景，自动跨帖预览评论区，并采用三层下载穿透（`tdl -f` → `tdl -u ?comment=` 直链 → Telethon `messages.GetReplies` 直连） |
| 📺 频道浏览 & 📦 范围下载 | 封面卡片墙展示预估图片+文件体积与评论数；支持按消息编号、发布日期或锚点前后条数批量拉取预览 |
| 🔍 跨频道搜索 & ⭐ 收藏夹下载 | 结合 Telethon 服务端全历史搜索、频道在线窗口与本地 SQLite 浏览索引；收藏夹支持转发帖直跳评论预览 |
| 📋 剪贴板监听 & 🔔 自动追更 | 剪贴板可切换「快捷直下 / 进待选收件箱」；订阅支持作品关键词、排除词、最低清晰度与入清单动作 |
| 🧲 文件拖入 & 🗂️ 缺集补全 | 支持拖入 `.txt`、`.csv`、Telegram 导出 `result.json` 与 `.tgcart.json` 方案；自动识别本地连载缺集与重复话数并在频道一键寻源 |

### 七重防误下载机制

1. **来源确认**（频道、原帖编号、评论位置、发布者） · 2. **内容确认**（缩略图灯箱、分辨率/时长/体积与智能分组） · 3. **范围确认**（8 种独立模式，绝不擅自扩大相册或评论区） · 4. **文件级去重**（SQLite `downloaded_assets` 台账 + 跨作品去重，已下载默认不选） · 5. **隐藏项提醒**（筛选隐藏已勾选文件时弹出强提醒条） · 6. **容量确认**（未知大小独立计数 + 目标磁盘实时剩余空间校验） · 7. **清单快照锁定**（仅下载确认锁定的消息清单，下载或等待期间评论区新增内容绝不擅自拉取）。

## 选择下载方式

| 场景 | 入口 | 操作 |
| --- | --- | --- |
| 正在电脑上浏览 | 剪贴板自动监听 | 主动开启，复制消息链接后入队，用完可关闭 |
| 手机上暂存了多条资源 | 从收藏夹拉取 | 读取 Saved Messages 中的链接和直存媒体，选择后入队 |
| 同一个频道持续更新 | 频道批量选下、追更检查 | 按条数或时间浏览，订阅后增量检查新帖 |
| 已有清单 | 直接粘贴或拖入 TXT | 每行一个链接，支持 `https://t.me/example_series/101-108` 的范围写法 |

可按漫画、动漫视频、小说筛选。GB 和文件数上限可同时设置，先触达的限制生效，`0` 表示不限。选择「整轮累计」或「单个任务」，再决定立即停或等当前作品完成。中断后可恢复未完成队列。

## 先核对帖子，再下载

粘贴链接或拖入 TXT 即可在本地展开范围、合并重复帖子、检查入库文件和活跃队列。也能从频道或收藏夹勾选后点「转入预览」。频道支持按预估大小筛选，主帖体积不包含评论区和未知大小的媒体。筛选会保留已勾选项，请留意隐藏项计数。

- 支持 [Telegram 消息深链](https://core.telegram.org/api/links#message-links)，例如 `tg://resolve?domain=example_series&post=123`、`tg://privatepost?channel=12345678&post=123`。仍需账号拥有相应访问权限。
- 每段范围按编号从小到大取前 200 帖，预览单批最多 500 个不同帖子。无效行和截短范围会给出提示。预览不连接 Telegram，无法确认帖子是否存在。
- 按频道标识、原帖编号与评论编号去重，同一原帖下的不同 `?comment=` 评论链接保持独立、不再合并。公开用户名和私密数字标识无法离线互认。已有本地文件默认不选，可显式强制重下，队列中的帖子不会重复入队。
- 「只选当前来源」替换当前勾选，「全选新帖」跨来源选择。可导出已选 TXT。只提交一部分时保留原文并清空选择。合并已有清单后也需重新勾选。

| 本批方案 | 媒体与保存方式 | 线程数 / 并发上限 |
| --- | --- | --- |
| 弱网稳定 | 沿用内容类型，仅原件 | 1 / 1 |
| 频道图集 | 漫画图集，去重、保留原图和 CBZ | 1 / 3 |
| 视频原片 | 视频原件 | 2 / 2 |
| 电子书 | 小说原件 | 1 / 2 |

临时方案只在预览区提交时生效。保留现有限额、目录、代理、引擎和登录配置，不清零本轮计数。直接从频道和收藏夹入队使用常规设置。

## 从下载到阅读

```mermaid
flowchart LR
  A[链接或订阅] --> B[队列与限额]
  B --> C[tdl 或 Telethon]
  B --> D[Telegraph / Teletype]
  C --> E[去重与分类]
  D --> E
  E --> F[文件夹 / CBZ / PDF / 原文件]
  F --> G[(SQLite 索引)]
  G --> H[本机阅读器]
  G --> I[可选局域网只读访问]
```

![试用资源库的小说、视频、条漫和单页漫画封面及分类筛选](docs/screenshots/library.webp)

- **漫画**可保留原图、生成带 `ComicInfo.xml` 的 CBZ 或导出 PDF。支持竖滚、左右翻页、日漫方向和进度记忆。
- **视频**保留原文件，支持 HTTP Range 拖动播放。**小说**支持 TXT、Markdown 和 EPUB 分章阅读。
- **资源库**提供十类默认分类，可按频道、作者、年月或智能规则归档，还能扫描目录、查重和清理缓存。

![内置单页阅读器完整显示合成示例晴空物语的第二页](docs/screenshots/reader.webp)

截图来自隔离目录的 1280 × 800 无头 Edge。链接、容量和书库均为演示数据。

## 常见问题

**提示找不到 tdl 或初始化中途失败？**

在仓库根目录重跑安装脚本。若已有环境缺包，先执行 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`。下载受阻时可手动从上述官方 Release 选取对应 Windows ZIP，核对 SHA-256 后将 `tdl.exe` 放进 `bin/`。校验不符请停止安装。

**已登录却无法读取频道？**

先用「一键试用」中的环境体检核对代理与登录状态，再确认账号的频道权限。自动模式优先使用 tdl，已单独配置并登录 Telethon 时可在部分会话错误下回退。请勿公开配置、会话文件、代理地址或二维码。

**怎样在手机上阅读？**

默认只监听回环地址。在可信 Wi-Fi 下用 `.\.venv\Scripts\python.exe -m src.server --lan` 启动。局域网客户端只能读，仍可获取媒体文件。请勿暴露到公网。不再共享时关闭服务并按默认方式重启。

**可以用命令行吗？**

`.\.venv\Scripts\python.exe -m src.server --help` 显示选项。`--cli` 接收一个或多个链接，可与 `--max-gb 5 --max-files 300 --media-mode comic` 合用。`--no-browser` 关闭自动打开网页。

## 本地验证

安装 Python 依赖后，使用 Node.js 22 运行前端测试和资源检查。无需登录 Telegram。

```powershell
.\.venv\Scripts\python.exe -m compileall -q src tests
.\.venv\Scripts\python.exe -m unittest discover -s tests
node tests/test_ui.js
node scripts/check-assets.mjs
```

[早期工程调研](docs/github_research.md) · [历史审计与性能基准](docs/audit-2026-12-19.md) · [CI 配置](.github/workflows/ci.yml)

本项目源码采用 [MIT](LICENSE)。[tdl](https://github.com/iyear/tdl) 是独立运行的外部程序，按其 [AGPL-3.0 许可](https://github.com/iyear/tdl/blob/master/LICENSE) 分发，本仓库及 Release 源码包不内置该程序。
