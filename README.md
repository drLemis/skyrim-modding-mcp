# skyrim-modding-mcp

An MCP server that answers Skyrim Special Edition object-data questions from a local SQLite index.
It resolves console RefIDs, decodes named plugin record fields, and finds or extracts BSA entries by path.
It returns compact JSON. It never puts archive or plugin bytes into the agent context.

## Why

A raw workflow reads binary files in the conversation on every request.
The agent parses bytes, rebuilds structures, and spends tokens on fields it does not need.
This server parses each plugin and archive once, stores an index on disk, and keeps decoded records in a cache.
Agent calls become small indexed lookups.

## Requirements

- Python 3.11 or newer, run through `uv`.
- `bethkit` provides native wheels for Windows x64 and Linux x86-64.
- A Skyrim Special Edition install folder, for example `C:\Games\Skyrim Special Edition`.

## Run

```powershell
cd skyrim-modding-mcp
uv sync
uv run skyrim-modding-mcp
```

The server uses MCP over stdio.
Register it in `opencode.jsonc` under `mcp`:

```jsonc
"skyrim-modding": {
  "type": "local",
  "command": [
    "skyrim-modding-mcp.exe"
  ],
  "enabled": true
}
```

The entry is already added to `opencode.jsonc`.

## First use and configuration

1. Call `skyrim_status`. It reports the configured folders and whether indexing is complete.
2. When the install path is wrong or missing, call `skyrim_configure` with the game folder or Data folder:

   ```json
   {"game_dir": "C:\\Games\\Skyrim Special Edition"}
   ```

   The server saves the path to `~/.skyrim-modding-mcp/config.json` for later sessions.
3. If `indexing.running` is true, wait and call `skyrim_status` again. Lookups work against indexed data while the build runs.

Discovery order on a new machine:
- Environment variables `SKYRIM_GAME_DIR` or `SKYRIM_DATA_DIR`.
- Saved config file.
- Steam registry and `libraryfolders.vdf` entries.
- Common Steam folders.

`plugins.txt` and `loadorder.txt` are found in `%LOCALAPPDATA%\Skyrim Special Edition\` or the Data folder.
Pass `plugins_txt` or `loadorder_txt` to `skyrim_configure` to override them. Pass `""` to clear an override.

Home folder defaults to `~/.skyrim-modding-mcp`. Set `SKYRIM_MODDING_MCP_HOME` to change it.
The cache lives in `cache/index.sqlite3`. Extracted archive entries go to `cache/extracted/`.

## Load order rules

- With `loadorder.txt`, its sequence is the active order. Enabled entries from `plugins.txt` that are absent from it are appended.
- With only `plugins.txt`, enabled entries follow every `.esm` in Data. The official masters load first.
- With neither file, the server scans Data: `.esm` first, then other plugins by name.
- Files listed in a plugin list but missing from Data go to `loadOrder.missing`.

The server does not read MO2 mod folders. Point `data_dir` at the folder that holds the deployed plugins and archives, or extend the current Data scan later.

## Tools

| Tool | Purpose |
|---|---|
| `skyrim_status` | Configured folders, load order source, index counts, indexing progress. |
| `skyrim_configure` | Set and save `game_dir`, `data_dir`, `plugins_txt`, `loadorder_txt`. `full_rebuild=true` rereads all files. |
| `skyrim_load_order` | Active plugins with load index, light flag, and record count. |
| `skyrim_resolve` | One RefID, FormID, or exact EditorID to identity, winning plugin, base object, and model path. |
| `skyrim_batch_resolve` | Up to 100 lookups in one call. |
| `skyrim_fields` | Schema-decoded named fields for one record. Filter by field-name substrings with `fields=[...]` or `contains=...`. |
| `skyrim_find_records` | Search by EditorID substring, four-letter signature, or plugin name. |
| `skyrim_find_assets` | Search BSA entries by path substring or glob. |
| `skyrim_asset_resolve` | Report loose file and archive matches for an asset path. |
| `skyrim_asset_extract` | Extract one archive entry to a file and return its path. |
| `skyrim_nif_summary` | Summarize one `.nif` mesh: format, block counts, controllers with target and key hints, shader materials with UV scale and textures. |
| `skyrim_nif_query` | Return decoded mesh blocks with references resolved and animation keys inlined. `block_type` accepts an exact type, `controllers`, `shaders`, or is omitted for all decoded blocks. |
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
    "model": "Effects\\FXNecroTendrilRing.nif"
  },
  "model": "Effects\\FXNecroTendrilRing.nif"
}
```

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

Work with archive assets:

```json
{"pattern": "*waterfall*.nif", "limit": 5}
```

```json
{"path": "meshes/actors/character/character assets/skeleton.nif"}
```

`skyrim_asset_extract` returns a file path such as `cache/extracted/Skyrim - Meshes0/meshes/...`.
Read that file with a normal file tool. File bytes never cross the MCP boundary.

## NIF meshes

`skyrim_nif_summary` and `skyrim_nif_query` read a `.nif` asset directly from a loose file or an archive entry.
Pass the model path from `skyrim_resolve` or `skyrim_fields`, for example `Effects\FXNecroTendrilRing.nif`.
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

Unknown blocks such as geometry, skin, collision, and particle data are skipped by their recorded byte size.
Vanilla UV scroll comes from shader float controllers, not `NiTextureTransformController`.
In all 26,337 NIF files of the reference install, every decoded block consumed its full block size.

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
3. Walk the plugin container record by record with a small pure-Python reader. Group headers and record headers come from `struct`. Each record payload is searched with `mmap.find`. Compressed records are decompressed with `zlib` first.
4. For each matching record, decode subrecords and, when the schema supports the record, named fields. Semantic hits report paths such as `Water` or `Water Type` where the field holds the exact FormID. Raw hits list subrecord signatures such as `VMAD`, `NAM2`, `WNAM`, or `NAME`.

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
- A cold scan walks about 1.25 million records. It took 5 to 10 seconds on the reference machine, depending on file cache state.
- Results are cached in the `ref_cache` table, keyed by target, signature filter, and a hash of plugin sizes, mtimes, load order, and master lists. A warm repeat took about 2 ms.
- The stored result list holds up to 3,000 referencing records before it reports a truncation.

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

Rebuild rules:
- Each plugin or archive is checked by size and mtime in nanoseconds. Unchanged files are skipped.
- A changed file replaces only its own rows inside one transaction.
- The first build for the reference install took about 110 seconds for 17 plugins, 1.25 million records, 30 archives, and 181 thousand entries. The database is about 223 MB after checkpoint.
- A typical incremental change reindexes one small development plugin in well under a second.
- Decoded record fields are cached in memory and in `object_cache`. A repeat `skyrim_fields` call returns in about 1 ms.
- Parsed NIF data is cached in memory and in `nif_cache`. A cold waterfall mesh took about 40 ms to extract and parse. A warm summary or query took under 1 ms.
- Compiled PEX metadata is stored in normalized tables during background indexing. `skyrim_script_info` took about 8 ms, and index-backed `skyrim_find_scripts` filters took 0.17 to 0.6 seconds.
- Loose `.psc` text is read once during background indexing with a 16-thread reader, then stored in `psc_sources`. Source reads and text searches take 1 to 150 ms after that.
- Index phases appear in `skyrim_status.indexing`: `plugins`, `archives`, `pex`, `psc`, then `done`. Tool replies include an `indexing` object while a build runs.
- Open plugin handles use an LRU limit of four. Resolve and search calls read SQLite only.
- The build runs in a background thread. `skyrim_configure` waits up to 20 seconds, then returns status. Tool replies include `indexing` while it runs.
- The server checks Data folder and list file stamps on calls, throttled to every two seconds, and starts an incremental rebuild on a change.

## Scope and limits

- NIF decoding covers material and animation-controller blocks listed above. Geometry vertices, transforms, skinning, collision, particles, transform animation keys, and color interpolator keys are not decoded. The reader skips them by block size.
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
```

The smoke script uses a temporary home folder when `SKYRIM_MODDING_MCP_HOME` is unset and leaves the real config untouched.
Set `SKYRIM_MODDING_MCP_HOME` to test the real home cache.
