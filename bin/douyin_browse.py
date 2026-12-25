#!/usr/bin/env python3
"""
douyin_browse.py — Thin compatibility facade re-exporting `douyin_bot.features.browse.*`.

All implementation lives in `douyin_bot/features/browse/`. Attribute assignments
(e.g. `unittest.mock.patch.object(dbrowse, ...)`) are transparently mirrored onto
every owning submodule in `douyin_bot.features.browse`.
"""
from __future__ import annotations

import base64
import sys
import time
import types
from pathlib import Path
from typing import Any, Dict, Tuple

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

from douyin_bot.features import browse as _pkg  # noqa: E402
from douyin_bot.features.browse import *  # noqa: E402, F401, F403
from douyin_bot.features.browse import (  # noqa: E402, F401
    HotboardNetworkCapture,
    ListNetworkCapture,
    MultiNetworkCapture,
    cdpmod,
    da,
    dc,
    dr,
    _NOTICE_BADGE_ONLY_TOKENS,
    _NOTICE_ONLINE_STRIP_RE,
    _NOTICE_REL_BADGE_SUFFIX_RE,
    _advance_one_feed_item,
    _click_profile_tab,
    _coerce_bool_flag,
    _dedupe_location_parts,
    _dwell_with_budget,
    _extract_notice_schema_ids,
    _extract_notice_user,
    _extract_step_error_summary,
    _feed_item_needs_hydration,
    _feed_item_signature,
    _follow_handler,
    _format_browse_feed_item,
    _has_notice_list_payload,
    _locate_follow_button_dom,
    _match_notice_card_for_comment,
    _maybe_confirm_unfollow_dialog,
    _normalize_duration_sec,
    _parse_cn_hot_value,
    _parse_hotboard_entry,
    _payloads_have_more,
    _prepare_follow_button_with_occlusion,
    _prepare_notification_card_click,
    _read_hotboard_dom_fallback,
    _read_notifications_dom_fallback,
    _read_notifications_dom_online_map,
    _read_profile_dom_info,
    _read_profile_tab_dom_works,
    _read_search_dom_users,
    _safe_int_or_default,
    _scan_notification_popover_cards,
    _scroll_notifications_popover,
    _select_notifications_filter,
    _select_worst_exit_code,
    _settle_feed_item_hydration,
    _trigger_notifications_panel,
    _wrap_handler,
)

_SYNC_TARGETS: Dict[str, Tuple[types.ModuleType, ...]] = {}
for _mod in (_pkg,) + _pkg.SUBMODULES:
    for _sym in list(vars(_mod).keys()):
        if _sym.startswith("__"):
            continue
        _prev = _SYNC_TARGETS.get(_sym, ())
        if _mod not in _prev:
            _SYNC_TARGETS[_sym] = _prev + (_mod,)


class _FacadeModule(types.ModuleType):
    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        for target_mod in _SYNC_TARGETS.get(name, ()):
            if hasattr(target_mod, name):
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
