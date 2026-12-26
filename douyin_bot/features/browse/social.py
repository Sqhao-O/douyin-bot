#!/usr/bin/env python3
"""douyin_bot.features.browse.social — Follow/unfollow (WriteWorkflowRunner), single-session engage & browse CLI."""
from __future__ import annotations

import argparse
import inspect
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.runtime import user_index
from douyin_bot.runtime.workflow import WriteWorkflowContext, WriteWorkflowRunner
from .discovery import run_notifications
from .feed import run_feed, run_hotboard
from .parsers_common import (
    DEFAULT_BROWSE_DWELL,
    DEFAULT_BROWSE_HEARTBEAT,
    DEFAULT_BROWSE_TIMEOUT,
    DEFAULT_HOTBOARD_HEARTBEAT,
    DEFAULT_HOTBOARD_LIMIT,
    DEFAULT_HOTBOARD_TIMEOUT,
    FOLLOW_COMMIT_URL_RE,
    SEND_ENV_FILE,
    STATE_DB,
    USER_PROFILE_OTHER_URL_RE,
    MultiNetworkCapture,
    cdpmod,
    da,
    dc,
    dr,
    extract_raw_profile_user,
    extract_sec_uid_from_url,
    normalize_follow_target,
)
from .parsers_notice_follow import (
    classify_follow_outcome,
    evaluate_follow_state,
    is_follow_state_satisfied,
    parse_follow_submit_payload,
)
from .profile_search import run_profile, run_search


def _locate_follow_button_dom(cdp: cdpmod.CDPClient) -> Dict[str, Any]:
    """Locate the creator profile primary follow button via semantic selectors."""
    return cdp.eval_js("""(() => {
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const rectObj = (el) => {
            const r = el.getBoundingClientRect();
            return {
                x: r.x, y: r.y, width: r.width, height: r.height,
                top: r.top, bottom: r.bottom, left: r.left, right: r.right,
            };
        };
        const isVis = (el) => {
            const cs = getComputedStyle(el);
            const r = el.getBoundingClientRect();
            return r.width >= 24 && r.height >= 20
                && cs.display !== 'none' && cs.visibility !== 'hidden'
                && parseFloat(cs.opacity || '1') > 0;
        };

        let btn = document.querySelector('[data-e2e="user-info-follow-btn"]');
        let source = 'e2e-user-info-follow-btn';
        if (!btn || !isVis(btn)) {
            const root = document.querySelector('[data-e2e="user-info"]') || document;
            const cands = [...root.querySelectorAll('button, [role="button"]')].filter(el => {
                if (!isVis(el)) return false;
                if (el.closest('#douyin-header, header')) return false;
                const t = (el.innerText || '').trim().replace(/\\s+/g, '');
                return /^(?:\\+?关注|\\+?回关|已关注|互相关注|相互关注)$/.test(t);
            });
            btn = cands[0] || null;
            source = 'user-info-button-text';
        }
        if (!btn) return {found: false, reason: 'follow_button_not_found'};
        const r = rectObj(btn);
        return {
            found: true,
            source,
            text: safe((btn.innerText || '').trim().replace(/\\s+/g, ' '), 30),
            e2e: btn.getAttribute('data-e2e') || '',
            rect: r,
            click_point: {x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)},
            viewport: {width: window.innerWidth, height: window.innerHeight},
        };
    })()""") or {"found": False, "reason": "follow_button_eval_failed"}


def _prepare_follow_button_with_occlusion(
    cdp: cdpmod.CDPClient,
    allow_scroll: bool = True,
) -> Dict[str, Any]:
    loc = _locate_follow_button_dom(cdp)
    if not loc.get("found"):
        return loc

    find_js = """(() => {
        const isVis = (el) => {
            const cs = getComputedStyle(el);
            const r = el.getBoundingClientRect();
            return r.width >= 24 && r.height >= 20
                && cs.display !== 'none' && cs.visibility !== 'hidden'
                && parseFloat(cs.opacity || '1') > 0;
        };
        const e2eBtn = document.querySelector('[data-e2e="user-info-follow-btn"]');
        if (e2eBtn && isVis(e2eBtn)) return e2eBtn;
        const root = document.querySelector('[data-e2e="user-info"]') || document;
        return [...root.querySelectorAll('button, [role="button"]')].find(el => {
            if (!isVis(el) || el.closest('#douyin-header, header')) return false;
            const t = (el.innerText || '').trim().replace(/\\s+/g, '');
            return /^(?:\\+?关注|\\+?回关|已关注|互相关注|相互关注)$/.test(t);
        }) || null;
    })()"""

    nonce = cdpmod.tag_element_by_js(cdp, find_js)
    if not nonce:
        return {"found": False, "reason": "follow_button_tag_failed"}

    try:
        if allow_scroll:
            vp = loc.get("viewport") or {"width": 1280.0, "height": 720.0}
            if dc.needs_scroll_into_view(loc["rect"], vp):
                cdp.call_js_fn(
                    "(function(a) { const el = document.querySelector('[' + a.tag_attr + '=\"' + a.nonce + '\"]'); if (el) el.scrollIntoView({block: 'center', inline: 'nearest'}); return Boolean(el); })",
                    args={"tag_attr": cdpmod.TARGET_TAG_ATTR, "nonce": str(nonce)},
                )
                time.sleep(0.28)

        def _measure() -> Optional[Dict[str, Any]]:
            return cdp.call_js_fn(
                """(function(a) {
                const el = document.querySelector('[' + a.tag_attr + '="' + a.nonce + '"]');
                if (!el) return null;
                const r = el.getBoundingClientRect();
                return {
                    rect: {x: r.x, y: r.y, width: r.width, height: r.height, top: r.top, bottom: r.bottom},
                    click_point: {x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)},
                };
            })""",
                args={"tag_attr": cdpmod.TARGET_TAG_ATTR, "nonce": str(nonce)},
            )

        m = _measure()
        if not m:
            return {"found": False, "reason": "follow_button_disappeared"}

        pt = m["click_point"]
        occ = cdpmod.check_strict_occlusion_at_point(cdp, pt["x"], pt["y"], nonce=nonce)
        if allow_scroll and not occ.get("ok") and occ.get("in_header"):
            cdpmod.compensate_header_occlusion(cdp, nonce=nonce)
            m2 = _measure()
            if m2:
                m = m2
                pt = m["click_point"]
                occ = cdpmod.check_strict_occlusion_at_point(cdp, pt["x"], pt["y"], nonce=nonce)

        out = dict(loc)
        out["rect"] = m["rect"]
        out["click_point"] = pt
        out["occlusion"] = occ
        return out
    finally:
        cdpmod.clear_element_tag(cdp, nonce)


def _maybe_confirm_unfollow_dialog(cdp: cdpmod.CDPClient) -> bool:
    """If clicking 已关注/互相关注 opens a confirmation dialog, click its 取消关注/确认 button."""
    btn_pt = cdp.eval_js("""(() => {
        const dialogs = [...document.querySelectorAll('[role="dialog"], [class*="modal"], [class*="Modal"], [class*="popover"], [class*="Popover"]')];
        for (const dlg of dialogs) {
            const dr = dlg.getBoundingClientRect();
            if (dr.width < 60 || dr.height < 40) continue;
            const btns = [...dlg.querySelectorAll('button, [role="button"], div, span')].filter(el => {
                const r = el.getBoundingClientRect();
                if (r.width < 32 || r.height < 20 || r.width > 240 || r.height > 72) return false;
                const txt = (el.innerText || '').trim().replace(/\\s+/g, '');
                return /^(?:取消关注|确认取消|确定|确认)$/.test(txt);
            });
            if (btns.length) {
                const b = btns[0];
                const r = b.getBoundingClientRect();
                return {x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)};
            }
        }
        return null;
    })()""")
    if btn_pt:
        cdp.human_click(btn_pt["x"], btn_pt["y"])
        return True
    return False


def run_follow(
    args: argparse.Namespace,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
    cdp_client: Optional[Any] = None,
) -> Tuple[Dict[str, Any], int]:
    """Execute state-first follow/unfollow workflow via WriteWorkflowRunner."""
    t0 = time.time()
    unfollow = bool(getattr(args, "unfollow", False))
    action_type = "unfollow" if unfollow else "follow"

    try:
        profile_url, sec_uid = normalize_follow_target(getattr(args, "target", ""))
    except ValueError as e:
        return {"ok": False, "action": action_type, "error": str(e), "clicked": False, "sent": False}, cdpmod.EXIT_INVALID_ARG

    max_attempts = int(getattr(args, "max_attempts", 2) or 2)
    if max_attempts < 1 or max_attempts > 5:
        return {"ok": False, "action": action_type, "error": f"invalid_max_attempts:{max_attempts}", "clicked": False, "sent": False}, cdpmod.EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", "") or "").strip()
    if want_send and not task_id:
        return {"ok": False, "action": action_type, "error": "missing_--task-id_required_for_--send", "clicked": False, "sent": False}, cdpmod.EXIT_INVALID_ARG

    dry_blocked_by: List[str] = []
    if not want_send:
        dry_blocked_by.append("--dry-run" if getattr(args, "dry_run", False) else "dry_run_default_missing_--send")

    fsm_initial = cdpmod.db_get_state("fsm_state", "IDLE", db_path=db_path)
    audit_retry = bool(getattr(args, "audit_retry", False))
    owns_cdp = cdp_client is None
    no_park = bool(getattr(args, "no_park", False))

    dry_precheck: Optional[Dict[str, Any]] = None
    if not want_send and task_id:
        ex_row = da.get_action(task_id, sec_uid, action_type, db_path=db_path) if Path(db_path).exists() else None
        dry_precheck = dc.evaluate_ledger_precheck(ex_row, max_attempts=max_attempts, audit_retry=audit_retry)

    net = MultiNetworkCapture(
        {"profile_other": USER_PROFILE_OTHER_URL_RE, "submit": FOLLOW_COMMIT_URL_RE},
        submit_keys={"submit"},
    )
    st: Dict[str, Any] = {
        "cur_url": "",
        "reuse_loaded": False,
        "state_before": {},
        "satisfied": None,
        "loc": {},
        "probed": False,
    }

    def _open_session(_ctx: WriteWorkflowContext) -> Any:
        work_tab = cdpmod.get_work_tab()
        if cdpmod.is_chat_url(work_tab.get("url", "")):
            raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")
        return cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))

    def _navigate_and_prepare(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        c = ctx.cdp
        c.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        c.bring_to_front()
        c.pause_media()

        reuse_loaded = False
        if getattr(args, "reuse_if_loaded", False) or not owns_cdp:
            try:
                cur_tab_url = str(c.eval_js("location.href", timeout=4.0) or "")
                if extract_sec_uid_from_url(cur_tab_url) == sec_uid:
                    reuse_loaded = True
            except Exception:
                reuse_loaded = False
        st["reuse_loaded"] = reuse_loaded

        c.events.clear()
        if not reuse_loaded:
            c.call("Page.navigate", {"url": profile_url}, timeout=20.0)

        dl = time.time() + 14.0
        while time.time() < dl:
            c.pump_events(0.25)
            net.collect(c)
            try:
                btn_probe = _locate_follow_button_dom(c)
                if btn_probe.get("found"):
                    time.sleep(0.35)
                    net.collect(c)
                    break
            except Exception:
                pass
            if time.time() - t0 > 3.0:
                try:
                    early = cdpmod.check_safety(c)
                    if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                        break
                except Exception:
                    pass

        page_s = cdpmod.check_safety(c)
        ctx.extra["page_safety"] = page_s
        if page_s.get("captcha_detected") or page_s.get("login_expired") or page_s.get("unavailable"):
            return {"ok": True}

        cur_url = page_s.get("url") or str(c.eval_js("location.href") or "")
        st["cur_url"] = cur_url
        if cdpmod.is_chat_url(cur_url):
            return {"ok": False, "error": "unexpected_redirect_to_chat", "skip_diag": True, "payload": {"url": cur_url}}

        actual_sec_uid = extract_sec_uid_from_url(cur_url)
        if actual_sec_uid != sec_uid:
            return {
                "ok": False, "error": "url_sec_uid_drifted", "skip_diag": True,
                "payload": {"drifted": True, "expected_sec_uid": sec_uid, "actual_sec_uid": actual_sec_uid, "url": cur_url},
            }
        return {"ok": True, "payload": {"url": cur_url}}

    def _safety_check(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        ps = dict(ctx.extra.get("page_safety") or cdpmod.check_safety(ctx.cdp))
        if ps.get("captcha_detected") or ps.get("login_expired"):
            reason = "captcha_detected" if ps.get("captcha_detected") else "login_expired"
            cdpmod.log_safety_pause(f"{action_type}_{reason}", f"sec_uid={sec_uid} url={ps.get('url', '')}", db_path=ctx.db_path)
            ps["skip_pause_log"] = True
        elif ps.get("unavailable"):
            ps["error"] = "profile_unavailable"
            ps["payload"] = {"url": ps.get("url", "")}
        return ps

    def _probe_follow_state(ctx: WriteWorkflowContext) -> None:
        if st["probed"]:
            return
        st["probed"] = True
        raw_user = extract_raw_profile_user(net.get("profile_other"), expected_sec_uid=sec_uid)
        st["raw_user"] = raw_user if isinstance(raw_user, dict) else {}
        dom_btn = _locate_follow_button_dom(ctx.cdp)
        st["state_before"] = evaluate_follow_state(dom_btn=dom_btn, profile_xhr=raw_user, check_xhr=not st["reuse_loaded"])
        st["satisfied"] = is_follow_state_satisfied(st["state_before"]["state"], unfollow=unfollow)

    def _audit_remote(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        _probe_follow_state(ctx)
        sb, sat = st["state_before"], st["satisfied"]
        if sat is None:
            return {
                "error": "audit_not_reliable_refuse_retry",
                "exit_code": cdpmod.EXIT_BLOCKED_GATE,
                "payload": {"status": "unclear", "already": False, "clicked": False, "url": st["cur_url"], "state_before": sb, "ledger_precheck": ctx.extra.get("ledger_precheck")},
            }
        if sat is True:
            cdpmod.log_info_event(f"{action_type}_already_confirmed", f"task={task_id} sec_uid={sec_uid} state={sb['state']}", db_path=ctx.db_path)
            return {
                "confirmed": True,
                "detail": "audit_confirmed_desired_state_remote",
                "payload": {"status": "already", "already": True, "would_click": False, "clicked": False, "blocked_by": [], "url": st["cur_url"], "state_before": sb, "ledger_precheck": ctx.extra.get("ledger_precheck")},
            }
        return {"absent": True, "detail": "audit_confirmed_action_needed"}

    def _locate_and_prepare(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        _probe_follow_state(ctx)
        c, sb, sat = ctx.cdp, st["state_before"], st["satisfied"]
        lpre = ctx.extra.get("ledger_precheck") if not ctx.dry_run else dry_precheck

        if sat is None:
            d = cdpmod.capture_failure_diag(c, f"{action_type}_state_unclear", hint={"sec_uid": sec_uid})
            return {
                "ok": False, "error": "follow_state_unclear_refuse_click", "skip_diag": True,
                "payload": {"status": "unclear", "already": False, "clicked": False, "url": st["cur_url"], "state_before": sb, "ledger_precheck": lpre, **d},
            }

        if sat is True:
            if not ctx.dry_run and task_id:
                cdpmod.log_info_event(f"{action_type}_already_confirmed", f"task={task_id} sec_uid={sec_uid} state={sb['state']}", db_path=ctx.db_path)
            return {
                "ok": True,
                "already_satisfied": True,
                "detail": "already_in_desired_state_remote",
                "payload": {
                    "status": "already", "already": True, "would_click": False, "clicked": False,
                    "blocked_by": dry_blocked_by if ctx.dry_run else [],
                    "url": st["cur_url"], "state_before": sb, "ledger_precheck": lpre,
                },
            }

        loc = _prepare_follow_button_with_occlusion(c, allow_scroll=True)
        st["loc"] = loc
        if not loc.get("found"):
            d = cdpmod.capture_failure_diag(c, f"{action_type}_button_not_found", hint={"sec_uid": sec_uid})
            return {
                "ok": False, "error": "follow_button_not_found", "skip_diag": True,
                "payload": {"clicked": False, "url": st["cur_url"], "state_before": sb, "button_locate": loc, **d},
            }

        occ = loc.get("occlusion") or {}
        if not occ.get("ok"):
            occ_s = cdpmod.check_safety(c)
            if occ.get("hit_is_login_or_captcha") or occ_s["captcha_detected"] or occ_s["login_expired"]:
                reason = "occluded_by_login_or_captcha_refused" if occ.get("hit_is_login_or_captcha") else ("captcha_detected" if occ_s["captcha_detected"] else "login_expired")
                cdpmod.log_safety_pause(f"{action_type}_{reason}", f"sec_uid={sec_uid}", db_path=ctx.db_path)
                return {
                    "ok": False, "error": reason, "exit_code": cdpmod.EXIT_CAPTCHA_OR_AUTH, "skip_diag": True,
                    "payload": {"clicked": False, "button_locate": loc, "safety": occ_s},
                }
            d = cdpmod.capture_failure_diag(c, f"{action_type}_button_occluded", hint={"sec_uid": sec_uid, "hit_tag": occ.get("hit_tag", "")})
            return {
                "ok": False, "error": "follow_button_occluded", "skip_diag": True,
                "payload": {"clicked": False, "url": st["cur_url"], "state_before": sb, "button_locate": loc, **d},
            }

        if ctx.dry_run:
            return {
                "ok": True,
                "payload": {
                    "status": "would_click", "already": False, "would_click": True, "clicked": False,
                    "blocked_by": dry_blocked_by, "url": st["cur_url"], "state_before": sb,
                    "button_locate": loc, "ledger_precheck": dry_precheck,
                },
            }
        return {"ok": True}

    def _dispatch(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        c = ctx.cdp
        cdpmod.human_pause(0.30, 0.65)

        pre_s = cdpmod.check_safety(c)
        if pre_s["captcha_detected"] or pre_s["login_expired"]:
            reason = "captcha_before_click" if pre_s["captcha_detected"] else "login_expired_before_click"
            cdpmod.log_safety_pause(f"{action_type}_{reason}", f"sec_uid={sec_uid}", db_path=ctx.db_path)
            return {
                "dispatched": False, "error": reason, "exit_code": cdpmod.EXIT_CAPTCHA_OR_AUTH, "skip_diag": True,
                "payload": {"clicked": False, "claim": ctx.extra.get("claim_result"), "safety": pre_s},
            }

        recheck = evaluate_follow_state(_locate_follow_button_dom(c), check_xhr=False)
        recheck_sat = is_follow_state_satisfied(recheck["state"], unfollow=unfollow)
        if recheck_sat is True:
            return {"dispatched": True, "already_satisfied_preclick": True, "recheck_state": recheck}
        if recheck_sat is None:
            d = cdpmod.capture_failure_diag(c, f"{action_type}_state_unclear_before_click", hint={"sec_uid": sec_uid})
            return {
                "dispatched": False, "error": "state_unclear_before_click", "exit_code": cdpmod.EXIT_FAILED_DEFINITE, "skip_diag": True,
                "payload": {"status": "unclear", "clicked": False, "state_before": recheck, "claim": ctx.extra.get("claim_result"), **d},
            }

        c.events.clear()
        net.reset_key("submit")
        c.bring_to_front()
        time.sleep(0.06)
        pt = st["loc"]["click_point"]
        ctx.dispatched = True
        c.human_click(pt["x"], pt["y"])

        confirmed_dialog = False
        if unfollow:
            time.sleep(0.35)
            confirmed_dialog = _maybe_confirm_unfollow_dialog(c)
        return {"dispatched": True, "confirmed_dialog": confirmed_dialog}

    def _verify(ctx: WriteWorkflowContext, disp: Dict[str, Any]) -> Dict[str, Any]:
        if disp.get("already_satisfied_preclick"):
            return {
                "status": da.STATUS_CONFIRMED,
                "detail": "already_satisfied_before_click",
                "skip_diag": True,
                "already_satisfied_preclick": True,
                "payload": {"status": "already", "already": True, "clicked": False, "state_before": disp["recheck_state"], "claim": ctx.extra.get("claim_result")},
            }

        c = ctx.cdp
        submit_res: Optional[Dict[str, Any]] = None
        state_after: Dict[str, Any] = st["state_before"]
        toast_text = ""
        wait_dl = time.time() + 5.0
        got_xhr_ts: Optional[float] = None
        while time.time() < wait_dl:
            c.pump_events(0.25)
            net.collect(c, include_unfinished_submit=(time.time() > wait_dl - 1.0))
            recs = net.get_records("submit")
            if recs and submit_res is None:
                rec = recs[-1]
                submit_res = parse_follow_submit_payload(rec.get("payload"), http_status=int(rec.get("http_status") or 0), action_type=action_type)
                got_xhr_ts = time.time()
                if submit_res.get("status_code") not in (None, 0):
                    toast_text = cdpmod.capture_visible_toast(c)
                    time.sleep(0.5)
                    break

            state_after = evaluate_follow_state(_locate_follow_button_dom(c), check_xhr=False)
            if submit_res and is_follow_state_satisfied(state_after["state"], unfollow=unfollow) is True:
                break
            if submit_res and submit_res.get("status_code") == 0 and got_xhr_ts and (time.time() - got_xhr_ts >= 1.5):
                break

        net.collect(c, include_unfinished_submit=True)
        recs = net.get_records("submit")
        if recs:
            rec = recs[-1]
            if not toast_text:
                toast_text = cdpmod.capture_visible_toast(c)
            submit_res = parse_follow_submit_payload(
                rec.get("payload"), http_status=int(rec.get("http_status") or 0), action_type=action_type, toast_text=toast_text
            )
        elif not toast_text:
            toast_text = cdpmod.capture_visible_toast(c)

        state_after = evaluate_follow_state(_locate_follow_button_dom(c), check_xhr=False)
        post_safety = cdpmod.check_safety(c)
        post_url = post_safety["url"] or str(c.eval_js("location.href") or "")
        post_drifted = extract_sec_uid_from_url(post_url) != sec_uid

        submit_failures = list((getattr(net, "failures", None) or {}).get("submit") or [])
        outcome = classify_follow_outcome(
            action_type=action_type,
            unfollow=unfollow,
            submit_res=submit_res,
            submit_failures=submit_failures,
            state_after=state_after,
            post_captcha=bool(post_safety.get("captcha_detected")),
            post_login_expired=bool(post_safety.get("login_expired")),
            post_drifted=post_drifted,
            toast_text=toast_text,
        )
        if outcome["pause_for_human"]:
            cdpmod.log_safety_pause(f"{action_type}_submit_{outcome['reason']}", f"sec_uid={sec_uid} task={task_id}", db_path=ctx.db_path)
        else:
            cdpmod.log_info_event(f"{action_type}_{outcome['ledger_status'].lower()}", f"task={task_id} sec_uid={sec_uid} reason={outcome['reason']}", db_path=ctx.db_path)

        return {
            "status": outcome["ledger_status"],
            "detail": outcome["reason"],
            "error": outcome["reason"],
            "exit_code": outcome["exit_code"],
            "rate_limited": bool(outcome.get("rate_limited")),
            "cooldown_reason": f"{action_type}:{outcome.get('reason') or 'rate_limited'}",
            "captcha_or_auth": bool(outcome["pause_for_human"]),
            "skip_pause_log": True,
            "skip_diag": True,
            "outcome": outcome,
            "payload": {
                "status": "applied" if outcome["ledger_status"] == da.STATUS_CONFIRMED else outcome["ledger_status"].lower(),
                "already": False,
                "clicked": True,
                "confirmed_dialog": bool(disp.get("confirmed_dialog")),
                "url": post_url,
                "drifted": post_drifted,
                "xhr_confirmed": outcome["xhr_confirmed"],
                "dom_flipped": outcome["dom_flipped"],
                "dual_verified": outcome["dual_verified"],
                "rate_limited": bool(outcome.get("rate_limited", False)),
                "reason": outcome["reason"],
                "error_code": outcome.get("error_code"),
                "error_category": outcome.get("error_category"),
                "human_message": outcome.get("human_message") or "",
                "retryable": bool(outcome.get("retryable", False)),
                "toast_text": outcome.get("toast_text") or "",
                "claim": ctx.extra.get("claim_result"),
                "submit_xhr": submit_res,
                "submit_requests": net.submit_requests,
                "submit_failures": submit_failures,
                "button_locate": st["loc"],
                "state_before": st["state_before"],
                "state_after": state_after,
                "safety_after": post_safety,
            },
        }

    def _on_park(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        try:
            return cdpmod.park_work_and_refocus_chat(ctx.cdp, ctx.cdp.target_id)
        except Exception as pe:
            return {"parked": False, "error": repr(pe)[:160]}

    def _format(ctx: WriteWorkflowContext, payload: Dict[str, Any], code: int) -> Tuple[Dict[str, Any], int]:
        payload["action"] = action_type
        payload["sec_uid"] = sec_uid
        payload["task_id"] = task_id
        payload["fsm_state_initial"] = fsm_initial
        if ctx.cdp is not None:
            payload["target_id"] = getattr(ctx.cdp, "target_id", "")
            if (no_park or not owns_cdp) and "park" not in payload:
                payload["park"] = {"parked": False, "skipped": True}
        if "clicked" not in payload:
            payload["clicked"] = bool(ctx.dispatched)

        if code == cdpmod.EXIT_BLOCKED_GATE and payload.get("error") == "send_env_disabled":
            payload["error"] = "blocked_by_send_env"
            payload["blocked_by"] = ["send.env_SEESTARS_ALLOW_SEND!=1"]
            payload["dry_run"] = True
        elif code == cdpmod.EXIT_BLOCKED_GATE and "ledger_precheck" in payload and not ctx.claimed and payload.get("error") != "audit_not_reliable_refuse_retry":
            payload["error"] = "blocked_by_ledger_state"
            payload["hint"] = "UNKNOWN_NEED_AUDIT/SENDING never auto-retries; pass --audit-retry only to perform read-only audit first."
        elif code == cdpmod.EXIT_OK and payload.get("skipped") and payload.get("ledger_status") == da.STATUS_CONFIRMED and not payload.get("already"):
            payload.update({"status": "already", "already": True, "already_confirmed": True, "clicked": False, "sent": False})

        if (ctx.verify_result or {}).get("already_satisfied_preclick"):
            payload["sent"] = False
            payload["clicked"] = False

        outcome = (ctx.verify_result or {}).get("outcome")
        if isinstance(outcome, dict) and ctx.dispatched:
            payload["sent"] = True
            if outcome.get("pause_for_human"):
                payload["ok"] = False
                code = cdpmod.EXIT_CAPTCHA_OR_AUTH
            if outcome.get("ledger_status") == da.STATUS_CONFIRMED:
                try:
                    ru = st.get("raw_user") if isinstance(st.get("raw_user"), dict) else {}
                    u_uid = str(ru.get("uid") or "").strip()
                    u_sec = str(ru.get("sec_uid") or sec_uid).strip()
                    u_nick = str(ru.get("nickname") or "").strip()
                    st_after = str((payload.get("state_after") or {}).get("state") or "")
                    rel = "mutual" if st_after == "mutual" else ("following" if not unfollow else "known")
                    prof = user_index.record_interaction(
                        act=action_type,
                        target=u_sec[:64],
                        dedupe_within_recent=False,
                        uid=u_uid,
                        sec_uid=u_sec,
                        nickname=u_nick,
                        relation=rel,
                        allow_relation_downgrade=unfollow,
                        db_path=ctx.db_path,
                    )
                    if prof is not None:
                        payload["user_key"] = prof["user_key"]
                except Exception:
                    pass
        return payload, code

    wf = WriteWorkflowRunner(
        action_type=action_type,
        target_key=sec_uid,
        task_id=task_id or None,
        tab_role="work",
        dry_run=not want_send,
        audit_retry=audit_retry,
        max_attempts=max_attempts,
        ledger_block_exit_code=cdpmod.EXIT_BLOCKED_GATE,
        cdp=cdp_client,
        park_on_exit=(owns_cdp and not no_park),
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
        if isinstance(exc, AssertionError) or "Safety abort" in str(exc):
            raise
        return {
            "ok": False,
            "action": action_type,
            "dry_run": not want_send,
            "clicked": False,
            "sent": False,
            "error": repr(exc)[:300],
            "sec_uid": sec_uid,
            "task_id": task_id,
        }, cdpmod.EXIT_RUNTIME_ERR


_EXIT_CODE_SEVERITY: Dict[int, int] = {
    cdpmod.EXIT_OK: 0,
    cdpmod.EXIT_RUNTIME_ERR: 10,
    cdpmod.EXIT_INVALID_ARG: 20,
    cdpmod.EXIT_LOCK_BUSY: 25,
    cdpmod.EXIT_FAILED_DEFINITE: 30,
    cdpmod.EXIT_BLOCKED_GATE: 40,
    cdpmod.EXIT_UNKNOWN_AUDIT: 50,
    cdpmod.EXIT_CAPTCHA_OR_AUTH: 60,
}


def _exit_code_severity(code: int) -> int:
    if code in _EXIT_CODE_SEVERITY:
        return _EXIT_CODE_SEVERITY[code]
    return 5 if code != cdpmod.EXIT_OK else 0


def _select_worst_exit_code(*codes: int) -> int:
    """Return the highest-severity exit code across multi-step engage sub-actions.

    Severity priority:
        EXIT_CAPTCHA_OR_AUTH (3) > EXIT_UNKNOWN_AUDIT (6) > EXIT_BLOCKED_GATE (5)
        > EXIT_FAILED_DEFINITE (4) > EXIT_INVALID_ARG (2) > EXIT_RUNTIME_ERR (1)
        > EXIT_OK (0).
    """
    worst = cdpmod.EXIT_OK
    worst_rank = 0
    for code in codes:
        if code is None:
            continue
        code_i = int(code)
        rank = _exit_code_severity(code_i)
        if rank > worst_rank:
            worst = code_i
            worst_rank = rank
    return worst


def _extract_step_error_summary(step: str, code: int, res: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "step": step,
        "exit_code": code,
        "error": res.get("error") or res.get("reason") or "",
        "error_code": res.get("error_code"),
        "error_category": res.get("error_category"),
        "human_message": res.get("human_message") or "",
        "retryable": bool(res.get("retryable", False)),
        "toast_text": res.get("toast_text") or "",
    }


def run_engage(
    args: argparse.Namespace,
    db_path: Optional[Path] = None,
    send_env_file: Optional[Path] = None,
) -> Tuple[Dict[str, Any], int]:
    """
    Execute like / favorite / comment on the SAME work in a single page load with natural pauses.
    Avoids 3-4x cold reloads of the same URL (faster + much more natural human flow).
    Surfaces error_code / error_category / human_message / retryable cleanly from sub-steps.
    """
    t0 = time.time()
    eff_db = db_path if db_path is not None else STATE_DB
    eff_env = send_env_file if send_env_file is not None else SEND_ENV_FILE
    do_like = bool(getattr(args, "like", False))
    do_fav = bool(getattr(args, "favorite", False))
    comment_text = (getattr(args, "comment", None) or "").strip()
    do_comment = bool(comment_text)

    if not (do_like or do_fav or do_comment):
        return {"ok": False, "error": "must_specify_at_least_one_of_--like_--favorite_--comment"}, cdpmod.EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", "") or "").strip()
    if want_send and not task_id:
        return {"ok": False, "error": "missing_--task-id_required_for_--send"}, cdpmod.EXIT_INVALID_ARG

    try:
        dc.parse_target(args.target, getattr(args, "type", "auto"))
    except ValueError as e:
        return {"ok": False, "error": str(e)}, cdpmod.EXIT_INVALID_ARG

    if do_comment:
        ok_txt, err_txt = dc.validate_comment_text(comment_text, send_env_file=eff_env)
        if not ok_txt:
            return {"ok": False, "error": err_txt}, cdpmod.EXIT_INVALID_ARG

    steps_plan: List[str] = []
    if do_like:
        steps_plan.append("like")
    if do_fav:
        steps_plan.append("favorite")
    if do_comment:
        steps_plan.append("comment")

    if want_send:
        for planned_step in steps_plan:
            early_guard = cdpmod.evaluate_write_safety_guards(
                planned_step, cdp=None, check_account=False, db_path=eff_db, send_env_file=eff_env
            )
            if not early_guard["ok"]:
                return {
                    "ok": False,
                    "dry_run": False,
                    "target": args.target,
                    "task_id": task_id,
                    "error": early_guard["error"],
                    "blocked_by": early_guard["blocked_by"],
                    "blocked_step": planned_step,
                    "safety_guards": early_guard,
                    "steps_executed": [],
                    "aborted_reason": f"{planned_step}_{early_guard['error']}",
                    "errors": [],
                    "results": {},
                    "ms": round((time.time() - t0) * 1000, 1),
                }, cdpmod.EXIT_BLOCKED_GATE

    def _accepts_kwarg(fn: Any, kw: str) -> bool:
        target = getattr(fn, "side_effect", None) if callable(getattr(fn, "side_effect", None)) else fn
        try:
            sig = inspect.signature(target)
        except (TypeError, ValueError):
            return False
        if kw in sig.parameters:
            return True
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())

    def _call_react_step(step_name: str, ns: argparse.Namespace, shared: Any) -> Tuple[Dict[str, Any], int]:
        kw: Dict[str, Any] = {}
        if db_path is not None or send_env_file is not None:
            kw["db_path"] = eff_db
            kw["send_env_file"] = eff_env
        if shared is not None and _accepts_kwarg(dr.run_react, "cdp_client"):
            kw["cdp_client"] = shared
        return dr.run_react(step_name, ns, **kw)

    def _call_comment_step(ns: argparse.Namespace, shared: Any) -> Tuple[Dict[str, Any], int]:
        kw: Dict[str, Any] = {}
        if db_path is not None or send_env_file is not None:
            kw["db_path"] = eff_db
            kw["send_env_file"] = eff_env
        if shared is not None and _accepts_kwarg(dc.run_comment, "cdp_client"):
            kw["cdp_client"] = shared
        return dc.run_comment(ns, **kw)

    results: Dict[str, Any] = {}
    errors: List[Dict[str, Any]] = []
    primary_err: Optional[Dict[str, Any]] = None
    aborted_reason: Optional[str] = None
    worst_code = cdpmod.EXIT_OK
    no_park = bool(getattr(args, "no_park", False))

    can_share_cdp = all(
        (_accepts_kwarg(dr.run_react, "cdp_client") if s in ("like", "favorite") else _accepts_kwarg(dc.run_comment, "cdp_client"))
        for s in steps_plan
    )
    shared_cdp: Optional[Any] = None
    if can_share_cdp:
        wt = cdpmod.get_work_tab()
        if cdpmod.is_chat_url(wt.get("url", "")):
            raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")
        shared_cdp = cdpmod.CDPClient(wt["webSocketDebuggerUrl"], role="work", target_id=wt.get("id", ""))

    def _park_once() -> None:
        if no_park:
            return
        if shared_cdp is not None:
            try:
                cdpmod.park_work_and_refocus_chat(shared_cdp, shared_cdp.target_id)
            except Exception:
                pass
            return
        try:
            wt_p = cdpmod.get_work_tab(create_if_missing=False)
            c_p = cdpmod.CDPClient(wt_p["webSocketDebuggerUrl"], role="work", target_id=wt_p.get("id", ""))
            try:
                cdpmod.park_work_and_refocus_chat(c_p, c_p.target_id)
            finally:
                c_p.close()
        except Exception:
            pass

    try:
        for i, step in enumerate(steps_plan):
            if i > 0:
                cdpmod.human_pause(0.85, 2.10)

            reuse = True if (i > 0 or getattr(args, "reuse_if_loaded", False)) else False
            step_no_park = True if (shared_cdp is not None or i < len(steps_plan) - 1 or no_park) else False

            if step in ("like", "favorite"):
                sub_args = argparse.Namespace(
                    target_pos=args.target,
                    target_opt=None,
                    task_id=task_id,
                    type=getattr(args, "type", "auto"),
                    send=want_send,
                    dry_run=not want_send,
                    audit_retry=bool(getattr(args, "audit_retry", False)),
                    max_attempts=int(getattr(args, "max_attempts", 2)),
                    screenshot="none",
                    no_park=step_no_park,
                    reuse_if_loaded=reuse,
                    no_lock=True,
                    lock_wait=60.0,
                    lock_timeout=180.0,
                )
                res, code = _call_react_step(step, sub_args, shared_cdp)
            else:
                sub_args = argparse.Namespace(
                    target_pos=args.target,
                    target_opt=None,
                    text_pos=comment_text,
                    text_opt=None,
                    task_id=task_id,
                    type=getattr(args, "type", "auto"),
                    send=want_send,
                    dry_run=not want_send,
                    dedupe=getattr(args, "dedupe", "same-text"),
                    author=getattr(args, "author", cdpmod.get_default_self_author(eff_env)),
                    audit_retry=bool(getattr(args, "audit_retry", False)),
                    max_attempts=int(getattr(args, "max_attempts", 2)),
                    screenshot=getattr(args, "screenshot", "none"),
                    keep_draft=False,
                    no_park=step_no_park,
                    reuse_if_loaded=reuse,
                    no_lock=True,
                    lock_wait=60.0,
                    lock_timeout=180.0,
                )
                res, code = _call_comment_step(sub_args, shared_cdp)

            results[step] = {"exit_code": code, **res}
            if code != cdpmod.EXIT_OK or not res.get("ok"):
                eff_code = code if code != cdpmod.EXIT_OK else cdpmod.EXIT_FAILED_DEFINITE
                err_summary = _extract_step_error_summary(step, code, res)
                errors.append(err_summary)
                if primary_err is None or _exit_code_severity(eff_code) > _exit_code_severity(worst_code):
                    primary_err = err_summary
                worst_code = _select_worst_exit_code(worst_code, eff_code)
                if code == cdpmod.EXIT_CAPTCHA_OR_AUTH:
                    aborted_reason = f"{step}_captcha_or_auth"
                    _park_once()
                    break
                if code == cdpmod.EXIT_BLOCKED_GATE and res.get("error") in (
                    "account_mismatch",
                    "rate_limit_cooldown_active",
                    "write_fuse_tripped",
                ):
                    aborted_reason = f"{step}_{res['error']}"
                    _park_once()
                    break
                if res.get("rate_limited") or res.get("error_category") == "rate_limited":
                    aborted_reason = f"{step}_rate_limited"
                    _park_once()
                    break
    finally:
        if shared_cdp is not None:
            if not no_park and aborted_reason is None:
                _park_once()
            try:
                shared_cdp.close()
            except Exception:
                pass

    all_ok = (aborted_reason is None) and (not errors) and all(v.get("ok") for v in results.values())
    detected_page_type = next(
        (str(v.get("page_type")) for v in results.values() if v.get("page_type")),
        (getattr(args, "type", "auto") if getattr(args, "type", "auto") != "auto" else None),
    )
    payload: Dict[str, Any] = {
        "ok": all_ok,
        "dry_run": not want_send,
        "target": args.target,
        "page_type": detected_page_type,
        "task_id": task_id,
        "steps_executed": list(results.keys()),
        "aborted_reason": aborted_reason,
        "errors": errors,
        "error_code": primary_err["error_code"] if primary_err else None,
        "error_category": primary_err["error_category"] if primary_err else None,
        "human_message": primary_err["human_message"] if primary_err else "",
        "retryable": bool(primary_err["retryable"]) if primary_err else False,
        "results": results,
        "ms": round((time.time() - t0) * 1000, 1),
    }
    return payload, (cdpmod.EXIT_OK if all_ok else (worst_code or cdpmod.EXIT_FAILED_DEFINITE))


def _wrap_handler(owner: str, fn: Any) -> Any:
    def _h(args: argparse.Namespace) -> None:
        try:
            if not getattr(args, "no_lock", False):
                cdpmod.ensure_locked(owner=owner, lock_wait=60.0, lock_timeout=240.0)
            res, code = fn(args)
        except Exception as e:
            cdpmod.out_json({"ok": False, "error": "runtime_error", "detail": str(e)[:240]}, cdpmod.EXIT_RUNTIME_ERR)
            return
        cdpmod.out_json(res, code)
    return _h


def _follow_handler(args: argparse.Namespace) -> None:
    action_type = "unfollow" if getattr(args, "unfollow", False) else "follow"
    try:
        normalize_follow_target(getattr(args, "target", ""))
    except ValueError as e:
        cdpmod.out_json({"ok": False, "action": action_type, "error": str(e), "clicked": False, "sent": False}, cdpmod.EXIT_INVALID_ARG)
        return
    if getattr(args, "send", False) and not (getattr(args, "task_id", "") or "").strip():
        cdpmod.out_json({"ok": False, "action": action_type, "error": "missing_--task-id_required_for_--send", "clicked": False, "sent": False}, cdpmod.EXIT_INVALID_ARG)
        return
    try:
        if not getattr(args, "no_lock", False):
            cdpmod.ensure_locked(owner=action_type, lock_wait=60.0, lock_timeout=180.0)
        res, code = run_follow(args)
    except Exception as e:
        cdpmod.out_json({"ok": False, "action": action_type, "error": "runtime_error", "detail": str(e)[:240]}, cdpmod.EXIT_RUNTIME_ERR)
        return
    cdpmod.out_json(res, code)


def register_browse_subparsers(subparsers: Any) -> None:
    p_feed = subparsers.add_parser("feed", help="刷推荐流/关注流（work Tab，支持单条与 --browse N 拟人连续浏览 + 自动跳过直播）")
    p_feed.add_argument("--source", choices=["recommend", "follow", "friend"], default="recommend", help="信息流来源（recommend / follow / friend，默认 recommend）")
    p_feed.add_argument("--next", type=int, default=0, help="向下刷 N 条（校验 vid 切换）")
    p_feed.add_argument("--prev", type=int, default=0, help="向上回刷 N 条")
    p_feed.add_argument("--browse", type=int, default=0, help="拟人顺序连续浏览 N 条（1..12，逐条真实翻页并随机停留；默认 0 保持单条行为）")
    p_feed.add_argument("--dwell", default=DEFAULT_BROWSE_DWELL, help="连续浏览每条随机停留秒数范围 min,max（默认 1.8,4.0）")
    p_feed.add_argument("--timeout", type=float, default=DEFAULT_BROWSE_TIMEOUT, help="连续浏览总超时秒数（默认 90.0，0=不限）")
    p_feed.add_argument("--heartbeat", type=float, default=DEFAULT_BROWSE_HEARTBEAT, help="stderr 进度心跳间隔秒数（默认 5.0，0=关闭，stdout 保持纯 JSON）")
    p_feed.add_argument("--skip-live", action="store_true", default=True, help="遇直播间自动跳过（默认开启）")
    p_feed.add_argument("--no-skip-live", dest="skip_live", action="store_false", help="不跳过直播间")
    p_feed.add_argument("--park", action="store_true", default=False, help="刷完后立即停泊回 about:blank")
    p_feed.add_argument("--no-lock", action="store_true", default=False)
    p_feed.set_defaults(fn=_wrap_handler("feed", run_feed))

    p_hot = subparsers.add_parser("hotboard", help="只读拉取抖音实时热榜（/hot 路由，即时 XHR 抓取 + DOM 兜底，work Tab）")
    p_hot.add_argument("--limit", type=int, default=DEFAULT_HOTBOARD_LIMIT, help="返回热榜条数（默认 20，上限 60）")
    p_hot.add_argument("--include-trending", action="store_true", default=False, help="附带实时上升热点（trending_list）")
    p_hot.add_argument("--no-park", action="store_true", default=False)
    p_hot.add_argument("--timeout", type=float, default=DEFAULT_HOTBOARD_TIMEOUT, help="总超时秒数（默认 25.0，0=不限）")
    p_hot.add_argument("--heartbeat", type=float, default=DEFAULT_HOTBOARD_HEARTBEAT, help="stderr 进度心跳间隔秒数（默认 5.0，0=关闭）")
    p_hot.add_argument("--no-lock", action="store_true", default=False)
    p_hot.set_defaults(fn=_wrap_handler("hotboard", run_hotboard))

    p_prof = subparsers.add_parser("profile", help="只读获取自己或指定博主主页详情及作品/喜欢/收藏列表（结构化 JSON）")
    p_prof.add_argument("target", nargs="?", default="self", help="self / sec_uid / 博主主页 URL（默认 self）")
    p_prof.add_argument("--tab", choices=["posts", "likes", "favorites"], default="posts", help="标签页（posts=作品 / likes=喜欢 / favorites=收藏，默认 posts）")
    p_prof.add_argument("--limit", type=int, default=10, help="返回条数（默认 10，上限 30）")
    p_prof.add_argument("--no-park", action="store_true", default=False)
    p_prof.add_argument("--no-lock", action="store_true", default=False)
    p_prof.set_defaults(fn=_wrap_handler("profile", run_profile))

    p_srch = subparsers.add_parser("search", help="只读搜索抖音关键词（综合/视频/用户，支持精确匹配校验，work Tab）")
    p_srch.add_argument("keyword", help="搜索关键词（支持抖音号/昵称/主题）")
    p_srch.add_argument("--limit", type=int, default=10, help="返回条数（默认 10，上限 20）")
    p_srch.add_argument("--type", "--search-type", dest="search_type", choices=["general", "video", "user"], default="general", help="搜索类型（general=综合 / video=视频 / user=用户，默认 general）")
    p_srch.add_argument("--no-park", action="store_true", default=False)
    p_srch.add_argument("--no-lock", action="store_true", default=False)
    p_srch.set_defaults(fn=_wrap_handler("search", run_search))

    p_notif = subparsers.add_parser("notifications", help="只读拉取抖音互动通知（赞/评论/@我/粉丝，走 work Tab 绝不动 chat Tab）")
    p_notif.add_argument("--category", choices=["all", "like", "comment", "at", "follow"], default="all", help="通知分类过滤（all / like / comment / at / follow，默认 all）")
    p_notif.add_argument("--limit", type=int, default=20, help="返回条数（默认 20，上限 50）")
    p_notif.add_argument("--unread-only", action="store_true", default=False, help="仅返回未读通知")
    p_notif.add_argument("--no-park", action="store_true", default=False)
    p_notif.add_argument("--no-lock", action="store_true", default=False)
    p_notif.set_defaults(fn=_wrap_handler("notifications", run_notifications))

    p_follow = subparsers.add_parser("follow", help="关注或取消关注指定博主（先读态防误切 + 账本幂等 + XHR/DOM 双验真，默认 dry-run）")
    p_follow.add_argument("target", help="目标博主 sec_uid 或 /user/... 主页 URL")
    p_follow.add_argument("--unfollow", action="store_true", default=False, help="取消关注（默认 False 即关注）")
    p_follow.add_argument("--task-id", default="", help="幂等账本 task_id（--send 必填）")
    f_mode = p_follow.add_mutually_exclusive_group()
    f_mode.add_argument("--send", action="store_true", default=False, help="显式真执行（须 send.env 放行）")
    f_mode.add_argument("--dry-run", action="store_true", default=False, help="演练模式（默认）")
    p_follow.add_argument("--audit-retry", action="store_true", default=False, help="仅在只读审计确认需执行时释放 SENDING/UNKNOWN_NEED_AUDIT 补发")
    p_follow.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2，上限 5）")
    p_follow.add_argument("--no-park", action="store_true", default=False)
    p_follow.add_argument("--reuse-if-loaded", action="store_true", default=False, help="若 work Tab 已在目标主页则跳过重新导航")
    p_follow.add_argument("--no-lock", action="store_true", default=False)
    p_follow.set_defaults(fn=_follow_handler)

    p_eng = subparsers.add_parser("engage", help="同作品一次加载串行完成赞/藏/评（自然停顿、幂等账本、零重复刷新，默认 dry-run）")
    p_eng.add_argument("target", help="目标作品 aweme_id 或 URL")
    p_eng.add_argument("--like", action="store_true", default=False, help="执行点赞")
    p_eng.add_argument("--favorite", action="store_true", default=False, help="执行收藏")
    p_eng.add_argument("--comment", default="", help="发表评论文本")
    p_eng.add_argument("--task-id", default="", help="幂等账本 task_id（--send 必填）")
    p_eng.add_argument("--type", choices=["auto", "note", "video", "article"], default="auto")
    p_eng.add_argument("--dedupe", choices=["any", "same-text", "off"], default="same-text", help="评论区查重策略：same-text=仅同文跳过（默认）；any=作者已有任意评论即跳过；off=关闭评论区查重")
    p_eng.add_argument("--author", default=cdpmod.get_default_self_author(), help="查重匹配的己方昵称（默认读取 DOUYIN_BOT_SELF_NICKNAME 或 send.env）")
    p_eng.add_argument("--audit-retry", action="store_true", default=False)
    p_eng.add_argument("--max-attempts", type=int, default=2)
    p_eng.add_argument("--screenshot", default="none")
    p_eng.add_argument("--reuse-if-loaded", action="store_true", default=False, help="若紧接在 read --keep-page 之后，复用已打开作品页")
    p_eng.add_argument("--no-park", action="store_true", default=False)
    p_eng.add_argument("--no-lock", action="store_true", default=False)
    mode = p_eng.add_mutually_exclusive_group()
    mode.add_argument("--send", action="store_true", default=False, help="显式真执行")
    mode.add_argument("--dry-run", action="store_true", default=False, help="演练模式（默认）")
    p_eng.set_defaults(fn=_wrap_handler("engage", run_engage))


__all__ = [
    "_locate_follow_button_dom",
    "_prepare_follow_button_with_occlusion",
    "_maybe_confirm_unfollow_dialog",
    "run_follow",
    "_extract_step_error_summary",
    "_select_worst_exit_code",
    "run_engage",
    "_wrap_handler",
    "_follow_handler",
    "register_browse_subparsers",
]
