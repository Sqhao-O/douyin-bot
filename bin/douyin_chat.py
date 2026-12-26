#!/usr/bin/env python3
"""
bin/douyin_chat.py — Backward-compatible thin re-export facade for douyin_bot.features.chat.

Preserves all public symbols and mock.patch compatibility across submodules.
"""
from __future__ import annotations

import sys
import time  # noqa: F401
import types
from pathlib import Path
from typing import Any, Dict, Tuple

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

import douyin_cdp as cdpmod  # noqa: E402, F401
from douyin_bot.features import chat as _chat_pkg  # noqa: E402
from douyin_bot.features.chat import actions, composer_ops, helpers, im_emoji, im_file, im_sender, im_upload, inbox, messages  # noqa: E402
from douyin_bot.features.chat import *  # noqa: E402, F401, F403
from douyin_bot.features.chat import __all__ as _CHAT_ALL  # noqa: E402
from douyin_bot.runtime import interact  # noqa: E402, F401

_SUBMODULES: Tuple[Any, ...] = (
    _chat_pkg,
    helpers,
    inbox,
    messages,
    composer_ops,
    actions,
    im_upload,
    im_sender,
    im_emoji,
    im_file,
)

_OWNER_MODULES: Dict[str, Tuple[Any, ...]] = {
    "collect_chat_messages": (_chat_pkg, messages, composer_ops, actions),
    "open_message_context_menu": (_chat_pkg, messages, composer_ops),
    "dismiss_context_menu": (_chat_pkg, messages, composer_ops),
    "_is_context_menu_open": (_chat_pkg, messages, composer_ops),
    "_read_open_context_menu": (_chat_pkg, messages),
    "select_emoji_reaction_candidate": (_chat_pkg, helpers, messages),
    "select_quote_message_candidate": (_chat_pkg, helpers, messages, composer_ops),
    "exit_chat_search_mode_if_open": (_chat_pkg, inbox),
    "_probe_open_chat": (_chat_pkg, inbox),
    "_verify_open_chat_matches": (_chat_pkg, inbox),
    "_find_visible_conversation_point": (_chat_pkg, inbox),
    "_click_and_wait_conversation_open": (_chat_pkg, inbox),
    "ensure_conversation_open": (_chat_pkg, inbox, actions, im_sender),
    "open_im_drawer": (_chat_pkg, inbox),
    "send_chat_image": (_chat_pkg, composer_ops, actions),
    "focus_chat_input": (_chat_pkg, composer_ops, actions),
    "locate_profile_dm_button": (_chat_pkg, composer_ops, actions),
    "inspect_inline_dm_drawer": (_chat_pkg, composer_ops, actions),
    "react_to_message_in_open_chat": (_chat_pkg, messages, actions),
    "recall_message_in_open_chat": (_chat_pkg, messages, actions),
    "scroll_chat_history_up": (_chat_pkg, messages, actions),
    "probe_conversation_context": (_chat_pkg, im_sender),
    "send_raw_chat_message": (_chat_pkg, im_sender, im_emoji, im_file),
    "MediaUploader": (_chat_pkg, im_upload, im_emoji, im_file),
    "default_http_request": (_chat_pkg, im_upload, im_sender, im_emoji),
    "extract_cookie_header_from_cdp": (_chat_pkg, im_upload, im_sender, im_emoji),
    "fetch_emoji_catalog": (_chat_pkg, im_emoji),
    "run_list_emojis": (_chat_pkg, im_emoji),
    "run_say_emoji": (_chat_pkg, im_emoji),
    "run_say_file": (_chat_pkg, im_file),
    "interact": (messages, composer_ops),
}


class _FacadeModule(types.ModuleType):
    """Module proxy forwarding attribute patches to the owning feature submodules."""

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        targets = _OWNER_MODULES.get(name)
        if targets is not None:
            for mod in targets:
                if hasattr(mod, name):
                    setattr(mod, name, value)
        else:
            for mod in _SUBMODULES:
                if name in mod.__dict__:
                    setattr(mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)


if __name__ in sys.modules:
    _cur = sys.modules[__name__]
    if not isinstance(_cur, _FacadeModule):
        _cur.__class__ = _FacadeModule

__all__ = list(_CHAT_ALL) + ["cdpmod", "interact", "time"]
