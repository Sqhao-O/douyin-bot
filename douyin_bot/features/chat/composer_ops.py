#!/usr/bin/env python3
"""
douyin_bot.features.chat.composer_ops — Slate/editor-kit universal chat composer, quote bar,
group @mentions, safe local image upload (dry-run never sets files), and profile DM probes.

Key v2.1 invariants:
  - Uses `composer.js` (`mode="chat"`) anchored on `[data-e2e="msg-input"]` + `[data-slate-editor="true"]`
    with Lexical/ARIA/contenteditable/textarea fallbacks (ZERO Draft.js or CSS Modules hard-locks).
  - Image upload uses `CDPNetworkTap` + `endpoints.parse_im_send_response` (binary Protobuf HTTP 200 safe)
    + `evidence.arbitrate_chat_send("image", ...)` + lingering preview modal cancel/Escape cleanup.
  - ZERO dynamic JS string interpolation and ZERO CDP Runtime domain enable.
"""
from __future__ import annotations

import random
import time
from typing import Any, Dict, List, Optional

from douyin_bot.adapters.douyin import endpoints, evidence
from douyin_bot.runtime import diag, interact, safety
from douyin_bot.runtime.network import CDPNetworkTap
from .helpers import (
    call_js_file,
    call_js_fn,
    click_point,
    drain_network_tap,
    human_move_and_click,
    select_mention_candidate,
    select_quote_message_candidate,
    validate_local_image,
)
from .messages import (
    _is_context_menu_open,
    collect_chat_messages,
    dismiss_context_menu,
    open_message_context_menu,
)

_READ_QUOTE_BAR_JS = """(function() {
  "use strict";
  const safe = (s, n) => Array.from(String(s || "")).slice(0, n).join("");
  const root = document.querySelector('[data-e2e="msg-input"]') || document;
  const closeBtn = root.querySelector('svg[data-apm-action="删除引用回复"], [aria-label*="删除引用"], [aria-label*="取消引用"], [class*="Reference"][class*="close"]');
  let box = null;
  if (closeBtn) {
    box = closeBtn.closest('[class*="Reference"], [data-e2e*="reference"], div') || closeBtn.parentElement;
  } else {
    box = root.querySelector('[data-e2e*="reference"], [class*="Reference"][class*="box"], [class*="Reference"][class*="ref"]');
  }
  if (!box) return { active: false, text: "" };
  const r = box.getBoundingClientRect();
  if (r.width <= 0 || r.height <= 0) return { active: false, text: "" };
  return {
    active: true,
    text: safe(String(box.innerText || "").trim(), 160)
  };
})"""

_FIND_QUOTE_CLOSE_JS = """(function() {
  "use strict";
  const root = document.querySelector('[data-e2e="msg-input"]') || document;
  const btn = root.querySelector('svg[data-apm-action="删除引用回复"], [aria-label*="删除引用"], [aria-label*="取消引用"], [class*="Reference"][class*="close"]');
  if (!btn) return null;
  const r = btn.getBoundingClientRect();
  if (r.width <= 0 || r.height <= 0) return null;
  return { x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1) };
})"""

_FIND_MENTION_POPUP_HELPER = """
  const isVis = (el, mw, mh) => {
    if (!el || typeof el.getBoundingClientRect !== "function") return false;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0) return false;
    const r = el.getBoundingClientRect();
    return r.width >= (mw || 10) && r.height >= (mh || 10);
  };
  const dedupeAncestors = (nodes, stopAt) => {
    const nodeSet = new Set(nodes);
    return nodes.filter(n => {
      let p = n.parentElement;
      while (p && p !== stopAt) {
        if (nodeSet.has(p)) return false;
        p = p.parentElement;
      }
      return true;
    });
  };
  const findMentionRows = (box) => {
    const rowTiers = [
      '[class*="MentionItemcontainer"], [class*="MentionItem"][class*="container"]:not([class*="innerContainer"])',
      '[role="option"], li, [class*="MentionItem"]'
    ];
    for (const sel of rowTiers) {
      let raw = [];
      try { raw = Array.from(box.querySelectorAll(sel)); } catch (_) { raw = []; }
      const vis = raw.filter(n => isVis(n, 32, 18) && String(n.innerText !== undefined ? n.innerText : (n.textContent || "")).trim().length > 0);
      if (vis.length) {
        const deduped = dedupeAncestors(vis, box);
        if (deduped.length) return deduped;
      }
    }
    return [];
  };
  const findMentionBox = () => {
    const containerTiers = [
      '[class*="MsgInputMention"], [class*="mentionContainer"]',
      '[class*="Mention"][class*="Container"]:not([class*="MentionItem"]), [class*="mention"][class*="Container"]:not([class*="MentionItem"])',
      '[role="listbox"], .semi-popover'
    ];
    const msgInput = document.querySelector('[data-e2e="msg-input"]');
    const ir = msgInput ? msgInput.getBoundingClientRect() : null;
    for (const sel of containerTiers) {
      let boxes = [];
      try { boxes = Array.from(document.querySelectorAll(sel)); } catch (_) { boxes = []; }
      const visBoxes = boxes.filter(el => isVis(el, 80, 28));
      for (const box of visBoxes) {
        const r = box.getBoundingClientRect();
        if (ir && r.bottom > ir.bottom + 80) continue;
        const rows = findMentionRows(box);
        if (rows.length) return { box, rows };
      }
    }
    return null;
  };
"""

_READ_MENTION_CANDIDATES_JS = (
    "(function() {\n  \"use strict\";\n"
    + _FIND_MENTION_POPUP_HELPER
    + """
  const hit = findMentionBox();
  if (!hit) return [];
  const roleRe = /^(群主|管理员)$/;
  return hit.rows.map((el, idx) => {
    const nameEl = typeof el.querySelector === "function"
      ? el.querySelector('[class*="MentionItemuserName"], [class*="userName"], [class*="UserName"]')
      : null;
    const roleEl = typeof el.querySelector === "function"
      ? el.querySelector('[class*="MentionItemroleTag"], [class*="roleTag"], [class*="RoleTag"]')
      : null;
    const rawText = String(el.innerText !== undefined ? el.innerText : (el.textContent || ""));
    const lines = rawText.split("\\n").map(s => s.trim()).filter(Boolean);
    let role = roleEl ? String(roleEl.innerText !== undefined ? roleEl.innerText : (roleEl.textContent || "")).trim() : "";
    if (!role) {
      role = lines.find(s => roleRe.test(s)) || "";
    }
    let name = nameEl ? String(nameEl.innerText !== undefined ? nameEl.innerText : (nameEl.textContent || "")).trim() : "";
    if (!name || roleRe.test(name)) {
      name = lines.find(s => !roleRe.test(s)) || "";
    }
    const r = el.getBoundingClientRect();
    return {
      idx,
      name,
      role,
      rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]
    };
  }).filter(x => x.name);
})"""
)

_CLICK_MENTION_POINT_JS = (
    "(function(args) {\n  \"use strict\";\n"
    + _FIND_MENTION_POPUP_HELPER
    + """
  const pIdx = Number(args && args.idx);
  const hit = findMentionBox();
  if (!hit || Number.isNaN(pIdx)) return null;
  const el = hit.rows[pIdx];
  if (!el) return null;
  if (typeof el.scrollIntoView === "function") {
    el.scrollIntoView({ block: "nearest", inline: "nearest" });
  }
  const r = el.getBoundingClientRect();
  if (r.width <= 4 || r.height <= 4) return null;
  return { x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1) };
})"""
)

_IS_MENTION_POPUP_OPEN_JS = (
    "(function() {\n  \"use strict\";\n"
    + _FIND_MENTION_POPUP_HELPER
    + """
  return Boolean(findMentionBox());
})"""
)

_INSPECT_IMAGE_INPUT_JS = """(function() {
  "use strict";
  const scopes = ['[data-e2e="msg-input"]', ""];
  const relSels = ['input[type="file"][accept*="image"]', 'input[type="file"]'];
  for (const sc of scopes) {
    const root = sc ? document.querySelector(sc) : document;
    if (!root) continue;
    for (const rel of relSels) {
      const el = root.querySelector(rel);
      if (el) {
        const fullSel = sc ? (sc + " " + rel) : rel;
        return {
          found: true,
          selector: fullSel,
          scoped: Boolean(sc),
          accept: el.getAttribute("accept") || "",
          multiple: Boolean(el.multiple),
          disabled: Boolean(el.disabled)
        };
      }
    }
  }
  return { found: false, selector: "", scoped: false };
})"""

_FIND_IMAGE_PREVIEW_SEND_JS = """(function() {
  "use strict";
  const sendRe = /^(?:确认)?发送(?:\\s*[\\(（]\\d+[\\)）])?$/;
  const modals = Array.from(document.querySelectorAll(
    '.semi-modal-content, .semi-modal, [role="dialog"], [class*="modal"], [class*="Modal"], [class*="preview"], [class*="Preview"], [class*="dialog"], [class*="Dialog"]'
  ));
  for (const m of modals) {
    const cs = getComputedStyle(m);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0.05) continue;
    const mr = m.getBoundingClientRect();
    if (mr.width < 120 || mr.height < 80) continue;
    const btns = Array.from(m.querySelectorAll('button, [role="button"], div, span')).filter(b => {
      const bcs = getComputedStyle(b);
      if (bcs.display === "none" || bcs.visibility === "hidden") return false;
      const t = String(b.innerText || "").replace(/\\s+/g, " ").trim();
      if (!sendRe.test(t)) return false;
      const r = b.getBoundingClientRect();
      if (r.width < 30 || r.height < 20 || r.width > 260 || r.height > 72) return false;
      if (b.tagName === "BUTTON" || b.getAttribute("role") === "button") return true;
      return !Array.from(b.children).some(ch => sendRe.test(String(ch.innerText || "").replace(/\\s+/g, " ").trim()));
    });
    if (!btns.length) continue;
    btns.sort((a, b) => (a.tagName === "BUTTON" ? 0 : 1) - (b.tagName === "BUTTON" ? 0 : 1));
    const sendBtn = btns[0];
    const r = sendBtn.getBoundingClientRect();
    return {
      x: +(r.x + r.width / 2).toFixed(1),
      y: +(r.y + r.height / 2).toFixed(1),
      label: String(sendBtn.innerText || "").replace(/\\s+/g, " ").trim()
    };
  }
  return null;
})"""

_FIND_MODAL_CANCEL_JS = """(function() {
  "use strict";
  const modals = Array.from(document.querySelectorAll('.semi-modal-content, .semi-modal, [role="dialog"]'));
  for (const m of modals) {
    const r = m.getBoundingClientRect();
    if (r.width < 120 || r.height < 80) continue;
    const c = Array.from(m.querySelectorAll('button, [role="button"]')).find(b => String(b.innerText || "").trim() === "取消");
    if (c) {
      const cr = c.getBoundingClientRect();
      if (cr.width > 20 && cr.height > 16) {
        return { x: +(cr.x + cr.width / 2).toFixed(1), y: +(cr.y + cr.height / 2).toFixed(1) };
      }
    }
  }
  return null;
})"""

_LOCATE_PROFILE_DM_BTN_JS = """(function() {
  "use strict";
  const vw = Math.max(1, Number(window.innerWidth) || 1280);
  const vh = Math.max(1, Number(window.innerHeight) || 720);
  const isVisibleDmBtn = (el) => {
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0) return false;
    const t = String(el.innerText || "").trim();
    if (t !== "私信" && t !== "发私信") return false;
    const r = el.getBoundingClientRect();
    return r.width >= 36 && r.height >= 22 && r.top >= Math.min(72, vh * 0.08) && r.top < vh && r.left >= 0 && r.right <= vw;
  };
  let cands = Array.from(document.querySelectorAll('[data-e2e="user-info"] button.semi-button-secondary, button.semi-button-secondary')).filter(isVisibleDmBtn);
  if (!cands.length) {
    cands = Array.from(document.querySelectorAll('button, a, [role="button"], div, span')).filter(isVisibleDmBtn);
  }
  if (!cands.length) return { found: false };
  cands.sort((a, b) => {
    const score = (el) => (el.tagName === "BUTTON" || el.tagName === "A" ? 0 : 1) * 100 + el.children.length;
    return score(a) - score(b);
  });
  const el = cands[0];
  const r = el.getBoundingClientRect();
  const a = el.closest("a");
  const pk = Object.keys(el).find(k => k.startsWith("__reactProps"));
  const hasOnClick = Boolean(pk && el[pk] && typeof el[pk].onClick === "function");
  const hydrated = Boolean(hasOnClick || (document.readyState === "complete" && Boolean(String(document.title || "").trim())));
  return {
    found: true,
    hydrated,
    has_onclick: hasOnClick,
    text: String(el.innerText || "").trim(),
    tag: el.tagName,
    href: a ? (a.getAttribute("href") || "") : "",
    target_attr: a ? (a.getAttribute("target") || "") : "",
    x: +(r.x + r.width / 2).toFixed(1),
    y: +(r.y + r.height / 2).toFixed(1),
    rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]
  };
})"""

_INSPECT_INLINE_DM_DRAWER_JS = """(function() {
  "use strict";
  const safe = (s, n) => Array.from(String(s || "")).slice(0, n).join("");
  const dialog = document.querySelector('[data-e2e="im-dialog"]');
  if (dialog) {
    const r = dialog.getBoundingClientRect();
    if (r.width > 120 && r.height > 80) {
      const header = dialog.querySelector('[class*="header"], [class*="Header"], [class*="title"], [class*="Title"]');
      return {
        open: true,
        kind: "im_dialog",
        dialog_title: header ? safe(String(header.innerText || "").trim(), 60) : "",
        has_composer: Boolean(dialog.querySelector('[data-e2e="msg-input"], [data-slate-editor="true"], [contenteditable="true"], textarea')),
        has_msg_list: Boolean(dialog.querySelector('[data-e2e="msg-item-content"], [role="list"]')),
        rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]
      };
    }
  }
  const box = document.querySelector('[data-e2e="msg-input"], [class*="im-panel"], [class*="ImPanel"], [class*="chatPanel"], [class*="ChatPanel"]');
  if (!box) return { open: false, kind: "" };
  const r = box.getBoundingClientRect();
  return {
    open: r.width > 120 && r.height > 20,
    kind: "inline_drawer",
    has_composer: Boolean(document.querySelector('[data-e2e="msg-input"] [contenteditable="true"], [data-slate-editor="true"]')),
    has_msg_list: Boolean(document.querySelector('[data-e2e="msg-item-content"]'))
  };
})"""


def read_chat_composer_state(cdp: Any) -> Dict[str, Any]:
    """Probe the /chat universal composer (Slate / editor-kit / Lexical / ARIA / contenteditable / textarea)."""
    res = call_js_file(cdp, "composer.js", args={"action": "probe", "mode": "chat"})
    return res if isinstance(res, dict) else {"ok": False, "found": False, "focused": False, "clean_text": "", "composer_cleared": True}


def focus_chat_input(cdp: Any, click: bool = True, move_caret_end: bool = False) -> Dict[str, Any]:
    """Locate, focus, and verify DOM focus on the active Douyin /chat composer via composer.js."""
    def _normalize(raw: Any) -> Dict[str, Any]:
        if not isinstance(raw, dict) or not raw.get("found"):
            return {"found": False, "focused": False}
        center = raw.get("center") if isinstance(raw.get("center"), dict) else {}
        rect_obj = raw.get("rect")
        if isinstance(rect_obj, dict):
            rect_list = [
                round(float(rect_obj.get("x", 0))),
                round(float(rect_obj.get("y", 0))),
                round(float(rect_obj.get("width", 0))),
                round(float(rect_obj.get("height", 0))),
            ]
        elif isinstance(rect_obj, list):
            rect_list = rect_obj
        else:
            rect_list = [0, 0, 0, 0]
        x = raw.get("x") if raw.get("x") is not None else center.get("x", 0.0)
        y = raw.get("y") if raw.get("y") is not None else center.get("y", 0.0)
        return {
            "found": True,
            "focused": bool(raw.get("focused")),
            "x": float(x),
            "y": float(y),
            "rect": rect_list,
            "tag": str(raw.get("active_tag") or raw.get("tag") or ""),
            "engine": str(raw.get("engine") or ""),
            "selector": str(raw.get("selector") or ""),
            "clean_text": str(raw.get("clean_text") or ""),
            "composer_cleared": bool(raw.get("composer_cleared", True)),
        }

    first_action = "probe" if click else "focus"
    info = _normalize(call_js_file(cdp, "composer.js", args={"action": first_action, "mode": "chat", "move_caret_end": move_caret_end}))
    if not info.get("found"):
        return info
    if click:
        human_move_and_click(cdp, info["x"], info["y"])
        time.sleep(0.12)
        info = _normalize(call_js_file(cdp, "composer.js", args={"action": "focus", "mode": "chat", "move_caret_end": move_caret_end}))
        if not info.get("focused"):
            human_move_and_click(cdp, info["x"], info["y"])
            time.sleep(0.12)
            info = _normalize(call_js_file(cdp, "composer.js", args={"action": "focus", "mode": "chat", "move_caret_end": move_caret_end}))
    elif not info.get("focused"):
        info = _normalize(call_js_file(cdp, "composer.js", args={"action": "focus", "mode": "chat", "move_caret_end": move_caret_end}))
    return info


def read_quote_bar(cdp: Any) -> Dict[str, Any]:
    res = call_js_fn(cdp, _READ_QUOTE_BAR_JS)
    return res if isinstance(res, dict) else {"active": False, "text": ""}


def clear_quote_bar(cdp: Any) -> bool:
    """Close the active quote reference bar inside [data-e2e="msg-input"] cleanly."""
    pt = call_js_fn(cdp, _FIND_QUOTE_CLOSE_JS)
    if not isinstance(pt, dict) or pt.get("x") is None:
        return not read_quote_bar(cdp).get("active")
    click_point(cdp, pt["x"], pt["y"], human=True)
    time.sleep(0.25)
    return not read_quote_bar(cdp).get("active")


def clear_chat_composer(cdp: Any) -> bool:
    """Clear the /chat Slate/universal composer completely (including @mention chips)."""
    try:
        call_js_file(cdp, "composer.js", args={"action": "focus", "mode": "chat", "move_caret_end": True})
        time.sleep(0.05)
        for _ in range(2):
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
            time.sleep(0.04)
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            time.sleep(0.12)
            st = read_chat_composer_state(cdp)
            if st.get("composer_cleared") or not str(st.get("clean_text") or "").strip():
                return True
        st2 = call_js_file(cdp, "composer.js", args={"action": "clear", "mode": "chat"})
        return bool(isinstance(st2, dict) and st2.get("composer_cleared"))
    except Exception:
        return False


def quote_message_in_open_chat(cdp: Any, chat_name: str, quote_query: str) -> Dict[str, Any]:
    """
    Locate target message in the currently open DM or group chat, right-click its bubble,
    click "回复" in the context menu, and verify the quote reference bar mounted.
    """
    if read_quote_bar(cdp).get("active"):
        clear_quote_bar(cdp)

    collected = collect_chat_messages(cdp, chat_name, limit=30)
    if not collected.get("ok"):
        return {"ok": False, "error": collected.get("error") or "cannot_read_messages"}

    target = select_quote_message_candidate(collected["messages"], quote_query)
    if not target:
        return {
            "ok": False,
            "error": f"quote_target_not_found:{quote_query}",
            "checked_messages": len(collected["messages"]),
        }

    menu = open_message_context_menu(cdp, int(target["box_idx"]))
    if not menu.get("ok"):
        out = {"ok": False, "error": menu.get("error") or "quote_reply_menu_not_found"}
        for k in ("diag_screenshot", "diag_bytes", "diag_hint"):
            if k in menu:
                out[k] = menu[k]
        return out

    nonce = menu.get("nonce")
    try:
        buttons = menu.get("buttons") or []
        reply_btn = next((b for b in buttons if b.get("label") == "回复"), None)
        if not reply_btn:
            d = diag.capture_failure_diag(cdp, "quote_reply_menu_not_found", hint={"chat": chat_name})
            dismiss_context_menu(cdp)
            return {"ok": False, "error": "quote_reply_menu_not_found", **d}

        click_point(cdp, reply_btn["x"], reply_btn["y"], human=False)

        bar = {"active": False, "text": ""}
        dl2 = time.time() + 1.6
        while time.time() < dl2:
            time.sleep(0.10)
            bar = read_quote_bar(cdp)
            if bar.get("active"):
                break

        if not bar.get("active"):
            d = diag.capture_failure_diag(cdp, "quote_preview_bar_not_mounted", hint={"chat": chat_name})
            dismiss_context_menu(cdp)
            return {"ok": False, "error": "quote_preview_bar_not_mounted", **d}

        return {
            "ok": True,
            "quoted_msg_id": target.get("msg_id") or "",
            "quoted_sender": target.get("sender") or "",
            "quoted_preview": bar.get("text") or "",
        }
    finally:
        if _is_context_menu_open(cdp):
            dismiss_context_menu(cdp)
        interact.clear_element_tag(cdp, nonce)


def insert_group_mentions(cdp: Any, mentions: List[str]) -> Dict[str, Any]:
    """
    Insert one or more REAL @mention chips in a group chat via Douyin's mention popup.
    Prevents fake plain-text '@xxx' or duplicate mentions (e.g. group quote-reply auto-@sender).
    """
    if not mentions:
        return {"ok": True, "inserted": []}

    inserted: List[Dict[str, Any]] = []
    for raw_name in mentions:
        query = (raw_name or "").strip().lstrip("@").strip()
        if not query:
            continue

        # Dedupe: Douyin group quote-reply automatically inserts @<quoted_sender> in composer!
        st_existing = read_chat_composer_state(cdp)
        existing_comp = str(st_existing.get("clean_text") or "")
        if f"@{query}".lower() in existing_comp.lower():
            inserted.append({"query": query, "matched_name": query, "already_present": True})
            continue

        focused_st = call_js_file(cdp, "composer.js", args={"action": "focus", "mode": "chat", "move_caret_end": True})
        if not isinstance(focused_st, dict) or not focused_st.get("found"):
            d = diag.capture_failure_diag(cdp, "composer_not_found_for_mention", hint={"query": query})
            return {"ok": False, "error": "composer_not_found_for_mention", "inserted": inserted, **d}

        time.sleep(0.08)
        cdp.call("Input.insertText", {"text": "@"})

        candidates: List[Dict[str, Any]] = []
        dl = time.time() + 1.8
        while time.time() < dl:
            time.sleep(0.10)
            candidates = call_js_fn(cdp, _READ_MENTION_CANDIDATES_JS) or []
            if candidates:
                break

        if not candidates:
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            return {
                "ok": False,
                "error": "mention_popup_not_available_maybe_not_group_chat",
                "query": query,
                "inserted": inserted,
            }

        picked = select_mention_candidate(candidates, query)
        if not picked:
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            time.sleep(0.05)
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            return {
                "ok": False,
                "error": f"mention_member_not_found:{query}",
                "available_members": [c["name"] for c in candidates[:20]],
                "inserted": inserted,
            }

        pt = call_js_fn(cdp, _CLICK_MENTION_POINT_JS, args={"idx": int(picked["idx"])})
        if not isinstance(pt, dict) or pt.get("x") is None:
            d = diag.capture_failure_diag(cdp, "mention_item_not_clickable", hint={"query": query})
            return {"ok": False, "error": f"mention_item_not_clickable:{picked['name']}", "inserted": inserted, **d}

        time.sleep(0.08)
        click_point(cdp, pt["x"], pt["y"], human=False)

        closed = False
        comp_txt = ""
        dl2 = time.time() + 1.2
        while time.time() < dl2:
            time.sleep(0.08)
            popup_open = bool(call_js_fn(cdp, _IS_MENTION_POPUP_OPEN_JS))
            comp_txt = str(read_chat_composer_state(cdp).get("clean_text") or "")
            if not popup_open:
                closed = True
                break

        if not closed or picked["name"] not in comp_txt:
            return {
                "ok": False,
                "error": f"mention_insert_unverified:{picked['name']}",
                "popup_closed": closed,
                "composer_text": comp_txt[:100],
                "inserted": inserted,
            }

        inserted.append({"query": query, "matched_name": picked["name"], "role": picked.get("role", "")})
        time.sleep(random.uniform(0.15, 0.30))

    return {"ok": True, "inserted": inserted}


# ---------------------------------------------------------------------------
# Chat Image Sending (Safe Dry-Run + CDP DOM.setFileInputFiles + 3-Modality Arbiter)
# ---------------------------------------------------------------------------

def inspect_chat_image_input(cdp: Any) -> Dict[str, Any]:
    """
    Read-only probe for the /chat composer <input type="file"> element scoped inside [data-e2e="msg-input"].
    NEVER calls DOM.setFileInputFiles, so it is 100% safe for dry-run.
    """
    info = call_js_fn(cdp, _INSPECT_IMAGE_INPUT_JS)
    return info if isinstance(info, dict) else {"found": False, "selector": ""}


def _snapshot_chat_baseline(cdp: Any) -> Dict[str, Any]:
    snap = call_js_file(cdp, "chat_probe.js", args={"action": "snapshot_baseline"})
    return snap if isinstance(snap, dict) else {}


def _extract_im_xhrs_from_tap(tap: CDPNetworkTap) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (summary_list, arbiter_xhrs) from completed, non-failed CDPNetworkTap responses."""
    summary: List[Dict[str, Any]] = []
    arb_xhrs: List[Dict[str, Any]] = []
    seen_rids = set()
    finished_rids = getattr(tap, "finished", None) or set()
    failed_rids = getattr(tap, "failed_rids", None) or set()

    for route in ("im_send", "im_upload"):
        for rec in tap.records.get(route, ()):
            rid = rec.get("request_id")
            if rid:
                seen_rids.add(rid)
            is_failed = bool(rid and rid in failed_rids)
            is_completed = (not is_failed) and (
                bool(rec.get("finished")) or (bool(rid) and rid in finished_rids)
            )
            u = str(rec.get("url") or "")
            short_url = u.split("?")[0][-80:]
            http_status = int(rec.get("http_status") or 0)
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else None
            is_binary = bool(rec.get("is_binary"))

            if is_failed:
                parsed: Dict[str, Any] = {
                    "http_status": http_status,
                    "is_binary": is_binary,
                    "http_ok": False,
                    "status_code": None,
                    "status_msg": "",
                    "rejected": False,
                    "completed": False,
                    "failed": True,
                    "in_flight": False,
                    "parse_ok": False,
                    "route": route,
                    "url": short_url,
                }
                arb_xhrs.append(parsed)
                summary.append({"status": http_status, "url": short_url, "is_binary": is_binary, "failed": True})
                continue

            if not is_completed:
                parsed = endpoints.parse_im_send_response(
                    http_status,
                    payload,
                    is_binary=is_binary,
                )
                # Never fabricate http_ok=True for an unfinished (in-flight) request.
                parsed["http_ok"] = False
                parsed["completed"] = False
                parsed["failed"] = False
                parsed["in_flight"] = True
                parsed["parse_ok"] = bool(rec.get("parse_ok"))
                parsed["route"] = route
                parsed["url"] = short_url
                arb_xhrs.append(parsed)
                summary.append({"status": http_status, "url": short_url, "is_binary": is_binary, "in_flight": True})
                continue

            parsed = endpoints.parse_im_send_response(
                http_status,
                payload,
                is_binary=is_binary,
            )
            parsed["completed"] = True
            parsed["failed"] = False
            parsed["in_flight"] = False
            parsed["parse_ok"] = bool(rec.get("parse_ok"))
            parsed["route"] = route
            parsed["url"] = short_url
            arb_xhrs.append(parsed)
            summary.append({"status": parsed["http_status"], "url": short_url, "is_binary": parsed["is_binary"]})

    for rid, meta in tap.pending.items():
        if rid in seen_rids or rid in failed_rids:
            continue
        route = str(meta.get("route") or "")
        if route not in ("im_send", "im_upload"):
            continue
        if rid not in finished_rids:
            # In-flight request (responseReceived without loadingFinished):
            # never fabricate binary HTTP 200 success before completion.
            continue
        status = int(meta.get("status") or 0)
        if status <= 0:
            continue
        u = str(meta.get("url") or "")
        short_url = u.split("?")[0][-80:]
        parsed = endpoints.parse_im_send_response(status, None, is_binary=True)
        parsed["completed"] = True
        parsed["failed"] = False
        parsed["in_flight"] = False
        parsed["parse_ok"] = False
        parsed["route"] = route
        parsed["url"] = short_url
        arb_xhrs.append(parsed)
        summary.append({"status": status, "url": short_url, "is_binary": True})

    return summary, arb_xhrs


def send_chat_image(
    cdp: Any,
    image_path: str,
    dry_run: bool = True,
    verify_timeout: float = 5.0,
    baseline: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Validate and (when dry_run=False) send a local image via /chat composer <input type="file">.
    CRITICAL SAFETY:
      - In dry_run=True, validates local file and verifies <input type="file"> WITHOUT calling DOM.setFileInputFiles.
      - In dry_run=False, uses CDP DOM.getDocument(depth=0) + DOM.querySelector + DOM.setFileInputFiles,
        monitors upload/send XHR via CDPNetworkTap, clicks confirm dialog ("发送 (1)") if present,
        arbitrates delivery via `evidence.arbitrate_chat_send("image", ...)`, and cancels any lingering
        upload preview dialog on failure/timeout so subsequent /chat clicks are never blocked.
    """
    v = validate_local_image(image_path)
    if not v.get("ok"):
        return {"ok": False, "error": v.get("error") or "invalid_image", "image": v, "sent": False}

    inp = inspect_chat_image_input(cdp)
    if not inp.get("found"):
        return {
            "ok": False,
            "error": "chat_image_file_input_not_found",
            "image": v,
            "image_input": inp,
            "sent": False,
        }
    if inp.get("disabled"):
        return {
            "ok": False,
            "error": "chat_image_file_input_disabled",
            "image": v,
            "image_input": inp,
            "sent": False,
        }

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "sent": False,
            "image_staged": False,
            "image": v,
            "image_input": inp,
        }

    base_snap = dict(baseline) if isinstance(baseline, dict) and baseline else _snapshot_chat_baseline(cdp)
    boxes_before = int(base_snap.get("total_boxes") or base_snap.get("boxes") or 0)
    tail_before = base_snap.get("tail_msg") if isinstance(base_snap.get("tail_msg"), dict) else {}
    latest_id_before = str(
        base_snap.get("latest_msg_id")
        or tail_before.get("server_id")
        or tail_before.get("msg_id")
        or base_snap.get("baseline_tail_msg_key")
        or ""
    )

    try:
        cdp.call("DOM.enable")
    except Exception:
        pass
    tap = CDPNetworkTap(
        routes={"im_send": endpoints.IM_SEND_RE, "im_upload": endpoints.IM_IMAGE_UPLOAD_RE},
        submit_routes=("im_send", "im_upload"),
        immediate_fetch=True,
    )
    try:
        tap.enable(cdp)
        if hasattr(cdp, "events") and isinstance(cdp.events, list):
            cdp.events.clear()
    except Exception:
        pass

    doc = cdp.call("DOM.getDocument", {"depth": 0})
    root_id = (doc.get("root") or {}).get("nodeId")
    if not root_id:
        return {"ok": False, "error": "dom_root_node_unavailable", "image": v, "sent": False}

    qres = cdp.call("DOM.querySelector", {"nodeId": root_id, "selector": inp["selector"]})
    node_id = int(qres.get("nodeId") or 0)
    if node_id <= 0:
        return {"ok": False, "error": "dom_file_input_node_not_found", "image": v, "image_input": inp, "sent": False}

    cdp.call("DOM.setFileInputFiles", {"nodeId": node_id, "files": [v["path"]]})

    time.sleep(0.5)
    preview_send_clicked = False
    after_snap: Dict[str, Any] = dict(base_snap)
    toast_text = ""
    arb: Dict[str, Any] = {}
    t_start = time.time()
    dl = t_start + max(2.5, float(verify_timeout))

    while time.time() < dl:
        cdp.pump_events(0.35)
        drain_network_tap(tap, cdp)
        cur = _snapshot_chat_baseline(cdp)
        if cur:
            after_snap = cur
        toast_text = safety.capture_visible_toast(cdp) or toast_text
        _, arb_xhrs = _extract_im_xhrs_from_tap(tap)
        arb = evidence.arbitrate_chat_send(
            "image",
            base_snap,
            after_snap,
            send_xhrs=arb_xhrs,
            toast_text=toast_text,
        )
        if arb.get("ledger_status") in ("CONFIRMED", "FAILED_DEFINITE"):
            break

        # Check for Douyin's file/image preview confirmation dialog (live-verified button text: "发送 (1)")
        if not preview_send_clicked and (time.time() - t_start) >= 0.4:
            btn_pt = call_js_fn(cdp, _FIND_IMAGE_PREVIEW_SEND_JS)
            if isinstance(btn_pt, dict) and btn_pt.get("x") is not None:
                click_point(cdp, btn_pt["x"], btn_pt["y"], human=True)
                preview_send_clicked = True
                dl = max(dl, time.time() + 4.0)

    drain_network_tap(tap, cdp)
    send_xhrs_summary, arb_xhrs = _extract_im_xhrs_from_tap(tap)
    if not arb:
        toast_text = safety.capture_visible_toast(cdp) or toast_text
        arb = evidence.arbitrate_chat_send(
            "image",
            base_snap,
            after_snap,
            send_xhrs=arb_xhrs,
            toast_text=toast_text,
        )

    after_boxes = int(after_snap.get("total_boxes") or after_snap.get("boxes") or boxes_before)
    tail_after = after_snap.get("tail_msg") if isinstance(after_snap.get("tail_msg"), dict) else {}
    latest_id_after = str(
        after_snap.get("latest_msg_id")
        or tail_after.get("server_id")
        or tail_after.get("msg_id")
        or after_snap.get("baseline_tail_msg_key")
        or latest_id_before
    )
    dom_grew = after_boxes > boxes_before
    msg_id_advanced = bool(latest_id_after and latest_id_after != latest_id_before)
    dom_updated = bool(dom_grew or msg_id_advanced)
    verified = bool(arb.get("ok"))

    # Never leave a lingering upload preview modal open on failure/timeout (would block subsequent /chat clicks)
    if not verified:
        try:
            cancel_pt = call_js_fn(cdp, _FIND_MODAL_CANCEL_JS)
            if isinstance(cancel_pt, dict) and cancel_pt.get("x") is not None:
                click_point(cdp, cancel_pt["x"], cancel_pt["y"], human=True)
                time.sleep(0.15)
            else:
                cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
                cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
        except Exception:
            pass

    return {
        "ok": verified,
        "dry_run": False,
        "sent": True,
        "verified": verified,
        "ledger_status": arb.get("ledger_status", "UNKNOWN_NEED_AUDIT"),
        "exit_code": int(arb.get("exit_code", 6)),
        "reason": arb.get("reason", ""),
        "detail": arb.get("detail", ""),
        "msg_id": arb.get("msg_id", ""),
        "toast_text": toast_text,
        "arbitration": arb,
        "dom_grew": dom_grew,
        "dom_updated": dom_updated,
        "boxes_before": boxes_before,
        "boxes_after": after_boxes,
        "latest_msg_id_before": latest_id_before,
        "latest_msg_id_after": latest_id_after,
        "preview_send_clicked": preview_send_clicked,
        "send_xhrs": send_xhrs_summary[:8],
        "image": v,
        "image_input": inp,
    }


# ---------------------------------------------------------------------------
# Initiate DM from User Profile (Strict Dual-Tab Isolation)
# ---------------------------------------------------------------------------

def locate_profile_dm_button(cdp_work: Any) -> Dict[str, Any]:
    """
    Locate the '私信' button on a Douyin user profile page (/user/<sec_uid>) with React hydration check.
    """
    res = call_js_fn(cdp_work, _LOCATE_PROFILE_DM_BTN_JS)
    return res if isinstance(res, dict) else {"found": False}


def inspect_inline_dm_drawer(cdp_work: Any) -> Dict[str, Any]:
    """Check if clicking '私信' opened Douyin's in-page [data-e2e="im-dialog"] modal or inline drawer."""
    res = call_js_fn(cdp_work, _INSPECT_INLINE_DM_DRAWER_JS)
    return res if isinstance(res, dict) else {"open": False, "kind": ""}


__all__ = [
    "read_chat_composer_state",
    "focus_chat_input",
    "read_quote_bar",
    "clear_quote_bar",
    "clear_chat_composer",
    "quote_message_in_open_chat",
    "insert_group_mentions",
    "inspect_chat_image_input",
    "send_chat_image",
    "locate_profile_dm_button",
    "inspect_inline_dm_drawer",
]
