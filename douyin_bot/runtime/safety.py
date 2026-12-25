#!/usr/bin/env python3
"""
douyin_bot.runtime.safety — Unified read-only page safety check, 3-in-1 playback stopper,
visible toast capture, and Douyin API error translator.

Key guarantees:
  - `check_safety` / `check_page_health` are strictly read-only (never implicitly mutate SQLite).
  - Detects visible `[id*=secsdk]`, captcha modals/text, and viewport-overlaying login dialogs.
  - `stop_playback` (`read_and_stop_playback`) recognizes BOTH `"video-player-auto-play-on"`
    AND `"video-player-auto-playing"` autoplay active states plus `.xg-switch-checked`
    (never trusting `aria-checked="true"`, which Douyin hardcodes even when autoplay is off).
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from . import config
from .cdp import VISIBLE_LOGIN_MODAL_JS, is_transient_nav_error
from .io_contract import sanitize_surrogates

AUTOPLAY_ACTIVE_STATES = frozenset({
    "video-player-auto-play-on",
    "video-player-auto-playing",
})

CAPTCHA_MSG_RE = re.compile(r"验证|滑块|安全|风控|登录|未登录|请先登录", re.IGNORECASE)
RATE_LIMIT_MSG_RE = re.compile(
    r"频繁|太快|手速|稍后再试|操作过快|休息一下|限流|rate\s*limit|too\s*fast|too\s*many",
    re.IGNORECASE,
)
AUTH_ERROR_CODES: FrozenSet[int] = frozenset({8, 9, 2002, 2003, 2145, 2146, 3001, 3002, 10008, 10009})
RATE_LIMIT_ERROR_CODES: FrozenSet[int] = frozenset(
    {2032, 2154, 2155, 2166, 3002057, 3002060, 3009007, 3009008}
)
RESTRICTED_COMMENT_CODES: FrozenSet[int] = frozenset({2149, 3002039, 3002122, 3002123, 3002124})

_EXPLICIT_CAPTCHA_RE = re.compile(
    r"滑块|安全验证|安全校验|人机验证|请完成.*验证|验证后继续|请验证|触发验证|"
    r"captcha|verify\s*(?:required|failed)",
    re.IGNORECASE,
)
_CAPTCHA_VERIFY_RE = re.compile(
    r"滑块|安全验证|安全校验|人机|风控|请完成.*验证|验证后继续|验证码|"
    r"需要验证|触发验证|请验证|验证失败|captcha|verify\s*(?:required|failed)",
    re.IGNORECASE,
)
_AUTH_LOGIN_RE = re.compile(
    r"扫码登录|验证码登录|未登录|请先登录|请登录|重新登录|登录过期|登录失效|登录已失效|"
    r"账号异常|session\s*expired|login\s*required|not\s*log(?:ged)?\s*in",
    re.IGNORECASE,
)
_PERMISSION_TEXT_RE = re.compile(
    r"作者已关闭评论|评论已关闭|已关闭评论|评论功能已关闭|"
    r"仅互关(?:朋友|好友)?可评论|仅好友可评论|仅作者关注的人可评论|仅互关可评论|仅朋友可评论|"
    r"作者限制评论|作者已限制评论|作者设置了评论权限|"
    r"由于作者隐私设置[，, ]*无法评论|当前作品暂不支持评论|暂不支持评论|暂不可评论|暂时无法评论|"
    r"不能评论|无法评论|不允许评论|禁止评论|无权(?:评论|操作)|permission\s*denied",
    re.IGNORECASE,
)
_BLOCKED_PRIVACY_RE = re.compile(
    r"拉黑|黑名单|隐私设置|私密账号|对方设置|已将你|无法关注|无法私信|无法互动|"
    r"拒绝接收|拒收|对方已关闭私信|对方未关注你|非互关|"
    r"仅互关好友|成为互关好友后|互关好友才可|"
    r"最多发送\d+条|只能发送\d+条|blocked|privacy",
    re.IGNORECASE,
)
_CONTENT_BLOCKED_RE = re.compile(
    r"敏感词|敏感内容|违规|违禁|"
    r"审核不通过|审核未通过|未通过审核|触发.*审核|审核限制|审核失败|内容审核失败|"
    r"不符合.*规范|包含不当|内容.*限制|不合规|"
    r"违反.*社区规范|违反.*友善|友善发言.*限制|"
    r"content\s*blocked|sensitive",
    re.IGNORECASE,
)
_TARGET_MISSING_RE = re.compile(
    r"不存在|已删除|已被删除|找不到了|已下架|不可见|作品已失效|not\s*found|deleted",
    re.IGNORECASE,
)

DOUYIN_ERROR_MAP: Dict[int, Dict[str, Any]] = {
    # Comment permission / restriction
    3002123: {
        "error_category": "permission_denied",
        "human_message": "作者限制评论（仅好友/部分用户可评或该作品已限制评论）",
        "retryable": False,
        "pause_for_human": False,
    },
    3002122: {
        "error_category": "permission_denied",
        "human_message": "作者已关闭或限制评论",
        "retryable": False,
        "pause_for_human": False,
    },
    3002124: {
        "error_category": "permission_denied",
        "human_message": "作者已关闭或限制评论",
        "retryable": False,
        "pause_for_human": False,
    },
    3002039: {
        "error_category": "permission_denied",
        "human_message": "作者已关闭或限制评论",
        "retryable": False,
        "pause_for_human": False,
    },
    2149: {
        "error_category": "permission_denied",
        "human_message": "作者已关闭或限制评论",
        "retryable": False,
        "pause_for_human": False,
    },
    # Content moderation / sensitive content
    3002043: {
        "error_category": "content_blocked",
        "human_message": "内容触发平台审核限制，请调整文案",
        "retryable": False,
        "pause_for_human": False,
    },
    3002044: {
        "error_category": "content_blocked",
        "human_message": "内容触发平台审核限制，请调整文案",
        "retryable": False,
        "pause_for_human": False,
    },
    3002050: {
        "error_category": "content_blocked",
        "human_message": "内容触发平台审核限制，请调整文案",
        "retryable": False,
        "pause_for_human": False,
    },
    # Blocked / privacy by target user
    2053: {
        "error_category": "blocked_by_user",
        "human_message": "由于对方隐私或拉黑设置，当前无法互动",
        "retryable": False,
        "pause_for_human": False,
    },
    2150: {
        "error_category": "blocked_by_user",
        "human_message": "由于对方隐私或拉黑设置，当前无法互动",
        "retryable": False,
        "pause_for_human": False,
    },
    2151: {
        "error_category": "blocked_by_user",
        "human_message": "由于对方隐私或拉黑设置，当前无法互动",
        "retryable": False,
        "pause_for_human": False,
    },
    # Target missing / deleted
    3002001: {
        "error_category": "target_missing",
        "human_message": "目标作品或评论不存在/已被删除",
        "retryable": False,
        "pause_for_human": False,
    },
    3002002: {
        "error_category": "target_missing",
        "human_message": "目标作品或评论不存在/已被删除",
        "retryable": False,
        "pause_for_human": False,
    },
    # Rate limited
    2032: {
        "error_category": "rate_limited",
        "human_message": "操作过于频繁触发限流，请稍后再试",
        "retryable": False,
        "pause_for_human": False,
    },
    2154: {
        "error_category": "rate_limited",
        "human_message": "操作过于频繁触发限流，请稍后再试",
        "retryable": False,
        "pause_for_human": False,
    },
    2155: {
        "error_category": "rate_limited",
        "human_message": "操作过于频繁触发限流，请稍后再试",
        "retryable": False,
        "pause_for_human": False,
    },
    2166: {
        "error_category": "rate_limited",
        "human_message": "操作过于频繁触发限流，请稍后再试",
        "retryable": False,
        "pause_for_human": False,
    },
    3002057: {
        "error_category": "rate_limited",
        "human_message": "操作过于频繁触发限流，请稍后再试",
        "retryable": False,
        "pause_for_human": False,
    },
    3002060: {
        "error_category": "rate_limited",
        "human_message": "操作过于频繁触发限流，请稍后再试",
        "retryable": False,
        "pause_for_human": False,
    },
    3009007: {
        "error_category": "rate_limited",
        "human_message": "操作过于频繁触发限流，请稍后再试",
        "retryable": False,
        "pause_for_human": False,
    },
    3009008: {
        "error_category": "rate_limited",
        "human_message": "操作过于频繁触发限流，请稍后再试",
        "retryable": False,
        "pause_for_human": False,
    },
    # Auth required
    8: {
        "error_category": "auth_required",
        "human_message": "登录态失效或需要重新登录",
        "retryable": False,
        "pause_for_human": True,
    },
    9: {
        "error_category": "auth_required",
        "human_message": "登录态失效或需要重新登录",
        "retryable": False,
        "pause_for_human": True,
    },
    2002: {
        "error_category": "auth_required",
        "human_message": "登录态失效或需要重新登录",
        "retryable": False,
        "pause_for_human": True,
    },
    2003: {
        "error_category": "auth_required",
        "human_message": "登录态失效或需要重新登录",
        "retryable": False,
        "pause_for_human": True,
    },
    2145: {
        "error_category": "auth_required",
        "human_message": "登录态失效或需要重新登录",
        "retryable": False,
        "pause_for_human": True,
    },
    2146: {
        "error_category": "auth_required",
        "human_message": "登录态失效或需要重新登录",
        "retryable": False,
        "pause_for_human": True,
    },
    3001: {
        "error_category": "auth_required",
        "human_message": "登录态失效或需要重新登录",
        "retryable": False,
        "pause_for_human": True,
    },
    3002: {
        "error_category": "auth_required",
        "human_message": "登录态失效或需要重新登录",
        "retryable": False,
        "pause_for_human": True,
    },
    10008: {
        "error_category": "auth_required",
        "human_message": "登录态失效或需要重新登录",
        "retryable": False,
        "pause_for_human": True,
    },
    10009: {
        "error_category": "auth_required",
        "human_message": "登录态失效或需要重新登录",
        "retryable": False,
        "pause_for_human": True,
    },
}

_CHECK_SAFETY_JS = (
    """(() => {
        const body = document.body ? Array.from(String(document.body.innerText || '')).slice(0, 4000).join('') : "";
        const hasCaptchaText = /请完成下列验证|向右拖动滑块|点击.*验证|安全验证|验证后继续访问/.test(body);
        const visibleCaptchaBoxes = [...document.querySelectorAll("[class*=captcha],[id*=captcha],[class*=verify],[id*=secsdk]")]
            .filter(e => {
                const r = e.getBoundingClientRect();
                const cs = getComputedStyle(e);
                return r.width > 120 && r.height > 120 && cs.visibility !== "hidden" && cs.display !== "none" && parseFloat(cs.opacity || "1") > 0;
            }).length;
        const visibleLoginModal = Boolean("""
    + VISIBLE_LOGIN_MODAL_JS
    + """);
        const loginBlocking = visibleLoginModal;
        const unavailable = /你要观看的视频不存在|该作品已被删除|作品已删除|当前视频暂无法观看|私密账号|设为私密|该内容已被删除|文章不存在/.test(body);
        const videos = [...document.querySelectorAll("video")];
        const playingVideos = videos.filter(v => !v.paused && v.readyState >= 2).length;
        return {
            url: location.href,
            title: Array.from(String(document.title || '')).slice(0, 80).join(''),
            hasCaptchaText,
            visibleCaptchaBoxes,
            visibleLoginModal,
            loginBlocking,
            unavailable,
            videoCount: videos.length,
            playingVideos,
        };
    })()"""
)

_CAPTURE_TOAST_JS = """(() => {
    const vw = window.innerWidth || 1280;
    const vh = window.innerHeight || 720;
    const sels = '.semi-toast, .semi-toast-content, [role="alert"], [class*="toast"], [class*="Toast"], [class*="ux-toast"]';
    const nodes = [...document.querySelectorAll(sels)];
    const cands = [];
    for (const el of nodes) {
        const cs = getComputedStyle(el);
        if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.05) continue;
        const r = el.getBoundingClientRect();
        if (r.width <= 10 || r.height <= 10) continue;
        if (r.bottom <= 0 || r.top >= vh || r.right <= 0 || r.left >= vw) continue;
        const txt = String(el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
        if (txt.length < 2 || txt.length > 200) continue;
        cands.push({txt, area: r.width * r.height});
    }
    cands.sort((a, b) => a.area - b.area);
    const out = [];
    for (const c of cands) {
        if (out.some(prev => prev === c.txt || prev.includes(c.txt) || c.txt.includes(prev))) {
            continue;
        }
        out.push(c.txt);
        if (out.length >= 3) break;
    }
    return out.join(' | ');
})()"""

_PLAYBACK_BEFORE_JS = """(() => {
    const playBtn = document.querySelector('xg-icon.xgplayer-play');
    const root = document.querySelector('.xgplayer');
    const media = [...document.querySelectorAll('video,audio')].map(m => ({
        tag: m.tagName,
        paused: m.paused,
        muted: m.muted,
        dur: Number.isFinite(m.duration) ? +m.duration.toFixed(2) : null,
        t: Number.isFinite(m.currentTime) ? +m.currentTime.toFixed(2) : null,
    }));
    const autoEl = document.querySelector('[data-e2e="video-player-auto-play"]');
    const autoBtn = autoEl ? autoEl.querySelector('button.xg-switch') : null;
    return {
        play_data_state: playBtn ? playBtn.getAttribute('data-state') : null,
        has_pause_cls: root ? root.classList.contains('xgplayer-pause') : null,
        media,
        autoplay_exists: Boolean(autoEl),
        autoplay_e2e_state: autoEl ? autoEl.getAttribute('data-e2e-state') : null,
        autoplay_checked_cls: autoBtn ? autoBtn.classList.contains('xg-switch-checked') : false,
    };
})()"""

_DISABLE_AUTOPLAY_JS = """(() => {
    const autoEl = document.querySelector('[data-e2e="video-player-auto-play"]');
    const btn = autoEl ? autoEl.querySelector('button.xg-switch, [role="switch"], button') : null;
    if (btn) { btn.click(); return true; }
    return false;
})()"""

_PLAYBACK_MID_JS = """(() => {
    const playBtn = document.querySelector('xg-icon.xgplayer-play');
    const root = document.querySelector('.xgplayer');
    const anyPlaying = [...document.querySelectorAll('video,audio')].some(m => !m.paused);
    return {
        play_data_state: playBtn ? playBtn.getAttribute('data-state') : null,
        has_pause_cls: root ? root.classList.contains('xgplayer-pause') : null,
        anyPlaying,
    };
})()"""

_PLAYBACK_CLICK_PAUSE_JS = """(() => {
    const playBtn = document.querySelector('xg-icon.xgplayer-play');
    if (playBtn && playBtn.getAttribute('data-state') === 'play') {
        playBtn.click();
        return true;
    }
    return false;
})()"""

_PLAYBACK_AFTER_JS = """(() => {
    const playBtn = document.querySelector('xg-icon.xgplayer-play');
    const root = document.querySelector('.xgplayer');
    const autoEl = document.querySelector('[data-e2e="video-player-auto-play"]');
    const allPaused = [...document.querySelectorAll('video,audio')].every(m => m.paused);
    return {
        play_data_state: playBtn ? playBtn.getAttribute('data-state') : null,
        has_pause_cls: root ? root.classList.contains('xgplayer-pause') : null,
        autoplay_e2e_state: autoEl ? autoEl.getAttribute('data-e2e-state') : null,
        all_media_paused: allPaused,
    };
})()"""


def _format_heuristic_message(base_msg: str, detail: str) -> str:
    d = (detail or "").strip()[:120]
    if not d or d == base_msg or d in base_msg:
        return base_msg
    return f"{base_msg}（{d}）"


def translate_douyin_error(
    status_code: Any,
    status_msg: str = "",
    toast_text: str = "",
    action: str = "",
) -> Dict[str, Any]:
    """
    Translate a Douyin API status_code + status_msg + visible toast text into a structured,
    human-readable error descriptor.
    """
    code: Optional[int] = None
    if status_code is not None and not isinstance(status_code, bool):
        try:
            code = int(str(status_code).strip())
        except (ValueError, TypeError):
            code = None

    clean_msg = str(sanitize_surrogates(status_msg or "")).strip()
    clean_toast = str(sanitize_surrogates(toast_text or "")).strip()
    clean_action = str(sanitize_surrogates(action or "")).strip()
    combined = " ".join(p for p in (clean_msg, clean_toast) if p).strip()
    detail_fallback = clean_toast or clean_msg

    if code is not None and code in DOUYIN_ERROR_MAP:
        entry = DOUYIN_ERROR_MAP[code]
        if not entry["pause_for_human"] and combined and _EXPLICIT_CAPTCHA_RE.search(combined):
            return {
                "error_code": code,
                "error_category": "captcha_required",
                "human_message": _format_heuristic_message(
                    "触发平台安全验证/风控，需要人工介入处理", detail_fallback
                ),
                "retryable": False,
                "pause_for_human": True,
                "toast_text": clean_toast,
            }
        return {
            "error_code": code,
            "error_category": str(entry["error_category"]),
            "human_message": str(entry["human_message"]),
            "retryable": bool(entry["retryable"]),
            "pause_for_human": bool(entry["pause_for_human"]),
            "toast_text": clean_toast,
        }

    if combined:
        if _EXPLICIT_CAPTCHA_RE.search(combined):
            return {
                "error_code": code,
                "error_category": "captcha_required",
                "human_message": _format_heuristic_message(
                    "触发平台安全验证/风控，需要人工介入处理", detail_fallback
                ),
                "retryable": False,
                "pause_for_human": True,
                "toast_text": clean_toast,
            }
        if _AUTH_LOGIN_RE.search(combined):
            return {
                "error_code": code,
                "error_category": "auth_required",
                "human_message": _format_heuristic_message(
                    "登录态失效或需要重新登录", detail_fallback
                ),
                "retryable": False,
                "pause_for_human": True,
                "toast_text": clean_toast,
            }
        if _CAPTCHA_VERIFY_RE.search(combined):
            return {
                "error_code": code,
                "error_category": "captcha_required",
                "human_message": _format_heuristic_message(
                    "触发平台安全验证/风控，需要人工介入处理", detail_fallback
                ),
                "retryable": False,
                "pause_for_human": True,
                "toast_text": clean_toast,
            }
        if RATE_LIMIT_MSG_RE.search(combined):
            return {
                "error_code": code,
                "error_category": "rate_limited",
                "human_message": _format_heuristic_message(
                    "操作过于频繁触发限流，请稍后再试", detail_fallback
                ),
                "retryable": False,
                "pause_for_human": False,
                "toast_text": clean_toast,
            }
        if _PERMISSION_TEXT_RE.search(combined):
            return {
                "error_code": code,
                "error_category": "permission_denied",
                "human_message": _format_heuristic_message(
                    "作者已关闭或限制评论", detail_fallback
                ),
                "retryable": False,
                "pause_for_human": False,
                "toast_text": clean_toast,
            }
        if _BLOCKED_PRIVACY_RE.search(combined):
            return {
                "error_code": code,
                "error_category": "blocked_by_user",
                "human_message": _format_heuristic_message(
                    "由于对方隐私或拉黑设置，当前无法互动", detail_fallback
                ),
                "retryable": False,
                "pause_for_human": False,
                "toast_text": clean_toast,
            }
        if _CONTENT_BLOCKED_RE.search(combined):
            return {
                "error_category": "content_blocked",
                "error_code": code,
                "human_message": _format_heuristic_message(
                    "内容触发平台审核限制，请调整文案", detail_fallback
                ),
                "retryable": False,
                "pause_for_human": False,
                "toast_text": clean_toast,
            }
        if _TARGET_MISSING_RE.search(combined):
            return {
                "error_code": code,
                "error_category": "target_missing",
                "human_message": _format_heuristic_message(
                    "目标作品或评论不存在/已被删除", detail_fallback
                ),
                "retryable": False,
                "pause_for_human": False,
                "toast_text": clean_toast,
            }
        return {
            "error_code": code,
            "error_category": "unknown",
            "human_message": detail_fallback[:160],
            "retryable": False,
            "pause_for_human": False,
            "toast_text": clean_toast,
        }

    if code == 0:
        return {
            "error_code": 0,
            "error_category": "none",
            "human_message": "",
            "retryable": False,
            "pause_for_human": False,
            "toast_text": clean_toast,
        }

    prefix = f"{clean_action}操作" if clean_action else "操作"
    fallback_msg = (
        f"{prefix}被平台拒绝（错误码 {code}）"
        if code is not None
        else f"{prefix}被平台拒绝（未知错误）"
    )
    return {
        "error_code": code,
        "error_category": "unknown",
        "human_message": fallback_msg,
        "retryable": False,
        "pause_for_human": False,
        "toast_text": clean_toast,
    }


def capture_visible_toast(cdp: Any) -> str:
    """Non-throwing JS probe reading visible Douyin toast/alert text from the active page."""
    if cdp is None:
        return ""
    try:
        raw = cdp.eval_js(_CAPTURE_TOAST_JS, timeout=3.0)
    except Exception:
        return ""
    if not isinstance(raw, str) or not raw:
        return ""
    clean = str(sanitize_surrogates(raw))
    return re.sub(r"\s+", " ", clean).strip()[:200]


def check_login_cookies(
    cdp: Any,
    retry_delay: float = 0.4,
    fail_open: Optional[bool] = True,
) -> Optional[bool]:
    """
    Check Douyin login cookies via CDP Network.getCookies.
    Retries once after retry_delay if cookies transiently come back empty/missing.
    """
    def _probe_once() -> Tuple[Optional[bool], bool]:
        try:
            cookies_res = cdp.call(
                "Network.getCookies",
                {"urls": ["https://www.douyin.com"]},
                timeout=5.0,
            )
            cookies = (cookies_res or {}).get("cookies")
            if not isinstance(cookies, list):
                return fail_open, False
            names = {str(c.get("name") or "") for c in cookies if isinstance(c, dict)}
            return any(k in names for k in config.LOGIN_COOKIE_NAMES), True
        except Exception:
            return fail_open, False

    has_login, ok = _probe_once()
    if has_login or not ok:
        return has_login
    if retry_delay > 0:
        time.sleep(retry_delay)
    has_login_retry, _ = _probe_once()
    return has_login_retry


def check_safety(
    cdp: Any,
    cookie_retry_delay: float = 0.4,
    *,
    fail_open: Optional[bool] = True,
    nav_retries: int = 1,
) -> Dict[str, Any]:
    """
    Unified, strictly read-only page safety & health probe (never writes SQLite).
    Checks login cookies, visible viewport-overlaying login dialog, captcha text/boxes
    (including `[id*=secsdk]`), unavailable notice, and playing video counts.
    """
    has_login = bool(check_login_cookies(cdp, retry_delay=cookie_retry_delay, fail_open=fail_open))

    attempts = max(1, int(nav_retries))
    info: Dict[str, Any] = {}
    for i in range(attempts):
        try:
            info = cdp.eval_js(_CHECK_SAFETY_JS) or {}
            break
        except Exception as exc:
            if i + 1 < attempts and is_transient_nav_error(exc):
                time.sleep(0.30)
                continue
            raise

    captcha = bool(info.get("hasCaptchaText") or (info.get("visibleCaptchaBoxes") or 0) > 0)
    if "visibleLoginModal" in info:
        visible_login_modal = bool(info.get("visibleLoginModal"))
    else:
        visible_login_modal = bool(info.get("loginBlocking"))
    login_expired = (not has_login) or visible_login_modal
    logged_in = not login_expired
    return {
        "logged_in": logged_in,
        "has_login_cookie": has_login,
        "captcha_detected": captcha,
        "login_expired": login_expired,
        "visible_login_modal": visible_login_modal,
        "loginModal": visible_login_modal,
        "hasCaptchaText": bool(info.get("hasCaptchaText")),
        "visibleCaptchaBoxes": int(info.get("visibleCaptchaBoxes") or 0),
        "unavailable": bool(info.get("unavailable")),
        "videoCount": int(info.get("videoCount") or 0),
        "playingVideos": int(info.get("playingVideos") or 0),
        "url": info.get("url") or "",
        "title": info.get("title") or "",
    }


def check_page_health(cdp: Any, cookie_retry_delay: float = 0.4) -> Dict[str, Any]:
    """Read-only page health check alias (strict cookie check, zero implicit DB mutation)."""
    return check_safety(cdp, cookie_retry_delay=cookie_retry_delay, fail_open=False)


def stop_playback(cdp: Any) -> Dict[str, Any]:
    """
    Unified 3-in-1 playback & autoplay stopper.
    Reads state first (never blindly toggles), recognizes BOTH `"video-player-auto-play-on"`
    AND `"video-player-auto-playing"` active autoplay states, pauses/mutes media elements,
    and falls back to clicking `xg-icon.xgplayer-play` only if still playing.
    """
    before = cdp.eval_js(_PLAYBACK_BEFORE_JS) or {}
    actions: List[str] = []

    # Fast exit on pure-text pages (e.g. /article/) with zero media/xgplayer
    if (
        not (before.get("media") or [])
        and before.get("play_data_state") is None
        and not before.get("autoplay_exists")
    ):
        return {
            "before": before,
            "actions": actions,
            "after": {
                "play_data_state": None,
                "has_pause_cls": None,
                "autoplay_e2e_state": None,
                "all_media_paused": True,
            },
        }

    # Live Pi 5 recon (#10 Deviation 6): button.xg-switch statically carries aria-checked="true"
    # even when autoplay is OFF (video-player-no-auto-play). NEVER trust aria-checked here!
    auto_state = str(before.get("autoplay_e2e_state") or "")
    auto_on = bool(
        before.get("autoplay_exists")
        and (
            auto_state in AUTOPLAY_ACTIVE_STATES
            or bool(before.get("autoplay_checked_cls"))
        )
    )
    if auto_on:
        cdp.eval_js(_DISABLE_AUTOPLAY_JS)
        actions.append("disabled_autoplay")
        time.sleep(0.25)

    need_pause = (
        before.get("play_data_state") == "play"
        or before.get("has_pause_cls") is False
        or any(not m.get("paused", True) for m in (before.get("media") or []))
    )
    if need_pause:
        pause_fn = getattr(cdp, "pause_media", None)
        if callable(pause_fn):
            pause_fn()
        else:
            cdp.eval_js(
                "(() => { document.querySelectorAll('video,audio').forEach(m => { "
                "try { m.muted = true; if (!m.paused) m.pause(); } catch(e){} }); return true; })()"
            )
        actions.append("media_dom_pause")
        time.sleep(0.30)

        mid = cdp.eval_js(_PLAYBACK_MID_JS) or {}
        if mid.get("anyPlaying") or (mid.get("play_data_state") == "play" and not mid.get("has_pause_cls")):
            cdp.eval_js(_PLAYBACK_CLICK_PAUSE_JS)
            actions.append("xgplayer_play_btn_click")
            time.sleep(0.30)

    after = cdp.eval_js(_PLAYBACK_AFTER_JS) or {}
    return {"before": before, "actions": actions, "after": after}


read_and_stop_playback = stop_playback


__all__ = [
    "VISIBLE_LOGIN_MODAL_JS",
    "AUTOPLAY_ACTIVE_STATES",
    "CAPTCHA_MSG_RE",
    "RATE_LIMIT_MSG_RE",
    "AUTH_ERROR_CODES",
    "RATE_LIMIT_ERROR_CODES",
    "RESTRICTED_COMMENT_CODES",
    "DOUYIN_ERROR_MAP",
    "translate_douyin_error",
    "capture_visible_toast",
    "check_login_cookies",
    "check_safety",
    "check_page_health",
    "stop_playback",
    "read_and_stop_playback",
]
