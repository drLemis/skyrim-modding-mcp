"""Editing core MCP tools: apply, preview, discard, history, and undo plans."""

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
    def skyrim_edit_apply(
        ctx: Context[AppContext],
        plan_id: str,
        force: bool = False,
    ) -> dict[str, Any]:
        """Apply a pending edit plan atomically.

        Checks the target file stamp against the plan's expected stamp, writes a temporary file, reopens and validates it, stores a backup of any existing destination under the server home, then replaces the destination.
        Refuses a stale target, a discarded or already applied plan, or failed validation without changing the target.
        force=True skips the stale-file check; use it only when you intentionally want to overwrite outside changes.
        Returns the plan with status applied, target path, preview, validation, backup metadata, and targetStamp.
        """
        return call(
            ctx,
            lambda engine: _guard(
                lambda: editing.apply_plan(plan_id, force=force)
            ),
        )

    @mcp.tool(annotations=READ_ONLY)
    def skyrim_edit_preview(
        ctx: Context[AppContext],
        plan_id: str,
    ) -> dict[str, Any]:
        """Recompute and return a pending plan preview and validation findings without writing the target.

        Returns planId, status, targetPath, draftPath, preview summary with diff preview and size deltas, validation findings, expected source stamp and hash, and plan metadata.
        """
        return call(
            ctx,
            lambda engine: _guard(lambda: editing.preview_plan(plan_id)),
        )

    @mcp.tool(annotations=MUTATES)
    def skyrim_edit_discard(
        ctx: Context[AppContext],
        plan_id: str,
    ) -> dict[str, Any]:
        """Discard a pending edit plan without writing the target.

        Removes the staged draft file and marks the plan discarded. Applied plans cannot be discarded.
        """
        return call(
            ctx,
            lambda engine: _guard(lambda: editing.discard_plan(plan_id)),
        )

    @mcp.tool(annotations=READ_ONLY)
    def skyrim_edit_history(
        ctx: Context[AppContext],
        limit: int = 20,
    ) -> dict[str, Any]:
        """List recent edit plans, backups under the server home, and editing events.

        limit caps each list (default 20, maximum 200). Each backup includes backupId, targetPath, backupPath, kind, createdAt, sha256, and restoredAt when restored.
        Each plan includes planId, status, targetPath, preview, validation, timestamps, and backupId after apply.
        """
        return call(
            ctx,
            lambda engine: _guard(lambda: editing.edit_history(limit=limit)),
        )

    @mcp.tool(annotations=MUTATES)
    def skyrim_edit_undo(
        ctx: Context[AppContext],
        backup_id: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Restore a previous backup to its target path.

        Without backup_id, restores the most recent un-restored pre-apply backup. The current target is backed up first as an undo-safety backup.
        The target must still match the stamp recorded after the apply; otherwise the undo is refused. force=True skips that stale-file check.
        Returns restored backup metadata, the safety backup, targetPath, targetStamp, and validation findings.
        """
        return call(
            ctx,
            lambda engine: _guard(
                lambda: editing.undo_edit(backup_id=backup_id, force=force)
            ),
        )
