"""Reference placement MCP tool for interior and exterior cells."""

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
    def skyrim_place_reference(
        ctx: Context[AppContext],
        target: str,
        base: str | int,
        cell: str | int,
        position: dict[str, Any] | list[float] | None = None,
        coordinates: dict[str, Any] | list[float] | None = None,
        rotation: dict[str, Any] | list[float] | None = None,
        scale: float = 1.0,
        persistent: bool = False,
        owner: str | int | None = None,
        faction_rank: int | None = None,
        lock: int | dict[str, Any] | None = None,
        editor_id: str | None = None,
        form_id: str | int | None = None,
        symbol: str | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or place a REFR or ACHR reference in an existing cell.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        base sets the base object. Use an EditorID, FormID, "Plugin.esm:FormID" string, or plan symbol. NPC_ base objects create ACHR records. Other placeable base types create REFR records. The call rejects CELL, WRLD, and other non-placeable base types.
        cell sets the target cell. Use an EditorID, FormID, "Plugin.esm:FormID" string, or plan symbol. The cell must exist in the target plugin draft. Interior and exterior cells are both supported. The cell must already have its CELL record and cell children group structure.
        position or coordinates sets the x, y, and z position as an object or three-number list. Pass only one of position and coordinates. rotation sets optional x, y, and z rotation values as an object or three-number list. rotation values are written directly into the DATA subrecord as raw floats (radians in the game), matching the cell info tools. Missing rotation axes default to 0. scale sets the XSCL float and must be greater than 0.
        persistent sets the record header persistent flag 0x400. A persistent reference goes into the type 8 persistent children group. A non-persistent reference goes into the type 9 temporary children group. Both groups belong to the type 6 cell children group labeled by the cell FormID.
        owner sets optional XOWN ownership to a FACT or NPC_ reference. faction_rank sets optional XRNK and requires owner. lock sets optional XLOC lock data. Use an integer lock level, or an object with level, optional key (KEYM reference), and flags.
        editor_id sets optional EDID. form_id requests a local object ID or local FormID. symbol defines a plan symbol such as "$ref" for the new reference. plan_id appends this placement to an existing pending plan for the same plugin. Required masters are added automatically.
        The default returns a pending plan preview and does not write the target plugin. apply=true applies the plan once. Invalid references, invalid transforms, invalid lock data, and invalid flags fail before any plan step or file write. The staged draft is reopened with bethkit and verified before apply.
        Returns planId, status, action, reference, referencePlace, groupStructure, verification, preview, validation, formId, addedMasters, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            return _guard(
                lambda: editing.place_reference(
                    target,
                    base=base,
                    cell=cell,
                    position=position,
                    coordinates=coordinates,
                    rotation=rotation,
                    scale=scale,
                    persistent=persistent,
                    owner=owner,
                    faction_rank=faction_rank,
                    lock=lock,
                    editor_id=editor_id,
                    form_id=form_id,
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
