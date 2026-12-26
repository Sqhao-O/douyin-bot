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


def _coerce_parsed_dict(parsed_content: Any) -> Optional[Dict[str, Any]]:
    if isinstance(parsed_content, str):
        s = parsed_content.strip()
        if not s:
            return None
        try:
            obj = json.loads(s)
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
    return parsed_content if isinstance(parsed_content, dict) else None


def _coerce_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if val == val and abs(val) < 1e18 else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            try:
                fv = float(s)
                return int(fv) if fv == fv and abs(fv) < 1e18 else None
            except ValueError:
                return None
    return None


def _coerce_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    if fv != fv or fv in (float("inf"), float("-inf")):
        return None
    return fv


def _extract_sanitized_url_meta(raw: Any) -> Tuple[str, int, bool]:
    """Extract (uri, url_count, has_url) without ever exposing signed query parameters."""
    if not isinstance(raw, dict):
        return "", 0, False
    uri = str(raw.get("uri") or raw.get("oid") or "").strip()[:200]
    url_count = 0
    raw_cnt = _coerce_int(raw.get("url_count"))
    if raw_cnt is not None and raw_cnt >= 0:
        url_count = raw_cnt
    else:
        for k in ("url_list", "url_lists", "origin_url_list", "medium_url_list"):
            lst = raw.get(k)
            if isinstance(lst, list):
                url_count = sum(1 for u in lst if isinstance(u, str) and u.strip())
                if url_count > 0:
                    break
    has_url = bool(raw.get("has_url")) if "has_url" in raw else (url_count > 0)
    return uri, url_count, has_url


def parse_chat_voice_content(parsed_content: Any) -> Dict[str, Any]:
    """
    Parse Douyin IM voice message JSON (type=17) safely and read-only.
    Never exposes signed `resource_url.url_list` query parameters in summary output.
    """
    obj = _coerce_parsed_dict(parsed_content)
    if obj is None:
        return {
            "duration_ms": None,
            "duration_sec": None,
            "ai_audio_text": "",
            "uri": "",
            "md5": "",
            "voice_wave": [],
            "has_audio_url": False,
            "audio_url_count": 0,
            "degraded": True,
        }
    dur_ms = _coerce_int(obj.get("duration"))
    if dur_ms is not None and dur_ms < 0:
        dur_ms = None
    dur_sec = round(dur_ms / 1000.0, 2) if dur_ms is not None else None
    ai_text = str(obj.get("ai_audio_text") or "").strip()[:500]
    uri, url_count, has_url = _extract_sanitized_url_meta(obj.get("resource_url"))
    md5 = str(obj.get("md5") or "").strip()[:64]
    raw_wave = obj.get("voice_wave")
    wave: List[float] = []
    if isinstance(raw_wave, list):
        for v in raw_wave[:16]:
            fv = _coerce_float(v)
            if fv is not None:
                wave.append(round(fv, 4))
    degraded = dur_ms is None and not uri and not ai_text
    return {
        "duration_ms": dur_ms,
        "duration_sec": dur_sec,
        "ai_audio_text": ai_text,
        "uri": uri,
        "md5": md5,
        "voice_wave": wave,
        "has_audio_url": has_url,
        "audio_url_count": url_count,
        "degraded": degraded,
    }


def parse_chat_file_content(parsed_content: Any) -> Dict[str, Any]:
    """
    Parse Douyin IM file message JSON (type=150, aweType=15001) safely and read-only.
    Never exposes raw `skey` decryption secrets.
    """
    obj = _coerce_parsed_dict(parsed_content)
    if obj is None:
        return {
            "name": "",
            "format": "",
            "data_size": None,
            "uri": "",
            "md5": "",
            "awe_type": None,
            "is_card": False,
            "has_skey": False,
            "degraded": True,
        }
    name = str(obj.get("name") or "").strip()[:200]
    fmt = str(obj.get("format") or "").strip().lower()[:32]
    if not fmt and "." in name:
        fmt = name.rsplit(".", 1)[-1].strip().lower()[:32]
    data_size = _coerce_int(obj.get("data_size"))
    if data_size is not None and data_size < 0:
        data_size = None
    uri = str(obj.get("uri") or "").strip()[:200]
    md5 = str(obj.get("md5") or "").strip()[:64]
    awe_type = _coerce_int(obj.get("aweType") if "aweType" in obj else obj.get("awe_type"))
    has_skey = bool(obj.get("has_skey")) if "has_skey" in obj else bool(str(obj.get("skey") or "").strip())
    degraded = not name and data_size is None and not uri
    return {
        "name": name,
        "format": fmt,
        "data_size": data_size,
        "uri": uri,
        "md5": md5,
        "awe_type": awe_type,
        "is_card": bool(obj.get("is_card")),
        "has_skey": has_skey,
        "degraded": degraded,
    }


def parse_chat_emoji_content(parsed_content: Any) -> Dict[str, Any]:
    """
    Parse Douyin IM custom/big emoji message JSON (type=5, e.g. aweType=501/507/508) safely.
    Distinguishes custom/favorite emojis from plain images and strips signed URL queries.
    """
    obj = _coerce_parsed_dict(parsed_content)
    if obj is None:
        return {
            "id": "",
            "image_id": "",
            "package_id": None,
            "awe_type": None,
            "is_custom_favorite": False,
            "display_name": "",
            "emoji_type": "",
            "emoji_source": "",
            "emoji_from": "",
            "image_type": "",
            "sticker_type": None,
            "width": None,
            "height": None,
            "uri": "",
            "has_url": False,
            "degraded": True,
        }
    awe_type = _coerce_int(obj.get("aweType") if "aweType" in obj else obj.get("awe_type"))
    raw_id = obj.get("id")
    emoji_id = str(raw_id).strip()[:64] if raw_id is not None and not isinstance(raw_id, bool) else ""
    raw_img_id = obj.get("image_id")
    image_id = str(raw_img_id).strip()[:64] if raw_img_id is not None and not isinstance(raw_img_id, bool) else ""
    package_id = _coerce_int(obj.get("package_id"))
    display_name = str(obj.get("display_name") or "").strip()[:80]
    emoji_type = str(obj.get("emoji_type") or "").strip()[:64]
    emoji_source = str(obj.get("emoji_source") or "").strip()[:64]
    emoji_from = str(obj.get("emoji_from") or "").strip()[:64]
    image_type = str(obj.get("image_type") or "").strip().lower()[:32]
    sticker_type = _coerce_int(obj.get("sticker_type"))
    width = _coerce_int(obj.get("width"))
    height = _coerce_int(obj.get("height"))
    uri, _url_cnt, has_url = _extract_sanitized_url_meta(obj.get("url"))
    is_custom_fav = bool(
        awe_type == 501
        or emoji_type == "favorite_emoji"
        or emoji_from == "favorite"
        or emoji_source == "personal_upload"
    )
    degraded = not emoji_id and not image_id and not uri and not display_name
    return {
        "id": emoji_id,
        "image_id": image_id,
        "package_id": package_id,
        "awe_type": awe_type,
        "is_custom_favorite": is_custom_fav,
        "display_name": display_name,
        "emoji_type": emoji_type,
        "emoji_source": emoji_source,
        "emoji_from": emoji_from,
        "image_type": image_type,
        "sticker_type": sticker_type,
        "width": width,
        "height": height,
        "uri": uri,
        "has_url": has_url,
        "degraded": degraded,
    }


def parse_chat_video_content(parsed_content: Any) -> Dict[str, Any]:
    """
    Parse Douyin IM native video message JSON (type=30, aweType=0) safely and read-only.
    Handles string-second `duration` (e.g. "15.0") and never exposes `skey`, `inline_sign`,
    `inline_pic`, or signed poster URLs.
    """
    obj = _coerce_parsed_dict(parsed_content)
    if obj is None:
        return {
            "duration_sec": None,
            "duration_raw": "",
            "width": None,
            "height": None,
            "awe_type": None,
            "vid": "",
            "tkey": "",
            "md5": "",
            "is_new_encrypt": None,
            "poster_oid": "",
            "msg_hint": "",
            "has_skey": False,
            "degraded": True,
        }
    raw_dur = obj.get("duration")
    dur_raw = str(raw_dur).strip()[:32] if raw_dur is not None and not isinstance(raw_dur, bool) else ""
    dur_sec = _coerce_float(raw_dur)
    if dur_sec is not None and dur_sec < 0:
        dur_sec = None
    elif dur_sec is not None:
        dur_sec = round(dur_sec, 2)
    width = _coerce_int(obj.get("width"))
    height = _coerce_int(obj.get("height"))
    awe_type = _coerce_int(obj.get("aweType") if "aweType" in obj else obj.get("awe_type"))
    msg_hint = str(obj.get("msgHint") or obj.get("msg_hint") or "").strip()[:80]

    v_obj = obj.get("video") if isinstance(obj.get("video"), dict) else {}
    vid = str(v_obj.get("vid") or "").strip()[:80]
    tkey = str(v_obj.get("tkey") or "").strip()[:120]
    md5 = str(v_obj.get("md5") or "").strip()[:64]
    is_new_enc = _coerce_int(v_obj.get("is_new_encrypt"))
    v_has_skey = bool(v_obj.get("has_skey")) if "has_skey" in v_obj else bool(str(v_obj.get("skey") or "").strip())

    p_obj = obj.get("poster") if isinstance(obj.get("poster"), dict) else {}
    poster_oid = str(p_obj.get("oid") or p_obj.get("uri") or "").strip()[:200]
    p_has_skey = bool(p_obj.get("has_skey")) if "has_skey" in p_obj else bool(str(p_obj.get("skey") or "").strip())

    degraded = dur_sec is None and width is None and height is None and not vid and not tkey
    return {
        "duration_sec": dur_sec,
        "duration_raw": dur_raw,
        "width": width,
        "height": height,
        "awe_type": awe_type,
        "vid": vid,
        "tkey": tkey,
        "md5": md5,
        "is_new_encrypt": is_new_enc,
        "poster_oid": poster_oid,
        "msg_hint": msg_hint,
        "has_skey": bool(v_has_skey or p_has_skey),
        "degraded": degraded,
    }


def parse_chat_rich_media(
    msg_type: Any,
    parsed_content: Any,
    raw_text: str = "",
) -> Optional[Tuple[str, str, Dict[str, Any], str]]:
    """
    Dispatch native rich-media chat message parsing for type 17 (voice), 150 (file),
    5 (custom/big emoji), and 30 (video).
    Returns `(kind, media_field_key, media_dict, display_text)` or None for non-rich types.
    """
    mtype = _coerce_int(msg_type)
    if mtype == 17:
        meta = parse_chat_voice_content(parsed_content)
        if meta["ai_audio_text"]:
            text = meta["ai_audio_text"]
        elif meta["duration_sec"] is not None:
            text = f"[语音 {meta['duration_sec']:.1f}s]"
        else:
            text = "[语音 type=17]"
        return "voice", "voice", meta, text
    if mtype == 150:
        meta = parse_chat_file_content(parsed_content)
        if meta["name"]:
            text = f"[文件] {meta['name']}"
        else:
            text = "[文件 type=150]"
        return "file", "file", meta, text
    if mtype == 5:
        meta = parse_chat_emoji_content(parsed_content)
        if meta["display_name"]:
            text = f"[表情] {meta['display_name']}"
        elif meta["is_custom_favorite"]:
            text = "[自定义表情]"
        elif not meta["degraded"]:
            text = "[表情]"
        else:
            text = "[表情 type=5]"
        return "emoji", "emoji", meta, text
    if mtype == 30:
        meta = parse_chat_video_content(parsed_content)
        if meta["duration_sec"] is not None:
            text = f"[视频 {meta['duration_sec']:.1f}s]"
        elif meta["msg_hint"]:
            text = meta["msg_hint"]
        else:
            text = "[视频 type=30]"
        return "video", "video", meta, text
    return None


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
    "parse_chat_voice_content",
    "parse_chat_file_content",
    "parse_chat_emoji_content",
    "parse_chat_video_content",
    "parse_chat_rich_media",
    "parse_share_work_content",
]
