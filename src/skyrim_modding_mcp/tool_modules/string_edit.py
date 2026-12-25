"""Localized and inline string editing MCP tool."""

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
    def skyrim_string_edit(
        ctx: Context[AppContext],
        plugin: str,
        record: str | int,
        new_text: str | None = None,
        text: str | None = None,
        path: str | None = None,
        field_path: str | None = None,
        schema_path: str | None = None,
        subrecord: str | None = None,
        string_id: int | str | None = None,
        occurrence: int = 0,
        language: str = "english",
        output_dir: str | None = None,
        overwrite: bool = False,
        inline_encoding: str | None = None,
        apply: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Plan or apply one inline or localized string edit in a plugin bundle.

        plugin is a workspace-relative or absolute .esp, .esm, or .esl path. record accepts a FormID or exact EditorID in that plugin.
        new_text (or its alias text) is the replacement. Select the target string with path (schema or subrecord path such as "BOOK/3:Name"), subrecord (a four-character signature such as "FULL"), string_id (an external table ID), and occurrence (default 0). When the record has exactly one translatable string, the selector may be omitted.
        Inline strings are edited directly. Localized strings allocate a fresh ID in the matching STRINGS, DLSTRINGS, or ILSTRINGS table, so other fields that share the old ID stay unchanged. language selects the Bethesda string-table suffix such as english.
        The default is a pending plan that previews old text, new text, target table, allocated ID, bundle files, and validation without writing the final workspace bundle. output_dir overrides the bundle folder; it defaults to the plugin folder inside the editing workspace, or the workspace root otherwise.
        apply=true creates and applies the plan, publishing the plugin, matching string tables, and manifest into the bundle after stale checks, manifest hash validation, reopen validation, and backups. Use the separate skyrim_plugin_install tool to install the complete bundle into Data.
        Returns the plan, preview, stringEdit report, oldText, newText, targetTable, tableFile, oldStringId, newStringId, allocatedNewId, bundle details, validation, and backupId when applied.
        """
        return call(
            ctx,
            lambda engine: _guard(
                lambda: editing.string_edit(
                    plugin,
                    record,
                    new_text=new_text,
                    text=text,
                    path=path,
                    field_path=field_path,
                    schema_path=schema_path,
                    subrecord=subrecord,
                    string_id=string_id,
                    occurrence=occurrence,
                    language=language,
                    output_dir=output_dir,
                    overwrite=overwrite,
                    inline_encoding=inline_encoding,
                    apply=apply,
                    force=force,
                )
            ),
        )
