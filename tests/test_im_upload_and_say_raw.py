#!/usr/bin/env python3
"""Offline unit tests for Issue #39: generic MediaUploader (upload) and controlled say-raw (cmd 100)."""
from __future__ import annotations

import datetime as _dt
import importlib.util
import json
import tempfile
import unittest
from unittest import mock
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.adapters.douyin import im_proto
from douyin_bot.features.chat import im_sender, im_upload
from douyin_bot.runtime import db, guards, ledger
from douyin_bot.runtime.io_contract import (
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_UNKNOWN_AUDIT,
)


def _find_bytes_with_leading_zero_crc32() -> bytes:
    """Deterministically find a tiny payload whose CRC32 hex starts with '0'."""
    for i in range(500):
        cand = f"crc-zero-probe-{i}".encode("utf-8")
        if (zlib.crc32(cand) & 0xFFFFFFFF) < 0x10000000:
            return cand
    raise AssertionError("Could not find leading-zero CRC32 sample")


def _build_mock_im_send_response(
    *,
    status_code: int = 0,
    error_desc: str = "OK",
    server_message_id: int = 7000000000000009001,
    send_status: int = 0,
    client_message_id: str = "cid-demo",
    check_code: int = 0,
    check_message: str = "",
    log_id: str = "20261226SYNTHETICLOGID",
) -> bytes:
    inner_send = b"".join([
        im_proto.encode_field_varint(1, server_message_id) if server_message_id else b"",
        im_proto.encode_field_varint(3, send_status),
        im_proto.encode_field_str(4, client_message_id) if client_message_id else b"",
        im_proto.encode_field_varint(5, check_code) if check_code else b"",
        im_proto.encode_field_str(6, check_message) if check_message else b"",
    ])
    resp_body = im_proto.encode_field_bytes(im_proto.IM_CMD_SEND_MESSAGE, inner_send)
    return b"".join([
        im_proto.encode_field_varint(1, im_proto.IM_CMD_SEND_MESSAGE),
        im_proto.encode_field_varint(2, 12345),
        im_proto.encode_field_varint(3, status_code),
        im_proto.encode_field_str(4, error_desc),
        im_proto.encode_field_varint(5, 0),
        im_proto.encode_field_bytes(6, resp_body),
        im_proto.encode_field_str(7, log_id),
    ])


class _FakeChatCDP:
    """Minimal in-memory CDP double for offline say-raw workflow testing."""

    def __init__(
        self,
        *,
        conv_ctx: Optional[Dict[str, Any]] = None,
        messages_seq: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self.role = "chat"
        self.target_id = "FAKE_CHAT_TARGET"
        self.closed = False
        self.conv_ctx = conv_ctx or {
            "ok": True,
            "conversation_id": "0:1:200001:999999",
            "conv_short_id": "7000000000000008888",
            "conv_type": 1,
            "biz_type": 1,
            "inbox_type": 0,
            "ticket": "synthetic_ticket_xyz",
            "conversation_name": "示例好友",
            "is_group": False,
            "device_id": "7000000000000001",
            "app_id": 6383,
            "device_platform": "douyin_pc",
            "auth_type": 1,
            "biz": "douyin_web",
        }
        self._messages_seq = list(messages_seq or [])
        self._msg_idx = 0

    def close(self) -> None:
        self.closed = True

    def bring_to_front(self) -> None:
        pass

    def pump_events(self, _sec: float = 0.0) -> None:
        pass

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, **_kw: Any) -> Dict[str, Any]:
        if method == "Network.getCookies":
            return {"cookies": [{"name": "sessionid", "value": "synthetic_session"}]}
        return {}

    def call_js_file(self, js_name: str, args: Optional[Dict[str, Any]] = None, **_kw: Any) -> Any:
        if js_name == "chat_probe.js":
            act = (args or {}).get("action")
            if act == "conversation_context":
                return dict(self.conv_ctx)
            if act == "snapshot_baseline":
                return {
                    "ok": True,
                    "total_boxes": 2,
                    "baseline_self_count": 1,
                    "baseline_error_icon_count": 0,
                    "baseline_tail_msg_key": "7000000000000000001",
                }
            if act == "messages":
                if self._messages_seq:
                    idx = min(self._msg_idx, len(self._messages_seq) - 1)
                    self._msg_idx += 1
                    return self._messages_seq[idx]
                return {"ok": True, "items": [], "error_icon_count": 0, "total_dom_boxes": 2}
        if js_name == "safety.js":
            return {"toast_text": ""}
        return {}

    def call_js_fn(self, _fn: str, args: Optional[Dict[str, Any]] = None, **_kw: Any) -> Any:
        return None


class TestMediaUploader(unittest.TestCase):
    def test_crc32_eight_char_lowercase_leading_zero(self) -> None:
        payload = _find_bytes_with_leading_zero_crc32()
        crc_hex = im_upload.compute_crc32_hex(payload)
        self.assertEqual(len(crc_hex), 8)
        self.assertTrue(crc_hex.startswith("0"))
        self.assertEqual(crc_hex, crc_hex.lower())
        self.assertEqual(int(crc_hex, 16), zlib.crc32(payload) & 0xFFFFFFFF)

    def test_full_upload_pipeline_sts_cache_near_expiry_and_401_single_retry(self) -> None:
        now_box = [1_700_000_000.0]
        calls: List[Tuple[str, str, Dict[str, str], Optional[bytes]]] = []
        apply_fail_once = [False]
        config_fetches = [0]

        def fake_http(
            method: str,
            url: str,
            headers: Dict[str, str],
            body: Optional[bytes],
            timeout: float,
        ) -> Tuple[int, Dict[str, str], bytes]:
            calls.append((method, url, dict(headers), body))
            if "upload/config/v2" in url:
                config_fetches[0] += 1
                exp = now_box[0] + 3600.0
                return 200, {}, json.dumps({
                    "public_file_config": {
                        "space_name": "aweme_im_files",
                        "access_key_id": f"AKTP_SYNTHETIC_KEY_{config_fetches[0]}",
                        "secret_access_key": f"SYNTHETIC_SECRET_KEY_{config_fetches[0]}",
                        "session_token": f"SYNTHETIC_SESSION_TOKEN_{config_fetches[0]}",
                        "expire_at": int(exp),
                    },
                    "public_image_config": {
                        "space_name": "zhenzhen",
                        "access_key_id": f"AKTP_IMG_KEY_{config_fetches[0]}",
                        "secret_access_key": f"SYNTHETIC_IMG_SECRET_{config_fetches[0]}",
                        "session_token": f"SYNTHETIC_IMG_TOKEN_{config_fetches[0]}",
                        "expire_at": int(exp),
                    },
                }).encode("utf-8")

            if "Action=ApplyUploadInner" in url:
                self.assertIn("Authorization", headers)
                self.assertTrue(headers["Authorization"].startswith("AWS4-HMAC-SHA256 "))
                self.assertIn("x-amz-security-token", headers)
                if apply_fail_once[0]:
                    apply_fail_once[0] = False
                    return 401, {}, b'{"ResponseMetadata":{"Error":{"Code":"InvalidToken","Message":"expired"}}}'
                return 200, {}, json.dumps({
                    "ResponseMetadata": {},
                    "Result": {
                        "SDKParam": {"server_gcm_encryption_mode": 2},
                        "InnerUploadAddress": {
                            "AdvanceOption": {"EncryptionKey": "SYNTHETIC_ENC_KEY_HEX"},
                            "UploadNodes": [{
                                "UploadHost": "tos-up.example.invalid",
                                "SessionKey": "session-key-001",
                                "UploadHeader": {"X-Custom-Node": "1"},
                                "StoreInfos": [{
                                    "StoreUri": "tos-cn-o-00000/synthetic_obj_001",
                                    "Auth": "tos-auth-token-001",
                                }],
                            }],
                        },
                    },
                }).encode("utf-8")

            if "/upload/v1/" in url:
                self.assertEqual(headers.get("Authorization"), "tos-auth-token-001")
                self.assertEqual(len(headers.get("Content-CRC32", "")), 8)
                self.assertEqual(headers.get("X-Upload-Server-Gcm-Encryption-Mode"), "2")
                self.assertEqual(headers.get("X-Upload-Server-Gcm-Encryption-Key"), "SYNTHETIC_ENC_KEY_HEX")
                return 200, {}, b'{"code":2000,"message":"success"}'

            if "Action=CommitUploadInner" in url:
                parsed_body = json.loads((body or b"{}").decode("utf-8"))
                self.assertEqual(parsed_body["SessionKey"], "session-key-001")
                self.assertEqual(parsed_body["EncryptionMode"], "2")
                self.assertEqual(parsed_body["EncryptionKey"], "SYNTHETIC_ENC_KEY_HEX")
                return 200, {}, json.dumps({
                    "ResponseMetadata": {},
                    "Result": {
                        "Results": [{
                            "Uri": "tos-cn-o-00000/synthetic_obj_001",
                            "Encryption": {
                                "Uri": "tos-cn-o-00000/synthetic_obj_001",
                                "SecretKey": "a" * 64,
                                "SourceMd5": im_upload.compute_md5_hex(sample_bytes),
                            },
                        }],
                    },
                }).encode("utf-8")
            raise AssertionError(f"Unexpected URL: {url}")

        sample_bytes = _find_bytes_with_leading_zero_crc32()
        cache = im_upload.STSCache(margin_sec=300)
        uploader = im_upload.MediaUploader(
            cookie_header="sessionid=synthetic",
            account_key="acct_1",
            sts_cache=cache,
            http_request_fn=fake_http,
            clock=lambda: now_box[0],
        )

        # 1st upload: cache miss -> fetches config
        res1 = uploader.upload_bytes(
            sample_bytes,
            space_name="aweme_im_files",
            file_type="object",
            use_gcm_encryption=True,
        )
        self.assertTrue(res1["ok"])
        self.assertFalse(res1["sts_cache_hit"])
        self.assertFalse(res1["retried_auth"])
        self.assertEqual(res1["uri"], "tos-cn-o-00000/synthetic_obj_001")
        self.assertEqual(res1["skey"], "a" * 64)
        self.assertEqual(res1["crc32"], im_upload.compute_crc32_hex(sample_bytes))
        self.assertEqual(config_fetches[0], 1)

        # Ensure STS secrets NEVER appear in upload result or credential repr
        res_json = json.dumps(res1, ensure_ascii=False)
        self.assertNotIn("AKTP_SYNTHETIC_KEY", res_json)
        self.assertNotIn("SYNTHETIC_SECRET_KEY", res_json)
        self.assertNotIn("SYNTHETIC_SESSION_TOKEN", res_json)
        cred_obj = cache.get("acct_1", "aweme_im_files", now=now_box[0])
        self.assertIsNotNone(cred_obj)
        self.assertNotIn("SYNTHETIC_SECRET_KEY", repr(cred_obj))
        self.assertNotIn("SYNTHETIC_SESSION_TOKEN", repr(cred_obj))

        # 2nd upload within TTL -> cache hit!
        now_box[0] += 100.0
        res2 = uploader.upload_bytes(sample_bytes, space_name="aweme_im_files", file_type="object", use_gcm_encryption=True)
        self.assertTrue(res2["sts_cache_hit"])
        self.assertEqual(config_fetches[0], 1)

        # 3rd upload when remaining TTL < 300s (near-expiry) -> automatic refresh!
        now_box[0] += 3300.0
        res3 = uploader.upload_bytes(sample_bytes, space_name="aweme_im_files", file_type="object", use_gcm_encryption=True)
        self.assertFalse(res3["sts_cache_hit"])
        self.assertEqual(config_fetches[0], 2)

        # 4th upload gets 401 on ApplyUploadInner -> clears cache and retries ONCE!
        apply_fail_once[0] = True
        res4 = uploader.upload_bytes(sample_bytes, space_name="aweme_im_files", file_type="object", use_gcm_encryption=True)
        self.assertTrue(res4["ok"])
        self.assertTrue(res4["retried_auth"])
        self.assertEqual(config_fetches[0], 3)

    def test_oversized_and_empty_files_rejected_before_network(self) -> None:
        network_called = [False]

        def fail_if_called(*_args: Any, **_kw: Any) -> Tuple[int, Dict[str, str], bytes]:
            network_called[0] = True
            raise AssertionError("Network must not be called for rejected files")

        uploader = im_upload.MediaUploader(http_request_fn=fail_if_called, sts_cache=im_upload.STSCache())
        with tempfile.TemporaryDirectory() as td:
            empty_p = Path(td) / "empty.bin"
            empty_p.write_bytes(b"")
            with self.assertRaises(im_upload.UploadError) as ctx_empty:
                uploader.upload_file(empty_p, space_name="aweme_im_files")
            self.assertEqual(ctx_empty.exception.code, "file_empty")

            big_p = Path(td) / "big.bin"
            big_p.write_bytes(b"x" * 2048)
            with self.assertRaises(im_upload.UploadError) as ctx_big:
                uploader.upload_file(big_p, space_name="aweme_im_files", max_bytes=1024)
            self.assertIn("file_too_large", ctx_big.exception.code)
        self.assertFalse(network_called[0])

    def test_upload_gcm_missing_params_fails_fast_before_binary_post(self) -> None:
        tos_post_called = [False]

        def fake_http(method: str, url: str, headers: Dict[str, str], body: Optional[bytes], timeout: float):
            if "upload/config/v2" in url:
                return 200, {}, json.dumps({
                    "public_file_config": {
                        "space_name": "aweme_im_files",
                        "access_key_id": "AKTP_KEY_1",
                        "secret_access_key": "SK_1",
                        "session_token": "ST_1",
                        "expire_at": 4_100_000_000,
                    }
                }).encode("utf-8")
            if "Action=ApplyUploadInner" in url:
                return 200, {}, json.dumps({
                    "ResponseMetadata": {},
                    "Result": {
                        "SDKParam": {},
                        "InnerUploadAddress": {
                            "UploadNodes": [{
                                "UploadHost": "tos-up.example.invalid",
                                "SessionKey": "sk-1",
                                "StoreInfos": [{"StoreUri": "tos-cn-o-00000/obj", "Auth": "auth-1"}],
                            }]
                        },
                    },
                }).encode("utf-8")
            if "/upload/v1/" in url:
                tos_post_called[0] = True
                return 200, {}, b'{"code":2000}'
            raise AssertionError(f"Unexpected URL: {url}")

        uploader = im_upload.MediaUploader(sts_cache=im_upload.STSCache(), http_request_fn=fake_http)
        with self.assertRaises(im_upload.UploadError) as ctx:
            uploader.upload_bytes(b"secret file bytes", space_name="aweme_im_files", file_type="object", use_gcm_encryption=True)
        self.assertEqual(ctx.exception.code, "missing_server_gcm_encryption_params")
        self.assertFalse(tos_post_called[0])

    def test_aws4_non_utc_dedupe_redaction_and_account_key_isolation(self) -> None:
        sts = im_upload.STSCredentials("aweme_im_files", "AKLT_FAKE123456", "SK_SECRET", "ST_TOKEN", 4_100_000_000)
        dt_plus8 = _dt.datetime(2026, 12, 26, 14, 0, 0, tzinfo=_dt.timezone(_dt.timedelta(hours=8)))
        dt_utc = _dt.datetime(2026, 12, 26, 6, 0, 0, tzinfo=_dt.timezone.utc)
        _u1, h1 = im_upload.sign_aws4_request(
            method="GET",
            url="https://vod.bytedanceapi.com/",
            params={"Action": "ApplyUploadInner"},
            sts=sts,
            headers={"x-amz-date": "stale-dup", "Content-Type": "application/json"},
            now_dt=dt_plus8,
        )
        _u2, h2 = im_upload.sign_aws4_request(
            method="GET",
            url="https://vod.bytedanceapi.com/",
            params={"Action": "ApplyUploadInner"},
            sts=sts,
            headers={"content-type": "application/json"},
            now_dt=dt_utc,
        )
        self.assertEqual(h1["X-Amz-Date"], "20261226T060000Z")
        self.assertEqual(h1["Authorization"], h2["Authorization"])
        self.assertNotIn("x-amz-date", h1)

        scrubbed = im_upload.sanitize_upload_error(
            "AKLT_ABCDEF123456 Credential=AKLT/2026/vod Signature=0123456789abcdef Cookie: sessionid=abc EncryptionKey=deadbeef secret_access_key=xyz skey=ffff"
        )
        for leak in ("AKLT_ABCDEF123456", "0123456789abcdef", "sessionid=abc", "deadbeef", "xyz", "ffff"):
            self.assertNotIn(leak, scrubbed)

        k1 = im_upload.derive_upload_account_key({}, "sessionid=account_a")
        k2 = im_upload.derive_upload_account_key({}, "sessionid=account_b")
        self.assertTrue(k1.startswith("ck:"))
        self.assertNotEqual(k1, k2)
        self.assertEqual(im_upload.derive_upload_account_key({"user_id": "12345"}, "sessionid=a"), "uid:12345")


class TestImProtoAndSayRaw(unittest.TestCase):
    def test_protobuf_cmd100_field_numbers_and_response_decode(self) -> None:
        body_bytes = im_proto.encode_send_message_request_body(
            conversation_id="0:1:200001:999999",
            conversation_type=1,
            conversation_short_id=7000000000000008888,
            content='{"text":"hello"}',
            ext={"s:client_ext": "1"},
            message_type=7,
            ticket="synthetic_ticket",
            client_message_id="client-uuid-1",
            ref_msg_info={"referenced_message_id": 7000000000000001111, "hint": "reply hint"},
        )
        fields = {fnum: (wt, val) for fnum, wt, val in im_proto.decode_fields(body_bytes)}
        self.assertEqual(fields[1], (2, b"0:1:200001:999999"))
        self.assertEqual(fields[2], (0, 1))
        self.assertEqual(fields[3], (0, 7000000000000008888))
        self.assertEqual(fields[4], (2, b'{"text":"hello"}'))
        self.assertIn(5, fields)
        self.assertEqual(fields[6], (0, 7))
        self.assertEqual(fields[7], (2, b"synthetic_ticket"))
        self.assertEqual(fields[8], (2, b"client-uuid-1"))
        self.assertIn(11, fields)
        ref_fields = {fn: (wt, val) for fn, wt, val in im_proto.decode_fields(fields[11][1])}
        self.assertEqual(ref_fields[1], (0, 7000000000000001111))
        self.assertEqual(ref_fields[2], (2, b"reply hint"))

        req_bytes = im_proto.encode_im_send_request(body_bytes, sequence_id=42, inbox_type=0, device_id="dev-1")
        req_fields = {fnum: (wt, val) for fnum, wt, val in im_proto.decode_fields(req_bytes)}
        self.assertEqual(req_fields[1], (0, 100))
        self.assertEqual(req_fields[2], (0, 42))
        self.assertEqual(req_fields[5], (0, im_proto.IM_REFER_PC))
        req_body_fields = {fnum: (wt, val) for fnum, wt, val in im_proto.decode_fields(req_fields[8][1])}
        self.assertEqual(req_body_fields[100], (2, body_bytes))

        # Decode server response round-trip
        raw_resp = _build_mock_im_send_response(
            server_message_id=7000000000000005001,
            client_message_id="client-uuid-1",
        )
        dec = im_proto.decode_im_response(raw_resp)
        self.assertTrue(dec["ok"])
        self.assertEqual(dec["status_code"], 0)
        self.assertEqual(dec["send_message_body"]["server_message_id"], "7000000000000005001")
        self.assertEqual(dec["send_message_body"]["client_message_id"], "client-uuid-1")

    def test_say_raw_rejects_forbidden_unwhitelisted_and_invalid_schemas(self) -> None:
        # High-risk / unsupported forbidden types: system (1), web voice (17), coupon (28), location (502), red packet (2601), group invite (9996)
        for bad_type in (1, 17, 28, 502, 2601, 9996):
            res = im_proto.validate_raw_message_payload(bad_type, {"text": "x"})
            self.assertFalse(res["ok"])
            self.assertIn("forbidden_message_type", res["error"])

        # Unwhitelisted arbitrary type
        res_unk = im_proto.validate_raw_message_payload(888, {"foo": "bar"})
        self.assertFalse(res_unk["ok"])
        self.assertIn("message_type_not_whitelisted", res_unk["error"])

        # Forbidden key inside whitelisted type
        res_key = im_proto.validate_raw_message_payload(7, {"text": "hi", "red_packet": True})
        self.assertFalse(res_key["ok"])
        self.assertIn("forbidden_content_key", res_key["error"])

        # Invalid file schema (wrong aweType / missing skey)
        res_file = im_proto.validate_raw_message_payload(150, {"aweType": 999, "name": "a.txt"})
        self.assertFalse(res_file["ok"])
        self.assertIn("schema_invalid_file", res_file["error"])

        # Verify parse_send_check_message detects shadow-filter 10502 / raw_check_code=1 (even when truncated or stringified)
        cm_10502 = im_proto.parse_send_check_message(
            '{"status_code":10502,"tips":"","raw_check_code":1,"truncated":'
        )
        self.assertTrue(cm_10502["rejected"])
        self.assertEqual(cm_10502["status_code"], 10502)
        self.assertEqual(cm_10502["raw_check_code"], 1)
        cm_str = im_proto.parse_send_check_message('{"status_code":"10502","raw_check_code":"1"}')
        self.assertTrue(cm_str["rejected"])
        self.assertEqual(cm_str["status_code"], 10502)
        self.assertFalse(im_proto.parse_send_check_message("")["rejected"])
        self.assertFalse(im_proto.parse_send_check_message('{"status_code":0,"raw_check_code":0}')["rejected"])

        # Long check_message > 1000 chars still parses trailing status_code before truncating preview
        long_cm = json.dumps({"padding": "x" * 1200, "status_code": 10502, "raw_check_code": 1})
        dec_long = im_proto.decode_im_response(_build_mock_im_send_response(check_message=long_cm))
        self.assertFalse(dec_long["ok"])
        self.assertTrue(dec_long["send_message_body"]["check_message_parsed"]["rejected"])
        self.assertEqual(len(dec_long["send_message_body"]["check_message"]), 1000)

        # Varint rejects 11-byte overflow (shift >= 70)
        with self.assertRaises(ValueError):
            im_proto.decode_varint(b"\x80" * 10 + b"\x01", 0)

        # type=5 rejects empty animate_url: {}
        res_empty_anim = im_proto.validate_raw_message_payload(5, {"aweType": 501, "width": 100, "height": 100, "animate_url": {}})
        self.assertFalse(res_empty_anim["ok"])

        # redact_content_for_preview scrubs camelCase secret keys
        red = im_proto.redact_content_for_preview({"secretKey": "abc", "encryptionKey": "def", "auth": "ghi"})
        self.assertTrue(all("redacted" in str(v) for v in red.values()))

    def test_say_raw_dry_run_idempotency_unknown_audit_and_red_icon_abort(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            send_env = Path(td) / "send.env"
            send_env.write_text("DOUYIN_BOT_ALLOW_SEND=1\n", encoding="utf-8")
            db.init_db(db_path)
            guards.allow_chat("示例好友", db_path=db_path)

            file_content = {
                "aweType": 15001,
                "name": "demo.txt",
                "format": "txt",
                "data_size": 128,
                "md5": "a" * 32,
                "skey": "b" * 64,
                "uri": "tos-cn-o-00000/demo_obj",
                "createdAt": 0,
                "is_card": False,
                "msgHint": "",
            }
            sent_http_count = [0]

            def mock_send_ok(method: str, url: str, headers: Dict[str, str], body: Optional[bytes], timeout: float) -> Tuple[int, Dict[str, str], bytes]:
                sent_http_count[0] += 1
                return 200, {}, _build_mock_im_send_response(
                    server_message_id=7000000000000007001,
                    client_message_id=expected_cid,
                )

            expected_cid = im_proto.derive_client_message_id("task-file-001", "0:1:200001:999999", 150)

            # 1. Default dry-run: zero network, skey redacted in preview!
            cdp_dry = _FakeChatCDP()
            p_dry, c_dry = im_sender.send_raw_chat_message(
                "示例好友",
                message_type=150,
                content_obj=file_content,
                send=False,
                task_id="task-file-001",
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (cdp_dry, {"created": False}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _name, **_kw: {"ok": True, "found_via": "already_open"},
                http_request_fn=mock_send_ok,
            )
            self.assertEqual(c_dry, EXIT_OK)
            self.assertTrue(p_dry["dry_run"])
            self.assertFalse(p_dry["sent"])
            self.assertEqual(sent_http_count[0], 0)
            self.assertNotIn("b" * 64, json.dumps(p_dry))
            self.assertEqual(p_dry["client_message_id"], expected_cid)

            # 2. Live --send with clean readback -> CONFIRMED (exit 0)
            cdp_ok = _FakeChatCDP(messages_seq=[{
                "ok": True,
                "error_icon_count": 0,
                "items": [{
                    "msg_id": "7000000000000007001",
                    "server_id": "7000000000000007001",
                    "client_id": expected_cid,
                    "msg_type": 150,
                    "kind": "file",
                    "is_from_me": True,
                    "is_delivered": True,
                    "is_sending": False,
                    "has_failed_icon": False,
                }],
            }])
            p_ok, c_ok = im_sender.send_raw_chat_message(
                "示例好友",
                message_type=150,
                content_obj=file_content,
                send=True,
                task_id="task-file-001",
                verify_timeout=1.0,
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (cdp_ok, {"created": False}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _name, **_kw: {"ok": True, "found_via": "already_open"},
                http_request_fn=mock_send_ok,
            )
            self.assertEqual(c_ok, EXIT_OK)
            self.assertTrue(p_ok["verified"])
            self.assertEqual(p_ok["msg_id"], "7000000000000007001")
            self.assertEqual(sent_http_count[0], 1)

            # 3. Duplicate --task-id hits idempotent ledger -> zero extra network call!
            p_dup, c_dup = im_sender.send_raw_chat_message(
                "示例好友",
                message_type=150,
                content_obj=file_content,
                send=True,
                task_id="task-file-001",
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (_FakeChatCDP(), {"created": False}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _name, **_kw: {"ok": True, "found_via": "already_open"},
                http_request_fn=mock_send_ok,
            )
            self.assertEqual(c_dup, EXIT_OK)
            self.assertTrue(p_dup.get("skipped"))
            self.assertEqual(p_dup.get("ledger_status"), ledger.STATUS_CONFIRMED)
            self.assertEqual(sent_http_count[0], 1)

            # 4. Transport failure -> UNKNOWN_NEED_AUDIT (exit 6); next call without --audit-retry blocked (exit 6)!
            def mock_send_timeout(*_a: Any, **_kw: Any) -> Tuple[int, Dict[str, str], bytes]:
                raise RuntimeError("socket timed out")

            p_unk, c_unk = im_sender.send_raw_chat_message(
                "示例好友",
                message_type=150,
                content_obj=file_content,
                send=True,
                task_id="task-file-unk",
                verify_timeout=0.5,
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (_FakeChatCDP(), {"created": False}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _name, **_kw: {"ok": True, "found_via": "already_open"},
                http_request_fn=mock_send_timeout,
            )
            self.assertEqual(c_unk, EXIT_UNKNOWN_AUDIT)
            self.assertEqual(p_unk["ledger_status"], ledger.STATUS_UNKNOWN_NEED_AUDIT)

            p_blk, c_blk = im_sender.send_raw_chat_message(
                "示例好友",
                message_type=150,
                content_obj=file_content,
                send=True,
                task_id="task-file-unk",
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (_FakeChatCDP(), {"created": False}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _name, **_kw: {"ok": True, "found_via": "already_open"},
                http_request_fn=mock_send_ok,
            )
            self.assertEqual(c_blk, EXIT_UNKNOWN_AUDIT)
            self.assertEqual(sent_http_count[0], 1)

            # 5. Red exclamation mark detected on readback -> immediate FAILED_DEFINITE (exit 4)!
            cdp_red = _FakeChatCDP(messages_seq=[{
                "ok": True,
                "error_icon_count": 1,
                "items": [{
                    "msg_id": "7000000000000007001",
                    "server_id": "7000000000000007001",
                    "client_id": "cid-red",
                    "msg_type": 150,
                    "kind": "file",
                    "is_from_me": True,
                    "is_delivered": False,
                    "is_sending": False,
                    "has_failed_icon": True,
                }],
            }])
            p_red, c_red = im_sender.send_raw_chat_message(
                "示例好友",
                message_type=150,
                content_obj=file_content,
                send=True,
                task_id="task-file-red",
                verify_timeout=0.5,
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (cdp_red, {"created": False}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _name, **_kw: {"ok": True, "found_via": "already_open"},
                http_request_fn=mock_send_ok,
            )
            self.assertEqual(c_red, EXIT_FAILED_DEFINITE)
            self.assertEqual(p_red["error"], "chat_send_failed_red_icon")
            self.assertTrue(p_red.get("has_failed_icon"))

            # 6. Shadow-filtered ghost message via check_message JSON (10502 / raw_check_code=1) -> FAILED_DEFINITE!
            def mock_send_shadow(*_a: Any, **_kw: Any) -> Tuple[int, Dict[str, str], bytes]:
                return 200, {}, _build_mock_im_send_response(
                    server_message_id=7000000000000007002,
                    check_code=0,
                    check_message='{"status_code":10502,"tips":"","raw_check_code":1}',
                )

            p_sh1, c_sh1 = im_sender.send_raw_chat_message(
                "示例好友",
                message_type=150,
                content_obj=file_content,
                send=True,
                task_id="task-file-shadow-1",
                verify_timeout=0.5,
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (_FakeChatCDP(), {"created": False}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True, "found_via": "already_open"},
                http_request_fn=mock_send_shadow,
            )
            self.assertEqual(c_sh1, EXIT_FAILED_DEFINITE)
            self.assertEqual(p_sh1["error"], "im_send_shadow_filtered")
            self.assertTrue(p_sh1.get("shadow_filtered"))
            self.assertEqual(p_sh1.get("callback_status_code"), 10502)

            # 7. Shadow-filtered ghost message via Fiber readback (s:visible / visible_code=1) -> FAILED_DEFINITE!
            cdp_ghost = _FakeChatCDP(messages_seq=[{
                "ok": True,
                "error_icon_count": 0,
                "items": [{
                    "msg_id": "7000000000000007001",
                    "server_id": "7000000000000007001",
                    "client_id": "cid-ghost",
                    "msg_type": 150,
                    "kind": "file",
                    "is_from_me": True,
                    "is_delivered": False,
                    "is_sending": False,
                    "has_failed_icon": False,
                    "is_self_visible_only": True,
                    "im_callback_status_code": "10502",
                }],
            }])
            p_sh2, c_sh2 = im_sender.send_raw_chat_message(
                "示例好友",
                message_type=150,
                content_obj=file_content,
                send=True,
                task_id="task-file-shadow-2",
                verify_timeout=0.5,
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (cdp_ghost, {"created": False}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True, "found_via": "already_open"},
                http_request_fn=mock_send_ok,
            )
            self.assertEqual(c_sh2, EXIT_FAILED_DEFINITE)
            self.assertEqual(p_sh2["error"], "im_send_shadow_filtered")
            self.assertTrue(p_sh2.get("is_self_visible_only"))

    def test_review_regressions_conv_mismatch_stale_tail_audit_ghost_and_fsm_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            send_env = Path(td) / "send.env"
            send_env.write_text("DOUYIN_BOT_ALLOW_SEND=1\n", encoding="utf-8")
            db.init_db(db_path)
            guards.allow_chat("示例好友", db_path=db_path)

            file_content = {
                "aweType": 15001,
                "name": "demo.txt",
                "format": "txt",
                "data_size": 128,
                "md5": "a" * 32,
                "skey": "b" * 64,
                "uri": "tos-cn-o-00000/demo_obj",
                "createdAt": 0,
                "is_card": False,
                "msgHint": "",
            }

            # 1. Cross-conversation context mismatch fails closed with zero cmd 100 dispatch!
            http_called = [0]

            def fail_http(*_a: Any, **_kw: Any):
                http_called[0] += 1
                raise AssertionError("cmd 100 must NOT be dispatched on conversation mismatch")

            cdp_wrong_ctx = _FakeChatCDP(conv_ctx={
                "ok": True,
                "conversation_id": "0:1:WRONG:999999",
                "conv_short_id": "7000000000000008889",
                "conv_type": 1,
                "inbox_type": 0,
                "ticket": "wrong_ticket",
            })
            p_mis, c_mis = im_sender.send_raw_chat_message(
                "示例好友",
                message_type=150,
                content_obj=file_content,
                send=True,
                task_id="task-conv-mismatch",
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (cdp_wrong_ctx, {}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True, "conversation_id": "0:1:200001:999999"},
                http_request_fn=fail_http,
            )
            self.assertEqual(c_mis, EXIT_FAILED_DEFINITE)
            self.assertEqual(p_mis["error"], "conversation_context_mismatch")
            self.assertEqual(http_called[0], 0)

            # 2. Stale tail_msg fallback must NOT match previous message (prevents skipping red-icon/ghost check!)
            stale_probe = {
                "ok": True,
                "self_count": 1,
                "tail_msg_key": "7000000000000000001",
                "items": [],
                "tail_msg": {
                    "msg_id": "7000000000000000001",
                    "server_id": "7000000000000000001",
                    "client_id": "old-cid",
                    "msg_type": 150,
                    "is_from_me": True,
                    "is_delivered": True,
                },
            }
            baseline = {
                "baseline_self_count": 1,
                "baseline_tail_msg_key": "7000000000000000001",
                "tail_msg": {"server_id": "7000000000000000001", "client_id": "old-cid"},
            }
            self.assertIsNone(
                im_sender._find_matching_readback_msg(
                    stale_probe,
                    server_msg_id="7000000000000007009",
                    client_msg_id="new-cid",
                    expected_msg_type=150,
                    baseline=baseline,
                )
            )

            # 3. --audit-retry matches client_message_id stored in ledger cid and NEVER confirms shadow-filtered ghost!
            expected_cid = im_proto.derive_client_message_id("task-audit-ghost", "0:1:200001:999999", 150)
            ledger.claim("task-audit-ghost", "示例好友", "chat_send_raw", db_path=db_path)
            ledger.mark(
                "task-audit-ghost",
                "示例好友",
                "chat_send_raw",
                ledger.STATUS_UNKNOWN_NEED_AUDIT,
                cid=expected_cid,
                detail="transport_timeout",
                db_path=db_path,
            )
            cdp_audit_ghost = _FakeChatCDP(messages_seq=[{
                "ok": True,
                "total_dom_boxes": 1,
                "items": [{
                    "msg_id": "7000000000000008111",
                    "server_id": "7000000000000008111",
                    "client_id": expected_cid,
                    "msg_type": 150,
                    "is_from_me": True,
                    "is_delivered": False,
                    "is_self_visible_only": True,
                    "im_callback_status_code": "10502",
                    "created_at": 1766500001000,
                }],
            }])
            p_ag, c_ag = im_sender.send_raw_chat_message(
                "示例好友",
                message_type=150,
                content_obj=file_content,
                send=True,
                task_id="task-audit-ghost",
                audit_retry=True,
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (cdp_audit_ghost, {}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True, "conversation_id": "0:1:200001:999999"},
                http_request_fn=fail_http,
            )
            self.assertEqual(c_ag, EXIT_FAILED_DEFINITE)
            self.assertEqual(p_ag["error"], "im_send_shadow_filtered")
            self.assertEqual(p_ag["ledger_status"], ledger.STATUS_FAILED_DEFINITE)

            # 4. --audit-retry fails closed if any item lacks timestamp
            ledger.claim("task-audit-nots", "示例好友", "chat_send_raw", db_path=db_path)
            ledger.mark("task-audit-nots", "示例好友", "chat_send_raw", ledger.STATUS_UNKNOWN_NEED_AUDIT, db_path=db_path)
            cdp_nots = _FakeChatCDP(messages_seq=[{
                "ok": True,
                "total_dom_boxes": 1,
                "items": [{"msg_id": "7000000000000000123", "is_from_me": False, "created_at": None}],
            }])
            p_nt, c_nt = im_sender.send_raw_chat_message(
                "示例好友",
                message_type=150,
                content_obj=file_content,
                send=True,
                task_id="task-audit-nots",
                audit_retry=True,
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (cdp_nots, {}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True, "conversation_id": "0:1:200001:999999"},
                http_request_fn=fail_http,
            )
            self.assertEqual(c_nt, EXIT_UNKNOWN_AUDIT)
            self.assertEqual(p_nt["error"], "audit_inconclusive")

            # 5. Pre-dispatch prepare failure leaves fsm_state == IDLE (never stuck in SEND_VERIFY)
            p_pf, c_pf = im_sender.send_raw_chat_message(
                "示例好友",
                message_type=150,
                content_obj=file_content,
                send=True,
                task_id="task-prep-fail",
                prepare_content_fn=lambda _ctx, _env: {"ok": False, "error": "simulated_upload_failure"},
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (_FakeChatCDP(), {}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True, "conversation_id": "0:1:200001:999999"},
                http_request_fn=fail_http,
            )
            self.assertEqual(c_pf, EXIT_FAILED_DEFINITE)
            self.assertEqual(p_pf["error"], "simulated_upload_failure")
            self.assertEqual(db.db_get_state("fsm_state", "IDLE", db_path=db_path), "IDLE")

    def test_bin_douyin_chat_facade_forwards_patches_to_new_im_submodules(self) -> None:
        facade_path = Path(__file__).resolve().parent.parent / "bin" / "douyin_chat.py"
        spec = importlib.util.spec_from_file_location("douyin_chat_facade_test", str(facade_path))
        assert spec and spec.loader
        import sys
        mod = importlib.util.module_from_spec(spec)
        sys.modules["douyin_chat_facade_test"] = mod
        try:
            spec.loader.exec_module(mod)
            sentinel = lambda *_a, **_kw: {"ok": False, "error": "patched"}
            with mock.patch.object(mod, "probe_conversation_context", sentinel):
                self.assertIs(im_sender.probe_conversation_context, sentinel)
            self.assertIsNot(im_sender.probe_conversation_context, sentinel)
        finally:
            sys.modules.pop("douyin_chat_facade_test", None)


if __name__ == "__main__":
    unittest.main()
