#!/usr/bin/env python3
"""
douyin_bot.features.chat.im_upload — Host-side generic Douyin IM media uploader.

Pipeline (live-verified against Douyin Web pcim & MIT douim):
  1. GET `https://www.douyin.com/aweme/v1/web/im/upload/config/v2/?aid=6383` (session Cookie)
     -> short-lived STS credentials per space (`zhenzhen` | `aweme_im_files` | `maya_review`).
  2. AWS4-HMAC-SHA256 signed GET `ApplyUploadInner` (`vod.bytedanceapi.com`, `Version=2020-11-19`)
     -> `UploadHost`, `SessionKey`, `StoreUri`, `Auth`, optional server encryption params.
  3. Direct host-side binary POST `https://<UploadHost>/upload/v1/<StoreUri>` with
     `Authorization: <Auth>` and 8-char lowercase zero-padded `Content-CRC32`
     (ZERO browser `Runtime.evaluate` Base64 serialization -> OOM-safe on Raspberry Pi).
  4. AWS4-HMAC-SHA256 signed POST `CommitUploadInner` -> returns `Uri`, optional `Encryption.{Uri, SecretKey, SourceMd5, Extra}`.

Security & Memory Invariants:
  - STS credentials are cached STRICTLY in-memory keyed by `(account_key, space_name)`,
    refreshed early when remaining TTL < 300s, invalidated on 401/403 with at most 1 retry,
    and NEVER written to SQLite, ledger, disk, or logs.
  - Hard file size cap defaults to 20 MB (`DEFAULT_MAX_UPLOAD_BYTES`) for single-shot direct upload.
  - Pure Python 3.11+ standard library only (`urllib.request`, `hmac`, `hashlib`, `zlib`).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

UPLOAD_CONFIG_URL = "https://www.douyin.com/aweme/v1/web/im/upload/config/v2/?aid=6383"
VOD_HOST = "https://vod.bytedanceapi.com"
VOD_FALLBACK_HOST = "https://open.bytedanceapi.com"
VOD_API_VERSION = "2020-11-19"
VOD_REGION = "cn-north-1"
VOD_SERVICE = "vod"

DEFAULT_MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MB hard cap for single-shot direct upload
STS_REFRESH_MARGIN_SEC = 300  # Refresh early when < 5 minutes remain

SPACE_TO_CONFIG_KEY: Dict[str, Tuple[str, ...]] = {
    "aweme_im_files": ("public_file_config",),
    "zhenzhen": ("public_image_config", "public_image_config_v2"),
    "maya_review": ("inner_image_config",),
}
VALID_UPLOAD_SPACES = frozenset(SPACE_TO_CONFIG_KEY.keys())

_DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_SECRET_SUBSTR_RE = re.compile(
    r"(?:(?:AKTP|AKLT)[A-Za-z0-9_-]{8,}"
    r"|x-amz-security-token[^\s,;]*"
    r"|Authorization:\s*[^\r\n]+"
    r"|Cookie:\s*[^\r\n]+"
    r"|Credential=[^\s,;\"']+"
    r"|Signature=[0-9a-fA-F]{16,}"
    r"|(?:session_token|secret_access_key|EncryptionKey|skey)[\"']?\s*[:=]\s*[\"']?[^\"',\s}]+)",
    re.IGNORECASE,
)


class UploadError(RuntimeError):
    """Structured error raised by MediaUploader with STS secrets scrubbed."""

    def __init__(self, code: str, message: str = "", *, http_status: int = 0) -> None:
        self.code = str(code or "upload_failed")
        self.http_status = int(http_status or 0)
        safe_msg = sanitize_upload_error(message or code)
        super().__init__(safe_msg)


def sanitize_upload_error(text: str) -> str:
    """Scrub any accidental STS token / Authorization header / query secret before returning or logging."""
    s = str(text or "")
    s = _SECRET_SUBSTR_RE.sub("<redacted_sts>", s)
    s = re.sub(r"(https?://[^\s?]+)\?[^\s\"']+", r"\1?<redacted>", s)
    return s[:300]


def compute_crc32_hex(data: bytes) -> str:
    """Compute strictly 8-character lowercase zero-padded hexadecimal CRC32."""
    return f"{zlib.crc32(data) & 0xFFFFFFFF:08x}"


def compute_md5_hex(data: bytes) -> str:
    """Compute 32-character lowercase hexadecimal MD5 digest."""
    return hashlib.md5(data).hexdigest().lower()


def compute_file_md5_hex(file_path: Union[str, Path]) -> str:
    """Stream-compute 32-character lowercase hexadecimal MD5 without loading whole file into RAM."""
    with Path(file_path).open("rb") as fh:
        return hashlib.file_digest(fh, "md5").hexdigest().lower()


def derive_upload_account_key(conv_ctx: Optional[Dict[str, Any]], cookie_header: str) -> str:
    """Derive per-account STS cache partition key without sharing a global 'default' bucket."""
    uid = str((conv_ctx or {}).get("user_id") or "").strip()
    if uid:
        return f"uid:{uid}"
    ck = str(cookie_header or "").strip()
    if ck:
        return f"ck:{hashlib.sha256(ck.encode('utf-8')).hexdigest()[:16]}"
    return "default"


def validate_upload_file_path(
    file_path: Union[str, Path],
    *,
    max_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
) -> Dict[str, Any]:
    """Validate local file existence, readability, non-empty size, and hard byte ceiling."""
    raw = str(file_path or "").strip()
    if not raw:
        return {"ok": False, "error": "empty_file_path"}
    try:
        p = Path(raw).expanduser().resolve()
    except Exception as exc:
        return {"ok": False, "error": f"invalid_file_path:{exc}"}
    if not p.exists():
        return {"ok": False, "error": f"file_not_found:{raw}"}
    if not p.is_file():
        return {"ok": False, "error": f"not_a_regular_file:{raw}"}
    if not os.access(str(p), os.R_OK):
        return {"ok": False, "error": f"file_not_readable:{raw}"}
    try:
        size = p.stat().st_size
    except OSError as exc:
        return {"ok": False, "error": f"file_stat_failed:{exc}"}
    if size <= 0:
        return {"ok": False, "error": "file_empty", "size_bytes": 0}
    cap = max(1, int(max_bytes))
    if size > cap:
        return {
            "ok": False,
            "error": f"file_too_large:{size}>{cap}",
            "size_bytes": size,
            "max_bytes": cap,
        }
    return {
        "ok": True,
        "path": str(p),
        "name": p.name,
        "ext": p.suffix.lstrip(".").lower(),
        "size_bytes": size,
    }


@dataclass(frozen=True)
class STSCredentials:
    """Ephemeral in-memory STS token (NEVER serialized to disk, SQLite, or logs)."""

    space_name: str
    access_key_id: str
    secret_access_key: str
    session_token: str
    expire_at: float  # UTC epoch seconds

    def is_usable(self, *, now: Optional[float] = None, margin_sec: float = STS_REFRESH_MARGIN_SEC) -> bool:
        t = time.time() if now is None else float(now)
        return bool(
            self.access_key_id
            and self.secret_access_key
            and self.session_token
            and (self.expire_at - t) > float(margin_sec)
        )

    def __repr__(self) -> str:
        return (
            f"STSCredentials(space_name={self.space_name!r}, "
            f"expire_at={self.expire_at:.0f}, ak=<redacted>, sk=<redacted>, token=<redacted>)"
        )


class STSCache:
    """Process-local in-memory STS credential cache keyed by `(account_key, space_name)`."""

    def __init__(self, *, margin_sec: float = STS_REFRESH_MARGIN_SEC) -> None:
        self._margin_sec = float(margin_sec)
        self._store: Dict[Tuple[str, str], STSCredentials] = {}

    def get(self, account_key: str, space_name: str, *, now: Optional[float] = None) -> Optional[STSCredentials]:
        key = (str(account_key or "default"), str(space_name or ""))
        cred = self._store.get(key)
        if cred is None:
            return None
        if not cred.is_usable(now=now, margin_sec=self._margin_sec):
            self._store.pop(key, None)
            return None
        return cred

    def put(self, account_key: str, cred: STSCredentials) -> None:
        key = (str(account_key or "default"), cred.space_name)
        self._store[key] = cred

    def invalidate(self, account_key: str, space_name: Optional[str] = None) -> None:
        acct = str(account_key or "default")
        if space_name:
            self._store.pop((acct, str(space_name)), None)
        else:
            for k in [k for k in self._store if k[0] == acct]:
                self._store.pop(k, None)

    def clear(self) -> None:
        self._store.clear()


_GLOBAL_STS_CACHE = STSCache()


# ---------------------------------------------------------------------------
# Pure-Python AWS4-HMAC-SHA256 Signer (Matching ByteDance VOD Uploader SDK)
# ---------------------------------------------------------------------------

def _aws_quote(val: str) -> str:
    return urllib.parse.quote(str(val), safe="-_.~")


def canonical_query_string(params: Dict[str, Any]) -> str:
    pairs: List[Tuple[str, str]] = []
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, bool):
            sv = "true" if v else "false"
        else:
            sv = str(v)
        pairs.append((_aws_quote(str(k)), _aws_quote(sv)))
    pairs.sort(key=lambda kv: (kv[0], kv[1]))
    return "&".join(f"{k}={v}" for k, v in pairs)


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sign_aws4_request(
    *,
    method: str,
    url: str,
    params: Dict[str, Any],
    sts: STSCredentials,
    body: bytes = b"",
    headers: Optional[Dict[str, str]] = None,
    region: str = VOD_REGION,
    service: str = VOD_SERVICE,
    now_dt: Optional[_dt.datetime] = None,
) -> Tuple[str, Dict[str, str]]:
    """
    Sign a ByteDance VOD (`ApplyUploadInner` / `CommitUploadInner`) request using AWS4-HMAC-SHA256.
    Returns `(full_url_with_sorted_query, signed_headers_dict)`.
    """
    parsed = urllib.parse.urlparse(url)
    pathname = parsed.path or "/"
    qs = canonical_query_string(params)
    full_url = f"{parsed.scheme}://{parsed.netloc}{pathname}" + (f"?{qs}" if qs else "")

    dt = now_dt or _dt.datetime.now(_dt.timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    else:
        dt = dt.astimezone(_dt.timezone.utc)
    amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = amz_date[:8]

    hdrs_ci: Dict[str, Tuple[str, str]] = {}
    for k, v in (headers or {}).items():
        hdrs_ci[str(k).lower()] = (str(k), str(v))
    hdrs_ci["x-amz-date"] = ("X-Amz-Date", amz_date)
    if sts.session_token:
        hdrs_ci["x-amz-security-token"] = ("x-amz-security-token", sts.session_token)

    body_bytes = bytes(body or b"")
    body_hash = hashlib.sha256(body_bytes).hexdigest()
    if body_bytes:
        hdrs_ci["x-amz-content-sha256"] = ("X-Amz-Content-Sha256", body_hash)

    hdrs: Dict[str, str] = {orig_k: val for orig_k, val in hdrs_ci.values()}

    # Sign all non-excluded headers (matching uploader SDK `isSignableHeader`)
    excluded = {"authorization", "user-agent", "content-length", "connection"}
    signable: List[Tuple[str, str]] = []
    for kl, (_orig_k, v) in hdrs_ci.items():
        if kl.startswith("x-amz-") or kl not in excluded:
            norm_v = re.sub(r"\s+", " ", str(v)).strip()
            signable.append((kl, norm_v))
    signable.sort(key=lambda kv: kv[0])

    canonical_headers = "\n".join(f"{k}:{v}" for k, v in signable) + "\n"
    signed_headers = ";".join(k for k, _ in signable)
    canonical_request = "\n".join([
        method.upper(),
        pathname,
        qs,
        canonical_headers,
        signed_headers,
        body_hash,
    ])

    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        credential_scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])

    k_date = _hmac_sha256(("AWS4" + sts.secret_access_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    hdrs["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={sts.access_key_id}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return full_url, hdrs


# ---------------------------------------------------------------------------
# Default Stdlib HTTP Transport + CDP Cookie Helper
# ---------------------------------------------------------------------------

HttpRequestFn = Callable[[str, str, Dict[str, str], Optional[bytes], float], Tuple[int, Dict[str, str], bytes]]


def default_http_request(
    method: str,
    url: str,
    headers: Dict[str, str],
    body: Optional[bytes] = None,
    timeout: float = 30.0,
) -> Tuple[int, Dict[str, str], bytes]:
    """Stdlib `urllib.request` binary HTTP transport returning `(status, headers, raw_body)`."""
    req_headers = {"User-Agent": _DEFAULT_UA, "Accept-Encoding": "identity"}
    req_headers.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            resp_hdrs = {k.lower(): v for k, v in resp.headers.items()}
            raw = resp.read()
            return status, resp_hdrs, raw
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read()
        except Exception:
            pass
        finally:
            try:
                exc.close()
            except Exception:
                pass
        resp_hdrs = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        return int(exc.code or 0), resp_hdrs, raw
    except Exception as exc:
        raise UploadError("http_transport_error", str(exc)) from exc


def extract_cookie_header_from_cdp(
    cdp: Any,
    urls: Tuple[str, ...] = ("https://www.douyin.com", "https://imapi.douyin.com"),
) -> str:
    """Read authenticated Douyin session cookies via CDP `Network.getCookies` (never logged)."""
    res = cdp.call("Network.getCookies", {"urls": list(urls)})
    cookies = (res or {}).get("cookies") if isinstance(res, dict) else []
    seen = set()
    pairs: List[str] = []
    for c in cookies or []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip()
        val = str(c.get("value") or "")
        if not name or name in seen:
            continue
        seen.add(name)
        pairs.append(f"{name}={val}")
    return "; ".join(pairs)


# ---------------------------------------------------------------------------
# Generic MediaUploader
# ---------------------------------------------------------------------------

def _parse_sts_entry(raw: Any, expected_space: str) -> Optional[STSCredentials]:
    if not isinstance(raw, dict):
        return None
    ak = str(raw.get("access_key_id") or "").strip()
    sk = str(raw.get("secret_access_key") or "").strip()
    st = str(raw.get("session_token") or "").strip()
    space = str(raw.get("space_name") or expected_space).strip()
    raw_exp = raw.get("expire_at")
    try:
        exp = float(raw_exp)
    except (TypeError, ValueError):
        return None
    if exp > 1e12:
        exp /= 1000.0
    if not (ak and sk and st and space and exp > 0):
        return None
    return STSCredentials(
        space_name=space,
        access_key_id=ak,
        secret_access_key=sk,
        session_token=st,
        expire_at=exp,
    )


class MediaUploader:
    """
    Generic host-side Douyin IM uploader:
      `upload/config/v2` -> `ApplyUploadInner` -> direct binary POST -> `CommitUploadInner`.
    """

    def __init__(
        self,
        *,
        cookie_header: str = "",
        account_key: str = "default",
        sts_cache: Optional[STSCache] = None,
        http_request_fn: Optional[HttpRequestFn] = None,
        clock: Callable[[], float] = time.time,
        vod_host: str = VOD_HOST,
        timeout: float = 30.0,
    ) -> None:
        self._cookie_header = str(cookie_header or "")
        self.account_key = str(account_key or "default")
        self.sts_cache = sts_cache if sts_cache is not None else _GLOBAL_STS_CACHE
        self.http_request = http_request_fn or default_http_request
        self.clock = clock
        self.vod_host = str(vod_host or VOD_HOST).rstrip("/")
        self.timeout = float(timeout)

    def _require_valid_space(self, space_name: str) -> str:
        sp = str(space_name or "").strip()
        if sp not in VALID_UPLOAD_SPACES:
            raise UploadError("invalid_upload_space", f"Unsupported space_name: {sp!r}")
        return sp

    def fetch_sts(self, space_name: str, *, force_refresh: bool = False) -> Tuple[STSCredentials, bool]:
        """
        Return `(STSCredentials, cache_hit)` for `space_name`.
        Uses in-memory cache unless expired/within refresh margin or `force_refresh=True`.
        """
        sp = self._require_valid_space(space_name)
        now = self.clock()
        if not force_refresh:
            cached = self.sts_cache.get(self.account_key, sp, now=now)
            if cached is not None:
                return cached, True

        hdrs = {
            "Referer": "https://www.douyin.com/chat",
            "Origin": "https://www.douyin.com",
            "Accept": "application/json",
        }
        if self._cookie_header:
            hdrs["Cookie"] = self._cookie_header

        status, _rh, raw = self.http_request("GET", UPLOAD_CONFIG_URL, hdrs, None, self.timeout)
        if status != 200:
            raise UploadError("upload_config_http_error", f"upload/config/v2 returned HTTP {status}", http_status=status)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise UploadError("upload_config_invalid_json", f"upload/config/v2 invalid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise UploadError("upload_config_invalid_payload", "upload/config/v2 payload is not a dict")
        sc = payload.get("status_code")
        if sc is not None and sc != 0:
            raise UploadError("upload_config_rejected", f"upload/config/v2 status_code={sc}")

        # Populate all valid spaces returned in one shot so cross-space calls reuse cache cleanly
        selected: Optional[STSCredentials] = None
        for cand_space, cfg_keys in SPACE_TO_CONFIG_KEY.items():
            for ck in cfg_keys:
                parsed = _parse_sts_entry(payload.get(ck), cand_space)
                if parsed is not None and parsed.is_usable(now=now, margin_sec=0.0):
                    self.sts_cache.put(self.account_key, parsed)
                    if cand_space == sp and selected is None:
                        selected = parsed
                    break

        if selected is None:
            raise UploadError("upload_config_space_missing", f"Missing valid STS credentials for space '{sp}'")
        return selected, False

    def apply_upload(
        self,
        space_name: str,
        file_type: str,
        sts: STSCredentials,
    ) -> Dict[str, Any]:
        """Step 2: Signed GET `ApplyUploadInner`."""
        params: Dict[str, Any] = {
            "Action": "ApplyUploadInner",
            "Version": VOD_API_VERSION,
            "SpaceName": space_name,
            "FileType": str(file_type or "object"),
            "IsInner": 1,
            "NeedFallback": True,
        }
        full_url, signed_hdrs = sign_aws4_request(
            method="GET",
            url=f"{self.vod_host}/",
            params=params,
            sts=sts,
            body=b"",
            now_dt=_dt.datetime.fromtimestamp(self.clock(), tz=_dt.timezone.utc),
        )
        status, _rh, raw = self.http_request("GET", full_url, signed_hdrs, None, self.timeout)
        if status in (401, 403):
            raise UploadError("apply_upload_auth_error", f"ApplyUploadInner HTTP {status}", http_status=status)
        if status != 200:
            raise UploadError("apply_upload_http_error", f"ApplyUploadInner HTTP {status}", http_status=status)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise UploadError("apply_upload_invalid_json", f"ApplyUploadInner invalid JSON: {exc}") from exc

        meta_err = ((data.get("ResponseMetadata") or {}).get("Error")) if isinstance(data, dict) else None
        if meta_err:
            code = str(meta_err.get("Code") or "ApplyError")
            msg = str(meta_err.get("Message") or "")
            is_auth = any(k in code.lower() for k in ("auth", "token", "signature", "expired", "denied"))
            raise UploadError(
                "apply_upload_auth_error" if is_auth else f"apply_upload_error:{code}",
                f"ApplyUploadInner failed: {code} {msg}",
                http_status=401 if is_auth else 400,
            )

        result = data.get("Result") if isinstance(data, dict) else None
        inner = (result or {}).get("InnerUploadAddress") if isinstance(result, dict) else None
        nodes = (inner or {}).get("UploadNodes") if isinstance(inner, dict) else None
        if not isinstance(nodes, list) or not nodes:
            raise UploadError("apply_upload_missing_nodes", "ApplyUploadInner returned no UploadNodes")
        node0 = nodes[0] if isinstance(nodes[0], dict) else {}
        stores = node0.get("StoreInfos") if isinstance(node0.get("StoreInfos"), list) else []
        if not stores or not isinstance(stores[0], dict):
            raise UploadError("apply_upload_missing_store", "ApplyUploadInner returned no StoreInfos")
        store0 = stores[0]

        upload_host = str(node0.get("UploadHost") or "").strip()
        session_key = str(node0.get("SessionKey") or "").strip()
        store_uri = str(store0.get("StoreUri") or "").strip()
        auth = str(store0.get("Auth") or "").strip()
        if not (upload_host and session_key and store_uri and auth):
            raise UploadError("apply_upload_incomplete_node", "ApplyUploadInner missing host/session/store/auth")

        sdk_param = (result or {}).get("SDKParam") if isinstance(result, dict) else {}
        adv_opt = (inner or {}).get("AdvanceOption") if isinstance(inner, dict) else {}
        return {
            "upload_host": upload_host,
            "session_key": session_key,
            "store_uri": store_uri,
            "auth": auth,
            "upload_header": dict(node0.get("UploadHeader") or {}) if isinstance(node0.get("UploadHeader"), dict) else {},
            "server_encryption_mode": (sdk_param or {}).get("server_encryption_mode"),
            "server_gcm_encryption_mode": (sdk_param or {}).get("server_gcm_encryption_mode"),
            "encryption_key": str((adv_opt or {}).get("EncryptionKey") or ""),
        }

    def upload_binary(
        self,
        *,
        upload_host: str,
        store_uri: str,
        auth: str,
        file_bytes: bytes,
        crc32_hex: str,
        upload_header: Optional[Dict[str, str]] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Step 3: Host-side binary POST to TOS upload node with 8-char lowercase `Content-CRC32`."""
        host = str(upload_host or "").strip()
        if not host.startswith(("http://", "https://")):
            host = f"https://{host}"
        url = f"{host.rstrip('/')}/upload/v1/{str(store_uri).lstrip('/')}"
        hdrs: Dict[str, str] = {}
        if upload_header:
            hdrs.update({str(k): str(v) for k, v in upload_header.items()})
        if extra_headers:
            hdrs.update({str(k): str(v) for k, v in extra_headers.items()})
        hdrs["Authorization"] = str(auth)
        hdrs["Content-CRC32"] = str(crc32_hex).lower()
        hdrs.setdefault("Content-Type", "application/octet-stream")

        status, _rh, raw = self.http_request("POST", url, hdrs, file_bytes, max(self.timeout, 60.0))
        if status in (401, 403):
            raise UploadError("binary_upload_auth_error", f"TOS POST HTTP {status}", http_status=status)
        if status not in (200, 201):
            raise UploadError("binary_upload_http_error", f"TOS POST HTTP {status}", http_status=status)
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception:
                parsed = None
        if isinstance(parsed, dict) and parsed.get("code") not in (None, 2000, 0):
            raise UploadError(
                "binary_upload_rejected",
                f"TOS POST rejected code={parsed.get('code')} msg={parsed.get('message') or ''}",
            )
        return {"ok": True, "http_status": status, "crc32": str(crc32_hex).lower()}

    def commit_upload(
        self,
        *,
        space_name: str,
        session_key: str,
        sts: STSCredentials,
        process_actions: Optional[List[Dict[str, Any]]] = None,
        encryption_mode: Optional[Any] = None,
        encryption_key: str = "",
    ) -> Dict[str, Any]:
        """Step 4: Signed POST `CommitUploadInner`."""
        params: Dict[str, Any] = {
            "Action": "CommitUploadInner",
            "Version": VOD_API_VERSION,
            "SpaceName": space_name,
        }
        body_obj: Dict[str, Any] = {
            "SessionKey": str(session_key),
            "Functions": list(process_actions or []),
        }
        if encryption_mode is not None and str(encryption_mode) != "":
            body_obj["EncryptionMode"] = str(encryption_mode)
            if encryption_key:
                body_obj["EncryptionKey"] = str(encryption_key)
        body_bytes = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        full_url, signed_hdrs = sign_aws4_request(
            method="POST",
            url=f"{self.vod_host}/",
            params=params,
            sts=sts,
            body=body_bytes,
            headers={"Content-Type": "application/json"},
            now_dt=_dt.datetime.fromtimestamp(self.clock(), tz=_dt.timezone.utc),
        )
        status, _rh, raw = self.http_request("POST", full_url, signed_hdrs, body_bytes, self.timeout)
        if status in (401, 403):
            raise UploadError("commit_upload_auth_error", f"CommitUploadInner HTTP {status}", http_status=status)
        if status != 200:
            raise UploadError("commit_upload_http_error", f"CommitUploadInner HTTP {status}", http_status=status)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise UploadError("commit_upload_invalid_json", f"CommitUploadInner invalid JSON: {exc}") from exc

        meta_err = ((data.get("ResponseMetadata") or {}).get("Error")) if isinstance(data, dict) else None
        if meta_err:
            code = str(meta_err.get("Code") or "CommitError")
            msg = str(meta_err.get("Message") or "")
            is_auth = any(k in code.lower() for k in ("auth", "token", "signature", "expired", "denied"))
            raise UploadError(
                "commit_upload_auth_error" if is_auth else f"commit_upload_error:{code}",
                f"CommitUploadInner failed: {code} {msg}",
                http_status=401 if is_auth else 400,
            )

        result = data.get("Result") if isinstance(data, dict) else None
        results = (result or {}).get("Results") if isinstance(result, dict) else None
        if not isinstance(results, list) or not results or not isinstance(results[0], dict):
            raise UploadError("commit_upload_empty_results", "CommitUploadInner returned empty Results")
        return results[0]

    def upload_bytes(
        self,
        file_bytes: bytes,
        *,
        space_name: str,
        file_type: str = "object",
        use_gcm_encryption: bool = False,
        use_server_encryption: bool = False,
        process_actions: Optional[List[Dict[str, Any]]] = None,
        content_type: str = "",
        max_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    ) -> Dict[str, Any]:
        """
        Execute the full 4-step upload pipeline for raw bytes with automatic STS caching
        and single 401/403 retry after cache invalidation.
        """
        sp = self._require_valid_space(space_name)
        data = bytes(file_bytes or b"")
        if not data:
            raise UploadError("file_empty", "Cannot upload empty bytes")
        if len(data) > max(1, int(max_bytes)):
            raise UploadError("file_too_large", f"Upload size {len(data)} exceeds limit {int(max_bytes)}")

        crc32_hex = compute_crc32_hex(data)
        md5_hex = compute_md5_hex(data)

        last_exc: Optional[UploadError] = None
        for attempt in range(2):
            force_refresh = attempt > 0
            sts, cache_hit = self.fetch_sts(sp, force_refresh=force_refresh)
            try:
                apply_info = self.apply_upload(sp, file_type, sts)
                extra_hdrs: Dict[str, str] = {}
                if content_type:
                    extra_hdrs["Specified-Content-Type"] = content_type

                enc_mode = None
                enc_key = apply_info.get("encryption_key") or ""
                if use_gcm_encryption:
                    if file_type == "image":
                        raise UploadError(
                            "invalid_gcm_encryption_file_type",
                            "Server GCM encryption is only valid for non-image object uploads",
                        )
                    if apply_info.get("server_gcm_encryption_mode") is None or not enc_key:
                        raise UploadError(
                            "missing_server_gcm_encryption_params",
                            "ApplyUploadInner omitted required server GCM encryption params; refusing plaintext upload",
                        )
                    enc_mode = apply_info["server_gcm_encryption_mode"]
                    extra_hdrs["X-Upload-Server-Gcm-Encryption-Mode"] = str(enc_mode)
                    extra_hdrs["X-Upload-Server-Gcm-Encryption-Key"] = enc_key
                elif use_server_encryption:
                    if apply_info.get("server_encryption_mode") is None:
                        raise UploadError(
                            "missing_server_encryption_params",
                            "ApplyUploadInner omitted required server encryption mode; refusing plaintext upload",
                        )
                    enc_mode = apply_info["server_encryption_mode"]
                    extra_hdrs["X-Upload-Server-Encryption-Mode"] = str(enc_mode)
                    if enc_key:
                        extra_hdrs["X-Upload-Server-Encryption-Key"] = enc_key

                self.upload_binary(
                    upload_host=apply_info["upload_host"],
                    store_uri=apply_info["store_uri"],
                    auth=apply_info["auth"],
                    file_bytes=data,
                    crc32_hex=crc32_hex,
                    upload_header=apply_info.get("upload_header"),
                    extra_headers=extra_hdrs,
                )

                commit_res = self.commit_upload(
                    space_name=sp,
                    session_key=apply_info["session_key"],
                    sts=sts,
                    process_actions=process_actions,
                    encryption_mode=enc_mode,
                    encryption_key=enc_key if enc_mode is not None else "",
                )

                enc = commit_res.get("Encryption") if isinstance(commit_res.get("Encryption"), dict) else {}
                uri = str(enc.get("Uri") or commit_res.get("Uri") or apply_info["store_uri"] or "").strip()
                skey = str(enc.get("SecretKey") or "").strip()
                source_md5 = str(enc.get("SourceMd5") or commit_res.get("SourceMd5") or md5_hex).strip().lower()
                extra = enc.get("Extra") if isinstance(enc.get("Extra"), dict) else {}

                return {
                    "ok": True,
                    "space_name": sp,
                    "file_type": file_type,
                    "uri": uri,
                    "store_uri": apply_info["store_uri"],
                    "skey": skey,
                    "md5": source_md5,
                    "local_md5": md5_hex,
                    "crc32": crc32_hex,
                    "size_bytes": len(data),
                    "extra": extra,
                    "sts_cache_hit": cache_hit,
                    "retried_auth": attempt > 0,
                }
            except UploadError as exc:
                last_exc = exc
                if exc.http_status in (401, 403) and attempt == 0:
                    self.sts_cache.invalidate(self.account_key, sp)
                    continue
                raise
        raise last_exc or UploadError("upload_failed", "Upload failed after auth retry")

    def upload_file(
        self,
        file_path: Union[str, Path],
        *,
        space_name: str,
        file_type: str = "object",
        use_gcm_encryption: bool = False,
        use_server_encryption: bool = False,
        process_actions: Optional[List[Dict[str, Any]]] = None,
        content_type: str = "",
        max_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    ) -> Dict[str, Any]:
        """Validate a local file against size cap and upload via host-side binary POST."""
        v = validate_upload_file_path(file_path, max_bytes=max_bytes)
        if not v.get("ok"):
            raise UploadError(str(v.get("error") or "invalid_file"), str(v.get("error") or "invalid_file"))
        cap = max(1, int(max_bytes))
        with Path(v["path"]).open("rb") as fh:
            data = fh.read(cap + 1)
        if not data:
            raise UploadError("file_empty", "file_empty")
        if len(data) > cap:
            raise UploadError("file_too_large", f"Upload size exceeds limit {cap}")
        res = self.upload_bytes(
            data,
            space_name=space_name,
            file_type=file_type,
            use_gcm_encryption=use_gcm_encryption,
            use_server_encryption=use_server_encryption,
            process_actions=process_actions,
            content_type=content_type,
            max_bytes=max_bytes,
        )
        res["file_name"] = v["name"]
        res["file_ext"] = v["ext"]
        return res


__all__ = [
    "UPLOAD_CONFIG_URL",
    "VOD_HOST",
    "VOD_FALLBACK_HOST",
    "VOD_API_VERSION",
    "VOD_REGION",
    "VOD_SERVICE",
    "DEFAULT_MAX_UPLOAD_BYTES",
    "STS_REFRESH_MARGIN_SEC",
    "SPACE_TO_CONFIG_KEY",
    "VALID_UPLOAD_SPACES",
    "UploadError",
    "sanitize_upload_error",
    "compute_crc32_hex",
    "compute_md5_hex",
    "compute_file_md5_hex",
    "derive_upload_account_key",
    "validate_upload_file_path",
    "STSCredentials",
    "STSCache",
    "canonical_query_string",
    "sign_aws4_request",
    "default_http_request",
    "extract_cookie_header_from_cdp",
    "MediaUploader",
]
