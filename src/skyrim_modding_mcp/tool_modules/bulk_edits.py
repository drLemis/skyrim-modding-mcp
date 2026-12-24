"""Bulk override, conflict resolution, leveled list merge, and batch edit tools."""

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
    def skyrim_bulk_override(
        ctx: Context[AppContext],
        target: str,
        source: str,
        records: list[Any] | None = None,
        form_ids: list[Any] | None = None,
        editor_ids: list[str] | None = None,
        signatures: list[str] | str | None = None,
        conflicts_only: bool = False,
        conflict_plugin: str | None = None,
        conflict_signature: str | None = None,
        conflict_limit: int = 100,
        replace: bool = False,
        limit: int | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Preview or apply a bulk copy of selected records into a target plugin.

        target is the workspace-relative or absolute destination plugin. source is the plugin file to copy from; relative names resolve in the workspace and then the configured Data folder.
        Select source records with records/form_ids/editor_ids (FormIDs or exact EditorIDs), signatures (one four-letter signature or a list), conflicts_only=true (uses active load-order conflicts from the index, filtered by conflict_plugin and conflict_signature), or a mix. Selections are combined and deduplicated by signature, origin plugin, and object ID; limit caps the unique selection.
        Each copy uses override_record rules: origin and object ID are preserved, required masters are added, and an existing target copy is refused unless replace=true.
        Pass plan_id to compose with an existing pending plan for the same plugin. The default previews one pending plan and reports counts, records, duplicates, unmatched conflicts, and added masters without writing. apply=true applies the plan once; a failure rolls the plan back and leaves the target and backups unchanged.
        Returns planId, status, preview, validation, records, counts, duplicates, unmatchedConflicts, addedMasters, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            try:
                conflict_set = None
                if conflicts_only:
                    found = engine.find_conflicts(
                        plugin=conflict_plugin or source,
                        signature=conflict_signature,
                        limit=conflict_limit,
                    )
                    conflict_set = list(found.get("results") or [])
                return editing.bulk_override(
                    target,
                    source,
                    records=records,
                    form_ids=form_ids,
                    editor_ids=editor_ids,
                    signatures=signatures,
                    conflict_set=conflict_set,
                    replace=replace,
                    limit=limit,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                    plan_id=plan_id,
                )
            except EditingError as exc:
                return exc.to_dict()

        return call(ctx, run)

    @mcp.tool(annotations=MUTATES)
    def skyrim_resolve_conflicts(
        ctx: Context[AppContext],
        target: str,
        strategy: str = "prefer-later",
        winner_plugin: str | None = None,
        winner_map: dict[str, str] | None = None,
        conflicts: list[dict[str, Any]] | None = None,
        plugin_filter: str | None = None,
        signature: str | None = None,
        limit: int = 100,
        replace: bool = True,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Preview or apply conflict resolution into a target patch plugin.

        Conflicts come from the active load order via skyrim_find_conflicts, or pass a conflicts list from its results. plugin_filter and signature narrow the conflict search, and limit caps it.
        strategy prefer-later copies the active load-order winner. prefer-plugin copies the copy from winner_plugin when that plugin overrides the record. manual copies the plugin mapped for each record in winner_map (keys accept refId, objectId, SIGNATURE:objectId, or EditorID; value "skip" leaves the record untouched). Records with no applicable winner are reported in skipped with a reason.
        Official master targets are refused unless allow_official_master=true. Pass plan_id to compose with an existing pending plan for the same plugin.
        The default previews one pending plan and reports affectedRecords, winning copies, skipped records with reasons, counts, and added masters without writing. apply=true applies the plan once; a failure rolls the plan back and leaves the target and backups unchanged.
        Returns planId, status, preview, validation, affectedRecords, skipped, counts, addedMasters, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            try:
                conflict_result = None
                conflict_list = conflicts
                if conflict_list is None:
                    conflict_result = engine.find_conflicts(
                        plugin=plugin_filter,
                        signature=signature,
                        limit=limit,
                    )
                    conflict_list = list(conflict_result.get("results") or [])
                return editing.resolve_conflicts(
                    target,
                    conflicts=conflict_list,
                    conflict_result=conflict_result,
                    strategy=strategy,
                    winner_plugin=winner_plugin,
                    winner_map=winner_map,
                    replace=replace,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                    plan_id=plan_id,
                )
            except EditingError as exc:
                return exc.to_dict()

        return call(ctx, run)

    @mcp.tool(annotations=MUTATES)
    def skyrim_merge_leveled_lists(
        ctx: Context[AppContext],
        target: str,
        record: str | int,
        donors: list[Any] | None = None,
        sources: list[Any] | None = None,
        strategy: str = "combine",
        chance_mode: str = "target",
        chance_none: int | None = None,
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Preview or apply a merge of donor leveled list entries into one target list.

        target is the plugin that contains the existing LVLI, LVLN, or LVSP record. record is its FormID or exact EditorID. donors (or sources) lists donor records as "Plugin.esp:0x800", "Plugin.esp:EditorId", or objects with plugin and record/formId/editorId; omit plugin to read a donor from the target plugin. Every donor must have the same signature as the target list.
        Target entries stay first and in order. Duplicate donor entries match on reference, level, and extra data. strategy combine (default) sums duplicate counts, keep-first skips duplicate donor entries, and append-all keeps every donor entry. LLCT count follows the merged list and is validated against the 255 entry limit.
        chance_mode target (default) keeps the target Chance None, min or max combines target and donor Chance None values, and first-donor takes the first donor value. chance_none sets an explicit 0-100 Chance None.
        Required masters are added and entry and extra-data references are validated before staging. The default previews one pending plan with entries, counts, chances, combined entry details, donors, validation findings, and added masters without writing. apply=true applies once; a failure rolls back and leaves the target and backups unchanged.
        Returns planId, status, preview, validation, leveledListMerge, counts, addedMasters, and backupId after apply.
        """

        def run(engine: Any) -> dict[str, Any]:
            return _guard(
                lambda: editing.merge_leveled_lists(
                    target,
                    record,
                    donors if donors is not None else sources,
                    strategy=strategy,
                    chance_mode=chance_mode,
                    chance_none=chance_none,
                    plan_id=plan_id,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                )
            )

        return call(ctx, run)

    @mcp.tool(annotations=MUTATES)
    def skyrim_batch_edit(
        ctx: Context[AppContext],
        target: str,
        operations: list[dict[str, Any]],
        plan_id: str | None = None,
        apply: bool = False,
        force: bool = False,
        allow_official_master: bool = False,
    ) -> dict[str, Any]:
        """Preview or apply an ordered list of editing operations as one atomic plan.

        target is the workspace-relative or absolute destination plugin. Each operation object has op set to override, delete, edit, create, or merge_leveled.
        override ops take source, formId/record, optional signature, and optional replace. delete ops take formId and optional signature. edit ops take record and operations (schema-path or raw subrecord record_edit operations). create ops accept record_create fields such as signature, editor_id, form_id, template, template_plugin, subrecords, fields, operations, flags, form_version, symbol, and masters. merge_leveled ops take record, donors/sources, and optional strategy, chance_mode, and chance_none.
        Operations run in list order in one plan transaction. Pass plan_id to append the batch to an existing pending plan for the same plugin. The default previews one pending plan with per-operation statuses, affected record counts, plugin preview counts, and validation findings without writing. apply=true applies once after validation; if any operation or apply validation fails, the plan is rolled back and the target and backups remain unchanged.
        Returns planId, status, preview, validation, batchOperations, affectedRecords, counts, addedMasters, rolledBack=false, and backupId after apply. On failure returns ok=false, errorType, failedIndex, operations with statuses, rolledBack=true, and targetUnchanged=true.
        """

        def run(engine: Any) -> dict[str, Any]:
            return _guard(
                lambda: editing.batch_edit(
                    target,
                    operations,
                    apply=apply,
                    force=force,
                    allow_official_master=allow_official_master,
                    plan_id=plan_id,
                    resolve_form_id=lambda query: _lookup(engine, query),
                )
            )

        return call(ctx, run)
