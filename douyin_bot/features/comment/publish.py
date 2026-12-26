#!/usr/bin/env python3
"""
douyin_bot.features.comment.publish — Main work-comment & sub-reply publish workflow
and CLI registration, powered by WriteWorkflowRunner.

Supports optional injected `cdp_client` (reusing the active work-tab session without
re-connecting or parking on sub-step exit for single-session `engage`).
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.runtime import cdp as cdp_mod
from douyin_bot.runtime import config, db, diag, interact, ledger, safety, user_index
from douyin_bot.runtime.io_contract import maybe_prepare_json_output, sanitize_surrogates
from douyin_bot.runtime.workflow import WriteWorkflowContext, WriteWorkflowRunner
from .helpers import (
    CDP_HTTP,
    DEFAULT_COMMENT_TIMEOUT,
    DEFAULT_DRYRUN_SHOT,
    DEFAULT_HEARTBEAT_INTERVAL,
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_RUNTIME_ERR,
    EXIT_UNKNOWN_AUDIT,
    SEND_ENV_FILE,
    STATE_DB,
    ActionBudget,
    CommentNetworkCapture,
    _comment_text_matches,
    _is_transient_nav_error,
    _maybe_reexec_with_lock,
    call_js_fn,
    check_duplicate_comments,
    check_three_signals,
    classify_publish_outcome,
    evaluate_ledger_precheck,
    extract_aweme_id,
    extract_new_dom_comment_cid,
    is_chat_url,
    normalize_comment_text,
    parse_target,
    resolve_comment_ledger_key,
    validate_comment_text,
    verify_draft_text,
)
from .reply_modal import (
    check_comment_restriction,
    check_safety,
    clear_draft_editor,
    click_and_wait_three_signals,
    click_reply_and_wait_composer,
    close_reply_composer_cleanly,
    collect_dom_comment_items_with_meta,
    count_matching_all_dom_comments,
    detect_page_type,
    expand_comment_section,
    locate_and_prepare_input_box,
    locate_and_prepare_reply_button,
    read_and_stop_playback,
    read_comments_snapshot,
    read_draft_signals,
    read_thread_replies_for_item,
    scroll_and_find_comment_item,
    verify_comment_by_insert_ids,
)

CDPClient = cdp_mod.CDPClient

_HYDRATE_COMMENT_PAGE_FN = """(function() {
    "use strict";
    const p = location.pathname || '';
    const isNotePath = p.startsWith('/note/') || p.startsWith('/slides/');
    const noteDetail = document.querySelector('[data-e2e="note-detail"]');
    if (isNotePath || noteDetail) {
        if (!noteDetail) return false;
        const pc = document.querySelector('[data-e2e="player-container"]');
        const hasCtrl = Boolean(pc && (pc.querySelector('xg-icon.xgplayer-play') || [...pc.querySelectorAll('img')].some(i => i.naturalWidth > 100)));
        return hasCtrl;
    }
    const vi = document.querySelector('[data-e2e="detail-video-info"]');
    const hasVisibleVideoInfo = Boolean(vi && vi.getBoundingClientRect().height > 0);
    const hasVisibleInput = [...document.querySelectorAll('.comment-input-inner-container')].some(e => {
        const r = e.getBoundingClientRect();
        return r.width >= 120 && r.height >= 24 && r.height <= 200;
    });
    const hasCommentList = Boolean(document.querySelector('[data-e2e="comment-list"]'));
    const hasPlayer = Boolean(document.querySelector('xg-icon.xgplayer-play, video'));
    return (hasVisibleVideoInfo && hasPlayer) || hasVisibleInput || (p.startsWith('/article/') && hasCommentList);
})"""


def load_send_env(env_file: Path = SEND_ENV_FILE) -> Dict[str, str]:
    return config.load_send_env(env_file)


def db_get_state(key: str, default: str = "", db_path: Path = STATE_DB) -> str:
    return db.db_get_state(key, default=default, db_path=db_path)


def log_safety_pause(action: str, detail: str, db_path: Path = STATE_DB) -> None:
    if not Path(db_path).exists():
        return
    db.log_safety_pause(action, detail, db_path=db_path)


def log_info_event(action: str, detail: str, db_path: Path = STATE_DB) -> None:
    if not Path(db_path).exists():
        return
    db.log_info_event(action, detail, db_path=db_path)


def list_page_tabs() -> List[Dict[str, Any]]:
    return cdp_mod.list_page_tabs(cdp_http=CDP_HTTP)


def browser_cdp_call(method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 8.0) -> Dict[str, Any]:
    return cdp_mod.browser_cdp_call(method, params=params, timeout=timeout, cdp_http=CDP_HTTP)


def get_work_tab() -> Dict[str, Any]:
    return cdp_mod.get_work_tab()


def park_work_and_refocus_chat(cdp: CDPClient, work_target_id: str) -> Dict[str, Any]:
    return cdp_mod.park_work_and_refocus_chat(cdp, work_target_id, db_path=STATE_DB)


def _resolve_args_fields(args: argparse.Namespace) -> Tuple[str, str]:
    pos_target = getattr(args, "target_pos", None)
    opt_target = getattr(args, "target_opt", None)
    pos_text = getattr(args, "text_pos", None)
    opt_text = getattr(args, "text_opt", None)
    if pos_target and opt_target:
        raise ValueError("duplicate_target_arg:use_either_positional_or_--target")
    if pos_text and opt_text:
        raise ValueError("duplicate_text_arg:use_either_positional_or_--text")
    target = opt_target if opt_target is not None else (pos_target or "")
    text = opt_text if opt_text is not None else (pos_text or "")
    if not target:
        raise ValueError("missing_target")
    if not text:
        raise ValueError("missing_text")
    return target, text


def _jump_to_comment_via_notification(
    cdp: Any,
    net: Any,
    aweme_id: str,
    target_cid: str,
    author_hint: str,
    budget: ActionBudget,
) -> Dict[str, Any]:
    """Lazily import notification-jump fallback from Phase 3 browse module (with legacy fallback)."""
    try:
        from douyin_bot.features.browse import discovery as _disc
        jump_fn = getattr(_disc, "jump_to_comment_via_notification", None)
        if callable(jump_fn):
            return jump_fn(cdp, net, aweme_id=aweme_id, target_cid=target_cid, author_hint=author_hint, budget=budget)
    except Exception:
        pass
    try:
        import douyin_browse as _dbrowse
        return _dbrowse.jump_to_comment_via_notification(
            cdp, net, aweme_id=aweme_id, target_cid=target_cid, author_hint=author_hint, budget=budget
        )
    except Exception as exc:
        return {"jumped": False, "reason": f"jump_exception:{repr(exc)[:100]}"}


def _hydrate_and_safety_check(
    cdp: Any,
    net: CommentNetworkCapture,
    *,
    target_url: str,
    raw_target: str,
    expected_id: Optional[str],
    reuse_if_loaded: bool,
    budget: ActionBudget,
    t0: float,
) -> Dict[str, Any]:
    """Navigate (unless reusing loaded tab), wait for visible DOM hydration, and run safety probe."""
    cdp.call("Network.enable", config.NETWORK_ENABLE_PARAMS)
    cdp.bring_to_front()
    try:
        cdp.pause_media()
    except Exception:
        pass

    reuse_loaded = False
    if reuse_if_loaded and expected_id:
        try:
            cur_tab_url = str(cdp.eval_js("location.href", timeout=4.0) or "")
            if extract_aweme_id(cur_tab_url) == expected_id:
                reuse_loaded = True
        except Exception:
            reuse_loaded = False

    cdp.events.clear()
    if not reuse_loaded:
        cdp.call("Page.navigate", {"url": target_url}, timeout=20.0)

    hydrate_dl = time.time() + 15.0
    while time.time() < hydrate_dl and not budget.expired():
        budget.beat("comment_hydrate", f"target={expected_id or raw_target}")
        cdp.pump_events(0.25)
        net.drain(cdp)
        try:
            ready = call_js_fn(cdp, _HYDRATE_COMMENT_PAGE_FN)
        except RuntimeError as exc:
            if _is_transient_nav_error(exc):
                time.sleep(0.30)
                continue
            raise
        if ready:
            break
        if time.time() - t0 > 3.0:
            try:
                early = check_safety(cdp)
                if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                    break
            except RuntimeError as exc:
                if _is_transient_nav_error(exc):
                    time.sleep(0.30)
                    continue
                raise

    time.sleep(0.5)
    net.collect(cdp)

    safety_res: Dict[str, Any] = {}
    for attempt in range(4):
        try:
            safety_res = check_safety(cdp)
            break
        except RuntimeError as exc:
            if _is_transient_nav_error(exc) and attempt < 3:
                time.sleep(0.5)
                cdp.pump_events(0.25)
                net.collect(cdp)
                continue
            raise
    return safety_res


def _resolve_reply_target_with_fallbacks(
    cdp: Any,
    net: CommentNetworkCapture,
    *,
    aweme_id: str,
    reply_to: str,
    reply_to_is_cid: bool,
    target_url: str,
    cur_url: str,
    page_type: str,
    playback: Dict[str, Any],
    snap_before: Dict[str, Any],
    budget: ActionBudget,
) -> Tuple[Dict[str, Any], str, str, Dict[str, Any]]:
    est_total = int(snap_before.get("xhr_total") or snap_before.get("header_count") or 0)
    init_max_scrolls = 0 if (reply_to_is_cid and est_total > 60) else (6 if est_total > 120 else 18)
    find_res = scroll_and_find_comment_item(
        cdp, net, aweme_id=aweme_id, query=reply_to, max_scrolls=init_max_scrolls, budget=budget, page_type=page_type
    )
    if not find_res.get("found") and not find_res.get("timed_out") and not budget.expired():
        jump_res = _jump_to_comment_via_notification(
            cdp, net, aweme_id=aweme_id,
            target_cid=reply_to if reply_to_is_cid else "",
            author_hint="" if reply_to_is_cid else reply_to,
            budget=budget,
        )
        if jump_res.get("jumped"):
            cur_url = str(jump_res.get("url") or cur_url)
            page_type = detect_page_type(cdp) or str(jump_res.get("page_type") or "modal")
            playback = read_and_stop_playback(cdp)
            find_res = scroll_and_find_comment_item(
                cdp, net, aweme_id=aweme_id, query=reply_to, max_scrolls=3, budget=budget, page_type=page_type
            )
            find_res["notification_jump"] = jump_res
        else:
            find_res["notification_jump"] = jump_res
            if not find_res.get("found") and init_max_scrolls < 18 and not budget.expired():
                cdp.call("Page.navigate", {"url": target_url}, timeout=budget.cap_timeout(15.0, floor_s=3.0))
                time.sleep(1.5)
                cdp.pump_events(0.4)
                net.collect(cdp)
                cur_url = str(cdp.eval_js("location.href") or target_url)
                page_type = detect_page_type(cdp, detail_info=net.get_detail_for_aweme(aweme_id))
                expand_comment_section(cdp, net, page_type, budget=budget)
                find_res = scroll_and_find_comment_item(
                    cdp, net, aweme_id=aweme_id, query=reply_to, max_scrolls=14, budget=budget, page_type=page_type
                )
                find_res["notification_jump"] = jump_res
    return find_res, cur_url, page_type, playback


def run_comment(
    args: argparse.Namespace,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
    cdp_client: Optional[CDPClient] = None,
) -> Tuple[Dict[str, Any], int]:
    """Execute controlled work-comment or sub-reply workflow via WriteWorkflowRunner."""
    t0 = time.time()
    try:
        raw_target, text = _resolve_args_fields(args)
        target_url, expected_id, _type_hint = parse_target(raw_target, args.type)
    except ValueError as e:
        return {"ok": False, "error": str(e), "sent": False}, EXIT_INVALID_ARG

    text_ok, text_err = validate_comment_text(text, send_env_file=send_env_file)
    if not text_ok:
        return {"ok": False, "error": text_err, "sent": False}, EXIT_INVALID_ARG

    if args.max_attempts < 1 or args.max_attempts > 5:
        return {"ok": False, "error": f"invalid_max_attempts:{args.max_attempts}", "sent": False}, EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", None) or "").strip()
    reply_to = (getattr(args, "reply_to", None) or "").strip()
    is_reply = bool(reply_to)
    reply_to_is_cid = bool(is_reply and re.fullmatch(r"\d{15,22}", reply_to))
    author_substr = str(getattr(args, "author", "") or "")
    author_uid = str(getattr(args, "author_uid", "") or "").strip()
    if author_uid == "0":
        author_uid = ""
    author_sec_uid = str(getattr(args, "author_sec_uid", "") or "").strip()
    has_author_identity = bool(normalize_comment_text(author_substr) or author_uid or author_sec_uid)

    if want_send and not task_id:
        return {"ok": False, "error": "missing_--task-id_required_for_--send", "sent": False}, EXIT_INVALID_ARG

    dry_blocked_by: List[str] = []
    if not want_send:
        dry_blocked_by.append("--dry-run" if getattr(args, "dry_run", False) else "dry_run_default_missing_--send")

    fsm_initial = db_get_state("fsm_state", "IDLE", db_path=db_path)
    owns_cdp = cdp_client is None
    no_park = bool(getattr(args, "no_park", False))

    ledger_action_type = "comment_reply" if is_reply else "comment"
    can_early_ledger_check = bool(task_id and expected_id and (not is_reply or reply_to_is_cid))
    initial_lkey = ""
    dry_precheck: Optional[Dict[str, Any]] = None
    if can_early_ledger_check:
        initial_lkey, ledger_action_type = resolve_comment_ledger_key(
            expected_id or "", reply_to=reply_to, target_cid=reply_to if reply_to_is_cid else ""
        )
        if not want_send:
            ex_row = ledger.get_action(task_id, initial_lkey, ledger_action_type, db_path=db_path) if Path(db_path).exists() else None
            dry_precheck = evaluate_ledger_precheck(ex_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry))

    net = CommentNetworkCapture()
    budget = ActionBudget(
        timeout_s=float(getattr(args, "timeout", DEFAULT_COMMENT_TIMEOUT)),
        heartbeat_s=float(getattr(args, "heartbeat", DEFAULT_HEARTBEAT_INTERVAL)),
    )
    st: Dict[str, Any] = {
        "aweme_id": expected_id or "",
        "cur_url": "",
        "page_type": "",
        "playback": {},
        "panel_info": {},
        "snap_before": {},
        "thread_replies_before": [],
        "comments_before_summary": {},
        "dedupe": {},
        "ledger_target": initial_lkey,
        "ledger_action_type": ledger_action_type,
        "input_idx": None,
        "input_nonce": None,
        "item_nonce": None,
        "reply_btn_nonce": None,
        "reply_target_info": None,
        "reply_mode_info": None,
        "loc": {},
        "signals": {},
        "draft_check": {},
        "composer_dirty": False,
        "probed": False,
        "probe_err": None,
    }

    def _close_or_clear_draft(cdp_obj: Any) -> Tuple[bool, Optional[bool]]:
        if st["input_idx"] is None:
            return False, None
        if is_reply:
            c_res = close_reply_composer_cleanly(
                cdp_obj,
                st["input_idx"],
                input_nonce=st["input_nonce"],
                item_nonce=st["item_nonce"],
                reply_btn_nonce=st["reply_btn_nonce"],
                reply_mode=str((st["reply_mode_info"] or {}).get("mode") or ""),
            )
            st["composer_dirty"] = False
            return bool(c_res.get("cleared")), bool(c_res.get("closed"))
        cleared = clear_draft_editor(cdp_obj, st["input_idx"], target_nonce=st["input_nonce"])
        st["composer_dirty"] = False
        return bool(cleared), None

    def _open_session(_ctx: WriteWorkflowContext) -> Any:
        work_tab = get_work_tab()
        if is_chat_url(work_tab.get("url", "")):
            raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")
        return CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))

    def _navigate_and_prepare(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        nonlocal dry_precheck
        safety_res = _hydrate_and_safety_check(
            ctx.cdp,
            net,
            target_url=target_url,
            raw_target=raw_target,
            expected_id=expected_id,
            reuse_if_loaded=bool(getattr(args, "reuse_if_loaded", False) or not owns_cdp),
            budget=ctx.budget,
            t0=t0,
        )
        ctx.extra["page_safety"] = safety_res
        if safety_res.get("captcha_detected") or safety_res.get("login_expired") or safety_res.get("unavailable"):
            return {"ok": True, "target_key": ctx.target_key or f"pending:{expected_id or raw_target[:32]}"}

        cur_url = safety_res.get("url") or str(ctx.cdp.eval_js("location.href") or "")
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

        aweme_id = st["aweme_id"]
        if not is_reply or reply_to_is_cid:
            nav_lkey, nav_act = resolve_comment_ledger_key(aweme_id, reply_to=reply_to, target_cid=reply_to if reply_to_is_cid else "")
            st["ledger_target"], st["ledger_action_type"] = nav_lkey, nav_act
            if ctx.dry_run and task_id and dry_precheck is None:
                ex_d = ledger.get_action(task_id, nav_lkey, nav_act, db_path=db_path) if Path(db_path).exists() else None
                dry_precheck = evaluate_ledger_precheck(ex_d, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry))
        else:
            fb_lkey, fb_act = resolve_comment_ledger_key(aweme_id, reply_to=reply_to, target_cid="")
            st["ledger_target"], st["ledger_action_type"] = fb_lkey, fb_act
            nav_lkey, nav_act = f"pending:{aweme_id}:{reply_to[:32]}", fb_act

        return {"ok": True, "target_key": nav_lkey, "action_type": nav_act, "payload": {"aweme_id": aweme_id, "url": cur_url}}

    def _safety_check(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        ps = dict(ctx.extra.get("page_safety") or check_safety(ctx.cdp))
        if ps.get("captcha_detected") or ps.get("login_expired"):
            reason = "captcha_detected" if ps.get("captcha_detected") else "login_expired"
            log_safety_pause(f"comment_{reason}", f"target={raw_target} url={ps.get('url', '')}", db_path=ctx.db_path)
            ps["skip_pause_log"] = True
        elif ps.get("unavailable"):
            ps["error"] = "work_unavailable"
            ps["payload"] = {"url": ps.get("url", "")}
        return ps

    def _probe_panel_and_dedupe(ctx: WriteWorkflowContext) -> Optional[Dict[str, Any]]:
        nonlocal dry_precheck
        if st["probed"]:
            return st["probe_err"]
        st["probed"] = True
        c, aweme_id = ctx.cdp, st["aweme_id"]

        st["playback"] = read_and_stop_playback(c)
        ctx.budget.beat("comment_panel", f"aweme={aweme_id}")
        page_type = detect_page_type(c, detail_info=net.get_detail_for_aweme(aweme_id))
        st["page_type"] = page_type
        panel_info = expand_comment_section(c, net, page_type, budget=ctx.budget)
        st["panel_info"] = panel_info

        restriction = check_comment_restriction(c, net, aweme_id=aweme_id)
        if restriction.get("restricted"):
            if not ctx.dry_run and task_id:
                ledger.init_schema(ctx.db_path)
                ledger.mark(
                    task_id, st["ledger_target"], st["ledger_action_type"], ledger.STATUS_FAILED_DEFINITE,
                    detail=f"comment_restricted:{restriction['reason']}", upsert=True, db_path=ctx.db_path,
                )
            st["probe_err"] = {
                "ok": False, "error": "comment_restricted", "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                "payload": {
                    "reason": restriction["reason"], "error_code": restriction.get("error_code"),
                    "error_category": "permission_denied",
                    "human_message": restriction.get("human_message") or "作者限制评论（仅好友/部分用户可评或该作品已限制评论）",
                    "retryable": False, "toast_text": "", "page_type": page_type, "url": st["cur_url"],
                    "ledger_status": ledger.STATUS_FAILED_DEFINITE if (not ctx.dry_run and task_id) else None,
                    "ledger_target": st["ledger_target"], "ledger_action_type": st["ledger_action_type"],
                    "restriction": restriction, "playback": st["playback"], "comment_panel": panel_info,
                },
            }
            return st["probe_err"]

        snap_before = read_comments_snapshot(c, net, aweme_id=aweme_id)
        st["snap_before"] = snap_before
        comments_before_summary: Dict[str, Any] = {
            "xhr_total": snap_before["xhr_total"],
            "has_more": bool(snap_before.get("has_more", False)),
            "exhaustive": bool(snap_before.get("exhaustive", False)),
            "dom_item_count": snap_before["dom_item_count"],
            "header_count": snap_before["header_count"],
            "audit_reliable": snap_before["audit_reliable"],
            "checked_count": len(snap_before["comments"]),
        }

        if is_reply:
            find_res, cur_url, page_type, playback = _resolve_reply_target_with_fallbacks(
                c, net, aweme_id=aweme_id, reply_to=reply_to, reply_to_is_cid=reply_to_is_cid,
                target_url=target_url, cur_url=st["cur_url"], page_type=page_type,
                playback=st["playback"], snap_before=snap_before, budget=ctx.budget,
            )
            st["cur_url"], st["page_type"], st["playback"] = cur_url, page_type, playback
            if not find_res.get("found"):
                is_to = bool(find_res.get("timed_out"))
                d = diag.capture_failure_diag(c, "comment_reply_target_not_found", hint={"aweme_id": aweme_id, "page_type": page_type, "timed_out": is_to})
                st["probe_err"] = {
                    "ok": False, "error": "timeout_exceeded" if is_to else "reply_target_not_found",
                    "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                    "payload": {
                        "timed_out": is_to, "reason": find_res.get("reason", "comment_item_not_found"),
                        "error_code": None, "error_category": "timeout" if is_to else "target_missing",
                        "human_message": (
                            f"在超时预算内未找到匹配 --reply-to={reply_to!r} 的目标评论"
                            if is_to else f"未在评论区找到匹配 --reply-to={reply_to!r} 的目标评论"
                        ),
                        "retryable": is_to, "toast_text": "", "reply_to": reply_to, "page_type": page_type,
                        "url": cur_url, "comments_before": comments_before_summary, "reply_search": find_res, **d,
                    },
                }
                return st["probe_err"]

            st["item_nonce"] = find_res.get("item_nonce")
            st["reply_target_info"] = find_res.get("target_comment") or {}
            st["reply_target_xhr"] = find_res.get("xhr_comment") or {}
            resolved_target_cid = (st["reply_target_info"].get("cid") or "").strip()
            st["ledger_target"], st["ledger_action_type"] = resolve_comment_ledger_key(
                aweme_id, reply_to=reply_to, target_cid=resolved_target_cid
            )
            if ctx.dry_run and task_id and (dry_precheck is None or not reply_to_is_cid):
                ex_d = ledger.get_action(task_id, st["ledger_target"], st["ledger_action_type"], db_path=db_path) if Path(db_path).exists() else None
                dry_precheck = evaluate_ledger_precheck(ex_d, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry))

            thread_snap = read_thread_replies_for_item(c, net, st["item_nonce"] or "", resolved_target_cid)
            st["thread_replies_before"] = list(thread_snap.get("replies") or [])
            dedupe = check_duplicate_comments(
                thread_snap["replies"],
                author_substr=author_substr,
                target_text=text,
                mode=args.dedupe,
                author_uid=author_uid,
                author_sec_uid=author_sec_uid,
            )
            dedupe["scope"] = "reply_thread"
            dedupe["thread_replies_checked"] = len(thread_snap["replies"])
            comments_before_summary["thread_audit_reliable"] = thread_snap["audit_reliable"]
        else:
            dedupe = check_duplicate_comments(
                snap_before["comments"],
                author_substr=author_substr,
                target_text=text,
                mode=args.dedupe,
                author_uid=author_uid,
                author_sec_uid=author_sec_uid,
            )

        if dedupe.get("warning"):
            try:
                print(
                    f"[douyin-bot] WARNING: {dedupe['warning']} (--author / DOUYIN_BOT_SELF_NICKNAME is empty; comment dedupe skipped).",
                    file=sys.stderr,
                )
            except Exception:
                pass

        st["comments_before_summary"] = comments_before_summary
        st["dedupe"] = dedupe
        return None

    def _duplicate_payload(lpre: Optional[Dict[str, Any]], matched_cid: Optional[str]) -> Dict[str, Any]:
        return {
            "skipped": True,
            "reason": f"duplicate_comment_{args.dedupe}",
            "reply_to": reply_to or None,
            "reply_target": st["reply_target_info"],
            "ledger_target": st["ledger_target"],
            "ledger_action_type": st["ledger_action_type"],
            "page_type": st["page_type"],
            "url": st["cur_url"],
            "cid": matched_cid,
            "drifted": False,
            "playback": st["playback"],
            "comment_panel": st["panel_info"],
            "dedupe": st["dedupe"],
            "ledger_precheck": lpre,
            "comments_before": st["comments_before_summary"],
        }

    def _audit_remote(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        err = _probe_panel_and_dedupe(ctx)
        if err is not None:
            return {"error": err["error"], "exit_code": err["exit_code"], "payload": err["payload"]}

        existing_row = ctx.existing_ledger_row or {}
        existing_cid = str(existing_row.get("cid") or "").strip()

        # O(1) authoritative check via insert_ids when ledger row already carries a top-level cid
        insert_ids_audit: Optional[Dict[str, Any]] = None
        if not is_reply and existing_cid.isdigit():
            insert_ids_audit = verify_comment_by_insert_ids(
                ctx.cdp,
                aweme_id=st["aweme_id"],
                cid=existing_cid,
                template_query=net.get_latest_comment_list_query(),
            )
            if insert_ids_audit.get("attempted") and insert_ids_audit.get("ok") and insert_ids_audit.get("matched"):
                return {
                    "confirmed": True,
                    "cid": existing_cid,
                    "detail": "audit_confirmed_by_insert_ids",
                    "insert_ids_check": insert_ids_audit,
                    "payload": {
                        "skipped": True,
                        "reason": "audit_confirmed_by_insert_ids",
                        "reply_to": None,
                        "reply_target": None,
                        "ledger_target": st["ledger_target"],
                        "ledger_action_type": st["ledger_action_type"],
                        "page_type": st["page_type"],
                        "url": st["cur_url"],
                        "cid": existing_cid,
                        "drifted": False,
                        "insert_ids_verified": True,
                        "insert_ids_check": insert_ids_audit,
                        "playback": st["playback"],
                        "comment_panel": st["panel_info"],
                        "dedupe": st["dedupe"],
                        "ledger_precheck": ctx.extra.get("ledger_precheck"),
                        "comments_before": st["comments_before_summary"],
                    },
                }

        checked_items = st["thread_replies_before"] if is_reply else (st["snap_before"].get("comments") or [])
        if existing_cid and any(str(c.get("cid") or "").strip() == existing_cid for c in checked_items):
            return {
                "confirmed": True,
                "cid": existing_cid,
                "detail": "audit_existing_cid_in_snapshot",
                "payload": _duplicate_payload(ctx.extra.get("ledger_precheck"), existing_cid),
            }

        audit_dedupe = st["dedupe"]
        if args.dedupe == "off" and has_author_identity:
            audit_dedupe = check_duplicate_comments(
                checked_items,
                author_substr=author_substr,
                target_text=text,
                mode="same-text",
                author_uid=author_uid,
                author_sec_uid=author_sec_uid,
            )
        if audit_dedupe.get("duplicate"):
            matched_cid = (audit_dedupe.get("matched_comment") or {}).get("cid") or None
            return {
                "confirmed": True,
                "cid": matched_cid,
                "detail": f"audit_existing_{audit_dedupe.get('mode') or args.dedupe}",
                "payload": _duplicate_payload(ctx.extra.get("ledger_precheck"), matched_cid),
            }

        if (
            insert_ids_audit is not None
            and insert_ids_audit.get("attempted")
            and insert_ids_audit.get("ok")
            and not insert_ids_audit.get("matched")
        ):
            return {
                "absent": True,
                "detail": "audit_absent_by_insert_ids",
                "insert_ids_check": insert_ids_audit,
            }

        refusal_reasons: List[str] = []
        if not has_author_identity:
            refusal_reasons.append("empty_author")
        if is_reply:
            if not st["comments_before_summary"].get("thread_audit_reliable"):
                refusal_reasons.append("thread_audit_not_reliable")
        else:
            if not st["snap_before"].get("audit_reliable"):
                refusal_reasons.append("audit_not_reliable")
            if not st["snap_before"].get("exhaustive"):
                refusal_reasons.append("snapshot_not_exhaustive")

        if refusal_reasons:
            return {
                "confirmed": False,
                "absent": False,
                "error": "audit_not_reliable_refuse_retry",
                "detail": "audit_not_reliable_refuse_retry",
                "exit_code": EXIT_UNKNOWN_AUDIT,
                "refusal_reasons": refusal_reasons,
                "payload": {
                    "reply_to": reply_to or None,
                    "ledger_target": st["ledger_target"],
                    "ledger_action_type": st["ledger_action_type"],
                    "ledger_precheck": ctx.extra.get("ledger_precheck"),
                    "comments_before": st["comments_before_summary"],
                    "dedupe": st["dedupe"],
                    "audit_refusal_reasons": refusal_reasons,
                },
            }
        return {"absent": True, "detail": f"audit_absent_before_retry:{args.dedupe}"}

    def _locate_and_prepare(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        err = _probe_panel_and_dedupe(ctx)
        if err is not None:
            return err

        c, aweme_id = ctx.cdp, st["aweme_id"]
        lkey, lact = st["ledger_target"], st["ledger_action_type"]

        # When text-matched --reply-to dynamically resolves target_cid, short-circuit BEFORE opening composer
        # if the resolved ledger row is already CONFIRMED, BLOCKED, or fails remote audit!
        if not ctx.dry_run and (lkey, lact) != (ctx.target_key, ctx.action_type):
            ledger.init_schema(ctx.db_path)
            ex_dyn = ledger.get_action(ctx.task_id, lkey, lact, db_path=ctx.db_path)
            pre_dyn = evaluate_ledger_precheck(ex_dyn, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry))
            if pre_dyn["action"] in ("skip_confirmed", "block"):
                return {"ok": True, "target_key": lkey, "action_type": lact, "payload": {"reply_target": st["reply_target_info"]}}
            if pre_dyn["action"] == "audit_then_release":
                audit_ok = bool(has_author_identity and st["comments_before_summary"].get("thread_audit_reliable"))
                if st["dedupe"].get("duplicate") or not audit_ok:
                    return {"ok": True, "target_key": lkey, "action_type": lact, "payload": {"reply_target": st["reply_target_info"]}}

        lpre = ctx.extra.get("ledger_precheck") if not ctx.dry_run else dry_precheck
        if st["dedupe"].get("duplicate"):
            matched_cid = (st["dedupe"].get("matched_comment") or {}).get("cid") or None
            return {
                "ok": True,
                "target_key": lkey,
                "action_type": lact,
                "already_satisfied": True,
                "cid": matched_cid,
                "detail": f"audit_existing_{args.dedupe}",
                "payload": _duplicate_payload(lpre, matched_cid),
            }

        page_type = st["page_type"]
        if is_reply:
            loc = locate_and_prepare_reply_button(c, st["item_nonce"] or "")
            st["loc"] = loc
            if not loc.get("found"):
                d = diag.capture_failure_diag(c, "reply_button_not_found", hint={"aweme_id": aweme_id, "page_type": page_type})
                return {
                    "ok": False, "target_key": lkey, "action_type": lact, "error": "reply_button_not_found", "skip_diag": True,
                    "payload": {"reply_to": reply_to, "reply_target": st["reply_target_info"], "page_type": page_type, "url": st["cur_url"], "input_locate": loc, "comments_before": st["comments_before_summary"], **d},
                }
            st["reply_btn_nonce"] = loc.get("btn_nonce")
            occ = loc.get("occlusion") or {}
            if not occ.get("ok"):
                occ_s = check_safety(c)
                if occ.get("hit_is_login_or_captcha") or occ_s["captcha_detected"] or occ_s["login_expired"]:
                    reason = "occluded_by_login_or_captcha_refused" if occ.get("hit_is_login_or_captcha") else ("captcha_detected" if occ_s["captcha_detected"] else "login_expired")
                    log_safety_pause(f"comment_reply_{reason}", f"aweme={aweme_id}", db_path=ctx.db_path)
                    return {
                        "ok": False, "target_key": lkey, "action_type": lact, "error": reason, "exit_code": EXIT_CAPTCHA_OR_AUTH, "skip_diag": True,
                        "payload": {"reply_to": reply_to, "reply_target": st["reply_target_info"], "input_locate": loc, "safety": occ_s},
                    }
                d = diag.capture_failure_diag(c, "reply_button_occluded", hint={"aweme_id": aweme_id, "page_type": page_type, "hit_tag": occ.get("hit_tag", "")})
                return {
                    "ok": False, "target_key": lkey, "action_type": lact, "error": "reply_button_occluded", "skip_diag": True,
                    "payload": {"reply_to": reply_to, "reply_target": st["reply_target_info"], "page_type": page_type, "input_locate": loc, **d},
                }

            cur_url_pre_click = str(c.eval_js("location.href") or "")
            if extract_aweme_id(cur_url_pre_click) != aweme_id:
                return {
                    "ok": False, "target_key": lkey, "action_type": lact, "error": "url_aweme_id_drifted", "skip_diag": True,
                    "payload": {"drifted": True, "expected_aweme_id": aweme_id, "actual_aweme_id": extract_aweme_id(cur_url_pre_click), "url": cur_url_pre_click},
                }

            signals = click_reply_and_wait_composer(
                c, item_nonce=st["item_nonce"] or "", reply_btn_loc=loc,
                target_author=str((st["reply_target_info"] or {}).get("author") or ""), page_type=page_type,
            )
            st["signals"] = signals
            st["reply_mode_info"] = {
                "mode": signals.get("mode"),
                "placeholder": signals.get("placeholder"),
                "reply_mode_ok": bool(signals.get("reply_mode_ok")),
            }
            if not signals.get("ready"):
                sig_s = check_safety(c)
                if sig_s["captcha_detected"] or sig_s["login_expired"]:
                    reason = "captcha_detected" if sig_s["captcha_detected"] else "login_expired"
                    log_safety_pause(f"comment_reply_click_{reason}", f"aweme={aweme_id}", db_path=ctx.db_path)
                    return {
                        "ok": False, "target_key": lkey, "action_type": lact, "error": reason, "exit_code": EXIT_CAPTCHA_OR_AUTH, "skip_diag": True,
                        "payload": {"reply_to": reply_to, "reply_target": st["reply_target_info"], "signals": signals, "safety": sig_s},
                    }
                d = diag.capture_failure_diag(c, "reply_composer_not_ready", hint={"aweme_id": aweme_id, "page_type": page_type})
                return {
                    "ok": False, "target_key": lkey, "action_type": lact, "error": "reply_composer_not_ready", "skip_diag": True,
                    "payload": {"reply_to": reply_to, "reply_target": st["reply_target_info"], "page_type": page_type, "input_locate": loc, "signals": signals, **d},
                }
            st["input_idx"] = int(signals.get("idx", 0))
            st["input_nonce"] = signals.get("target_nonce")
            composer_click_pt = signals.get("click_point") or loc["click_point"]
        else:
            loc = locate_and_prepare_input_box(c, expected_aweme_id=aweme_id)
            st["loc"] = loc
            if not loc.get("found"):
                d = diag.capture_failure_diag(c, "comment_input_not_found", hint={"aweme_id": aweme_id, "page_type": page_type})
                return {
                    "ok": False, "target_key": lkey, "action_type": lact, "error": "comment_input_not_found", "skip_diag": True,
                    "payload": {"page_type": page_type, "url": st["cur_url"], "input_locate": loc, "comments_before": st["comments_before_summary"], **d},
                }
            occ = loc.get("occlusion") or {}
            if not occ.get("ok"):
                occ_s = check_safety(c)
                if occ.get("hit_is_login_or_captcha") or occ_s["captcha_detected"] or occ_s["login_expired"]:
                    reason = "occluded_by_login_or_captcha_refused" if occ.get("hit_is_login_or_captcha") else ("captcha_detected" if occ_s["captcha_detected"] else "login_expired")
                    log_safety_pause(f"comment_{reason}", f"aweme={aweme_id}", db_path=ctx.db_path)
                    return {
                        "ok": False, "target_key": lkey, "action_type": lact, "error": reason, "exit_code": EXIT_CAPTCHA_OR_AUTH, "skip_diag": True,
                        "payload": {"input_locate": loc, "safety": occ_s},
                    }
                d = diag.capture_failure_diag(c, "comment_input_occluded", hint={"aweme_id": aweme_id, "page_type": page_type, "hit_tag": occ.get("hit_tag", "")})
                return {
                    "ok": False, "target_key": lkey, "action_type": lact, "error": "comment_input_occluded", "skip_diag": True,
                    "payload": {"page_type": page_type, "input_locate": loc, **d},
                }

            st["input_idx"] = int(loc["idx"])
            cur_url_pre_click = str(c.eval_js("location.href") or "")
            if extract_aweme_id(cur_url_pre_click) != aweme_id:
                return {
                    "ok": False, "target_key": lkey, "action_type": lact, "error": "url_aweme_id_drifted", "skip_diag": True,
                    "payload": {"drifted": True, "expected_aweme_id": aweme_id, "actual_aweme_id": extract_aweme_id(cur_url_pre_click), "url": cur_url_pre_click},
                }
            st["input_nonce"] = loc.get("target_nonce")
            composer_click_pt = loc["click_point"]
            signals = click_and_wait_three_signals(c, st["input_idx"], composer_click_pt, target_nonce=st["input_nonce"])
            st["signals"] = signals
            if not signals.get("ready"):
                sig_s = check_safety(c)
                if sig_s["captcha_detected"] or sig_s["login_expired"]:
                    reason = "captcha_detected" if sig_s["captcha_detected"] else "login_expired"
                    log_safety_pause(f"comment_click_{reason}", f"aweme={aweme_id}", db_path=ctx.db_path)
                    return {
                        "ok": False, "target_key": lkey, "action_type": lact, "error": reason, "exit_code": EXIT_CAPTCHA_OR_AUTH, "skip_diag": True,
                        "payload": {"signals": signals, "safety": sig_s},
                    }
                d = diag.capture_failure_diag(c, "draft_editor_not_ready", hint={"aweme_id": aweme_id, "page_type": page_type})
                return {
                    "ok": False, "target_key": lkey, "action_type": lact, "error": "draft_editor_not_ready", "skip_diag": True,
                    "payload": {"page_type": page_type, "input_locate": loc, "signals": signals, **d},
                }

        pre_state = read_draft_signals(c, st["input_idx"], target_nonce=st["input_nonce"])
        if normalize_comment_text(pre_state.get("draft_text") or ""):
            clear_draft_editor(c, st["input_idx"], target_nonce=st["input_nonce"])
            signals = click_and_wait_three_signals(c, st["input_idx"], composer_click_pt, target_nonce=st["input_nonce"])
            st["signals"] = signals
            if not signals.get("ready"):
                d = diag.capture_failure_diag(c, "draft_editor_lost_focus_after_clear", hint={"aweme_id": aweme_id})
                return {
                    "ok": False, "target_key": lkey, "action_type": lact, "error": "draft_editor_lost_focus_after_clear", "skip_diag": True,
                    "payload": {"signals": signals, **d},
                }

        c.call("Input.insertText", {"text": text})
        st["composer_dirty"] = True
        time.sleep(0.28)
        after_type_state = read_draft_signals(c, st["input_idx"], target_nonce=st["input_nonce"])
        draft_check = verify_draft_text(after_type_state.get("draft_text") or "", text)
        st["draft_check"] = draft_check
        if not draft_check["matched"]:
            d = diag.capture_failure_diag(c, "draft_text_mismatch", hint={"aweme_id": aweme_id, "page_type": page_type})
            _close_or_clear_draft(c)
            return {
                "ok": False, "target_key": lkey, "action_type": lact, "error": "draft_text_mismatch", "skip_diag": True,
                "payload": {
                    "reply_to": reply_to or None, "reply_target": st["reply_target_info"], "page_type": page_type,
                    "input_locate": loc, "signals": st["signals"], "draft_verify": draft_check, **d,
                },
            }

        if ctx.dry_run:
            shot_info = None
            shot_arg = getattr(args, "screenshot", DEFAULT_DRYRUN_SHOT)
            if shot_arg and str(shot_arg).lower() != "none":
                c.bring_to_front()
                time.sleep(0.10)
                shot_info = c.capture_jpeg(Path(shot_arg), quality=75)

            draft_cleared = False
            reply_closed = None
            if not getattr(args, "keep_draft", False):
                draft_cleared, reply_closed = _close_or_clear_draft(c)

            snap_after_dry = read_comments_snapshot(c, net, aweme_id=aweme_id)
            snap_before = st["snap_before"]
            comments_after_summary = {
                "xhr_total": snap_after_dry["xhr_total"],
                "dom_item_count": snap_after_dry["dom_item_count"],
                "header_count": snap_after_dry["header_count"],
                "unchanged": (
                    snap_after_dry["xhr_total"] == snap_before["xhr_total"]
                    and snap_after_dry["dom_item_count"] == snap_before["dom_item_count"]
                ),
            }
            cur_url_end = str(c.eval_js("location.href") or "")
            return {
                "ok": True,
                "target_key": lkey,
                "action_type": lact,
                "payload": {
                    "blocked_by": dry_blocked_by,
                    "reply_to": reply_to or None,
                    "reply_target": st["reply_target_info"],
                    "reply_mode": st["reply_mode_info"],
                    "ledger_target": lkey,
                    "ledger_action_type": lact,
                    "page_type": page_type,
                    "url": cur_url_end,
                    "drifted": extract_aweme_id(cur_url_end) != aweme_id,
                    "playback": st["playback"],
                    "comment_panel": st["panel_info"],
                    "dedupe": st["dedupe"],
                    "ledger_precheck": dry_precheck,
                    "input_locate": loc,
                    "signals": st["signals"],
                    "draft_verify": {**draft_check, "cleared": draft_cleared, **({"reply_closed": reply_closed} if is_reply else {})},
                    "comments_before": st["comments_before_summary"],
                    "comments_after": comments_after_summary,
                    "screenshot": shot_info,
                },
            }

        return {"ok": True, "target_key": lkey, "action_type": lact}

    def _dispatch(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        c, aweme_id = ctx.cdp, st["aweme_id"]
        time.sleep(random.uniform(0.8, 1.8))

        pre_send_safety = check_safety(c)
        if pre_send_safety["captcha_detected"] or pre_send_safety["login_expired"]:
            reason = "captcha_before_enter" if pre_send_safety["captcha_detected"] else "login_expired_before_enter"
            clear_draft_editor(c, st["input_idx"], target_nonce=st["input_nonce"])
            st["composer_dirty"] = False
            log_safety_pause(f"comment_{reason}", f"aweme={aweme_id}", db_path=ctx.db_path)
            return {
                "dispatched": False, "error": reason, "exit_code": EXIT_CAPTCHA_OR_AUTH, "skip_diag": True,
                "payload": {"reply_to": reply_to or None, "ledger_target": st["ledger_target"], "ledger_action_type": st["ledger_action_type"], "claim": ctx.extra.get("claim_result"), "safety": pre_send_safety},
            }

        cur_url_pre_enter = pre_send_safety["url"] or str(c.eval_js("location.href") or "")
        if extract_aweme_id(cur_url_pre_enter) != aweme_id:
            return {
                "dispatched": False, "error": "url_aweme_id_drifted", "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                "payload": {"drifted": True, "expected_aweme_id": aweme_id, "actual_aweme_id": extract_aweme_id(cur_url_pre_enter), "url": cur_url_pre_enter, "claim": ctx.extra.get("claim_result")},
            }

        pre_enter_sig = read_draft_signals(c, st["input_idx"], target_nonce=st["input_nonce"])
        if not check_three_signals(pre_enter_sig) or not verify_draft_text(pre_enter_sig.get("draft_text") or "", text)["matched"]:
            d = diag.capture_failure_diag(c, "lost_focus_or_text_before_enter", hint={"aweme_id": aweme_id, "page_type": st["page_type"]})
            clear_draft_editor(c, st["input_idx"], target_nonce=st["input_nonce"])
            st["composer_dirty"] = False
            return {
                "dispatched": False, "error": "lost_focus_or_text_before_enter", "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                "payload": {"reply_to": reply_to or None, "ledger_target": st["ledger_target"], "ledger_action_type": st["ledger_action_type"], "claim": ctx.extra.get("claim_result"), **d},
            }

        try:
            c.pause_media()
        except Exception:
            pass

        before_cids = {
            str(it.get("cid") or "").strip()
            for it in list(st["snap_before"].get("dom_items") or []) + list(st["snap_before"].get("comments") or [])
            if isinstance(it, dict) and str(it.get("cid") or "").strip()
        }
        if is_reply:
            for r in st.get("thread_replies_before") or []:
                if isinstance(r, dict) and str(r.get("cid") or "").strip():
                    before_cids.add(str(r.get("cid")).strip())
            try:
                nested_before = collect_dom_comment_items_with_meta(c, include_nested=True)
                for it in (nested_before.get("items") if isinstance(nested_before, dict) else None) or []:
                    if isinstance(it, dict) and str(it.get("cid") or "").strip():
                        before_cids.add(str(it.get("cid")).strip())
            except Exception:
                pass
            before_same_text_dom = count_matching_all_dom_comments(c, text, item_nonce=st["item_nonce"])
        else:
            before_same_text_dom = sum(
                1 for item in st["snap_before"]["dom_items"]
                if _comment_text_matches(item.get("text") or "", text)
            )

        c.events.clear()
        net.reset_publish()
        st["composer_dirty"] = False
        ctx.dispatched = True
        t_enter = time.time()
        c.dispatch_key("Enter", "Enter", 13)
        return {
            "dispatched": True,
            "before_same_text_dom": before_same_text_dom,
            "before_cids": before_cids,
            "t_enter": t_enter,
        }

    def _verify(ctx: WriteWorkflowContext, disp: Dict[str, Any]) -> Dict[str, Any]:
        c, aweme_id = ctx.cdp, st["aweme_id"]
        before_same_text_dom = int(disp.get("before_same_text_dom") or 0)
        before_cids = set(disp.get("before_cids") or ())
        publish_res: Optional[Dict[str, Any]] = None
        toast_text = ""
        dom_matched = False
        dom_cid = ""
        dom_reply_id = ""
        reply_parent_cid = str((st.get("reply_target_info") or {}).get("cid") or "").strip() if is_reply else ""
        author_hint = str(getattr(args, "author", "") or "").strip()

        def _pick_pub() -> Optional[Dict[str, Any]]:
            if not net.publish_responses:
                return None
            for r in reversed(net.publish_responses):
                if r.get("parse_ok"):
                    return r
            return net.publish_responses[-1]

        t_enter = float(disp.get("t_enter") or time.time())
        wait_dl = t_enter + 5.5
        max_wait_dl = t_enter + 12.0
        got_xhr_ts: Optional[float] = None
        unparsed_dom_ts: Optional[float] = None
        while time.time() < wait_dl:
            c.pump_events(0.30)
            net.collect(c, include_unfinished_publish=False)
            cand_pub = _pick_pub()
            if cand_pub is not None:
                if publish_res is None or (not publish_res.get("parse_ok") and cand_pub.get("parse_ok")):
                    publish_res = cand_pub
                if got_xhr_ts is None:
                    got_xhr_ts = time.time()
                if publish_res.get("status_code") not in (None, 0):
                    time.sleep(0.35)
                    toast_text = safety.capture_visible_toast(c) or toast_text
                    break

            if is_reply:
                after_same_text_dom = count_matching_all_dom_comments(c, text, item_nonce=st["item_nonce"])
                if after_same_text_dom > before_same_text_dom:
                    dom_matched = True
                if dom_matched and not dom_cid and not (publish_res and publish_res.get("cid")):
                    try:
                        col_now = collect_dom_comment_items_with_meta(c, include_nested=True)
                        c_items = (col_now.get("items") if isinstance(col_now, dict) else None) or []
                        dc_hit, dr_hit = extract_new_dom_comment_cid(
                            c_items, text, before_cids, author_hint=author_hint, parent_cid=reply_parent_cid
                        )
                        if dc_hit:
                            dom_cid = dc_hit
                            dom_reply_id = dr_hit or dom_reply_id
                    except Exception:
                        pass
            else:
                snap_now = read_comments_snapshot(c, net, aweme_id=aweme_id)
                after_same_text_dom = sum(1 for item in snap_now["dom_items"] if _comment_text_matches(item.get("text") or "", text))
                dc_hit, _ = extract_new_dom_comment_cid(
                    snap_now["dom_items"], text, before_cids, author_hint=author_hint
                )
                if dc_hit:
                    dom_cid = dc_hit
                if after_same_text_dom > before_same_text_dom or bool(dom_cid):
                    dom_matched = True

            pub_cid = str((publish_res or {}).get("cid") or "").strip()
            if (net.publish_requests and not net.publish_responses) or (dom_matched and not pub_cid and not dom_cid):
                wait_dl = max(wait_dl, max_wait_dl)

            if not net.publish_responses and time.time() >= wait_dl - 0.8:
                net.collect(c, include_unfinished_publish=True)
                cand_pub = _pick_pub()
                if cand_pub is not None:
                    publish_res = cand_pub
                    pub_cid = str(publish_res.get("cid") or "").strip()
                    if got_xhr_ts is None:
                        got_xhr_ts = time.time()
                    if publish_res.get("status_code") not in (None, 0):
                        time.sleep(0.35)
                        toast_text = safety.capture_visible_toast(c) or toast_text
                        break

            if publish_res and dom_matched:
                if pub_cid or dom_cid:
                    break
                if not publish_res.get("parse_ok"):
                    if unparsed_dom_ts is None:
                        unparsed_dom_ts = time.time()
                        wait_dl = max(wait_dl, min(max_wait_dl, unparsed_dom_ts + 1.5))
                    elif time.time() - unparsed_dom_ts >= 1.5:
                        break
                else:
                    break
            if publish_res and publish_res.get("status_code") == 0 and pub_cid and got_xhr_ts and (time.time() - got_xhr_ts >= 1.8):
                break

        net.collect(c, include_unfinished_publish=True)
        cand_pub = _pick_pub()
        if cand_pub is not None and (publish_res is None or (not publish_res.get("parse_ok") and cand_pub.get("parse_ok"))):
            publish_res = cand_pub
        if not toast_text and (not publish_res or publish_res.get("status_code") != 0):
            toast_text = safety.capture_visible_toast(c)

        snap_post = read_comments_snapshot(c, net, aweme_id=aweme_id)
        if is_reply:
            after_same_text_dom = count_matching_all_dom_comments(c, text, item_nonce=st["item_nonce"])
            if after_same_text_dom > before_same_text_dom:
                dom_matched = True
            if dom_matched and not dom_cid and not (publish_res and publish_res.get("cid")):
                try:
                    col_post = collect_dom_comment_items_with_meta(c, include_nested=True)
                    c_items_post = (col_post.get("items") if isinstance(col_post, dict) else None) or []
                    dc_hit, dr_hit = extract_new_dom_comment_cid(
                        c_items_post, text, before_cids, author_hint=author_hint, parent_cid=reply_parent_cid
                    )
                    if dc_hit:
                        dom_cid = dc_hit
                        dom_reply_id = dr_hit or dom_reply_id
                except Exception:
                    pass
        else:
            after_same_text_dom = sum(1 for item in snap_post["dom_items"] if _comment_text_matches(item.get("text") or "", text))
            if not dom_cid:
                dc_hit, _ = extract_new_dom_comment_cid(
                    snap_post["dom_items"], text, before_cids, author_hint=author_hint
                )
                if dc_hit:
                    dom_cid = dc_hit
            if after_same_text_dom > before_same_text_dom or bool(dom_cid):
                dom_matched = True

        post_safety = check_safety(c)
        post_url = post_safety["url"] or str(c.eval_js("location.href") or "")
        post_drifted = extract_aweme_id(post_url) != aweme_id

        candidate_cid = str((publish_res or {}).get("cid") or dom_cid or "").strip()
        xhr_explicit_reject = bool(
            publish_res is not None
            and (
                (publish_res.get("status_code") not in (None, 0))
                or (isinstance(publish_res.get("http_status"), int) and 400 <= int(publish_res["http_status"]) < 500)
            )
        )
        insert_ids_check: Optional[Dict[str, Any]] = None
        insert_ids_verified = False
        if (
            not is_reply
            and candidate_cid
            and not xhr_explicit_reject
            and not post_drifted
            and not post_safety.get("captcha_detected")
            and not post_safety.get("login_expired")
        ):
            tpl_q = net.get_latest_comment_list_query()
            insert_ids_check = verify_comment_by_insert_ids(
                c, aweme_id=aweme_id, cid=candidate_cid, template_query=tpl_q
            )
            if (
                insert_ids_check.get("attempted")
                and insert_ids_check.get("ok")
                and not insert_ids_check.get("matched")
            ):
                time.sleep(0.60)
                insert_ids_check = verify_comment_by_insert_ids(
                    c, aweme_id=aweme_id, cid=candidate_cid, template_query=tpl_q
                )
            insert_ids_verified = bool(insert_ids_check.get("matched"))

        outcome = classify_publish_outcome(
            publish_res=publish_res,
            dom_matched=dom_matched,
            post_captcha=bool(post_safety.get("captcha_detected")),
            post_login_expired=bool(post_safety.get("login_expired")),
            post_drifted=post_drifted,
            toast_text=toast_text,
            action=ctx.action_type,
            dom_cid=dom_cid,
            dom_reply_id=dom_reply_id,
            insert_ids_verified=insert_ids_verified,
        )
        if outcome["pause_for_human"]:
            log_safety_pause(f"comment_submit_{outcome['reason']}", f"aweme={aweme_id} task={task_id}", db_path=ctx.db_path)
        else:
            log_info_event(
                f"comment_{outcome['ledger_status'].lower()}",
                f"task={task_id} aweme={aweme_id} cid={outcome['cid'] or ''} reason={outcome['reason']}",
                db_path=ctx.db_path,
            )

        failure_diag: Dict[str, Any] = {}
        if outcome["ledger_status"] != ledger.STATUS_CONFIRMED and not outcome["pause_for_human"]:
            failure_diag = diag.capture_failure_diag(
                c,
                f"{ctx.action_type}_{outcome['ledger_status'].lower()}",
                hint={"aweme_id": aweme_id, "reason": outcome["reason"]},
            )

        shot_info = None
        shot_arg = getattr(args, "screenshot", "")
        if shot_arg and shot_arg != DEFAULT_DRYRUN_SHOT and str(shot_arg).lower() != "none":
            try:
                shot_info = c.capture_jpeg(Path(shot_arg), quality=75)
            except Exception:
                pass

        return {
            "status": outcome["ledger_status"],
            "cid": outcome["cid"],
            "dom_cid": dom_cid or None,
            "insert_ids_verified": insert_ids_verified,
            "insert_ids_check": insert_ids_check,
            "detail": outcome["reason"],
            "error": outcome["reason"],
            "exit_code": outcome["exit_code"],
            "rate_limited": bool(outcome.get("rate_limited")),
            "cooldown_reason": f"{ctx.action_type}:{outcome.get('reason') or 'rate_limited'}",
            "captcha_or_auth": bool(outcome["pause_for_human"]),
            "skip_pause_log": True,
            "skip_diag": True,
            "outcome": outcome,
            "payload": {
                "reply_to": reply_to or None,
                "reply_target": st["reply_target_info"],
                "reply_mode": st["reply_mode_info"],
                "ledger_target": ctx.target_key,
                "ledger_action_type": ctx.action_type,
                "page_type": st["page_type"],
                "url": post_url,
                "drifted": post_drifted,
                "cid": outcome["cid"],
                "dom_cid": dom_cid or None,
                "reply_id": outcome.get("reply_id"),
                "xhr_confirmed": outcome["xhr_confirmed"],
                "dom_confirmed": outcome["dom_confirmed"],
                "insert_ids_verified": insert_ids_verified,
                "insert_ids_check": insert_ids_check,
                "dual_verified": outcome["dual_verified"],
                "rate_limited": bool(outcome.get("rate_limited", False)),
                "reason": outcome["reason"],
                "error_code": outcome.get("error_code"),
                "error_category": outcome.get("error_category"),
                "human_message": outcome.get("human_message", ""),
                "retryable": bool(outcome.get("retryable", False)),
                "toast_text": outcome.get("toast_text", ""),
                "claim": ctx.extra.get("claim_result"),
                "publish_xhr": publish_res,
                "publish_requests": net.publish_requests,
                "publish_failures": net.publish_failures,
                "input_locate": st["loc"],
                "signals": st["signals"],
                "draft_verify": st["draft_check"],
                "dedupe": st["dedupe"],
                "comments_before": st["comments_before_summary"],
                "comments_after": {
                    "xhr_total": snap_post["xhr_total"],
                    "dom_item_count": snap_post["dom_item_count"],
                    "header_count": snap_post["header_count"],
                    "dom_matched": dom_matched,
                    "dom_cid": dom_cid or None,
                },
                "safety_after": post_safety,
                "screenshot": shot_info,
                **failure_diag,
            },
        }

    def _cleanup(ctx: WriteWorkflowContext) -> None:
        if not ctx.dry_run and not ctx.dispatched and st["composer_dirty"]:
            try:
                _close_or_clear_draft(ctx.cdp)
            except Exception:
                pass
        for nonce in (st["input_nonce"], st["reply_btn_nonce"], st["item_nonce"]):
            if nonce:
                interact.clear_element_tag(ctx.cdp, nonce)

    def _on_park(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        try:
            return park_work_and_refocus_chat(ctx.cdp, ctx.cdp.target_id)
        except Exception as pe:
            return {"parked": False, "error": repr(pe)[:160]}

    def _format(ctx: WriteWorkflowContext, payload: Dict[str, Any], code: int) -> Tuple[Dict[str, Any], int]:
        payload["aweme_id"] = st["aweme_id"] or expected_id
        payload["task_id"] = task_id
        payload.setdefault("reply_to", reply_to or None)
        payload["fsm_state_initial"] = fsm_initial
        if st["ledger_target"]:
            payload.setdefault("ledger_target", st["ledger_target"])
            payload.setdefault("ledger_action_type", st["ledger_action_type"])
        if ctx.cdp is not None:
            payload["target_id"] = getattr(ctx.cdp, "target_id", "")
            if not owns_cdp:
                payload["park"] = {"parked": False, "skipped": True, "shared_session": True}
            elif no_park and "park" not in payload:
                payload["park"] = {"parked": False, "skipped": True}

        if code == EXIT_BLOCKED_GATE and payload.get("error") == "send_env_disabled":
            payload["error"] = "blocked_by_send_env"
            payload["blocked_by"] = ["send.env_DOUYIN_BOT_ALLOW_SEND!=1"]
            payload["dry_run"] = True
        elif code == EXIT_BLOCKED_GATE and "ledger_precheck" in payload and not ctx.claimed and payload.get("error") != "audit_not_reliable_refuse_retry":
            payload["error"] = "blocked_by_ledger_state"
            payload["hint"] = "UNKNOWN_NEED_AUDIT/SENDING never auto-retries; pass --audit-retry only to perform read-only audit first."
        elif code == EXIT_OK and payload.get("skipped") and payload.get("ledger_status") == ledger.STATUS_CONFIRMED and "dedupe" not in payload:
            payload["already_confirmed"] = True

        if st["dedupe"]:
            payload.setdefault("dedupe", st["dedupe"])
            if st["dedupe"].get("warning"):
                payload.setdefault("warning", st["dedupe"]["warning"])

        outcome = (ctx.verify_result or {}).get("outcome")
        if isinstance(outcome, dict) and ctx.dispatched:
            payload["sent"] = True
            if outcome.get("pause_for_human"):
                payload["ok"] = False
                code = EXIT_CAPTCHA_OR_AUTH
            if outcome.get("ledger_status") == ledger.STATUS_CONFIRMED:
                try:
                    t_uid = t_sec = t_nick = ""
                    if is_reply:
                        rt = st.get("reply_target_info") if isinstance(st.get("reply_target_info"), dict) else {}
                        rx = st.get("reply_target_xhr") if isinstance(st.get("reply_target_xhr"), dict) else {}
                        t_uid = str(rt.get("author_uid") or rt.get("uid") or rx.get("author_uid") or rx.get("uid") or "").strip()
                        t_sec = str(rt.get("author_sec_uid") or rt.get("sec_uid") or rx.get("author_sec_uid") or rx.get("sec_uid") or "").strip()
                        t_nick = str(rt.get("author") or rx.get("author") or "").strip()
                    else:
                        det = net.get_detail_for_aweme(st["aweme_id"]) or {}
                        t_uid = str(det.get("author_uid") or "").strip()
                        t_sec = str(det.get("author_sec_uid") or "").strip()
                        t_nick = str(det.get("author_nickname") or "").strip()
                    if t_uid or t_sec:
                        prof = user_index.record_interaction(
                            act=ctx.action_type,
                            target=str(payload.get("cid") or st["aweme_id"])[:64],
                            dedupe_within_recent=True,
                            uid=t_uid,
                            sec_uid=t_sec,
                            nickname=t_nick,
                            db_path=ctx.db_path,
                        )
                        if prof is not None:
                            payload["user_key"] = prof["user_key"]
                except Exception:
                    pass
        return payload, code

    wf = WriteWorkflowRunner(
        action_type=ledger_action_type,
        target_key=initial_lkey,
        task_id=task_id or None,
        tab_role="work",
        dry_run=not want_send,
        audit_retry=bool(args.audit_retry),
        max_attempts=args.max_attempts,
        ledger_block_exit_code=EXIT_BLOCKED_GATE,
        cdp=cdp_client,
        park_on_exit=(owns_cdp and not no_park),
        budget=budget,
        db_path=db_path,
        send_env_file=send_env_file,
        diag_tag=ledger_action_type,
    )
    try:
        return wf.run(
            open_session=_open_session,
            navigate_and_prepare=_navigate_and_prepare,
            safety_check=_safety_check,
            audit_remote=_audit_remote,
            locate_and_prepare=_locate_and_prepare,
            dispatch=_dispatch,
            verify=_verify,
            cleanup=_cleanup,
            on_park=_on_park,
            format_result=_format,
        )
    except Exception as exc:
        if isinstance(exc, AssertionError) or "Safety abort" in str(exc):
            raise
        return {
            "ok": False,
            "dry_run": not want_send,
            "sent": False,
            "error": repr(exc)[:300],
            "aweme_id": st["aweme_id"] or expected_id,
            "task_id": task_id,
            "reply_to": reply_to or None,
            "ledger_target": st["ledger_target"] or None,
            "ledger_action_type": st["ledger_action_type"],
        }, EXIT_RUNTIME_ERR


def add_comment_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("target_pos", nargs="?", default=None, help="目标作品 aweme_id 或 /note/ /video/ URL（也可使用 --target）")
    parser.add_argument("text_pos", nargs="?", default=None, help="评论文本（也可使用 --text）")
    parser.add_argument("--target", dest="target_opt", default=None, help="目标作品 aweme_id 或 URL")
    parser.add_argument("--text", dest="text_opt", default=None, help="评论文本")
    parser.add_argument("--task-id", default="", help="幂等账本 task_id（--send 时必填；dry-run 时用于只读预检）")
    parser.add_argument("--reply-to", default="", help="楼中楼回复指定评论（支持 cid、'作者:片段'、作者昵称或评论文本片段）")
    parser.add_argument("--type", choices=["auto", "note", "video", "article"], default="auto", help="作品页类型提示（默认 auto）")

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--send", action="store_true", default=False, help="显式真发（须同时满足 send.env 总闸放行）")
    mode_group.add_argument("--dry-run", action="store_true", default=False, help="仅演练到填字验真不按 Enter（默认行为）")

    parser.add_argument("--dedupe", choices=["any", "same-text", "off"], default="same-text", help="评论区查重策略：same-text=仅同文跳过（默认）；any=作者已有任意评论即跳过；off=关闭评论区查重")
    parser.add_argument("--author", default=config.get_default_self_author(), help="查重匹配的己方昵称（默认读取 DOUYIN_BOT_SELF_NICKNAME 或 send.env）")
    parser.add_argument("--audit-retry", action="store_true", default=False, help="仅当只读审计确认远端不存在时，才将 SENDING/UNKNOWN_NEED_AUDIT 释放为 FAILED_DEFINITE 并尝试补发")
    parser.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2，上限 5）")
    parser.add_argument("--screenshot", default=DEFAULT_DRYRUN_SHOT, help=f"截图路径（dry-run 默认 {DEFAULT_DRYRUN_SHOT}，传 none 禁用）")
    parser.add_argument("--keep-draft", action="store_true", default=False, help="dry-run 验真后保留输入框文本不清空")
    parser.add_argument("--no-park", action="store_true", default=False, help="结束后不停泊 work Tab（批量连跑时使用）")
    parser.add_argument("--reuse-if-loaded", action="store_true", default=False, help="若 work Tab 已在目标作品页上则跳过重新导航")
    parser.add_argument("--timeout", type=float, default=DEFAULT_COMMENT_TIMEOUT, help=f"总超时秒数（默认 {int(DEFAULT_COMMENT_TIMEOUT)}，0=不限）")
    parser.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
    parser.add_argument("--lock-wait", type=float, default=60.0, help="自动套锁等待秒数（默认 60）")
    parser.add_argument("--lock-timeout", type=float, default=180.0, help="自动套锁超时秒数（默认 180）")
    parser.add_argument("--no-lock", action="store_true", default=False, help="跳过自动经 run-with-lock.sh 套锁")


def cmd_comment(args: argparse.Namespace) -> None:
    try:
        raw_target, text = _resolve_args_fields(args)
        parse_target(raw_target, args.type)
    except ValueError as e:
        print(json.dumps(sanitize_surrogates({"ok": False, "error": str(e), "sent": False}), ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    text_ok, text_err = validate_comment_text(text)
    if not text_ok:
        print(json.dumps(sanitize_surrogates({"ok": False, "error": text_err, "sent": False}), ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    if getattr(args, "send", False) and not (getattr(args, "task_id", "") or "").strip():
        print(json.dumps({"ok": False, "error": "missing_--task-id_required_for_--send", "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    if not getattr(args, "no_lock", False):
        _maybe_reexec_with_lock(
            lock_wait=float(getattr(args, "lock_wait", 60.0)),
            lock_timeout=float(getattr(args, "lock_timeout", 180.0)),
            owner="comment",
        )

    result, exit_code = run_comment(args)
    print(json.dumps(maybe_prepare_json_output(result), ensure_ascii=False))
    sys.exit(exit_code)


def register_comment_subparser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "comment",
        help="作品评论原子命令（work Tab + 6 步定位 + 通用富文本三信号 + 账本幂等 + 双验真，默认 dry-run）",
    )
    add_comment_arguments(p)
    p.set_defaults(fn=cmd_comment)
    return p


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Douyin atomic work-comment CLI (default dry-run; explicit --send required)"
    )
    add_comment_arguments(parser)
    args = parser.parse_args()
    cmd_comment(args)


__all__ = [
    "CDPClient",
    "load_send_env",
    "db_get_state",
    "log_safety_pause",
    "log_info_event",
    "list_page_tabs",
    "browser_cdp_call",
    "get_work_tab",
    "park_work_and_refocus_chat",
    "_resolve_args_fields",
    "run_comment",
    "add_comment_arguments",
    "cmd_comment",
    "register_comment_subparser",
    "main",
]
