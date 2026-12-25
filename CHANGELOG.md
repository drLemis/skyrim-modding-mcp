# Changelog

## 0.3.0 - 2026-12-25

Adds a workspace-based mod authoring toolset, script compilation, install/load-order integration, and real-game fixes validated with a Riverwood test mod.

- Workspace plans with preview/apply/discard/history/undo, backups, stale-file checks, and `apply=True` writes.
- Plugin creation, plugin install with script bundle copying, and plugin enable/disable for managed load-order files.
- Record override, delete, schema/raw field edit, creation from templates or raw subrecords, FormID allocation, symbolic references, localized string editing, and raw subrecord edits.
- Bulk override, conflict resolution, leveled-list merge, and batch edit tools.
- VMAD editing for scripts, properties, aliases, and fragments.
- Worldspace creation, interior/exterior cell creation, exterior cell override, interior cell cloning, reference placement, and load door creation and linking.
- Container and leveled-list creation/editing with template support, including NPC inventory and level support.
- NPC creation and placement, AI package creation/editing/linking, dialogue topic and response authoring, quest authoring, and scene authoring.
- Landscape and navmesh authoring.
- Papyrus script source creation, compilation, workspace bundle inspection, and install integration.
- Fixes for 32-byte REFR XTEL payloads, VMAD schema-position insertion, non-localized template cloning, TES4 HEDR version 1.71, canonical top-level record group order so in-plugin base records resolve during load, and interior cell cloning of vanilla Hall of the Dead cells.
- Full test suite and real-data Riverwood test scenario pass, including NPC dialogue, quest script update, and hostility transition when taking the tomato.

## 0.2.0 - 2026-12-20

Adds mod development workflows across plugins, VMAD, cells, NIF scenes, assets, and Papyrus scripts.

- VMAD decoder with attached scripts, properties, resolved FormID values, quest/dialogue/scene fragments, and quest aliases.
- `skyrim_find_script_attachments`, `skyrim_quest_info`, `skyrim_dialogue_search`, `skyrim_dialogue_info`, and `skyrim_scene_info`.
- Cell placement cache with `skyrim_where_is`, `skyrim_cell_info`, `skyrim_cell_refs`, and `skyrim_nearest_refs`.
- Forward references with `skyrim_record_references`, override comparison with `skyrim_compare_record`, conflict search with `skyrim_find_conflicts`, and plugin validation with `skyrim_validate_mod`.
- NIF scene graph with node transforms, world-space bounds, shader and shadow data, skinning bones and partitions, and collision summaries through `skyrim_nif_scene` and extended `skyrim_nif_geometry`.
- Model lookup with `skyrim_find_by_model`, DDS header and VRAM info with `skyrim_texture_info`, and NIF texture usage graph with `skyrim_find_asset_usage`.
- Script caller lookup, call graph edges, and bounded bytecode disassembly with `skyrim_script_callers`, `skyrim_script_call_graph`, and `skyrim_script_disassemble`.
- GMST search with `skyrim_gamesetting`, close-match suggestions on lookup misses, and `--deep-geometry` for the vanilla audit script.
- Optional index feature caches with an upgrade guard. Existing 0.1.0 indexes open without a full rebuild, and status reports `featureLevel` and `missingCaches`.

## 0.1.0 - 2026-12-20

Initial release.

- Plugin and archive index with incremental SQLite cache, load-order modes, and ambiguity warnings.
- Record lookup by RefID, FormID, or EditorID, with schema-decoded fields and raw subrecord fallback.
- Asset lookup and extraction from loose files and BSA/BA2 archives, with model path alias handling.
- NIF material, shader, controller, and geometry decoding, plus bounded raw geometry arrays.
- Papyrus compiled PEX metadata index and loose PSC source search.
- Reverse reference lookup with record-boundary caches.
- Vanilla NIF and PEX audit script.
