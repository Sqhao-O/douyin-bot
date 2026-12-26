#!/usr/bin/env python3
"""douyin_bot.features.browse.parsers_notice_follow — Notification & follow pure parsers/classifiers."""
from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from .parsers_common import (
    _has_notice_list_payload,
    cdpmod,
    da,
    follow_status_to_label,
    normalize_follow_status_int,
    parse_user_item_dict,
)

_NOTICE_ONLINE_STRIP_RE = re.compile(
    r"(?:刚刚在线|刚刚活跃|\d+\s*(?:分钟|小时|天)前(?:在线|活跃)|当前在线)"
)
_NOTICE_REL_BADGE_SUFFIX_RE = re.compile(r"(?:\s+(?:朋友|互相关注|相互关注|粉丝|作者))+$")
_NOTICE_BADGE_ONLY_TOKENS = frozenset({"朋友", "互相关注", "相互关注", "粉丝", "作者", "回关", "已关注", "关注", "在线"})


def classify_notice_type(raw: Dict[str, Any]) -> str:
    """
    Classify a Douyin notification record into {'like', 'comment', 'at', 'follow', 'other'}.
    Checks typed sub-objects first, then numeric Douyin notice type codes, then text hints.
    """
    if not isinstance(raw, dict):
        return "other"
    if isinstance(raw.get("digg"), dict) and raw["digg"]:
        return "like"
    if isinstance(raw.get("at"), dict) and raw["at"]:
        return "at"
    if isinstance(raw.get("comment"), dict) and raw["comment"]:
        return "comment"
    if isinstance(raw.get("follow"), dict) and raw["follow"]:
        return "follow"

    # Explicit string type (e.g. from DOM fallback)
    raw_type = raw.get("type")
    if isinstance(raw_type, str) and raw_type.lower() in ("like", "comment", "at", "follow", "other"):
        return raw_type.lower()

    try:
        t_int = int(raw_type) if raw_type is not None else None
    except (TypeError, ValueError):
        t_int = None

    if t_int in (41, 42, 43):
        return "like"
    if t_int in (31, 32, 44):
        return "comment"
    if t_int in (45, 46):
        return "at"
    if t_int in (33, 21):
        return "follow"
    if t_int == 9009:
        return "other"

    inter = raw.get("interactive_notice") if isinstance(raw.get("interactive_notice"), dict) else {}
    inter_title = (inter.get("title") or {}).get("title") if isinstance(inter.get("title"), dict) else ""
    hint = str(
        raw.get("content")
        or raw.get("title")
        or raw.get("hint")
        or inter.get("content")
        or inter_title
        or ""
    )
    if re.search(r"赞了你|点赞了", hint):
        return "like"
    if re.search(r"@了你|提到了你", hint):
        return "at"
    if re.search(r"评论了你|回复了你", hint):
        return "comment"
    if re.search(r"关注了你|回关了你", hint):
        return "follow"
    return "other"


def _extract_notice_user(obj: Any) -> Dict[str, str]:
    if isinstance(obj, list) and obj:
        obj = obj[0]
    if not isinstance(obj, dict):
        return {"nickname": "", "sec_uid": "", "unique_id": ""}
    unique_id = str(obj.get("unique_id") or "").strip()
    if not unique_id:
        short_id = str(obj.get("short_id") or "").strip()
        if short_id and short_id != "0":
            unique_id = short_id
    out: Dict[str, str] = {
        "nickname": str(obj.get("nickname") or "").strip()[:60],
        "sec_uid": str(obj.get("sec_uid") or "").strip(),
        "unique_id": unique_id,
    }
    raw_uid = str(obj.get("uid") or "").strip()
    if raw_uid and raw_uid != "0":
        out["uid"] = raw_uid
    return out


def _extract_notice_schema_ids(schema_urls: List[Any]) -> Tuple[str, str]:
    """
    Extract (cid, aweme_id) from Douyin notice schema URLs such as:
      aweme://aweme/detail/<aweme_id>?cid=<cid>
    """
    found_cid = ""
    found_aweme_id = ""
    for raw_url in schema_urls:
        s = str(raw_url or "").strip()
        if not s:
            continue
        try:
            parsed = urllib.parse.urlparse(s)
            qs = urllib.parse.parse_qs(parsed.query)
        except Exception:
            parsed = None
            qs = {}
        if not found_cid:
            for key in ("cid", "comment_id", "real_cid"):
                vals = qs.get(key) or []
                cand = str(vals[0] if vals else "").strip()
                if cand and cand != "0" and re.fullmatch(r"\d{10,25}", cand):
                    found_cid = cand
                    break
        if not found_aweme_id:
            m = re.search(r"aweme/detail/(\d{15,22})", s)
            if m:
                found_aweme_id = m.group(1)
            else:
                for key in ("aweme_id", "item_id", "gid"):
                    vals = qs.get(key) or []
                    cand = str(vals[0] if vals else "").strip()
                    if cand and re.fullmatch(r"\d{15,22}", cand):
                        found_aweme_id = cand
                        break
        if found_cid and found_aweme_id:
            break
    return found_cid, found_aweme_id


def parse_notice_item(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Parse a single Douyin notification XHR dict into normalized schema."""
    if not isinstance(raw, dict):
        return None
    ntype = classify_notice_type(raw)
    notice_id = str(
        raw.get("nid_str") or raw.get("nid") or raw.get("notice_id") or ""
    ).strip()

    sub = (
        raw.get("digg")
        or raw.get("comment")
        or raw.get("at")
        or raw.get("follow")
        or raw.get("interactive_notice")
        or {}
    )
    if not isinstance(sub, dict):
        sub = {}

    comment_obj = sub.get("comment") if isinstance(sub.get("comment"), dict) else {}
    reply_comment_obj = sub.get("reply_comment") if isinstance(sub.get("reply_comment"), dict) else {}
    level1_comment_obj = sub.get("level1_comment") if isinstance(sub.get("level1_comment"), dict) else {}
    general_notice = raw.get("general_notice") if isinstance(raw.get("general_notice"), dict) else {}

    schema_cid, schema_aweme_id = _extract_notice_schema_ids([
        sub.get("schema_url"),
        general_notice.get("schema_url"),
        raw.get("schema_url"),
    ])

    # Resolve sender user (preserve raw dict for follow_status/follower_status relation check)
    # Note: Douyin type=45 ("at") stores sender under sub["user_info"] rather than sub["from_user"].
    user_src = (
        sub.get("from_user")
        or sub.get("user_info")
        or sub.get("user")
        or comment_obj.get("user")
        or reply_comment_obj.get("user")
        or level1_comment_obj.get("user")
        or raw.get("from_user")
        or raw.get("user_info")
        or raw.get("user")
    )
    sender_dict = (
        user_src[0] if (isinstance(user_src, list) and user_src and isinstance(user_src[0], dict))
        else (user_src if isinstance(user_src, dict) else {})
    )
    from_user = _extract_notice_user(user_src)

    # Resolve relationship label ("朋友", "互相关注", etc.)
    relation_label = str(sub.get("label_text") or raw.get("label_text") or "").strip()
    if not relation_label and isinstance(sub.get("label_list"), list):
        for lb in sub["label_list"]:
            if isinstance(lb, str) and lb.strip():
                relation_label = lb.strip()
                break
            if isinstance(lb, dict):
                cand = str(lb.get("text") or lb.get("label_text") or lb.get("name") or "").strip()
                if cand:
                    relation_label = cand
                    break
    if not relation_label and sender_dict:
        fs_norm = normalize_follow_status_int(
            sender_dict.get("follow_status"),
            sender_dict.get("follower_status"),
        )
        if fs_norm == 2:
            relation_label = "互相关注"
        elif fs_norm == 1:
            relation_label = "已关注"
    relation_label = relation_label[:30]

    # Resolve content
    sub_title = (sub.get("title") or {}).get("title") if isinstance(sub.get("title"), dict) else ""
    content = str(
        sub.get("content")
        or comment_obj.get("text")
        or general_notice.get("content")
        or sub_title
        or raw.get("content")
        or raw.get("title")
        or ""
    ).strip()[:240]

    # Resolve aweme & work URL
    aweme_obj = sub.get("aweme") if isinstance(sub.get("aweme"), dict) else (
        raw.get("aweme") if isinstance(raw.get("aweme"), dict) else {}
    )
    aweme_id = str(
        aweme_obj.get("aweme_id")
        or sub.get("aweme_id")
        or comment_obj.get("aweme_id")
        or raw.get("aweme_id")
        or schema_aweme_id
        or ""
    ).strip()
    if aweme_id and not re.fullmatch(r"\d{15,22}", aweme_id):
        aweme_id = cdpmod.extract_aweme_id(aweme_id) or ""
    if aweme_obj.get("aweme_type") in (151, 152, 160, 163) or aweme_obj.get("article_info"):
        work_kind = "article"
    elif (
        aweme_obj.get("aweme_type") in (2, 68, 150)
        or bool(aweme_obj.get("images"))
        or aweme_obj.get("media_type") == 2
    ):
        work_kind = "note"
    else:
        work_kind = "video"
    work_url = (
        f"https://www.douyin.com/{work_kind}/{aweme_id}"
        if aweme_id
        else str(raw.get("work_url") or "")
    )

    # Resolve comment id (cid)
    # Note: Douyin type=45 ("at") puts comment cid in schema_url (?cid=...) rather than sub["cid"].
    at_fallback_cid = (
        (reply_comment_obj.get("cid") or level1_comment_obj.get("cid") or "")
        if ntype == "at" else ""
    )
    raw_cid = str(
        comment_obj.get("cid")
        or sub.get("real_cid")
        or sub.get("cid")
        or sub.get("comment_id")
        or raw.get("cid")
        or schema_cid
        or at_fallback_cid
        or ""
    ).strip()
    cid = "" if raw_cid == "0" else raw_cid

    # Resolve fine-grained subtype & action_label (distinguishing work vs comment notices!)
    subtype = ntype
    action_label = ""
    extra_fields: Dict[str, Any] = {}
    if ntype == "comment":
        comment_type = sub.get("comment_type")
        raw_reply_id = str(comment_obj.get("reply_id") or "").strip()
        is_reply = (
            comment_type == 2
            or bool(reply_comment_obj)
            or bool(level1_comment_obj)
            or (raw_reply_id not in ("", "0"))
        )
        if is_reply:
            subtype = "reply_comment"
            action_label = "回复了你的评论"
            replied_text = str(
                reply_comment_obj.get("text")
                or level1_comment_obj.get("text")
                or ""
            ).strip()[:200]
            raw_parent = str(
                sub.get("parent_id")
                or reply_comment_obj.get("cid")
                or level1_comment_obj.get("cid")
                or ""
            ).strip()
            parent_cid = "" if raw_parent == "0" else raw_parent
        else:
            subtype = "comment_work"
            action_label = "评论了你的作品"
            replied_text = ""
            parent_cid = ""
        extra_fields["replied_comment_text"] = replied_text
        extra_fields["parent_cid"] = parent_cid
    elif ntype == "like":
        digg_type = sub.get("digg_type")
        digg_comment_obj = sub.get("comment") if isinstance(sub.get("comment"), dict) else {}
        raw_target_cid = str(
            sub.get("real_cid")
            or sub.get("cid")
            or digg_comment_obj.get("cid")
            or ""
        ).strip()
        target_cid = "" if raw_target_cid == "0" else raw_target_cid
        is_like_comment = (
            digg_type == 3
            or bool(digg_comment_obj)
            or bool(target_cid)
        )
        if is_like_comment:
            subtype = "like_comment"
            action_label = "赞了你的评论"
            liked_comment_text = str(
                digg_comment_obj.get("text")
                or sub.get("desc")
                or ""
            ).strip()[:200]
            if target_cid and not cid:
                cid = target_cid
        else:
            subtype = "like_work"
            action_label = "赞了你的作品"
            target_cid = ""
            liked_comment_text = ""
        extra_fields["target_cid"] = target_cid
        extra_fields["liked_comment_text"] = liked_comment_text
    elif ntype == "follow":
        subtype = "follow"
        action_label = "回关了你" if relation_label in ("朋友", "互相关注") else "关注了你"
    elif ntype == "at":
        subtype = "at_mention"
        at_sub_type = sub.get("sub_type")
        if cid or at_sub_type in (2, 7):
            action_label = "在评论中@了你"
        elif at_sub_type == 1:
            action_label = "在作品中@了你"
        else:
            action_label = "@了你"
    else:
        subtype = "other"
        action_label = str(sub_title or raw.get("title") or "").strip()[:60]

    # Resolve timestamp & unread flag
    create_time = raw.get("create_time") if raw.get("create_time") is not None else raw.get("time")
    if "has_read" in raw:
        is_unread = not bool(raw.get("has_read"))
    elif "is_unread" in raw:
        is_unread = bool(raw.get("is_unread"))
    else:
        is_unread = False

    if not notice_id and not from_user["nickname"] and not content and not aweme_id:
        return None

    item_out: Dict[str, Any] = {
        "notice_id": notice_id,
        "type": ntype,
        "subtype": subtype,
        "action_label": action_label,
        "relation_label": relation_label,
        "online_status": str(raw.get("online_status") or "").strip()[:40],
        "from_user": from_user,
        "content": content,
        "aweme_id": aweme_id,
        "work_url": work_url,
        "cid": cid,
        "time": create_time,
        "is_unread": is_unread,
    }
    item_out.update(extra_fields)
    return item_out


def clean_notification_dom_nickname(raw: str) -> str:
    """Normalize a DOM-scraped notification sender nickname by stripping newlines and inline badges."""
    for ln in re.split(r"[\r\n]+", str(raw or "")):
        s = _NOTICE_ONLINE_STRIP_RE.sub("", ln.strip()).strip()
        s = _NOTICE_REL_BADGE_SUFFIX_RE.sub("", s).strip()
        if s and s not in _NOTICE_BADGE_ONLY_TOKENS:
            return s[:60]
    return ""


def enrich_notifications_with_online_status(
    items: List[Dict[str, Any]],
    online_map: Dict[str, str],
) -> List[Dict[str, Any]]:
    """Attach DOM-scraped online_status ('1小时前在线' etc.) by sender nickname when available."""
    if not online_map:
        return items
    exact_map: Dict[str, str] = {}
    cleaned_map: Dict[str, str] = {}
    for raw_k, raw_v in online_map.items():
        v = str(raw_v or "").strip()[:40]
        if not v:
            continue
        k_exact = str(raw_k or "").strip()
        if k_exact and k_exact not in exact_map:
            exact_map[k_exact] = v
        k_clean = clean_notification_dom_nickname(k_exact)
        if k_clean and k_clean not in cleaned_map:
            cleaned_map[k_clean] = v

    for it in items:
        if it.get("online_status"):
            continue
        nick = str((it.get("from_user") or {}).get("nickname") or "").strip()
        if not nick:
            continue
        status = (
            exact_map.get(nick)
            or cleaned_map.get(nick)
            or cleaned_map.get(clean_notification_dom_nickname(nick))
        )
        if status:
            it["online_status"] = status
    return items


def extract_notifications_from_payloads(
    payloads: List[Dict[str, Any]],
    category: str = "all",
    limit: int = 20,
    unread_only: bool = False,
) -> Dict[str, Any]:
    """
    Aggregate, deduplicate, and filter notifications from captured XHR payloads.
    """
    all_items: List[Dict[str, Any]] = []
    seen = set()
    reported_unread: Optional[int] = None

    for pl in payloads or []:
        if not isinstance(pl, dict):
            continue
        for key in ("total_unread", "unread_count"):
            if isinstance(pl.get(key), int):
                reported_unread = max(reported_unread or 0, int(pl[key]))
        raw_list = (
            pl.get("notice_list_v2")
            or pl.get("notice_list")
            or pl.get("notices")
            or pl.get("data")
            or []
        )
        if not isinstance(raw_list, list):
            continue
        for raw in raw_list:
            item = parse_notice_item(raw)
            if not item:
                continue
            dedup = item["notice_id"] or f"{item['type']}|{item['from_user']['nickname']}|{item['aweme_id']}|{item['cid']}|{item['time']}|{item['content'][:30]}"
            if dedup in seen:
                continue
            seen.add(dedup)
            all_items.append(item)

    unread_count = (
        reported_unread
        if reported_unread is not None
        else sum(1 for it in all_items if it.get("is_unread"))
    )

    filtered = all_items
    if category and category != "all":
        filtered = [it for it in filtered if it.get("type") == category]
    if unread_only:
        filtered = [it for it in filtered if it.get("is_unread")]

    return {
        "unread_count": unread_count,
        "total_captured": len(all_items),
        "items": filtered[:limit],
    }


def parse_follow_button_state_text(text: str) -> str:
    """
    Map profile follow button text to {'not_following', 'following', 'mutual', 'unknown'}.
    """
    t = re.sub(r"\s+", "", str(text or "")).strip()
    if not t:
        return "unknown"
    if t in ("互相关注", "相互关注"):
        return "mutual"
    if t in ("已关注", "已请求", "已申请"):
        return "following"
    if t in ("关注", "+关注", "回关", "+回关"):
        return "not_following"
    if "互相关注" in t or "相互关注" in t:
        return "mutual"
    if "已关注" in t:
        return "following"
    if t == "关注" or t == "回关":
        return "not_following"
    return "unknown"


def evaluate_follow_state(
    dom_btn: Optional[Dict[str, Any]],
    profile_xhr: Optional[Dict[str, Any]] = None,
    check_xhr: bool = True,
) -> Dict[str, Any]:
    """
    Conservative multi-signal follow state determination:
      Signal 1: Profile follow button DOM text / attrs
      Signal 2: Profile detail XHR follow_status / follower_status
    Returns dict with state in {'not_following', 'following', 'mutual', 'unclear'}.
    Never guesses when DOM & XHR disagree on followed vs not_following!
    """
    if not dom_btn or not dom_btn.get("found"):
        return {
            "state": "unclear",
            "reliable": False,
            "reason": "follow_button_missing",
            "dom_state": "missing",
            "button_text": "",
            "xhr_state": None,
            "xhr_follow_status": None,
        }

    btn_text = str(dom_btn.get("text") or "").strip()
    dom_state = parse_follow_button_state_text(btn_text)

    xhr_state: Optional[str] = None
    xhr_fs: Optional[int] = None
    if check_xhr and isinstance(profile_xhr, dict):
        xhr_fs = normalize_follow_status_int(
            profile_xhr.get("follow_status"),
            profile_xhr.get("follower_status"),
        )
        xhr_state = {0: "not_following", 1: "following", 2: "mutual"}.get(xhr_fs)

    if dom_state == "unknown":
        return {
            "state": "unclear",
            "reliable": False,
            "reason": f"unknown_follow_button_text:{btn_text!r}",
            "dom_state": dom_state,
            "button_text": btn_text,
            "xhr_state": xhr_state,
            "xhr_follow_status": xhr_fs,
        }

    if check_xhr and xhr_state is not None:
        dom_is_followed = dom_state in ("following", "mutual")
        xhr_is_followed = xhr_state in ("following", "mutual")
        if dom_is_followed != xhr_is_followed:
            return {
                "state": "unclear",
                "reliable": False,
                "reason": f"xhr_dom_conflict:dom={dom_state},xhr={xhr_state}",
                "dom_state": dom_state,
                "button_text": btn_text,
                "xhr_state": xhr_state,
                "xhr_follow_status": xhr_fs,
            }
        final_state = "mutual" if ("mutual" in (dom_state, xhr_state)) else dom_state
    else:
        final_state = dom_state

    return {
        "state": final_state,
        "reliable": True,
        "reason": "signals_consistent",
        "dom_state": dom_state,
        "button_text": btn_text,
        "xhr_state": xhr_state,
        "xhr_follow_status": xhr_fs,
    }


def is_follow_state_satisfied(state: str, unfollow: bool = False) -> Optional[bool]:
    """Return True if already in desired state, False if action needed, None if unclear."""
    if state not in ("not_following", "following", "mutual"):
        return None
    if unfollow:
        return state == "not_following"
    return state in ("following", "mutual")


def parse_follow_submit_payload(
    payload: Any,
    http_status: int,
    action_type: str = "follow",
    toast_text: str = "",
) -> Dict[str, Any]:
    """Parse /aweme/v1/web/commit/follow/user/ JSON receipt and translate any error."""
    if not isinstance(payload, dict):
        err_info = (
            cdpmod.translate_douyin_error(
                None,
                status_msg=f"http_{http_status}" if http_status else "",
                toast_text=toast_text,
                action=action_type,
            )
            if (http_status and http_status >= 400) or toast_text
            else None
        )
        return {
            "http_status": http_status,
            "status_code": None,
            "status_msg": "",
            "follow_status": None,
            "watch_status": None,
            "parse_ok": False,
            "error_info": err_info,
        }

    status_code = payload.get("status_code")
    if status_code is not None:
        try:
            status_code = int(status_code)
        except (TypeError, ValueError):
            pass
    status_msg = str(payload.get("status_msg") or payload.get("message") or "").strip()
    follow_status = normalize_follow_status_int(payload.get("follow_status"))
    watch_status = payload.get("watch_status")

    err_info = None
    if (status_code is not None and status_code != 0) or (http_status and http_status >= 400):
        err_info = cdpmod.translate_douyin_error(
            status_code,
            status_msg=status_msg,
            toast_text=toast_text,
            action=action_type,
        )

    return {
        "http_status": http_status,
        "status_code": status_code,
        "status_msg": status_msg[:160],
        "follow_status": follow_status,
        "watch_status": watch_status,
        "parse_ok": True,
        "error_info": err_info,
    }


def classify_follow_outcome(
    action_type: str,
    unfollow: bool,
    submit_res: Optional[Dict[str, Any]],
    submit_failures: List[Dict[str, Any]],
    state_after: Dict[str, Any],
    post_captcha: bool = False,
    post_login_expired: bool = False,
    post_drifted: bool = False,
    toast_text: str = "",
) -> Dict[str, Any]:
    """
    Combine follow submit XHR receipt + DOM state flip + safety/drift + toast error translation
    into deterministic ledger status, exit code, and human-readable error info.
    """
    http_status = (submit_res or {}).get("http_status")
    status_code = (submit_res or {}).get("status_code")
    status_msg = (submit_res or {}).get("status_msg") or ""

    xhr_confirmed = bool(submit_res and http_status == 200 and status_code == 0)
    xhr_explicit_reject = bool(
        submit_res is not None
        and (
            (status_code is not None and status_code != 0)
            or (isinstance(http_status, int) and 400 <= http_status < 500)
        )
    )
    desired_met = is_follow_state_satisfied(str(state_after.get("state") or ""), unfollow=unfollow)
    dom_flipped = bool(desired_met is True and not post_drifted)

    # 1. Explicit backend rejection overrides optimistic UI updates
    if xhr_explicit_reject:
        err_info = cdpmod.translate_douyin_error(
            status_code,
            status_msg=status_msg,
            toast_text=toast_text,
            action=action_type,
        )
        pause = bool(post_captcha or post_login_expired or err_info.get("pause_for_human"))
        rate_limited = bool(err_info.get("error_category") == "rate_limited")
        if status_code is not None and status_code != 0:
            reason = f"{action_type}_rejected:code={status_code}:{status_msg[:80]}"
        else:
            reason = f"{action_type}_http_{http_status}"
        return {
            "ok": False,
            "ledger_status": da.STATUS_FAILED_DEFINITE,
            "exit_code": cdpmod.EXIT_CAPTCHA_OR_AUTH if pause else cdpmod.EXIT_FAILED_DEFINITE,
            "xhr_confirmed": False,
            "dom_flipped": dom_flipped,
            "dual_verified": False,
            "rate_limited": rate_limited,
            "pause_for_human": pause,
            "reason": reason,
            "error_code": err_info.get("error_code"),
            "error_category": err_info.get("error_category"),
            "human_message": err_info.get("human_message"),
            "retryable": bool(err_info.get("retryable", False)),
            "toast_text": err_info.get("toast_text") or toast_text,
        }

    # 2. XHR confirmed
    if xhr_confirmed:
        pause = bool(post_captcha or post_login_expired)
        dual = bool(dom_flipped)
        reason = "dual_verified_xhr_and_dom" if dual else "xhr_confirmed_dom_unflipped"
        return {
            "ok": not pause,
            "ledger_status": da.STATUS_CONFIRMED,
            "exit_code": cdpmod.EXIT_CAPTCHA_OR_AUTH if pause else cdpmod.EXIT_OK,
            "xhr_confirmed": True,
            "dom_flipped": dom_flipped,
            "dual_verified": dual,
            "rate_limited": False,
            "pause_for_human": pause,
            "reason": f"{reason}_but_post_captcha" if pause else reason,
            "error_code": None,
            "error_category": None,
            "human_message": "",
            "retryable": False,
            "toast_text": toast_text,
        }

    # 3. Post-click captcha / login expiry without XHR confirmation
    if post_captcha or post_login_expired:
        reason = "captcha_after_click" if post_captcha else "login_expired_after_click"
        err_info = cdpmod.translate_douyin_error(
            None,
            status_msg="安全验证" if post_captcha else "登录失效",
            toast_text=toast_text,
            action=action_type,
        )
        ledger = da.STATUS_UNKNOWN_NEED_AUDIT if dom_flipped else da.STATUS_FAILED_DEFINITE
        return {
            "ok": False,
            "ledger_status": ledger,
            "exit_code": cdpmod.EXIT_CAPTCHA_OR_AUTH,
            "xhr_confirmed": False,
            "dom_flipped": dom_flipped,
            "dual_verified": False,
            "rate_limited": False,
            "pause_for_human": True,
            "reason": reason,
            "error_code": err_info.get("error_code"),
            "error_category": err_info.get("error_category"),
            "human_message": err_info.get("human_message"),
            "retryable": False,
            "toast_text": err_info.get("toast_text") or toast_text,
        }

    # 4. DOM cleanly flipped without XHR capture (only if no network failure/error)
    if dom_flipped and submit_res is None and not submit_failures:
        return {
            "ok": True,
            "ledger_status": da.STATUS_CONFIRMED,
            "exit_code": cdpmod.EXIT_OK,
            "xhr_confirmed": False,
            "dom_flipped": True,
            "dual_verified": False,
            "rate_limited": False,
            "pause_for_human": False,
            "warning": "xhr_not_captured_verify_recommended",
            "reason": "dom_flipped_without_xhr",
            "error_code": None,
            "error_category": None,
            "human_message": "",
            "retryable": False,
            "toast_text": toast_text,
        }

    # 5. Ambiguous outcome -> UNKNOWN_NEED_AUDIT (never auto-retry)
    parts: List[str] = []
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

    err_info = (
        cdpmod.translate_douyin_error(None, status_msg="", toast_text=toast_text, action=action_type)
        if toast_text
        else {}
    )
    return {
        "ok": False,
        "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT,
        "exit_code": cdpmod.EXIT_UNKNOWN_AUDIT,
        "xhr_confirmed": False,
        "dom_flipped": dom_flipped,
        "dual_verified": False,
        "rate_limited": bool(err_info.get("error_category") == "rate_limited"),
        "pause_for_human": bool(err_info.get("pause_for_human", False)),
        "reason": "+".join(parts),
        "error_code": err_info.get("error_code"),
        "error_category": err_info.get("error_category") or "unknown_audit",
        "human_message": err_info.get("human_message") or "操作回执未确认，请先只读核查远端状态后再决定是否补发",
        "retryable": False,
        "toast_text": toast_text,
    }


__all__ = [
    "classify_notice_type",
    "_extract_notice_user",
    "_extract_notice_schema_ids",
    "parse_notice_item",
    "clean_notification_dom_nickname",
    "enrich_notifications_with_online_status",
    "extract_notifications_from_payloads",
    "parse_follow_button_state_text",
    "evaluate_follow_state",
    "is_follow_state_satisfied",
    "parse_follow_submit_payload",
    "classify_follow_outcome",
    "_NOTICE_ONLINE_STRIP_RE",
    "_NOTICE_REL_BADGE_SUFFIX_RE",
    "_NOTICE_BADGE_ONLY_TOKENS",
]
