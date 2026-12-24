"""Container and leveled list authoring MCP tools."""

from __future__ import annotations

from typing import Any, Callable

from mcp.server.mcpserver import Context

from .. import editing
from ..editing import EditingError
from ..server import AppContext
from ._lookup import resolve_lookup


def _guard(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return fn()
    except EditingError as exc:
        return exc.to_dict()


def _lookup(engine: Any, query: Any) -> Any:
    return resolve_lookup(engine, query)


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=MUTATES)
    def skyrim_container_create(
        ctx: Context[AppContext],
        target: str,
        template: str | int | dict[str, Any] | None = None,
        template_plugin: str | None = None,
        editor_id: str | None = None,
        name: str | int | None = None,
        items: list[Any] | None = None,
        count: int | None = None,
        weight: float | None = None,
        flags: int | str | list[str] | dict[str, bool] | None = None,
        template_flags: int | str | list[str] | dict[str, bool] | None = None,
        form_id: str | int | None = None,
        symbol: str | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or create a new CONT container record in an existing plugin.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        template optionally clones an existing CONT record by EditorID, FormID, "Plugin.esp:record" string, or object with plugin and record/formId/editorId. template_plugin selects the plugin that contains the template record. The template must resolve to a CONT record. Template creation copies the template model, item data, flags, and other subrecords before supplied item, count, weight, and flag overrides are applied.
        editor_id sets the Editor ID. name sets the FULL display name as inline text for a non-localized plugin or as a 32-bit string table ID for a localized plugin. form_id requests one explicit local FormID; otherwise the allocator picks an unused local ID.
        items is an ordered list of item entries. Each entry is an item reference string, integer FormID, or object with item/reference/formId/editorId, optional count (default 1), and optional extra data: owner, global, requiredRank, and condition. Without a template, items defaults to an empty list.
        count sets the COCT count. It defaults to the number of supplied items. weight sets the DATA weight; with a template it defaults to the template weight, otherwise 0.0. flags or template_flags sets DATA flags from an integer, flag names such as respawns, show_owner, or allow_sounds_when_animation, a list of names, or a name map; with a template it defaults to the template flags.
        Item and extra data references resolve through the target plugin, the active index lookup rules, and plan symbols. A missing reference returns a structured error before any plan is created or target file is written.
        symbol defines a plan symbol such as $loot for this record. Pass plan_id to add this record to an existing pending plan for the same plugin.
        The default previews the new record, ordered items, counts, flags, template metadata, validation findings, and schema warnings without writing. apply=true creates and applies the plan in one call.
        Returns planId, status, targetPath, preview, validation, source, template, record identity, items, masters added, formIdAllocations, symbolicReferences, schemaWarnings, schemaFindings, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            return _guard(
                lambda: editing.container_create(
                    target,
                    template=template,
                    template_plugin=template_plugin,
                    editor_id=editor_id,
                    name=name,
                    items=items,
                    count=count,
                    weight=weight,
                    flags=flags,
                    template_flags=template_flags,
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

    @mcp.tool(annotations=MUTATES)
    def skyrim_container_edit(
        ctx: Context[AppContext],
        target: str,
        record: str | int,
        items: list[Any] | None = None,
        add_items: list[Any] | None = None,
        remove_items: list[Any] | None = None,
        remove_indices: list[int] | None = None,
        count: int | None = None,
        weight: float | None = None,
        flags: int | str | list[str] | dict[str, bool] | None = None,
        template_flags: int | str | list[str] | dict[str, bool] | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or apply ordered item, count, flag, and weight edits to one CONT container.

        target is a workspace-relative or absolute plugin path. record is a FormID or exact EditorID of an existing CONT record in that plugin.
        items replaces the full ordered item list. add_items appends items. remove_items removes entries by reference. remove_indices removes entries by zero-based index. Do not combine items with add_items, remove_items, or remove_indices.
        Each item entry uses the same shape as skyrim_container_create: an item reference with optional count and optional owner, global, requiredRank, and condition extra data.
        count sets the COCT count. When entries change and count is omitted, COCT follows the new item count. weight sets DATA weight. flags or template_flags sets DATA template flags.
        Every reference resolves through the target plugin draft, active index lookup rules, and plan symbols. A missing reference returns a structured error before the plan or target changes.
        Pass plan_id to add this edit to an existing pending plan for the same plugin.
        The default previews entry changes, counts, flags, validation findings, and schema warnings without writing. apply=true applies the plan once and keeps a backup.
        Returns planId, status, targetPath, preview, validation, record identity, items, itemsBefore, entryChanges, added masters, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            return _guard(
                lambda: editing.container_edit(
                    target,
                    record,
                    items=items,
                    add_items=add_items,
                    remove_items=remove_items,
                    remove_indices=remove_indices,
                    count=count,
                    weight=weight,
                    flags=flags,
                    template_flags=template_flags,
                    plan_id=plan_id,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                    resolve_form_id=lambda query: _lookup(engine, query),
                    lookup_record=lambda query: _lookup(engine, query),
                )
            )

        return call(ctx, run)

    @mcp.tool(annotations=MUTATES)
    def skyrim_leveled_list_create(
        ctx: Context[AppContext],
        target: str,
        template: str | int | dict[str, Any] | None = None,
        template_plugin: str | None = None,
        kind: str | None = None,
        signature: str | None = None,
        editor_id: str | None = None,
        entries: list[Any] | None = None,
        chance_none: int | None = None,
        count: int | None = None,
        flags: int | str | list[str] | dict[str, bool] | None = None,
        template_flags: int | str | list[str] | dict[str, bool] | None = None,
        global_value: str | int | None = None,
        form_id: str | int | None = None,
        symbol: str | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or create a new LVLI, LVLN, or LVSP leveled list record.

        target is a workspace-relative or absolute .esp, .esm, or .esl plugin. Official master targets are refused unless allow_official_master=True.
        template optionally clones an existing LVLI, LVLN, or LVSP record by EditorID, FormID, "Plugin.esp:record" string, or object with plugin and record/formId/editorId. template_plugin selects the plugin that contains the template record. The template must resolve to a leveled list record matching kind or signature, or its signature is inferred when kind and signature are omitted. Template creation copies the template header, chance none, flags, global, entries, and other subrecords before supplied entry and field overrides are applied.
        Set kind or signature to LVLI for leveled items, LVLN for leveled NPCs, or LVSP for leveled spells. Aliases item, npc, and spell are also accepted. Raw creation without a template requires kind or signature.
        editor_id sets the Editor ID. form_id requests one explicit local FormID; otherwise the allocator picks an unused local ID.
        entries is an ordered list of entries. Each entry is a reference string, integer FormID, or object with reference/item/npc/spell/formId/editorId, level (default 1), count (default 1), and, for LVLI and LVLN, optional extra data: owner, global, requiredRank, and condition. Without a template, entries defaults to an empty list.
        chance_none sets Chance None from 0 to 100; with a template it defaults to the template value, otherwise 0. count sets LLCT and defaults to the number of supplied entries. flags or template_flags sets the template flags byte from an integer, flag names such as calculate_from_all_levels, calculate_each_item, use_all, special_loot, or use_all_spells, a list of names, or a name map; with a template it defaults to the template flags. global_value sets the LVLG Global field for LVLI and LVLN.
        References resolve through the target plugin, active index lookup rules, and plan symbols. A missing reference returns a structured error before any plan is created or target file is written.
        symbol defines a plan symbol for this record. Pass plan_id to add this record to an existing pending plan for the same plugin.
        The default previews entries, count, chance, flags, global, template metadata, validation findings, and schema warnings without writing. apply=true creates and applies the plan in one call.
        Returns planId, status, targetPath, preview, validation, source, template, record identity, entries, kind, signature, masters added, formIdAllocations, symbolicReferences, schemaWarnings, schemaFindings, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            return _guard(
                lambda: editing.leveled_list_create(
                    target,
                    template=template,
                    template_plugin=template_plugin,
                    kind=kind,
                    signature=signature,
                    editor_id=editor_id,
                    entries=entries,
                    chance_none=chance_none,
                    count=count,
                    flags=flags,
                    template_flags=template_flags,
                    global_value=global_value,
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

    @mcp.tool(annotations=MUTATES)
    def skyrim_leveled_list_edit(
        ctx: Context[AppContext],
        target: str,
        record: str | int,
        entries: list[Any] | None = None,
        add_entries: list[Any] | None = None,
        remove_entries: list[Any] | None = None,
        remove_indices: list[int] | None = None,
        chance_none: int | None = None,
        count: int | None = None,
        flags: int | str | list[str] | dict[str, bool] | None = None,
        template_flags: int | str | list[str] | dict[str, bool] | None = None,
        global_value: str | int | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Plan or apply ordered entry, count, chance, flag, and global edits to one leveled list.

        target is a workspace-relative or absolute plugin path. record is a FormID or exact EditorID of an existing LVLI, LVLN, or LVSP record in that plugin.
        entries replaces the full ordered entry list. add_entries appends entries. remove_entries removes entries by reference. remove_indices removes entries by zero-based index. Do not combine entries with add_entries, remove_entries, or remove_indices.
        Each entry uses the same shape as skyrim_leveled_list_create: a reference with level, count, and optional extra data for LVLI and LVLN.
        chance_none sets Chance None from 0 to 100. count sets LLCT. When entries change and count is omitted, LLCT follows the new entry count. flags or template_flags sets the template flags byte. global_value sets LVLG for LVLI and LVLN.
        Every reference resolves through the target plugin draft, active index lookup rules, and plan symbols. A missing reference returns a structured error before the plan or target changes.
        Pass plan_id to add this edit to an existing pending plan for the same plugin.
        The default previews entry changes, counts, chances, flags, validation findings, and schema warnings without writing. apply=true applies the plan once and keeps a backup.
        Returns planId, status, targetPath, preview, validation, record identity, entries, entriesBefore, entryChanges, added masters, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            return _guard(
                lambda: editing.leveled_list_edit(
                    target,
                    record,
                    entries=entries,
                    add_entries=add_entries,
                    remove_entries=remove_entries,
                    remove_indices=remove_indices,
                    chance_none=chance_none,
                    count=count,
                    flags=flags,
                    template_flags=template_flags,
                    global_value=global_value,
                    plan_id=plan_id,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                    resolve_form_id=lambda query: _lookup(engine, query),
                    lookup_record=lambda query: _lookup(engine, query),
                )
            )

        return call(ctx, run)
