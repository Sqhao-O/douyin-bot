#!/usr/bin/env python3
"""douyin_bot.features.read.article — Native /article/ long-form reader & XHR+DOM merger."""
from __future__ import annotations

import argparse
import html
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.js import call_js_asset
from .comments import extract_hot_comments
from .common import (
    ARTICLE_NOISE_LINE_RE,
    DEFAULT_OUT_DIR,
    DEFAULT_READ_TIMEOUT,
    CDPClient,
    NetworkCapture,
    ReadBudget,
    _budget_from_args,
    _detail_indicates_article,
    _maybe_capture_read_diag,
    _safe_int,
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


def sanitize_article_text(
    paragraphs: Optional[List[str]] = None,
    raw_text: str = "",
    title: str = "",
    author: str = "",
) -> Tuple[str, List[str]]:
    """Clean and normalize article paragraphs, stripping UI noise, zero-width chars, and surrogates."""
    chunks: List[str] = []
    if paragraphs:
        for p in paragraphs:
            if p:
                chunks.append(str(p))
    elif raw_text:
        chunks.extend(str(raw_text).splitlines())

    cleaned: List[str] = []
    seen_exact = set()
    title_norm = re.sub(r"\s+", " ", (title or "")).strip()
    author_norm = (author or "").strip()

    for raw in chunks:
        s = cdpmod.sanitize_surrogates(raw)
        s = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", s)
        s = re.sub(r"[ \t\r]+", " ", s).strip()
        if not s:
            continue
        if ARTICLE_NOISE_LINE_RE.match(s):
            continue
        if re.match(r"^发布时间[:：]?", s):
            continue
        if re.match(r"^IP属地[:：]?", s):
            continue
        if author_norm and s == author_norm and not cleaned:
            continue
        if title_norm and s == title_norm and not cleaned:
            continue
        # Deduplicate adjacent identical lines (common in nested DOM containers)
        if cleaned and cleaned[-1] == s:
            continue
        if len(s) > 40 and s in seen_exact:
            continue
        seen_exact.add(s)
        cleaned.append(s)

    return "\n\n".join(cleaned), cleaned


def _strip_markdown_to_paragraphs(md_text: str) -> Tuple[List[str], List[str]]:
    """Convert article markdown body into clean readable paragraphs and extract embedded image URLs."""
    paragraphs: List[str] = []
    md_image_urls: List[str] = []
    seen_imgs = set()
    img_re = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)\)")
    link_re = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
    for raw_line in (md_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        for m in img_re.finditer(line):
            u = m.group(1).strip()
            if u and u not in seen_imgs:
                seen_imgs.add(u)
                md_image_urls.append(u)
        line = img_re.sub("", line).strip()
        if not line:
            continue
        # Remove horizontal rule / bare markdown decoration while keeping headings & text
        if re.fullmatch(r"[-*_]{3,}", line):
            continue
        line = re.sub(r"^#{1,6}\s+", "", line)
        line = re.sub(r"^>\s*", "", line)
        line = link_re.sub(r"\1", line)
        line = re.sub(r"\*\*(.+?)\*\*", r"\1", line)
        line = re.sub(r"__(.+?)__", r"\1", line)
        line = line.strip()
        if line:
            paragraphs.append(line)
    return paragraphs, md_image_urls


def extract_article_from_detail(detail_obj: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Extract structured article fields from aweme/detail XHR (aweme_type == 163).
    Supports live Douyin schema:
      - article_info.article_title, article_info.read_time
      - article_info.article_content JSON: {"long_article_abstract": str, "markdown": str}
      - article_info.fe_data JSON: {image_list, head_poster_list: {url_list}, read_time, description, ...}
    """
    if not isinstance(detail_obj, dict):
        return {
            "title": "", "author": "", "author_sec_uid": "", "publish_time": "",
            "paragraphs": [], "inline_images": [], "markdown": "", "abstract": "", "read_time": "",
        }

    author_obj = detail_obj.get("author") or {}
    author = cdpmod.sanitize_surrogates(str(author_obj.get("nickname") or "").strip())
    author_sec_uid = str(author_obj.get("sec_uid") or "")

    create_ts = _safe_int(detail_obj.get("create_time"), 0)
    publish_time = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(create_ts)) if create_ts > 0 else ""

    article_info = detail_obj.get("article_info") or detail_obj.get("long_article_info") or {}
    if isinstance(article_info, str):
        try:
            article_info = json.loads(article_info)
        except Exception:
            article_info = {"article_content": article_info}
    if not isinstance(article_info, dict):
        article_info = {}

    fe_data = article_info.get("fe_data") or {}
    if isinstance(fe_data, str) and fe_data.strip():
        try:
            fe_data = json.loads(fe_data)
        except Exception:
            fe_data = {}
    if not isinstance(fe_data, dict):
        fe_data = {}

    title = cdpmod.sanitize_surrogates(
        str(
            article_info.get("article_title")
            or detail_obj.get("item_title")
            or detail_obj.get("preview_title")
            or ""
        ).strip()
    )
    read_time = str(article_info.get("read_time") or fe_data.get("read_time") or "").strip()
    abstract = ""
    markdown_body = ""
    md_img_urls: List[str] = []

    raw_paragraphs: List[str] = []
    content_raw = (
        article_info.get("article_content")
        or article_info.get("content")
        or detail_obj.get("article_content")
        or ""
    )
    if isinstance(content_raw, str) and content_raw.strip():
        trimmed = content_raw.strip()
        if trimmed.startswith(("{", "[")):
            try:
                parsed = json.loads(trimmed)
                if isinstance(parsed, dict):
                    abstract = cdpmod.sanitize_surrogates(str(parsed.get("long_article_abstract") or "").strip())
                    md = parsed.get("markdown")
                    if isinstance(md, str) and md.strip():
                        markdown_body = cdpmod.sanitize_surrogates(md.strip())
                        md_paras, md_img_urls = _strip_markdown_to_paragraphs(markdown_body)
                        raw_paragraphs.extend(md_paras)
                    if not raw_paragraphs:
                        blocks = parsed.get("blocks") or parsed.get("paragraphs") or parsed.get("content") or []
                        if isinstance(blocks, list):
                            for blk in blocks:
                                if isinstance(blk, str) and blk.strip():
                                    raw_paragraphs.append(blk.strip())
                                elif isinstance(blk, dict):
                                    txt = blk.get("text") or blk.get("content") or ""
                                    if isinstance(txt, str) and txt.strip():
                                        raw_paragraphs.append(txt.strip())
                        elif isinstance(parsed.get("text"), str):
                            raw_paragraphs.extend(parsed["text"].splitlines())
                    if not raw_paragraphs and abstract:
                        raw_paragraphs.extend(abstract.splitlines())
                elif isinstance(parsed, list):
                    for blk in parsed:
                        if isinstance(blk, str) and blk.strip():
                            raw_paragraphs.append(blk.strip())
                        elif isinstance(blk, dict):
                            txt = blk.get("text") or blk.get("content") or ""
                            if isinstance(txt, str) and txt.strip():
                                raw_paragraphs.append(txt.strip())
            except Exception:
                raw_paragraphs.extend(trimmed.splitlines())
        else:
            raw_paragraphs.extend(trimmed.splitlines())
    elif isinstance(content_raw, dict):
        abstract = cdpmod.sanitize_surrogates(str(content_raw.get("long_article_abstract") or "").strip())
        md = content_raw.get("markdown")
        if isinstance(md, str) and md.strip():
            markdown_body = cdpmod.sanitize_surrogates(md.strip())
            md_paras, md_img_urls = _strip_markdown_to_paragraphs(markdown_body)
            raw_paragraphs.extend(md_paras)
        elif abstract:
            raw_paragraphs.extend(abstract.splitlines())
    elif isinstance(content_raw, list):
        for blk in content_raw:
            if isinstance(blk, str) and blk.strip():
                raw_paragraphs.append(blk.strip())
            elif isinstance(blk, dict) and isinstance(blk.get("text"), str):
                raw_paragraphs.append(blk["text"].strip())

    desc = cdpmod.sanitize_surrogates(str(detail_obj.get("desc") or fe_data.get("description") or "").strip())
    if not title and desc:
        first_line = desc.splitlines()[0].strip()
        title = first_line[:120]
    if not raw_paragraphs and desc:
        raw_paragraphs.extend(desc.splitlines())

    inline_images: List[Dict[str, Any]] = []
    seen_urls = set()

    def _add_img_entry(u: str, w: int = 0, h: int = 0) -> None:
        u_clean = str(u or "").strip()
        if not u_clean or u_clean in seen_urls or u_clean.startswith("data:"):
            return
        seen_urls.add(u_clean)
        inline_images.append({
            "index": len(inline_images) + 1,
            "url": u_clean,
            "alt": "",
            "natural_size": [w, h],
        })

    # Collect from fe_data.head_poster_list, fe_data.image_list, markdown images, article_info.images, detail.images
    head_poster = fe_data.get("head_poster_list")
    if isinstance(head_poster, dict):
        for u in (head_poster.get("url_list") or []):
            _add_img_entry(u)
            break
    elif isinstance(head_poster, list):
        for hp in head_poster:
            if isinstance(hp, str):
                _add_img_entry(hp)
            elif isinstance(hp, dict):
                ul = hp.get("url_list") or []
                _add_img_entry(ul[0] if ul else hp.get("url", ""), _safe_int(hp.get("width")), _safe_int(hp.get("height")))

    for raw_list in (fe_data.get("image_list"), article_info.get("images"), detail_obj.get("images")):
        if not isinstance(raw_list, list):
            continue
        for img in raw_list:
            if isinstance(img, str):
                _add_img_entry(img)
            elif isinstance(img, dict):
                url_list = img.get("url_list") or img.get("download_url_list") or []
                u = url_list[0] if url_list else (img.get("url") or img.get("src") or "")
                _add_img_entry(u, _safe_int(img.get("width")), _safe_int(img.get("height")))

    for u in md_img_urls:
        _add_img_entry(u)

    return {
        "title": title,
        "author": author,
        "author_sec_uid": author_sec_uid,
        "publish_time": publish_time,
        "paragraphs": raw_paragraphs,
        "inline_images": inline_images,
        "markdown": markdown_body,
        "abstract": abstract,
        "read_time": read_time,
    }


def _is_xhr_article_complete(detail_article: Optional[Dict[str, Any]]) -> bool:
    """Return True when XHR article_info already provides complete title, author, and body text."""
    if not isinstance(detail_article, dict):
        return False
    title = (detail_article.get("title") or "").strip()
    author = (detail_article.get("author") or "").strip()
    if not title or not author:
        return False
    body_text, _ = sanitize_article_text(
        paragraphs=detail_article.get("paragraphs") or None,
        title=title,
        author=author,
    )
    return bool(body_text)


def merge_article_data(
    dom_data: Dict[str, Any],
    detail_data: Dict[str, Any],
    page_title: str = "",
) -> Dict[str, Any]:
    """Merge DOM and XHR article extractions, preferring richer/cleaner content."""
    dom = dom_data or {}
    det = detail_data or {}

    title = (dom.get("title") or det.get("title") or "").strip()
    if not title:
        title = re.sub(r"\s*-\s*抖音\s*$", "", page_title or dom.get("page_title") or "").strip()
    title = cdpmod.sanitize_surrogates(title)

    author = cdpmod.sanitize_surrogates((dom.get("author") or det.get("author") or "").strip())
    publish_time = cdpmod.sanitize_surrogates((dom.get("publish_time") or det.get("publish_time") or "").strip())

    dom_text, dom_paras = sanitize_article_text(
        paragraphs=dom.get("paragraphs") or None,
        raw_text=dom.get("raw_text") or "",
        title=title,
        author=author,
    )
    det_text, det_paras = sanitize_article_text(
        paragraphs=det.get("paragraphs") or None,
        title=title,
        author=author,
    )

    if len(dom_text) >= len(det_text) and dom_text:
        article_text, paragraphs, text_source = dom_text, dom_paras, "dom"
    elif det_text:
        article_text, paragraphs, text_source = det_text, det_paras, "xhr"
    else:
        article_text, paragraphs, text_source = "", [], "none"

    # Merge inline images (DOM first to preserve reading order, then XHR extras)
    merged_imgs: List[Dict[str, Any]] = []
    seen_img_urls = set()
    for src_list in (dom.get("inline_images") or [], det.get("inline_images") or []):
        for im in src_list:
            u = str(im.get("url") or im.get("src") or "").strip()
            if not u or u in seen_img_urls:
                continue
            seen_img_urls.add(u)
            entry = {
                "index": len(merged_imgs) + 1,
                "url": u,
                "alt": cdpmod.sanitize_surrogates(str(im.get("alt") or "").strip()),
                "natural_size": im.get("natural_size") or [0, 0],
            }
            if im.get("screenshot_path"):
                entry["screenshot_path"] = im["screenshot_path"]
                entry["bytes"] = im.get("bytes", 0)
                entry["sha256"] = im.get("sha256", "")
            merged_imgs.append(entry)

    return {
        "title": title,
        "author": author,
        "author_sec_uid": det.get("author_sec_uid") or "",
        "publish_time": publish_time,
        "article_text": article_text,
        "paragraphs": paragraphs,
        "inline_images": merged_imgs,
        "text_source": text_source,
        "markdown": det.get("markdown") or "",
        "abstract": det.get("abstract") or "",
        "read_time": det.get("read_time") or "",
    }


def _extract_article_dom(cdp: CDPClient) -> Dict[str, Any]:
    """Extract structured title, author, publish_time, paragraphs, and inline images from /article/ DOM."""
    return call_js_asset(
        cdp,
        "media_probe.js",
        args={"action": "article_dom"},
        prefer_eval_for_stub=True,
    ) or {}


def _capture_article_inline_screenshots(
    cdp: CDPClient,
    inline_images: List[Dict[str, Any]],
    out_dir: Path,
    actual_id: str,
    fixed_names: bool,
    quality: int,
    budget: ReadBudget,
    max_shots: int = 10,
) -> int:
    """Optionally scroll inline article images into view and capture viewport JPEGs."""
    captured = 0
    for img in inline_images[:max_shots]:
        if budget.expired():
            break
        src = img.get("url") or ""
        if not src:
            continue
        scrolled = call_js_asset(
            cdp,
            "media_probe.js",
            args={"action": "article_scroll_image", "src": src},
        )
        if not scrolled:
            continue
        time.sleep(0.25)
        cdp.bring_to_front()
        idx = img["index"]
        fname = f"article_{idx:02d}.jpg" if fixed_names else f"article_{actual_id}_{idx:02d}.jpg"
        shot = cdp.capture_jpeg(out_dir / fname, quality=quality)
        img["screenshot_path"] = shot["screenshot_path"]
        img["bytes"] = shot["bytes"]
        img["sha256"] = shot["sha256"]
        captured += 1
        budget.maybe_heartbeat("article_images", f"captured={captured}/{min(len(inline_images), max_shots)}")
    return captured


def _extract_work_stats(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    from .aweme import _extract_work_stats as _fn
    return _fn(*args, **kwargs)


def _summarize_detect_info(info: Dict[str, Any]) -> Dict[str, Any]:
    from .aweme import _summarize_detect_info as _fn
    return _fn(info)


def _read_article_on_page(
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
    fixed_names = bool(getattr(args, "fixed_names", False))
    clean_before = bool(getattr(args, "clean_before", False))
    no_cleanup = bool(getattr(args, "no_cleanup", False))
    capture_images = bool(getattr(args, "capture_images", False))

    # Fast hydration loop for article content (NEVER waits for xgplayer-play or <video>!)
    # Prefer complete XHR article_info to avoid heavy full-DOM querySelectorAll/cloneNode scans.
    detail_article = extract_article_from_detail(detail_obj)
    xhr_complete = _is_xhr_article_complete(detail_article)
    hydrated = xhr_complete
    dom_article: Dict[str, Any] = {}
    if not xhr_complete:
        hydrate_wait = budget.cap_timeout(6.0)
        deadline = time.time() + hydrate_wait
        while time.time() < deadline and not budget.expired():
            cdp.pump_events(0.20)
            net.collect(cdp)
            if detail_obj is None:
                detail_obj = net.find_detail(expected_id or "")
            if detail_obj is not None:
                detail_article = extract_article_from_detail(detail_obj)
                xhr_complete = _is_xhr_article_complete(detail_article)
                if xhr_complete:
                    hydrated = True
                    break
            dom_article = _extract_article_dom(cdp)
            cur_id = extract_aweme_id(dom_article.get("url") or "") or expected_id or ""
            if detail_obj is None and cur_id:
                detail_obj = net.find_detail(cur_id)
                if detail_obj is not None:
                    detail_article = extract_article_from_detail(detail_obj)
                    xhr_complete = _is_xhr_article_complete(detail_article)
            if (
                xhr_complete
                or len(dom_article.get("paragraphs") or []) >= 1
                or len(dom_article.get("raw_text") or "") >= 80
                or len(dom_article.get("inline_images") or []) >= 1
                or _detail_indicates_article(detail_obj)
            ):
                hydrated = True
                break
            budget.maybe_heartbeat("hydrate_article", f"paras={len(dom_article.get('paragraphs') or [])}")
            if time.time() - t0 > 2.5:
                early = check_safety(cdp)
                if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                    break

    net.collect(cdp)
    safety = check_safety(cdp)
    actual_url = safety["url"] or dom_article.get("url") or target_url
    actual_id = extract_aweme_id(actual_url) or expected_id or ""
    if detail_obj is None:
        detail_obj = net.find_detail(actual_id)

    if safety["captcha_detected"] or safety["login_expired"]:
        err = "captcha_detected" if safety["captcha_detected"] else "login_expired"
        log_safety_event(err, f"read-article url={actual_url}")
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "article",
            "url": actual_url,
            "title": "",
            "author": "",
            "publish_time": "",
            "article_text": "",
            "paragraphs": [],
            "inline_images": [],
            "image_count": 0,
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
            "type": "article",
            "url": actual_url,
            "title": "",
            "author": "",
            "publish_time": "",
            "article_text": "",
            "paragraphs": [],
            "inline_images": [],
            "image_count": 0,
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
            "type": "article",
            "url": actual_url,
            "title": "",
            "author": "",
            "publish_time": "",
            "article_text": "",
            "paragraphs": [],
            "inline_images": [],
            "image_count": 0,
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["url_drifted"],
            "drifted": True,
            "captcha_detected": False,
            "error": "url_drifted",
            "parked": not keep_page,
        }, 4

    # Pause any embedded audio/video (instant no-op on pure text article)
    playback_info = read_and_stop_playback(cdp)

    # Skip heavy DOM tree scan when XHR article_info already provides complete title/author/body text
    detail_article = extract_article_from_detail(detail_obj)
    xhr_complete = _is_xhr_article_complete(detail_article)
    if xhr_complete:
        dom_article = {}
    else:
        dom_article = _extract_article_dom(cdp)
    merged = merge_article_data(dom_article, detail_article, page_title=safety.get("title") or "")

    # Optional viewport screenshots of inline images
    cleanup_info: Dict[str, Any] = {}
    shots_taken = 0
    if capture_images and merged["inline_images"] and not budget.expired():
        cleanup_info = prepare_out_dir(
            out_dir,
            work_prefix=f"article_{actual_id or 'unknown'}",
            fixed_names=fixed_names,
            clean_before=clean_before,
            no_cleanup=no_cleanup,
        )
        shots_taken = _capture_article_inline_screenshots(
            cdp,
            merged["inline_images"],
            out_dir=out_dir,
            actual_id=actual_id or "unknown",
            fixed_names=fixed_names,
            quality=quality,
            budget=budget,
        )

    # Hydrate & extract hot comments
    if not budget.expired():
        cdpmod.scroll_to_comment_section(cdp)
        deadline_c = time.time() + budget.cap_timeout(3.0)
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
        log_safety_event("captcha_detected", f"read-article-post url={actual_url}")

    missing: List[str] = []
    if not merged["article_text"] and not merged["inline_images"]:
        missing.append("article_content_empty")
    if post_safety["captcha_detected"]:
        missing.append("captcha_detected")
    if budget.timed_out:
        missing.append("timeout_exceeded")

    read_complete = (
        bool(merged["article_text"] or merged["inline_images"])
        and len(missing) == 0
        and not drifted
        and not post_safety["captcha_detected"]
        and not budget.timed_out
    )

    if detail_obj is None:
        detail_obj = net.find_detail(actual_id)
    work_stats = _extract_work_stats(
        detail_obj,
        publish_time_fallback=merged.get("publish_time") or "",
        comments_meta=comments_meta,
    )

    result = {
        "ok": read_complete,
        "aweme_id": actual_id,
        "type": "article",
        "url": actual_url,
        "title": merged["title"],
        "author": merged["author"],
        "author_sec_uid": work_stats["author_sec_uid"] or merged["author_sec_uid"],
        "author_unique_id": work_stats["author_unique_id"],
        "author_follower_count": work_stats["author_follower_count"],
        "publish_time": merged["publish_time"],
        "create_time": work_stats["create_time"],
        "create_time_ts": work_stats["create_time_ts"],
        "digg_count": work_stats["digg_count"],
        "comment_count": work_stats["comment_count"],
        "collect_count": work_stats["collect_count"],
        "share_count": work_stats["share_count"],
        "article_text": merged["article_text"],
        "paragraphs": merged["paragraphs"],
        "inline_images": merged["inline_images"],
        "image_count": len(merged["inline_images"]),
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
            "dom_fallback_skipped": xhr_complete,
            "text_source": merged["text_source"],
            "char_count": len(merged["article_text"]),
            "paragraph_count": len(merged["paragraphs"]),
            "read_time": merged.get("read_time") or "",
            "abstract": merged.get("abstract") or "",
            "has_xhr_markdown": bool(merged.get("markdown")),
            "inline_image_shots": shots_taken,
            "author_sec_uid": work_stats["author_sec_uid"] or merged["author_sec_uid"],
            "playback": playback_info,
            "comments_meta": comments_meta,
            "cleanup": cleanup_info,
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
                "read_article_empty",
                out_dir=out_dir,
                hint={"aweme_id": actual_id, "missing": missing[:5]},
            )
        )
    return result, exit_code


def run_read_article(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    budget = _budget_from_args(args, DEFAULT_READ_TIMEOUT)
    try:
        target_url, expected_id = resolve_target(args.target, "article")
    except ValueError as e:
        return {
            "ok": False, "type": "article", "error": str(e),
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
        return _read_article_on_page(cdp, net, args, target_url, expected_id, budget, t0)
    finally:
        if not getattr(args, "keep_page", False):
            park_work_and_refocus_chat(cdp, work_tab.get("id", ""))
        cdp.close()


__all__ = [
    "sanitize_article_text",
    "_strip_markdown_to_paragraphs",
    "extract_article_from_detail",
    "_is_xhr_article_complete",
    "merge_article_data",
    "_extract_article_dom",
    "_capture_article_inline_screenshots",
    "_read_article_on_page",
    "run_read_article",
]
