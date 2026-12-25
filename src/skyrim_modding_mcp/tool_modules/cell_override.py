"""Exterior CELL override MCP tool."""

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
    def skyrim_cell_override(
        ctx: Context[AppContext],
        source: str,
        form_id: str | int | None = None,
        target: str | None = None,
        replace: bool = False,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
        plan_id: str | None = None,
        cell: str | int | None = None,
    ) -> dict[str, Any]:
        """Override an existing exterior CELL record in a target plugin.

        source is a workspace-relative plugin path or an explicit absolute path. A configured Data folder is checked when a relative source path is not in the workspace.
        form_id identifies the source exterior CELL record. Use a FormID string, a 32-bit raw integer, a "Source.esp:FormID" string, or an exact EditorID. cell is an alias for form_id.
        target is a workspace-relative or absolute plugin path that must exist. Official master targets are refused unless allow_official_master=True.
        The copied CELL record keeps its origin plugin, 24-bit object ID, fields, flags, XCLC grid data, record flags, and header bytes. Required masters for the CELL origin and worldspace group are added automatically.
        The override is placed in the WRLD top group, the type 1 worldspace children group, the type 4 exterior block group, and the type 5 exterior sub-block group. Existing local cell children groups are preserved; source master child references are not copied. Missing type 6 cell children groups get empty type 8 persistent and type 9 temporary groups.
        An existing target override is refused with record_exists unless replace=True. replace=True replaces the CELL record and keeps existing local cell children groups and references.
        Pass plan_id to append this override to an existing pending plan for the same target plugin. The call previews the change and writes nothing by default. apply=True applies the plan in one call.
        Returns planId, status, action, cell, cellOverride, record, grid, worldspace, groupStructure, verification, addedMasters, mastersBefore, mastersAfter, preview, validation, and backupId after apply.
        """
        return call(
            ctx,
            lambda engine: _guard(
                lambda: editing.override_cell(
                    source,
                    form_id,
                    target,
                    cell=cell,
                    replace=replace,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                    plan_id=plan_id,
                )
            ),
        )
