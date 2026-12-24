"""Cell creation MCP tool for interior and exterior cells."""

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
    def skyrim_cell_create(
        ctx: Context[AppContext],
        target: str,
        name: str | int | None = None,
        editor_id: str | None = None,
        form_id: str | int | None = None,
        interior: bool | None = None,
        worldspace: str | int | None = None,
        grid: dict[str, Any] | None = None,
        grid_x: int | None = None,
        grid_y: int | None = None,
        grid_flags: int | None = None,
        interior_block: int | None = None,
        interior_subblock: int | None = None,
        flags: int | None = None,
        lighting: dict[str, Any] | list[int] | str | None = None,
        lighting_template: str | int | None = None,
        water: str | int | None = None,
        water_height: float | None = None,
        location: str | int | None = None,
        image_space: str | int | None = None,
        template: str | int | dict[str, Any] | None = None,
        template_plugin: str | None = None,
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
        """Plan or create a new interior or exterior CELL record with cell children groups.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        Interior cells are created when interior is true or when worldspace and grid are omitted. Interior cells live under a top-level CELL group, a type 2 interior cell block group, and a type 3 interior sub-block group. interior_block and interior_subblock select the block labels and default to 0.
        Exterior cells require worldspace and grid coordinates. Exterior cells live in the worldspace type 1 children group, a type 4 exterior cell block group, and a type 5 exterior sub-block group. worldspace accepts a WRLD EditorID, FormID, "Plugin.esm:FormID", or a plan symbol such as "$world" created earlier in the same plan. grid or grid_x/grid_y set the exterior XCLC coordinates from -32768 to 32767. grid_flags sets the optional XCLC land flags byte.
        name sets the FULL display name. For localized plugins, name must be a 32-bit string table ID integer. editor_id sets EDID and is derived from name when omitted. form_id requests a local object ID or local FormID.
        flags sets the 16-bit CELL DATA flags bitmask. Interior cells always set the Is Interior Cell bit (0x1). Exterior cells refuse the Is Interior Cell bit and default to flags 0.
        lighting sets the 92-byte XCLL structure from color objects or lists, fog and light floats, directional rotation values, ambient_colors raw bytes, and inherits flags, or from a raw 92-byte payload. lighting_template (LTMP), water (XCWT), location (XLCN), and image_space (XCIM) accept an EditorID, FormID, "Plugin.esp:FormID", or a plan symbol. lighting_template resolves to LGTM or NULL, water to WATR, location to LCTN, and image_space to IMGS. water_height sets the XCLW float.
        template clones an existing CELL record from the target plugin or template_plugin, then overlays the supplied cell fields. Every cell gets a type 6 cell children group labeled by the cell FormID with empty type 8 persistent and type 9 temporary children groups.
        fields or operations apply extra schema or raw record edits after creation. Pass plan_id to append this cell to a pending plan for the same plugin. Later steps in the plan can reference symbol. The call validates references, grid, flags, lighting, and FormID allocation before staging a plan. The draft is reopened with bethkit and verified before apply. The call previews the cell, groups, allocated FormID, added masters, and validation without writing the plugin. apply=True applies the plan in one call.
        Returns planId, status, action, cell, cellCreate, groupStructure, childrenGroup, verification, preview, validation, formId, addedMasters, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            def lookup(query: Any) -> Any:
                lock = getattr(engine, "lock", None)
                if lock is not None:
                    with lock:
                        return engine._resolve_identity(query)
                return engine._resolve_identity(query)

            return _guard(
                lambda: editing.create_cell(
                    target,
                    name=name,
                    editor_id=editor_id,
                    form_id=form_id,
                    interior=interior,
                    worldspace=worldspace,
                    grid=grid,
                    grid_x=grid_x,
                    grid_y=grid_y,
                    grid_flags=grid_flags,
                    interior_block=interior_block,
                    interior_subblock=interior_subblock,
                    flags=flags,
                    lighting=lighting,
                    lighting_template=lighting_template,
                    water_height=water_height,
                    water=water,
                    location=location,
                    image_space=image_space,
                    template=template,
                    template_plugin=template_plugin,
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
