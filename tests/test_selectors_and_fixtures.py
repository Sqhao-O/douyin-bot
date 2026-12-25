#!/usr/bin/env python3
"""
tests/test_selectors_and_fixtures.py — Phase 2 contract, JS syntax/execution, and fixture regression tests.

Covers:
  - All `douyin_bot/js/*.js` wrapper invariants, zero `Runtime.enable`/`window.__`/obfuscated hashes,
    balanced brackets, and real `node --check` + Node `vm` execution against live-aligned DOM/Fiber mocks.
  - All 8 live Pi 5 deviations from Step 1 (Slate/editor-kit replacing Draft.js, 4 native /chat data-e2e
    anchors, 3-level Object.create Fiber prototype getters & Bug 8 isFromMe, red fail exclamation icon,
    standalone /video/ 0x0 player-e2e + detail-video-info Lottie bar, xg-switch false-positive aria-checked,
    dual-domain header height, and www-hj.douyin.com /hot + non-live feed sample extraction).
  - Declarative `selectors.py`, `endpoints.py`, `errors.py`, `evidence.py` (tiered arbitration & 3-modality
    anti-optimistic chat send verification), and PII-clean `tests/fixtures/`.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from douyin_bot.adapters.douyin import (
    ENDPOINTS,
    SELECTORS,
    EvidenceSignal,
    arbitrate_binary_state,
    arbitrate_chat_send,
    arbitrate_comment_like_state,
    arbitrate_work_react_state,
    classify_toast,
    classify_work_type,
    compute_popover_upward_safe_top,
    extract_feed_sample_aweme_ids,
    match_endpoint,
    translate_douyin_error,
)
from douyin_bot.adapters.douyin.endpoints import (
    parse_aweme_detail,
    parse_comment_list,
    parse_hot_search_list,
    parse_im_send_response,
    parse_share_work_content,
)
from douyin_bot.js import (
    JS_DIR,
    JS_MODULES,
    call_js_asset,
    list_js_files,
    load_js_source,
    validate_js_wrapper,
)
from douyin_bot.runtime.diag import scan_text_for_pii
from douyin_bot.runtime.io_contract import (
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_OK,
    EXIT_UNKNOWN_AUDIT,
)

FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"
FORBIDDEN_JS_TOKENS = (
    "Runtime.enable",
    "window.__",
    ".zO7imT_G",
    ".dGX2pCQi",
    "zO7imT_G",
    "dGX2pCQi",
)


def _find_node_binary() -> Optional[str]:
    found = shutil.which("node")
    if found:
        return found
    candidates = [
        Path("/opt/homebrew/bin/node"),
        Path("/usr/local/bin/node"),
    ]
    nvm_dir = Path.home() / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        candidates.extend(sorted(nvm_dir.glob("*/bin/node"), reverse=True))
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


NODE_BIN = _find_node_binary()


def _check_brackets_balanced(js_source: str) -> bool:
    """Lightweight JS delimiter balance checker handling strings, comments, and regex literals."""
    stack = []
    pairs = {")": "(", "]": "[", "}": "{"}
    prev_sig = ""
    i = 0
    n = len(js_source)
    while i < n:
        ch = js_source[i]
        nxt = js_source[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            i = js_source.find("\n", i)
            if i < 0:
                break
            i += 1
            continue
        if ch == "/" and nxt == "*":
            end = js_source.find("*/", i + 2)
            if end < 0:
                return False
            i = end + 2
            continue
        if ch == "/" and prev_sig in ("", "(", "[", "{", ",", ";", "=", ":", "!", "&", "|", "?", "+", "-", "*", "%", "\n"):
            # Skip JS regex literal `/.../` (respecting character classes `[...]`)
            i += 1
            in_class = False
            while i < n:
                rc = js_source[i]
                if rc == "\\":
                    i += 2
                    continue
                if rc == "[":
                    in_class = True
                elif rc == "]":
                    in_class = False
                elif rc == "/" and not in_class:
                    i += 1
                    while i < n and js_source[i].isalpha():
                        i += 1
                    break
                i += 1
            prev_sig = "/"
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            while i < n:
                if js_source[i] == "\\":
                    i += 2
                    continue
                if js_source[i] == quote:
                    i += 1
                    break
                i += 1
            prev_sig = quote
            continue
        if ch in "([{":
            stack.append(ch)
            prev_sig = ch
        elif ch in ")]}":
            if not stack or stack[-1] != pairs[ch]:
                return False
            stack.pop()
            prev_sig = ch
        elif not ch.isspace():
            prev_sig = ch
        i += 1
    return len(stack) == 0


def _run_node_eval(script: str) -> Any:
    assert NODE_BIN is not None
    proc = subprocess.run(
        [NODE_BIN, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    return json.loads(proc.stdout.strip())


class TestJsAssetsContract(unittest.TestCase):
    def test_all_expected_js_modules_exist_and_pass_wrapper_invariants(self) -> None:
        files = {p.name for p in list_js_files()}
        for name in JS_MODULES:
            self.assertIn(name, files)
            raw = (JS_DIR / name).read_text(encoding="utf-8")
            err = validate_js_wrapper(raw)
            self.assertIsNone(err, f"{name} failed wrapper check: {err}")
            self.assertTrue(_check_brackets_balanced(raw), f"{name} has unbalanced brackets")
            for forbidden in FORBIDDEN_JS_TOKENS:
                self.assertNotIn(forbidden, raw, f"{name} contains forbidden token {forbidden!r}")
            loaded = load_js_source(name)
            self.assertEqual(loaded, raw.strip())

    def test_node_check_syntax_for_all_js_files(self) -> None:
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        for js_path in list_js_files():
            proc = subprocess.run(
                [NODE_BIN, "--check", str(js_path)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"node --check failed for {js_path.name}: {proc.stderr}")

    def test_node_vm_executes_fiber_reader_prototype_chain_and_bug8(self) -> None:
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        js_path = str(JS_DIR / "fiber_reader.js")
        harness = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(js_path)}, 'utf8');

// Live Deviation 3: 3-level Object.create prototype chain with getters
const convProto = {{
  get unreadCount() {{ return 4; }},
  get isMuted() {{ return true; }},
  get type() {{ return 2; }},
  get updatedAt() {{ return new Date(1735000000000); }}
}};
const convInstance = Object.create(convProto);
convInstance.id = '7000000000000000088';
convInstance.shortId = '7000000000000000088';
convInstance.bizType = 2;
convInstance.coreInfo = {{ name: 'SampleGroup' }};
const convWrapper = Object.create(convInstance);
convWrapper.sortOrder = 99;

// Live Bug 8: isMyMessage is own property TRUE on peer message, while prototype getter isFromMe is FALSE!
const msgProto = {{
  get clientId() {{ return 'uuid-client-1'; }},
  get isFromMe() {{ return false; }},
  get conversationType() {{ return 2; }},
  get isRecalled() {{ return false; }}
}};
const msgInstance = Object.create(msgProto);
msgInstance.serverId = '7000000000000000501';
msgInstance.type = 7;
msgInstance.sender = '10000002';
msgInstance.flightStatus = 4;
msgInstance.serverStatus = 0;
msgInstance.createdAt = new Date(1735000123000);
msgInstance.content = JSON.stringify({{ text: 'hello from peer' }});
const msgWrapper = Object.create(msgInstance);
msgWrapper.isMyMessage = true; // Trap that MUST be ignored!

// Live camelCase commentInfo Fiber
const commentEl = {{
  nodeType: 1,
  __reactFiber$abc: {{
    memoizedProps: {{}},
    return: {{
      memoizedProps: {{
        isDigged: false,
        otherDiggCount: 12,
        commentInfo: {{ cid: '7000000000000000101', userDigged: 0, diggCount: 12, userBuried: false, replyTotal: 1, user: {{ nickname: 'SampleCommenter' }} }}
      }},
      return: null
    }}
  }}
}};

const convEl = {{
  nodeType: 1,
  __reactFiber$xyz: {{
    memoizedProps: {{ conversation: convWrapper }},
    return: null
  }}
}};
const msgEl = {{
  nodeType: 1,
  __reactFiber$xyz: {{
    memoizedProps: {{ message: msgWrapper }},
    return: null
  }}
}};
const noFiberEl = {{ nodeType: 1 }};

const sandbox = {{
  document: {{
    querySelectorAll(sel) {{
      if (sel === '[data-e2e="conversation-item"]') return [convEl];
      if (sel === '[data-e2e="msg-item-content"]') return [msgEl];
      if (sel === '[data-e2e="comment-item"]') return [commentEl];
      if (sel === '#no-fiber') return [noFiberEl];
      return [];
    }}
  }}
}};
const fn = vm.runInNewContext(src, sandbox);
const out = {{
  conv: fn({{ selector: '[data-e2e="conversation-item"]', kind: 'conversation' }}),
  msg: fn({{ selector: '[data-e2e="msg-item-content"]', kind: 'message' }}),
  comment: fn({{ selector: '[data-e2e="comment-item"]', kind: 'commentInfo' }}),
  missing: fn({{ selector: '#no-fiber', kind: 'message' }})
}};
console.log(JSON.stringify(out));
"""
        res = _run_node_eval(harness)
        self.assertTrue(res["conv"]["ok"])
        self.assertEqual(res["conv"]["data"]["id"], "7000000000000000088")
        self.assertEqual(res["conv"]["data"]["unread_count"], 4)
        self.assertTrue(res["conv"]["data"]["is_muted"])
        self.assertTrue(res["conv"]["data"]["is_group"])
        self.assertEqual(res["conv"]["data"]["updated_at"], 1735000000000)

        self.assertTrue(res["msg"]["ok"])
        self.assertEqual(res["msg"]["data"]["server_id"], "7000000000000000501")
        self.assertEqual(res["msg"]["data"]["client_id"], "uuid-client-1")
        # Bug 8 verification: MUST be False despite isMyMessage=True!
        self.assertIs(res["msg"]["data"]["is_from_me"], False)
        self.assertTrue(res["msg"]["data"]["is_delivered"])
        self.assertEqual(res["msg"]["data"]["created_at"], 1735000123000)

        self.assertTrue(res["comment"]["ok"])
        self.assertEqual(res["comment"]["data"]["cid"], "7000000000000000101")
        self.assertIs(res["comment"]["data"]["is_digged"], False)
        self.assertEqual(res["comment"]["data"]["digg_count"], 12)

        self.assertFalse(res["missing"]["ok"])
        self.assertEqual(res["missing"]["reason"], "react_fiber_key_not_found")

    def test_node_vm_executes_page_probe_verify_comment_by_insert_ids(self) -> None:
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        js_path = str(JS_DIR / "page_probe.js")
        harness = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(js_path)}, 'utf8');

const sentRequests = [];
class MockXHR {{
  constructor() {{
    this.status = 0;
    this.responseText = '';
    this.withCredentials = false;
    this.timeout = 0;
    this.onload = null;
    this.onerror = null;
    this.ontimeout = null;
    this._url = '';
  }}
  open(method, url, asyncFlag) {{
    this._method = method;
    this._url = url;
    this._async = asyncFlag;
  }}
  send(_body) {{
    sentRequests.push({{ method: this._method, url: this._url, withCredentials: this.withCredentials, timeout: this.timeout }});
    if (this._url.includes('insert_ids=7000000000000000799')) {{
      if (this.ontimeout) this.ontimeout();
      return;
    }}
    this.status = 200;
    this.responseText = JSON.stringify({{
      status_code: 0,
      total: 4831,
      comments: [
        {{
          cid: '7000000000000000777',
          aweme_id: '7000000000000000001',
          text: '万评热帖秒级置顶核验',
          create_time: 1735000999,
          digg_count: 1,
          reply_comment_total: 0,
          ip_label: '上海',
          user: {{ nickname: 'SampleSelf', sec_uid: 'MS4wLjAB_self', uid: '10088' }},
          reply_comment: []
        }},
        {{
          cid: '7000000000000000101',
          aweme_id: '7000000000000000001',
          text: '前排高赞热评',
          user: {{ nickname: 'TopUser' }}
        }}
      ]
    }});
    if (this.onload) this.onload();
  }}
}}

const sandbox = {{
  XMLHttpRequest: MockXHR,
  URLSearchParams: URLSearchParams,
  document: {{ activeElement: null, querySelectorAll: () => [], querySelector: () => null }}
}};
const fn = vm.runInNewContext(src, sandbox);
(async () => {{
  const bad = await fn({{ action: 'verify_comment_by_insert_ids', aweme_id: 'bad', cid: '123' }});
  const hit = await fn({{
    action: 'verify_comment_by_insert_ids',
    aweme_id: '7000000000000000001',
    cid: '7000000000000000777',
    template_query: 'device_platform=webapp&aid=6383&version_code=170400&aweme_id=7000000000000000999&cursor=20&count=20&a_bogus=OLD_SIG'
  }});
  const miss = await fn({{
    action: 'verify_comment_by_insert_ids',
    aweme_id: '7000000000000000001',
    cid: '7000000000000000788'
  }});
  const toRes = await fn({{
    action: 'verify_comment_by_insert_ids',
    aweme_id: '7000000000000000001',
    cid: '7000000000000000799'
  }});
  console.log(JSON.stringify({{ bad, hit, miss, toRes, sentRequests }}));
}})();
"""
        res = _run_node_eval(harness)
        self.assertFalse(res["bad"]["ok"])
        self.assertEqual(res["bad"]["error"], "invalid_aweme_id_or_cid")
        self.assertEqual(len(res["sentRequests"]), 3)

        req0 = res["sentRequests"][0]
        self.assertEqual(req0["method"], "GET")
        self.assertTrue(req0["withCredentials"])
        self.assertNotIn("a_bogus=", req0["url"])
        self.assertIn("version_code=170400", req0["url"])
        self.assertIn("aweme_id=7000000000000000001", req0["url"])
        self.assertIn("cursor=0", req0["url"])
        self.assertIn("insert_ids=7000000000000000777", req0["url"])

        self.assertTrue(res["hit"]["ok"])
        self.assertTrue(res["hit"]["matched"])
        self.assertEqual(res["hit"]["matched_index"], 0)
        self.assertEqual(res["hit"]["total"], 4831)
        self.assertEqual(res["hit"]["pinned_comment"]["cid"], "7000000000000000777")
        self.assertEqual(res["hit"]["pinned_comment"]["user"]["nickname"], "SampleSelf")

        self.assertTrue(res["miss"]["ok"])
        self.assertFalse(res["miss"]["matched"])
        self.assertIsNone(res["miss"]["pinned_comment"])

        self.assertFalse(res["toRes"]["ok"])
        self.assertEqual(res["toRes"]["error"], "xhr_timeout")

    def test_node_vm_executes_media_probe_autoplay_deviation6_and_detail_bar_deviation5(self) -> None:
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        js_path = str(JS_DIR / "media_probe.js")
        harness = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(js_path)}, 'utf8');

let switchClicks = 0;
function makeEl(cfg) {{
  const attrs = cfg.attrs || {{}};
  const clsList = new Set((cfg.className || '').split(/\\s+/).filter(Boolean));
  const el = {{
    tagName: (cfg.tag || 'DIV').toUpperCase(),
    className: cfg.className || '',
    classList: {{ contains: (c) => clsList.has(c) }},
    innerText: cfg.text || '',
    textContent: cfg.text || '',
    children: cfg.children || [],
    parentElement: null,
    style: cfg.style || {{ display: 'flex', visibility: 'visible', opacity: '1' }},
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    getBoundingClientRect: () => cfg.rect || {{ x: 0, y: 0, width: 0, height: 0, top: 0, bottom: 0, left: 0, right: 0 }},
    querySelector: (s) => (cfg.qs && cfg.qs[s]) || null,
    querySelectorAll: (s) => (cfg.qsa && cfg.qsa[s]) || [],
    closest: (s) => (cfg.closest && cfg.closest[s]) || null,
    click: () => {{ if (cfg.onClick) cfg.onClick(); }}
  }};
  for (const ch of el.children) ch.parentElement = el;
  return el;
}}

// Live Deviation 6: autoplay OFF with static aria-checked="true"!
const xgSwitchOff = makeEl({{
  tag: 'button',
  className: 'xg-switch',
  attrs: {{ 'aria-checked': 'true' }},
  onClick: () => {{ switchClicks++; }}
}});
const autoElOff = makeEl({{
  attrs: {{ 'data-e2e': 'video-player-auto-play', 'data-e2e-state': 'video-player-no-auto-play' }},
  qs: {{ 'button.xg-switch': xgSwitchOff }}
}});

// Live Deviation 5: 0x0 hidden video-player-digg + visible detail-video-info with 31-path Lottie SVG
const hiddenDigg = makeEl({{
  attrs: {{ 'data-e2e': 'video-player-digg', 'data-e2e-state': 'video-player-no-digged' }},
  rect: {{ x: 0, y: 0, width: 0, height: 0, top: 0, bottom: 0, left: 0, right: 0 }},
  text: '128'
}});
const lottieLikeSvg = makeEl({{
  tag: 'svg',
  attrs: {{ viewBox: '0 0 90 94' }},
  rect: {{ x: 200, y: 600, width: 32, height: 32, top: 600, bottom: 632, left: 200, right: 232 }}
}});
const shareItem = makeEl({{
  attrs: {{ 'data-e2e': 'video-share-icon-container' }},
  rect: {{ x: 400, y: 600, width: 36, height: 36, top: 600, bottom: 636, left: 400, right: 436 }},
  text: '9'
}});
const likeItem = makeEl({{
  rect: {{ x: 200, y: 600, width: 48, height: 36, top: 600, bottom: 636, left: 200, right: 248 }},
  text: '128',
  qs: {{ svg: lottieLikeSvg }}
}});
const barEl = makeEl({{ children: [likeItem, makeEl({{ rect: {{ x: 260, y: 600, width: 40, height: 36 }} }}), makeEl({{ rect: {{ x: 320, y: 600, width: 40, height: 36 }} }}), shareItem] }});
const detailInfo = makeEl({{
  attrs: {{ 'data-e2e': 'detail-video-info', 'data-e2e-aweme-id': '7000000000000000001' }},
  qs: {{ '[data-e2e="video-share-icon-container"]': shareItem }}
}});

const sandbox = {{
  window: {{ getComputedStyle: (el) => el.style || {{}} }},
  document: {{
    querySelector(s) {{
      if (s === '[data-e2e="video-player-auto-play"]') return autoElOff;
      if (s === '[data-e2e="detail-video-info"]') return detailInfo;
      return null;
    }},
    querySelectorAll(s) {{
      if (s === '[data-e2e="video-player-digg"]') return [hiddenDigg];
      if (s === 'video, audio') return [{{ tagName: 'VIDEO', paused: true, muted: true, duration: 18.5, currentTime: 0 }}];
      return [];
    }}
  }}
}};
const fn = vm.runInNewContext(src, sandbox);
const probeOff = fn({{ action: 'probe' }});
const disableOff = fn({{ action: 'disable_autoplay' }});
const detailBar = fn({{ action: 'detail_bar', action_type: 'like' }});
console.log(JSON.stringify({{ probeOff, disableOff, switchClicks, detailBar }}));
"""
        res = _run_node_eval(harness)
        # Live Deviation 6: MUST NOT click or report autoplay_on when only aria-checked="true" is present!
        self.assertFalse(res["probeOff"]["autoplay_on"])
        self.assertEqual(res["probeOff"]["autoplay_e2e_state"], "video-player-no-auto-play")
        self.assertFalse(res["disableOff"]["clicked"])
        self.assertEqual(res["switchClicks"], 0)
        # Live Deviation 5: 0x0 video-player-digg is state anchor, detail-video-info Lottie item is visible target
        self.assertEqual(res["detailBar"]["state_candidates"][0]["e2e_state"], "video-player-no-digged")
        self.assertFalse(res["detailBar"]["state_candidates"][0]["visible"])
        self.assertEqual(res["detailBar"]["detail_bar"]["aweme_id_attr"], "7000000000000000001")
        self.assertEqual(res["detailBar"]["detail_bar"]["matched_via"], "detail_scoped_svg_viewbox")
        self.assertEqual(res["detailBar"]["detail_bar"]["matched_item"]["idx"], 0)

    def test_node_vm_executes_composer_slate_and_lazy_trigger_and_locator_header(self) -> None:
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        comp_path = str(JS_DIR / "composer.js")
        loc_path = str(JS_DIR / "locator.js")
        harness = f"""
const fs = require('fs');
const vm = require('vm');
const compSrc = fs.readFileSync({json.dumps(comp_path)}, 'utf8');
const locSrc = fs.readFileSync({json.dumps(loc_path)}, 'utf8');

const slateEl = {{
  tagName: 'DIV',
  className: 'zone-container editor-kit-container messageEditorinputArea',
  isContentEditable: true,
  innerText: '\\u200b',
  style: {{ display: 'block', visibility: 'visible', opacity: '1' }},
  getAttribute: (k) => ({{ 'data-slate-editor': 'true', contenteditable: 'true' }}[k] || null),
  getBoundingClientRect: () => ({{ x: 320, y: 650, width: 900, height: 48, top: 650, bottom: 698, left: 320, right: 1220 }}),
  focus() {{ sandbox.document.activeElement = slateEl; }},
  contains: (n) => n === slateEl,
  closest: () => null,
  querySelector: () => null
}};
const headerEl = {{
  tagName: 'HEADER',
  style: {{ display: 'flex', visibility: 'visible', opacity: '1' }},
  getBoundingClientRect: () => ({{ x: 160, y: 0, width: 1120, height: 56, top: 0, bottom: 56, left: 160, right: 1280 }})
}};
const hiddenHotLink = {{
  tagName: 'A',
  innerText: '',
  textContent: '',
  style: {{ display: 'inline', visibility: 'visible', opacity: '1' }},
  getAttribute: (k) => ({{ 'data-e2e': 'alink-item', href: '/video/7000000000000000015' }}[k] || null),
  getBoundingClientRect: () => ({{ x: 0, y: 0, width: 0, height: 0, top: 0, bottom: 0, left: 0, right: 0 }})
}};

const sandbox = {{
  window: {{ innerWidth: 1280, innerHeight: 720, location: {{ pathname: '/video/7000000000000000001', search: '' }}, getComputedStyle: (el) => el.style || {{}} }},
  document: {{
    activeElement: null,
    querySelector(s) {{
      if (s === '#douyin-header') return headerEl;
      if (s === '[data-e2e="msg-input"]') return {{
        style: {{ display: 'block', visibility: 'visible', opacity: '1' }},
        getBoundingClientRect: () => ({{ x: 304, y: 644, width: 976, height: 76, top: 644, bottom: 720, left: 304, right: 1280 }}),
        querySelectorAll: (sel) => sel === '[data-slate-editor="true"][contenteditable="true"]' ? [slateEl] : []
      }};
      return null;
    }},
    querySelectorAll(s) {{
      if (s === 'a[data-e2e="alink-item"][href*="/video/"]') return [hiddenHotLink];
      return [];
    }}
  }}
}};

const compFn = vm.runInNewContext(compSrc, sandbox);
const locFn = vm.runInNewContext(locSrc, sandbox);
const compRes = compFn({{ action: 'focus', mode: 'chat' }});
const hdrRes = locFn({{ action: 'measure_header' }});
const linkRes = locFn({{
  action: 'locate',
  selectors: ['a[data-e2e="alink-item"][href*="/video/"]'],
  include_hidden: true,
  return_all: true
}});
console.log(JSON.stringify({{ compRes, hdrRes, linkRes }}));
"""
        res = _run_node_eval(harness)
        self.assertTrue(res["compRes"]["ok"])
        self.assertEqual(res["compRes"]["engine"], "slate")
        self.assertTrue(res["compRes"]["focused"])
        self.assertTrue(res["compRes"]["composer_cleared"])  # stripped \u200b
        self.assertTrue(res["hdrRes"]["exists"])
        self.assertEqual(res["hdrRes"]["header_bottom"], 56.0)
        self.assertEqual(res["hdrRes"]["safe_top"], 68.0)
        self.assertTrue(res["linkRes"]["found"])
        self.assertEqual(res["linkRes"]["candidates"][0]["href"], "/video/7000000000000000015")

    def test_node_vm_executes_safety_and_chat_probe_streak_vs_unread_and_red_exclamation(self) -> None:
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        safety_path = str(JS_DIR / "safety.js")
        chat_path = str(JS_DIR / "chat_probe.js")
        harness = f"""
const fs = require('fs');
const vm = require('vm');
const safetySrc = fs.readFileSync({json.dumps(safety_path)}, 'utf8');
const chatSrc = fs.readFileSync({json.dumps(chat_path)}, 'utf8');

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
    getBoundingClientRect: () => cfg.rect || {{ x: 0, y: 0, width: 100, height: 40, top: 0, bottom: 40, left: 0, right: 100 }},
    querySelector: (s) => (cfg.qs && cfg.qs[s]) || null,
    querySelectorAll: (s) => (cfg.qsa && cfg.qsa[s]) || [],
    closest: (s) => (cfg.closest && cfg.closest[s]) || null,
    contains: (n) => n === el
  }};
  if (cfg.fiber) el.__reactFiber$mock = cfg.fiber;
  return el;
}}

// Conversation item with BOTH streak (42) and real unread (3), plus 3-level prototype Fiber
const convProto = {{ get unreadCount() {{ return 3; }}, get isMuted() {{ return false; }}, get type() {{ return 1; }} }};
const convInst = Object.create(convProto);
convInst.id = '0:1:100:200';
convInst.bizType = 1;
convInst.coreInfo = {{ name: 'SamplePeer' }};
const streakEl = mk({{ text: '42', rect: {{ left: 100, top: 80, width: 20, height: 16, right: 120, bottom: 96 }} }});
const badgeEl = mk({{ text: '3', rect: {{ left: 260, top: 80, width: 18, height: 18, right: 278, bottom: 98 }} }});
const convItem = mk({{
  text: 'SamplePeer\\n42\\n14:20\\n最新消息\\n3',
  rect: {{ left: 0, top: 64, width: 300, height: 64, right: 300, bottom: 128 }},
  qs: {{ '[class*="Streak"][class*="Text"], [class*="streakContainer"], [class*="Streak"]': streakEl }},
  qsa: {{ '.semi-badge-count, [class*="unreadCount"] .semi-badge-count, [class*="unreadCount"], [class*="UnreadCount"]': [badgeEl] }},
  fiber: {{ memoizedProps: {{ conversation: Object.create(convInst) }}, return: null }}
}});

// Column-reverse message list with 1 failed self message (red exclamation) + 1 peer message (geometry fallback)
const retryIcon = mk({{
  className: 'ContentSideSendStatusretry',
  attrs: {{ 'aria-label': '发送失败，点击重发' }},
  rect: {{ left: 820, top: 520, width: 18, height: 18, right: 838, bottom: 538 }}
}});
const selfAvatar = mk({{ tag: 'IMG', rect: {{ left: 1200, top: 510, width: 36, height: 36, right: 1236, bottom: 546 }} }});
const selfContent = mk({{
  text: '发送受限测试',
  attrs: {{ 'data-e2e': 'msg-item-content' }},
  rect: {{ left: 950, top: 510, width: 220, height: 36, right: 1170, bottom: 546 }}
}});
const selfBox = mk({{
  qs: {{ 'img[class*="avatar"], img[class*="Avatar"], .semi-avatar img, img, [role="img"]': selfAvatar }},
  qsa: {{ ".ContentSideSendStatusretry, .ContentSideSendStatustoRetry, .ContentSideSendStatusicon, [class*='SendStatus'][class*='retry'], [class*='SendStatus'][class*='fail'], [aria-label*='重发'], [title*='重发']": [retryIcon] }}
}});
selfContent.parentElement = selfBox;

const peerAvatar = mk({{ tag: 'IMG', attrs: {{ alt: 'GroupMemberA' }}, rect: {{ left: 320, top: 440, width: 36, height: 36, right: 356, bottom: 476 }} }});
const peerRef = mk({{ text: '引用原文: 周末去哪', attrs: {{ 'data-e2e': 'msg-item-reference' }}, rect: {{ left: 370, top: 440, width: 140, height: 18, right: 510, bottom: 458 }} }});
const peerSenderEl = mk({{ className: 'MessageBoxMessageTitleavatarName', text: 'GroupMemberA', rect: {{ left: 370, top: 420, width: 90, height: 16, right: 460, bottom: 436 }} }});
const peerTimeEl = mk({{ className: 'MessageBoxTimetimeLayout', text: '14:15', rect: {{ left: 720, top: 400, width: 40, height: 16, right: 760, bottom: 416 }} }});
const peerContent = mk({{
  text: '引用原文: 周末去哪\\n去美术馆看展',
  attrs: {{ 'data-e2e': 'msg-item-content' }},
  rect: {{ left: 370, top: 440, width: 160, height: 48, right: 530, bottom: 488 }},
  fiber: {{
    memoizedProps: {{
      members: [{{ userId: '10000099', nickname: 'GroupMemberA' }}],
      isGroup: true,
      message: Object.assign(Object.create({{ get isFromMe() {{ return false; }} }}), {{ serverId: '7000000000000000509', sender: '10000099', type: 7 }})
    }},
    return: null
  }}
}});
const peerBox = mk({{
  qs: {{
    'img[class*="avatar"], img[class*="Avatar"], .semi-avatar img, img, [role="img"]': peerAvatar,
    '[data-e2e="msg-item-reference"]': peerRef,
    '[class*="avatarName"], [class*="AvatarName"], [data-e2e="msg-sender-name"]': peerSenderEl,
    '[class*="timeLayout"], [class*="TimeLayout"], time': peerTimeEl
  }}
}});
peerContent.parentElement = peerBox;

const msgList = mk({{
  style: {{ display: 'flex', flexDirection: 'column-reverse', overflowY: 'auto', visibility: 'visible', opacity: '1' }},
  rect: {{ left: 304, top: 60, width: 976, height: 584, right: 1280, bottom: 644 }},
  qsa: {{ '[data-e2e="msg-item-content"]': [selfContent, peerContent] }}
}});
selfBox.parentElement = msgList;
peerBox.parentElement = msgList;

const toastEl = mk({{
  className: 'semi-toast',
  attrs: {{ role: 'alert' }},
  text: '对方未关注你，回复前最多发送1条消息',
  rect: {{ left: 500, top: 40, width: 260, height: 32, right: 760, bottom: 72 }}
}});
const secsdkEl = mk({{
  attrs: {{ id: 'secsdk-captcha-drag-wrapper' }},
  rect: {{ left: 400, top: 200, width: 320, height: 240, right: 720, bottom: 440 }}
}});

const sandbox = {{
  window: {{ innerWidth: 1280, innerHeight: 720, location: {{ href: 'https://www.douyin.com/chat', pathname: '/chat' }}, getComputedStyle: (el) => el.style || {{}} }},
  document: {{
    title: 'SamplePeer',
    body: {{ innerText: '' }},
    querySelector: () => null,
    querySelectorAll(s) {{
      if (s === '[data-e2e="conversation-item"]') return [convItem];
      if (s === '[data-e2e="msg-item-content"]') return [selfContent, peerContent];
      if (s.includes('semi-toast')) return [toastEl];
      if (s.includes('secsdk')) return [secsdkEl];
      if (s.includes('ContentSideSendStatusretry')) return [retryIcon];
      return [];
    }}
  }}
}};

const safetyFn = vm.runInNewContext(safetySrc, sandbox);
const chatFn = vm.runInNewContext(chatSrc, sandbox);
console.log(JSON.stringify({{
  safety: safetyFn({{ action: 'all' }}),
  inbox: chatFn({{ action: 'inbox', limit: 5 }}),
  baseline: chatFn({{ action: 'snapshot_baseline' }}),
  messages: chatFn({{ action: 'messages', limit: 10 }})
}}));
"""
        res = _run_node_eval(harness)
        self.assertTrue(res["safety"]["captcha_detected"])
        self.assertEqual(res["safety"]["visible_captcha_boxes"], 1)
        self.assertIn("对方未关注你", res["safety"]["toast_text"])
        self.assertEqual(res["safety"]["error_icon_count"], 1)

        # Inbox strictly separates unread="3" from streak heat_days=42!
        conv0 = res["inbox"]["conversations"][0]
        self.assertEqual(conv0["name"], "SamplePeer")
        self.assertEqual(conv0["unread"], "3")
        self.assertEqual(conv0["heat_days"], 42)
        self.assertIs(conv0["is_group"], False)

        # Message baseline detects column-reverse, zero-class geometry self=True, and red exclamation!
        self.assertTrue(res["baseline"]["is_column_reverse"])
        self.assertEqual(res["baseline"]["baseline_self_count"], 1)
        self.assertEqual(res["baseline"]["baseline_error_icon_count"], 1)
        self.assertTrue(res["baseline"]["tail_msg"]["is_from_me"])
        self.assertTrue(res["baseline"]["tail_msg"]["has_failed_icon"])

        # Messages mode extracts group sender_dom/avatar_alt/time_dom/member_map/rect/center
        # and strips nested [data-e2e="msg-item-reference"] from message body text!
        msgs = res["messages"]
        self.assertTrue(msgs["is_group"])
        self.assertEqual(msgs["member_map"].get("10000099"), "GroupMemberA")
        peer_msg = msgs["items"][1]
        self.assertEqual(peer_msg["sender_dom"], "GroupMemberA")
        self.assertEqual(peer_msg["avatar_alt"], "GroupMemberA")
        self.assertEqual(peer_msg["time_dom"], "14:15")
        self.assertEqual(peer_msg["quoted"], "引用原文: 周末去哪")
        self.assertEqual(peer_msg["text"], "去美术馆看展")
        self.assertEqual(peer_msg["center"], {"x": 450.0, "y": 464.0})
        self.assertEqual(peer_msg["rect"]["width"], 160.0)

    def test_node_vm_executes_fiber_reader_batch_share_login_notice_and_feed_actions(self) -> None:
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        js_path = str(JS_DIR / "fiber_reader.js")
        harness = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(js_path)}, 'utf8');

function mkEl(cfg) {{
  const attrs = cfg.attrs || {{}};
  const el = {{
    nodeType: 1,
    tagName: (cfg.tag || 'DIV').toUpperCase(),
    innerText: cfg.text || '',
    textContent: cfg.text || '',
    children: cfg.children || [],
    firstElementChild: (cfg.children && cfg.children[0]) || null,
    parentElement: null,
    style: cfg.style || {{ display: 'block', visibility: 'visible', opacity: '1' }},
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    getBoundingClientRect: () => cfg.rect || {{ x: 10, y: 10, width: 320, height: 80, top: 10, bottom: 90, left: 10, right: 330 }},
    querySelector: (s) => (cfg.qs && cfg.qs[s]) || null,
    querySelectorAll: (s) => (cfg.qsa && cfg.qsa[s]) || [],
    closest: (s) => (cfg.closest && cfg.closest[s]) || null,
    cloneNode: () => ({{
      innerText: cfg.cloneText !== undefined ? cfg.cloneText : (cfg.text || ''),
      querySelectorAll: () => []
    }}),
    scrollIntoView: () => {{}}
  }};
  if (cfg.fiber) el.__reactFiber$t = cfg.fiber;
  if (cfg.container) el.__reactContainer$t = cfg.container;
  for (const ch of el.children) ch.parentElement = el;
  return el;
}}

// 1. shareTarget batch items (group + 1:1 user + missing)
const shareRow1 = mkEl({{
  fiber: {{ memoizedProps: {{ isGroup: true, conversationShortId: '7000000000000000088' }}, return: null }}
}});
const shareRow2 = mkEl({{
  fiber: {{ memoizedProps: {{ friend: {{ uid: '10000012', isGroup: false, conversationId: '0:1:10:12' }} }}, return: null }}
}});
const shareRow3 = mkEl({{}});
const shareScope = mkEl({{ qsa: {{ '.share-btn': [shareRow1, shareRow2, shareRow3] }} }});

// 2. loginAccount BFS on #root (__reactContainer$ FiberRootNode -> current -> child -> sibling)
const loginFiberNode = {{
  memoizedProps: {{ userInfo: {{ isLogin: true, info: {{ uid: '10000077', secUid: 'MS4wLjAB_test_77' }} }} }},
  child: null,
  sibling: null
}};
const rootEl = mkEl({{
  container: {{
    current: {{
      memoizedProps: {{}},
      child: {{ memoizedProps: {{}}, child: null, sibling: loginFiberNode }},
      sibling: null
    }}
  }}
}});

// 3. noticeCard scan + prepare_notice_click
const noticeCardEl = mkEl({{
  text: 'SampleUser 评论了你',
  rect: {{ x: 10, y: 60, width: 320, height: 72, top: 60, bottom: 132, left: 10, right: 330 }},
  fiber: {{
    memoizedProps: {{
      notice: {{
        nid_str: '7000000000000000301',
        comment: {{
          aweme: {{ aweme_id: '7000000000000000001' }},
          comment: {{ cid: '7000000000000000101' }},
          from_user: {{ nickname: 'SampleUser' }}
        }}
      }}
    }},
    return: null
  }}
}});
const noticeBox = mkEl({{
  text: 'SampleUser 评论了你',
  rect: {{ x: 0, y: 0, width: 380, height: 420, top: 0, bottom: 420, left: 0, right: 380 }},
  qsa: {{ 'div, li': [noticeCardEl] }}
}});
const curFilterEl = mkEl({{ rect: {{ x: 10, y: 10, width: 80, height: 24, top: 10, bottom: 34, left: 10, right: 90 }} }});
curFilterEl.parentElement = noticeBox;

// 4. comment-list + comment-item for read_dom_comments & find_comment_index_by_cid
const svgP = mkEl({{
  tag: 'P',
  qs: {{ 'svg[viewBox="0 0 20 20"]': mkEl({{ tag: 'SVG' }}) }},
  fiber: {{
    memoizedProps: {{
      isDigged: true,
      commentInfo: {{
        cid: '7000000000000000201',
        text: '测试纤维评论',
        diggCount: 9,
        replyTotal: 2,
        user: {{ nickname: 'CommentUserA', sec_uid: 'sec_a', uid: '1001' }}
      }}
    }},
    return: null
  }}
}});
const commentItemEl = mkEl({{
  attrs: {{ 'data-e2e': 'comment-item' }},
  text: 'CommentUserA\\n测试纤维评论',
  rect: {{ x: 10, y: 100, width: 300, height: 60, top: 100, bottom: 160, left: 10, right: 310 }},
  qsa: {{ p: [svgP], '[data-e2e="comment-item"]': [], 'a[href*="/user/"]': [] }},
  fiber: svgP.__reactFiber$t
}});
svgP.closest = (s) => (s === '[data-e2e="comment-item"]' ? commentItemEl : null);
const commentListEl = mkEl({{
  attrs: {{ 'data-e2e': 'comment-list' }},
  text: 'CommentUserA\\n测试纤维评论',
  rect: {{ x: 800, y: 100, width: 420, height: 500, top: 100, bottom: 600, left: 800, right: 1220 }},
  qsa: {{ '[data-e2e="comment-item"]': [commentItemEl] }}
}});
commentItemEl.parentElement = commentListEl;

// 5. active feed video with awemeItem Fiber (duration_ms, follow_status)
const feedActiveEl = mkEl({{
  attrs: {{ 'data-e2e': 'feed-active-video', 'data-e2e-vid': '7000000000000000055' }},
  rect: {{ x: 0, y: 0, width: 900, height: 700, top: 0, bottom: 700, left: 0, right: 900 }},
  fiber: {{
    memoizedProps: {{
      item: {{
        awemeId: '7000000000000000055',
        awemeType: 0,
        desc: '推荐流测试视频',
        duration: 15400,
        userDigged: 0,
        stats: {{ diggCount: 42, commentCount: 7, collectCount: 3, shareCount: 1 }},
        authorInfo: {{ nickname: 'FeedAuthor', secUid: 'sec_feed_1', followStatus: 1, followerStatus: 0 }}
      }}
    }},
    return: null
  }}
}});

const sandbox = {{
  window: {{ innerWidth: 1280, innerHeight: 720, getComputedStyle: (el) => el.style || {{}} }},
  location: {{ href: 'https://www.douyin.com/?recommend=1' }},
  document: {{
    body: rootEl,
    querySelector(sel) {{
      if (sel === '#root') return rootEl;
      if (sel === '#share-scope') return shareScope;
      if (sel === '[data-e2e="cur-filter"]') return curFilterEl;
      if (sel === '[data-e2e="feed-active-video"]') return feedActiveEl;
      return null;
    }},
    querySelectorAll(sel) {{
      if (sel === '.share-btn') return [shareRow1, shareRow2, shareRow3];
      if (sel === '[data-e2e="comment-list"]') return [commentListEl];
      if (sel === '[data-e2e="feed-active-video"]') return [feedActiveEl];
      return [];
    }}
  }}
}};

const fn = vm.runInNewContext(src, sandbox);
console.log(JSON.stringify({{
  shareBatch: fn({{ selector: '.share-btn', scope_selector: '#share-scope', kind: 'shareTarget', all: true }}),
  shareSingle: fn({{ selector: '.share-btn', index: 0, kind: 'shareTarget' }}),
  loginAcc: fn({{ kind: 'loginAccount' }}),
  noticeScan: fn({{ action: 'scan_notice_cards' }}),
  noticeClick: fn({{ action: 'prepare_notice_click', nid: '7000000000000000301' }}),
  domRead: fn({{ action: 'read_dom_comments', mode: 'read', limit: 10 }}),
  domCollect: fn({{ action: 'read_dom_comments', mode: 'collect', include_nested: true }}),
  findCid: fn({{ action: 'find_comment_index_by_cid', want_cid: '7000000000000000201' }}),
  feedItem: fn({{ action: 'read_active_feed_item' }})
}}));
"""
        res = _run_node_eval(harness)
        # Batch shareTarget contract
        self.assertTrue(res["shareBatch"]["ok"])
        self.assertTrue(res["shareBatch"]["found"])
        self.assertEqual(res["shareBatch"]["kind"], "shareTarget")
        self.assertEqual(len(res["shareBatch"]["items"]), 3)
        self.assertTrue(res["shareBatch"]["items"][0]["found"])
        self.assertIs(res["shareBatch"]["items"][0]["data"]["is_group"], True)
        self.assertEqual(res["shareBatch"]["items"][0]["data"]["conversation_id"], "7000000000000000088")
        self.assertIs(res["shareBatch"]["items"][1]["data"]["is_group"], False)
        self.assertEqual(res["shareBatch"]["items"][1]["data"]["uid"], "10000012")
        self.assertFalse(res["shareBatch"]["items"][2]["found"])
        # Single-element backward compatibility
        self.assertTrue(res["shareSingle"]["ok"])
        self.assertEqual(res["shareSingle"]["data"]["conversation_id"], "7000000000000000088")
        # loginAccount BFS contract
        self.assertTrue(res["loginAcc"]["ok"])
        self.assertTrue(res["loginAcc"]["found"])
        self.assertEqual(res["loginAcc"]["kind"], "loginAccount")
        self.assertEqual(res["loginAcc"]["data"], {"account_id": "10000077", "source": "react_fiber:root"})
        # noticeCard scan & click
        self.assertTrue(res["noticeScan"]["found_panel"])
        self.assertEqual(res["noticeScan"]["cards"][0]["nid"], "7000000000000000301")
        self.assertEqual(res["noticeScan"]["cards"][0]["cids"], ["7000000000000000101"])
        self.assertIsNotNone(res["noticeClick"])
        self.assertIn("x", res["noticeClick"])
        # read_dom_comments (read + collect) & find_comment_index_by_cid
        self.assertTrue(res["domRead"]["found_visible_list"])
        self.assertEqual(res["domRead"]["items"][0]["cid"], "7000000000000000201")
        self.assertEqual(res["domRead"]["items"][0]["digg_count"], 9)
        self.assertTrue(res["domCollect"]["found_list"])
        self.assertIs(res["domCollect"]["items"][0]["is_digged"], True)
        self.assertTrue(res["findCid"]["found"])
        self.assertEqual(res["findCid"]["index"], 0)
        # read_active_feed_item
        self.assertTrue(res["feedItem"]["found"])
        self.assertEqual(res["feedItem"]["fiber"]["aweme_id"], "7000000000000000055")
        self.assertEqual(res["feedItem"]["fiber"]["duration_ms"], 15400)
        self.assertEqual(res["feedItem"]["fiber"]["follow_status"], 1)

    def test_node_vm_executes_locator_header_72_fallback_and_unified_actions(self) -> None:
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        loc_path = str(JS_DIR / "locator.js")
        comp_path = str(JS_DIR / "composer.js")
        media_path = str(JS_DIR / "media_probe.js")
        page_path = str(JS_DIR / "page_probe.js")
        harness = f"""
const fs = require('fs');
const vm = require('vm');
const locSrc = fs.readFileSync({json.dumps(loc_path)}, 'utf8');
const compSrc = fs.readFileSync({json.dumps(comp_path)}, 'utf8');
const mediaSrc = fs.readFileSync({json.dumps(media_path)}, 'utf8');
const pageSrc = fs.readFileSync({json.dumps(page_path)}, 'utf8');

function mkEl(cfg) {{
  const attrs = cfg.attrs || {{}};
  const clsSet = new Set((cfg.className || '').split(/\\s+/).filter(Boolean));
  let scrolledEvents = 0;
  const el = {{
    tagName: (cfg.tag || 'DIV').toUpperCase(),
    className: cfg.className || '',
    classList: {{ contains: (c) => clsSet.has(c) }},
    innerText: cfg.text || '',
    textContent: cfg.text || '',
    value: cfg.value || '',
    children: cfg.children || [],
    parentElement: null,
    scrollTop: cfg.scrollTop || 0,
    scrollHeight: cfg.scrollHeight || 0,
    clientHeight: cfg.clientHeight || 0,
    style: cfg.style || {{ display: 'block', visibility: 'visible', opacity: '1', overflowY: cfg.overflowY || 'visible' }},
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    hasAttribute: (k) => (k in attrs),
    setAttribute: (k, v) => {{ attrs[k] = String(v); }},
    getBoundingClientRect: () => cfg.rect || {{ x: 10, y: 10, width: 200, height: 40, top: 10, bottom: 50, left: 10, right: 210 }},
    querySelector: (s) => (cfg.qs && cfg.qs[s]) || null,
    querySelectorAll: (s) => (cfg.qsa && cfg.qsa[s]) || [],
    closest: (s) => (cfg.closest && cfg.closest[s]) || null,
    matches: (s) => Boolean(cfg.matches && cfg.matches.includes(s)),
    contains: (n) => n === el || (cfg.contains && cfg.contains.includes(n)),
    focus() {{ if (cfg.onFocus) cfg.onFocus(); }},
    blur() {{ if (cfg.onBlur) cfg.onBlur(); }},
    click() {{ if (cfg.onClick) cfg.onClick(); }},
    scrollIntoView() {{}},
    dispatchEvent() {{ scrolledEvents++; return true; }},
    get _scrollEvents() {{ return scrolledEvents; }}
  }};
  for (const ch of el.children) ch.parentElement = el;
  return el;
}}

// 1. Header fallback checks (work -> 72.0, /chat -> 60.0, explicit -> 84.0)
const makeLoc = (pathname) => vm.runInNewContext(locSrc, {{
  window: {{ innerWidth: 1280, innerHeight: 720, location: {{ pathname, search: '', href: 'https://www.douyin.com' + pathname }}, getComputedStyle: (e) => e.style || {{}} }},
  document: {{ querySelector: () => null, querySelectorAll: () => [] }},
  Event: function(t) {{ this.type = t; }}
}});
const hdrWorkFallback = makeLoc('/video/7000000000000000001')({{ action: 'measure_header' }});
const hdrChatFallback = makeLoc('/chat')({{ action: 'measure_header' }});
const hdrExplicitFallback = makeLoc('/chat')({{ action: 'measure_header', fallback_header_top: 84.0 }});

// 2. Locator scrolltop_fallback + locate_expand_reply_btn + hotboard_dom_links
const expandSpan = mkEl({{ tag: 'SPAN', text: '展开3条回复', rect: {{ x: 120, y: 300, width: 88, height: 22, top: 300, bottom: 322, left: 120, right: 208 }} }});
const expandBtn = mkEl({{
  tag: 'BUTTON',
  text: '展开3条回复',
  matches: ['button.comment-reply-expand-btn'],
  qs: {{ span: expandSpan }},
  rect: {{ x: 100, y: 300, width: 400, height: 28, top: 300, bottom: 328, left: 100, right: 500 }}
}});
const topComment = mkEl({{
  attrs: {{ 'data-e2e': 'comment-item' }},
  text: 'UserA 评论正文',
  qsa: {{ 'button.comment-reply-expand-btn': [expandBtn], 'button, span, div': [expandBtn] }}
}});
const scrollList = mkEl({{
  attrs: {{ 'data-e2e': 'comment-list' }},
  overflowY: 'auto',
  scrollTop: 0,
  scrollHeight: 1600,
  clientHeight: 500,
  rect: {{ x: 800, y: 80, width: 420, height: 500, top: 80, bottom: 580, left: 800, right: 1220 }},
  qsa: {{ '[data-e2e="comment-item"]': [topComment] }}
}});
topComment.parentElement = scrollList;
const hotLink = mkEl({{ tag: 'A', attrs: {{ href: '/hot/50001/topic' }}, text: '热点话题1' }});
const hotContainer = mkEl({{ qsa: {{ 'li a[href*="/hot/"]': [hotLink] }} }});

const locFnRich = vm.runInNewContext(locSrc, {{
  window: {{ innerWidth: 1280, innerHeight: 720, location: {{ pathname: '/video/7000000000000000001', search: '' }}, getComputedStyle: (e) => e.style || {{}} }},
  document: {{
    querySelector(s) {{
      if (s === '[data-e2e="feed-right-list-container"]') return hotContainer;
      return null;
    }},
    querySelectorAll(s) {{
      if (s === '[data-e2e="comment-list"]') return [scrollList];
      return [];
    }}
  }},
  Event: function(t) {{ this.type = t; }}
}});
const scrollFb = locFnRich({{ action: 'scrolltop_fallback', delta_y: 400 }});
const expandLoc = locFnRich({{ action: 'locate_expand_reply_btn', matched_idx: 0 }});
const hotLinks = locFnRich({{ action: 'hotboard_dom_links' }});

// 3. Composer read_comment_signals & probe_reply_composer
let blurred = false;
const slateEd = mkEl({{
  className: 'editor-kit-container',
  attrs: {{ 'data-slate-editor': 'true', contenteditable: 'true' }},
  text: '草稿内容',
  rect: {{ x: 900, y: 640, width: 280, height: 32, top: 640, bottom: 672, left: 900, right: 1180 }},
  onBlur: () => {{ blurred = true; }}
}});
const commentBox = mkEl({{
  className: 'comment-input-inner-container comment-input-container-focus',
  text: '回复 @测试用户',
  rect: {{ x: 900, y: 636, width: 300, height: 44, top: 636, bottom: 680, left: 900, right: 1200 }},
  qs: {{ '[data-slate-editor="true"][contenteditable="true"]': slateEd }}
}});
const compSandbox = {{
  window: {{ innerWidth: 1280, innerHeight: 720, location: {{ pathname: '/video/7000000000000000001', search: '?modal_id=7000000000000000001' }}, getComputedStyle: (e) => e.style || {{}} }},
  document: {{
    activeElement: slateEd,
    querySelector: () => null,
    querySelectorAll: (s) => (s === '.comment-input-inner-container' ? [commentBox] : [])
  }}
}};
const compFn = vm.runInNewContext(compSrc, compSandbox);
const compSig = compFn({{ action: 'read_comment_signals', idx: 0 }});
const replyProbe = compFn({{ action: 'probe_reply_composer', allow_note_main: true, min_w: 120, min_h: 24, max_h: 200 }});

// 4. media_probe comment_list_ready & video_hydrate & page_probe page_type_dom + blur_active
const bgmVideo = mkEl({{ tag: 'VIDEO', rect: {{ x: 0, y: 0, width: 320, height: 180, top: 0, bottom: 180, left: 0, right: 320 }} }});
bgmVideo.duration = 25.0;
bgmVideo.readyState = 4;
const mediaFn = vm.runInNewContext(mediaSrc, {{
  window: {{ getComputedStyle: (e) => e.style || {{}} }},
  location: {{ href: 'https://www.douyin.com/video/7000000000000000001' }},
  document: {{
    querySelector: () => null,
    querySelectorAll(s) {{
      if (s === 'video') return [bgmVideo];
      if (s === '[data-e2e="comment-list"]') return [scrollList];
      return [];
    }}
  }}
}});
const vidHyd = mediaFn({{ action: 'video_hydrate' }});
const listReadyCnt = mediaFn({{ action: 'comment_list_ready', min_w: 100, min_h: 100, count_mode: true }});

const pageFn = vm.runInNewContext(pageSrc, {{
  location: {{ href: 'https://www.douyin.com/article/7000000000000000005', pathname: '/article/7000000000000000005' }},
  document: {{
    readyState: 'complete',
    activeElement: slateEd,
    querySelector: () => null,
    querySelectorAll(s) {{
      if (s === 'video') return [bgmVideo];
      return [];
    }}
  }}
}});
const articlePage = pageFn({{ action: 'page_type_dom' }});
const didBlur = pageFn({{ action: 'blur_active' }});

console.log(JSON.stringify({{
  hdrWorkFallback,
  hdrChatFallback,
  hdrExplicitFallback,
  scrollFb,
  scrollEvents: scrollList._scrollEvents,
  expandLoc,
  hotLinks,
  compSig,
  replyProbe,
  vidHyd,
  listReadyCnt,
  articlePage,
  didBlur,
  blurred
}}));
"""
        res = _run_node_eval(harness)
        # Dynamic HEADER_SAFE_TOP fallback contract (work=72.0, /chat=60.0, explicit=84.0)
        self.assertFalse(res["hdrWorkFallback"]["exists"])
        self.assertTrue(res["hdrWorkFallback"]["fallback_used"])
        self.assertFalse(res["hdrWorkFallback"]["is_chat_path"])
        self.assertEqual(res["hdrWorkFallback"]["safe_top"], 72.0)
        self.assertTrue(res["hdrChatFallback"]["is_chat_path"])
        self.assertEqual(res["hdrChatFallback"]["safe_top"], 60.0)
        self.assertEqual(res["hdrExplicitFallback"]["safe_top"], 84.0)
        # Locator actions
        self.assertTrue(res["scrollFb"]["moved"])
        self.assertEqual(res["scrollFb"]["top"], 400)
        self.assertGreaterEqual(res["scrollEvents"], 1)
        self.assertTrue(res["expandLoc"]["found"])
        self.assertEqual(res["expandLoc"]["label"], "展开3条回复")
        self.assertEqual(res["expandLoc"]["x"], 164.0)
        self.assertEqual(len(res["hotLinks"]), 1)
        self.assertEqual(res["hotLinks"][0]["href"], "/hot/50001/topic")
        # Composer comment actions
        self.assertTrue(res["compSig"]["exists"])
        self.assertEqual(res["compSig"]["editor_engine"], "slate")
        self.assertTrue(res["compSig"]["in_modal"])
        self.assertEqual(res["compSig"]["reply_banner"], "回复 @测试用户")
        self.assertTrue(res["replyProbe"]["ready"])
        self.assertEqual(res["replyProbe"]["mode"], "shared")
        # Media & page probes
        self.assertTrue(res["vidHyd"]["vOk"])
        self.assertEqual(res["listReadyCnt"], 1)
        self.assertTrue(res["articlePage"]["has_article_dom"])
        self.assertTrue(res["didBlur"])
        self.assertTrue(res["blurred"])

    def test_call_js_asset_dispatches_real_cdp_and_legacy_mocks_cleanly(self) -> None:
        from unittest import mock

        class _RealLikeCDP:
            def __init__(self) -> None:
                self.calls = []

            def call_js_file(self, js_name, args=None, timeout=15.0):
                self.calls.append((js_name, args, timeout))
                return {"ok": True, "via": "call_js_file"}

        real_cdp = _RealLikeCDP()
        out = call_js_asset(real_cdp, "locator.js", args={"action": "measure_header"}, timeout=7.5)
        self.assertEqual(out, {"ok": True, "via": "call_js_file"})
        self.assertEqual(real_cdp.calls, [("locator.js", {"action": "measure_header"}, 7.5)])

        mock_fn_cdp = mock.MagicMock()
        mock_fn_cdp.call_js_fn.return_value = {"ok": True, "via": "call_js_fn"}
        out_fn = call_js_asset(mock_fn_cdp, "composer.js", args={"action": "probe"})
        self.assertEqual(out_fn, {"ok": True, "via": "call_js_fn"})
        mock_fn_cdp.call_js_fn.assert_called_once()

        mock_eval_cdp = mock.MagicMock()
        mock_eval_cdp.eval_js.return_value = {"ok": True, "via": "eval_js"}
        out_ev = call_js_asset(mock_eval_cdp, "page_probe.js", args={"action": "page_type_dom"})
        self.assertEqual(out_ev, {"ok": True, "via": "eval_js"})
        mock_eval_cdp.eval_js.assert_called_once()


class TestAdaptersAndFixtures(unittest.TestCase):
    def test_selectors_registry_has_no_obfuscated_hashes_or_hardcoded_pixels(self) -> None:
        self.assertGreaterEqual(len(SELECTORS), 20)
        for key, spec in SELECTORS.items():
            blob = " ".join(spec.selectors) + " " + " ".join(spec.scope_selectors)
            self.assertNotIn("zO7imT_G", blob, key)
            self.assertNotIn("dGX2pCQi", blob, key)
            self.assertNotIn("1280", blob, key)
            args = spec.to_locator_args()
            self.assertEqual(args["action"], "locate")
            self.assertTrue(args["selectors"])
        self.assertEqual(compute_popover_upward_safe_top(720), 540.0)
        self.assertEqual(compute_popover_upward_safe_top(1080), 810.0)

    def test_endpoints_match_dual_subdomains_and_parse_fixtures(self) -> None:
        # Live Deviation 8: both www.douyin.com and www-hj.douyin.com match hot_search_list
        self.assertEqual(
            match_endpoint("https://www.douyin.com/aweme/v1/web/hot/search/list/?device_platform=webapp"),
            "hot_search_list",
        )
        self.assertEqual(
            match_endpoint("https://www-hj.douyin.com/aweme/v1/web/hot/search/list/?device_platform=webapp"),
            "hot_search_list",
        )
        self.assertEqual(
            match_endpoint("https://imapi.douyin.com/v1/message/send"),
            "im_send",
        )
        self.assertIn("tab_feed", ENDPOINTS)

        detail_raw = json.loads((FIXTURES_DIR / "xhr_aweme_detail.json").read_text(encoding="utf-8"))
        detail = parse_aweme_detail(detail_raw)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(detail["aweme_id"], "7000000000000000001")
        self.assertEqual(detail["kind"], "video")
        self.assertEqual(detail["user_digged"], 0)
        self.assertEqual(detail["collect_stat"], 0)
        self.assertEqual(classify_work_type("https://www.douyin.com/article/7000000000000000005")[0], "article")

        comment_raw = json.loads((FIXTURES_DIR / "xhr_comment_list.json").read_text(encoding="utf-8"))
        comments = parse_comment_list(comment_raw, expected_aweme_id="7000000000000000001")
        self.assertTrue(comments["ok"])
        self.assertEqual(len(comments["comments"]), 2)
        self.assertEqual(comments["comments"][0]["cid"], "7000000000000000101")

        hot_raw = json.loads((FIXTURES_DIR / "xhr_hot_search_list.json").read_text(encoding="utf-8"))
        hot = parse_hot_search_list(hot_raw)
        self.assertTrue(hot["ok"])
        self.assertEqual(hot["items"][0]["hot_group_id"], "7000000000000000901")
        self.assertNotIn("aweme_id", hot["items"][0])

        feed_raw = json.loads((FIXTURES_DIR / "xhr_tab_feed.json").read_text(encoding="utf-8"))
        sample_ids = extract_feed_sample_aweme_ids(feed_raw)
        self.assertEqual(sample_ids, ["7000000000000000002"])

        bin_im = parse_im_send_response(200, None, is_binary=True)
        self.assertTrue(bin_im["http_ok"])
        self.assertFalse(bin_im["rejected"])

        share_info = parse_share_work_content({"itemId": "7000000000000000001", "awemeType": 68, "image_count": 3})
        self.assertIsNotNone(share_info)
        assert share_info is not None
        self.assertEqual(share_info["type"], "note")

    def test_errors_and_toast_classification(self) -> None:
        err = translate_douyin_error(3002123)
        self.assertEqual(err["error_category"], "permission_denied")
        self.assertFalse(err["pause_for_human"])

        chat_reject = classify_toast("对方未关注你，回复前最多发送1条消息", domain="chat")
        self.assertTrue(chat_reject["is_definite_failure"])
        self.assertFalse(chat_reject["pause_for_human"])

        captcha_toast = classify_toast("请完成安全验证后继续", domain="chat")
        self.assertTrue(captcha_toast["pause_for_human"])

        share_ok = classify_toast("已分享", domain="share")
        self.assertEqual(share_ok["polarity"], "positive")
        self.assertFalse(share_ok["is_definite_failure"])

    def test_issue19_adversarial_toast_and_safety_parity(self) -> None:
        from douyin_bot.adapters.douyin import errors as dy_errors
        from douyin_bot.runtime import safety as rt_safety

        # Positive toasts MUST NOT be killed by bare-word negative regexes
        positive_cases = (
            ("已发送", "chat", "action_success"),
            ("已发送，审核中", "chat", "action_success"),
            ("已发送，审核中", "comment", "action_success"),
            ("已发送，审核中", "share", "share_success"),
            ("发送成功", "chat", "action_success"),
            ("已分享", "share", "share_success"),
            ("分享成功", "share", "share_success"),
        )
        for text, domain, expected_cat in positive_cases:
            cls = classify_toast(text, domain=domain)
            self.assertEqual(cls["polarity"], "positive", msg=(text, domain))
            self.assertEqual(cls["category"], expected_cat, msg=(text, domain))
            self.assertFalse(cls["is_definite_failure"], msg=(text, domain))
            self.assertFalse(cls["pause_for_human"], msg=(text, domain))
            self.assertFalse(cls["is_rate_limited"], msg=(text, domain))
            tr = rt_safety.translate_douyin_error(None, toast_text=text, action=domain)
            self.assertEqual(tr["error_category"], "unknown", msg=(text, domain))
            self.assertFalse(tr["pause_for_human"], msg=(text, domain))

        # Neutral / non-negative toasts MUST NOT trigger content_blocked, captcha_required, or chat_rejected
        neutral_cases = (
            ("审核通过", "comment"),
            ("已提交审核", "comment"),
            ("验证通过", "chat"),
            ("验证成功", "generic"),
            ("身份已验证", "generic"),
            ("已验证", "generic"),
            ("verify ok", "generic"),
            ("你们已成为互关好友", "chat"),
            ("请友善发言", "comment"),
            ("文明友善发言", "comment"),
        )
        for text, domain in neutral_cases:
            cls = classify_toast(text, domain=domain)
            self.assertEqual(cls["polarity"], "neutral", msg=(text, domain))
            self.assertFalse(cls["is_definite_failure"], msg=(text, domain))
            self.assertFalse(cls["pause_for_human"], msg=(text, domain))
            self.assertFalse(cls["is_rate_limited"], msg=(text, domain))
            tr = rt_safety.translate_douyin_error(None, toast_text=text, action=domain)
            self.assertEqual(tr["error_category"], "unknown", msg=(text, domain))
            self.assertFalse(tr["pause_for_human"], msg=(text, domain))

        # Compound positive + explicit captcha toast: captcha pause STILL takes priority
        compound = classify_toast("发送成功，请完成安全验证", domain="chat")
        self.assertEqual(compound["polarity"], "negative")
        self.assertEqual(compound["category"], "captcha_required")
        self.assertTrue(compound["pause_for_human"])
        self.assertTrue(compound["is_definite_failure"])

        # Real negative / pause / rate-limited cases: ZERO false negatives in BOTH classify_toast and runtime.safety
        negative_cases = (
            ("请完成安全验证", "chat", "captcha_required", True, False),
            ("向右拖动滑块", "chat", "captcha_required", True, False),
            ("需要验证码", "comment", "captcha_required", True, False),
            ("触发风控", "generic", "captcha_required", True, False),
            ("captcha required", "generic", "captcha_required", True, False),
            ("verify required", "generic", "captcha_required", True, False),
            ("verify failed", "generic", "captcha_required", True, False),
            ("评论包含敏感词，审核未通过", "comment", "content_blocked", False, False),
            ("内容违规，违反社区规范", "comment", "content_blocked", False, False),
            ("对方未关注你，最多发送1条", "chat", "blocked_by_user", False, False),
            ("仅互关好友可私信", "chat", "blocked_by_user", False, False),
            ("成为互关好友后才能发送", "chat", "blocked_by_user", False, False),
            ("操作过于频繁，请稍后再试", "chat", "rate_limited", False, True),
        )
        for text, domain, expected_cat, expected_pause, expected_rl in negative_cases:
            cls = classify_toast(text, domain=domain)
            self.assertEqual(cls["polarity"], "negative", msg=(text, domain))
            self.assertEqual(cls["category"], expected_cat, msg=(text, domain))
            self.assertTrue(cls["is_definite_failure"], msg=(text, domain))
            self.assertEqual(cls["pause_for_human"], expected_pause, msg=(text, domain))
            self.assertEqual(cls["is_rate_limited"], expected_rl, msg=(text, domain))
            tr = rt_safety.translate_douyin_error(None, toast_text=text, action=domain)
            self.assertEqual(tr["error_category"], expected_cat, msg=(text, domain))
            self.assertEqual(tr["pause_for_human"], expected_pause, msg=(text, domain))

        # Direct CHAT_REJECT_TOAST_RE guard: rejects restriction phrases, never bare mutual-friend welcome
        self.assertIsNone(dy_errors.CHAT_REJECT_TOAST_RE.search("你们已成为互关好友"))
        self.assertIsNotNone(dy_errors.CHAT_REJECT_TOAST_RE.search("仅互关好友可私信"))
        self.assertIsNotNone(dy_errors.CHAT_REJECT_TOAST_RE.search("成为互关好友后才能发送"))
        self.assertIsNotNone(dy_errors.CHAT_REJECT_TOAST_RE.search("互关好友才可私信"))
        self.assertIsNotNone(dy_errors.CHAT_REJECT_TOAST_RE.search("对方未关注你，最多发送1条"))

    def test_evidence_arbiter_never_lets_rgb_veto_authoritative_tiers(self) -> None:
        # Tier A (XHR=0) + Tier B (no-digged) + Tier D contradictory red RGB -> STILL reliable=True, degraded_warning!
        res = arbitrate_work_react_state(
            "like",
            anchor={
                "e2e_state": "video-player-no-digged",
                "svg_fills": ["rgb(255, 44, 85)"],
            },
            detail_xhr={"user_digged": 0},
        )
        self.assertTrue(res["reliable"])
        self.assertEqual(res["state"], "inactive")
        self.assertEqual(res["winning_tier"], "A")
        self.assertTrue(any("tier_d_mismatch" in w for w in res["degraded_warnings"]))

        # Tier A vs Tier B direct conflict -> conservative unclear (never blindly toggle!)
        conflict = arbitrate_work_react_state(
            "like",
            anchor={"e2e_state": "video-player-is-digged"},
            detail_xhr={"user_digged": 0},
        )
        self.assertFalse(conflict["reliable"])
        self.assertEqual(conflict["state"], "unclear")

        # Comment like: Tier C Fiber resolves cleanly even when visual color is unknown/gradient
        c_res = arbitrate_comment_like_state(
            dom_btn={"svg_fills": ["rgb(10, 120, 200)"]},
            fiber_comment={"is_digged": True},
            check_xhr=False,
        )
        self.assertTrue(c_res["reliable"])
        self.assertEqual(c_res["state"], "active")
        self.assertEqual(c_res["winning_tier"], "C")
        self.assertTrue(c_res["degraded_warnings"])

        # Direct binary arbiter sanity
        arb = arbitrate_binary_state([
            EvidenceSignal("B", "dom", "active"),
            EvidenceSignal("D", "rgb", "inactive"),
        ])
        self.assertTrue(arb["reliable"])
        self.assertEqual(arb["state"], "active")

    def test_three_modality_chat_send_arbitration(self) -> None:
        baseline = {
            "baseline_tail_msg_key": "7000000000000000501",
            "baseline_self_count": 2,
            "baseline_error_icon_count": 0,
        }
        # Modality A: pure text confirmed
        ok_res = arbitrate_chat_send(
            "text",
            baseline,
            {
                "baseline_tail_msg_key": "7000000000000000502",
                "baseline_self_count": 3,
                "baseline_error_icon_count": 0,
                "tail_msg": {"is_from_me": True, "flight_status": 4, "server_id": "7000000000000000502", "is_sending": False},
            },
            composer_cleared=True,
            send_xhrs=[{"http_status": 200, "http_ok": True}],
        )
        self.assertTrue(ok_res["verified"])
        self.assertEqual(ok_res["ledger_status"], "CONFIRMED")
        self.assertEqual(ok_res["exit_code"], EXIT_OK)

        # Optimistic clear + red exclamation fail icon -> FAILED_DEFINITE (exit 4)
        fail_icon_res = arbitrate_chat_send(
            "text",
            baseline,
            {
                "baseline_tail_msg_key": "7000000000000000503",
                "baseline_self_count": 3,
                "baseline_error_icon_count": 1,
                "tail_msg": {"is_from_me": True, "has_failed_icon": True},
            },
            composer_cleared=True,
        )
        self.assertFalse(fail_icon_res["verified"])
        self.assertEqual(fail_icon_res["ledger_status"], "FAILED_DEFINITE")
        self.assertEqual(fail_icon_res["exit_code"], EXIT_FAILED_DEFINITE)

        # Unverified timeout (no fail icon, no reject toast) -> UNKNOWN_NEED_AUDIT (exit 6, NEVER 3!)
        timeout_res = arbitrate_chat_send(
            "text",
            baseline,
            baseline,
            composer_cleared=True,
            send_xhrs=[],
        )
        self.assertEqual(timeout_res["ledger_status"], "UNKNOWN_NEED_AUDIT")
        self.assertEqual(timeout_res["exit_code"], EXIT_UNKNOWN_AUDIT)

        # Modality B: image-only ignores composer_cleared
        img_res = arbitrate_chat_send(
            "image",
            baseline,
            {
                "baseline_tail_msg_key": "7000000000000000504",
                "baseline_self_count": 3,
                "baseline_error_icon_count": 0,
                "tail_msg": {"is_from_me": True, "kind": "image", "is_sending": False, "server_id": "7000000000000000504"},
            },
            composer_cleared=False,
            send_xhrs=[{"http_status": 200, "http_ok": True}],
        )
        self.assertTrue(img_res["verified"])
        self.assertEqual(img_res["exit_code"], EXIT_OK)

        # Modality C: image confirmed + text unverified -> UNKNOWN_NEED_AUDIT (exit 6)
        mixed_res = arbitrate_chat_send(
            "image_text",
            baseline,
            baseline,
            composer_cleared=False,
            image_phase_confirmed=True,
        )
        self.assertEqual(mixed_res["ledger_status"], "UNKNOWN_NEED_AUDIT")
        self.assertEqual(mixed_res["exit_code"], EXIT_UNKNOWN_AUDIT)
        self.assertIn("image_confirmed_text_unverified", mixed_res["detail"])

        # Captcha toast -> exit 3
        cap_res = arbitrate_chat_send("text", baseline, baseline, toast_text="请完成安全验证后继续")
        self.assertEqual(cap_res["exit_code"], EXIT_CAPTCHA_OR_AUTH)

    def test_chat_send_arbiter_hardened_xhr_flags_upload_route_sending_and_expected_text(self) -> None:
        baseline = {
            "baseline_tail_msg_key": "7000000000000000501",
            "baseline_self_count": 2,
            "baseline_error_icon_count": 0,
        }
        new_self_optimistic = {
            "baseline_tail_msg_key": "cid_local_1",
            "baseline_self_count": 3,
            "baseline_error_icon_count": 0,
            "tail_msg": {
                "client_id": "cid_local_1",
                "is_from_me": True,
                "is_sending": False,
                "is_delivered": False,
                "kind": "text",
                "text": "测试消息内容",
            },
        }

        # 1. Failed / unfinished / in_flight / http_ok=False XHR markers MUST NOT count as im_http_200
        for bad_xhr in (
            {"route": "im_send", "http_status": 200, "http_ok": True, "failed": True},
            {"route": "im_send", "http_status": 200, "http_ok": True, "completed": False},
            {"route": "im_send", "http_status": 200, "http_ok": True, "in_flight": True},
            {"route": "im_send", "http_status": 200, "http_ok": True, "finished": False},
            {"route": "im_send", "http_status": 200, "http_ok": False, "rejected": False},
        ):
            res = arbitrate_chat_send(
                "text",
                baseline,
                new_self_optimistic,
                composer_cleared=True,
                send_xhrs=[bad_xhr],
                expected_text="测试消息内容",
            )
            self.assertEqual(res["ledger_status"], "UNKNOWN_NEED_AUDIT", msg=bad_xhr)
            self.assertEqual(res["exit_code"], EXIT_UNKNOWN_AUDIT, msg=bad_xhr)

        # 2. Image mode: route="im_upload" 200 alone MUST NOT substitute for im_send confirmation
        after_img = {
            "baseline_tail_msg_key": "7000000000000000510",
            "baseline_self_count": 3,
            "baseline_error_icon_count": 0,
            "tail_msg": {
                "is_from_me": True,
                "kind": "image",
                "is_sending": False,
                "server_id": "7000000000000000510",
            },
        }
        upload_only = arbitrate_chat_send(
            "image",
            baseline,
            after_img,
            send_xhrs=[{"route": "im_upload", "http_status": 200, "http_ok": True, "completed": True}],
        )
        self.assertFalse(upload_only["verified"])
        self.assertEqual(upload_only["ledger_status"], "UNKNOWN_NEED_AUDIT")
        self.assertEqual(upload_only["exit_code"], EXIT_UNKNOWN_AUDIT)

        upload_plus_send = arbitrate_chat_send(
            "image",
            baseline,
            after_img,
            send_xhrs=[
                {"route": "im_upload", "http_status": 200, "http_ok": True, "completed": True},
                {"route": "im_send", "http_status": 200, "http_ok": True, "completed": True},
            ],
        )
        self.assertTrue(upload_plus_send["verified"])
        self.assertEqual(upload_plus_send["ledger_status"], "CONFIRMED")
        self.assertEqual(upload_plus_send["exit_code"], EXIT_OK)

        # 3. Text mode: tail.is_sending=True MUST NOT confirm even with completed 200 XHR
        sending_after = {
            "baseline_tail_msg_key": "cid_sending_1",
            "baseline_self_count": 3,
            "baseline_error_icon_count": 0,
            "tail_msg": {
                "client_id": "cid_sending_1",
                "is_from_me": True,
                "is_sending": True,
                "kind": "text",
                "text": "测试消息内容",
            },
        }
        sending_res = arbitrate_chat_send(
            "text",
            baseline,
            sending_after,
            composer_cleared=True,
            send_xhrs=[{"route": "im_send", "http_status": 200, "http_ok": True, "completed": True}],
            expected_text="测试消息内容",
        )
        self.assertEqual(sending_res["ledger_status"], "UNKNOWN_NEED_AUDIT")
        self.assertEqual(sending_res["exit_code"], EXIT_UNKNOWN_AUDIT)

        # 4. Text mode: no new own bubble (after == baseline) MUST NOT confirm even with 200 XHR
        no_bubble_res = arbitrate_chat_send(
            "text",
            baseline,
            baseline,
            composer_cleared=True,
            send_xhrs=[{"route": "im_send", "http_status": 200, "http_ok": True, "completed": True}],
            expected_text="测试消息内容",
        )
        self.assertEqual(no_bubble_res["ledger_status"], "UNKNOWN_NEED_AUDIT")
        self.assertEqual(no_bubble_res["exit_code"], EXIT_UNKNOWN_AUDIT)

        # 5. Text mode: expected_text mismatch MUST NOT confirm; @mention prefix & whitespace match cleanly
        mismatch_res = arbitrate_chat_send(
            "text",
            baseline,
            new_self_optimistic,
            composer_cleared=True,
            send_xhrs=[{"route": "im_send", "http_status": 200, "http_ok": True, "completed": True}],
            expected_text="完全不同的另一句话",
        )
        self.assertEqual(mismatch_res["ledger_status"], "UNKNOWN_NEED_AUDIT")
        self.assertEqual(mismatch_res["exit_code"], EXIT_UNKNOWN_AUDIT)
        self.assertIn("text_match=False", mismatch_res["detail"])

        mention_after = {
            **new_self_optimistic,
            "tail_msg": {**new_self_optimistic["tail_msg"], "text": "@示例群主 测试消息内容"},
        }
        mention_ok = arbitrate_chat_send(
            "text",
            baseline,
            mention_after,
            composer_cleared=True,
            send_xhrs=[{"route": "im_send", "http_status": 200, "http_ok": True, "completed": True}],
            expected_text="  测试消息内容 ",
        )
        self.assertTrue(mention_ok["verified"])
        self.assertEqual(mention_ok["exit_code"], EXIT_OK)

    def test_all_committed_fixtures_pass_pii_gate_and_have_valid_format(self) -> None:
        fixture_files = sorted(p for p in FIXTURES_DIR.iterdir() if p.is_file())
        self.assertGreaterEqual(len(fixture_files), 6)
        for fp in fixture_files:
            text = fp.read_text(encoding="utf-8")
            findings = scan_text_for_pii(text, label=fp.name, include_local_blocklist=True)
            self.assertEqual(findings, [], f"Fixture {fp.name} failed PII scan: {findings}")
            if fp.suffix == ".json":
                parsed = json.loads(text)
                self.assertIsInstance(parsed, dict)
            elif fp.suffix == ".html":
                self.assertIn("<!DOCTYPE html>", text)
                self.assertNotIn("zO7imT_G", text)
                self.assertNotIn("dGX2pCQi", text)
                # Ensure all 19-digit IDs in HTML are inside synthetic range
                for m in re.finditer(r"(?<!\d)(7\d{18})(?!\d)", text):
                    val = int(m.group(1))
                    self.assertTrue(7000000000000000001 <= val <= 7000000000000009999)


if __name__ == "__main__":
    unittest.main()
