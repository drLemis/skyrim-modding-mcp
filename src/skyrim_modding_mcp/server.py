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

Naming: the MCP server is named "skyrim-modding". Tool names use the "skyrim_" prefix and underscores, for example skyrim_status. Use the exact tool names from the tool list.

Workflow:
1. Call skyrim_status first on a new session. If configured is false, call skyrim_configure with the Skyrim install folder.
2. skyrim_resolve converts a console RefID or FormID into a record identity and its base object. It also accepts an exact EditorID. model is the record model path. modelAssetPath is the Data-relative path with the meshes/ prefix.
3. skyrim_fields returns schema-decoded fields for one record. Pass fields=[...] with field-name substrings, for example fields=["Linear Velocity"], to keep the response small. When the schema decoder rejects a record, the reply has schemaDecoded=false and a compact subrecords list.
4. skyrim_find_records searches EditorIDs by substring, a signature such as WATR, or a plugin name.
5. skyrim_find_assets, skyrim_asset_resolve, and skyrim_asset_extract work with loose files and BSA archive entries by path. They never return file bytes. Asset tools accept a Data-relative path or a model path relative to meshes/.
6. skyrim_nif_summary and skyrim_nif_query decode NIF materials and animation controllers from a record model path. Use them for mesh-driven values such as UV scroll keys, shader UV scale, and texture lists.
7. skyrim_script_info, skyrim_find_scripts, skyrim_script_source, and skyrim_search_scripts cover compiled Papyrus metadata and loose .psc source text. Use them for script properties, function signatures, events, call targets, and source examples.
8. skyrim_find_references answers "who uses this FormID": it scans active plugin records for fields and subrecords that contain the target FormID and returns the referencing records grouped with their field paths. Use signature to narrow results to one referencing record type such as QUST or REFR.

Load order notes:
- skyrim_status.loadOrderMode shows the active rule: auto, plugins_txt, or loadorder.
- loadOrder.warnings reports entries in loadorder.txt that plugins.txt does not star in auto mode. Call skyrim_configure(load_order_mode="plugins_txt") when the game loads only starred plugins.

Papyrus notes:
- skyrim_script_info reads an indexed compiled .pex: parent, properties, variables, states, functions, params, native flags, call targets, and source line ranges. It does not need to re-extract the script.
- skyrim_find_scripts filters by name substring, extends (includes transitive subclasses), defined function, property name, or call target substring.
- skyrim_script_source and skyrim_search_scripts need loose .psc files under Data. The server indexes and caches their text in SQLite.

NIF notes:
- Pass the model path from skyrim_resolve or skyrim_fields, for example "Effects\\FXNecroTendrilRing.nif". The server adds the meshes/ prefix when that path is not found. Loose files win over archive entries unless archive names one.
- A reply path is the resolved asset path. requestedPath appears when the server used the meshes/ alias.
- In vanilla meshes, UV scroll usually lives in BSEffectShaderPropertyFloatController or BSLightingShaderPropertyFloatController with controlledVariable "U Offset", "V Offset", "U Scale", or "V Scale". Each controller block carries animation keys with time and value.
- block_type accepts an exact block type, "controllers", "shaders", "geometry" (or "shapes"), or null for all decoded blocks.
- Geometry blocks decode BSTriShape, BSDynamicTriShape, and BSSubIndexTriShape: vertex and triangle counts, shape-local bounds, bounding sphere, vertex layout, shader material and shadow flags, skin and alpha refs. skyrim_nif_summary lists per-shape summaries in geometry.
- skyrim_nif_geometry returns raw arrays only when include names them: positions, uvs, normals, tangents, colors, skin, triangles, or all. Raw arrays are bounded by max_vertices, max_triangles, and max_chars.
- Parsed NIF results are cached in SQLite. A repeat call does not extract or parse the mesh again. Geometry array requests parse from the file and are not cached.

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
    "skyrim-modding",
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
    """Report the configured game folder, load order mode and source, index counts, and indexing progress. Call this first, or when a lookup fails.

    loadOrderMode is auto, plugins_txt, or loadorder. loadOrder includes source, active, light, missing, enabledInPluginsTxt, optional note, and optional warnings in auto mode.
    index includes plugins, records, archives, entries, pexScripts, pexFunctions, pscSources, nifCache, refCache, lastIndexedAt, dbPath, and dbSizeMb.
    """
    return _call(ctx, lambda engine: engine.status())


@mcp.tool(annotations=MUTATES)
def skyrim_configure(
    ctx: Context[AppContext],
    game_dir: str | None = None,
    data_dir: str | None = None,
    plugins_txt: str | None = None,
    loadorder_txt: str | None = None,
    load_order_mode: str | None = None,
    full_rebuild: bool = False,
) -> dict[str, Any]:
    """Point the server at a Skyrim Special Edition install and start indexing.

    game_dir accepts the install folder that holds SkyrimSE.exe and Data, or the Data folder itself.
    data_dir sets an explicit Data folder when game_dir is also given.
    plugins_txt and loadorder_txt optionally override the auto-detected plugin list files. Pass "" to clear an override.
    load_order_mode selects the active order rule: "auto" uses loadorder.txt when present, "plugins_txt" uses only starred plugins.txt entries after Data .esm files, and "loadorder" requires loadorder.txt and falls back with a note when it is absent. Omit it to keep the saved value.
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
            load_order_mode=load_order_mode,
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
    modelAssetPath is the Data-relative meshes/ path when a model exists, at top level and inside base.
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
    When the schema decoder fails on a record, the reply has schemaDecoded=false, decodeError, and a compact subrecords list with signature, size, and u8, u16, u32, text, or hex previews. In that mode, fields and contains filter subrecord signatures by case-insensitive substring.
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
    """Report where an asset path exists: as a loose file under Data and/or inside indexed archives. Accepts Data-relative paths with either slash style.

    A model path without the meshes/ prefix is retried with meshes/ prepended. The reply path is the resolved asset path, and requestedPath shows the original input when that alias was used.
    """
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
    A model path without the meshes/ prefix is retried with meshes/ prepended. assetPath is the resolved asset path, and requestedPath shows the original input when that alias was used.
    """
    return _call(ctx, lambda engine: engine.asset_extract(path, out_dir=out_dir, archive=archive))


@mcp.tool(annotations=READ_ONLY)
def skyrim_nif_summary(
    ctx: Context[AppContext],
    path: str,
    archive: str | None = None,
) -> dict[str, Any]:
    """Summarize one .nif mesh: format, block type counts, animation controllers, shader materials, and geometry shapes.

    path is a Data-relative asset path or a model path relative to meshes/ such as "Effects\\FXNecroTendrilRing.nif". The server retries with meshes/ prepended when the path is not found.
    Loose files win over archive entries unless archive names one archive.
    Controllers list target block, controlled variable or operation, and key hints.
    Shaders list UV scale, UV offset, and textures.
    geometry lists each BSTriShape family block with name, vertex and triangle counts, bounds (min, max, size), and a compact shader summary with castShadows and first texture. More than 64 shapes sets geometryTruncated and geometryTotal.
    path in the reply is the resolved asset path. requestedPath appears when the meshes/ alias was used.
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

    path accepts a Data-relative asset path or a model path relative to meshes/. The server retries with meshes/ prepended when the path is not found. path in the reply is the resolved asset path, and requestedPath appears when the alias was used.
    block_type is an exact block type such as "BSLightingShaderProperty", "BSEffectShaderProperty", "BSEffectShaderPropertyFloatController", "BSWaterShaderProperty", "BSTriShape", or "BSDynamicTriShape". Use "controllers" for all animation controllers, "shaders" for all shader property blocks, "geometry" (or "shapes") for all geometry blocks, or omit it for every decoded block.
    Each controller block embeds animation.keys with time and value pairs. Rate per second is the value change divided by the time change.
    Each geometry block includes counts, shape-local bounds, bounding sphere, vertex layout, and resolved shader info with castShadows, textures, and UV scale. Use skyrim_nif_geometry to request raw vertices or triangles.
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


@mcp.tool(annotations=READ_ONLY)
def skyrim_nif_geometry(
    ctx: Context[AppContext],
    path: str,
    shape: str | None = None,
    block_index: int | None = None,
    include: list[str] | None = None,
    limit: int = 20,
    max_vertices: int = 512,
    max_triangles: int = 1024,
    max_chars: int = 16000,
    archive: str | None = None,
) -> dict[str, Any]:
    """Return geometry summaries or bounded raw mesh arrays for shapes in one .nif file.

    path accepts a Data-relative asset path or a model path relative to meshes/. Loose files win unless archive names one archive.
    shape filters shape names by case-insensitive substring. block_index selects one geometry block by its block index from skyrim_nif_summary geometry entries.
    include lists raw arrays to return: positions (or vertices), uvs, normals, tangents, colors, skin (adds skinWeights and skinBones), triangles, or all. Omit include for summary fields only.
    Summary fields include type, name, vertexCount, triangleCount, dataSize, dynamicDataSize, dynamicVertexCount, bounds (min, max, size in shape-local NIF units), boundingSphere, vertexSize, vertexAttributes, flags, and resolved shader, skin, and alphaProperty references.
    Raw positions come from BSTriShape vertex data, or from BSDynamicTriShape dynamic vertices when dataSize is 0 (FaceGen). Vertex arrays exist only when dataSize is greater than 0. FaceGen UV, normal, and skin data lives in NiSkinPartition and is not decoded here.
    Raw arrays stop at max_vertices and max_triangles with verticesTruncated or trianglesTruncated flags. Results also stop at limit shapes and max_chars and set truncatedShapes when shapes are omitted.
    """
    return _call(
        ctx,
        lambda engine: engine.nif_geometry(
            path,
            shape=shape,
            block_index=block_index,
            include=include,
            limit=limit,
            max_vertices=max_vertices,
            max_triangles=max_triangles,
            max_chars=max_chars,
            archive=archive,
        ),
    )


@mcp.tool(annotations=READ_ONLY)
def skyrim_script_info(
    ctx: Context[AppContext],
    script: str,
    archive: str | None = None,
    function: str | None = None,
    max_chars: int = 16000,
) -> dict[str, Any]:
    """Return compiled Papyrus metadata for one script from the indexed .pex files.

    script accepts a script name such as "Quest", "source\\scripts\\quest.psc", or "scripts/quest.pex".
    The reply lists parent class, properties with types and read/write/auto flags, variables with defaults, and functions with parameters, return type, native/global flags, doc text, call targets, and debug source line ranges.
    function filters functions by a name substring to keep large scripts small. If no filter matches, availableFunctions lists the names.
    Example uses: confirm a function signature before hooking it from an SKSE plugin, check which properties a Quest or ReferenceAlias script defines, or list the call targets of a script function.
    """
    return _call(
        ctx,
        lambda engine: engine.script_info(
            script, archive=archive, function=function, max_chars=max_chars
        ),
    )


@mcp.tool(annotations=READ_ONLY)
def skyrim_find_scripts(
    ctx: Context[AppContext],
    query: str | None = None,
    extends: str | None = None,
    has_function: str | None = None,
    has_property: str | None = None,
    calls: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """Search indexed compiled scripts. All filters combine with AND.

    query is a substring of the script name.
    extends matches direct and indirect subclasses of that parent class, for example extends="Quest" or extends="ObjectReference".
    has_function matches scripts that define the exact function name, including events such as OnInit or OnActivate.
    has_property matches scripts that define the exact property name.
    calls matches scripts with a function that calls a target containing the substring, such as calls="Game.GetPlayer" or calls="SetObjectiveDisplayed".
    Returns compact rows: script, parent, source, function count, and property count.
    """
    return _call(
        ctx,
        lambda engine: engine.find_scripts(
            query=query,
            extends=extends,
            has_function=has_function,
            has_property=has_property,
            calls=calls,
            limit=limit,
        ),
    )


@mcp.tool(annotations=READ_ONLY)
def skyrim_script_source(
    ctx: Context[AppContext],
    script: str | None = None,
    path: str | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    max_lines: int = 120,
    max_chars: int = 12000,
) -> dict[str, Any]:
    """Return numbered lines of one loose .psc source file from the indexed source text.

    Pass script with a name such as "Quest" or a path such as "source\\scripts\\quest.psc", or pass path directly.
    start_line and end_line select a line range. Omit them to read from line 1.
    Output is bounded by max_lines, max_chars, and truncated flags. Use it to read a function body or confirm source details.
    Compiled .pex metadata is available through skyrim_script_info even when no .psc source exists.
    """
    return _call(
        ctx,
        lambda engine: engine.script_source(
            script=script,
            path=path,
            start_line=start_line,
            end_line=end_line,
            max_lines=max_lines,
            max_chars=max_chars,
        ),
    )


@mcp.tool(annotations=READ_ONLY)
def skyrim_search_scripts(
    ctx: Context[AppContext],
    pattern: str,
    path_filter: str | None = None,
    case_sensitive: bool = False,
    regex: bool = False,
    limit: int = 30,
) -> dict[str, Any]:
    """Search loose .psc source text for a literal string or regular expression and return path, line number, and matching line.

    pattern is plain text by default, case-insensitive. Set regex=true for a Python regular expression and case_sensitive=true for exact case.
    path_filter limits the scan to paths containing that substring, for example "quest" or "source/scripts".
    The scan reads the indexed SQLite text, so it does not touch disk per file. Results stop at limit and report truncated.
    Use it to find vanilla examples of a function, event, or property, such as "SetObjectiveDisplayed" or "RegisterForSingleUpdate".
    """
    return _call(
        ctx,
        lambda engine: engine.search_scripts(
            pattern,
            path_filter=path_filter,
            case_sensitive=case_sensitive,
            regex=regex,
            limit=limit,
        ),
    )


@mcp.tool(annotations=READ_ONLY)
def skyrim_find_references(
    ctx: Context[AppContext],
    query: str,
    plugin: str | None = None,
    signature: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Find active plugin records that reference a target RefID, FormID, or exact EditorID.

    query accepts the same forms as skyrim_resolve: a console RefID or FormID in hex, an exact EditorID, or plugin:FormID. plugin names the origin plugin for a local object id.
    signature limits results to referencing records of one four-letter type, for example QUST for quests, REFR for placed references, or WEAP for weapons.
    Each result is grouped by referencing record and lists the plugins that contain it, semantic field paths where the schema decodes them, and raw subrecord signatures such as VMAD or Conditions.
    The first cold call scans the active plugin files and can take a few seconds. Results are cached in SQLite until a plugin file or load order changes.
    """
    return _call(
        ctx,
        lambda engine: engine.find_references(
            query, plugin=plugin, signature=signature, limit=limit
        ),
    )


from .tool_modules import register_all as _register_tool_modules

_register_tool_modules(mcp, _call, READ_ONLY, MUTATES)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
