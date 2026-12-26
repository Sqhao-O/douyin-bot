#!/usr/bin/env python3
"""
douyin_bot.adapters.douyin.im_proto — Pure-Python Douyin IM Protobuf (cmd 100) codec,
strict message_type allowlist/denylist, per-type content Schema validators, and deterministic
client_message_id derivation.

Zero external dependencies (Python 3.11+ standard library only).
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Protocol Constants (Live-verified against Douyin Web pcim & MIT douim spec)
# ---------------------------------------------------------------------------
IM_CMD_SEND_MESSAGE = 100
IM_REFER_PC = 3
IM_AUTH_TYPE_SESSION = 1
IM_DEFAULT_SDK_VERSION = "0.1.8"
IM_DEFAULT_BUILD_NUMBER = "0d50935:feat/pc-im-group"
IM_DEFAULT_DEVICE_PLATFORM = "douyin_pc"
IM_DEFAULT_BIZ = "douyin_web"
IM_DEFAULT_ACCESS = "web_sdk"
IM_SEND_URL = "https://imapi.douyin.com/v1/message/send"

# Message type constants
MSG_TYPE_BIG_EMOJI = 5
MSG_TYPE_TEXT = 7
MSG_TYPE_VOICE = 17
MSG_TYPE_STORY_PICTURE = 27
MSG_TYPE_STORY_VIDEO = 30
MSG_TYPE_STORY_OBJECT = 150

# High-risk / forbidden message types that MUST ALWAYS be rejected by say-raw
FORBIDDEN_MESSAGE_TYPES: Dict[int, str] = {
    1: "system_message_forbidden",
    17: "web_pc_voice_shadow_filtered_10502",  # Live canary #42: Refer.PC type=17 hits callback 10502 + s:visible ghost msg
    28: "coupon_red_packet_forbidden",
    502: "location_share_forbidden",
    507: "voip_chatroom_invite_forbidden",
    1001: "group_notice_forbidden",
    1002: "group_greet_forbidden",
    1004: "group_announcement_forbidden",
    1005: "push_guide_forbidden",
    1006: "system_compat_forbidden",
    1007: "danger_warning_forbidden",
    2000: "action_command_forbidden",
    2601: "red_packet_forbidden",
    9995: "group_invite_forbidden",
    9996: "group_invite_card_forbidden",
    9998: "group_owner_invite_forbidden",
}

# Controlled allowlist for say-raw (every allowed type requires a dedicated Schema validator)
ALLOWED_RAW_MESSAGE_TYPES = frozenset({
    MSG_TYPE_BIG_EMOJI,     # 5  (custom/trending/interactive emoji)
    MSG_TYPE_TEXT,          # 7  (plain text)
    MSG_TYPE_STORY_PICTURE, # 27 (encrypted image / GIF aweType=2702|2703)
    MSG_TYPE_STORY_OBJECT,  # 150 (native file aweType=15001)
})

ALLOWED_EMOJI_AWE_TYPES = frozenset({500, 501, 502, 507, 508, 510})
ALLOWED_PICTURE_AWE_TYPES = frozenset({2700, 2702, 2703})

_HEX32_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)
_HEX_SECRET_RE = re.compile(r"^[0-9a-f]{16,128}$", re.IGNORECASE)
_FORBIDDEN_CONTENT_KEYS = frozenset({
    "red_packet",
    "hongbao",
    "packet_id",
    "order_no",
    "transfer_amount",
    "latitude",
    "longitude",
    "aweme_invite_card",
    "group_invite",
})

_SECRET_PREVIEW_KEYS = frozenset({
    "skey",
    "secret_key",
    "secretkey",
    "secret_access_key",
    "session_token",
    "sessiontoken",
    "access_key_id",
    "accesskeyid",
    "ticket",
    "token",
    "inline_sign",
    "encryption_key",
    "encryptionkey",
    "auth",
})


# ---------------------------------------------------------------------------
# Pure-Python Protobuf Wire Primitives
# ---------------------------------------------------------------------------

def encode_varint(value: int) -> bytes:
    """Encode a signed/unsigned 64-bit integer using standard protobuf base-128 varint."""
    v = int(value)
    if v < 0:
        v &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def decode_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    """Decode a protobuf varint starting at `pos`, returning `(unsigned_val, next_pos)`."""
    val = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift >= 70:
            raise ValueError("protobuf_varint_overflow")
    raise ValueError("protobuf_varint_truncated")


def _to_signed_int64(val: int) -> int:
    if val >= (1 << 63):
        return val - (1 << 64)
    return val


def _to_signed_int32(val: int) -> int:
    v32 = val & 0xFFFFFFFF
    if v32 >= (1 << 31):
        return v32 - (1 << 32)
    return v32


def encode_field_varint(field_num: int, value: int) -> bytes:
    return encode_varint((int(field_num) << 3) | 0) + encode_varint(int(value))


def encode_field_bytes(field_num: int, payload: bytes) -> bytes:
    data = bytes(payload)
    return encode_varint((int(field_num) << 3) | 2) + encode_varint(len(data)) + data


def encode_field_str(field_num: int, text: str) -> bytes:
    return encode_field_bytes(field_num, str(text).encode("utf-8"))


def encode_field_map_str(field_num: int, mapping: Optional[Dict[str, str]]) -> bytes:
    if not mapping:
        return b""
    chunks: List[bytes] = []
    for k, v in mapping.items():
        entry = encode_field_str(1, str(k)) + encode_field_str(2, str(v))
        chunks.append(encode_field_bytes(field_num, entry))
    return b"".join(chunks)


def decode_fields(buf: bytes) -> List[Tuple[int, int, Any]]:
    """
    Decode top-level protobuf wire fields into a list of `(field_num, wire_type, value)`.
    Handles wire types 0 (varint), 1 (64-bit), 2 (length-delimited), and 5 (32-bit).
    """
    pos = 0
    n = len(buf)
    fields: List[Tuple[int, int, Any]] = []
    while pos < n:
        tag, pos = decode_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 7
        if field_num <= 0:
            raise ValueError("protobuf_invalid_field_number")
        if wire_type == 0:
            val, pos = decode_varint(buf, pos)
            fields.append((field_num, wire_type, val))
        elif wire_type == 1:
            if pos + 8 > n:
                raise ValueError("protobuf_fixed64_truncated")
            fields.append((field_num, wire_type, buf[pos : pos + 8]))
            pos += 8
        elif wire_type == 2:
            ln, pos = decode_varint(buf, pos)
            if pos + ln > n:
                raise ValueError("protobuf_bytes_truncated")
            fields.append((field_num, wire_type, buf[pos : pos + ln]))
            pos += ln
        elif wire_type == 5:
            if pos + 4 > n:
                raise ValueError("protobuf_fixed32_truncated")
            fields.append((field_num, wire_type, buf[pos : pos + 4]))
            pos += 4
        else:
            raise ValueError(f"protobuf_unsupported_wire_type:{wire_type}")
    return fields


# ---------------------------------------------------------------------------
# Douyin IM cmd 100 Request / Response Codecs
# ---------------------------------------------------------------------------

def encode_referenced_message_info(
    referenced_message_id: int,
    *,
    hint: str = "",
    root_message_id: Optional[int] = None,
    root_message_conv_index: Optional[int] = None,
    ext: Optional[Dict[str, str]] = None,
) -> bytes:
    """Encode `im_proto.ReferencedMessageInfo` (field 11 of SendMessageRequestBody)."""
    parts = [
        encode_field_varint(1, int(referenced_message_id)),
        encode_field_str(2, str(hint or "")),
    ]
    if root_message_id is not None:
        parts.append(encode_field_varint(3, int(root_message_id)))
    if root_message_conv_index is not None:
        parts.append(encode_field_varint(4, int(root_message_conv_index)))
    if ext:
        parts.append(encode_field_map_str(5, ext))
    return b"".join(parts)


def encode_send_message_request_body(
    *,
    conversation_id: str,
    conversation_type: int,
    conversation_short_id: int,
    content: str,
    message_type: int,
    ticket: str,
    client_message_id: str,
    ext: Optional[Dict[str, str]] = None,
    mentioned_users: Optional[Sequence[int]] = None,
    ignore_badge_count: bool = False,
    ref_msg_info: Optional[Dict[str, Any]] = None,
) -> bytes:
    """
    Encode `im_proto.SendMessageRequestBody` using exact verified field numbers:
      1: conversation_id (string)
      2: conversation_type (int32)
      3: conversation_short_id (int64)
      4: content (string — serialized JSON)
      5: ext (map<string, string>)
      6: message_type (int32)
      7: ticket (string)
      8: client_message_id (string)
      9: mentioned_users (repeated int64)
     10: ignore_badge_count (bool)
     11: ref_msg_info (ReferencedMessageInfo)
    """
    parts: List[bytes] = [
        encode_field_str(1, str(conversation_id)),
        encode_field_varint(2, int(conversation_type)),
        encode_field_varint(3, int(conversation_short_id)),
        encode_field_str(4, str(content)),
    ]
    if ext:
        parts.append(encode_field_map_str(5, {str(k): str(v) for k, v in ext.items()}))
    parts.extend([
        encode_field_varint(6, int(message_type)),
        encode_field_str(7, str(ticket)),
        encode_field_str(8, str(client_message_id)),
    ])
    if mentioned_users:
        for uid in mentioned_users:
            parts.append(encode_field_varint(9, int(uid)))
    if ignore_badge_count:
        parts.append(encode_field_varint(10, 1))
    if isinstance(ref_msg_info, dict) and ref_msg_info.get("referenced_message_id"):
        ref_bytes = encode_referenced_message_info(
            int(ref_msg_info["referenced_message_id"]),
            hint=str(ref_msg_info.get("hint") or ""),
            root_message_id=int(ref_msg_info["root_message_id"]) if ref_msg_info.get("root_message_id") is not None else None,
            root_message_conv_index=(
                int(ref_msg_info["root_message_conv_index"])
                if ref_msg_info.get("root_message_conv_index") is not None
                else None
            ),
            ext=ref_msg_info.get("ext") if isinstance(ref_msg_info.get("ext"), dict) else None,
        )
        parts.append(encode_field_bytes(11, ref_bytes))
    return b"".join(parts)


def encode_im_send_request(
    send_body_bytes: bytes,
    *,
    sequence_id: int,
    inbox_type: int = 0,
    device_id: str = "",
    sdk_version: str = IM_DEFAULT_SDK_VERSION,
    refer: int = IM_REFER_PC,
    build_number: str = IM_DEFAULT_BUILD_NUMBER,
    device_platform: str = IM_DEFAULT_DEVICE_PLATFORM,
    auth_type: int = IM_AUTH_TYPE_SESSION,
    biz: str = IM_DEFAULT_BIZ,
    access: str = IM_DEFAULT_ACCESS,
    token: str = "",
    headers: Optional[Dict[str, str]] = None,
) -> bytes:
    """Wrap `SendMessageRequestBody` in `RequestBody` (field 100) and `Request` (cmd=100)."""
    req_body = encode_field_bytes(IM_CMD_SEND_MESSAGE, send_body_bytes)
    parts: List[bytes] = [
        encode_field_varint(1, IM_CMD_SEND_MESSAGE),
        encode_field_varint(2, int(sequence_id)),
        encode_field_str(3, str(sdk_version)),
    ]
    if token:
        parts.append(encode_field_str(4, str(token)))
    parts.extend([
        encode_field_varint(5, int(refer)),
        encode_field_varint(6, int(inbox_type)),
        encode_field_str(7, str(build_number)),
        encode_field_bytes(8, req_body),
    ])
    if device_id:
        parts.append(encode_field_str(9, str(device_id)))
    if device_platform:
        parts.append(encode_field_str(11, str(device_platform)))
    if headers:
        parts.append(encode_field_map_str(15, headers))
    parts.append(encode_field_varint(18, int(auth_type)))
    if biz:
        parts.append(encode_field_str(21, str(biz)))
    if access:
        parts.append(encode_field_str(22, str(access)))
    return b"".join(parts)


def _coerce_optional_int(val: Any) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s and (s.isdigit() or (s.startswith("-") and s[1:].isdigit())):
            return int(s)
    return None


def parse_send_check_message(check_message: str) -> Dict[str, Any]:
    """
    Parse Douyin `SendMessageResponseBody.check_message` JSON payload.
    Live canary verified that shadow-filtered / sender-only ghost messages return outer
    `status_code=0`, `send_status=0`, `check_code=0` while embedding JSON
    `{"status_code": 10502, "raw_check_code": 1, ...}` in `check_message`.
    """
    raw = str(check_message or "").strip()
    if not raw:
        return {"rejected": False, "status_code": None, "raw_check_code": None, "tips": ""}
    if not raw.startswith("{"):
        return {"rejected": False, "status_code": None, "raw_check_code": None, "tips": raw[:160]}
    try:
        obj = json.loads(raw)
    except Exception:
        # Handle truncated check_message JSON safely via regex fallback
        m_sc = re.search(r'"status_code"\s*:\s*"?(-?\d+)"?', raw)
        m_rc = re.search(r'"raw_check_code"\s*:\s*"?(-?\d+)"?', raw)
        sc = int(m_sc.group(1)) if m_sc else None
        rc = int(m_rc.group(1)) if m_rc else None
        rejected = bool((sc is not None and sc != 0) or (rc is not None and rc != 0))
        return {"rejected": rejected, "status_code": sc, "raw_check_code": rc, "tips": ""}
    if not isinstance(obj, dict):
        return {"rejected": False, "status_code": None, "raw_check_code": None, "tips": ""}
    sc = _coerce_optional_int(obj.get("status_code"))
    rc = _coerce_optional_int(obj.get("raw_check_code"))
    tips = str(obj.get("tips") or "").strip()[:160]
    rejected = bool((sc is not None and sc != 0) or (rc is not None and rc != 0))
    return {"rejected": rejected, "status_code": sc, "raw_check_code": rc, "tips": tips}


def decode_send_message_response_body(raw: bytes) -> Dict[str, Any]:
    """Decode `im_proto.SendMessageResponseBody` (field 100 of ResponseBody)."""
    out: Dict[str, Any] = {
        "server_message_id": "",
        "extra_info": "",
        "status": None,
        "client_message_id": "",
        "check_code": None,
        "check_message": "",
        "filtered_content": "",
        "is_async_send": False,
        "has_new_ticket": False,
    }
    raw_check_msg = ""
    for fnum, wtype, val in decode_fields(raw):
        if fnum == 1 and wtype == 0:
            sid = _to_signed_int64(val)
            out["server_message_id"] = str(sid) if sid > 0 else ""
        elif fnum == 2 and wtype == 2:
            out["extra_info"] = val.decode("utf-8", errors="replace")[:400]
        elif fnum == 3 and wtype == 0:
            out["status"] = _to_signed_int32(val)
        elif fnum == 4 and wtype == 2:
            out["client_message_id"] = val.decode("utf-8", errors="replace")[:120]
        elif fnum == 5 and wtype == 0:
            out["check_code"] = _to_signed_int64(val)
        elif fnum == 6 and wtype == 2:
            raw_check_msg = val.decode("utf-8", errors="replace")[:16384]
            out["check_message"] = raw_check_msg[:1000]
        elif fnum == 7 and wtype == 2:
            out["filtered_content"] = val.decode("utf-8", errors="replace")[:200]
        elif fnum == 8 and wtype == 0:
            out["is_async_send"] = bool(val)
        elif fnum == 9 and wtype == 2:
            out["has_new_ticket"] = bool(val)
    out["check_message_parsed"] = parse_send_check_message(raw_check_msg)
    return out


def decode_im_response(raw: bytes) -> Dict[str, Any]:
    """
    Decode binary `im_proto.Response` (and embedded `ResponseBody.send_message_body` at field 100).
    Never exposes raw `new_ticket` or sensitive headers in returned dicts.
    """
    out: Dict[str, Any] = {
        "ok": False,
        "cmd": None,
        "sequence_id": None,
        "status_code": None,
        "error_desc": "",
        "inbox_type": None,
        "log_id": "",
        "req_user_id": "",
        "send_message_body": None,
    }
    if not raw:
        out["parse_error"] = "empty_response_body"
        return out
    try:
        fields = decode_fields(raw)
    except ValueError as exc:
        out["parse_error"] = str(exc)
        return out

    resp_body_raw: Optional[bytes] = None
    for fnum, wtype, val in fields:
        if fnum == 1 and wtype == 0:
            out["cmd"] = _to_signed_int32(val)
        elif fnum == 2 and wtype == 0:
            out["sequence_id"] = _to_signed_int64(val)
        elif fnum == 3 and wtype == 0:
            out["status_code"] = _to_signed_int32(val)
        elif fnum == 4 and wtype == 2:
            out["error_desc"] = val.decode("utf-8", errors="replace")[:200]
        elif fnum == 5 and wtype == 0:
            out["inbox_type"] = _to_signed_int32(val)
        elif fnum == 6 and wtype == 2:
            resp_body_raw = val
        elif fnum == 7 and wtype == 2:
            out["log_id"] = val.decode("utf-8", errors="replace")[:120]
        elif fnum == 13 and wtype == 0:
            uid = _to_signed_int64(val)
            if uid > 0:
                out["req_user_id"] = str(uid)

    if resp_body_raw:
        try:
            for bfnum, bwtype, bval in decode_fields(resp_body_raw):
                if bfnum == IM_CMD_SEND_MESSAGE and bwtype == 2:
                    out["send_message_body"] = decode_send_message_response_body(bval)
                    break
        except ValueError as exc:
            out["body_parse_error"] = str(exc)

    send_body = out.get("send_message_body")
    outer_ok = out.get("status_code") == 0
    check_parsed = (
        send_body.get("check_message_parsed")
        if isinstance(send_body, dict) and isinstance(send_body.get("check_message_parsed"), dict)
        else {}
    )
    inner_ok = (
        isinstance(send_body, dict)
        and (send_body.get("status") in (0, None))
        and (send_body.get("check_code") in (0, None))
        and not bool(check_parsed.get("rejected"))
        and bool(send_body.get("server_message_id"))
    )
    out["ok"] = bool(outer_ok and (inner_ok if out.get("cmd") == IM_CMD_SEND_MESSAGE else True))
    return out


# ---------------------------------------------------------------------------
# Deterministic client_message_id & Safe Preview Redaction
# ---------------------------------------------------------------------------

def derive_client_message_id(
    task_id: str,
    conversation_id: str,
    message_type: int,
    *,
    is_auto: bool = False,
) -> str:
    """
    Derive a deterministic UUIDv5 `client_message_id` from `(task_id, conversation_id, message_type)`
    when an explicit idempotency `--task-id` is provided, enabling exact server/readback deduplication.
    """
    clean_tid = str(task_id or "").strip()
    if not clean_tid or is_auto or clean_tid.startswith("auto_"):
        return str(uuid.uuid4())
    seed = f"douyin-bot:im:v1:{conversation_id}:{int(message_type)}:{clean_tid}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, seed))


def redact_content_for_preview(obj: Any, _depth: int = 0) -> Any:
    """Return a deep copy of a message content dict with secrets (`skey`, tokens, signed URL queries) redacted."""
    if _depth > 6:
        return "<truncated>"
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in _SECRET_PREVIEW_KEYS:
                sv = str(v or "")
                out[k] = f"<redacted len={len(sv)}>" if sv else ""
            else:
                out[k] = redact_content_for_preview(v, _depth + 1)
        return out
    if isinstance(obj, list):
        return [redact_content_for_preview(x, _depth + 1) for x in obj[:20]]
    if isinstance(obj, str):
        if obj.startswith(("http://", "https://")) and "?" in obj:
            return obj.split("?", 1)[0] + "?<redacted>"
        return obj
    return obj


# ---------------------------------------------------------------------------
# Strict Allowlist + Per-Type Content Schema Validation (Fail-Fast)
# ---------------------------------------------------------------------------

def _has_forbidden_content_key(obj: Any, depth: int = 0) -> Optional[str]:
    if depth > 5:
        return None
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in _FORBIDDEN_CONTENT_KEYS:
                return str(k)
            sub = _has_forbidden_content_key(v, depth + 1)
            if sub:
                return sub
    elif isinstance(obj, list):
        for item in obj[:20]:
            sub = _has_forbidden_content_key(item, depth + 1)
            if sub:
                return sub
    return None


def validate_raw_message_payload(
    message_type: Any,
    content_obj: Any,
) -> Dict[str, Any]:
    """
    Validate `(message_type, content_obj)` against the strict allowlist, explicit high-risk denylist,
    and per-type structural Schema. Fails fast before any browser/network side effects.
    """
    if isinstance(message_type, bool) or message_type is None:
        return {"ok": False, "error": "invalid_message_type", "detail": "message_type must be an integer."}
    try:
        mtype = int(message_type)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"invalid_message_type:{message_type}", "detail": "message_type must be an integer."}

    if mtype in FORBIDDEN_MESSAGE_TYPES:
        reason = FORBIDDEN_MESSAGE_TYPES[mtype]
        return {
            "ok": False,
            "error": f"forbidden_message_type:{mtype}",
            "reason": reason,
            "detail": f"message_type={mtype} is explicitly forbidden ({reason}).",
        }

    if mtype not in ALLOWED_RAW_MESSAGE_TYPES:
        return {
            "ok": False,
            "error": f"message_type_not_whitelisted:{mtype}",
            "allowed_message_types": sorted(ALLOWED_RAW_MESSAGE_TYPES),
            "detail": f"message_type={mtype} is not in the say-raw allowlist {sorted(ALLOWED_RAW_MESSAGE_TYPES)}.",
        }

    if isinstance(content_obj, str):
        try:
            content_obj = json.loads(content_obj)
        except Exception as exc:
            return {"ok": False, "error": f"invalid_content_json:{exc}", "detail": "content must be valid JSON object."}

    if not isinstance(content_obj, dict):
        return {"ok": False, "error": "content_must_be_json_object", "detail": "content must be a JSON object."}

    bad_key = _has_forbidden_content_key(content_obj)
    if bad_key:
        return {
            "ok": False,
            "error": f"forbidden_content_key:{bad_key}",
            "detail": f"content contains high-risk forbidden key '{bad_key}'.",
        }

    if mtype == MSG_TYPE_TEXT:
        txt = content_obj.get("text")
        if not isinstance(txt, str) or not txt.strip():
            return {"ok": False, "error": "schema_invalid_text:empty_text", "detail": "type=7 requires non-empty string 'text'."}
        if len(txt) > 2000:
            return {"ok": False, "error": "schema_invalid_text:too_long", "detail": "type=7 text exceeds 2000 chars."}
        return {"ok": True, "message_type": mtype, "kind": "text", "content": content_obj}

    if mtype == MSG_TYPE_STORY_OBJECT:
        awe = content_obj.get("aweType")
        if awe != 15001:
            return {"ok": False, "error": "schema_invalid_file:aweType_must_be_15001", "detail": "type=150 requires aweType=15001."}
        name = content_obj.get("name")
        if not isinstance(name, str) or not name.strip():
            return {"ok": False, "error": "schema_invalid_file:missing_name", "detail": "type=150 requires non-empty string 'name'."}
        dsize = content_obj.get("data_size")
        if isinstance(dsize, bool) or not isinstance(dsize, int) or dsize <= 0:
            return {"ok": False, "error": "schema_invalid_file:invalid_data_size", "detail": "type=150 requires positive integer 'data_size'."}
        md5_val = content_obj.get("md5")
        if not isinstance(md5_val, str) or not _HEX32_RE.fullmatch(md5_val.strip()):
            return {"ok": False, "error": "schema_invalid_file:invalid_md5", "detail": "type=150 requires 32-hex 'md5'."}
        skey = content_obj.get("skey")
        if not isinstance(skey, str) or not _HEX_SECRET_RE.fullmatch(skey.strip()):
            return {"ok": False, "error": "schema_invalid_file:invalid_skey", "detail": "type=150 requires hex 'skey'."}
        uri = content_obj.get("uri")
        if not isinstance(uri, str) or not uri.strip():
            return {"ok": False, "error": "schema_invalid_file:missing_uri", "detail": "type=150 requires non-empty 'uri'."}
        if not isinstance(content_obj.get("format", ""), str):
            return {"ok": False, "error": "schema_invalid_file:invalid_format", "detail": "type=150 'format' must be a string."}
        return {"ok": True, "message_type": mtype, "kind": "file", "content": content_obj}

    if mtype == MSG_TYPE_BIG_EMOJI:
        awe = content_obj.get("aweType")
        if isinstance(awe, bool) or not isinstance(awe, int) or awe not in ALLOWED_EMOJI_AWE_TYPES:
            return {
                "ok": False,
                "error": f"schema_invalid_emoji:unsupported_aweType:{awe}",
                "detail": f"type=5 requires aweType in {sorted(ALLOWED_EMOJI_AWE_TYPES)}.",
            }
        url_obj = content_obj.get("url")
        has_url_uri = isinstance(url_obj, dict) and isinstance(url_obj.get("uri"), str) and bool(url_obj["uri"].strip())
        has_url_list = (
            isinstance(url_obj, dict)
            and isinstance(url_obj.get("url_list"), list)
            and any(isinstance(u, str) and u.strip() for u in url_obj["url_list"])
        )
        anim_obj = content_obj.get("animate_url")
        has_anim_uri = isinstance(anim_obj, dict) and isinstance(anim_obj.get("uri"), str) and bool(anim_obj["uri"].strip())
        has_anim_list = (
            isinstance(anim_obj, dict)
            and isinstance(anim_obj.get("url_list"), list)
            and any(isinstance(u, str) and u.strip() for u in anim_obj["url_list"])
        )
        if not (has_url_uri or has_url_list or has_anim_uri or has_anim_list):
            return {"ok": False, "error": "schema_invalid_emoji:missing_url", "detail": "type=5 requires url or animate_url with non-empty uri or url_list."}
        w = content_obj.get("width")
        h = content_obj.get("height")
        if isinstance(w, bool) or isinstance(h, bool) or not isinstance(w, int) or not isinstance(h, int) or w <= 0 or h <= 0:
            return {"ok": False, "error": "schema_invalid_emoji:invalid_dimensions", "detail": "type=5 requires positive integer width and height."}
        return {"ok": True, "message_type": mtype, "kind": "emoji", "content": content_obj}

    if mtype == MSG_TYPE_STORY_PICTURE:
        awe = content_obj.get("aweType")
        if isinstance(awe, bool) or not isinstance(awe, int) or awe not in ALLOWED_PICTURE_AWE_TYPES:
            return {
                "ok": False,
                "error": f"schema_invalid_picture:unsupported_aweType:{awe}",
                "detail": f"type=27 requires aweType in {sorted(ALLOWED_PICTURE_AWE_TYPES)}.",
            }
        ru = content_obj.get("resource_url")
        if not isinstance(ru, dict):
            return {"ok": False, "error": "schema_invalid_picture:missing_resource_url", "detail": "type=27 requires resource_url object."}
        oid = ru.get("oid")
        skey = ru.get("skey")
        md5_val = ru.get("md5") or content_obj.get("md5")
        if not isinstance(oid, str) or not oid.strip():
            return {"ok": False, "error": "schema_invalid_picture:missing_oid", "detail": "type=27 requires resource_url.oid."}
        if not isinstance(skey, str) or not _HEX_SECRET_RE.fullmatch(skey.strip()):
            return {"ok": False, "error": "schema_invalid_picture:invalid_skey", "detail": "type=27 requires hex resource_url.skey."}
        if not isinstance(md5_val, str) or not _HEX32_RE.fullmatch(md5_val.strip()):
            return {"ok": False, "error": "schema_invalid_picture:invalid_md5", "detail": "type=27 requires 32-hex md5."}
        return {"ok": True, "message_type": mtype, "kind": "image", "content": content_obj}

    return {"ok": False, "error": f"message_type_unhandled:{mtype}"}


__all__ = [
    "IM_CMD_SEND_MESSAGE",
    "IM_REFER_PC",
    "IM_AUTH_TYPE_SESSION",
    "IM_DEFAULT_SDK_VERSION",
    "IM_DEFAULT_BUILD_NUMBER",
    "IM_DEFAULT_DEVICE_PLATFORM",
    "IM_DEFAULT_BIZ",
    "IM_DEFAULT_ACCESS",
    "IM_SEND_URL",
    "MSG_TYPE_BIG_EMOJI",
    "MSG_TYPE_TEXT",
    "MSG_TYPE_VOICE",
    "MSG_TYPE_STORY_PICTURE",
    "MSG_TYPE_STORY_VIDEO",
    "MSG_TYPE_STORY_OBJECT",
    "FORBIDDEN_MESSAGE_TYPES",
    "ALLOWED_RAW_MESSAGE_TYPES",
    "ALLOWED_EMOJI_AWE_TYPES",
    "ALLOWED_PICTURE_AWE_TYPES",
    "encode_varint",
    "decode_varint",
    "encode_field_varint",
    "encode_field_bytes",
    "encode_field_str",
    "encode_field_map_str",
    "decode_fields",
    "encode_referenced_message_info",
    "encode_send_message_request_body",
    "encode_im_send_request",
    "parse_send_check_message",
    "decode_send_message_response_body",
    "decode_im_response",
    "derive_client_message_id",
    "redact_content_for_preview",
    "validate_raw_message_payload",
]
