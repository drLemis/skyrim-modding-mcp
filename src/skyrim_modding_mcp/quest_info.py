"""Structured summary view for one Skyrim quest (QUST) record.

The helper combines schema-decoded quest fields with the VMAD decoder output.
It returns compact JSON-ready sections for quest stages, objectives, aliases,
attached scripts, fragments, conditions, and next-quest links. Every section is
always present, with empty lists or null values when the record has no data.
"""

from __future__ import annotations

import enum
import json
import math
from pathlib import Path
from typing import Any

from .engine import EngineError
from .ids import hex24, hex32, origin_of_raw


def _round_float(value: float) -> float | str:
    if math.isnan(value) or math.isinf(value):
        return str(value)
    return round(value, 6)


def _human_name(name: str | None) -> str | None:
    if not name:
        return None
    return name.replace("_", " ").title()


def _flags_dict(value: Any) -> dict[str, Any]:
    """Convert a schema flag value into a compact raw/name dictionary."""
    if value is None:
        return {"raw": 0, "flags": []}
    if hasattr(value, "active_names") and hasattr(value, "raw_value"):
        return {
            "raw": int(value.raw_value),
            "flags": [str(name) for name in value.active_names],
        }
    if isinstance(value, enum.Flag):
        raw = int(value)
        names: list[str] = []
        for member in type(value):
            try:
                bit = int(member)
            except (TypeError, ValueError):
                continue
            if bit and raw & bit == bit:
                label = _human_name(str(member.name))
                if label and label not in names:
                    names.append(label)
        return {"raw": raw, "flags": names}
    if isinstance(value, enum.Enum):
        return {"raw": int(value.value), "flags": [_human_name(str(value.name)) or ""]}
    if isinstance(value, int) and not isinstance(value, bool):
        return {"raw": value, "flags": []}
    return {"raw": 0, "flags": []}


def _enum_dict(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, enum.Enum):
        raw = value.value
        if not isinstance(raw, int) or isinstance(raw, bool):
            try:
                raw = int(value)
            except (TypeError, ValueError):
                raw = _json_value(raw)
        return {"value": raw, "name": _human_name(str(value.name))}
    if isinstance(value, int) and not isinstance(value, bool):
        return {"value": value, "name": None}
    return {"value": _json_value(value), "name": None}


def _raw_form_id(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value & 0xFFFFFFFF
    raw = getattr(value, "raw", None)
    if isinstance(raw, int):
        return raw
    if isinstance(value, dict):
        raw = value.get("raw")
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
    return None


def _is_form_id(value: Any) -> bool:
    return (
        hasattr(value, "raw")
        and isinstance(getattr(value, "raw", None), int)
        and (
            hasattr(value, "allowed_signatures")
            or hasattr(value, "allowed_sigs")
        )
    )


def _json_value(
    value: Any,
    resolve_form: Any = None,
    depth: int = 0,
) -> Any:
    """Convert a typed schema value into compact JSON-ready data."""
    if depth > 14:
        return "<max depth>"
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, enum.Flag):
        return _flags_dict(value)
    if isinstance(value, enum.Enum):
        return _enum_dict(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return _round_float(value)
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    if hasattr(value, "active_names") and hasattr(value, "raw_value"):
        return _flags_dict(value)
    if _is_form_id(value):
        raw = int(getattr(value, "raw"))
        if raw and resolve_form is not None:
            resolved = resolve_form(raw)
            if resolved is not None:
                return resolved
        return hex32(raw)
    if isinstance(value, (list, tuple)):
        return [_json_value(item, resolve_form, depth + 1) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _json_value(item, resolve_form, depth + 1)
            for key, item in value.items()
        }
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return _json_value(model_dump(), resolve_form, depth + 1)
        except Exception:
            pass
    return str(value)


def _condition_entry(condition: Any, resolve_form: Any) -> dict[str, Any]:
    ctda = getattr(condition, "ctda", None)
    if ctda is None:
        return {"value": _json_value(condition, resolve_form)}
    entry: dict[str, Any] = {
        "type": _json_value(getattr(ctda, "type", None), resolve_form),
        "comparisonValue": _json_value(
            getattr(ctda, "comparison_value", None), resolve_form
        ),
        "function": _json_value(getattr(ctda, "function", None), resolve_form),
        "parameter1": _json_value(getattr(ctda, "parameter_1", None), resolve_form),
        "parameter2": _json_value(getattr(ctda, "parameter_2", None), resolve_form),
        "parameter3": _json_value(getattr(ctda, "parameter_3", None), resolve_form),
        "runOn": _enum_dict(getattr(ctda, "run_on", None)),
        "reference": _json_value(getattr(ctda, "reference", None), resolve_form),
    }
    extra_1 = getattr(condition, "parameter_1", None)
    extra_2 = getattr(condition, "parameter_2", None)
    if extra_1 is not None:
        entry["parameter1Text"] = _json_value(extra_1, resolve_form)
    if extra_2 is not None:
        entry["parameter2Text"] = _json_value(extra_2, resolve_form)
    return entry


def _condition_list(conditions: Any, resolve_form: Any) -> list[dict[str, Any]]:
    if not conditions:
        return []
    return [_condition_entry(item, resolve_form) for item in conditions]


def quest_info(engine: Any, query: Any, plugin: str | None = None) -> dict[str, Any]:
    """Return a structured summary of one quest record.

    ``query`` accepts a RefID, FormID, or exact EditorID. ``plugin`` names the
    origin plugin for a local FormID. The result combines decoded QUST fields
    with VMAD scripts, fragments, and alias scripts.
    """
    with engine.lock:
        engine._require_configured()
        ident = engine._resolve_vmad_identity(query, plugin)
        record = ident["record"]
        signature = str(record["signature"]).upper()
        if signature != "QUST":
            label = record.get("editor_id") or engine._format_refid(
                str(ident["origin"]), int(ident["object_id"]), engine._plugin_rows()
            )
            raise EngineError(
                f"Record {label} has signature {signature}; "
                "skyrim_quest_info needs a QUST quest record."
            )

        rows = engine._plugin_rows()
        summary = engine._summary_from_record(
            ident["match"],
            ident["origin"],
            ident["object_id"],
            record,
            rows,
        )
        vmad_data = engine.vmad(query, plugin=plugin)
        plugin_name = str(record["plugin"])
        masters = [
            str(master).lower()
            for master in json.loads(record["masters"] or "[]")
        ]

        def resolve_raw(raw_form_id: int) -> dict[str, Any] | None:
            if not raw_form_id:
                return None
            origin, object_id = origin_of_raw(raw_form_id, masters, plugin_name)
            origin_row = rows.get(origin)
            source_plugin = (
                str(origin_row["display_name"])
                if origin_row is not None
                else origin
            )
            resolved: dict[str, Any] = {
                "formId": engine._format_refid(origin, object_id, rows),
                "objectId": hex24(object_id),
                "sourcePlugin": source_plugin,
            }
            winner = engine._winner(origin, object_id)
            if winner is None:
                resolved["resolved"] = False
                return resolved
            resolved["signature"] = str(winner["signature"])
            resolved["editorId"] = winner["editor_id"]
            resolved["name"] = engine._record_full_name(winner)
            winning_plugin = str(winner["plugin_display"])
            if winning_plugin.lower() != source_plugin.lower():
                resolved["winningPlugin"] = winning_plugin
            return resolved

        def resolve_form_value(value: Any) -> dict[str, Any] | None:
            raw = _raw_form_id(value)
            if raw is None:
                return None
            return resolve_raw(raw)

        model = None
        schema_decoded = True
        decode_error: str | None = None
        localized = False
        plugin_path: Path | None = None
        try:
            from bethkit.records.skyrim_se.qust import QuestRecord

            plugin_handle, record_handle = engine._find_record(record)
            localized = bool(getattr(plugin_handle, "is_localized", False))
            model = QuestRecord.from_record(
                record_handle,
                engine._semantic(),
                localized=localized,
            )
        except Exception as exc:  # pragma: no cover - defensive fallback
            schema_decoded = False
            decode_error = " ".join(str(exc).split())[:240] or type(exc).__name__
            model = None

        string_resolver = None
        if schema_decoded and localized:
            try:
                from .gamesetting import _StringResolver

                row = engine._db().conn.execute(
                    "SELECT path FROM plugins WHERE name = ?", (plugin_name,)
                ).fetchone()
                if row is not None:
                    plugin_path = Path(str(row["path"]))
                    string_resolver = _StringResolver(plugin_path)
            except Exception:
                string_resolver = None

        def text_value(value: Any) -> str | None:
            if value is None:
                return None
            if isinstance(value, str):
                return value
            if isinstance(value, int) and not isinstance(value, bool):
                if string_resolver is not None:
                    resolved_text = string_resolver.resolve(value)
                    if resolved_text is not None:
                        return resolved_text
                return f"<string 0x{value & 0xFFFFFFFF:08X}>"
            text = str(value).strip()
            return text or None

        try:
            vmad_scripts = list(vmad_data.get("scripts") or [])
            all_fragments = [dict(item) for item in (vmad_data.get("fragments") or [])]
            stage_fragments = [
                dict(item) for item in (vmad_data.get("stageFragments") or [])
            ]
            objective_fragments = [
                dict(item) for item in (vmad_data.get("objectiveFragments") or [])
            ]
            fragment_file = vmad_data.get("fragmentFile")
            vmad_aliases = list(vmad_data.get("aliases") or [])
            vmad_alias_by_id: dict[int, dict[str, Any]] = {}
            for alias_entry in vmad_aliases:
                try:
                    alias_key = int(alias_entry.get("alias"))
                except (TypeError, ValueError):
                    continue
                vmad_alias_by_id.setdefault(alias_key, dict(alias_entry))

            name: str | None = None
            description: str | None = None
            general: dict[str, Any] = {
                "flags": {"raw": 0, "flags": []},
                "priority": None,
                "formVersion": None,
                "type": None,
                "event": None,
                "objectWindowFilter": None,
                "textDisplayGlobals": [],
            }
            next_alias_id: Any = None
            conditions_out: list[dict[str, Any]] = []
            dialogue_conditions_out: list[dict[str, Any]] = []
            targets_out: list[dict[str, Any]] = []
            stages_out: list[dict[str, Any]] = []
            objectives_out: list[dict[str, Any]] = []
            aliases_out: list[dict[str, Any]] = []
            next_quests_out: list[dict[str, Any]] = []

            if model is not None:
                name = text_value(getattr(model, "name", None))
                description = text_value(getattr(model, "description", None))
                general_obj = getattr(model, "general", None)
                text_globals = getattr(model, "text_display_globals", ()) or ()
                general = {
                    "flags": _flags_dict(
                        getattr(general_obj, "flags", None) if general_obj is not None else None
                    ),
                    "priority": _json_value(
                        getattr(general_obj, "priority", None) if general_obj is not None else None
                    ),
                    "formVersion": _json_value(
                        getattr(general_obj, "form_version", None)
                        if general_obj is not None
                        else None
                    ),
                    "type": _enum_dict(
                        getattr(general_obj, "type", None) if general_obj is not None else None
                    ),
                    "event": _json_value(getattr(model, "event", None)),
                    "objectWindowFilter": _json_value(
                        getattr(model, "object_window_filter", None)
                    ),
                    "textDisplayGlobals": [
                        _json_value(item, resolve_raw) for item in text_globals
                    ],
                }
                next_alias_id = _json_value(getattr(model, "next_alias_id", None))
                conditions_out = _condition_list(
                    getattr(model, "conditions", ()), resolve_form_value
                )
                dialogue_obj = getattr(model, "quest_dialogue_conditions", None)
                dialogue_conditions_out = _condition_list(
                    getattr(dialogue_obj, "conditions", ())
                    if dialogue_obj is not None
                    else (),
                    resolve_form_value,
                )

                for stage in getattr(model, "stages", ()) or ():
                    stage_index = getattr(stage, "stage_index", None)
                    stage_number = (
                        int(stage_index.stage_index)
                        if stage_index is not None
                        and getattr(stage_index, "stage_index", None) is not None
                        else None
                    )
                    stage_flags = _flags_dict(
                        getattr(stage_index, "flags", None)
                        if stage_index is not None
                        else None
                    )
                    matching_stage_fragments = [
                        dict(item)
                        for item in stage_fragments
                        if stage_number is not None
                        and int(item.get("stage", item.get("index", -1))) == stage_number
                    ]
                    log_entries_out: list[dict[str, Any]] = []
                    for log_index, log_entry in enumerate(
                        getattr(stage, "log_entries", ()) or ()
                    ):
                        flags = _flags_dict(getattr(log_entry, "stage_flags", None))
                        raw_flags = int(flags.get("raw") or 0)
                        next_quest_value = resolve_form_value(
                            getattr(log_entry, "next_quest", None)
                        )
                        entry = {
                            "index": log_index,
                            "text": text_value(getattr(log_entry, "log_entry", None)),
                            "completeQuest": bool(raw_flags & 1),
                            "failQuest": bool(raw_flags & 2),
                            "flags": flags,
                            "conditions": _condition_list(
                                getattr(log_entry, "conditions", ()),
                                resolve_form_value,
                            ),
                            "nextQuest": next_quest_value,
                            "fragments": [
                                dict(item)
                                for item in matching_stage_fragments
                                if int(item.get("logEntry", -1)) == log_index
                            ],
                        }
                        if next_quest_value is not None:
                            next_quests_out.append(
                                {
                                    "stage": stage_number,
                                    "logEntryIndex": log_index,
                                    "nextQuest": next_quest_value,
                                }
                            )
                        log_entries_out.append(entry)
                    stages_out.append(
                        {
                            "stage": stage_number,
                            "index": stage_number,
                            "flags": stage_flags,
                            "logEntries": log_entries_out,
                            "fragments": matching_stage_fragments,
                        }
                    )

                for objective in getattr(model, "objectives", ()) or ():
                    objective_index = (
                        int(objective.objective_index)
                        if getattr(objective, "objective_index", None) is not None
                        else None
                    )
                    objective_flags = _flags_dict(getattr(objective, "flags", None))
                    targets_for_objective: list[dict[str, Any]] = []
                    for target in getattr(objective, "targets", ()) or ():
                        target_data = getattr(target, "target", None)
                        target_alias = (
                            int(target_data.alias)
                            if target_data is not None
                            and getattr(target_data, "alias", None) is not None
                            else None
                        )
                        targets_for_objective.append(
                            {
                                "alias": target_alias,
                                "flags": _flags_dict(
                                    getattr(target_data, "flags", None)
                                    if target_data is not None
                                    else None
                                ),
                                "conditions": _condition_list(
                                    getattr(target, "conditions", ()),
                                    resolve_form_value,
                                ),
                            }
                        )
                    objectives_out.append(
                        {
                            "index": objective_index,
                            "text": text_value(
                                getattr(objective, "display_text", None)
                            ),
                            "flags": objective_flags,
                            "orWithPrevious": bool(
                                int(objective_flags.get("raw") or 0) & 1
                            ),
                            "targets": targets_for_objective,
                            "fragments": [
                                dict(item)
                                for item in objective_fragments
                                if objective_index is not None
                                and int(item.get("index", -1)) == objective_index
                            ],
                        }
                    )

                seen_aliases: set[int] = set()
                for alias in getattr(model, "aliases", ()) or ():
                    reference_id = getattr(alias, "reference_alias_id", None)
                    location_id = getattr(alias, "location_alias_id", None)
                    if reference_id is not None:
                        alias_id: int | None = int(reference_id)
                        alias_type: str | None = "reference"
                    elif location_id is not None:
                        alias_id = int(location_id)
                        alias_type = "location"
                    else:
                        alias_id = None
                        alias_type = None
                    if alias_id is not None:
                        seen_aliases.add(alias_id)
                    alias_vmad = (
                        vmad_alias_by_id.get(alias_id)
                        if alias_id is not None
                        else None
                    )
                    alias_scripts = (
                        list(alias_vmad.get("scripts") or [])
                        if alias_vmad is not None
                        else []
                    )
                    alias_flags_obj = getattr(alias, "alias_flags", None)
                    base_flags = _flags_dict(
                        getattr(alias_flags_obj, "flags", None)
                        if alias_flags_obj is not None
                        else None
                    )
                    additional_flags = _flags_dict(
                        getattr(alias_flags_obj, "additional_flags", None)
                        if alias_flags_obj is not None
                        else None
                    )
                    aliases_out.append(
                        {
                            "alias": alias_id,
                            "name": text_value(getattr(alias, "alias_name", None)),
                            "type": alias_type,
                            "flags": base_flags,
                            "additionalFlags": additional_flags,
                            "conditions": _condition_list(
                                getattr(alias, "conditions", ()),
                                resolve_form_value,
                            ),
                            "specificLocation": resolve_form_value(
                                getattr(alias, "specific_location", None)
                            ),
                            "forcedReference": resolve_form_value(
                                getattr(alias, "forced_reference", None)
                            ),
                            "uniqueActor": resolve_form_value(
                                getattr(alias, "unique_actor", None)
                            ),
                            "displayName": text_value(
                                getattr(alias, "display_name", None)
                            ),
                            "object": (
                                alias_vmad.get("object")
                                if alias_vmad is not None
                                else None
                            ),
                            "scripts": alias_scripts,
                            "scriptCount": len(alias_scripts),
                        }
                    )

                for alias_id, alias_vmad in vmad_alias_by_id.items():
                    if alias_id in seen_aliases:
                        continue
                    alias_scripts = list(alias_vmad.get("scripts") or [])
                    aliases_out.append(
                        {
                            "alias": alias_id,
                            "name": None,
                            "type": None,
                            "flags": {"raw": 0, "flags": []},
                            "additionalFlags": {"raw": 0, "flags": []},
                            "conditions": [],
                            "specificLocation": None,
                            "forcedReference": None,
                            "uniqueActor": None,
                            "displayName": None,
                            "object": alias_vmad.get("object"),
                            "scripts": alias_scripts,
                            "scriptCount": len(alias_scripts),
                        }
                    )

                for target in getattr(model, "targets", ()) or ():
                    target_data = getattr(target, "target", None)
                    targets_out.append(
                        {
                            "target": resolve_form_value(
                                getattr(target_data, "target", None)
                                if target_data is not None
                                else None
                            ),
                            "flags": _flags_dict(
                                getattr(target_data, "flags", None)
                                if target_data is not None
                                else None
                            ),
                            "conditions": _condition_list(
                                getattr(target, "conditions", ()),
                                resolve_form_value,
                            ),
                        }
                    )
        finally:
            if string_resolver is not None:
                string_resolver.close()

        out: dict[str, Any] = {
            "ok": True,
            "query": str(query),
            "refId": summary["refId"],
            "objectId": summary["objectId"],
            "signature": summary["signature"],
            "editorId": summary["editorId"],
            "definitionPlugin": summary["definitionPlugin"],
            "winningPlugin": summary["winningPlugin"],
            "loadIndex": summary["loadIndex"],
            "name": name,
            "description": description,
            "schemaDecoded": schema_decoded,
            "general": general,
            "nextAliasId": next_alias_id,
            "hasVmad": bool(vmad_data.get("hasVmad", False)),
            "conditions": conditions_out,
            "dialogueConditions": dialogue_conditions_out,
            "stages": stages_out,
            "objectives": objectives_out,
            "aliases": aliases_out,
            "targets": targets_out,
            "scripts": vmad_scripts,
            "scriptCount": len(vmad_scripts),
            "fragments": all_fragments,
            "stageFragments": stage_fragments,
            "objectiveFragments": objective_fragments,
            "fragmentFile": fragment_file,
            "nextQuests": next_quests_out,
        }
        if decode_error is not None:
            out["decodeError"] = decode_error
        return out
