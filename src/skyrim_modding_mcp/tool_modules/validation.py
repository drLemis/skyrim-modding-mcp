"""Mod validation lint tool."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context

from .. import validation
from ..server import AppContext


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_validate_mod(
        ctx: Context[AppContext],
        plugin: str,
        limit: int = validation.DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Validate one active plugin for missing masters, unresolved FormIDs, and missing assets.

        Checks missing model, texture, and script assets against loose files and indexed archives. Loose files win over archives.
        Each finding includes severity, kind, record identity (refId, objectId, signature, editorId), fieldPath, and assetPath when present.
        The summary groups finding counts by severity and kind. Results stop at limit with truncated=true when more findings exist.
        """
        return call(
            ctx,
            lambda engine: validation.validate_mod(
                engine, plugin, limit=limit
            ),
        )
