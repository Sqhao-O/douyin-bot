#!/usr/bin/env python3
"""
douyin_actions.py — Thin compatibility facade re-exporting `douyin_bot.runtime.ledger`.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from douyin_bot.runtime import ledger as _ledger  # noqa: E402
from douyin_bot.runtime.ledger import (  # noqa: E402, F401
    AUTO_TASK_ID_PREFIX,
    ActionHandle,
    BLOCK_SEND_STATUSES,
    DEFAULT_DB,
    PENDING_AUDIT_STATUSES,
    RESOLVABLE_TARGET_STATUSES,
    SCHEMA_SQL,
    STATUS_CONFIRMED,
    STATUS_FAILED_DEFINITE,
    STATUS_PENDING,
    STATUS_SENDING,
    STATUS_UNKNOWN_NEED_AUDIT,
    VALID_STATUSES,
    _connect,
    claim,
    delete_task,
    ensure_pending,
    evaluate_ledger_precheck,
    get_action,
    init_schema,
    list_actions,
    list_task,
    main,
    mark,
    release_for_retry_after_audit,
    resolve_action,
    resolve_task_id,
    run_self_test,
)

_LEDGER_EXPORTS = frozenset(getattr(_ledger, "__all__", ()))


class _LedgerFacadeModule(types.ModuleType):
    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if name in _LEDGER_EXPORTS:
            setattr(_ledger, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if name in _LEDGER_EXPORTS and hasattr(_ledger, name):
            delattr(_ledger, name)


if __name__ != "__main__":
    _orig_mod = sys.modules.get(__name__)
    if _orig_mod is not None and not isinstance(_orig_mod, _LedgerFacadeModule):
        _proxy = _LedgerFacadeModule(__name__, __doc__)
        _proxy.__dict__.update(_orig_mod.__dict__)
        sys.modules[__name__] = _proxy


if __name__ == "__main__":
    main()
