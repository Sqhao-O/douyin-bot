#!/usr/bin/env python3
"""
douyin_bot.features.comment.reply_modal — Comment section DOM interactions,
universal Slate/Lexical/ARIA/Draft composer probing, strict occlusion checks,
visible comment-list scrolling, and sub-reply modal/inline workflows.

Invariants:
  - ZERO interpolated JS evaluation strings (all browser JS lives in
    `douyin_bot/js/{fiber_reader,locator,composer,media_probe,page_probe}.js`
    and executes via structured JSON args).
  - ZERO Draft.js hard-locks (universally detects Slate / ByteDance editor-kit /
    Lexical / ARIA textbox / contenteditable / textarea / legacy Draft.js).
  - ZERO hardcoded 1280x720 coordinate thresholds (uses relative viewport ratios).
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.js import call_js_asset
from douyin_bot.runtime import config, interact, safety
from douyin_bot.runtime.cdp import CDPClient
from .helpers import (
    INPUT_MAX_HEIGHT,
    INPUT_MIN_HEIGHT,
    INPUT_MIN_WIDTH,
    ActionBudget,
    CommentNetworkCapture,
    _comment_text_matches,
    _merge_xhr_and_dom_comments,
    check_three_signals,
    compute_safe_click_point,
    evaluate_comment_restriction,
    needs_scroll_into_view,
    normalize_comment_text,
    select_comment_input_candidate,
    select_reply_target_comment,
)


def _tag_via_action(cdp: Any, action: str, extra_args: Dict[str, Any]) -> Optional[str]:
    nonce = interact.make_target_nonce()
    ok = call_js_asset(
        cdp,
        "locator.js",
        args={"action": action, "attr": config.TARGET_TAG_ATTR, "nonce": nonce, **extra_args},
    )
    return nonce if ok else None


# ---------------------------------------------------------------------------
# Page Interaction Helpers (Safety, Playback, Comments, Input Box, Composer)
# ---------------------------------------------------------------------------

def check_comment_restriction(
    cdp: CDPClient,
    net: CommentNetworkCapture,
    aweme_id: str,
) -> Dict[str, Any]:
    """Pre-submit comment restriction check combining aweme/detail XHR and visible panel DOM."""
    net.collect(cdp)
    detail_info = net.get_detail_for_aweme(aweme_id)
    try:
        raw_dom = call_js_asset(cdp, "locator.js", args={"action": "comment_restriction_dom"}, timeout=5.0)
    except Exception:
        raw_dom = None
    dom_res = raw_dom if isinstance(raw_dom, dict) else {}
    return evaluate_comment_restriction(detail_info, dom_res)


def check_safety(cdp: CDPClient) -> Dict[str, Any]:
    return safety.check_safety(cdp)


def read_and_stop_playback(cdp: CDPClient) -> Dict[str, Any]:
    """Delegate to unified runtime 3-in-1 playback/autoplay stopper (Live Deviation 6 safe)."""
    return safety.stop_playback(cdp)


def detect_page_type(cdp: CDPClient, detail_info: Optional[Dict[str, Any]] = None) -> str:
    if isinstance(detail_info, dict) and detail_info.get("aweme_type") == 163:
        return "article"
    res = call_js_asset(cdp, "locator.js", args={"action": "comment_page_type"})
    return str(res or "video")


def expand_comment_section(
    cdp: CDPClient,
    net: CommentNetworkCapture,
    page_type: str,
    budget: Optional[ActionBudget] = None,
) -> Dict[str, Any]:
    """
    Expand comment section safely:
      - /note/: semantic click on right-panel '评论(N)' / '评论(1.2万)' tab + trusted CDP fallback
      - /video/ & /article/: scroll to hydrate comment section if lazy
      - modal/feed: click [data-e2e="feed-comment-icon"] inside active video if drawer closed
    """
    dim_args = {"min_w": INPUT_MIN_WIDTH, "min_h": INPUT_MIN_HEIGHT, "max_h": INPUT_MAX_HEIGHT}
    if page_type == "note":
        already = call_js_asset(
            cdp, "locator.js", args={"action": "note_check_open", **dim_args, "count_items": False}
        ) or {}
        if already.get("has_list") and already.get("has_input"):
            return {"action": "note_already_open"}

        click_res: Dict[str, Any] = {"clicked": False, "reason": "comment_tab_not_found"}
        tab_wait = 6.0
        if budget is not None:
            rem = budget.remaining()
            if rem is not None:
                tab_wait = min(tab_wait, max(0.5, rem - 1.0))
        tab_dl = time.time() + tab_wait
        while True:
            if budget is not None:
                budget.beat("note_comment_tab", "waiting_for_tab")
            cur_open = call_js_asset(
                cdp, "locator.js", args={"action": "note_check_open", **dim_args, "count_items": False}
            ) or {}
            if cur_open.get("has_list") and cur_open.get("has_input"):
                return {"action": "note_already_open"}
            click_res = call_js_asset(
                cdp, "locator.js", args={"action": "note_click_comment_tab", "mode": "comment"}
            ) or {}
            if click_res.get("clicked") or time.time() >= tab_dl or (budget is not None and budget.expired()):
                break
            cdp.pump_events(0.30)
            net.collect(cdp)

        if click_res.get("clicked"):
            click_ts = time.time()
            dl = click_ts + 4.5
            did_cdp_fallback = False
            while time.time() < dl:
                if budget is not None:
                    budget.beat("note_comment_tab", "waiting_for_list")
                cdp.pump_events(0.25)
                net.collect(cdp)
                vis = call_js_asset(
                    cdp, "locator.js", args={"action": "note_check_open", **dim_args, "count_items": True}
                )
                if isinstance(vis, int) and vis >= 0:
                    click_res["visible_items"] = vis
                    break
                if not did_cdp_fallback and (time.time() - click_ts >= 0.45):
                    rect = click_res.get("rect")
                    if isinstance(rect, list) and len(rect) == 4 and rect[2] > 0 and rect[3] > 0:
                        cx = round(float(rect[0]) + float(rect[2]) / 2.0, 1)
                        cy = round(float(rect[1]) + float(rect[3]) / 2.0, 1)
                        try:
                            cdp.bring_to_front()
                        except Exception:
                            pass
                        cdp.human_click(cx, cy)
                        did_cdp_fallback = True
                        click_res["cdp_click_fallback"] = True
                        click_res["cdp_click_point"] = [cx, cy]
                if budget is not None and budget.expired():
                    break
        return {"action": "note_click_comment_tab", **click_res}

    if page_type == "modal":
        opened = call_js_asset(cdp, "locator.js", args={"action": "modal_open_drawer", **dim_args}) or {}
        if opened.get("clicked"):
            cdp.pump_events(1.5)
            net.collect(cdp)
        return {"action": "modal_comment_drawer", **opened}

    cdp.pump_events(0.8)
    net.collect(cdp)
    hydrated_args = {"action": "comment_list_ready", "min_w": 50, "min_h": 30}
    hydrated = call_js_asset(cdp, "media_probe.js", args=hydrated_args)
    scrolled_for_load = False
    if not hydrated:
        sc_res = interact.scroll_to_comment_section(cdp)
        scrolled_for_load = bool(sc_res.get("scrolled"))
        dl = time.time() + 3.5
        while time.time() < dl:
            cdp.pump_events(0.25)
            net.collect(cdp)
            if call_js_asset(cdp, "media_probe.js", args=hydrated_args):
                break
    return {"action": f"{page_type}_comment_section", "scrolled_for_load": scrolled_for_load}


def read_comments_snapshot(
    cdp: CDPClient,
    net: CommentNetworkCapture,
    aweme_id: str,
    limit: int = 30,
) -> Dict[str, Any]:
    """Read comments from both passive /comment/list/ XHR and visible [data-e2e='comment-list'] DOM+Fiber."""
    net.collect(cdp)
    dom_res = call_js_asset(
        cdp,
        "fiber_reader.js",
        args={"action": "read_dom_comments", "mode": "snapshot", "limit": int(limit)},
    ) or {}

    xhr_comments: List[Dict[str, Any]] = []
    seen_cids = set()
    xhr_total: Optional[int] = None
    has_more_seen: Optional[bool] = None
    matched_xhr = False
    for pl in reversed(net.comment_lists):
        if pl.get("status_code") != 0:
            continue
        cs = pl.get("comments") or []
        if not cs:
            if pl.get("total") == 0:
                matched_xhr = True
                if xhr_total is None:
                    xhr_total = 0
                if has_more_seen is None and pl.get("has_more") is not None:
                    has_more_seen = bool(pl.get("has_more"))
            continue
        if aweme_id and not any(str(c.get("aweme_id", "")) == str(aweme_id) for c in cs):
            continue
        matched_xhr = True
        raw_total = pl.get("total")
        if xhr_total is None and isinstance(raw_total, int) and not isinstance(raw_total, bool):
            xhr_total = raw_total
        if has_more_seen is None and pl.get("has_more") is not None:
            has_more_seen = bool(pl.get("has_more"))
        for c in cs:
            if len(xhr_comments) >= limit:
                break
            if aweme_id and str(c.get("aweme_id", "")) not in ("", str(aweme_id)):
                continue
            cid = str(c.get("cid") or "")
            if cid and cid in seen_cids:
                continue
            if cid:
                seen_cids.add(cid)
            user = c.get("user") or {}
            raw_uid = str(user.get("uid") or "").strip()
            sec_uid = str(user.get("sec_uid") or user.get("secUid") or "").strip()
            xhr_comments.append({
                "cid": cid,
                "author": (user.get("nickname") or "").strip(),
                "author_uid": "" if raw_uid == "0" else raw_uid,
                "author_sec_uid": sec_uid,
                "text": (c.get("text") or "").strip()[:300],
                "source": "xhr",
            })

    dom_items = dom_res.get("items") or []
    merged = _merge_xhr_and_dom_comments(xhr_comments, dom_items)

    has_more = bool(has_more_seen)
    empty_hint = bool(dom_res.get("empty_hint"))
    header_count = dom_res.get("header_count")
    conflicting_header = (
        isinstance(header_count, int)
        and not isinstance(header_count, bool)
        and header_count > len(merged)
    )
    if has_more:
        exhaustive = False
    elif matched_xhr and xhr_total == 0:
        exhaustive = True
    elif empty_hint and (xhr_total is None or xhr_total == 0) and not conflicting_header:
        exhaustive = True
    elif matched_xhr and xhr_total is not None and len(merged) >= xhr_total:
        exhaustive = True
    else:
        exhaustive = False

    audit_reliable = bool(
        matched_xhr
        or (dom_res.get("found_visible_list") and (dom_res.get("total_dom_items", 0) > 0 or empty_hint))
    )
    return {
        "xhr_total": xhr_total,
        "has_more": has_more,
        "exhaustive": exhaustive,
        "dom_item_count": int(dom_res.get("total_dom_items") or 0),
        "dom_visible_list": bool(dom_res.get("found_visible_list")),
        "header_count": header_count,
        "empty_hint": empty_hint,
        "audit_reliable": audit_reliable,
        "xhr_count": len(xhr_comments),
        "comments": merged,
        "dom_items": dom_items,
    }


def collect_comment_input_candidates(cdp: CDPClient) -> Tuple[List[Dict[str, Any]], Dict[str, float]]:
    data = call_js_asset(cdp, "locator.js", args={"action": "collect_input_candidates"}) or {}
    return data.get("candidates") or [], data.get("viewport") or {"width": 1280.0, "height": 720.0}


def locate_and_prepare_input_box(
    cdp: CDPClient,
    expected_aweme_id: Optional[str],
) -> Dict[str, Any]:
    candidates, viewport = collect_comment_input_candidates(cdp)
    selected, rejected = select_comment_input_candidate(
        candidates, expected_aweme_id=expected_aweme_id, viewport=viewport
    )
    if not selected:
        return {
            "found": False,
            "total_candidates": len(candidates),
            "rejected": rejected,
            "viewport": viewport,
        }

    idx = int(selected["idx"])
    rect_before = selected["rect"]
    target_nonce = _tag_via_action(cdp, "tag_input_by_idx", {"idx": idx})
    scrolled = False
    if needs_scroll_into_view(rect_before, viewport):
        call_js_asset(
            cdp,
            "locator.js",
            args={"action": "scroll_input_box", "attr": config.TARGET_TAG_ATTR, "nonce": target_nonce, "idx": idx, "block": "center"},
        )
        scrolled = True
        time.sleep(0.30)

    def _measure_and_check_occlusion() -> Dict[str, Any]:
        info = call_js_asset(
            cdp,
            "locator.js",
            args={"action": "measure_input_box", "attr": config.TARGET_TAG_ATTR, "nonce": target_nonce, "idx": idx},
        )
        if not info:
            return {"missing": True}
        pt = compute_safe_click_point(info["rect"], info.get("right_ct_rect"))
        occ = call_js_asset(
            cdp,
            "locator.js",
            args={
                "action": "occlusion_input_box",
                "attr": config.TARGET_TAG_ATTR,
                "nonce": target_nonce,
                "idx": idx,
                "x": pt["x"],
                "y": pt["y"],
            },
        ) or {"ok": False, "reason": "occlusion_eval_failed"}
        return {"rect": info["rect"], "right_ct_rect": info.get("right_ct_rect"), "click_point": pt, "occlusion": occ}

    measured = _measure_and_check_occlusion()
    if measured.get("missing"):
        interact.clear_element_tag(cdp, target_nonce)
        return {"found": False, "reason": "element_disappeared_after_scroll", "total_candidates": len(candidates)}

    if not (measured.get("occlusion") or {}).get("ok") and (measured.get("occlusion") or {}).get("in_header"):
        comp = interact.compensate_header_occlusion(cdp, nonce=target_nonce)
        if not comp.get("adjusted"):
            call_js_asset(
                cdp,
                "locator.js",
                args={"action": "scroll_input_box", "attr": config.TARGET_TAG_ATTR, "nonce": target_nonce, "idx": idx, "block": "end"},
            )
            time.sleep(0.30)
        scrolled = True
        measured = _measure_and_check_occlusion()

    r_after = measured["rect"]
    return {
        "found": True,
        "idx": idx,
        "target_nonce": target_nonce,
        "tier": selected["tier"],
        "tier_label": selected["tier_label"],
        "total_candidates": len(candidates),
        "rejected": rejected,
        "viewport": viewport,
        "scrolled": scrolled,
        "rect_before": [round(rect_before["x"], 1), round(rect_before["y"], 1), round(rect_before["width"], 1), round(rect_before["height"], 1)],
        "rect_after": [round(r_after["x"], 1), round(r_after["y"], 1), round(r_after["width"], 1), round(r_after["height"], 1)],
        "right_ct_rect": measured.get("right_ct_rect"),
        "click_point": measured["click_point"],
        "occlusion": measured["occlusion"],
    }


def read_draft_signals(cdp: CDPClient, idx: int, target_nonce: Optional[str] = None) -> Dict[str, Any]:
    """Read universal composer mount/focus/text signals via shared douyin_bot/js/composer.js."""
    raw = call_js_asset(
        cdp,
        "composer.js",
        args={"action": "read_comment_signals", "attr": config.TARGET_TAG_ATTR, "nonce": target_nonce, "idx": int(idx)},
    )
    if isinstance(raw, dict):
        return raw
    return {
        "exists": False,
        "focus_class": False,
        "draft_mounted": False,
        "editor_mounted": False,
        "editor_engine": "none",
        "active_focused": False,
        "draft_text": "",
    }


def click_and_wait_three_signals(
    cdp: CDPClient,
    idx: int,
    click_point: Dict[str, float],
    timeout_sec: float = 1.8,
    target_nonce: Optional[str] = None,
) -> Dict[str, Any]:
    """Click left zone of input box and poll universal lazy-mount composer signals (at most 1 retry)."""
    t0 = time.time()
    cdp.bring_to_front()
    time.sleep(0.08)

    last_state: Dict[str, Any] = {}
    for attempt in (1, 2):
        if attempt == 1:
            cdp.human_click(click_point["x"], click_point["y"])
        else:
            er = last_state.get("editor_rect")
            rx = (er["x"] + min(40.0, er["width"] * 0.25)) if (er and er.get("width", 0) > 20 and er.get("height", 0) > 10) else click_point["x"]
            ry = (er["y"] + er["height"] / 2.0) if (er and er.get("width", 0) > 20 and er.get("height", 0) > 10) else click_point["y"]
            if target_nonce:
                re_occ = interact.check_strict_occlusion_at_point(
                    cdp, rx, ry, nonce=target_nonce, allow_parent_selector=".comment-input-container"
                )
                if not re_occ.get("ok"):
                    return {
                        "ready": False,
                        "attempts": 1,
                        "ready_ms": round((time.time() - t0) * 1000, 1),
                        "focus_class": bool(last_state.get("focus_class")),
                        "draft_mounted": bool(last_state.get("draft_mounted")),
                        "editor_engine": last_state.get("editor_engine", "none"),
                        "active_focused": bool(last_state.get("active_focused")),
                        "retry_blocked_occlusion": re_occ,
                    }
            cdp.human_click(rx, ry)

        dl = time.time() + (timeout_sec if attempt == 1 else 1.5)
        while time.time() < dl:
            time.sleep(0.10)
            last_state = read_draft_signals(cdp, idx, target_nonce=target_nonce)
            if check_three_signals(last_state):
                return {
                    "ready": True,
                    "attempts": attempt,
                    "ready_ms": round((time.time() - t0) * 1000, 1),
                    "focus_class": bool(last_state.get("focus_class")),
                    "draft_mounted": True,
                    "editor_engine": last_state.get("editor_engine", "unknown"),
                    "active_focused": True,
                }

    return {
        "ready": False,
        "attempts": 2,
        "ready_ms": round((time.time() - t0) * 1000, 1),
        "focus_class": bool(last_state.get("focus_class")),
        "draft_mounted": bool(last_state.get("draft_mounted")),
        "editor_engine": last_state.get("editor_engine", "none"),
        "active_focused": bool(last_state.get("active_focused")),
        "active_tag": last_state.get("active_tag", ""),
    }


def clear_draft_editor(cdp: CDPClient, idx: int, target_nonce: Optional[str] = None) -> bool:
    """Clear rich-text composer content cleanly via Ctrl+A + Backspace (with universal Selection fallback) & blur."""
    state = read_draft_signals(cdp, idx, target_nonce=target_nonce)
    if not state.get("draft_mounted"):
        return True
    if normalize_comment_text(state.get("draft_text") or ""):
        cdp.dispatch_key("a", "KeyA", 65, modifiers=2)
        time.sleep(0.05)
        cdp.dispatch_key("Backspace", "Backspace", 8)
        time.sleep(0.15)
        state2 = read_draft_signals(cdp, idx, target_nonce=target_nonce)
        if normalize_comment_text(state2.get("draft_text") or ""):
            call_js_asset(
                cdp,
                "composer.js",
                args={"action": "select_all_comment", "attr": config.TARGET_TAG_ATTR, "nonce": target_nonce, "idx": int(idx)},
            )
            time.sleep(0.05)
            cdp.dispatch_key("Backspace", "Backspace", 8)
            time.sleep(0.15)
    after = read_draft_signals(cdp, idx, target_nonce=target_nonce)
    cleared = normalize_comment_text(after.get("draft_text") or "") == ""
    try:
        call_js_asset(cdp, "page_probe.js", args={"action": "blur_active"})
    except Exception:
        pass
    return cleared


# ---------------------------------------------------------------------------
# Comment Item Discovery, Tagging & Sub-Reply Helpers
# ---------------------------------------------------------------------------

def collect_dom_comment_items_with_meta(
    cdp: CDPClient,
    include_nested: bool = True,
) -> Dict[str, Any]:
    raw = call_js_asset(
        cdp,
        "fiber_reader.js",
        args={"action": "read_dom_comments", "mode": "collect", "include_nested": bool(include_nested)},
    )
    return raw if isinstance(raw, dict) else {"found_list": False, "reached_end": False, "items": []}


def _collect_xhr_comments_from_net(net: Any, aweme_id: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    lists = list(getattr(net, "comment_lists", []) or []) + list(getattr(net, "reply_lists", []) or [])
    for pl in lists:
        if not isinstance(pl, dict) or pl.get("status_code") != 0:
            continue
        for c in pl.get("comments") or []:
            if aweme_id and str(c.get("aweme_id") or "") not in ("", str(aweme_id)):
                continue
            cid = str(c.get("cid") or "").strip()
            if cid and cid in seen:
                continue
            if cid:
                seen.add(cid)
            user = c.get("user") or {}
            raw_uid = str(user.get("uid") or "").strip()
            sec_uid = str(user.get("sec_uid") or user.get("secUid") or "").strip()
            out.append({
                "cid": cid,
                "author": (user.get("nickname") or "").strip(),
                "author_uid": "" if raw_uid == "0" else raw_uid,
                "author_sec_uid": sec_uid,
                "text": (c.get("text") or "").strip()[:300],
                "user_digged": c.get("user_digged"),
                "digg_count": c.get("digg_count"),
                "reply_id": str(c.get("reply_id") or "").strip(),
                "reply_to_reply_id": str(c.get("reply_to_reply_id") or "").strip(),
                "source": "xhr",
            })
    return out


def _enrich_dom_items_with_xhr(
    dom_items: List[Dict[str, Any]],
    xhr_comments: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    by_cid = {c["cid"]: c for c in xhr_comments if c.get("cid")}
    enriched: List[Dict[str, Any]] = []
    for d in dom_items:
        item = dict(d)
        matched_x = by_cid.get(item.get("cid", "")) if item.get("cid") else None
        if not matched_x:
            da_norm = normalize_comment_text(item.get("author") or "").lower()
            dt_norm = normalize_comment_text(item.get("text") or "")
            for x in xhr_comments:
                xa_norm = normalize_comment_text(x.get("author") or "").lower()
                xt_norm = normalize_comment_text(x.get("text") or "")
                author_ok = bool(da_norm and xa_norm and (da_norm == xa_norm or da_norm in xa_norm or xa_norm in da_norm))
                if author_ok and _comment_text_matches(xt_norm, dt_norm):
                    matched_x = x
                    break
        if matched_x:
            if not item.get("cid") and matched_x.get("cid"):
                item["cid"] = matched_x["cid"]
            if matched_x.get("user_digged") is not None:
                item["user_digged"] = matched_x["user_digged"]
            if matched_x.get("digg_count") is not None:
                item["digg_count"] = matched_x["digg_count"]
            item["xhr_match"] = matched_x
        enriched.append(item)
    return enriched


def scroll_visible_comment_list(
    cdp: CDPClient,
    delta_y: int = 620,
) -> Dict[str, Any]:
    """Scroll exact visible [data-e2e='comment-list'] container with wheel + scrollTop+Event('scroll') fallback."""
    list_nonce = _tag_via_action(cdp, "tag_visible_comment_list", {})
    try:
        sel = f'[{config.TARGET_TAG_ATTR}="{list_nonce}"]' if list_nonce else '[data-e2e="comment-list"]'
        sres = interact.human_scroll(cdp, delta_y=delta_y, target_selector=sel)
        if not isinstance(sres, dict):
            sres = {"moved": False, "reached_edge": False}
        if not sres.get("moved"):
            try:
                fb = call_js_asset(
                    cdp,
                    "locator.js",
                    args={"action": "scrolltop_fallback", "attr": config.TARGET_TAG_ATTR, "nonce": list_nonce, "delta_y": int(delta_y)},
                )
            except Exception:
                fb = None
            if isinstance(fb, dict):
                sres = dict(sres)
                if fb.get("moved"):
                    sres["moved"] = True
                    sres["reached_edge"] = bool(fb.get("reached_edge"))
                    sres["scroll_top_before"] = fb.get("top_before")
                    sres["scroll_top_after"] = fb.get("top")
                    sres["fallback"] = "scrollTop"
                elif fb.get("reached_edge"):
                    sres["reached_edge"] = True
        return sres
    finally:
        if list_nonce:
            interact.clear_element_tag(cdp, list_nonce)


def scroll_and_find_comment_item(
    cdp: CDPClient,
    net: Any,
    aweme_id: str,
    query: str,
    max_scrolls: int = 18,
    budget: Optional[ActionBudget] = None,
    page_type: str = "",
) -> Dict[str, Any]:
    """Locate & tag target [data-e2e='comment-item'], scrolling visible list with self-heal & edge-tick tolerance."""
    checked_count = 0
    timed_out = False
    stalled_edge_ticks = 0
    steps_taken = 0
    retried_open_panel = False
    for step in range(max_scrolls + 1):
        steps_taken = step
        if budget is not None:
            budget.beat("comment_search", f"step={step}/{max_scrolls} checked={checked_count}")
            if step > 0 and budget.expired():
                timed_out = True
                break
        net.collect(cdp)
        dom_snap = collect_dom_comment_items_with_meta(cdp, include_nested=True)
        if not dom_snap.get("found_list") and checked_count == 0:
            if not retried_open_panel and (page_type in ("", "note", "modal")):
                retried_open_panel = True
                expand_comment_section(cdp, net, page_type or "note", budget=budget)
                cdp.pump_events(0.35)
                net.collect(cdp)
                dom_snap = collect_dom_comment_items_with_meta(cdp, include_nested=True)
            if not dom_snap.get("found_list"):
                return {
                    "found": False,
                    "timed_out": False,
                    "target_comment": None,
                    "xhr_comment": None,
                    "item_nonce": None,
                    "scroll_steps": step,
                    "checked_count": 0,
                    "reason": "comment_list_not_visible",
                }
        xhr_comments = _collect_xhr_comments_from_net(net, aweme_id)
        enriched = _enrich_dom_items_with_xhr(dom_snap.get("items") or [], xhr_comments)
        prev_checked = checked_count
        checked_count = max(checked_count, len(enriched))
        if len(enriched) > prev_checked:
            stalled_edge_ticks = 0

        matched = select_reply_target_comment(enriched, query)
        if not matched and xhr_comments:
            xhr_hit = select_reply_target_comment(xhr_comments, query)
            if xhr_hit:
                xa = normalize_comment_text(xhr_hit.get("author") or "").lower()
                xt = normalize_comment_text(xhr_hit.get("text") or "")
                for d in enriched:
                    da_n = normalize_comment_text(d.get("author") or "").lower()
                    dt_n = normalize_comment_text(d.get("text") or "")
                    if da_n and xa and (da_n == xa or da_n in xa or xa in da_n) and _comment_text_matches(dt_n, xt):
                        matched = dict(d)
                        if not matched.get("cid") and xhr_hit.get("cid"):
                            matched["cid"] = xhr_hit["cid"]
                        if matched.get("user_digged") is None and xhr_hit.get("user_digged") is not None:
                            matched["user_digged"] = xhr_hit["user_digged"]
                        matched["xhr_match"] = xhr_hit
                        break

        if matched is not None:
            dom_idx = int(matched["dom_idx"])
            item_nonce = _tag_via_action(cdp, "tag_visible_comment_list", {"dom_idx": dom_idx})
            if item_nonce:
                xm = matched.get("xhr_match") if isinstance(matched.get("xhr_match"), dict) else {}
                return {
                    "found": True,
                    "target_comment": {
                        "cid": str(matched.get("cid") or ""),
                        "author": str(matched.get("author") or xm.get("author") or ""),
                        "author_uid": str(matched.get("author_uid") or xm.get("author_uid") or ""),
                        "author_sec_uid": str(matched.get("author_sec_uid") or xm.get("author_sec_uid") or ""),
                        "text": str(matched.get("text") or "")[:200],
                        "is_nested": bool(matched.get("is_nested")),
                        "user_digged": matched.get("user_digged"),
                        "is_digged": matched.get("is_digged"),
                        "digg_count": matched.get("digg_count"),
                        "dom_idx": dom_idx,
                        "source": str(matched.get("source") or "dom"),
                    },
                    "xhr_comment": matched.get("xhr_match"),
                    "item_nonce": item_nonce,
                    "scroll_steps": step,
                    "checked_count": checked_count,
                }

        if dom_snap.get("reached_end") or step >= max_scrolls:
            break

        sc = scroll_visible_comment_list(cdp, delta_y=620)
        cdp.pump_events(0.55 if (not sc.get("moved") and sc.get("reached_edge")) else 0.45)
        net.collect(cdp)
        if sc.get("moved"):
            stalled_edge_ticks = 0
        elif sc.get("reached_edge"):
            stalled_edge_ticks += 1
            if stalled_edge_ticks >= 2:
                break

    return {
        "found": False,
        "timed_out": timed_out,
        "target_comment": None,
        "xhr_comment": None,
        "item_nonce": None,
        "scroll_steps": steps_taken,
        "checked_count": checked_count,
        "reason": "timeout_exceeded" if timed_out else "comment_item_not_found",
    }


def read_thread_replies_for_item(
    cdp: CDPClient,
    net: CommentNetworkCapture,
    item_nonce: str,
    target_cid: str,
) -> Dict[str, Any]:
    """Read existing sub-replies belonging specifically to the target comment thread (for scoped dedupe)."""
    net.collect(cdp)
    xhr_replies = net.get_replies_for_cid(target_cid) if target_cid else []
    raw = call_js_asset(
        cdp,
        "locator.js",
        args={"action": "read_thread_replies", "attr": config.TARGET_TAG_ATTR, "item_nonce": item_nonce},
    )
    dom_info = raw if isinstance(raw, dict) else {"exists": False, "collapsed_expand_btn": False, "items": []}
    dom_items = dom_info.get("items") or []
    merged = _merge_xhr_and_dom_comments(xhr_replies, dom_items)
    audit_reliable = bool(dom_info.get("exists") and (not dom_info.get("collapsed_expand_btn") or len(xhr_replies) > 0))
    return {
        "replies": merged,
        "dom_items": dom_items,
        "xhr_count": len(xhr_replies),
        "collapsed_expand_btn": bool(dom_info.get("collapsed_expand_btn")),
        "audit_reliable": audit_reliable,
    }


def locate_and_prepare_reply_button(
    cdp: CDPClient,
    item_nonce: str,
) -> Dict[str, Any]:
    """Locate & tag the comment item's own '回复' button, scroll into view, check occlusion + header comp."""
    btn_nonce = interact.make_target_nonce()
    ok = call_js_asset(
        cdp,
        "locator.js",
        args={"action": "tag_reply_btn", "attr": config.TARGET_TAG_ATTR, "item_nonce": item_nonce, "btn_nonce": btn_nonce},
    )
    if not ok:
        return {"found": False, "reason": "reply_button_not_found_in_comment_item"}

    rect_info = call_js_asset(
        cdp,
        "locator.js",
        args={"action": "measure_tagged_rect", "attr": config.TARGET_TAG_ATTR, "nonce": btn_nonce, "include_viewport": True},
    )
    if not isinstance(rect_info, dict) or not rect_info.get("rect"):
        interact.clear_element_tag(cdp, btn_nonce)
        return {"found": False, "reason": "reply_button_rect_missing"}

    vp = rect_info["viewport"]
    rect_before = rect_info["rect"]
    scrolled = False
    if needs_scroll_into_view(rect_before, vp):
        call_js_asset(
            cdp,
            "locator.js",
            args={"action": "scroll_tagged_el", "attr": config.TARGET_TAG_ATTR, "nonce": btn_nonce, "block": "center"},
        )
        scrolled = True
        time.sleep(0.30)

    def _measure_and_occ() -> Dict[str, Any]:
        r = call_js_asset(
            cdp,
            "locator.js",
            args={"action": "measure_tagged_rect", "attr": config.TARGET_TAG_ATTR, "nonce": btn_nonce, "include_viewport": False},
        )
        if not isinstance(r, dict) or r.get("width", 0) <= 0 or r.get("height", 0) <= 0:
            return {"missing": True}
        pt = {"x": round(float(r["x"]) + float(r["width"]) / 2.0, 1), "y": round(float(r["y"]) + float(r["height"]) / 2.0, 1)}
        occ = interact.check_strict_occlusion_at_point(cdp, pt["x"], pt["y"], nonce=btn_nonce)
        return {"rect": r, "click_point": pt, "occlusion": occ}

    m = _measure_and_occ()
    if m.get("missing"):
        interact.clear_element_tag(cdp, btn_nonce)
        return {"found": False, "reason": "reply_button_disappeared_after_scroll"}

    occ_cur = m.get("occlusion") or {}
    if not occ_cur.get("ok") and not occ_cur.get("hit_is_login_or_captcha"):
        if occ_cur.get("in_header"):
            comp = interact.compensate_header_occlusion(cdp, nonce=btn_nonce)
            if not comp.get("adjusted"):
                call_js_asset(
                    cdp,
                    "locator.js",
                    args={"action": "scroll_tagged_el", "attr": config.TARGET_TAG_ATTR, "nonce": btn_nonce, "block": "end"},
                )
                time.sleep(0.30)
            scrolled = True
            m = _measure_and_occ()
        elif not scrolled:
            call_js_asset(
                cdp,
                "locator.js",
                args={"action": "scroll_tagged_el", "attr": config.TARGET_TAG_ATTR, "nonce": btn_nonce, "block": "center"},
            )
            time.sleep(0.30)
            scrolled = True
            m = _measure_and_occ()

    if m.get("missing"):
        interact.clear_element_tag(cdp, btn_nonce)
        return {"found": False, "reason": "reply_button_disappeared_after_scroll"}

    r_after = m["rect"]
    return {
        "found": True,
        "btn_nonce": btn_nonce,
        "scrolled": scrolled,
        "rect_before": [round(rect_before["x"], 1), round(rect_before["y"], 1), round(rect_before["width"], 1), round(rect_before["height"], 1)],
        "rect_after": [round(r_after["x"], 1), round(r_after["y"], 1), round(r_after["width"], 1), round(r_after["height"], 1)],
        "click_point": m["click_point"],
        "occlusion": m["occlusion"],
    }


def click_reply_and_wait_composer(
    cdp: CDPClient,
    item_nonce: str,
    reply_btn_loc: Dict[str, Any],
    target_author: str = "",
    timeout_sec: float = 2.5,
    page_type: str = "video",
) -> Dict[str, Any]:
    """
    Click the comment's '回复' button and wait for the reply composer (3-priority: inline / shared / note_main)
    with universal Slate/editor-kit/Lexical/ARIA/Draft support via douyin_bot/js/composer.js.
    """
    t0 = time.time()
    cdp.bring_to_front()
    try:
        call_js_asset(cdp, "page_probe.js", args={"action": "blur_active"})
    except Exception:
        pass
    time.sleep(0.08)
    pt = reply_btn_loc["click_point"]
    cdp.human_click(pt["x"], pt["y"])

    allow_note_main = page_type in ("note", "modal")
    dl = time.time() + timeout_sec
    last_probe: Dict[str, Any] = {}
    while time.time() < dl:
        time.sleep(0.12)
        raw = call_js_asset(
            cdp,
            "composer.js",
            args={
                "action": "probe_reply_composer",
                "attr": config.TARGET_TAG_ATTR,
                "item_nonce": item_nonce,
                "allow_note_main": allow_note_main,
                "min_w": INPUT_MIN_WIDTH,
                "min_h": INPUT_MIN_HEIGHT,
                "max_h": INPUT_MAX_HEIGHT,
            },
        )
        if isinstance(raw, dict):
            last_probe = raw
            if raw.get("mounted") and not raw.get("active_focused") and raw.get("rect") and (time.time() - t0) > 0.6:
                pt_in = compute_safe_click_point(raw["rect"], raw.get("right_ct_rect"))
                cdp.human_click(pt_in["x"], pt_in["y"])
            if raw.get("ready"):
                idx = int(raw["idx"])
                tag_args: Dict[str, Any] = {"idx": idx}
                if raw.get("mode") == "inline":
                    tag_args["item_nonce"] = item_nonce
                in_nonce = _tag_via_action(cdp, "tag_input_by_idx", tag_args)
                return {
                    **raw,
                    "target_nonce": in_nonce,
                    "click_point": compute_safe_click_point(raw["rect"], raw.get("right_ct_rect")) if raw.get("rect") else pt,
                    "ready_ms": round((time.time() - t0) * 1000, 1),
                    "target_author": target_author,
                }

    return {
        **last_probe,
        "ready": False,
        "ready_ms": round((time.time() - t0) * 1000, 1),
        "target_author": target_author,
    }


def close_reply_composer_cleanly(
    cdp: CDPClient,
    input_idx: int,
    input_nonce: Optional[str] = None,
    item_nonce: Optional[str] = None,
    reply_btn_nonce: Optional[str] = None,
    reply_mode: str = "",
) -> Dict[str, Any]:
    """Dry-run cleanup for reply composer (skips Escape on modal non-inline; never re-clicks '回复' on note_main)."""
    cleared = clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
    in_modal = False
    try:
        in_modal = bool(cdp.eval_js("Boolean(location.search && location.search.includes('modal_id='))"))
    except Exception:
        in_modal = False
    if not (in_modal and reply_mode != "inline"):
        try:
            cdp.dispatch_key("Escape", "Escape", 27)
            time.sleep(0.10)
        except Exception:
            pass
    closed = True
    if item_nonce and reply_mode != "note_main":
        still_open = bool(
            call_js_asset(
                cdp,
                "locator.js",
                args={"action": "check_inline_open", "attr": config.TARGET_TAG_ATTR, "item_nonce": item_nonce, "min_w": INPUT_MIN_WIDTH, "min_h": INPUT_MIN_HEIGHT},
            )
        )
        if still_open and reply_btn_nonce:
            btn_rect = call_js_asset(
                cdp,
                "locator.js",
                args={"action": "measure_tagged_rect", "attr": config.TARGET_TAG_ATTR, "nonce": reply_btn_nonce, "include_viewport": False},
            )
            if isinstance(btn_rect, dict) and btn_rect.get("width", 0) > 8 and btn_rect.get("height", 0) > 8:
                bx = float(btn_rect["x"]) + float(btn_rect["width"]) / 2.0
                by = float(btn_rect["y"]) + float(btn_rect["height"]) / 2.0
                occ = interact.check_strict_occlusion_at_point(cdp, bx, by, nonce=reply_btn_nonce)
                if occ.get("ok"):
                    cdp.human_click(bx, by)
                    time.sleep(0.15)
            still_open = bool(
                call_js_asset(
                    cdp,
                    "locator.js",
                    args={"action": "check_inline_open", "attr": config.TARGET_TAG_ATTR, "item_nonce": item_nonce, "min_w": INPUT_MIN_WIDTH, "min_h": 0},
                )
            )
        closed = not still_open
    return {"cleared": cleared, "closed": closed}


def count_matching_all_dom_comments(
    cdp: CDPClient,
    target_text: str,
    item_nonce: Optional[str] = None,
) -> int:
    raw = call_js_asset(
        cdp,
        "locator.js",
        args={"action": "count_all_dom_comments", "attr": config.TARGET_TAG_ATTR, "item_nonce": item_nonce or ""},
    )
    if not isinstance(raw, list):
        return 0
    return sum(1 for t in raw if _comment_text_matches(str(t), target_text))


def verify_comment_by_insert_ids(
    cdp: Any,
    aweme_id: str,
    cid: str,
    *,
    template_query: str = "",
    count: int = 5,
    timeout: float = 8.0,
) -> Dict[str, Any]:
    """
    O(1) in-page read-only verification of a top-level comment `cid` via
    `GET /aweme/v1/web/comment/list/?...&insert_ids=<cid>` (auto-signed by bdms).
    Never mutates window globals or prototypes; safe no-op on mock CDP stubs.
    """
    aid_s = str(aweme_id or "").strip()
    cid_s = str(cid or "").strip()
    if not aid_s.isdigit() or not cid_s.isdigit():
        return {
            "attempted": False,
            "ok": False,
            "http_status": 0,
            "status_code": None,
            "matched": False,
            "matched_index": -1,
            "pinned_comment": None,
            "error": "missing_or_invalid_aweme_id_or_cid",
        }
    timeout_ms = int(max(1000.0, min(15000.0, float(timeout) * 1000.0)))
    try:
        raw = call_js_asset(
            cdp,
            "page_probe.js",
            args={
                "action": "verify_comment_by_insert_ids",
                "aweme_id": aid_s,
                "cid": cid_s,
                "template_query": str(template_query or ""),
                "count": max(1, min(20, int(count))),
                "timeout_ms": timeout_ms,
            },
            timeout=max(3.0, float(timeout) + 2.0),
        )
    except Exception as exc:
        return {
            "attempted": True,
            "ok": False,
            "http_status": 0,
            "status_code": None,
            "matched": False,
            "matched_index": -1,
            "pinned_comment": None,
            "error": repr(exc)[:160],
        }
    if not isinstance(raw, dict) or ("matched" not in raw and "status_code" not in raw):
        return {
            "attempted": False,
            "ok": False,
            "http_status": 0,
            "status_code": None,
            "matched": False,
            "matched_index": -1,
            "pinned_comment": None,
            "error": "non_dict_probe_result",
        }
    out: Dict[str, Any] = {
        "attempted": True,
        "ok": bool(raw.get("ok")),
        "http_status": int(raw.get("http_status") or 0),
        "status_code": raw.get("status_code"),
        "total": raw.get("total"),
        "matched": bool(raw.get("matched")),
        "matched_index": int(raw.get("matched_index", -1)),
        "pinned_comment": raw.get("pinned_comment") if isinstance(raw.get("pinned_comment"), dict) else None,
    }
    if raw.get("error"):
        out["error"] = str(raw["error"])[:160]
    return out


__all__ = [
    "check_comment_restriction",
    "check_safety",
    "read_and_stop_playback",
    "detect_page_type",
    "expand_comment_section",
    "read_comments_snapshot",
    "collect_comment_input_candidates",
    "locate_and_prepare_input_box",
    "read_draft_signals",
    "click_and_wait_three_signals",
    "clear_draft_editor",
    "collect_dom_comment_items_with_meta",
    "_collect_xhr_comments_from_net",
    "_enrich_dom_items_with_xhr",
    "scroll_visible_comment_list",
    "scroll_and_find_comment_item",
    "read_thread_replies_for_item",
    "locate_and_prepare_reply_button",
    "click_reply_and_wait_composer",
    "close_reply_composer_cleanly",
    "count_matching_all_dom_comments",
    "verify_comment_by_insert_ids",
]
