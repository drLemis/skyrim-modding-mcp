"""Interior cell cloning MCP tool."""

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
    def skyrim_cell_clone(
        ctx: Context[AppContext],
        target: str,
        source: str | int | None = None,
        cell: str | int | None = None,
        source_plugin: str | None = None,
        editor_id: str | None = None,
        name: str | int | None = None,
        flags: int | None = None,
        form_id: str | int | None = None,
        interior_block: int | None = None,
        interior_subblock: int | None = None,
        lighting: dict[str, Any] | list[int] | str | None = None,
        lighting_template: str | int | None = None,
        water_height: float | None = None,
        water: str | int | None = None,
        location: str | int | None = None,
        image_space: str | int | None = None,
        include_signatures: list[str] | str | None = None,
        exclude_signatures: list[str] | str | None = None,
        fields: list[dict[str, Any]] | None = None,
        operations: list[dict[str, Any]] | None = None,
        record_flags: int | None = None,
        form_version: int | None = None,
        symbol: str | None = None,
        masters: list[str] | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or clone an interior CELL record with its child groups and references.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        source sets the interior CELL to clone. Use a CELL EditorID, a FormID, or a "Plugin.esp:FormID" string. cell is an alias for source. source_plugin names the source plugin when the source value is local to that plugin.
        The source must be an interior CELL. The new CELL is placed in the CELL top group with the source block and sub-block labels. interior_block and interior_subblock override the labels.
        The clone copies the source CELL subrecords and the type 6 cell children group. It copies the type 8 persistent, type 9 temporary, and type 10 visible-distant child groups. Each copied REFR, ACHR, or other supported placed reference gets a new local FormID. The clone keeps the base object, position, rotation, scale, record flags, group placement, and raw subrecords.
        Internal FormID links between copied records are remapped. This covers NAME base objects, XOWN owner, XESP enable parent, XTEL teleport destination, XLKR linked references, XLOC lock key, XEZN encounter zone, XEMI emittance, and XMBR multi-bound reference. External FormID links are preserved with required masters. FormID links that cannot be mapped safely are reported in unresolved.
        include_signatures copies only the listed reference signatures. exclude_signatures skips the listed reference signatures. Unsupported or unsafe records are skipped and reported in skipped. The clone does not corrupt the cell silently.
        editor_id sets the new CELL Editor ID and defaults to the source Editor ID with a _Clone suffix. name, flags, lighting, water_height, lighting_template, water, location, and image_space override copied CELL fields. fields or operations apply extra edits to the new CELL record. symbol defines a plan symbol such as "$cell".
        Required masters are added automatically. The new CELL and its references use local FormIDs in the target plugin. Light plugins keep their local range 0x800-0xFFF.
        The default returns a pending plan preview and does not write the target. Pass plan_id to append the clone to a pending plan for the same plugin. apply=True applies the plan in one call. The draft is reopened with bethkit and verified before apply.
        Returns planId, status, action, cell, cellClone, groupStructure, references, formIdMap, remappedLinks, skipped, unresolved, verification, formId, addedMasters, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            def lookup(query: Any) -> Any:
                return resolve_lookup(engine, query)

            return _guard(
                lambda: editing.clone_cell(
                    target,
                    source=source,
                    cell=cell,
                    source_plugin=source_plugin,
                    editor_id=editor_id,
                    name=name,
                    flags=flags,
                    form_id=form_id,
                    interior_block=interior_block,
                    interior_subblock=interior_subblock,
                    lighting=lighting,
                    lighting_template=lighting_template,
                    water_height=water_height,
                    water=water,
                    location=location,
                    image_space=image_space,
                    include_signatures=include_signatures,
                    exclude_signatures=exclude_signatures,
                    fields=fields,
                    operations=operations,
                    record_flags=record_flags,
                    form_version=form_version,
                    symbol=symbol,
                    masters=masters,
                    plan_id=plan_id,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                    resolve_form_id=lookup,
                    lookup_record=lookup,
                )
            )

        return call(ctx, run)
