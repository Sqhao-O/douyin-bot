# douyin-bot 架构白皮书与抗改版契约（Architecture Guide）

本文档面向社区贡献者与上层 AI Agent 集成开发者，说明 `douyin-bot` 的四层解耦架构、双 Tab 隔离模型、5 态写工作流引擎、7 条核心红线以及 13 项实机验证的抖音网页版协议/DOM 真值。

## 1. 四层系统架构概览

```mermaid
flowchart TD
    Agent["上层 AI Agent / 本地终端用户"]
    CLI["douyin_bot/cli.py (douyin-ctl 统一入口: stdout 纯 JSON / stderr 心跳)"]
    Facade["bin/douyin-ctl.py & bin/douyin_*.py (向后兼容 _FacadeModule 门面)"]

    subgraph Runtime["1. douyin_bot/runtime/ 站点无关受控 CDP 运行时内核"]
        Config["config.py: DOUYIN_BOT_* 配置 + 回环 CDP 校验 + SEESTARS_* 只读回退"]
        DB["db.py: SQLite WAL 8表初始化 (busy_timeout=10000, 含 WITHOUT ROWID 用户正排表)"]
        UserIdx["user_index.py: O(1) 双键归一正排记忆索引 / 曾用名路由 / 严格准入漏斗"]
        CDP["cdp.py: 零常驻 CDPClient (有界 deque + 懒缓存 globalThis call_js_fn)"]
        NetTap["network.py: 7合1 CDPNetworkTap (loadingFinished 即时拉取 / OPTIONS 过滤 / Protobuf 兼容)"]
        Guards["guards.py: 账号 SHA-256 指纹锁 / 阶梯冷却 / 6桶写熔断 / 白名单 / 敏感词"]
        Ledger["ledger.py: SQLite douyin_actions 5态幂等账本"]
        Workflow["workflow.py: WriteWorkflowRunner 12步统一写生命周期"]
        IO["io_contract.py: 退出码契约 / TaskBudget / --wrap-untrusted 边界包裹"]
    end

    subgraph JS["2. douyin_bot/js/ 无痕浏览器匿名纯函数探针"]
        JSSet["locator.js / fiber_reader.js / composer.js / chat_probe.js / media_probe.js / page_probe.js / safety.js / dom_skeleton.js"]
    end

    subgraph Adapter["3. douyin_bot/adapters/douyin/ 抖音前端与协议契约真源"]
        AdpSet["selectors.py / endpoints.py / errors.py / evidence.py / canary_spec.py / im_proto.py"]
    end

    subgraph Features["4. douyin_bot/features/ 业务域内聚模块"]
        FeatSet["read / browse / react / comment / chat / share / canary"]
    end

    Browser["本地 Chrome/Chromium (127.0.0.1:9222 | chat Tab + work Tab)"]
    State["~/.local/share/douyin-bot/ (state.db / send.env / patrol.lock)"]

    Agent --> CLI
    Facade --> CLI
    CLI --> Features
    Features --> Adapter
    Features --> Runtime
    Adapter --> JS
    Runtime --> JS
    Runtime --> Browser
    Runtime --> State
```

### 各层职责边界

1. **`douyin_bot/runtime/`（站点无关内核）**：
   - 不包含任何抖音专有 CSS 选择器或业务路由；
   - 提供单次调用即连即断（零后台常驻进程）的原生 WebSocket `CDPClient`、跨平台互斥锁（Linux `flock` / macOS `fcntl.flock` / 纯 Python 模块兜底）、`CDPNetworkTap`、SQLite WAL 状态库、三层写安全护栏与 `WriteWorkflowRunner`。
2. **`douyin_bot/js/`（无痕匿名纯函数资产）**：
   - 8 份独立 `.js` 探针，每份均为纯匿名函数 `(function(args) { "use strict"; ... })`；
   - 支持本地 `node --check` 语法检查与 Node `vm` 沙箱针对 `tests/fixtures/` 的离线行为单测。
3. **`douyin_bot/adapters/douyin/`（抖音前端契约唯一真源）**：
   - 集中管理声明式 `SelectorSpec`、接口 URL 正则、错误码可读翻译、四级证据仲裁器（`evidence.py`）与 `canary` 只读探针规格；
   - **当抖音前端改版导致定位漂移时，90% 以上的修复只需调整本目录或 `douyin_bot/js/`，无需触碰业务流与状态机。**
4. **`douyin_bot/features/`（业务功能层）**：
   - 按 `read`、`browse`、`react`、`comment`、`chat`、`share`、`canary` 七大业务域组织；
   - 全部写路径统一托管给 `WriteWorkflowRunner`。

## 2. 双 Tab 硬隔离与资源停泊契约

为兼顾 `/chat` 实时会话稳定性与桌面端、低内存常驻 Linux 主机的长期零泄漏运行，`CDPClient.call()` 在协议层强制执行双 Tab 物理隔离：

- **`chat` Tab**：常驻停留在 `/chat`，任何企图向 `chat` Tab 发送非 `/chat` URL 的 `Page.navigate` 均在客户端层直接抛错阻断；缺失或白屏时通过 `ensure-chat` / `watchdog.sh` 自动自愈水合。
- **`work` Tab**：承载所有视频/图文/长文阅读、热榜、搜索、主页访问、通知巡检与点赞/收藏/评论/分享；任何企图在 `work` Tab 打开 `/chat` 的调用均被拒绝（退出码 `2`）。每次任务结束后，`finally` 块自动调用 `stop_playback()` 停播静音并停泊至 `about:blank` 释放渲染器内存。

## 3. 5 态幂等账本与三模态私信防假阳性验真

所有真实写操作（`--send`）均写入 SQLite `douyin_actions` 表并经历严格的 5 态流转：

- `PENDING` / `SENDING`：写前门禁通过、即将派发物理点击或回车；若写前元素定位失败（未发生派发），直接返回 `FAILED_DEFINITE`（退出码 `4`），绝不遗留脏 `SENDING` 锁。
- `CONFIRMED`（退出码 `0`）：经后端 XHR/Protobuf 状态码与前端 DOM/Fiber 证据仲裁确认落盘；相同 `--task-id` 再次调用将直接幂等跳过（零浏览器操作）。
- `FAILED_DEFINITE`（退出码 `4`）：捕获明确接口拒发码（如 `3002123` 作者限评）、拒收 Toast 或私信气泡旁新增红色失败感叹号；若判定为 `rate_limited=true`，自动记入 `15m -> 1h -> 6h` 阶梯退避冷却。
- `UNKNOWN_NEED_AUDIT`（退出码 `6`）：动作已派发但确认窗口内未获明确成功或明确失败回执（例如网络抖动，或图文混发 `image_text` 中图片已送达而文字未验真 `image_confirmed_text_unverified`）。此时**严禁自动盲目重发**，须先调用只读命令核实远端真实状态后，方可显式携带 `--audit-retry` 补发。

## 4. 不可违背的 7 条工程与反爬红线

1. **单轻量依赖**：核心仅依赖 `websocket-client>=1.6.0`，零 Playwright / Selenium / Puppeteer / Node 常驻驱动。
2. **无痕 JS 执行（核心反爬护栏）**：**严禁调用 `Runtime.enable`**（规避 V8 Inspector 序列化检测特征），**严禁调用 `Page.addScriptToEvaluateOnNewDocument` 或挂载 `window.__` 全局变量**，`douyin_bot/` 内**严禁 `eval_js(f"...")` 动态拼接**；统一经懒缓存 `globalThis` `objectId`（遇 `-32000` 自动刷新一次）调用 `Runtime.callFunctionOn` 结构化传参。
3. **全量写门禁与 5 态账本收口**：默认 `dry-run`（`DOUYIN_BOT_ALLOW_SEND=0`），所有写路径必须接入 `WriteWorkflowRunner` 与 `guards.py`。
4. **四级证据仲裁**：`Tier A 被动 XHR JSON` > `Tier B data-e2e / ARIA 状态属性` > `Tier C 受控 fiber_reader.js 内存 props` > `Tier D 相对几何与颜色辅助`；Tier D 颜色/SVG path 差异仅记 `degraded_warnings`，绝不一票否决协议真值。
5. **本地回环与子进程安全**：CDP HTTP 端点默认强制本地回环（`127.0.0.1` / `localhost` / `::1`）；全仓 `subprocess` 调用强制 `shell=False`。
6. **纯 JSON 管道契约**：`stdout` 恒为单对象合法 JSON，进度心跳与弃用提示仅输出至 `stderr`；严格遵循标准退出码 `0 / 2 / 3 / 4 / 5 / 6 / 75`。
7. **真机防御分支保护**：保留全部实战沉淀的边缘容错（短链 `aweme_id` 回填、动态顶栏遮挡二段滚屏、连播双状态关闭、`/chat` 粘滞搜索态退出、分享按钮翻转为「捎句话」验真等）。

> 上述红线由 `python3 scripts/arch-guard.py` 在本地与 GitHub Actions CI 中自动静态强制校验。

## 5. 实机验证的 13 项抖音网页版协议与 DOM 真值备忘

社区贡献者在修改选择器或 JS 探针时，请务必注意以下已在实机验证的线上事实（避免踩入常见前端假设陷阱）：

| 编号 | 抖音网页版线上真值 | 仓库当前标准解法 |
| :---: | :--- | :--- |
| 1 | **Draft.js 已退役，全面切换为 ByteDance `editor-kit` / Slate**：作品页评论框未点击前懒加载不挂载 `[contenteditable]`；`/chat` 输入框为 `[data-e2e="msg-input"]` 下的 `[data-slate-editor="true"]`（无 `role="textbox"`） | `js/composer.js` 多引擎按优先级自动探测，未挂载时返回 `needs_lazy_wake_click` 安全唤醒点击点 |
| 2 | **`/chat` 具备 4 个稳定原生 `[data-e2e]` 锚点**：`conversation-item`、`msg-item-content`、`msg-item-reference`、`msg-input` | `js/chat_probe.js` 以 4 个 `data-e2e` 为主锚点，结合头像相对水平位置（本人 `>0.5`，对方 `<0.5`）做零类名兜底 |
| 3 | **`/chat` React Fiber 对象为 3 层 `Object.create` 原型链，且对方消息 `isMyMessage` 恒为 `true`**：`Object.keys()` 或 `{...obj}` 会丢失 90% 原型属性 | `js/fiber_reader.js` 按具名属性直接穿透原型链读取；严读原型 getter `isFromMe`，**绝对禁用 `isMyMessage`** |
| 4 | **`/chat` 乐观上屏假阳性陷阱**：被非互关限发或拒收时，输入框同样会清空并插入气泡，随后才在气泡旁渲染红色重试叹号或弹出 Toast | `evidence.arbitrate_chat_send` 采集发送前基线快照，反向核验红叹号增量、`flightStatus === 4`、IM HTTP 200 与 Toast |
| 5 | **独立 `/video/<id>` 页的 `[data-e2e="video-player-digg/collect"]` 为 `0x0` 隐藏节点**，且未点赞 Lottie SVG 含 29–31 条白色 `<path>` | 隐藏节点仅提取 `data-e2e-state` / Fiber 作 Tier B/C 状态证据；实际点击目标限定在 `[data-e2e="detail-video-info"]` 可见容器内 |
| 6 | **自动连播开关 `button.xg-switch` 恒带静态 `aria-checked="true"`**：连播关闭时 `aria-checked` 仍为 `"true"` | `js/media_probe.js` 严禁采信 `aria-checked`，仅凭 `data-e2e-state` 命中 `auto-playing` / `auto-play-on` 或 `.xg-switch-checked` 判定 |
| 7 | **顶栏遮挡高度双域不同**：`work` Tab `#douyin-header` 约 `56px`（高 `z-index`），`/chat` 无 `<header>` 但顶部搜索区占 `60px` | `js/locator.js` `measure_header` 实时测量顶栏 `bottom + 12px`，缺失时按 `/chat` (`60.0`) 与 `work` (`68.0`) 差异回退 |
| 8 | **`/hot` 热榜横跨 `www.douyin.com` 与 `www-hj.douyin.com` 双域名，且热词 `group_id != aweme_id`** | `endpoints.py` 按路径正则匹配不锁死子域名；热词字段显式命名 `hot_group_id`，`canary` 仅从 `/video/7...` 或推荐流非直播条目取样 |
| 9 | **群聊 `@mention` 弹层中群主/管理员 `roleTag`（`群主`/`管理员`）位于 DOM 首行、真实昵称在次行，且存在 3 层嵌套容器** | `features/chat/composer_ops.py` 做祖先去重，优先读显式 `userName` 子节点，分行回退时自动跳过 `群主`/`管理员` 标签行 |
| 10 | **Wayland 后台 Tab 渲染节流与冷启动二段水合延迟**：热榜视频链接与作品评论区常晚于首个 XHR 1.5s–2.5s 挂载 | `canary` 连接 `work` Tab 时 `bring_to_front=True`（`finally` 停泊切回 `/chat`）并内置二段水合宽限窗口 |
| 11 | **万评热帖新发评论翻页淹没**：热门视频按热度排序时，刚发布的新评论可能不在默认首屏评论流中 | `comments --insert-ids <cid>` 支持服务端 `O(1)` 置顶核验，结合评论区 Fiber `cid` 兜底提取确保可靠回执 |
| 12 | **网页端原生 IM 媒体上传与 `cmd 100` 协议契约**：`upload/config/v2?aid=6383` 按空间分发短效 STS（`aweme_im_files` 文件、`zhenzhen` 动图/图片），经 `vod.bytedanceapi.com` AWS4-HMAC-SHA256 `ApplyUploadInner` → 直传二进制 POST（8 位小写 `Content-CRC32` + 文件类强制服务端 GCM 加密）→ `CommitUploadInner`，再向 `imapi.douyin.com/v1/message/send` 发送纯 Protobuf `cmd 100`（免 `a_bogus`）；收藏表情来自 `CUSTOM_STICKER_PAGE`（`aid=1128`）零上传复用 `type=5/501` | `features/chat/im_upload.py` 全程主机侧二进制流直传（零浏览器 Base64 防 OOM，进程内按账号/空间缓存 STS）；`adapters/douyin/im_proto.py` 强制 `message_type` 白名单/黑名单与 Schema 校验；`im_sender.py` 走完整 `WriteWorkflowRunner` + 确定性 UUIDv5 `client_message_id` |
| 13 | **`cmd 100` 幽灵消息（影子过滤）陷阱**：网页端 `Refer.PC` 发送 `type=17` 原生语音等受限类型时，外层 Protobuf 返回 `status_code=0`、`send_status=0`、`check_code=0` 与非空 `server_message_id`，但 `check_message` 内嵌 JSON 返回 `{"status_code":10502,"raw_check_code":1}` 且 Fiber `ext` 回写 `im_callback_status_code="10502"`、`visible_code="1"`、`s:visible="<sender_uid>"`（仅发送者可见、对方收不到） | `im_proto.py` 永久封禁 `type=17` 并解析 `check_message` 内嵌拒绝码；`chat_probe.js` 严格过滤 `null` 防止字符串化误判；`im_sender.py`（含 `--audit-retry`）发现 `is_self_visible_only` 或非零 `im_callback_status_code` 立即熔断落 `FAILED_DEFINITE`（退出码 `4`） |

## 6. 前端改版后的“5 分钟夹具驱动修复”标准步骤

当抖音网页版发生局部改版时：
1. 在已登录环境运行只读金丝雀巡检并导出脱敏夹具：
   ```bash
   douyin-ctl canary --suite all --dump-sanitized-fixture /tmp/dy-fx
   ```
2. 将脱敏夹具放入 `tests/fixtures/`（已自动通过 `pii-check` 门禁，无任何真实 ID 或隐私数据）。
3. 在 `tests/` 中新增针对该夹具的离线复现断言，修改 `douyin_bot/adapters/douyin/` 或 `douyin_bot/js/*.js` 直至测试转绿。
4. 运行 `python3 scripts/arch-guard.py && python3 scripts/pii-check.py && python3 -W error::ResourceWarning -m unittest discover -s tests` 验收提交。
