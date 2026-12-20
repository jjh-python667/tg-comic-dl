# 更新日志 · Changelog

## 未发布 · 2026-12-20

- **P0–P2 可靠性与日常体验深度优化**：
  - **严格锁定页位打包与逐成员核验**：重构 `_prepare_delivery` / `_stage_locked_items` / `organize_and_package(image_slots)` 与 CBZ 逐成员 SHA-256 校验，120 页补页、双封面混排复用与重启补取绝不覆盖或打乱页序；支持 CBZ 调包错页检出与仅留 PDF 被替换时的 `pdf_sha256` 核验；跨作品共享封面（含仅保留 CBZ 场景）真正减少重复网络请求同时保留各书独立逻辑页位；补齐 Telethon 异群同号消歧。
  - **评论未核实守卫、精准外链选页与真实额度控制**：分离范围核实/媒体核验/归档三态，预期有评论但未核实时明确提示「评论区未核实」并要求显式确认仅存主帖；修复 Telegraph `author_name` 契约与按选页精准抓取；三引擎真实派发点全面接入 `QuotaGuard` 预留/结算/释放；区分 6 种 `tdl` 登录状态（65,536B 空壳不误判已登录）并与 Telethon 独立。
  - **窄屏首页收束、筛选不丢焦点与全渠道闭环**：首页收束为唯一主输入框且空清单自动收起底栏（360×800 / 390×860 零遮挡、零横向溢出）；文件筛选局部刷新保留输入焦点与中文 IME；统一多链接混合粘贴、剪贴板防自身回环、投递目录原子持久化收件箱、目录精确章节匹配（12 ≠ 12.5 ≠ 异作）、本地书参考对齐补齐、中文指令真实只读检查（`advance_cursor=false`）、阅读器上下文回流与长 TXT/EPUB 安全阅读；离线零登录沙箱示例（第 73 页完整闭环）与脱敏规则导出零泄露。
- **v2.1 智能资源管理器全面升级（36 工作流 · 逐页核验 · 30 秒真实组件演示）**：
  - **队列持久化与恢复加固（T01–T02）**：拆分活动/可恢复任务与已终结历史，500+ 排队任务重启及恢复中再次崩溃均保留原 ID 零丢失；持久化失败主动报错回滚；完整保留 `?comment=`、`?thread=`、`?single` 语义与跨讨论组 `(source_chat_id, msg_id)` 严格隔离；支持 `idempotency_key` 幂等防双击重复提交。
  - **逐页核销、单页精准补取与独立归档修复（T03–T06, T09）**：实现 `reconcile_manifest_delivery` 按锁定逻辑槽位逐项核验（第 73 页损坏不会被重复文件数量掩盖）；上线 30 秒纯本地真实组件演示（`src/demo_flow.py`：2 封面 → 120 页双管理员正文 → 第 57 页复用 → 第 73 页损坏 → 一键只补 1 页 → CBZ 与 `ComicInfo.xml` 校验 → 直接开读）；支持仅重做 PDF/CBZ（可从已核验 CBZ 重建 PDF 且保留旧包）。
  - **长视频无进度超时与原子限额（T07–T08）**：Telethon 大文件改用停滞检测看门狗（持续推进 2048 秒不误超时）；`QuotaGuard` 支持并发原子名额预留、在途调低限额即时生效、已观测字节不回退，及源文件+打包副本+安全余量分离式磁盘校验。
  - **高传播特色引擎（T10–T13）**：本地确定性中文意图指令框（`src/intent_parser.py`，8 句行为用例全过，检查模式保证 0 次媒体下载、防外部注入）；置顶目录一键整理（`src/catalog.py`，分离本地已有/多译本冲突/无权限/缺失可补）；旧书 CBZ/文件夹 SHA-256+dHash 补页与版本升级对照（`src/repair.py`）；按容量预算整话装包（`src/offline_pack.py`）；可撤销/可预演频道习惯规则（`src/habit_rules.py`）；收藏夹增量游标与旧帖补档差异监测（`src/monitor.py`）；安全多格式导入与只读投递目录（`src/importers.py`）；低风险脱敏导出预览与 11 类人话诊断（`src/share_export.py`）。
  - **现代双主题 UI/UX 重塑（T14–T16）**：首屏合一主输入区与回访续做看板、深/浅双高对比主题切换、可折叠侧栏、1440/1024/390 响应式适配、1000 项分批预览与 Shift/Ctrl/撤销选择、阅读器尾页续收桥接及全部新增接口局域网 403 只读隔离。
- **v2.0 可视化资源浏览器升级**：
  - 全新桌面资源管理器三段式布局（左侧 10 项导航栏 + 顶部全局搜索/粘贴栏 + 底部常驻待下载清单条），保留快捷直下入口。
  - 上线「下载前可视化预览」（`src/inspector.py` + `src/thumbs.py`）：支持自动跨帖点击评论跳转预览真实文件、内嵌 `PhotoStrippedSize` 零流量缩略图与 Telethon 按需高清缩略图缓存、精确图片体积估算与清晰度/时长显示。
  - 根治同帖不同评论链接合并问题：`ParsedLink` 保留 `?comment=` 独立去重键，新增 8 种独立下载范围与评论区相册/发布者分组；复制单条评论链接默认仅选该评论且不擅自扩组。
  - 打通未加入私密讨论组（「申请加入群组」）的跨越式下载穿透链：`tdl -f` 遇阻自动降级为锁定 `msg_id` 的纯 `tdl -u ?comment=` 评论跳转直链，并无缝衔接 Telethon `messages.GetReplies` 直连与内容漂移校验。
  - 上线统一「待下载清单」（`src/cart.py`）与七重防误下载机制（来源/内容/范围/文件级已下载台账去重/筛选隐藏项提醒/未知大小与磁盘空间核对/不可变 Manifest 清单锁定 + 漂移检测 + `.tgcart.json` 方案保存导入）。
  - 升级全 10 种下载方式：链接解析、可视化频道浏览、评论区精准下载、跨频道资源搜索（`src/search.py`）、可视化范围下载（编号/日期/锚点）、收藏夹可视化卡片、剪贴板待选收件箱、规则级自动追更、TXT/CSV/TG导出 JSON 拖入、本地缺集检测与频道一键补全（`src/missing_episodes.py`）。
- 增加 Telegram 公私消息深链、批量预览、文件和活跃任务复查、按来源选择与 TXT 导出。
- 频道可按大小筛选，频道和收藏夹可转入预览。四种单批方案保留用户默认设置。

## v1.0.0 · 2026-12-19

### 中文

- Windows 安装脚本为新副本创建虚拟环境，并校验官方 tdl v0.20.4 压缩包。已有安装和配置保留原样。
- 新资源库默认放在项目的 `downloads/`，去掉盘符依赖。缺少 tdl 时可先体验本地示例包。
- 加入限额下载、四种工作流、SQLite 封面墙与内置漫画、小说和视频阅读体验。修复单页适屏时工具栏遮挡正文的问题。
- 修复非中文 Windows 上的快捷方式创建，减少启动和更新设置时的重复代理检测。
- 对越权、长度无效或过大的写入请求，服务端在读取正文前返回错误并关闭连接，保持局域网只读。
- 增加 Python 3.9 / 3.11、Node UI、离线资源和 Windows 启动器检查。

### English

- Bootstrap a fresh Windows checkout with a virtual environment and a SHA-256 verified official tdl download. Existing installations are preserved.
- New libraries use project-local storage. Try the synthetic library without Telegram, then set quotas and choose a download workflow.
- Browse SQLite-backed covers and open comics, books or videos. The page reader now fits images between its toolbars.
- Use native Unicode shortcuts on Windows and avoid redundant proxy probes.
- Close HTTP connections when rejecting a write before reading its body. LAN access stays read-only.
- CI checks Python, UI behavior, offline assets and Windows launchers.

[快速开始 / Quick start](https://github.com/jjh-python667/tg-comic-dl#readme)
