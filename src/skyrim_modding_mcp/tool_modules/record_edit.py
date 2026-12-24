"""Schema-path and raw subrecord edit MCP tool."""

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
    def skyrim_record_edit(
        ctx: Context[AppContext],
        plugin: str,
        record: str,
        operations: list[dict[str, Any]],
        apply: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Plan or apply schema-path and raw subrecord edits to one record in a plugin.

        plugin is a workspace-relative or absolute .esp, .esm, or .esl path. record accepts a FormID or exact EditorID in that plugin.
        operations is a non-empty list of objects with op set, insert, or remove. Schema operations use path, optional occurrence (default 0), and value for set or insert. Paths are bethkit schema paths such as STAT/1:Object Bounds/payload/0:X1 or STAT/2:Model/0:Model FileName. Insert adds a missing optional schema subrecord. Remove deletes the addressed field.
        Values are JSON-friendly integers, finite numbers, strings, FormID values, lists for arrays, or objects for structs. Booleans are rejected where native integer fields require integers; pass 0 or 1. FormID fields accept a load-order FormID, plugin:FormID, raw FormID, or EditorID; the preview shows the resolved target when lookup succeeds.
        Raw operations use signature, optional occurrence, and payload for set or insert. Signatures are four ASCII characters. Occurrence is zero-based among subrecords with that signature. Insert places the new subrecord before the occurrence, or after the last matching occurrence when occurrence is omitted. Raw payloads are explicit: use a dict such as {\"hex\": \"0102\"}, {\"base64\": \"AQI=\"}, {\"text\": \"abc\"}, or {\"bytes\": [1, 2]}, a prefixed string such as \"hex:0102\", \"base64:AQI=\", or \"text:abc\", or add encoding=\"hex\".
        Raw edits work on records without schema coverage. Preview includes record identity, old and new values or raw bytes, FormID targets, and schema warnings. Validation findings include nonblocking schema warnings.
        The default returns a pending plan and writes nothing. apply=true creates and applies the plan after stale-file checks and validation; a backup is kept. Invalid paths, values, occurrences, and raw payloads return structured errors without writing.
        Returns planId, status, targetPath, preview with recordEdit operation diffs, validation, metadata with recordEdit, record summary, operationResults, schemaWarnings, schemaFindings, and backupId after apply.
        """

        # The call helper supplies the live engine. Resolve FormIDs through its
        # existing lookup helper, falling back to the staged plugin on failures.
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
                    resolve_form_id=resolver,
                )
            )

        return call(ctx, run)
