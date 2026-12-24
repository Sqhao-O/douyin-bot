(function(args) {
  "use strict";
  // dom_skeleton.js — minimal sanitized DOM attribute skeleton for canary fixture export.
  // Read-only: walks the target container and serializes ONLY tagName / data-e2e* / role /
  // aria-* / editor structure attributes (contenteditable, data-slate-editor,
  // data-lexical-editor, data-state) / SVG viewBox hierarchy; <svg> subtrees are pruned
  // to the <svg viewBox> element itself. All business text is stripped. Attribute values
  // are whitelist-based: only finite-enum aria state values, standard ARIA roles, and
  // values of known non-ID data-e2e attributes survive; sec_uid-shaped values are
  // replaced with the synthetic sec_uid; everything else (free text, DOM ids, unknown
  // data-e2e-* attributes, aweme-style identifiers) is replaced with [redacted].
  // Depth (<=6) and node count (<=300) are
  // hard-capped in the probe itself so no caller can raise them. Invoked via
  // call_js_file structured args exclusively from the canary failure/degraded +
  // --dump-sanitized-fixture path.
  const opts = (args && typeof args === "object") ? args : {};
  const selectors = Array.isArray(opts.selectors) ? opts.selectors.map(String) : [];
  const scopeSelectors = Array.isArray(opts.scope_selectors) ? opts.scope_selectors.map(String) : [];
  const maxDepth = Math.min(6, Math.max(1, Number(opts.max_depth) || 6));
  const maxNodes = Math.min(300, Math.max(10, Number(opts.max_nodes) || 300));

  // Per-attribute exact ARIA value enumerations. Checking only the string
  // shape is not enough (aria-current="Alice" is shape-valid), so each
  // retained aria-* attribute lists its full finite value domain; any value
  // outside it, and every other aria-* attribute (aria-label, aria-controls,
  // aria-describedby, ... -- page code routinely embeds nicknames, message
  // previews or DOM ids in them), is redacted.
  const ARIA_BOOL = ["true", "false"];
  const ARIA_TRISTATE = ["true", "false", "mixed"];
  const SAFE_ARIA_VALUES = {
    "aria-atomic": ARIA_BOOL,
    "aria-autocomplete": ["none", "inline", "list", "both"],
    "aria-busy": ARIA_BOOL,
    "aria-checked": ARIA_TRISTATE,
    "aria-current": ["page", "step", "location", "date", "time", "true", "false"],
    "aria-disabled": ARIA_BOOL,
    "aria-expanded": ARIA_BOOL,
    "aria-grabbed": ARIA_BOOL,
    "aria-haspopup": ["true", "false", "menu", "listbox", "tree", "grid", "dialog"],
    "aria-hidden": ARIA_BOOL,
    "aria-invalid": ["true", "false", "grammar", "spelling"],
    "aria-live": ["polite", "assertive", "off"],
    "aria-modal": ARIA_BOOL,
    "aria-multiline": ARIA_BOOL,
    "aria-multiselectable": ARIA_BOOL,
    "aria-orientation": ["horizontal", "vertical"],
    "aria-pressed": ARIA_TRISTATE,
    "aria-readonly": ARIA_BOOL,
    "aria-required": ARIA_BOOL,
    "aria-selected": ARIA_TRISTATE,
    "aria-sort": ["ascending", "descending", "none", "other"]
  };
  // Attribute-name whitelist for data-e2e*: selector/state contract attributes keep
  // lowercase-leading ASCII tokens (kebab-case, snake_case, camelCase, or single-word
  // hooks such as "composer" / "msgInput" / "conversation-item"), while 19-digit aweme
  // IDs on data-e2e-aweme-id / data-e2e-vid pass through for Python's deterministic
  // synthetic ID remapping (7000000000000000001..9999) + PII gate. Unknown data-e2e-*
  // attributes and capitalized/free-text values (e.g. "Alice") redact to [redacted].
  const SAFE_E2E_ATTRS = new Set(["data-e2e", "data-e2e-state"]);
  const SAFE_E2E_VALUE = /^[a-z][A-Za-z0-9_:-]{0,63}$/;
  const SAFE_E2E_DIGITS_RUN = /\d{8,}/;
  const E2E_AWEME_ID_ATTRS = new Set(["data-e2e-aweme-id", "data-e2e-vid"]);
  const AWEME_19_SHAPE = /^7\d{18}$/;
  // Safe static layout landmark IDs referenced by selectors.py; all other DOM ids are dropped.
  const SAFE_LANDMARK_IDS = new Set([
    "root", "douyin-header", "merge-all-comment-container", "comment-input-container"
  ]);
  // Standard ARIA role enumeration (WAI-ARIA 1.2 concrete roles). A role value outside
  // this set is not a real role and may be page-written free text, so it is redacted.
  const SAFE_ROLES = new Set([
    "alert", "alertdialog", "application", "article", "banner", "button", "cell",
    "checkbox", "columnheader", "combobox", "complementary", "contentinfo",
    "definition", "dialog", "directory", "document", "feed", "figure", "form",
    "grid", "gridcell", "group", "heading", "img", "link", "list", "listbox",
    "listitem", "log", "main", "marquee", "math", "menu", "menubar", "menuitem",
    "menuitemcheckbox", "menuitemradio", "navigation", "none", "note", "option",
    "presentation", "progressbar", "radio", "radiogroup", "region", "row",
    "rowgroup", "rowheader", "scrollbar", "search", "searchbox", "separator",
    "slider", "spinbutton", "status", "switch", "tab", "table", "tablist",
    "tabpanel", "term", "textbox", "timer", "toolbar", "tooltip", "tree",
    "treegrid", "treeitem"
  ]);
  const SAFE_VIEWBOX = /^-?(?:\d+\.?\d*|\.\d+)(?:[\s,]+-?(?:\d+\.?\d*|\.\d+)){3}$/;
  // sec_uid shape: any retained attribute whose value contains one is emitted as the
  // synthetic sec_uid alone (never the surrounding text), so exported skeletons stay
  // usable as fixtures without leaking the real identifier. sanitize_fixture_text on
  // the Python side applies the same replacement as a second line of defence.
  const SEC_UID_SHAPE = /MS4wLjAB[0-9A-Za-z_-]+/;
  const SYNTHETIC_SEC_UID = "MS4wLjABAAAA_SYNTHETIC_SEC_UID";
  // Editor structure attributes (composer engine detection): boolean/enum-valued, so
  // only enum values survive. data-state is an exact state enumeration (the
  // codebase reads data-state="play" on the player button); an
  // identifier-shaped check would let data-state="Alice" through.
  const EDITOR_ENUM_ATTRS = new Set([
    "contenteditable", "data-slate-editor", "data-lexical-editor"
  ]);
  const SAFE_EDITOR_VALUE = /^(|true|false|plaintext-only)$/i;
  const SAFE_STATE_VALUES = new Set([
    "play", "pause", "open", "closed", "active", "inactive", "on", "off",
    "checked", "unchecked", "visible", "hidden"
  ]);
  const OMIT_TAGS = new Set(["SCRIPT", "STYLE", "NOSCRIPT"]);
  const SKIP_CHILDREN = new Set(["TEXTAREA", "IFRAME"]);
  // Pure-graphics SVG tags: an <svg> is serialized as a single node (viewBox kept)
  // and its subtree is never walked; these tags encountered outside an <svg> are
  // likewise emitted without descending into their children.
  const SVG_GRAPHIC_TAGS = new Set([
    "svg", "path", "g", "defs", "clippath", "use", "symbol", "circle", "rect",
    "line", "polyline", "polygon", "ellipse", "mask", "pattern", "marker",
    "filter", "lineargradient", "radialgradient", "stop", "title", "desc",
    "text", "tspan", "image", "foreignobject", "animate", "animatetransform",
    "animatemotion", "mpath", "set", "metadata", "view", "cursor"
  ]);

  const fallbackSelectors = Array.isArray(opts.fallback_selectors)
    ? opts.fallback_selectors.map(String)
    : [];
  const allowBodyFallback = opts.allow_body_fallback !== false;

  const escAttr = (v) => String(v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");

  const queryFirstIn = (root, sels) => {
    if (!root || typeof root.querySelector !== "function") return null;
    for (const sel of sels) {
      if (!sel) continue;
      try {
        const el = root.querySelector(sel);
        if (el) return { el: el, matched: sel };
      } catch (_) { /* invalid selector: try next */ }
    }
    return null;
  };

  // Tiered container resolution for real contract-drift diagnosis:
  //   1. "target" (found=true): exact check selector (strictly inside scope when scope exists,
  //      never escaping an active scope to match an unrelated element elsewhere on the page);
  //   2. "scope"  (found=false): matched scope container when inner target selector drifted;
  //   3. "fallback" (found=false): parent landmark selector (e.g. player-container / #root)
  //      or bounded <body>, so a renamed primary data-e2e anchor still yields a skeleton.
  let hit = null;
  let captureTier = null;
  const scopeHit = scopeSelectors.length ? queryFirstIn(document, scopeSelectors) : null;
  if (scopeHit) {
    const inScope = queryFirstIn(scopeHit.el, selectors);
    if (inScope) {
      hit = inScope;
      captureTier = "target";
    } else {
      hit = scopeHit;
      captureTier = "scope";
    }
  } else {
    const direct = queryFirstIn(document, selectors);
    if (direct) {
      hit = direct;
      captureTier = "target";
    }
  }
  if (!hit && fallbackSelectors.length) {
    const fb = queryFirstIn(document, fallbackSelectors);
    if (fb) {
      hit = fb;
      captureTier = "fallback";
    }
  }
  if (!hit && allowBodyFallback && document && document.body) {
    hit = { el: document.body, matched: "body" };
    captureTier = "fallback";
  }
  if (!hit) {
    return {
      ok: false,
      found: false,
      capture_tier: null,
      matched_selector: null,
      node_count: 0,
      truncated: false,
      html: ""
    };
  }

  let nodeCount = 0;
  let truncated = false;

  const attrsOf = (el) => {
    const out = [];
    const list = el.attributes || [];
    for (let i = 0; i < list.length; i++) {
      const name = String(list[i].name || "");
      const lower = name.toLowerCase();
      const value = String(list[i].value === null || list[i].value === undefined ? "" : list[i].value);
      if (lower === "id") {
        if (SAFE_LANDMARK_IDS.has(value)) {
          out.push('id="' + escAttr(value) + '"');
        }
        continue;
      }
      const retained = lower.startsWith("data-e2e") || lower === "role"
        || lower.startsWith("aria-") || lower === "viewbox"
        || EDITOR_ENUM_ATTRS.has(lower) || lower === "data-state";
      if (!retained) continue;
      // sec_uid anywhere in a retained value: emit the synthetic sec_uid alone,
      // dropping any surrounding free text with it.
      if (SEC_UID_SHAPE.test(value)) {
        const outName = lower === "viewbox" ? "viewBox" : name;
        out.push(outName + '="' + SYNTHETIC_SEC_UID + '"');
      } else if (lower.startsWith("data-e2e")) {
        if (E2E_AWEME_ID_ATTRS.has(lower) && AWEME_19_SHAPE.test(value)) {
          out.push(name + '="' + value + '"');
        } else {
          const safe = SAFE_E2E_ATTRS.has(lower) && value.length <= 64
            && SAFE_E2E_VALUE.test(value) && !SAFE_E2E_DIGITS_RUN.test(value);
          out.push(name + '="' + (safe ? escAttr(value) : "[redacted]") + '"');
        }
      } else if (lower === "role") {
        const role = value.toLowerCase();
        out.push('role="' + (SAFE_ROLES.has(role) ? role : "[redacted]") + '"');
      } else if (lower.startsWith("aria-")) {
        const allowed = SAFE_ARIA_VALUES[lower];
        const v = value.toLowerCase();
        const safe = Boolean(allowed) && allowed.includes(v);
        out.push(name + '="' + (safe ? v : "[redacted]") + '"');
      } else if (lower === "viewbox") {
        const safeVb = value.length <= 64 && SAFE_VIEWBOX.test(value.trim());
        out.push('viewBox="' + (safeVb ? escAttr(value.trim()) : "[redacted]") + '"');
      } else if (EDITOR_ENUM_ATTRS.has(lower)) {
        const safe = SAFE_EDITOR_VALUE.test(value);
        out.push(lower + '="' + (safe ? escAttr(value.toLowerCase()) : "[redacted]") + '"');
      } else if (lower === "data-state") {
        const v = value.toLowerCase();
        out.push('data-state="' + (SAFE_STATE_VALUES.has(v) ? v : "[redacted]") + '"');
      }
    }
    return out.length ? " " + out.join(" ") : "";
  };

  const serialize = (el, depth) => {
    const upper = String(el.tagName || "").toUpperCase();
    if (OMIT_TAGS.has(upper)) return "";
    if (nodeCount >= maxNodes) { truncated = true; return ""; }
    nodeCount += 1;
    const tag = upper ? upper.toLowerCase() : "div";
    const open = "<" + tag + attrsOf(el) + ">";
    if (SKIP_CHILDREN.has(upper) || SVG_GRAPHIC_TAGS.has(tag)) {
      // <svg> counts as this one node; its graphics subtree is pruned, not
      // truncated, so the truncated flag stays untouched.
      return open + "</" + tag + ">";
    }
    if (depth >= maxDepth) {
      if (el.children && el.children.length) truncated = true;
      return open + "</" + tag + ">";
    }
    let inner = "";
    const kids = el.children || [];
    for (let i = 0; i < kids.length; i++) {
      if (OMIT_TAGS.has(String(kids[i].tagName || "").toUpperCase())) continue;
      if (nodeCount >= maxNodes) { truncated = true; break; }
      inner += serialize(kids[i], depth + 1);
    }
    return open + inner + "</" + tag + ">";
  };

  // Semantic-pruned traversal for broad landmark/body fallbacks (#root sits 10-28 levels
  // above real [data-e2e] hooks on Douyin Web): keep only nodes carrying structural/semantic
  // attributes (or input/textarea/svg[viewBox]) plus their ancestor chain, still hard-capped
  // at maxNodes=300 and bounded traversal depth/visits.
  const isSemanticFallbackNode = (el, tag) => {
    if (tag === "textarea" || tag === "input") return true;
    const list = el.attributes || [];
    let hasViewBox = false;
    for (let i = 0; i < list.length; i++) {
      const lower = String(list[i].name || "").toLowerCase();
      const value = String(list[i].value === null || list[i].value === undefined ? "" : list[i].value);
      if (lower === "id" && SAFE_LANDMARK_IDS.has(value)) return true;
      if (lower.startsWith("data-e2e")) return true;
      if (lower === "role" && SAFE_ROLES.has(value.toLowerCase())) return true;
      if (EDITOR_ENUM_ATTRS.has(lower)) return true;
      if (lower === "data-state" && SAFE_STATE_VALUES.has(value.toLowerCase())) return true;
      if (lower.startsWith("aria-")) {
        const allowed = SAFE_ARIA_VALUES[lower];
        if (Boolean(allowed) && allowed.includes(value.toLowerCase())) return true;
      }
      if (lower === "viewbox") hasViewBox = true;
    }
    return tag === "svg" && hasViewBox;
  };

  const serializeFallback = (rootEl) => {
    const maxFallbackDepth = 36;
    const maxFallbackVisited = 2000;
    let visited = 0;
    const kept = new Set();

    const mark = (el, depth) => {
      if (!el) return false;
      const upper = String(el.tagName || "").toUpperCase();
      if (OMIT_TAGS.has(upper)) return false;
      if (visited >= maxFallbackVisited) { truncated = true; return false; }
      visited += 1;
      const tag = upper ? upper.toLowerCase() : "div";
      const selfKeep = isSemanticFallbackNode(el, tag);
      let childKeep = false;
      if (!SKIP_CHILDREN.has(upper) && !SVG_GRAPHIC_TAGS.has(tag)) {
        const kids = el.children || [];
        if (depth >= maxFallbackDepth) {
          if (kids.length) truncated = true;
        } else {
          for (let i = 0; i < kids.length; i++) {
            if (mark(kids[i], depth + 1)) childKeep = true;
          }
        }
      }
      if (selfKeep || childKeep) {
        kept.add(el);
        return true;
      }
      return false;
    };

    mark(rootEl, 0);

    const emit = (el) => {
      const upper = String(el.tagName || "").toUpperCase();
      if (OMIT_TAGS.has(upper)) return "";
      if (nodeCount >= maxNodes) { truncated = true; return ""; }
      nodeCount += 1;
      const tag = upper ? upper.toLowerCase() : "div";
      const open = "<" + tag + attrsOf(el) + ">";
      if (SKIP_CHILDREN.has(upper) || SVG_GRAPHIC_TAGS.has(tag)) {
        return open + "</" + tag + ">";
      }
      let inner = "";
      const kids = el.children || [];
      for (let i = 0; i < kids.length; i++) {
        if (!kept.has(kids[i])) continue;
        if (nodeCount >= maxNodes) { truncated = true; break; }
        inner += emit(kids[i]);
      }
      return open + inner + "</" + tag + ">";
    };

    return emit(rootEl);
  };

  const html = captureTier === "fallback" ? serializeFallback(hit.el) : serialize(hit.el, 0);
  return {
    ok: true,
    found: captureTier === "target",
    capture_tier: captureTier,
    matched_selector: hit.matched,
    node_count: nodeCount,
    truncated: truncated,
    html: html
  };
})
