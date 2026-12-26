#!/usr/bin/env python3
"""Offline unit tests for Issue #44 (say-emoji / list-emojis) and Issue #41 (say-file type=150)."""
from __future__ import annotations

import json
import struct
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.adapters.douyin import im_proto
from douyin_bot.features.chat import im_emoji, im_file, im_upload
from douyin_bot.runtime import db, guards, ledger
from douyin_bot.runtime.io_contract import (
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_UNKNOWN_AUDIT,
)
from tests.test_im_upload_and_say_raw import _FakeChatCDP, _build_mock_im_send_response


def _make_minimal_gif(width: int = 64, height: int = 48) -> bytes:
    # Valid GIF89a header + logical screen descriptor + trailer
    return b"GIF89a" + struct.pack("<HHBBB", width, height, 0x00, 0x00, 0x00) + b"\x3B"


def _make_mock_transport(
    *,
    captured_cmd100: List[Dict[str, Any]],
    captured_urls: List[str],
    send_status: int = 0,
    server_msg_id: int = 7000000000000006001,
    raise_on_send: bool = False,
):
    def transport(
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[bytes],
        timeout: float,
    ) -> Tuple[int, Dict[str, str], bytes]:
        captured_urls.append(url)
        if "CUSTOM_STICKER_PAGE" in url:
            return 200, {}, json.dumps({
                "status_code": 0,
                "custom_sticker_page_list": {
                    "total_counts": 1,
                    "resources": [{
                        "stickers": [{
                            "id": 7000000000000009001,
                            "id_str": "7000000000000009001",
                            "origin_package_id": -100000000001,
                            "width": 500,
                            "height": 500,
                            "animate_type": "webp",
                            "sticker_type": 2,
                            "display_name": "开心猫猫",
                            "animate_url": {
                                "uri": "tos-cn-o-0000/synthetic_fav_cat",
                                "url_list": [
                                    "https://example-cdn.invalid/obj/tos-cn-o-0000/synthetic_fav_cat?x-signature=REDACTED_SECRET"
                                ],
                            },
                        }]
                    }],
                },
            }).encode("utf-8")

        if "resource/list/aggregation" in url:
            return 200, {}, json.dumps({
                "status_code": 0,
                "emoticon_data": {
                    "stickers": [{
                        "id": 100000001,
                        "single_hey_can_id": "100000001",
                        "width": 240,
                        "height": 240,
                        "animate_type": "webp",
                        "sticker_type": 21,
                        "author": {"name": "示例作者"},
                        "animate_url": {
                            "uri": "ies.fe.effect/synthetic_trending_1",
                            "url_list": [
                                "https://example-cdn.invalid/ies.fe.effect/synthetic_trending_1?x-signature=REDACTED_TREND"
                            ],
                        },
                    }]
                },
            }).encode("utf-8")

        if "upload/config/v2" in url:
            return 200, {}, json.dumps({
                "public_file_config": {
                    "space_name": "aweme_im_files",
                    "access_key_id": "AKTP_FILE_KEY",
                    "secret_access_key": "SYNTHETIC_FILE_SK",
                    "session_token": "SYNTHETIC_FILE_ST",
                    "expire_at": 4_100_000_000,
                },
                "public_image_config": {
                    "space_name": "zhenzhen",
                    "access_key_id": "AKTP_IMG_KEY",
                    "secret_access_key": "SYNTHETIC_IMG_SK",
                    "session_token": "SYNTHETIC_IMG_ST",
                    "expire_at": 4_100_000_000,
                },
            }).encode("utf-8")

        if "Action=ApplyUploadInner" in url:
            return 200, {}, json.dumps({
                "ResponseMetadata": {},
                "Result": {
                    "SDKParam": {"server_gcm_encryption_mode": 2},
                    "InnerUploadAddress": {
                        "AdvanceOption": {"EncryptionKey": "SYNTHETIC_ENC_KEY"},
                        "UploadNodes": [{
                            "UploadHost": "tos-up.example.invalid",
                            "SessionKey": "session-key-media",
                            "UploadHeader": {},
                            "StoreInfos": [{
                                "StoreUri": "tos-cn-o-00000/synthetic_media_uri",
                                "Auth": "tos-auth-media",
                            }],
                        }],
                    },
                },
            }).encode("utf-8")

        if "/upload/v1/" in url:
            return 200, {}, b'{"code":2000,"message":"ok"}'

        if "Action=CommitUploadInner" in url:
            commit_req = json.loads((body or b"{}").decode("utf-8"))
            is_gif = bool(commit_req.get("Functions"))
            return 200, {}, json.dumps({
                "ResponseMetadata": {},
                "Result": {
                    "Results": [{
                        "Uri": "tos-cn-o-0000/synthetic_gif_uri" if is_gif else "tos-cn-o-00000/synthetic_file_uri",
                        "Encryption": {
                            "Uri": "tos-cn-o-0000/synthetic_gif_uri" if is_gif else "tos-cn-o-00000/synthetic_file_uri",
                            "SecretKey": "c" * 64,
                            "SourceMd5": "d" * 32,
                            "Extra": {"img_width": "64", "img_height": "48", "img_size": "14"} if is_gif else {},
                        },
                    }]
                },
            }).encode("utf-8")

        if im_proto.IM_SEND_URL in url:
            if raise_on_send:
                raise RuntimeError("simulated im send timeout")
            # Decode outgoing cmd 100 protobuf to assert content schema!
            req_fields = {fn: val for fn, _wt, val in im_proto.decode_fields(body or b"")}
            body_fields = {fn: val for fn, _wt, val in im_proto.decode_fields(req_fields[8])}
            send_fields = {fn: val for fn, _wt, val in im_proto.decode_fields(body_fields[100])}
            captured_cmd100.append({
                "message_type": send_fields[6],
                "content": json.loads(send_fields[4].decode("utf-8")),
                "client_message_id": send_fields[8].decode("utf-8"),
            })
            return 200, {}, _build_mock_im_send_response(
                server_message_id=server_msg_id,
                send_status=send_status,
                client_message_id=send_fields[8].decode("utf-8"),
            )
        raise AssertionError(f"Unexpected URL: {url}")

    return transport


class TestImEmojiAndFile(unittest.TestCase):
    def setUp(self) -> None:
        im_upload._GLOBAL_STS_CACHE.clear()

    def test_list_emojis_and_say_emoji_route1_type5_dry_run_and_send(self) -> None:
        captured_cmd100: List[Dict[str, Any]] = []
        captured_urls: List[str] = []
        transport = _make_mock_transport(captured_cmd100=captured_cmd100, captured_urls=captured_urls)

        # 1. list-emojis strips signed URL query strings
        res_list, code_list = im_emoji.run_list_emojis(
            source="all",
            connect_chat_fn=lambda **_kw: (_FakeChatCDP(), {}),
            http_request_fn=transport,
        )
        self.assertEqual(code_list, EXIT_OK)
        self.assertTrue(res_list["ok"])
        self.assertEqual(res_list["counts"], {"favorite": 1, "trending": 1})
        self.assertNotIn("REDACTED_SECRET", json.dumps(res_list))
        self.assertNotIn("REDACTED_TREND", json.dumps(res_list))

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            send_env = Path(td) / "send.env"
            send_env.write_text("DOUYIN_BOT_ALLOW_SEND=1\n", encoding="utf-8")
            db.init_db(db_path)
            guards.allow_chat("示例好友", db_path=db_path)

            # 2. Invalid emoji ID rejected fail-fast (single CDP session)
            p_bad, c_bad = im_emoji.run_say_emoji(
                "示例好友",
                emoji_id="999999999",
                send=False,
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (_FakeChatCDP(), {}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True},
                http_request_fn=transport,
            )
            self.assertEqual(c_bad, EXIT_INVALID_ARG)
            self.assertIn("emoji_not_found", p_bad["error"])

            # 3. Route 1 dry-run: zero cmd 100, zero upload!
            p_dry, c_dry = im_emoji.run_say_emoji(
                "示例好友",
                query="开心猫猫",
                send=False,
                task_id="task-emoji-1",
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (_FakeChatCDP(), {}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True},
                http_request_fn=transport,
            )
            self.assertEqual(c_dry, EXIT_OK)
            self.assertTrue(p_dry["dry_run"])
            self.assertEqual(p_dry["route"], "sticker_type5")
            self.assertEqual(len(captured_cmd100), 0)

            # 4. Route 1 --send: zero upload, SINGLE CDP session, dispatches exact type=5 / aweType=501!
            cdp_connects = [0]
            cdp_ok = _FakeChatCDP(messages_seq=[{
                "ok": True,
                "error_icon_count": 0,
                "items": [{
                    "msg_id": "7000000000000006001",
                    "server_id": "7000000000000006001",
                    "msg_type": 5,
                    "kind": "emoji",
                    "is_from_me": True,
                    "is_delivered": True,
                    "is_sending": False,
                    "has_failed_icon": False,
                }],
            }])

            def _counting_connect(**_kw: Any):
                cdp_connects[0] += 1
                return cdp_ok, {}

            p_send, c_send = im_emoji.run_say_emoji(
                "示例好友",
                emoji_id="7000000000000009001",
                send=True,
                task_id="task-emoji-1",
                verify_timeout=0.5,
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=_counting_connect,
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True},
                http_request_fn=transport,
            )
            self.assertEqual(c_send, EXIT_OK)
            self.assertTrue(p_send["verified"])
            self.assertEqual(cdp_connects[0], 1)
            self.assertEqual(p_send["emoji"]["id"], "7000000000000009001")
            self.assertEqual(len(captured_cmd100), 1)
            self.assertEqual(captured_cmd100[0]["message_type"], 5)
            self.assertEqual(captured_cmd100[0]["content"]["aweType"], 501)
            self.assertEqual(captured_cmd100[0]["content"]["package_id"], -100000000001)
            self.assertFalse(any("ApplyUploadInner" in u for u in captured_urls))

            # 5. Pre-browser gate & ledger precheck MUST block Route 1 with ZERO CDP & ZERO HTTP calls!
            pre_urls = len(captured_urls)

            def _forbid_connect(**_kw: Any):
                raise AssertionError("CDP must NOT be opened when blocked by pre-browser gate or ledger!")

            # Already CONFIRMED task_id -> exit 0, 0 CDP, 0 HTTP
            p_dup, c_dup = im_emoji.run_say_emoji(
                "示例好友",
                emoji_id="7000000000000009001",
                send=True,
                task_id="task-emoji-1",
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=_forbid_connect,
                http_request_fn=transport,
            )
            self.assertEqual(c_dup, EXIT_OK)
            self.assertTrue(p_dup.get("skipped"))
            self.assertEqual(len(captured_urls), pre_urls)

            # PAUSED_FOR_HUMAN -> exit 3, 0 CDP, 0 HTTP
            db.db_set_state("fsm_state", "PAUSED_FOR_HUMAN", db_path=db_path)
            p_pau, c_pau = im_emoji.run_say_emoji(
                "示例好友",
                emoji_id="7000000000000009001",
                send=True,
                task_id="task-emoji-paused",
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=_forbid_connect,
                http_request_fn=transport,
            )
            self.assertEqual(c_pau, EXIT_CAPTCHA_OR_AUTH)
            self.assertEqual(p_pau["error"], "fsm_paused_for_human")
            self.assertEqual(len(captured_urls), pre_urls)
            db.db_set_state("fsm_state", "IDLE", db_path=db_path)

            # Non-whitelisted chat -> exit 5, 0 CDP, 0 HTTP
            p_nwl, c_nwl = im_emoji.run_say_emoji(
                "陌生人",
                emoji_id="7000000000000009001",
                send=True,
                task_id="task-emoji-nwl",
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=_forbid_connect,
                http_request_fn=transport,
            )
            self.assertEqual(c_nwl, EXIT_BLOCKED_GATE)
            self.assertEqual(len(captured_urls), pre_urls)

    def test_fetch_emoji_catalog_nonzero_status_and_multi_resources(self) -> None:
        def err_http(_m, _u, _h, _b, _t):
            return 200, {}, json.dumps({"status_code": 8, "status_msg": "not logged in"}).encode("utf-8")

        res_err = im_emoji.fetch_emoji_catalog("sessionid=x", source="favorite", http_request_fn=err_http)
        self.assertFalse(res_err["ok"])
        self.assertIn("favorite_status_8", res_err["errors"])

        def multi_http(_m, _u, _h, _b, _t):
            return 200, {}, json.dumps({
                "status_code": 0,
                "custom_sticker_page_list": {
                    "resources": [
                        {"stickers": [{"id_str": "1", "animate_url": {"uri": "u/1", "url_list": ["https://e.invalid/1"]}}]},
                        {"stickers": [{"id_str": "2", "animate_url": {"uri": "u/2", "url_list": ["https://e.invalid/2"]}}]},
                    ]
                },
            }).encode("utf-8")

        res_multi = im_emoji.fetch_emoji_catalog("sessionid=x", source="favorite", http_request_fn=multi_http)
        self.assertTrue(res_multi["ok"])
        self.assertEqual([it["id"] for it in res_multi["items"]], ["1", "2"])

    def test_say_emoji_route2_local_gif_validation_dry_run_and_send(self) -> None:
        captured_cmd100: List[Dict[str, Any]] = []
        captured_urls: List[str] = []
        transport = _make_mock_transport(captured_cmd100=captured_cmd100, captured_urls=captured_urls)

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            send_env = Path(td) / "send.env"
            send_env.write_text("DOUYIN_BOT_ALLOW_SEND=1\n", encoding="utf-8")
            db.init_db(db_path)
            guards.allow_chat("示例好友", db_path=db_path)

            bad_gif = Path(td) / "fake.gif"
            bad_gif.write_bytes(b"NOT_A_GIF_AT_ALL")
            p_bad, c_bad = im_emoji.run_say_emoji("示例好友", gif_path=str(bad_gif), db_path=db_path, send_env_file=send_env)
            self.assertEqual(c_bad, EXIT_INVALID_ARG)
            self.assertEqual(p_bad["error"], "invalid_gif_magic_header")

            good_gif = Path(td) / "wave.gif"
            good_gif.write_bytes(_make_minimal_gif(64, 48))

            # Dry-run: zero upload, zero cmd 100!
            p_dry, c_dry = im_emoji.run_say_emoji(
                "示例好友",
                gif_path=str(good_gif),
                send=False,
                task_id="task-gif-1",
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (_FakeChatCDP(), {}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True},
                http_request_fn=transport,
            )
            self.assertEqual(c_dry, EXIT_OK)
            self.assertEqual(p_dry["route"], "gif_type27")
            self.assertEqual(len(captured_urls), 0)

            # Live --send: uploads via zhenzhen + dispatches type=27 / aweType=2703!
            cdp_ok = _FakeChatCDP(messages_seq=[{
                "ok": True,
                "error_icon_count": 0,
                "items": [{
                    "msg_id": "7000000000000006001",
                    "server_id": "7000000000000006001",
                    "msg_type": 27,
                    "kind": "image",
                    "is_from_me": True,
                    "is_delivered": True,
                    "is_sending": False,
                    "has_failed_icon": False,
                }],
            }])
            p_send, c_send = im_emoji.run_say_emoji(
                "示例好友",
                gif_path=str(good_gif),
                send=True,
                task_id="task-gif-1",
                verify_timeout=0.5,
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (cdp_ok, {}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True},
                http_request_fn=transport,
            )
            self.assertEqual(c_send, EXIT_OK)
            self.assertTrue(p_send["verified"])
            self.assertEqual(captured_cmd100[0]["message_type"], 27)
            self.assertEqual(captured_cmd100[0]["content"]["aweType"], 2703)
            self.assertEqual(captured_cmd100[0]["content"]["resource_url"]["oid"], "tos-cn-o-0000/synthetic_gif_uri")

    def test_say_file_type150_validation_dry_run_send_idempotency_and_failure_modes(self) -> None:
        captured_cmd100: List[Dict[str, Any]] = []
        captured_urls: List[str] = []
        transport = _make_mock_transport(captured_cmd100=captured_cmd100, captured_urls=captured_urls)

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            send_env = Path(td) / "send.env"
            send_env.write_text("DOUYIN_BOT_ALLOW_SEND=1\n", encoding="utf-8")
            db.init_db(db_path)
            guards.allow_chat("示例好友", db_path=db_path)

            # Empty / missing / oversized rejected fail-fast
            p_miss, c_miss = im_file.run_say_file("示例好友", str(Path(td) / "nope.txt"), db_path=db_path, send_env_file=send_env)
            self.assertEqual(c_miss, EXIT_INVALID_ARG)

            empty_f = Path(td) / "empty.txt"
            empty_f.write_bytes(b"")
            p_empty, c_empty = im_file.run_say_file("示例好友", str(empty_f), db_path=db_path, send_env_file=send_env)
            self.assertEqual(c_empty, EXIT_INVALID_ARG)

            demo_f = Path(td) / "hello_canary.txt"
            demo_bytes = b"hello douyin file canary\n"
            demo_f.write_bytes(demo_bytes)
            p_big, c_big = im_file.run_say_file("示例好友", str(demo_f), max_bytes=4, db_path=db_path, send_env_file=send_env)
            self.assertEqual(c_big, EXIT_INVALID_ARG)

            # Dry-run: zero upload, exact Phase 0 preview fields, skey redacted
            p_dry, c_dry = im_file.run_say_file(
                "示例好友",
                str(demo_f),
                send=False,
                task_id="task-file-canary-1",
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (_FakeChatCDP(), {}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True},
                http_request_fn=transport,
            )
            self.assertEqual(c_dry, EXIT_OK)
            self.assertTrue(p_dry["dry_run"])
            self.assertEqual(len(captured_urls), 0)
            prev = p_dry["content_preview"]
            self.assertEqual(prev["aweType"], 15001)
            self.assertEqual(prev["name"], "hello_canary.txt")
            self.assertEqual(prev["format"], "txt")
            self.assertEqual(prev["data_size"], len(demo_bytes))
            self.assertEqual(prev["createdAt"], 0)
            self.assertIs(prev["is_card"], False)
            self.assertEqual(prev["msgHint"], "")

            # Live --send: uploads via aweme_im_files + dispatches type=150
            cdp_ok = _FakeChatCDP(messages_seq=[{
                "ok": True,
                "error_icon_count": 0,
                "items": [{
                    "msg_id": "7000000000000006001",
                    "server_id": "7000000000000006001",
                    "msg_type": 150,
                    "kind": "file",
                    "is_from_me": True,
                    "is_delivered": True,
                    "is_sending": False,
                    "has_failed_icon": False,
                }],
            }])
            p_send, c_send = im_file.run_say_file(
                "示例好友",
                str(demo_f),
                send=True,
                task_id="task-file-canary-1",
                verify_timeout=0.5,
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (cdp_ok, {}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True},
                http_request_fn=transport,
            )
            self.assertEqual(c_send, EXIT_OK)
            self.assertTrue(p_send["verified"])
            self.assertEqual(captured_cmd100[0]["message_type"], 150)
            c150 = captured_cmd100[0]["content"]
            self.assertEqual(c150["aweType"], 15001)
            self.assertEqual(c150["name"], "hello_canary.txt")
            self.assertEqual(c150["format"], "txt")
            self.assertEqual(c150["data_size"], len(demo_bytes))
            self.assertEqual(c150["md5"], im_upload.compute_md5_hex(demo_bytes))
            self.assertEqual(c150["skey"], "c" * 64)
            self.assertEqual(c150["uri"], "tos-cn-o-00000/synthetic_file_uri")
            self.assertEqual(c150["createdAt"], 0)
            self.assertIs(c150["is_card"], False)
            self.assertEqual(c150["msgHint"], "")

            # Duplicate --task-id skips without re-uploading or re-sending!
            prev_url_cnt = len(captured_urls)
            p_dup, c_dup = im_file.run_say_file(
                "示例好友",
                str(demo_f),
                send=True,
                task_id="task-file-canary-1",
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (_FakeChatCDP(), {}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True},
                http_request_fn=transport,
            )
            self.assertEqual(c_dup, EXIT_OK)
            self.assertTrue(p_dup.get("skipped"))
            self.assertEqual(len(captured_urls), prev_url_cnt)

            # Transport error on cmd 100 -> UNKNOWN_NEED_AUDIT (exit 6)
            transport_timeout = _make_mock_transport(captured_cmd100=[], captured_urls=[], raise_on_send=True)
            p_unk, c_unk = im_file.run_say_file(
                "示例好友",
                str(demo_f),
                send=True,
                task_id="task-file-unk-1",
                verify_timeout=0.5,
                db_path=db_path,
                send_env_file=send_env,
                connect_chat_fn=lambda **_kw: (_FakeChatCDP(), {}),
                health_check_fn=lambda _c: {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat"},
                ensure_open_fn=lambda _c, _n, **_kw: {"ok": True},
                http_request_fn=transport_timeout,
            )
            self.assertEqual(c_unk, EXIT_UNKNOWN_AUDIT)
            self.assertEqual(p_unk["ledger_status"], ledger.STATUS_UNKNOWN_NEED_AUDIT)


if __name__ == "__main__":
    unittest.main()
