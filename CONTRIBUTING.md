# 社区贡献指南（Contributing Guide）

欢迎参与 `douyin-bot` 社区共建！本项目采用**纯 POSIX 原生架构（Linux / macOS / Windows WSL2，不做 Win32 硬适配）**与**认领 Issue + 夹具驱动（Fixture-Driven）测试**的协作模式——即便你本地没有登录抖音真机，也能基于离线脱敏夹具完成 90% 的开发与回归验收。

## 1. 法务与反滥用红线（“四不接”原则 — 必读）

本项目明确定位为**个人单账号无障碍辅助与人机协同（Human-in-the-Loop）AI Agent 本地运行时**。任何触碰以下红线的 Issue 或 Pull Request 将被维护者直接关闭拒收：

1. **拒收验证码绕过**：不接受任何滑块、旋转、点选验证码识别或 `secsdk` 自动破解逻辑（遇验证码必须保持 `PAUSED_FOR_HUMAN` 退出码 `3` 人工接管）。
2. **拒收私有签名逆向**：不接受任何针对 `a_bogus`、`X-Bogus` 或私有二进制加密签名的逆向伪造代码。
3. **拒收群控与刷量改造**：不接受多账号池并发群控、Cookie 号池导入、删除或绕过 `douyin_bot/runtime/guards.py`（账号指纹锁、退避冷却、写熔断、白名单、默认 `dry-run`）的改动。
4. **拒收批量爬虫功能**：不接受绕过权限限制的批量无水印下载器或大规模全网评论/用户资料采集脚本。

## 2. 不可违背的 7 条工程与反爬红线

提交 PR 前请确认你的代码（以及你的 AI 编程助手）严格遵守以下规范（详见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) 与 [`AGENTS.md`](AGENTS.md)）：

1. **唯一轻量运行时依赖**：`pyproject.toml` 与 `requirements.txt` 核心依赖仅允许 `websocket-client>=1.6.0` 与 Python 3.11+ 标准库，严禁引入 Playwright / Selenium / Puppeteer / Node 常驻进程。
2. **零 `Runtime.enable` 与零 `window.__` 注入**：所有浏览器端探针必须写成 `douyin_bot/js/*.js` 纯匿名函数 `(function(args) { ... })`，通过 `CDPClient.call_js_file()` / `call_js_fn()` 结构化传参执行；`douyin_bot/` 包内严禁新增 `eval_js(f"...")` 动态字符串拼接。
3. **全量写操作走 `WriteWorkflowRunner` 与 5 态幂等账本**：写前定位失败返回退出码 `4` 且不锁死账本；写动作已派发但结果未决必须置 `UNKNOWN_NEED_AUDIT` 并返回退出码 `6`，严禁盲目自动重点。
4. **分级证据仲裁**：`Tier A 被动 XHR JSON` > `Tier B data-e2e / ARIA` > `Tier C 受控 Fiber 内存 props` > `Tier D 视觉几何辅助`，严禁用 RGB 像素颜色一票否决协议真值。
5. **零 `shell=True` 与本地回环 CDP**：子进程调用一律 `shell=False`；CDP 默认强制校验本地回环地址（`127.0.0.1` / `localhost` / `::1`）。
6. **CLI 管道与双 Tab 隔离契约**：`stdout` 恒为单行合法 JSON，心跳与告警仅写 `stderr`；`chat` Tab 专守 `/chat`，`work` Tab 结束必停播静音并停泊回 `about:blank`。
7. **严禁删减既有真机防御分支**：重构或修 Bug 时，保留短链回填、顶栏二段滚屏补偿、连播双枚举关闭、粘滞搜索态退出、`捎句话`翻转等真机护栏。

## 3. Issue 认领与“零真机夹具驱动”开发流程

### 3.1 认领 Issue（`/claim` 自动认领机制）与精简标签体系
1. 在带有 `help wanted` 或 `good first issue` 标签、且未标记 `status: blocked` 的未分配 Issue 下直接评论 **`/claim`**，GitHub Actions（[`.github/workflows/issue-claim.yml`](.github/workflows/issue-claim.yml)）会自动将该 Issue 分配给你并添加 `status: claimed` 标签（聚焦稳定性、长期可维护性与跨视口普适性的 10 个种子任务见 [`docs/SEED_ISSUES.md`](docs/SEED_ISSUES.md)）。
2. 为避免任务长期悬空，机器人限制每位贡献者最多同时认领 **2** 个进行中的 Issue；若认领后 **7 天**内无活动更新且未关联开启中的 Pull Request（在 PR 描述写明 `Fixes #<编号>`），系统会自动释放以便其他伙伴接力；中途无法继续也可随时评论 **`/unclaim`** 主动释放。
3. 改动较大的特性请先开 Draft PR 同步方向，避免走偏返工。

仓库统一采用 **12 个正交标签**（禁止随手新建同义标签；重复/不计划处理直接使用 GitHub 原生 Close reason）：

| 维度 | 标签 | 含义 |
| --- | --- | --- |
| 类型 | `bug`、`enhancement`、`contract-drift` | 缺陷 / 优化或新能力 / 抖音前端契约漂移 |
| 社区入口 | `good first issue`、`help wanted` | 新手友好 / 欢迎认领（兼容 GitHub Contribute 页） |
| 流程状态 | `status: claimed`、`status: blocked` | 已认领 / 上游依赖阻塞（`/claim` 自动拦截） |
| 验收级别 | `offline-safe`、`needs-live-canary` | 纯离线闭环 / 合并前维护者跑只读 `canary` |
| 模块区域 | `area: runtime`、`area: adapter-js`、`area: testing` | 内核·CLI·安全 / 适配器·JS·视口·Canary / 夹具·回环·CI |

### 3.2 本地开发环境搭建（macOS / Linux，耗时 1 分钟）

```bash
git clone <your-fork-repo-url>
cd douyin-bot
python3 -m venv venv
./venv/bin/pip install -e .
```

### 3.3 夹具驱动开发与双级验收边界（`offline-safe` vs `needs-live-canary`）

仓库 `tests/fixtures/` 内已沉淀 13 份经严格脱敏的真实 DOM HTML 子树与 XHR JSON 样本，并根据物理可测边界实行双级验收：
- **`offline-safe`（纯离线闭环合入）**：涉及 `runtime/`（锁、账本、护栏、CDP 连接、SQLite 索引）、CLI、协议 JSON 解析与测试基建的改动，无需抖音真机，跑通下方五步离线门禁即可直接验收合入；
- **`needs-live-canary`（离线夹具开发 + 合并前只读真机核验）**：触碰 `douyin_bot/js/*.js`、`douyin_bot/adapters/douyin/selectors.py` 或视口几何/遮挡逻辑的改动，贡献者同样无需真机即可基于 `tests/fixtures/` 完成开发并提交 PR，合并前将由维护者运行一次只读 `douyin-ctl canary --suite all` 实机核验 React Fiber 原型链与异步水合契约；
- 如你在本地浏览器真机复现了前端改版，请**务必使用内置脱敏导出命令**生成夹具，切勿手拷原始页面源码：
  ```bash
  douyin-ctl canary --suite all --dump-sanitized-fixture /tmp/sanitized-fx
  ```
  该命令会自动把 19 位真实 ID 映射至合成区间 `7000000000000000001..7000000000000009999`，并在落盘前强制运行 `pii-check` 校验。

## 4. 提交 PR 前必跑的五步门禁（与 CI 完全一致）

在本地一键运行以下命令，全部输出 `PASS` / `OK` 后再推送 PR：

```bash
# 1. 静态架构、反爬、安全与依赖红线门禁
python3 scripts/arch-guard.py

# 2. 隐私、密钥、内网 IP 与真实 19 位作品 ID 脱敏门禁
python3 scripts/pii-check.py

# 3. Python 全模块递归字节码编译与 Shell 语法静态检查
python3 -m compileall -q -f bin douyin_bot scripts tests
bash -n bin/*.sh bin/xdg-open scripts/*.sh

# 4. 浏览器无痕 JS 探针语法检查（若本机装有 Node.js）
if command -v node >/dev/null; then for f in douyin_bot/js/*.js; do node --check "$f"; done; fi

# 5. 全量离线单元测试（严格开启 ResourceWarning 转错误）
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

## 5. Commit 与许可证约定

- Commit Message 推荐使用 Conventional Commits 风格，例如：`fix(lock): enforce in-process POSIX file lock across chat subcommands`、`feat(runtime): add WITHOUT ROWID forward-index user profile store`。
- 提交 Pull Request 即表示你同意按照仓库根目录 [`LICENSE`](LICENSE)（Apache-2.0）授权你的贡献代码。
