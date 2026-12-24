"""Bulk override copies, conflict resolution, leveled list merges, and batch edits.

All four workflows build on the existing editing helpers (override_record,
delete_record, record_edit, create_record, leveled_list_edit) and stage their
steps into one pending editing-core plan. The target is never written until a
plan is applied with apply=True, and any staging or apply failure rolls the
transaction back so the target and backups stay unchanged.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ..ids import hex24, hex32, parse_form_id, plugin_key
from . import containers_leveled as _cl
from . import field_edit as _field_edit
from . import new_records as _new_records
from . import records as _records
from .errors import EditingError
from .paths import resolve_target_path
from .plugins import PLUGIN_SUFFIXES
from .service import apply_plan, discard_plan, preview_plan, update_plan
from .store import load_plan_raw, read_draft, save_plan, write_draft

STRATEGY_ALIASES = {
    "prefer-later": "prefer-later",
    "prefer_later": "prefer-later",
    "later": "prefer-later",
    "load-order": "prefer-later",
    "load_order": "prefer-later",
    "loadorder": "prefer-later",
    "winner": "prefer-later",
    "prefer-plugin": "prefer-plugin",
    "prefer_plugin": "prefer-plugin",
    "plugin": "prefer-plugin",
    "manual": "manual",
    "explicit": "manual",
    "winner-map": "manual",
    "winner_map": "manual",
}
MERGE_STRATEGIES = {
    "combine": "combine",
    "merge": "combine",
    "sum": "combine",
    "keep-first": "keep-first",
    "keep_first": "keep-first",
    "dedupe": "keep-first",
    "deduplicate": "keep-first",
    "skip-duplicates": "keep-first",
    "append-all": "append-all",
    "append_all": "append-all",
    "append": "append-all",
}
CHANCE_MODES = {
    "target": "target",
    "keep": "target",
    "preserve": "target",
    "preserve-target": "target",
    "preserve_target": "target",
    "min": "min",
    "lowest": "min",
    "max": "max",
    "highest": "max",
    "first-donor": "first-donor",
    "first_donor": "first-donor",
    "donor": "first-donor",
    "first": "first-donor",
}
OVERRIDE_OPS = {"override", "override_record", "record_override"}
DELETE_OPS = {"delete", "delete_record", "record_delete"}
EDIT_OPS = {"edit", "field_edit", "record_edit"}
CREATE_OPS = {"create", "record_create", "create_record"}
MERGE_OPS = {
    "merge_leveled",
    "leveled_merge",
    "leveled_list_merge",
    "merge_leveled_lists",
}
MAX_LEVELED_ENTRIES = 0xFF
MAX_ENTRY_COUNT = 0xFFFF


class BulkEditError(EditingError):
    """Structured error for bulk editing workflows."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "bulk_edit_error",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


class BatchEditError(BulkEditError):
    """Structured error for a failed atomic batch edit."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "batch_failed",
        **details: Any,
    ) -> None:
        super().__init__(message, code=code, **details)


def _error(message: str, code: str = "bulk_edit_error", **details: Any) -> BulkEditError:
    return BulkEditError(message, code=code, **details)


def _check_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise _error(f"{label} must be true or false.", "invalid_argument", field=label)
    return value


def _resolve_writable_target(
    target: str | Path,
    *,
    allow_official_master: bool,
    workspace: str | Path | None,
) -> Path:
    if not isinstance(allow_official_master, bool):
        raise _error(
            "allow_official_master must be true or false.",
            "invalid_allow_official_master",
        )
    target_path = resolve_target_path(target, workspace=workspace)
    if target_path.suffix.lower() not in PLUGIN_SUFFIXES:
        raise _error(
            f"Target must be an .esp, .esm, or .esl plugin: {target_path}",
            "invalid_plugin_extension",
            targetPath=str(target_path),
        )
    _records._check_target_writable(
        target_path, allow_official_master=allow_official_master
    )
    if not target_path.is_file():
        raise _error(
            f"Target plugin not found: {target_path}",
            "plugin_not_found",
            targetPath=str(target_path),
        )
    if target_path.stat().st_size == 0:
        raise _error(
            f"Target plugin is empty: {target_path}",
            "invalid_plugin",
            targetPath=str(target_path),
        )
    return target_path


def _read_plan_or_target_bytes(
    target_path: Path,
    *,
    plan_id: str | None,
    home: str | Path | None,
    workspace: str | Path | None,
) -> bytes:
    if plan_id is not None:
        from .service import load_pending_plan

        plan = load_pending_plan(
            plan_id, target_path=target_path, home=home, workspace=workspace
        )
        return read_draft(plan)
    return target_path.read_bytes()


def _masters_of(data: bytes, plugin_name: str) -> list[str]:
    try:
        return list(_records.parse_plugin_bytes(data, name=plugin_name).masters)
    except Exception:
        return []


class _PlanTransaction:
    """Track one plan across composed steps and restore it on failure."""

    def __init__(
        self,
        *,
        plan_id: str | None = None,
        home: str | Path | None = None,
        workspace: str | Path | None = None,
    ) -> None:
        self.home = home
        self.workspace = workspace
        self.plan_id = plan_id
        self.created = False
        self._snapshot_plan: dict[str, Any] | None = None
        self._snapshot_draft: bytes | None = None
        if plan_id is not None:
            plan = load_plan_raw(plan_id, home=home)
            self._snapshot_plan = copy.deepcopy(plan)
            self._snapshot_draft = read_draft(plan)

    def track(self, result: Mapping[str, Any]) -> str:
        value = result.get("planId")
        if not value:
            raise _error(
                "Editing step did not return a plan id.",
                "missing_plan_id",
            )
        plan_id = str(value)
        if self.plan_id is None:
            self.plan_id = plan_id
            self.created = True
        elif plan_id != self.plan_id:
            raise _error(
                "Editing step returned a different plan id.",
                "plan_mismatch",
                expectedPlanId=self.plan_id,
                actualPlanId=plan_id,
            )
        return self.plan_id

    def rollback(self) -> None:
        try:
            if self._snapshot_plan is not None and self._snapshot_draft is not None:
                write_draft(self._snapshot_plan, self._snapshot_draft)
                save_plan(self._snapshot_plan, home=self.home)
            elif self.created and self.plan_id is not None:
                discard_plan(self.plan_id, home=self.home)
        except Exception:
            pass


def _decorate_plan_result(
    result: dict[str, Any],
    key: str,
    report: dict[str, Any],
    *,
    home: str | Path | None = None,
) -> dict[str, Any]:
    out = dict(result)
    plan_id = out.get("planId")
    preview = dict(out.get("preview") or {})
    preview[key] = report
    out["preview"] = preview
    if isinstance(plan_id, str) and plan_id:
        try:
            stored = load_plan_raw(plan_id, home=home)
            metadata = dict(stored.get("metadata") or {})
            metadata[key] = report
            saved = update_plan(
                plan_id,
                preview=preview,
                metadata=metadata,
                home=home,
            )
            out["metadata"] = dict(saved.get("metadata") or metadata)
        except Exception:
            pass
    return out


def _add_masters(target_list: list[str], names: Sequence[str]) -> None:
    known = {item.casefold() for item in target_list}
    for name in names:
        if not name:
            continue
        key = str(name).casefold()
        if key not in known:
            known.add(key)
            target_list.append(str(name))


def _record_origin_key(raw_form_id: int, masters: list[str], plugin_name: str) -> tuple[str, int]:
    return _records._record_origin(raw_form_id, masters, plugin_name)


# ---------------------------------------------------------------------------
# Bulk override copy
# ---------------------------------------------------------------------------


def _source_records(
    source: str | Path,
    *,
    workspace: str | Path | None,
) -> tuple[Path, list[dict[str, Any]]]:
    source_path = _records._resolve_source_plugin(source, workspace=workspace)
    try:
        plugin = _records.parse_plugin_bytes(
            source_path.read_bytes(), name=source_path.name
        )
    except Exception as exc:
        raise _error(
            f"Source plugin could not be parsed: {source_path.name}",
            "invalid_plugin",
            sourcePath=str(source_path),
            detail=str(exc),
        ) from exc
    entries: list[dict[str, Any]] = []
    for record in _records._iter_records(plugin.children):
        origin, object_id = _record_origin_key(
            record.form_id, plugin.masters, source_path.name
        )
        entries.append(
            {
                "rawFormId": int(record.form_id),
                "signature": record.signature.decode("ascii", "replace"),
                "origin": origin,
                "originKey": origin.casefold(),
                "objectId": object_id,
                "record": record,
                "editorId": None,
                "editorLoaded": False,
            }
        )
    return source_path, entries


def _entry_editor(entry: dict[str, Any]) -> str | None:
    if not entry["editorLoaded"]:
        entry["editorId"] = _records._record_editor_id(entry["record"])
        entry["editorLoaded"] = True
    return entry["editorId"]


def _normalize_signatures(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items: list[Any] = [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
    else:
        raise _error(
            "signatures must be a four-letter signature or a list of signatures.",
            "invalid_signature",
            signatures=value,
        )
    result: list[str] = []
    for item in items:
        if not isinstance(item, str) or len(item.strip()) != 4:
            raise _error(
                f"Invalid record signature: {item!r}. Use four characters, for example STAT.",
                "invalid_signature",
                signature=item,
            )
        text = item.strip().upper()
        if text not in result:
            result.append(text)
    return result


def _selector_reference(item: Any) -> tuple[Any, str | None]:
    if isinstance(item, Mapping):
        signature = item.get("signature")
        sig_text = str(signature).strip().upper() if signature else None
        for key in (
            "record",
            "ref",
            "formId",
            "form_id",
            "formid",
            "editorId",
            "editor_id",
        ):
            if item.get(key) is not None:
                return item.get(key), sig_text
        raise _error(
            "Record selector object requires record, formId, or editorId.",
            "invalid_record_selector",
            selector=item,
        )
    return item, None


def _find_source_entry(
    entries: list[dict[str, Any]],
    reference: Any,
    signature: str | None,
    *,
    source_name: str,
) -> dict[str, Any]:
    if isinstance(reference, bool) or reference is None:
        raise _error(
            "Record reference must be a FormID or EditorID.",
            "invalid_record_selector",
            reference=reference,
        )
    candidates: list[dict[str, Any]] = []
    fid: int | None = None
    if isinstance(reference, int):
        fid = reference & 0xFFFFFFFF
    else:
        fid = parse_form_id(reference)
    if fid is not None:
        raw = int(fid) & 0xFFFFFFFF
        candidates = [e for e in entries if e["rawFormId"] == raw]
        if not candidates:
            candidates = [e for e in entries if e["objectId"] == (raw & 0xFFFFFF)]
    else:
        wanted = str(reference).strip().casefold()
        if not wanted:
            raise _error(
                "Record selector is empty.",
                "invalid_record_selector",
            )
        candidates = [
            e for e in entries if (_entry_editor(e) or "").casefold() == wanted
        ]
    if signature:
        candidates = [e for e in candidates if e["signature"] == signature]
    if not candidates:
        raise _error(
            f"Record {reference!r} was not found in {source_name}.",
            "record_not_found",
            record=reference,
            signature=signature,
            source=source_name,
        )
    if len(candidates) > 1:
        raise _error(
            f"Record selector {reference!r} matches more than one record in {source_name}; "
            "pass a full raw FormID or signature.",
            "ambiguous_record",
            record=reference,
            source=source_name,
            matches=[
                {
                    "signature": e["signature"],
                    "formId": hex32(e["rawFormId"]),
                    "origin": e["origin"],
                    "objectId": hex24(e["objectId"]),
                }
                for e in candidates
            ],
        )
    return candidates[0]


def _conflict_object_id(conflict: Mapping[str, Any]) -> int | None:
    for key in ("objectId", "object_id", "refId", "ref_id", "formId", "form_id"):
        value = conflict.get(key)
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value & 0xFFFFFF
        parsed = parse_form_id(value)
        if parsed is not None:
            return int(parsed) & 0xFFFFFF
    return None


def _select_from_conflicts(
    conflict_set: Sequence[Mapping[str, Any]],
    entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    selected: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []
    for index, conflict in enumerate(conflict_set):
        if not isinstance(conflict, Mapping):
            raise _error(
                "Each conflict_set item must be a conflict object.",
                "invalid_conflict",
                conflict=conflict,
            )
        object_id = _conflict_object_id(conflict)
        signature = str(conflict.get("signature") or "").strip().upper()
        definition = conflict.get("definitionPlugin") or conflict.get("origin")
        editor_id = conflict.get("editorId")
        if object_id is not None:
            candidates = [e for e in entries if e["objectId"] == object_id]
        elif editor_id:
            wanted = str(editor_id).casefold()
            candidates = [
                e for e in entries if (_entry_editor(e) or "").casefold() == wanted
            ]
        else:
            raise _error(
                "Conflict entry requires objectId, refId, formId, or editorId.",
                "invalid_conflict",
                conflict=conflict,
            )
        if signature:
            candidates = [e for e in candidates if e["signature"] == signature]
        if definition:
            definition_key = str(definition).casefold()
            candidates = [
                e for e in candidates if e["originKey"] == definition_key
            ]
        if not candidates:
            unmatched.append(
                {
                    "index": index,
                    "signature": signature or None,
                    "objectId": hex24(object_id) if object_id is not None else None,
                    "editorId": editor_id,
                    "definitionPlugin": definition,
                    "reason": "not_in_source",
                }
            )
            continue
        if len(candidates) > 1:
            raise _error(
                "Conflict entry matches more than one source record; include signature "
                "and definitionPlugin in the conflict entry.",
                "ambiguous_record",
                conflictIndex=index,
                objectId=hex24(candidates[0]["objectId"]),
                matches=[
                    {
                        "signature": e["signature"],
                        "formId": hex32(e["rawFormId"]),
                        "origin": e["origin"],
                    }
                    for e in candidates
                ],
            )
        selected.append(candidates[0])
    return selected, unmatched


def bulk_override(
    target: str | Path,
    source: str | Path,
    *,
    records: Sequence[Any] | None = None,
    form_ids: Sequence[Any] | None = None,
    editor_ids: Sequence[str] | None = None,
    signatures: Sequence[str] | str | None = None,
    conflict_set: Sequence[Mapping[str, Any]] | None = None,
    replace: bool = False,
    limit: int | None = None,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    plan_id: str | None = None,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Copy multiple selected records from one source plugin into a target plugin.

    Select records by explicit ``records``/``form_ids``/``editor_ids``,
    by one or more ``signatures``, or by a ``conflict_set`` (the ``results``
    list from skyrim_find_conflicts). Selections are combined and deduplicated
    by signature, origin plugin, and 24-bit object ID. Each copy uses the
    override_record rules: origin and object ID are preserved, required
    masters are added, and existing target copies are refused unless
    replace=True. The default previews one pending plan and writes nothing;
    apply=True applies it once. Any failure rolls the plan back.
    """
    _check_bool(replace, "replace")
    _check_bool(apply, "apply")
    _check_bool(force, "force")
    if limit is not None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise _error(
                "limit must be a nonnegative integer.",
                "invalid_argument",
                field="limit",
                value=limit,
            )
    target_path = _resolve_writable_target(
        target, allow_official_master=allow_official_master, workspace=workspace
    )
    target_name = target_path.name
    source_path, entries = _source_records(source, workspace=workspace)
    source_name = source_path.name

    explicit_items: list[Any] = []
    for group in (records, form_ids, editor_ids):
        if group is not None:
            if isinstance(group, (str, bytes, Mapping)):
                explicit_items.append(group)
            elif isinstance(group, Sequence):
                explicit_items.extend(list(group))
            else:
                raise _error(
                    "records, form_ids, and editor_ids must be lists of record references.",
                    "invalid_record_selector",
                )
    sig_list = _normalize_signatures(signatures)
    conflict_items = list(conflict_set) if conflict_set is not None else []

    if not explicit_items and not sig_list and not conflict_items:
        raise _error(
            "Provide records, form_ids, editor_ids, signatures, or conflict_set to "
            "select source records.",
            "no_selection",
        )

    candidates: list[dict[str, Any]] = []
    requested = 0
    for item in explicit_items:
        reference, sig = _selector_reference(item)
        candidates.append(
            _find_source_entry(entries, reference, sig, source_name=source_name)
        )
        requested += 1

    if sig_list:
        matched = [e for e in entries if e["signature"] in sig_list]
        candidates.extend(matched)
        requested += len(matched)

    unmatched_conflicts: list[dict[str, Any]] = []
    if conflict_items:
        matched_conflicts, unmatched_conflicts = _select_from_conflicts(
            conflict_items, entries
        )
        candidates.extend(matched_conflicts)
        requested += len(matched_conflicts)

    unique: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    duplicates: list[dict[str, Any]] = []
    for entry in candidates:
        identity = (entry["signature"], entry["originKey"], int(entry["objectId"]))
        if identity in seen:
            duplicates.append(
                {
                    "signature": entry["signature"],
                    "origin": entry["origin"],
                    "objectId": hex24(entry["objectId"]),
                    "sourceFormId": hex32(entry["rawFormId"]),
                }
            )
            continue
        seen.add(identity)
        unique.append(entry)

    limited = 0
    selected = unique
    if limit is not None and len(unique) > limit:
        limited = len(unique) - limit
        selected = unique[:limit]
    if not selected:
        raise _error(
            f"No records in {source_name} matched the selection.",
            "no_records_selected",
            source=source_name,
            target=target_name,
            unmatchedConflicts=unmatched_conflicts,
        )

    current_bytes = _read_plan_or_target_bytes(
        target_path, plan_id=plan_id, home=home, workspace=workspace
    )
    masters_before = _masters_of(current_bytes, target_name)
    tx = _PlanTransaction(plan_id=plan_id, home=home, workspace=workspace)
    staged: list[dict[str, Any]] = []
    added_masters: list[str] = []
    try:
        for entry in selected:
            result = _records.override_record(
                source_path,
                int(entry["rawFormId"]),
                target_path,
                signature=entry["signature"],
                replace=replace,
                apply=False,
                allow_official_master=allow_official_master,
                plan_id=tx.plan_id,
                home=home,
                workspace=workspace,
            )
            tx.track(result)
            _add_masters(added_masters, result.get("addedMasters") or [])
            staged.append(result)
    except Exception as exc:
        tx.rollback()
        raise _with_rollback_details(
            exc,
            {
                "stage": "operation",
                "rolledBack": True,
                "targetPath": str(target_path),
                "processedCount": len(staged),
            },
        )

    assert tx.plan_id is not None
    final_result: dict[str, Any]
    status = "previewed"
    try:
        if apply:
            final_result = apply_plan(
                tx.plan_id,
                home=home,
                workspace=workspace,
                force=force,
            )
            status = "applied"
        else:
            final_result = dict(staged[-1])
    except Exception as exc:
        tx.rollback()
        raise _with_rollback_details(
            exc,
            {
                "stage": "apply",
                "rolledBack": True,
                "targetPath": str(target_path),
                "processedCount": len(staged),
            },
        )

    record_reports: list[dict[str, Any]] = []
    replaced_count = 0
    for index, result in enumerate(staged):
        replaced = bool(result.get("replaced"))
        if replaced:
            replaced_count += 1
        record_reports.append(
            {
                "index": index,
                "status": status,
                "signature": result.get("signature"),
                "sourceFormId": result.get("sourceFormId"),
                "formId": result.get("formId"),
                "origin": result.get("origin"),
                "objectId": result.get("objectId"),
                "editorId": result.get("editorId"),
                "replaced": replaced,
                "addedMasters": list(result.get("addedMasters") or []),
            }
        )
    counts = {
        "requested": requested,
        "selected": len(selected),
        "duplicates": len(duplicates),
        "limited": limited,
        "processed": len(staged),
        "added": len(staged) - replaced_count,
        "replaced": replaced_count,
        "unmatchedConflicts": len(unmatched_conflicts),
        "mastersAdded": len(added_masters),
    }
    report: dict[str, Any] = {
        "action": "bulk_override",
        "status": status,
        "sourcePlugin": source_name,
        "sourcePath": str(source_path),
        "targetPlugin": target_name,
        "targetPath": str(target_path),
        "replace": replace,
        "records": record_reports,
        "duplicates": duplicates,
        "unmatchedConflicts": unmatched_conflicts,
        "counts": counts,
        "addedMasters": added_masters,
        "mastersBefore": masters_before,
        "mastersAfter": final_result.get("masters") or masters_before,
    }
    out = dict(final_result)
    out.update(
        {
            "action": "bulk_override",
            "sourcePath": str(source_path),
            "targetPath": str(target_path),
            "records": record_reports,
            "duplicates": duplicates,
            "unmatchedConflicts": unmatched_conflicts,
            "counts": counts,
            "addedMasters": added_masters,
            "mastersBefore": masters_before,
            "mastersAfter": final_result.get("masters") or masters_before,
        }
    )
    return _decorate_plan_result(out, "bulkOverride", report, home=home)


def _with_rollback_details(exc: BaseException, details: dict[str, Any]) -> BaseException:
    if isinstance(exc, EditingError):
        exc.details.update(details)
        return exc
    wrapped = _error(
        f"{type(exc).__name__}: {exc}",
        "bulk_edit_failed",
        **details,
    )
    return wrapped


# ---------------------------------------------------------------------------
# Conflict resolution
# ---------------------------------------------------------------------------


def _normalize_strategy(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _error(
            "strategy must be prefer-later, prefer-plugin, or manual.",
            "invalid_strategy",
            allowedStrategies=["prefer-later", "prefer-plugin", "manual"],
        )
    key = value.strip().lower().replace(" ", "-")
    normalized = STRATEGY_ALIASES.get(key) or STRATEGY_ALIASES.get(key.replace("-", "_"))
    if normalized is None:
        raise _error(
            f"Unknown conflict strategy {value!r}. Use prefer-later, prefer-plugin, or manual.",
            "invalid_strategy",
            strategy=value,
            allowedStrategies=["prefer-later", "prefer-plugin", "manual"],
        )
    return normalized


def _manual_key_variants(key: Any) -> list[str]:
    text = str(key).strip().casefold()
    variants = [text]
    if ":" in text:
        left, right = text.split(":", 1)
        fid = parse_form_id(right)
        if fid is not None:
            variants.append(f"{left}:{hex24(fid)}".casefold())
            variants.append(f"{left}:{hex32(fid & 0xFFFFFF)}".casefold())
    else:
        fid = parse_form_id(text)
        if fid is not None:
            variants.append(hex24(fid).casefold())
            variants.append(hex32(fid & 0xFFFFFF).casefold())
    result: list[str] = []
    for item in variants:
        if item not in result:
            result.append(item)
    return result


def _manual_conflict_keys(conflict: Mapping[str, Any]) -> list[str]:
    keys: list[str] = []
    object_id = _conflict_object_id(conflict)
    signature = str(conflict.get("signature") or "").strip()
    for name in ("refId", "objectId", "formId"):
        value = conflict.get(name)
        if value is not None:
            keys.append(str(value).strip().casefold())
    if object_id is not None:
        keys.append(hex24(object_id).casefold())
        keys.append(hex32(object_id).casefold())
        if signature:
            keys.append(f"{signature}:{hex24(object_id)}".casefold())
            keys.append(f"{signature}:{hex32(object_id)}".casefold())
    editor_id = conflict.get("editorId")
    if editor_id:
        keys.append(str(editor_id).strip().casefold())
    result: list[str] = []
    for item in keys:
        if item not in result:
            result.append(item)
    return result


def _manual_winner(
    winner_map: Mapping[str, Any],
    conflict: Mapping[str, Any],
) -> tuple[bool, Any]:
    normalized: dict[str, Any] = {}
    for raw_key, value in winner_map.items():
        for variant in _manual_key_variants(raw_key):
            normalized.setdefault(variant, value)
    for candidate in _manual_conflict_keys(conflict):
        for variant in _manual_key_variants(candidate):
            if variant in normalized:
                return True, normalized[variant]
    return False, None


def _conflict_identity(conflict: Mapping[str, Any]) -> dict[str, Any]:
    object_id = _conflict_object_id(conflict)
    return {
        "refId": conflict.get("refId")
        or (hex32(object_id) if object_id is not None else None),
        "objectId": conflict.get("objectId")
        or (hex24(object_id) if object_id is not None else None),
        "signature": conflict.get("signature"),
        "editorId": conflict.get("editorId"),
        "definitionPlugin": conflict.get("definitionPlugin"),
        "winningPlugin": conflict.get("winningPlugin"),
    }


def _source_plugin_path(
    plugin_name: str,
    plugin_paths: Mapping[str, str | Path] | None,
    *,
    workspace: str | Path | None,
) -> Path:
    candidate: str | Path = plugin_name
    if plugin_paths:
        wanted = plugin_key(plugin_name)
        for key, value in plugin_paths.items():
            if plugin_key(str(key)) == wanted:
                candidate = value
                break
    return _records._resolve_source_plugin(candidate, workspace=workspace)


def _find_source_copy_record(
    source_path: Path,
    *,
    plugin_cache: dict[str, tuple[Path, _records.ParsedPlugin]],
    conflict: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    cache_key = str(source_path.resolve()).casefold()
    cached = plugin_cache.get(cache_key)
    if cached is None:
        try:
            parsed = _records.parse_plugin_bytes(
                source_path.read_bytes(), name=source_path.name
            )
        except Exception as exc:
            raise _error(
                f"Source plugin could not be parsed: {source_path.name}",
                "invalid_plugin",
                sourcePath=str(source_path),
                detail=str(exc),
            ) from exc
        plugin_cache[cache_key] = (source_path, parsed)
    else:
        source_path, parsed = cached
    object_id = _conflict_object_id(conflict)
    if object_id is None:
        return None, "conflict_missing_object_id"
    signature = str(conflict.get("signature") or "").strip().upper()
    definition = conflict.get("definitionPlugin")
    definition_key = str(definition).casefold() if definition else None
    matches: list[_records.RawRecord] = []
    for record in _records._iter_records(parsed.children):
        record_signature = record.signature.decode("ascii", "replace")
        if signature and record_signature != signature:
            continue
        origin, obj = _record_origin_key(
            record.form_id, parsed.masters, source_path.name
        )
        if obj != object_id:
            continue
        if definition_key and origin.casefold() != definition_key:
            continue
        matches.append(record)
    if not matches:
        return None, "winner_copy_missing"
    if len(matches) > 1:
        raise _error(
            f"Source plugin {source_path.name} has more than one copy of "
            f"{signature or 'record'} {hex24(object_id)}.",
            "ambiguous_record",
            source=source_path.name,
            objectId=hex24(object_id),
            signature=signature or None,
        )
    record = matches[0]
    origin, obj = _record_origin_key(
        record.form_id, parsed.masters, source_path.name
    )
    return (
        {
            "rawFormId": int(record.form_id),
            "signature": record.signature.decode("ascii", "replace"),
            "origin": origin,
            "objectId": obj,
            "editorId": _records._record_editor_id(record),
        },
        None,
    )


def resolve_conflicts(
    target: str | Path,
    *,
    conflicts: Sequence[Mapping[str, Any]] | None = None,
    conflict_result: Mapping[str, Any] | None = None,
    strategy: str = "prefer-later",
    winner_plugin: str | None = None,
    winner_map: Mapping[str, Any] | None = None,
    plugin_paths: Mapping[str, str | Path] | None = None,
    signatures: Sequence[str] | None = None,
    replace: bool = True,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    plan_id: str | None = None,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve conflicts into a target patch plugin using a winner policy.

    ``conflicts`` accepts the ``results`` list from skyrim_find_conflicts (or
    ``conflict_result`` accepts the full reply for truncation counts). Policies:
    prefer-later copies the active load-order winner, prefer-plugin copies the
    copy from winner_plugin when present, and manual copies the plugin mapped to
    each record in winner_map (mapping refId, objectId, SIGNATURE:objectId, or
    EditorID to a plugin; "skip" leaves the record untouched). Records with no
    applicable mapping are reported as skipped. Official master targets are
    refused unless allow_official_master=True.
    """
    _check_bool(replace, "replace")
    _check_bool(apply, "apply")
    _check_bool(force, "force")
    policy = _normalize_strategy(strategy)
    if policy == "prefer-plugin":
        if not isinstance(winner_plugin, str) or not winner_plugin.strip():
            raise _error(
                "strategy prefer-plugin requires winner_plugin.",
                "missing_winner_plugin",
                strategy=policy,
            )
    if policy == "manual":
        if not isinstance(winner_map, Mapping):
            raise _error(
                "strategy manual requires winner_map.",
                "missing_winner_map",
                strategy=policy,
            )

    target_path = _resolve_writable_target(
        target, allow_official_master=allow_official_master, workspace=workspace
    )
    target_name = target_path.name

    total_matched: int | None = None
    truncated = False
    if conflicts is None:
        if conflict_result is None:
            raise _error(
                "Provide conflicts or conflict_result from skyrim_find_conflicts.",
                "missing_conflicts",
            )
        conflicts = list(conflict_result.get("results") or [])
        if conflict_result.get("totalMatched") is not None:
            total_matched = int(conflict_result["totalMatched"])
        truncated = bool(conflict_result.get("truncated"))
    elif conflict_result is not None:
        if conflict_result.get("totalMatched") is not None:
            total_matched = int(conflict_result["totalMatched"])
        truncated = bool(conflict_result.get("truncated"))

    conflict_list = list(conflicts)
    signature_filter = (
        {item.strip().upper() for item in signatures if str(item).strip()}
        if signatures
        else set()
    )
    if signature_filter:
        conflict_list = [
            item
            for item in conflict_list
            if str(item.get("signature") or "").strip().upper() in signature_filter
        ]

    plugin_cache: dict[str, tuple[Path, _records.ParsedPlugin]] = {}
    planned: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for conflict in conflict_list:
        if not isinstance(conflict, Mapping):
            raise _error(
                "Each conflict item must be a conflict object.",
                "invalid_conflict",
                conflict=conflict,
            )
        identity = _conflict_identity(conflict)
        overriding_raw = conflict.get("overridingPlugins") or []
        overriding = [str(item) for item in overriding_raw if str(item).strip()]
        winning_raw = conflict.get("winningPlugin")
        winning = str(winning_raw) if winning_raw else None
        if not overriding and winning:
            overriding = [winning]
        if not overriding:
            skipped.append(
                {
                    **identity,
                    "reason": "no_overriding_copies",
                }
            )
            continue

        selected: str | None = None
        if policy == "prefer-later":
            if winning and any(item.casefold() == winning.casefold() for item in overriding):
                selected = next(
                    item for item in overriding if item.casefold() == winning.casefold()
                )
            else:
                selected = overriding[-1]
        elif policy == "prefer-plugin":
            wanted = str(winner_plugin).strip().casefold()
            for item in overriding:
                if item.casefold() == wanted or plugin_key(item) == plugin_key(wanted):
                    selected = item
                    break
            if selected is None:
                skipped.append(
                    {
                        **identity,
                        "reason": "preferred_plugin_absent",
                        "preferredPlugin": winner_plugin,
                        "overridingPlugins": overriding,
                    }
                )
                continue
        else:
            found, value = _manual_winner(winner_map or {}, conflict)
            if not found:
                skipped.append(
                    {
                        **identity,
                        "reason": "no_manual_winner",
                        "overridingPlugins": overriding,
                    }
                )
                continue
            if value is None or value is False or (
                isinstance(value, str)
                and value.strip().casefold() in ("", "skip", "none", "null")
            ):
                skipped.append(
                    {
                        **identity,
                        "reason": "manual_skip",
                        "overridingPlugins": overriding,
                    }
                )
                continue
            if not isinstance(value, str) or not value.strip():
                raise _error(
                    "winner_map values must be plugin names or 'skip'.",
                    "invalid_winner_map",
                    value=value,
                )
            wanted = value.strip().casefold()
            for item in overriding:
                if item.casefold() == wanted or plugin_key(item) == plugin_key(wanted):
                    selected = item
                    break
            if selected is None:
                skipped.append(
                    {
                        **identity,
                        "reason": "winner_not_in_conflict",
                        "requestedWinner": value,
                        "overridingPlugins": overriding,
                    }
                )
                continue

        if plugin_key(selected) == plugin_key(target_name):
            skipped.append(
                {
                    **identity,
                    "reason": "winner_is_target",
                    "selectedPlugin": selected,
                    "overridingPlugins": overriding,
                }
            )
            continue
        source_path = _source_plugin_path(
            selected, plugin_paths, workspace=workspace
        )
        if source_path.resolve() == target_path.resolve():
            skipped.append(
                {
                    **identity,
                    "reason": "winner_is_target",
                    "selectedPlugin": selected,
                    "overridingPlugins": overriding,
                }
            )
            continue
        source_copy, reason = _find_source_copy_record(
            source_path,
            plugin_cache=plugin_cache,
            conflict=conflict,
        )
        if reason is not None or source_copy is None:
            skipped.append(
                {
                    **identity,
                    "reason": reason or "winner_copy_missing",
                    "selectedPlugin": selected,
                    "overridingPlugins": overriding,
                }
            )
            continue
        change_summary = conflict.get("changeSummary")
        planned.append(
            {
                "identity": identity,
                "selectedPlugin": selected,
                "sourcePath": source_path,
                "sourceCopy": source_copy,
                "overridingPlugins": overriding,
                "identical": (
                    bool(change_summary.get("identical"))
                    if isinstance(change_summary, Mapping)
                    and "identical" in change_summary
                    else None
                ),
                "fieldChangeCounts": (
                    dict(change_summary.get("counts") or {})
                    if isinstance(change_summary, Mapping)
                    and isinstance(change_summary.get("counts"), Mapping)
                    else None
                ),
            }
        )

    counts: dict[str, Any] = {
        "conflicts": len(conflict_list),
        "affected": len(planned),
        "resolved": len(planned),
        "skipped": len(skipped),
        "copied": 0,
        "replaced": 0,
        "added": 0,
        "mastersAdded": 0,
    }
    if total_matched is not None:
        counts["totalMatched"] = total_matched
    report_base: dict[str, Any] = {
        "action": "resolve_conflicts",
        "strategy": policy,
        "winnerPlugin": winner_plugin if policy == "prefer-plugin" else None,
        "winnerMap": (
            {str(k): v for k, v in winner_map.items()}
            if policy == "manual" and winner_map is not None
            else None
        ),
        "targetPlugin": target_name,
        "targetPath": str(target_path),
        "truncated": truncated,
        "counts": counts,
        "skipped": skipped,
    }

    if not planned:
        report = dict(report_base)
        report["status"] = "noop"
        report["affectedRecords"] = []
        report["addedMasters"] = []
        return {
            "ok": True,
            "action": "resolve_conflicts",
            "status": "noop",
            "planId": None,
            "targetPath": str(target_path),
            "conflictResolution": report,
            "affectedRecords": [],
            "skipped": skipped,
            "counts": counts,
            "truncated": truncated,
        }

    current_bytes = _read_plan_or_target_bytes(
        target_path, plan_id=plan_id, home=home, workspace=workspace
    )
    masters_before = _masters_of(current_bytes, target_name)
    tx = _PlanTransaction(plan_id=plan_id, home=home, workspace=workspace)
    staged: list[dict[str, Any]] = []
    added_masters: list[str] = []
    try:
        for item in planned:
            copy_info = item["sourceCopy"]
            result = _records.override_record(
                item["sourcePath"],
                int(copy_info["rawFormId"]),
                target_path,
                signature=copy_info["signature"],
                replace=replace,
                apply=False,
                allow_official_master=allow_official_master,
                plan_id=tx.plan_id,
                home=home,
                workspace=workspace,
            )
            tx.track(result)
            _add_masters(added_masters, result.get("addedMasters") or [])
            staged.append(result)
    except Exception as exc:
        tx.rollback()
        raise _with_rollback_details(
            exc,
            {
                "stage": "operation",
                "rolledBack": True,
                "targetPath": str(target_path),
                "processedCount": len(staged),
            },
        )

    assert tx.plan_id is not None
    final_result: dict[str, Any]
    status = "previewed"
    try:
        if apply:
            final_result = apply_plan(
                tx.plan_id,
                home=home,
                workspace=workspace,
                force=force,
            )
            status = "applied"
        else:
            final_result = dict(staged[-1])
    except Exception as exc:
        tx.rollback()
        raise _with_rollback_details(
            exc,
            {
                "stage": "apply",
                "rolledBack": True,
                "targetPath": str(target_path),
                "processedCount": len(staged),
            },
        )

    affected_records: list[dict[str, Any]] = []
    replaced_count = 0
    for item, result in zip(planned, staged):
        identity = item["identity"]
        replaced = bool(result.get("replaced"))
        if replaced:
            replaced_count += 1
        affected_records.append(
            {
                "index": len(affected_records),
                "status": status,
                **identity,
                "selectedPlugin": item["selectedPlugin"],
                "originalWinningPlugin": identity.get("winningPlugin"),
                "identical": item["identical"],
                "fieldChangeCounts": item["fieldChangeCounts"],
                "overridingPlugins": item["overridingPlugins"],
                "formId": result.get("formId"),
                "sourceFormId": result.get("sourceFormId"),
                "origin": result.get("origin"),
                "objectId": result.get("objectId"),
                "editorId": result.get("editorId") or identity.get("editorId"),
                "replaced": replaced,
                "addedMasters": list(result.get("addedMasters") or []),
            }
        )
    counts.update(
        {
            "copied": len(staged),
            "replaced": replaced_count,
            "added": len(staged) - replaced_count,
            "mastersAdded": len(added_masters),
        }
    )
    report: dict[str, Any] = {
        **report_base,
        "status": status,
        "affectedRecords": affected_records,
        "addedMasters": added_masters,
        "mastersBefore": masters_before,
        "mastersAfter": final_result.get("masters") or masters_before,
    }
    out = dict(final_result)
    out.update(
        {
            "action": "resolve_conflicts",
            "targetPath": str(target_path),
            "affectedRecords": affected_records,
            "skipped": skipped,
            "counts": counts,
            "addedMasters": added_masters,
            "mastersBefore": masters_before,
            "mastersAfter": final_result.get("masters") or masters_before,
        }
    )
    return _decorate_plan_result(out, "conflictResolution", report, home=home)


# ---------------------------------------------------------------------------
# Leveled list merge
# ---------------------------------------------------------------------------


def _normalize_merge_strategy(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _error(
            "strategy must be combine, keep-first, or append-all.",
            "invalid_merge_strategy",
            allowedStrategies=["combine", "keep-first", "append-all"],
        )
    key = value.strip().lower().replace(" ", "-")
    normalized = MERGE_STRATEGIES.get(key) or MERGE_STRATEGIES.get(
        key.replace("-", "_")
    )
    if normalized is None:
        raise _error(
            f"Unknown leveled list merge strategy {value!r}. "
            "Use combine, keep-first, or append-all.",
            "invalid_merge_strategy",
            strategy=value,
            allowedStrategies=["combine", "keep-first", "append-all"],
        )
    return normalized


def _normalize_chance_mode(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _error(
            "chance_mode must be target, min, max, or first-donor.",
            "invalid_chance_mode",
            allowedModes=["target", "min", "max", "first-donor"],
        )
    key = value.strip().lower().replace(" ", "-")
    normalized = CHANCE_MODES.get(key) or CHANCE_MODES.get(key.replace("-", "_"))
    if normalized is None:
        raise _error(
            f"Unknown chance_mode {value!r}. Use target, min, max, or first-donor.",
            "invalid_chance_mode",
            chance_mode=value,
            allowedModes=["target", "min", "max", "first-donor"],
        )
    return normalized


def _parse_donor_spec(spec: Any, index: int) -> tuple[str | None, Any]:
    if isinstance(spec, Mapping):
        plugin = (
            spec.get("plugin")
            or spec.get("sourcePlugin")
            or spec.get("source_plugin")
            or spec.get("source")
        )
        record = None
        for key in ("record", "formId", "form_id", "editorId", "editor_id", "ref"):
            if spec.get(key) is not None:
                record = spec.get(key)
                break
        if record is None:
            raise _error(
                f"Donor {index} requires record, formId, or editorId.",
                "invalid_donor",
                donorIndex=index,
                donor=spec,
            )
        return (str(plugin) if plugin is not None else None), record
    if isinstance(spec, str):
        text = spec.strip()
        if not text:
            raise _error(
                f"Donor {index} is empty.",
                "invalid_donor",
                donorIndex=index,
            )
        if ":" in text and not text.lower().startswith("formid:"):
            left, right = text.split(":", 1)
            if left.strip() and right.strip():
                return left.strip(), right.strip()
        return None, text
    raise _error(
        f"Donor {index} must be a record reference string or object.",
        "invalid_donor",
        donorIndex=index,
        donor=spec,
    )


def _find_leveled_record(
    plugin: _records.ParsedPlugin,
    plugin_name: str,
    reference: Any,
) -> tuple[_records.RawRecord, str, dict[str, Any]]:
    records = _records._iter_records(plugin.children)
    matches: list[_records.RawRecord] = []
    if isinstance(reference, bool) or reference is None:
        raise _error(
            "Record reference must be a FormID or EditorID.",
            "invalid_reference",
            reference=reference,
        )
    fid = (
        int(reference) & 0xFFFFFFFF
        if isinstance(reference, int) and not isinstance(reference, bool)
        else parse_form_id(reference)
    )
    if fid is not None:
        matches = [r for r in records if r.form_id == fid]
        if not matches:
            matches = [r for r in records if (r.form_id & 0xFFFFFF) == (fid & 0xFFFFFF)]
    else:
        wanted = str(reference).strip().casefold()
        matches = [
            r
            for r in records
            if (_records._record_editor_id(r) or "").casefold() == wanted
        ]
    if not matches:
        raise _error(
            f"Record {reference!r} was not found in {plugin_name}.",
            "record_not_found",
            record=reference,
            plugin=plugin_name,
        )
    if len(matches) > 1:
        raise _error(
            f"Record lookup is ambiguous in {plugin_name}: {reference!r}.",
            "ambiguous_record",
            record=reference,
            plugin=plugin_name,
            matches=[
                {
                    "signature": r.signature.decode("ascii", "replace"),
                    "formId": hex32(r.form_id),
                }
                for r in matches
            ],
        )
    record = matches[0]
    signature = record.signature.decode("ascii", "replace")
    origin, object_id = _records._record_origin(
        record.form_id, plugin.masters, plugin_name
    )
    identity = {
        "plugin": plugin_name,
        "signature": signature,
        "formId": hex32(record.form_id),
        "rawFormId": int(record.form_id),
        "origin": origin,
        "objectId": hex24(object_id),
        "editorId": _records._record_editor_id(record),
    }
    return record, signature, identity


def _extra_spec_from_parsed(
    parsed_extra: Mapping[str, Any] | None,
    *,
    signature: str,
) -> dict[str, Any] | None:
    if not isinstance(parsed_extra, Mapping):
        return None
    owner_raw = int(parsed_extra.get("ownerRawFormId") or 0)
    union_raw = int(parsed_extra.get("globalOrRequiredRankRawInt") or 0)
    condition = float(parsed_extra.get("condition", 1.0))
    extra: dict[str, Any] = {"condition": condition}
    if owner_raw:
        extra["owner"] = {
            "origin": str(parsed_extra.get("ownerOrigin") or ""),
            "objectId": int(str(parsed_extra.get("ownerObjectId") or "0x0"), 16)
            & 0xFFFFFF,
        }
    if signature == "LVLI":
        if union_raw:
            # _parse_extra_payload does not decode the union origin separately;
            # _entry_from_parsed resolves it from the raw FormID and masters.
            extra["_unionRaw"] = union_raw
    elif signature == "LVLN":
        if union_raw:
            extra["requiredRank"] = union_raw
    return extra


def _entry_from_parsed(
    entry: Mapping[str, Any],
    *,
    signature: str,
    plugin_name: str,
    masters: list[str],
) -> dict[str, Any]:
    raw_extra = entry.get("extra")
    extra: dict[str, Any] | None = None
    if isinstance(raw_extra, Mapping):
        extra = _extra_spec_from_parsed(raw_extra, signature=signature)
        if extra is not None and "_unionRaw" in extra:
            union_raw = int(extra.pop("_unionRaw"))
            origin, object_id = _records._record_origin(
                union_raw, masters, plugin_name
            )
            extra["global"] = {"origin": origin, "objectId": object_id}
    return {
        "origin": str(entry["origin"]),
        "objectId": int(str(entry["objectId"]), 16) & 0xFFFFFF,
        "level": int(entry["level"]),
        "count": int(entry["count"]),
        "extra": extra,
    }


def _entry_key(entry: Mapping[str, Any]) -> tuple[Any, ...]:
    extra = entry.get("extra")
    extra_key: Any = None
    if isinstance(extra, Mapping):
        owner = extra.get("owner")
        global_ref = extra.get("global")
        owner_key = (
            plugin_key(str(owner.get("origin"))),
            int(owner.get("objectId", 0)) & 0xFFFFFF,
        ) if isinstance(owner, Mapping) else None
        global_key = (
            plugin_key(str(global_ref.get("origin"))),
            int(global_ref.get("objectId", 0)) & 0xFFFFFF,
        ) if isinstance(global_ref, Mapping) else None
        extra_key = (
            owner_key,
            global_key,
            extra.get("requiredRank"),
            round(float(extra.get("condition", 1.0)), 4),
        )
    return (
        plugin_key(str(entry["origin"])),
        int(entry["objectId"]) & 0xFFFFFF,
        int(entry["level"]),
        extra_key,
    )


def _entry_brief(entry: Mapping[str, Any]) -> dict[str, Any]:
    extra = entry.get("extra")
    out: dict[str, Any] = {
        "reference": f"{entry['origin']}:{hex24(int(entry['objectId']))}",
        "origin": entry["origin"],
        "objectId": hex24(int(entry["objectId"])),
        "level": int(entry["level"]),
        "count": int(entry["count"]),
    }
    if isinstance(extra, Mapping):
        if isinstance(extra.get("owner"), Mapping):
            out["owner"] = (
                f"{extra['owner']['origin']}:{hex24(int(extra['owner']['objectId']))}"
            )
        if isinstance(extra.get("global"), Mapping):
            out["global"] = (
                f"{extra['global']['origin']}:{hex24(int(extra['global']['objectId']))}"
            )
        if extra.get("requiredRank") is not None:
            out["requiredRank"] = int(extra["requiredRank"])
        out["condition"] = float(extra.get("condition", 1.0))
    return out


def _iter_entry_references(entry: Mapping[str, Any]) -> list[tuple[str, int, str]]:
    refs: list[tuple[str, int, str]] = [
        (str(entry["origin"]), int(entry["objectId"]) & 0xFFFFFF, "entry")
    ]
    extra = entry.get("extra")
    if isinstance(extra, Mapping):
        for key in ("owner", "global"):
            value = extra.get(key)
            if isinstance(value, Mapping):
                refs.append(
                    (
                        str(value.get("origin") or ""),
                        int(value.get("objectId") or 0) & 0xFFFFFF,
                        key,
                    )
                )
    return refs


def _ref_text(origin: str, object_id: int) -> str:
    return f"{origin}:{hex24(object_id)}"


def _entry_spec(entry: Mapping[str, Any]) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "reference": _ref_text(str(entry["origin"]), int(entry["objectId"])),
        "level": int(entry["level"]),
        "count": int(entry["count"]),
    }
    extra = entry.get("extra")
    if isinstance(extra, Mapping):
        owner = extra.get("owner")
        if isinstance(owner, Mapping):
            spec["owner"] = _ref_text(str(owner["origin"]), int(owner["objectId"]))
        global_ref = extra.get("global")
        if isinstance(global_ref, Mapping):
            spec["global"] = _ref_text(
                str(global_ref["origin"]), int(global_ref["objectId"])
            )
        if extra.get("requiredRank") is not None:
            spec["requiredRank"] = int(extra["requiredRank"])
        spec["condition"] = float(extra.get("condition", 1.0))
    return spec


def merge_leveled_lists(
    target: str | Path,
    record: Any,
    donors: Sequence[Any] | None = None,
    *,
    sources: Sequence[Any] | None = None,
    strategy: str = "combine",
    chance_mode: str = "target",
    chance_none: int | None = None,
    plan_id: str | None = None,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Merge leveled list entries from donors into one target leveled list.

    Target and every donor must have the same leveled list signature (LVLI,
    LVLN, or LVSP). Donor specs accept "Plugin.esp:0x800", "Plugin.esp:EditorId",
    or objects with plugin and record/formId/editorId; omit plugin to read a
    record from the target plugin. Target entries stay first and in order.
    Duplicate donor entries match on reference, level, and extra data:
    strategy combine (default) sums counts, keep-first skips duplicate donors,
    and append-all keeps every donor entry. LLCT count follows the merged entry
    list. Chance None follows chance_mode target (default), min, max, or
    first-donor, or an explicit chance_none value. Required masters are added
    and referenced entries are validated before staging. The default previews a
    pending plan; apply=True applies it once with rollback on failure.
    """
    _check_bool(apply, "apply")
    _check_bool(force, "force")
    merge_strategy = _normalize_merge_strategy(strategy)
    if chance_none is not None:
        if (
            isinstance(chance_none, bool)
            or not isinstance(chance_none, int)
            or not 0 <= chance_none <= 100
        ):
            raise _error(
                "chance_none must be an integer from 0 to 100.",
                "invalid_value",
                field="chance_none",
                value=chance_none,
            )
        chance_policy = "explicit"
    else:
        chance_policy = _normalize_chance_mode(chance_mode)
    if donors is not None and sources is not None:
        raise _error(
            "Pass donors or sources, not both.",
            "conflicting_donors",
        )
    raw_donors = donors if donors is not None else sources
    if not isinstance(raw_donors, Sequence) or isinstance(
        raw_donors, (str, bytes, Mapping)
    ):
        raise _error(
            "donors must be a non-empty list of donor leveled list specs.",
            "invalid_donors",
        )
    donor_list = list(raw_donors)
    if not donor_list:
        raise _error(
            "Provide at least one donor leveled list.",
            "invalid_donors",
        )

    target_path = _resolve_writable_target(
        target, allow_official_master=allow_official_master, workspace=workspace
    )
    target_name = target_path.name
    current_bytes = _read_plan_or_target_bytes(
        target_path, plan_id=plan_id, home=home, workspace=workspace
    )
    target_masters = _masters_of(current_bytes, target_name)

    # Read the target record state before any staging.
    plugin = _field_edit._open_plugin(current_bytes, target_name)
    try:
        found = _field_edit._find_record(plugin, record)
        target_raw_id = int(found.form_id)
        target_signature = bytes(found.signature).decode("ascii", "replace")
        target_identity = _field_edit._record_summary(found, target_name)
        target_subrecords = [
            (
                bytes(found.subrecord_at(index).signature),
                bytes(found.subrecord_at(index).raw_bytes),
            )
            for index in range(int(found.subrecord_count()))
        ]
    finally:
        try:
            plugin.close()
        except Exception:
            pass
    if target_signature not in _cl.LEVELED_SIGNATURES:
        raise _error(
            f"Record {record!r} is {target_signature} {hex32(target_raw_id)}, not a "
            "LVLI, LVLN, or LVSP leveled list.",
            "invalid_record_signature",
            record=record,
            signature=target_signature,
            formId=hex32(target_raw_id),
            allowedSignatures=list(_cl.LEVELED_SIGNATURES),
        )
    target_parsed = _cl._parse_leveled_subrecords(
        target_subrecords,
        target_masters,
        target_name,
        signature=target_signature,
    )
    target_entries = [
        _entry_from_parsed(
            entry,
            signature=target_signature,
            plugin_name=target_name,
            masters=target_masters,
        )
        for entry in target_parsed["entries"]
    ]
    before_chance = int(target_parsed["chanceNone"])

    # Load donors.
    donor_states: list[dict[str, Any]] = []
    donor_signatures: list[str] = []
    allowed_origins = {plugin_key(target_name)}
    allowed_origins.update(plugin_key(name) for name in target_masters)
    donor_known_objects: dict[str, set[int]] = {}

    for index, spec in enumerate(donor_list):
        plugin_ref, record_ref = _parse_donor_spec(spec, index)
        if plugin_ref is None:
            donor_plugin_name = target_name
            donor_data = current_bytes
            source_path: Path | None = None
            parsed_donor_plugin = _records.parse_plugin_bytes(
                donor_data, name=target_name
            )
        else:
            source_path = _records._resolve_source_plugin(
                plugin_ref, workspace=workspace
            )
            donor_plugin_name = source_path.name
            parsed_donor_plugin = _records.parse_plugin_bytes(
                source_path.read_bytes(), name=donor_plugin_name
            )
        donor_record, donor_signature, donor_identity = _find_leveled_record(
            parsed_donor_plugin, donor_plugin_name, record_ref
        )
        if donor_signature not in _cl.LEVELED_SIGNATURES:
            raise _error(
                f"Donor {index} record {record_ref!r} is {donor_signature}, not a "
                "leveled list.",
                "donor_not_leveled",
                donorIndex=index,
                plugin=donor_plugin_name,
                record=record_ref,
                signature=donor_signature,
            )
        if donor_signature != target_signature:
            raise _error(
                f"Donor {index} is {donor_signature} but target list is "
                f"{target_signature}.",
                "signature_mismatch",
                donorIndex=index,
                donorSignature=donor_signature,
                targetSignature=target_signature,
                plugin=donor_plugin_name,
                record=record_ref,
            )
        donor_subrecords = _records._record_subrecords(donor_record)
        donor_parsed = _cl._parse_leveled_subrecords(
            donor_subrecords,
            parsed_donor_plugin.masters,
            donor_plugin_name,
            signature=donor_signature,
        )
        donor_entries = [
            _entry_from_parsed(
                entry,
                signature=target_signature,
                plugin_name=donor_plugin_name,
                masters=parsed_donor_plugin.masters,
            )
            for entry in donor_parsed["entries"]
        ]
        donor_states.append(
            {
                "index": index,
                "pluginName": donor_plugin_name,
                "sourcePath": str(source_path) if source_path is not None else None,
                "identity": donor_identity,
                "signature": donor_signature,
                "masters": list(parsed_donor_plugin.masters),
                "entries": donor_entries,
                "chanceNone": int(donor_parsed["chanceNone"]),
                "flags": int(donor_parsed["flags"]),
                "declaredCount": donor_parsed["declaredCount"],
            }
        )
        donor_signatures.append(donor_plugin_name)
        allowed_origins.add(plugin_key(donor_plugin_name))
        allowed_origins.update(plugin_key(name) for name in parsed_donor_plugin.masters)
        local_objects = {
            (record_obj.form_id & 0xFFFFFF)
            for record_obj in _records._iter_records(parsed_donor_plugin.children)
        }
        donor_known_objects.setdefault(
            plugin_key(donor_plugin_name), set()
        ).update(local_objects)

    # Add target-local object ids for reference validation.
    parsed_target_plugin = _records.parse_plugin_bytes(
        current_bytes, name=target_name
    )
    donor_known_objects[plugin_key(target_name)] = {
        (record_obj.form_id & 0xFFFFFF)
        for record_obj in _records._iter_records(parsed_target_plugin.children)
    }

    merged: list[dict[str, Any]] = [copy.deepcopy(entry) for entry in target_entries]
    by_key: dict[tuple[Any, ...], int] = {}
    for idx, entry in enumerate(merged):
        by_key.setdefault(_entry_key(entry), idx)

    combined_entries: list[dict[str, Any]] = []
    combined_count = 0
    added_count = 0
    skipped_duplicates = 0
    for state in donor_states:
        added = 0
        combined = 0
        skipped = 0
        for entry in state["entries"]:
            key = _entry_key(entry)
            if merge_strategy == "append-all":
                merged.append(copy.deepcopy(entry))
                added += 1
                continue
            existing_index = by_key.get(key)
            if existing_index is None:
                by_key[key] = len(merged)
                merged.append(copy.deepcopy(entry))
                added += 1
                continue
            if merge_strategy == "keep-first":
                skipped += 1
                continue
            existing = merged[existing_index]
            before_count = int(existing["count"])
            donor_count = int(entry["count"])
            new_count = before_count + donor_count
            if new_count > MAX_ENTRY_COUNT:
                raise _error(
                    "Combined leveled list entry count exceeds 65535.",
                    "entry_count_overflow",
                    reference=_ref_text(str(entry["origin"]), int(entry["objectId"])),
                    level=int(entry["level"]),
                    beforeCount=before_count,
                    donorCount=donor_count,
                    afterCount=new_count,
                    donor=state["pluginName"],
                )
            existing["count"] = new_count
            combined += 1
            combined_entries.append(
                {
                    "reference": _ref_text(
                        str(entry["origin"]), int(entry["objectId"])
                    ),
                    "level": int(entry["level"]),
                    "beforeCount": before_count,
                    "donorCount": donor_count,
                    "afterCount": new_count,
                    "donor": state["pluginName"],
                }
            )
        state["added"] = added
        state["combined"] = combined
        state["skippedDuplicates"] = skipped
        added_count += added
        combined_count += combined
        skipped_duplicates += skipped

    if len(merged) > MAX_LEVELED_ENTRIES:
        raise _error(
            "A leveled list can hold at most 255 entries in its count byte.",
            "too_many_entries",
            entryCount=len(merged),
            targetEntries=len(target_entries),
            donorEntries=sum(len(state["entries"]) for state in donor_states),
        )

    # Validate referenced entries: origins must be known masters/target/donors
    # and local target/donor references must name a record present there.
    for entry in merged:
        for origin, object_id, role in _iter_entry_references(entry):
            origin_key = plugin_key(origin)
            if not origin or origin_key not in allowed_origins:
                raise _error(
                    f"Leveled list {role} reference uses an unknown plugin origin: "
                    f"{origin!r}.",
                    "unknown_reference_origin",
                    origin=origin,
                    objectId=hex24(object_id),
                    role=role,
                )
            if object_id == 0:
                raise _error(
                    f"Leveled list {role} reference has a zero object ID.",
                    "invalid_reference",
                    origin=origin,
                    objectId=hex24(object_id),
                    role=role,
                )
            if (
                origin_key in donor_known_objects
                and object_id not in donor_known_objects[origin_key]
            ):
                raise _error(
                    f"Leveled list {role} reference {origin}:{hex24(object_id)} "
                    "does not exist in that plugin.",
                    "reference_not_found",
                    origin=origin,
                    objectId=hex24(object_id),
                    role=role,
                )

    reference_map: dict[tuple[str, int], str] = {}
    for entry in merged:
        for origin, object_id, _role in _iter_entry_references(entry):
            reference_map[(plugin_key(origin), object_id)] = origin

    def merge_lookup(query: Any) -> dict[str, Any] | None:
        text = str(query).strip()
        explicit: str | None = None
        rest = text
        if ":" in text and not text.lower().startswith("formid:"):
            left, right = text.split(":", 1)
            if left.strip():
                explicit = left.strip()
            rest = right.strip()
        elif text.lower().startswith("formid:"):
            rest = text.split(":", 1)[1].strip()
        fid = parse_form_id(rest)
        if fid is None:
            return None
        object_id = int(fid) & 0xFFFFFF
        if explicit:
            key = (plugin_key(explicit), object_id)
            origin = reference_map.get(key)
            if origin is None:
                return None
            return {
                "origin": origin,
                "object_id": object_id,
                "signature": target_signature,
                "match": "formid",
            }
        key = (plugin_key(target_name), object_id)
        origin = reference_map.get(key)
        if origin is None:
            return None
        return {
            "origin": origin,
            "object_id": object_id,
            "signature": target_signature,
            "match": "formid",
        }

    donor_chances = [state["chanceNone"] for state in donor_states]
    if chance_none is not None:
        after_chance = int(chance_none)
    elif chance_policy == "target":
        after_chance = before_chance
    elif chance_policy == "min":
        after_chance = min([before_chance, *donor_chances])
    elif chance_policy == "max":
        after_chance = max([before_chance, *donor_chances])
    else:
        after_chance = donor_chances[0]

    specs = [_entry_spec(entry) for entry in merged]
    chance_arg: int | None = None
    if chance_none is not None or after_chance != before_chance:
        chance_arg = after_chance

    tx = _PlanTransaction(plan_id=plan_id, home=home, workspace=workspace)
    try:
        result = _cl.leveled_list_edit(
            target_path,
            record,
            entries=specs,
            chance_none=chance_arg,
            plan_id=tx.plan_id,
            apply=False,
            force=force,
            allow_official_master=allow_official_master,
            home=home,
            workspace=workspace,
            resolve_form_id=merge_lookup,
            lookup_record=merge_lookup,
        )
        tx.track(result)
    except Exception as exc:
        tx.rollback()
        raise _with_rollback_details(
            exc,
            {
                "stage": "operation",
                "rolledBack": True,
                "targetPath": str(target_path),
            },
        )

    assert tx.plan_id is not None
    final_result: dict[str, Any]
    status = "previewed"
    try:
        if apply:
            final_result = apply_plan(
                tx.plan_id,
                home=home,
                workspace=workspace,
                force=force,
            )
            status = "applied"
        else:
            final_result = dict(result)
    except Exception as exc:
        tx.rollback()
        raise _with_rollback_details(
            exc,
            {
                "stage": "apply",
                "rolledBack": True,
                "targetPath": str(target_path),
            },
        )

    donor_reports: list[dict[str, Any]] = []
    for state in donor_states:
        donor_reports.append(
            {
                "plugin": state["pluginName"],
                "sourcePath": state["sourcePath"],
                "record": state["identity"],
                "signature": state["signature"],
                "entryCount": len(state["entries"]),
                "chanceNone": state["chanceNone"],
                "flags": state["flags"],
                "added": int(state.get("added", 0)),
                "combined": int(state.get("combined", 0)),
                "skippedDuplicates": int(state.get("skippedDuplicates", 0)),
            }
        )
    counts = {
        "before": len(target_entries),
        "after": len(merged),
        "targetEntries": len(target_entries),
        "donorEntries": sum(len(state["entries"]) for state in donor_states),
        "added": added_count,
        "combined": combined_count,
        "skippedDuplicates": skipped_duplicates,
        "donors": len(donor_states),
        "mastersAdded": len(final_result.get("addedMasters") or result.get("addedMasters") or []),
    }
    merge_report: dict[str, Any] = {
        "action": "merge_leveled_lists",
        "status": status,
        "targetPlugin": target_name,
        "targetPath": str(target_path),
        "record": result.get("record") or target_identity,
        "signature": target_signature,
        "kind": _cl.LEVELED_SIGNATURES[target_signature],
        "strategy": merge_strategy,
        "chanceMode": chance_policy,
        "chanceNone": {
            "before": before_chance,
            "after": after_chance,
            "target": before_chance,
            "donors": donor_chances,
            "explicit": chance_none,
            "mode": chance_policy,
        },
        "counts": counts,
        "donors": donor_reports,
        "combinedEntries": combined_entries,
        "entriesBefore": [_entry_brief(entry) for entry in target_entries],
        "entriesAfter": [_entry_brief(entry) for entry in merged],
        "addedMasters": list(final_result.get("addedMasters") or result.get("addedMasters") or []),
    }
    out = dict(final_result)
    out.update(
        {
            "action": "merge_leveled_lists",
            "targetPath": str(target_path),
            "signature": target_signature,
            "kind": _cl.LEVELED_SIGNATURES[target_signature],
            "counts": counts,
            "leveledListMerge": merge_report,
        }
    )
    decorated = _decorate_plan_result(out, "leveledListMerge", merge_report, home=home)
    return decorated


# ---------------------------------------------------------------------------
# Batch edit
# ---------------------------------------------------------------------------


def _op_value(op: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in op and op.get(key) is not None:
            return op.get(key)
    return None


def _normalize_record_ref(value: Any, keys: Sequence[str]) -> Any:
    if isinstance(value, Mapping):
        for key in (*keys, "formId", "form_id", "record", "ref", "editorId", "editor_id"):
            if value.get(key) is not None:
                return value.get(key)
    return value


def _canonical_batch_op(op: Mapping[str, Any]) -> str:
    raw = op.get("op")
    if not isinstance(raw, str) or not raw.strip():
        raise _error(
            "Each batch operation requires an op name.",
            "invalid_operation",
            operation=dict(op),
        )
    key = raw.strip().lower().replace("-", "_").replace(" ", "_")
    if key in OVERRIDE_OPS:
        return "override"
    if key in DELETE_OPS:
        return "delete"
    if key in EDIT_OPS:
        return "edit"
    if key in CREATE_OPS:
        return "create"
    if key in MERGE_OPS:
        return "merge_leveled"
    raise _error(
        f"Unsupported batch operation {raw!r}. Use override, delete, edit, create, "
        "or merge_leveled.",
        "unsupported_operation",
        operation=raw,
        allowedOperations=["override", "delete", "edit", "create", "merge_leveled"],
    )


def _batch_identity(result: Mapping[str, Any]) -> dict[str, Any]:
    identity: dict[str, Any] = {}
    record = result.get("record")
    if isinstance(record, Mapping):
        for key in ("signature", "formId", "origin", "objectId", "editorId", "plugin"):
            if record.get(key) is not None:
                identity[key] = record.get(key)
    for key in ("signature", "formId", "origin", "objectId", "editorId"):
        if key not in identity and result.get(key) is not None:
            identity[key] = result.get(key)
    return identity


def _batch_summary(result: Mapping[str, Any]) -> str | None:
    for key in ("summaryText",):
        if isinstance(result.get(key), str) and result[key]:
            return result[key]
    for nested in ("leveledList", "leveledListMerge", "container", "recordEdit"):
        value = result.get(nested)
        if isinstance(value, Mapping) and isinstance(value.get("summaryText"), str):
            return value["summaryText"]
    preview = result.get("preview")
    if isinstance(preview, Mapping) and isinstance(preview.get("summary"), str):
        return preview["summary"]
    return None


def _batch_preview_counts(result: Mapping[str, Any]) -> dict[str, Any] | None:
    preview = result.get("preview")
    if not isinstance(preview, Mapping):
        return None
    helpers = preview.get("helpers")
    if not isinstance(helpers, Mapping):
        return None
    records = helpers.get("plugin_records")
    if not isinstance(records, Mapping):
        return None
    counts = records.get("counts")
    return dict(counts) if isinstance(counts, Mapping) else None


def _batch_failure(
    *,
    message: str,
    code: str,
    target_path: Path,
    statuses: list[dict[str, Any]],
    tx: _PlanTransaction,
    cause: BaseException | None = None,
    failed_index: int | None = None,
    failed_stage: str,
    total_operations: int,
    extra: dict[str, Any] | None = None,
) -> BatchEditError:
    tx.rollback()
    for step in statuses:
        if step.get("status") == "previewed":
            step["status"] = "rolled_back"
    while len(statuses) < total_operations:
        statuses.append(
            {
                "index": len(statuses),
                "op": None,
                "status": "skipped",
                "ok": False,
                "reason": "previous operation failed",
            }
        )
    details: dict[str, Any] = {
        "targetPath": str(target_path),
        "rolledBack": True,
        "targetUnchanged": True,
        "backupsUnchanged": True,
        "failedIndex": failed_index,
        "failedStage": failed_stage,
        "operations": statuses,
        "operationCount": total_operations,
        "affectedRecords": [],
        "counts": {
            "operations": total_operations,
            "succeeded": 0,
            "failed": 1,
            "affectedRecords": 0,
        },
    }
    if cause is not None:
        details["causeMessage"] = getattr(cause, "message", str(cause))
        details["causeCode"] = getattr(cause, "code", type(cause).__name__)
        cause_details = getattr(cause, "details", None)
        if isinstance(cause_details, dict):
            for key in ("validation", "errorType"):
                if key in cause_details:
                    details[key] = cause_details[key]
    if extra:
        details.update(extra)
    return BatchEditError(message, code=code, **details)


def batch_edit(
    target: str | Path,
    operations: Sequence[Mapping[str, Any]],
    *,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    plan_id: str | None = None,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    resolve_form_id: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Validate and apply a list of editing operations in one atomic plan.

    Each operation object has ``op`` set to override, delete, edit, create, or
    merge_leveled. Override ops take source, formId/record, optional signature,
    and optional replace. Delete ops take formId and optional signature. Edit
    ops take record and operations (schema or raw record_edit operations).
    Create ops forward record_create fields (signature, editor_id, form_id,
    template, template_plugin, subrecords, fields, operations, flags,
    form_version, symbol, masters). Merge ops take record, donors/sources,
    optional strategy, chance_mode, and chance_none. The default previews one
    pending plan with per-operation statuses, affected record counts, and
    validation findings. If any step fails or apply validation fails, the plan
    is rolled back and the target and backups stay unchanged.
    """
    _check_bool(apply, "apply")
    _check_bool(force, "force")
    if isinstance(operations, (str, bytes, Mapping)) or not isinstance(
        operations, Sequence
    ):
        raise _error(
            "operations must be a non-empty list of operation objects.",
            "invalid_operation",
        )
    op_list = list(operations)
    target_path = _resolve_writable_target(
        target, allow_official_master=allow_official_master, workspace=workspace
    )
    statuses: list[dict[str, Any]] = []
    canonical_ops: list[tuple[str, Mapping[str, Any]]] = []

    for index, op in enumerate(op_list):
        if not isinstance(op, Mapping):
            statuses.append(
                {
                    "index": index,
                    "op": None,
                    "status": "failed",
                    "ok": False,
                    "error": f"Batch operation {index} is not an object.",
                    "errorType": "invalid_operation",
                }
            )
            raise _batch_failure(
                message=f"Batch operation {index} is not an object.",
                code="batch_failed",
                target_path=target_path,
                statuses=statuses,
                tx=_PlanTransaction(plan_id=plan_id, home=home, workspace=workspace),
                failed_index=index,
                failed_stage="validation",
                total_operations=len(op_list),
            )
        try:
            canonical = _canonical_batch_op(op)
        except EditingError as exc:
            statuses.append(
                {
                    "index": index,
                    "op": op.get("op"),
                    "status": "failed",
                    "ok": False,
                    "error": exc.message,
                    "errorType": exc.code,
                }
            )
            raise _batch_failure(
                message=exc.message,
                code="batch_failed",
                target_path=target_path,
                statuses=statuses,
                tx=_PlanTransaction(plan_id=plan_id, home=home, workspace=workspace),
                cause=exc,
                failed_index=index,
                failed_stage="validation",
                total_operations=len(op_list),
            ) from exc
        canonical_ops.append((canonical, op))
    if not canonical_ops:
        raise _error(
            "operations must be a non-empty list of operation objects.",
            "invalid_operation",
        )

    tx = _PlanTransaction(plan_id=plan_id, home=home, workspace=workspace)
    staged_results: list[dict[str, Any]] = []
    affected: dict[tuple[Any, ...], dict[str, Any]] = {}
    added_masters: list[str] = []
    by_op_counts: dict[str, int] = {
        "override": 0,
        "delete": 0,
        "edit": 0,
        "create": 0,
        "merge_leveled": 0,
    }

    def stage_one(index: int, canonical: str, op: Mapping[str, Any]) -> dict[str, Any]:
        if canonical == "override":
            source = _op_value(op, ("source", "sourcePlugin", "source_plugin", "from"))
            if source is None:
                raise _error(
                    f"Batch override operation {index} requires source.",
                    "invalid_operation",
                    operation=dict(op),
                )
            reference = _op_value(op, ("record", "ref", "formId", "form_id", "formid"))
            if reference is None:
                raise _error(
                    f"Batch override operation {index} requires formId or record.",
                    "invalid_operation",
                    operation=dict(op),
                )
            if isinstance(reference, Mapping):
                reference = _normalize_record_ref(reference, ("formId", "form_id", "formid", "editorId", "editor_id", "record", "ref"))
            signature = op.get("signature")
            if signature is None and isinstance(op.get("record"), Mapping):
                signature = op["record"].get("signature")
            replace = op.get("replace", False)
            if not isinstance(replace, bool):
                raise _error(
                    "Batch override replace must be true or false.",
                    "invalid_operation",
                    operation=dict(op),
                )
            return _records.override_record(
                source,
                reference,
                target_path,
                signature=signature,
                replace=replace,
                apply=False,
                allow_official_master=allow_official_master,
                plan_id=tx.plan_id,
                home=home,
                workspace=workspace,
            )
        if canonical == "delete":
            reference = _op_value(op, ("record", "ref", "formId", "form_id", "formid"))
            if reference is None:
                raise _error(
                    f"Batch delete operation {index} requires formId.",
                    "invalid_operation",
                    operation=dict(op),
                )
            if isinstance(reference, Mapping):
                reference = _normalize_record_ref(reference, ("formId", "form_id", "formid", "record", "ref"))
            signature = op.get("signature")
            return _records.delete_record(
                target_path,
                reference,
                signature=signature,
                apply=False,
                allow_official_master=allow_official_master,
                plan_id=tx.plan_id,
                home=home,
                workspace=workspace,
            )
        if canonical == "edit":
            record_ref = _op_value(op, ("record", "ref", "formId", "form_id"))
            if record_ref is None:
                raise _error(
                    f"Batch edit operation {index} requires record.",
                    "invalid_operation",
                    operation=dict(op),
                )
            if isinstance(record_ref, Mapping):
                record_ref = _normalize_record_ref(record_ref, ("formId", "form_id", "editorId", "editor_id", "record", "ref"))
            field_ops = _op_value(op, ("operations", "fields", "edits"))
            if not isinstance(field_ops, list) or not field_ops:
                raise _error(
                    f"Batch edit operation {index} requires a non-empty operations list.",
                    "invalid_operation",
                    operation=dict(op),
                )
            return _field_edit.record_edit(
                target_path,
                record_ref,
                field_ops,
                apply=False,
                force=force,
                plan_id=tx.plan_id,
                home=home,
                workspace=workspace,
                resolve_form_id=resolve_form_id,
            )
        if canonical == "create":
            kwargs: dict[str, Any] = {}
            for key in ("signature", "editor_id", "form_id"):
                if op.get(key) is not None:
                    kwargs[key] = op[key]
            for key in ("template", "template_plugin"):
                if op.get(key) is not None:
                    kwargs[key] = op[key]
            for key in ("subrecords", "fields", "operations"):
                if op.get(key) is not None:
                    kwargs[key] = op[key]
            for key in ("flags", "form_version", "symbol", "masters"):
                if op.get(key) is not None:
                    kwargs[key] = op[key]
            return _new_records.create_record(
                target_path,
                **kwargs,
                plan_id=tx.plan_id,
                apply=False,
                force=force,
                allow_official_master=allow_official_master,
                home=home,
                workspace=workspace,
                resolve_form_id=resolve_form_id,
                lookup_record=resolve_form_id,
            )
        # merge_leveled
        record_ref = _op_value(op, ("record", "ref", "formId", "form_id"))
        if record_ref is None:
            raise _error(
                f"Batch merge operation {index} requires record.",
                "invalid_operation",
                operation=dict(op),
            )
        if isinstance(record_ref, Mapping):
            record_ref = _normalize_record_ref(record_ref, ("formId", "form_id", "editorId", "editor_id", "record", "ref"))
        donors_value = _op_value(op, ("donors", "sources", "donor", "source"))
        if donors_value is None:
            raise _error(
                f"Batch merge operation {index} requires donors or sources.",
                "invalid_operation",
                operation=dict(op),
            )
        if isinstance(donors_value, (str, bytes, Mapping)):
            donors_value = [donors_value]
        return merge_leveled_lists(
            target_path,
            record_ref,
            donors_value,
            strategy=op.get("strategy", "combine"),
            chance_mode=op.get("chance_mode", "target"),
            chance_none=op.get("chance_none"),
            plan_id=tx.plan_id,
            apply=False,
            force=force,
            allow_official_master=allow_official_master,
            home=home,
            workspace=workspace,
        )

    for index, (canonical, op) in enumerate(canonical_ops):
        try:
            result = stage_one(index, canonical, op)
            tx.track(result)
        except Exception as exc:
            statuses.append(
                {
                    "index": index,
                    "op": canonical,
                    "status": "failed",
                    "ok": False,
                    "error": getattr(exc, "message", str(exc)),
                    "errorType": getattr(exc, "code", type(exc).__name__),
                }
            )
            raise _batch_failure(
                message=(
                    f"Batch operation {index} ({canonical}) failed; target was not changed: "
                    f"{getattr(exc, 'message', str(exc))}"
                ),
                code="batch_failed",
                target_path=target_path,
                statuses=statuses,
                tx=tx,
                cause=exc,
                failed_index=index,
                failed_stage="operation",
                total_operations=len(canonical_ops),
            ) from exc
        staged_results.append(result)
        _add_masters(added_masters, result.get("addedMasters") or [])
        by_op_counts[canonical] = by_op_counts.get(canonical, 0) + 1
        identity = _batch_identity(result)
        identity_key = (
            identity.get("signature"),
            identity.get("formId") or identity.get("objectId"),
            identity.get("editorId"),
            identity.get("origin"),
        )
        affected.setdefault(identity_key, identity)
        step: dict[str, Any] = {
            "index": index,
            "op": canonical,
            "status": "previewed",
            "ok": True,
            "record": identity,
            "signature": identity.get("signature"),
            "formId": identity.get("formId"),
            "editorId": identity.get("editorId"),
            "summary": _batch_summary(result),
            "addedMasters": list(result.get("addedMasters") or []),
        }
        if canonical == "merge_leveled" and isinstance(result.get("counts"), Mapping):
            step["counts"] = dict(result["counts"])
        statuses.append(step)

    assert tx.plan_id is not None
    final_result: dict[str, Any]
    status = "previewed"
    try:
        if apply:
            final_result = apply_plan(
                tx.plan_id,
                home=home,
                workspace=workspace,
                force=force,
            )
            status = "applied"
        else:
            final_result = preview_plan(
                tx.plan_id,
                home=home,
                workspace=workspace,
            )
    except Exception as exc:
        raise _batch_failure(
            message=(
                "Batch apply failed validation or writing; target and backups were not "
                f"changed: {getattr(exc, 'message', str(exc))}"
            ),
            code="batch_failed",
            target_path=target_path,
            statuses=statuses,
            tx=tx,
            cause=exc,
            failed_index=None,
            failed_stage="apply",
            total_operations=len(canonical_ops),
        ) from exc

    for step in statuses:
        step["status"] = status
    preview_counts = _batch_preview_counts(final_result)
    records_by_op = {
        key: by_op_counts.get(key, 0) for key in by_op_counts
    }
    counts: dict[str, Any] = {
        "operations": len(canonical_ops),
        "succeeded": len(statuses),
        "failed": 0,
        "affectedRecords": len(affected),
        "byOperation": records_by_op,
        "mastersAdded": len(added_masters),
    }
    if preview_counts is not None:
        counts["recordsAdded"] = preview_counts.get("added")
        counts["recordsRemoved"] = preview_counts.get("removed")
        counts["recordsChanged"] = preview_counts.get("changed")
        counts["before"] = preview_counts.get("before")
        counts["after"] = preview_counts.get("after")
    report: dict[str, Any] = {
        "action": "batch_edit",
        "status": status,
        "targetPath": str(target_path),
        "operationCount": len(canonical_ops),
        "operations": statuses,
        "affectedRecords": list(affected.values()),
        "counts": counts,
        "addedMasters": added_masters,
        "rolledBack": False,
    }
    out = dict(final_result)
    out.update(
        {
            "action": "batch_edit",
            "targetPath": str(target_path),
            "batchOperations": statuses,
            "operationResults": statuses,
            "affectedRecords": list(affected.values()),
            "counts": counts,
            "addedMasters": added_masters,
            "rolledBack": False,
        }
    )
    return _decorate_plan_result(out, "batchEdit", report, home=home)


__all__ = [
    "BulkEditError",
    "BatchEditError",
    "bulk_override",
    "resolve_conflicts",
    "merge_leveled_lists",
    "batch_edit",
]
