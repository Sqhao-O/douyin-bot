#!/usr/bin/env python3
"""
douyin_bot.features.share.popover — Share trigger positioning, hover popover inspection,
recipient search, button state readback ('捎句话'/'已分享'), and toast/secondary modal probes.

Key v2.1 invariants:
  - ZERO dynamic JS string interpolation — all JS calls pass structured JSON via `call_js_fn`.
  - Strictly aligns trigger via `block: 'end'` + dynamic upward safe top (never centered)!
  - Preserves focused-search neutral-click dismissal fallback, `[data-userid]` / recipient-name
    button state fallback, and floating high-z-index toast capture.
"""
from __future__ import annotations

import random
import time
from typing import Any, Dict, List, Optional

from douyin_bot.adapters.douyin import selectors
from douyin_bot.runtime import config, interact, safety
from douyin_bot.runtime.io_contract import sanitize_surrogates
from .helpers import (
    POPOVER_MIN_HEIGHT,
    POPOVER_MIN_WIDTH,
    POPOVER_OPEN_TIMEOUT,
    ShareNetworkCapture,
    _rect_center,
    _rect_is_visible,
    call_js_fn,
    check_popover_clipping,
    evaluate_trigger_position_for_upward_popover,
    normalize_recipient_name,
    select_share_recipient_candidate,
    select_share_trigger,
)

_COLLECT_TRIGGERS_JS = """(function() {
  "use strict";
  const rectObj = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return {
      x: r.x, y: r.y, width: r.width, height: r.height,
      top: r.top, bottom: r.bottom, left: r.left, right: r.right
    };
  };
  const sels = '[data-e2e="video-share-icon-container"], [data-e2e="video-player-share"]';
  const nodes = Array.from(document.querySelectorAll(sels));
  const candidates = nodes.map((el, idx) => {
    const cs = getComputedStyle(el);
    const feedActive = el.closest('[data-e2e="feed-active-video"]');
    const noteDetail = el.closest('[data-e2e="note-detail"]');
    const detailInfo = el.closest('[data-e2e="detail-video-info"]');
    const svg = el.querySelector("svg");
    return {
      idx,
      e2e: el.getAttribute("data-e2e") || "",
      text: String(el.innerText || "").replace(/\\s+/g, " ").trim().slice(0, 40),
      in_detail_video_info: Boolean(detailInfo),
      in_note_detail: Boolean(noteDetail),
      in_feed_active: Boolean(feedActive),
      feed_active_vid: feedActive ? feedActive.getAttribute("data-e2e-vid") : null,
      display: cs.display,
      visibility: cs.visibility,
      opacity: cs.opacity,
      pointer_events: cs.pointerEvents,
      rect: rectObj(el),
      svg_rect: rectObj(svg)
    };
  });
  return {
    viewport: { width: window.innerWidth || 1280, height: window.innerHeight || 720 },
    candidates
  };
})"""

_TAG_TRIGGER_BY_IDX_JS = """(function(args) {
  "use strict";
  const idx = Number(args && args.idx);
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  if (!nonce || Number.isNaN(idx) || idx < 0) return false;
  const nodes = document.querySelectorAll('[data-e2e="video-share-icon-container"], [data-e2e="video-player-share"]');
  const el = nodes[idx];
  if (!el) return false;
  el.setAttribute(attr, nonce);
  return true;
})"""

_SCROLL_TRIGGER_END_JS = """(function(args) {
  "use strict";
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  const pageType = String((args && args.page_type) || "video");
  const effMinTop = Number((args && args.eff_min_top) || 540);
  const el = document.querySelector('[' + attr + '="' + nonce.replace(/"/g, "") + '"]');
  if (!el) return { scrolled: false, reason: "missing" };
  const before = el.getBoundingClientRect();
  el.scrollIntoView({ block: "end", inline: "nearest" });
  let after = el.getBoundingClientRect();
  let adjusted = Math.abs(after.top - before.top) > 1;
  if (pageType !== "note" && after.top < effMinTop) {
    const delta = after.top - effMinTop;
    let sc = el.parentElement;
    while (sc && sc !== document.body && sc !== document.documentElement) {
      const cs = getComputedStyle(sc);
      if (/(auto|scroll)/.test(cs.overflowY) && sc.scrollHeight > sc.clientHeight + 4) break;
      sc = sc.parentElement;
    }
    if (!sc || sc === document.body || sc === document.documentElement) {
      sc = document.querySelector(".parent-route-container.route-scroll-container") || null;
    }
    if (sc && sc.scrollHeight > sc.clientHeight + 4) {
      sc.scrollTop = Math.max(0, sc.scrollTop + delta);
    } else {
      window.scrollBy(0, delta);
    }
    after = el.getBoundingClientRect();
    adjusted = Math.abs(after.top - before.top) > 1;
  }
  const svg = el.querySelector("svg");
  const sr = svg ? svg.getBoundingClientRect() : null;
  return {
    scrolled: adjusted,
    block: "end",
    top_before: Math.round(before.top * 10) / 10,
    top_after: Math.round(after.top * 10) / 10,
    rect: {
      x: after.x, y: after.y, width: after.width, height: after.height,
      top: after.top, bottom: after.bottom, left: after.left, right: after.right
    },
    svg_rect: sr ? {
      x: sr.x, y: sr.y, width: sr.width, height: sr.height,
      top: sr.top, bottom: sr.bottom, left: sr.left, right: sr.right
    } : null
  };
})"""

_INSPECT_POPOVER_JS = """(function(args) {
  "use strict";
  const minW = Number((args && args.min_width) || 160);
  const minH = Number((args && args.min_height) || 180);
  const vw = window.innerWidth || 1280;
  const vh = window.innerHeight || 720;
  const rectObj = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return {
      x: Math.round(r.x * 10) / 10,
      y: Math.round(r.y * 10) / 10,
      width: Math.round(r.width * 10) / 10,
      height: Math.round(r.height * 10) / 10,
      top: Math.round(r.top * 10) / 10,
      bottom: Math.round(r.bottom * 10) / 10,
      left: Math.round(r.left * 10) / 10,
      right: Math.round(r.right * 10) / 10
    };
  };
  const isVis = (el, mw, mh) => {
    if (!el) return false;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0.05) return false;
    const r = el.getBoundingClientRect();
    return r.width >= mw && r.height >= mh;
  };
  const containers = Array.from(document.querySelectorAll('[data-e2e="video-share-container"]'));
  let panel = null;
  for (const c of containers) {
    for (const ch of Array.from(c.children)) {
      if (isVis(ch, minW, minH)) { panel = ch; break; }
    }
    if (panel) break;
  }
  if (!panel) return { open: false, viewport: { width: vw, height: vh }, rows: [] };

  const panelRect = rectObj(panel);
  const searchInput =
    panel.querySelector('input.semi-input[placeholder="搜索"]')
    || panel.querySelector('input[placeholder*="搜索"]')
    || panel.querySelector('input[type="text"]');
  const searchVis = isVis(searchInput, 40, 16);
  const searchInfo = searchInput ? {
    found: true,
    visible: searchVis,
    placeholder: searchInput.getAttribute("placeholder") || "",
    value: String(searchInput.value || ""),
    rect: rectObj(searchInput)
  } : { found: false, visible: false, placeholder: "", value: "", rect: null };

  const otherInputs = Array.from(panel.querySelectorAll('input, textarea, [contenteditable="true"]'))
    .filter(el => el !== searchInput && el.type !== "hidden" && el.type !== "checkbox" && el.type !== "radio" && isVis(el, 40, 16));
  const hasNoteInput = otherInputs.length > 0;

  const btnTextRe = /^(分享|捎句话|已分享|发送|已发送)$/;
  const rawBtns = Array.from(panel.querySelectorAll("div, button, span")).filter(el => {
    if (!isVis(el, 32, 18)) return false;
    const r = el.getBoundingClientRect();
    if (r.width > 120 || r.height > 48) return false;
    const txt = String(el.innerText || "").replace(/\\s+/g, " ").trim();
    if (!btnTextRe.test(txt)) return false;
    return !Array.from(el.children).some(ch => btnTextRe.test(String(ch.innerText || "").replace(/\\s+/g, " ").trim()));
  });

  for (const stale of Array.from(panel.querySelectorAll("[data-douyin-share-row]"))) {
    stale.removeAttribute("data-douyin-share-row");
  }
  const rows = [];
  const seenRows = new Set();
  rawBtns.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
  for (const btn of rawBtns) {
    let row = btn.parentElement;
    let bestRow = null;
    for (let depth = 0; depth < 5 && row && row !== panel; depth++, row = row.parentElement) {
      const rr = row.getBoundingClientRect();
      if (rr.height >= 36 && rr.height <= 96 && rr.width >= 160) {
        const btnsInRow = rawBtns.filter(b => row.contains(b));
        if (btnsInRow.length === 1) {
          bestRow = row;
          if (row.querySelector("img")) break;
        }
      }
    }
    if (!bestRow || seenRows.has(bestRow)) continue;
    seenRows.add(bestRow);

    const btnTxt = String(btn.innerText || "").replace(/\\s+/g, " ").trim();
    const btnCs = getComputedStyle(btn);
    const btnCls = String(btn.className || "");
    const dataUserId = String(btn.getAttribute("data-userid") || "").trim();
    const disabled = Boolean(
      btn.hasAttribute("disabled")
      || btn.getAttribute("aria-disabled") === "true"
      || /disabled/i.test(btnCls)
      || btnCs.pointerEvents === "none"
    );
    const alreadyShared = (
      btnTxt === "捎句话"
      || btnTxt === "已分享"
      || btnTxt === "已发送"
      || /hasShared/i.test(btnCls)
    );

    const clone = bestRow.cloneNode(true);
    for (const cn of Array.from(clone.querySelectorAll("div, button, span"))) {
      const t = String(cn.innerText || "").replace(/\\s+/g, " ").trim();
      if (btnTextRe.test(t) && cn.children.length === 0) cn.remove();
    }
    const lines = String(clone.innerText || "").split("\\n").map(s => s.trim()).filter(Boolean)
      .filter(s => !btnTextRe.test(s));
    const name = (lines[0] || "").slice(0, 80);
    const subtext = (lines.slice(1).join(" ") || "").slice(0, 80);

    bestRow.setAttribute("data-douyin-share-row", String(rows.length));
    const bRect = rectObj(btn);
    const rRect = rectObj(bestRow);
    const bcy = bRect.y + bRect.height / 2;
    const inVp = (
      bRect.width >= 20 && bRect.height >= 16
      && bcy >= Math.max(0, panelRect.top)
      && bcy <= Math.min(vh, panelRect.bottom)
      && bRect.left >= 0 && bRect.right <= vw
    );
    rows.push({
      idx: rows.length,
      name,
      subtext,
      button_text: btnTxt,
      already_shared: alreadyShared,
      disabled,
      is_group: null,
      conversation_id: "",
      uid: dataUserId,
      data_userid: dataUserId,
      row_rect: rRect,
      button_rect: bRect,
      button_in_viewport: inVp
    });
  }

  const panelText = String(panel.innerText || "").slice(0, 400);
  return {
    open: true,
    viewport: { width: vw, height: vh },
    popover_rect: panelRect,
    has_header: panelText.includes("分享给朋友"),
    has_note_input: hasNoteInput,
    search_input: searchInfo,
    row_count: rows.length,
    rows
  };
})"""

_IS_POPOVER_OPEN_JS = """(function(args) {
  "use strict";
  const minW = Number((args && args.min_width) || 160);
  const minH = Number((args && args.min_height) || 180);
  const containers = Array.from(document.querySelectorAll('[data-e2e="video-share-container"]'));
  for (const c of containers) {
    for (const ch of Array.from(c.children)) {
      const cs = getComputedStyle(ch);
      if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0.05) continue;
      const r = ch.getBoundingClientRect();
      if (r.width >= minW && r.height >= minH) return true;
    }
  }
  return false;
})"""

_BLUR_ACTIVE_JS = """(function() {
  "use strict";
  try {
    if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
  } catch (_) {}
  return true;
})"""

_TAG_SEARCH_INPUT_JS = """(function(args) {
  "use strict";
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  const minW = Number((args && args.min_width) || 160);
  const minH = Number((args && args.min_height) || 180);
  if (!nonce) return false;
  const containers = Array.from(document.querySelectorAll('[data-e2e="video-share-container"]'));
  for (const c of containers) {
    for (const ch of Array.from(c.children)) {
      const r = ch.getBoundingClientRect();
      if (r.width >= minW && r.height >= minH) {
        const inp = ch.querySelector('input.semi-input[placeholder="搜索"]')
          || ch.querySelector('input[placeholder*="搜索"]')
          || ch.querySelector('input[type="text"]');
        if (inp) {
          inp.setAttribute(attr, nonce);
          return true;
        }
      }
    }
  }
  return false;
})"""

_READ_TAGGED_INPUT_JS = """(function(args) {
  "use strict";
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  const el = document.querySelector('[' + attr + '="' + nonce.replace(/"/g, "") + '"]');
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return {
    x: Math.round((r.x + r.width / 2) * 10) / 10,
    y: Math.round((r.y + r.height / 2) * 10) / 10,
    top: r.top, bottom: r.bottom, left: r.left, right: r.right,
    width: r.width, height: r.height,
    value: String(el.value || "")
  };
})"""

_FOCUS_TAGGED_EL_JS = """(function(args) {
  "use strict";
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  const el = document.querySelector('[' + attr + '="' + nonce.replace(/"/g, "") + '"]');
  if (el) {
    try { el.focus({ preventScroll: true }); } catch (_) { try { el.focus(); } catch (__) {} }
  }
  return true;
})"""

_TAG_RECIPIENT_BTN_JS = """(function(args) {
  "use strict";
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  const targetIdx = Number((args && args.target_idx) || 0);
  const targetName = String((args && args.target_name) || "");
  const minW = Number((args && args.min_width) || 160);
  const minH = Number((args && args.min_height) || 180);
  if (!nonce) return false;

  const btnTextRe = /^(分享|捎句话|已分享|发送|已发送)$/;
  const isVis = (el, mw, mh) => {
    if (!el) return false;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0.05) return false;
    const r = el.getBoundingClientRect();
    return r.width >= mw && r.height >= mh;
  };
  const containers = Array.from(document.querySelectorAll('[data-e2e="video-share-container"]'));
  let panel = null;
  for (const c of containers) {
    for (const ch of Array.from(c.children)) {
      if (isVis(ch, minW, minH)) { panel = ch; break; }
    }
    if (panel) break;
  }
  if (!panel) return false;
  const rawBtns = Array.from(panel.querySelectorAll("div, button, span")).filter(el => {
    if (!isVis(el, 32, 18)) return false;
    const r = el.getBoundingClientRect();
    if (r.width > 120 || r.height > 48) return false;
    const txt = String(el.innerText || "").replace(/\\s+/g, " ").trim();
    if (!btnTextRe.test(txt)) return false;
    return !Array.from(el.children).some(ch => btnTextRe.test(String(ch.innerText || "").replace(/\\s+/g, " ").trim()));
  }).sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);

  const seenRows = new Set();
  const entries = [];
  for (const btn of rawBtns) {
    let row = btn.parentElement;
    let bestRow = null;
    for (let d = 0; d < 5 && row && row !== panel; d++, row = row.parentElement) {
      const rr = row.getBoundingClientRect();
      if (rr.height >= 36 && rr.height <= 96 && rr.width >= 160 && rawBtns.filter(b => row.contains(b)).length === 1) {
        bestRow = row;
        if (row.querySelector("img")) break;
      }
    }
    if (!bestRow || seenRows.has(bestRow)) continue;
    seenRows.add(bestRow);
    const clone = bestRow.cloneNode(true);
    for (const cn of Array.from(clone.querySelectorAll("div, button, span"))) {
      const t = String(cn.innerText || "").replace(/\\s+/g, " ").trim();
      if (btnTextRe.test(t) && cn.children.length === 0) cn.remove();
    }
    const lines = String(clone.innerText || "").split("\\n").map(s => s.trim()).filter(Boolean)
      .filter(s => !btnTextRe.test(s));
    const nm = (lines[0] || "").replace(/[\\u200b\\u200c\\u200d\\ufeff]/g, "").replace(/\\s+/g, " ").trim();
    entries.push({ idx: entries.length, name: nm, btn });
  }
  const exactIdx = entries[targetIdx];
  let chosen = null;
  if (exactIdx && exactIdx.name === targetName) chosen = exactIdx.btn;
  else {
    const byName = entries.filter(e => e.name === targetName);
    if (byName.length === 1) chosen = byName[0].btn;
    else if (exactIdx) chosen = exactIdx.btn;
  }
  if (!chosen) return false;
  chosen.setAttribute(attr, nonce);
  return true;
})"""

_PREPARE_TAGGED_BTN_JS = """(function(args) {
  "use strict";
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  const btn = document.querySelector('[' + attr + '="' + nonce.replace(/"/g, "") + '"]');
  if (!btn) return null;
  let r = btn.getBoundingClientRect();
  const panel = btn.closest('[data-e2e="video-share-container"] > div');
  const pr = panel ? panel.getBoundingClientRect() : null;
  const vh = window.innerHeight || 720;
  let scrolledInner = false;
  if (pr && (r.top < Math.max(0, pr.top + 4) || r.bottom > Math.min(vh, pr.bottom - 4))) {
    let sc = btn.parentElement;
    while (sc && sc !== panel && sc !== document.body) {
      const cs = getComputedStyle(sc);
      if (/(auto|scroll)/.test(cs.overflowY) && sc.scrollHeight > sc.clientHeight + 4) {
        const sr = sc.getBoundingClientRect();
        if (r.top < sr.top) {
          sc.scrollTop = Math.max(0, sc.scrollTop - (sr.top - r.top) - 8);
          scrolledInner = true;
        } else if (r.bottom > sr.bottom) {
          sc.scrollTop = sc.scrollTop + (r.bottom - sr.bottom) + 8;
          scrolledInner = true;
        }
        break;
      }
      sc = sc.parentElement;
    }
    r = btn.getBoundingClientRect();
  }
  const txt = String(btn.innerText || "").replace(/\\s+/g, " ").trim();
  const cs = getComputedStyle(btn);
  const cls = String(btn.className || "");
  const dataUserId = String(btn.getAttribute("data-userid") || "").trim();
  return {
    rect: {
      x: Math.round(r.x * 10) / 10,
      y: Math.round(r.y * 10) / 10,
      width: Math.round(r.width * 10) / 10,
      height: Math.round(r.height * 10) / 10,
      top: Math.round(r.top * 10) / 10,
      bottom: Math.round(r.bottom * 10) / 10,
      left: Math.round(r.left * 10) / 10,
      right: Math.round(r.right * 10) / 10
    },
    click_point: {
      x: Math.round((r.x + r.width / 2) * 10) / 10,
      y: Math.round((r.y + r.height / 2) * 10) / 10
    },
    button_text: txt,
    data_userid: dataUserId,
    already_shared: (txt === "捎句话" || txt === "已分享" || txt === "已发送" || /hasShared/i.test(cls)),
    disabled: Boolean(btn.hasAttribute("disabled") || btn.getAttribute("aria-disabled") === "true" || cs.pointerEvents === "none"),
    scrolled_inner: scrolledInner
  };
})"""

_READ_BTN_POST_STATE_JS = """(function(args) {
  "use strict";
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  const uidTarget = String((args && args.data_userid) || "");
  const nameTarget = String((args && args.recipient_name) || "");
  const minW = Number((args && args.min_width) || 160);
  const minH = Number((args && args.min_height) || 180);

  const btnTextRe = /^(分享|捎句话|已分享|发送|已发送)$/;
  let btn = nonce ? document.querySelector('[' + attr + '="' + nonce.replace(/"/g, "") + '"]') : null;
  let foundVia = btn ? "nonce" : "";

  const findPanel = () => {
    const containers = Array.from(document.querySelectorAll('[data-e2e="video-share-container"]'));
    for (const c of containers) {
      for (const ch of Array.from(c.children)) {
        const cs = getComputedStyle(ch);
        if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0.05) continue;
        const r = ch.getBoundingClientRect();
        if (r.width >= minW && r.height >= minH) return ch;
      }
    }
    return null;
  };

  if (!btn && (uidTarget || nameTarget)) {
    const panel = findPanel();
    if (panel) {
      if (uidTarget) {
        const uidMatches = Array.from(panel.querySelectorAll("[data-userid]")).filter(
          el => String(el.getAttribute("data-userid") || "").trim() === uidTarget
        );
        if (uidMatches.length === 1) {
          btn = uidMatches[0];
          foundVia = "data_userid";
        }
      }
      if (!btn && nameTarget) {
        const rawBtns = Array.from(panel.querySelectorAll("div, button, span")).filter(el => {
          const cs = getComputedStyle(el);
          if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0.05) return false;
          const r = el.getBoundingClientRect();
          if (r.width < 32 || r.height < 18 || r.width > 120 || r.height > 48) return false;
          const txt = String(el.innerText || "").replace(/\\s+/g, " ").trim();
          if (!btnTextRe.test(txt)) return false;
          return !Array.from(el.children).some(ch => btnTextRe.test(String(ch.innerText || "").replace(/\\s+/g, " ").trim()));
        });
        const matchedBtns = [];
        for (const cand of rawBtns) {
          let row = cand.parentElement;
          let bestRow = null;
          for (let d = 0; d < 5 && row && row !== panel; d++, row = row.parentElement) {
            const rr = row.getBoundingClientRect();
            if (rr.height >= 36 && rr.height <= 96 && rr.width >= 160 && rawBtns.filter(b => row.contains(b)).length === 1) {
              bestRow = row;
              if (row.querySelector("img")) break;
            }
          }
          if (!bestRow) continue;
          const clone = bestRow.cloneNode(true);
          for (const cn of Array.from(clone.querySelectorAll("div, button, span"))) {
            const t = String(cn.innerText || "").replace(/\\s+/g, " ").trim();
            if (btnTextRe.test(t) && cn.children.length === 0) cn.remove();
          }
          const lines = String(clone.innerText || "").split("\\n").map(s => s.trim()).filter(Boolean)
            .filter(s => !btnTextRe.test(s));
          const nm = (lines[0] || "").replace(/[\\u200b\\u200c\\u200d\\ufeff]/g, "").replace(/\\s+/g, " ").trim();
          if (nm === nameTarget) matchedBtns.push(cand);
        }
        if (matchedBtns.length === 1) {
          btn = matchedBtns[0];
          foundVia = "recipient_name";
        }
      }
    }
  }

  if (!btn) return { exists: false, flipped: false, button_text: "", found_via: "" };
  const txt = String(btn.innerText || "").replace(/\\s+/g, " ").trim();
  const cs = getComputedStyle(btn);
  const cls = String(btn.className || "");
  const hasSharedCls = /hasShared/i.test(cls);
  const disabled = Boolean(
    btn.hasAttribute("disabled")
    || btn.getAttribute("aria-disabled") === "true"
    || /disabled|shared|sent/i.test(cls)
    || cs.pointerEvents === "none"
  );
  const flipped = (
    txt === "捎句话"
    || txt === "已分享"
    || txt === "已发送"
    || hasSharedCls
    || (disabled && txt !== "分享")
  );
  return {
    exists: true,
    flipped,
    button_text: txt,
    disabled,
    has_shared_class: hasSharedCls,
    found_via: foundVia
  };
})"""

_CAPTURE_SHARE_TOAST_JS = """(function() {
  "use strict";
  const vw = window.innerWidth || 1280, vh = window.innerHeight || 720;
  const toastRe = /分享成功|分享失败|已分享|发送成功|发送失败|无法分享|不能分享|暂不支持分享|操作频繁|操作过于频繁|频繁|太快|手速|稍后再试|限流|隐私设置|拉黑|黑名单|对方设置|安全验证|滑块|请先登录|未登录|登录失效/;
  const cands = [];
  const nodes = document.querySelectorAll("div, span, p");
  for (const el of nodes) {
    if (el.closest('[data-e2e="video-share-container"]')) continue;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0.05) continue;
    const pos = cs.position;
    const zi = parseInt(cs.zIndex || "0", 10) || 0;
    if (pos !== "fixed" && zi < 100) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 36 || r.width > 540 || r.height < 16 || r.height > 110) continue;
    if (r.bottom <= 0 || r.top >= vh || r.right <= 0 || r.left >= vw) continue;
    const txt = String(el.innerText || "").replace(/\\s+/g, " ").trim();
    if (txt.length < 2 || txt.length > 80) continue;
    if (!toastRe.test(txt)) continue;
    const childMatch = Array.from(el.children).some(ch => toastRe.test(String(ch.innerText || "").replace(/\\s+/g, " ").trim()));
    if (childMatch) continue;
    cands.push({ txt, zi, area: r.width * r.height });
  }
  if (!cands.length) return "";
  cands.sort((a, b) => (b.zi - a.zi) || (a.area - b.area));
  return cands[0].txt;
})"""

_PROBE_SECONDARY_MODAL_JS = """(function() {
  "use strict";
  const vw = window.innerWidth || 1280, vh = window.innerHeight || 720;
  const isVis = (el, minW, minH) => {
    if (!el) return false;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0.05) return false;
    const r = el.getBoundingClientRect();
    return r.width >= minW && r.height >= minH && r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw;
  };
  const loginRe = /扫码登录|验证码登录|手机号登录|一键登录|安全验证|向右拖动滑块/;
  const modals = Array.from(document.querySelectorAll('[role="dialog"], [aria-modal="true"], .semi-modal'))
    .filter(m => isVis(m, 200, 120) && !loginRe.test(String(m.innerText || "").slice(0, 400)));
  for (const m of modals) {
    const txt = String(m.innerText || "");
    if (!/(分享|留言|附言|发送给|说点什么)/.test(txt)) continue;
    const noteEl = Array.from(m.querySelectorAll('textarea, input[type="text"], [contenteditable="true"]'))
      .find(el => {
        const ph = String(el.getAttribute("placeholder") || "");
        return !/搜索/.test(ph) && isVis(el, 80, 20);
      });
    const confirmBtn = Array.from(m.querySelectorAll('button, div[role="button"], div'))
      .find(b => {
        if (!isVis(b, 40, 24)) return false;
        const br = b.getBoundingClientRect();
        if (br.width > 180 || br.height > 54) return false;
        const t = String(b.innerText || "").replace(/\\s+/g, " ").trim();
        return /^(发送|确认发送|确定|分享)$/.test(t) && b.children.length === 0;
      });
    const nr = noteEl ? noteEl.getBoundingClientRect() : null;
    const cr = confirmBtn ? confirmBtn.getBoundingClientRect() : null;
    return {
      modal_found: true,
      has_note_input: Boolean(noteEl),
      note_point: nr ? { x: Math.round((nr.x + nr.width / 2) * 10) / 10, y: Math.round((nr.y + nr.height / 2) * 10) / 10 } : null,
      has_confirm_btn: Boolean(confirmBtn),
      confirm_point: cr ? { x: Math.round((cr.x + cr.width / 2) * 10) / 10, y: Math.round((cr.y + cr.height / 2) * 10) / 10 } : null
    };
  }
  return { modal_found: false, has_note_input: false, has_confirm_btn: false };
})"""


def collect_share_trigger_snapshot(cdp: Any) -> Dict[str, Any]:
    """Read all share trigger candidates ([data-e2e='video-share-icon-container'] & ['video-player-share'])."""
    res = call_js_fn(cdp, _COLLECT_TRIGGERS_JS, timeout=6.0)
    if not isinstance(res, dict):
        return {"viewport": {"width": 1280.0, "height": 720.0}, "candidates": []}
    return res


def locate_and_prepare_share_trigger(
    cdp: Any,
    page_type: str,
    expected_aweme_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Locate the share trigger, tag it with a temporary nonce, position it safely for the
    UPWARD-opening share popover (NEVER scrollIntoView block:'center'!), and check strict occlusion.
    """
    snap = collect_share_trigger_snapshot(cdp)
    vp = snap.get("viewport") or {"width": 1280.0, "height": 720.0}
    loc = select_share_trigger(
        snap.get("candidates") or [],
        page_type=page_type,
        expected_aweme_id=expected_aweme_id,
        viewport=vp,
    )
    if not loc.get("found"):
        return loc

    trigger_idx = int(loc["idx"])
    nonce = interact.make_target_nonce()
    tagged = call_js_fn(
        cdp,
        _TAG_TRIGGER_BY_IDX_JS,
        args={"idx": trigger_idx, "attr": config.TARGET_TAG_ATTR, "nonce": nonce},
        timeout=4.0,
    )
    if not tagged:
        return {"found": False, "reason": "share_trigger_tag_failed", "rejected": loc.get("rejected", [])}
    loc["target_nonce"] = nonce

    pos = loc["positioning"]
    scrolled = False
    scroll_detail: Dict[str, Any] = {}
    if pos.get("needs_scroll"):
        vh = float(vp.get("height", 720.0))
        eff_min_top = float(pos.get("effective_min_top") or selectors.compute_popover_upward_safe_top(vh))
        scroll_detail = call_js_fn(
            cdp,
            _SCROLL_TRIGGER_END_JS,
            args={
                "attr": config.TARGET_TAG_ATTR,
                "nonce": nonce,
                "page_type": page_type,
                "eff_min_top": eff_min_top,
            },
            timeout=5.0,
        ) or {}
        scrolled = bool(scroll_detail.get("scrolled"))
        if scrolled:
            time.sleep(0.25)
        if isinstance(scroll_detail.get("rect"), dict):
            loc["rect"] = scroll_detail["rect"]
            loc["svg_rect"] = scroll_detail.get("svg_rect")
            hover_rect = loc["svg_rect"] if _rect_is_visible(loc.get("svg_rect"), min_w=12.0, min_h=12.0) else loc["rect"]
            loc["hover_point"] = _rect_center(hover_rect)
            loc["positioning"] = evaluate_trigger_position_for_upward_popover(
                loc["rect"], viewport=vp, page_type=page_type
            )

    loc["scrolled"] = scrolled
    loc["scroll_detail"] = scroll_detail

    pt = loc["hover_point"]
    occ = interact.check_strict_occlusion_at_point(
        cdp,
        pt["x"],
        pt["y"],
        nonce=nonce,
        allow_parent_selector='[data-e2e="video-share-icon-container"], [data-e2e="video-player-share"]',
    )
    loc["occlusion"] = occ
    return loc


def inspect_share_popover(cdp: Any) -> Dict[str, Any]:
    """Inspect the mounted Share popover ([data-e2e="video-share-container"] > div)."""
    res = call_js_fn(
        cdp,
        _INSPECT_POPOVER_JS,
        args={"min_width": POPOVER_MIN_WIDTH, "min_height": POPOVER_MIN_HEIGHT},
        timeout=6.0,
    )
    if not isinstance(res, dict):
        return {"open": False, "viewport": {"width": 1280.0, "height": 720.0}, "rows": []}
    rows = res.get("rows")
    if res.get("open") and isinstance(rows, list) and rows:
        try:
            call_file = getattr(cdp, "call_js_file", None)
            if callable(call_file):
                fres = call_file(
                    "fiber_reader.js",
                    {
                        "selector": '[data-e2e="video-share-container"] [data-douyin-share-row]',
                        "kind": "shareTarget",
                        "all": True,
                    },
                )
                items = fres.get("items") if isinstance(fres, dict) else None
                if isinstance(items, list):
                    for item in items:
                        if not (isinstance(item, dict) and item.get("found") is True and isinstance(item.get("data"), dict)):
                            continue
                        idx = item.get("index")
                        if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(rows):
                            d = item["data"]
                            row = rows[idx]
                            if isinstance(d.get("is_group"), bool):
                                row["is_group"] = d["is_group"]
                            if d.get("conversation_id"):
                                row["conversation_id"] = str(d["conversation_id"]).strip()
                            if d.get("uid"):
                                row["uid"] = str(d["uid"]).strip() or row.get("data_userid", "")
        except Exception:
            pass
    return res


def is_share_popover_open(cdp: Any) -> bool:
    """Fast lightweight check for whether [data-e2e='video-share-container'] > div is visible."""
    try:
        return bool(call_js_fn(
            cdp,
            _IS_POPOVER_OPEN_JS,
            args={"min_width": POPOVER_MIN_WIDTH, "min_height": POPOVER_MIN_HEIGHT},
            timeout=4.0,
        ))
    except Exception:
        return False


def close_share_popover(cdp: Any, timeout: float = 1.5) -> Dict[str, Any]:
    """
    Close the hover Share popover cleanly:
      - Primary: Escape + mouseMoved(10, 10)
      - Fallback (when search input holds focus): blur activeElement + click (10, 10) + mouseMoved(10, 10)
    """
    try:
        cdp.dispatch_key("Escape", "Escape", 27)
    except Exception:
        pass
    time.sleep(0.08)
    try:
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 10.0, "y": 10.0})
    except Exception:
        pass

    total_timeout = max(0.2, float(timeout))
    primary_wait = min(0.8, max(0.25, total_timeout * 0.55))
    dl_primary = time.time() + primary_wait
    still_open = is_share_popover_open(cdp)
    while still_open and time.time() < dl_primary:
        time.sleep(0.15)
        still_open = is_share_popover_open(cdp)

    used_fallback = False
    if still_open:
        used_fallback = True
        try:
            call_js_fn(cdp, _BLUR_ACTIVE_JS, timeout=3.0)
        except Exception:
            pass
        try:
            click_fn = getattr(cdp, "click_point", None)
            if callable(click_fn):
                click_fn(10.0, 10.0)
            else:
                cdp.human_click(10.0, 10.0)
        except Exception:
            pass
        time.sleep(0.08)
        try:
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 10.0, "y": 10.0})
        except Exception:
            pass
        dl_fallback = time.time() + max(0.4, total_timeout * 0.65)
        still_open = is_share_popover_open(cdp)
        while still_open and time.time() < dl_fallback:
            time.sleep(0.15)
            still_open = is_share_popover_open(cdp)

    return {
        "closed": not still_open,
        "still_open": still_open,
        "used_neutral_click_fallback": used_fallback,
    }


def open_share_popover_via_hover(
    cdp: Any,
    net: ShareNetworkCapture,
    trigger_loc: Dict[str, Any],
    timeout: float = POPOVER_OPEN_TIMEOUT,
    budget: Optional[Any] = None,
) -> Dict[str, Any]:
    """Hover onto share trigger center and wait up to 3.5s for popover mount."""
    pt = trigger_loc["hover_point"]
    hx = max(1.0, float(pt["x"]) + random.uniform(-1.5, 1.5))
    hy = max(1.0, float(pt["y"]) + random.uniform(-1.5, 1.5))

    def _hover_once() -> None:
        cdp.call("Input.dispatchMouseEvent", {
            "type": "mouseMoved",
            "x": max(1.0, hx - random.uniform(6.0, 12.0)),
            "y": max(1.0, hy - random.uniform(4.0, 8.0)),
        })
        time.sleep(0.05)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": hx, "y": hy})

    cdp.bring_to_front()
    time.sleep(0.06)
    _hover_once()

    eff_timeout = budget.cap_timeout(timeout, floor_s=0.5) if budget else float(timeout)
    t_start = time.time()
    dl = t_start + max(0.5, eff_timeout)
    rehovered = False
    last_snap: Dict[str, Any] = {"open": False, "rows": []}

    while time.time() < dl:
        if budget:
            budget.beat("share_popover_open", "waiting_hover_mount")
        cdp.pump_events(0.18)
        net.collect(cdp)
        snap = inspect_share_popover(cdp)
        last_snap = snap
        if snap.get("open") and (
            snap.get("has_header")
            or (snap.get("search_input") or {}).get("visible")
            or (snap.get("row_count") or 0) > 0
        ):
            if (snap.get("row_count") or 0) == 0 and (time.time() - t_start) < 1.2:
                time.sleep(0.25)
                cdp.pump_events(0.15)
                net.collect(cdp)
                snap = inspect_share_popover(cdp)
                last_snap = snap
            break
        if not rehovered and (time.time() - t_start) >= 1.5:
            _hover_once()
            rehovered = True

    clip = check_popover_clipping(
        last_snap.get("popover_rect"),
        viewport=last_snap.get("viewport"),
    ) if last_snap.get("open") else {"ok": False, "reason": "popover_not_open"}
    return {
        "open": bool(last_snap.get("open")),
        "clipping": clip,
        "snapshot": last_snap,
        "spotlight_xhr_captured": len(net.spotlight_relations) > 0,
    }


def search_recipient_in_popover(
    cdp: Any,
    net: ShareNetworkCapture,
    query: str,
    timeout: float = 2.5,
    *,
    expected_uid: str = "",
) -> Dict[str, Any]:
    """Type --to into popover search input and wait for filtered rows to stabilize."""
    search_nonce = interact.make_target_nonce()
    tagged = call_js_fn(
        cdp,
        _TAG_SEARCH_INPUT_JS,
        args={
            "attr": config.TARGET_TAG_ATTR,
            "nonce": search_nonce,
            "min_width": POPOVER_MIN_WIDTH,
            "min_height": POPOVER_MIN_HEIGHT,
        },
        timeout=4.0,
    )
    if not tagged:
        return {"ok": False, "error": "share_search_input_not_found"}

    try:
        info = call_js_fn(
            cdp,
            _READ_TAGGED_INPUT_JS,
            args={"attr": config.TARGET_TAG_ATTR, "nonce": search_nonce},
            timeout=4.0,
        )
        if not isinstance(info, dict) or info.get("width", 0) < 20 or info.get("height", 0) < 12:
            return {"ok": False, "error": "share_search_input_hidden"}
        if info.get("top", -1) < 0:
            return {"ok": False, "error": "share_search_input_clipped_above_viewport", "rect": info}

        occ = interact.check_strict_occlusion_at_point(
            cdp, info["x"], info["y"], nonce=search_nonce,
            allow_parent_selector='.semi-input-wrapper, [data-e2e="video-share-container"]',
        )
        if not occ.get("ok"):
            return {"ok": False, "error": "share_search_input_occluded", "occlusion": occ}

        cdp.human_click(info["x"], info["y"])
        time.sleep(0.10)
        call_js_fn(
            cdp,
            _FOCUS_TAGGED_EL_JS,
            args={"attr": config.TARGET_TAG_ATTR, "nonce": search_nonce},
            timeout=3.0,
        )
        if info.get("value"):
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "modifiers": 2})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "modifiers": 2})
            cdp.dispatch_key("Backspace", "Backspace", 8)
            time.sleep(0.06)

        cdp.call("Input.insertText", {"text": query})
        time.sleep(0.35)

        dl = time.time() + max(0.6, float(timeout))
        last_snap = inspect_share_popover(cdp)
        last_names: Optional[List[str]] = None
        stable_ticks = 0
        while time.time() < dl:
            cdp.pump_events(0.18)
            net.collect(cdp)
            snap = inspect_share_popover(cdp)
            last_snap = snap
            if not snap.get("open"):
                return {"ok": False, "error": "popover_closed_during_search", "snapshot": snap}
            match_try = select_share_recipient_candidate(snap.get("rows") or [], query, expected_uid=expected_uid)
            if match_try.get("found"):
                return {"ok": True, "snapshot": snap, "match": match_try}
            cur_names = [str(r.get("name") or "") for r in (snap.get("rows") or [])]
            if cur_names == last_names:
                stable_ticks += 1
                if stable_ticks >= 3:
                    break
            else:
                last_names = cur_names
                stable_ticks = 0

        final_match = select_share_recipient_candidate(last_snap.get("rows") or [], query, expected_uid=expected_uid)
        return {"ok": True, "snapshot": last_snap, "match": final_match}
    finally:
        interact.clear_element_tag(cdp, search_nonce)


def tag_and_prepare_recipient_share_button(
    cdp: Any,
    matched_row: Dict[str, Any],
) -> Dict[str, Any]:
    """Locate & tag matched recipient's '分享' button inside popover and run strict occlusion check."""
    target_idx = int(matched_row.get("idx", 0))
    target_name = normalize_recipient_name(str(matched_row.get("name") or ""))

    nonce = interact.make_target_nonce()
    tagged = call_js_fn(
        cdp,
        _TAG_RECIPIENT_BTN_JS,
        args={
            "attr": config.TARGET_TAG_ATTR,
            "nonce": nonce,
            "target_idx": target_idx,
            "target_name": target_name,
            "min_width": POPOVER_MIN_WIDTH,
            "min_height": POPOVER_MIN_HEIGHT,
        },
        timeout=4.0,
    )
    if not tagged:
        return {"found": False, "reason": "recipient_share_button_disappeared"}

    btn_info = call_js_fn(
        cdp,
        _PREPARE_TAGGED_BTN_JS,
        args={"attr": config.TARGET_TAG_ATTR, "nonce": nonce},
        timeout=4.0,
    )
    if not isinstance(btn_info, dict) or not btn_info.get("rect"):
        interact.clear_element_tag(cdp, nonce)
        return {"found": False, "reason": "recipient_share_button_rect_missing"}

    if btn_info.get("scrolled_inner"):
        time.sleep(0.15)

    pt = btn_info["click_point"]
    occ = interact.check_strict_occlusion_at_point(cdp, pt["x"], pt["y"], nonce=nonce)
    resolved_uid = str(
        btn_info.get("data_userid")
        or matched_row.get("data_userid")
        or matched_row.get("uid")
        or ""
    ).strip()
    return {
        "found": True,
        "target_nonce": nonce,
        "rect": btn_info["rect"],
        "click_point": pt,
        "button_text": btn_info["button_text"],
        "data_userid": resolved_uid,
        "already_shared": bool(btn_info["already_shared"]),
        "disabled": bool(btn_info["disabled"]),
        "scrolled_inner": bool(btn_info["scrolled_inner"]),
        "occlusion": occ,
    }


def read_share_button_post_state(
    cdp: Any,
    btn_nonce: str,
    data_userid: str = "",
    recipient_name: str = "",
) -> Dict[str, Any]:
    """
    Read whether the recipient's share button flipped after clicking ('捎句话' / '已分享' / hasShared),
    falling back to [data-userid] and recipient-row matching if React drops the temporary nonce.
    """
    norm_uid = str(data_userid or "").strip()
    norm_name = normalize_recipient_name(recipient_name or "")
    try:
        res = call_js_fn(
            cdp,
            _READ_BTN_POST_STATE_JS,
            args={
                "attr": config.TARGET_TAG_ATTR,
                "nonce": btn_nonce or "",
                "data_userid": norm_uid,
                "recipient_name": norm_name,
                "min_width": POPOVER_MIN_WIDTH,
                "min_height": POPOVER_MIN_HEIGHT,
            },
            timeout=3.0,
        )
        if isinstance(res, dict):
            return res
    except Exception:
        pass
    return {"exists": False, "flipped": False, "button_text": "", "found_via": ""}


def capture_share_toast(cdp: Any) -> str:
    """Capture visible share toast via safety.capture_visible_toast + floating portal fallback."""
    base = safety.capture_visible_toast(cdp)
    if base:
        return base
    try:
        extra = call_js_fn(cdp, _CAPTURE_SHARE_TOAST_JS, timeout=2.5)
        if isinstance(extra, str) and extra.strip():
            return str(sanitize_surrogates(extra)).strip()
    except Exception:
        pass
    return ""


def maybe_handle_secondary_share_modal(
    cdp: Any,
    note: str = "",
) -> Dict[str, Any]:
    """Handle optional secondary confirmation/note modal if Douyin renders one after clicking '分享'."""
    probe = call_js_fn(cdp, _PROBE_SECONDARY_MODAL_JS, timeout=3.0) or {
        "modal_found": False,
        "has_note_input": False,
        "has_confirm_btn": False,
    }
    if not probe.get("modal_found"):
        return {
            "modal_found": False,
            "note_applied": False,
            "note_reason": "popover_has_no_note_input" if note else "no_note_provided",
            "confirm_clicked": False,
        }

    note_applied = False
    note_reason = "no_note_provided"
    if note:
        if probe.get("has_note_input") and isinstance(probe.get("note_point"), dict):
            npt = probe["note_point"]
            cdp.human_click(npt["x"], npt["y"])
            time.sleep(0.10)
            cdp.call("Input.insertText", {"text": note})
            time.sleep(0.15)
            note_applied = True
            note_reason = "applied_in_share_modal"
        else:
            note_reason = "popover_has_no_note_input"

    confirm_clicked = False
    if probe.get("has_confirm_btn") and isinstance(probe.get("confirm_point"), dict):
        cpt = probe["confirm_point"]
        cdp.human_click(cpt["x"], cpt["y"])
        confirm_clicked = True
        time.sleep(0.15)

    return {
        "modal_found": True,
        "note_applied": note_applied,
        "note_reason": note_reason,
        "confirm_clicked": confirm_clicked,
    }


__all__ = [
    "collect_share_trigger_snapshot",
    "locate_and_prepare_share_trigger",
    "inspect_share_popover",
    "is_share_popover_open",
    "close_share_popover",
    "open_share_popover_via_hover",
    "search_recipient_in_popover",
    "tag_and_prepare_recipient_share_button",
    "read_share_button_post_state",
    "capture_share_toast",
    "maybe_handle_secondary_share_modal",
]
