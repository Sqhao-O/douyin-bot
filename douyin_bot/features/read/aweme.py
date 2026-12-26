#!/usr/bin/env python3
"""douyin_bot.features.read.aweme — Single-load auto-detection dispatcher & CLI registration."""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .article import _read_article_on_page
from .common import (
    AUDIO_MODES,
    AUTO_DETECT_MAX_WAIT,
    DEFAULT_AUDIO_MAX_SEC,
    DEFAULT_COMMENTS_TIMEOUT,
    DEFAULT_HEARTBEAT_INTERVAL,
    DEFAULT_LOCKFILE,
    DEFAULT_MAX_FRAMES,
    DEFAULT_OUT_DIR,
    DEFAULT_READ_TIMEOUT,
    HARD_MAX_FRAMES,
    LOCK_WRAPPER,
    STORYBOARD_MODES,
    STORYBOARD_TARGET_MAX_BYTES,
    CDPClient,
    NetworkCapture,
    ReadBudget,
    _budget_from_args,
    _maybe_capture_read_diag,
    _maybe_reexec_with_lock,
    _safe_int,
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
from .note import _read_note_on_page, run_read_note
from .replies import _read_comments_on_page, run_comments
from .video import _read_video_on_page, run_read_video
from douyin_bot.js import call_js_asset
from douyin_bot.runtime import user_index
from .article import run_read_article


def _probe_page_type_dom(cdp: CDPClient) -> Dict[str, Any]:
    return call_js_asset(
        cdp,
        "page_probe.js",
        args={"action": "page_type_dom"},
        prefer_eval_for_stub=True,
    ) or {}


def _attach_author_user_ctx(
    result: Dict[str, Any],
    *,
    detail_obj: Optional[Dict[str, Any]] = None,
    db_path: Optional[Any] = None,
) -> Dict[str, Any]:
    """Read-only O(1) lookup of indexed author (ZERO writes on read!)."""
    if not isinstance(result, dict):
        return result
    try:
        sec_uid = str(result.get("author_sec_uid") or "").strip()
        uid = ""
        if isinstance(detail_obj, dict) and isinstance(detail_obj.get("author"), dict):
            raw_uid = str(detail_obj["author"].get("uid") or "").strip()
            uid = "" if raw_uid == "0" else raw_uid
            if not sec_uid:
                sec_uid = str(detail_obj["author"].get("sec_uid") or "").strip()
        if not (uid or sec_uid):
            return result
        ctx = user_index.lookup_user_ctx(uid=uid, sec_uid=sec_uid, db_path=db_path)
        if ctx is not None:
            result["user_ctx"] = ctx
    except Exception:
        pass
    return result


def _summarize_detect_info(detect_info: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return a compact, JSON-safe summary of _detect_work_on_page (never leaks raw detail_obj)."""
    if not isinstance(detect_info, dict):
        return None
    return {
        "detected_type": detect_info.get("detected_type"),
        "reason": detect_info.get("reason"),
        "url": detect_info.get("url") or "",
        "aweme_id": detect_info.get("aweme_id") or "",
        "has_detail": isinstance(detect_info.get("detail_obj"), dict),
        "ticks": int(detect_info.get("ticks") or 0),
    }


def _extract_work_stats(
    detail_obj: Optional[Dict[str, Any]],
    publish_time_fallback: str = "",
    comments_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Extract compact top-level work stats, publish time, and author metadata from aweme/detail."""
    det = detail_obj if isinstance(detail_obj, dict) else {}
    stats = det.get("statistics") if isinstance(det.get("statistics"), dict) else {}
    author = det.get("author") if isinstance(det.get("author"), dict) else {}

    def _opt_int(val: Any) -> Optional[int]:
        if val is None or isinstance(val, bool):
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    digg_count = _opt_int(stats.get("digg_count"))
    comment_count = _opt_int(stats.get("comment_count"))
    if comment_count is None and isinstance(comments_meta, dict):
        comment_count = _opt_int(comments_meta.get("xhr_total"))
    collect_count = _opt_int(stats.get("collect_count"))
    share_count = _opt_int(stats.get("share_count"))

    create_time_ts = _safe_int(det.get("create_time"), 0)
    if create_time_ts > 0:
        create_time = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(create_time_ts))
    else:
        clean_pt = re.sub(r"^发布时间[:：]?\s*", "", str(publish_time_fallback or "").strip())
        create_time = cdpmod.sanitize_surrogates(clean_pt)

    author_sec_uid = str(author.get("sec_uid") or "")
    author_unique_id = cdpmod.sanitize_surrogates(
        str(author.get("unique_id") or author.get("short_id") or "").strip()
    )
    raw_fc = author.get("follower_count")
    if raw_fc is None:
        raw_fc = author.get("mplatform_followers_count")
    author_follower_count = _opt_int(raw_fc)

    return {
        "digg_count": digg_count,
        "comment_count": comment_count,
        "collect_count": collect_count,
        "share_count": share_count,
        "create_time": create_time,
        "create_time_ts": create_time_ts,
        "author_sec_uid": author_sec_uid,
        "author_unique_id": author_unique_id,
        "author_follower_count": author_follower_count,
    }


def _detect_work_on_page(
    cdp: CDPClient,
    net: NetworkCapture,
    expected_id: Optional[str],
    budget: ReadBudget,
    hint_kind: str = "auto",
) -> Dict[str, Any]:
    """
    Fast 1-3s single-load detection loop.
    Inspects location.href, captured aweme/detail XHR, and visible DOM simultaneously.
    Exits immediately on confident type detection, safety trigger, or budget expiration.
    """
    detect_wait = budget.cap_timeout(AUTO_DETECT_MAX_WAIT)
    deadline = time.time() + detect_wait
    detected_kind: Optional[str] = None
    reason = "pending"
    dom_probe: Dict[str, Any] = {}
    detail_obj: Optional[Dict[str, Any]] = None
    early_safety: Optional[Dict[str, Any]] = None
    ticks = 0

    while time.time() < deadline and not budget.expired():
        ticks += 1
        cdp.pump_events(0.20)
        net.collect(cdp)
        try:
            dom_probe = _probe_page_type_dom(cdp)
        except Exception as e:
            if cdpmod.is_transient_nav_error(e):
                time.sleep(0.15)
                continue
            dom_probe = {}

        cur_url = dom_probe.get("url") or ""
        cur_id = extract_aweme_id(cur_url) or expected_id or ""
        detail_obj = net.find_detail(cur_id)
        detected_kind, reason = classify_work_type(cur_url, detail_obj, dom_probe)

        budget.maybe_heartbeat("detect", f"kind={detected_kind or 'pending'} reason={reason}")

        # Avoid prematurely locking 'video' solely from a <video> element while page is still
        # redirecting (e.g. /video/<id> -> /note/<id> or /article/<id> with BGM/live-photo <video>).
        if detected_kind == "video" and reason == "dom_video" and detail_obj is None and dom_probe.get("ready_state") != "complete" and ticks < 5:
            detected_kind = None
            reason = "pending_redirect_settle"
            continue

        if detected_kind is not None:
            break

        # Fast-abort on captcha / login / unavailable after brief initial load
        if ticks >= 4 and ticks % 3 == 0:
            try:
                s = check_safety(cdp)
                if s["captcha_detected"] or s["login_expired"] or s["unavailable"]:
                    early_safety = s
                    break
            except Exception:
                pass

    net.collect(cdp)
    cur_url = dom_probe.get("url") or ""
    cur_id = extract_aweme_id(cur_url) or expected_id or ""
    if detail_obj is None:
        detail_obj = net.find_detail(cur_id)
    if detected_kind is None:
        detected_kind, reason = classify_work_type(cur_url, detail_obj, dom_probe)
    if detected_kind is None:
        fallback = infer_url_kind(cur_url) or (hint_kind if hint_kind in ("note", "video", "article") else "video")
        detected_kind = fallback
        reason = f"fallback_{fallback}"

    return {
        "detected_type": detected_kind,
        "reason": reason,
        "url": cur_url,
        "aweme_id": cur_id,
        "detail_obj": detail_obj,
        "dom_probe": dom_probe,
        "early_safety": early_safety,
        "ticks": ticks,
    }


def run_read_auto(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    """
    Single-load auto-detect reader (entry point for `douyin-ctl.py read`).
    - If --comments-only is set, delegates straight to fast `run_comments`.
    - Otherwise navigates ONCE, runs smart 1-3s detection on URL + aweme/detail XHR + DOM,
      and hands the SAME live page directly to note / video / article reader with zero reloads.
    """
    if getattr(args, "comments_only", False):
        return run_comments(args)

    kind = getattr(args, "kind", "auto")
    if kind == "note":
        return run_read_note(args)
    if kind == "video":
        return run_read_video(args)
    if kind == "article":
        return run_read_article(args)

    t0 = time.time()
    budget = _budget_from_args(args, DEFAULT_READ_TIMEOUT)
    try:
        target_url, expected_id = resolve_target(args.target, "auto")
    except ValueError as e:
        return {
            "ok": False, "type": "auto", "error": str(e),
            "read_complete": False, "timed_out": False, "missing": ["invalid_target"],
        }, 2

    work_tab = get_work_tab()
    if is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = NetworkCapture()
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.call("Page.navigate", {"url": target_url}, timeout=budget.cap_timeout(20.0, floor_s=3.0))

        detect_info = _detect_work_on_page(cdp, net, expected_id, budget, hint_kind="auto")
        detected_type = detect_info["detected_type"]
        detail_obj = detect_info["detail_obj"]

        if detected_type == "article":
            return _read_article_on_page(
                cdp, net, args, target_url, expected_id, budget, t0,
                detail_obj=detail_obj, detect_info=detect_info,
            )
        if detected_type == "note":
            return _read_note_on_page(
                cdp, net, args, target_url, expected_id, budget, t0,
                detail_obj=detail_obj, detect_info=detect_info,
            )
        return _read_video_on_page(
            cdp, net, args, target_url, expected_id, budget, t0,
            detail_obj=detail_obj, detect_info=detect_info,
        )
    finally:
        if not getattr(args, "keep_page", False):
            park_work_and_refocus_chat(cdp, work_tab.get("id", ""))
        cdp.close()


def _add_comments_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("target", help="作品 aweme_id 或完整 URL（/video/、/note/、/article/、v.douyin.com）")
    p.add_argument("--limit", type=int, default=20, help="最多提取顶层评论条数（默认 20）")
    p.add_argument("--with-replies", action="store_true", default=False, help="展开并采集楼中楼子回复（reply_count > 0）")
    p.add_argument("--max-reply-threads", type=int, default=5, help="--with-replies 最多展开的父评论条数（默认 5）")
    p.add_argument("--cid", default="", help="定向置顶定位指定评论 cid（热门作品沉底评论自动通过通知卡片直达）")
    p.add_argument("--insert-ids", dest="insert_ids", default="", help="通过服务端 insert_ids 参数 O(1) 定向置顶核验指定顶层评论 cid（无需翻页，支持万评热帖审计）")
    p.add_argument("--pin-cid", dest="pin_cid_opt", default="", help="--insert-ids 的别名：O(1) 定向置顶指定评论 cid")
    p.add_argument("--replies-of", default="", help="仅展开并采集指定评论 cid 的楼中楼子回复")
    p.add_argument("--sort", choices=["hot", "time"], default="hot", help="评论排序方式（hot|time，默认 hot）")
    p.add_argument("--keep-page", action="store_true", default=False, help="结束后不停泊 work Tab")
    p.add_argument("--timeout", type=float, default=DEFAULT_COMMENTS_TIMEOUT, help=f"总超时秒数（默认 {int(DEFAULT_COMMENTS_TIMEOUT)}，0=不限）")
    p.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
    p.add_argument("--lock-wait", type=float, default=60.0)
    p.add_argument("--lock-timeout", type=float, default=180.0)
    p.add_argument("--no-lock", action="store_true", default=False)


def cmd_read_subcommand(args: argparse.Namespace) -> None:
    try:
        resolve_target(args.target, getattr(args, "kind", "auto"))
    except ValueError as e:
        print(json.dumps({
            "ok": False, "type": getattr(args, "kind", "auto"), "error": str(e),
            "read_complete": False, "timed_out": False, "missing": ["invalid_target"],
        }, ensure_ascii=False))
        sys.exit(2)

    if not getattr(args, "no_lock", False):
        cdpmod.ensure_locked(
            owner="read",
            lock_wait=float(getattr(args, "lock_wait", 60.0)),
            lock_timeout=float(getattr(args, "lock_timeout", 240.0)),
        )
    try:
        res, code = run_read_auto(args)
    except Exception as e:
        res = {
            "ok": False,
            "type": getattr(args, "kind", "auto"),
            "error": str(e)[:300],
            "read_complete": False,
            "timed_out": False,
            "missing": ["runtime_error"],
        }
        code = 1
    print(json.dumps(cdpmod.maybe_prepare_json_output(res), ensure_ascii=False))
    sys.exit(code)


def cmd_comments_subcommand(args: argparse.Namespace) -> None:
    try:
        resolve_target(args.target, "auto")
    except ValueError as e:
        print(json.dumps({
            "ok": False, "error": str(e), "comments": [], "comment_count": 0,
            "xhr_total": None, "returned_top_level": 0, "has_more": False,
            "comments_restricted": False, "comments_restricted_reason": "",
            "timed_out": False, "missing": ["invalid_target"],
        }, ensure_ascii=False))
        sys.exit(2)

    if not getattr(args, "no_lock", False):
        cdpmod.ensure_locked(
            owner="comments",
            lock_wait=float(getattr(args, "lock_wait", 60.0)),
            lock_timeout=float(getattr(args, "lock_timeout", 180.0)),
        )
    try:
        res, code = run_comments(args)
    except Exception as e:
        res = {
            "ok": False,
            "error": str(e)[:300],
            "comments": [],
            "comment_count": 0,
            "xhr_total": None,
            "returned_top_level": 0,
            "has_more": False,
            "comments_restricted": False,
            "comments_restricted_reason": "",
            "timed_out": False,
            "missing": ["runtime_error"],
        }
        code = 1
    print(json.dumps(cdpmod.maybe_prepare_json_output(res), ensure_ascii=False))
    sys.exit(code)


def register_read_subparsers(subparsers: Any) -> Tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    p_read = subparsers.add_parser(
        "read",
        help="全量只读阅读作品（单次加载自动识别图文/视频/长文，支持 --comments-only、--timeout 与 --heartbeat）",
    )
    p_read.add_argument("target", help="作品 aweme_id 或完整 URL（/note/、/video/、/article/、v.douyin.com）")
    p_read.add_argument("--type", dest="kind", choices=["auto", "note", "video", "article"], default="auto", help="显式指定类型（默认 auto 单次加载自动识别）")
    p_read.add_argument("--comments-only", action="store_true", default=False, help="仅快速提取评论，跳过所有翻图与抽帧")
    p_read.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help=f"截图输出目录（默认 {DEFAULT_OUT_DIR}）")
    p_read.add_argument("--quality", type=int, default=82, help="JPEG 质量 40-95（默认 82）")
    p_read.add_argument("--clip", choices=["player", "full"], default="player", help="裁剪模式（默认 player）")
    p_read.add_argument("--frames", type=int, default=0, help="视频固定抽帧数（0=按时长自适应）")
    p_read.add_argument("--max-frames", type=int, default=DEFAULT_MAX_FRAMES, help=f"自适应最大帧数（默认 {DEFAULT_MAX_FRAMES}）")
    p_read.add_argument("--storyboard", choices=list(STORYBOARD_MODES), default="off", help="视频帧拼接总览图网格（auto|2x3|3x3|4x3|off，默认 off）")
    p_read.add_argument("--audio", choices=list(AUDIO_MODES), default="off", help="视频按需单声道音轨提取（off|auto|always，默认 off；auto 仅在无 XHR 字幕时提取）")
    p_read.add_argument("--audio-max-sec", type=int, default=DEFAULT_AUDIO_MAX_SEC, help=f"单声道音轨最大截取秒数（默认 {DEFAULT_AUDIO_MAX_SEC}）")
    p_read.add_argument("--comments-limit", type=int, default=5, help="热评条数（默认 5）")
    p_read.add_argument("--capture-images", action="store_true", default=False, help="长文模式可选：为内嵌图片逐张截视口图")
    p_read.add_argument("--fixed-names", action="store_true", default=False)
    p_read.add_argument("--clean-before", action="store_true", default=False)
    p_read.add_argument("--no-cleanup", action="store_true", default=False)
    p_read.add_argument("--keep-page", action="store_true", default=False, help="读完不停泊（紧接着要赞/藏/评时使用）")
    p_read.add_argument("--timeout", type=float, default=DEFAULT_READ_TIMEOUT, help=f"总超时秒数（默认 {int(DEFAULT_READ_TIMEOUT)}，0=不限）")
    p_read.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
    p_read.add_argument("--lock-wait", type=float, default=60.0)
    p_read.add_argument("--lock-timeout", type=float, default=240.0)
    p_read.add_argument("--no-lock", action="store_true", default=False)
    p_read.set_defaults(fn=cmd_read_subcommand)

    p_comments = subparsers.add_parser(
        "comments",
        help="极速只读评论巡检（零翻图/零抽帧，支持楼中楼 --with-replies / --replies-of 与限评检测）",
    )
    _add_comments_arguments(p_comments)
    p_comments.set_defaults(fn=cmd_comments_subcommand)

    return p_read, p_comments


def register_read_subparser(subparsers: Any) -> argparse.ArgumentParser:
    """Backward-compatible alias that registers both `read` and `comments` and returns the `read` parser."""
    p_read, _ = register_read_subparsers(subparsers)
    return p_read


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="只读抖音作品全量阅读、长文解析与快速评论巡检工具（work Tab 隔离 + 停播 + 自动停泊）"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser, default_clip: str) -> None:
        sp.add_argument("target", help="aweme_id 或抖音作品 URL（拒绝 /chat）")
        sp.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="截图输出目录（默认 /tmp/douyin-read）")
        sp.add_argument("--fixed-names", action="store_true", help="复用固定文件名 slide_XX.jpg / frame_XX.jpg / article_XX.jpg")
        sp.add_argument("--clean-before", action="store_true", help="写入前清空输出目录下全部 .jpg")
        sp.add_argument("--no-cleanup", action="store_true", help="禁用默认目录的旧作品自动清理")
        sp.add_argument("--comments-limit", type=int, default=10, help="最多提取前排热评条数（默认 10）")
        sp.add_argument("--quality", type=int, default=82, help="JPEG 截图质量 40-95（默认 82）")
        sp.add_argument("--clip", choices=["full", "player"], default=default_clip, help="截图范围：full=全视口，player=仅播放器区域")
        sp.add_argument("--keep-page", action="store_true", help="调试用：结束后不停泊 work Tab 到 about:blank")
        sp.add_argument("--timeout", type=float, default=DEFAULT_READ_TIMEOUT, help=f"总超时秒数（默认 {int(DEFAULT_READ_TIMEOUT)}，0=不限）")
        sp.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
        sp.add_argument("--lock-wait", type=float, default=60.0, help="自动套 run-with-lock.sh 时的等待秒数（默认 60）")
        sp.add_argument("--lock-timeout", type=float, default=180.0, help="自动套 run-with-lock.sh 时的超时秒数（默认 180）")
        sp.add_argument("--no-lock", action="store_true", help="跳过自动互斥锁包装（仅限已持锁或离线测试）")

    p_note = sub.add_parser("read-note", help="全量只读图文/图集：停播 -> 读 x/y -> 逐张翻完截图 -> 标题/作者/热评")
    add_common(p_note, default_clip="full")

    p_video = sub.add_parser("read-video", help="全量只读视频：读时长/文案/作者 -> 开头/中段/结尾按比例抽帧 -> 热评")
    add_common(p_video, default_clip="full")
    p_video.add_argument("--frames", type=int, default=0, help="显式指定抽帧数（0=按时长自动计算）")
    p_video.add_argument("--max-frames", type=int, default=DEFAULT_MAX_FRAMES, help=f"自动抽帧上限（默认 {DEFAULT_MAX_FRAMES}，最高 {HARD_MAX_FRAMES}）")
    p_video.add_argument("--storyboard", choices=list(STORYBOARD_MODES), default="off", help="视频帧拼接总览图网格（auto|2x3|3x3|4x3|off，默认 off）")
    p_video.add_argument("--audio", choices=list(AUDIO_MODES), default="off", help="视频按需单声道音轨提取（off|auto|always，默认 off；auto 仅在无 XHR 字幕时提取）")
    p_video.add_argument("--audio-max-sec", type=int, default=DEFAULT_AUDIO_MAX_SEC, help=f"单声道音轨最大截取秒数（默认 {DEFAULT_AUDIO_MAX_SEC}）")

    p_article = sub.add_parser("read-article", help="原生 /article/ 长文阅读：提取标题/作者/发布时间/正文段落/内嵌图片与热评")
    add_common(p_article, default_clip="full")
    p_article.add_argument("--capture-images", action="store_true", default=False, help="可选：为长文内嵌图片截视口图")

    p_auto = sub.add_parser("read", help="单次加载自动判型阅读（支持 --comments-only）")
    add_common(p_auto, default_clip="player")
    p_auto.add_argument("--type", dest="kind", choices=["auto", "note", "video", "article"], default="auto")
    p_auto.add_argument("--comments-only", action="store_true", default=False)
    p_auto.add_argument("--capture-images", action="store_true", default=False)
    p_auto.add_argument("--frames", type=int, default=0)
    p_auto.add_argument("--max-frames", type=int, default=DEFAULT_MAX_FRAMES)
    p_auto.add_argument("--storyboard", choices=list(STORYBOARD_MODES), default="off")
    p_auto.add_argument("--audio", choices=list(AUDIO_MODES), default="off")
    p_auto.add_argument("--audio-max-sec", type=int, default=DEFAULT_AUDIO_MAX_SEC)

    p_comments = sub.add_parser("comments", help="极速只读评论巡检（零翻图/零抽帧，支持楼中楼与限评检测）")
    _add_comments_arguments(p_comments)

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    cmd_kind_map = {
        "read-note": "note",
        "read-video": "video",
        "read-article": "article",
        "read": getattr(args, "kind", "auto"),
        "comments": "auto",
    }
    kind = cmd_kind_map.get(args.cmd, "auto")
    try:
        resolve_target(args.target, kind)
    except ValueError as e:
        print(json.dumps({
            "ok": False, "type": kind, "error": str(e),
            "read_complete": False, "timed_out": False, "missing": ["invalid_target"],
        }, ensure_ascii=False, indent=2))
        sys.exit(2)

    if not args.no_lock:
        _maybe_reexec_with_lock(
            sys.argv[1:],
            lock_wait=args.lock_wait,
            lock_timeout=args.lock_timeout,
            owner=f"douyin-{args.cmd}",
        )

    try:
        if args.cmd == "read-note":
            result, rc = run_read_note(args)
        elif args.cmd == "read-video":
            result, rc = run_read_video(args)
        elif args.cmd == "read-article":
            result, rc = run_read_article(args)
        elif args.cmd == "comments":
            result, rc = run_comments(args)
        else:
            result, rc = run_read_auto(args)
        result["parked"] = not args.keep_page
        print(json.dumps(cdpmod.maybe_prepare_json_output(result), ensure_ascii=False, indent=2))
        sys.exit(rc)
    except Exception as e:
        print(json.dumps({
            "ok": False,
            "type": kind,
            "error": str(e),
            "read_complete": False,
            "timed_out": False,
            "missing": ["runtime_error"],
        }, ensure_ascii=False, indent=2))
        sys.exit(1)


__all__ = [
    "_probe_page_type_dom",
    "_attach_author_user_ctx",
    "_summarize_detect_info",
    "_extract_work_stats",
    "_detect_work_on_page",
    "run_read_auto",
    "_add_comments_arguments",
    "cmd_read_subcommand",
    "cmd_comments_subcommand",
    "register_read_subparsers",
    "register_read_subparser",
    "build_parser",
    "main",
]
