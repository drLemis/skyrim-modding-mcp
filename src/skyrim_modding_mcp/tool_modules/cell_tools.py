"""Cell detail and placed reference listing tools."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context

from ..server import AppContext


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_cell_info(
        ctx: Context[AppContext],
        query: str,
        plugin: str | None = None,
    ) -> dict[str, Any]:
        """Return interior or exterior status, names, lighting, water, location, and grid for one CELL record.

        query accepts an exact CELL EditorID or a FormID, such as "Breezehome" or "0x0001673E". plugin names the origin plugin for a local FormID.
        The reply includes formId, objectId, editorId, name, interior, flags, worldspace, grid, lighting, water, and location.
        Interior cells have worldspace null and grid null. Exterior cells include worldspace identity and grid x and y.
        lighting includes the lighting template identity and decoded XCLL values when present. water includes hasWater, height, and water type identity. location includes the LCTN identity.
        """
        return call(
            ctx,
            lambda engine: engine.cell_info(query, plugin=plugin),
        )

    @mcp.tool(annotations=READ_ONLY)
    def skyrim_cell_refs(
        ctx: Context[AppContext],
        query: str,
        plugin: str | None = None,
        signature: str | None = None,
        name: str | None = None,
        base: str | None = None,
        base_object: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """List placed references in one CELL record with RefID, base object, signature, and position.

        query accepts an exact CELL EditorID or a FormID. plugin names the origin plugin for a local FormID.
        signature filters by four-letter placement signature, such as REFR or ACHR.
        name filters by a case-insensitive substring in the reference EditorID or the base object EditorID or name.
        base filters by base object FormID or exact EditorID. base_object is an alias for base. All filters combine with AND.
        Results are deduplicated by winning override and stop at limit with truncated=true when more matches exist.
        Exterior cells include persistent worldspace references whose coordinates fall in the cell grid.
        """
        return call(
            ctx,
            lambda engine: engine.cell_refs(
                query,
                plugin=plugin,
                signature=signature,
                name=name,
                base=base,
                base_object=base_object,
                limit=limit,
            ),
        )
