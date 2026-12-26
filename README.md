# douyin-bot

超轻量、零后台常驻的抖音网页版原生 CDP 自动化运行时与 AI Agent 控制工具箱 —— 原生支持 **Linux / macOS / Windows (WSL2)**，无需 Playwright 或 Node.js 常驻驱动，基于 Apache-2.0 协议开源。

> **合规与安全红线提示**：本项目仅面向**个人单账号无障碍辅助浏览与人机协同（Human-in-the-Loop）个人 AI Agent 效率场景**。所有写操作默认 `dry-run` 禁发，遇到验证码或掉登录立即暂停交由人工处理（退出码 `3`）。项目**永久不提供、亦不接受**任何验证码识别绕过、私有协议签名逆向、多账号群控或批量刷量爬虫功能（详见文末[法务免责与反滥用声明](#法务免责与反滥用声明四不接红线)及 [`SECURITY.md`](SECURITY.md)）。

---

## 为什么选择 `douyin-bot`？

- **零常驻极速内核（单依赖 `websocket-client`）**：
  - 不启动沉重的 Playwright / Selenium / Node.js 后台守护进程，CLI 每次调用直连浏览器原生 CDP WebSocket，用完即退（状态体检 `<70 ms`；低至 4GB 内存的轻量 Linux 小主机亦可 7×24 小时零泄漏常驻）。
  - 纯 POSIX 原生架构：**Linux、macOS 与 Windows WSL2** 共享同一套纯粹的 UNIX 工具链（不做脆弱的 Win32 硬适配）。
- **无痕前端探针与四级抗改版契约（`douyin_bot/js/` + `adapters/douyin/`）**：
  - **零 `Runtime.enable`、零 `window.__` 全局注入、零 `eval_js(f"...")` 字符串拼接**：8 份浏览器探针均为独立匿名纯函数，经懒缓存 `globalThis` `objectId` 调用 `Runtime.callFunctionOn` 结构化传参。
  - 确立 `被动 XHR JSON > data-e2e / ARIA > 受控 React Fiber 内存态 > 相对几何辅助` 四级证据仲裁，内建 `douyin-ctl canary` 只读契约巡检与一键离线脱敏夹具导出。
- **双 Tab 物理隔离与资源自动停泊**：
  - `chat` Tab 常驻专守 `/chat`（协议层拦截任何偏航跳转，断线或关闭自动水合自愈）；
  - `work` Tab 专职刷流、热榜、搜索、通知、深度看作品与互动，任务结束自动停播静音并停泊至 `about:blank` 释放渲染器内存。
- **5 态 SQLite 幂等账本 + 三层写安全护栏（AI Agent 可放心托管）**：
  - 全部写路径（含 `say-emoji`/`say-file`/`say-raw`）默认 `dry-run`，统一接入 12 步 `WriteWorkflowRunner` 与 `douyin_actions` 5 态幂等账本（私信支持纯文本/纯图/图文三模态防乐观假阳性验真与影子过滤熔断，未决严格返退出码 `6` 防重发）；
  - 内置 **账号 SHA-256 指纹锁**（防串号）、**风控阶梯退避冷却**（`15m -> 1h -> 6h`）、**6 桶滚动写熔断**、**会话白名单**、**本地回环 CDP 强制校验**以及 **`--wrap-untrusted` 抗间接提示词注入边界包裹**。
- **多模态作品深度阅读**：
  - 单次加载自动识别视频 `/video/`、图文 `/note/` 与长文 `/article/`（直解 Markdown 正文）；优先提取原生软字幕与 AI 章节摘要，无字幕时可按需调用 `ffmpeg` 合成 `<120KB` 网格拼图与 16kHz 单声道低码率音轨供多模态大模型理解。

---

## 3 分钟快速开始（Linux / macOS / Windows WSL2）

### 1. 安装包与 CLI（在终端或 WSL2 Ubuntu 内执行）

```bash
python3 -m venv venv
./venv/bin/pip install -e .
# 验证 CLI 就绪（也可直接运行 ./bin/douyin-ctl.py）
./venv/bin/douyin-ctl --version
```

### 2. 以独立 Profile 启动本地 Chrome / Chromium（强制绑 `127.0.0.1:9222`）

切勿绑定 `0.0.0.0`！使用独立 `--user-data-dir` 启动浏览器并手动扫码登录抖音网页版：

```bash
# Linux 桌面 & Windows WSL2（推荐：利用 WSLg 直接在 WSL2 内运行 Linux 版 Chrome/Chromium）
google-chrome \
  --remote-debugging-address=127.0.0.1 \
  --remote-debugging-port=9222 \
  --user-data-dir="$HOME/.local/share/douyin-bot/chrome-profile" \
  "https://www.douyin.com/chat"
# （若安装的是 Chromium，将首行命令换为 chromium 或 chromium-browser 即可）

# macOS (Google Chrome)
/Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome \
  --remote-debugging-address=127.0.0.1 \
  --remote-debugging-port=9222 \
  --user-data-dir="$HOME/.local/share/douyin-bot/chrome-profile" \
  "https://www.douyin.com/chat"
```

> **Windows 用户原生 WSL2 使用说明（零硬适配）**：
> - **方案 A（最省心 · 纯 WSLg 闭环）**：Windows 11 / 新版 WSL2 原生自带 WSLg 图形界面。直接在 WSL2 Ubuntu 中安装 Linux 版 Chrome/Chromium 与 `ffmpeg`，执行上方 Linux 命令即可在 Windows 桌面弹出浏览器窗口扫码；网络回环（`127.0.0.1:9222`）、`flock` 文件锁与本地文件路径 100% 原生闭环。
> - **方案 B（复用宿主机 Windows Chrome）**：Windows 11 `23H2+` 在 `%UserProfile%\.wslconfig` 开启 `[wsl2]` `networkingMode=mirrored` 后，WSL2 与宿主机原生共享 `127.0.0.1`。在 Windows 启动带 `--remote-debugging-address=127.0.0.1 --remote-debugging-port=9222 --user-data-dir=...` 的 `chrome.exe`，WSL2 内的 `douyin-ctl` 即可直连（仅注意 `say --image` 发图时用 `$(wslpath -w ./demo.png)` 传入宿主机可见路径）。

### 3. 初始化私密运行配置与体验命令（本地隔离，不入库）

```bash
mkdir -p ~/.local/share/douyin-bot && chmod 700 ~/.local/share/douyin-bot
cp config/send.env.example ~/.local/share/douyin-bot/send.env
chmod 600 ~/.local/share/douyin-bot/send.env
# 默认 DOUYIN_BOT_ALLOW_SEND=0（安全 dry-run 演练模式）；需要真实发送时再按需改为 1 并填写 DOUYIN_BOT_SELF_NICKNAME

# 体检并绑定当前登录账号的 SHA-256 指纹锁
./venv/bin/douyin-ctl status --ensure-chat
./venv/bin/douyin-ctl account bind

# 只读巡检热榜与私信收件箱（接入 AI Agent 时建议加 --wrap-untrusted 包裹外部不可信文本）
./venv/bin/douyin-ctl --wrap-untrusted hotboard --limit 10
./venv/bin/douyin-ctl --wrap-untrusted check-inbox
```

> **进阶：7×24 常驻 Linux 主机部署（Mini-PC / 云主机 / NAS / ARM 开发板）**：Wayland/X11 低耗浏览器参数见 `config/chromium-flags.linux.txt`（ARM/树莓派 V3D 硬件加速参数见 `config/chromium-flags.rpi5.txt`），远程 AI Agent SSH 协同与双向脱敏同步规范见 [`docs/MUSE_SKILL.md`](docs/MUSE_SKILL.md) 与 [`docs/SYNC.md`](docs/SYNC.md)。

---

## 目录结构

```text
douyin-bot/
├── pyproject.toml                 # 标准 Python 包元数据与 douyin-ctl CLI 脚本入口
├── LICENSE / NOTICE / CHANGELOG.md# Apache-2.0 许可证、无隶属商标声明与版本变更记录
├── SECURITY.md                    # 安全威胁模型（CDP 回环强制 / 防提示词注入）与漏洞私密上报
├── CONTRIBUTING.md                # 社区贡献指南、/claim 认领规则与零真机夹具驱动工作流
├── AGENTS.md / CLAUDE.md          # AI 编程助手强制架构与反爬红线契约
├── SKILL.md                       # 通用 AI Agent 操控技能说明（Claude Code / OpenClaw / Cursor）
├── .github/                       # 双系统 CI 矩阵、/claim 自动认领工作流与脱敏 Issue/PR 模板
├── douyin_bot/                    # 分层核心 Python 包
│   ├── cli.py / __main__.py       # 统一 CLI 路由主入口（douyin-ctl / python -m douyin_bot）
│   ├── runtime/                   # CDP 底座、网络监听、SQLite WAL 账本、O(1) 用户正排索引、三层护栏、POSIX 锁与写工作流引擎
│   ├── adapters/douyin/           # 抖音站点契约唯一真源（选择器、端点、错误码、分级证据仲裁、金丝雀规格）
│   ├── js/                        # 8 份独立无痕浏览器匿名 JS 探针（零 Runtime.enable / 零 window.__）
│   └── features/                  # 业务域模块（read / browse / react / comment / chat / share / canary）
├── bin/
│   ├── douyin-ctl.py              # 向后兼容 CLI 脚本门面（转发至 douyin_bot.cli）
│   ├── douyin_{cdp,actions,chat,browse,read,comment,react,share}.py  # 向后兼容重导出门面
│   ├── run-with-lock.sh           # POSIX 防并发互斥锁包装器（Linux flock + macOS fcntl.flock）
│   ├── healthcheck.py             # 纯 CDP 极速综合体检（<0.2s）
│   ├── watchdog.sh / backup.sh    # 常驻主机巡检自愈与脱敏状态归档脚本
│   ├── video-digest.py            # 轻量视频文案/热评与抽帧摘要
│   ├── vnc-qr-helper.sh           # 无头 Linux 一次性密码临时 wayvnc（仅绑 127.0.0.1:5900）
│   └── xdg-open                   # 外部自定义协议探测拦截 shim
├── config/
│   ├── chromium-flags.linux.txt   # 通用 Linux Wayland/X11 Chromium 低耗运行参数
│   ├── chromium-flags.rpi5.txt    # ARM / 树莓派 5 GPU 专用可选 Chromium 参数
│   └── send.env.example           # 本地私密配置模板（默认 DOUYIN_BOT_ALLOW_SEND=0）
├── docs/
│   ├── ARCHITECTURE.md            # 四层架构白皮书、7 条红线与 13 项抖音真机 DOM/Fiber/IM 勘探真值
│   ├── SEED_ISSUES.md             # v2.2–v2.3 聚焦稳定性、可维护性与跨视口的 10 个高价值种子任务清单
│   ├── MUSE_SKILL.md              # 远程常驻 Linux 主机 × 云端 AI Agent SSH 协同范本
│   └── SYNC.md                    # 开发机 ↔ 远程常驻 Linux 主机双向脱敏同步指南
├── scripts/
│   ├── arch-guard.py              # 架构、反爬、安全、依赖与脚本 +x 权限静态门禁扫描器
│   ├── pii-check.py               # 隐私、密钥、内网 IP 与真实 19 位作品 ID 静态扫描器
│   ├── bootstrap-github-issues.sh # GitHub 标签与首批种子 Issue 幂等初始化脚本（默认 dry-run）
│   └── sync-{to,from}-pi.sh       # 远程常驻主机双向安全同步脚本（含状态目录迁移辅助）
└── tests/                         # 480+ 离线单元测试 + tests/fixtures/ 14 份脱敏 DOM/XHR 夹具
```

---

## 常用命令速查（`douyin-ctl` 或 `./bin/douyin-ctl.py`）

| 场景 | 命令示例 |
| :--- | :--- |
| **状态体检、`/chat` 自愈与契约巡检** | `douyin-ctl status [--ensure-chat]`（含 `account_lock` / `cooldown` / `write_fuse`）<br>`douyin-ctl ensure-chat` 或 `./bin/healthcheck.py`<br>`douyin-ctl canary [--suite core\|chat\|work\|all] [--sample-aweme <ID>] [--dump-sanitized-fixture <dir>]` |
| **账号指纹锁、状态机、账本与用户记忆索引** | `douyin-ctl account status\|bind\|reset`<br>`douyin-ctl fsm show\|pause\|resume\|clear-cooldown`<br>`douyin-ctl fsm allow-chat "示例群聊"`<br>`douyin-ctl [--wrap-untrusted] ledger list [--pending-only] [--limit 20]`<br>`douyin-ctl ledger resolve <task_id> --status CONFIRMED\|FAILED_DEFINITE [--aweme-id <key>] [--note <reason>]`<br>`douyin-ctl [--wrap-untrusted] user get\|memo\|list\|forget ...`（本地 O(1) 正排身份与互动记忆，好友/群改名不断联） |
| **巡检私信/群未读（火花与真实未读分离）** | `douyin-ctl [--wrap-untrusted] check-inbox` |
| **读取会话消息（含富媒体结构化解析与曾用名 / `@user_key` 路由）** | `douyin-ctl [--wrap-untrusted] read-chat "示例群聊" --limit 15 [--scroll-up 2]`（自动脱敏解析语音/文件/自定义表情/视频；亦支持 `@u:<uid>` / `@g:<id>`） |
| **发送私聊 / 群聊（5 态账本 + 三模态验真）** | `douyin-ctl say "示例群聊" "收到啦" [--task-id chat_001]`<br>`douyin-ctl say "示例好友" --image /tmp/demo.png [--task-id img_001]`<br>`douyin-ctl say "示例群聊" "看到了" --quote last_other --mention "群成员昵称" [--task-id q_001]` |
| **收藏表情、本地 GIF 动图与文件（主机侧直传 + `cmd 100`）** | `douyin-ctl [--wrap-untrusted] list-emojis [--source all\|favorite\|trending] [--query "关键词"]`<br>`douyin-ctl say-emoji "示例好友" --emoji-id <id>\|--query "关键词"\|--gif /tmp/demo.gif [--task-id em1] [--send]`<br>`douyin-ctl say-file "示例好友" /tmp/demo.pdf [--task-id f1] [--send]`<br>`douyin-ctl say-raw "示例好友" --message-type <type> --content-json '<json>' [--task-id r1] [--send]`（默认 `dry-run`，严格类型白名单与影子过滤熔断） |
| **私聊演练 / 表情回应 / 撤回本人消息** | `douyin-ctl reply --chat "示例群聊" --quote last_other --text "演练"`（默认 `dry-run` 零发送）<br>`douyin-ctl chat-react "示例群聊" --target last_other --emoji 微笑 [--task-id cr1] [--send]`<br>`douyin-ctl chat-recall "示例好友" --target <msg_id\|last_me> [--task-id rc1] [--send]` |
| **从创作者主页发起私信（严守双 Tab 隔离）** | `douyin-ctl dm-user <sec_uid或主页URL> [--no-park]` |
| **互动通知、搜索与个人主页** | `douyin-ctl [--wrap-untrusted] notifications [--category all\|like\|comment\|at\|follow] [--unread-only]`<br>`douyin-ctl [--wrap-untrusted] search "关键词" [--type general\|user] --limit 10`<br>`douyin-ctl [--wrap-untrusted] profile self\|<sec_uid> [--tab posts\|likes\|favorites] --limit 10` |
| **拟人顺序刷流与实时热榜** | `douyin-ctl [--wrap-untrusted] feed --source recommend\|follow\|friend --browse 6 --dwell 1.8,4.0 --skip-live --park`<br>`douyin-ctl [--wrap-untrusted] hotboard [--limit 20] [--include-trending]` |
| **深度看作品与极速评论巡检** | `douyin-ctl [--wrap-untrusted] read <aweme_id或URL> [--storyboard auto] [--audio auto] [--timeout 45] [--heartbeat 5]`<br>`douyin-ctl [--wrap-untrusted] comments <aweme_id或URL> --limit 20 [--with-replies] [--insert-ids <cid>]` |
| **作品赞/藏、评论点赞、发评、关注与分享** | `douyin-ctl like <ID> --task-id t1 [--send]` / `douyin-ctl favorite <ID> --task-id t2 [--send]`<br>`douyin-ctl comment-like <ID> --cid <cid> --task-id t3 [--send]`（默认开启 `--verify-persist` 重载核验）<br>`douyin-ctl comment <ID> "文案" --task-id t4 [--reply-to <cid>] [--send]`<br>`douyin-ctl follow <sec_uid或URL> --task-id f1 [--unfollow] [--send]`<br>`douyin-ctl engage <ID> --like --favorite --comment "文案" --task-id e1 [--send]`<br>`douyin-ctl share <ID或URL> --to "示例好友" [--note "附言"] --task-id s1 [--send]` |
| **停泊 work Tab 释放内存** | `douyin-ctl park-work` |

### 统一退出码契约

- `0`：成功（`CONFIRMED` / 远端已生效 `already` 零点击 / `dry-run` 通过 / 幂等查重跳过）
- `2`：参数非法、拒绝 `/chat` 越界目标、写命令违规传入 `--no-lock` 或命中敏感外发信息拦截
- `3`：检测到验证码 / 安全验证 / 登录失效 / `PAUSED_FOR_HUMAN`（**必须立即中止自动化交由人工处理**）
- `4`：明确业务或定位失败（`FAILED_DEFINITE`；若 `rate_limited=true` 自动记入阶梯退避冷却；DOM 失败可附 `diag_screenshot`）
- `5`：被安全护栏或账本门禁拦截（`account_mismatch`、`rate_limit_cooldown_active`、`write_fuse_tripped`、非白名单或 `ALLOW_SEND!=1`，全系写命令含 `/chat` `--send`/`say` 均零 CDP 拦截）
- `6`：`UNKNOWN_NEED_AUDIT`（提交状态未决；**严禁盲目自动重试**，须先通过 `ledger list --pending-only` 与只读命令核实远端状态后，再视模态选择 `--audit-retry` 或 `ledger resolve` 结案）
- `75`：CLI 进程内互斥锁忙或等待锁超时（`stdout` 输出 `lock_busy` / `lock_wait_timeout` JSON，含 `holder` 信息）

---

## 本地测试与质量门禁

全套离线测试零网络依赖、零浏览器真机依赖、零 SQLite `ResourceWarning`：

```bash
python3 scripts/arch-guard.py
python3 scripts/pii-check.py
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

欢迎在 Issue 下评论 `/claim` 参与社区共建！聚焦稳定性、反硬编码架构与跨视口体验的 10 个精简高价值任务见 [`docs/SEED_ISSUES.md`](docs/SEED_ISSUES.md)，版本记录见 [`CHANGELOG.md`](CHANGELOG.md)，完整架构契约见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)，贡献流程与双级验收门禁见 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

---

## 法务免责与反滥用声明（“四不接”红线）

1. **非官方无隶属声明**：“抖音”与“Douyin”为字节跳动关联公司的商标或注册商标。本项目为独立开源的个人浏览器辅助运行时，与字节跳动或抖音官方无任何隶属、合作、授权或背书关系。
2. **预期正当用途**：本项目仅设计用于用户对**本人合法持有并手动登录的单个账号**进行无障碍浏览辅助、消息摘要及人机协同低频交互。使用者须自行确保其使用行为符合所在地法律法规及目标平台服务协议，作者与贡献者不对任何违规滥用或账号限制承担责任。
3. **永久反滥用“四不接”红线**：社区**坚决拒收**以下任何形式的代码、Issue 或讨论：
   - 任何验证码识别、滑块/旋转/点选绕过或安全验证破解；
   - 任何平台私有请求签名（如 `a_bogus`、`X-Bogus` 等）逆向伪造；
   - 任何多账号池并发群控、Cookie 批量导入、删除或绕过 `guards.py` 写熔断与白名单的刷量/群发改造；
   - 任何绕过权限的批量无水印下载或大规模未授权数据抓取爬虫。
4. **AI Agent 安全提示**：请务必保持 Chrome/Chromium 仅绑定 `127.0.0.1` 本地回环，并在接入大模型 Agent 时开启 `--wrap-untrusted`（`DOUYIN_BOT_WRAP_UNTRUSTED=1`）防范评论区与私信中的间接提示词注入。完整安全指南与私密漏洞上报方式见 [`SECURITY.md`](SECURITY.md)。
