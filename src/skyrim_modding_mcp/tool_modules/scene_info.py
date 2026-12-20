"""Scene summary view tool."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_scene_info(
        ctx: Context[Any],
        query: str,
        plugin: str | None = None,
    ) -> dict[str, Any]:
        """Return one scene record as a structured view of actors, phases, actions, conditions, scripts, and fragments.

        query accepts an exact EditorID or a FormID. plugin names the origin plugin for a local FormID.
        Phases keep record order and include index, name, editorWidth, startConditions, and completionConditions.
        Actions keep record order and include order, index, type, name, actorId, flags, startPhase, endPhase, and type-specific fields.
        Scene conditions use compact type, comparisonValue, function, parameter1, parameter2, runOn, reference, and parameter3 keys.
        Scripts and fragments come from VMAD data. sceneFragments, phaseFragments, and actionFragments are always present.
        Skyrim VMAD has no scene-action fragment table, so actionFragments is an explicit empty list.
        Absent sections return explicit empty lists instead of omitted keys.
        """
        return call(
            ctx,
            lambda engine: engine.scene_info(query, plugin=plugin),
        )
