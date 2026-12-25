#!/usr/bin/env python3
"""
douyin_bot.runtime.ledger — SQLite 5-state idempotency ledger (`douyin_actions`).

States:
  - PENDING            : Planned, not yet dispatched; may claim -> SENDING
  - SENDING            : Dispatch in-flight or interrupted; MUST NOT resend without read-only audit
  - CONFIRMED          : Confirmed applied (with optional cid/receipt); MUST NOT resend
  - UNKNOWN_NEED_AUDIT : Outcome uncertain; MUST NOT auto-retry without explicit read-only audit
  - FAILED_DEFINITE    : Confirmed absent/rejected; may retry up to max_attempts

Task-ID policy (v2.1 Decision #5):
  - Explicit `--task-id` provides strict cross-retry idempotency.
  - Omitted `--task-id` (manual CLI) resolves to `auto_<uuid4_hex[:12]>` for single-run
    5-state audit trail & fuse accounting (NO minute_bucket hashing!).
"""
from __future__ import annotations

import argparse
import contextlib
import json
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from . import config, db
from .io_contract import EXIT_FAILED_DEFINITE, EXIT_OK, EXIT_UNKNOWN_AUDIT, sanitize_surrogates

DEFAULT_DB: Path = config.STATE_DB

STATUS_PENDING = "PENDING"
STATUS_SENDING = "SENDING"
STATUS_CONFIRMED = "CONFIRMED"
STATUS_FAILED_DEFINITE = "FAILED_DEFINITE"
STATUS_UNKNOWN_NEED_AUDIT = "UNKNOWN_NEED_AUDIT"

VALID_STATUSES = frozenset({
    STATUS_PENDING,
    STATUS_SENDING,
    STATUS_CONFIRMED,
    STATUS_FAILED_DEFINITE,
    STATUS_UNKNOWN_NEED_AUDIT,
})

BLOCK_SEND_STATUSES = frozenset({
    STATUS_SENDING,
    STATUS_CONFIRMED,
    STATUS_UNKNOWN_NEED_AUDIT,
})

PENDING_AUDIT_STATUSES = frozenset({
    STATUS_SENDING,
    STATUS_UNKNOWN_NEED_AUDIT,
})

RESOLVABLE_TARGET_STATUSES = frozenset({
    STATUS_CONFIRMED,
    STATUS_FAILED_DEFINITE,
})

AUTO_TASK_ID_PREFIX = "auto_"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS douyin_actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  aweme_id TEXT NOT NULL,
  action_type TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'PENDING' CHECK (
    status IN ('PENDING', 'SENDING', 'CONFIRMED', 'FAILED_DEFINITE', 'UNKNOWN_NEED_AUDIT')
  ),
  cid TEXT DEFAULT NULL,
  detail TEXT DEFAULT '',
  attempt_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(task_id, aweme_id, action_type)
);
CREATE INDEX IF NOT EXISTS idx_douyin_actions_status ON douyin_actions(status);
CREATE INDEX IF NOT EXISTS idx_douyin_actions_aweme ON douyin_actions(aweme_id, action_type);
"""


def resolve_task_id(task_id: Optional[str] = None) -> Tuple[str, bool]:
    """
    Resolve task_id per v2.1 policy (no minute_bucket):
      - Non-empty explicit task_id -> (cleaned_id, False)
      - Empty/None -> (f'auto_{uuid4_hex[:12]}', True)
    """
    cleaned = str(task_id or "").strip()
    if cleaned:
        return cleaned, False
    return f"{AUTO_TASK_ID_PREFIX}{uuid.uuid4().hex[:12]}", True


def evaluate_ledger_precheck(
    existing_row: Optional[Dict[str, Any]],
    *,
    audit_retry: bool = False,
    max_attempts: int = 2,
) -> Dict[str, Any]:
    """Pure 5-state pre-flight decision for WriteWorkflowRunner & feature runners."""
    if not existing_row:
        return {
            "decision": "proceed",
            "status": None,
            "attempt_count": 0,
            "cid": None,
            "exit_code": EXIT_OK,
            "reason": "no_existing_row",
        }
    status = str(existing_row.get("status") or "")
    attempts = int(existing_row.get("attempt_count") or 0)
    cid = existing_row.get("cid")

    if status == STATUS_CONFIRMED:
        return {
            "decision": "skip_confirmed",
            "status": status,
            "attempt_count": attempts,
            "cid": cid,
            "exit_code": EXIT_OK,
            "reason": "already_confirmed",
        }
    if status in (STATUS_SENDING, STATUS_UNKNOWN_NEED_AUDIT):
        if audit_retry:
            return {
                "decision": "audit_required",
                "status": status,
                "attempt_count": attempts,
                "cid": cid,
                "exit_code": EXIT_OK,
                "reason": f"audit_retry_for_{status}",
            }
        return {
            "decision": "block_audit",
            "status": status,
            "attempt_count": attempts,
            "cid": cid,
            "exit_code": EXIT_UNKNOWN_AUDIT,
            "reason": f"blocked_by_{status}",
        }
    if status == STATUS_FAILED_DEFINITE:
        if attempts >= max_attempts:
            return {
                "decision": "block_max_attempts",
                "status": status,
                "attempt_count": attempts,
                "cid": cid,
                "exit_code": EXIT_FAILED_DEFINITE,
                "reason": f"max_attempts_reached:{attempts}/{max_attempts}",
            }
        return {
            "decision": "proceed_retry",
            "status": status,
            "attempt_count": attempts,
            "cid": cid,
            "exit_code": EXIT_OK,
            "reason": "retry_after_failed_definite",
        }
    return {
        "decision": "proceed",
        "status": status or STATUS_PENDING,
        "attempt_count": attempts,
        "cid": cid,
        "exit_code": EXIT_OK,
        "reason": f"resume_from_{status or STATUS_PENDING}",
    }


def _resolve_ledger_db(db_path: Optional[Union[Path, str]]) -> Path:
    if db_path is not None:
        return Path(db_path)
    return Path(DEFAULT_DB)


def _connect(db_path: Optional[Union[Path, str]] = None) -> sqlite3.Connection:
    """Open WAL + busy_timeout=10000 SQLite connection in autocommit mode for BEGIN IMMEDIATE."""
    return db.connect_db(
        _resolve_ledger_db(db_path),
        isolation_level=None,
        ensure_schema=True,
    )


def init_schema(db_path: Optional[Union[Path, str]] = None) -> None:
    """Ensure full state DB schema (all 6 tables including douyin_actions) & WAL exist."""
    with contextlib.closing(_connect(db_path)) as con:
        con.executescript(SCHEMA_SQL)


def _row_to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


def get_action(
    task_id: str,
    aweme_id: str,
    action_type: str,
    db_path: Optional[Union[Path, str]] = None,
) -> Optional[Dict[str, Any]]:
    with contextlib.closing(_connect(db_path)) as con:
        row = con.execute(
            "SELECT * FROM douyin_actions WHERE task_id=? AND aweme_id=? AND action_type=?",
            (task_id, aweme_id, action_type),
        ).fetchone()
    return _row_to_dict(row)


def ensure_pending(
    task_id: str,
    aweme_id: str,
    action_type: str,
    detail: str = "",
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Register a planned action in PENDING state if not already present."""
    with contextlib.closing(_connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            con.execute(
                """
                INSERT OR IGNORE INTO douyin_actions
                  (task_id, aweme_id, action_type, status, detail, attempt_count)
                VALUES (?, ?, ?, ?, ?, 0)
                """,
                (task_id, aweme_id, action_type, STATUS_PENDING, detail[:500]),
            )
            row = con.execute(
                "SELECT * FROM douyin_actions WHERE task_id=? AND aweme_id=? AND action_type=?",
                (task_id, aweme_id, action_type),
            ).fetchone()
            con.execute("COMMIT")
            return dict(row)
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise


def claim(
    task_id: str,
    aweme_id: str,
    action_type: str,
    detail: str = "",
    allow_retry_failed: bool = True,
    max_attempts: int = 2,
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """
    Atomically check whether (task_id, aweme_id, action_type) may be sent, and if so
    transition it to SENDING and increment attempt_count.
    """
    with contextlib.closing(_connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute(
                "SELECT * FROM douyin_actions WHERE task_id=? AND aweme_id=? AND action_type=?",
                (task_id, aweme_id, action_type),
            ).fetchone()

            if row is None:
                if max_attempts < 1:
                    con.execute("COMMIT")
                    return {
                        "can_send": False,
                        "status": None,
                        "prev_status": None,
                        "reason": "max_attempts_zero",
                        "attempt_count": 0,
                        "cid": None,
                    }
                con.execute(
                    """
                    INSERT INTO douyin_actions
                      (task_id, aweme_id, action_type, status, detail, attempt_count)
                    VALUES (?, ?, ?, ?, ?, 1)
                    """,
                    (task_id, aweme_id, action_type, STATUS_SENDING, detail[:500]),
                )
                con.execute("COMMIT")
                return {
                    "can_send": True,
                    "status": STATUS_SENDING,
                    "prev_status": None,
                    "reason": "claimed_new",
                    "attempt_count": 1,
                    "cid": None,
                }

            cur_status = row["status"]
            attempts = int(row["attempt_count"])
            cid = row["cid"]

            if cur_status in BLOCK_SEND_STATUSES:
                con.execute("COMMIT")
                return {
                    "can_send": False,
                    "status": cur_status,
                    "prev_status": cur_status,
                    "reason": f"blocked_by_{cur_status}",
                    "attempt_count": attempts,
                    "cid": cid,
                }

            if cur_status == STATUS_FAILED_DEFINITE and not allow_retry_failed:
                con.execute("COMMIT")
                return {
                    "can_send": False,
                    "status": cur_status,
                    "prev_status": cur_status,
                    "reason": "retry_disabled_for_FAILED_DEFINITE",
                    "attempt_count": attempts,
                    "cid": cid,
                }

            if attempts >= max_attempts:
                con.execute("COMMIT")
                return {
                    "can_send": False,
                    "status": cur_status,
                    "prev_status": cur_status,
                    "reason": f"max_attempts_reached:{attempts}/{max_attempts}",
                    "attempt_count": attempts,
                    "cid": cid,
                }

            new_attempts = attempts + 1
            new_detail = detail[:500] if detail else row["detail"]
            con.execute(
                """
                UPDATE douyin_actions
                SET status=?, attempt_count=?, detail=?, updated_at=CURRENT_TIMESTAMP
                WHERE task_id=? AND aweme_id=? AND action_type=?
                """,
                (STATUS_SENDING, new_attempts, new_detail, task_id, aweme_id, action_type),
            )
            con.execute("COMMIT")
            return {
                "can_send": True,
                "status": STATUS_SENDING,
                "prev_status": cur_status,
                "reason": f"claimed_from_{cur_status}",
                "attempt_count": new_attempts,
                "cid": cid,
            }
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise


def mark(
    task_id: str,
    aweme_id: str,
    action_type: str,
    status: str,
    cid: Optional[str] = None,
    detail: Optional[str] = None,
    upsert: bool = True,
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Update persisted status (and optional cid/detail) for an action."""
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid status {status!r}; expected one of {sorted(VALID_STATUSES)}")

    with contextlib.closing(_connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute(
                "SELECT * FROM douyin_actions WHERE task_id=? AND aweme_id=? AND action_type=?",
                (task_id, aweme_id, action_type),
            ).fetchone()
            if row is None:
                if not upsert:
                    raise KeyError(f"Action not found: ({task_id}, {aweme_id}, {action_type})")
                con.execute(
                    """
                    INSERT INTO douyin_actions
                      (task_id, aweme_id, action_type, status, cid, detail, attempt_count)
                    VALUES (?, ?, ?, ?, ?, ?, 0)
                    """,
                    (task_id, aweme_id, action_type, status, cid, (detail or "")[:500]),
                )
            else:
                new_cid = cid if cid is not None else row["cid"]
                new_detail = detail[:500] if detail is not None else row["detail"]
                con.execute(
                    """
                    UPDATE douyin_actions
                    SET status=?, cid=?, detail=?, updated_at=CURRENT_TIMESTAMP
                    WHERE task_id=? AND aweme_id=? AND action_type=?
                    """,
                    (status, new_cid, new_detail, task_id, aweme_id, action_type),
                )
            updated = con.execute(
                "SELECT * FROM douyin_actions WHERE task_id=? AND aweme_id=? AND action_type=?",
                (task_id, aweme_id, action_type),
            ).fetchone()
            con.execute("COMMIT")
            return dict(updated)
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise


def release_for_retry_after_audit(
    task_id: str,
    aweme_id: str,
    action_type: str,
    audit_detail: str = "audit_confirmed_absent",
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Transition SENDING or UNKNOWN_NEED_AUDIT -> FAILED_DEFINITE after confirmed-absent audit."""
    with contextlib.closing(_connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute(
                "SELECT * FROM douyin_actions WHERE task_id=? AND aweme_id=? AND action_type=?",
                (task_id, aweme_id, action_type),
            ).fetchone()
            if row is None:
                raise KeyError(f"Action not found: ({task_id}, {aweme_id}, {action_type})")
            if row["status"] not in (STATUS_SENDING, STATUS_UNKNOWN_NEED_AUDIT):
                raise RuntimeError(
                    f"Cannot release status={row['status']} for retry; expected SENDING or UNKNOWN_NEED_AUDIT"
                )
            con.execute(
                """
                UPDATE douyin_actions
                SET status=?, detail=?, updated_at=CURRENT_TIMESTAMP
                WHERE task_id=? AND aweme_id=? AND action_type=?
                """,
                (STATUS_FAILED_DEFINITE, audit_detail[:500], task_id, aweme_id, action_type),
            )
            updated = con.execute(
                "SELECT * FROM douyin_actions WHERE task_id=? AND aweme_id=? AND action_type=?",
                (task_id, aweme_id, action_type),
            ).fetchone()
            con.execute("COMMIT")
            return dict(updated)
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise


def list_task(task_id: str, db_path: Optional[Union[Path, str]] = None) -> List[Dict[str, Any]]:
    with contextlib.closing(_connect(db_path)) as con:
        rows = con.execute(
            "SELECT * FROM douyin_actions WHERE task_id=? ORDER BY id ASC",
            (task_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def list_actions(
    limit: int = 20,
    pending_only: bool = False,
    db_path: Optional[Union[Path, str]] = None,
) -> List[Dict[str, Any]]:
    """Read-only query of recent douyin_actions rows ordered by updated_at DESC, id DESC."""
    resolved = _resolve_ledger_db(db_path)
    if not resolved.exists():
        return []
    eff_limit = max(1, int(limit))
    sql = "SELECT * FROM douyin_actions "
    params: Tuple[Any, ...]
    if pending_only:
        sql += "WHERE status IN (?, ?) ORDER BY updated_at DESC, id DESC LIMIT ?"
        params = (STATUS_SENDING, STATUS_UNKNOWN_NEED_AUDIT, eff_limit)
    else:
        sql += "ORDER BY updated_at DESC, id DESC LIMIT ?"
        params = (eff_limit,)
    try:
        with db.open_db(resolved, ensure_schema=False) as con:
            rows = con.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(r) for r in rows]


def resolve_action(
    task_id: str,
    status: str,
    aweme_id: Optional[str] = None,
    action_type: Optional[str] = None,
    note: str = "",
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Manually resolve a ledger row to CONFIRMED or FAILED_DEFINITE with an events audit log."""
    clean_tid = str(task_id or "").strip()
    if not clean_tid:
        return {"ok": False, "action": "resolve", "error": "invalid_task_id", "task_id": clean_tid}

    clean_status = str(status or "").strip().upper()
    if clean_status not in RESOLVABLE_TARGET_STATUSES:
        return {
            "ok": False, "action": "resolve", "error": f"invalid_resolve_status:{clean_status}",
            "allowed_statuses": sorted(RESOLVABLE_TARGET_STATUSES), "task_id": clean_tid,
        }

    clean_aweme = str(aweme_id or "").strip()
    clean_action = str(action_type or "").strip()
    clean_note = str(sanitize_surrogates(note or "")).strip()[:240]
    not_found = {
        "ok": False, "action": "resolve", "error": "ledger_task_not_found",
        "task_id": clean_tid, "aweme_id": clean_aweme or None, "action_type": clean_action or None,
    }
    resolved = _resolve_ledger_db(db_path)
    if not resolved.exists():
        return not_found

    clauses, params = ["task_id = ?"], [clean_tid]
    if clean_aweme:
        clauses.append("aweme_id = ?")
        params.append(clean_aweme)
    if clean_action:
        clauses.append("action_type = ?")
        params.append(clean_action)

    with contextlib.closing(_connect(resolved)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            rows = con.execute(
                f"SELECT * FROM douyin_actions WHERE {' AND '.join(clauses)} ORDER BY id ASC",
                tuple(params),
            ).fetchall()
            if not rows:
                con.execute("COMMIT")
                return not_found
            if len(rows) > 1:
                matches = [
                    {k: r[k] for k in ("id", "task_id", "aweme_id", "action_type", "status")}
                    for r in rows
                ]
                con.execute("COMMIT")
                return {
                    "ok": False, "action": "resolve", "error": "ledger_task_ambiguous",
                    "detail": "Multiple ledger rows match task_id; specify --aweme-id and/or --action-type.",
                    "task_id": clean_tid, "matches": matches,
                }

            row = rows[0]
            prev_status = str(row["status"])
            prev_detail = str(row["detail"] or "").strip()
            audit_tag = f"manual_resolve:{prev_status}->{clean_status}" + (f"({clean_note})" if clean_note else "")
            if prev_detail:
                max_prev = max(0, 500 - len(audit_tag) - 3)
                new_detail = f"{prev_detail[:max_prev]} | {audit_tag}" if max_prev > 0 else audit_tag[:500]
            else:
                new_detail = audit_tag[:500]

            con.execute(
                "UPDATE douyin_actions SET status = ?, detail = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (clean_status, new_detail, int(row["id"])),
            )
            updated = con.execute("SELECT * FROM douyin_actions WHERE id = ?", (int(row["id"]),)).fetchone()
            con.execute("COMMIT")
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise

    row_dict = dict(updated)
    event_detail = (
        f"task_id={clean_tid} aweme_id={row_dict['aweme_id']} "
        f"action_type={row_dict['action_type']} {prev_status}->{clean_status}"
        + (f" note={clean_note}" if clean_note else "")
    )
    db.log_event("INFO", "ledger_resolve", event_detail, db_path=resolved)
    return {
        "ok": True, "action": "resolve", "id": row_dict["id"],
        "task_id": row_dict["task_id"], "aweme_id": row_dict["aweme_id"],
        "action_type": row_dict["action_type"], "previous_status": prev_status,
        "status": row_dict["status"], "detail": row_dict["detail"],
        "note": clean_note, "updated_at": row_dict["updated_at"], "row": row_dict,
    }


def delete_task(task_id: str, db_path: Optional[Union[Path, str]] = None) -> int:
    with contextlib.closing(_connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            cur = con.execute("DELETE FROM douyin_actions WHERE task_id=?", (task_id,))
            con.execute("COMMIT")
            return cur.rowcount
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise


@dataclass(frozen=True)
class ActionHandle:
    """Convenience bound handle providing handle.claim() and handle.mark(status, cid=None)."""

    task_id: str
    aweme_id: str
    action_type: str
    db_path: Optional[Union[Path, str]] = None

    def _effective_db(self) -> Union[Path, str]:
        return self.db_path if self.db_path is not None else DEFAULT_DB

    def get(self) -> Optional[Dict[str, Any]]:
        return get_action(self.task_id, self.aweme_id, self.action_type, db_path=self._effective_db())

    def claim(self, detail: str = "", allow_retry_failed: bool = True, max_attempts: int = 2) -> Dict[str, Any]:
        return claim(
            self.task_id,
            self.aweme_id,
            self.action_type,
            detail=detail,
            allow_retry_failed=allow_retry_failed,
            max_attempts=max_attempts,
            db_path=self._effective_db(),
        )

    def mark(self, status: str, cid: Optional[str] = None, detail: Optional[str] = None) -> Dict[str, Any]:
        return mark(
            self.task_id,
            self.aweme_id,
            self.action_type,
            status=status,
            cid=cid,
            detail=detail,
            db_path=self._effective_db(),
        )


def run_self_test(db_path: Optional[Union[Path, str]] = None) -> Dict[str, Any]:
    """Run non-destructive self-test using an isolated temporary task_id, then clean up."""
    resolved = _resolve_ledger_db(db_path)
    init_schema(resolved)
    tid = f"__selftest_{uuid.uuid4().hex[:12]}"
    checks: List[str] = []
    try:
        r1 = claim(tid, "aweme_1", "comment", detail="initial attempt", db_path=resolved)
        assert r1["can_send"] is True and r1["status"] == STATUS_SENDING and r1["attempt_count"] == 1
        checks.append("new_claim_ok")

        r2 = claim(tid, "aweme_1", "comment", db_path=resolved)
        assert r2["can_send"] is False and r2["reason"] == "blocked_by_SENDING" and r2["attempt_count"] == 1
        checks.append("block_sending_ok")

        m1 = mark(tid, "aweme_1", "comment", STATUS_CONFIRMED, cid="772100000001", detail="http200", db_path=resolved)
        assert m1["status"] == STATUS_CONFIRMED and m1["cid"] == "772100000001"
        r3 = claim(tid, "aweme_1", "comment", db_path=resolved)
        assert r3["can_send"] is False and r3["reason"] == "blocked_by_CONFIRMED" and r3["cid"] == "772100000001"
        checks.append("block_confirmed_ok")

        h = ActionHandle(tid, "aweme_2", "comment", db_path=resolved)
        assert h.claim(detail="try1")["can_send"] is True
        h.mark(STATUS_UNKNOWN_NEED_AUDIT, detail="page_drifted")
        r_unk = h.claim()
        assert r_unk["can_send"] is False and r_unk["reason"] == "blocked_by_UNKNOWN_NEED_AUDIT"
        checks.append("block_unknown_ok")

        rel = release_for_retry_after_audit(tid, "aweme_2", "comment", "verified_absent", db_path=resolved)
        assert rel["status"] == STATUS_FAILED_DEFINITE
        r_retry = h.claim(detail="try2", max_attempts=2)
        assert r_retry["can_send"] is True and r_retry["attempt_count"] == 2
        h.mark(STATUS_FAILED_DEFINITE, detail="err_again")
        r_third = h.claim(detail="try3", max_attempts=2)
        assert r_third["can_send"] is False and r_third["reason"].startswith("max_attempts_reached:2/2")
        checks.append("audit_release_and_max2_ok")

        m_like = mark(tid, "aweme_3", "like", STATUS_CONFIRMED, detail="already_liked_remote", db_path=resolved)
        assert m_like["status"] == STATUS_CONFIRMED and m_like["attempt_count"] == 0
        assert claim(tid, "aweme_3", "like", db_path=resolved)["can_send"] is False
        checks.append("direct_confirm_upsert_ok")

        p_row = ensure_pending(tid, "aweme_4", "like", detail="planned", db_path=resolved)
        assert p_row["status"] == STATUS_PENDING and p_row["attempt_count"] == 0
        r_p = claim(tid, "aweme_4", "like", db_path=resolved)
        assert r_p["can_send"] is True and r_p["prev_status"] == STATUS_PENDING and r_p["attempt_count"] == 1
        checks.append("pending_to_sending_ok")

        invalid_rejected = False
        try:
            mark(tid, "aweme_4", "like", "BOGUS_STATUS", db_path=resolved)
        except ValueError:
            invalid_rejected = True
        assert invalid_rejected
        unique_enforced = False
        with contextlib.closing(_connect(resolved)) as con:
            try:
                con.execute(
                    "INSERT INTO douyin_actions(task_id, aweme_id, action_type, status) VALUES(?,?,?,?)",
                    (tid, "aweme_1", "comment", STATUS_PENDING),
                )
            except sqlite3.IntegrityError:
                unique_enforced = True
        assert unique_enforced
        checks.append("constraints_ok")

        listed = list_task(tid, db_path=resolved)
        assert len(listed) == 4
        checks.append("list_task_ok")
    finally:
        deleted = delete_task(tid, db_path=resolved)

    remaining = list_task(tid, db_path=resolved)
    assert len(remaining) == 0
    return {
        "ok": True,
        "db_path": str(resolved),
        "test_task_id": tid,
        "passed_checks": checks,
        "deleted_test_rows": deleted,
        "remaining_test_rows": len(remaining),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Douyin action idempotency ledger helper")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite DB path")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="Ensure douyin_actions schema exists")
    sub.add_parser("self-test", help="Run self-test with temporary task_id and clean up")
    p_list = sub.add_parser("list", help="List rows for a task_id")
    p_list.add_argument("task_id")

    args = parser.parse_args()
    db_path = Path(args.db)
    if args.cmd == "init":
        init_schema(db_path)
        print(json.dumps({"ok": True, "db": str(db_path)}))
    elif args.cmd == "self-test":
        res = run_self_test(db_path)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "list":
        print(json.dumps(list_task(args.task_id, db_path), ensure_ascii=False, indent=2))


__all__ = [
    "DEFAULT_DB",
    "STATUS_PENDING",
    "STATUS_SENDING",
    "STATUS_CONFIRMED",
    "STATUS_FAILED_DEFINITE",
    "STATUS_UNKNOWN_NEED_AUDIT",
    "VALID_STATUSES",
    "BLOCK_SEND_STATUSES",
    "PENDING_AUDIT_STATUSES",
    "RESOLVABLE_TARGET_STATUSES",
    "AUTO_TASK_ID_PREFIX",
    "SCHEMA_SQL",
    "resolve_task_id",
    "evaluate_ledger_precheck",
    "_connect",
    "init_schema",
    "get_action",
    "ensure_pending",
    "claim",
    "mark",
    "release_for_retry_after_audit",
    "list_task",
    "list_actions",
    "resolve_action",
    "delete_task",
    "ActionHandle",
    "run_self_test",
    "main",
]
