"""Scene authoring MCP tools."""

from __future__ import annotations

from typing import Any, Callable

from mcp.server.mcpserver import Context

from .. import editing
from ..editing import EditingError
from ..server import AppContext


def _guard(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return fn()
    except EditingError as exc:
        return exc.to_dict()


def _lookup(engine: Any, query: Any) -> Any:
    lock = getattr(engine, "lock", None)
    if lock is not None:
        with lock:
            return engine._resolve_identity(query)
    return engine._resolve_identity(query)


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=MUTATES)
    def skyrim_scene_create(
        ctx: Context[AppContext],
        target: str,
        editor_id: str | None = None,
        flags: int | list[str] | None = None,
        quest: str | int | dict[str, Any] | None = None,
        actors: list[dict[str, Any]] | None = None,
        phases: list[dict[str, Any]] | None = None,
        actions: list[dict[str, Any]] | None = None,
        conditions: list[Any] | None = None,
        actor_behavior_settings: dict[str, Any] | list[Any] | None = None,
        scripts: list[Any] | None = None,
        fragments: list[dict[str, Any]] | None = None,
        fragment_file: str | None = None,
        vmad_operations: list[dict[str, Any]] | None = None,
        form_id: str | int | None = None,
        symbol: str | None = None,
        masters: list[str] | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or create a SCEN scene record with ordered actors, phases, and actions.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        editor_id sets the new SCEN EditorID. flags sets scene flags as an integer or names such as "Begin on Quest Start", "Stop Quest on End", "Show All Text", "Repeat Conditions While True", or "Interruptible". quest sets the linked QUST quest reference (FormID, EditorID, plugin:FormID, $symbol, or reference object).
        actors is an ordered list of actor objects. Each actor accepts actor_id (SCEN ALID value), alias (quest alias id or alias name), npc (NPC_ or REFR reference matched to a quest alias), flags (integer or names such as "Optional"), and behaviour_flags (integer or names such as "Death End" or "Combat Pause"). Actor IDs are derived from the linked quest alias when alias or npc is given. Actions referencing actors must match a declared actor ID or alias name.
        phases is an ordered list of phase objects with name, editor_width (WNAM), start_conditions, and completion_conditions. Conditions accept CTDA objects (operator, comparisonValue, function, parameter1/2/3, runOn, reference, parameter1Ref/parameter2Ref, stringParameter2, stringParameter1) or raw 32-byte payloads. Phase index is its zero-based list position and is preserved in order.
        actions is an ordered list of action objects with type ("Dialogue", "Package", or "Timer"), name, actor (actor ID or alias name) or actor_id, index (action index, defaults to list order), flags, start_phase, end_phase, and type-specific fields. Dialogue actions require topic (DIAL or INFO reference) or response (INFO reference) and accept headtrack_actor_id, looping_max, looping_min, emotion_type, and emotion_value. Package actions require packages (PACK references). Timer actions require duration_seconds. Action conditions and fragments are not representable in SCEN action subrecords; put conditions on the scene or phase and fragments in SCEN VMAD phase fragments.
        conditions sets top-level SCEN start conditions. actor_behavior_settings sets VNAM as an object with death, combat, dialogue, and observe_combat values (names or integers) or a four-item list. scripts attaches SCEN scripts with properties. fragments attaches SCEN VMAD fragments with kind ("begin", "end", or "phase"), scriptName, fragmentName, and for phase fragments phase and phaseFlag (1 start, 2 completion). fragment_file sets the VMAD fragment file name and vmad_operations appends raw VMAD edit operations.
        Symbolic references such as $quest, $npc, $topic, $scene, and $response resolve records created in the same plan. Required masters are added automatically and FormID/ESL rules are enforced. Invalid actor, dialogue, phase, quest, package, condition, script, fragment, or VMAD links fail before any plan or target file changes.
        Pass plan_id to append this scene to an existing pending plan for the same plugin. The default returns a pending plan preview and does not write the target. apply=true applies the plan once after bethkit verification of the SCEN fields, actor/phase/action order and links, conditions, and VMAD decode.
        Returns planId, status, action, scene, actors, phases, actions, dialogueLinks, verification, formIdAllocations, symbolicReferences, addedMasters, preview, validation, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            return _guard(
                lambda: editing.create_scene(
                    target,
                    editor_id=editor_id,
                    flags=flags,
                    quest=quest,
                    actors=actors,
                    phases=phases,
                    actions=actions,
                    conditions=conditions,
                    actor_behavior_settings=actor_behavior_settings,
                    scripts=scripts,
                    fragments=fragments,
                    fragment_file=fragment_file,
                    vmad_operations=vmad_operations,
                    form_id=form_id,
                    symbol=symbol,
                    masters=masters,
                    plan_id=plan_id,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                    resolve_form_id=lambda query: _lookup(engine, query),
                    lookup_record=lambda query: _lookup(engine, query),
                )
            )

        return call(ctx, run)

    @mcp.tool(annotations=MUTATES)
    def skyrim_scene_edit(
        ctx: Context[AppContext],
        target: str,
        scene: str | int | dict[str, Any],
        flags: int | list[str] | None = None,
        quest: str | int | dict[str, Any] | None = None,
        actors: list[dict[str, Any]] | None = None,
        remove_actors: list[Any] | None = None,
        phases: list[dict[str, Any]] | None = None,
        actions: list[dict[str, Any]] | None = None,
        remove_actions: list[Any] | None = None,
        order_actions: list[Any] | None = None,
        conditions: list[Any] | None = None,
        actor_behavior_settings: dict[str, Any] | list[Any] | None = None,
        scripts: list[Any] | None = None,
        fragments: list[dict[str, Any]] | None = None,
        fragment_file: str | None = None,
        vmad_operations: list[dict[str, Any]] | None = None,
        symbol: str | None = None,
        masters: list[str] | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or apply edits to an existing SCEN scene and its ordered data.

        scene selects the existing SCEN record by FormID, EditorID, plugin:FormID, $symbol, or reference object. Top-level fields update only when provided: flags, quest, conditions, and actor_behavior_settings.
        actors is a list of actor edit objects. An entry updates an existing actor when it identifies one with existing (actor ID or alias name) or a matching actor_id; otherwise it appends a new actor. New actors accept the same actor_id, alias, npc, flags, and behaviour_flags fields as skyrim_scene_create. remove_actors removes actors by actor ID or alias name.
        phases is a list of phase edit objects. An entry with an existing positional index updates that phase's name, editor_width, start_conditions, or completion_conditions when provided; an entry with new=true or no index appends a new phase in list order. Existing phase order and indices are preserved.
        actions is a list of action edit objects. An entry updates an existing action when it identifies one with existing (action index or name), position (current list order), or a matching index; otherwise it appends a new action. New actions accept the same fields as skyrim_scene_create actions. remove_actions removes actions by index or name. order_actions lists every final action in the desired order. The last action index is recomputed from the final ordered actions.
        scripts, fragments, fragment_file, and vmad_operations edit the SCEN VMAD while preserving existing scripts and fragments. Symbolic references resolve records created in the same plan. Invalid actor, dialogue, phase, quest, package, condition, script, fragment, or VMAD links fail before any plan or target file changes.
        The default returns a pending plan preview and does not write the target. apply=true applies the plan once after bethkit verification.
        Returns planId, status, action, scene, actors, phases, actions, dialogueLinks, verification, formIdAllocations, symbolicReferences, addedMasters, preview, validation, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            kwargs: dict[str, Any] = {
                "target": target,
                "scene": scene,
                "remove_actors": remove_actors,
                "remove_actions": remove_actions,
                "order_actions": order_actions,
                "symbol": symbol,
                "masters": masters,
                "plan_id": plan_id,
                "apply": apply,
                "force": force,
                "allow_official_master": allow_official_master,
                "resolve_form_id": lambda query: _lookup(engine, query),
                "lookup_record": lambda query: _lookup(engine, query),
            }
            for key, value in (
                ("flags", flags),
                ("quest", quest),
                ("actors", actors),
                ("phases", phases),
                ("actions", actions),
                ("conditions", conditions),
                ("actor_behavior_settings", actor_behavior_settings),
                ("scripts", scripts),
                ("fragments", fragments),
                ("fragment_file", fragment_file),
                ("vmad_operations", vmad_operations),
            ):
                if value is not None:
                    kwargs[key] = value
            return _guard(lambda: editing.edit_scene(**kwargs))

        return call(ctx, run)
