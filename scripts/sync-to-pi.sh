#!/usr/bin/env bash
# Safely deploy code from local douyin-bot repo to an always-on Linux runtime directory.
#
# Defaults to DRY-RUN (zero remote mutations). Pass --apply to write files.
# Never syncs secrets, cookies, state.db, venv, .git, or host-local playbooks.
#
# Optional local config file (gitignored): `.sync.env.local` in repo root:
#   PI_SSH_TARGET=<linux-user>@<tailscale-or-lan-ip>
#   PI_APP_DIR=/opt/douyin-bot
#   PI_SSH_KEY=~/.ssh/id_ed25519

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ -f "${REPO_ROOT}/.sync.env.local" ]]; then
  # shellcheck disable=SC1091
  source "${REPO_ROOT}/.sync.env.local"
fi

PI_SSH_TARGET="${PI_SSH_TARGET:-}"
PI_APP_DIR="${PI_APP_DIR:-/opt/douyin-bot}"
PI_SSH_KEY="${PI_SSH_KEY:-}"
PI_ENV_FILE="${PI_ENV_FILE:-}"
PI_STATE_DIR="${PI_STATE_DIR:-}"

APPLY=0
WITH_CONFIG=0
SKIP_ENV_CHECK=0
RUN_TESTS=1
COMMIT_REMOTE=0

usage() {
  cat <<'EOF'
Usage: scripts/sync-to-pi.sh [options]

Options:
  --host <user@host>   SSH target (or set PI_SSH_TARGET in .sync.env.local / env)
  --dir <remote_dir>   Remote app directory (default: /opt/douyin-bot)
  --key <path>         SSH identity file (or set PI_SSH_KEY)
  --dry-run            Preview rsync diff without modifying Pi (default)
  --apply              Actually push files to Pi and run remote verification
  --with-config        Also sync live config/chromium-flags.txt (skipped by default; linux/rpi5 templates always sync)
  --skip-env-check     Allow --apply even if DOUYIN_BOT_SELF_NICKNAME / DOUYIN_SELF_NICKNAME is missing
  --no-test            Skip remote py_compile + unittest after --apply
  --commit-remote      After --apply & tests pass, create a local checkpoint commit in Pi's git repo
  -h, --help           Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) PI_SSH_TARGET="$2"; shift 2 ;;
    --dir) PI_APP_DIR="$2"; shift 2 ;;
    --key) PI_SSH_KEY="$2"; shift 2 ;;
    --dry-run) APPLY=0; shift ;;
    --apply) APPLY=1; shift ;;
    --with-config) WITH_CONFIG=1; shift ;;
    --skip-env-check) SKIP_ENV_CHECK=1; shift ;;
    --no-test) RUN_TESTS=0; shift ;;
    --commit-remote) COMMIT_REMOTE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[sync-to-pi] Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "${PI_SSH_TARGET}" ]]; then
  echo "[sync-to-pi] ERROR: Missing target host. Pass --host user@host or set PI_SSH_TARGET in .sync.env.local" >&2
  exit 2
fi

# Expand leading ~ in PI_SSH_KEY if provided
if [[ -n "${PI_SSH_KEY}" ]]; then
  PI_SSH_KEY="${PI_SSH_KEY/#\~/$HOME}"
fi

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=8)
if [[ -n "${PI_SSH_KEY}" ]]; then
  SSH_OPTS+=(-i "${PI_SSH_KEY}")
fi

run_ssh() {
  ssh "${SSH_OPTS[@]}" "${PI_SSH_TARGET}" "$@"
}

RSYNC_SSH_CMD="ssh"
for opt in "${SSH_OPTS[@]}"; do
  printf -v qopt '%q' "$opt"
  RSYNC_SSH_CMD+=" ${qopt}"
done

echo "[sync-to-pi] Repo:   ${REPO_ROOT}"
echo "[sync-to-pi] Target: ${PI_SSH_TARGET}:${PI_APP_DIR}"
echo "[sync-to-pi] Mode:   $([[ ${APPLY} -eq 1 ]] && echo 'APPLY (will update remote files)' || echo 'DRY-RUN (read-only preview)')"

# 1. Preflight: SSH connectivity & remote directory
if ! run_ssh "test -d '${PI_APP_DIR}' && test -d '${PI_APP_DIR}/bin'"; then
  echo "[sync-to-pi] ERROR: Cannot reach ${PI_SSH_TARGET} or missing ${PI_APP_DIR}/bin" >&2
  exit 1
fi

# 2. Preflight: Probe remote send.env (prefer ~/.local/share/douyin-bot/send.env, fallback /var/lib/seestars/send.env)
#    and verify DOUYIN_BOT_SELF_NICKNAME or legacy DOUYIN_SELF_NICKNAME is configured (never prints values!).
ENV_PROBE="$(run_ssh "
  env_file='${PI_ENV_FILE}'
  if [ -z \"\${env_file}\" ]; then
    if [ -f \"\${HOME}/.local/share/douyin-bot/send.env\" ]; then
      env_file=\"\${HOME}/.local/share/douyin-bot/send.env\"
    elif [ -f '/var/lib/seestars/send.env' ]; then
      env_file='/var/lib/seestars/send.env'
    else
      env_file=\"\${HOME}/.local/share/douyin-bot/send.env\"
    fi
  fi
  if [ ! -f \"\${env_file}\" ]; then
    echo \"MISSING_FILE|\${env_file}\"
  elif grep -qE '^(DOUYIN_BOT_SELF_NICKNAME|DOUYIN_SELF_NICKNAME)=[^[:space:]#]+' \"\${env_file}\"; then
    echo \"OK|\${env_file}\"
  else
    echo \"MISSING_NICKNAME|\${env_file}\"
  fi
")"

ENV_STATUS="${ENV_PROBE%%|*}"
RESOLVED_ENV_FILE="${ENV_PROBE#*|}"

case "${ENV_STATUS}" in
  OK)
    echo "[sync-to-pi] Preflight send.env: OK (${RESOLVED_ENV_FILE})"
    ;;
  MISSING_FILE|MISSING_NICKNAME)
    echo "[sync-to-pi] WARN: Remote ${RESOLVED_ENV_FILE} is ${ENV_STATUS}." >&2
    echo "             douyin-bot reads DOUYIN_BOT_SELF_NICKNAME (or legacy DOUYIN_SELF_NICKNAME) from send.env." >&2
    echo "             Fix on Pi: echo 'DOUYIN_BOT_SELF_NICKNAME=<your_nickname>' >> ${RESOLVED_ENV_FILE} && chmod 600 ${RESOLVED_ENV_FILE}" >&2
    if [[ ${APPLY} -eq 1 && ${SKIP_ENV_CHECK} -eq 0 ]]; then
      echo "[sync-to-pi] ABORTED: Configure DOUYIN_BOT_SELF_NICKNAME on Pi first, or pass --skip-env-check." >&2
      exit 3
    fi
    ;;
esac

# 3. Preflight: Check if remote Pi git repo has uncommitted local edits (informational)
REMOTE_DIRTY="$(run_ssh "if [ -d '${PI_APP_DIR}/.git' ]; then git -C '${PI_APP_DIR}' status --porcelain; fi")"
if [[ -n "${REMOTE_DIRTY}" ]]; then
  echo "[sync-to-pi] WARN: Remote ${PI_APP_DIR} has uncommitted changes (consider running sync-from-pi.sh first):" >&2
  echo "${REMOTE_DIRTY}" | sed 's/^/             /' >&2
fi

# 4. Preflight: Warn if either new or legacy patrol.lock appears busy right now
BUSY_LOCK="$(run_ssh "
  if command -v flock >/dev/null 2>&1; then
    for lf in '${PI_STATE_DIR:+${PI_STATE_DIR}/patrol.lock}' \"\${DOUYIN_BOT_STATE_DIR:-\${HOME}/.local/share/douyin-bot}/patrol.lock\" '/var/lib/seestars/patrol.lock'; do
      [ -n \"\${lf}\" ] || continue
      if [ -f \"\${lf}\" ] && ! flock -n \"\${lf}\" true 2>/dev/null; then
        echo \"\${lf}\"
        break
      fi
    done
  fi
")"
if [[ -n "${BUSY_LOCK}" ]]; then
  echo "[sync-to-pi] WARN: Remote ${BUSY_LOCK} is currently held by a running command." >&2
fi

RSYNC_COMMON=(
  -avz
  --itemize-changes
  -e "${RSYNC_SSH_CMD}"
  --exclude "__pycache__/"
  --exclude "*.py[cod]"
  --exclude "*.bak"
  --exclude "*.bak.*"
  --exclude "*.env"
  --exclude "*.local"
  --exclude "*.local.*"
  --exclude "*.db"
  --exclude "*.db-*"
  --exclude "*.lock"
  --exclude "*.lock.meta"
  --exclude "*.log"
  --exclude ".git/"
  --exclude "venv/"
  --exclude "README-douyin-ctl.md"
)

if [[ ${APPLY} -eq 0 ]]; then
  RSYNC_COMMON+=(--dry-run)
fi

if [[ ${APPLY} -eq 1 ]]; then
  run_ssh "mkdir -p '${PI_APP_DIR}/douyin_bot' '${PI_APP_DIR}/bin' '${PI_APP_DIR}/tests' '${PI_APP_DIR}/scripts' '${PI_APP_DIR}/config' '${PI_APP_DIR}/docs'"
fi

echo
echo "=== Syncing douyin_bot/ ==="
rsync "${RSYNC_COMMON[@]}" "${REPO_ROOT}/douyin_bot/" "${PI_SSH_TARGET}:${PI_APP_DIR}/douyin_bot/"

echo
echo "=== Syncing bin/ ==="
rsync "${RSYNC_COMMON[@]}" "${REPO_ROOT}/bin/" "${PI_SSH_TARGET}:${PI_APP_DIR}/bin/"

echo
echo "=== Syncing tests/ ==="
rsync "${RSYNC_COMMON[@]}" "${REPO_ROOT}/tests/" "${PI_SSH_TARGET}:${PI_APP_DIR}/tests/"

echo
echo "=== Syncing scripts/ ==="
rsync "${RSYNC_COMMON[@]}" --exclude "*.local*" "${REPO_ROOT}/scripts/" "${PI_SSH_TARGET}:${PI_APP_DIR}/scripts/"

echo
echo "=== Syncing pyproject.toml, requirements.txt, AI skill docs & config templates ==="
rsync "${RSYNC_COMMON[@]}" "${REPO_ROOT}/pyproject.toml" "${PI_SSH_TARGET}:${PI_APP_DIR}/pyproject.toml"
rsync "${RSYNC_COMMON[@]}" "${REPO_ROOT}/requirements.txt" "${PI_SSH_TARGET}:${PI_APP_DIR}/requirements.txt"
if [[ -f "${REPO_ROOT}/SKILL.md" ]]; then
  rsync "${RSYNC_COMMON[@]}" "${REPO_ROOT}/SKILL.md" "${PI_SSH_TARGET}:${PI_APP_DIR}/SKILL.md"
fi
if [[ -f "${REPO_ROOT}/docs/MUSE_SKILL.md" ]]; then
  rsync "${RSYNC_COMMON[@]}" --include="MUSE_SKILL.md" --exclude="*" "${REPO_ROOT}/docs/" "${PI_SSH_TARGET}:${PI_APP_DIR}/docs/"
fi
rsync "${RSYNC_COMMON[@]}" "${REPO_ROOT}/config/send.env.example" "${PI_SSH_TARGET}:${PI_APP_DIR}/config/send.env.example"
for tpl in chromium-flags.linux.txt chromium-flags.rpi5.txt; do
  if [[ -f "${REPO_ROOT}/config/${tpl}" ]]; then
    rsync "${RSYNC_COMMON[@]}" "${REPO_ROOT}/config/${tpl}" "${PI_SSH_TARGET}:${PI_APP_DIR}/config/${tpl}"
  fi
done

if [[ ${WITH_CONFIG} -eq 1 ]]; then
  echo
  echo "=== Syncing live config/chromium-flags.txt (--with-config enabled) ==="
  if [[ -f "${REPO_ROOT}/config/chromium-flags.txt" ]]; then
    rsync "${RSYNC_COMMON[@]}" "${REPO_ROOT}/config/chromium-flags.txt" "${PI_SSH_TARGET}:${PI_APP_DIR}/config/chromium-flags.txt"
  fi
else
  echo
  echo "=== Skipping live config/chromium-flags.txt (pass --with-config to overwrite Pi flags) ==="
fi

if [[ ${APPLY} -eq 0 ]]; then
  echo
  echo "[sync-to-pi] DRY-RUN complete. No files were changed on Pi."
  echo "[sync-to-pi] Re-run with --apply to deploy."
  exit 0
fi

# 5. Post-apply verification on Pi (py_compile bin/, douyin_bot/**, scripts/ + unittest)
if [[ ${RUN_TESTS} -eq 1 ]]; then
  echo
  echo "=== Remote verification: py_compile + unittest ==="
  run_ssh "
    set -euo pipefail
    PY='${PI_APP_DIR}/venv/bin/python'
    [ -x \"\${PY}\" ] || PY='python3'
    PY_FILES=()
    while IFS= read -r -d '' f; do
      PY_FILES+=(\"\$f\")
    done < <(find '${PI_APP_DIR}/bin' '${PI_APP_DIR}/douyin_bot' -type f -name '*.py' -print0)
    if [ -d '${PI_APP_DIR}/scripts' ]; then
      while IFS= read -r -d '' f; do
        PY_FILES+=(\"\$f\")
      done < <(find '${PI_APP_DIR}/scripts' -type f -name '*.py' -print0)
    fi
    \"\${PY}\" -m py_compile \"\${PY_FILES[@]}\"
    \"\${PY}\" -W error::ResourceWarning -m unittest discover -s '${PI_APP_DIR}/tests' -v
  "
fi

# 6. Optional checkpoint commit in Pi's local git repo for easy rollback
if [[ ${COMMIT_REMOTE} -eq 1 ]]; then
  LOCAL_SHA="$(git -C "${REPO_ROOT}" rev-parse --short HEAD 2>/dev/null || echo 'unknown')"
  echo
  echo "=== Creating remote local git checkpoint commit (source ${LOCAL_SHA}) ==="
  run_ssh "
    set -euo pipefail
    if [ -d '${PI_APP_DIR}/.git' ]; then
      ADD_LIST=(douyin_bot bin tests scripts pyproject.toml requirements.txt)
      for docf in SKILL.md docs/MUSE_SKILL.md; do
        [ -f '${PI_APP_DIR}/'\"\${docf}\" ] && ADD_LIST+=(\"\${docf}\")
      done
      for cfg in config/send.env.example config/chromium-flags.linux.txt config/chromium-flags.rpi5.txt; do
        [ -f '${PI_APP_DIR}/'\"\${cfg}\" ] && ADD_LIST+=(\"\${cfg}\")
      done
      if [ '${WITH_CONFIG}' -eq 1 ] && [ -f '${PI_APP_DIR}/config/chromium-flags.txt' ]; then
        ADD_LIST+=(config/chromium-flags.txt)
      fi
      git -C '${PI_APP_DIR}' add \"\${ADD_LIST[@]}\"
      if ! git -C '${PI_APP_DIR}' diff --cached --quiet; then
        git -C '${PI_APP_DIR}' commit -m 'sync: deploy from douyin-bot @ ${LOCAL_SHA}'
      else
        echo 'Remote git repo already up to date.'
      fi
    fi
  "
fi

echo
echo "[sync-to-pi] Deploy complete."
