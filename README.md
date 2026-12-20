# skyrim-modding-mcp

<!-- mcp-name: io.github.drLemis/skyrim-modding-mcp -->

An MCP server for Skyrim Special Edition mod development.
It answers questions from a local SQLite index and returns compact JSON, so agents do not parse binary plugin, archive, mesh, or script bytes in the conversation.

Coverage:
- Plugin records, FormIDs, EditorIDs, load order, and reverse references.
- BSA/BA2 archive entries and loose assets.
- NIF meshes: materials, shaders, controllers, geometry bounds, and raw vertices and triangles.
- Papyrus scripts: compiled PEX metadata and loose PSC source text.

Links: [GitHub](https://github.com/drLemis/skyrim-modding-mcp) | [Issues](https://github.com/drLemis/skyrim-modding-mcp/issues)

## Why

A raw workflow reads binary files in the conversation on every request.
The agent parses bytes, rebuilds structures, and spends tokens on fields it does not need.
This server parses each plugin and archive once, stores an index on disk, and keeps decoded records in a cache.
Agent calls become small indexed lookups.

## Requirements

- Python 3.11 or newer.
- `bethkit` native wheels: Windows x64 and Linux x86-64 with glibc 2.34 or newer. macOS is not supported by the current dependency wheels.
- A Skyrim Special Edition install folder, for example `C:\Games\Skyrim Special Edition`.
- `uv` is the recommended runner.

## Install and run

Run from PyPI without a clone:

```powershell
uvx skyrim-modding-mcp
```

Install as a tool:

```powershell
uv tool install skyrim-modding-mcp
skyrim-modding-mcp
```

Run from a clone:

```powershell
git clone https://github.com/drLemis/skyrim-modding-mcp.git
cd skyrim-modding-mcp
uv sync
uv run skyrim-modding-mcp
```

The server uses MCP over stdio.
Register it in any MCP client:

```json
{
  "mcpServers": {
    "skyrim-modding": {
      "command": "uvx",
      "args": ["skyrim-modding-mcp"]
    }
  }
}
```

OpenCode users can add it from a shell:

```sh
opencode mcp add skyrim-modding -- uvx skyrim-modding-mcp
```

Add `--global` to the command when the server should be available in every project.

## First use and configuration

1. Call `skyrim_status`. It reports the configured folders and whether indexing is complete.
2. When the install path is wrong or missing, call `skyrim_configure` with the game folder or Data folder:

   ```json
   {"game_dir": "C:\\Games\\Skyrim Special Edition"}
   ```

   The server saves the path to `~/.skyrim-modding-mcp/config.json` for later sessions.
3. If `indexing.running` is true, wait and call `skyrim_status` again. Lookups work against indexed data while the build runs.
4. Check `skyrim_status.loadOrderMode` and `loadOrder.warnings` if console RefID slots look wrong.

Warm startup:
- After a successful reconcile, the server saves the source stamp in the `meta` table with key `source_stamp`. The stamp covers plugin and archive sizes and mtimes, plugin list files, Data path, and `load_order_mode`.
- A new server process with the same stamp starts idle: it does not start a background reconcile and tool replies do not include an `indexing` field.
- The first run without a saved stamp, or any plugin, archive, list, or mode change, starts an incremental reconcile. A fatal build failure leaves the old stamp in place so a later call retries.
- `skyrim_configure` always forces a reconcile for the new settings and saves the new stamp on success.

Discovery order on a new machine:
- Environment variables `SKYRIM_GAME_DIR` or `SKYRIM_DATA_DIR`.
- Saved config file.
- Steam registry and `libraryfolders.vdf` entries.
- Common Steam folders.

`plugins.txt` and `loadorder.txt` are found in `%LOCALAPPDATA%\Skyrim Special Edition\` or the Data folder.
Pass `plugins_txt` or `loadorder_txt` to `skyrim_configure` to override them. Pass `""` to clear an override.
Pass `load_order_mode` to select the active order rule. Omit it to keep the saved value.

Home folder defaults to `~/.skyrim-modding-mcp`. Set `SKYRIM_MODDING_MCP_HOME` to change it.
The cache lives in `cache/index.sqlite3`. Compact per-plugin record-boundary files for reverse references live in `cache/bounds/`. Extracted archive entries go to `cache/extracted/`.

## Load order rules and modes

`skyrim_configure(load_order_mode=...)` accepts three values:

| Mode | Active order rule |
|---|---|
| `auto` (default) | Use `loadorder.txt` when present. Otherwise use `plugins.txt`. |
| `plugins_txt` | Ignore `loadorder.txt`. Enabled starred entries from `plugins.txt` follow every `.esm` in Data. |
| `loadorder` | Use `loadorder.txt` when present. When it is absent, fall back to `auto` rules and report a `loadOrder.note`. |

Base rules:
- With `loadorder.txt` as the source, its sequence is the base order. Enabled entries from `plugins.txt` that are absent from it are appended.
- With `plugins.txt` as the source, enabled starred entries follow every `.esm` in Data. The official masters load first.
- With neither file, the server scans Data: `.esm` first, then other plugins by name.
- Files listed in a plugin list but missing from Data go to `loadOrder.missing`.
- A mode change updates the index because load indices and slot mapping change.

Ambiguity warning:
- In `auto` mode, when both files exist, `skyrim_status.loadOrder.warnings` reports `loadorder.txt` entries that `plugins.txt` does not star and that are not plain `.esm` masters.
- Examples are light `.esl` plugins and development `.esp` files. The game may load only starred plugins.
- If the game loads only starred plugins, call `skyrim_configure(load_order_mode="plugins_txt")`.

The server does not read MO2 mod folders. Point `data_dir` at the folder that holds the deployed plugins and archives, or extend the current Data scan later.

## Tools

| Tool | Purpose |
|---|---|
| `skyrim_status` | Configured folders, `loadOrderMode`, load order source, `loadOrder.warnings`, index counts (`pexScripts`, `pexFunctions`, `pscSources`, `nifCache`, `refCache`, `lastIndexedAt`), indexing progress. |
| `skyrim_configure` | Set and save `game_dir`, `data_dir`, `plugins_txt`, `loadorder_txt`, and `load_order_mode` (`auto`, `plugins_txt`, or `loadorder`). `full_rebuild=true` rereads all files. |
| `skyrim_load_order` | Active plugins with load index, light flag, and record count. Also reports `mode`. |
| `skyrim_resolve` | One RefID, FormID, or exact EditorID to identity, winning plugin, base object, `model`, and `modelAssetPath`. |
| `skyrim_batch_resolve` | Up to 100 lookups in one call. |
| `skyrim_fields` | Schema-decoded named fields for one record. Filter by field-name substrings with `fields=[...]` or `contains=...`. Uses compact raw subrecords when the schema decoder fails. |
| `skyrim_find_records` | Search by EditorID substring, four-letter signature, or plugin name. |
| `skyrim_find_assets` | Search BSA entries by path substring or glob. |
| `skyrim_asset_resolve` | Report loose file and archive matches for an asset path. Retries a bare model path with the `meshes/` prefix. |
| `skyrim_asset_extract` | Extract one archive entry to a file and return its path. Retries a bare model path with the `meshes/` prefix. |
| `skyrim_nif_summary` | Summarize one `.nif` mesh: format, block counts, controllers with target and key hints, shader materials with UV scale and textures, and a compact `geometry` list of shapes with counts, bounds, shader, and shadow flag. Accepts a bare model path. |
| `skyrim_nif_query` | Return decoded mesh blocks with references resolved and animation keys inlined. `block_type` accepts an exact type, `controllers`, `shaders`, `geometry` (or `shapes`), or is omitted for all decoded blocks. Accepts a bare model path. |
| `skyrim_nif_geometry` | Return geometry summaries or bounded raw mesh arrays for shapes in one `.nif`. Filter by `shape` substring or `block_index`. `include` accepts `positions` (`vertices`), `uvs`, `normals`, `tangents`, `colors`, `skin`, `triangles`, or `all`. Bounds results with `limit`, `max_vertices`, `max_triangles`, and `max_chars`. |
| `skyrim_script_info` | Compiled Papyrus metadata for one script: parent, properties, variables, functions with params and flags, call targets, source line ranges. Optional `function` substring filter. |
| `skyrim_find_scripts` | Search compiled scripts by name substring, `extends` class (includes transitive subclasses), defined function, property name, or call target substring. |
| `skyrim_script_source` | Return bounded numbered lines from one loose `.psc` source file. |
| `skyrim_search_scripts` | Search loose `.psc` source text for a literal string or regular expression and return path, line, and matching line. |
| `skyrim_find_references` | Reverse lookup: find active plugin records that reference a target RefID, FormID, or EditorID, grouped by referencing record with field paths and raw subrecord signatures. Optional `signature` filter. |

FormID input accepts `000EBEBF`, `0x0010CC8E`, `Skyrim.esm:0x0EBEBF`, or `FormID: 0xFE00083F`.
Pass `plugin="Skyrim.esm"` with a local object id such as `0x0EBEBF`.
`0xFF......` ids are runtime references and have no plugin record.
`0xFE......` ids select a light plugin by slot.

## Example calls

Resolve a placed reference:

```json
{"query": "000EBEBF"}
```

```json
{
  "ok": true,
  "match": "refid",
  "refId": "0x000EBEBF",
  "signature": "REFR",
  "editorId": "FXNecroTendrilRingRef",
  "definitionPlugin": "Skyrim.esm",
  "winningPlugin": "Skyrim.esm",
  "loadIndex": 0,
  "base": {
    "refId": "0x000EBEB5",
    "signature": "ACTI",
    "editorId": "FXNecroTendrilRing",
    "winningPlugin": "Skyrim.esm",
    "model": "Effects\\FXNecroTendrilRing.nif",
    "modelAssetPath": "meshes/effects/fxnecrotendrilring.nif"
  },
  "model": "Effects\\FXNecroTendrilRing.nif",
  "modelAssetPath": "meshes/effects/fxnecrotendrilring.nif"
}
```

`model` keeps the plugin value. `modelAssetPath` is the lowercase, forward-slash, Data-relative path with the `meshes/` prefix.
It appears at top level and inside `base` when a model exists.

Read only the water fields you need:

```json
{"query": "0010CC8E", "fields": ["UV Scale", "Linear Velocity"]}
```

Field filters also match inside nested values.
A match inside `Visual Data` returns a path name and only that value:

```json
{
  "name": "Visual Data / Noise Properties - Layer One - UV Scale",
  "value": 1993.0
}
```

`Linear Velocity` returns `{"X": 0.22, "Y": 0.22, "Z": 0.0}`.
When no filter matches, the reply lists `availableFields` so the agent can retry without a full dump.

### Raw subrecord fallback

The schema decoder accepts most records. It rejects some real records, such as the `Skyrim.esm` copies of QUST `0x04E4E1` (DA09) and WRLD `0x0C350D` (KatariahWorld).
When the generic and plugin-scoped schema decodes both fail, `skyrim_fields` returns a structured fallback:
- `schemaDecoded` is `false`, and `decodeError` gives a short message.
- `subrecords` lists compact entries with `signature`, `size`, and one preview key.
- A 1-byte payload uses `u8`. A 2-byte payload uses `u16`. A 4-byte payload uses `u32`.
- Printable ASCII or null-terminated text up to 256 bytes uses `text`.
- Other payloads use `hex` with the first 32 bytes. A trailing `...` marks a truncated value.
- `fields` and `contains` filters match subrecord signatures by case-insensitive substring.
- When no signature matches, `availableSignatures` lists the unique signatures and `hint` explains the retry.
- `totalFields`, `matchedFields`, and `returnedFields` count subrecords. `truncated` and `omittedSubrecords` report the `max_chars` limit.

The fallback does not write to `object_cache`. Schema-decoded replies include `schemaDecoded: true` and keep their field shape.

```json
{"query": "0x04E4E1", "contains": "VMAD"}
```

A failing copy returns `schemaDecoded: false` and one `VMAD` subrecord preview.
A copy that decodes by schema returns the normal fields and `schemaDecoded: true`.

Work with archive assets:

```json
{"pattern": "*waterfall*.nif", "limit": 5}
```

```json
{"path": "meshes/actors/character/character assets/skeleton.nif"}
```

Asset tools accept two path styles:
- A Data-relative path with either slash style, such as `meshes/architecture/...`.
- A model path relative to the `meshes/` folder, such as `Architecture\WhiteRun\WRTerrain\WRTreeCircleWater01.nif` from `skyrim_resolve`.

When the requested path resolves to nothing, the path does not start with `meshes/`, and it is not a loose file, the server retries with `meshes/` prepended.
`skyrim_asset_resolve` and the NIF tools put the resolved asset path in `path` and put the original normalized input in `requestedPath`.
`skyrim_asset_extract` puts the resolved asset path in `assetPath` and keeps `path` as the output file path.

`skyrim_asset_extract` returns a file path such as `cache/extracted/Skyrim - Meshes0/meshes/...`.
Read that file with a normal file tool. File bytes never cross the MCP boundary.

## NIF meshes

`skyrim_nif_summary`, `skyrim_nif_query`, and `skyrim_nif_geometry` read a `.nif` asset directly from a loose file or an archive entry.
Pass the model path from `skyrim_resolve` or `skyrim_fields`, for example `Effects\FXNecroTendrilRing.nif`.
The server retries a bare model path with the `meshes/` prefix. A reply `path` is the resolved asset path, and `requestedPath` appears when the alias was used.
Loose files win unless `archive` names one archive.
The plugin opens the archive, extracts the entry in memory, and parses it. It writes no copy to disk.
Parsed results are cached in the `nif_cache` table, keyed by archive mtime and entry identity or loose file mtime.

The pure-Python reader handles Skyrim SE meshes: format 20.2.0.7, user version 12, stream 100, plus stream 83.
It always reads the header, block type table, block sizes, string table, and footer.
It decodes these block types by exact block size and verifies that the parser consumed each block:

| Group | Block types |
|---|---|
| UV and float controllers | `NiTextureTransformController`, `BSEffectShaderPropertyFloatController`, `BSLightingShaderPropertyFloatController`, `BSLightingShaderPropertyUShortController`, `NiFloatExtraDataController`, `NiUVController` |
| Color controllers | `BSEffectShaderPropertyColorController`, `BSLightingShaderPropertyColorController` |
| Key data | `NiFloatInterpolator`, `NiFloatData`, `NiFloatExtraData`, `NiUVData` |
| Shaders and textures | `BSLightingShaderProperty`, `BSEffectShaderProperty`, `BSWaterShaderProperty`, `BSSkyShaderProperty`, `BSShaderTextureSet` |
| Modern geometry | `BSTriShape`, `BSDynamicTriShape`, `BSSubIndexTriShape` |
| Legacy geometry | `NiTriShape`, `BSLODTriShape`, `NiTriShapeData` |

Unknown blocks such as skin, collision, and particle system data are skipped by their recorded byte size.
Vanilla UV scroll comes from shader float controllers, not `NiTextureTransformController`.
In all 26,337 archived NIF files of the reference install, every decoded block consumed its full block size.
The audit script also checks loose files: 38,369 NIFs and 534,833 decoded blocks total, with zero failures.
Four community-edited loose meshes carry a stale or garbage data size word. The parser trusts the descriptor-derived vertex and triangle size in that case when the block has room.

### Geometry

`skyrim_nif_summary` adds a `geometry` list for every decoded shape block: `index`, `type`, `name` when present, `vertexCount`, `triangleCount`, `dynamicVertexCount` for `BSDynamicTriShape`, `dataSize`, computed shape-local `bounds` (`min`, `max`, `size`), and a compact `shader` summary with `index`, `type`, `castShadows`, and the first `texture`.
More than 64 shapes sets `geometryTruncated: true` and `geometryTotal`.

`skyrim_nif_query` with `block_type="geometry"` or `"shapes"`, or with an exact geometry type, returns full decoded geometry blocks.
Each block includes `flags`, optional local `translation`, `rotation`, and `scale`, `boundingSphere`, `vertexDesc`, `vertexSize`, `vertexAttributes`, `vertexCount`, `triangleCount`, `dataSize`, `bounds`, and resolved `shader`, `skin`, and `alphaProperty` references.
`shader` carries `castShadows`, `receivesShadows`, `shaderType`, `uvOffset`, `uvScale`, `textures` or `sourceTexture`, and `alpha`.
`NiTriShape` and `BSLODTriShape` merge fields from their referenced `NiTriShapeData` block and keep a `geometryData` reference. `BSLODTriShape` adds `lodSizes`. `BSSubIndexTriShape` adds `numSegments` and `segments`.

| Geometry block | Meaning |
|---|---|
| `BSTriShape` | Skyrim SE geometry with an interleaved vertex stream and triangle indexes. |
| `BSDynamicTriShape` | FaceGen dynamic shape. When `dataSize` is 0, positions come from the dynamic Vector4 tail. |
| `BSSubIndexTriShape` | `BSTriShape` plus a LOD segment table. |
| `NiTriShape`, `BSLODTriShape` | Legacy geometry blocks that reference `NiTriShapeData`. `BSLODTriShape` adds three LOD sizes. |
| `NiTriShapeData` | Vertex arrays, bounds, and triangles for legacy shape blocks. |

Vertex rules:
- `vertexSize` is `(vertexDesc & 0xF) * 4` bytes.
- `vertexAttributes` lists active flags in order: `Vertex`, `UVs`, `UVs_2`, `Normals`, `Tangents`, `Vertex_Colors`, `Skinned`, `Land_Data`, `Eye_Data`, `Instance`, `Full_Precision`.
- The parser checks that the computed attribute layout matches the stride and that `dataSize == stride * vertexCount + 6 * triangleCount`.
- Triangle indexes must be below `vertexCount`.
- Shapes with a nonzero `particleDataSize` skip the stored particle vertices, normals, and triangles.
- Bounds come from vertex positions in shape-local NIF units. For FaceGen `BSDynamicTriShape` files with `dataSize == 0`, bounds come from the dynamic Vector4 positions.
- Fast parsing skips vertex walks unless bounds or raw arrays are requested. The engine requests bounds for cached summary results and raw geometry calls.

Raw geometry tool:

```json
{"path": "meshes/architecture/markarth/water/markarthwaterfallcliff02.nif", "shape": "WATER", "include": ["positions", "triangles"], "max_vertices": 3, "max_triangles": 2}
```

- `shape` matches shape names by case-insensitive substring. `block_index` selects one geometry block index.
- Omitting `include` returns summary fields only. A call with raw arrays parses from the archive or loose file and skips the summary cache.
- `include` accepts `positions` or `vertices`, `uvs`, `normals`, `tangents`, `colors`, `skin` (adds `skinWeights` and `skinBones`), `triangles`, or `all`.
- Vertex arrays exist only when `dataSize > 0` and the matching attribute flag is set. FaceGen files with `dataSize == 0` return `positions` from the dynamic tail. Their UV, normal, and skin streams live in `NiSkinPartition`, which is not decoded here.
- Raw arrays stop at `max_vertices` and `max_triangles` with `verticesTruncated` or `trianglesTruncated`. Shapes stop at `limit` and `max_chars` with `truncatedShapes`.
- Summary results use the `nif_cache` table under key prefix `nif:v2:` and include computed bounds. Raw geometry calls are not cached.

### Waterfall example

```json
{"path": "meshes/architecture/markarth/water/markarthwaterfallcliff02.nif"}
```

`skyrim_nif_summary` lists six controllers.
Two of them target the lighting shader:

- `V Offset`: keys time `0.0` value `0.0` to time `5.666667` value `-1.0`.
- `U Offset`: three keys around `-0.036` and `0.032`.

`skyrim_nif_query` with `block_type="BSLightingShaderPropertyFloatController"` returns the same controllers with full key arrays and forward/backward tangents.
The `V Offset` slope is `(-1.0 - 0.0) / (5.666667 - 0.0)`, about `-0.17647` UV units per second.
Its target shader lists `textures\effects\FXwaterTile01.dds` and `FXwaterTile01_n.dds`.
Water pool meshes use `BSWaterShaderProperty` with `uvScale` and `waterShaderFlags`.

Summary fields are compact: controller target, controlled variable, interpolation type, key count, and the first eight key values.
Query blocks inline the referenced `NiFloatInterpolator` and `NiFloatData` keys as `animation`.
If an interpolator block is not decoded or has no data reference, the reply carries `interpolatorType` or `poseValue` instead.
Requesting an exact type that exists in the file but is not decoded returns its block indexes and the decoded type list.

## Papyrus scripts

`skyrim_script_info` and `skyrim_find_scripts` read compiled `.pex` metadata from the index.
`skyrim_script_source` and `skyrim_search_scripts` read loose `.psc` source text that the server stores in SQLite.
No script is extracted or parsed during a tool call.

### Index coverage on the reference install

- 16,272 compiled scripts parsed: 16,205 from 10 archives plus 67 loose files under `Data\Scripts`.
- 70,713 functions, 65,009 properties, and 68,343 variables indexed.
- 14,370 loose `.psc` source files indexed: 14,307 under `source\scripts` and 63 under `Scripts\Source`.
- Zero PEX parse failures. Two loose scripts from MfgConsole use a little-endian object size written by a community compiler. The reader accepts that variant.
- Full PEX plus PSC build took about 27 seconds in the background. The database grew by about 55 MB, to 278 MB.

### PEX reader

The reader is pure Python and handles Skyrim PEX 3.x big-endian files.
It walks the header, string table, debug line info, user flag table, objects, variables, properties, states, functions, and bytecode instructions.
It validates that every instruction and object consumes its exact byte count and that the file ends with no trailing bytes.
The index stores one preferred row per script source plus summary rows for the tool replies.

Source selection prefers a loose `.pex` file. Among archives, it prefers the archive whose file stem matches the highest-loaded plugin name, then sorts by archive name.
All source names for a script appear in `sources` when more than one exists.

### Metadata examples

```json
{"script": "source\\scripts\\quest.psc", "function": "GetState"}
```

`skyrim_script_info` returns the parent class, properties with `flags` such as `["read", "write", "auto"]`, variables with defaults, and functions.
Each function carries `name`, `state` (when not default), `returnType`, `params` as `"name: Type"` strings, `native` and `global` flags when set, doc text, bytecode `calls`, and debug source `lines` when present.
The loose `Quest.pex` override is selected ahead of the archive copy. It has 68 functions; the archive copy has 60.

Find scripts with combined filters:

```json
{"extends": "Quest", "has_function": "OnPlayerLoadGame", "limit": 5}
```

Filters:
- `query`: script name substring.
- `extends`: direct and transitive subclasses. The reference install has 2,073 scripts that extend `Quest` through any chain.
- `has_function`: exact function or event name on the script, such as `OnInit` or `OnActivate`. 22 scripts define `OnPlayerLoadGame`.
- `has_property`: exact property name.
- `calls`: substring of a call target inside compiled bytecode. 261 scripts call `RegisterForSingleUpdate`.

Call targets come from `callmethod`, `callparent`, and `callstatic` instructions.
A method call is stored by function name, a parent call as `parent.Name`, and a static call as `Class.Function`.
Use `calls` and `extends` together to find scripts that call a function such as `SetObjectiveDisplayed` from a quest script.

### Source examples

```json
{"script": "Quest", "start_line": 1, "end_line": 12}
```

`skyrim_script_source` returns numbered lines with `totalLines` and `truncated`, bounded by `max_lines`, `max_chars`, and a 400-line cap.
Call it again with `start_line` set to `endLine + 1` to read more.

```json
{"pattern": "SetObjectiveDisplayed", "path_filter": "scripts", "limit": 3}
```

`skyrim_search_scripts` scans the indexed text in SQLite and returns each match with path, line number, and a trimmed line.
Plain text search is case-insensitive by default. Set `regex=true` for a Python regular expression or `case_sensitive=true` for exact case.
The example search took about 0.14 seconds.

Use the source tools together with the metadata tools.
`skyrim_script_info` tells you the signature and call list of a function.
`skyrim_script_source` reads the matching function body once you know its debug line range.

### Script limits

- Only Skyrim PEX 3.x big-endian files are decoded. Fallout 4 little-endian PEX files return a clear error.
- Only the first object of a PEX file goes into the metadata tables. Skyrim scripts normally have one object.
- PEX call targets record names, not receiver types or parameter values.
- Source text tools need loose `.psc` files under Data. Archives with compiled scripts alone still get full metadata tools.
- If an archive, loose script, or source file changes, the next background reconcile updates only that source.

## Reverse references

`skyrim_find_references(query, plugin=None, signature=None, limit=50)` finds records in the active load order that reference a target.
`query` accepts the same inputs as `skyrim_resolve`: a console RefID or FormID in hex, an exact EditorID, or `plugin:FormID`.
`signature` limits results to one referencing record type, for example `QUST`, `REFR`, or `WEAP`.

How the scan works:
1. Resolve the target to its defining plugin and object id.
2. For each active plugin that lists that plugin as a master or owns the object, build the exact 32-bit FormID encoding that plugin uses for the target.
3. Load the compact record-boundary file for each plugin from `cache/bounds/`. Each file stores, per record, the record start offset, payload start and end offsets, raw FormID, signature, and compressed flag. It is validated by the plugin file size and mtime in nanoseconds and a bounds cache version.
4. Search the whole plugin file with `mmap.find` in C for the 4-byte target pattern. Map each candidate offset to its record with `bisect` over the sorted payload starts, discard offsets outside a record payload, and deduplicate record hits.
5. Search compressed records separately by iterating bounds entries marked compressed and decompressing each payload with `zlib` before searching.
6. For each matching record, decode subrecords and, when the schema supports the record, named fields. Semantic hits report paths such as `Water` or `Water Type` where the field holds the exact FormID. Raw hits list subrecord signatures such as `VMAD`, `NAM2`, `WNAM`, or `NAME`.

Bounds cache:
- Background reconcile builds missing or stale bounds during the `bounds` phase after `plugins`. A full rebuild clears `cache/bounds/` and rebuilds every plugin file.
- If bounds are missing or stale when a scan runs, the scan builds and caches them lazily. If the plugin file is unreadable or corrupt, the scan falls back to the record-header walk and still reports the same warning format.
- Removed plugins have their bounds files pruned during the next reconcile.

Each result groups all plugin copies of one referencing record:

```json
{
  "target": {"refId": "0x0010CC8E", "signature": "WATR", "editorId": "DefaultWaterKatariahWorld"},
  "referencedBy": {
    "totalMatched": 2,
    "results": [
      {
        "refId": "0x000C350D",
        "signature": "WRLD",
        "editorId": "KatariahWorld",
        "winningPlugin": "unofficial skyrim special edition patch.esp",
        "hits": [
          {"plugin": "Skyrim.esm", "subrecords": ["NAM2"]},
          {"plugin": "unofficial skyrim special edition patch.esp", "fields": ["Water"], "subrecords": ["NAM2"]}
        ]
      },
      {
        "refId": "0x00106E56",
        "signature": "ACTI",
        "editorId": "Water2048KatariahWorld",
        "hits": [{"plugin": "Skyrim.esm", "fields": ["Water Type"], "subrecords": ["WNAM"]}]
      }
    ]
  }
}
```

Other verified examples:
- `skyrim_find_references("0x000EBEB5", signature="REFR")` returns only `FXNecroTendrilRingRef` with field `Base` and subrecord `NAME`.
- `skyrim_find_references("000EBEBF")` returns quest `DA09` with `VMAD` hits in `Skyrim.esm`, `Update.esm`, and the unofficial patch.

Performance and cache:
- With bounds, a cold uncached scan searches whole plugin files with chunked `mmap.find` calls and maps candidates with `bisect`. A warm repeat uses the `ref_cache` table and took about 1 to 3 ms.
- On the reference install, a cold uncached scan for a fresh target with bounds on a warm disk scanned 15 plugins and 1,250,214 records in about 3.2 seconds. Most of that time is `zlib` decompression of about 113,000 compressed records. A signature filter skips nonmatching compressed records.
- The first scan with missing bounds includes the one-time bounds build. Each bounds file is about 33 bytes per record; the 17 files for the reference install totaled 41,257,707 bytes (about 41 MB).
- Building all missing bounds during a reconcile with no other index changes took about 6.2 seconds on the reference install.
- Results are cached in the `ref_cache` table, keyed by target, signature filter, and a hash of plugin sizes, mtimes, load order, and master lists.
- The stored result list holds up to 3,000 referencing records before it reports a truncation.

Lock handling:
- Every Engine tool method acquires the engine lock internally. `server._call` does not add a second outer lock.
- `skyrim_find_references` resolves the target, checks the cache, and snapshots plugin rows under the lock. It releases the lock for bounds loading and raw file scanning, then re-acquires it for candidate verification, plugin handle access, SQLite reads and writes, and the cache write.
- A slow cold reverse-reference scan does not block other tool calls such as `skyrim_status` or `skyrim_script_source`. While a fresh scan ran for about 4.8 seconds, a concurrent `skyrim_script_source` call returned in under 1 ms. SQLite access stays under the engine lock because the store shares one connection.

Limits:
- The scanner covers active plugins in the load order. It does not scan inactive plugins or BSA contents.
- When the schema decoder rejects a record, the reply still lists raw subrecord signatures for every matching record.
- Very small object ids could rarely match raw bytes inside non-FormID binary arrays. Check `fields` and `subrecords` before you trust a raw-only hit.

## Indexing, cache, and speed

The index stores these SQLite tables:
- `plugins`: file path, size, mtime, kind, light flag, master list, record count, load index.
- `records`: one row per record with containing plugin, origin plugin, object id, raw FormID, signature, EditorID, base FormID, and model path.
- `archives` and `entries`: one row per archive and one row per entry with normalized path and uncompressed size.
- `object_cache`: decoded field JSON keyed by plugin, raw FormID, and plugin mtime.
- `nif_cache`: parsed NIF data keyed by asset path and archive mtime plus entry identity, or loose file mtime.
- `pex_sources`, `pex_scripts`, `pex_functions`, `pex_properties`, `pex_variables`: compiled Papyrus script metadata from archives and loose files.
- `psc_sources`: loose `.psc` source text with path, file name, size, and mtime for bounded reading and text search.
- `ref_cache`: cached reverse-reference scan results keyed by target identity, signature filter, and plugin stamp hash.

Cache files:
- `cache/bounds/`: one compact `.bounds` file per active plugin with record boundaries for reverse-reference scans. Each file is validated by plugin size, mtime in nanoseconds, and a bounds version.

`skyrim_status.index` reports counts and cache sizes:
- `plugins`, `records`, `archives`, and `entries`.
- `pexScripts`, `pexFunctions`, and `pscSources` from the Papyrus tables.
- `nifCache` and `refCache` from the cache tables.
- `dbPath` and `dbSizeMb`.
- `lastIndexedAt` as a UTC ISO timestamp when the `meta` table has `last_indexed_at`.

`skyrim_status` reports `loadOrderMode` and `loadOrder.mode`.
`loadOrder` also includes `source`, `active`, `light`, `missing`, `enabledInPluginsTxt`, optional `note`, and optional `warnings`.

Rebuild rules:
- Each plugin or archive is checked by size and mtime in nanoseconds. Unchanged files are skipped.
- A changed file replaces only its own rows inside one transaction.
- The first build for the reference install took about 110 seconds for 17 plugins, 1.25 million records, 30 archives, and 181 thousand entries. The database is about 279 MB after checkpoint.
- A typical incremental change reindexes one small development plugin in well under a second.
- Decoded record fields are cached in memory and in `object_cache`. A repeat `skyrim_fields` call returns in about 1 ms.
- Parsed NIF data is cached in memory and in `nif_cache`. A cold waterfall mesh took about 40 ms to extract and parse. A warm summary or query took under 1 ms.
- Compiled PEX metadata is stored in normalized tables during background indexing. `skyrim_script_info` took about 8 ms, and index-backed `skyrim_find_scripts` filters took 0.17 to 0.6 seconds.
- Loose `.psc` text is read once during background indexing with a 16-thread reader, then stored in `psc_sources`. Source reads and text searches take 1 to 150 ms after that.
- Index phases appear in `skyrim_status.indexing`: `plugins`, `bounds`, `archives`, `pex`, `psc`, then `done`. Tool replies include an `indexing` object while a build runs.
- Open plugin handles use an LRU limit of four. Resolve and search calls read SQLite only.
- The build runs in a background thread. `skyrim_configure` waits up to 20 seconds, then returns status. Tool replies include `indexing` while it runs.
- The server checks Data folder and list file stamps on calls, throttled to every two seconds, and starts an incremental rebuild on a change. The persisted `source_stamp` meta key lets a new process skip that reconcile when nothing changed.

## Scope and limits

- NIF geometry decoding covers `BSTriShape`, `BSDynamicTriShape`, `BSSubIndexTriShape`, `NiTriShape`, `BSLODTriShape`, and `NiTriShapeData`, including positions, UVs, normals, tangents, vertex colors, skin weights for modern shapes, and triangle indexes.
- The NIF reader does not decode `NiSkinPartition` skin streams, collision, particle systems, transform animation keys, or color interpolator keys. It skips those blocks by recorded size.
- NIF versions other than Skyrim 20.2.0.7 with stream 83 or 100 return a clear error.
- FaceGen meshes can carry extra bytes after the block table. The reader keeps those bytes in `trailingBytes` and still decodes the shader blocks.
- PEX metadata covers Skyrim 3.x scripts only. Call targets are stored as names, and only the first script object in a PEX file is indexed.
- Source reading and text search need loose `.psc` files under Data. They do not read source from archives.
- Archive index covers `.bsa` and `.ba2` files in the Data folder root.
- Loose files are checked directly on `skyrim_asset_resolve` and `skyrim_asset_extract`. Loose files are not part of the search index.
- Load order comes from text lists. It does not read MO2 profiles or Vortex state files directly.

## Development

```powershell
uv run pytest -q
uv run python tests/smoke_skyrim.py "C:\Games\Skyrim Special Edition"
uv run python scripts/audit_vanilla.py "C:\Games\Skyrim Special Edition"
uv run python scripts/audit_vanilla.py "C:\Games\Skyrim Special Edition" --json
```

The smoke script uses a temporary home folder when `SKYRIM_MODDING_MCP_HOME` is unset and leaves the real config untouched.
Set `SKYRIM_MODDING_MCP_HOME` to test the real home cache.

`scripts/audit_vanilla.py` scans every `.nif` and `.pex` entry in the Data archives plus loose files.
It fails on any parse error or incomplete decoded NIF block and exits with code 1.
FaceGen trailing bytes stay informational.
The reference install passed with 38,369 NIFs, 534,833 decoded blocks, 16,272 PEX files, and zero failures.
`--json` prints one machine-readable object. Desktop runs took about 54 to 270 seconds depending on disk cache state.

## License

MIT. See [LICENSE](LICENSE).

The server does not bundle Bethesda game assets. It reads your local game files only.
Key dependencies are `bethkit` (Apache-2.0) and `mcp` (MIT).
