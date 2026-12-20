"""VMAD script and property decoder tool."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context

from ..server import AppContext


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_vmad(
        ctx: Context[AppContext],
        query: str,
        plugin: str | None = None,
    ) -> dict[str, Any]:
        """Decode attached Papyrus scripts and property values from a record VMAD subrecord.

        query accepts a RefID, FormID, or exact EditorID. plugin names the origin plugin for a local FormID.
        The decoder reads raw VMAD bytes directly and does not depend on generic schema decoding.
        Returns each attached script with its properties: name, type, and value. Types include None, Object, String, Int, Float, Bool, and their array forms.
        Object properties resolve their FormID target to signature, editorId, name, sourcePlugin, and winningPlugin when overridden.
        """
        return call(ctx, lambda engine: engine.vmad(query, plugin=plugin))
