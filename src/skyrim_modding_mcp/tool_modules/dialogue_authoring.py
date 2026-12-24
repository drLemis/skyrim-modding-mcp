"""Dialogue topic and response authoring MCP tools."""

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
    def skyrim_dialogue_create(
        ctx: Context[AppContext],
        target: str,
        editor_id: str | None = None,
        quest: str | int | dict[str, Any] | None = None,
        responses: list[dict[str, Any]] | None = None,
        name: str | int | None = None,
        prompt: str | int | None = None,
        priority: float | None = None,
        flags: int | list[str] | None = None,
        topic_flags: int | list[str] | None = None,
        category: int | str | None = None,
        subtype: int | None = None,
        subtype_name: str | None = None,
        branch: str | int | dict[str, Any] | None = None,
        form_id: str | int | None = None,
        symbol: str | None = None,
        masters: list[str] | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or create a DIAL dialogue topic with ordered INFO responses.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        editor_id sets the new DIAL EditorID. quest is a required QUST reference (FormID, EditorID, plugin:FormID, $symbol, or reference object). name (or prompt) sets the DIAL FULL display name. priority sets PNAM (default 50). flags (or topic_flags) sets topic flags as an integer or flag names such as "Do All Before Repeating". category accepts an integer or name such as Topic, Favor, Scene, Combat, Detection, Service, or Miscellaneous. subtype sets the DATA subtype integer. subtype_name sets the four-character SNAM code (default "CUST"). branch optionally sets BNAM to a DLBR reference.
        responses is an ordered list of response objects. Each response accepts text (or lines), speaker (or actor) as an NPC_ reference stored in ANAM, flags as an integer or names such as Goodbye or Say once, reset_hours, favor, prompt (RNAM), conditions (CTDA objects or raw 32-byte payloads), topic (TPIC), previous_info (PNAM), link_to (TCLT list), response_data (DNAM), walk_away_topic (TWAT), audio_output_override (ONAM), voice_path (authoring metadata for the external voice file path), scripts, fragments, fragment_file, vmad_operations, editor_id, form_id, and symbol. Response records are created in list order inside a type 7 topic children group labeled by the DIAL FormID, and DIAL TIFC is set to the response count.
        Symbolic references such as $quest, $npc, $topic, and $response resolve records created in the same plan, including forward references between responses. Required masters are added automatically and FormID/ESL rules are enforced. Invalid references, missing required data, and malformed conditions, scripts, fragments, or voice paths fail before any plan or target file changes.
        Pass plan_id to append this dialogue to an existing pending plan for the same plugin. The default returns a pending plan preview and does not write the target. apply=true applies the plan once after bethkit verification of the DIAL record, type 7 children group, INFO order, fields, conditions, links, VMAD, and TIFC.
        Returns planId, status, action, topic, responses, verification, formIdAllocations, symbolicReferences, addedMasters, preview, validation, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            return _guard(
                lambda: editing.create_dialogue(
                    target,
                    editor_id=editor_id,
                    name=name,
                    prompt=prompt,
                    priority=priority,
                    flags=flags,
                    topic_flags=topic_flags,
                    category=category,
                    subtype=subtype,
                    subtype_name=subtype_name,
                    branch=branch,
                    quest=quest,
                    responses=responses,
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
    def skyrim_dialogue_edit(
        ctx: Context[AppContext],
        target: str,
        topic: str | int | dict[str, Any],
        name: str | int | None = None,
        prompt: str | int | None = None,
        priority: float | None = None,
        flags: int | list[str] | None = None,
        topic_flags: int | list[str] | None = None,
        category: int | str | None = None,
        subtype: int | None = None,
        subtype_name: str | None = None,
        branch: str | int | dict[str, Any] | None = None,
        quest: str | int | dict[str, Any] | None = None,
        responses: list[dict[str, Any]] | None = None,
        order: list[Any] | None = None,
        remove_responses: list[Any] | None = None,
        symbol: str | None = None,
        masters: list[str] | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or apply edits to an existing DIAL topic and its INFO responses.

        topic selects the existing DIAL record by FormID, EditorID, plugin:FormID, $symbol, or reference object. Topic fields update only when provided: name (or prompt), priority, flags (or topic_flags), category, subtype, subtype_name, branch, and quest.
        responses is a list of response edit objects. An entry updates an existing response when it identifies one with response (or existing/ref), editor_id, or form_id; otherwise it creates a new INFO response appended to the topic children group. Existing responses accept text, lines, speaker, flags, reset_hours, favor, prompt, conditions, topic, previous_info, link_to, response_data, walk_away_topic, audio_output_override, voice_path, scripts, fragments, fragment_file, and vmad_operations. New responses accept the same fields as skyrim_dialogue_create responses, including symbol.
        remove_responses removes existing responses. order lists every final response in the desired order. DIAL TIFC is updated to match the final INFO children count. Symbolic references resolve records created in the same plan. Invalid references, missing required data, and malformed conditions, scripts, fragments, or voice paths fail before any plan or target file changes.
        The default returns a pending plan preview and does not write the target. apply=true applies the plan once after bethkit verification.
        Returns planId, status, action, topic, responses, addedResponses, updatedResponses, removedResponses, verification, formIdAllocations, symbolicReferences, addedMasters, preview, validation, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            kwargs: dict[str, Any] = {
                "target": target,
                "topic": topic,
                "responses": responses,
                "order": order,
                "remove_responses": remove_responses,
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
                ("name", name),
                ("prompt", prompt),
                ("priority", priority),
                ("flags", flags),
                ("topic_flags", topic_flags),
                ("category", category),
                ("subtype", subtype),
                ("subtype_name", subtype_name),
                ("branch", branch),
                ("quest", quest),
            ):
                if value is not None:
                    kwargs[key] = value
            return _guard(lambda: editing.edit_dialogue(**kwargs))

        return call(ctx, run)
