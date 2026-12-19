"""MCP server exposing indexed Skyrim SE object and archive tools."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations

from . import __version__
from .engine import Engine, EngineError

READ_ONLY = ToolAnnotations(readOnlyHint=True)
MUTATES = ToolAnnotations(readOnlyHint=False)

INSTRUCTIONS = """\
This server answers questions about Skyrim Special Edition object data from a local SQLite index.
Use it instead of reading plugin or BSA bytes in the conversation.

Workflow:
1. Call skyrim_status first on a new session. If configured is false, call skyrim_configure with the Skyrim install folder.
2. skyrim_resolve converts a console RefID or FormID into a record identity and its base object. It also accepts an exact EditorID.
3. skyrim_fields returns schema-decoded fields for one record. Pass fields=[...] with field-name substrings, for example fields=["Linear Velocity"], to keep the response small.
4. skyrim_find_records searches EditorIDs by substring, a signature such as WATR, or a plugin name.
5. skyrim_find_assets, skyrim_asset_resolve, and skyrim_asset_extract work with loose files and BSA archive entries by path. They never return file bytes.
6. skyrim_nif_summary and skyrim_nif_query decode NIF materials and animation controllers from a record model path. Use them for mesh-driven values such as UV scroll keys, shader UV scale, and texture lists.

NIF notes:
- Pass the model path from skyrim_resolve or skyrim_fields, for example "Effects\\FXNecroTendrilRing.nif". Loose files win over archive entries unless archive names one.
- In vanilla meshes, UV scroll usually lives in BSEffectShaderPropertyFloatController or BSLightingShaderPropertyFloatController with controlledVariable "U Offset", "V Offset", "U Scale", or "V Scale". Each controller block carries animation keys with time and value.
- block_type accepts an exact block type, "controllers", "shaders", or null for all decoded blocks.
- Parsed NIF results are cached in SQLite. A repeat call does not extract or parse the mesh again.

FormID notes:
- A load-order FormID starts with a byte for the plugin slot, for example 0x000EBEBF is slot 0.
- 0xFE... FormIDs select a light plugin by slot.
- 0xFF... FormIDs are runtime references and are not stored in plugins.
- Pass plugin="Skyrim.esm" with query="0x0EBEBF" to read a local object id from one plugin.
"""


@dataclass
class AppContext:
    engine: Engine


@asynccontextmanager
async def lifespan(server: MCPServer) -> AsyncIterator[AppContext]:
    engine = Engine()
    engine.start()
    try:
        yield AppContext(engine=engine)
    finally:
        engine.shutdown()


mcp = MCPServer(
    "skyrim-objects",
    version=__version__,
    instructions=INSTRUCTIONS,
    lifespan=lifespan,
)


def _call(
    ctx: Context[AppContext],
    fn: Callable[[Engine], dict],
) -> dict[str, Any]:
    engine = ctx.request_context.lifespan_context.engine
    try:
        engine.before_tool()
        with engine.lock:
            result = fn(engine)
        if isinstance(result, dict) and "indexing" not in result:
            snapshot = engine.progress.snapshot()
            if snapshot.get("running"):
                result["indexing"] = {
                    "running": True,
                    "phase": snapshot.get("phase"),
                    "done": snapshot.get("done"),
                    "total": snapshot.get("total"),
                }
        return result
    except EngineError as exc:
        out: dict[str, Any] = {"ok": False, "error": str(exc)}
        suggestions = getattr(exc, "suggestions", None)
        if suggestions:
            out["suggestions"] = suggestions
        return out
    except Exception as exc:  # keep tools from crashing the session
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


@mcp.tool(annotations=READ_ONLY)
def skyrim_status(ctx: Context[AppContext]) -> dict[str, Any]:
    """Report the configured game folder, active load order source, index counts, and indexing progress. Call this first, or when a lookup fails."""
    return _call(ctx, lambda engine: engine.status())


@mcp.tool(annotations=MUTATES)
def skyrim_configure(
    ctx: Context[AppContext],
    game_dir: str | None = None,
    data_dir: str | None = None,
    plugins_txt: str | None = None,
    loadorder_txt: str | None = None,
    full_rebuild: bool = False,
) -> dict[str, Any]:
    """Point the server at a Skyrim Special Edition install and start indexing.

    game_dir accepts the install folder that holds SkyrimSE.exe and Data, or the Data folder itself.
    data_dir sets an explicit Data folder when game_dir is also given.
    plugins_txt and loadorder_txt optionally override the auto-detected plugin list files. Pass "" to clear an override.
    The path is saved to the config file for later sessions.
    full_rebuild=True re-reads every plugin and archive.
    """
    return _call(
        ctx,
        lambda engine: engine.configure(
            game_dir=game_dir,
            data_dir=data_dir,
            plugins_txt=plugins_txt,
            loadorder_txt=loadorder_txt,
            full_rebuild=full_rebuild,
        ),
    )


@mcp.tool(annotations=READ_ONLY)
def skyrim_load_order(ctx: Context[AppContext]) -> dict[str, Any]:
    """List the active plugins in load order with their load index, light flag, and record count. Use this to check which slot a RefID prefix maps to."""
    return _call(ctx, lambda engine: engine.load_order())


@mcp.tool(annotations=READ_ONLY)
def skyrim_resolve(
    ctx: Context[AppContext],
    query: str,
    plugin: str | None = None,
) -> dict[str, Any]:
    """Resolve one console RefID, FormID, or exact EditorID to its record identity, winning plugin, numeric id, and base object.

    query accepts hex FormIDs with or without 0x, an exact EditorID, or plugin:FormID.
    plugin names the origin plugin for a local object id such as query="0x0EBEBF", plugin="Skyrim.esm".
    The result includes refId, signature, editorId, definitionPlugin, winningPlugin, and model when present.
    """
    return _call(ctx, lambda engine: engine.resolve(query, plugin))


@mcp.tool(annotations=READ_ONLY)
def skyrim_batch_resolve(
    ctx: Context[AppContext],
    queries: list[str],
    plugin: str | None = None,
) -> dict[str, Any]:
    """Resolve up to 100 RefIDs, FormIDs, or EditorIDs in one call. Use this instead of calling skyrim_resolve in a loop."""
    return _call(ctx, lambda engine: engine.batch_resolve(queries, plugin))


@mcp.tool(annotations=READ_ONLY)
def skyrim_fields(
    ctx: Context[AppContext],
    query: str,
    plugin: str | None = None,
    fields: list[str] | None = None,
    contains: str | None = None,
    max_chars: int = 16000,
) -> dict[str, Any]:
    """Return schema-decoded named fields for one record, such as Linear Velocity for a WATR record.

    query accepts a RefID, FormID, or exact EditorID. plugin is the origin plugin for a local FormID.
    fields is a list of field-name substrings; a field is kept when any substring matches its name, case-insensitive. Example: fields=["Velocity", "Fog"].
    contains is a single field-name substring. Omit both to return every top-level field up to max_chars.
    Decoded results are cached on disk, so a repeat call does not open the plugin again.
    """
    return _call(
        ctx,
        lambda engine: engine.fields(
            query,
            plugin=plugin,
            fields=fields,
            contains=contains,
            max_chars=max_chars,
        ),
    )


@mcp.tool(annotations=READ_ONLY)
def skyrim_find_records(
    ctx: Context[AppContext],
    query: str | None = None,
    signature: str | None = None,
    plugin: str | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Search indexed records by EditorID substring, four-letter record signature such as WATR or REFR, or plugin name.

    Provide at least one of query, signature, or plugin. Returns compact rows with refId, signature, editorId, and winningPlugin. Results are deduplicated by winning override.
    """
    return _call(
        ctx,
        lambda engine: engine.find_records(query=query, signature=signature, plugin=plugin, limit=limit),
    )


@mcp.tool(annotations=READ_ONLY)
def skyrim_find_assets(ctx: Context[AppContext], pattern: str, limit: int = 50) -> dict[str, Any]:
    """Search indexed BSA archive entries by path substring or glob, for example pattern="*waterfall*.nif" or pattern="textures/water/*". Returns path, archive, and uncompressed size."""
    return _call(ctx, lambda engine: engine.find_assets(pattern, limit))


@mcp.tool(annotations=READ_ONLY)
def skyrim_asset_resolve(ctx: Context[AppContext], path: str) -> dict[str, Any]:
    """Report where an asset path exists: as a loose file under Data and/or inside indexed archives. Accepts Data-relative paths with either slash style."""
    return _call(ctx, lambda engine: engine.asset_resolve(path))


@mcp.tool(annotations=MUTATES)
def skyrim_asset_extract(
    ctx: Context[AppContext],
    path: str,
    out_dir: str | None = None,
    archive: str | None = None,
) -> dict[str, Any]:
    """Extract one archive entry to a file on disk and return its path. It never returns file bytes.

    A loose file is returned in place with no copy. For an archive entry, the default output goes under the server cache extracted folder.
    out_dir chooses another output root; a relative value resolves under the server cache folder.
    archive forces one archive when several contain the same path.
    """
    return _call(ctx, lambda engine: engine.asset_extract(path, out_dir=out_dir, archive=archive))


@mcp.tool(annotations=READ_ONLY)
def skyrim_nif_summary(
    ctx: Context[AppContext],
    path: str,
    archive: str | None = None,
) -> dict[str, Any]:
    """Summarize one .nif mesh: format, block type counts, animation controllers, and shader materials.

    path is a Data-relative asset path such as "Effects\\FXNecroTendrilRing.nif" from a record model field.
    Loose files win over archive entries unless archive names one archive.
    Controllers list target block, controlled variable or operation, and key hints.
    Shaders list UV scale, UV offset, and textures.
    """
    return _call(ctx, lambda engine: engine.nif_summary(path, archive=archive))


@mcp.tool(annotations=READ_ONLY)
def skyrim_nif_query(
    ctx: Context[AppContext],
    path: str,
    block_type: str | None = None,
    limit: int = 20,
    max_chars: int = 16000,
    archive: str | None = None,
) -> dict[str, Any]:
    """Return decoded blocks from one .nif mesh with references resolved and animation keys inlined.

    block_type is an exact block type such as "BSLightingShaderProperty", "BSEffectShaderProperty", "BSEffectShaderPropertyFloatController", or "BSWaterShaderProperty". Use "controllers" for all animation controllers, "shaders" for all shader property blocks, or omit it for every decoded block.
    Each controller block embeds animation.keys with time and value pairs. Rate per second is the value change divided by the time change.
    Use "controllers" first when you need UV scroll speed or another animated shader value.
    """
    return _call(
        ctx,
        lambda engine: engine.nif_query(
            path,
            block_type=block_type,
            limit=limit,
            max_chars=max_chars,
            archive=archive,
        ),
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
