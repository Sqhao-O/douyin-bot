#!/usr/bin/env python3
"""douyin_bot.features.browse.discovery — Notifications panel & jump_to_comment_via_notification."""
from __future__ import annotations

import argparse
import json
import time
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.js import call_js_asset
from douyin_bot.runtime import user_index
from .parsers_common import (
    NOTIFICATIONS_URL_RE,
    ListNetworkCapture,
    MultiNetworkCapture,
    _has_notice_list_payload,
    cdpmod,
)
from .parsers_notice_follow import (
    enrich_notifications_with_online_status,
    extract_notifications_from_payloads,
    parse_notice_item,
)

NOTICE_CATEGORY_FILTER_LABELS: Dict[str, str] = {
    "all": "全部消息",
    "like": "赞",
    "comment": "评论",
    "at": "@我的",
    "follow": "粉丝",
}


def _trigger_notifications_panel(
    cdp: cdpmod.CDPClient,
    net: Optional[MultiNetworkCapture] = None,
) -> Dict[str, Any]:
    """
    Hover #douyin-header [data-e2e="something-button"] ("通知") to open the notifications popover
    containing [data-e2e="cur-filter"]. Polls up to ~2.5s after hover before falling back to click.
    """
    def _probe_notice_btn() -> Dict[str, Any]:
        raw_pt = call_js_asset(cdp, "locator.js", args={"action": "notice_probe_btn"})
        return raw_pt if isinstance(raw_pt, dict) else {"found": False}

    pt = _probe_notice_btn()
    if not pt.get("found"):
        return {"found": False, "panel_opened": False}

    def _is_panel_open() -> bool:
        try:
            return bool(call_js_asset(cdp, "locator.js", args={"action": "notice_panel_open"}))
        except Exception:
            return False

    opened = False
    attempts = 0
    for attempt in range(3):
        attempts = attempt + 1
        if attempt > 0:
            # Cold wake-up retry: park cursor in body, wait for React header re-hydration, re-measure coords
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 120.0, "y": 320.0})
            time.sleep(0.55)
            re_pt = _probe_notice_btn()
            if re_pt.get("found"):
                pt = re_pt

        # Move from below header -> hover target center so pointerenter/mouseenter triggers cleanly
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": max(0.0, pt["x"] - 20.0), "y": pt["y"] + 90.0})
        time.sleep(0.08)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": pt["x"], "y": pt["y"]})

        hover_dl = time.time() + 2.5
        while time.time() < hover_dl:
            cdp.pump_events(0.25)
            if net is not None:
                net.collect(cdp)
            opened = _is_panel_open()
            if opened or (net is not None and _has_notice_list_payload(net.get("notice"))):
                break

        if opened or (net is not None and _has_notice_list_payload(net.get("notice"))):
            break

        cdp.human_click(pt["x"], pt["y"])
        click_dl = time.time() + 1.6
        while time.time() < click_dl:
            cdp.pump_events(0.25)
            if net is not None:
                net.collect(cdp)
            opened = _is_panel_open()
            if opened or (net is not None and _has_notice_list_payload(net.get("notice"))):
                break

        if opened or (net is not None and _has_notice_list_payload(net.get("notice"))):
            break

    pt["panel_opened"] = opened
    pt["attempts"] = attempts
    return pt


def _select_notifications_filter(cdp: cdpmod.CDPClient, category: str) -> Dict[str, Any]:
    """
    Switch the open notifications panel filter ([data-e2e="cur-filter"]) to match category
    (赞 / 评论 / @我的 / 粉丝) so Douyin fires /aweme/v1/web/notice/?notice_group=<G>.
    """
    label = NOTICE_CATEGORY_FILTER_LABELS.get(category)
    if not label or category == "all":
        return {"switched": False, "reason": "all_default"}

    raw_cur = call_js_asset(cdp, "locator.js", args={"action": "notice_cur_filter"})
    cur_pt = raw_cur if isinstance(raw_cur, dict) else {"found": False}
    if not cur_pt.get("found"):
        return {"switched": False, "reason": "cur_filter_not_found"}
    if cur_pt.get("text") == label:
        return {"switched": True, "reason": "already_selected", "label": label}

    cdp.human_click(cur_pt["x"], cur_pt["y"])
    time.sleep(0.35)

    raw_opt = call_js_asset(
        cdp,
        "locator.js",
        args={"action": "notice_filter_option", "label": label},
    )
    opt_pt = raw_opt if isinstance(raw_opt, dict) else {"found": False}
    if not opt_pt.get("found"):
        return {"switched": False, "reason": f"filter_option_not_found:{label}"}

    cdp.human_click(opt_pt["x"], opt_pt["y"])
    time.sleep(0.35)
    return {"switched": True, "label": label}


def _read_notifications_dom_fallback(
    cdp: cdpmod.CDPClient,
    category: str = "all",
    limit: int = 20,
    unread_only: bool = False,
) -> Dict[str, Any]:
    raw_items = call_js_asset(
        cdp,
        "locator.js",
        args={"action": "notice_dom_fallback", "max_out": int(limit * 2)},
    ) or []

    parsed: List[Dict[str, Any]] = []
    for raw in raw_items:
        item = parse_notice_item(raw)
        if item:
            parsed.append(item)

    unread_count = sum(1 for it in parsed if it.get("is_unread"))
    filtered = parsed
    if category and category != "all":
        filtered = [it for it in filtered if it.get("type") == category]
    if unread_only:
        filtered = [it for it in filtered if it.get("is_unread")]
    return {
        "unread_count": unread_count,
        "items": filtered[:limit],
    }


def _read_notifications_dom_online_map(cdp: cdpmod.CDPClient) -> Dict[str, str]:
    """
    Best-effort, non-throwing scan of leaf nodes inside the visible notifications panel for
    async DOM-only online tags (e.g. '1小时前在线', '5分钟前活跃', '刚刚在线').
    Walks up from each matched badge to its enclosing notification card and extracts the clean sibling nickname.
    """
    try:
        res = call_js_asset(cdp, "locator.js", args={"action": "notice_dom_online_map"}, timeout=3.0)
        return res if isinstance(res, dict) else {}
    except Exception:
        return {}


def _enrich_notifications_with_user_index(
    items: List[Dict[str, Any]],
    *,
    db_path: Optional[Any] = None,
) -> None:
    """Admit interactive notice senders (like/comment/at/follow with strong IDs) and inline user_ctx."""
    eligible: List[Tuple[Dict[str, Any], str, str, str, str, str, str]] = []
    for it in items or ():
        if not isinstance(it, dict):
            continue
        ntype = str(it.get("type") or "").strip().lower()
        if ntype not in ("like", "comment", "at", "follow"):
            continue
        fu = it.get("from_user") if isinstance(it.get("from_user"), dict) else {}
        uid = str(fu.get("uid") or "").strip()
        sec_uid = str(fu.get("sec_uid") or "").strip()
        if not (uid or sec_uid):
            continue
        nick = str(fu.get("nickname") or "").strip()
        rel_lbl = str(it.get("relation_label") or "").strip()
        if rel_lbl in ("朋友", "互相关注", "相互关注"):
            rel = "mutual"
        elif rel_lbl == "已关注":
            rel = "following"
        else:
            rel = "known"
        target_id = str(it.get("notice_id") or f"{it.get('aweme_id') or ''}:{it.get('cid') or ''}").strip(":")[:64]
        eligible.append((it, ntype, target_id, uid, sec_uid, nick, rel))

    # Pass 1: record oldest -> newest so the most recent 5 notices remain at the front of the ring buffer.
    latest_by_id: Dict[int, str] = {}
    latest_profiles: Dict[str, Dict[str, Any]] = {}
    for it, ntype, target_id, uid, sec_uid, nick, rel in reversed(eligible):
        try:
            prof = user_index.record_interaction(
                act=f"notice_{ntype}",
                target=target_id,
                dedupe_within_recent=True,
                uid=uid,
                sec_uid=sec_uid,
                nickname=nick,
                relation=rel,
                db_path=db_path,
            )
            if prof is not None:
                uk = prof["user_key"]
                latest_by_id[id(it)] = uk
                latest_profiles[uk] = prof
        except Exception:
            pass

    # Pass 2: attach consistent post-batch user_ctx to every eligible item.
    for it, *_rest in eligible:
        uk = latest_by_id.get(id(it))
        if uk and uk in latest_profiles:
            ctx = user_index.format_user_ctx(latest_profiles[uk])
            if ctx is not None:
                it["user_ctx"] = ctx


def run_notifications(args: argparse.Namespace, db_path: Optional[Any] = None) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    category = str(getattr(args, "category", "all") or "all").strip().lower()
    if category not in ("all", "like", "comment", "at", "follow"):
        return {"ok": False, "error": f"invalid_notifications_category:{category}"}, cdpmod.EXIT_INVALID_ARG
    limit = max(1, min(50, int(getattr(args, "limit", 20) or 20)))
    unread_only = bool(getattr(args, "unread_only", False))
    no_park = bool(getattr(args, "no_park", False))

    work_tab = cdpmod.get_work_tab()
    if cdpmod.is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = MultiNetworkCapture({"notice": NOTIFICATIONS_URL_RE})
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.pause_media()
        cdp.events.clear()
        # Use lightweight /user/self page on work Tab (zero autoplay video, has header notification trigger)
        cdp.call("Page.navigate", {"url": "https://www.douyin.com/user/self"}, timeout=20.0)

        # Wait for stable React header hydration (per live Pi probe: [data-e2e="user-info"] can flicker
        # at ~3s during re-hydration and [data-e2e="something-button"] "通知" stabilizes by ~4.5s).
        hdr_dl = time.time() + 12.0
        stable_ticks = 0
        while time.time() < hdr_dl:
            cdp.pump_events(0.30)
            net.collect(cdp)
            try:
                ready = call_js_asset(cdp, "locator.js", args={"action": "notice_header_ready"})
                if ready:
                    stable_ticks += 1
                    if stable_ticks >= 2:
                        time.sleep(0.60)
                        break
                else:
                    stable_ticks = 0
            except Exception:
                stable_ticks = 0

        safety = cdpmod.check_safety(cdp)
        if safety["login_expired"] and not safety["captcha_detected"]:
            cdp.pump_events(0.80)
            net.collect(cdp)
            safety = cdpmod.check_safety(cdp)
        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            cdpmod.log_safety_pause(f"notifications_{reason}", f"url={safety['url']}")
            return {
                "ok": False,
                "error": reason,
                "safety": safety,
                "ms": round((time.time() - t0) * 1000, 1),
            }, cdpmod.EXIT_CAPTCHA_OR_AUTH

        # Clear any pre-hover background notice requests before hovering "通知"
        net.reset_key("notice")
        cdp.events.clear()

        trigger = _trigger_notifications_panel(cdp, net=net)

        # Wait for initial notice_list_v2 XHR (全部消息)
        dl = time.time() + 6.0
        while time.time() < dl:
            if _has_notice_list_payload(net.get("notice")):
                time.sleep(0.35)
                net.collect(cdp)
                break
            cdp.pump_events(0.30)
            net.collect(cdp)

        # If a specific category was requested, switch [data-e2e="cur-filter"] so Douyin fetches that notice_group!
        filter_info = {"switched": False, "reason": "all_default"}
        if category != "all" and trigger.get("found"):
            before_n = sum(
                1 for p in net.get("notice")
                if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
            )
            filter_info = _select_notifications_filter(cdp, category)
            if not filter_info.get("switched") and filter_info.get("reason") == "cur_filter_not_found":
                # Re-trigger panel once in case hover popover closed or hydrated late
                trigger = _trigger_notifications_panel(cdp, net=net)
                filter_info = _select_notifications_filter(cdp, category)
            if filter_info.get("switched"):
                f_dl = time.time() + 5.0
                while time.time() < f_dl:
                    cdp.pump_events(0.30)
                    net.collect(cdp)
                    cur_n = sum(
                        1 for p in net.get("notice")
                        if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
                    )
                    if cur_n > before_n:
                        time.sleep(0.35)
                        net.collect(cdp)
                        break

        notice_payloads = [
            p for p in net.get("notice")
            if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
        ]
        if notice_payloads:
            extracted = extract_notifications_from_payloads(
                notice_payloads,
                category=category,
                limit=limit,
                unread_only=unread_only,
            )
            source_used = "xhr"
            if (trigger.get("panel_opened") or trigger.get("found")) and extracted.get("items"):
                # Wait briefly for async DOM online-status tags ('1小时前在线' etc.) to finish hydrating
                cdp.pump_events(0.60)
                online_map = _read_notifications_dom_online_map(cdp)
                enrich_notifications_with_online_status(extracted["items"], online_map)
        else:
            if not trigger.get("panel_opened"):
                return {
                    "ok": False,
                    "error": "notifications_panel_not_opened",
                    "unread_count": 0,
                    "category": category,
                    "unread_only": unread_only,
                    "source": "none",
                    "trigger": trigger,
                    "filter": filter_info,
                    "count": 0,
                    "items": [],
                    "ms": round((time.time() - t0) * 1000, 1),
                }, cdpmod.EXIT_FAILED_DEFINITE
            extracted = _read_notifications_dom_fallback(
                cdp,
                category=category,
                limit=limit,
                unread_only=unread_only,
            )
            source_used = "dom"

        items = extracted.get("items") or []
        _enrich_notifications_with_user_index(items, db_path=db_path)
        return {
            "ok": True,
            "unread_count": int(extracted.get("unread_count") or 0),
            "category": category,
            "unread_only": unread_only,
            "source": source_used,
            "trigger": trigger,
            "filter": filter_info,
            "count": len(items),
            "items": items,
            "ms": round((time.time() - t0) * 1000, 1),
        }, cdpmod.EXIT_OK
    finally:
        if not no_park:
            try:
                cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception:
                pass
        cdp.close()


def _match_notice_card_for_comment(
    cards: List[Dict[str, Any]],
    *,
    aweme_id: str = "",
    target_cid: str = "",
    author_hint: str = "",
) -> Optional[Dict[str, Any]]:
    """
    Pure selector matching a notification popover card (extracted via React Fiber)
    against a target comment cid (exact priority) or (aweme_id, author_hint) fallback.
    """
    want_aid = str(aweme_id or "").strip()
    want_cid = str(target_cid or "").strip()
    want_author = str(author_hint or "").strip().lower()

    if want_cid:
        for card in cards or []:
            if not isinstance(card, dict):
                continue
            card_cids = [str(c).strip() for c in (card.get("cids") or []) if str(c).strip()]
            if want_cid not in card_cids:
                continue
            card_aid = str(card.get("aweme_id") or "").strip()
            if want_aid and card_aid and card_aid != want_aid:
                continue
            return card
        return None

    if want_author and want_aid:
        # Handle "author:snippet" format by taking the author prefix
        author_part = want_author.split(":", 1)[0].strip() if ":" in want_author else want_author
        if not author_part:
            return None
        matches: List[Dict[str, Any]] = []
        seen_nids = set()
        for card in cards or []:
            if not isinstance(card, dict):
                continue
            card_aid = str(card.get("aweme_id") or "").strip()
            if card_aid != want_aid:
                continue
            # Only consider comment/at/like-comment notices that actually carry a cid
            card_cids = [str(c).strip() for c in (card.get("cids") or []) if str(c).strip()]
            if not card_cids:
                continue
            card_author = str(card.get("author") or "").strip().lower()
            if not card_author:
                continue
            if card_author == author_part or author_part in card_author:
                nid = str(card.get("nid") or "")
                if nid and nid in seen_nids:
                    continue
                if nid:
                    seen_nids.add(nid)
                matches.append(card)
        if matches:
            return matches[0]
    return None


def _scan_notification_popover_cards(cdp: cdpmod.CDPClient) -> Dict[str, Any]:
    """Read visible notification cards and their React Fiber notice metadata inside the open popover."""
    res = call_js_asset(cdp, "fiber_reader.js", args={"action": "scan_notice_cards"})
    return res if isinstance(res, dict) else {"found_panel": False, "reached_end": False, "cards": []}


def _prepare_notification_card_click(cdp: cdpmod.CDPClient, nid: str = "", target_cid: str = "") -> Optional[Dict[str, float]]:
    """Scroll the matched notification card into the visible popover viewport and return fresh click coordinates."""
    res = call_js_asset(
        cdp,
        "fiber_reader.js",
        args={"action": "prepare_notice_click", "nid": str(nid or ""), "target_cid": str(target_cid or "")},
    )
    return res if isinstance(res, dict) and "x" in res and "y" in res else None


def _scroll_notifications_popover(cdp: cdpmod.CDPClient, delta_y: int = 360) -> Dict[str, Any]:
    """Scroll the inner scrollable list inside the open notifications popover."""
    res = call_js_asset(cdp, "locator.js", args={"action": "notice_scroll_popover", "delta_y": int(delta_y)})
    return res if isinstance(res, dict) else {"moved": False, "reached_end": True}


def jump_to_comment_via_notification(
    cdp: cdpmod.CDPClient,
    net: Any,
    *,
    aweme_id: str,
    target_cid: str = "",
    author_hint: str = "",
    budget: Any = None,
) -> Dict[str, Any]:
    """
    Pin a buried comment (e.g. a fresh @mention or reply on a 700+ comment hot post) to comment #1
    by using Douyin Web's native notification popover click flow.
    Clicking the matching notification card opens `?modal_id=<aweme_id>` and lets Douyin's own
    frontend request `/aweme/v1/web/comment/list/?...&insert_ids=<target_cid>`, pinning the exact
    target comment at index 0 with zero scrolling and zero forged requests.
    """
    want_aid = str(aweme_id or "").strip()
    want_cid = str(target_cid or "").strip()
    want_author = str(author_hint or "").strip()
    if not want_aid or (not want_cid and not want_author):
        return {"jumped": False, "reason": "missing_target_hint"}

    def _expired() -> bool:
        return bool(budget is not None and hasattr(budget, "expired") and budget.expired())

    def _cap(sec: float) -> float:
        if budget is not None and hasattr(budget, "cap_timeout"):
            return float(budget.cap_timeout(sec, floor_s=0.5))
        return float(sec)

    if _expired():
        return {"jumped": False, "reason": "budget_expired_before_jump"}

    notice_net = MultiNetworkCapture({"notice": NOTIFICATIONS_URL_RE})
    cdp.bring_to_front()
    cdp.pause_media()
    cdp.events.clear()
    cdp.call("Page.navigate", {"url": "https://www.douyin.com/user/self"}, timeout=_cap(15.0))

    # Wait for stable header hydration on /user/self
    hdr_dl = time.time() + _cap(10.0)
    stable_ticks = 0
    while time.time() < hdr_dl and not _expired():
        cdp.pump_events(0.25)
        notice_net.collect(cdp)
        try:
            ready = call_js_asset(cdp, "locator.js", args={"action": "notice_header_ready"})
            if ready:
                stable_ticks += 1
                if stable_ticks >= 2:
                    time.sleep(0.45)
                    break
            else:
                stable_ticks = 0
        except Exception:
            stable_ticks = 0

    safety = cdpmod.check_safety(cdp)
    if safety.get("captcha_detected") or safety.get("login_expired"):
        return {
            "jumped": False,
            "reason": "captcha_detected" if safety.get("captcha_detected") else "login_expired",
            "safety": safety,
        }

    notice_net.reset_key("notice")
    cdp.events.clear()
    trigger = _trigger_notifications_panel(cdp, net=notice_net)
    if not trigger.get("found"):
        return {"jumped": False, "reason": "notifications_trigger_not_found"}

    # Wait briefly for initial notice list render
    init_dl = time.time() + _cap(4.5)
    while time.time() < init_dl and not _expired():
        if _has_notice_list_payload(notice_net.get("notice")):
            time.sleep(0.30)
            notice_net.collect(cdp)
            break
        cdp.pump_events(0.25)
        notice_net.collect(cdp)

    # Scan 'all' first (already open -> 0 clicks), then 'at' and 'comment'
    checked_cats: List[str] = []
    matched_card: Optional[Dict[str, Any]] = None
    matched_cat = ""
    for cat in ("all", "at", "comment"):
        if _expired():
            break
        if cat != "all":
            before_n = sum(
                1 for p in notice_net.get("notice")
                if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
            )
            fres = _select_notifications_filter(cdp, cat)
            if not fres.get("switched"):
                continue
            f_dl = time.time() + _cap(3.5)
            while time.time() < f_dl and not _expired():
                cdp.pump_events(0.25)
                notice_net.collect(cdp)
                cur_n = sum(
                    1 for p in notice_net.get("notice")
                    if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
                )
                if cur_n > before_n:
                    time.sleep(0.30)
                    break
        checked_cats.append(cat)

        max_popover_scrolls = 1 if cat == "all" else 3
        for s_idx in range(max_popover_scrolls + 1):
            if _expired():
                break
            snap = _scan_notification_popover_cards(cdp)
            if not snap.get("found_panel"):
                break
            hit = _match_notice_card_for_comment(
                snap.get("cards") or [],
                aweme_id=want_aid,
                target_cid=want_cid,
                author_hint=want_author,
            )
            if hit:
                matched_card = hit
                matched_cat = cat
                break
            if snap.get("reached_end") or s_idx >= max_popover_scrolls:
                break
            sc = _scroll_notifications_popover(cdp, delta_y=360)
            if not sc.get("moved"):
                break
            time.sleep(0.35)
            cdp.pump_events(0.25)
            notice_net.collect(cdp)
        if matched_card:
            break

    if not matched_card:
        return {
            "jumped": False,
            "reason": "notice_card_not_found",
            "checked_categories": checked_cats,
        }

    pt = _prepare_notification_card_click(
        cdp,
        nid=str(matched_card.get("nid") or ""),
        target_cid=want_cid or (matched_card.get("cids") or [""])[0],
    )
    if not pt:
        pt = {"x": float(matched_card["x"]), "y": float(matched_card["y"])}

    # Reset stale comment list payloads before clicking so the pinned insert_ids payload is clean
    if hasattr(net, "comment_lists") and isinstance(net.comment_lists, list):
        net.comment_lists.clear()
    if hasattr(net, "comment_list_meta") and isinstance(net.comment_list_meta, list):
        net.comment_list_meta.clear()

    cdp.events.clear()
    cdp.click_point(float(pt["x"]), float(pt["y"]))

    # Wait for modal/work page to open with visible comment list & matching aweme_id
    open_dl = time.time() + _cap(7.0)
    cur_url = ""
    comment_list_ready = False
    while time.time() < open_dl and not _expired():
        cdp.pump_events(0.30)
        if hasattr(net, "collect"):
            try:
                net.collect(cdp)
            except Exception:
                pass
        try:
            st = call_js_asset(cdp, "locator.js", args={"action": "notice_modal_ready"}) or {}
        except Exception:
            st = {}
        cur_url = str(st.get("href") or "")
        if cdpmod.extract_aweme_id(cur_url) == want_aid and st.get("has_list") and int(st.get("items") or 0) > 0:
            comment_list_ready = True
            time.sleep(0.35)
            cdp.pump_events(0.25)
            if hasattr(net, "collect"):
                try:
                    net.collect(cdp)
                except Exception:
                    pass
            break

    cdp.pause_media()
    actual_aid = cdpmod.extract_aweme_id(cur_url)
    if actual_aid != want_aid or not comment_list_ready:
        return {
            "jumped": False,
            "reason": "modal_comment_list_not_ready" if actual_aid == want_aid else "notification_jump_aweme_mismatch",
            "url": cur_url,
            "actual_aweme_id": actual_aid,
            "checked_categories": checked_cats,
            "matched_category": matched_cat,
            "matched_notice_id": matched_card.get("nid") or "",
        }

    return {
        "jumped": True,
        "url": cur_url,
        "page_type": "modal" if "modal_id=" in cur_url else "work",
        "category": matched_cat,
        "checked_categories": checked_cats,
        "matched_notice_id": matched_card.get("nid") or "",
        "matched_cids": matched_card.get("cids") or [],
        "matched_author": matched_card.get("author") or "",
    }


__all__ = [
    "_trigger_notifications_panel",
    "_select_notifications_filter",
    "_read_notifications_dom_fallback",
    "_read_notifications_dom_online_map",
    "run_notifications",
    "_match_notice_card_for_comment",
    "_scan_notification_popover_cards",
    "_prepare_notification_card_click",
    "_scroll_notifications_popover",
    "jump_to_comment_via_notification",
    "NOTICE_CATEGORY_FILTER_LABELS",
]
