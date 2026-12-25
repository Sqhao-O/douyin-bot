#!/usr/bin/env python3
"""Offline unit tests for douyin_cdp.py and douyin_actions.py (zero network, zero browser writes)."""
import contextlib
import gc
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import douyin_actions as da
import douyin_cdp as cdpmod


class TestDouyinCdpPure(unittest.TestCase):
    def test_compute_scroll_steps_conserves_exact_sum(self):
        for total in (12, -18, 120, -180, 420, -480, 750, -1200):
            steps = cdpmod.compute_scroll_steps(total)
            self.assertEqual(sum(steps), total)
            if abs(total) >= 30:
                self.assertGreaterEqual(len(steps), 3)
                self.assertLessEqual(len(steps), 6)
            for s in steps:
                self.assertEqual(s > 0, total > 0)
        self.assertEqual(cdpmod.compute_scroll_steps(0), [])

    def test_strict_occlusion_flags_rejects_ancestor_only(self):
        # Self or descendant passes
        r1 = cdpmod.evaluate_occlusion_flags(True, False, False, False, False)
        self.assertTrue(r1["ok"])
        r2 = cdpmod.evaluate_occlusion_flags(False, True, False, False, False)
        self.assertTrue(r2["ok"])
        # Explicit allowed immediate parent passes
        r3 = cdpmod.evaluate_occlusion_flags(False, False, True, False, False)
        self.assertTrue(r3["ok"])
        # Arbitrary ancestor / overlay (all 3 false) MUST fail
        r4 = cdpmod.evaluate_occlusion_flags(False, False, False, False, False)
        self.assertFalse(r4["ok"])
        self.assertFalse(r4["inside"])
        # Header or login/captcha overrides inside
        r5 = cdpmod.evaluate_occlusion_flags(True, False, False, True, False)
        self.assertFalse(r5["ok"])
        r6 = cdpmod.evaluate_occlusion_flags(False, False, False, False, True)
        self.assertFalse(r6["ok"])

    def test_header_compensation_delta(self):
        self.assertEqual(cdpmod.compute_header_compensation_delta(120.0, 68.0, 24.0), 0.0)
        # Element top=30, headerBottom=68, margin=24 => safe_y=92 => delta=-62
        self.assertEqual(cdpmod.compute_header_compensation_delta(30.0, 68.0, 24.0), -62.0)

    def test_sanitize_surrogates(self):
        bad = {"msg": "hello\ud83dworld", "arr": ["ok", "x\udc00y"]}
        clean = cdpmod.sanitize_surrogates(bad)
        clean["msg"].encode("utf-8")
        clean["arr"][1].encode("utf-8")

    def test_is_chat_url_and_extract_aweme_id(self):
        self.assertTrue(cdpmod.is_chat_url("https://www.douyin.com/chat"))
        self.assertTrue(cdpmod.is_chat_url("https://www.douyin.com/chat?foo=1"))
        self.assertFalse(cdpmod.is_chat_url("https://www.douyin.com/video/7000000000000000001"))
        self.assertEqual(
            cdpmod.extract_aweme_id("https://www.douyin.com/note/7000000000000000002"),
            "7000000000000000002",
        )
        self.assertEqual(
            cdpmod.extract_aweme_id("https://www.douyin.com/user/self?modal_id=7000000000000000001"),
            "7000000000000000001",
        )

    def test_human_scroll_dispatches_multi_step_and_verifies_delta(self):
        fake = MagicMock()
        fake.call_js_fn.side_effect = [
            {"px": 900, "py": 400, "top": 0, "max_top": 1200, "container": "comment-list", "vid": "", "url": "https://www.douyin.com/video/1"},
            {"px": 900, "py": 400, "top": 420, "max_top": 1200, "container": "comment-list", "vid": "", "url": "https://www.douyin.com/video/1"},
        ]
        res = cdpmod.human_scroll(fake, 420, target_selector="[data-e2e='comment-list']")
        self.assertTrue(res["ok"])
        self.assertTrue(res["moved"])
        self.assertEqual(res["scroll_delta"], 420)
        self.assertEqual(sum(res["steps"]), 420)
        self.assertGreaterEqual(len(res["steps"]), 3)
        wheel_calls = [
            c for c in fake.call.call_args_list
            if c.args and c.args[0] == "Input.dispatchMouseEvent" and c.args[1].get("type") == "mouseWheel"
        ]
        self.assertEqual(len(wheel_calls), len(res["steps"]))
        self.assertEqual(sum(c.args[1]["deltaY"] for c in wheel_calls), 420)
        # Ensure human_scroll uses call_js_fn structured args and skips 0x0 hidden DOM copies
        probe_fn = fake.call_js_fn.call_args_list[0].args[0]
        probe_args = fake.call_js_fn.call_args_list[0].kwargs.get("args") or {}
        self.assertIn("document.querySelectorAll(", probe_fn)
        self.assertIn("r.width > 20 && r.height > 20", probe_fn)
        self.assertEqual(probe_args.get("target_selector"), "[data-e2e='comment-list']")


class TestDouyinErrorTranslator(unittest.TestCase):
    def test_3002123_permission_denied(self):
        res = cdpmod.translate_douyin_error(3002123)
        self.assertEqual(res["error_code"], 3002123)
        self.assertEqual(res["error_category"], "permission_denied")
        self.assertEqual(res["human_message"], "作者限制评论（仅好友/部分用户可评或该作品已限制评论）")
        self.assertFalse(res["retryable"])
        self.assertFalse(res["pause_for_human"])
        self.assertEqual(res["toast_text"], "")

        res_str = cdpmod.translate_douyin_error("3002123", toast_text="作者限制评论")
        self.assertEqual(res_str["error_code"], 3002123)
        self.assertEqual(res_str["error_category"], "permission_denied")
        self.assertEqual(res_str["toast_text"], "作者限制评论")

    def test_all_known_mapped_codes(self):
        expected = {
            "permission_denied": (3002123, 3002122, 3002124, 3002039, 2149),
            "content_blocked": (3002043, 3002044, 3002050),
            "blocked_by_user": (2053, 2150, 2151),
            "target_missing": (3002001, 3002002),
            "rate_limited": (2032, 2154, 2155, 2166, 3002057, 3002060, 3009007, 3009008),
            "auth_required": (8, 9, 2002, 2003, 2145, 2146, 3001, 3002, 10008, 10009),
        }
        for category, codes in expected.items():
            for code in codes:
                self.assertIn(code, cdpmod.DOUYIN_ERROR_MAP)
                res = cdpmod.translate_douyin_error(code)
                self.assertEqual(res["error_code"], code)
                self.assertEqual(res["error_category"], category)
                self.assertFalse(res["retryable"])
                self.assertEqual(res["pause_for_human"], category == "auth_required")
                self.assertTrue(len(res["human_message"]) > 0)

    def test_captcha_and_auth_heuristics(self):
        r_cap = cdpmod.translate_douyin_error(999001, status_msg="请完成安全验证")
        self.assertEqual(r_cap["error_category"], "captcha_required")
        self.assertTrue(r_cap["pause_for_human"])
        self.assertFalse(r_cap["retryable"])

        r_toast_cap = cdpmod.translate_douyin_error(None, toast_text="向右拖动滑块完成验证")
        self.assertEqual(r_toast_cap["error_code"], None)
        self.assertEqual(r_toast_cap["error_category"], "captcha_required")
        self.assertTrue(r_toast_cap["pause_for_human"])

        r_auth = cdpmod.translate_douyin_error(999002, status_msg="请先登录账号")
        self.assertEqual(r_auth["error_category"], "auth_required")
        self.assertTrue(r_auth["pause_for_human"])

        # Mapped non-auth code accompanied by explicit captcha prompt escalates to pause_for_human
        r_escalated = cdpmod.translate_douyin_error(2154, status_msg="操作频繁，请完成安全验证")
        self.assertEqual(r_escalated["error_category"], "captcha_required")
        self.assertTrue(r_escalated["pause_for_human"])

    def test_heuristics_for_rate_limit_permission_privacy_content_missing(self):
        cases = [
            ("操作太频繁，请稍后再试", "rate_limited"),
            ("作者已关闭评论功能", "permission_denied"),
            ("由于对方隐私设置，当前无法互动", "blocked_by_user"),
            ("评论包含敏感词，无法发布", "content_blocked"),
            ("该作品已被删除", "target_missing"),
        ]
        for text, expected_cat in cases:
            res = cdpmod.translate_douyin_error(999123, toast_text=text)
            self.assertEqual(res["error_category"], expected_cat, msg=text)
            self.assertFalse(res["retryable"])
            self.assertFalse(res["pause_for_human"])
            self.assertEqual(res["toast_text"], text)

    def test_unknown_code_fallbacks_and_edge_inputs(self):
        r_toast = cdpmod.translate_douyin_error(987654, status_msg="raw err", toast_text="网络开小差了")
        self.assertEqual(r_toast["error_code"], 987654)
        self.assertEqual(r_toast["error_category"], "unknown")
        self.assertEqual(r_toast["human_message"], "网络开小差了")
        self.assertEqual(r_toast["toast_text"], "网络开小差了")

        r_msg = cdpmod.translate_douyin_error(987654, status_msg="custom server rejection")
        self.assertEqual(r_msg["error_category"], "unknown")
        self.assertEqual(r_msg["human_message"], "custom server rejection")

        r_empty = cdpmod.translate_douyin_error(987654, action="comment")
        self.assertEqual(r_empty["error_category"], "unknown")
        self.assertIn("987654", r_empty["human_message"])
        self.assertIn("comment", r_empty["human_message"])

        r_bad = cdpmod.translate_douyin_error(True, status_msg="bad\ud83dtext")
        self.assertIsNone(r_bad["error_code"])
        r_bad["human_message"].encode("utf-8")

    def test_issue19_narrowed_regexes_avoid_positive_false_positives_and_match_adapter(self):
        from douyin_bot.adapters.douyin import errors as dy_errors
        from douyin_bot.runtime import safety as rt_safety

        # Single source of truth: runtime.safety and adapters.douyin.errors share exact implementation
        self.assertIs(dy_errors.translate_douyin_error, rt_safety.translate_douyin_error)
        self.assertIs(dy_errors.DOUYIN_ERROR_MAP, rt_safety.DOUYIN_ERROR_MAP)

        non_negative_cases = (
            "审核通过",
            "已提交审核",
            "已发送，审核中",
            "验证通过",
            "验证成功",
            "身份已验证",
            "已验证",
            "verify ok",
            "你们已成为互关好友",
            "请友善发言",
            "文明友善发言",
            "已发送",
        )
        for text in non_negative_cases:
            res_rt = rt_safety.translate_douyin_error(None, toast_text=text)
            res_adp = dy_errors.translate_douyin_error(None, toast_text=text)
            self.assertEqual(res_rt, res_adp, msg=text)
            self.assertEqual(res_rt["error_category"], "unknown", msg=text)
            self.assertFalse(res_rt["pause_for_human"], msg=text)

        real_negative_cases = (
            ("请完成安全验证", "captcha_required", True),
            ("向右拖动滑块", "captcha_required", True),
            ("需要验证码", "captcha_required", True),
            ("触发风控", "captcha_required", True),
            ("captcha required", "captcha_required", True),
            ("verify required", "captcha_required", True),
            ("verify failed", "captcha_required", True),
            ("评论包含敏感词，审核未通过", "content_blocked", False),
            ("内容违规，违反社区规范", "content_blocked", False),
            ("对方未关注你，最多发送1条", "blocked_by_user", False),
            ("仅互关好友可私信", "blocked_by_user", False),
            ("操作过于频繁，请稍后再试", "rate_limited", False),
        )
        for text, expected_cat, expected_pause in real_negative_cases:
            res_rt = rt_safety.translate_douyin_error(None, toast_text=text)
            res_adp = dy_errors.translate_douyin_error(None, toast_text=text)
            self.assertEqual(res_rt, res_adp, msg=text)
            self.assertEqual(res_rt["error_category"], expected_cat, msg=text)
            self.assertEqual(res_rt["pause_for_human"], expected_pause, msg=text)


class TestCaptureVisibleToast(unittest.TestCase):
    def test_captures_and_sanitizes_toast(self):
        fake = MagicMock()
        fake.eval_js.return_value = "  作者限制\ud83d评论  "
        toast = cdpmod.capture_visible_toast(fake)
        toast.encode("utf-8")
        self.assertTrue(toast.startswith("作者限制"))
        self.assertTrue(toast.endswith("评论"))

    def test_non_throwing_on_none_or_exception(self):
        self.assertEqual(cdpmod.capture_visible_toast(None), "")
        fake = MagicMock()
        fake.eval_js.side_effect = RuntimeError("target closed")
        self.assertEqual(cdpmod.capture_visible_toast(fake), "")

    def test_ignores_non_string_eval_return(self):
        fake = MagicMock()
        for val in (True, 123, {"text": "x"}, ["a"], MagicMock()):
            fake.eval_js.return_value = val
            self.assertEqual(cdpmod.capture_visible_toast(fake), "")


class TestEmitHeartbeat(unittest.TestCase):
    def test_writes_stderr_only_and_keeps_stdout_empty(self):
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            cdpmod.emit_heartbeat("loading_comments", 5.24, "page=2", enabled=True)
        self.assertEqual(out_buf.getvalue(), "")
        self.assertEqual(err_buf.getvalue(), "[douyin-ctl] 5.2s loading_comments page=2\n")

    def test_disabled_or_empty_detail(self):
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            cdpmod.emit_heartbeat("skipped", 1.0, "ignored", enabled=False)
            cdpmod.emit_heartbeat("hydrate", 1.0, "", enabled=True)
        self.assertEqual(out_buf.getvalue(), "")
        self.assertEqual(err_buf.getvalue(), "[douyin-ctl] 1.0s hydrate\n")


class TestEnsureChatTab(unittest.TestCase):
    def test_existing_chat_tab_hydrated(self):
        existing = {
            "id": "chat-tab-1",
            "url": "https://www.douyin.com/chat",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/chat-tab-1",
        }
        fake_cdp = MagicMock()
        fake_cdp.eval_js.return_value = {
            "ready_state": "complete",
            "url": "https://www.douyin.com/chat",
            "is_chat_path": True,
            "layout_ready": True,
            "safety_hit": False,
        }
        with patch.object(cdpmod, "list_page_tabs", return_value=[existing]), \
             patch.object(cdpmod, "_create_tab") as mock_create, \
             patch.object(cdpmod, "CDPClient", return_value=fake_cdp):
            res = cdpmod.ensure_chat_tab(wait_hydrated=True, timeout=2.0, poll_interval=0.01)

        mock_create.assert_not_called()
        fake_cdp.close.assert_called_once()
        self.assertTrue(res["ok"])
        self.assertFalse(res["created"])
        self.assertTrue(res["hydrated"])
        self.assertEqual(res["target_id"], "chat-tab-1")
        self.assertEqual(res["url"], "https://www.douyin.com/chat")
        self.assertIsInstance(res["ms"], float)

    def test_missing_chat_tab_created_and_polls_until_hydrated(self):
        work_only = [{"id": "work-1", "url": "about:blank", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/work-1"}]
        new_tab = {
            "id": "chat-tab-new",
            "url": "https://www.douyin.com/chat",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/chat-tab-new",
        }
        fake_cdp = MagicMock()
        fake_cdp.eval_js.side_effect = [
            {"ready_state": "loading", "url": "https://www.douyin.com/chat", "is_chat_path": True, "layout_ready": False, "safety_hit": False},
            RuntimeError("Execution context was destroyed"),
            {"ready_state": "complete", "url": "https://www.douyin.com/chat", "is_chat_path": True, "layout_ready": True, "safety_hit": False},
        ]
        with patch.object(cdpmod, "list_page_tabs", return_value=work_only), \
             patch.object(cdpmod, "_create_tab", return_value=new_tab) as mock_create, \
             patch.object(cdpmod, "CDPClient", return_value=fake_cdp):
            res = cdpmod.ensure_chat_tab(wait_hydrated=True, timeout=3.0, poll_interval=0.01)

        mock_create.assert_called_once_with(cdpmod.CHAT_URL)
        self.assertEqual(fake_cdp.eval_js.call_count, 3)
        fake_cdp.close.assert_called_once()
        self.assertTrue(res["ok"])
        self.assertTrue(res["created"])
        self.assertTrue(res["hydrated"])
        self.assertEqual(res["target_id"], "chat-tab-new")

    def test_safety_hit_exits_early(self):
        existing = {
            "id": "chat-tab-2",
            "url": "https://www.douyin.com/chat",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/chat-tab-2",
        }
        fake_cdp = MagicMock()
        fake_cdp.eval_js.return_value = {
            "ready_state": "complete",
            "url": "https://www.douyin.com/chat",
            "is_chat_path": True,
            "layout_ready": False,
            "safety_hit": True,
        }
        with patch.object(cdpmod, "list_page_tabs", return_value=[existing]), \
             patch.object(cdpmod, "CDPClient", return_value=fake_cdp):
            res = cdpmod.ensure_chat_tab(wait_hydrated=True, timeout=5.0, poll_interval=0.01)

        self.assertEqual(fake_cdp.eval_js.call_count, 1)
        self.assertTrue(res["ok"])
        self.assertFalse(res["hydrated"])
        self.assertTrue(res["safety_hit"])

    def test_wait_hydrated_false_skips_cdp(self):
        existing = {
            "id": "chat-tab-3",
            "url": "https://www.douyin.com/chat",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/chat-tab-3",
        }
        with patch.object(cdpmod, "list_page_tabs", return_value=[existing]), \
             patch.object(cdpmod, "CDPClient") as mock_cdp_cls:
            res = cdpmod.ensure_chat_tab(wait_hydrated=False)

        mock_cdp_cls.assert_not_called()
        self.assertTrue(res["ok"])
        self.assertFalse(res["created"])
        self.assertFalse(res["hydrated"])
        self.assertEqual(res["target_id"], "chat-tab-3")

    def test_network_enable_params_and_probe_short_circuit(self):
        self.assertEqual(
            cdpmod.NETWORK_ENABLE_PARAMS,
            {
                "maxTotalBufferSize": 64 * 1024 * 1024,
                "maxResourceBufferSize": 8 * 1024 * 1024,
            },
        )
        existing = {
            "id": "chat-tab-sc",
            "url": "https://www.douyin.com/chat",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/chat-tab-sc",
        }
        fake_cdp = MagicMock()
        fake_cdp.eval_js.return_value = {
            "ready_state": "complete",
            "url": "https://www.douyin.com/chat",
            "is_chat_path": True,
            "layout_ready": True,
            "safety_hit": False,
        }
        with patch.object(cdpmod, "list_page_tabs", return_value=[existing]), \
             patch.object(cdpmod, "CDPClient", return_value=fake_cdp):
            res = cdpmod.ensure_chat_tab(wait_hydrated=True, timeout=1.0, poll_interval=0.01)

        self.assertTrue(res["hydrated"])
        probe_js = fake_cdp.eval_js.call_args.args[0]
        self.assertIn("let layoutReady = Boolean(hasMsgList || hasComposer || hasConvContainer);", probe_js)
        self.assertIn("if (!layoutReady)", probe_js)
        self.assertLess(probe_js.index("if (!layoutReady)"), probe_js.index("querySelectorAll('div,li')"))


class TestCheckSafetyBug6(unittest.TestCase):
    def test_cookie_transient_empty_retries_once_and_succeeds(self):
        fake = MagicMock()
        fake.call.side_effect = [
            {"cookies": []},
            {"cookies": [{"name": "sessionid"}]},
        ]
        fake.eval_js.return_value = {
            "url": "https://www.douyin.com/search/python?type=user",
            "title": "python - 抖音搜索",
            "hasCaptchaText": False,
            "visibleCaptchaBoxes": 0,
            "visibleLoginModal": False,
            "loginBlocking": False,
            "unavailable": False,
        }
        with patch.object(cdpmod.time, "sleep") as mock_sleep:
            res = cdpmod.check_safety(fake, cookie_retry_delay=0.4)

        self.assertEqual(fake.call.call_count, 2)
        mock_sleep.assert_called_once_with(0.4)
        self.assertTrue(res["has_login_cookie"])
        self.assertFalse(res["login_expired"])
        self.assertFalse(res["visible_login_modal"])

    def test_cookie_persistently_empty_flags_login_expired_after_retry(self):
        fake = MagicMock()
        fake.call.side_effect = [
            {"cookies": []},
            {"cookies": [{"name": "ttwid"}]},
        ]
        fake.eval_js.return_value = {
            "url": "https://www.douyin.com/search/python?type=user",
            "title": "抖音",
            "hasCaptchaText": False,
            "visibleCaptchaBoxes": 0,
            "visibleLoginModal": False,
            "loginBlocking": False,
            "unavailable": False,
        }
        with patch.object(cdpmod.time, "sleep") as mock_sleep:
            res = cdpmod.check_safety(fake, cookie_retry_delay=0.4)

        self.assertEqual(fake.call.call_count, 2)
        mock_sleep.assert_called_once_with(0.4)
        self.assertFalse(res["has_login_cookie"])
        self.assertTrue(res["login_expired"])

    def test_background_text_without_visible_modal_does_not_expire_when_cookie_present(self):
        fake = MagicMock()
        fake.call.return_value = {"cookies": [{"name": "sessionid_ss"}]}
        fake.eval_js.return_value = {
            "url": "https://www.douyin.com/search/python?type=user",
            "title": "python - 抖音搜索",
            "hasCaptchaText": False,
            "visibleCaptchaBoxes": 0,
            "visibleLoginModal": False,
            "loginBlocking": True,  # stale/non-modal flag must not override visibleLoginModal=False
            "unavailable": False,
        }
        res = cdpmod.check_safety(fake, cookie_retry_delay=0.0)
        self.assertTrue(res["has_login_cookie"])
        self.assertFalse(res["login_expired"])
        self.assertFalse(res["visible_login_modal"])
        # Confirm JS probe checks visible modal/dialog overlay rather than raw body text
        js_expr = fake.eval_js.call_args.args[0]
        self.assertIn('[role="dialog"]', js_expr)
        self.assertIn("elementFromPoint", js_expr)
        self.assertNotIn("(/扫码登录|验证码登录|登录后免费畅享/.test(body))", js_expr)

    def test_visible_blocking_login_modal_triggers_login_expired(self):
        fake = MagicMock()
        fake.call.return_value = {"cookies": [{"name": "sessionid"}]}
        fake.eval_js.return_value = {
            "url": "https://www.douyin.com/search/python?type=user",
            "title": "抖音",
            "hasCaptchaText": False,
            "visibleCaptchaBoxes": 0,
            "visibleLoginModal": True,
            "loginBlocking": True,
            "unavailable": False,
        }
        res = cdpmod.check_safety(fake, cookie_retry_delay=0.0)
        self.assertTrue(res["has_login_cookie"])
        self.assertTrue(res["visible_login_modal"])
        self.assertTrue(res["login_expired"])


class TestDouyinActionsCleanClose(unittest.TestCase):
    def test_actions_selftest_emits_zero_resource_warnings(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "state.db"
            with warnings.catch_warnings():
                warnings.simplefilter("error", ResourceWarning)
                res = da.run_self_test(db_path=db_path)
                gc.collect()
            self.assertTrue(res["ok"])
            self.assertEqual(res["remaining_test_rows"], 0)


class TestWatchdogAndLockWrapper(unittest.TestCase):
    BIN_DIR = Path(__file__).resolve().parent.parent / "bin"

    def _write_stub(self, stub_dir: Path, name: str, body: str) -> None:
        p = stub_dir / name
        p.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)

    def test_watchdog_passes_numeric_busy_exit_75(self):
        script = (self.BIN_DIR / "watchdog.sh").read_text(encoding="utf-8")
        self.assertIn("--busy-exit 75 --owner watchdog-chat", script)
        self.assertIn("--busy-exit 75 --owner watchdog-park", script)
        # Parameterized SQLite writes (zero shell SQL interpolation)
        self.assertIn("VALUES(?, ?, ?)", script)
        # Ensure no bare `--busy-exit --<flag>` invocation remains anywhere
        self.assertIsNone(re.search(r"--busy-exit\s+--", script))
        # Legacy seestars-watchdog.sh is a thin exec wrapper forwarding to watchdog.sh
        wrapper = (self.BIN_DIR / "seestars-watchdog.sh").read_text(encoding="utf-8")
        self.assertIn('exec "${SCRIPT_DIR}/watchdog.sh" "$@"', wrapper)

    def test_run_with_lock_wait_timeout_emits_json_stdout_and_exits_75(self):
        lock_script = self.BIN_DIR / "run-with-lock.sh"
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            lockfile = tmp / "patrol.lock"
            metafile = tmp / "patrol.lock.meta"
            metafile.write_text('{"pid":99999,"owner":"patrol-10m"}\n', encoding="utf-8")
            stub_dir = tmp / "stubs"
            stub_dir.mkdir()
            self._write_stub(stub_dir, "flock", "exit 1")

            env = os.environ.copy()
            env["SEESTARS_LOCKFILE"] = str(lockfile)
            env["PATH"] = f"{stub_dir}:{env.get('PATH', '')}"

            proc = subprocess.run(
                ["bash", str(lock_script), "--wait", "2", "--owner", "feed-test", "--", "true"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 75)
            self.assertIn("[douyin-bot-lock]", proc.stderr)
            lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1)
            payload = json.loads(lines[0])
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"], "lock_wait_timeout")
            self.assertEqual(payload["exit_code"], 75)
            self.assertEqual(payload["owner"], "feed-test")
            self.assertEqual(payload["wait_sec"], 2)
            self.assertIn("patrol-10m", payload["holder"])

    def test_run_with_lock_nonblock_busy_exit_75_emits_json_stdout(self):
        lock_script = self.BIN_DIR / "run-with-lock.sh"
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            lockfile = tmp / "patrol.lock"
            stub_dir = tmp / "stubs"
            stub_dir.mkdir()
            self._write_stub(stub_dir, "flock", "exit 1")

            env = os.environ.copy()
            env["SEESTARS_LOCKFILE"] = str(lockfile)
            env["PATH"] = f"{stub_dir}:{env.get('PATH', '')}"

            proc = subprocess.run(
                ["bash", str(lock_script), "--busy-exit", "75", "--owner", "watchdog-chat", "--", "true"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 75)
            self.assertIn("[douyin-bot-lock]", proc.stderr)
            payload = json.loads(proc.stdout.strip())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"], "lock_busy")
            self.assertEqual(payload["exit_code"], 75)
            self.assertEqual(payload["owner"], "watchdog-chat")

    def test_run_with_lock_command_timeout_124_emits_json_stdout(self):
        lock_script = self.BIN_DIR / "run-with-lock.sh"
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            lockfile = tmp / "patrol.lock"
            stub_dir = tmp / "stubs"
            stub_dir.mkdir()
            self._write_stub(stub_dir, "flock", "exit 0")
            self._write_stub(stub_dir, "timeout", "exit 124")

            env = os.environ.copy()
            env["SEESTARS_LOCKFILE"] = str(lockfile)
            env["PATH"] = f"{stub_dir}:{env.get('PATH', '')}"

            proc = subprocess.run(
                ["bash", str(lock_script), "--wait", "5", "--timeout", "10", "--owner", "feed-hung", "--", "true"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 124)
            self.assertIn("[douyin-bot-lock]", proc.stderr)
            payload = json.loads(proc.stdout.strip())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"], "command_timeout")
            self.assertEqual(payload["exit_code"], 124)
            self.assertEqual(payload["owner"], "feed-hung")
            self.assertEqual(payload["timeout_sec"], 10)


def _load_douyin_ctl():
    import importlib.util
    bin_dir = Path(__file__).resolve().parent.parent / "bin"
    ctl_path = bin_dir / "douyin-ctl.py"
    spec = importlib.util.spec_from_file_location("douyin_ctl_phase12", str(ctl_path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestPhase1FoundationConsolidation(unittest.TestCase):
    def test_single_canonical_cdpclient_and_dual_tab_guards(self):
        import base64
        import douyin_comment as dc
        import douyin_read as dread
        ctl = _load_douyin_ctl()

        self.assertIs(dc.CDPClient, cdpmod.CDPClient)
        self.assertIs(dread.CDPClient, cdpmod.CDPClient)
        self.assertIs(ctl.CDPClient, cdpmod.CDPClient)
        self.assertIs(dc.is_chat_url, cdpmod.is_chat_url)
        self.assertIs(dread.is_chat_url, cdpmod.is_chat_url)
        self.assertIs(ctl.is_chat_url, cdpmod.is_chat_url)
        self.assertIs(dc.extract_aweme_id, cdpmod.extract_aweme_id)
        self.assertIs(dread.extract_aweme_id, cdpmod.extract_aweme_id)

        # Dual tab hard guards
        c_chat = cdpmod.CDPClient.__new__(cdpmod.CDPClient)
        c_chat.role = "chat"
        with self.assertRaises(RuntimeError):
            c_chat.call("Page.navigate", {"url": "https://www.douyin.com/video/7000000000000000001"})

        c_work = cdpmod.CDPClient.__new__(cdpmod.CDPClient)
        c_work.role = "work"
        with self.assertRaises(RuntimeError):
            c_work.call("Page.navigate", {"url": "https://www.douyin.com/chat"})

        # Compat aliases: click_point -> human_click, press_key -> dispatch_key, capture_jpeg -> path+screenshot_path+bytes+sha256
        c_stub = cdpmod.CDPClient.__new__(cdpmod.CDPClient)
        c_stub.role = "work"
        calls = []

        def fake_call(method, params=None, timeout=15.0):
            calls.append((method, params))
            if method == "Page.captureScreenshot":
                return {"data": base64.b64encode(b"\xff\xd8\xff\xe0TESTJPEG").decode("ascii")}
            return {}

        c_stub.call = fake_call
        with patch.object(cdpmod.time, "sleep", return_value=None):
            c_stub.click_point(100.0, 200.0)
            c_stub.press_key("Enter", "Enter", 13)
        self.assertTrue(any(m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed" for m, p in calls))
        self.assertTrue(any(m == "Input.dispatchKeyEvent" and p.get("key") == "Enter" for m, p in calls))

        with tempfile.TemporaryDirectory() as td:
            shot = Path(td) / "sub" / "shot.jpg"
            res = c_stub.capture_jpeg(shot, quality=60)
            self.assertTrue(shot.exists())
            self.assertEqual(res["path"], str(shot))
            self.assertEqual(res["screenshot_path"], str(shot))
            self.assertEqual(res["bytes"], len(b"\xff\xd8\xff\xe0TESTJPEG"))
            self.assertEqual(len(res["sha256"]), 16)

    def test_extract_aweme_id_all_variants_and_sensitive_text_extra_regex(self):
        aid = "7000000000000000009"
        for sample in (
            aid,
            f"https://www.douyin.com/video/{aid}",
            f"https://www.douyin.com/note/{aid}?foo=1",
            f"https://www.douyin.com/slides/{aid}",
            f"https://www.douyin.com/article/{aid}",
            f"https://www.douyin.com/user/self?modal_id={aid}",
            f"https://www.douyin.com/discover?aweme_id={aid}",
            f"https://www.douyin.com/discover?item_id={aid}",
        ):
            self.assertEqual(cdpmod.extract_aweme_id(sample), aid, msg=sample)
        self.assertIsNone(cdpmod.extract_aweme_id(""))
        self.assertIsNone(cdpmod.extract_aweme_id("https://v.douyin.com/iShort/"))

        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / "send.env"
            env_file.write_text('SEESTARS_EXTRA_SENSITIVE_REGEX="secret_project_codename|CUSTOM_TOKEN_\\d+"\n', encoding="utf-8")
            self.assertIsNone(cdpmod.check_sensitive_text("这是一条完全正常的日常评论", send_env_file=env_file))
            self.assertEqual(
                cdpmod.check_sensitive_text("不要泄露 secret_project_codename 哦", send_env_file=env_file),
                "sensitive_content_matched",
            )
            self.assertEqual(
                cdpmod.check_sensitive_text("带有 CUSTOM_TOKEN_99 的文本", send_env_file=env_file),
                "sensitive_content_matched",
            )
            with patch.dict(os.environ, {"SEESTARS_EXTRA_SENSITIVE_REGEX": "ENV_ONLY_SECRET"}):
                self.assertEqual(
                    cdpmod.check_sensitive_text("contains ENV_ONLY_SECRET here", send_env_file=env_file),
                    "sensitive_content_matched",
                )
            # Invalid regex in SEESTARS_EXTRA_SENSITIVE_REGEX must never crash
            env_file.write_text("SEESTARS_EXTRA_SENSITIVE_REGEX=[unclosed_regex\n", encoding="utf-8")
            self.assertIsNone(cdpmod.check_sensitive_text("normal text", send_env_file=env_file))
            self.assertEqual(
                cdpmod.check_sensitive_text("literal [unclosed_regex match", send_env_file=env_file),
                "sensitive_content_matched",
            )

    def test_unified_task_budget_and_aliases(self):
        import douyin_comment as dc
        import douyin_read as dread

        self.assertTrue(issubclass(dread.ReadBudget, cdpmod.TaskBudget))
        self.assertTrue(issubclass(dc.ActionBudget, cdpmod.TaskBudget))

        now = [100.0]
        tb = cdpmod.TaskBudget(timeout_s=20.0, heartbeat_s=5.0, cleanup_buffer_s=2.0, clock=lambda: now[0])
        self.assertAlmostEqual(tb.remaining(), 18.0)
        self.assertFalse(tb.expired())
        self.assertAlmostEqual(tb.cap_timeout(10.0), 10.0)
        now[0] = 115.0
        self.assertAlmostEqual(tb.cap_timeout(10.0), 3.0)
        now[0] = 119.0
        self.assertTrue(tb.expired())
        self.assertTrue(tb.timed_out)
        self.assertEqual(tb.cap_timeout(10.0), 0.0)

        self.assertIsNone(dread.ReadBudget(timeout_s=0.0, heartbeat_s=0.0).remaining())
        self.assertEqual(dc.ActionBudget(timeout_s=0.0, heartbeat_s=0.0).remaining(), float("inf"))

    def test_env_path_overrides_propagate_across_modules(self):
        bin_dir = Path(__file__).resolve().parent.parent / "bin"
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            state_dir = td_p / "state"
            custom_bin = td_p / "custom_bin"
            tmp_dir = td_p / "tmp_out"
            state_dir.mkdir()
            custom_bin.mkdir()
            tmp_dir.mkdir()

            env = os.environ.copy()
            env["SEESTARS_STATE_DIR"] = str(state_dir)
            env["SEESTARS_BIN_DIR"] = str(custom_bin)
            env["SEESTARS_CDP_HTTP"] = "http://127.0.0.1:19222/"
            env["SEESTARS_TMP_DIR"] = str(tmp_dir)
            env.pop("SEESTARS_LOCKFILE", None)

            code = (
                "import json, sys; "
                f"sys.path.insert(0, {str(bin_dir)!r}); "
                "import douyin_cdp as c, douyin_actions as a, douyin_read as r, "
                "douyin_comment as cm, douyin_react as rc, douyin_browse as br; "
                "print(json.dumps({"
                "'cdp_db': str(c.STATE_DB), 'cdp_env': str(c.SEND_ENV_FILE), "
                "'cdp_refs': str(c.REFS_DIR), 'cdp_lock': c.DEFAULT_LOCKFILE, "
                "'cdp_wrap': c.LOCK_WRAPPER, 'cdp_http': c.CDP_HTTP, 'cdp_tmp': str(c.TMP_DIR), "
                "'act_db': str(a.DEFAULT_DB), 'read_out': str(r.DEFAULT_OUT_DIR), "
                "'cm_db': str(cm.STATE_DB), 'rc_db': str(rc.STATE_DB), 'br_db': str(br.STATE_DB)"
                "}))"
            )
            proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            out = json.loads(proc.stdout.strip())
            self.assertEqual(out["cdp_db"], str(state_dir / "state.db"))
            self.assertEqual(out["cdp_env"], str(state_dir / "send.env"))
            self.assertEqual(out["cdp_refs"], str(state_dir))
            self.assertEqual(out["cdp_lock"], str(state_dir / "patrol.lock"))
            self.assertEqual(out["cdp_wrap"], str(custom_bin / "run-with-lock.sh"))
            self.assertEqual(out["cdp_http"], "http://127.0.0.1:19222")
            self.assertEqual(out["cdp_tmp"], str(tmp_dir))
            self.assertEqual(out["act_db"], str(state_dir / "state.db"))
            self.assertEqual(out["read_out"], str(tmp_dir))
            self.assertEqual(out["cm_db"], str(state_dir / "state.db"))
            self.assertEqual(out["rc_db"], str(state_dir / "state.db"))
            self.assertEqual(out["br_db"], str(state_dir / "state.db"))

    def test_video_digest_thin_wrapper_clean_and_guards_chat_url(self):
        bin_dir = Path(__file__).resolve().parent.parent / "bin"
        vd_path = bin_dir / "video-digest.py"
        src = vd_path.read_text(encoding="utf-8")
        self.assertNotIn('sys.path.insert(0, "/opt/seestars/bin")', src)
        self.assertNotIn("def cdp_call(", src)
        self.assertNotIn("def list_page_tabs(", src)
        self.assertIn("import douyin_cdp as cdpmod", src)

        proc_help = subprocess.run([sys.executable, str(vd_path), "--help"], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc_help.returncode, 0)
        self.assertIn("--frames", proc_help.stdout)
        self.assertIn("--keep-page", proc_help.stdout)

        proc_chat = subprocess.run(
            [sys.executable, str(vd_path), "https://www.douyin.com/chat", "--no-lock"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc_chat.returncode, 2)
        payload = json.loads(proc_chat.stdout.strip())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "refused_chat_url_on_work_tab")

    def test_capture_failure_diag_prunes_and_never_throws(self):
        import base64
        # 1. Safe empty dict on None, unconfigured MagicMock, or raising mock
        self.assertEqual(cdpmod.capture_failure_diag(None, "empty"), {})
        self.assertEqual(cdpmod.capture_failure_diag(MagicMock(), "mock"), {})
        bad_cdp = MagicMock()
        bad_cdp.capture_jpeg.side_effect = RuntimeError("closed")
        bad_cdp.call.side_effect = RuntimeError("closed")
        self.assertEqual(cdpmod.capture_failure_diag(bad_cdp, "boom"), {})

        # 2. Captures via call("Page.captureScreenshot") and prunes older diag_*.jpg beyond keep_latest=3
        class CallOnlyCDP:
            def __init__(self):
                self.qualities = []

            def call(self, method, params=None, timeout=15.0):
                if method == "Page.captureScreenshot":
                    self.qualities.append((params or {}).get("quality"))
                    return {"data": base64.b64encode(b"\xff\xd8\xff\xe0DIAGBYTES").decode("ascii")}
                return {}

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            # Unrelated file must NOT be pruned
            keep_other = out_dir / "other_file.jpg"
            keep_other.write_bytes(b"keep")
            fake = CallOnlyCDP()
            shots = []
            for idx in range(5):
                res = cdpmod.capture_failure_diag(
                    fake,
                    f"case_{idx}",
                    out_dir=out_dir,
                    hint={"step": idx},
                    keep_latest=3,
                )
                self.assertIn("diag_screenshot", res)
                self.assertEqual(res["diag_bytes"], len(b"\xff\xd8\xff\xe0DIAGBYTES"))
                self.assertEqual(res["diag_hint"], {"step": idx})
                shots.append(Path(res["diag_screenshot"]))
                # Tiny sleep / distinct mtime bump so ordering is deterministic
                os.utime(shots[-1], (1700000000 + idx, 1700000000 + idx))

            self.assertEqual(fake.qualities, [45] * 5)
            remaining = sorted(out_dir.glob("diag_*.jpg"))
            self.assertEqual(len(remaining), 3)
            self.assertTrue(keep_other.exists())

    def test_capture_jpeg_quality_clamp_allows_low_diag_quality(self):
        import base64

        c_stub = cdpmod.CDPClient.__new__(cdpmod.CDPClient)
        c_stub.role = "work"
        seen_params = []

        def fake_call(method, params=None, timeout=15.0):
            if method == "Page.captureScreenshot":
                seen_params.append(dict(params or {}))
                return {"data": base64.b64encode(b"\xff\xd8\xff\xe0OK").decode("ascii")}
            return {}

        c_stub.call = fake_call
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "q.jpg"
            c_stub.capture_jpeg(p)
            c_stub.capture_jpeg(p, quality=30)
            c_stub.capture_jpeg(p, quality=20)
            c_stub.capture_jpeg(p, quality=5)
            c_stub.capture_jpeg(p, quality=120)
        self.assertEqual([x["quality"] for x in seen_params], [75, 30, 20, 15, 95])

    def test_capture_failure_diag_adaptive_quality_and_clip_downgrade(self):
        import base64

        # 1. Real CDPClient.capture_jpeg path: q=45 (86KB) -> q=30 (71KB) -> q=20 (48KB <= 65KB)
        c_stub = cdpmod.CDPClient.__new__(cdpmod.CDPClient)
        c_stub.role = "work"
        attempts = []

        def fake_call_quality(method, params=None, timeout=15.0):
            if method == "Page.captureScreenshot":
                q = (params or {}).get("quality")
                attempts.append((q, (params or {}).get("clip")))
                sizes = {45: 86272, 30: 71000, 20: 48000}
                payload = b"\xff\xd8\xff\xe0" + b"A" * (sizes[q] - 4)
                return {"data": base64.b64encode(payload).decode("ascii")}
            return {}

        c_stub.call = fake_call_quality
        with tempfile.TemporaryDirectory() as td:
            res = cdpmod.capture_failure_diag(c_stub, "live_video", out_dir=td, max_bytes=65000)
            self.assertEqual(attempts, [(45, None), (30, None), (20, None)])
            self.assertEqual(res["diag_bytes"], 48000)
            self.assertLessEqual(res["diag_bytes"], 65000)
            shot_p = Path(res["diag_screenshot"])
            self.assertTrue(shot_p.exists())
            self.assertEqual(shot_p.stat().st_size, 48000)

        # 2. High-entropy frame still >65KB at q=20 triggers viewport clip scale=0.75 downgrade
        c_clip = cdpmod.CDPClient.__new__(cdpmod.CDPClient)
        c_clip.role = "work"
        clip_attempts = []

        def fake_call_clip(method, params=None, timeout=15.0):
            if method == "Page.getLayoutMetrics":
                return {"cssLayoutViewport": {"pageX": 0, "pageY": 120, "clientWidth": 1280, "clientHeight": 720}}
            if method == "Page.captureScreenshot":
                q = (params or {}).get("quality")
                clip = (params or {}).get("clip")
                clip_attempts.append((q, clip))
                size = 39000 if (clip and clip.get("scale") == 0.75) else 72000
                payload = b"\xff\xd8\xff\xe0" + b"B" * (size - 4)
                return {"data": base64.b64encode(payload).decode("ascii")}
            return {}

        c_clip.call = fake_call_clip
        with tempfile.TemporaryDirectory() as td:
            res2 = cdpmod.capture_failure_diag(c_clip, "dense_frame", out_dir=td, max_bytes=65000)
            self.assertEqual(len(clip_attempts), 4)
            self.assertEqual([a[0] for a in clip_attempts], [45, 30, 20, 20])
            self.assertIsNone(clip_attempts[2][1])
            self.assertEqual(
                clip_attempts[3][1],
                {"x": 0.0, "y": 120.0, "width": 1280.0, "height": 720.0, "scale": 0.75},
            )
            self.assertEqual(res2["diag_bytes"], 39000)
            self.assertLessEqual(res2["diag_bytes"], 65000)
            self.assertEqual(Path(res2["diag_screenshot"]).stat().st_size, 39000)

        # 3. CallOnlyCDP adaptive downgrade writes compact JPEG <= max_bytes
        class AdaptiveCallOnlyCDP:
            def __init__(self):
                self.seen = []

            def call(self, method, params=None, timeout=15.0):
                if method == "Page.captureScreenshot":
                    q = (params or {}).get("quality")
                    self.seen.append(q)
                    size = 82000 if q >= 45 else 44000
                    return {"data": base64.b64encode(b"C" * size).decode("ascii")}
                return {}

        with tempfile.TemporaryDirectory() as td:
            c_only = AdaptiveCallOnlyCDP()
            res3 = cdpmod.capture_failure_diag(c_only, "call_only", out_dir=td, max_bytes=65000)
            self.assertEqual(c_only.seen, [45, 30])
            self.assertEqual(res3["diag_bytes"], 44000)
            self.assertEqual(Path(res3["diag_screenshot"]).stat().st_size, 44000)

        # 4. Simple mock whose capture_jpeg(out_path, quality=75) does NOT accept clip kwarg stays mock-safe
        class NoClipKwargCDP:
            def __init__(self):
                self.qualities = []

            def eval_js(self, expr, timeout=2.0):
                return {"x": 0, "y": 0, "width": 1280, "height": 720}

            def capture_jpeg(self, out_path, quality=75):
                self.qualities.append(quality)
                size = 51000 if quality <= 15 else 75000
                p = Path(out_path)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"D" * size)
                return {"path": str(p), "bytes": size}

        with tempfile.TemporaryDirectory() as td:
            c_noclip = NoClipKwargCDP()
            res4 = cdpmod.capture_failure_diag(c_noclip, "no_clip_mock", out_dir=td, max_bytes=65000)
            self.assertEqual(c_noclip.qualities, [45, 30, 20, 15])
            self.assertEqual(res4["diag_bytes"], 51000)
            self.assertLessEqual(res4["diag_bytes"], 65000)

        # 5. Retry exception keeps the earlier valid capture instead of throwing or dropping diag
        class FlakyRetryCDP:
            def capture_jpeg(self, out_path, quality=75):
                if quality == 45:
                    p = Path(out_path)
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(b"E" * 70000)
                    return {"path": str(p), "bytes": 70000}
                raise RuntimeError("transient cdp drop")

        with tempfile.TemporaryDirectory() as td:
            res5 = cdpmod.capture_failure_diag(FlakyRetryCDP(), "flaky_retry", out_dir=td, max_bytes=65000)
            self.assertEqual(res5["diag_bytes"], 70000)
            self.assertTrue(Path(res5["diag_screenshot"]).exists())


class TestPhase2WriteSafetyGuards(unittest.TestCase):
    def _init_db(self, db_path: Path) -> None:
        import sqlite3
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
                INSERT OR REPLACE INTO patrol_state(key, value) VALUES('fsm_state', 'IDLE');
                """
            )
            con.commit()
        finally:
            con.close()
        da.init_schema(db_path)

    def test_account_fingerprint_lock_and_probe(self):
        raw_uid = "abcdef0123456789fedcba9876543210"
        other_uid = "11111111222222223333333344444444"
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            self._init_db(db_path)

            with warnings.catch_warnings():
                warnings.simplefilter("error", ResourceWarning)

                # Unbound -> allowed
                v0 = cdpmod.verify_account_fingerprint(None, db_path=db_path)
                self.assertTrue(v0["ok"])
                self.assertFalse(v0["bound"])

                # Masking & hashing
                self.assertEqual(len(cdpmod.compute_account_fingerprint(raw_uid)), 64)
                masked = cdpmod.mask_account_id(raw_uid)
                self.assertEqual(masked, "abcd***3210")
                self.assertNotIn(raw_uid, masked)

                # Bind stores ONLY hash & masked preview, never raw ID
                b = cdpmod.bind_account_fingerprint(raw_uid, db_path=db_path, source="cookie:uid_tt")
                self.assertTrue(b["ok"])
                self.assertTrue(b["bound"])
                self.assertEqual(b["masked_account"], "abcd***3210")
                with cdpmod.open_db(db_path) as con:
                    all_vals = [str(r["value"]) for r in con.execute("SELECT value FROM patrol_state").fetchall()]
                    all_ev = [str(r["detail"]) for r in con.execute("SELECT detail FROM events").fetchall()]
                for blob in all_vals + all_ev:
                    self.assertNotIn(raw_uid, blob)

                # Match -> allowed
                v_ok = cdpmod.verify_account_fingerprint(raw_uid, db_path=db_path)
                self.assertTrue(v_ok["ok"])
                self.assertTrue(v_ok["bound"])
                self.assertTrue(v_ok["matched"])

                # Mismatch -> blocked with account_mismatch
                v_bad = cdpmod.verify_account_fingerprint(other_uid, db_path=db_path)
                self.assertFalse(v_bad["ok"])
                self.assertEqual(v_bad["error"], "account_mismatch")
                self.assertEqual(v_bad["reason"], "fingerprint_mismatch")

                # Unreadable when bound -> blocked with account_mismatch
                v_none = cdpmod.verify_account_fingerprint(None, db_path=db_path)
                self.assertFalse(v_none["ok"])
                self.assertEqual(v_none["error"], "account_mismatch")
                self.assertEqual(v_none["reason"], "current_account_unreadable")

                # Reset -> unbound again
                rst = cdpmod.reset_account_fingerprint(db_path=db_path)
                self.assertTrue(rst["ok"])
                self.assertFalse(rst["bound"])
                self.assertTrue(cdpmod.verify_account_fingerprint(None, db_path=db_path)["ok"])
                gc.collect()

        # Live probe: primary Network.getCookies (uid_tt / uid_tt_ss / passport_uid) without eval_js or navigation
        fake_cookie_cdp = MagicMock()
        fake_cookie_cdp.call.return_value = {
            "cookies": [
                {"name": "ttwid", "value": "ignore"},
                {"name": "uid_tt_ss", "value": other_uid},
                {"name": "uid_tt", "value": raw_uid},
            ]
        }
        detail = cdpmod.probe_current_account_detail(fake_cookie_cdp)
        self.assertEqual(detail["account_id"], raw_uid)
        self.assertEqual(detail["source"], "cookie:uid_tt")
        fake_cookie_cdp.eval_js.assert_not_called()

        # Fallback to JS when cookies absent
        fake_js_cdp = MagicMock()
        fake_js_cdp.call.return_value = {"cookies": []}
        fake_js_cdp.eval_js.return_value = {"account_id": "MS4wLjAB_demo_self", "source": "localStorage:user_info"}
        self.assertEqual(cdpmod.probe_current_account_id(fake_js_cdp), "MS4wLjAB_demo_self")

    def test_rate_limit_cooldown_backoff_clear_and_reset(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            self._init_db(db_path)

            with warnings.catch_warnings():
                warnings.simplefilter("error", ResourceWarning)

                c0 = cdpmod.check_write_cooldown(db_path=db_path, now=1000.0)
                self.assertFalse(c0["active"])
                self.assertEqual(c0["streak"], 0)

                # Streak 1 -> 900s
                r1 = cdpmod.record_rate_limit_cooldown("comment:rate_limited", db_path=db_path, now=1000.0)
                self.assertEqual(r1["streak"], 1)
                self.assertEqual(r1["cooldown_duration_sec"], 900)
                c1_mid = cdpmod.check_write_cooldown(db_path=db_path, now=1500.0)
                self.assertTrue(c1_mid["active"])
                self.assertEqual(c1_mid["cooldown_remaining_sec"], 400)
                self.assertIsNotNone(c1_mid["retry_after"])
                c1_exp = cdpmod.check_write_cooldown(db_path=db_path, now=1905.0)
                self.assertFalse(c1_exp["active"])
                self.assertEqual(c1_exp["streak"], 1)

                # Streak 2 -> 3600s
                r2 = cdpmod.record_rate_limit_cooldown("like:rate_limited", db_path=db_path, now=2000.0)
                self.assertEqual(r2["streak"], 2)
                self.assertEqual(r2["cooldown_duration_sec"], 3600)

                # Streak 3 & 4 -> 21600s
                r3 = cdpmod.record_rate_limit_cooldown("follow:rate_limited", db_path=db_path, now=6000.0)
                self.assertEqual(r3["streak"], 3)
                self.assertEqual(r3["cooldown_duration_sec"], 21600)
                r4 = cdpmod.record_rate_limit_cooldown("follow:rate_limited", db_path=db_path, now=30000.0)
                self.assertEqual(r4["streak"], 4)
                self.assertEqual(r4["cooldown_duration_sec"], 21600)

                # Confirmed success resets streak
                cdpmod.reset_cooldown_streak_on_success(db_path=db_path)
                c_reset = cdpmod.check_write_cooldown(db_path=db_path, now=30005.0)
                self.assertFalse(c_reset["active"])
                self.assertEqual(c_reset["streak"], 0)

                # Manual clear works too
                cdpmod.record_rate_limit_cooldown("manual_test", db_path=db_path, now=40000.0)
                self.assertTrue(cdpmod.check_write_cooldown(db_path=db_path, now=40010.0)["active"])
                clr = cdpmod.clear_rate_limit_cooldown(db_path=db_path)
                self.assertTrue(clr["ok"])
                self.assertFalse(cdpmod.check_write_cooldown(db_path=db_path, now=40010.0)["active"])
                gc.collect()

    def test_write_fuse_buckets_env_overrides_windows_and_pruning(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            env_file = Path(td) / "send.env"
            self._init_db(db_path)
            env_file.write_text(
                "SEESTARS_ALLOW_SEND=1\n"
                "SEESTARS_FUSE_LIKE_24H=2\n"
                "SEESTARS_FUSE_COMMENT_24H=0\n"
                "SEESTARS_FUSE_CHAT_1H=2\n",
                encoding="utf-8",
            )
            t0 = 1700000000.0

            with warnings.catch_warnings():
                warnings.simplefilter("error", ResourceWarning)

                # Summary works cleanly even before write_fuse_log table exists
                s0 = cdpmod.get_write_fuse_summary(db_path=db_path, send_env_file=env_file, now=t0)
                self.assertEqual(set(s0.keys()), {"like", "favorite", "comment", "follow", "share", "chat"})
                self.assertEqual(s0["like"]["limit"], 2)
                self.assertEqual(s0["favorite"]["limit"], 40)
                self.assertEqual(s0["follow"]["limit"], 15)
                self.assertEqual(s0["share"]["limit"], 30)
                self.assertTrue(s0["comment"]["disabled"])

                # Like bucket covers BOTH like and comment_like
                cdpmod.record_write_fuse_event("like", target_key="7000000000000000001", db_path=db_path, now=t0)
                self.assertTrue(cdpmod.check_write_fuse("comment_like", db_path=db_path, send_env_file=env_file, now=t0 + 10)["allowed"])
                cdpmod.record_write_fuse_event("comment_like", target_key="7000000000000000001:c1", db_path=db_path, now=t0 + 20)
                f_like = cdpmod.check_write_fuse("like", db_path=db_path, send_env_file=env_file, now=t0 + 30)
                self.assertFalse(f_like["allowed"])
                self.assertTrue(f_like["tripped"])
                self.assertEqual(f_like["count"], 2)
                self.assertEqual(f_like["limit"], 2)

                # Comment bucket disabled via 0 -> always allowed
                cdpmod.record_write_fuse_event("comment", target_key="a1", db_path=db_path, now=t0)
                cdpmod.record_write_fuse_event("comment_reply", target_key="a1:c1", db_path=db_path, now=t0 + 5)
                f_cm = cdpmod.check_write_fuse("comment", db_path=db_path, send_env_file=env_file, now=t0 + 10)
                self.assertTrue(f_cm["allowed"])
                self.assertTrue(f_cm["disabled"])

                # Chat bucket uses 1h sliding window and covers chat_send/chat_react/chat_recall
                cdpmod.record_write_fuse_event("chat_send", target_key="chatA", db_path=db_path, now=t0)
                cdpmod.record_write_fuse_event("chat_react", target_key="chatA", db_path=db_path, now=t0 + 10)
                self.assertFalse(cdpmod.check_write_fuse("chat_recall", db_path=db_path, send_env_file=env_file, now=t0 + 120)["allowed"])
                # After 1h + 60s, those 2 events expire out of window
                self.assertTrue(cdpmod.check_write_fuse("chat_recall", db_path=db_path, send_env_file=env_file, now=t0 + 3700)["allowed"])

                # Auto-prune rows older than 7 days
                old_res = cdpmod.record_write_fuse_event("share", target_key="old", db_path=db_path, now=t0 - 8 * 86400)
                self.assertEqual(old_res["pruned"], 0)
                prune_res = cdpmod.record_write_fuse_event("share", target_key="new", db_path=db_path, now=t0 + 100)
                self.assertGreaterEqual(prune_res["pruned"], 1)
                gc.collect()

    def test_write_paths_block_with_exit_5_and_never_block_dry_run(self):
        import argparse
        import douyin_browse as dbrowse
        import douyin_comment as dc
        import douyin_react as dr
        ctl = _load_douyin_ctl()

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            env_file = Path(td) / "send.env"
            self._init_db(db_path)
            env_file.write_text(
                "SEESTARS_ALLOW_SEND=1\n"
                "SEESTARS_FUSE_LIKE_24H=1\n"
                "SEESTARS_FUSE_COMMENT_24H=1\n"
                "SEESTARS_FUSE_FOLLOW_24H=1\n"
                "SEESTARS_FUSE_CHAT_1H=1\n",
                encoding="utf-8",
            )
            with cdpmod.open_db(db_path) as con:
                con.execute("INSERT INTO allowed_chats(chat_name, note) VALUES('示例好友', 'test')")

            # Active cooldown blocks real --send on comment, like, follow, engage with EXIT_BLOCKED_GATE=5
            cdpmod.record_rate_limit_cooldown("unit_test_rl", db_path=db_path)

            cm_args = argparse.Namespace(
                target_pos="7000000000000000003", target_opt=None,
                text_pos="测试评论", text_opt=None,
                task_id="t_cd", reply_to="", type="auto",
                send=True, dry_run=False, dedupe="any", author="",
                audit_retry=False, max_attempts=2, screenshot="none",
                keep_draft=False, no_park=True, reuse_if_loaded=False,
                timeout=30.0, heartbeat=0.0,
            )
            res_cm, code_cm = dc.run_comment(cm_args, db_path=db_path, send_env_file=env_file)
            self.assertEqual(code_cm, cdpmod.EXIT_BLOCKED_GATE)
            self.assertEqual(res_cm["error"], "rate_limit_cooldown_active")

            lk_args = argparse.Namespace(
                target_pos="7000000000000000003", target_opt=None,
                task_id="t_cd", type="auto", send=True, dry_run=False,
                audit_retry=False, max_attempts=2, screenshot="none",
                no_park=True, reuse_if_loaded=False, timeout=30.0, heartbeat=0.0,
            )
            res_lk, code_lk = dr.run_react("like", lk_args, db_path=db_path, send_env_file=env_file)
            self.assertEqual(code_lk, cdpmod.EXIT_BLOCKED_GATE)
            self.assertEqual(res_lk["error"], "rate_limit_cooldown_active")

            fl_args = argparse.Namespace(
                target="MS4wLjABAAAA_test_cd", unfollow=False, task_id="t_cd",
                send=True, dry_run=False, audit_retry=False, max_attempts=2,
                no_park=True, reuse_if_loaded=False,
            )
            res_fl, code_fl = dbrowse.run_follow(fl_args, db_path=db_path, send_env_file=env_file)
            self.assertEqual(code_fl, cdpmod.EXIT_BLOCKED_GATE)
            self.assertEqual(res_fl["error"], "rate_limit_cooldown_active")

            eg_args = argparse.Namespace(
                target="7000000000000000003", like=True, favorite=False, comment="",
                task_id="t_cd", type="auto", send=True, dry_run=False,
                audit_retry=False, max_attempts=2, screenshot="none",
                no_park=True, reuse_if_loaded=False,
            )
            res_eg, code_eg = dbrowse.run_engage(eg_args, db_path=db_path, send_env_file=env_file)
            self.assertEqual(code_eg, cdpmod.EXIT_BLOCKED_GATE)
            self.assertEqual(res_eg["error"], "rate_limit_cooldown_active")

            # Chat real --send (say / chat-react --send / chat-recall --send) blocked BEFORE ensure_conversation_open!
            fake_chat_cdp = MagicMock()
            fake_chat_cdp.target_id = "CHAT_T1"
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "抖音"}
            parser = ctl.build_parser()

            for argv, fn in (
                (["say", "示例好友", "测试消息"], ctl.cmd_reply),
                (["chat-react", "示例好友", "--emoji", "赞", "--send"], ctl.cmd_chat_react),
                (["chat-recall", "示例好友", "--send"], ctl.cmd_chat_recall),
            ):
                buf = io.StringIO()
                open_spy = MagicMock(return_value={"ok": True})
                with patch.object(ctl, "STATE_DB", db_path), \
                     patch.object(ctl, "SEND_ENV_FILE", env_file), \
                     patch.object(ctl, "connect_chat_hydrated", return_value=(fake_chat_cdp, {"created": False})), \
                     patch.object(ctl, "check_page_health", return_value=fake_health), \
                     patch.object(ctl.douyin_chat, "ensure_conversation_open", open_spy), \
                     patch("sys.stdout", buf):
                    with self.assertRaises(SystemExit) as cm_exit:
                        fn(parser.parse_args(argv))
                self.assertEqual(cm_exit.exception.code, cdpmod.EXIT_BLOCKED_GATE, msg=argv)
                open_spy.assert_not_called()
                out = json.loads(buf.getvalue())
                self.assertFalse(out["ok"])
                self.assertEqual(out["error"], "rate_limit_cooldown_active")

            # CLI: account bind / status / reset, fsm clear-cooldown & show, status summary
            fake_chat_cdp.call.return_value = {"cookies": [{"name": "uid_tt", "value": "99887766554433221100aabbccddeeff"}]}
            with patch.object(ctl, "STATE_DB", db_path), \
                 patch.object(ctl, "SEND_ENV_FILE", env_file), \
                 patch.object(ctl, "connect", return_value=fake_chat_cdp), \
                 patch.object(ctl, "list_page_tabs", return_value=[{"id": "CHAT_T1", "url": "https://www.douyin.com/chat", "title": "抖音"}]), \
                 patch.object(ctl, "check_page_health", return_value=fake_health), \
                 patch.object(ctl, "run_sh", return_value=""):

                # account bind
                b_buf = io.StringIO()
                with patch("sys.stdout", b_buf):
                    with self.assertRaises(SystemExit) as cm_b:
                        ctl.cmd_account(parser.parse_args(["account", "bind"]))
                self.assertEqual(cm_b.exception.code, 0)
                b_out = json.loads(b_buf.getvalue())
                self.assertTrue(b_out["bound"])
                self.assertEqual(b_out["masked_account"], "9988***eeff")
                self.assertNotIn("99887766554433221100aabbccddeeff", b_buf.getvalue())

                # account status (matches)
                s_buf = io.StringIO()
                with patch("sys.stdout", s_buf):
                    with self.assertRaises(SystemExit) as cm_s:
                        ctl.cmd_account(parser.parse_args(["account", "status"]))
                self.assertEqual(cm_s.exception.code, 0)
                s_out = json.loads(s_buf.getvalue())
                self.assertTrue(s_out["verification"]["matched"])

                # fsm show includes account_lock & cooldown
                f_buf = io.StringIO()
                with patch("sys.stdout", f_buf):
                    with self.assertRaises(SystemExit) as cm_f:
                        ctl.cmd_fsm(parser.parse_args(["fsm", "show"]))
                self.assertEqual(cm_f.exception.code, 0)
                f_out = json.loads(f_buf.getvalue())
                self.assertTrue(f_out["account_lock"]["bound"])
                self.assertTrue(f_out["cooldown"]["active"])

                # fsm clear-cooldown
                c_buf = io.StringIO()
                with patch("sys.stdout", c_buf):
                    with self.assertRaises(SystemExit) as cm_c:
                        ctl.cmd_fsm(parser.parse_args(["fsm", "clear-cooldown"]))
                self.assertEqual(cm_c.exception.code, 0)
                c_out = json.loads(c_buf.getvalue())
                self.assertFalse(c_out["cooldown"]["active"])

                # status exposes account_lock, cooldown, write_fuse
                st_buf = io.StringIO()
                with patch("sys.stdout", st_buf):
                    with self.assertRaises(SystemExit) as cm_st:
                        ctl.cmd_status(parser.parse_args(["status"]))
                self.assertEqual(cm_st.exception.code, 0)
                st_out = json.loads(st_buf.getvalue())
                self.assertTrue(st_out["account_lock"]["bound"])
                self.assertFalse(st_out["cooldown"]["active"])
                self.assertIn("like", st_out["write_fuse"])
                self.assertIn("chat", st_out["write_fuse"])

                # account mismatch blocks chat say --send with EXIT_BLOCKED_GATE=5
                fake_chat_cdp.call.return_value = {"cookies": [{"name": "uid_tt", "value": "different_account_id_1234567890"}]}
                m_buf = io.StringIO()
                with patch.object(ctl, "connect_chat_hydrated", return_value=(fake_chat_cdp, {"created": False})), \
                     patch("sys.stdout", m_buf):
                    with self.assertRaises(SystemExit) as cm_m:
                        ctl.cmd_reply(parser.parse_args(["say", "示例好友", "测试"]))
                self.assertEqual(cm_m.exception.code, cdpmod.EXIT_BLOCKED_GATE)
                m_out = json.loads(m_buf.getvalue())
                self.assertEqual(m_out["error"], "account_mismatch")

                # account reset
                r_buf = io.StringIO()
                with patch("sys.stdout", r_buf):
                    with self.assertRaises(SystemExit) as cm_r:
                        ctl.cmd_account(parser.parse_args(["account", "reset"]))
                self.assertEqual(cm_r.exception.code, 0)
                self.assertFalse(json.loads(r_buf.getvalue())["bound"])

    def test_dry_run_never_blocked_and_account_mismatch_blocks_work_tab_writes(self):
        import argparse
        import douyin_browse as dbrowse
        import douyin_comment as dc
        import douyin_react as dr

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            env_file = Path(td) / "send.env"
            self._init_db(db_path)
            env_file.write_text(
                "SEESTARS_ALLOW_SEND=1\n"
                "SEESTARS_FUSE_LIKE_24H=1\n"
                "SEESTARS_FUSE_COMMENT_24H=1\n"
                "SEESTARS_FUSE_FOLLOW_24H=1\n",
                encoding="utf-8",
            )
            # Bind account to UID_A, trip fuse, and activate cooldown
            cdpmod.bind_account_fingerprint("uid_bound_aaaaaaaaaaaaaaaaaaaaaa", db_path=db_path)
            cdpmod.record_write_fuse_event("like", target_key="7000000000000000001", db_path=db_path)
            cdpmod.record_rate_limit_cooldown("rl_test", db_path=db_path)

            # 1. Dry-run like MUST NOT be blocked by cooldown/fuse/account_lock
            fake_work = MagicMock()
            fake_work.target_id = "W1"
            fake_work.events = []
            fake_work.eval_js.return_value = "https://www.douyin.com/video/7000000000000000003"
            fake_work.call.return_value = {"cookies": [{"name": "uid_tt", "value": "uid_other_bbbbbbbbbbbbbbbbbbbbbb"}]}

            lk_dry = argparse.Namespace(
                target_pos="7000000000000000003", target_opt=None,
                task_id="t_dry", type="auto", send=False, dry_run=True,
                audit_retry=False, max_attempts=2, screenshot="none",
                no_park=True, reuse_if_loaded=False, timeout=30.0, heartbeat=0.0,
            )
            with patch.object(dc, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}), \
                 patch.object(dc, "CDPClient", return_value=fake_work), \
                 patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/video/7000000000000000003"}), \
                 patch.object(dc, "read_and_stop_playback", return_value={"actions": []}), \
                 patch.object(dc, "detect_page_type", return_value="video"), \
                 patch.object(dr, "read_react_state", return_value=({"state": "inactive", "count": 10}, {"state_candidates": [], "detail_bar": None, "viewport": {}})), \
                 patch.object(dr, "locate_and_prepare_button", return_value={"found": True, "source": "e2e", "click_point": {"x": 100.0, "y": 200.0}, "occlusion": {"ok": True}}), \
                 patch.object(dr.time, "sleep", return_value=None):
                res_dry, code_dry = dr.run_react("like", lk_dry, db_path=db_path, send_env_file=env_file)
            self.assertEqual(code_dry, 0)
            self.assertTrue(res_dry["ok"])
            self.assertTrue(res_dry["dry_run"])

            # 2. Clear cooldown & raise fuse; now account_mismatch MUST block real --send on like/comment/follow BEFORE DOM clicks!
            cdpmod.clear_rate_limit_cooldown(db_path=db_path)
            env_file.write_text("SEESTARS_ALLOW_SEND=1\nSEESTARS_FUSE_LIKE_24H=80\nSEESTARS_FUSE_COMMENT_24H=20\nSEESTARS_FUSE_FOLLOW_24H=15\n", encoding="utf-8")

            lk_send = argparse.Namespace(
                target_pos="7000000000000000003", target_opt=None,
                task_id="t_acct", type="auto", send=True, dry_run=False,
                audit_retry=False, max_attempts=2, screenshot="none",
                no_park=True, reuse_if_loaded=False, timeout=30.0, heartbeat=0.0,
            )
            fake_work.human_click.reset_mock()
            with patch.object(dc, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}), \
                 patch.object(dc, "CDPClient", return_value=fake_work), \
                 patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/video/7000000000000000003"}), \
                 patch.object(dr.time, "sleep", return_value=None):
                res_lk_m, code_lk_m = dr.run_react("like", lk_send, db_path=db_path, send_env_file=env_file)
            self.assertEqual(code_lk_m, cdpmod.EXIT_BLOCKED_GATE)
            self.assertEqual(res_lk_m["error"], "account_mismatch")
            fake_work.human_click.assert_not_called()

            cm_send = argparse.Namespace(
                target_pos="7000000000000000003", target_opt=None,
                text_pos="账号错配拦截测试", text_opt=None,
                task_id="t_acct_cm", reply_to="", type="auto",
                send=True, dry_run=False, dedupe="any", author="",
                audit_retry=False, max_attempts=2, screenshot="none",
                keep_draft=False, no_park=True, reuse_if_loaded=False,
                timeout=30.0, heartbeat=0.0,
            )
            with patch.object(dc, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}), \
                 patch.object(dc, "CDPClient", return_value=fake_work), \
                 patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/video/7000000000000000003"}), \
                 patch.object(dc.time, "sleep", return_value=None):
                res_cm_m, code_cm_m = dc.run_comment(cm_send, db_path=db_path, send_env_file=env_file)
            self.assertEqual(code_cm_m, cdpmod.EXIT_BLOCKED_GATE)
            self.assertEqual(res_cm_m["error"], "account_mismatch")
            fake_work.human_click.assert_not_called()

            fl_send = argparse.Namespace(
                target="MS4wLjABAAAA_test_acct", unfollow=False, task_id="t_acct_fl",
                send=True, dry_run=False, audit_retry=False, max_attempts=2,
                no_park=True, reuse_if_loaded=False,
            )
            fake_work.eval_js.return_value = "https://www.douyin.com/user/MS4wLjABAAAA_test_acct"
            with patch.object(cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}), \
                 patch.object(cdpmod, "CDPClient", return_value=fake_work), \
                 patch.object(dbrowse, "_locate_follow_button_dom", return_value={"found": True, "text": "关注"}), \
                 patch.object(cdpmod, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/user/MS4wLjABAAAA_test_acct"}), \
                 patch.object(dbrowse.time, "sleep", return_value=None):
                res_fl_m, code_fl_m = dbrowse.run_follow(fl_send, db_path=db_path, send_env_file=env_file)
            self.assertEqual(code_fl_m, cdpmod.EXIT_BLOCKED_GATE)
            self.assertEqual(res_fl_m["error"], "account_mismatch")
            fake_work.human_click.assert_not_called()

    def test_rate_limit_auto_triggers_cooldown_and_diag_attaches_to_exit_4(self):
        import argparse
        import base64
        import douyin_comment as dc
        import douyin_react as dr

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            env_file = Path(td) / "send.env"
            diag_dir = Path(td) / "diag"
            self._init_db(db_path)
            env_file.write_text("SEESTARS_ALLOW_SEND=1\nSEESTARS_FUSE_LIKE_24H=80\n", encoding="utf-8")

            # 1. EXIT_FAILED_DEFINITE unclear-state attaches diag_screenshot / diag_bytes / diag_hint
            class DiagFakeCDP:
                def __init__(self):
                    self.target_id = "W_DIAG"
                    self.events = []

                def call(self, method, params=None, timeout=15.0):
                    if method == "Page.captureScreenshot":
                        return {"data": base64.b64encode(b"\xff\xd8\xff\xe0FAILDIAG").decode("ascii")}
                    return {}

                def bring_to_front(self):
                    pass

                def pump_events(self, d=0.25):
                    pass

                def eval_js(self, expr, **kw):
                    if "location.href" in expr:
                        return "https://www.douyin.com/video/7000000000000000003"
                    return True

                def close(self):
                    pass

            unclear_args = argparse.Namespace(
                target_pos="7000000000000000003", target_opt=None,
                task_id="t_diag", type="auto", send=False, dry_run=True,
                audit_retry=False, max_attempts=2, screenshot="none",
                no_park=True, reuse_if_loaded=False, timeout=30.0, heartbeat=0.0,
            )
            with patch.object(cdpmod, "TMP_DIR", diag_dir), \
                 patch.object(dc, "get_work_tab", return_value={"id": "W_DIAG", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}), \
                 patch.object(dc, "CDPClient", return_value=DiagFakeCDP()), \
                 patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/video/7000000000000000003"}), \
                 patch.object(dc, "read_and_stop_playback", return_value={"actions": []}), \
                 patch.object(dc, "detect_page_type", return_value="video"), \
                 patch.object(dr, "read_react_state", return_value=({"state": "unclear", "count": None}, {"state_candidates": [], "detail_bar": None, "viewport": {}})), \
                 patch.object(dr.time, "sleep", return_value=None):
                res_u, code_u = dr.run_react("like", unclear_args, db_path=db_path, send_env_file=env_file)
            self.assertEqual(code_u, cdpmod.EXIT_FAILED_DEFINITE)
            self.assertIn("diag_screenshot", res_u)
            self.assertTrue(Path(res_u["diag_screenshot"]).exists())
            self.assertEqual(res_u["diag_bytes"], len(b"\xff\xd8\xff\xe0FAILDIAG"))
            self.assertEqual(res_u["diag_hint"]["aweme_id"], "7000000000000000003")

            # 2. rate_limited=True on real --send records cooldown & write_fuse_log
            fake_rl = MagicMock()
            fake_rl.target_id = "W_RL"
            fake_rl.events = []
            fake_rl.eval_js.return_value = "https://www.douyin.com/video/7000000000000000003"
            rl_body = json.dumps({"status_code": 2154, "status_msg": "操作太频繁，请稍后再试"})

            def _rl_click(_x, _y, **_kw):
                fake_rl.events.extend([
                    {
                        "method": "Network.requestWillBeSent",
                        "params": {"requestId": "req_rl", "request": {"method": "POST", "url": "https://www.douyin.com/aweme/v1/web/commit/item/digg/?aid=6383"}},
                    },
                    {
                        "method": "Network.responseReceived",
                        "params": {"requestId": "req_rl", "response": {"status": 200, "url": "https://www.douyin.com/aweme/v1/web/commit/item/digg/?aid=6383"}},
                    },
                    {
                        "method": "Network.loadingFinished",
                        "params": {"requestId": "req_rl"},
                    },
                ])

            fake_rl.human_click.side_effect = _rl_click
            fake_rl.call.side_effect = lambda m, p=None, timeout=15.0: (
                {"body": rl_body, "base64Encoded": False} if m == "Network.getResponseBody" else {}
            )
            rl_args = argparse.Namespace(
                target_pos="7000000000000000003", target_opt=None,
                task_id="t_rl_auto", type="auto", send=True, dry_run=False,
                audit_retry=False, max_attempts=2, screenshot="none",
                no_park=True, reuse_if_loaded=False, timeout=30.0, heartbeat=0.0,
            )
            count_obj = {"raw": "5", "value": 5, "approximate": False}
            with patch.object(dc, "get_work_tab", return_value={"id": "W_RL", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}), \
                 patch.object(dc, "CDPClient", return_value=fake_rl), \
                 patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/video/7000000000000000003"}), \
                 patch.object(dc, "read_and_stop_playback", return_value={"actions": []}), \
                 patch.object(dc, "detect_page_type", return_value="video"), \
                 patch.object(dr, "read_react_state", return_value=({"state": "inactive", "count": count_obj}, {"state_candidates": [], "detail_bar": None, "viewport": {}})), \
                 patch.object(dr, "locate_and_prepare_button", return_value={"found": True, "source": "e2e", "click_point": {"x": 100.0, "y": 200.0}, "occlusion": {"ok": True}}), \
                 patch.object(dr.time, "sleep", return_value=None):
                res_rl, code_rl = dr.run_react("like", rl_args, db_path=db_path, send_env_file=env_file)
            self.assertEqual(code_rl, cdpmod.EXIT_FAILED_DEFINITE)
            self.assertTrue(res_rl["rate_limited"])
            self.assertIn("cooldown", res_rl)
            self.assertEqual(res_rl["cooldown"]["streak"], 1)
            cd_now = cdpmod.check_write_cooldown(db_path=db_path)
            self.assertTrue(cd_now["active"])
            self.assertEqual(cd_now["streak"], 1)
            fuse_now = cdpmod.check_write_fuse("like", db_path=db_path, send_env_file=env_file)
            self.assertEqual(fuse_now["count"], 1)


if __name__ == "__main__":
    unittest.main()
