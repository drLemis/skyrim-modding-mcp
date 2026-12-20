# Changelog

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
