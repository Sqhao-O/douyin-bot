#!/usr/bin/env python3
"""douyin_bot.features.read.note — Note/slides carousel reader with redirect guards & comment tabs."""
from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.js import call_js_asset
from .comments import extract_hot_comments
from .common import (
    DEFAULT_OUT_DIR,
    DEFAULT_READ_TIMEOUT,
    CDPClient,
    NetworkCapture,
    ReadBudget,
    _budget_from_args,
    _call_js_asset_retry,
    _eval_js_retry,
    _maybe_capture_read_diag,
    cdpmod,
    check_safety,
    extract_aweme_id,
    get_work_tab,
    infer_url_kind,
    is_chat_url,
    log_safety_event,
    park_work_and_refocus_chat,
    parse_cn_count_text,
    prepare_out_dir,
    read_and_stop_playback,
    resolve_target,
)


def _get_note_carousel_state(cdp: CDPClient) -> Dict[str, Any]:
    return call_js_asset(cdp, "media_probe.js", args={"action": "note_carousel_state"}) or {"has_pc": False}


def _wait_slide_settled(cdp: CDPClient, expected_cur: Optional[int] = None, timeout: float = 2.5) -> Dict[str, Any]:
    deadline = time.time() + max(0.2, timeout)
    last_rect = None
    stable_ticks = 0
    state: Dict[str, Any] = {}
    while time.time() < deadline:
        state = _get_note_carousel_state(cdp)
        c = state.get("counter")
        img = state.get("active_img")
        cur_ok = (expected_cur is None) or (c and c.get("cur") == expected_cur)
        img_ok = bool(img and img.get("complete") and (img.get("natW") or 0) > 0)
        if cur_ok and img_ok:
            cur_rect = tuple(img.get("rect") or [])
            if cur_rect == last_rect:
                stable_ticks += 1
                if stable_ticks >= 2:
                    return state
            else:
                last_rect = cur_rect
                stable_ticks = 0
        time.sleep(0.12)
    return state


def _flip_note_slide(cdp: CDPClient, direction: str, cur_before: int) -> Tuple[bool, str, Dict[str, Any]]:
    """Flip carousel slide ('next' or 'prev') and verify counter actually changed."""
    state = _get_note_carousel_state(cdp)
    counter = state.get("counter") or {}
    rect_key = "next_rect" if direction == "next" else "prev_rect"
    arrow_rect = counter.get(rect_key)

    def _poll_changed(wait_s: float = 1.2) -> Tuple[bool, Dict[str, Any]]:
        dl = time.time() + wait_s
        st = state
        while time.time() < dl:
            time.sleep(0.12)
            st = _get_note_carousel_state(cdp)
            c = st.get("counter")
            if c and c.get("cur") != cur_before:
                return True, st
        return False, st

    if arrow_rect and arrow_rect[2] > 4 and arrow_rect[3] > 4:
        cx = arrow_rect[0] + arrow_rect[2] / 2.0
        cy = arrow_rect[1] + arrow_rect[3] / 2.0
        cdp.click_point(cx, cy)
        ok, st = _poll_changed(1.2)
        if ok:
            return True, f"cdp_click_{direction}", st

    st_mid = _get_note_carousel_state(cdp)
    if (st_mid.get("counter") or {}).get("cur") not in (None, cur_before):
        return True, f"cdp_click_late_{direction}", st_mid

    child_idx = 2 if direction == "next" else 0
    js_clicked = call_js_asset(
        cdp,
        "media_probe.js",
        args={"action": "note_flip_slide", "child_idx": child_idx},
    )
    if js_clicked:
        ok, st = _poll_changed(1.0)
        if ok:
            return True, f"js_click_{direction}", st

    try:
        call_js_asset(cdp, "page_probe.js", args={"action": "blur_active", "editable_only": True})
    except Exception:
        pass
    if direction == "next":
        cdp.press_key("ArrowRight", "ArrowRight", 39)
    else:
        cdp.press_key("ArrowLeft", "ArrowLeft", 37)
    ok, st = _poll_changed(1.2)
    if ok:
        return True, f"key_{direction}", st

    return False, f"stuck_{direction}", st


def _extract_note_meta(cdp: CDPClient) -> Dict[str, Any]:
    meta = call_js_asset(cdp, "media_probe.js", args={"action": "note_meta", "desc_only": False}) or {}

    if meta.get("expanded"):
        time.sleep(0.25)
        desc2 = call_js_asset(cdp, "media_probe.js", args={"action": "note_meta", "desc_only": True})
        if desc2:
            meta["desc"] = desc2

    desc = (meta.get("desc") or "").strip()
    desc_lines = [ln.strip() for ln in desc.splitlines() if ln.strip()]
    publish_time = ""
    cleaned_lines = []
    for ln in desc_lines:
        if ln.startswith("发布时间"):
            publish_time = ln
            continue
        if ln in ("展开", "收起"):
            continue
        cleaned_lines.append(ln)
    title_text = "\n".join(cleaned_lines).strip()
    if title_text.endswith(("展开", "收起")):
        title_text = re.sub(r"(?:\.\.\.|…)?\s*(?:展开|收起)$", "", title_text).strip()
    if not title_text:
        title_text = re.sub(r"\s*-\s*抖音\s*$", "", meta.get("page_title") or "").strip()

    return {
        "title": cdpmod.sanitize_surrogates(title_text),
        "author": cdpmod.sanitize_surrogates((meta.get("author") or "").strip()),
        "publish_time": cdpmod.sanitize_surrogates(publish_time),
    }


def _open_note_comments_tab(
    cdp: CDPClient,
    net: NetworkCapture,
    budget: Optional[ReadBudget] = None,
) -> Dict[str, Any]:
    """
    Open the right-sidebar '评论(N)' tab on /note/ pages.
    Live DOM: right panel defaults to '相关推荐', comment tab is a plain <div> (no role/data-e2e)
    matching /^评论(?:\\(?\\d+(?:\\.\\d+)?[万wW]?\\)?)?$/, and /note/ has TWO [data-e2e="comment-list"]
    copies (Copy 0 = hidden 0x0, Copy 1 = visible right-sidebar scrollable list).
    """
    find_wait = budget.cap_timeout(9.0, floor_s=0.4) if budget else 9.0
    find_dl = time.time() + find_wait
    res: Dict[str, Any] = {"clicked": False, "reason": "tab_not_found"}

    while time.time() < find_dl and not (budget and budget.expired()):
        cdp.pump_events(0.20)
        net.collect(cdp)
        if budget:
            budget.maybe_heartbeat("note_comment_tab", "waiting_for_tab")
        try:
            res = _call_js_asset_retry(
                cdp,
                "locator.js",
                args={"action": "note_click_comment_tab", "mode": "read"},
                prefer_eval_for_stub=True,
            ) or {"clicked": False, "reason": "tab_not_found"}
        except Exception as e:
            if cdpmod.is_transient_nav_error(e):
                time.sleep(0.25)
                continue
            res = {"clicked": False, "reason": f"eval_error:{str(e)[:80]}"}
            break

        if res.get("label"):
            ui_cnt = parse_cn_count_text(res["label"])
            if ui_cnt is not None:
                res["ui_comment_count"] = ui_cnt

        if res.get("clicked") or res.get("already_open"):
            break

    if res.get("clicked"):
        wait_s = budget.cap_timeout(3.5) if budget else 3.5
        deadline = time.time() + wait_s
        retried_cdp_click = False
        t_clicked = time.time()
        while time.time() < deadline and not (budget and budget.expired()):
            cdp.pump_events(0.25)
            net.collect(cdp)
            try:
                vis_count = _call_js_asset_retry(
                    cdp,
                    "media_probe.js",
                    args={"action": "comment_list_ready", "min_w": 100, "min_h": 100, "count_mode": True, "include_restricted": True},
                    prefer_eval_for_stub=True,
                )
            except Exception:
                vis_count = -1
            if isinstance(vis_count, int) and vis_count >= 0:
                res["visible_comment_count"] = vis_count
                break
            if not retried_cdp_click and (time.time() - t_clicked) >= 0.4 and res.get("x") and res.get("y"):
                retried_cdp_click = True
                try:
                    cdp.click_point(float(res["x"]), float(res["y"]))
                    res["cdp_click_fallback"] = True
                except Exception:
                    pass
    return res


def _extract_work_stats(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    from .aweme import _extract_work_stats as _fn
    return _fn(*args, **kwargs)


def _summarize_detect_info(info: Dict[str, Any]) -> Dict[str, Any]:
    from .aweme import _summarize_detect_info as _fn
    return _fn(info)


def _read_note_on_page(
    cdp: CDPClient,
    net: NetworkCapture,
    args: argparse.Namespace,
    target_url: str,
    expected_id: Optional[str],
    budget: ReadBudget,
    t0: float,
    detail_obj: Optional[Dict[str, Any]] = None,
    detect_info: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], int]:
    out_dir = Path(getattr(args, "out_dir", DEFAULT_OUT_DIR))
    keep_page = bool(getattr(args, "keep_page", False))
    comments_limit = int(getattr(args, "comments_limit", 10))
    quality = int(getattr(args, "quality", 82))
    clip_mode = getattr(args, "clip", "player")
    fixed_names = bool(getattr(args, "fixed_names", False))
    clean_before = bool(getattr(args, "clean_before", False))
    no_cleanup = bool(getattr(args, "no_cleanup", False))

    # Wait for player-container hydration (images + controls), early-exiting on redirect/safety/timeout
    hydrated = False
    hydrate_wait = budget.cap_timeout(12.0)
    deadline = time.time() + hydrate_wait
    redirect_kind: Optional[str] = None
    while time.time() < deadline and not budget.expired():
        cdp.pump_events(0.25)
        net.drain(cdp)
        probe = call_js_asset(
            cdp,
            "media_probe.js",
            args={"action": "note_hydrate"},
            prefer_eval_for_stub=True,
        ) or {}
        cur_u = probe.get("url") or ""
        uk = infer_url_kind(cur_u)
        if uk in ("article", "video"):
            redirect_kind = uk
            break
        if probe.get("hasImg") and probe.get("hasCtrl"):
            hydrated = True
            break
        budget.maybe_heartbeat("hydrate_note", f"img={probe.get('hasImg')} ctrl={probe.get('hasCtrl')}")
        if time.time() - t0 > 2.5:
            early = check_safety(cdp)
            if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                break

    if not budget.expired():
        time.sleep(0.35)
    net.collect(cdp)

    safety = check_safety(cdp)
    actual_url = safety["url"] or target_url
    actual_id = extract_aweme_id(actual_url) or expected_id or ""
    if detail_obj is None:
        detail_obj = net.find_detail(actual_id)

    if safety["captcha_detected"] or safety["login_expired"]:
        err = "captcha_detected" if safety["captcha_detected"] else "login_expired"
        log_safety_event(err, f"read-note url={actual_url}")
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": "",
            "author": "",
            "image_count": 0,
            "images": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": [err],
            "captcha_detected": safety["captcha_detected"],
            "login_expired": safety["login_expired"],
            "error": err,
            "parked": not keep_page,
        }, 3

    if safety["unavailable"]:
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": "",
            "author": "",
            "image_count": 0,
            "images": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["work_unavailable"],
            "captcha_detected": False,
            "error": "work_unavailable",
            "parked": not keep_page,
        }, 4

    drifted = bool(expected_id and actual_id and actual_id != expected_id)
    if drifted:
        return {
            "ok": False,
            "aweme_id": expected_id,
            "actual_aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": "",
            "author": "",
            "image_count": 0,
            "images": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["url_drifted"],
            "drifted": True,
            "captcha_detected": False,
            "error": "url_drifted",
            "parked": not keep_page,
        }, 4

    if redirect_kind == "article" or "/article/" in actual_url:
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": "",
            "author": "",
            "image_count": 0,
            "images": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["redirected_to_article"],
            "captcha_detected": False,
            "error": "redirected_to_article_use_read_article",
            "parked": not keep_page,
        }, 4

    if (redirect_kind == "video" or "/video/" in actual_url) and "/note/" not in actual_url:
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": "",
            "author": "",
            "image_count": 0,
            "images": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["redirected_to_video"],
            "captcha_detected": False,
            "error": "redirected_to_video_use_read_video",
            "parked": not keep_page,
        }, 4

    if budget.expired():
        meta = _extract_note_meta(cdp)
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": meta["title"],
            "author": meta["author"],
            "image_count": 0,
            "images": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": True,
            "missing": ["timeout_exceeded"],
            "captcha_detected": False,
            "drifted": False,
            "out_dir": str(out_dir),
            "parked": not keep_page,
            "meta": {"elapsed_ms": round((time.time() - t0) * 1000, 1), "hydrated": hydrated, "detect": _summarize_detect_info(detect_info)},
        }, 4

    # Step 1: Read playback state FIRST, then pause & prevent auto-advance
    playback_info = read_and_stop_playback(cdp)
    if not budget.expired():
        time.sleep(0.35)
        st_check = _get_note_carousel_state(cdp)
        time.sleep(0.40)
        st_check2 = _get_note_carousel_state(cdp)
        c1 = (st_check.get("counter") or {}).get("cur")
        c2 = (st_check2.get("counter") or {}).get("cur")
        if c1 and c2 and c1 != c2:
            playback_info["auto_advance_retry"] = read_and_stop_playback(cdp)

    cleanup_info = prepare_out_dir(
        out_dir,
        work_prefix=f"note_{actual_id or 'unknown'}",
        fixed_names=fixed_names,
        clean_before=clean_before,
        no_cleanup=no_cleanup,
    )

    # Step 2: Determine image_count (x/y)
    state = _wait_slide_settled(cdp, timeout=budget.cap_timeout(2.5, floor_s=0.3))
    counter = state.get("counter")
    single_image_mode = False
    if counter and counter.get("total", 0) >= 1:
        total = int(counter["total"])
        cur = int(counter["cur"])
    elif state.get("active_img") and state.get("unique_img_count", 0) == 1:
        total = 1
        cur = 1
        single_image_mode = True
    else:
        meta = _extract_note_meta(cdp)
        missing_list = ["timeout_exceeded"] if budget.timed_out else ["image_count_unreadable"]
        diag = (
            {}
            if budget.timed_out
            else _maybe_capture_read_diag(
                cdp, "read_note_dom", out_dir=out_dir, hint={"aweme_id": actual_id, "missing": missing_list}
            )
        )
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": meta["title"],
            "author": meta["author"],
            "image_count": 0,
            "images": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": missing_list,
            "captcha_detected": False,
            "drifted": False,
            "parked": not keep_page,
            **diag,
            "meta": {"hydrated": hydrated, "playback": playback_info, "detect": _summarize_detect_info(detect_info)},
        }, 4

    # Step 3: Rewind back to slide 1 if page auto-advanced before pausing
    rewind_steps = 0
    if not single_image_mode and cur > 1 and total > 1:
        for _ in range(total + 1):
            if cur == 1 or budget.expired():
                break
            moved, _, st_after = _flip_note_slide(cdp, "prev", cur)
            rewind_steps += 1
            if not moved:
                break
            c_after = st_after.get("counter") or {}
            cur = int(c_after.get("cur") or cur)
            budget.maybe_heartbeat("note_rewind", f"cur={cur}/{total}")
        if not budget.expired():
            state = _wait_slide_settled(cdp, expected_cur=cur, timeout=budget.cap_timeout(2.0, floor_s=0.2))

    # Step 4: Walk & screenshot every slide 1..total with strict index verification
    captured: Dict[int, Dict[str, Any]] = {}
    flip_log: List[Dict[str, Any]] = []
    consecutive_stuck = 0
    max_steps = max(2, total * 2 + 2)

    for _step in range(max_steps):
        if budget.expired():
            break
        cur_url = cdp.eval_js("location.href") or ""
        if expected_id and extract_aweme_id(cur_url) not in (None, expected_id):
            drifted = True
            break

        state = _wait_slide_settled(cdp, timeout=budget.cap_timeout(2.0, floor_s=0.2))
        if single_image_mode:
            cur_idx = 1
        else:
            c = state.get("counter")
            if not c:
                break
            cur_idx = int(c["cur"])

        if 1 <= cur_idx <= total and cur_idx not in captured:
            cdp.bring_to_front()
            time.sleep(0.08)
            fname = f"slide_{cur_idx:02d}.jpg" if fixed_names else f"note_{actual_id}_{cur_idx:02d}.jpg"
            shot_clip = state.get("pc_rect") if clip_mode == "player" else None
            shot = cdp.capture_jpeg(out_dir / fname, quality=quality, clip=shot_clip)
            active_img = state.get("active_img") or {}
            captured[cur_idx] = {
                "index": cur_idx,
                "screenshot_path": shot["screenshot_path"],
                "bytes": shot["bytes"],
                "sha256": shot["sha256"],
                "image_url": (active_img.get("src") or "")[:180],
                "natural_size": [active_img.get("natW", 0), active_img.get("natH", 0)],
            }
            budget.maybe_heartbeat("read_note", f"slides={len(captured)}/{total}")

        if len(captured) >= total or single_image_mode or budget.expired():
            break

        remaining = [i for i in range(1, total + 1) if i not in captured]
        want_next = any(i > cur_idx for i in remaining)
        direction = "next" if want_next else "prev"
        moved, method, st_after = _flip_note_slide(cdp, direction, cur_idx)
        new_cur = int(((st_after.get("counter") or {}).get("cur")) or cur_idx)
        flip_log.append({"from": cur_idx, "dir": direction, "moved": moved, "to": new_cur, "method": method})
        if not moved:
            alt_dir = "prev" if direction == "next" else "next"
            moved2, method2, st_after2 = _flip_note_slide(cdp, alt_dir, cur_idx)
            new_cur2 = int(((st_after2.get("counter") or {}).get("cur")) or cur_idx)
            flip_log.append({"from": cur_idx, "dir": alt_dir, "moved": moved2, "to": new_cur2, "method": method2})
            if not moved2:
                consecutive_stuck += 1
                if consecutive_stuck >= 2:
                    break
            else:
                consecutive_stuck = 0
        else:
            consecutive_stuck = 0

    # Step 5: Extract title, author, and hot comments
    meta = _extract_note_meta(cdp)
    tab_info: Dict[str, Any] = {}
    if not budget.expired():
        tab_info = _open_note_comments_tab(cdp, net, budget=budget)
    hot_comments, comments_meta = extract_hot_comments(
        cdp, net, actual_id, limit=comments_limit, detail_obj=detail_obj
    )

    post_safety = check_safety(cdp)
    if post_safety["captcha_detected"]:
        log_safety_event("captcha_detected", f"read-note-post url={actual_url}")

    # Step 6: Strict completeness validation
    images_sorted = [captured[i] for i in sorted(captured.keys())]
    missing: List[Any] = [i for i in range(1, total + 1) if i not in captured]
    warnings: List[str] = []

    for img_entry in images_sorted:
        if img_entry["bytes"] < 2048:
            missing.append(f"slide_{img_entry['index']}_corrupt_screenshot")
    if total > 1 and len(images_sorted) == total:
        unique_hashes = {x["sha256"] for x in images_sorted}
        if len(unique_hashes) < len(images_sorted):
            warnings.append("duplicate_screenshot_hash_detected")
            seen_h: Dict[str, int] = {}
            for x in images_sorted:
                if x["sha256"] in seen_h:
                    missing.append(f"slide_{x['index']}_identical_to_{seen_h[x['sha256']]}")
                else:
                    seen_h[x["sha256"]] = x["index"]

    if drifted:
        missing.append("url_drifted_mid_read")
    if post_safety["captcha_detected"]:
        missing.append("captcha_detected")
    if budget.timed_out:
        missing.append("timeout_exceeded")

    read_complete = (
        total >= 1
        and len(images_sorted) == total
        and len(missing) == 0
        and not drifted
        and not post_safety["captcha_detected"]
        and not budget.timed_out
    )

    if detail_obj is None:
        detail_obj = net.find_detail(actual_id)
    work_stats = _extract_work_stats(
        detail_obj,
        publish_time_fallback=meta.get("publish_time") or "",
        comments_meta=comments_meta,
    )

    result = {
        "ok": read_complete,
        "aweme_id": actual_id,
        "type": "note",
        "url": actual_url,
        "title": meta["title"],
        "author": meta["author"],
        "author_sec_uid": work_stats["author_sec_uid"],
        "author_unique_id": work_stats["author_unique_id"],
        "author_follower_count": work_stats["author_follower_count"],
        "create_time": work_stats["create_time"],
        "create_time_ts": work_stats["create_time_ts"],
        "digg_count": work_stats["digg_count"],
        "comment_count": work_stats["comment_count"],
        "collect_count": work_stats["collect_count"],
        "share_count": work_stats["share_count"],
        "image_count": total,
        "images": images_sorted,
        "hot_comments": hot_comments,
        "read_complete": read_complete,
        "timed_out": budget.timed_out,
        "missing": missing,
        "captcha_detected": post_safety["captcha_detected"],
        "drifted": drifted,
        "out_dir": str(out_dir),
        "parked": not keep_page,
        "meta": {
            "elapsed_ms": round((time.time() - t0) * 1000, 1),
            "hydrated": hydrated,
            "single_image_mode": single_image_mode,
            "rewind_steps": rewind_steps,
            "clip_mode": clip_mode,
            "publish_time": meta["publish_time"],
            "playback": playback_info,
            "flip_log": flip_log,
            "comments_tab": tab_info,
            "comments_meta": comments_meta,
            "cleanup": cleanup_info,
            "warnings": warnings,
            "detect": _summarize_detect_info(detect_info),
            "heartbeats_emitted": budget.heartbeat_count,
        },
    }
    from .aweme import _attach_author_user_ctx
    _attach_author_user_ctx(result, detail_obj=detail_obj)
    exit_code = 3 if post_safety["captcha_detected"] else (0 if read_complete else 4)
    if not read_complete and not budget.timed_out and not post_safety["captcha_detected"] and not drifted:
        result.update(
            _maybe_capture_read_diag(
                cdp,
                "read_note_incomplete",
                out_dir=out_dir,
                hint={"aweme_id": actual_id, "missing": missing[:5]},
            )
        )
    return result, exit_code


def run_read_note(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    budget = _budget_from_args(args, DEFAULT_READ_TIMEOUT)
    try:
        target_url, expected_id = resolve_target(args.target, "note")
    except ValueError as e:
        return {"ok": False, "type": "note", "error": str(e), "read_complete": False, "timed_out": False, "missing": ["invalid_target"]}, 2

    work_tab = get_work_tab()
    if is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = NetworkCapture()
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.call("Page.navigate", {"url": target_url}, timeout=budget.cap_timeout(20.0, floor_s=3.0))
        return _read_note_on_page(cdp, net, args, target_url, expected_id, budget, t0)
    finally:
        if not getattr(args, "keep_page", False):
            park_work_and_refocus_chat(cdp, work_tab.get("id", ""))
        cdp.close()


__all__ = [
    "_get_note_carousel_state",
    "_wait_slide_settled",
    "_flip_note_slide",
    "_extract_note_meta",
    "_open_note_comments_tab",
    "_read_note_on_page",
    "run_read_note",
]
