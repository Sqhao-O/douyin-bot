#!/usr/bin/env python3
"""
douyin_bot.features.canary.skeleton — DOM skeleton capture + fixture manifest (issue #7).

Split out of runner.py to keep that module's diff within the issue's ~80-line budget.
Everything here runs ONLY on the explicit --dump-sanitized-fixture path: routine canary
runs never invoke the dom_skeleton.js probe (zero extra cost). Capture happens while the
owning tab is still alive (before park/close / before navigating to the next domain).
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Dict, Optional, Sequence

from douyin_bot.adapters.douyin.selectors import get_selector_spec

if TYPE_CHECKING:  # avoid a runtime import cycle with runner.py
    from douyin_bot.adapters.douyin.canary_spec import CanaryCheckSpec
    from douyin_bot.features.canary.runner import CanaryCheckResult


_TAG_RE = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9-]*)[^>]*>")


def format_skeleton_html(html: str) -> str:
    """Wrap a raw probe skeleton as a fixture-ready HTML document.

    Adds the <!DOCTYPE html> header tests/fixtures/*.html require and indents by
    nesting depth (empty element pairs stay on one line). The probe emits only
    open/close tags with escaped attribute values, so a tag token scan is exact;
    no formatter dependency. Idempotent for already-formatted input.
    """
    body = str(html or "").strip()
    if body.lower().startswith("<!doctype"):
        body = body.split("\n", 1)[1].strip() if "\n" in body else ""
    tokens = [m.group(0) for m in _TAG_RE.finditer(body)]
    lines = ["<!DOCTYPE html>"]
    depth = 0
    i = 0
    while i < len(tokens):
        token = tokens[i]
        closing = token.startswith("</")
        if closing:
            depth = max(0, depth - 1)
            lines.append("  " * depth + token)
            i += 1
            continue
        name = _TAG_RE.match(token).group(2).lower()  # type: ignore[union-attr]
        if i + 1 < len(tokens) and tokens[i + 1].lower() == f"</{name}>":
            lines.append("  " * depth + token + tokens[i + 1])
            i += 2
            continue
        lines.append("  " * depth + token)
        depth += 1
        i += 1
    return "\n".join(lines) + "\n"


def evidence_tier(spec: Optional[CanaryCheckSpec], result: CanaryCheckResult) -> Optional[str]:
    """Derive the Tier A/B/C/D evidence level (evidence.py) from the check spec + outcome.

    No hardcoded per-check table: endpoint checks are Tier A (passive XHR), fiber checks
    Tier C, selector/DOM checks Tier B, and geometry/visual fallbacks Tier D.
    """
    via = str(result.degraded_via or "")
    if "geometry" in via or via in ("fallback_header_top", "legacy_message_list_fallback"):
        return "D"
    m = re.search(r"\btier=([ABCD])\b", str(result.detail or ""))
    if m:
        return m.group(1)
    if spec is None:
        return None
    if spec.endpoint_key:
        return "A"
    if spec.fiber_kind and "fiber" in result.check_id:
        return "C"
    if spec.selector_key or result.check_id.endswith(".safety_clear"):
        return "B"
    return None


_FALLBACK_SELECTORS_BY_KEY: Dict[str, Sequence[str]] = {
    "player_autoplay_switch": ('[data-e2e="player-container"]', '[data-e2e="feed-active-video"]', "#root"),
    "detail_video_info": ('[data-e2e="feed-active-video"]', '[data-e2e="player-container"]', "#root"),
    "comment_list": (
        "#merge-all-comment-container",
        '[data-e2e="video-detail"]',
        '[data-e2e="feed-active-video"]',
        '[data-e2e="player-container"]',
        "#root",
    ),
    "hot_video_links": ('[data-e2e="feed-right-list-container"]', "main", "#root"),
    "header_bar": ("#root",),
}
_FALLBACK_SELECTORS_BY_DOMAIN: Dict[str, Sequence[str]] = {
    "chat": ("main", "#root"),
    "hot": ("main", "#root"),
    "work": ('[data-e2e="feed-active-video"]', "main", "#root"),
}


def capture_dom_skeletons(
    cdp: Any,
    results: Sequence[CanaryCheckResult],
    spec_by_id: Dict[str, CanaryCheckSpec],
    snapshots: Dict[str, Any],
    skeletons: Dict[str, Dict[str, Any]],
) -> None:
    """Capture minimal DOM skeletons for fail/degraded checks while the tab is still alive.

    Only called on the explicit --dump-sanitized-fixture path, so routine canary runs pay
    zero extra cost. Checks sharing a selector_key share one capture; when the primary
    anchor was renamed/removed, exports the enclosing scope/landmark fallback skeleton
    with container_found=False and capture_tier='scope'|'fallback'.
    """
    by_selector: Dict[str, Dict[str, Any]] = {}
    for result in results:
        if result.status not in ("fail", "degraded"):
            continue
        spec = spec_by_id.get(result.check_id)
        if spec is None or not spec.selector_key:
            skeletons[result.check_id] = {"skeleton_file": None, "reason": "no_dom_container"}
            continue
        if spec.selector_key in by_selector:
            skeletons[result.check_id] = dict(by_selector[spec.selector_key])
            continue
        meta: Dict[str, Any] = {"skeleton_file": None}
        try:
            sel_spec = get_selector_spec(spec.selector_key)
            fallbacks = list(
                _FALLBACK_SELECTORS_BY_KEY.get(spec.selector_key)
                or _FALLBACK_SELECTORS_BY_DOMAIN.get(spec.domain, ("#root",))
            )
            res = cdp.call_js_file(
                "dom_skeleton.js",
                {
                    "selectors": list(sel_spec.selectors),
                    "scope_selectors": list(sel_spec.scope_selectors),
                    "fallback_selectors": fallbacks,
                    "max_depth": 6,
                    "max_nodes": 300,
                },
            ) or {}
            html = str(res.get("html") or "")
            container_found = bool(res.get("found"))
            if html:
                key = "dom_skeleton_" + re.sub(r"[^A-Za-z0-9_-]+", "_", result.check_id)
                snapshots[key] = format_skeleton_html(html)
                capture_tier = str(
                    res.get("capture_tier") or ("target" if container_found else "fallback")
                )
                meta = {
                    "skeleton_file": f"canary_{key}.html",
                    "matched_selector": res.get("matched_selector"),
                    "container_found": container_found,
                    "capture_tier": capture_tier,
                    "node_count": int(res.get("node_count") or 0),
                    "truncated": bool(res.get("truncated")),
                }
                if not container_found:
                    meta["reason"] = (
                        "scope_fallback" if capture_tier == "scope" else "landmark_fallback"
                    )
            elif not container_found:
                meta["reason"] = "container_not_found"
                meta["container_found"] = False
                meta["matched_selector"] = res.get("matched_selector")
            else:
                meta["reason"] = "skeleton_probe_empty"
        except Exception as exc:  # skeleton capture must never break the canary verdict
            meta["reason"] = f"skeleton_probe_error:{type(exc).__name__}"
        by_selector[spec.selector_key] = meta
        skeletons[result.check_id] = dict(meta)


# detail_code is a per-key whitelist, built from the detail strings runner.py
# actually constructs. Shape-based checks are NOT enough: nickname=Alice_1,
# phone=12345678901 and account=user_123 are all "identifier-shaped" yet are
# personal data, so any key not listed here (and any value outside its key's
# exact domain) is redacted. The key name itself is kept when it is a plain
# code identifier (keys are written by our code, e.g. nickname=/phone= carry
# no personal data in the name alone) so the manifest stays diagnosable.
_BOOL_DETAIL_KEYS = {
    "has_login", "captcha", "login_modal", "is_muted", "col_rev", "reliable",
    "has_click_target", "autoplay_on", "mounted", "lazy_trigger",
    "comment_list", "composer",
}
# user_digged comes straight from the XHR payload: 0/1 ints (or None), not bools.
_USER_DIGGED_VALUES = {"True", "False", "0", "1", "None"}
_NUMERIC_DETAIL_KEYS = {
    "anchors", "rows", "fallback_rows", "depth", "biz_type", "boxes",
    "items", "captured", "bottom", "safe_top", "fallback_safe_top", "count",
}
_BINARY_STATE_VALUES = {"active", "inactive", "unknown", "unclear"}
_ENUM_DETAIL_VALUES = {
    "tier": {"A", "B", "C", "D", "None"},
    "state": _BINARY_STATE_VALUES,
    "xhr": _BINARY_STATE_VALUES,
    "dom": _BINARY_STATE_VALUES,
    "via": {
        "player_e2e", "detail_share_e2e", "detail_scoped_svg_viewbox",
        "detail_scoped_zero_label", "detail_share_sibling_fallback",
    },
    "kind": {"article", "note", "video", "None"},
    "engine": {
        "none", "textarea", "slate", "slate_editor_kit", "lexical",
        "draftjs", "aria_textbox", "contenteditable", "unknown",
    },
    "selector": {
        '[data-slate-editor="true"][contenteditable="true"]',
        '[data-lexical-editor="true"][contenteditable="true"]',
        '[role="textbox"][contenteditable="true"]',
        '.editor-kit-container[contenteditable="true"]',
        '.public-DraftEditor-content[contenteditable="true"]',
        '[contenteditable="true"]',
        '[data-slate-editor="true"]',
        "textarea",
        "None",
    },
    "e2e_state": {
        "video-player-auto-playing", "video-player-auto-play-on",
        "video-player-no-auto-play", "video-player-auto-play-off",
        "video-player-is-digged", "video-player-no-digged",
        "video-player-is-collected", "video-player-no-collect", "None",
    },
    "reason": {
        "signals_consistent", "degraded_tier_d_only", "all_tiers_unknown",
        "tier_a_b_conflict", "unclear", "unknown", "None",
    },
}
# reason also carries tier-parameterised codes from evidence.py arbitration.
_REASON_CODE_RE = re.compile(
    r"^(?:tier_[abcd]_internal_conflict|resolved_by_tier_[abcd]_with_warnings"
    r"|tier_a_b_conflict(?::xhr=(?:active|inactive|unknown))?)$"
)
# Bare (keyless) detail tokens: exact known codes only. A token containing
# "_" or a digit is no longer treated as self-evidently a code.
_KNOWN_DETAIL_TOKENS = {
    "ok", "pass", "fail", "degraded", "healthy", "broken", "true", "false",
    "none", "null", "missing", "absent", "present", "found", "not_found",
    "timeout", "error", "unknown",
    "no_conversation_items_found", "conversation_fiber_unavailable",
    "chat_composer_not_mounted_or_no_open_conversation",
    "no_conversation_currently_open", "message_list_not_found", "left_scroller_not_found",
    "no_public_video_link_or_tab_feed_discovered_on_hot",
    "no_sample_aweme_provided_or_discovered",
    "aweme_detail_xhr_not_captured", "autoplay_switch_absent_on_page",
    "work_unavailable_or_error_page",
    "react_fiber_key_not_found", "props_not_found_within_depth",
    "target_element_not_found", "element_missing", "element_keys_unreadable",
    "fiber_not_found", "fiber_missing", "scope_not_found", "selector_missing",
    "no_visible_comment_list",
}
_DETAIL_KEY_RE = re.compile(r"^[a-z_][a-z0-9_]{0,40}$")
# Counts/measurements only: at most 6 integer digits (phone/ID strings redact).
_DETAIL_NUM_RE = re.compile(r"^-?\d{1,6}(\.\d{1,3})?$")


def _safe_detail_value(key: str, value: str) -> Optional[str]:
    """Return value only when key is whitelisted and value is in its domain."""
    v = value.strip().strip("'\"")
    if key in _BOOL_DETAIL_KEYS:
        return v if v in ("True", "False", "None") else None
    if key == "user_digged":
        return v if v in _USER_DIGGED_VALUES else None
    if key in _NUMERIC_DETAIL_KEYS:
        if v == "None":
            return v
        return v if _DETAIL_NUM_RE.match(v) else None
    allowed = _ENUM_DETAIL_VALUES.get(key)
    if allowed is not None:
        if v in allowed:
            return v
        if key == "reason" and _REASON_CODE_RE.match(v):
            return v
        return None
    return None


def safe_detail_code(result: CanaryCheckResult) -> str:
    """Diagnosable but leak-free replacement for raw check detail in manifest.json.

    Per-key whitelist (see tables above): boolean keys keep True/False,
    numeric keys keep short counts, enum keys keep exact known values, bare
    tokens keep exact known codes. Everything else -- unknown keys, unknown
    enum values, nicknames, phone/account identifiers, exception strings,
    raw IDs -- collapses to [redacted].
    """
    raw = str(result.detail or "").strip()
    if not raw:
        return result.status
    parts = []
    for token in re.split(r"[,;\s]+", raw):
        if not token:
            continue
        if "=" in token:
            key, _, value = token.partition("=")
            if _DETAIL_KEY_RE.match(key):
                safe = _safe_detail_value(key, value)
                parts.append(f"{key}={safe}" if safe is not None else f"{key}=[redacted]")
                continue
        parts.append(token if token in _KNOWN_DETAIL_TOKENS else "[redacted]")
    # Collapse consecutive redactions so exception strings stay one marker.
    collapsed = []
    for part in parts:
        if part == "[redacted]" and collapsed and collapsed[-1] == "[redacted]":
            continue
        collapsed.append(part)
    return ",".join(collapsed) if collapsed else "[redacted]"


def build_manifest(
    checks: Sequence[CanaryCheckResult],
    suite_spec: Optional[Any],
    skeletons: Dict[str, Dict[str, Any]],
    fixture_files: Sequence[str],
    synthetic_ids: Sequence[str],
) -> Dict[str, Any]:
    """Structured manifest.json payload: per-check tier/status/reason + synthetic ID summary."""
    spec_by_id = {c.check_id: c for c in (suite_spec.checks if suite_spec else ())}
    return {
        "schema": "canary-fixture-manifest/v1",
        "suite": getattr(suite_spec, "name", None),
        "checks": [
            {
                "check_id": c.check_id,
                "domain": c.domain,
                "severity": c.severity,
                "status": c.status,
                "evidence_tier": evidence_tier(spec_by_id.get(c.check_id), c),
                "degraded_via": c.degraded_via,
                "detail_code": safe_detail_code(c),
                **skeletons.get(c.check_id, {"skeleton_file": None}),
            }
            for c in checks
        ],
        "fixture_files": list(fixture_files),
        "synthetic_ids": {"count": len(synthetic_ids), "ids": list(synthetic_ids)},
    }


