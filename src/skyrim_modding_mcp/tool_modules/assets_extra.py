"""Extra asset tools: model lookup and DDS texture info."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_find_by_model(
        ctx: Context[Any],
        pattern: str,
        plugin: str | None = None,
        signature: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Find records whose model path matches a wildcard pattern.

        pattern is case-insensitive and accepts either slash style. It supports * and ? wildcards; without wildcards it matches a path substring. A leading meshes/ prefix is optional. Example: pattern="*dragon*.nif" or pattern="architecture/whiterun/*".
        plugin and signature optionally filter records by plugin or four-letter record type.
        Returns refId, objectId, signature, editorId, model, modelAssetPath, winningPlugin, and asset. asset reports whether the model exists as a loose file or archive entry, and loose files win.
        Results are deduplicated by winning override and stop at limit with truncated=true when more matches exist.
        """
        return call(
            ctx,
            lambda engine: engine.find_by_model(
                pattern,
                plugin=plugin,
                signature=signature,
                limit=limit,
            ),
        )

    @mcp.tool(annotations=READ_ONLY)
    def skyrim_texture_info(
        ctx: Context[Any],
        path: str,
        archive: str | None = None,
    ) -> dict[str, Any]:
        """Read a DDS header and report dimensions, format, mip count, cubemap flag, and estimated VRAM.

        path is a Data-relative .dds path such as "textures/water/defaultwater.dds".
        Loose files win over archive entries unless archive names one archive.
        The reply includes width, height, depth, format, mipCount, cubemap, faces, arraySize, estimatedVramBytes, estimatedVramMb, path, and source.
        Invalid or unsupported DDS data returns a clear error.
        """
        return call(
            ctx,
            lambda engine: engine.texture_info(path, archive=archive),
        )
