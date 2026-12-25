# skyrim-modding-mcp

<!-- mcp-name: io.github.drLemis/skyrim-modding-mcp -->

[![Skyrim Modding MCP on mcprush](https://mcprush.com/badge/skyrim-modding-mcp/score.svg)](https://mcprush.com/to/skyrim-modding-mcp?ref=badge)

[![skyrim-modding-mcp MCP server – quality and maintenance score on Glama](https://glama.ai/mcp/servers/drLemis/skyrim-modding-mcp/badges/score.svg)](https://glama.ai/mcp/servers/drLemis/skyrim-modding-mcp)

An MCP server for Skyrim Special Edition mod development.

The MCP server name is `skyrim-modding`. Tool names use the `skyrim_` prefix and underscores, for example `skyrim_status`. Use the exact tool names from the tool list.
It answers questions from a local SQLite index and returns compact JSON, so agents do not parse binary plugin, archive, mesh, or script bytes in the conversation.

Coverage:
- Plugin records, FormIDs, EditorIDs, load order, reverse and forward references, override comparison, conflict search, and mod validation.
- VMAD scripts, properties, fragments, aliases, quest/dialogue/scene summaries, and script attachment search.
- Cell and worldspace placement, cell info, cell reference listing, and spatial nearest-reference search.
- BSA/BA2 archive entries, loose assets, model lookup, DDS texture info, and NIF texture usage.
- NIF meshes: materials, shaders, controllers, geometry bounds, scene graph, world bounds, skinning, collision, and raw vertices and triangles.
- Papyrus scripts: compiled PEX metadata, call graphs, bytecode disassembly, and loose PSC source text.
- Workspace-based authoring: plugins and records, VMAD, cells, worldspaces, references, doors, containers, leveled lists, NPCs, packages, dialogue, quests, scenes, landscape, navmesh, bulk edits, script compilation, and plugin installation/load order management.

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
| `skyrim_status` | Configured folders, `loadOrderMode`, load order source, `loadOrder.warnings`, index counts (`pexScripts`, `pexFunctions`, `pscSources`, `nifCache`, `refCache`, `lastIndexedAt`), `featureLevel`, `missingCaches`, and indexing progress. |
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
| `skyrim_nif_geometry` | Return geometry summaries or bounded raw mesh arrays for shapes in one `.nif`. Filter by `shape` substring or `block_index`. `include` accepts `positions` (`vertices`), `uvs`, `normals`, `tangents`, `colors`, `skin` (`bones`, `skinning`, `skinweights`), `triangles`, or `all`. Bounds results with `limit`, `max_vertices`, `max_triangles`, `max_bones`, `max_partitions`, and `max_chars`. |
| `skyrim_nif_scene` | Return the NIF node tree with local and world transforms, shape placements and world-space bounds, shader links, shadow flags, skinning bones and partitions, and a collision summary. |
| `skyrim_script_info` | Compiled Papyrus metadata for one script: parent, properties, variables, functions with params and flags, call targets, source line ranges. Optional `function` substring filter. |
| `skyrim_find_scripts` | Search compiled scripts by name substring, `extends` class (includes transitive subclasses), defined function, property name, or call target substring. |
| `skyrim_script_source` | Return bounded numbered lines from one loose `.psc` source file. |
| `skyrim_search_scripts` | Search loose `.psc` source text for a literal string or regular expression and return path, line, and matching line. |
| `skyrim_script_callers` | Find scripts and functions that call a target function or event, with optional parent class filter. |
| `skyrim_script_call_graph` | Return incoming and outgoing call edges with call counts for one script or function. |
| `skyrim_script_disassemble` | Return a bounded bytecode instruction listing for one function with opcodes, operands, literals, and source lines. |
| `skyrim_find_references` | Reverse lookup: find active plugin records that reference a target RefID, FormID, or EditorID, grouped by referencing record with field paths and raw subrecord signatures. Optional `signature` filter. |
| `skyrim_record_references` | Forward lookup: list every FormID target in one record from decoded fields, VMAD properties, fragments, and quest aliases. |
| `skyrim_compare_record` | Compare copies of one FormID across plugins and group added, removed, and changed field paths. |
| `skyrim_find_conflicts` | Find records overridden by multiple active plugins, with optional plugin and signature filters and change summaries. |
| `skyrim_validate_mod` | Validate one plugin for missing masters, unresolved FormIDs, and missing models, textures, and scripts. |
| `skyrim_vmad` | Decode VMAD scripts, properties, resolved FormID values, fragments, and quest aliases for one record. |
| `skyrim_find_script_attachments` | Search active records by attached script name, property name, or FormID property value. |
| `skyrim_quest_info` | Structured quest view with stages, objectives, aliases, scripts, fragments, conditions, and next-quest links. |
| `skyrim_dialogue_search` | Search dialogue topics and responses by text, EditorID, or FormID. |
| `skyrim_dialogue_info` | Return one dialogue topic with ordered responses, conditions, voice paths, scripts, and fragments. |
| `skyrim_scene_info` | Structured scene view with actors, phases, actions, conditions, scripts, and fragments. |
| `skyrim_where_is` | Return the cell, worldspace, grid, coordinates, base object, and source plugin for a reference or base object placements. |
| `skyrim_cell_info` | Report interior or exterior cell status, names, lighting, water, location, and grid. |
| `skyrim_cell_refs` | List placed references in one cell with signature, name, and base object filters. |
| `skyrim_nearest_refs` | Find placed references within a radius of a worldspace point or reference, sorted by distance. |
| `skyrim_find_by_model` | Find records by model path pattern, with optional plugin and signature filters. |
| `skyrim_texture_info` | Read a DDS texture from a loose file or archive and report dimensions, format, mip count, cubemap flag, and estimated VRAM. |
| `skyrim_find_asset_usage` | Map a model or texture path to the NIF assets and records that use it. |
| `skyrim_gamesetting` | Search GMST records by EditorID or value, with optional type and plugin filters. |
| `skyrim_plugin_create` | Create an empty workspace plugin. |
| `skyrim_plugin_install` | Copy a workspace plugin and its script bundle to Data with a backup. |
| `skyrim_plugin_enable` | Enable an installed plugin in managed load-order files. |
| `skyrim_plugin_disable` | Disable a plugin in managed load-order files. |
| `skyrim_edit_preview` | Preview an edit against the workspace plan state. |
| `skyrim_edit_apply` | Apply a pending workspace edit plan. |
| `skyrim_edit_discard` | Discard a pending workspace edit plan. |
| `skyrim_edit_history` | List workspace edit history and backups. |
| `skyrim_edit_undo` | Undo an applied edit from its backup. |
| `skyrim_record_override` | Copy an existing record from a source plugin into a target plugin. |
| `skyrim_record_delete` | Delete one record and prune empty groups. |
| `skyrim_record_edit` | Edit schema paths or raw subrecords in one record. |
| `skyrim_record_create` | Create a new record from a template or raw subrecords. |
| `skyrim_bulk_override` | Copy many records or conflict records in one plan. |
| `skyrim_resolve_conflicts` | Resolve conflicting overrides by choosing a source plugin. |
| `skyrim_merge_leveled_lists` | Merge leveled-list entries into a target list. |
| `skyrim_batch_edit` | Apply a list of record edits and deletes in one plan. |
| `skyrim_string_edit` | Edit localized plugin strings and string tables. |
| `skyrim_vmad_edit` | Edit VMAD scripts, properties, aliases, and fragments. |
| `skyrim_worldspace_create` | Create a new WRLD worldspace with grid groups. |
| `skyrim_cell_create` | Create a new interior or exterior CELL. |
| `skyrim_cell_override` | Override an existing exterior cell in a target plugin. |
| `skyrim_cell_clone` | Clone an interior cell with its references. |
| `skyrim_place_reference` | Place a REFR or ACHR in a cell with transforms and optional data. |
| `skyrim_door_create` | Create a DOOR base record from a template. |
| `skyrim_door_link` | Link paired load doors with reciprocal XTEL data. |
| `skyrim_container_create` | Create a CONT container from a template or raw data. |
| `skyrim_container_edit` | Edit container items, count, weight, flags, and fields. |
| `skyrim_leveled_list_create` | Create a LVLI leveled list from a template or raw data. |
| `skyrim_leveled_list_edit` | Edit leveled-list entries and fields. |
| `skyrim_npc_create` | Create an NPC from a template and optionally place it. |
| `skyrim_package_create` | Create a PACK AI package with schedules, targets, procedures, and conditions. |
| `skyrim_package_edit` | Edit an existing AI package. |
| `skyrim_package_link` | Link a package to one or more NPCs. |
| `skyrim_dialogue_create` | Create a DIAL topic with ordered INFO responses. |
| `skyrim_dialogue_edit` | Edit an existing dialogue topic and responses. |
| `skyrim_quest_create` | Create a QUST quest with stages, objectives, aliases, and VMAD. |
| `skyrim_quest_edit` | Edit an existing quest and its ordered data. |
| `skyrim_scene_create` | Create a SCEN scene with actors, phases, actions, and conditions. |
| `skyrim_scene_edit` | Edit an existing scene. |
| `skyrim_landscape_create` | Create LAND terrain data for a cell. |
| `skyrim_landscape_edit` | Edit existing landscape data. |
| `skyrim_navmesh_create` | Create NAVM navmesh data. |
| `skyrim_navmesh_edit` | Edit existing navmesh data. |
| `skyrim_script_create` | Create a validated Papyrus `.psc` source in the workspace bundle. |
| `skyrim_script_compile` | Compile a workspace `.psc` script to `.pex`. |
| `skyrim_script_inspect` | Inspect workspace script source and compiled bundle status. |

FormID input accepts `000EBEBF`, `0x0010CC8E`, `Skyrim.esm:0x0EBEBF`, or `FormID: 0xFE00083F`.
Pass `plugin="Skyrim.esm"` with a local object id such as `0x0EBEBF`.
`0xFF......` ids are runtime references and have no plugin record.
`0xFE......` ids select a light plugin by slot.

## Editing and authoring workflow

Authoring tools write to a workspace instead of modifying real Data directly. The default workspace is `~/.skyrim-modding-mcp/workspace`; set `SKYRIM_MODDING_MCP_HOME` to change the home folder. Plugin creation, record edits, VMAD edits, cell and reference authoring, NPC/dialogue/quest/scene authoring, landscape and navmesh tools, script bundle tools, and bulk edits all use this workspace.

Editing calls preview by default and write nothing until `apply=True`. A pending change is stored as a plan. Use `skyrim_edit_preview`, `skyrim_edit_apply`, `skyrim_edit_discard`, `skyrim_edit_history`, and `skyrim_edit_undo` to inspect, apply, discard, list, or undo plans. Each applied edit stores a backup in the workspace. New plugins use TES4 HEDR version 1.71 and canonical Skyrim top-level group order.

Installation is separate from editing. `skyrim_plugin_install` copies the workspace plugin and its `Scripts` bundle into the configured Data folder and creates a backup of replaced files. `skyrim_plugin_enable` and `skyrim_plugin_disable` update managed load-order files; Vortex-managed lists require `allow_managed=True`. `skyrim_validate_mod` checks the final plugin for missing masters, unresolved FormIDs, and missing assets.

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

Unknown blocks outside the decoded set are skipped by their recorded byte size.
Vanilla UV scroll comes from shader float controllers, not `NiTextureTransformController`.
The audit script checks every decoded block against its recorded byte size and reports totals for archived and loose NIFs.
Some community-edited loose meshes can carry a stale or garbage data size word. The parser trusts the descriptor-derived vertex and triangle size in that case when the block has room.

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
- `include` accepts `positions` or `vertices`, `uvs`, `normals`, `tangents`, `colors`, `skin` (adds `skinWeights`, `skinBones`, and partition data), `triangles`, or `all`.
- Vertex arrays exist only when `dataSize > 0` and the matching attribute flag is set. FaceGen files with `dataSize == 0` return `positions` from the dynamic tail. Their UV, normal, and skin streams live in `NiSkinPartition` and appear through the skin fields.
- Raw arrays stop at `max_vertices`, `max_triangles`, `max_bones`, and `max_partitions` with matching truncation flags. Shapes stop at `limit` and `max_chars` with `truncatedShapes`.
- Summary results use the `nif_cache` table under key prefix `nif:v3:` and include computed bounds. Raw geometry calls are not cached.

### Scene graph, skinning, and collision

`skyrim_nif_scene` returns the node tree, shape placements, and world-space bounds:

- `nodes` lists each node with `index`, `type`, optional `name`, `parent`, `depth`, `children`, `local` transform, and `world` transform. Transforms contain `translation`, `rotation` in NIF column-major order, and `scale`.
- `shapes` lists each geometry shape with its node placement, shape-local `bounds`, transformed `worldBounds`, `shader`, `shadowFlags`, optional `alphaProperty` and `geometryData` refs, and skin fields. Shapes without a shader keep explicit `shader: null` and `shadowFlags` with null values.
- Skinned shapes set `hasSkin: true` and include bone names and indices, skeleton root, dismember partitions, and bounded partition summaries. `max_bones` and `max_partitions` bound the output and set truncation flags.
- `collision` lists linked collision objects, bodies, and shapes with bounds and collision material names. It includes explicit `unsupported` and `missing` entries and omits raw hull vertex, triangle, index, and MOPP arrays.
- Scene results use a scene-specific `nif_cache` prefix so old summary cache rows cannot hide new fields.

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

`skyrim_script_info`, `skyrim_find_scripts`, `skyrim_script_callers`, and `skyrim_script_call_graph` read compiled `.pex` metadata from the index.
`skyrim_script_source` and `skyrim_search_scripts` read loose `.psc` source text that the server stores in SQLite.
`skyrim_script_disassemble` reads and parses the selected `.pex` on demand.

### Index coverage

- The index parses compiled `.pex` files from loose files and archives.
- It stores functions, properties, and variables for each compiled script.
- It indexes loose `.psc` source files from Data.
- Some community-compiled scripts use a little-endian object size. The reader accepts that variant.
- Build time and database growth depend on the number of scripts, sources, archives, and active plugins.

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
The loose `Quest.pex` override is selected ahead of the archive copy.

Find scripts with combined filters:

```json
{"extends": "Quest", "has_function": "OnPlayerLoadGame", "limit": 5}
```

Filters:
- `query`: script name substring.
- `extends`: direct and transitive subclasses, for example `Quest`.
- `has_function`: exact function or event name on the script, such as `OnInit` or `OnActivate`.
- `has_property`: exact property name.
- `calls`: substring of a call target inside compiled bytecode.
- Result counts depend on the active load order and installed mods.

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
Search time depends on the number of indexed source files and the query.

Use the source tools together with the metadata tools.
`skyrim_script_info` tells you the signature and call list of a function.
`skyrim_script_source` reads the matching function body once you know its debug line range.

### Call graph and disassembly

`skyrim_script_callers` finds scripts and functions that call a target function or event. It accepts `function`, `event`, or `parent` filters and returns caller script, state, function, and callee.

`skyrim_script_call_graph` returns incoming and outgoing edges with call counts for one `script` or `function`. Both tools use the indexed PEX metadata across loose files and archives.

`skyrim_script_disassemble` returns a bounded instruction listing for one function:

```json
{"script": "Quest", "function": "GetState", "max_instructions": 50}
```

Each instruction includes `index`, `opcode`, typed `operands`, `literals`, and debug source `line` when present. `state` selects a non-default state. `max_instructions` and `max_chars` bound the reply and set truncation metadata. Invalid script, function, or state names return close-match suggestions.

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
        "winningPlugin": "ExamplePatch.esp",
        "hits": [
          {"plugin": "Skyrim.esm", "subrecords": ["NAM2"]},
          {"plugin": "ExamplePatch.esp", "fields": ["Water"], "subrecords": ["NAM2"]}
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
- `skyrim_find_references("000EBEBF")` returns quest `DA09` with `VMAD` hits in `Skyrim.esm`, `Update.esm`, and an override plugin.

Performance and cache:
- With bounds, a cold uncached scan searches whole plugin files with chunked `mmap.find` calls and maps candidates with `bisect`. A warm repeat uses the `ref_cache` table and returns from SQLite.
- Cold scan time depends on active plugin count, record count, compressed record count, and disk cache state. A signature filter skips nonmatching compressed records.
- The first scan with missing bounds includes the one-time bounds build. Each bounds file takes about 33 bytes per record, so total size scales with the active plugin record count.
- Building missing bounds during a reconcile also scales with the size of the active plugins.
- Results are cached in the `ref_cache` table, keyed by target, signature filter, and a hash of plugin sizes, mtimes, load order, and master lists.
- The stored result list holds up to 3,000 referencing records before it reports a truncation.

Lock handling:
- Every Engine tool method acquires the engine lock internally. `server._call` does not add a second outer lock.
- `skyrim_find_references` resolves the target, checks the cache, and snapshots plugin rows under the lock. It releases the lock for bounds loading and raw file scanning, then re-acquires it for candidate verification, plugin handle access, SQLite reads and writes, and the cache write.
- A slow cold reverse-reference scan does not block other tool calls such as `skyrim_status` or `skyrim_script_source`. SQLite access stays under the engine lock because the store shares one connection.

Limits:
- The scanner covers active plugins in the load order. It does not scan inactive plugins or BSA contents.
- When the schema decoder rejects a record, the reply still lists raw subrecord signatures for every matching record.
- Very small object ids could rarely match raw bytes inside non-FormID binary arrays. Check `fields` and `subrecords` before you trust a raw-only hit.

## VMAD, quests, dialogue, and scenes

`skyrim_vmad(query, plugin=None)` decodes a record VMAD directly from plugin bytes. It accepts an exact EditorID or FormID and does not depend on generic schema decoding. It returns attached scripts, property names and types, scalar and array values, and resolved FormID property values with target identity and source plugin.

The decoder also returns fragment and alias data:

- Quest records return stage fragments, alias bindings, and an empty `objectiveFragments` list.
- Dialogue responses return response fragments and an empty `topicFragments` list.
- Scenes return scene and phase fragments and an empty `actionFragments` list.
- Each fragment includes `kind`, `index`, `scriptName`, and `fragmentName`. Aliases include their object, version, format, and scripts.

Skyrim VMAD has no objective, topic, or scene-action fragment table. Those output sections remain explicit empty lists for a stable shape.

`skyrim_find_script_attachments(script=None, property_name=None, formid=None, plugin=None, limit=25)` searches active winning records by attached script name, property name, or FormID property value. It groups matches by record and caches parsed VMAD data in memory until a plugin or the load order changes.

Structured record views:

- `skyrim_quest_info(query, plugin=None)` returns stages with log entries and completion flags, objectives, aliases, scripts, fragments, conditions, and next-quest links.
- `skyrim_dialogue_search(query, plugin=None, limit=25)` searches topics and responses by text, EditorID, or FormID.
- `skyrim_dialogue_info(query, plugin=None)` returns one topic with ordered responses, conditions, voice paths, scripts, and fragments.
- `skyrim_scene_info(query, plugin=None)` returns actors, phases, actions, conditions, scripts, and fragments in order.

Unknown sections appear as explicit empty lists instead of omitted keys.

## Forward references, diffs, and validation

`skyrim_record_references(query, plugin=None)` returns every FormID target in one record. Each entry includes `fieldPath`, raw and normalized FormID, source plugin, status, target signature, EditorID, name, and winning plugin. The scan covers schema-decoded fields, VMAD properties, VMAD object arrays, quest alias objects, and alias script properties. Unresolved targets keep `rawFormId` with `status: "unresolved"`.

`skyrim_compare_record(query, plugins, plugin=None, reference_plugin=None)` compares copies of one FormID across plugins. It groups `added`, `removed`, and `changed` field paths, shows values from each plugin, and identifies the winning plugin under the active load order.

`skyrim_find_conflicts(plugin=None, signature=None, limit=25)` lists records overridden by multiple active plugins. Each conflict includes record identity, ordered overriding plugins, the winning plugin, and a bounded change summary from `skyrim_compare_record`.

`skyrim_validate_mod(plugin, limit=100)` checks one active plugin for missing masters, unresolved FormIDs, and missing models, textures, and scripts. Loose files win over archive entries. Each finding includes `severity`, `kind`, record identity, `fieldPath`, and `assetPath` when present. The reply includes counts by severity and kind and reports truncation.

## Cells and spatial lookup

`skyrim_where_is(query, plugin=None, kind=None, limit=50)` maps a placed reference to its cell, worldspace, exterior grid, coordinates, base object, and source plugin. A query that resolves to REFR or ACHR returns one placement. Any other record is treated as a base object and returns its placements. Pass `kind="reference"` or `kind="base"` to force one interpretation.

`skyrim_cell_info(query, plugin=None)` reports interior or exterior status, names, flags, worldspace, grid, lighting, water, and location. `skyrim_cell_refs(query, plugin=None, signature=None, name=None, base=None, base_object=None, limit=100)` lists placed references with RefID, base object, signature, position, and rotation.

`skyrim_nearest_refs(ref=None, worldspace=None, x=None, y=None, z=None, plugin=None, radius=1024, limit=25)` finds placed references around a source reference or a worldspace point. Results sort by distance and include RefID, base object, signature, cell, and coordinates. The source reference is excluded. `limit` caps at 200.

These tools use the optional `cell_placements` feature cache. The server builds it lazily on the first query and reuses it until plugin files or the load order change.

## Assets and textures

`skyrim_find_by_model(pattern, plugin=None, signature=None, limit=50)` searches indexed records by model path substring or wildcard. It returns record identity, model path, `modelAssetPath`, winning plugin, and loose or archive asset source.

`skyrim_texture_info(path, archive=None)` reads a Data-relative DDS path from a loose file or archive entry. It reports width, height, format, mip count, cubemap flag, faces, array size, and estimated VRAM. It handles common legacy formats and DX10 headers. Loose files win unless `archive` names one archive.

`skyrim_find_asset_usage(query, limit=50)` maps a `.nif` model path or `.dds` texture path to NIF assets and records. Model queries return one NIF group. Texture queries list NIF assets that reference the texture, grouped by NIF path, then list records that use each NIF. Results show loose or archive source and source plugin. The optional `nif_texture_usage` feature cache builds lazily on the first texture query. Its cold build parses indexed model NIFs, so build time depends on model count and archive state.

## Game settings and lookup suggestions

`skyrim_gamesetting(query=None, plugin=None, type=None, limit=25)` searches GMST records by EditorID or value. It returns each match with EditorID, value, type, and plugin. `type` filters by value type and `plugin` filters by source plugin.

Lookup tools return up to five close matches on a miss. Suggestions appear in the error reply or `suggestions` field without changing the result shape of a successful lookup.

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
- `index_features`: feature cache state and version rows. The `meta` table also stores `index_feature_level`.
- `cell_placements`, `cell_definitions`, and `cell_cache_meta`: optional cell placement cache used by `skyrim_where_is` and `skyrim_nearest_refs`.
- `asset_usage_nif_textures`: optional NIF-to-texture mapping used by `skyrim_find_asset_usage`.

Cache files:
- `cache/bounds/`: one compact `.bounds` file per active plugin with record boundaries for reverse-reference scans. Each file is validated by plugin size, mtime in nanoseconds, and a bounds version.

`skyrim_status.index` reports counts and cache sizes:
- `plugins`, `records`, `archives`, and `entries`.
- `pexScripts`, `pexFunctions`, and `pscSources` from the Papyrus tables.
- `nifCache` and `refCache` from the cache tables.
- `featureLevel` and `missingCaches` for optional feature caches.
- `dbPath` and `dbSizeMb`.
- `lastIndexedAt` as a UTC ISO timestamp when the `meta` table has `last_indexed_at`.

`skyrim_status` reports `loadOrderMode` and `loadOrder.mode`.
`loadOrder` also includes `source`, `active`, `light`, `missing`, `enabledInPluginsTxt`, optional `note`, and optional `warnings`.

Rebuild rules:
- Each plugin or archive is checked by size and mtime in nanoseconds. Unchanged files are skipped.
- A changed file replaces only its own rows inside one transaction.
- A 0.1.0 index opens at schema version 1 without a full rebuild. The server adds the feature state table and marks the index at feature level 2.
- Optional feature caches build lazily when a tool needs them. `skyrim_status.index.missingCaches` lists caches that are absent or incomplete. A full rebuild clears feature cache state.
- The first build time and database size depend on the number of active plugins, records, archives, entries, loose scripts, and feature caches. Later starts reuse the cache unless files change.
- A typical incremental change reindexes one small development plugin.
- Decoded record fields are cached in memory and in `object_cache`. Repeat `skyrim_fields` calls return from cache.
- Parsed NIF data is cached in memory and in `nif_cache`. Repeat summaries and queries return from cache. Raw geometry calls parse the file again.
- Compiled PEX metadata is stored in normalized tables during background indexing. `skyrim_script_info` reads SQLite directly.
- Loose `.psc` text is read once during background indexing with a 16-thread reader, then stored in `psc_sources`. Source reads and text searches read SQLite after that.
- Index phases appear in `skyrim_status.indexing`: `plugins`, `bounds`, `archives`, `pex`, `psc`, then `done`. Tool replies include an `indexing` object while a build runs.
- Open plugin handles use an LRU limit of four. Resolve and search calls read SQLite only.
- The build runs in a background thread. `skyrim_configure` waits up to 20 seconds, then returns status. Tool replies include `indexing` while it runs.
- The server checks Data folder and list file stamps on calls, throttled to every two seconds, and starts an incremental rebuild on a change. The persisted `source_stamp` meta key lets a new process skip that reconcile when nothing changed.

## Scope and limits

- NIF geometry decoding covers `BSTriShape`, `BSDynamicTriShape`, `BSSubIndexTriShape`, `NiTriShape`, `BSLODTriShape`, and `NiTriShapeData`, including positions, UVs, normals, tangents, vertex colors, skin weights, and triangle indexes.
- NIF scene decoding covers node transforms, skin instances, skin data, skin partitions, collision objects, collision bodies, and common collision shapes. It omits raw collision hull vertex, triangle, index, and MOPP arrays.
- The NIF reader skips unsupported blocks, particle systems, transform animation keys, and color interpolator keys by recorded size.
- NIF versions other than Skyrim 20.2.0.7 with stream 83 or 100 return a clear error.
- FaceGen meshes can carry extra bytes after the block table. The reader keeps those bytes in `trailingBytes` and still decodes the shader blocks.
- PEX metadata covers Skyrim 3.x scripts only. Call targets are stored as names, and only the first script object in a PEX file is indexed.
- Source reading and text search need loose `.psc` files under Data. They do not read source from archives.
- VMAD decoding covers scripts, properties, quest aliases, and the fragment tables that Skyrim stores for QUST, INFO, SCEN, PACK, and PERK records. Skyrim has no objective, topic, or scene-action fragment table.
- Cell placement caches cover active plugins in the load order. Exterior cells use worldspace grid coordinates.
- Validation checks active plugins and indexed assets. It does not run the game or verify runtime behavior.
- Archive index covers `.bsa` and `.ba2` files in the Data folder root.
- Loose files are checked directly on `skyrim_asset_resolve`, `skyrim_asset_extract`, `skyrim_texture_info`, and model queries. Loose files are not part of the archive entry search index.
- Load order comes from text lists. It does not read MO2 profiles or Vortex state files directly.

## Development

```powershell
uv run pytest -q
uv run python tests/smoke_skyrim.py "C:\Games\Skyrim Special Edition"
uv run python scripts/audit_vanilla.py "C:\Games\Skyrim Special Edition"
uv run python scripts/audit_vanilla.py "C:\Games\Skyrim Special Edition" --json
uv run python scripts/audit_vanilla.py "C:\Games\Skyrim Special Edition" --deep-geometry
```

The smoke script uses a temporary home folder when `SKYRIM_MODDING_MCP_HOME` is unset and leaves the real config untouched.
Set `SKYRIM_MODDING_MCP_HOME` to test the real home cache.

`scripts/audit_vanilla.py` scans every `.nif` and `.pex` entry in the Data archives plus loose files.
It fails on any parse error or incomplete decoded NIF block and exits with code 1.
FaceGen trailing bytes stay informational.
The audit script exits with code 0 when every decoded NIF block and PEX file parses cleanly. Counts depend on installed plugins, archives, loose files, and mods.
`--json` prints one machine-readable object. Run time depends on archive count, NIF count, and disk cache state. `--deep-geometry` also walks geometry vertices and triangles and reports geometry coverage.

## License

MIT. See [LICENSE](LICENSE).

The server does not bundle Bethesda game assets. It reads your local game files only.
Key dependencies are `bethkit` (Apache-2.0) and `mcp` (MIT).
