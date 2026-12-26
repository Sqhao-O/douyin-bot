#!/usr/bin/env python3
"""
douyin_bot.features.share.card_share — Atomic share-card workflow (`run_share`) powered by
`WriteWorkflowRunner`, Option A cross-Tab `share_note` follow-up (thin adapter delegating to
`features.chat.actions.send_chat_message`), and CLI subparser registration.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.features import chat as chat_feat
from douyin_bot.features.comment import helpers as comment_helpers
from douyin_bot.features.comment import publish as comment_publish
from douyin_bot.runtime import cdp as cdp_rt
from douyin_bot.runtime import config, db, diag, interact, ledger, safety, user_index
from douyin_bot.runtime.io_contract import (
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_RUNTIME_ERR,
    EXIT_UNKNOWN_AUDIT,
    maybe_prepare_json_output,
    sanitize_surrogates,
)
from douyin_bot.runtime.workflow import WriteWorkflowContext, WriteWorkflowRunner
from .helpers import (
    CDPClient,
    DEFAULT_DRYRUN_SHOT,
    DEFAULT_HEARTBEAT_INTERVAL,
    DEFAULT_SHARE_TIMEOUT,
    NEGATIVE_SHARE_TOAST_RE,
    POPOVER_OPEN_TIMEOUT,
    POSITIVE_SHARE_TOAST_RE,
    SEND_ENV_FILE,
    STATE_DB,
    TRIGGER_MIN_SIZE,
    ShareNetworkCapture,
    _maybe_reexec_with_lock,
    call_js_fn,
    check_recipient_whitelist,
    classify_share_outcome,
    ensure_chat_tab,
    extract_aweme_id,
    get_chat_tab,
    get_work_tab,
    is_chat_url,
    normalize_recipient_name,
    park_work_and_refocus_chat,
    parse_target,
    resolve_share_ledger_key,
    select_share_recipient_candidate,
    validate_share_note,
)
from .popover import (
    capture_share_toast,
    close_share_popover,
    is_share_popover_open,
    locate_and_prepare_share_trigger,
    maybe_handle_secondary_share_modal,
    open_share_popover_via_hover,
    read_share_button_post_state,
    search_recipient_in_popover,
    tag_and_prepare_recipient_share_button,
)

_SHARE_TRIGGER_READY_JS = """(function(args) {
  "use strict";
  const minSz = Number((args && args.min_size) || 16);
  const nodes = Array.from(document.querySelectorAll('[data-e2e="video-share-icon-container"], [data-e2e="video-player-share"]'));
  return nodes.some(el => {
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0.05) return false;
    const r = el.getBoundingClientRect();
    return r.width >= minSz && r.height >= minSz;
  });
})"""

_SELF_HEAL_SCROLL_UP_JS = """(function(args) {
  "use strict";
  const overflow = Number((args && args.overflow) || 100);
  const sc = document.querySelector(".parent-route-container.route-scroll-container");
  const delta = -(overflow + 24.0);
  if (sc && sc.scrollHeight > sc.clientHeight + 4) {
    sc.scrollTop = Math.max(0, sc.scrollTop + delta);
  } else {
    window.scrollBy(0, delta);
  }
  return true;
})"""


class _EnsureChatTabError(RuntimeError):
    def __init__(self, info: Dict[str, Any]) -> None:
        super().__init__(str(info.get("error") or "ensure_chat_tab_failed"))
        self.info = info


def send_share_note_via_chat_tab(
    chat_name: str,
    note_text: str,
    aweme_id: str,
    task_id: str,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
    ledger_recipient: str = "",
) -> Dict[str, Any]:
    """
    Option A follow-up: delegate cross-Tab `--note` delivery directly to
    `features.chat.actions.send_chat_message(..., action_type="share_note")`
    and translate its result into the `send_share_note_via_chat_tab` output contract.
    """
    clean_chat = normalize_recipient_name(chat_name)
    clean_note = str(note_text or "").strip()
    clean_ledger_recipient = normalize_recipient_name(ledger_recipient) if ledger_recipient else clean_chat
    note_lkey = resolve_share_ledger_key(aweme_id, clean_ledger_recipient)
    if not clean_note or not clean_chat:
        return {"ok": False, "sent": False, "note_applied": False, "note_via": "chat_followup", "note_reason": "empty_note_or_chat"}

    def _connect_chat_for_note(bring_to_front: bool = True) -> Tuple[Any, Dict[str, Any]]:
        ensure_info = ensure_chat_tab(wait_hydrated=True, timeout=12.0)
        if not ensure_info.get("ok"):
            raise _EnsureChatTabError(ensure_info)
        chat_tab = get_chat_tab(create_if_missing=False)
        c = CDPClient(
            chat_tab["webSocketDebuggerUrl"],
            timeout=15.0,
            role="chat",
            target_id=chat_tab.get("id", ""),
            tab_url=chat_tab.get("url", ""),
        )
        if bring_to_front:
            c.bring_to_front()
        return c, ensure_info

    def _health_check_for_note(c: Any) -> Dict[str, Any]:
        cs = safety.check_safety(c)
        cur_u = cs.get("url") or str(c.eval_js("location.href") or "")
        return {
            "logged_in": not bool(cs.get("login_expired")),
            "captcha_detected": bool(cs.get("captcha_detected")),
            "url": cur_u,
            "safety": cs,
        }

    try:
        res, code = chat_feat.send_chat_message(
            clean_chat,
            text=clean_note,
            send=True,
            task_id=task_id,
            action_type="share_note",
            custom_target_key=note_lkey,
            enforce_whitelist=False,
            skip_action_gate=True,
            record_cooldown=True,
            fuse_action_type="chat_send",
            db_path=db_path,
            send_env_file=send_env_file,
            connect_chat_fn=_connect_chat_for_note,
            health_check_fn=_health_check_for_note,
            ensure_open_fn=chat_feat.ensure_conversation_open,
        )
    except _EnsureChatTabError as exc:
        return {
            "ok": False, "sent": False, "verified": False, "note_applied": False,
            "note_via": "chat_followup",
            "note_reason": exc.info.get("error") or "ensure_chat_tab_failed",
            "ensure_chat": exc.info,
        }
    except Exception as exc:
        return {
            "ok": False, "sent": False, "verified": False, "note_applied": False,
            "note_via": "chat_followup",
            "note_reason": f"chat_followup_exception:{repr(exc)[:140]}",
            "error": repr(exc)[:200],
            "ledger_target": note_lkey, "ledger_action_type": "share_note",
        }

    if res.get("skipped") and res.get("ledger_status") == ledger.STATUS_CONFIRMED:
        return {
            "ok": True, "already_confirmed": True, "sent": False, "verified": True,
            "note_applied": True, "note_via": "chat_followup",
            "note_reason": "already_confirmed_in_ledger",
            "ledger_target": note_lkey, "ledger_action_type": "share_note",
            "ledger_status": ledger.STATUS_CONFIRMED,
        }

    if code == EXIT_OK and res.get("ok"):
        return {
            "ok": True, "sent": True, "verified": True, "note_applied": True,
            "note_via": "chat_followup", "note_reason": "sent_via_chat_followup",
            "ledger_target": note_lkey, "ledger_action_type": "share_note",
            "ledger_status": ledger.STATUS_CONFIRMED,
            "chat": clean_chat, "found_via": res.get("found_via"),
            "chat_tab_created": bool(res.get("chat_tab_created")),
            "composer_cleared": bool(res.get("composer_cleared")),
            "send_xhrs": res.get("send_xhrs", []),
        }

    if code == EXIT_BLOCKED_GATE:
        return {
            "ok": False, "sent": False, "verified": False, "note_applied": False,
            "note_via": "chat_followup",
            "note_reason": f"chat_followup_blocked:{res.get('error') or 'guard'}",
            "blocked_by": res.get("blocked_by", []),
            "safety_guards": res.get("safety_guards"),
            "ledger_target": note_lkey, "ledger_action_type": "share_note",
        }

    st = res.get("ledger_status")
    sent_flag = bool(res.get("sent"))
    if not sent_flag and st in (ledger.STATUS_SENDING, ledger.STATUS_UNKNOWN_NEED_AUDIT):
        reason = f"note_ledger_blocked:{st}"
    elif code == EXIT_CAPTCHA_OR_AUTH and not sent_flag:
        page_info = res.get("page") or {}
        reason = "chat_captcha_detected" if page_info.get("captcha_detected") else ("chat_login_expired" if page_info else str(res.get("error") or "chat_captcha_detected"))
    else:
        reason = str(res.get("error") or res.get("reason") or "chat_followup_unverified")

    out_err: Dict[str, Any] = {
        "ok": False, "sent": sent_flag, "verified": False, "note_applied": False,
        "note_via": "chat_followup", "note_reason": reason,
        "pause_for_human": bool(code == EXIT_CAPTCHA_OR_AUTH),
        "ledger_target": note_lkey, "ledger_action_type": "share_note",
        "ledger_status": st, "chat": clean_chat,
    }
    for k in ("found_via", "composer_cleared", "send_xhrs", "toast_text", "rate_limited", "cooldown", "chat_open", "diag_screenshot", "diag_bytes", "diag_hint"):
        if k in res:
            out_err[k] = res[k]
    return out_err


def _resolve_target_arg(args: argparse.Namespace) -> str:
    pos_target = getattr(args, "target_pos", None)
    opt_target = getattr(args, "target_opt", None)
    if pos_target and opt_target:
        raise ValueError("duplicate_target_arg:use_either_positional_or_--target")
    target = opt_target if opt_target is not None else (pos_target or "")
    if not target:
        raise ValueError("missing_target")
    return target


def run_share(
    args: argparse.Namespace,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
) -> Tuple[Dict[str, Any], int]:
    """Execute atomic in-app share card workflow via WriteWorkflowRunner + Option A note follow-up."""
    t0 = time.time()
    try:
        raw_target = _resolve_target_arg(args)
        target_url, expected_id, _type_hint = parse_target(raw_target, args.type)
    except ValueError as e:
        return {"ok": False, "action": "share", "error": str(e), "sent": False}, EXIT_INVALID_ARG

    to_norm = normalize_recipient_name((getattr(args, "to", None) or "").strip())
    if not to_norm:
        return {"ok": False, "action": "share", "error": "missing_--to_recipient", "sent": False}, EXIT_INVALID_ARG

    route_info = user_index.resolve_chat_target(to_norm, db_path=db_path)
    if route_info.get("ambiguous"):
        return {
            "ok": False,
            "action": "share",
            "to": to_norm,
            "error": "ambiguous_recipient",
            "ambiguous": True,
            "candidates": route_info.get("candidates") or [],
            "sent": False,
        }, EXIT_FAILED_DEFINITE
    if route_info.get("matched_via") == "user_key_not_found":
        return {
            "ok": False,
            "action": "share",
            "to": to_norm,
            "error": f"user_key_not_found:{to_norm}",
            "sent": False,
        }, EXIT_INVALID_ARG
    search_to = normalize_recipient_name(str(route_info.get("canonical_name") or to_norm)) or to_norm

    note_text = getattr(args, "note", None) or ""
    note_ok, note_err = validate_share_note(note_text, send_env_file=send_env_file)
    if not note_ok:
        return {"ok": False, "action": "share", "error": note_err, "sent": False}, EXIT_INVALID_ARG

    if args.max_attempts < 1 or args.max_attempts > 5:
        return {"ok": False, "action": "share", "error": f"invalid_max_attempts:{args.max_attempts}", "sent": False}, EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", None) or "").strip()
    if want_send and not task_id:
        return {"ok": False, "action": "share", "error": "missing_--task-id_required_for_--send", "sent": False}, EXIT_INVALID_ARG

    dry_blocked_by: List[str] = []
    if not want_send:
        dry_blocked_by.append("--dry-run" if getattr(args, "dry_run", False) else "dry_run_default_missing_--send")
    if not config.is_send_allowed(send_env_file):
        dry_blocked_by.append("send.env_SEESTARS_ALLOW_SEND!=1")
    whitelist_info = check_recipient_whitelist(to_norm, db_path=db_path)
    if not whitelist_info["allowed"]:
        dry_blocked_by.append(f"chat_not_in_whitelist:{to_norm}")

    fsm_initial = db.db_get_state("fsm_state", "IDLE", db_path=db_path)
    initial_lkey = resolve_share_ledger_key(expected_id, to_norm) if expected_id else ""
    dry_precheck: Optional[Dict[str, Any]] = None
    if not want_send and task_id and expected_id:
        existing_dry = ledger.get_action(task_id, initial_lkey, "share", db_path=db_path) if Path(db_path).exists() else None
        dry_precheck = comment_helpers.evaluate_ledger_precheck(existing_dry, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry))

    net = ShareNetworkCapture()
    budget = comment_helpers.ActionBudget(
        timeout_s=float(getattr(args, "timeout", DEFAULT_SHARE_TIMEOUT)),
        heartbeat_s=float(getattr(args, "heartbeat", DEFAULT_HEARTBEAT_INTERVAL)),
    )
    no_park = bool(getattr(args, "no_park", False))
    st: Dict[str, Any] = {
        "aweme_id": expected_id or "",
        "cur_url": "",
        "page_type": "video",
        "playback": {},
        "popover_opened": False,
        "popover_closed": None,
        "trigger_nonce": None,
        "btn_nonce": None,
        "trigger_loc": {},
        "btn_loc": {},
        "matched_row": {},
        "recipient_summary": {},
        "modal_info": {},
    }

    def _open_session(ctx: WriteWorkflowContext) -> Any:
        work_tab = get_work_tab()
        if is_chat_url(work_tab.get("url", "")):
            raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")
        c = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
        c.call("Network.enable", config.NETWORK_ENABLE_PARAMS)
        c.bring_to_front()
        try:
            c.pause_media()
        except Exception:
            pass
        return c

    def _navigate_and_prepare(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        c = ctx.cdp
        reuse_loaded = False
        if getattr(args, "reuse_if_loaded", False) and expected_id:
            try:
                reuse_loaded = extract_aweme_id(str(c.eval_js("location.href", timeout=4.0) or "")) == expected_id
            except Exception:
                reuse_loaded = False
        if hasattr(c, "events") and isinstance(c.events, list):
            c.events.clear()
        if not reuse_loaded:
            c.call("Page.navigate", {"url": target_url}, timeout=20.0)

        hydrate_dl = time.time() + 15.0
        while time.time() < hydrate_dl and not ctx.budget.expired():
            ctx.budget.beat("share_hydrate", f"target={st['aweme_id'] or raw_target} to={to_norm}")
            c.pump_events(0.25)
            net.drain(c)
            try:
                if call_js_fn(c, _SHARE_TRIGGER_READY_JS, args={"min_size": TRIGGER_MIN_SIZE}, timeout=4.0):
                    break
            except RuntimeError as exc:
                if cdp_rt.is_transient_nav_error(exc):
                    time.sleep(0.30)
                    continue
                raise
            if time.time() - t0 > 3.0:
                try:
                    early = safety.check_safety(c)
                    if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                        break
                except RuntimeError as exc:
                    if cdp_rt.is_transient_nav_error(exc):
                        time.sleep(0.30)
                        continue
                    raise
        time.sleep(0.45)
        net.collect(c)

        page_safety: Dict[str, Any] = {}
        for _att in range(4):
            try:
                page_safety = safety.check_safety(c)
                break
            except RuntimeError as exc:
                if cdp_rt.is_transient_nav_error(exc) and _att < 3:
                    time.sleep(0.45)
                    c.pump_events(0.20)
                    net.collect(c)
                    continue
                raise
        ctx.extra["page_safety"] = page_safety
        if page_safety.get("captcha_detected") or page_safety.get("login_expired") or page_safety.get("unavailable"):
            return {"ok": True, "target_key": ctx.target_key or f"pending:{to_norm}"}

        cur_url = page_safety.get("url") or str(c.eval_js("location.href") or "")
        st["cur_url"] = cur_url
        if is_chat_url(cur_url):
            return {"ok": False, "error": "unexpected_redirect_to_chat", "skip_diag": True, "payload": {"url": cur_url}}

        actual_id = extract_aweme_id(cur_url)
        if expected_id:
            if actual_id != expected_id:
                return {
                    "ok": False, "error": "url_aweme_id_drifted", "skip_diag": True,
                    "payload": {"drifted": True, "expected_aweme_id": expected_id, "actual_aweme_id": actual_id, "url": cur_url},
                }
            st["aweme_id"] = expected_id
        else:
            if not actual_id:
                return {"ok": False, "error": "cannot_resolve_aweme_id_from_redirect", "skip_diag": True, "payload": {"url": cur_url}}
            st["aweme_id"] = actual_id

        new_lkey = resolve_share_ledger_key(st["aweme_id"], to_norm)
        if not want_send and task_id and not expected_id:
            ex_row = ledger.get_action(task_id, new_lkey, "share", db_path=db_path) if Path(db_path).exists() else None
            nonlocal dry_precheck
            dry_precheck = comment_helpers.evaluate_ledger_precheck(ex_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry))
        return {"ok": True, "target_key": new_lkey, "payload": {"aweme_id": st["aweme_id"], "url": cur_url}}

    def _safety_check(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        ps = dict(ctx.extra.get("page_safety") or safety.check_safety(ctx.cdp))
        if ps.get("unavailable"):
            ps["error"] = "work_unavailable"
            ps["payload"] = {"url": ps.get("url", "")}
        return ps

    def _locate_and_prepare(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        c = ctx.cdp
        aweme_id = st["aweme_id"]
        st["playback"] = safety.stop_playback(c)
        page_type = comment_publish.detect_page_type(c, detail_info=net.get_detail_for_aweme(aweme_id))
        st["page_type"] = page_type

        trigger_loc = locate_and_prepare_share_trigger(c, page_type=page_type, expected_aweme_id=aweme_id)
        if not trigger_loc.get("found"):
            d = diag.capture_failure_diag(c, "share_trigger_not_found", hint={"aweme_id": aweme_id, "page_type": page_type})
            return {"ok": False, "error": "share_trigger_not_found", "skip_diag": True, "payload": {"page_type": page_type, "url": st["cur_url"], "trigger_locate": trigger_loc, **d}}
        st["trigger_nonce"] = trigger_loc.get("target_nonce")
        st["trigger_loc"] = trigger_loc

        trig_occ = trigger_loc.get("occlusion") or {}
        if not trig_occ.get("ok"):
            occ_s = safety.check_safety(c)
            if trig_occ.get("hit_is_login_or_captcha") or occ_s["captcha_detected"] or occ_s["login_expired"]:
                reason = "occluded_by_login_or_captcha_refused" if trig_occ.get("hit_is_login_or_captcha") else ("captcha_detected" if occ_s["captcha_detected"] else "login_expired")
                db.log_safety_pause(f"share_{reason}", f"aweme={aweme_id}", db_path=ctx.db_path)
                return {"ok": False, "error": reason, "exit_code": EXIT_CAPTCHA_OR_AUTH, "skip_diag": True, "payload": {"trigger_locate": trigger_loc, "safety": occ_s}}
            d = diag.capture_failure_diag(c, "share_trigger_occluded", hint={"aweme_id": aweme_id, "page_type": page_type, "hit_tag": trig_occ.get("hit_tag", "")})
            return {"ok": False, "error": "share_trigger_occluded", "skip_diag": True, "payload": {"page_type": page_type, "trigger_locate": trigger_loc, **d}}

        pop_open = open_share_popover_via_hover(c, net, trigger_loc, timeout=POPOVER_OPEN_TIMEOUT, budget=ctx.budget)
        st["popover_opened"] = bool(pop_open.get("open"))
        if not st["popover_opened"]:
            pop_s = safety.check_safety(c)
            if pop_s["captcha_detected"] or pop_s["login_expired"]:
                reason = "captcha_detected" if pop_s["captcha_detected"] else "login_expired"
                db.log_safety_pause(f"share_hover_{reason}", f"aweme={aweme_id}", db_path=ctx.db_path)
                return {"ok": False, "error": reason, "exit_code": EXIT_CAPTCHA_OR_AUTH, "skip_diag": True, "payload": {"safety": pop_s}}
            d = diag.capture_failure_diag(c, "share_popover_not_mounted", hint={"aweme_id": aweme_id, "page_type": page_type})
            return {"ok": False, "error": "share_popover_not_mounted", "skip_diag": True, "payload": {"page_type": page_type, "trigger_locate": trigger_loc, **d}}

        if (pop_open.get("clipping") or {}).get("clipped_top") and page_type != "note":
            overflow = float((pop_open.get("clipping") or {}).get("top_overflow_px") or 100.0)
            close_share_popover(c, timeout=1.0)
            st["popover_opened"] = False
            call_js_fn(c, _SELF_HEAL_SCROLL_UP_JS, args={"overflow": overflow}, timeout=4.0)
            time.sleep(0.25)
            interact.clear_element_tag(c, st["trigger_nonce"])
            st["trigger_nonce"] = None
            trigger_loc = locate_and_prepare_share_trigger(c, page_type=page_type, expected_aweme_id=aweme_id)
            st["trigger_loc"] = trigger_loc
            if trigger_loc.get("found"):
                st["trigger_nonce"] = trigger_loc.get("target_nonce")
                pop_open = open_share_popover_via_hover(c, net, trigger_loc, timeout=POPOVER_OPEN_TIMEOUT, budget=ctx.budget)
                st["popover_opened"] = bool(pop_open.get("open"))
            if not st["popover_opened"]:
                d = diag.capture_failure_diag(c, "share_popover_not_mounted_after_reposition", hint={"aweme_id": aweme_id, "page_type": page_type})
                return {"ok": False, "error": "share_popover_not_mounted", "skip_diag": True, "payload": {"page_type": page_type, "trigger_locate": {k: v for k, v in trigger_loc.items() if k != "target_nonce"}, **d}}

        popover_snap = pop_open.get("snapshot") or {}
        found_via = "initial_list"
        expected_uid = str(route_info.get("uid") or "").strip()
        match_res = select_share_recipient_candidate(
            popover_snap.get("rows") or [], search_to, expected_uid=expected_uid
        )
        if not match_res.get("found") and not (match_res.get("ambiguous") and match_res.get("match_type") is not None):
            found_via = "search"
            search_kwargs: Dict[str, Any] = {"timeout": 2.5}
            if expected_uid:
                search_kwargs["expected_uid"] = expected_uid
            search_res = search_recipient_in_popover(c, net, search_to, **search_kwargs)
            if not search_res.get("ok"):
                d = diag.capture_failure_diag(c, "share_search_failed", hint={"aweme_id": aweme_id, "to": search_to, "err": search_res.get("error", "")})
                return {"ok": False, "error": search_res.get("error") or "share_search_failed", "skip_diag": True, "payload": {"page_type": page_type, "popover_clipping": pop_open.get("clipping"), "search": search_res, **d}}
            popover_snap = search_res.get("snapshot") or popover_snap
            match_res = search_res.get("match") or match_res

        if not match_res.get("found"):
            err_name = "ambiguous_recipient" if match_res.get("ambiguous") else "recipient_not_found"
            d = diag.capture_failure_diag(c, err_name, hint={"aweme_id": aweme_id, "to": search_to, "candidates": match_res.get("candidates", [])[:4]})
            return {
                "ok": False, "error": err_name, "skip_diag": True,
                "payload": {"reason": match_res.get("reason"), "candidates": match_res.get("candidates", []), "found_via": found_via, "page_type": page_type, "popover_clipping": pop_open.get("clipping"), **d},
            }

        matched_row = match_res["matched"]
        recipient_summary = {
            "name": matched_row.get("name"), "match_type": match_res.get("match_type"), "found_via": found_via,
            "is_group": matched_row.get("is_group"), "button_text": matched_row.get("button_text"),
            "already_shared": bool(matched_row.get("already_shared")),
        }
        st["matched_row"] = matched_row
        st["recipient_summary"] = recipient_summary

        btn_loc = tag_and_prepare_recipient_share_button(c, matched_row)
        if not btn_loc.get("found"):
            d = diag.capture_failure_diag(c, "share_button_not_found", hint={"aweme_id": aweme_id, "to": to_norm})
            return {"ok": False, "error": "share_button_not_found", "skip_diag": True, "payload": {"reason": btn_loc.get("reason"), "recipient": recipient_summary, **d}}
        st["btn_nonce"] = btn_loc.get("target_nonce")
        st["btn_loc"] = btn_loc

        btn_occ = btn_loc.get("occlusion") or {}
        if not btn_occ.get("ok"):
            occ_s = safety.check_safety(c)
            if btn_occ.get("hit_is_login_or_captcha") or occ_s["captcha_detected"] or occ_s["login_expired"]:
                reason = "occluded_by_login_or_captcha_refused" if btn_occ.get("hit_is_login_or_captcha") else ("captcha_detected" if occ_s["captcha_detected"] else "login_expired")
                db.log_safety_pause(f"share_btn_{reason}", f"aweme={aweme_id} to={to_norm}", db_path=ctx.db_path)
                return {"ok": False, "error": reason, "exit_code": EXIT_CAPTCHA_OR_AUTH, "skip_diag": True, "payload": {"recipient": recipient_summary, "button_locate": btn_loc, "safety": occ_s}}
            d = diag.capture_failure_diag(c, "share_button_occluded", hint={"aweme_id": aweme_id, "to": to_norm, "hit_tag": btn_occ.get("hit_tag", "")})
            return {"ok": False, "error": "share_button_occluded", "skip_diag": True, "payload": {"recipient": recipient_summary, "button_locate": btn_loc, **d}}

        if ctx.dry_run:
            shot_info = None
            shot_arg = getattr(args, "screenshot", DEFAULT_DRYRUN_SHOT)
            if shot_arg and str(shot_arg).lower() != "none":
                c.bring_to_front()
                time.sleep(0.08)
                shot_info = c.capture_jpeg(Path(shot_arg), quality=75)
            close_info = close_share_popover(c)
            st["popover_closed"] = bool(close_info["closed"])
            has_note_input = bool(popover_snap.get("has_note_input"))
            note_via = None if not note_text else ("share_modal" if has_note_input else "chat_followup")
            note_reason = "no_note_provided" if not note_text else ("dry_run_not_sent" if has_note_input else "dry_run_would_send_via_chat_followup")
            cur_url_end = str(c.eval_js("location.href") or "")
            return {
                "ok": True,
                "payload": {
                    "clicked": False, "would_click": not bool(btn_loc.get("already_shared")),
                    "blocked_by": dry_blocked_by, "whitelist": whitelist_info,
                    "ledger_target": ctx.target_key, "ledger_action_type": "share", "ledger_precheck": dry_precheck,
                    "page_type": page_type, "url": cur_url_end, "drifted": extract_aweme_id(cur_url_end) != aweme_id,
                    "playback": st["playback"],
                    "trigger_locate": {k: v for k, v in trigger_loc.items() if k != "target_nonce"},
                    "popover": {
                        "open": True, "clipping": pop_open.get("clipping"),
                        "spotlight_xhr_captured": pop_open.get("spotlight_xhr_captured"),
                        "has_note_input": has_note_input, "row_count": popover_snap.get("row_count", 0),
                        "closed": st["popover_closed"],
                    },
                    "popover_closed": st["popover_closed"],
                    "recipient": recipient_summary,
                    "button_locate": {k: v for k, v in btn_loc.items() if k != "target_nonce"},
                    "note_requested": note_text or None, "note_applied": False, "note_via": note_via,
                    "note_reason": note_reason, "screenshot": shot_info,
                },
            }

        if btn_loc.get("already_shared"):
            close_info = close_share_popover(c)
            st["popover_closed"] = bool(close_info["closed"])
            return {
                "ok": True, "already_satisfied": True, "detail": "already_shared_in_popover",
                "payload": {
                    "status": "already", "already": True, "clicked": False,
                    "ledger_target": ctx.target_key, "ledger_action_type": "share",
                    "recipient": recipient_summary, "popover_closed": st["popover_closed"],
                },
            }
        return {"ok": True}

    def _dispatch(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        c = ctx.cdp
        aweme_id = st["aweme_id"]
        time.sleep(random.uniform(0.25, 0.55))
        pre_s = safety.check_safety(c)
        if pre_s["captcha_detected"] or pre_s["login_expired"]:
            reason = "captcha_before_click" if pre_s["captcha_detected"] else "login_expired_before_click"
            db.log_safety_pause(f"share_{reason}", f"aweme={aweme_id} to={to_norm}", db_path=ctx.db_path)
            return {
                "dispatched": False, "error": reason, "exit_code": EXIT_CAPTCHA_OR_AUTH, "skip_diag": True,
                "payload": {"clicked": False, "claim": ctx.extra.get("claim_result"), "safety": pre_s},
            }
        cur_url_pre = pre_s["url"] or str(c.eval_js("location.href") or "")
        if extract_aweme_id(cur_url_pre) != aweme_id:
            return {
                "dispatched": False, "error": "url_aweme_id_drifted", "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                "payload": {
                    "clicked": False, "drifted": True, "expected_aweme_id": aweme_id,
                    "actual_aweme_id": extract_aweme_id(cur_url_pre), "url": cur_url_pre,
                    "claim": ctx.extra.get("claim_result"),
                },
            }

        if hasattr(c, "events") and isinstance(c.events, list):
            c.events.clear()
        net.reset_send()
        c.bring_to_front()
        time.sleep(0.05)
        bpt = st["btn_loc"]["click_point"]
        btn_uid = str(st["btn_loc"].get("data_userid") or st["matched_row"].get("data_userid") or st["matched_row"].get("uid") or "").strip()
        matched_name = str(st["matched_row"].get("name") or to_norm)
        click_ts = time.time()
        ctx.dispatched = True
        c.human_click(bpt["x"], bpt["y"])
        return {"dispatched": True, "click_ts": click_ts, "btn_uid": btn_uid, "matched_name": matched_name}

    def _verify(ctx: WriteWorkflowContext, disp: Dict[str, Any]) -> Dict[str, Any]:
        c = ctx.cdp
        aweme_id = st["aweme_id"]
        click_ts, btn_uid, matched_name = float(disp["click_ts"]), disp["btn_uid"], disp["matched_name"]
        modal_checked = False
        modal_info: Dict[str, Any] = {
            "modal_found": False, "note_applied": False,
            "note_reason": "popover_has_no_note_input" if note_text else "no_note_provided",
            "confirm_clicked": False,
        }
        send_res: Optional[Dict[str, Any]] = None
        toast_text, dom_flipped, btn_post_state = "", False, {}
        wait_dl = time.time() + ctx.budget.cap_timeout(5.0, floor_s=1.5)
        got_xhr_ts: Optional[float] = None

        while time.time() < wait_dl:
            c.pump_events(0.15)
            net.collect(c, include_unfinished_send=(time.time() > wait_dl - 1.0))
            if (latest := net.pick_best_send_response()) is not None:
                send_res = latest
                eff_code, http_st = send_res.get("effective_status_code"), send_res.get("http_status")
                if (send_res.get("parse_ok") and eff_code is not None and eff_code != 0) or (isinstance(http_st, int) and 400 <= http_st < 500):
                    time.sleep(0.30)
                    toast_text = capture_share_toast(c) or toast_text
                    break
                if http_st == 200 and (eff_code == 0 or send_res.get("binary_ok") or send_res.get("body_evicted_binary")) and got_xhr_ts is None:
                    got_xhr_ts = time.time()

            btn_post_state = read_share_button_post_state(c, st["btn_nonce"] or "", data_userid=btn_uid, recipient_name=matched_name)
            if btn_post_state.get("flipped"):
                dom_flipped = True
            if cur_toast := capture_share_toast(c):
                toast_text = cur_toast

            pos_toast = bool(toast_text and POSITIVE_SHARE_TOAST_RE.search(toast_text) and not NEGATIVE_SHARE_TOAST_RE.search(toast_text))
            neg_toast = bool(toast_text and NEGATIVE_SHARE_TOAST_RE.search(toast_text))
            if not modal_checked and not dom_flipped and not pos_toast and send_res is None and (time.time() - click_ts) >= 0.35:
                modal_checked = True
                modal_info = maybe_handle_secondary_share_modal(c, note=note_text)
            if send_res and send_res.get("http_status") == 200 and (
                send_res.get("effective_status_code") == 0 or send_res.get("binary_ok") or (send_res.get("body_evicted_binary") and dom_flipped and pos_toast)
            ) and (dom_flipped or pos_toast):
                break
            if (got_xhr_ts is not None and (time.time() - got_xhr_ts >= 1.5)) or (neg_toast and send_res is None) or (dom_flipped and pos_toast and (time.time() > wait_dl - 3.2)):
                break

        net.collect(c, include_unfinished_send=True)
        if (best_final := net.pick_best_send_response()) is not None:
            send_res = best_final
        if not dom_flipped:
            btn_post_state = read_share_button_post_state(c, st["btn_nonce"] or "", data_userid=btn_uid, recipient_name=matched_name)
            dom_flipped = bool(btn_post_state.get("flipped"))
        if not toast_text:
            toast_text = capture_share_toast(c)

        post_safety = safety.check_safety(c)
        post_url = post_safety["url"] or str(c.eval_js("location.href") or "")
        post_drifted = extract_aweme_id(post_url) != aweme_id
        outcome = classify_share_outcome(
            send_res=send_res, send_failures=net.send_failures, dom_flipped=dom_flipped,
            toast_text=toast_text, post_captcha=bool(post_safety.get("captcha_detected")),
            post_login_expired=bool(post_safety.get("login_expired")), post_drifted=post_drifted,
        )
        st["modal_info"] = modal_info

        shot_info = None
        shot_arg = getattr(args, "screenshot", "")
        if shot_arg and shot_arg != DEFAULT_DRYRUN_SHOT and str(shot_arg).lower() != "none":
            try:
                shot_info = c.capture_jpeg(Path(shot_arg), quality=75)
            except Exception:
                pass

        close_info = close_share_popover(c)
        st["popover_closed"] = bool(close_info["closed"])

        if not outcome["pause_for_human"]:
            db.log_event("INFO", f"share_{outcome['ledger_status'].lower()}", f"task={ctx.task_id} target={ctx.target_key} reason={outcome['reason']}", db_path=ctx.db_path)

        return {
            "status": outcome["ledger_status"],
            "cid": outcome.get("msg_id"),
            "detail": outcome["reason"],
            "error": outcome["reason"],
            "rate_limited": bool(outcome.get("rate_limited", False)),
            "cooldown_reason": f"share:{outcome.get('reason') or 'rate_limited'}",
            "captcha_or_auth": bool(outcome["pause_for_human"]),
            "pause_action": f"share_submit_{outcome['reason']}",
            "pause_detail": f"target={ctx.target_key} task={ctx.task_id}",
            "exit_code": int(outcome["exit_code"]),
            "skip_diag": True,
            "outcome": outcome,
            "payload": {
                "status": "shared" if outcome["ledger_status"] == ledger.STATUS_CONFIRMED else outcome["ledger_status"].lower(),
                "clicked": True,
                "page_type": st["page_type"], "url": post_url, "drifted": post_drifted,
                "msg_id": outcome.get("msg_id"),
                "xhr_confirmed": outcome["xhr_confirmed"], "dom_flipped": outcome["dom_flipped"],
                "toast_confirmed": outcome["toast_confirmed"], "dual_verified": outcome["dual_verified"],
                "rate_limited": bool(outcome.get("rate_limited", False)),
                **({"warning": outcome["warning"]} if outcome.get("warning") else {}),
                "reason": outcome["reason"], "error_code": outcome.get("error_code"),
                "error_category": outcome.get("error_category"), "human_message": outcome.get("human_message", ""),
                "retryable": bool(outcome.get("retryable", False)), "toast_text": outcome.get("toast_text", ""),
                "secondary_modal": modal_info, "recipient": st["recipient_summary"],
                "button_post_state": btn_post_state, "popover_closed": st["popover_closed"],
                "claim": ctx.extra.get("claim_result"), "send_xhr": send_res,
                "send_requests": net.send_requests, "send_failures": net.send_failures,
                "safety_after": post_safety, "screenshot": shot_info,
            },
        }

    def _cleanup(ctx: WriteWorkflowContext) -> None:
        if st["popover_opened"] and st["popover_closed"] is None:
            try:
                ci = close_share_popover(ctx.cdp, timeout=1.5)
                st["popover_closed"] = bool(ci.get("closed"))
            except Exception:
                st["popover_closed"] = False
            ctx.extra.setdefault("payload", {})["popover_closed"] = st["popover_closed"]
        for _n in (st["btn_nonce"], st["trigger_nonce"]):
            if _n:
                interact.clear_element_tag(ctx.cdp, _n)

    def _on_park(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        try:
            return park_work_and_refocus_chat(ctx.cdp, ctx.cdp.target_id, db_path=ctx.db_path)
        except Exception as pe:
            return {"parked": False, "error": repr(pe)[:160]}

    def _format(ctx: WriteWorkflowContext, payload: Dict[str, Any], code: int) -> Tuple[Dict[str, Any], int]:
        payload["action"] = "share"
        payload["aweme_id"] = st["aweme_id"] or expected_id
        payload["to"] = to_norm
        if route_info.get("resolved") and (route_info.get("renamed") or user_index.is_explicit_user_key(to_norm)):
            payload["resolved_to"] = search_to
            if route_info.get("user_key"):
                payload["user_key"] = route_info["user_key"]
        payload["task_id"] = task_id
        payload["fsm_state_initial"] = fsm_initial
        if ctx.cdp is not None:
            payload["target_id"] = getattr(ctx.cdp, "target_id", "")
        if ctx.target_key:
            payload.setdefault("ledger_target", ctx.target_key)
            payload.setdefault("ledger_action_type", "share")
        if "clicked" not in payload:
            payload["clicked"] = bool(ctx.dispatched)
        if st["popover_closed"] is not None:
            payload["popover_closed"] = st["popover_closed"]
        if no_park and "park" not in payload and ctx.cdp is not None:
            payload["park"] = {"parked": False, "skipped": True}

        # Normalize pre-browser gate/ledger contracts expected by CLI & unit tests
        if code == EXIT_BLOCKED_GATE and payload.get("error") == "send_env_disabled":
            payload["error"] = "blocked_by_send_env"
            payload["blocked_by"] = ["send.env_SEESTARS_ALLOW_SEND!=1"]
            payload["dry_run"] = True
        elif code == EXIT_BLOCKED_GATE and str(payload.get("error") or "").startswith("chat_not_in_whitelist:"):
            payload["error"] = "blocked_by_whitelist"
            payload["whitelist"] = ctx.extra.get("whitelist") or whitelist_info
        elif code == EXIT_BLOCKED_GATE and "ledger_precheck" in payload and not ctx.claimed:
            payload["error"] = "blocked_by_ledger_state"
            payload["hint"] = "SENDING/UNKNOWN_NEED_AUDIT never auto-retries; pass --audit-retry only after auditing /chat."
        elif code == EXIT_OK and payload.get("skipped") and payload.get("ledger_status") == ledger.STATUS_CONFIRMED:
            payload["already_confirmed"] = True

        # If post-click captcha escalated a CONFIRMED receipt to exit 3, keep sent=True & ok=False
        outcome = (ctx.verify_result or {}).get("outcome")
        if isinstance(outcome, dict) and ctx.dispatched:
            payload["sent"] = True
            if outcome.get("pause_for_human"):
                payload["ok"] = False
                code = EXIT_CAPTCHA_OR_AUTH
            if outcome.get("ledger_status") == ledger.STATUS_CONFIRMED:
                try:
                    mr = st.get("matched_row") if isinstance(st.get("matched_row"), dict) else {}
                    s_uid = str(mr.get("uid") or mr.get("data_userid") or route_info.get("uid") or "").strip()
                    s_sec = str(mr.get("sec_uid") or route_info.get("sec_uid") or "").strip()
                    s_cid = str(mr.get("conversation_id") or route_info.get("conversation_id") or "").strip()
                    s_csid = str(route_info.get("conv_short_id") or "").strip()
                    s_grp = bool(mr.get("is_group") if mr.get("is_group") is not None else route_info.get("is_group", False))
                    s_nick = str(mr.get("name") or "").strip()
                    wl_final = ctx.extra.get("whitelist") if isinstance(ctx.extra.get("whitelist"), dict) else whitelist_info
                    is_explicit_wl = bool(wl_final.get("allowed") and not wl_final.get("wildcard"))
                    prof = user_index.record_interaction(
                        act="share",
                        target=str(st["aweme_id"] or expected_id)[:64],
                        dedupe_within_recent=True,
                        uid=s_uid,
                        sec_uid=s_sec,
                        conv_id=s_cid,
                        conv_short_id=s_csid,
                        nickname=s_nick,
                        is_group=s_grp,
                        relation=("group" if s_grp else ("whitelist" if is_explicit_wl else "known")),
                        user_key=str(route_info.get("user_key") or ""),
                        db_path=ctx.db_path,
                    )
                    if prof is not None:
                        payload["user_key"] = prof["user_key"]
                except Exception:
                    pass

        return payload, code

    wf = WriteWorkflowRunner(
        action_type="share",
        target_key=initial_lkey,
        task_id=task_id or None,
        tab_role="work",
        dry_run=not want_send,
        audit_retry=bool(args.audit_retry),
        max_attempts=args.max_attempts,
        chat_name=to_norm,
        require_whitelist=True,
        fuse_on_confirmed_only=True,
        ledger_block_exit_code=EXIT_BLOCKED_GATE,
        park_on_exit=not no_park,
        budget=budget,
        db_path=db_path,
        send_env_file=send_env_file,
        diag_tag="share",
    )
    try:
        result, exit_code = wf.run(
            open_session=_open_session,
            navigate_and_prepare=_navigate_and_prepare,
            safety_check=_safety_check,
            audit_remote=lambda _c: {"absent": True, "detail": "explicit_audit_retry_row_not_shared"},
            locate_and_prepare=_locate_and_prepare,
            dispatch=_dispatch,
            verify=_verify,
            cleanup=_cleanup,
            on_park=_on_park,
            format_result=_format,
        )
    except Exception as exc:
        return {
            "ok": False, "action": "share", "dry_run": not want_send, "clicked": False, "sent": False,
            "error": repr(exc)[:300], "aweme_id": st["aweme_id"] or expected_id, "to": to_norm, "task_id": task_id,
        }, EXIT_RUNTIME_ERR

    # Option A: work Tab is ALREADY parked and closed by WriteWorkflowRunner.finally!
    # Now safely follow up on /chat ONLY when share card was dispatched & CONFIRMED without safety pause.
    if want_send and result.get("clicked"):
        modal_info = st.get("modal_info") or {}
        note_applied = bool(modal_info.get("note_applied", False))
        note_via: Optional[str] = "share_modal" if note_applied else None
        note_reason: Optional[str] = modal_info.get("note_reason") if note_applied else ("no_note_provided" if not note_text else None)
        if note_text and not note_applied:
            if result.get("ledger_status") == ledger.STATUS_CONFIRMED and exit_code == EXIT_OK:
                note_chat_target = f"@{route_info['user_key']}" if route_info.get("user_key") else search_to
                note_kwargs: Dict[str, Any] = {
                    "chat_name": note_chat_target,
                    "note_text": note_text,
                    "aweme_id": str(result.get("aweme_id") or st["aweme_id"]),
                    "task_id": task_id,
                    "db_path": db_path,
                    "send_env_file": send_env_file,
                }
                if note_chat_target != to_norm:
                    note_kwargs["ledger_recipient"] = to_norm
                note_followup = send_share_note_via_chat_tab(**note_kwargs)
                result["note_followup"] = note_followup
                note_applied = bool(note_followup.get("note_applied"))
                note_via = note_followup.get("note_via") or "chat_followup"
                note_reason = note_followup.get("note_reason")
                if note_followup.get("pause_for_human"):
                    result["ok"] = False
                    exit_code = EXIT_CAPTCHA_OR_AUTH
                    result["warning"] = "share_card_confirmed_but_chat_note_paused_for_human"
                elif not note_applied:
                    result["warning"] = "share_card_confirmed_but_note_failed"
            else:
                note_via = None
                note_reason = "skipped_share_card_not_confirmed"
        result["note_requested"] = note_text or None
        result["note_applied"] = note_applied
        result["note_via"] = note_via
        result["note_reason"] = note_reason

    return sanitize_surrogates(result), exit_code


def add_share_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("target_pos", nargs="?", default=None, help="目标作品 aweme_id 或 /video/ /note/ /article/ URL（也可使用 --target）")
    parser.add_argument("--target", dest="target_opt", default=None, help="目标作品 aweme_id 或 URL")
    parser.add_argument("--to", default="", help="目标好友或群聊名称（--send 时必须在 allowed_chats 白名单内）")
    parser.add_argument("--note", default="", help="可选附言（前置敏感词检查；若抖音分享浮层无附言框，卡片 CONFIRMED 后自动切至 /chat Tab 补发附言）")
    parser.add_argument("--task-id", default="", help="幂等账本 task_id（action_type=share；--send 时必填，dry-run 仅只读预检）")
    parser.add_argument("--type", choices=["auto", "note", "video", "article"], default="auto", help="作品页类型提示（默认 auto）")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--send", action="store_true", default=False, help="显式真发（须同时满足 send.env、白名单、账号锁、冷却、熔断与账本门禁）")
    mode_group.add_argument("--dry-run", action="store_true", default=False, help="仅演练悬停浮层与精确匹配收件人，零点击、零写账本（默认行为）")
    parser.add_argument("--audit-retry", action="store_true", default=False, help="显式释放 SENDING/UNKNOWN_NEED_AUDIT 为 FAILED_DEFINITE 并尝试补发")
    parser.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2，上限 5）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_SHARE_TIMEOUT, help=f"总超时秒数（默认 {int(DEFAULT_SHARE_TIMEOUT)}，0=不限）")
    parser.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
    parser.add_argument("--screenshot", default=DEFAULT_DRYRUN_SHOT, help=f"截图路径（dry-run 默认 {DEFAULT_DRYRUN_SHOT}，传 none 禁用）")
    parser.add_argument("--no-park", action="store_true", default=False, help="结束后不停泊 work Tab")
    parser.add_argument("--reuse-if-loaded", action="store_true", default=False, help="若 work Tab 已在目标作品页上则跳过重新导航")
    parser.add_argument("--lock-wait", type=float, default=60.0, help="自动套锁等待秒数（默认 60）")
    parser.add_argument("--lock-timeout", type=float, default=180.0, help="自动套锁超时秒数（默认 180）")
    parser.add_argument("--no-lock", action="store_true", default=False, help="跳过自动经 run-with-lock.sh 套锁")


def cmd_share(args: argparse.Namespace) -> None:
    try:
        parse_target(_resolve_target_arg(args), args.type)
    except ValueError as e:
        print(json.dumps({"ok": False, "action": "share", "error": str(e), "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)
    if not normalize_recipient_name(getattr(args, "to", "") or ""):
        print(json.dumps({"ok": False, "action": "share", "error": "missing_--to_recipient", "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)
    note_ok, note_err = validate_share_note(getattr(args, "note", "") or "")
    if not note_ok:
        print(json.dumps({"ok": False, "action": "share", "error": note_err, "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)
    if getattr(args, "send", False) and not (getattr(args, "task_id", "") or "").strip():
        print(json.dumps({"ok": False, "action": "share", "error": "missing_--task-id_required_for_--send", "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)
    if not getattr(args, "no_lock", False):
        _maybe_reexec_with_lock(lock_wait=float(getattr(args, "lock_wait", 60.0)), lock_timeout=float(getattr(args, "lock_timeout", 180.0)), owner="share")
    result, exit_code = run_share(args)
    print(json.dumps(maybe_prepare_json_output(result), ensure_ascii=False))
    sys.exit(exit_code)


def register_share_subparser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser("share", help="站内分享作品卡片给好友/群聊（work Tab + 悬停浮层防裁剪 + 白名单/熔断/账本幂等，默认 dry-run）")
    add_share_arguments(p)
    p.set_defaults(fn=cmd_share)
    return p


def main() -> None:
    parser = argparse.ArgumentParser(description="Douyin atomic in-app share card CLI (default dry-run; explicit --send required)")
    add_share_arguments(parser)
    cmd_share(parser.parse_args())


__all__ = [
    "send_share_note_via_chat_tab",
    "run_share",
    "add_share_arguments",
    "cmd_share",
    "register_share_subparser",
    "main",
]
