#!/usr/bin/env python3
"""
douyin_bot.features.canary.runner — Read-only canary probe & PII-gated fixture exporter.

Zero-write guarantee:
  - Performs ZERO clicks on write controls, ZERO form submissions, ZERO /chat reloads.
  - Uses exclusively `CDPClient.call_js_file(...)` (ZERO `Runtime.enable`, ZERO `eval_js(f"...")`).
  - Always stops playback and parks the `work` Tab back to `about:blank` in `finally`.
  - Never treats `/aweme/v1/web/hot/search/list/` `word_list[i].group_id` as a video `aweme_id`
    (Live Deviation 8): discovers sample videos ONLY from explicit `--sample-aweme`, `/hot` page
    `/video/<19-digit>` links, or `/aweme/v1/web/tab/feed/` non-live `aweme_list`.
  - `--dump-sanitized-fixture <dir>` strips personal fields, maps all real 19-digit IDs into
    `7000000000000000001..7000000000000009999`, and runs `scripts/pii-check.py` rules IN MEMORY
    before writing anything to disk. On that path only, fail/degraded checks also capture a
    minimal DOM attribute skeleton (`dom_skeleton.js`: tagName/data-e2e*/role/aria-*/viewBox,
    zero business text) while the tab is still alive, plus a structured `manifest.json`
    (per-check Tier A/B/C/D, degraded reason, synthetic ID summary). Routine runs without
    the flag never invoke the skeleton probe (zero extra cost).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from douyin_bot.adapters.douyin.canary_spec import CanaryCheckSpec, get_canary_suite
from douyin_bot.adapters.douyin.endpoints import (
    AWEME_DETAIL_RE,
    COMMENT_LIST_RE,
    HOT_SEARCH_LIST_RE,
    TAB_FEED_RE,
    extract_feed_sample_aweme_ids,
    parse_aweme_detail,
    parse_hot_search_list,
)
from douyin_bot.adapters.douyin.evidence import arbitrate_work_react_state
from douyin_bot.adapters.douyin.selectors import get_selector_spec
from douyin_bot.features.canary.skeleton import build_manifest, capture_dom_skeletons
from douyin_bot.runtime import cdp as cdp_mod
from douyin_bot.runtime import diag as diag_mod
from douyin_bot.runtime import safety as safety_mod
from douyin_bot.runtime.io_contract import (
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_OK,
    TaskBudget,
    out_json,
    sanitize_surrogates,
)
from douyin_bot.runtime.network import CDPNetworkTap

HOTBOARD_URL = "https://www.douyin.com/hot"
DEFAULT_CANARY_TIMEOUT = 45.0
_VIDEO_HREF_RE = re.compile(r"/video/(7\d{18})(?:[/?#]|$)")
_SYNTHETIC_TAIL_KEY_FALLBACK = "7000000000000009001"
_SENSITIVE_FIELD_REPLACEMENTS: Dict[str, str] = {
    "nickname": "SampleUser",
    "nickName": "SampleUser",
    "author": "SampleAuthor",
    "sender": "SamplePeer",
    "sender_dom": "SamplePeer",
    "sender_fiber": "SamplePeer",
    "sender_nickname": "SamplePeer",
    "avatar_alt": "SamplePeer",
    "sender_id": "10000002",
    "to_user_id": "10000002",
    "active_to_user_id": "10000002",
    "conversation_id": "0:1:10000001:10000002",
    "active_conversation_id": "0:1:10000001:10000002",
    "active_conversation_name": "SamplePeer",
    "content_name": "SampleAuthor",
    "content_title": "[sanitized share title]",
    "sec_uid": "MS4wLjABAAAA_SYNTHETIC_SEC_UID",
    "secUid": "MS4wLjABAAAA_SYNTHETIC_SEC_UID",
    "author_sec_uid": "MS4wLjABAAAA_SYNTHETIC_SEC_UID",
    "to_sec_uid": "MS4wLjABAAAA_SYNTHETIC_SEC_UID",
    "active_to_sec_uid": "MS4wLjABAAAA_SYNTHETIC_SEC_UID",
    "sec_sender": "MS4wLjABAAAA_SYNTHETIC_SEC_UID",
    "unique_id": "sample_account",
    "short_id": "10000001",
    "conv_short_id": "10000001",
    "active_conv_short_id": "10000001",
    "signature": "Sample bio",
    "avatar_url": "https://example.invalid/avatar.png",
}


@dataclass(frozen=True)
class CanaryCheckResult:
    """Outcome of a single read-only canary contract check."""

    check_id: str
    domain: str
    severity: str  # "required" | "degraded"
    status: str  # "pass" | "degraded" | "fail" | "skipped"
    detail: str = ""
    degraded_via: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def extract_video_ids_from_hrefs(hrefs: Sequence[str], max_items: int = 5) -> List[str]:
    """Extract real 19-digit video `aweme_id`s from `/video/7...` hrefs (never hot `group_id`)."""
    out: List[str] = []
    seen = set()
    for raw in hrefs or ():
        m = _VIDEO_HREF_RE.search(str(raw or ""))
        if not m:
            continue
        aid = m.group(1)
        if aid not in seen:
            seen.add(aid)
            out.append(aid)
            if len(out) >= max_items:
                break
    return out


def evaluate_canary_status(
    checks: Sequence[CanaryCheckResult],
    *,
    safety_hit: bool = False,
) -> Tuple[str, int, List[str]]:
    """
    Aggregate individual check outcomes into (overall_status, exit_code, degraded_warnings).
      - safety_hit -> ("broken", EXIT_CAPTCHA_OR_AUTH=3, warnings)
      - any required check failed -> ("broken", EXIT_FAILED_DEFINITE=4, warnings)
      - any degraded check failed/degraded -> ("degraded", EXIT_OK=0, warnings)
      - all passed -> ("healthy", EXIT_OK=0, [])
    """
    warnings: List[str] = []
    required_failed = False

    for c in checks:
        if c.status == "fail":
            if c.severity == "required":
                required_failed = True
            else:
                warnings.append(f"{c.check_id}:{c.detail or 'failed'}")
        elif c.status == "degraded":
            warnings.append(f"{c.check_id}:{c.degraded_via or c.detail or 'degraded'}")

    if safety_hit:
        return "broken", EXIT_CAPTCHA_OR_AUTH, warnings
    if required_failed:
        return "broken", EXIT_FAILED_DEFINITE, warnings
    if warnings:
        return "degraded", EXIT_OK, warnings
    return "healthy", EXIT_OK, warnings


def sanitize_captured_snapshot(
    obj: Any,
    *,
    id_map: Optional[Dict[str, str]] = None,
    extra_redactions: Optional[Sequence[str]] = None,
) -> Tuple[Any, Dict[str, str]]:
    """
    Recursively scrub personal identifiers (nicknames, sec_uids, message previews, free-text names)
    and remap all real 19-digit IDs into `7000000000000000001..7000000000000009999`.
    """
    mapping: Dict[str, str] = id_map if id_map is not None else {}

    def _scrub(node: Any, parent_key: str = "") -> Any:
        if isinstance(node, dict):
            cleaned: Dict[str, Any] = {}
            for k, v in node.items():
                ks = str(k)
                if ks in _SENSITIVE_FIELD_REPLACEMENTS and isinstance(v, str) and v.strip():
                    cleaned[ks] = _SENSITIVE_FIELD_REPLACEMENTS[ks]
                elif ks in ("baseline_tail_msg_key", "tail_msg_key") and isinstance(v, str) and v.strip():
                    # If pure 19-digit ID, let sanitize_fixture_obj remap it; if it contains free text, replace with synthetic ID.
                    if re.fullmatch(r"7\d{18}", v.strip()):
                        cleaned[ks] = v.strip()
                    else:
                        cleaned[ks] = _SYNTHETIC_TAIL_KEY_FALLBACK
                elif ks in ("name", "title", "preview", "text", "desc", "quoted") and isinstance(v, str) and v.strip():
                    if ks == "title":
                        cleaned[ks] = "SampleConversation"
                    elif ks == "name" and parent_key in ("conversations", "items"):
                        cleaned[ks] = "SampleConversation"
                    elif ks == "preview":
                        cleaned[ks] = "[sanitized preview]"
                    elif ks == "quoted":
                        cleaned[ks] = "[sanitized quote]"
                    elif ks == "text":
                        cleaned[ks] = "[sanitized text]"
                    elif ks == "desc":
                        cleaned[ks] = "[sanitized desc]"
                    else:
                        cleaned[ks] = _scrub(v, ks)
                else:
                    cleaned[ks] = _scrub(v, ks)
            return cleaned
        if isinstance(node, list):
            return [_scrub(item, parent_key) for item in node]
        return node

    scrubbed = _scrub(obj)
    return diag_mod.sanitize_fixture_obj(
        scrubbed,
        id_map=mapping,
        extra_redactions=extra_redactions,
        include_local_blocklist=True,
    )


def dump_canary_fixtures(
    snapshots: Dict[str, Any],
    out_dir: Union[Path, str],
    *,
    extra_redactions: Optional[Sequence[str]] = None,
    checks: Optional[Sequence[CanaryCheckResult]] = None,
    suite_spec: Optional[Any] = None,
    skeletons: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """
    Sanitize and write captured canary snapshots into `out_dir`, enforcing the mandatory
    in-memory `scripts/pii-check.py` gate before touching disk.

    Single-pass guarantee: every payload (fixtures + manifest.json) is first reduced to
    its FINAL serialized text in memory; all final texts are scanned with
    `scan_text_for_pii(..., include_local_blocklist=True)`; only when every scan passes
    are those exact texts written via `export_sanitized_fixture(..., skip_sanitize=True)`
    (which re-runs the same PII gate on the identical bytes). Any finding therefore
    aborts the whole export with PiiGateError before a single file is written, and the
    preflight can never diverge from what lands on disk.

    Whole-batch atomicity: files are first written into a temporary staging
    subdirectory inside the target directory and only published (os.replace,
    overwriting same-named files, leaving unrelated files untouched) once every
    staged write succeeded. Any failure mid-write or mid-publish rolls back:
    staging is removed, already-published files are withdrawn and overwritten
    originals restored, so the target directory gains no new files. That
    guarantee assumes the rollback filesystem operations themselves succeed;
    if withdrawing/restoring also fails, the staging directory (holding the
    only backup of overwritten originals) is preserved instead of deleted
    and its path is attached to the raised exception for manual recovery.
    """
    target_dir = Path(out_dir)
    shared_id_map: Dict[str, str] = {}
    entries: List[Tuple[str, Any, Path]] = []
    for key, payload in sorted(snapshots.items()):
        if payload is None:
            continue
        safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", str(key)).strip("_") or "snapshot"
        ext = "html" if isinstance(payload, str) else "json"
        entries.append((key, payload, target_dir / f"canary_{safe_name}.{ext}"))

    def _final_text(payload: Any) -> str:
        if isinstance(payload, str):
            return diag_mod.sanitize_fixture_text(
                payload, id_map=shared_id_map, extra_redactions=extra_redactions,
                include_local_blocklist=True,
            )[0]
        scrubbed, _ = sanitize_captured_snapshot(
            payload, id_map=shared_id_map, extra_redactions=extra_redactions
        )
        return json.dumps(scrubbed, ensure_ascii=False, indent=2) + "\n"

    # 1. Reduce every fixture to its final text first, collecting the shared ID map.
    final_texts: List[Tuple[str, str, Path]] = [
        (key, _final_text(payload), out_path) for key, payload, out_path in entries
    ]

    # 2. Build the manifest AFTER fixture sanitization so synthetic_ids reflects the
    #    final mapping; iterate to a fixed point in case sanitizing the manifest
    #    itself allocates new synthetic IDs that must also be listed.
    if checks is not None:
        manifest_text = ""
        for _ in range(4):
            before = dict(shared_id_map)
            manifest = build_manifest(
                checks, suite_spec, skeletons or {},
                [p.name for _k, _t, p in final_texts] + ["manifest.json"],
                sorted(shared_id_map.values()),
            )
            manifest_text = _final_text(manifest)
            if shared_id_map == before:
                break
        final_texts.append(("manifest", manifest_text, target_dir / "manifest.json"))

    # 3. Unified PII gate over the exact bytes that will be written.
    findings: List[str] = []
    for _key, text, out_path in final_texts:
        findings.extend(
            diag_mod.scan_text_for_pii(
                text, label=out_path.name, include_local_blocklist=True
            )
        )
    if findings:
        raise diag_mod.PiiGateError(findings)

    # 4. Stage every pre-scanned final text in a temp subdirectory of the target
    #    (same filesystem, so publish is an atomic os.replace; skip_sanitize still
    #    re-runs the PII gate inside export_sanitized_fixture on identical content),
    #    then publish the whole batch. Any failure rolls back to zero new files.
    if not final_texts:
        return []
    created_target_dir = not target_dir.exists()
    target_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".canary-staging-", dir=target_dir))
    dumped: List[Dict[str, Any]] = []
    published: List[Path] = []
    backups: Dict[Path, Path] = {}
    keep_staging = False
    try:
        for key, text, out_path in final_texts:
            res = diag_mod.export_sanitized_fixture(
                text, staging / out_path.name, id_map=shared_id_map,
                extra_redactions=extra_redactions, include_local_blocklist=True,
                skip_sanitize=True,
            )
            dumped.append({"key": key, **res, "path": str(out_path)})
        # Park same-named originals inside staging so a mid-publish failure can
        # restore them; unrelated files in target_dir are never touched.
        for _key, _text, out_path in final_texts:
            if out_path.exists():
                backup = staging / f".backup-{out_path.name}"
                os.replace(out_path, backup)
                backups[out_path] = backup
        for _key, _text, out_path in final_texts:
            os.replace(staging / out_path.name, out_path)
            published.append(out_path)
    except BaseException as exc:
        rollback_errors: List[str] = []
        for out_path in published:
            try:
                out_path.unlink()
            except OSError as rb_exc:
                rollback_errors.append(f"withdraw {out_path}: {rb_exc}")
        for out_path, backup in backups.items():
            if backup.exists() and not out_path.exists():
                try:
                    os.replace(backup, out_path)
                except OSError as rb_exc:
                    rollback_errors.append(f"restore {backup} -> {out_path}: {rb_exc}")
        if rollback_errors:
            # Never delete the only backup of overwritten originals when the
            # rollback itself failed; keep staging and surface its path.
            keep_staging = True
            note = (
                "canary fixture rollback incomplete; staging backup preserved "
                f"at {staging} for manual recovery: " + "; ".join(rollback_errors)
            )
            try:
                exc.add_note(note)  # type: ignore[attr-defined]
            except Exception:
                pass
            exc.rollback_backup_dir = str(staging)  # type: ignore[attr-defined]
        raise
    finally:
        if not keep_staging:
            shutil.rmtree(staging, ignore_errors=True)
            if created_target_dir:
                try:
                    target_dir.rmdir()
                except OSError:
                    pass
    return dumped

def _probe_chat_domain(
    cdp_chat: Any,
    snapshots: Dict[str, Any],
) -> Tuple[List[CanaryCheckResult], bool]:
    """Run read-only /chat Tab contract checks without ever reloading /chat."""
    results: List[CanaryCheckResult] = []
    safety_hit = False

    safety_res = cdp_chat.call_js_file("safety.js", {"action": "safety"}) or {}
    has_login = bool(safety_mod.check_login_cookies(cdp_chat, retry_delay=0.2, fail_open=True))
    captcha = bool(safety_res.get("captcha_detected"))
    login_modal = bool(safety_res.get("visible_login_modal"))
    if captcha or login_modal or not has_login:
        safety_hit = True
        results.append(
            CanaryCheckResult(
                check_id="chat.safety_clear",
                domain="chat",
                severity="required",
                status="fail",
                detail=f"has_login={has_login},captcha={captcha},login_modal={login_modal}",
            )
        )
        return results, safety_hit

    results.append(CanaryCheckResult("chat.safety_clear", "chat", "required", "pass", "ok"))

    inbox = cdp_chat.call_js_file("chat_probe.js", {"action": "inbox", "limit": 5}) or {}
    snapshots["chat_inbox"] = inbox
    anchor_count = int(inbox.get("anchor_count") or 0)
    convs = inbox.get("conversations") or []
    if anchor_count > 0:
        results.append(
            CanaryCheckResult(
                "chat.conversation_item_anchor",
                "chat",
                "required",
                "pass",
                f"anchors={anchor_count},rows={len(convs)}",
            )
        )
    elif convs:
        results.append(
            CanaryCheckResult(
                "chat.conversation_item_anchor",
                "chat",
                "required",
                "degraded",
                f"anchors=0,fallback_rows={len(convs)}",
                degraded_via=inbox.get("degraded_via") or "geometry_fallback",
            )
        )
    else:
        results.append(
            CanaryCheckResult(
                "chat.conversation_item_anchor",
                "chat",
                "required",
                "fail",
                "no_conversation_items_found",
            )
        )

    conv_fiber = cdp_chat.call_js_file(
        "fiber_reader.js",
        {"selector": '[data-e2e="conversation-item"]', "kind": "conversation", "max_depth": 25},
    ) or {}
    if conv_fiber.get("found") and isinstance(conv_fiber.get("data"), dict):
        cdata = conv_fiber["data"]
        results.append(
            CanaryCheckResult(
                "chat.conversation_fiber_proto",
                "chat",
                "degraded",
                "pass",
                f"depth={conv_fiber.get('depth')},biz_type={cdata.get('biz_type')},is_muted={cdata.get('is_muted')}",
            )
        )
    else:
        results.append(
            CanaryCheckResult(
                "chat.conversation_fiber_proto",
                "chat",
                "degraded",
                "degraded",
                str(conv_fiber.get("reason") or "conversation_fiber_unavailable"),
                degraded_via="dom_text_fallback",
            )
        )

    comp = cdp_chat.call_js_file("composer.js", {"action": "probe", "mode": "chat"}) or {}
    if comp.get("found"):
        results.append(
            CanaryCheckResult(
                "chat.msg_input_slate",
                "chat",
                "degraded",
                "pass",
                f"engine={comp.get('engine')},selector={comp.get('selector')}",
            )
        )
    else:
        results.append(
            CanaryCheckResult(
                "chat.msg_input_slate",
                "chat",
                "degraded",
                "degraded",
                "chat_composer_not_mounted_or_no_open_conversation",
            )
        )

    msgs = cdp_chat.call_js_file("chat_probe.js", {"action": "snapshot_baseline"}) or {}
    if msgs.get("ok") and not msgs.get("degraded"):
        snapshots["chat_messages"] = msgs
        results.append(
            CanaryCheckResult(
                "chat.msg_item_content_anchor",
                "chat",
                "degraded",
                "pass",
                f"boxes={msgs.get('total_boxes')},col_rev={msgs.get('is_column_reverse')}",
            )
        )
    elif msgs.get("ok"):
        snapshots["chat_messages"] = msgs
        results.append(
            CanaryCheckResult(
                "chat.msg_item_content_anchor",
                "chat",
                "degraded",
                "degraded",
                f"boxes={msgs.get('total_boxes')}",
                degraded_via=msgs.get("degraded_via") or "legacy_message_list_fallback",
            )
        )
    else:
        results.append(
            CanaryCheckResult(
                "chat.msg_item_content_anchor",
                "chat",
                "degraded",
                "degraded",
                str(msgs.get("error") or "no_conversation_currently_open"),
            )
        )

    return results, safety_hit


def _collect_hot_video_ids(cdp_work: Any, tap: CDPNetworkTap) -> List[str]:
    """Live Deviation 8: discover sample video aweme_ids from tab/feed or /hot DOM links, NEVER hot group_id."""
    found: List[str] = []
    seen = set()
    for feed_pl in tap.payloads.get("tab_feed") or ():
        for aid in extract_feed_sample_aweme_ids(feed_pl, max_items=5):
            if aid not in seen:
                seen.add(aid)
                found.append(aid)
    if found:
        return found[:5]

    link_loc = cdp_work.call_js_file(
        "locator.js",
        get_selector_spec("hot_video_links").to_locator_args(
            include_hidden=True,
            return_all=True,
            limit=20,
        ),
    ) or {}
    hrefs: List[str] = []
    for cand in link_loc.get("candidates") or []:
        if isinstance(cand, dict) and cand.get("href"):
            hrefs.append(str(cand["href"]))
    return extract_video_ids_from_hrefs(hrefs, max_items=5)


def _probe_hot_domain(
    cdp_work: Any,
    snapshots: Dict[str, Any],
    *,
    budget: TaskBudget,
    wait_sec: float = 12.0,
    video_grace_sec: float = 3.5,
) -> Tuple[List[CanaryCheckResult], bool, List[str]]:
    """Run read-only /hot contract checks and discover real non-live sample video aweme_ids."""
    results: List[CanaryCheckResult] = []
    safety_hit = False
    discovered_aweme_ids: List[str] = []

    tap = CDPNetworkTap(
        routes={
            "hot_search_list": HOT_SEARCH_LIST_RE,
            "tab_feed": TAB_FEED_RE,
        },
        immediate_fetch=True,
    )
    tap.enable(cdp_work)
    cdp_work.navigate(HOTBOARD_URL)

    dl = time.monotonic() + min(max(1.0, float(wait_sec)), budget.cap_timeout(12.0, floor_s=2.0))
    hot_parsed: Optional[Dict[str, Any]] = None
    hot_ready_at: Optional[float] = None
    while time.monotonic() < dl:
        cdp_work.pump_events(0.35)
        tap.collect(cdp_work)
        if not (hot_parsed and hot_parsed.get("ok")) and tap.payloads["hot_search_list"]:
            cand = parse_hot_search_list(tap.payloads["hot_search_list"][-1], limit=10)
            if cand.get("ok"):
                hot_parsed = cand
                hot_ready_at = time.monotonic()
        if hot_parsed and hot_parsed.get("ok"):
            discovered_aweme_ids = _collect_hot_video_ids(cdp_work, tap)
            if discovered_aweme_ids:
                break
            if hot_ready_at is not None and (time.monotonic() - hot_ready_at) >= max(0.0, float(video_grace_sec)):
                break
            time.sleep(0.25)

    safety_res = cdp_work.call_js_file("safety.js", {"action": "safety"}) or {}
    if safety_res.get("captcha_detected") or safety_res.get("visible_login_modal"):
        safety_hit = True
        results.append(
            CanaryCheckResult(
                "hot.safety_clear",
                "hot",
                "required",
                "fail",
                f"captcha={safety_res.get('captcha_detected')},login_modal={safety_res.get('visible_login_modal')}",
            )
        )
        return results, safety_hit, discovered_aweme_ids

    results.append(CanaryCheckResult("hot.safety_clear", "hot", "required", "pass", "ok"))

    if hot_parsed and hot_parsed.get("ok"):
        snapshots["hot_search_list"] = tap.payloads["hot_search_list"][-1]
        results.append(
            CanaryCheckResult(
                "hot.xhr_hot_search_list",
                "hot",
                "required",
                "pass",
                f"items={len(hot_parsed['items'])}",
            )
        )
    else:
        results.append(
            CanaryCheckResult(
                "hot.xhr_hot_search_list",
                "hot",
                "required",
                "fail",
                f"captured={len(tap.payloads['hot_search_list'])}",
            )
        )

    header_res = cdp_work.call_js_file("locator.js", {"action": "measure_header"}) or {}
    if header_res.get("exists"):
        results.append(
            CanaryCheckResult(
                "hot.header_measured",
                "hot",
                "degraded",
                "pass",
                f"bottom={header_res.get('header_bottom')},safe_top={header_res.get('safe_top')}",
            )
        )
    else:
        results.append(
            CanaryCheckResult(
                "hot.header_measured",
                "hot",
                "degraded",
                "degraded",
                f"fallback_safe_top={header_res.get('safe_top')}",
                degraded_via="fallback_header_top",
            )
        )

    if not discovered_aweme_ids:
        discovered_aweme_ids = _collect_hot_video_ids(cdp_work, tap)

    if discovered_aweme_ids:
        results.append(
            CanaryCheckResult(
                "hot.sample_video_discovered",
                "hot",
                "degraded",
                "pass",
                f"count={len(discovered_aweme_ids)}",
            )
        )
    else:
        results.append(
            CanaryCheckResult(
                "hot.sample_video_discovered",
                "hot",
                "degraded",
                "degraded",
                "no_public_video_link_or_tab_feed_discovered_on_hot",
            )
        )

    return results, safety_hit, discovered_aweme_ids


def _probe_work_domain(
    cdp_work: Any,
    sample_target: str,
    snapshots: Dict[str, Any],
    *,
    budget: TaskBudget,
    wait_sec: float = 12.0,
    hydrate_grace_sec: float = 4.5,
) -> Tuple[List[CanaryCheckResult], bool]:
    """Run read-only public work page contract checks (detail XHR, action bar, autoplay, comments)."""
    results: List[CanaryCheckResult] = []
    safety_hit = False

    aweme_id = cdp_mod.extract_aweme_id(sample_target) or ""
    if sample_target.startswith(("http://", "https://")):
        if cdp_mod.is_chat_url(sample_target):
            raise ValueError("refused_chat_url_on_work_tab")
        target_url = sample_target
    elif aweme_id:
        target_url = f"https://www.douyin.com/video/{aweme_id}"
    else:
        results.append(
            CanaryCheckResult(
                "work.safety_clear",
                "work",
                "required",
                "skipped",
                "no_sample_aweme_provided_or_discovered",
            )
        )
        return results, False

    tap = CDPNetworkTap(
        routes={
            "aweme_detail": AWEME_DETAIL_RE,
            "comment_list": COMMENT_LIST_RE,
        },
        immediate_fetch=True,
    )
    tap.enable(cdp_work)
    cdp_work.navigate(target_url)

    dl = time.monotonic() + min(max(1.5, float(wait_sec)), budget.cap_timeout(12.0, floor_s=2.0))
    detail_parsed: Optional[Dict[str, Any]] = None
    while time.monotonic() < dl:
        cdp_work.pump_events(0.35)
        tap.collect(cdp_work)
        if tap.payloads["aweme_detail"]:
            detail_parsed = parse_aweme_detail(tap.payloads["aweme_detail"][-1])
            if detail_parsed:
                break

    # Stop playback immediately before DOM hydration wait (Live Deviation 6 safe!)
    media_before = cdp_work.call_js_file("media_probe.js", {"action": "probe"}) or {}
    if media_before.get("any_playing"):
        cdp_work.call_js_file("media_probe.js", {"action": "pause_media"})

    safety_res = cdp_work.call_js_file("safety.js", {"action": "safety"}) or {}
    if safety_res.get("captcha_detected") or safety_res.get("visible_login_modal"):
        safety_hit = True
        results.append(
            CanaryCheckResult(
                "work.safety_clear",
                "work",
                "required",
                "fail",
                f"captcha={safety_res.get('captcha_detected')},login_modal={safety_res.get('visible_login_modal')}",
            )
        )
        return results, safety_hit

    if safety_res.get("unavailable"):
        results.append(
            CanaryCheckResult("work.safety_clear", "work", "required", "fail", "work_unavailable_or_error_page")
        )
        return results, False

    results.append(CanaryCheckResult("work.safety_clear", "work", "required", "pass", "ok"))

    # Wait up to hydrate_grace_sec after aweme/detail for xgplayer autoplay switch & comment_list hydration on Pi 5
    comment_loc = cdp_work.call_js_file(
        "locator.js", get_selector_spec("comment_list").to_locator_args()
    ) or {}
    comp_probe = cdp_work.call_js_file("composer.js", {"action": "probe", "mode": "comment"}) or {}
    hydrate_dl = min(dl, time.monotonic() + max(0.0, float(hydrate_grace_sec)))
    while time.monotonic() < hydrate_dl:
        has_autoplay = bool(media_before.get("autoplay_exists"))
        has_comments = bool(comment_loc.get("found")) and bool(
            comp_probe.get("found") or comp_probe.get("needs_lazy_wake_click")
        )
        if has_autoplay and has_comments:
            break
        cdp_work.pump_events(0.25)
        tap.collect(cdp_work)
        time.sleep(0.25)
        if not has_autoplay:
            media_before = cdp_work.call_js_file("media_probe.js", {"action": "probe"}) or {}
            if media_before.get("any_playing"):
                cdp_work.call_js_file("media_probe.js", {"action": "pause_media"})
        if not has_comments:
            comment_loc = cdp_work.call_js_file(
                "locator.js", get_selector_spec("comment_list").to_locator_args()
            ) or {}
            comp_probe = cdp_work.call_js_file("composer.js", {"action": "probe", "mode": "comment"}) or {}

    if detail_parsed:
        snapshots["work_aweme_detail"] = tap.payloads["aweme_detail"][-1]
        results.append(
            CanaryCheckResult(
                "work.xhr_aweme_detail",
                "work",
                "required",
                "pass",
                f"kind={detail_parsed.get('kind')},user_digged={detail_parsed.get('user_digged')}",
            )
        )
    else:
        results.append(
            CanaryCheckResult("work.xhr_aweme_detail", "work", "required", "fail", "aweme_detail_xhr_not_captured")
        )

    bar_res = cdp_work.call_js_file("media_probe.js", {"action": "detail_bar", "action_type": "like"}) or {}
    snapshots["work_detail_bar"] = bar_res
    cands = bar_res.get("state_candidates") or []
    detail_bar = bar_res.get("detail_bar") or {}
    arb = arbitrate_work_react_state(
        "like",
        anchor=cands[0] if cands else None,
        detail_xhr=detail_parsed,
        fiber_aweme=detail_bar.get("fiber_aweme"),
    )
    has_click_target = any(c.get("visible") for c in cands) or bool(detail_bar.get("matched_item"))
    if arb.get("reliable") and has_click_target:
        results.append(
            CanaryCheckResult(
                "work.action_bar_state_and_target",
                "work",
                "required",
                "pass",
                f"state={arb['state']},tier={arb['winning_tier']},via={detail_bar.get('matched_via') or 'player_e2e'}",
            )
        )
    else:
        results.append(
            CanaryCheckResult(
                "work.action_bar_state_and_target",
                "work",
                "required",
                "fail",
                f"reliable={arb.get('reliable')},reason={arb.get('reason')},has_click_target={has_click_target}",
            )
        )

    if media_before.get("autoplay_exists"):
        results.append(
            CanaryCheckResult(
                "work.autoplay_switch_contract",
                "work",
                "degraded",
                "pass",
                f"e2e_state={media_before.get('autoplay_e2e_state')},autoplay_on={media_before.get('autoplay_on')}",
            )
        )
    else:
        results.append(
            CanaryCheckResult(
                "work.autoplay_switch_contract",
                "work",
                "degraded",
                "degraded",
                "autoplay_switch_absent_on_page",
            )
        )

    if comment_loc.get("found") and (comp_probe.get("found") or comp_probe.get("needs_lazy_wake_click")):
        results.append(
            CanaryCheckResult(
                "work.comment_list_and_trigger",
                "work",
                "degraded",
                "pass",
                f"mounted={comp_probe.get('mounted')},lazy_trigger={comp_probe.get('needs_lazy_wake_click')}",
            )
        )
    else:
        results.append(
            CanaryCheckResult(
                "work.comment_list_and_trigger",
                "work",
                "degraded",
                "degraded",
                f"comment_list={comment_loc.get('found')},composer={comp_probe.get('found')}",
            )
        )

    return results, safety_hit


def run_canary(
    *,
    suite: str = "core",
    sample_aweme: str = "",
    dump_sanitized_fixture: Optional[Union[Path, str]] = None,
    timeout_s: float = DEFAULT_CANARY_TIMEOUT,
    connect_chat_fn: Optional[Callable[[], Any]] = None,
    connect_work_fn: Optional[Callable[[], Any]] = None,
    park_work_fn: Optional[Callable[[Any, str], Any]] = None,
    extra_redactions: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """
    Execute read-only canary checks across requested suite ('core'|'chat'|'work'|'all').
    Dependency-injectable connection callables make full offline testing deterministic.
    """
    t0 = time.monotonic()
    suite_spec = get_canary_suite(suite)
    budget = TaskBudget(timeout_s=timeout_s, heartbeat_s=0.0)
    checks: List[CanaryCheckResult] = []
    snapshots: Dict[str, Any] = {}
    skeletons: Dict[str, Dict[str, Any]] = {}
    spec_by_id = {c.check_id: c for c in suite_spec.checks}
    safety_hit = False
    discovered_aweme_ids: List[str] = []

    if "chat" in suite_spec.domains:
        cdp_chat = None
        try:
            if connect_chat_fn is not None:
                cdp_chat = connect_chat_fn()
            else:
                cdp_chat, _ = cdp_mod.connect_chat_hydrated(bring_to_front=False)
            chat_results, chat_safety = _probe_chat_domain(cdp_chat, snapshots)
            checks.extend(chat_results)
            if dump_sanitized_fixture:
                capture_dom_skeletons(cdp_chat, chat_results, spec_by_id, snapshots, skeletons)
            safety_hit = safety_hit or chat_safety
        except Exception as exc:
            checks.append(
                CanaryCheckResult("chat.connection", "chat", "required", "fail", str(exc)[:160])
            )
        finally:
            if cdp_chat is not None:
                try:
                    cdp_chat.close()
                except Exception:
                    pass

    if ("hot" in suite_spec.domains or "work" in suite_spec.domains) and not safety_hit:
        cdp_work = None
        work_tid = ""
        try:
            if connect_work_fn is not None:
                cdp_work = connect_work_fn()
            else:
                # Bring work Tab to front so Wayland Chromium does not throttle background rendering;
                # finally always parks work Tab back to about:blank and refocuses /chat.
                cdp_work = cdp_mod.connect_tab(role="work", bring_to_front=True, create_if_missing=True)
            bring_fn = getattr(cdp_work, "bring_to_front", None)
            if callable(bring_fn):
                try:
                    bring_fn()
                except Exception:
                    pass
            work_tid = str(getattr(cdp_work, "target_id", "") or "")

            if "hot" in suite_spec.domains:
                hot_results, hot_safety, discovered = _probe_hot_domain(
                    cdp_work, snapshots, budget=budget
                )
                checks.extend(hot_results)
                if dump_sanitized_fixture:
                    # Capture before the work probe navigates the tab away from /hot.
                    capture_dom_skeletons(cdp_work, hot_results, spec_by_id, snapshots, skeletons)
                safety_hit = safety_hit or hot_safety
                discovered_aweme_ids.extend(discovered)

            if "work" in suite_spec.domains and not safety_hit:
                effective_sample = str(sample_aweme or "").strip() or (
                    discovered_aweme_ids[0] if discovered_aweme_ids else ""
                )
                work_results, work_safety = _probe_work_domain(
                    cdp_work, effective_sample, snapshots, budget=budget
                )
                checks.extend(work_results)
                if dump_sanitized_fixture:
                    capture_dom_skeletons(cdp_work, work_results, spec_by_id, snapshots, skeletons)
                safety_hit = safety_hit or work_safety
        except Exception as exc:
            checks.append(
                CanaryCheckResult("work.connection", "work", "required", "fail", str(exc)[:160])
            )
        finally:
            if cdp_work is not None:
                try:
                    if park_work_fn is not None:
                        park_work_fn(cdp_work, work_tid)
                    else:
                        cdp_mod.park_work_and_refocus_chat(cdp_work, work_tid)
                except Exception:
                    pass
                try:
                    cdp_work.close()
                except Exception:
                    pass

    overall_status, exit_code, warnings = evaluate_canary_status(checks, safety_hit=safety_hit)

    dumped_fixtures: List[Dict[str, Any]] = []
    if dump_sanitized_fixture:
        dumped_fixtures = dump_canary_fixtures(
            snapshots,
            dump_sanitized_fixture,
            extra_redactions=extra_redactions,
            checks=checks,
            suite_spec=suite_spec,
            skeletons=skeletons,
        )

    return {
        "ok": overall_status in ("healthy", "degraded"),
        "status": overall_status,
        "exit_code": exit_code,
        "suite": suite_spec.name,
        "safety_hit": safety_hit,
        "ms": round((time.monotonic() - t0) * 1000.0, 1),
        "checks": [c.to_dict() for c in checks],
        "degraded_warnings": warnings,
        "dumped_fixtures": dumped_fixtures,
    }


def register_canary_subparser(subparsers: Any) -> argparse.ArgumentParser:
    """Register the read-only `canary` CLI subcommand on `douyin-ctl.py`'s argparse subparsers."""
    p = subparsers.add_parser(
        "canary",
        help="Read-only frontend/protocol canary probe (healthy / degraded / broken)",
    )
    p.add_argument(
        "--suite",
        choices=("core", "chat", "work", "all"),
        default="core",
        help="Canary suite to run (default: core = /chat + /hot)",
    )
    p.add_argument(
        "--sample-aweme",
        default="",
        help="Optional public aweme_id or URL for work suite (otherwise auto-discovered safely)",
    )
    p.add_argument(
        "--dump-sanitized-fixture",
        default="",
        help="Optional directory to export PII-gated sanitized JSON fixtures",
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_CANARY_TIMEOUT,
        help=f"Overall timeout in seconds (default: {DEFAULT_CANARY_TIMEOUT})",
    )
    p.set_defaults(func=cmd_canary)
    return p


def cmd_canary(args: argparse.Namespace) -> None:
    """CLI handler for `douyin-ctl.py canary`."""
    res = run_canary(
        suite=getattr(args, "suite", "core"),
        sample_aweme=getattr(args, "sample_aweme", ""),
        dump_sanitized_fixture=getattr(args, "dump_sanitized_fixture", "") or None,
        timeout_s=float(getattr(args, "timeout", DEFAULT_CANARY_TIMEOUT) or DEFAULT_CANARY_TIMEOUT),
    )
    out_json(sanitize_surrogates(res), int(res.get("exit_code", EXIT_OK)))


__all__ = [
    "CanaryCheckResult",
    "extract_video_ids_from_hrefs",
    "evaluate_canary_status",
    "sanitize_captured_snapshot",
    "dump_canary_fixtures",
    "run_canary",
    "register_canary_subparser",
    "cmd_canary",
]
