#!/usr/bin/env python3
"""
Offline unit tests for douyin_comment.py (zero network, zero real browser writes).

Covers:
  - Target URL / aweme_id parsing & /chat / non-Douyin / sensitive text guards
  - Semantic-priority + geometry filtering (0x0 hidden copy, 10x258 collapsed strip, vid mismatch)
  - Left-zone safe click coordinate calculation avoiding .commentInput-right-ct
  - Draft.js 3-signal readiness & Draft.js text verification
  - Comment dedupe strategies (any / same-text / off)
  - Ledger state machine (douyin_actions.py) & publish dual-verify outcome classification
  - End-to-end mocked run_comment() flows against a real temporary SQLite DB
  - Lock re-entrancy detection (run-with-lock.sh compatible)
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BIN_DIR = Path(__file__).resolve().parent.parent / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import douyin_actions as da  # noqa: E402
import douyin_comment as dc  # noqa: E402


def _make_args(**overrides) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    dc.add_comment_arguments(parser)
    args = parser.parse_args([])
    for k, v in overrides.items():
        setattr(args, k, v)
    return args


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
            CREATE TABLE IF NOT EXISTS events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              level TEXT,
              action TEXT,
              detail TEXT,
              created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        con.execute("INSERT OR REPLACE INTO patrol_state(key, value) VALUES('fsm_state', 'IDLE')")
        con.commit()
    finally:
        con.close()
    da.init_schema(db_path)


class TestTargetAndValidation(unittest.TestCase):
    def test_parse_bare_aweme_id(self):
        url, aid, hint = dc.parse_target("7000000000000000004", "note")
        self.assertEqual(url, "https://www.douyin.com/note/7000000000000000004")
        self.assertEqual(aid, "7000000000000000004")
        self.assertEqual(hint, "note")

        url2, aid2, hint2 = dc.parse_target("7000000000000000003", "auto")
        self.assertEqual(url2, "https://www.douyin.com/video/7000000000000000003")
        self.assertEqual(aid2, "7000000000000000003")
        self.assertEqual(hint2, "auto")

    def test_parse_urls_and_modal(self):
        self.assertEqual(
            dc.parse_target("https://www.douyin.com/note/7000000000000000004?foo=1", "auto"),
            ("https://www.douyin.com/note/7000000000000000004", "7000000000000000004", "note"),
        )
        self.assertEqual(
            dc.parse_target("https://www.douyin.com/video/7000000000000000003", "auto"),
            ("https://www.douyin.com/video/7000000000000000003", "7000000000000000003", "video"),
        )
        self.assertEqual(
            dc.parse_target("https://www.douyin.com/jingxuan?modal_id=7000000000000000003", "auto"),
            ("https://www.douyin.com/video/7000000000000000003", "7000000000000000003", "auto"),
        )
        short_url, short_id, _ = dc.parse_target("https://v.douyin.com/iAbCdEf/", "auto")
        self.assertEqual(short_url, "https://v.douyin.com/iAbCdEf/")
        self.assertIsNone(short_id)

    def test_reject_chat_and_non_douyin(self):
        for bad in (
            "https://www.douyin.com/chat",
            "https://www.douyin.com/chat/12345",
            "https://evil-douyin.com/video/7000000000000000003",
            "https://example.com/video/7000000000000000003",
            "not-an-id",
            "",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                dc.parse_target(bad, "auto")

    def test_validate_comment_text_sensitive_and_empty(self):
        self.assertEqual(dc.validate_comment_text("这条示例评论写得真不错✨"), (True, None))
        self.assertEqual(dc.validate_comment_text("   \n\t "), (False, "empty_comment_text"))
        self.assertEqual(dc.validate_comment_text("a" * 501)[0], False)
        for bad_text in (
            "私网 IP 是 100.64.0.1",  # pii-check: ignore (synthetic RFC6598 test fixture)
            "内网 172.16.0.10",       # pii-check: ignore (synthetic RFC1918 test fixture)
            "路径 /var/lib/seestars/state.db",
            "密钥 tskey-abc12345",
            "密码: secret123",
        ):
            ok, err = dc.validate_comment_text(bad_text)
            self.assertFalse(ok, msg=f"Should block sensitive text: {bad_text}")
            self.assertEqual(err, "sensitive_content_matched")

    def test_cdp_tab_navigation_guards(self):
        c_work = dc.CDPClient.__new__(dc.CDPClient)
        c_work.role = "work"
        with self.assertRaises(RuntimeError):
            c_work.call("Page.navigate", {"url": "https://www.douyin.com/chat"})

        c_chat = dc.CDPClient.__new__(dc.CDPClient)
        c_chat.role = "chat"
        with self.assertRaises(RuntimeError):
            c_chat.call("Page.navigate", {"url": "https://www.douyin.com/video/7000000000000000003"})


class TestInputLocationAndGeometry(unittest.TestCase):
    def test_note_page_filters_hidden_0x0_and_picks_visible_sidebar(self):
        candidates = [
            {
                "idx": 0,
                "in_feed_active_merge": False,
                "feed_active_vid": None,
                "in_merge_all": False,
                "in_comment_input_id": True,
                "in_comment_input_cls": True,
                "display": "none",
                "visibility": "visible",
                "opacity": "1",
                "pointer_events": "auto",
                "rect": {"x": 0, "y": 0, "width": 0, "height": 0, "top": 0, "bottom": 0, "left": 0, "right": 0},
            },
            {
                "idx": 1,
                "in_feed_active_merge": True,
                "feed_active_vid": "7000000000000000004",
                "in_merge_all": True,
                "in_comment_input_id": False,
                "in_comment_input_cls": True,
                "display": "flex",
                "visibility": "visible",
                "opacity": "1",
                "pointer_events": "auto",
                "rect": {"x": 926, "y": 637, "width": 298, "height": 44, "top": 637, "bottom": 681, "left": 926, "right": 1224},
            },
        ]
        sel, rej = dc.select_comment_input_candidate(candidates, expected_aweme_id="7000000000000000004")
        self.assertIsNotNone(sel)
        self.assertEqual(sel["idx"], 1)
        self.assertEqual(sel["tier"], 1)
        self.assertEqual(len(rej), 1)
        self.assertEqual(rej[0]["idx"], 0)
        self.assertIn("display_none", rej[0]["reasons"])

    def test_rejects_collapsed_drawer_10x258_vertical_strip(self):
        collapsed = [
            {
                "idx": 0,
                "in_feed_active_merge": True,
                "feed_active_vid": "7000000000000000003",
                "in_merge_all": True,
                "in_comment_input_id": False,
                "in_comment_input_cls": True,
                "display": "flex",
                "visibility": "visible",
                "opacity": "1",
                "pointer_events": "auto",
                "rect": {"x": 1228, "y": 200, "width": 10, "height": 258, "top": 200, "bottom": 458, "left": 1228, "right": 1238},
            }
        ]
        sel, rej = dc.select_comment_input_candidate(collapsed, expected_aweme_id="7000000000000000003")
        self.assertIsNone(sel)
        self.assertEqual(len(rej), 1)
        self.assertTrue(any(r.startswith("width_lt_120") for r in rej[0]["reasons"]))
        self.assertTrue(any(r.startswith("height_out_of_range_24_200") for r in rej[0]["reasons"]))

    def test_rejects_swiper_vid_mismatch_and_picks_matching_tier(self):
        candidates = [
            {
                "idx": 0,
                "in_feed_active_merge": True,
                "feed_active_vid": "9999999999999999999",
                "in_merge_all": True,
                "in_comment_input_id": False,
                "in_comment_input_cls": True,
                "display": "flex",
                "visibility": "visible",
                "opacity": "1",
                "pointer_events": "auto",
                "rect": {"x": 920, "y": 640, "width": 300, "height": 44, "top": 640, "bottom": 684, "left": 920, "right": 1220},
            },
            {
                "idx": 1,
                "in_feed_active_merge": False,
                "feed_active_vid": None,
                "in_merge_all": False,
                "in_comment_input_id": True,
                "in_comment_input_cls": True,
                "display": "flex",
                "visibility": "visible",
                "opacity": "1",
                "pointer_events": "auto",
                "rect": {"x": 160, "y": 745, "width": 802, "height": 44, "top": 745, "bottom": 789, "left": 160, "right": 962},
            },
        ]
        sel, rej = dc.select_comment_input_candidate(candidates, expected_aweme_id="7000000000000000003")
        self.assertIsNotNone(sel)
        self.assertEqual(sel["idx"], 1)
        self.assertEqual(sel["tier"], 3)
        self.assertFalse(sel["in_viewport"])
        self.assertTrue(dc.needs_scroll_into_view(sel["rect"], {"width": 1280, "height": 720}))
        self.assertEqual(len(rej), 1)
        self.assertTrue(any(r.startswith("vid_mismatch") for r in rej[0]["reasons"]))

        # After scrollIntoView center to y=365 -> no longer needs scroll
        post_rect = {"x": 160, "y": 365, "width": 802, "height": 44, "top": 365, "bottom": 409, "left": 160, "right": 962}
        self.assertFalse(dc.needs_scroll_into_view(post_rect, {"width": 1280, "height": 720}))

        # Under fixed 56px header (top=40 < 72) -> needs scroll
        under_header = {"x": 160, "y": 40, "width": 802, "height": 44, "top": 40, "bottom": 84, "left": 160, "right": 962}
        self.assertTrue(dc.needs_scroll_into_view(under_header, {"width": 1280, "height": 720}))

    def test_safe_click_point_avoids_right_ct_icons(self):
        # Narrow /note/ input (298x44) with right icon bar starting at x+190
        rect = {"x": 926, "y": 637, "width": 298, "height": 44}
        right_ct = {"x": 1116, "y": 637, "width": 108, "height": 44, "left": 1116, "right": 1224}
        pt = dc.compute_safe_click_point(rect, right_ct)
        self.assertEqual(pt["x"], 1006.0)  # 926 + min(80, 298*0.3=89.4) = 1006 < 1116-16
        self.assertEqual(pt["y"], 659.0)
        self.assertLess(pt["x"], right_ct["left"] - 15)

        # Very narrow box where right_ct starts closer to left edge
        narrow = {"x": 900, "y": 600, "width": 140, "height": 40}
        tight_right = {"x": 945, "y": 600, "width": 95, "height": 40, "left": 945, "right": 1040}
        pt2 = dc.compute_safe_click_point(narrow, tight_right)
        self.assertLessEqual(pt2["x"], 929.0)  # <= 945 - 16
        self.assertGreaterEqual(pt2["x"], 916.0)  # >= 900 + 16


class TestSignalsDraftAndDedupe(unittest.TestCase):
    def test_three_signals_all_required(self):
        for fc in (False, True):
            for dm in (False, True):
                for af in (False, True):
                    res = dc.check_three_signals({"focus_class": fc, "draft_mounted": dm, "active_focused": af})
                    self.assertEqual(res, fc and dm and af)

    def test_verify_draft_text(self):
        self.assertTrue(dc.verify_draft_text("这条示例评论写得真不错✨\n", "这条示例评论写得真不错✨")["matched"])
        self.assertTrue(dc.verify_draft_text("\u200b你好  世界", "你好 世界")["matched"])
        self.assertFalse(dc.verify_draft_text("留下你的精彩评论吧", "这条示例评论写得真不错✨")["matched"])
        self.assertFalse(dc.verify_draft_text("", "这条示例评论写得真不错✨")["matched"])

    def test_dedupe_modes(self):
        comments = [
            {"cid": "7000000000000000201", "author": "示例账号🐙", "text": "这条示例评论写得真不错✨", "source": "xhr"},
            {"cid": "7000000000000000202", "author": "路人甲", "text": "这是一条全新测试文案哦🐙", "source": "xhr"},
        ]
        # Different text by 示例账号:
        d_any = dc.check_duplicate_comments(comments, "示例账号", "这是一条全新测试文案哦🐙", mode="any")
        self.assertTrue(d_any["duplicate"])
        self.assertEqual(d_any["matched_comment"]["cid"], "7000000000000000201")

        d_same = dc.check_duplicate_comments(comments, "示例账号", "这是一条全新测试文案哦🐙", mode="same-text")
        self.assertFalse(d_same["duplicate"])  # 路人甲 has same text, not 示例账号!
        self.assertEqual(d_same["author_matches_count"], 1)
        self.assertEqual(d_same["same_text_matches_count"], 0)

        d_same_hit = dc.check_duplicate_comments(comments, "示例账号", "这条示例评论写得真不错✨", mode="same-text")
        self.assertTrue(d_same_hit["duplicate"])

        d_off = dc.check_duplicate_comments(comments, "示例账号", "这条示例评论写得真不错✨", mode="off")
        self.assertFalse(d_off["duplicate"])
        self.assertEqual(d_off["author_matches_count"], 1)

    def test_merge_xhr_and_dom_comments_handles_emoji_stripped_dom(self):
        xhr = [
            {"cid": "111", "author": "示例账号🐙", "text": "这条示例评论内容写得非常棒值得点赞✨", "source": "xhr"},
            {"cid": "222", "author": "ExampleUserB", "text": "？", "source": "xhr"},
        ]
        dom = [
            {"cid": "", "author": "示例账号", "text": "这条示例评论内容写得非常棒值得点赞 5小时前·某地 0", "source": "dom"},
            {"cid": "", "author": "ExampleUserB", "text": "？ 11小时前·某地 0", "source": "dom"},
            {"cid": "", "author": "新评论作者", "text": "刚刚发出的一条新评论测试", "source": "dom"},
        ]
        merged = dc._merge_xhr_and_dom_comments(xhr, dom)
        self.assertEqual(len(merged), 3)
        self.assertEqual([m["author"] for m in merged], ["示例账号🐙", "ExampleUserB", "新评论作者"])

    def test_transient_nav_error_helper(self):
        self.assertTrue(dc._is_transient_nav_error(RuntimeError("CDP error Runtime.evaluate: {'code': -32000, 'message': 'Inspected target navigated or closed'}")))
        self.assertTrue(dc._is_transient_nav_error(RuntimeError("Execution context was destroyed")))
        self.assertFalse(dc._is_transient_nav_error(RuntimeError("CDP timeout on Runtime.evaluate")))


class TestLedgerAndPublishClassification(unittest.TestCase):
    def test_evaluate_ledger_precheck_transitions(self):
        self.assertEqual(dc.evaluate_ledger_precheck(None)["action"], "proceed")
        self.assertEqual(dc.evaluate_ledger_precheck({"status": "PENDING", "attempt_count": 0})["action"], "proceed")
        self.assertEqual(dc.evaluate_ledger_precheck({"status": "CONFIRMED", "attempt_count": 1, "cid": "123"})["action"], "skip_confirmed")

        # UNKNOWN_NEED_AUDIT & SENDING MUST block without --audit-retry
        b1 = dc.evaluate_ledger_precheck({"status": "UNKNOWN_NEED_AUDIT", "attempt_count": 1}, audit_retry=False)
        self.assertEqual(b1["action"], "block")
        self.assertEqual(b1["reason"], "blocked_by_UNKNOWN_NEED_AUDIT")

        b2 = dc.evaluate_ledger_precheck({"status": "SENDING", "attempt_count": 1}, audit_retry=False)
        self.assertEqual(b2["action"], "block")
        self.assertEqual(b2["reason"], "blocked_by_SENDING")

        # With --audit-retry and attempts < max_attempts -> audit_then_release
        r1 = dc.evaluate_ledger_precheck({"status": "UNKNOWN_NEED_AUDIT", "attempt_count": 1}, max_attempts=2, audit_retry=True)
        self.assertEqual(r1["action"], "audit_then_release")

        # With --audit-retry but max_attempts already reached -> still block!
        r2 = dc.evaluate_ledger_precheck({"status": "UNKNOWN_NEED_AUDIT", "attempt_count": 2}, max_attempts=2, audit_retry=True)
        self.assertEqual(r2["action"], "block")
        self.assertIn("max_attempts_reached", r2["reason"])

        # FAILED_DEFINITE within max_attempts -> proceed; at max -> block
        self.assertEqual(dc.evaluate_ledger_precheck({"status": "FAILED_DEFINITE", "attempt_count": 1}, max_attempts=2)["action"], "proceed")
        self.assertEqual(dc.evaluate_ledger_precheck({"status": "FAILED_DEFINITE", "attempt_count": 2}, max_attempts=2)["action"], "block")

    def test_classify_publish_outcome_matrix(self):
        # 1. Dual verified XHR + DOM
        p_ok = dc.parse_publish_payload({"status_code": 0, "comment": {"cid": "772999", "aweme_id": "7668"}}, 200)
        o1 = dc.classify_publish_outcome(p_ok, dom_matched=True)
        self.assertTrue(o1["ok"])
        self.assertEqual(o1["ledger_status"], da.STATUS_CONFIRMED)
        self.assertEqual(o1["exit_code"], dc.EXIT_OK)
        self.assertEqual(o1["cid"], "772999")
        self.assertTrue(o1["dual_verified"])

        # 2. XHR status_code=0 with cid, DOM missed (e.g. hot-sort) -> still CONFIRMED so never duplicates
        o2 = dc.classify_publish_outcome(p_ok, dom_matched=False)
        self.assertEqual(o2["ledger_status"], da.STATUS_CONFIRMED)
        self.assertEqual(o2["cid"], "772999")
        self.assertFalse(o2["dual_verified"])

        # 3. DOM confirmed without XHR (no drift) -> CONFIRMED
        o3 = dc.classify_publish_outcome(None, dom_matched=True, post_drifted=False)
        self.assertEqual(o3["ledger_status"], da.STATUS_CONFIRMED)
        self.assertEqual(o3["exit_code"], dc.EXIT_OK)

        # 4. Definite API rejection (code 19 / 3002575) -> FAILED_DEFINITE, exit 4
        p_rej = dc.parse_publish_payload({"status_code": 19, "status_msg": "该作品评论受限"}, 200)
        o4 = dc.classify_publish_outcome(p_rej, dom_matched=False)
        self.assertEqual(o4["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertEqual(o4["exit_code"], dc.EXIT_FAILED_DEFINITE)
        self.assertFalse(o4["pause_for_human"])

        # 5. API rejection mentioning verification -> FAILED_DEFINITE, exit 3, pause_for_human
        p_cap = dc.parse_publish_payload({"status_code": 2154, "status_msg": "触发安全验证请完成滑块"}, 200)
        o5 = dc.classify_publish_outcome(p_cap, dom_matched=False)
        self.assertEqual(o5["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertEqual(o5["exit_code"], dc.EXIT_CAPTCHA_OR_AUTH)
        self.assertTrue(o5["pause_for_human"])

        # 6. Post-submit visible captcha popup -> FAILED_DEFINITE, exit 3, pause_for_human
        o6 = dc.classify_publish_outcome(None, dom_matched=False, post_captcha=True)
        self.assertEqual(o6["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertEqual(o6["exit_code"], dc.EXIT_CAPTCHA_OR_AUTH)
        self.assertTrue(o6["pause_for_human"])

        # 7. Missing XHR & no DOM -> UNKNOWN_NEED_AUDIT, exit 6
        o7 = dc.classify_publish_outcome(None, dom_matched=False)
        self.assertEqual(o7["ledger_status"], da.STATUS_UNKNOWN_NEED_AUDIT)
        self.assertEqual(o7["exit_code"], dc.EXIT_UNKNOWN_AUDIT)

        # 8. status_code=0 but missing cid AND DOM not matched -> UNKNOWN_NEED_AUDIT
        p_nocid = dc.parse_publish_payload({"status_code": 0}, 200)
        o8 = dc.classify_publish_outcome(p_nocid, dom_matched=False)
        self.assertEqual(o8["ledger_status"], da.STATUS_UNKNOWN_NEED_AUDIT)
        self.assertEqual(o8["exit_code"], dc.EXIT_UNKNOWN_AUDIT)

        # 9. HTTP 502 + no DOM -> UNKNOWN_NEED_AUDIT
        p_502 = dc.parse_publish_payload(None, 502)
        o9 = dc.classify_publish_outcome(p_502, dom_matched=False)
        self.assertEqual(o9["ledger_status"], da.STATUS_UNKNOWN_NEED_AUDIT)
        self.assertEqual(o9["exit_code"], dc.EXIT_UNKNOWN_AUDIT)

        # 10. Optimistic DOM matched + explicit backend rejection (e.g. code 2154 rate limit) MUST override DOM -> FAILED_DEFINITE
        p_opt_rej = dc.parse_publish_payload({"status_code": 2154, "status_msg": "操作频繁请稍后再试"}, 200)
        o10 = dc.classify_publish_outcome(p_opt_rej, dom_matched=True)
        self.assertFalse(o10["ok"])
        self.assertEqual(o10["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertEqual(o10["exit_code"], dc.EXIT_FAILED_DEFINITE)
        self.assertTrue(o10["rate_limited"])

        # 11. Optimistic DOM matched + captcha API rejection -> PAUSED_FOR_HUMAN, exit 3
        p_opt_cap = dc.parse_publish_payload({"status_code": 2154, "status_msg": "请完成安全验证"}, 200)
        o11 = dc.classify_publish_outcome(p_opt_cap, dom_matched=True)
        self.assertFalse(o11["ok"])
        self.assertEqual(o11["exit_code"], dc.EXIT_CAPTCHA_OR_AUTH)
        self.assertTrue(o11["pause_for_human"])


class TestMockedRunCommentEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "state.db"
        _init_temp_state_db(self.db_path)
        self.env_file = self.tmp / "send.env"
        self.env_file.write_text("SEESTARS_ALLOW_SEND=1\n", encoding="utf-8")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _make_fake_cdp(self, url: str = "https://www.douyin.com/video/7000000000000000003"):
        fake = mock.MagicMock()
        fake.target_id = "WORK_TID_1"
        fake.events = []
        fake.eval_js.side_effect = lambda expr, **kw: url if "location.href" in expr else True
        fake.capture_jpeg.return_value = {"path": str(self.tmp / "dry.jpg"), "bytes": 12345}
        return fake

    def test_gate_blocks_without_task_id_or_send_env_or_paused(self):
        # Missing task_id with --send -> exit 2
        res, code = dc.run_comment(
            _make_args(target_opt="7000000000000000003", text_opt="测试评论", send=True, task_id=""),
            db_path=self.db_path,
            send_env_file=self.env_file,
        )
        self.assertEqual(code, dc.EXIT_INVALID_ARG)
        self.assertEqual(res["error"], "missing_--task-id_required_for_--send")

        # send.env disabled -> exit 5
        env_off = self.tmp / "send_off.env"
        env_off.write_text("SEESTARS_ALLOW_SEND=0\n", encoding="utf-8")
        res2, code2 = dc.run_comment(
            _make_args(target_opt="7000000000000000003", text_opt="测试评论", send=True, task_id="t1"),
            db_path=self.db_path,
            send_env_file=env_off,
        )
        self.assertEqual(code2, dc.EXIT_BLOCKED_GATE)
        self.assertEqual(res2["error"], "blocked_by_send_env")

        # FSM PAUSED_FOR_HUMAN -> exit 3
        dc.log_safety_pause("prev_captcha", "test", db_path=self.db_path)
        res3, code3 = dc.run_comment(
            _make_args(target_opt="7000000000000000003", text_opt="测试评论", send=True, task_id="t1"),
            db_path=self.db_path,
            send_env_file=self.env_file,
        )
        self.assertEqual(code3, dc.EXIT_CAPTCHA_OR_AUTH)
        self.assertEqual(res3["error"], "fsm_paused_for_human")

    def test_ledger_confirmed_and_unknown_short_circuit_before_browser(self):
        da.mark("t_done", "7000000000000000003", "comment", da.STATUS_CONFIRMED, cid="88888", db_path=self.db_path)
        with mock.patch.object(dc, "get_work_tab", side_effect=AssertionError("Should not open browser")):
            res, code = dc.run_comment(
                _make_args(target_opt="7000000000000000003", text_opt="测试", send=True, task_id="t_done"),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )
        self.assertEqual(code, dc.EXIT_OK)
        self.assertTrue(res["already_confirmed"])
        self.assertEqual(res["cid"], "88888")

        da.claim("t_unk", "7000000000000000003", "comment", db_path=self.db_path)
        da.mark("t_unk", "7000000000000000003", "comment", da.STATUS_UNKNOWN_NEED_AUDIT, db_path=self.db_path)
        with mock.patch.object(dc, "get_work_tab", side_effect=AssertionError("Should not open browser")):
            res2, code2 = dc.run_comment(
                _make_args(target_opt="7000000000000000003", text_opt="测试", send=True, task_id="t_unk"),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )
        self.assertEqual(code2, dc.EXIT_BLOCKED_GATE)
        self.assertEqual(res2["error"], "blocked_by_ledger_state")

    def test_dry_run_never_presses_enter_and_never_writes_ledger(self):
        fake_cdp = self._make_fake_cdp()
        loc = {
            "found": True, "idx": 0, "tier": 3, "tier_label": "#comment-input-container",
            "click_point": {"x": 240.0, "y": 387.0, "offset_x": 80.0},
            "occlusion": {"ok": True, "inside": True, "in_header": False},
            "scrolled": True, "rect_before": [160, 745, 802, 44], "rect_after": [160, 365, 802, 44],
        }
        snap = {"xhr_total": 3, "dom_item_count": 3, "header_count": 3, "audit_reliable": True, "comments": [], "dom_items": []}
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_TID_1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/video/7000000000000000003"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": ["media_element_pause"], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "read_comments_snapshot", return_value=snap), \
             mock.patch.object(dc, "locate_and_prepare_input_box", return_value=loc), \
             mock.patch.object(dc, "click_and_wait_three_signals", return_value={"ready": True, "attempts": 1, "ready_ms": 210.0, "focus_class": True, "draft_mounted": True, "active_focused": True}), \
             mock.patch.object(dc, "read_draft_signals", side_effect=[
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": ""},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "演练评论内容🐙\n"},
             ]), \
             mock.patch.object(dc, "clear_draft_editor", return_value=True) as m_clear, \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res, code = dc.run_comment(
                _make_args(target_opt="7000000000000000003", text_opt="演练评论内容🐙", task_id="dry_task", screenshot=str(self.tmp / "dry.jpg")),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )

        self.assertEqual(code, dc.EXIT_OK)
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["sent"])
        self.assertTrue(res["draft_verify"]["matched"])
        self.assertTrue(res["draft_verify"]["cleared"])
        self.assertTrue(res["comments_after"]["unchanged"])
        self.assertTrue(res["park"]["parked"])
        m_clear.assert_called_once()
        # Network.enable passed Pi buffer cap params
        fake_cdp.call.assert_any_call("Network.enable", dc.cdpmod.NETWORK_ENABLE_PARAMS)
        # Enter was NEVER dispatched
        fake_cdp.dispatch_key.assert_not_called()
        # Zero rows written into douyin_actions
        self.assertIsNone(da.get_action("dry_task", "7000000000000000003", "comment", db_path=self.db_path))

    def test_send_dual_verified_and_unknown_then_audit_retry(self):
        fake_cdp = self._make_fake_cdp()
        loc = {
            "found": True, "idx": 0, "tier": 3, "tier_label": "#comment-input-container",
            "click_point": {"x": 240.0, "y": 387.0, "offset_x": 80.0},
            "occlusion": {"ok": True, "inside": True, "in_header": False},
        }
        snap_empty = {
            "xhr_total": 0, "has_more": False, "exhaustive": True,
            "dom_item_count": 0, "header_count": 0, "audit_reliable": True, "comments": [], "dom_items": [],
        }
        snap_after_ok = {
            "xhr_total": 1, "has_more": False, "exhaustive": True,
            "dom_item_count": 1, "header_count": 1, "audit_reliable": True,
            "comments": [{"cid": "772999111", "author": "示例账号🐙", "text": "真发测试通过🐙", "source": "dom"}],
            "dom_items": [{"cid": "", "author": "示例账号🐙", "text": "真发测试通过🐙", "source": "dom"}],
        }

        # Case A: Unknown outcome (no publish XHR, no DOM appearance) -> marks UNKNOWN_NEED_AUDIT (exit 6)
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_TID_1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/video/7000000000000000003"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "read_comments_snapshot", return_value=snap_empty), \
             mock.patch.object(dc, "locate_and_prepare_input_box", return_value=loc), \
             mock.patch.object(dc, "click_and_wait_three_signals", return_value={"ready": True, "attempts": 1, "ready_ms": 180.0, "focus_class": True, "draft_mounted": True, "active_focused": True}), \
             mock.patch.object(dc, "read_draft_signals", side_effect=[
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": ""},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "真发测试通过🐙"},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "真发测试通过🐙"},
             ]), \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc.time, "time", side_effect=[100.0 + i * 0.6 for i in range(40)]), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res_unk, code_unk = dc.run_comment(
                _make_args(target_opt="7000000000000000003", text_opt="真发测试通过🐙", author="示例账号", send=True, task_id="t_flow"),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )

        self.assertEqual(code_unk, dc.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(res_unk["ledger_status"], da.STATUS_UNKNOWN_NEED_AUDIT)
        row_unk = da.get_action("t_flow", "7000000000000000003", "comment", db_path=self.db_path)
        self.assertEqual(row_unk["status"], da.STATUS_UNKNOWN_NEED_AUDIT)
        self.assertEqual(row_unk["attempt_count"], 1)

        # Case B: Audit-retry with unreliable audit -> MUST REFUSE (exit 6), row stays UNKNOWN_NEED_AUDIT
        snap_unreliable = {**snap_empty, "audit_reliable": False}
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_TID_1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/video/7000000000000000003"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "read_comments_snapshot", return_value=snap_unreliable), \
             mock.patch.object(dc, "locate_and_prepare_input_box", return_value=loc), \
             mock.patch.object(dc, "click_and_wait_three_signals", return_value={"ready": True, "attempts": 1, "ready_ms": 180.0, "focus_class": True, "draft_mounted": True, "active_focused": True}), \
             mock.patch.object(dc, "read_draft_signals", side_effect=[
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": ""},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "真发测试通过🐙"},
             ]), \
             mock.patch.object(dc, "clear_draft_editor", return_value=True), \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res_refuse, code_refuse = dc.run_comment(
                _make_args(target_opt="7000000000000000003", text_opt="真发测试通过🐙", author="示例账号", send=True, task_id="t_flow", audit_retry=True),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )
        self.assertEqual(code_refuse, dc.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(res_refuse["error"], "audit_not_reliable_refuse_retry")
        self.assertEqual(da.get_action("t_flow", "7000000000000000003", "comment", db_path=self.db_path)["status"], da.STATUS_UNKNOWN_NEED_AUDIT)

        # Case C: Audit-retry with reliable absent audit + dual-verified publish -> CONFIRMED(cid) on attempt 2!
        def _fake_collect(net_self, cdp_obj, include_unfinished_publish=False):
            if cdp_obj.dispatch_key.called and not net_self.publish_responses:
                net_self.publish_responses.append({
                    "http_status": 200, "status_code": 0, "status_msg": "", "cid": "772999111",
                    "aweme_id": "7000000000000000003", "is_captcha_error": False, "parse_ok": True,
                })

        fake_cdp2 = self._make_fake_cdp()
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_TID_1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp2), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/video/7000000000000000003"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "read_comments_snapshot", side_effect=[snap_empty, snap_after_ok, snap_after_ok]), \
             mock.patch.object(dc, "locate_and_prepare_input_box", return_value=loc), \
             mock.patch.object(dc, "click_and_wait_three_signals", return_value={"ready": True, "attempts": 1, "ready_ms": 180.0, "focus_class": True, "draft_mounted": True, "active_focused": True}), \
             mock.patch.object(dc, "read_draft_signals", side_effect=[
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": ""},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "真发测试通过🐙"},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "真发测试通过🐙"},
             ]), \
             mock.patch.object(dc.CommentNetworkCapture, "collect", _fake_collect), \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res_ok, code_ok = dc.run_comment(
                _make_args(target_opt="7000000000000000003", text_opt="真发测试通过🐙", author="示例账号", send=True, task_id="t_flow", audit_retry=True),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )

        self.assertEqual(code_ok, dc.EXIT_OK)
        self.assertTrue(res_ok["dual_verified"])
        self.assertEqual(res_ok["cid"], "772999111")
        row_ok = da.get_action("t_flow", "7000000000000000003", "comment", db_path=self.db_path)
        self.assertEqual(row_ok["status"], da.STATUS_CONFIRMED)
        self.assertEqual(row_ok["cid"], "772999111")
        self.assertEqual(row_ok["attempt_count"], 2)

    def test_url_drift_aborts_cleanly_and_parks(self):
        fake_cdp = self._make_fake_cdp(url="https://www.douyin.com/video/9999999999999999999")
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_TID_1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/video/9999999999999999999"}), \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res, code = dc.run_comment(
                _make_args(target_opt="7000000000000000003", text_opt="防漂移测试", send=True, task_id="t_drift"),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )
        self.assertEqual(code, dc.EXIT_FAILED_DEFINITE)
        self.assertEqual(res["error"], "url_aweme_id_drifted")
        self.assertTrue(res["drifted"])
        self.assertTrue(res["park"]["parked"])
        fake_cdp.dispatch_key.assert_not_called()

    def test_captcha_aborts_with_exit_3_and_sets_paused_for_human(self):
        fake_cdp = self._make_fake_cdp()
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_TID_1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": True, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/video/7000000000000000003"}), \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res, code = dc.run_comment(
                _make_args(target_opt="7000000000000000003", text_opt="验证码测试", send=True, task_id="t_cap"),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )
        self.assertEqual(code, dc.EXIT_CAPTCHA_OR_AUTH)
        self.assertEqual(res["error"], "captcha_detected")
        self.assertEqual(dc.db_get_state("fsm_state", "", db_path=self.db_path), "PAUSED_FOR_HUMAN")
        self.assertTrue(res["park"]["parked"])


class TestLockAndNetworkCapture(unittest.TestCase):
    def test_already_under_lock_detection(self):
        with tempfile.TemporaryDirectory() as td:
            lf = Path(td) / "patrol.lock"
            meta = Path(f"{lf}.meta")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DOUYIN_COMMENT_LOCKED", None)
                self.assertFalse(dc._already_under_lock(str(lf), ancestor_pids={os.getpid()}))
                meta.write_text(json.dumps({"pid": 999999}), encoding="utf-8")
                self.assertFalse(dc._already_under_lock(str(lf), ancestor_pids={os.getpid()}))
                meta.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
                self.assertTrue(dc._already_under_lock(str(lf), ancestor_pids={os.getpid()}))
            with mock.patch.dict(os.environ, {"DOUYIN_COMMENT_LOCKED": "1"}):
                self.assertTrue(dc._already_under_lock(str(lf), ancestor_pids=set()))

    def test_network_capture_publish_base64_and_hj_host(self):
        import base64
        body_json = json.dumps({"status_code": 0, "comment": {"cid": "773000123", "aweme_id": "7000000000000000003"}})
        b64_body = base64.b64encode(body_json.encode("utf-8")).decode("ascii")

        fake_cdp = mock.MagicMock()
        fake_cdp.events = [
            {
                "method": "Network.requestWillBeSent",
                "params": {"requestId": "req1", "request": {"method": "POST", "url": "https://www-hj.douyin.com/aweme/v1/web/comment/publish?aid=6383"}},
            },
            {
                "method": "Network.responseReceived",
                "params": {"requestId": "req1", "response": {"status": 200, "url": "https://www-hj.douyin.com/aweme/v1/web/comment/publish?aid=6383"}},
            },
            {
                "method": "Network.loadingFinished",
                "params": {"requestId": "req1"},
            },
        ]
        fake_cdp.call.return_value = {"body": b64_body, "base64Encoded": True}

        cap = dc.CommentNetworkCapture()
        cap.collect(fake_cdp)
        self.assertEqual(fake_cdp.events, [])
        self.assertEqual(len(cap.publish_requests), 1)
        self.assertEqual(len(cap.publish_responses), 1)
        self.assertEqual(cap.publish_responses[0]["status_code"], 0)
        self.assertEqual(cap.publish_responses[0]["cid"], "773000123")

    def test_cli_arg_combinations_and_conflicts(self):
        parser = argparse.ArgumentParser()
        dc.add_comment_arguments(parser)
        # Positional works
        a1 = parser.parse_args(["7000000000000000004", "你好呀"])
        self.assertEqual(dc._resolve_args_fields(a1), ("7000000000000000004", "你好呀"))
        self.assertFalse(a1.send)
        # Named works
        a2 = parser.parse_args(["--target", "7000000000000000004", "--text", "你好呀", "--dry-run"])
        self.assertEqual(dc._resolve_args_fields(a2), ("7000000000000000004", "你好呀"))
        self.assertTrue(a2.dry_run)
        self.assertFalse(a2.send)
        # Mutually exclusive --send & --dry-run rejected
        with self.assertRaises(SystemExit):
            parser.parse_args(["--target", "7000000000000000004", "--text", "你好", "--send", "--dry-run"])
        # Duplicate positional + --target rejected
        a3 = parser.parse_args(["7000000000000000004", "--target", "7000000000000000004", "--text", "你好"])
        with self.assertRaises(ValueError):
            dc._resolve_args_fields(a3)
        # --reply-to option parses cleanly
        a4 = parser.parse_args(["7000000000000000004", "感谢分享", "--reply-to", "7000000000000000201"])
        self.assertEqual(a4.reply_to, "7000000000000000201")
        # /article/ URL supported cleanly with type_hint="article"
        art_url, art_id, art_hint = dc.parse_target("https://www.douyin.com/article/7000000000000000009", "auto")
        self.assertEqual(art_url, "https://www.douyin.com/article/7000000000000000009")
        self.assertEqual(art_id, "7000000000000000009")
        self.assertEqual(art_hint, "article")


class TestErrorTranslationPrecheckAndSubReply(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "state.db"
        _init_temp_state_db(self.db_path)
        self.env_file = self.tmp / "send.env"
        self.env_file.write_text("SEESTARS_ALLOW_SEND=1\n", encoding="utf-8")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _make_fake_cdp(self, url: str = "https://www.douyin.com/video/7000000000000000003"):
        fake = mock.MagicMock()
        fake.target_id = "WORK_TID_2"
        fake.events = []
        fake.eval_js.side_effect = lambda expr, **kw: url if "location.href" in expr else True
        fake.capture_jpeg.return_value = {"path": str(self.tmp / "dry.jpg"), "bytes": 4321}
        return fake

    def test_error_3002123_translation_and_toast_fallback(self):
        # 1. Code 3002123 -> permission_denied, non-retryable, FAILED_DEFINITE, exit 4
        p_3002123 = dc.parse_publish_payload({"status_code": 3002123, "status_msg": ""}, 200)
        out = dc.classify_publish_outcome(p_3002123, dom_matched=False, toast_text="仅互关朋友可评论")
        self.assertFalse(out["ok"])
        self.assertEqual(out["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertEqual(out["exit_code"], dc.EXIT_FAILED_DEFINITE)
        self.assertEqual(out["error_code"], 3002123)
        self.assertEqual(out["error_category"], "permission_denied")
        self.assertEqual(out["human_message"], "作者限制评论（仅好友/部分用户可评或该作品已限制评论）")
        self.assertFalse(out["retryable"])
        self.assertFalse(out["pause_for_human"])
        self.assertEqual(out["toast_text"], "仅互关朋友可评论")
        self.assertTrue(out["reason"].startswith("publish_rejected:code=3002123:"))

        # 2. Unknown code + toast fallback -> surfaces human-readable category & toast_text
        p_unk = dc.parse_publish_payload({"status_code": 987654, "status_msg": ""}, 200)
        out_toast = dc.classify_publish_outcome(p_unk, dom_matched=False, toast_text="作者已关闭评论")
        self.assertEqual(out_toast["error_code"], 987654)
        self.assertEqual(out_toast["error_category"], "permission_denied")
        self.assertIn("作者已关闭评论", out_toast["human_message"])
        self.assertEqual(out_toast["toast_text"], "作者已关闭评论")
        self.assertFalse(out_toast["retryable"])

    def test_evaluate_comment_restriction_xhr_and_dom(self):
        # Allowed work (status.allow_comment omitted, can_comment=True)
        r_ok = dc.evaluate_comment_restriction(
            {"allow_comment": None, "comment_permission_info": {"can_comment": True, "comment_permission_status": 0}, "aweme_control": {"can_comment": True}},
            {"matched_text": "", "input_disabled": False},
        )
        self.assertFalse(r_ok["restricted"])

        # status.allow_comment == False
        r_allow = dc.evaluate_comment_restriction({"allow_comment": False}, {})
        self.assertTrue(r_allow["restricted"])
        self.assertEqual(r_allow["error_category"], "permission_denied")
        self.assertFalse(r_allow["retryable"])
        self.assertIn("关闭评论", r_allow["human_message"])

        # comment_permission_info.can_comment == False
        r_cpi = dc.evaluate_comment_restriction(
            {"allow_comment": None, "comment_permission_info": {"can_comment": False, "comment_permission_status": 2}},
            {},
        )
        self.assertTrue(r_cpi["restricted"])
        self.assertEqual(r_cpi["error_category"], "permission_denied")

        # aweme_control.can_comment == False
        r_ctrl = dc.evaluate_comment_restriction({"aweme_control": {"can_comment": False}}, {})
        self.assertTrue(r_ctrl["restricted"])
        self.assertEqual(r_ctrl["error_category"], "permission_denied")

        # DOM visible restriction phrase
        for phrase in ("作者已关闭评论", "仅互关朋友可评论", "作者限制评论"):
            r_dom = dc.evaluate_comment_restriction(None, {"matched_text": phrase, "input_disabled": False})
            self.assertTrue(r_dom["restricted"])
            self.assertEqual(r_dom["error_category"], "permission_denied")
            self.assertIn(phrase, r_dom["human_message"])

        # DOM disabled input
        r_dis = dc.evaluate_comment_restriction(None, {"matched_text": "", "input_disabled": True, "disabled_text": "暂不可评论"})
        self.assertTrue(r_dis["restricted"])
        self.assertEqual(r_dis["error_category"], "permission_denied")

    def test_select_reply_target_comment_queries(self):
        comments = [
            {"cid": "7000000000000000201", "author": "测试用户甲", "text": "第一条评论内容"},
            {"cid": "7000000000000000202", "author": "测试用户甲", "text": "第二条完全不同的评论"},
            {"cid": "7000000000000000203", "author": "路人乙", "text": "时间:12点开播太棒了"},
        ]
        # 1. Exact cid (15..22 digits)
        self.assertEqual(dc.select_reply_target_comment(comments, "7000000000000000202")["cid"], "7000000000000000202")
        self.assertIsNone(dc.select_reply_target_comment(comments, "7000000000000000999"))
        # 2. "author:snippet" and fullwidth "author：snippet"
        self.assertEqual(dc.select_reply_target_comment(comments, "测试用户甲:第二条")["cid"], "7000000000000000202")
        self.assertEqual(dc.select_reply_target_comment(comments, "测试用户甲：第一条")["cid"], "7000000000000000201")
        # 3. Author substring
        self.assertEqual(dc.select_reply_target_comment(comments, "路人乙")["cid"], "7000000000000000203")
        # 4. Text snippet (including colon fallback)
        self.assertEqual(dc.select_reply_target_comment(comments, "时间:12点开播")["cid"], "7000000000000000203")
        self.assertEqual(dc.select_reply_target_comment(comments, "完全不同的评论")["cid"], "7000000000000000202")
        self.assertIsNone(dc.select_reply_target_comment(comments, "不存在的内容"))

    def test_sub_reply_ledger_scoping_does_not_collide_with_top_level(self):
        aweme_id = "7000000000000000003"
        cid1 = "7000000000000000201"
        cid2 = "7000000000000000202"
        self.assertEqual(dc.resolve_comment_ledger_key(aweme_id), (aweme_id, "comment"))
        self.assertEqual(
            dc.resolve_comment_ledger_key(aweme_id, reply_to=cid1),
            (f"{aweme_id}:{cid1}", "comment_reply"),
        )
        self.assertEqual(
            dc.resolve_comment_ledger_key(aweme_id, reply_to="路人乙:你好", target_cid=cid2),
            (f"{aweme_id}:{cid2}", "comment_reply"),
        )

        # Confirming top-level comment must NOT block sub-reply on same task_id + aweme_id
        da.mark("t-scope", aweme_id, "comment", da.STATUS_CONFIRMED, cid="7000000000000000300", db_path=self.db_path)
        tk, at = dc.resolve_comment_ledger_key(aweme_id, reply_to=cid1)
        self.assertIsNone(da.get_action("t-scope", tk, at, db_path=self.db_path))
        claim_res = da.claim("t-scope", tk, at, db_path=self.db_path)
        self.assertTrue(claim_res["can_send"])

    def test_run_comment_restriction_precheck_aborts_before_focus_and_marks_failed_on_send(self):
        aweme_id = "7000000000000000003"
        fake_cdp = self._make_fake_cdp()
        restricted_info = {
            "restricted": True,
            "reason": "aweme_detail_allow_comment_false",
            "source": "aweme_detail",
            "error_code": None,
            "error_category": "permission_denied",
            "human_message": "作者已关闭评论（该作品不允许评论）",
            "retryable": False,
            "detail": "allow_comment=False",
        }
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_TID_2", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": f"https://www.douyin.com/video/{aweme_id}"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "check_comment_restriction", return_value=restricted_info), \
             mock.patch.object(dc, "locate_and_prepare_input_box", side_effect=AssertionError("Must abort before locating/focusing input!")), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}), \
             mock.patch.object(dc.time, "sleep", return_value=None):
            res, code = dc.run_comment(
                _make_args(target_opt=aweme_id, text_opt="测试评论", send=True, task_id="t-restr"),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )

        self.assertEqual(code, dc.EXIT_FAILED_DEFINITE)
        self.assertFalse(res["ok"])
        self.assertFalse(res["sent"])
        self.assertEqual(res["error_category"], "permission_denied")
        self.assertIn("关闭评论", res["human_message"])
        self.assertFalse(res["retryable"])
        row = da.get_action("t-restr", aweme_id, "comment", db_path=self.db_path)
        self.assertEqual(row["status"], da.STATUS_FAILED_DEFINITE)

    def test_run_comment_backend_3002123_captures_toast_and_translates(self):
        aweme_id = "7000000000000000003"
        fake_cdp = self._make_fake_cdp()
        loc = {
            "found": True, "idx": 0, "tier": 3, "tier_label": "#comment-input-container",
            "click_point": {"x": 240.0, "y": 387.0, "offset_x": 80.0},
            "occlusion": {"ok": True, "inside": True, "in_header": False},
        }
        snap_empty = {"xhr_total": 1, "dom_item_count": 1, "header_count": 1, "audit_reliable": True, "comments": [], "dom_items": []}

        def _fake_collect_3002123(net_self, cdp_obj, include_unfinished_publish=False):
            if cdp_obj.dispatch_key.called and not net_self.publish_responses:
                net_self.publish_responses.append(
                    dc.parse_publish_payload({"status_code": 3002123, "status_msg": ""}, 200)
                )

        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_TID_2", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": f"https://www.douyin.com/video/{aweme_id}"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "check_comment_restriction", return_value={"restricted": False}), \
             mock.patch.object(dc, "read_comments_snapshot", return_value=snap_empty), \
             mock.patch.object(dc, "locate_and_prepare_input_box", return_value=loc), \
             mock.patch.object(dc, "click_and_wait_three_signals", return_value={"ready": True, "attempts": 1, "ready_ms": 120.0, "focus_class": True, "draft_mounted": True, "active_focused": True}), \
             mock.patch.object(dc, "read_draft_signals", side_effect=[
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": ""},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "限制评论测试"},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "限制评论测试"},
             ]), \
             mock.patch.object(dc.CommentNetworkCapture, "collect", _fake_collect_3002123), \
             mock.patch.object(dc.cdpmod, "capture_visible_toast", return_value="仅互关朋友可评论"), \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res, code = dc.run_comment(
                _make_args(target_opt=aweme_id, text_opt="限制评论测试", send=True, task_id="t-3002123"),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )

        self.assertEqual(code, dc.EXIT_FAILED_DEFINITE)
        self.assertFalse(res["ok"])
        self.assertEqual(res["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertEqual(res["error_code"], 3002123)
        self.assertEqual(res["error_category"], "permission_denied")
        self.assertEqual(res["human_message"], "作者限制评论（仅好友/部分用户可评或该作品已限制评论）")
        self.assertFalse(res["retryable"])
        self.assertEqual(res["toast_text"], "仅互关朋友可评论")
        self.assertTrue(res["reason"].startswith("publish_rejected:code=3002123:"))

    def test_sub_reply_dry_run_and_send_scoped_dedupe_and_ledger(self):
        aweme_id = "7000000000000000003"
        target_cid = "7000000000000000202"
        # Top-level already contains an unrelated comment by self ("示例账号"), which MUST NOT block replying to 路人甲!
        snap_with_self_top = {
            "xhr_total": 2, "dom_item_count": 2, "header_count": 2, "audit_reliable": True,
            "comments": [
                {"cid": "7000000000000000201", "author": "示例账号", "text": "我的无关顶层评论", "source": "xhr"},
                {"cid": target_cid, "author": "路人甲", "text": "请问怎么做的", "source": "xhr"},
            ],
            "dom_items": [],
        }
        find_hit = {
            "found": True,
            "target_comment": {"cid": target_cid, "author": "路人甲", "text": "请问怎么做的", "dom_idx": 1, "source": "dom_fiber"},
            "item_nonce": "titem1234567",
            "scroll_steps": 0,
            "checked_count": 2,
        }
        btn_loc = {
            "found": True, "btn_nonce": "tbtn12345678", "scrolled": False,
            "click_point": {"x": 320.0, "y": 420.0},
            "occlusion": {"ok": True, "inside": True, "in_header": False},
        }
        composer_sig = {
            "ready": True, "idx": 2, "mode": "inline", "placeholder": "回复@路人甲...",
            "reply_mode_ok": True, "focus_class": True, "draft_mounted": True, "active_focused": True,
            "target_nonce": "tin123456789", "click_point": {"x": 360.0, "y": 460.0}, "ready_ms": 150.0,
        }

        # Case 1: Dry-run with --reply-to -> does NOT trigger false dedupe, cleans up & closes reply box, zero Enter, zero ledger write
        fake_cdp = self._make_fake_cdp()
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_TID_2", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": f"https://www.douyin.com/video/{aweme_id}"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "check_comment_restriction", return_value={"restricted": False}), \
             mock.patch.object(dc, "read_comments_snapshot", return_value=snap_with_self_top), \
             mock.patch.object(dc, "scroll_and_find_comment_item", return_value=find_hit), \
             mock.patch.object(dc, "read_thread_replies_for_item", return_value={"replies": [], "dom_items": [], "xhr_count": 0, "collapsed_expand_btn": False, "audit_reliable": True}), \
             mock.patch.object(dc, "locate_and_prepare_reply_button", return_value=btn_loc), \
             mock.patch.object(dc, "click_reply_and_wait_composer", return_value=composer_sig), \
             mock.patch.object(dc, "read_draft_signals", side_effect=[
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": ""},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "楼中楼演练回复"},
             ]), \
             mock.patch.object(dc, "close_reply_composer_cleanly", return_value={"cleared": True, "closed": True}) as m_close, \
             mock.patch.object(dc.cdpmod, "clear_element_tag", return_value=None), \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res_dry, code_dry = dc.run_comment(
                _make_args(target_opt=aweme_id, text_opt="楼中楼演练回复", reply_to=target_cid, author="示例账号", dedupe="any", task_id="t-sub", screenshot="none"),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )

        self.assertEqual(code_dry, dc.EXIT_OK)
        self.assertTrue(res_dry["ok"] and res_dry["dry_run"])
        self.assertFalse(res_dry["sent"])
        self.assertEqual(res_dry["ledger_action_type"], "comment_reply")
        self.assertEqual(res_dry["ledger_target"], f"{aweme_id}:{target_cid}")
        self.assertTrue(res_dry["draft_verify"]["cleared"])
        self.assertTrue(res_dry["draft_verify"]["reply_closed"])
        m_close.assert_called_once()
        fake_cdp.dispatch_key.assert_not_called()
        self.assertIsNone(da.get_action("t-sub", f"{aweme_id}:{target_cid}", "comment_reply", db_path=self.db_path))

        # Case 2: Real --send with --reply-to -> verifies reply_id + cid + nested DOM + scoped ledger key
        def _fake_collect_reply_ok(net_self, cdp_obj, include_unfinished_publish=False):
            if cdp_obj.dispatch_key.called and not net_self.publish_responses:
                net_self.publish_responses.append(
                    dc.parse_publish_payload(
                        {"status_code": 0, "comment": {"cid": "7000000000000000401", "aweme_id": aweme_id, "reply_id": target_cid}},
                        200,
                    )
                )

        fake_cdp2 = self._make_fake_cdp()
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_TID_2", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp2), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": f"https://www.douyin.com/video/{aweme_id}"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "check_comment_restriction", return_value={"restricted": False}), \
             mock.patch.object(dc, "read_comments_snapshot", return_value=snap_with_self_top), \
             mock.patch.object(dc, "scroll_and_find_comment_item", return_value=find_hit), \
             mock.patch.object(dc, "read_thread_replies_for_item", return_value={"replies": [], "dom_items": [], "xhr_count": 0, "collapsed_expand_btn": False, "audit_reliable": True}), \
             mock.patch.object(dc, "locate_and_prepare_reply_button", return_value=btn_loc), \
             mock.patch.object(dc, "click_reply_and_wait_composer", return_value=composer_sig), \
             mock.patch.object(dc, "read_draft_signals", side_effect=[
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": ""},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "楼中楼真发回复"},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "楼中楼真发回复"},
             ]), \
             mock.patch.object(dc, "count_matching_all_dom_comments", side_effect=[0, 1, 1]), \
             mock.patch.object(dc.CommentNetworkCapture, "collect", _fake_collect_reply_ok), \
             mock.patch.object(dc.cdpmod, "clear_element_tag", return_value=None), \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res_send, code_send = dc.run_comment(
                _make_args(target_opt=aweme_id, text_opt="楼中楼真发回复", reply_to=target_cid, author="示例账号", dedupe="any", send=True, task_id="t-sub"),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )

        self.assertEqual(code_send, dc.EXIT_OK)
        self.assertTrue(res_send["ok"] and res_send["dual_verified"])
        self.assertEqual(res_send["cid"], "7000000000000000401")
        self.assertEqual(res_send["reply_id"], target_cid)
        row_sub = da.get_action("t-sub", f"{aweme_id}:{target_cid}", "comment_reply", db_path=self.db_path)
        self.assertEqual(row_sub["status"], da.STATUS_CONFIRMED)
        self.assertEqual(row_sub["cid"], "7000000000000000401")
        # Top-level comment slot remains independent
        self.assertIsNone(da.get_action("t-sub", aweme_id, "comment", db_path=self.db_path))


class TestQABugfixRegressions(unittest.TestCase):
    def test_bug5_dedupe_ignores_at_mention_in_other_users_comment_body(self):
        comments = [
            {
                "cid": "7000000000000000501",
                "author": "测试路人甲",
                "text": "@示例账号 你快来看看这条长文",
                "raw_text": "测试路人甲 @示例账号 你快来看看这条长文 2小时前",
                "source": "dom",
            },
            {
                "cid": "7000000000000000502",
                "author": "测试路人乙",
                "text": "我也来艾特一下 @示例账号",
                "raw_text": "测试路人乙 我也来艾特一下 @示例账号",
                "source": "xhr",
            },
        ]
        # Other users merely mentioning @示例账号 in body MUST NOT falsely trigger duplicate=True!
        res = dc.check_duplicate_comments(comments, author_substr="示例账号", target_text="新的独立评论", mode="any")
        self.assertFalse(res["duplicate"])
        self.assertEqual(res["author_matches_count"], 0)
        self.assertIsNone(res["matched_comment"])

        # When 示例账号 IS the actual author, duplicate=True MUST still fire
        comments_with_self = comments + [
            {
                "cid": "7000000000000000503",
                "author": "示例账号🐙",
                "text": "我自己的真实评论",
                "raw_text": "示例账号🐙 我自己的真实评论",
                "source": "dom",
            }
        ]
        res_hit = dc.check_duplicate_comments(comments_with_self, author_substr="示例账号", target_text="另一条", mode="any")
        self.assertTrue(res_hit["duplicate"])
        self.assertEqual(res_hit["author_matches_count"], 1)
        self.assertEqual(res_hit["matched_comment"]["cid"], "7000000000000000503")

    def test_bug5_article_target_page_type_and_cli_flags(self):
        url_id, aid_id, hint_id = dc.parse_target("7000000000000000009", "article")
        self.assertEqual(url_id, "https://www.douyin.com/article/7000000000000000009")
        self.assertEqual(aid_id, "7000000000000000009")
        self.assertEqual(hint_id, "article")

        fake_cdp = mock.MagicMock()
        fake_cdp.call_js_fn.return_value = "video"
        # aweme_type == 163 overrides URL fallback
        self.assertEqual(dc.detect_page_type(fake_cdp, detail_info={"aweme_type": 163}), "article")
        # /article/ URL detected via JS
        fake_cdp.call_js_fn.return_value = "article"
        self.assertEqual(dc.detect_page_type(fake_cdp, detail_info=None), "article")

        parser = argparse.ArgumentParser()
        dc.add_comment_arguments(parser)
        args = parser.parse_args(["7000000000000000009", "长文测试", "--type", "article", "--timeout", "30", "--heartbeat", "3"])
        self.assertEqual(args.type, "article")
        self.assertEqual(args.timeout, 30.0)
        self.assertEqual(args.heartbeat, 3.0)

    def test_bug1_note_sub_reply_composer_note_main_mode_and_cleanup(self):
        fake_cdp = mock.MagicMock()
        seen_calls = []

        def _fake_call_js_fn(fn_decl, args=None, timeout=15.0):
            seen_calls.append((fn_decl, args))
            if "document.activeElement.blur" in fn_decl:
                return True
            if "setAttribute" in fn_decl:
                return True
            return {
                "mounted": True,
                "idx": 1,
                "mode": "note_main",
                "placeholder": "留下你的精彩评论吧",
                "reply_mode_ok": True,
                "focus_class": True,
                "draft_mounted": True,
                "active_focused": True,
                "ready": True,
                "rect": {"x": 928.0, "y": 637.0, "width": 298.0, "height": 44.0, "top": 637.0, "bottom": 681.0, "left": 928.0, "right": 1226.0},
                "right_ct_rect": None,
            }

        fake_cdp.call_js_fn.side_effect = _fake_call_js_fn

        with mock.patch.object(dc.cdpmod, "make_target_nonce", return_value="tin_note_main_1"), \
             mock.patch.object(dc.time, "sleep", return_value=None):
            sig = dc.click_reply_and_wait_composer(
                fake_cdp,
                item_nonce="titem_note_1",
                reply_btn_loc={"click_point": {"x": 1000.0, "y": 400.0}},
                target_author="测试用户",
                timeout_sec=1.0,
                page_type="note",
            )

        self.assertTrue(sig["ready"])
        self.assertEqual(sig["mode"], "note_main")
        self.assertEqual(sig["target_nonce"], "tin_note_main_1")
        # Blurred pre-existing focus before clicking '回复'
        self.assertTrue(any("document.activeElement.blur" in fn for fn, _ in seen_calls))
        # Enabled Priority 3 note_main mode on /note/ via structured JSON args (zero eval_js interpolation)
        self.assertTrue(any(isinstance(a, dict) and a.get("allow_note_main") is True for _, a in seen_calls))
        # Tagged the exact focused bottom main composer by index (not inline inside item)
        tag_calls = [a for fn, a in seen_calls if "setAttribute" in fn and isinstance(a, dict)]
        self.assertEqual(len(tag_calls), 1)
        self.assertEqual(tag_calls[0].get("idx"), 1)
        self.assertNotIn("item_nonce", tag_calls[0])

        # Cleanup on note_main MUST NOT re-click '回复' button (which would re-enter reply mode!)
        fake_cdp2 = mock.MagicMock()
        with mock.patch.object(dc, "clear_draft_editor", return_value=True) as m_clr, \
             mock.patch.object(dc.time, "sleep", return_value=None):
            res_cln = dc.close_reply_composer_cleanly(
                fake_cdp2,
                input_idx=1,
                input_nonce="tin_note_main_1",
                item_nonce="titem_note_1",
                reply_btn_nonce="tbtn_note_1",
                reply_mode="note_main",
            )
        self.assertTrue(res_cln["cleared"] and res_cln["closed"])
        m_clr.assert_called_once()
        fake_cdp2.human_click.assert_not_called()

    def test_bug1_and_bug3_note_tab_polling_visible_scroll_and_budget_timeout(self):
        # 1. expand_comment_section on /note/ polls until right-panel '评论(1.2万)' tab mounts & clicks it
        fake_cdp = mock.MagicMock()
        fake_net = mock.MagicMock()
        captured_tab_fns = []

        def _fake_note_call(fn_decl, args=None, timeout=15.0):
            if isinstance(args, dict) and "count_items" in args:
                if args["count_items"]:
                    return 7
                return {"has_list": False, "has_input": False}
            if "comment_tab_not_found" in fn_decl:
                captured_tab_fns.append(fn_decl)
                if len(captured_tab_fns) == 1:
                    return {"clicked": False, "reason": "comment_tab_not_found"}
                return {"clicked": True, "label": "评论(1.2万)", "rect": [1020, 236, 68, 45]}
            return 7

        fake_cdp.call_js_fn.side_effect = _fake_note_call
        with mock.patch.object(dc.time, "sleep", return_value=None):
            panel = dc.expand_comment_section(fake_cdp, fake_net, "note")
        self.assertEqual(panel["action"], "note_click_comment_tab")
        self.assertTrue(panel["clicked"])
        self.assertEqual(panel["label"], "评论(1.2万)")
        self.assertEqual(panel["visible_items"], 7)
        self.assertEqual(len(captured_tab_fns), 2)
        self.assertIn("[万wW]?", captured_tab_fns[0])

        # 2. scroll_visible_comment_list tags exact visible comment-list and clears tag after human_scroll
        scroll_cdp = mock.MagicMock()
        scroll_cdp.call_js_fn.return_value = True
        with mock.patch.object(dc.cdpmod, "make_target_nonce", return_value="tlist_vis_1"), \
             mock.patch.object(dc.cdpmod, "human_scroll", return_value={"moved": True, "reached_edge": False}) as m_hs, \
             mock.patch.object(dc.cdpmod, "clear_element_tag") as m_untag:
            sc_res = dc.scroll_visible_comment_list(scroll_cdp, delta_y=480)
        self.assertTrue(sc_res["moved"])
        m_hs.assert_called_once_with(scroll_cdp, delta_y=480, target_selector=f'[{dc.cdpmod.TARGET_TAG_ATTR}="tlist_vis_1"]')
        m_untag.assert_called_once_with(scroll_cdp, "tlist_vis_1")

        # 3. scroll_and_find_comment_item finds target after multi-scroll (tolerating 1 stalled edge tick)
        target_cid = "7000000000000000625"
        snaps = [
            {"found_list": True, "reached_end": False, "items": [{"dom_idx": 0, "cid": "7000000000000000601", "author": "甲", "text": "第一页"}]},
            {"found_list": True, "reached_end": False, "items": [{"dom_idx": 0, "cid": "7000000000000000601", "author": "甲", "text": "第一页"}]},
            {"found_list": True, "reached_end": False, "items": [{"dom_idx": 1, "cid": target_cid, "author": "目标用户", "text": "第25条评论"}]},
        ]
        scroll_returns = [
            {"moved": False, "reached_edge": True},  # 1st edge stall tolerated while XHR loads!
            {"moved": True, "reached_edge": False},
        ]
        net_mock = mock.MagicMock()
        net_mock.comment_lists = []
        net_mock.reply_lists = []
        with mock.patch.object(dc, "collect_dom_comment_items_with_meta", side_effect=snaps), \
             mock.patch.object(dc, "scroll_visible_comment_list", side_effect=scroll_returns), \
             mock.patch.object(dc.cdpmod, "make_target_nonce", return_value="titem_hit_25"):
            hit = dc.scroll_and_find_comment_item(scroll_cdp, net_mock, aweme_id="7000000000000000004", query=target_cid, max_scrolls=10)
        self.assertTrue(hit["found"])
        self.assertEqual(hit["target_comment"]["cid"], target_cid)
        self.assertEqual(hit["scroll_steps"], 2)

        # 4. ActionBudget timeout stops scroll cleanly with timed_out=True and emits stderr heartbeat
        budget = dc.ActionBudget(timeout_s=0.001, heartbeat_s=0.001)
        budget.started_at = dc.time.monotonic() - 10.0
        budget.last_heartbeat_at = dc.time.monotonic() - 10.0
        with mock.patch.object(dc, "collect_dom_comment_items_with_meta", return_value={"found_list": True, "reached_end": False, "items": []}), \
             mock.patch.object(dc, "scroll_visible_comment_list", return_value={"moved": True, "reached_edge": False}), \
             mock.patch.object(dc.cdpmod, "emit_heartbeat") as m_hb:
            miss = dc.scroll_and_find_comment_item(scroll_cdp, net_mock, aweme_id="7000000000000000004", query="不存在", max_scrolls=10, budget=budget)
        self.assertFalse(miss["found"])
        self.assertTrue(miss["timed_out"])
        self.assertEqual(miss["reason"], "timeout_exceeded")
        self.assertGreaterEqual(m_hb.call_count, 1)

    def test_bug1_and_bug3_note_tab_cdp_click_fallback_scrolltop_fallback_and_missing_list_guard(self):
        # 1. expand_comment_section triggers trusted cdp.human_click fallback when JS pick.click() doesn't open list
        fake_cdp = mock.MagicMock()
        fake_net = mock.MagicMock()

        def _call_cdp_fb(fn_decl, args=None, timeout=15.0):
            if isinstance(args, dict) and "count_items" in args:
                if args["count_items"]:
                    return 7 if fake_cdp.human_click.called else -1
                return {"has_list": False, "has_input": False}
            if "comment_tab_not_found" in fn_decl:
                return {"clicked": True, "label": "评论(60022)", "rect": [1020, 236, 52, 45]}
            return 7 if fake_cdp.human_click.called else -1

        fake_cdp.call_js_fn.side_effect = _call_cdp_fb
        t_seq = [100.0 + i * 0.25 for i in range(40)]
        real_budget = dc.ActionBudget(timeout_s=30.0, heartbeat_s=0.0)
        with mock.patch.object(dc.time, "time", side_effect=t_seq), \
             mock.patch.object(dc.time, "sleep", return_value=None):
            panel = dc.expand_comment_section(fake_cdp, fake_net, "note", budget=real_budget)
        self.assertTrue(panel["clicked"])
        self.assertTrue(panel.get("cdp_click_fallback"))
        self.assertEqual(panel.get("visible_items"), 7)
        fake_cdp.human_click.assert_called_once_with(1046.0, 258.5)
        inf_budget = dc.ActionBudget(timeout_s=0.0, heartbeat_s=0.0)
        self.assertEqual(inf_budget.remaining(), float("inf"))

        # 2. scroll_visible_comment_list uses scrollTop + Event('scroll') fallback when wheel returns moved=False
        fb_cdp = mock.MagicMock()
        fb_cdp.call_js_fn.side_effect = [
            True,
            {"moved": True, "top_before": 0, "top": 620, "max_top": 1800, "reached_edge": False, "found": True},
        ]
        with mock.patch.object(dc.cdpmod, "make_target_nonce", return_value="tlist_fb_1"), \
             mock.patch.object(dc.cdpmod, "human_scroll", return_value={"moved": False, "reached_edge": False}), \
             mock.patch.object(dc.cdpmod, "clear_element_tag") as m_untag:
            sc_fb = dc.scroll_visible_comment_list(fb_cdp, delta_y=620)
        self.assertTrue(sc_fb["moved"])
        self.assertEqual(sc_fb.get("fallback"), "scrollTop")
        self.assertEqual(sc_fb.get("scroll_top_after"), 620)
        self.assertTrue(any("dispatchEvent(new Event('scroll'" in str(c.args[0]) for c in fb_cdp.call_js_fn.call_args_list))
        m_untag.assert_called_once_with(fb_cdp, "tlist_fb_1")

        # 3a. scroll_and_find_comment_item retries expand_comment_section once if list is initially invisible and recovers
        rec_cdp = mock.MagicMock()
        rec_cdp.call_js_fn.return_value = True
        net_mock = mock.MagicMock()
        net_mock.comment_lists = []
        net_mock.reply_lists = []
        target_cid = "7000000000000000701"
        with mock.patch.object(dc, "collect_dom_comment_items_with_meta", side_effect=[
                 {"found_list": False, "reached_end": False, "items": []},
                 {"found_list": True, "reached_end": False, "items": [{"dom_idx": 0, "cid": target_cid, "author": "测试用户", "text": "恢复命中"}]},
             ]), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "note_click_comment_tab", "clicked": True}) as m_exp, \
             mock.patch.object(dc.cdpmod, "make_target_nonce", return_value="titem_rec_1"):
            hit = dc.scroll_and_find_comment_item(rec_cdp, net_mock, aweme_id="7000000000000000004", query=target_cid, page_type="note")
        self.assertTrue(hit["found"])
        self.assertEqual(hit["target_comment"]["cid"], target_cid)
        m_exp.assert_called_once()

        # 3b. If visible comment list stays absent after retry, fails fast instead of burning 30s timeout with checked=0
        with mock.patch.object(dc, "collect_dom_comment_items_with_meta", return_value={"found_list": False, "reached_end": False, "items": []}), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "note_click_comment_tab", "clicked": False}) as m_exp2, \
             mock.patch.object(dc, "scroll_visible_comment_list", side_effect=AssertionError("Must not spin scrolls when list is not visible!")):
            miss = dc.scroll_and_find_comment_item(rec_cdp, net_mock, aweme_id="7000000000000000004", query=target_cid, page_type="note")
        self.assertFalse(miss["found"])
        self.assertFalse(miss["timed_out"])
        self.assertEqual(miss["reason"], "comment_list_not_visible")
        self.assertEqual(miss["scroll_steps"], 0)
        m_exp2.assert_called_once()

    def test_bug6_check_safety_delegates_to_cdpmod(self):
        fake_cdp = mock.MagicMock()
        sentinel = {"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/search/python?type=user"}
        with mock.patch.object(dc.cdpmod, "check_safety", return_value=sentinel) as m_cs:
            out = dc.check_safety(fake_cdp)
        self.assertEqual(out, sentinel)
        m_cs.assert_called_once_with(fake_cdp)

    def test_modal_reply_banner_satisfies_three_signals_and_notification_jump_fallback(self):
        """Regression: modal reply banner satisfies check_three_signals without focus_class, and buried cid falls back to notification jump."""
        # 1. check_three_signals still rejects missing focus_class on regular page
        self.assertFalse(dc.check_three_signals({"focus_class": False, "draft_mounted": True, "active_focused": True}))
        # 2. check_three_signals accepts modal reply_banner + draft_mounted + active_focused
        self.assertTrue(dc.check_three_signals({
            "focus_class": False,
            "reply_banner": "回复@测试好友: @测试账号",
            "in_modal": True,
            "draft_mounted": True,
            "active_focused": True,
        }))
        # 3. Still rejects if active_focused or draft_mounted is False even with reply_banner
        self.assertFalse(dc.check_three_signals({
            "focus_class": False,
            "reply_banner": "回复@测试好友: @测试账号",
            "in_modal": True,
            "draft_mounted": True,
            "active_focused": False,
        }))

    def test_universal_slate_lexical_composer_readiness_and_injected_cdp_client(self):
        """Phase 4: Slate/editor-kit/Lexical composers pass check_three_signals without Draft.js hard-lock,
        and injected cdp_client reuses single session without parking or closing."""
        for engine in ("slate", "slate_editor_kit", "lexical", "aria_textbox", "textarea"):
            self.assertTrue(
                dc.check_three_signals({
                    "focus_class": False,
                    "draft_mounted": True,
                    "editor_engine": engine,
                    "active_focused": True,
                }),
                msg=engine,
            )
            self.assertFalse(
                dc.check_three_signals({
                    "focus_class": False,
                    "draft_mounted": True,
                    "editor_engine": engine,
                    "active_focused": False,
                }),
                msg=engine,
            )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "state.db"
            _init_temp_state_db(db_path)
            env_file = tmp / "send.env"
            env_file.write_text("DOUYIN_BOT_ALLOW_SEND=1\n", encoding="utf-8")

            shared_cdp = mock.MagicMock()
            shared_cdp.target_id = "SHARED_WORK_1"
            shared_cdp.events = []
            shared_cdp.eval_js.return_value = "https://www.douyin.com/video/7000000000000000003"
            shared_cdp.call_js_fn.return_value = True

            loc = {
                "found": True, "idx": 0, "tier": 3, "tier_label": "#comment-input-container",
                "click_point": {"x": 240.0, "y": 387.0, "offset_x": 80.0},
                "occlusion": {"ok": True, "inside": True, "in_header": False},
            }
            snap = {"xhr_total": 1, "dom_item_count": 1, "header_count": 1, "audit_reliable": True, "comments": [], "dom_items": []}
            with mock.patch.object(dc, "get_work_tab", side_effect=AssertionError("Must not call get_work_tab when cdp_client injected")), \
                 mock.patch.object(dc, "CDPClient", side_effect=AssertionError("Must not construct CDPClient when cdp_client injected")), \
                 mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/video/7000000000000000003"}), \
                 mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
                 mock.patch.object(dc, "detect_page_type", return_value="video"), \
                 mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
                 mock.patch.object(dc, "check_comment_restriction", return_value={"restricted": False}), \
                 mock.patch.object(dc, "read_comments_snapshot", return_value=snap), \
                 mock.patch.object(dc, "locate_and_prepare_input_box", return_value=loc), \
                 mock.patch.object(dc, "click_and_wait_three_signals", return_value={"ready": True, "attempts": 1, "ready_ms": 110.0, "focus_class": False, "draft_mounted": True, "editor_engine": "slate", "active_focused": True}), \
                 mock.patch.object(dc, "read_draft_signals", side_effect=[
                     {"exists": True, "focus_class": False, "draft_mounted": True, "editor_engine": "slate", "active_focused": True, "draft_text": ""},
                     {"exists": True, "focus_class": False, "draft_mounted": True, "editor_engine": "slate", "active_focused": True, "draft_text": "单会话评论演练"},
                 ]), \
                 mock.patch.object(dc, "clear_draft_editor", return_value=True), \
                 mock.patch.object(dc, "park_work_and_refocus_chat", side_effect=AssertionError("Must not park shared work session")):
                res, code = dc.run_comment(
                    _make_args(target_opt="7000000000000000003", text_opt="单会话评论演练", screenshot="none"),
                    db_path=db_path,
                    send_env_file=env_file,
                    cdp_client=shared_cdp,
                )

            self.assertEqual(code, dc.EXIT_OK)
            self.assertTrue(res["ok"] and res["dry_run"])
            self.assertTrue(res["park"]["shared_session"])
            shared_cdp.close.assert_not_called()


class TestIssue1HotVideoReceiptRecoveryAndInsertIds(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "state.db"
        _init_temp_state_db(self.db_path)
        self.env_file = self.tmp / "send.env"
        self.env_file.write_text("DOUYIN_BOT_ALLOW_SEND=1\n", encoding="utf-8")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _make_fake_cdp(self, url: str = "https://www.douyin.com/video/7000000000000000003"):
        fake = mock.MagicMock()
        fake.target_id = "WORK_ISSUE1"
        fake.events = []
        fake.eval_js.side_effect = lambda expr, **kw: url if "location.href" in expr else True
        fake.capture_jpeg.return_value = {"path": str(self.tmp / "diag_issue1.jpg"), "bytes": 23456}
        return fake

    def test_classify_publish_outcome_evicted_body_dom_cid_and_insert_ids_matrix(self):
        # 1. Evicted XHR body + DOM Fiber cid + insert_ids_verified -> dual-confirmed CONFIRMED with cid!
        p_evicted = dc.parse_publish_payload(
            None, 200, body_fetch_error="RuntimeError('No resource with given identifier')", body_evicted=True
        )
        self.assertTrue(p_evicted["body_evicted"])
        o1 = dc.classify_publish_outcome(
            p_evicted,
            dom_matched=True,
            dom_cid="7000000000000000701",
            insert_ids_verified=True,
        )
        self.assertTrue(o1["ok"])
        self.assertEqual(o1["ledger_status"], da.STATUS_CONFIRMED)
        self.assertEqual(o1["exit_code"], dc.EXIT_OK)
        self.assertEqual(o1["cid"], "7000000000000000701")
        self.assertTrue(o1["dual_verified"])
        self.assertTrue(o1["insert_ids_verified"])
        self.assertEqual(o1["reason"], "dual_verified_dom_fiber_and_insert_ids")

        # 2. Evicted XHR body + DOM Fiber cid (even if insert_ids wasn't available, e.g. sub-reply) -> CONFIRMED with cid!
        o2 = dc.classify_publish_outcome(
            p_evicted,
            dom_matched=True,
            dom_cid="7000000000000000702",
            dom_reply_id="7000000000000000201",
            insert_ids_verified=False,
        )
        self.assertTrue(o2["ok"])
        self.assertEqual(o2["ledger_status"], da.STATUS_CONFIRMED)
        self.assertEqual(o2["cid"], "7000000000000000702")
        self.assertEqual(o2["reply_id"], "7000000000000000201")
        self.assertEqual(o2["reason"], "dom_fiber_confirmed_evicted_xhr")

        # 3. Hot-sort hid DOM item, but insert_ids verified candidate cid -> CONFIRMED with cid!
        o3 = dc.classify_publish_outcome(
            None,
            dom_matched=False,
            dom_cid="7000000000000000703",
            insert_ids_verified=True,
        )
        self.assertTrue(o3["ok"])
        self.assertEqual(o3["ledger_status"], da.STATUS_CONFIRMED)
        self.assertEqual(o3["cid"], "7000000000000000703")
        self.assertEqual(o3["reason"], "confirmed_by_insert_ids")

        # 4. Authoritative XHR status_code=0 + cid MUST NOT downgrade when insert_ids has transient failure
        p_ok = dc.parse_publish_payload({"status_code": 0, "comment": {"cid": "7000000000000000704"}}, 200)
        o4 = dc.classify_publish_outcome(p_ok, dom_matched=False, insert_ids_verified=False)
        self.assertTrue(o4["ok"])
        self.assertEqual(o4["ledger_status"], da.STATUS_CONFIRMED)
        self.assertEqual(o4["cid"], "7000000000000000704")

        # 5. Evicted XHR body + no DOM match -> UNKNOWN_NEED_AUDIT with precise evicted_publish_body reason
        o5 = dc.classify_publish_outcome(p_evicted, dom_matched=False)
        self.assertFalse(o5["ok"])
        self.assertEqual(o5["ledger_status"], da.STATUS_UNKNOWN_NEED_AUDIT)
        self.assertEqual(o5["exit_code"], dc.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(o5["reason"], "evicted_publish_body+dom_not_matched")

        # 6. Explicit backend rejection STILL overrides optimistic DOM Fiber cid!
        p_rej = dc.parse_publish_payload({"status_code": 2154, "status_msg": "操作频繁"}, 200)
        o6 = dc.classify_publish_outcome(p_rej, dom_matched=True, dom_cid="7000000000000000706")
        self.assertFalse(o6["ok"])
        self.assertEqual(o6["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertIsNone(o6["cid"])

    def test_extract_new_dom_comment_cid_filters_before_cids_and_prefers_author(self):
        before = {"7000000000000000101", "7000000000000000102"}
        dom_items = [
            {"cid": "7000000000000000101", "author": "示例账号", "text": "同文旧评论"},
            {"cid": "7000000000000000103", "author": "路人甲", "text": "同文旧评论"},
            {"cid": "7000000000000000104", "author": "示例账号🐙", "text": "同文旧评论"},
        ]
        cid, rid = dc.extract_new_dom_comment_cid(dom_items, "同文旧评论", before, author_hint="示例账号")
        self.assertEqual(cid, "7000000000000000104")
        self.assertEqual(rid, "")

    def test_run_comment_evicted_xhr_recovers_cid_via_dom_fiber_and_insert_ids(self):
        aweme_id = "7000000000000000003"
        recovered_cid = "7000000000000000711"
        fake_cdp = self._make_fake_cdp(f"https://www.douyin.com/video/{aweme_id}")

        def _on_dispatch_key(key, *a, **kw):
            if key == "Enter":
                fake_cdp.events.extend([
                    {
                        "method": "Network.requestWillBeSent",
                        "params": {"requestId": "pub_ev_1", "type": "XHR", "request": {"method": "POST", "url": "https://www.douyin.com/aweme/v1/web/comment/publish?aid=6383"}},
                    },
                    {
                        "method": "Network.responseReceived",
                        "params": {"requestId": "pub_ev_1", "type": "XHR", "response": {"status": 200, "url": "https://www.douyin.com/aweme/v1/web/comment/publish?aid=6383", "headers": {"content-type": "application/json"}}},
                    },
                    {
                        "method": "Network.loadingFinished",
                        "params": {"requestId": "pub_ev_1", "encodedDataLength": 512},
                    },
                ])

        def _fake_call(method, params=None, timeout=15.0):
            if method == "Network.getResponseBody":
                raise RuntimeError("CDP Network.getResponseBody error: {'code': -32000, 'message': 'No resource with given identifier found'}")
            if method == "Network.getCookies":
                return {"cookies": [{"name": "sessionid"}]}
            return {}

        fake_cdp.dispatch_key.side_effect = _on_dispatch_key
        fake_cdp.call.side_effect = _fake_call
        loc = {
            "found": True, "idx": 0, "tier": 2, "tier_label": "#merge-all-comment-container",
            "click_point": {"x": 240.0, "y": 387.0, "offset_x": 80.0},
            "occlusion": {"ok": True, "inside": True, "in_header": False},
        }
        snap_before = {
            "xhr_total": 4831, "dom_item_count": 14, "header_count": 4831, "audit_reliable": True,
            "comments": [{"cid": "7000000000000000101", "author": "热评用户", "text": "前排热评", "source": "xhr"}],
            "dom_items": [{"cid": "7000000000000000101", "author": "热评用户", "text": "前排热评", "source": "dom_fiber"}],
        }
        snap_after = {
            "xhr_total": 4831, "dom_item_count": 15, "header_count": 4832, "audit_reliable": True,
            "comments": snap_before["comments"],
            "dom_items": [
                {"cid": recovered_cid, "author": "示例账号", "text": "万评视频评论回执恢复测试", "source": "dom_fiber"},
                *snap_before["dom_items"],
            ],
        }
        insert_ok = {
            "attempted": True,
            "ok": True,
            "http_status": 200,
            "status_code": 0,
            "total": 4832,
            "matched": True,
            "matched_index": 0,
            "pinned_comment": {"cid": recovered_cid, "text": "万评视频评论回执恢复测试"},
        }

        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_ISSUE1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": f"https://www.douyin.com/video/{aweme_id}"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "check_comment_restriction", return_value={"restricted": False}), \
             mock.patch.object(dc, "read_comments_snapshot", side_effect=[snap_before, snap_after, snap_after]), \
             mock.patch.object(dc, "locate_and_prepare_input_box", return_value=loc), \
             mock.patch.object(dc, "click_and_wait_three_signals", return_value={"ready": True, "attempts": 1, "ready_ms": 95.0, "focus_class": True, "draft_mounted": True, "active_focused": True}), \
             mock.patch.object(dc, "read_draft_signals", side_effect=[
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": ""},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "万评视频评论回执恢复测试"},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "万评视频评论回执恢复测试"},
             ]), \
             mock.patch.object(dc, "verify_comment_by_insert_ids", return_value=insert_ok) as m_ins, \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res, code = dc.run_comment(
                _make_args(target_opt=aweme_id, text_opt="万评视频评论回执恢复测试", author="示例账号", send=True, task_id="t_issue1_evicted"),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )

        self.assertEqual(code, dc.EXIT_OK)
        self.assertTrue(res["ok"] and res["sent"])
        self.assertEqual(res["cid"], recovered_cid)
        self.assertEqual(res["dom_cid"], recovered_cid)
        self.assertTrue(res["insert_ids_verified"])
        self.assertTrue(res["dual_verified"])
        self.assertTrue(res["publish_xhr"]["body_evicted"])
        self.assertGreaterEqual(fake_cdp.pause_media.call_count, 2)
        m_ins.assert_called_once()
        row = da.get_action("t_issue1_evicted", aweme_id, "comment", db_path=self.db_path)
        self.assertEqual(row["status"], da.STATUS_CONFIRMED)
        self.assertEqual(row["cid"], recovered_cid)

    def test_run_comment_dynamic_wait_extends_past_5_5s_and_unknown_attaches_diag_screenshot(self):
        aweme_id = "7000000000000000003"
        late_cid = "7000000000000000712"
        loc = {
            "found": True, "idx": 0, "tier": 2, "tier_label": "#merge-all-comment-container",
            "click_point": {"x": 240.0, "y": 387.0, "offset_x": 80.0},
            "occlusion": {"ok": True, "inside": True, "in_header": False},
        }
        snap_empty = {"xhr_total": 5000, "dom_item_count": 12, "header_count": 5000, "audit_reliable": True, "comments": [], "dom_items": []}

        # Part A: Publish XHR stays in-flight until t_enter + 7.2s (> old 5.5s cutoff) -> dynamic wait extends to 12s and confirms!
        clock = [1000.0]

        def _fake_time():
            return clock[0]

        fake_cdp1 = self._make_fake_cdp(f"https://www.douyin.com/video/{aweme_id}")

        def _fake_pump(dur=0.3):
            clock[0] += 1.2

        fake_cdp1.pump_events.side_effect = _fake_pump

        def _fake_collect_slow(net_self, cdp_obj, include_unfinished_publish=False):
            if cdp_obj.dispatch_key.called:
                if not net_self.publish_requests:
                    net_self.publish_requests.append({"request_id": "slow_pub_1", "method": "POST", "url": "https://www.douyin.com/aweme/v1/web/comment/publish"})
                # While still in-flight before 11.2s, unfinished flag MUST NOT be set inside loop!
                if not net_self.publish_responses and clock[0] < 1011.0:
                    self.assertFalse(include_unfinished_publish)
                if clock[0] >= 1007.2 and not net_self.publish_responses:
                    net_self.publish_responses.append(
                        dc.parse_publish_payload({"status_code": 0, "comment": {"cid": late_cid, "aweme_id": aweme_id}}, 200)
                    )

        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_ISSUE1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp1), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": f"https://www.douyin.com/video/{aweme_id}"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "check_comment_restriction", return_value={"restricted": False}), \
             mock.patch.object(dc, "read_comments_snapshot", return_value=snap_empty), \
             mock.patch.object(dc, "locate_and_prepare_input_box", return_value=loc), \
             mock.patch.object(dc, "click_and_wait_three_signals", return_value={"ready": True, "attempts": 1, "ready_ms": 95.0, "focus_class": True, "draft_mounted": True, "active_focused": True}), \
             mock.patch.object(dc, "read_draft_signals", side_effect=[
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": ""},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "慢网回执测试"},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "慢网回执测试"},
             ]), \
             mock.patch.object(dc.CommentNetworkCapture, "collect", _fake_collect_slow), \
             mock.patch.object(dc, "verify_comment_by_insert_ids", return_value={"attempted": True, "ok": True, "http_status": 200, "status_code": 0, "matched": True}), \
             mock.patch.object(dc.time, "time", side_effect=_fake_time), \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res_slow, code_slow = dc.run_comment(
                _make_args(target_opt=aweme_id, text_opt="慢网回执测试", send=True, task_id="t_issue1_slow"),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )

        self.assertEqual(code_slow, dc.EXIT_OK)
        self.assertEqual(res_slow["cid"], late_cid)
        self.assertTrue(res_slow["insert_ids_verified"])
        self.assertTrue(res_slow["dual_verified"])

        # Part B: Genuine UNKNOWN_NEED_AUDIT captures diagnostic screenshot into payload!
        clock2 = [2000.0]
        fake_cdp2 = self._make_fake_cdp(f"https://www.douyin.com/video/{aweme_id}")
        fake_cdp2.pump_events.side_effect = lambda dur=0.3: clock2.__setitem__(0, clock2[0] + 1.5)
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_ISSUE1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp2), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": f"https://www.douyin.com/video/{aweme_id}"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "check_comment_restriction", return_value={"restricted": False}), \
             mock.patch.object(dc, "read_comments_snapshot", return_value=snap_empty), \
             mock.patch.object(dc, "locate_and_prepare_input_box", return_value=loc), \
             mock.patch.object(dc, "click_and_wait_three_signals", return_value={"ready": True, "attempts": 1, "ready_ms": 95.0, "focus_class": True, "draft_mounted": True, "active_focused": True}), \
             mock.patch.object(dc, "read_draft_signals", side_effect=[
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": ""},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "未知回执截图测试"},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "未知回执截图测试"},
             ]), \
             mock.patch.object(dc.time, "time", side_effect=lambda: clock2[0]), \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res_unk, code_unk = dc.run_comment(
                _make_args(target_opt=aweme_id, text_opt="未知回执截图测试", send=True, task_id="t_issue1_unk_diag"),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )

        self.assertEqual(code_unk, dc.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(res_unk["ledger_status"], da.STATUS_UNKNOWN_NEED_AUDIT)
        self.assertEqual(res_unk["diag_screenshot"], str(self.tmp / "diag_issue1.jpg"))
        self.assertEqual(res_unk["diag_bytes"], 23456)
        self.assertEqual(res_unk["diag_hint"]["aweme_id"], aweme_id)


class TestIssue16CommentDedupeAndAudit(unittest.TestCase):
    """Issue #16: default --dedupe same-text, exact author/uid matching, empty-author warning & exhaustive hot-post audit."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "state.db"
        _init_temp_state_db(self.db_path)
        self.env_file = self.tmp / "send.env"
        self.env_file.write_text("DOUYIN_BOT_ALLOW_SEND=1\n", encoding="utf-8")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _make_fake_cdp(self, url: str = "https://www.douyin.com/video/7000000000000000003"):
        fake = mock.MagicMock()
        fake.target_id = "WORK_ISSUE16"
        fake.events = []
        fake.eval_js.side_effect = lambda expr, **kw: url if "location.href" in expr else True
        fake.capture_jpeg.return_value = {"path": str(self.tmp / "dry16.jpg"), "bytes": 4096}
        return fake

    def test_default_dedupe_mode_is_same_text_in_cli_and_helper(self):
        parser = argparse.ArgumentParser()
        dc.add_comment_arguments(parser)
        parsed = parser.parse_args(["7000000000000000003", "第二条不同评论"])
        self.assertEqual(parsed.dedupe, "same-text")

        # Helper default mode is also "same-text"
        comments = [
            {"cid": "7000000000000000801", "author": "示例账号🐙", "text": "第一条评论", "source": "xhr"},
        ]
        res_diff = dc.check_duplicate_comments(comments, "示例账号", "第二条不同评论")
        self.assertEqual(res_diff["mode"], "same-text")
        self.assertTrue(res_diff["enabled"])
        self.assertIsNone(res_diff["skipped_reason"])
        self.assertFalse(res_diff["duplicate"])

        res_same = dc.check_duplicate_comments(comments, "示例账号", "第一条评论")
        self.assertTrue(res_same["duplicate"])
        self.assertEqual(res_same["matched_comment"]["cid"], "7000000000000000801")

        # Explicit --dedupe any still works
        parsed_any = parser.parse_args(["7000000000000000003", "第二条不同评论", "--dedupe", "any"])
        self.assertEqual(parsed_any.dedupe, "any")

    def test_exact_author_matching_blocks_substring_false_positives_and_keeps_trailing_emoji(self):
        # "小星" MUST NEVER match "小星辰", "爱看小星", "小星2", "小星_1", or "小星_"
        strangers = [
            {"cid": "7000000000000000811", "author": "小星辰", "text": "同一条评论文案", "source": "xhr"},
            {"cid": "7000000000000000812", "author": "爱看小星", "text": "同一条评论文案", "source": "xhr"},
            {"cid": "7000000000000000813", "author": "小星2", "text": "同一条评论文案", "source": "xhr"},
            {"cid": "7000000000000000814", "author": "小星2✨", "text": "同一条评论文案", "source": "xhr"},
            {"cid": "7000000000000000815", "author": "小星_bot", "text": "同一条评论文案", "source": "xhr"},
            {"cid": "7000000000000000816", "author": "✨小星", "text": "同一条评论文案", "source": "xhr"},
        ]
        for mode in ("any", "same-text"):
            res = dc.check_duplicate_comments(strangers, "小星", "同一条评论文案", mode=mode)
            self.assertFalse(res["duplicate"], msg=f"mode={mode} falsely matched stranger")
            self.assertEqual(res["author_matches_count"], 0)

        # Trailing decorative emojis / case-insensitive / whitespace trimming MUST still match
        positive_cases = [
            ("示例账号", "示例账号🐙"),
            ("示例账号", "示例账号"),
            ("示例账号", "  示例账号 🐙✨ "),
            ("示例账号🐙", "示例账号"),
            ("Alice", "alice✨"),
            ("Alice", "ALICE"),
            ("小星", "小星⭐"),
        ]
        for caller_author, comment_author in positive_cases:
            c_list = [{"cid": "7000000000000000820", "author": comment_author, "text": "测试文案", "source": "xhr"}]
            res = dc.check_duplicate_comments(c_list, caller_author, "测试文案", mode="same-text")
            self.assertTrue(res["duplicate"], msg=f"Expected {caller_author!r} to match {comment_author!r}")

        # Different explicit trailing emojis MUST NOT cross-match
        diff_emoji = [{"cid": "7000000000000000821", "author": "示例账号🐱", "text": "测试文案", "source": "xhr"}]
        self.assertFalse(dc.check_duplicate_comments(diff_emoji, "示例账号🐙", "测试文案", mode="any")["duplicate"])

    def test_exact_uid_and_sec_uid_matching_overrides_nickname_changes_and_impostors(self):
        comments = [
            {
                "cid": "7000000000000000831",
                "author": "已改名的新昵称",
                "author_uid": "900001",
                "author_sec_uid": "MS4wLjABAAAA_self_sec",
                "text": "之前发过的评论",
                "source": "xhr",
            },
            {
                "cid": "7000000000000000832",
                "author": "示例账号",
                "author_uid": "900999",
                "author_sec_uid": "MS4wLjABAAAA_stranger_sec",
                "text": "撞名路人的评论",
                "source": "xhr",
            },
        ]
        # 1. Exact author_uid matches even though nickname changed completely
        by_uid = dc.check_duplicate_comments(
            comments, author_substr="旧昵称", target_text="之前发过的评论", mode="same-text", author_uid="900001"
        )
        self.assertTrue(by_uid["duplicate"])
        self.assertEqual(by_uid["matched_comment"]["cid"], "7000000000000000831")

        # 2. Exact author_sec_uid matches even with empty nickname
        by_sec = dc.check_duplicate_comments(
            comments, author_substr="", target_text="之前发过的评论", mode="same-text", author_sec_uid="MS4wLjABAAAA_self_sec"
        )
        self.assertTrue(by_sec["enabled"])
        self.assertTrue(by_sec["duplicate"])
        self.assertEqual(by_sec["matched_comment"]["cid"], "7000000000000000831")

        # 3. Authoritative UID mismatch rejects stranger who has identical nickname
        impostor = dc.check_duplicate_comments(
            comments, author_substr="示例账号", target_text="撞名路人的评论", mode="same-text", author_uid="900001"
        )
        self.assertFalse(impostor["duplicate"])
        self.assertEqual(impostor["author_matches_count"], 1)  # only cid 831 matched uid 900001

    def test_empty_author_and_mode_off_explicit_status_and_warning(self):
        comments = [{"cid": "7000000000000000841", "author": "示例账号", "text": "你好", "source": "xhr"}]
        empty_res = dc.check_duplicate_comments(comments, "", "你好", mode="same-text")
        self.assertFalse(empty_res["duplicate"])
        self.assertFalse(empty_res["enabled"])
        self.assertEqual(empty_res["skipped_reason"], "empty_author")
        self.assertEqual(empty_res["warning"], "dedupe_disabled_empty_author")

        ws_res = dc.check_duplicate_comments(comments, "   \t ", "你好", mode="any")
        self.assertFalse(ws_res["enabled"])
        self.assertEqual(ws_res["skipped_reason"], "empty_author")
        self.assertEqual(ws_res["warning"], "dedupe_disabled_empty_author")

        off_res = dc.check_duplicate_comments(comments, "示例账号", "你好", mode="off")
        self.assertFalse(off_res["duplicate"])
        self.assertFalse(off_res["enabled"])
        self.assertEqual(off_res["skipped_reason"], "mode_off")
        self.assertIsNone(off_res["warning"])

        # Dry-run with empty --author surfaces warning in both payload and stderr
        aweme_id = "7000000000000000003"
        fake_cdp = self._make_fake_cdp(f"https://www.douyin.com/video/{aweme_id}")
        loc = {
            "found": True, "idx": 0, "tier": 3, "tier_label": "#comment-input-container",
            "click_point": {"x": 240.0, "y": 387.0, "offset_x": 80.0},
            "occlusion": {"ok": True, "inside": True, "in_header": False},
        }
        snap = {
            "xhr_total": 1, "has_more": False, "exhaustive": True,
            "dom_item_count": 1, "header_count": 1, "audit_reliable": True, "comments": comments, "dom_items": [],
        }
        import io as _io
        import contextlib as _ctxlib
        stderr_buf = _io.StringIO()
        with _ctxlib.redirect_stderr(stderr_buf), \
             mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_ISSUE16", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": f"https://www.douyin.com/video/{aweme_id}"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "check_comment_restriction", return_value={"restricted": False}), \
             mock.patch.object(dc, "read_comments_snapshot", return_value=snap), \
             mock.patch.object(dc, "locate_and_prepare_input_box", return_value=loc), \
             mock.patch.object(dc, "click_and_wait_three_signals", return_value={"ready": True, "attempts": 1, "ready_ms": 100.0, "focus_class": True, "draft_mounted": True, "active_focused": True}), \
             mock.patch.object(dc, "read_draft_signals", side_effect=[
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": ""},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "空昵称告警测试"},
             ]), \
             mock.patch.object(dc, "clear_draft_editor", return_value=True), \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res, code = dc.run_comment(
                _make_args(target_opt=aweme_id, text_opt="空昵称告警测试", author="", screenshot="none"),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )
        self.assertEqual(code, dc.EXIT_OK)
        self.assertFalse(res["dedupe"]["enabled"])
        self.assertEqual(res["dedupe"]["skipped_reason"], "empty_author")
        self.assertEqual(res["dedupe"]["warning"], "dedupe_disabled_empty_author")
        self.assertEqual(res["warning"], "dedupe_disabled_empty_author")
        self.assertIn("dedupe_disabled_empty_author", stderr_buf.getvalue())

    def test_read_comments_snapshot_exhaustive_and_uid_extraction(self):
        aweme_id = "7000000000000000003"
        fake_cdp = mock.MagicMock()

        def _make_xhr_items(n: int):
            return [
                {
                    "cid": str(7000000000000001000 + i),
                    "aweme_id": aweme_id,
                    "text": f"热评第{i}条",
                    "user": {"nickname": f"用户{i}", "uid": str(10000 + i), "sec_uid": f"MS4w_sec_{i}"},
                }
                for i in range(n)
            ]

        def _run_snap(comment_lists, dom_res):
            net = dc.CommentNetworkCapture()
            net.comment_lists.extend(comment_lists)
            with mock.patch.object(net, "collect", return_value=None), \
                 mock.patch("douyin_bot.features.comment.reply_modal.call_js_asset", return_value=dom_res):
                return dc.read_comments_snapshot(fake_cdp, net, aweme_id=aweme_id, limit=30)

        # 1. Hot post: xhr_total=500 with only 30 comments fetched & has_more=1 -> exhaustive=False + uids extracted
        s_hot = _run_snap(
            [{"status_code": 0, "total": 500, "has_more": 1, "comments": _make_xhr_items(30)}],
            {"found_visible_list": True, "total_dom_items": 30, "empty_hint": False, "header_count": 500, "items": []},
        )
        self.assertTrue(s_hot["audit_reliable"])
        self.assertTrue(s_hot["has_more"])
        self.assertFalse(s_hot["exhaustive"])
        self.assertEqual(s_hot["xhr_total"], 500)
        self.assertEqual(s_hot["comments"][0]["author_uid"], "10000")
        self.assertEqual(s_hot["comments"][0]["author_sec_uid"], "MS4w_sec_0")

        # 2. Hot post where has_more=0 but xhr_total=500 > 30 fetched -> exhaustive=False
        s_short = _run_snap(
            [{"status_code": 0, "total": 500, "has_more": 0, "comments": _make_xhr_items(30)}],
            {"found_visible_list": True, "total_dom_items": 30, "empty_hint": False, "header_count": 500, "items": []},
        )
        self.assertFalse(s_short["has_more"])
        self.assertFalse(s_short["exhaustive"])

        # 3. Small post: xhr_total=5 with all 5 fetched & has_more=0 -> exhaustive=True
        s_small = _run_snap(
            [{"status_code": 0, "total": 5, "has_more": 0, "comments": _make_xhr_items(5)}],
            {"found_visible_list": True, "total_dom_items": 5, "empty_hint": False, "header_count": 5, "items": []},
        )
        self.assertTrue(s_small["audit_reliable"])
        self.assertFalse(s_small["has_more"])
        self.assertTrue(s_small["exhaustive"])

        # 4. Small post with has_more=1 -> exhaustive=False
        s_more = _run_snap(
            [{"status_code": 0, "total": 5, "has_more": 1, "comments": _make_xhr_items(5)}],
            {"found_visible_list": True, "total_dom_items": 5, "empty_hint": False, "header_count": 5, "items": []},
        )
        self.assertTrue(s_more["has_more"])
        self.assertFalse(s_more["exhaustive"])

        # 5. Explicitly 0 comments from matched XHR -> exhaustive=True
        s_zero = _run_snap(
            [{"status_code": 0, "total": 0, "has_more": 0, "comments": []}],
            {"found_visible_list": True, "total_dom_items": 0, "empty_hint": True, "header_count": 0, "items": []},
        )
        self.assertTrue(s_zero["audit_reliable"])
        self.assertTrue(s_zero["exhaustive"])

        # 6. DOM-only partial snapshot (no matched XHR, xhr_total=None, empty_hint=False) -> exhaustive=False
        s_dom_partial = _run_snap(
            [],
            {"found_visible_list": True, "total_dom_items": 12, "empty_hint": False, "header_count": None, "items": [
                {"cid": "", "author": "路人", "text": "一条DOM评论", "source": "dom"}
            ]},
        )
        self.assertTrue(s_dom_partial["audit_reliable"])
        self.assertIsNone(s_dom_partial["xhr_total"])
        self.assertFalse(s_dom_partial["exhaustive"])

        # 7. DOM-only empty list (empty_hint=True, no conflicting header) -> exhaustive=True
        s_dom_empty = _run_snap(
            [],
            {"found_visible_list": True, "total_dom_items": 0, "empty_hint": True, "header_count": 0, "items": []},
        )
        self.assertTrue(s_dom_empty["audit_reliable"])
        self.assertTrue(s_dom_empty["exhaustive"])

        # 8. DOM-only empty_hint=True but conflicting header_count=500 -> exhaustive=False
        s_dom_conflict = _run_snap(
            [],
            {"found_visible_list": True, "total_dom_items": 5, "empty_hint": True, "header_count": 500, "items": []},
        )
        self.assertFalse(s_dom_conflict["exhaustive"])

    def test_audit_retry_refuses_empty_author_and_non_exhaustive_hot_post_and_allows_exhaustive(self):
        aweme_id = "7000000000000000003"
        loc = {
            "found": True, "idx": 0, "tier": 3, "tier_label": "#comment-input-container",
            "click_point": {"x": 240.0, "y": 387.0, "offset_x": 80.0},
            "occlusion": {"ok": True, "inside": True, "in_header": False},
        }
        # Seed UNKNOWN_NEED_AUDIT row WITHOUT cid
        da.claim("t_audit16", aweme_id, "comment", db_path=self.db_path)
        da.mark("t_audit16", aweme_id, "comment", da.STATUS_UNKNOWN_NEED_AUDIT, detail="no_receipt", db_path=self.db_path)

        def _run_audit_case(snap_obj, *, author: str, send_ok_mock=False):
            fake_cdp = self._make_fake_cdp(f"https://www.douyin.com/video/{aweme_id}")

            def _fake_collect(net_self, cdp_obj, include_unfinished_publish=False):
                if send_ok_mock and cdp_obj.dispatch_key.called and not net_self.publish_responses:
                    net_self.publish_responses.append({
                        "http_status": 200, "status_code": 0, "status_msg": "", "cid": "7000000000000000899",
                        "aweme_id": aweme_id, "is_captcha_error": False, "parse_ok": True,
                    })

            snap_after = {
                **snap_obj,
                "dom_items": [{"cid": "7000000000000000899", "author": "示例账号", "text": "补发测试评论", "source": "dom_fiber"}],
            }
            snap_side = [snap_obj, snap_after, snap_after] if send_ok_mock else [snap_obj]
            with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_ISSUE16", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
                 mock.patch.object(dc, "CDPClient", return_value=fake_cdp), \
                 mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": f"https://www.douyin.com/video/{aweme_id}"}), \
                 mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
                 mock.patch.object(dc, "detect_page_type", return_value="video"), \
                 mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
                 mock.patch.object(dc, "check_comment_restriction", return_value={"restricted": False}), \
                 mock.patch.object(dc, "read_comments_snapshot", side_effect=snap_side), \
                 mock.patch.object(dc, "locate_and_prepare_input_box", return_value=loc), \
                 mock.patch.object(dc, "click_and_wait_three_signals", return_value={"ready": True, "attempts": 1, "ready_ms": 100.0, "focus_class": True, "draft_mounted": True, "active_focused": True}), \
                 mock.patch.object(dc, "read_draft_signals", side_effect=[
                     {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": ""},
                     {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "补发测试评论"},
                     {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "补发测试评论"},
                 ]), \
                 mock.patch.object(dc.CommentNetworkCapture, "collect", _fake_collect), \
                 mock.patch.object(dc, "verify_comment_by_insert_ids", return_value={"attempted": True, "ok": True, "http_status": 200, "status_code": 0, "matched": True}), \
                 mock.patch.object(dc.time, "sleep", return_value=None), \
                 mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
                res, code = dc.run_comment(
                    _make_args(target_opt=aweme_id, text_opt="补发测试评论", author=author, send=True, task_id="t_audit16", audit_retry=True),
                    db_path=self.db_path,
                    send_env_file=self.env_file,
                )
            return res, code, fake_cdp

        # Case 1: Empty --author without cid (even on exhaustive snapshot!) -> MUST REFUSE (exit 6)
        snap_small_5 = {
            "xhr_total": 5, "has_more": False, "exhaustive": True,
            "dom_item_count": 5, "header_count": 5, "audit_reliable": True,
            "comments": [{"cid": f"700000000000000110{i}", "author": f"路人{i}", "text": f"评论{i}", "source": "xhr"} for i in range(5)],
            "dom_items": [],
        }
        res_empty, code_empty, cdp_empty = _run_audit_case(snap_small_5, author="")
        self.assertEqual(code_empty, dc.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(res_empty["error"], "audit_not_reliable_refuse_retry")
        self.assertIn("empty_author", res_empty["audit_refusal_reasons"])
        cdp_empty.dispatch_key.assert_not_called()
        self.assertEqual(da.get_action("t_audit16", aweme_id, "comment", db_path=self.db_path)["status"], da.STATUS_UNKNOWN_NEED_AUDIT)

        # Case 2: Hot post (xhr_total=500, only 30 fetched, exhaustive=False) -> MUST REFUSE (exit 6)
        snap_hot_500 = {
            "xhr_total": 500, "has_more": True, "exhaustive": False,
            "dom_item_count": 30, "header_count": 500, "audit_reliable": True,
            "comments": [{"cid": f"70000000000000012{i:02d}", "author": f"热评用户{i}", "text": f"热评{i}", "source": "xhr"} for i in range(30)],
            "dom_items": [],
        }
        res_hot, code_hot, cdp_hot = _run_audit_case(snap_hot_500, author="示例账号")
        self.assertEqual(code_hot, dc.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(res_hot["error"], "audit_not_reliable_refuse_retry")
        self.assertIn("snapshot_not_exhaustive", res_hot["audit_refusal_reasons"])
        cdp_hot.dispatch_key.assert_not_called()
        self.assertEqual(da.get_action("t_audit16", aweme_id, "comment", db_path=self.db_path)["status"], da.STATUS_UNKNOWN_NEED_AUDIT)

        # Case 3: DOM-only partial snapshot (xhr_total=None, exhaustive=False) -> MUST REFUSE (exit 6)
        snap_dom_only = {
            "xhr_total": None, "has_more": False, "exhaustive": False,
            "dom_item_count": 10, "header_count": None, "audit_reliable": True,
            "comments": [{"cid": "", "author": "路人甲", "text": "DOM评论", "source": "dom"}],
            "dom_items": [],
        }
        res_dom, code_dom, cdp_dom = _run_audit_case(snap_dom_only, author="示例账号")
        self.assertEqual(code_dom, dc.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(res_dom["error"], "audit_not_reliable_refuse_retry")
        cdp_dom.dispatch_key.assert_not_called()

        # Case 4: Small post (xhr_total=5, all 5 fetched, has_more=False, exhaustive=True) + known author -> releases & retries!
        res_ok, code_ok, cdp_ok = _run_audit_case(snap_small_5, author="示例账号", send_ok_mock=True)
        self.assertEqual(code_ok, dc.EXIT_OK)
        self.assertEqual(res_ok["cid"], "7000000000000000899")
        cdp_ok.dispatch_key.assert_called_once()
        row = da.get_action("t_audit16", aweme_id, "comment", db_path=self.db_path)
        self.assertEqual(row["status"], da.STATUS_CONFIRMED)
        self.assertEqual(row["attempt_count"], 2)

    def test_audit_retry_with_cid_uses_o1_insert_ids_even_on_hot_post(self):
        aweme_id = "7000000000000000003"
        known_cid = "7000000000000000950"
        snap_hot_500 = {
            "xhr_total": 500, "has_more": True, "exhaustive": False,
            "dom_item_count": 30, "header_count": 500, "audit_reliable": True,
            "comments": [{"cid": "7000000000000000101", "author": "热评用户", "text": "热评", "source": "xhr"}],
            "dom_items": [],
        }
        loc = {
            "found": True, "idx": 0, "tier": 3, "tier_label": "#comment-input-container",
            "click_point": {"x": 240.0, "y": 387.0, "offset_x": 80.0},
            "occlusion": {"ok": True, "inside": True, "in_header": False},
        }

        # Part A: Ledger has cid + insert_ids matched=True -> CONFIRMED(cid) immediately without re-posting even on hot post & empty author!
        da.claim("t_cid_hit", aweme_id, "comment", db_path=self.db_path)
        da.mark("t_cid_hit", aweme_id, "comment", da.STATUS_UNKNOWN_NEED_AUDIT, cid=known_cid, detail="pending_audit", db_path=self.db_path)
        fake_cdp_hit = self._make_fake_cdp(f"https://www.douyin.com/video/{aweme_id}")
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_ISSUE16", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp_hit), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": f"https://www.douyin.com/video/{aweme_id}"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "check_comment_restriction", return_value={"restricted": False}), \
             mock.patch.object(dc, "read_comments_snapshot", return_value=snap_hot_500), \
             mock.patch.object(dc, "verify_comment_by_insert_ids", return_value={"attempted": True, "ok": True, "http_status": 200, "status_code": 0, "matched": True, "matched_index": 0}) as m_ins_hit, \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res_hit, code_hit = dc.run_comment(
                _make_args(target_opt=aweme_id, text_opt="热评带cid审计", author="", send=True, task_id="t_cid_hit", audit_retry=True),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )
        self.assertEqual(code_hit, dc.EXIT_OK)
        self.assertTrue(res_hit["skipped"])
        self.assertFalse(res_hit["sent"])
        self.assertEqual(res_hit["cid"], known_cid)
        m_ins_hit.assert_called_once()
        fake_cdp_hit.dispatch_key.assert_not_called()
        self.assertEqual(da.get_action("t_cid_hit", aweme_id, "comment", db_path=self.db_path)["status"], da.STATUS_CONFIRMED)

        # Part B: Ledger has cid + insert_ids ok=True & matched=False -> confirmed absent on hot post, releases & retries!
        da.claim("t_cid_miss", aweme_id, "comment", db_path=self.db_path)
        da.mark("t_cid_miss", aweme_id, "comment", da.STATUS_UNKNOWN_NEED_AUDIT, cid=known_cid, detail="pending_audit", db_path=self.db_path)
        fake_cdp_miss = self._make_fake_cdp(f"https://www.douyin.com/video/{aweme_id}")

        def _fake_collect_retry(net_self, cdp_obj, include_unfinished_publish=False):
            if cdp_obj.dispatch_key.called and not net_self.publish_responses:
                net_self.publish_responses.append({
                    "http_status": 200, "status_code": 0, "status_msg": "", "cid": "7000000000000000951",
                    "aweme_id": aweme_id, "is_captcha_error": False, "parse_ok": True,
                })

        snap_after_miss = {
            **snap_hot_500,
            "dom_items": [{"cid": "7000000000000000951", "author": "示例账号", "text": "热评带cid补发", "source": "dom_fiber"}],
        }
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_ISSUE16", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp_miss), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": f"https://www.douyin.com/video/{aweme_id}"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "check_comment_restriction", return_value={"restricted": False}), \
             mock.patch.object(dc, "read_comments_snapshot", side_effect=[snap_hot_500, snap_after_miss, snap_after_miss]), \
             mock.patch.object(dc, "locate_and_prepare_input_box", return_value=loc), \
             mock.patch.object(dc, "click_and_wait_three_signals", return_value={"ready": True, "attempts": 1, "ready_ms": 100.0, "focus_class": True, "draft_mounted": True, "active_focused": True}), \
             mock.patch.object(dc, "read_draft_signals", side_effect=[
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": ""},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "热评带cid补发"},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "热评带cid补发"},
             ]), \
             mock.patch.object(dc.CommentNetworkCapture, "collect", _fake_collect_retry), \
             mock.patch.object(dc, "verify_comment_by_insert_ids", side_effect=[
                 {"attempted": True, "ok": True, "http_status": 200, "status_code": 0, "matched": False, "matched_index": -1},
                 {"attempted": True, "ok": True, "http_status": 200, "status_code": 0, "matched": True, "matched_index": 0},
             ]) as m_ins_miss, \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res_miss, code_miss = dc.run_comment(
                _make_args(target_opt=aweme_id, text_opt="热评带cid补发", author="示例账号", send=True, task_id="t_cid_miss", audit_retry=True),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )
        self.assertEqual(code_miss, dc.EXIT_OK)
        self.assertEqual(res_miss["cid"], "7000000000000000951")
        self.assertEqual(m_ins_miss.call_count, 2)
        fake_cdp_miss.dispatch_key.assert_called_once()
        self.assertEqual(da.get_action("t_cid_miss", aweme_id, "comment", db_path=self.db_path)["status"], da.STATUS_CONFIRMED)

        # Part C: Ledger has cid + insert_ids fails (ok=False) on hot post (exhaustive=False) -> refuses retry (exit 6)!
        da.claim("t_cid_err", aweme_id, "comment", db_path=self.db_path)
        da.mark("t_cid_err", aweme_id, "comment", da.STATUS_UNKNOWN_NEED_AUDIT, cid=known_cid, detail="pending_audit", db_path=self.db_path)
        fake_cdp_err = self._make_fake_cdp(f"https://www.douyin.com/video/{aweme_id}")
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_ISSUE16", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp_err), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": f"https://www.douyin.com/video/{aweme_id}"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "check_comment_restriction", return_value={"restricted": False}), \
             mock.patch.object(dc, "read_comments_snapshot", return_value=snap_hot_500), \
             mock.patch.object(dc, "verify_comment_by_insert_ids", return_value={"attempted": True, "ok": False, "http_status": 0, "status_code": None, "matched": False, "error": "xhr_timeout"}), \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res_err, code_err = dc.run_comment(
                _make_args(target_opt=aweme_id, text_opt="热评带cid失败拒绝", author="示例账号", send=True, task_id="t_cid_err", audit_retry=True),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )
        self.assertEqual(code_err, dc.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(res_err["error"], "audit_not_reliable_refuse_retry")
        fake_cdp_err.dispatch_key.assert_not_called()
        self.assertEqual(da.get_action("t_cid_err", aweme_id, "comment", db_path=self.db_path)["status"], da.STATUS_UNKNOWN_NEED_AUDIT)

    def test_second_distinct_comment_on_same_video_not_skipped_with_default_dedupe(self):
        aweme_id = "7000000000000000003"
        fake_cdp = self._make_fake_cdp(f"https://www.douyin.com/video/{aweme_id}")
        loc = {
            "found": True, "idx": 0, "tier": 3, "tier_label": "#comment-input-container",
            "click_point": {"x": 240.0, "y": 387.0, "offset_x": 80.0},
            "occlusion": {"ok": True, "inside": True, "in_header": False},
        }
        snap_existing_first = {
            "xhr_total": 1, "has_more": False, "exhaustive": True,
            "dom_item_count": 1, "header_count": 1, "audit_reliable": True,
            "comments": [{"cid": "7000000000000000960", "author": "示例账号🐙", "text": "第一条不同评论", "source": "xhr"}],
            "dom_items": [{"cid": "7000000000000000960", "author": "示例账号🐙", "text": "第一条不同评论", "source": "dom_fiber"}],
        }
        snap_after_second = {
            "xhr_total": 2, "has_more": False, "exhaustive": True,
            "dom_item_count": 2, "header_count": 2, "audit_reliable": True,
            "comments": snap_existing_first["comments"],
            "dom_items": [
                {"cid": "7000000000000000961", "author": "示例账号🐙", "text": "第二条全新评论", "source": "dom_fiber"},
                *snap_existing_first["dom_items"],
            ],
        }

        def _fake_collect_second(net_self, cdp_obj, include_unfinished_publish=False):
            if cdp_obj.dispatch_key.called and not net_self.publish_responses:
                net_self.publish_responses.append({
                    "http_status": 200, "status_code": 0, "status_msg": "", "cid": "7000000000000000961",
                    "aweme_id": aweme_id, "is_captcha_error": False, "parse_ok": True,
                })

        with mock.patch.object(dc, "get_work_tab", return_value={"id": "WORK_ISSUE16", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": f"https://www.douyin.com/video/{aweme_id}"}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "check_comment_restriction", return_value={"restricted": False}), \
             mock.patch.object(dc, "read_comments_snapshot", side_effect=[snap_existing_first, snap_after_second, snap_after_second]), \
             mock.patch.object(dc, "locate_and_prepare_input_box", return_value=loc), \
             mock.patch.object(dc, "click_and_wait_three_signals", return_value={"ready": True, "attempts": 1, "ready_ms": 100.0, "focus_class": True, "draft_mounted": True, "active_focused": True}), \
             mock.patch.object(dc, "read_draft_signals", side_effect=[
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": ""},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "第二条全新评论"},
                 {"exists": True, "focus_class": True, "draft_mounted": True, "active_focused": True, "draft_text": "第二条全新评论"},
             ]), \
             mock.patch.object(dc.CommentNetworkCapture, "collect", _fake_collect_second), \
             mock.patch.object(dc, "verify_comment_by_insert_ids", return_value={"attempted": True, "ok": True, "http_status": 200, "status_code": 0, "matched": True}), \
             mock.patch.object(dc.time, "sleep", return_value=None), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}):
            res, code = dc.run_comment(
                _make_args(target_opt=aweme_id, text_opt="第二条全新评论", author="示例账号", send=True, task_id="t_second_distinct"),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )

        self.assertEqual(code, dc.EXIT_OK)
        self.assertTrue(res["sent"])
        self.assertFalse(res.get("skipped", False))
        self.assertEqual(res["cid"], "7000000000000000961")
        fake_cdp.dispatch_key.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
