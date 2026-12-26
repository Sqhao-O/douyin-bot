#!/usr/bin/env python3
"""
douyin_bot.features.chat.im_emoji — Custom/Trending sticker discovery (read-only) and
controlled emoji/GIF sending (`#44`: Route 1 zero-upload `type=5/501` + Route 2 local GIF `type=27/2703`).

All write operations route through `im_sender.send_raw_chat_message` (strict allowlist, Schema
validation, `WriteWorkflowRunner`, SQLite 5-state ledger, default `dry-run`, red-icon circuit breaker).
"""
from __future__ import annotations

import json
import struct
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from douyin_bot.adapters.douyin import im_proto
from douyin_bot.runtime import cdp as cdp_rt
from douyin_bot.runtime.io_contract import EXIT_FAILED_DEFINITE, EXIT_INVALID_ARG, EXIT_OK
from douyin_bot.runtime.workflow import WriteWorkflowContext
from .im_sender import send_raw_chat_message
from .im_upload import (
    DEFAULT_MAX_UPLOAD_BYTES,
    HttpRequestFn,
    MediaUploader,
    UploadError,
    compute_file_md5_hex,
    default_http_request,
    derive_upload_account_key,
    extract_cookie_header_from_cdp,
    validate_upload_file_path,
)

CUSTOM_STICKER_AGGREGATION_URL = (
    "https://www.douyin.com/aweme/v1/web/im/resource/list/aggregation/"
    "?aid=1128&app_id=1128&scenes=CUSTOM_STICKER_PAGE&custom_cursor=0&custom_limit=50&source=CUSTOM_STICKER_PAGE"
)
TRENDING_STICKER_AGGREGATION_URL = (
    "https://www.douyin.com/aweme/v1/web/im/resource/list/aggregation/?aid=6383"
)

GIF_UPLOAD_PROCESS_ACTIONS: List[Dict[str, Any]] = [
    {
        "name": "Encryption",
        "input": {
            "Config": {"copies": "cipher_v2"},
            "PolicyParams": {
                "policy-set": "still",
                "still-width": "480",
                "still-height": "480",
            },
        },
    }
]


def _strip_query(url: str) -> str:
    s = str(url or "").strip()
    return s.split("?", 1)[0] if "?" in s else s


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_sticker_entry(raw: Dict[str, Any], *, source: str) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    anim = raw.get("animate_url") if isinstance(raw.get("animate_url"), dict) else {}
    stat = raw.get("static_url") if isinstance(raw.get("static_url"), dict) else {}
    uri = str(anim.get("uri") or stat.get("uri") or "").strip()
    url_list = list(anim.get("url_list") or stat.get("url_list") or [])
    url_list = [str(u).strip() for u in url_list if isinstance(u, str) and u.strip()]
    if not uri and not url_list:
        return None

    raw_id = raw.get("id_str") or raw.get("id") or raw.get("single_hey_can_id") or ""
    item_id = str(raw_id).strip()
    if not item_id:
        return None

    image_id_raw = raw.get("single_hey_can_id") if source == "trending" else (raw.get("id") or raw.get("id_str"))
    image_id_int = _safe_int(image_id_raw, default=0)
    origin_pkg = _safe_int(raw.get("origin_package_id") if "origin_package_id" in raw else raw.get("package_id"), default=0)
    width = max(1, _safe_int(raw.get("width") or anim.get("width") or stat.get("width"), default=240))
    height = max(1, _safe_int(raw.get("height") or anim.get("height") or stat.get("height"), default=240))
    image_type = str(raw.get("animate_type") or raw.get("static_type") or "webp").strip().lower()
    display_name = str(raw.get("display_name") or "").strip()[:80]
    author_obj = raw.get("author") if isinstance(raw.get("author"), dict) else {}
    author_name = str(author_obj.get("name") or "").strip()[:80]
    sticker_type = _safe_int(raw.get("sticker_type"), default=2)
    sticker_source = str(raw.get("sticker_info_source") or "").strip()[:64]

    return {
        "id": item_id,
        "image_id": image_id_int if image_id_int > 0 else item_id,
        "package_id": origin_pkg if source == "favorite" else 0,
        "source": source,
        "display_name": display_name,
        "author": author_name,
        "image_type": image_type,
        "sticker_type": sticker_type,
        "sticker_info_source": sticker_source,
        "width": width,
        "height": height,
        "uri": uri,
        "url_list": url_list,
        "awe_type": 501,
    }


def sanitize_emoji_item_for_output(item: Dict[str, Any]) -> Dict[str, Any]:
    """Return a public read-only catalog summary with signed URL query strings stripped."""
    urls = item.get("url_list") or []
    return {
        "id": str(item.get("id") or ""),
        "image_id": item.get("image_id"),
        "package_id": item.get("package_id", 0),
        "source": str(item.get("source") or ""),
        "display_name": str(item.get("display_name") or ""),
        "author": str(item.get("author") or ""),
        "image_type": str(item.get("image_type") or ""),
        "sticker_type": item.get("sticker_type"),
        "width": item.get("width"),
        "height": item.get("height"),
        "uri": str(item.get("uri") or ""),
        "awe_type": item.get("awe_type", 501),
        "url_preview": _strip_query(urls[0]) if urls else "",
    }


def build_emoji_type5_content(item: Dict[str, Any]) -> Dict[str, Any]:
    """Build exact `type=5` (`aweType=501`) JSON payload matching Douyin Web pcim."""
    source = str(item.get("source") or "favorite")
    url_list = [str(u).strip() for u in (item.get("url_list") or []) if isinstance(u, str) and u.strip()]
    image_id_val = item.get("image_id")
    if isinstance(image_id_val, str) and image_id_val.isdigit():
        image_id_val = int(image_id_val)
    payload: Dict[str, Any] = {
        "display_name": str(item.get("display_name") or ""),
        "height": max(1, _safe_int(item.get("height"), 240)),
        "width": max(1, _safe_int(item.get("width"), 240)),
        "image_id": image_id_val if image_id_val is not None else 0,
        "image_type": str(item.get("image_type") or "webp"),
        "package_id": _safe_int(item.get("package_id"), 0) if source == "favorite" else 0,
        "show_notice": False,
        "resource_type": 0,
        "updateConversationTime": True,
        "createdAt": 0,
        "is_card": False,
        "msgHint": "",
        "aweType": int(item.get("awe_type") or 501),
        "url": {
            "height": 0,
            "data_size": 0,
            "uri": str(item.get("uri") or ""),
            "url_list": url_list,
            "width": 0,
        },
    }
    if source == "favorite":
        payload["emoji_from"] = "favorite"
        payload["emoji_type"] = "favorite_emoji"
        if item.get("id"):
            payload["id"] = str(item["id"])
    return payload


def fetch_emoji_catalog(
    cookie_header: str,
    *,
    source: str = "all",
    limit: int = 50,
    http_request_fn: Optional[HttpRequestFn] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """
    Read-only fetch of user's favorite (`CUSTOM_STICKER_PAGE`) and/or trending (`emoticon_data`)
    stickers from `/aweme/v1/web/im/resource/list/aggregation/`.
    """
    src = str(source or "all").strip().lower()
    if src not in ("all", "favorite", "trending"):
        return {"ok": False, "error": f"invalid_emoji_source:{src}"}

    transport = http_request_fn or default_http_request
    hdrs = {
        "Referer": "https://www.douyin.com/chat",
        "Origin": "https://www.douyin.com",
        "Accept": "application/json",
    }
    if cookie_header:
        hdrs["Cookie"] = cookie_header

    items: List[Dict[str, Any]] = []
    seen_ids = set()
    counts = {"favorite": 0, "trending": 0}
    errors_seen: List[str] = []

    if src in ("all", "favorite"):
        try:
            st, _rh, raw = transport("GET", CUSTOM_STICKER_AGGREGATION_URL, hdrs, None, timeout)
            if st == 200 and raw:
                data = json.loads(raw.decode("utf-8"))
                sc = data.get("status_code") if isinstance(data, dict) else None
                if sc not in (None, 0):
                    errors_seen.append(f"favorite_status_{sc}")
                else:
                    cs = data.get("custom_sticker_page_list") if isinstance(data, dict) else None
                    res_list = (cs or {}).get("resources") if isinstance(cs, dict) else None
                    for res_entry in (res_list if isinstance(res_list, list) else []):
                        if not isinstance(res_entry, dict):
                            continue
                        for entry in (res_entry.get("stickers") or []):
                            parsed = _parse_sticker_entry(entry, source="favorite")
                            if parsed and parsed["id"] not in seen_ids:
                                seen_ids.add(parsed["id"])
                                items.append(parsed)
                                counts["favorite"] += 1
            elif st != 200:
                errors_seen.append(f"favorite_http_{st}")
        except Exception as exc:
            errors_seen.append(f"favorite_err:{type(exc).__name__}")

    if src in ("all", "trending"):
        try:
            st, _rh, raw = transport("GET", TRENDING_STICKER_AGGREGATION_URL, hdrs, None, timeout)
            if st == 200 and raw:
                data = json.loads(raw.decode("utf-8"))
                sc = data.get("status_code") if isinstance(data, dict) else None
                if sc not in (None, 0):
                    errors_seen.append(f"trending_status_{sc}")
                else:
                    ed = data.get("emoticon_data") if isinstance(data, dict) else None
                    raw_stickers = (ed or {}).get("stickers") if isinstance(ed, dict) else None
                    for entry in (raw_stickers or []):
                        parsed = _parse_sticker_entry(entry, source="trending")
                        if parsed and parsed["id"] not in seen_ids:
                            seen_ids.add(parsed["id"])
                            items.append(parsed)
                            counts["trending"] += 1
            elif st != 200:
                errors_seen.append(f"trending_http_{st}")
        except Exception as exc:
            errors_seen.append(f"trending_err:{type(exc).__name__}")

    cap = max(1, min(200, int(limit or 50)))
    return {
        "ok": True if (items or not errors_seen) else False,
        "source": src,
        "counts": counts,
        "total": len(items),
        "items": items[:cap],
        "errors": errors_seen,
    }


def select_emoji_item(
    items: List[Dict[str, Any]],
    *,
    emoji_id: str = "",
    query: str = "",
) -> Optional[Dict[str, Any]]:
    """Select one sticker from catalog by exact ID/image_id or keyword (display_name/author/uri)."""
    eid = str(emoji_id or "").strip()
    q = str(query or "").strip().lower()
    if eid:
        for it in items:
            if str(it.get("id") or "") == eid or str(it.get("image_id") or "") == eid:
                return it
        return None
    if q:
        for it in items:
            hay = " ".join([
                str(it.get("display_name") or ""),
                str(it.get("author") or ""),
                str(it.get("id") or ""),
                str(it.get("uri") or ""),
            ]).lower()
            if q in hay:
                return it
        return None
    return None


def validate_local_gif(
    gif_path: Union[str, Path],
    *,
    max_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
) -> Dict[str, Any]:
    """Validate local GIF file extension, magic header (`GIF87a`/`GIF89a`), dimensions, and size."""
    base = validate_upload_file_path(gif_path, max_bytes=max_bytes)
    if not base.get("ok"):
        return base
    if base.get("ext") != "gif":
        return {"ok": False, "error": f"unsupported_gif_extension:.{base.get('ext') or '(none)'}"}
    p = Path(base["path"])
    try:
        with p.open("rb") as fh:
            hdr = fh.read(10)
    except OSError as exc:
        return {"ok": False, "error": f"gif_read_failed:{exc}"}
    if len(hdr) < 10 or hdr[:6] not in (b"GIF87a", b"GIF89a"):
        return {"ok": False, "error": "invalid_gif_magic_header"}
    width, height = struct.unpack("<HH", hdr[6:10])
    if width <= 0 or height <= 0:
        return {"ok": False, "error": "invalid_gif_dimensions"}
    md5_hex = compute_file_md5_hex(p)
    return {
        **base,
        "width": int(width),
        "height": int(height),
        "md5": md5_hex,
    }


def build_gif_type27_content(
    *,
    oid: str,
    skey: str,
    md5: str,
    data_size: int,
    width: int,
    height: int,
) -> Dict[str, Any]:
    """Build exact `type=27` (`aweType=2703` `ENCRYPT_PICTYRE_GIF`) JSON matching pcim `uploadImage`."""
    return {
        "resource_url": {
            "oid": str(oid),
            "skey": str(skey),
            "data_size": int(data_size),
            "md5": str(md5),
        },
        "cover_height": int(height),
        "cover_width": int(width),
        "check_pics": [],
        "md5": str(md5),
        "from_gallery": 1,
        "aweType": 2703,
    }


def run_list_emojis(
    *,
    source: str = "all",
    query: str = "",
    limit: int = 30,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    http_request_fn: Optional[HttpRequestFn] = None,
) -> Tuple[Dict[str, Any], int]:
    """Read-only `list-emojis` handler listing reusable favorite/trending `type=5` stickers."""
    t0 = time.time()
    _connect = connect_chat_fn or cdp_rt.connect_chat_hydrated
    cdp, _ensured = _connect(bring_to_front=False)
    try:
        cookie_hdr = extract_cookie_header_from_cdp(cdp)
    finally:
        cdp.close()

    cat = fetch_emoji_catalog(
        cookie_hdr,
        source=source,
        limit=max(int(limit or 30), 80) if query else int(limit or 30),
        http_request_fn=http_request_fn,
    )
    if not cat.get("ok"):
        return {
            "ok": False,
            "error": "emoji_catalog_fetch_failed",
            "errors": cat.get("errors") or [],
            "ms": round((time.time() - t0) * 1000.0, 1),
        }, EXIT_FAILED_DEFINITE

    raw_items = list(cat.get("items") or [])
    q = str(query or "").strip().lower()
    if q:
        raw_items = [
            it for it in raw_items
            if q in " ".join([
                str(it.get("display_name") or ""),
                str(it.get("author") or ""),
                str(it.get("id") or ""),
                str(it.get("uri") or ""),
            ]).lower()
        ]
    cap = max(1, min(200, int(limit or 30)))
    public_items = [sanitize_emoji_item_for_output(it) for it in raw_items[:cap]]
    return {
        "ok": True,
        "source": cat["source"],
        "counts": cat["counts"],
        "returned": len(public_items),
        "items": public_items,
        "ms": round((time.time() - t0) * 1000.0, 1),
    }, EXIT_OK


def run_say_emoji(
    chat: str,
    *,
    emoji_id: str = "",
    query: str = "",
    source: str = "all",
    gif_path: str = "",
    send: bool = False,
    task_id: Optional[str] = None,
    audit_retry: bool = False,
    max_attempts: int = 2,
    verify_timeout: float = 4.0,
    db_path: Optional[Union[Path, str]] = None,
    send_env_file: Optional[Union[Path, str]] = None,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    health_check_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    ensure_open_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    http_request_fn: Optional[HttpRequestFn] = None,
) -> Tuple[Dict[str, Any], int]:
    """
    Send a custom/trending native sticker (Route 1: zero-upload `type=5/501`) OR a local GIF
    animation (Route 2: encrypted image upload `type=27/2703`) through the controlled `say-raw` base.
    """
    clean_gif = str(gif_path or "").strip()
    clean_eid = str(emoji_id or "").strip()
    clean_query = str(query or "").strip()

    if clean_gif and (clean_eid or clean_query):
        return {
            "ok": False,
            "sent": False,
            "tab_role": "chat",
            "error": "conflicting_emoji_args",
            "detail": "Specify either --gif OR (--emoji-id / --query), not both.",
        }, EXIT_INVALID_ARG

    if not clean_gif and not clean_eid and not clean_query:
        return {
            "ok": False,
            "sent": False,
            "tab_role": "chat",
            "error": "missing_emoji_selector",
            "detail": "Provide --emoji-id, --query (for type=5 stickers), or --gif <path> (for type=27/2703).",
        }, EXIT_INVALID_ARG

    # Route 2: Local GIF upload -> type=27, aweType=2703
    if clean_gif:
        gv = validate_local_gif(clean_gif)
        if not gv.get("ok"):
            return {
                "ok": False,
                "sent": False,
                "tab_role": "chat",
                "chat": chat,
                "route": "gif_type27",
                "error": gv.get("error") or "invalid_gif",
                "gif": gv,
            }, EXIT_INVALID_ARG

        preview_content = build_gif_type27_content(
            oid="<pending_upload>",
            skey="0" * 64,
            md5=gv["md5"],
            data_size=gv["size_bytes"],
            width=gv["width"],
            height=gv["height"],
        )

        def _prepare_gif(_ctx: WriteWorkflowContext, env: Dict[str, Any]) -> Dict[str, Any]:
            conv_ctx = env.get("conv_ctx") or {}
            cookie_hdr = str(env.get("cookie_header") or "")
            acct_key = derive_upload_account_key(conv_ctx, cookie_hdr)
            uploader = MediaUploader(
                cookie_header=cookie_hdr,
                account_key=acct_key,
                http_request_fn=http_request_fn,
            )
            try:
                up = uploader.upload_file(
                    gv["path"],
                    space_name="zhenzhen",
                    file_type="image",
                    process_actions=GIF_UPLOAD_PROCESS_ACTIONS,
                )
            except UploadError as exc:
                return {"ok": False, "error": exc.code, "detail": str(exc)}
            if not up.get("uri") or not up.get("skey"):
                return {
                    "ok": False,
                    "error": "gif_upload_incomplete_encryption",
                    "detail": "CommitUploadInner did not return both Encryption.Uri and Encryption.SecretKey.",
                }
            extra = up.get("extra") if isinstance(up.get("extra"), dict) else {}
            w = _safe_int(extra.get("img_width"), gv["width"]) or gv["width"]
            h = _safe_int(extra.get("img_height"), gv["height"]) or gv["height"]
            sz = _safe_int(extra.get("img_size"), gv["size_bytes"]) or gv["size_bytes"]
            content = build_gif_type27_content(
                oid=up["uri"],
                skey=up["skey"],
                md5=up.get("md5") or gv["md5"],
                data_size=sz,
                width=w,
                height=h,
            )
            return {
                "ok": True,
                "content": content,
                "upload": {
                    "space_name": up["space_name"],
                    "uri": up["uri"],
                    "size_bytes": sz,
                    "crc32": up["crc32"],
                    "md5": up.get("md5") or gv["md5"],
                    "sts_cache_hit": up.get("sts_cache_hit", False),
                },
            }

        payload, code = send_raw_chat_message(
            chat,
            message_type=im_proto.MSG_TYPE_STORY_PICTURE,
            content_obj=preview_content,
            send=send,
            task_id=task_id,
            audit_retry=audit_retry,
            max_attempts=max_attempts,
            action_type="chat_send_emoji",
            fuse_action_type="chat_send",
            verify_timeout=verify_timeout,
            prepare_content_fn=_prepare_gif,
            db_path=db_path,
            send_env_file=send_env_file,
            connect_chat_fn=connect_chat_fn,
            health_check_fn=health_check_fn,
            ensure_open_fn=ensure_open_fn,
            http_request_fn=http_request_fn,
        )
        payload["route"] = "gif_type27"
        payload["gif"] = gv
        return payload, code

    # Route 1: Zero-upload native sticker (type=5, aweType=501)
    # Resolved lazily inside WriteWorkflowRunner step 9 (AFTER pre-browser gates & 5-state ledger
    # prechecks, reusing the single CDP session).
    def _resolve_sticker(_ctx: WriteWorkflowContext, env: Dict[str, Any]) -> Dict[str, Any]:
        cookie_hdr = str(env.get("cookie_header") or "")
        cat = fetch_emoji_catalog(cookie_hdr, source=source, limit=200, http_request_fn=http_request_fn)
        if not cat.get("ok"):
            return {
                "ok": False,
                "error": "emoji_catalog_fetch_failed",
                "exit_code": EXIT_FAILED_DEFINITE,
                "payload": {"errors": cat.get("errors") or []},
            }
        chosen = select_emoji_item(cat.get("items") or [], emoji_id=clean_eid, query=clean_query)
        if chosen is None:
            return {
                "ok": False,
                "error": f"emoji_not_found:{clean_eid or clean_query}",
                "exit_code": EXIT_INVALID_ARG,
                "payload": {"counts": cat.get("counts")},
            }
        return {
            "ok": True,
            "content": build_emoji_type5_content(chosen),
            "payload": {"emoji": sanitize_emoji_item_for_output(chosen)},
        }

    payload, code = send_raw_chat_message(
        chat,
        message_type=im_proto.MSG_TYPE_BIG_EMOJI,
        content_obj=None,
        resolve_content_fn=_resolve_sticker,
        send=send,
        task_id=task_id,
        audit_retry=audit_retry,
        max_attempts=max_attempts,
        action_type="chat_send_emoji",
        fuse_action_type="chat_send",
        verify_timeout=verify_timeout,
        db_path=db_path,
        send_env_file=send_env_file,
        connect_chat_fn=connect_chat_fn,
        health_check_fn=health_check_fn,
        ensure_open_fn=ensure_open_fn,
        http_request_fn=http_request_fn,
    )
    payload["route"] = "sticker_type5"
    return payload, code


__all__ = [
    "CUSTOM_STICKER_AGGREGATION_URL",
    "TRENDING_STICKER_AGGREGATION_URL",
    "GIF_UPLOAD_PROCESS_ACTIONS",
    "sanitize_emoji_item_for_output",
    "build_emoji_type5_content",
    "fetch_emoji_catalog",
    "select_emoji_item",
    "validate_local_gif",
    "build_gif_type27_content",
    "run_list_emojis",
    "run_say_emoji",
]
