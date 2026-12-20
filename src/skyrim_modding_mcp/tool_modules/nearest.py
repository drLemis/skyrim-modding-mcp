"""Spatial nearest-reference search tool."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context

from ..nearest import nearest_refs_engine
from ..server import AppContext


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_nearest_refs(
        ctx: Context[AppContext],
        ref: str | None = None,
        worldspace: str | None = None,
        x: float | None = None,
        y: float | None = None,
        z: float | None = None,
        plugin: str | None = None,
        radius: float = 1024.0,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Find placed references within a radius of a worldspace point or a source reference.

        Pass ref as a RefID, FormID, or exact EditorID. The tool uses the worldspace and coordinates of that reference. The source reference is not included in results.
        Or pass worldspace with x, y, and z. worldspace accepts a WRLD EditorID or FormID. plugin names the origin plugin for a local FormID in ref or worldspace.
        radius is the maximum 3D distance in game units. References at the exact radius are included.
        Results sort by distance and include refId, objectId, signature, editorId, persistent, distance, coordinates, cell, base, sourcePlugin, winningPlugin, and definitionPlugin.
        limit is the maximum result count. The tool caps limit at 200.
        totalMatched is the number of references in the radius. truncated is true when totalMatched is greater than count.
        """
        return call(
            ctx,
            lambda engine: nearest_refs_engine(
                engine,
                ref=ref,
                worldspace=worldspace,
                x=x,
                y=y,
                z=z,
                plugin=plugin,
                radius=radius,
                limit=limit,
            ),
        )
