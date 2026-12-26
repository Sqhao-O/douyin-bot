# 远程常驻 Linux 主机与 GitHub 双向同步规则（Sync Guide）

本文档定义 **公开开源仓库（`douyin-bot`）** 与 **7×24 远程常驻 Linux 运行目录（Mini-PC / 云主机 / NAS / 树莓派等，推荐 `/opt/douyin-bot`，兼容旧版 `/opt/seestars`）** 之间的安全同步规范，确保：

1. **零隐私泄露**：Cookie、浏览器 Profile、`send.env`、`state.db`、真实 IP、个人昵称、群名、真实作品 ID、远端历史 `.git` 记录**永远不进入公开仓库**。
2. **零线上破坏**：默认全部 `dry-run` 预览差异，不覆盖远端主机运行态数据、虚拟环境与本地调优参数；发布后自动编译与单测验收。

---

## 1. 三地职责与隔离红线

| 位置 | 角色 | 可包含内容 | 严禁包含 / 严禁操作 |
| :--- | :--- | :--- | :--- |
| **公开 GitHub 仓库（`douyin-bot`）** | 脱敏代码唯一主源（Source of Truth） | `douyin_bot/`、`pyproject.toml`、`bin/`、`tests/`（含 `tests/fixtures/` 脱敏夹具）、`config/*.example`、`config/chromium-flags.*.txt`、`scripts/`、`docs/`、`README.md` | 任何真实 IP、本机用户名、个人昵称/群名、真实 19 位 `aweme_id`、Cookie、密钥、远端旧 `.git` 历史 |
| **远程常驻 Linux 运行目录（`/opt/douyin-bot` + `~/.local/share/douyin-bot`）** | 线上常驻运行环境 | 代码副本、本地回滚用 `.git`、`venv/`、本地手顺文档；状态目录 `~/.local/share/douyin-bot/`（只读兼容旧 `/var/lib/seestars/`）下保存 `send.env` 与 `state.db` | **严禁**直接在常驻运行目录绑定公开 GitHub remote 并裸 `git push` |
| **私有本地运维工作区（仓库外独立目录）** | 个人装机笔记、连接信息、操作日志 | Tailscale/局域网 IP、硬件装机日志、个人交接文档（仍不存明文密码/Cookie） | **严禁**合并进 `douyin-bot` 或推送到公开仓库 |

---

## 2. 文件级同步矩阵

| 路径 | 本地 `douyin-bot` → 常驻主机 (`sync-to-pi.sh`) | 常驻主机 → 本地 `douyin-bot` (`sync-from-pi.sh`) | 说明 |
| :--- | :---: | :---: | :--- |
| `douyin_bot/**`（含 `runtime/`、`adapters/`、`js/`、`features/`） | 同步 | 同步（仅 `git archive HEAD`） | 分层核心包与 JS 契约资产 |
| `pyproject.toml`, `requirements.txt`, `SKILL.md`, `docs/MUSE_SKILL.md` | 同步 | 手动按需更新 | 包元数据、Python 依赖清单与脱敏 AI Agent 操控说明 |
| `bin/*.py`, `bin/*.sh`, `bin/xdg-open` | 同步 | 同步（仅 `git archive HEAD`） | 兼容门面与运维脚本 |
| `tests/test_*.py`, `tests/fixtures/*` | 同步 | 同步（需复核全部使用合成测试 ID/通用文案） | 离线单测与脱敏 DOM/XHR 夹具 |
| `scripts/migrate-pi5.sh` | 同步 | 手动按需更新 | 树莓派状态目录零停机迁移脚本（默认 dry-run） |
| `config/chromium-flags.linux.txt`, `config/chromium-flags.rpi5.txt`, `config/chromium-flags.txt` | 默认跳过（加 `--with-config` 才覆盖） | 默认跳过（加 `--with-config` 才拉取） | 通用 Linux 与树莓派 5 专用 Chromium 调优参数 |
| `config/send.env.example` | 不同步 | 不同步 | 仅作为模板留在仓库 |
| `~/.local/share/douyin-bot/send.env`（及旧 `/var/lib/seestars/send.env`） | **永不同步** | **永不同步** | 含 `DOUYIN_BOT_ALLOW_SEND`、`DOUYIN_BOT_SELF_NICKNAME` 等私密运行配置 |
| `~/.local/share/douyin-bot/state.db*`（及旧 `/var/lib/seestars/state.db*`）, `*.lock`, `backups/` | **永不同步** | **永不同步** | 运行态幂等账本与锁文件 |
| `/var/lib/douyin-browser/profile/` | **永不同步** | **永不同步** | 浏览器登录态与 Cookie |
| `<PI_APP_DIR>/venv/`, `.git/`, `*.bak*`, `README-douyin-ctl.md` | **永不同步** | **永不同步** | 树莓派私有环境与含真实群名示例的本地速查 |

---

## 3. 首次本地配置（均已 `.gitignore`，不会入库）

### 3.1 本地同步连接配置 `.sync.env.local`

在仓库根目录创建 `.sync.env.local`（不要提交）：

```bash
PI_SSH_TARGET=<linux-user>@<your-tailscale-or-lan-ip>
PI_APP_DIR=/opt/douyin-bot
PI_SSH_KEY=~/.ssh/id_ed25519
```

### 3.2 个人敏感词自检表 `.pii-blocklist.local`

在仓库根目录创建 `.pii-blocklist.local`（每行一个字面量，或 `re:<正则>`，不要提交）：

```text
# 填入绝不能出现在公开仓库中的个人标识
your_douyin_nickname
your_group_chat_name
your_local_username
re:your_campus_ip_prefix\.
```

以后每次执行 `python3 scripts/pii-check.py` 或 `scripts/sync-from-pi.sh --apply` 都会自动按此表拦截。

### 3.3 树莓派运行环境前置项与状态目录迁移（一次性补齐）

公开仓库代码通过环境变量读取默认评论查重昵称（不硬编码在代码中），并采用 `DOUYIN_BOT_*` 与 `~/.local/share/douyin-bot/` 作为默认规范（仍只读兼容旧 `SEESTARS_*` / `DOUYIN_SELF_NICKNAME` / `/var/lib/seestars`）。在向树莓派部署脱敏代码前，请先确认 `send.env` 包含：

```bash
DOUYIN_BOT_ALLOW_SEND=1
DOUYIN_BOT_SELF_NICKNAME=<你的抖音昵称或独特子串>
# 可选：附加敏感外发拦截正则（如本机出口 IP 前缀）
# DOUYIN_BOT_EXTRA_SENSITIVE_REGEX=
# 可选：覆盖防失控写操作熔断高阈值（完整列表见 config/send.env.example，设 0 关闭单桶）
# DOUYIN_BOT_FUSE_LIKE_24H=80
# DOUYIN_BOT_FUSE_SHARE_24H=30
# DOUYIN_BOT_FUSE_CHAT_1H=60
```

如需将旧环境 `/var/lib/seestars/{state.db,send.env}` 零停机迁移至 `~/.local/share/douyin-bot/`（自动做 WAL 一致性备份并将 `SEESTARS_*` 转为 `DOUYIN_BOT_*`），在远端主机执行：

```bash
# 先 dry-run 预览，确认无误再 --apply
/opt/douyin-bot/scripts/migrate-pi5.sh
/opt/douyin-bot/scripts/migrate-pi5.sh --apply
```

`scripts/sync-to-pi.sh` 会在 `--apply` 前自动检查远端 `send.env` 是否已配置 `DOUYIN_BOT_SELF_NICKNAME`（或兼容旧键 `DOUYIN_SELF_NICKNAME`，仅判断键是否存在，不回显值），未配置时默认拒绝覆盖，防止评论查重静默失效。首次登录抖音后建议在远端主机执行一次 `/opt/douyin-bot/bin/douyin-ctl.py account bind` 绑定账号指纹锁。

---

## 4. 场景一：本地开发后部署到常驻主机（推荐主方向）

```bash
# 1. 先跑脱敏自检与本地单测
python3 scripts/pii-check.py
python3 -m unittest discover -s tests -v

# 2. 预览将同步到远端主机的差异（默认 dry-run，零改动）
./scripts/sync-to-pi.sh

# 3. 确认差异无误后正式同步，并在远端自动执行 py_compile + unittest
./scripts/sync-to-pi.sh --apply --commit-remote
```

- 如需同时下发新的 `config/chromium-flags.linux.txt` / `config/chromium-flags.rpi5.txt`（及 `config/chromium-flags.txt`），追加 `--with-config`（下发后按需在远端主机 `sudo systemctl restart douyin-chromium.service`）。
- 部署完成后建议在远端主机执行只读契约巡检，快速确认前端无 DOM/XHR 漂移：
  ```bash
  /opt/douyin-bot/bin/douyin-ctl.py canary --suite core
  ```
- 若部署后发现异常，可直接在远端主机利用 `--commit-remote` 留下的本地检查点一键回滚：
  ```bash
  git -C /opt/douyin-bot log -n 5 --oneline
  git -C /opt/douyin-bot reset --hard HEAD~1
  ```

---

## 5. 场景二：在常驻主机现场调通后反向回流到 GitHub

当你在远端主机现场调试、修复了某个网页 DOM 适配后，按以下步骤安全回流：

```bash
# 1. 先在远端主机本地 git 提交（确保只提交目标改动，不含临时备份）
ssh "$PI_SSH_TARGET" 'git -C /opt/douyin-bot status -s'

# 2. 在本地预览从树莓派 git HEAD 导出的差异（dry-run + 预扫 PII）
./scripts/sync-from-pi.sh

# 3. 应用到本地工作区，脚本会自动执行 scripts/pii-check.py 脱敏门禁
./scripts/sync-from-pi.sh --apply

# 4. 人工复核 git diff（确认无个人昵称/群名/真实 ID），跑单测并提交推送
git diff
python3 scripts/pii-check.py
git add -p
git commit -m "fix: <简述改动>"
git push origin main
```

---

## 6. 推送到 GitHub 的网络与隐私提示

- **若网络直连 GitHub 22/443 端口超时**，可通过本地 HTTP 代理走 SSH 443 端口：
  ```bash
  GIT_SSH_COMMAND='ssh -o BatchMode=yes -o ConnectTimeout=10 -o ProxyCommand="nc -X connect -x 127.0.0.1:<PROXY_PORT> %h %p"' \
    git push origin main
  ```
- **保护提交邮箱隐私**（可选）：若不希望在公开 commit metadata 暴露个人邮箱，可在仓库内单独配置 GitHub noreply 邮箱：
  ```bash
  git config user.email "<id>+<username>@users.noreply.github.com"
  ```

---

## 7. 每次 `git push` 前五步门禁

1. `python3 scripts/pii-check.py --staged` 输出 `PASS`（0 命中）。
2. `git status` 确认无 `.env`、`*.db`、`*.log`、`*.png`、`.sync.env.local`、`.pii-blocklist.local`。
3. `git diff --cached` 逐块核对无新增个人昵称、群名、真实作品链接或内网地址。
4. 全部单元测试通过（`python3 -m unittest discover -s tests -v`）。
5. 若改动影响运行时环境变量，同步更新 `config/send.env.example` 与 `README.md`。
