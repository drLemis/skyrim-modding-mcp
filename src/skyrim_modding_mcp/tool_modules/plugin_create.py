"""Plugin creation and separate installation MCP tools."""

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
    def skyrim_plugin_create(
        ctx: Context[AppContext],
        name: str,
        kind: str | None = None,
        masters: list[str] | None = None,
        description: str = "",
        light: bool | None = None,
        localized: bool = False,
        overwrite: bool = False,
        apply: bool = False,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Plan or create a new empty ESP, ESM, or ESL plugin in the editing workspace.

        name is the plugin file name, for example "MyMod.esp" or "MyMod". kind selects esp, esm, or esl when the name has no extension; an extension in name or output_path must match kind.
        masters defaults to ["Skyrim.esm"]; duplicate names are removed case-insensitively, and each name must be a plain plugin file name.
        description sets the TES4 SNAM text. localized sets the localized flag. light sets the light master flag; kind="esl" always sets it, and light=False with kind="esl" is refused.
        output_path optionally overrides the target file path or names an existing folder. Relative paths stay inside the editing workspace; absolute paths are explicit overrides. The default target is inside the editing workspace.
        Existing targets are refused unless overwrite=True; apply creates the plan and writes immediately.
        Returns the plan with planId, targetPath, kind, flags, masters, description, localized, preview, validation, group structure, status, and backupId when applied.
        """
        return call(
            ctx,
            lambda engine: _guard(
                lambda: editing.create_plugin(
                    name,
                    kind=kind,
                    masters=masters,
                    description=description,
                    light=light,
                    localized=localized,
                    output_path=output_path,
                    overwrite=overwrite,
                    apply=apply,
                )
            ),
        )

    @mcp.tool(annotations=MUTATES)
    def skyrim_plugin_install(
        ctx: Context[AppContext],
        plugin: str,
        overwrite: bool = True,
        force: bool = False,
        expected_target_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Install a validated workspace plugin and its sibling Strings tables into the configured Data folder.

        plugin is a workspace-relative plugin path, or an explicit absolute path. Non-plugin paths, official masters, and invalid plugins are refused.
        A stale destination can be detected with expected_target_sha256. Existing destination files are backed up and replaced by default; overwrite=False refuses an existing destination without changes.
        Copies plugin files atomically, copies sibling Strings/*.STRINGS, *.DLSTRINGS, and *.ILSTRINGS tables, validates and copies the sibling Scripts bundle (.pex into Data/Scripts and .psc into Data/Scripts/Source), then refreshes the server index.
        Existing script files are backed up too, and a plugin or script failure rolls back plugin, string, and script replacements. If the plugin install fails, no script files are copied.
        Returns sourcePath, targetPath, kind, flags, masters, description, localized, backupId, backup metadata, strings copied, scripts copied and backup IDs, validation, and indexRefresh status.
        """
        def run(engine: Any) -> dict[str, Any]:
            # Cached plugin handles keep destination files open on Windows,
            # which blocks replacing an existing installed plugin.
            close_handles = getattr(engine, "_close_handles", None)
            if callable(close_handles):
                lock = getattr(engine, "lock", None)
                if lock is not None:
                    with lock:
                        close_handles()
                else:
                    close_handles()
            return _guard(
                lambda: editing.install_plugin(
                    plugin,
                    data_dir=engine.cfg.data_dir,
                    overwrite=overwrite,
                    force=force,
                    expected_target_sha256=expected_target_sha256,
                    refresh_callback=lambda target: engine.refresh_index(
                        wait_seconds=10.0
                    ),
                )
            )

        return call(ctx, run)
