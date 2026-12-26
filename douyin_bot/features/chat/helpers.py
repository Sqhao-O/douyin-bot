#!/usr/bin/env python3
"""
douyin_bot.features.chat.helpers — Pure offline-testable helpers & CDP call adapters for /chat.
Shared CDP/click/tap/gate helpers are re-exported from `douyin_bot.runtime`.
"""
from __future__ import annotations

import datetime as _dt
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.adapters.douyin import endpoints
from douyin_bot.runtime import cdp as cdp_rt
from douyin_bot.runtime import guards, interact

SAFE_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif"})
MAX_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MB
MAX_SCROLL_UP_STEPS = 10

EMOJI_ALIAS_GROUPS: List[Tuple[str, ...]] = [
    ("微笑", "笑", "smile", "happy", "🙂", "😊"),
    ("色", "花痴", "心动", "heart_eyes", "😍"),
    ("发呆", "呆", "daze", "stunned", "😳"),
    ("酷拽", "酷", "墨镜", "cool", "😎"),
    ("抠鼻", "挖鼻", "pick_nose", "😏"),
    ("赞", "点赞", "强", "大拇指", "like", "thumbsup", "thumbs_up", "+1", "👍"),
    ("爱心", "比心", "心", "红心", "喜欢", "heart", "love", "❤", "❤️", "♥"),
    ("笑哭", "捂脸", "哈哈", "大笑", "laugh", "joy", "lol", "😂", "🤣"),
    ("玫瑰", "花", "rose", "🌹"),
    ("流泪", "大哭", "哭", "cry", "sob", "😢", "😭"),
    ("震惊", "惊讶", "吃瓜", "wow", "surprised", "😮", "😲"),
    ("鼓掌", "拍手", "clap", "👏"),
    ("ok", "好的", "👌"),
    ("火", "火了", "fire", "🔥"),
    ("加油", "抱拳", "加油鸭", "fight", "💪"),
    ("飞吻", "亲亲", "kiss", "😘"),
    ("666", "牛", "awesome", "🤙"),
]

# Re-exported runtime helpers (preserving legacy imports & mock.patch targets)
call_js_file = interact.call_js_file
call_js_fn = interact.call_js_fn
click_point = interact.click_point
human_move_and_click = interact.human_move_and_click
drain_network_tap = interact.drain_network_tap
evaluate_chat_send_gates = guards.evaluate_chat_send_gates


def normalize_inbox_conversation(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(row, dict) or not (name := str(row.get("name") or "").strip()):
        return None
    raw_unread = str(row.get("unread") or "").strip()
    unread = raw_unread if re.fullmatch(r"[1-9]\d{0,2}\+?|99\+", raw_unread) else ""
    raw_heat = row.get("heat_days")
    heat_days: Optional[int] = None
    if isinstance(raw_heat, int) and not isinstance(raw_heat, bool) and raw_heat > 0:
        heat_days = raw_heat
    elif isinstance(raw_heat, str) and re.fullmatch(r"\d{1,6}", raw_heat.strip()) and int(raw_heat.strip()) > 0:
        heat_days = int(raw_heat.strip())

    out: Dict[str, Any] = {
        "name": name[:80], "unread": unread, "muted_unread": bool(row.get("muted_unread", False)),
        "time": str(row.get("time") or "").strip()[:40], "preview": str(row.get("preview") or "").strip()[:90],
    }
    if heat_days is not None:
        out["heat_days"] = heat_days
    if row.get("is_group") is not None:
        out["is_group"] = bool(row.get("is_group"))
    if row.get("has_fail_icon") is True:
        out["has_fail_icon"] = True
    for opt_k in ("conversation_id", "conv_short_id", "to_user_id", "to_sec_uid"):
        val = str(row.get(opt_k) or "").strip()
        if val:
            out[opt_k] = val
    return out


def build_share_work_info(parsed_content: Any) -> Optional[Dict[str, Any]]:
    return endpoints.parse_share_work_content(parsed_content)


def extract_urls_from_text(text: str) -> List[Dict[str, Any]]:
    if not text:
        return []
    out, seen = [], set()
    for m in re.finditer(r"https?://(?:www\.|m\.)?douyin\.com/(video|note|slides|article)/(\d{15,22})", text):
        kind = "note" if m.group(1) in ("note", "slides") else m.group(1)
        if (aid := m.group(2)) not in seen:
            seen.add(aid)
            out.append({"aweme_id": aid, "type": kind, "url": f"https://www.douyin.com/{kind}/{aid}"})
    for m in re.finditer(r"https?://v\.douyin\.com/[A-Za-z0-9_-]+/?", text):
        if (u := m.group(0)) not in seen:
            seen.add(u)
            out.append({"aweme_id": None, "type": "short_url", "url": u})
    return out


def select_mention_candidate(items: List[Dict[str, Any]], query: str) -> Optional[Dict[str, Any]]:
    q = (query or "").strip().lstrip("@").strip()
    if not q or not items:
        return None
    ql = q.lower()
    for pred in (
        lambda n: n == ql,
        lambda n: n.startswith(ql),
        lambda n: ql in n,
    ):
        hit = next((it for it in items if pred(str(it.get("name") or "").strip().lower())), None)
        if hit is not None:
            return hit
    return None


def select_quote_message_candidate(messages: List[Dict[str, Any]], query: str) -> Optional[Dict[str, Any]]:
    q = (query or "").strip()
    if not q or not messages:
        return None
    ql = q.lower()
    if ql == "last":
        return messages[-1]
    if ql in ("last_other", "latest_other"):
        return next((m for m in reversed(messages) if not m.get("is_from_me")), None)
    if ql in ("last_me", "latest_me"):
        return next((m for m in reversed(messages) if m.get("is_from_me")), None)
    if re.fullmatch(r"\d{15,22}", q):
        return next((m for m in reversed(messages) if str(m.get("msg_id") or "") == q), None)

    if ":" in q or "：" in q:
        sep = "：" if "：" in q else ":"
        sp, tp = (part.strip().lower() for part in q.split(sep, 1))
        if sp and tp:
            for m in reversed(messages):
                sh = m.get("share") or {}
                hay = f"{m.get('text') or ''} {sh.get('title') or ''} {sh.get('author') or ''}".lower()
                if sp in str(m.get("sender") or "").lower() and tp in hay:
                    return m

    for m in reversed(messages):
        sh = m.get("share") or {}
        hay = f"{m.get('sender') or ''} {m.get('text') or ''} {sh.get('title') or ''} {sh.get('author') or ''} {sh.get('aweme_id') or ''}".lower()
        if ql in hay:
            return m
    return None


def validate_local_image(image_path: str, max_bytes: int = MAX_IMAGE_BYTES) -> Dict[str, Any]:
    raw = (image_path or "").strip()
    if not raw:
        return {"ok": False, "error": "empty_image_path"}
    try:
        p = Path(raw).expanduser().resolve()
    except Exception as e:
        return {"ok": False, "error": f"invalid_image_path:{e}"}
    if not p.exists():
        return {"ok": False, "error": f"image_not_found:{raw}"}
    if not p.is_file():
        return {"ok": False, "error": f"image_not_a_file:{raw}"}
    ext = p.suffix.lower()
    if ext not in SAFE_IMAGE_EXTS:
        return {"ok": False, "error": f"unsupported_image_extension:{ext or '(none)'}", "allowed_extensions": sorted(SAFE_IMAGE_EXTS)}
    if not os.access(str(p), os.R_OK):
        return {"ok": False, "error": f"image_not_readable:{raw}"}
    try:
        size = p.stat().st_size
    except OSError as e:
        return {"ok": False, "error": f"image_stat_failed:{e}"}
    if size <= 0:
        return {"ok": False, "error": "image_file_empty", "size_bytes": 0}
    if size > int(max_bytes):
        return {"ok": False, "error": f"image_too_large:{size}>{int(max_bytes)}", "size_bytes": size, "max_bytes": int(max_bytes)}
    try:
        with p.open("rb") as fh:
            fh.read(16)
    except OSError as e:
        return {"ok": False, "error": f"image_read_failed:{e}"}
    return {"ok": True, "path": str(p), "name": p.name, "ext": ext, "size_bytes": size}


def clamp_scroll_up_steps(steps: Any, max_steps: int = MAX_SCROLL_UP_STEPS) -> int:
    try:
        return max(0, min(int(max_steps), int(steps or 0)))
    except (TypeError, ValueError):
        return 0


def evaluate_scroll_up_progress(
    boxes_before: int,
    boxes_after: int,
    top_before: float,
    top_after: float,
    scroll_height_after: float = 0.0,
    client_height_after: float = 0.0,
    is_column_reverse: bool = True,
) -> Dict[str, Any]:
    b0, b1 = max(0, int(boxes_before)), max(0, int(boxes_after))
    max_span = max(0.0, float(scroll_height_after) - float(client_height_after))
    at_top = (max_span <= 4.0) or (float(top_after) <= -(max_span - 6.0) if is_column_reverse else float(top_after) <= 6.0)
    return {"loaded_more": b1 > b0, "new_boxes": max(0, b1 - b0), "moved": abs(float(top_after) - float(top_before)) >= 2.0, "at_top_edge": at_top}


def _strip_emoji_brackets(text: str) -> str:
    s = (text or "").strip()
    return (s[1:-1].strip() if (s.startswith("[") and s.endswith("]") and len(s) > 2) else s).lower()


def select_emoji_reaction_candidate(items: List[Dict[str, Any]], query: str) -> Optional[Dict[str, Any]]:
    q_raw = (query or "").strip()
    if not q_raw or not items:
        return None
    q_norm = _strip_emoji_brackets(q_raw)
    alias_tokens = {q_norm, q_raw.lower()}
    for grp in EMOJI_ALIAS_GROUPS:
        grp_low = {g.lower() for g in grp}
        if q_norm in grp_low or q_raw.lower() in grp_low:
            alias_tokens.update(grp_low)

    def _toks(it: Dict[str, Any]) -> List[str]:
        vals = []
        for k in ("label", "name", "alt", "title", "emoji", "aria_label"):
            if v := str(it.get(k) or "").strip():
                vals.extend((v.lower(), _strip_emoji_brackets(v)))
        return [v for v in vals if v]

    for pred in (
        lambda ts: q_norm in ts or q_raw.lower() in ts,
        lambda ts: bool(set(ts) & alias_tokens),
        lambda ts: any(q_norm in t or t in q_norm for t in ts if t),
    ):
        hit = next((it for it in items if pred(_toks(it))), None)
        if hit is not None:
            return hit
    return None


def normalize_dm_profile_url(raw_target: str) -> str:
    s = (raw_target or "").strip()
    if not s:
        raise ValueError("empty_profile_target")
    if s.lower() == "self":
        raise ValueError("cannot_dm_self_profile")
    if s.startswith(("http://", "https://")):
        if cdp_rt.is_chat_url(s):
            raise ValueError("refused_chat_url_on_work_tab")
        parsed = urllib.parse.urlparse(s)
        host = (parsed.hostname or "").lower()
        if host != "douyin.com" and not host.endswith(".douyin.com"):
            raise ValueError(f"non_douyin_profile_url:{host}")
        if not (parsed.path or "").startswith("/user/"):
            raise ValueError(f"expected_douyin_user_url:{parsed.path}")
        return s
    if s.startswith("/user/"):
        return f"https://www.douyin.com{s}"
    if "/" in s or " " in s:
        raise ValueError(f"invalid_sec_uid:{s}")
    return f"https://www.douyin.com/user/{s}"


def format_chat_timestamp(raw_ts: Any) -> str:
    if raw_ts is None or raw_ts == "" or isinstance(raw_ts, bool):
        return ""
    epoch_sec: Optional[float] = None
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts) / 1000.0 if float(raw_ts) > 1e12 else float(raw_ts)
        if 1_000_000_000 <= val <= 4_102_444_800:
            epoch_sec = val
    elif isinstance(raw_ts, str) and (s := raw_ts.strip()):
        if re.fullmatch(r"\d{10,13}(?:\.\d+)?", s):
            val = float(s) / 1000.0 if float(s) > 1e12 else float(s)
            if 1_000_000_000 <= val <= 4_102_444_800:
                epoch_sec = val
        elif m := re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", s):
            if not m.group(3):
                return f"{m.group(1)} {m.group(2)}"
            try:
                epoch_sec = _dt.datetime.fromisoformat((s[:-1] + "+00:00") if s.endswith("Z") else s).timestamp()
            except Exception:
                return f"{m.group(1)} {m.group(2)}"
    if epoch_sec is None:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch_sec))
    except Exception:
        return ""


def _clean_sender_candidate(val: Any) -> str:
    s = str(val or "").strip()
    return "" if s.lower() in ("", "avatar", "user", "头像", "用户头像") else s


def resolve_chat_messages(
    raw_items: List[Dict[str, Any]],
    chat_name: str,
    is_group: bool,
    limit: int = 15,
    member_map: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    all_items = list(raw_items or [])
    sender_map = {str(k).strip(): nv for k, v in (member_map or {}).items() if str(k or "").strip() and (nv := _clean_sender_candidate(v))}
    distinct_other_sids, distinct_other_dom_names = set(), set()

    for it in all_items:
        sid, is_me = str(it.get("sender_id") or "").strip(), bool(it.get("is_from_me"))
        cand = next((c for k in ("sender_dom", "sender_fiber", "sender", "avatar_alt") if (c := _clean_sender_candidate(it.get(k)))), "")
        if cand and cand != "我":
            if sid and sid not in sender_map:
                sender_map[sid] = cand
            if not is_me:
                distinct_other_dom_names.add(cand)
        if sid and not is_me:
            distinct_other_sids.add(sid)

    effective_is_group = bool(is_group or len(distinct_other_sids) >= 2 or len(distinct_other_dom_names) >= 2)
    sliced = list(reversed(all_items[: max(1, int(limit))]))
    messages, shared_works, seen_aweme = [], [], set()

    for it in sliced:
        is_me, sid = bool(it.get("is_from_me")), str(it.get("sender_id") or "").strip()
        exp_sender = next((c for k in ("sender_dom", "sender_fiber", "sender") if (c := _clean_sender_candidate(it.get(k)))), "")
        if exp_sender == "我" and not is_me:
            exp_sender = ""
        if is_me:
            sender = exp_sender or "我"
        else:
            sender = exp_sender or sender_map.get(sid, "") or _clean_sender_candidate(it.get("avatar_alt")) or (
                (f"user:{sid}" if sid else "unknown") if effective_is_group else chat_name
            )

        raw_ts = it.get("created_at") if it.get("created_at") not in (None, "") else it.get("create_time")
        time_fmt = format_chat_timestamp(raw_ts)
        time_dom = str(it.get("time_dom") or it.get("time") or "").strip()
        raw_msg_type = it.get("msg_type")
        parsed_content = it.get("parsed_content")
        rich = endpoints.parse_chat_rich_media(
            raw_msg_type,
            parsed_content,
            raw_text=str(it.get("text") or ""),
        )
        if rich is not None:
            kind_val, media_key, media_meta, display_text = rich
            share = None
            text_urls = extract_urls_from_text(media_meta.get("ai_audio_text") or "") if media_key == "voice" else []
        else:
            kind_val = it.get("kind") or "text"
            display_text = it.get("text") or ""
            media_key, media_meta = "", None
            share = build_share_work_info(parsed_content)
            text_urls = extract_urls_from_text(display_text)

        entry: Dict[str, Any] = {
            "box_idx": it["box_idx"], "msg_id": it.get("msg_id") or "", "sender": sender,
            "is_from_me": is_me, "time": time_fmt or time_dom,
            "kind": kind_val, "text": display_text,
        }
        if rich is not None and raw_msg_type is not None and not isinstance(raw_msg_type, bool):
            try:
                entry["msg_type"] = int(raw_msg_type)
            except (TypeError, ValueError):
                pass
        if media_key and isinstance(media_meta, dict):
            entry[media_key] = media_meta
        if sid:
            entry["sender_id"] = sid
        if sec_s := str(it.get("sec_sender") or "").strip():
            entry["sec_sender"] = sec_s
        if it.get("is_recalled"):
            entry["is_recalled"] = True
        if time_dom and time_fmt and time_dom != time_fmt:
            entry["time_label"] = time_dom
        if it.get("quoted"):
            entry["quoted"] = it["quoted"]
        if share:
            entry["share"] = share
            if share["aweme_id"] not in seen_aweme:
                seen_aweme.add(share["aweme_id"])
                shared_works.append(share)
        if text_urls:
            entry["links"] = text_urls
            for u in text_urls:
                if (key := u.get("aweme_id") or u.get("url")) and key not in seen_aweme:
                    seen_aweme.add(key)
                    shared_works.append(u)
        messages.append(entry)

    return {"is_group": effective_is_group, "shared_works": shared_works, "messages": messages}


__all__ = [
    "SAFE_IMAGE_EXTS", "MAX_IMAGE_BYTES", "MAX_SCROLL_UP_STEPS", "EMOJI_ALIAS_GROUPS",
    "call_js_file", "call_js_fn", "click_point", "human_move_and_click", "drain_network_tap",
    "normalize_inbox_conversation", "build_share_work_info", "extract_urls_from_text",
    "select_mention_candidate", "select_quote_message_candidate", "validate_local_image",
    "clamp_scroll_up_steps", "evaluate_scroll_up_progress", "select_emoji_reaction_candidate",
    "normalize_dm_profile_url", "format_chat_timestamp", "resolve_chat_messages",
    "evaluate_chat_send_gates",
]
