#!/usr/bin/env python3
"""
douyin_bot.runtime.user_index — Lightweight O(1) forward identity & interaction memory index.

Backed by two SQLite WITHOUT ROWID clustered B-Tree tables (`user_profiles` & `user_aliases`)
inside `state.db` with zero third-party dependencies:
  - Atomic heterogeneous ID resolution (`uid` / `sec_uid` / `conv_id` / `conv_short_id`),
    merging split entities on first co-observation while preserving `key_redirect` tombstones.
  - Multi-value nickname aliasing (`PRIMARY KEY(alias_kind, alias_val, user_key)`) so duplicate
    display names NEVER overwrite whitelisted entries and fail closed (`ambiguous: true`).
  - Fixed-size ring buffers: max 5 `prev_nicknames`, max 5 compact `last_interactions`,
    and strictly bounded `agent_memo` (<= 120 chars).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple, Union

from . import db
from .io_contract import sanitize_surrogates

MAX_PREV_NICKNAMES: int = 5
MAX_LAST_INTERACTIONS: int = 5
MAX_AGENT_MEMO_CHARS: int = 120
VALID_RELATIONS: Tuple[str, ...] = ("whitelist", "mutual", "friend", "following", "known", "group")

_USER_RELATION_RANK: Dict[str, int] = {
    "known": 1,
    "following": 2,
    "friend": 3,
    "mutual": 4,
    "whitelist": 5,
}
_STRONG_ALIAS_KINDS: Tuple[str, ...] = ("uid", "sec_uid", "conv_id", "conv_short_id")
_PLACEHOLDER_NICKS = frozenset({"", "我", "unknown", "avatar", "user", "头像", "用户头像", "抖音用户"})
_USER_PREFIX_PLACEHOLDER_RE = re.compile(r"^user:\d+$", re.IGNORECASE)
_INVISIBLE_WS_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _warn(op: str, exc: Exception) -> None:
    try:
        print(f"[douyin-bot] WARN user_index.{op}: {exc}", file=sys.stderr)
    except Exception:
        pass


def normalize_alias_name(name: Any) -> str:
    """Normalize display nickname for alias lookup (strip zero-width chars, collapse whitespace)."""
    if not name:
        return ""
    s = _INVISIBLE_WS_RE.sub("", str(sanitize_surrogates(str(name))))
    s = s.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", s).strip()


def _clean_id(val: Any, max_len: int = 120) -> str:
    if val is None or isinstance(val, bool):
        return ""
    s = str(sanitize_surrogates(str(val))).strip()
    if not s or s.lower() in ("0", "null", "none", "undefined"):
        return ""
    return s[:max_len]


def _clean_nickname(val: Any) -> str:
    norm = normalize_alias_name(val)
    if not norm or norm.lower() in _PLACEHOLDER_NICKS or _USER_PREFIX_PLACEHOLDER_RE.match(norm):
        return ""
    return norm[:80]


def _has_strong_id(profile: Dict[str, Any]) -> bool:
    return any(bool(profile.get(k)) for k in _STRONG_ALIAS_KINDS)


def is_explicit_user_key(raw: str) -> bool:
    """Return True iff raw uses explicit @<canonical_prefix>:<id> syntax (never catches names like '@小助手')."""
    s = str(raw or "").strip()
    return s.startswith("@") and s[1:].strip().startswith(("u:", "s:", "g:", "c:"))


def _derive_user_key(uid: str, sec_uid: str, conv_id: str, conv_short_id: str, is_group: bool) -> str:
    if is_group:
        gid = conv_short_id or conv_id
        return f"g:{gid}" if gid else ""
    if uid:
        return f"u:{uid}"
    if sec_uid:
        digest = hashlib.sha256(sec_uid.encode("utf-8")).hexdigest()[:16]
        return f"s:{digest}"
    cid = conv_short_id or conv_id
    return f"c:{cid}" if cid else ""


def _parse_json_list(raw: Any) -> List[Any]:
    if isinstance(raw, list):
        return list(raw)
    if not raw or not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def _row_to_profile(row: sqlite3.Row) -> Dict[str, Any]:
    prevs = [p for p in (_clean_nickname(x) for x in _parse_json_list(row["prev_nicknames_json"])) if p]
    inter_raw = _parse_json_list(row["last_interactions_json"])
    interactions = [x for x in inter_raw if isinstance(x, dict) and x.get("act")][:MAX_LAST_INTERACTIONS]
    ukey = str(row["user_key"])
    return {
        "user_key": ukey,
        "uid": str(row["uid"] or ""),
        "sec_uid": str(row["sec_uid"] or ""),
        "conv_id": str(row["conv_id"] or ""),
        "conv_short_id": str(row["conv_short_id"] or ""),
        "nickname": str(row["nickname"] or ""),
        "prev_nicknames": prevs[:MAX_PREV_NICKNAMES],
        "relation": str(row["relation"] or "known"),
        "is_group": ukey.startswith("g:"),
        "interact_count": int(row["interact_count"] or 0),
        "last_interactions": interactions,
        "agent_memo": str(row["agent_memo"] or ""),
        "first_seen_at": str(row["first_seen_at"] or ""),
        "updated_at": str(row["updated_at"] or ""),
    }


@contextlib.contextmanager
def _write_tx(db_path: Optional[Union[Path, str]] = None) -> Iterator[sqlite3.Connection]:
    resolved = db._resolve_db_path(db_path)
    con = db.connect_db(resolved, isolation_level=None, ensure_schema=True)
    try:
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.commit()
    except Exception:
        if con.in_transaction:
            con.rollback()
        raise
    finally:
        con.close()


@contextlib.contextmanager
def _read_conn(db_path: Optional[Union[Path, str]] = None) -> Iterator[Optional[sqlite3.Connection]]:
    resolved = db._resolve_db_path(db_path)
    if str(resolved) != ":memory:" and not resolved.exists():
        yield None
        return
    con = sqlite3.connect(str(resolved), timeout=db.SQLITE_TIMEOUT_SEC, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute(f"PRAGMA busy_timeout = {db.SQLITE_BUSY_TIMEOUT_MS}")
        yield con
    finally:
        con.close()


def _fetch_profile(con: sqlite3.Connection, user_key: str) -> Optional[Dict[str, Any]]:
    row = con.execute("SELECT * FROM user_profiles WHERE user_key = ?", (user_key,)).fetchone()
    if row is not None:
        return _row_to_profile(row)
    redir = con.execute(
        "SELECT user_key FROM user_aliases WHERE alias_kind = 'key_redirect' AND alias_val = ? LIMIT 1",
        (user_key,),
    ).fetchone()
    if redir is None:
        return None
    row2 = con.execute("SELECT * FROM user_profiles WHERE user_key = ?", (str(redir["user_key"]),)).fetchone()
    return _row_to_profile(row2) if row2 is not None else None


def _sync_profile_aliases(con: sqlite3.Connection, profile: Dict[str, Any]) -> None:
    ukey = profile["user_key"]
    con.execute(
        "DELETE FROM user_aliases WHERE user_key = ? AND alias_kind != 'key_redirect'",
        (ukey,),
    )
    for kind in _STRONG_ALIAS_KINDS:
        val = str(profile.get(kind) or "").strip()
        if val:
            con.execute(
                "INSERT OR IGNORE INTO user_aliases(alias_kind, alias_val, user_key) VALUES(?, ?, ?)",
                (kind, val, ukey),
            )
    cur_norm = normalize_alias_name(profile.get("nickname"))
    if cur_norm:
        con.execute(
            "INSERT OR IGNORE INTO user_aliases(alias_kind, alias_val, user_key) VALUES('nick', ?, ?)",
            (cur_norm, ukey),
        )
    for prev in (profile.get("prev_nicknames") or [])[:MAX_PREV_NICKNAMES]:
        pnorm = normalize_alias_name(prev)
        if pnorm and pnorm != cur_norm:
            con.execute(
                "INSERT OR IGNORE INTO user_aliases(alias_kind, alias_val, user_key) VALUES('prev_nick', ?, ?)",
                (pnorm, ukey),
            )


def _merge_prev_nicknames(current_nick: str, candidates: Iterable[str]) -> List[str]:
    cur_norm = normalize_alias_name(current_nick)
    out: List[str] = []
    seen = {cur_norm} if cur_norm else set()
    for raw in candidates:
        clean = _clean_nickname(raw)
        norm = normalize_alias_name(clean)
        if not clean or not norm or norm in seen:
            continue
        seen.add(norm)
        out.append(clean)
        if len(out) >= MAX_PREV_NICKNAMES:
            break
    return out


def _merge_relation(existing_rels: Sequence[str], incoming: str, is_group: bool) -> str:
    if is_group:
        return "group"
    best = "known"
    best_rank = 0
    for r in (*existing_rels, incoming):
        rk = _USER_RELATION_RANK.get(str(r or "").strip().lower(), 0)
        if rk > best_rank:
            best = str(r).strip().lower()
            best_rank = rk
    return best


def _merge_interactions(lists: Sequence[Sequence[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    combined: List[Dict[str, Any]] = []
    seen = set()
    for lst in lists:
        for item in lst or ():
            if not isinstance(item, dict) or not item.get("act"):
                continue
            key = (str(item.get("act") or ""), str(item.get("target") or ""), str(item.get("ts") or ""))
            if key in seen:
                continue
            seen.add(key)
            combined.append({
                "ts": str(item.get("ts") or ""),
                "act": str(item.get("act") or "")[:32],
                "target": str(item.get("target") or "")[:64],
            })
    combined.sort(key=lambda x: str(x.get("ts") or ""), reverse=True)
    return combined[:MAX_LAST_INTERACTIONS]


def _merge_memos(memos: Sequence[str]) -> str:
    uniq: List[str] = []
    for m in memos:
        clean = _CTRL_CHARS_RE.sub("", str(sanitize_surrogates(str(m or "")))).strip()
        if clean and clean not in uniq:
            uniq.append(clean)
    return "；".join(uniq)[:MAX_AGENT_MEMO_CHARS]


def _has_id_conflict(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    if bool(a.get("is_group")) != bool(b.get("is_group")):
        return True
    for key in _STRONG_ALIAS_KINDS:
        va, vb = str(a.get(key) or ""), str(b.get(key) or "")
        if va and vb and va != vb:
            return True
    return False


def _upsert_in_tx(
    con: sqlite3.Connection,
    *,
    uid: str = "",
    sec_uid: str = "",
    conv_id: str = "",
    conv_short_id: str = "",
    nickname: str = "",
    is_group: bool = False,
    relation: str = "",
    user_key: str = "",
    allow_relation_downgrade: bool = False,
    now_iso: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    c_ukey = _clean_id(user_key, 120)
    if c_ukey.startswith("@"):
        c_ukey = c_ukey[1:].strip()
    eff_is_group = bool(is_group or c_ukey.startswith("g:"))
    c_uid = "" if eff_is_group else _clean_id(uid, 64)
    c_sec = "" if eff_is_group else _clean_id(sec_uid, 160)
    c_cid = _clean_id(conv_id, 120)
    c_csid = _clean_id(conv_short_id, 64)
    c_nick = _clean_nickname(nickname)

    if not any((c_uid, c_sec, c_cid, c_csid, c_ukey)):
        return None

    matched_keys: List[str] = []
    if c_ukey:
        hit = _fetch_profile(con, c_ukey)
        if hit is not None:
            matched_keys.append(hit["user_key"])

    for kind, val in (("uid", c_uid), ("sec_uid", c_sec), ("conv_id", c_cid), ("conv_short_id", c_csid)):
        if not val:
            continue
        rows = con.execute(
            "SELECT user_key FROM user_aliases WHERE alias_kind = ? AND alias_val = ?",
            (kind, val),
        ).fetchall()
        for r in rows:
            k = str(r["user_key"])
            if k not in matched_keys:
                matched_keys.append(k)

    profiles: List[Dict[str, Any]] = []
    for k in matched_keys:
        p = _fetch_profile(con, k)
        if p is not None and not any(ex["user_key"] == p["user_key"] for ex in profiles):
            profiles.append(p)

    now = now_iso or _utc_now_iso()

    # Fail-closed conflict guard: if ANY matched entity conflicts with incoming strong IDs or
    # entity kind (or pairwise among matched entities), abort without mutating or inserting!
    incoming_probe = {
        "uid": c_uid,
        "sec_uid": c_sec,
        "conv_id": c_cid,
        "conv_short_id": c_csid,
        "is_group": eff_is_group,
    }
    for i, p in enumerate(profiles):
        if _has_id_conflict(p, incoming_probe):
            _warn("upsert_conflict", ValueError(f"refuse conflicting upsert against {p['user_key']}"))
            return None
        for other in profiles[i + 1 :]:
            if _has_id_conflict(p, other):
                _warn("upsert_conflict", ValueError(f"refuse conflicting merge {p['user_key']} vs {other['user_key']}"))
                return None

    compatible = profiles

    if not compatible:
        new_key = _derive_user_key(c_uid, c_sec, c_cid, c_csid, eff_is_group)
        if not new_key:
            return None
        eff_rel = _merge_relation((), relation, eff_is_group)
        prof = {
            "user_key": new_key,
            "uid": c_uid,
            "sec_uid": c_sec,
            "conv_id": c_cid,
            "conv_short_id": c_csid,
            "nickname": c_nick,
            "prev_nicknames": [],
            "relation": eff_rel,
            "is_group": new_key.startswith("g:"),
            "interact_count": 0,
            "last_interactions": [],
            "agent_memo": "",
            "first_seen_at": now,
            "updated_at": now,
        }
        con.execute(
            "INSERT INTO user_profiles("
            "user_key, uid, sec_uid, conv_id, conv_short_id, nickname, prev_nicknames_json, "
            "relation, interact_count, last_interactions_json, agent_memo, first_seen_at, updated_at"
            ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                prof["user_key"], prof["uid"], prof["sec_uid"], prof["conv_id"], prof["conv_short_id"],
                prof["nickname"], "[]", prof["relation"], 0, "[]", "", now, now,
            ),
        )
        _sync_profile_aliases(con, prof)
        return prof

    # Deterministic survivor ordering: prefer u:<uid> > non-empty memo > higher relation > earliest seen
    compatible.sort(
        key=lambda p: (
            0 if p["user_key"].startswith("u:") else 1,
            0 if p["agent_memo"] else 1,
            -_USER_RELATION_RANK.get(p["relation"], 0),
            p["first_seen_at"] or "~",
            p["user_key"],
        )
    )
    survivor = compatible[0]
    victims = compatible[1:]

    final_is_group = bool(eff_is_group or survivor["is_group"])
    final_uid = "" if final_is_group else (c_uid or survivor["uid"] or next((v["uid"] for v in victims if v["uid"]), ""))
    final_sec = "" if final_is_group else (c_sec or survivor["sec_uid"] or next((v["sec_uid"] for v in victims if v["sec_uid"]), ""))
    final_cid = c_cid or survivor["conv_id"] or next((v["conv_id"] for v in victims if v["conv_id"]), "")
    final_csid = c_csid or survivor["conv_short_id"] or next((v["conv_short_id"] for v in victims if v["conv_short_id"]), "")

    # Promote s:/c: key to canonical u:<uid> once numeric uid is known, preserving key_redirect tombstone.
    final_key = survivor["user_key"]
    if not final_is_group and final_uid and not final_key.startswith("u:"):
        cand_key = f"u:{final_uid}"
        if con.execute("SELECT 1 FROM user_profiles WHERE user_key = ?", (cand_key,)).fetchone() is None:
            final_key = cand_key

    final_nick = c_nick or survivor["nickname"] or next((v["nickname"] for v in victims if v["nickname"]), "")
    prev_candidates: List[str] = []
    if c_nick and survivor["nickname"] and normalize_alias_name(c_nick) != normalize_alias_name(survivor["nickname"]):
        prev_candidates.append(survivor["nickname"])
    for v in victims:
        if v["nickname"]:
            prev_candidates.append(v["nickname"])
    prev_candidates.extend(survivor["prev_nicknames"])
    for v in victims:
        prev_candidates.extend(v["prev_nicknames"])
    final_prevs = _merge_prev_nicknames(final_nick, prev_candidates)

    existing_rels = [p["relation"] for p in compatible]
    if allow_relation_downgrade and not final_is_group and relation == "known" and "whitelist" not in existing_rels:
        final_rel = "known"
    else:
        final_rel = _merge_relation(existing_rels, relation, final_is_group)
    final_count = sum(int(p["interact_count"] or 0) for p in compatible)
    final_interactions = _merge_interactions([p["last_interactions"] for p in compatible])
    final_memo = _merge_memos([p["agent_memo"] for p in compatible])
    seen_times = [p["first_seen_at"] for p in compatible if p["first_seen_at"]]
    final_first_seen = min(seen_times) if seen_times else now

    retired_keys = [p["user_key"] for p in compatible if p["user_key"] != final_key]
    for rk in retired_keys:
        con.execute("DELETE FROM user_profiles WHERE user_key = ?", (rk,))
        # Flatten any existing redirects pointing to rk so redirect depth stays 1 (strict O(1)).
        con.execute(
            "UPDATE OR IGNORE user_aliases SET user_key = ? WHERE alias_kind = 'key_redirect' AND user_key = ?",
            (final_key, rk),
        )
        con.execute("DELETE FROM user_aliases WHERE user_key = ?", (rk,))
        con.execute(
            "INSERT OR IGNORE INTO user_aliases(alias_kind, alias_val, user_key) VALUES('key_redirect', ?, ?)",
            (rk, final_key),
        )

    prof = {
        "user_key": final_key,
        "uid": final_uid,
        "sec_uid": final_sec,
        "conv_id": final_cid,
        "conv_short_id": final_csid,
        "nickname": final_nick,
        "prev_nicknames": final_prevs,
        "relation": final_rel,
        "is_group": final_key.startswith("g:"),
        "interact_count": final_count,
        "last_interactions": final_interactions,
        "agent_memo": final_memo,
        "first_seen_at": final_first_seen,
        "updated_at": now,
    }
    con.execute(
        "INSERT INTO user_profiles("
        "user_key, uid, sec_uid, conv_id, conv_short_id, nickname, prev_nicknames_json, "
        "relation, interact_count, last_interactions_json, agent_memo, first_seen_at, updated_at"
        ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(user_key) DO UPDATE SET "
        "uid=excluded.uid, sec_uid=excluded.sec_uid, conv_id=excluded.conv_id, "
        "conv_short_id=excluded.conv_short_id, nickname=excluded.nickname, "
        "prev_nicknames_json=excluded.prev_nicknames_json, relation=excluded.relation, "
        "interact_count=excluded.interact_count, last_interactions_json=excluded.last_interactions_json, "
        "agent_memo=excluded.agent_memo, first_seen_at=excluded.first_seen_at, updated_at=excluded.updated_at",
        (
            prof["user_key"], prof["uid"], prof["sec_uid"], prof["conv_id"], prof["conv_short_id"],
            prof["nickname"], json.dumps(final_prevs, ensure_ascii=False), prof["relation"],
            prof["interact_count"], json.dumps(final_interactions, ensure_ascii=False),
            prof["agent_memo"], prof["first_seen_at"], prof["updated_at"],
        ),
    )
    _sync_profile_aliases(con, prof)
    return prof


def upsert_user(
    *,
    uid: str = "",
    sec_uid: str = "",
    conv_id: str = "",
    conv_short_id: str = "",
    nickname: str = "",
    is_group: bool = False,
    relation: str = "",
    user_key: str = "",
    db_path: Optional[Union[Path, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Atomically upsert/merge a user or group entity into state.db (no-op without strong ID)."""
    try:
        with _write_tx(db_path) as con:
            return _upsert_in_tx(
                con,
                uid=uid,
                sec_uid=sec_uid,
                conv_id=conv_id,
                conv_short_id=conv_short_id,
                nickname=nickname,
                is_group=is_group,
                relation=relation,
                user_key=user_key,
            )
    except Exception as exc:
        _warn("upsert_user", exc)
        return None


def record_interaction(
    *,
    act: str,
    target: str = "",
    ts: Optional[str] = None,
    dedupe_within_recent: bool = True,
    uid: str = "",
    sec_uid: str = "",
    conv_id: str = "",
    conv_short_id: str = "",
    nickname: str = "",
    is_group: bool = False,
    relation: str = "",
    user_key: str = "",
    allow_relation_downgrade: bool = False,
    db_path: Optional[Union[Path, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Upsert entity and prepend a compact interaction pointer (ring buffer of 5, optional dedupe)."""
    clean_act = str(sanitize_surrogates(str(act or ""))).strip()[:32]
    clean_target = str(sanitize_surrogates(str(target or ""))).strip()[:64]
    if not clean_act:
        return None
    now = ts or _utc_now_iso()
    try:
        with _write_tx(db_path) as con:
            prof = _upsert_in_tx(
                con,
                uid=uid,
                sec_uid=sec_uid,
                conv_id=conv_id,
                conv_short_id=conv_short_id,
                nickname=nickname,
                is_group=is_group,
                relation=relation,
                user_key=user_key,
                allow_relation_downgrade=allow_relation_downgrade,
                now_iso=now,
            )
            if prof is None:
                return None
            recent = list(prof["last_interactions"])
            is_dup = bool(
                dedupe_within_recent
                and clean_target
                and any(it.get("act") == clean_act and it.get("target") == clean_target for it in recent)
            )
            if is_dup:
                return prof
            entry = {"ts": now, "act": clean_act, "target": clean_target}
            new_recent = [entry, *recent][:MAX_LAST_INTERACTIONS]
            new_count = int(prof["interact_count"] or 0) + 1
            con.execute(
                "UPDATE user_profiles SET interact_count = ?, last_interactions_json = ?, updated_at = ? "
                "WHERE user_key = ?",
                (new_count, json.dumps(new_recent, ensure_ascii=False), now, prof["user_key"]),
            )
            prof["interact_count"] = new_count
            prof["last_interactions"] = new_recent
            prof["updated_at"] = now
            return prof
    except Exception as exc:
        _warn("record_interaction", exc)
        return None


def _lookup_alias_keys(
    con: sqlite3.Connection,
    kinds: Sequence[str],
    val: str,
) -> List[str]:
    if not val or not kinds:
        return []
    ph = ",".join("?" for _ in kinds)
    rows = con.execute(
        f"SELECT DISTINCT user_key FROM user_aliases WHERE alias_kind IN ({ph}) AND alias_val = ?",
        (*kinds, val),
    ).fetchall()
    return [str(r["user_key"]) for r in rows]


def _resolve_in_conn(con: sqlite3.Connection, query: str) -> Dict[str, Any]:
    raw = str(sanitize_surrogates(str(query or ""))).strip()
    if not raw:
        return {"ok": False, "found": False, "ambiguous": False, "matched_via": "empty_query", "profile": None, "candidates": []}

    # 1. Explicit @<user_key> (only canonical u:/s:/g:/c: prefixes) or bare canonical prefix key
    explicit_at_key = is_explicit_user_key(raw)
    explicit_key = raw[1:].strip() if explicit_at_key else raw
    if explicit_at_key or explicit_key.startswith(("u:", "s:", "g:", "c:")):
        prof = _fetch_profile(con, explicit_key)
        if prof is not None:
            return {"ok": True, "found": True, "ambiguous": False, "matched_via": "user_key", "profile": prof, "candidates": [prof]}
        if explicit_at_key:
            return {"ok": False, "found": False, "ambiguous": False, "matched_via": "user_key_not_found", "profile": None, "candidates": []}

    # 2. Strong IDs (O(1) exact index lookup)
    strong_order: List[str] = []
    if raw.startswith("MS4wLjAB"):
        strong_order = ["sec_uid"]
    elif ":" in raw:
        strong_order = ["conv_id"]
    elif raw.isdigit():
        strong_order = ["uid", "conv_short_id", "conv_id"]
    else:
        strong_order = ["sec_uid", "conv_id", "uid", "conv_short_id"]

    for kind in strong_order:
        keys = _lookup_alias_keys(con, (kind,), raw)
        if keys:
            profs = [p for k in keys if (p := _fetch_profile(con, k)) is not None]
            if len(profs) == 1:
                return {"ok": True, "found": True, "ambiguous": False, "matched_via": kind, "profile": profs[0], "candidates": profs}
            if len(profs) > 1:
                return {"ok": False, "found": False, "ambiguous": True, "matched_via": kind, "profile": None, "candidates": profs}

    # 3. Current or previous display nickname (fail-closed on duplicate names across distinct entities)
    norm = normalize_alias_name(raw)
    if not norm:
        return {"ok": False, "found": False, "ambiguous": False, "matched_via": "not_found", "profile": None, "candidates": []}

    nick_keys = _lookup_alias_keys(con, ("nick",), norm)
    prev_keys = _lookup_alias_keys(con, ("prev_nick",), norm)
    all_keys: List[str] = []
    for k in (*nick_keys, *prev_keys):
        if k not in all_keys:
            all_keys.append(k)
    profs = [p for k in all_keys if (p := _fetch_profile(con, k)) is not None]
    uniq_profs: List[Dict[str, Any]] = []
    seen_uk = set()
    for p in profs:
        if p["user_key"] not in seen_uk:
            seen_uk.add(p["user_key"])
            uniq_profs.append(p)

    if len(uniq_profs) == 1:
        via = "nick" if uniq_profs[0]["user_key"] in nick_keys else "prev_nick"
        return {"ok": True, "found": True, "ambiguous": False, "matched_via": via, "profile": uniq_profs[0], "candidates": uniq_profs}
    if len(uniq_profs) > 1:
        return {"ok": False, "found": False, "ambiguous": True, "matched_via": "ambiguous_nickname", "profile": None, "candidates": uniq_profs}
    return {"ok": False, "found": False, "ambiguous": False, "matched_via": "not_found", "profile": None, "candidates": []}


def resolve_user(query: str, db_path: Optional[Union[Path, str]] = None) -> Dict[str, Any]:
    """Read-only O(1) lookup by @user_key / user_key / uid / sec_uid / conv_id / nickname / prev_nickname."""
    try:
        with _read_conn(db_path) as con:
            if con is None:
                return {"ok": False, "found": False, "ambiguous": False, "matched_via": "db_missing", "profile": None, "candidates": []}
            return _resolve_in_conn(con, query)
    except sqlite3.OperationalError:
        return {"ok": False, "found": False, "ambiguous": False, "matched_via": "table_missing", "profile": None, "candidates": []}
    except Exception as exc:
        _warn("resolve_user", exc)
        return {"ok": False, "found": False, "ambiguous": False, "matched_via": "error", "profile": None, "candidates": []}


def lookup_user(
    *,
    uid: str = "",
    sec_uid: str = "",
    conv_id: str = "",
    conv_short_id: str = "",
    user_key: str = "",
    db_path: Optional[Union[Path, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Fast read-only O(1) lookup by strong IDs (never writes to DB)."""
    try:
        with _read_conn(db_path) as con:
            if con is None:
                return None
            if user_key:
                uk = user_key[1:].strip() if user_key.startswith("@") else user_key.strip()
                p = _fetch_profile(con, uk)
                if p is not None:
                    return p
            for kind, raw in (("uid", uid), ("sec_uid", sec_uid), ("conv_id", conv_id), ("conv_short_id", conv_short_id)):
                val = _clean_id(raw, 160)
                if not val:
                    continue
                keys = _lookup_alias_keys(con, (kind,), val)
                if len(keys) == 1:
                    p = _fetch_profile(con, keys[0])
                    if p is not None:
                        return p
            return None
    except sqlite3.OperationalError:
        return None
    except Exception as exc:
        _warn("lookup_user", exc)
        return None


def format_user_ctx(profile: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Compact inline user_ctx dict; external nicknames stay strictly separate from agent_memo."""
    if not isinstance(profile, dict) or not profile.get("user_key"):
        return None
    ctx: Dict[str, Any] = {
        "user_key": profile["user_key"],
        "relation": profile.get("relation") or "known",
        "interact_count": int(profile.get("interact_count") or 0),
    }
    if profile.get("uid"):
        ctx["uid"] = profile["uid"]
    if profile.get("sec_uid"):
        ctx["sec_uid"] = profile["sec_uid"]
    if profile.get("conv_id"):
        ctx["conv_id"] = profile["conv_id"]
    if profile.get("nickname"):
        ctx["nickname"] = profile["nickname"]
    prevs = list(profile.get("prev_nicknames") or [])
    if prevs:
        ctx["prev_nicknames"] = prevs
    if profile.get("last_interactions"):
        ctx["last_interactions"] = list(profile["last_interactions"])
    if profile.get("agent_memo"):
        ctx["agent_memo"] = profile["agent_memo"]
    if profile.get("is_group"):
        ctx["is_group"] = True
    return ctx


def lookup_user_ctx(
    *,
    uid: str = "",
    sec_uid: str = "",
    conv_id: str = "",
    conv_short_id: str = "",
    user_key: str = "",
    db_path: Optional[Union[Path, str]] = None,
) -> Optional[Dict[str, Any]]:
    return format_user_ctx(
        lookup_user(
            uid=uid,
            sec_uid=sec_uid,
            conv_id=conv_id,
            conv_short_id=conv_short_id,
            user_key=user_key,
            db_path=db_path,
        )
    )


def resolve_chat_target(
    raw_target: str,
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """
    Resolve a chat/share target (current name, previous nickname, or @<user_key>) to its latest
    canonical display name and strong conversation_id when uniquely bound in user_index.
    """
    raw = str(sanitize_surrogates(str(raw_target or ""))).strip()
    base: Dict[str, Any] = {
        "input": raw,
        "canonical_name": raw,
        "conversation_id": "",
        "conv_short_id": "",
        "user_key": "",
        "uid": "",
        "sec_uid": "",
        "is_group": False,
        "resolved": False,
        "renamed": False,
        "matched_via": "direct",
        "ambiguous": False,
        "candidates": [],
        "profile": None,
    }
    if not raw:
        return base

    res = resolve_user(raw, db_path=db_path)
    if res.get("ambiguous"):
        base["ambiguous"] = True
        base["matched_via"] = "ambiguous"
        base["candidates"] = [
            {"user_key": c["user_key"], "nickname": c["nickname"], "relation": c["relation"]}
            for c in (res.get("candidates") or [])
        ]
        return base

    if not res.get("found") or not isinstance(res.get("profile"), dict):
        if is_explicit_user_key(raw):
            base["matched_via"] = "user_key_not_found"
        return base

    prof = res["profile"]
    if not _has_strong_id(prof):
        return base

    canonical = prof["nickname"] or raw
    renamed = bool(
        not is_explicit_user_key(raw)
        and prof["nickname"]
        and normalize_alias_name(prof["nickname"]) != normalize_alias_name(raw)
    )
    base.update({
        "canonical_name": canonical,
        "conversation_id": prof["conv_id"],
        "conv_short_id": prof["conv_short_id"],
        "user_key": prof["user_key"],
        "uid": prof["uid"],
        "sec_uid": prof["sec_uid"],
        "is_group": bool(prof["is_group"]),
        "resolved": True,
        "renamed": renamed,
        "matched_via": str(res.get("matched_via") or "nick"),
        "profile": prof,
    })
    return base


def can_claim_whitelist_by_name(
    name: str,
    *,
    existing_prof: Optional[Dict[str, Any]] = None,
    is_group: bool = False,
    is_stranger: bool = False,
    allowed_names: Sequence[str] = (),
    db_path: Optional[Union[Path, str]] = None,
) -> bool:
    """
    Anti-spoofing guard for check-inbox / read-chat admission & whitelist promotion:
      - Strangers (`is_stranger=True`) NEVER claim whitelist via display name (only via existing strong-ID binding).
      - Newcomers / non-whitelisted entities NEVER hijack a display name already owned by another entity in user_index.
    """
    allowed_exact = {str(a) for a in allowed_names if a and str(a) != "*"}
    allowed_norm = {normalize_alias_name(a) for a in allowed_exact if normalize_alias_name(a)}
    if not allowed_exact:
        return False

    def _matches_wl(cand: str) -> bool:
        if not cand:
            return False
        return cand in allowed_exact or normalize_alias_name(cand) in allowed_norm

    if is_stranger:
        if existing_prof is None:
            return False
        if _matches_wl(f"@{existing_prof['user_key']}") or _matches_wl(existing_prof["user_key"]):
            return True
        return bool(
            existing_prof.get("relation") == "whitelist"
            and any(_matches_wl(c) for c in (existing_prof.get("nickname") or "", *(existing_prof.get("prev_nicknames") or ())))
        )

    if existing_prof is not None:
        if _matches_wl(f"@{existing_prof['user_key']}") or _matches_wl(existing_prof["user_key"]):
            return True
        if existing_prof.get("relation") == "whitelist" or existing_prof.get("is_group"):
            if any(_matches_wl(c) for c in (existing_prof.get("nickname") or "", *(existing_prof.get("prev_nicknames") or ()))):
                return True

    clean_name = _clean_nickname(name)
    if not clean_name or not _matches_wl(clean_name):
        return False

    # Verify no OTHER indexed entity already owns this whitelisted display name
    norm = normalize_alias_name(clean_name)
    self_key = existing_prof["user_key"] if existing_prof is not None else ""
    try:
        with _read_conn(db_path) as con:
            if con is not None:
                owners = _lookup_alias_keys(con, ("nick", "prev_nick"), norm)
                other_owners = [k for k in owners if k != self_key]
                if other_owners:
                    return False
    except sqlite3.OperationalError:
        pass
    except Exception:
        return False
    return True


def resolve_whitelist_alias(
    recipient: str,
    allowed_names: Sequence[str],
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """
    Fail-closed whitelist alias resolver for renamed contacts/groups and @<user_key> inputs.
    Anti-spoofing invariants:
      1. Explicit @<user_key>/<user_key> in allowed_chats passes directly.
      2. Display-name matching against allowed_chats requires trusted whitelist binding
         (`relation == 'whitelist'` for personal users; legitimately admitted `g:` for groups),
         preventing random `known` users from notifications from hijacking a whitelisted name via
         `@u:<uid>` or rename laundering.
      3. Rejects if another trusted entity also claims the matched whitelist display name.
    """
    raw = str(sanitize_surrogates(str(recipient or ""))).strip()
    if not raw or not allowed_names:
        return {"allowed": False, "ambiguous": False, "reason": "not_in_whitelist"}

    try:
        with _read_conn(db_path) as con:
            if con is None:
                return {"allowed": False, "ambiguous": False, "reason": "not_in_whitelist"}
            res = _resolve_in_conn(con, raw)
            if res.get("ambiguous"):
                return {
                    "allowed": False,
                    "ambiguous": True,
                    "reason": "ambiguous_nickname_refused",
                    "candidates": [
                        {"user_key": c["user_key"], "nickname": c["nickname"], "relation": c["relation"]}
                        for c in (res.get("candidates") or [])
                    ],
                }
            if not res.get("found") or not isinstance(res.get("profile"), dict):
                return {"allowed": False, "ambiguous": False, "reason": "not_in_whitelist"}

            prof = res["profile"]
            if not _has_strong_id(prof):
                return {"allowed": False, "ambiguous": False, "reason": "no_strong_id_binding"}

            allowed_by_exact = {str(a): str(a) for a in allowed_names if a}
            allowed_by_norm = {normalize_alias_name(a): str(a) for a in allowed_names if normalize_alias_name(a)}

            def _find_wl(cand: str) -> Optional[str]:
                if not cand:
                    return None
                if cand in allowed_by_exact:
                    return allowed_by_exact[cand]
                nc = normalize_alias_name(cand)
                return allowed_by_norm.get(nc) if nc else None

            # 1. Explicit key entry in allowed_chats always trusted directly
            for cand in (f"@{prof['user_key']}", prof["user_key"]):
                matched = _find_wl(cand)
                if matched is not None:
                    return {
                        "allowed": True,
                        "ambiguous": False,
                        "matched_entry": matched,
                        "matched_via": "user_index_key",
                        "user_key": prof["user_key"],
                        "canonical_name": prof["nickname"] or matched,
                        "conversation_id": prof["conv_id"],
                        "uid": prof["uid"],
                        "sec_uid": prof["sec_uid"],
                        "is_group": bool(prof["is_group"]),
                        "reason": "user_index_key",
                    }

            # 2. Display-name alias match requires trusted whitelist/group entity!
            if not prof["is_group"] and prof.get("relation") != "whitelist":
                return {"allowed": False, "ambiguous": False, "reason": "not_whitelisted_entity"}

            explicit_key_query = is_explicit_user_key(raw)
            for cand, via in (
                (prof["nickname"], "user_index_nickname"),
                *((prev, "user_index_prev_nickname") for prev in (prof.get("prev_nicknames") or ())),
            ):
                matched = _find_wl(cand)
                if matched is None:
                    continue
                # Verify matched display name is not contested by another entity (or another trusted entity on @key)
                mnorm = normalize_alias_name(matched)
                owner_keys = [k for k in _lookup_alias_keys(con, ("nick", "prev_nick"), mnorm) if k != prof["user_key"]]
                contested: List[Dict[str, Any]] = []
                for ok_key in owner_keys:
                    op = _fetch_profile(con, ok_key)
                    if op is None:
                        continue
                    if explicit_key_query:
                        # Explicit @<user_key> is safe unless ANOTHER trusted whitelist/group entity also claims matched
                        if op["is_group"] or op.get("relation") == "whitelist":
                            contested.append(op)
                    else:
                        contested.append(op)
                if contested:
                    return {
                        "allowed": False,
                        "ambiguous": True,
                        "reason": "ambiguous_whitelist_entry_refused",
                        "candidates": [
                            {"user_key": c["user_key"], "nickname": c["nickname"], "relation": c["relation"]}
                            for c in (prof, *contested)
                        ],
                    }
                return {
                    "allowed": True,
                    "ambiguous": False,
                    "matched_entry": matched,
                    "matched_via": via,
                    "user_key": prof["user_key"],
                    "canonical_name": prof["nickname"] or matched,
                    "conversation_id": prof["conv_id"],
                    "uid": prof["uid"],
                    "sec_uid": prof["sec_uid"],
                    "is_group": bool(prof["is_group"]),
                    "reason": via,
                }
            return {"allowed": False, "ambiguous": False, "reason": "not_in_whitelist"}
    except sqlite3.OperationalError:
        return {"allowed": False, "ambiguous": False, "reason": "not_in_whitelist"}
    except Exception as exc:
        _warn("resolve_whitelist_alias", exc)
        return {"allowed": False, "ambiguous": False, "reason": "not_in_whitelist"}


def set_memo(
    query: str,
    memo: str,
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Set or clear an agent_memo (<= 120 chars) for an existing uniquely resolved user."""
    clean_memo = _CTRL_CHARS_RE.sub("", str(sanitize_surrogates(str(memo or "")))).strip()
    if len(clean_memo) > MAX_AGENT_MEMO_CHARS:
        return {
            "ok": False,
            "error": f"memo_too_long:{len(clean_memo)}>{MAX_AGENT_MEMO_CHARS}",
            "max_chars": MAX_AGENT_MEMO_CHARS,
        }
    resolved = db._resolve_db_path(db_path)
    if str(resolved) != ":memory:" and not resolved.exists():
        return {"ok": False, "error": "user_not_found", "query": query}
    try:
        with _write_tx(resolved) as con:
            res = _resolve_in_conn(con, query)
            if res.get("ambiguous"):
                return {
                    "ok": False,
                    "error": "ambiguous_user",
                    "query": query,
                    "candidates": [format_user_ctx(c) for c in (res.get("candidates") or [])],
                }
            if not res.get("found") or not res.get("profile"):
                return {"ok": False, "error": "user_not_found", "query": query}
            prof = res["profile"]
            now = _utc_now_iso()
            con.execute(
                "UPDATE user_profiles SET agent_memo = ?, updated_at = ? WHERE user_key = ?",
                (clean_memo, now, prof["user_key"]),
            )
            con.execute(
                "INSERT INTO events(level, action, detail) VALUES('INFO', 'user_memo', ?)",
                (f"user_key={prof['user_key']} chars={len(clean_memo)}",),
            )
            prof["agent_memo"] = clean_memo
            prof["updated_at"] = now
            return {"ok": True, "action": "memo", "user": prof}
    except sqlite3.OperationalError as exc:
        _warn("set_memo", exc)
        return {"ok": False, "error": "user_index_db_error", "detail": str(exc)[:160]}


def list_users(
    *,
    relation: str = "",
    limit: int = 50,
    db_path: Optional[Union[Path, str]] = None,
) -> List[Dict[str, Any]]:
    """Read-only listing of indexed users ordered by updated_at DESC."""
    lim = max(1, min(200, int(limit or 50)))
    rel = str(relation or "").strip().lower()
    try:
        with _read_conn(db_path) as con:
            if con is None:
                return []
            if rel:
                rows = con.execute(
                    "SELECT * FROM user_profiles WHERE relation = ? ORDER BY updated_at DESC, user_key ASC LIMIT ?",
                    (rel, lim),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT * FROM user_profiles ORDER BY updated_at DESC, user_key ASC LIMIT ?",
                    (lim,),
                ).fetchall()
            return [_row_to_profile(r) for r in rows]
    except sqlite3.OperationalError:
        return []
    except Exception as exc:
        _warn("list_users", exc)
        return []


def forget_user(
    query: str,
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Permanently delete a user profile and all its aliases (including key_redirects)."""
    resolved = db._resolve_db_path(db_path)
    if str(resolved) != ":memory:" and not resolved.exists():
        return {"ok": False, "error": "user_not_found", "query": query}
    try:
        with _write_tx(resolved) as con:
            res = _resolve_in_conn(con, query)
            if res.get("ambiguous"):
                return {
                    "ok": False,
                    "error": "ambiguous_user",
                    "query": query,
                    "candidates": [format_user_ctx(c) for c in (res.get("candidates") or [])],
                }
            if not res.get("found") or not res.get("profile"):
                return {"ok": False, "error": "user_not_found", "query": query}
            prof = res["profile"]
            ukey = prof["user_key"]
            con.execute("DELETE FROM user_aliases WHERE user_key = ?", (ukey,))
            con.execute("DELETE FROM user_profiles WHERE user_key = ?", (ukey,))
            con.execute(
                "INSERT INTO events(level, action, detail) VALUES('INFO', 'user_forget', ?)",
                (f"user_key={ukey}",),
            )
            return {"ok": True, "action": "forget", "forgotten": True, "user_key": ukey}
    except sqlite3.OperationalError as exc:
        _warn("forget_user", exc)
        return {"ok": False, "error": "user_index_db_error", "detail": str(exc)[:160]}


def promote_whitelisted_user(
    chat_name: str,
    db_path: Optional[Union[Path, str]] = None,
) -> Optional[Dict[str, Any]]:
    """If chat_name uniquely matches an already-indexed personal user, upgrade its relation to whitelist."""
    try:
        with _write_tx(db_path) as con:
            res = _resolve_in_conn(con, chat_name)
            if not res.get("found") or not res.get("profile"):
                return None
            prof = res["profile"]
            if prof["is_group"] or prof["relation"] == "whitelist":
                return prof
            now = _utc_now_iso()
            con.execute(
                "UPDATE user_profiles SET relation = 'whitelist', updated_at = ? WHERE user_key = ?",
                (now, prof["user_key"]),
            )
            prof["relation"] = "whitelist"
            prof["updated_at"] = now
            return prof
    except Exception:
        return None


__all__ = [
    "MAX_PREV_NICKNAMES",
    "MAX_LAST_INTERACTIONS",
    "MAX_AGENT_MEMO_CHARS",
    "VALID_RELATIONS",
    "normalize_alias_name",
    "is_explicit_user_key",
    "can_claim_whitelist_by_name",
    "upsert_user",
    "record_interaction",
    "resolve_user",
    "lookup_user",
    "format_user_ctx",
    "lookup_user_ctx",
    "resolve_chat_target",
    "resolve_whitelist_alias",
    "set_memo",
    "list_users",
    "forget_user",
    "promote_whitelisted_user",
]
