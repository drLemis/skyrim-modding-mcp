"""Override comparison tool for one record across plugins."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context


def register(mcp, call, READ_ONLY, MUTATES) -> None:
    """Register the record comparison tool on the MCP server."""

    @mcp.tool(annotations=READ_ONLY)
    def skyrim_compare_record(
        ctx: Context,
        query: str,
        plugins: list[str],
        plugin: str | None = None,
    ) -> dict[str, Any]:
        """Compare copies of one record across two or more plugins.

        query accepts a FormID, RefID, or exact EditorID, same as skyrim_resolve. plugin names the origin plugin for a local object id.
        plugins lists two or more active plugin names. The first plugin is the reference copy.
        The reply groups differences as added, removed, and changed field paths. Each difference shows the field path and the value for every plugin, with null when a plugin lacks the field.
        winningPlugin and loadIndex identify the active load-order winner for the record.
        """
        return call(
            ctx,
            lambda engine: engine.compare_record(query, plugins, plugin=plugin),
        )
