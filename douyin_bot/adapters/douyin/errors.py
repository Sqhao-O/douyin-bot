#!/usr/bin/env python3
"""
douyin_bot.adapters.douyin.errors — Douyin error code catalog and Toast/rejection classifiers.

Re-exports the canonical error map, narrowed error regexes, and `translate_douyin_error`
directly from `douyin_bot.runtime.safety` (single source of truth; zero regex drift),
and provides domain-aware `classify_toast(toast_text, domain)` for chat/share/comment/generic.
"""
from __future__ import annotations

import re
from typing import Any, Dict

from douyin_bot.runtime.io_contract import sanitize_surrogates
from douyin_bot.runtime.safety import (
    AUTH_ERROR_CODES,
    CAPTCHA_MSG_RE,
    DOUYIN_ERROR_MAP,
    RATE_LIMIT_ERROR_CODES,
    RATE_LIMIT_MSG_RE,
    RESTRICTED_COMMENT_CODES,
    _AUTH_LOGIN_RE as AUTH_LOGIN_RE,
    _BLOCKED_PRIVACY_RE as BLOCKED_PRIVACY_RE,
    _CAPTCHA_VERIFY_RE as CAPTCHA_VERIFY_RE,
    _CONTENT_BLOCKED_RE as CONTENT_BLOCKED_RE,
    _EXPLICIT_CAPTCHA_RE as EXPLICIT_CAPTCHA_RE,
    _PERMISSION_TEXT_RE as COMMENT_RESTRICTED_DOM_RE,
    _TARGET_MISSING_RE as TARGET_MISSING_RE,
    _format_heuristic_message,
    translate_douyin_error,
)

POSITIVE_SHARE_TOAST_RE = re.compile(r"已分享|分享成功|发送成功|已发送")
NEGATIVE_SHARE_TOAST_RE = re.compile(
    r"分享失败|发送失败|无法分享|不能分享|暂不支持分享|操作频繁|频繁|太快|手速|稍后再试|"
    r"限流|隐私设置|拉黑|黑名单|对方设置|安全验证|滑块|请先登录|未登录|登录失效|不存在|已删除"
)
CHAT_REJECT_TOAST_RE = re.compile(
    r"发送失败|无法发送|消息发送失败|对方未关注你|对方回复前|非互关|"
    r"仅互关好友|成为互关好友后|互关好友才可|"
    r"最多发送\d+条|只能发送\d+条|对方已关闭私信|拒绝接收|拒收|拉黑|黑名单|已将你|"
    r"隐私设置|操作过于频繁|操作频繁|发送太快|限流|稍后再试|包含敏感|违反社区",
    re.IGNORECASE,
)


def classify_toast(toast_text: str, domain: str = "generic") -> Dict[str, Any]:
    """
    Classify a visible Douyin toast message for chat/share/comment/generic verification.
    Returns polarity ('positive'|'negative'|'neutral'), category, pause_for_human, is_definite_failure.
    """
    clean = str(sanitize_surrogates(toast_text or "")).strip()
    if not clean:
        return {
            "toast_text": "",
            "polarity": "neutral",
            "category": "none",
            "pause_for_human": False,
            "is_rate_limited": False,
            "is_definite_failure": False,
        }

    translated = translate_douyin_error(None, toast_text=clean, action=domain)
    cat = translated["error_category"]
    pause = bool(translated["pause_for_human"])
    is_rate_limited = cat == "rate_limited"

    if cat in (
        "captcha_required",
        "auth_required",
        "rate_limited",
        "permission_denied",
        "blocked_by_user",
        "content_blocked",
        "target_missing",
    ):
        return {
            "toast_text": clean,
            "polarity": "negative",
            "category": cat,
            "pause_for_human": pause,
            "is_rate_limited": is_rate_limited,
            "is_definite_failure": True,
            "human_message": translated["human_message"],
        }

    if domain == "chat" and CHAT_REJECT_TOAST_RE.search(clean):
        return {
            "toast_text": clean,
            "polarity": "negative",
            "category": "chat_rejected",
            "pause_for_human": False,
            "is_rate_limited": bool(RATE_LIMIT_MSG_RE.search(clean)),
            "is_definite_failure": True,
            "human_message": _format_heuristic_message("私信发送被平台拒绝", clean),
        }

    if domain == "share":
        if NEGATIVE_SHARE_TOAST_RE.search(clean):
            return {
                "toast_text": clean,
                "polarity": "negative",
                "category": "share_rejected",
                "pause_for_human": False,
                "is_rate_limited": bool(RATE_LIMIT_MSG_RE.search(clean)),
                "is_definite_failure": True,
                "human_message": _format_heuristic_message("分享被平台拒绝", clean),
            }
        if POSITIVE_SHARE_TOAST_RE.search(clean):
            return {
                "toast_text": clean,
                "polarity": "positive",
                "category": "share_success",
                "pause_for_human": False,
                "is_rate_limited": False,
                "is_definite_failure": False,
                "human_message": clean,
            }

    if POSITIVE_SHARE_TOAST_RE.search(clean):
        return {
            "toast_text": clean,
            "polarity": "positive",
            "category": "action_success",
            "pause_for_human": False,
            "is_rate_limited": False,
            "is_definite_failure": False,
            "human_message": clean,
        }

    return {
        "toast_text": clean,
        "polarity": "neutral",
        "category": "unknown",
        "pause_for_human": False,
        "is_rate_limited": False,
        "is_definite_failure": False,
        "human_message": clean,
    }


__all__ = [
    "AUTH_ERROR_CODES",
    "RATE_LIMIT_ERROR_CODES",
    "RESTRICTED_COMMENT_CODES",
    "CAPTCHA_MSG_RE",
    "RATE_LIMIT_MSG_RE",
    "EXPLICIT_CAPTCHA_RE",
    "CAPTCHA_VERIFY_RE",
    "AUTH_LOGIN_RE",
    "COMMENT_RESTRICTED_DOM_RE",
    "BLOCKED_PRIVACY_RE",
    "CONTENT_BLOCKED_RE",
    "TARGET_MISSING_RE",
    "POSITIVE_SHARE_TOAST_RE",
    "NEGATIVE_SHARE_TOAST_RE",
    "CHAT_REJECT_TOAST_RE",
    "DOUYIN_ERROR_MAP",
    "translate_douyin_error",
    "classify_toast",
]
