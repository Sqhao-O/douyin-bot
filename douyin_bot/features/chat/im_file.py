#!/usr/bin/env python3
"""
douyin_bot.features.chat.im_file — Controlled native file message sending (`#41`: type=150, aweType=15001).

Uploads local file via host-side `MediaUploader` (`space_name="aweme_im_files"`, `file_type="object"`,
server-side GCM encryption) strictly AFTER all write gates & 5-state ledger prechecks pass, then
dispatches `cmd 100` (`type=150`, `aweType=15001`) via `im_sender.send_raw_chat_message`.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple, Union

from douyin_bot.adapters.douyin import im_proto
from douyin_bot.runtime.io_contract import EXIT_INVALID_ARG
from douyin_bot.runtime.workflow import WriteWorkflowContext
from .im_sender import send_raw_chat_message
from .im_upload import (
    DEFAULT_MAX_UPLOAD_BYTES,
    HttpRequestFn,
    MediaUploader,
    UploadError,
    compute_file_md5_hex,
    derive_upload_account_key,
    validate_upload_file_path,
)


def build_file_type150_content(
    *,
    name: str,
    file_format: str,
    data_size: int,
    md5: str,
    skey: str,
    uri: str,
) -> Dict[str, Any]:
    """Assemble exact Phase 0 & pcim `type=150` (`aweType=15001`) file message JSON."""
    return {
        "data_size": int(data_size),
        "format": str(file_format or "").strip().lower(),
        "name": str(name),
        "md5": str(md5).lower(),
        "skey": str(skey),
        "uri": str(uri),
        "createdAt": 0,
        "is_card": False,
        "msgHint": "",
        "aweType": 15001,
    }


def run_say_file(
    chat: str,
    file_path: Union[str, Path],
    *,
    send: bool = False,
    task_id: Optional[str] = None,
    audit_retry: bool = False,
    max_attempts: int = 2,
    max_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    verify_timeout: float = 4.5,
    db_path: Optional[Union[Path, str]] = None,
    send_env_file: Optional[Union[Path, str]] = None,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    health_check_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    ensure_open_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    http_request_fn: Optional[HttpRequestFn] = None,
) -> Tuple[Dict[str, Any], int]:
    """Validate and (when `--send`) upload + send a native file message (`type=150`, `aweType=15001`)."""
    fv = validate_upload_file_path(file_path, max_bytes=max_bytes)
    if not fv.get("ok"):
        return {
            "ok": False,
            "sent": False,
            "tab_role": "chat",
            "chat": chat,
            "error": fv.get("error") or "invalid_file",
            "file": fv,
        }, EXIT_INVALID_ARG

    try:
        local_md5 = compute_file_md5_hex(fv["path"])
    except OSError as exc:
        return {
            "ok": False,
            "sent": False,
            "tab_role": "chat",
            "chat": chat,
            "error": f"file_read_failed:{exc}",
            "file": fv,
        }, EXIT_INVALID_ARG
    file_meta = {
        "path": fv["path"],
        "name": fv["name"],
        "format": fv["ext"],
        "data_size": fv["size_bytes"],
        "md5": local_md5,
    }

    preview_content = build_file_type150_content(
        name=fv["name"],
        file_format=fv["ext"],
        data_size=fv["size_bytes"],
        md5=local_md5,
        skey="0" * 64,
        uri="<pending_upload>",
    )

    def _prepare_file(_ctx: WriteWorkflowContext, env: Dict[str, Any]) -> Dict[str, Any]:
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
                fv["path"],
                space_name="aweme_im_files",
                file_type="object",
                use_gcm_encryption=True,
                max_bytes=max_bytes,
            )
        except UploadError as exc:
            return {"ok": False, "error": exc.code, "detail": str(exc)}
        if not up.get("uri") or not up.get("skey"):
            return {
                "ok": False,
                "error": "file_upload_incomplete_encryption",
                "detail": "CommitUploadInner did not return both Encryption.Uri and Encryption.SecretKey.",
            }
        actual_md5 = str(up.get("local_md5") or local_md5)
        actual_size = int(up.get("size_bytes") or fv["size_bytes"])
        content = build_file_type150_content(
            name=fv["name"],
            file_format=fv["ext"],
            data_size=actual_size,
            md5=actual_md5,
            skey=up["skey"],
            uri=up["uri"],
        )
        return {
            "ok": True,
            "content": content,
            "upload": {
                "space_name": up["space_name"],
                "uri": up["uri"],
                "size_bytes": actual_size,
                "crc32": up["crc32"],
                "md5": actual_md5,
                "sts_cache_hit": up.get("sts_cache_hit", False),
            },
        }

    payload, code = send_raw_chat_message(
        chat,
        message_type=im_proto.MSG_TYPE_STORY_OBJECT,
        content_obj=preview_content,
        send=send,
        task_id=task_id,
        audit_retry=audit_retry,
        max_attempts=max_attempts,
        action_type="chat_send_file",
        fuse_action_type="chat_send",
        verify_timeout=verify_timeout,
        prepare_content_fn=_prepare_file,
        db_path=db_path,
        send_env_file=send_env_file,
        connect_chat_fn=connect_chat_fn,
        health_check_fn=health_check_fn,
        ensure_open_fn=ensure_open_fn,
        http_request_fn=http_request_fn,
    )
    payload["file"] = file_meta
    return payload, code


__all__ = [
    "build_file_type150_content",
    "run_say_file",
]
