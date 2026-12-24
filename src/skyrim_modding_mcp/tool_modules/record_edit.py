"""Record override copy and record delete MCP tools."""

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
    def skyrim_record_override(
        ctx: Context[AppContext],
        source: str,
        form_id: str | int,
        target: str,
        signature: str | None = None,
        replace: bool = False,
        apply: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Copy one record from a source plugin into a target plugin as an override.

        source is a workspace-relative plugin path or an explicit absolute path. A configured Data folder is checked when a relative source path is not in the workspace.
        form_id is the source plugin-local raw FormID as a hex string or an integer. signature optionally filters the lookup to one record signature.
        target is a workspace-relative or absolute plugin path that must exist. Official master targets are refused unless allow_official_master=True.
        The copy keeps the original origin plugin and 24-bit object ID. Required masters are appended to the target header.
        An existing record with the same signature, origin, and object ID is refused unless replace=True.
        The call previews the change and writes nothing by default. apply=True creates and applies the plan in one call.
        Returns the plan, preview, validation, source and target paths, record identity, added masters, and backupId when applied.
        """
        return call(
            ctx,
            lambda engine: _guard(
                lambda: editing.override_record(
                    source,
                    form_id,
                    target,
                    signature=signature,
                    replace=replace,
                    apply=apply,
                    allow_official_master=allow_official_master,
                )
            ),
        )

    @mcp.tool(annotations=MUTATES)
    def skyrim_record_delete(
        ctx: Context[AppContext],
        target: str,
        form_id: str | int,
        signature: str | None = None,
        apply: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Delete one record from a target plugin and keep all other records.

        target is a workspace-relative or absolute plugin path. Official master targets are refused unless allow_official_master=True.
        form_id is the target plugin-local raw FormID as a hex string or an integer. When no raw FormID matches, a unique low 24-bit object ID is accepted. signature optionally filters the lookup to one record signature.
        The call deletes only the matched record, removes empty groups, updates the TES4 record count, and keeps other record bytes intact.
        The call previews the change and writes nothing by default. apply=True creates and applies the plan in one call.
        Returns the plan, preview, validation, deleted record identity, remaining record count, and backupId when applied.
        """
        return call(
            ctx,
            lambda engine: _guard(
                lambda: editing.delete_record(
                    target,
                    form_id,
                    signature=signature,
                    apply=apply,
                    allow_official_master=allow_official_master,
                )
            ),
        )
