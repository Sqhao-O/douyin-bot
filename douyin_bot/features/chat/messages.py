#!/usr/bin/env python3
"""
douyin_bot.features.chat.messages — Structured /chat message reading, upward history scroll,
and classless context-menu actions (chat-react & chat-recall).

Key v2.1 invariants:
  - Powered by `chat_probe.js` anchored on native `[data-e2e="msg-item-content"]` & `[data-e2e="msg-item-reference"]`.
  - Bug 8 invariant: strictly reads `m.isFromMe` (never the legacy self-flag trap) and builds group member_map
    across ALL visible boxes so group messages NEVER fall back to group chat name.
  - ZERO CSS Modules primary paths (anchored on native data-e2e and geometry).
  - ZERO dynamic JS string interpolation and ZERO hardcoded 1280x720 pixel bounds.
  - 100% preserves context-menu Escape + neutral click fallback in `finally`, emoji picker expand,
    and strict `is_from_me` ownership guard before right-click on `chat-recall`.
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.adapters.douyin import endpoints, errors
from douyin_bot.runtime import config, diag, interact, safety
from douyin_bot.runtime.network import CDPNetworkTap
from .helpers import (
    MAX_SCROLL_UP_STEPS,
    call_js_file,
    call_js_fn,
    clamp_scroll_up_steps,
    click_point,
    drain_network_tap,
    evaluate_scroll_up_progress,
    resolve_chat_messages,
    select_emoji_reaction_candidate,
    select_quote_message_candidate,
)
from .inbox import _dispatch_inertial_wheel

_PROBE_MSG_LIST_CENTER_JS = """(function() {
  "use strict";
  const anchors = Array.from(document.querySelectorAll('[data-e2e="msg-item-content"]'));
  if (!anchors.length) return null;
  let listEl = null;
  let cur = anchors[0].parentElement;
  for (let d = 0; d < 8 && cur && cur !== document.body; d++, cur = cur.parentElement) {
    const cs = getComputedStyle(cur);
    if (/(auto|scroll|overlay)/.test(String(cs.overflowY || "")) || String(cs.flexDirection || "").includes("column-reverse")) {
      if (cur.querySelectorAll('[data-e2e="msg-item-content"]').length === anchors.length) {
        listEl = cur;
        break;
      }
    }
  }
  if (!listEl) listEl = anchors[0].parentElement;
  if (!listEl) return null;
  const r = listEl.getBoundingClientRect();
  return {
    px: +(r.left + r.width / 2).toFixed(1),
    py: +(r.top + Math.max(40, Math.min(r.height - 40, r.height * 0.45))).toFixed(1)
  };
})"""

_TAG_MSG_BOX_JS = """(function(args) {
  "use strict";
  const boxIdx = Number(args && args.box_idx);
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  if (!nonce || Number.isNaN(boxIdx) || boxIdx < 0) return false;
  const anchors = Array.from(document.querySelectorAll('[data-e2e="msg-item-content"]'));
  if (!anchors.length) return false;
  let listEl = null;
  let cur = anchors[0].parentElement;
  for (let d = 0; d < 8 && cur && cur !== document.body; d++, cur = cur.parentElement) {
    const cs = getComputedStyle(cur);
    if (/(auto|scroll|overlay)/.test(String(cs.overflowY || "")) || String(cs.flexDirection || "").includes("column-reverse")) {
      if (cur.querySelectorAll('[data-e2e="msg-item-content"]').length === anchors.length) {
        listEl = cur;
        break;
      }
    }
  }
  if (!listEl) listEl = anchors[0].parentElement && anchors[0].parentElement.parentElement;
  const seen = new Set();
  const boxes = [];
  for (const anchor of anchors) {
    let box = anchor;
    while (box && box.parentElement && box.parentElement !== listEl) {
      box = box.parentElement;
    }
    if (box && !seen.has(box)) {
      seen.add(box);
      boxes.push(box);
    }
  }
  const target = boxes[boxIdx];
  if (!target) return false;
  target.setAttribute(attr, nonce);
  return true;
})"""

_SCROLL_TAGGED_MSG_JS = """(function(args) {
  "use strict";
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  const box = document.querySelector('[' + attr + '="' + nonce.replace(/"/g, "") + '"]');
  if (!box) return false;
  const area = box.querySelector('[data-e2e="msg-item-content"]') || box;
  area.scrollIntoView({ block: "center", inline: "nearest" });
  return true;
})"""

_MEASURE_TAGGED_MSG_JS = """(function(args) {
  "use strict";
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  const vh = Math.max(1, Number(window.innerHeight) || 720);
  const box = document.querySelector('[' + attr + '="' + nonce.replace(/"/g, "") + '"]');
  if (!box) return null;
  const area = box.querySelector('[data-e2e="msg-item-content"]') || box;
  const r = area.getBoundingClientRect();
  if (r.width <= 4 || r.height <= 4) return null;
  const minY = Math.max(60, vh * 0.12);
  const maxY = Math.min(vh - 80, vh * 0.86);
  const cx = Math.max(r.left + 12, Math.min(r.right - 12, r.x + r.width / 2));
  const cy = Math.max(minY, Math.min(maxY, r.y + r.height / 2));
  return {
    x: +cx.toFixed(1),
    y: +cy.toFixed(1),
    rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]
  };
})"""

# Semantic + structural context menu locator (ZERO CSS Modules hard-locks!)
_FIND_CONTEXT_MENU_HELPER = """
  const isVis = (el, mw, mh) => {
    if (!el || typeof el.getBoundingClientRect !== "function") return false;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0) return false;
    const r = el.getBoundingClientRect();
    return r.width >= (mw || 10) && r.height >= (mh || 10);
  };
  const ACTION_LABEL_RE = /^(回复|撤回|复制|删除|转发|引用|多选|举报|收藏)$/;
  const findMenuPopover = () => {
    const cands = Array.from(document.querySelectorAll(
      '[role="menu"], .semi-popover, .semi-portal > div, [class*="OperatePop"], [class*="operatePop"], [class*="contextMenu"], [class*="ContextMenu"]'
    ));
    const scored = [];
    const seen = new Set();
    for (const el of cands) {
      if (seen.has(el) || !isVis(el, 40, 24)) continue;
      seen.add(el);
      const r = el.getBoundingClientRect();
      if (r.width > window.innerWidth * 0.7 || r.height > window.innerHeight * 0.85) continue;
      const leaves = Array.from(el.querySelectorAll('button, [role="menuitem"], [role="button"], li, div, span'))
        .filter(n => n.children.length === 0 && isVis(n, 8, 8));
      const actionHits = leaves.filter(n => ACTION_LABEL_RE.test(String(n.innerText || "").trim())).length;
      const emojiHits = Array.from(el.querySelectorAll('img[title^="["], img[alt^="["]'))
        .filter(img => isVis(img, 10, 10)).length;
      if (actionHits > 0 || emojiHits > 0) {
        scored.push({ el, score: actionHits * 10 + emojiHits * 5, area: r.width * r.height });
      }
    }
    if (!scored.length) {
      // Fallback: inspect fixed/absolute floating containers with action labels or emoji imgs
      for (const el of Array.from(document.querySelectorAll("div"))) {
        if (seen.has(el) || !isVis(el, 40, 24)) continue;
        const cs = getComputedStyle(el);
        if (cs.position !== "fixed" && cs.position !== "absolute") continue;
        const zi = parseInt(cs.zIndex || "0", 10);
        if (!Number.isFinite(zi) || zi < 10) continue;
        const r = el.getBoundingClientRect();
        if (r.width > window.innerWidth * 0.65 || r.height > window.innerHeight * 0.8) continue;
        const leaves = Array.from(el.querySelectorAll('button, [role="menuitem"], [role="button"], li, div, span'))
          .filter(n => n.children.length === 0 && isVis(n, 8, 8));
        const actionHits = leaves.filter(n => ACTION_LABEL_RE.test(String(n.innerText || "").trim())).length;
        const emojiHits = Array.from(el.querySelectorAll('img[title^="["], img[alt^="["]'))
          .filter(img => isVis(img, 10, 10)).length;
        if (actionHits >= 1 || emojiHits >= 2) {
          scored.push({ el, score: actionHits * 10 + emojiHits * 5, area: r.width * r.height });
        }
      }
    }
    if (!scored.length) return null;
    scored.sort((a, b) => (b.score - a.score) || (a.area - b.area));
    return scored[0].el;
  };
"""

_PROBE_CONTEXT_MENU_STATE_JS = (
    "(function() {\n  \"use strict\";\n"
    + _FIND_CONTEXT_MENU_HELPER
    + """
  const pop = findMenuPopover();
  if (!pop) return { open: false, neutral_pt: null };
  const pr = pop.getBoundingClientRect();
  const vw = Math.max(1, Number(window.innerWidth) || 1280);
  const vh = Math.max(1, Number(window.innerHeight) || 720);
  const outsideMenu = (x, y) => {
    if (x < 6 || x > vw - 6 || y < 6 || y > vh - 6) return false;
    if (x >= pr.left - 8 && x <= pr.right + 8 && y >= pr.top - 8 && y <= pr.bottom + 8) return false;
    if (typeof document.elementFromPoint !== "function") return true;
    const hit = document.elementFromPoint(x, y);
    if (!hit) return true;
    if (pop.contains(hit)) return false;
    if (hit.closest && hit.closest('button, a, input, textarea, [contenteditable="true"], [role="button"], [role="menuitem"], [data-e2e="msg-item-content"]')) {
      return false;
    }
    return true;
  };
  const cands = [];
  const firstMsg = document.querySelector('[data-e2e="msg-item-content"]');
  if (firstMsg && firstMsg.parentElement && firstMsg.parentElement.parentElement) {
    const lr = firstMsg.parentElement.parentElement.getBoundingClientRect();
    if (lr.width > 100 && lr.height > 100) {
      cands.push([lr.left + 12, lr.top + 12]);
      cands.push([lr.right - 12, lr.top + 12]);
      cands.push([lr.left + 12, lr.bottom - 12]);
    }
  }
  cands.push([Math.round(vw * 0.5), 16]);
  cands.push([vw - 16, 16]);
  cands.push([16, vh - 16]);
  for (const [cx, cy] of cands) {
    if (outsideMenu(cx, cy)) {
      return { open: true, neutral_pt: { x: +cx.toFixed(1), y: +cy.toFixed(1) } };
    }
  }
  const fx = pr.left > 40 ? 20.0 : Math.min(vw - 12, pr.right + 24);
  const fy = pr.top > 40 ? 20.0 : Math.min(vh - 12, pr.bottom + 24);
  return { open: true, neutral_pt: { x: +fx.toFixed(1), y: +fy.toFixed(1) } };
})"""
)

_READ_CONTEXT_MENU_JS = (
    "(function() {\n  \"use strict\";\n"
    + _FIND_CONTEXT_MENU_HELPER
    + """
  const pop = findMenuPopover();
  if (!pop) return null;
  const pr = pop.getBoundingClientRect();
  if (pr.width <= 10 || pr.height <= 10) return null;

  const buttons = [];
  const seenBtn = new Set();
  const btnNodes = Array.from(pop.querySelectorAll('button, [role="menuitem"], [role="button"], li, div, span'));
  btnNodes.forEach((el) => {
    if (!isVis(el, 8, 8)) return;
    if (el.children.length > 0 && el.tagName !== "BUTTON" && el.getAttribute("role") !== "menuitem") return;
    const label = String(el.innerText || "").trim();
    if (!label || label.length > 16) return;
    if (!ACTION_LABEL_RE.test(label) && el.tagName !== "BUTTON" && el.getAttribute("role") !== "menuitem") return;
    const clickTarget = (el.closest && el.closest('button, [role="menuitem"], [role="button"], li')) || el;
    const r = clickTarget.getBoundingClientRect();
    if (r.width <= 4 || r.height <= 4) return;
    const key = label + "@" + Math.round(r.x) + "," + Math.round(r.y);
    if (seenBtn.has(key)) return;
    seenBtn.add(key);
    buttons.push({
      idx: buttons.length,
      label,
      x: +(r.x + r.width / 2).toFixed(1),
      y: +(r.y + r.height / 2).toFixed(1),
      visible: true
    });
  });

  const emojiNodes = Array.from(pop.querySelectorAll('img[title^="["], img[alt^="["], [class*="emojiCell"], [class*="EmojiCell"], [class*="emoji"] img, [class*="Emoji"] img'));
  const emojis = [];
  const seenXY = new Set();
  let lastEmojiRowY = null;
  let lastEmojiRight = 0;
  emojiNodes.forEach((el, idx) => {
    if (!isVis(el, 10, 10)) return;
    const r = el.getBoundingClientRect();
    const key = Math.round(r.x) + "," + Math.round(r.y);
    if (seenXY.has(key)) return;
    seenXY.add(key);
    const img = el.tagName === "IMG" ? el : el.querySelector("img");
    const title = (img && img.getAttribute("title")) || el.getAttribute("title") || "";
    const alt = (img && img.getAttribute("alt")) || "";
    const label = String(title || el.getAttribute("aria-label") || alt || (el.innerText || "").trim()).trim();
    if (!label) return;
    const cy = +(r.y + r.height / 2).toFixed(1);
    if (lastEmojiRowY === null) lastEmojiRowY = cy;
    if (Math.abs(cy - lastEmojiRowY) < 18 && r.right > lastEmojiRight) lastEmojiRight = r.right;
    emojis.push({
      idx,
      label,
      alt,
      title,
      x: +(r.x + r.width / 2).toFixed(1),
      y: cy
    });
  });

  let toggleButton = null;
  const tog = pop.querySelector('[class*="toggleButton"], [class*="ToggleButton"], [aria-label*="更多表情"], [aria-label*="展开"]');
  if (tog && isVis(tog, 6, 6)) {
    const tr = tog.getBoundingClientRect();
    toggleButton = { x: +(tr.x + tr.width / 2).toFixed(1), y: +(tr.y + tr.height / 2).toFixed(1) };
  } else if (lastEmojiRowY !== null) {
    // Structural fallback: small icon button sitting on the same horizontal row right of collapsed emojis
    const rowBtns = Array.from(pop.querySelectorAll('button, [role="button"], span, div')).filter(el => {
      if (!isVis(el, 10, 10)) return false;
      if (el.querySelector("img")) return false;
      if (!el.querySelector("svg") && el.tagName !== "SVG") return false;
      const r = el.getBoundingClientRect();
      const cy = r.y + r.height / 2;
      return r.width <= 44 && r.height <= 44 && Math.abs(cy - lastEmojiRowY) <= 16 && r.left >= lastEmojiRight - 4;
    });
    if (rowBtns.length) {
      rowBtns.sort((a, b) => a.getBoundingClientRect().width - b.getBoundingClientRect().width);
      const tr = rowBtns[0].getBoundingClientRect();
      toggleButton = { x: +(tr.x + tr.width / 2).toFixed(1), y: +(tr.y + tr.height / 2).toFixed(1) };
    }
  }
  return { buttons, emojis, toggle_button: toggleButton };
})"""
)

_CHECK_POST_REACT_JS = (
    "(function(args) {\n  \"use strict\";\n"
    + _FIND_CONTEXT_MENU_HELPER
    + """
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  const pop = findMenuPopover();
  const menuOpen = Boolean(pop);
  const box = document.querySelector('[' + attr + '="' + nonce.replace(/"/g, "") + '"]');
  if (!box) {
    return {
      menu_open: menuOpen,
      has_reaction_badge: false,
      badge_count: 0,
      badge_text: ""
    };
  }
  const BADGE_SEL = '[class*="property"], [class*="Property"], [class*="reaction"], [class*="Reaction"], [class*="emojiLike"], [class*="EmojiReply"]';
  const isBadgeVis = (el) => {
    if (!el) return false;
    if (pop && typeof pop.contains === "function" && pop.contains(el)) return false;
    try {
      const cs = typeof getComputedStyle === "function" ? getComputedStyle(el) : (el.style || {});
      if (cs.display === "none" || cs.visibility === "hidden") return false;
      const op = cs.opacity === "" || cs.opacity === undefined ? 1 : parseFloat(cs.opacity);
      if (!Number.isNaN(op) && op <= 0) return false;
    } catch (_) {}
    if (typeof el.getBoundingClientRect === "function") {
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return false;
    }
    return true;
  };
  let rawNodes = [];
  if (typeof box.querySelectorAll === "function") {
    rawNodes = Array.from(box.querySelectorAll(BADGE_SEL)).filter(isBadgeVis);
  } else if (typeof box.querySelector === "function") {
    const one = box.querySelector(BADGE_SEL);
    if (one && isBadgeVis(one)) rawNodes = [one];
  }
  if (!rawNodes.length) {
    return {
      menu_open: menuOpen,
      has_reaction_badge: false,
      badge_count: 0,
      badge_text: ""
    };
  }
  const roots = rawNodes.filter(n => !rawNodes.some(other => other !== n && typeof other.contains === "function" && other.contains(n)));
  const leaves = rawNodes.filter(n => !rawNodes.some(other => other !== n && typeof n.contains === "function" && n.contains(other)));

  const parts = [];
  let imgCount = 0;
  let numSum = 0;
  for (const root of roots) {
    const imgs = [];
    if (root.tagName === "IMG") {
      imgs.push(root);
    } else if (typeof root.querySelectorAll === "function") {
      for (const img of Array.from(root.querySelectorAll("img"))) {
        if (isBadgeVis(img)) imgs.push(img);
      }
    }
    imgCount += imgs.length;

    const imgLabels = [];
    for (const img of imgs) {
      const lbl = String(
        (typeof img.getAttribute === "function" && (img.getAttribute("title") || img.getAttribute("alt") || img.getAttribute("aria-label"))) ||
        img.title ||
        img.alt ||
        ""
      ).trim();
      if (lbl) {
        imgLabels.push(lbl);
      } else {
        const src = String((typeof img.getAttribute === "function" && img.getAttribute("src")) || img.src || "")
          .split("?")[0]
          .split("/")
          .pop() || "img";
        imgLabels.push("[img:" + src.slice(-32) + "]");
      }
    }

    const txt = String(root.innerText !== undefined ? root.innerText : (root.textContent || "")).replace(/\\s+/g, " ").trim();
    if (typeof root.querySelectorAll === "function") {
      const textLeaves = Array.from(root.querySelectorAll("*")).filter(n => {
        if (!isBadgeVis(n)) return false;
        if (n.children && n.children.length > 0) return false;
        const nt = String(n.innerText !== undefined ? n.innerText : (n.textContent || "")).trim();
        return /^[1-9]\\d{0,3}$/.test(nt);
      });
      for (const tn of textLeaves) {
        numSum += parseInt(String(tn.innerText !== undefined ? tn.innerText : (tn.textContent || "")).trim(), 10) || 0;
      }
    } else if (/^[1-9]\\d{0,3}$/.test(txt)) {
      numSum += parseInt(txt, 10) || 0;
    }

    const pieceParts = [];
    for (const lbl of imgLabels) {
      if (!txt || !txt.includes(lbl)) pieceParts.push(lbl);
    }
    if (txt) pieceParts.push(txt);
    const piece = pieceParts.join(" ").trim();
    if (piece) parts.push(piece);
  }

  const badgeCount = Math.max(roots.length, leaves.length, imgCount, numSum);
  const badgeText = parts.join(" | ").slice(0, 200);
  return {
    menu_open: menuOpen,
    has_reaction_badge: badgeCount > 0,
    badge_count: badgeCount,
    badge_text: badgeText
  };
})"""
)

_FIND_RECALL_CONFIRM_JS = """(function() {
  "use strict";
  const modals = Array.from(document.querySelectorAll('[role="dialog"], .semi-modal, [class*="modal"], [class*="Modal"]'));
  for (const m of modals) {
    const mr = m.getBoundingClientRect();
    if (mr.width < 100 || mr.height < 60) continue;
    if (!/撤回/.test(m.innerText || "")) continue;
    const btns = Array.from(m.querySelectorAll('button, [role="button"]'));
    const okBtn = btns.find(b => /^(确定|确认|撤回)$/.test(String(b.innerText || "").trim()));
    if (okBtn) {
      const r = okBtn.getBoundingClientRect();
      if (r.width > 10 && r.height > 10) {
        return { x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1) };
      }
    }
  }
  return null;
})"""

_CHECK_RECALL_NOTICE_JS = """(function() {
  "use strict";
  const NOTICE_RE = /撤回了一条消息/g;
  const anchors = Array.from(document.querySelectorAll('[data-e2e="msg-item-content"]'));
  let root = null;
  if (anchors.length) {
    let cur = anchors[0].parentElement;
    for (let d = 0; d < 8 && cur && cur !== document.body; d++, cur = cur.parentElement) {
      const cs = getComputedStyle(cur);
      if (/(auto|scroll|overlay)/.test(String(cs.overflowY || "")) || String(cs.flexDirection || "").includes("column-reverse")) {
        if (typeof cur.querySelectorAll !== "function" || cur.querySelectorAll('[data-e2e="msg-item-content"]').length === anchors.length) {
          root = cur;
          break;
        }
      }
    }
    if (!root) root = anchors[0].parentElement;
  }
  if (!root) {
    root = document.querySelector('.messageMessageListlist, [class*="MessageList"], [class*="messageList"]') || document.body;
  }
  if (!root) {
    return { recall_notice_count: 0, has_recall_notice: false };
  }
  let count = 0;
  const rawText = String(root.innerText || root.textContent || "");
  if (root === document.body && typeof root.querySelectorAll === "function") {
    const allEls = Array.from(root.querySelectorAll("div, span, p, li")).filter((el) => {
      if (el.closest && el.closest('[data-e2e="conversation-item"]')) return false;
      return /撤回了一条消息/.test(String(el.innerText || el.textContent || ""));
    });
    const minimal = allEls.filter((el) => !allEls.some((other) => other !== el && el.contains && el.contains(other)));
    if (minimal.length > 0) {
      count = minimal.length;
    } else {
      const matches = rawText.match(NOTICE_RE);
      count = matches ? matches.length : 0;
    }
  } else {
    const matches = rawText.match(NOTICE_RE);
    count = matches ? matches.length : 0;
  }
  return {
    recall_notice_count: count,
    has_recall_notice: count > 0
  };
})"""

_REACT_REJECT_TOAST_RE = re.compile(
    r"回应失败|表态失败|点赞失败|操作失败|无法回应|不能回应|不可回应|"
    r"不支持(?:表情)?回应|暂不支持(?:表情)?回应|消息已撤回|消息不存在",
    re.IGNORECASE,
)

_RECALL_REJECT_TOAST_RE = re.compile(
    r"超过\s*\d+\s*分钟.*撤回|"
    r"(?:已超时|超时).*(?:无法|不能|不可).*撤回|"
    r"撤回失败|无法撤回|不能撤回|不可撤回|不支持撤回|暂不支持撤回|"
    r"该消息.*(?:无法|不能)撤回|撤回超时",
    re.IGNORECASE,
)


def _normalize_react_badge_probe(raw: Any) -> Dict[str, Any]:
    """Normalize `_CHECK_POST_REACT_JS` probe results (backward compatible with minimal dicts)."""
    if not isinstance(raw, dict):
        return {
            "ok": False,
            "menu_open": False,
            "has_reaction_badge": False,
            "badge_count": 0,
            "badge_text": "",
        }
    has_badge = bool(raw.get("has_reaction_badge"))
    raw_cnt = raw.get("badge_count")
    if raw_cnt is not None and not isinstance(raw_cnt, bool):
        try:
            cnt = max(0, int(raw_cnt))
        except (TypeError, ValueError):
            cnt = 1 if has_badge else 0
    else:
        cnt = 1 if has_badge else 0
    text = str(raw.get("badge_text") or "").strip()
    return {
        "ok": True,
        "menu_open": bool(raw.get("menu_open")),
        "has_reaction_badge": has_badge,
        "badge_count": cnt,
        "badge_text": text,
    }


def _extract_react_xhrs_from_tap(tap: CDPNetworkTap) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Summarize captured `im_react` XHRs respecting `tap.finished`, `tap.failed_rids`, and `tap.records`.
    Excludes `Network.loadingFailed` and unfinished in-flight requests from `http_ok=True`,
    and detects explicit HTTP 4xx/5xx or JSON non-zero `status_code` rejections.
    """
    summary: List[Dict[str, Any]] = []
    seen_rids = set()
    finished_rids = getattr(tap, "finished", None) or set()
    failed_rids = getattr(tap, "failed_rids", None) or set()
    has_completed_http_200 = False
    rejected = False
    reject_reason = ""
    captcha_or_auth = False
    rate_limited = False

    for rec in tap.records.get("im_react", ()):
        rid = rec.get("request_id")
        if rid:
            seen_rids.add(rid)
        u = str(rec.get("url") or "")
        short_url = u.split("?")[0][-70:]
        http_status = int(rec.get("http_status") or 0)
        is_failed = bool(rid and rid in failed_rids)
        is_completed = (not is_failed) and (
            bool(rec.get("finished")) or (bool(rid) and rid in finished_rids)
        )
        if is_failed:
            summary.append({"status": http_status or None, "url": short_url, "failed": True})
            continue

        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else None
        is_binary = bool(rec.get("is_binary"))
        parsed = endpoints.parse_im_send_response(http_status, payload, is_binary=is_binary)
        sc = parsed.get("status_code")
        smsg = str(parsed.get("status_msg") or "").strip()

        if not is_completed:
            summary.append({"status": http_status or None, "url": short_url, "in_flight": True})
            if http_status >= 400:
                rejected = True
                reject_reason = reject_reason or f"react_rejected_http_{http_status}"
            continue

        item: Dict[str, Any] = {"status": http_status or None, "url": short_url}
        if sc is not None and not is_binary:
            item["status_code"] = sc
        if smsg:
            item["status_msg"] = smsg[:100]
        summary.append(item)

        if http_status >= 400:
            rejected = True
            reject_reason = reject_reason or f"react_rejected_http_{http_status}"
        elif sc is not None and sc != 0:
            tr = safety.translate_douyin_error(sc, status_msg=smsg, action="chat_react")
            if sc in safety.AUTH_ERROR_CODES or tr.get("pause_for_human"):
                captcha_or_auth = True
            else:
                rejected = True
                reject_reason = reject_reason or f"react_rejected_code_{sc}"
            if (
                sc in safety.RATE_LIMIT_ERROR_CODES
                or tr.get("error_category") == "rate_limited"
                or (smsg and safety.RATE_LIMIT_MSG_RE.search(smsg))
            ):
                rate_limited = True
        elif parsed.get("http_ok"):
            has_completed_http_200 = True

    for rid, meta in tap.pending.items():
        if rid in seen_rids:
            continue
        route = str(meta.get("route") or "")
        if route and route != "im_react":
            continue
        u = str(meta.get("url") or "")
        if not u:
            continue
        seen_rids.add(rid)
        short_url = u.split("?")[0][-70:]
        http_status = int(meta.get("status") or 0)
        if rid in failed_rids:
            summary.append({"status": http_status or None, "url": short_url, "failed": True})
            continue
        if rid not in finished_rids:
            summary.append({"status": http_status or None, "url": short_url, "in_flight": True})
            if http_status >= 400:
                rejected = True
                reject_reason = reject_reason or f"react_rejected_http_{http_status}"
            continue
        summary.append({"status": http_status or None, "url": short_url})
        if http_status >= 400:
            rejected = True
            reject_reason = reject_reason or f"react_rejected_http_{http_status}"
        elif http_status == 200:
            has_completed_http_200 = True

    for fail in tap.failures.get("im_react", ()):
        rid = fail.get("request_id")
        if rid and rid in seen_rids:
            continue
        if rid:
            seen_rids.add(rid)
        u = str(fail.get("url") or "")
        if u:
            summary.append({
                "status": None,
                "url": u.split("?")[0][-70:],
                "failed": True,
                "error_text": str(fail.get("error_text") or "")[:80],
            })

    if rejected or captcha_or_auth:
        http_ok: Optional[bool] = False
    elif has_completed_http_200:
        http_ok = True
    elif summary:
        http_ok = False
    else:
        http_ok = None

    return summary, {
        "http_ok": http_ok,
        "rejected": rejected,
        "reject_reason": reject_reason,
        "captcha_or_auth": captcha_or_auth,
        "rate_limited": rate_limited,
    }

_IM_RECALL_URL_RE = re.compile(r"(?:recall|message/recall|/im/|im_api)", re.IGNORECASE)
_IM_RECALL_EXCLUDE_RE = re.compile(
    r"(?:spotlight/relation|web_shorten|qrcode/info|/im/v\d+/user/|/im/user/"
    r"|/conversation/list|/message/list|/get_by_user|read_receipt|mark_read"
    r"|\.(?:js|css|png|jpg|jpeg|webp|gif|svg|woff2?|ico)(?:\?|$))",
    re.IGNORECASE,
)


def _probe_recall_notice(cdp: Any) -> Dict[str, Any]:
    """Probe recall notice count and presence inside the open message list container."""
    try:
        res = call_js_fn(cdp, _CHECK_RECALL_NOTICE_JS)
    except Exception:
        res = None
    if isinstance(res, dict):
        raw_cnt = res.get("recall_notice_count")
        try:
            cnt = max(0, int(raw_cnt)) if raw_cnt is not None else (1 if res.get("has_recall_notice") else 0)
        except (TypeError, ValueError):
            cnt = 1 if res.get("has_recall_notice") else 0
        has_notice = bool(res.get("has_recall_notice")) if "has_recall_notice" in res else (cnt > 0)
        return {"ok": True, "recall_notice_count": cnt, "has_recall_notice": has_notice}
    if isinstance(res, bool):
        return {"ok": True, "recall_notice_count": 1 if res else 0, "has_recall_notice": res}
    if isinstance(res, int):
        cnt = max(0, res)
        return {"ok": True, "recall_notice_count": cnt, "has_recall_notice": cnt > 0}
    return {"ok": False, "recall_notice_count": 0, "has_recall_notice": False}


def _is_msg_recalled(msg: Dict[str, Any], orig_target_text: str = "") -> bool:
    """Return True iff a collected message entry is explicitly marked recalled or replaced by a recall notice."""
    if not isinstance(msg, dict):
        return False
    if msg.get("is_recalled") is True:
        return True
    txt = str(msg.get("text") or "").strip()
    if "撤回了一条消息" in txt and "撤回了一条消息" not in str(orig_target_text or ""):
        return True
    return False


def _extract_recall_xhrs_from_tap(tap: CDPNetworkTap) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Summarize captured recall XHRs and detect explicit server-side rejection (4xx or non-zero status_code)."""
    summary: List[Dict[str, Any]] = []
    seen_rids = set()
    failed_rids = getattr(tap, "failed_rids", None) or set()
    rejected = False
    reject_reason = ""
    captcha_or_auth = False
    rate_limited = False

    for rec in tap.records.get("im_recall", ()):
        rid = rec.get("request_id")
        if rid:
            seen_rids.add(rid)
        if rid and rid in failed_rids:
            continue
        u = str(rec.get("url") or "")
        short_url = u.split("?")[0][-70:]
        http_status = int(rec.get("http_status") or 0)
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else None
        is_binary = bool(rec.get("is_binary"))
        parsed = endpoints.parse_im_send_response(http_status, payload, is_binary=is_binary)
        sc = parsed.get("status_code")
        smsg = str(parsed.get("status_msg") or "").strip()
        item: Dict[str, Any] = {"status": http_status, "url": short_url}
        if sc is not None and not is_binary:
            item["status_code"] = sc
        if smsg:
            item["status_msg"] = smsg[:100]
        summary.append(item)

        if 400 <= http_status < 500:
            rejected = True
            reject_reason = reject_reason or f"recall_rejected_http_{http_status}"
        elif sc is not None and sc != 0:
            if sc in safety.AUTH_ERROR_CODES:
                captcha_or_auth = True
            else:
                rejected = True
                reject_reason = reject_reason or f"recall_rejected_code_{sc}"
            if sc in safety.RATE_LIMIT_ERROR_CODES or (smsg and safety.RATE_LIMIT_MSG_RE.search(smsg)):
                rate_limited = True
            if smsg:
                tr = safety.translate_douyin_error(sc, status_msg=smsg, action="chat_recall")
                if tr.get("pause_for_human"):
                    captcha_or_auth = True
                if tr.get("error_category") == "rate_limited":
                    rate_limited = True

    for rid, meta in tap.pending.items():
        if rid in seen_rids or rid in failed_rids:
            continue
        u = str(meta.get("url") or "")
        if not u:
            continue
        http_status = int(meta.get("status") or 0)
        summary.append({"status": http_status or None, "url": u.split("?")[0][-70:]})
        if 400 <= http_status < 500:
            rejected = True
            reject_reason = reject_reason or f"recall_rejected_http_{http_status}"

    return summary, {
        "rejected": rejected,
        "reject_reason": reject_reason,
        "captcha_or_auth": captcha_or_auth,
        "rate_limited": rate_limited,
    }


def _probe_message_list_metrics(cdp: Any) -> Optional[Dict[str, Any]]:
    """Probe current message list metrics & scroll center via chat_probe.js (zero CSS Modules lock)."""
    res = call_js_file(cdp, "chat_probe.js", args={"action": "messages", "limit": 200})
    if not isinstance(res, dict) or not res.get("ok"):
        return None
    # Support mocked shapes that already supply boxes/px/py
    boxes = int(res.get("total_dom_boxes") if res.get("total_dom_boxes") is not None else (res.get("boxes") or 0))
    tail_msg = res.get("tail_msg") if isinstance(res.get("tail_msg"), dict) else {}
    latest_id = str(
        res.get("latest_msg_id")
        or tail_msg.get("server_id")
        or tail_msg.get("msg_id")
        or tail_msg.get("client_id")
        or ""
    )
    px = res.get("px")
    py = res.get("py")
    if px is None or py is None:
        items = res.get("items") or []
        if items and isinstance(items[0], dict) and isinstance(items[0].get("center"), dict):
            px = items[0]["center"].get("x")
            py = items[0]["center"].get("y")
        if px is None or py is None:
            center_probe = call_js_fn(cdp, _PROBE_MSG_LIST_CENTER_JS) or {}
            px = center_probe.get("px", 640.0)
            py = center_probe.get("py", 320.0)
    return {
        "ok": True,
        "boxes": boxes,
        "latest_msg_id": latest_id,
        "scroll_top": int(res.get("scroll_top") or 0),
        "scroll_height": int(res.get("scroll_height") or 0),
        "client_height": int(res.get("client_height") or 0),
        "is_column_reverse": bool(res.get("is_column_reverse", True)),
        "px": float(px),
        "py": float(py),
        "title": str(res.get("title") or "").strip(),
        "tail_msg_key": str(res.get("tail_msg_key") or ""),
        "self_count": int(res.get("self_count") or 0),
        "error_icon_count": int(res.get("error_icon_count") or 0),
        "tail_msg": tail_msg,
    }


def collect_chat_messages(cdp: Any, chat_name: str, limit: int = 15) -> Dict[str, Any]:
    """
    Read structured messages from the currently open conversation (chronological: oldest -> newest)
    using `chat_probe.js` (native `[data-e2e="msg-item-content"]` + `m.isFromMe`).
    """
    fetch_limit = max(int(limit), 50)
    raw = call_js_file(cdp, "chat_probe.js", args={"action": "messages", "limit": fetch_limit})
    if not isinstance(raw, dict) or not raw.get("ok"):
        return raw if isinstance(raw, dict) else {"ok": False, "error": "collect_messages_failed"}

    raw_items = list(raw.get("items") or [])
    # resolve_chat_messages expects newest-first order (matching column-reverse boxes[0] == newest).
    if raw.get("is_column_reverse") is False:
        raw_items.reverse()

    resolved = resolve_chat_messages(
        raw_items=raw_items,
        chat_name=chat_name,
        is_group=bool(raw.get("is_group")),
        limit=limit,
        member_map=raw.get("member_map") if isinstance(raw.get("member_map"), dict) else None,
    )

    return {
        "ok": True,
        "chat": chat_name,
        "title": raw.get("title") or chat_name,
        "is_group": bool(resolved["is_group"]),
        "degraded": bool(raw.get("degraded", False)),
        "degraded_via": raw.get("degraded_via"),
        "total_dom_boxes": int(raw.get("total_dom_boxes") or len(resolved["messages"])),
        "count": len(resolved["messages"]),
        "shared_works": resolved["shared_works"],
        "messages": resolved["messages"],
    }


def scroll_chat_history_up(
    cdp: Any,
    steps: int = 1,
    chat_name: str = "",
    limit: Optional[int] = None,
    wait_per_step: float = 1.6,
) -> Dict[str, Any]:
    """
    Scroll the open conversation's message list upward using inertial wheel events to load older history,
    respecting flex-direction: column-reverse scrollTop behavior and waiting for total_dom_boxes to grow.
    """
    req_steps = clamp_scroll_up_steps(steps, max_steps=MAX_SCROLL_UP_STEPS)
    initial = _probe_message_list_metrics(cdp)
    if not initial or not initial.get("ok"):
        d = diag.capture_failure_diag(cdp, "chat_message_list_not_found", hint={"chat": chat_name})
        return {"ok": False, "error": "message_list_not_found", "scroll_up_steps": 0, "loaded_more": False, **d}

    boxes_before = int(initial.get("boxes") or 0)
    cur_metrics = initial
    actual_steps = 0
    reached_top = False
    consecutive_no_growth = 0

    for _ in range(req_steps):
        prev_boxes = int(cur_metrics.get("boxes") or 0)
        prev_top = float(cur_metrics.get("scroll_top") or 0)
        step_px = max(360, int((cur_metrics.get("client_height") or 480) * 0.85))

        # Negative mouseWheel deltaY always scrolls visually UP toward older messages
        _dispatch_inertial_wheel(cdp, cur_metrics["px"], cur_metrics["py"], delta_y=-step_px)
        actual_steps += 1

        dl = time.time() + max(0.4, float(wait_per_step))
        after = cur_metrics
        while time.time() < dl:
            time.sleep(0.18)
            probe = _probe_message_list_metrics(cdp)
            if not probe:
                break
            after = probe
            if int(after.get("boxes") or 0) > prev_boxes:
                time.sleep(0.22)
                after = _probe_message_list_metrics(cdp) or after
                break

        prog = evaluate_scroll_up_progress(
            boxes_before=prev_boxes,
            boxes_after=int(after.get("boxes") or 0),
            top_before=prev_top,
            top_after=float(after.get("scroll_top") or 0),
            scroll_height_after=float(after.get("scroll_height") or 0),
            client_height_after=float(after.get("client_height") or 0),
            is_column_reverse=bool(after.get("is_column_reverse", True)),
        )
        cur_metrics = after

        if prog["loaded_more"]:
            consecutive_no_growth = 0
        else:
            consecutive_no_growth += 1
            if prog["at_top_edge"] and consecutive_no_growth >= 2:
                reached_top = True
                break
            if not prog["moved"] and consecutive_no_growth >= 2:
                reached_top = True
                break

    boxes_after = int(cur_metrics.get("boxes") or boxes_before)
    effective_chat = chat_name or str(cur_metrics.get("title") or "")
    effective_limit = int(limit) if limit is not None else max(15, boxes_after)
    collected = collect_chat_messages(cdp, effective_chat, limit=effective_limit)
    if not collected.get("ok"):
        return {
            "ok": False,
            "error": collected.get("error") or "collect_messages_failed",
            "scroll_up_steps": actual_steps,
            "requested_steps": req_steps,
            "boxes_before": boxes_before,
            "boxes_after": boxes_after,
            "loaded_more": boxes_after > boxes_before,
            "reached_top": reached_top,
        }

    collected["scroll_up_steps"] = actual_steps
    collected["requested_steps"] = req_steps
    collected["boxes_before"] = boxes_before
    collected["boxes_after"] = boxes_after
    collected["loaded_more"] = boxes_after > boxes_before
    collected["reached_top"] = reached_top
    return collected


# ---------------------------------------------------------------------------
# Message Context Menu Actions (chat-react & chat-recall)
# ---------------------------------------------------------------------------

def _probe_context_menu_state(cdp: Any) -> Dict[str, Any]:
    """Check if the message context menu popover is visible and compute a safe neutral outside point."""
    try:
        res = call_js_fn(cdp, _PROBE_CONTEXT_MENU_STATE_JS)
        if isinstance(res, dict):
            return res
    except Exception:
        pass
    return {"open": False, "neutral_pt": None}


def _is_context_menu_open(cdp: Any) -> bool:
    return bool(_probe_context_menu_state(cdp).get("open"))


def dismiss_context_menu(cdp: Any) -> bool:
    """
    Dismiss any open message context menu reliably:
      1. Send Escape and verify closure.
      2. If still visible (e.g. expanded emoji picker or unfocused window), left-click a safe
         neutral point outside the menu and re-verify closure.
    """
    try:
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
        time.sleep(0.03)
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
        time.sleep(0.12)
        st = _probe_context_menu_state(cdp)
        if not st.get("open"):
            return True

        pt = st.get("neutral_pt")
        if isinstance(pt, dict) and pt.get("x") is not None and pt.get("y") is not None:
            nx, ny = float(pt["x"]), float(pt["y"])
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": nx, "y": ny})
            time.sleep(0.03)
            cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": nx, "y": ny, "button": "left", "clickCount": 1})
            time.sleep(0.03)
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": nx, "y": ny, "button": "left", "clickCount": 1})
            time.sleep(0.14)
        return not _is_context_menu_open(cdp)
    except Exception:
        return False


def _read_open_context_menu(cdp: Any) -> Optional[Dict[str, Any]]:
    """Read action buttons, quick-reply emoji cells, and expand toggle inside the open context menu."""
    res = call_js_fn(cdp, _READ_CONTEXT_MENU_JS)
    return res if isinstance(res, dict) else None


def _tag_message_box(cdp: Any, box_idx: int) -> Optional[str]:
    nonce = interact.make_target_nonce()
    ok = call_js_fn(
        cdp,
        _TAG_MSG_BOX_JS,
        args={"box_idx": int(box_idx), "attr": config.TARGET_TAG_ATTR, "nonce": nonce},
    )
    return nonce if ok else None


def open_message_context_menu(cdp: Any, box_idx: int) -> Dict[str, Any]:
    """
    Tag the target message box (anchored on [data-e2e="msg-item-content"]), scroll its bubble into safe center,
    right-click it, and read menu action buttons & emoji reactions.
    Caller MUST call interact.clear_element_tag(cdp, res.get('nonce')) in a finally block.
    """
    if _is_context_menu_open(cdp):
        dismiss_context_menu(cdp)

    nonce = _tag_message_box(cdp, int(box_idx))
    if not nonce:
        d = diag.capture_failure_diag(cdp, "target_message_box_disappeared", hint={"box_idx": int(box_idx)})
        return {"ok": False, "error": "target_message_box_disappeared", "nonce": None, **d}

    scrolled = call_js_fn(
        cdp,
        _SCROLL_TAGGED_MSG_JS,
        args={"attr": config.TARGET_TAG_ATTR, "nonce": nonce},
    )
    if not scrolled:
        interact.clear_element_tag(cdp, nonce)
        return {"ok": False, "error": "target_message_scroll_failed", "nonce": None}
    time.sleep(0.28)

    area_pt = call_js_fn(
        cdp,
        _MEASURE_TAGGED_MSG_JS,
        args={"attr": config.TARGET_TAG_ATTR, "nonce": nonce},
    )
    if not isinstance(area_pt, dict) or area_pt.get("x") is None:
        d = diag.capture_failure_diag(cdp, "target_message_area_not_visible", hint={"box_idx": int(box_idx)})
        interact.clear_element_tag(cdp, nonce)
        return {"ok": False, "error": "target_message_area_not_visible", "nonce": None, **d}

    cdp.bring_to_front()
    time.sleep(0.06)
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": area_pt["x"], "y": area_pt["y"]})
    time.sleep(0.05)
    cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": area_pt["x"], "y": area_pt["y"], "button": "right", "clickCount": 1})
    time.sleep(0.04)
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": area_pt["x"], "y": area_pt["y"], "button": "right", "clickCount": 1})

    menu = None
    dl = time.time() + 1.8
    while time.time() < dl:
        time.sleep(0.10)
        menu = _read_open_context_menu(cdp)
        if menu and (menu.get("buttons") or menu.get("emojis")):
            break

    if not menu:
        d = diag.capture_failure_diag(cdp, "message_context_menu_not_found", hint={"box_idx": int(box_idx)})
        dismiss_context_menu(cdp)
        interact.clear_element_tag(cdp, nonce)
        return {"ok": False, "error": "message_context_menu_not_found", "nonce": None, **d}

    return {
        "ok": True,
        "nonce": nonce,
        "buttons": menu.get("buttons") or [],
        "emojis": menu.get("emojis") or [],
        "toggle_button": menu.get("toggle_button"),
    }


def react_to_message_in_open_chat(
    cdp: Any,
    chat_name: str,
    target_query: str,
    emoji_query: str,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """
    React with an emoji to a specific message via right-click context menu (expanding full picker if needed).
    Default dry_run=True verifies target & emoji availability and dismisses cleanly with Escape.
    Live verification requires the context menu to close AND either a genuine reaction badge delta vs
    pre-click baseline OR a completed, non-failed, non-rejected HTTP 200 XHR (`http_ok is True`).
    """
    collected = collect_chat_messages(cdp, chat_name, limit=30)
    if not isinstance(collected, dict) or not collected.get("ok"):
        return {
            "ok": False,
            "dispatched": False,
            "reacted": False,
            "verified": False,
            "error": (collected.get("error") if isinstance(collected, dict) else None) or "cannot_read_messages",
        }

    target = select_quote_message_candidate(collected["messages"], target_query)
    if not target:
        return {
            "ok": False,
            "dispatched": False,
            "reacted": False,
            "verified": False,
            "error": f"react_target_not_found:{target_query}",
            "checked_messages": len(collected["messages"]),
        }

    target_mid = str(target.get("msg_id") or "").strip()

    menu = open_message_context_menu(cdp, int(target["box_idx"]))
    if not menu.get("ok"):
        out = {
            "ok": False,
            "dispatched": False,
            "reacted": False,
            "verified": False,
            "error": menu.get("error") or "context_menu_failed",
            "target": target,
            "target_mid": target_mid,
            "target_msg_id": target_mid,
        }
        for k in ("diag_screenshot", "diag_bytes", "diag_hint"):
            if k in menu:
                out[k] = menu[k]
        return out

    nonce = menu.get("nonce")
    try:
        emojis = menu.get("emojis") or []
        button_labels = [b["label"] for b in (menu.get("buttons") or [])]
        toggle_btn = menu.get("toggle_button")
        expanded_picker = False

        if not emojis and not toggle_btn:
            dismiss_context_menu(cdp)
            return {
                "ok": False,
                "supported": False,
                "dispatched": False,
                "reacted": False,
                "verified": False,
                "error": "chat_emoji_reaction_not_supported_in_menu",
                "available_menu_items": button_labels,
                "target_mid": target_mid,
                "target_msg_id": target_mid,
                "target_sender": target.get("sender") or "",
            }

        picked = select_emoji_reaction_candidate(emojis, emoji_query)
        if not picked and toggle_btn:
            click_point(cdp, toggle_btn["x"], toggle_btn["y"], human=True)
            time.sleep(0.30)
            expanded_menu = _read_open_context_menu(cdp) or {}
            if expanded_menu.get("emojis"):
                emojis = expanded_menu["emojis"]
                expanded_picker = True
                picked = select_emoji_reaction_candidate(emojis, emoji_query)

        if not picked:
            dismiss_context_menu(cdp)
            return {
                "ok": False,
                "supported": True,
                "dispatched": False,
                "reacted": False,
                "verified": False,
                "expanded_picker": expanded_picker,
                "error": f"emoji_reaction_not_found:{emoji_query}",
                "available_emojis": [e.get("label") or e.get("alt") or e.get("title") for e in emojis[:40]],
                "target_mid": target_mid,
                "target_msg_id": target_mid,
            }

        if dry_run:
            dismiss_context_menu(cdp)
            return {
                "ok": True,
                "supported": True,
                "dry_run": True,
                "dispatched": False,
                "reacted": False,
                "expanded_picker": expanded_picker,
                "target_mid": target_mid,
                "target_msg_id": target_mid,
                "target_sender": target.get("sender") or "",
                "matched_emoji": picked.get("label") or picked.get("alt") or emoji_query,
                "available_emojis": [e.get("label") or e.get("alt") or e.get("title") for e in emojis[:20]],
            }

        # Pre-click baseline: capture reaction badge state on the target message BEFORE clicking emoji
        before_raw = call_js_fn(
            cdp,
            _CHECK_POST_REACT_JS,
            args={"attr": config.TARGET_TAG_ATTR, "nonce": nonce or ""},
        )
        badge_before = _normalize_react_badge_probe(before_raw)

        tap = CDPNetworkTap(
            routes={"im_react": r"(?:property|reaction|emoji|/im/|im_api)"},
            submit_routes=("im_react",),
            immediate_fetch=True,
        )
        try:
            tap.enable(cdp)
            if hasattr(cdp, "events") and isinstance(cdp.events, list):
                cdp.events.clear()
        except Exception:
            pass

        click_point(cdp, picked["x"], picked["y"], human=True)

        toast_text = ""
        explicit_reject = False
        reject_reason = ""
        captcha_or_auth = False
        rate_limited = False
        post = _normalize_react_badge_probe(None)
        badge_delta = False
        http_ok: Optional[bool] = None
        react_xhrs: List[Dict[str, Any]] = []
        verified = False

        dl = time.time() + 1.8
        polls = 0
        max_polls = 6
        while True:
            polls += 1
            cdp.pump_events(0.35)
            drain_network_tap(tap, cdp)

            seen_toast = safety.capture_visible_toast(cdp)
            if seen_toast:
                toast_text = seen_toast
                toast_cls = errors.classify_toast(toast_text, domain="chat")
                if toast_cls.get("pause_for_human"):
                    captcha_or_auth = True
                elif toast_cls.get("is_definite_failure") or _REACT_REJECT_TOAST_RE.search(toast_text):
                    explicit_reject = True
                    reject_reason = reject_reason or f"react_rejected_toast:{toast_text[:80]}"
                if toast_cls.get("is_rate_limited") or safety.RATE_LIMIT_MSG_RE.search(toast_text):
                    rate_limited = True
                    if not captcha_or_auth:
                        explicit_reject = True
                        reject_reason = reject_reason or f"react_rejected_rate_limit:{toast_text[:80]}"

            react_xhrs, xhr_info = _extract_react_xhrs_from_tap(tap)
            http_ok = xhr_info["http_ok"]
            if xhr_info["captcha_or_auth"]:
                captcha_or_auth = True
            if xhr_info["rate_limited"]:
                rate_limited = True
            if xhr_info["rejected"] and not captcha_or_auth:
                explicit_reject = True
                reject_reason = reject_reason or xhr_info["reject_reason"]

            post_raw = call_js_fn(
                cdp,
                _CHECK_POST_REACT_JS,
                args={"attr": config.TARGET_TAG_ATTR, "nonce": nonce or ""},
            )
            post = _normalize_react_badge_probe(post_raw)

            badge_delta = bool(
                badge_before["ok"]
                and post["ok"]
                and (
                    (post["badge_count"] > badge_before["badge_count"])
                    or (not badge_before["has_reaction_badge"] and post["has_reaction_badge"])
                    or (
                        post["has_reaction_badge"]
                        and post["badge_count"] >= badge_before["badge_count"]
                        and post["badge_text"] != badge_before["badge_text"]
                    )
                )
            )
            verified = bool(
                (not captcha_or_auth)
                and (not explicit_reject)
                and (not post["menu_open"])
                and (badge_delta or http_ok is True)
            )
            if verified or captcha_or_auth or explicit_reject or time.time() >= dl or polls >= max_polls:
                break

        res_out: Dict[str, Any] = {
            "ok": bool(verified),
            "supported": True,
            "dry_run": False,
            "dispatched": True,
            "reacted": bool(verified),
            "verified": bool(verified),
            "rejected": bool(explicit_reject and not verified),
            "reject_reason": reject_reason if (explicit_reject and not verified) else "",
            "captcha_or_auth": bool(captcha_or_auth and not verified),
            "rate_limited": bool(rate_limited and not verified),
            "toast_text": toast_text,
            "expanded_picker": expanded_picker,
            "target_mid": target_mid,
            "target_msg_id": target_mid,
            "target_sender": target.get("sender") or "",
            "matched_emoji": picked.get("label") or picked.get("alt") or emoji_query,
            "menu_open": bool(post["menu_open"]),
            "has_reaction_badge": bool(post["has_reaction_badge"]),
            "badge_before": {
                "has_reaction_badge": bool(badge_before["has_reaction_badge"]),
                "badge_count": int(badge_before["badge_count"]),
                "badge_text": str(badge_before["badge_text"]),
            },
            "badge_after": {
                "has_reaction_badge": bool(post["has_reaction_badge"]),
                "badge_count": int(post["badge_count"]),
                "badge_text": str(post["badge_text"]),
            },
            "badge_count_before": int(badge_before["badge_count"]),
            "badge_count_after": int(post["badge_count"]),
            "badge_delta": bool(badge_delta),
            "http_ok": http_ok,
            "react_xhrs": react_xhrs[:6],
        }
        if not verified:
            if captcha_or_auth:
                res_out["error"] = "react_captcha_or_auth"
            elif explicit_reject:
                res_out["error"] = reject_reason or "react_rejected"
            elif post["menu_open"]:
                res_out["error"] = "react_menu_still_open"
            else:
                res_out["error"] = "react_verify_unconfirmed"
        return res_out
    finally:
        if _is_context_menu_open(cdp):
            dismiss_context_menu(cdp)
        interact.clear_element_tag(cdp, nonce)


def recall_message_in_open_chat(
    cdp: Any,
    chat_name: str,
    target_query: str = "last_me",
    dry_run: bool = True,
) -> Dict[str, Any]:
    """
    Recall one of OUR OWN messages (is_from_me == True) via right-click -> "撤回".
    Hard-refuses recalling any message not sent by self BEFORE right-clicking.
    Post-click verification requires `collect_chat_messages` to succeed (`ok=True`) AND the target
    message to genuinely disappear or flip to recalled state; historical recall notices or transient
    read failures can NEVER produce a false-positive `recalled=True`.
    """
    collected = collect_chat_messages(cdp, chat_name, limit=30)
    if not isinstance(collected, dict) or not collected.get("ok"):
        return {
            "ok": False,
            "dispatched": False,
            "recalled": False,
            "error": (collected.get("error") if isinstance(collected, dict) else None) or "cannot_read_messages",
        }

    before_msgs = list(collected.get("messages") or [])
    target = select_quote_message_candidate(before_msgs, target_query)
    if not target:
        return {
            "ok": False,
            "dispatched": False,
            "recalled": False,
            "error": f"recall_target_not_found:{target_query}",
            "checked_messages": len(before_msgs),
        }

    target_mid = str(target.get("msg_id") or "").strip()
    target_text = str(target.get("text") or "").strip()
    target_kind = str(target.get("kind") or "text").strip()

    # STRICT OWNERSHIP GUARD: never recall another user's message
    if not target.get("is_from_me"):
        return {
            "ok": False,
            "dispatched": False,
            "recalled": False,
            "error": "cannot_recall_other_users_message",
            "target_mid": target_mid,
            "target_msg_id": target_mid,
            "target_sender": target.get("sender") or "",
            "is_from_me": False,
        }

    menu = open_message_context_menu(cdp, int(target["box_idx"]))
    if not menu.get("ok"):
        out = {
            "ok": False,
            "dispatched": False,
            "recalled": False,
            "error": menu.get("error") or "context_menu_failed",
            "target_mid": target_mid,
            "target_msg_id": target_mid,
        }
        for k in ("diag_screenshot", "diag_bytes", "diag_hint"):
            if k in menu:
                out[k] = menu[k]
        return out

    nonce = menu.get("nonce")
    try:
        buttons = menu.get("buttons") or []
        button_labels = [b["label"] for b in buttons]
        recall_btn = next((b for b in buttons if b["label"] == "撤回"), None)
        if not recall_btn:
            dismiss_context_menu(cdp)
            return {
                "ok": False,
                "dispatched": False,
                "recalled": False,
                "error": "recall_option_not_available_maybe_expired",
                "available_menu_items": button_labels,
                "target_mid": target_mid,
                "target_msg_id": target_mid,
                "target_text": target_text[:80],
            }

        if dry_run:
            dismiss_context_menu(cdp)
            return {
                "ok": True,
                "dry_run": True,
                "dispatched": False,
                "recalled": False,
                "recall_available": True,
                "available_menu_items": button_labels,
                "target_mid": target_mid,
                "target_msg_id": target_mid,
                "target_text": target_text[:80],
            }

        # Pre-click baseline: capture recall notice count & message fingerprint counts BEFORE clicking "撤回"
        notice_before_probe = _probe_recall_notice(cdp)
        recall_notice_count_before = int(notice_before_probe.get("recall_notice_count") or 0)
        before_same_text_count = (
            sum(
                1
                for m in before_msgs
                if m.get("is_from_me")
                and not _is_msg_recalled(m, target_text)
                and str(m.get("text") or "").strip() == target_text
            )
            if target_text
            else 0
        )
        before_self_kind_count = sum(
            1
            for m in before_msgs
            if m.get("is_from_me")
            and not _is_msg_recalled(m, target_text)
            and str(m.get("kind") or "text").strip() == target_kind
        )

        tap = CDPNetworkTap(
            routes={
                "im_recall": lambda u: bool(
                    _IM_RECALL_URL_RE.search(u) and not _IM_RECALL_EXCLUDE_RE.search(u)
                )
            },
            submit_routes=("im_recall",),
            immediate_fetch=True,
        )
        try:
            tap.enable(cdp)
            if hasattr(cdp, "events") and isinstance(cdp.events, list):
                cdp.events.clear()
        except Exception:
            pass

        click_point(cdp, recall_btn["x"], recall_btn["y"], human=True)

        # Handle optional confirmation dialog if Douyin asks to confirm recall
        time.sleep(0.35)
        confirm_pt = call_js_fn(cdp, _FIND_RECALL_CONFIRM_JS)
        confirm_clicked = False
        if isinstance(confirm_pt, dict) and confirm_pt.get("x") is not None:
            click_point(cdp, confirm_pt["x"], confirm_pt["y"], human=True)
            confirm_clicked = True

        removed = False
        recall_notice_count_after = recall_notice_count_before
        recall_notice_seen = bool(notice_before_probe.get("has_recall_notice"))
        notice_incremented = False
        toast_text = ""
        explicit_reject = False
        reject_reason = ""
        captcha_or_auth = False
        rate_limited = False
        any_read_ok = False
        last_still_there: Optional[bool] = None

        dl = time.time() + 3.0
        while True:
            cdp.pump_events(0.35)
            drain_network_tap(tap, cdp)

            seen_toast = safety.capture_visible_toast(cdp)
            if seen_toast:
                toast_text = seen_toast
                toast_cls = errors.classify_toast(toast_text, domain="chat")
                if toast_cls.get("pause_for_human"):
                    captcha_or_auth = True
                elif toast_cls.get("is_definite_failure") or _RECALL_REJECT_TOAST_RE.search(toast_text):
                    explicit_reject = True
                    reject_reason = f"recall_rejected_toast:{toast_text[:80]}"
                if toast_cls.get("is_rate_limited") or safety.RATE_LIMIT_MSG_RE.search(toast_text):
                    rate_limited = True
                    if not captcha_or_auth:
                        explicit_reject = True
                        reject_reason = reject_reason or f"recall_rejected_rate_limit:{toast_text[:80]}"

            _, xhr_info = _extract_recall_xhrs_from_tap(tap)
            if xhr_info["captcha_or_auth"]:
                captcha_or_auth = True
            if xhr_info["rate_limited"]:
                rate_limited = True
            if xhr_info["rejected"] and not captcha_or_auth:
                explicit_reject = True
                reject_reason = reject_reason or xhr_info["reject_reason"]

            after_col = collect_chat_messages(cdp, chat_name, limit=30)
            notice_probe = _probe_recall_notice(cdp)
            if notice_probe.get("ok"):
                recall_notice_count_after = int(notice_probe.get("recall_notice_count") or 0)
                recall_notice_seen = bool(notice_probe.get("has_recall_notice"))
                notice_incremented = recall_notice_count_after > recall_notice_count_before

            # CRITICAL: ONLY evaluate still_there when collect_chat_messages genuinely succeeded (ok is True).
            # NEVER treat a read failure as still_there=False, and NEVER let recall_notice_seen override still_there=True!
            if isinstance(after_col, dict) and after_col.get("ok") is True and isinstance(after_col.get("messages"), list):
                any_read_ok = True
                after_msgs = after_col["messages"]
                if target_mid:
                    still_there = any(
                        str(m.get("msg_id") or "").strip() == target_mid
                        and not _is_msg_recalled(m, target_text)
                        for m in after_msgs
                    )
                elif target_text:
                    after_same_text_count = sum(
                        1
                        for m in after_msgs
                        if m.get("is_from_me")
                        and not _is_msg_recalled(m, target_text)
                        and str(m.get("text") or "").strip() == target_text
                    )
                    still_there = not (before_same_text_count > 0 and after_same_text_count < before_same_text_count)
                else:
                    after_self_kind_count = sum(
                        1
                        for m in after_msgs
                        if m.get("is_from_me")
                        and not _is_msg_recalled(m, target_text)
                        and str(m.get("kind") or "text").strip() == target_kind
                    )
                    still_there = not (
                        before_self_kind_count > 0
                        and after_self_kind_count < before_self_kind_count
                        and notice_incremented
                    )

                last_still_there = still_there
                if not still_there:
                    removed = True
                    break

            if captcha_or_auth or explicit_reject or time.time() >= dl:
                break

        recall_xhrs, xhr_final = _extract_recall_xhrs_from_tap(tap)
        if not removed:
            if xhr_final["captcha_or_auth"]:
                captcha_or_auth = True
            if xhr_final["rate_limited"]:
                rate_limited = True
            if xhr_final["rejected"] and not captcha_or_auth:
                explicit_reject = True
                reject_reason = reject_reason or xhr_final["reject_reason"]

        res_out: Dict[str, Any] = {
            "ok": bool(removed),
            "dry_run": False,
            "dispatched": True,
            "recalled": bool(removed),
            "verified": bool(removed),
            "rejected": bool(explicit_reject and not removed),
            "reject_reason": reject_reason if (explicit_reject and not removed) else "",
            "captcha_or_auth": bool(captcha_or_auth and not removed),
            "rate_limited": bool(rate_limited and not removed),
            "toast_text": toast_text,
            "recall_notice_seen": bool(recall_notice_seen),
            "recall_notice_count_before": recall_notice_count_before,
            "recall_notice_count_after": recall_notice_count_after,
            "recall_notice_incremented": bool(notice_incremented),
            "confirm_clicked": confirm_clicked,
            "target_mid": target_mid,
            "target_msg_id": target_mid,
            "target_text": target_text[:80],
            "recall_xhrs": recall_xhrs[:6],
        }
        if last_still_there is not None:
            res_out["target_still_present"] = bool(last_still_there)
        if not removed:
            if captcha_or_auth:
                res_out["error"] = "recall_captcha_or_auth"
            elif explicit_reject:
                res_out["error"] = reject_reason or "recall_rejected"
            elif not any_read_ok:
                res_out["error"] = "recall_verify_messages_unreadable"
            else:
                res_out["error"] = "recall_verify_timeout"
        return res_out
    finally:
        if _is_context_menu_open(cdp):
            dismiss_context_menu(cdp)
        interact.clear_element_tag(cdp, nonce)


__all__ = [
    "_CHECK_POST_REACT_JS",
    "_CHECK_RECALL_NOTICE_JS",
    "_REACT_REJECT_TOAST_RE",
    "_RECALL_REJECT_TOAST_RE",
    "_probe_recall_notice",
    "_probe_message_list_metrics",
    "collect_chat_messages",
    "scroll_chat_history_up",
    "_probe_context_menu_state",
    "_is_context_menu_open",
    "dismiss_context_menu",
    "_read_open_context_menu",
    "open_message_context_menu",
    "react_to_message_in_open_chat",
    "recall_message_in_open_chat",
]
