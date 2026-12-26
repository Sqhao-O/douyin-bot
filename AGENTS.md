# AI Coding Agent Guidelines (`AGENTS.md`)

本文件为所有在本仓库工作的 AI 编程助手（Claude Code、Cursor、Codex、Gemini、OpenClaw 等）提供最高优先级的架构、安全与合规约束。修改任何代码前必须先遵守以下规则。

## 1. 架构与反检测硬红线（违反即会被 `scripts/arch-guard.py` 阻断）

1. **零重依赖**：运行时仅允许 `websocket-client>=1.6.0` 与 Python 3.11+ 标准库。严禁添加 Playwright、Selenium、Puppeteer、DrissionPage 或 Node.js 常驻进程。
2. **严禁 `Runtime.enable` 与 `window.__`**：
   - 绝不在任何 CDP 会话中调用 `Runtime.enable` 或 `Page.addScriptToEvaluateOnNewDocument`；
   - 绝不向浏览器 `window` 挂载全局变量；
   - `douyin_bot/` 包内严禁编写 `cdp.eval_js(f"...")`、`%` 或 `.format()` 字符串拼接 JS；所有带参浏览器端探针必须放入 `douyin_bot/js/*.js` 纯匿名函数 `(function(args) { ... })`，通过 `cdp.call_js_file()` 或 `cdp.call_js_fn()`（基于懒缓存 `globalThis` `objectId` 的 `Runtime.callFunctionOn`）结构化传参。
3. **双 Tab 硬隔离与物理停泊**：
   - `chat` Tab 专守 `/chat`，严禁导航至其他路径；
   - `work` Tab 专职作品阅读、热榜、搜索、主页与互动，严禁打开 `/chat`，任务收尾 `finally` 必须调用 `stop_playback()` 停播静音并停泊回 `about:blank`（显式 `--keep-page` 或 `engage` 子步中间态除外）。
4. **写操作生命周期与 5 态账本**：
   - 所有写命令（`like`、`favorite`、`comment-like`、`comment`、`follow`、`share`、`reply`/`say`、`say-emoji`、`say-file`、`say-raw`、`chat-react`、`chat-recall`）必须走 `WriteWorkflowRunner`、三层安全护栏（`guards.py`）与 SQLite `douyin_actions` 5 态账本；
   - 默认 `dry-run`（需显式 `--send` 且 `send.env` 中 `DOUYIN_BOT_ALLOW_SEND=1` 才真实派发）；
   - 写动作派发后若验真超时或未决，必须置 `UNKNOWN_NEED_AUDIT` 并返回退出码 `6`，严禁自动重发点击，严禁误返回验证码退出码 `3`。
5. **分级证据仲裁（`adapters/douyin/evidence.py`）**：
   - 优先级：`Tier A 被动 XHR JSON` > `Tier B data-e2e / ARIA` > `Tier C 受控 fiber_reader.js 内存 props` > `Tier D 视觉几何辅助`；
   - 严禁用 RGB 像素颜色或 SVG `<path>` 数量一票否决 XHR / `data-e2e` 状态；
   - `/chat` Fiber 对象为 3 层 `Object.create` 原型链，严禁对其使用 `Object.keys()` 或 `{...obj}` 展开，判断本人消息严读 getter `isFromMe`，绝不读 `isMyMessage`（恒为 `true` 的线上陷阱）。
6. **子进程与端口安全**：
   - 所有 `subprocess` 调用严禁 `shell=True`；
   - CDP 端点默认仅允许本地回环（`127.0.0.1` / `localhost` / `::1`），严禁生成 `--remote-debugging-address=0.0.0.0`。
7. **真机防御零删减 & 向后兼容门面**：
   - 严禁为缩短文件行数而删除既有真机防御分支；
   - `bin/douyin-ctl.py` 与 `bin/douyin_*.py` 为 `_FacadeModule` 兼容门面（同步 `unittest.mock.patch.object`），修改 `douyin_bot/` 导出符号时务必保持门面与离线测试 100% 兼容。

## 2. 法务与反滥用禁区（严禁生成此类代码）

严禁编写或引入：验证码自动识别/绕过、平台私有签名（`a_bogus` / `X-Bogus`）逆向生成、多账号池并发群控、削弱 `guards.py` 写熔断阈值、或批量爬虫下载逻辑。

## 3. 提交前强制自检命令

完成任何代码修改后，必须依次跑通以下命令且零报错、零 `ResourceWarning`：

```bash
python3 scripts/arch-guard.py
python3 scripts/pii-check.py
python3 -m compileall -q -f bin douyin_bot scripts tests
bash -n bin/*.sh bin/xdg-open scripts/*.sh
if command -v node >/dev/null; then for f in douyin_bot/js/*.js; do node --check "$f"; done; fi
python3 -W error::ResourceWarning -m unittest discover -s tests
```
