#!/usr/bin/env python3
"""
douyin_bot.adapters.douyin.endpoints — Douyin `/aweme` & `/im` route regexes and pure JSON parsers.

All endpoint patterns match URL PATHS regardless of subdomain so both `www.douyin.com` and
`www-hj.douyin.com` (live-verified on `/hot`, Deviation 8) are captured seamlessly.
"""
from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any, Dict, List, Optional, Pattern, Tuple

# ---------------------------------------------------------------------------
# Work-Type Constants (Live-verified on Pi 5 XHR schemas; 163 = /article/)
# ---------------------------------------------------------------------------
NOTE_AWEME_TYPES = frozenset({2, 68, 150})
VIDEO_AWEME_TYPES = frozenset({0, 4, 51, 55, 58, 61, 109, 145})
ARTICLE_AWEME_TYPES = frozenset({151, 152, 160, 163})

HOTBOARD_LABEL_MAP: Dict[int, str] = {
    0: "",
    1: "新",
    2: "荐",
    3: "热",
    4: "爆",
    5: "首发",
    8: "独家",
    9: "辟谣",
    16: "挑战",
    17: "热点",
}

# ---------------------------------------------------------------------------
# Path-Based Endpoint Regex Registry (Domain-Agnostic)
# ---------------------------------------------------------------------------
AWEME_DETAIL_RE: Pattern[str] = re.compile(r"/aweme/v1/web/aweme/detail/?(?:\?|$)")
COMMENT_LIST_REPLY_RE: Pattern[str] = re.compile(r"/aweme/v1/web/comment/list/reply/?(?:\?|$)")
COMMENT_LIST_RE: Pattern[str] = re.compile(r"/aweme/v1/web/comment/list/?(?:\?|$)")
COMMENT_PUBLISH_RE: Pattern[str] = re.compile(r"/aweme/v1/web/comment/publish/?(?:\?|$)")
COMMENT_DIGG_RE: Pattern[str] = re.compile(r"/aweme/v1/web/comment/digg/?(?:\?|$)")
DIGG_SUBMIT_RE: Pattern[str] = re.compile(r"/aweme/v1/web/commit/item/digg/?(?:\?|$)")
COLLECT_SUBMIT_RE: Pattern[str] = re.compile(r"/aweme/v1/web/aweme/collect/?(?:\?|$)")
FOLLOW_COMMIT_RE: Pattern[str] = re.compile(r"/aweme/v1/web/commit/follow/user/?(?:\?|$)")
HOT_SEARCH_LIST_RE: Pattern[str] = re.compile(r"/aweme/v1/web/hot/search/list/?(?:\?|$)")
TAB_FEED_RE: Pattern[str] = re.compile(r"/aweme/v1/web/tab/feed/?(?:\?|$)")
POST_LIST_RE: Pattern[str] = re.compile(r"/aweme/v1/web/aweme/post/?(?:\?|$)")
FAVORITE_LIST_RE: Pattern[str] = re.compile(r"/aweme/v1/web/aweme/favorite/?(?:\?|$)")
COLLECTION_LIST_RE: Pattern[str] = re.compile(
    r"/aweme/v1/web/(?:aweme/listcollection|collects)/"
)
USER_PROFILE_SELF_RE: Pattern[str] = re.compile(r"/aweme/v1/web/user/profile/self/?(?:\?|$)")
USER_PROFILE_OTHER_RE: Pattern[str] = re.compile(r"/aweme/v1/web/user/profile/other/?(?:\?|$)")
USER_PROFILE_RE: Pattern[str] = re.compile(r"/aweme/v1/web/user/profile/(?:other|self)/?(?:\?|$)")
SEARCH_RE: Pattern[str] = re.compile(
    r"/aweme/v1/web/(?:general/search/(?:single|stream)|search/item)/"
)
USER_SEARCH_RE: Pattern[str] = re.compile(r"/aweme/v1/web/discover/search/")
NOTIFICATIONS_RE: Pattern[str] = re.compile(
    r"/aweme/v1/web/(?:notice|im/notice|social/notice)/?(?:\?|$)"
)
SPOTLIGHT_RELATION_RE: Pattern[str] = re.compile(
    r"/aweme/v1/web/im/spotlight/relation/?(?:\?|$)", re.IGNORECASE
)
WEB_SHORTEN_RE: Pattern[str] = re.compile(
    r"/aweme/v1/web/web_shorten/?(?:\?|$)", re.IGNORECASE
)
SHARE_SEND_RE: Pattern[str] = re.compile(
    r"(?:/im/message/send|/im/v\d+/message/send|/v\d+/message/send|/message/send"
    r"|send_message|/im_api/|/aweme/v\d+/web/share/|/share/)",
    re.IGNORECASE,
)
SHARE_SEND_EXCLUDE_RE: Pattern[str] = re.compile(
    r"(?:spotlight/relation|web_shorten|qrcode/info|/im/v\d+/user/|/im/user/"
    r"|/conversation/list|/message/list|/get_by_user|read_receipt|mark_read"
    r"|\.(?:js|css|png|jpg|jpeg|webp|gif|svg|woff2?|ico)(?:\?|$))",
    re.IGNORECASE,
)
IM_SEND_RE: Pattern[str] = re.compile(
    r"(?:/v\d+/message/send|/im/v\d+/message/send|/im/message/send|send_message)",
    re.IGNORECASE,
)
IM_IMAGE_UPLOAD_RE: Pattern[str] = re.compile(
    r"(?:upload|imagex|tos-cn|media/upload|im/image)",
    re.IGNORECASE,
)

# Order matters: more specific paths precede shorter prefixes (e.g. comment/list/reply before comment/list).
ENDPOINTS: Dict[str, Pattern[str]] = {
    "aweme_detail": AWEME_DETAIL_RE,
    "comment_list_reply": COMMENT_LIST_REPLY_RE,
    "comment_list": COMMENT_LIST_RE,
    "comment_publish": COMMENT_PUBLISH_RE,
    "comment_digg": COMMENT_DIGG_RE,
    "item_digg": DIGG_SUBMIT_RE,
    "item_collect": COLLECT_SUBMIT_RE,
    "follow_user": FOLLOW_COMMIT_RE,
    "hot_search_list": HOT_SEARCH_LIST_RE,
    "tab_feed": TAB_FEED_RE,
    "post_list": POST_LIST_RE,
    "favorite_list": FAVORITE_LIST_RE,
    "collection_list": COLLECTION_LIST_RE,
    "user_profile_self": USER_PROFILE_SELF_RE,
    "user_profile_other": USER_PROFILE_OTHER_RE,
    "search": SEARCH_RE,
    "user_search": USER_SEARCH_RE,
    "notifications": NOTIFICATIONS_RE,
    "spotlight_relation": SPOTLIGHT_RELATION_RE,
    "web_shorten": WEB_SHORTEN_RE,
    "im_send": IM_SEND_RE,
}


def is_share_send_url(url: str) -> bool:
    u = str(url or "")
    return bool(SHARE_SEND_RE.search(u) and not SHARE_SEND_EXCLUDE_RE.search(u))


def match_endpoint(url: str) -> Optional[str]:
    """Return the canonical endpoint key matching `url`, or None."""
    u = str(url or "")
    if not u:
        return None
    for name, pat in ENDPOINTS.items():
        if pat.search(u):
            return name
    if is_share_send_url(u):
        return "share_send"
    return None


# ---------------------------------------------------------------------------
# Pure JSON Schema Parsers
# ---------------------------------------------------------------------------

def infer_url_kind(url: str) -> Optional[str]:
    """Infer Douyin work kind ('article'|'note'|'video'|None) from URL path."""
    if not url:
        return None
    try:
        path = urllib.parse.urlparse(url).path or ""
    except Exception:
        path = url
    if re.search(r"/article/\d{10,25}", path) or path.startswith("/article/"):
        return "article"
    if re.search(r"/(?:note|slides)/\d{10,25}", path) or path.startswith(("/note/", "/slides/")):
        return "note"
    if re.search(r"/video/\d{10,25}", path) or path.startswith("/video/"):
        return "video"
    return None


def _detail_indicates_article(detail_obj: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(detail_obj, dict):
        return False
    if detail_obj.get("is_article") is True:
        return True
    for key in ("article_info", "long_article_info", "rich_text_info", "article_content"):
        val = detail_obj.get(key)
        if isinstance(val, dict) and any(val.values()):
            return True
        if isinstance(val, str) and val.strip():
            return True
    try:
        atype = int(detail_obj.get("aweme_type"))
    except (TypeError, ValueError):
        atype = -1
    return atype in ARTICLE_AWEME_TYPES


def classify_work_type(
    url: str,
    detail_obj: Optional[Dict[str, Any]] = None,
    dom_probe: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], str]:
    """Classify Douyin work as ('article'|'note'|'video'|None, reason_tag)."""
    dom = dom_probe or {}
    cur_url = str(dom.get("url") or url or "").strip()
    url_kind = infer_url_kind(cur_url)

    if url_kind == "article":
        return "article", "url_article"
    if _detail_indicates_article(detail_obj):
        return "article", "xhr_article"
    if url_kind == "note":
        return "note", "url_note"

    if isinstance(detail_obj, dict):
        raw_type = detail_obj.get("aweme_type")
        try:
            atype = int(raw_type) if raw_type is not None else None
        except (TypeError, ValueError):
            atype = None
        images = detail_obj.get("images")
        has_images = isinstance(images, list) and len(images) > 0
        if atype in NOTE_AWEME_TYPES or (has_images and atype not in VIDEO_AWEME_TYPES):
            return "note", f"xhr_aweme_type_{atype}"
        if atype in VIDEO_AWEME_TYPES and (detail_obj.get("video") or url_kind == "video"):
            return "video", f"xhr_aweme_type_{atype}"

    if dom.get("has_article_dom") and not dom.get("has_carousel_counter"):
        return "article", "dom_article"
    if dom.get("has_note_detail") or (dom.get("has_carousel_counter") and not dom.get("has_video_ready")):
        return "note", "dom_note"
    if dom.get("has_video_ready"):
        return "video", "dom_video"
    return None, "pending"


def parse_aweme_detail(payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Parse `/aweme/v1/web/aweme/detail/` JSON into a normalized work summary."""
    if not isinstance(payload, dict):
        return None
    ad = payload.get("aweme_detail")
    if not isinstance(ad, dict):
        return None
    aweme_id = str(ad.get("aweme_id") or "").strip()
    if not aweme_id:
        return None
    stats = ad.get("statistics") if isinstance(ad.get("statistics"), dict) else {}
    author = ad.get("author") if isinstance(ad.get("author"), dict) else {}
    status = ad.get("status") if isinstance(ad.get("status"), dict) else {}
    aweme_ctrl = ad.get("aweme_control") if isinstance(ad.get("aweme_control"), dict) else {}
    cpi = ad.get("comment_permission_info") if isinstance(ad.get("comment_permission_info"), dict) else {}
    images = ad.get("images") if isinstance(ad.get("images"), list) else []
    video = ad.get("video") if isinstance(ad.get("video"), dict) else {}
    kind, kind_reason = classify_work_type("", detail_obj=ad)

    return {
        "aweme_id": aweme_id,
        "aweme_type": ad.get("aweme_type"),
        "kind": kind,
        "kind_reason": kind_reason,
        "desc": str(ad.get("desc") or "").strip(),
        "create_time": ad.get("create_time"),
        "author": str(author.get("nickname") or "").strip(),
        "author_uid": str(author.get("uid") or "").strip(),
        "author_sec_uid": str(author.get("sec_uid") or "").strip(),
        "user_digged": ad.get("user_digged"),
        "collect_stat": ad.get("collect_stat"),
        "digg_count": stats.get("digg_count"),
        "comment_count": stats.get("comment_count"),
        "collect_count": stats.get("collect_count"),
        "share_count": stats.get("share_count"),
        "duration_ms": video.get("duration"),
        "image_count": len(images),
        "allow_comment": status.get("allow_comment"),
        "aweme_control": aweme_ctrl,
        "comment_permission_info": cpi,
        "is_live": bool(ad.get("cell_room") or ad.get("room_id")),
    }


def parse_comment_list(payload: Optional[Dict[str, Any]], expected_aweme_id: str = "") -> Dict[str, Any]:
    """Parse `/aweme/v1/web/comment/list/` or `.../reply/` payload."""
    if not isinstance(payload, dict):
        return {"ok": False, "status_code": None, "has_more": False, "cursor": 0, "total": 0, "comments": []}
    status_code = payload.get("status_code")
    raw_comments = payload.get("comments") or []
    items: List[Dict[str, Any]] = []
    seen = set()
    for c in raw_comments:
        if not isinstance(c, dict):
            continue
        c_aweme = str(c.get("aweme_id") or "").strip()
        if expected_aweme_id and c_aweme and c_aweme != str(expected_aweme_id):
            continue
        cid = str(c.get("cid") or "").strip()
        if cid and cid in seen:
            continue
        if cid:
            seen.add(cid)
        user = c.get("user") if isinstance(c.get("user"), dict) else {}
        items.append({
            "cid": cid,
            "aweme_id": c_aweme,
            "text": str(c.get("text") or "").strip(),
            "author": str(user.get("nickname") or "").strip(),
            "author_uid": str(user.get("uid") or "").strip(),
            "author_sec_uid": str(user.get("sec_uid") or "").strip(),
            "user_digged": c.get("user_digged"),
            "digg_count": c.get("digg_count"),
            "user_buried": bool(c.get("user_buried", False)),
            "reply_comment_total": c.get("reply_comment_total", 0),
            "reply_id": str(c.get("reply_id") or "").strip(),
            "create_time": c.get("create_time"),
            "status": c.get("status"),
            "source": "xhr",
        })
    return {
        "ok": status_code == 0,
        "status_code": status_code,
        "status_msg": str(payload.get("status_msg") or "").strip(),
        "has_more": bool(payload.get("has_more")),
        "cursor": int(payload.get("cursor") or 0),
        "total": int(payload.get("total") or len(items)),
        "comments": items,
    }


def parse_hot_search_list(payload: Optional[Dict[str, Any]], limit: int = 20) -> Dict[str, Any]:
    """
    Parse `/aweme/v1/web/hot/search/list/` from either `www.douyin.com` or `www-hj.douyin.com`.
    Live Deviation 8: `word_list[i].group_id` is a hot-topic cluster ID, NOT a video `aweme_id`!
    """
    if not isinstance(payload, dict):
        return {"ok": False, "status_code": None, "items": []}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    word_list = data.get("word_list") if isinstance(data, dict) else None
    if not isinstance(word_list, list):
        return {"ok": False, "status_code": payload.get("status_code"), "items": []}
    out: List[Dict[str, Any]] = []
    for idx, w in enumerate(word_list[: max(1, int(limit))], 1):
        if not isinstance(w, dict):
            continue
        word = str(w.get("word") or "").strip()
        if not word:
            continue
        raw_label = w.get("label")
        try:
            label_int = int(raw_label) if raw_label is not None else 0
        except (TypeError, ValueError):
            label_int = 0
        out.append({
            "rank": int(w.get("position") or idx),
            "word": word,
            "hot_value": int(w.get("hot_value") or 0),
            "label": HOTBOARD_LABEL_MAP.get(label_int, ""),
            "label_code": label_int,
            "hot_group_id": str(w.get("group_id") or "").strip(),
            "sentence_id": str(w.get("sentence_id") or "").strip(),
            "video_count": int(w.get("video_count") or 0),
        })
    return {
        "ok": payload.get("status_code", 0) == 0 and len(out) > 0,
        "status_code": payload.get("status_code"),
        "active_time": str((data or {}).get("active_time") or "").strip(),
        "items": out,
    }


def extract_feed_sample_aweme_ids(payload: Optional[Dict[str, Any]], max_items: int = 5) -> List[str]:
    """
    Extract real, non-live 19-digit video `aweme_id`s from `/aweme/v1/web/tab/feed/`.
    Live Deviation 8: excludes live rooms (`cell_room` / `room_id` / `is_live`) and never uses hot `group_id`.
    """
    if not isinstance(payload, dict):
        return []
    aweme_list = payload.get("aweme_list")
    if not isinstance(aweme_list, list):
        return []
    result: List[str] = []
    seen = set()
    for item in aweme_list:
        if not isinstance(item, dict):
            continue
        if item.get("cell_room") or item.get("room_id") or item.get("is_live"):
            continue
        aid = str(item.get("aweme_id") or "").strip()
        if not re.fullmatch(r"\d{15,22}", aid) or aid in seen:
            continue
        seen.add(aid)
        result.append(aid)
        if len(result) >= max_items:
            break
    return result


def parse_submit_response(
    action_type: str,
    payload: Optional[Dict[str, Any]],
    http_status: int,
    *,
    raw_body_len: int = 0,
    raw_body_preview: str = "",
    method: str = "POST",
) -> Dict[str, Any]:
    """Normalize write-submit API responses (like / favorite / comment_like / comment / follow)."""
    status_code: Optional[int] = None
    status_msg = ""
    extra: Dict[str, Any] = {}
    if isinstance(payload, dict):
        raw_sc = payload.get("status_code")
        if raw_sc is not None and not isinstance(raw_sc, bool):
            try:
                status_code = int(raw_sc)
            except (TypeError, ValueError):
                status_code = None
        status_msg = str(payload.get("status_msg") or payload.get("msg") or "").strip()
        if action_type == "like" and "is_digg" in payload:
            extra["is_digg"] = payload.get("is_digg")
        if action_type in ("comment", "comment_reply"):
            c_obj = payload.get("comment") if isinstance(payload.get("comment"), dict) else {}
            if c_obj.get("cid"):
                extra["cid"] = str(c_obj.get("cid"))
        if action_type == "follow" and "follow_status" in payload:
            extra["follow_status"] = payload.get("follow_status")

    accepted = bool(http_status == 200 and status_code == 0)
    rejected = bool(
        (http_status >= 400)
        or (status_code is not None and status_code != 0)
    )
    return {
        "action_type": action_type,
        "method": method,
        "http_status": int(http_status or 0),
        "status_code": status_code,
        "status_msg": status_msg,
        "accepted": accepted,
        "rejected": rejected,
        "raw_body_len": int(raw_body_len or 0),
        "raw_body_preview": str(raw_body_preview or "")[:120],
        **extra,
    }


def parse_im_send_response(
    http_status: int,
    payload: Optional[Dict[str, Any]] = None,
    *,
    is_binary: bool = False,
) -> Dict[str, Any]:
    """
    Normalize `/im/.../message/send` responses, handling both JSON and binary Protobuf HTTP 200
    (Douyin `imapi.douyin.com` frequently uses binary Protobuf payloads).
    """
    status = int(http_status or 0)
    if is_binary:
        return {
            "http_status": status,
            "is_binary": True,
            "http_ok": status == 200,
            "status_code": 0 if status == 200 else None,
            "status_msg": "",
            "rejected": status >= 400,
        }
    sc: Optional[int] = None
    msg = ""
    if isinstance(payload, dict):
        raw_sc = payload.get("status_code")
        if raw_sc is not None and not isinstance(raw_sc, bool):
            try:
                sc = int(raw_sc)
            except (TypeError, ValueError):
                sc = None
        msg = str(payload.get("status_msg") or payload.get("check_message") or "").strip()
    http_ok = bool(status == 200 and (sc is None or sc == 0))
    rejected = bool(status >= 400 or (sc is not None and sc != 0))
    return {
        "http_status": status,
        "is_binary": False,
        "http_ok": http_ok,
        "status_code": sc,
        "status_msg": msg,
        "rejected": rejected,
    }


def parse_share_work_content(parsed_content: Any) -> Optional[Dict[str, Any]]:
    """Parse Douyin IM share-aweme message JSON (type 77) into structured work metadata."""
    if isinstance(parsed_content, str):
        try:
            parsed_content = json.loads(parsed_content)
        except Exception:
            return None
    if not isinstance(parsed_content, dict):
        return None
    item_id = str(
        parsed_content.get("itemId")
        or parsed_content.get("aweme_id")
        or parsed_content.get("awemeId")
        or ""
    ).strip()
    if not re.fullmatch(r"\d{15,22}", item_id):
        return None
    aweme_type = parsed_content.get("awemeType")
    if aweme_type is None:
        aweme_type = parsed_content.get("aweme_type")
    is_note = (aweme_type == 68) or bool(
        parsed_content.get("image_count") and int(parsed_content.get("image_count") or 0) > 0
    )
    work_type = "note" if is_note else "video"
    return {
        "aweme_id": item_id,
        "type": work_type,
        "url": f"https://www.douyin.com/{work_type}/{item_id}",
        "author": str(parsed_content.get("content_name") or "").strip(),
        "title": str(parsed_content.get("content_title") or "").strip()[:160],
        "image_count": int(parsed_content.get("image_count") or 0) or None,
    }


__all__ = [
    "NOTE_AWEME_TYPES",
    "VIDEO_AWEME_TYPES",
    "ARTICLE_AWEME_TYPES",
    "HOTBOARD_LABEL_MAP",
    "AWEME_DETAIL_RE",
    "COMMENT_LIST_REPLY_RE",
    "COMMENT_LIST_RE",
    "COMMENT_PUBLISH_RE",
    "COMMENT_DIGG_RE",
    "DIGG_SUBMIT_RE",
    "COLLECT_SUBMIT_RE",
    "FOLLOW_COMMIT_RE",
    "HOT_SEARCH_LIST_RE",
    "TAB_FEED_RE",
    "POST_LIST_RE",
    "FAVORITE_LIST_RE",
    "COLLECTION_LIST_RE",
    "USER_PROFILE_SELF_RE",
    "USER_PROFILE_OTHER_RE",
    "USER_PROFILE_RE",
    "SEARCH_RE",
    "USER_SEARCH_RE",
    "NOTIFICATIONS_RE",
    "SPOTLIGHT_RELATION_RE",
    "WEB_SHORTEN_RE",
    "SHARE_SEND_RE",
    "SHARE_SEND_EXCLUDE_RE",
    "IM_SEND_RE",
    "IM_IMAGE_UPLOAD_RE",
    "ENDPOINTS",
    "is_share_send_url",
    "match_endpoint",
    "infer_url_kind",
    "classify_work_type",
    "parse_aweme_detail",
    "parse_comment_list",
    "parse_hot_search_list",
    "extract_feed_sample_aweme_ids",
    "parse_submit_response",
    "parse_im_send_response",
    "parse_share_work_content",
]
