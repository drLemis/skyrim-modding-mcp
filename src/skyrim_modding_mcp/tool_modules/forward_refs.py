"""Forward record reference scanner tool."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context

from .. import forward_refs
from ..server import AppContext


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_record_references(
        ctx: Context[AppContext],
        query: str,
        plugin: str | None = None,
    ) -> dict[str, Any]:
        """List every FormID target referenced by one record.

        query accepts a RefID, FormID, exact EditorID, or plugin:FormID, same as skyrim_resolve. plugin names the origin plugin for a local FormID.
        Each reference entry includes fieldPath, rawFormId, formId, objectId, sourcePlugin, status, signature, editorId, name, and winningPlugin.
        The scan covers schema-decoded record fields, VMAD script properties, VMAD object arrays, quest alias objects, and quest alias script properties.
        Unresolved targets show their rawFormId with status "unresolved" and null target fields.
        """
        return call(
            ctx,
            lambda engine: forward_refs.record_references(
                engine, query, plugin=plugin
            ),
        )
