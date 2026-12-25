"""High-level editing core: create plans, preview, apply, discard, undo, history."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterator

from .errors import (
    EditingError,
    PlanStateError,
    StaleFileError,
    ValidationFailedError,
)
from .paths import (
    EDIT_LOCK,
    file_stamp,
    home_dir,
    resolve_target_path,
    stamps_equal,
    workspace_dir,
)
from .preview import build_preview
from .store import (
    DRAFT_FILENAME,
    create_backup,
    delete_plan,
    list_backups,
    list_history_events,
    list_plans_raw,
    load_backup,
    load_plan,
    load_plan_raw,
    new_id,
    plan_dir,
    plan_payload,
    read_draft,
    record_history_event,
    save_backup_meta,
    save_plan,
    utc_now,
    write_draft,
)
from .validation import run_validators, validate_draft_bytes, validation_result

_UNSET = object()


def _write_temp_file(
    target: Path,
    data: bytes,
    *,
    directory: Path | None = None,
) -> Path:
    parent = Path(directory) if directory is not None else target.parent
    parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=parent,
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise
    return temp_path


def _unlink_quiet(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass


def _read_target_bytes(path: Path) -> bytes | None:
    if not path.exists():
        return None
    if not path.is_file():
        raise EditingError(f"Target path is not a file: {path}", targetPath=str(path))
    return path.read_bytes()


def _refresh_pending(plan: dict[str, Any]) -> dict[str, Any]:
    target = Path(plan["targetPath"])
    before = _read_target_bytes(target)
    draft = read_draft(plan)
    plan["preview"] = build_preview(target, before, draft, plan=plan)
    plan["validation"] = validate_draft_bytes(target, draft, plan=plan)
    return plan


def create_plan(
    target: str | Path,
    *,
    draft_bytes: bytes | bytearray | None = None,
    draft_path: str | Path | None = None,
    operations: list[dict[str, Any]] | None = None,
    masters: list[str] | None = None,
    form_id_allocations: list[Any] | None = None,
    symbolic_references: list[Any] | None = None,
    metadata: dict[str, Any] | None = None,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Create a pending plan with a staged draft, preview, and validation findings.

    No target file is written. The draft defaults to the current target bytes
    (or empty bytes for a new file) unless draft_bytes or draft_path is given.
    """
    with EDIT_LOCK:
        target_path = resolve_target_path(target, workspace=workspace)
        before = _read_target_bytes(target_path)
        stamp = file_stamp(target_path)
        if draft_bytes is not None:
            draft = bytes(draft_bytes)
        elif draft_path is not None:
            source = Path(draft_path).expanduser()
            if not source.is_absolute():
                source = resolve_target_path(source, workspace=workspace)
            draft = source.read_bytes()
        else:
            draft = before if before is not None else b""

        plan_id = new_id("plan")
        folder = plan_dir(plan_id, home=home)
        folder.mkdir(parents=True, exist_ok=True)
        draft_file = folder / DRAFT_FILENAME
        now = utc_now()
        plan: dict[str, Any] = {
            "planId": plan_id,
            "status": "pending",
            "targetPath": str(target_path),
            "expectedStamp": stamp,
            "expectedHash": stamp["sha256"] if stamp else None,
            "draftPath": str(draft_file),
            "preview": None,
            "validation": None,
            "operations": list(operations or []),
            "masters": list(masters or []),
            "formIdAllocations": list(form_id_allocations or []),
            "symbolicReferences": list(symbolic_references or []),
            "metadata": dict(metadata or {}),
            "createdAt": now,
            "updatedAt": now,
            "appliedAt": None,
            "discardedAt": None,
            "backupId": None,
        }
        write_draft(plan, draft)
        plan["preview"] = build_preview(target_path, before, draft, plan=plan)
        plan["validation"] = validate_draft_bytes(target_path, draft, plan=plan)
        saved = save_plan(plan, home=home)
        record_history_event(
            "plan_created",
            home=home,
            planId=plan_id,
            targetPath=str(target_path),
        )
        return plan_payload(saved)


def update_plan(
    plan_id: str,
    *,
    preview: dict[str, Any] | None = None,
    validation: dict[str, Any] | list[Any] | None = None,
    operations: Any = _UNSET,
    masters: Any = _UNSET,
    form_id_allocations: Any = _UNSET,
    symbolic_references: Any = _UNSET,
    metadata: Any = _UNSET,
    home: str | Path | None = None,
) -> dict[str, Any]:
    """Update mutable plan metadata fields and persist the plan."""
    with EDIT_LOCK:
        plan = load_plan_raw(plan_id, home=home)
        if preview is not None:
            plan["preview"] = preview
        if validation is not None:
            if isinstance(validation, dict) and "findings" in validation:
                plan["validation"] = validation
            else:
                plan["validation"] = validation_result(list(validation or []))
        if operations is not _UNSET:
            plan["operations"] = list(operations or [])
        if masters is not _UNSET:
            plan["masters"] = list(masters or [])
        if form_id_allocations is not _UNSET:
            plan["formIdAllocations"] = list(form_id_allocations or [])
        if symbolic_references is not _UNSET:
            plan["symbolicReferences"] = list(symbolic_references or [])
        if metadata is not _UNSET:
            plan["metadata"] = dict(metadata or {})
        plan["updatedAt"] = utc_now()
        return plan_payload(save_plan(plan, home=home))


def set_preview(
    plan_id: str,
    preview: dict[str, Any],
    *,
    home: str | Path | None = None,
) -> dict[str, Any]:
    return update_plan(plan_id, preview=preview, home=home)


def set_validation(
    plan_id: str,
    findings: dict[str, Any] | list[Any],
    *,
    home: str | Path | None = None,
) -> dict[str, Any]:
    return update_plan(plan_id, validation=findings, home=home)


def load_pending_plan(
    plan_id: str,
    *,
    target_path: str | Path | None = None,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Load a pending plan and optionally verify that it targets one file."""
    plan = load_plan_raw(plan_id, home=home)
    status = plan.get("status")
    if status != "pending":
        raise PlanStateError(
            f"Plan {plan_id} is {status}, not pending.",
            planId=plan_id,
            status=status,
        )
    if target_path is not None:
        expected = resolve_target_path(target_path, workspace=workspace)
        actual = Path(plan.get("targetPath") or "").resolve()
        if actual != expected:
            raise PlanStateError(
                f"Plan {plan_id} targets a different plugin: {actual}",
                planId=plan_id,
                targetPath=str(expected),
                planTargetPath=str(actual),
            )
    return plan


def append_plan_step(
    plan_id: str,
    *,
    target_path: str | Path,
    draft_bytes: bytes | bytearray,
    operations: list[dict[str, Any]],
    masters: list[str],
    form_id_allocations: list[Any] | None = None,
    symbolic_references: list[Any] | None = None,
    metadata: dict[str, Any] | None = None,
    extra_findings: list[dict[str, Any]] | None = None,
    preview_update: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    apply: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Add one composed step to a pending plan and refresh preview/validation.

    The draft is replaced with draft_bytes and all plan metadata is saved. The
    preview_update callback receives the preview and combined validation so it
    can attach tool-specific summaries before the plan is stored.
    """
    with EDIT_LOCK:
        plan = load_pending_plan(
            plan_id, target_path=target_path, home=home, workspace=workspace
        )
        target = resolve_target_path(target_path, workspace=workspace)
        before = _read_target_bytes(target)
        draft = bytes(draft_bytes)
        plan["operations"] = list(operations or [])
        plan["masters"] = list(masters or [])
        plan["formIdAllocations"] = list(form_id_allocations or [])
        plan["symbolicReferences"] = list(symbolic_references or [])
        plan["metadata"] = dict(metadata or {})
        write_draft(plan, draft)
        plan["preview"] = build_preview(target, before, draft, plan=plan)
        base_validation = validate_draft_bytes(target, draft, plan=plan)
        if extra_findings:
            base_items = list(base_validation.get("findings") or [])
            combined_validation = validation_result(base_items + list(extra_findings))
        else:
            combined_validation = base_validation
        plan["validation"] = combined_validation
        plan["preview"]["validation"] = combined_validation
        if preview_update is not None:
            preview_update(plan["preview"], combined_validation)
        plan["updatedAt"] = utc_now()
        saved = save_plan(plan, home=home)
        record_history_event(
            "plan_staged",
            home=home,
            planId=plan_id,
            targetPath=plan.get("targetPath"),
        )
        if apply:
            applied = apply_plan(
                plan_id,
                home=home,
                workspace=workspace,
                force=force,
            )
            try:
                update_plan(plan_id, validation=combined_validation, home=home)
            except Exception:
                pass
            applied["validation"] = combined_validation
            return applied
        return plan_payload(saved)


def stage_draft(
    plan_id: str,
    draft: bytes | bytearray,
    *,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    refresh: bool = True,
) -> dict[str, Any]:
    """Replace the staged draft bytes of a pending plan and refresh its preview."""
    with EDIT_LOCK:
        plan = load_plan_raw(plan_id, home=home)
        if plan.get("status") != "pending":
            raise PlanStateError(
                f"Plan {plan_id} is {plan.get('status')}, not pending.",
                planId=plan_id,
                status=plan.get("status"),
            )
        write_draft(plan, bytes(draft))
        if refresh:
            _refresh_pending(plan)
        plan["updatedAt"] = utc_now()
        saved = save_plan(plan, home=home)
        record_history_event(
            "plan_staged",
            home=home,
            planId=plan_id,
            targetPath=plan.get("targetPath"),
        )
        return plan_payload(saved)


def preview_plan(
    plan_id: str,
    *,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Recompute and return a plan preview without writing the target."""
    with EDIT_LOCK:
        plan = load_plan_raw(plan_id, home=home)
        if plan.get("status") == "pending":
            _refresh_pending(plan)
            plan["updatedAt"] = utc_now()
            plan = save_plan(plan, home=home)
        return plan_payload(plan, written=False)


def apply_plan(
    plan_id: str,
    *,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Apply a pending plan atomically after stale check, validation, and backup."""
    with EDIT_LOCK:
        plan = load_plan_raw(plan_id, home=home)
        status = plan.get("status")
        if status != "pending":
            raise PlanStateError(
                f"Plan {plan_id} is {status}, not pending.",
                planId=plan_id,
                status=status,
            )
        target = resolve_target_path(plan["targetPath"], workspace=workspace)
        expected = plan.get("expectedStamp")
        current = file_stamp(target)
        if not force and not stamps_equal(expected, current):
            raise StaleFileError(
                f"Target changed since plan {plan_id} was created: {target}",
                planId=plan_id,
                targetPath=str(target),
                expectedStamp=expected,
                currentStamp=current,
            )
        try:
            from . import strings as _strings
        except Exception:
            _strings = None  # type: ignore[assignment]
        bundle_plan = bool(_strings is not None and _strings.has_bundle_plan(plan))
        if bundle_plan and not force:
            _strings.check_plan_bundle_stamps(plan, force=force)
        draft = read_draft(plan)
        try:
            from .new_records import resolve_plan_for_apply
        except Exception:
            resolve_plan_for_apply = None  # type: ignore[assignment]
        if resolve_plan_for_apply is not None:
            draft = resolve_plan_for_apply(
                plan,
                draft,
                target_path=target,
                home=home,
                workspace=workspace,
            )
        temp_directory = (
            Path(plan["draftPath"]).parent if bundle_plan else None
        )
        temp_path: Path | None = _write_temp_file(
            target, draft, directory=temp_directory
        )
        try:
            validation = run_validators(temp_path, target_path=target, plan=plan)
            if bundle_plan and validation["ok"]:
                bundle_validation = _strings.validate_plan_bundle(plan, draft)
                if not bundle_validation["ok"]:
                    combined_findings = list(validation.get("findings") or [])
                    combined_findings.extend(bundle_validation.get("findings") or [])
                    from .validation import validation_result as _validation_result

                    validation = _validation_result(combined_findings)
            plan["validation"] = validation
            if not validation["ok"]:
                plan["updatedAt"] = utc_now()
                plan["lastError"] = "validation_failed"
                save_plan(plan, home=home)
                record_history_event(
                    "plan_validation_failed",
                    home=home,
                    planId=plan_id,
                    targetPath=str(target),
                )
                raise ValidationFailedError(
                    f"Validation failed for plan {plan_id}; target was not changed.",
                    planId=plan_id,
                    targetPath=str(target),
                    validation=validation,
                )
            current = file_stamp(target)
            if not force and not stamps_equal(expected, current):
                raise StaleFileError(
                    f"Target changed while plan {plan_id} was being applied: {target}",
                    planId=plan_id,
                    targetPath=str(target),
                    expectedStamp=expected,
                    currentStamp=current,
                )
            if bundle_plan and not force:
                _strings.check_plan_bundle_stamps(plan, force=force)
            backup = None
            publication = None
            if bundle_plan:
                publication = _strings.publish_plan_bundle(
                    plan,
                    draft,
                    home=home,
                    workspace=workspace,
                )
                backup = publication.get("backup")
                new_stamp = publication["targetStamp"]
                _unlink_quiet(temp_path)
                temp_path = None
            else:
                if current is not None:
                    backup = create_backup(
                        target,
                        home=home,
                        plan_id=plan_id,
                        kind="pre-apply",
                    )
                os.replace(temp_path, target)
                temp_path = None
                new_stamp = file_stamp(target)
            if backup is not None:
                backup = save_backup_meta(
                    {**backup, "appliedStamp": new_stamp},
                    home=home,
                )
                if publication is not None:
                    publication["backup"] = backup
            if publication is not None:
                metadata = plan.setdefault("metadata", {})
                string_edit = metadata.get("stringEdit")
                if isinstance(string_edit, dict):
                    bundle_info = string_edit.get("bundle")
                    if isinstance(bundle_info, dict):
                        bundle_info["published"] = publication.get("bundle")
                    string_edit["appliedBackups"] = publication.get("backups") or []
            now = utc_now()
            plan["status"] = "applied"
            plan["appliedAt"] = now
            plan["updatedAt"] = now
            plan["appliedStamp"] = new_stamp
            plan["backupId"] = backup["backupId"] if backup else None
            plan.pop("lastError", None)
            saved = save_plan(plan, home=home)
            history_fields: dict[str, Any] = {
                "planId": plan_id,
                "targetPath": str(target),
                "backupId": backup["backupId"] if backup else None,
                "sha256": new_stamp["sha256"] if new_stamp else None,
            }
            if publication is not None:
                history_fields["bundleDir"] = publication["bundle"].get("outputDir")
                history_fields["stringBackups"] = len(
                    publication.get("stringBackups") or []
                )
            record_history_event("plan_applied", home=home, **history_fields)
            extra: dict[str, Any] = {}
            if publication is not None:
                extra["bundle"] = publication["bundle"]
            return plan_payload(
                saved, backup=backup, targetStamp=new_stamp, **extra
            )
        finally:
            _unlink_quiet(temp_path)


def discard_plan(
    plan_id: str,
    *,
    home: str | Path | None = None,
) -> dict[str, Any]:
    """Mark a pending plan discarded and remove its draft without writing."""
    with EDIT_LOCK:
        plan = load_plan_raw(plan_id, home=home)
        status = plan.get("status")
        if status == "applied":
            raise PlanStateError(
                f"Plan {plan_id} is already applied and cannot be discarded.",
                planId=plan_id,
                status=status,
            )
        if status == "discarded":
            return plan_payload(plan)
        if status != "pending":
            raise PlanStateError(
                f"Plan {plan_id} is {status} and cannot be discarded.",
                planId=plan_id,
                status=status,
            )
        draft_path = plan.get("draftPath")
        if draft_path:
            _unlink_quiet(Path(draft_path))
        now = utc_now()
        plan["status"] = "discarded"
        plan["discardedAt"] = now
        plan["updatedAt"] = now
        saved = save_plan(plan, home=home)
        record_history_event(
            "plan_discarded",
            home=home,
            planId=plan_id,
            targetPath=plan.get("targetPath"),
        )
        return plan_payload(saved)


def submit_edit(
    target: str | Path,
    *,
    draft_bytes: bytes | bytearray | None = None,
    draft_path: str | Path | None = None,
    operations: list[dict[str, Any]] | None = None,
    masters: list[str] | None = None,
    form_id_allocations: list[Any] | None = None,
    symbolic_references: list[Any] | None = None,
    metadata: dict[str, Any] | None = None,
    apply: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Create a pending plan, or create and apply it when apply=True.

    Edit tools should call this helper so the default is a pending plan and an
    explicit apply=True flag gives a one-shot plan and write.
    """
    plan = create_plan(
        target,
        draft_bytes=draft_bytes,
        draft_path=draft_path,
        operations=operations,
        masters=masters,
        form_id_allocations=form_id_allocations,
        symbolic_references=symbolic_references,
        metadata=metadata,
        home=home,
        workspace=workspace,
    )
    if apply:
        return apply_plan(
            plan["planId"],
            home=home,
            workspace=workspace,
            force=force,
        )
    return plan


def edit_history(
    *,
    home: str | Path | None = None,
    limit: int = 20,
    include_plans: bool = True,
    include_backups: bool = True,
    include_events: bool = True,
) -> dict[str, Any]:
    """List recent plans, backups, and recorded editing events."""
    cap = max(0, min(int(limit), 200))
    plans = list_plans_raw(home=home)[:cap] if include_plans else []
    backups = list_backups(home=home)[:cap] if include_backups else []
    events = list_history_events(home=home, limit=cap) if include_events else []
    return {
        "ok": True,
        "plans": plans,
        "backups": backups,
        "events": events,
        "counts": {
            "plans": len(plans),
            "backups": len(backups),
            "events": len(events),
        },
        "limit": cap,
        "home": str(home_dir()),
        "workspace": str(workspace_dir()),
    }


def undo_edit(
    backup_id: str | None = None,
    *,
    home: str | Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Restore a backup (latest un-restored pre-apply backup by default)."""
    with EDIT_LOCK:
        backups = list_backups(home=home)
        if backup_id is not None:
            backup = next(
                (item for item in backups if item.get("backupId") == backup_id),
                None,
            )
            if backup is None:
                raise EditingError(
                    f"Backup not found: {backup_id}",
                    backupId=backup_id,
                )
        else:
            backup = next(
                (
                    item
                    for item in backups
                    if item.get("kind") == "pre-apply" and not item.get("restoredAt")
                ),
                None,
            )
            if backup is None:
                raise EditingError("No backup available to restore.")

        backup_path = Path(backup["backupPath"])
        if not backup_path.is_file():
            raise EditingError(
                f"Backup file is missing: {backup_path}",
                backupId=backup["backupId"],
            )
        data = backup_path.read_bytes()
        target = Path(backup["targetPath"])
        current = file_stamp(target)
        expected_after = backup.get("appliedStamp")
        if not force and expected_after is not None and not stamps_equal(
            current, expected_after
        ):
            raise StaleFileError(
                f"Target changed since backup {backup['backupId']} was recorded: {target}",
                backupId=backup["backupId"],
                targetPath=str(target),
                expectedStamp=expected_after,
                currentStamp=current,
            )
        temp_path: Path | None = _write_temp_file(target, data)
        try:
            validation = run_validators(temp_path, target_path=target, plan=None)
            if not validation["ok"]:
                raise ValidationFailedError(
                    "Validation failed while restoring backup; target was not changed.",
                    backupId=backup["backupId"],
                    targetPath=str(target),
                    validation=validation,
                )
            current = file_stamp(target)
            if not force and expected_after is not None and not stamps_equal(
                current, expected_after
            ):
                raise StaleFileError(
                    f"Target changed while backup {backup['backupId']} was being restored: {target}",
                    backupId=backup["backupId"],
                    targetPath=str(target),
                    expectedStamp=expected_after,
                    currentStamp=current,
                )
            safety = None
            if current is not None:
                safety = create_backup(
                    target,
                    home=home,
                    plan_id=backup.get("planId"),
                    kind="undo-safety",
                )
            os.replace(temp_path, target)
            temp_path = None
            new_stamp = file_stamp(target)
            now = utc_now()
            restored = save_backup_meta(
                {**backup, "restoredAt": now},
                home=home,
            )
            record_history_event(
                "edit_undo",
                home=home,
                backupId=backup["backupId"],
                targetPath=str(target),
                safetyBackupId=safety["backupId"] if safety else None,
            )
            return {
                "ok": True,
                "restored": restored,
                "backup": safety,
                "targetPath": str(target),
                "targetStamp": new_stamp,
                "validation": validation,
            }
        finally:
            _unlink_quiet(temp_path)


# Convenience aliases for callers that prefer short verbs.
undo_plan = undo_edit
history = edit_history


def plan_target_bytes(plan_id: str, *, home: str | Path | None = None) -> bytes:
    """Return the staged draft bytes for a plan."""
    plan = load_plan_raw(plan_id, home=home)
    return read_draft(plan)


__all__ = [
    "append_plan_step",
    "apply_plan",
    "create_plan",
    "discard_plan",
    "edit_history",
    "history",
    "load_pending_plan",
    "plan_target_bytes",
    "preview_plan",
    "set_preview",
    "set_validation",
    "stage_draft",
    "submit_edit",
    "undo_edit",
    "undo_plan",
    "update_plan",
]
