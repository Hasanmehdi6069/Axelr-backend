# core/axelr_aether_engine/__init__.py
"""Axelr Aether — locked local STT engine package (serve-ipc entry:
axelr_main.AetherEngine). Lazy exports keep import cost off the audio path
and never fabricate a class when a dependency is missing."""
from __future__ import annotations

from typing import Any

__all__ = ["AetherEngine", "HexAetherFusion", "PackManager", "AsyncIPC", "IPCServer"]
__version__ = "2.2.0"

_LAZY = {
    "AetherEngine": ".axelr_main",
    "HexAetherFusion": ".axelr_aether_pipeline",
    "PackManager": ".axelr_packmanager",
    "AsyncIPC": ".axelr_ipc",
    "IPCServer": ".axelr_ipc",
}


def __getattr__(name: str) -> Any:
    module_name = _LAZY.get(name)
    if module_name is None:
        raise AttributeError(name)
    from importlib import import_module
    value = getattr(import_module(module_name, __name__), name)
    globals()[name] = value
    return value
