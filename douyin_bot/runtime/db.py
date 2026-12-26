#!/usr/bin/env python3
"""
douyin_bot.runtime.db — Unified SQLite connection factory, WAL + busy_timeout=10000,
and complete 8-table schema initialization (zero missing-table crashes on empty DBs).
"""
from __future__ import annotations

import contextlib
import sqlite3
import sys
from pathlib import Path
from typing import Iterator, Optional, Tuple, Union

from . import config

SQLITE_TIMEOUT_SEC: float = 10.0
SQLITE_BUSY_TIMEOUT_MS: int = 10000

REQUIRED_TABLES = frozenset({
    "patrol_state",
    "events",
    "write_fuse_log",
    "allowed_chats",
    "send_log",
    "douyin_actions",
    "user_profiles",
    "user_aliases",
})

_SCHEMA_STATEMENTS: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS patrol_state (
        key TEXT PRIMARY KEY,
        value TEXT,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        level TEXT,
        action TEXT,
        detail TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS write_fuse_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        action_type TEXT NOT NULL,
        target_key TEXT DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_write_fuse_log_action_created
        ON write_fuse_log(action_type, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS allowed_chats (
        chat_name TEXT PRIMARY KEY,
        note TEXT DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS send_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_name TEXT NOT NULL DEFAULT '',
        sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_send_log_sent_at
        ON send_log(sent_at)
    """,
    """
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
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_douyin_actions_status
        ON douyin_actions(status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_douyin_actions_aweme
        ON douyin_actions(aweme_id, action_type)
    """,
    """
    CREATE TABLE IF NOT EXISTS user_profiles (
        user_key TEXT PRIMARY KEY,
        uid TEXT NOT NULL DEFAULT '',
        sec_uid TEXT NOT NULL DEFAULT '',
        conv_id TEXT NOT NULL DEFAULT '',
        conv_short_id TEXT NOT NULL DEFAULT '',
        nickname TEXT NOT NULL DEFAULT '',
        prev_nicknames_json TEXT NOT NULL DEFAULT '[]',
        relation TEXT NOT NULL DEFAULT 'known',
        interact_count INTEGER NOT NULL DEFAULT 0,
        last_interactions_json TEXT NOT NULL DEFAULT '[]',
        agent_memo TEXT NOT NULL DEFAULT '',
        first_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE IF NOT EXISTS user_aliases (
        alias_kind TEXT NOT NULL,
        alias_val TEXT NOT NULL,
        user_key TEXT NOT NULL,
        PRIMARY KEY (alias_kind, alias_val, user_key)
    ) WITHOUT ROWID
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_user_aliases_user_key
        ON user_aliases(user_key)
    """,
)

STATE_SCHEMA_SQL: str = ";\n".join(stmt.strip() for stmt in _SCHEMA_STATEMENTS) + ";\n"


def _warn_db_error(op: str, exc: Exception) -> None:
    try:
        print(f"[douyin-bot] WARN sqlite {op} failed: {exc}", file=sys.stderr)
    except Exception:
        pass


def _resolve_db_path(db_path: Optional[Union[Path, str]]) -> Path:
    return Path(db_path) if db_path is not None else config.STATE_DB


def _configure_connection(con: sqlite3.Connection) -> None:
    con.row_factory = sqlite3.Row
    con.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
    try:
        con.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        # Read-only or non-WAL filesystems still retain busy_timeout safely.
        pass


def _ensure_state_tables(con: sqlite3.Connection) -> None:
    """Create any missing tables/indexes without unnecessary write locks when already initialized."""
    existing = {
        str(r[0])
        for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if REQUIRED_TABLES.issubset(existing):
        return
    for stmt in _SCHEMA_STATEMENTS:
        con.execute(stmt)


def connect_db(
    db_path: Optional[Union[Path, str]] = None,
    *,
    isolation_level: Optional[str] = "",
    ensure_schema: bool = True,
) -> sqlite3.Connection:
    """
    Create a configured SQLite connection (WAL + busy_timeout=10000 + row_factory=Row).
    Caller is responsible for closing (prefer `open_db` context manager when possible).
    """
    resolved = _resolve_db_path(db_path)
    if str(resolved) != ":memory:":
        resolved.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(
        str(resolved),
        timeout=SQLITE_TIMEOUT_SEC,
        isolation_level=isolation_level,
    )
    try:
        _configure_connection(con)
        if ensure_schema:
            _ensure_state_tables(con)
            if isolation_level is not None and con.in_transaction:
                con.commit()
    except Exception:
        con.close()
        raise
    return con


def init_db(db_path: Optional[Union[Path, str]] = None) -> Path:
    """Ensure DB file exists with WAL mode and all required tables & indexes."""
    resolved = _resolve_db_path(db_path)
    with open_db(resolved, ensure_schema=True):
        pass
    return resolved


@contextlib.contextmanager
def open_db(
    db_path: Optional[Union[Path, str]] = None,
    *,
    ensure_schema: bool = True,
) -> Iterator[sqlite3.Connection]:
    """Context manager yielding a WAL-enabled, cleanly closed SQLite connection."""
    con = connect_db(db_path, isolation_level="", ensure_schema=ensure_schema)
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def db_get_state(
    key: str,
    default: str = "",
    db_path: Optional[Union[Path, str]] = None,
) -> str:
    resolved = _resolve_db_path(db_path)
    if not resolved.exists():
        return default
    try:
        with open_db(resolved, ensure_schema=False) as con:
            row = con.execute("SELECT value FROM patrol_state WHERE key=?", (key,)).fetchone()
            return str(row["value"]) if (row and row["value"] is not None) else default
    except Exception:
        return default


def db_set_state(
    key: str,
    value: str,
    db_path: Optional[Union[Path, str]] = None,
) -> bool:
    """Persist a key/value pair into patrol_state; warns to stderr on failure (never silent pass)."""
    resolved = _resolve_db_path(db_path)
    try:
        with open_db(resolved, ensure_schema=True) as con:
            con.execute(
                "INSERT INTO patrol_state(key, value, updated_at) VALUES(?, ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
                (key, str(value)),
            )
        return True
    except Exception as exc:
        _warn_db_error(f"db_set_state({key!r})", exc)
        return False


def log_event(
    level: str,
    action: str,
    detail: str,
    db_path: Optional[Union[Path, str]] = None,
    *,
    prune_keep: Optional[int] = None,
) -> bool:
    """Append an event row to events table; warns to stderr on failure."""
    resolved = _resolve_db_path(db_path)
    try:
        with open_db(resolved, ensure_schema=True) as con:
            con.execute(
                "INSERT INTO events(level, action, detail) VALUES(?, ?, ?)",
                (level, action, str(detail)[:500]),
            )
            if prune_keep is not None and prune_keep > 0:
                con.execute(
                    "DELETE FROM events WHERE id < (SELECT MAX(id) - ? FROM events)",
                    (int(prune_keep),),
                )
        return True
    except Exception as exc:
        _warn_db_error(f"log_event({action!r})", exc)
        return False


def log_safety_pause(
    action: str,
    detail: str,
    db_path: Optional[Union[Path, str]] = None,
) -> bool:
    """Transition FSM to PAUSED_FOR_HUMAN and record warning event."""
    resolved = _resolve_db_path(db_path)
    try:
        with open_db(resolved, ensure_schema=True) as con:
            con.execute(
                "INSERT INTO patrol_state(key, value, updated_at) VALUES('fsm_state', 'PAUSED_FOR_HUMAN', datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value='PAUSED_FOR_HUMAN', updated_at=datetime('now')"
            )
            con.execute(
                "INSERT INTO patrol_state(key, value, updated_at) VALUES('last_error', ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
                (action,),
            )
            con.execute(
                "INSERT INTO events(level, action, detail) VALUES('WARN', ?, ?)",
                (action, str(detail)[:500]),
            )
        return True
    except Exception as exc:
        _warn_db_error(f"log_safety_pause({action!r})", exc)
        return False


def log_info_event(
    action: str,
    detail: str,
    db_path: Optional[Union[Path, str]] = None,
) -> bool:
    return log_event("INFO", action, detail, db_path=db_path)


__all__ = [
    "SQLITE_TIMEOUT_SEC",
    "SQLITE_BUSY_TIMEOUT_MS",
    "REQUIRED_TABLES",
    "STATE_SCHEMA_SQL",
    "_resolve_db_path",
    "_ensure_state_tables",
    "connect_db",
    "init_db",
    "open_db",
    "db_get_state",
    "db_set_state",
    "log_event",
    "log_safety_pause",
    "log_info_event",
]
