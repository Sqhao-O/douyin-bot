#!/usr/bin/env python3
"""douyin_bot.features.read.video — Video reader (chapters, captions, storyboard, mono audio, hot comments)."""
from __future__ import annotations

import argparse
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.js import call_js_asset
from .captions import extract_chapters_and_metadata, fetch_xhr_transcript
from .comments import extract_hot_comments
from .common import (
    AUDIO_MODES,
    DEFAULT_AUDIO_MAX_SEC,
    DEFAULT_MAX_FRAMES,
    DEFAULT_OUT_DIR,
    DEFAULT_READ_TIMEOUT,
    HARD_MAX_AUDIO_SEC,
    HARD_MAX_FRAMES,
    STORYBOARD_MODES,
    STORYBOARD_TARGET_MAX_BYTES,
    CDPClient,
    NetworkCapture,
    ReadBudget,
    _budget_from_args,
    _maybe_capture_read_diag,
    cdpmod,
    check_safety,
    classify_work_type,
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
from .media import (
    _browser_seek_and_check,
    _build_video_storyboard,
    _collect_audio_urls,
    _collect_play_urls,
    _empty_audio_info,
    _ffmpeg_extract_audio,
    _ffmpeg_extract_frame,
    plan_video_timestamps,
)


def _extract_work_stats(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    from .aweme import _extract_work_stats as _fn
    return _fn(*args, **kwargs)


def _summarize_detect_info(info: Dict[str, Any]) -> Dict[str, Any]:
    from .aweme import _summarize_detect_info as _fn
    return _fn(info)


def _read_video_on_page(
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
    explicit_frames = int(getattr(args, "frames", 0))
    max_frames = int(getattr(args, "max_frames", DEFAULT_MAX_FRAMES))
    storyboard_mode = str(getattr(args, "storyboard", "off") or "off")
    audio_mode = str(getattr(args, "audio", "off") or "off")
    audio_max_sec = int(getattr(args, "audio_max_sec", DEFAULT_AUDIO_MAX_SEC) or DEFAULT_AUDIO_MAX_SEC)

    # Wait for video metadata / readyState >= 2, early-exiting immediately on /note/ or /article/ redirect!
    ready = False
    redirect_kind: Optional[str] = None
    hydrate_wait = budget.cap_timeout(12.0)
    deadline = time.time() + hydrate_wait
    while time.time() < deadline and not budget.expired():
        cdp.pump_events(0.25)
        net.collect(cdp)
        v_probe = call_js_asset(
            cdp,
            "media_probe.js",
            args={"action": "video_hydrate"},
            prefer_eval_for_stub=True,
        ) or {}
        cur_u = v_probe.get("url") or ""
        uk = infer_url_kind(cur_u)
        if uk in ("note", "article"):
            redirect_kind = uk
            break
        if v_probe.get("vOk"):
            ready = True
            break
        budget.maybe_heartbeat("hydrate_video", f"ready={v_probe.get('vOk')}")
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

    if safety["captcha_detected"] or safety["login_expired"]:
        err = "captcha_detected" if safety["captcha_detected"] else "login_expired"
        log_safety_event(err, f"read-video url={actual_url}")
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "video",
            "url": actual_url,
            "title": "",
            "author": "",
            "duration": 0.0,
            "frames": [],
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
            "type": "video",
            "url": actual_url,
            "title": "",
            "author": "",
            "duration": 0.0,
            "frames": [],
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
            "type": "video",
            "url": actual_url,
            "title": "",
            "author": "",
            "duration": 0.0,
            "frames": [],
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
            "type": "video",
            "url": actual_url,
            "title": "",
            "author": "",
            "duration": 0.0,
            "frames": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["redirected_to_article"],
            "captcha_detected": False,
            "error": "redirected_to_article_use_read_article",
            "parked": not keep_page,
        }, 4

    if redirect_kind == "note" or "/note/" in actual_url or "/slides/" in actual_url:
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "video",
            "url": actual_url,
            "title": "",
            "author": "",
            "duration": 0.0,
            "frames": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["redirected_to_note"],
            "captcha_detected": False,
            "error": "redirected_to_note_use_read_note",
            "parked": not keep_page,
        }, 4

    playback_info = read_and_stop_playback(cdp)

    if detail_obj is None:
        detail_obj = net.find_detail(actual_id)

    dom_video = call_js_asset(
        cdp,
        "locator.js",
        args={"action": "video_dom_meta"},
        prefer_eval_for_stub=True,
    ) or {}

    duration_dom = float(dom_video.get("duration") or 0.0)
    duration_xhr = 0.0
    if detail_obj:
        dms = detail_obj.get("duration") or (detail_obj.get("video") or {}).get("duration") or 0
        if dms > 0:
            duration_xhr = round(float(dms) / 1000.0, 2)
    duration = round(duration_dom if duration_dom > 0 else duration_xhr, 2)

    if detail_obj and (detail_obj.get("desc") or "").strip():
        title = detail_obj["desc"].strip()
    elif (dom_video.get("desc") or "").strip():
        title = dom_video["desc"].strip()
    else:
        title = re.sub(r"\s*-\s*抖音\s*$", "", dom_video.get("page_title") or "").strip()
    title = cdpmod.sanitize_surrogates(title)

    if detail_obj and ((detail_obj.get("author") or {}).get("nickname") or "").strip():
        author = detail_obj["author"]["nickname"].strip()
    else:
        author = (dom_video.get("author") or "").strip()
    author = cdpmod.sanitize_surrogates(author)

    play_urls = _collect_play_urls(detail_obj, dom_video)
    user_agent = dom_video.get("ua") or "Mozilla/5.0"

    cleanup_info = prepare_out_dir(
        out_dir,
        work_prefix=f"video_{actual_id or 'unknown'}",
        fixed_names=fixed_names,
        clean_before=clean_before,
        no_cleanup=no_cleanup,
    )

    frames: List[Dict[str, Any]] = []
    missing: List[Any] = []
    frame_policy: Dict[str, Any] = {}
    ffmpeg_fallback_used = 0

    if duration <= 0:
        missing.append("duration_unknown")
    else:
        plan, frame_policy = plan_video_timestamps(
            duration,
            explicit_frames=explicit_frames,
            max_frames=max_frames,
        )
        if not budget.expired():
            cdpmod.reset_page_scroll_top(cdp)
            time.sleep(0.15)
            cdp.bring_to_front()

        prev_grid: Optional[List[int]] = None
        for item in plan:
            if budget.expired():
                break
            cur_url = cdp.eval_js("location.href") or ""
            if expected_id and extract_aweme_id(cur_url) not in (None, expected_id):
                drifted = True
                missing.append(f"frame_{item['index']}@{item['timestamp_sec']}s_drifted")
                break

            fname = (
                f"frame_{item['index']:02d}.jpg"
                if fixed_names
                else f"video_{actual_id}_{item['index']:02d}.jpg"
            )
            out_path = out_dir / fname

            seek_res = _browser_seek_and_check(
                cdp,
                item["timestamp_sec"],
                prev_grid=prev_grid,
                timeout=budget.cap_timeout(14.0, floor_s=2.0),
            )
            luma = seek_res.get("luma_mean")
            nz = seek_res.get("non_zero_pct")
            looks_black = (luma is not None and nz is not None and luma < 3.0 and nz < 2.0)
            stale_frame = bool(seek_res.get("stale_frame"))

            frame_entry: Optional[Dict[str, Any]] = None
            if seek_res.get("ok") and not looks_black and not stale_frame:
                shot_clip = seek_res.get("rect") if clip_mode == "player" else None
                shot = cdp.capture_jpeg(out_path, quality=quality, clip=shot_clip)
                if shot["bytes"] >= 2048:
                    if seek_res.get("grid"):
                        prev_grid = seek_res["grid"]
                    frame_entry = {
                        "index": item["index"],
                        "segment": item["segment"],
                        "timestamp_sec": seek_res.get("actual_t", item["timestamp_sec"]),
                        "target_timestamp_sec": item["timestamp_sec"],
                        "ratio": item["ratio"],
                        "screenshot_path": shot["screenshot_path"],
                        "bytes": shot["bytes"],
                        "sha256": shot["sha256"],
                        "method": "browser_seek",
                        "luma_mean": luma,
                        "non_zero_pct": nz,
                    }

            if frame_entry is None and play_urls and not budget.expired():
                ff = _ffmpeg_extract_frame(
                    play_urls,
                    item["timestamp_sec"],
                    out_path,
                    user_agent,
                    timeout=budget.cap_timeout(16.0, floor_s=2.0),
                )
                if ff:
                    ffmpeg_fallback_used += 1
                    fb_reason = "black_frame" if looks_black else ("stale_browser_frame" if stale_frame else "seek_failed")
                    frame_entry = {
                        "index": item["index"],
                        "segment": item["segment"],
                        "timestamp_sec": item["timestamp_sec"],
                        "target_timestamp_sec": item["timestamp_sec"],
                        "ratio": item["ratio"],
                        "screenshot_path": ff["screenshot_path"],
                        "bytes": ff["bytes"],
                        "sha256": ff["sha256"],
                        "method": "ffmpeg",
                        "fallback_reason": fb_reason,
                    }

            if frame_entry is None and seek_res.get("ok") and not looks_black and stale_frame:
                shot_clip = seek_res.get("rect") if clip_mode == "player" else None
                shot = cdp.capture_jpeg(out_path, quality=quality, clip=shot_clip)
                if shot["bytes"] >= 2048:
                    frame_entry = {
                        "index": item["index"],
                        "segment": item["segment"],
                        "timestamp_sec": seek_res.get("actual_t", item["timestamp_sec"]),
                        "target_timestamp_sec": item["timestamp_sec"],
                        "ratio": item["ratio"],
                        "screenshot_path": shot["screenshot_path"],
                        "bytes": shot["bytes"],
                        "sha256": shot["sha256"],
                        "method": "browser_seek",
                        "luma_mean": luma,
                        "non_zero_pct": nz,
                        "visually_unchanged": True,
                    }

            if frame_entry is not None:
                frames.append(frame_entry)
            else:
                reason = "black_frame" if looks_black else (seek_res.get("reason") or "seek_failed")
                missing.append(f"frame_{item['index']}@{item['timestamp_sec']}s({reason})")
            budget.maybe_heartbeat("read_video", f"frames={len(frames)}/{len(plan)}")

    # Step 3: Scroll to hydrate comments if time remains
    if not budget.expired():
        cdpmod.scroll_to_comment_section(cdp)
        deadline_c = time.time() + budget.cap_timeout(3.5)
        while time.time() < deadline_c and not budget.expired():
            cdp.pump_events(0.25)
            net.collect(cdp)
            c_ready = call_js_asset(cdp, "media_probe.js", args={"action": "comment_list_ready"})
            if c_ready:
                break

    hot_comments, comments_meta = extract_hot_comments(
        cdp, net, actual_id, limit=comments_limit, detail_obj=detail_obj
    )

    post_safety = check_safety(cdp)
    if post_safety["captcha_detected"]:
        log_safety_event("captcha_detected", f"read-video-post url={actual_url}")
        missing.append("captcha_detected")
    if drifted:
        missing.append("url_drifted_mid_read")
    if budget.timed_out:
        missing.append("timeout_exceeded")

    planned_n = int(frame_policy.get("planned") or 0)
    covered_segments = {f["segment"] for f in frames}
    required_segments = {"start", "middle", "end"} if planned_n >= 3 else set()
    if required_segments and not required_segments.issubset(covered_segments):
        for seg in sorted(required_segments - covered_segments):
            missing.append(f"missing_segment_{seg}")

    read_complete = (
        duration > 0
        and planned_n > 0
        and len(frames) == planned_n
        and len(missing) == 0
        and not drifted
        and not post_safety["captcha_detected"]
        and not budget.timed_out
    )

    if detail_obj is None:
        detail_obj = net.find_detail(actual_id)
    work_stats = _extract_work_stats(detail_obj, comments_meta=comments_meta)

    # Phase 3.1: XHR native captions & Douyin CN chapter/summary metadata (zero-audio-transfer first)
    chapter_meta = extract_chapters_and_metadata(detail_obj)
    transcript = fetch_xhr_transcript(detail_obj, user_agent=user_agent, budget=budget)

    # Phase 3.2: Optional compact storyboard grid stitching via ffmpeg tile
    storyboard_info: Dict[str, Any] = {"path": None, "grid": None, "bytes": 0}
    if storyboard_mode != "off" and len(frames) >= 2 and not budget.expired():
        storyboard_info = _build_video_storyboard(
            frames,
            out_dir=out_dir,
            aweme_id=actual_id or "unknown",
            mode=storyboard_mode,
            budget=budget,
        )
        budget.maybe_heartbeat("read_video_storyboard", f"grid={storyboard_info.get('grid')}")

    # Phase 3.3: On-demand tiny mono 16kHz 24kbps audio track extraction
    if audio_mode == "off":
        audio_info = _empty_audio_info("off")
    elif (
        audio_mode == "auto"
        and transcript.get("source") == "xhr_caption"
        and bool((transcript.get("text") or "").strip())
    ):
        audio_info = _empty_audio_info("xhr_caption_present")
    elif budget.expired():
        audio_info = _empty_audio_info("timeout_exceeded")
    else:
        audio_candidates = _collect_audio_urls(detail_obj, dom_video)
        if not audio_candidates:
            audio_info = _empty_audio_info("no_audio_urls")
        else:
            budget.maybe_heartbeat("read_video_audio", f"candidates={len(audio_candidates)}")
            audio_info = _ffmpeg_extract_audio(
                audio_candidates,
                out_dir=out_dir,
                aweme_id=actual_id or "unknown",
                user_agent=user_agent,
                max_sec=audio_max_sec,
                duration_hint=duration,
                budget=budget,
            )

    video_meta: Dict[str, Any] = {
        "elapsed_ms": round((time.time() - t0) * 1000, 1),
        "video_ready": ready,
        "resolution": [dom_video.get("vw", 0), dom_video.get("vh", 0)],
        "clip_mode": clip_mode,
        "play_urls_found": len(play_urls),
        "ffmpeg_fallback_used": ffmpeg_fallback_used,
        "playback": playback_info,
        "comments_meta": comments_meta,
        "cleanup": cleanup_info,
        "detect": _summarize_detect_info(detect_info),
        "heartbeats_emitted": budget.heartbeat_count,
        "chapter_source": chapter_meta["chapter_source"],
        "storyboard_mode": storyboard_mode,
        "audio_mode": audio_mode,
    }
    if storyboard_info.get("error"):
        video_meta["storyboard_error"] = storyboard_info["error"]

    result = {
        "ok": read_complete,
        "aweme_id": actual_id,
        "type": "video",
        "url": actual_url,
        "title": title,
        "author": author,
        "author_sec_uid": work_stats["author_sec_uid"],
        "author_unique_id": work_stats["author_unique_id"],
        "author_follower_count": work_stats["author_follower_count"],
        "create_time": work_stats["create_time"],
        "create_time_ts": work_stats["create_time_ts"],
        "digg_count": work_stats["digg_count"],
        "comment_count": work_stats["comment_count"],
        "collect_count": work_stats["collect_count"],
        "share_count": work_stats["share_count"],
        "duration": duration,
        "frame_count": len(frames),
        "frame_policy": frame_policy,
        "frames": frames,
        "storyboard_path": storyboard_info["path"],
        "storyboard_grid": storyboard_info["grid"],
        "storyboard_bytes": storyboard_info["bytes"],
        "transcript": transcript,
        "chapter_abstract": chapter_meta["chapter_abstract"],
        "chapters": chapter_meta["chapters"],
        "caption": chapter_meta["caption"],
        "sticker_texts": chapter_meta["sticker_texts"],
        "audio": audio_info,
        "hot_comments": hot_comments,
        "read_complete": read_complete,
        "timed_out": budget.timed_out,
        "missing": missing,
        "captcha_detected": post_safety["captcha_detected"],
        "drifted": drifted,
        "out_dir": str(out_dir),
        "parked": not keep_page,
        "meta": video_meta,
    }
    from .aweme import _attach_author_user_ctx
    _attach_author_user_ctx(result, detail_obj=detail_obj)
    exit_code = 3 if post_safety["captcha_detected"] else (0 if read_complete else 4)
    if not read_complete and not budget.timed_out and not post_safety["captcha_detected"] and not drifted:
        result.update(
            _maybe_capture_read_diag(
                cdp,
                "read_video_incomplete",
                out_dir=out_dir,
                hint={"aweme_id": actual_id, "missing": missing[:5]},
            )
        )
    return result, exit_code


def run_read_video(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    budget = _budget_from_args(args, DEFAULT_READ_TIMEOUT)
    try:
        target_url, expected_id = resolve_target(args.target, "video")
    except ValueError as e:
        return {"ok": False, "type": "video", "error": str(e), "read_complete": False, "timed_out": False, "missing": ["invalid_target"]}, 2

    work_tab = get_work_tab()
    if is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = NetworkCapture()
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.call("Page.navigate", {"url": target_url}, timeout=budget.cap_timeout(20.0, floor_s=3.0))
        return _read_video_on_page(cdp, net, args, target_url, expected_id, budget, t0)
    finally:
        if not getattr(args, "keep_page", False):
            park_work_and_refocus_chat(cdp, work_tab.get("id", ""))
        cdp.close()


__all__ = [
    "_read_video_on_page",
    "run_read_video",
]
