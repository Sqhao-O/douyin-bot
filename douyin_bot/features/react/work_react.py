#!/usr/bin/env python3
"""douyin_bot.features.react.work_react — Work like/favorite executor powered by WriteWorkflowRunner."""
from __future__ import annotations

import argparse
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.runtime import user_index
from douyin_bot.runtime.workflow import WriteWorkflowContext, WriteWorkflowRunner
from .common import (
    BUTTON_MIN_SIZE,
    DEFAULT_COMMENT_LIKE_TIMEOUT,
    DEFAULT_HEARTBEAT_INTERVAL,
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_RUNTIME_ERR,
    SEND_ENV_FILE,
    STATE_DB,
    ReactNetworkCapture,
    cdpmod,
    da,
    dc,
    get_action_spec,
    poll_and_classify_react_submit,
)
from .work_react_helpers import (
    _resolve_target_arg,
    locate_and_prepare_button,
    read_react_state,
    select_click_target,
)

_REACT_HYDRATE_FN = """(function(args) {
    const p = location.pathname || '';
    const di = document.querySelector('[data-e2e="detail-video-info"]');
    const hasDetailBar = Boolean(di && di.getBoundingClientRect().height > 0 && di.querySelector('svg'));
    if (args.allow_article_early && p.startsWith('/article/') && hasDetailBar) return true;
    const anchors = [...document.querySelectorAll('[data-e2e="' + args.e2e_attr + '"]')];
    const hasState = anchors.some(el => Boolean(el.getAttribute('data-e2e-state')));
    if (!hasState) return false;
    const anyVisAnchor = anchors.some(el => {
        const r = el.getBoundingClientRect();
        return r.width >= args.btn_min && r.height >= args.btn_min;
    });
    return anyVisAnchor || hasDetailBar;
})"""


def run_react(
    action_type: str,
    args: argparse.Namespace,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
    cdp_client: Optional[Any] = None,
) -> Tuple[Dict[str, Any], int]:
    """Execute work `like` / `favorite` via unified 12-step WriteWorkflowRunner (supports single-session `cdp_client`)."""
    if action_type == "comment_like":
        from .comment_like import run_comment_like
        return run_comment_like(args, db_path=db_path, send_env_file=send_env_file)

    t0 = time.time()
    spec = get_action_spec(action_type)
    try:
        raw_target = _resolve_target_arg(args)
        target_url, expected_id, _type_hint = dc.parse_target(raw_target, args.type)
    except ValueError as e:
        return {"ok": False, "action": action_type, "error": str(e), "clicked": False, "sent": False}, EXIT_INVALID_ARG

    if args.max_attempts < 1 or args.max_attempts > 5:
        return {"ok": False, "action": action_type, "error": f"invalid_max_attempts:{args.max_attempts}", "clicked": False, "sent": False}, EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", None) or "").strip()
    if want_send and not task_id:
        return {"ok": False, "action": action_type, "error": "missing_--task-id_required_for_--send", "clicked": False, "sent": False}, EXIT_INVALID_ARG

    dry_blocked_by: List[str] = []
    if not want_send:
        dry_blocked_by.append("--dry-run" if getattr(args, "dry_run", False) else "dry_run_default_missing_--send")

    fsm_initial = dc.db_get_state("fsm_state", "IDLE", db_path=db_path)
    dry_precheck: Optional[Dict[str, Any]] = None
    if not want_send and task_id and expected_id:
        ex_dry = da.get_action(task_id, expected_id, action_type, db_path=db_path) if Path(db_path).exists() else None
        dry_precheck = dc.evaluate_ledger_precheck(ex_dry, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry))

    net = ReactNetworkCapture(action_type)
    budget = dc.ActionBudget(
        timeout_s=float(getattr(args, "timeout", DEFAULT_COMMENT_LIKE_TIMEOUT)),
        heartbeat_s=float(getattr(args, "heartbeat", DEFAULT_HEARTBEAT_INTERVAL)),
    )
    no_park = bool(getattr(args, "no_park", False))
    owns_cdp = cdp_client is None
    st: Dict[str, Any] = {
        "aweme_id": expected_id or "",
        "cur_url": "",
        "page_type": "video",
        "playback": {},
        "probed": False,
        "state_before": None,
        "dom_snap": {},
        "loc": {},
    }

    def _open_session(ctx: WriteWorkflowContext) -> Any:
        work_tab = dc.get_work_tab()
        if dc.is_chat_url(work_tab.get("url", "")):
            raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")
        return dc.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))

    def _navigate_and_prepare(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        nonlocal dry_precheck
        c = ctx.cdp
        c.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        c.bring_to_front()
        try:
            c.eval_js("document.querySelectorAll('video,audio').forEach(m => { try { m.pause(); m.muted = true; } catch(e){} }); true;", timeout=4.0)
        except Exception:
            pass
        reuse_loaded = False
        if getattr(args, "reuse_if_loaded", False) and expected_id:
            try:
                reuse_loaded = dc.extract_aweme_id(str(c.eval_js("location.href", timeout=4.0) or "")) == expected_id
            except Exception:
                reuse_loaded = False
        c.events.clear()
        if not reuse_loaded:
            c.call("Page.navigate", {"url": target_url}, timeout=20.0)

        h_args = {"allow_article_early": (action_type == "favorite"), "e2e_attr": spec["e2e_attr"] or "", "btn_min": float(BUTTON_MIN_SIZE)}
        hydrate_dl = time.time() + 15.0
        while time.time() < hydrate_dl and not ctx.budget.expired():
            ctx.budget.beat("react_hydrate", f"action={action_type} target={st['aweme_id'] or raw_target}")
            c.pump_events(0.25)
            net.drain(c)
            try:
                call_fn = getattr(c, "call_js_fn", None)
                ready = call_fn(_REACT_HYDRATE_FN, args=h_args) if callable(call_fn) else c.eval_js(_REACT_HYDRATE_FN)
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc):
                    time.sleep(0.30)
                    continue
                raise
            if ready:
                break
            if time.time() - t0 > 3.0:
                try:
                    early = dc.check_safety(c)
                    if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                        break
                except RuntimeError as exc:
                    if dc._is_transient_nav_error(exc):
                        time.sleep(0.30)
                        continue
                    raise
        time.sleep(0.5)
        net.collect(c)

        page_s: Dict[str, Any] = {}
        for _att in range(4):
            try:
                page_s = dc.check_safety(c)
                break
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc) and _att < 3:
                    time.sleep(0.5)
                    c.pump_events(0.25)
                    net.collect(c)
                    continue
                raise
        ctx.extra["page_safety"] = page_s
        if page_s.get("captcha_detected") or page_s.get("login_expired") or page_s.get("unavailable"):
            return {"ok": True, "target_key": ctx.target_key or "pending"}

        cur_url = page_s.get("url") or str(c.eval_js("location.href") or "")
        st["cur_url"] = cur_url
        if dc.is_chat_url(cur_url):
            return {"ok": False, "error": "unexpected_redirect_to_chat", "skip_diag": True, "payload": {"url": cur_url}}

        actual_id = dc.extract_aweme_id(cur_url)
        if expected_id:
            if actual_id != expected_id:
                return {"ok": False, "error": "url_aweme_id_drifted", "skip_diag": True, "payload": {"drifted": True, "expected_aweme_id": expected_id, "actual_aweme_id": actual_id, "url": cur_url}}
            st["aweme_id"] = expected_id
        else:
            if not actual_id:
                return {"ok": False, "error": "cannot_resolve_aweme_id_from_redirect", "skip_diag": True, "payload": {"url": cur_url}}
            st["aweme_id"] = actual_id
            if not want_send and task_id:
                ex_r = da.get_action(task_id, actual_id, action_type, db_path=db_path) if Path(db_path).exists() else None
                dry_precheck = dc.evaluate_ledger_precheck(ex_r, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry))
        return {"ok": True, "target_key": st["aweme_id"], "payload": {"aweme_id": st["aweme_id"], "url": cur_url}}

    def _safety_check(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        ps = dict(ctx.extra.get("page_safety") or dc.check_safety(ctx.cdp))
        if ps.get("unavailable"):
            ps["error"] = "work_unavailable"
            ps["payload"] = {"url": ps.get("url", "")}
        return ps

    def _probe_initial_state(ctx: WriteWorkflowContext) -> None:
        if st["probed"]:
            return
        st["playback"] = dc.read_and_stop_playback(ctx.cdp)
        st["page_type"] = dc.detect_page_type(ctx.cdp, detail_info=net.get_detail_for_aweme(st["aweme_id"]))
        st["state_before"], st["dom_snap"] = read_react_state(ctx.cdp, net, action_type, aweme_id=st["aweme_id"], check_xhr=True)
        st["probed"] = True

    def _check_article_unsupported(ctx: WriteWorkflowContext) -> Optional[Dict[str, Any]]:
        if action_type == "favorite" and st["page_type"] == "article" and st["state_before"]["state"] != "active":
            probe_loc = select_click_target(
                action_type=action_type,
                state_candidates=st["dom_snap"].get("state_candidates") or [],
                detail_bar=st["dom_snap"].get("detail_bar"),
                expected_aweme_id=st["aweme_id"],
                viewport=st["dom_snap"].get("viewport"),
            )
            if not probe_loc.get("found"):
                if not ctx.dry_run and task_id:
                    da.init_schema(ctx.db_path)
                    da.mark(task_id, st["aweme_id"], action_type, da.STATUS_FAILED_DEFINITE, detail="favorite_unsupported_on_article", upsert=True, db_path=ctx.db_path)
                return {
                    "ok": False, "error": "favorite_unsupported_on_article", "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                    "payload": {
                        "status": "unsupported", "already": False, "clicked": False,
                        "reason": probe_loc.get("reason", "favorite_button_not_rendered_on_article"),
                        "error_code": None, "error_category": "unsupported_on_article",
                        "human_message": "抖音网页版长文(/article/)页面暂未提供可见收藏按钮",
                        "retryable": False, "toast_text": "", "page_type": st["page_type"], "url": st["cur_url"],
                        "playback": st["playback"], "state_before": st["state_before"], "button_locate": probe_loc,
                        "ledger_precheck": ctx.extra.get("ledger_precheck") or dry_precheck,
                        "ledger_status": da.STATUS_FAILED_DEFINITE if (not ctx.dry_run and task_id) else None,
                    },
                }
        return None

    def _audit_remote(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        _probe_initial_state(ctx)
        art = _check_article_unsupported(ctx)
        if art is not None:
            return {"error": art["error"], "exit_code": art["exit_code"], "payload": art["payload"]}
        sb = st["state_before"]
        if sb["state"] == "active":
            loc_ro = locate_and_prepare_button(ctx.cdp, action_type, st["aweme_id"], st["dom_snap"], allow_scroll=False)
            dc.log_info_event(f"{action_type}_already_confirmed", f"task={task_id} aweme={st['aweme_id']} detail=audit_confirmed_active_remote", db_path=ctx.db_path)
            return {
                "confirmed": True, "detail": "audit_confirmed_active_remote",
                "payload": {
                    "status": "already", "already": True, "would_click": False, "clicked": False, "blocked_by": [],
                    "page_type": st["page_type"], "url": st["cur_url"], "drifted": False, "playback": st["playback"],
                    "state_before": sb, "button_locate": loc_ro, "ledger_precheck": ctx.extra.get("ledger_precheck"),
                    "submit_requests": net.submit_requests, "screenshot": None,
                },
            }
        if sb["state"] == "inactive":
            return {"absent": True, "detail": "audit_confirmed_inactive_remote"}
        return {
            "error": "audit_not_reliable_refuse_retry", "exit_code": EXIT_BLOCKED_GATE,
            "payload": {
                "status": "unclear", "already": False, "clicked": False,
                "page_type": st["page_type"], "url": st["cur_url"], "playback": st["playback"],
                "state_before": sb, "ledger_precheck": ctx.extra.get("ledger_precheck"),
            },
        }

    def _locate_and_prepare(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        _probe_initial_state(ctx)
        art = _check_article_unsupported(ctx)
        if art is not None:
            return art
        c, aweme_id, sb = ctx.cdp, st["aweme_id"], st["state_before"]
        lpre = ctx.extra.get("ledger_precheck") if not ctx.dry_run else dry_precheck

        if sb["state"] not in ("active", "inactive"):
            d = cdpmod.capture_failure_diag(c, f"{action_type}_state_unclear", hint={"aweme_id": aweme_id, "page_type": st["page_type"]})
            return {
                "ok": False, "error": "state_unclear_refuse_click", "skip_diag": True,
                "payload": {"status": "unclear", "already": False, "clicked": False, "page_type": st["page_type"], "url": st["cur_url"], "playback": st["playback"], "state_before": sb, "ledger_precheck": lpre, **d},
            }

        if sb["state"] == "active":
            loc_ro = locate_and_prepare_button(c, action_type, aweme_id, st["dom_snap"], allow_scroll=False)
            shot_info = None
            if ctx.dry_run:
                shot_arg = getattr(args, "screenshot", spec["default_dryrun_shot"])
                if shot_arg and str(shot_arg).lower() != "none":
                    c.bring_to_front()
                    time.sleep(0.08)
                    shot_info = c.capture_jpeg(Path(shot_arg), quality=75)
            else:
                dc.log_info_event(f"{action_type}_already_confirmed", f"task={task_id} aweme={aweme_id} detail=already_active_remote", db_path=ctx.db_path)
            return {
                "ok": True, "already_satisfied": True, "detail": "already_active_remote",
                "payload": {
                    "status": "already", "already": True, "would_click": False, "clicked": False,
                    "blocked_by": dry_blocked_by if ctx.dry_run else [],
                    "page_type": st["page_type"], "url": st["cur_url"], "drifted": False, "playback": st["playback"],
                    "state_before": sb, "button_locate": loc_ro, "ledger_precheck": lpre,
                    "submit_requests": net.submit_requests, "screenshot": shot_info,
                },
            }

        loc = locate_and_prepare_button(c, action_type, aweme_id, st["dom_snap"], allow_scroll=True)
        st["loc"] = loc
        if not loc.get("found"):
            d = cdpmod.capture_failure_diag(c, f"{action_type}_button_not_found", hint={"aweme_id": aweme_id, "page_type": st["page_type"]})
            return {
                "ok": False, "error": f"{action_type}_button_not_found", "skip_diag": True,
                "payload": {"status": "inactive", "already": False, "clicked": False, "page_type": st["page_type"], "url": st["cur_url"], "playback": st["playback"], "state_before": sb, "button_locate": loc, **d},
            }

        occ = loc.get("occlusion") or {}
        if not occ.get("ok"):
            occ_s = dc.check_safety(c)
            if occ.get("hit_is_login_or_captcha") or occ_s["captcha_detected"] or occ_s["login_expired"]:
                reason = "occluded_by_login_or_captcha_refused" if occ.get("hit_is_login_or_captcha") else ("captcha_detected" if occ_s["captcha_detected"] else "login_expired")
                dc.log_safety_pause(f"{action_type}_{reason}", f"aweme={aweme_id}", db_path=ctx.db_path)
                return {"ok": False, "error": reason, "exit_code": EXIT_CAPTCHA_OR_AUTH, "skip_diag": True, "payload": {"clicked": False, "button_locate": loc, "safety": occ_s}}
            d = cdpmod.capture_failure_diag(c, f"{action_type}_button_occluded", hint={"aweme_id": aweme_id, "page_type": st["page_type"], "hit_tag": occ.get("hit_tag", "")})
            return {"ok": False, "error": f"{action_type}_button_occluded", "skip_diag": True, "payload": {"clicked": False, "page_type": st["page_type"], "state_before": sb, "button_locate": loc, **d}}

        if ctx.dry_run:
            shot_info = None
            shot_arg = getattr(args, "screenshot", spec["default_dryrun_shot"])
            if shot_arg and str(shot_arg).lower() != "none":
                c.bring_to_front()
                time.sleep(0.08)
                shot_info = c.capture_jpeg(Path(shot_arg), quality=75)
            sa_dry, _ = read_react_state(c, net, action_type, aweme_id=aweme_id, check_xhr=True)
            cur_end = str(c.eval_js("location.href") or "")
            return {
                "ok": True,
                "payload": {
                    "status": "would_click", "already": False, "would_click": True, "clicked": False,
                    "blocked_by": dry_blocked_by, "page_type": st["page_type"], "url": cur_end,
                    "drifted": dc.extract_aweme_id(cur_end) != aweme_id, "playback": st["playback"],
                    "state_before": sb, "state_after": sa_dry, "state_unchanged": sa_dry["state"] == sb["state"],
                    "button_locate": loc, "ledger_precheck": dry_precheck,
                    "submit_requests": net.submit_requests, "screenshot": shot_info,
                },
            }
        return {"ok": True}

    def _dispatch(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        c, aweme_id = ctx.cdp, st["aweme_id"]
        time.sleep(random.uniform(0.3, 0.7))
        pre_s = dc.check_safety(c)
        if pre_s["captcha_detected"] or pre_s["login_expired"]:
            reason = "captcha_before_click" if pre_s["captcha_detected"] else "login_expired_before_click"
            dc.log_safety_pause(f"{action_type}_{reason}", f"aweme={aweme_id}", db_path=ctx.db_path)
            return {"dispatched": False, "error": reason, "exit_code": EXIT_CAPTCHA_OR_AUTH, "skip_diag": True, "payload": {"clicked": False, "claim": ctx.extra.get("claim_result"), "safety": pre_s}}

        cur_pre = pre_s["url"] or str(c.eval_js("location.href") or "")
        if dc.extract_aweme_id(cur_pre) != aweme_id:
            return {
                "dispatched": False, "error": "url_aweme_id_drifted", "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                "payload": {"clicked": False, "drifted": True, "expected_aweme_id": aweme_id, "actual_aweme_id": dc.extract_aweme_id(cur_pre), "url": cur_pre, "claim": ctx.extra.get("claim_result")},
            }

        recheck, _ = read_react_state(c, net, action_type, aweme_id=aweme_id, check_xhr=False)
        if recheck["state"] == "active":
            return {"dispatched": True, "already_active_preclick": True, "recheck_state": recheck}
        if recheck["state"] != "inactive":
            d = cdpmod.capture_failure_diag(c, f"{action_type}_state_unclear_before_click", hint={"aweme_id": aweme_id})
            return {
                "dispatched": False, "error": "state_unclear_before_click", "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                "payload": {"status": "unclear", "clicked": False, "state_before": recheck, "claim": ctx.extra.get("claim_result"), **d},
            }

        c.events.clear()
        net.reset_submit()
        c.bring_to_front()
        time.sleep(0.06)
        pt = st["loc"]["click_point"]
        ctx.dispatched = True
        c.human_click(pt["x"], pt["y"])
        return {"dispatched": True}

    def _verify(ctx: WriteWorkflowContext, disp: Dict[str, Any]) -> Dict[str, Any]:
        if disp.get("already_active_preclick"):
            return {
                "status": da.STATUS_CONFIRMED, "detail": "already_active_before_click", "skip_diag": True,
                "already_active_preclick": True,
                "payload": {"status": "already", "already": True, "clicked": False, "state_before": disp["recheck_state"], "claim": ctx.extra.get("claim_result")},
            }

        c, aweme_id = ctx.cdp, st["aweme_id"]
        polled = poll_and_classify_react_submit(
            cdp=c, net=net, action_type=action_type, aweme_id=aweme_id,
            state_before=st["state_before"],
            read_state_fn=lambda: read_react_state(c, net, action_type, aweme_id=aweme_id, check_xhr=False)[0],
        )
        outcome = polled["outcome"]
        if not outcome["pause_for_human"]:
            dc.log_info_event(f"{action_type}_{outcome['ledger_status'].lower()}", f"task={task_id} aweme={aweme_id} reason={outcome['reason']}", db_path=ctx.db_path)

        shot_info = None
        shot_arg = getattr(args, "screenshot", "")
        if shot_arg and shot_arg != spec["default_dryrun_shot"] and str(shot_arg).lower() != "none":
            try:
                shot_info = c.capture_jpeg(Path(shot_arg), quality=75)
            except Exception:
                pass

        return {
            "status": outcome["ledger_status"],
            "detail": outcome["reason"],
            "error": outcome["reason"],
            "rate_limited": bool(outcome.get("rate_limited", False)),
            "cooldown_reason": f"{action_type}:{outcome.get('reason') or 'rate_limited'}",
            "captcha_or_auth": bool(outcome["pause_for_human"]),
            "pause_action": f"{action_type}_submit_{outcome['reason']}",
            "pause_detail": f"aweme={aweme_id} task={task_id}",
            "exit_code": int(outcome["exit_code"]),
            "skip_diag": True,
            "outcome": outcome,
            "payload": {
                "status": "applied" if outcome["ledger_status"] == da.STATUS_CONFIRMED else outcome["ledger_status"].lower(),
                "already": False, "clicked": True,
                "page_type": st["page_type"], "url": polled["post_url"], "drifted": polled["post_drifted"],
                "xhr_confirmed": outcome["xhr_confirmed"], "dom_flipped": outcome["dom_flipped"],
                "dual_verified": outcome["dual_verified"],
                "rate_limited": bool(outcome.get("rate_limited", False)),
                "count_change": polled["count_cmp"], "reason": outcome["reason"],
                "error_code": outcome.get("error_code"), "error_category": outcome.get("error_category"),
                "human_message": outcome.get("human_message", ""), "retryable": bool(outcome.get("retryable", False)),
                "toast_text": outcome.get("toast_text", ""), "claim": ctx.extra.get("claim_result"),
                "submit_xhr": polled["submit_res"], "submit_requests": net.submit_requests,
                "submit_failures": net.submit_failures, "button_locate": st["loc"],
                "state_before": st["state_before"], "state_after": polled["state_after"],
                "safety_after": polled["post_safety"], "screenshot": shot_info,
            },
        }

    def _on_park(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        try:
            return dc.park_work_and_refocus_chat(ctx.cdp, ctx.cdp.target_id)
        except Exception as pe:
            return {"parked": False, "error": repr(pe)[:160]}

    def _format(ctx: WriteWorkflowContext, payload: Dict[str, Any], code: int) -> Tuple[Dict[str, Any], int]:
        payload["action"] = action_type
        payload["aweme_id"] = st["aweme_id"] or expected_id
        payload["task_id"] = task_id
        payload["fsm_state_initial"] = fsm_initial
        if ctx.cdp is not None:
            payload["target_id"] = getattr(ctx.cdp, "target_id", "")
        if "clicked" not in payload:
            payload["clicked"] = bool(ctx.dispatched)
        if (no_park or not owns_cdp) and "park" not in payload and ctx.cdp is not None:
            payload["park"] = {"parked": False, "skipped": bool(no_park or not owns_cdp)}

        if code == EXIT_BLOCKED_GATE and payload.get("error") == "send_env_disabled":
            payload["error"] = "blocked_by_send_env"
            payload["blocked_by"] = ["send.env_SEESTARS_ALLOW_SEND!=1"]
            payload["dry_run"] = True
        elif code == EXIT_BLOCKED_GATE and "ledger_precheck" in payload and not ctx.claimed and payload.get("error") != "audit_not_reliable_refuse_retry":
            payload["error"] = "blocked_by_ledger_state"
            payload["hint"] = "UNKNOWN_NEED_AUDIT/SENDING never auto-retries; pass --audit-retry only to perform read-only audit first."
        elif code == EXIT_OK and payload.get("skipped") and payload.get("ledger_status") == da.STATUS_CONFIRMED and not payload.get("already"):
            payload.update({"status": "already", "already": True, "already_confirmed": True, "clicked": False, "sent": False})

        if (ctx.verify_result or {}).get("already_active_preclick"):
            payload["sent"] = False
            payload["clicked"] = False

        outcome = (ctx.verify_result or {}).get("outcome")
        if isinstance(outcome, dict) and ctx.dispatched:
            payload["sent"] = True
            if outcome.get("pause_for_human"):
                payload["ok"] = False
                code = EXIT_CAPTCHA_OR_AUTH
            if outcome.get("ledger_status") == da.STATUS_CONFIRMED:
                try:
                    det = net.get_detail_for_aweme(st["aweme_id"]) or {}
                    a_uid = str(det.get("author_uid") or "").strip()
                    a_sec = str(det.get("author_sec_uid") or "").strip()
                    a_nick = str(det.get("author_nickname") or "").strip()
                    if a_uid or a_sec:
                        prof = user_index.record_interaction(
                            act=action_type,
                            target=st["aweme_id"],
                            dedupe_within_recent=True,
                            uid=a_uid,
                            sec_uid=a_sec,
                            nickname=a_nick,
                            db_path=ctx.db_path,
                        )
                        if prof is not None:
                            payload["user_key"] = prof["user_key"]
                except Exception:
                    pass
        return payload, code

    wf = WriteWorkflowRunner(
        action_type=action_type,
        target_key=expected_id or "",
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
        diag_tag=action_type,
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
            on_park=_on_park,
            format_result=_format,
        )
    except Exception as exc:
        if cdp_client is not None or "Safety abort" in str(exc):
            raise
        return {
            "ok": False, "action": action_type, "dry_run": not want_send, "clicked": False, "sent": False,
            "error": repr(exc)[:300], "aweme_id": st["aweme_id"] or expected_id, "task_id": task_id,
        }, EXIT_RUNTIME_ERR


__all__ = [
    "run_react",
]
