"""Compatibility shim forwarding ``loopx.claude_goal_mode`` to ``loopx.hosts.claude``."""

from __future__ import annotations

import importlib
import warnings

from loopx.hosts import claude as _target

_SUBMODULES = frozenset({"hooks", "mcp", "scripts", "statusline"})
__all__ = list(_target.__all__)


# Reloads reuse this module's namespace.
if not globals().get("_deprecation_warning_emitted", False):
    warnings.warn(
        "loopx.claude_goal_mode is deprecated. Use loopx.hosts.claude.",
        DeprecationWarning,
        stacklevel=2,
    )
    _deprecation_warning_emitted = True


def __getattr__(name: str) -> object:
    if name in _SUBMODULES:
        return importlib.import_module(f"loopx.hosts.claude.{name}")
    return getattr(_target, name)


def __dir__() -> list[str]:
    return sorted(set(dir(_target)) | _SUBMODULES)
