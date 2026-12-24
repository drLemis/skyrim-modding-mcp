"""NPC creation and placement MCP tool."""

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
    def skyrim_npc_create(
        ctx: Context[AppContext],
        target: str,
        template: str | int | dict[str, Any] | None = None,
        template_plugin: str | None = None,
        editor_id: str | None = None,
        name: str | int | None = None,
        form_id: str | int | None = None,
        race: str | int | dict[str, Any] | None = None,
        class_id: str | int | dict[str, Any] | None = None,
        npc_class: str | int | dict[str, Any] | None = None,
        class_: str | int | dict[str, Any] | None = None,
        factions: list[Any] | None = None,
        outfit: str | int | dict[str, Any] | None = None,
        default_outfit: str | int | dict[str, Any] | None = None,
        inventory: list[Any] | None = None,
        items: list[Any] | None = None,
        spells: list[Any] | None = None,
        perks: list[Any] | None = None,
        packages: list[Any] | None = None,
        keywords: list[Any] | None = None,
        voice: str | int | dict[str, Any] | None = None,
        ai_data: dict[str, Any] | None = None,
        ai: dict[str, Any] | None = None,
        configuration: dict[str, Any] | None = None,
        acbs: dict[str, Any] | None = None,
        placement: dict[str, Any] | None = None,
        cell: str | int | dict[str, Any] | None = None,
        position: dict[str, Any] | list[float] | None = None,
        coordinates: dict[str, Any] | list[float] | None = None,
        rotation: dict[str, Any] | list[float] | None = None,
        scale: float | None = None,
        persistent: bool | None = None,
        placement_editor_id: str | None = None,
        placement_symbol: str | None = None,
        masters: list[str] | None = None,
        symbol: str | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or create a new NPC_ record from a template NPC record.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        template selects the source NPC_ record by EditorID, FormID, "Plugin.esp:FormID" string, or an object with plugin, record, formId, or editorId. template_plugin selects the plugin that contains the template record. The template must resolve to an NPC_ record. The call clones template subrecords such as OBND, ACBS, DATA, DNAM, NAM5, NAM6, NAM7, NAM8, QNAM, face data, and tint data.
        editor_id sets the new EDID. name sets the FULL display name. For localized plugins, pass name as a 32-bit string table ID integer. form_id requests a local object ID or local FormID; otherwise the allocator picks an unused local FormID that follows the full or light plugin range. symbol defines a plan symbol such as $hero.
        race sets RNAM to a RACE reference. class_id (or npc_class or class_) sets CNAM to a CLAS reference. outfit (or default_outfit) sets DOFT to an OTFT reference. voice sets VTCK to a VTYP reference.
        factions replaces SNAM entries. Each entry is a FACT reference or an object with a faction reference and optional rank from -128 to 127 (default 0).
        inventory (or items) replaces COCT and CNTO entries. Each entry is an item reference or an object with an item reference and optional count (default 1). Item references accept common item signatures such as MISC, WEAP, ARMO, ALCH, BOOK, INGR, KEYM, and LVLI.
        spells replaces SPLO entries with SPEL references. perks replaces PRKR entries with PERK references and optional rank from 0 to 255 (default 1). packages replaces PKID entries with PACK references. keywords replaces KSIZ and KWDA entries with KYWD references.
        ai_data (or ai) sets AIDT fields: aggression, confidence, energy_level, responsibility, mood, assistance, aggro_radius_behavior, warn, warn_attack, and attack. aggression, confidence, responsibility, mood, assistance, and aggro_radius_behavior accept integers or names. configuration (or acbs) sets ACBS configuration fields such as flags, magicka_offset, stamina_offset, level, calc_min_level, calc_max_level, speed_multiplier, disposition_base, template_flags, health_offset, and bleedout_override.
        All references resolve through the target plugin draft, the active index lookup rules, and plan symbols. Referenced record types are validated when index or local metadata is available. A missing reference or wrong record type returns a structured error before a plan or target file changes.
        Optional placement accepts cell plus position or coordinates, rotation, scale, persistent, and optional placement_editor_id and placement_symbol. The cell must exist in the target draft or a plan symbol cell. Placement appends a reference placement step to the same plan using the created NPC as the base object, which creates an ACHR reference in the chosen cell. Non-finite or invalid transforms, invalid persistent flags, and missing or non-CELL placement references fail before writing.
        Pass plan_id to append this NPC to an existing pending plan for the same plugin. Required masters are added automatically. The default returns a pending plan preview and does not write the target. apply=true applies the plan once after the staged draft is reopened with bethkit and verified for the NPC record, edited groups and counts, and placement record and groups.
        Returns planId, status, action, record, npc, npcCreate, formId, editorId, symbolic references, formIdAllocations, placement, referencePlace, verification, preview, validation, addedMasters, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            return _guard(
                lambda: editing.create_npc(
                    target,
                    template=template,
                    template_plugin=template_plugin,
                    editor_id=editor_id,
                    name=name,
                    form_id=form_id,
                    race=race,
                    class_id=class_id,
                    npc_class=npc_class,
                    class_=class_,
                    factions=factions,
                    outfit=outfit,
                    default_outfit=default_outfit,
                    inventory=inventory,
                    items=items,
                    spells=spells,
                    perks=perks,
                    packages=packages,
                    keywords=keywords,
                    voice=voice,
                    ai_data=ai_data,
                    ai=ai,
                    configuration=configuration,
                    acbs=acbs,
                    placement=placement,
                    cell=cell,
                    position=position,
                    coordinates=coordinates,
                    rotation=rotation,
                    scale=scale,
                    persistent=persistent,
                    placement_editor_id=placement_editor_id,
                    placement_symbol=placement_symbol,
                    masters=masters,
                    symbol=symbol,
                    plan_id=plan_id,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                    resolve_form_id=lambda query: _lookup(engine, query),
                    lookup_record=lambda query: _lookup(engine, query),
                )
            )

        return call(ctx, run)
