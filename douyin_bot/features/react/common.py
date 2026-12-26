#!/usr/bin/env python3
"""douyin_bot.features.react.common — Specs, outcome classifiers & ReactNetworkCapture (CDPNetworkTap)."""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Tuple

import douyin_actions as da  # noqa: E402
import douyin_cdp as cdpmod  # noqa: E402
import douyin_comment as dc  # noqa: E402
from douyin_bot.adapters.douyin import endpoints as dy_endpoints
from douyin_bot.adapters.douyin import evidence as dy_evidence
from douyin_bot.runtime import interact, network as rt_network

STATE_DB = cdpmod.STATE_DB
SEND_ENV_FILE = cdpmod.SEND_ENV_FILE
LOCK_WRAPPER = cdpmod.LOCK_WRAPPER
DEFAULT_LOCKFILE = cdpmod.DEFAULT_LOCKFILE

EXIT_OK = dc.EXIT_OK
EXIT_RUNTIME_ERR = dc.EXIT_RUNTIME_ERR
EXIT_INVALID_ARG = dc.EXIT_INVALID_ARG
EXIT_CAPTCHA_OR_AUTH = dc.EXIT_CAPTCHA_OR_AUTH
EXIT_FAILED_DEFINITE = dc.EXIT_FAILED_DEFINITE
EXIT_BLOCKED_GATE = dc.EXIT_BLOCKED_GATE
EXIT_UNKNOWN_AUDIT = dc.EXIT_UNKNOWN_AUDIT

HEADER_SAFE_TOP = dc.HEADER_SAFE_TOP
BUTTON_MIN_SIZE = 16.0
DEFAULT_REACT_TIMEOUT = 35.0
DEFAULT_COMMENT_LIKE_TIMEOUT = 50.0
DEFAULT_HEARTBEAT_INTERVAL = dc.DEFAULT_HEARTBEAT_INTERVAL

DIGG_SUBMIT_URL_RE = dy_endpoints.DIGG_SUBMIT_RE
COLLECT_SUBMIT_URL_RE = dy_endpoints.COLLECT_SUBMIT_RE
COMMENT_DIGG_SUBMIT_URL_RE = dy_endpoints.COMMENT_DIGG_RE
COMMENT_LIST_URL_RE = dc.COMMENT_LIST_URL_RE
COMMENT_REPLY_LIST_URL_RE = dc.COMMENT_REPLY_LIST_URL_RE
AWEME_DETAIL_URL_RE = dc.AWEME_DETAIL_URL_RE

RATE_LIMIT_MSG_RE = re.compile(r"太快|频繁|封禁|受限|稍后再试")
AUTH_ERROR_CODES = frozenset({8}) | frozenset(cdpmod.AUTH_ERROR_CODES)
RATE_LIMIT_ERROR_CODES = frozenset({3009007, 3009008}) | frozenset(cdpmod.RATE_LIMIT_ERROR_CODES)
RGB_RE = dy_evidence.RGB_RE

_default_dryrun_shot_path = interact.default_dryrun_shot_path
parse_rgb = dy_evidence.parse_rgb
parse_count_text = interact.parse_count_text
compare_counts = interact.compare_counts


def is_white_inactive_rgb(r: int, g: int, b: int, a: float) -> bool:
    return r >= 220 and g >= 220 and b >= 220 and a >= 0.4


def is_like_active_rgb(r: int, g: int, b: int, a: float) -> bool:
    return r >= 220 and g <= 80 and b <= 110 and a >= 0.6


def is_favorite_active_rgb(r: int, g: int, b: int, a: float) -> bool:
    return r >= 220 and 140 <= g <= 230 and b <= 80 and a >= 0.6


def is_comment_like_inactive_rgb(r: int, g: int, b: int, a: float) -> bool:
    return (max(r, g, b) - min(r, g, b)) <= 35 and a >= 0.15


ACTION_SPECS: Dict[str, Dict[str, Any]] = {
    "like": {
        "action_type": "like", "label_zh": "点赞", "e2e_attr": "video-player-digg",
        "e2e_selector": '[data-e2e="video-player-digg"]',
        "state_active": "video-player-is-digged", "state_inactive": "video-player-no-digged",
        "detail_xhr_field": "user_digged", "detail_count_field": "digg_count", "zero_label": "赞",
        "submit_url_re": DIGG_SUBMIT_URL_RE, "submit_path_hint": "/aweme/v1/web/commit/item/digg/",
        "default_dryrun_shot": _default_dryrun_shot_path("douyin-like-dryrun.jpg"),
        "active_color_fn": is_like_active_rgb,
    },
    "favorite": {
        "action_type": "favorite", "label_zh": "收藏", "e2e_attr": "video-player-collect",
        "e2e_selector": '[data-e2e="video-player-collect"]',
        "state_active": "video-player-is-collected", "state_inactive": "video-player-no-collect",
        "detail_xhr_field": "collect_stat", "detail_count_field": "collect_count", "zero_label": "收藏",
        "submit_url_re": COLLECT_SUBMIT_URL_RE, "submit_path_hint": "/aweme/v1/web/aweme/collect/",
        "default_dryrun_shot": _default_dryrun_shot_path("douyin-favorite-dryrun.jpg"),
        "active_color_fn": is_favorite_active_rgb,
    },
    "comment_like": {
        "action_type": "comment_like", "label_zh": "评论点赞", "e2e_attr": None, "e2e_selector": None,
        "state_active": "active", "state_inactive": "inactive",
        "detail_xhr_field": "user_digged", "detail_count_field": "digg_count", "zero_label": "赞",
        "submit_url_re": COMMENT_DIGG_SUBMIT_URL_RE, "submit_path_hint": "/aweme/v1/web/comment/digg/",
        "default_dryrun_shot": _default_dryrun_shot_path("douyin-comment-like-dryrun.jpg"),
        "active_color_fn": is_like_active_rgb,
    },
}


def resolve_react_ledger_key(action_type: str, aweme_id: str, cid: str = "", match_query: str = "") -> str:
    if action_type != "comment_like":
        return aweme_id
    if c := (cid or "").strip():
        return f"{aweme_id}:{c}"
    if mq := dc.normalize_comment_text(match_query or ""):
        return f"{aweme_id}:m:{mq[:48]}"
    return aweme_id


def get_action_spec(action_type: str) -> Dict[str, Any]:
    if action_type not in ACTION_SPECS:
        raise ValueError(f"unsupported_action_type:{action_type}")
    return ACTION_SPECS[action_type]


def _already_under_lock(lockfile: Optional[str] = None, ancestor_pids: Optional[set] = None) -> bool:
    if os.environ.get("DOUYIN_REACT_LOCKED") == "1" or os.environ.get("DOUYIN_COMMENT_LOCKED") == "1":
        return True
    return dc._already_under_lock(lockfile=lockfile, ancestor_pids=ancestor_pids)


def _maybe_reexec_with_lock(lock_wait: float, lock_timeout: float, owner: str) -> None:
    if not _already_under_lock():
        cdpmod.ensure_locked(owner=owner, lock_wait=lock_wait, lock_timeout=lock_timeout, env_flag="DOUYIN_REACT_LOCKED", lockfile=DEFAULT_LOCKFILE, lock_wrapper=LOCK_WRAPPER)


def classify_comment_like_color(fills: List[str], strokes: Optional[List[str]] = None, is_lottie: bool = False) -> str:
    if is_lottie:
        return "skipped_lottie"
    parsed = [p for c in list(fills or []) + list(strokes or []) if (p := parse_rgb(c)) is not None and p[3] > 0.05]
    if not parsed:
        return "no_color"
    if any(is_like_active_rgb(*rgb) for rgb in parsed):
        return "active"
    return "inactive" if any(is_comment_like_inactive_rgb(*rgb) for rgb in parsed) else "unknown"


def classify_svg_color(action_type: str, fills: List[str], is_lottie: bool = False) -> str:
    spec = get_action_spec(action_type)
    if is_lottie:
        return "skipped_lottie"
    parsed = [p for f in (fills or []) if (p := parse_rgb(f)) is not None]
    if not parsed:
        return "no_color"
    active_fn: Callable[[int, int, int, float], bool] = spec["active_color_fn"]
    has_active, has_inactive = any(active_fn(*rgb) for rgb in parsed), any(is_white_inactive_rgb(*rgb) for rgb in parsed)
    return "active" if (has_active and not has_inactive) else ("inactive" if (has_inactive and not has_active) else "unknown")


def extract_submit_request_params(url: str, post_data: str = "") -> Dict[str, str]:
    keep_keys = ("cid", "aweme_id", "digg_type", "item_type", "level", "action_type")
    out: Dict[str, str] = {}
    for src, is_json_cand in ((urllib.parse.urlparse(url).query if url else "", False), (str(post_data or "").strip(), True)):
        if not src:
            continue
        if is_json_cand and src.startswith("{"):
            try:
                if isinstance(obj := json.loads(src), dict):
                    out.update({k: str(obj[k]).strip() for k in keep_keys if k in obj and obj[k] is not None and str(obj[k]).strip()})
                continue
            except Exception:
                pass
        try:
            q = urllib.parse.parse_qs(src, keep_blank_values=False)
            out.update({k: str(q[k][-1]).strip() for k in keep_keys if q.get(k)})
        except Exception:
            pass
    return out


def validate_comment_like_submit_request(submit_requests: List[Dict[str, Any]], target_cid: str = "", aweme_id: str = "") -> Dict[str, Any]:
    params = next((r["params"] for r in reversed(submit_requests or []) if isinstance(r, dict) and isinstance(r.get("params"), dict) and r["params"]), None)
    if not params:
        return {"ok": True, "checked": False, "reason": "no_request_params_captured"}
    digg_type = str(params.get("digg_type") or "").strip()
    if digg_type == "2":
        return {"ok": False, "checked": True, "reason": "comment_like_request_digg_type_unlike", "digg_type": digg_type, "params": params}
    if digg_type and digg_type != "1":
        return {"ok": False, "checked": True, "reason": f"comment_like_request_unexpected_digg_type:{digg_type}", "digg_type": digg_type, "params": params}
    req_cid = str(params.get("cid") or "").strip()
    if target_cid and req_cid and req_cid != str(target_cid).strip():
        return {"ok": False, "checked": True, "reason": f"comment_like_request_cid_mismatch:{req_cid}!={target_cid}", "params": params}
    req_aweme = str(params.get("aweme_id") or "").strip()
    if aweme_id and req_aweme and req_aweme != str(aweme_id).strip():
        return {"ok": False, "checked": True, "reason": f"comment_like_request_aweme_mismatch:{req_aweme}!={aweme_id}", "params": params}
    return {"ok": True, "checked": True, "reason": "ok", "params": params}


def classify_comment_like_persistence(
    xhr_comment: Optional[Dict[str, Any]],
    dom_state: Optional[Dict[str, Any]],
    found_comment: bool = True,
    reload_error: str = "",
) -> Dict[str, Any]:
    xhr_ud: Optional[int] = None
    xhr_digg_count: Any = None
    if isinstance(xhr_comment, dict):
        raw_ud = xhr_comment.get("user_digged")
        xhr_ud = 1 if raw_ud in (1, True, "1") else (0 if raw_ud in (0, False, "0") else None)
        xhr_digg_count = xhr_comment.get("digg_count")
    dom_st, dom_rel = str((dom_state or {}).get("state") or "unclear"), bool((dom_state or {}).get("reliable"))
    shadow_msg = "抖音接口虽返回 status_code=0，但刷新回读确认点赞未落盘（疑似网页版评论点赞触发服务端静默丢弃），未记为成功"

    if xhr_ud == 1:
        return {"ok": True, "persistence_verified": True, "ledger_status": da.STATUS_CONFIRMED, "exit_code": EXIT_OK, "reason": "comment_like_persistence_confirmed_xhr", "error_category": None, "human_message": "", "retryable": False, "source": "xhr", "post_reload_user_digged": 1, "post_reload_digg_count": xhr_digg_count}
    if xhr_ud == 0:
        return {"ok": False, "persistence_verified": False, "ledger_status": da.STATUS_FAILED_DEFINITE, "exit_code": EXIT_FAILED_DEFINITE, "reason": "comment_like_shadow_dropped_after_status_0", "error_category": "risk_shadow_drop", "human_message": shadow_msg, "retryable": False, "source": "xhr", "post_reload_user_digged": 0, "post_reload_digg_count": xhr_digg_count}
    dom_cnt = ((dom_state or {}).get("count") or {}).get("value")
    if found_comment and dom_rel and dom_st == "active":
        return {"ok": True, "persistence_verified": True, "ledger_status": da.STATUS_CONFIRMED, "exit_code": EXIT_OK, "reason": "comment_like_persistence_confirmed_dom", "error_category": None, "human_message": "", "retryable": False, "source": "dom", "post_reload_user_digged": None, "post_reload_digg_count": dom_cnt}
    if found_comment and dom_rel and dom_st == "inactive":
        return {"ok": False, "persistence_verified": False, "ledger_status": da.STATUS_FAILED_DEFINITE, "exit_code": EXIT_FAILED_DEFINITE, "reason": "comment_like_shadow_dropped_after_status_0", "error_category": "risk_shadow_drop", "human_message": shadow_msg, "retryable": False, "source": "dom", "post_reload_user_digged": None, "post_reload_digg_count": dom_cnt}
    return {
        "ok": False, "persistence_verified": None, "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT, "exit_code": EXIT_UNKNOWN_AUDIT,
        "reason": "comment_like_persist_check_inconclusive", "error_category": "persist_check_inconclusive",
        "human_message": "评论点赞接口返回 status_code=0，但刷新回读未能定位或确认目标评论状态，已标记待审计（未记为成功）",
        "retryable": False, "source": "none",
        "detail": reload_error or ("comment_not_found_after_reload" if not found_comment else f"dom_state_{dom_st}"),
    }


def parse_submit_payload(
    action_type: str,
    payload: Any,
    http_status: int,
    raw_body_len: Optional[int] = None,
    raw_body_preview: str = "",
    method: str = "",
) -> Dict[str, Any]:
    get_action_spec(action_type)
    extra_meta: Dict[str, Any] = {}
    if method:
        extra_meta["method"] = str(method).upper()
    if raw_body_len is not None:
        extra_meta["raw_body_len"] = int(raw_body_len)
        extra_meta["raw_body_preview"] = str(raw_body_preview or "")[:120]
    if not isinstance(payload, dict):
        return {
            "http_status": http_status, "status_code": None, "effective_status_code": None, "is_digg": None,
            "status_msg": "", "is_auth_error": False, "is_captcha_error": False, "is_rate_limit": False,
            "parse_ok": False, **extra_meta,
        }
    status_code = payload.get("status_code")
    if status_code is not None:
        try:
            status_code = int(status_code)
        except Exception:
            pass
    status_msg = str(payload.get("status_msg") or payload.get("message") or "").strip()
    is_digg = payload.get("is_digg") if "is_digg" in payload else None
    if isinstance(raw_log_pb := payload.get("log_pb"), dict):
        extra_meta["log_pb"] = {str(k): str(v)[:80] for k, v in list(raw_log_pb.items())[:4]}
    eff_code = -1 if (action_type == "like" and status_code == 0 and is_digg is None) else status_code
    return {
        "http_status": http_status, "status_code": status_code, "effective_status_code": eff_code,
        "is_digg": is_digg, "status_msg": status_msg[:160],
        "is_auth_error": bool(eff_code in AUTH_ERROR_CODES),
        "is_captcha_error": bool(eff_code not in (None, 0) and dc.CAPTCHA_MSG_RE.search(status_msg)),
        "is_rate_limit": bool(eff_code in RATE_LIMIT_ERROR_CODES or (eff_code not in (None, 0) and RATE_LIMIT_MSG_RE.search(status_msg))),
        "parse_ok": True, **extra_meta,
    }


def classify_react_outcome(
    action_type: str,
    submit_res: Optional[Dict[str, Any]],
    submit_failures: List[Dict[str, Any]],
    state_after: Dict[str, Any],
    count_cmp: Dict[str, Any],
    post_captcha: bool = False,
    post_login_expired: bool = False,
    post_drifted: bool = False,
    toast_text: str = "",
    request_validation: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    spec = get_action_spec(action_type)
    sr = submit_res or {}
    http_status, eff_code, status_msg = sr.get("http_status"), sr.get("effective_status_code"), sr.get("status_msg") or ""
    xhr_confirmed = bool(submit_res and http_status == 200 and eff_code == 0)
    xhr_explicit_reject = bool(submit_res is not None and ((eff_code is not None and eff_code != 0) or (isinstance(http_status, int) and 400 <= http_status < 500)))
    dom_flipped = bool(state_after.get("state") == "active" and not post_drifted)
    count_inc = count_cmp.get("increased")

    if xhr_explicit_reject:
        tr = cdpmod.translate_douyin_error(eff_code, status_msg=status_msg or (f"HTTP {http_status}" if isinstance(http_status, int) else ""), toast_text=toast_text, action=action_type)
        pause = bool(post_captcha or post_login_expired or sr.get("is_auth_error") or sr.get("is_captcha_error") or tr.get("pause_for_human"))
        return {
            "ok": False, "ledger_status": da.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_FAILED_DEFINITE,
            "xhr_confirmed": False, "dom_flipped": dom_flipped, "dual_verified": False, "count_increased": count_inc,
            "rate_limited": bool(sr.get("is_rate_limit") or tr.get("error_category") == "rate_limited"),
            "pause_for_human": pause,
            "reason": f"{action_type}_rejected:code={eff_code}:{status_msg[:80]}" if (eff_code is not None and eff_code != 0) else f"{action_type}_http_{http_status}",
            "error_code": tr.get("error_code"), "error_category": tr.get("error_category"),
            "human_message": tr.get("human_message", ""), "retryable": bool(tr.get("retryable", False)),
            "toast_text": tr.get("toast_text", toast_text or ""),
        }

    if xhr_confirmed:
        if action_type == "comment_like" and isinstance(request_validation, dict) and request_validation.get("ok") is False:
            return {
                "ok": False, "ledger_status": da.STATUS_FAILED_DEFINITE, "exit_code": EXIT_FAILED_DEFINITE,
                "xhr_confirmed": False, "dom_flipped": dom_flipped, "dual_verified": False, "count_increased": count_inc,
                "rate_limited": False, "pause_for_human": False,
                "reason": str(request_validation.get("reason") or "comment_like_request_param_mismatch"),
                "error_code": None, "error_category": "request_param_mismatch",
                "human_message": "评论点赞请求参数校验异常（疑似取消赞或目标评论不匹配），拒绝记为成功",
                "retryable": False, "toast_text": toast_text or "",
            }
        pause = bool(post_captcha or post_login_expired)
        reason = "dual_verified_xhr_and_dom" if dom_flipped else "xhr_confirmed_dom_unflipped"
        return {
            "ok": not pause, "ledger_status": da.STATUS_CONFIRMED,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_OK,
            "xhr_confirmed": True, "dom_flipped": dom_flipped, "dual_verified": bool(dom_flipped), "count_increased": count_inc,
            "rate_limited": False, "pause_for_human": pause,
            "reason": f"{reason}_but_post_captcha" if pause else reason, "error_code": None,
            "error_category": ("captcha_required" if post_captcha else "auth_required") if pause else None,
            "human_message": ("操作后触发安全验证，请人工处理" if post_captcha else "操作后登录态失效，请重新登录") if pause else "",
            "retryable": False, "toast_text": toast_text or "",
        }

    if post_captcha or post_login_expired:
        hmsg = "触发安全验证，请人工处理" if post_captcha else "登录态失效或需要重新登录"
        if toast_text and (tr := cdpmod.translate_douyin_error(None, "", toast_text=toast_text, action=action_type)).get("human_message"):
            hmsg = tr["human_message"]
        return {
            "ok": False, "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT if dom_flipped else da.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_CAPTCHA_OR_AUTH,
            "xhr_confirmed": False, "dom_flipped": dom_flipped, "dual_verified": False, "count_increased": count_inc,
            "rate_limited": False, "pause_for_human": True,
            "reason": "captcha_after_click" if post_captcha else "login_expired_after_click",
            "error_code": None, "error_category": "captcha_required" if post_captcha else "auth_required",
            "human_message": hmsg, "retryable": False, "toast_text": toast_text or "",
        }

    if submit_res is not None and http_status == 200 and not sr.get("parse_ok") and sr.get("raw_body_len") == 0:
        tr = cdpmod.translate_douyin_error(None, "", toast_text=toast_text, action=action_type) if toast_text else None
        rl = bool(tr and tr.get("error_category") == "rate_limited")
        if not dom_flipped and state_after.get("state") == "inactive":
            pause = bool(tr and tr.get("pause_for_human"))
            lbl = "点赞" if action_type in ("like", "comment_like") else spec["label_zh"]
            return {
                "ok": False, "ledger_status": da.STATUS_FAILED_DEFINITE,
                "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_FAILED_DEFINITE,
                "xhr_confirmed": False, "dom_flipped": False, "dual_verified": False, "count_increased": count_inc,
                "rate_limited": rl, "pause_for_human": pause, "reason": f"{action_type}_rejected_empty_body",
                "error_code": tr.get("error_code") if tr else None, "error_category": "risk_or_empty_response",
                "human_message": (tr.get("human_message") if (tr and tr.get("human_message")) else f"接口返回空响应（疑似触发风控或二次校验），{lbl}未落盘"),
                "retryable": False, "toast_text": (tr.get("toast_text") if tr else "") or (toast_text or ""),
            }
        return {
            "ok": False, "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT, "exit_code": EXIT_UNKNOWN_AUDIT,
            "xhr_confirmed": False, "dom_flipped": dom_flipped, "dual_verified": False, "count_increased": count_inc,
            "rate_limited": rl, "pause_for_human": False, "reason": "empty_200_submit_response_unverified",
            "error_code": tr.get("error_code") if tr else None, "error_category": "risk_or_empty_response",
            "human_message": (tr.get("human_message") if (tr and tr.get("human_message")) else "接口返回空响应（疑似触发风控或二次校验），页面状态尚未确认回滚，请先只读审计"),
            "retryable": False, "toast_text": (tr.get("toast_text") if tr else "") or (toast_text or ""),
        }

    if dom_flipped and submit_res is None and not submit_failures and action_type != "comment_like":
        return {
            "ok": True, "ledger_status": da.STATUS_CONFIRMED, "exit_code": EXIT_OK,
            "xhr_confirmed": False, "dom_flipped": True, "dual_verified": False, "count_increased": count_inc,
            "rate_limited": False, "pause_for_human": False,
            "warning": "xhr_not_captured_verify_recommended", "reason": "dom_flipped_without_xhr",
            "error_code": None, "error_category": None, "human_message": "", "retryable": False, "toast_text": toast_text or "",
        }

    parts = []
    if post_drifted:
        parts.append("url_drifted")
    if submit_failures:
        parts.append("xhr_loading_failed")
    if submit_res is None:
        parts.append("no_submit_xhr")
    elif http_status and http_status != 200:
        parts.append(f"http_{http_status}")
    else:
        parts.append("unparseable_submit_response")
    if not dom_flipped:
        parts.append(f"dom_state_{state_after.get('state', 'unknown')}")
    tr = cdpmod.translate_douyin_error(None, "", toast_text=toast_text, action=action_type) if toast_text else None
    return {
        "ok": False, "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT, "exit_code": EXIT_UNKNOWN_AUDIT,
        "xhr_confirmed": False, "dom_flipped": dom_flipped, "dual_verified": False, "count_increased": count_inc,
        "rate_limited": bool(tr and tr.get("error_category") == "rate_limited"), "pause_for_human": False,
        "reason": "+".join(parts), "error_code": tr.get("error_code") if tr else None,
        "error_category": (tr.get("error_category") if tr else None) or "unknown",
        "human_message": (tr.get("human_message") if (tr and tr.get("human_message")) else "操作结果未知（未捕获明确回执且状态未确认翻转），请先只读审计"),
        "retryable": False, "toast_text": (tr.get("toast_text") if tr else "") or (toast_text or ""),
    }


class ReactNetworkCapture(rt_network.CDPNetworkTap):
    """Domain adapter over unified CDPNetworkTap preserving react capture API."""

    def __init__(self, action_type: str) -> None:
        self.action_type = action_type
        self.spec = get_action_spec(action_type)
        self.submit_re = self.spec["submit_url_re"]
        super().__init__(
            routes={"submit": self.submit_re, "detail": AWEME_DETAIL_URL_RE, "reply_list": COMMENT_REPLY_LIST_URL_RE, "comment_list": COMMENT_LIST_URL_RE},
            submit_routes={"submit"}, record_non_200_routes={"submit"},
            immediate_fetch=True, ignore_non_api_types=True, body_timeout=4.0,
        )
        self.details: List[Dict[str, Any]] = []
        self.comment_lists: List[Dict[str, Any]] = []
        self.reply_lists: List[Dict[str, Any]] = []
        self.submit_requests: List[Dict[str, Any]] = []
        self.submit_responses: List[Dict[str, Any]] = []
        self.submit_failures: List[Dict[str, Any]] = []
        self._synced_submit_req = 0
        self._synced_submit_rec = 0
        self._synced_submit_fail = 0

    def _sync_views(self) -> None:
        for attr, route in (("details", "detail"), ("comment_lists", "comment_list"), ("reply_lists", "reply_list")):
            dst = getattr(self, attr)
            if len(self.payloads[route]) > len(dst):
                dst.extend(self.payloads[route][len(dst):])
        reqs = self.requests["submit"]
        while self._synced_submit_req < len(reqs):
            r = reqs[self._synced_submit_req]
            self._synced_submit_req += 1
            self.submit_requests.append({"request_id": r.get("request_id"), "method": r.get("method", ""), "url": str(r.get("url") or "").split("?")[0], "params": r.get("params") or {}})
        recs = self.records["submit"]
        while self._synced_submit_rec < len(recs):
            rec = recs[self._synced_submit_rec]
            self._synced_submit_rec += 1
            payload = rec.get("payload") if rec.get("payload") is not None else ((rec.get("payloads") or [None])[0])
            parsed = parse_submit_payload(
                self.action_type, payload, int(rec.get("http_status") or 0),
                raw_body_len=int(rec.get("raw_body_len") or 0),
                raw_body_preview=str(rec.get("raw_body_preview") or ""),
                method=str(rec.get("method") or ""),
            )
            parsed["url"] = str(rec.get("url") or "").split("?")[0]
            self.submit_responses.append(parsed)
        fails = self.failures["submit"]
        while self._synced_submit_fail < len(fails):
            fl = fails[self._synced_submit_fail]
            self._synced_submit_fail += 1
            self.submit_failures.append({"request_id": fl.get("request_id"), "error_text": fl.get("error_text") or "", "canceled": bool(fl.get("canceled"))})

    def reset_submit(self) -> None:
        self.reset_route("submit")
        self.submit_requests.clear()
        self.submit_responses.clear()
        self.submit_failures.clear()
        self._synced_submit_req = self._synced_submit_rec = self._synced_submit_fail = 0

    def reset_for_reload(self) -> None:
        for route in ("detail", "comment_list", "reply_list"):
            self.reset_route(route)
        self.details.clear()
        self.comment_lists.clear()
        self.reply_lists.clear()

    def pick_best_submit_response(self) -> Optional[Dict[str, Any]]:
        if not self.submit_responses:
            return None
        for resp in reversed(self.submit_responses):
            hst = resp.get("http_status")
            if resp.get("parse_ok") or (isinstance(hst, int) and 400 <= hst < 500):
                return resp
        return self.submit_responses[-1]

    def _wrap_cdp(self, cdp: Any) -> Any:
        de = getattr(cdp, "drain_events", None)
        if de is not None and type(de).__name__ in ("MagicMock", "Mock", "AsyncMock"):
            class _Shim:
                def __getattr__(self, k: str) -> Any:
                    return getattr(cdp, k)
                def drain_events(self) -> list:
                    ev = list(getattr(cdp, "events", None) or [])
                    cdp.events = []
                    return ev
            return _Shim()
        return cdp

    def drain(self, cdp: dc.CDPClient) -> int:
        cnt = super().drain(self._wrap_cdp(cdp))
        self._sync_views()
        return cnt

    def collect(self, cdp: dc.CDPClient, include_unfinished_submit: bool = False) -> int:
        cnt = super().collect(self._wrap_cdp(cdp), include_unfinished_submit=include_unfinished_submit)
        self._sync_views()
        return cnt

    def get_detail_for_aweme(self, aweme_id: str) -> Optional[Dict[str, Any]]:
        for d in reversed(self.details):
            ad = d.get("aweme_detail") if d.get("status_code") == 0 else None
            if isinstance(ad, dict) and (not aweme_id or str(ad.get("aweme_id") or "") == str(aweme_id)):
                st = ad.get("statistics") or {}
                au = ad.get("author") if isinstance(ad.get("author"), dict) else {}
                raw_uid = str(au.get("uid") or "").strip()
                out = {
                    "aweme_id": str(ad.get("aweme_id") or ""), "aweme_type": ad.get("aweme_type"),
                    "user_digged": ad.get("user_digged"), "collect_stat": ad.get("collect_stat"),
                    "digg_count": st.get("digg_count"), "collect_count": st.get("collect_count"),
                }
                if raw_uid and raw_uid != "0":
                    out["author_uid"] = raw_uid
                if sec := str(au.get("sec_uid") or "").strip():
                    out["author_sec_uid"] = sec
                if nick := str(au.get("nickname") or "").strip():
                    out["author_nickname"] = nick[:60]
                return out
        return None

    def get_comments_for_aweme(self, aweme_id: str) -> List[Dict[str, Any]]:
        out, seen = [], set()
        for pl in self.comment_lists + self.reply_lists:
            if pl.get("status_code") != 0:
                continue
            for c in pl.get("comments") or []:
                if aweme_id and str(c.get("aweme_id") or "") not in ("", str(aweme_id)):
                    continue
                cid = str(c.get("cid") or "").strip()
                if cid and cid in seen:
                    continue
                if cid:
                    seen.add(cid)
                out.append({
                    "cid": cid, "author": ((c.get("user") or {}).get("nickname") or "").strip(),
                    "text": (c.get("text") or "").strip()[:300],
                    "user_digged": c.get("user_digged"), "digg_count": c.get("digg_count"),
                    "reply_id": str(c.get("reply_id") or "").strip(), "source": "xhr",
                })
        return out

    def get_comment_by_cid(self, cid: str, aweme_id: str = "") -> Optional[Dict[str, Any]]:
        target = str(cid or "").strip()
        return next((c for c in reversed(self.get_comments_for_aweme(aweme_id)) if c.get("cid") == target), None) if target else None


def poll_and_classify_react_submit(
    *,
    cdp: Any,
    net: ReactNetworkCapture,
    action_type: str,
    aweme_id: str,
    state_before: Dict[str, Any],
    read_state_fn: Callable[[], Dict[str, Any]],
    request_validation_fn: Optional[Callable[[List[Dict[str, Any]]], Optional[Dict[str, Any]]]] = None,
    wait_sec: float = 5.0,
) -> Dict[str, Any]:
    """Shared post-click submit XHR + DOM state poll & outcome classification for work_react and comment_like."""
    submit_res: Optional[Dict[str, Any]] = None
    toast_text = ""
    state_after: Dict[str, Any] = state_before
    wait_dl = time.time() + float(wait_sec)
    got_confirmed_ts: Optional[float] = None
    got_empty_200_ts: Optional[float] = None

    while time.time() < wait_dl:
        cdp.pump_events(0.25)
        net.collect(cdp, include_unfinished_submit=(time.time() > wait_dl - 1.0))
        if (latest := net.pick_best_submit_response()) is not None:
            submit_res = latest
            eff_code, http_st = submit_res.get("effective_status_code"), submit_res.get("http_status")
            if (eff_code is not None and eff_code != 0) or (isinstance(http_st, int) and 400 <= http_st < 500):
                time.sleep(0.45)
                toast_text = cdpmod.capture_visible_toast(cdp) or toast_text
                break
            if http_st == 200 and eff_code == 0 and got_confirmed_ts is None:
                got_confirmed_ts = time.time()
            elif http_st == 200 and not submit_res.get("parse_ok") and submit_res.get("raw_body_len") == 0 and got_empty_200_ts is None:
                got_empty_200_ts = time.time()

        state_after = read_state_fn()
        if submit_res and submit_res.get("http_status") == 200 and submit_res.get("effective_status_code") == 0 and state_after.get("state") == "active":
            break
        if got_confirmed_ts is not None and (time.time() - got_confirmed_ts >= 1.5):
            break
        if got_empty_200_ts is not None:
            if (state_after.get("state") == "inactive" and (time.time() - got_empty_200_ts >= 0.6)) or (time.time() - got_empty_200_ts >= 1.8):
                toast_text = cdpmod.capture_visible_toast(cdp) or toast_text
                break

    net.collect(cdp, include_unfinished_submit=True)
    if (best_final := net.pick_best_submit_response()) is not None:
        submit_res = best_final
    if not toast_text and (not submit_res or submit_res.get("effective_status_code") != 0):
        toast_text = cdpmod.capture_visible_toast(cdp)
    state_after = read_state_fn()
    count_cmp = compare_counts(state_before.get("count"), state_after.get("count"))

    post_safety = dc.check_safety(cdp)
    post_url = post_safety["url"] or str(cdp.eval_js("location.href") or "")
    post_drifted = dc.extract_aweme_id(post_url) != aweme_id
    req_val = request_validation_fn(net.submit_requests) if request_validation_fn is not None else None
    outcome = classify_react_outcome(
        action_type=action_type,
        submit_res=submit_res,
        submit_failures=net.submit_failures,
        state_after=state_after,
        count_cmp=count_cmp,
        post_captcha=bool(post_safety.get("captcha_detected")),
        post_login_expired=bool(post_safety.get("login_expired")),
        post_drifted=post_drifted,
        toast_text=toast_text,
        request_validation=req_val,
    )
    return {
        "outcome": outcome,
        "submit_res": submit_res,
        "state_after": state_after,
        "count_cmp": count_cmp,
        "post_safety": post_safety,
        "post_url": post_url,
        "post_drifted": post_drifted,
        "req_validation": req_val,
    }


__all__ = [
    "da", "cdpmod", "dc", "STATE_DB", "SEND_ENV_FILE", "LOCK_WRAPPER", "DEFAULT_LOCKFILE",
    "EXIT_OK", "EXIT_RUNTIME_ERR", "EXIT_INVALID_ARG", "EXIT_CAPTCHA_OR_AUTH",
    "EXIT_FAILED_DEFINITE", "EXIT_BLOCKED_GATE", "EXIT_UNKNOWN_AUDIT", "HEADER_SAFE_TOP",
    "BUTTON_MIN_SIZE", "DEFAULT_REACT_TIMEOUT", "DEFAULT_COMMENT_LIKE_TIMEOUT",
    "DEFAULT_HEARTBEAT_INTERVAL", "DIGG_SUBMIT_URL_RE", "COLLECT_SUBMIT_URL_RE",
    "COMMENT_DIGG_SUBMIT_URL_RE", "COMMENT_LIST_URL_RE", "COMMENT_REPLY_LIST_URL_RE",
    "AWEME_DETAIL_URL_RE", "RATE_LIMIT_MSG_RE", "AUTH_ERROR_CODES", "RATE_LIMIT_ERROR_CODES",
    "RGB_RE", "ACTION_SPECS", "_default_dryrun_shot_path", "parse_rgb", "is_white_inactive_rgb",
    "is_like_active_rgb", "is_favorite_active_rgb", "resolve_react_ledger_key", "get_action_spec",
    "_already_under_lock", "_maybe_reexec_with_lock", "is_comment_like_inactive_rgb",
    "classify_comment_like_color", "classify_svg_color", "parse_count_text", "compare_counts",
    "extract_submit_request_params", "validate_comment_like_submit_request",
    "classify_comment_like_persistence", "parse_submit_payload", "classify_react_outcome",
    "ReactNetworkCapture", "poll_and_classify_react_submit",
]
