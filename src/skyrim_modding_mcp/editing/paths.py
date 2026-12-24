"""Workspace, server-home, target path, and file-stamp helpers."""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path
from typing import Any

from .. import config
from .errors import EditingError, PathOutsideWorkspaceError

# Serialize writes inside one server process so stamp checks and replacement
# are not interleaved by another editing tool call.
EDIT_LOCK = threading.RLock()

PLANS_DIRNAME = "plans"
BACKUPS_DIRNAME = "backups"
WORKSPACE_DIRNAME = "workspace"
HISTORY_FILENAME = "history.json"
MAX_HISTORY_EVENTS = 500
CHUNK_SIZE = 1024 * 1024


def home_dir() -> Path:
    """Return the server home folder, honoring SKYRIM_MODDING_MCP_HOME."""
    return config.home_dir()


def _home(home: str | Path | None) -> Path:
    return Path(home).expanduser() if home is not None else home_dir()


def workspace_dir(workspace: str | Path | None = None) -> Path:
    """Return the editing workspace root. Relative targets resolve under it."""
    if workspace is not None:
        return Path(workspace).expanduser().resolve()
    return (_home(None) / WORKSPACE_DIRNAME).resolve()


def plans_dir(home: str | Path | None = None) -> Path:
    return _home(home) / PLANS_DIRNAME


def backups_dir(home: str | Path | None = None) -> Path:
    return _home(home) / BACKUPS_DIRNAME


def history_path(home: str | Path | None = None) -> Path:
    return _home(home) / HISTORY_FILENAME


def resolve_target_path(
    target: str | Path,
    *,
    workspace: str | Path | None = None,
) -> Path:
    """Resolve a target path.

    Relative paths resolve inside the workspace root and may not escape it.
    Absolute paths are treated as explicit targets and are allowed anywhere.
    """
    raw = str(target).strip()
    if not raw:
        raise EditingError("Target path is empty.")
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path.resolve()
    root = workspace_dir(workspace)
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root):
        raise PathOutsideWorkspaceError(
            f"Target path escapes the workspace root: {raw}",
            targetPath=raw,
            workspace=str(root),
        )
    return resolved


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def file_stamp(path: Path) -> dict[str, Any] | None:
    """Return the current file stamp, or None when the file does not exist."""
    target = Path(path)
    try:
        stat = target.stat()
    except FileNotFoundError:
        return None
    if not target.is_file():
        raise EditingError(f"Target path is not a file: {target}")
    return {
        "exists": True,
        "size": stat.st_size,
        "mtimeNs": stat.st_mtime_ns,
        "sha256": sha256_file(target),
    }


def stamps_equal(left: dict[str, Any] | None, right: dict[str, Any] | None) -> bool:
    return left == right
