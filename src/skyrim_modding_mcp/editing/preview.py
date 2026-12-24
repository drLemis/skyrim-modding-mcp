"""Preview summaries, diff excerpts, and registered preview helpers."""

from __future__ import annotations

import difflib
from pathlib import Path
from typing import Any, Callable

from .paths import sha256_bytes

DIFF_CHAR_LIMIT = 4000
DIFF_LINE_LIMIT = 120

PreviewHelper = Callable[[bytes | None, bytes, dict[str, Any]], Any]

_PREVIEW_HELPERS: dict[str, dict[str, Any]] = {}


def register_preview_helper(
    name: str,
    fn: PreviewHelper,
    *,
    extensions: list[str] | tuple[str, ...] | set[str] | None = None,
    replace: bool = False,
) -> None:
    """Register a preview helper.

    ``fn(before_bytes, after_bytes, context)`` returns a JSON-friendly value
    stored under ``preview["helpers"][name]``. When ``extensions`` is set the
    helper only runs for matching target suffixes.
    """
    if not name or not callable(fn):
        raise ValueError("Preview helper needs a name and a callable.")
    if name in _PREVIEW_HELPERS and not replace:
        raise ValueError(f"Preview helper already registered: {name}")
    suffix_set = (
        {ext.lower() if ext.startswith(".") else f".{ext.lower()}" for ext in extensions}
        if extensions
        else None
    )
    _PREVIEW_HELPERS[name] = {"fn": fn, "extensions": suffix_set}


def unregister_preview_helper(name: str) -> None:
    _PREVIEW_HELPERS.pop(name, None)


def clear_preview_helpers() -> None:
    _PREVIEW_HELPERS.clear()


def _is_text(data: bytes) -> bool:
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _diff_excerpt(before: bytes | None, after: bytes) -> str | None:
    old = before or b""
    if not (_is_text(old) and _is_text(after)):
        return None
    old_lines = old.decode("utf-8").splitlines()
    new_lines = after.decode("utf-8").splitlines()
    lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile="target",
            tofile="draft",
            lineterm="",
            n=2,
        )
    )
    if not lines:
        return None
    excerpt = "\n".join(lines[:DIFF_LINE_LIMIT])
    if len(excerpt) > DIFF_CHAR_LIMIT:
        excerpt = excerpt[:DIFF_CHAR_LIMIT] + "\n... (truncated)"
    return excerpt


def build_preview(
    target_path: Path,
    before: bytes | None,
    after: bytes,
    *,
    plan: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a preview summary for replacing target content with draft bytes."""
    before_bytes = before or b""
    if before is None:
        operation = "create"
    elif before == after:
        operation = "unchanged"
    else:
        operation = "modify"
    changed = operation != "unchanged"
    size_before = len(before_bytes)
    size_after = len(after)
    if operation == "create":
        summary = f"Create {target_path.name} ({size_after} bytes)."
    elif operation == "unchanged":
        summary = f"No changes to {target_path.name}."
    else:
        summary = (
            f"Modify {target_path.name}: {size_before} -> {size_after} bytes, "
            f"{size_after - size_before:+d} bytes."
        )

    helper_context: dict[str, Any] = {
        "targetPath": str(target_path),
        "planId": plan.get("planId") if plan else None,
    }
    if context:
        helper_context.update(context)

    helper_results: dict[str, Any] = {}
    suffix = target_path.suffix.lower()
    for name, entry in list(_PREVIEW_HELPERS.items()):
        extensions = entry.get("extensions")
        if extensions and suffix not in extensions:
            continue
        try:
            helper_results[name] = entry["fn"](before, after, helper_context)
        except Exception as exc:  # preview helpers must not break planning
            helper_results[name] = {
                "error": f"{type(exc).__name__}: {exc}",
            }

    preview: dict[str, Any] = {
        "summary": summary,
        "operation": operation,
        "changed": changed,
        "targetPath": str(target_path),
        "sizeBefore": size_before,
        "sizeAfter": size_after,
        "deltaBytes": size_after - size_before,
        "sha256Before": sha256_bytes(before_bytes) if before is not None else None,
        "sha256After": sha256_bytes(after),
        "diffPreview": _diff_excerpt(before, after) if changed else None,
    }
    if helper_results:
        preview["helpers"] = helper_results
    return preview
