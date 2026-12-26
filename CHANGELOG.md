# Changelog

本项目的所有重要版本变更均记录在此文件中。版本号遵循语义化版本（Semantic Versioning）规范。

## [Unreleased]

### Added
- **富媒体 `read-chat` 结构化脱敏解析（#40）**：
  - 在 `douyin_bot/js/chat_probe.js`、`douyin_bot/adapters/douyin/endpoints.py` 与 `douyin_bot/features/chat/helpers.py` 中新增语音（`type=17`，含 `ai_audio_text` 与波形）、文件（`type=150`）、自定义/热门表情（`type=5`）与视频（`type=30`）结构化解析，在探针层剥离签名查询串、`skey`、`inline_sign` 与 `inline_pic`；
  - `--wrap-untrusted`（`douyin_bot/runtime/io_contract.py`）扩展覆盖 `voice.ai_audio_text`、`emoji.display_name`、`video.msg_hint` 及作用域隔离的 `file.name` / `file.format`。
- **主机侧通用媒体上传底座与受控 `cmd 100` 原生发送（#39）**：
  - 新增纯标准库 Protobuf 编解码与 Schema 门禁 `douyin_bot/adapters/douyin/im_proto.py`（严格 `message_type` 白名单/黑名单、确定性 UUIDv5 `client_message_id`、敏感预览脱敏）；
  - 新增主机侧直传 `MediaUploader`（`douyin_bot/features/chat/im_upload.py`）：AWS4-HMAC-SHA256 签名上传、8 位小写 `Content-CRC32`、文件类服务端 GCM 加密缺失 fail-fast、进程内按账号/空间隔离 STS 缓存与流式 MD5（`20 MB` 上限，零浏览器 Base64 内存开销）；
  - 新增 `say-raw`（`douyin_bot/features/chat/im_sender.py`），完整接入 12 步 `WriteWorkflowRunner`、5 态账本、跨会话 `conversation_id` 防串发校验、基线保护回读与红叹号/幽灵消息熔断。
- **自定义/热门表情与本地 GIF 动图发送（#44）及原生文件发送（#41）**：
  - 新增 `list-emojis`（只读拉取收藏/热门表情并去签名）、`say-emoji`（路径 1 零上传 `type=5/501`；路径 2 本地 `--gif` 上传 `zhenzhen` 发 `type=27/2703`）与 `say-file`（上传 `aweme_im_files` + 服务端 GCM 加密发 `type=150/15001`）；
  - 同步更新 `bin/douyin_chat.py` `_FacadeModule` 门面转发与 AI Agent 操作手册（`README.md`、`SKILL.md`、`docs/MUSE_SKILL.md`、`docs/ARCHITECTURE.md`）。

### Security & Hardening
- **影子过滤（幽灵消息）熔断与 `#42` 止损固化**：实机验证确认网页端 `Refer.PC` 发送 `type=17` 语音触发服务端 `im_callback_status_code=10502` + `s:visible` 仅发信方可见幽灵消息，已按 `#42` 止损方案撤回实验发语音代码并永久在 `FORBIDDEN_MESSAGE_TYPES` 封禁 `type=17`，同时全链路（含 `--audit-retry`）对任意影子过滤回调立即落 `FAILED_DEFINITE`（退出码 `4`）。

## [2.1.0] - 2026-12-23

首个面向社区公开开源的正式版本，确立**零后台常驻、单依赖（`websocket-client`）、纯 POSIX（Linux / macOS / Windows WSL2）原生 CDP 运行时**与**人机协同（Human-in-the-Loop）安全架构**。

### Added
- **四层解耦核心包（`douyin_bot/`）与标准 CLI（`douyin-ctl`）**：
  - `douyin_bot/runtime/`：原生 CDP WebSocket 客户端（懒缓存 `globalThis` `objectId` + `Runtime.callFunctionOn`，零 `Runtime.enable`）、64MB 上限 `NetworkWatcher` 被动监听、SQLite WAL 6 表状态与 5 态幂等账本（`ledger.py`）、三层写安全护栏（`guards.py`）、POSIX 跨平台互斥锁（`lock.py`）以及 12 步统一写操作工作流引擎（`WriteWorkflowRunner`）。
  - `douyin_bot/adapters/douyin/`：集中管理选择器规格（`selectors.py`）、接口解析器（`endpoints.py`）、错误码与 Toast 语义分类（`errors.py`）、四级证据仲裁（`evidence.py`）与金丝雀巡检规格（`canary_specs.py`）。
  - `douyin_bot/js/`：7 份无痕纯匿名函数探针（`locator.js`、`fiber_reader.js`、`composer.js`、`safety.js`、`chat_probe.js`、`media_probe.js`、`page_probe.js`），零 `window.__` 全局注入。
  - `douyin_bot/features/`：完整支持作品深度阅读（`/video/`、`/note/`、`/article/` 长文 Markdown、原生软字幕与 AI 章节、按需 `<120KB` 网格拼图与 16kHz 单声道低码率音轨）、极速评论与 `O(1)` `--insert-ids` 万评置顶核验、实时热榜与拟人顺序刷流、互动通知与搜索主页、三模态防假阳性私信/群聊（含引用、艾特、表情回应、撤回、主页发起私信）、赞/藏/评/评论赞/关注/`engage` 串联互动、以及站内卡片分享（含自动跨 Tab 补发附言）。
  - `douyin-ctl` / `python -m douyin_bot` 标准包入口与 `douyin_bot._facades` 动态兼容加载器，完整保留 `./bin/douyin-ctl.py` 向后兼容。
- **跨平台纯 POSIX 支持（Linux / macOS / Windows WSL2）**：
  - `bin/run-with-lock.sh` 与 `douyin_bot.runtime.lock` 在缺少 `flock` / `timeout` 二进制（如原生 macOS）时自动回退至 Python 标准库 `fcntl.flock` 与子进程超时守护，保持退出码 `75` / `124` 与 JSON 输出契约一致；
  - Windows 用户通过 WSL2（WSLg 或 `networkingMode=mirrored`）零硬适配原生运行，裸 Win32 环境给出明确 WSL2 引导报错。
- **纵深安全与隐私门禁**：
  - `validate_cdp_http_endpoint()` 默认强制拦截非本地回环 CDP 端点（仅放行 `127.0.0.1`、`localhost`、`::1`），防止 `9222` 调试端口裸露导致远程接管；
  - 全局 `--wrap-untrusted`（及环境变量 `DOUYIN_BOT_WRAP_UNTRUSTED=1`）对全部外部不可信 UGC 字段执行闭合标签净化与 `<untrusted_douyin_content>` 边界包裹，抵御针对上层 AI Agent 的间接提示词注入；
  - `douyin-ctl canary --dump-sanitized-fixture` 一键导出合成 ID 脱敏夹具，配合 `scripts/pii-check.py` 与 `scripts/arch-guard.py`（含 AST 反检测红线与 `bin/`、`scripts/` 双层 `+x`/`100755` 权限门禁）。
- **开源治理与社区认领共建基建**：
  - Apache-2.0 `LICENSE`、`NOTICE` 商标无隶属声明、`SECURITY.md`、`CONTRIBUTING.md`（“四不接”反滥用红线与零真机夹具驱动指南）、`CODE_OF_CONDUCT.md`、`AGENTS.md` / `CLAUDE.md`、`SKILL.md`；
  - Ubuntu + macOS × Python 3.11 / 3.13 双系统 CI 矩阵（`.github/workflows/ci.yml`）；
  - 零脚本注入风险的 `/claim` 与 `/unclaim` 自动认领及 7 天静默超时释放工作流（`.github/workflows/issue-claim.yml`）、结构化脱敏 Issue Forms、PR 模板与精简高价值可认领种子任务清单（`docs/SEED_ISSUES.md` + `scripts/bootstrap-github-issues.sh`）。
