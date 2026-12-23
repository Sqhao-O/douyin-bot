# v2.2–v2.3 精简高价值种子任务清单（Lightweight Stability, Maintainability & Viewport Seed Issues）

本文档聚焦 **“极致轻量化、7×24 稳定运行、长期可维护性与跨浏览器视口普适性”**，剔除了所有凑数或增加运行时体积的低效需求，收敛为 **10 个直击真实源码隐患、反硬编码架构防线与开箱体验痛点的高 ROI 任务**，同时作为 `scripts/bootstrap-github-issues.sh` 一键同步 GitHub Issues 的唯一数据源。

- **轻量化准入铁律**：零新增第三方依赖（严守 `websocket-client` 唯一依赖红线）、零后台常驻进程、拒绝冗余顶层子命令膨胀（诊断与视口自检优先内聚至既有 `status` / `canary`）。
- **如何认领**：在 GitHub 对应 Issue 下直接评论 `/claim`，机器人会自动分配并打上 `status: claimed` 标签（每人最多并行认领 2 个；7 天无活动且未关联开启中的 PR 自动释放；中途释放评论 `/unclaim`）。
- **双级验收边界（零真机友好 + 防假绿灯）**：全部 10 个任务均支持**无需登录抖音真机**的本地夹具驱动开发与五步离线门禁；其中 `offline-safe` 任务可纯离线闭环合入，带 `needs-live-canary` 标签的 DOM/视口定位任务在合并前由维护者执行一次只读 `douyin-ctl canary --suite all` 实机核验放行。

<!-- ISSUE_START -->
TITLE: [Stability] 统一 CLI 进程内 POSIX 文件锁收口，修复 /chat 全系命令与 canary 无锁并发争抢隐患
LABELS: bug, claimable, help-wanted, area: runtime, area: cli
BODY:
### 背景与源码根因
经全仓源码排查，目前 `read`、`comment`、`react`、`browse`、`share` 模块各自散落调用了 `lock.ensure_locked()`，但 `douyin_bot/cli.py` 直辖的 **`check-inbox`、`read-chat`、`reply`、`say`、`chat-react`、`chat-recall`、`dm-user`、`canary`、`park-work` 完全未挂载互斥锁保护**。
1. **并发焦点串台隐患**：当常驻 Linux 主机后台定时执行 `feed` / `read`（切换 `work` Tab 到前台）时，若上层 Agent 同时触发 `check-inbox` 或 `say`（无锁切 `chat` Tab 到前台并派发 `Input.insertText` / `Enter`），两个进程会直接争抢同一 Chromium 实例焦点，导致输入丢焦、验真失败落入 `UNKNOWN_NEED_AUDIT` 甚至敲错输入框。
2. **二次冷启动损耗**：现有 `ensure_locked()` 通过 `os.execve()` 重新拉起 Python 解释器子进程，在低功耗主机上每次调用额外消耗 80–150ms。

### 轻量化约束与涉及模块
- `douyin_bot/runtime/lock.py`、`douyin_bot/cli.py`（净增核心代码控制在 ~40 行以内，消除散落重复加锁）
- `tests/test_runtime_core.py`、`tests/test_open_source_hardening.py`

### 验收标准（纯离线可测）
1. 在 `cli.py` 分发层建立统一的进程内 `acquire_file_lock` 上下文保护（纯本地零 CDP 命令如 `--version`、`fsm show`、`ledger list` 免锁；浏览器命令统一加锁，已持锁重入自动放行不死锁）。
2. 全局或子命令保留 `--no-lock` 仅限只读诊断逃生使用；**任何带真实写意图（`say` 或 `--send`）的命令若传入 `--no-lock`，必须零浏览器操作直接拒绝并返回退出码 `2`**。
3. 锁忙或等待超时严格按契约向 `stdout` 输出单行 `lock_busy` / `lock_wait_timeout` JSON（含当前持锁 `holder` 的 `cmd` 与 `started_at`）并返回退出码 `75`。
4. 保持 `bin/douyin-ctl.py` 与各模块兼容门面 100% 向后兼容，离线并发争用单测在 `python3 -W error::ResourceWarning -m unittest` 下零句柄泄漏。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [UX/Stability] 修复 /chat 写命令 --send 门禁拦截静默降级退出码 0 陷阱，并新增极简 ledger 挂单排障命令
LABELS: bug, claimable, help-wanted, area: cli, area: runtime
BODY:
### 背景与源码根因
1. **静默降级“假成功”陷阱**：在 `douyin_bot/features/chat/actions.py`（`send_chat_message`、`run_chat_react`、`run_chat_recall`）中，当前逻辑 `is_dry_run = bool(blocked_by)` 会把所有门禁拦截全部静默降级为 `dry_run=True`。当 Agent 或用户显式执行 `douyin-ctl say "示例好友" "你好"` 或 `reply --send`，但 `send.env` 未开启 `ALLOW_SEND=1` 或会话不在 `allowed_chats` 白名单时，程序不仅白跑一趟浏览器打开会话与草稿演练，最后还**返回退出码 `0`**——与 `like`/`comment`/`share` 在门禁拦截时零浏览器开销立即返回退出码 `5`（`EXIT_BLOCKED_GATE`）的契约不一致，极易误导调用方以为消息已成功发送。
2. **`UNKNOWN_NEED_AUDIT` 排障断层**：写操作因网络抖动返回退出码 `6` 后，`state.db` 的 `douyin_actions` 表会锁定对应 `task_id`，目前缺少轻量 CLI 入口查看有哪些未决挂单或在人工核实后显式结案。

### 轻量化约束与涉及模块
- `douyin_bot/features/chat/actions.py`、`douyin_bot/runtime/ledger.py`、`douyin_bot/cli.py`
- `tests/test_douyin_chat.py`、`tests/test_runtime_core.py`
- **反膨胀红线**：严禁重复实现 `douyin-ctl status` 已包含的 `write_fuse` 熔断统计（不造冗余 `ledger stats`），净增代码控制在 ~70 行以内。

### 验收标准（纯离线可测）
1. **对齐写门禁退出码**：凡显式要求真实发送（`say` 或传入 `--send`）但未通过安全门禁时，必须在连接 CDP 前立即中止：命中敏感词返回退出码 `2`，命中 `send.env` 未开启 / 非白名单 / 退避冷却 / 写熔断返回退出码 `5`（`sent: false` 且明确列出 `blocked_by`）；未传 `--send` 的 `reply` / `chat-react` / `chat-recall` 保持 `dry-run` 演练（退出码 `0`）。
2. **极简账本排障子命令**：
   - `douyin-ctl ledger list [--pending-only] [--limit 20]`：纯本地只读输出最近账本记录（`--pending-only` 过滤 `SENDING` 与 `UNKNOWN_NEED_AUDIT`；开启 `--wrap-untrusted` 时对 `detail` 摘要做边界包裹）；
   - `douyin-ctl ledger resolve <task_id> --status CONFIRMED|FAILED_DEFINITE [--aweme-id <key>] [--note <reason>]`：供人工或只读核实后显式将未决挂单结案并记入 `events` 审计日志。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Stability/Testing] 加固 CDPClient WebSocket 半开断连/空帧异常收敛，并构建 FakeCDPServer 离线回环压测基座
LABELS: claimable, help-wanted, area: runtime, area: testing
BODY:
### 背景与源码根因
1. **断连裸栈崩溃**：`douyin_bot/runtime/cdp.py` 中 `CDPClient.call()` 在执行 `raw = self.ws.recv(); msg = json.loads(raw)` 时，若浏览器 Tab 渲染进程被系统回收或对端关闭连接返回空字符串 `""` / 底层 `WebSocketConnectionClosedException` / `BrokenPipeError`，会直接抛出未收敛的 `JSONDecodeError` 或 Socket 异常堆栈，破坏 `stdout` 纯单行 JSON 输出契约。
2. **协议层真链路盲区**：现有单测主要在 `CDPClient.call` 层通过 Mock 测试业务逻辑，尚未对 `websocket-client -> CDPClient -> CDPNetworkTap` 的真实本地回环字节帧流进行端到端压测。

### 轻量化约束与涉及模块
- `douyin_bot/runtime/cdp.py`（运行时加固控制在 ~30 行以内）
- 新增 `tests/fake_cdp_server.py` 与 `tests/test_cdp_protocol_loopback.py`（纯测试代码，仅用 Python 标准库 `socket`/`threading`/`hashlib` + 既有 `websocket-client`，运行时 0 增重）

### 验收标准（纯离线可测）
1. `CDPClient` 遇到空帧、对端关闭或半开断连时统一抛出结构化 `CDPConnectionError`（携带 `method` 与阶段上下文），由 CLI 顶层捕获并输出干净的单行错误 JSON（零裸 Python Traceback 污染 `stdout`）。
2. `FakeCDPServer` 仅绑定 `127.0.0.1:0` 随机临时端口，`tearDown` 100% 干净回收线程与套接字（`python3 -W error::ResourceWarning` 零告警），端到端验证：
   - 全程零 `Runtime.enable` 与零 `Page.addScriptToEvaluateOnNewDocument` 调用；
   - `call_js_fn` 懒解析缓存 `globalThis` `objectId`，遇到 `-32000 Cannot find context / Cannot find object` 时自动刷新 `objectId` 重试一次；
   - 高频异步推送 `Network.responseReceived` / `Network.loadingFinished` 事件流期间，`CDPClient.call` 请求响应严格按 `id` 匹配零串包，对端中途强断连接能干净报错退出。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Security] 修复 --wrap-untrusted 对动态字典键（群聊 member_map）与零宽拆分闭合标签的绕过漏洞
LABELS: good first issue, claimable, help-wanted, area: runtime, area: agent-skill, area: testing
BODY:
### 背景与源码根因
审视 `douyin_bot/runtime/io_contract.py` 的抗间接提示词注入包裹逻辑，存在三处具体漏口：
1. **动态主键映射逃逸**：`wrap_untrusted_payload()` 仅按固定字典键名 `k in UNTRUSTED_UGC_KEYS` 匹配，导致群聊消息返回的 `member_map`（形如 `{"10001": "恶意指令昵称"}` 的动态 `uid -> nickname` 字典）完全未被包裹；
2. **边缘外部字段遗漏与控制字段误加**：遗漏了 `sender_dom`、`sender_fiber`、`avatar_alt`、`reply_to_username`、`reference_hint`、`restricted_text`、`panel_text` 等外部可控字符串，同时误将布尔/状态键 `"verified"` 放入了 `UNTRUSTED_UGC_KEYS`；
3. **零宽字符拆分闭合标签绕过**：`_CLOSING_TAG_RE` 仅匹配连续字面量 `</untrusted_douyin_content>`，外部评论若夹入零宽字符（如 `\u200b`、`\u200c`、`\u200d`、`\ufeff`）构造伪闭合标签或特殊角色分隔符变体，可能干扰下游解析。

### 轻量化约束与涉及模块
- `douyin_bot/runtime/io_contract.py`（纯函数修改控制在 ~35 行以内）
- `tests/test_open_source_hardening.py`

### 验收标准（纯离线可测）
1. 支持对映射型 UGC 容器键（如 `member_map`）内部的所有字符串 Value 递归执行 `wrap_untrusted_text`，补齐上述遗漏的次级外部可控字段，并将 `"verified"` 从 `UNTRUSTED_UGC_KEYS` 移除（确保绝不污染 `status`、`error`、`verified`、`aweme_id`、`cid`、`ledger_status` 等系统控制字段；同步更新旧单测中针对字符串 `"verified"` 的断言）。
2. 在边界净化阶段剥离或转义混入闭合标签与角色控制标记（`<|im_start|>` 等）中的零宽/不可见格式字符，构造至少 12 组对抗性 Payload 离线回归单测验证内部零未转义闭合边界。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Feature/UX] 构建轻量 O(1) 用户正排身份与互动记忆索引（双键归一、好友改名防失联与内联 user_ctx）
LABELS: enhancement, claimable, help-wanted, area: runtime, area: agent-skill
BODY:
### 背景与目标
抖音用户的展示昵称（`nickname`）易变且可能重名，而 `douyin-ctl` 为零常驻短进程：目前一旦白名单好友修改抖音昵称，就会同时触发**“上层 AI Agent 认不出老熟人”、“`allowed_chats` 按名白名单失效拦截”、“`read-chat` / `say` 按原名找不到会话”**三重体验断裂。
与此同时，上层 Agent（如 Muse `MEMORY.md`）擅长维护非结构化语义印象，不适合充当高频精确 ID 映射表。在本地 `state.db` 内维护一个**类正排索引 / 持久化哈希表的超轻量确定性用户记忆层**，即可用 `<0.2ms` 的 $O(1)$ 主键点查完成跨私聊、群聊、通知与作品页的身份对齐。

### 架构与轻量化设计约束（核心代码控制在 ~220 行纯标准库内）
1. **探针补齐 3 个现成原型链 ID（`douyin_bot/js/chat_probe.js`）**：
   参照 `js/fiber_reader.js` 已验证的原型 getter，在 `chat_probe.js` 的 `readConversationFiber` 中补提 `to_user_id`（`toParticipantUserId`）与 `to_sec_uid`（`toParticipantSecUserId`），在 `readMessageFiber` 中补提 `sec_sender`（`secSender`）。
2. **`WITHOUT ROWID` 双键归一正排表（`douyin_bot/runtime/user_index.py` + `db.py`）**：
   - 在 `state.db` 新增聚簇主键表 `user_profiles(user_key PRIMARY KEY, uid, sec_uid, conv_short_id, nickname, prev_nicknames_json, relation, interact_count, last_interactions_json, agent_memo, first_seen_at, updated_at) WITHOUT ROWID` 与二级索引表 `user_aliases(alias_kind, alias_val, user_key, PRIMARY KEY(alias_kind, alias_val)) WITHOUT ROWID`；
   - 自动解决群聊常见 `uid` 与作品页常见 `sec_uid` 的异构分裂：首次仅见其一时分配稳定 `user_key`，后续在私聊/评论同时观测到 `(uid, sec_uid)` 时自动原子归并同一实体，环形保留最近 5 个曾用昵称。
3. **严格准入漏斗（零路人垃圾落盘，严守反爬虫最小化原则）**：
   - **绝不记录**刷流（`feed` / `hotboard` / `search`）或围观热评（`comments`）中未发生双向关系的路人；
   - **仅在以下高价值时机自动入库更新**：① `allowed_chats` 白名单对象与 `check-inbox` / `read-chat` 中的私聊会话对象；② `notifications` 中向本账号发起互动（回复 / `@` / 点赞 / 关注）的用户；③ 本机执行写操作达 `CONFIRMED` 状态（`say`/`reply`、`comment`、`like`、`favorite`、`share`、`follow`）的目标用户；
   - 每个用户的互动历史仅保留最近 5 条定长紧凑指针（如 `{"ts": ..., "act": "comment", "target": "7000000000000000001"}`），`agent_memo` 严格限制在 120 字以内。
4. **三大无缝使用体验闭环**：
   - **零往返内联 `user_ctx`**：`check-inbox`、`read-chat`、`notifications`、`read` 返回 JSON 时，若命中已建档用户，自动内联附带紧凑 `user_ctx`（外部观测到的 `nickname` / `prev_nicknames` 必须受 `--wrap-untrusted` 包裹，与受控 `agent_memo` 严格分字段隔离防投毒）；
   - **好友改名不断联**：当 `read-chat`、`say`、`reply`、`share` 或 `guards.check_recipient_whitelist` 传入某熟人的**曾用昵称**（或 `@<user_key>`）时，若正排表已绑定该好友的 `uid` / `conv_short_id` 并记录了其最新展示昵称，自动对齐放行并路由至最新会话名；
   - **极简管理入口**：新增 `douyin-ctl user get|memo|list|forget` 支持按昵称/`uid`/`sec_uid` 点查、写入一句速记 `memo` 或彻底删除某用户记录。

### 验收标准（纯离线可测）
1. 离线单测完整覆盖：`uid` 与 `sec_uid` 异构先分后合归并、好友改昵称后白名单校验与会话名自动解析、刷流/路人热评零落盘准入断言、`--wrap-untrusted` 下 `prev_nicknames` 与 `agent_memo` 的边界隔离、以及 SQLite `ResourceWarning` 零泄漏。
2. 严守 `arch-guard.py` 与 `pii-check.py` 全部红线（零外部依赖、单测全部使用合成 ID 与脱敏占位昵称）。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Adapter/Canary] 增强 canary --dump-sanitized-fixture：对失败/降级项自动截取最小脱敏 DOM 骨架
LABELS: good first issue, claimable, help-wanted, contract-drift, area: adapter-js, area: testing
BODY:
### 背景与目标
抖音网页版不定期前端改版是影响长期稳定使用的最大外部变量。目前 `douyin-ctl canary --dump-sanitized-fixture <dir>` 可导出脱敏 JSON 巡检快照；若能在**常规巡检零额外开销**的前提下，仅在某项契约出现 `fail` 或 `degraded` 且显式指定导出夹具时，自动截取目标容器的最小脱敏 DOM 属性骨架（剥离全部业务文本，仅保留 `tagName` / `data-e2e*` / `role` / `aria-*` / SVG `viewBox` 层级结构），即可把前端改版的定位修复时间压缩到 5 分钟以内。

### 轻量化约束与涉及模块
- `douyin_bot/features/canary/runner.py`（控制在 ~80 行以内，不改常规 `canary` 执行耗时）
- `tests/test_canary.py`

### 验收标准（纯离线可测）
1. 任何导出文件在落盘前必须强制调用 `scan_text_for_pii(..., include_local_blocklist=True)` 校验，一旦命中疑似未脱敏内容立即中止落盘并报错。
2. 导出的目录内包含结构化 `manifest.json`（记录各检查项命中的 `Tier A/B/C/D` 证据层级、降级原因与合成 ID 摘要，绝不含真实原始 ID）及失败项的最小脱敏 HTML 骨架片段。
3. 基于 Mock CDP 响应编写完整离线单测覆盖正常、降级导出与 PII 阻断分支。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Architecture] 收口 Python 层残留内联 DOM 探针与动态 JS 拼接盲区，强化 arch-guard 唯一真源门禁
LABELS: enhancement, claimable, help-wanted, offline-safe, area: adapter-js, area: runtime
BODY:
### 背景与源码根因
架构白皮书约定抖音前端契约统一收口于 `douyin_bot/adapters/douyin/` 与 `douyin_bot/js/*.js`，但当前源码仍存在明显的“声明式契约 vs 过程式内联 JS”双轨撕裂，长期维护时极易滋生散落硬编码：
1. **业务层与运行时散落内联 DOM 探针**：`douyin_bot/features/share/popover.py` 内嵌了 10 段共约 500 行 `_..._JS` 字符串，`douyin_bot/features/chat/inbox.py` 内嵌了 4 段 DOM 查询 JS；本应站点无关的 `douyin_bot/runtime/cdp.py`（`_CHAT_HYDRATION_PROBE_JS` 写死 `.messageMessageListlist` 与 `r.left < 360` 固定像素框）与 `douyin_bot/runtime/interact.py`（写死 `#douyin-header`、`.route-scroll-container`）仍直接耦合了抖音页面选择器。
2. **间接动态拼接绕过静态门禁**：`douyin_bot/features/react/work_react_helpers.py` 中 `_resolve_js_element_expr()` 使用 Python `f"""(() => ..."""` 动态构造 JS 字符串后再传入 `tag_element_by_js -> cdp.eval_js`，绕过了 `scripts/arch-guard.py` 仅扫描直接调用 `cdp.eval_js(f"...")` 的 AST 检查。
3. **包内反向依赖顶层兼容门面**：`douyin_bot/cli.py` 等包内模块仍反向 `import douyin_browse / douyin_chat / douyin_cdp` 等顶层门面名，耦合了 `douyin_bot/_facades.py` 的 `sys.meta_path` 动态加载器，干扰静态类型分析与新贡献者阅读。

### 轻量化约束与涉及模块
- `douyin_bot/js/`（按需抽离或归并至受管 `.js` 探针，同步校验 `pyproject.toml` wheel 打包清单与 CI 断言）
- `douyin_bot/adapters/douyin/`、`douyin_bot/runtime/{cdp,interact}.py`、`douyin_bot/features/{share,chat,react}/`、`douyin_bot/cli.py`
- `scripts/arch-guard.py`、`tests/test_open_source_hardening.py`、`tests/test_selectors_and_fixtures.py`

### 验收标准（纯离线可测）
1. 消除 `work_react_helpers.py` 中的动态 JS 字符串拼接及 `tag_element_by_js` 的动态 `eval_js` 路径，统一改为结构化 JSON 参数调用 `call_js_file` / `call_js_fn`。
2. 将 `runtime/cdp.py` 与 `runtime/interact.py` 中的抖音专有选择器解耦为由 `adapters/douyin/` 传入的声明式参数，并将 `popover.py` / `inbox.py` 的大段内联 DOM 探针迁回 `douyin_bot/js/` 统一接受 `node --check` 与包装契约校验。
3. `douyin_bot/` 包内代码 100% 改用标准包内导入（不再反向依赖顶层 `douyin_*` 门面名），同时保持外部 `bin/douyin-*.py` 与 `import douyin_*` 100% 向后兼容。
4. 升级 `scripts/arch-guard.py`：新增针对 `douyin_bot/runtime/` 零抖音业务类名耦合、以及禁止向辅助函数传递 `f-string` 动态 JS 表达式的 AST 静态门禁与回归单测。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Adapter/Viewport] 容器相对坐标与语义锚点重构：消除全局 vw 比例断点失效、固定下标偏移 (-3/-1) 与硬编码坐标点击
LABELS: bug, enhancement, claimable, help-wanted, needs-live-canary, area: adapter-js
BODY:
### 背景与源码根因
目前仓库虽已将早期 `1280×720` 绝对坐标替换为 `vw / vh` 视口百分比，但在不同尺寸桌面浏览器（如笔记本左右分屏窄窗、13 寸小屏或 125%/150% DPI 缩放）及前端局部改版场景下，仍存在三类几何硬编码隐患：
1. **全局视口比例（`vw * ratio`）撞上响应式断点**：`selectors.py`、`js/locator.js`、`js/chat_probe.js` 多处依赖 `max_left_ratio=0.45`、`r.left < vw * 0.32`、`r.x > vw * 0.62`、`r.left > vw * 0.55` 按全屏宽度百分比猜测左右分栏；当浏览器宽度缩窄触发响应式断点（导航栏折叠、详情页评论区变形）时，全局比例过滤会误杀有效目标。
2. **脆弱兄弟下标偏移与绝对坐标点击残留**：
   - `features/react/work_react_helpers.py` 在独立 `/video/` 页定位非零赞作品的点赞/收藏按钮时，依赖相对分享图标的固定兄弟偏移 `offset = -3`（赞）/ `-1`（藏）及固定 Lottie `viewBox`（`"0 0 90 94"` / `"0 0 100 100"`），一旦操作栏增减图标即发生错位；
   - `features/share/popover.py` 关闭分享弹层兜底直接点击左上角绝对坐标 `(10.0, 10.0)`，且行匹配硬编码固定像素高度 `36..96`。
3. **矮视口下向上固定弹层（`~468px`）物理空间死锁无预警**：分享浮层高约 `468px`、顶栏高 `56px`，在逻辑视口高度低于 `660px`（常见于高分屏 150% 缩放）时极易触发顶边裁切，但 `status` 与 `canary` 尚未透出视口包络与缩放诊断告警。

### 轻量化约束与涉及模块
- `douyin_bot/adapters/douyin/selectors.py`、`douyin_bot/js/{locator,chat_probe,media_probe}.js`
- `douyin_bot/features/react/work_react_helpers.py`、`douyin_bot/features/share/{popover,helpers}.py`
- `douyin_bot/cli.py`（`status`）、`douyin_bot/features/canary/runner.py`、`config/chromium-flags*.txt`
- **反膨胀红线**：不追求 `<960px` 移动端折叠布局的伪普适，不新增顶层子命令；将桌面端受支持逻辑视口包络明确收敛至 `>= 1080×680`（推荐启动尺寸上调为 `1280,800`）。

### 验收标准（离线多尺寸单测 + 维护者 Canary 终验）
1. **容器相对坐标（Container-Relative Scoping）**：将分栏区域过滤从全局 `vw * ratio` 改为先通过 `[data-e2e]` / ARIA 定位父容器 `containerRect`，再在父容器内部计算相对位置。
2. **去下标偏移与去固定坐标**：独立作品页操作栏优先通过容器内语义属性或受控 Fiber 动作绑定定位赞/藏目标，将固定下标偏移降至末级兜底并记入 `degraded_warnings`；将 `(10.0, 10.0)` 替换为动态计算避开 `#douyin-header` 与当前活动浮层的安全空白坐标。
3. **内联视口包络诊断**：`douyin-ctl status` 与 `canary` 输出 `viewport` 字段（`inner_width`、`inner_height`、`device_pixel_ratio`、`envelope_ok`、`recommended_min: "1080x680"`），当逻辑视口过窄或过矮时给出明确调整提示。
4. 离线单测覆盖 `1080×680`、`1280×800`、`1920×1080` 及过矮视口告警分支；PR 合并前由维护者执行只读 `douyin-ctl canary --suite all` 实机放行。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [Testing/CI] 消除离线夹具“Mock 自证断层”：基于本地无头 Chrome + CDPClient 构建多视口 HTML 夹具真实布局回归测试
LABELS: enhancement, claimable, help-wanted, offline-safe, area: testing, area: adapter-js
BODY:
### 背景与源码根因
审视 `tests/test_selectors_and_fixtures.py` 与 `tests/fixtures/*.html`，当前“零真机夹具驱动测试”存在一处关键结构性断层：
- Node `vm` 单测在验证 `locator.js`、`chat_probe.js`、`composer.js` 时，使用的是测试代码手工构造的 `mkEl({ rect: ..., qs: ... })` 假对象；
- `tests/fixtures/*.html` 仅被 Python 读取做 `<!DOCTYPE html>` 文本断言与 `pii-check` 扫描，**从未被真实浏览器 CSS 排版引擎加载渲染过**。
这导致无真机贡献者修改选择器或 JS 探针时，容易出现“手写 Mock 单测全绿，但遇到真实 Blink 布局（如 `flex-direction: column-reverse`、`0×0` 隐藏双副本节点、`elementFromPoint` 顶栏遮挡、脱离 DOM 的 `cloneNode(true).innerText` 退化粘连）即在线上失效”的假绿灯风险。

### 轻量化约束与涉及模块
- **严守唯一依赖红线**：`pyproject.toml` 与 `requirements.txt` **绝不引入** Playwright、Selenium、Puppeteer 或 `jsdom`；直接复用宿主机或 GitHub Actions `ubuntu-latest` 预装的 Chrome/Chromium 二进制 + 仓库自身的 `douyin_bot.runtime.cdp.CDPClient`。
- 新增 `tests/test_headless_fixture_layout.py`、按需丰富 `tests/fixtures/*.html` 的内联 CSS 布局样式（确保离线零外网请求即可还原双栏、吸顶栏、`column-reverse` 与隐藏副本结构），并在 `.github/workflows/ci.yml` 中启用验证。

### 验收标准（纯离线可测）
1. 测试套件自动探测本机可用 Chrome/Chromium 可执行文件（若本地开发环境未安装浏览器则优雅 `skipTest`，在 GitHub Actions Linux CI 中强制执行不跳过），使用独立临时 `--user-data-dir`、`--headless` 与 `--remote-debugging-address=127.0.0.1 --remote-debugging-port=0` 加载本地 `file://` 静态 HTML 夹具（全程零外部网络请求）。
2. 通过真实 `CDPClient.call_js_file()` 在 **`1080×680`、`1280×800`、`1920×1080`** 多组窗口尺寸下对 `tests/fixtures/*.html` 实跑 `locator.js`、`chat_probe.js`、`composer.js`、`media_probe.js`，真实验证：
   - 吸顶 `#douyin-header` 遮挡检测（`elementFromPoint`）与二段滚屏补偿；
   - `/chat` `column-reverse` 消息列表顺序、火花 `heat_days` 与真实未读徽标分离、以及容器内相对几何 `is_from_me` 推断；
   - `0×0` 隐藏状态锚点与可见操作栏/评论列表副本（Copy 0 vs Copy 1）的精确筛选。
3. `tearDownClass` / `tearDown` 100% 干净终止无头浏览器子进程、关闭 WebSocket 并清理临时目录，在 `python3 -W error::ResourceWarning -m unittest` 下零句柄与进程残留。
<!-- ISSUE_END -->

<!-- ISSUE_START -->
TITLE: [UX/Governance] 建立 offline-safe 与 needs-live-canary 双级贡献验收规范，并在 status 中内聚 --doctor 开箱环境自检
LABELS: enhancement, good first issue, claimable, help-wanted, offline-safe, area: cli
BODY:
### 背景与目标
为了让项目长期易于维护且对新用户开箱友好，需要补齐两处高频摩擦点：
1. **首次上手排障分散且未开浏览器时报错生硬**：新用户首次部署需跨越“独立 Profile 启动 Chrome 绑 `127.0.0.1:9222` -> 创建 `700/600` 权限 `send.env` -> 配置 `DOUYIN_BOT_SELF_NICKNAME` -> `account bind` -> `fsm allow-chat`”多步链路。目前若浏览器未启动直接运行 `douyin-ctl status`，会抛出未捕获的网络连接异常而非结构化引导；且缺少一处集中检查所有前置条件并给出当前系统修复命令的入口。
2. **明确零真机贡献的物理边界**：静态夹具无法模拟抖音实时 React Fiber 原型链与异步 XHR 水合时序，需在贡献文档与 PR 模板中将任务透明划分为 `offline-safe`（纯离线闭环验收）与 `needs-live-canary`（离线夹具开发 + 合并前维护者只读 `canary` 实机核验），防止社区 PR 误伤真机防御分支。

### 轻量化约束与涉及模块
- **拒绝顶层子命令膨胀**：不新增独立 `doctor` 或 `preflight` 顶层子命令，直接在现有 `douyin_bot/cli.py` 的 `status` 子命令上扩展 `--doctor` 诊断模式（纯标准库实现，核心逻辑控制在 ~90 行以内）。
- `CONTRIBUTING.md`、`.github/PULL_REQUEST_TEMPLATE.md`、`tests/test_open_source_hardening.py`

### 验收标准（纯离线可测）
1. **`douyin-ctl status --doctor` 一键结构化自检**：
   - 当 `127.0.0.1:9222` 未就绪或连接被拒绝时，**绝不抛出裸 Python Traceback**，而是向 `stdout` 输出合法单行 JSON（含 `ok: false`、`error: "cdp_unreachable"` 及匹配当前 OS `Linux / macOS / WSL2` 的独立 Profile Chrome 启动示例命令）；
   - 逐项输出结构化 `doctor_checks`（CDP 回环安全性与连通性、`/chat` Tab 就绪态、浏览器视口尺寸是否满足 `>= 1080×680`、`state_dir` 与 `send.env` 权限是否为安全私密权限、`DOUYIN_BOT_SELF_NICKNAME` 是否已填、账号指纹锁绑定状态、`douyin_actions` 是否存在 `UNKNOWN_NEED_AUDIT` 未决挂单、可选 `ffmpeg` 是否在 `PATH` 中）及对应修复建议 `remediation`。
2. **双级贡献准入文档对齐**：在 `CONTRIBUTING.md` 与 `.github/PULL_REQUEST_TEMPLATE.md` 中清晰写明 `offline-safe` 与 `needs-live-canary` 的适用范围与验收标准，补充完整离线单元测试验证 CDP 离线、权限过宽、配置缺失与全绿就绪四类场景。
<!-- ISSUE_END -->
