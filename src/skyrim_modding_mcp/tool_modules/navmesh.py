"""Navmesh NAVM and NAVI authoring MCP tools."""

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
    def skyrim_navmesh_create(
        ctx: Context[AppContext],
        target: str,
        cell: str | int | dict[str, Any],
        vertices: list[Any],
        triangles: list[Any],
        edge_links: list[Any] | None = None,
        adjacency: list[Any] | None = None,
        door_triangles: list[Any] | None = None,
        cover_triangles: list[int] | None = None,
        base_objects: list[Any] | None = None,
        preferred_connectors: list[int] | None = None,
        non_connectors: list[int] | None = None,
        grid_divisor: int | None = None,
        bounds: dict[str, Any] | None = None,
        max_distances: list[float] | dict[str, Any] | None = None,
        grid_cells: list[list[int]] | None = None,
        pathing_crc: int | None = None,
        editor_id: str | None = None,
        form_id: str | int | None = None,
        symbol: str | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or create a NAVM navmesh for an interior or exterior CELL and merge a NAVI record.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        cell is a CELL EditorID, FormID, "Plugin.esm:FormID", or plan symbol such as "$cell". The cell record must exist in the target plugin draft. The NAVM record is placed in the cell's type 9 temporary children group inside the type 6 cell children group labeled by the cell FormID.
        vertices is a list of [x, y, z] finite coordinates or objects with x, y, and z. triangles is a list of objects with vertices [v0, v1, v2], optional edges [e01, e12, e20] or -1, flags, and cover_flags, or lists of three vertex indices (or six vertex and edge indices). Vertex indices must be in range and triangles must be nondegenerate.
        edge_links or adjacency is a list of objects with type, navmesh, and triangle, or [type, navmesh, triangle] lists. navmesh accepts a NAVM FormID, EditorID, plugin:FormID, or plan symbol. Triangle edge fields must be -1 or an edge link index in range, and an edge link triangle index must exist in the linked local navmesh. door_triangles accepts triangle, door reference, and optional crc. cover_triangles lists triangle indices with cover data.
        base_objects, preferred_connectors, and non_connectors set PNAM, ONAM, and NNAM. Connector values are vertex indices. grid_divisor defaults to 1, bounds and max_distances default from vertices, and grid_cells defaults from triangle centers. Interior pathing cells link to the cell FormID; exterior pathing cells link to the cell's worldspace FormID and grid coordinates.
        A NAVM also updates a NAVI record: an existing target NAVI record is merged in place and its other subrecords such as NVPP are preserved; otherwise an override of Skyrim.esm NAVI 0x0012FB4 is created and Skyrim.esm is added as a master when needed.
        editor_id sets EDID and form_id requests a local object ID or local FormID. Required masters are added automatically. Plan symbols are defined with symbol and later steps use plan_id. The default previews a pending plan without writing. apply=True applies the plan in one call. The draft is reopened with bethkit and verified before apply. Returns planId, status, action, navmesh, cell, pathingCell, geometry, navi, verification, formId, addedMasters, and validation.
        """

        def run(engine: Any) -> dict[str, Any]:
            def lookup(query: Any) -> Any:
                lock = getattr(engine, "lock", None)
                if lock is not None:
                    with lock:
                        return engine._resolve_identity(query)
                return engine._resolve_identity(query)

            return _guard(
                lambda: editing.create_navmesh(
                    target,
                    cell=cell,
                    vertices=vertices,
                    triangles=triangles,
                    edge_links=edge_links,
                    adjacency=adjacency,
                    door_triangles=door_triangles,
                    cover_triangles=cover_triangles,
                    base_objects=base_objects,
                    preferred_connectors=preferred_connectors,
                    non_connectors=non_connectors,
                    grid_divisor=grid_divisor,
                    bounds=bounds,
                    max_distances=max_distances,
                    grid_cells=grid_cells,
                    pathing_crc=pathing_crc,
                    editor_id=editor_id,
                    form_id=form_id,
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
    def skyrim_navmesh_edit(
        ctx: Context[AppContext],
        target: str,
        record: str | int | dict[str, Any] | None = None,
        cell: str | int | dict[str, Any] | None = None,
        vertices: list[Any] | None = None,
        vertex_updates: list[dict[str, Any]] | None = None,
        triangles: list[Any] | None = None,
        triangle_updates: list[dict[str, Any]] | None = None,
        edge_links: list[Any] | None = None,
        adjacency: list[Any] | None = None,
        door_triangles: list[Any] | None = None,
        cover_triangles: list[int] | None = None,
        base_objects: list[Any] | None = None,
        preferred_connectors: list[int] | None = None,
        non_connectors: list[int] | None = None,
        grid_divisor: int | None = None,
        bounds: dict[str, Any] | None = None,
        max_distances: list[float] | dict[str, Any] | None = None,
        grid_cells: list[list[int]] | None = None,
        pathing_crc: int | None = None,
        preferred_edge_links: list[Any] | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or apply edits to vertices, triangles, adjacency, or metadata on an existing NAVM record.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        Pass record to select a NAVM record by FormID, EditorID, "Plugin.esm:FormID", or plan symbol. Pass cell to select the single NAVM record linked to that cell. When both are given, the NAVM record must be linked to that cell.
        vertices replaces every vertex. vertex_updates updates selected vertices by index with x, y, and z, or a position list. triangles replaces every triangle. triangle_updates updates selected triangles by index with vertices, edges, flags, or cover_flags; when edges change and flags are omitted, triangle edge link flag bits update automatically. edge_links or adjacency replaces edge link adjacency. door_triangles, cover_triangles, base_objects, preferred_connectors, non_connectors, grid_divisor, bounds, max_distances, grid_cells, and pathing_crc replace the matching data.
        The call validates final topology, vertex indices, triangle degeneracy, edge link indices, edge link target triangles, door and cover triangle indices, connector indices, and grid cell indices before writing. The draft is reopened with bethkit and verified before apply. The default previews the edit and validation without writing. apply=True applies the plan in one call. Returns planId, status, action, navmesh, cell, pathingCell, geometry, geometryBefore, navi, changed, changes, verification, and validation.
        """

        def run(engine: Any) -> dict[str, Any]:
            def lookup(query: Any) -> Any:
                lock = getattr(engine, "lock", None)
                if lock is not None:
                    with lock:
                        return engine._resolve_identity(query)
                return engine._resolve_identity(query)

            return _guard(
                lambda: editing.edit_navmesh(
                    target,
                    record,
                    cell=cell,
                    vertices=vertices,
                    vertex_updates=vertex_updates,
                    triangles=triangles,
                    triangle_updates=triangle_updates,
                    edge_links=edge_links,
                    adjacency=adjacency,
                    door_triangles=door_triangles,
                    cover_triangles=cover_triangles,
                    base_objects=base_objects,
                    preferred_connectors=preferred_connectors,
                    non_connectors=non_connectors,
                    grid_divisor=grid_divisor,
                    bounds=bounds,
                    max_distances=max_distances,
                    grid_cells=grid_cells,
                    pathing_crc=pathing_crc,
                    preferred_edge_links=preferred_edge_links,
                    plan_id=plan_id,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                    resolve_form_id=lookup,
                    lookup_record=lookup,
                )
            )

        return call(ctx, run)
