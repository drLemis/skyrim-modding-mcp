# skyrim-object-mcp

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
uv run skyrim-object-mcp
```

The server uses MCP over stdio.
Register it in `opencode.jsonc` under `mcp`:

```jsonc
"skyrim-objects": {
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

   The server saves the path to `~/.skyrim-object-mcp/config.json` for later sessions.
3. If `indexing.running` is true, wait and call `skyrim_status` again. Lookups work against indexed data while the build runs.

Discovery order on a new machine:
- Environment variables `SKYRIM_GAME_DIR` or `SKYRIM_DATA_DIR`.
- Saved config file.
- Steam registry and `libraryfolders.vdf` entries.
- Common Steam folders.

`plugins.txt` and `loadorder.txt` are found in `%LOCALAPPDATA%\Skyrim Special Edition\` or the Data folder.
Pass `plugins_txt` or `loadorder_txt` to `skyrim_configure` to override them. Pass `""` to clear an override.

Home folder defaults to `~/.skyrim-object-mcp`. Set `SKYRIM_OBJECT_MCP_HOME` to change it.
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

## Indexing, cache, and speed

The index stores these SQLite tables:
- `plugins`: file path, size, mtime, kind, light flag, master list, record count, load index.
- `records`: one row per record with containing plugin, origin plugin, object id, raw FormID, signature, EditorID, base FormID, and model path.
- `archives` and `entries`: one row per archive and one row per entry with normalized path and uncompressed size.
- `object_cache`: decoded field JSON keyed by plugin, raw FormID, and plugin mtime.

Rebuild rules:
- Each plugin or archive is checked by size and mtime in nanoseconds. Unchanged files are skipped.
- A changed file replaces only its own rows inside one transaction.
- The first build for the reference install took about 110 seconds for 17 plugins, 1.25 million records, 30 archives, and 181 thousand entries. The database is about 223 MB after checkpoint.
- A typical incremental change reindexes one small development plugin in well under a second.
- Decoded record fields are cached in memory and in `object_cache`. A repeat `skyrim_fields` call returns in about 1 ms.
- Open plugin handles use an LRU limit of four. Resolve and search calls read SQLite only.
- The build runs in a background thread. `skyrim_configure` waits up to 20 seconds, then returns status. Tool replies include `indexing` while it runs.
- The server checks Data folder and list file stamps on calls, throttled to every two seconds, and starts an incremental rebuild on a change.

## Scope and limits

- This version decodes plugin records and archive indexes. It does not parse NIF meshes yet. Values stored inside a NIF, such as a texture transform controller, need a later NIF query layer. Use `skyrim_asset_extract` to get the mesh file.
- Archive index covers `.bsa` and `.ba2` files in the Data folder root.
- Loose files are checked directly on `skyrim_asset_resolve` and `skyrim_asset_extract`. Loose files are not part of the search index.
- Load order comes from text lists. It does not read MO2 profiles or Vortex state files directly.

## Development

```powershell
uv run pytest -q
uv run python tests/smoke_skyrim.py "C:\Games\Skyrim Special Edition"
```

The smoke script uses a temporary home folder when `SKYRIM_OBJECT_MCP_HOME` is unset and leaves the real config untouched.
Set `SKYRIM_OBJECT_MCP_HOME` to test the real home cache.
