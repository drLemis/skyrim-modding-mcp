"""Load door and portal authoring MCP tools."""

from __future__ import annotations

from typing import Any, Callable

from mcp.server.mcpserver import Context

from .. import editing
from ..editing import EditingError
from ..server import AppContext
from ._lookup import resolve_lookup


def _guard(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return fn()
    except EditingError as exc:
        return exc.to_dict()


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=MUTATES)
    def skyrim_door_create(
        ctx: Context[AppContext],
        target: str,
        editor_id: str | None = None,
        name: str | int | None = None,
        template: Any = None,
        template_plugin: str | None = None,
        subrecords: list[Any] | None = None,
        fields: list[dict[str, Any]] | None = None,
        operations: list[dict[str, Any]] | None = None,
        form_id: str | int | None = None,
        flags: int | None = None,
        form_version: int | None = None,
        symbol: str | None = None,
        masters: list[str] | None = None,
        exterior: dict[str, Any] | None = None,
        interior: dict[str, Any] | None = None,
        exterior_cell: str | int | None = None,
        exterior_position: Any = None,
        exterior_rotation: Any = None,
        exterior_destination_position: Any = None,
        exterior_destination_rotation: Any = None,
        exterior_persistent: bool | None = None,
        exterior_editor_id: str | None = None,
        exterior_form_id: str | int | None = None,
        exterior_symbol: str | None = None,
        interior_cell: str | int | None = None,
        interior_position: Any = None,
        interior_rotation: Any = None,
        interior_destination_position: Any = None,
        interior_destination_rotation: Any = None,
        interior_persistent: bool | None = None,
        interior_editor_id: str | None = None,
        interior_form_id: str | int | None = None,
        interior_symbol: str | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or create a DOOR base record and optionally place a linked load-door pair.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        template clones an existing DOOR record from the target plugin, template_plugin, or the active index; template_plugin names the source plugin. subrecords builds the DOOR record from raw subrecord specs when template is omitted. A DOOR base needs an Editor ID (editor_id or EDID) and a nonempty model (MODL/MODS) or display name (FULL). name sets the FULL display name as inline text for a non-localized plugin or as a 32-bit string table ID for a localized plugin. fields and operations apply extra record edits.
        symbol defines a plan symbol for the DOOR base record. form_id requests an explicit local FormID; otherwise the allocator picks an unused local ID and respects light plugin 0x800-0xFFF limits. masters lists extra master plugin names.
        exterior and interior are optional door-reference objects or flat exterior_*/interior_* arguments. Each accepts cell (EditorID, FormID, plugin:FormID, or plan symbol), position as an x/y/z object or three-number list, optional rotation, optional destination_position and destination_rotation, persistent (default true), editor_id, form_id, symbol, and scale. Omitting a side's destination transform defaults it to the other side's position and rotation. Supplying only one side fails.
        Each side creates a REFR record with NAME set to the new DOOR base, DATA holding position and rotation, XSCL scale, and a 32-byte XTEL payload whose destination is the opposite door reference FormID with its destination position, rotation, and 4-byte teleport flags (0 by default; set teleport_flags in a side object to override). Persistent references set flags 0x400 and go into the type 8 cell children group; temporary references use the type 9 group.
        The default returns a pending plan preview and writes nothing. apply=True applies the plan once. The staged draft is reopened with the raw parser and bethkit before apply to verify the DOOR base, both REFR records, cell group placement, XTEL payloads, reciprocal destinations, and masters.
        Returns planId, status, action, formId, rawFormId, editorId, door, exterior, interior, doors, xtel, groupStructure, verification, preview, validation, mastersBefore, mastersAfter, addedMasters, formIdAllocations, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            def lookup(query: Any) -> Any:
                return resolve_lookup(engine, query)

            return _guard(
                lambda: editing.create_door(
                    target,
                    editor_id=editor_id,
                    name=name,
                    template=template,
                    template_plugin=template_plugin,
                    subrecords=subrecords,
                    fields=fields,
                    operations=operations,
                    form_id=form_id,
                    flags=flags,
                    form_version=form_version,
                    symbol=symbol,
                    masters=masters,
                    exterior=exterior,
                    interior=interior,
                    exterior_cell=exterior_cell,
                    exterior_position=exterior_position,
                    exterior_rotation=exterior_rotation,
                    exterior_destination_position=exterior_destination_position,
                    exterior_destination_rotation=exterior_destination_rotation,
                    exterior_persistent=exterior_persistent,
                    exterior_editor_id=exterior_editor_id,
                    exterior_form_id=exterior_form_id,
                    exterior_symbol=exterior_symbol,
                    interior_cell=interior_cell,
                    interior_position=interior_position,
                    interior_rotation=interior_rotation,
                    interior_destination_position=interior_destination_position,
                    interior_destination_rotation=interior_destination_rotation,
                    interior_persistent=interior_persistent,
                    interior_editor_id=interior_editor_id,
                    interior_form_id=interior_form_id,
                    interior_symbol=interior_symbol,
                    plan_id=plan_id,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                    resolve_form_id=lookup,
                    lookup_record=lookup,
                )
            )

        return call(ctx, run)

    @mcp.tool(annotations=MUTATES)
    def skyrim_door_link(
        ctx: Context[AppContext],
        target: str,
        door_a: Any = None,
        door_b: Any = None,
        first: Any = None,
        second: Any = None,
        destination_a: Any = None,
        destination_b: Any = None,
        a_destination_position: Any = None,
        a_destination_rotation: Any = None,
        b_destination_position: Any = None,
        b_destination_rotation: Any = None,
        first_destination_position: Any = None,
        first_destination_rotation: Any = None,
        second_destination_position: Any = None,
        second_destination_rotation: Any = None,
        replace: bool = False,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or write reciprocal XTEL load-door links between two existing door REFR records.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        door_a and door_b identify two existing REFR records in the target plugin by EditorID, FormID, plugin:FormID, or plan symbol. Each must use a DOOR base record; non-door references, self links, missing references, and references outside the target plugin fail before writing.
        destination_a and destination_b optionally override each side's XTEL destination position/rotation. They accept a position list/object, or an object with position and rotation keys. When omitted, each side's destination uses the opposite door reference DATA position and rotation.
        Writing updates or inserts only the 32-byte XTEL payload on both REFR records and preserves every other subrecord, record flag, and header byte. Existing 32-byte XTEL teleport flags are preserved when relinking. An existing XTEL pointing to a different door fails unless replace=True; replace=True relinks both sides. Malformed or legacy 28-byte XTEL payloads fail unless replace=True.
        The default returns a pending plan preview and writes nothing. apply=True applies the plan once. The staged draft is reopened with the raw parser and bethkit to verify both XTEL payloads, reciprocal FormIDs, unchanged non-XTEL subrecords, and masters.
        Returns planId, status, action, door_a, door_b, links, xtel, reciprocal, verification, preview, validation, mastersBefore, mastersAfter, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            def lookup(query: Any) -> Any:
                return resolve_lookup(engine, query)

            return _guard(
                lambda: editing.link_doors(
                    target,
                    door_a=door_a,
                    door_b=door_b,
                    first=first,
                    second=second,
                    destination_a=destination_a,
                    destination_b=destination_b,
                    a_destination_position=a_destination_position,
                    a_destination_rotation=a_destination_rotation,
                    b_destination_position=b_destination_position,
                    b_destination_rotation=b_destination_rotation,
                    first_destination_position=first_destination_position,
                    first_destination_rotation=first_destination_rotation,
                    second_destination_position=second_destination_position,
                    second_destination_rotation=second_destination_rotation,
                    replace=replace,
                    plan_id=plan_id,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                    resolve_form_id=lookup,
                    lookup_record=lookup,
                )
            )

        return call(ctx, run)
