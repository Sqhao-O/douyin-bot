(function(args) {
  "use strict";
  const opts = (args && typeof args === "object") ? args : {};
  const action = String(opts.action || "inbox"); // "inbox" | "messages" | "snapshot_baseline" | "search_mode" | "scroller" | "find_visible_conversation" | "probe_open_chat" | "conversation_context"
  const vw = Math.max(1, Number(window.innerWidth) || 0);
  const vh = Math.max(1, Number(window.innerHeight) || 0);

  const safeStr = (v, maxLen) => {
    if (v === null || v === undefined) return "";
    const s = String(v).trim();
    return maxLen ? Array.from(s).slice(0, maxLen).join("") : s;
  };

  const safeGet = (obj, key) => {
    if (!obj || (typeof obj !== "object" && typeof obj !== "function")) return undefined;
    try { return obj[key]; } catch (_) { return undefined; }
  };

  const getStyle = (el) => {
    try { return window.getComputedStyle ? window.getComputedStyle(el) : (el.style || {}); }
    catch (_) { return {}; }
  };

  const isVisible = (el, minW, minH) => {
    if (!el || typeof el.getBoundingClientRect !== "function") return false;
    const cs = getStyle(el);
    if (String(cs.display || "").toLowerCase() === "none") return false;
    if (String(cs.visibility || "").toLowerCase() === "hidden") return false;
    const op = cs.opacity === "" || cs.opacity === undefined ? 1 : parseFloat(cs.opacity);
    if (!Number.isNaN(op) && op <= 0) return false;
    const r = el.getBoundingClientRect();
    return r.width >= (minW || 1) && r.height >= (minH || 1);
  };

  const querySafe = (root, sel) => {
    if (!root || !sel) return [];
    try { return Array.from(root.querySelectorAll(sel)); } catch (_) { return []; }
  };

  const toTimestampMs = (val) => {
    if (val === null || val === undefined || val === "") return null;
    if (typeof val === "object") {
      try {
        if (typeof val.getTime === "function") {
          const ms = val.getTime();
          if (Number.isFinite(ms) && ms > 0) return ms;
        }
      } catch (_) {}
      return null;
    }
    if (typeof val === "number" && Number.isFinite(val) && val > 0) return val;
    if (typeof val === "string" && /^\d{10,13}$/.test(val.trim())) return Number(val.trim());
    return null;
  };

  const getReactFiber = (el) => {
    if (!el) return null;
    try {
      const fk = Object.keys(el).find(k => k.startsWith("__reactFiber") || k.startsWith("__reactInternalInstance"));
      return fk ? el[fk] : null;
    } catch (_) {
      return null;
    }
  };

  // Live Deviation 3: Direct named property reads penetrate 3-level Object.create prototype chains & getters.
  const readConversationFiber = (el) => {
    let f = getReactFiber(el);
    for (let d = 0; d < 25 && f; d++, f = f.return) {
      const p = safeGet(f, "memoizedProps");
      if (!p || typeof p !== "object") continue;
      const c = safeGet(p, "conversation") || (safeGet(p, "data") && safeGet(safeGet(p, "data"), "conversation"));
      if (!c || typeof c !== "object") continue;
      const id = safeStr(safeGet(c, "id") || safeGet(c, "conversationId") || safeGet(c, "shortId"), 120);
      const bizType = safeGet(c, "bizType");
      const convType = safeGet(c, "type");
      const unreadCount = safeGet(c, "unreadCount");
      const coreInfo = safeGet(c, "coreInfo");
      if (!id && bizType === undefined && unreadCount === undefined && !coreInfo) continue;
      const settingInfo = safeGet(c, "settingInfo");
      const rawMuted = safeGet(c, "isMuted");
      const isMuted = typeof rawMuted === "boolean" ? rawMuted : Boolean(settingInfo && safeGet(settingInfo, "mute") === 1);
      return {
        id: id,
        short_id: safeStr(safeGet(c, "shortId"), 40),
        name: safeStr((coreInfo && safeGet(coreInfo, "name")) || safeGet(c, "name"), 80),
        biz_type: typeof bizType === "number" ? bizType : null,
        conv_type: typeof convType === "number" ? convType : null,
        is_group: (bizType === 2) || (convType === 2) || (safeGet(c, "isGroup") === true),
        unread_count: typeof unreadCount === "number" ? unreadCount : null,
        badge_count: typeof safeGet(c, "badgeCount") === "number" ? safeGet(c, "badgeCount") : null,
        is_muted: isMuted,
        is_stranger: Boolean(safeGet(c, "isStrangerConversation")),
        to_user_id: safeStr(safeGet(c, "toParticipantUserId") || "", 40),
        to_sec_uid: safeStr(safeGet(c, "toParticipantSecUserId") || "", 120),
        updated_at: toTimestampMs(safeGet(c, "updatedAt")),
        depth: d
      };
    }
    return null;
  };

  const readMessageFiber = (el, memberMapOut) => {
    let f = getReactFiber(el);
    let convIsGroup = null;
    const putMember = (uid, nick) => {
      if (!memberMapOut) return;
      const k = safeStr(uid, 64);
      const v = safeStr(nick, 60);
      if (k && v && !memberMapOut[k]) memberMapOut[k] = v;
    };
    const pickNick = (u) => u && typeof u === "object"
      ? safeStr(safeGet(u, "nickname") || safeGet(u, "nickName") || safeGet(u, "remarkName") || safeGet(u, "alias") || safeGet(u, "name") || safeGet(u, "displayName"), 60)
      : "";
    let foundMsg = null;
    for (let d = 0; d < 25 && f; d++, f = f.return) {
      const p = safeGet(f, "memoizedProps");
      if (!p || typeof p !== "object") continue;
      const convObj = safeGet(p, "conversation") || (safeGet(p, "messageConfig") && safeGet(safeGet(p, "messageConfig"), "conversation"));
      if (convIsGroup === null) {
        if (safeGet(p, "isGroup") === true || safeGet(p, "conversationType") === 2) convIsGroup = true;
        else if (convObj && (safeGet(convObj, "bizType") === 2 || safeGet(convObj, "type") === 2)) convIsGroup = true;
      }
      const convMembers = safeGet(p, "members") || safeGet(p, "memberMap") || safeGet(p, "participants")
        || (convObj && (safeGet(convObj, "members") || safeGet(convObj, "memberMap") || safeGet(convObj, "participants")));
      if (convMembers && typeof convMembers === "object") {
        if (Array.isArray(convMembers)) {
          for (const mem of convMembers.slice(0, 200)) {
            if (mem && typeof mem === "object") {
              putMember(safeGet(mem, "userId") || safeGet(mem, "uid") || safeGet(mem, "id") || safeGet(mem, "secUid"), pickNick(mem));
            }
          }
        } else {
          try {
            for (const [mk, mv] of Object.entries(convMembers).slice(0, 200)) {
              if (typeof mv === "string") putMember(mk, mv);
              else if (mv && typeof mv === "object") putMember(safeGet(mv, "userId") || safeGet(mv, "uid") || mk, pickNick(mv));
            }
          } catch (_) {}
        }
      }
      if (foundMsg) continue;
      const m = safeGet(p, "message") || safeGet(p, "msg");
      if (!m || typeof m !== "object") continue;
      const serverId = safeStr(safeGet(m, "serverId") || safeGet(m, "server_id") || safeGet(m, "msgId"), 64);
      const clientId = safeStr(safeGet(m, "clientId") || safeGet(m, "client_id"), 64);
      const msgType = safeGet(m, "type");
      const rawContent = safeGet(m, "content");
      let parsed = safeGet(m, "parsedContent");
      if ((!parsed || typeof parsed !== "object") && typeof rawContent === "string" && rawContent.trim().startsWith("{")) {
        try { parsed = JSON.parse(rawContent); } catch (_) { parsed = null; }
      }
      if (!serverId && !clientId && msgType === undefined && !parsed) continue;
      // CRITICAL (Bug 8): NEVER read m.isMyMessage! Strictly read m.isFromMe.
      const rawIsFromMe = safeGet(m, "isFromMe");
      const ext = safeGet(m, "ext");
      const flightStatus = safeGet(m, "flightStatus");
      const serverStatus = safeGet(m, "serverStatus");
      const sender = safeStr(safeGet(m, "sender") || safeGet(m, "senderId"), 64);
      const secSender = safeStr(safeGet(m, "secSender") || "", 120);
      const senderNick = pickNick(safeGet(m, "senderInfo")) || pickNick(safeGet(p, "senderInfo")) || pickNick(safeGet(p, "userInfo")) || safeStr(safeGet(m, "senderName"), 60);
      const msgConvId = safeStr(
        safeGet(m, "conversationId") || safeGet(m, "conversation_id") || (convObj && (safeGet(convObj, "id") || safeGet(convObj, "conversationId"))) || "",
        120
      );
      if (sender && senderNick) putMember(sender, senderNick);
      const stripUrlQuery = (u) => {
        const s = safeStr(u, 300);
        if (!s) return "";
        const q = s.indexOf("?");
        return q >= 0 ? s.slice(0, q) : s;
      };
      const sanitizeUrlObj = (uObj) => {
        if (!uObj || typeof uObj !== "object") return null;
        const rawList = safeGet(uObj, "url_list") || safeGet(uObj, "url_lists") || safeGet(uObj, "origin_url_list");
        const arr = Array.isArray(rawList) ? rawList.filter(x => typeof x === "string" && x.trim()) : [];
        const uri = safeStr(safeGet(uObj, "uri") || safeGet(uObj, "oid") || "", 200);
        return {
          uri: uri,
          url_count: arr.length,
          has_url: arr.length > 0,
          url_preview: arr.length > 0 ? stripUrlQuery(arr[0]) : ""
        };
      };
      const buildParsedSummary = (rawObj, mType) => {
        if (!rawObj || typeof rawObj !== "object") return null;
        const base = {
          text: safeGet(rawObj, "text") !== undefined ? safeStr(safeGet(rawObj, "text"), 500) : null,
          itemId: safeGet(rawObj, "itemId") || safeGet(rawObj, "aweme_id") || null,
          awemeType: safeGet(rawObj, "awemeType") !== undefined ? safeGet(rawObj, "awemeType") : safeGet(rawObj, "aweme_type"),
          content_name: safeGet(rawObj, "content_name") ? safeStr(safeGet(rawObj, "content_name"), 80) : null,
          content_title: safeGet(rawObj, "content_title") ? safeStr(safeGet(rawObj, "content_title"), 200) : null,
          image_count: safeGet(rawObj, "image_count") || null
        };
        const aweType = safeGet(rawObj, "aweType");
        if (aweType !== undefined && aweType !== null) base.aweType = aweType;
        const msgHint = safeGet(rawObj, "msgHint");
        if (msgHint) base.msgHint = safeStr(msgHint, 80);

        if (mType === 17) {
          base.duration = safeGet(rawObj, "duration");
          base.md5 = safeStr(safeGet(rawObj, "md5") || "", 64);
          base.ai_audio_text = safeStr(safeGet(rawObj, "ai_audio_text") || "", 500);
          const rawWave = safeGet(rawObj, "voice_wave");
          if (Array.isArray(rawWave)) {
            base.voice_wave = rawWave.slice(0, 16).filter(n => typeof n === "number" && Number.isFinite(n));
          }
          const ru = sanitizeUrlObj(safeGet(rawObj, "resource_url"));
          if (ru) base.resource_url = ru;
        } else if (mType === 150) {
          base.name = safeStr(safeGet(rawObj, "name") || "", 200);
          base.format = safeStr(safeGet(rawObj, "format") || "", 32);
          base.data_size = safeGet(rawObj, "data_size");
          base.uri = safeStr(safeGet(rawObj, "uri") || "", 200);
          base.md5 = safeStr(safeGet(rawObj, "md5") || "", 64);
          base.is_card = Boolean(safeGet(rawObj, "is_card"));
          base.has_skey = Boolean(safeGet(rawObj, "skey"));
        } else if (mType === 5) {
          base.id = safeStr(safeGet(rawObj, "id") !== undefined ? safeGet(rawObj, "id") : "", 64);
          base.image_id = safeGet(rawObj, "image_id") !== undefined ? String(safeGet(rawObj, "image_id")) : "";
          base.package_id = safeGet(rawObj, "package_id") !== undefined ? safeGet(rawObj, "package_id") : null;
          base.display_name = safeStr(safeGet(rawObj, "display_name") || "", 80);
          base.emoji_type = safeStr(safeGet(rawObj, "emoji_type") || "", 64);
          base.emoji_source = safeStr(safeGet(rawObj, "emoji_source") || "", 64);
          base.emoji_from = safeStr(safeGet(rawObj, "emoji_from") || "", 64);
          base.image_type = safeStr(safeGet(rawObj, "image_type") || "", 32);
          base.sticker_type = safeGet(rawObj, "sticker_type");
          base.width = safeGet(rawObj, "width");
          base.height = safeGet(rawObj, "height");
          const eu = sanitizeUrlObj(safeGet(rawObj, "url")) || sanitizeUrlObj(safeGet(rawObj, "animate_url"));
          if (eu) base.url = eu;
        } else if (mType === 30) {
          base.duration = safeGet(rawObj, "duration");
          base.width = safeGet(rawObj, "width");
          base.height = safeGet(rawObj, "height");
          const vObj = safeGet(rawObj, "video");
          if (vObj && typeof vObj === "object") {
            base.video = {
              vid: safeStr(safeGet(vObj, "vid") || "", 80),
              tkey: safeStr(safeGet(vObj, "tkey") || "", 120),
              md5: safeStr(safeGet(vObj, "md5") || "", 64),
              is_new_encrypt: safeGet(vObj, "is_new_encrypt"),
              has_skey: Boolean(safeGet(vObj, "skey"))
            };
          }
          const pObj = safeGet(rawObj, "poster");
          if (pObj && typeof pObj === "object") {
            const pUrls = safeGet(pObj, "origin_url_list") || safeGet(pObj, "medium_url_list") || safeGet(pObj, "url_lists");
            base.poster = {
              oid: safeStr(safeGet(pObj, "oid") || safeGet(pObj, "uri") || "", 200),
              has_skey: Boolean(safeGet(pObj, "skey")),
              url_count: Array.isArray(pUrls) ? pUrls.length : 0
            };
          }
        }
        return base;
      };
      const safeExtStr = (obj, k, fallback) => {
        const v = obj ? safeGet(obj, k) : undefined;
        return (v !== undefined && v !== null) ? String(v) : fallback;
      };
      const sendRespStatus = safeExtStr(ext, "s:send_response_status", null);
      const sendRespCheckCode = safeExtStr(ext, "s:send_response_check_code", null);
      const sendRespCheckMsg = ext ? safeStr(safeGet(ext, "s:send_response_check_msg"), 160) : null;
      const imCallbackStatusCode = safeExtStr(ext, "im_callback_status_code", null);
      const visibleCode = safeExtStr(ext, "visible_code", "");
      const selfVisibleExt = ext ? safeStr(safeGet(ext, "s:visible"), 64) : "";
      const isSelfVisibleOnly = Boolean(visibleCode === "1" || selfVisibleExt);
      foundMsg = {
        server_id: serverId,
        client_id: clientId,
        conversation_id: msgConvId,
        msg_type: typeof msgType === "number" ? msgType : null,
        is_from_me: typeof rawIsFromMe === "boolean" ? rawIsFromMe : null,
        sender_id: sender,
        sec_sender: secSender,
        sender_fiber: senderNick,
        created_at: toTimestampMs(safeGet(m, "createdAt")) || toTimestampMs(safeGet(m, "createTime")) || toTimestampMs(ext ? safeGet(ext, "s:server_message_create_time") : null),
        flight_status: typeof flightStatus === "number" ? flightStatus : null,
        server_status: typeof serverStatus === "number" ? serverStatus : null,
        is_delivered: flightStatus === 4 && !isSelfVisibleOnly,
        is_recalled: Boolean(safeGet(m, "isRecalled")),
        is_self_visible_only: isSelfVisibleOnly,
        im_callback_status_code: imCallbackStatusCode,
        send_response_status: sendRespStatus,
        send_response_check_code: sendRespCheckCode,
        send_response_check_msg: sendRespCheckMsg,
        is_group: convIsGroup !== null ? convIsGroup : (safeGet(m, "conversationBizType") === 2 || safeGet(m, "conversationType") === 2),
        parsed_content: buildParsedSummary(parsed, typeof msgType === "number" ? msgType : null),
        depth: d
      };
    }
    if (foundMsg && convIsGroup !== null) {
      foundMsg.is_group = convIsGroup;
    }
    return foundMsg;
  };

  const timeRe = /(刚刚|\d+秒前|\d+分钟前|\d+小时前|\d+天前|\d{2}:\d{2}|昨天(\s*\d{2}:\d{2})?|前天(\s*\d{2}:\d{2})?|\d{2}-\d{2})/;

  const isGenericChatTitle = (t) => {
    const s = safeStr(t, 120);
    if (!s) return true;
    const low = s.toLowerCase();
    if (s === "抖音" || s === "抖音聊天" || s === "消息" || s === "私信") return true;
    if (low === "douyin" || low === "douyin.com/chat" || low.includes("douyin.com/chat")) return true;
    if (/^抖音\s*[-–—|]/.test(s)) return true;
    return false;
  };

  const rectCenter = (r) => {
    const rx = (r && r.x !== undefined) ? Number(r.x) : Number((r && r.left) || 0);
    const ry = (r && r.y !== undefined) ? Number(r.y) : Number((r && r.top) || 0);
    return {
      x: Math.round((rx + Number((r && r.width) || 0) / 2) * 10) / 10,
      y: Math.round((ry + Number((r && r.height) || 0) / 2) * 10) / 10
    };
  };

  const extractDomBadges = (root) => {
    // Strictly separate real unread badge from 🔥 streak (heat_days)
    let heatDays = null;
    let heatRaw = "";
    const streakEl = root && typeof root.querySelector === "function"
      ? root.querySelector('[class*="Streak"][class*="Text"], [class*="streakContainer"], [class*="Streak"]')
      : null;
    if (streakEl && isVisible(streakEl, 4, 4)) {
      heatRaw = safeStr(streakEl.innerText || streakEl.textContent, 20);
      const m = heatRaw.match(/\d+/);
      if (m) heatDays = parseInt(m[0], 10);
    }
    let unread = "";
    const badgeNodes = querySafe(root, '.semi-badge-count, [class*="unreadCount"] .semi-badge-count, [class*="unreadCount"], [class*="UnreadCount"]');
    for (const b of badgeNodes) {
      if (!isVisible(b, 6, 6)) continue;
      if (b.closest && b.closest('[class*="streakContainer"], [class*="Streak"]')) continue;
      const txt = safeStr(b.innerText || b.textContent, 10);
      if (/^[1-9]\d{0,2}\+?$|^99\+$/.test(txt)) {
        unread = txt;
        break;
      }
    }
    const mutedDot = root && typeof root.querySelector === "function"
      ? root.querySelector('[class*="mutedUnread"], [class*="MutedUnread"]')
      : null;
    const mutedUnread = Boolean(mutedDot && isVisible(mutedDot, 4, 4));
    const failIcon = root && typeof root.querySelector === "function"
      ? root.querySelector('[class*="failIcon"], [class*="FailIcon"]')
      : null;
    const hasFailIcon = Boolean(failIcon && isVisible(failIcon, 6, 6));
    return { unread: unread, muted_unread: mutedUnread, heat_days: heatDays, heat_raw: heatRaw, has_fail_icon: hasFailIcon };
  };

  const extractCardLines = (root, badges) => {
    const rawLines = String((root && (root.innerText || root.textContent)) || "")
      .split("\n")
      .map(s => s.trim())
      .filter(Boolean);
    const filteredLines = [];
    let skipHeat = false;
    let skipUnread = false;
    for (const ln of rawLines) {
      if (!skipHeat && badges && badges.heat_days !== null && (ln === String(badges.heat_days) || (badges.heat_raw && ln === badges.heat_raw))) {
        skipHeat = true;
        continue;
      }
      if (!skipUnread && badges && badges.unread && ln === badges.unread) {
        skipUnread = true;
        continue;
      }
      filteredLines.push(ln);
    }
    let primaryTitle = filteredLines.length ? filteredLines[0] : (rawLines[0] || "");
    if (filteredLines.length && timeRe.test(filteredLines[0]) && rawLines.length && !timeRe.test(rawLines[0])) {
      primaryTitle = rawLines[0];
    }
    return { rawLines: rawLines, filteredLines: filteredLines, primaryTitle: safeStr(primaryTitle, 80) };
  };

  const isActiveConversationItem = (el) => {
    if (!el) return false;
    const hasActiveMarker = (node) => {
      if (!node) return false;
      const cls = typeof node.className === "string" ? node.className : "";
      if (/curConversation/i.test(cls)) return true;
      if (typeof node.getAttribute === "function") {
        if (
          node.getAttribute("aria-selected") === "true" ||
          node.getAttribute("aria-current") === "true" ||
          node.getAttribute("data-active") === "true"
        ) {
          return true;
        }
      }
      return false;
    };
    if (hasActiveMarker(el)) return true;
    if (el.parentElement && hasActiveMarker(el.parentElement)) {
      const siblings = querySafe(el.parentElement, '[data-e2e="conversation-item"]');
      if (siblings.length <= 1) return true;
    }
    if (typeof el.querySelector === "function") {
      try {
        if (el.querySelector('[class*="curConversation"], [aria-selected="true"]')) return true;
      } catch (_) {}
    }
    return false;
  };

  const readMessageConversationIdentity = (el) => {
    let f = getReactFiber(el);
    let convId = "";
    let convName = "";
    let convShortId = "";
    let toUserId = "";
    let toSecUid = "";
    let isGroup = null;
    let isStranger = null;
    for (let d = 0; d < 25 && f; d++, f = f.return) {
      const p = safeGet(f, "memoizedProps");
      if (!p || typeof p !== "object") continue;
      if (!convId) {
        const m = safeGet(p, "message") || safeGet(p, "msg");
        if (m && typeof m === "object") {
          const mid = safeStr(safeGet(m, "conversationId") || safeGet(m, "conversation_id") || "", 120);
          if (mid) convId = mid;
          if (!convShortId) {
            convShortId = safeStr(safeGet(m, "conversationShortId") || "", 40);
          }
          if (isStranger === null) {
            const rawMs = safeGet(m, "isStrangerMessage");
            if (typeof rawMs === "boolean") isStranger = rawMs;
          }
        }
      }
      const convObj = safeGet(p, "conversation")
        || (safeGet(p, "messageConfig") && safeGet(safeGet(p, "messageConfig"), "conversation"));
      if (convObj && typeof convObj === "object") {
        if (!convId) {
          const cid = safeStr(safeGet(convObj, "id") || safeGet(convObj, "conversationId") || "", 120);
          if (cid) convId = cid;
        }
        if (!convShortId) {
          convShortId = safeStr(safeGet(convObj, "shortId") || safeGet(convObj, "conversationShortId") || "", 40);
        }
        if (!toUserId) {
          toUserId = safeStr(safeGet(convObj, "toParticipantUserId") || "", 40);
        }
        if (!toSecUid) {
          toSecUid = safeStr(safeGet(convObj, "toParticipantSecUserId") || "", 120);
        }
        if (isGroup === null) {
          const bt = safeGet(convObj, "bizType");
          const ct = safeGet(convObj, "type");
          if (bt === 2 || ct === 2 || safeGet(convObj, "isGroup") === true) isGroup = true;
          else if (bt === 1 || ct === 1) isGroup = false;
        }
        if (isStranger === null) {
          const rawCs = safeGet(convObj, "isStrangerConversation");
          if (typeof rawCs === "boolean") isStranger = rawCs;
        }
        if (!convName) {
          const ci = safeGet(convObj, "coreInfo");
          const cn = safeStr((ci && safeGet(ci, "name")) || safeGet(convObj, "name") || "", 80);
          if (cn) convName = cn;
        }
      }
      if (convId && convName && convShortId && isStranger !== null && (isGroup === true || (toUserId && toSecUid))) break;
    }
    return {
      conversation_id: convId,
      conversation_name: convName,
      conv_short_id: convShortId,
      to_user_id: toUserId,
      to_sec_uid: toSecUid,
      is_group: isGroup,
      is_stranger: isStranger
    };
  };

  if (action === "find_visible_conversation") {
    const target = safeStr(opts.target || opts.chat_name || "", 120);
    const wantConvId = safeStr(opts.conversation_id || "", 120);
    if (!target && !wantConvId) {
      return { ok: true, found: false, ambiguous: false, reason: "empty_target" };
    }
    const isConvVis = (el) => {
      if (!isVisible(el, 10, 10)) return false;
      const r = el.getBoundingClientRect();
      return r.top >= 30 && r.bottom <= vh - 4;
    };

    // 1. Primary: native [data-e2e="conversation-item"] anchor.
    // Match ONLY via Fiber conversation.id / conversation.coreInfo.name OR primary title line (lines[0]).
    // NEVER scan arbitrary descendant div/span/p nodes (prevents last-message preview text misclicks!).
    const allConvItems = querySafe(document, '[data-e2e="conversation-item"]');
    const visConvItems = allConvItems.filter(isConvVis);

    if (visConvItems.length > 0) {
      const idMatches = [];
      const nameMatches = [];

      for (const item of visConvItems) {
        const fiber = readConversationFiber(item);
        const badges = extractDomBadges(item);
        const card = extractCardLines(item, badges);
        const convId = (fiber && fiber.id) ? fiber.id : "";
        const fiberName = (fiber && fiber.name) ? fiber.name : "";
        const domTitle = card.primaryTitle;
        const displayName = fiberName || domTitle;
        const pt = rectCenter(item.getBoundingClientRect());
        const rec = {
          x: pt.x,
          y: pt.y,
          name: displayName,
          dom_title: domTitle,
          fiber_name: fiberName,
          conversation_id: convId,
          is_group: fiber ? fiber.is_group : null,
          is_active: isActiveConversationItem(item)
        };

        if (wantConvId && convId && convId === wantConvId) {
          idMatches.push(rec);
        }
        if (target && ((fiberName && fiberName === target) || (domTitle && domTitle === target))) {
          if (!wantConvId || !convId || convId === wantConvId) {
            nameMatches.push(rec);
          }
        }
      }

      if (wantConvId) {
        if (idMatches.length === 1) {
          return Object.assign({ ok: true, found: true, ambiguous: false, matched_by: "conversation_id" }, idMatches[0]);
        }
        if (idMatches.length > 1) {
          return {
            ok: true,
            found: false,
            ambiguous: true,
            count: idMatches.length,
            name: target || idMatches[0].name,
            conversation_ids: idMatches.map(m => m.conversation_id).filter(Boolean)
          };
        }
        return { ok: true, found: false, ambiguous: false, reason: "conversation_id_not_visible" };
      }

      if (nameMatches.length === 1) {
        const m = nameMatches[0];
        const matchedBy = (m.fiber_name && m.fiber_name === target) ? "fiber_name" : "dom_title";
        return Object.assign({ ok: true, found: true, ambiguous: false, matched_by: matchedBy }, m);
      }
      if (nameMatches.length > 1) {
        return {
          ok: true,
          found: false,
          ambiguous: true,
          count: nameMatches.length,
          name: target,
          conversation_ids: nameMatches.map(m => m.conversation_id).filter(Boolean)
        };
      }
      // Visible [data-e2e="conversation-item"] cards exist and none matched -> NEVER fall through to generic DOM scan!
      return { ok: true, found: false, ambiguous: false, reason: "not_in_visible_items" };
    }

    // 2. Tightened fallback ONLY when zero visible [data-e2e="conversation-item"] exist
    // (e.g., /chat search results popover where conversation-item list is hidden 0x0).
    if (!target) {
      return { ok: true, found: false, ambiguous: false, reason: "no_visible_conv_items" };
    }
    const previewClassRe = /(?:preview|snippet|lastMsg|lastMessage|subTitle|subtitle|desc|summary|time|msgContent|messageText)/i;
    const sectionHeaderRe = /^(联系人|好友|群聊|聊天记录|综合|用户|更多|搜索结果)$/;
    const rawEls = querySafe(document, "div,span,p,li").filter(e => {
      if (!isConvVis(e)) return false;
      if (e.closest && e.closest('[data-e2e="conversation-item"], [data-e2e="msg-item-content"], [data-e2e="msg-input"], input, textarea, [contenteditable="true"], [role="searchbox"]')) {
        return false;
      }
      if (e.children && e.children.length > 2) return false;
      const cls = typeof e.className === "string" ? e.className : "";
      if (previewClassRe.test(cls)) return false;
      const r = e.getBoundingClientRect();
      if (r.left >= vw * 0.42 || r.height > 48) return false;
      return safeStr(e.innerText || e.textContent, 120) === target;
    });

    const rowMap = new Map();
    for (const el of rawEls) {
      let row = el;
      let cur = el.parentElement;
      for (let d = 0; d < 5 && cur && cur !== document.body; d++, cur = cur.parentElement) {
        if (!isConvVis(cur)) break;
        const cr = cur.getBoundingClientRect();
        if (cr.left < vw * 0.42 && cr.width >= 100 && cr.width <= vw * 0.45 && cr.height >= 36 && cr.height <= 110) {
          const curFirst = String(cur.innerText || cur.textContent || "").split("\n").map(s => s.trim()).filter(Boolean)[0] || "";
          if (sectionHeaderRe.test(curFirst)) break;
          row = cur;
        }
      }
      const rowLines = String(row.innerText || row.textContent || "").split("\n").map(s => s.trim()).filter(Boolean);
      if (rowLines.length && rowLines[0] !== target) continue;
      const rr = row.getBoundingClientRect();
      const rowKey = Math.round(rr.top / 20);
      if (!rowMap.has(rowKey)) {
        const fiber = readConversationFiber(row) || readConversationFiber(el);
        const convId = (fiber && fiber.id) ? fiber.id : "";
        if (wantConvId && convId !== wantConvId) continue;
        const pt = rectCenter(rr);
        rowMap.set(rowKey, {
          x: pt.x,
          y: pt.y,
          name: (fiber && fiber.name) || target,
          conversation_id: convId,
          is_group: fiber ? fiber.is_group : null,
          is_active: isActiveConversationItem(row)
        });
      }
    }

    const fbMatches = Array.from(rowMap.values());
    if (fbMatches.length === 1) {
      return Object.assign({ ok: true, found: true, ambiguous: false, matched_by: "search_fallback" }, fbMatches[0]);
    }
    if (fbMatches.length > 1) {
      return {
        ok: true,
        found: false,
        ambiguous: true,
        count: fbMatches.length,
        name: target,
        conversation_ids: fbMatches.map(m => m.conversation_id).filter(Boolean)
      };
    }
    return { ok: true, found: false, ambiguous: false, reason: "not_found" };
  }

  if (action === "probe_open_chat") {
    const rawTitle = safeStr(document.title, 120);
    const nonGenericTitle = isGenericChatTitle(rawTitle) ? "" : rawTitle;

    // 1. Right-pane message bubbles ([data-e2e="msg-item-content"]) + Fiber message.conversationId
    const msgNodes = querySafe(document, '[data-e2e="msg-item-content"]');
    const msgCount = msgNodes.length;
    let msgConvId = "";
    let msgConvName = "";
    let msgConvShortId = "";
    let msgToUserId = "";
    let msgToSecUid = "";
    let msgIsGroup = null;
    let msgIsStranger = null;
    if (msgNodes.length > 0) {
      const sampleIdxs = [0];
      if (msgNodes.length > 1) sampleIdxs.push(msgNodes.length - 1);
      if (msgNodes.length > 2) sampleIdxs.push(1);
      for (const idx of sampleIdxs) {
        const mi = readMessageConversationIdentity(msgNodes[idx]);
        if (!msgConvId && mi.conversation_id) msgConvId = mi.conversation_id;
        if (!msgConvName && mi.conversation_name) msgConvName = mi.conversation_name;
        if (!msgConvShortId && mi.conv_short_id) msgConvShortId = mi.conv_short_id;
        if (!msgToUserId && mi.to_user_id) msgToUserId = mi.to_user_id;
        if (!msgToSecUid && mi.to_sec_uid) msgToSecUid = mi.to_sec_uid;
        if (msgIsGroup === null && mi.is_group !== null) msgIsGroup = mi.is_group;
        if (msgIsStranger === null && mi.is_stranger !== null) msgIsStranger = mi.is_stranger;
        if (msgConvId && msgConvName && msgToUserId && msgToSecUid && msgIsStranger !== null) break;
      }
    }

    // 2. Right-pane composer input ([data-e2e="msg-input"]) + optional ancestor Fiber
    const msgInput = typeof document.querySelector === "function" ? document.querySelector('[data-e2e="msg-input"]') : null;
    let hasInput = false;
    let inputConvId = "";
    let inputConvName = "";
    let inputConvShortId = "";
    let inputToUserId = "";
    let inputToSecUid = "";
    let inputIsGroup = null;
    let inputIsStranger = null;
    if (msgInput) {
      hasInput = isVisible(msgInput, 80, 20);
      const inFiber = readConversationFiber(msgInput);
      if (inFiber) {
        inputConvId = inFiber.id || "";
        inputConvName = inFiber.name || "";
        inputConvShortId = inFiber.short_id || "";
        inputToUserId = inFiber.to_user_id || "";
        inputToSecUid = inFiber.to_sec_uid || "";
        inputIsGroup = typeof inFiber.is_group === "boolean" ? inFiber.is_group : null;
        inputIsStranger = Boolean(inFiber.is_stranger);
      }
    }

    // 3. Left-sidebar active/selected conversation item (curConversation / aria-selected="true")
    const convItems = querySafe(document, '[data-e2e="conversation-item"]');
    const activeItems = convItems.filter(isActiveConversationItem);
    const activeItem = activeItems.find(el => isVisible(el, 10, 10)) || activeItems[0] || null;
    let sidebarActiveConvId = "";
    let sidebarActiveFiberName = "";
    let sidebarActiveDomTitle = "";
    let sidebarActiveConvShortId = "";
    let sidebarActiveToUserId = "";
    let sidebarActiveToSecUid = "";
    let sidebarActiveIsGroup = null;
    let sidebarActiveIsStranger = false;
    if (activeItem) {
      const sf = readConversationFiber(activeItem);
      const sb = extractDomBadges(activeItem);
      const sc = extractCardLines(activeItem, sb);
      sidebarActiveConvId = (sf && sf.id) ? sf.id : "";
      sidebarActiveFiberName = (sf && sf.name) ? sf.name : "";
      sidebarActiveDomTitle = sc.primaryTitle || "";
      sidebarActiveConvShortId = (sf && sf.short_id) ? sf.short_id : "";
      sidebarActiveToUserId = (sf && sf.to_user_id) ? sf.to_user_id : "";
      sidebarActiveToSecUid = (sf && sf.to_sec_uid) ? sf.to_sec_uid : "";
      sidebarActiveIsGroup = sf && typeof sf.is_group === "boolean" ? sf.is_group : null;
      sidebarActiveIsStranger = Boolean(sf && sf.is_stranger);
    }
    const sidebarActiveName = sidebarActiveFiberName || sidebarActiveDomTitle;

    // 4. Right-pane chat header title (if visible and non-empty)
    let headerTitle = "";
    let headerConvId = "";
    const uiNoiseRe = /^(消息|私信|搜索|取消|设置|举报|更多|群公告|群成员|群聊信息|聊天信息|发送|表情|图片|语音|视频|抖音)$/;
    const headerCands = querySafe(
      document,
      '[data-e2e="chat-header"], [data-e2e="conversation-title"], [data-e2e="chat-title"], ' +
      '#chat-main header, [class*="chatHeader"], [class*="ChatHeader"], ' +
      '[class*="conversationHeader"], [class*="ConversationHeader"], ' +
      '[class*="chatTitle"], [class*="ChatTitle"], [class*="headerTitle"], [class*="HeaderTitle"]'
    );
    for (const hc of headerCands) {
      if (!isVisible(hc, 8, 10)) continue;
      if (hc.closest && hc.closest('[data-e2e="conversation-item"], [data-e2e="msg-item-content"], [data-e2e="msg-input"], #douyin-header')) {
        continue;
      }
      const hr = hc.getBoundingClientRect();
      if (hr.left < vw * 0.18 || hr.top > vh * 0.24 || hr.height > 100) continue;
      const hLines = String(hc.innerText || hc.textContent || "").split("\n").map(s => s.trim()).filter(Boolean);
      const candLine = hLines.find(ln => ln && ln.length <= 80 && !uiNoiseRe.test(ln) && !isGenericChatTitle(ln)) || "";
      if (candLine) {
        headerTitle = safeStr(candLine, 80);
        const hf = readConversationFiber(hc);
        if (hf && hf.id) headerConvId = hf.id;
        break;
      }
    }

    // Detect mid-transition conflict: right-pane rendered messages still belong to a different
    // conversation than the newly highlighted left-sidebar item!
    const paneSidebarConflict = Boolean(
      msgCount > 0 && msgConvId && sidebarActiveConvId && msgConvId !== sidebarActiveConvId
    );

    // Graded active conversation ID:
    // right-pane message Fiber > right-pane input/header Fiber > active sidebar Fiber
    const activeConvId = msgConvId || inputConvId || headerConvId || sidebarActiveConvId || "";

    // Graded active conversation name candidates (omit sidebar name during pane/sidebar conflict)
    const activeConvNames = [];
    const pushName = (v) => {
      const s = safeStr(v, 80);
      if (s && !activeConvNames.includes(s)) {
        activeConvNames.push(s);
      }
    };
    if (!paneSidebarConflict) {
      pushName(sidebarActiveFiberName);
      pushName(sidebarActiveDomTitle);
    }
    pushName(msgConvName);
    pushName(inputConvName);
    pushName(headerTitle);
    pushName(nonGenericTitle);

    const activeConvName = activeConvNames.length ? activeConvNames[0] : "";

    // Count visible sidebar items sharing activeConvName (prevents already_open short-circuit on duplicate names)
    let activeNameDupCount = 0;
    if (activeConvName && convItems.length > 1) {
      for (const item of convItems) {
        if (!isVisible(item, 10, 10)) continue;
        const sf = readConversationFiber(item);
        const sb = extractDomBadges(item);
        const sc = extractCardLines(item, sb);
        const fn = (sf && sf.name) ? sf.name : "";
        const dt = sc.primaryTitle || "";
        if ((fn && fn === activeConvName) || (dt && dt === activeConvName)) {
          activeNameDupCount++;
        }
      }
    }

    const activeConvShortId = msgConvShortId || inputConvShortId || (paneSidebarConflict ? "" : sidebarActiveConvShortId) || "";
    const activeToUserId = msgToUserId || inputToUserId || (paneSidebarConflict ? "" : sidebarActiveToUserId) || "";
    const activeToSecUid = msgToSecUid || inputToSecUid || (paneSidebarConflict ? "" : sidebarActiveToSecUid) || "";
    const activeIsGroup = msgIsGroup !== null
      ? msgIsGroup
      : (inputIsGroup !== null ? inputIsGroup : (paneSidebarConflict ? null : sidebarActiveIsGroup));
    const activeIsStranger = msgIsStranger !== null
      ? msgIsStranger
      : (inputIsStranger !== null ? inputIsStranger : (paneSidebarConflict ? false : sidebarActiveIsStranger));

    return {
      ok: true,
      title: rawTitle,
      non_generic_title: nonGenericTitle,
      has_list: Boolean(msgCount > 0 || hasInput),
      msg_count: msgCount,
      has_input: hasInput,
      active_conversation_id: activeConvId,
      active_conv_short_id: activeConvShortId,
      active_to_user_id: activeToUserId,
      active_to_sec_uid: activeToSecUid,
      active_is_group: activeIsGroup,
      active_is_stranger: Boolean(activeIsStranger),
      active_conversation_name: activeConvName,
      active_conversation_names: activeConvNames,
      active_name_duplicate_count: activeNameDupCount,
      msg_conv_id: msgConvId,
      input_conv_id: inputConvId,
      sidebar_active_conv_id: sidebarActiveConvId,
      sidebar_active_name: sidebarActiveName,
      header_title: headerTitle,
      pane_sidebar_conflict: paneSidebarConflict
    };
  }

  if (action === "conversation_context") {
    // Internal read-only context for native IM sending (never emitted by check-inbox / read-chat).
    const wantConvId = safeStr(opts.conversation_id || "", 120);
    const matchesWant = (c) => {
      if (!c || typeof c !== "object") return false;
      const cid = safeStr(safeGet(c, "id") || "", 120);
      if (!cid) return false;
      return !wantConvId || cid === wantConvId;
    };
    let conv = null;
    try {
      const cs = window.conversationStore;
      if (cs && typeof cs === "object") {
        if (wantConvId && cs.conversationMap && typeof cs.conversationMap.get === "function") {
          const hit = cs.conversationMap.get(wantConvId) || null;
          if (matchesWant(hit)) conv = hit;
        }
        if (!conv && matchesWant(cs.curConversation)) {
          conv = cs.curConversation;
        }
      }
    } catch (_) {}
    if (!conv) {
      const nodes = querySafe(document, '[data-e2e="msg-item-content"], [data-e2e="msg-input"]');
      for (const nd of nodes.slice(0, 4)) {
        let f = getReactFiber(nd);
        for (let d = 0; d < 25 && f; d++, f = f.return) {
          const p = safeGet(f, "memoizedProps");
          if (!p || typeof p !== "object") continue;
          const c = safeGet(p, "conversation") || (safeGet(p, "messageConfig") && safeGet(safeGet(p, "messageConfig"), "conversation"));
          if (matchesWant(c)) {
            conv = c;
            break;
          }
        }
        if (conv) break;
      }
    }
    if (!conv) {
      return {
        ok: false,
        error: "conversation_context_not_found",
        requested_conversation_id: wantConvId
      };
    }
    let ctxOpt = null;
    try {
      const ctx = typeof safeGet(conv, "getContext") === "function" ? conv.getContext() : null;
      ctxOpt = ctx && typeof ctx.option === "object" ? ctx.option : null;
    } catch (_) {}
    const ci = safeGet(conv, "coreInfo");
    const cType = safeGet(conv, "type");
    const cBizType = safeGet(conv, "bizType");
    const cInboxType = safeGet(conv, "inboxType");
    return {
      ok: true,
      conversation_id: safeStr(safeGet(conv, "id") || "", 120),
      conv_short_id: safeStr(safeGet(conv, "shortId") || "", 40),
      conv_type: typeof cType === "number" ? cType : (typeof cBizType === "number" ? cBizType : 1),
      biz_type: typeof cBizType === "number" ? cBizType : null,
      inbox_type: typeof cInboxType === "number" ? cInboxType : 0,
      ticket: safeStr(safeGet(conv, "ticket") || "", 512),
      conversation_name: safeStr((ci && safeGet(ci, "name")) || safeGet(conv, "name") || "", 80),
      is_group: (cBizType === 2) || (cType === 2) || (safeGet(conv, "isGroup") === true),
      device_id: ctxOpt ? safeStr(safeGet(ctxOpt, "deviceId") || "", 64) : "",
      user_id: ctxOpt ? safeStr(safeGet(ctxOpt, "userId") || "", 64) : "",
      app_id: ctxOpt && typeof safeGet(ctxOpt, "appId") === "number" ? safeGet(ctxOpt, "appId") : 6383,
      device_platform: ctxOpt ? safeStr(safeGet(ctxOpt, "devicePlatform") || "douyin_pc", 40) : "douyin_pc",
      auth_type: ctxOpt && typeof safeGet(ctxOpt, "authType") === "number" ? safeGet(ctxOpt, "authType") : 1,
      biz: ctxOpt ? safeStr(safeGet(ctxOpt, "biz") || "douyin_web", 40) : "douyin_web"
    };
  }

  if (action === "search_mode") {
    // Sticky search mode detection WITHOUT hardlocking CSS Modules classes
    const searchInput = querySafe(document, 'input[placeholder*="搜索"], input[type="search"], [role="searchbox"]')
      .find(el => {
        if (!isVisible(el, 60, 16)) return false;
        const r = el.getBoundingClientRect();
        return r.left < vw * 0.45 && r.top < vh * 0.25;
      }) || null;
    const cancelBtn = querySafe(document, 'button, [role="button"], span, div')
      .find(el => {
        if (!isVisible(el, 16, 12)) return false;
        const r = el.getBoundingClientRect();
        if (r.left > vw * 0.45 || r.top > vh * 0.25 || r.width > 90 || r.height > 50) return false;
        return safeStr(el.innerText || el.textContent, 12) === "取消";
      }) || null;
    const convItems = querySafe(document, '[data-e2e="conversation-item"]');
    const visibleConvCount = convItems.filter(el => isVisible(el, 100, 36)).length;
    const listHidden = convItems.length > 0 && visibleConvCount === 0;
    const inSearchMode = Boolean(cancelBtn || listHidden);
    let cancelPt = null;
    if (cancelBtn) {
      const r = cancelBtn.getBoundingClientRect();
      cancelPt = { x: Math.round((r.left + r.width / 2) * 10) / 10, y: Math.round((r.top + r.height / 2) * 10) / 10 };
    }
    return {
      ok: true,
      in_search_mode: inSearchMode,
      list_hidden: listHidden,
      visible_conv_count: visibleConvCount,
      has_search_input: Boolean(searchInput),
      cancel_point: cancelPt
    };
  }

  if (action === "scroller") {
    // Live verified: 3rd ancestor of [data-e2e="conversation-item"] is the left scroll container
    const firstConv = querySafe(document, '[data-e2e="conversation-item"]').find(el => isVisible(el, 100, 36));
    let sc = null;
    let degradedVia = null;
    if (firstConv) {
      let cur = firstConv.parentElement;
      for (let d = 0; d < 6 && cur && cur !== document.body; d++, cur = cur.parentElement) {
        const cs = getStyle(cur);
        if (/(auto|scroll|overlay)/.test(String(cs.overflowY || "")) && cur.scrollHeight > cur.clientHeight + 8) {
          sc = cur;
          break;
        }
      }
    }
    if (!sc) {
      degradedVia = "geometry_left_scroll_scan";
      const cands = querySafe(document, "div, ul").filter(el => {
        if (!isVisible(el, vw * 0.12, vh * 0.22)) return false;
        const r = el.getBoundingClientRect();
        const cs = getStyle(el);
        return r.left < vw * 0.35 && r.right <= vw * 0.45 &&
          /(auto|scroll|overlay)/.test(String(cs.overflowY || "")) &&
          el.scrollHeight > el.clientHeight + 8;
      });
      cands.sort((a, b) => (b.getBoundingClientRect().height * b.getBoundingClientRect().width) - (a.getBoundingClientRect().height * a.getBoundingClientRect().width));
      sc = cands[0] || null;
    }
    if (!sc) return { ok: false, found: false, reason: "left_scroller_not_found" };
    const r = sc.getBoundingClientRect();
    const visT = Math.max(40, r.top);
    const visB = Math.min(vh - 10, r.bottom);
    return {
      ok: true,
      found: true,
      degraded_via: degradedVia,
      px: Math.round((r.left + r.width / 2) * 10) / 10,
      py: Math.round(((visT + visB) / 2) * 10) / 10,
      scroll_top: Math.round(sc.scrollTop || 0),
      scroll_height: Math.round(sc.scrollHeight || 0),
      client_height: Math.round(sc.clientHeight || 0),
      max_top: Math.max(0, Math.round((sc.scrollHeight || 0) - (sc.clientHeight || 0)))
    };
  }

  if (action === "inbox") {
    const limit = Math.max(1, Math.min(50, Number(opts.limit) || 15));
    const noiseRe = /^(保存登录信息|批量管理|日期筛选|消息|友情链接|站点地图|下载抖音|抖音电商|电子营业执照|京ICP|｜)/;

    const convItems = querySafe(document, '[data-e2e="conversation-item"]')
      .filter(el => {
        if (!isVisible(el, 120, 36)) return false;
        const r = el.getBoundingClientRect();
        return r.top >= 30 && r.bottom <= vh + 20;
      })
      .sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);

    const conversations = [];
    let degradedVia = null;

    if (convItems.length) {
      for (const el of convItems.slice(0, limit)) {
        const fiber = readConversationFiber(el);
        const badges = extractDomBadges(el);
        const card = extractCardLines(el, badges);
        const filteredLines = card.filteredLines;
        const timeIdx = filteredLines.findIndex(x => timeRe.test(x));
        const domName = card.primaryTitle;
        const timeStr = timeIdx >= 0 ? filteredLines[timeIdx] : "";
        const preview = timeIdx >= 0 ? filteredLines.slice(timeIdx + 1).join(" ") : filteredLines.slice(1).join(" ");
        const name = (fiber && fiber.name) || domName;
        if (!name || noiseRe.test(name)) continue;

        let unreadStr = badges.unread;
        if (!unreadStr && fiber && typeof fiber.unread_count === "number" && fiber.unread_count > 0 && !fiber.is_muted) {
          unreadStr = fiber.unread_count > 99 ? "99+" : String(fiber.unread_count);
        }
        const mutedUnread = badges.muted_unread || Boolean(fiber && fiber.is_muted && typeof fiber.unread_count === "number" && fiber.unread_count > 0);
        const r = el.getBoundingClientRect();

        conversations.push({
          name: safeStr(name, 80),
          unread: unreadStr,
          unread_count_fiber: fiber ? fiber.unread_count : null,
          muted_unread: mutedUnread,
          is_muted: fiber ? fiber.is_muted : mutedUnread,
          heat_days: badges.heat_days,
          is_group: fiber ? fiber.is_group : null,
          is_stranger: fiber ? fiber.is_stranger : false,
          conversation_id: fiber ? fiber.id : "",
          conv_short_id: fiber ? fiber.short_id : "",
          to_user_id: fiber ? fiber.to_user_id : "",
          to_sec_uid: fiber ? fiber.to_sec_uid : "",
          has_fail_icon: badges.has_fail_icon,
          time: safeStr(timeStr, 40),
          preview: safeStr(preview, 90),
          source: fiber ? "data-e2e+fiber" : "data-e2e+dom",
          center: rectCenter(r)
        });
      }
    } else {
      degradedVia = "geometry_zone_fallback";
      const isChatPath = Boolean(window.location && String(window.location.pathname || "").startsWith("/chat"));
      const rows = querySafe(document, "div, li").filter(el => {
        if (!isVisible(el, 150, 44)) return false;
        const r = el.getBoundingClientRect();
        if (r.height > 110) return false;
        const inZone = isChatPath
          ? (r.left >= 0 && r.left < vw * 0.32 && r.top >= 40)
          : (r.left >= vw * 0.58 && r.top >= 50);
        if (!inZone) return false;
        const t = safeStr(el.innerText || el.textContent, 200);
        return Boolean(t && timeRe.test(t) && !noiseRe.test(t) && !t.includes("隐私设置"));
      });
      const byY = new Map();
      for (const el of rows) {
        const r = el.getBoundingClientRect();
        const key = Math.round(r.top / 20);
        const badges = extractDomBadges(el);
        const lines = String(el.innerText || el.textContent || "").split("\n").map(s => s.trim()).filter(Boolean);
        const prev = byY.get(key);
        if (!prev || lines.length >= prev.lines.length) {
          byY.set(key, { y: r.top, lines: lines, badges: badges, r: r });
        }
      }
      for (const row of Array.from(byY.values()).sort((a, b) => a.y - b.y).slice(0, limit)) {
        const tIdx = row.lines.findIndex(x => timeRe.test(x));
        const name = row.lines[0] || "";
        if (!name || noiseRe.test(name)) continue;
        conversations.push({
          name: safeStr(name, 80),
          unread: row.badges.unread,
          unread_count_fiber: null,
          muted_unread: row.badges.muted_unread,
          is_muted: row.badges.muted_unread,
          heat_days: row.badges.heat_days,
          is_group: null,
          is_stranger: false,
          conversation_id: "",
          conv_short_id: "",
          to_user_id: "",
          to_sec_uid: "",
          has_fail_icon: row.badges.has_fail_icon,
          time: tIdx >= 0 ? safeStr(row.lines[tIdx], 40) : "",
          preview: safeStr(tIdx >= 0 ? row.lines.slice(tIdx + 1).join(" ") : row.lines.slice(1).join(" "), 90),
          source: "geometry_fallback",
          center: { x: Math.round((row.r.left + row.r.width / 2) * 10) / 10, y: Math.round((row.r.top + row.r.height / 2) * 10) / 10 }
        });
      }
    }

    // Header unread badges using relative viewport coordinates (right 35% of header, never r.left > 1000!)
    const headerBadges = [];
    const headerRoot = document.querySelector("#douyin-header, header");
    if (headerRoot) {
      for (const el of querySafe(headerRoot, "*")) {
        const t = safeStr(el.innerText || el.textContent, 8);
        if (!/^[1-9]\d{0,2}$|^99\+$/.test(t)) continue;
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0 && r.left >= vw * 0.60 && r.top <= vh * 0.15) {
          if (!headerBadges.includes(t)) headerBadges.push(t);
        }
      }
    }

    return {
      ok: true,
      degraded: Boolean(degradedVia),
      degraded_via: degradedVia,
      anchor_count: convItems.length,
      header_badges: headerBadges,
      conversations: conversations
    };
  }

  // action === "messages" or "snapshot_baseline"
  // Live Discovery 2: [data-e2e="msg-item-content"] is the native anchor for every message bubble!
  const findMessageListAndBoxes = () => {
    const contentAnchors = querySafe(document, '[data-e2e="msg-item-content"]');
    let listEl = null;
    let boxes = [];
    let degradedVia = null;

    if (contentAnchors.length) {
      // Walk up from first anchor to find the scrollable column-reverse/vertical list container
      let cur = contentAnchors[0].parentElement;
      for (let d = 0; d < 8 && cur && cur !== document.body; d++, cur = cur.parentElement) {
        const cs = getStyle(cur);
        if (/(auto|scroll|overlay)/.test(String(cs.overflowY || "")) || String(cs.flexDirection || "").includes("column-reverse")) {
          if (cur.querySelectorAll('[data-e2e="msg-item-content"]').length === contentAnchors.length) {
            listEl = cur;
            break;
          }
        }
      }
      if (!listEl) {
        listEl = document.querySelector('.messageMessageListlist') || contentAnchors[0].parentElement?.parentElement || document.body;
      }
      // Each message box is the direct child of listEl that contains a msg-item-content
      const seenBoxes = new Set();
      for (const anchor of contentAnchors) {
        let box = anchor;
        while (box && box.parentElement && box.parentElement !== listEl) {
          box = box.parentElement;
        }
        if (box && !seenBoxes.has(box)) {
          seenBoxes.add(box);
          boxes.push({ box: box, content: anchor });
        }
      }
    } else {
      degradedVia = "legacy_message_list_fallback";
      listEl = document.querySelector('.messageMessageListlist');
      if (listEl) {
        const rawBoxes = querySafe(listEl, '.messageMessageBoxmessageBox');
        boxes = rawBoxes.map(b => ({ box: b, content: b.querySelector('[data-e2e="msg-item-content"]') || b }));
      }
    }
    return { listEl: listEl, boxes: boxes, degradedVia: degradedVia };
  };

  const found = findMessageListAndBoxes();
  if (!found.listEl) {
    return { ok: false, error: "message_list_not_found", total_boxes: 0, items: [] };
  }

  const listRect = found.listEl.getBoundingClientRect();
  const listCs = getStyle(found.listEl);
  const isColumnReverse = String(listCs.flexDirection || "").includes("column-reverse");
  const listWidth = Math.max(1, listRect.width || vw * 0.7);
  const limit = Math.max(1, Math.min(200, Number(opts.limit) || 30));

  const failSel = ".ContentSideSendStatusretry, .ContentSideSendStatustoRetry, .ContentSideSendStatusicon, [class*='SendStatus'][class*='retry'], [class*='SendStatus'][class*='fail'], [aria-label*='重发'], [title*='重发']";
  const sendingSel = ".ContentSideSendStatussending, .ContentSideSendStatussendingText, .im-saas-message-spin, .semi-spin-wrapper, [class*='SendStatus'][class*='sending']";
  const sendedSel = ".ContentSideSendStatussended";

  let isGroup = Boolean(document.querySelector('#semiTabannouncement, #semiTabPanelannouncement, [class*="groupMember"], [class*="GroupMember"]'));
  const memberMap = {};
  let totalErrorIcons = 0;
  let selfCount = 0;
  const items = [];
  const timeSepRe = /^(?:刚刚|\d+秒前|\d+分钟前|\d+小时前|\d+天前|\d{1,2}:\d{2}|(?:昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天])(?:\s*\d{1,2}:\d{2})?|\d{2,4}[-年/]\d{1,2}[-月/]\d{1,2}日?(?:\s*\d{1,2}:\d{2})?)$/;

  const extractDomContentWithoutRef = (contentEl, refEl, quotedText) => {
    if (!contentEl) return "";
    if (refEl && typeof contentEl.cloneNode === "function") {
      try {
        const clone = contentEl.cloneNode(true);
        if (clone && typeof clone.querySelectorAll === "function") {
          for (const rn of Array.from(clone.querySelectorAll('[data-e2e="msg-item-reference"]'))) {
            if (typeof rn.remove === "function") rn.remove();
            else if (rn.parentElement && typeof rn.parentElement.removeChild === "function") rn.parentElement.removeChild(rn);
          }
          return safeStr(clone.innerText !== undefined ? clone.innerText : clone.textContent, 500);
        }
      } catch (_) {}
    }
    let raw = safeStr(contentEl.innerText !== undefined ? contentEl.innerText : contentEl.textContent, 500);
    if (quotedText && raw.includes(quotedText)) {
      raw = raw.replace(quotedText, "").trim();
    }
    return safeStr(raw, 500);
  };

  for (let i = 0; i < found.boxes.length; i++) {
    const entry = found.boxes[i];
    const box = entry.box;
    const content = entry.content;
    const fiber = readMessageFiber(content, memberMap) || readMessageFiber(box, memberMap);
    if (fiber && fiber.is_group === true) isGroup = true;

    // Zero-class geometry self/other fallback (Live Discovery 2):
    // self: avatar right of content (avatar.x > content.x) & content center ratio > 0.5
    const cr = content.getBoundingClientRect();
    const contentCenterRatio = (cr.left + cr.width / 2 - listRect.left) / listWidth;
    const avatarEl = box.querySelector('img[class*="avatar"], img[class*="Avatar"], .semi-avatar img, img, [role="img"]');
    let geomIsFromMe = contentCenterRatio > 0.52;
    if (avatarEl && isVisible(avatarEl, 12, 12) && cr.width > 0) {
      const ar = avatarEl.getBoundingClientRect();
      if (Math.abs(ar.left - cr.left) > 20) {
        geomIsFromMe = ar.left > cr.left;
      }
    }

    const isFromMe = (fiber && fiber.is_from_me !== null) ? fiber.is_from_me : geomIsFromMe;
    if (isFromMe) selfCount++;

    const rawAvatarAlt = avatarEl && avatarEl.getAttribute
      ? safeStr(avatarEl.getAttribute("alt") || avatarEl.getAttribute("title") || "", 60)
      : "";
    const avatarAlt = /^(?:avatar|user|头像|用户头像)$/i.test(rawAvatarAlt) ? "" : rawAvatarAlt;

    // Extract DOM sender nickname & DOM time separator outside [data-e2e="msg-item-content"]
    let senderDom = "";
    const explicitNameEl = box.querySelector('[class*="avatarName"], [class*="AvatarName"], [data-e2e="msg-sender-name"]');
    if (explicitNameEl && isVisible(explicitNameEl, 4, 4)) {
      senderDom = safeStr(explicitNameEl.innerText || explicitNameEl.textContent, 60);
    }
    let timeDom = "";
    const explicitTimeEl = box.querySelector('[class*="timeLayout"], [class*="TimeLayout"], time');
    if (explicitTimeEl && isVisible(explicitTimeEl, 4, 4)) {
      timeDom = safeStr(explicitTimeEl.innerText || explicitTimeEl.textContent, 40);
    }
    if (!senderDom || !timeDom) {
      for (const el of querySafe(box, "span, div, p")) {
        if (el === content || (content.contains && content.contains(el))) continue;
        if (el.closest && el.closest('[data-e2e="msg-item-content"], [data-e2e="msg-item-reference"]')) continue;
        if (el.children && el.children.length > 0) continue;
        if (!isVisible(el, 4, 4)) continue;
        const txt = safeStr(el.innerText || el.textContent, 60);
        if (!txt) continue;
        if (!timeDom && timeSepRe.test(txt)) {
          timeDom = txt;
          continue;
        }
        if (!senderDom && !isFromMe && !timeSepRe.test(txt) && txt.length <= 32 && !/^(?:已送达|已读|重发|!|！)$/.test(txt)) {
          const er = el.getBoundingClientRect();
          if (cr.top > 0 && er.bottom <= cr.top + 8) {
            senderDom = txt;
          }
        }
      }
    }
    if (fiber && fiber.sender_id && senderDom && !memberMap[fiber.sender_id]) {
      memberMap[fiber.sender_id] = senderDom;
    }

    const hasFailedIcon = Boolean(querySafe(box, failSel).some(el => isVisible(el, 6, 6)));
    if (hasFailedIcon) totalErrorIcons++;
    const isSending = Boolean(querySafe(box, sendingSel).some(el => isVisible(el, 6, 6)));
    const hasSendedBadge = Boolean(querySafe(box, sendedSel).some(el => isVisible(el, 4, 4)));

    const refEl = box.querySelector('[data-e2e="msg-item-reference"]');
    const quotedText = refEl ? safeStr(refEl.innerText || refEl.textContent, 200) : "";

    const rawTextDom = extractDomContentWithoutRef(content, refEl, quotedText);
    const fiberText = (fiber && fiber.parsed_content && fiber.parsed_content.text) ? fiber.parsed_content.text : "";
    const hasImgBubble = Boolean(querySafe(content, "img").some(img => {
      const ir = img.getBoundingClientRect();
      return ir.width >= 40 && ir.height >= 40;
    }));

    let kind = "text";
    if (fiber && fiber.msg_type === 77) kind = "share_aweme";
    else if (fiber && fiber.msg_type === 17) kind = "voice";
    else if (fiber && fiber.msg_type === 150) kind = "file";
    else if (fiber && fiber.msg_type === 5) kind = "emoji";
    else if (fiber && fiber.msg_type === 30) kind = "video";
    else if (fiber && (fiber.msg_type === 27 || fiber.msg_type === 111)) kind = "image";
    else if (hasImgBubble && !fiberText && !rawTextDom) kind = "image";
    else if (!rawTextDom && !fiberText) kind = "other";

    const isSelfVisibleOnly = Boolean(fiber && fiber.is_self_visible_only);
    const imCallbackCode = fiber ? fiber.im_callback_status_code : null;
    const hasCallbackReject = Boolean(imCallbackCode !== null && imCallbackCode !== "" && imCallbackCode !== "0");
    const msgId = (fiber && (fiber.server_id || fiber.client_id)) || "";
    const delivered = Boolean(
      !hasFailedIcon && !isSending && !isSelfVisibleOnly && !hasCallbackReject && (
        (fiber && fiber.is_delivered) ||
        (fiber && Boolean(fiber.server_id)) ||
        hasSendedBadge
      )
    );
    const contentRect = {
      x: Math.round((Number(cr.x !== undefined ? cr.x : cr.left) || 0) * 10) / 10,
      y: Math.round((Number(cr.y !== undefined ? cr.y : cr.top) || 0) * 10) / 10,
      width: Math.round((Number(cr.width) || 0) * 10) / 10,
      height: Math.round((Number(cr.height) || 0) * 10) / 10,
      top: Math.round((Number(cr.top) || 0) * 10) / 10,
      bottom: Math.round((Number(cr.bottom) || 0) * 10) / 10,
      left: Math.round((Number(cr.left) || 0) * 10) / 10,
      right: Math.round((Number(cr.right) || 0) * 10) / 10
    };
    const contentCenter = {
      x: Math.round((contentRect.left + contentRect.width / 2) * 10) / 10,
      y: Math.round((contentRect.top + contentRect.height / 2) * 10) / 10
    };

    items.push({
      box_idx: i,
      msg_id: msgId,
      server_id: fiber ? fiber.server_id : "",
      client_id: fiber ? fiber.client_id : "",
      msg_type: fiber ? fiber.msg_type : null,
      is_from_me: isFromMe,
      is_from_me_source: (fiber && fiber.is_from_me !== null) ? "fiber" : "geometry",
      sender_id: fiber ? fiber.sender_id : "",
      sec_sender: fiber ? fiber.sec_sender : "",
      sender_dom: senderDom,
      sender_fiber: fiber ? fiber.sender_fiber : "",
      avatar_alt: avatarAlt,
      created_at: fiber ? fiber.created_at : null,
      time_dom: timeDom,
      flight_status: fiber ? fiber.flight_status : null,
      server_status: fiber ? fiber.server_status : null,
      is_delivered: delivered,
      is_recalled: Boolean(fiber && fiber.is_recalled),
      is_self_visible_only: isSelfVisibleOnly,
      im_callback_status_code: imCallbackCode,
      is_sending: isSending,
      has_failed_icon: hasFailedIcon,
      send_response_status: fiber ? fiber.send_response_status : null,
      send_response_check_code: fiber ? fiber.send_response_check_code : null,
      send_response_check_msg: fiber ? fiber.send_response_check_msg : null,
      kind: kind,
      text: fiberText || rawTextDom,
      quoted: quotedText || null,
      parsed_content: fiber ? fiber.parsed_content : null,
      rect: contentRect,
      center: contentCenter,
      content_center_ratio: Math.round(contentCenterRatio * 1000) / 1000
    });
  }

  // In column-reverse, index 0 is the newest message; in normal column, index len-1 is newest.
  const newestItem = items.length ? (isColumnReverse ? items[0] : items[items.length - 1]) : null;
  const tailKey = newestItem
    ? (newestItem.server_id || newestItem.client_id || (newestItem.kind + ":" + safeStr(newestItem.text, 40) + ":" + items.length))
    : "";

  if (action === "snapshot_baseline") {
    return {
      ok: true,
      degraded: Boolean(found.degradedVia),
      degraded_via: found.degradedVia,
      title: safeStr(document.title, 80),
      total_boxes: items.length,
      is_column_reverse: isColumnReverse,
      baseline_tail_msg_key: tailKey,
      baseline_self_count: selfCount,
      baseline_error_icon_count: totalErrorIcons,
      tail_msg: newestItem
    };
  }

  const sliced = isColumnReverse ? items.slice(0, limit) : items.slice(Math.max(0, items.length - limit));
  return {
    ok: true,
    degraded: Boolean(found.degradedVia),
    degraded_via: found.degradedVia,
    title: safeStr(document.title, 80),
    is_group: isGroup,
    member_map: memberMap,
    is_column_reverse: isColumnReverse,
    total_dom_boxes: items.length,
    self_count: selfCount,
    error_icon_count: totalErrorIcons,
    tail_msg_key: tailKey,
    tail_msg: newestItem,
    scroll_top: Math.round(found.listEl.scrollTop || 0),
    scroll_height: Math.round(found.listEl.scrollHeight || 0),
    client_height: Math.round(found.listEl.clientHeight || 0),
    items: sliced
  };
})
