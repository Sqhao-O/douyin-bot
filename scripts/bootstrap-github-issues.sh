#!/usr/bin/env bash
# Idempotently bootstrap standard GitHub labels and the curated claimable seed issues
# parsed directly from `docs/SEED_ISSUES.md` using the GitHub CLI (`gh`).
#
# Defaults to DRY-RUN (zero network mutations, works offline).
# Pass `--apply` after authenticating `gh auth login` to create labels & issues.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
SEED_FILE="${REPO_ROOT}/docs/SEED_ISSUES.md"

APPLY=0
TARGET_REPO=""

usage() {
  cat <<'EOF'
Usage: scripts/bootstrap-github-issues.sh [options]

Options:
  --dry-run            Parse docs/SEED_ISSUES.md and preview labels & issues (default)
  --apply              Create missing labels and seed issues on GitHub via `gh`
  --repo <owner/repo>  Optional explicit GitHub repo target passed to `gh -R`
  -h, --help           Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) APPLY=0; shift ;;
    --apply) APPLY=1; shift ;;
    --repo) TARGET_REPO="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[bootstrap-issues] Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ ! -f "${SEED_FILE}" ]]; then
  echo "[bootstrap-issues] ERROR: Missing ${SEED_FILE}" >&2
  exit 1
fi

if [[ ${APPLY} -eq 1 ]] && ! command -v gh >/dev/null 2>&1; then
  echo "[bootstrap-issues] ERROR: GitHub CLI (gh) is required for --apply." >&2
  exit 1
fi

python3 - "${SEED_FILE}" "${APPLY}" "${TARGET_REPO}" <<'PY'
import json
import re
import subprocess
import sys
from pathlib import Path

seed_path = Path(sys.argv[1])
apply_mode = sys.argv[2] == "1"
target_repo = sys.argv[3].strip()

LABELS = [
    ("bug", "D73A4A", "Verified bug, race condition, or stability hazard"),
    ("enhancement", "A2EEEF", "Lightweight high-ROI UX or capability improvement"),
    ("good first issue", "7057FF", "Good for newcomers; offline-testable in 1-2 hours"),
    ("help-wanted", "008672", "Open for community claiming via /claim"),
    ("claimable", "0E8A16", "Triaged and eligible for /claim"),
    ("offline-safe", "2EA44F", "100% verifiable offline via unit tests and fixtures without live Douyin login"),
    ("needs-live-canary", "E99695", "Offline-developable via fixtures; maintainer runs read-only canary before merge"),
    ("status: claimed", "FBCA04", "Currently claimed by a community contributor"),
    ("contract-drift", "D93F0B", "Douyin Web DOM / React Fiber / XHR contract drift"),
    ("area: cli", "1D76DB", "CLI parser, subcommands, and UX"),
    ("area: runtime", "0052CC", "CDP core, SQLite ledger, POSIX locks, and safety guards"),
    ("area: adapter-js", "5319E7", "Douyin selectors, endpoints, arbitration, and JS probes"),
    ("area: read-media", "006B75", "Video/note/article reading, captions, storyboards, and audio"),
    ("area: agent-skill", "C2E0C6", "AI Agent skills, user forward-index context, and prompt-injection defense"),
    ("area: testing", "BFD4F2", "Offline fixtures, FakeCDPServer, and CI gates"),
]

text = seed_path.read_text(encoding="utf-8")
block_re = re.compile(r"<!--\s*ISSUE_START\s*-->(.*?)<!--\s*ISSUE_END\s*-->", re.S)
issues = []

for idx, match in enumerate(block_re.finditer(text), 1):
    block = match.group(1).strip()
    m_title = re.search(r"^TITLE:\s*(.+)$", block, re.M)
    m_labels = re.search(r"^LABELS:\s*(.+)$", block, re.M)
    m_body = re.search(r"^BODY:\s*\n(.*)$", block, re.M | re.S)
    if not (m_title and m_labels and m_body):
        raise SystemExit(f"[bootstrap-issues] Malformed ISSUE block #{idx} in {seed_path}")
    title = m_title.group(1).strip()
    labels = [lb.strip() for lb in m_labels.group(1).split(",") if lb.strip()]
    if "needs-live-canary" in labels:
        claim_footer = (
            "\n\n---\n"
            "> **认领与双级验收说明**：欢迎在本 Issue 下直接评论 `/claim` 自动认领（无需登录抖音真机即可基于离线夹具完成开发并跑通本地五步门禁提交 PR，在 PR 描述写明 `Fixes #<本单编号>`；因涉及前端 DOM/视口定位契约，合并前将由维护者执行一次只读 `douyin-ctl canary --suite all` 实机核验放行）。"
        )
    else:
        claim_footer = (
            "\n\n---\n"
            "> **认领方式**：欢迎在本 Issue 下直接评论 `/claim` 自动认领（无需拥有抖音真机，跑通本地五步离线门禁即可闭环验收提交 PR，并在 PR 描述写明 `Fixes #<本单编号>`）。"
        )
    body = m_body.group(1).strip() + claim_footer
    issues.append({"title": title, "labels": labels, "body": body})

if not issues:
    raise SystemExit(f"[bootstrap-issues] No seed issues parsed from {seed_path}")

print(f"[bootstrap-issues] Parsed {len(LABELS)} label definitions and {len(issues)} seed issues from {seed_path.name}.")

if not apply_mode:
    for i, it in enumerate(issues, 1):
        print(f"  {i:02d}. {it['title']}  [{', '.join(it['labels'])}]")
    print("[bootstrap-issues] DRY-RUN complete. Run with `--apply` (after `gh auth login`) to publish to GitHub.")
    raise SystemExit(0)

gh_base = ["gh"]
if target_repo:
    gh_base.extend(["-R", target_repo])

print("[bootstrap-issues] Syncing repository labels...")
for name, color, desc in LABELS:
    subprocess.run(
        [*gh_base, "label", "create", name, "--color", color, "--description", desc, "--force"],
        shell=False,
        check=True,
    )

existing_proc = subprocess.run(
    [*gh_base, "issue", "list", "--state", "all", "--limit", "200", "--json", "title,number"],
    shell=False,
    capture_output=True,
    text=True,
    check=True,
)
existing_titles = {row["title"].strip(): row["number"] for row in json.loads(existing_proc.stdout or "[]")}

created_count = 0
skipped_count = 0
for it in issues:
    if it["title"] in existing_titles:
        print(f"  [skip] Already exists (#{existing_titles[it['title']]}): {it['title']}")
        skipped_count += 1
        continue
    cmd = [*gh_base, "issue", "create", "--title", it["title"], "--body", it["body"]]
    for lb in it["labels"]:
        cmd.extend(["--label", lb])
    out = subprocess.run(cmd, shell=False, capture_output=True, text=True, check=True)
    print(f"  [created] {it['title']} -> {out.stdout.strip()}")
    created_count += 1

print(f"[bootstrap-issues] Done: created={created_count}, skipped_existing={skipped_count}.")
PY
