#!/usr/bin/env python3
"""
douyin_bot.features.comment.helpers — Domain comment helpers, universal composer
readiness predicates, restriction/outcome classifiers, and CommentNetworkCapture.
Shared target/geometry/JS/ledger/lock helpers are re-exported from `douyin_bot.runtime`.
"""
from __future__ import annotations

import re
import time
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union
import urllib.parse

from douyin_bot.adapters.douyin import endpoints as ep
from douyin_bot.adapters.douyin import errors as dy_errors
from douyin_bot.runtime import cdp as cdp_mod
from douyin_bot.runtime import config, guards, interact, ledger, lock, safety
from douyin_bot.runtime.io_contract import (
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_RUNTIME_ERR,
    EXIT_UNKNOWN_AUDIT,
    TaskBudget,
)
from douyin_bot.runtime.network import CDPNetworkTap

CDP_HTTP = config.CDP_HTTP
WORK_PARK_URL = config.WORK_PARK_URL
LOCK_WRAPPER = config.LOCK_WRAPPER
DEFAULT_LOCKFILE = config.DEFAULT_LOCKFILE
STATE_DB = config.STATE_DB
SEND_ENV_FILE = config.SEND_ENV_FILE
DEFAULT_DRYRUN_SHOT = str(config.TMP_DIR / "douyin-comment-dryrun.jpg")

DEFAULT_COMMENT_TIMEOUT = 45.0
DEFAULT_HEARTBEAT_INTERVAL = 5.0
MAX_COMMENT_CHARS = 500
INPUT_MIN_WIDTH = 120.0
INPUT_MIN_HEIGHT = 24.0
INPUT_MAX_HEIGHT = 200.0
HEADER_SAFE_TOP = 72.0

PUBLISH_URL_RE = ep.COMMENT_PUBLISH_RE
COMMENT_LIST_URL_RE = ep.COMMENT_LIST_RE
COMMENT_REPLY_LIST_URL_RE = ep.COMMENT_LIST_REPLY_RE
AWEME_DETAIL_URL_RE = ep.AWEME_DETAIL_RE
COMMENT_RESTRICTED_DOM_RE = dy_errors.COMMENT_RESTRICTED_DOM_RE
SENSITIVE_PATTERNS = guards.SENSITIVE_PATTERNS
CAPTCHA_MSG_RE = re.compile(r"验证|安全校验|滑块|风控|频繁操作请验证")

is_chat_url = cdp_mod.is_chat_url
extract_aweme_id = cdp_mod.extract_aweme_id
_get_ancestor_pids = lock.get_ancestor_pids
_is_transient_nav_error = cdp_mod.is_transient_nav_error
parse_target = interact.parse_work_target
normalize_comment_text = interact.normalize_whitespace_text
needs_scroll_into_view = interact.needs_scroll_into_view
evaluate_ledger_precheck = guards.evaluate_ledger_precheck_compat

UNIVERSAL_EDITOR_ENGINES = frozenset({
    "slate", "slate_editor_kit", "lexical", "aria_textbox", "contenteditable", "textarea",
})


def _already_under_lock(lockfile: Optional[str] = None, ancestor_pids: Optional[set] = None) -> bool:
    lf = lockfile or config._read_env("DOUYIN_BOT_LOCKFILE", legacy="SEESTARS_LOCKFILE", default=DEFAULT_LOCKFILE)
    return lock.is_already_under_lock(lockfile=lf, env_flag="DOUYIN_COMMENT_LOCKED", ancestor_pids=ancestor_pids)


def _maybe_reexec_with_lock(lock_wait: float, lock_timeout: float, owner: str = "comment") -> None:
    lf = config._read_env("DOUYIN_BOT_LOCKFILE", legacy="SEESTARS_LOCKFILE", default=DEFAULT_LOCKFILE)
    lock.ensure_locked(
        owner=owner, lock_wait=lock_wait, lock_timeout=lock_timeout,
        env_flag="DOUYIN_COMMENT_LOCKED", lockfile=lf, lock_wrapper=LOCK_WRAPPER,
    )


def call_js_fn(cdp: Any, fn_decl: str, args: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Any:
    return interact.call_js_fn(cdp, fn_decl, args=args, timeout=timeout, strict=True)


class ActionBudget(TaskBudget):
    """Compatibility alias over runtime TaskBudget (returns inf for remaining() when timeout_s=0)."""

    def __init__(
        self,
        timeout_s: float = DEFAULT_COMMENT_TIMEOUT,
        heartbeat_s: float = DEFAULT_HEARTBEAT_INTERVAL,
        cleanup_buffer_s: float = 2.0,
    ) -> None:
        super().__init__(
            timeout_s=timeout_s, heartbeat_s=heartbeat_s, cleanup_buffer_s=cleanup_buffer_s,
            clock=time.monotonic, unlimited_remaining_is_none=False,
        )


def validate_comment_text(text: str, send_env_file: Optional[Union[Path, str]] = None) -> Tuple[bool, Optional[str]]:
    if text is None or not normalize_comment_text(text):
        return False, "empty_comment_text"
    if len(text) > MAX_COMMENT_CHARS:
        return False, f"comment_text_too_long:{len(text)}>{MAX_COMMENT_CHARS}"
    hit = guards.check_sensitive_text(text, send_env_file=send_env_file or SEND_ENV_FILE)
    return (False, hit) if hit else (True, None)


def select_comment_input_candidate(
    candidates: List[Dict[str, Any]],
    expected_aweme_id: Optional[str] = None,
    viewport: Optional[Dict[str, float]] = None,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Semantic-priority + geometry-filtered selector for Douyin .comment-input-inner-container."""
    vp = viewport or {"width": 1280.0, "height": 720.0}
    vw, vh = float(vp.get("width", 1280.0)), float(vp.get("height", 720.0))
    accepted: List[Tuple[Tuple[int, int, float, float], Dict[str, Any]]] = []
    rejected: List[Dict[str, Any]] = []

    for c in candidates:
        rect = c.get("rect") or {}
        w, h = float(rect.get("width") or 0.0), float(rect.get("height") or 0.0)
        x, y = float(rect.get("x") or 0.0), float(rect.get("y") or 0.0)
        top, bottom = float(rect.get("top", y)), float(rect.get("bottom", y + h))
        left, right = float(rect.get("left", x)), float(rect.get("right", x + w))
        display = (c.get("display") or "").lower()
        visibility = (c.get("visibility") or "").lower()
        pointer_events = (c.get("pointer_events") or "").lower()
        try:
            opacity = float(c.get("opacity", 1.0))
        except Exception:
            opacity = 1.0

        reasons: List[str] = []
        if display == "none":
            reasons.append("display_none")
        if visibility in ("hidden", "collapse"):
            reasons.append(f"visibility_{visibility}")
        if opacity <= 0.0:
            reasons.append("opacity_zero")
        if pointer_events == "none":
            reasons.append("pointer_events_none")
        if w < INPUT_MIN_WIDTH:
            reasons.append(f"width_lt_{int(INPUT_MIN_WIDTH)}:{round(w, 1)}")
        if h < INPUT_MIN_HEIGHT or h > INPUT_MAX_HEIGHT:
            reasons.append(f"height_out_of_range_{int(INPUT_MIN_HEIGHT)}_{int(INPUT_MAX_HEIGHT)}:{round(h, 1)}")
        feed_vid = str(c.get("feed_active_vid") or "").strip()
        if expected_aweme_id and feed_vid and feed_vid != str(expected_aweme_id):
            reasons.append(f"vid_mismatch:{feed_vid}!={expected_aweme_id}")
        if reasons:
            rejected.append({"idx": c.get("idx"), "rect": [round(x, 1), round(y, 1), round(w, 1), round(h, 1)], "reasons": reasons})
            continue

        if c.get("in_feed_active_merge"):
            tier, tier_label = 1, "feed-active-video>#merge-all-comment-container"
        elif c.get("in_merge_all"):
            tier, tier_label = 2, "#merge-all-comment-container"
        elif c.get("in_comment_input_id"):
            tier, tier_label = 3, "#comment-input-container"
        elif c.get("in_comment_input_cls"):
            tier, tier_label = 4, ".comment-input-container"
        else:
            tier, tier_label = 5, ".comment-input-inner-container(fallback)"

        in_vp = top >= HEADER_SAFE_TOP and bottom <= vh - 16.0 and left >= 0.0 and right <= vw
        enriched = {**c, "tier": tier, "tier_label": tier_label, "in_viewport": in_vp}
        accepted.append(((tier, 0 if in_vp else 1, abs((y + h / 2.0) - vh / 2.0), -w), enriched))

    if not accepted:
        return None, rejected
    accepted.sort(key=lambda item: item[0])
    return accepted[0][1], rejected


def compute_safe_click_point(rect: Dict[str, float], right_ct_rect: Optional[Dict[str, float]] = None) -> Dict[str, float]:
    """Click left text area of .comment-input-inner-container, avoiding .commentInput-right-ct."""
    x, y = float(rect.get("x", rect.get("left", 0.0))), float(rect.get("y", rect.get("top", 0.0)))
    w, h = float(rect.get("width", 0.0)), float(rect.get("height", 0.0))
    click_x = x + min(80.0, max(20.0, w * 0.30))
    if right_ct_rect:
        rw = float(right_ct_rect.get("width") or 0.0)
        rleft = float(right_ct_rect.get("left", right_ct_rect.get("x", 0.0)) or 0.0)
        if rw > 0.0 and rleft > x + 24.0:
            click_x = max(x + 16.0, min(click_x, rleft - 16.0))
    click_x = max(x + 12.0, min(click_x, x + max(12.0, w - 12.0)))
    return {"x": round(click_x, 1), "y": round(y + h / 2.0, 1), "offset_x": round(click_x - x, 1)}


def check_three_signals(state: Optional[Dict[str, Any]]) -> bool:
    """Universal rich-text composer readiness predicate (Slate / editor-kit / Lexical / ARIA / Draft.js)."""
    if not state:
        return False
    mounted = bool(state.get("draft_mounted") or state.get("editor_mounted") or state.get("mounted"))
    focused = bool(state.get("active_focused") or state.get("focused"))
    if not (mounted and focused):
        return False
    if state.get("focus_class") or state.get("reply_banner") or state.get("in_modal"):
        return True
    return str(state.get("editor_engine") or state.get("engine") or "").strip().lower() in UNIVERSAL_EDITOR_ENGINES


def verify_draft_text(draft_text: str, expected_text: str) -> Dict[str, Any]:
    exp_norm, act_norm = normalize_comment_text(expected_text), normalize_comment_text(draft_text)
    if not exp_norm:
        return {"matched": False, "exact": False, "expected_chars": 0, "actual_chars": len(act_norm), "draft_text": act_norm[:200]}
    exact = act_norm == exp_norm
    matched = exact or bool(
        act_norm and (
            (exp_norm in act_norm and len(act_norm) <= len(exp_norm) + 8)
            or (len(exp_norm) >= 12 and exp_norm[:12] in act_norm and len(act_norm) >= int(len(exp_norm) * 0.85))
        )
    )
    return {"matched": matched, "exact": exact, "expected_chars": len(exp_norm), "actual_chars": len(act_norm), "draft_text": act_norm[:200]}


def _comment_text_matches(comment_text: str, target_text: str) -> bool:
    c_norm, t_norm = normalize_comment_text(comment_text), normalize_comment_text(target_text)
    if not c_norm or not t_norm:
        return False
    return (
        c_norm == t_norm
        or (len(t_norm) >= 10 and t_norm[:16] in c_norm)
        or (len(c_norm) >= 10 and c_norm[:16] in t_norm)
        or c_norm.startswith(t_norm + " ")
        or t_norm.startswith(c_norm + " ")
    )


def _merge_xhr_and_dom_comments(xhr_comments: List[Dict[str, Any]], dom_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    merged: List[Dict[str, Any]] = list(xhr_comments)
    for d in dom_items:
        d_author = normalize_comment_text(d.get("author") or "").lower()
        d_text = normalize_comment_text(d.get("text") or "")
        if not any(
            d_author and (xa := normalize_comment_text(x.get("author") or "").lower())
            and (d_author == xa or d_author in xa or xa in d_author)
            and _comment_text_matches(normalize_comment_text(x.get("text") or ""), d_text)
            for x in merged
        ):
            merged.append(d)
    return merged


def _strip_trailing_decorative(text: str) -> str:
    """Strip trailing decorative symbols, emojis, punctuation & whitespace; keep letters/CJK/digits/underscores."""
    s = normalize_comment_text(text)
    i = len(s)
    while i > 0:
        ch = s[i - 1]
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "N") or ch == "_":
            break
        i -= 1
    return s[:i].strip()


def _extract_comment_user_ids(comment: Dict[str, Any]) -> Tuple[str, str]:
    user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
    raw_uid = comment.get("author_uid") or comment.get("uid") or user.get("uid") or ""
    uid = str(raw_uid).strip()
    if uid == "0":
        uid = ""
    raw_sec_uid = (
        comment.get("author_sec_uid")
        or comment.get("sec_uid")
        or comment.get("secUid")
        or user.get("sec_uid")
        or user.get("secUid")
        or ""
    )
    sec_uid = str(raw_sec_uid).strip()
    return uid, sec_uid


def _author_nickname_matches(comment_author: str, expected_author: str) -> bool:
    a_norm = normalize_comment_text(expected_author).lower()
    c_norm = normalize_comment_text(comment_author).lower()
    if not a_norm or not c_norm:
        return False
    if c_norm == a_norm:
        return True
    c_base = _strip_trailing_decorative(c_norm)
    if c_base and c_base == a_norm:
        return True
    a_base = _strip_trailing_decorative(a_norm)
    if a_base and c_norm == a_base:
        return True
    return False


def _author_matches_comment(
    comment: Dict[str, Any],
    *,
    author_substr: str = "",
    author_uid: str = "",
    author_sec_uid: str = "",
) -> bool:
    want_uid = str(author_uid or "").strip()
    if want_uid == "0":
        want_uid = ""
    want_sec_uid = str(author_sec_uid or "").strip()
    c_uid, c_sec_uid = _extract_comment_user_ids(comment)
    if want_uid and c_uid:
        return c_uid == want_uid
    if want_sec_uid and c_sec_uid:
        return c_sec_uid == want_sec_uid
    return _author_nickname_matches(str(comment.get("author") or ""), author_substr)


def check_duplicate_comments(
    comments: List[Dict[str, Any]],
    author_substr: str,
    target_text: str,
    mode: str = "same-text",
    author_uid: str = "",
    author_sec_uid: str = "",
) -> Dict[str, Any]:
    if mode not in ("any", "same-text", "off"):
        raise ValueError(f"invalid_dedupe_mode:{mode}")
    author_norm = normalize_comment_text(author_substr)
    want_uid = str(author_uid or "").strip()
    if want_uid == "0":
        want_uid = ""
    want_sec_uid = str(author_sec_uid or "").strip()
    has_identity = bool(author_norm or want_uid or want_sec_uid)

    if mode == "off":
        enabled, skipped_reason, warning = False, "mode_off", None
    elif not has_identity:
        enabled, skipped_reason, warning = False, "empty_author", "dedupe_disabled_empty_author"
    else:
        enabled, skipped_reason, warning = True, None, None

    author_matches: List[Dict[str, Any]] = []
    same_text_matches: List[Dict[str, Any]] = []
    if has_identity:
        for c in comments:
            if not _author_matches_comment(
                c,
                author_substr=author_norm,
                author_uid=want_uid,
                author_sec_uid=want_sec_uid,
            ):
                continue
            author_matches.append(c)
            c_raw = normalize_comment_text(str(c.get("raw_text") or ""))
            if _comment_text_matches(str(c.get("text") or ""), target_text) or (c_raw and _comment_text_matches(c_raw, target_text)):
                same_text_matches.append(c)

    matched = (
        author_matches[0]
        if (enabled and mode == "any" and author_matches)
        else (same_text_matches[0] if (enabled and mode == "same-text" and same_text_matches) else None)
    )
    out: Dict[str, Any] = {
        "mode": mode,
        "author": author_substr,
        "enabled": enabled,
        "skipped_reason": skipped_reason,
        "warning": warning,
        "author_matches_count": len(author_matches),
        "same_text_matches_count": len(same_text_matches),
        "duplicate": matched is not None,
        "matched_comment": {
            "cid": str(matched.get("cid") or ""),
            "author": str(matched.get("author") or ""),
            "text": str(matched.get("text") or "")[:120],
            "source": str(matched.get("source") or ""),
        } if matched else None,
    }
    if want_uid:
        out["author_uid"] = want_uid
    if want_sec_uid:
        out["author_sec_uid"] = want_sec_uid
    return out


def resolve_comment_ledger_key(aweme_id: str, reply_to: str = "", target_cid: str = "") -> Tuple[str, str]:
    rt, cid = (reply_to or "").strip(), (target_cid or "").strip()
    if not rt and not cid:
        return aweme_id, "comment"
    if not cid and re.fullmatch(r"\d{15,22}", rt):
        cid = rt
    scope = cid if cid else f"q:{normalize_comment_text(rt)[:48]}"
    return f"{aweme_id}:{scope}", "comment_reply"


def select_reply_target_comment(comments: List[Dict[str, Any]], query: str) -> Optional[Dict[str, Any]]:
    q = (query or "").strip()
    if not q or not comments:
        return None
    if re.fullmatch(r"\d{15,22}", q):
        return next((c for c in comments if str(c.get("cid") or "").strip() == q), None)
    if ":" in q or "：" in q:
        sep = "：" if "：" in q else ":"
        ap, tp = (normalize_comment_text(part).lower() for part in q.split(sep, 1))
        if ap and tp:
            for c in comments:
                ca = normalize_comment_text(str(c.get("author") or "")).lower()
                ct = normalize_comment_text(str(c.get("text") or "")).lower()
                cr = normalize_comment_text(str(c.get("raw_text") or "")).lower()
                if ap in ca and (tp in ct or (cr and tp in cr)):
                    return c
    ql = normalize_comment_text(q).lower()
    if not ql:
        return None
    for pred in (
        lambda c: (ca := normalize_comment_text(str(c.get("author") or "")).lower()) and ca == ql,
        lambda c: (ca := normalize_comment_text(str(c.get("author") or "")).lower()) and ql in ca,
        lambda c: (ql in normalize_comment_text(str(c.get("text") or "")).lower()) or (ql in normalize_comment_text(str(c.get("raw_text") or "")).lower()),
    ):
        hit = next((c for c in comments if pred(c)), None)
        if hit is not None:
            return hit
    return None


def evaluate_comment_restriction(detail_info: Optional[Dict[str, Any]], dom_restriction: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    xhr_restricted, xhr_reason, xhr_msg, xhr_detail = False, "", "", ""
    if isinstance(detail_info, dict):
        allow_comment = detail_info.get("allow_comment")
        aweme_ctrl = detail_info.get("aweme_control") if isinstance(detail_info.get("aweme_control"), dict) else {}
        cpi = detail_info.get("comment_permission_info") if isinstance(detail_info.get("comment_permission_info"), dict) else {}
        toast_guide = str(cpi.get("toast_guide") or "").strip()
        if allow_comment is False or allow_comment == 0:
            xhr_restricted, xhr_reason = True, "aweme_detail_allow_comment_false"
            xhr_msg, xhr_detail = "作者已关闭评论（该作品不允许评论）", f"allow_comment={allow_comment}"
        elif aweme_ctrl.get("can_comment") is False:
            xhr_restricted, xhr_reason = True, "aweme_control_can_comment_false"
            xhr_msg, xhr_detail = toast_guide or "作者限制评论（仅好友/部分用户可评或该作品已限制评论）", "aweme_control.can_comment=False"
        elif aweme_ctrl.get("can_show_comment") is False:
            xhr_restricted, xhr_reason = True, "aweme_control_can_show_comment_false"
            xhr_msg, xhr_detail = toast_guide or "作者已关闭评论（该作品评论区不可见）", "aweme_control.can_show_comment=False"
        elif cpi.get("can_comment") is False:
            xhr_restricted, xhr_reason = True, "comment_permission_info_can_comment_false"
            xhr_msg = toast_guide or "作者限制评论（仅好友/部分用户可评或该作品已限制评论）"
            xhr_detail = f"comment_permission_info.can_comment=False,status={cpi.get('comment_permission_status')}"
        elif toast_guide and COMMENT_RESTRICTED_DOM_RE.search(toast_guide):
            xhr_restricted, xhr_reason, xhr_msg, xhr_detail = True, "comment_permission_info_toast_guide", toast_guide, f"toast_guide={toast_guide}"

    dom_restricted, dom_reason, dom_msg, dom_detail = False, "", "", ""
    if isinstance(dom_restriction, dict):
        matched_phrase = str(dom_restriction.get("matched_text") or "").strip()
        disabled_text = str(dom_restriction.get("disabled_text") or "").strip()
        if not matched_phrase:
            for candidate_txt in (disabled_text, str(dom_restriction.get("panel_notice") or "")):
                if m := COMMENT_RESTRICTED_DOM_RE.search(candidate_txt):
                    matched_phrase = m.group(0)
                    break
        if matched_phrase:
            dom_restricted, dom_reason = True, "dom_comment_restricted_text"
            dom_msg, dom_detail = f"作者限制评论（页面提示：{matched_phrase}）", matched_phrase
        elif dom_restriction.get("input_disabled"):
            dom_restricted, dom_reason = True, "dom_comment_input_disabled"
            dom_msg = f"作者限制评论（输入框已禁用{('：' + disabled_text) if disabled_text else ''}）"
            dom_detail = disabled_text or "input_disabled=True"

    if xhr_restricted or dom_restricted:
        return {
            "restricted": True,
            "reason": xhr_reason or dom_reason,
            "source": "both" if (xhr_restricted and dom_restricted) else ("aweme_detail" if xhr_restricted else "dom"),
            "error_code": None,
            "error_category": "permission_denied",
            "human_message": dom_msg if (dom_restricted and not xhr_restricted) else (xhr_msg or dom_msg),
            "retryable": False,
            "detail": "; ".join(p for p in (xhr_detail, dom_detail) if p),
        }
    return {"restricted": False, "reason": "", "source": "", "error_code": None, "error_category": None, "human_message": "", "retryable": False, "detail": ""}


def extract_new_dom_comment_cid(
    dom_items: List[Dict[str, Any]],
    target_text: str,
    before_cids: Optional[Set[str]] = None,
    *,
    author_hint: str = "",
    parent_cid: str = "",
) -> Tuple[str, str]:
    """
    Extract (dom_cid, dom_reply_id) from any newly appeared Fiber-backed DOM comment item
    matching `target_text` (whose `cid` was not in `before_cids`), preferring author-matched items.
    """
    seen_before = before_cids or set()
    author_key = normalize_comment_text(author_hint).lower()
    want_parent = str(parent_cid or "").strip()
    author_hits: List[Tuple[str, str]] = []
    text_hits: List[Tuple[str, str]] = []

    for item in dom_items or []:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("cid") or "").strip()
        if not cid or cid == "0" or cid in seen_before:
            continue
        if want_parent:
            if item.get("is_nested") is False:
                continue
            item_rid = str(item.get("reply_id") or "").strip()
            if item_rid and item_rid != "0" and item_rid != want_parent:
                continue
        txt_ok = _comment_text_matches(str(item.get("text") or ""), target_text) or bool(
            item.get("raw_text") and _comment_text_matches(str(item.get("raw_text") or ""), target_text)
        )
        if not txt_ok:
            continue
        raw_rid = str(item.get("reply_id") or "").strip()
        resolved_rid = "" if raw_rid == "0" else (raw_rid or want_parent)
        ia = normalize_comment_text(str(item.get("author") or "")).lower()
        if author_key and ia and (author_key in ia or ia in author_key):
            author_hits.append((cid, resolved_rid))
        text_hits.append((cid, resolved_rid))

    if author_hits:
        return author_hits[0]
    if text_hits:
        return text_hits[0]
    return "", ""


def parse_publish_payload(
    payload: Any,
    http_status: int,
    *,
    body_fetch_error: Optional[str] = None,
    body_evicted: bool = False,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        return {
            "http_status": http_status, "status_code": None, "status_msg": "", "cid": "", "aweme_id": "",
            "reply_id": "", "reply_to_reply_id": "", "is_captcha_error": False, "is_rate_limit": False,
            "parse_ok": False, "body_fetch_error": body_fetch_error, "body_evicted": bool(body_evicted),
        }
    status_code = payload.get("status_code")
    if status_code is not None:
        try:
            status_code = int(status_code)
        except Exception:
            pass
    status_msg = str(payload.get("status_msg") or payload.get("message") or "").strip()
    cobj = payload.get("comment") if isinstance(payload.get("comment"), dict) else {}
    cid = str(cobj.get("cid") or payload.get("cid") or "").strip()
    aweme_id = str(cobj.get("aweme_id") or payload.get("aweme_id") or "").strip()
    reply_id = str(cobj.get("reply_id") or payload.get("reply_id") or "").strip()
    r2r = str(cobj.get("reply_to_reply_id") or payload.get("reply_to_reply_id") or "").strip()
    return {
        "http_status": http_status, "status_code": status_code, "status_msg": status_msg[:160],
        "cid": cid, "aweme_id": aweme_id,
        "reply_id": "" if reply_id == "0" else reply_id,
        "reply_to_reply_id": "" if r2r == "0" else r2r,
        "is_captcha_error": bool(status_code not in (None, 0) and CAPTCHA_MSG_RE.search(status_msg)),
        "is_rate_limit": bool(status_code in safety.RATE_LIMIT_ERROR_CODES or (status_code not in (None, 0) and safety.RATE_LIMIT_MSG_RE.search(status_msg))),
        "parse_ok": True,
        "body_fetch_error": body_fetch_error,
        "body_evicted": bool(body_evicted),
    }


def classify_publish_outcome(
    publish_res: Optional[Dict[str, Any]],
    dom_matched: bool,
    post_captcha: bool = False,
    post_login_expired: bool = False,
    post_drifted: bool = False,
    toast_text: str = "",
    action: str = "comment",
    *,
    dom_cid: str = "",
    dom_reply_id: str = "",
    insert_ids_verified: bool = False,
) -> Dict[str, Any]:
    pr = publish_res or {}
    http_status, status_code, status_msg = pr.get("http_status"), pr.get("status_code"), pr.get("status_msg") or ""
    cid = str(pr.get("cid") or "").strip()
    reply_id = str(pr.get("reply_id") or "").strip()
    clean_dom_cid = str(dom_cid or "").strip()
    clean_dom_rid = str(dom_reply_id or "").strip()
    resolved_cid = cid or clean_dom_cid
    resolved_reply_id = reply_id or clean_dom_rid

    xhr_status_ok = bool(publish_res and http_status == 200 and status_code == 0)
    xhr_explicit_reject = bool(publish_res is not None and ((status_code not in (None, 0)) or (isinstance(http_status, int) and 400 <= http_status < 500)))
    xhr_confirmed = bool(xhr_status_ok and (resolved_cid or dom_matched))
    dom_confirmed = bool(dom_matched and not post_drifted)
    insert_confirmed = bool(insert_ids_verified and resolved_cid and not post_drifted)
    dom_fiber_confirmed = bool(
        dom_confirmed
        and resolved_cid
        and (publish_res is None or (http_status == 200 and not pr.get("parse_ok")))
    )
    dual_verified = bool(
        (xhr_confirmed and (dom_confirmed or insert_confirmed))
        or (dom_confirmed and insert_confirmed)
    )

    if xhr_explicit_reject:
        tr = safety.translate_douyin_error(status_code, status_msg=status_msg or (f"HTTP {http_status}" if isinstance(http_status, int) else ""), toast_text=toast_text, action=action)
        pause = bool(post_captcha or post_login_expired or pr.get("is_captcha_error") or tr.get("pause_for_human"))
        return {
            "ok": False, "ledger_status": ledger.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_FAILED_DEFINITE,
            "cid": None, "reply_id": None,
            "dom_cid": clean_dom_cid or None, "insert_ids_verified": False,
            "xhr_confirmed": False, "dom_confirmed": dom_confirmed, "dual_verified": False,
            "rate_limited": bool(pr.get("is_rate_limit") or tr.get("error_category") == "rate_limited"),
            "pause_for_human": pause,
            "reason": f"publish_rejected:code={status_code}:{status_msg[:80]}" if status_code not in (None, 0) else f"publish_http_{http_status}",
            "error_code": tr.get("error_code"), "error_category": tr.get("error_category"),
            "human_message": tr.get("human_message", ""), "retryable": bool(tr.get("retryable", False)),
            "toast_text": tr.get("toast_text", toast_text or ""),
        }

    if xhr_confirmed or insert_confirmed or dom_fiber_confirmed or (dom_confirmed and publish_res is None):
        pause = bool(post_captcha or post_login_expired)
        if xhr_confirmed and dom_confirmed:
            reason = "dual_verified_xhr_dom_and_insert_ids" if insert_confirmed else "dual_verified_xhr_and_dom"
        elif xhr_confirmed and insert_confirmed:
            reason = "dual_verified_xhr_and_insert_ids"
        elif dom_confirmed and insert_confirmed:
            reason = "dual_verified_dom_fiber_and_insert_ids"
        elif xhr_confirmed:
            reason = "xhr_confirmed_with_cid"
        elif insert_confirmed:
            reason = "confirmed_by_insert_ids"
        elif dom_fiber_confirmed and publish_res is not None:
            reason = "dom_fiber_confirmed_evicted_xhr" if pr.get("body_evicted") else "dom_fiber_confirmed_unparsed_xhr"
        else:
            reason = "dom_confirmed_with_fiber_cid" if resolved_cid else "dom_confirmed_without_xhr"
        return {
            "ok": not pause, "ledger_status": ledger.STATUS_CONFIRMED,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_OK,
            "cid": resolved_cid or None, "reply_id": resolved_reply_id or None,
            "dom_cid": clean_dom_cid or None, "insert_ids_verified": bool(insert_confirmed),
            "xhr_confirmed": xhr_confirmed, "dom_confirmed": dom_confirmed, "dual_verified": dual_verified,
            "rate_limited": False, "pause_for_human": pause,
            "reason": f"{reason}_but_post_captcha" if pause else reason,
            "error_code": None,
            "error_category": ("captcha_required" if post_captcha else "auth_required") if pause else None,
            "human_message": ("提交后触发安全验证，请人工处理" if post_captcha else "提交后登录态失效，请重新登录") if pause else "",
            "retryable": False, "toast_text": toast_text or "",
        }

    if post_captcha or post_login_expired:
        hmsg = "触发安全验证，请人工处理" if post_captcha else "登录态失效或需要重新登录"
        if toast_text and (tr := safety.translate_douyin_error(None, "", toast_text=toast_text, action=action)).get("human_message"):
            hmsg = tr["human_message"]
        return {
            "ok": False, "ledger_status": ledger.STATUS_FAILED_DEFINITE, "exit_code": EXIT_CAPTCHA_OR_AUTH,
            "cid": None, "reply_id": None,
            "dom_cid": clean_dom_cid or None, "insert_ids_verified": False,
            "xhr_confirmed": False, "dom_confirmed": False, "dual_verified": False,
            "rate_limited": False, "pause_for_human": True,
            "reason": "captcha_after_submit" if post_captcha else "login_expired_after_submit",
            "error_code": None, "error_category": "captcha_required" if post_captcha else "auth_required",
            "human_message": hmsg, "retryable": False, "toast_text": toast_text or "",
        }

    parts = []
    if post_drifted:
        parts.append("url_drifted")
    if publish_res is None:
        parts.append("no_publish_xhr")
    elif http_status and http_status != 200:
        parts.append(f"http_{http_status}")
    elif status_code == 0 and not resolved_cid:
        parts.append("status_0_missing_cid_and_dom")
    elif pr.get("body_evicted"):
        parts.append("evicted_publish_body")
    else:
        parts.append("unparseable_publish_response")
    if not dom_confirmed:
        parts.append("dom_not_matched")
    elif not resolved_cid:
        parts.append("dom_missing_cid")
    tr = safety.translate_douyin_error(None, "", toast_text=toast_text, action=action) if toast_text else None
    return {
        "ok": False, "ledger_status": ledger.STATUS_UNKNOWN_NEED_AUDIT, "exit_code": EXIT_UNKNOWN_AUDIT,
        "cid": None, "reply_id": None,
        "dom_cid": clean_dom_cid or None, "insert_ids_verified": False,
        "xhr_confirmed": False, "dom_confirmed": dom_confirmed, "dual_verified": False,
        "rate_limited": bool(tr and tr.get("error_category") == "rate_limited"), "pause_for_human": False,
        "reason": "+".join(parts), "error_code": tr.get("error_code") if tr else None,
        "error_category": (tr.get("error_category") if tr else None) or "unknown",
        "human_message": (tr.get("human_message") if (tr and tr.get("human_message")) else "提交结果未知（未捕获明确回执且评论区未回读到新评论），请先只读审计"),
        "retryable": False, "toast_text": (tr.get("toast_text") if tr else "") or (toast_text or ""),
    }


class CommentNetworkCapture:
    """Passive XHR capture backed by unified CDPNetworkTap."""

    def __init__(self) -> None:
        self.tap = CDPNetworkTap(
            routes={"publish": PUBLISH_URL_RE, "reply_list": COMMENT_REPLY_LIST_URL_RE, "comment_list": COMMENT_LIST_URL_RE, "detail": AWEME_DETAIL_URL_RE},
            submit_routes=("publish",),
            immediate_fetch=True,
        )
        self.comment_lists: List[Dict[str, Any]] = self.tap.payloads["comment_list"]
        self.reply_lists: List[Dict[str, Any]] = self.tap.payloads["reply_list"]
        self.details: List[Dict[str, Any]] = self.tap.payloads["detail"]
        self.publish_requests: List[Dict[str, Any]] = []
        self.publish_responses: List[Dict[str, Any]] = []
        self.publish_failures: List[Dict[str, Any]] = []
        self._seen_pub_req_ids: set = set()
        self._seen_pub_rec_count: int = 0
        self._seen_pub_fail_count: int = 0

    @property
    def pending(self) -> Dict[str, Dict[str, Any]]:
        return self.tap.pending

    @property
    def finished(self) -> set:
        return self.tap.finished

    @property
    def fetched(self) -> set:
        return self.tap.fetched

    def reset_publish(self) -> None:
        self.tap.reset_route("publish")
        self.publish_requests.clear()
        self.publish_responses.clear()
        self.publish_failures.clear()
        self._seen_pub_req_ids.clear()
        self._seen_pub_rec_count = 0
        self._seen_pub_fail_count = 0

    def _sync_publish_views(self) -> None:
        for req in self.tap.requests["publish"]:
            rid = req.get("request_id")
            if rid and rid not in self._seen_pub_req_ids:
                self._seen_pub_req_ids.add(rid)
                self.publish_requests.append({"request_id": rid, "method": req.get("method") or "", "url": req.get("base_url") or str(req.get("url") or "").split("?")[0]})
        recs = self.tap.records["publish"]
        while self._seen_pub_rec_count < len(recs):
            rec = recs[self._seen_pub_rec_count]
            self._seen_pub_rec_count += 1
            parsed = parse_publish_payload(
                rec.get("payload"),
                int(rec.get("http_status") or 0),
                body_fetch_error=rec.get("body_fetch_error"),
                body_evicted=bool(rec.get("body_evicted")),
            )
            parsed["url"] = rec.get("base_url") or str(rec.get("url") or "").split("?")[0]
            parsed["request_id"] = rec.get("request_id")
            parsed["finished"] = bool(rec.get("finished", True))
            self.publish_responses.append(parsed)
        fails = self.tap.failures["publish"]
        while self._seen_pub_fail_count < len(fails):
            f = fails[self._seen_pub_fail_count]
            self._seen_pub_fail_count += 1
            self.publish_failures.append({"request_id": f.get("request_id"), "error_text": f.get("error_text") or "", "canceled": bool(f.get("canceled"))})

    def drain(self, cdp: Any) -> None:
        interact.drain_network_tap(self.tap, cdp)
        self._sync_publish_views()

    def collect(self, cdp: Any, include_unfinished_publish: bool = False) -> None:
        self.drain(cdp)
        self.tap.collect(cdp, include_unfinished_submit=include_unfinished_publish)
        self._sync_publish_views()

    def pick_best_publish_response(self) -> Optional[Dict[str, Any]]:
        if not self.publish_responses:
            return None
        for r in reversed(self.publish_responses):
            if r.get("parse_ok"):
                return r
        return self.publish_responses[-1]

    def get_latest_comment_list_query(self) -> str:
        reqs = self.tap.requests.get("comment_list") or []
        for req in reversed(reqs):
            raw_url = str(req.get("url") or "")
            if "?" in raw_url:
                try:
                    return urllib.parse.urlparse(raw_url).query or ""
                except Exception:
                    return raw_url.split("?", 1)[1]
        return ""

    def get_detail_for_aweme(self, aweme_id: str) -> Optional[Dict[str, Any]]:
        for d in reversed(self.details):
            ad = d.get("aweme_detail") if d.get("status_code") == 0 else None
            if not isinstance(ad, dict) or (aweme_id and str(ad.get("aweme_id") or "") != str(aweme_id)):
                continue
            st = ad.get("status") if isinstance(ad.get("status"), dict) else {}
            au = ad.get("author") if isinstance(ad.get("author"), dict) else {}
            raw_uid = str(au.get("uid") or "").strip()
            out = {
                "aweme_id": str(ad.get("aweme_id") or ""),
                "aweme_type": ad.get("aweme_type"),
                "allow_comment": st.get("allow_comment"),
                "in_reviewing": st.get("in_reviewing"),
                "private_status": st.get("private_status"),
                "comment_permission_info": ad.get("comment_permission_info") if isinstance(ad.get("comment_permission_info"), dict) else {},
                "item_comment_settings": ad.get("item_comment_settings"),
                "aweme_control": ad.get("aweme_control") if isinstance(ad.get("aweme_control"), dict) else {},
            }
            if raw_uid and raw_uid != "0":
                out["author_uid"] = raw_uid
            if sec := str(au.get("sec_uid") or "").strip():
                out["author_sec_uid"] = sec
            if nick := str(au.get("nickname") or "").strip():
                out["author_nickname"] = nick[:60]
            return out
        return None

    def get_replies_for_cid(self, parent_cid: str) -> List[Dict[str, Any]]:
        target = str(parent_cid or "").strip()
        if not target:
            return []
        out, seen = [], set()
        for pl in self.reply_lists:
            if pl.get("status_code") != 0:
                continue
            for c in pl.get("comments") or []:
                rid, r2r = str(c.get("reply_id") or "").strip(), str(c.get("reply_to_reply_id") or "").strip()
                cid = str(c.get("cid") or "").strip()
                if (rid != target and r2r != target) or (cid and cid in seen):
                    continue
                if cid:
                    seen.add(cid)
                user = c.get("user") or {}
                raw_uid = str(user.get("uid") or "").strip()
                sec_uid = str(user.get("sec_uid") or user.get("secUid") or "").strip()
                out.append({
                    "cid": cid, "reply_id": rid, "reply_to_reply_id": r2r,
                    "author": (user.get("nickname") or "").strip(),
                    "author_uid": "" if raw_uid == "0" else raw_uid,
                    "author_sec_uid": sec_uid,
                    "text": (c.get("text") or "").strip()[:300],
                    "user_digged": c.get("user_digged"), "digg_count": c.get("digg_count"),
                    "source": "xhr_reply",
                })
        return out


__all__ = [
    "CDP_HTTP", "WORK_PARK_URL", "LOCK_WRAPPER", "DEFAULT_LOCKFILE", "STATE_DB", "SEND_ENV_FILE",
    "DEFAULT_DRYRUN_SHOT", "EXIT_OK", "EXIT_RUNTIME_ERR", "EXIT_INVALID_ARG", "EXIT_CAPTCHA_OR_AUTH",
    "EXIT_FAILED_DEFINITE", "EXIT_BLOCKED_GATE", "EXIT_UNKNOWN_AUDIT", "DEFAULT_COMMENT_TIMEOUT",
    "DEFAULT_HEARTBEAT_INTERVAL", "MAX_COMMENT_CHARS", "INPUT_MIN_WIDTH", "INPUT_MIN_HEIGHT",
    "INPUT_MAX_HEIGHT", "HEADER_SAFE_TOP", "PUBLISH_URL_RE", "COMMENT_LIST_URL_RE",
    "COMMENT_REPLY_LIST_URL_RE", "AWEME_DETAIL_URL_RE", "COMMENT_RESTRICTED_DOM_RE",
    "SENSITIVE_PATTERNS", "CAPTCHA_MSG_RE", "UNIVERSAL_EDITOR_ENGINES", "is_chat_url",
    "extract_aweme_id", "_get_ancestor_pids", "_already_under_lock", "_maybe_reexec_with_lock",
    "call_js_fn", "ActionBudget", "parse_target", "normalize_comment_text", "validate_comment_text",
    "select_comment_input_candidate", "needs_scroll_into_view", "compute_safe_click_point",
    "check_three_signals", "verify_draft_text", "_is_transient_nav_error", "_comment_text_matches",
    "_merge_xhr_and_dom_comments", "check_duplicate_comments", "evaluate_ledger_precheck",
    "resolve_comment_ledger_key", "select_reply_target_comment", "evaluate_comment_restriction",
    "extract_new_dom_comment_cid", "parse_publish_payload", "classify_publish_outcome", "CommentNetworkCapture",
]
