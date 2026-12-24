"""VMAD script property, quest alias, and fragment edit tool."""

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


def register(mcp: Any, call: Callable[[Any, Callable[[Any], dict[str, Any]]], dict[str, Any]], READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=MUTATES)
    def skyrim_vmad_edit(
        ctx: Context[AppContext],
        plugin: str,
        record: str,
        operations: list[dict[str, Any]],
        apply: bool = False,
        force: bool = False,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Plan or apply VMAD script property, quest alias, and fragment edits in one plugin record.

        plugin is a workspace-relative or absolute .esp, .esm, or .esl path. record accepts a FormID or exact EditorID in that plugin.
        operations is a non-empty list of objects with op values add_script, remove_script, set_property, add_property, remove_property, add_alias, set_alias, remove_alias, set_fragment_file, add_fragment, set_fragment, or remove_fragment.
        Script and property operations take script and optional alias (quest alias id for QUST records). Property operations take property and, for set_property or add_property, type and value. Types are None, Object, String, Int, Float, Bool, ObjectArray, StringArray, IntArray, FloatArray, and BoolArray. set_property can infer the existing type when type is omitted. add_property requires type and value. remove_property removes the named property.
        Object and ObjectArray values accept FormIDs, EditorIDs, and symbolic references defined by the same plan. They also accept an object dictionary with formId or rawFormId and optional alias, or None for a null reference.
        Quest alias operations take alias. add_alias accepts optional version and objectFormat; set_alias accepts version, objectFormat, or objectFormId; remove_alias removes the alias. Script and property operations with alias target the alias scripts.
        Fragment operations take kind and index where needed. Quest stages use kind stage, stage index, logEntry, scriptName, and fragmentName. Scene phase fragments use kind phase, phase index, phaseFlag, scriptName, and fragmentName. Info, scene, and package flag fragments use kind begin, end, or change with scriptName and fragmentName. Perk fragments use kind perk, fragmentIndex, scriptName, and fragmentName. set_fragment_file sets fragments.fileName.
        Untouched scripts, properties, aliases, and fragments are preserved. Malformed VMAD bytes or layouts that cannot round-trip safely return a structured error and write nothing. The preview shows changed properties, aliases, fragments, and resolved FormIDs.
        Pass plan_id to append this edit to an existing pending plan for the same plugin. The default returns a pending plan and writes nothing. apply=true creates and applies the plan after validation and keeps a backup.
        Returns planId, status, targetPath, preview with vmadEdit details, validation, operationResults, resolvedFormIds, changed, createdVmad, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            def resolver(query: Any) -> Any:
                lookup = getattr(engine, "_resolve_vmad_identity", None)
                if lookup is None:
                    lookup = getattr(engine, "_resolve_identity")
                lock = getattr(engine, "lock", None)
                if lock is not None:
                    with lock:
                        return lookup(query)
                return lookup(query)

            return _guard(
                lambda: editing.vmad_edit(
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
