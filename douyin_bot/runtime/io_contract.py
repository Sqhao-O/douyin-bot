#!/usr/bin/env python3
"""
douyin_bot.runtime.io_contract — CLI output contract, exit codes, TaskBudget, stderr heartbeat,
and optional Indirect Prompt Injection boundary wrapping for untrusted user-generated content.

Invariants:
  - stdout is ALWAYS a single clean JSON object (sanitized of lone UTF-16 surrogates).
  - Progress heartbeats and diagnostic warnings go ONLY to stderr.
  - Standard exit codes: 0 / 1 / 2 / 3 / 4 / 5 / 6 / 75.
  - Optional `DOUYIN_BOT_WRAP_UNTRUSTED=1` wraps untrusted UGC fields in
    `<untrusted_douyin_content>...</untrusted_douyin_content>` with escaped closing delimiters.
"""
from __future__ import annotations

import json
import os
import random
import re
import sys
import time
import unicodedata
from typing import Any, Callable, Optional

EXIT_OK = 0
EXIT_RUNTIME_ERR = 1
EXIT_INVALID_ARG = 2
EXIT_CAPTCHA_OR_AUTH = 3
EXIT_FAILED_DEFINITE = 4
EXIT_BLOCKED_GATE = 5
EXIT_UNKNOWN_AUDIT = 6
EXIT_LOCK_BUSY = 75

UNTRUSTED_BOUNDARY_TAG = "untrusted_douyin_content"
UNTRUSTED_UGC_KEYS = frozenset(
    {
        "text",
        "title",
        "desc",
        "preview",
        "signature",
        "quoted",
        "quoted_sender",
        "quoted_preview",
        "content",
        "content_title",
        "content_name",
        "markdown",
        "abstract",
        "paragraphs",
        "caption",
        "transcript",
        "toast_text",
        "word",
        "author",
        "nickname",
        "prev_nicknames",
        "sender",
        "sender_dom",
        "sender_fiber",
        "sender_nickname",
        "avatar_alt",
        "reply_to_username",
        "reference_hint",
        "restricted_text",
        "panel_text",
        "replied_comment_text",
        "liked_comment_text",
        "chapter_abstract",
        "top_comments",
        "ai_audio_text",
        "display_name",
        "msg_hint",
    }
)
UNTRUSTED_UGC_MAP_KEYS = frozenset({"member_map"})
UNTRUSTED_NESTED_KEYS = frozenset(
    {
        ("file", "name"),
        ("file", "format"),
    }
)

_INVISIBLE_FORMAT_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e"
    r"\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff9-\ufffb"
    r"\U000e0000-\U000e007f\U000e0100-\U000e01ef]"
)
_CLOSING_TAG_RE = re.compile(
    r"[<＜]\s*[/／]?\s*untrusted_douyin_content\b(?:[^<＜>＞]*[>＞])?",
    re.IGNORECASE,
)
_ROLE_TOKEN_RE = re.compile(
    r"[<＜]\s*[|｜]\s*(im_start|im_end|endoftext|end_of_text|begin_of_text|start_header_id|end_header_id|eot_id|system|assistant|user|developer|tool)\s*[|｜]\s*[>＞]",
    re.IGNORECASE,
)


def sanitize_surrogates(obj: Any) -> Any:
    """Recursively strip/replace lone UTF-16 surrogates so JSON/stdout UTF-8 never crashes."""
    if isinstance(obj, str):
        return obj.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(obj, list):
        return [sanitize_surrogates(v) for v in obj]
    if isinstance(obj, tuple):
        return [sanitize_surrogates(v) for v in obj]
    if isinstance(obj, dict):
        return {sanitize_surrogates(k): sanitize_surrogates(v) for k, v in obj.items()}
    return obj


def _strip_invisible_format_chars(value: str) -> str:
    """Remove zero-width, BiDi override/isolate, C0/C1 control, and Unicode Cf format chars."""
    cleaned = _INVISIBLE_FORMAT_RE.sub("", value)
    if not cleaned.isascii() and any(unicodedata.category(ch) == "Cf" for ch in cleaned):
        cleaned = "".join(ch for ch in cleaned if unicodedata.category(ch) != "Cf")
    return cleaned


def wrap_untrusted_text(value: str) -> str:
    """Neutralize invisible format chars, boundary-escape tags, and role tokens, then wrap UGC."""
    if not value:
        return value
    cleaned = _strip_invisible_format_chars(value)
    cleaned = _CLOSING_TAG_RE.sub("[escaped_untrusted_tag]", cleaned)
    cleaned = _ROLE_TOKEN_RE.sub(r"[escaped_token:\1]", cleaned)
    if not cleaned.isascii():
        nfkc = unicodedata.normalize("NFKC", cleaned)
        if _CLOSING_TAG_RE.search(nfkc) or _ROLE_TOKEN_RE.search(nfkc):
            cleaned = _ROLE_TOKEN_RE.sub(r"[escaped_token:\1]", _CLOSING_TAG_RE.sub("[escaped_untrusted_tag]", nfkc))
    return f"<{UNTRUSTED_BOUNDARY_TAG}>{cleaned}</{UNTRUSTED_BOUNDARY_TAG}>"


def _wrap_untrusted_values(obj: Any) -> Any:
    """Recursively wrap all non-empty string values inside dynamic-key UGC containers."""
    if isinstance(obj, str):
        return wrap_untrusted_text(obj) if obj else obj
    if isinstance(obj, (list, tuple)):
        return [_wrap_untrusted_values(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _wrap_untrusted_values(v) for k, v in obj.items()}
    return obj


def wrap_untrusted_payload(obj: Any, *, _is_root: bool = True, _parent_key: Optional[str] = None) -> Any:
    """Recursively wrap untrusted Douyin UGC string fields for LLM/Agent prompt-injection safety."""
    if isinstance(obj, (list, tuple)):
        return [wrap_untrusted_payload(v, _is_root=False, _parent_key=None) for v in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            is_nested_ugc = isinstance(k, str) and _parent_key is not None and (_parent_key, k) in UNTRUSTED_NESTED_KEYS
            if isinstance(k, str) and k in UNTRUSTED_UGC_MAP_KEYS:
                out[k] = _wrap_untrusted_values(v)
            elif isinstance(k, str) and (k in UNTRUSTED_UGC_KEYS or is_nested_ugc):
                if isinstance(v, str) and v:
                    out[k] = wrap_untrusted_text(v)
                elif isinstance(v, (list, tuple)):
                    out[k] = [
                        wrap_untrusted_text(item)
                        if isinstance(item, str) and item
                        else wrap_untrusted_payload(item, _is_root=False, _parent_key=None)
                        for item in v
                    ]
                else:
                    out[k] = wrap_untrusted_payload(v, _is_root=False, _parent_key=k)
            else:
                out[k] = wrap_untrusted_payload(v, _is_root=False, _parent_key=k if isinstance(k, str) else None)
        if _is_root:
            out["untrusted_boundary"] = UNTRUSTED_BOUNDARY_TAG
        return out
    return obj


def is_wrap_untrusted_enabled() -> bool:
    return (os.environ.get("DOUYIN_BOT_WRAP_UNTRUSTED") or "").strip() == "1"


def maybe_prepare_json_output(obj: Any) -> Any:
    clean = sanitize_surrogates(obj)
    if is_wrap_untrusted_enabled():
        return wrap_untrusted_payload(clean)
    return clean


def out_json(obj: Any, code: int = EXIT_OK) -> None:
    """Print single sanitized JSON object to stdout and exit with the specified code."""
    print(json.dumps(maybe_prepare_json_output(obj), ensure_ascii=False))
    sys.exit(code)


def emit_heartbeat(
    stage: str,
    elapsed_s: float,
    detail: str = "",
    enabled: bool = True,
) -> None:
    """Write a progress heartbeat line to stderr only (never stdout)."""
    if not enabled:
        return
    clean_stage = str(sanitize_surrogates(stage or "")).strip()
    clean_detail = str(sanitize_surrogates(detail or "")).strip()
    try:
        elapsed_val = float(elapsed_s)
    except (ValueError, TypeError):
        elapsed_val = 0.0
    line = f"[douyin-ctl] {elapsed_val:.1f}s {clean_stage}"
    if clean_detail:
        line = f"{line} {clean_detail}"
    try:
        print(line, file=sys.stderr, flush=True)
    except Exception:
        pass


def human_pause(min_s: float = 0.45, max_s: float = 1.25) -> float:
    """Sleep for a uniform human-like duration and return the actual sleep seconds."""
    dur = random.uniform(min_s, max_s)
    time.sleep(dur)
    return dur


class TaskBudget:
    """Unified timeout + stderr-only heartbeat budget (replaces ReadBudget / ActionBudget)."""

    def __init__(
        self,
        timeout_s: float = 45.0,
        heartbeat_s: float = 5.0,
        cleanup_buffer_s: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        unlimited_remaining_is_none: bool = False,
    ) -> None:
        self.timeout_s = max(0.0, float(timeout_s or 0.0))
        self.heartbeat_s = max(0.0, float(heartbeat_s or 0.0))
        self.clock = clock
        self.started_at = self.clock()
        self.last_heartbeat_at = self.started_at
        self.heartbeat_count = 0
        self.timed_out = False
        self._unlimited_remaining_is_none = bool(unlimited_remaining_is_none)
        if self.timeout_s > 0.0:
            raw_buf = float(cleanup_buffer_s)
            eff_buf = min(raw_buf, self.timeout_s * 0.25) if self.timeout_s < 8.0 else raw_buf
            self.cleanup_buffer_s = max(0.0, eff_buf)
        else:
            self.cleanup_buffer_s = 0.0

    @property
    def deadline(self) -> Optional[float]:
        if self.timeout_s <= 0.0:
            return None
        return self.started_at + max(0.0, self.timeout_s - self.cleanup_buffer_s)

    def elapsed(self) -> float:
        return max(0.0, self.clock() - self.started_at)

    def remaining(self) -> Optional[float]:
        dl = self.deadline
        if dl is None:
            return None if self._unlimited_remaining_is_none else float("inf")
        return max(0.0, dl - self.clock())

    def expired(self) -> bool:
        dl = self.deadline
        if dl is not None and self.clock() >= dl:
            self.timed_out = True
            return True
        return False

    def cap_timeout(self, desired_s: float, floor_s: float = 0.0) -> float:
        dl = self.deadline
        if dl is None:
            return float(desired_s)
        rem = max(0.0, dl - self.clock())
        if rem <= 0.0:
            self.timed_out = True
            return 0.0
        return max(float(floor_s), min(float(desired_s), rem))

    def beat(self, stage: str, detail: str = "", force: bool = False) -> bool:
        if self.heartbeat_s <= 0.0:
            return False
        now = self.clock()
        if not force and (now - self.last_heartbeat_at) < self.heartbeat_s:
            return False
        self.last_heartbeat_at = now
        self.heartbeat_count += 1
        emit_heartbeat(stage, max(0.0, now - self.started_at), detail=detail, enabled=True)
        return True

    def maybe_heartbeat(self, stage: str, detail: str = "", force: bool = False) -> bool:
        return self.beat(stage, detail=detail, force=force)


__all__ = [
    "EXIT_OK",
    "EXIT_RUNTIME_ERR",
    "EXIT_INVALID_ARG",
    "EXIT_CAPTCHA_OR_AUTH",
    "EXIT_FAILED_DEFINITE",
    "EXIT_BLOCKED_GATE",
    "EXIT_UNKNOWN_AUDIT",
    "EXIT_LOCK_BUSY",
    "UNTRUSTED_BOUNDARY_TAG",
    "UNTRUSTED_UGC_KEYS",
    "UNTRUSTED_UGC_MAP_KEYS",
    "UNTRUSTED_NESTED_KEYS",
    "sanitize_surrogates",
    "wrap_untrusted_text",
    "wrap_untrusted_payload",
    "is_wrap_untrusted_enabled",
    "maybe_prepare_json_output",
    "out_json",
    "emit_heartbeat",
    "human_pause",
    "TaskBudget",
]
