"""Script attachment search tool wrapper."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context

from .. import vmad_search


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_find_script_attachments(
        ctx: Context[Any],
        script: str | None = None,
        property_name: str | None = None,
        formid: str | None = None,
        plugin: str | None = None,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Find active plugin records that have matching Papyrus script attachments.

        script matches an attached script base name, case-insensitively. Example: script="Quest".
        property_name matches an attached property name, case-insensitively, and returns matching properties with their values.
        formid accepts a FormID, RefID, or exact EditorID, resolves the target, and returns records whose Object or ObjectArray property values reference it.
        plugin names the origin plugin for a local FormID passed in formid. Filters combine with AND.
        Results group matching scripts and properties by record and show the winning plugin, source plugin, signature, and EditorID.
        The first call scans active plugin files and caches parsed VMAD data in memory until a plugin or the load order changes.
        """
        return call(
            ctx,
            lambda engine: vmad_search.find_script_attachments(
                engine,
                script=script,
                property_name=property_name,
                formid=formid,
                plugin=plugin,
                limit=limit,
            ),
        )
