"""NIF texture usage graph tool wrapper."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context

from ..asset_usage import find_asset_usage


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_find_asset_usage(
        ctx: Context[Any],
        query: str,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Map a model path or texture path to the NIF assets and records that use it.

        query accepts a .nif model path with or without a meshes/ prefix, or a .dds texture path with or without a textures/ prefix.
        Model queries return that NIF asset with the records whose model path uses it.
        Texture queries list NIF assets that reference the texture, grouped by NIF path, and then list the records that use each NIF.
        Each group reports the NIF asset path, its loose or archive source, and compact records with refId, objectId, signature, editorId, sourcePlugin, and optional definitionPlugin.
        Loose files win over archive entries. Results are bounded by limit NIF groups with truncated=true when more groups exist.
        """
        return call(
            ctx,
            lambda engine: find_asset_usage(engine, query, limit=limit),
        )
