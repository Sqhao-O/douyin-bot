#!/usr/bin/env python3
"""
douyin_bot.features.share.helpers — Share popover geometry, recipient selection,
share outcome classifier, and CDPNetworkTap-backed ShareNetworkCapture.
Shared target/geometry/whitelist/JS/tab/lock helpers are re-exported from `douyin_bot.runtime`.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from douyin_bot.adapters.douyin import endpoints, selectors
from douyin_bot.runtime import cdp as cdp_rt
from douyin_bot.runtime import config, guards, interact, ledger, lock, safety
from douyin_bot.runtime.io_contract import (
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_RUNTIME_ERR,
    EXIT_UNKNOWN_AUDIT,
    sanitize_surrogates,
)
from douyin_bot.runtime.network import CDPNetworkTap

STATE_DB = config.STATE_DB
SEND_ENV_FILE = config.SEND_ENV_FILE
LOCK_WRAPPER = config.LOCK_WRAPPER
DEFAULT_LOCKFILE = config.DEFAULT_LOCKFILE

DEFAULT_SHARE_TIMEOUT = 45.0
DEFAULT_HEARTBEAT_INTERVAL = 5.0
MAX_NOTE_CHARS = 300
TRIGGER_MIN_SIZE = 16.0
POPOVER_MIN_WIDTH = 160.0
POPOVER_MIN_HEIGHT = 180.0
POPOVER_UPWARD_SAFE_TOP = selectors.compute_popover_upward_safe_top(720.0)
POPOVER_OPEN_TIMEOUT = 3.5
HEADER_SAFE_TOP = 72.0

_default_dryrun_shot_path = interact.default_dryrun_shot_path
DEFAULT_DRYRUN_SHOT = _default_dryrun_shot_path("douyin-share-dryrun.jpg")

AWEME_DETAIL_URL_RE = endpoints.AWEME_DETAIL_RE
SPOTLIGHT_RELATION_URL_RE = endpoints.SPOTLIGHT_RELATION_RE
WEB_SHORTEN_URL_RE = endpoints.WEB_SHORTEN_RE
SHARE_SEND_URL_RE = endpoints.SHARE_SEND_RE
SHARE_SEND_EXCLUDE_RE = endpoints.SHARE_SEND_EXCLUDE_RE

POSITIVE_SHARE_TOAST_RE = re.compile(r"已分享|分享成功|发送成功|已发送")
NEGATIVE_SHARE_TOAST_RE = re.compile(
    r"分享失败|发送失败|无法分享|不能分享|暂不支持分享|操作频繁|频繁|太快|手速|稍后再试|"
    r"限流|隐私设置|拉黑|黑名单|对方设置|安全验证|滑块|请先登录|未登录|登录失效|不存在|已删除"
)
GROUP_COUNT_SUFFIX_RE = re.compile(r"\s*[\(（]\d+[\)）]\s*$")

parse_target = interact.parse_work_target
extract_aweme_id = cdp_rt.extract_aweme_id
is_chat_url = cdp_rt.is_chat_url
CDPClient = cdp_rt.CDPClient
get_work_tab = cdp_rt.get_work_tab
ensure_chat_tab = cdp_rt.ensure_chat_tab
get_chat_tab = cdp_rt.get_chat_tab
park_work_and_refocus_chat = cdp_rt.park_work_and_refocus_chat
call_js_fn = interact.call_js_fn
normalize_recipient_name = guards.normalize_recipient_name
check_recipient_whitelist = guards.check_recipient_whitelist
_rect_is_visible = interact.rect_is_visible
_rect_center = interact.rect_center
is_share_send_xhr_url = endpoints.is_share_send_url


def _already_under_lock(lockfile: Optional[str] = None, ancestor_pids: Optional[set] = None) -> bool:
    if os.environ.get("DOUYIN_SHARE_LOCKED") == "1" or os.environ.get("DOUYIN_CTL_LOCKED") == "1":
        return True
    lf = lockfile or config._read_env("DOUYIN_BOT_LOCKFILE", legacy="SEESTARS_LOCKFILE", default=DEFAULT_LOCKFILE)
    return lock.is_already_under_lock(lockfile=lf, env_flag="DOUYIN_SHARE_LOCKED", ancestor_pids=ancestor_pids)


def _maybe_reexec_with_lock(lock_wait: float, lock_timeout: float, owner: str = "share") -> None:
    if _already_under_lock():
        return
    lf = config._read_env("DOUYIN_BOT_LOCKFILE", legacy="SEESTARS_LOCKFILE", default=DEFAULT_LOCKFILE)
    lock.ensure_locked(
        owner=owner, lock_wait=lock_wait, lock_timeout=lock_timeout,
        env_flag="DOUYIN_SHARE_LOCKED", lockfile=lf, lock_wrapper=LOCK_WRAPPER,
    )


def resolve_share_ledger_key(aweme_id: str, recipient: str) -> str:
    return f"{str(aweme_id or '').strip()}:{normalize_recipient_name(recipient)}"


def validate_share_note(note: Optional[str], send_env_file: Optional[Union[Path, str]] = None) -> Tuple[bool, Optional[str]]:
    if not note:
        return True, None
    if len(note) > MAX_NOTE_CHARS:
        return False, f"share_note_too_long:{len(note)}>{MAX_NOTE_CHARS}"
    hit = guards.check_sensitive_text(note, send_env_file=send_env_file or SEND_ENV_FILE)
    return (False, hit) if hit else (True, None)


def evaluate_trigger_position_for_upward_popover(
    rect: Dict[str, Any],
    viewport: Optional[Dict[str, float]] = None,
    page_type: str = "video",
    min_safe_top: Optional[float] = None,
) -> Dict[str, Any]:
    """Evaluate share trigger vertical placement for Douyin's UPWARD-opening ~468px share popover."""
    vp = viewport or {"width": 1280.0, "height": 720.0}
    vw, vh = float(vp.get("width", 1280.0)), float(vp.get("height", 720.0))
    top, height = float(rect.get("top", rect.get("y", 0.0))), float(rect.get("height", 0.0))
    bottom = float(rect.get("bottom", top + height))
    left, width = float(rect.get("left", rect.get("x", 0.0))), float(rect.get("width", 0.0))
    right = float(rect.get("right", left + width))

    dyn_top = float(min_safe_top) if min_safe_top is not None else selectors.compute_popover_upward_safe_top(vh)
    eff_min_top = min(dyn_top, max(HEADER_SAFE_TOP, vh - 180.0))
    horiz_ok = left >= 0.0 and right <= vw
    base = {"effective_min_top": round(eff_min_top, 1), "trigger_top": round(top, 1), "trigger_bottom": round(bottom, 1)}

    if page_type == "note":
        if top >= HEADER_SAFE_TOP and bottom <= vh - 8.0 and horiz_ok:
            return {**base, "needs_scroll": False, "scroll_block": None, "scroll_delta": 0.0, "upward_headroom_ok": top >= eff_min_top * 0.75, "reason": "note_rail_in_viewport"}
        delta = round(bottom - (vh - 24.0), 1) if bottom > vh - 8.0 else round(top - eff_min_top, 1)
        return {**base, "needs_scroll": True, "scroll_block": "end", "scroll_delta": delta, "upward_headroom_ok": False, "reason": "note_trigger_offscreen_use_block_end"}
    if bottom > vh - 8.0:
        return {**base, "needs_scroll": True, "scroll_block": "end", "scroll_delta": round(bottom - (vh - 24.0), 1), "upward_headroom_ok": False, "reason": "below_viewport_use_block_end"}
    if top < eff_min_top:
        return {**base, "needs_scroll": True, "scroll_block": "end", "scroll_delta": round(top - eff_min_top, 1), "upward_headroom_ok": False, "reason": "too_high_for_upward_popover_use_block_end"}
    if not horiz_ok:
        return {**base, "needs_scroll": True, "scroll_block": "end", "scroll_delta": 0.0, "upward_headroom_ok": True, "reason": "horizontally_offscreen_use_block_end"}
    return {**base, "needs_scroll": False, "scroll_block": None, "scroll_delta": 0.0, "upward_headroom_ok": True, "reason": "in_safe_bottom_zone"}


def check_popover_clipping(popover_rect: Optional[Dict[str, Any]], viewport: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    vp = viewport or {"width": 1280.0, "height": 720.0}
    vw, vh = float(vp.get("width", 1280.0)), float(vp.get("height", 720.0))
    if not isinstance(popover_rect, dict):
        return {"ok": False, "clipped_top": False, "clipped_bottom": False, "reason": "missing_popover_rect"}
    top, left = float(popover_rect.get("top", popover_rect.get("y", 0.0))), float(popover_rect.get("left", popover_rect.get("x", 0.0)))
    w, h = float(popover_rect.get("width", 0.0)), float(popover_rect.get("height", 0.0))
    bottom, right = float(popover_rect.get("bottom", top + h)), float(popover_rect.get("right", left + w))
    dims = {"top": round(top, 1), "bottom": round(bottom, 1), "width": round(w, 1), "height": round(h, 1)}
    if w < POPOVER_MIN_WIDTH or h < POPOVER_MIN_HEIGHT:
        return {"ok": False, "clipped_top": False, "clipped_bottom": False, **dims, "reason": f"popover_too_small:{round(w, 1)}x{round(h, 1)}"}
    ct, cb, ch = top < -4.0, bottom > vh + 8.0, (left < -4.0 or right > vw + 8.0)
    reason = "clipped_above_viewport" if ct else ("clipped_below_viewport" if cb else ("clipped_horizontally" if ch else "fully_visible"))
    return {"ok": not (ct or cb or ch), "clipped_top": ct, "clipped_bottom": cb, "clipped_horiz": ch, "top_overflow_px": round(abs(top), 1) if ct else 0.0, **dims, "reason": reason}


def select_share_trigger(
    candidates: List[Dict[str, Any]],
    page_type: str = "video",
    expected_aweme_id: Optional[str] = None,
    viewport: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    vp = viewport or {"width": 1280.0, "height": 720.0}
    preferred_e2e = "video-player-share" if page_type == "note" else "video-share-icon-container"
    fallback_e2e = "video-share-icon-container" if page_type == "note" else "video-player-share"
    accepted: List[Tuple[Tuple[int, int, int, float], Dict[str, Any]]] = []
    rejected: List[Dict[str, Any]] = []

    for c in candidates or []:
        idx, e2e, rect = c.get("idx"), str(c.get("e2e") or "").strip(), c.get("rect") or {}
        if not _rect_is_visible(rect, TRIGGER_MIN_SIZE, TRIGGER_MIN_SIZE, str(c.get("display") or "block"), str(c.get("visibility") or "visible"), c.get("opacity", 1.0), str(c.get("pointer_events") or "auto")):
            rejected.append({"idx": idx, "e2e": e2e, "reason": "hidden_or_too_small"})
            continue
        feed_vid = str(c.get("feed_active_vid") or "").strip()
        if expected_aweme_id and feed_vid and feed_vid != str(expected_aweme_id):
            rejected.append({"idx": idx, "e2e": e2e, "reason": f"vid_mismatch:{feed_vid}!={expected_aweme_id}"})
            continue
        sel_rank = 0 if e2e == preferred_e2e else (1 if e2e == fallback_e2e else 2)
        ctx_rank = (0 if c.get("in_note_detail") else (1 if c.get("in_feed_active") else 2)) if page_type == "note" else (0 if c.get("in_detail_video_info") else (1 if c.get("in_feed_active") else 2))
        pos = evaluate_trigger_position_for_upward_popover(rect, viewport=vp, page_type=page_type)
        svg_rect = c.get("svg_rect")
        hover_rect = svg_rect if _rect_is_visible(svg_rect, min_w=12.0, min_h=12.0) else rect
        enriched = {**c, "selector": f'[data-e2e="{e2e}"]', "hover_point": _rect_center(hover_rect), "positioning": pos}
        accepted.append(((sel_rank, ctx_rank, 0 if not pos["needs_scroll"] else 1, -float(rect.get("top", rect.get("y", 0.0)))), enriched))

    if not accepted:
        return {"found": False, "reason": "share_trigger_not_found", "preferred_e2e": preferred_e2e, "rejected": rejected}
    accepted.sort(key=lambda item: item[0])
    ch = accepted[0][1]
    return {
        "found": True, "idx": int(ch.get("idx", 0)), "e2e": ch.get("e2e"), "selector": ch["selector"],
        "rect": ch["rect"], "svg_rect": ch.get("svg_rect"), "hover_point": ch["hover_point"],
        "positioning": ch["positioning"], "in_detail_video_info": bool(ch.get("in_detail_video_info")),
        "in_note_detail": bool(ch.get("in_note_detail")), "rejected": rejected,
    }


def _dedupe_recipient_matches(matches: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if len(matches) <= 1:
        return matches
    out, seen_ids = [], set()
    for m in matches:
        ident = str(m.get("conversation_id") or m.get("uid") or m.get("sec_uid") or "").strip()
        if ident:
            if ident in seen_ids:
                continue
            seen_ids.add(ident)
        out.append(m)
    return out


def select_share_recipient_candidate(
    rows: List[Dict[str, Any]],
    query: str,
    *,
    expected_uid: str = "",
) -> Dict[str, Any]:
    norm_q = normalize_recipient_name(query)
    if not norm_q:
        return {"found": False, "ambiguous": False, "match_type": None, "matched": None, "reason": "empty_recipient_query", "candidates": []}
    valid_rows = [
        {**r, "name_normalized": nn}
        for r in (rows or [])
        if isinstance(r, dict) and (nn := normalize_recipient_name(str(r.get("name") or "")))
    ]
    if not valid_rows:
        return {"found": False, "ambiguous": False, "match_type": None, "matched": None, "reason": "no_recipient_rows_rendered", "candidates": []}

    exp_uid = str(expected_uid or "").strip()
    ql = norm_q.lower()
    tiers = (
        ("exact", "matched_exact", "ambiguous_exact_recipient", [r for r in valid_rows if r["name_normalized"] == norm_q]),
        ("exact_ci", "matched_exact_ci", "ambiguous_ci_recipient", [r for r in valid_rows if r["name_normalized"].lower() == ql]),
        ("exact_group_base", "matched_exact_group_base", "ambiguous_group_base_recipient", [r for r in valid_rows if GROUP_COUNT_SUFFIX_RE.sub("", r["name_normalized"]).strip().lower() == ql]),
    )
    for mtype, ok_reason, amb_prefix, raw_hits in tiers:
        hits = _dedupe_recipient_matches(raw_hits)
        if exp_uid and len(hits) > 1:
            uid_hits = [
                r for r in hits
                if str(r.get("uid") or r.get("data_userid") or "").strip() == exp_uid
            ]
            if len(uid_hits) == 1:
                hits = uid_hits
        if len(hits) == 1:
            return {"found": True, "ambiguous": False, "match_type": mtype, "matched": hits[0], "reason": ok_reason, "candidates": [r["name_normalized"] for r in hits]}
        if len(hits) > 1:
            return {"found": False, "ambiguous": True, "match_type": mtype, "matched": None, "reason": f"{amb_prefix}:{len(hits)}_matches", "candidates": [r["name_normalized"] for r in hits[:6]]}

    partials = [r["name_normalized"] for r in valid_rows if ql in r["name_normalized"].lower()]
    if len(partials) > 1:
        return {"found": False, "ambiguous": True, "match_type": None, "matched": None, "reason": f"ambiguous_partial_recipient:{len(partials)}_matches", "candidates": partials[:6]}
    if len(partials) == 1:
        return {"found": False, "ambiguous": False, "match_type": None, "matched": None, "reason": "recipient_no_exact_match", "candidates": partials}
    return {"found": False, "ambiguous": False, "match_type": None, "matched": None, "reason": "recipient_not_found", "candidates": [r["name_normalized"] for r in valid_rows[:6]]}


def parse_share_send_payload(
    payload: Optional[Dict[str, Any]],
    http_status: int,
    raw_body_len: int = 0,
    raw_body_preview: str = "",
    method: str = "",
    content_type: str = "",
    url: str = "",
    body_fetch_error: str = "",
) -> Dict[str, Any]:
    ctype_l, url_l, preview_l = (content_type or "").lower(), (url or "").lower(), str(raw_body_preview or "").lstrip().lower()
    is_bin_ct = any(k in ctype_l for k in ("protobuf", "octet-stream", "x-protobuf"))
    is_im_bin = (
        any(k in url_l for k in ("imapi.douyin.com", "imapi.snssdk.com", "/v1/message/send", "/im/v1/message/send"))
        and "text/html" not in ctype_l and "application/json" not in ctype_l
        and not preview_l.startswith(("<!doctype", "<html"))
    )
    if not isinstance(payload, dict):
        return {
            "http_status": http_status, "method": method, "content_type": content_type, "parse_ok": False,
            "binary_ok": bool(http_status == 200 and payload is None and raw_body_len > 0 and (is_bin_ct or is_im_bin)),
            "body_evicted_binary": bool(http_status == 200 and payload is None and bool(body_fetch_error) and (is_bin_ct or is_im_bin)),
            **({"body_fetch_error": str(body_fetch_error)[:120]} if body_fetch_error else {}),
            "raw_body_len": int(raw_body_len), "raw_body_preview": str(raw_body_preview or "")[:120],
            "status_code": None, "effective_status_code": None, "status_msg": "", "msg_id": None,
            "is_rate_limit": False, "is_auth_error": False,
        }

    raw_code = next((payload[k] for k in ("status_code", "code", "err_no", "errno", "check_code") if k in payload and payload[k] is not None and not isinstance(payload[k], bool)), None)
    eff_code: Optional[int] = None
    if raw_code is not None:
        try:
            eff_code = int(str(raw_code).strip())
        except (ValueError, TypeError):
            eff_code = None
    msg = str(payload.get("status_msg") or payload.get("message") or payload.get("err_tips") or payload.get("check_message") or payload.get("msg") or "").strip()
    msg_id: Optional[str] = None
    for src in (payload, payload.get("data") if isinstance(payload.get("data"), dict) else {}):
        for k in ("server_message_id", "msg_id", "message_id", "client_msg_id"):
            v = src.get(k)
            if v is not None and str(v).strip() and str(v).strip() != "0":
                msg_id = str(v).strip()
                break
        if msg_id:
            break
    if eff_code is None and http_status == 200 and (msg_id or payload.get("success") is True):
        eff_code = 0
    return {
        "http_status": http_status, "method": method, "content_type": content_type,
        "parse_ok": True, "binary_ok": False, "raw_body_len": int(raw_body_len),
        "raw_body_preview": str(raw_body_preview or "")[:120],
        "status_code": eff_code, "effective_status_code": eff_code, "status_msg": msg[:160], "msg_id": msg_id,
        "is_rate_limit": bool((eff_code in safety.RATE_LIMIT_ERROR_CODES) or (msg and safety.RATE_LIMIT_MSG_RE.search(msg))),
        "is_auth_error": bool(eff_code in safety.AUTH_ERROR_CODES),
    }


def classify_share_outcome(
    send_res: Optional[Dict[str, Any]],
    send_failures: List[Dict[str, Any]],
    dom_flipped: bool,
    toast_text: str = "",
    post_captcha: bool = False,
    post_login_expired: bool = False,
    post_drifted: bool = False,
) -> Dict[str, Any]:
    clean_toast = str(sanitize_surrogates(toast_text or "")).strip()
    pos_toast = bool(clean_toast and POSITIVE_SHARE_TOAST_RE.search(clean_toast) and not NEGATIVE_SHARE_TOAST_RE.search(clean_toast))
    neg_toast = bool(clean_toast and NEGATIVE_SHARE_TOAST_RE.search(clean_toast))

    sr = send_res if isinstance(send_res, dict) else {}
    http_status = int(sr.get("http_status") or 0) if send_res else 0
    eff_code, status_msg, msg_id = sr.get("effective_status_code"), str(sr.get("status_msg") or ""), sr.get("msg_id")

    xhr_confirmed = bool(
        isinstance(send_res, dict) and http_status == 200 and (
            (sr.get("parse_ok") and eff_code == 0)
            or (sr.get("binary_ok") and (dom_flipped or pos_toast))
            or (sr.get("body_evicted_binary") and not send_failures and not post_drifted and dom_flipped and pos_toast)
        )
    )
    xhr_rejected = bool(isinstance(send_res, dict) and ((sr.get("parse_ok") and eff_code is not None and eff_code != 0) or (400 <= http_status < 500)))

    if xhr_rejected:
        tr = safety.translate_douyin_error(eff_code, status_msg, toast_text=clean_toast, action="share")
        pause = bool(tr.get("pause_for_human") or post_captcha or post_login_expired or sr.get("is_auth_error"))
        return {
            "ok": False, "ledger_status": ledger.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_FAILED_DEFINITE,
            "xhr_confirmed": False, "dom_flipped": bool(dom_flipped), "toast_confirmed": pos_toast, "dual_verified": False,
            "msg_id": msg_id, "rate_limited": bool(tr.get("error_category") == "rate_limited" or sr.get("is_rate_limit")),
            "pause_for_human": pause,
            "reason": f"share_xhr_rejected_code_{eff_code}" if eff_code is not None else f"share_xhr_http_{http_status}",
            "error_code": tr.get("error_code"), "error_category": tr.get("error_category"),
            "human_message": tr.get("human_message", ""), "retryable": bool(tr.get("retryable", False)),
            "toast_text": tr.get("toast_text", clean_toast),
        }

    if xhr_confirmed:
        pause = bool(post_captcha or post_login_expired)
        reason = "dual_verified_xhr_dom_and_toast" if (dom_flipped and pos_toast) else ("dual_verified_xhr_and_dom" if dom_flipped else ("dual_verified_xhr_and_toast" if pos_toast else "xhr_confirmed_only"))
        return {
            "ok": not pause, "ledger_status": ledger.STATUS_CONFIRMED,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_OK,
            "xhr_confirmed": True, "dom_flipped": bool(dom_flipped), "toast_confirmed": pos_toast,
            "dual_verified": bool(dom_flipped or pos_toast), "msg_id": msg_id,
            "rate_limited": False, "pause_for_human": pause,
            "reason": f"{reason}_but_post_captcha" if pause else reason, "error_code": None,
            "error_category": ("captcha_required" if post_captcha else "auth_required") if pause else None,
            "human_message": ("分享后触发安全验证，请人工处理" if post_captcha else "分享后登录态失效，请重新登录") if pause else "",
            "retryable": False, "toast_text": clean_toast,
        }

    if post_captcha or post_login_expired:
        tr = safety.translate_douyin_error(None, "", toast_text=clean_toast, action="share") if (clean_toast and not pos_toast) else None
        return {
            "ok": False,
            "ledger_status": ledger.STATUS_UNKNOWN_NEED_AUDIT if (dom_flipped or pos_toast) else ledger.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_CAPTCHA_OR_AUTH,
            "xhr_confirmed": False, "dom_flipped": bool(dom_flipped), "toast_confirmed": pos_toast, "dual_verified": False,
            "msg_id": msg_id, "rate_limited": bool(tr and tr.get("error_category") == "rate_limited"),
            "pause_for_human": True,
            "reason": "captcha_after_share_click" if post_captcha else "login_expired_after_share_click",
            "error_code": tr.get("error_code") if tr else None,
            "error_category": "captcha_required" if post_captcha else "auth_required",
            "human_message": (tr.get("human_message") if (tr and tr.get("human_message")) else ("触发安全验证，请人工处理" if post_captcha else "登录态失效或需要重新登录")),
            "retryable": False, "toast_text": clean_toast,
        }

    if neg_toast:
        tr = safety.translate_douyin_error(None, "", toast_text=clean_toast, action="share")
        pause, rl = bool(tr.get("pause_for_human")), bool(tr.get("error_category") == "rate_limited")
        if dom_flipped:
            return {
                "ok": False, "ledger_status": ledger.STATUS_UNKNOWN_NEED_AUDIT,
                "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_UNKNOWN_AUDIT,
                "xhr_confirmed": False, "dom_flipped": True, "toast_confirmed": False, "dual_verified": False,
                "msg_id": msg_id, "rate_limited": rl, "pause_for_human": pause,
                "reason": "negative_toast_conflict_with_dom_flip",
                "error_code": tr.get("error_code"), "error_category": tr.get("error_category"),
                "human_message": tr.get("human_message", ""), "retryable": False, "toast_text": clean_toast,
            }
        return {
            "ok": False, "ledger_status": ledger.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_FAILED_DEFINITE,
            "xhr_confirmed": False, "dom_flipped": False, "toast_confirmed": False, "dual_verified": False,
            "msg_id": msg_id, "rate_limited": rl, "pause_for_human": pause,
            "reason": f"share_rejected_toast:{tr.get('error_category') or 'unknown'}",
            "error_code": tr.get("error_code"), "error_category": tr.get("error_category"),
            "human_message": tr.get("human_message", ""), "retryable": False, "toast_text": clean_toast,
        }

    if (send_res is None) and (not send_failures) and (not post_drifted) and (dom_flipped or pos_toast):
        dual = bool(dom_flipped and pos_toast)
        reason = "dom_and_toast_confirmed_no_xhr" if dual else ("dom_flipped_without_xhr" if dom_flipped else "positive_toast_without_xhr")
        return {
            "ok": True, "ledger_status": ledger.STATUS_CONFIRMED, "exit_code": EXIT_OK,
            "xhr_confirmed": False, "dom_flipped": bool(dom_flipped), "toast_confirmed": pos_toast, "dual_verified": dual,
            "msg_id": msg_id, "rate_limited": False, "pause_for_human": False,
            "warning": "xhr_not_captured_verify_recommended" if not dual else None,
            "reason": reason, "error_code": None, "error_category": None, "human_message": "", "retryable": False, "toast_text": clean_toast,
        }

    parts = []
    if post_drifted:
        parts.append("url_drifted")
    if send_failures:
        parts.append("xhr_loading_failed")
    if send_res is None:
        parts.append("no_share_xhr")
    elif http_status and http_status != 200:
        parts.append(f"http_{http_status}")
    else:
        parts.append("unverified_share_response")
    if not dom_flipped:
        parts.append("dom_unflipped")
    if not pos_toast:
        parts.append("no_positive_toast")
    tr = safety.translate_douyin_error(None, "", toast_text=clean_toast, action="share") if (clean_toast and not pos_toast) else None
    return {
        "ok": False, "ledger_status": ledger.STATUS_UNKNOWN_NEED_AUDIT, "exit_code": EXIT_UNKNOWN_AUDIT,
        "xhr_confirmed": False, "dom_flipped": bool(dom_flipped), "toast_confirmed": pos_toast, "dual_verified": False,
        "msg_id": msg_id, "rate_limited": bool(tr and tr.get("error_category") == "rate_limited"), "pause_for_human": False,
        "reason": "+".join(parts), "error_code": tr.get("error_code") if tr else None,
        "error_category": (tr.get("error_category") if tr else None) or "unknown",
        "human_message": (tr.get("human_message") if (tr and tr.get("human_message")) else "分享结果未确认（未捕获成功回执且界面未确认翻转），请先只读审计 /chat"),
        "retryable": False, "toast_text": clean_toast,
    }


class ShareNetworkCapture:
    """Passive XHR capture for share workflows powered by `CDPNetworkTap`."""

    def __init__(self) -> None:
        self.tap = CDPNetworkTap(
            routes={"send": endpoints.is_share_send_url, "spotlight": endpoints.SPOTLIGHT_RELATION_RE, "shorten": endpoints.WEB_SHORTEN_RE, "detail": endpoints.AWEME_DETAIL_RE},
            submit_routes=("send",),
            immediate_fetch=True,
        )
        self.details: List[Dict[str, Any]] = []
        self.spotlight_relations: List[Dict[str, Any]] = []
        self.shorten_links: List[str] = []
        self.send_requests: List[Dict[str, Any]] = []
        self.send_responses: List[Dict[str, Any]] = []
        self.send_failures: List[Dict[str, Any]] = []
        self._processed_record_ids: set = set()
        self._processed_req_ids: set = set()
        self._processed_fail_ids: set = set()

    def reset_send(self) -> None:
        self.tap.reset_route("send")
        self.send_requests.clear()
        self.send_responses.clear()
        self.send_failures.clear()
        self._processed_record_ids = {k for k in self._processed_record_ids if not k.startswith("send:")}
        self._processed_req_ids.clear()
        self._processed_fail_ids.clear()

    def pick_best_send_response(self) -> Optional[Dict[str, Any]]:
        if not self.send_responses:
            return None
        for resp in reversed(self.send_responses):
            hst = resp.get("http_status")
            if resp.get("parse_ok") or resp.get("binary_ok") or resp.get("body_evicted_binary") or (isinstance(hst, int) and 400 <= hst < 500):
                return resp
        return self.send_responses[-1]

    def _sync_from_tap(self) -> None:
        for req in self.tap.requests.get("send", ()):
            rid = str(req.get("request_id") or "")
            if not (rid and rid in self._processed_req_ids):
                if rid:
                    self._processed_req_ids.add(rid)
                self.send_requests.append({"request_id": rid, "method": req.get("method", ""), "url": req.get("base_url") or str(req.get("url") or "").split("?")[0]})
        for fail in self.tap.failures.get("send", ()):
            rid = str(fail.get("request_id") or "")
            if not (rid and rid in self._processed_fail_ids):
                if rid:
                    self._processed_fail_ids.add(rid)
                self.send_failures.append({"request_id": rid, "error_text": fail.get("error_text", ""), "canceled": bool(fail.get("canceled"))})
        for route in ("send", "spotlight", "shorten", "detail"):
            for rec in self.tap.records.get(route, ()):
                key = f"{route}:{rec.get('request_id')}"
                if key in self._processed_record_ids:
                    continue
                self._processed_record_ids.add(key)
                payload = rec.get("payload")
                if route == "send":
                    parsed = parse_share_send_payload(
                        payload if isinstance(payload, dict) else None,
                        int(rec.get("http_status") or 0),
                        raw_body_len=int(rec.get("raw_body_len") or 0),
                        raw_body_preview=str(rec.get("raw_body_preview") or ""),
                        method=str(rec.get("method") or ""),
                        content_type=str(rec.get("content_type") or ""),
                        url=str(rec.get("url") or ""),
                        body_fetch_error=str(rec.get("body_fetch_error") or ""),
                    )
                    parsed["url"] = str(rec.get("base_url") or str(rec.get("url") or "").split("?")[0])
                    self.send_responses.append(parsed)
                elif route == "spotlight" and isinstance(payload, dict):
                    self.spotlight_relations.append(payload)
                elif route == "shorten" and isinstance(payload, dict) and (su := str(payload.get("data") or "").strip()):
                    self.shorten_links.append(su)
                elif route == "detail" and isinstance(payload, dict):
                    self.details.append(payload)

    def drain(self, cdp: Any) -> None:
        interact.drain_network_tap(self.tap, cdp)
        self._sync_from_tap()

    def collect(self, cdp: Any, include_unfinished_send: bool = False) -> None:
        self.drain(cdp)
        self.tap.collect(cdp, include_unfinished_submit=bool(include_unfinished_send))
        self._sync_from_tap()

    def get_detail_for_aweme(self, aweme_id: str) -> Optional[Dict[str, Any]]:
        for d in reversed(self.details):
            ad = d.get("aweme_detail") if d.get("status_code") == 0 else None
            if isinstance(ad, dict) and (not aweme_id or str(ad.get("aweme_id") or "") == str(aweme_id)):
                return {"aweme_id": str(ad.get("aweme_id") or ""), "aweme_type": ad.get("aweme_type"), "desc": str(ad.get("desc") or "")[:120]}
        return None


__all__ = [
    "STATE_DB", "SEND_ENV_FILE", "LOCK_WRAPPER", "DEFAULT_LOCKFILE", "EXIT_OK", "EXIT_RUNTIME_ERR",
    "EXIT_INVALID_ARG", "EXIT_CAPTCHA_OR_AUTH", "EXIT_FAILED_DEFINITE", "EXIT_BLOCKED_GATE",
    "EXIT_UNKNOWN_AUDIT", "DEFAULT_SHARE_TIMEOUT", "DEFAULT_HEARTBEAT_INTERVAL", "MAX_NOTE_CHARS",
    "TRIGGER_MIN_SIZE", "POPOVER_MIN_WIDTH", "POPOVER_MIN_HEIGHT", "POPOVER_UPWARD_SAFE_TOP",
    "POPOVER_OPEN_TIMEOUT", "HEADER_SAFE_TOP", "DEFAULT_DRYRUN_SHOT", "AWEME_DETAIL_URL_RE",
    "SPOTLIGHT_RELATION_URL_RE", "WEB_SHORTEN_URL_RE", "SHARE_SEND_URL_RE", "SHARE_SEND_EXCLUDE_RE",
    "POSITIVE_SHARE_TOAST_RE", "NEGATIVE_SHARE_TOAST_RE", "GROUP_COUNT_SUFFIX_RE", "parse_target",
    "extract_aweme_id", "is_chat_url", "CDPClient", "_already_under_lock", "_maybe_reexec_with_lock",
    "get_work_tab", "ensure_chat_tab", "get_chat_tab", "park_work_and_refocus_chat", "call_js_fn",
    "normalize_recipient_name", "resolve_share_ledger_key", "validate_share_note",
    "check_recipient_whitelist", "_rect_is_visible", "_rect_center",
    "evaluate_trigger_position_for_upward_popover", "check_popover_clipping", "select_share_trigger",
    "select_share_recipient_candidate", "is_share_send_xhr_url", "parse_share_send_payload",
    "classify_share_outcome", "ShareNetworkCapture",
]
