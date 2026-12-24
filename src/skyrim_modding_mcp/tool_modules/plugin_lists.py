"""Plugin list enable and disable MCP tools."""

from __future__ import annotations

from typing import Any, Callable

from mcp.server.mcpserver import Context

from .. import config as config_mod
from .. import editing
from ..editing import EditingError
from ..editing.plugins import PluginError
from ..server import AppContext


def _guard(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return fn()
    except EditingError as exc:
        return exc.to_dict()


def _context_args(engine: Any) -> dict[str, Any]:
    cfg = getattr(engine, "cfg", None)
    if isinstance(cfg, config_mod.Config):
        return {"cfg": cfg, "data_dir": cfg.data_dir}
    if cfg is not None:
        return {
            "cfg": config_mod.Config(
                data_dir=getattr(cfg, "data_dir", None),
                plugins_txt=getattr(cfg, "plugins_txt", None),
                loadorder_txt=getattr(cfg, "loadorder_txt", None),
            )
        }
    data_dir = getattr(engine, "data_dir", None)
    if data_dir is not None:
        return {"data_dir": data_dir}
    return {}


def _refresh_engine(engine: Any) -> dict[str, Any] | None:
    refresh_load_order = getattr(engine, "refresh_load_order", None)
    if callable(refresh_load_order):
        return refresh_load_order(wait_seconds=10.0)
    refresh = getattr(engine, "refresh_index", None)
    if callable(refresh):
        return refresh(wait_seconds=10.0)
    return None


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=MUTATES)
    def skyrim_plugin_enable(
        ctx: Context[AppContext],
        plugin: str | None = None,
        after: str | None = None,
        before: str | None = None,
        apply: bool = False,
        allow_managed: bool = False,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Preview or apply enabling an installed plugin in plugins.txt and loadorder.txt.

        plugin is a plugin file name present in the configured Data folder, case-insensitive, such as "MyMod.esp".
        The plugin is written as a starred enabled entry in plugins.txt and added to loadorder.txt when that file exists. Without loadorder.txt only plugins.txt is updated and the result reports loadorderMissing.
        after and before are optional anchor plugin names. Pass only one. The default appends the plugin at the end so it wins overrides. Required plugin masters must exist in Data and are kept before the plugin; the ordering report shows adjustments, added masters, and the final sequence.
        Preview is the default and writes nothing. It returns planId, status pending, affectedFiles, backupsExpected, per-file before/after text and unified diff, ordering, warnings, and validation.
        Pass apply=True for a one-shot preview and write, or pass plan_id from a preview to apply that exact pending plan later.
        Manager-generated list files, such as a Vortex header, return warnings and require allow_managed=True before any write. Apply checks stale stamps, backs up every changed list file under the server home, writes atomically with rollback, and refreshes the index and load order.
        Returns status applied (or unchanged when nothing changes), backups, backupIds, appliedStamps, and indexRefresh.
        """
        def run(engine: Any) -> dict[str, Any]:
            if plan_id is not None:
                return _guard(
                    lambda: editing.apply_plugin_list_plan(
                        plan_id,
                        allow_managed=allow_managed,
                        refresh_callback=lambda: _refresh_engine(engine),
                    )
                )
            if plugin is None:
                return PluginError(
                    "plugin is required unless plan_id is passed.",
                    code="invalid_plugin",
                ).to_dict()
            context = _context_args(engine)
            return _guard(
                lambda: editing.enable_plugin(
                    plugin,
                    after=after,
                    before=before,
                    apply=apply,
                    allow_managed=allow_managed,
                    refresh_callback=lambda: _refresh_engine(engine),
                    **context,
                )
            )

        return call(ctx, run)

    @mcp.tool(annotations=MUTATES)
    def skyrim_plugin_disable(
        ctx: Context[AppContext],
        plugin: str | None = None,
        apply: bool = False,
        allow_managed: bool = False,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Preview or apply disabling an installed plugin in plugins.txt and loadorder.txt.

        plugin is a plugin file name present in the configured Data folder, case-insensitive, such as "MyMod.esp".
        Disabling changes the plugins.txt entry to a plain disabled entry, removes the plugin from loadorder.txt, and never deletes plugin files from Data. An already disabled plugin returns status unchanged.
        Preview is the default and writes nothing. It returns planId, status pending, affectedFiles, backupsExpected, per-file before/after text and unified diff, warnings, and validation.
        Pass apply=True for a one-shot preview and write, or pass plan_id from a preview to apply that exact pending plan later.
        Manager-generated list files, such as a Vortex header, return warnings and require allow_managed=True before any write. Apply checks stale stamps, backs up every changed list file under the server home, writes atomically with rollback, and refreshes the index and load order.
        Returns status applied (or unchanged when nothing changes), backups, backupIds, appliedStamps, and indexRefresh.
        """
        def run(engine: Any) -> dict[str, Any]:
            if plan_id is not None:
                return _guard(
                    lambda: editing.apply_plugin_list_plan(
                        plan_id,
                        allow_managed=allow_managed,
                        refresh_callback=lambda: _refresh_engine(engine),
                    )
                )
            if plugin is None:
                return PluginError(
                    "plugin is required unless plan_id is passed.",
                    code="invalid_plugin",
                ).to_dict()
            context = _context_args(engine)
            return _guard(
                lambda: editing.disable_plugin(
                    plugin,
                    apply=apply,
                    allow_managed=allow_managed,
                    refresh_callback=lambda: _refresh_engine(engine),
                    **context,
                )
            )

        return call(ctx, run)
