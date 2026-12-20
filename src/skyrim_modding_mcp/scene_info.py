"""Structured scene (SCEN) summary view.

This module rebuilds actors, phases, actions, and conditions from schema-decoded
SCEN field lists. It merges that view with VMAD script and fragment output from
:meth:`skyrim_modding_mcp.engine.Engine.vmad`.
"""

from __future__ import annotations

import json
from typing import Any

from .engine import Engine, EngineError
from .ids import hex24, origin_of_raw, parse_form_id


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None if value is None else int(value)
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _flag_value(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, dict):
        if "raw" in value:
            raw = _to_int(value.get("raw"))
            flags = value.get("flags") or []
            return {
                "raw": raw,
                "flags": [str(flag) for flag in flags],
            }
        if "value" in value:
            raw = _to_int(value.get("value"))
            name = value.get("name")
            return {
                "raw": raw,
                "flags": [str(name)] if name else [],
            }
    if isinstance(value, int):
        return {"raw": value, "flags": []}
    return None


def _enum_pair(value: Any) -> tuple[int | None, str | None]:
    if isinstance(value, dict):
        raw = _to_int(value.get("value", value.get("raw")))
        name = value.get("name")
        if name is None and isinstance(value.get("flags"), list):
            flags = [str(flag) for flag in value["flags"]]
            name = ", ".join(flags) if flags else None
        return raw, str(name) if name is not None else None
    if isinstance(value, int):
        return value, str(value)
    if isinstance(value, str):
        return None, value
    return None, None


def _named_map(entries: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not isinstance(entries, list):
        return out
    for entry in entries:
        if not isinstance(entry, dict) or "name" not in entry:
            continue
        name = str(entry["name"])
        if name == "Unused":
            continue
        out[name] = entry.get("value")
    return out


def _condition_view(value: Any) -> dict[str, Any]:
    data = _named_map(value)
    run_on = data.get("Run On")
    run_on_name: Any = run_on
    run_on_value: Any = None
    if isinstance(run_on, dict):
        run_on_name = run_on.get("name")
        run_on_value = run_on.get("value")
    return {
        "type": data.get("Type"),
        "comparisonValue": data.get("Comparison Value"),
        "function": data.get("Function"),
        "parameter1": data.get("Parameter #1"),
        "parameter2": data.get("Parameter #2"),
        "runOn": run_on_name,
        "runOnValue": run_on_value,
        "reference": data.get("Reference"),
        "parameter3": data.get("Parameter #3"),
    }


def _attach_condition_string(
    conditions: list[dict[str, Any]], name: str, value: Any
) -> None:
    if not conditions:
        return
    key = "parameter1String" if name == "Parameter #1" else "parameter2String"
    conditions[-1][key] = value


def _empty_scene_fields() -> dict[str, Any]:
    return {
        "flags": None,
        "quest": None,
        "lastActionIndex": None,
        "actorBehaviorSettings": None,
        "actors": [],
        "phases": [],
        "actions": [],
        "conditions": [],
    }


def _parse_scene_fields(fields: list[dict[str, Any]]) -> dict[str, Any]:
    """Group a flattened schema-decoded SCEN field list into scene sections."""
    result = _empty_scene_fields()
    state = "top"
    current_phase: dict[str, Any] | None = None
    phase_marker_count = 0
    current_actor: dict[str, Any] | None = None
    current_action: dict[str, Any] | None = None

    def start_phase() -> None:
        nonlocal current_phase, phase_marker_count
        phase_marker_count = 0
        current_phase = {
            "index": len(result["phases"]),
            "name": None,
            "editorWidth": None,
            "startConditions": [],
            "completionConditions": [],
        }

    def close_phase() -> None:
        nonlocal current_phase
        if current_phase is not None:
            result["phases"].append(current_phase)
            current_phase = None

    def start_actor(value: Any) -> None:
        nonlocal current_actor
        current_actor = {
            "actorId": _to_int(value),
            "flags": None,
            "behaviourFlags": None,
        }

    def close_actor() -> None:
        nonlocal current_actor
        if current_actor is not None:
            result["actors"].append(current_actor)
            current_actor = None

    def start_action(type_value: Any) -> None:
        nonlocal current_action
        type_id, type_name = _enum_pair(type_value)
        current_action = {
            "order": len(result["actions"]),
            "index": None,
            "type": type_name if type_name is not None else type_id,
            "typeId": type_id,
            "name": None,
            "actorId": None,
            "flags": None,
            "startPhase": None,
            "endPhase": None,
        }

    def close_action() -> None:
        nonlocal current_action
        if current_action is not None:
            if current_action.get("typeId") == 1 and "packages" not in current_action:
                current_action["packages"] = []
            result["actions"].append(current_action)
            current_action = None

    for item in fields:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", ""))
        value = item.get("value")
        if name in ("Editor ID", "Virtual Machine Adapter"):
            continue

        if state == "phase" and current_phase is not None:
            if name == "Marker Phase Start":
                close_phase()
                start_phase()
                continue
            if name == "Marker Phase End":
                close_phase()
                state = "between"
                continue
            if name == "Name":
                current_phase["name"] = value
                continue
            if name == "CTDA":
                condition = _condition_view(value)
                if phase_marker_count == 0:
                    current_phase["startConditions"].append(condition)
                else:
                    current_phase["completionConditions"].append(condition)
                continue
            if name == "Marker":
                phase_marker_count += 1
                continue
            if name == "Editor Width":
                current_phase["editorWidth"] = _to_int(value)
                continue
            if name in ("Parameter #1", "Parameter #2"):
                target = (
                    current_phase["startConditions"]
                    if phase_marker_count == 0
                    else current_phase["completionConditions"]
                )
                _attach_condition_string(target, name, value)
                continue
            continue

        if state == "action" and current_action is not None:
            if name == "Marker":
                close_action()
                state = "after_actions"
                continue
            if name == "Type":
                close_action()
                start_action(value)
                continue
            if name == "Name":
                current_action["name"] = value
            elif name == "Actor ID":
                current_action["actorId"] = _to_int(value)
            elif name == "Index":
                current_action["index"] = _to_int(value)
            elif name == "Flags":
                current_action["flags"] = _flag_value(value)
            elif name == "Start Phase":
                current_action["startPhase"] = _to_int(value)
            elif name == "End Phase":
                current_action["endPhase"] = _to_int(value)
            elif name == "Topic":
                current_action["topic"] = value
            elif name == "Headtrack Actor ID":
                current_action["headtrackActorId"] = _to_int(value)
            elif name == "Looping - Max":
                current_action["loopingMax"] = value
            elif name == "Looping - Min":
                current_action["loopingMin"] = value
            elif name == "Emotion Type":
                emotion_id, emotion_name = _enum_pair(value)
                current_action["emotionType"] = (
                    emotion_name if emotion_name is not None else emotion_id
                )
                current_action["emotionTypeId"] = emotion_id
            elif name == "Emotion Value":
                current_action["emotionValue"] = _to_int(value)
            elif name == "Package":
                current_action.setdefault("packages", []).append(value)
            elif name == "Duration (Seconds)":
                current_action["durationSeconds"] = value
            elif name == "Unknown":
                current_action["unknown"] = value
            continue

        if state == "actor" and current_actor is not None:
            if name == "Actor ID":
                close_actor()
                start_actor(value)
                continue
            if name == "Flags":
                current_actor["flags"] = _flag_value(value)
                continue
            if name == "Behaviour Flags":
                current_actor["behaviourFlags"] = _flag_value(value)
                continue
            if name == "Marker Phase Start":
                close_actor()
                start_phase()
                state = "phase"
                continue
            if name == "Type":
                close_actor()
                start_action(value)
                state = "action"
                continue
            if name in (
                "Quest",
                "Last Action Index",
                "Actor Behavior Settings",
                "CTDA",
            ):
                close_actor()
                state = "after_actions"
            else:
                continue

        if name == "Marker Phase Start":
            start_phase()
            state = "phase"
            continue
        if name == "Type":
            start_action(value)
            state = "action"
            continue
        if name == "Actor ID":
            if state != "after_actions":
                start_actor(value)
                state = "actor"
            continue
        if name == "Flags" and state == "top":
            result["flags"] = _flag_value(value)
            continue
        if name == "Quest":
            result["quest"] = value
            continue
        if name == "Last Action Index":
            result["lastActionIndex"] = _to_int(value)
            continue
        if name == "Actor Behavior Settings":
            result["actorBehaviorSettings"] = value
            continue
        if name == "CTDA":
            result["conditions"].append(_condition_view(value))
            continue
        if name in ("Parameter #1", "Parameter #2"):
            _attach_condition_string(result["conditions"], name, value)
            continue

    if state == "phase":
        close_phase()
    elif state == "actor":
        close_actor()
    elif state == "action":
        close_action()
    return result


def _resolve_ref(
    engine: Engine,
    record: dict[str, Any],
    rows: dict[str, dict[str, Any]],
    value: Any,
) -> dict[str, Any] | None:
    raw_form_id = parse_form_id(value)
    if raw_form_id is None or raw_form_id == 0:
        return None
    masters = [
        str(master).lower() for master in json.loads(record.get("masters") or "[]")
    ]
    plugin_name = str(record["plugin"])
    origin, object_id = origin_of_raw(raw_form_id, masters, plugin_name)
    origin_row = rows.get(origin)
    source_plugin = (
        str(origin_row["display_name"]) if origin_row is not None else origin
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


def _resolve_scene_refs(
    engine: Engine,
    record: dict[str, Any],
    rows: dict[str, dict[str, Any]],
    scene: dict[str, Any],
) -> None:
    if scene.get("quest") is not None:
        scene["quest"] = _resolve_ref(engine, record, rows, scene["quest"])
    for action in scene.get("actions", []):
        if "topic" in action:
            action["topic"] = _resolve_ref(engine, record, rows, action["topic"])
        if "packages" in action:
            action["packages"] = [
                _resolve_ref(engine, record, rows, package)
                for package in action.get("packages", [])
            ]


def scene_info(engine: Engine, query: Any, plugin: str | None = None) -> dict[str, Any]:
    """Return a structured view of one SCEN record.

    ``query`` accepts a FormID or an exact EditorID. The reply always includes
    ``actors``, ``phases``, ``actions``, ``conditions``, ``scripts``, and
    ``fragments``. Each absent section is an explicit empty list. Phases keep
    record order and carry a zero-based ``index`` that matches phase fragment
    indices. Actions keep record order, carry an ``order`` value, and keep the
    decoded action ``index`` plus linked ``startPhase`` and ``endPhase`` values.
    Skyrim VMAD has no scene-action fragment table, so ``actionFragments`` is
    always an explicit list.
    """
    with engine.lock:
        engine._require_configured()
        ident = engine._resolve_vmad_identity(query, plugin)
        record = ident["record"]
        rows = engine._plugin_rows()
        summary = engine._summary_from_record(
            ident["match"], ident["origin"], ident["object_id"], record, rows
        )
        signature = str(record["signature"]).upper()
        if signature != "SCEN":
            label = record.get("editor_id") or summary.get("refId") or str(query)
            raise EngineError(
                f"Record {label} has signature {signature}; "
                "skyrim_scene_info requires a SCEN record."
            )

        out: dict[str, Any] = {"ok": True, "query": str(query)}
        for key in (
            "refId",
            "objectId",
            "signature",
            "editorId",
            "definitionPlugin",
            "winningPlugin",
            "loadIndex",
        ):
            if key in summary:
                out[key] = summary[key]
        if "match" in summary:
            out["match"] = summary["match"]

        fields, decode_error = engine._get_fields_full(record)
        if fields is None:
            out["schemaDecoded"] = False
            out["decodeError"] = decode_error or "Schema decode failed."
            scene = _empty_scene_fields()
        else:
            out["schemaDecoded"] = True
            scene = _parse_scene_fields(fields)
            _resolve_scene_refs(engine, record, rows, scene)

        for key in (
            "flags",
            "quest",
            "lastActionIndex",
            "actorBehaviorSettings",
            "actors",
            "phases",
            "actions",
            "conditions",
        ):
            out[key] = scene[key]

        vmad = engine.vmad(query, plugin=plugin)
        out["scripts"] = list(vmad.get("scripts", []) or [])
        out["fragments"] = list(vmad.get("fragments", []) or [])
        out["fragmentFile"] = vmad.get("fragmentFile")
        out["fragmentVersion"] = vmad.get("fragmentVersion")
        out["fragmentFlags"] = vmad.get("fragmentFlags")
        out["sceneFragments"] = list(vmad.get("sceneFragments", []) or [])
        out["phaseFragments"] = list(vmad.get("phaseFragments", []) or [])
        out["actionFragments"] = list(vmad.get("actionFragments", []) or [])
        return out
