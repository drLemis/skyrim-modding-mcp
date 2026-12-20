"""Conflict finder tool for records overridden by multiple plugins."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context


def register(mcp, call, READ_ONLY, MUTATES) -> None:
    """Register the conflict finder tool on the MCP server."""

    @mcp.tool(annotations=READ_ONLY)
    def skyrim_find_conflicts(
        ctx: Context,
        plugin: str | None = None,
        signature: str | None = None,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Find records overridden by more than one plugin in the active load order.

        plugin optionally filters conflicts where that plugin has a copy.
        signature optionally filters by four-letter record type, for example STAT or WATR.
        Each conflict includes refId, objectId, signature, editorId, definitionPlugin, overridingPlugins, winningPlugin, loadIndex, and changeSummary.
        overridingPlugins lists each active plugin copy in load order. changeSummary uses field-level comparison with referencePlugin, identical, counts, and bounded added, removed, and changed field previews.
        Results are ordered from latest to earliest winner load index and stop at limit with truncated=true when more conflicts exist.
        """
        return call(
            ctx,
            lambda engine: engine.find_conflicts(
                plugin=plugin, signature=signature, limit=limit
            ),
        )
