#!/usr/bin/env python3
"""
douyin_bot._facades — Seamless compatibility bridge for `douyin_*` facade modules.

- In a repository checkout (`<repo>/bin/douyin_cdp.py` exists), appends `<repo>/bin`
  to `sys.path` if not already present so direct imports like `from douyin_bot.features import read`
  work from any working directory while sharing exact module identity with `bin/douyin_*.py`.
- In a standalone wheel install (`pip install .` / `uv tool install .` where `<repo>/bin`
  does not exist next to `site-packages/douyin_bot`), installs lightweight lazy module
  loaders via `sys.meta_path` backed directly by `douyin_bot.runtime` and `douyin_bot.features`.
"""
from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import sys
import time
import types
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple

_FACADE_NAMES = frozenset(
    {
        "douyin_cdp",
        "douyin_actions",
        "douyin_read",
        "douyin_browse",
        "douyin_react",
        "douyin_comment",
        "douyin_chat",
        "douyin_share",
    }
)


def _build_runtime_cdp_facade(module: types.ModuleType) -> None:
    from douyin_bot.runtime import (
        cdp as _cdp,
        config as _config,
        db as _db,
        diag as _diag,
        guards as _guards,
        interact as _interact,
        io_contract as _io_contract,
        lock as _lock,
        network as _network,
        safety as _safety,
        user_index as _user_index,
        workflow as _workflow,
    )

    owners: Tuple[types.ModuleType, ...] = (
        _config,
        _io_contract,
        _db,
        _lock,
        _cdp,
        _network,
        _safety,
        _diag,
        _guards,
        _interact,
        _user_index,
        _workflow,
    )
    for owner in owners:
        for sym in getattr(owner, "__all__", ()):
            setattr(module, sym, getattr(owner, sym))
    module.websocket = _cdp.websocket  # type: ignore[attr-defined]
    module.time = time  # type: ignore[attr-defined]


def _populate_wheel_facade(module: types.ModuleType) -> None:
    name = module.__name__
    if name == "douyin_cdp":
        _build_runtime_cdp_facade(module)
        return
    if name == "douyin_actions":
        target = importlib.import_module("douyin_bot.runtime.ledger")
    else:
        sub = name[len("douyin_") :]
        target = importlib.import_module(f"douyin_bot.features.{sub}")
    for k, v in vars(target).items():
        if not k.startswith("__"):
            setattr(module, k, v)
    module.time = time  # type: ignore[attr-defined]


class _WheelFacadeFinderLoader(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(
        self,
        fullname: str,
        path: Optional[Sequence[str]],
        target: Optional[types.ModuleType] = None,
    ) -> Optional[importlib.machinery.ModuleSpec]:
        if fullname not in _FACADE_NAMES:
            return None
        return importlib.machinery.ModuleSpec(fullname, self)

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> Optional[types.ModuleType]:
        return None

    def exec_module(self, module: types.ModuleType) -> None:
        _populate_wheel_facade(module)


_INSTALLED_FINDER: Optional[_WheelFacadeFinderLoader] = None


def ensure_facade_imports(repo_root: Optional[Path] = None) -> None:
    """Ensure `douyin_*` compatibility facades resolve in both repo checkouts and wheel installs."""
    global _INSTALLED_FINDER
    base = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parent.parent
    bin_dir = base / "bin"
    if (bin_dir / "douyin_cdp.py").is_file():
        bin_str = str(bin_dir)
        if bin_str not in sys.path:
            sys.path.append(bin_str)
        return

    if _INSTALLED_FINDER is None:
        _INSTALLED_FINDER = _WheelFacadeFinderLoader()
        sys.meta_path.append(_INSTALLED_FINDER)
