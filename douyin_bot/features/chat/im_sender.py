#!/usr/bin/env python3
"""
douyin_bot.features.chat.im_sender — Controlled native IM `cmd 100` (`say-raw`) sender.

Enforces ALL repository safety & anti-abuse invariants:
  - Strict `message_type` allowlist & high-risk denylist + per-type Schema validation BEFORE any I/O.
  - Full `WriteWorkflowRunner` 12-step lifecycle (`send.env`, FSM, chat whitelist, cooldown, write fuse,
    account fingerprint lock, SQLite 5-state idempotent ledger, `--task-id` -> deterministic `client_message_id`).
  - Default `dry-run` outputs redacted preview (NEVER prints `skey`, `ticket`, or signed URLs) and sends ZERO packets.
  - Post-send verification checks BOTH `imapi.douyin.com` protobuf `SendMessageResponseBody` AND `/chat`
    DOM/Fiber readback (red exclamation mark circuit breaker -> `FAILED_DEFINITE` exit 4; ambiguous/timeout ->
    `UNKNOWN_NEED_AUDIT` exit 6; `--audit-retry` checks readback before releasing).
"""
from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from douyin_bot.adapters.douyin import im_proto
from douyin_bot.runtime import cdp as cdp_rt
from douyin_bot.runtime import db, guards, ledger, safety
from douyin_bot.runtime.io_contract import (
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_UNKNOWN_AUDIT,
)
from douyin_bot.runtime.workflow import WriteWorkflowContext, WriteWorkflowRunner
from .actions import (
    _AUDIT_CLOCK_TOLERANCE_S,
    _AUDIT_MESSAGE_LIMIT,
    _call_ensure_open,
    _check_chat_tab_safety,
    _extract_ledger_attempt_epoch,
    _extract_message_epoch,
    _is_delivered_own_message,
    _normalize_gate_block_payload,
    _record_send_log,
    _resolve_chat_route,
)
from .composer_ops import _snapshot_chat_baseline
from .helpers import call_js_file, evaluate_chat_send_gates
from .im_upload import HttpRequestFn, default_http_request, extract_cookie_header_from_cdp, sanitize_upload_error
from .inbox import ensure_conversation_open


def probe_conversation_context(cdp: Any, conversation_id: str = "") -> Dict[str, Any]:
    """Read open conversation's `conv_id`, `short_id`, `conv_type`, `inbox_type`, and `ticket` (in-memory only)."""
    args: Dict[str, Any] = {"action": "conversation_context"}
    if conversation_id:
        args["conversation_id"] = str(conversation_id)
    res = call_js_file(cdp, "chat_probe.js", args=args)
    return res if isinstance(res, dict) else {"ok": False, "error": "conversation_context_probe_failed"}


def _dispatch_cmd100_http(
    *,
    cookie_header: str,
    conv_ctx: Dict[str, Any],
    message_type: int,
    content_json: str,
    client_message_id: str,
    ext: Optional[Dict[str, str]] = None,
    mentioned_users: Optional[List[int]] = None,
    ref_msg_info: Optional[Dict[str, Any]] = None,
    http_request_fn: Optional[HttpRequestFn] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Encode and POST a binary protobuf `cmd 100` request to `imapi.douyin.com/v1/message/send`."""
    conv_id = str(conv_ctx.get("conversation_id") or "").strip()
    short_id_raw = str(conv_ctx.get("conv_short_id") or "0").strip()
    try:
        short_id = int(short_id_raw)
    except ValueError:
        short_id = 0
    conv_type = int(conv_ctx.get("conv_type") or 1)
    inbox_type = int(conv_ctx.get("inbox_type") or 0)
    ticket = str(conv_ctx.get("ticket") or "").strip()
    device_id = str(conv_ctx.get("device_id") or "").strip()

    if not conv_id or short_id <= 0 or not ticket:
        return {
            "ok": False,
            "dispatched": False,
            "error": "missing_conversation_send_context",
            "detail": f"Missing required IM context (has_conv_id={bool(conv_id)}, short_id>0={short_id > 0}, has_ticket={bool(ticket)}).",
        }

    send_body_bytes = im_proto.encode_send_message_request_body(
        conversation_id=conv_id,
        conversation_type=conv_type,
        conversation_short_id=short_id,
        content=content_json,
        message_type=int(message_type),
        ticket=ticket,
        client_message_id=client_message_id,
        ext=ext,
        mentioned_users=mentioned_users,
        ref_msg_info=ref_msg_info,
    )
    seq_id = int(time.time() * 1000) + random.randint(1, 999)
    req_bytes = im_proto.encode_im_send_request(
        send_body_bytes,
        sequence_id=seq_id,
        inbox_type=inbox_type,
        device_id=device_id,
        device_platform=str(conv_ctx.get("device_platform") or im_proto.IM_DEFAULT_DEVICE_PLATFORM),
        auth_type=int(conv_ctx.get("auth_type") or im_proto.IM_AUTH_TYPE_SESSION),
        biz=str(conv_ctx.get("biz") or im_proto.IM_DEFAULT_BIZ),
    )

    req_headers = {
        "Content-Type": "application/x-protobuf",
        "Accept": "application/x-protobuf",
        "Origin": "https://www.douyin.com",
        "Referer": "https://www.douyin.com/chat",
    }
    if cookie_header:
        req_headers["Cookie"] = cookie_header

    transport = http_request_fn or default_http_request
    try:
        http_status, _resp_hdrs, raw_resp = transport(
            "POST",
            im_proto.IM_SEND_URL,
            req_headers,
            req_bytes,
            float(timeout),
        )
    except Exception as exc:
        return {
            "ok": False,
            "dispatched": True,
            "transport_error": sanitize_upload_error(str(exc))[:200],
            "http_status": 0,
            "decoded": None,
        }

    decoded = im_proto.decode_im_response(raw_resp)
    return {
        "ok": bool(http_status == 200 and decoded.get("ok")),
        "dispatched": True,
        "http_status": int(http_status or 0),
        "sequence_id": seq_id,
        "decoded": decoded,
    }


def _find_matching_readback_msg(
    raw_probe: Optional[Dict[str, Any]],
    *,
    server_msg_id: str = "",
    client_msg_id: str = "",
    expected_msg_type: Optional[int] = None,
    baseline: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    if not isinstance(raw_probe, dict) or not raw_probe.get("ok"):
        return None
    items = list(raw_probe.get("items") or [])
    for it in items:
        if not isinstance(it, dict):
            continue
        sid = str(it.get("server_id") or it.get("msg_id") or "").strip()
        cid = str(it.get("client_id") or "").strip()
        if server_msg_id and sid == server_msg_id:
            return it
        if client_msg_id and cid == client_msg_id:
            return it
    if expected_msg_type is not None:
        tail = raw_probe.get("tail_msg")
        if isinstance(tail, dict) and tail.get("is_from_me") and tail.get("msg_type") == expected_msg_type:
            tail_sid = str(tail.get("server_id") or tail.get("msg_id") or "").strip()
            tail_cid = str(tail.get("client_id") or "").strip()
            if server_msg_id and tail_sid and tail_sid != server_msg_id:
                return None
            if client_msg_id and tail_cid and tail_cid != client_msg_id:
                return None
            if isinstance(baseline, dict):
                base_key = str(baseline.get("baseline_tail_msg_key") or "").strip()
                tail_key = str(raw_probe.get("tail_msg_key") or tail_sid or tail_cid or "").strip()
                if base_key and tail_key == base_key:
                    return None
                base_tail = baseline.get("tail_msg") if isinstance(baseline.get("tail_msg"), dict) else {}
                base_sid = str(base_tail.get("server_id") or base_tail.get("msg_id") or "").strip()
                base_cid = str(base_tail.get("client_id") or "").strip()
                if base_sid and tail_sid and tail_sid == base_sid:
                    return None
                if base_cid and tail_cid and tail_cid == base_cid:
                    return None
                base_self = baseline.get("baseline_self_count")
                cur_self = raw_probe.get("self_count")
                if isinstance(base_self, int) and isinstance(cur_self, int) and cur_self <= base_self:
                    return None
            return tail
    return None


def send_raw_chat_message(
    chat: str,
    *,
    message_type: int,
    content_obj: Any,
    ext: Optional[Dict[str, str]] = None,
    mentioned_users: Optional[List[int]] = None,
    ref_msg_info: Optional[Dict[str, Any]] = None,
    send: bool = False,
    task_id: Optional[str] = None,
    audit_retry: bool = False,
    max_attempts: int = 2,
    action_type: str = "chat_send_raw",
    fuse_action_type: str = "chat_send",
    verify_timeout: float = 4.0,
    resolve_content_fn: Optional[Callable[[WriteWorkflowContext, Dict[str, Any]], Dict[str, Any]]] = None,
    prepare_content_fn: Optional[Callable[[WriteWorkflowContext, Dict[str, Any]], Dict[str, Any]]] = None,
    cdp: Optional[Any] = None,
    db_path: Optional[Union[Path, str]] = None,
    send_env_file: Optional[Union[Path, str]] = None,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    health_check_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    ensure_open_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    http_request_fn: Optional[HttpRequestFn] = None,
) -> Tuple[Dict[str, Any], int]:
    """
    Controlled native `cmd 100` IM message sender (`say-raw`) and shared write primitive for
    `say-file` (type=150) and `say-emoji` (type=5/27).

    `prepare_content_fn` (optional) is invoked ONLY after all pre-browser gates pass and ONLY
    when `dry_run=False` (e.g. to perform media upload right before `cmd 100` dispatch).
    """
    # 1. Fail-fast static allowlist + Schema validation BEFORE touching browser or network
    if (prepare_content_fn is None and resolve_content_fn is None) or content_obj is not None:
        v = im_proto.validate_raw_message_payload(message_type, content_obj)
        if not v.get("ok"):
            return {
                "ok": False,
                "sent": False,
                "tab_role": "chat",
                "chat": chat,
                "message_type": message_type,
                **v,
            }, EXIT_INVALID_ARG
        validated_content: Dict[str, Any] = v["content"]
        msg_kind = str(v.get("kind") or "raw")
    else:
        if isinstance(message_type, bool) or message_type is None:
            return {"ok": False, "sent": False, "tab_role": "chat", "error": "invalid_message_type"}, EXIT_INVALID_ARG
        mtype_chk = int(message_type)
        if mtype_chk in im_proto.FORBIDDEN_MESSAGE_TYPES:
            return {
                "ok": False,
                "sent": False,
                "tab_role": "chat",
                "error": f"forbidden_message_type:{mtype_chk}",
                "reason": im_proto.FORBIDDEN_MESSAGE_TYPES[mtype_chk],
            }, EXIT_INVALID_ARG
        if mtype_chk not in im_proto.ALLOWED_RAW_MESSAGE_TYPES:
            return {
                "ok": False,
                "sent": False,
                "tab_role": "chat",
                "error": f"message_type_not_whitelisted:{mtype_chk}",
            }, EXIT_INVALID_ARG
        validated_content = {}
        msg_kind = "raw"

    mtype = int(message_type)
    text_to_check = str(validated_content.get("text") or "") if mtype == im_proto.MSG_TYPE_TEXT else ""
    if mtype == im_proto.MSG_TYPE_STORY_OBJECT:
        text_to_check = str(validated_content.get("name") or "")

    eff_chat, target_conv_id, _route_info, route_err = _resolve_chat_route(chat, db_path=db_path)
    if route_err is not None:
        err_payload, err_code = route_err
        err_payload.setdefault("sent", False)
        return err_payload, err_code

    is_dry_run = not bool(send)
    blocked_by: List[str] = []
    if is_dry_run:
        gate_info = evaluate_chat_send_gates(
            chat,
            False,
            text=text_to_check,
            db_path=db_path,
            send_env_file=send_env_file,
        )
        blocked_by = list(gate_info["blocked_by"])

    _connect_chat = connect_chat_fn or cdp_rt.connect_chat_hydrated
    _ensure_open = ensure_open_fn or ensure_conversation_open
    state: Dict[str, Any] = {
        "fuse_recorded": False,
        "conv_ctx": None,
        "cookie_header": None,
        "final_content": validated_content,
        "msg_kind": msg_kind,
        "resolved_extra_payload": {},
    }

    def _validate(ctx: WriteWorkflowContext) -> Optional[Tuple[Dict[str, Any], int]]:
        if not ctx.dry_run and text_to_check:
            sens = guards.check_sensitive_text(text_to_check, send_env_file=ctx.send_env_file)
            if sens:
                return {
                    "ok": False,
                    "sent": False,
                    "error": sens,
                    "blocked_by": [sens],
                }, EXIT_INVALID_ARG
        return None

    def _open_session(ctx: WriteWorkflowContext) -> Any:
        if not ctx.dry_run:
            last_sec = guards.seconds_since_last_send(db_path=ctx.db_path)
            if last_sec is not None and 0 <= last_sec < 3:
                time.sleep(random.uniform(1.0, 2.2))
        c, ensured = _connect_chat(bring_to_front=True)
        ctx.extra["chat_ensured"] = ensured or {}
        return c

    def _audit_remote(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        opened = _call_ensure_open(_ensure_open, ctx.cdp, eff_chat, target_conv_id)
        ctx.extra["opened"] = opened
        if not isinstance(opened, dict) or not opened.get("ok"):
            return {
                "confirmed": False,
                "absent": False,
                "error": "audit_chat_open_failed",
                "detail": "Unable to open conversation for read-only audit.",
                "exit_code": EXIT_UNKNOWN_AUDIT,
            }
        expected_conv_id = str(opened.get("conversation_id") or target_conv_id or "").strip()
        conv_ctx = probe_conversation_context(ctx.cdp, conversation_id=expected_conv_id)
        conv_id = str(conv_ctx.get("conversation_id") or "").strip()
        if not conv_ctx.get("ok") or not conv_id or (expected_conv_id and conv_id != expected_conv_id):
            return {
                "confirmed": False,
                "absent": False,
                "error": "audit_conversation_context_mismatch",
                "detail": f"Audit conversation context mismatch (expected={expected_conv_id!r}, actual={conv_id!r}).",
                "exit_code": EXIT_UNKNOWN_AUDIT,
            }
        expected_client_id = im_proto.derive_client_message_id(
            ctx.task_id,
            conv_id,
            mtype,
            is_auto=ctx.task_id_is_auto,
        )
        existing_row = ctx.existing_ledger_row or {}
        existing_cid = str(existing_row.get("cid") or "").strip()

        raw_probe = call_js_file(ctx.cdp, "chat_probe.js", args={"action": "messages", "limit": _AUDIT_MESSAGE_LIMIT})
        if not isinstance(raw_probe, dict) or not raw_probe.get("ok"):
            return {
                "confirmed": False,
                "absent": False,
                "error": "audit_chat_read_failed",
                "detail": "Failed to read recent messages during audit.",
                "exit_code": EXIT_UNKNOWN_AUDIT,
            }

        for it in raw_probe.get("items") or []:
            if not isinstance(it, dict) or not it.get("is_from_me"):
                continue
            sid = str(it.get("server_id") or it.get("msg_id") or "").strip()
            cid = str(it.get("client_id") or "").strip()
            matched_id = bool(
                (existing_cid and (sid == existing_cid or cid == existing_cid))
                or (not ctx.task_id_is_auto and cid == expected_client_id)
            )
            if matched_id:
                cb_code = it.get("im_callback_status_code")
                if it.get("is_self_visible_only") or (cb_code not in (None, "", "0", 0)):
                    ctx.existing_ledger_row = ledger.mark(
                        ctx.task_id,
                        ctx.target_key,
                        ctx.action_type,
                        ledger.STATUS_FAILED_DEFINITE,
                        cid=sid or existing_cid or expected_client_id,
                        detail="audit_found_shadow_filtered_ghost",
                        db_path=ctx.db_path,
                    )
                    return {
                        "confirmed": False,
                        "absent": False,
                        "error": "im_send_shadow_filtered",
                        "detail": "audit_found_shadow_filtered_ghost",
                        "shadow_filtered": True,
                        "exit_code": EXIT_FAILED_DEFINITE,
                    }
                if it.get("has_failed_icon"):
                    return {"absent": True, "detail": "audit_found_failed_red_icon_safe_to_retry"}
                if _is_delivered_own_message(it):
                    return {
                        "confirmed": True,
                        "cid": sid or existing_cid or expected_client_id,
                        "detail": "audit_confirmed_raw_message_delivered",
                    }

        # Fail-closed check: verify strict full-timestamp window coverage before releasing retry
        attempt_epoch = _extract_ledger_attempt_epoch(existing_row)
        if attempt_epoch is None or raw_probe.get("degraded"):
            return {
                "confirmed": False,
                "absent": False,
                "error": "audit_inconclusive",
                "detail": "audit_inconclusive:missing_timestamp_or_degraded",
                "exit_code": EXIT_UNKNOWN_AUDIT,
            }
        window_start = attempt_epoch - _AUDIT_CLOCK_TOLERANCE_S
        items = list(raw_probe.get("items") or [])
        epochs = [_extract_message_epoch(m) for m in items]
        if any(it.get("is_from_me") and it.get("is_sending") for it in items if isinstance(it, dict)):
            return {
                "confirmed": False,
                "absent": False,
                "error": "audit_inconclusive",
                "detail": "audit_inconclusive:inflight_own_message",
                "exit_code": EXIT_UNKNOWN_AUDIT,
            }
        total_dom_boxes = int(raw_probe.get("total_dom_boxes") or len(items))
        if not items:
            if total_dom_boxes == 0 and not ctx.task_id_is_auto:
                return {"absent": True, "detail": "audit_confirmed_client_id_absent"}
            return {
                "confirmed": False,
                "absent": False,
                "error": "audit_inconclusive",
                "detail": "audit_inconclusive:no_messages_timestamp_evidence",
                "exit_code": EXIT_UNKNOWN_AUDIT,
            }
        if any(e is None for e in epochs):
            return {
                "confirmed": False,
                "absent": False,
                "error": "audit_inconclusive",
                "detail": "audit_inconclusive:missing_message_timestamps",
                "exit_code": EXIT_UNKNOWN_AUDIT,
            }
        earliest_ts = min(e for e in epochs if e is not None)
        if (len(items) >= _AUDIT_MESSAGE_LIMIT or total_dom_boxes > len(items)) and earliest_ts >= window_start:
            return {
                "confirmed": False,
                "absent": False,
                "error": "audit_inconclusive",
                "detail": "audit_inconclusive:window_coverage_insufficient",
                "exit_code": EXIT_UNKNOWN_AUDIT,
            }
        # If explicit task_id was used and deterministic client_message_id was absent across covered window -> safe absent
        if not ctx.task_id_is_auto:
            return {"absent": True, "detail": "audit_confirmed_client_id_absent"}
        return {
            "confirmed": False,
            "absent": False,
            "error": "audit_inconclusive",
            "detail": "audit_inconclusive:auto_task_id_cannot_dedupe",
            "exit_code": EXIT_UNKNOWN_AUDIT,
        }

    def _locate_and_prepare(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        opened = ctx.extra.get("opened") or _call_ensure_open(_ensure_open, ctx.cdp, eff_chat, target_conv_id)
        ctx.extra["opened"] = opened
        if not isinstance(opened, dict) or not opened.get("ok"):
            return {
                "ok": False,
                "error": (opened.get("error") if isinstance(opened, dict) else None) or "chat_open_failed",
                "exit_code": EXIT_FAILED_DEFINITE,
                "payload": {"chat": chat, "blocked_by": blocked_by, "chat_open": opened},
            }

        expected_conv_id = str(opened.get("conversation_id") or target_conv_id or "").strip()
        conv_ctx = probe_conversation_context(ctx.cdp, conversation_id=expected_conv_id)
        if not conv_ctx.get("ok") or not conv_ctx.get("conversation_id"):
            return {
                "ok": False,
                "error": conv_ctx.get("error") or "conversation_context_unavailable",
                "exit_code": EXIT_FAILED_DEFINITE,
                "payload": {"chat": chat, "expected_conversation_id": expected_conv_id, "blocked_by": blocked_by},
            }
        actual_conv_id = str(conv_ctx.get("conversation_id") or "").strip()
        if expected_conv_id and actual_conv_id != expected_conv_id:
            return {
                "ok": False,
                "error": "conversation_context_mismatch",
                "exit_code": EXIT_FAILED_DEFINITE,
                "payload": {
                    "chat": chat,
                    "expected_conversation_id": expected_conv_id,
                    "actual_conversation_id": actual_conv_id,
                    "blocked_by": blocked_by,
                },
            }
        if not conv_ctx.get("ticket"):
            return {
                "ok": False,
                "error": "conversation_ticket_missing",
                "exit_code": EXIT_FAILED_DEFINITE,
                "payload": {"chat": chat, "conversation_id": actual_conv_id, "blocked_by": blocked_by},
            }
        state["conv_ctx"] = conv_ctx

        if resolve_content_fn is not None:
            cookie_hdr = extract_cookie_header_from_cdp(ctx.cdp)
            state["cookie_header"] = cookie_hdr
            res = resolve_content_fn(ctx, {"conv_ctx": conv_ctx, "cookie_header": cookie_hdr})
            if not isinstance(res, dict) or not res.get("ok"):
                err_extra = res.get("payload") if isinstance(res, dict) and isinstance(res.get("payload"), dict) else {}
                return {
                    "ok": False,
                    "error": (res.get("error") if isinstance(res, dict) else None) or "resolve_content_failed",
                    "exit_code": int((res.get("exit_code") if isinstance(res, dict) else None) or EXIT_FAILED_DEFINITE),
                    "payload": {**err_extra, "chat": chat, "blocked_by": blocked_by},
                }
            v_res = im_proto.validate_raw_message_payload(mtype, res.get("content"))
            if not v_res.get("ok"):
                return {
                    "ok": False,
                    "error": v_res.get("error") or "resolved_content_schema_invalid",
                    "exit_code": EXIT_INVALID_ARG,
                    "payload": {"chat": chat, "blocked_by": blocked_by, **v_res},
                }
            state["final_content"] = v_res["content"]
            state["msg_kind"] = str(v_res.get("kind") or state["msg_kind"])
            if isinstance(res.get("payload"), dict):
                state["resolved_extra_payload"] = dict(res["payload"])
            resolved_txt = (
                str(state["final_content"].get("text") or "")
                if mtype == im_proto.MSG_TYPE_TEXT
                else (str(state["final_content"].get("name") or "") if mtype == im_proto.MSG_TYPE_STORY_OBJECT else "")
            )
            if not ctx.dry_run and resolved_txt:
                sens_hit = guards.check_sensitive_text(resolved_txt, send_env_file=ctx.send_env_file)
                if sens_hit:
                    return {
                        "ok": False,
                        "error": sens_hit,
                        "exit_code": EXIT_INVALID_ARG,
                        "payload": {"chat": chat, "blocked_by": [sens_hit]},
                    }

        client_msg_id = im_proto.derive_client_message_id(
            ctx.task_id,
            actual_conv_id,
            mtype,
            is_auto=ctx.task_id_is_auto,
        )
        state["client_message_id"] = client_msg_id

        if ctx.dry_run:
            return {
                "ok": True,
                "payload": {
                    **state["resolved_extra_payload"],
                    "chat": chat,
                    "sent": False,
                    "blocked_by": blocked_by,
                    "message_type": mtype,
                    "kind": state["msg_kind"],
                    "conversation_id": actual_conv_id,
                    "conv_short_id": conv_ctx.get("conv_short_id", ""),
                    "conv_type": conv_ctx.get("conv_type"),
                    "inbox_type": conv_ctx.get("inbox_type"),
                    "has_ticket": True,
                    "client_message_id": client_msg_id,
                    "content_preview": im_proto.redact_content_for_preview(state["final_content"]),
                },
            }

        return {
            "ok": True,
            "payload": {
                **state["resolved_extra_payload"],
                "chat": chat,
                "message_type": mtype,
                "kind": state["msg_kind"],
                "conversation_id": actual_conv_id,
                "client_message_id": client_msg_id,
            },
        }

    def _dispatch(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        conv_ctx = state["conv_ctx"]
        client_msg_id = state["client_message_id"]
        baseline = _snapshot_chat_baseline(ctx.cdp)
        cookie_hdr = state["cookie_header"] if isinstance(state.get("cookie_header"), str) else extract_cookie_header_from_cdp(ctx.cdp)

        final_content = dict(state["final_content"])
        upload_summary: Optional[Dict[str, Any]] = None
        if prepare_content_fn is not None:
            prep_res = prepare_content_fn(ctx, {"conv_ctx": conv_ctx, "cookie_header": cookie_hdr})
            if not isinstance(prep_res, dict) or not prep_res.get("ok"):
                return {
                    "dispatched": False,
                    "ok": False,
                    "error": (prep_res.get("error") if isinstance(prep_res, dict) else None) or "prepare_content_failed",
                    "detail": (prep_res.get("detail") if isinstance(prep_res, dict) else "") or "Media upload/preparation failed before cmd 100 dispatch.",
                    "exit_code": EXIT_FAILED_DEFINITE,
                    "ledger_status": ledger.STATUS_FAILED_DEFINITE,
                    "upload": (prep_res.get("upload") if isinstance(prep_res, dict) else None),
                }
            final_content = dict(prep_res["content"])
            upload_summary = prep_res.get("upload")
            # Re-validate final assembled content against strict Schema before sending!
            recheck = im_proto.validate_raw_message_payload(mtype, final_content)
            if not recheck.get("ok"):
                return {
                    "dispatched": False,
                    "ok": False,
                    "error": recheck.get("error") or "assembled_content_schema_invalid",
                    "detail": recheck.get("detail") or "Assembled content failed strict schema validation.",
                    "exit_code": EXIT_FAILED_DEFINITE,
                    "ledger_status": ledger.STATUS_FAILED_DEFINITE,
                    "upload": upload_summary,
                }

        state["final_content"] = final_content
        content_json = json.dumps(final_content, ensure_ascii=False, separators=(",", ":"))

        db.db_set_state("fsm_state", "SEND_VERIFY", db_path=ctx.db_path)
        send_res = _dispatch_cmd100_http(
            cookie_header=cookie_hdr,
            conv_ctx=conv_ctx,
            message_type=mtype,
            content_json=content_json,
            client_message_id=client_msg_id,
            ext=ext,
            mentioned_users=mentioned_users,
            ref_msg_info=ref_msg_info,
            http_request_fn=http_request_fn,
        )
        if not send_res.get("dispatched"):
            db.db_set_state("fsm_state", "IDLE", db_path=ctx.db_path)
            return {
                "dispatched": False,
                "ok": False,
                "error": str(send_res.get("error") or "dispatch_aborted_before_send"),
                "detail": str(send_res.get("detail") or ""),
                "exit_code": EXIT_FAILED_DEFINITE,
                "baseline": baseline,
                "send_res": send_res,
                "upload": upload_summary,
                "client_message_id": client_msg_id,
            }

        ctx.dispatched = True
        if not state["fuse_recorded"]:
            guards.record_write_fuse_event(fuse_action_type, target_key=chat, db_path=ctx.db_path)
            state["fuse_recorded"] = True

        return {
            "dispatched": True,
            "baseline": baseline,
            "send_res": send_res,
            "upload": upload_summary,
            "client_message_id": client_msg_id,
        }

    def _verify(ctx: WriteWorkflowContext, disp: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        disp = disp if isinstance(disp, dict) else (ctx.dispatch_result or {})
        send_res = disp.get("send_res") or {}
        baseline = disp.get("baseline") or {}
        base_err_icons = int(baseline.get("baseline_error_icon_count") or 0)
        client_msg_id = str(disp.get("client_message_id") or "")
        http_status = int(send_res.get("http_status") or 0)
        decoded = send_res.get("decoded") if isinstance(send_res.get("decoded"), dict) else None
        send_body = (decoded.get("send_message_body") if isinstance(decoded, dict) else None) or {}
        server_msg_id = str(send_body.get("server_message_id") or "").strip()
        outer_sc = decoded.get("status_code") if isinstance(decoded, dict) else None
        inner_status = send_body.get("status")
        check_code = send_body.get("check_code")
        check_msg = str(send_body.get("check_message") or "").strip()

        base_payload: Dict[str, Any] = {
            **state["resolved_extra_payload"],
            "chat": chat,
            "sent": False,
            "message_type": mtype,
            "kind": state["msg_kind"],
            "conversation_id": (state.get("conv_ctx") or {}).get("conversation_id", ""),
            "client_message_id": client_msg_id,
            "msg_id": server_msg_id,
            "http_status": http_status,
            "im_status_code": outer_sc,
            "send_status": inner_status,
            "check_code": check_code,
            "check_message": check_msg,
            "log_id": (decoded or {}).get("log_id", ""),
            "content_preview": im_proto.redact_content_for_preview(state["final_content"]),
        }
        if disp.get("upload"):
            base_payload["upload"] = disp["upload"]

        # Transport timeout / network error -> UNKNOWN_NEED_AUDIT (exit 6), NEVER auto-resend!
        if send_res.get("transport_error") or http_status == 0:
            db.db_set_state("fsm_state", "IDLE", db_path=ctx.db_path)
            return {
                "ok": False,
                "status": ledger.STATUS_UNKNOWN_NEED_AUDIT,
                "exit_code": EXIT_UNKNOWN_AUDIT,
                "error": "im_send_transport_unknown",
                "detail": str(send_res.get("transport_error") or "http_status=0"),
                "cid": server_msg_id or client_msg_id,
                "payload": {**base_payload, "verified": False},
            }

        # Auth / captcha rejection
        if http_status in (401, 403) or outer_sc in (1, 2, 100):
            return {
                "ok": False,
                "status": ledger.STATUS_FAILED_DEFINITE,
                "captcha_or_auth": True,
                "pause_action": "im_raw_send_auth",
                "pause_detail": f"http={http_status} status_code={outer_sc}",
                "exit_code": EXIT_CAPTCHA_OR_AUTH,
                "error": "im_send_auth_rejected",
                "detail": f"http={http_status} status_code={outer_sc} desc={(decoded or {}).get('error_desc', '')}",
                "payload": {**base_payload, "verified": False},
            }

        # Definite server rejection (HTTP 4xx/5xx, non-zero outer status_code, or non-zero send status/check_code)
        check_parsed = (
            send_body.get("check_message_parsed")
            if isinstance(send_body.get("check_message_parsed"), dict)
            else im_proto.parse_send_check_message(check_msg)
        )
        if check_parsed.get("rejected"):
            db.db_set_state("fsm_state", "IDLE", db_path=ctx.db_path)
            cb_sc = check_parsed.get("status_code")
            cb_rc = check_parsed.get("raw_check_code")
            return {
                "ok": False,
                "status": ledger.STATUS_FAILED_DEFINITE,
                "exit_code": EXIT_FAILED_DEFINITE,
                "error": "im_send_shadow_filtered",
                "detail": f"Server callback rejected/shadow-filtered message (callback_status={cb_sc}, raw_check_code={cb_rc}).",
                "cid": server_msg_id or client_msg_id,
                "payload": {
                    **base_payload,
                    "verified": False,
                    "shadow_filtered": True,
                    "callback_status_code": cb_sc,
                    "raw_check_code": cb_rc,
                },
            }

        if http_status >= 400 or (outer_sc is not None and outer_sc != 0) or (inner_status not in (0, None)) or (check_code not in (0, None)):
            db.db_set_state("fsm_state", "IDLE", db_path=ctx.db_path)
            rate_limited = bool(
                (check_msg and safety.RATE_LIMIT_MSG_RE.search(check_msg))
                or outer_sc in (11, 13, 14)
                or inner_status in (3, 4)
            )
            return {
                "ok": False,
                "status": ledger.STATUS_FAILED_DEFINITE,
                "exit_code": EXIT_FAILED_DEFINITE,
                "error": "im_send_rejected",
                "detail": f"http={http_status} outer={outer_sc} send_status={inner_status} check_code={check_code} msg={check_msg}",
                "rate_limited": rate_limited,
                "cooldown_reason": f"im_raw_rate_limited:{check_code or outer_sc}" if rate_limited else "",
                "payload": {**base_payload, "verified": False, "rate_limited": rate_limited},
            }

        # Readback verification on /chat (detect red exclamation mark circuit breaker + Fiber delivery!)
        dl = time.time() + max(1.0, float(verify_timeout))
        matched_item: Optional[Dict[str, Any]] = None
        after_err_icons = base_err_icons
        toast_text = ""

        while time.time() < dl:
            try:
                ctx.cdp.pump_events(0.25)
            except Exception:
                pass
            toast_text = safety.capture_visible_toast(ctx.cdp) or toast_text
            raw_probe = call_js_file(ctx.cdp, "chat_probe.js", args={"action": "messages", "limit": 15})
            if isinstance(raw_probe, dict) and raw_probe.get("ok"):
                after_err_icons = int(raw_probe.get("error_icon_count") or 0)
                matched_item = _find_matching_readback_msg(
                    raw_probe,
                    server_msg_id=server_msg_id,
                    client_msg_id=client_msg_id,
                    expected_msg_type=mtype,
                    baseline=baseline,
                )
                if after_err_icons > base_err_icons or (matched_item and matched_item.get("has_failed_icon")):
                    break
                if matched_item and (
                    matched_item.get("is_self_visible_only")
                    or (matched_item.get("im_callback_status_code") not in (None, "", "0", 0))
                ):
                    break
                if matched_item and matched_item.get("is_delivered") and not matched_item.get("is_sending"):
                    break
            time.sleep(0.25)

        if toast_text:
            base_payload["toast_text"] = toast_text

        # Hard circuit breaker: red exclamation mark on send -> FAILED_DEFINITE immediately!
        if after_err_icons > base_err_icons or (matched_item and matched_item.get("has_failed_icon")):
            db.db_set_state("fsm_state", "IDLE", db_path=ctx.db_path)
            return {
                "ok": False,
                "status": ledger.STATUS_FAILED_DEFINITE,
                "exit_code": EXIT_FAILED_DEFINITE,
                "error": "chat_send_failed_red_icon",
                "detail": f"Detected red failure exclamation icon after cmd 100 dispatch (before={base_err_icons}, after={after_err_icons}).",
                "cid": server_msg_id or client_msg_id,
                "payload": {
                    **base_payload,
                    "verified": False,
                    "has_failed_icon": True,
                    "readback_item": matched_item,
                },
            }

        # Hard shadow-filter / ghost-message circuit breaker on Fiber readback (`s:visible` / `visible_code=1` / `im_callback_status_code!=0`)
        if matched_item and (
            matched_item.get("is_self_visible_only")
            or (matched_item.get("im_callback_status_code") not in (None, "", "0", 0))
        ):
            db.db_set_state("fsm_state", "IDLE", db_path=ctx.db_path)
            return {
                "ok": False,
                "status": ledger.STATUS_FAILED_DEFINITE,
                "exit_code": EXIT_FAILED_DEFINITE,
                "error": "im_send_shadow_filtered",
                "detail": (
                    f"Readback detected sender-only shadow-filtered ghost message "
                    f"(is_self_visible_only={matched_item.get('is_self_visible_only')}, "
                    f"im_callback_status_code={matched_item.get('im_callback_status_code')})."
                ),
                "cid": server_msg_id or client_msg_id,
                "payload": {
                    **base_payload,
                    "verified": False,
                    "shadow_filtered": True,
                    "is_self_visible_only": bool(matched_item.get("is_self_visible_only")),
                    "im_callback_status_code": matched_item.get("im_callback_status_code"),
                    "readback_item": matched_item,
                },
            }

        # Authoritative Tier A protobuf confirmation (server_message_id > 0 & status=0) + clean readback
        if server_msg_id and outer_sc == 0 and inner_status in (0, None):
            readback_confirmed = bool(matched_item and matched_item.get("is_delivered"))
            _record_send_log(chat, db_path=ctx.db_path)
            db.db_set_state("fsm_state", "IDLE", db_path=ctx.db_path)
            return {
                "ok": True,
                "status": ledger.STATUS_CONFIRMED,
                "exit_code": EXIT_OK,
                "cid": server_msg_id,
                "detail": "im_cmd100_confirmed_with_readback" if readback_confirmed else "im_cmd100_server_id_confirmed",
                "payload": {
                    **base_payload,
                    "sent": True,
                    "verified": True,
                    "readback_confirmed": readback_confirmed,
                    "readback_kind": (matched_item or {}).get("kind"),
                },
            }

        # Ambiguous response (HTTP 200 but missing server_message_id & no definitive failure) -> UNKNOWN_NEED_AUDIT (6)
        db.db_set_state("fsm_state", "IDLE", db_path=ctx.db_path)
        return {
            "ok": False,
            "status": ledger.STATUS_UNKNOWN_NEED_AUDIT,
            "exit_code": EXIT_UNKNOWN_AUDIT,
            "error": "im_send_unverified",
            "detail": "cmd 100 response lacked authoritative server_message_id; audit read-chat before retrying.",
            "cid": client_msg_id,
            "payload": {**base_payload, "verified": False},
        }

    def _cleanup(ctx: WriteWorkflowContext) -> None:
        try:
            if db.db_get_state("fsm_state", "IDLE", db_path=ctx.db_path) == "SEND_VERIFY":
                db.db_set_state("fsm_state", "IDLE", db_path=ctx.db_path)
        except Exception:
            pass

    runner = WriteWorkflowRunner(
        action_type=action_type,
        target_key=chat,
        task_id=task_id,
        tab_role="chat",
        dry_run=is_dry_run,
        audit_retry=audit_retry,
        max_attempts=max_attempts,
        text_to_check="",
        chat_name=chat,
        require_whitelist=True,
        fuse_action_type=fuse_action_type,
        fuse_target_key=chat,
        record_fuse=False,
        record_cooldown=True,
        ledger_block_exit_code=EXIT_UNKNOWN_AUDIT,
        cdp=cdp,
        park_on_exit=False,
        db_path=db_path,
        send_env_file=send_env_file,
        diag_tag=f"im_raw_{mtype}",
    )

    def _format(ctx: WriteWorkflowContext, payload: Dict[str, Any], code: int) -> Tuple[Dict[str, Any], int]:
        for ek, ev in state["resolved_extra_payload"].items():
            payload.setdefault(ek, ev)
        payload["chat"] = chat
        payload["message_type"] = mtype
        payload.setdefault("sent", False)
        _normalize_gate_block_payload(ctx, payload, code)
        return payload, code

    payload, code = runner.run(
        validate=_validate,
        open_session=_open_session,
        safety_check=lambda ctx: _check_chat_tab_safety(ctx, health_check_fn),
        audit_remote=_audit_remote,
        locate_and_prepare=_locate_and_prepare,
        dispatch=_dispatch,
        verify=_verify,
        cleanup=_cleanup,
        format_result=_format,
    )
    return payload, code


__all__ = [
    "probe_conversation_context",
    "send_raw_chat_message",
]
