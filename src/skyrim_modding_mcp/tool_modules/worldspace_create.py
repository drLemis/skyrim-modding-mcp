"""Worldspace creation MCP tool with WRLD record and children group."""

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


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=MUTATES)
    def skyrim_worldspace_create(
        ctx: Context[AppContext],
        target: str,
        name: str | int | None = None,
        editor_id: str | None = None,
        form_id: str | int | None = None,
        template: str | int | dict[str, Any] | None = None,
        template_plugin: str | None = None,
        flags: int | None = None,
        climate: str | int | None = None,
        water: str | int | None = None,
        lod_water_type: str | int | None = None,
        lod_water_height: float | None = None,
        land_data: dict[str, Any] | list[int] | str | None = None,
        map_data: dict[str, Any] | list[int] | str | None = None,
        grid: dict[str, Any] | None = None,
        world_map_offset: dict[str, Any] | list[int] | str | None = None,
        distant_lod_multiplier: float | None = None,
        object_bounds: dict[str, Any] | None = None,
        music: str | int | None = None,
        hd_lod_diffuse_texture: str | None = None,
        hd_lod_normal_texture: str | None = None,
        offset_data: Any = None,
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
        """Plan or create a new WRLD record and its worldspace children group.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        name sets the FULL display name. For localized plugins, name must be a 32-bit string table ID integer. editor_id sets EDID and is derived from name when omitted for raw creation. form_id requests a local object ID or local FormID.
        flags sets the 1-byte WRLD DATA flags bitmask (0 to 255). climate (CNAM), water (NAM2), lod_water_type (NAM3), and music (ZNAM) accept an EditorID, FormID, "Plugin.esp:FormID", or a plan symbol such as "$climate". Climate resolves to CLMT, water and LOD water resolve to WATR, and music resolves to MUSC. Missing or invalid references fail before writing. Required masters are added automatically for resolved master references.
        map_data sets the 28-byte MNAM structure with usable_width, usable_height, nw_cell_x, nw_cell_y, se_cell_x, se_cell_y, min_height, max_height, and initial_pitch, or a raw 28-byte payload. grid sets the map grid cell bounds with nw_cell_x, nw_cell_y, se_cell_x, and se_cell_y, and merges into MNAM. land_data, world_map_offset, object_bounds, lod_water_height, distant_lod_multiplier, HD LOD textures, and OFST offset_data set the matching WRLD subrecords.
        template clones an existing WRLD record from the target plugin or template_plugin, then overlays the supplied worldspace fields. Raw creation builds EDID, FULL, DATA, and the supplied optional subrecords.
        fields or operations apply extra schema or raw record edits after creation. Pass plan_id to append this worldspace to a pending plan for the same plugin. Later steps in the plan can reference symbol. The call previews the worldspace fields, allocated FormID, added masters, group structure, and validation without writing the plugin. apply=True creates and applies the plan in one call.
        The created worldspace is stored in a top-level WRLD group followed by a type 1 world children group whose 4-byte label is the new worldspace FormID. Returns planId, status, action, worldspace, worldspaceCreate, groupStructure, preview, validation, formId, addedMasters, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            def lookup(query: Any) -> Any:
                lock = getattr(engine, "lock", None)
                if lock is not None:
                    with lock:
                        return engine._resolve_identity(query)
                return engine._resolve_identity(query)

            return _guard(
                lambda: editing.create_worldspace(
                    target,
                    name=name,
                    editor_id=editor_id,
                    form_id=form_id,
                    template=template,
                    template_plugin=template_plugin,
                    flags=flags,
                    climate=climate,
                    water=water,
                    lod_water_type=lod_water_type,
                    lod_water_height=lod_water_height,
                    land_data=land_data,
                    map_data=map_data,
                    grid=grid,
                    world_map_offset=world_map_offset,
                    distant_lod_multiplier=distant_lod_multiplier,
                    object_bounds=object_bounds,
                    music=music,
                    hd_lod_diffuse_texture=hd_lod_diffuse_texture,
                    hd_lod_normal_texture=hd_lod_normal_texture,
                    offset_data=offset_data,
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
