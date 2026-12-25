#!/usr/bin/env python3
"""Offline unit tests for douyin_chat.py and douyin-ctl.py chat resilience, 5-state ledger & CLI wiring."""
from __future__ import annotations

import importlib.util
import inspect
import io
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"
for _p in (str(REPO_ROOT), str(BIN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import douyin_cdp as cdpmod  # noqa: E402
import douyin_chat as dchat  # noqa: E402
from douyin_bot.js import JS_DIR  # noqa: E402
from douyin_bot.runtime import ledger as runtime_ledger  # noqa: E402
from douyin_bot.runtime import safety as runtime_safety  # noqa: E402
from douyin_bot.runtime.io_contract import (  # noqa: E402
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_UNKNOWN_AUDIT,
)


def _find_node_binary():
    found = shutil.which("node")
    if found:
        return found
    candidates = [Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node")]
    nvm_dir = Path.home() / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        candidates.extend(sorted(nvm_dir.glob("*/bin/node"), reverse=True))
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


NODE_BIN = _find_node_binary()


def _strip_js_comments(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    src = re.sub(r"(?m)//[^\n]*$", "", src)
    return src


def _load_douyin_ctl_module():
    """Import bin/douyin-ctl.py cleanly for offline parser & handler testing."""
    ctl_path = BIN_DIR / "douyin-ctl.py"
    spec = importlib.util.spec_from_file_location("douyin_ctl_mod", str(ctl_path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    # If websocket-client isn't installed in system Python, provide a lightweight stub
    # only if needed by sibling modules that have not yet guarded `import websocket`.
    injected_ws = False
    if "websocket" not in sys.modules:
        try:
            import websocket  # noqa: F401
        except ImportError:
            stub = type(sys)("websocket")
            stub.WebSocketTimeoutException = TimeoutError  # type: ignore[attr-defined]
            sys.modules["websocket"] = stub
            injected_ws = True
    try:
        spec.loader.exec_module(mod)
    finally:
        if injected_ws:
            sys.modules.pop("websocket", None)
    return mod


def _init_temp_state_db(db_path: Path) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS patrol_state (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS allowed_chats (
                chat_name TEXT PRIMARY KEY,
                note TEXT
            );
            CREATE TABLE IF NOT EXISTS send_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_name TEXT,
                sent_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                level TEXT,
                action TEXT,
                detail TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        con.commit()
    finally:
        con.close()


class TestDouyinChatPure(unittest.TestCase):
    def test_build_share_work_info_note_and_video(self):
        note = dchat.build_share_work_info({
            "itemId": "7000000000000000002",
            "awemeType": 68,
            "content_name": "示例博主A",
            "content_title": "示例图文合集",
            "image_count": 2,
        })
        self.assertEqual(note["aweme_id"], "7000000000000000002")
        self.assertEqual(note["type"], "note")
        self.assertEqual(note["url"], "https://www.douyin.com/note/7000000000000000002")
        self.assertEqual(note["image_count"], 2)

        vid = dchat.build_share_work_info({
            "itemId": "7000000000000000001",
            "awemeType": 0,
            "content_name": "示例博主B",
            "content_title": "测试视频",
        })
        self.assertEqual(vid["type"], "video")
        self.assertEqual(vid["url"], "https://www.douyin.com/video/7000000000000000001")

        self.assertIsNone(dchat.build_share_work_info({"text": "plain text"}))

    def test_extract_urls_from_text(self):
        urls = dchat.extract_urls_from_text("快看 https://www.douyin.com/video/7000000000000000001 还有 https://v.douyin.com/abc123/")
        self.assertEqual(len(urls), 2)
        self.assertEqual(urls[0]["aweme_id"], "7000000000000000001")
        self.assertEqual(urls[1]["type"], "short_url")

    def test_select_mention_candidate_priority(self):
        items = [
            {"idx": 0, "name": "示例群主", "role": "群主"},
            {"idx": 1, "name": "示例成员B", "role": ""},
            {"idx": 2, "name": "神123", "role": ""},
        ]
        self.assertEqual(dchat.select_mention_candidate(items, "示例群主")["idx"], 0)
        self.assertEqual(dchat.select_mention_candidate(items, "@示例群主")["idx"], 0)
        self.assertEqual(dchat.select_mention_candidate(items, "成员B")["idx"], 1)
        self.assertEqual(dchat.select_mention_candidate(items, "神123")["idx"], 2)
        self.assertIsNone(dchat.select_mention_candidate(items, "不存在的人"))

    def test_select_quote_message_candidate_including_last_me(self):
        msgs = [
            {"box_idx": 3, "msg_id": "7000000000000000101", "sender": "示例账号", "is_from_me": True, "text": "早安"},
            {"box_idx": 2, "msg_id": "7000000000000000102", "sender": "示例群主", "is_from_me": False, "text": "", "share": {"aweme_id": "7000000000000000002", "author": "示例博主A", "title": "示例主题"}},
            {"box_idx": 1, "msg_id": "7000000000000000103", "sender": "示例账号", "is_from_me": True, "text": "这段内容太有意思了"},
            {"box_idx": 0, "msg_id": "7000000000000000104", "sender": "示例群主", "is_from_me": False, "text": "哈哈确实"},
        ]
        # Exact msg_id
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "7000000000000000102")["box_idx"], 2)
        # last, last_other, last_me / latest_me
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "last")["box_idx"], 0)
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "last_other")["box_idx"], 0)
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "last_me")["box_idx"], 1)
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "latest_me")["box_idx"], 1)
        # text snippet & sender:snippet
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "太有意思")["box_idx"], 1)
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "示例群主:示例博主A")["box_idx"], 2)
        self.assertIsNone(dchat.select_quote_message_candidate(msgs, "完全没有的词"))
        # last_me when none from me
        self.assertIsNone(dchat.select_quote_message_candidate([msgs[1], msgs[3]], "last_me"))

    def test_validate_local_image(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # Valid PNG
            png = td_path / "sample.png"
            png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
            res = dchat.validate_local_image(str(png))
            self.assertTrue(res["ok"])
            self.assertEqual(res["ext"], ".png")
            self.assertEqual(res["size_bytes"], 72)

            # Valid uppercase extension
            jpg = td_path / "photo.JPG"
            jpg.write_bytes(b"\xff\xd8\xff\xe0" + b"1" * 16)
            self.assertTrue(dchat.validate_local_image(str(jpg))["ok"])

            # Empty path / missing / directory
            self.assertFalse(dchat.validate_local_image("")["ok"])
            self.assertIn("image_not_found", dchat.validate_local_image(str(td_path / "missing.png"))["error"])
            self.assertIn("image_not_a_file", dchat.validate_local_image(str(td_path))["error"])

            # Unsupported extension
            txt = td_path / "note.txt"
            txt.write_text("hello", encoding="utf-8")
            bad_ext = dchat.validate_local_image(str(txt))
            self.assertFalse(bad_ext["ok"])
            self.assertIn("unsupported_image_extension", bad_ext["error"])

            # Empty file
            empty = td_path / "empty.webp"
            empty.write_bytes(b"")
            self.assertEqual(dchat.validate_local_image(str(empty))["error"], "image_file_empty")

            # Exceeds max_bytes
            big = td_path / "big.jpg"
            big.write_bytes(b"x" * 200)
            too_big = dchat.validate_local_image(str(big), max_bytes=100)
            self.assertFalse(too_big["ok"])
            self.assertIn("image_too_large", too_big["error"])

    def test_scroll_up_helpers(self):
        self.assertEqual(dchat.clamp_scroll_up_steps(0), 0)
        self.assertEqual(dchat.clamp_scroll_up_steps(-5), 0)
        self.assertEqual(dchat.clamp_scroll_up_steps(3), 3)
        self.assertEqual(dchat.clamp_scroll_up_steps(99), 10)
        self.assertEqual(dchat.clamp_scroll_up_steps(None), 0)

        # column-reverse: scrollTop goes negative as user scrolls UP
        p1 = dchat.evaluate_scroll_up_progress(
            boxes_before=15,
            boxes_after=30,
            top_before=0,
            top_after=-480,
            scroll_height_after=2400,
            client_height_after=600,
            is_column_reverse=True,
        )
        self.assertTrue(p1["loaded_more"])
        self.assertEqual(p1["new_boxes"], 15)
        self.assertTrue(p1["moved"])
        self.assertFalse(p1["at_top_edge"])

        # column-reverse at oldest top edge: scrollTop == -(scrollHeight - clientHeight)
        p2 = dchat.evaluate_scroll_up_progress(
            boxes_before=30,
            boxes_after=30,
            top_before=-1800,
            top_after=-1800,
            scroll_height_after=2400,
            client_height_after=600,
            is_column_reverse=True,
        )
        self.assertFalse(p2["loaded_more"])
        self.assertFalse(p2["moved"])
        self.assertTrue(p2["at_top_edge"])

        # Standard column at top edge: scrollTop == 0
        p3 = dchat.evaluate_scroll_up_progress(
            boxes_before=20,
            boxes_after=20,
            top_before=2,
            top_after=0,
            scroll_height_after=1500,
            client_height_after=500,
            is_column_reverse=False,
        )
        self.assertTrue(p3["at_top_edge"])

    def test_select_emoji_reaction_candidate(self):
        items = [
            {"idx": 0, "label": "[微笑]", "title": "[微笑]", "x": 80, "y": 100},
            {"idx": 1, "label": "[酷拽]", "title": "[酷拽]", "x": 110, "y": 100},
            {"idx": 2, "label": "[赞]", "alt": "赞", "x": 140, "y": 100},
            {"idx": 3, "label": "[爱心]", "alt": "爱心", "x": 170, "y": 100},
            {"idx": 4, "label": "[笑哭]", "alt": "笑哭", "x": 200, "y": 100},
        ]
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "微笑")["idx"], 0)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "smile")["idx"], 0)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "😎")["idx"], 1)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "赞")["idx"], 2)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "like")["idx"], 2)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "👍")["idx"], 2)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "heart")["idx"], 3)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "❤️")["idx"], 3)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "😂")["idx"], 4)
        self.assertIsNone(dchat.select_emoji_reaction_candidate(items, "不存在的表情"))

    def test_normalize_dm_profile_url(self):
        self.assertEqual(
            dchat.normalize_dm_profile_url("MS4wLjABAAAA_test_uid"),
            "https://www.douyin.com/user/MS4wLjABAAAA_test_uid",
        )
        self.assertEqual(
            dchat.normalize_dm_profile_url("/user/MS4wLjABAAAA_test_uid"),
            "https://www.douyin.com/user/MS4wLjABAAAA_test_uid",
        )
        self.assertEqual(
            dchat.normalize_dm_profile_url("https://www.douyin.com/user/MS4wLjABAAAA_test_uid"),
            "https://www.douyin.com/user/MS4wLjABAAAA_test_uid",
        )
        with self.assertRaises(ValueError):
            dchat.normalize_dm_profile_url("https://www.douyin.com/chat")
        with self.assertRaises(ValueError):
            dchat.normalize_dm_profile_url("self")
        with self.assertRaises(ValueError):
            dchat.normalize_dm_profile_url("https://example.com/user/abc")

    def test_format_chat_timestamp_variants(self):
        # 10-digit epoch sec & 13-digit epoch ms (int and string, matching ext['s:server_message_create_time'])
        ts_sec = dchat.format_chat_timestamp(1766304000)
        ts_ms = dchat.format_chat_timestamp(1766304000123)
        ts_str_ms = dchat.format_chat_timestamp("1766304000123")
        self.assertRegex(ts_sec, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertEqual(ts_sec, ts_ms)
        self.assertEqual(ts_sec, ts_str_ms)
        # ISO string
        ts_iso = dchat.format_chat_timestamp("2026-12-21T10:15:30.000Z")
        self.assertRegex(ts_iso, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        # Plain local string
        self.assertEqual(dchat.format_chat_timestamp("2026-12-21 18:15:30"), "2026-12-21 18:15:30")
        # Missing / invalid / boolean
        self.assertEqual(dchat.format_chat_timestamp(None), "")
        self.assertEqual(dchat.format_chat_timestamp(""), "")
        self.assertEqual(dchat.format_chat_timestamp(0), "")
        self.assertEqual(dchat.format_chat_timestamp(True), "")

    def test_resolve_chat_messages_group_sender_and_timestamps_bug8(self):
        # Newest-first raw_items (mimicking column-reverse boxes[0..4]):
        # - box 0: consecutive message from member A (sender_dom="", sender_id="100001"), time_dom=""
        # - box 1: unmapped group member B (sender_dom="", sender_id="100002") -> must NOT become group name!
        # - box 2: unmapped group member with no sender_id -> must become "unknown", NEVER group name!
        # - box 3: own message (is_from_me=True, sender_dom="") -> "我"
        # - box 4 (OUTSIDE limit=4!): first bubble of member A burst carrying sender_dom="示例成员A"
        raw_group = [
            {"box_idx": 0, "msg_id": "7000000000000000505", "sender_dom": "", "sender_id": "100001", "is_from_me": False, "created_at": "1766304120000", "time_dom": "", "kind": "text", "text": "连续第二句"},
            {"box_idx": 1, "msg_id": "7000000000000000504", "sender_dom": "", "sender_id": "100002", "is_from_me": False, "created_at": 1766304060000, "time_dom": "", "kind": "text", "text": "未出现在前排的成员"},
            {"box_idx": 2, "msg_id": "7000000000000000503", "sender_dom": "", "sender_id": "", "is_from_me": False, "created_at": None, "time_dom": "18:00", "kind": "text", "text": "匿名特殊气泡"},
            {"box_idx": 3, "msg_id": "7000000000000000502", "sender_dom": "", "sender_id": "999999", "is_from_me": True, "created_at": 1766304010000, "time_dom": "", "kind": "text", "text": "我发的回复"},
            {"box_idx": 4, "msg_id": "7000000000000000501", "sender_dom": "示例成员A", "sender_id": "100001", "is_from_me": False, "created_at": 1766304000000, "time_dom": "17:58", "kind": "text", "text": "第一句"},
        ]
        res = dchat.resolve_chat_messages(raw_group, chat_name="示例群聊", is_group=True, limit=4)
        self.assertTrue(res["is_group"])
        msgs = res["messages"]
        self.assertEqual(len(msgs), 4)
        # Chronological oldest -> newest: box 3, 2, 1, 0
        self.assertEqual(msgs[0]["sender"], "我")
        self.assertRegex(msgs[0]["time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertEqual(msgs[1]["sender"], "unknown")
        self.assertEqual(msgs[1]["time"], "18:00")
        self.assertEqual(msgs[2]["sender"], "user:100002")
        self.assertRegex(msgs[2]["time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        # Consecutive bubble mapped from box 4 outside limit!
        self.assertEqual(msgs[3]["sender"], "示例成员A")
        self.assertEqual(msgs[3]["sender_id"], "100001")
        self.assertRegex(msgs[3]["time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        # CRITICAL: group name MUST NEVER appear as sender in a group chat
        for m in msgs:
            self.assertNotEqual(m["sender"], "示例群聊")

        # 1-on-1 DM: peer message without sender_dom still resolves cleanly to chat_name
        raw_dm = [
            {"box_idx": 0, "msg_id": "7000000000000000601", "sender_dom": "", "sender_id": "200001", "is_from_me": False, "created_at": 1766304000000, "time_dom": "", "kind": "text", "text": "私聊消息"},
        ]
        res_dm = dchat.resolve_chat_messages(raw_dm, chat_name="示例好友", is_group=False, limit=5)
        self.assertFalse(res_dm["is_group"])
        self.assertEqual(res_dm["messages"][0]["sender"], "示例好友")
        self.assertRegex(res_dm["messages"][0]["time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_normalize_inbox_conversation_separates_heat_days_and_real_unread_item1(self):
        # Group row with 🔥 streak 146 and zero real unread -> unread MUST be "" (never "146")!
        c1 = dchat.normalize_inbox_conversation({
            "name": "示例群聊",
            "unread": "",
            "muted_unread": False,
            "heat_days": 146,
            "is_group": True,
            "time": "18:30",
            "preview": "示例消息预览",
        })
        self.assertEqual(c1["name"], "示例群聊")
        self.assertEqual(c1["unread"], "")
        self.assertFalse(c1["muted_unread"])
        self.assertEqual(c1["heat_days"], 146)
        self.assertTrue(c1["is_group"])

        # Row with BOTH real numeric unread badge AND 🔥 streak
        c2 = dchat.normalize_inbox_conversation({
            "name": "示例好友A",
            "unread": "5",
            "muted_unread": False,
            "heat_days": "30",
            "time": "18:35",
            "preview": "新消息",
        })
        self.assertEqual(c2["unread"], "5")
        self.assertEqual(c2["heat_days"], 30)

        # Row with muted unread dot (no numeric badge)
        c3 = dchat.normalize_inbox_conversation({
            "name": "示例免打扰群",
            "unread": "0",
            "muted_unread": True,
            "heat_days": None,
            "time": "昨天",
            "preview": "免打扰消息",
        })
        self.assertEqual(c3["unread"], "")
        self.assertTrue(c3["muted_unread"])
        self.assertNotIn("heat_days", c3)


class _FakeCDP:
    """Minimal mocked CDP client recording calls for offline behavior verification."""

    def __init__(self, eval_side_effects=None, call_responses=None):
        self.eval_side_effects = list(eval_side_effects or [])
        self.call_responses = dict(call_responses or {})
        self.calls = []
        self.js_calls = []
        self.events = []
        self.target_id = "FAKE_CHAT_TID"
        self.role = "chat"
        self.tab_url = "https://www.douyin.com/chat"

    def _consume(self, target, args=None):
        if self.eval_side_effects:
            nxt = self.eval_side_effects.pop(0)
            if callable(nxt):
                try:
                    sig = inspect.signature(nxt)
                    if len(sig.parameters) >= 2:
                        return nxt(target, args)
                except (TypeError, ValueError):
                    pass
                return nxt(target)
            return nxt
        return None

    def eval_js(self, expr, **kwargs):
        self.js_calls.append(("eval", expr, None))
        return self._consume(expr, None)

    def call_js_fn(self, fn_decl, args=None, timeout=15.0):
        self.js_calls.append(("fn", fn_decl, args))
        return self._consume(fn_decl, args)

    def call_js_file(self, js_name, args=None, timeout=15.0):
        self.js_calls.append(("file", js_name, args))
        return self._consume(js_name, args)

    def call(self, method, params=None, **kwargs):
        self.calls.append((method, params or {}))
        resp = self.call_responses.get(method)
        if callable(resp):
            return resp(params or {})
        return resp if resp is not None else {}

    def bring_to_front(self):
        self.calls.append(("Page.bringToFront", {}))

    def pump_events(self, duration=0.1):
        pass

    def close(self):
        pass


class TestDouyinChatMockedFlows(unittest.TestCase):
    def test_send_chat_image_dry_run_never_calls_set_file_input_files(self):
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "demo.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"A" * 32)
            cdp = _FakeCDP(
                eval_side_effects=[
                    {"found": True, "selector": 'input[type="file"][accept*="image"]', "accept": "image/*", "multiple": False, "disabled": False},
                ]
            )
            res = dchat.send_chat_image(cdp, str(img), dry_run=True)
            self.assertTrue(res["ok"])
            self.assertTrue(res["dry_run"])
            self.assertFalse(res["sent"])
            self.assertFalse(res["image_staged"])
            called_methods = [m for m, _ in cdp.calls]
            self.assertNotIn("DOM.setFileInputFiles", called_methods)

    @mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value="")
    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_send_chat_image_live_uses_dom_set_file_input_files(self, _sleep, _toast):
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "demo.jpg"
            img.write_bytes(b"\xff\xd8\xff\xe0" + b"B" * 32)
            cdp = _FakeCDP(
                eval_side_effects=[
                    {"found": True, "selector": '[data-e2e="msg-input"] input[type="file"]', "accept": "image/*", "disabled": False},
                    {
                        "ok": True,
                        "total_boxes": 10,
                        "baseline_self_count": 2,
                        "baseline_error_icon_count": 0,
                        "baseline_tail_msg_key": "7000000000000000800",
                        "tail_msg": {"server_id": "7000000000000000800", "is_from_me": False, "kind": "text"},
                    },
                    {
                        "ok": True,
                        "total_boxes": 11,
                        "baseline_self_count": 3,
                        "baseline_error_icon_count": 0,
                        "baseline_tail_msg_key": "7000000000000000901",
                        "tail_msg": {
                            "server_id": "7000000000000000901",
                            "is_from_me": True,
                            "is_delivered": True,
                            "flight_status": 4,
                            "kind": "image",
                            "msg_type": 27,
                            "has_failed_icon": False,
                        },
                    },
                ],
                call_responses={
                    "DOM.getDocument": {"root": {"nodeId": 1}},
                    "DOM.querySelector": {"nodeId": 42},
                    "DOM.setFileInputFiles": {},
                },
            )
            # Simulate an upload/send XHR event arriving during pump_events to verify incremental drain
            def _pump_with_xhr(duration=0.1):
                cdp.events.extend([
                    {
                        "method": "Network.requestWillBeSent",
                        "params": {"requestId": "req_img_1", "request": {"method": "POST", "url": "https://www.douyin.com/im/send_message?foo=1"}},
                    },
                    {
                        "method": "Network.responseReceived",
                        "params": {"requestId": "req_img_1", "response": {"status": 200, "url": "https://www.douyin.com/im/send_message?foo=1"}},
                    },
                    {
                        "method": "Network.loadingFinished",
                        "params": {"requestId": "req_img_1"},
                    },
                ])
            cdp.pump_events = _pump_with_xhr

            res = dchat.send_chat_image(cdp, str(img), dry_run=False, verify_timeout=2.0)
            self.assertTrue(res["ok"])
            self.assertTrue(res["sent"])
            self.assertTrue(res["verified"])
            self.assertEqual(res["ledger_status"], "CONFIRMED")
            self.assertTrue(res["dom_grew"])
            # Regression: DOM.getDocument MUST use depth=0 (not depth=-1)
            doc_calls = [p for m, p in cdp.calls if m == "DOM.getDocument"]
            self.assertEqual(doc_calls, [{"depth": 0}])
            # Regression: Network.enable MUST pass cdpmod.NETWORK_ENABLE_PARAMS
            net_calls = [p for m, p in cdp.calls if m == "Network.enable"]
            self.assertEqual(net_calls, [cdpmod.NETWORK_ENABLE_PARAMS])
            # Regression: cdp.events MUST be drained incrementally (empty after loop) and XHR captured
            self.assertEqual(cdp.events, [])
            self.assertEqual(len(res["send_xhrs"]), 1)
            self.assertEqual(res["send_xhrs"][0]["status"], 200)
            set_calls = [(m, p) for m, p in cdp.calls if m == "DOM.setFileInputFiles"]
            self.assertEqual(len(set_calls), 1)
            self.assertEqual(set_calls[0][1]["nodeId"], 42)
            self.assertEqual(set_calls[0][1]["files"], [str(img.resolve())])

    @mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value="")
    def test_send_chat_image_clicks_counted_preview_send_button(self, _toast):
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "demo2.jpg"
            img.write_bytes(b"\xff\xd8\xff\xe0" + b"C" * 32)
            modal_js_seen = []
            clicked_send = [False]

            def _js_side(target, args=None):
                if target == "chat_probe.js" and isinstance(args, dict) and args.get("action") == "snapshot_baseline":
                    # Simulate virtualized list cap (total_boxes stays 12!) where newest server_id advances after send
                    if clicked_send[0]:
                        return {
                            "ok": True,
                            "total_boxes": 12,
                            "baseline_self_count": 4,
                            "baseline_error_icon_count": 0,
                            "baseline_tail_msg_key": "7000000000000000999",
                            "tail_msg": {
                                "server_id": "7000000000000000999",
                                "is_from_me": True,
                                "is_delivered": True,
                                "flight_status": 4,
                                "kind": "image",
                                "msg_type": 27,
                                "has_failed_icon": False,
                            },
                        }
                    return {
                        "ok": True,
                        "total_boxes": 12,
                        "baseline_self_count": 4,
                        "baseline_error_icon_count": 0,
                        "baseline_tail_msg_key": "7000000000000000888",
                        "tail_msg": {"server_id": "7000000000000000888", "is_from_me": False, "kind": "text"},
                    }
                if isinstance(target, str) and "querySelector(rel)" in target:
                    return {"found": True, "selector": '[data-e2e="msg-input"] input[type="file"]', "accept": "image/*", "disabled": False}
                if isinstance(target, str) and "sendRe" in target:
                    modal_js_seen.append(target)
                    return {"x": 650.0, "y": 460.0, "label": "发送 (1)"}
                return None

            cdp = _FakeCDP(
                eval_side_effects=[_js_side] * 14,
                call_responses={
                    "DOM.getDocument": {"root": {"nodeId": 1}},
                    "DOM.querySelector": {"nodeId": 55},
                    "DOM.setFileInputFiles": {},
                },
            )

            def _human_click(x, y):
                if x == 650.0 and y == 460.0:
                    clicked_send[0] = True
                    cdp.events.extend([
                        {
                            "method": "Network.requestWillBeSent",
                            "params": {"requestId": "req_img_2", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/send"}},
                        },
                        {
                            "method": "Network.responseReceived",
                            "params": {"requestId": "req_img_2", "response": {"status": 200, "url": "https://imapi.douyin.com/v1/message/send"}},
                        },
                        {
                            "method": "Network.loadingFinished",
                            "params": {"requestId": "req_img_2"},
                        },
                    ])
            cdp.human_click = _human_click

            fake_t = [0.0]

            def _adv_time():
                fake_t[0] += 0.5
                return fake_t[0]

            with mock.patch("douyin_chat.time.sleep", return_value=None), \
                 mock.patch("douyin_chat.time.time", side_effect=_adv_time):
                res = dchat.send_chat_image(cdp, str(img), dry_run=False, verify_timeout=3.0)

            self.assertTrue(res["ok"] and res["verified"] and res["preview_send_clicked"] and res["dom_updated"])
            self.assertEqual(res["latest_msg_id_after"], "7000000000000000999")
            self.assertTrue(modal_js_seen and "发送" in modal_js_seen[0] and "\\d+" in modal_js_seen[0])

    def test_collect_chat_messages_js_never_uses_is_my_message_bug8(self):
        captured_calls = []
        cdp = _FakeCDP(
            eval_side_effects=[
                lambda target, args=None: (captured_calls.append((target, args)) or {
                    "ok": True,
                    "title": "示例群聊",
                    "is_group": True,
                    "member_map": {"100001": "示例成员A"},
                    "total_dom_boxes": 1,
                    "items": [
                        {
                            "box_idx": 0,
                            "msg_id": "7000000000000000701",
                            "sender_dom": "",
                            "sender_id": "100001",
                            "is_from_me": False,
                            "created_at": "1766304120000",
                            "time_dom": "",
                            "kind": "text",
                            "text": "测试",
                        }
                    ],
                })
            ]
        )
        res = dchat.collect_chat_messages(cdp, "示例群聊", limit=5)
        self.assertTrue(res["ok"])
        self.assertEqual(len(captured_calls), 1)
        self.assertEqual(captured_calls[0][0], "chat_probe.js")
        self.assertEqual(captured_calls[0][1]["action"], "messages")
        # Bug 8 regression: executable code in chat_probe.js must NEVER read m.isMyMessage!
        chat_probe_code = _strip_js_comments((JS_DIR / "chat_probe.js").read_text(encoding="utf-8"))
        self.assertNotIn("isMyMessage", chat_probe_code)
        self.assertIn("isFromMe", chat_probe_code)
        self.assertIn("s:server_message_create_time", chat_probe_code)
        self.assertEqual(res["messages"][0]["sender"], "示例成员A")
        self.assertRegex(res["messages"][0]["time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_scroll_chat_history_up_loads_more_chronologically(self, _sleep):
        metrics_seq = [
            {"ok": True, "boxes": 10, "scroll_top": 0, "scroll_height": 1000, "client_height": 500, "is_column_reverse": True, "px": 640, "py": 300, "title": "示例群聊"},
            {"ok": True, "boxes": 20, "scroll_top": -420, "scroll_height": 2000, "client_height": 500, "is_column_reverse": True, "px": 640, "py": 300, "title": "示例群聊"},
            {"ok": True, "boxes": 20, "scroll_top": -420, "scroll_height": 2000, "client_height": 500, "is_column_reverse": True, "px": 640, "py": 300, "title": "示例群聊"},
        ]
        # collect_chat_messages expects newest first (boxes[0] newest) -> reverses to chronological
        collect_raw = {
            "ok": True,
            "title": "示例群聊",
            "is_group": True,
            "total_dom_boxes": 20,
            "items": [
                {"box_idx": 0, "msg_id": "7000000000000000202", "sender": "成员A", "is_from_me": False, "time": "10:02", "kind": "text", "text": "最新消息", "quoted": None, "parsed_content": None},
                {"box_idx": 1, "msg_id": "7000000000000000201", "sender": "成员B", "is_from_me": False, "time": "09:50", "kind": "text", "text": "较早历史消息", "quoted": None, "parsed_content": None},
            ],
        }
        cdp = _FakeCDP(eval_side_effects=metrics_seq + [collect_raw])
        res = dchat.scroll_chat_history_up(cdp, steps=1, chat_name="示例群聊", limit=20)
        self.assertTrue(res["ok"])
        self.assertEqual(res["scroll_up_steps"], 1)
        self.assertTrue(res["loaded_more"])
        self.assertEqual(res["boxes_before"], 10)
        self.assertEqual(res["boxes_after"], 20)
        # Verify chronological oldest -> newest
        self.assertEqual(res["messages"][0]["text"], "较早历史消息")
        self.assertEqual(res["messages"][1]["text"], "最新消息")
        # Verify negative wheel events (scrolling UP)
        wheel_deltas = [p["deltaY"] for m, p in cdp.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mouseWheel"]
        self.assertTrue(len(wheel_deltas) >= 3)
        self.assertTrue(all(d < 0 for d in wheel_deltas))

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_recall_refuses_other_users_message_without_right_click(self, _sleep):
        fake_messages = {
            "ok": True,
            "chat": "示例好友",
            "messages": [
                {"box_idx": 0, "msg_id": "7000000000000000301", "sender": "示例好友", "is_from_me": False, "text": "别人的消息"},
            ],
        }
        cdp = _FakeCDP()
        with mock.patch("douyin_chat.collect_chat_messages", return_value=fake_messages):
            res = dchat.recall_message_in_open_chat(cdp, "示例好友", target_query="7000000000000000301", dry_run=False)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "cannot_recall_other_users_message")
        self.assertEqual(cdp.calls, [])

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_recall_dry_run_checks_menu_and_dismisses_with_escape(self, _sleep):
        fake_messages = {
            "ok": True,
            "chat": "示例好友",
            "messages": [
                {"box_idx": 0, "msg_id": "7000000000000000302", "sender": "我", "is_from_me": True, "text": "我发错啦"},
            ],
        }
        fake_menu = {
            "ok": True,
            "nonce": "tabc12345678",
            "buttons": [{"idx": 0, "label": "回复", "x": 200, "y": 200}, {"idx": 1, "label": "撤回", "x": 200, "y": 230}],
            "emojis": [],
        }
        cdp = _FakeCDP()
        with mock.patch("douyin_chat.collect_chat_messages", return_value=fake_messages), \
             mock.patch("douyin_chat.open_message_context_menu", return_value=fake_menu), \
             mock.patch("douyin_chat.cdpmod.clear_element_tag"):
            res = dchat.recall_message_in_open_chat(cdp, "示例好友", target_query="last_me", dry_run=True)
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["recalled"])
        self.assertTrue(res["recall_available"])
        keys = [p.get("key") for m, p in cdp.calls if m == "Input.dispatchKeyEvent"]
        self.assertIn("Escape", keys)
        # Never clicked left mouse button in dry-run
        clicks = [p for m, p in cdp.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"]
        self.assertEqual(clicks, [])

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_ensure_conversation_open_scrolls_left_list_when_below_fold(self, _sleep):
        # 1) _PROBE_OPEN_CHAT_JS -> {title: '抖音', has_list: False}
        # 2) exit_chat_search_mode_if_open probe -> not in search mode
        # 3) initial visible lookup -> None
        # 4) _probe_left_conversation_scroller -> scroller rect
        # 5) after 1st wheel scroll, visible lookup -> found point
        # 6) click & wait open -> has_list=True, title='示例深层会话'
        cdp = _FakeCDP(
            eval_side_effects=[
                {"title": "抖音", "has_list": False, "msg_count": 0},
                {"in_search_mode": False, "panel_vis": False, "list_hidden": False, "cancel_point": None},
                None,
                {"ok": True, "found": True, "px": 160.0, "py": 320.0, "scroll_top": 0, "scroll_height": 1800, "client_height": 500, "max_top": 1300},
                {"x": 150.0, "y": 410.0},
                {"title": "示例深层会话", "has_list": True, "msg_count": 5},
            ]
        )
        res = dchat.ensure_conversation_open(cdp, "示例深层会话", max_scroll_steps=4)
        self.assertTrue(res["ok"])
        self.assertFalse(res["already_open"])
        self.assertEqual(res["found_via"], "scroll")
        self.assertEqual(res["scrolled_steps"], 1)
        wheel_deltas = [p["deltaY"] for m, p in cdp.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mouseWheel"]
        self.assertTrue(len(wheel_deltas) >= 3)
        self.assertTrue(all(d > 0 for d in wheel_deltas))

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_react_dry_run_and_unsupported_menu(self, _sleep):
        fake_messages = {
            "ok": True,
            "chat": "示例群聊",
            "messages": [
                {"box_idx": 0, "msg_id": "7000000000000000401", "sender": "成员A", "is_from_me": False, "text": "不错"},
            ],
        }
        # Unsupported menu (no emojis)
        cdp1 = _FakeCDP()
        menu_no_emoji = {
            "ok": True,
            "nonce": "tnoemoji1234",
            "buttons": [{"idx": 0, "label": "回复", "x": 200, "y": 200}],
            "emojis": [],
        }
        with mock.patch("douyin_chat.collect_chat_messages", return_value=fake_messages), \
             mock.patch("douyin_chat.open_message_context_menu", return_value=menu_no_emoji), \
             mock.patch("douyin_chat.cdpmod.clear_element_tag"):
            r1 = dchat.react_to_message_in_open_chat(cdp1, "示例群聊", "last_other", "赞", dry_run=True)
        self.assertFalse(r1["ok"])
        self.assertFalse(r1["supported"])
        self.assertEqual(r1["error"], "chat_emoji_reaction_not_supported_in_menu")

        # Supported menu in dry-run -> matches alias & dismisses with Escape without clicking
        cdp2 = _FakeCDP()
        menu_with_emoji = {
            "ok": True,
            "nonce": "temoji123456",
            "buttons": [{"idx": 0, "label": "回复", "x": 200, "y": 200}],
            "emojis": [{"idx": 0, "label": "[微笑]", "title": "[微笑]", "x": 210, "y": 170}],
            "toggle_button": {"x": 320, "y": 170},
        }
        with mock.patch("douyin_chat.collect_chat_messages", return_value=fake_messages), \
             mock.patch("douyin_chat.open_message_context_menu", return_value=menu_with_emoji), \
             mock.patch("douyin_chat.cdpmod.clear_element_tag"):
            r2 = dchat.react_to_message_in_open_chat(cdp2, "示例群聊", "last_other", "smile", dry_run=True)
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["supported"])
        self.assertTrue(r2["dry_run"])
        self.assertFalse(r2["reacted"])
        self.assertFalse(r2["expanded_picker"])
        clicks = [p for m, p in cdp2.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"]
        self.assertEqual(clicks, [])

        # Emoji not in collapsed 5-item row -> expands via .PopBodyEmojiQuickReplytoggleButton, matches in full picker,
        # and in dry-run still dismisses with Escape without clicking the matched emoji cell!
        cdp3 = _FakeCDP()
        expanded_menu = {
            "buttons": [{"idx": 0, "label": "回复", "x": 200, "y": 200}],
            "emojis": [
                {"idx": 0, "label": "[微笑]", "title": "[微笑]", "x": 210, "y": 170},
                {"idx": 1, "label": "[赞]", "title": "[赞]", "x": 250, "y": 210},
            ],
            "toggle_button": {"x": 320, "y": 170},
        }
        with mock.patch("douyin_chat.collect_chat_messages", return_value=fake_messages), \
             mock.patch("douyin_chat.open_message_context_menu", return_value=menu_with_emoji), \
             mock.patch("douyin_chat._read_open_context_menu", return_value=expanded_menu), \
             mock.patch("douyin_chat.cdpmod.clear_element_tag"):
            r3 = dchat.react_to_message_in_open_chat(cdp3, "示例群聊", "last_other", "like", dry_run=True)
        self.assertTrue(r3["ok"])
        self.assertTrue(r3["dry_run"])
        self.assertFalse(r3["reacted"])
        self.assertTrue(r3["expanded_picker"])
        self.assertEqual(r3["matched_emoji"], "[赞]")
        # Only click was on toggle button (320, 170), NEVER on emoji cell (250, 210)!
        pressed = [(p["x"], p["y"]) for m, p in cdp3.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"]
        self.assertEqual(pressed, [(320, 170)])

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_dismiss_context_menu_neutral_click_fallback_and_finally_cleanup_item10(self, _sleep):
        # Case A: Escape closes menu cleanly -> zero neutral click needed
        cdp_ok = _FakeCDP(eval_side_effects=[{"open": False, "neutral_pt": None}])
        self.assertTrue(dchat.dismiss_context_menu(cdp_ok))
        self.assertEqual([p for m, p in cdp_ok.calls if m == "Input.dispatchMouseEvent"], [])

        # Case B: Escape leaves menu hanging open -> fallback left-click on neutral_pt closes it
        cdp_fb = _FakeCDP(
            eval_side_effects=[
                {"open": True, "neutral_pt": {"x": 500.0, "y": 16.0}},
                {"open": False, "neutral_pt": None},
            ]
        )
        self.assertTrue(dchat.dismiss_context_menu(cdp_fb))
        pressed = [(p["x"], p["y"], p.get("button")) for m, p in cdp_fb.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"]
        self.assertEqual(pressed, [(500.0, 16.0, "left")])

        # Case C: Exception mid-flow in react_to_message_in_open_chat triggers finally menu dismissal
        fake_messages = {
            "ok": True,
            "chat": "示例群聊",
            "messages": [{"box_idx": 0, "msg_id": "7000000000000000801", "sender": "成员A", "is_from_me": False, "text": "hello"}],
        }
        fake_menu = {
            "ok": True,
            "nonce": "tboom1234567",
            "buttons": [{"idx": 0, "label": "回复", "x": 200, "y": 200}],
            "emojis": [{"idx": 0, "label": "[微笑]", "title": "[微笑]", "x": 210, "y": 170}],
            "toggle_button": None,
        }
        cdp_err = _FakeCDP()
        dismiss_spy = mock.MagicMock(return_value=True)
        clear_spy = mock.MagicMock()
        with mock.patch("douyin_chat.collect_chat_messages", return_value=fake_messages), \
             mock.patch("douyin_chat.open_message_context_menu", return_value=fake_menu), \
             mock.patch("douyin_chat.select_emoji_reaction_candidate", side_effect=RuntimeError("boom")), \
             mock.patch("douyin_chat._is_context_menu_open", return_value=True), \
             mock.patch("douyin_chat.dismiss_context_menu", dismiss_spy), \
             mock.patch("douyin_chat.cdpmod.clear_element_tag", clear_spy):
            with self.assertRaises(RuntimeError):
                dchat.react_to_message_in_open_chat(cdp_err, "示例群聊", "last_other", "微笑", dry_run=True)
        dismiss_spy.assert_called_once_with(cdp_err)
        clear_spy.assert_called_once_with(cdp_err, "tboom1234567")

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_exit_chat_search_mode_if_open_and_search_miss_cleanup_item103(self, _sleep):
        # Case A: Not in search mode -> returns False, zero clicks
        cdp_clean = _FakeCDP(
            eval_side_effects=[
                {"in_search_mode": False, "panel_vis": False, "list_hidden": False, "cancel_pt": None}
            ]
        )
        self.assertFalse(dchat.exit_chat_search_mode_if_open(cdp_clean))
        self.assertEqual(cdp_clean.calls, [])

        # Case B: Stuck in search mode -> clicks .searchSearchInputsearch_cancel and verifies exit
        cdp_stuck = _FakeCDP(
            eval_side_effects=[
                {"in_search_mode": True, "panel_vis": True, "list_hidden": True, "cancel_pt": {"x": 233.5, "y": 20.0}},
                {"in_search_mode": False, "panel_vis": False, "list_hidden": False, "cancel_pt": None},
            ]
        )
        self.assertTrue(dchat.exit_chat_search_mode_if_open(cdp_stuck))
        pressed = [(p["x"], p["y"]) for m, p in cdp_stuck.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"]
        self.assertEqual(pressed, [(233.5, 20.0)])

        # Case C: _try_search_conversation miss MUST call exit_chat_search_mode_if_open in finally
        cdp_miss = _FakeCDP(
            eval_side_effects=[
                {"x": 120.0, "y": 30.0},  # search input found
                None,                     # _find_visible_conversation_point -> miss
            ]
        )
        exit_spy = mock.MagicMock(return_value=True)
        with mock.patch("douyin_chat.exit_chat_search_mode_if_open", exit_spy):
            res = dchat._try_search_conversation(cdp_miss, "完全不存在的会话")
        self.assertIsNone(res)
        exit_spy.assert_called_once_with(cdp_miss)

    def test_mention_popup_js_role_before_username_and_nested_dedup(self):
        """
        Live Pi 5 regression (#34):
          1) Unrelated visible .semi-popover earlier in DOM must NOT hijack mention popup container.
          2) Nested MentionMentionItemcontainer -> MentionMentionIteminnerContainer -> avatarWrapper
             must be ancestor-deduplicated (each member appears exactly once).
          3) Owner/admin roleTag ('群主'/'管理员') preceding userName in DOM/innerText must NOT be
             misread as member name (both explicit userName child and pure innerText fallback).
        """
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        from douyin_bot.features.chat import composer_ops

        read_js = composer_ops._READ_MENTION_CANDIDATES_JS
        click_js = composer_ops._CLICK_MENTION_POINT_JS
        open_js = composer_ops._IS_MENTION_POPUP_OPEN_JS

        harness = f"""
const vm = require('vm');
const readSrc = {json.dumps(read_js)};
const clickSrc = {json.dumps(click_js)};
const openSrc = {json.dumps(open_js)};

function mk(cfg) {{
  const el = {{
    tagName: (cfg.tag || 'DIV').toUpperCase(),
    className: cfg.className || '',
    innerText: cfg.text || '',
    textContent: cfg.text || '',
    children: [],
    parentElement: null,
    style: cfg.style || {{ display: 'flex', visibility: 'visible', opacity: '1' }},
    getBoundingClientRect: () => cfg.rect || {{ x: 0, y: 0, width: 63, height: 66, top: 0, bottom: 66, left: 0, right: 63 }},
    scrollIntoView: () => {{}},
    querySelector(sel) {{
      const hit = this.querySelectorAll(sel);
      return hit.length ? hit[0] : null;
    }},
    querySelectorAll(sel) {{
      const out = [];
      const parts = sel.split(',').map(s => s.trim()).filter(Boolean);
      const matchSingle = (node, p) => {{
        const notMatch = p.match(/:not\\(\\[class\\*="([^"]+)"\\]\\)/);
        if (notMatch && String(node.className || '').includes(notMatch[1])) return false;
        const cleanP = p.replace(/:not\\([^)]+\\)/g, '');
        if (cleanP === '.semi-popover') return String(node.className || '').split(/\\s+/).includes('semi-popover');
        if (cleanP === '[role="listbox"]' || cleanP === '[role="option"]' || cleanP === 'li') return false;
        const clsSubs = [...cleanP.matchAll(/\\[class\\*="([^"]+)"\\]/g)].map(m => m[1]);
        if (!clsSubs.length) return false;
        return clsSubs.every(sub => String(node.className || '').includes(sub));
      }};
      const walk = (node) => {{
        for (const ch of node.children) {{
          if (parts.some(p => matchSingle(ch, p))) out.push(ch);
          walk(ch);
        }}
      }};
      walk(this);
      return out;
    }}
  }};
  for (const ch of (cfg.children || [])) {{
    ch.parentElement = el;
    el.children.push(ch);
  }}
  return el;
}}

// Unrelated earlier .semi-popover (must NOT be chosen ahead of MsgInputMention)
const unrelatedPopover = mk({{
  className: 'semi-popover',
  text: '无关提示',
  rect: {{ x: 100, y: 100, width: 200, height: 80, top: 100, bottom: 180, left: 100, right: 300 }},
  children: [mk({{ className: 'MentionItem', text: '无关项', rect: {{ x: 110, y: 110, width: 80, height: 30, top: 110, bottom: 140, left: 110, right: 190 }} }})]
}});

// Card 0: Group owner with roleTag BEFORE userName, nested container -> innerContainer -> avatarWrapper
const ownerCard = mk({{
  className: 'MentionMentionItemcontainer',
  text: '群主\\n示例群主',
  rect: {{ x: 340, y: 540, width: 63, height: 66, top: 540, bottom: 606, left: 340, right: 403 }},
  children: [
    mk({{
      className: 'MentionMentionIteminnerContainer',
      text: '群主\\n示例群主',
      rect: {{ x: 340, y: 540, width: 63, height: 66, top: 540, bottom: 606, left: 340, right: 403 }},
      children: [
        mk({{
          className: 'MentionMentionItemavatarWrapper',
          text: '群主',
          rect: {{ x: 347, y: 544, width: 48, height: 48, top: 544, bottom: 592, left: 347, right: 395 }},
          children: [mk({{ className: 'MentionMentionItemroleTag', text: '群主', rect: {{ x: 355, y: 576, width: 32, height: 16, top: 576, bottom: 592, left: 355, right: 387 }} }})]
        }}),
        mk({{ className: 'MentionMentionItemuserName', text: '示例群主', rect: {{ x: 344, y: 592, width: 55, height: 14, top: 592, bottom: 606, left: 344, right: 399 }} }})
      ]
    }})
  ]
}});

// Card 1: Admin card WITHOUT userName class (tests innerText line fallback skipping '管理员') + narrow 36x50 width
const adminFallbackCard = mk({{
  className: 'MentionMentionItemcontainer',
  text: '管理员\\n示例管理员',
  rect: {{ x: 420, y: 540, width: 36, height: 50, top: 540, bottom: 590, left: 420, right: 456 }},
  children: [
    mk({{
      className: 'MentionMentionIteminnerContainer',
      text: '管理员\\n示例管理员',
      rect: {{ x: 420, y: 540, width: 36, height: 50, top: 540, bottom: 590, left: 420, right: 456 }}
    }})
  ]
}});

// Card 2: Regular member
const memberCard = mk({{
  className: 'MentionMentionItemcontainer',
  text: '示例成员B',
  rect: {{ x: 480, y: 540, width: 63, height: 66, top: 540, bottom: 606, left: 480, right: 543 }},
  children: [
    mk({{
      className: 'MentionMentionIteminnerContainer',
      text: '示例成员B',
      rect: {{ x: 480, y: 540, width: 63, height: 66, top: 540, bottom: 606, left: 480, right: 543 }},
      children: [mk({{ className: 'MentionMentionItemuserName', text: '示例成员B', rect: {{ x: 484, y: 592, width: 55, height: 14, top: 592, bottom: 606, left: 484, right: 539 }} }})]
    }})
  ]
}});

const mentionBox = mk({{
  className: 'MsgInputMentionmentionContainer',
  text: '群主\\n示例群主\\n管理员\\n示例管理员\\n示例成员B',
  rect: {{ x: 320, y: 530, width: 944, height: 90, top: 530, bottom: 620, left: 320, right: 1264 }},
  children: [ownerCard, adminFallbackCard, memberCard]
}});

const docRoot = mk({{ className: 'root', children: [unrelatedPopover, mentionBox] }});
const msgInput = mk({{ className: 'msg-input', rect: {{ x: 320, y: 630, width: 944, height: 80, top: 630, bottom: 710, left: 320, right: 1264 }} }});

const sandbox = {{
  getComputedStyle: (el) => el.style || {{}},
  document: {{
    querySelector: (s) => s === '[data-e2e="msg-input"]' ? msgInput : docRoot.querySelector(s),
    querySelectorAll: (s) => docRoot.querySelectorAll(s)
  }}
}};

const readFn = vm.runInNewContext(readSrc, sandbox);
const clickFn = vm.runInNewContext(clickSrc, sandbox);
const openFn = vm.runInNewContext(openSrc, sandbox);

const candidates = readFn();
const clickOwner = clickFn({{ idx: 0 }});
const clickAdmin = clickFn({{ idx: 1 }});
const openBefore = openFn();

// Also verify fallback rowTier 2 ancestor deduplication when outer class does not contain 'MentionItemcontainer'
ownerCard.className = 'MentionItem';
ownerCard.children[0].className = 'MentionItem';
adminFallbackCard.className = 'MentionItem';
adminFallbackCard.children[0].className = 'MentionItem';
memberCard.className = 'MentionItem';
memberCard.children[0].className = 'MentionItem';
const fallbackCandidates = readFn();

console.log(JSON.stringify({{ candidates, clickOwner, clickAdmin, openBefore, fallbackCandidates }}));
"""
        proc = subprocess.run([NODE_BIN, "-e", harness], capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(proc.returncode, 0, f"Node mention harness failed:\n{proc.stderr}")
        res = json.loads(proc.stdout.strip())

        self.assertTrue(res["openBefore"])
        cands = res["candidates"]
        # Exactly 3 deduplicated cards — never 6 or 9 from nested innerContainer / avatarWrapper!
        self.assertEqual(len(cands), 3)
        self.assertEqual(cands[0]["name"], "示例群主")
        self.assertEqual(cands[0]["role"], "群主")
        self.assertEqual(cands[1]["name"], "示例管理员")
        self.assertEqual(cands[1]["role"], "管理员")
        self.assertEqual(cands[2]["name"], "示例成员B")
        self.assertEqual(cands[2]["role"], "")

        # Python candidate selection now cleanly matches group owner by real nickname!
        picked = dchat.select_mention_candidate(cands, "示例群主")
        self.assertIsNotNone(picked)
        self.assertEqual(picked["idx"], 0)
        self.assertEqual(res["clickOwner"], {"x": 371.5, "y": 573.0})
        self.assertEqual(res["clickAdmin"], {"x": 438.0, "y": 565.0})

        # Tier-2 fallback ALSO deduplicates nested MentionItem ancestors cleanly
        self.assertEqual(len(res["fallbackCandidates"]), 3)
        self.assertEqual([c["name"] for c in res["fallbackCandidates"]], ["示例群主", "示例管理员", "示例成员B"])


class TestDouyinCtlCliAndResilience(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctl = _load_douyin_ctl_module()

    def test_db_conn_closes_cleanly_without_resource_warning(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            _init_temp_state_db(db_path)
            with mock.patch.object(self.ctl, "STATE_DB", db_path):
                self.ctl.db_set("fsm_state", "IDLE")
                self.assertEqual(self.ctl.db_get("fsm_state"), "IDLE")
                self.ctl.log_event("INFO", "unit_test", "ok")

    def test_evaluate_chat_send_gates(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            env_path = Path(td) / "send.env"
            _init_temp_state_db(db_path)
            env_path.write_text("SEESTARS_ALLOW_SEND=0\n", encoding="utf-8")
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path):
                g1 = self.ctl.evaluate_chat_send_gates("示例群聊", send_flag=False, text="正常文本")
                self.assertIn("missing_--send_flag", g1["blocked_by"])
                self.assertIn("send.env_SEESTARS_ALLOW_SEND!=1", g1["blocked_by"])
                self.assertIn("chat_not_in_whitelist:示例群聊", g1["blocked_by"])

                # Open all 3 gates
                env_path.write_text("SEESTARS_ALLOW_SEND=1\n", encoding="utf-8")
                with self.ctl.db_conn() as con:
                    con.execute("INSERT INTO allowed_chats(chat_name, note) VALUES(?, 'test')", ("示例群聊",))
                g2 = self.ctl.evaluate_chat_send_gates("示例群聊", send_flag=True, text="正常文本")
                self.assertEqual(g2["blocked_by"], [])

                # Sensitive text still blocked even with all 3 gates open
                g3 = self.ctl.evaluate_chat_send_gates("示例群聊", send_flag=True, text="password: secret123")
                self.assertIn("sensitive_content_matched", g3["blocked_by"])

    def test_cmd_ensure_chat_and_status_chat_tab_missing(self):
        parser = self.ctl.build_parser()
        args = parser.parse_args(["ensure-chat", "--timeout", "8"])
        fake_res = {
            "ok": True,
            "created": True,
            "hydrated": True,
            "safety_hit": False,
            "target_id": "TID_CHAT_NEW",
            "url": "https://www.douyin.com/chat",
            "ms": 420.5,
        }
        buf = io.StringIO()
        with mock.patch.object(cdpmod, "ensure_chat_tab", return_value=fake_res), \
             mock.patch("sys.stdout", buf):
            with self.assertRaises(SystemExit) as cm:
                self.ctl.cmd_ensure_chat(args)
        self.assertEqual(cm.exception.code, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"])
        self.assertTrue(out["created"])
        self.assertTrue(out["hydrated"])
        self.assertEqual(out["target_id"], "TID_CHAT_NEW")
        self.assertEqual(out["url"], "https://www.douyin.com/chat")

    def test_cmd_status_reports_chat_tab_missing_and_supports_ensure_chat_flag(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            env_path = Path(td) / "send.env"
            _init_temp_state_db(db_path)
            env_path.write_text("SEESTARS_ALLOW_SEND=0\n", encoding="utf-8")

            work_tab = {"id": "WORK_1", "url": "about:blank", "title": "", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/fake"}
            fake_cdp = _FakeCDP()
            fake_cdp.target_id = "WORK_1"
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "about:blank", "title": ""}

            parser = self.ctl.build_parser()
            # 1) Without --ensure-chat, chat_tab_missing must be True
            args1 = parser.parse_args(["status"])
            buf1 = io.StringIO()
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path), \
                 mock.patch.object(self.ctl, "list_page_tabs", return_value=[work_tab]), \
                 mock.patch.object(self.ctl, "connect", side_effect=[RuntimeError("no chat"), fake_cdp]), \
                 mock.patch.object(self.ctl, "check_page_health", return_value=fake_health), \
                 mock.patch.object(self.ctl, "run_sh", return_value=""), \
                 mock.patch("sys.stdout", buf1):
                with self.assertRaises(SystemExit) as cm1:
                    self.ctl.cmd_status(args1)
            self.assertEqual(cm1.exception.code, 0)
            out1 = json.loads(buf1.getvalue())
            self.assertTrue(out1["chat_tab_missing"])

            # 2) With --ensure-chat, ensure_chat_tab is called before listing tabs
            chat_tab = {"id": "CHAT_1", "url": "https://www.douyin.com/chat", "title": "抖音", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/chat"}
            fake_chat_cdp = _FakeCDP()
            fake_chat_cdp.target_id = "CHAT_1"
            args2 = parser.parse_args(["status", "--ensure-chat"])
            buf2 = io.StringIO()
            ensure_mock = mock.MagicMock(return_value={"ok": True, "created": True, "hydrated": True, "target_id": "CHAT_1", "url": "https://www.douyin.com/chat", "ms": 300.0})
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path), \
                 mock.patch.object(cdpmod, "ensure_chat_tab", ensure_mock), \
                 mock.patch.object(self.ctl, "list_page_tabs", return_value=[chat_tab, work_tab]), \
                 mock.patch.object(self.ctl, "connect", return_value=fake_chat_cdp), \
                 mock.patch.object(self.ctl, "check_page_health", return_value=fake_health), \
                 mock.patch.object(self.ctl, "run_sh", return_value=""), \
                 mock.patch("sys.stdout", buf2):
                with self.assertRaises(SystemExit) as cm2:
                    self.ctl.cmd_status(args2)
            self.assertEqual(cm2.exception.code, 0)
            ensure_mock.assert_called_once()
            out2 = json.loads(buf2.getvalue())
            self.assertFalse(out2["chat_tab_missing"])
            self.assertTrue(out2["ensure_chat"]["created"])

    def test_cmd_reply_image_dry_run_never_uploads(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path = td_path / "state.db"
            env_path = td_path / "send.env"
            img_path = td_path / "sample.png"
            _init_temp_state_db(db_path)
            env_path.write_text("SEESTARS_ALLOW_SEND=0\n", encoding="utf-8")
            img_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"Z" * 32)

            fake_cdp = _FakeCDP(
                eval_side_effects=[
                    {"found": True, "selector": '.MsgInputFileUploadim-saas-fileUploader input.semi-upload-hidden-input[type="file"]', "accept": "", "disabled": False},
                ],
                call_responses={
                    "Page.captureScreenshot": {"data": "ZmFrZQ=="},
                },
            )
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "示例好友"}
            parser = self.ctl.build_parser()
            args = parser.parse_args(["reply", "--chat", "示例好友", "--image", str(img_path)])
            buf = io.StringIO()
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path), \
                 mock.patch.object(self.ctl, "connect_chat_hydrated", return_value=(fake_cdp, {"created": False})), \
                 mock.patch.object(self.ctl, "check_page_health", return_value=fake_health), \
                 mock.patch.object(self.ctl.douyin_chat, "ensure_conversation_open", return_value={"ok": True, "already_open": True}), \
                 mock.patch("sys.stdout", buf):
                with self.assertRaises(SystemExit) as cm:
                    self.ctl.cmd_reply(args)
            self.assertEqual(cm.exception.code, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["ok"])
            self.assertTrue(out["dry_run"])
            self.assertFalse(out["sent"])
            self.assertFalse(out["image_staged"])
            self.assertIn("missing_--send_flag", out["blocked_by"])
            called_methods = [m for m, _ in fake_cdp.calls]
            self.assertNotIn("DOM.setFileInputFiles", called_methods)

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_cmd_dm_user_parks_work_tab_before_connecting_chat_on_redirect(self, _sleep):
        """Regression for #21: if clicking 私信 redirects work Tab to /chat, park work Tab BEFORE connect_chat_hydrated."""
        call_order = []

        work_cdp = _FakeCDP(
            eval_side_effects=[
                "示例博主主页",
                "https://www.douyin.com/chat?target_uid=123",
            ]
        )
        work_cdp.role = "work"
        work_cdp.target_id = "WORK_TID_1"
        work_cdp.pause_media = lambda: 0

        chat_cdp = _FakeCDP(
            eval_side_effects=[
                "示例博主",
                "https://www.douyin.com/chat?target_uid=123",
            ]
        )
        chat_cdp.role = "chat"
        chat_cdp.target_id = "CHAT_TID_REAL"
        chat_cdp.tab_url = "https://www.douyin.com/chat"

        def _fake_park(c, work_target_id="", **kwargs):
            call_order.append(("park_work", work_target_id))
            return {"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}

        def _fake_connect_chat(bring_to_front=True, timeout=12.0):
            call_order.append(("connect_chat_hydrated", bring_to_front))
            return chat_cdp, {"ok": True, "created": False, "hydrated": True}

        parser = self.ctl.build_parser()
        args = parser.parse_args(["dm-user", "MS4wLjABAAAA_test_uid", "--wait", "0.1"])
        buf = io.StringIO()
        with mock.patch.object(self.ctl.time, "sleep", return_value=None), \
             mock.patch.object(self.ctl, "connect", return_value=work_cdp), \
             mock.patch.object(self.ctl, "list_page_tabs", return_value=[{"id": "WORK_TID_1", "url": "https://www.douyin.com/user/MS4wLjABAAAA_test_uid"}]), \
             mock.patch.object(self.ctl, "human_move_and_click"), \
             mock.patch.object(self.ctl, "connect_chat_hydrated", side_effect=_fake_connect_chat), \
             mock.patch.object(self.ctl, "_ensure_chat_tab", return_value={"ok": True, "hydrated": True}), \
             mock.patch.object(cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False}), \
             mock.patch.object(cdpmod, "park_work_and_refocus_chat", side_effect=_fake_park), \
             mock.patch.object(self.ctl.douyin_chat, "locate_profile_dm_button", return_value={"found": True, "text": "私信", "tag": "BUTTON", "href": "", "target_attr": "", "x": 300.0, "y": 240.0}), \
             mock.patch("sys.stdout", buf):
            with self.assertRaises(SystemExit) as cm:
                self.ctl.cmd_dm_user(args)

        self.assertEqual(cm.exception.code, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"])
        self.assertEqual(out["mode"], "handed_off_to_chat_tab")
        # Crucial invariant: work Tab parked FIRST, before connect_chat_hydrated, and not double-parked in finally
        self.assertEqual(
            call_order,
            [("park_work", "WORK_TID_1"), ("connect_chat_hydrated", True)],
        )

    def test_cmd_dm_user_polls_for_delayed_profile_hydration(self):
        work_cdp = _FakeCDP(
            eval_side_effects=[
                "示例博主主页",
                "https://www.douyin.com/user/MS4wLjABAAAA_test_uid",
            ]
        )
        work_cdp.role = "work"
        work_cdp.target_id = "WORK_TID_2"
        work_cdp.pause_media = lambda: 0

        locate_results = iter([
            {"found": True, "hydrated": False, "text": "私信", "tag": "BUTTON", "x": 320.0, "y": 240.0},
            {"found": False},
            {"found": True, "hydrated": True, "text": "私信", "tag": "BUTTON", "href": "", "target_attr": "", "x": 320.0, "y": 240.0},
        ])
        parser = self.ctl.build_parser()
        args = parser.parse_args(["dm-user", "MS4wLjABAAAA_test_uid", "--wait", "0.1"])
        buf = io.StringIO()
        with mock.patch.object(self.ctl.time, "sleep", return_value=None), \
             mock.patch.object(self.ctl, "connect", return_value=work_cdp), \
             mock.patch.object(self.ctl, "list_page_tabs", return_value=[{"id": "WORK_TID_2", "url": "https://www.douyin.com/user/MS4wLjABAAAA_test_uid"}]), \
             mock.patch.object(self.ctl, "human_move_and_click"), \
             mock.patch.object(cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False}), \
             mock.patch.object(cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
             mock.patch.object(self.ctl.douyin_chat, "locate_profile_dm_button", side_effect=lambda _c: next(locate_results)) as m_loc, \
             mock.patch.object(self.ctl.douyin_chat, "inspect_inline_dm_drawer", return_value={"open": True, "kind": "im_dialog"}), \
             mock.patch("sys.stdout", buf):
            with self.assertRaises(SystemExit) as cm:
                self.ctl.cmd_dm_user(args)

        self.assertEqual(cm.exception.code, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"])
        self.assertEqual(out["mode"], "im_dialog")
        self.assertEqual(m_loc.call_count, 3)

    def test_check_page_health_delegates_cookie_retry_and_visible_modal_bug6(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            _init_temp_state_db(db_path)
            # Attempt 1 empty cookies, attempt 2 has sessionid; loginModal=False -> stays logged_in, NOT paused
            cookie_responses = iter([
                {"cookies": []},
                {"cookies": [{"name": "sessionid", "value": "x"}]},
            ])
            cdp = _FakeCDP(
                eval_side_effects=[
                    {
                        "url": "https://www.douyin.com/search/python?type=user",
                        "title": "搜索",
                        "hasCaptchaText": False,
                        "visibleCaptchaBoxes": 0,
                        "visibleLoginModal": False,
                        "videoCount": 0,
                        "playingVideos": 0,
                    }
                ],
                call_responses={"Network.getCookies": lambda _p: next(cookie_responses)},
            )
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(runtime_safety.time, "sleep", return_value=None):
                health = self.ctl.check_page_health(cdp)
                self.assertTrue(health["logged_in"])
                self.assertTrue(health["has_login_cookie"])
                self.assertFalse(health["captcha_detected"])
                self.assertEqual(self.ctl.db_get("fsm_state", "IDLE"), "IDLE")

            # Visible blocking visibleLoginModal=True pauses FSM even with cookie
            cdp2 = _FakeCDP(
                eval_side_effects=[
                    {
                        "url": "https://www.douyin.com/chat",
                        "title": "抖音",
                        "hasCaptchaText": False,
                        "visibleCaptchaBoxes": 0,
                        "visibleLoginModal": True,
                        "videoCount": 0,
                        "playingVideos": 0,
                    }
                ],
                call_responses={"Network.getCookies": {"cookies": [{"name": "sessionid", "value": "x"}]}},
            )
            with mock.patch.object(self.ctl, "STATE_DB", db_path):
                health2 = self.ctl.check_page_health(cdp2)
                self.assertFalse(health2["logged_in"])
                self.assertEqual(self.ctl.db_get("fsm_state", "IDLE"), "PAUSED_FOR_HUMAN")

    def test_cmd_check_inbox_separates_streak_from_unread_item1(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            _init_temp_state_db(db_path)
            captured_calls = []
            fake_dom = {
                "ok": True,
                "degraded": False,
                "degraded_via": None,
                "header_badges": [],
                "conversations": [
                    {"name": "示例群聊", "unread": "", "muted_unread": False, "heat_days": 146, "is_group": True, "time": "19:20", "preview": "示例成员: 晚安", "source": "data-e2e+fiber"},
                    {"name": "示例好友", "unread": "2", "muted_unread": False, "heat_days": None, "is_group": False, "time": "19:21", "preview": "在吗", "source": "data-e2e+fiber"},
                ],
            }
            fake_cdp = _FakeCDP(
                eval_side_effects=[
                    {"ok": True, "in_search_mode": False, "list_hidden": False, "cancel_point": None},
                    lambda target, args=None: (captured_calls.append((target, args)) or fake_dom),
                ]
            )
            fake_cdp.pause_media = lambda: 0
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "抖音"}
            parser = self.ctl.build_parser()
            args = parser.parse_args(["check-inbox"])
            buf = io.StringIO()
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "connect_chat_hydrated", return_value=(fake_cdp, {"created": False})), \
                 mock.patch.object(self.ctl, "check_page_health", return_value=fake_health), \
                 mock.patch.object(self.ctl, "open_im_drawer", return_value=True), \
                 mock.patch("sys.stdout", buf):
                with self.assertRaises(SystemExit) as cm:
                    self.ctl.cmd_check_inbox(args)
            self.assertEqual(cm.exception.code, 0)
            self.assertEqual(len(captured_calls), 1)
            # Behavioral contract: check-inbox delegates to chat_probe.js (action="inbox") with ZERO CSS Modules in Python!
            self.assertEqual(captured_calls[0][0], "chat_probe.js")
            self.assertEqual(captured_calls[0][1]["action"], "inbox")

            out = json.loads(buf.getvalue())
            self.assertTrue(out["ok"])
            self.assertEqual(len(out["conversations"]), 2)
            self.assertEqual(out["conversations"][0]["name"], "示例群聊")
            self.assertEqual(out["conversations"][0]["unread"], "")
            self.assertEqual(out["conversations"][0]["heat_days"], 146)
            self.assertFalse(out["conversations"][0]["muted_unread"])
            self.assertEqual(out["conversations"][1]["unread"], "2")

    def test_chat_probe_fixture_behavioral_streak_unread_fiber_and_failed_icon(self):
        """
        Phase 4 behavioral upgrade: execute real `douyin_bot/js/chat_probe.js` against the sanitized
        `tests/fixtures/chat_inbox_and_messages.html` DOM + 3-level Object.create Fiber harness.
        Replaces brittle `.ConversationItem*` JS source literal checks.
        """
        fixture_path = FIXTURES_DIR / "chat_inbox_and_messages.html"
        self.assertTrue(fixture_path.is_file(), "Sanitized chat fixture HTML must exist")
        fixture_html = fixture_path.read_text(encoding="utf-8")
        # Verify sanitized fixture anchors exist and contain synthetic names
        self.assertIn('data-e2e="conversation-item"', fixture_html)
        self.assertIn('data-e2e="msg-item-content"', fixture_html)
        self.assertIn('data-e2e="msg-item-reference"', fixture_html)
        self.assertIn("SamplePeer", fixture_html)
        self.assertIn("SampleGroupChat", fixture_html)
        self.assertIn("ContentSideSendStatusretry", fixture_html)

        if NODE_BIN is None:
            self.skipTest("node binary not available on host")

        chat_probe_path = str(JS_DIR / "chat_probe.js")
        harness = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(chat_probe_path)}, 'utf8');

function mk(cfg) {{
  const attrs = cfg.attrs || {{}};
  const el = {{
    tagName: (cfg.tag || 'DIV').toUpperCase(),
    className: cfg.className || '',
    innerText: cfg.text || '',
    textContent: cfg.text || '',
    children: cfg.children || [],
    parentElement: null,
    style: cfg.style || {{ display: 'block', visibility: 'visible', opacity: '1' }},
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    getBoundingClientRect: () => cfg.rect || {{ x: 0, y: 0, width: 100, height: 40, top: 0, bottom: 40, left: 0, right: 100 }},
    querySelector: (s) => (cfg.qs && cfg.qs[s]) || null,
    querySelectorAll: (s) => (cfg.qsa && cfg.qsa[s]) || [],
    closest: (s) => (cfg.closest && cfg.closest[s]) || null,
    contains: (n) => n === el || (cfg.children || []).includes(n),
    cloneNode: () => cfg.clone || null
  }};
  if (cfg.fiber) el.__reactFiber$fx = cfg.fiber;
  return el;
}}

// Fixture Row 1: SamplePeer with BOTH streak (42) and numeric unread badge (3) + 3-level Object.create Fiber
const peerProto = {{ get unreadCount() {{ return 3; }}, get isMuted() {{ return false; }}, get type() {{ return 1; }} }};
const peerInst = Object.create(peerProto);
peerInst.id = '0:1:70001:70002';
peerInst.bizType = 1;
peerInst.coreInfo = {{ name: 'SamplePeer' }};
const streak42 = mk({{ className: 'commonStreaknormalText', text: '42', rect: {{ left: 90, top: 70, width: 18, height: 14, right: 108, bottom: 84 }} }});
const badge3 = mk({{ className: 'semi-badge-count', text: '3', rect: {{ left: 265, top: 70, width: 18, height: 18, right: 283, bottom: 88 }} }});
const convPeer = mk({{
  attrs: {{ 'data-e2e': 'conversation-item' }},
  text: 'SamplePeer\\n42\\n14:20\\n最新一条消息预览\\n3',
  rect: {{ left: 0, top: 60, width: 303, height: 64, right: 303, bottom: 124 }},
  qs: {{ '[class*="Streak"][class*="Text"], [class*="streakContainer"], [class*="Streak"]': streak42 }},
  qsa: {{ '.semi-badge-count, [class*="unreadCount"] .semi-badge-count, [class*="unreadCount"], [class*="UnreadCount"]': [badge3] }},
  fiber: {{ memoizedProps: {{ conversation: Object.create(peerInst) }}, return: null }}
}});

// Fixture Row 2: SampleGroupChat with muted unread dot, ZERO streak, and group Fiber
const grpProto = {{ get unreadCount() {{ return 5; }}, get isMuted() {{ return true; }}, get type() {{ return 2; }} }};
const grpInst = Object.create(grpProto);
grpInst.id = '0:2:70009';
grpInst.bizType = 2;
grpInst.coreInfo = {{ name: 'SampleGroupChat' }};
const mutedDot = mk({{ className: 'ConversationItemUnReadCountmutedUnreadBadge', text: '', rect: {{ left: 270, top: 140, width: 8, height: 8, right: 278, bottom: 148 }} }});
const convGroup = mk({{
  attrs: {{ 'data-e2e': 'conversation-item' }},
  text: 'SampleGroupChat\\n昨天 21:00\\n群消息摘要',
  rect: {{ left: 0, top: 128, width: 303, height: 64, right: 303, bottom: 192 }},
  qs: {{ '[class*="mutedUnread"], [class*="MutedUnread"]': mutedDot }},
  fiber: {{ memoizedProps: {{ conversation: Object.create(grpInst) }}, return: null }}
}});

// Fixture Messages (column-reverse): Box 0 failed-self, Box 1 delivered-self w/ nested reference, Box 2 peer w/ Bug 8 trap
const retryIcon = mk({{ className: 'ContentSideSendStatusretry', attrs: {{ 'aria-label': '发送失败，点击重发' }}, rect: {{ left: 820, top: 530, width: 16, height: 16, right: 836, bottom: 546 }} }});
const selfAv0 = mk({{ tag: 'IMG', attrs: {{ alt: '我' }}, rect: {{ left: 1210, top: 520, width: 36, height: 36, right: 1246, bottom: 556 }} }});
const content0 = mk({{
  attrs: {{ 'data-e2e': 'msg-item-content' }},
  text: '发送受限测试',
  rect: {{ left: 950, top: 520, width: 220, height: 36, right: 1170, bottom: 556 }},
  fiber: {{ memoizedProps: {{ message: Object.assign(Object.create({{ get isFromMe() {{ return true; }} }}), {{ clientId: 'cid-fail-0', type: 7, flightStatus: 2 }}) }}, return: null }}
}});
const box0 = mk({{
  qs: {{ 'img[class*="avatar"], img[class*="Avatar"], .semi-avatar img, img, [role="img"]': selfAv0 }},
  qsa: {{ ".ContentSideSendStatusretry, .ContentSideSendStatustoRetry, .ContentSideSendStatusicon, [class*='SendStatus'][class*='retry'], [class*='SendStatus'][class*='fail'], [aria-label*='重发'], [title*='重发']": [retryIcon] }}
}});
content0.parentElement = box0;

const sended1 = mk({{ className: 'ContentSideSendStatussended', text: '已送达', rect: {{ left: 860, top: 450, width: 36, height: 16, right: 896, bottom: 466 }} }});
const ref1 = mk({{ attrs: {{ 'data-e2e': 'msg-item-reference' }}, text: 'SamplePeer: 周末一起看展吗', rect: {{ left: 940, top: 430, width: 210, height: 18, right: 1150, bottom: 448 }} }});
const selfAv1 = mk({{ tag: 'IMG', attrs: {{ alt: '我' }}, rect: {{ left: 1210, top: 430, width: 36, height: 36, right: 1246, bottom: 466 }} }});
const content1 = mk({{
  attrs: {{ 'data-e2e': 'msg-item-content' }},
  text: 'SamplePeer: 周末一起看展吗\\n好的没问题',
  rect: {{ left: 940, top: 430, width: 230, height: 48, right: 1170, bottom: 478 }},
  fiber: {{ memoizedProps: {{ message: Object.assign(Object.create({{ get isFromMe() {{ return true; }} }}), {{ serverId: '7000000000000000511', type: 7, flightStatus: 4 }}) }}, return: null }}
}});
const box1 = mk({{
  qs: {{
    'img[class*="avatar"], img[class*="Avatar"], .semi-avatar img, img, [role="img"]': selfAv1,
    '[data-e2e="msg-item-reference"]': ref1
  }},
  qsa: {{ '.ContentSideSendStatussended': [sended1] }}
}});
content1.parentElement = box1;

// Box 2: peer message with Live Bug 8 trap (isMyMessage=true own prop, isFromMe=false prototype getter)
const peerMsgInst = Object.assign(Object.create({{ get isFromMe() {{ return false; }} }}), {{ serverId: '7000000000000000510', type: 7, sender: '100001', flightStatus: 4 }});
const peerMsgWrap = Object.create(peerMsgInst);
peerMsgWrap.isMyMessage = true;
const peerAv2 = mk({{ tag: 'IMG', attrs: {{ alt: 'SamplePeer' }}, rect: {{ left: 320, top: 360, width: 36, height: 36, right: 356, bottom: 396 }} }});
const content2 = mk({{
  attrs: {{ 'data-e2e': 'msg-item-content' }},
  text: '周末一起看展吗',
  rect: {{ left: 370, top: 360, width: 160, height: 36, right: 530, bottom: 396 }},
  fiber: {{ memoizedProps: {{ message: peerMsgWrap }}, return: null }}
}});
const box2 = mk({{
  qs: {{ 'img[class*="avatar"], img[class*="Avatar"], .semi-avatar img, img, [role="img"]': peerAv2 }}
}});
content2.parentElement = box2;

const msgList = mk({{
  style: {{ display: 'flex', flexDirection: 'column-reverse', overflowY: 'auto', visibility: 'visible', opacity: '1' }},
  rect: {{ left: 304, top: 60, width: 976, height: 584, right: 1280, bottom: 644 }},
  qsa: {{ '[data-e2e="msg-item-content"]': [content0, content1, content2] }}
}});
box0.parentElement = msgList;
box1.parentElement = msgList;
box2.parentElement = msgList;

const sandbox = {{
  window: {{ innerWidth: 1280, innerHeight: 720, location: {{ href: 'https://www.douyin.com/chat', pathname: '/chat' }}, getComputedStyle: (el) => el.style || {{}} }},
  document: {{
    title: 'SamplePeer',
    body: {{ innerText: '' }},
    querySelector: () => null,
    querySelectorAll(s) {{
      if (s === '[data-e2e="conversation-item"]') return [convPeer, convGroup];
      if (s === '[data-e2e="msg-item-content"]') return [content0, content1, content2];
      return [];
    }}
  }}
}};

const fn = vm.runInNewContext(src, sandbox);
console.log(JSON.stringify({{
  inbox: fn({{ action: 'inbox', limit: 10 }}),
  baseline: fn({{ action: 'snapshot_baseline' }}),
  messages: fn({{ action: 'messages', limit: 10 }})
}}));
"""
        proc = subprocess.run([NODE_BIN, "-e", harness], capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(proc.returncode, 0, f"Node fixture harness failed:\n{proc.stderr}")
        res = json.loads(proc.stdout.strip())

        # 1. Inbox separates streak heat_days=42 from real numeric unread="3", and detects muted_unread on group
        convs = res["inbox"]["conversations"]
        self.assertEqual(len(convs), 2)
        self.assertEqual(convs[0]["name"], "SamplePeer")
        self.assertEqual(convs[0]["unread"], "3")
        self.assertEqual(convs[0]["heat_days"], 42)
        self.assertFalse(convs[0]["muted_unread"])
        self.assertEqual(convs[1]["name"], "SampleGroupChat")
        self.assertEqual(convs[1]["unread"], "")
        self.assertTrue(convs[1]["muted_unread"])
        self.assertTrue(convs[1]["is_group"])
        self.assertIsNone(convs[1]["heat_days"])

        # 2. Baseline captures red failure exclamation count & failed tail bubble
        self.assertTrue(res["baseline"]["is_column_reverse"])
        self.assertEqual(res["baseline"]["baseline_error_icon_count"], 1)
        self.assertTrue(res["baseline"]["tail_msg"]["has_failed_icon"])
        self.assertFalse(res["baseline"]["tail_msg"]["is_delivered"])

        # 3. Messages strip nested [data-e2e="msg-item-reference"] and defeat Bug 8 isMyMessage trap
        items = res["messages"]["items"]
        self.assertEqual(len(items), 3)
        self.assertTrue(items[0]["is_from_me"] and items[0]["has_failed_icon"])
        self.assertTrue(items[1]["is_from_me"] and items[1]["is_delivered"])
        self.assertEqual(items[1]["quoted"], "SamplePeer: 周末一起看展吗")
        self.assertEqual(items[1]["text"], "好的没问题")
        self.assertIs(items[2]["is_from_me"], False)  # MUST ignore isMyMessage=true!

    def test_cli_parser_registration_smoke(self):
        parser = self.ctl.build_parser()

        # Core & chat subcommands
        a_status = parser.parse_args(["status", "--ensure-chat"])
        self.assertTrue(a_status.ensure_chat)

        a_echat = parser.parse_args(["ensure-chat", "--timeout", "10"])
        self.assertEqual(a_echat.timeout, 10.0)
        self.assertTrue(a_echat.wait_hydrated)

        a_rchat = parser.parse_args(["read-chat", "示例群聊", "--scroll-up", "3", "--limit", "40"])
        self.assertEqual(a_rchat.chat, "示例群聊")
        self.assertEqual(a_rchat.scroll_up, 3)
        self.assertEqual(a_rchat.limit, 40)

        a_reply_img = parser.parse_args(["reply", "--chat", "示例好友", "--image", "/tmp/demo.png", "--task-id", "t_rep_1", "--audit-retry", "--max-attempts", "3"])
        self.assertEqual(a_reply_img.text, "")
        self.assertEqual(a_reply_img.image, "/tmp/demo.png")
        self.assertEqual(a_reply_img.task_id, "t_rep_1")
        self.assertTrue(a_reply_img.audit_retry)
        self.assertEqual(a_reply_img.max_attempts, 3)
        self.assertFalse(a_reply_img.send)

        a_say_img = parser.parse_args(["say", "示例好友", "--image", "/tmp/demo.png", "--task-id", "t_say_1"])
        self.assertEqual(a_say_img.text, "")
        self.assertEqual(a_say_img.image, "/tmp/demo.png")
        self.assertEqual(a_say_img.task_id, "t_say_1")
        self.assertTrue(a_say_img.send)

        a_canary = parser.parse_args(["canary", "--suite", "core", "--sample-aweme", "7000000000000000001", "--dump-sanitized-fixture", "/tmp/fx"])
        self.assertEqual(a_canary.suite, "core")
        self.assertEqual(a_canary.sample_aweme, "7000000000000000001")
        self.assertEqual(a_canary.dump_sanitized_fixture, "/tmp/fx")

        a_creact = parser.parse_args(["chat-react", "示例群聊", "--target", "last_other", "--emoji", "赞"])
        self.assertEqual(a_creact.target, "last_other")
        self.assertEqual(a_creact.emoji, "赞")
        self.assertFalse(a_creact.send)

        a_crecall = parser.parse_args(["chat-recall", "示例好友", "--target", "last_me"])
        self.assertEqual(a_crecall.target, "last_me")
        self.assertFalse(a_crecall.send)

        a_dm = parser.parse_args(["dm-user", "MS4wLjABAAAA_test_uid"])
        self.assertEqual(a_dm.target, "MS4wLjABAAAA_test_uid")
        self.assertFalse(a_dm.no_park)

        # Wired peer module subcommands & new flags
        a_read = parser.parse_args(["read", "7000000000000000001", "--comments-only", "--timeout", "30", "--heartbeat", "3"])
        self.assertTrue(a_read.comments_only)
        self.assertEqual(a_read.timeout, 30.0)
        self.assertEqual(a_read.heartbeat, 3.0)

        a_comments = parser.parse_args(["comments", "7000000000000000001", "--limit", "25", "--with-replies", "--replies-of", "7000000000000000010"])
        self.assertEqual(a_comments.limit, 25)
        self.assertTrue(a_comments.with_replies)
        self.assertEqual(a_comments.replies_of, "7000000000000000010")

        a_comment_reply = parser.parse_args([
            "comment", "7000000000000000001", "--text", "赞同",
            "--reply-to", "7000000000000000010", "--type", "article", "--timeout", "30", "--heartbeat", "5",
        ])
        self.assertEqual(a_comment_reply.reply_to, "7000000000000000010")
        self.assertEqual(a_comment_reply.type, "article")
        self.assertEqual(a_comment_reply.timeout, 30.0)
        self.assertEqual(a_comment_reply.heartbeat, 5.0)
        self.assertFalse(a_comment_reply.send)

        a_clike = parser.parse_args([
            "comment-like", "7000000000000000001", "--cid", "7000000000000000010",
            "--task-id", "t1", "--type", "article", "--timeout", "30", "--heartbeat", "4",
        ])
        self.assertEqual(a_clike.cid, "7000000000000000010")
        self.assertEqual(a_clike.type, "article")
        self.assertEqual(a_clike.timeout, 30.0)
        self.assertEqual(a_clike.heartbeat, 4.0)
        self.assertFalse(a_clike.send)

        a_like_art = parser.parse_args(["like", "7000000000000000001", "--type", "article"])
        self.assertEqual(a_like_art.type, "article")

        a_fav_art = parser.parse_args(["favorite", "7000000000000000001", "--type", "article"])
        self.assertEqual(a_fav_art.type, "article")

        a_eng_art = parser.parse_args(["engage", "7000000000000000001", "--like", "--type", "article"])
        self.assertEqual(a_eng_art.type, "article")

        a_search_user = parser.parse_args(["search", "测试用户", "--type", "user", "--limit", "5"])
        self.assertEqual(a_search_user.search_type, "user")

        a_profile_tab = parser.parse_args(["profile", "self", "--tab", "likes", "--limit", "5"])
        self.assertEqual(a_profile_tab.tab, "likes")

        a_notif = parser.parse_args(["notifications", "--category", "comment", "--limit", "10", "--unread-only"])
        self.assertEqual(a_notif.category, "comment")
        self.assertTrue(a_notif.unread_only)

        a_follow = parser.parse_args(["follow", "MS4wLjABAAAA_test_uid", "--unfollow", "--task-id", "f1"])
        self.assertTrue(a_follow.unfollow)
        self.assertFalse(a_follow.send)

        a_ledger_list = parser.parse_args(["ledger", "list", "--pending-only", "--limit", "5"])
        self.assertEqual(a_ledger_list.ledger_action, "list")
        self.assertTrue(a_ledger_list.pending_only)
        self.assertEqual(a_ledger_list.limit, 5)

        a_ledger_res = parser.parse_args([
            "ledger", "resolve", "t_fix_1", "--status", "CONFIRMED",
            "--aweme-id", "7000000000000000001", "--action-type", "chat_send", "--note", "checked",
        ])
        self.assertEqual(a_ledger_res.ledger_action, "resolve")
        self.assertEqual(a_ledger_res.task_id, "t_fix_1")
        self.assertEqual(a_ledger_res.status, "CONFIRMED")
        self.assertEqual(a_ledger_res.aweme_id, "7000000000000000001")
        self.assertEqual(a_ledger_res.action_type, "chat_send")
        self.assertEqual(a_ledger_res.note, "checked")

        # Verify every registered subcommand can format --help cleanly without crashing
        subparsers_actions = [a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict)]
        self.assertTrue(subparsers_actions)
        sub_map = subparsers_actions[0].choices
        for required_cmd in (
            "status", "ensure-chat", "check-inbox", "read-chat", "reply", "say",
            "chat-react", "chat-recall", "dm-user", "canary",
            "read", "comments", "comment", "like", "favorite", "comment-like",
            "feed", "profile", "search", "notifications", "follow", "engage", "fsm", "ledger",
        ):
            self.assertIn(required_cmd, sub_map)
            help_txt = sub_map[required_cmd].format_help()
            self.assertTrue(len(help_txt) > 10)

    def test_ctl_connect_get_page_tab_and_cmd_account_real_routing(self):
        """
        Regression for P0-A: exercise real ctl.get_page_tab(), ctl.connect(), and ctl.cmd_account(status)
        WITHOUT mocking ctl.connect or ctl.get_page_tab (only mock cdp_rt.list_page_tabs & cdp_rt.CDPClient).
        """
        from douyin_bot.runtime import cdp as cdp_rt

        fake_tab = {
            "id": "TID_CHAT_ROUTE",
            "url": "https://www.douyin.com/chat",
            "title": "抖音",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/TID_CHAT_ROUTE",
        }
        fake_cdp = _FakeCDP(
            call_responses={
                "Network.getCookies": {
                    "cookies": [
                        {"name": "sessionid", "value": "synthetic_session_val"},
                        {"name": "uid_tt", "value": "synthetic_uid_val"},
                    ]
                }
            }
        )
        fake_cdp.target_id = "TID_CHAT_ROUTE"
        fake_cdp.role = "chat"
        fake_cdp.tab_url = "https://www.douyin.com/chat"

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            _init_temp_state_db(db_path)
            list_calls = []

            def _fake_list_tabs(cdp_http=None):
                list_calls.append(cdp_http)
                return [fake_tab]

            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(cdp_rt, "list_page_tabs", side_effect=_fake_list_tabs), \
                 mock.patch.object(cdp_rt, "CDPClient", return_value=fake_cdp) as cdp_cls_mock:
                # 1) Direct real routing through ctl.get_page_tab
                tab = self.ctl.get_page_tab(role="chat", create_if_missing=False)
                self.assertEqual(tab["id"], "TID_CHAT_ROUTE")

                # 2) Direct real routing through ctl.connect
                cli = self.ctl.connect(role="chat", bring_to_front=False, create_if_missing=False)
                self.assertIs(cli, fake_cdp)
                self.assertTrue(cdp_cls_mock.called)

                # 3) Real routing through ctl.cmd_account(status) -> zero probe_error
                parser = self.ctl.build_parser()
                args = parser.parse_args(["account", "status"])
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    with self.assertRaises(SystemExit) as cm:
                        self.ctl.cmd_account(args)
                self.assertEqual(cm.exception.code, 0)
                out = json.loads(buf.getvalue())
                self.assertTrue(out["ok"])
                self.assertNotIn("probe_error", out)
                self.assertTrue(out["live_probe_ok"])
                self.assertTrue(bool(out["current_fingerprint_short"]))
                self.assertEqual(list_calls[0], self.ctl.CDP_HTTP)


class TestChatLedgerAndThreeModalityVerification(unittest.TestCase):
    """Phase 4 tests: 5-state ledger (--task-id / auto_<uuid>), 3-modality anti-optimistic verifier, exit codes 4/6/3."""

    @classmethod
    def setUpClass(cls):
        cls.ctl = _load_douyin_ctl_module()

    def _setup_live_env(self, td: Path, chat_name: str = "示例好友"):
        db_path = td / "state.db"
        env_path = td / "send.env"
        _init_temp_state_db(db_path)
        runtime_ledger.init_schema(db_path)
        env_path.write_text("DOUYIN_BOT_ALLOW_SEND=1\nSEESTARS_ALLOW_SEND=1\n", encoding="utf-8")
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("INSERT OR IGNORE INTO allowed_chats(chat_name, note) VALUES(?, 'test')", (chat_name,))
            con.commit()
        finally:
            con.close()
        return db_path, env_path

    def _make_text_cdp(
        self,
        *,
        after_composer_cleared=True,
        emit_im_200=True,
        after_tail=None,
        after_error_icons=0,
        after_self_count=2,
    ):
        sent_enter = [False]
        base_snap = {
            "ok": True,
            "total_boxes": 5,
            "baseline_self_count": 1,
            "baseline_error_icon_count": 0,
            "baseline_tail_msg_key": "7000000000000000700",
            "tail_msg": {"server_id": "7000000000000000700", "is_from_me": False, "kind": "text"},
        }
        post_tail = after_tail if after_tail is not None else {
            "server_id": "7000000000000000701",
            "is_from_me": True,
            "is_delivered": True,
            "flight_status": 4,
            "has_failed_icon": after_error_icons > 0,
            "kind": "text",
            "text": "你好",
        }
        after_snap = {
            "ok": True,
            "total_boxes": 6 if post_tail.get("is_from_me") else 5,
            "baseline_self_count": after_self_count,
            "baseline_error_icon_count": after_error_icons,
            "baseline_tail_msg_key": str(post_tail.get("server_id") or post_tail.get("client_id") or "7000000000000000700"),
            "tail_msg": post_tail,
        }

        def _js(target, args=None):
            if target == "chat_probe.js" and isinstance(args, dict) and args.get("action") == "snapshot_baseline":
                return after_snap if sent_enter[0] else base_snap
            if target == "composer.js":
                cleared = after_composer_cleared if sent_enter[0] else False
                return {
                    "ok": True,
                    "found": True,
                    "focused": True,
                    "engine": "slate",
                    "center": {"x": 500.0, "y": 670.0},
                    "rect": {"x": 320, "y": 650, "width": 800, "height": 40},
                    "clean_text": "" if cleared else "你好",
                    "composer_cleared": cleared,
                }
            return None

        cdp = _FakeCDP(eval_side_effects=[_js] * 40)
        orig_call = cdp.call

        def _call(method, params=None, **kwargs):
            if method == "Input.insertText" and after_tail is None:
                inserted = str((params or {}).get("text") or "")
                if inserted:
                    post_tail["text"] = inserted
            if method == "Input.dispatchKeyEvent" and (params or {}).get("key") == "Enter" and (params or {}).get("type") == "keyUp":
                sent_enter[0] = True
                if emit_im_200:
                    cdp.events.extend([
                        {"method": "Network.requestWillBeSent", "params": {"requestId": "im_tx_1", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/send"}}},
                        {"method": "Network.responseReceived", "params": {"requestId": "im_tx_1", "response": {"status": 200, "url": "https://imapi.douyin.com/v1/message/send"}}},
                        {"method": "Network.loadingFinished", "params": {"requestId": "im_tx_1"}},
                    ])
            return orig_call(method, params, **kwargs)

        cdp.call = _call
        return cdp

    def _run_ctl_reply(self, cli_args, *, db_path, env_path, cdp=None, toast_text=""):
        parser = self.ctl.build_parser()
        args = parser.parse_args(cli_args)
        buf = io.StringIO()
        fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "示例好友"}
        connect_mock = mock.MagicMock(return_value=(cdp, {"created": False}))
        fake_t = [100.0]

        def _tick():
            fake_t[0] += 1.5
            return fake_t[0]

        with mock.patch.object(self.ctl, "STATE_DB", db_path), \
             mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path), \
             mock.patch.object(self.ctl, "connect_chat_hydrated", connect_mock), \
             mock.patch.object(self.ctl, "check_page_health", return_value=fake_health), \
             mock.patch.object(self.ctl.douyin_chat, "ensure_conversation_open", return_value={"ok": True, "already_open": True}), \
             mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
             mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"), \
             mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=toast_text), \
             mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}), \
             mock.patch("douyin_bot.features.chat.actions.time.sleep", return_value=None), \
             mock.patch("douyin_bot.features.chat.actions.time.time", side_effect=_tick), \
             mock.patch("douyin_bot.features.chat.composer_ops.time.sleep", return_value=None), \
             mock.patch("douyin_bot.features.chat.composer_ops.time.time", side_effect=_tick), \
             mock.patch("sys.stdout", buf):
            with self.assertRaises(SystemExit) as cm:
                self.ctl.cmd_reply(args)
        return json.loads(buf.getvalue()), cm.exception.code, connect_mock

    def test_explicit_task_id_strict_idempotency_and_unknown_audit_block(self):
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._setup_live_env(Path(td))
            cdp1 = self._make_text_cdp()
            out1, code1, conn1 = self._run_ctl_reply(
                ["reply", "--chat", "示例好友", "--text", "你好", "--task-id", "t_chat_001", "--send"],
                db_path=db_path, env_path=env_path, cdp=cdp1,
            )
            self.assertEqual(code1, EXIT_OK)
            self.assertTrue(out1["ok"] and out1["verified"])
            self.assertEqual(out1["ledger_status"], "CONFIRMED")
            self.assertEqual(out1["task_id"], "t_chat_001")
            self.assertFalse(out1["task_id_is_auto"])
            self.assertEqual(conn1.call_count, 1)

            # Second call with same --task-id MUST skip cleanly without opening CDP!
            out2, code2, conn2 = self._run_ctl_reply(
                ["reply", "--chat", "示例好友", "--text", "你好", "--task-id", "t_chat_001", "--send"],
                db_path=db_path, env_path=env_path, cdp=None,
            )
            self.assertEqual(code2, EXIT_OK)
            self.assertTrue(out2["ok"] and out2["skipped"])
            self.assertEqual(out2["ledger_status"], "CONFIRMED")
            conn2.assert_not_called()

            # Pre-existing UNKNOWN_NEED_AUDIT row without --audit-retry MUST block with exit 6!
            runtime_ledger.claim("t_chat_ambig", "示例好友", "chat_send", db_path=db_path)
            runtime_ledger.mark("t_chat_ambig", "示例好友", "chat_send", runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT, detail="prior_timeout", db_path=db_path)
            out3, code3, conn3 = self._run_ctl_reply(
                ["reply", "--chat", "示例好友", "--text", "你好", "--task-id", "t_chat_ambig", "--send"],
                db_path=db_path, env_path=env_path, cdp=None,
            )
            self.assertEqual(code3, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out3["ok"])
            self.assertEqual(out3["ledger_status"], "UNKNOWN_NEED_AUDIT")
            conn3.assert_not_called()

    def test_omitted_task_id_generates_distinct_auto_uuid_audit_keys_no_minute_bucket(self):
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._setup_live_env(Path(td))
            out1, code1, _ = self._run_ctl_reply(
                ["say", "示例好友", "同一句话"],
                db_path=db_path, env_path=env_path, cdp=self._make_text_cdp(),
            )
            out2, code2, _ = self._run_ctl_reply(
                ["say", "示例好友", "同一句话"],
                db_path=db_path, env_path=env_path, cdp=self._make_text_cdp(),
            )
            self.assertEqual(code1, EXIT_OK)
            self.assertEqual(code2, EXIT_OK)
            self.assertTrue(out1["task_id_is_auto"] and out2["task_id_is_auto"])
            self.assertTrue(out1["task_id"].startswith("auto_"))
            self.assertTrue(out2["task_id"].startswith("auto_"))
            # Distinct single-run audit keys: repeated identical message MUST NOT collide on a minute_bucket!
            self.assertNotEqual(out1["task_id"], out2["task_id"])
            row1 = runtime_ledger.get_action(out1["task_id"], "示例好友", "chat_send", db_path=db_path)
            row2 = runtime_ledger.get_action(out2["task_id"], "示例好友", "chat_send", db_path=db_path)
            self.assertEqual(row1["status"], "CONFIRMED")
            self.assertEqual(row2["status"], "CONFIRMED")

    def test_text_modality_definite_rejection_red_exclamation_toast_and_rate_limit_exit_4(self):
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._setup_live_env(Path(td))
            # Case A: Red exclamation retry icon appears even though composer cleared -> FAILED_DEFINITE exit 4 (NEVER 3!)
            cdp_red = self._make_text_cdp(
                after_composer_cleared=True,
                emit_im_200=True,
                after_error_icons=1,
                after_tail={"client_id": "cid_fail", "is_from_me": True, "is_delivered": False, "has_failed_icon": True, "kind": "text", "text": "受限消息"},
            )
            out_a, code_a, _ = self._run_ctl_reply(
                ["say", "示例好友", "受限消息", "--task-id", "t_fail_red"],
                db_path=db_path, env_path=env_path, cdp=cdp_red,
            )
            self.assertEqual(code_a, EXIT_FAILED_DEFINITE)
            self.assertNotEqual(code_a, EXIT_CAPTCHA_OR_AUTH)
            self.assertEqual(out_a["ledger_status"], "FAILED_DEFINITE")

            # Case B: Definite reject Toast ("对方未关注你，回复前最多发送1条消息") -> FAILED_DEFINITE exit 4
            out_b, code_b, _ = self._run_ctl_reply(
                ["say", "示例好友", "第二条", "--task-id", "t_fail_toast"],
                db_path=db_path, env_path=env_path, cdp=self._make_text_cdp(),
                toast_text="对方未关注你，回复前最多发送1条消息",
            )
            self.assertEqual(code_b, EXIT_FAILED_DEFINITE)
            self.assertEqual(out_b["ledger_status"], "FAILED_DEFINITE")

            # Case C: Rate-limit Toast -> FAILED_DEFINITE exit 4 + rate_limited=True + cooldown recorded
            out_c, code_c, _ = self._run_ctl_reply(
                ["say", "示例好友", "太快了", "--task-id", "t_fail_rl"],
                db_path=db_path, env_path=env_path, cdp=self._make_text_cdp(),
                toast_text="发送消息过于频繁，请稍后再试",
            )
            self.assertEqual(code_c, EXIT_FAILED_DEFINITE)
            self.assertTrue(out_c["rate_limited"])
            self.assertIn("cooldown", out_c)

    def test_text_modality_ambiguous_timeout_unknown_need_audit_exit_6_never_3(self):
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._setup_live_env(Path(td))
            # Composer does NOT clear & no IM 200 XHR & no new self bubble -> UNKNOWN_NEED_AUDIT exit 6 (NEVER 3!)
            cdp_ambig = self._make_text_cdp(
                after_composer_cleared=False,
                emit_im_200=False,
                after_self_count=1,
                after_tail={"server_id": "7000000000000000700", "is_from_me": False, "kind": "text"},
            )
            out, code, _ = self._run_ctl_reply(
                ["say", "示例好友", "超时消息", "--task-id", "t_ambig_1"],
                db_path=db_path, env_path=env_path, cdp=cdp_ambig,
            )
            self.assertEqual(code, EXIT_UNKNOWN_AUDIT)
            self.assertNotEqual(code, EXIT_CAPTCHA_OR_AUTH)
            self.assertEqual(out["ledger_status"], "UNKNOWN_NEED_AUDIT")
            row = runtime_ledger.get_action("t_ambig_1", "示例好友", "chat_send", db_path=db_path)
            self.assertEqual(row["status"], "UNKNOWN_NEED_AUDIT")

    def test_text_modality_captcha_toast_pauses_fsm_exit_3(self):
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._setup_live_env(Path(td))
            out, code, _ = self._run_ctl_reply(
                ["say", "示例好友", "触发验证", "--task-id", "t_cap_1"],
                db_path=db_path, env_path=env_path, cdp=self._make_text_cdp(),
                toast_text="请完成安全验证后继续",
            )
            self.assertEqual(code, EXIT_CAPTCHA_OR_AUTH)
            self.assertFalse(out["ok"])
            with mock.patch.object(self.ctl, "STATE_DB", db_path):
                self.assertEqual(self.ctl.db_get("fsm_state"), "PAUSED_FOR_HUMAN")

    def test_image_modality_confirmed_exit_0_and_unverified_exit_6(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path, env_path = self._setup_live_env(td_path)
            img = td_path / "photo.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"I" * 32)

            # Confirmed image send -> exit 0
            confirmed_img_res = {
                "ok": True,
                "sent": True,
                "verified": True,
                "ledger_status": "CONFIRMED",
                "exit_code": EXIT_OK,
                "msg_id": "7000000000000000950",
                "arbitration": {
                    "ok": True,
                    "verified": True,
                    "ledger_status": "CONFIRMED",
                    "exit_code": EXIT_OK,
                    "reason": "image_xhr_200_and_new_self_image_bubble",
                    "msg_id": "7000000000000000950",
                },
            }
            with mock.patch("douyin_bot.features.chat.actions.send_chat_image", return_value=confirmed_img_res):
                out_ok, code_ok, _ = self._run_ctl_reply(
                    ["say", "示例好友", "--image", str(img), "--task-id", "t_img_ok"],
                    db_path=db_path, env_path=env_path, cdp=self._make_text_cdp(),
                )
            self.assertEqual(code_ok, EXIT_OK)
            self.assertEqual(out_ok["ledger_status"], "CONFIRMED")
            self.assertEqual(out_ok["modality"], "image")

            # Unverified image send -> UNKNOWN_NEED_AUDIT exit 6
            unverified_img_res = {
                "ok": False,
                "sent": True,
                "verified": False,
                "ledger_status": "UNKNOWN_NEED_AUDIT",
                "exit_code": EXIT_UNKNOWN_AUDIT,
                "reason": "image_delivery_unverified",
                "arbitration": {
                    "ok": False,
                    "verified": False,
                    "ledger_status": "UNKNOWN_NEED_AUDIT",
                    "exit_code": EXIT_UNKNOWN_AUDIT,
                    "reason": "image_delivery_unverified",
                    "detail": "im_http_200=True,new_self_bubble=False,tail_is_image=False",
                },
            }
            with mock.patch("douyin_bot.features.chat.actions.send_chat_image", return_value=unverified_img_res):
                out_unv, code_unv, _ = self._run_ctl_reply(
                    ["say", "示例好友", "--image", str(img), "--task-id", "t_img_unv"],
                    db_path=db_path, env_path=env_path, cdp=self._make_text_cdp(),
                )
            self.assertEqual(code_unv, EXIT_UNKNOWN_AUDIT)
            self.assertEqual(out_unv["ledger_status"], "UNKNOWN_NEED_AUDIT")

    def test_image_text_partial_delivery_marks_image_confirmed_text_unverified_exit_6(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path, env_path = self._setup_live_env(td_path)
            img = td_path / "card.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"M" * 32)

            confirmed_img_res = {
                "ok": True,
                "sent": True,
                "verified": True,
                "ledger_status": "CONFIRMED",
                "exit_code": EXIT_OK,
                "msg_id": "7000000000000000960",
                "arbitration": {
                    "ok": True,
                    "verified": True,
                    "ledger_status": "CONFIRMED",
                    "exit_code": EXIT_OK,
                    "reason": "image_xhr_200_and_new_self_image_bubble",
                    "msg_id": "7000000000000000960",
                },
            }
            # Image confirms, then text stage is unverified -> MUST mark UNKNOWN_NEED_AUDIT with image_confirmed_text_unverified & exit 6!
            cdp_text_unv = self._make_text_cdp(
                after_composer_cleared=False,
                emit_im_200=False,
                after_self_count=1,
                after_tail={"server_id": "7000000000000000700", "is_from_me": False, "kind": "text"},
            )
            with mock.patch("douyin_bot.features.chat.actions.send_chat_image", return_value=confirmed_img_res):
                out, code, _ = self._run_ctl_reply(
                    ["say", "示例好友", "附言文案", "--image", str(img), "--task-id", "t_img_txt_partial"],
                    db_path=db_path, env_path=env_path, cdp=cdp_text_unv,
                )
            self.assertEqual(code, EXIT_UNKNOWN_AUDIT)
            self.assertEqual(out["modality"], "image_text")
            self.assertEqual(out["ledger_status"], "UNKNOWN_NEED_AUDIT")
            self.assertIn("image_confirmed_text_unverified", out["detail"])
            row = runtime_ledger.get_action("t_img_txt_partial", "示例好友", "chat_send", db_path=db_path)
            self.assertEqual(row["status"], "UNKNOWN_NEED_AUDIT")
            self.assertIn("image_confirmed_text_unverified", row["detail"])

    def test_image_confirmed_with_post_send_captcha_preserves_confirmed_ledger_and_pauses_exit_3(self):
        """
        Issue #19 regression: when an image is ALREADY CONFIRMED and a post-send captcha Toast appears,
        the ledger row MUST remain STATUS_CONFIRMED (NEVER downgraded to retryable STATUS_FAILED_DEFINITE),
        while returning ok=False, EXIT_CAPTCHA_OR_AUTH (3), and entering PAUSED_FOR_HUMAN.
        """
        from douyin_bot.adapters.douyin.errors import classify_toast

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path, env_path = self._setup_live_env(td_path)
            img = td_path / "confirmed_cap.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"K" * 32)

            cap_toast_cls = classify_toast("请完成安全验证后继续", domain="chat")
            self.assertTrue(cap_toast_cls["pause_for_human"])

            confirmed_then_captcha_res = {
                "ok": False,
                "sent": True,
                "verified": False,
                "ledger_status": "CONFIRMED",
                "exit_code": EXIT_CAPTCHA_OR_AUTH,
                "msg_id": "7000000000000000977",
                "toast_text": "请完成安全验证后继续",
                "arbitration": {
                    "ok": False,
                    "verified": False,
                    "ledger_status": "CONFIRMED",
                    "exit_code": EXIT_CAPTCHA_OR_AUTH,
                    "reason": "image_confirmed_but_post_captcha",
                    "detail": "image_confirmed_but_post_captcha",
                    "msg_id": "7000000000000000977",
                    "toast": cap_toast_cls,
                },
            }
            with mock.patch("douyin_bot.features.chat.actions.send_chat_image", return_value=confirmed_then_captcha_res):
                out, code, _ = self._run_ctl_reply(
                    ["say", "示例好友", "--image", str(img), "--task-id", "t_img_confirmed_cap"],
                    db_path=db_path, env_path=env_path, cdp=self._make_text_cdp(),
                )

            self.assertEqual(code, EXIT_CAPTCHA_OR_AUTH)
            self.assertFalse(out["ok"])
            self.assertFalse(out["verified"])
            self.assertEqual(out["ledger_status"], "CONFIRMED")
            self.assertEqual(out["fsm_state"], "PAUSED_FOR_HUMAN")
            row = runtime_ledger.get_action("t_img_confirmed_cap", "示例好友", "chat_send", db_path=db_path)
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], runtime_ledger.STATUS_CONFIRMED)
            self.assertNotEqual(row["status"], runtime_ledger.STATUS_FAILED_DEFINITE)
            self.assertEqual(row["cid"], "7000000000000000977")
            with mock.patch.object(self.ctl, "STATE_DB", db_path):
                self.assertEqual(self.ctl.db_get("fsm_state"), "PAUSED_FOR_HUMAN")
                # After human resolves captcha (IDLE), retrying the SAME task_id MUST skip without re-sending image!
                self.ctl.db_set("fsm_state", "IDLE")

            with mock.patch("douyin_bot.features.chat.actions.send_chat_image", side_effect=AssertionError("must not resend confirmed image")):
                out_retry, code_retry, conn_retry = self._run_ctl_reply(
                    ["say", "示例好友", "--image", str(img), "--task-id", "t_img_confirmed_cap"],
                    db_path=db_path, env_path=env_path, cdp=None,
                )
            self.assertEqual(code_retry, EXIT_OK)
            self.assertTrue(out_retry["ok"] and out_retry["skipped"])
            self.assertEqual(out_retry["ledger_status"], "CONFIRMED")
            conn_retry.assert_not_called()

    def test_chat_send_reads_is_rate_limited_key_in_image_and_text_phases(self):
        """
        Issue #19 regression: verify `toast_cls.get("is_rate_limited")` (not typo `is_rate_limit`)
        triggers `rate_limited=True` and records cooldown in BOTH image_done and text phases
        even when raw toast string fallback does not match RATE_LIMIT_MSG_RE.
        """
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path, env_path = self._setup_live_env(td_path)
            img = td_path / "rl.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"R" * 32)

            # 1) Image phase: toast_cls carries is_rate_limited=True while raw toast_text is empty
            img_rl_res = {
                "ok": False,
                "sent": True,
                "verified": False,
                "ledger_status": "FAILED_DEFINITE",
                "exit_code": EXIT_FAILED_DEFINITE,
                "toast_text": "",
                "reason": "reject_toast:rate_limited",
                "arbitration": {
                    "ok": False,
                    "verified": False,
                    "ledger_status": "FAILED_DEFINITE",
                    "exit_code": EXIT_FAILED_DEFINITE,
                    "reason": "reject_toast:rate_limited",
                    "detail": "rate_limited_from_toast_cls",
                    "toast": {
                        "toast_text": "",
                        "polarity": "negative",
                        "category": "rate_limited",
                        "pause_for_human": False,
                        "is_rate_limited": True,
                        "is_definite_failure": True,
                    },
                },
            }
            with mock.patch("douyin_bot.features.chat.actions.send_chat_image", return_value=img_rl_res):
                out_img, code_img, _ = self._run_ctl_reply(
                    ["say", "示例好友", "--image", str(img), "--task-id", "t_img_rl_key"],
                    db_path=db_path, env_path=env_path, cdp=self._make_text_cdp(),
                )
            self.assertEqual(code_img, EXIT_FAILED_DEFINITE)
            self.assertTrue(out_img["rate_limited"])
            self.assertIn("cooldown", out_img)

            # 2) Text phase: arbitrate_chat_send returns toast_cls with is_rate_limited=True while toast_text=""
            fake_text_arb = {
                "ok": False,
                "verified": False,
                "ledger_status": "FAILED_DEFINITE",
                "exit_code": EXIT_FAILED_DEFINITE,
                "reason": "reject_toast:rate_limited",
                "detail": "rate_limited_from_toast_cls",
                "toast": {
                    "toast_text": "",
                    "polarity": "negative",
                    "category": "rate_limited",
                    "pause_for_human": False,
                    "is_rate_limited": True,
                    "is_definite_failure": True,
                },
            }
            with mock.patch("douyin_bot.adapters.douyin.evidence.arbitrate_chat_send", return_value=fake_text_arb):
                out_txt, code_txt, _ = self._run_ctl_reply(
                    ["say", "示例好友", "测试限流键名", "--task-id", "t_txt_rl_key"],
                    db_path=db_path, env_path=env_path, cdp=self._make_text_cdp(),
                    toast_text="",
                )
            self.assertEqual(code_txt, EXIT_FAILED_DEFINITE)
            self.assertTrue(out_txt["rate_limited"])
            self.assertIn("cooldown", out_txt)


class TestIssue15ImSendXhrArbiterRegression(unittest.TestCase):
    """End-to-end offline regressions linking CDPNetworkTap -> _extract_im_xhrs_from_tap -> arbitrate_chat_send."""

    @staticmethod
    def _make_tap_cdp(bodies=None):
        import collections

        class _TapCDP:
            def __init__(self):
                self.events = collections.deque(maxlen=2000)
                self.bodies = dict(bodies or {})
                self.body_calls = []

            def drain_events(self):
                batch = list(self.events)
                self.events.clear()
                return batch

            def call(self, method, params=None, timeout=15.0):
                if method == "Network.getResponseBody":
                    rid = (params or {}).get("requestId")
                    self.body_calls.append(rid)
                    if rid not in self.bodies:
                        raise RuntimeError("No resource with given identifier found")
                    return self.bodies[rid]
                return {}

        return _TapCDP()

    def test_e2e_response_200_then_loading_failed_never_confirms_exit_6(self):
        from douyin_bot.adapters.douyin import endpoints, evidence
        from douyin_bot.features.chat.composer_ops import _extract_im_xhrs_from_tap
        from douyin_bot.runtime.network import CDPNetworkTap

        cdp = self._make_tap_cdp()
        tap = CDPNetworkTap(routes={"im_send": endpoints.IM_SEND_RE}, submit_routes=("im_send",), immediate_fetch=True)
        cdp.events.extend([
            {"method": "Network.requestWillBeSent", "params": {"requestId": "im_fail_1", "type": "Fetch", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/send"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "im_fail_1", "type": "Fetch", "response": {"status": 200, "url": "https://imapi.douyin.com/v1/message/send", "headers": {"content-type": "application/x-protobuf"}}}},
            {"method": "Network.loadingFailed", "params": {"requestId": "im_fail_1", "errorText": "net::ERR_CONNECTION_RESET", "canceled": False}},
        ])
        tap.drain(cdp)

        self.assertNotIn("im_fail_1", tap.pending)
        self.assertIn("im_fail_1", tap.failed_rids)
        summary, arb_xhrs = _extract_im_xhrs_from_tap(tap)
        self.assertEqual(summary, [])
        self.assertFalse(any(x.get("http_ok") for x in arb_xhrs))

        baseline = {"baseline_tail_msg_key": "7000000000000000501", "baseline_self_count": 1, "baseline_error_icon_count": 0}
        optimistic_after = {
            "baseline_tail_msg_key": "cid_local_drop",
            "baseline_self_count": 2,
            "baseline_error_icon_count": 0,
            "tail_msg": {"client_id": "cid_local_drop", "is_from_me": True, "is_sending": False, "is_delivered": False, "kind": "text", "text": "网络断开测试"},
        }
        verdict = evidence.arbitrate_chat_send(
            "text",
            baseline,
            optimistic_after,
            composer_cleared=True,
            send_xhrs=arb_xhrs,
            expected_text="网络断开测试",
        )
        self.assertFalse(verdict["verified"])
        self.assertEqual(verdict["ledger_status"], "UNKNOWN_NEED_AUDIT")
        self.assertEqual(verdict["exit_code"], EXIT_UNKNOWN_AUDIT)

    def test_e2e_inflight_200_waits_then_json_reject_yields_failed_definite_exit_4(self):
        from douyin_bot.adapters.douyin import endpoints, evidence
        from douyin_bot.features.chat.composer_ops import _extract_im_xhrs_from_tap
        from douyin_bot.runtime.network import CDPNetworkTap

        reject_body = json.dumps({"status_code": 3002001, "status_msg": "对方未关注你"})
        cdp = self._make_tap_cdp(bodies={"im_slow_1": {"body": reject_body, "base64Encoded": False}})
        tap = CDPNetworkTap(routes={"im_send": endpoints.IM_SEND_RE}, submit_routes=("im_send",), immediate_fetch=True)

        # Poll 1: responseReceived(200) arrived, loadingFinished has NOT arrived yet!
        cdp.events.extend([
            {"method": "Network.requestWillBeSent", "params": {"requestId": "im_slow_1", "type": "Fetch", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/send"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "im_slow_1", "type": "Fetch", "response": {"status": 200, "url": "https://imapi.douyin.com/v1/message/send", "headers": {"content-type": "application/json"}}}},
        ])
        tap.drain(cdp)
        summary1, arb_xhrs1 = _extract_im_xhrs_from_tap(tap)
        self.assertEqual(summary1, [])
        self.assertFalse(any(x.get("http_ok") for x in arb_xhrs1))

        baseline = {"baseline_tail_msg_key": "7000000000000000501", "baseline_self_count": 1, "baseline_error_icon_count": 0}
        optimistic_after = {
            "baseline_tail_msg_key": "cid_local_2",
            "baseline_self_count": 2,
            "baseline_error_icon_count": 0,
            "tail_msg": {"client_id": "cid_local_2", "is_from_me": True, "is_sending": False, "is_delivered": False, "kind": "text", "text": "受限测试"},
        }
        v1 = evidence.arbitrate_chat_send(
            "text",
            baseline,
            optimistic_after,
            composer_cleared=True,
            send_xhrs=arb_xhrs1,
            expected_text="受限测试",
        )
        self.assertEqual(v1["ledger_status"], "UNKNOWN_NEED_AUDIT")
        self.assertEqual(v1["exit_code"], EXIT_UNKNOWN_AUDIT)

        # Poll 2: loadingFinished arrives with JSON status_code != 0 -> FAILED_DEFINITE (exit 4)!
        cdp.events.append({"method": "Network.loadingFinished", "params": {"requestId": "im_slow_1", "encodedDataLength": len(reject_body)}})
        tap.drain(cdp)
        _, arb_xhrs2 = _extract_im_xhrs_from_tap(tap)
        self.assertTrue(any(x.get("rejected") for x in arb_xhrs2))
        self.assertFalse(any(x.get("http_ok") for x in arb_xhrs2))
        v2 = evidence.arbitrate_chat_send(
            "text",
            baseline,
            optimistic_after,
            composer_cleared=True,
            send_xhrs=arb_xhrs2,
            expected_text="受限测试",
        )
        self.assertFalse(v2["verified"])
        self.assertEqual(v2["ledger_status"], "FAILED_DEFINITE")
        self.assertEqual(v2["exit_code"], EXIT_FAILED_DEFINITE)

    def test_e2e_finished_binary_protobuf_200_with_sending_and_text_checks(self):
        import base64
        from douyin_bot.adapters.douyin import endpoints, evidence
        from douyin_bot.features.chat.composer_ops import _extract_im_xhrs_from_tap
        from douyin_bot.runtime.network import CDPNetworkTap

        proto_bytes = b"\x08\x01\x12\x04\xff\xfe\x00\x80"
        cdp = self._make_tap_cdp(bodies={
            "im_pb_1": {"body": base64.b64encode(proto_bytes).decode("ascii"), "base64Encoded": True},
        })
        tap = CDPNetworkTap(routes={"im_send": endpoints.IM_SEND_RE}, submit_routes=("im_send",), immediate_fetch=True)
        cdp.events.extend([
            {"method": "Network.requestWillBeSent", "params": {"requestId": "im_pb_1", "type": "Fetch", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/send"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "im_pb_1", "type": "Fetch", "response": {"status": 200, "url": "https://imapi.douyin.com/v1/message/send", "headers": {"Content-Type": "application/x-protobuf"}}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "im_pb_1", "encodedDataLength": len(proto_bytes)}},
        ])
        tap.drain(cdp)
        summary, arb_xhrs = _extract_im_xhrs_from_tap(tap)
        self.assertEqual(len(summary), 1)
        self.assertTrue(arb_xhrs[0]["http_ok"])
        self.assertTrue(arb_xhrs[0]["is_binary"])
        self.assertTrue(arb_xhrs[0]["completed"])

        baseline = {"baseline_tail_msg_key": "7000000000000000501", "baseline_self_count": 1, "baseline_error_icon_count": 0}
        # Still is_sending=True -> MUST NOT prematurely confirm
        sending_after = {
            "baseline_tail_msg_key": "cid_pb_1",
            "baseline_self_count": 2,
            "baseline_error_icon_count": 0,
            "tail_msg": {"client_id": "cid_pb_1", "is_from_me": True, "is_sending": True, "is_delivered": False, "kind": "text", "text": "二进制成功测试"},
        }
        v_sending = evidence.arbitrate_chat_send(
            "text", baseline, sending_after,
            composer_cleared=True, send_xhrs=arb_xhrs, expected_text="二进制成功测试",
        )
        self.assertEqual(v_sending["ledger_status"], "UNKNOWN_NEED_AUDIT")
        self.assertEqual(v_sending["exit_code"], EXIT_UNKNOWN_AUDIT)

        # Text mismatch -> MUST NOT confirm
        wrong_text_after = {
            "baseline_tail_msg_key": "cid_pb_1",
            "baseline_self_count": 2,
            "baseline_error_icon_count": 0,
            "tail_msg": {"client_id": "cid_pb_1", "is_from_me": True, "is_sending": False, "is_delivered": False, "kind": "text", "text": "另一条不相关文本"},
        }
        v_mismatch = evidence.arbitrate_chat_send(
            "text", baseline, wrong_text_after,
            composer_cleared=True, send_xhrs=arb_xhrs, expected_text="二进制成功测试",
        )
        self.assertEqual(v_mismatch["ledger_status"], "UNKNOWN_NEED_AUDIT")
        self.assertEqual(v_mismatch["exit_code"], EXIT_UNKNOWN_AUDIT)

        # Non-sending own bubble with matching text + finished binary 200 -> CONFIRMED (exit 0)
        ok_after = {
            "baseline_tail_msg_key": "cid_pb_1",
            "baseline_self_count": 2,
            "baseline_error_icon_count": 0,
            "tail_msg": {"client_id": "cid_pb_1", "is_from_me": True, "is_sending": False, "is_delivered": False, "kind": "text", "text": "二进制成功测试"},
        }
        v_ok = evidence.arbitrate_chat_send(
            "text", baseline, ok_after,
            composer_cleared=True, send_xhrs=arb_xhrs, expected_text="二进制成功测试",
        )
        self.assertTrue(v_ok["verified"])
        self.assertEqual(v_ok["ledger_status"], "CONFIRMED")
        self.assertEqual(v_ok["exit_code"], EXIT_OK)

    def test_e2e_image_mode_upload_200_alone_never_confirms_until_im_send_finishes(self):
        from douyin_bot.adapters.douyin import endpoints, evidence
        from douyin_bot.features.chat.composer_ops import _extract_im_xhrs_from_tap
        from douyin_bot.runtime.network import CDPNetworkTap

        cdp = self._make_tap_cdp(bodies={
            "up_1": {"body": json.dumps({"status_code": 0}), "base64Encoded": False},
            "send_1": {"body": "", "base64Encoded": False},
        })
        tap = CDPNetworkTap(
            routes={"im_send": endpoints.IM_SEND_RE, "im_upload": endpoints.IM_IMAGE_UPLOAD_RE},
            submit_routes=("im_send", "im_upload"),
            immediate_fetch=True,
        )
        baseline = {"baseline_tail_msg_key": "7000000000000000501", "baseline_self_count": 1, "baseline_error_icon_count": 0}
        after_img = {
            "baseline_tail_msg_key": "7000000000000000520",
            "baseline_self_count": 2,
            "baseline_error_icon_count": 0,
            "tail_msg": {"server_id": "7000000000000000520", "is_from_me": True, "is_sending": False, "kind": "image", "msg_type": 27},
        }

        # Step 1: ONLY im_upload returns 200 + loadingFinished (im_send has not completed yet)
        cdp.events.extend([
            {"method": "Network.requestWillBeSent", "params": {"requestId": "up_1", "type": "Fetch", "request": {"method": "POST", "url": "https://imagex.bytedanceapi.com/upload/v1/image"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "up_1", "type": "Fetch", "response": {"status": 200, "url": "https://imagex.bytedanceapi.com/upload/v1/image", "headers": {"content-type": "application/json"}}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "up_1", "encodedDataLength": 18}},
        ])
        tap.drain(cdp)
        _, arb_xhrs_up = _extract_im_xhrs_from_tap(tap)
        self.assertEqual(len(arb_xhrs_up), 1)
        self.assertEqual(arb_xhrs_up[0]["route"], "im_upload")
        v_up_only = evidence.arbitrate_chat_send("image", baseline, after_img, send_xhrs=arb_xhrs_up)
        self.assertFalse(v_up_only["verified"])
        self.assertEqual(v_up_only["ledger_status"], "UNKNOWN_NEED_AUDIT")
        self.assertEqual(v_up_only["exit_code"], EXIT_UNKNOWN_AUDIT)

        # Step 2: im_send completes with 200 + loadingFinished -> CONFIRMED (exit 0)
        cdp.events.extend([
            {"method": "Network.requestWillBeSent", "params": {"requestId": "send_1", "type": "Fetch", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/send"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "send_1", "type": "Fetch", "response": {"status": 200, "url": "https://imapi.douyin.com/v1/message/send", "headers": {"content-type": "application/x-protobuf"}}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "send_1", "encodedDataLength": 32}},
        ])
        tap.drain(cdp)
        _, arb_xhrs_both = _extract_im_xhrs_from_tap(tap)
        v_both = evidence.arbitrate_chat_send("image", baseline, after_img, send_xhrs=arb_xhrs_both)
        self.assertTrue(v_both["verified"])
        self.assertEqual(v_both["ledger_status"], "CONFIRMED")
        self.assertEqual(v_both["exit_code"], EXIT_OK)

    def test_extract_im_xhrs_handles_non_immediate_finished_pending_and_failed_record_defense(self):
        from douyin_bot.adapters.douyin import endpoints, evidence
        from douyin_bot.features.chat.composer_ops import _extract_im_xhrs_from_tap
        from douyin_bot.runtime.network import CDPNetworkTap

        # 1. immediate_fetch=False: pending item only yields binary 200 AFTER loadingFinished arrives
        cdp = self._make_tap_cdp()
        tap = CDPNetworkTap(routes={"im_send": endpoints.IM_SEND_RE}, submit_routes=("im_send",), immediate_fetch=False)
        cdp.events.extend([
            {"method": "Network.requestWillBeSent", "params": {"requestId": "im_lazy_1", "type": "Fetch", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/send"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "im_lazy_1", "type": "Fetch", "response": {"status": 200, "url": "https://imapi.douyin.com/v1/message/send"}}},
        ])
        tap.drain(cdp)
        self.assertEqual(_extract_im_xhrs_from_tap(tap), ([], []))

        cdp.events.append({"method": "Network.loadingFinished", "params": {"requestId": "im_lazy_1"}})
        tap.drain(cdp)
        summary, arb_xhrs = _extract_im_xhrs_from_tap(tap)
        self.assertEqual(len(summary), 1)
        self.assertTrue(arb_xhrs[0]["http_ok"] and arb_xhrs[0]["completed"] and not arb_xhrs[0]["failed"])

        # 2. Defense-in-depth: an unfinished record in tap.records that later fails MUST never yield http_ok=True
        tap2 = CDPNetworkTap(routes={"im_send": endpoints.IM_SEND_RE}, submit_routes=("im_send",), immediate_fetch=True)
        tap2.records["im_send"].append({
            "route": "im_send",
            "request_id": "im_pre_1",
            "url": "https://imapi.douyin.com/v1/message/send",
            "http_status": 200,
            "is_binary": True,
            "payload": None,
            "parse_ok": False,
            "finished": False,
        })
        _, arb_inflight = _extract_im_xhrs_from_tap(tap2)
        self.assertEqual(len(arb_inflight), 1)
        self.assertFalse(arb_inflight[0]["http_ok"])
        self.assertTrue(arb_inflight[0]["in_flight"])

        tap2.failed_rids.add("im_pre_1")
        _, arb_failed = _extract_im_xhrs_from_tap(tap2)
        self.assertEqual(len(arb_failed), 1)
        self.assertFalse(arb_failed[0]["http_ok"])
        self.assertTrue(arb_failed[0]["failed"])
        self.assertFalse(arb_failed[0]["rejected"])

        baseline = {"baseline_tail_msg_key": "7000000000000000501", "baseline_self_count": 1, "baseline_error_icon_count": 0}
        after = {
            "baseline_tail_msg_key": "cid_def_1",
            "baseline_self_count": 2,
            "baseline_error_icon_count": 0,
            "tail_msg": {"client_id": "cid_def_1", "is_from_me": True, "is_sending": False, "is_delivered": False, "kind": "text", "text": "兜底测试"},
        }
        v_fail = evidence.arbitrate_chat_send("text", baseline, after, composer_cleared=True, send_xhrs=arb_failed, expected_text="兜底测试")
        self.assertEqual(v_fail["ledger_status"], "UNKNOWN_NEED_AUDIT")
        self.assertEqual(v_fail["exit_code"], EXIT_UNKNOWN_AUDIT)


class TestChatSwitchIdentityAndAntiMismatch(unittest.TestCase):
    """Issue #14 regressions: strict conversation identity matching, anti-preview-text misclick, and fail-closed switch verify."""

    def test_node_chat_probe_find_visible_conversation_anti_preview_and_disambiguation(self):
        """
        Execute real `douyin_bot/js/chat_probe.js` in Node VM verifying:
          1) Preview descendant text matching `target` is NEVER matched or clicked (both 1-on-1 DM with empty coreInfo.name & group chat).
          2) 3-level Object.create Fiber prototype chain is read strictly via named properties (trapping accidental Object.keys).
          3) Duplicate same-name visible conversations return explicit `{ambiguous: true, count: 2, conversation_ids: [...]}` without `conversation_id`,
             and select the exact card when `conversation_id` is passed.
          4) Search-popover fallback (when `[data-e2e="conversation-item"]` is hidden 0x0) also ignores preview snippets.
        """
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")

        chat_probe_path = str(JS_DIR / "chat_probe.js")
        harness = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(chat_probe_path)}, 'utf8');

function makeProtoConv(cfg) {{
  // 3-layer Object.create prototype chain; trap Object.keys via Proxy to catch redline violations!
  const l1 = {{
    get id() {{ return cfg.id; }},
    get type() {{ return cfg.type; }},
    get bizType() {{ return cfg.type; }},
    get coreInfo() {{ return cfg.coreInfo; }}
  }};
  const l2 = Object.create(l1);
  const l3 = Object.create(l2);
  return new Proxy(l3, {{
    ownKeys() {{
      throw new Error('REDLINE_VIOLATION_OBJECT_KEYS_ON_FIBER_CONV');
    }}
  }});
}}

function mk(cfg) {{
  const attrs = cfg.attrs || {{}};
  const el = {{
    tagName: (cfg.tag || 'DIV').toUpperCase(),
    className: cfg.className || '',
    innerText: cfg.text || '',
    textContent: cfg.text || '',
    children: [],
    parentElement: null,
    style: cfg.style || {{ display: 'block', visibility: 'visible', opacity: '1' }},
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    getBoundingClientRect: () => cfg.rect || {{ left: 0, top: 60, width: 300, height: 64, right: 300, bottom: 124 }},
    querySelector: (s) => (cfg.qs && cfg.qs[s]) || null,
    querySelectorAll: (s) => (cfg.qsa && cfg.qsa[s]) || [],
    closest: (s) => (cfg.closest && cfg.closest[s]) || null
  }};
  for (const ch of (cfg.children || [])) {{
    ch.parentElement = el;
    el.children.push(ch);
  }}
  if (cfg.fiber) el.__reactFiber$i14 = cfg.fiber;
  return el;
}}

// Card 0: Unrelated 1-on-1 DM whose latest message preview literally equals "TargetPeer" and "OnlyInPreview"
const previewLeaf = mk({{
  text: 'TargetPeer',
  rect: {{ left: 60, top: 96, width: 120, height: 18, right: 180, bottom: 114 }}
}});
const convPreviewTrap = mk({{
  attrs: {{ 'data-e2e': 'conversation-item' }},
  className: 'conversationConversationItemwrapper',
  text: 'PreviewCollisionPeer\\n13:50\\nTargetPeer',
  rect: {{ left: 0, top: 60, width: 300, height: 64, right: 300, bottom: 124 }},
  qsa: {{ 'div,span,p': [previewLeaf] }},
  fiber: {{ memoizedProps: {{ conversation: makeProtoConv({{ id: '0:1:70001:70099', type: 1, coreInfo: {{ name: '' }} }}) }}, return: null }}
}});
previewLeaf.closest = (s) => s.includes('conversation-item') ? convPreviewTrap : null;

// Card 1: Real 1-on-1 DM TargetPeer (type=1 -> coreInfo.name is EMPTY on live Douyin!)
const convTargetDm = mk({{
  attrs: {{ 'data-e2e': 'conversation-item' }},
  className: 'conversationConversationItemwrapper',
  text: 'TargetPeer\\n14:00\\nOnlyInPreview',
  rect: {{ left: 0, top: 130, width: 300, height: 64, right: 300, bottom: 194 }},
  fiber: {{ memoizedProps: {{ conversation: makeProtoConv({{ id: '0:1:70001:70002', type: 1, coreInfo: {{ name: '' }} }}) }}, return: null }}
}});

// Card 2: Group chat (type=2 -> coreInfo.name populated, 19-digit synthetic ID)
const convGroup = mk({{
  attrs: {{ 'data-e2e': 'conversation-item' }},
  className: 'conversationConversationItemwrapper',
  text: 'SampleGroupChat\\n昨天 21:00\\n群消息摘要',
  rect: {{ left: 0, top: 200, width: 300, height: 64, right: 300, bottom: 264 }},
  fiber: {{ memoizedProps: {{ conversation: makeProtoConv({{ id: '7000000000000000123', type: 2, coreInfo: {{ name: 'SampleGroupChat' }} }}) }}, return: null }}
}});

// Cards 3 & 4: Duplicate same-name visible conversations
const convDup1 = mk({{
  attrs: {{ 'data-e2e': 'conversation-item' }},
  className: 'conversationConversationItemwrapper',
  text: 'DupPeer\\n12:00\\n第一条消息',
  rect: {{ left: 0, top: 270, width: 300, height: 64, right: 300, bottom: 334 }},
  fiber: {{ memoizedProps: {{ conversation: makeProtoConv({{ id: '0:1:70001:70101', type: 1, coreInfo: {{ name: '' }} }}) }}, return: null }}
}});
const convDup2 = mk({{
  attrs: {{ 'data-e2e': 'conversation-item' }},
  className: 'conversationConversationItemwrapper',
  text: 'DupPeer\\n11:00\\n第二条消息',
  rect: {{ left: 0, top: 340, width: 300, height: 64, right: 300, bottom: 404 }},
  fiber: {{ memoizedProps: {{ conversation: makeProtoConv({{ id: '0:1:70001:70102', type: 1, coreInfo: {{ name: '' }} }}) }}, return: null }}
}});

const sandbox = {{
  window: {{ innerWidth: 1280, innerHeight: 720, location: {{ pathname: '/chat' }}, getComputedStyle: (el) => el.style || {{}} }},
  document: {{
    title: '抖音',
    body: {{}},
    querySelector: () => null,
    querySelectorAll(s) {{
      if (s === '[data-e2e="conversation-item"]') return [convPreviewTrap, convTargetDm, convGroup, convDup1, convDup2];
      if (s === 'div,span,p,li') return [previewLeaf];
      return [];
    }}
  }}
}};

const fn = vm.runInNewContext(src, sandbox);

const hitTarget = fn({{ action: 'find_visible_conversation', target: 'TargetPeer' }});
const hitPreviewOnly = fn({{ action: 'find_visible_conversation', target: 'OnlyInPreview' }});
const hitGroup = fn({{ action: 'find_visible_conversation', target: 'SampleGroupChat' }});
const dupNoId = fn({{ action: 'find_visible_conversation', target: 'DupPeer' }});
const dupWithId = fn({{ action: 'find_visible_conversation', target: 'DupPeer', conversation_id: '0:1:70001:70102' }});
const dupMissingId = fn({{ action: 'find_visible_conversation', target: 'DupPeer', conversation_id: '0:1:70001:70999' }});

// Search popover fallback (when conversation-item list is hidden 0x0):
// Row A has title OtherPeer and preview SearchTarget; Row B has title SearchTarget and snippet 最近联系
const searchPreviewEl = mk({{
  className: 'searchResultDesc',
  text: 'SearchTarget',
  rect: {{ left: 60, top: 150, width: 160, height: 18, right: 220, bottom: 168 }}
}});
const searchPlainPreviewEl = mk({{
  className: 'plainNode',
  text: 'SearchTarget',
  rect: {{ left: 60, top: 150, width: 160, height: 18, right: 220, bottom: 168 }}
}});
const searchRowWrong = mk({{
  className: 'searchResultItem',
  text: 'OtherPeer\\nSearchTarget',
  rect: {{ left: 10, top: 120, width: 280, height: 56, right: 290, bottom: 176 }},
  children: [searchPreviewEl, searchPlainPreviewEl]
}});
const searchTitleEl = mk({{
  className: 'searchResultName',
  text: 'SearchTarget',
  rect: {{ left: 60, top: 196, width: 160, height: 20, right: 220, bottom: 216 }}
}});
const searchRowRight = mk({{
  className: 'searchResultItem',
  text: 'SearchTarget\\n最近联系过',
  rect: {{ left: 10, top: 186, width: 280, height: 56, right: 290, bottom: 242 }},
  children: [searchTitleEl]
}});
const hiddenConv = mk({{
  attrs: {{ 'data-e2e': 'conversation-item' }},
  text: 'SearchTarget',
  rect: {{ left: 0, top: 0, width: 0, height: 0, right: 0, bottom: 0 }}
}});
const searchSandbox = {{
  window: {{ innerWidth: 1280, innerHeight: 720, location: {{ pathname: '/chat' }}, getComputedStyle: (el) => el.style || {{}} }},
  document: {{
    title: '抖音',
    body: {{}},
    querySelector: () => null,
    querySelectorAll(s) {{
      if (s === '[data-e2e="conversation-item"]') return [hiddenConv];
      if (s === 'div,span,p,li') return [searchPreviewEl, searchPlainPreviewEl, searchTitleEl];
      return [];
    }}
  }}
}};
const searchFn = vm.runInNewContext(src, searchSandbox);
const searchHit = searchFn({{ action: 'find_visible_conversation', target: 'SearchTarget' }});

console.log(JSON.stringify({{ hitTarget, hitPreviewOnly, hitGroup, dupNoId, dupWithId, dupMissingId, searchHit }}));
"""
        proc = subprocess.run([NODE_BIN, "-e", harness], capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(proc.returncode, 0, f"Node find_visible_conversation harness failed:\n{proc.stderr}")
        res = json.loads(proc.stdout.strip())

        # TargetPeer MUST match Card 1 (y=162), NEVER Card 0 (y=92) whose preview text is "TargetPeer"!
        self.assertTrue(res["hitTarget"]["found"])
        self.assertEqual(res["hitTarget"]["conversation_id"], "0:1:70001:70002")
        self.assertEqual(res["hitTarget"]["y"], 162.0)

        # Preview-only string MUST NOT match at all (no fallback leak either!)
        self.assertFalse(res["hitPreviewOnly"]["found"])
        self.assertFalse(res["hitPreviewOnly"]["ambiguous"])

        # Group chat matches via coreInfo.name & exposes 19-digit synthetic ID
        self.assertTrue(res["hitGroup"]["found"])
        self.assertEqual(res["hitGroup"]["conversation_id"], "7000000000000000123")
        self.assertTrue(res["hitGroup"]["is_group"])

        # Duplicate name without conversation_id -> explicit ambiguity (never clicks first!)
        self.assertFalse(res["dupNoId"]["found"])
        self.assertTrue(res["dupNoId"]["ambiguous"])
        self.assertEqual(res["dupNoId"]["count"], 2)
        self.assertEqual(res["dupNoId"]["conversation_ids"], ["0:1:70001:70101", "0:1:70001:70102"])

        # Duplicate name WITH conversation_id -> picks exact 2nd card (y=372)
        self.assertTrue(res["dupWithId"]["found"])
        self.assertEqual(res["dupWithId"]["matched_by"], "conversation_id")
        self.assertEqual(res["dupWithId"]["conversation_id"], "0:1:70001:70102")
        self.assertEqual(res["dupWithId"]["y"], 372.0)

        # Missing conversation_id does NOT guess by name
        self.assertFalse(res["dupMissingId"]["found"])
        self.assertFalse(res["dupMissingId"]["ambiguous"])

        # Search popover fallback ignores preview row (y=148) and picks real title row (y=214)
        self.assertTrue(res["searchHit"]["found"])
        self.assertEqual(res["searchHit"]["matched_by"], "search_fallback")
        self.assertEqual(res["searchHit"]["y"], 214.0)

    def test_node_chat_probe_open_chat_graded_identity_and_transition_conflict(self):
        """
        Execute real `douyin_bot/js/chat_probe.js` (`action: "probe_open_chat"`) verifying:
          1) Generic document.title ("抖音") still resolves active_conversation_id & active_conversation_name via Fiber + curConversation.
          2) Mid-transition conflict (sidebar switched to B, right-pane messages still belong to A) sets pane_sidebar_conflict=true
             and keeps active_conversation_id=A without polluting active_conversation_names with B.
          3) Empty new chat (msg_count=0, has_input=true) resolves identity via active sidebar curConversation.
          4) Right-pane header fallback works when sidebar is virtualized/empty and document.title == "抖音".
        """
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")

        chat_probe_path = str(JS_DIR / "chat_probe.js")
        harness = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(chat_probe_path)}, 'utf8');

function makeProtoConv(id, type, name) {{
  const proto = {{ get id() {{ return id; }}, get type() {{ return type; }}, get coreInfo() {{ return {{ name }}; }} }};
  return Object.create(Object.create(proto));
}}
function makeProtoMsg(convId) {{
  const proto = {{ get conversationId() {{ return convId; }}, get isFromMe() {{ return false; }} }};
  return Object.create(Object.create(proto));
}}
function mk(cfg) {{
  const attrs = cfg.attrs || {{}};
  const el = {{
    tagName: (cfg.tag || 'DIV').toUpperCase(),
    className: cfg.className || '',
    innerText: cfg.text || '',
    textContent: cfg.text || '',
    parentElement: null,
    style: cfg.style || {{ display: 'block', visibility: 'visible', opacity: '1' }},
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    getBoundingClientRect: () => cfg.rect || {{ left: 320, top: 640, width: 800, height: 60, right: 1120, bottom: 700 }},
    querySelector: () => null,
    querySelectorAll: () => [],
    closest: () => null
  }};
  if (cfg.fiber) el.__reactFiber$i14 = cfg.fiber;
  return el;
}}

const msgInput = mk({{
  attrs: {{ 'data-e2e': 'msg-input' }},
  rect: {{ left: 320, top: 630, width: 800, height: 70, right: 1120, bottom: 700 }}
}});
const convA = mk({{
  attrs: {{ 'data-e2e': 'conversation-item' }},
  className: 'conversationConversationItemwrapper',
  text: 'OldChat\\n13:00\\n旧消息',
  rect: {{ left: 0, top: 60, width: 300, height: 64, right: 300, bottom: 124 }},
  fiber: {{ memoizedProps: {{ conversation: makeProtoConv('0:1:70001:70001', 1, '') }}, return: null }}
}});
const convBActive = mk({{
  attrs: {{ 'data-e2e': 'conversation-item' }},
  className: 'conversationConversationItemwrapper conversationConversationItemcurConversation',
  text: 'TargetPeer\\n14:00\\n你好',
  rect: {{ left: 0, top: 130, width: 300, height: 64, right: 300, bottom: 194 }},
  fiber: {{ memoizedProps: {{ conversation: makeProtoConv('0:1:70001:70002', 1, '') }}, return: null }}
}});
const msgFromB = mk({{
  attrs: {{ 'data-e2e': 'msg-item-content' }},
  text: '你好',
  rect: {{ left: 360, top: 400, width: 120, height: 36, right: 480, bottom: 436 }},
  fiber: {{ return: {{ memoizedProps: {{ message: makeProtoMsg('0:1:70001:70002') }}, return: null }} }}
}});
const msgFromOldA = mk({{
  attrs: {{ 'data-e2e': 'msg-item-content' }},
  text: '旧消息',
  rect: {{ left: 360, top: 400, width: 120, height: 36, right: 480, bottom: 436 }},
  fiber: {{ return: {{ memoizedProps: {{ message: makeProtoMsg('0:1:70001:70001') }}, return: null }} }}
}});
const rightHeader = mk({{
  attrs: {{ 'data-e2e': 'chat-header' }},
  text: 'HeaderOnlyPeer',
  rect: {{ left: 340, top: 16, width: 220, height: 32, right: 560, bottom: 48 }}
}});

function runProbe(cfg) {{
  const sandbox = {{
    window: {{ innerWidth: 1280, innerHeight: 720, location: {{ pathname: '/chat' }}, getComputedStyle: (el) => el.style || {{}} }},
    document: {{
      title: cfg.title || '抖音',
      body: {{}},
      querySelector: (s) => (s === '[data-e2e="msg-input"]' ? (cfg.input || null) : null),
      querySelectorAll(s) {{
        if (s === '[data-e2e="conversation-item"]') return cfg.convs || [];
        if (s === '[data-e2e="msg-item-content"]') return cfg.msgs || [];
        if (s.includes('chat-header')) return cfg.headers || [];
        return [];
      }}
    }}
  }};
  return vm.runInNewContext(src, sandbox)({{ action: 'probe_open_chat' }});
}}

const synced = runProbe({{ title: '抖音', input: msgInput, convs: [convA, convBActive], msgs: [msgFromB] }});
const conflict = runProbe({{ title: 'TargetPeer', input: msgInput, convs: [convA, convBActive], msgs: [msgFromOldA] }});
const emptyChat = runProbe({{ title: '抖音', input: msgInput, convs: [convA, convBActive], msgs: [] }});
const headerOnly = runProbe({{ title: '抖音', input: msgInput, convs: [], msgs: [], headers: [rightHeader] }});

console.log(JSON.stringify({{ synced, conflict, emptyChat, headerOnly }}));
"""
        proc = subprocess.run([NODE_BIN, "-e", harness], capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(proc.returncode, 0, f"Node probe_open_chat harness failed:\n{proc.stderr}")
        res = json.loads(proc.stdout.strip())

        # Case 1: Synced 1-on-1 DM while document.title == "抖音"
        self.assertTrue(res["synced"]["has_list"])
        self.assertEqual(res["synced"]["non_generic_title"], "")
        self.assertEqual(res["synced"]["active_conversation_id"], "0:1:70001:70002")
        self.assertEqual(res["synced"]["active_conversation_name"], "TargetPeer")
        self.assertFalse(res["synced"]["pane_sidebar_conflict"])

        # Case 2: Mid-transition conflict (sidebar on B, messages still on A)
        self.assertTrue(res["conflict"]["pane_sidebar_conflict"])
        self.assertEqual(res["conflict"]["msg_conv_id"], "0:1:70001:70001")
        self.assertEqual(res["conflict"]["sidebar_active_conv_id"], "0:1:70001:70002")
        self.assertEqual(res["conflict"]["active_conversation_id"], "0:1:70001:70001")

        # Case 3: Empty new chat (msg_count == 0, has_input == true)
        self.assertTrue(res["emptyChat"]["has_list"])
        self.assertTrue(res["emptyChat"]["has_input"])
        self.assertEqual(res["emptyChat"]["msg_count"], 0)
        self.assertEqual(res["emptyChat"]["active_conversation_id"], "0:1:70001:70002")
        self.assertEqual(res["emptyChat"]["active_conversation_name"], "TargetPeer")
        self.assertFalse(res["emptyChat"]["pane_sidebar_conflict"])

        # Case 4: Right-pane header title fallback
        self.assertEqual(res["headerOnly"]["header_title"], "HeaderOnlyPeer")
        self.assertEqual(res["headerOnly"]["active_conversation_name"], "HeaderOnlyPeer")

    def test_ensure_conversation_open_rejects_old_chat_with_msg_count_gt_0_on_missed_click(self):
        """
        Live-confirmed Issue #14 bug: Chat A is open (msg_count > 0), clicking a missed coordinate
        leaves Chat A open -> MUST reject with chat_open_target_mismatch:<chat>, NEVER return ok=True!
        """
        fake_t = [100.0]

        def _tick():
            fake_t[0] += 1.2
            return fake_t[0]

        old_chat_state = {
            "ok": True,
            "title": "OldChat",
            "non_generic_title": "OldChat",
            "has_list": True,
            "msg_count": 12,
            "has_input": True,
            "active_conversation_id": "0:1:70001:70001",
            "active_conversation_name": "OldChat",
            "msg_conv_id": "0:1:70001:70001",
            "sidebar_active_conv_id": "0:1:70001:70001",
            "sidebar_active_name": "OldChat",
            "pane_sidebar_conflict": False,
        }
        # Even if document.title is generic "抖音" with no Fiber IDs, msg_count > 0 alone MUST NOT pass!
        generic_no_fiber_state = {
            "ok": True,
            "title": "抖音",
            "non_generic_title": "",
            "has_list": True,
            "msg_count": 12,
            "has_input": True,
            "active_conversation_id": "",
            "active_conversation_name": "",
        }

        for probe_after in (old_chat_state, generic_no_fiber_state):
            fake_t[0] = 100.0
            cdp = _FakeCDP(
                eval_side_effects=[
                    old_chat_state,                                                        # initial probe_open_chat
                    {"ok": True, "in_search_mode": False},                                 # exit search mode
                    {"ok": True, "found": True, "x": 1.0, "y": 1.0, "name": "TargetChat", "conversation_id": "0:1:70001:70002"},
                    probe_after,
                    probe_after,
                    probe_after,
                    probe_after,
                    probe_after,
                ]
            )
            with mock.patch("douyin_bot.features.chat.inbox.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.features.chat.inbox.time.time", side_effect=_tick), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={"diag_screenshot": "/tmp/diag.jpg"}) as diag_mock:
                res = dchat.ensure_conversation_open(cdp, "TargetChat")

            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "chat_open_target_mismatch:TargetChat")
            self.assertEqual(res["diag_screenshot"], "/tmp/diag.jpg")
            diag_mock.assert_called_once()

        # When NO chat pane (neither messages nor input) opens at all -> chat_open_timeout:<chat>
        fake_t[0] = 100.0
        empty_no_pane = {"ok": True, "title": "抖音", "has_list": False, "msg_count": 0, "has_input": False}
        cdp_no_pane = _FakeCDP(
            eval_side_effects=[
                empty_no_pane,
                {"ok": True, "in_search_mode": False},
                {"ok": True, "found": True, "x": 150.0, "y": 162.0, "name": "TargetChat", "conversation_id": "0:1:70001:70002"},
                empty_no_pane,
                empty_no_pane,
                empty_no_pane,
                empty_no_pane,
                empty_no_pane,
            ]
        )
        with mock.patch("douyin_bot.features.chat.inbox.time.sleep", return_value=None), \
             mock.patch("douyin_bot.features.chat.inbox.time.time", side_effect=_tick), \
             mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={"diag_screenshot": "/tmp/to.jpg"}):
            res_to = dchat.ensure_conversation_open(cdp_no_pane, "TargetChat")
        self.assertFalse(res_to["ok"])
        self.assertEqual(res_to["error"], "chat_open_timeout:TargetChat")

    def test_ensure_conversation_open_waits_through_stale_messages_and_accepts_empty_chat(self):
        """
        1) Mid-transition stale msg_conv_id MUST NOT be accepted until right pane finishes switching.
        2) Empty new chat (msg_count == 0, has_input == True) whose identity matches target MUST succeed.
        """
        # Case 1: Poll 1 has stale right-pane messages from OldChat even though title already updated -> keeps waiting;
        # Poll 2 switches right-pane messages to TargetChat -> succeeds!
        cdp_transition = _FakeCDP(
            eval_side_effects=[
                {"ok": True, "title": "OldChat", "has_list": True, "msg_count": 5, "has_input": True, "active_conversation_id": "0:1:70001:70001", "active_conversation_name": "OldChat"},
                {"ok": True, "in_search_mode": False},
                {"ok": True, "found": True, "x": 150.0, "y": 162.0, "name": "TargetChat", "conversation_id": "0:1:70001:70002"},
                # Poll 1: stale messages from old chat!
                {
                    "ok": True, "title": "TargetChat", "non_generic_title": "TargetChat",
                    "has_list": True, "msg_count": 5, "has_input": True,
                    "active_conversation_id": "0:1:70001:70001", "msg_conv_id": "0:1:70001:70001",
                    "sidebar_active_conv_id": "0:1:70001:70002", "sidebar_active_name": "TargetChat",
                    "pane_sidebar_conflict": True,
                },
                # Poll 2: right-pane messages switched cleanly to TargetChat!
                {
                    "ok": True, "title": "抖音", "non_generic_title": "",
                    "has_list": True, "msg_count": 3, "has_input": True,
                    "active_conversation_id": "0:1:70001:70002", "msg_conv_id": "0:1:70001:70002",
                    "sidebar_active_conv_id": "0:1:70001:70002", "sidebar_active_name": "TargetChat",
                    "active_conversation_name": "TargetChat", "pane_sidebar_conflict": False,
                },
            ]
        )
        with mock.patch("douyin_bot.features.chat.inbox.time.sleep", return_value=None):
            res1 = dchat.ensure_conversation_open(cdp_transition, "TargetChat")
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["found_via"], "visible")
        self.assertEqual(res1["conversation_id"], "0:1:70001:70002")
        self.assertEqual(res1["verified_by"], "conversation_id")
        probe_calls = [a for _k, f, a in cdp_transition.js_calls if f == "chat_probe.js" and a.get("action") == "probe_open_chat"]
        self.assertEqual(len(probe_calls), 3)  # 1 initial + 2 post-click polls

        # Case 2: Target chat is brand-new EMPTY conversation (msg_count == 0, has_input == True)
        cdp_empty = _FakeCDP(
            eval_side_effects=[
                {"ok": True, "title": "抖音", "has_list": False, "msg_count": 0, "has_input": False},
                {"ok": True, "in_search_mode": False},
                {"ok": True, "found": True, "x": 150.0, "y": 220.0, "name": "NewEmptyPeer", "conversation_id": "0:1:70001:70003"},
                {
                    "ok": True, "title": "抖音", "non_generic_title": "",
                    "has_list": True, "msg_count": 0, "has_input": True,
                    "active_conversation_id": "0:1:70001:70003", "active_conversation_name": "NewEmptyPeer",
                    "msg_conv_id": "", "sidebar_active_conv_id": "0:1:70001:70003", "sidebar_active_name": "NewEmptyPeer",
                    "pane_sidebar_conflict": False,
                },
            ]
        )
        with mock.patch("douyin_bot.features.chat.inbox.time.sleep", return_value=None):
            res2 = dchat.ensure_conversation_open(cdp_empty, "NewEmptyPeer")
        self.assertTrue(res2["ok"])
        self.assertFalse(res2["already_open"])
        self.assertEqual(res2["found_via"], "visible")
        self.assertEqual(res2["conversation_id"], "0:1:70001:70003")

    def test_ensure_conversation_open_already_open_when_document_title_is_generic_douyin(self):
        """`already_open` fast path MUST short-circuit when document.title == '抖音' but active identity matches target."""
        cdp = _FakeCDP(
            eval_side_effects=[
                {
                    "ok": True,
                    "title": "抖音",
                    "non_generic_title": "",
                    "has_list": True,
                    "msg_count": 4,
                    "has_input": True,
                    "active_conversation_id": "0:1:70001:70002",
                    "active_conversation_name": "SamplePeer",
                    "msg_conv_id": "0:1:70001:70002",
                    "sidebar_active_conv_id": "0:1:70001:70002",
                    "sidebar_active_name": "SamplePeer",
                    "pane_sidebar_conflict": False,
                }
            ]
        )
        res = dchat.ensure_conversation_open(cdp, "SamplePeer")
        self.assertTrue(res["ok"])
        self.assertTrue(res["already_open"])
        self.assertEqual(res["found_via"], "already_open")
        self.assertEqual(res["conversation_id"], "0:1:70001:70002")
        # Zero clicks dispatched!
        self.assertEqual(cdp.calls, [])

    def test_ensure_conversation_open_duplicate_names_fail_closed_and_disambiguate_with_id(self):
        """Duplicate same-name visible conversations fail closed without conversation_id, and succeed with conversation_id."""
        # Case A: Without conversation_id -> fail-closed with chat_ambiguous_name:<chat>, zero clicks!
        cdp_ambig = _FakeCDP(
            eval_side_effects=[
                {"ok": True, "title": "抖音", "has_list": False, "msg_count": 0, "has_input": False},
                {"ok": True, "in_search_mode": False},
                {"ok": True, "found": False, "ambiguous": True, "count": 2, "name": "DupPeer", "conversation_ids": ["0:1:70001:70101", "0:1:70001:70102"]},
            ]
        )
        with mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={"diag_screenshot": "/tmp/ambig.jpg"}) as diag_mock:
            res_ambig = dchat.ensure_conversation_open(cdp_ambig, "DupPeer")
        self.assertFalse(res_ambig["ok"])
        self.assertTrue(res_ambig["ambiguous"])
        self.assertEqual(res_ambig["error"], "chat_ambiguous_name:DupPeer")
        self.assertEqual(res_ambig["count"], 2)
        self.assertEqual(res_ambig["conversation_ids"], ["0:1:70001:70101", "0:1:70001:70102"])
        self.assertEqual(cdp_ambig.calls, [])  # NEVER blindly clicked!
        diag_mock.assert_called_once()

        # Case B: One duplicate happens to be open already (active_name_duplicate_count=2) without conversation_id -> still fails closed!
        cdp_ambig_open = _FakeCDP(
            eval_side_effects=[
                {
                    "ok": True, "title": "DupPeer", "has_list": True, "msg_count": 2, "has_input": True,
                    "active_conversation_id": "0:1:70001:70101", "active_conversation_name": "DupPeer",
                    "active_name_duplicate_count": 2,
                },
                {"ok": True, "in_search_mode": False},
                {"ok": True, "found": False, "ambiguous": True, "count": 2, "name": "DupPeer", "conversation_ids": ["0:1:70001:70101", "0:1:70001:70102"]},
            ]
        )
        with mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
            res_open_ambig = dchat.ensure_conversation_open(cdp_ambig_open, "DupPeer")
        self.assertFalse(res_open_ambig["ok"])
        self.assertEqual(res_open_ambig["error"], "chat_ambiguous_name:DupPeer")
        self.assertEqual(cdp_ambig_open.calls, [])

        # Case C: With explicit conversation_id -> switches away from 70101 and verifies exact 70102!
        cdp_disambig = _FakeCDP(
            eval_side_effects=[
                {
                    "ok": True, "title": "DupPeer", "has_list": True, "msg_count": 2, "has_input": True,
                    "active_conversation_id": "0:1:70001:70101", "active_conversation_name": "DupPeer",
                    "active_name_duplicate_count": 2,
                },
                {"ok": True, "in_search_mode": False},
                {"ok": True, "found": True, "matched_by": "conversation_id", "x": 150.0, "y": 372.0, "name": "DupPeer", "conversation_id": "0:1:70001:70102"},
                {
                    "ok": True, "title": "DupPeer", "has_list": True, "msg_count": 1, "has_input": True,
                    "active_conversation_id": "0:1:70001:70102", "msg_conv_id": "0:1:70001:70102",
                    "sidebar_active_conv_id": "0:1:70001:70102", "active_conversation_name": "DupPeer",
                    "pane_sidebar_conflict": False,
                },
            ]
        )
        with mock.patch("douyin_bot.features.chat.inbox.time.sleep", return_value=None):
            res_ok = dchat.ensure_conversation_open(cdp_disambig, "DupPeer", conversation_id="0:1:70001:70102")
        self.assertTrue(res_ok["ok"])
        self.assertFalse(res_ok["already_open"])
        self.assertEqual(res_ok["conversation_id"], "0:1:70001:70102")
        self.assertEqual(res_ok["verified_by"], "conversation_id")

    def test_chat_write_and_read_workflows_fail_closed_without_touching_composer_on_switch_mismatch(self):
        """
        Confirm send_chat_message, run_chat_react, run_chat_recall, and run_read_chat ALL fail-closed
        with EXIT_FAILED_DEFINITE (4) when ensure_conversation_open rejects a switch mismatch —
        never touching the composer, never right-clicking, never reading wrong chat, and never writing CONFIRMED.
        """
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path = td_path / "state.db"
            env_path = td_path / "send.env"
            _init_temp_state_db(db_path)
            runtime_ledger.init_schema(db_path)
            env_path.write_text("DOUYIN_BOT_ALLOW_SEND=1\nSEESTARS_ALLOW_SEND=1\n", encoding="utf-8")
            con = sqlite3.connect(str(db_path))
            try:
                con.execute("INSERT OR IGNORE INTO allowed_chats(chat_name, note) VALUES(?, 'test')", ("TargetChat",))
                con.commit()
            finally:
                con.close()

            fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "OldChat"}
            mismatch_res = {
                "ok": False,
                "error": "chat_open_target_mismatch:TargetChat",
                "active_conversation_name": "OldChat",
                "diag_screenshot": "/tmp/mismatch.jpg",
            }

            # 1) send_chat_message
            cdp_send = _FakeCDP()
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out_s, code_s = dchat.send_chat_message(
                    "TargetChat",
                    text="严禁发错人",
                    send=True,
                    task_id="t_i14_send",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_send, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: mismatch_res,
                )
            self.assertEqual(code_s, EXIT_FAILED_DEFINITE)
            self.assertFalse(out_s["ok"])
            self.assertFalse(out_s["sent"])
            self.assertEqual(out_s["error"], "chat_open_target_mismatch:TargetChat")
            self.assertEqual(cdp_send.calls, [])
            self.assertEqual(cdp_send.js_calls, [])
            self.assertIsNone(runtime_ledger.get_action("t_i14_send", "TargetChat", "chat_send", db_path=db_path))

            # 2) run_chat_react
            cdp_react = _FakeCDP()
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}):
                out_r, code_r = dchat.run_chat_react(
                    "TargetChat",
                    target_query="last_other",
                    emoji_query="赞",
                    send=True,
                    task_id="t_i14_react",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_react, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: mismatch_res,
                )
            self.assertEqual(code_r, EXIT_FAILED_DEFINITE)
            self.assertFalse(out_r["ok"])
            self.assertEqual(out_r["error"], "chat_open_target_mismatch:TargetChat")
            self.assertEqual(cdp_react.calls, [])
            self.assertIsNone(runtime_ledger.get_action("t_i14_react", "TargetChat:last_other:赞", "chat_react", db_path=db_path))

            # 3) run_chat_recall
            cdp_recall = _FakeCDP()
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}):
                out_rc, code_rc = dchat.run_chat_recall(
                    "TargetChat",
                    target_query="last_me",
                    send=True,
                    task_id="t_i14_recall",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_recall, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: mismatch_res,
                )
            self.assertEqual(code_rc, EXIT_FAILED_DEFINITE)
            self.assertFalse(out_rc["ok"])
            self.assertEqual(out_rc["error"], "chat_open_target_mismatch:TargetChat")
            self.assertEqual(cdp_recall.calls, [])
            self.assertIsNone(runtime_ledger.get_action("t_i14_recall", "TargetChat:last_me", "chat_recall", db_path=db_path))

            # 4) run_read_chat
            cdp_read = _FakeCDP()
            out_rd, code_rd = dchat.run_read_chat(
                "TargetChat",
                db_path=db_path,
                connect_chat_fn=lambda **_kw: (cdp_read, {"created": False}),
                health_check_fn=lambda _c: fake_health,
                ensure_open_fn=lambda _c, _name: mismatch_res,
            )
            self.assertEqual(code_rd, EXIT_FAILED_DEFINITE)
            self.assertFalse(out_rd["ok"])
            self.assertEqual(out_rd["error"], "chat_open_target_mismatch:TargetChat")
            self.assertEqual(cdp_read.js_calls, [])

            # 5) send_chat_message with --audit-retry on UNKNOWN_NEED_AUDIT MUST NOT release row when chat switch fails!
            runtime_ledger.claim("t_i14_audit", "TargetChat", "chat_send", db_path=db_path)
            runtime_ledger.mark("t_i14_audit", "TargetChat", "chat_send", runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT, detail="prior_timeout", db_path=db_path)
            cdp_audit = _FakeCDP()
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}):
                out_au, code_au = dchat.send_chat_message(
                    "TargetChat",
                    text="重试审计消息",
                    send=True,
                    task_id="t_i14_audit",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_audit, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: mismatch_res,
                )
            # Issue #17 Criterion 1: failing to open target chat during --audit-retry MUST keep
            # ledger in UNKNOWN_NEED_AUDIT and exit 6 (EXIT_UNKNOWN_AUDIT), never release or exit 4.
            self.assertEqual(code_au, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out_au["ok"])
            self.assertEqual(out_au["error"], "chat_open_target_mismatch:TargetChat")
            self.assertEqual(out_au["ledger_status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)
            self.assertEqual(cdp_audit.calls, [])
            row_au = runtime_ledger.get_action("t_i14_audit", "TargetChat", "chat_send", db_path=db_path)
            self.assertEqual(row_au["status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)


class TestIssue3ChatWriteGateStrictExitCodes(unittest.TestCase):
    """Issue #3: /chat --send / say write gates fail-closed BEFORE CDP with exit 5 (or 2 / 3), never silent dry-run exit 0."""

    @classmethod
    def setUpClass(cls):
        cls.ctl = _load_douyin_ctl_module()

    def _init_env(self, td: Path, *, allow_send: bool = True, whitelist: tuple[str, ...] = ("示例好友",), extra_env: str = ""):
        td.mkdir(parents=True, exist_ok=True)
        db_path = td / "state.db"
        env_path = td / "send.env"
        _init_temp_state_db(db_path)
        runtime_ledger.init_schema(db_path)
        val = "1" if allow_send else "0"
        env_path.write_text(f"DOUYIN_BOT_ALLOW_SEND={val}\nSEESTARS_ALLOW_SEND={val}\n{extra_env}", encoding="utf-8")
        con = sqlite3.connect(str(db_path))
        try:
            for name in whitelist:
                con.execute("INSERT OR IGNORE INTO allowed_chats(chat_name, note) VALUES(?, 'test')", (name,))
            con.commit()
        finally:
            con.close()
        return db_path, env_path

    def test_send_chat_message_blocked_gates_exit_5_zero_cdp(self):
        from douyin_bot.runtime import db as rt_db
        from douyin_bot.runtime import guards as rt_guards

        connect_spy = mock.MagicMock(side_effect=AssertionError("blocked gate must never open CDP"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1) ALLOW_SEND=0 -> exit 5, dry_run=False, sent=False, zero CDP
            db1, env1 = self._init_env(root / "c1", allow_send=False)
            out1, code1 = dchat.send_chat_message(
                "示例好友", text="你好", send=True, task_id="t_gate_env",
                db_path=db1, send_env_file=env1, connect_chat_fn=connect_spy,
            )
            self.assertEqual(code1, EXIT_BLOCKED_GATE)
            self.assertFalse(out1["ok"])
            self.assertFalse(out1["sent"])
            self.assertFalse(out1["dry_run"])
            self.assertEqual(out1["error"], "blocked_by_send_env")
            self.assertIn("send.env_DOUYIN_BOT_ALLOW_SEND!=1", out1["blocked_by"])
            self.assertIsNone(runtime_ledger.get_action("t_gate_env", "示例好友", "chat_send", db_path=db1))

            # Also verify via CLI `say` handler
            parser = self.ctl.build_parser()
            buf = io.StringIO()
            with mock.patch.object(self.ctl, "STATE_DB", db1), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env1), \
                 mock.patch.object(self.ctl, "connect_chat_hydrated", connect_spy), \
                 mock.patch("sys.stdout", buf):
                with self.assertRaises(SystemExit) as cm:
                    self.ctl.cmd_reply(parser.parse_args(["say", "示例好友", "你好"]))
            self.assertEqual(cm.exception.code, EXIT_BLOCKED_GATE)
            cli_out = json.loads(buf.getvalue())
            self.assertFalse(cli_out["ok"])
            self.assertFalse(cli_out["sent"])
            self.assertFalse(cli_out["dry_run"])

            # 2) Non-whitelisted chat -> exit 5, dry_run=False, zero CDP
            db2, env2 = self._init_env(root / "c2", allow_send=True, whitelist=("示例好友",))
            out2, code2 = dchat.send_chat_message(
                "陌生人", text="你好", send=True, task_id="t_gate_wl",
                db_path=db2, send_env_file=env2, connect_chat_fn=connect_spy,
            )
            self.assertEqual(code2, EXIT_BLOCKED_GATE)
            self.assertFalse(out2["ok"])
            self.assertFalse(out2["sent"])
            self.assertFalse(out2["dry_run"])
            self.assertIn("chat_not_in_whitelist:陌生人", out2["blocked_by"])
            self.assertIsNone(runtime_ledger.get_action("t_gate_wl", "陌生人", "chat_send", db_path=db2))

            # 3) Active rate-limit cooldown -> exit 5, dry_run=False, zero CDP
            db3, env3 = self._init_env(root / "c3", allow_send=True)
            rt_guards.record_rate_limit_cooldown("chat_send:rate_limited", db_path=db3)
            out3, code3 = dchat.send_chat_message(
                "示例好友", text="你好", send=True, task_id="t_gate_cd",
                db_path=db3, send_env_file=env3, connect_chat_fn=connect_spy,
            )
            self.assertEqual(code3, EXIT_BLOCKED_GATE)
            self.assertFalse(out3["ok"])
            self.assertFalse(out3["sent"])
            self.assertFalse(out3["dry_run"])
            self.assertEqual(out3["error"], "rate_limit_cooldown_active")
            self.assertTrue(any(str(b).startswith("rate_limit_cooldown:") for b in out3["blocked_by"]))

            # 4) Emergency chat write fuse tripped -> exit 5, dry_run=False, zero CDP
            db4, env4 = self._init_env(root / "c4", allow_send=True, extra_env="DOUYIN_BOT_FUSE_CHAT_1H=1\n")
            rt_guards.record_write_fuse_event("chat_send", target_key="示例好友", db_path=db4)
            out4, code4 = dchat.send_chat_message(
                "示例好友", text="你好", send=True, task_id="t_gate_fuse",
                db_path=db4, send_env_file=env4, connect_chat_fn=connect_spy,
            )
            self.assertEqual(code4, EXIT_BLOCKED_GATE)
            self.assertFalse(out4["ok"])
            self.assertFalse(out4["sent"])
            self.assertFalse(out4["dry_run"])
            self.assertEqual(out4["error"], "write_fuse_tripped")
            self.assertTrue(any(str(b).startswith("write_fuse_tripped:chat:") for b in out4["blocked_by"]))

            # 5) FSM PAUSED_FOR_HUMAN -> exit 3 (consistent with WriteWorkflowRunner), zero CDP
            db5, env5 = self._init_env(root / "c5", allow_send=True)
            rt_db.db_set_state("fsm_state", "PAUSED_FOR_HUMAN", db_path=db5)
            out5, code5 = dchat.send_chat_message(
                "示例好友", text="你好", send=True, task_id="t_gate_fsm",
                db_path=db5, send_env_file=env5, connect_chat_fn=connect_spy,
            )
            self.assertEqual(code5, EXIT_CAPTCHA_OR_AUTH)
            self.assertFalse(out5["ok"])
            self.assertFalse(out5["sent"])
            self.assertFalse(out5["dry_run"])
            self.assertEqual(out5["error"], "fsm_paused_for_human")

        connect_spy.assert_not_called()

    def test_send_chat_message_sensitive_text_exit_2_zero_cdp(self):
        connect_spy = mock.MagicMock(side_effect=AssertionError("sensitive text must never open CDP"))
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._init_env(Path(td), allow_send=True)
            out, code = dchat.send_chat_message(
                "示例好友",
                text="password: secret123",
                send=True,
                task_id="t_sens_1",
                db_path=db_path,
                send_env_file=env_path,
                connect_chat_fn=connect_spy,
            )
            self.assertEqual(code, EXIT_INVALID_ARG)
            self.assertFalse(out["ok"])
            self.assertFalse(out["sent"])
            self.assertFalse(out["dry_run"])
            self.assertEqual(out["error"], "sensitive_content_matched")
            self.assertEqual(out["blocked_by"], ["sensitive_content_matched"])
            self.assertIsNone(runtime_ledger.get_action("t_sens_1", "示例好友", "chat_send", db_path=db_path))

            # Even when ALLOW_SEND=0, sensitive text fails fast with EXIT_INVALID_ARG (2)
            env_path.write_text("DOUYIN_BOT_ALLOW_SEND=0\n", encoding="utf-8")
            parser = self.ctl.build_parser()
            buf = io.StringIO()
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path), \
                 mock.patch.object(self.ctl, "connect_chat_hydrated", connect_spy), \
                 mock.patch("sys.stdout", buf):
                with self.assertRaises(SystemExit) as cm:
                    self.ctl.cmd_reply(parser.parse_args(["say", "示例好友", "密码: 123456"]))
            self.assertEqual(cm.exception.code, EXIT_INVALID_ARG)
            cli_out = json.loads(buf.getvalue())
            self.assertFalse(cli_out["ok"])
            self.assertFalse(cli_out["dry_run"])
            self.assertEqual(cli_out["error"], "sensitive_content_matched")
        connect_spy.assert_not_called()

    def test_chat_react_and_chat_recall_blocked_gates_exit_5_zero_cdp(self):
        from douyin_bot.runtime import db as rt_db
        from douyin_bot.runtime import guards as rt_guards

        connect_spy = mock.MagicMock(side_effect=AssertionError("blocked gate must never open CDP"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cases = [
                ("allow_send_0", False, ("示例好友",), "", None, None, EXIT_BLOCKED_GATE, "blocked_by_send_env"),
                ("not_whitelisted", True, ("其他好友",), "", None, None, EXIT_BLOCKED_GATE, "chat_not_in_whitelist:示例好友"),
                ("cooldown", True, ("示例好友",), "", "cooldown", None, EXIT_BLOCKED_GATE, "rate_limit_cooldown_active"),
                ("write_fuse", True, ("示例好友",), "DOUYIN_BOT_FUSE_CHAT_1H=1\n", None, "fuse", EXIT_BLOCKED_GATE, "write_fuse_tripped"),
                ("fsm_paused", True, ("示例好友",), "", "fsm", None, EXIT_CAPTCHA_OR_AUTH, "fsm_paused_for_human"),
            ]
            for label, allow_send, wl, extra_env, mode1, mode2, expected_code, expected_err in cases:
                db_p, env_p = self._init_env(root / label, allow_send=allow_send, whitelist=wl, extra_env=extra_env)
                if mode1 == "cooldown":
                    rt_guards.record_rate_limit_cooldown("chat:rate_limited", db_path=db_p)
                elif mode1 == "fsm":
                    rt_db.db_set_state("fsm_state", "PAUSED_FOR_HUMAN", db_path=db_p)
                if mode2 == "fuse":
                    rt_guards.record_write_fuse_event("chat_react", target_key="示例好友", db_path=db_p)

                out_r, code_r = dchat.run_chat_react(
                    "示例好友", emoji_query="赞", send=True,
                    db_path=db_p, send_env_file=env_p, connect_chat_fn=connect_spy,
                )
                self.assertEqual(code_r, expected_code, msg=f"chat_react {label}: {out_r}")
                self.assertFalse(out_r["ok"], msg=label)
                self.assertFalse(out_r["sent"], msg=label)
                self.assertFalse(out_r["dry_run"], msg=label)
                self.assertFalse(out_r["reacted"], msg=label)
                self.assertEqual(out_r["error"], expected_err, msg=label)

                out_rc, code_rc = dchat.run_chat_recall(
                    "示例好友", target_query="last_me", send=True,
                    db_path=db_p, send_env_file=env_p, connect_chat_fn=connect_spy,
                )
                self.assertEqual(code_rc, expected_code, msg=f"chat_recall {label}: {out_rc}")
                self.assertFalse(out_rc["ok"], msg=label)
                self.assertFalse(out_rc["sent"], msg=label)
                self.assertFalse(out_rc["dry_run"], msg=label)
                self.assertFalse(out_rc["recalled"], msg=label)
                self.assertEqual(out_rc["error"], expected_err, msg=label)

        connect_spy.assert_not_called()

    def test_reply_chat_react_and_chat_recall_without_send_preserve_dry_run_exit_0(self):
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._init_env(Path(td), allow_send=False, whitelist=())
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "陌生人"}

            # 1) reply without --send -> dry-run exit 0
            fake_cdp_reply = _FakeCDP(
                eval_side_effects=[
                    {"found": True, "focused": True, "clean_text": "", "center": {"x": 500, "y": 650}, "rect": {"x": 300, "y": 630, "width": 500, "height": 40}},
                    {"found": True, "focused": True, "clean_text": "干跑预览"},
                    True,
                ],
                call_responses={"Page.captureScreenshot": {"data": "ZmFrZQ=="}},
            )
            with mock.patch("douyin_bot.features.chat.actions.time.sleep", return_value=None):
                out_rep, code_rep = dchat.send_chat_message(
                    "陌生人", text="干跑预览", send=False,
                    db_path=db_path, send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (fake_cdp_reply, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_rep, EXIT_OK)
            self.assertTrue(out_rep["ok"])
            self.assertTrue(out_rep["dry_run"])
            self.assertFalse(out_rep["sent"])
            self.assertIn("missing_--send_flag", out_rep["blocked_by"])

            # 2) chat-react without --send -> dry-run exit 0
            fake_cdp_react = _FakeCDP()
            with mock.patch("douyin_bot.features.chat.actions.react_to_message_in_open_chat", return_value={"ok": True, "reacted": False, "dry_run": True}):
                out_re, code_re = dchat.run_chat_react(
                    "陌生人", emoji_query="赞", send=False,
                    db_path=db_path, send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (fake_cdp_react, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_re, EXIT_OK)
            self.assertTrue(out_re["ok"])
            self.assertTrue(out_re["dry_run"])
            self.assertFalse(out_re["sent"])

            # 3) chat-recall without --send -> dry-run exit 0
            fake_cdp_recall = _FakeCDP()
            with mock.patch("douyin_bot.features.chat.actions.recall_message_in_open_chat", return_value={"ok": True, "recalled": False, "dry_run": True}):
                out_rc, code_rc = dchat.run_chat_recall(
                    "陌生人", target_query="last_me", send=False,
                    db_path=db_path, send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (fake_cdp_recall, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_rc, EXIT_OK)
            self.assertTrue(out_rc["ok"])
            self.assertTrue(out_rc["dry_run"])
            self.assertFalse(out_rc["sent"])


class TestIssue18ChatRecallVerificationAndIdempotency(unittest.TestCase):
    """Issue #18 regressions: baseline notice delta, strict target disappearance, UNKNOWN_NEED_AUDIT(6), conservative audit, and CLI --task-id."""

    @classmethod
    def setUpClass(cls):
        cls.ctl = _load_douyin_ctl_module()

    def _init_live_env(self, td: Path, chat_name: str = "示例好友"):
        db_path = td / "state.db"
        env_path = td / "send.env"
        _init_temp_state_db(db_path)
        runtime_ledger.init_schema(db_path)
        env_path.write_text("DOUYIN_BOT_ALLOW_SEND=1\nSEESTARS_ALLOW_SEND=1\n", encoding="utf-8")
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("INSERT OR IGNORE INTO allowed_chats(chat_name, note) VALUES(?, 'test')", (chat_name,))
            con.commit()
        finally:
            con.close()
        return db_path, env_path

    @staticmethod
    def _fake_menu():
        return {
            "ok": True,
            "nonce": "trecall12345",
            "buttons": [
                {"idx": 0, "label": "回复", "x": 200.0, "y": 200.0},
                {"idx": 1, "label": "撤回", "x": 200.0, "y": 230.0},
            ],
            "emojis": [],
        }

    @staticmethod
    def _fake_health():
        return {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "示例好友"}

    def _make_recall_cdp(self, notice_results, confirm_pt=None, emit_events_on_click=None):
        """Build a _FakeCDP responding to _CHECK_RECALL_NOTICE_JS and _FIND_RECALL_CONFIRM_JS."""
        from douyin_bot.features.chat import messages as chat_messages

        notice_iter = iter(notice_results)
        last_notice = {"recall_notice_count": 0, "has_recall_notice": False}

        def _js(target, args=None):
            nonlocal last_notice
            if target == chat_messages._CHECK_RECALL_NOTICE_JS:
                try:
                    last_notice = next(notice_iter)
                except StopIteration:
                    pass
                return last_notice
            if target == chat_messages._FIND_RECALL_CONFIRM_JS:
                return confirm_pt
            if target == chat_messages._PROBE_CONTEXT_MENU_STATE_JS:
                return {"open": False, "neutral_pt": None}
            return None

        cdp = _FakeCDP(eval_side_effects=[_js] * 60)
        orig_call = cdp.call

        def _call(method, params=None, **kwargs):
            if emit_events_on_click and method == "Input.dispatchMouseEvent" and (params or {}).get("type") == "mouseReleased":
                cdp.events.extend(emit_events_on_click)
            if method == "Network.getResponseBody":
                rid = (params or {}).get("requestId")
                if hasattr(cdp, "mock_bodies") and rid in cdp.mock_bodies:
                    return cdp.mock_bodies[rid]
            return orig_call(method, params, **kwargs)

        cdp.call = _call
        return cdp

    def test_check_recall_notice_js_counts_delta_and_ignores_sidebar_preview(self):
        """Node VM verification of _CHECK_RECALL_NOTICE_JS counting historical vs incremented notices."""
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        from douyin_bot.features.chat import messages as chat_messages

        js_src = chat_messages._CHECK_RECALL_NOTICE_JS
        harness = f"""
const vm = require('vm');
const fnSrc = {json.dumps(js_src)};

function runCase(cfg) {{
  const msgList = {{
    innerText: cfg.listText || '',
    textContent: cfg.listText || '',
    style: {{ overflowY: 'auto', flexDirection: 'column-reverse' }},
    parentElement: null,
    querySelectorAll: (s) => (s === '[data-e2e="msg-item-content"]' ? cfg.anchors : [])
  }};
  for (const a of cfg.anchors) a.parentElement = msgList;

  const bodyNodes = cfg.bodyNodes || [];
  const docBody = {{
    innerText: cfg.bodyText || cfg.listText || '',
    textContent: cfg.bodyText || cfg.listText || '',
    querySelectorAll: () => bodyNodes
  }};
  msgList.parentElement = docBody;

  const sandbox = {{
    getComputedStyle: (el) => (el && el.style) || {{}},
    document: {{
      body: docBody,
      querySelector: (s) => (cfg.fallbackList ? msgList : null),
      querySelectorAll: (s) => (s === '[data-e2e="msg-item-content"]' ? cfg.anchors : [])
    }}
  }};
  const fn = vm.runInNewContext(fnSrc, sandbox);
  return fn();
}}

const a1 = {{}};
const c0 = runCase({{ anchors: [a1], listText: '你好\\n测试消息' }});
const c1 = runCase({{ anchors: [a1], listText: '你撤回了一条消息\\n测试消息' }});
const c2 = runCase({{ anchors: [a1], listText: '你撤回了一条消息\\n你撤回了一条消息\\n另一条' }});

// Fallback to document.body when 0 anchors exist: sidebar preview must NOT inflate count!
const sidebarPreview = {{
  innerText: '你撤回了一条消息',
  closest: (s) => (s.includes('conversation-item') ? {{}} : null),
  contains: (o) => o === sidebarPreview
}};
const realNotice = {{
  innerText: '你撤回了一条消息',
  closest: () => null,
  contains: (o) => o === realNotice
}};
const cBody = runCase({{
  anchors: [],
  fallbackList: false,
  bodyText: '你撤回了一条消息\\n你撤回了一条消息',
  bodyNodes: [sidebarPreview, realNotice]
}});

console.log(JSON.stringify({{ c0, c1, c2, cBody }}));
"""
        proc = subprocess.run([NODE_BIN, "-e", harness], capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(proc.returncode, 0, f"Node notice harness failed:\n{proc.stderr}")
        res = json.loads(proc.stdout.strip())
        self.assertEqual(res["c0"], {"recall_notice_count": 0, "has_recall_notice": False})
        self.assertEqual(res["c1"], {"recall_notice_count": 1, "has_recall_notice": True})
        self.assertEqual(res["c2"], {"recall_notice_count": 2, "has_recall_notice": True})
        self.assertEqual(res["cBody"], {"recall_notice_count": 1, "has_recall_notice": True})

    def test_historical_recall_notice_with_target_still_present_returns_unknown_exit_6(self):
        """
        Scenario 1: Chat ALREADY has a historical '撤回了一条消息' notice; recall click fails and target
        remains present -> MUST NOT false-positive! Must return ok=False, recalled=False,
        ledger_status=UNKNOWN_NEED_AUDIT (with cid=target_mid), exit 6.
        Also verifies an unrelated +1 notice in group chat cannot override still_there=True.
        """
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._init_live_env(Path(td))
            msgs_present = {
                "ok": True,
                "chat": "示例好友",
                "messages": [
                    {"box_idx": 1, "msg_id": "7000000000000000309", "sender": "示例好友", "is_from_me": False, "text": "早安"},
                    {"box_idx": 0, "msg_id": "7000000000000000310", "sender": "我", "is_from_me": True, "text": "待撤回消息"},
                ],
            }

            # Subcase A: Historical notice count stays 1 -> 1 while target stays present
            cdp1 = self._make_recall_cdp(
                notice_results=[
                    {"recall_notice_count": 1, "has_recall_notice": True},
                    {"recall_notice_count": 1, "has_recall_notice": True},
                    {"recall_notice_count": 1, "has_recall_notice": True},
                ]
            )
            fake_t = [100.0]

            def _tick():
                fake_t[0] += 1.6
                return fake_t[0]

            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=msgs_present), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.features.chat.messages.time.time", side_effect=_tick), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out1, code1 = dchat.run_chat_recall(
                    "示例好友",
                    target_query="last_me",
                    send=True,
                    task_id="t_rc_hist_1",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp1, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code1, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out1["ok"])
            self.assertFalse(out1["recalled"])
            self.assertFalse(out1["verified"])
            self.assertTrue(out1["dispatched"])
            self.assertFalse(out1["rejected"])
            self.assertEqual(out1["recall_notice_count_before"], 1)
            self.assertEqual(out1["recall_notice_count_after"], 1)
            self.assertEqual(out1["target_mid"], "7000000000000000310")
            self.assertEqual(out1["ledger_status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)
            row = runtime_ledger.get_action("t_rc_hist_1", "示例好友:last_me", "chat_recall", db_path=db_path)
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)
            self.assertEqual(row["cid"], "7000000000000000310")

            # Subcase B: Even if notice count increments 1 -> 2 (another group member recalled), target STILL present -> NEVER pass!
            cdp2 = self._make_recall_cdp(
                notice_results=[
                    {"recall_notice_count": 1, "has_recall_notice": True},
                    {"recall_notice_count": 2, "has_recall_notice": True},
                    {"recall_notice_count": 2, "has_recall_notice": True},
                ]
            )
            fake_t2 = [200.0]

            def _tick2():
                fake_t2[0] += 1.6
                return fake_t2[0]

            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=msgs_present), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.features.chat.messages.time.time", side_effect=_tick2), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""):
                res2 = dchat.recall_message_in_open_chat(cdp2, "示例好友", target_query="last_me", dry_run=False)
            self.assertFalse(res2["ok"])
            self.assertFalse(res2["recalled"])
            self.assertTrue(res2["target_still_present"])

    def test_transient_collect_messages_failure_never_misjudged_as_disappeared_exit_6(self):
        """
        Scenario 2: collect_chat_messages returns {"ok": False} during post-click polling ->
        MUST NOT treat empty/unreadable response as still_there=False! Returns ok=False, recalled=False, exit 6.
        """
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._init_live_env(Path(td))
            before_ok = {
                "ok": True,
                "chat": "示例好友",
                "messages": [
                    {"box_idx": 0, "msg_id": "7000000000000000311", "sender": "我", "is_from_me": True, "text": "读取抖动消息"},
                ],
            }
            poll_seq = iter([
                before_ok,
                {"ok": False, "error": "message_list_not_found"},
                {"ok": False, "error": "message_list_not_found"},
                {"ok": False, "error": "message_list_not_found"},
            ])
            cdp = self._make_recall_cdp(
                notice_results=[
                    {"recall_notice_count": 0, "has_recall_notice": False},
                    {"recall_notice_count": 1, "has_recall_notice": True},
                    {"recall_notice_count": 1, "has_recall_notice": True},
                ]
            )
            fake_t = [300.0]

            def _tick():
                fake_t[0] += 1.6
                return fake_t[0]

            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", side_effect=lambda *_a, **_kw: next(poll_seq, {"ok": False, "error": "message_list_not_found"})), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.features.chat.messages.time.time", side_effect=_tick), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out, code = dchat.run_chat_recall(
                    "示例好友",
                    target_query="last_me",
                    send=True,
                    task_id="t_rc_unreadable",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out["ok"])
            self.assertFalse(out["recalled"])
            self.assertFalse(out["verified"])
            self.assertTrue(out["dispatched"])
            self.assertEqual(out["error"], "recall_verify_messages_unreadable")
            self.assertEqual(out["ledger_status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)

    def test_genuine_target_disappearance_and_in_place_is_recalled_confirm_exit_0(self):
        """
        Scenario 3:
          - 3a: Target disappears from after_msgs (ok=True) AND recall notice count increments (+1) -> CONFIRMED exit 0.
          - 3b: Target stays in after_msgs with is_recalled=True -> CONFIRMED exit 0.
          - 3c: Target without msg_id with duplicate text ('好的' x2 -> x1) -> ok=True, recalled=True.
        """
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._init_live_env(Path(td))

            # 3a: Disappears + notice increments 1 -> 2
            before_3a = {
                "ok": True,
                "chat": "示例好友",
                "messages": [
                    {"box_idx": 1, "msg_id": "7000000000000000311", "sender": "示例好友", "is_from_me": False, "text": "在吗"},
                    {"box_idx": 0, "msg_id": "7000000000000000312", "sender": "我", "is_from_me": True, "text": "发错啦"},
                ],
            }
            after_3a = {
                "ok": True,
                "chat": "示例好友",
                "messages": [
                    {"box_idx": 0, "msg_id": "7000000000000000311", "sender": "示例好友", "is_from_me": False, "text": "在吗"},
                ],
            }
            seq_3a = iter([before_3a, after_3a])
            cdp_3a = self._make_recall_cdp(
                notice_results=[
                    {"recall_notice_count": 1, "has_recall_notice": True},
                    {"recall_notice_count": 2, "has_recall_notice": True},
                ]
            )
            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", side_effect=lambda *_a, **_kw: next(seq_3a)), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"):
                out_3a, code_3a = dchat.run_chat_recall(
                    "示例好友",
                    target_query="last_me",
                    send=True,
                    task_id="t_rc_ok_3a",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_3a, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_3a, EXIT_OK)
            self.assertTrue(out_3a["ok"])
            self.assertTrue(out_3a["recalled"])
            self.assertTrue(out_3a["verified"])
            self.assertTrue(out_3a["recall_notice_incremented"])
            self.assertEqual(out_3a["recall_notice_count_before"], 1)
            self.assertEqual(out_3a["recall_notice_count_after"], 2)
            self.assertEqual(out_3a["ledger_status"], runtime_ledger.STATUS_CONFIRMED)
            self.assertEqual(out_3a["cid"], "7000000000000000312")

            # 3b: Same target_mid stays in list with is_recalled=True (Fiber in-place flip)
            before_3b = {
                "ok": True,
                "chat": "示例好友",
                "messages": [
                    {"box_idx": 0, "msg_id": "7000000000000000313", "sender": "我", "is_from_me": True, "text": "原地撤回"},
                ],
            }
            after_3b = {
                "ok": True,
                "chat": "示例好友",
                "messages": [
                    {"box_idx": 0, "msg_id": "7000000000000000313", "sender": "我", "is_from_me": True, "text": "原地撤回", "is_recalled": True},
                ],
            }
            seq_3b = iter([before_3b, after_3b])
            cdp_3b = self._make_recall_cdp(
                notice_results=[
                    {"recall_notice_count": 0, "has_recall_notice": False},
                    {"recall_notice_count": 1, "has_recall_notice": True},
                ]
            )
            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", side_effect=lambda *_a, **_kw: next(seq_3b)), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""):
                res_3b = dchat.recall_message_in_open_chat(cdp_3b, "示例好友", target_query="last_me", dry_run=False)
            self.assertTrue(res_3b["ok"] and res_3b["recalled"] and res_3b["verified"])

            # 3c: No msg_id, duplicated self text ('好的' x2 -> x1) detects count decrease accurately
            before_3c = {
                "ok": True,
                "chat": "示例好友",
                "messages": [
                    {"box_idx": 1, "msg_id": "", "sender": "我", "is_from_me": True, "text": "好的"},
                    {"box_idx": 0, "msg_id": "", "sender": "我", "is_from_me": True, "text": "好的"},
                ],
            }
            after_3c = {
                "ok": True,
                "chat": "示例好友",
                "messages": [
                    {"box_idx": 0, "msg_id": "", "sender": "我", "is_from_me": True, "text": "好的"},
                ],
            }
            seq_3c = iter([before_3c, after_3c])
            cdp_3c = self._make_recall_cdp(
                notice_results=[
                    {"recall_notice_count": 0, "has_recall_notice": False},
                    {"recall_notice_count": 1, "has_recall_notice": True},
                ]
            )
            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", side_effect=lambda *_a, **_kw: next(seq_3c)), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""):
                res_3c = dchat.recall_message_in_open_chat(cdp_3c, "示例好友", target_query="last_me", dry_run=False)
            self.assertTrue(res_3c["ok"] and res_3c["recalled"] and res_3c["verified"])

            # 3d: resolve_chat_messages propagates is_recalled=True from chat_probe.js items
            resolved_rc = dchat.resolve_chat_messages(
                [{"box_idx": 0, "msg_id": "7000000000000000319", "sender_dom": "", "is_from_me": True, "is_recalled": True, "kind": "text", "text": "已撤回"}],
                chat_name="示例好友",
                is_group=False,
                limit=5,
            )
            self.assertTrue(resolved_rc["messages"][0].get("is_recalled"))

    def test_explicit_reject_toast_and_http_4xx_mark_failed_definite_exit_4(self):
        """
        Scenario 4:
          - 4a: Visible reject Toast ('超过2分钟无法撤回') -> FAILED_DEFINITE, exit 4, recalled=False, rejected=True.
          - 4b: Recall XHR HTTP 403 / non-zero status_code -> FAILED_DEFINITE, exit 4, recalled=False, rejected=True.
        """
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._init_live_env(Path(td))
            msgs = {
                "ok": True,
                "chat": "示例好友",
                "messages": [
                    {"box_idx": 0, "msg_id": "7000000000000000314", "sender": "我", "is_from_me": True, "text": "超时消息"},
                ],
            }

            # 4a: Explicit reject Toast
            cdp_toast = self._make_recall_cdp(
                notice_results=[
                    {"recall_notice_count": 0, "has_recall_notice": False},
                    {"recall_notice_count": 0, "has_recall_notice": False},
                ]
            )
            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=msgs), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value="超过2分钟无法撤回"), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out_t, code_t = dchat.run_chat_recall(
                    "示例好友",
                    target_query="last_me",
                    send=True,
                    task_id="t_rc_rej_toast",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_toast, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_t, EXIT_FAILED_DEFINITE)
            self.assertFalse(out_t["ok"])
            self.assertFalse(out_t["recalled"])
            self.assertTrue(out_t["rejected"])
            self.assertEqual(out_t["ledger_status"], runtime_ledger.STATUS_FAILED_DEFINITE)
            self.assertIn("超过2分钟无法撤回", out_t["toast_text"])

            # 4b: Explicit JSON non-zero status_code XHR rejection
            xhr_events = [
                {"method": "Network.requestWillBeSent", "params": {"requestId": "req_rc_1", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/recall"}}},
                {"method": "Network.responseReceived", "params": {"requestId": "req_rc_1", "response": {"status": 200, "url": "https://imapi.douyin.com/v1/message/recall", "headers": {"content-type": "application/json"}}}},
                {"method": "Network.loadingFinished", "params": {"requestId": "req_rc_1"}},
            ]
            cdp_xhr = self._make_recall_cdp(
                notice_results=[
                    {"recall_notice_count": 0, "has_recall_notice": False},
                    {"recall_notice_count": 0, "has_recall_notice": False},
                ],
                emit_events_on_click=xhr_events,
            )
            cdp_xhr.mock_bodies = {
                "req_rc_1": {"body": json.dumps({"status_code": 7001, "status_msg": "无法撤回"}), "base64Encoded": False}
            }
            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=msgs), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out_x, code_x = dchat.run_chat_recall(
                    "示例好友",
                    target_query="last_me",
                    send=True,
                    task_id="t_rc_rej_xhr",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_xhr, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_x, EXIT_FAILED_DEFINITE)
            self.assertFalse(out_x["ok"])
            self.assertFalse(out_x["recalled"])
            self.assertTrue(out_x["rejected"])
            self.assertEqual(out_x["ledger_status"], runtime_ledger.STATUS_FAILED_DEFINITE)
            self.assertIn("recall_rejected_code_7001", out_x["error"])

            # 4c: Explicit HTTP 403 XHR rejection -> FAILED_DEFINITE exit 4
            xhr_403 = [
                {"method": "Network.requestWillBeSent", "params": {"requestId": "req_rc_403", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/recall"}}},
                {"method": "Network.responseReceived", "params": {"requestId": "req_rc_403", "response": {"status": 403, "url": "https://imapi.douyin.com/v1/message/recall"}}},
                {"method": "Network.loadingFinished", "params": {"requestId": "req_rc_403"}},
            ]
            cdp_403 = self._make_recall_cdp(
                notice_results=[
                    {"recall_notice_count": 0, "has_recall_notice": False},
                    {"recall_notice_count": 0, "has_recall_notice": False},
                ],
                emit_events_on_click=xhr_403,
            )
            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=msgs), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out_403, code_403 = dchat.run_chat_recall(
                    "示例好友",
                    target_query="last_me",
                    send=True,
                    task_id="t_rc_rej_403",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_403, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_403, EXIT_FAILED_DEFINITE)
            self.assertFalse(out_403["ok"])
            self.assertFalse(out_403["recalled"])
            self.assertTrue(out_403["rejected"])
            self.assertEqual(out_403["ledger_status"], runtime_ledger.STATUS_FAILED_DEFINITE)
            self.assertIn("recall_rejected_http_403", out_403["error"])

    def test_cli_chat_recall_forwards_task_id_prevents_misrecall_and_conservative_audit(self):
        """
        Scenario 5:
          - CLI `chat-recall` parses & forwards --task-id, --audit-retry, --max-attempts.
          - Re-running with same --task-id skips idempotently on CONFIRMED (zero CDP) and blocks on
            UNKNOWN_NEED_AUDIT (exit 6, zero CDP) so `--target last_me` NEVER recalls the previous normal message.
          - Conservative `_audit_remote` refuses blind release without explicit msg_id / cid, confirms
            disappeared/recalled targets, and pins retry to recorded cid when still present.
        """
        parser = self.ctl.build_parser()
        args = parser.parse_args([
            "chat-recall", "示例好友",
            "--target", "last_me",
            "--task-id", "t_cli_rc_1",
            "--audit-retry",
            "--max-attempts", "3",
            "--send",
        ])
        self.assertEqual(args.task_id, "t_cli_rc_1")
        self.assertTrue(args.audit_retry)
        self.assertEqual(args.max_attempts, 3)
        self.assertTrue(args.send)

        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._init_live_env(Path(td))
            connect_spy = mock.MagicMock(side_effect=AssertionError("must not open CDP on precheck skip/block"))

            # 1) Forwarding check via cmd_chat_recall
            run_spy = mock.MagicMock(return_value=({"ok": True, "recalled": True, "task_id": "t_cli_rc_1"}, EXIT_OK))
            buf_fwd = io.StringIO()
            with mock.patch("douyin_bot.features.chat.actions.run_chat_recall", run_spy), \
                 mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path), \
                 mock.patch("sys.stdout", buf_fwd):
                with self.assertRaises(SystemExit) as cm_fwd:
                    self.ctl.cmd_chat_recall(args)
            self.assertEqual(cm_fwd.exception.code, EXIT_OK)
            _, kw = run_spy.call_args
            self.assertEqual(kw["task_id"], "t_cli_rc_1")
            self.assertTrue(kw["audit_retry"])
            self.assertEqual(kw["max_attempts"], 3)

            # 2) Pre-existing CONFIRMED row -> CLI skips idempotently with exit 0 & ZERO CDP!
            runtime_ledger.claim("t_cli_done", "示例好友:last_me", "chat_recall", db_path=db_path)
            runtime_ledger.mark("t_cli_done", "示例好友:last_me", "chat_recall", runtime_ledger.STATUS_CONFIRMED, cid="7000000000000000315", db_path=db_path)
            buf_done = io.StringIO()
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path), \
                 mock.patch.object(self.ctl, "connect_chat_hydrated", connect_spy), \
                 mock.patch("sys.stdout", buf_done):
                with self.assertRaises(SystemExit) as cm_done:
                    self.ctl.cmd_chat_recall(parser.parse_args(["chat-recall", "示例好友", "--target", "last_me", "--task-id", "t_cli_done", "--send"]))
            self.assertEqual(cm_done.exception.code, EXIT_OK)
            out_done = json.loads(buf_done.getvalue())
            self.assertTrue(out_done["ok"] and out_done["skipped"])
            self.assertEqual(out_done["ledger_status"], runtime_ledger.STATUS_CONFIRMED)
            connect_spy.assert_not_called()

            # 3) Pre-existing UNKNOWN_NEED_AUDIT row without --audit-retry -> CLI blocks exit 6 & ZERO CDP!
            runtime_ledger.claim("t_cli_unk", "示例好友:last_me", "chat_recall", db_path=db_path)
            runtime_ledger.mark("t_cli_unk", "示例好友:last_me", "chat_recall", runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT, detail="prior_timeout", db_path=db_path)
            buf_unk = io.StringIO()
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path), \
                 mock.patch.object(self.ctl, "connect_chat_hydrated", connect_spy), \
                 mock.patch("sys.stdout", buf_unk):
                with self.assertRaises(SystemExit) as cm_unk:
                    self.ctl.cmd_chat_recall(parser.parse_args(["chat-recall", "示例好友", "--target", "last_me", "--task-id", "t_cli_unk", "--send"]))
            self.assertEqual(cm_unk.exception.code, EXIT_UNKNOWN_AUDIT)
            out_unk = json.loads(buf_unk.getvalue())
            self.assertFalse(out_unk["ok"])
            self.assertFalse(out_unk["recalled"])
            self.assertEqual(out_unk["ledger_status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)
            connect_spy.assert_not_called()

            # 4) Conservative _audit_remote: --target last_me WITHOUT recorded cid + --audit-retry MUST REFUSE (exit 6)!
            cdp_no_cid = _FakeCDP()
            recall_spy = mock.MagicMock(side_effect=AssertionError("must never blind-recall without explicit msg_id"))
            with mock.patch("douyin_bot.features.chat.actions.recall_message_in_open_chat", recall_spy), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}):
                out_nc, code_nc = dchat.run_chat_recall(
                    "示例好友",
                    target_query="last_me",
                    send=True,
                    task_id="t_cli_unk",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_no_cid, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_nc, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out_nc["ok"])
            self.assertEqual(out_nc["error"], "audit_inconclusive_missing_explicit_msg_id")
            recall_spy.assert_not_called()

            # 5) Conservative _audit_remote: recorded cid present in chat -> pins retry to THAT cid (never newer msg!)
            runtime_ledger.claim("t_audit_pin", "示例好友:last_me", "chat_recall", db_path=db_path)
            runtime_ledger.mark("t_audit_pin", "示例好友:last_me", "chat_recall", runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT, cid="7000000000000000320", db_path=db_path)
            audit_msgs_present = {
                "ok": True,
                "chat": "示例好友",
                "messages": [
                    {"box_idx": 1, "msg_id": "7000000000000000320", "sender": "我", "is_from_me": True, "text": "旧目标消息"},
                    {"box_idx": 0, "msg_id": "7000000000000000321", "sender": "我", "is_from_me": True, "text": "后来发的新消息"},
                ],
            }
            seen_recall_targets = []

            def _fake_recall(_cdp, chat_name, target_query="last_me", dry_run=True):
                seen_recall_targets.append(target_query)
                return {
                    "ok": True, "dry_run": False, "dispatched": True, "recalled": True, "verified": True,
                    "rejected": False, "target_mid": "7000000000000000320", "target_msg_id": "7000000000000000320",
                }

            with mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value=audit_msgs_present), \
                 mock.patch("douyin_bot.features.chat.actions.recall_message_in_open_chat", side_effect=_fake_recall), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"):
                out_pin, code_pin = dchat.run_chat_recall(
                    "示例好友",
                    target_query="last_me",
                    send=True,
                    task_id="t_audit_pin",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (_FakeCDP(), {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_pin, EXIT_OK)
            self.assertTrue(out_pin["ok"] and out_pin["recalled"])
            self.assertEqual(seen_recall_targets, ["7000000000000000320"])  # Pinned to cid, NOT "last_me"!

            # 6) Conservative _audit_remote: explicit msg_id already gone in small chat (<30 msgs) -> CONFIRMED exit 0
            runtime_ledger.claim("t_audit_gone", "示例好友:7000000000000000322", "chat_recall", db_path=db_path)
            runtime_ledger.mark("t_audit_gone", "示例好友:7000000000000000322", "chat_recall", runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT, db_path=db_path)
            audit_msgs_gone = {
                "ok": True,
                "chat": "示例好友",
                "total_dom_boxes": 2,
                "messages": [
                    {"box_idx": 1, "msg_id": "7000000000000000321", "sender": "示例好友", "is_from_me": False, "text": "旧消息"},
                    {"box_idx": 0, "msg_id": "7000000000000000323", "sender": "示例好友", "is_from_me": False, "text": "新消息"},
                ],
            }
            with mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value=audit_msgs_gone), \
                 mock.patch("douyin_bot.features.chat.actions.recall_message_in_open_chat", side_effect=AssertionError("must not click when already gone")), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}):
                out_g, code_g = dchat.run_chat_recall(
                    "示例好友",
                    target_query="7000000000000000322",
                    send=True,
                    task_id="t_audit_gone",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (_FakeCDP(), {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_g, EXIT_OK)
            self.assertTrue(out_g["ok"] and out_g["skipped"])
            self.assertEqual(out_g["ledger_status"], runtime_ledger.STATUS_CONFIRMED)

            # 7) Conservative _audit_remote: explicit msg_id missing from full 30-msg window where ALL msgs are newer -> exit 6!
            runtime_ledger.claim("t_audit_old", "示例好友:7000000000000000300", "chat_recall", db_path=db_path)
            runtime_ledger.mark("t_audit_old", "示例好友:7000000000000000300", "chat_recall", runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT, db_path=db_path)
            newer_30 = {
                "ok": True,
                "chat": "示例好友",
                "total_dom_boxes": 35,
                "messages": [
                    {"box_idx": 29 - i, "msg_id": str(7000000000000000400 + i), "sender": "示例好友", "is_from_me": False, "text": f"m{i}"}
                    for i in range(30)
                ],
            }
            with mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value=newer_30), \
                 mock.patch("douyin_bot.features.chat.actions.recall_message_in_open_chat", side_effect=AssertionError("must not click on inconclusive window")), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}):
                out_old, code_old = dchat.run_chat_recall(
                    "示例好友",
                    target_query="7000000000000000300",
                    send=True,
                    task_id="t_audit_old",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (_FakeCDP(), {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_old, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out_old["ok"])
            self.assertEqual(out_old["error"], "audit_inconclusive_target_outside_window")

            # 8) Conservative _audit_remote: target_mid marked is_recalled=True -> CONFIRMED exit 0
            runtime_ledger.claim("t_audit_rec", "示例好友:7000000000000000325", "chat_recall", db_path=db_path)
            runtime_ledger.mark("t_audit_rec", "示例好友:7000000000000000325", "chat_recall", runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT, db_path=db_path)
            audit_msgs_rec = {
                "ok": True,
                "chat": "示例好友",
                "messages": [
                    {"box_idx": 0, "msg_id": "7000000000000000325", "sender": "我", "is_from_me": True, "text": "已撤回", "is_recalled": True},
                ],
            }
            with mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value=audit_msgs_rec), \
                 mock.patch("douyin_bot.features.chat.actions.recall_message_in_open_chat", side_effect=AssertionError("must not click when is_recalled=True")), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}):
                out_rec, code_rec = dchat.run_chat_recall(
                    "示例好友",
                    target_query="7000000000000000325",
                    send=True,
                    task_id="t_audit_rec",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (_FakeCDP(), {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_rec, EXIT_OK)
            self.assertTrue(out_rec["ok"] and out_rec["skipped"])
            self.assertEqual(out_rec["ledger_status"], runtime_ledger.STATUS_CONFIRMED)

            # 9) Conservative _audit_remote: collect_chat_messages fails -> fail closed exit 6
            runtime_ledger.claim("t_audit_err", "示例好友:7000000000000000326", "chat_recall", db_path=db_path)
            runtime_ledger.mark("t_audit_err", "示例好友:7000000000000000326", "chat_recall", runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT, db_path=db_path)
            with mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value={"ok": False, "error": "read_err"}), \
                 mock.patch("douyin_bot.features.chat.actions.recall_message_in_open_chat", side_effect=AssertionError("must not click when audit read fails")), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}):
                out_ae, code_ae = dchat.run_chat_recall(
                    "示例好友",
                    target_query="7000000000000000326",
                    send=True,
                    task_id="t_audit_err",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (_FakeCDP(), {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_ae, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out_ae["ok"])
            self.assertEqual(out_ae["error"], "read_err")


class TestIssue17ChatAuditRetryFailClosedAndTimeBounded(unittest.TestCase):
    """Issue #17: Fail-closed, modality-aware, time-bounded --audit-retry for text, image, and image_text."""

    def _setup_env(self, td: Path, chat_name: str = "示例好友"):
        td.mkdir(parents=True, exist_ok=True)
        db_path = td / "state.db"
        env_path = td / "send.env"
        _init_temp_state_db(db_path)
        runtime_ledger.init_schema(db_path)
        env_path.write_text("DOUYIN_BOT_ALLOW_SEND=1\nSEESTARS_ALLOW_SEND=1\n", encoding="utf-8")
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("INSERT OR IGNORE INTO allowed_chats(chat_name, note) VALUES(?, 'test')", (chat_name,))
            con.commit()
        finally:
            con.close()
        return db_path, env_path

    def _seed_unknown_row(
        self,
        db_path: Path,
        task_id: str,
        chat_name: str,
        *,
        attempt_epoch: float,
        detail: str = "prior_timeout",
        cid: str | None = None,
    ) -> None:
        import datetime as _dt

        runtime_ledger.claim(task_id, chat_name, "chat_send", db_path=db_path)
        runtime_ledger.mark(
            task_id,
            chat_name,
            "chat_send",
            runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT,
            cid=cid,
            detail=detail,
            db_path=db_path,
        )
        utc_str = _dt.datetime.fromtimestamp(attempt_epoch, tz=_dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        con = sqlite3.connect(str(db_path))
        try:
            con.execute(
                "UPDATE douyin_actions SET created_at=?, updated_at=? WHERE task_id=? AND aweme_id=? AND action_type='chat_send'",
                (utc_str, utc_str, task_id, chat_name),
            )
            con.commit()
        finally:
            con.close()

    def _make_retry_text_cdp(self, sent_text: str = "好的", msg_id: str = "7000000000000001099"):
        sent_enter = [False]
        snap_before = {
            "ok": True,
            "total_boxes": 2,
            "baseline_tail_msg_key": "7000000000000001000",
            "baseline_self_count": 1,
            "baseline_error_icon_count": 0,
            "tail_msg": {"server_id": "7000000000000001000", "is_from_me": False, "kind": "text", "text": "在吗"},
        }
        snap_after = {
            "ok": True,
            "total_boxes": 3,
            "baseline_tail_msg_key": msg_id,
            "baseline_self_count": 2,
            "baseline_error_icon_count": 0,
            "tail_msg": {
                "server_id": msg_id,
                "is_from_me": True,
                "is_delivered": True,
                "flight_status": 4,
                "has_failed_icon": False,
                "kind": "text",
                "text": sent_text,
            },
        }

        def _js(target, args=None):
            if target == "chat_probe.js" and isinstance(args, dict) and args.get("action") == "snapshot_baseline":
                return snap_after if sent_enter[0] else snap_before
            if target == "composer.js":
                cleared = sent_enter[0]
                return {
                    "ok": True,
                    "found": True,
                    "focused": True,
                    "engine": "slate",
                    "center": {"x": 500.0, "y": 670.0},
                    "rect": {"x": 320, "y": 650, "width": 800, "height": 40},
                    "clean_text": "" if cleared else sent_text,
                    "composer_cleared": cleared,
                }
            return None

        cdp = _FakeCDP(
            eval_side_effects=[_js] * 40,
            call_responses={"Network.getResponseBody": {"body": '{"status_code":0}', "base64Encoded": False}},
        )
        orig_call = cdp.call

        def _call(method, params=None, **kwargs):
            if method == "Input.dispatchKeyEvent" and (params or {}).get("type") == "keyUp" and (params or {}).get("key") == "Enter":
                sent_enter[0] = True
                cdp.events.extend([
                    {"method": "Network.requestWillBeSent", "params": {"requestId": "im_retry_1", "request": {"url": "https://imapi.douyin.com/v1/message/send", "method": "POST"}}},
                    {"method": "Network.responseReceived", "params": {"requestId": "im_retry_1", "response": {"url": "https://imapi.douyin.com/v1/message/send", "status": 200, "mimeType": "application/json"}}},
                    {"method": "Network.loadingFinished", "params": {"requestId": "im_retry_1"}},
                ])
            return orig_call(method, params, **kwargs)

        cdp.call = _call
        return cdp

    def test_timestamp_parser_utc_local_iso_and_epoch_variants(self):
        from douyin_bot.features.chat.actions import _parse_timestamp_epoch

        base = 1766304000.0  # 2025-12-21 08:00:00 UTC
        self.assertAlmostEqual(_parse_timestamp_epoch("2025-12-21 08:00:00", naive_is_utc=True), base, places=2)
        self.assertAlmostEqual(_parse_timestamp_epoch("2025-12-21T08:00:00Z", naive_is_utc=False), base, places=2)
        self.assertAlmostEqual(_parse_timestamp_epoch("2025-12-21T16:00:00+08:00", naive_is_utc=False), base, places=2)
        self.assertAlmostEqual(_parse_timestamp_epoch("2025-12-21T16:00:00+0800", naive_is_utc=False), base, places=2)
        self.assertAlmostEqual(_parse_timestamp_epoch(int(base), naive_is_utc=False), base, places=2)
        self.assertAlmostEqual(_parse_timestamp_epoch(int(base * 1000), naive_is_utc=False), base, places=2)
        self.assertAlmostEqual(_parse_timestamp_epoch(str(int(base * 1000)), naive_is_utc=False), base, places=2)
        # Round-trip local format_chat_timestamp -> _parse_timestamp_epoch(naive_is_utc=False)
        local_str = dchat.format_chat_timestamp(base)
        self.assertAlmostEqual(_parse_timestamp_epoch(local_str, naive_is_utc=False), base, places=2)
        # Unreliable relative / partial DOM labels MUST return None
        for bad in ("", None, True, 0, "14:22", "昨天 14:22", "刚刚", "3分钟前", "2025-12-21 16:00"):
            self.assertIsNone(_parse_timestamp_epoch(bad, naive_is_utc=False), msg=f"expected None for {bad!r}")

    def test_pure_image_audit_confirmed_in_window_skips_without_resending(self):
        """Scenario 1: pure image delivered within ledger time window -> CONFIRMED, exit 0, zero re-upload."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path, env_path = self._setup_env(root)
            img = root / "photo.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"A" * 32)
            base_epoch = 1766304000.0
            self._seed_unknown_row(db_path, "t_i17_img_ok", "示例好友", attempt_epoch=base_epoch, detail="image_delivery_unverified")

            recent_msgs = {
                "ok": True,
                "total_dom_boxes": 2,
                "messages": [
                    {"box_idx": 1, "msg_id": "7000000000000001001", "is_from_me": False, "kind": "text", "text": "发图看看", "time": dchat.format_chat_timestamp(base_epoch - 60)},
                    {"box_idx": 0, "msg_id": "7000000000000001002", "is_from_me": True, "kind": "image", "text": "", "time": dchat.format_chat_timestamp(base_epoch + 3)},
                ],
            }
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "示例好友"}
            cdp = _FakeCDP()
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value=recent_msgs), \
                 mock.patch("douyin_bot.features.chat.actions.send_chat_image", side_effect=AssertionError("must not resend confirmed image")):
                out, code = dchat.send_chat_message(
                    "示例好友",
                    image_path=str(img),
                    send=True,
                    task_id="t_i17_img_ok",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code, EXIT_OK)
            self.assertTrue(out["ok"] and out["skipped"])
            self.assertFalse(out["sent"])
            self.assertEqual(out["ledger_status"], runtime_ledger.STATUS_CONFIRMED)
            self.assertEqual(out["cid"], "7000000000000001002")
            row = runtime_ledger.get_action("t_i17_img_ok", "示例好友", "chat_send", db_path=db_path)
            self.assertEqual(row["status"], runtime_ledger.STATUS_CONFIRMED)
            self.assertEqual(row["cid"], "7000000000000001002")

            # Also verify msg_type=27 fallback + 15s clock skew tolerance (base_epoch - 8s)
            self._seed_unknown_row(db_path, "t_i17_img_skew", "示例好友", attempt_epoch=base_epoch, detail="image_delivery_unverified")
            skew_msgs = {
                "ok": True,
                "total_dom_boxes": 1,
                "messages": [
                    {"box_idx": 0, "msg_id": "7000000000000001003", "is_from_me": True, "kind": "", "msg_type": 27, "text": "", "created_at": int((base_epoch - 8) * 1000)},
                ],
            }
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value=skew_msgs), \
                 mock.patch("douyin_bot.features.chat.actions.send_chat_image", side_effect=AssertionError("must not resend confirmed image")):
                out_s, code_s = dchat.send_chat_message(
                    "示例好友",
                    image_path=str(img),
                    send=True,
                    task_id="t_i17_img_skew",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (_FakeCDP(), {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_s, EXIT_OK)
            self.assertTrue(out_s["ok"] and out_s["skipped"])
            self.assertEqual(out_s["cid"], "7000000000000001003")

    def test_pure_image_without_reliable_timestamps_or_coverage_refuses_release_exit_6(self):
        """Scenario 2: pure image lacking reliable timestamps / pre-window anchor -> exit 6, zero re-upload."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path, env_path = self._setup_env(root)
            img = root / "photo.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"B" * 32)
            base_epoch = 1766304000.0
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "示例好友"}

            cases = [
                ("relative_dom_time_only", {"ok": True, "total_dom_boxes": 1, "messages": [{"box_idx": 0, "msg_id": "7000000000000001010", "is_from_me": False, "kind": "text", "text": "发图看看", "time": "14:22"}]}),
                ("untimestamped_own_image", {"ok": True, "total_dom_boxes": 1, "messages": [{"box_idx": 0, "msg_id": "7000000000000001011", "is_from_me": True, "kind": "image", "text": "", "time": ""}]}),
                ("empty_messages", {"ok": True, "total_dom_boxes": 0, "messages": []}),
                ("no_pre_window_anchor", {"ok": True, "total_dom_boxes": 2, "messages": [{"box_idx": 0, "msg_id": "7000000000000001012", "is_from_me": False, "kind": "text", "text": "新消息", "time": dchat.format_chat_timestamp(base_epoch + 5)}]}),
            ]
            for label, recent_msgs in cases:
                tid = f"t_i17_img_inc_{label}"
                self._seed_unknown_row(db_path, tid, "示例好友", attempt_epoch=base_epoch, detail="image_delivery_unverified")
                cdp = _FakeCDP()
                with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                     mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value=recent_msgs), \
                     mock.patch("douyin_bot.features.chat.actions.send_chat_image", side_effect=AssertionError(f"must not resend image on {label}")):
                    out, code = dchat.send_chat_message(
                        "示例好友",
                        image_path=str(img),
                        send=True,
                        task_id=tid,
                        audit_retry=True,
                        db_path=db_path,
                        send_env_file=env_path,
                        connect_chat_fn=lambda **_kw: (cdp, {"created": False}),
                        health_check_fn=lambda _c: fake_health,
                        ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                    )
                self.assertEqual(code, EXIT_UNKNOWN_AUDIT, msg=label)
                self.assertFalse(out["ok"], msg=label)
                self.assertFalse(out["sent"], msg=label)
                self.assertEqual(out["ledger_status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT, msg=label)
                row = runtime_ledger.get_action(tid, "示例好友", "chat_send", db_path=db_path)
                self.assertEqual(row["status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT, msg=label)

    def test_partial_image_text_never_resends_duplicate_image_and_exits_6(self):
        """Scenario 3: image_text with image_confirmed_text_unverified MUST NEVER release & re-send Phase A image."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path, env_path = self._setup_env(root)
            img = root / "card.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"C" * 32)
            base_epoch = 1766304000.0
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "示例好友"}

            # 3a) Text NOT present in window (even with a 3-day-old historical matching text!) -> exit 6, zero image resend!
            self._seed_unknown_row(
                db_path,
                "t_i17_partial_block",
                "示例好友",
                attempt_epoch=base_epoch,
                detail="image_confirmed_text_unverified:chat_send_unverified",
            )
            recent_without_new_text = {
                "ok": True,
                "total_dom_boxes": 2,
                "messages": [
                    {"box_idx": 1, "msg_id": "7000000000000001020", "is_from_me": True, "kind": "text", "text": "附言文案", "time": dchat.format_chat_timestamp(base_epoch - 3 * 86400)},
                    {"box_idx": 0, "msg_id": "7000000000000001021", "is_from_me": True, "kind": "image", "text": "", "time": dchat.format_chat_timestamp(base_epoch + 1)},
                ],
            }
            cdp = _FakeCDP()
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value=recent_without_new_text), \
                 mock.patch("douyin_bot.features.chat.actions.send_chat_image", side_effect=AssertionError("must NEVER re-upload image on partial image_text")):
                out, code = dchat.send_chat_message(
                    "示例好友",
                    text="附言文案",
                    image_path=str(img),
                    send=True,
                    task_id="t_i17_partial_block",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out["ok"] or out["sent"])
            self.assertEqual(out["error"], "audit_inconclusive_partial_image_text")
            self.assertIn("image_confirmed_text_unverified", out["audit"]["detail"])
            self.assertEqual(cdp.calls, [])
            row = runtime_ledger.get_action("t_i17_partial_block", "示例好友", "chat_send", db_path=db_path)
            self.assertEqual(row["status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)

            # 3b) Text ALSO landed in window -> CONFIRMED exit 0 without re-uploading image!
            self._seed_unknown_row(
                db_path,
                "t_i17_partial_landed",
                "示例好友",
                attempt_epoch=base_epoch,
                detail="image_confirmed_text_unverified:chat_send_unverified",
            )
            recent_with_text = {
                "ok": True,
                "total_dom_boxes": 2,
                "messages": [
                    {"box_idx": 1, "msg_id": "7000000000000001022", "is_from_me": True, "kind": "image", "text": "", "time": dchat.format_chat_timestamp(base_epoch + 1)},
                    {"box_idx": 0, "msg_id": "7000000000000001023", "is_from_me": True, "kind": "text", "text": "附言文案", "time": dchat.format_chat_timestamp(base_epoch + 4)},
                ],
            }
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value=recent_with_text), \
                 mock.patch("douyin_bot.features.chat.actions.send_chat_image", side_effect=AssertionError("must not resend image")):
                out2, code2 = dchat.send_chat_message(
                    "示例好友",
                    text="附言文案",
                    image_path=str(img),
                    send=True,
                    task_id="t_i17_partial_landed",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (_FakeCDP(), {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code2, EXIT_OK)
            self.assertTrue(out2["ok"] and out2["skipped"])
            self.assertEqual(out2["ledger_status"], runtime_ledger.STATUS_CONFIRMED)

            # 3c) image_text Phase A timeout (detail="image_delivery_unverified") where image ACTUALLY landed without text ->
            # MUST NOT return absent: True (would re-upload duplicate image!), returns exit 6!
            self._seed_unknown_row(db_path, "t_i17_phase_a_img_only", "示例好友", attempt_epoch=base_epoch, detail="image_delivery_unverified")
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value=recent_without_new_text), \
                 mock.patch("douyin_bot.features.chat.actions.send_chat_image", side_effect=AssertionError("must not re-upload landed image")):
                out3, code3 = dchat.send_chat_message(
                    "示例好友",
                    text="附言文案",
                    image_path=str(img),
                    send=True,
                    task_id="t_i17_phase_a_img_only",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (_FakeCDP(), {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code3, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out3["ok"] or out3["sent"])
            self.assertEqual(out3["error"], "audit_inconclusive_partial_image_text")
            self.assertEqual(runtime_ledger.get_action("t_i17_phase_a_img_only", "示例好友", "chat_send", db_path=db_path)["status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)

    def test_open_or_read_failure_during_audit_retry_fails_closed_exit_6(self):
        """Scenario 4: ensure_conversation_open or collect_chat_messages failure MUST exit 6 & keep UNKNOWN_NEED_AUDIT."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path, env_path = self._setup_env(root)
            base_epoch = 1766304000.0
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "示例好友"}

            # 4a) ensure_conversation_open returns ok=False
            self._seed_unknown_row(db_path, "t_i17_open_fail", "示例好友", attempt_epoch=base_epoch)
            cdp_open = _FakeCDP()
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}):
                out_open, code_open = dchat.send_chat_message(
                    "示例好友",
                    text="好的",
                    send=True,
                    task_id="t_i17_open_fail",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_open, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: {"ok": False},
                )
            self.assertEqual(code_open, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out_open["ok"] or out_open["sent"])
            self.assertEqual(out_open["error"], "audit_chat_read_failed")
            self.assertEqual(cdp_open.calls, [])
            self.assertEqual(runtime_ledger.get_action("t_i17_open_fail", "示例好友", "chat_send", db_path=db_path)["status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)

            # 4b) collect_chat_messages returns ok=False
            self._seed_unknown_row(db_path, "t_i17_read_fail", "示例好友", attempt_epoch=base_epoch)
            cdp_read = _FakeCDP()
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value={"ok": False, "error": "message_list_not_found"}):
                out_read, code_read = dchat.send_chat_message(
                    "示例好友",
                    text="好的",
                    send=True,
                    task_id="t_i17_read_fail",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_read, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_read, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out_read["ok"] or out_read["sent"])
            self.assertEqual(out_read["error"], "audit_chat_read_failed")
            self.assertEqual(cdp_read.calls, [])
            self.assertEqual(runtime_ledger.get_action("t_i17_read_fail", "示例好友", "chat_send", db_path=db_path)["status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)

    def test_historical_same_text_before_ledger_time_never_false_confirms_and_releases_for_retry(self):
        """Scenario 5: a 3-day-old '好的' MUST NOT falsely confirm; with full coverage it releases and retries."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path, env_path = self._setup_env(root)
            base_epoch = 1766304000.0
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "示例好友"}

            # 5a) Reliable 3-day-old matching text + no matching text in window -> releases and retries send!
            self._seed_unknown_row(db_path, "t_i17_hist_retry", "示例好友", attempt_epoch=base_epoch)
            recent_hist = {
                "ok": True,
                "total_dom_boxes": 2,
                "messages": [
                    {"box_idx": 1, "msg_id": "7000000000000001050", "is_from_me": True, "kind": "text", "text": "好的", "time": dchat.format_chat_timestamp(base_epoch - 3 * 86400)},
                    {"box_idx": 0, "msg_id": "7000000000000001051", "is_from_me": False, "kind": "text", "text": "在吗", "time": dchat.format_chat_timestamp(base_epoch - 30)},
                ],
            }
            retry_cdp = self._make_retry_text_cdp(sent_text="好的", msg_id="7000000000000001052")
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value=recent_hist), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""), \
                 mock.patch("douyin_bot.features.chat.actions.time.sleep", return_value=None):
                out, code = dchat.send_chat_message(
                    "示例好友",
                    text="好的",
                    send=True,
                    task_id="t_i17_hist_retry",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (retry_cdp, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code, EXIT_OK)
            self.assertTrue(out["ok"] and out["sent"])
            self.assertFalse(out.get("skipped", False))
            self.assertEqual(out["cid"], "7000000000000001052")
            row = runtime_ledger.get_action("t_i17_hist_retry", "示例好友", "chat_send", db_path=db_path)
            self.assertEqual(row["status"], runtime_ledger.STATUS_CONFIRMED)
            self.assertEqual(row["attempt_count"], 2)

            # 5b) Same text WITHOUT reliable timestamp ("昨天 12:00") -> neither false-CONFIRMED nor blindly released (exit 6)
            self._seed_unknown_row(db_path, "t_i17_hist_nots", "示例好友", attempt_epoch=base_epoch)
            recent_nots = {
                "ok": True,
                "total_dom_boxes": 1,
                "messages": [
                    {"box_idx": 0, "msg_id": "7000000000000001053", "is_from_me": True, "kind": "text", "text": "好的", "time": "昨天 12:00"},
                ],
            }
            cdp_nots = _FakeCDP()
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value=recent_nots):
                out_n, code_n = dchat.send_chat_message(
                    "示例好友",
                    text="好的",
                    send=True,
                    task_id="t_i17_hist_nots",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_nots, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_n, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out_n["ok"] or out_n["sent"])
            self.assertEqual(cdp_nots.calls, [])
            self.assertEqual(runtime_ledger.get_action("t_i17_hist_nots", "示例好友", "chat_send", db_path=db_path)["status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)

    def test_new_same_text_within_ledger_window_confirms_with_zero_duplicate_send(self):
        """Scenario 6: new matching text inside [created_at - 15s, +inf) -> CONFIRMED, exit 0, zero resend."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path, env_path = self._setup_env(root)
            base_epoch = 1766304000.0
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "示例好友"}
            self._seed_unknown_row(db_path, "t_i17_txt_ok", "示例好友", attempt_epoch=base_epoch)

            recent_new = {
                "ok": True,
                "total_dom_boxes": 2,
                "messages": [
                    {"box_idx": 1, "msg_id": "7000000000000001060", "is_from_me": False, "kind": "text", "text": "好的", "time": dchat.format_chat_timestamp(base_epoch + 1)},
                    {"box_idx": 0, "msg_id": "7000000000000001061", "is_from_me": True, "kind": "text", "text": " 好的\u200b ", "time": dchat.format_chat_timestamp(base_epoch + 4)},
                ],
            }
            cdp = _FakeCDP()
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value=recent_new):
                out, code = dchat.send_chat_message(
                    "示例好友",
                    text="好的",
                    send=True,
                    task_id="t_i17_txt_ok",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code, EXIT_OK)
            self.assertTrue(out["ok"] and out["skipped"])
            self.assertFalse(out["sent"])
            self.assertEqual(out["ledger_status"], runtime_ledger.STATUS_CONFIRMED)
            self.assertEqual(out["cid"], "7000000000000001061")
            self.assertEqual(cdp.calls, [])
            row = runtime_ledger.get_action("t_i17_txt_ok", "示例好友", "chat_send", db_path=db_path)
            self.assertEqual(row["status"], runtime_ledger.STATUS_CONFIRMED)
            self.assertEqual(row["attempt_count"], 1)

    def test_truncated_15_message_window_fails_closed_exit_6(self):
        """Truncated audit window (15 newer messages >= window_start) MUST return audit_inconclusive (exit 6)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path, env_path = self._setup_env(root)
            base_epoch = 1766304000.0
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "示例好友"}
            self._seed_unknown_row(db_path, "t_i17_trunc", "示例好友", attempt_epoch=base_epoch)

            newer_15 = [
                {
                    "box_idx": 14 - i,
                    "msg_id": f"70000000000000010{70 + i:02d}",
                    "is_from_me": False,
                    "kind": "text",
                    "text": f"后续刷屏消息{i}",
                    "time": dchat.format_chat_timestamp(base_epoch + 10 + i),
                }
                for i in range(15)
            ]
            cdp = _FakeCDP()
            with mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.features.chat.actions.collect_chat_messages", return_value={"ok": True, "total_dom_boxes": 25, "messages": newer_15}):
                out, code = dchat.send_chat_message(
                    "示例好友",
                    text="好的",
                    send=True,
                    task_id="t_i17_trunc",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp, {"created": False}),
                    health_check_fn=lambda _c: fake_health,
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out["ok"] or out["sent"])
            self.assertEqual(out["error"], "audit_inconclusive")
            self.assertIn("window_truncated", out["audit"]["detail"])
            self.assertEqual(cdp.calls, [])
            self.assertEqual(runtime_ledger.get_action("t_i17_trunc", "示例好友", "chat_send", db_path=db_path)["status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)


class TestIssue22ChatReactVerificationAndIdempotency(unittest.TestCase):
    """Issue #22 regressions: remove http_ok-is-None false positive, badge delta baseline, XHR failed/in-flight isolation, UNKNOWN_NEED_AUDIT(6), conservative audit, and CLI --task-id."""

    @classmethod
    def setUpClass(cls):
        cls.ctl = _load_douyin_ctl_module()

    def _init_live_env(self, td: Path, chat_name: str = "示例好友"):
        db_path = td / "state.db"
        env_path = td / "send.env"
        _init_temp_state_db(db_path)
        runtime_ledger.init_schema(db_path)
        env_path.write_text("DOUYIN_BOT_ALLOW_SEND=1\nSEESTARS_ALLOW_SEND=1\n", encoding="utf-8")
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("INSERT OR IGNORE INTO allowed_chats(chat_name, note) VALUES(?, 'test')", (chat_name,))
            con.commit()
        finally:
            con.close()
        return db_path, env_path

    @staticmethod
    def _fake_menu():
        return {
            "ok": True,
            "nonce": "treact123456",
            "buttons": [{"idx": 0, "label": "回复", "x": 200.0, "y": 200.0}],
            "emojis": [
                {"idx": 0, "label": "[赞]", "title": "[赞]", "x": 220.0, "y": 170.0},
                {"idx": 1, "label": "[爱心]", "title": "[爱心]", "x": 250.0, "y": 170.0},
            ],
            "toggle_button": None,
        }

    @staticmethod
    def _fake_msgs(mid: str = "7000000000000000810"):
        return {
            "ok": True,
            "chat": "示例好友",
            "messages": [
                {"box_idx": 0, "msg_id": mid, "sender": "示例好友", "is_from_me": False, "text": "周末愉快"},
            ],
        }

    @staticmethod
    def _fake_health():
        return {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "示例好友"}

    def _make_react_cdp(self, badge_results, emit_events_on_click=None, mock_bodies=None):
        """Build a _FakeCDP responding to _CHECK_POST_REACT_JS and emitting CDP Network events on click."""
        from douyin_bot.features.chat import messages as chat_messages

        badge_iter = iter(badge_results)
        last_badge = {"menu_open": False, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""}
        emitted = [False]

        def _js(target, args=None):
            nonlocal last_badge
            if target == chat_messages._CHECK_POST_REACT_JS:
                try:
                    last_badge = next(badge_iter)
                except StopIteration:
                    pass
                return last_badge
            if target == chat_messages._PROBE_CONTEXT_MENU_STATE_JS:
                return {"open": False, "neutral_pt": None}
            return None

        cdp = _FakeCDP(eval_side_effects=[_js] * 60)
        cdp.mock_bodies = dict(mock_bodies or {})
        orig_call = cdp.call

        def _call(method, params=None, **kwargs):
            if (
                emit_events_on_click
                and not emitted[0]
                and method == "Input.dispatchMouseEvent"
                and (params or {}).get("type") == "mouseReleased"
            ):
                emitted[0] = True
                cdp.events.extend(emit_events_on_click)
            if method == "Network.getResponseBody":
                rid = (params or {}).get("requestId")
                if rid in cdp.mock_bodies:
                    return cdp.mock_bodies[rid]
            return orig_call(method, params, **kwargs)

        cdp.call = _call
        return cdp

    def test_check_post_react_js_badge_baseline_and_delta_in_node_vm(self):
        """Node VM verification of _CHECK_POST_REACT_JS structured {menu_open, has_reaction_badge, badge_count, badge_text}."""
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        from douyin_bot.features.chat import messages as chat_messages

        js_src = chat_messages._CHECK_POST_REACT_JS
        harness = f"""
const vm = require('vm');
const fnSrc = {json.dumps(js_src)};

function makeEl(cfg) {{
  const el = {{
    tagName: (cfg.tag || 'DIV').toUpperCase(),
    className: cfg.cls || '',
    innerText: cfg.text || '',
    textContent: cfg.text || '',
    title: cfg.title || '',
    alt: cfg.alt || '',
    src: cfg.src || '',
    style: cfg.style || {{ display: 'block', visibility: 'visible', opacity: '1' }},
    children: [],
    _rect: cfg.rect || {{ left: 10, top: 10, right: 60, bottom: 34, x: 10, y: 10, width: 50, height: 24 }},
    getBoundingClientRect() {{ return this._rect; }},
    getAttribute(k) {{
      if (k === 'title') return this.title || null;
      if (k === 'alt') return this.alt || null;
      if (k === 'src') return this.src || null;
      if (k === 'aria-label') return cfg.ariaLabel || null;
      return null;
    }},
    contains(other) {{
      if (other === this) return true;
      return this.children.some(c => c.contains(other));
    }},
    querySelectorAll(sel) {{
      const out = [];
      const visit = (node) => {{
        for (const ch of node.children) {{
          if (sel === '*') {{
            out.push(ch);
          }} else if (sel === 'img') {{
            if (ch.tagName === 'IMG') out.push(ch);
          }} else if (sel.includes('property') || sel.includes('reaction')) {{
            if (/(property|reaction|emojiLike|EmojiReply)/i.test(ch.className || '')) out.push(ch);
          }}
          visit(ch);
        }}
      }};
      visit(this);
      return out;
    }},
    querySelector(sel) {{
      const all = this.querySelectorAll(sel);
      return all.length ? all[0] : null;
    }}
  }};
  for (const chCfg of (cfg.children || [])) {{
    el.children.push(makeEl(chCfg));
  }}
  return el;
}}

function runCase(boxCfg, menuOpen) {{
  const box = boxCfg ? makeEl(boxCfg) : null;
  const pop = menuOpen ? makeEl({{
    cls: 'semi-popover',
    rect: {{ left: 100, top: 100, right: 300, bottom: 200, x: 100, y: 100, width: 200, height: 100 }},
    children: [
      {{ tag: 'BUTTON', text: '回复', rect: {{ left: 110, top: 140, right: 160, bottom: 164, x: 110, y: 140, width: 50, height: 24 }} }}
    ]
  }}) : null;
  if (pop) {{
    pop.querySelectorAll = (sel) => {{
      if (sel.includes('button')) return pop.children;
      return [];
    }};
  }}
  const sandbox = {{
    window: {{ innerWidth: 1280, innerHeight: 720 }},
    getComputedStyle: (el) => (el && el.style) || {{}},
    document: {{
      querySelector: (s) => (s.includes('data-douyin-bot-target="nonce1"') ? box : null),
      querySelectorAll: (s) => {{
        if (pop && s.includes('.semi-popover')) return [pop];
        return [];
      }}
    }}
  }};
  const fn = vm.runInNewContext(fnSrc, sandbox);
  return fn({{ attr: 'data-douyin-bot-target', nonce: 'nonce1' }});
}}

// 1) No reaction badges at all
const rNone = runCase({{ cls: 'msgBox', children: [] }}, false);

// 2) Hidden 0x0 reaction container ignored
const rHidden = runCase({{
  cls: 'msgBox',
  children: [{{ cls: 'PropertyList', rect: {{ width: 0, height: 0, left: 0, top: 0, right: 0, bottom: 0 }} }}]
}}, false);

// 3) Single existing reaction badge: [赞] 1 (menu still open before click)
const rBefore = runCase({{
  cls: 'msgBox',
  children: [{{
    cls: 'PropertyList',
    text: '1',
    children: [{{
      cls: 'PropertyItem',
      text: '1',
      children: [
        {{ tag: 'IMG', title: '[赞]', alt: '[赞]' }},
        {{ tag: 'SPAN', text: '1' }}
      ]
    }}]
  }}]
}}, true);

// 4) Count incremented: [赞] 2 (menu closed after click)
const rInc = runCase({{
  cls: 'msgBox',
  children: [{{
    cls: 'PropertyList',
    text: '2',
    children: [{{
      cls: 'PropertyItem',
      text: '2',
      children: [
        {{ tag: 'IMG', title: '[赞]', alt: '[赞]' }},
        {{ tag: 'SPAN', text: '2' }}
      ]
    }}]
  }}]
}}, false);

// 5) Second distinct emoji reaction added: [赞] 1 + [爱心] 1
const rTwo = runCase({{
  cls: 'msgBox',
  children: [{{
    cls: 'PropertyList',
    text: '1 1',
    children: [
      {{ cls: 'PropertyItem', text: '1', children: [{{ tag: 'IMG', title: '[赞]' }}, {{ tag: 'SPAN', text: '1' }}] }},
      {{ cls: 'PropertyItem', text: '1', children: [{{ tag: 'IMG', title: '[爱心]' }}, {{ tag: 'SPAN', text: '1' }}] }}
    ]
  }}]
}}, false);

console.log(JSON.stringify({{ rNone, rHidden, rBefore, rInc, rTwo }}));
"""
        proc = subprocess.run([NODE_BIN, "-e", harness], capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(proc.returncode, 0, f"Node react badge harness failed:\n{proc.stderr}")
        res = json.loads(proc.stdout.strip())
        self.assertEqual(res["rNone"], {"menu_open": False, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""})
        self.assertEqual(res["rHidden"], {"menu_open": False, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""})
        self.assertTrue(res["rBefore"]["menu_open"])
        self.assertTrue(res["rBefore"]["has_reaction_badge"])
        self.assertEqual(res["rBefore"]["badge_count"], 1)
        self.assertEqual(res["rBefore"]["badge_text"], "[赞] 1")
        self.assertFalse(res["rInc"]["menu_open"])
        self.assertEqual(res["rInc"]["badge_count"], 2)
        self.assertEqual(res["rInc"]["badge_text"], "[赞] 2")
        self.assertEqual(res["rTwo"]["badge_count"], 2)
        self.assertIn("[赞]", res["rTwo"]["badge_text"])
        self.assertIn("[爱心]", res["rTwo"]["badge_text"])

    def test_no_xhr_and_no_badge_change_returns_unverified_unknown_exit_6(self):
        """Scenario 1: http_ok is None (zero XHR) + no badge change -> ok=False, reacted=False, verified=False, UNKNOWN_NEED_AUDIT, exit 6."""
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._init_live_env(Path(td))
            cdp = self._make_react_cdp(
                badge_results=[
                    {"menu_open": True, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                    {"menu_open": False, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                ]
            )
            fake_t = [100.0]

            def _tick():
                fake_t[0] += 1.2
                return fake_t[0]

            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=self._fake_msgs("7000000000000000811")), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.features.chat.messages.time.time", side_effect=_tick), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out, code = dchat.run_chat_react(
                    "示例好友",
                    target_query="last_other",
                    emoji_query="赞",
                    send=True,
                    task_id="t_react_no_xhr",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out["ok"])
            self.assertFalse(out["reacted"])
            self.assertFalse(out["verified"])
            self.assertTrue(out["dispatched"])
            self.assertFalse(out["rejected"])
            self.assertIsNone(out["http_ok"])
            self.assertFalse(out["badge_delta"])
            self.assertEqual(out["target_mid"], "7000000000000000811")
            self.assertEqual(out["ledger_status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)
            row = runtime_ledger.get_action("t_react_no_xhr", "示例好友:last_other:赞", "chat_react", db_path=db_path)
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)
            self.assertEqual(row["cid"], "7000000000000000811")

    def test_preexisting_badge_without_delta_and_no_xhr_is_not_verified_exit_6(self):
        """Scenario 2: Target ALREADY had a reaction badge before click, unchanged after click, no XHR -> NOT verified, exit 6."""
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._init_live_env(Path(td))
            cdp = self._make_react_cdp(
                badge_results=[
                    {"menu_open": True, "has_reaction_badge": True, "badge_count": 1, "badge_text": "[赞] 1"},
                    {"menu_open": False, "has_reaction_badge": True, "badge_count": 1, "badge_text": "[赞] 1"},
                ]
            )
            fake_t = [200.0]

            def _tick():
                fake_t[0] += 1.2
                return fake_t[0]

            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=self._fake_msgs("7000000000000000812")), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.features.chat.messages.time.time", side_effect=_tick), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out, code = dchat.run_chat_react(
                    "示例好友",
                    target_query="last_other",
                    emoji_query="赞",
                    send=True,
                    task_id="t_react_pre_badge",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out["ok"])
            self.assertFalse(out["reacted"])
            self.assertFalse(out["verified"])
            self.assertTrue(out["has_reaction_badge"])
            self.assertFalse(out["badge_delta"])
            self.assertEqual(out["badge_count_before"], 1)
            self.assertEqual(out["badge_count_after"], 1)
            self.assertEqual(out["ledger_status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)

            # Subcase 2b: Badge count shrank (2 -> 1, e.g. someone removed a reaction or toggle-off) with no XHR -> NOT verified!
            cdp_shrink = self._make_react_cdp(
                badge_results=[
                    {"menu_open": True, "has_reaction_badge": True, "badge_count": 2, "badge_text": "[赞] 1 | [爱心] 1"},
                    {"menu_open": False, "has_reaction_badge": True, "badge_count": 1, "badge_text": "[赞] 1"},
                ]
            )
            fake_ts = [250.0]

            def _ticks():
                fake_ts[0] += 1.2
                return fake_ts[0]

            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=self._fake_msgs("7000000000000000824")), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.features.chat.messages.time.time", side_effect=_ticks), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""):
                res_s = dchat.react_to_message_in_open_chat(cdp_shrink, "示例好友", "last_other", "赞", dry_run=False)
            self.assertFalse(res_s["ok"] or res_s["reacted"] or res_s["verified"])
            self.assertFalse(res_s["badge_delta"])

            # Subcase 2c: Context menu stays open after click (menu_open=True) -> NEVER verified even if badge changed!
            cdp_open = self._make_react_cdp(
                badge_results=[
                    {"menu_open": True, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                    {"menu_open": True, "has_reaction_badge": True, "badge_count": 1, "badge_text": "[赞] 1"},
                ]
            )
            fake_to = [280.0]

            def _ticko():
                fake_to[0] += 1.2
                return fake_to[0]

            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=self._fake_msgs("7000000000000000825")), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.features.chat.messages.time.time", side_effect=_ticko), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""):
                res_o = dchat.react_to_message_in_open_chat(cdp_open, "示例好友", "last_other", "赞", dry_run=False)
            self.assertFalse(res_o["ok"] or res_o["reacted"] or res_o["verified"])
            self.assertEqual(res_o["error"], "react_menu_still_open")

    def test_loading_failed_and_unfinished_200_xhr_never_verify_exit_6(self):
        """Scenario 3: responseReceived(200) + loadingFailed OR unfinished in-flight 200 -> NOT verified, exit 6."""
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._init_live_env(Path(td))

            # 3a: responseReceived(200) followed by Network.loadingFailed
            failed_events = [
                {"method": "Network.requestWillBeSent", "params": {"requestId": "req_rx_fail", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/property"}}},
                {"method": "Network.responseReceived", "params": {"requestId": "req_rx_fail", "response": {"status": 200, "url": "https://imapi.douyin.com/v1/message/property"}}},
                {"method": "Network.loadingFailed", "params": {"requestId": "req_rx_fail", "errorText": "net::ERR_CONNECTION_RESET"}},
            ]
            cdp_fail = self._make_react_cdp(
                badge_results=[
                    {"menu_open": True, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                    {"menu_open": False, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                ],
                emit_events_on_click=failed_events,
            )
            fake_t1 = [300.0]

            def _tick1():
                fake_t1[0] += 1.2
                return fake_t1[0]

            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=self._fake_msgs("7000000000000000813")), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.features.chat.messages.time.time", side_effect=_tick1), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out_f, code_f = dchat.run_chat_react(
                    "示例好友",
                    target_query="last_other",
                    emoji_query="赞",
                    send=True,
                    task_id="t_react_load_fail",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_fail, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_f, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out_f["ok"])
            self.assertFalse(out_f["reacted"])
            self.assertFalse(out_f["verified"])
            self.assertFalse(out_f["rejected"])
            self.assertIs(out_f["http_ok"], False)
            self.assertEqual(out_f["ledger_status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)
            self.assertTrue(any(x.get("failed") is True for x in out_f["react_xhrs"]))

            # 3b: responseReceived(200) WITHOUT loadingFinished (unfinished in-flight)
            inflight_events = [
                {"method": "Network.requestWillBeSent", "params": {"requestId": "req_rx_inflight", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/property"}}},
                {"method": "Network.responseReceived", "params": {"requestId": "req_rx_inflight", "response": {"status": 200, "url": "https://imapi.douyin.com/v1/message/property"}}},
            ]
            cdp_inf = self._make_react_cdp(
                badge_results=[
                    {"menu_open": True, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                    {"menu_open": False, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                ],
                emit_events_on_click=inflight_events,
            )
            fake_t2 = [400.0]

            def _tick2():
                fake_t2[0] += 1.2
                return fake_t2[0]

            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=self._fake_msgs("7000000000000000814")), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.features.chat.messages.time.time", side_effect=_tick2), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out_i, code_i = dchat.run_chat_react(
                    "示例好友",
                    target_query="last_other",
                    emoji_query="赞",
                    send=True,
                    task_id="t_react_inflight",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_inf, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_i, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out_i["ok"])
            self.assertFalse(out_i["reacted"])
            self.assertFalse(out_i["verified"])
            self.assertIs(out_i["http_ok"], False)
            self.assertEqual(out_i["ledger_status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)
            self.assertTrue(any(x.get("in_flight") is True for x in out_i["react_xhrs"]))

    def test_badge_delta_or_completed_200_xhr_confirms_exit_0(self):
        """Scenario 4: Badge delta increased/changed OR completed non-failed 200 XHR -> CONFIRMED, exit 0."""
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._init_live_env(Path(td))

            # 4a: Badge delta increased (1 -> 2) with no XHR (e.g. WebSocket push) -> CONFIRMED exit 0
            cdp_badge = self._make_react_cdp(
                badge_results=[
                    {"menu_open": True, "has_reaction_badge": True, "badge_count": 1, "badge_text": "[赞] 1"},
                    {"menu_open": False, "has_reaction_badge": True, "badge_count": 2, "badge_text": "[赞] 2"},
                ]
            )
            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=self._fake_msgs("7000000000000000815")), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"):
                out_b, code_b = dchat.run_chat_react(
                    "示例好友",
                    target_query="last_other",
                    emoji_query="赞",
                    send=True,
                    task_id="t_react_badge_ok",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_badge, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_b, EXIT_OK)
            self.assertTrue(out_b["ok"] and out_b["reacted"] and out_b["verified"] and out_b["badge_delta"])
            self.assertEqual(out_b["badge_count_before"], 1)
            self.assertEqual(out_b["badge_count_after"], 2)
            self.assertEqual(out_b["ledger_status"], runtime_ledger.STATUS_CONFIRMED)
            self.assertEqual(out_b["cid"], "7000000000000000815")

            # 4b: Badge text changed (same count=1, text "[赞] 成员A" -> "[赞] 成员A、我") -> CONFIRMED exit 0
            cdp_txt = self._make_react_cdp(
                badge_results=[
                    {"menu_open": True, "has_reaction_badge": True, "badge_count": 1, "badge_text": "[赞] 成员A"},
                    {"menu_open": False, "has_reaction_badge": True, "badge_count": 1, "badge_text": "[赞] 成员A、我"},
                ]
            )
            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=self._fake_msgs("7000000000000000816")), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""):
                res_txt = dchat.react_to_message_in_open_chat(cdp_txt, "示例好友", "last_other", "赞", dry_run=False)
            self.assertTrue(res_txt["ok"] and res_txt["reacted"] and res_txt["verified"] and res_txt["badge_delta"])

            # 4c: Completed non-failed HTTP 200 JSON status_code=0 (no DOM badge change) -> CONFIRMED exit 0
            ok_events = [
                {"method": "Network.requestWillBeSent", "params": {"requestId": "req_rx_ok", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/property"}}},
                {"method": "Network.responseReceived", "params": {"requestId": "req_rx_ok", "response": {"status": 200, "url": "https://imapi.douyin.com/v1/message/property", "headers": {"content-type": "application/json"}}}},
                {"method": "Network.loadingFinished", "params": {"requestId": "req_rx_ok"}},
            ]
            cdp_xhr = self._make_react_cdp(
                badge_results=[
                    {"menu_open": True, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                    {"menu_open": False, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                ],
                emit_events_on_click=ok_events,
                mock_bodies={"req_rx_ok": {"body": json.dumps({"status_code": 0}), "base64Encoded": False}},
            )
            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=self._fake_msgs("7000000000000000817")), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"):
                out_x, code_x = dchat.run_chat_react(
                    "示例好友",
                    target_query="last_other",
                    emoji_query="赞",
                    send=True,
                    task_id="t_react_xhr_ok",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_xhr, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_x, EXIT_OK)
            self.assertTrue(out_x["ok"] and out_x["reacted"] and out_x["verified"])
            self.assertIs(out_x["http_ok"], True)
            self.assertEqual(out_x["ledger_status"], runtime_ledger.STATUS_CONFIRMED)
            self.assertEqual(out_x["cid"], "7000000000000000817")

    def test_explicit_reject_toast_http_4xx_nonzero_code_and_captcha(self):
        """Scenario 5: Explicit reject Toast / HTTP 4xx / non-zero status_code -> FAILED_DEFINITE(4); captcha Toast -> PAUSED_FOR_HUMAN(3)."""
        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._init_live_env(Path(td))

            # 5a: Reject Toast ("回应失败") -> FAILED_DEFINITE exit 4
            cdp_toast = self._make_react_cdp(
                badge_results=[
                    {"menu_open": True, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                    {"menu_open": False, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                ]
            )
            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=self._fake_msgs("7000000000000000818")), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value="回应失败"), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out_t, code_t = dchat.run_chat_react(
                    "示例好友",
                    target_query="last_other",
                    emoji_query="赞",
                    send=True,
                    task_id="t_react_rej_toast",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_toast, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_t, EXIT_FAILED_DEFINITE)
            self.assertFalse(out_t["ok"] or out_t["reacted"] or out_t["verified"])
            self.assertTrue(out_t["rejected"])
            self.assertEqual(out_t["ledger_status"], runtime_ledger.STATUS_FAILED_DEFINITE)

            # 5b: HTTP 403 XHR -> FAILED_DEFINITE exit 4
            xhr_403 = [
                {"method": "Network.requestWillBeSent", "params": {"requestId": "req_rx_403", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/property"}}},
                {"method": "Network.responseReceived", "params": {"requestId": "req_rx_403", "response": {"status": 403, "url": "https://imapi.douyin.com/v1/message/property"}}},
                {"method": "Network.loadingFinished", "params": {"requestId": "req_rx_403"}},
            ]
            cdp_403 = self._make_react_cdp(
                badge_results=[
                    {"menu_open": True, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                    {"menu_open": False, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                ],
                emit_events_on_click=xhr_403,
            )
            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=self._fake_msgs("7000000000000000819")), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out_403, code_403 = dchat.run_chat_react(
                    "示例好友",
                    target_query="last_other",
                    emoji_query="赞",
                    send=True,
                    task_id="t_react_rej_403",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_403, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_403, EXIT_FAILED_DEFINITE)
            self.assertFalse(out_403["ok"] or out_403["reacted"] or out_403["verified"])
            self.assertTrue(out_403["rejected"])
            self.assertEqual(out_403["ledger_status"], runtime_ledger.STATUS_FAILED_DEFINITE)
            self.assertIn("react_rejected_http_403", out_403["error"])

            # 5c: HTTP 200 JSON with non-zero status_code -> FAILED_DEFINITE exit 4
            xhr_nz = [
                {"method": "Network.requestWillBeSent", "params": {"requestId": "req_rx_nz", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/property"}}},
                {"method": "Network.responseReceived", "params": {"requestId": "req_rx_nz", "response": {"status": 200, "url": "https://imapi.douyin.com/v1/message/property", "headers": {"content-type": "application/json"}}}},
                {"method": "Network.loadingFinished", "params": {"requestId": "req_rx_nz"}},
            ]
            cdp_nz = self._make_react_cdp(
                badge_results=[
                    {"menu_open": True, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                    {"menu_open": False, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                ],
                emit_events_on_click=xhr_nz,
                mock_bodies={"req_rx_nz": {"body": json.dumps({"status_code": 7001, "status_msg": "操作失败"}), "base64Encoded": False}},
            )
            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=self._fake_msgs("7000000000000000820")), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value=""), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out_nz, code_nz = dchat.run_chat_react(
                    "示例好友",
                    target_query="last_other",
                    emoji_query="赞",
                    send=True,
                    task_id="t_react_rej_nz",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_nz, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_nz, EXIT_FAILED_DEFINITE)
            self.assertFalse(out_nz["ok"] or out_nz["reacted"] or out_nz["verified"])
            self.assertTrue(out_nz["rejected"])
            self.assertEqual(out_nz["ledger_status"], runtime_ledger.STATUS_FAILED_DEFINITE)
            self.assertIn("react_rejected_code_7001", out_nz["error"])

            # 5d: Pre-click failure (emoji_reaction_not_found -> dispatched=False) -> FAILED_DEFINITE exit 4
            cdp_pre = _FakeCDP()
            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=self._fake_msgs("7000000000000000826")), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out_pre, code_pre = dchat.run_chat_react(
                    "示例好友",
                    target_query="last_other",
                    emoji_query="不存在的表情",
                    send=True,
                    task_id="t_react_pre_fail",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_pre, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_pre, EXIT_FAILED_DEFINITE)
            self.assertFalse(out_pre["ok"] or out_pre["reacted"] or out_pre["dispatched"])
            self.assertEqual(out_pre["ledger_status"], runtime_ledger.STATUS_FAILED_DEFINITE)

            # 5e: Captcha Toast -> UNKNOWN_NEED_AUDIT + PAUSED_FOR_HUMAN, exit 3 (runs last as it pauses FSM)
            cdp_cap = self._make_react_cdp(
                badge_results=[
                    {"menu_open": True, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                    {"menu_open": False, "has_reaction_badge": False, "badge_count": 0, "badge_text": ""},
                ]
            )
            with mock.patch("douyin_bot.features.chat.messages.collect_chat_messages", return_value=self._fake_msgs("7000000000000000821")), \
                 mock.patch("douyin_bot.features.chat.messages.open_message_context_menu", return_value=self._fake_menu()), \
                 mock.patch("douyin_bot.features.chat.messages.time.sleep", return_value=None), \
                 mock.patch("douyin_bot.runtime.interact.clear_element_tag"), \
                 mock.patch("douyin_bot.runtime.safety.capture_visible_toast", return_value="请完成安全验证"), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}), \
                 mock.patch("douyin_bot.runtime.guards.record_write_fuse_event"), \
                 mock.patch("douyin_bot.runtime.diag.capture_failure_diag", return_value={}):
                out_c, code_c = dchat.run_chat_react(
                    "示例好友",
                    target_query="last_other",
                    emoji_query="赞",
                    send=True,
                    task_id="t_react_captcha",
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (cdp_cap, {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_c, EXIT_CAPTCHA_OR_AUTH)
            self.assertFalse(out_c["ok"] or out_c["reacted"] or out_c["verified"])
            self.assertEqual(out_c["fsm_state"], "PAUSED_FOR_HUMAN")
            self.assertEqual(out_c["ledger_status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)

    def test_cli_chat_react_forwards_task_id_skips_confirmed_and_conservative_audit(self):
        """Scenario 6: CLI chat-react parses & forwards --task-id/--audit-retry/--max-attempts, skips CONFIRMED, blocks UNKNOWN, and fails closed on --audit-retry."""
        parser = self.ctl.build_parser()
        args = parser.parse_args([
            "chat-react", "示例好友",
            "--target", "last_other",
            "--emoji", "赞",
            "--task-id", "t_cli_rx_1",
            "--audit-retry",
            "--max-attempts", "3",
            "--send",
        ])
        self.assertEqual(args.task_id, "t_cli_rx_1")
        self.assertTrue(args.audit_retry)
        self.assertEqual(args.max_attempts, 3)
        self.assertTrue(args.send)

        with tempfile.TemporaryDirectory() as td:
            db_path, env_path = self._init_live_env(Path(td))
            connect_spy = mock.MagicMock(side_effect=AssertionError("must not open CDP on ledger precheck skip/block"))

            # 1) Forwarding check via cmd_chat_react
            run_spy = mock.MagicMock(return_value=({"ok": True, "reacted": True, "task_id": "t_cli_rx_1"}, EXIT_OK))
            buf_fwd = io.StringIO()
            with mock.patch("douyin_bot.features.chat.actions.run_chat_react", run_spy), \
                 mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path), \
                 mock.patch("sys.stdout", buf_fwd):
                with self.assertRaises(SystemExit) as cm_fwd:
                    self.ctl.cmd_chat_react(args)
            self.assertEqual(cm_fwd.exception.code, EXIT_OK)
            _, kw = run_spy.call_args
            self.assertEqual(kw["task_id"], "t_cli_rx_1")
            self.assertTrue(kw["audit_retry"])
            self.assertEqual(kw["max_attempts"], 3)

            # 2) Pre-existing CONFIRMED row -> CLI skips idempotently with exit 0 & ZERO CDP
            runtime_ledger.claim("t_cli_rx_done", "示例好友:last_other:赞", "chat_react", db_path=db_path)
            runtime_ledger.mark("t_cli_rx_done", "示例好友:last_other:赞", "chat_react", runtime_ledger.STATUS_CONFIRMED, cid="7000000000000000822", db_path=db_path)
            buf_done = io.StringIO()
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path), \
                 mock.patch.object(self.ctl, "connect_chat_hydrated", connect_spy), \
                 mock.patch("sys.stdout", buf_done):
                with self.assertRaises(SystemExit) as cm_done:
                    self.ctl.cmd_chat_react(parser.parse_args(["chat-react", "示例好友", "--target", "last_other", "--emoji", "赞", "--task-id", "t_cli_rx_done", "--send"]))
            self.assertEqual(cm_done.exception.code, EXIT_OK)
            out_done = json.loads(buf_done.getvalue())
            self.assertTrue(out_done["ok"] and out_done["skipped"])
            self.assertEqual(out_done["ledger_status"], runtime_ledger.STATUS_CONFIRMED)
            connect_spy.assert_not_called()

            # 3) Pre-existing UNKNOWN_NEED_AUDIT row without --audit-retry -> blocks exit 6 & ZERO CDP
            runtime_ledger.claim("t_cli_rx_unk", "示例好友:last_other:赞", "chat_react", db_path=db_path)
            runtime_ledger.mark("t_cli_rx_unk", "示例好友:last_other:赞", "chat_react", runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT, cid="7000000000000000823", db_path=db_path)
            buf_unk = io.StringIO()
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path), \
                 mock.patch.object(self.ctl, "connect_chat_hydrated", connect_spy), \
                 mock.patch("sys.stdout", buf_unk):
                with self.assertRaises(SystemExit) as cm_unk:
                    self.ctl.cmd_chat_react(parser.parse_args(["chat-react", "示例好友", "--target", "last_other", "--emoji", "赞", "--task-id", "t_cli_rx_unk", "--send"]))
            self.assertEqual(cm_unk.exception.code, EXIT_UNKNOWN_AUDIT)
            out_unk = json.loads(buf_unk.getvalue())
            self.assertFalse(out_unk["ok"] or out_unk["reacted"])
            self.assertEqual(out_unk["ledger_status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)
            connect_spy.assert_not_called()

            # 4) Conservative _audit_remote with --audit-retry -> fail closed exit 6, NEVER double-clicks/toggles off
            react_spy = mock.MagicMock(side_effect=AssertionError("must never blind-retry toggle emoji reaction"))
            with mock.patch("douyin_bot.features.chat.actions.react_to_message_in_open_chat", react_spy), \
                 mock.patch("douyin_bot.runtime.guards.evaluate_write_safety_guards", return_value={"ok": True, "blocked_by": []}):
                out_ar, code_ar = dchat.run_chat_react(
                    "示例好友",
                    target_query="last_other",
                    emoji_query="赞",
                    send=True,
                    task_id="t_cli_rx_unk",
                    audit_retry=True,
                    db_path=db_path,
                    send_env_file=env_path,
                    connect_chat_fn=lambda **_kw: (_FakeCDP(), {"created": False}),
                    health_check_fn=lambda _c: self._fake_health(),
                    ensure_open_fn=lambda _c, _name: {"ok": True, "already_open": True},
                )
            self.assertEqual(code_ar, EXIT_UNKNOWN_AUDIT)
            self.assertFalse(out_ar["ok"] or out_ar["reacted"])
            self.assertEqual(out_ar["error"], "audit_inconclusive_reaction_toggle_unsafe")
            self.assertEqual(out_ar["ledger_status"], runtime_ledger.STATUS_UNKNOWN_NEED_AUDIT)
            react_spy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
