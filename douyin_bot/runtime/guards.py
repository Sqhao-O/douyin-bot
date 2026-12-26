#!/usr/bin/env python3
"""
douyin_bot.runtime.guards — Write safety guards:
  - Sensitive content filter (built-in patterns + DOUYIN_BOT_EXTRA_SENSITIVE_REGEX)
  - Account fingerprint lock (SHA-256 hash + masked preview, never stores raw UID)
  - Exponential rate-limit backoff cooldown (15m / 1h / 6h)
  - Emergency write fuse buckets (6 buckets, sliding windows, 7-day auto-prune)
  - Chat whitelist (`allowed_chats`) & `send_log` helpers
"""
from __future__ import annotations

import hashlib
import math
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from . import config, db
from .io_contract import EXIT_BLOCKED_GATE, EXIT_OK, sanitize_surrogates

SENSITIVE_PATTERNS: List[str] = [
    r"\b100\.\d{1,3}\.\d{1,3}\.\d{1,3}\b",
    r"\b(?:172\.(?:1[6-9]|2\d|3[0-1]))\.\d{1,3}\.\d{1,3}\b",
    r"\b(?:192\.168|10\.\d{1,3})\.\d{1,3}\.\d{1,3}\b",
    r"ssh-(?:ed25519|rsa)|BEGIN [A-Z ]*PRIVATE KEY",
    r"/Users/|/home/[a-zA-Z0-9._-]+|/var/lib/|/opt/seestars|/etc/",
    r"tskey-|ghp_|sk-[A-Za-z0-9]{16,}|AIza[0-9A-Za-z_-]{20,}",
    r"\b(?:password|passwd)\s*[:=：]\s*\S+|密码\s*[:=：]\s*\S+|验证码\s*[:：]?\s*\d{4,6}",
]

COOLDOWN_BACKOFF_SECONDS: Tuple[int, ...] = (900, 3600, 21600)
WRITE_FUSE_RETENTION_SECONDS: int = 7 * 86400
ACCOUNT_COOKIE_NAMES: Tuple[str, ...] = ("uid_tt", "uid_tt_ss", "passport_uid")

WRITE_FUSE_BUCKETS: Dict[str, Dict[str, Any]] = {
    "like": {
        "env_var": "DOUYIN_BOT_FUSE_LIKE_24H",
        "legacy_env_var": "SEESTARS_FUSE_LIKE_24H",
        "default_limit": 80,
        "window_sec": 86400,
        "window_label": "24h",
        "actions": ("like", "comment_like"),
    },
    "favorite": {
        "env_var": "DOUYIN_BOT_FUSE_FAVORITE_24H",
        "legacy_env_var": "SEESTARS_FUSE_FAVORITE_24H",
        "default_limit": 40,
        "window_sec": 86400,
        "window_label": "24h",
        "actions": ("favorite",),
    },
    "comment": {
        "env_var": "DOUYIN_BOT_FUSE_COMMENT_24H",
        "legacy_env_var": "SEESTARS_FUSE_COMMENT_24H",
        "default_limit": 20,
        "window_sec": 86400,
        "window_label": "24h",
        "actions": ("comment", "comment_reply"),
    },
    "follow": {
        "env_var": "DOUYIN_BOT_FUSE_FOLLOW_24H",
        "legacy_env_var": "SEESTARS_FUSE_FOLLOW_24H",
        "default_limit": 15,
        "window_sec": 86400,
        "window_label": "24h",
        "actions": ("follow", "unfollow"),
    },
    "share": {
        "env_var": "DOUYIN_BOT_FUSE_SHARE_24H",
        "legacy_env_var": "SEESTARS_FUSE_SHARE_24H",
        "default_limit": 30,
        "window_sec": 86400,
        "window_label": "24h",
        "actions": ("share", "share_to_friend"),
    },
    "chat": {
        "env_var": "DOUYIN_BOT_FUSE_CHAT_1H",
        "legacy_env_var": "SEESTARS_FUSE_CHAT_1H",
        "default_limit": 60,
        "window_sec": 3600,
        "window_label": "1h",
        "actions": (
            "chat",
            "chat_send",
            "chat_send_raw",
            "chat_send_file",
            "chat_send_emoji",
            "chat_send_voice",
            "chat_react",
            "chat_recall",
            "share_note",
        ),
    },
}

WRITE_FUSE_ACTION_TO_BUCKET: Dict[str, str] = {}
for _bname, _bspec in WRITE_FUSE_BUCKETS.items():
    WRITE_FUSE_ACTION_TO_BUCKET[_bname] = _bname
    for _act in _bspec["actions"]:
        WRITE_FUSE_ACTION_TO_BUCKET[_act] = _bname

_PROBE_ACCOUNT_JS = """(() => {
    const pickStr = (v) => {
        if (v === null || v === undefined) return '';
        const s = String(v).trim();
        return (s && s !== '0' && s !== 'undefined' && s !== 'null') ? s : '';
    };
    try {
        const raw = window.localStorage ? localStorage.getItem('user_info') : '';
        if (raw) {
            const obj = JSON.parse(raw);
            const id = pickStr(obj && (obj.uid || obj.sec_uid || obj.secUid || obj.user_id));
            if (id) return {account_id: id, source: 'localStorage:user_info'};
        }
    } catch (_) {}
    try {
        const el = document.querySelector('script#RENDER_DATA');
        if (el && el.textContent) {
            const rd = JSON.parse(decodeURIComponent(el.textContent));
            const app = rd && rd.app;
            const isLogin = app && app.user ? app.user.isLogin : true;
            const odinUid = pickStr(app && app.odin && app.odin.user_id);
            const userUid = pickStr(app && app.user && app.user.info && (app.user.info.uid || app.user.info.secUid));
            if (isLogin && (odinUid || userUid)) {
                return {account_id: odinUid || userUid, source: 'script:RENDER_DATA'};
            }
        }
    } catch (_) {}
    try {
        const cur = window.userInfoStore && window.userInfoStore.curLoginUserInfo;
        const id = pickStr(cur && (cur.uid || cur.secUid || cur.sec_uid || cur.user_id));
        if (id) return {account_id: id, source: 'window:userInfoStore'};
    } catch (_) {}
    return {account_id: null, source: ''};
})()"""


def _format_utc_iso(epoch_ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(epoch_ts)))


def _format_sqlite_utc(epoch_ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(float(epoch_ts)))


# ---------------------------------------------------------------------------
# Sensitive Text Filter
# ---------------------------------------------------------------------------

def check_sensitive_text(
    text: str,
    send_env_file: Optional[Union[Path, str]] = None,
) -> Optional[str]:
    """
    Check whether text matches built-in SENSITIVE_PATTERNS or optional
    DOUYIN_BOT_EXTRA_SENSITIVE_REGEX (legacy SEESTARS_EXTRA_SENSITIVE_REGEX).
    Returns None when safe, or 'sensitive_content_matched' when blocked.
    """
    if not text:
        return None
    for pat in SENSITIVE_PATTERNS:
        if re.search(pat, text, re.IGNORECASE):
            return "sensitive_content_matched"

    extra_candidates: List[str] = []
    env_extra = config._read_env(
        "DOUYIN_BOT_EXTRA_SENSITIVE_REGEX",
        legacy="SEESTARS_EXTRA_SENSITIVE_REGEX",
        default="",
    )
    if env_extra:
        extra_candidates.append(env_extra)
    file_env = config.load_send_env(send_env_file)
    for key in ("DOUYIN_BOT_EXTRA_SENSITIVE_REGEX", "SEESTARS_EXTRA_SENSITIVE_REGEX"):
        val = (file_env.get(key) or "").strip()
        if val and val not in extra_candidates:
            extra_candidates.append(val)

    for extra_pat in extra_candidates:
        try:
            if re.search(extra_pat, text, re.IGNORECASE):
                return "sensitive_content_matched"
        except re.error:
            if re.search(re.escape(extra_pat), text, re.IGNORECASE):
                return "sensitive_content_matched"
    return None


# ---------------------------------------------------------------------------
# Chat Whitelist & Send Log Helpers
# ---------------------------------------------------------------------------

def is_chat_allowed(
    chat_name: str,
    db_path: Optional[Union[Path, str]] = None,
) -> bool:
    return bool(check_recipient_whitelist(chat_name, db_path=db_path).get("allowed"))


def list_allowed_chats(db_path: Optional[Union[Path, str]] = None) -> List[str]:
    resolved = db._resolve_db_path(db_path)
    if not resolved.exists():
        return []
    try:
        with db.open_db(resolved, ensure_schema=False) as con:
            rows = con.execute("SELECT chat_name FROM allowed_chats ORDER BY chat_name ASC").fetchall()
            return [str(r["chat_name"]) for r in rows]
    except Exception:
        return []


def allow_chat(
    chat_name: str,
    note: str = "added",
    db_path: Optional[Union[Path, str]] = None,
) -> None:
    from . import user_index

    resolved = db._resolve_db_path(db_path)
    with db.open_db(resolved, ensure_schema=True) as con:
        con.execute(
            "INSERT OR IGNORE INTO allowed_chats(chat_name, note) VALUES(?, ?)",
            (chat_name, note),
        )
    user_index.promote_whitelisted_user(chat_name, db_path=resolved)


def record_send_log(
    chat_name: str,
    db_path: Optional[Union[Path, str]] = None,
) -> None:
    resolved = db._resolve_db_path(db_path)
    with db.open_db(resolved, ensure_schema=True) as con:
        con.execute("INSERT INTO send_log(chat_name) VALUES(?)", (chat_name,))


def seconds_since_last_send(db_path: Optional[Union[Path, str]] = None) -> Optional[int]:
    resolved = db._resolve_db_path(db_path)
    if not resolved.exists():
        return None
    try:
        with db.open_db(resolved, ensure_schema=False) as con:
            row = con.execute(
                "SELECT CAST((julianday('now') - julianday(MAX(sent_at))) * 86400 AS INT) AS s FROM send_log"
            ).fetchone()
            return int(row["s"]) if (row and row["s"] is not None) else None
    except Exception:
        return None


def count_sends_last_hour(db_path: Optional[Union[Path, str]] = None) -> int:
    resolved = db._resolve_db_path(db_path)
    if not resolved.exists():
        return 0
    try:
        with db.open_db(resolved, ensure_schema=False) as con:
            row = con.execute(
                "SELECT COUNT(*) AS c FROM send_log WHERE sent_at >= datetime('now', '-1 hour')"
            ).fetchone()
            return int(row["c"]) if row else 0
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# Account Fingerprint Lock
# ---------------------------------------------------------------------------

def compute_account_fingerprint(account_id: str) -> str:
    raw = str(account_id or "").strip()
    if not raw:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def mask_account_id(account_id: str) -> str:
    raw = str(account_id or "").strip()
    if not raw:
        return ""
    if len(raw) <= 4:
        return "*" * len(raw)
    if len(raw) <= 8:
        return f"{raw[:2]}***{raw[-2:]}"
    return f"{raw[:4]}***{raw[-4:]}"


def bind_account_fingerprint(
    account_id: str,
    db_path: Optional[Union[Path, str]] = None,
    source: str = "",
) -> Dict[str, Any]:
    raw = str(account_id or "").strip()
    if not raw:
        raise ValueError("empty_account_id")
    fp = compute_account_fingerprint(raw)
    masked = mask_account_id(raw)
    bound_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    clean_source = str(source or "").strip()[:64]
    resolved = db._resolve_db_path(db_path)
    with db.open_db(resolved, ensure_schema=True) as con:
        for k, v in (
            ("account_fingerprint", fp),
            ("account_fingerprint_masked", masked),
            ("account_fingerprint_source", clean_source),
            ("account_fingerprint_bound_at", bound_at),
        ):
            con.execute(
                "INSERT INTO patrol_state(key, value, updated_at) VALUES(?, ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
                (k, v),
            )
        con.execute(
            "INSERT INTO events(level, action, detail) VALUES('INFO', 'account_fingerprint_bound', ?)",
            (f"fp={fp[:12]} masked={masked} source={clean_source}"[:500],),
        )
    return {
        "ok": True,
        "bound": True,
        "fingerprint": fp,
        "fingerprint_short": fp[:12],
        "masked_account": masked,
        "source": clean_source or None,
        "bound_at": bound_at,
    }


def get_bound_account_fingerprint(db_path: Optional[Union[Path, str]] = None) -> Dict[str, Any]:
    resolved = db._resolve_db_path(db_path)
    empty = {
        "bound": False,
        "fingerprint": None,
        "fingerprint_short": None,
        "masked_account": None,
        "source": None,
        "bound_at": None,
    }
    if not resolved.exists():
        return empty
    try:
        with db.open_db(resolved, ensure_schema=False) as con:
            rows = con.execute(
                "SELECT key, value FROM patrol_state WHERE key IN ("
                "'account_fingerprint', 'account_fingerprint_masked', "
                "'account_fingerprint_source', 'account_fingerprint_bound_at')"
            ).fetchall()
            data = {str(r["key"]): str(r["value"] or "") for r in rows}
    except Exception:
        data = {}
    fp = data.get("account_fingerprint", "").strip()
    if not fp:
        return empty
    return {
        "bound": True,
        "fingerprint": fp,
        "fingerprint_short": fp[:12],
        "masked_account": data.get("account_fingerprint_masked", "").strip() or None,
        "source": data.get("account_fingerprint_source", "").strip() or None,
        "bound_at": data.get("account_fingerprint_bound_at", "").strip() or None,
    }


def reset_account_fingerprint(db_path: Optional[Union[Path, str]] = None) -> Dict[str, Any]:
    prev = get_bound_account_fingerprint(db_path=db_path)
    resolved = db._resolve_db_path(db_path)
    if resolved.exists():
        with db.open_db(resolved, ensure_schema=True) as con:
            con.execute(
                "DELETE FROM patrol_state WHERE key IN ("
                "'account_fingerprint', 'account_fingerprint_masked', "
                "'account_fingerprint_source', 'account_fingerprint_bound_at')"
            )
            con.execute(
                "INSERT INTO events(level, action, detail) VALUES('INFO', 'account_fingerprint_reset', ?)",
                (f"prev={prev.get('fingerprint_short') or 'none'}",),
            )
    return {
        "ok": True,
        "bound": False,
        "reset": True,
        "previous_fingerprint_short": prev.get("fingerprint_short"),
    }


def verify_account_fingerprint(
    current_account_id: Optional[str],
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    bound_info = get_bound_account_fingerprint(db_path=db_path)
    if not bound_info["bound"]:
        return {
            "ok": True,
            "bound": False,
            "matched": None,
            "error": None,
            "bound_fingerprint_short": None,
            "masked_account": None,
        }
    raw = str(current_account_id or "").strip()
    if not raw:
        return {
            "ok": False,
            "bound": True,
            "matched": False,
            "error": "account_mismatch",
            "reason": "current_account_unreadable",
            "bound_fingerprint_short": bound_info["fingerprint_short"],
            "current_fingerprint_short": None,
            "masked_account": bound_info["masked_account"],
        }
    cur_fp = compute_account_fingerprint(raw)
    if cur_fp == bound_info["fingerprint"]:
        return {
            "ok": True,
            "bound": True,
            "matched": True,
            "error": None,
            "bound_fingerprint_short": bound_info["fingerprint_short"],
            "current_fingerprint_short": cur_fp[:12],
            "masked_account": bound_info["masked_account"],
        }
    return {
        "ok": False,
        "bound": True,
        "matched": False,
        "error": "account_mismatch",
        "reason": "fingerprint_mismatch",
        "bound_fingerprint_short": bound_info["fingerprint_short"],
        "current_fingerprint_short": cur_fp[:12],
        "masked_account": bound_info["masked_account"],
        "current_masked_account": mask_account_id(raw),
    }


def probe_current_account_detail(cdp: Any) -> Dict[str, Any]:
    """Read-only probe of current logged-in Douyin account identifier without ever navigating."""
    if cdp is None:
        return {"account_id": None, "source": ""}

    # 1. Primary: HttpOnly cookies via CDP Network.getCookies
    try:
        call_fn = getattr(cdp, "call", None)
        if callable(call_fn):
            cookies_res = call_fn(
                "Network.getCookies",
                {"urls": ["https://www.douyin.com"]},
                timeout=5.0,
            )
            cookies = (cookies_res or {}).get("cookies") if isinstance(cookies_res, dict) else None
            if isinstance(cookies, list):
                by_name: Dict[str, str] = {}
                for c in cookies:
                    if not isinstance(c, dict):
                        continue
                    cname = str(c.get("name") or "").strip()
                    cval = str(c.get("value") or "").strip()
                    if cname and cval and cval != "0" and cname not in by_name:
                        by_name[cname] = cval
                for key in ACCOUNT_COOKIE_NAMES:
                    if key in by_name:
                        return {"account_id": by_name[key], "source": f"cookie:{key}"}
    except Exception:
        pass

    # 2. Safe non-navigating JS fallback
    try:
        eval_fn = getattr(cdp, "eval_js", None)
        if callable(eval_fn):
            js_res = eval_fn(_PROBE_ACCOUNT_JS, timeout=4.0)
            if isinstance(js_res, dict) and isinstance(js_res.get("account_id"), str) and js_res["account_id"].strip():
                return {
                    "account_id": js_res["account_id"].strip(),
                    "source": str(js_res.get("source") or "js"),
                }
    except Exception:
        pass

    # 3. Packaged fiber_reader.js loginAccount fallback
    try:
        call_file_fn = getattr(cdp, "call_js_file", None)
        if callable(call_file_fn):
            fres = call_file_fn("fiber_reader.js", {"kind": "loginAccount"})
            if isinstance(fres, dict) and fres.get("found") is True and isinstance(fres.get("data"), dict):
                fid = fres["data"].get("account_id")
                if isinstance(fid, str) and fid.strip():
                    return {
                        "account_id": fid.strip(),
                        "source": str(fres["data"].get("source") or "react_fiber:root"),
                    }
    except Exception:
        pass

    return {"account_id": None, "source": ""}


def probe_current_account_id(cdp: Any) -> Optional[str]:
    return probe_current_account_detail(cdp).get("account_id")


# ---------------------------------------------------------------------------
# Rate-Limit Exponential Cooldown
# ---------------------------------------------------------------------------

def record_rate_limit_cooldown(
    reason: str,
    db_path: Optional[Union[Path, str]] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Record rate-limit cooldown in patrol_state: streak 1->15m, 2->1h, 3+->6h."""
    now_ts = float(time.time() if now is None else now)
    clean_reason = str(sanitize_surrogates(reason or "rate_limited")).strip()[:200] or "rate_limited"
    resolved = db._resolve_db_path(db_path)

    with db.open_db(resolved, ensure_schema=True) as con:
        row = con.execute("SELECT value FROM patrol_state WHERE key='cooldown_streak'").fetchone()
        try:
            prev_streak = max(0, int(str(row["value"] or "0").strip())) if row else 0
        except (ValueError, TypeError):
            prev_streak = 0

        new_streak = prev_streak + 1
        idx = min(new_streak - 1, len(COOLDOWN_BACKOFF_SECONDS) - 1)
        duration_sec = int(COOLDOWN_BACKOFF_SECONDS[idx])
        until_epoch = round(now_ts + duration_sec, 3)

        for k, v in (
            ("cooldown_until_epoch", f"{until_epoch:.3f}"),
            ("cooldown_streak", str(new_streak)),
            ("cooldown_reason", clean_reason),
        ):
            con.execute(
                "INSERT INTO patrol_state(key, value, updated_at) VALUES(?, ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
                (k, v),
            )
        con.execute(
            "INSERT INTO events(level, action, detail) VALUES('WARN', 'rate_limit_cooldown', ?)",
            (f"streak={new_streak} duration={duration_sec}s reason={clean_reason}"[:500],),
        )

    return {
        "active": True,
        "cooldown_until_epoch": until_epoch,
        "cooldown_duration_sec": duration_sec,
        "cooldown_remaining_sec": duration_sec,
        "retry_after": _format_utc_iso(until_epoch),
        "streak": new_streak,
        "reason": clean_reason,
    }


def check_write_cooldown(
    db_path: Optional[Union[Path, str]] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Read-only check of whether a rate-limit cooldown window is currently active."""
    now_ts = float(time.time() if now is None else now)
    resolved = db._resolve_db_path(db_path)
    if not resolved.exists():
        return {
            "active": False,
            "cooldown_until_epoch": 0.0,
            "cooldown_remaining_sec": 0,
            "retry_after": None,
            "streak": 0,
            "reason": "",
        }
    try:
        with db.open_db(resolved, ensure_schema=False) as con:
            rows = con.execute(
                "SELECT key, value FROM patrol_state WHERE key IN ("
                "'cooldown_until_epoch', 'cooldown_streak', 'cooldown_reason')"
            ).fetchall()
            data = {str(r["key"]): str(r["value"] or "") for r in rows}
    except Exception:
        data = {}

    try:
        until_epoch = float(data.get("cooldown_until_epoch") or 0.0)
    except (ValueError, TypeError):
        until_epoch = 0.0
    try:
        streak = max(0, int(data.get("cooldown_streak") or 0))
    except (ValueError, TypeError):
        streak = 0
    reason = data.get("cooldown_reason", "").strip()

    rem = max(0.0, until_epoch - now_ts)
    active = rem > 0.0
    rem_sec = int(math.ceil(rem)) if active else 0
    return {
        "active": active,
        "cooldown_until_epoch": until_epoch if active else 0.0,
        "cooldown_remaining_sec": rem_sec,
        "retry_after": _format_utc_iso(until_epoch) if active else None,
        "streak": streak,
        "reason": reason if (active or streak > 0) else "",
    }


def clear_rate_limit_cooldown(db_path: Optional[Union[Path, str]] = None) -> Dict[str, Any]:
    resolved = db._resolve_db_path(db_path)
    with db.open_db(resolved, ensure_schema=True) as con:
        for k, v in (
            ("cooldown_until_epoch", "0"),
            ("cooldown_streak", "0"),
            ("cooldown_reason", ""),
        ):
            con.execute(
                "INSERT INTO patrol_state(key, value, updated_at) VALUES(?, ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
                (k, v),
            )
        con.execute(
            "INSERT INTO events(level, action, detail) VALUES('INFO', 'cooldown_cleared', 'manual_clear')"
        )
    return {
        "ok": True,
        "active": False,
        "cooldown_until_epoch": 0.0,
        "cooldown_remaining_sec": 0,
        "retry_after": None,
        "streak": 0,
        "reason": "",
    }


def reset_cooldown_streak_on_success(db_path: Optional[Union[Path, str]] = None) -> None:
    """Reset cooldown_streak / cooldown fields after a confirmed successful write."""
    resolved = db._resolve_db_path(db_path)
    if not resolved.exists():
        return
    try:
        with db.open_db(resolved, ensure_schema=False) as con:
            rows = con.execute(
                "SELECT key, value FROM patrol_state WHERE key IN ("
                "'cooldown_until_epoch', 'cooldown_streak', 'cooldown_reason')"
            ).fetchall()
            data = {str(r["key"]): str(r["value"] or "") for r in rows}
            has_nonzero = (
                (data.get("cooldown_streak") or "0") not in ("", "0")
                or (data.get("cooldown_until_epoch") or "0") not in ("", "0", "0.0", "0.000")
                or bool((data.get("cooldown_reason") or "").strip())
            )
            if not has_nonzero:
                return
            for k, v in (
                ("cooldown_until_epoch", "0"),
                ("cooldown_streak", "0"),
                ("cooldown_reason", ""),
            ):
                con.execute(
                    "INSERT INTO patrol_state(key, value, updated_at) VALUES(?, ?, datetime('now')) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
                    (k, v),
                )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Emergency Write Fuse Buckets
# ---------------------------------------------------------------------------

def resolve_write_fuse_bucket(action_type: str) -> Optional[str]:
    key = str(action_type or "").strip().lower()
    return WRITE_FUSE_ACTION_TO_BUCKET.get(key)


def _resolve_fuse_limit(
    env_var: str,
    default_limit: int,
    *,
    legacy_env_var: Optional[str] = None,
    send_env_file: Optional[Union[Path, str]] = None,
    loaded_env: Optional[Dict[str, str]] = None,
) -> int:
    raw = config.read_config_value(
        env_var,
        legacy=legacy_env_var,
        default="",
        send_env_file=send_env_file,
        loaded_env=loaded_env,
    )
    if not raw:
        return int(default_limit)
    try:
        return max(0, int(raw))
    except (ValueError, TypeError):
        return int(default_limit)


def check_write_fuse(
    action_type: str,
    db_path: Optional[Union[Path, str]] = None,
    send_env_file: Optional[Union[Path, str]] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Read-only emergency write fuse check for a given action_type (0 = disabled)."""
    bucket = resolve_write_fuse_bucket(action_type)
    if bucket is None:
        return {
            "allowed": True,
            "tripped": False,
            "bucket": None,
            "action_type": action_type,
            "env_var": None,
            "count": 0,
            "limit": 0,
            "remaining": None,
            "window_sec": 0,
            "window_label": "",
            "disabled": True,
        }

    spec = WRITE_FUSE_BUCKETS[bucket]
    limit = _resolve_fuse_limit(
        spec["env_var"],
        spec["default_limit"],
        legacy_env_var=spec.get("legacy_env_var"),
        send_env_file=send_env_file,
    )
    window_sec = int(spec["window_sec"])
    now_ts = float(time.time() if now is None else now)
    cutoff_str = _format_sqlite_utc(now_ts - window_sec)
    resolved = db._resolve_db_path(db_path)

    count = 0
    if resolved.exists():
        try:
            actions = spec["actions"]
            placeholders = ",".join("?" for _ in actions)
            with db.open_db(resolved, ensure_schema=False) as con:
                row = con.execute(
                    f"SELECT COUNT(*) AS c FROM write_fuse_log "
                    f"WHERE action_type IN ({placeholders}) AND created_at >= ?",
                    (*actions, cutoff_str),
                ).fetchone()
                count = int(row["c"]) if row else 0
        except Exception:
            count = 0

    disabled = limit <= 0
    allowed = True if disabled else (count < limit)
    remaining = None if disabled else max(0, limit - count)
    return {
        "allowed": allowed,
        "tripped": not allowed,
        "bucket": bucket,
        "action_type": action_type,
        "env_var": spec["env_var"],
        "count": count,
        "limit": limit,
        "remaining": remaining,
        "window_sec": window_sec,
        "window_label": spec["window_label"],
        "disabled": disabled,
    }


def record_write_fuse_event(
    action_type: str,
    target_key: str = "",
    db_path: Optional[Union[Path, str]] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Record a real write event in write_fuse_log and prune rows older than 7 days."""
    now_ts = float(time.time() if now is None else now)
    created_at_str = _format_sqlite_utc(now_ts)
    prune_cutoff_str = _format_sqlite_utc(now_ts - WRITE_FUSE_RETENTION_SECONDS)
    clean_action = str(action_type or "").strip().lower()
    clean_target = str(sanitize_surrogates(target_key or "")).strip()[:120]
    resolved = db._resolve_db_path(db_path)

    pruned = 0
    with db.open_db(resolved, ensure_schema=True) as con:
        con.execute(
            "INSERT INTO write_fuse_log(action_type, target_key, created_at) VALUES(?, ?, ?)",
            (clean_action, clean_target, created_at_str),
        )
        cur = con.execute(
            "DELETE FROM write_fuse_log WHERE created_at < ?",
            (prune_cutoff_str,),
        )
        pruned = max(0, int(cur.rowcount or 0))

    return {
        "ok": True,
        "action_type": clean_action,
        "bucket": resolve_write_fuse_bucket(clean_action),
        "target_key": clean_target,
        "created_at": created_at_str,
        "pruned": pruned,
    }


def get_write_fuse_summary(
    db_path: Optional[Union[Path, str]] = None,
    send_env_file: Optional[Union[Path, str]] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Return read-only summary across all emergency write fuse buckets."""
    now_ts = float(time.time() if now is None else now)
    resolved = db._resolve_db_path(db_path)
    loaded_env = config.load_send_env(send_env_file)

    counts_by_bucket: Dict[str, int] = {b: 0 for b in WRITE_FUSE_BUCKETS}
    if resolved.exists():
        try:
            with db.open_db(resolved, ensure_schema=False) as con:
                for bname, spec in WRITE_FUSE_BUCKETS.items():
                    cutoff_str = _format_sqlite_utc(now_ts - int(spec["window_sec"]))
                    actions = spec["actions"]
                    placeholders = ",".join("?" for _ in actions)
                    row = con.execute(
                        f"SELECT COUNT(*) AS c FROM write_fuse_log "
                        f"WHERE action_type IN ({placeholders}) AND created_at >= ?",
                        (*actions, cutoff_str),
                    ).fetchone()
                    counts_by_bucket[bname] = int(row["c"]) if row else 0
        except Exception:
            pass

    summary: Dict[str, Any] = {}
    for bname, spec in WRITE_FUSE_BUCKETS.items():
        limit = _resolve_fuse_limit(
            spec["env_var"],
            spec["default_limit"],
            legacy_env_var=spec.get("legacy_env_var"),
            send_env_file=send_env_file,
            loaded_env=loaded_env,
        )
        cnt = counts_by_bucket[bname]
        disabled = limit <= 0
        tripped = False if disabled else (cnt >= limit)
        summary[bname] = {
            "count": cnt,
            "limit": limit,
            "remaining": None if disabled else max(0, limit - cnt),
            "window": spec["window_label"],
            "tripped": tripped,
            "disabled": disabled,
            "env_var": spec["env_var"],
        }
    return summary


# ---------------------------------------------------------------------------
# Unified Write Safety Guard Evaluator
# ---------------------------------------------------------------------------

def evaluate_write_safety_guards(
    action_type: str,
    cdp: Any = None,
    current_account_id: Optional[str] = None,
    db_path: Optional[Union[Path, str]] = None,
    send_env_file: Optional[Union[Path, str]] = None,
    now: Optional[float] = None,
    check_account: bool = True,
) -> Dict[str, Any]:
    """
    Unified write safety guard evaluator (Account Lock + Cooldown + Emergency Write Fuse).
    Call BEFORE DOM clicks on real --send paths ONLY (never blocks dry-run).
    When blocked, callers MUST abort and return EXIT_BLOCKED_GATE (5).
    """
    blocked_by: List[str] = []

    if check_account:
        bound_info = get_bound_account_fingerprint(db_path=db_path)
        if bound_info["bound"]:
            acct_id = current_account_id
            if acct_id is None and cdp is not None:
                acct_id = probe_current_account_id(cdp)
            acct = verify_account_fingerprint(acct_id, db_path=db_path)
        else:
            acct = {
                "ok": True,
                "bound": False,
                "matched": None,
                "error": None,
                "bound_fingerprint_short": None,
                "masked_account": None,
            }
    else:
        bound_info = get_bound_account_fingerprint(db_path=db_path)
        acct = {
            "ok": True,
            "bound": bool(bound_info["bound"]),
            "matched": None,
            "deferred": bool(bound_info["bound"]),
            "error": None,
            "bound_fingerprint_short": bound_info["fingerprint_short"],
            "masked_account": bound_info["masked_account"],
        }
    if not acct["ok"]:
        blocked_by.append("account_mismatch")

    cooldown = check_write_cooldown(db_path=db_path, now=now)
    if cooldown["active"]:
        blocked_by.append(f"rate_limit_cooldown:{cooldown['cooldown_remaining_sec']}s")

    fuse = check_write_fuse(action_type, db_path=db_path, send_env_file=send_env_file, now=now)
    if not fuse["allowed"]:
        blocked_by.append(
            f"write_fuse_tripped:{fuse['bucket']}:{fuse['count']}/{fuse['limit']}_{fuse['window_label']}"
        )

    primary_error: Optional[str] = None
    if not acct["ok"]:
        primary_error = "account_mismatch"
    elif cooldown["active"]:
        primary_error = "rate_limit_cooldown_active"
    elif not fuse["allowed"]:
        primary_error = "write_fuse_tripped"

    allowed = len(blocked_by) == 0
    return {
        "ok": allowed,
        "allowed": allowed,
        "error": primary_error,
        "exit_code": EXIT_OK if allowed else EXIT_BLOCKED_GATE,
        "blocked_by": blocked_by,
        "account_lock": acct,
        "cooldown": cooldown,
        "write_fuse": fuse,
    }


# ---------------------------------------------------------------------------
# Shared Recipient / Chat Gate & Ledger Precheck Helpers
# ---------------------------------------------------------------------------

def normalize_recipient_name(name: str) -> str:
    """Normalize recipient/chat display name (strip zero-width chars, collapse whitespace)."""
    if not name:
        return ""
    s = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", str(name))
    s = s.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", s).strip()


def check_recipient_whitelist(
    recipient: str,
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Read-only check against allowed_chats whitelist in state.db (exact/normalized, '*', or strong-ID user_index alias)."""
    import sqlite3
    from . import user_index

    raw = (recipient or "").strip()
    norm = normalize_recipient_name(raw)
    resolved = db._resolve_db_path(db_path)
    if not raw:
        return {
            "allowed": False,
            "recipient": raw,
            "matched_entry": None,
            "wildcard": False,
            "reason": "empty_recipient",
        }
    if not resolved.exists():
        return {
            "allowed": False,
            "recipient": raw,
            "matched_entry": None,
            "wildcard": False,
            "reason": "state_db_missing",
        }
    try:
        with db.open_db(resolved, ensure_schema=False) as con:
            rows = con.execute("SELECT chat_name FROM allowed_chats").fetchall()
    except sqlite3.OperationalError:
        return {
            "allowed": False,
            "recipient": raw,
            "matched_entry": None,
            "wildcard": False,
            "reason": "allowed_chats_table_missing",
        }

    all_names = [str(r["chat_name"]) for r in rows if r["chat_name"] is not None]
    for exact_cand in (raw, norm):
        if exact_cand in all_names:
            # Fail-closed against duplicate display names even when raw matches allowed_chats directly
            if not user_index.is_explicit_user_key(raw):
                idx_res = user_index.resolve_user(raw, db_path=resolved)
                if idx_res.get("ambiguous"):
                    return {
                        "allowed": False,
                        "recipient": raw,
                        "matched_entry": None,
                        "wildcard": False,
                        "ambiguous": True,
                        "candidates": [
                            {"user_key": c["user_key"], "nickname": c["nickname"], "relation": c["relation"]}
                            for c in (idx_res.get("candidates") or [])
                        ],
                        "reason": "ambiguous_nickname_refused",
                    }
                if (
                    idx_res.get("found")
                    and idx_res.get("matched_via") == "prev_nick"
                    and isinstance(idx_res.get("profile"), dict)
                    and not idx_res["profile"].get("is_group")
                    and idx_res["profile"].get("relation") != "whitelist"
                ):
                    return {
                        "allowed": False,
                        "recipient": raw,
                        "matched_entry": None,
                        "wildcard": False,
                        "reason": "prev_nick_entity_not_whitelisted",
                    }
            return {
                "allowed": True,
                "recipient": raw,
                "matched_entry": exact_cand,
                "wildcard": False,
                "reason": "exact_match",
            }
    if "*" in all_names:
        return {
            "allowed": True,
            "recipient": raw,
            "matched_entry": "*",
            "wildcard": True,
            "reason": "wildcard_match",
        }

    # Renamed contact/group or @<user_key> alignment via strong-ID user_index (fail-closed on ambiguity)
    alias = user_index.resolve_whitelist_alias(raw, all_names, db_path=resolved)
    if alias.get("allowed"):
        return {
            "allowed": True,
            "recipient": raw,
            "matched_entry": alias.get("matched_entry"),
            "wildcard": False,
            "reason": str(alias.get("matched_via") or "user_index_alias"),
            "resolved_via_user_index": True,
            "user_key": alias.get("user_key"),
            "canonical_name": alias.get("canonical_name"),
            "conversation_id": alias.get("conversation_id") or "",
        }
    if alias.get("ambiguous"):
        return {
            "allowed": False,
            "recipient": raw,
            "matched_entry": None,
            "wildcard": False,
            "ambiguous": True,
            "candidates": alias.get("candidates") or [],
            "reason": str(alias.get("reason") or "ambiguous_nickname_refused"),
        }
    return {
        "allowed": False,
        "recipient": raw,
        "matched_entry": None,
        "wildcard": False,
        "reason": "not_in_whitelist",
    }


def evaluate_chat_send_gates(
    chat: str,
    send_flag: bool,
    text: str = "",
    *,
    db_path: Optional[Union[Path, str]] = None,
    send_env_file: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """
    Evaluate all 3 chat write gates (--send, send.env allow switch, allowed_chats whitelist)
    plus sensitive content patterns. Shared by reply/say, chat-react, chat-recall, and share_note.
    """
    env_file = Path(send_env_file) if send_env_file is not None else config.SEND_ENV_FILE
    env = config.load_send_env(env_file)
    blocked_by: List[str] = []
    if not send_flag:
        blocked_by.append("missing_--send_flag")
    if not config.is_send_allowed(env_file):
        blocked_by.append("send.env_SEESTARS_ALLOW_SEND!=1")
    if text:
        hit = check_sensitive_text(text, send_env_file=env_file)
        if hit:
            blocked_by.append(hit)
    last_sec = None
    with db.open_db(db_path) as con:
        row = con.execute(
            "SELECT CAST((julianday('now') - julianday(MAX(sent_at))) * 86400 AS INT) s FROM send_log"
        ).fetchone()
        last_sec = row["s"] if row else None
    wl = check_recipient_whitelist(chat, db_path=db_path)
    if not wl.get("allowed"):
        blocked_by.append(f"chat_not_in_whitelist:{chat}")
    return {"blocked_by": blocked_by, "env": env, "last_sec": last_sec, "whitelist": wl}


def evaluate_ledger_precheck_compat(
    row: Optional[Dict[str, Any]],
    max_attempts: int = 2,
    audit_retry: bool = False,
) -> Dict[str, Any]:
    """Legacy-compatible pre-browser 5-state ledger classifier (`action` in proceed/skip_confirmed/audit_then_release/block)."""
    from . import ledger as ledger_mod

    if row is None:
        return {
            "action": "proceed",
            "would_can_send": True,
            "current_status": None,
            "attempt_count": 0,
            "cid": None,
            "reason": "new_action",
        }
    status = str(row.get("status") or "")
    attempts = int(row.get("attempt_count") or 0)
    cid = row.get("cid")
    if status == ledger_mod.STATUS_CONFIRMED:
        return {
            "action": "skip_confirmed",
            "would_can_send": False,
            "current_status": status,
            "attempt_count": attempts,
            "cid": cid,
            "reason": "blocked_by_CONFIRMED",
        }
    if status in (ledger_mod.STATUS_SENDING, ledger_mod.STATUS_UNKNOWN_NEED_AUDIT):
        if not audit_retry:
            return {
                "action": "block",
                "would_can_send": False,
                "current_status": status,
                "attempt_count": attempts,
                "cid": cid,
                "reason": f"blocked_by_{status}",
            }
        if attempts >= max_attempts:
            return {
                "action": "block",
                "would_can_send": False,
                "current_status": status,
                "attempt_count": attempts,
                "cid": cid,
                "reason": f"max_attempts_reached:{attempts}/{max_attempts}",
            }
        return {
            "action": "audit_then_release",
            "would_can_send": True,
            "current_status": status,
            "attempt_count": attempts,
            "cid": cid,
            "reason": f"audit_retry_from_{status}",
        }
    if status == ledger_mod.STATUS_FAILED_DEFINITE:
        if attempts >= max_attempts:
            return {
                "action": "block",
                "would_can_send": False,
                "current_status": status,
                "attempt_count": attempts,
                "cid": cid,
                "reason": f"max_attempts_reached:{attempts}/{max_attempts}",
            }
        return {
            "action": "proceed",
            "would_can_send": True,
            "current_status": status,
            "attempt_count": attempts,
            "cid": cid,
            "reason": "retry_from_FAILED_DEFINITE",
        }
    if status == ledger_mod.STATUS_PENDING:
        return {
            "action": "proceed",
            "would_can_send": True,
            "current_status": status,
            "attempt_count": attempts,
            "cid": cid,
            "reason": "from_PENDING",
        }
    return {
        "action": "block",
        "would_can_send": False,
        "current_status": status,
        "attempt_count": attempts,
        "cid": cid,
        "reason": f"unexpected_status:{status}",
    }


__all__ = [
    "SENSITIVE_PATTERNS",
    "COOLDOWN_BACKOFF_SECONDS",
    "WRITE_FUSE_RETENTION_SECONDS",
    "ACCOUNT_COOKIE_NAMES",
    "WRITE_FUSE_BUCKETS",
    "WRITE_FUSE_ACTION_TO_BUCKET",
    "check_sensitive_text",
    "is_chat_allowed",
    "list_allowed_chats",
    "allow_chat",
    "record_send_log",
    "seconds_since_last_send",
    "count_sends_last_hour",
    "compute_account_fingerprint",
    "mask_account_id",
    "bind_account_fingerprint",
    "get_bound_account_fingerprint",
    "reset_account_fingerprint",
    "verify_account_fingerprint",
    "probe_current_account_detail",
    "probe_current_account_id",
    "record_rate_limit_cooldown",
    "check_write_cooldown",
    "clear_rate_limit_cooldown",
    "reset_cooldown_streak_on_success",
    "resolve_write_fuse_bucket",
    "check_write_fuse",
    "record_write_fuse_event",
    "get_write_fuse_summary",
    "evaluate_write_safety_guards",
    "normalize_recipient_name",
    "check_recipient_whitelist",
    "evaluate_chat_send_gates",
    "evaluate_ledger_precheck_compat",
]
