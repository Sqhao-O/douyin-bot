## 关联 Issue

- Fixes #

## 改动摘要

- **涉及分层**：`[ ] runtime` / `[ ] adapters/douyin` / `[ ] js` / `[ ] features` / `[ ] bin & scripts` / `[ ] docs & CI`
- **验收级别**：`[ ] offline-safe（纯离线闭环）` / `[ ] needs-live-canary（触碰 DOM 选择器、JS 探针或视口几何，合并前需维护者跑只读 canary 核验）`
- **核心改动说明**：
  - 

## 架构红线与本地五步门禁自检（必勾）

- [ ] **合规红线**：不含任何验证码绕过、私有签名（`a_bogus`/`X-Bogus`）逆向、多账号群控或削弱 `guards.py` 安全护栏的代码；
- [ ] **无痕纯 CDP 红线**：未引入 `websocket-client` 之外的运行时依赖，零 `Runtime.enable`、零 `window.__` 注入、`douyin_bot/` 内零 `eval_js(f"...")` 动态拼接，子进程调用零 `shell=True`；
- [ ] **纯 POSIX 与权限位**：兼容 Linux / macOS / Windows WSL2（未引入 Win32 硬适配），`bin/` 与 `scripts/` 下脚本均保持 `+x`（`100755`）；
- [ ] **本地五步门禁全部 PASS**：
  - [ ] `python3 scripts/arch-guard.py` -> `PASS`
  - [ ] `python3 scripts/pii-check.py` -> `PASS`（零真实 ID / 内网 IP / 个人昵称）
  - [ ] `python3 -m compileall -q -f bin douyin_bot scripts tests && bash -n bin/*.sh bin/xdg-open scripts/*.sh` -> `PASS`
  - [ ] `for f in douyin_bot/js/*.js; do node --check "$f"; done` -> `PASS`
  - [ ] `python3 -W error::ResourceWarning -m unittest discover -s tests` -> `OK`（零 `ResourceWarning`，且为新逻辑补充了离线单测或脱敏夹具）
