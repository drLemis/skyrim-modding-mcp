"""Feature tool modules that register on the core MCP server.

Each module in this package can define:

    def register(mcp, call, READ_ONLY, MUTATES): ...

The package imports modules in name order after the core server and call
helper exist. Keep feature logic out of server.py.
"""

from __future__ import annotations

from importlib import import_module
from pkgutil import iter_modules
from typing import Any


def register_all(mcp: Any, call: Any, read_only: Any, mutates: Any) -> None:
    """Import every feature module and call its register function."""
    for info in sorted(iter_modules(__path__), key=lambda item: item.name):
        if info.name.startswith("_"):
            continue
        module = import_module(f"{__name__}.{info.name}")
        register = getattr(module, "register", None)
        if callable(register):
            register(mcp, call, read_only, mutates)
