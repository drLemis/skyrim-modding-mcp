"""Quest authoring MCP tools."""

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
    def skyrim_quest_create(
        ctx: Context[AppContext],
        target: str,
        editor_id: str | None = None,
        name: str | int | None = None,
        flags: int | list[str] | None = None,
        quest_flags: int | list[str] | None = None,
        priority: int | None = None,
        quest_type: int | str | None = None,
        form_version: int | None = None,
        event: str | None = None,
        filter: str | None = None,
        text_display_globals: list[Any] | None = None,
        conditions: list[Any] | None = None,
        dialogue_conditions: list[Any] | None = None,
        stages: list[dict[str, Any]] | None = None,
        objectives: list[dict[str, Any]] | None = None,
        aliases: list[dict[str, Any]] | None = None,
        scripts: list[Any] | None = None,
        fragments: list[dict[str, Any]] | None = None,
        fragment_file: str | None = None,
        vmad_operations: list[dict[str, Any]] | None = None,
        next_alias_id: int | None = None,
        form_id: str | int | None = None,
        symbol: str | None = None,
        masters: list[str] | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or create a QUST quest record with ordered stages, objectives, and aliases.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        editor_id sets the new QUST EditorID. name sets the FULL display name. flags (or quest_flags) sets quest data flags as an integer or names such as "Start Game Enabled" or "Run Once". priority sets the quest priority byte (0-255). quest_type sets the quest type as an integer or name such as "Main Quest", "Miscellaneous", or "Side Quest". form_version sets the DNAM form version byte. event sets the four-character ENAM event code. filter sets the FLTR object window filter. text_display_globals is a list of GLOB references stored in QTGL subrecords. conditions and dialogue_conditions are lists of CTDA condition objects or raw 32-byte payloads.
        stages is an ordered list of stage objects with stage (0-65535), flags (integer or names such as "Start Up Stage"), unknown, and log_entries. Log entries preserve list order and accept flags (integer or names "Complete Quest"/"Fail Quest"), complete_quest/fail_quest booleans, text (CNAM), conditions, and next_quest (NAM0, a QUST reference or $symbol).
        objectives is an ordered list of objective objects with objective (0-65535), flags, or_with_previous, display_text (NNAM), and targets. Each target accepts alias (integer alias id, alias name, or $aliasSymbol), flags, and conditions.
        aliases is an ordered list of alias objects. Each alias accepts alias (integer alias id), type ("reference" or "location"), name, symbol, flags, additional_flags, forced_reference, unique_actor, specific_location, location_alias_reference, create_reference_to_object, external_alias_reference, display_name, voice_type, conditions, and scripts. Alias scripts are stored in the QUST VMAD tail.
        scripts attaches record scripts with properties. fragments attaches stage fragments with stage, log_entry, scriptName, fragmentName, and fragment_file sets the fragment file name. vmad_operations appends raw VMAD edit operations. Symbolic references such as $quest, $npc, $topic, $scene, $alias, and $nextQuest resolve records and aliases created in the same plan. Required masters are added automatically and FormID/ESL rules are enforced. Invalid references, duplicate stage/objective/alias data, malformed conditions, scripts, fragments, or VMAD operations fail before any plan or target file changes.
        Pass plan_id to append this quest to an existing pending plan for the same plugin. The default returns a pending plan preview and does not write the target. apply=true applies the plan once after bethkit verification of the QUST fields, stage/objective/alias order and data, conditions, next-quest links, and VMAD decode.
        Returns planId, status, action, quest, stages, objectives, aliases, nextQuests, verification, formIdAllocations, symbolicReferences, addedMasters, preview, validation, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            return _guard(
                lambda: editing.create_quest(
                    target,
                    editor_id=editor_id,
                    name=name,
                    flags=flags,
                    quest_flags=quest_flags,
                    priority=priority,
                    quest_type=quest_type,
                    form_version=form_version,
                    event=event,
                    filter=filter,
                    text_display_globals=text_display_globals,
                    conditions=conditions,
                    dialogue_conditions=dialogue_conditions,
                    stages=stages,
                    objectives=objectives,
                    aliases=aliases,
                    scripts=scripts,
                    fragments=fragments,
                    fragment_file=fragment_file,
                    vmad_operations=vmad_operations,
                    next_alias_id=next_alias_id,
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
    def skyrim_quest_edit(
        ctx: Context[AppContext],
        target: str,
        quest: str | int | dict[str, Any],
        name: str | int | None = None,
        flags: int | list[str] | None = None,
        quest_flags: int | list[str] | None = None,
        priority: int | None = None,
        quest_type: int | str | None = None,
        form_version: int | None = None,
        event: str | None = None,
        filter: str | None = None,
        text_display_globals: list[Any] | None = None,
        conditions: list[Any] | None = None,
        dialogue_conditions: list[Any] | None = None,
        stages: list[dict[str, Any]] | None = None,
        objectives: list[dict[str, Any]] | None = None,
        aliases: list[dict[str, Any]] | None = None,
        order_stages: list[int] | None = None,
        remove_stages: list[int] | None = None,
        order_objectives: list[int] | None = None,
        remove_objectives: list[int] | None = None,
        remove_aliases: list[Any] | None = None,
        order_aliases: list[Any] | None = None,
        next_alias_id: int | None = None,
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
        """Plan or apply edits to an existing QUST quest and its ordered data.

        quest selects the existing QUST record by FormID, EditorID, plugin:FormID, $symbol, or reference object. Top-level fields update only when provided: name, flags (or quest_flags), priority, quest_type, form_version, event, filter, text_display_globals, conditions, and dialogue_conditions.
        stages is a list of stage edit objects. An entry with an existing stage index updates that stage's flags, unknown byte, or log_entries when provided; otherwise it creates a new stage appended in list order. remove_stages removes stages and order_stages lists every final stage in the desired order.
        objectives is a list of objective edit objects. An entry with an existing objective index updates its flags, or_with_previous, display_text, or targets when provided; otherwise it creates a new objective appended in list order. remove_objectives removes objectives and order_objectives lists every final objective in the desired order.
        aliases is a list of alias edit objects. An entry identifying an existing alias by alias id, alias name, or $aliasSymbol updates the provided fields; otherwise it creates a new alias appended in list order. remove_aliases removes aliases and order_aliases lists every final alias in the desired order. Aliases accept name, type, flags, additional_flags, conditions, object links, and scripts.
        scripts, fragments, fragment_file, and vmad_operations edit the QUST VMAD while preserving existing scripts, fragments, and alias script tables. Next-quest links and conditions accept symbolic references to records created in the same plan. Invalid references, duplicate data, malformed conditions, scripts, fragments, VMAD operations, or incomplete orders fail before any plan or target file changes.
        The default returns a pending plan preview and does not write the target. apply=true applies the plan once after bethkit verification.
        Returns planId, status, action, quest, stages, objectives, aliases, nextQuests, verification, formIdAllocations, symbolicReferences, addedMasters, preview, validation, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            kwargs: dict[str, Any] = {
                "target": target,
                "quest": quest,
                "masters": masters,
                "plan_id": plan_id,
                "apply": apply,
                "force": force,
                "allow_official_master": allow_official_master,
                "resolve_form_id": lambda query: _lookup(engine, query),
                "lookup_record": lambda query: _lookup(engine, query),
            }
            for key, value in (
                ("name", name),
                ("flags", flags),
                ("quest_flags", quest_flags),
                ("priority", priority),
                ("quest_type", quest_type),
                ("form_version", form_version),
                ("event", event),
                ("filter", filter),
                ("text_display_globals", text_display_globals),
                ("conditions", conditions),
                ("dialogue_conditions", dialogue_conditions),
                ("stages", stages),
                ("objectives", objectives),
                ("aliases", aliases),
                ("order_stages", order_stages),
                ("remove_stages", remove_stages),
                ("order_objectives", order_objectives),
                ("remove_objectives", remove_objectives),
                ("remove_aliases", remove_aliases),
                ("order_aliases", order_aliases),
                ("next_alias_id", next_alias_id),
                ("scripts", scripts),
                ("fragments", fragments),
                ("fragment_file", fragment_file),
                ("vmad_operations", vmad_operations),
                ("symbol", symbol),
            ):
                if value is not None:
                    kwargs[key] = value
            return _guard(lambda: editing.edit_quest(**kwargs))

        return call(ctx, run)
