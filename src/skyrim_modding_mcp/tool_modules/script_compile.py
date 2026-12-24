"""Papyrus script authoring, compilation, and bundle inspection MCP tools."""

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
    def skyrim_script_create(
        ctx: Context[AppContext],
        name: str | None = None,
        extends: str | None = None,
        source: str | None = None,
        plugin: str | None = None,
        bundle_dir: str | None = None,
        overwrite: bool = False,
        apply: bool = False,
        script: str | None = None,
        script_name: str | None = None,
        output_dir: str | None = None,
    ) -> dict[str, Any]:
        """Preview or create a validated Papyrus .psc source file in the workspace script bundle.

        name is a script name such as "MyQuestScript"; a .psc suffix and a safe relative subfolder are accepted. extends is a Papyrus parent class name and defaults to "Quest" when source is generated. source optionally supplies the entire .psc text; its ScriptName and extends declarations must match name and extends.
        The default workspace bundle is workspace/Scripts with source files in Scripts/Source/<ScriptName>.psc. plugin or bundle_dir places the bundle next to a specific workspace plugin. Relative paths stay inside the editing workspace.
        The default is a pending plan with no workspace write. Existing source files are refused unless overwrite=True; apply=True applies the plan and writes the .psc file with a backup of any replaced source.
        Returns the plan, scriptName, extends, bundleDir, sourcePath, relativeSourcePath, pexPath, sourceValidation, preview, validation, status, and backupId when applied.
        """
        return call(
            ctx,
            lambda engine: _guard(
                lambda: editing.script_create(
                    script=script,
                    name=name,
                    script_name=script_name,
                    extends=extends,
                    source=source,
                    plugin=plugin,
                    bundle_dir=bundle_dir,
                    output_dir=output_dir,
                    overwrite=overwrite,
                    apply=apply,
                )
            ),
        )

    @mcp.tool(annotations=MUTATES)
    def skyrim_script_compile(
        ctx: Context[AppContext],
        script: str | None = None,
        name: str | None = None,
        script_name: str | None = None,
        plugin: str | None = None,
        bundle_dir: str | None = None,
        output_dir: str | None = None,
        compiler_path: str | None = None,
        compiler: str | None = None,
        flags_file: str | None = None,
        flags: str | None = None,
        import_paths: list[str] | None = None,
        timeout: float = 120.0,
        apply: bool = False,
    ) -> dict[str, Any]:
        """Preview or compile one workspace Papyrus .psc script to .pex with the local Papyrus compiler.

        script is a script name such as "MyQuestScript" or a path to a .psc file in the workspace bundle. The default bundle is workspace/Scripts; plugin or bundle_dir selects the bundle next to a specific plugin.
        compiler_path overrides auto-detection from the configured Skyrim game_dir/data_dir (Papyrus Compiler/PapyrusCompiler.exe). flags_file or flags overrides Data/source/scripts/TESV_Papyrus_Flags.flg. import_paths overrides the default import folders and is searched in the given order.
        The default import order is the workspace Scripts/Source folder first, then Data/Scripts/Source, then Data/source/scripts, so workspace scripts and SKSE-enhanced loose sources override vanilla sources.
        The compiler runs with subprocess and no shell using -f=, one semicolon-separated -i= argument, and -o=<temporary output folder>. The produced .pex must exist and parse as a Skyrim PEX file before a pending plan is created. Compiler stdout, stderr, return code, command, importPaths, and errors are returned.
        The default is a pending plan and writes nothing to the workspace. apply=True publishes Scripts/<ScriptName>.pex atomically with a backup of any existing compiled file. On failure no partial .pex is published.
        """
        def run(engine: Any) -> dict[str, Any]:
            cfg = getattr(engine, "cfg", None)
            game_dir = getattr(cfg, "game_dir", None) if cfg is not None else None
            data_dir = getattr(cfg, "data_dir", None) if cfg is not None else None
            return _guard(
                lambda: editing.script_compile(
                    script=script,
                    name=name,
                    script_name=script_name,
                    plugin=plugin,
                    bundle_dir=bundle_dir,
                    output_dir=output_dir,
                    compiler_path=compiler_path,
                    compiler=compiler,
                    flags_file=flags_file,
                    flags=flags,
                    import_paths=import_paths,
                    game_dir=game_dir,
                    data_dir=data_dir,
                    timeout=timeout,
                    apply=apply,
                )
            )

        return call(ctx, run)

    @mcp.tool(annotations=READ_ONLY)
    def skyrim_script_inspect(
        ctx: Context[AppContext],
        script: str | None = None,
        name: str | None = None,
        script_name: str | None = None,
        plugin: str | None = None,
        bundle_dir: str | None = None,
        output_dir: str | None = None,
    ) -> dict[str, Any]:
        """Inspect the workspace script bundle and report source and compiled script status.

        Lists each script with sourcePath, compiledPath, relative paths, exists flags, PEX metadata validation, and stale flags when a compiled .pex is older than its source. Optional script or name selects one script. plugin or bundle_dir selects the bundle next to a specific plugin instead of the workspace root.
        """
        return call(
            ctx,
            lambda engine: _guard(
                lambda: editing.inspect_script_bundle(
                    script=script,
                    name=name,
                    script_name=script_name,
                    plugin=plugin,
                    bundle_dir=bundle_dir,
                    output_dir=output_dir,
                )
            ),
        )
