"""Game setting (GMST) lookup tool."""

from __future__ import annotations

from typing import Any

from ..gamesetting import search_gamesettings


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_gamesetting(
        ctx: Any,
        query: str | None = None,
        plugin: str | None = None,
        type: str | None = None,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Search Skyrim game settings (GMST records) by EditorID substring or decoded value.

        query matches GMST EditorIDs and decoded values, case-insensitive. Omit query to list by plugin or type.
        plugin filters to one plugin in the active load order. type filters by value type: float, int, string, or bool.
        Each result includes refId, objectId, signature, editorId, type, value, and plugin.
        On a miss, suggestions lists up to five close EditorIDs.
        """
        return call(
            ctx,
            lambda engine: search_gamesettings(
                engine,
                query=query,
                plugin=plugin,
                value_type=type,
                limit=limit,
            ),
        )
