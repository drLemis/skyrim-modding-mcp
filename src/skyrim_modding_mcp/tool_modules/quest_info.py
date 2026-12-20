"""Quest summary view tool."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context

from ..server import AppContext


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_quest_info(
        ctx: Context[AppContext],
        query: str,
        plugin: str | None = None,
    ) -> dict[str, Any]:
        """Return a structured summary of one Skyrim quest (QUST record).

        query accepts a RefID, FormID, or exact EditorID. plugin names the origin plugin for a local FormID.
        The reply includes quest name and description, general flags, stages with log entries and completeQuest/failQuest flags, objectives with targets, aliases with decoded flags and VMAD scripts, attached quest scripts, quest and log-entry conditions, dialogueConditions, and nextQuests links with resolved targets.
        Fragment sections include fragments, stageFragments, objectiveFragments, and fragmentFile. Each log entry and stage also lists matching fragments.
        Unknown or absent fields always appear as explicit empty sections: empty lists for stages, objectives, aliases, targets, scripts, fragments, conditions, dialogueConditions, and nextQuests, plus null for absent text fields.
        """
        return call(ctx, lambda engine: engine.quest_info(query, plugin=plugin))
