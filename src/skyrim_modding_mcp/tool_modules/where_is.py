"""Cell placement lookup tool for references and base objects."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context

from ..server import AppContext


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_where_is(
        ctx: Context[AppContext],
        query: str,
        plugin: str | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Return the cell, worldspace, grid, coordinates, base object, and source plugin for a reference or base object.

        query accepts a RefID, FormID, exact EditorID, or plugin:FormID, same as skyrim_resolve. plugin names the origin plugin for a local FormID.
        Disambiguation rule: when query resolves to a REFR or ACHR record, it is treated as a RefID and returns one placement. When query resolves to any other record, it is treated as a base FormID and returns the indexed placements that use that base object, up to limit.
        Pass kind="reference" or kind="base" to force one interpretation.
        Interior and exterior references return the same field set: refId, signature, editorId, persistent, cell, worldspace, grid, coordinates, base, sourcePlugin, winningPlugin, and definitionPlugin. Interior cells have worldspace null and grid null.
        Exterior grid values come from the CELL XCLC subrecord. Persistent worldspace references use the grid cell that contains their coordinates.
        The cell placement cache builds on first use and is stored in SQLite. It does not require a full index rebuild.
        """
        return call(
            ctx,
            lambda engine: engine.where_is(
                query, plugin=plugin, kind=kind, limit=limit
            ),
        )
