"""Landscape LAND creation and editing MCP tools."""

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
    def skyrim_landscape_create(
        ctx: Context[AppContext],
        target: str,
        cell: str | int | dict[str, Any],
        editor_id: str | None = None,
        form_id: str | int | None = None,
        heightmap: list[Any] | dict[str, Any] | None = None,
        height_updates: list[Any] | None = None,
        normals: Any = None,
        vertex_colors: Any = None,
        layers: list[Any] | dict[str, Any] | None = None,
        flags: int | None = None,
        symbol: str | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or create a LAND record for an exterior CELL and link it to that cell.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        cell is an exterior CELL EditorID, FormID, "Plugin.esm:FormID", or plan symbol such as "$cell". The cell record must exist in the target plugin draft and must not set the Is Interior Cell flag. The LAND record is placed in the cell's type 9 temporary children group inside the type 6 cell children group labeled by the cell FormID. Interior cells and cells that already have a LAND record fail before writing.
        heightmap accepts a 33 by 33 nested array or a flat list of 1089 finite heights in game units. height_updates is a list of x, y, height samples or objects with x, y, and height. Adjacent height samples must fit the int8 VHGT delta range. heightmap defaults to a flat grid of zeros.
        layers accepts a list of layer objects with texture, quadrant, optional layer, and optional alpha samples, or a quadrant map with base and alpha entries. Base layers use layer -1 and alpha layers use contiguous layer indices from 0. Every texture reference resolves to an LTEX record by EditorID, FormID, plugin:FormID, or plan symbol. Missing or wrong-signature textures fail before writing. Alpha samples contain position from 0 to 1088 and opacity from 0.0 to 1.0.
        normals and vertex_colors accept raw VNML and VCLR payloads. flags sets the LAND DATA flags value; the default sets heightmap, normals, colors, and layers when layers are present. editor_id sets EDID and form_id requests a local object ID or FormID. Required masters are added automatically for resolved master references. Plan symbols are defined with symbol and later steps use plan_id. The default previews a pending plan without writing. apply=True applies the plan in one call.
        The draft is reopened with bethkit before apply. The call verifies raw subrecords, schema-decoded fields, texture layers, and the cell link. Returns planId, status, action, landscape, cell, heightmap, layers, textureReferences, verification, formId, addedMasters, and validation.
        """

        def run(engine: Any) -> dict[str, Any]:
            def lookup(query: Any) -> Any:
                lock = getattr(engine, "lock", None)
                if lock is not None:
                    with lock:
                        return engine._resolve_identity(query)
                return engine._resolve_identity(query)

            return _guard(
                lambda: editing.create_landscape(
                    target,
                    cell=cell,
                    editor_id=editor_id,
                    form_id=form_id,
                    heightmap=heightmap,
                    height_updates=height_updates,
                    normals=normals,
                    vertex_colors=vertex_colors,
                    layers=layers,
                    flags=flags,
                    symbol=symbol,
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
    def skyrim_landscape_edit(
        ctx: Context[AppContext],
        target: str,
        record: str | int | dict[str, Any] | None = None,
        cell: str | int | dict[str, Any] | None = None,
        heightmap: list[Any] | dict[str, Any] | None = None,
        height_updates: list[Any] | None = None,
        normals: Any = None,
        vertex_colors: Any = None,
        layers: list[Any] | dict[str, Any] | None = None,
        layer_updates: list[dict[str, Any]] | None = None,
        flags: int | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or apply edits to an existing LAND record.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        Pass record to select a LAND record by FormID, EditorID, "Plugin.esm:FormID", or plan symbol. Pass cell to select the LAND record linked to an exterior CELL. When both are given, the LAND record must be linked to that cell. The LAND record must be inside the cell's type 9 temporary children group.
        heightmap replaces all 1089 samples. height_updates updates selected samples with x, y, and height or index and height. layers replaces all terrain layers and validates every LTEX reference. layer_updates updates existing layer textures or replaces alpha samples for one layer by quadrant and layer index. Base layers use layer -1. normals and vertex_colors replace raw payloads. flags replaces the LAND DATA flags; otherwise flags adjust to match the subrecords.
        Missing textures, unknown layer indices, invalid dimensions, and out-of-range samples fail before writing. The default previews the edit and validation without writing. apply=True applies the plan in one call. The draft is reopened with bethkit and verified before apply. Returns planId, status, action, landscape, changed, changes, heightmap, layers, textureReferences, verification, and validation.
        """

        def run(engine: Any) -> dict[str, Any]:
            def lookup(query: Any) -> Any:
                lock = getattr(engine, "lock", None)
                if lock is not None:
                    with lock:
                        return engine._resolve_identity(query)
                return engine._resolve_identity(query)

            return _guard(
                lambda: editing.edit_landscape(
                    target,
                    record,
                    cell=cell,
                    heightmap=heightmap,
                    height_updates=height_updates,
                    normals=normals,
                    vertex_colors=vertex_colors,
                    layers=layers,
                    layer_updates=layer_updates,
                    flags=flags,
                    plan_id=plan_id,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                    resolve_form_id=lookup,
                    lookup_record=lookup,
                )
            )

        return call(ctx, run)
