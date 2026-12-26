#!/usr/bin/env python3
"""
douyin_cdp.py — Thin compatibility facade re-exporting `douyin_bot.runtime.*`.

All runtime implementation lives in `douyin_bot/runtime/`. This module re-exports
every historical symbol and transparently mirrors attribute assignments (such as
`unittest.mock.patch.object(cdpmod, ...)`) onto the owning runtime submodules.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
import types
from pathlib import Path
from typing import Any, Dict, Tuple

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from douyin_bot.runtime import (  # noqa: E402
    cdp as _cdp,
    config as _config,
    db as _db,
    diag as _diag,
    guards as _guards,
    interact as _interact,
    io_contract as _io_contract,
    ledger as _ledger,
    lock as _lock,
    network as _network,
    safety as _safety,
    user_index as _user_index,
    workflow as _workflow,
)

# Re-export optional websocket module for legacy callers/tests
websocket = _cdp.websocket

# Explicitly re-export all runtime symbols for static analyzers and `from douyin_cdp import ...`
from douyin_bot.runtime.config import (  # noqa: E402, F401
    BIN_DIR,
    CDP_HTTP,
    CHAT_URL,
    CHROMIUM_SERVICE,
    DEFAULT_LOCKFILE,
    HEADER_SAFE_TOP,
    LEGACY_LOCK_ENV_FLAGS,
    LOCK_ENV_FLAG,
    LOCK_WRAPPER,
    LOG_DIR,
    LOGIN_COOKIE_NAMES,
    NETWORK_ENABLE_PARAMS,
    REFS_DIR,
    SEND_ENV_FILE,
    STATE_DB,
    STATE_DIR,
    TARGET_TAG_ATTR,
    TMP_DIR,
    WORK_PARK_URL,
    _env_path,
    _read_env,
    _resolve_bin_dir,
    _strip_matching_quotes,
    get_default_self_author,
    is_loopback_cdp_host,
    is_send_allowed,
    load_send_env,
    probe_chromium_status,
    probe_memory,
    probe_system_metrics,
    probe_temperature,
    probe_throttled,
    read_config_value,
    reset_deprecation_warnings,
    validate_cdp_http_endpoint,
)
from douyin_bot.runtime.io_contract import (  # noqa: E402, F401
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_LOCK_BUSY,
    EXIT_OK,
    EXIT_RUNTIME_ERR,
    EXIT_UNKNOWN_AUDIT,
    UNTRUSTED_BOUNDARY_TAG,
    UNTRUSTED_UGC_KEYS,
    UNTRUSTED_UGC_MAP_KEYS,
    TaskBudget,
    emit_heartbeat,
    human_pause,
    is_wrap_untrusted_enabled,
    maybe_prepare_json_output,
    out_json,
    sanitize_surrogates,
    wrap_untrusted_payload,
    wrap_untrusted_text,
)
from douyin_bot.runtime.db import (  # noqa: E402, F401
    REQUIRED_TABLES,
    STATE_SCHEMA_SQL,
    _ensure_state_tables,
    _resolve_db_path,
    connect_db,
    db_get_state,
    db_set_state,
    init_db,
    log_event,
    log_info_event,
    log_safety_pause,
    open_db,
)
from douyin_bot.runtime.lock import (  # noqa: E402, F401
    LockBusyError,
    acquire_file_lock,
    ensure_locked,
    get_ancestor_pids,
    hold_file_lock,
    is_already_under_lock,
    read_lock_holder,
    resolve_lockfile,
)
from douyin_bot.runtime.cdp import (  # noqa: E402, F401
    CDPClient,
    DEFAULT_JS_DIR,
    KEY_SPECS,
    MAX_CDP_EVENTS,
    VISIBLE_LOGIN_MODAL_JS,
    _create_tab,
    activate_page_tab,
    browser_cdp_call,
    clear_js_fn_cache,
    close_page_tab,
    connect_chat_hydrated,
    connect_tab,
    create_page_tab,
    ensure_chat_tab,
    extract_aweme_id,
    get_chat_tab,
    get_page_tab,
    get_work_tab,
    is_chat_url,
    is_transient_nav_error,
    list_page_tabs,
    load_js_fn,
    park_work,
    park_work_and_refocus_chat,
)
from douyin_bot.runtime.network import (  # noqa: E402, F401
    CDPNetworkTap,
    IGNORED_RESOURCE_TYPES,
    extract_request_params,
    parse_json_or_chunked_stream,
    parse_url_query_params,
)
from douyin_bot.runtime.safety import (  # noqa: E402, F401
    AUTH_ERROR_CODES,
    AUTOPLAY_ACTIVE_STATES,
    CAPTCHA_MSG_RE,
    DOUYIN_ERROR_MAP,
    RATE_LIMIT_ERROR_CODES,
    RATE_LIMIT_MSG_RE,
    _AUTH_LOGIN_RE,
    _BLOCKED_PRIVACY_RE,
    _CAPTCHA_VERIFY_RE,
    _CONTENT_BLOCKED_RE,
    _EXPLICIT_CAPTCHA_RE,
    _PERMISSION_TEXT_RE,
    _TARGET_MISSING_RE,
    _format_heuristic_message,
    capture_visible_toast,
    check_login_cookies,
    check_page_health,
    check_safety,
    read_and_stop_playback,
    stop_playback,
    translate_douyin_error,
)
from douyin_bot.runtime.diag import (  # noqa: E402, F401
    PiiGateError,
    SYNTHETIC_AWEME_MAX,
    SYNTHETIC_AWEME_MIN,
    _probe_viewport_rect,
    capture_failure_diag,
    export_sanitized_fixture,
    sanitize_fixture_obj,
    sanitize_fixture_text,
    scan_text_for_pii,
)
from douyin_bot.runtime.guards import (  # noqa: E402, F401
    ACCOUNT_COOKIE_NAMES,
    COOLDOWN_BACKOFF_SECONDS,
    SENSITIVE_PATTERNS,
    WRITE_FUSE_ACTION_TO_BUCKET,
    WRITE_FUSE_BUCKETS,
    WRITE_FUSE_RETENTION_SECONDS,
    _format_sqlite_utc,
    _format_utc_iso,
    _resolve_fuse_limit,
    allow_chat,
    bind_account_fingerprint,
    check_sensitive_text,
    check_write_cooldown,
    check_write_fuse,
    clear_rate_limit_cooldown,
    compute_account_fingerprint,
    count_sends_last_hour,
    evaluate_write_safety_guards,
    get_bound_account_fingerprint,
    get_write_fuse_summary,
    is_chat_allowed,
    list_allowed_chats,
    mask_account_id,
    probe_current_account_detail,
    probe_current_account_id,
    record_rate_limit_cooldown,
    record_send_log,
    record_write_fuse_event,
    reset_account_fingerprint,
    reset_cooldown_streak_on_success,
    resolve_write_fuse_bucket,
    seconds_since_last_send,
    verify_account_fingerprint,
)
from douyin_bot.runtime.interact import (  # noqa: E402, F401
    INTERACTIVE_ROLES,
    capture_ax_snapshot,
    check_strict_occlusion_at_point,
    clear_element_tag,
    compensate_header_occlusion,
    compute_header_compensation_delta,
    compute_scroll_steps,
    ensure_target_focused,
    evaluate_occlusion_flags,
    human_move_and_click,
    human_scroll,
    load_refs,
    make_target_nonce,
    refs_file_for_role,
    reset_page_scroll_top,
    resolve_target_point,
    save_refs,
    scroll_to_comment_section,
    tag_element_by_js,
)
from douyin_bot.runtime.user_index import (  # noqa: E402, F401
    MAX_AGENT_MEMO_CHARS,
    MAX_LAST_INTERACTIONS,
    MAX_PREV_NICKNAMES,
    VALID_RELATIONS,
    can_claim_whitelist_by_name,
    forget_user,
    format_user_ctx,
    is_explicit_user_key,
    list_users,
    lookup_user,
    lookup_user_ctx,
    normalize_alias_name,
    promote_whitelisted_user,
    record_interaction,
    resolve_chat_target,
    resolve_whitelist_alias,
    resolve_user,
    set_memo,
    upsert_user,
)
from douyin_bot.runtime.workflow import (  # noqa: E402, F401
    WriteWorkflowContext,
    WriteWorkflowRunner,
)

# Map re-exported symbols to the owning runtime submodule(s) so `unittest.mock.patch.object(cdpmod, ...)`
# propagates cleanly into the underlying runtime implementation and restores cleanly on exit.
_OWNER_MODULES: Tuple[types.ModuleType, ...] = (
    _config,
    _io_contract,
    _db,
    _lock,
    _cdp,
    _network,
    _safety,
    _diag,
    _guards,
    _interact,
    _user_index,
    _workflow,
)

_SYNC_TARGETS: Dict[str, Tuple[types.ModuleType, ...]] = {}
for _mod in _OWNER_MODULES:
    for _sym in getattr(_mod, "__all__", ()):
        _prev = _SYNC_TARGETS.get(_sym, ())
        if _mod not in _prev:
            _SYNC_TARGETS[_sym] = _prev + (_mod,)

# Extra cross-module references for key patchable symbols
for _sym, _extra in (
    ("STATE_DB", (_config,)),
    ("TMP_DIR", (_config,)),
    ("SEND_ENV_FILE", (_config,)),
    ("CDP_HTTP", (_config,)),
    ("DEFAULT_LOCKFILE", (_config,)),
    ("LOCK_WRAPPER", (_config,)),
    ("websocket", (_cdp,)),
):
    _prev = _SYNC_TARGETS.get(_sym, ())
    for _m in _extra:
        if _m not in _prev:
            _prev = _prev + (_m,)
    _SYNC_TARGETS[_sym] = _prev


class _FacadeModule(types.ModuleType):
    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        for target_mod in _SYNC_TARGETS.get(name, ()):
            setattr(target_mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        for target_mod in _SYNC_TARGETS.get(name, ()):
            if hasattr(target_mod, name):
                delattr(target_mod, name)


_orig_mod = sys.modules.get(__name__)
if _orig_mod is not None and not isinstance(_orig_mod, _FacadeModule):
    _proxy = _FacadeModule(__name__, __doc__)
    _proxy.__dict__.update(_orig_mod.__dict__)
    sys.modules[__name__] = _proxy
