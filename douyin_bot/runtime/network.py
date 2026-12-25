#!/usr/bin/env python3
"""
douyin_bot.runtime.network — Unified 7-in-1 passive CDPNetworkTap.

Consolidates all 7 historical NetworkCapture implementations and enforces all 3 mandatory fixes:
  (a) Ignores CORS OPTIONS preflight requests and Preflight/static resource types.
  (b) Immediately invokes `Network.getResponseBody` upon `Network.loadingFinished` inside drain/collect
      so high-throughput media segments never evict early XHR bodies from the 64MB CDP ring buffer.
  (c) Safely handles binary/Protobuf/base64 responses by recording http_status + is_binary=True
      without ever raising UTF-8 decode or JSON parse exceptions.
"""
from __future__ import annotations

import base64
import json
import re
import urllib.parse
from typing import Any, Callable, Dict, Iterable, List, Optional, Pattern, Set, Tuple, Union

from . import config

RouteMatcher = Union[Pattern[str], str, Callable[[str], bool]]

IGNORED_RESOURCE_TYPES = frozenset({
    "preflight",
    "document",
    "script",
    "stylesheet",
    "image",
    "font",
    "media",
})

_BINARY_CONTENT_TYPE_RE = re.compile(
    r"(?:protobuf|octet-stream|x-protobuf|grpc|^image/|^audio/|^video/|^font/)",
    re.IGNORECASE,
)


def parse_url_query_params(url: str) -> Dict[str, str]:
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        return {k: (v[0] if v else "") for k, v in qs.items()}
    except Exception:
        return {}


def extract_request_params(url: str, post_data: str = "") -> Dict[str, str]:
    """Merge URL query parameters and URL-encoded or JSON POST body fields (best effort)."""
    params = parse_url_query_params(url)
    body = (post_data or "").strip()
    if not body:
        return params
    if body.startswith("{"):
        try:
            obj = json.loads(body)
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if k not in params and v is not None:
                        params[str(k)] = str(v)
                return params
        except Exception:
            pass
    try:
        qs = urllib.parse.parse_qs(body)
        for k, vals in qs.items():
            if vals:
                params[k] = vals[0]
    except Exception:
        pass
    return params


def parse_json_or_chunked_stream(raw: str) -> List[Dict[str, Any]]:
    """
    Parse either a single JSON object response or a hex-length-framed chunked JSON stream
    (e.g. /aweme/v1/web/general/search/stream/).
    """
    text = (raw or "").strip()
    if not text:
        return []
    try:
        obj = json.loads(text)
        return [obj] if isinstance(obj, dict) else []
    except Exception:
        pass

    out: List[Dict[str, Any]] = []
    decoder = json.JSONDecoder()
    for line in text.splitlines():
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                out.append(obj)
                continue
        except Exception:
            pass
        pos = 0
        n = len(s)
        while pos < n:
            while pos < n and s[pos] != "{":
                pos += 1
            if pos >= n:
                break
            try:
                obj, end = decoder.raw_decode(s, pos)
                if isinstance(obj, dict):
                    out.append(obj)
                pos = end
            except Exception:
                break
    if not out:
        joined = "".join(
            ln
            for ln in text.splitlines()
            if ln.strip() and not re.fullmatch(r"[0-9a-fA-F]{1,8}", ln.strip())
        )
        pos = 0
        n = len(joined)
        while pos < n:
            while pos < n and joined[pos] != "{":
                pos += 1
            if pos >= n:
                break
            try:
                obj, end = decoder.raw_decode(joined, pos)
                if isinstance(obj, dict):
                    out.append(obj)
                pos = end
            except Exception:
                break
    return out


def _compile_matcher(matcher: RouteMatcher) -> Callable[[str], bool]:
    if callable(matcher):
        return matcher
    if isinstance(matcher, str):
        pat = re.compile(matcher)
        return lambda url, _p=pat: bool(_p.search(url))
    return lambda url, _p=matcher: bool(_p.search(url))


def _extract_response_headers(headers: Any) -> Tuple[str, int]:
    ctype = ""
    clen = 0
    if isinstance(headers, dict):
        for hk, hv in headers.items():
            hkl = str(hk).lower()
            if hkl == "content-type":
                ctype = str(hv or "")
            elif hkl == "content-length":
                try:
                    clen = max(clen, int(str(hv).strip()))
                except (ValueError, TypeError):
                    pass
    return ctype, clen


def _is_binary_content_type(content_type: str) -> bool:
    return bool(content_type and _BINARY_CONTENT_TYPE_RE.search(content_type))


def _drain_cdp_events(cdp: Any) -> List[Dict[str, Any]]:
    drain_fn = getattr(cdp, "drain_events", None)
    if callable(drain_fn):
        return list(drain_fn())
    ev = getattr(cdp, "events", None)
    if ev is None:
        return []
    batch = list(ev)
    if hasattr(ev, "clear"):
        ev.clear()
    else:
        cdp.events = []
    return batch


class CDPNetworkTap:
    """
    Unified passive CDP Network tap supporting named routes, immediate loadingFinished body fetch,
    OPTIONS/Preflight suppression, and safe binary/Protobuf/base64 response handling.
    """

    def __init__(
        self,
        routes: Dict[str, RouteMatcher],
        *,
        submit_routes: Optional[Iterable[str]] = None,
        record_non_200_routes: Optional[Iterable[str]] = None,
        immediate_fetch: bool = True,
        ignore_non_api_types: bool = True,
        body_timeout: float = 4.0,
    ) -> None:
        self._matchers: Dict[str, Callable[[str], bool]] = {
            name: _compile_matcher(spec) for name, spec in routes.items()
        }
        self.submit_routes: Set[str] = set(submit_routes or ())
        self.record_non_200_routes: Set[str] = set(record_non_200_routes or ()) | self.submit_routes
        self.immediate_fetch: bool = bool(immediate_fetch)
        self.ignore_non_api_types: bool = bool(ignore_non_api_types)
        self.body_timeout: float = float(body_timeout)

        self.pending: Dict[str, Dict[str, Any]] = {}
        self.finished: Set[str] = set()
        self.fetched: Set[str] = set()
        self.ignored_rids: Set[str] = set()
        self.failed_rids: Set[str] = set()

        self.requests: Dict[str, List[Dict[str, Any]]] = {k: [] for k in self._matchers}
        self.records: Dict[str, List[Dict[str, Any]]] = {k: [] for k in self._matchers}
        self.payloads: Dict[str, List[Dict[str, Any]]] = {k: [] for k in self._matchers}
        self.failures: Dict[str, List[Dict[str, Any]]] = {k: [] for k in self._matchers}

    def enable(self, cdp: Any, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Enable CDP Network domain with Pi-safe 64MB/8MB ring-buffer caps."""
        return cdp.call("Network.enable", params if params is not None else config.NETWORK_ENABLE_PARAMS)

    def _match_route(self, url: str) -> Optional[str]:
        for name, fn in self._matchers.items():
            if fn(url):
                return name
        return None

    def _should_ignore_type(self, req_type: str) -> bool:
        t = (req_type or "").lower()
        if t == "preflight":
            return True
        if self.ignore_non_api_types and t in IGNORED_RESOURCE_TYPES:
            return True
        return False

    def reset_route(self, route: str) -> None:
        route_rids: Set[str] = set()
        for bucket in (self.requests, self.records, self.failures):
            for item in bucket.get(route, ()):
                rid = item.get("request_id")
                if rid:
                    route_rids.add(rid)
        if route in self.requests:
            self.requests[route].clear()
        if route in self.records:
            self.records[route].clear()
        if route in self.payloads:
            self.payloads[route].clear()
        if route in self.failures:
            self.failures[route].clear()
        for rid in [r for r, meta in self.pending.items() if meta.get("route") == route]:
            self.pending.pop(rid, None)
            route_rids.add(rid)
        for rid in route_rids:
            self.finished.discard(rid)
            self.fetched.discard(rid)
            self.failed_rids.discard(rid)

    def reset_all(self) -> None:
        self.pending.clear()
        self.finished.clear()
        self.fetched.clear()
        self.ignored_rids.clear()
        self.failed_rids.clear()
        for bucket in (self.requests, self.records, self.payloads, self.failures):
            for lst in bucket.values():
                lst.clear()

    def _decode_body_safely(
        self,
        res: Dict[str, Any],
        content_type: str,
    ) -> Tuple[bool, bool, int, str, List[Dict[str, Any]]]:
        """
        Safely decode CDP Network.getResponseBody result.
        Returns: (is_binary, is_base64, raw_len, raw_preview, parsed_json_objs).
        Never raises UnicodeDecodeError or JSONDecodeError.
        """
        raw = (res or {}).get("body")
        is_b64 = bool((res or {}).get("base64Encoded"))
        ctype_binary = _is_binary_content_type(content_type)

        if raw is None or raw == "":
            return ctype_binary, is_b64, 0, "", []

        raw_text = ""
        is_binary = ctype_binary

        if is_b64:
            try:
                raw_bytes = base64.b64decode(raw, validate=False)
            except Exception:
                return True, True, len(str(raw)), "", []
            raw_len = len(raw_bytes)
            if ctype_binary or b"\x00" in raw_bytes:
                return True, True, raw_len, "", []
            try:
                raw_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                return True, True, raw_len, "", []
        else:
            raw_text = str(raw)
            raw_len = len(raw_text.encode("utf-8", errors="replace"))
            if "\x00" in raw_text:
                return True, False, raw_len, "", []

        parsed_objs = parse_json_or_chunked_stream(raw_text)
        if not parsed_objs and ctype_binary:
            return True, is_b64, raw_len, "", []
        if not parsed_objs and is_b64:
            # Non-JSON base64 payload (e.g. protobuf without explicit content-type header)
            stripped = raw_text.lstrip()
            if stripped and not stripped.startswith(("{", "[")):
                return True, True, raw_len, "", []

        preview = re.sub(r"\s+", " ", raw_text).strip()[:120] if not is_binary else ""
        return is_binary, is_b64, raw_len, preview, parsed_objs

    def _fetch_body_now(self, cdp: Any, rid: str) -> int:
        if rid in self.fetched or rid in self.ignored_rids or rid in self.failed_rids:
            return 0
        meta = self.pending.get(rid)
        if not meta:
            return 0
        is_finished = rid in self.finished

        route = meta["route"]
        url = meta["url"]
        http_status = int(meta.get("status") or 0)
        method = str(meta.get("method") or "")
        ctype = str(meta.get("content_type") or "")
        clen = int(meta.get("content_length") or 0)
        enc_len = int(meta.get("encoded_data_len") or 0)
        req_params = meta.get("params") or {}

        try:
            res = cdp.call("Network.getResponseBody", {"requestId": rid}, timeout=self.body_timeout)
            is_binary, is_b64, raw_len, raw_preview, parsed_objs = self._decode_body_safely(res or {}, ctype)
            # Never poison self.fetched on an in-flight (unfinished) request when body is not yet readable/parsed:
            # let Network.loadingFinished fetch the complete payload once transmission finishes.
            if not is_finished and not parsed_objs and not is_binary:
                return 0
            self.fetched.add(rid)
            rec: Dict[str, Any] = {
                "route": route,
                "request_id": rid,
                "url": url,
                "base_url": url.split("?")[0],
                "query_params": parse_url_query_params(url),
                "request_params": req_params,
                "method": method,
                "http_status": http_status,
                "content_type": ctype,
                "content_length": clen,
                "encoded_data_len": enc_len,
                "is_binary": is_binary,
                "base64_encoded": is_b64,
                "raw_body_len": raw_len,
                "raw_body_preview": raw_preview,
                "payload": parsed_objs[-1] if parsed_objs else None,
                "payloads": parsed_objs,
                "parse_ok": bool(parsed_objs),
                "body_fetch_error": None,
                "body_evicted": False,
                "finished": is_finished,
            }
            self.records[route].append(rec)
            for pl in parsed_objs:
                self.payloads[route].append(pl)
            return 1
        except Exception as exc:
            if not is_finished:
                return 0
            self.fetched.add(rid)
            # Preserve status & binary/eviction classification when CDP buffer evicted or body unreadable.
            err_str = repr(exc)[:160]
            err_full = f"{exc} {err_str}"
            body_evicted = ("No resource with given identifier" in err_full or "-32000" in err_full)
            fallback_len = max(enc_len, clen)
            rec = {
                "route": route,
                "request_id": rid,
                "url": url,
                "base_url": url.split("?")[0],
                "query_params": parse_url_query_params(url),
                "request_params": req_params,
                "method": method,
                "http_status": http_status,
                "content_type": ctype,
                "content_length": clen,
                "encoded_data_len": enc_len,
                "is_binary": _is_binary_content_type(ctype),
                "base64_encoded": False,
                "raw_body_len": fallback_len,
                "raw_body_preview": "",
                "payload": None,
                "payloads": [],
                "parse_ok": False,
                "body_fetch_error": err_str,
                "body_evicted": body_evicted,
                "finished": is_finished,
            }
            if route in self.record_non_200_routes or is_finished:
                self.records[route].append(rec)
                return 1
            return 0

    def _process_event(self, cdp: Any, ev: Dict[str, Any]) -> int:
        m = ev.get("method")
        params = ev.get("params") or {}
        if m == "Network.requestWillBeSent":
            req = params.get("request") or {}
            url = req.get("url") or ""
            rid = params.get("requestId")
            method = str(req.get("method") or "").upper()
            req_type = str(params.get("type") or "")
            if not rid:
                return 0
            # Patch (a): strictly ignore OPTIONS preflights & non-API resource types
            if method == "OPTIONS" or self._should_ignore_type(req_type):
                self.ignored_rids.add(rid)
                return 0
            route = self._match_route(url)
            if not route:
                return 0
            req_params = extract_request_params(url, str(req.get("postData") or ""))
            self.requests[route].append({
                "route": route,
                "request_id": rid,
                "method": method,
                "url": url,
                "base_url": url.split("?")[0],
                "params": req_params,
            })
            prev = self.pending.get(rid) or {}
            self.pending[rid] = {
                "route": route,
                "url": url,
                "status": int(prev.get("status") or 0),
                "method": method,
                "params": req_params,
                "content_type": str(prev.get("content_type") or ""),
                "content_length": int(prev.get("content_length") or 0),
                "encoded_data_len": int(prev.get("encoded_data_len") or 0),
            }
            return 0

        if m == "Network.responseReceived":
            rid = params.get("requestId")
            if not rid or rid in self.ignored_rids or rid in self.failed_rids:
                return 0
            req_type = str(params.get("type") or "")
            if self._should_ignore_type(req_type):
                self.ignored_rids.add(rid)
                self.pending.pop(rid, None)
                return 0
            resp = params.get("response") or {}
            url = resp.get("url") or ""
            status = int(resp.get("status") or 0)
            route = self._match_route(url)
            if not route:
                return 0
            if status != 200 and route not in self.record_non_200_routes:
                return 0
            ctype, clen = _extract_response_headers(resp.get("headers"))
            try:
                resp_enc = int(resp.get("encodedDataLength") or 0)
            except (ValueError, TypeError):
                resp_enc = 0
            prev = self.pending.get(rid) or {}
            self.pending[rid] = {
                "route": route,
                "url": url,
                "status": status,
                "method": str(prev.get("method") or ""),
                "params": prev.get("params") or parse_url_query_params(url),
                "content_type": ctype or str(prev.get("content_type") or ""),
                "content_length": max(int(prev.get("content_length") or 0), clen),
                "encoded_data_len": max(int(prev.get("encoded_data_len") or 0), resp_enc),
            }
            return 0

        if m == "Network.loadingFinished":
            rid = params.get("requestId")
            if not rid or rid in self.ignored_rids or rid in self.failed_rids or rid not in self.pending:
                return 0
            try:
                fin_enc = int(params.get("encodedDataLength") or 0)
            except (ValueError, TypeError):
                fin_enc = 0
            if fin_enc > 0:
                self.pending[rid]["encoded_data_len"] = max(
                    int(self.pending[rid].get("encoded_data_len") or 0),
                    fin_enc,
                )
            self.finished.add(rid)
            # Patch (b): immediately fetch matched response body before 8MB ring-buffer eviction
            if self.immediate_fetch:
                return self._fetch_body_now(cdp, rid)
            return 0

        if m == "Network.loadingFailed":
            rid = params.get("requestId")
            if rid and rid not in self.ignored_rids:
                self.failed_rids.add(rid)
                self.finished.discard(rid)
                meta = self.pending.pop(rid, None)
                if meta is not None:
                    route = meta["route"]
                    self.failures[route].append({
                        "route": route,
                        "request_id": rid,
                        "url": meta["url"].split("?")[0],
                        "error_text": params.get("errorText") or "",
                        "canceled": bool(params.get("canceled")),
                    })
            return 0

        return 0

    def drain(self, cdp: Any) -> int:
        """
        Drain buffered CDP events and (when immediate_fetch=True) immediately fetch matched
        response bodies upon Network.loadingFinished. Re-drains any events queued while
        Network.getResponseBody was in flight (bounded to 8 passes to guarantee termination).
        """
        newly_captured = 0
        for _ in range(8):
            batch = _drain_cdp_events(cdp)
            if not batch:
                break
            for ev in batch:
                newly_captured += self._process_event(cdp, ev)
        return newly_captured

    def collect(self, cdp: Any, include_unfinished_submit: bool = False) -> int:
        """Drain events and fetch any finished (or optional unfinished submit) bodies."""
        newly_captured = self.drain(cdp)
        rids = [
            rid
            for rid in list(self.finished)
            if rid not in self.fetched and rid not in self.ignored_rids and rid not in self.failed_rids
        ]
        if include_unfinished_submit:
            for rid, meta in self.pending.items():
                if (
                    meta.get("route") in self.submit_routes
                    and int(meta.get("status") or 0) > 0
                    and rid not in self.fetched
                    and rid not in self.ignored_rids
                    and rid not in self.failed_rids
                    and rid not in rids
                ):
                    rids.append(rid)
        for rid in rids:
            newly_captured += self._fetch_body_now(cdp, rid)
        return newly_captured

    def poll(
        self,
        cdp: Any,
        duration: float = 0.25,
        include_unfinished_submit: bool = False,
    ) -> int:
        """Pump CDP events for `duration` seconds and collect matched responses."""
        pump_fn = getattr(cdp, "pump_events", None)
        if callable(pump_fn):
            pump_fn(duration)
        return self.collect(cdp, include_unfinished_submit=include_unfinished_submit)

    def get_records(self, route: str) -> List[Dict[str, Any]]:
        return self.records.get(route, [])

    def get_payloads(self, route: str) -> List[Dict[str, Any]]:
        return self.payloads.get(route, [])

    def get_requests(self, route: Optional[str] = None) -> List[Dict[str, Any]]:
        if route is not None:
            return self.requests.get(route, [])
        return [r for lst in self.requests.values() for r in lst]

    def get_failures(self, route: Optional[str] = None) -> List[Dict[str, Any]]:
        if route is not None:
            return self.failures.get(route, [])
        return [f for lst in self.failures.values() for f in lst]

    def pick_best_response(self, route: str) -> Optional[Dict[str, Any]]:
        """
        Select the most authoritative captured response for a route:
        prefers latest parsed JSON receipt, finished 200 binary/Protobuf response, or explicit 4xx error.
        """
        recs = [
            rec
            for rec in (self.records.get(route) or [])
            if rec.get("request_id") not in self.failed_rids
        ]
        if not recs:
            return None
        for rec in reversed(recs):
            http_st = rec.get("http_status")
            if (
                rec.get("parse_ok")
                or (rec.get("is_binary") and http_st == 200 and rec.get("finished", True))
                or (isinstance(http_st, int) and 400 <= http_st < 500)
            ):
                return rec
        return recs[-1]


__all__ = [
    "IGNORED_RESOURCE_TYPES",
    "parse_url_query_params",
    "extract_request_params",
    "parse_json_or_chunked_stream",
    "CDPNetworkTap",
]
