#!/usr/bin/env python3
"""
douyin_bot.cli — Pure CLI router for Douyin Web native CDP automation (dual-Tab isolated).

All browser runtime, tab routing, safety guards, 5-state ledger, JS probes, and domain features
live under `douyin_bot/runtime/`, `douyin_bot/adapters/douyin/`, and `douyin_bot/features/`.
Zero shell subprocess mode, zero dynamic JS string interpolation, zero CDP Runtime domain enable,
zero CSS Modules hard-locks.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import json
import math
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from douyin_bot import __version__, ensure_facade_imports

ensure_facade_imports()

import douyin_browse  # noqa: E402
import douyin_cdp as cdpmod  # noqa: E402
import douyin_chat  # noqa: E402
import douyin_comment  # noqa: E402
import douyin_react  # noqa: E402
import douyin_read  # noqa: E402
import douyin_share  # noqa: E402
from douyin_bot.features.canary import runner as canary_runner  # noqa: E402
from douyin_bot.features.chat import actions as chat_actions
from douyin_bot.features.chat import im_emoji as chat_im_emoji
from douyin_bot.features.chat import im_file as chat_im_file
from douyin_bot.features.chat import im_sender as chat_im_sender  # noqa: E402
from douyin_bot.features.chat import composer_ops as chat_composer  # noqa: E402
from douyin_bot.features.chat import helpers as chat_helpers  # noqa: E402
from douyin_bot.features.chat import inbox as chat_inbox  # noqa: E402
from douyin_bot.runtime import cdp as cdp_rt  # noqa: E402
from douyin_bot.runtime import config, db, guards, interact, ledger, lock, safety, user_index  # noqa: E402
from douyin_bot.runtime.io_contract import (  # noqa: E402
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    UNTRUSTED_BOUNDARY_TAG,
    is_wrap_untrusted_enabled,
    maybe_prepare_json_output,
    sanitize_surrogates,
    wrap_untrusted_payload,
    wrap_untrusted_text,
)

CDP_HTTP = config.CDP_HTTP
CHAT_URL = config.CHAT_URL
WORK_PARK_URL = config.WORK_PARK_URL
STATE_DB = config.STATE_DB
REFS_DIR = config.REFS_DIR
REFS_FILE = REFS_DIR / "last_refs.json"
SEND_ENV_FILE = config.SEND_ENV_FILE

INTERACTIVE_ROLES = interact.INTERACTIVE_ROLES
SENSITIVE_PATTERNS = guards.SENSITIVE_PATTERNS
is_chat_url = cdp_rt.is_chat_url
CDPClient = cdp_rt.CDPClient


# ---------------------------------------------------------------------------
# Thin Runtime & Compatibility Delegators
# ---------------------------------------------------------------------------

def list_page_tabs() -> List[Dict[str, Any]]:
    return cdp_rt.list_page_tabs(cdp_http=CDP_HTTP)


def _browser_cdp_call(method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 8.0) -> Dict[str, Any]:
    return cdp_rt.browser_cdp_call(method, params=params, timeout=timeout, cdp_http=CDP_HTTP)


def create_page_tab(url: str, wait_sec: float = 4.0) -> Dict[str, Any]:
    return cdp_rt.create_page_tab(url, wait_sec=wait_sec, cdp_http=CDP_HTTP)


def close_page_tab(target_id: str) -> bool:
    return cdp_rt.close_page_tab(target_id, cdp_http=CDP_HTTP)


def activate_page_tab(target_id: str) -> bool:
    return cdp_rt.activate_page_tab(target_id, cdp_http=CDP_HTTP)


def _ensure_chat_tab(wait_hydrated: bool = True, timeout: float = 12.0) -> Dict[str, Any]:
    return cdpmod.ensure_chat_tab(wait_hydrated=wait_hydrated, timeout=timeout)


def get_page_tab(role: str = "chat", create_if_missing: bool = True) -> Dict[str, Any]:
    return cdp_rt.get_page_tab(role=role, create_if_missing=create_if_missing, cdp_http=CDP_HTTP)


def connect(role: str = "chat", bring_to_front: bool = False, create_if_missing: bool = True) -> CDPClient:
    return cdp_rt.connect_tab(
        role=role,
        bring_to_front=bring_to_front,
        create_if_missing=create_if_missing,
        cdp_http=CDP_HTTP,
    )


def connect_chat_hydrated(bring_to_front: bool = True, timeout: float = 12.0) -> Tuple[CDPClient, Dict[str, Any]]:
    ensured = _ensure_chat_tab(wait_hydrated=True, timeout=timeout)
    if not ensured.get("ok"):
        raise RuntimeError(ensured.get("error") or "ensure_chat_tab_failed")
    cdp = connect(role="chat", bring_to_front=bring_to_front, create_if_missing=False)
    return cdp, ensured


def refs_file_for_role(role: str) -> Path:
    return interact.refs_file_for_role(role, refs_dir=REFS_DIR)


def save_refs(role: str, target_id: str, url: str, refs_map: Dict[str, Any]) -> None:
    interact.save_refs(role, target_id, url, refs_map, refs_dir=REFS_DIR)


def load_refs(role: str, expected_target_id: str = "") -> Dict[str, Any]:
    return interact.load_refs(role, expected_target_id=expected_target_id, refs_dir=REFS_DIR)


@contextlib.contextmanager
def db_conn():
    """Context manager yielding a SQLite connection that is always closed on exit."""
    with db.open_db(STATE_DB) as con:
        yield con


def db_get(key: str, default: str = "") -> str:
    return db.db_get_state(key, default=default, db_path=STATE_DB)


def db_set(key: str, value: str) -> None:
    db.db_set_state(key, value, db_path=STATE_DB)


def log_event(level: str, action: str, detail: str) -> None:
    db.log_event(level, action, detail, db_path=STATE_DB)


def load_send_env() -> Dict[str, str]:
    return config.load_send_env(SEND_ENV_FILE)


def run_sh(cmd: str) -> str:
    """Safe compatibility wrapper (strictly shell=False); status probes use config.probe_system_metrics()."""
    argv = shlex.split(str(cmd or ""))
    if not argv:
        return ""
    try:
        return subprocess.run(argv, shell=False, capture_output=True, text=True, timeout=3.0, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def out_json(data: Dict[str, Any], exit_code: int = 0) -> None:
    print(json.dumps(maybe_prepare_json_output(data), ensure_ascii=False))
    sys.exit(exit_code)


def check_page_health(cdp: CDPClient) -> Dict[str, Any]:
    """Check login cookies + visible modal + captcha via runtime.safety and persist FSM health."""
    health = safety.check_page_health(cdp)
    effective_logged_in = bool(health.get("logged_in"))
    captcha_hit = bool(health.get("captcha_detected"))
    db_set("login_ok", "1" if effective_logged_in else "0")
    if captcha_hit:
        db_set("fsm_state", "PAUSED_FOR_HUMAN")
        db_set("last_error", "captcha_detected")
        log_event("WARN", "captcha", f"url={health.get('url', '')}")
    elif not effective_logged_in:
        db_set("fsm_state", "PAUSED_FOR_HUMAN")
        db_set("last_error", "login_expired")
        log_event("WARN", "login_expired", f"url={health.get('url', '')}")
    return health


human_move_and_click = interact.human_move_and_click
resolve_target_point = interact.resolve_target_point
ensure_target_focused = interact.ensure_target_focused
focus_chat_input = chat_composer.focus_chat_input
open_im_drawer = chat_inbox.open_im_drawer


def evaluate_chat_send_gates(chat: str, send_flag: bool, text: str = "") -> Dict[str, Any]:
    return chat_helpers.evaluate_chat_send_gates(
        chat,
        send_flag,
        text=text,
        db_path=STATE_DB,
        send_env_file=SEND_ENV_FILE,
    )


# ---------------------------------------------------------------------------
# Core Control & Utility Subcommands
# ---------------------------------------------------------------------------

def cmd_ensure_chat(args: argparse.Namespace) -> None:
    t0 = time.time()
    wait_hydrated = bool(getattr(args, "wait_hydrated", True))
    timeout = float(getattr(args, "timeout", 12.0))
    res = _ensure_chat_tab(wait_hydrated=wait_hydrated, timeout=timeout)
    payload: Dict[str, Any] = {
        "ok": bool(res.get("ok")),
        "tab_role": "chat",
        "created": bool(res.get("created", False)),
        "hydrated": bool(res.get("hydrated", False)),
        "safety_hit": bool(res.get("safety_hit", False)),
        "target_id": str(res.get("target_id") or ""),
        "url": str(res.get("url") or ""),
        "ms": round(float(res.get("ms") if res.get("ms") is not None else (time.time() - t0) * 1000), 1),
    }
    if res.get("error"):
        payload["error"] = res["error"]
    out_json(payload, 0 if payload["ok"] else 1)


def cmd_status(args: argparse.Namespace) -> None:
    t0 = time.time()
    role = getattr(args, "tab", "chat")
    ensure_res = None
    if getattr(args, "ensure_chat", False):
        ensure_res = _ensure_chat_tab(wait_hydrated=True)

    all_pages = list_page_tabs()
    chat_pages = [t for t in all_pages if is_chat_url(t.get("url", ""))]
    work_pages = [t for t in all_pages if not is_chat_url(t.get("url", ""))]
    chat_tab_missing = len(chat_pages) == 0

    actual_role = role
    try:
        cdp = connect(role=role, bring_to_front=False, create_if_missing=False)
    except RuntimeError:
        fallback_role = "work" if role == "chat" else "chat"
        actual_role = fallback_role
        cdp = connect(role=fallback_role, bring_to_front=False, create_if_missing=False)
    try:
        health = check_page_health(cdp)
        db_set("last_ok_ts", time.strftime("%Y-%m-%dT%H:%M:%S+08:00"))
        metrics = config.probe_system_metrics(cdp_http=CDP_HTTP)
        with db_conn() as con:
            allowed = [r["chat_name"] for r in con.execute("SELECT chat_name FROM allowed_chats").fetchall()]
            sends_1h = con.execute("SELECT COUNT(*) c FROM send_log WHERE sent_at >= datetime('now', '-1 hour')").fetchone()["c"]
        payload: Dict[str, Any] = {
            "ok": True,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": actual_role,
            "target_id": cdp.target_id,
            "chat_tab_missing": chat_tab_missing,
            "tabs": {
                "count": len(all_pages),
                "chat": [{"id": t.get("id", ""), "url": t.get("url", ""), "title": t.get("title", "")} for t in chat_pages],
                "work": [{"id": t.get("id", ""), "url": t.get("url", ""), "title": t.get("title", "")} for t in work_pages],
            },
            "fsm_state": db_get("fsm_state", "IDLE"),
            "allow_send_env": config.is_send_allowed(SEND_ENV_FILE),
            "allowed_chats": allowed,
            "sends_last_1h": sends_1h,
            "account_lock": guards.get_bound_account_fingerprint(db_path=STATE_DB),
            "cooldown": guards.check_write_cooldown(db_path=STATE_DB),
            "write_fuse": guards.get_write_fuse_summary(db_path=STATE_DB, send_env_file=SEND_ENV_FILE),
            "page": health,
            "pi": {
                "mem": metrics.get("mem") or "",
                "swap": metrics.get("swap") or "",
                "temp": metrics.get("temp") or "",
                "throttled": metrics.get("throttled") or "",
            },
            "host_metrics": metrics,
        }
        if ensure_res is not None:
            payload["ensure_chat"] = ensure_res
        out_json(payload)
    finally:
        cdp.close()


def cmd_snapshot(args: argparse.Namespace) -> None:
    t0 = time.time()
    role = getattr(args, "tab", "work")
    cdp = connect(role=role, bring_to_front=True)
    try:
        snap = interact.capture_ax_snapshot(
            cdp,
            interactive=bool(getattr(args, "interactive", True)),
            in_viewport=bool(getattr(args, "in_viewport", False)),
            limit=int(getattr(args, "limit", 80)),
            refs_dir=REFS_DIR,
        )
        snap["ms"] = round((time.time() - t0) * 1000, 1)
        out_json(snap)
    finally:
        cdp.close()


def cmd_open(args: argparse.Namespace) -> None:
    shortcuts = {
        "home": "https://www.douyin.com/",
        "self": "https://www.douyin.com/user/self",
        "follow": "https://www.douyin.com/follow",
        "friend": "https://www.douyin.com/friend",
        "blank": WORK_PARK_URL,
    }
    url = shortcuts.get(args.target, args.target)
    if is_chat_url(url):
        out_json({
            "ok": False,
            "error": "refused_chat_url_on_work_tab",
            "detail": "/chat is reserved for the chat tab; use check-inbox/reply/say instead.",
        }, 2)
    t0 = time.time()
    cdp = connect(role="work", bring_to_front=True)
    try:
        try:
            cdp.pause_media()
        except Exception:
            pass
        cdp.call("Page.navigate", {"url": url})
        time.sleep(args.wait)
        if args.pause_media and url != WORK_PARK_URL:
            try:
                cdp.pause_media()
            except Exception:
                pass
        db_set("parked", "1" if (args.target in ("blank", "self") or url == WORK_PARK_URL) else "0")
        out_json({
            "ok": True,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": cdp.role,
            "target_id": cdp.target_id,
            "url": cdp.eval_js("location.href"),
            "title": cdp.eval_js("document.title"),
        })
    finally:
        cdp.close()


def cmd_click(args: argparse.Namespace) -> None:
    t0 = time.time()
    role = getattr(args, "tab", "work")
    cdp = connect(role=role, bring_to_front=True)
    try:
        pt = resolve_target_point(cdp, args.target, refs_dir=REFS_DIR)
        human_move_and_click(cdp, pt["x"], pt["y"])
        time.sleep(args.wait)
        out_json({
            "ok": True,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": cdp.role,
            "clicked": args.target,
            "at": [round(pt["x"], 1), round(pt["y"], 1)],
            "url": cdp.eval_js("location.href"),
        })
    finally:
        cdp.close()


def cmd_fill(args: argparse.Namespace) -> None:
    t0 = time.time()
    role = getattr(args, "tab", "work")
    cdp = connect(role=role, bring_to_front=True)
    try:
        pt = resolve_target_point(cdp, args.target, refs_dir=REFS_DIR)
        human_move_and_click(cdp, pt["x"], pt["y"])
        time.sleep(0.15)
        focused = ensure_target_focused(cdp, args.target, refs_dir=REFS_DIR)
        if not focused:
            human_move_and_click(cdp, pt["x"], pt["y"])
            time.sleep(0.12)
            focused = ensure_target_focused(cdp, args.target, refs_dir=REFS_DIR)
        if args.clear:
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "modifiers": 2})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "modifiers": 2})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "windowsVirtualKeyCode": 8})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "windowsVirtualKeyCode": 8})
            time.sleep(0.08)
        cdp.call("Input.insertText", {"text": args.text})
        time.sleep(0.15)
        out_json({
            "ok": True,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": cdp.role,
            "filled_chars": len(args.text),
            "focused": focused,
        })
    finally:
        cdp.close()


def cmd_press(args: argparse.Namespace) -> None:
    t0 = time.time()
    role = getattr(args, "tab", "work")
    cdp = connect(role=role, bring_to_front=True)
    try:
        code, vk = cdp_rt.KEY_SPECS.get(args.key, (args.key, 0))
        key_val = " " if args.key == "Space" else args.key
        base = {"key": key_val, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", **base})
        time.sleep(0.05)
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", **base})
        time.sleep(args.wait)
        out_json({"ok": True, "ms": round((time.time() - t0) * 1000, 1), "tab_role": cdp.role, "key": args.key, "code": code})
    finally:
        cdp.close()


def cmd_scroll(args: argparse.Namespace) -> None:
    t0 = time.time()
    role = getattr(args, "tab", "work")
    cdp = connect(role=role, bring_to_front=True)
    try:
        dy = args.px if args.direction == "down" else -args.px
        px = py = None
        if getattr(args, "at", None):
            parts = [p.strip() for p in str(args.at).split(",")]
            if len(parts) == 2:
                px, py = float(parts[0]), float(parts[1])
        target_sel = getattr(args, "target", None)
        if target_sel and target_sel.startswith("@e"):
            pt = resolve_target_point(cdp, target_sel, refs_dir=REFS_DIR)
            px, py = pt["x"], pt["y"]
            target_sel = None
        res = interact.human_scroll(
            cdp,
            delta_y=dy,
            x=px,
            y=py,
            target_selector=target_sel,
            steps=getattr(args, "steps", None),
        )
        res.update({"ms": round((time.time() - t0) * 1000, 1), "tab_role": cdp.role, "direction": args.direction, "px": args.px})
        out_json(res)
    finally:
        cdp.close()


def cmd_pause_media(args: argparse.Namespace) -> None:
    role = getattr(args, "tab", "work")
    try:
        cdp = connect(role=role, bring_to_front=False, create_if_missing=False)
    except RuntimeError:
        out_json({"ok": True, "tab_role": role, "paused_media_elements": 0, "note": "no_tab"})
    try:
        n = cdp.pause_media()
        out_json({"ok": True, "tab_role": cdp.role, "target_id": cdp.target_id, "paused_media_elements": n})
    finally:
        cdp.close()


def cmd_park_work(args: argparse.Namespace) -> None:
    res = cdp_rt.park_work(
        target=getattr(args, "target", "blank"),
        keep_focus=bool(getattr(args, "keep_focus", False)),
        db_path=STATE_DB,
    )
    out_json(res)


def cmd_screenshot(args: argparse.Namespace) -> None:
    t0 = time.time()
    role = getattr(args, "tab", "chat")
    cdp = connect(role=role, bring_to_front=True)
    try:
        time.sleep(0.15)
        res = cdp.call("Page.captureScreenshot", {"format": "jpeg", "quality": args.quality})
        data = base64.b64decode(res["data"])
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)
        out_json({
            "ok": True,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": cdp.role,
            "target_id": cdp.target_id,
            "url": cdp.eval_js("location.href"),
            "path": str(out_path),
            "bytes": len(data),
        })
    finally:
        cdp.close()


# ---------------------------------------------------------------------------
# Chat Subcommands (Thin Delegators to `douyin_bot.features.chat.*`)
# ---------------------------------------------------------------------------

def cmd_check_inbox(args: argparse.Namespace) -> None:
    payload, code = chat_inbox.run_check_inbox(
        park_after=bool(getattr(args, "park_after", True)),
        db_path=STATE_DB,
        connect_chat_fn=connect_chat_hydrated,
        ensure_chat_fn=_ensure_chat_tab,
        health_check_fn=check_page_health,
        open_drawer_fn=open_im_drawer,
    )
    out_json(payload, code)


def cmd_read_chat(args: argparse.Namespace) -> None:
    payload, code = chat_actions.run_read_chat(
        args.chat,
        limit=getattr(args, "limit", None),
        scroll_up=int(getattr(args, "scroll_up", 0) or 0),
        db_path=STATE_DB,
        connect_chat_fn=connect_chat_hydrated,
        ensure_chat_fn=_ensure_chat_tab,
        health_check_fn=check_page_health,
        ensure_open_fn=douyin_chat.ensure_conversation_open,
    )
    out_json(payload, code)


def cmd_reply(args: argparse.Namespace) -> None:
    payload, code = chat_actions.send_chat_message(
        args.chat,
        text=getattr(args, "text", "") or "",
        image_path=(getattr(args, "image", "") or "").strip(),
        quote_query=(getattr(args, "quote", "") or "").strip(),
        mentions=list(getattr(args, "mention", None) or []),
        send=bool(getattr(args, "send", False)),
        keep_draft=bool(getattr(args, "keep_draft", False)),
        task_id=(getattr(args, "task_id", None) or "").strip() or None,
        audit_retry=bool(getattr(args, "audit_retry", False)),
        max_attempts=int(getattr(args, "max_attempts", 2) or 2),
        db_path=STATE_DB,
        send_env_file=SEND_ENV_FILE,
        connect_chat_fn=connect_chat_hydrated,
        health_check_fn=check_page_health,
        ensure_open_fn=douyin_chat.ensure_conversation_open,
    )
    out_json(payload, code)


def cmd_say_raw(args: argparse.Namespace) -> None:
    raw_content = getattr(args, "content_json", "") or ""
    payload, code = chat_im_sender.send_raw_chat_message(
        args.chat,
        message_type=int(args.message_type),
        content_obj=raw_content,
        send=bool(getattr(args, "send", False)),
        task_id=(getattr(args, "task_id", None) or "").strip() or None,
        audit_retry=bool(getattr(args, "audit_retry", False)),
        max_attempts=int(getattr(args, "max_attempts", 2) or 2),
        db_path=STATE_DB,
        send_env_file=SEND_ENV_FILE,
        connect_chat_fn=connect_chat_hydrated,
        health_check_fn=check_page_health,
        ensure_open_fn=douyin_chat.ensure_conversation_open,
    )
    out_json(payload, code)


def cmd_list_emojis(args: argparse.Namespace) -> None:
    payload, code = chat_im_emoji.run_list_emojis(
        source=str(getattr(args, "source", "all") or "all"),
        query=str(getattr(args, "query", "") or ""),
        limit=int(getattr(args, "limit", 30) or 30),
        connect_chat_fn=connect_chat_hydrated,
    )
    out_json(payload, code)


def cmd_say_emoji(args: argparse.Namespace) -> None:
    payload, code = chat_im_emoji.run_say_emoji(
        args.chat,
        emoji_id=str(getattr(args, "emoji_id", "") or ""),
        query=str(getattr(args, "query", "") or ""),
        source=str(getattr(args, "source", "all") or "all"),
        gif_path=str(getattr(args, "gif", "") or ""),
        send=bool(getattr(args, "send", False)),
        task_id=(getattr(args, "task_id", None) or "").strip() or None,
        audit_retry=bool(getattr(args, "audit_retry", False)),
        max_attempts=int(getattr(args, "max_attempts", 2) or 2),
        db_path=STATE_DB,
        send_env_file=SEND_ENV_FILE,
        connect_chat_fn=connect_chat_hydrated,
        health_check_fn=check_page_health,
        ensure_open_fn=douyin_chat.ensure_conversation_open,
    )
    out_json(payload, code)


def cmd_say_file(args: argparse.Namespace) -> None:
    payload, code = chat_im_file.run_say_file(
        args.chat,
        args.file,
        send=bool(getattr(args, "send", False)),
        task_id=(getattr(args, "task_id", None) or "").strip() or None,
        audit_retry=bool(getattr(args, "audit_retry", False)),
        max_attempts=int(getattr(args, "max_attempts", 2) or 2),
        db_path=STATE_DB,
        send_env_file=SEND_ENV_FILE,
        connect_chat_fn=connect_chat_hydrated,
        health_check_fn=check_page_health,
        ensure_open_fn=douyin_chat.ensure_conversation_open,
    )
    out_json(payload, code)


def cmd_chat_react(args: argparse.Namespace) -> None:
    payload, code = chat_actions.run_chat_react(
        args.chat,
        target_query=getattr(args, "target", "last_other"),
        emoji_query=getattr(args, "emoji", ""),
        send=bool(getattr(args, "send", False)),
        task_id=(getattr(args, "task_id", None) or "").strip() or None,
        audit_retry=bool(getattr(args, "audit_retry", False)),
        max_attempts=int(getattr(args, "max_attempts", 2) or 2),
        db_path=STATE_DB,
        send_env_file=SEND_ENV_FILE,
        connect_chat_fn=connect_chat_hydrated,
        health_check_fn=check_page_health,
        ensure_open_fn=douyin_chat.ensure_conversation_open,
    )
    out_json(payload, code)


def cmd_chat_recall(args: argparse.Namespace) -> None:
    payload, code = chat_actions.run_chat_recall(
        args.chat,
        target_query=getattr(args, "target", "last_me"),
        send=bool(getattr(args, "send", False)),
        task_id=(getattr(args, "task_id", None) or "").strip() or None,
        audit_retry=bool(getattr(args, "audit_retry", False)),
        max_attempts=int(getattr(args, "max_attempts", 2) or 2),
        db_path=STATE_DB,
        send_env_file=SEND_ENV_FILE,
        connect_chat_fn=connect_chat_hydrated,
        health_check_fn=check_page_health,
        ensure_open_fn=douyin_chat.ensure_conversation_open,
    )
    out_json(payload, code)


def cmd_dm_user(args: argparse.Namespace) -> None:
    payload, code = chat_actions.run_dm_user(
        args.target,
        wait=float(getattr(args, "wait", 2.5)),
        no_park=bool(getattr(args, "no_park", False)),
        db_path=STATE_DB,
        connect_work_fn=lambda **kw: connect(role="work", **kw),
        connect_chat_fn=connect_chat_hydrated,
        ensure_chat_fn=_ensure_chat_tab,
        list_tabs_fn=list_page_tabs,
        click_fn=human_move_and_click,
        safety_fn=cdpmod.check_safety,
        park_fn=cdpmod.park_work_and_refocus_chat,
        locate_btn_fn=douyin_chat.locate_profile_dm_button,
        inspect_drawer_fn=douyin_chat.inspect_inline_dm_drawer,
    )
    out_json(payload, code)


# ---------------------------------------------------------------------------
# Account Fingerprint Lock & FSM Management
# ---------------------------------------------------------------------------

def cmd_account(args: argparse.Namespace) -> None:
    """Account fingerprint lock management: status | bind | reset (read-only chat Tab probe)."""
    t0 = time.time()
    action = args.action
    if action == "reset":
        res = guards.reset_account_fingerprint(db_path=STATE_DB)
        out_json({"ok": True, "action": "reset", "ms": round((time.time() - t0) * 1000, 1), **res})

    if action == "bind":
        cdp = connect(role="chat", bring_to_front=False, create_if_missing=False)
        try:
            detail = guards.probe_current_account_detail(cdp)
            account_id = detail.get("account_id")
            if not account_id:
                has_login = bool(safety.check_login_cookies(cdp, retry_delay=0.2, fail_open=False))
                code = EXIT_CAPTCHA_OR_AUTH if not has_login else EXIT_FAILED_DEFINITE
                out_json({
                    "ok": False,
                    "action": "bind",
                    "tab_role": "chat",
                    "error": "login_expired" if not has_login else "account_id_unreadable",
                    "ms": round((time.time() - t0) * 1000, 1),
                }, code)
            bound = guards.bind_account_fingerprint(
                account_id,
                db_path=STATE_DB,
                source=str(detail.get("source") or ""),
            )
            out_json({"ok": True, "action": "bind", "tab_role": "chat", "ms": round((time.time() - t0) * 1000, 1), **bound})
        finally:
            cdp.close()

    bound_info = guards.get_bound_account_fingerprint(db_path=STATE_DB)
    live_probe_ok = False
    probe_error = None
    verification: Optional[Dict[str, Any]] = None
    current_masked = None
    current_fp_short = None
    source = None
    cdp = None
    try:
        cdp = connect(role="chat", bring_to_front=False, create_if_missing=False)
        detail = guards.probe_current_account_detail(cdp)
        account_id = detail.get("account_id")
        source = detail.get("source") or None
        live_probe_ok = bool(account_id)
        if account_id:
            current_masked = guards.mask_account_id(account_id)
            current_fp_short = guards.compute_account_fingerprint(account_id)[:12]
        verification = guards.verify_account_fingerprint(account_id, db_path=STATE_DB)
    except Exception as exc:
        probe_error = str(sanitize_surrogates(str(exc)))[:160]
    finally:
        if cdp is not None:
            cdp.close()

    out_json({
        "ok": True,
        "action": "status",
        "tab_role": "chat",
        "ms": round((time.time() - t0) * 1000, 1),
        "account_lock": bound_info,
        "live_probe_ok": live_probe_ok,
        "current_masked_account": current_masked,
        "current_fingerprint_short": current_fp_short,
        "source": source,
        "verification": verification,
        **({"probe_error": probe_error} if probe_error else {}),
    })


def cmd_fsm(args: argparse.Namespace) -> None:
    if args.action == "show":
        with db_conn() as con:
            rows = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM patrol_state").fetchall()}
            allowed = [r["chat_name"] for r in con.execute("SELECT chat_name FROM allowed_chats").fetchall()]
            events = [dict(r) for r in con.execute("SELECT level, action, detail, created_at FROM events ORDER BY id DESC LIMIT 10").fetchall()]
        out_json({
            "ok": True,
            "state": rows,
            "allowed_chats": allowed,
            "account_lock": guards.get_bound_account_fingerprint(db_path=STATE_DB),
            "cooldown": guards.check_write_cooldown(db_path=STATE_DB),
            "recent_events": events,
        })
    elif args.action == "pause":
        db_set("fsm_state", "PAUSED_FOR_HUMAN")
        db_set("last_error", args.value or "manual_pause")
        log_event("WARN", "manual_pause", args.value or "")
        out_json({"ok": True, "fsm_state": "PAUSED_FOR_HUMAN"})
    elif args.action == "resume":
        db_set("fsm_state", "IDLE")
        db_set("last_error", "")
        db_set("consecutive_failures", "0")
        log_event("INFO", "manual_resume", args.value or "")
        out_json({"ok": True, "fsm_state": "IDLE"})
    elif args.action == "allow-chat":
        if not args.value:
            raise RuntimeError("Provide chat name")
        with db_conn() as con:
            con.execute("INSERT OR IGNORE INTO allowed_chats(chat_name, note) VALUES(?, 'added')", (args.value,))
        user_index.promote_whitelisted_user(args.value, db_path=STATE_DB)
        log_event("INFO", "allow_chat", args.value)
        out_json({"ok": True, "added_chat": args.value})
    elif args.action == "clear-cooldown":
        cd = guards.clear_rate_limit_cooldown(db_path=STATE_DB)
        out_json({"ok": True, "cooldown": cd})


def cmd_ledger(args: argparse.Namespace) -> None:
    """Pure-local zero-CDP 5-state ledger inspection (`list`) and manual resolution (`resolve`)."""
    wrap_enabled = bool(getattr(args, "wrap_untrusted", False) or is_wrap_untrusted_enabled())
    action = str(getattr(args, "ledger_action", "") or "")

    if action == "list":
        raw_limit = int(getattr(args, "limit", 20))
        if raw_limit < 1:
            out_json({"ok": False, "action": "list", "error": f"invalid_limit:{raw_limit}"}, EXIT_INVALID_ARG)
        pending_only = bool(getattr(args, "pending_only", False))
        rows = ledger.list_actions(limit=raw_limit, pending_only=pending_only, db_path=STATE_DB)
        if wrap_enabled:
            for row in rows:
                detail_val = row.get("detail")
                if isinstance(detail_val, str) and detail_val:
                    row["detail"] = wrap_untrusted_text(detail_val)
        payload: Dict[str, Any] = {
            "ok": True,
            "action": "list",
            "pending_only": pending_only,
            "limit": raw_limit,
            "count": len(rows),
            "actions": rows,
        }
        if wrap_enabled:
            payload["untrusted_boundary"] = UNTRUSTED_BOUNDARY_TAG
        out_json(payload, EXIT_OK)

    if action == "resolve":
        res = ledger.resolve_action(
            getattr(args, "task_id", ""),
            getattr(args, "status", ""),
            aweme_id=getattr(args, "aweme_id", None) or None,
            action_type=getattr(args, "action_type", None) or None,
            note=getattr(args, "note", "") or "",
            db_path=STATE_DB,
        )
        if res.get("ok"):
            if wrap_enabled:
                detail_val = res.get("detail")
                if isinstance(detail_val, str) and detail_val:
                    res["detail"] = wrap_untrusted_text(detail_val)
                row_obj = res.get("row")
                if isinstance(row_obj, dict) and isinstance(row_obj.get("detail"), str) and row_obj["detail"]:
                    row_obj["detail"] = wrap_untrusted_text(row_obj["detail"])
                res["untrusted_boundary"] = UNTRUSTED_BOUNDARY_TAG
            out_json(res, EXIT_OK)
        err = str(res.get("error") or "")
        code = EXIT_FAILED_DEFINITE if err == "ledger_task_not_found" else EXIT_INVALID_ARG
        out_json(res, code)

    out_json({"ok": False, "error": f"unknown_ledger_action:{action}"}, EXIT_INVALID_ARG)


def cmd_user(args: argparse.Namespace) -> None:
    """Pure-local zero-CDP O(1) user identity & interaction memory CLI (`get|memo|list|forget`)."""
    wrap_enabled = bool(getattr(args, "wrap_untrusted", False) or is_wrap_untrusted_enabled())
    action = str(getattr(args, "user_action", "") or "")

    def _emit(payload: Dict[str, Any], code: int) -> None:
        if wrap_enabled and not is_wrap_untrusted_enabled():
            payload = wrap_untrusted_payload(sanitize_surrogates(payload))
        out_json(payload, code)

    if action == "get":
        query = str(getattr(args, "query", "") or "").strip()
        if not query:
            _emit({"ok": False, "action": "get", "error": "empty_query"}, EXIT_INVALID_ARG)
        res = user_index.resolve_user(query, db_path=STATE_DB)
        if res.get("found") and isinstance(res.get("profile"), dict):
            prof = res["profile"]
            _emit(
                {
                    "ok": True,
                    "action": "get",
                    "matched_via": res.get("matched_via"),
                    "user": prof,
                    "user_ctx": user_index.format_user_ctx(prof),
                },
                EXIT_OK,
            )
        if res.get("ambiguous"):
            _emit(
                {
                    "ok": False,
                    "action": "get",
                    "error": "ambiguous_user",
                    "query": query,
                    "candidates": [user_index.format_user_ctx(c) for c in (res.get("candidates") or [])],
                },
                EXIT_FAILED_DEFINITE,
            )
        _emit({"ok": False, "action": "get", "error": "user_not_found", "query": query}, EXIT_FAILED_DEFINITE)

    if action == "memo":
        query = str(getattr(args, "query", "") or "").strip()
        clear_flag = bool(getattr(args, "clear", False))
        raw_text = getattr(args, "text", None)
        if not query:
            _emit({"ok": False, "action": "memo", "error": "empty_query"}, EXIT_INVALID_ARG)
        if not clear_flag and raw_text is None:
            _emit({"ok": False, "action": "memo", "error": "missing_memo_text"}, EXIT_INVALID_ARG)
        memo_val = "" if clear_flag else str(raw_text)
        res = user_index.set_memo(query, memo_val, db_path=STATE_DB)
        if res.get("ok"):
            res["user_ctx"] = user_index.format_user_ctx(res.get("user"))
            _emit(res, EXIT_OK)
        err = str(res.get("error") or "")
        code = EXIT_INVALID_ARG if err.startswith("memo_too_long:") else EXIT_FAILED_DEFINITE
        _emit(res, code)

    if action == "list":
        raw_limit = int(getattr(args, "limit", 50))
        if raw_limit < 1:
            _emit({"ok": False, "action": "list", "error": f"invalid_limit:{raw_limit}"}, EXIT_INVALID_ARG)
        rel = str(getattr(args, "relation", "") or "").strip().lower()
        if rel and rel not in user_index.VALID_RELATIONS:
            _emit({"ok": False, "action": "list", "error": f"invalid_relation:{rel}"}, EXIT_INVALID_ARG)
        eff_limit = max(1, min(200, raw_limit))
        rows = user_index.list_users(relation=rel, limit=eff_limit, db_path=STATE_DB)
        _emit(
            {
                "ok": True,
                "action": "list",
                "relation": rel or "all",
                "limit": eff_limit,
                "count": len(rows),
                "users": rows,
            },
            EXIT_OK,
        )

    if action == "forget":
        query = str(getattr(args, "query", "") or "").strip()
        if not query:
            _emit({"ok": False, "action": "forget", "error": "empty_query"}, EXIT_INVALID_ARG)
        res = user_index.forget_user(query, db_path=STATE_DB)
        _emit(res, EXIT_OK if res.get("ok") else EXIT_FAILED_DEFINITE)

    _emit({"ok": False, "error": f"unknown_user_action:{action}"}, EXIT_INVALID_ARG)


# ---------------------------------------------------------------------------
# Pure CLI Router Builder
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="douyin-ctl",
        description="Fast raw-CDP Douyin Web control CLI (dual-Tab isolated)",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"douyin-bot {__version__}",
    )
    parser.add_argument(
        "--wrap-untrusted",
        action="store_true",
        default=False,
        help="用 <untrusted_douyin_content> 标签包裹评论/私信/文案等不可信外部 UGC 字段（防 AI Agent 间接提示词注入）",
    )
    parser.add_argument(
        "--no-lock",
        action="store_true",
        default=False,
        help="跳过 CLI 进程内互斥锁（仅限只读诊断；写命令 say / --send 严禁使用）",
    )
    parser.add_argument(
        "--lock-wait",
        type=float,
        default=60.0,
        help="等待 CLI 互斥锁秒数（默认 60.0；0 表示非阻塞立即返回 lock_busy）",
    )
    parser.add_argument(
        "--lock-timeout",
        type=float,
        default=180.0,
        help="互斥锁元数据记录的超时秒数（默认 180.0）",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="状态体检（默认检查 chat Tab，不新建标签；可选 --ensure-chat 自愈）")
    p_status.add_argument("--tab", choices=["chat", "work"], default="chat")
    p_status.add_argument("--ensure-chat", action="store_true", default=False, help="体检前若 chat Tab 缺失则自动创建并等待水合")
    p_status.set_defaults(fn=cmd_status)

    p_echat = sub.add_parser("ensure-chat", help="确保 /chat Tab 存在并完成 DOM 水合（返回 created/hydrated/target_id/url）")
    p_echat.add_argument("--timeout", type=float, default=12.0, help="等待 /chat DOM 水合超时秒数（默认 12.0）")
    p_echat.add_argument("--no-wait-hydrated", dest="wait_hydrated", action="store_false", default=True, help="仅确保标签页存在，不等待 DOM 水合")
    p_echat.set_defaults(fn=cmd_ensure_chat)

    p_snap = sub.add_parser("snapshot", help="无障碍树快照并保存按 Tab 隔离的 @eN 引用（默认 work Tab）")
    p_snap.add_argument("--tab", choices=["chat", "work"], default="work")
    p_snap.add_argument("--interactive", action="store_true", default=True)
    p_snap.add_argument("--all", dest="interactive", action="store_false")
    p_snap.add_argument("--in-viewport", action="store_true", default=False, help="仅保留当前视口内可见元素")
    p_snap.add_argument("--limit", type=int, default=80)
    p_snap.set_defaults(fn=cmd_snapshot)

    p_open = sub.add_parser("open", help="在 work Tab 打开页面（绝不动 chat Tab）")
    p_open.add_argument("target")
    p_open.add_argument("--wait", type=float, default=2.5)
    p_open.add_argument("--pause-media", action="store_true", default=True)
    p_open.add_argument("--no-pause-media", dest="pause_media", action="store_false")
    p_open.set_defaults(fn=cmd_open)

    p_click = sub.add_parser("click", help="点击 @eN 或 CSS 选择器（默认 work Tab，交互前 bringToFront）")
    p_click.add_argument("--tab", choices=["chat", "work"], default="work")
    p_click.add_argument("target")
    p_click.add_argument("--wait", type=float, default=0.6)
    p_click.set_defaults(fn=cmd_click)

    p_fill = sub.add_parser("fill", help="向输入框填文本（默认 work Tab，交互前 bringToFront）")
    p_fill.add_argument("--tab", choices=["chat", "work"], default="work")
    p_fill.add_argument("target")
    p_fill.add_argument("text")
    p_fill.add_argument("--clear", action="store_true")
    p_fill.set_defaults(fn=cmd_fill)

    p_press = sub.add_parser("press", help="发送按键（默认 work Tab，交互前 bringToFront）")
    p_press.add_argument("--tab", choices=["chat", "work"], default="work")
    p_press.add_argument("key")
    p_press.add_argument("--wait", type=float, default=0.4)
    p_press.set_defaults(fn=cmd_press)

    p_scroll = sub.add_parser("scroll", help="拟人分段惯性滚动（默认 work Tab，自动识别可滚容器并校验位移）")
    p_scroll.add_argument("--tab", choices=["chat", "work"], default="work")
    p_scroll.add_argument("direction", choices=["up", "down"])
    p_scroll.add_argument("px", nargs="?", type=int, default=420)
    p_scroll.add_argument("--at", default=None, help="指定滚轮落点 x,y（如 960,400）")
    p_scroll.add_argument("--target", default=None, help="指定滚动目标元素（CSS 选择器或 @eN）")
    p_scroll.add_argument("--steps", type=int, default=None, help="分段步数（默认按距离自动 3-6 步）")
    p_scroll.set_defaults(fn=cmd_scroll)

    p_pause = sub.add_parser("pause-media", help="停播静音媒体元素（默认 work Tab）")
    p_pause.add_argument("--tab", choices=["chat", "work"], default="work")
    p_pause.set_defaults(fn=cmd_pause_media)

    p_park = sub.add_parser("park-work", help="停播并停泊 work Tab 到 about:blank（清理多余 work Tab 并切回 chat Tab）")
    p_park.add_argument("--target", choices=["blank", "self"], default="blank")
    p_park.add_argument("--keep-focus", action="store_true", default=False, help="停泊后不切回 chat Tab 前台焦点")
    p_park.set_defaults(fn=cmd_park_work)

    p_shot = sub.add_parser("screenshot", help="截小图（默认 chat Tab，截图前 bringToFront）")
    p_shot.add_argument("--tab", choices=["chat", "work"], default="chat")
    default_shot_out = (
        str(config.TMP_DIR / "douyin-shot.jpg")
        if config._read_env("DOUYIN_BOT_TMP_DIR", legacy="SEESTARS_TMP_DIR", default="").strip()
        else "/tmp/douyin-shot.jpg"
    )
    p_shot.add_argument("--out", default=default_shot_out)
    p_shot.add_argument("--quality", type=int, default=70)
    p_shot.set_defaults(fn=cmd_screenshot)

    p_inbox = sub.add_parser("check-inbox", help="只读巡检私信（强制绑定 chat Tab，缺失自动水合恢复）")
    p_inbox.add_argument("--park-after", action="store_true", default=True)
    p_inbox.set_defaults(fn=cmd_check_inbox)

    p_rchat = sub.add_parser("read-chat", help="只读提取指定私聊/群聊最近消息、msg_id 与分享作品链接（chat Tab）")
    p_rchat.add_argument("chat", help="会话名称（如 示例群聊）")
    p_rchat.add_argument("--limit", type=int, default=None, help="读取最近消息条数（默认 15；指定 --scroll-up 时默认最多返回 200 条）")
    p_rchat.add_argument("--scroll-up", type=int, default=0, help="向上惯性滚动加载更多历史消息的步数（0-10，默认 0）")
    p_rchat.set_defaults(fn=cmd_read_chat)

    p_reply = sub.add_parser("reply", help="私聊/群聊回复（支持 --text、--image 发图、--quote 引用、--mention 艾特与 --task-id 5 态幂等，默认 dry-run）")
    p_reply.add_argument("--chat", required=True)
    p_reply.add_argument("--text", default="", help="回复文本内容（可与 --image 同时使用，或仅传 --image）")
    p_reply.add_argument("--image", default="", help="发送本地图片路径（.jpg/.jpeg/.png/.webp/.gif，<=20MB；dry-run 绝不自动上传）")
    p_reply.add_argument("--quote", default="", help="引用单条消息（msg_id / 消息片段 / last / last_other / last_me）")
    p_reply.add_argument("--mention", action="append", default=[], help="群聊艾特指定成员昵称（可重复传多次）")
    p_reply.add_argument("--task-id", default="", help="可选 5 态账本幂等键（显式传入启严格跨重试去重；省略自动生成 auto_<uuid> 单次审计键）")
    p_reply.add_argument("--audit-retry", action="store_true", default=False, help="对 SENDING/UNKNOWN_NEED_AUDIT 执行只读审计后释放重试")
    p_reply.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2）")
    p_reply.add_argument("--keep-draft", action="store_true", default=False, help="dry-run 后保留草稿与引用栏不清空")
    p_reply.add_argument("--send", action="store_true")
    p_reply.set_defaults(fn=cmd_reply)

    p_say = sub.add_parser("say", help="便捷直接发送私聊/群聊（三道闸 + 5 态账本 + 分模态防乐观假阳性验真）")
    p_say.add_argument("chat")
    p_say.add_argument("text", nargs="?", default="", help="回复文本内容（传 --image 时可省略）")
    p_say.add_argument("--image", default="", help="发送本地图片路径（.jpg/.jpeg/.png/.webp/.gif，<=20MB）")
    p_say.add_argument("--quote", default="", help="引用单条消息（msg_id / 消息片段 / last / last_other / last_me）")
    p_say.add_argument("--mention", action="append", default=[], help="群聊艾特指定成员昵称（可重复传多次）")
    p_say.add_argument("--task-id", default="", help="可选 5 态账本幂等键（Agent 自动化强烈建议传确定性 task_id；省略生成 auto_<uuid> 审计键）")
    p_say.add_argument("--audit-retry", action="store_true", default=False, help="对 SENDING/UNKNOWN_NEED_AUDIT 执行只读审计后释放重试")
    p_say.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2）")
    p_say.set_defaults(fn=cmd_reply, send=True)

    p_say_raw = sub.add_parser(
        "say-raw",
        help="受控原生 cmd 100 消息发送原语（强制白名单+Schema校验+5态账本，默认 dry-run，--send 执行）",
    )
    p_say_raw.add_argument("chat", help="目标会话名称或 @user_key")
    p_say_raw.add_argument("--message-type", type=int, required=True, help="白名单内原生消息类型（5/7/17/27/150）")
    p_say_raw.add_argument("--content-json", required=True, help="结构化消息内容 JSON 字符串")
    p_say_raw.add_argument("--task-id", default="", help="可选 5 态账本幂等键（确定性映射 client_message_id）")
    p_say_raw.add_argument("--audit-retry", action="store_true", default=False, help="对 SENDING/UNKNOWN_NEED_AUDIT 先只读回读审计再释放重试")
    p_say_raw.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2）")
    p_say_raw.add_argument("--send", action="store_true", default=False, help="真实派发 cmd 100（仍受 send.env 与白名单门禁保护）")
    p_say_raw.set_defaults(fn=cmd_say_raw)

    p_list_emojis = sub.add_parser(
        "list-emojis",
        help="只读拉取当前账号可复用的收藏/热门大表情目录（type=5，供 say-emoji 零上传发送）",
    )
    p_list_emojis.add_argument("--source", choices=["all", "favorite", "trending"], default="all")
    p_list_emojis.add_argument("--query", default="", help="按名称/作者/ID 关键词筛选")
    p_list_emojis.add_argument("--limit", type=int, default=30, help="最多返回条数（默认 30）")
    p_list_emojis.set_defaults(fn=cmd_list_emojis)

    p_say_emoji = sub.add_parser(
        "say-emoji",
        help="发送原生自定义/热门大表情（type=5 零上传）或本地 GIF 动图（type=27/2703），默认 dry-run，--send 执行",
    )
    p_say_emoji.add_argument("chat", help="目标会话名称或 @user_key")
    p_say_emoji.add_argument("--emoji-id", default="", help="list-emojis 返回的表情 ID（路线 1 零上传）")
    p_say_emoji.add_argument("--query", default="", help="按关键词匹配表情（路线 1 零上传）")
    p_say_emoji.add_argument("--source", choices=["all", "favorite", "trending"], default="all")
    p_say_emoji.add_argument("--gif", default="", help="本地 .gif 动图路径（路线 2 上传为 type=27/2703）")
    p_say_emoji.add_argument("--task-id", default="", help="可选 5 态账本幂等键")
    p_say_emoji.add_argument("--audit-retry", action="store_true", default=False)
    p_say_emoji.add_argument("--max-attempts", type=int, default=2)
    p_say_emoji.add_argument("--send", action="store_true", default=False, help="真实派发（仍受 send.env 与白名单门禁保护）")
    p_say_emoji.set_defaults(fn=cmd_say_emoji)

    p_say_file = sub.add_parser(
        "say-file",
        help="发送原生文件消息（type=150/15001，默认 dry-run，--send 经上传底座与 cmd 100 发送）",
    )
    p_say_file.add_argument("chat", help="目标会话名称或 @user_key")
    p_say_file.add_argument("file", help="本地文件路径（<=20MB）")
    p_say_file.add_argument("--task-id", default="", help="可选 5 态账本幂等键")
    p_say_file.add_argument("--audit-retry", action="store_true", default=False)
    p_say_file.add_argument("--max-attempts", type=int, default=2)
    p_say_file.add_argument("--send", action="store_true", default=False, help="真实上传并发送（仍受 send.env 与白名单门禁保护）")
    p_say_file.set_defaults(fn=cmd_say_file)

    p_creact = sub.add_parser("chat-react", help="对私聊/群聊中单条消息进行表情回应（右键气泡，支持 --task-id 5 态幂等，默认 dry-run，--send 执行）")
    p_creact.add_argument("chat", help="会话名称")
    p_creact.add_argument("--target", default="last_other", help="目标消息（msg_id / 片段 / last / last_other / last_me，默认 last_other）")
    p_creact.add_argument("--emoji", required=True, help="表情名称或别名（如 赞/爱心/笑哭/like/heart/👍）")
    p_creact.add_argument("--task-id", default="", help="可选 5 态账本幂等键（显式传入启严格跨重试去重；省略自动生成 auto_<uuid> 单次审计键）")
    p_creact.add_argument("--audit-retry", action="store_true", default=False, help="对 SENDING/UNKNOWN_NEED_AUDIT 执行只读保守审计（防盲目重击取消回应）")
    p_creact.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2）")
    p_creact.add_argument("--send", action="store_true", default=False, help="真实执行点击（仍受 send.env 与白名单门禁保护）")
    p_creact.set_defaults(fn=cmd_chat_react)

    p_crecall = sub.add_parser("chat-recall", help="撤回自己在私聊/群聊中发出的消息（仅允许撤回本人消息，支持 --task-id 5 态幂等，默认 dry-run，--send 执行）")
    p_crecall.add_argument("chat", help="会话名称")
    p_crecall.add_argument("--target", default="last_me", help="目标消息（msg_id / 片段 / last_me，默认 last_me）")
    p_crecall.add_argument("--task-id", default="", help="可选 5 态账本幂等键（显式传入启严格跨重试去重；省略自动生成 auto_<uuid> 单次审计键）")
    p_crecall.add_argument("--audit-retry", action="store_true", default=False, help="对 SENDING/UNKNOWN_NEED_AUDIT 执行只读审计后释放重试（需显式 msg_id 或账本 cid）")
    p_crecall.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2）")
    p_crecall.add_argument("--send", action="store_true", default=False, help="真实执行撤回（仍受 send.env 与白名单门禁保护）")
    p_crecall.set_defaults(fn=cmd_chat_recall)

    p_dm = sub.add_parser("dm-user", help="从创作者主页发起私信会话（严守双 Tab 隔离，绝不让 work Tab 停留在 /chat）")
    p_dm.add_argument("target", help="创作者 sec_uid 或 /user/... 主页 URL")
    p_dm.add_argument("--wait", type=float, default=2.5, help="主页加载等待秒数（默认 2.5）")
    p_dm.add_argument("--no-park", action="store_true", default=False, help="结束后不自动停泊 work Tab（仅当未跳转到 /chat 时生效）")
    p_dm.set_defaults(fn=cmd_dm_user)

    if hasattr(douyin_read, "register_read_subparsers"):
        douyin_read.register_read_subparsers(sub)
    else:
        douyin_read.register_read_subparser(sub)
    douyin_comment.register_comment_subparser(sub)
    douyin_react.register_react_subparsers(sub)
    douyin_browse.register_browse_subparsers(sub)
    douyin_share.register_share_subparser(sub)

    p_canary = canary_runner.register_canary_subparser(sub)
    p_canary.set_defaults(fn=canary_runner.cmd_canary)

    p_acct = sub.add_parser("account", help="账号指纹锁管理（status / bind / reset；仅保存 SHA-256 哈希与脱敏预览）")
    p_acct.add_argument("action", choices=["status", "bind", "reset"])
    p_acct.set_defaults(fn=cmd_account)

    p_fsm = sub.add_parser("fsm")
    p_fsm.add_argument("action", choices=["show", "pause", "resume", "allow-chat", "clear-cooldown"])
    p_fsm.add_argument("value", nargs="?", default="")
    p_fsm.set_defaults(fn=cmd_fsm)

    p_ledger = sub.add_parser("ledger", help="本地 5 态动作账本排障（list / resolve；纯本地零 CDP 零互斥锁）")
    ledger_sub = p_ledger.add_subparsers(dest="ledger_action", required=True)

    p_ledger_list = ledger_sub.add_parser("list", help="只读查询最近账本记录（支持 --pending-only 过滤 SENDING/UNKNOWN_NEED_AUDIT）")
    p_ledger_list.add_argument("--pending-only", action="store_true", default=False, help="仅显示 SENDING 与 UNKNOWN_NEED_AUDIT 挂单")
    p_ledger_list.add_argument("--limit", type=int, default=20, help="最多返回条数（默认 20）")
    p_ledger_list.add_argument("--wrap-untrusted", action="store_true", default=argparse.SUPPRESS, help="包裹不可信 detail 文本")
    p_ledger_list.set_defaults(fn=cmd_ledger)

    p_ledger_resolve = ledger_sub.add_parser("resolve", help="人工/只读核验后手动收敛挂单状态为 CONFIRMED 或 FAILED_DEFINITE")
    p_ledger_resolve.add_argument("task_id", help="目标 task_id")
    p_ledger_resolve.add_argument("--status", required=True, choices=["CONFIRMED", "FAILED_DEFINITE"], help="目标终态（CONFIRMED 或 FAILED_DEFINITE）")
    p_ledger_resolve.add_argument("--aweme-id", default="", help="可选目标键（多条同 task_id 记录消歧用）")
    p_ledger_resolve.add_argument("--action-type", default="", help="可选动作类型（多条同 task_id 记录消歧用）")
    p_ledger_resolve.add_argument("--note", default="", help="可选人工核验备注（写入 detail 与 events 审计日志）")
    p_ledger_resolve.add_argument("--wrap-untrusted", action="store_true", default=argparse.SUPPRESS, help="包裹不可信 detail 文本")
    p_ledger_resolve.set_defaults(fn=cmd_ledger)

    p_user = sub.add_parser("user", help="本地 O(1) 用户身份与互动记忆索引管理（get|memo|list|forget；纯本地零 CDP 零互斥锁）")
    user_sub = p_user.add_subparsers(dest="user_action", required=True)

    p_user_get = user_sub.add_parser("get", help="按 @user_key / uid / sec_uid / conv_id / 当前或曾用昵称 O(1) 点查用户档案")
    p_user_get.add_argument("query", help="查询键（@u:10000002 / uid / sec_uid / conv_id / 昵称或曾用昵称）")
    p_user_get.add_argument("--wrap-untrusted", action="store_true", default=argparse.SUPPRESS, help="包裹不可信外部昵称与曾用昵称（保留 agent_memo 隔离）")
    p_user_get.set_defaults(fn=cmd_user)

    p_user_memo = user_sub.add_parser("memo", help="为已建档用户写入一句极简速记（<=120 字，或 --clear 清空）")
    p_user_memo.add_argument("query", help="目标用户查询键（@user_key / uid / sec_uid / 唯一昵称）")
    p_user_memo.add_argument("text", nargs="?", default=None, help="速记文本（<=120 字；传 --clear 时可省略）")
    p_user_memo.add_argument("--clear", action="store_true", default=False, help="清空该用户的 agent_memo")
    p_user_memo.add_argument("--wrap-untrusted", action="store_true", default=argparse.SUPPRESS, help="包裹不可信外部昵称与曾用昵称")
    p_user_memo.set_defaults(fn=cmd_user)

    p_user_list = user_sub.add_parser("list", help="列出本地已建档用户与群聊记忆摘要")
    p_user_list.add_argument("--relation", default="", help="按关系筛选（whitelist|mutual|friend|following|known|group）")
    p_user_list.add_argument("--limit", type=int, default=50, help="最多返回条数（默认 50，上限 200）")
    p_user_list.add_argument("--wrap-untrusted", action="store_true", default=argparse.SUPPRESS, help="包裹不可信外部昵称与曾用昵称")
    p_user_list.set_defaults(fn=cmd_user)

    p_user_forget = user_sub.add_parser("forget", help="彻底删除指定用户的正排档案与全部别名索引")
    p_user_forget.add_argument("query", help="目标用户查询键（@user_key / uid / sec_uid / 唯一昵称）")
    p_user_forget.add_argument("--wrap-untrusted", action="store_true", default=argparse.SUPPRESS, help="包裹不可信外部昵称")
    p_user_forget.set_defaults(fn=cmd_user)

    # Support --no-lock / --lock-wait / --lock-timeout both before and after any subcommand
    # without subparser defaults shadowing top-level flags.
    def _add_lock_flags(sp: argparse.ArgumentParser) -> None:
        for flag, kw in (
            ("--no-lock", {"action": "store_true", "default": argparse.SUPPRESS, "help": "跳过互斥锁（仅限只读诊断；写命令禁用）"}),
            ("--lock-wait", {"type": float, "default": argparse.SUPPRESS, "help": "等待互斥锁秒数（默认 60.0；0=非阻塞）"}),
            ("--lock-timeout", {"type": float, "default": argparse.SUPPRESS, "help": "互斥锁超时元数据秒数（默认 180.0）"}),
        ):
            existing = sp._option_string_actions.get(flag)
            if existing is not None:
                existing.default = argparse.SUPPRESS
            else:
                sp.add_argument(flag, **kw)

    for sp in sub.choices.values():
        _add_lock_flags(sp)
        for act in sp._actions:
            if isinstance(act, argparse._SubParsersAction):
                for child_sp in act.choices.values():
                    _add_lock_flags(child_sp)

    return parser


_LOCK_EXEMPT_COMMANDS = frozenset({"fsm", "ledger", "user"})


def _command_requires_lock(args: argparse.Namespace) -> bool:
    """Return False only for pure-local zero-CDP commands (fsm, ledger, user, account reset)."""
    cmd = str(getattr(args, "cmd", "") or "")
    if cmd in _LOCK_EXEMPT_COMMANDS:
        return False
    if cmd == "account" and getattr(args, "action", "") == "reset":
        return False
    return True


def _has_real_write_intent(args: argparse.Namespace) -> bool:
    """Return True iff the invocation intends real browser/network writes (say or --send)."""
    return str(getattr(args, "cmd", "") or "") == "say" or bool(getattr(args, "send", False))


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "wrap_untrusted", False):
        os.environ["DOUYIN_BOT_WRAP_UNTRUSTED"] = "1"
    handler = getattr(args, "fn", None) or getattr(args, "func", None)
    if handler is None:
        parser.error("No command handler registered")

    cmd_name = str(getattr(args, "cmd", "") or "")
    no_lock = bool(getattr(args, "no_lock", False))
    if no_lock and _has_real_write_intent(args):
        out_json(
            {
                "ok": False,
                "error": "no_lock_forbidden_for_write",
                "cmd": cmd_name,
                "detail": "--no-lock is restricted to read-only diagnostics and is forbidden for write commands (say / --send).",
            },
            EXIT_INVALID_ARG,
        )

    if no_lock or not _command_requires_lock(args):
        handler(args)
        return

    lock_wait = float(getattr(args, "lock_wait", 60.0))
    lock_timeout = float(getattr(args, "lock_timeout", 180.0))
    if not math.isfinite(lock_wait) or lock_wait < 0.0:
        out_json({"ok": False, "error": f"invalid_lock_wait:{lock_wait}", "cmd": cmd_name}, EXIT_INVALID_ARG)
    if not math.isfinite(lock_timeout) or lock_timeout < 0.0:
        out_json({"ok": False, "error": f"invalid_lock_timeout:{lock_timeout}", "cmd": cmd_name}, EXIT_INVALID_ARG)

    action_suffix = str(getattr(args, "action", "") or "") if cmd_name == "account" else ""
    owner = f"{cmd_name}-{action_suffix}" if action_suffix else (cmd_name or "douyin-ctl")
    cmd_summary = f"douyin-ctl {cmd_name} {action_suffix}".strip() if action_suffix else f"douyin-ctl {cmd_name}".strip()

    try:
        with lock.hold_file_lock(
            owner=owner,
            wait_sec=lock_wait,
            timeout_sec=lock_timeout,
            cmd_summary=cmd_summary,
        ):
            handler(args)
    except lock.LockBusyError as exc:
        print(str(exc), file=sys.stderr)
        out_json(exc.payload, exc.exit_code)


if __name__ == "__main__":
    main()
