"""Persistent plan, draft, backup, and history stores under the server home."""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import EditingError, PlanNotFoundError
from .paths import (
    EDIT_LOCK,
    MAX_HISTORY_EVENTS,
    backups_dir,
    history_path,
    plans_dir,
    sha256_bytes,
    sha256_file,
)

SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
PLAN_FILENAME = "plan.json"
DRAFT_FILENAME = "draft.bin"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    return f"{prefix}-{stamp}-{secrets.token_hex(4)}"


def _check_id(value: str, label: str) -> str:
    text = str(value or "")
    if not SAFE_ID.match(text):
        raise EditingError(f"Invalid {label}: {value!r}")
    return text


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: Any) -> None:
    text = json.dumps(data, indent=2, sort_keys=False)
    _atomic_write(path, text.encode("utf-8"))


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


def plan_dir(plan_id: str, *, home: str | Path | None = None) -> Path:
    return plans_dir(home) / _check_id(plan_id, "plan id")


def plan_file(plan_id: str, *, home: str | Path | None = None) -> Path:
    return plan_dir(plan_id, home=home) / PLAN_FILENAME


def plan_payload(plan: dict[str, Any], **extra: Any) -> dict[str, Any]:
    payload = {"ok": True}
    for key, value in plan.items():
        if key != "ok":
            payload[key] = value
    payload.update(extra)
    return payload


def save_plan(plan: dict[str, Any], *, home: str | Path | None = None) -> dict[str, Any]:
    plan_id = _check_id(plan.get("planId", ""), "plan id")
    folder = plan_dir(plan_id, home=home)
    stored = {key: value for key, value in plan.items() if key != "ok"}
    stored["planId"] = plan_id
    _write_json(folder / PLAN_FILENAME, stored)
    return stored


def load_plan_raw(
    plan_id: str, *, home: str | Path | None = None
) -> dict[str, Any]:
    path = plan_file(plan_id, home=home)
    if not path.is_file():
        raise PlanNotFoundError(
            f"Edit plan not found: {plan_id}",
            planId=plan_id,
        )
    try:
        data = _read_json(path)
    except (OSError, ValueError) as exc:
        raise EditingError(f"Could not read plan {plan_id}: {exc}", planId=plan_id) from exc
    if not isinstance(data, dict):
        raise EditingError(f"Plan metadata is invalid: {plan_id}", planId=plan_id)
    return data


def load_plan(plan_id: str, *, home: str | Path | None = None) -> dict[str, Any]:
    return plan_payload(load_plan_raw(plan_id, home=home))


def list_plans_raw(
    *,
    home: str | Path | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    root = plans_dir(home)
    if not root.is_dir():
        return []
    plans: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), key=lambda item: item.name):
        if not child.is_dir():
            continue
        meta = child / PLAN_FILENAME
        if not meta.is_file():
            continue
        try:
            data = _read_json(meta)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not data.get("planId"):
            continue
        if status is not None and data.get("status") != status:
            continue
        plans.append(data)
    plans.sort(
        key=lambda item: (str(item.get("updatedAt") or ""), str(item.get("planId") or "")),
        reverse=True,
    )
    return plans


def list_plans(
    *,
    home: str | Path | None = None,
    status: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    plans = list_plans_raw(home=home, status=status)
    if limit is not None and limit >= 0:
        plans = plans[:limit]
    return [plan_payload(item) for item in plans]


def write_draft(plan: dict[str, Any], data: bytes) -> Path:
    path = Path(plan["draftPath"])
    _atomic_write(path, data)
    return path


def read_draft(plan: dict[str, Any]) -> bytes:
    path = Path(plan["draftPath"])
    if not path.is_file():
        raise EditingError(
            "Pending plan has no staged draft file.",
            planId=plan.get("planId"),
            draftPath=str(path),
        )
    return path.read_bytes()


def delete_plan(plan_id: str, *, home: str | Path | None = None) -> bool:
    """Fully remove a plan directory. Returns True when it existed."""
    folder = plan_dir(plan_id, home=home)
    if not folder.is_dir():
        return False
    for child in sorted(folder.rglob("*"), reverse=True):
        if child.is_file():
            child.unlink()
        elif child.is_dir():
            child.rmdir()
    folder.rmdir()
    return True


# ---------------------------------------------------------------------------
# Backups
# ---------------------------------------------------------------------------


def backup_dir(backup_id: str, *, home: str | Path | None = None) -> Path:
    return backups_dir(home) / _check_id(backup_id, "backup id")


def _backup_public(meta: dict[str, Any], folder: Path) -> dict[str, Any]:
    result = dict(meta)
    result["backupPath"] = str(folder / str(meta.get("fileName") or "backup.bin"))
    return result


def save_backup_meta(
    meta: dict[str, Any], *, home: str | Path | None = None
) -> dict[str, Any]:
    backup_id = _check_id(meta.get("backupId", ""), "backup id")
    folder = backup_dir(backup_id, home=home)
    folder.mkdir(parents=True, exist_ok=True)
    stored = dict(meta)
    stored.pop("backupPath", None)
    _write_json(folder / "backup.json", stored)
    return _backup_public(stored, folder)


def load_backup(
    backup_id: str, *, home: str | Path | None = None
) -> dict[str, Any]:
    folder = backup_dir(backup_id, home=home)
    meta_path = folder / "backup.json"
    if not meta_path.is_file():
        raise EditingError(f"Backup not found: {backup_id}", backupId=backup_id)
    try:
        data = _read_json(meta_path)
    except (OSError, ValueError) as exc:
        raise EditingError(f"Could not read backup {backup_id}: {exc}", backupId=backup_id) from exc
    if not isinstance(data, dict):
        raise EditingError(f"Backup metadata is invalid: {backup_id}", backupId=backup_id)
    return _backup_public(data, folder)


def list_backups(
    *,
    home: str | Path | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    root = backups_dir(home)
    if not root.is_dir():
        return []
    backups: list[dict[str, Any]] = []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        meta_path = child / "backup.json"
        if not meta_path.is_file():
            continue
        try:
            data = _read_json(meta_path)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not data.get("backupId"):
            continue
        backups.append(_backup_public(data, child))
    backups.sort(
        key=lambda item: (str(item.get("createdAt") or ""), str(item.get("backupId") or "")),
        reverse=True,
    )
    if limit is not None and limit >= 0:
        backups = backups[:limit]
    return backups


def create_backup(
    target_path: Path,
    *,
    home: str | Path | None = None,
    plan_id: str | None = None,
    kind: str = "pre-apply",
) -> dict[str, Any] | None:
    """Store a copy of an existing target under the server home backups folder."""
    with EDIT_LOCK:
        target = Path(target_path)
        if not target.is_file():
            return None
        data = target.read_bytes()
        stat = target.stat()
        backup_id = new_id("backup")
        folder = backup_dir(backup_id, home=home)
        folder.mkdir(parents=True, exist_ok=True)
        file_name = target.name or "backup.bin"
        backup_path = folder / file_name
        _atomic_write(backup_path, data)
        meta = {
            "backupId": backup_id,
            "targetPath": str(target),
            "fileName": file_name,
            "createdAt": utc_now(),
            "kind": kind,
            "planId": plan_id,
            "size": len(data),
            "sha256": sha256_bytes(data),
            "stampAtBackup": {
                "exists": True,
                "size": len(data),
                "mtimeNs": stat.st_mtime_ns,
                "sha256": sha256_bytes(data),
            },
            "appliedStamp": None,
            "restoredAt": None,
        }
        saved = save_backup_meta(meta, home=home)
        record_history_event(
            "backup_created",
            home=home,
            backupId=backup_id,
            targetPath=str(target),
            kind=kind,
            planId=plan_id,
        )
        return saved


# ---------------------------------------------------------------------------
# History events
# ---------------------------------------------------------------------------


def record_history_event(
    event: str,
    *,
    home: str | Path | None = None,
    **fields: Any,
) -> dict[str, Any]:
    with EDIT_LOCK:
        path = history_path(home)
        events: list[dict[str, Any]] = []
        if path.is_file():
            try:
                data = _read_json(path)
                if isinstance(data, dict) and isinstance(data.get("events"), list):
                    events = [item for item in data["events"] if isinstance(item, dict)]
                elif isinstance(data, list):
                    events = [item for item in data if isinstance(item, dict)]
            except (OSError, ValueError):
                events = []
        entry = {"event": event, "timestamp": utc_now()}
        entry.update({key: value for key, value in fields.items() if value is not None})
        events.append(entry)
        if len(events) > MAX_HISTORY_EVENTS:
            events = events[-MAX_HISTORY_EVENTS:]
        _write_json(path, {"version": 1, "events": events})
        return entry


def list_history_events(
    *,
    home: str | Path | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    path = history_path(home)
    if not path.is_file():
        return []
    try:
        data = _read_json(path)
    except (OSError, ValueError):
        return []
    events: list[dict[str, Any]] = []
    if isinstance(data, dict) and isinstance(data.get("events"), list):
        events = [item for item in data["events"] if isinstance(item, dict)]
    elif isinstance(data, list):
        events = [item for item in data if isinstance(item, dict)]
    events = list(reversed(events))
    if limit is not None and limit >= 0:
        events = events[:limit]
    return events


__all__ = [
    "DRAFT_FILENAME",
    "PLAN_FILENAME",
    "backup_dir",
    "create_backup",
    "delete_plan",
    "list_backups",
    "list_history_events",
    "list_plans",
    "list_plans_raw",
    "load_backup",
    "load_plan",
    "load_plan_raw",
    "new_id",
    "plan_dir",
    "plan_file",
    "plan_payload",
    "read_draft",
    "record_history_event",
    "save_backup_meta",
    "save_plan",
    "sha256_file",
    "utc_now",
    "write_draft",
]
