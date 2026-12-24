"""New record creation MCP tool with templates, FormIDs, and symbols."""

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
    def skyrim_record_create(
        ctx: Context[AppContext],
        target: str,
        signature: str | None = None,
        editor_id: str | None = None,
        form_id: str | int | None = None,
        template: str | int | dict[str, Any] | None = None,
        template_plugin: str | None = None,
        subrecords: list[dict[str, Any]] | None = None,
        fields: list[dict[str, Any]] | None = None,
        operations: list[dict[str, Any]] | None = None,
        flags: int | None = None,
        form_version: int | None = None,
        symbol: str | None = None,
        masters: list[str] | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or create a new local record in an existing plugin.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        Provide either template or subrecords. template accepts an EditorID, FormID, "Plugin.esp:record" string, or object with plugin and record/formId/editorId, in the target plugin or template_plugin. Template creation copies the template raw subrecords and applies editor_id, flags, and field overrides.
        Raw creation uses subrecords as a list of objects with signature and payload. Payloads use the same safe forms as record_edit: {"hex": "..."}, {"base64": "..."}, {"text": "..."}, {"bytes": [...]}, "hex:...", plus {"formid": value} and a base payload with formIds offset patches.
        signature, editor_id, flags, and form_version set the new record identity. fields or operations are optional initial schema or raw field operations applied after creation.
        FormID allocation picks an unused local object ID, refuses collisions with existing local records, and limits light plugins to 0x800-0xFFF. form_id requests one explicit local object ID or local FormID.
        FormID references to records in missing masters add the required master automatically. masters optionally lists additional required master plugin names.
        symbol defines a plan symbol such as $cell for this record. Later operations in the same plan can use the symbol in FormID fields and raw payloads. Pass plan_id to append this record to an existing pending plan for the same plugin. The call previews the record identity, allocated FormID, symbols, added masters, field overrides, validation findings, and schema warnings without writing by default. apply=True creates and applies the plan in one call.
        Returns planId, status, targetPath, preview, validation, record identity, addedMasters, formIdAllocations, symbolicReferences, schemaWarnings, schemaFindings, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            def lookup(query: Any) -> Any:
                lock = getattr(engine, "lock", None)
                if lock is not None:
                    with lock:
                        return engine._resolve_identity(query)
                return engine._resolve_identity(query)

            return _guard(
                lambda: editing.create_record(
                    target,
                    signature=signature,
                    editor_id=editor_id,
                    form_id=form_id,
                    template=template,
                    template_plugin=template_plugin,
                    subrecords=subrecords,
                    fields=fields,
                    operations=operations,
                    flags=flags,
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
