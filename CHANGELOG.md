# 更新日志 · Changelog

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
