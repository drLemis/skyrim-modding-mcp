"""Package (PACK) creation, editing, and NPC linking MCP tools."""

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
    def skyrim_package_create(
        ctx: Context[AppContext],
        target: str,
        template: str | int | dict[str, Any] | None = None,
        template_plugin: str | None = None,
        editor_id: str | None = None,
        form_id: str | int | None = None,
        symbol: str | None = None,
        package_type: str | int | None = None,
        is_template: bool | None = None,
        flags: int | str | list[str] | dict[str, bool] | None = None,
        interrupt_override: str | int | None = None,
        preferred_speed: str | int | None = None,
        interrupt_flags: int | str | list[str] | dict[str, bool] | None = None,
        schedule: dict[str, Any] | None = None,
        month: int | None = None,
        day_of_week: str | int | None = None,
        date: int | None = None,
        hour: int | None = None,
        minute: int | None = None,
        duration: int | None = None,
        conditions: list[dict[str, Any]] | None = None,
        locations: list[dict[str, Any]] | None = None,
        targets: list[dict[str, Any]] | None = None,
        data_inputs: list[dict[str, Any]] | None = None,
        procedures: list[dict[str, Any]] | None = None,
        procedure_data: list[dict[str, Any]] | None = None,
        owner_quest: str | int | dict[str, Any] | None = None,
        xnam: int | None = None,
        package_version: int | None = None,
        template_package: str | int | dict[str, Any] | None = None,
        on_begin: dict[str, Any] | None = None,
        on_end: dict[str, Any] | None = None,
        on_change: dict[str, Any] | None = None,
        link_npc: str | int | dict[str, Any] | list[Any] | None = None,
        masters: list[str] | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or create a PACK AI package record.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        template optionally clones an existing PACK record by EditorID, FormID, "Plugin.esp:FormID", or an object with plugin/record/formId/editorId. template_plugin selects the source plugin. When the cloned template is a Package Template (PKDT type 19), PKCU Package Template is linked to it by default.
        package_type selects "package" (18) or "template" (19). is_template is a boolean alias. flags sets PKDT general flags by mask or names. interrupt_override, preferred_speed, and interrupt_flags set PKDT fields.
        schedule sets PSDT month, day_of_week, date, hour, minute, duration. Individual month/day_of_week/date/hour/minute/duration arguments override the template or the schedule object.
        locations adds Location data inputs with PLDT values. Each location object uses type names such as near_reference, in_cell, near_package_start, near_editor_location, object_id, object_type, near_linked_reference, alias_reference, alias_location, or near_self, plus reference/cell/keyword/alias and radius.
        targets adds SingleRef or TargetSelector data inputs with PTDA values. Each target object uses type such as specific_reference, object_id, object_type, linked_reference, ref_alias, or self, plus target/reference/object_type/alias and optional count.
        data_inputs adds generic public data inputs (Bool, Float, Int, ObjectList, Topic, Location, SingleRef, TargetSelector) with optional activity_id and name. On create, locations, targets, and data_inputs can be combined and are added in that order.
        procedures sets the Procedure Tree. Each branch uses branch_type Procedure, Sequence, Random, Simultaneous, or Stacked. Procedure branches use procedure_type, flags, data_inputs, and optional conditions. Container branches use branches and optional flags.
        conditions sets header CTDA conditions with type, comparison_value or global, function, parameter_1, parameter_2, run_on, reference, and parameter_3.
        owner_quest sets QNAM. template_package sets PKCU Package Template. xnam sets the XNAM marker. package_version sets the PKCU version counter. on_begin, on_end, and on_change set event idle references and topics.
        All references resolve through the target plugin draft, active index lookup, and plan symbols. Missing references, wrong signatures, invalid schedules, and invalid target or procedure data fail before a plan or target file changes.
        link_npc accepts an NPC reference, $symbol, or list. Each linked NPC keeps its existing PKID packages and receives the new package FormID. The NPC must exist in the target plugin draft or be created earlier in the same plan.
        Pass plan_id to append this package to an existing pending plan for the same plugin. Required masters are added automatically. FormIDs follow full and light plugin allocation rules.
        The default returns a pending plan preview and does not write the target. apply=true applies the plan once after the staged draft is reopened with bethkit and verified for PACK fields, PKCU count, schedule, targets, procedures, conditions, and NPC PKID links.
        Returns planId, status, action, record, package, packageCreate, formId, editorId, symbolic references, verification, preview, validation, addedMasters, npcLinks, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            return _guard(
                lambda: editing.create_package(
                    target,
                    template=template,
                    template_plugin=template_plugin,
                    editor_id=editor_id,
                    form_id=form_id,
                    symbol=symbol,
                    package_type=package_type,
                    is_template=is_template,
                    flags=flags,
                    interrupt_override=interrupt_override,
                    preferred_speed=preferred_speed,
                    interrupt_flags=interrupt_flags,
                    schedule=schedule,
                    month=month,
                    day_of_week=day_of_week,
                    date=date,
                    hour=hour,
                    minute=minute,
                    duration=duration,
                    conditions=conditions,
                    locations=locations,
                    targets=targets,
                    data_inputs=data_inputs,
                    procedures=procedures,
                    procedure_data=procedure_data,
                    owner_quest=owner_quest,
                    xnam=xnam,
                    package_version=package_version,
                    template_package=template_package,
                    on_begin=on_begin,
                    on_end=on_end,
                    on_change=on_change,
                    link_npc=link_npc,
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
    def skyrim_package_edit(
        ctx: Context[AppContext],
        target: str,
        record: str | int | dict[str, Any],
        package_type: str | int | None = None,
        is_template: bool | None = None,
        flags: int | str | list[str] | dict[str, bool] | None = None,
        interrupt_override: str | int | None = None,
        preferred_speed: str | int | None = None,
        interrupt_flags: int | str | list[str] | dict[str, bool] | None = None,
        schedule: dict[str, Any] | None = None,
        month: int | None = None,
        day_of_week: str | int | None = None,
        date: int | None = None,
        hour: int | None = None,
        minute: int | None = None,
        duration: int | None = None,
        conditions: list[dict[str, Any]] | None = None,
        locations: list[dict[str, Any]] | None = None,
        targets: list[dict[str, Any]] | None = None,
        data_inputs: list[dict[str, Any]] | None = None,
        procedures: list[dict[str, Any]] | None = None,
        procedure_data: list[dict[str, Any]] | None = None,
        owner_quest: str | int | dict[str, Any] | None = None,
        xnam: int | None = None,
        package_version: int | None = None,
        template_package: str | int | dict[str, Any] | None = None,
        on_begin: dict[str, Any] | None = None,
        on_end: dict[str, Any] | None = None,
        on_change: dict[str, Any] | None = None,
        link_npc: str | int | dict[str, Any] | list[Any] | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Edit an existing PACK AI package and preview by default.

        record selects the PACK record by EditorID, FormID, "Plugin.esp:FormID", or object with plugin/record/formId/editorId.
        schedule and individual month/day_of_week/date/hour/minute/duration arguments update PSDT. flags, interrupt_override, preferred_speed, and interrupt_flags update PKDT. package_type or is_template changes the package template flag.
        conditions replaces header CTDA conditions. locations replaces Location data inputs, targets replaces SingleRef/TargetSelector inputs, and data_inputs replaces the full public data input list with automatic PKCU count alignment. Pass data_inputs alone, not with locations or targets.
        procedures replaces the Procedure Tree and procedure_data replaces Procedure Data. owner_quest, xnam, package_version, template_package, and event arguments update QNAM, XNAM, PKCU, and event blocks.
        link_npc adds this package FormID to NPC PKID lists while preserving their existing packages. References resolve through the target plugin draft, active index lookup, and plan symbols.
        Invalid schedules, conditions, locations, targets, procedures, or NPC links fail with a structured error before a plan is created or the target is written.
        The default returns a pending preview plan without writing. Pass plan_id to add the edit to an existing plan. apply=true applies once after bethkit verification.
        Returns planId, status, action, record, package, packageEdit, changes, verification, preview, validation, addedMasters, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            return _guard(
                lambda: editing.edit_package(
                    target,
                    record,
                    package_type=package_type,
                    is_template=is_template,
                    flags=flags,
                    interrupt_override=interrupt_override,
                    preferred_speed=preferred_speed,
                    interrupt_flags=interrupt_flags,
                    schedule=schedule,
                    month=month,
                    day_of_week=day_of_week,
                    date=date,
                    hour=hour,
                    minute=minute,
                    duration=duration,
                    conditions=conditions,
                    locations=locations,
                    targets=targets,
                    data_inputs=data_inputs,
                    procedures=procedures,
                    procedure_data=procedure_data,
                    owner_quest=owner_quest,
                    xnam=xnam,
                    package_version=package_version,
                    template_package=template_package,
                    on_begin=on_begin,
                    on_end=on_end,
                    on_change=on_change,
                    link_npc=link_npc,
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
    def skyrim_package_link(
        ctx: Context[AppContext],
        target: str,
        package: str | int | dict[str, Any],
        npc: str | int | dict[str, Any] | list[Any],
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Link an existing PACK package to one or more NPC records.

        package selects the PACK record by EditorID, FormID, or reference object. npc accepts an NPC reference, $symbol, or list. Existing NPC PKID packages are preserved and the package FormID is appended once. The NPC must be local to the target plugin draft or created in the same plan.
        The default returns a pending preview plan without writing. Pass plan_id to compose into an existing plan, or apply=true to write once after bethkit verification.
        Returns planId, status, action, package, npcLinks, verification, preview, validation, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            return _guard(
                lambda: editing.link_package(
                    target,
                    package,
                    npc,
                    plan_id=plan_id,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                    resolve_form_id=lambda query: _lookup(engine, query),
                    lookup_record=lambda query: _lookup(engine, query),
                )
            )

        return call(ctx, run)
