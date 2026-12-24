#!/usr/bin/env python3
"""
douyin_bot.runtime.diag — Adaptive <65KB failure diagnostic screenshots and
PII-gated sanitized fixture export helpers.
"""
from __future__ import annotations

import base64
import importlib.util
import ipaddress
import json
import math
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from . import config
from .io_contract import sanitize_surrogates

SYNTHETIC_AWEME_MIN = 7000000000000000001
SYNTHETIC_AWEME_MAX = 7000000000000009999

_AWEME_19_RE = re.compile(r"(?<!\d)(7\d{18})(?!\d)")
# Douyin sec_uid shape; the synthetic replacement matches this pattern too, so
# re-sanitizing already-synthetic text is idempotent.
_SEC_UID_RE = re.compile(r"MS4wLjAB[0-9A-Za-z_-]+")
SYNTHETIC_SEC_UID = "MS4wLjABAAAA_SYNTHETIC_SEC_UID"
_HOME_PATH_RE = re.compile(r"/(?:Users|home)/([A-Za-z0-9._-]{2,32})(?=[/\s\"'`):,]|$)")
_IPV4_RE = re.compile(
    r"(?<![0-9.])((?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3})(?![0-9.])"
)
_FALLBACK_ALLOWED_HOME = frozenset({
    "user", "username", "youruser", "your_user", "alice", "bob",
    "pi", "seestars", "ubuntu", "debian", "runner", "root",
})
_FALLBACK_ALLOWED_IPS = frozenset({"127.0.0.1", "0.0.0.0", "255.255.255.255"})
_FALLBACK_ALLOWED_NETS = (
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
)
_FALLBACK_SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("private_key_block", re.compile(r"BEGIN\s+(?:[A-Z0-9 ]+\s+)?PRIVATE KEY")),
    ("ssh_public_key_blob", re.compile(r"\bssh-(?:ed25519|rsa)\s+AAAA[0-9A-Za-z+/=]{20,}")),
    ("tailscale_auth_key", re.compile(r"\btskey-(?:auth|api|client)-[0-9A-Za-z_-]{10,}")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[0-9A-Za-z_]{20,}\b")),
    ("openai_like_key", re.compile(r"\bsk-[0-9A-Za-z]{24,}\b")),
)

_PII_CHECK_MOD_CACHE: Optional[Any] = None
_PII_CHECK_MOD_LOADED: bool = False


class PiiGateError(RuntimeError):
    """Raised when exported fixture content fails the mandatory in-memory PII gate."""

    def __init__(self, findings: List[str]) -> None:
        self.findings = list(findings)
        preview = "; ".join(self.findings[:5])
        super().__init__(f"PII gate blocked fixture export ({len(self.findings)} finding(s)): {preview}")


# ---------------------------------------------------------------------------
# Adaptive <65KB Failure Diagnostic Screenshot Hook
# ---------------------------------------------------------------------------

def _probe_viewport_rect(cdp: Any) -> Optional[Dict[str, float]]:
    """Best-effort, non-throwing viewport rect probe for scaled diagnostic captures."""
    def _valid_rect(x: Any, y: Any, w: Any, h: Any) -> Optional[Dict[str, float]]:
        for v in (w, h):
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
                return None
        wf, hf = float(w), float(h)
        if wf < 100.0 or hf < 100.0 or wf > 8192.0 or hf > 8192.0:
            return None
        xf = float(x) if (isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x >= 0) else 0.0
        yf = float(y) if (isinstance(y, (int, float)) and not isinstance(y, bool) and math.isfinite(y) and y >= 0) else 0.0
        return {"x": xf, "y": yf, "width": wf, "height": hf}

    call_fn = getattr(cdp, "call", None)
    if callable(call_fn):
        try:
            metrics = call_fn("Page.getLayoutMetrics", {}, timeout=3.0)
            if isinstance(metrics, dict):
                for key in ("cssLayoutViewport", "cssVisualViewport", "layoutViewport", "visualViewport"):
                    vp = metrics.get(key)
                    if isinstance(vp, dict):
                        rect = _valid_rect(
                            vp.get("pageX", 0.0),
                            vp.get("pageY", 0.0),
                            vp.get("clientWidth"),
                            vp.get("clientHeight"),
                        )
                        if rect is not None:
                            return rect
        except Exception:
            pass

    eval_fn = getattr(cdp, "eval_js", None)
    if callable(eval_fn):
        try:
            vp = eval_fn(
                "(() => ({x: window.scrollX || 0, y: window.scrollY || 0, "
                "width: window.innerWidth || 0, height: window.innerHeight || 0}))()",
                timeout=2.0,
            )
            if isinstance(vp, dict):
                rect = _valid_rect(
                    vp.get("x", 0.0),
                    vp.get("y", 0.0),
                    vp.get("width") if "width" in vp else vp.get("w"),
                    vp.get("height") if "height" in vp else vp.get("h"),
                )
                if rect is not None:
                    return rect
        except Exception:
            pass

    return None


def capture_failure_diag(
    cdp: Any,
    tag: str,
    out_dir: Optional[Union[Path, str]] = None,
    hint: Optional[Dict[str, Any]] = None,
    keep_latest: int = 3,
    max_bytes: int = 65000,
) -> Dict[str, Any]:
    """
    Non-throwing diagnostic screenshot helper for DOM-locator / occlusion / unclear-state failures.
    Captures a compact JPEG starting at quality=45 to <TMP_DIR>/diag_<tag>_<ts>.jpg,
    adaptively downgrading quality (45 -> 30 -> 20, plus viewport-scaled clip if dims known, or 15)
    when output exceeds max_bytes (default 65KB), prunes older diag_*.jpg beyond keep_latest,
    and returns {"diag_screenshot", "diag_bytes", "diag_hint"}.
    """
    if cdp is None:
        return {}
    try:
        safe_tag = re.sub(r"[^A-Za-z0-9_-]+", "_", str(tag or "fail")).strip("_")[:48] or "fail"
        base_dir = Path(out_dir) if out_dir is not None else config.TMP_DIR
        now = time.time()
        ts = time.strftime("%Y%m%d_%H%M%S", time.localtime(now)) + f"_{int((now % 1.0) * 1000):03d}"
        out_path = base_dir / f"diag_{safe_tag}_{ts}.jpg"

        try:
            byte_limit = int(max_bytes) if max_bytes is not None else 0
        except (ValueError, TypeError):
            byte_limit = 65000

        capture_fn = getattr(cdp, "capture_jpeg", None)
        if not callable(capture_fn):
            capture_fn = None
        call_fn = getattr(cdp, "call", None)
        if not callable(call_fn):
            call_fn = None

        if capture_fn is None and call_fn is None:
            return {}

        def _try_capture_jpeg(
            quality: int,
            clip: Optional[Dict[str, float]] = None,
        ) -> Tuple[str, int, bool]:
            if capture_fn is None:
                return "", 0, False
            try:
                if clip is not None:
                    res = capture_fn(out_path, quality=quality, clip=clip)
                else:
                    res = capture_fn(out_path, quality=quality)
            except TypeError:
                if clip is not None:
                    return "", 0, True
                return "", 0, False
            except Exception:
                return "", 0, False
            if isinstance(res, dict):
                cand_path = res.get("path") or res.get("screenshot_path")
                cand_bytes = res.get("bytes")
                if (
                    isinstance(cand_path, str)
                    and cand_path
                    and isinstance(cand_bytes, int)
                    and not isinstance(cand_bytes, bool)
                    and cand_bytes > 0
                ):
                    return cand_path, cand_bytes, False
            return "", 0, False

        def _try_call_screenshot(
            quality: int,
            clip: Optional[Dict[str, float]] = None,
        ) -> bytes:
            if call_fn is None:
                return b""
            params: Dict[str, Any] = {"format": "jpeg", "quality": max(15, min(95, int(quality)))}
            if clip is not None:
                params["clip"] = {
                    "x": float(clip["x"]),
                    "y": float(clip["y"]),
                    "width": float(clip["width"]),
                    "height": float(clip["height"]),
                    "scale": float(clip.get("scale", 1.0)),
                }
            try:
                res = call_fn("Page.captureScreenshot", params, timeout=8.0)
            except TypeError:
                try:
                    res = call_fn("Page.captureScreenshot", params)
                except Exception:
                    return b""
            except Exception:
                return b""
            if isinstance(res, dict) and isinstance(res.get("data"), str) and res["data"]:
                try:
                    return base64.b64decode(res["data"])
                except Exception:
                    return b""
            return b""

        def _write_atomic(data: bytes) -> Tuple[str, int]:
            base_dir.mkdir(parents=True, exist_ok=True)
            tmp = out_path.with_suffix(out_path.suffix + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(out_path)
            return str(out_path), len(data)

        shot_path = ""
        shot_bytes = 0
        best_call_data = b""
        backend = ""

        # Attempt 1: quality=45
        p1, b1, _ = _try_capture_jpeg(45)
        if p1 and b1 > 0:
            shot_path, shot_bytes = p1, b1
            backend = "capture_jpeg"
        else:
            d1 = _try_call_screenshot(45)
            if d1:
                best_call_data = d1
                shot_bytes = len(d1)
                backend = "call"
            else:
                return {}

        # Adaptive downgrade when initial JPEG exceeds max_bytes
        if byte_limit > 0 and shot_bytes > byte_limit:
            for q in (30, 20):
                if backend == "capture_jpeg":
                    p, b, _ = _try_capture_jpeg(q)
                    if p and b > 0:
                        shot_path, shot_bytes = p, b
                else:
                    d = _try_call_screenshot(q)
                    if d and len(d) < len(best_call_data):
                        best_call_data = d
                        shot_bytes = len(d)
                if shot_bytes <= byte_limit:
                    break

        if byte_limit > 0 and shot_bytes > byte_limit:
            vp = _probe_viewport_rect(cdp)
            if vp is not None:
                scaled_steps: List[Tuple[int, Dict[str, float]]] = [
                    (20, {**vp, "scale": 0.75}),
                    (15, {**vp, "scale": 0.5}),
                ]
                clip_unsupported = False
                for q, clip in scaled_steps:
                    if backend == "capture_jpeg" and not clip_unsupported:
                        p, b, no_clip = _try_capture_jpeg(q, clip=clip)
                        if no_clip:
                            clip_unsupported = True
                            d = _try_call_screenshot(q, clip=clip)
                            if d and len(d) < shot_bytes:
                                shot_path, shot_bytes = _write_atomic(d)
                        elif p and b > 0:
                            shot_path, shot_bytes = p, b
                    elif backend == "capture_jpeg" and clip_unsupported:
                        d = _try_call_screenshot(q, clip=clip)
                        if d and len(d) < shot_bytes:
                            shot_path, shot_bytes = _write_atomic(d)
                    else:
                        d = _try_call_screenshot(q, clip=clip)
                        if d and len(d) < len(best_call_data):
                            best_call_data = d
                            shot_bytes = len(d)
                    if shot_bytes <= byte_limit:
                        break
                if clip_unsupported and shot_bytes > byte_limit:
                    p, b, _ = _try_capture_jpeg(15)
                    if p and b > 0:
                        shot_path, shot_bytes = p, b
            else:
                if backend == "capture_jpeg":
                    p, b, _ = _try_capture_jpeg(15)
                    if p and b > 0:
                        shot_path, shot_bytes = p, b
                else:
                    d = _try_call_screenshot(15)
                    if d and len(d) < len(best_call_data):
                        best_call_data = d
                        shot_bytes = len(d)

        if backend == "call":
            if not best_call_data:
                return {}
            shot_path, shot_bytes = _write_atomic(best_call_data)

        if not shot_path or shot_bytes <= 0:
            return {}

        if keep_latest is not None and int(keep_latest) >= 0 and base_dir.exists():
            keep_n = int(keep_latest)
            try:
                diag_files = sorted(
                    base_dir.glob("diag_*.jpg"),
                    key=lambda p: (p.stat().st_mtime, p.name),
                    reverse=True,
                )
                for old_file in diag_files[keep_n:]:
                    try:
                        old_file.unlink()
                    except Exception:
                        pass
            except Exception:
                pass

        diag_hint: Dict[str, Any]
        if isinstance(hint, dict):
            diag_hint = dict(hint)
        elif hint is not None:
            diag_hint = {"detail": str(hint)}
        else:
            diag_hint = {}

        return {
            "diag_screenshot": shot_path,
            "diag_bytes": shot_bytes,
            "diag_hint": sanitize_surrogates(diag_hint),
        }
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Sanitized Fixture Export & In-Memory PII Gate (scripts/pii-check.py rules)
# ---------------------------------------------------------------------------

def _load_pii_check_module() -> Optional[Any]:
    global _PII_CHECK_MOD_CACHE, _PII_CHECK_MOD_LOADED
    if _PII_CHECK_MOD_LOADED:
        return _PII_CHECK_MOD_CACHE
    _PII_CHECK_MOD_LOADED = True
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "pii-check.py"
    if not script_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("_douyin_bot_pii_check", str(script_path))
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _PII_CHECK_MOD_CACHE = mod
    except Exception:
        _PII_CHECK_MOD_CACHE = None
    return _PII_CHECK_MOD_CACHE


def _is_sensitive_ip_fallback(ip_str: str) -> bool:
    if ip_str in _FALLBACK_ALLOWED_IPS:
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if any(addr in net for net in _FALLBACK_ALLOWED_NETS):
        return False
    if addr in ipaddress.ip_network("100.64.0.0/10"):
        return True
    return bool(addr.is_private or addr.is_global)


def scan_text_for_pii(
    text: str,
    *,
    label: str = "<memory>",
    include_local_blocklist: bool = True,
) -> List[str]:
    """
    Scan in-memory text using `scripts/pii-check.py` rules (or identical built-in fallback).
    Returns a list of finding descriptions; empty list means PASS (0 issues).
    """
    pii_mod = _load_pii_check_module()
    if pii_mod is not None:
        secret_patterns = pii_mod.SECRET_PATTERNS
        ipv4_re = pii_mod.IPV4_RE
        is_sensitive_ipv4 = pii_mod.is_sensitive_ipv4
        home_path_re = pii_mod.HOME_PATH_RE
        allowed_home = pii_mod.ALLOWED_HOME_PLACEHOLDERS
        aweme_id_re = pii_mod.AWEME_ID_RE
        syn_min = pii_mod.SYNTHETIC_AWEME_MIN
        syn_max = pii_mod.SYNTHETIC_AWEME_MAX
        local_rules = pii_mod.load_local_blocklist()[0] if include_local_blocklist else []
    else:
        secret_patterns = _FALLBACK_SECRET_PATTERNS
        ipv4_re = _IPV4_RE
        is_sensitive_ipv4 = _is_sensitive_ip_fallback
        home_path_re = _HOME_PATH_RE
        allowed_home = _FALLBACK_ALLOWED_HOME
        aweme_id_re = _AWEME_19_RE
        syn_min = 7000000000000000000
        syn_max = SYNTHETIC_AWEME_MAX
        local_rules = []

    findings: List[str] = []
    for lineno, line in enumerate(str(text).splitlines(), 1):
        for name, pat in secret_patterns:
            if pat.search(line):
                findings.append(f"{label}:{lineno}: [{name}] matched secret/key pattern")

        for m in ipv4_re.finditer(line):
            ip_str = m.group(1)
            prefix = line[max(0, m.start() - 16) : m.start()]
            if re.search(r"(?:Chrome|Chromium|Edg|Version|AppleWebKit|Safari|v)\/?$", prefix, re.IGNORECASE):
                continue
            after = line[m.end() : m.end() + 4]
            if after.startswith("/") and ip_str.endswith(".0"):
                continue
            if is_sensitive_ipv4(ip_str):
                findings.append(f"{label}:{lineno}: [ipv4] unexpected IP literal '{ip_str}'")

        for m in home_path_re.finditer(line):
            user = m.group(1)
            if user.lower() not in allowed_home and not user.startswith("<"):
                findings.append(f"{label}:{lineno}: [home_path] personal path user '{user}'")

        for m in aweme_id_re.finditer(line):
            val = int(m.group(1))
            if not (syn_min <= val <= syn_max):
                findings.append(f"{label}:{lineno}: [aweme_id] non-synthetic 19-digit ID '{m.group(1)}'")

        for name, pat in local_rules:
            if pat.search(line):
                findings.append(f"{label}:{lineno}: [{name}] matched local blocklist entry")

    return findings


def _allocate_synthetic_id(raw_id: str, id_map: Dict[str, str]) -> str:
    val = int(raw_id)
    if SYNTHETIC_AWEME_MIN <= val <= SYNTHETIC_AWEME_MAX:
        return raw_id
    existing = id_map.get(raw_id)
    if existing:
        return existing
    used = {int(v) for v in id_map.values() if v.isdigit()}
    nxt = SYNTHETIC_AWEME_MIN
    while nxt in used and nxt <= SYNTHETIC_AWEME_MAX:
        nxt += 1
    if nxt > SYNTHETIC_AWEME_MAX:
        raise ValueError("Exhausted synthetic 19-digit ID pool (7000000000000000001..7000000000000009999)")
    mapped = str(nxt)
    id_map[raw_id] = mapped
    return mapped


def sanitize_fixture_text(
    text: str,
    *,
    id_map: Optional[Dict[str, str]] = None,
    extra_redactions: Optional[Sequence[str]] = None,
    include_local_blocklist: bool = True,
) -> Tuple[str, Dict[str, str]]:
    """
    Sanitize HTML/JSON fixture text:
      - Maps all real 19-digit IDs (7xxxxxxxxxxxxxxxxxx) deterministically into
        7000000000000000001..7000000000000009999.
      - Replaces every sec_uid-shaped token (MS4wLjAB...) with the synthetic
        MS4wLjABAAAA_SYNTHETIC_SEC_UID, wherever it appears in the text.
      - Redacts secrets, sensitive IPv4 literals, personal /Users/<name> or /home/<name> paths,
        local blocklist entries, and optional explicit redaction strings.
    """
    mapping: Dict[str, str] = dict(id_map) if id_map is not None else {}
    out = str(sanitize_surrogates(text or ""))

    # 1. Redact explicit caller-provided literals first (longest first)
    if extra_redactions:
        for idx, literal in enumerate(sorted({s for s in extra_redactions if s}, key=len, reverse=True), 1):
            out = re.sub(re.escape(literal), f"<REDACTED_TERM_{idx}>", out, flags=re.IGNORECASE)

    # 2. Redact local blocklist rules if available
    if include_local_blocklist:
        pii_mod = _load_pii_check_module()
        if pii_mod is not None:
            local_rules, _ = pii_mod.load_local_blocklist()
            for _, pat in local_rules:
                out = pat.sub("<REDACTED_PII>", out)

    # 3. Redact secret/key patterns
    for _, pat in _FALLBACK_SECRET_PATTERNS:
        out = pat.sub("<REDACTED_SECRET>", out)

    # 4. Redact personal home paths
    def _replace_home(m: re.Match) -> str:
        user = m.group(1)
        if user.lower() in _FALLBACK_ALLOWED_HOME or user.startswith("<"):
            return m.group(0)
        return "/home/user"

    out = _HOME_PATH_RE.sub(_replace_home, out)

    # 5. Redact sensitive IPv4 literals (keep 127.0.0.1 / RFC5737 / UA version strings)
    def _replace_ip(m: re.Match) -> str:
        ip_str = m.group(1)
        prefix = out[max(0, m.start() - 16) : m.start()]
        if re.search(r"(?:Chrome|Chromium|Edg|Version|AppleWebKit|Safari|v)\/?$", prefix, re.IGNORECASE):
            return ip_str
        after = out[m.end() : m.end() + 4]
        if after.startswith("/") and ip_str.endswith(".0"):
            return ip_str
        if _is_sensitive_ip_fallback(ip_str):
            return "198.51.100.1"
        return ip_str

    out = _IPV4_RE.sub(_replace_ip, out)

    # 6. Map real 19-digit IDs into 7000000000000000001..7000000000000009999
    out = _AWEME_19_RE.sub(lambda m: _allocate_synthetic_id(m.group(1), mapping), out)

    # 7. Replace sec_uid-shaped tokens with the synthetic sec_uid (idempotent:
    # the synthetic value itself matches the pattern and maps to itself).
    out = _SEC_UID_RE.sub(SYNTHETIC_SEC_UID, out)

    if id_map is not None:
        id_map.update(mapping)
    return out, mapping


def sanitize_fixture_obj(
    obj: Any,
    *,
    id_map: Optional[Dict[str, str]] = None,
    extra_redactions: Optional[Sequence[str]] = None,
    include_local_blocklist: bool = True,
) -> Tuple[Any, Dict[str, str]]:
    """Recursively sanitize nested JSON-serializable structures for fixture export."""
    mapping: Dict[str, str] = id_map if id_map is not None else {}

    def _walk(val: Any) -> Any:
        if isinstance(val, str):
            clean, _ = sanitize_fixture_text(
                val,
                id_map=mapping,
                extra_redactions=extra_redactions,
                include_local_blocklist=include_local_blocklist,
            )
            return clean
        if isinstance(val, int) and not isinstance(val, bool):
            s = str(val)
            if len(s) == 19 and s.startswith("7"):
                return int(_allocate_synthetic_id(s, mapping))
            return val
        if isinstance(val, list):
            return [_walk(v) for v in val]
        if isinstance(val, tuple):
            return [_walk(v) for v in val]
        if isinstance(val, dict):
            return {
                (
                    sanitize_fixture_text(
                        k,
                        id_map=mapping,
                        extra_redactions=extra_redactions,
                        include_local_blocklist=include_local_blocklist,
                    )[0]
                    if isinstance(k, str)
                    else k
                ): _walk(v)
                for k, v in val.items()
            }
        return val

    return _walk(obj), dict(mapping)


def export_sanitized_fixture(
    content: Union[str, Dict[str, Any], List[Any]],
    out_path: Union[Path, str],
    *,
    id_map: Optional[Dict[str, str]] = None,
    extra_redactions: Optional[Sequence[str]] = None,
    include_local_blocklist: bool = True,
    pretty_json: bool = True,
    skip_sanitize: bool = False,
) -> Dict[str, Any]:
    """
    Sanitize fixture content in memory, enforce zero findings from `scripts/pii-check.py` rules,
    and atomically write to `out_path` ONLY when the in-memory PII scan returns 0 findings.
    Raises `PiiGateError` without touching disk if any PII/real ID/secret remains.
    """
    target = Path(out_path)
    mapping: Dict[str, str] = id_map if id_map is not None else {}

    if isinstance(content, str):
        serialized = (
            content
            if skip_sanitize
            else sanitize_fixture_text(
                content,
                id_map=mapping,
                extra_redactions=extra_redactions,
                include_local_blocklist=include_local_blocklist,
            )[0]
        )
    else:
        cleaned_obj = (
            content
            if skip_sanitize
            else sanitize_fixture_obj(
                content,
                id_map=mapping,
                extra_redactions=extra_redactions,
                include_local_blocklist=include_local_blocklist,
            )[0]
        )
        serialized = (
            json.dumps(cleaned_obj, ensure_ascii=False, indent=2) + "\n"
            if pretty_json
            else json.dumps(cleaned_obj, ensure_ascii=False)
        )

    findings = scan_text_for_pii(
        serialized,
        label=target.name,
        include_local_blocklist=include_local_blocklist,
    )
    if findings:
        raise PiiGateError(findings)

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(serialized, encoding="utf-8")
    tmp.replace(target)
    return {
        "ok": True,
        "path": str(target),
        "bytes": len(serialized.encode("utf-8")),
        "mapped_ids": len(mapping),
        "pii_findings": 0,
    }


__all__ = [
    "SYNTHETIC_AWEME_MIN",
    "SYNTHETIC_AWEME_MAX",
    "SYNTHETIC_SEC_UID",
    "PiiGateError",
    "_probe_viewport_rect",
    "capture_failure_diag",
    "scan_text_for_pii",
    "sanitize_fixture_text",
    "sanitize_fixture_obj",
    "export_sanitized_fixture",
]
