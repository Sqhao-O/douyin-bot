#!/usr/bin/env python3
"""
tests/test_canary.py — Offline tests for read-only canary probe and PII-gated fixture export.

Verifies:
  - Tiered health status aggregation: `healthy` (exit 0), `degraded` (exit 0), `broken` (exit 4 / 3).
  - End-to-end `run_canary` across `core`, `chat`, `work`, `all` with zero `Runtime.enable` calls
    and mandatory `work` Tab parking in `finally` even on failure.
  - Live Deviation 8: canary NEVER uses `/hot` `hot/search/list` `group_id` as a video `aweme_id`,
    extracting real non-live videos from `tab/feed` or `/hot` `/video/7...` links instead.
  - `--dump-sanitized-fixture` scrubs PII, remaps real 19-digit IDs into
    `7000000000000000001..7000000000000009999`, and blocks dirty exports via `PiiGateError`.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from douyin_bot.adapters.douyin.endpoints import (
    parse_aweme_detail,
    parse_hot_search_list,
)
from douyin_bot.adapters.douyin.evidence import (
    arbitrate_chat_send,
    arbitrate_work_react_state,
)
from douyin_bot.features.canary import runner as runner_mod
from douyin_bot.features.canary.runner import (
    CanaryCheckResult,
    dump_canary_fixtures,
    evaluate_canary_status,
    extract_video_ids_from_hrefs,
    run_canary,
)
from douyin_bot.runtime.diag import PiiGateError, export_sanitized_fixture, scan_text_for_pii
from douyin_bot.runtime.io_contract import (
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_OK,
)

FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"


class FakeCDPClient:
    """Minimal fake CDPClient asserting zero Runtime.enable and routing call_js_file + NetworkTap."""

    def __init__(self, role: str, responses: Dict[str, Any], xhr_events: Optional[List[Dict[str, Any]]] = None, xhr_bodies: Optional[Dict[str, str]] = None) -> None:
        self.role = role
        self.target_id = f"target_{role}"
        self.responses = responses
        self.events: List[Dict[str, Any]] = []
        self._xhr_events_queue = list(xhr_events or [])
        self._xhr_bodies = dict(xhr_bodies or {})
        self.methods_called: List[str] = []
        self.js_calls: List[Any] = []
        self.navigated_urls: List[str] = []
        self.brought_to_front = False
        self.closed = False

    def bring_to_front(self) -> None:
        self.brought_to_front = True

    def call(self, method: str, params: Any = None, timeout: float = 15.0) -> Dict[str, Any]:
        if method == "Runtime.enable":
            raise AssertionError("FORBIDDEN: Runtime.enable must NEVER be called!")
        self.methods_called.append(method)
        if method == "Network.getCookies":
            return {"cookies": [{"name": "sessionid", "value": "ok_cookie"}]}
        if method == "Network.getResponseBody":
            rid = (params or {}).get("requestId", "")
            return {"body": self._xhr_bodies.get(rid, ""), "base64Encoded": False}
        return {}

    def navigate(self, url: str, timeout: float = 15.0) -> Dict[str, Any]:
        self.navigated_urls.append(url)
        # Emit queued XHR events matching the navigated page
        for ev in list(self._xhr_events_queue):
            if ev.get("_for_prefix") and not url.startswith(ev["_for_prefix"]):
                continue
            self.events.append({k: v for k, v in ev.items() if k != "_for_prefix"})
        return {}

    def pump_events(self, duration: float = 0.25) -> None:
        return None

    def drain_events(self) -> List[Dict[str, Any]]:
        batch = list(self.events)
        self.events.clear()
        return batch

    def call_js_file(self, js_name: str, args: Any = None, **kwargs: Any) -> Any:
        self.js_calls.append((js_name, dict(args or {})))
        key = f"{js_name}:{(args or {}).get('action') or (args or {}).get('kind') or ''}"
        if key in self.responses:
            val = self.responses[key]
            return val(args) if callable(val) else val
        if js_name in self.responses:
            val = self.responses[js_name]
            return val(args) if callable(val) else val
        return {}

    def close(self) -> None:
        self.closed = True


class TestCanaryStatusAndRun(unittest.TestCase):
    def test_evaluate_canary_status_tiers(self) -> None:
        st, rc, warns = evaluate_canary_status([
            CanaryCheckResult("a", "chat", "required", "pass"),
            CanaryCheckResult("b", "chat", "degraded", "pass"),
        ])
        self.assertEqual((st, rc, warns), ("healthy", EXIT_OK, []))

        st2, rc2, warns2 = evaluate_canary_status([
            CanaryCheckResult("a", "chat", "required", "pass"),
            CanaryCheckResult("b", "chat", "degraded", "degraded", degraded_via="dom_fallback"),
        ])
        self.assertEqual((st2, rc2), ("degraded", EXIT_OK))
        self.assertEqual(len(warns2), 1)

        st3, rc3, _ = evaluate_canary_status([
            CanaryCheckResult("a", "chat", "required", "fail", "missing"),
        ])
        self.assertEqual((st3, rc3), ("broken", EXIT_FAILED_DEFINITE))

        st4, rc4, _ = evaluate_canary_status([
            CanaryCheckResult("a", "chat", "required", "fail", "captcha"),
        ], safety_hit=True)
        self.assertEqual((st4, rc4), ("broken", EXIT_CAPTCHA_OR_AUTH))

    def test_extract_video_ids_from_hrefs_ignores_non_video_links(self) -> None:
        ids = extract_video_ids_from_hrefs([
            "https://www.douyin.com/hot",
            "https://www.douyin.com/search/abc",
            "https://www.douyin.com/video/7000000000000000010?previous_page=hot",
            "/video/7000000000000000010",
            "/video/7000000000000000011",
        ])
        self.assertEqual(ids, ["7000000000000000010", "7000000000000000011"])

    def test_run_canary_all_healthy_zero_runtime_enable_and_parks_work(self) -> None:
        hot_body = (FIXTURES_DIR / "xhr_hot_search_list.json").read_text(encoding="utf-8")
        feed_body = (FIXTURES_DIR / "xhr_tab_feed.json").read_text(encoding="utf-8")
        detail_body = (FIXTURES_DIR / "xhr_aweme_detail.json").read_text(encoding="utf-8")

        chat_cdp = FakeCDPClient(
            "chat",
            responses={
                "safety.js:safety": {"captcha_detected": False, "visible_login_modal": False},
                "chat_probe.js:inbox": {
                    "ok": True,
                    "anchor_count": 2,
                    "conversations": [{"name": "RealPeerNickname", "unread": "1"}],
                },
                "fiber_reader.js:conversation": {
                    "ok": True,
                    "found": True,
                    "depth": 1,
                    "data": {"biz_type": 1, "is_muted": False, "unread_count": 1},
                },
                "composer.js:probe": {"ok": True, "found": True, "engine": "slate", "selector": '[data-slate-editor="true"]'},
                "chat_probe.js:snapshot_baseline": {"ok": True, "degraded": False, "total_boxes": 5, "is_column_reverse": True},
            },
        )
        work_cdp = FakeCDPClient(
            "work",
            responses={
                "safety.js:safety": {"captcha_detected": False, "visible_login_modal": False, "unavailable": False},
                "locator.js:measure_header": {"exists": True, "header_bottom": 56.0, "safe_top": 68.0},
                "locator.js:locate": {"ok": True, "found": True},
                "media_probe.js:probe": {
                    "any_playing": False,
                    "autoplay_exists": True,
                    "autoplay_e2e_state": "video-player-no-auto-play",
                    "autoplay_on": False,
                },
                "media_probe.js:detail_bar": {
                    "ok": True,
                    "state_candidates": [{"e2e_state": "video-player-no-digged", "visible": False}],
                    "detail_bar": {
                        "exists": True,
                        "aweme_id_attr": "7000000000000000001",
                        "matched_via": "detail_scoped_svg_viewbox",
                        "matched_item": {"idx": 0, "visible": True},
                    },
                },
                "composer.js:probe": {"ok": False, "found": False, "mounted": False, "needs_lazy_wake_click": True},
            },
            xhr_events=[
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req_hot",
                        "type": "XHR",
                        "response": {"url": "https://www-hj.douyin.com/aweme/v1/web/hot/search/list/", "status": 200},
                    },
                },
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.loadingFinished",
                    "params": {"requestId": "req_hot"},
                },
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req_feed",
                        "type": "XHR",
                        "response": {"url": "https://www.douyin.com/aweme/v1/web/tab/feed/", "status": 200},
                    },
                },
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.loadingFinished",
                    "params": {"requestId": "req_feed"},
                },
                {
                    "_for_prefix": "https://www.douyin.com/video/",
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req_detail",
                        "type": "XHR",
                        "response": {"url": "https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id=7000000000000000002", "status": 200},
                    },
                },
                {
                    "_for_prefix": "https://www.douyin.com/video/",
                    "method": "Network.loadingFinished",
                    "params": {"requestId": "req_detail"},
                },
            ],
            xhr_bodies={
                "req_hot": hot_body,
                "req_feed": feed_body,
                "req_detail": detail_body,
            },
        )

        parked: List[str] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            res = run_canary(
                suite="all",
                dump_sanitized_fixture=tmpdir,
                connect_chat_fn=lambda: chat_cdp,
                connect_work_fn=lambda: work_cdp,
                park_work_fn=lambda cdp, tid: parked.append(tid),
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "healthy")
            self.assertEqual(res["exit_code"], EXIT_OK)
            self.assertEqual(parked, ["target_work"])
            self.assertTrue(chat_cdp.closed)
            self.assertTrue(work_cdp.closed)
            self.assertNotIn("Runtime.enable", chat_cdp.methods_called)
            self.assertNotIn("Runtime.enable", work_cdp.methods_called)
            # Live Deviation 8: work Tab MUST navigate to non-live feed video (0002), NEVER hot group_id (0901) or live (0999)!
            self.assertIn("https://www.douyin.com/video/7000000000000000002", work_cdp.navigated_urls)
            self.assertFalse(any("7000000000000000901" in u for u in work_cdp.navigated_urls))
            self.assertFalse(any("7000000000000000999" in u for u in work_cdp.navigated_urls))

            # Verify dumped fixtures pass PII gate and scrubbed conversation name
            self.assertGreaterEqual(len(res["dumped_fixtures"]), 3)
            for item in res["dumped_fixtures"]:
                p = Path(item["path"])
                self.assertTrue(p.is_file())
                content = p.read_text(encoding="utf-8")
                self.assertEqual(scan_text_for_pii(content, label=p.name), [])
                self.assertNotIn("RealPeerNickname", content)

    def test_pii_sanitization_remaps_real_19_digit_ids_and_blocks_dirty_export(self) -> None:
        raw_id_1 = "741234" + "5678901234567"
        raw_id_2 = "749876" + "5432109876543"
        raw_ip = ".".join(["100", "64", "12", "34"])
        raw_home = "/Users/" + "realperson"
        raw_snapshot = {
            "work_detail": {
                "aweme_id": raw_id_1,
                "nickname": "PrivateNick",
                "sec_uid": "MS4wLjABAAAA_REAL_SECRET",
                "desc": f"host {raw_ip} path {raw_home}/file.txt id {raw_id_1}",
            }
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            dumped = dump_canary_fixtures(raw_snapshot, tmpdir)
            self.assertEqual(len(dumped), 1)
            out_file = Path(dumped[0]["path"])
            text = out_file.read_text(encoding="utf-8")
            self.assertEqual(scan_text_for_pii(text, label=out_file.name), [])
            self.assertNotIn(raw_id_1, text)
            self.assertIn("7000000000000000001", text)
            self.assertNotIn("PrivateNick", text)
            self.assertNotIn(raw_ip, text)
            self.assertNotIn(raw_home, text)

            # Direct dirty export with skip_sanitize=True MUST raise PiiGateError and never touch disk
            blocked_path = Path(tmpdir) / "blocked.json"
            with self.assertRaises(PiiGateError):
                export_sanitized_fixture(
                    {"aweme_id": raw_id_2},
                    blocked_path,
                    skip_sanitize=True,
                )
            self.assertFalse(blocked_path.exists())

    def test_run_canary_discovers_sample_video_from_hot_dom_href_without_tab_feed(self) -> None:
        """When tab/feed XHR is absent, canary falls back to 0x0 /hot DOM a[href*='/video/'] via locator.js."""
        hot_body = (FIXTURES_DIR / "xhr_hot_search_list.json").read_text(encoding="utf-8")
        detail_body = (FIXTURES_DIR / "xhr_aweme_detail.json").read_text(encoding="utf-8")
        seen_locator_args: List[Dict[str, Any]] = []

        def _handle_locate(args: Dict[str, Any]) -> Dict[str, Any]:
            seen_locator_args.append(dict(args or {}))
            if any("/video/" in s for s in (args or {}).get("selectors", [])):
                return {
                    "ok": True,
                    "found": True,
                    "candidates": [
                        {"href": "/video/7000000000000000015", "visible": False},
                    ],
                }
            return {"ok": True, "found": True}

        work_cdp = FakeCDPClient(
            "work",
            responses={
                "safety.js:safety": {"captcha_detected": False, "visible_login_modal": False, "unavailable": False},
                "locator.js:measure_header": {"exists": True, "header_bottom": 56.0, "safe_top": 68.0},
                "locator.js:locate": _handle_locate,
                "media_probe.js:probe": {
                    "any_playing": False,
                    "autoplay_exists": True,
                    "autoplay_e2e_state": "video-player-no-auto-play",
                    "autoplay_on": False,
                },
                "media_probe.js:detail_bar": {
                    "ok": True,
                    "state_candidates": [{"e2e_state": "video-player-no-digged", "visible": False}],
                    "detail_bar": {
                        "exists": True,
                        "aweme_id_attr": "7000000000000000015",
                        "matched_via": "detail_scoped_svg_viewbox",
                        "matched_item": {"idx": 0, "visible": True},
                    },
                },
                "composer.js:probe": {"ok": False, "found": False, "mounted": False, "needs_lazy_wake_click": True},
            },
            xhr_events=[
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req_hot",
                        "type": "XHR",
                        "response": {"url": "https://www-hj.douyin.com/aweme/v1/web/hot/search/list/", "status": 200},
                    },
                },
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.loadingFinished",
                    "params": {"requestId": "req_hot"},
                },
                {
                    "_for_prefix": "https://www.douyin.com/video/",
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req_detail",
                        "type": "XHR",
                        "response": {"url": "https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id=7000000000000000015", "status": 200},
                    },
                },
                {
                    "_for_prefix": "https://www.douyin.com/video/",
                    "method": "Network.loadingFinished",
                    "params": {"requestId": "req_detail"},
                },
            ],
            xhr_bodies={"req_hot": hot_body, "req_detail": detail_body},
        )
        parked: List[str] = []
        res = run_canary(
            suite="work",
            connect_work_fn=lambda: work_cdp,
            park_work_fn=lambda cdp, tid: parked.append(tid),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "healthy")
        self.assertIn("https://www.douyin.com/video/7000000000000000015", work_cdp.navigated_urls)
        self.assertFalse(any("7000000000000000901" in u for u in work_cdp.navigated_urls))
        self.assertTrue(any(a.get("include_hidden") is True for a in seen_locator_args))
        self.assertTrue(work_cdp.brought_to_front)
        self.assertEqual(parked, ["target_work"])

    def test_sanitize_captured_snapshot_deeply_scrubs_chat_messages_and_keys(self) -> None:
        """Live #31 hardening: title, text, desc, sender_dom, avatar_alt, sender_id, conversation_id, tail_msg_key."""
        raw_chat_msgs = {
            "chat_messages": {
                "ok": True,
                "title": "RealFriendDisplayName",
                "baseline_tail_msg_key": "text:私聊敏感正文内容:12",
                "tail_msg_key": "text:私聊敏感正文内容:12",
                "tail_msg": {
                    "text": "这是一条真实私聊正文",
                    "sender_dom": "RealGroupSender",
                    "avatar_alt": "RealAvatarAlt",
                    "sender_id": "9876543210",
                    "conversation_id": "0:1:11111111:22222222",
                    "parsed_content": {
                        "text": "嵌套私聊正文",
                        "content_name": "RealSharedAuthor",
                        "content_title": "真实转发视频标题",
                    },
                },
            }
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            dumped = dump_canary_fixtures(raw_chat_msgs, tmpdir)
            self.assertEqual(len(dumped), 1)
            out_file = Path(dumped[0]["path"])
            text = out_file.read_text(encoding="utf-8")
            data = json.loads(text)
            for forbidden in (
                "RealFriendDisplayName",
                "私聊敏感正文内容",
                "这是一条真实私聊正文",
                "RealGroupSender",
                "RealAvatarAlt",
                "9876543210",
                "0:1:11111111:22222222",
                "嵌套私聊正文",
                "RealSharedAuthor",
                "真实转发视频标题",
            ):
                self.assertNotIn(forbidden, text)
            self.assertEqual(data["title"], "SampleConversation")
            self.assertEqual(data["tail_msg"]["text"], "[sanitized text]")
            self.assertEqual(data["tail_msg"]["sender_dom"], "SamplePeer")
            self.assertEqual(data["baseline_tail_msg_key"], "7000000000000009001")
            self.assertEqual(scan_text_for_pii(text, label=out_file.name), [])

    def test_run_canary_waits_for_delayed_hot_video_and_work_hydration(self) -> None:
        """Delayed Pi 5 hydration: hot video link appears on poll 2; autoplay & comment_list appear on poll 2."""
        hot_body = (FIXTURES_DIR / "xhr_hot_search_list.json").read_text(encoding="utf-8")
        detail_body = (FIXTURES_DIR / "xhr_aweme_detail.json").read_text(encoding="utf-8")
        counters = {"hot_loc": 0, "media_probe": 0, "comment_loc": 0}

        def _handle_locate(args: Dict[str, Any]) -> Dict[str, Any]:
            sels = (args or {}).get("selectors") or []
            if any("/video/" in s for s in sels):
                counters["hot_loc"] += 1
                if counters["hot_loc"] >= 2:
                    return {"ok": True, "found": True, "candidates": [{"href": "/video/7000000000000000022"}]}
                return {"ok": False, "found": False, "candidates": []}
            counters["comment_loc"] += 1
            return {"ok": counters["comment_loc"] >= 2, "found": counters["comment_loc"] >= 2}

        def _handle_media_probe(args: Dict[str, Any]) -> Dict[str, Any]:
            counters["media_probe"] += 1
            return {
                "any_playing": False,
                "autoplay_exists": counters["media_probe"] >= 2,
                "autoplay_e2e_state": "video-player-no-auto-play" if counters["media_probe"] >= 2 else None,
                "autoplay_on": False,
            }

        work_cdp = FakeCDPClient(
            "work",
            responses={
                "safety.js:safety": {"captcha_detected": False, "visible_login_modal": False, "unavailable": False},
                "locator.js:measure_header": {"exists": True, "header_bottom": 56.0, "safe_top": 68.0},
                "locator.js:locate": _handle_locate,
                "media_probe.js:probe": _handle_media_probe,
                "media_probe.js:detail_bar": {
                    "ok": True,
                    "state_candidates": [{"e2e_state": "video-player-no-digged", "visible": False}],
                    "detail_bar": {
                        "exists": True,
                        "aweme_id_attr": "7000000000000000022",
                        "matched_via": "detail_scoped_svg_viewbox",
                        "matched_item": {"idx": 0, "visible": True},
                    },
                },
                "composer.js:probe": {"ok": False, "found": False, "mounted": False, "needs_lazy_wake_click": True},
            },
            xhr_events=[
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req_hot",
                        "type": "XHR",
                        "response": {"url": "https://www-hj.douyin.com/aweme/v1/web/hot/search/list/", "status": 200},
                    },
                },
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.loadingFinished",
                    "params": {"requestId": "req_hot"},
                },
                {
                    "_for_prefix": "https://www.douyin.com/video/",
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req_detail",
                        "type": "XHR",
                        "response": {"url": "https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id=7000000000000000022", "status": 200},
                    },
                },
                {
                    "_for_prefix": "https://www.douyin.com/video/",
                    "method": "Network.loadingFinished",
                    "params": {"requestId": "req_detail"},
                },
            ],
            xhr_bodies={"req_hot": hot_body, "req_detail": detail_body},
        )
        res = run_canary(
            suite="work",
            connect_work_fn=lambda: work_cdp,
            park_work_fn=lambda cdp, tid: None,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "healthy")
        self.assertGreaterEqual(counters["hot_loc"], 2)
        self.assertGreaterEqual(counters["media_probe"], 2)
        self.assertGreaterEqual(counters["comment_loc"], 2)
        self.assertIn("https://www.douyin.com/video/7000000000000000022", work_cdp.navigated_urls)

    def test_live_pi5_sanitized_fixtures_regression_contracts(self) -> None:
        """Verify all 5 live Pi 5 canary fixtures pass PII hygiene and protocol/evidence/canary contracts."""
        live_names = (
            "live_canary_chat_inbox.json",
            "live_canary_chat_messages.json",
            "live_canary_hot_search_list.json",
            "live_canary_work_aweme_detail.json",
            "live_canary_work_detail_bar.json",
        )
        loaded: Dict[str, Any] = {}
        for name in live_names:
            fp = FIXTURES_DIR / name
            self.assertTrue(fp.is_file(), f"Missing live fixture: {name}")
            raw_text = fp.read_text(encoding="utf-8")
            self.assertEqual(scan_text_for_pii(raw_text, label=name), [])
            # Ensure zero signed CDN query tokens or raw sec_uids leaked
            self.assertNotIn("x-expires=", raw_text)
            self.assertNotIn("x-signature=", raw_text)
            loaded[name] = json.loads(raw_text)

        # 1. Live /chat inbox fixture: data-e2e+fiber, streak heat_days=147 strictly separated from unread
        inbox = loaded["live_canary_chat_inbox.json"]
        self.assertTrue(inbox["ok"])
        self.assertFalse(inbox["degraded"])
        self.assertEqual(inbox["anchor_count"], 10)
        self.assertEqual(inbox["conversations"][1]["heat_days"], 147)
        self.assertEqual(inbox["conversations"][1]["unread"], "")
        self.assertTrue(inbox["conversations"][1]["is_group"])

        # 2. Live /chat messages fixture: column-reverse, flight_status=4 delivered, arbitrates text send CONFIRMED
        chat_msgs = loaded["live_canary_chat_messages.json"]
        self.assertTrue(chat_msgs["is_column_reverse"])
        self.assertEqual(chat_msgs["tail_msg"]["flight_status"], 4)
        self.assertTrue(chat_msgs["tail_msg"]["is_delivered"])
        self.assertGreater(chat_msgs["tail_msg"]["content_center_ratio"], 0.5)
        pre_baseline = {
            "baseline_tail_msg_key": "7000000000000000000",
            "baseline_self_count": 3,
            "baseline_error_icon_count": 0,
        }
        send_verdict = arbitrate_chat_send(
            "text",
            pre_baseline,
            chat_msgs,
            composer_cleared=True,
        )
        self.assertTrue(send_verdict["verified"])
        self.assertEqual(send_verdict["ledger_status"], "CONFIRMED")
        self.assertEqual(send_verdict["exit_code"], EXIT_OK)

        # 3. Live /hot fixture: handles pinned item with position=None/group_id=None + ranked items without aweme_id
        hot_parsed = parse_hot_search_list(loaded["live_canary_hot_search_list.json"], limit=10)
        self.assertTrue(hot_parsed["ok"])
        self.assertEqual(len(hot_parsed["items"]), 3)
        self.assertEqual(hot_parsed["items"][0]["hot_group_id"], "")
        self.assertEqual(hot_parsed["items"][1]["hot_group_id"], "7000000000000000007")
        self.assertNotIn("aweme_id", hot_parsed["items"][1])

        # 4. Live /video detail + detail_bar fixtures: 0x0 hidden player-digg + visible detail-video-info Lottie bar
        detail_parsed = parse_aweme_detail(loaded["live_canary_work_aweme_detail.json"])
        self.assertIsNotNone(detail_parsed)
        assert detail_parsed is not None
        self.assertEqual(detail_parsed["aweme_id"], "7000000000000000069")
        self.assertEqual(detail_parsed["kind"], "video")
        self.assertEqual(detail_parsed["duration_ms"], 64667)

        detail_bar_snap = loaded["live_canary_work_detail_bar.json"]
        self.assertFalse(detail_bar_snap["state_candidates"][0]["visible"])
        self.assertEqual(detail_bar_snap["detail_bar"]["matched_via"], "detail_scoped_svg_viewbox")
        self.assertTrue(detail_bar_snap["detail_bar"]["matched_item"]["visible"])

        arb = arbitrate_work_react_state(
            "like",
            anchor=detail_bar_snap["state_candidates"][0],
            detail_xhr=detail_parsed,
            fiber_aweme=detail_bar_snap["detail_bar"]["fiber_aweme"],
        )
        self.assertTrue(arb["reliable"])
        self.assertEqual(arb["state"], "inactive")
        self.assertEqual(arb["winning_tier"], "A")
        self.assertEqual(arb["degraded_warnings"], [])


class TestCanaryDomSkeletonManifest(unittest.TestCase):
    """Issue #7: fail/degraded DOM skeleton capture + manifest.json on the dump path only."""

    def _chat_cdp(self, *, degraded: bool) -> FakeCDPClient:
        raw_id = "741234" + "5678901234567"
        skeleton_html = (
            '<div data-e2e="conversation-item" role="listitem" aria-label="[redacted]">'
            f'<span data-e2e="conversation-name" data-e2e-aweme-id="{raw_id}"></span>'
            '<svg viewBox="0 0 24 24"><path></path></svg></div>'
        )
        return FakeCDPClient(
            "chat",
            responses={
                "safety.js:safety": {"captcha_detected": False, "visible_login_modal": False},
                "chat_probe.js:inbox": (
                    {"ok": True, "anchor_count": 0, "conversations": [{"name": "Peer"}],
                     "degraded_via": "geometry_fallback"}
                    if degraded else
                    {"ok": True, "anchor_count": 2, "conversations": [{"name": "Peer"}]}
                ),
                "fiber_reader.js:conversation": (
                    {"ok": False, "found": False, "reason": "fiber_missing"}
                    if degraded else
                    {"ok": True, "found": True, "depth": 1,
                     "data": {"biz_type": 1, "is_muted": False}}
                ),
                "composer.js:probe": (
                    {"ok": False, "found": False} if degraded
                    else {"ok": True, "found": True, "engine": "slate", "selector": "x"}
                ),
                "chat_probe.js:snapshot_baseline": {
                    "ok": True, "degraded": False, "total_boxes": 3, "is_column_reverse": True,
                },
                "dom_skeleton.js": {
                    "ok": True, "found": True,
                    "matched_selector": '[data-e2e="conversation-item"]',
                    "node_count": 4, "truncated": False, "html": skeleton_html,
                },
            },
        )

    @staticmethod
    def _skeleton_calls(cdp: FakeCDPClient) -> List[Any]:
        return [args for name, args in cdp.js_calls if name == "dom_skeleton.js"]

    def test_all_pass_dump_writes_manifest_without_skeleton_probe(self) -> None:
        chat_cdp = self._chat_cdp(degraded=False)
        with tempfile.TemporaryDirectory() as tmpdir:
            res = run_canary(
                suite="chat", dump_sanitized_fixture=tmpdir,
                connect_chat_fn=lambda: chat_cdp,
            )
            self.assertEqual(res["status"], "healthy")
            # Zero extra cost: skeleton probe never invoked when everything passes.
            self.assertEqual(self._skeleton_calls(chat_cdp), [])
            manifest = json.loads((Path(tmpdir) / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema"], "canary-fixture-manifest/v1")
            self.assertEqual(manifest["suite"], "chat")
            by_id = {c["check_id"]: c for c in manifest["checks"]}
            self.assertTrue(all(c["status"] == "pass" for c in by_id.values()))
            self.assertTrue(all(c["skeleton_file"] is None for c in by_id.values()))
            self.assertEqual(by_id["chat.conversation_item_anchor"]["evidence_tier"], "B")
            self.assertEqual(by_id["chat.conversation_fiber_proto"]["evidence_tier"], "C")
            self.assertFalse(any(Path(tmpdir).glob("*dom_skeleton*")))

    def test_degraded_dump_captures_skeleton_and_manifest(self) -> None:
        raw_id = "741234" + "5678901234567"
        chat_cdp = self._chat_cdp(degraded=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            res = run_canary(
                suite="chat", dump_sanitized_fixture=tmpdir,
                connect_chat_fn=lambda: chat_cdp,
            )
            self.assertEqual(res["status"], "degraded")
            # anchor + fiber share chat_conversation_item -> one capture; composer -> second.
            calls = self._skeleton_calls(chat_cdp)
            self.assertEqual(len(calls), 2)
            self.assertIn('[data-e2e="conversation-item"]', calls[0]["selectors"])

            manifest_text = (Path(tmpdir) / "manifest.json").read_text(encoding="utf-8")
            manifest = json.loads(manifest_text)
            by_id = {c["check_id"]: c for c in manifest["checks"]}
            anchor = by_id["chat.conversation_item_anchor"]
            self.assertEqual(anchor["status"], "degraded")
            self.assertEqual(anchor["evidence_tier"], "D")  # geometry fallback
            self.assertEqual(anchor["degraded_via"], "geometry_fallback")
            # Raw detail is never exported; only the leak-free detail_code.
            self.assertNotIn("detail", anchor)
            self.assertIn("detail_code", anchor)
            self.assertTrue(anchor["skeleton_file"].endswith(".html"))
            # Shared container: fiber check references the same skeleton file.
            self.assertEqual(
                by_id["chat.conversation_fiber_proto"]["skeleton_file"], anchor["skeleton_file"]
            )
            self.assertEqual(by_id["chat.conversation_fiber_proto"]["evidence_tier"], "C")
            self.assertIsNotNone(by_id["chat.msg_input_slate"]["skeleton_file"])
            self.assertIsNone(by_id["chat.msg_item_content_anchor"]["skeleton_file"])
            # Synthetic ID summary present, raw ID nowhere in the export.
            self.assertGreaterEqual(manifest["synthetic_ids"]["count"], 1)
            self.assertNotIn(raw_id, manifest_text)
            for path in Path(tmpdir).iterdir():
                content = path.read_text(encoding="utf-8")
                self.assertEqual(scan_text_for_pii(content, label=path.name), [])
                self.assertNotIn(raw_id, content)
            skeleton_text = (Path(tmpdir) / anchor["skeleton_file"]).read_text(encoding="utf-8")
            self.assertIn("7000000000000000001", skeleton_text)
            self.assertIn('viewBox="0 0 24 24"', skeleton_text)
            # Fixture-ready document: DOCTYPE header + depth indentation, so the
            # export can be saved into tests/fixtures/*.html as-is.
            self.assertTrue(skeleton_text.startswith("<!DOCTYPE html>\n"))
            self.assertIn('\n  <span data-e2e="conversation-name"', skeleton_text)
            self.assertIn('\n  <svg viewBox="0 0 24 24">', skeleton_text)

    def test_degraded_without_dump_flag_never_probes_skeleton(self) -> None:
        chat_cdp = self._chat_cdp(degraded=True)
        res = run_canary(suite="chat", connect_chat_fn=lambda: chat_cdp)
        self.assertEqual(res["status"], "degraded")
        self.assertEqual(self._skeleton_calls(chat_cdp), [])
        self.assertEqual(res["dumped_fixtures"], [])

    def test_pii_finding_aborts_entire_export_before_any_write(self) -> None:
        chat_cdp = self._chat_cdp(degraded=True)
        real_scan = runner_mod.diag_mod.scan_text_for_pii

        def _flag_skeleton(text: str, *, label: str = "<memory>",
                           include_local_blocklist: bool = True) -> List[str]:
            if "dom_skeleton" in label:
                return [f"{label}:1: [local_blocklist] matched local blocklist entry"]
            return real_scan(text, label=label, include_local_blocklist=include_local_blocklist)

        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(runner_mod.diag_mod, "scan_text_for_pii", _flag_skeleton):
                with self.assertRaises(PiiGateError):
                    run_canary(
                        suite="chat", dump_sanitized_fixture=tmpdir,
                        connect_chat_fn=lambda: chat_cdp,
                    )
            # Preflight gate: not even the clean fixtures or manifest touched disk.
            self.assertEqual(list(Path(tmpdir).iterdir()), [])


    def test_manifest_detail_code_never_leaks_free_text(self) -> None:
        from douyin_bot.features.canary.skeleton import build_manifest

        raw_id = "741234" + "5678901234567"
        checks = [
            CanaryCheckResult(
                "chat.conversation_item_anchor", "chat", "required", "fail",
                f"nickname=AliceSecret preview text aweme={raw_id} anchors=0",
            ),
            CanaryCheckResult(
                "chat.safety_clear", "chat", "required", "pass",
                "has_login=True,captcha=False",
            ),
            # Identifier-shaped personal data must not pass as "enum-like".
            CanaryCheckResult(
                "work.action_bar_state_and_target", "work", "required", "fail",
                "nickname=Alice_1,phone=12345678901,account=user_123",
            ),
            CanaryCheckResult(
                "work.xhr_aweme_detail", "work", "required", "pass",
                "state=active,tier=B,via=player_e2e",
            ),
            CanaryCheckResult(
                "work.autoplay_switch_contract", "work", "degraded", "pass",
                "e2e_state=video-player-no-auto-play,autoplay_on=False",
            ),
            CanaryCheckResult(
                "chat.conversation_fiber_proto", "chat", "degraded", "degraded",
                "react_fiber_key_not_found",
            ),
            CanaryCheckResult(
                "work.safety_clear", "work", "required", "skipped",
                "no_sample_aweme_provided_or_discovered",
            ),
            CanaryCheckResult(
                "work.conflict_sample", "work", "required", "fail",
                "reliable=False,reason=tier_a_b_conflict:xhr=inactive,dom=active,has_click_target=True",
            ),
            CanaryCheckResult(
                "chat.msg_item_content_anchor", "chat", "degraded", "degraded",
                "message_list_not_found",
            ),
            CanaryCheckResult(
                "chat.conversation_fiber_null", "chat", "degraded", "pass",
                "depth=None,biz_type=None,is_muted=None",
            ),
            CanaryCheckResult(
                "chat.msg_input_none", "chat", "degraded", "pass",
                "engine=none,selector=None",
            ),
        ]
        manifest = build_manifest(checks, None, {}, [], [])
        text = json.dumps(manifest, ensure_ascii=False)
        self.assertNotIn("AliceSecret", text)
        self.assertNotIn(raw_id, text)
        by_id = {c["check_id"]: c for c in manifest["checks"]}
        self.assertNotIn("detail", by_id["chat.conversation_item_anchor"])
        self.assertIn("anchors=0", by_id["chat.conversation_item_anchor"]["detail_code"])
        self.assertIn("[redacted]", by_id["chat.conversation_item_anchor"]["detail_code"])
        self.assertEqual(
            by_id["chat.safety_clear"]["detail_code"], "has_login=True,captcha=False"
        )
        for leaked in ("Alice_1", "12345678901", "user_123"):
            self.assertNotIn(leaked, text)
        self.assertEqual(
            by_id["work.action_bar_state_and_target"]["detail_code"],
            "nickname=[redacted],phone=[redacted],account=[redacted]",
        )
        # Legitimate whitelisted details survive intact without self-redaction.
        self.assertEqual(
            by_id["work.xhr_aweme_detail"]["detail_code"],
            "state=active,tier=B,via=player_e2e",
        )
        self.assertEqual(
            by_id["work.autoplay_switch_contract"]["detail_code"],
            "e2e_state=video-player-no-auto-play,autoplay_on=False",
        )
        self.assertEqual(
            by_id["chat.conversation_fiber_proto"]["detail_code"],
            "react_fiber_key_not_found",
        )
        self.assertEqual(
            by_id["work.safety_clear"]["detail_code"],
            "no_sample_aweme_provided_or_discovered",
        )
        self.assertEqual(
            by_id["work.conflict_sample"]["detail_code"],
            "reliable=False,reason=tier_a_b_conflict:xhr=inactive,dom=active,has_click_target=True",
        )
        self.assertEqual(
            by_id["chat.msg_item_content_anchor"]["detail_code"],
            "message_list_not_found",
        )
        self.assertEqual(
            by_id["chat.conversation_fiber_null"]["detail_code"],
            "depth=None,biz_type=None,is_muted=None",
        )
        self.assertEqual(
            by_id["chat.msg_input_none"]["detail_code"],
            "engine=none,selector=None",
        )

    def test_fallback_selectors_and_to_user_id_sanitization(self) -> None:
        from douyin_bot.features.canary.runner import sanitize_captured_snapshot
        from douyin_bot.features.canary.skeleton import _FALLBACK_SELECTORS_BY_KEY

        comment_fbs = _FALLBACK_SELECTORS_BY_KEY["comment_list"]
        self.assertNotIn("#comment-input-container", comment_fbs)
        self.assertIn('[data-e2e="video-detail"]', comment_fbs)

        cleaned, _ = sanitize_captured_snapshot(
            {"to_user_id": "12345678901", "sender_id": "98765432109"}
        )
        self.assertEqual(cleaned["to_user_id"], "10000002")
        self.assertEqual(cleaned["sender_id"], "10000002")

    def test_renamed_anchor_exports_fallback_skeleton_with_tier_metadata(self) -> None:
        chat_cdp = self._chat_cdp(degraded=True)
        chat_cdp.responses["dom_skeleton.js"] = {
            "ok": True,
            "found": False,
            "capture_tier": "fallback",
            "matched_selector": "#root",
            "node_count": 3,
            "truncated": False,
            "html": '<div id="root"><section data-e2e="imSessionRow"><div data-e2e="composer"></div></section></div>',
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            res = run_canary(
                suite="chat", dump_sanitized_fixture=tmpdir,
                connect_chat_fn=lambda: chat_cdp,
            )
            self.assertEqual(res["status"], "degraded")
            manifest = json.loads((Path(tmpdir) / "manifest.json").read_text(encoding="utf-8"))
            by_id = {c["check_id"]: c for c in manifest["checks"]}
            anchor = by_id["chat.conversation_item_anchor"]
            self.assertFalse(anchor["container_found"])
            self.assertEqual(anchor["capture_tier"], "fallback")
            self.assertEqual(anchor["matched_selector"], "#root")
            self.assertEqual(anchor["reason"], "landmark_fallback")
            self.assertTrue(anchor["skeleton_file"].endswith(".html"))
            sk_text = (Path(tmpdir) / anchor["skeleton_file"]).read_text(encoding="utf-8")
            self.assertIn('data-e2e="imSessionRow"', sk_text)
            self.assertIn('data-e2e="composer"', sk_text)

    def test_container_not_found_writes_no_skeleton_file_when_document_empty(self) -> None:
        chat_cdp = self._chat_cdp(degraded=True)
        chat_cdp.responses["dom_skeleton.js"] = {
            "ok": False, "found": False, "matched_selector": None,
            "node_count": 0, "truncated": False, "html": "",
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            res = run_canary(
                suite="chat", dump_sanitized_fixture=tmpdir,
                connect_chat_fn=lambda: chat_cdp,
            )
            self.assertEqual(res["status"], "degraded")
            self.assertFalse(any(Path(tmpdir).glob("*dom_skeleton*")))
            manifest = json.loads((Path(tmpdir) / "manifest.json").read_text(encoding="utf-8"))
            by_id = {c["check_id"]: c for c in manifest["checks"]}
            anchor = by_id["chat.conversation_item_anchor"]
            self.assertIsNone(anchor["skeleton_file"])
            self.assertEqual(anchor["reason"], "container_not_found")

    def test_dump_fixtures_mid_write_failure_leaves_no_new_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir)
            (target / "keep.txt").write_text("unrelated", encoding="utf-8")
            (target / "canary_a.json").write_text("old-a", encoding="utf-8")
            real_export = runner_mod.diag_mod.export_sanitized_fixture
            calls = {"n": 0}

            def flaky_export(content, out_path, **kwargs):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("simulated disk failure")
                return real_export(content, out_path, **kwargs)

            with mock.patch.object(
                runner_mod.diag_mod, "export_sanitized_fixture", side_effect=flaky_export
            ):
                with self.assertRaises(OSError):
                    dump_canary_fixtures(
                        {"a": {"x": 1}, "b": {"y": 2}, "c": {"z": 3}}, target
                    )
            # Zero new files, originals intact, no staging leftovers.
            self.assertEqual(
                sorted(p.name for p in target.iterdir()), ["canary_a.json", "keep.txt"]
            )
            self.assertEqual((target / "canary_a.json").read_text(encoding="utf-8"), "old-a")
            self.assertEqual((target / "keep.txt").read_text(encoding="utf-8"), "unrelated")

            # Newly created empty target dir is also cleaned up on failure.
            fresh_dir = target / "new-empty-dir"
            with mock.patch.object(
                runner_mod.diag_mod, "export_sanitized_fixture",
                side_effect=OSError("simulated disk failure"),
            ):
                with self.assertRaises(OSError):
                    dump_canary_fixtures({"a": {"x": 1}}, fresh_dir)
            self.assertFalse(fresh_dir.exists())

    def test_dump_fixtures_mid_publish_failure_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir)
            (target / "keep.txt").write_text("unrelated", encoding="utf-8")
            (target / "canary_a.json").write_text("old-a", encoding="utf-8")
            real_replace = runner_mod.os.replace

            def flaky_replace(src, dst):
                # Fail only when publishing the second staged file into target root.
                if Path(dst).parent == target and Path(src).name == "canary_b.json":
                    raise OSError("simulated publish failure")
                return real_replace(src, dst)

            with mock.patch.object(runner_mod.os, "replace", side_effect=flaky_replace):
                with self.assertRaises(OSError):
                    dump_canary_fixtures({"a": {"x": 1}, "b": {"y": 2}}, target)
            self.assertEqual(
                sorted(p.name for p in target.iterdir()), ["canary_a.json", "keep.txt"]
            )
            self.assertEqual((target / "canary_a.json").read_text(encoding="utf-8"), "old-a")

    def test_dump_fixtures_rollback_failure_preserves_staging_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir)
            (target / "canary_a.json").write_text("old-a", encoding="utf-8")
            real_replace = runner_mod.os.replace

            def flaky_replace(src, dst):
                # Publish of b fails, and restoring a's backup also fails.
                if Path(dst).parent == target and Path(src).name == "canary_b.json":
                    raise OSError("simulated publish failure")
                if Path(src).name == ".backup-canary_a.json":
                    raise OSError("simulated restore failure")
                return real_replace(src, dst)

            with mock.patch.object(runner_mod.os, "replace", side_effect=flaky_replace):
                with self.assertRaises(OSError) as ctx:
                    dump_canary_fixtures({"a": {"x": 1}, "b": {"y": 2}}, target)
            # Staging (the only backup of old-a) is preserved, not deleted,
            # and its path is attached to the exception for manual recovery.
            staging_dirs = list(target.glob(".canary-staging-*"))
            self.assertEqual(len(staging_dirs), 1)
            backup = staging_dirs[0] / ".backup-canary_a.json"
            self.assertEqual(backup.read_text(encoding="utf-8"), "old-a")
            self.assertEqual(
                getattr(ctx.exception, "rollback_backup_dir", None),
                str(staging_dirs[0]),
            )
            notes = getattr(ctx.exception, "__notes__", [])
            self.assertTrue(any(str(staging_dirs[0]) in n for n in notes))

    def test_dump_fixtures_publish_overwrites_same_name_keeps_unrelated(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir)
            (target / "keep.txt").write_text("unrelated", encoding="utf-8")
            (target / "canary_a.json").write_text("old-a", encoding="utf-8")
            dumped = dump_canary_fixtures({"a": {"x": 1}, "b": {"y": 2}}, target)
            self.assertEqual(
                sorted(p.name for p in target.iterdir()),
                ["canary_a.json", "canary_b.json", "keep.txt"],
            )
            self.assertIn('"x": 1', (target / "canary_a.json").read_text(encoding="utf-8"))
            self.assertEqual((target / "keep.txt").read_text(encoding="utf-8"), "unrelated")
            self.assertEqual(
                sorted(d["path"] for d in dumped),
                [str(target / "canary_a.json"), str(target / "canary_b.json")],
            )

    def test_sanitize_fixture_text_replaces_sec_uid_and_format_skeleton(self) -> None:
        from douyin_bot.features.canary.skeleton import format_skeleton_html
        from douyin_bot.runtime.diag import sanitize_fixture_text

        clean, _ = sanitize_fixture_text(
            '<a data-e2e-sec-uid="MS4wLjABAAAAsecretsecuidvalue">'
            "profile MS4wLjABxyz-123_abc end</a>"
            '<b data-e2e-sec-uid="MS4wLjABAAAA_SYNTHETIC_SEC_UID"></b>'
        )
        self.assertNotIn("secretsecuidvalue", clean)
        self.assertNotIn("MS4wLjABxyz", clean)
        # Both real sec_uids replaced; already-synthetic value is idempotent.
        self.assertEqual(clean.count("MS4wLjABAAAA_SYNTHETIC_SEC_UID"), 3)

        formatted = format_skeleton_html(
            '<div data-e2e="msg-input"><span></span>'
            '<svg viewBox="0 0 24 24"></svg></div>'
        )
        self.assertEqual(
            formatted,
            "<!DOCTYPE html>\n"
            '<div data-e2e="msg-input">\n'
            "  <span></span>\n"
            '  <svg viewBox="0 0 24 24"></svg>\n'
            "</div>\n",
        )
        # Idempotent: formatting a formatted skeleton changes nothing.
        self.assertEqual(format_skeleton_html(formatted), formatted)

    def test_node_vm_executes_dom_skeleton_sanitization(self) -> None:
        from douyin_bot.runtime.diag import sanitize_fixture_text

        node = shutil.which("node")
        if node is None:
            cands = [Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node")]
            nvm_dir = Path.home() / ".nvm" / "versions" / "node"
            if nvm_dir.is_dir():
                cands.extend(sorted(nvm_dir.glob("*/bin/node"), reverse=True))
            for cand in cands:
                if cand.is_file():
                    node = str(cand)
                    break
        if node is None:
            self.skipTest("node binary not available on host")
        js_path = str(REPO_ROOT / "douyin_bot" / "js" / "dom_skeleton.js")
        raw_id = "741234" + "5678901234567"
        harness = """
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(__JS_PATH__, 'utf8');
function el(tag, attrs, children) {
  return {
    tagName: tag.toUpperCase(),
    attributes: Object.entries(attrs || {}).map(([name, value]) => ({ name, value })),
    children: children || [],
    textContent: 'SECRET_BUSINESS_TEXT',
    querySelector(sel) { return (this._q || {})[sel] || null; }
  };
}
const svg = el('svg', { viewBox: '0 0 24 24' }, [
  el('defs', {}, [el('clipPath', {}, [el('rect', {})])]),
  el('g', {}, [el('path', { d: 'M1 2' }), el('circle', {})]),
  el('symbol', {}, [el('path', { d: 'M3 4' })]),
  el('use', { href: '#icon' })
]);
const editor = el('div', {
  id: 'merge-all-comment-container',
  'data-e2e': 'msg-input', contenteditable: 'true',
  'data-slate-editor': 'true', 'data-lexical-editor': 'false',
  'data-state': 'play'
});
const newStyleHooks = el('div', {
  id: 'user-dom-id-99',
  'data-e2e': 'composer',
}, [
  el('span', { 'data-e2e': 'msgInput' }),
  el('span', { 'data-e2e': 'im_session_row' }),
  el('span', { 'data-e2e': 'v2_row' }),
  el('span', { 'data-e2e': 'phone-13800138000' }),
  el('span', { 'data-e2e': 'u1234567890123' }),
  el('svg', { viewBox: '0, .3, 15, 14.9' }),
  el('svg', { viewBox: '-1 -1 16 16' }),
  el('svg', { viewBox: '0 0 24' }),
  el('script', {}),
  el('style', {}),
  el('noscript', {})
]);
const badEditor = el('div', {
  contenteditable: 'AliceSecret', 'data-slate-editor': 'yes-secret',
  'data-state': 'Alice Secret', 'data-e2e': 'Alice',
  'aria-current': 'Alice', 'aria-live': 'shouting'
});
const secUidLabel = el('span', {
  'aria-label': 'chat MS4wLjABAAAAsecretsecuidvalue end',
  'aria-current': 'page', 'data-state': 'Alice'
});
const item = el('div', {
  'data-e2e': 'conversation-item', role: 'listitem',
  'aria-label': 'AliceSecret preview', 'aria-controls': 'dom-id-123',
  'aria-checked': 'true', 'aria-expanded': 'false'
}, [
  el('span', { 'data-e2e': 'conversation-name', 'data-e2e-aweme-id': '__RAW_ID__',
               'data-e2e-sec-uid': 'MS4wLjABAAAAsecretsecuidvalue',
               'data-e2e-vid': 'vidsecret123',
               'data-e2e-nickname': 'Alice', 'data-e2e-user': 'user_123',
               'data-e2e-state': 'video-player-is-digged' }),
  el('span', { role: 'AliceSecretRole' }),
  editor,
  newStyleHooks,
  badEditor,
  secUidLabel,
  svg
]);
const wrong = el('div', { 'data-e2e': 'wrong-region' });
const scope = el('section', { 'data-e2e': 'chat-scope' }, [item]);
scope._q = { '[data-e2e="conversation-item"]': item };
let deepRootChild = el('div', { 'data-e2e': 'deep-chat-anchor' });
for (let i = 0; i < 18; i++) deepRootChild = el('div', {}, [deepRootChild]);
const rootLandmark = el('div', { id: 'root' }, [
  el('div', { 'data-e2e': 'new-anchor-name' }),
  el('div', {}, [el('div', {})]),
  el('script', {}),
  deepRootChild
]);
let deep = el('div', { 'data-e2e': 'leaf' });
for (let i = 0; i < 10; i++) deep = el('div', {}, [deep]);
const wide = el('div', {}, Array.from({ length: 400 }, () => el('span', {})));
const documentMock = {
  body: el('body', {}, [rootLandmark]),
  querySelector(sel) {
    if (sel === '[data-e2e="chat-scope"]') return scope;
    if (sel === '[data-e2e="conversation-item"]') return wrong;
    if (sel === '#nope') return wrong; // outside scope trap!
    if (sel === '#root') return rootLandmark;
    if (sel === '#deep') return deep;
    if (sel === '#wide') return wide;
    return null;
  }
};
const fn = vm.runInNewContext(src, { document: documentMock });
const emptyFn = vm.runInNewContext(src, { document: { body: null, querySelector() { return null; } } });
const out = {
  scoped: fn({ selectors: ['[data-e2e="conversation-item"]'],
               scope_selectors: ['[data-e2e="chat-scope"]'],
               max_depth: 99, max_nodes: 9999 }),
  deep: fn({ selectors: ['#deep'], max_depth: 99, max_nodes: 9999 }),
  wide: fn({ selectors: ['#wide'], max_depth: 99, max_nodes: 9999 }),
  scopeFallback: fn({ selectors: ['#nope'], scope_selectors: ['[data-e2e="chat-scope"]'] }),
  landmarkFallback: fn({ selectors: ['#missing-anchor'], fallback_selectors: ['#root'] }),
  emptyDoc: emptyFn({ selectors: ['#missing-anchor'], fallback_selectors: ['#root'] })
};
console.log(JSON.stringify(out));
""".replace("__JS_PATH__", json.dumps(js_path)).replace("__RAW_ID__", raw_id)
        proc = subprocess.run(
            [node, "-e", harness], capture_output=True, text=True, timeout=15, check=False
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout.strip())
        html = out["scoped"]["html"]
        self.assertTrue(out["scoped"]["found"])
        self.assertEqual(out["scoped"]["capture_tier"], "target")
        # Scope wins over the same-named anchor elsewhere on the page.
        self.assertIn('data-e2e="conversation-item"', html)
        self.assertNotIn("wrong-region", html)
        # Business text and free-text / dynamic id attributes never survive.
        self.assertNotIn("SECRET_BUSINESS_TEXT", html)
        self.assertNotIn("AliceSecret", html)
        self.assertNotIn("dom-id-123", html)
        self.assertNotIn("user-dom-id-99", html)
        self.assertIn('id="merge-all-comment-container"', html)
        self.assertNotIn("secretsecuidvalue", html)
        self.assertIn('aria-label="[redacted]"', html)
        # sec_uid-shaped values become the synthetic sec_uid (surrounding free
        # text dropped), in both data-e2e-* and aria-* attributes.
        self.assertIn(
            'data-e2e-sec-uid="MS4wLjABAAAA_SYNTHETIC_SEC_UID"', html
        )
        self.assertIn('aria-label="MS4wLjABAAAA_SYNTHETIC_SEC_UID"', html)
        # 19-digit aweme IDs on data-e2e-aweme-id survive JS for deterministic Python
        # synthetic-ID mapping, while non-19-digit IDs redact immediately.
        self.assertIn(f'data-e2e-aweme-id="{raw_id}"', html)
        sanitized_html, _ = sanitize_fixture_text(html)
        self.assertNotIn(raw_id, sanitized_html)
        self.assertIn('data-e2e-aweme-id="7000000000000000001"', sanitized_html)
        self.assertEqual(scan_text_for_pii(sanitized_html, label="dom_skeleton.html"), [])
        # Single-word, camelCase, and snake_case data-e2e tokens survive redesigns;
        # capitalized proper-noun nicknames and unknown data-e2e-* attrs still redact.
        self.assertIn('data-e2e="composer"', html)
        self.assertIn('data-e2e="msgInput"', html)
        self.assertIn('data-e2e="im_session_row"', html)
        self.assertIn('data-e2e="v2_row"', html)
        self.assertNotIn("13800138000", html)
        self.assertNotIn("u1234567890123", html)
        self.assertIn('viewBox="0, .3, 15, 14.9"', html)
        self.assertIn('viewBox="-1 -1 16 16"', html)
        self.assertIn('viewBox="[redacted]"', html)
        for omitted in ("<script", "<style", "<noscript"):
            self.assertNotIn(omitted, html)
        self.assertNotIn("Alice", html)
        self.assertNotIn("user_123", html)
        self.assertNotIn("vidsecret123", html)
        self.assertIn('data-e2e-nickname="[redacted]"', html)
        self.assertIn('data-e2e-user="[redacted]"', html)
        self.assertIn('data-e2e-vid="[redacted]"', html)
        # Role must be a standard ARIA role; free-text roles are redacted.
        self.assertIn('role="listitem"', html)
        self.assertIn('role="[redacted]"', html)
        # Enum aria state, whitelisted data-e2e/data-e2e-state and viewBox survive.
        self.assertIn('aria-checked="true"', html)
        self.assertIn('aria-expanded="false"', html)
        self.assertIn('data-e2e="conversation-name"', html)
        self.assertIn('data-e2e-state="video-player-is-digged"', html)
        self.assertIn('viewBox="0 0 24 24"', html)
        # Editor structure attributes survive with enum values; non-enum /
        # free-text values are redacted.
        self.assertIn('contenteditable="true"', html)
        self.assertIn('data-slate-editor="true"', html)
        self.assertIn('data-lexical-editor="false"', html)
        self.assertIn('data-state="play"', html)
        self.assertIn('contenteditable="[redacted]"', html)
        self.assertIn('data-slate-editor="[redacted]"', html)
        self.assertIn('data-state="[redacted]"', html)
        self.assertNotIn("yes-secret", html)
        self.assertNotIn("Alice Secret", html)
        # Exact-enum aria values: shape-valid free text redacts, real enum keeps.
        self.assertIn('aria-current="[redacted]"', html)
        self.assertIn('aria-current="page"', html)
        self.assertIn('aria-live="[redacted]"', html)
        self.assertIn('data-e2e="[redacted]"', html)
        # SVG subtree pruned: <svg viewBox> alone, no graphics descendants, and
        # pruning does not count as truncation.
        for graphic in ("<path", "<g>", "<defs", "<clippath", "<use", "<symbol",
                        "<circle", "<rect"):
            self.assertNotIn(graphic, html)
        self.assertIn('<svg viewBox="0 0 24 24"></svg>', html)
        self.assertEqual(out["scoped"]["node_count"], 16)
        self.assertFalse(out["scoped"]["truncated"])
        # Hard caps hold even when the caller asks for more.
        self.assertLessEqual(out["deep"]["html"].count("<div"), 7)
        self.assertEqual(out["wide"]["node_count"], 300)
        self.assertTrue(out["wide"]["truncated"])
        # Scope fallback: missing child inside matched scope captures the scope container
        # (and NEVER escapes scope to capture an outside '#nope' match).
        self.assertFalse(out["scopeFallback"]["found"])
        self.assertEqual(out["scopeFallback"]["capture_tier"], "scope")
        self.assertEqual(out["scopeFallback"]["matched_selector"], '[data-e2e="chat-scope"]')
        self.assertIn('data-e2e="chat-scope"', out["scopeFallback"]["html"])
        self.assertNotIn("wrong-region", out["scopeFallback"]["html"])
        # Landmark fallback: renamed primary anchor captures #root with both shallow
        # and depth-18 semantic anchors visible, while omitting <script> and empty noise.
        self.assertFalse(out["landmarkFallback"]["found"])
        self.assertEqual(out["landmarkFallback"]["capture_tier"], "fallback")
        self.assertEqual(out["landmarkFallback"]["matched_selector"], "#root")
        fb_html = out["landmarkFallback"]["html"]
        self.assertIn('id="root"', fb_html)
        self.assertIn('data-e2e="new-anchor-name"', fb_html)
        self.assertIn('data-e2e="deep-chat-anchor"', fb_html)
        self.assertNotIn("<script", fb_html)
        self.assertEqual(fb_html.count("<div></div>"), 0)
        self.assertFalse(out["landmarkFallback"]["truncated"])
        # Empty document with no body returns found=false, html="".
        self.assertFalse(out["emptyDoc"]["found"])
        self.assertEqual(out["emptyDoc"]["html"], "")


if __name__ == "__main__":
    unittest.main()
