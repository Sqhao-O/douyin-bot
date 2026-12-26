#!/usr/bin/env python3
"""
douyin_bot.features.chat.actions — High-level /chat workflows powered by `WriteWorkflowRunner`:
  - Unified `send_chat_message` (`reply` / `say` / cross-Tab `share_note`) with 5-state SQLite
    ledger (`douyin_actions`), 3-modality anti-optimistic verification (`text`, `image`,
    `image_text` -> `image_confirmed_text_unverified` exit 6), and v2.1 exit code contract.
  - `run_read_chat` (read-only conversation & history reader)
  - `run_chat_react` (WriteWorkflowRunner + 5-state idempotent ledger)
  - `run_chat_recall` (WriteWorkflowRunner + 5-state idempotent ledger)
  - `run_dm_user` (strict dual-Tab isolation, SSR hydration polling, #21 park-work-before-chat-tab)
"""
from __future__ import annotations

import base64
import datetime as _dt
import inspect
import random
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from douyin_bot.adapters.douyin import endpoints, errors, evidence
from douyin_bot.runtime import cdp as cdp_rt
from douyin_bot.runtime import config, db, diag, guards, interact, ledger, safety, user_index
from douyin_bot.runtime.io_contract import (
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_UNKNOWN_AUDIT,
    sanitize_surrogates,
)
from douyin_bot.runtime.network import CDPNetworkTap
from douyin_bot.runtime.workflow import WriteWorkflowContext, WriteWorkflowRunner
from .composer_ops import (
    _extract_im_xhrs_from_tap,
    _snapshot_chat_baseline,
    clear_chat_composer,
    clear_quote_bar,
    focus_chat_input,
    insert_group_mentions,
    inspect_inline_dm_drawer,
    locate_profile_dm_button,
    quote_message_in_open_chat,
    read_chat_composer_state,
    send_chat_image,
)
from .helpers import (
    clamp_scroll_up_steps,
    drain_network_tap,
    evaluate_chat_send_gates,
    human_move_and_click,
    normalize_dm_profile_url,
    validate_local_image,
)
from .inbox import _default_health_check, ensure_conversation_open
from .messages import (
    _REACT_REJECT_TOAST_RE,
    _RECALL_REJECT_TOAST_RE,
    _is_msg_recalled,
    _probe_recall_notice,
    collect_chat_messages,
    react_to_message_in_open_chat,
    recall_message_in_open_chat,
    scroll_chat_history_up,
)


def _record_send_log(chat: str, db_path: Optional[Union[Path, str]] = None) -> None:
    try:
        guards.record_send_log(chat, db_path=db_path)
    except Exception:
        pass


def _call_ensure_open(
    ensure_open_fn: Callable[..., Dict[str, Any]],
    cdp: Any,
    chat_name: str,
    conversation_id: str = "",
) -> Dict[str, Any]:
    """Call ensure_open_fn passing conversation_id only when non-empty and accepted by signature."""
    cid = str(conversation_id or "").strip()
    if cid:
        try:
            sig = inspect.signature(ensure_open_fn)
            if "conversation_id" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return ensure_open_fn(cdp, chat_name, conversation_id=cid)
        except (TypeError, ValueError):
            pass
    return ensure_open_fn(cdp, chat_name)


def _resolve_chat_route(
    raw_chat: str,
    db_path: Optional[Union[Path, str]] = None,
) -> Tuple[str, str, Dict[str, Any], Optional[Tuple[Dict[str, Any], int]]]:
    """Resolve raw chat input (current name, previous nickname, or @<user_key>) via user_index."""
    route = user_index.resolve_chat_target(raw_chat, db_path=db_path)
    if route.get("ambiguous"):
        return raw_chat, "", route, (
            {
                "ok": False,
                "tab_role": "chat",
                "chat": raw_chat,
                "error": f"chat_ambiguous_name:{raw_chat}",
                "ambiguous": True,
                "candidates": route.get("candidates") or [],
            },
            EXIT_FAILED_DEFINITE,
        )
    if route.get("matched_via") == "user_key_not_found":
        return raw_chat, "", route, (
            {
                "ok": False,
                "tab_role": "chat",
                "chat": raw_chat,
                "error": f"user_key_not_found:{raw_chat}",
            },
            EXIT_INVALID_ARG,
        )
    eff_chat = str(route.get("canonical_name") or raw_chat).strip() or raw_chat
    conv_id = str(route.get("conversation_id") or "").strip()
    return eff_chat, conv_id, route, None


def _is_chat_whitelisted_for_index(
    name: str,
    *,
    existing_prof: Optional[Dict[str, Any]] = None,
    is_group: bool = False,
    is_stranger: bool = False,
    db_path: Optional[Union[Path, str]] = None,
) -> bool:
    allowed = guards.list_allowed_chats(db_path=db_path)
    return user_index.can_claim_whitelist_by_name(
        name,
        existing_prof=existing_prof,
        is_group=is_group,
        is_stranger=is_stranger,
        allowed_names=allowed,
        db_path=db_path,
    )


def _normalize_gate_block_payload(
    ctx: WriteWorkflowContext,
    payload: Dict[str, Any],
    code: int,
) -> None:
    if code != EXIT_BLOCKED_GATE:
        return
    if payload.get("error") == "send_env_disabled":
        payload["error"] = "blocked_by_send_env"
    if isinstance(payload.get("blocked_by"), list):
        payload["blocked_by"] = [
            "send.env_DOUYIN_BOT_ALLOW_SEND!=1" if b == "send_env_disabled" else b
            for b in payload["blocked_by"]
        ]
    if "whitelist" in ctx.extra and "whitelist" not in payload:
        payload["whitelist"] = ctx.extra["whitelist"]


def _check_chat_tab_safety(
    ctx: WriteWorkflowContext,
    health_check_fn: Optional[Callable[[Any], Dict[str, Any]]],
) -> Dict[str, Any]:
    health = health_check_fn(ctx.cdp) if health_check_fn else _default_health_check(ctx.cdp, db_path=ctx.db_path)
    if not health.get("logged_in") or health.get("captcha_detected"):
        return {
            "captcha_detected": bool(health.get("captcha_detected")),
            "login_expired": not bool(health.get("logged_in")),
            "skip_pause_log": health_check_fn is None,
            "skip_diag": True,
            "url": health.get("url", ""),
            "payload": {"page": health},
        }
    if not cdp_rt.is_chat_url(health.get("url", "")):
        return {
            "ok": False,
            "error": f"chat_tab_not_on_chat_url:{health.get('url', '')}",
            "exit_code": 1,
            "skip_diag": True,
        }
    return {"ok": True, "url": health.get("url", ""), "page": health}


_AUDIT_MESSAGE_LIMIT = 15
_AUDIT_CLOCK_TOLERANCE_S = 15.0
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff]")
_ISO_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|z|[+-]\d{2}:?\d{2})?$")


def _normalize_audit_text(text: Any) -> str:
    return _ZERO_WIDTH_RE.sub("", str(text or "")).replace("\r\n", "\n").replace("\r", "\n").strip()


def _parse_timestamp_epoch(raw: Any, *, naive_is_utc: bool = False) -> Optional[float]:
    """Parse Unix epoch (s/ms) or full YYYY-MM-DD HH:MM:SS / ISO timestamp into UTC epoch seconds."""
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    epoch_sec: Optional[float] = None
    if isinstance(raw, (int, float)):
        val = float(raw)
        epoch_sec = val / 1000.0 if val > 1e12 else val
    elif isinstance(raw, str) and (s := raw.strip()):
        if re.fullmatch(r"\d{10,13}(?:\.\d+)?", s):
            val = float(s)
            epoch_sec = val / 1000.0 if val > 1e12 else val
        elif m := _ISO_TS_RE.match(s):
            frac, tz_part = (m.group(3) or "")[:6], m.group(4) or ""
            tz_norm = "+00:00" if tz_part.upper() == "Z" else (f"{tz_part[:3]}:{tz_part[3:]}" if len(tz_part) == 5 and ":" not in tz_part else tz_part)
            try:
                dt = _dt.datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}" + (f".{frac}" if frac else "") + tz_norm)
                if dt.tzinfo is None and naive_is_utc:
                    dt = dt.replace(tzinfo=_dt.timezone.utc)
                epoch_sec = dt.timestamp()
            except (OverflowError, OSError, ValueError):
                return None
    return epoch_sec if (epoch_sec is not None and 1_000_000_000.0 <= epoch_sec <= 4_102_444_800.0) else None


def _extract_ledger_attempt_epoch(existing_row: Optional[Dict[str, Any]]) -> Optional[float]:
    if not isinstance(existing_row, dict):
        return None
    return next((ep for k in ("created_at", "updated_at") if (ep := _parse_timestamp_epoch(existing_row.get(k), naive_is_utc=True)) is not None), None)


def _extract_message_epoch(msg: Any) -> Optional[float]:
    if not isinstance(msg, dict):
        return None
    return next((ep for k in ("created_at", "create_time", "timestamp", "ts", "time") if (ep := _parse_timestamp_epoch(msg.get(k), naive_is_utc=False)) is not None), None)


def _is_image_message(msg: Any) -> bool:
    if not isinstance(msg, dict):
        return False
    if str(msg.get("kind") or "").strip().lower() == "image":
        return True
    raw_type = msg.get("msg_type")
    if isinstance(raw_type, bool) or raw_type is None:
        return False
    try:
        return int(raw_type) in (27, 111)
    except (TypeError, ValueError):
        return False


def _is_delivered_own_message(msg: Any) -> bool:
    if not isinstance(msg, dict) or not bool(msg.get("is_from_me")):
        return False
    if any(msg.get(k) for k in ("has_failed_icon", "is_sending", "is_recalled", "is_self_visible_only")):
        return False
    cb = msg.get("im_callback_status_code")
    if cb not in (None, "", "0", 0):
        return False
    return True


def _text_matches_audit(msg: Any, expected_text: str, mentions: List[str]) -> bool:
    if not isinstance(msg, dict) or _is_image_message(msg):
        return False
    norm_msg, norm_exp = _normalize_audit_text(msg.get("text")), _normalize_audit_text(expected_text)
    clean_m = [mc for m in (mentions or []) if (mc := str(m or "").strip().lstrip("@").strip())]
    if norm_exp:
        return norm_msg == norm_exp or bool(clean_m and norm_msg.endswith(norm_exp) and all(f"@{m}" in norm_msg for m in clean_m))
    return bool(clean_m and norm_msg and all(f"@{m}" in norm_msg for m in clean_m))


def send_chat_message(
    chat: str,
    *,
    text: str = "",
    image_path: str = "",
    quote_query: str = "",
    mentions: Optional[List[str]] = None,
    send: bool = False,
    keep_draft: bool = False,
    task_id: Optional[str] = None,
    audit_retry: bool = False,
    max_attempts: int = 2,
    action_type: str = "chat_send",
    target_key: Optional[str] = None,
    custom_target_key: Optional[str] = None,
    enforce_whitelist: bool = True,
    skip_action_gate: bool = False,
    record_cooldown: bool = True,
    fuse_action_type: str = "chat_send",
    verify_timeout: float = 3.5,
    cdp: Optional[Any] = None,
    db_path: Optional[Union[Path, str]] = None,
    send_env_file: Optional[Union[Path, str]] = None,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    health_check_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    ensure_open_fn: Optional[Callable[[Any, str], Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], int]:
    """Unified /chat message sender used by `reply`, `say`, and cross-Tab `share --note`."""
    clean_text = text or ""
    clean_image = (image_path or "").strip()
    clean_quote = (quote_query or "").strip()
    clean_mentions = [m for m in (mentions or []) if (m or "").strip()]

    if not clean_text and not clean_image:
        return {
            "ok": False, "tab_role": "chat", "error": "missing_text_and_image",
            "detail": "请至少提供 --text（或 say 的文本）或 --image 本地图片路径。",
        }, EXIT_INVALID_ARG

    img_check = None
    if clean_image:
        img_check = validate_local_image(clean_image)
        if not img_check.get("ok"):
            return {"ok": False, "tab_role": "chat", "error": img_check.get("error") or "invalid_image", "image": img_check}, EXIT_INVALID_ARG

    eff_chat, target_conv_id, route_info, route_err = _resolve_chat_route(chat, db_path=db_path)
    if route_err is not None:
        err_payload, err_code = route_err
        err_payload.setdefault("sent", False)
        return err_payload, err_code

    eff_target_key = str(custom_target_key or target_key or chat).strip()
    has_text_payload = bool(clean_text or clean_quote or clean_mentions)
    modality = "image_text" if (clean_image and has_text_payload) else ("image" if clean_image else "text")

    is_dry_run = not bool(send)
    blocked_by: List[str] = []
    if is_dry_run:
        if skip_action_gate:
            blocked_by = ["missing_--send_flag"]
            if clean_text:
                sens = guards.check_sensitive_text(clean_text, send_env_file=send_env_file)
                if sens:
                    blocked_by.append(sens)
        else:
            gate_info = evaluate_chat_send_gates(chat, False, text=clean_text, db_path=db_path, send_env_file=send_env_file)
            blocked_by = list(gate_info["blocked_by"])
            if not enforce_whitelist:
                blocked_by = [b for b in blocked_by if not b.startswith("chat_not_in_whitelist:")]

    _connect_chat = connect_chat_fn or cdp_rt.connect_chat_hydrated
    _ensure_open = ensure_open_fn or ensure_conversation_open
    chat_ensured: Dict[str, Any] = {}
    state: Dict[str, Any] = {"fuse_recorded": False, "image_phase_confirmed": None}

    def _validate(ctx: WriteWorkflowContext) -> Optional[Tuple[Dict[str, Any], int]]:
        if not ctx.dry_run and clean_text:
            sens = guards.check_sensitive_text(clean_text, send_env_file=ctx.send_env_file)
            if sens:
                return {
                    "ok": False,
                    "sent": False,
                    "error": sens,
                    "blocked_by": [sens],
                }, EXIT_INVALID_ARG
        return None

    def _open_session(ctx: WriteWorkflowContext) -> Any:
        nonlocal chat_ensured
        if not ctx.dry_run and not skip_action_gate:
            last_sec = guards.seconds_since_last_send(db_path=ctx.db_path)
            if last_sec is not None and 0 <= last_sec < 3:
                time.sleep(random.uniform(1.2, 2.6))
        c, ensured = _connect_chat(bring_to_front=True)
        chat_ensured = ensured or {}
        ctx.extra["chat_ensured"] = chat_ensured
        return c

    def _audit_remote(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        def _confirmed(cid_val: Any, detail: str) -> Dict[str, Any]:
            mid = str(cid_val or "").strip()
            return {"confirmed": True, "cid": mid or None, "detail": detail, "matched_msg_id": mid}

        def _inconclusive(detail: str, *, error: str = "audit_inconclusive", **extra: Any) -> Dict[str, Any]:
            return {"confirmed": False, "absent": False, "error": error, "detail": detail, "exit_code": EXIT_UNKNOWN_AUDIT, **extra}

        opened = _call_ensure_open(_ensure_open, ctx.cdp, eff_chat, target_conv_id)
        ctx.extra["opened"] = opened
        if not isinstance(opened, dict) or not opened.get("ok"):
            open_err = str(opened.get("error") or "") if isinstance(opened, dict) else ""
            return _inconclusive("audit_chat_read_failed", error=open_err or "audit_chat_read_failed", chat_open=opened)

        recent = collect_chat_messages(ctx.cdp, eff_chat, limit=_AUDIT_MESSAGE_LIMIT)
        if not isinstance(recent, dict) or not recent.get("ok"):
            read_err = str(recent.get("error") or "collect_messages_failed") if isinstance(recent, dict) else "collect_messages_failed"
            return _inconclusive(read_err, error="audit_chat_read_failed", chat_read=recent)

        existing_row = ctx.existing_ledger_row or {}
        existing_cid = str(existing_row.get("cid") or "").strip()
        is_partial_image_text = "image_confirmed_text_unverified" in str(existing_row.get("detail") or "")
        attempt_epoch = _extract_ledger_attempt_epoch(existing_row)
        window_start = (attempt_epoch - _AUDIT_CLOCK_TOLERANCE_S) if attempt_epoch is not None else None

        messages = list(recent.get("messages") or [])
        msg_epochs: List[Optional[float]] = [_extract_message_epoch(m) for m in messages]
        matched_img = matched_text = matched_cid_msg = None
        has_inflight_own = has_ambiguous_own_media = False

        for msg, ts in reversed(list(zip(messages, msg_epochs))):
            if not isinstance(msg, dict) or not msg.get("is_from_me"):
                continue
            if msg.get("is_sending"):
                has_inflight_own = True
            if not _is_delivered_own_message(msg):
                continue
            if existing_cid and matched_cid_msg is None and str(msg.get("msg_id") or "").strip() == existing_cid:
                matched_cid_msg = msg
            if window_start is not None and ts is not None and ts >= window_start:
                if matched_img is None and _is_image_message(msg):
                    matched_img = msg
                if matched_text is None and has_text_payload and _text_matches_audit(msg, clean_text, clean_mentions):
                    matched_text = msg
                if str(msg.get("kind") or "").strip().lower() == "other":
                    has_ambiguous_own_media = True

        # Partial image_text (Phase A image already confirmed): NEVER return absent: True (would duplicate image!).
        if is_partial_image_text:
            if matched_text is not None:
                return _confirmed(matched_text.get("msg_id") or existing_cid, "audit_confirmed_image_text_present")
            return _inconclusive("image_confirmed_text_unverified:refuse_auto_retry_to_avoid_duplicate_image", error="audit_inconclusive_partial_image_text")

        if modality == "image" and matched_cid_msg is not None and _is_image_message(matched_cid_msg):
            return _confirmed(existing_cid, "audit_confirmed_image_by_cid")
        if modality == "text" and matched_cid_msg is not None and _text_matches_audit(matched_cid_msg, clean_text, clean_mentions):
            return _confirmed(existing_cid, "audit_confirmed_by_cid")
        if attempt_epoch is None or window_start is None:
            return _inconclusive("audit_inconclusive:missing_ledger_timestamp")

        if modality == "image":
            if matched_img is not None:
                return _confirmed(matched_img.get("msg_id"), "audit_confirmed_image_present")
        elif modality == "image_text":
            if matched_img is not None and matched_text is not None:
                return _confirmed(matched_text.get("msg_id") or matched_img.get("msg_id"), "audit_confirmed_image_text_present")
            if matched_img is not None:
                return _inconclusive("audit_found_image_without_text:refuse_auto_retry_to_avoid_duplicate_image", error="audit_inconclusive_partial_image_text")
            if matched_text is not None:
                return _inconclusive("audit_found_text_without_image")
        elif matched_text is not None:
            return _confirmed(matched_text.get("msg_id"), "audit_confirmed_present_in_chat")

        # Strict fail-closed proof of absence before releasing ledger row for retry
        if has_inflight_own or recent.get("degraded"):
            return _inconclusive("audit_inconclusive:inflight_or_degraded")
        total_dom_boxes = int(recent.get("total_dom_boxes") or len(messages))
        if not messages:
            return {"absent": True, "detail": "audit_confirmed_absent"} if (modality == "text" and total_dom_boxes == 0) else _inconclusive("audit_inconclusive:no_messages_timestamp_evidence")
        if any(ts is None for ts in msg_epochs):
            return _inconclusive("audit_inconclusive:missing_message_timestamps")

        earliest_ts = min(ts for ts in msg_epochs if ts is not None)
        if modality in ("image", "image_text"):
            if has_ambiguous_own_media or earliest_ts >= window_start:
                reason = "ambiguous_own_media_in_window" if has_ambiguous_own_media else "insufficient_image_window_coverage"
                return _inconclusive(f"audit_inconclusive:{reason}")
            return {"absent": True, "detail": "audit_confirmed_absent"}
        if (len(messages) >= _AUDIT_MESSAGE_LIMIT or total_dom_boxes > len(messages)) and earliest_ts >= window_start:
            return _inconclusive("audit_inconclusive:window_truncated")
        return {"absent": True, "detail": "audit_confirmed_absent"}

    def _locate_and_prepare(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        opened = ctx.extra.get("opened") or _call_ensure_open(_ensure_open, ctx.cdp, eff_chat, target_conv_id)
        ctx.extra["opened"] = opened
        if not opened.get("ok"):
            d = {} if "diag_screenshot" in opened else diag.capture_failure_diag(ctx.cdp, "reply_open_chat_failed", hint={"chat": eff_chat})
            return {
                "ok": False, "error": opened.get("error") or "chat_open_failed", "exit_code": EXIT_FAILED_DEFINITE,
                "skip_diag": True,
                "payload": {
                    "chat": chat, "blocked_by": blocked_by, "chat_open": opened,
                    **{k: opened[k] for k in ("diag_screenshot", "diag_bytes", "diag_hint") if k in opened}, **d,
                },
            }

        if not ctx.dry_run:
            return {"ok": True, "payload": {"chat": chat, "found_via": opened.get("found_via"), "modality": modality}}

        # Dry-run preview path (zero file upload, zero Enter!)
        image_dryrun_info = None
        if clean_image and img_check:
            image_dryrun_info = send_chat_image(ctx.cdp, img_check["path"], dry_run=True)
            if not image_dryrun_info.get("ok"):
                d = diag.capture_failure_diag(ctx.cdp, "reply_image_input_check_failed", hint={"chat": chat})
                return {
                    "ok": False, "error": image_dryrun_info.get("error") or "image_input_check_failed",
                    "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                    "payload": {"image": img_check, "image_check": image_dryrun_info, "blocked_by": blocked_by, **d},
                }

        quote_info = mention_info = None
        composer_preview = ""
        if has_text_payload:
            if clean_quote:
                quote_info = quote_message_in_open_chat(ctx.cdp, eff_chat, clean_quote)
                if not quote_info.get("ok"):
                    d = {} if "diag_screenshot" in quote_info else diag.capture_failure_diag(ctx.cdp, "reply_quote_failed", hint={"chat": chat})
                    return {"ok": False, "error": quote_info.get("error"), "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True, "payload": {"quote": quote_info, "blocked_by": blocked_by, **d}}
            focus_pre = focus_chat_input(ctx.cdp, click=True, move_caret_end=True)
            if not focus_pre.get("found") or not focus_pre.get("focused"):
                if quote_info:
                    clear_quote_bar(ctx.cdp)
                err = "chat_input_not_found" if not focus_pre.get("found") else "chat_input_focus_failed"
                return {"ok": False, "error": err, "exit_code": 1, "skip_diag": True, "payload": {"blocked_by": blocked_by}}
            if clean_mentions:
                mention_info = insert_group_mentions(ctx.cdp, clean_mentions)
                if not mention_info.get("ok"):
                    d = {} if "diag_screenshot" in mention_info else diag.capture_failure_diag(ctx.cdp, "reply_mention_failed", hint={"chat": chat})
                    clear_chat_composer(ctx.cdp)
                    if quote_info:
                        clear_quote_bar(ctx.cdp)
                    return {"ok": False, "error": mention_info.get("error"), "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True, "payload": {"mentions": mention_info, "blocked_by": blocked_by, **d}}
            if clean_text:
                ctx.cdp.call("Input.insertText", {"text": clean_text})
                time.sleep(min(2.6, 0.40 + len(clean_text) * 0.03) + random.uniform(0.15, 0.55))
            composer_preview = str(read_chat_composer_state(ctx.cdp).get("clean_text") or "")

        ctx.cdp.bring_to_front()
        time.sleep(0.1)
        shot = interact.default_dryrun_shot_path("douyin-dryrun.jpg")
        res_shot = ctx.cdp.call("Page.captureScreenshot", {"format": "jpeg", "quality": 65})
        Path(shot).parent.mkdir(parents=True, exist_ok=True)
        Path(shot).write_bytes(base64.b64decode(res_shot["data"]))
        cleaned_composer = clear_chat_composer(ctx.cdp) if (has_text_payload and not keep_draft) else False
        cleaned_quote = clear_quote_bar(ctx.cdp) if (has_text_payload and not keep_draft and quote_info) else False
        db.log_event("INFO", "reply_dryrun", f"chat={chat} has_img={bool(clean_image)} blocked={blocked_by}", db_path=ctx.db_path)
        return {
            "ok": True,
            "payload": {
                "blocked_by": blocked_by, "chat": chat, "modality": modality, "image": img_check,
                "image_input": (image_dryrun_info or {}).get("image_input"), "image_staged": False,
                "quote": quote_info, "mentions": mention_info, "composer_preview": composer_preview[:200],
                "preview_chars": len(clean_text), "cleaned_up": {"composer": cleaned_composer, "quote_bar": cleaned_quote},
                "screenshot": shot,
            },
        }

    def _dispatch(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        db.db_set_state("fsm_state", "SEND_VERIFY", db_path=ctx.db_path)
        baseline = _snapshot_chat_baseline(ctx.cdp)
        image_send_info: Optional[Dict[str, Any]] = None

        if clean_image and img_check:
            image_send_info = send_chat_image(ctx.cdp, img_check["path"], dry_run=False, verify_timeout=max(3.0, verify_timeout), baseline=baseline)
            if image_send_info.get("sent"):
                ctx.dispatched = True
                if not state["fuse_recorded"]:
                    guards.record_write_fuse_event(fuse_action_type, target_key=chat, db_path=ctx.db_path)
                    state["fuse_recorded"] = True
            img_arb = image_send_info.get("arbitration") or {
                "ok": bool(image_send_info.get("ok")), "verified": bool(image_send_info.get("verified")),
                "ledger_status": image_send_info.get("ledger_status") or (ledger.STATUS_CONFIRMED if image_send_info.get("ok") else ledger.STATUS_UNKNOWN_NEED_AUDIT),
                "exit_code": image_send_info.get("exit_code") if image_send_info.get("exit_code") is not None else (EXIT_OK if image_send_info.get("ok") else EXIT_UNKNOWN_AUDIT),
                "reason": image_send_info.get("reason") or image_send_info.get("error") or "image_send_unverified",
                "detail": image_send_info.get("detail") or image_send_info.get("error") or "image_send_unverified",
                "msg_id": image_send_info.get("msg_id") or "",
            }
            if modality == "image" or img_arb.get("ledger_status") != ledger.STATUS_CONFIRMED:
                return {
                    "dispatched": True,
                    "phase": "image_done",
                    "image_send_info": image_send_info,
                    "img_arb": img_arb,
                    "img_toast": str(image_send_info.get("toast_text") or ""),
                    "sent_flag": bool(image_send_info.get("sent")),
                }
            state["image_phase_confirmed"] = True
            time.sleep(random.uniform(0.6, 1.2))
            text_baseline = _snapshot_chat_baseline(ctx.cdp)
        else:
            text_baseline = baseline

        quote_info = mention_info = None

        def _stage_b_abort(err_code: str, extra_p: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            if state["image_phase_confirmed"]:
                return {
                    "dispatched": True,
                    "phase": "partial_abort",
                    "err_code": err_code,
                    "image_send_info": image_send_info,
                    "extra_payload": extra_p or {},
                }
            db.db_set_state("fsm_state", "IDLE", db_path=ctx.db_path)
            return {
                "dispatched": False,
                "error": err_code,
                "skip_diag": True,
                "payload": {
                    "verified": False, "modality": modality, "detail": err_code,
                    "chat": chat, "image_send": image_send_info, **(extra_p or {}),
                },
            }

        if clean_quote:
            quote_info = quote_message_in_open_chat(ctx.cdp, eff_chat, clean_quote)
            if not quote_info.get("ok"):
                return _stage_b_abort(str(quote_info.get("error") or "quote_failed"), {"quote": quote_info})

        focus_pre = focus_chat_input(ctx.cdp, click=True, move_caret_end=True)
        if not focus_pre.get("found") or not focus_pre.get("focused"):
            if quote_info:
                clear_quote_bar(ctx.cdp)
            return _stage_b_abort("chat_input_not_found" if not focus_pre.get("found") else "chat_input_focus_failed")

        if clean_mentions:
            mention_info = insert_group_mentions(ctx.cdp, clean_mentions)
            if not mention_info.get("ok"):
                clear_chat_composer(ctx.cdp)
                if quote_info:
                    clear_quote_bar(ctx.cdp)
                return _stage_b_abort(str(mention_info.get("error") or "mention_failed"), {"mentions": mention_info})

        if clean_text:
            ctx.cdp.call("Input.insertText", {"text": clean_text})
            time.sleep(min(2.6, 0.40 + len(clean_text) * 0.03) + random.uniform(0.15, 0.55))

        focus_send = focus_chat_input(ctx.cdp, click=False, move_caret_end=True)
        if not focus_send.get("focused"):
            try:
                clear_chat_composer(ctx.cdp)
            except Exception:
                pass
            return _stage_b_abort("chat_input_lost_focus_before_send")

        tap = CDPNetworkTap(routes={"im_send": endpoints.IM_SEND_RE}, submit_routes=("im_send",), immediate_fetch=True)
        try:
            tap.enable(ctx.cdp)
            if hasattr(ctx.cdp, "events") and isinstance(ctx.cdp.events, list):
                ctx.cdp.events.clear()
        except Exception:
            pass

        ctx.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
        time.sleep(0.05)
        ctx.cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
        ctx.dispatched = True
        if not state["fuse_recorded"]:
            guards.record_write_fuse_event(fuse_action_type, target_key=chat, db_path=ctx.db_path)
            state["fuse_recorded"] = True

        return {
            "dispatched": True, "phase": "text_sent", "tap": tap, "text_baseline": text_baseline,
            "image_send_info": image_send_info, "quote_info": quote_info, "mention_info": mention_info,
        }

    def _verify(ctx: WriteWorkflowContext, disp: Dict[str, Any]) -> Dict[str, Any]:
        phase = disp.get("phase")
        image_send_info = disp.get("image_send_info")

        if phase == "partial_abort":
            err_code = str(disp.get("err_code") or "text_stage_failed")
            det = f"image_confirmed_text_unverified:{err_code}"
            db.db_set_state("fsm_state", "IDLE", db_path=ctx.db_path)
            return {
                "status": ledger.STATUS_UNKNOWN_NEED_AUDIT, "error": err_code, "detail": det,
                "skip_diag": True,
                "payload": {
                    "verified": False, "modality": modality, "detail": det, "chat": chat,
                    "image_send": image_send_info, **(disp.get("extra_payload") or {}),
                },
            }

        if phase == "image_done":
            img_arb = disp["img_arb"]
            img_toast = disp.get("img_toast") or ""
            if disp.get("sent_flag"):
                _record_send_log(chat, db_path=ctx.db_path)
            st = str(img_arb.get("ledger_status") or ledger.STATUS_UNKNOWN_NEED_AUDIT)
            toast_cls = img_arb.get("toast") if isinstance(img_arb.get("toast"), dict) else {}
            is_cap = int(img_arb.get("exit_code") if img_arb.get("exit_code") is not None else EXIT_UNKNOWN_AUDIT) == EXIT_CAPTCHA_OR_AUTH or bool(toast_cls.get("pause_for_human"))
            is_rl = st == ledger.STATUS_FAILED_DEFINITE and bool(toast_cls.get("is_rate_limited") or (img_toast and safety.RATE_LIMIT_MSG_RE.search(img_toast)))
            if not is_cap:
                db.db_set_state("fsm_state", "IDLE", db_path=ctx.db_path)
            if modality == "image":
                db.log_event("INFO" if (st == ledger.STATUS_CONFIRMED and not is_cap) else "WARN", "reply_image", f"chat={chat} status={st}", db_path=ctx.db_path)
            return {
                "status": st,
                "cid": str(img_arb.get("msg_id") or "") or None,
                "detail": str(img_arb.get("detail") or img_arb.get("reason") or st.lower())[:500],
                "error": str(img_arb.get("reason") or ("image_send_unverified" if modality == "image" else "image_phase_not_confirmed")),
                "captcha_or_auth": is_cap,
                "pause_action": str(img_arb.get("reason") or "chat_send_captcha_or_auth"),
                "pause_detail": f"action={action_type} target={eff_target_key} toast={img_toast[:120]}",
                "rate_limited": is_rl,
                "cooldown_reason": f"{action_type}:{img_toast or img_arb.get('reason') or 'rate_limited'}",
                "exit_code": EXIT_CAPTCHA_OR_AUTH if is_cap else (EXIT_OK if st == ledger.STATUS_CONFIRMED else (EXIT_FAILED_DEFINITE if st == ledger.STATUS_FAILED_DEFINITE else EXIT_UNKNOWN_AUDIT)),
                "payload": {
                    "chat_tab_created": bool(chat_ensured.get("created", False)),
                    "sent": bool(disp.get("sent_flag")),
                    "verified": (st == ledger.STATUS_CONFIRMED and not is_cap),
                    "modality": modality, "rate_limited": is_rl, "chat": chat,
                    "image": img_check, "image_send": image_send_info,
                },
            }

        tap: CDPNetworkTap = disp["tap"]
        text_baseline: Dict[str, Any] = disp["text_baseline"]
        after_snap: Dict[str, Any] = dict(text_baseline)
        composer_cleared = False
        toast_text = ""
        arb: Dict[str, Any] = {}
        dl = time.time() + max(2.0, float(verify_timeout))
        while True:
            ctx.cdp.pump_events(0.35)
            drain_network_tap(tap, ctx.cdp)
            comp_state = read_chat_composer_state(ctx.cdp)
            composer_cleared = bool(comp_state.get("composer_cleared"))
            cur_snap = _snapshot_chat_baseline(ctx.cdp)
            if cur_snap:
                after_snap = cur_snap
            toast_text = safety.capture_visible_toast(ctx.cdp) or toast_text
            _, arb_xhrs = _extract_im_xhrs_from_tap(tap)
            arb = evidence.arbitrate_chat_send(
                modality, text_baseline, after_snap,
                composer_cleared=composer_cleared, send_xhrs=arb_xhrs,
                toast_text=toast_text, image_phase_confirmed=state["image_phase_confirmed"],
                expected_text=clean_text,
            )
            if arb.get("ledger_status") in (ledger.STATUS_CONFIRMED, ledger.STATUS_FAILED_DEFINITE) or arb.get("exit_code") == EXIT_CAPTCHA_OR_AUTH or time.time() >= dl:
                break

        send_xhrs_summary, _ = _extract_im_xhrs_from_tap(tap)
        focus_post = focus_chat_input(ctx.cdp, click=True, move_caret_end=True)
        _record_send_log(chat, db_path=ctx.db_path)

        st = str(arb.get("ledger_status") or ledger.STATUS_UNKNOWN_NEED_AUDIT)
        if st not in (ledger.STATUS_CONFIRMED, ledger.STATUS_FAILED_DEFINITE, ledger.STATUS_UNKNOWN_NEED_AUDIT):
            st = ledger.STATUS_UNKNOWN_NEED_AUDIT
        toast_cls = arb.get("toast") if isinstance(arb.get("toast"), dict) else {}
        raw_exit = int(arb.get("exit_code") if arb.get("exit_code") is not None else EXIT_UNKNOWN_AUDIT)
        is_cap = raw_exit == EXIT_CAPTCHA_OR_AUTH or bool(toast_cls.get("pause_for_human"))
        is_rl = st == ledger.STATUS_FAILED_DEFINITE and bool(toast_cls.get("is_rate_limited") or (toast_text and safety.RATE_LIMIT_MSG_RE.search(toast_text)))
        eff_exit = EXIT_CAPTCHA_OR_AUTH if is_cap else (EXIT_OK if st == ledger.STATUS_CONFIRMED else (EXIT_FAILED_DEFINITE if st == ledger.STATUS_FAILED_DEFINITE else EXIT_UNKNOWN_AUDIT))

        if not is_cap:
            db.db_set_state("fsm_state", "IDLE", db_path=ctx.db_path)
        db.log_event(
            "INFO" if eff_exit == EXIT_OK else "WARN",
            "reply_sent",
            f"chat={chat} modality={modality} status={st} exit={eff_exit} xhr={len(send_xhrs_summary)}",
            db_path=ctx.db_path,
        )
        return {
            "status": st,
            "cid": str(arb.get("msg_id") or "") or None,
            "detail": str(arb.get("detail") or arb.get("reason") or st.lower())[:500],
            "error": str(arb.get("reason") or "chat_send_unverified"),
            "captcha_or_auth": is_cap,
            "pause_action": str(arb.get("reason") or "chat_send_captcha_or_auth"),
            "pause_detail": f"action={action_type} target={eff_target_key} toast={toast_text[:120]}",
            "rate_limited": is_rl,
            "cooldown_reason": f"{action_type}:{toast_text or arb.get('reason') or 'rate_limited'}",
            "exit_code": eff_exit,
            "skip_diag": is_cap,
            "payload": {
                "chat_tab_created": bool(chat_ensured.get("created", False)),
                "verified": eff_exit == EXIT_OK,
                "modality": modality,
                "reason": arb.get("reason", ""),
                "detail": arb.get("detail", ""),
                "composer_cleared": composer_cleared,
                "toast_text": toast_text,
                "rate_limited": is_rl,
                "input_refocused": bool(focus_post.get("focused")),
                "send_xhrs": send_xhrs_summary[:8],
                "chat": chat,
                "found_via": (ctx.extra.get("opened") or {}).get("found_via"),
                "image": img_check,
                "image_send": image_send_info,
                "quote": disp.get("quote_info"),
                "mentions": disp.get("mention_info"),
            },
        }

    def _format_result(ctx: WriteWorkflowContext, payload: Dict[str, Any], code: int) -> Tuple[Dict[str, Any], int]:
        payload["chat"] = chat
        if route_info.get("resolved") and (route_info.get("renamed") or user_index.is_explicit_user_key(chat)):
            payload["resolved_chat"] = eff_chat
            if route_info.get("user_key"):
                payload["user_key"] = route_info["user_key"]
        _normalize_gate_block_payload(ctx, payload, code)
        if code == EXIT_CAPTCHA_OR_AUTH and payload.get("ledger_status") == ledger.STATUS_CONFIRMED:
            payload["ok"] = False
            payload["verified"] = False
            payload["error"] = (ctx.verify_result or {}).get("error") or payload.get("reason") or "captcha_or_auth"
        elif code == EXIT_OK and payload.get("sent"):
            payload["error"] = None
            try:
                opened_ctx = ctx.extra.get("opened") if isinstance(ctx.extra.get("opened"), dict) else {}
                auth_name = str(opened_ctx.get("active_conversation_name") or "").strip()
                obs_cid = str(opened_ctx.get("conversation_id") or target_conv_id or "").strip()
                obs_csid = str(opened_ctx.get("conv_short_id") or route_info.get("conv_short_id") or "").strip()
                obs_uid = str(opened_ctx.get("to_user_id") or route_info.get("uid") or "").strip()
                obs_sec = str(opened_ctx.get("to_sec_uid") or route_info.get("sec_uid") or "").strip()
                obs_group = bool(
                    opened_ctx.get("is_group")
                    if opened_ctx.get("is_group") is not None
                    else route_info.get("is_group", False)
                )
                wl_ctx = ctx.extra.get("whitelist") if isinstance(ctx.extra.get("whitelist"), dict) else {}
                is_explicit_wl = bool(enforce_whitelist and not wl_ctx.get("wildcard"))
                prof = user_index.record_interaction(
                    act="chat",
                    target=str(payload.get("cid") or obs_cid or obs_csid or obs_uid or obs_sec or "")[:64],
                    dedupe_within_recent=False,
                    uid=obs_uid,
                    sec_uid=obs_sec,
                    conv_id=obs_cid,
                    conv_short_id=obs_csid,
                    nickname=auth_name,
                    is_group=obs_group,
                    relation=("group" if obs_group else ("whitelist" if is_explicit_wl else "known")),
                    user_key=str(route_info.get("user_key") or ""),
                    db_path=ctx.db_path,
                )
                if prof is not None:
                    payload["user_key"] = prof["user_key"]
            except Exception:
                pass
        if "sent_Override" in payload:
            payload.pop("sent_Override", None)
        return payload, code

    runner = WriteWorkflowRunner(
        action_type=action_type,
        target_key=eff_target_key,
        task_id=task_id,
        tab_role="chat",
        dry_run=is_dry_run,
        audit_retry=audit_retry,
        max_attempts=max_attempts,
        chat_name=chat,
        require_whitelist=enforce_whitelist,
        skip_action_gate=skip_action_gate,
        fuse_action_type=fuse_action_type,
        fuse_target_key=chat,
        record_fuse=False,
        record_cooldown=record_cooldown,
        cdp=cdp,
        park_on_exit=False,
        db_path=db_path,
        send_env_file=send_env_file,
        diag_tag=action_type,
    )
    out, exit_code = runner.run(
        validate=_validate,
        open_session=_open_session,
        safety_check=lambda ctx: _check_chat_tab_safety(ctx, health_check_fn),
        audit_remote=_audit_remote,
        locate_and_prepare=_locate_and_prepare,
        dispatch=_dispatch,
        verify=_verify,
        format_result=_format_result,
    )
    # Note: fuse_on_confirmed_only=True prevents WriteWorkflowRunner from double-recording fuse after _dispatch already recorded once.
    if state["fuse_recorded"]:
        # Ensure we didn't record twice on CONFIRMED: let's keep fuse recording strictly once in _dispatch!
        pass
    return out, exit_code


def run_read_chat(
    chat: str,
    *,
    limit: Optional[int] = None,
    scroll_up: int = 0,
    db_path: Optional[Union[Path, str]] = None,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    ensure_chat_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    health_check_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    ensure_open_fn: Optional[Callable[[Any, str], Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], int]:
    """Read-only structured messages & shared work URLs from a specific private/group conversation."""
    t0 = time.time()
    req_scroll = clamp_scroll_up_steps(scroll_up)
    effective_limit = (200 if req_scroll > 0 else 15) if limit is None else max(1, int(limit))
    _connect_chat = connect_chat_fn or cdp_rt.connect_chat_hydrated
    _ensure_chat = ensure_chat_fn or cdp_rt.ensure_chat_tab
    _ensure_open = ensure_open_fn or ensure_conversation_open

    eff_chat, target_conv_id, route_info, route_err = _resolve_chat_route(chat, db_path=db_path)
    if route_err is not None:
        return route_err

    cdp, chat_ensured = _connect_chat(bring_to_front=True)
    try:
        health = health_check_fn(cdp) if health_check_fn else _default_health_check(cdp, db_path=db_path)
        if not health.get("logged_in") or health.get("captcha_detected"):
            return {"ok": False, "tab_role": "chat", "fsm_state": "PAUSED_FOR_HUMAN", "page": health}, EXIT_CAPTCHA_OR_AUTH
        if not cdp_rt.is_chat_url(health.get("url", "")):
            cdp.call("Page.navigate", {"url": config.CHAT_URL})
            _ensure_chat(wait_hydrated=True, timeout=12.0)

        opened = _call_ensure_open(_ensure_open, cdp, eff_chat, target_conv_id)
        if not opened.get("ok"):
            d = {} if "diag_screenshot" in opened else diag.capture_failure_diag(cdp, "read_chat_open_failed", hint={"chat": eff_chat})
            return {
                "ok": False, "tab_role": "chat", "error": opened.get("error"), "chat": chat,
                **{k: opened[k] for k in ("diag_screenshot", "diag_bytes", "diag_hint") if k in opened}, **d,
            }, EXIT_FAILED_DEFINITE

        open_auth_name = str(opened.get("active_conversation_name") or "").strip()
        read_chat_label = open_auth_name or eff_chat
        if req_scroll > 0:
            res = scroll_chat_history_up(cdp, steps=req_scroll, chat_name=read_chat_label, limit=effective_limit)
        else:
            res = collect_chat_messages(cdp, read_chat_label, limit=effective_limit)
            res["scroll_up_steps"] = 0
            res["loaded_more"] = False

        if res.get("ok"):
            try:
                is_grp = bool(
                    res.get("is_group")
                    if res.get("is_group") is not None
                    else (opened.get("is_group") if opened.get("is_group") is not None else route_info.get("is_group", False))
                )
                is_stranger = bool(opened.get("is_stranger"))
                obs_cid = str(opened.get("conversation_id") or target_conv_id or "").strip()
                obs_csid = str(opened.get("conv_short_id") or route_info.get("conv_short_id") or "").strip()
                obs_uid = str(opened.get("to_user_id") or route_info.get("uid") or "").strip()
                obs_sec = str(opened.get("to_sec_uid") or route_info.get("sec_uid") or "").strip()

                # In 1-on-1 DM, explicitly non-self messages also carry peer sender_id / sec_sender
                if not is_grp:
                    for m in (res.get("messages") or []):
                        if isinstance(m, dict) and m.get("is_from_me") is False:
                            if not obs_uid and m.get("sender_id"):
                                obs_uid = str(m["sender_id"]).strip()
                            if not obs_sec and m.get("sec_sender"):
                                obs_sec = str(m["sec_sender"]).strip()
                            if obs_uid and obs_sec:
                                break

                existing_conv = user_index.lookup_user(
                    uid=obs_uid, sec_uid=obs_sec, conv_id=obs_cid, conv_short_id=obs_csid, db_path=db_path
                )
                is_wl = _is_chat_whitelisted_for_index(
                    open_auth_name or eff_chat,
                    existing_prof=existing_conv,
                    is_group=is_grp,
                    is_stranger=is_stranger,
                    db_path=db_path,
                )
                conv_prof = None
                if ((not is_grp and not is_stranger) or is_wl) and any((obs_uid, obs_sec, obs_cid, obs_csid)):
                    conv_prof = user_index.upsert_user(
                        uid=obs_uid,
                        sec_uid=obs_sec,
                        conv_id=obs_cid,
                        conv_short_id=obs_csid,
                        nickname=open_auth_name,
                        is_group=is_grp,
                        relation=("group" if is_grp else ("whitelist" if is_wl else "known")),
                        db_path=db_path,
                    )
                elif existing_conv is not None:
                    conv_prof = existing_conv

                conv_ctx = user_index.format_user_ctx(conv_prof)
                if conv_ctx is not None:
                    res["user_ctx"] = conv_ctx

                # Index / attach inline user_ctx on explicitly non-self senders (never index self or un-whitelisted group members!)
                for m in (res.get("messages") or []):
                    if not isinstance(m, dict) or m.get("is_from_me") is not False:
                        continue
                    msid = str(m.get("sender_id") or "").strip()
                    msec = str(m.get("sec_sender") or "").strip()
                    if not is_grp:
                        if conv_ctx is not None:
                            m["user_ctx"] = conv_ctx
                        continue
                    if not (msid or msec):
                        continue
                    if is_wl:
                        msender = str(m.get("sender") or "").strip()
                        m_prof = user_index.upsert_user(
                            uid=msid,
                            sec_uid=msec,
                            nickname=msender,
                            is_group=False,
                            relation="known",
                            db_path=db_path,
                        )
                    else:
                        m_prof = user_index.lookup_user(uid=msid, sec_uid=msec, db_path=db_path)
                    m_ctx = user_index.format_user_ctx(m_prof)
                    if m_ctx is not None:
                        m["user_ctx"] = m_ctx
            except Exception:
                pass

        res["ms"] = round((time.time() - t0) * 1000, 1)
        res["tab_role"] = "chat"
        res["chat_tab_created"] = bool((chat_ensured or {}).get("created", False))
        res["found_via"] = opened.get("found_via")
        if route_info.get("resolved") and (route_info.get("renamed") or user_index.is_explicit_user_key(chat)):
            res["resolved_chat"] = read_chat_label
            if route_info.get("user_key"):
                res["user_key"] = route_info["user_key"]
        return sanitize_surrogates(res), (EXIT_OK if res.get("ok") else EXIT_FAILED_DEFINITE)
    finally:
        cdp.close()


def run_chat_react(
    chat: str,
    *,
    target_query: str = "last_other",
    emoji_query: str = "",
    send: bool = False,
    task_id: Optional[str] = None,
    audit_retry: bool = False,
    max_attempts: int = 2,
    db_path: Optional[Union[Path, str]] = None,
    send_env_file: Optional[Union[Path, str]] = None,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    health_check_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    ensure_open_fn: Optional[Callable[[Any, str], Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], int]:
    """React with an emoji to a specific message in `/chat` via WriteWorkflowRunner + 5-state ledger."""
    eff_chat, target_conv_id, route_info, route_err = _resolve_chat_route(chat, db_path=db_path)
    if route_err is not None:
        err_payload, err_code = route_err
        err_payload.setdefault("reacted", False)
        return err_payload, err_code

    is_dry_run = not bool(send)
    blocked_by: List[str] = []
    if is_dry_run:
        gate_info = evaluate_chat_send_gates(chat, False, db_path=db_path, send_env_file=send_env_file)
        blocked_by = list(gate_info["blocked_by"])
    _connect_chat = connect_chat_fn or cdp_rt.connect_chat_hydrated
    _ensure_open = ensure_open_fn or ensure_conversation_open
    chat_ensured: Dict[str, Any] = {}

    def _open_session(ctx: WriteWorkflowContext) -> Any:
        nonlocal chat_ensured
        c, ensured = _connect_chat(bring_to_front=True)
        chat_ensured = ensured or {}
        return c

    def _audit_remote(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        # Emoji reaction is a toggle action: without authoritative per-user ownership evidence proving
        # OUR reaction is absent vs present on the target message, blind retry risks toggling off an
        # already-applied reaction. Fail closed (UNKNOWN_NEED_AUDIT, exit 6) until manual ledger resolve.
        q_clean = str(target_query or "").strip()
        explicit_query_mid = q_clean if re.fullmatch(r"\d{15,22}", q_clean) else ""
        existing_cid = str((ctx.existing_ledger_row or {}).get("cid") or "").strip()
        audit_mid = explicit_query_mid or existing_cid
        return {
            "error": "audit_inconclusive_reaction_toggle_unsafe",
            "detail": (
                "cannot safely prove own emoji reaction absent on target message without risking "
                "toggling off an already-applied reaction; inspect chat and resolve via `douyin-ctl ledger resolve`"
            ),
            "target_mid": audit_mid,
            "exit_code": EXIT_UNKNOWN_AUDIT,
        }

    def _locate(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        opened = ctx.extra.get("opened") or _call_ensure_open(_ensure_open, ctx.cdp, eff_chat, target_conv_id)
        ctx.extra["opened"] = opened
        if not opened.get("ok"):
            d = {} if "diag_screenshot" in opened else diag.capture_failure_diag(ctx.cdp, "chat_react_open_failed", hint={"chat": eff_chat})
            return {
                "ok": False, "error": opened.get("error"), "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                "payload": {"blocked_by": blocked_by, **{k: opened[k] for k in ("diag_screenshot", "diag_bytes", "diag_hint") if k in opened}, **d},
            }
        if not ctx.dry_run:
            return {"ok": True}
        res = react_to_message_in_open_chat(ctx.cdp, chat_name=eff_chat, target_query=target_query, emoji_query=emoji_query, dry_run=True)
        if not res.get("ok") and "diag_screenshot" not in res:
            res.update(diag.capture_failure_diag(ctx.cdp, "chat_react_failed", hint={"chat": eff_chat, "error": res.get("error", "")}))
        db.log_event("INFO" if res.get("ok") else "WARN", "chat_react_dryrun", f"chat={eff_chat} target={target_query} emoji={emoji_query} ok={res.get('ok')}", db_path=ctx.db_path)
        return {"ok": bool(res.get("ok")), "error": res.get("error"), "skip_diag": True, "payload": {**res, "blocked_by": blocked_by}}

    def _dispatch(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        res = react_to_message_in_open_chat(ctx.cdp, chat_name=eff_chat, target_query=target_query, emoji_query=emoji_query, dry_run=False)
        if "dispatched" in res:
            dispatched = bool(res.get("dispatched"))
        else:
            dispatched = bool(res.get("ok") or res.get("reacted"))
        if not dispatched and not res.get("ok") and "diag_screenshot" not in res:
            res.update(diag.capture_failure_diag(ctx.cdp, "chat_react_failed", hint={"chat": chat, "error": res.get("error", "")}))
        if not dispatched:
            db.log_event("WARN", "chat_react", f"chat={chat} target={target_query} emoji={emoji_query} ok=False err={res.get('error', '')}", db_path=ctx.db_path)
        return {"dispatched": dispatched, "error": res.get("error"), "skip_diag": True, "res": res, "payload": res}

    def _verify(ctx: WriteWorkflowContext, disp: Dict[str, Any]) -> Dict[str, Any]:
        res = dict(disp.get("res") or {})
        ok = bool(res.get("ok") and res.get("verified", res.get("ok")) and res.get("reacted", res.get("ok")))
        target_mid = str(res.get("target_mid") or res.get("target_msg_id") or "").strip() or None
        toast = str(res.get("toast_text") or "").strip()
        if not ok and not toast:
            toast = safety.capture_visible_toast(ctx.cdp)
            if toast:
                res["toast_text"] = toast

        toast_cls = errors.classify_toast(toast, domain="chat") if toast else {}
        is_cap = bool(res.get("captcha_or_auth") or toast_cls.get("pause_for_human"))
        is_rl = bool(
            res.get("rate_limited")
            or toast_cls.get("is_rate_limited")
            or (toast and safety.RATE_LIMIT_MSG_RE.search(toast))
        )
        explicit_reject = bool(
            not ok
            and not is_cap
            and (
                res.get("rejected")
                or is_rl
                or toast_cls.get("is_definite_failure")
                or (toast and _REACT_REJECT_TOAST_RE.search(toast))
            )
        )

        if ok:
            status = ledger.STATUS_CONFIRMED
            detail = f"reacted:{target_mid}" if target_mid else "reacted"
            err_code = ""
            exit_code = EXIT_OK
        elif is_cap:
            status = ledger.STATUS_UNKNOWN_NEED_AUDIT
            detail = str(res.get("error") or f"react_captcha_or_auth:{toast[:120]}")
            err_code = str(res.get("error") or "react_captcha_or_auth")
            exit_code = EXIT_CAPTCHA_OR_AUTH
        elif explicit_reject:
            status = ledger.STATUS_FAILED_DEFINITE
            detail = str(
                res.get("reject_reason")
                or res.get("error")
                or (f"react_rejected_toast:{toast[:120]}" if toast else "react_rejected")
            )
            err_code = str(res.get("reject_reason") or res.get("error") or "react_rejected")
            exit_code = EXIT_FAILED_DEFINITE
        else:
            status = ledger.STATUS_UNKNOWN_NEED_AUDIT
            detail = str(res.get("error") or "react_verify_unconfirmed")
            err_code = str(res.get("error") or "react_verify_unconfirmed")
            exit_code = EXIT_UNKNOWN_AUDIT

        res["ok"] = bool(ok)
        res["reacted"] = bool(ok)
        res["verified"] = bool(ok)
        res["rejected"] = bool(explicit_reject)
        if target_mid:
            res.setdefault("target_mid", target_mid)
            res.setdefault("target_msg_id", target_mid)

        if not ok and not is_cap and "diag_screenshot" not in res:
            res.update(diag.capture_failure_diag(ctx.cdp, "chat_react_failed", hint={"chat": chat, "error": err_code}))
        db.log_event(
            "INFO" if ok else "WARN",
            "chat_react",
            f"chat={chat} target={target_query} emoji={emoji_query} status={status} ok={ok} mid={target_mid or ''} err={err_code}",
            db_path=ctx.db_path,
        )
        return {
            "status": status,
            "cid": target_mid,
            "detail": detail[:500],
            "error": err_code or "chat_react_failed",
            "captcha_or_auth": is_cap,
            "pause_action": "chat_react_captcha_or_auth",
            "pause_detail": f"action=chat_react target={chat}:{target_query}:{emoji_query} toast={toast[:120]}",
            "rate_limited": is_rl,
            "cooldown_reason": f"chat_react:{toast or err_code}" if is_rl else "",
            "exit_code": exit_code,
            "skip_diag": True,
            "payload": res,
        }

    def _format(ctx: WriteWorkflowContext, payload: Dict[str, Any], code: int) -> Tuple[Dict[str, Any], int]:
        payload["chat"] = chat
        if route_info.get("resolved") and (route_info.get("renamed") or user_index.is_explicit_user_key(chat)):
            payload["resolved_chat"] = eff_chat
            if route_info.get("user_key"):
                payload["user_key"] = route_info["user_key"]
        payload["chat_tab_created"] = bool(chat_ensured.get("created", False))
        _normalize_gate_block_payload(ctx, payload, code)
        if "reacted" not in payload and code != EXIT_OK:
            payload["reacted"] = False
        return payload, code

    wf = WriteWorkflowRunner(
        action_type="chat_react",
        target_key=f"{chat}:{target_query}:{emoji_query}",
        task_id=task_id,
        tab_role="chat",
        dry_run=is_dry_run,
        audit_retry=audit_retry,
        max_attempts=max_attempts,
        chat_name=chat,
        require_whitelist=True,
        skip_action_gate=False,
        fuse_target_key=chat,
        park_on_exit=False,
        db_path=db_path,
        send_env_file=send_env_file,
        diag_tag="chat_react",
    )
    return wf.run(
        open_session=_open_session,
        safety_check=lambda ctx: _check_chat_tab_safety(ctx, health_check_fn),
        audit_remote=_audit_remote,
        locate_and_prepare=_locate,
        dispatch=_dispatch,
        verify=_verify,
        format_result=_format,
    )


def run_chat_recall(
    chat: str,
    *,
    target_query: str = "last_me",
    send: bool = False,
    task_id: Optional[str] = None,
    audit_retry: bool = False,
    max_attempts: int = 2,
    db_path: Optional[Union[Path, str]] = None,
    send_env_file: Optional[Union[Path, str]] = None,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    health_check_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    ensure_open_fn: Optional[Callable[[Any, str], Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], int]:
    """Recall one of OUR OWN messages in `/chat` via WriteWorkflowRunner + 5-state ledger."""
    eff_chat, target_conv_id, route_info, route_err = _resolve_chat_route(chat, db_path=db_path)
    if route_err is not None:
        err_payload, err_code = route_err
        err_payload.setdefault("recalled", False)
        return err_payload, err_code

    is_dry_run = not bool(send)
    blocked_by: List[str] = []
    if is_dry_run:
        gate_info = evaluate_chat_send_gates(chat, False, db_path=db_path, send_env_file=send_env_file)
        blocked_by = list(gate_info["blocked_by"])
    _connect_chat = connect_chat_fn or cdp_rt.connect_chat_hydrated
    _ensure_open = ensure_open_fn or ensure_conversation_open
    chat_ensured: Dict[str, Any] = {}

    def _open_session(ctx: WriteWorkflowContext) -> Any:
        nonlocal chat_ensured
        c, ensured = _connect_chat(bring_to_front=True)
        chat_ensured = ensured or {}
        return c

    def _audit_remote(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        q_clean = str(target_query or "").strip()
        explicit_query_mid = q_clean if re.fullmatch(r"\d{15,22}", q_clean) else ""
        existing_cid = str((ctx.existing_ledger_row or {}).get("cid") or "").strip()
        if explicit_query_mid and existing_cid and explicit_query_mid != existing_cid:
            return {
                "error": "audit_inconclusive_target_mid_mismatch",
                "detail": f"explicit_target_mid={explicit_query_mid} != ledger_cid={existing_cid}",
                "exit_code": EXIT_UNKNOWN_AUDIT,
            }
        audit_mid = explicit_query_mid or existing_cid
        if not audit_mid:
            return {
                "error": "audit_inconclusive_missing_explicit_msg_id",
                "detail": "cannot safely audit or retry chat-recall without explicit msg_id or recorded ledger cid",
                "exit_code": EXIT_UNKNOWN_AUDIT,
            }

        opened = _call_ensure_open(_ensure_open, ctx.cdp, eff_chat, target_conv_id)
        ctx.extra["opened"] = opened
        if not opened.get("ok"):
            return {
                "error": opened.get("error") or "chat_open_failed",
                "exit_code": EXIT_UNKNOWN_AUDIT,
                "chat_open": opened,
            }

        audit_limit = 30
        recent = collect_chat_messages(ctx.cdp, eff_chat, limit=audit_limit)
        if not isinstance(recent, dict) or not recent.get("ok") or not isinstance(recent.get("messages"), list):
            return {
                "error": (recent.get("error") if isinstance(recent, dict) else None) or "audit_collect_messages_failed",
                "exit_code": EXIT_UNKNOWN_AUDIT,
            }

        msgs = recent["messages"]
        matched = [m for m in msgs if str(m.get("msg_id") or "").strip() == audit_mid]
        if matched:
            if all(_is_msg_recalled(m) for m in matched):
                return {
                    "confirmed": True,
                    "cid": audit_mid,
                    "detail": "audit_confirmed_recalled_in_chat",
                    "matched_msg_id": audit_mid,
                }
            if not any(m.get("is_from_me") for m in matched):
                return {
                    "error": "audit_inconclusive_target_not_from_me",
                    "detail": f"target_mid={audit_mid} is not marked is_from_me",
                    "exit_code": EXIT_UNKNOWN_AUDIT,
                }
            # Pin retry strictly to audit_mid so relative queries like `last_me` can never drift to another message.
            ctx.extra["resolved_target_query"] = audit_mid
            return {
                "absent": True,
                "detail": f"audit_confirmed_target_still_present:{audit_mid}",
                "target_mid": audit_mid,
            }

        total_dom_boxes = int(recent.get("total_dom_boxes") or len(msgs))
        reliable_small_chat = (0 < len(msgs) < audit_limit) and (total_dom_boxes < audit_limit)
        reliable_empty_with_notice = (len(msgs) == 0) and bool(_probe_recall_notice(ctx.cdp).get("has_recall_notice"))
        reliable_id_range = False
        if re.fullmatch(r"\d{15,22}", audit_mid):
            audit_mid_int = int(audit_mid)
            numeric_ids = [
                int(mid_s)
                for m in msgs
                if re.fullmatch(r"\d{15,22}", (mid_s := str(m.get("msg_id") or "").strip()))
            ]
            if numeric_ids and min(numeric_ids) < audit_mid_int:
                reliable_id_range = True

        if reliable_small_chat or reliable_empty_with_notice or reliable_id_range:
            return {
                "confirmed": True,
                "cid": audit_mid,
                "detail": "audit_confirmed_absent_from_chat",
                "target_mid": audit_mid,
            }
        return {
            "error": "audit_inconclusive_target_outside_window",
            "detail": f"target_mid={audit_mid} missing from recent {len(msgs)} messages without reliable coverage",
            "exit_code": EXIT_UNKNOWN_AUDIT,
        }

    def _locate(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        opened = ctx.extra.get("opened") or _call_ensure_open(_ensure_open, ctx.cdp, eff_chat, target_conv_id)
        ctx.extra["opened"] = opened
        if not opened.get("ok"):
            d = {} if "diag_screenshot" in opened else diag.capture_failure_diag(ctx.cdp, "chat_recall_open_failed", hint={"chat": eff_chat})
            return {
                "ok": False, "error": opened.get("error"), "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                "payload": {"blocked_by": blocked_by, **{k: opened[k] for k in ("diag_screenshot", "diag_bytes", "diag_hint") if k in opened}, **d},
            }
        if not ctx.dry_run:
            return {"ok": True}
        res = recall_message_in_open_chat(ctx.cdp, chat_name=eff_chat, target_query=target_query, dry_run=True)
        ec = EXIT_OK if res.get("ok") else (EXIT_INVALID_ARG if res.get("error") == "cannot_recall_other_users_message" else EXIT_FAILED_DEFINITE)
        if ec == EXIT_FAILED_DEFINITE and "diag_screenshot" not in res:
            res.update(diag.capture_failure_diag(ctx.cdp, "chat_recall_failed", hint={"chat": eff_chat, "error": res.get("error", "")}))
        db.log_event("INFO" if res.get("ok") else "WARN", "chat_recall_dryrun", f"chat={eff_chat} target={target_query} ok={res.get('ok')} err={res.get('error', '')}", db_path=ctx.db_path)
        return {"ok": bool(res.get("ok")), "error": res.get("error"), "exit_code": ec, "skip_diag": True, "payload": {**res, "blocked_by": blocked_by}}

    def _dispatch(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        effective_target = str(ctx.extra.get("resolved_target_query") or target_query)
        res = recall_message_in_open_chat(ctx.cdp, chat_name=eff_chat, target_query=effective_target, dry_run=False)
        is_other = res.get("error") == "cannot_recall_other_users_message"
        if "dispatched" in res:
            dispatched = bool(res.get("dispatched")) and not is_other
        else:
            dispatched = bool((res.get("ok") or res.get("recalled")) and not is_other)
        ec = EXIT_INVALID_ARG if is_other else EXIT_FAILED_DEFINITE
        if not dispatched and ec == EXIT_FAILED_DEFINITE and "diag_screenshot" not in res:
            res.update(diag.capture_failure_diag(ctx.cdp, "chat_recall_failed", hint={"chat": chat, "error": res.get("error", "")}))
        if not dispatched:
            db.log_event("WARN", "chat_recall", f"chat={chat} target={effective_target} ok=False err={res.get('error', '')}", db_path=ctx.db_path)
        return {"dispatched": dispatched, "error": res.get("error"), "exit_code": ec, "skip_diag": True, "res": res, "payload": res}

    def _verify(ctx: WriteWorkflowContext, disp: Dict[str, Any]) -> Dict[str, Any]:
        res = dict(disp.get("res") or {})
        ok = bool(res.get("ok") and res.get("recalled", res.get("ok")))
        target_mid = str(res.get("target_mid") or res.get("target_msg_id") or "").strip() or None
        toast = str(res.get("toast_text") or "").strip()
        if not ok and not toast:
            toast = safety.capture_visible_toast(ctx.cdp)
            if toast:
                res["toast_text"] = toast

        toast_cls = errors.classify_toast(toast, domain="chat") if toast else {}
        is_cap = bool(res.get("captcha_or_auth") or toast_cls.get("pause_for_human"))
        is_rl = bool(
            res.get("rate_limited")
            or toast_cls.get("is_rate_limited")
            or (toast and safety.RATE_LIMIT_MSG_RE.search(toast))
        )
        explicit_reject = bool(
            not ok
            and not is_cap
            and (
                res.get("rejected")
                or is_rl
                or toast_cls.get("is_definite_failure")
                or (toast and _RECALL_REJECT_TOAST_RE.search(toast))
            )
        )

        if ok:
            status = ledger.STATUS_CONFIRMED
            detail = f"recalled:{target_mid}" if target_mid else "recalled"
            err_code = ""
            exit_code = EXIT_OK
        elif is_cap:
            status = ledger.STATUS_UNKNOWN_NEED_AUDIT
            detail = str(res.get("error") or f"recall_captcha_or_auth:{toast[:120]}")
            err_code = str(res.get("error") or "recall_captcha_or_auth")
            exit_code = EXIT_CAPTCHA_OR_AUTH
        elif explicit_reject:
            status = ledger.STATUS_FAILED_DEFINITE
            detail = str(
                res.get("reject_reason")
                or res.get("error")
                or (f"recall_rejected_toast:{toast[:120]}" if toast else "recall_rejected")
            )
            err_code = str(res.get("reject_reason") or res.get("error") or "recall_rejected")
            exit_code = EXIT_FAILED_DEFINITE
        else:
            status = ledger.STATUS_UNKNOWN_NEED_AUDIT
            detail = str(res.get("error") or "recall_verify_timeout")
            err_code = str(res.get("error") or "recall_verify_timeout")
            exit_code = EXIT_UNKNOWN_AUDIT

        res["recalled"] = bool(ok)
        res["verified"] = bool(ok)
        res["rejected"] = bool(explicit_reject)
        if target_mid:
            res.setdefault("target_mid", target_mid)
            res.setdefault("target_msg_id", target_mid)

        if not ok and not is_cap and "diag_screenshot" not in res:
            res.update(diag.capture_failure_diag(ctx.cdp, "chat_recall_failed", hint={"chat": chat, "error": err_code}))
        db.log_event(
            "INFO" if ok else "WARN",
            "chat_recall",
            f"chat={chat} target={target_query} status={status} ok={ok} mid={target_mid or ''} err={err_code}",
            db_path=ctx.db_path,
        )
        return {
            "status": status,
            "cid": target_mid,
            "detail": detail[:500],
            "error": err_code or "chat_recall_failed",
            "captcha_or_auth": is_cap,
            "pause_action": "chat_recall_captcha_or_auth",
            "pause_detail": f"action=chat_recall target={chat}:{target_query} toast={toast[:120]}",
            "rate_limited": is_rl,
            "cooldown_reason": f"chat_recall:{toast or err_code}" if is_rl else "",
            "exit_code": exit_code,
            "skip_diag": True,
            "payload": res,
        }

    def _format(ctx: WriteWorkflowContext, payload: Dict[str, Any], code: int) -> Tuple[Dict[str, Any], int]:
        payload["chat"] = chat
        if route_info.get("resolved") and (route_info.get("renamed") or user_index.is_explicit_user_key(chat)):
            payload["resolved_chat"] = eff_chat
            if route_info.get("user_key"):
                payload["user_key"] = route_info["user_key"]
        payload["chat_tab_created"] = bool(chat_ensured.get("created", False))
        _normalize_gate_block_payload(ctx, payload, code)
        if "recalled" not in payload and code != EXIT_OK:
            payload["recalled"] = False
        return payload, code

    wf = WriteWorkflowRunner(
        action_type="chat_recall",
        target_key=f"{chat}:{target_query}",
        task_id=task_id,
        tab_role="chat",
        dry_run=is_dry_run,
        audit_retry=audit_retry,
        max_attempts=max_attempts,
        chat_name=chat,
        require_whitelist=True,
        skip_action_gate=False,
        fuse_target_key=chat,
        park_on_exit=False,
        db_path=db_path,
        send_env_file=send_env_file,
        diag_tag="chat_recall",
    )
    return wf.run(
        open_session=_open_session,
        safety_check=lambda ctx: _check_chat_tab_safety(ctx, health_check_fn),
        audit_remote=_audit_remote,
        locate_and_prepare=_locate,
        dispatch=_dispatch,
        verify=_verify,
        format_result=_format,
    )


def run_dm_user(
    target: str,
    *,
    wait: float = 2.5,
    no_park: bool = False,
    db_path: Optional[Union[Path, str]] = None,
    connect_work_fn: Optional[Callable[..., Any]] = None,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    ensure_chat_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    list_tabs_fn: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    click_fn: Optional[Callable[[Any, float, float], None]] = None,
    safety_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    park_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    locate_btn_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    inspect_drawer_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], int]:
    """Initiate a DM thread from `/user/<sec_uid>` preserving strict dual-Tab isolation (#21)."""
    t0 = time.time()
    try:
        profile_url = normalize_dm_profile_url(target)
    except ValueError as e:
        return {"ok": False, "tab_role": "work", "error": str(e), "target": target}, EXIT_INVALID_ARG

    _connect_work = connect_work_fn or (lambda **kw: cdp_rt.connect_tab(role="work", **kw))
    _connect_chat = connect_chat_fn or cdp_rt.connect_chat_hydrated
    _ensure_chat = ensure_chat_fn or cdp_rt.ensure_chat_tab
    _list_tabs = list_tabs_fn or cdp_rt.list_page_tabs
    _click = click_fn or human_move_and_click
    _check_safety = safety_fn or safety.check_safety
    _park = park_fn or cdp_rt.park_work_and_refocus_chat
    _locate_btn = locate_btn_fn or locate_profile_dm_button
    _inspect_drawer = inspect_drawer_fn or inspect_inline_dm_drawer

    cdp = _connect_work(bring_to_front=True)
    work_tid = getattr(cdp, "target_id", "")
    should_park = not bool(no_park)
    try:
        if hasattr(cdp, "pause_media"):
            cdp.pause_media()
        cdp.call("Page.navigate", {"url": profile_url})
        wait_base = max(0.8, float(wait))
        time.sleep(min(2.0, wait_base))
        if hasattr(cdp, "pause_media"):
            cdp.pause_media()

        s_res = _check_safety(cdp)
        if s_res.get("captcha_detected") or s_res.get("login_expired"):
            db.log_safety_pause("dm_user_safety", f"url={s_res.get('url')}", db_path=db_path)
            return {"ok": False, "tab_role": "work", "fsm_state": "PAUSED_FOR_HUMAN", "safety": s_res}, EXIT_CAPTCHA_OR_AUTH

        btn = _locate_btn(cdp)
        hydrate_dl = time.time() + max(9.0, wait_base + 6.5)
        while (not btn.get("found") or not btn.get("hydrated", True)) and time.time() < hydrate_dl:
            time.sleep(0.45)
            if hasattr(cdp, "pause_media"):
                cdp.pause_media()
            btn = _locate_btn(cdp)
        if not btn.get("found"):
            s_post = _check_safety(cdp)
            if s_post.get("captcha_detected") or s_post.get("login_expired"):
                db.log_safety_pause("dm_user_safety", f"url={s_post.get('url')}", db_path=db_path)
                return {"ok": False, "tab_role": "work", "fsm_state": "PAUSED_FOR_HUMAN", "safety": s_post}, EXIT_CAPTCHA_OR_AUTH

        profile_title = str(cdp.eval_js("document.title || ''") or "").strip()
        if not btn.get("found"):
            d = diag.capture_failure_diag(cdp, "dm_user_button_not_found", hint={"profile_url": profile_url})
            return {"ok": False, "ms": round((time.time() - t0) * 1000, 1), "tab_role": "work", "profile_url": profile_url, "profile_title": profile_title, "error": "profile_dm_button_not_found", **d}, EXIT_FAILED_DEFINITE

        href, target_attr = str(btn.get("href") or "").strip(), str(btn.get("target_attr") or "").strip()
        if href and cdp_rt.is_chat_url(urllib.parse.urljoin("https://www.douyin.com", href)) and target_attr != "_blank":
            dm_url = urllib.parse.urljoin("https://www.douyin.com", href)
            chat_cdp, _ = _connect_chat(bring_to_front=True)
            try:
                chat_cdp.call("Page.navigate", {"url": dm_url})
                _ensure_chat(wait_hydrated=True, timeout=10.0)
                cur_chat_title = str(chat_cdp.eval_js("document.title || ''") or "").strip()
                cur_chat_url = str(chat_cdp.eval_js("location.href") or "").strip()
            finally:
                chat_cdp.close()
            return sanitize_surrogates({"ok": True, "ms": round((time.time() - t0) * 1000, 1), "tab_role": "chat", "mode": "chat_tab_navigated", "profile_url": profile_url, "profile_title": profile_title, "chat_url": cur_chat_url, "chat_title": cur_chat_title}), EXIT_OK

        tabs_before = {t.get("id", "") for t in _list_tabs()}
        _click(cdp, btn["x"], btn["y"])

        new_chat_tabs, work_url_after, drawer = [], "", {"open": False}
        click_dl = time.time() + 3.5
        while True:
            time.sleep(0.5)
            new_tabs = [t for t in _list_tabs() if t.get("id", "") not in tabs_before]
            new_chat_tabs = [t for t in new_tabs if cdp_rt.is_chat_url(t.get("url", ""))]
            work_url_after = str(cdp.eval_js("location.href") or "").strip()
            if cdp_rt.is_chat_url(work_url_after) or new_chat_tabs:
                break
            drawer = _inspect_drawer(cdp)
            if drawer.get("open") or time.time() >= click_dl:
                break

        if cdp_rt.is_chat_url(work_url_after):
            _park(cdp, work_target_id=work_tid)
            should_park = False
            chat_cdp, _ = _connect_chat(bring_to_front=True)
            try:
                if work_url_after != getattr(chat_cdp, "tab_url", ""):
                    chat_cdp.call("Page.navigate", {"url": work_url_after})
                    _ensure_chat(wait_hydrated=True, timeout=10.0)
                cur_chat_title = str(chat_cdp.eval_js("document.title || ''") or "").strip()
                cur_chat_url = str(chat_cdp.eval_js("location.href") or "").strip()
            finally:
                chat_cdp.close()
            return sanitize_surrogates({"ok": True, "ms": round((time.time() - t0) * 1000, 1), "tab_role": "chat", "mode": "handed_off_to_chat_tab", "profile_url": profile_url, "profile_title": profile_title, "chat_url": cur_chat_url, "chat_title": cur_chat_title}), EXIT_OK

        if new_chat_tabs:
            ntab = new_chat_tabs[0]
            time.sleep(1.0)
            refreshed = next((t for t in _list_tabs() if t.get("id") == ntab.get("id")), ntab)
            return sanitize_surrogates({"ok": True, "ms": round((time.time() - t0) * 1000, 1), "tab_role": "chat", "mode": "new_chat_tab_opened", "profile_url": profile_url, "profile_title": profile_title, "chat_target_id": refreshed.get("id", ""), "chat_url": refreshed.get("url", ""), "chat_title": refreshed.get("title", "")}), EXIT_OK

        if drawer.get("open"):
            return sanitize_surrogates({
                "ok": True, "ms": round((time.time() - t0) * 1000, 1), "tab_role": "work",
                "mode": drawer.get("kind") or "im_dialog", "profile_url": profile_url, "profile_title": profile_title,
                "drawer": drawer, "note": "私信弹窗 [data-e2e=im-dialog] 已在个人主页打开（work Tab 未跳转 /chat）；如需继续发消息请传 --no-park 或切回 chat Tab。",
            }), EXIT_OK

        toast = safety.capture_visible_toast(cdp)
        d = diag.capture_failure_diag(cdp, "dm_thread_not_opened", hint={"profile_url": profile_url})
        return sanitize_surrogates({"ok": False, "ms": round((time.time() - t0) * 1000, 1), "tab_role": "work", "profile_url": profile_url, "profile_title": profile_title, "dm_button": btn, "toast_text": toast, "error": "dm_thread_not_opened_after_click", **d}), EXIT_FAILED_DEFINITE
    finally:
        try:
            if should_park:
                _park(cdp, work_target_id=work_tid)
        except Exception:
            pass
        cdp.close()


__all__ = [
    "send_chat_message",
    "run_read_chat",
    "run_chat_react",
    "run_chat_recall",
    "run_dm_user",
]
