#!/usr/bin/env python3
"""
douyin_bot.adapters.douyin.evidence — Tiered Evidence Arbiter (v2.1 Redline #4).

Strict signal hierarchy:
  Tier A: Passive XHR JSON authoritative fields (e.g. `user_digged`, `collect_stat`)
  Tier B: Semantic DOM attributes (`data-e2e-state`, `aria-pressed`)
  Tier C: Controlled `fiber_reader.js` React Fiber props (`userDigged`, `userCollected`, `isDigged`, `flightStatus`)
  Tier D: Visual / RGB fill color / SVG path / relative geometry heuristics

CRITICAL INVARIANT:
  RGB pixel color or SVG path count NEVER vetoes Tier A, Tier B, or Tier C!
  (Live Deviation 5 confirmed inactive Lottie like/collect SVGs have 31 / 29 white `<path>` nodes.)
  Any Tier D disagreement or unknown color is logged strictly in `degraded_warnings` while keeping
  `reliable=True` whenever an authoritative tier (A / B / C) has resolved the state cleanly.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from douyin_bot.runtime.io_contract import (
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_OK,
    EXIT_UNKNOWN_AUDIT,
)
from .errors import classify_toast

TIER_RANK: Dict[str, int] = {"A": 1, "B": 2, "C": 3, "D": 4}

RGB_RE = re.compile(
    r"rgba?\(\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)"
    r"(?:\s*,\s*(\d+(?:\.\d+)?))?\s*\)",
    re.IGNORECASE,
)

ACTION_E2E_STATES: Dict[str, Dict[str, str]] = {
    "like": {
        "active": "video-player-is-digged",
        "inactive": "video-player-no-digged",
        "xhr_field": "user_digged",
        "fiber_field": "user_digged",
        "zero_label": "赞",
    },
    "favorite": {
        "active": "video-player-is-collected",
        "inactive": "video-player-no-collect",
        "xhr_field": "collect_stat",
        "fiber_field": "user_collected",
        "zero_label": "收藏",
    },
}


@dataclass(frozen=True)
class EvidenceSignal:
    """Single observed signal for binary state arbitration."""

    tier: str  # "A" | "B" | "C" | "D"
    source: str
    state: str  # "active" | "inactive" | "unknown"
    raw: Any = None


def parse_rgb(css_color: str) -> Optional[Tuple[int, int, int, float]]:
    if not css_color:
        return None
    m = RGB_RE.search(str(css_color).strip())
    if not m:
        return None
    r = int(round(float(m.group(1))))
    g = int(round(float(m.group(2))))
    b = int(round(float(m.group(3))))
    a = float(m.group(4)) if m.group(4) is not None else 1.0
    return (r, g, b, a)


def classify_visual_color_hint(action_type: str, fills: Sequence[str], strokes: Sequence[str] = ()) -> str:
    """Tier D advisory-only visual color classifier (NEVER vetoes Tier A/B/C)."""
    parsed = [
        p for c in list(fills or ()) + list(strokes or ())
        if (p := parse_rgb(str(c))) is not None and p[3] > 0.05
    ]
    if not parsed:
        return "unknown"
    if action_type == "favorite":
        has_active = any(r >= 220 and 140 <= g <= 230 and b <= 80 and a >= 0.6 for r, g, b, a in parsed)
    else:
        has_active = any(r >= 220 and g <= 80 and b <= 110 and a >= 0.6 for r, g, b, a in parsed)
    has_neutral = any((max(r, g, b) - min(r, g, b)) <= 35 and a >= 0.15 for r, g, b, a in parsed)
    if has_active and not has_neutral:
        return "active"
    if has_neutral and not has_active:
        return "inactive"
    return "unknown"


def _norm_binary_value(val: Any) -> str:
    if val is True or val == 1 or val == "1":
        return "active"
    if val is False or val == 0 or val == "0":
        return "inactive"
    return "unknown"


def arbitrate_binary_state(signals: Sequence[EvidenceSignal]) -> Dict[str, Any]:
    """
    Core tiered arbiter over EvidenceSignal items.
    Rules:
      1. Authoritative tiers are A (XHR) > B (data-e2e/ARIA) > C (Fiber).
      2. If Tier A and Tier B are both decisive and DISAGREE -> conservative `unclear`
         (`reliable=False`) to prevent accidental toggle/unlike.
      3. Otherwise the highest decisive authoritative tier (A -> B -> C) wins with `reliable=True`.
         If a lower authoritative tier disagrees with a higher one (e.g. stale C vs fresh A),
         record a `degraded_warning` (higher tier wins).
      4. Tier D (visual color / geometry) NEVER vetoes any authoritative tier (A/B/C).
         If Tier D disagrees or is `unknown`, record a `degraded_warning` only.
      5. If no authoritative tier (A/B/C) is decisive, Tier D alone is NOT sufficient unless
         explicitly unambiguous; if Tier D is also unknown, return `unclear`.
    """
    by_tier: Dict[str, List[EvidenceSignal]] = {"A": [], "B": [], "C": [], "D": []}
    for sig in signals:
        t = str(sig.tier or "").upper()
        if t in by_tier:
            by_tier[t].append(sig)

    def _tier_consensus(tier_key: str) -> Tuple[str, bool]:
        decisive = [s.state for s in by_tier[tier_key] if s.state in ("active", "inactive")]
        if not decisive:
            return "unknown", False
        distinct = set(decisive)
        if len(distinct) > 1:
            return "conflict", True
        return decisive[0], False

    tier_states: Dict[str, str] = {}
    for tk in ("A", "B", "C", "D"):
        st, _ = _tier_consensus(tk)
        tier_states[tk] = st

    warnings: List[str] = []

    # Internal conflict within an authoritative tier is conservative unclear
    for tk in ("A", "B", "C"):
        if tier_states[tk] == "conflict":
            return {
                "state": "unclear",
                "reliable": False,
                "winning_tier": None,
                "reason": f"tier_{tk.lower()}_internal_conflict",
                "tier_states": tier_states,
                "degraded_warnings": warnings,
            }

    # Direct conflict between Tier A (XHR) and Tier B (data-e2e/ARIA) is conservative unclear
    if (
        tier_states["A"] in ("active", "inactive")
        and tier_states["B"] in ("active", "inactive")
        and tier_states["A"] != tier_states["B"]
    ):
        return {
            "state": "unclear",
            "reliable": False,
            "winning_tier": None,
            "reason": f"tier_a_b_conflict:xhr={tier_states['A']},dom={tier_states['B']}",
            "tier_states": tier_states,
            "degraded_warnings": warnings,
        }

    # Select winning authoritative tier in strict A > B > C order
    winning_tier: Optional[str] = None
    winning_state = "unclear"
    for tk in ("A", "B", "C"):
        if tier_states[tk] in ("active", "inactive"):
            winning_tier = tk
            winning_state = tier_states[tk]
            break

    if winning_tier is not None:
        # Log lower-tier discrepancies strictly as degraded_warnings (NEVER veto!)
        for lower in ("B", "C", "D"):
            if TIER_RANK[lower] <= TIER_RANK[winning_tier]:
                continue
            ls = tier_states[lower]
            if ls in ("active", "inactive") and ls != winning_state:
                warnings.append(
                    f"tier_{lower.lower()}_mismatch:tier_{winning_tier.lower()}={winning_state},tier_{lower.lower()}={ls}"
                )
            elif lower == "D" and by_tier["D"] and ls == "unknown":
                warnings.append(f"tier_d_visual_unknown:tier_{winning_tier.lower()}={winning_state}")
        return {
            "state": winning_state,
            "reliable": True,
            "winning_tier": winning_tier,
            "reason": "signals_consistent" if not warnings else f"resolved_by_tier_{winning_tier.lower()}_with_warnings",
            "tier_states": tier_states,
            "degraded_warnings": warnings,
        }

    # No authoritative tier A/B/C available -> conservative fallback to Tier D only if decisive
    if tier_states["D"] in ("active", "inactive"):
        warnings.append("authoritative_tiers_missing_degraded_to_tier_d")
        return {
            "state": tier_states["D"],
            "reliable": True,
            "winning_tier": "D",
            "reason": "degraded_tier_d_only",
            "tier_states": tier_states,
            "degraded_warnings": warnings,
        }

    return {
        "state": "unclear",
        "reliable": False,
        "winning_tier": None,
        "reason": "all_tiers_unknown",
        "tier_states": tier_states,
        "degraded_warnings": warnings,
    }


def arbitrate_work_react_state(
    action_type: str,
    *,
    anchor: Optional[Dict[str, Any]] = None,
    detail_xhr: Optional[Dict[str, Any]] = None,
    fiber_aweme: Optional[Dict[str, Any]] = None,
    check_xhr: bool = True,
) -> Dict[str, Any]:
    """
    Tiered state arbitration for work `like` / `favorite`.
    Replaces legacy RGB one-vote-veto logic:
      - Tier A: `aweme/detail` XHR (`user_digged` / `collect_stat`)
      - Tier B: `[data-e2e="video-player-digg|collect"]` `data-e2e-state` (valid even when 0x0!)
      - Tier C: React Fiber `awemeInfo.{userDigged, userCollected}`
      - Tier D: SVG computed fill color (advisory only; never vetoes A/B/C!)
    """
    spec = ACTION_E2E_STATES.get(action_type)
    if not spec:
        raise ValueError(f"Unsupported work react action_type: {action_type!r}")

    signals: List[EvidenceSignal] = []

    xhr_state: Optional[str] = None
    if check_xhr and isinstance(detail_xhr, dict) and spec["xhr_field"] in detail_xhr:
        st = _norm_binary_value(detail_xhr.get(spec["xhr_field"]))
        xhr_state = st if st != "unknown" else None
        signals.append(EvidenceSignal("A", f"xhr:{spec['xhr_field']}", st, detail_xhr.get(spec["xhr_field"])))

    raw_e2e_state = ""
    dom_state = "unknown"
    color_state = "unknown"
    fills: List[str] = []
    if isinstance(anchor, dict):
        raw_e2e_state = str(anchor.get("e2e_state") or "").strip()
        if raw_e2e_state == spec["active"]:
            dom_state = "active"
        elif raw_e2e_state == spec["inactive"]:
            dom_state = "inactive"
        signals.append(EvidenceSignal("B", "dom:data-e2e-state", dom_state, raw_e2e_state or None))

        fills = list(anchor.get("svg_fills") or [])
        if fills:
            color_state = classify_visual_color_hint(action_type, fills)
            signals.append(EvidenceSignal("D", "visual:svg_fill", color_state, fills[:4]))

        if fiber_aweme is None and isinstance(anchor.get("fiber_aweme"), dict):
            fiber_aweme = anchor.get("fiber_aweme")

    fiber_state = "unknown"
    if isinstance(fiber_aweme, dict):
        fv = fiber_aweme.get(spec["fiber_field"])
        if fv is None and spec["xhr_field"] in fiber_aweme:
            fv = fiber_aweme.get(spec["xhr_field"])
        fiber_state = _norm_binary_value(fv)
        signals.append(EvidenceSignal("C", f"fiber:{spec['fiber_field']}", fiber_state, fv))

    arb = arbitrate_binary_state(signals)
    return {
        **arb,
        "action_type": action_type,
        "xhr_state": xhr_state,
        "dom_state": dom_state,
        "e2e_state": raw_e2e_state or None,
        "fiber_state": fiber_state,
        "color_state": color_state,
        "svg_fills": fills[:4],
    }


def arbitrate_comment_like_state(
    *,
    dom_btn: Optional[Dict[str, Any]] = None,
    xhr_comment: Optional[Dict[str, Any]] = None,
    fiber_comment: Optional[Dict[str, Any]] = None,
    check_xhr: bool = True,
) -> Dict[str, Any]:
    """
    Tiered state arbitration for `comment_like`:
      - Tier A: `comment/list` or `comment/list/reply` XHR `user_digged`
      - Tier B: DOM `aria-pressed` / `data-e2e-state`
      - Tier C: Controlled `fiber_reader.js` `isDigged` / `commentInfo.userDigged`
      - Tier D: SVG fill/stroke color (advisory only; never vetoes A/B/C!)
    """
    signals: List[EvidenceSignal] = []

    xhr_state: Optional[str] = None
    if check_xhr and isinstance(xhr_comment, dict) and "user_digged" in xhr_comment:
        st = _norm_binary_value(xhr_comment.get("user_digged"))
        xhr_state = st if st != "unknown" else None
        signals.append(EvidenceSignal("A", "xhr:user_digged", st, xhr_comment.get("user_digged")))

    attr_state = "unknown"
    color_state = "unknown"
    fills: List[str] = []
    if isinstance(dom_btn, dict):
        aria_p = str(dom_btn.get("aria_pressed") or "").lower()
        e2e_st = str(dom_btn.get("e2e_state") or "").lower()
        if aria_p == "true" or any(k in e2e_st for k in ("is-digged", "digged", "liked", "active")):
            attr_state = "active"
        elif aria_p == "false" or any(k in e2e_st for k in ("no-digged", "unliked", "inactive")):
            attr_state = "inactive"
        elif dom_btn.get("active_signal") is True and dom_btn.get("inactive_signal") is not True:
            attr_state = "active"
        elif dom_btn.get("inactive_signal") is True and dom_btn.get("active_signal") is not True:
            attr_state = "inactive"
        if attr_state != "unknown":
            signals.append(EvidenceSignal("B", "dom:aria_or_e2e", attr_state, e2e_st or aria_p))

        fills = list(dom_btn.get("svg_fills") or [])
        strokes = list(dom_btn.get("svg_strokes") or [])
        if fills or strokes:
            color_state = classify_visual_color_hint("like", fills, strokes)
            signals.append(EvidenceSignal("D", "visual:svg_color", color_state, fills[:4]))

        if fiber_comment is None and isinstance(dom_btn.get("fiber_comment"), dict):
            fiber_comment = dom_btn.get("fiber_comment")

    fiber_state = "unknown"
    if isinstance(fiber_comment, dict):
        raw_f = fiber_comment.get("is_digged")
        if raw_f is None:
            raw_f = fiber_comment.get("user_digged")
        if raw_f is None:
            raw_f = fiber_comment.get("userDigged")
        fiber_state = _norm_binary_value(raw_f)
        signals.append(EvidenceSignal("C", "fiber:comment_digged", fiber_state, raw_f))

    arb = arbitrate_binary_state(signals)
    return {
        **arb,
        "action_type": "comment_like",
        "xhr_state": xhr_state,
        "attr_state": attr_state,
        "fiber_state": fiber_state,
        "color_state": color_state,
        "svg_fills": fills[:4],
    }


def _norm_chat_text(text: Any) -> str:
    if text is None:
        return ""
    cleaned = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", str(text))
    return re.sub(r"\s+", " ", cleaned).strip()


def _is_completed_xhr(x: Any) -> bool:
    if not isinstance(x, dict):
        return False
    if x.get("failed") is True or x.get("in_flight") is True:
        return False
    if x.get("completed") is False or x.get("finished") is False:
        return False
    return True


def _is_xhr_http_200_ok(x: Any) -> bool:
    if not _is_completed_xhr(x):
        return False
    if x.get("rejected"):
        return False
    if x.get("http_ok") is False:
        return False
    return bool(x.get("http_ok")) or (x.get("http_status") == 200)


def _is_send_route_xhr(x: Dict[str, Any]) -> bool:
    route = str(x.get("route") or "").strip().lower()
    # Treat omitted route as send route for backward compatibility; never let im_upload alone substitute for im_send.
    return route != "im_upload"


def arbitrate_chat_send(
    modality: str,
    baseline: Optional[Dict[str, Any]],
    after: Optional[Dict[str, Any]],
    *,
    composer_cleared: Optional[bool] = None,
    send_xhrs: Optional[Sequence[Dict[str, Any]]] = None,
    toast_text: str = "",
    image_phase_confirmed: Optional[bool] = None,
    expected_text: str = "",
) -> Dict[str, Any]:
    """
    Three-modality anti-optimistic-false-positive chat send verifier (v2.1 Section 4.3).

    Modalities:
      - "text": requires composer_cleared == True + new non-sending self bubble (matching
                `expected_text` when provided) + (completed non-failed IM send HTTP 200 OR
                delivered self bubble via Fiber/DOM) + NO new red failure exclamation icon +
                NO reject/block/rate-limit Toast.
      - "image": ignores composer_cleared; requires completed non-failed IM send HTTP 200
                 (explicit `im_upload`-only 200 is NOT sufficient) + new non-sending self
                 image bubble + NO failure icon + NO reject Toast.
      - "image_text": if image_phase_confirmed is True and text phase is unverified ->
                      ledger_status="UNKNOWN_NEED_AUDIT", detail="image_confirmed_text_unverified",
                      exit_code=6 (prevents blind retry from double-posting the image!).

    Exit code contract:
      - CONFIRMED -> 0
      - Captcha / auth Toast -> 3 (EXIT_CAPTCHA_OR_AUTH)
      - Definite rejection (red fail icon / reject Toast / Fiber error code / HTTP 4xx) -> 4 (EXIT_FAILED_DEFINITE)
      - Ambiguous / timeout -> 6 (EXIT_UNKNOWN_AUDIT), NEVER 3!
    """
    base = baseline or {}
    cur = after or {}
    xhrs = [x for x in (send_xhrs or ()) if isinstance(x, dict)]
    toast_cls = classify_toast(toast_text, domain="chat")

    # 1. Hard pause for captcha/auth Toast
    if toast_cls.get("pause_for_human"):
        return {
            "ok": False,
            "verified": False,
            "ledger_status": "FAILED_DEFINITE",
            "exit_code": EXIT_CAPTCHA_OR_AUTH,
            "reason": f"toast_{toast_cls['category']}",
            "detail": toast_cls.get("human_message") or toast_text,
            "toast": toast_cls,
        }

    # 2. Reverse veto checks: red failure exclamation icon, reject Toast, Fiber error, or XHR rejection
    base_err_icons = int(base.get("baseline_error_icon_count") or base.get("error_icon_count") or 0)
    after_err_icons = int(cur.get("baseline_error_icon_count") or cur.get("error_icon_count") or 0)
    tail = cur.get("tail_msg") if isinstance(cur.get("tail_msg"), dict) else {}

    new_error_icon = (after_err_icons > base_err_icons) or bool(tail.get("has_failed_icon"))
    fiber_check_code = tail.get("send_response_check_code")
    fiber_rejected = bool(
        fiber_check_code is not None
        and str(fiber_check_code).strip() not in ("", "0")
    )
    xhr_rejected = any(bool(x.get("rejected")) and not bool(x.get("failed")) for x in xhrs)

    if new_error_icon or toast_cls.get("is_definite_failure") or fiber_rejected or xhr_rejected:
        reasons: List[str] = []
        if new_error_icon:
            reasons.append("failed_exclamation_icon_detected")
        if toast_cls.get("is_definite_failure"):
            reasons.append(f"reject_toast:{toast_cls['category']}")
        if fiber_rejected:
            reasons.append(f"fiber_send_check_code:{fiber_check_code}")
        if xhr_rejected:
            reasons.append("im_send_xhr_rejected")
        # For image_text where image already landed, preserve partial delivery audit marker!
        if modality == "image_text" and image_phase_confirmed is True:
            return {
                "ok": False,
                "verified": False,
                "ledger_status": "UNKNOWN_NEED_AUDIT",
                "exit_code": EXIT_UNKNOWN_AUDIT,
                "reason": "image_confirmed_text_rejected",
                "detail": "image_confirmed_text_unverified:" + ",".join(reasons),
                "toast": toast_cls,
            }
        return {
            "ok": False,
            "verified": False,
            "ledger_status": "FAILED_DEFINITE",
            "exit_code": EXIT_FAILED_DEFINITE,
            "reason": ",".join(reasons),
            "detail": toast_cls.get("human_message") or tail.get("send_response_check_msg") or ",".join(reasons),
            "toast": toast_cls,
        }

    # 3. Positive delivery evidence relative to pre-send baseline
    base_key = str(base.get("baseline_tail_msg_key") or base.get("tail_msg_key") or "")
    after_key = str(cur.get("baseline_tail_msg_key") or cur.get("tail_msg_key") or "")
    base_self = int(base.get("baseline_self_count") or base.get("self_count") or 0)
    after_self = int(cur.get("baseline_self_count") or cur.get("self_count") or 0)

    new_tail = bool(after_key and after_key != base_key)
    self_grew = after_self > base_self
    tail_is_self = bool(tail.get("is_from_me") is True)
    tail_is_sending = bool(tail.get("is_sending"))
    tail_not_sending = not tail_is_sending
    tail_delivered = bool(tail.get("is_delivered") or tail.get("flight_status") == 4 or tail.get("server_id"))

    new_self_bubble_ok = bool((new_tail or self_grew) and tail_is_self and tail_not_sending)
    new_self_bubble_delivered = bool(new_self_bubble_ok and tail_delivered)
    im_send_http_200 = any(_is_xhr_http_200_ok(x) and _is_send_route_xhr(x) for x in xhrs)
    im_upload_http_200 = any(
        _is_xhr_http_200_ok(x) and str(x.get("route") or "").strip().lower() == "im_upload"
        for x in xhrs
    )

    if modality == "image":
        tail_is_image = tail.get("kind") == "image" or tail.get("msg_type") in (27, 111)
        if im_send_http_200 and new_self_bubble_ok and tail_is_image:
            return {
                "ok": True,
                "verified": True,
                "ledger_status": "CONFIRMED",
                "exit_code": EXIT_OK,
                "reason": "image_xhr_200_and_new_self_image_bubble",
                "msg_id": str(tail.get("server_id") or tail.get("msg_id") or ""),
                "toast": toast_cls,
            }
        return {
            "ok": False,
            "verified": False,
            "ledger_status": "UNKNOWN_NEED_AUDIT",
            "exit_code": EXIT_UNKNOWN_AUDIT,
            "reason": "image_delivery_unverified",
            "detail": (
                f"im_http_200={im_send_http_200},im_upload_200={im_upload_http_200},"
                f"new_self_bubble={new_self_bubble_ok},tail_is_image={tail_is_image},tail_is_sending={tail_is_sending}"
            ),
            "toast": toast_cls,
        }

    # Text phase (used for both "text" and text stage of "image_text")
    norm_expected = _norm_chat_text(expected_text)
    tail_text_raw = tail.get("text")
    if not tail_text_raw and isinstance(tail.get("parsed_content"), dict):
        tail_text_raw = tail["parsed_content"].get("text")
    norm_tail_text = _norm_chat_text(tail_text_raw)
    if not norm_expected:
        text_match_ok = True
    elif not norm_tail_text:
        text_match_ok = False
    else:
        text_match_ok = bool(
            norm_expected == norm_tail_text
            or norm_expected in norm_tail_text
            or (len(norm_tail_text) >= 400 and norm_expected.startswith(norm_tail_text))
        )

    cleared_ok = composer_cleared is True
    delivery_ok = bool(
        (not tail_is_sending)
        and new_self_bubble_ok
        and text_match_ok
        and (im_send_http_200 or new_self_bubble_delivered)
    )
    if cleared_ok and delivery_ok:
        if modality == "image_text" and image_phase_confirmed is False:
            return {
                "ok": False,
                "verified": False,
                "ledger_status": "UNKNOWN_NEED_AUDIT",
                "exit_code": EXIT_UNKNOWN_AUDIT,
                "reason": "text_confirmed_image_unverified",
                "detail": "text_confirmed_image_unverified",
                "toast": toast_cls,
            }
        return {
            "ok": True,
            "verified": True,
            "ledger_status": "CONFIRMED",
            "exit_code": EXIT_OK,
            "reason": "composer_cleared_and_delivery_confirmed",
            "msg_id": str(tail.get("server_id") or tail.get("msg_id") or ""),
            "toast": toast_cls,
        }

    if modality == "image_text" and image_phase_confirmed is True:
        return {
            "ok": False,
            "verified": False,
            "ledger_status": "UNKNOWN_NEED_AUDIT",
            "exit_code": EXIT_UNKNOWN_AUDIT,
            "reason": "image_confirmed_text_unverified",
            "detail": "image_confirmed_text_unverified",
            "toast": toast_cls,
        }

    return {
        "ok": False,
        "verified": False,
        "ledger_status": "UNKNOWN_NEED_AUDIT",
        "exit_code": EXIT_UNKNOWN_AUDIT,
        "reason": "chat_send_unverified",
        "detail": (
            f"composer_cleared={composer_cleared},im_http_200={im_send_http_200},"
            f"new_self_bubble={new_self_bubble_ok},new_self_delivered={new_self_bubble_delivered},"
            f"tail_is_sending={tail_is_sending},text_match={text_match_ok}"
        ),
        "toast": toast_cls,
    }


__all__ = [
    "TIER_RANK",
    "EvidenceSignal",
    "parse_rgb",
    "classify_visual_color_hint",
    "arbitrate_binary_state",
    "arbitrate_work_react_state",
    "arbitrate_comment_like_state",
    "arbitrate_chat_send",
]
