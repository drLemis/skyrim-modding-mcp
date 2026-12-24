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
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Copy one record from a source plugin into a target plugin as an override.

        source is a workspace-relative plugin path or an explicit absolute path. A configured Data folder is checked when a relative source path is not in the workspace.
        form_id is the source plugin-local raw FormID as a hex string or an integer. signature optionally filters the lookup to one record signature.
        target is a workspace-relative or absolute plugin path that must exist. Official master targets are refused unless allow_official_master=True.
        The copy keeps the original origin plugin and 24-bit object ID. Required masters are appended to the target header.
        An existing record with the same signature, origin, and object ID is refused unless replace=True.
        Pass plan_id to append this override to an existing pending plan for the same target plugin.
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
                    plan_id=plan_id,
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
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Delete one record from a target plugin and keep all other records.

        target is a workspace-relative or absolute plugin path. Official master targets are refused unless allow_official_master=True.
        form_id is the target plugin-local raw FormID as a hex string or an integer. When no raw FormID matches, a unique low 24-bit object ID is accepted. signature optionally filters the lookup to one record signature.
        The call deletes only the matched record, removes empty groups, updates the TES4 record count, and keeps other record bytes intact.
        Pass plan_id to append this delete to an existing pending plan for the same target plugin.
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
                    plan_id=plan_id,
                )
            ),
        )

    @mcp.tool(annotations=MUTATES)
    def skyrim_record_edit(
        ctx: Context[AppContext],
        plugin: str,
        record: str,
        operations: list[dict[str, Any]],
        apply: bool = False,
        force: bool = False,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Plan or apply schema-path and raw subrecord edits to one record in a plugin.

        plugin is a workspace-relative or absolute .esp, .esm, or .esl path. record accepts a FormID or exact EditorID in that plugin.
        operations is a non-empty list of objects with op set, insert, or remove. Schema operations use path, optional occurrence (default 0), and value for set or insert. Paths are bethkit schema paths such as STAT/1:Object Bounds/payload/0:X1 or STAT/2:Model/0:Model FileName. Insert adds a missing optional schema subrecord. Remove deletes the addressed field.
        Values are JSON-friendly integers, finite numbers, strings, FormID values, lists for arrays, or objects for structs. Booleans are rejected where native integer fields require integers; pass 0 or 1. FormID fields accept a load-order FormID, plugin:FormID, raw FormID, or EditorID; the preview shows the resolved target when lookup succeeds.
        Raw operations use signature, optional occurrence, and payload for set or insert. Signatures are four ASCII characters. Occurrence is zero-based among subrecords with that signature. Insert places the new subrecord before the occurrence, or after the last matching occurrence when occurrence is omitted. Raw payloads are explicit: use a dict such as {"hex": "0102"}, {"base64": "AQI="}, {"text": "abc"}, or {"bytes": [1, 2]}, a prefixed string such as "hex:0102", "base64:AQI=", or "text:abc", or add encoding="hex".
        Raw edits work on records without schema coverage. Preview includes record identity, old and new values or raw bytes, FormID targets, and schema warnings. Validation findings include nonblocking schema warnings.
        Pass plan_id to add this edit to an existing pending plan for the same plugin; symbolic references defined by that plan resolve in FormID fields and raw payloads.
        The default returns a pending plan and writes nothing. apply=true creates and applies the plan after stale-file checks and validation; a backup is kept. Invalid paths, values, occurrences, and raw payloads return structured errors without writing.
        Returns planId, status, targetPath, preview with recordEdit operation diffs, validation, metadata with recordEdit, record summary, operationResults, schemaWarnings, schemaFindings, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            def resolver(query: Any) -> Any:
                lock = getattr(engine, "lock", None)
                if lock is not None:
                    with lock:
                        return engine._resolve_identity(query)
                return engine._resolve_identity(query)

            return _guard(
                lambda: editing.record_edit(
                    plugin,
                    record,
                    operations,
                    apply=apply,
                    force=force,
                    plan_id=plan_id,
                    resolve_form_id=resolver,
                )
            )

        return call(ctx, run)
