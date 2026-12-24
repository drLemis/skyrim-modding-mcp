"""Scene authoring: SCEN records with actors, phases, actions, and VMAD.

This module builds and edits SCEN records in one plan with symbolic references,
automatic master addition, preview/apply, and bethkit verification. It reuses
the dialogue authoring resolver, condition encoder, and plan finalization rules.

Public reusable API:
    create_scene(target, ...)
    scene_create = create_scene
    edit_scene(target, ...)
    scene_edit = edit_scene
    SceneAuthoringError
"""

from __future__ import annotations

import copy
import math
import struct
from pathlib import Path
from typing import Any, Callable

from ..ids import hex24, hex32
from ..vmad import VmadError, parse_vmad
from . import dialogue as _dlg
from . import new_records as _new_records
from . import quests as _quests
from . import records as _records
from . import vmad_edit as _vmad_edit
from .errors import EditingError
from .paths import EDIT_LOCK, resolve_target_path
from .plugins import OFFICIAL_MASTERS, PLUGIN_SUFFIXES
from .service import (
    append_plan_step,
    apply_plan,
    create_plan,
    load_pending_plan,
    update_plan,
)
from .store import read_draft
from .validation import validation_result

SCEN_SIGNATURE = "SCEN"
SCEN_GROUP_LABEL = b"SCEN"
GROUP_REST = b"\x00" * 8
LOCALIZED_FLAG = 0x00000080
DEFAULT_FORM_VERSION = 44
MAX_SUBRECORD_BYTES = 0xFFFF
NULL_FORM_ID = 0
class _UnsetType:
    """Sentinel that survives deep copies."""

    def __copy__(self) -> "_UnsetType":
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> "_UnsetType":
        return self

    def __repr__(self) -> str:
        return "<unset>"


_UNSET = _UnsetType()

SCENE_FLAG_BITS = (
    (0x01, "Begin on Quest Start"),
    (0x02, "Stop Quest on End"),
    (0x04, "Show All Text"),
    (0x08, "Repeat Conditions While True"),
    (0x10, "Interruptible"),
)

ACTOR_FLAG_BITS = (
    (0x01, "No Player Activation"),
    (0x02, "Optional"),
)

ACTOR_BEHAVIOUR_BITS = (
    (0x01, "Death Pause"),
    (0x01, "Death Pause (unsused)"),
    (0x02, "Death End"),
    (0x04, "Combat Pause"),
    (0x08, "Combat End"),
    (0x10, "Dialogue Pause"),
    (0x20, "Dialogue End"),
    (0x40, "Observe Combat Pause"),
    (0x40, "OBS_COM Pause"),
    (0x80, "Observe Combat End"),
    (0x80, "OBS_COM End"),
)

ACTION_FLAG_BITS = tuple(
    [(1 << bit, f"Unknown {bit + 1}") for bit in range(15)]
    + [
        (1 << 15, "Face Target"),
        (1 << 16, "Looping"),
        (1 << 17, "Headtrack Player"),
    ]
)

ACTION_TYPE_ALIASES = {
    "dialogue": 0,
    "topic": 0,
    "package": 1,
    "pack": 1,
    "timer": 2,
    "wait": 2,
}
ACTION_TYPE_NAMES = {0: "Dialogue", 1: "Package", 2: "Timer"}

EMOTION_NAMES = {
    0: "Neutral",
    1: "Anger",
    2: "Disgust",
    3: "Fear",
    4: "Sad",
    5: "Happy",
    6: "Surprise",
    7: "Puzzled",
}
EMOTION_ALIASES = {name.casefold(): value for value, name in EMOTION_NAMES.items()}

BEHAVIOUR_SETTING_FIELDS = ("death", "combat", "dialogue", "observe_combat")
BEHAVIOUR_SETTING_NAMES = {
    0: "Set All Normal",
    1: "Set All Pause",
    2: "Set All End",
    3: "Don't Set All",
}
BEHAVIOUR_SETTING_ALIASES = {
    "setallnormal": 0,
    "normal": 0,
    "setallpause": 1,
    "pause": 1,
    "setallend": 2,
    "end": 2,
    "dontsetall": 3,
    "don'tsetall": 3,
}
BEHAVIOUR_ALLOWED_VALUES = {
    "death": (0, 2, 3),
    "combat": (0, 1, 2, 3),
    "dialogue": (0, 1, 2, 3),
    "observe_combat": (0, 1, 2, 3),
}

CONDITION_KEY_ALIASES = dict(_dlg.CONDITION_KEY_ALIASES)
CONDITION_KEY_ALIASES.update(
    {
        "parameter1string": "string_parameter1",
        "stringparameter1": "string_parameter1",
        "cis1": "string_parameter1",
    }
)

PHASE_KEY_ALIASES = {
    "phase": "index",
    "index": "index",
    "existing": "index",
    "ref": "index",
    "new": "new",
    "name": "name",
    "nam0": "name",
    "editorwidth": "editor_width",
    "wnam": "editor_width",
    "startconditions": "start_conditions",
    "startcondition": "start_conditions",
    "start": "start_conditions",
    "conditions": "start_conditions",
    "ctda": "start_conditions",
    "completionconditions": "completion_conditions",
    "completioncondition": "completion_conditions",
    "completion": "completion_conditions",
    "endconditions": "completion_conditions",
    "end": "completion_conditions",
}

ACTOR_KEY_ALIASES = {
    "actorid": "actor_id",
    "id": "actor_id",
    "index": "actor_id",
    "alias": "alias",
    "aliasid": "alias",
    "aliasname": "alias",
    "npc": "npc",
    "actor": "npc",
    "reference": "npc",
    "ref": "npc",
    "flags": "flags",
    "actorflags": "flags",
    "behaviourflags": "behaviour_flags",
    "behaviorflags": "behaviour_flags",
    "behaviour": "behaviour_flags",
    "behavior": "behaviour_flags",
    "existing": "existing",
    "new": "new",
    "remove": "remove",
}

ACTION_KEY_ALIASES = {
    "type": "type",
    "actiontype": "type",
    "kind": "type",
    "name": "name",
    "nam0": "name",
    "actor": "actor",
    "actorid": "actor_id",
    "actoralias": "actor",
    "actorref": "actor",
    "index": "index",
    "actionindex": "index",
    "flags": "flags",
    "actionflags": "flags",
    "startphase": "start_phase",
    "snam": "start_phase",
    "endphase": "end_phase",
    "enam": "end_phase",
    "topic": "topic",
    "dialogue": "topic",
    "dialoguetopic": "topic",
    "response": "response",
    "responseinfo": "response",
    "info": "response",
    "headtrackactorid": "headtrack_actor_id",
    "headtrack": "headtrack_actor_id",
    "htid": "headtrack_actor_id",
    "loopingmax": "looping_max",
    "dmax": "looping_max",
    "loopingmin": "looping_min",
    "dmin": "looping_min",
    "emotiontype": "emotion_type",
    "emotion": "emotion_type",
    "demo": "emotion_type",
    "emotionvalue": "emotion_value",
    "deva": "emotion_value",
    "packages": "packages",
    "package": "packages",
    "pnam": "packages",
    "durationseconds": "duration_seconds",
    "duration": "duration_seconds",
    "seconds": "duration_seconds",
    "existing": "existing",
    "action": "existing",
    "ref": "existing",
    "position": "position",
    "orderindex": "position",
    "new": "new",
    "remove": "remove",
    "conditions": "conditions",
    "fragments": "fragments",
}

FRAGMENT_KEY_ALIASES = {
    "kind": "kind",
    "type": "kind",
    "flag": "flag",
    "phaseflag": "phase_flag",
    "phase": "phase",
    "index": "phase",
    "scriptname": "script_name",
    "script": "script_name",
    "fragmentname": "fragment_name",
    "fragment": "fragment_name",
}

SCENE_KEY_ALIASES = {
    "scripts": "scripts",
    "fragments": "fragments",
    "fragmentfile": "fragment_file",
    "vmadoperations": "vmad_operations",
}

SCENE_SCHEMA_PATHS = {
    "editorId": "SCEN/0:Editor ID/payload",
    "flags": "SCEN/2:Flags/payload",
    "quest": "SCEN/9:Quest/payload",
    "lastActionIndex": "SCEN/10:Last Action Index/payload",
}


class SceneAuthoringError(EditingError):
    """Structured error for scene authoring and validation."""

    def __init__(
        self,
        message: str,
        code: str = "invalid_scene_create",
        **details: Any,
    ) -> None:
        super().__init__(message, code=code, **details)


def _error(message: str, code: str = "invalid_scene_create", **details: Any) -> SceneAuthoringError:
    return SceneAuthoringError(message, code=code, **details)


def _canon(key: Any) -> str:
    return (
        str(key).strip().casefold().replace("_", "").replace("-", "").replace(" ", "")
    )


def _wrap_editing(exc: EditingError) -> SceneAuthoringError:
    return SceneAuthoringError(
        exc.message,
        code=getattr(exc, "code", "invalid_scene_create"),
        **dict(getattr(exc, "details", {}) or {}),
    )


def _int_value(
    value: Any,
    label: str,
    minimum: int,
    maximum: int,
    code: str = "invalid_scene",
    **details: Any,
) -> int:
    try:
        return _dlg._int_value(
            value, label, minimum, maximum, code, **details
        )
    except EditingError as exc:
        raise _wrap_editing(exc) from exc


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------


def _normalize_condition(
    spec: Any,
    *,
    index: int,
    field_prefix: str,
) -> dict[str, Any]:
    field = f"{field_prefix}[{index}]"
    if isinstance(spec, (bytes, bytearray)):
        raw = bytes(spec)
        if len(raw) != 32:
            raise _error(
                f"{field} raw CTDA payload must be exactly 32 bytes.",
                "invalid_condition",
                field=field,
                size=len(raw),
            )
        return {
            "raw": raw,
            "cis1": None,
            "cis2": None,
            "report": _dlg._condition_report(raw),
        }
    if not isinstance(spec, dict):
        raise _error(
            f"{field} must be a condition object or a 32-byte CTDA payload.",
            "invalid_condition",
            field=field,
        )
    if "raw" in spec and isinstance(spec.get("raw"), (bytes, bytearray)):
        raw = bytes(spec["raw"])
        if len(raw) != 32:
            raise _error(
                f"{field} raw CTDA payload must be exactly 32 bytes.",
                "invalid_condition",
                field=field,
                size=len(raw),
            )
        cis1 = spec.get("cis1")
        cis2 = spec.get("cis2")
        return {
            "raw": raw,
            "cis1": bytes(cis1) if isinstance(cis1, (bytes, bytearray)) else None,
            "cis2": bytes(cis2) if isinstance(cis2, (bytes, bytearray)) else None,
            "report": _dlg._condition_report(raw),
        }
    cleaned: dict[str, Any] = {}
    cis1_text: Any = _UNSET
    for key, value in spec.items():
        slot = CONDITION_KEY_ALIASES.get(_canon(key))
        if slot == "string_parameter1":
            if cis1_text is not _UNSET:
                raise _error(
                    f"{field} sets stringParameter1 more than once.",
                    "invalid_condition",
                    field=field,
                )
            cis1_text = value
            continue
        cleaned[key] = value
    try:
        cond = _dlg._normalize_condition(cleaned, index=index, field_prefix=field_prefix)
    except EditingError as exc:
        raise _wrap_editing(exc) from exc
    cis1 = None
    if cis1_text is not _UNSET and cis1_text is not None:
        try:
            cis1 = _dlg._encode_plain_text(
                cis1_text,
                f"{field}.stringParameter1",
                allow_empty=False,
                code="invalid_condition",
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
    cond["cis1"] = cis1
    return cond


def _normalize_condition_list(value: Any, *, field: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _error(
            f"{field} must be a list of conditions.",
            "invalid_condition",
            field=field,
        )
    return [
        _normalize_condition(spec, index=index, field_prefix=field)
        for index, spec in enumerate(value)
    ]


def _normalize_scene_fragments(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _error(
            "fragments must be a list of fragment objects.",
            "invalid_fragment",
            field="fragments",
        )
    out: list[dict[str, Any]] = []
    for index, spec in enumerate(value):
        field = f"fragments[{index}]"
        if not isinstance(spec, dict):
            raise _error(
                f"{field} must be an object.",
                "invalid_fragment",
                field=field,
            )
        values: dict[str, Any] = {}
        for key, raw in spec.items():
            target = FRAGMENT_KEY_ALIASES.get(_canon(key))
            if target is None:
                raise _error(
                    f"{field} has unknown key {key!r}.",
                    "invalid_fragment",
                    field=field,
                    key=str(key),
                )
            if target in values:
                raise _error(
                    f"{field} sets {target} more than once.",
                    "invalid_fragment",
                    field=field,
                )
            values[target] = raw
        kind_raw = values.get("kind", values.get("flag"))
        if kind_raw is None:
            raise _error(
                f"{field} requires kind or flag.",
                "invalid_fragment",
                field=field,
            )
        phase_flag_override = None
        if "phase_flag" in values and values["phase_flag"] is not None:
            raw_flag = values["phase_flag"]
            if isinstance(raw_flag, str):
                flag_key = _canon(raw_flag)
                if flag_key in ("start", "onstart", "phasestart"):
                    phase_flag_override = 1
                elif flag_key in ("completion", "oncompletion", "phasecompletion", "end"):
                    phase_flag_override = 2
                else:
                    raise _error(
                        f"{field}.phaseFlag has unknown value {raw_flag!r}.",
                        "invalid_fragment",
                        field=f"{field}.phaseFlag",
                    )
            else:
                phase_flag_override = _int_value(
                    raw_flag, f"{field}.phaseFlag", 1, 3, "invalid_fragment"
                )
        if isinstance(kind_raw, int) and not isinstance(kind_raw, bool):
            kind_bit = _int_value(kind_raw, f"{field}.kind", 1, 0xFF, "invalid_fragment")
            if kind_bit == 1:
                kind = "begin"
            elif kind_bit == 2:
                kind = "end"
            else:
                raise _error(
                    f"{field}.kind flag {kind_bit} is not a supported SCEN fragment flag; use 1, 2, or 'phase'.",
                    "invalid_fragment",
                    field=f"{field}.kind",
                )
        elif isinstance(kind_raw, str):
            kind_key = _canon(kind_raw)
            if kind_key in ("begin", "onbegin", "start"):
                kind = "begin"
            elif kind_key in ("end", "onend"):
                kind = "end"
            elif kind_key in ("phase", "phasefragment"):
                kind = "phase"
            elif kind_key in ("phasestart", "onphasestart"):
                kind = "phase"
                phase_flag_override = phase_flag_override or 1
            elif kind_key in ("phasecompletion", "onphasecompletion", "phaseend"):
                kind = "phase"
                phase_flag_override = phase_flag_override or 2
            else:
                raise _error(
                    f"{field}.kind {kind_raw!r} is not a supported SCEN fragment kind. Use 'begin', 'end', or 'phase'.",
                    "invalid_fragment",
                    field=f"{field}.kind",
                    value=kind_raw,
                )
        else:
            raise _error(
                f"{field}.kind must be a fragment kind string or flag integer.",
                "invalid_fragment",
                field=f"{field}.kind",
            )
        script_name = values.get("script_name")
        fragment_name = values.get("fragment_name")
        if not isinstance(script_name, str) or not script_name.strip():
            raise _error(
                f"{field} requires scriptName.",
                "invalid_fragment",
                field=f"{field}.scriptName",
            )
        if not isinstance(fragment_name, str) or not fragment_name.strip():
            raise _error(
                f"{field} requires fragmentName.",
                "invalid_fragment",
                field=f"{field}.fragmentName",
            )
        entry: dict[str, Any] = {
            "kind": kind,
            "scriptName": script_name.strip(),
            "fragmentName": fragment_name.strip(),
        }
        if kind == "phase":
            if "phase" not in values or values["phase"] is None:
                raise _error(
                    f"{field} phase fragment requires a phase index.",
                    "invalid_fragment",
                    field=f"{field}.phase",
                )
            entry["phase"] = _int_value(
                values["phase"], f"{field}.phase", 0, 0xFFFFFFFF, "invalid_fragment"
            )
            entry["phaseFlag"] = (
                phase_flag_override
                if phase_flag_override is not None
                else 1
            )
        elif phase_flag_override is not None:
            raise _error(
                f"{field}.phaseFlag is only valid for phase fragments.",
                "invalid_fragment",
                field=f"{field}.phaseFlag",
            )
        out.append(entry)
    return out


def _normalize_phase(
    spec: Any,
    *,
    index: int,
    field_prefix: str = "phases",
    for_create: bool = True,
) -> dict[str, Any]:
    field = f"{field_prefix}[{index}]"
    if not isinstance(spec, dict):
        raise _error(
            f"{field} must be an object.",
            "invalid_phase",
            field=field,
        )
    values: dict[str, Any] = {}
    for key, raw in spec.items():
        target = PHASE_KEY_ALIASES.get(_canon(key))
        if target is None:
            raise _error(
                f"{field} has unknown key {key!r}.",
                "invalid_phase",
                field=field,
                key=str(key),
            )
        if target in values:
            raise _error(
                f"{field} sets {target} more than once.",
                "invalid_phase",
                field=field,
            )
        values[target] = raw
    out: dict[str, Any] = {
        "present": set(values.keys()),
        "new": bool(values.get("new", False)),
    }
    if not for_create and "index" in values and values["index"] is not None:
        out["index"] = _int_value(values["index"], f"{field}.index", 0, 0xFFFF, "invalid_phase")
    if "name" in values:
        name = values["name"]
        if name is not None:
            if not isinstance(name, str) or not name.strip():
                raise _error(
                    f"{field}.name must be a non-empty string.",
                    "invalid_phase",
                    field=f"{field}.name",
                )
            if "\x00" in name:
                raise _error(
                    f"{field}.name must not contain NUL characters.",
                    "invalid_phase",
                    field=f"{field}.name",
                )
            if len(name.encode("cp1252", "replace")) + 1 > MAX_SUBRECORD_BYTES:
                raise _error(
                    f"{field}.name is too long for a subrecord.",
                    "invalid_phase",
                    field=f"{field}.name",
                )
            out["name"] = name
            out["namePayload"] = name.encode("cp1252") + b"\x00"
    if "editor_width" in values and values["editor_width"] is not None:
        out["editorWidth"] = _int_value(
            values["editor_width"], f"{field}.editorWidth", 0, 0xFFFFFFFF, "invalid_phase"
        )
    if "start_conditions" in values:
        out["startConditions"] = _normalize_condition_list(
            values["start_conditions"], field=f"{field}.start_conditions"
        )
    if "completion_conditions" in values:
        out["completionConditions"] = _normalize_condition_list(
            values["completion_conditions"],
            field=f"{field}.completion_conditions",
        )
    return out


def _normalize_actor(
    spec: Any,
    *,
    index: int,
    field_prefix: str = "actors",
    for_edit: bool = False,
) -> dict[str, Any]:
    field = f"{field_prefix}[{index}]"
    if not isinstance(spec, dict):
        raise _error(
            f"{field} must be an object.",
            "invalid_actor",
            field=field,
        )
    values: dict[str, Any] = {}
    for key, raw in spec.items():
        target = ACTOR_KEY_ALIASES.get(_canon(key))
        if target is None:
            raise _error(
                f"{field} has unknown key {key!r}.",
                "invalid_actor",
                field=field,
                key=str(key),
            )
        if target in values:
            raise _error(
                f"{field} sets {target} more than once.",
                "invalid_actor",
                field=field,
            )
        values[target] = raw
    if not for_edit:
        for forbidden in ("existing", "new", "remove"):
            if forbidden in values:
                raise _error(
                    f"{field}.{forbidden} is only valid for scene_edit.",
                    "invalid_actor",
                    field=f"{field}.{forbidden}",
                )
    out: dict[str, Any] = {
        "present": set(values.keys()),
        "index": index,
        "actorId": None,
        "aliasToken": _UNSET,
        "npcToken": _UNSET,
        "flags": 0,
        "behaviourFlags": 0,
        "new": bool(values.get("new", False)),
        "existing": values.get("existing", _UNSET),
        "remove": bool(values.get("remove", False)),
        "flagsProvided": "flags" in values and values["flags"] is not None,
        "behaviorProvided": "behaviour_flags" in values
        and values["behaviour_flags"] is not None,
    }
    if "actor_id" in values and values["actor_id"] is not None:
        out["actorId"] = _int_value(
            values["actor_id"], f"{field}.actorId", 0, 0xFFFFFFFF, "invalid_actor"
        )
    if "alias" in values and values["alias"] is not None:
        alias = values["alias"]
        if isinstance(alias, bool) or not isinstance(alias, (int, str)):
            raise _error(
                f"{field}.alias must be an alias id integer or alias name string.",
                "invalid_actor_link",
                field=f"{field}.alias",
            )
        if isinstance(alias, int):
            if alias < 0:
                raise _error(
                    f"{field}.alias id must be non-negative.",
                    "invalid_actor_link",
                    field=f"{field}.alias",
                )
            out["aliasToken"] = int(alias)
        else:
            if not alias.strip() or "$" in alias and alias.strip().startswith("$"):
                raise _error(
                    f"{field}.alias must be an alias name, not a symbol or empty string.",
                    "invalid_actor_link",
                    field=f"{field}.alias",
                )
            out["aliasToken"] = alias.strip()
    if "npc" in values and values["npc"] is not None:
        out["npcToken"] = _dlg._extract_reference_token(
            values["npc"],
            field=f"{field}.npc",
            label="Actor NPC",
        )
    if "flags" in values and values["flags"] is not None:
        out["flags"] = _dlg._parse_flags(
            values["flags"],
            ACTOR_FLAG_BITS,
            0xFFFFFFFF,
            f"{field}.flags",
            code="invalid_actor",
        )
    if "behaviour_flags" in values and values["behaviour_flags"] is not None:
        out["behaviourFlags"] = _dlg._parse_flags(
            values["behaviour_flags"],
            ACTOR_BEHAVIOUR_BITS,
            0xFFFFFFFF,
            f"{field}.behaviour_flags",
            code="invalid_actor",
        )
    if not for_edit:
        if out["actorId"] is None and out["aliasToken"] is _UNSET and out["npcToken"] is _UNSET:
            raise _error(
                f"{field} requires actor_id, alias, or npc.",
                "invalid_actor_link",
                field=field,
            )
    return out


def _parse_action_type(value: Any, *, field: str) -> int:
    if isinstance(value, bool):
        raise _error(
            f"{field} must be Dialogue, Package, Timer, or 0-2.",
            "invalid_action",
            field=field,
        )
    if isinstance(value, int):
        if value not in ACTION_TYPE_NAMES:
            raise _error(
                f"{field} action type {value} must be 0 (Dialogue), 1 (Package), or 2 (Timer).",
                "invalid_action",
                field=field,
                value=value,
            )
        return value
    if isinstance(value, str):
        key = _canon(value)
        if key in ACTION_TYPE_ALIASES:
            return ACTION_TYPE_ALIASES[key]
    raise _error(
        f"{field} must be Dialogue, Package, Timer, or 0-2.",
        "invalid_action",
        field=field,
        value=value,
    )


def _parse_emotion(value: Any, *, field: str) -> int:
    if isinstance(value, bool):
        raise _error(
            f"{field} must be an emotion name or 0-7.",
            "invalid_action",
            field=field,
        )
    if isinstance(value, int):
        if 0 <= value <= 7:
            return value
    elif isinstance(value, str):
        key = _canon(value)
        if key in EMOTION_ALIASES:
            return EMOTION_ALIASES[key]
    raise _error(
        f"{field} must be Neutral, Anger, Disgust, Fear, Sad, Happy, Surprise, Puzzled, or 0-7.",
        "invalid_action",
        field=field,
        value=value,
    )


def _normalize_action(
    spec: Any,
    *,
    index: int,
    field_prefix: str = "actions",
    for_edit: bool = False,
) -> dict[str, Any]:
    field = f"{field_prefix}[{index}]"
    if not isinstance(spec, dict):
        raise _error(
            f"{field} must be an object.",
            "invalid_action",
            field=field,
        )
    values: dict[str, Any] = {}
    for key, raw in spec.items():
        target = ACTION_KEY_ALIASES.get(_canon(key))
        if target is None:
            raise _error(
                f"{field} has unknown key {key!r}.",
                "invalid_action",
                field=field,
                key=str(key),
            )
        if target in values:
            raise _error(
                f"{field} sets {target} more than once.",
                "invalid_action",
                field=field,
            )
        values[target] = raw
    if not for_edit:
        for forbidden in ("existing", "position", "new", "remove"):
            if forbidden in values:
                raise _error(
                    f"{field}.{forbidden} is only valid for scene_edit.",
                    "invalid_action",
                    field=f"{field}.{forbidden}",
                )
    for unsupported in ("conditions", "fragments"):
        if unsupported in values and values[unsupported]:
            raise _error(
                f"{field}.{unsupported} is not representable in SCEN action subrecords. "
                "Put conditions on the scene or phase and fragments in scene VMAD phase fragments.",
                "unsupported_action_field",
                field=f"{field}.{unsupported}",
            )
    out: dict[str, Any] = {
        "present": set(values.keys()),
        "index": index,
        "type": None,
        "typeId": None,
        "name": None,
        "nameProvided": "name" in values,
        "actorId": None,
        "actorToken": _UNSET,
        "actionIndexProvided": "index" in values and values["index"] is not None,
        "indexValue": None,
        "flags": None,
        "startPhase": _UNSET,
        "endPhase": _UNSET,
        "topicRef": None,
        "topicToken": _UNSET,
        "responseToken": _UNSET,
        "headtrackToken": _UNSET,
        "loopingMax": None,
        "loopingMin": None,
        "emotionType": None,
        "emotionValue": None,
        "packages": [],
        "packageTokens": None,
        "durationSeconds": None,
        "new": bool(values.get("new", False)),
        "existing": values.get("existing", _UNSET),
        "position": values.get("position", _UNSET),
        "remove": bool(values.get("remove", False)),
    }
    if "type" in values and values["type"] is not None:
        out["typeId"] = _parse_action_type(values["type"], field=f"{field}.type")
    if "name" in values:
        if values["name"] is not None:
            if not isinstance(values["name"], str):
                raise _error(
                    f"{field}.name must be a string.",
                    "invalid_action",
                    field=f"{field}.name",
                )
            if "\x00" in values["name"]:
                raise _error(
                    f"{field}.name must not contain NUL characters.",
                    "invalid_action",
                    field=f"{field}.name",
                )
            out["name"] = values["name"]
    if "actor" in values and values["actor"] is not None:
        out["actorToken"] = values["actor"]
    if "actor_id" in values and values["actor_id"] is not None:
        actor_id = _int_value(
            values["actor_id"], f"{field}.actorId", -1, 0x7FFFFFFF, "invalid_action"
        )
        if out["actorToken"] is not _UNSET:
            raise _error(
                f"{field} cannot set both actor and actor_id.",
                "invalid_action",
                field=field,
            )
        out["actorToken"] = actor_id
    if "index" in values and values["index"] is not None:
        out["indexValue"] = _int_value(
            values["index"], f"{field}.index", 0, 0xFFFFFFFF, "invalid_action"
        )
    if "flags" in values and values["flags"] is not None:
        out["flags"] = _dlg._parse_flags(
            values["flags"],
            ACTION_FLAG_BITS,
            0xFFFFFFFF,
            f"{field}.flags",
            code="invalid_action",
        )
    if "start_phase" in values and values["start_phase"] is not None:
        out["startPhase"] = _int_value(
            values["start_phase"], f"{field}.startPhase", 0, 0xFFFFFFFF, "invalid_action"
        )
    if "end_phase" in values and values["end_phase"] is not None:
        out["endPhase"] = _int_value(
            values["end_phase"], f"{field}.endPhase", 0, 0xFFFFFFFF, "invalid_action"
        )
    if "topic" in values and values["topic"] is not None:
        out["topicToken"] = _dlg._extract_reference_token(
            values["topic"],
            field=f"{field}.topic",
            label="Dialogue topic",
        )
    if "response" in values and values["response"] is not None:
        out["responseToken"] = _dlg._extract_reference_token(
            values["response"],
            field=f"{field}.response",
            label="Dialogue response",
        )
    if "headtrack_actor_id" in values and values["headtrack_actor_id"] is not None:
        out["headtrackToken"] = _int_value(
            values["headtrack_actor_id"],
            f"{field}.headtrackActorId",
            -1,
            0x7FFFFFFF,
            "invalid_action",
        )
    if "looping_max" in values and values["looping_max"] is not None:
        out["loopingMax"] = _dlg._float32_value(
            values["looping_max"], f"{field}.loopingMax", "invalid_action"
        )
    if "looping_min" in values and values["looping_min"] is not None:
        out["loopingMin"] = _dlg._float32_value(
            values["looping_min"], f"{field}.loopingMin", "invalid_action"
        )
    if "emotion_type" in values and values["emotion_type"] is not None:
        out["emotionType"] = _parse_emotion(
            values["emotion_type"], field=f"{field}.emotionType"
        )
    if "emotion_value" in values and values["emotion_value"] is not None:
        out["emotionValue"] = _int_value(
            values["emotion_value"], f"{field}.emotionValue", 0, 0xFFFFFFFF, "invalid_action"
        )
    if "packages" in values and values["packages"] is not None:
        raw_packages = values["packages"]
        if not isinstance(raw_packages, list):
            raw_packages = [raw_packages]
        tokens = []
        for package_index, package in enumerate(raw_packages):
            tokens.append(
                _dlg._extract_reference_token(
                    package,
                    field=f"{field}.packages[{package_index}]",
                    label="Package",
                )
            )
        out["packageTokens"] = tokens
    if "duration_seconds" in values and values["duration_seconds"] is not None:
        out["durationSeconds"] = _dlg._float32_value(
            values["duration_seconds"],
            f"{field}.durationSeconds",
            "invalid_action",
        )
    # Infer type when omitted.
    type_id = out["typeId"]
    if type_id is None:
        if out["topicToken"] is not _UNSET or out["responseToken"] is not _UNSET:
            type_id = 0
        elif out["packageTokens"] is not None:
            type_id = 1
        elif out["durationSeconds"] is not None:
            type_id = 2
        elif for_edit and out["existing"] is not _UNSET:
            type_id = None
        else:
            raise _error(
                f"{field} requires type (Dialogue, Package, or Timer) or a type-specific field.",
                "invalid_action",
                field=f"{field}.type",
            )
    if type_id is not None:
        out["typeId"] = type_id
        out["type"] = ACTION_TYPE_NAMES[type_id]
    return out


def _normalize_scene_extra(
    *,
    scripts: Any,
    fragment_file: Any,
    vmad_operations: Any,
) -> dict[str, Any]:
    if fragment_file is not None and not isinstance(fragment_file, str):
        raise _error(
            "fragment_file must be a string.",
            "invalid_fragment",
            field="fragment_file",
        )
    if vmad_operations is None:
        vmad_operations = []
    if not isinstance(vmad_operations, list):
        raise _error(
            "vmad_operations must be a list of VMAD operation objects.",
            "invalid_operation",
            field="vmad_operations",
        )
    return {
        "scripts": scripts or [],
        "fragmentFile": fragment_file,
        "vmadOperations": copy.deepcopy(vmad_operations),
    }


def _normalize_behavior_settings(value: Any) -> list[int] | None:
    if value is None:
        return None
    if isinstance(value, list):
        if len(value) != 4:
            raise _error(
                "actor_behavior_settings list must have four values: death, combat, dialogue, observe_combat.",
                "invalid_actor_behavior",
                field="actor_behavior_settings",
            )
        items = dict(zip(BEHAVIOUR_SETTING_FIELDS, value))
    elif isinstance(value, dict):
        items = {}
        for key, raw in value.items():
            canon = _canon(key)
            matched = None
            for field in BEHAVIOUR_SETTING_FIELDS:
                if canon == _canon(field) or canon in (
                    "obscombat",
                    "observecombat",
                    "obsc",
                ) and field == "observe_combat":
                    matched = field
                    break
            if matched is None:
                raise _error(
                    f"actor_behavior_settings has unknown key {key!r}.",
                    "invalid_actor_behavior",
                    field="actor_behavior_settings",
                    key=str(key),
                )
            if matched in items:
                raise _error(
                    f"actor_behavior_settings sets {matched} more than once.",
                    "invalid_actor_behavior",
                    field="actor_behavior_settings",
                )
            items[matched] = raw
    else:
        raise _error(
            "actor_behavior_settings must be an object or a four-item list.",
            "invalid_actor_behavior",
            field="actor_behavior_settings",
        )
    out: list[int] = []
    for field in BEHAVIOUR_SETTING_FIELDS:
        raw = items.get(field, 0)
        allowed = BEHAVIOUR_ALLOWED_VALUES[field]
        if isinstance(raw, bool):
            parsed = None
        elif isinstance(raw, int):
            parsed = raw if raw in allowed else None
        elif isinstance(raw, str):
            parsed = BEHAVIOUR_SETTING_ALIASES.get(_canon(raw))
            if parsed is not None and parsed not in allowed:
                parsed = None
        else:
            parsed = None
        if parsed is None:
            raise _error(
                f"actor_behavior_settings.{field} value {raw!r} is invalid.",
                "invalid_actor_behavior",
                field=f"actor_behavior_settings.{field}",
                value=raw,
            )
        out.append(parsed)
    return out


# ---------------------------------------------------------------------------
# Reference helpers
# ---------------------------------------------------------------------------


def _raw_resolution(raw: int, masters: list[str], target_name: str) -> dict[str, Any]:
    origin, object_id = _records._record_origin(int(raw) & 0xFFFFFFFF, masters, target_name)
    return {
        "origin": origin,
        "objectId": object_id,
        "source": "raw",
        "resolved": True,
        "signature": None,
    }


def _ref_from_raw(raw: int | None, masters: list[str], target_name: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    return {"rawFixed": int(raw) & 0xFFFFFFFF}


def _ref_from_token(token: Any) -> dict[str, Any] | None:
    if token is None:
        return None
    return {"token": token, "resolution": None}


def _ref_from_resolution(resolution: dict[str, Any]) -> dict[str, Any]:
    return {"resolution": resolution}


def _resolve_ref(
    ref: dict[str, Any] | None,
    resolver: _dlg._DialogueResolver,
    *,
    field: str,
    expected: frozenset[str] | set[str] | None,
) -> dict[str, Any] | None:
    if ref is None:
        return None
    if "rawFixed" in ref:
        return ref
    token = ref.get("token")
    resolution = resolver.resolve(token, field=field, expected=expected)
    return {"resolution": resolution, "token": token}


def _ref_raw(
    ref: dict[str, Any] | None,
    masters: list[str],
    target_name: str,
    *,
    field: str,
) -> int | None:
    if ref is None:
        return None
    if "rawFixed" in ref:
        return int(ref["rawFixed"]) & 0xFFFFFFFF
    resolution = ref.get("resolution")
    if resolution is None:
        return None
    return _dlg._raw_for_masters(resolution, masters, target_name, field=field)


def _ref_report(
    ref: dict[str, Any] | None,
    masters: list[str],
    target_name: str,
    *,
    field: str,
) -> dict[str, Any] | None:
    if ref is None:
        return None
    if "rawFixed" in ref:
        raw = int(ref["rawFixed"]) & 0xFFFFFFFF
        origin, object_id = _records._record_origin(
            raw, masters, target_name
        )
        return {
            "formId": hex32(raw),
            "rawFormId": raw,
            "objectId": hex24(object_id),
            "origin": origin,
            "source": "existing",
        }
    resolution = ref.get("resolution")
    if resolution is None:
        return None
    raw = _dlg._raw_for_masters(resolution, masters, target_name, field=field)
    return _dlg._ref_info(resolution, raw)


def _encode_ref_or_raise(
    ref: dict[str, Any] | None,
    masters: list[str],
    target_name: str,
    *,
    field: str,
    required: bool = False,
) -> int | None:
    raw = _ref_raw(ref, masters, target_name, field=field)
    if raw is None and required:
        raise _error(
            f"{field} reference is missing.",
            "invalid_reference",
            field=field,
        )
    return raw


# ---------------------------------------------------------------------------
# VMAD helpers for SCEN
# ---------------------------------------------------------------------------


def _scene_vmad_ops(scene: dict[str, Any]) -> list[dict[str, Any]]:
    base = {
        "scripts": scene.get("scripts") or [],
        "fragmentFile": scene.get("fragmentFile"),
        "vmadOperations": scene.get("vmadOperations") or [],
    }
    try:
        ops = _dlg._vmad_ops_from_response(base, field_prefix="scene")
    except EditingError as exc:
        raise _wrap_editing(exc) from exc
    for fragment in scene.get("fragments") or []:
        op: dict[str, Any] = {
            "op": "add_fragment",
            "kind": fragment["kind"],
            "scriptName": fragment["scriptName"],
            "fragmentName": fragment["fragmentName"],
        }
        if fragment["kind"] == "phase":
            op["phase"] = fragment["phase"]
            op["phaseFlag"] = fragment["phaseFlag"]
        ops.append(op)
    return ops


def _validate_scene_vmad_ops(
    ops: list[dict[str, Any]],
    *,
    resolver: _dlg._DialogueResolver,
    existing_vmad: bytes | None,
) -> None:
    if not ops:
        return

    def dry_resolve(value: Any) -> tuple[int, dict[str, Any]]:
        resolution = resolver.resolve(value, field="scene.vmad")
        return 0, _dlg._resolution_summary(resolution)

    try:
        _vmad_edit.edit_vmad_bytes(
            existing_vmad,
            record_type=SCEN_SIGNATURE,
            operations=ops,
            resolve_object=dry_resolve,
        )
    except EditingError as exc:
        raise _wrap_editing(exc) from exc


def _build_scene_vmad(
    ops: list[dict[str, Any]],
    *,
    resolver: _dlg._DialogueResolver,
    existing_vmad: bytes | None,
    masters: list[str],
    target_name: str,
    scene_raw: int,
) -> dict[str, Any] | None:
    if not ops:
        return None

    def final_resolve(value: Any) -> tuple[int, dict[str, Any]]:
        resolution = resolver.resolve(value, field="scene.vmad")
        raw = _dlg._raw_for_masters(resolution, masters, target_name, field="scene.vmad")
        return raw, _dlg._resolution_summary(resolution)

    try:
        result = _vmad_edit.edit_vmad_bytes(
            existing_vmad,
            record_type=SCEN_SIGNATURE,
            operations=ops,
            resolve_object=final_resolve,
            record_form_id=scene_raw,
        )
    except EditingError as exc:
        raise _wrap_editing(exc) from exc
    return result


def _scene_vmad_report(vmad_bytes: bytes | None) -> dict[str, Any] | None:
    if vmad_bytes is None:
        return None
    try:
        parsed = parse_vmad(vmad_bytes, record_type=SCEN_SIGNATURE)
    except VmadError as exc:
        raise _error(
            f"Scene VMAD does not decode: {exc}",
            "draft_verification_failed",
        ) from exc
    fragments = parsed.get("fragments")
    frag = fragments if isinstance(fragments, dict) else {}
    entries = frag.get("fragments") or []
    scripts = []
    for script in parsed.get("scripts") or []:
        if not isinstance(script, dict):
            continue
        scripts.append(
            {
                "name": script.get("name"),
                "status": int(script.get("status", 0)),
                "properties": [
                    {
                        "name": prop.get("name"),
                        "type": prop.get("type"),
                        "value": prop.get("value"),
                    }
                    for prop in (script.get("properties") or [])
                    if isinstance(prop, dict)
                ],
            }
        )
    scene_fragments = []
    phase_fragments = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        item = {
            "kind": entry.get("kind"),
            "index": entry.get("index"),
            "scriptName": entry.get("scriptName"),
            "fragmentName": entry.get("fragmentName"),
        }
        if entry.get("kind") == "phase":
            item["phase"] = entry.get("phase", entry.get("index"))
            item["phaseFlag"] = entry.get("phaseFlag")
            phase_fragments.append(item)
        else:
            scene_fragments.append(item)
    return {
        "scripts": scripts,
        "fragmentFile": frag.get("fileName"),
        "fragmentFlags": frag.get("flags"),
        "fragmentVersion": frag.get("version"),
        "fragments": entries,
        "sceneFragments": scene_fragments,
        "phaseFragments": phase_fragments,
        "actionFragments": [],
    }


# ---------------------------------------------------------------------------
# Existing SCEN parser
# ---------------------------------------------------------------------------


def _decode_zstring(payload: bytes) -> str:
    return payload.split(b"\x00", 1)[0].decode("cp1252", "replace")


def _parse_scene_record(
    record: _records.RawRecord,
    *,
    masters: list[str],
    target_name: str,
) -> dict[str, Any]:
    subrecords = _records._record_subrecords(record)
    model: dict[str, Any] = {
        "editorId": None,
        "vmad": None,
        "flags": None,
        "phases": [],
        "actors": [],
        "actions": [],
        "questRaw": None,
        "lastActionIndex": None,
        "behaviorSettings": None,
        "conditions": [],
        "extra": [],
    }
    state = "top"
    current_phase: dict[str, Any] | None = None
    current_actor: dict[str, Any] | None = None
    current_action: dict[str, Any] | None = None
    current_condition: dict[str, Any] | None = None
    phase_marker_seen = 0
    for signature, payload in subrecords:
        if signature == b"EDID" and state == "top" and model["editorId"] is None:
            model["editorId"] = _decode_zstring(payload)
            continue
        if signature == b"VMAD" and state == "top" and model["vmad"] is None:
            model["vmad"] = payload
            continue
        if state in ("top", "after_action"):
            if signature == b"FNAM" and state == "top" and model["flags"] is None and len(payload) >= 4:
                model["flags"] = struct.unpack_from("<I", payload, 0)[0]
                continue
            if signature == b"HNAM":
                current_phase = {
                    "name": "",
                    "editorWidth": 0,
                    "startConditions": [],
                    "completionConditions": [],
                }
                model["phases"].append(current_phase)
                phase_marker_seen = 0
                state = "phase"
                continue
            if signature == b"ALID" and len(payload) >= 4 and state == "top":
                current_actor = {
                    "actorId": struct.unpack_from("<I", payload, 0)[0],
                    "flags": 0,
                    "behaviourFlags": 0,
                }
                model["actors"].append(current_actor)
                state = "actor"
                continue
            if signature == b"ANAM" and len(payload) == 2:
                type_id = struct.unpack_from("<H", payload, 0)[0]
                current_action = {
                    "typeId": type_id,
                    "type": ACTION_TYPE_NAMES.get(type_id, str(type_id)),
                    "name": None,
                    "actorId": None,
                    "index": None,
                    "flags": 0,
                    "startPhase": None,
                    "endPhase": None,
                    "topicRaw": None,
                    "headtrackActorId": None,
                    "loopingMax": None,
                    "loopingMin": None,
                    "emotionType": None,
                    "emotionValue": None,
                    "packageRaws": [],
                    "durationSeconds": None,
                }
                model["actions"].append(current_action)
                state = "action"
                continue
            if signature == b"NEXT":
                state = "after_action"
                continue
            if signature == b"PNAM" and len(payload) >= 4:
                model["questRaw"] = struct.unpack_from("<I", payload, 0)[0]
                continue
            if signature == b"INAM" and len(payload) >= 4 and state == "after_action":
                model["lastActionIndex"] = struct.unpack_from("<I", payload, 0)[0]
                continue
            if signature == b"INAM" and len(payload) >= 4 and state == "top":
                model["lastActionIndex"] = struct.unpack_from("<I", payload, 0)[0]
                continue
            if signature == b"VNAM" and len(payload) >= 16:
                model["behaviorSettings"] = list(struct.unpack_from("<IIII", payload, 0))
                continue
            if signature in (b"CTDA", b"CIS1", b"CIS2"):
                if signature == b"CTDA" and len(payload) == 32:
                    current_condition = {
                        "raw": bytes(payload),
                        "cis1": None,
                        "cis2": None,
                        "report": _dlg._condition_report(payload),
                    }
                    model["conditions"].append(current_condition)
                elif signature == b"CIS1" and current_condition is not None:
                    current_condition["cis1"] = bytes(payload)
                elif signature == b"CIS2" and current_condition is not None:
                    current_condition["cis2"] = bytes(payload)
                continue
            model["extra"].append((signature, bytes(payload)))
            continue
        if state == "phase" and current_phase is not None:
            if signature == b"NAM0":
                current_phase["name"] = _decode_zstring(payload)
                continue
            if signature == b"NEXT":
                phase_marker_seen += 1
                current_condition = None
                continue
            if signature == b"WNAM" and len(payload) >= 4:
                current_phase["editorWidth"] = struct.unpack_from("<I", payload, 0)[0]
                continue
            if signature == b"HNAM":
                current_phase = None
                state = "top"
                continue
            if signature == b"CTDA" and len(payload) == 32:
                current_condition = {
                    "raw": bytes(payload),
                    "cis1": None,
                    "cis2": None,
                    "report": _dlg._condition_report(payload),
                }
                target = (
                    current_phase["startConditions"]
                    if phase_marker_seen == 0
                    else current_phase["completionConditions"]
                )
                target.append(current_condition)
                continue
            if signature == b"CIS1" and current_condition is not None:
                current_condition["cis1"] = bytes(payload)
                continue
            if signature == b"CIS2" and current_condition is not None:
                current_condition["cis2"] = bytes(payload)
                continue
            model["extra"].append((signature, bytes(payload)))
            continue
        if state == "actor" and current_actor is not None:
            if signature == b"ALID" and len(payload) >= 4:
                current_actor = {
                    "actorId": struct.unpack_from("<I", payload, 0)[0],
                    "flags": 0,
                    "behaviourFlags": 0,
                }
                model["actors"].append(current_actor)
                continue
            if signature == b"LNAM" and len(payload) >= 4:
                current_actor["flags"] = struct.unpack_from("<I", payload, 0)[0]
                continue
            if signature == b"DNAM" and len(payload) >= 4:
                current_actor["behaviourFlags"] = struct.unpack_from("<I", payload, 0)[0]
                continue
            if signature == b"ANAM" and len(payload) == 2:
                current_actor = None
                type_id = struct.unpack_from("<H", payload, 0)[0]
                current_action = {
                    "typeId": type_id,
                    "type": ACTION_TYPE_NAMES.get(type_id, str(type_id)),
                    "name": None,
                    "actorId": None,
                    "index": None,
                    "flags": 0,
                    "startPhase": None,
                    "endPhase": None,
                    "topicRaw": None,
                    "headtrackActorId": None,
                    "loopingMax": None,
                    "loopingMin": None,
                    "emotionType": None,
                    "emotionValue": None,
                    "packageRaws": [],
                    "durationSeconds": None,
                }
                model["actions"].append(current_action)
                state = "action"
                continue
            if signature == b"NEXT":
                current_actor = None
                state = "after_action"
                continue
            if signature in (b"PNAM", b"INAM", b"VNAM", b"CTDA", b"CIS1", b"CIS2"):
                current_actor = None
                state = "after_action"
                if signature == b"PNAM" and len(payload) >= 4:
                    model["questRaw"] = struct.unpack_from("<I", payload, 0)[0]
                elif signature == b"INAM" and len(payload) >= 4:
                    model["lastActionIndex"] = struct.unpack_from("<I", payload, 0)[0]
                elif signature == b"VNAM" and len(payload) >= 16:
                    model["behaviorSettings"] = list(
                        struct.unpack_from("<IIII", payload, 0)
                    )
                elif signature == b"CTDA" and len(payload) == 32:
                    current_condition = {
                        "raw": bytes(payload),
                        "cis1": None,
                        "cis2": None,
                        "report": _dlg._condition_report(payload),
                    }
                    model["conditions"].append(current_condition)
                elif signature == b"CIS1" and current_condition is not None:
                    current_condition["cis1"] = bytes(payload)
                elif signature == b"CIS2" and current_condition is not None:
                    current_condition["cis2"] = bytes(payload)
                continue
            current_actor = None
            state = "top"
            model["extra"].append((signature, bytes(payload)))
            continue
        if state == "action" and current_action is not None:
            if signature == b"ANAM":
                if len(payload) == 2:
                    current_action = {
                        "typeId": struct.unpack_from("<H", payload, 0)[0],
                        "type": ACTION_TYPE_NAMES.get(
                            struct.unpack_from("<H", payload, 0)[0], "Unknown"
                        ),
                        "name": None,
                        "actorId": None,
                        "index": None,
                        "flags": 0,
                        "startPhase": None,
                        "endPhase": None,
                        "topicRaw": None,
                        "headtrackActorId": None,
                        "loopingMax": None,
                        "loopingMin": None,
                        "emotionType": None,
                        "emotionValue": None,
                        "packageRaws": [],
                        "durationSeconds": None,
                    }
                    model["actions"].append(current_action)
                    continue
                current_action = None
                state = "after_action"
                continue
            if signature == b"NAM0":
                current_action["name"] = _decode_zstring(payload)
                continue
            if signature == b"ALID" and len(payload) >= 4:
                current_action["actorId"] = struct.unpack_from("<i", payload, 0)[0]
                continue
            if signature == b"INAM" and len(payload) >= 4:
                current_action["index"] = struct.unpack_from("<I", payload, 0)[0]
                continue
            if signature == b"FNAM" and len(payload) >= 4:
                current_action["flags"] = struct.unpack_from("<I", payload, 0)[0]
                continue
            if signature == b"SNAM" and len(payload) >= 4:
                if current_action["typeId"] == 2 and current_action["endPhase"] is not None:
                    current_action["durationSeconds"] = struct.unpack_from("<f", payload, 0)[0]
                else:
                    current_action["startPhase"] = struct.unpack_from("<I", payload, 0)[0]
                continue
            if signature == b"ENAM" and len(payload) >= 4:
                current_action["endPhase"] = struct.unpack_from("<I", payload, 0)[0]
                continue
            if signature == b"DATA" and len(payload) >= 4:
                current_action["topicRaw"] = struct.unpack_from("<I", payload, 0)[0]
                continue
            if signature == b"HTID" and len(payload) >= 4:
                current_action["headtrackActorId"] = struct.unpack_from("<i", payload, 0)[0]
                continue
            if signature == b"DMAX" and len(payload) >= 4:
                current_action["loopingMax"] = struct.unpack_from("<f", payload, 0)[0]
                continue
            if signature == b"DMIN" and len(payload) >= 4:
                current_action["loopingMin"] = struct.unpack_from("<f", payload, 0)[0]
                continue
            if signature == b"DEMO" and len(payload) >= 4:
                current_action["emotionType"] = struct.unpack_from("<I", payload, 0)[0]
                continue
            if signature == b"DEVA" and len(payload) >= 4:
                current_action["emotionValue"] = struct.unpack_from("<I", payload, 0)[0]
                continue
            if signature == b"PNAM" and len(payload) >= 4:
                current_action["packageRaws"].append(struct.unpack_from("<I", payload, 0)[0])
                continue
            current_action = None
            state = "top"
            model["extra"].append((signature, bytes(payload)))
            continue
    return model


# ---------------------------------------------------------------------------
# Quest alias data and actor / dialogue resolution
# ---------------------------------------------------------------------------


def _load_quest_aliases(
    quest_resolution: dict[str, Any] | None,
    *,
    base_plugin: _records.ParsedPlugin,
    base_masters: list[str],
    target_name: str,
    localized: bool,
) -> dict[str, Any] | None:
    if quest_resolution is None:
        return None
    origin = str(quest_resolution.get("origin") or "")
    object_id = quest_resolution.get("objectId")
    if object_id is None:
        return None
    if origin.casefold() != target_name.casefold():
        return {
            "available": False,
            "aliases": [],
            "byId": {},
            "byName": {},
            "byRef": {},
        }
    record = _dlg._find_record_by_identity(
        base_plugin,
        origin=target_name,
        object_id=int(object_id),
        signature=b"QUST",
        masters=base_masters,
        target_name=target_name,
    )
    if record is None:
        return {
            "available": False,
            "aliases": [],
            "byId": {},
            "byName": {},
            "byRef": {},
        }
    try:
        parsed = _quests._parse_qust_record(record, localized=localized)
    except EditingError:
        return {
            "available": False,
            "aliases": [],
            "byId": {},
            "byName": {},
            "byRef": {},
        }
    aliases = []
    by_id: dict[int, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    by_ref: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for alias in parsed.get("aliases") or []:
        alias_id = int(alias.get("aliasId", 0))
        entry = {
            "aliasId": alias_id,
            "name": alias.get("name"),
            "type": alias.get("type"),
            "uniqueActor": alias.get("uniqueActor"),
            "forcedReference": alias.get("forcedReference"),
        }
        aliases.append(entry)
        by_id[alias_id] = entry
        if entry["name"]:
            by_name.setdefault(str(entry["name"]).casefold(), entry)
        for key in ("uniqueActor", "forcedReference"):
            raw_token = alias.get(key)
            if isinstance(raw_token, dict) and "__rawFormId" in raw_token:
                raw = int(raw_token["__rawFormId"]) & 0xFFFFFFFF
                if raw == 0:
                    continue
                ref_origin, ref_object = _records._record_origin(
                    raw, base_masters, target_name
                )
                by_ref.setdefault((ref_origin.casefold(), ref_object), []).append(entry)
    return {
        "available": True,
        "aliases": aliases,
        "byId": by_id,
        "byName": by_name,
        "byRef": by_ref,
    }


def _resolve_actor_specs(
    actors: list[dict[str, Any]],
    *,
    resolver: _dlg._DialogueResolver,
    quest_ref: dict[str, Any] | None,
    quest_resolution: dict[str, Any] | None,
    quest_aliases: dict[str, Any] | None,
    field_prefix: str = "actors",
    field_start: int = 0,
) -> None:
    for index, actor in enumerate(actors):
        if actor.get("remove"):
            continue
        field = f"{field_prefix}[{index + field_start}]"
        alias_id: int | None = None
        alias_name: str | None = None
        via: str | None = None
        npc_resolution: dict[str, Any] | None = None
        npc_key: tuple[str, int] | None = None
        alias_token = actor.get("aliasToken", _UNSET)
        npc_token = actor.get("npcToken", _UNSET)
        if quest_ref is None and (alias_token is not _UNSET or npc_token is not _UNSET):
            raise _error(
                f"{field} links an alias or NPC, but the scene has no quest reference.",
                "invalid_actor_link",
                field=field,
            )
        if alias_token is not _UNSET:
            if isinstance(alias_token, int):
                alias_id = int(alias_token)
                alias_name = f"alias {alias_id}"
                via = "aliasId"
                if quest_aliases and quest_aliases.get("available"):
                    if alias_id not in quest_aliases["byId"]:
                        raise _error(
                            f"{field}.alias id {alias_id} does not exist on the linked quest.",
                            "invalid_actor_link",
                            field=f"{field}.alias",
                            aliasId=alias_id,
                        )
                    alias_name = quest_aliases["byId"][alias_id].get("name") or alias_name
            else:
                if not quest_aliases or not quest_aliases.get("available"):
                    raise _error(
                        f"{field}.alias name {alias_token!r} cannot be resolved because the linked quest is not in the target plugin.",
                        "invalid_actor_link",
                        field=f"{field}.alias",
                        value=alias_token,
                    )
                entry = quest_aliases["byName"].get(str(alias_token).casefold())
                if entry is None:
                    raise _error(
                        f"{field}.alias name {alias_token!r} does not exist on the linked quest.",
                        "invalid_actor_link",
                        field=f"{field}.alias",
                        value=alias_token,
                    )
                alias_id = int(entry["aliasId"])
                alias_name = entry.get("name")
                via = "aliasName"
        if npc_token is not _UNSET:
            npc_resolution = resolver.resolve(
                npc_token,
                field=f"{field}.npc",
                expected=frozenset({"NPC_", "REFR", "ACHR", "PLYR"}),
            )
            if not quest_aliases or not quest_aliases.get("available"):
                raise _error(
                    f"{field}.npc cannot be linked to a quest alias because the linked quest is not in the target plugin.",
                    "invalid_actor_link",
                    field=f"{field}.npc",
                )
            origin = str(npc_resolution.get("origin") or "")
            object_id = npc_resolution.get("objectId")
            if object_id is not None:
                npc_key = (origin.casefold(), int(object_id))
                matches = quest_aliases["byRef"].get(npc_key, [])
                if not matches:
                    raise _error(
                        f"{field}.npc {npc_token!r} does not match any actor alias on the linked quest.",
                        "invalid_actor_link",
                        field=f"{field}.npc",
                        value=npc_token,
                    )
                chosen = matches[0]
                matched_id = int(chosen["aliasId"])
                if alias_id is not None and alias_id != matched_id:
                    raise _error(
                        f"{field} alias id {alias_id} conflicts with the alias matched by the NPC reference ({matched_id}).",
                        "invalid_actor_link",
                        field=field,
                    )
                alias_id = matched_id
                alias_name = chosen.get("name")
                via = "npc"
        resolved_id = actor.get("actorId")
        if resolved_id is None:
            if alias_id is None:
                if actor.get("existing") is not _UNSET or actor.get("index") is not None and actor.get("for_edit"):
                    resolved_id = None
                else:
                    raise _error(
                        f"{field} requires actor_id, alias, or npc.",
                        "invalid_actor_link",
                        field=field,
                    )
            else:
                resolved_id = alias_id
        elif alias_id is not None and resolved_id != alias_id:
            raise _error(
                f"{field}.actor_id {resolved_id} conflicts with the linked alias id {alias_id}.",
                "invalid_actor_link",
                field=field,
            )
        if resolved_id is None:
            continue
        actor["actorId"] = int(resolved_id)
        actor["link"] = {
            "aliasId": alias_id if alias_id is not None else actor.get("actorId"),
            "aliasName": alias_name,
            "via": via,
            "npcResolution": npc_resolution,
        }
        actor["npcKey"] = npc_key


def _build_actor_maps(
    actors: list[dict[str, Any]],
) -> dict[str, Any]:
    by_id: dict[int, dict[str, Any]] = {}
    by_alias_id: dict[int, dict[str, Any]] = {}
    by_alias_name: dict[str, dict[str, Any]] = {}
    by_npc: dict[tuple[str, int], dict[str, Any]] = {}
    for actor in actors:
        actor_id = actor.get("actorId")
        if actor_id is None:
            continue
        by_id[int(actor_id)] = actor
        link = actor.get("link") or {}
        alias_id = link.get("aliasId")
        if alias_id is not None:
            by_alias_id.setdefault(int(alias_id), actor)
        if link.get("aliasName"):
            by_alias_name.setdefault(str(link["aliasName"]).casefold(), actor)
        if actor.get("npcKey"):
            by_npc.setdefault(actor["npcKey"], actor)
    return {
        "byId": by_id,
        "byAliasId": by_alias_id,
        "byAliasName": by_alias_name,
        "byNpc": by_npc,
    }


def _resolve_action_actor(
    action: dict[str, Any],
    *,
    actor_maps: dict[str, Any],
    resolver: _dlg._DialogueResolver,
    field: str,
) -> int | None:
    token = action.get("actorToken", _UNSET)
    if token is _UNSET:
        return action.get("actorId")
    if isinstance(token, bool):
        raise _error(
            f"{field}.actor must reference a declared scene actor.",
            "invalid_actor_link",
            field=field,
        )
    if isinstance(token, int):
        if token in actor_maps["byId"]:
            return int(token)
        if token in actor_maps["byAliasId"]:
            return int(actor_maps["byAliasId"][token]["actorId"])
        raise _error(
            f"{field}.actor {token} does not match a declared scene actor or quest alias actor.",
            "invalid_actor_link",
            field=field,
            value=token,
        )
    if isinstance(token, str):
        text = token.strip()
        if not text:
            raise _error(
                f"{field}.actor must not be empty.",
                "invalid_actor_link",
                field=field,
            )
        if text.lstrip("-").isdigit():
            number = int(text)
            return _resolve_action_actor(
                {**action, "actorToken": number},
                actor_maps=actor_maps,
                resolver=resolver,
                field=field,
            )
        match = actor_maps["byAliasName"].get(text.casefold())
        if match is not None:
            return int(match["actorId"])
        raise _error(
            f"{field}.actor {token!r} does not match a declared scene actor alias.",
            "invalid_actor_link",
            field=field,
            value=token,
        )
    npc_token = _dlg._extract_reference_token(token, field=f"{field}.actor", label="Actor")
    resolution = resolver.resolve(npc_token, field=f"{field}.actor")
    origin = str(resolution.get("origin") or "")
    object_id = resolution.get("objectId")
    if object_id is not None:
        match = actor_maps["byNpc"].get((origin.casefold(), int(object_id)))
        if match is not None:
            return int(match["actorId"])
    raise _error(
        f"{field}.actor {token!r} does not match a declared scene actor NPC link.",
        "invalid_actor_link",
        field=field,
    )


def _find_parent_topic_raw(
    plugin: _records.ParsedPlugin,
    info_resolution: dict[str, Any],
    *,
    masters: list[str],
    target_name: str,
) -> int | None:
    origin = str(info_resolution.get("origin") or "")
    object_id = info_resolution.get("objectId")
    if object_id is None:
        return None

    def walk(children: list[Any]) -> int | None:
        for child in children:
            if not isinstance(child, _records.RawGroup):
                continue
            if child.group_type == 0 and child.label == b"DIAL":
                for topic_child in child.children:
                    if not isinstance(topic_child, _records.RawGroup):
                        continue
                    if topic_child.group_type != 7 or len(topic_child.label) != 4:
                        continue
                    for info in topic_child.children:
                        if not isinstance(info, _records.RawRecord):
                            continue
                        if info.signature != b"INFO":
                            continue
                        rec_origin, rec_object = _records._record_origin(
                            info.form_id, masters, target_name
                        )
                        if (
                            rec_origin.casefold() == origin.casefold()
                            and rec_object == int(object_id)
                        ):
                            return struct.unpack("<I", topic_child.label)[0]
            nested = walk(child.children)
            if nested is not None:
                return nested
        return None

    return walk(plugin.children)


def _resolve_action_specs(
    actions: list[dict[str, Any]],
    *,
    resolver: _dlg._DialogueResolver,
    actor_maps: dict[str, Any],
    base_plugin: _records.ParsedPlugin,
    base_masters: list[str],
    target_name: str,
    phase_count: int,
    field_prefix: str = "actions",
    for_edit: bool = False,
) -> None:
    for index, action in enumerate(actions):
        if action.get("remove") or action.get("existing") is not _UNSET and action.get("typeId") is None and not action.get("new"):
            # Edit update of an existing action; resolve only fields that changed.
            pass
        field = f"{field_prefix}[{index}]"
        type_id = action.get("typeId")
        if type_id is not None:
            action["type"] = ACTION_TYPE_NAMES[type_id]
        # actor link
        if action.get("actorToken", _UNSET) is not _UNSET:
            action["actorId"] = _resolve_action_actor(
                action,
                actor_maps=actor_maps,
                resolver=resolver,
                field=field,
            )
        if action.get("actorId") is not None:
            if action["actorId"] not in actor_maps["byId"]:
                raise _error(
                    f"{field}.actor {action['actorId']} does not match a declared scene actor.",
                    "invalid_actor_link",
                    field=f"{field}.actor",
                    value=action["actorId"],
                )
        # phase links
        for key, label in (("startPhase", "startPhase"), ("endPhase", "endPhase")):
            value = action.get(key, _UNSET)
            if value is _UNSET or value is None:
                continue
            if phase_count == 0 or int(value) >= phase_count:
                raise _error(
                    f"{field}.{label} {value} is not a valid phase index; the scene has {phase_count} phase(s).",
                    "invalid_phase_link",
                    field=f"{field}.{label}",
                    value=value,
                    phaseCount=phase_count,
                )
        # headtrack actor
        ht_token = action.get("headtrackToken", _UNSET)
        if ht_token is not _UNSET and ht_token is not None:
            if isinstance(ht_token, int):
                if ht_token != -1 and ht_token not in actor_maps["byId"]:
                    raise _error(
                        f"{field}.headtrackActorId {ht_token} does not match a declared scene actor.",
                        "invalid_actor_link",
                        field=f"{field}.headtrackActorId",
                        value=ht_token,
                    )
                action["headtrackActorId"] = ht_token
        # dialogue links
        topic_token = action.get("topicToken", _UNSET)
        response_token = action.get("responseToken", _UNSET)
        if type_id is not None and type_id != 0:
            if topic_token is not _UNSET or response_token is not _UNSET:
                raise _error(
                    f"{field} sets a dialogue topic or response on a {action['type']} action.",
                    "invalid_action",
                    field=field,
                )
        if response_token is not _UNSET and response_token is not None:
            response_resolution = resolver.resolve(
                response_token,
                field=f"{field}.response",
                expected=frozenset({"INFO"}),
            )
            parent_raw = _find_parent_topic_raw(
                base_plugin,
                response_resolution,
                masters=base_masters,
                target_name=target_name,
            )
            if parent_raw is None:
                raise _error(
                    f"{field}.response {response_token!r} does not belong to a local DIAL topic in the target plugin.",
                    "invalid_dialogue_link",
                    field=f"{field}.response",
                    value=response_token,
                )
            topic_resolution = resolver.resolve(
                parent_raw,
                field=f"{field}.topic",
                expected=frozenset({"DIAL"}),
            )
            if topic_token is not _UNSET and topic_token is not None:
                explicit_topic = resolver.resolve(
                    topic_token,
                    field=f"{field}.topic",
                    expected=frozenset({"DIAL"}),
                )
                if (
                    str(explicit_topic.get("origin") or "").casefold()
                    != str(topic_resolution.get("origin") or "").casefold()
                    or int(explicit_topic.get("objectId") or -1)
                    != int(topic_resolution.get("objectId") or -2)
                ):
                    raise _error(
                        f"{field}.topic {topic_token!r} does not match the topic that owns response {response_token!r}.",
                        "invalid_dialogue_link",
                        field=f"{field}.topic",
                        value=topic_token,
                    )
                topic_resolution = explicit_topic
            action["topicRef"] = _ref_from_resolution(topic_resolution)
            action["responseRef"] = _ref_from_resolution(response_resolution)
        elif topic_token is not _UNSET and topic_token is not None:
            topic_resolution = resolver.resolve(
                topic_token,
                field=f"{field}.topic",
                expected=frozenset({"DIAL", "INFO"}),
            )
            if str(topic_resolution.get("signature") or "").upper() == "INFO":
                parent_raw = _find_parent_topic_raw(
                    base_plugin,
                    topic_resolution,
                    masters=base_masters,
                    target_name=target_name,
                )
                if parent_raw is None:
                    raise _error(
                        f"{field}.topic {topic_token!r} is an INFO response that does not belong to a local DIAL topic in the target plugin.",
                        "invalid_dialogue_link",
                        field=f"{field}.topic",
                        value=topic_token,
                    )
                parent_resolution = resolver.resolve(
                    parent_raw,
                    field=f"{field}.topic",
                    expected=frozenset({"DIAL"}),
                )
                action["topicRef"] = _ref_from_resolution(parent_resolution)
                action["responseRef"] = _ref_from_resolution(topic_resolution)
            else:
                action["topicRef"] = _ref_from_resolution(topic_resolution)
                action["responseRef"] = None
        elif action.get("topicRef") is None and action.get("topicRaw") is not None:
            action["topicRef"] = _ref_from_raw(
                int(action["topicRaw"]), base_masters, target_name
            )
        if type_id == 0 and action.get("topicRef") is None and action.get("topicRaw") is None:
            raise _error(
                f"{field} is a Dialogue action but has no topic or response link.",
                "invalid_dialogue_link",
                field=f"{field}.topic",
            )
        if type_id == 1:
            tokens = action.get("packageTokens")
            if tokens is not None:
                if not tokens:
                    raise _error(
                        f"{field}.packages must contain at least one PACK reference.",
                        "invalid_action",
                        field=f"{field}.packages",
                    )
                refs = []
                for package_index, token in enumerate(tokens):
                    resolution = resolver.resolve(
                        token,
                        field=f"{field}.packages[{package_index}]",
                        expected=frozenset({"PACK"}),
                    )
                    refs.append(_ref_from_resolution(resolution))
                action["packageRefs"] = refs
                action["packagesDirty"] = True
            elif action.get("packageRefs") is None:
                raws = action.get("packageRaws") or []
                if raws:
                    action["packageRefs"] = [
                        _ref_from_raw(raw, base_masters, target_name) for raw in raws
                    ]
                else:
                    if not for_edit or action.get("new"):
                        raise _error(
                            f"{field} is a Package action but has no package references.",
                            "invalid_action",
                            field=f"{field}.packages",
                        )
            elif not action.get("packageRefs"):
                raise _error(
                    f"{field} is a Package action but has no package references.",
                    "invalid_action",
                    field=f"{field}.packages",
                )
        if type_id == 2:
            if action.get("durationSeconds") is None:
                if not (for_edit and action.get("existing") is not _UNSET and not action.get("new")):
                    raise _error(
                        f"{field} is a Timer action but has no duration_seconds.",
                        "invalid_action",
                        field=f"{field}.durationSeconds",
                    )


def _resolve_conditions_in_list(
    conditions: list[dict[str, Any]],
    resolver: _dlg._DialogueResolver,
    field: str,
) -> list[dict[str, Any]]:
    out = []
    for index, cond in enumerate(conditions):
        if "raw" in cond:
            out.append(copy.deepcopy(cond))
            continue
        try:
            out.append(
                _dlg._resolve_condition_refs(
                    cond, resolver, field=f"{field}[{index}]"
                )
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
    return out


def _resolve_scene_conditions(
    scene: dict[str, Any],
    resolver: _dlg._DialogueResolver,
) -> None:
    scene["conditions"] = _resolve_conditions_in_list(
        scene.get("conditions") or [], resolver, "conditions"
    )
    for phase_index, phase in enumerate(scene.get("phases") or []):
        phase["startConditions"] = _resolve_conditions_in_list(
            phase.get("startConditions") or [],
            resolver,
            f"phases[{phase_index}].start_conditions",
        )
        phase["completionConditions"] = _resolve_conditions_in_list(
            phase.get("completionConditions") or [],
            resolver,
            f"phases[{phase_index}].completion_conditions",
        )


# ---------------------------------------------------------------------------
# Building subrecords and reports
# ---------------------------------------------------------------------------


def _encode_scene_condition(
    cond: dict[str, Any],
    *,
    masters: list[str],
    target_name: str,
    field: str,
) -> tuple[bytes, bytes | None, bytes | None]:
    if "raw" in cond:
        return bytes(cond["raw"]), cond.get("cis1"), cond.get("cis2")
    try:
        ctda, cis2 = _dlg._encode_condition(
            cond, masters=masters, target_name=target_name, field=field
        )
    except EditingError as exc:
        raise _wrap_editing(exc) from exc
    return ctda, cond.get("cis1"), cis2


def _condition_report(
    cond: dict[str, Any],
    *,
    masters: list[str],
    target_name: str,
    field: str,
) -> dict[str, Any]:
    if "raw" in cond:
        report = copy.deepcopy(cond.get("report") or _dlg._condition_report(cond["raw"]))
        cis1 = cond.get("cis1")
        cis2 = cond.get("cis2")
    else:
        report = copy.deepcopy(cond.get("report") or {})
        if not report:
            ctda, cis1, cis2 = _encode_scene_condition(
                cond, masters=masters, target_name=target_name, field=field
            )
            report = _dlg._condition_report(ctda)
        else:
            cis1 = cond.get("cis1")
            cis2 = cond.get("cis2")
    if cis1 is not None:
        report["parameter1String"] = bytes(cis1).rstrip(b"\x00").decode("cp1252", "replace")
    if cis2 is not None:
        report["parameter2String"] = bytes(cis2).rstrip(b"\x00").decode("cp1252", "replace")
    return report


def _append_condition_subrecords(
    out: list[tuple[bytes, bytes]],
    cond: dict[str, Any],
    *,
    masters: list[str],
    target_name: str,
    field: str,
) -> None:
    ctda, cis1, cis2 = _encode_scene_condition(
        cond, masters=masters, target_name=target_name, field=field
    )
    out.append((b"CTDA", ctda))
    if cis1 is not None:
        out.append((b"CIS1", bytes(cis1)))
    if cis2 is not None:
        out.append((b"CIS2", bytes(cis2)))


def _zstring(text: str, label: str) -> bytes:
    try:
        raw = text.encode("cp1252")
    except UnicodeEncodeError as exc:
        raise _error(
            f"{label} cannot be encoded as Windows-1252 text: {exc}",
            "invalid_text",
            field=label,
        ) from exc
    payload = raw + b"\x00"
    if len(payload) > MAX_SUBRECORD_BYTES:
        raise _error(
            f"{label} is too long for a subrecord.",
            "invalid_text",
            field=label,
        )
    return payload


def _build_scene_subrecords(
    spec: dict[str, Any],
    *,
    vmad_bytes: bytes | None,
    masters: list[str],
    target_name: str,
) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = []
    out.append((b"EDID", _zstring(spec["editorId"], "editor_id")))
    if vmad_bytes is not None:
        out.append((b"VMAD", bytes(vmad_bytes)))
    if spec.get("flags") is not None:
        out.append((b"FNAM", struct.pack("<I", int(spec["flags"]) & 0xFFFFFFFF)))
    # Phases
    for phase_index, phase in enumerate(spec.get("phases") or []):
        out.append((b"HNAM", b""))
        out.append(
            (b"NAM0", _zstring(phase.get("name") or f"Phase {phase_index + 1}", f"phases[{phase_index}].name"))
        )
        for cond_index, cond in enumerate(phase.get("startConditions") or []):
            _append_condition_subrecords(
                out,
                cond,
                masters=masters,
                target_name=target_name,
                field=f"phases[{phase_index}].start_conditions[{cond_index}]",
            )
        out.append((b"NEXT", b""))
        for cond_index, cond in enumerate(phase.get("completionConditions") or []):
            _append_condition_subrecords(
                out,
                cond,
                masters=masters,
                target_name=target_name,
                field=f"phases[{phase_index}].completion_conditions[{cond_index}]",
            )
        out.append((b"NEXT", b""))
        out.append(
            (
                b"WNAM",
                struct.pack("<I", int(phase.get("editorWidth", 0)) & 0xFFFFFFFF),
            )
        )
        out.append((b"HNAM", b""))
    # Actors
    for actor in spec.get("actors") or []:
        out.append((b"ALID", struct.pack("<I", int(actor["actorId"]) & 0xFFFFFFFF)))
        out.append((b"LNAM", struct.pack("<I", int(actor.get("flags", 0)) & 0xFFFFFFFF)))
        out.append(
            (b"DNAM", struct.pack("<I", int(actor.get("behaviourFlags", 0)) & 0xFFFFFFFF))
        )
    # Actions
    for action_index, action in enumerate(spec.get("actions") or []):
        type_id = int(action.get("typeId", 0))
        out.append((b"ANAM", struct.pack("<H", type_id)))
        if action.get("name") is not None:
            out.append((b"NAM0", _zstring(action["name"], f"actions[{action_index}].name")))
        if action.get("actorId") is not None:
            out.append((b"ALID", struct.pack("<i", int(action["actorId"]))))
        out.append(
            (
                b"INAM",
                struct.pack("<I", int(action.get("index", action_index)) & 0xFFFFFFFF),
            )
        )
        out.append(
            (b"FNAM", struct.pack("<I", int(action.get("flags") or 0) & 0xFFFFFFFF))
        )
        if action.get("startPhase") is not None:
            out.append(
                (b"SNAM", struct.pack("<I", int(action["startPhase"]) & 0xFFFFFFFF))
            )
        if action.get("endPhase") is not None:
            out.append(
                (b"ENAM", struct.pack("<I", int(action["endPhase"]) & 0xFFFFFFFF))
            )
        if type_id == 0:
            topic_raw = _encode_ref_or_raise(
                action.get("topicRef"),
                masters,
                target_name,
                field=f"actions[{action_index}].topic",
                required=True,
            )
            out.append((b"DATA", struct.pack("<I", int(topic_raw) & 0xFFFFFFFF)))
            if action.get("headtrackActorId") is not None:
                out.append(
                    (b"HTID", struct.pack("<i", int(action["headtrackActorId"])))
                )
            if action.get("loopingMax") is not None:
                out.append((b"DMAX", struct.pack("<f", float(action["loopingMax"]))))
            if action.get("loopingMin") is not None:
                out.append((b"DMIN", struct.pack("<f", float(action["loopingMin"]))))
            if action.get("emotionType") is not None:
                out.append((b"DEMO", struct.pack("<I", int(action["emotionType"]) & 0xFFFFFFFF)))
            if action.get("emotionValue") is not None:
                out.append((b"DEVA", struct.pack("<I", int(action["emotionValue"]) & 0xFFFFFFFF)))
        elif type_id == 1:
            for package_index, ref in enumerate(action.get("packageRefs") or []):
                raw = _encode_ref_or_raise(
                    ref,
                    masters,
                    target_name,
                    field=f"actions[{action_index}].packages[{package_index}]",
                    required=True,
                )
                out.append((b"PNAM", struct.pack("<I", int(raw) & 0xFFFFFFFF)))
        elif type_id == 2:
            out.append((b"SNAM", struct.pack("<f", float(action.get("durationSeconds") or 0.0))))
        out.append((b"ANAM", b""))
    # Top-level marker after actions.
    out.append((b"NEXT", b""))
    quest_raw = _encode_ref_or_raise(
        spec.get("questRef"),
        masters,
        target_name,
        field="quest",
        required=False,
    )
    if quest_raw is not None:
        out.append((b"PNAM", struct.pack("<I", int(quest_raw) & 0xFFFFFFFF)))
    if spec.get("lastActionIndex") is not None:
        out.append(
            (b"INAM", struct.pack("<I", int(spec["lastActionIndex"]) & 0xFFFFFFFF))
        )
    behavior = spec.get("behaviorSettings")
    if behavior is not None:
        out.append((b"VNAM", struct.pack("<IIII", *[int(v) & 0xFFFFFFFF for v in behavior])))
    for cond_index, cond in enumerate(spec.get("conditions") or []):
        _append_condition_subrecords(
            out,
            cond,
            masters=masters,
            target_name=target_name,
            field=f"conditions[{cond_index}]",
        )
    return out


def _action_report(
    action: dict[str, Any],
    *,
    order: int,
    masters: list[str],
    target_name: str,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "order": order,
        "type": action.get("type"),
        "typeId": action.get("typeId"),
        "name": action.get("name"),
        "actorId": action.get("actorId"),
        "index": action.get("index"),
        "flags": action.get("flags") or 0,
        "startPhase": action.get("startPhase"),
        "endPhase": action.get("endPhase"),
    }
    if action.get("typeId") == 0:
        report["topic"] = _ref_report(
            action.get("topicRef"), masters, target_name, field=f"actions[{order}].topic"
        )
        if action.get("responseRef") is not None:
            report["response"] = _ref_report(
                action.get("responseRef"),
                masters,
                target_name,
                field=f"actions[{order}].response",
            )
        if action.get("headtrackActorId") is not None:
            report["headtrackActorId"] = action.get("headtrackActorId")
        if action.get("loopingMax") is not None:
            report["loopingMax"] = action.get("loopingMax")
        if action.get("loopingMin") is not None:
            report["loopingMin"] = action.get("loopingMin")
        if action.get("emotionType") is not None:
            report["emotionType"] = EMOTION_NAMES.get(
                int(action["emotionType"]), action.get("emotionType")
            )
            report["emotionTypeId"] = int(action["emotionType"])
        if action.get("emotionValue") is not None:
            report["emotionValue"] = action.get("emotionValue")
    elif action.get("typeId") == 1:
        report["packages"] = [
            _ref_report(
                ref,
                masters,
                target_name,
                field=f"actions[{order}].packages[{package_index}]",
            )
            for package_index, ref in enumerate(action.get("packageRefs") or [])
        ]
    elif action.get("typeId") == 2:
        report["durationSeconds"] = action.get("durationSeconds")
    return report


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def _verify_scene_draft(
    draft: bytes,
    *,
    target_name: str,
    scene_raw: int,
    expected_spec: dict[str, Any],
    expected_subrecords: list[tuple[bytes, bytes]],
    localized: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    try:
        parsed = _records.parse_plugin_bytes(draft, name=target_name)
    except EditingError as exc:
        raise _error(
            f"Staged scene draft could not be reopened: {exc.message}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    found = _dlg._find_record_with_path(parsed, scene_raw, b"SCEN")
    if found is None:
        raise _error(
            "Staged scene draft is missing the SCEN record.",
            "draft_verification_failed",
            plugin=target_name,
            formId=hex32(scene_raw),
        )
    record, ancestors, _parent_children, _record_index = found
    if not ancestors or ancestors[0].label != SCEN_GROUP_LABEL or ancestors[0].group_type != 0:
        raise _error(
            "SCEN record is not inside the top-level SCEN group.",
            "draft_verification_failed",
            formId=hex32(scene_raw),
        )
    actual_subrecords = _records._record_subrecords(record)
    if actual_subrecords != expected_subrecords:
        actual_map: dict[bytes, int] = {}
        expected_map: dict[bytes, int] = {}
        for signature, _ in actual_subrecords:
            actual_map[signature] = actual_map.get(signature, 0) + 1
        for signature, _ in expected_subrecords:
            expected_map[signature] = expected_map.get(signature, 0) + 1
        raise _error(
            "Staged SCEN subrecords do not match the requested fields, actors, phases, actions, or order.",
            "draft_verification_failed",
            formId=hex32(scene_raw),
            actualSubrecords={
                key.decode("ascii", "replace"): value for key, value in actual_map.items()
            },
            expectedSubrecords={
                key.decode("ascii", "replace"): value for key, value in expected_map.items()
            },
        )

    import bethkit as bk

    findings: list[dict[str, Any]] = []
    verification: dict[str, Any] = {}
    try:
        with bk.Plugin.from_bytes(draft, bk.Game.SKYRIM_SE, name=target_name) as plugin:
            reopened = plugin.find_record(scene_raw)
            if reopened is None or bytes(reopened.signature) != b"SCEN":
                raise _error(
                    "bethkit could not reopen the SCEN record from the draft.",
                    "draft_verification_failed",
                    formId=hex32(scene_raw),
                )
            catalog = bk.SchemaCatalog.embedded()
            package = catalog.package(bk.Game.SKYRIM_SE)
            context = bk.SemanticContext(package)
            try:
                snapshot = context.snapshot(reopened, localized=plugin.is_localized)
                values = _dlg._snapshot_values(snapshot)
                validation = context.validate(
                    reopened,
                    localized=plugin.is_localized,
                    xedit_compatible=True,
                )
                for diagnostic in getattr(validation, "diagnostics", ()) or ():
                    severity = str(getattr(diagnostic, "severity", "warning"))
                    message = str(getattr(diagnostic, "message", "") or "")
                    code = str(getattr(diagnostic, "code", "") or "schema_diagnostic")
                    if severity == "error":
                        raise _error(
                            f"bethkit schema validation reported an error for the SCEN record: {message}",
                            "draft_verification_failed",
                            formId=hex32(scene_raw),
                            diagnostics=[message],
                        )
                    findings.append(
                        {
                            "severity": "info" if severity == "information" else "warning",
                            "kind": f"schema_{code}",
                            "code": code,
                            "message": message,
                            "signature": SCEN_SIGNATURE,
                            "formId": hex32(scene_raw),
                        }
                    )
                if values.get(SCENE_SCHEMA_PATHS["editorId"]) != expected_spec["editorId"]:
                    raise _error(
                        "bethkit schema decode reported an unexpected SCEN Editor ID.",
                        "draft_verification_failed",
                        formId=hex32(scene_raw),
                    )
                expected_flags = expected_spec.get("flags")
                decoded_flags = values.get(SCENE_SCHEMA_PATHS["flags"])
                if expected_flags is not None and decoded_flags != int(expected_flags):
                    raise _error(
                        "bethkit schema decode reported unexpected SCEN flags.",
                        "draft_verification_failed",
                        formId=hex32(scene_raw),
                    )
                if expected_flags is None and decoded_flags not in (None, 0):
                    raise _error(
                        "bethkit schema decode reported unexpected SCEN flags.",
                        "draft_verification_failed",
                        formId=hex32(scene_raw),
                    )
                expected_quest = expected_spec.get("questRef") is not None
                decoded_quest = values.get(SCENE_SCHEMA_PATHS["quest"])
                if expected_quest and decoded_quest in (None, 0):
                    raise _error(
                        "bethkit schema decode is missing the SCEN quest link.",
                        "draft_verification_failed",
                        formId=hex32(scene_raw),
                    )
                if not expected_quest and decoded_quest not in (None, 0):
                    raise _error(
                        "bethkit schema decode reported an unexpected SCEN quest link.",
                        "draft_verification_failed",
                        formId=hex32(scene_raw),
                    )
                last_action = expected_spec.get("lastActionIndex")
                decoded_last = values.get(SCENE_SCHEMA_PATHS["lastActionIndex"])
                if last_action is not None and decoded_last != int(last_action):
                    raise _error(
                        "bethkit schema decode reported an unexpected SCEN last action index.",
                        "draft_verification_failed",
                        formId=hex32(scene_raw),
                    )
                if last_action is None and decoded_last not in (None, 0):
                    raise _error(
                        "bethkit schema decode reported unexpected SCEN last action index.",
                        "draft_verification_failed",
                        formId=hex32(scene_raw),
                    )
            finally:
                context.close()
                package.close()
                catalog.close()
    except SceneAuthoringError:
        raise
    except Exception as exc:
        raise _error(
            f"bethkit could not reopen the staged scene draft: {exc}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc

    # Re-parse the reopened record to confirm ordered sections and links.
    reopened_model = _parse_scene_record(
        record, masters=[], target_name=target_name
    )
    if reopened_model["editorId"] != expected_spec["editorId"]:
        raise _error(
            "Reopened SCEN Editor ID does not match the requested value.",
            "draft_verification_failed",
            formId=hex32(scene_raw),
        )
    expected_phases = expected_spec.get("phases") or []
    if len(reopened_model["phases"]) != len(expected_phases):
        raise _error(
            "Reopened SCEN phase count does not match the requested phases.",
            "draft_verification_failed",
            formId=hex32(scene_raw),
        )
    for phase_index, (actual_phase, expected_phase) in enumerate(
        zip(reopened_model["phases"], expected_phases)
    ):
        if actual_phase["name"] != (
            expected_phase.get("name") or f"Phase {phase_index + 1}"
        ) or int(actual_phase.get("editorWidth", 0)) != int(
            expected_phase.get("editorWidth", 0)
        ):
            raise _error(
                "Reopened SCEN phase name, width, or order does not match the requested phases.",
                "draft_verification_failed",
                formId=hex32(scene_raw),
                phaseIndex=phase_index,
            )
        if len(actual_phase["startConditions"]) != len(
            expected_phase.get("startConditions") or []
        ) or len(actual_phase["completionConditions"]) != len(
            expected_phase.get("completionConditions") or []
        ):
            raise _error(
                "Reopened SCEN phase condition count does not match the requested phases.",
                "draft_verification_failed",
                formId=hex32(scene_raw),
                phaseIndex=phase_index,
            )
    expected_actors = expected_spec.get("actors") or []
    if len(reopened_model["actors"]) != len(expected_actors):
        raise _error(
            "Reopened SCEN actor count does not match the requested actors.",
            "draft_verification_failed",
            formId=hex32(scene_raw),
        )
    for actor_index, (actual_actor, expected_actor) in enumerate(
        zip(reopened_model["actors"], expected_actors)
    ):
        if (
            int(actual_actor["actorId"]) != int(expected_actor["actorId"])
            or int(actual_actor.get("flags", 0)) != int(expected_actor.get("flags", 0))
            or int(actual_actor.get("behaviourFlags", 0))
            != int(expected_actor.get("behaviourFlags", 0))
        ):
            raise _error(
                "Reopened SCEN actor ID, flags, behaviour flags, or order does not match the requested actors.",
                "draft_verification_failed",
                formId=hex32(scene_raw),
                actorIndex=actor_index,
            )
    expected_actions = expected_spec.get("actions") or []
    if len(reopened_model["actions"]) != len(expected_actions):
        raise _error(
            "Reopened SCEN action count does not match the requested actions.",
            "draft_verification_failed",
            formId=hex32(scene_raw),
        )
    for action_index, (actual_action, expected_action) in enumerate(
        zip(reopened_model["actions"], expected_actions)
    ):
        if (
            int(actual_action.get("typeId", 0)) != int(expected_action.get("typeId", 0))
            or int(actual_action.get("index", -1)) != int(expected_action.get("index", -2))
            or actual_action.get("actorId") != expected_action.get("actorId")
            or actual_action.get("startPhase") != expected_action.get("startPhase")
            or actual_action.get("endPhase") != expected_action.get("endPhase")
        ):
            raise _error(
                "Reopened SCEN action type, actor, phase links, index, or order does not match the requested actions.",
                "draft_verification_failed",
                formId=hex32(scene_raw),
                actionOrder=action_index,
            )
    if len(reopened_model["conditions"]) != len(expected_spec.get("conditions") or []):
        raise _error(
            "Reopened SCEN top-level condition count does not match the requested conditions.",
            "draft_verification_failed",
            formId=hex32(scene_raw),
        )
    if reopened_model.get("lastActionIndex") != expected_spec.get("lastActionIndex"):
        raise _error(
            "Reopened SCEN last action index does not match the requested actions.",
            "draft_verification_failed",
            formId=hex32(scene_raw),
        )
    vmad_bytes = None
    for signature, payload in expected_subrecords:
        if signature == b"VMAD":
            vmad_bytes = payload
            break
    vmad_report = _scene_vmad_report(vmad_bytes)
    verification = {
        "verified": True,
        "bethkitDecoded": True,
        "schemaErrors": [],
        "schemaWarnings": [item["message"] for item in findings],
        "scene": {
            "formId": hex32(scene_raw),
            "editorId": expected_spec["editorId"],
            "phaseCount": len(expected_spec.get("phases") or []),
            "actorCount": len(expected_spec.get("actors") or []),
            "actionCount": len(expected_spec.get("actions") or []),
            "lastActionIndex": expected_spec.get("lastActionIndex"),
        },
        "actors": [
            {
                "order": actor_index,
                "actorId": int(actor["actorId"]),
                "flags": int(actor.get("flags", 0)),
                "behaviourFlags": int(actor.get("behaviourFlags", 0)),
            }
            for actor_index, actor in enumerate(expected_spec.get("actors") or [])
        ],
        "phases": [
            {
                "order": phase_index,
                "name": phase.get("name") or f"Phase {phase_index + 1}",
                "editorWidth": int(phase.get("editorWidth", 0)),
                "startConditionCount": len(phase.get("startConditions") or []),
                "completionConditionCount": len(
                    phase.get("completionConditions") or []
                ),
            }
            for phase_index, phase in enumerate(expected_spec.get("phases") or [])
        ],
        "actions": [
            {
                "order": action_index,
                "type": action.get("type"),
                "typeId": action.get("typeId"),
                "index": action.get("index"),
                "actorId": action.get("actorId"),
                "startPhase": action.get("startPhase"),
                "endPhase": action.get("endPhase"),
            }
            for action_index, action in enumerate(expected_spec.get("actions") or [])
        ],
        "vmad": vmad_report,
    }
    return verification, findings


# ---------------------------------------------------------------------------
# Plan finalization
# ---------------------------------------------------------------------------


def _finalize_plan_result(
    *,
    report: dict[str, Any],
    metadata_key: str,
    state: dict[str, Any],
    target_path: Path,
    target_name: str,
    draft_bytes: bytes,
    operations: list[dict[str, Any]],
    final_masters: list[str],
    allocations: list[dict[str, Any]],
    symbolic_refs: list[dict[str, Any]],
    metadata: dict[str, Any],
    schema_findings: list[dict[str, Any]],
    verification: dict[str, Any],
    report_fields: dict[str, Any],
    summary_addition: str,
    plan_id: str | None,
    apply: bool,
    force: bool,
    home: str | Path | None,
    workspace: str | Path | None,
) -> dict[str, Any]:
    def decorate(preview: dict[str, Any], combined: dict[str, Any]) -> None:
        report["validation"] = combined
        preview[metadata_key] = report
        preview["scene"] = report.get("scene", report)
        for key in ("actors", "phases", "actions", "dialogueLinks", "verification"):
            if key in report:
                preview[key] = report[key]
        preview["validation"] = combined
        original = str(preview.get("summary") or "")
        preview["summary"] = f"{original}{summary_addition}".strip()

    if state["existingPlan"] is not None:
        result = append_plan_step(
            plan_id,
            target_path=target_path,
            draft_bytes=draft_bytes,
            operations=operations,
            masters=final_masters,
            form_id_allocations=allocations,
            symbolic_references=symbolic_refs,
            metadata=metadata,
            extra_findings=schema_findings,
            preview_update=decorate,
            home=home,
            workspace=workspace,
            apply=False,
            force=force,
        )
        combined_validation = result.get("validation") or validation_result(
            schema_findings
        )
        report["validation"] = combined_validation
        metadata[metadata_key] = report
        updated = update_plan(
            plan_id,
            preview=result.get("preview"),
            validation=combined_validation,
            metadata=metadata,
            home=home,
        )
        if apply:
            applied = apply_plan(
                plan_id, home=home, workspace=workspace, force=force
            )
            final = dict(applied)
            final["preview"] = updated.get("preview")
            final["metadata"] = metadata
            final["validation"] = combined_validation
        else:
            final = dict(updated)
    else:
        try:
            plan = create_plan(
                target_path,
                draft_bytes=draft_bytes,
                operations=operations,
                masters=final_masters,
                form_id_allocations=allocations,
                symbolic_references=symbolic_refs,
                metadata=metadata,
                home=home,
                workspace=workspace,
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        base_findings = list((plan.get("validation") or {}).get("findings") or [])
        combined_validation = validation_result(
            base_findings + list(schema_findings)
        )
        preview = dict(plan.get("preview") or {})
        decorate(preview, combined_validation)
        report["validation"] = combined_validation
        metadata[metadata_key] = report
        updated = update_plan(
            plan["planId"],
            preview=preview,
            validation=combined_validation,
            metadata=metadata,
            home=home,
        )
        if apply:
            applied = apply_plan(
                plan["planId"], home=home, workspace=workspace, force=force
            )
            final = dict(applied)
            final["preview"] = preview
            final["metadata"] = metadata
            final["validation"] = combined_validation
        else:
            final = dict(updated)
    final.update(report_fields)
    final["verification"] = verification
    final["mastersBefore"] = report["mastersBefore"]
    final["mastersAfter"] = report["mastersAfter"]
    final["addedMasters"] = report["addedMasters"]
    final["formIdAllocations"] = allocations
    final["symbolicReferences"] = symbolic_refs
    final["schemaDecoded"] = True
    final["schemaError"] = None
    final["schemaWarnings"] = report["schemaWarnings"]
    final["schemaFindings"] = schema_findings
    final["preview"] = final.get("preview", updated.get("preview"))
    if final.get("metadata") is None:
        final["metadata"] = metadata
    return final


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


def _prepare_scene_spec(
    *,
    editor_id: Any,
    flags: Any,
    quest: Any,
    actors: Any,
    phases: Any,
    actions: Any,
    conditions: Any,
    actor_behavior_settings: Any,
    scripts: Any,
    fragments: Any,
    fragment_file: Any,
    vmad_operations: Any,
    localized: bool,
) -> dict[str, Any]:
    try:
        clean_editor = _dlg._normalize_editor_id(editor_id)
    except EditingError as exc:
        raise _wrap_editing(exc) from exc
    if actors is None:
        actors = []
    if phases is None:
        phases = []
    if actions is None:
        actions = []
    if not isinstance(actors, list):
        raise _error("actors must be a list of actor objects.", "invalid_actor", field="actors")
    if not isinstance(phases, list):
        raise _error("phases must be a list of phase objects.", "invalid_phase", field="phases")
    if not isinstance(actions, list):
        raise _error("actions must be a list of action objects.", "invalid_action", field="actions")
    phase_norms = []
    for index, spec in enumerate(phases):
        phase = _normalize_phase(spec, index=index, field_prefix="phases", for_create=True)
        phase.setdefault("name", f"Phase {index + 1}")
        phase.setdefault("namePayload", phase["name"].encode("cp1252") + b"\x00")
        phase.setdefault("editorWidth", 0)
        phase.setdefault("startConditions", [])
        phase.setdefault("completionConditions", [])
        phase_norms.append(phase)
    actor_norms = [
        _normalize_actor(spec, index=index, field_prefix="actors", for_edit=False)
        for index, spec in enumerate(actors)
    ]
    action_norms = [
        _normalize_action(spec, index=index, field_prefix="actions", for_edit=False)
        for index, spec in enumerate(actions)
    ]
    for order, action in enumerate(action_norms):
        if not action["actionIndexProvided"]:
            action["index"] = order
        else:
            action["index"] = action["indexValue"]
    # default phases for actions when phases exist
    for action in action_norms:
        if action["startPhase"] is _UNSET:
            action["startPhase"] = 0 if phase_norms else None
        if action["endPhase"] is _UNSET:
            action["endPhase"] = 0 if phase_norms else None
    flags_value = (
        _dlg._parse_flags(
            flags,
            SCENE_FLAG_BITS,
            0xFFFFFFFF,
            "flags",
            code="invalid_scene_flags",
            default=0,
        )
        if flags is not None
        else 0
    )
    return {
        "editorId": clean_editor,
        "flags": flags_value,
        "questRef": _ref_from_token(quest) if quest is not None else None,
        "phases": phase_norms,
        "actors": actor_norms,
        "actions": action_norms,
        "conditions": _normalize_condition_list(conditions, field="conditions"),
        "behaviorSettings": _normalize_behavior_settings(actor_behavior_settings),
        "scripts": scripts or [],
        "fragments": _normalize_scene_fragments(fragments),
        "fragmentFile": fragment_file,
        "vmadOperations": copy.deepcopy(vmad_operations or []),
        "lastActionIndex": None,
        "existingVmad": None,
    }


def _validate_scene_links(
    spec: dict[str, Any],
    *,
    resolver: _dlg._DialogueResolver,
    base_plugin: _records.ParsedPlugin,
    base_masters: list[str],
    target_name: str,
    localized: bool,
) -> None:
    spec["questRef"] = _resolve_ref(
        spec.get("questRef"),
        resolver,
        field="quest",
        expected=frozenset({"QUST"}),
    )
    quest_resolution = (
        spec["questRef"].get("resolution") if spec.get("questRef") else None
    )
    quest_aliases = _load_quest_aliases(
        quest_resolution,
        base_plugin=base_plugin,
        base_masters=base_masters,
        target_name=target_name,
        localized=localized,
    )
    _resolve_actor_specs(
        spec["actors"],
        resolver=resolver,
        quest_ref=spec.get("questRef"),
        quest_resolution=quest_resolution,
        quest_aliases=quest_aliases,
    )
    # duplicate actor ids
    seen_actors: set[int] = set()
    for index, actor in enumerate(spec["actors"]):
        actor_id = actor.get("actorId")
        if actor_id is None:
            continue
        if int(actor_id) in seen_actors:
            raise _error(
                f"Duplicate scene actor ID {actor_id}.",
                "duplicate_actor",
                field=f"actors[{index}].actor_id",
                actorId=actor_id,
            )
        seen_actors.add(int(actor_id))
    actor_maps = _build_actor_maps(spec["actors"])
    _resolve_action_specs(
        spec["actions"],
        resolver=resolver,
        actor_maps=actor_maps,
        base_plugin=base_plugin,
        base_masters=base_masters,
        target_name=target_name,
        phase_count=len(spec.get("phases") or []),
        field_prefix="actions",
        for_edit=False,
    )
    seen_actions: set[int] = set()
    for index, action in enumerate(spec["actions"]):
        if action["index"] in seen_actions:
            raise _error(
                f"Duplicate scene action index {action['index']}.",
                "duplicate_action",
                field=f"actions[{index}].index",
                index=action["index"],
            )
        seen_actions.add(int(action["index"]))
    for frag_index, fragment in enumerate(spec.get("fragments") or []):
        if fragment["kind"] == "phase":
            if int(fragment["phase"]) >= len(spec.get("phases") or []):
                raise _error(
                    f"fragments[{frag_index}].phase {fragment['phase']} is not a valid phase index; the scene has {len(spec.get('phases') or [])} phase(s).",
                    "invalid_phase_link",
                    field=f"fragments[{frag_index}].phase",
                    value=fragment["phase"],
                    phaseCount=len(spec.get("phases") or []),
                )
    _resolve_scene_conditions(spec, resolver)
    ops = _scene_vmad_ops(spec)
    spec["vmadOps"] = ops
    _validate_scene_vmad_ops(
        ops,
        resolver=resolver,
        existing_vmad=spec.get("existingVmad"),
    )
    if spec["actions"]:
        spec["lastActionIndex"] = int(spec["actions"][-1]["index"])
    else:
        spec["lastActionIndex"] = None


def create_scene(
    target: str | Path,
    *,
    editor_id: Any = None,
    flags: Any = None,
    quest: Any = None,
    actors: Any = None,
    phases: Any = None,
    actions: Any = None,
    conditions: Any = None,
    actor_behavior_settings: Any = None,
    scripts: Any = None,
    fragments: Any = None,
    fragment_file: Any = None,
    vmad_operations: Any = None,
    form_id: str | int | None = None,
    symbol: str | None = None,
    masters: list[str] | None = None,
    plan_id: str | None = None,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    resolve_form_id: Callable[[Any], Any] | None = None,
    lookup_record: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Plan or create a SCEN record with ordered actors, phases, and actions.

    The default returns a pending plan preview and writes nothing. Pass
    ``apply=True`` to apply the plan once after bethkit verification. Actors,
    phases, and actions keep list order. Symbolic references resolve records
    created in the same plan. Invalid references or links fail before any plan
    or target file changes.
    """
    _dlg._validate_common_flags(apply, force, allow_official_master)
    if symbol is not None:
        try:
            clean_symbol = _new_records._normalize_symbol(symbol)
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
    else:
        clean_symbol = None
    if vmad_operations is not None and not isinstance(vmad_operations, list):
        raise _error(
            "vmad_operations must be a list of VMAD operation objects.",
            "invalid_operation",
            field="vmad_operations",
        )
    if fragment_file is not None and not isinstance(fragment_file, str):
        raise _error(
            "fragment_file must be a string.",
            "invalid_fragment",
            field="fragment_file",
        )
    with EDIT_LOCK:
        target_path = _dlg._resolve_target(
            target,
            allow_official_master=allow_official_master,
            workspace=workspace,
        )
        target_name = target_path.name
        state = _dlg._load_base_state(
            target_path, plan_id=plan_id, home=home, workspace=workspace
        )
        base_bytes = state["baseBytes"]
        base_plugin = _dlg._parse_base_plugin(base_bytes, target_name, target_path)
        base_masters = list(base_plugin.masters)
        localized = bool(
            _new_records._plugin_flags(base_plugin) & LOCALIZED_FLAG
        )
        lookup = resolve_form_id or lookup_record
        spec = _prepare_scene_spec(
            editor_id=editor_id,
            flags=flags,
            quest=quest,
            actors=actors,
            phases=phases,
            actions=actions,
            conditions=conditions,
            actor_behavior_settings=actor_behavior_settings,
            scripts=scripts,
            fragments=fragments,
            fragment_file=fragment_file,
            vmad_operations=vmad_operations,
            localized=localized,
        )
        new_symbols: list[tuple[str, str]] = []
        if clean_symbol:
            new_symbols.append((clean_symbol, "symbol"))
        _dlg._check_duplicate_symbols(state["symbolicRefs"], new_symbols)
        pending_entries = _dlg._pending_symbol_entries(
            target_name=target_name,
            records=[
                {
                    "symbol": clean_symbol,
                    "signature": SCEN_SIGNATURE,
                    "editorId": spec["editorId"],
                }
            ],
        )
        # Pass 1: validate all references and VMAD operations before writing.
        resolver = _dlg._DialogueResolver(
            base_plugin=base_plugin,
            target_name=target_name,
            symbolic_refs=state["symbolicRefs"],
            lookup=lookup,
            pending_symbols=pending_entries,
        )
        _validate_scene_links(
            spec,
            resolver=resolver,
            base_plugin=base_plugin,
            base_masters=base_masters,
            target_name=target_name,
            localized=localized,
        )
        origins = resolver.external_origins()
        try:
            extra_masters = _dlg._collect_extra_masters(
                base_masters, target_name, masters, origins
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        final_masters = list(base_masters) + extra_masters
        try:
            object_ids = _dlg._assign_object_ids(
                base_plugin,
                target_name,
                [form_id],
                field_prefixes=["scene"],
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        object_id = int(object_ids[0])
        _dlg._update_pending_symbols(
            pending_entries,
            {clean_symbol: object_id} if clean_symbol else {},
            final_masters=final_masters,
        )
        # Pass 2: final resolution with assigned FormID and masters.
        resolver = _dlg._DialogueResolver(
            base_plugin=base_plugin,
            target_name=target_name,
            symbolic_refs=state["symbolicRefs"],
            lookup=lookup,
            pending_symbols=pending_entries,
        )
        _validate_scene_links(
            spec,
            resolver=resolver,
            base_plugin=base_plugin,
            base_masters=base_masters,
            target_name=target_name,
            localized=localized,
        )
        self_slot = len(final_masters)
        scene_raw = ((self_slot & 0xFF) << 24) | object_id
        vmad_result = _build_scene_vmad(
            spec["vmadOps"],
            resolver=resolver,
            existing_vmad=None,
            masters=final_masters,
            target_name=target_name,
            scene_raw=scene_raw,
        )
        vmad_bytes = vmad_result["vmadBytes"] if vmad_result is not None else None
        vmad_report = _scene_vmad_report(vmad_bytes)
        expected_subrecords = _build_scene_subrecords(
            spec,
            vmad_bytes=vmad_bytes,
            masters=final_masters,
            target_name=target_name,
        )
        working = _records.parse_plugin_bytes(base_bytes, name=target_name)
        try:
            _dlg._apply_masters_to_plugin(
                working,
                base_masters=base_masters,
                final_masters=final_masters,
                target_name=target_name,
                base_bytes=base_bytes,
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        if final_masters != base_masters:
            _new_records._remap_plan_entries(
                state["allocations"],
                state["symbolicRefs"],
                state["operations"],
                len(base_masters),
                len(final_masters),
            )
        top_group = _records._find_or_create_group(
            working.children,
            label=SCEN_GROUP_LABEL,
            group_type=0,
            rest=GROUP_REST,
        )
        scene_record = _dlg._make_record(
            SCEN_SIGNATURE, scene_raw, expected_subrecords
        )
        top_group.children.append(scene_record)
        _records._set_num_records(working)
        draft_bytes = working.to_bytes()
        verification, schema_findings = _verify_scene_draft(
            draft_bytes,
            target_name=target_name,
            scene_raw=scene_raw,
            expected_spec=spec,
            expected_subrecords=expected_subrecords,
            localized=localized,
        )
        symbolic_refs = copy.deepcopy(state["symbolicRefs"])
        new_symbol_entries = _dlg._symbol_entries_for_new_records(
            target_name=target_name,
            final_masters=final_masters,
            records=[
                {
                    "symbol": clean_symbol,
                    "objectId": object_id,
                    "signature": SCEN_SIGNATURE,
                    "editorId": spec["editorId"],
                }
            ],
        )
        symbolic_refs.extend(new_symbol_entries)
        _dlg._append_symbol_usages(
            symbolic_refs,
            list(resolver.results),
            final_masters=final_masters,
            target_name=target_name,
            kind="scene_create",
        )
        allocations = copy.deepcopy(state["allocations"])
        allocations.append(
            {
                "formId": hex32(scene_raw),
                "rawFormId": scene_raw,
                "objectId": hex24(object_id),
                "origin": target_name,
                "plugin": target_name,
                "signature": SCEN_SIGNATURE,
                "editorId": spec["editorId"],
                "symbol": clean_symbol,
                "source": "raw",
                "template": None,
            }
        )
        actor_reports = [
            {
                "order": actor_index,
                "actorId": int(actor["actorId"]),
                "flags": int(actor.get("flags", 0)),
                "behaviourFlags": int(actor.get("behaviourFlags", 0)),
                "link": {
                    "via": (actor.get("link") or {}).get("via"),
                    "aliasId": (actor.get("link") or {}).get("aliasId"),
                    "aliasName": (actor.get("link") or {}).get("aliasName"),
                    "npc": (
                        _dlg._ref_info(
                            (actor.get("link") or {}).get("npcResolution"),
                            _dlg._raw_for_masters(
                                (actor.get("link") or {}).get("npcResolution"),
                                final_masters,
                                target_name,
                                field=f"actors[{actor_index}].npc",
                            )
                            if (actor.get("link") or {}).get("npcResolution")
                            is not None
                            else None,
                        )
                        if (actor.get("link") or {}).get("npcResolution") is not None
                        else None
                    ),
                },
            }
            for actor_index, actor in enumerate(spec["actors"])
        ]
        phase_reports = [
            {
                "order": phase_index,
                "index": phase_index,
                "name": phase.get("name") or f"Phase {phase_index + 1}",
                "editorWidth": int(phase.get("editorWidth", 0)),
                "startConditions": [
                    _condition_report(
                        cond,
                        masters=final_masters,
                        target_name=target_name,
                        field=f"phases[{phase_index}].start_conditions[{cond_index}]",
                    )
                    for cond_index, cond in enumerate(phase.get("startConditions") or [])
                ],
                "completionConditions": [
                    _condition_report(
                        cond,
                        masters=final_masters,
                        target_name=target_name,
                        field=f"phases[{phase_index}].completion_conditions[{cond_index}]",
                    )
                    for cond_index, cond in enumerate(phase.get("completionConditions") or [])
                ],
            }
            for phase_index, phase in enumerate(spec["phases"])
        ]
        action_reports = [
            _action_report(
                action,
                order=action_index,
                masters=final_masters,
                target_name=target_name,
            )
            for action_index, action in enumerate(spec["actions"])
        ]
        dialogue_links = []
        for action_order, action in enumerate(spec["actions"]):
            if action.get("typeId") != 0:
                continue
            dialogue_links.append(
                {
                    "actionOrder": action_order,
                    "actionIndex": action.get("index"),
                    "topic": _ref_report(
                        action.get("topicRef"),
                        final_masters,
                        target_name,
                        field=f"actions[{action_order}].topic",
                    ),
                    "response": _ref_report(
                        action.get("responseRef"),
                        final_masters,
                        target_name,
                        field=f"actions[{action_order}].response",
                    ),
                }
            )
        scene_report: dict[str, Any] = {
            "signature": SCEN_SIGNATURE,
            "formId": hex32(scene_raw),
            "rawFormId": scene_raw,
            "objectId": hex24(object_id),
            "editorId": spec["editorId"],
            "symbol": clean_symbol,
            "flags": int(spec.get("flags") or 0),
            "quest": _ref_report(
                spec.get("questRef"), final_masters, target_name, field="quest"
            ),
            "lastActionIndex": spec.get("lastActionIndex"),
            "actorBehaviorSettings": (
                {
                    field: {
                        "value": int(value),
                        "name": BEHAVIOUR_SETTING_NAMES[int(value)],
                    }
                    for field, value in zip(
                        BEHAVIOUR_SETTING_FIELDS, spec["behaviorSettings"]
                    )
                }
                if spec.get("behaviorSettings") is not None
                else None
            ),
            "conditions": [
                _condition_report(
                    cond,
                    masters=final_masters,
                    target_name=target_name,
                    field=f"conditions[{cond_index}]",
                )
                for cond_index, cond in enumerate(spec.get("conditions") or [])
            ],
            "actorCount": len(actor_reports),
            "phaseCount": len(phase_reports),
            "actionCount": len(action_reports),
            "vmad": vmad_report,
        }
        report: dict[str, Any] = {
            "action": "scene_create",
            "mode": "create",
            "targetPath": str(target_path),
            "plugin": target_name,
            "scene": scene_report,
            "record": scene_report,
            "signature": SCEN_SIGNATURE,
            "formId": hex32(scene_raw),
            "rawFormId": scene_raw,
            "objectId": hex24(object_id),
            "editorId": spec["editorId"],
            "symbol": clean_symbol,
            "actors": actor_reports,
            "phases": phase_reports,
            "actions": action_reports,
            "dialogueLinks": dialogue_links,
            "verification": verification,
            "mastersBefore": base_masters,
            "mastersAfter": final_masters,
            "addedMasters": list(final_masters[len(base_masters) :]),
            "formIdAllocations": allocations,
            "symbolicReferences": symbolic_refs,
            "schemaDecoded": True,
            "schemaError": None,
            "schemaWarnings": [item["message"] for item in schema_findings],
            "schemaFindings": schema_findings,
        }
        operations = copy.deepcopy(state["operations"])
        operations.append(
            {
                "op": "scene_create",
                "scene": {
                    "signature": SCEN_SIGNATURE,
                    "formId": hex32(scene_raw),
                    "rawFormId": scene_raw,
                    "editorId": spec["editorId"],
                    "symbol": clean_symbol,
                },
                "addedMasters": report["addedMasters"],
            }
        )
        metadata = copy.deepcopy(state["metadata"])
        metadata["sceneCreate"] = report
        addition = (
            f" Create SCEN {hex32(scene_raw)} ({spec['editorId']})"
            + (f" as {clean_symbol}" if clean_symbol else "")
            + f" with {len(actor_reports)} actor(s), {len(phase_reports)} phase(s), and {len(action_reports)} action(s)"
            + (
                f"; added masters {', '.join(report['addedMasters'])}"
                if report["addedMasters"]
                else ""
            )
            + " verified with bethkit."
        )
        report_fields = {
            "action": "scene_create",
            "mode": "create",
            "targetPath": str(target_path),
            "plugin": target_name,
            "scene": scene_report,
            "record": scene_report,
            "signature": SCEN_SIGNATURE,
            "formId": hex32(scene_raw),
            "rawFormId": scene_raw,
            "objectId": hex24(object_id),
            "editorId": spec["editorId"],
            "symbol": clean_symbol,
            "actors": actor_reports,
            "phases": phase_reports,
            "actions": action_reports,
            "dialogueLinks": dialogue_links,
        }
        return _finalize_plan_result(
            report=report,
            metadata_key="sceneCreate",
            state=state,
            target_path=target_path,
            target_name=target_name,
            draft_bytes=draft_bytes,
            operations=operations,
            final_masters=final_masters,
            allocations=allocations,
            symbolic_refs=symbolic_refs,
            metadata=metadata,
            schema_findings=schema_findings,
            verification=verification,
            report_fields=report_fields,
            summary_addition=addition,
            plan_id=plan_id,
            apply=apply,
            force=force,
            home=home,
            workspace=workspace,
        )


scene_create = create_scene


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------


def _find_existing_scene(
    token: Any,
    *,
    resolver: _dlg._DialogueResolver,
    base_plugin: _records.ParsedPlugin,
    base_masters: list[str],
    target_name: str,
) -> dict[str, Any]:
    resolution = resolver.resolve(token, field="scene", expected=frozenset({"SCEN"}))
    origin = str(resolution.get("origin") or "")
    object_id = resolution.get("objectId")
    if object_id is None or origin.casefold() != target_name.casefold():
        raise _error(
            f"scene reference {token!r} is not a SCEN record defined in {target_name}.",
            "scene_not_found",
            field="scene",
            value=token,
        )
    record = _dlg._find_record_by_identity(
        base_plugin,
        origin=target_name,
        object_id=int(object_id),
        signature=b"SCEN",
        masters=base_masters,
        target_name=target_name,
    )
    if record is None:
        raise _error(
            f"scene reference {token!r} was not found in {target_name}.",
            "scene_not_found",
            field="scene",
            value=token,
        )
    return {"resolution": resolution, "record": record, "objectId": int(object_id)}


def _apply_phase_edits(
    phases: list[dict[str, Any]],
    edits: list[dict[str, Any]],
    *,
    localized: bool,
) -> list[dict[str, Any]]:
    out = copy.deepcopy(phases)
    for edit_index, edit in enumerate(edits):
        field = f"phases[{edit_index}]"
        index_value = edit.get("index")
        is_new = edit.get("new") or index_value is None
        if not is_new:
            assert index_value is not None
            if int(index_value) >= len(out):
                raise _error(
                    f"{field}.index {index_value} does not match an existing phase (0-{len(out) - 1}).",
                    "invalid_phase_link",
                    field=field,
                )
        target = (
            {
                "name": f"Phase {len(out) + 1}",
                "editorWidth": 0,
                "startConditions": [],
                "completionConditions": [],
            }
            if is_new
            else out[int(index_value)]
        )
        present = edit.get("present") or set()
        if "name" in present:
            target["name"] = edit.get("name") or target.get("name") or f"Phase {len(out) + 1}"
            target["namePayload"] = str(target["name"]).encode("cp1252") + b"\x00"
        elif is_new and not target.get("name"):
            target["name"] = f"Phase {len(out) + 1}"
            target["namePayload"] = target["name"].encode("cp1252") + b"\x00"
        if "editorWidth" in present or "editor_width" in present:
            target["editorWidth"] = int(edit.get("editorWidth", 0))
        elif is_new:
            target.setdefault("editorWidth", 0)
        if "startConditions" in edit:
            target["startConditions"] = edit["startConditions"]
        elif is_new:
            target.setdefault("startConditions", [])
        if "completionConditions" in edit:
            target["completionConditions"] = edit["completionConditions"]
        elif is_new:
            target.setdefault("completionConditions", [])
        if is_new:
            out.append(target)
    return out


def _mentions_key(mapping: dict[str, Any], *names: str) -> bool:
    for key in mapping:
        canon = _canon(key)
        if canon in names:
            return True
    return False


def _phase_edit_mentions_conditions(spec: dict[str, Any]) -> bool:
    return _mentions_key(spec, "startconditions", "startcondition", "start", "conditions", "ctda", "completionconditions", "completioncondition", "completion", "endconditions", "end")


def _normalize_phase_edit(
    spec: Any,
    *,
    index: int,
) -> dict[str, Any]:
    # Same key normalization as create, but keep conditions un-normalized marker.
    if not isinstance(spec, dict):
        raise _error(
            f"phases[{index}] must be an object.",
            "invalid_phase",
            field=f"phases[{index}]",
        )
    values: dict[str, Any] = {}
    for key, raw in spec.items():
        target = PHASE_KEY_ALIASES.get(_canon(key))
        if target is None:
            raise _error(
                f"phases[{index}] has unknown key {key!r}.",
                "invalid_phase",
                field=f"phases[{index}]",
                key=str(key),
            )
        if target in values:
            raise _error(
                f"phases[{index}] sets {target} more than once.",
                "invalid_phase",
                field=f"phases[{index}]",
            )
        values[target] = raw
    out: dict[str, Any] = {
        "present": set(values.keys()),
        "new": bool(values.get("new", False)),
    }
    if "index" in values and values["index"] is not None:
        out["index"] = _int_value(
            values["index"], f"phases[{index}].index", 0, 0xFFFF, "invalid_phase"
        )
    if "name" in values and values["name"] is not None:
        name = values["name"]
        if not isinstance(name, str) or not name.strip():
            raise _error(
                f"phases[{index}].name must be a non-empty string.",
                "invalid_phase",
                field=f"phases[{index}].name",
            )
        out["name"] = name
    if "editor_width" in values and values["editor_width"] is not None:
        out["editorWidth"] = _int_value(
            values["editor_width"],
            f"phases[{index}].editorWidth",
            0,
            0xFFFFFFFF,
            "invalid_phase",
        )
    if "start_conditions" in values and values["start_conditions"] is not None:
        out["startConditions"] = _normalize_condition_list(
            values["start_conditions"], field=f"phases[{index}].start_conditions"
        )
    if "completion_conditions" in values and values["completion_conditions"] is not None:
        out["completionConditions"] = _normalize_condition_list(
            values["completion_conditions"], field=f"phases[{index}].completion_conditions"
        )
    return out


def _edit_action_actor_token(value: Any, field: str) -> Any:
    if isinstance(value, bool):
        raise _error(
            f"{field}.actor must reference a scene actor.",
            "invalid_actor_link",
            field=field,
        )
    if isinstance(value, (int, str, dict)):
        return value
    raise _error(
        f"{field}.actor must be an actor ID, alias name, or reference object.",
        "invalid_actor_link",
        field=field,
    )


def _match_actor_token(
    token: Any,
    actors: list[dict[str, Any]],
    quest_aliases: dict[str, Any] | None,
    *,
    field: str,
) -> int:
    if isinstance(token, bool):
        raise _error(
            f"{field} must be a scene actor ID or alias name.",
            "invalid_actor_link",
            field=field,
        )
    if isinstance(token, int):
        for position, actor in enumerate(actors):
            if int(actor.get("actorId", -1)) == token:
                return position
        raise _error(
            f"{field} actor ID {token} does not exist in the scene.",
            "invalid_actor_link",
            field=field,
            value=token,
        )
    if isinstance(token, str):
        text = token.strip()
        if text.lstrip("-").isdigit():
            return _match_actor_token(int(text), actors, quest_aliases, field=field)
        key = text.casefold()
        matches = []
        for position, actor in enumerate(actors):
            link = actor.get("link") or {}
            if link.get("aliasName") and str(link["aliasName"]).casefold() == key:
                matches.append(position)
        if not matches and quest_aliases and quest_aliases.get("available"):
            entry = quest_aliases["byName"].get(key)
            if entry is not None:
                target_id = int(entry["aliasId"])
                matches = [
                    position
                    for position, actor in enumerate(actors)
                    if int(actor.get("actorId", -1)) == target_id
                ]
        if not matches:
            raise _error(
                f"{field} alias name {token!r} does not match a scene actor.",
                "invalid_actor_link",
                field=field,
                value=token,
            )
        if len(matches) > 1:
            raise _error(
                f"{field} alias name {token!r} matches more than one scene actor.",
                "invalid_actor_link",
                field=field,
                value=token,
            )
        return matches[0]
    raise _error(
        f"{field} must be a scene actor ID or alias name.",
        "invalid_actor_link",
        field=field,
    )


def _match_action_token(
    token: Any,
    actions: list[dict[str, Any]],
    *,
    field: str,
) -> int:
    if isinstance(token, bool):
        raise _error(
            f"{field} must identify an action by index or name.",
            "invalid_action_link",
            field=field,
        )
    if isinstance(token, int):
        matches = [
            position
            for position, action in enumerate(actions)
            if int(action.get("index", -1)) == token
        ]
    elif isinstance(token, str):
        text = token.strip()
        if text.lstrip("-").isdigit():
            return _match_action_token(int(text), actions, field=field)
        matches = [
            position
            for position, action in enumerate(actions)
            if action.get("name") is not None
            and str(action["name"]).casefold() == text.casefold()
        ]
        if len(matches) > 1:
            raise _error(
                f"{field} action name {token!r} matches more than one action.",
                "invalid_action_link",
                field=field,
                value=token,
            )
    else:
        raise _error(
            f"{field} must identify an action by index or name.",
            "invalid_action_link",
            field=field,
        )
    if not matches:
        raise _error(
            f"{field} action {token!r} does not exist in the scene.",
            "invalid_action_link",
            field=field,
            value=token,
        )
    return matches[0]


def _preserved_action_from_model(
    action: dict[str, Any],
    order: int,
    *,
    masters: list[str],
    target_name: str,
    preserved_raw: bool,
) -> dict[str, Any]:
    def convert(raw: int | None) -> dict[str, Any] | None:
        if raw is None:
            return None
        if preserved_raw:
            return _ref_from_raw(raw, masters, target_name)
        return _ref_from_resolution(_raw_resolution(raw, masters, target_name))

    type_id = int(action.get("typeId", 0))
    return {
        "present": set(),
        "typeId": type_id,
        "type": ACTION_TYPE_NAMES.get(type_id, action.get("type")),
        "name": action.get("name"),
        "nameProvided": True,
        "actorId": action.get("actorId"),
        "actorToken": _UNSET,
        "index": int(action.get("index")) if action.get("index") is not None else order,
        "indexValue": action.get("index"),
        "actionIndexProvided": True,
        "flags": int(action.get("flags") or 0),
        "startPhase": action.get("startPhase"),
        "endPhase": action.get("endPhase"),
        "topicRef": convert(action.get("topicRaw")),
        "responseRef": None,
        "topicToken": _UNSET,
        "responseToken": _UNSET,
        "headtrackActorId": action.get("headtrackActorId"),
        "headtrackToken": _UNSET,
        "loopingMax": action.get("loopingMax"),
        "loopingMin": action.get("loopingMin"),
        "emotionType": action.get("emotionType"),
        "emotionValue": action.get("emotionValue"),
        "packages": [],
        "packageRefs": [
            convert(raw) for raw in (action.get("packageRaws") or []) if raw is not None
        ],
        "packageTokens": None,
        "durationSeconds": action.get("durationSeconds"),
        "new": False,
        "existing": _UNSET,
        "position": _UNSET,
        "remove": False,
    }


def _build_edited_model(
    model: dict[str, Any],
    edit_state: dict[str, Any],
    *,
    resolver: _dlg._DialogueResolver,
    base_plugin: _records.ParsedPlugin,
    base_masters: list[str],
    target_name: str,
    for_alias_lookup_masters: list[str],
    preserved_raw: bool,
    existing_vmad: bytes | None,
    field_actor_offset: int = 0,
    field_phase_offset: int = 0,
    field_action_offset: int = 0,
) -> dict[str, Any]:
    """Build the final scene model from an existing model plus normalized edits."""
    # Top-level fields.
    flags = model.get("flags")
    if edit_state["flagsSet"]:
        flags = edit_state["flags"]
    if edit_state["questSet"]:
        if edit_state["questToken"] is None:
            quest_ref = None
        else:
            quest_ref = _resolve_ref(
                edit_state["questRef"],
                resolver,
                field="quest",
                expected=frozenset({"QUST"}),
            )
    else:
        quest_raw = model.get("questRaw")
        if quest_raw is None:
            quest_ref = None
        elif preserved_raw:
            quest_ref = _ref_from_raw(quest_raw, base_masters, target_name)
        else:
            quest_ref = _ref_from_resolution(
                _raw_resolution(quest_raw, base_masters, target_name)
            )
    if edit_state["behaviorSet"]:
        behavior = edit_state["behaviorSettings"]
    else:
        behavior = model.get("behaviorSettings")

    # Phases.
    phases_out: list[dict[str, Any]] = []
    for phase in model.get("phases") or []:
        phases_out.append(
            {
                "name": phase.get("name") or "",
                "editorWidth": int(phase.get("editorWidth", 0)),
                "startConditions": copy.deepcopy(phase.get("startConditions") or []),
                "completionConditions": copy.deepcopy(
                    phase.get("completionConditions") or []
                ),
            }
        )
    if edit_state["phasesSet"]:
        for edit_index, raw_edit in enumerate(edit_state["phases"]):
            edit = copy.deepcopy(raw_edit)
            field = f"phases[{edit_index}]"
            index_value = edit.get("index")
            is_new = bool(edit.get("new")) or index_value is None
            if not is_new:
                if int(index_value) >= len(phases_out):
                    raise _error(
                        f"{field}.index {index_value} does not match an existing phase (0-{len(phases_out) - 1}).",
                        "invalid_phase_link",
                        field=field,
                    )
                target = phases_out[int(index_value)]
            else:
                target = {
                    "name": "",
                    "editorWidth": 0,
                    "startConditions": [],
                    "completionConditions": [],
                }
            present = edit.get("present") or set()
            if "name" in present and edit.get("name") is not None:
                target["name"] = edit["name"]
            if is_new and not target.get("name"):
                target["name"] = f"Phase {len(phases_out) + 1}"
            if "editor_width" in present:
                target["editorWidth"] = int(edit.get("editorWidth", 0))
            if "startConditions" in edit:
                target["startConditions"] = _resolve_conditions_in_list(
                    copy.deepcopy(edit["startConditions"]),
                    resolver,
                    f"{field}.start_conditions",
                )
            if "completionConditions" in edit:
                target["completionConditions"] = _resolve_conditions_in_list(
                    copy.deepcopy(edit["completionConditions"]),
                    resolver,
                    f"{field}.completion_conditions",
                )
            if is_new:
                phases_out.append(target)

    # Quest aliases for actor validation.
    effective_quest_resolution = None
    if quest_ref is not None:
        if quest_ref.get("resolution") is not None:
            effective_quest_resolution = quest_ref["resolution"]
        elif quest_ref.get("rawFixed") is not None:
            effective_quest_resolution = _raw_resolution(
                int(quest_ref["rawFixed"]), for_alias_lookup_masters, target_name
            )
    quest_aliases = _load_quest_aliases(
        effective_quest_resolution,
        base_plugin=base_plugin,
        base_masters=base_masters,
        target_name=target_name,
        localized=False,
    )
    quest_ref_nonnull = quest_ref

    # Actors.
    actors_out: list[dict[str, Any]] = []
    for actor in model.get("actors") or []:
        actors_out.append(
            {
                "actorId": int(actor["actorId"]),
                "flags": int(actor.get("flags", 0)),
                "behaviourFlags": int(actor.get("behaviourFlags", 0)),
                "link": {
                    "aliasId": int(actor["actorId"]),
                    "aliasName": None,
                    "via": "preserved",
                    "npcResolution": None,
                },
                "npcKey": None,
            }
        )
    if edit_state["actorsSet"]:
        for edit_index, raw_edit in enumerate(edit_state["actors"]):
            edit = copy.deepcopy(raw_edit)
            field_index = field_actor_offset + edit_index
            field = f"actors[{field_index}]"
            if edit.get("remove"):
                token = edit.get("existing", edit.get("actorId"))
                if token is _UNSET or token is None:
                    raise _error(
                        f"{field}.remove requires an existing actor or actor_id.",
                        "invalid_actor_link",
                        field=field,
                    )
                position = _match_actor_token(
                    token, actors_out, quest_aliases, field=field
                )
                actors_out.pop(position)
                continue
            match_position: int | None = None
            if not edit.get("new"):
                if edit.get("existing", _UNSET) is not _UNSET:
                    match_position = _match_actor_token(
                        edit["existing"],
                        actors_out,
                        quest_aliases,
                        field=f"{field}.existing",
                    )
                elif edit.get("actorId") is not None:
                    for position, actor in enumerate(actors_out):
                        if int(actor["actorId"]) == int(edit["actorId"]):
                            match_position = position
                            break
            link_tokens_present = (
                edit.get("aliasToken", _UNSET) is not _UNSET
                or edit.get("npcToken", _UNSET) is not _UNSET
            )
            if match_position is None and not edit.get("new"):
                if not link_tokens_present and edit.get("actorId") is None:
                    raise _error(
                        f"{field} must set new=true or identify an existing actor with existing or actor_id.",
                        "invalid_actor_link",
                        field=field,
                    )
            if match_position is not None:
                existing_actor = actors_out[match_position]
                if edit.get("actorId") is None:
                    edit["actorId"] = existing_actor["actorId"]
                if (
                    edit.get("actorId") is not None
                    and int(edit["actorId"]) != int(existing_actor["actorId"])
                ):
                    raise _error(
                        f"{field}.actor_id {edit['actorId']} does not match existing scene actor {existing_actor['actorId']}.",
                        "invalid_actor_link",
                        field=field,
                    )
            _resolve_actor_specs(
                [edit],
                resolver=resolver,
                quest_ref=quest_ref_nonnull,
                quest_resolution=effective_quest_resolution,
                quest_aliases=quest_aliases,
                field_prefix="actors",
                field_start=field_index,
            )
            if edit.get("actorId") is None:
                raise _error(
                    f"{field} requires actor_id, alias, npc, or an existing actor.",
                    "invalid_actor_link",
                    field=field,
                )
            if match_position is not None:
                target_actor = actors_out[match_position]
                if edit.get("flagsProvided"):
                    target_actor["flags"] = int(edit.get("flags", 0))
                if edit.get("behaviorProvided"):
                    target_actor["behaviourFlags"] = int(edit.get("behaviourFlags", 0))
                if link_tokens_present:
                    target_actor["link"] = edit.get("link") or target_actor.get("link")
                    target_actor["npcKey"] = edit.get("npcKey")
            else:
                actors_out.append(
                    {
                        "actorId": int(edit["actorId"]),
                        "flags": int(edit.get("flags", 0)),
                        "behaviourFlags": int(edit.get("behaviourFlags", 0)),
                        "link": edit.get("link"),
                        "npcKey": edit.get("npcKey"),
                    }
                )
    if edit_state["removeActors"]:
        for remove_index, token in enumerate(edit_state["removeActors"]):
            field = f"remove_actors[{remove_index}]"
            position = _match_actor_token(token, actors_out, quest_aliases, field=field)
            actors_out.pop(position)
    seen_actor_ids: set[int] = set()
    for position, actor in enumerate(actors_out):
        actor_id = int(actor["actorId"])
        if actor_id in seen_actor_ids:
            raise _error(
                f"Duplicate scene actor ID {actor_id}.",
                "duplicate_actor",
                field=f"actors[{position}].actor_id",
                actorId=actor_id,
            )
        seen_actor_ids.add(actor_id)
    actor_maps = _build_actor_maps(actors_out)

    # Actions.
    actions_out: list[dict[str, Any]] = [
        _preserved_action_from_model(
            action,
            order,
            masters=base_masters,
            target_name=target_name,
            preserved_raw=preserved_raw,
        )
        for order, action in enumerate(model.get("actions") or [])
    ]
    if edit_state["actionsSet"]:
        for edit_index, raw_edit in enumerate(edit_state["actions"]):
            edit = copy.deepcopy(raw_edit)
            field_index = field_action_offset + edit_index
            field = f"actions[{field_index}]"
            if edit.get("remove"):
                token = edit.get("existing")
                if token is _UNSET or token is None:
                    token = edit.get("indexValue")
                if token is _UNSET or token is None:
                    token = edit.get("name")
                if token is None:
                    raise _error(
                        f"{field}.remove requires existing, index, or name.",
                        "invalid_action_link",
                        field=field,
                    )
                position = _match_action_token(token, actions_out, field=field)
                actions_out.pop(position)
                continue
            match_position: int | None = None
            if not edit.get("new"):
                if edit.get("existing", _UNSET) is not _UNSET:
                    match_position = _match_action_token(
                        edit["existing"],
                        actions_out,
                        field=f"{field}.existing",
                    )
                elif edit.get("position", _UNSET) is not _UNSET:
                    position_value = _int_value(
                        edit["position"],
                        f"{field}.position",
                        0,
                        0xFFFF,
                        "invalid_action_link",
                    )
                    if position_value >= len(actions_out):
                        raise _error(
                            f"{field}.position {position_value} is outside the existing action order (0-{len(actions_out) - 1}).",
                            "invalid_action_link",
                            field=f"{field}.position",
                        )
                    match_position = position_value
                elif edit.get("indexValue") is not None:
                    for position, action in enumerate(actions_out):
                        if int(action.get("index", -1)) == int(edit["indexValue"]):
                            match_position = position
                            break
            present = edit.get("present") or set()
            if match_position is not None:
                target = copy.deepcopy(actions_out[match_position])
                new_type = edit.get("typeId")
                if new_type is not None and int(new_type) != int(target.get("typeId", -1)):
                    target["typeId"] = int(new_type)
                    target["type"] = ACTION_TYPE_NAMES[int(new_type)]
                    if int(new_type) != 0:
                        target["topicRef"] = None
                        target["responseRef"] = None
                    if int(new_type) != 1:
                        target["packageRefs"] = []
                    if int(new_type) != 2:
                        target["durationSeconds"] = None
                if edit.get("nameProvided"):
                    target["name"] = edit.get("name")
                if "flags" in present:
                    target["flags"] = int(edit.get("flags") or 0)
                if edit.get("actorToken", _UNSET) is not _UNSET:
                    target["actorToken"] = edit["actorToken"]
                if edit.get("indexValue") is not None:
                    target["index"] = int(edit["indexValue"])
                if edit.get("startPhase", _UNSET) is not _UNSET:
                    target["startPhase"] = edit["startPhase"]
                if edit.get("endPhase", _UNSET) is not _UNSET:
                    target["endPhase"] = edit["endPhase"]
                if (
                    edit.get("topicToken", _UNSET) is not _UNSET
                    or edit.get("responseToken", _UNSET) is not _UNSET
                ):
                    target["topicToken"] = edit.get("topicToken", _UNSET)
                    target["responseToken"] = edit.get("responseToken", _UNSET)
                    if edit.get("topicToken", _UNSET) is not _UNSET:
                        target["responseRef"] = None
                if edit.get("packageTokens") is not None:
                    target["packageTokens"] = edit["packageTokens"]
                    target["packageRefs"] = None
                if "duration_seconds" in present:
                    target["durationSeconds"] = edit.get("durationSeconds")
                if "headtrack_actor_id" in present:
                    token = edit.get("headtrackToken", _UNSET)
                    target["headtrackToken"] = token
                    if token is _UNSET or token is None:
                        target["headtrackActorId"] = None
                if "looping_max" in present:
                    target["loopingMax"] = edit.get("loopingMax")
                if "looping_min" in present:
                    target["loopingMin"] = edit.get("loopingMin")
                if "emotion_type" in present:
                    target["emotionType"] = edit.get("emotionType")
                if "emotion_value" in present:
                    target["emotionValue"] = edit.get("emotionValue")
                actions_out[match_position] = target
            else:
                target = edit
                target.setdefault("topicRef", None)
                target.setdefault("responseRef", None)
                target.setdefault("packageRefs", None)
                if target.get("flags") is None:
                    target["flags"] = 0
                if target.get("index") is None:
                    if target.get("indexValue") is not None:
                        target["index"] = int(target["indexValue"])
                    else:
                        target["index"] = None
                if target.get("startPhase", _UNSET) is _UNSET:
                    target["startPhase"] = 0 if phases_out else None
                if target.get("endPhase", _UNSET) is _UNSET:
                    target["endPhase"] = 0 if phases_out else None
                actions_out.append(target)
    if edit_state["removeActions"]:
        for remove_index, token in enumerate(edit_state["removeActions"]):
            field = f"remove_actions[{remove_index}]"
            position = _match_action_token(token, actions_out, field=field)
            actions_out.pop(position)
    if edit_state["orderActions"] is not None:
        order_tokens = edit_state["orderActions"]
        if len(order_tokens) != len(actions_out):
            raise _error(
                f"order_actions must list every final action exactly once ({len(actions_out)} actions).",
                "incomplete_order",
                field="order_actions",
                expectedCount=len(actions_out),
                actualCount=len(order_tokens),
            )
        reordered: list[dict[str, Any]] = []
        used_positions: set[int] = set()
        for order_index, token in enumerate(order_tokens):
            field = f"order_actions[{order_index}]"
            position = _match_action_token(token, actions_out, field=field)
            if position in used_positions:
                raise _error(
                    f"order_actions lists action {token!r} more than once.",
                    "invalid_action_order",
                    field=field,
                )
            used_positions.add(position)
            reordered.append(actions_out[position])
        actions_out = reordered
    # Assign default indices for appended actions without an explicit index.
    used_indices = {
        int(action["index"])
        for action in actions_out
        if action.get("index") is not None
    }
    next_default = max(used_indices, default=-1) + 1
    for action in actions_out:
        if action.get("index") is None:
            while next_default in used_indices:
                next_default += 1
            action["index"] = next_default
            used_indices.add(next_default)
            next_default += 1
    seen_action_indices: set[int] = set()
    for position, action in enumerate(actions_out):
        index_value = int(action["index"])
        if index_value in seen_action_indices:
            raise _error(
                f"Duplicate scene action index {index_value}.",
                "duplicate_action",
                field=f"actions[{position}].index",
                index=index_value,
            )
        seen_action_indices.add(index_value)
    _resolve_action_specs(
        actions_out,
        resolver=resolver,
        actor_maps=actor_maps,
        base_plugin=base_plugin,
        base_masters=base_masters,
        target_name=target_name,
        phase_count=len(phases_out),
        field_prefix="actions",
        for_edit=True,
    )

    # Conditions.
    if edit_state["conditionsSet"]:
        conditions = _resolve_conditions_in_list(
            copy.deepcopy(edit_state["conditions"]), resolver, "conditions"
        )
    else:
        conditions = copy.deepcopy(model.get("conditions") or [])

    # VMAD edit operations.
    vmad_ops: list[dict[str, Any]] = []
    if edit_state["extraSet"]:
        extra_scene = {
            "scripts": edit_state["scripts"],
            "fragments": copy.deepcopy(edit_state["fragments"]),
            "fragmentFile": edit_state["fragmentFile"],
            "vmadOperations": copy.deepcopy(edit_state["vmadOperations"]),
        }
        for frag_index, fragment in enumerate(extra_scene["fragments"]):
            if fragment["kind"] == "phase" and int(fragment["phase"]) >= len(phases_out):
                raise _error(
                    f"fragments[{frag_index}].phase {fragment['phase']} is not a valid phase index; the scene has {len(phases_out)} phase(s).",
                    "invalid_phase_link",
                    field=f"fragments[{frag_index}].phase",
                    value=fragment["phase"],
                    phaseCount=len(phases_out),
                )
        vmad_ops = _scene_vmad_ops(extra_scene)
        _validate_scene_vmad_ops(
            vmad_ops,
            resolver=resolver,
            existing_vmad=existing_vmad,
        )

    last_action_index = int(actions_out[-1]["index"]) if actions_out else None
    return {
        "editorId": model.get("editorId"),
        "flags": flags,
        "questRef": quest_ref,
        "phases": phases_out,
        "actors": actors_out,
        "actions": actions_out,
        "conditions": conditions,
        "behaviorSettings": behavior,
        "scripts": edit_state["scripts"] if edit_state["extraSet"] else [],
        "fragments": edit_state["fragments"] if edit_state["extraSet"] else [],
        "fragmentFile": edit_state["fragmentFile"] if edit_state["extraSet"] else None,
        "vmadOperations": edit_state["vmadOperations"] if edit_state["extraSet"] else [],
        "vmadOps": vmad_ops,
        "lastActionIndex": last_action_index,
        "existingVmad": existing_vmad,
        "questAliases": quest_aliases,
    }


def _normalize_scene_edit_state(
    *,
    flags: Any,
    quest: Any,
    actors: Any,
    phases: Any,
    actions: Any,
    remove_actors: Any,
    remove_actions: Any,
    order_actions: Any,
    conditions: Any,
    actor_behavior_settings: Any,
    scripts: Any,
    fragments: Any,
    fragment_file: Any,
    vmad_operations: Any,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "flagsSet": False,
        "flags": None,
        "questSet": False,
        "questToken": None,
        "questRef": None,
        "phasesSet": False,
        "phases": [],
        "actorsSet": False,
        "actors": [],
        "removeActors": [],
        "actionsSet": False,
        "actions": [],
        "removeActions": [],
        "orderActions": None,
        "conditionsSet": False,
        "conditions": [],
        "behaviorSet": False,
        "behaviorSettings": None,
        "extraSet": False,
        "scripts": [],
        "fragments": [],
        "fragmentFile": None,
        "vmadOperations": [],
    }
    if flags is not _UNSET:
        state["flagsSet"] = True
        state["flags"] = _dlg._parse_flags(
            flags,
            SCENE_FLAG_BITS,
            0xFFFFFFFF,
            "flags",
            code="invalid_scene_flags",
            default=0,
        )
    if quest is not _UNSET:
        state["questSet"] = True
        if (
            quest is None
            or (isinstance(quest, int) and not isinstance(quest, bool) and quest == 0)
            or (isinstance(quest, str) and _dlg._is_null_token(quest))
        ):
            state["questToken"] = None
            state["questRef"] = None
        else:
            state["questToken"] = quest
            state["questRef"] = _ref_from_token(quest)
    if actors is not _UNSET and actors is not None:
        if not isinstance(actors, list):
            raise _error("actors must be a list of actor objects.", "invalid_actor", field="actors")
        state["actorsSet"] = True
        state["actors"] = [
            _normalize_actor(spec, index=index, field_prefix="actors", for_edit=True)
            for index, spec in enumerate(actors)
        ]
    if remove_actors is not None:
        if not isinstance(remove_actors, list):
            raise _error(
                "remove_actors must be a list of actor IDs or alias names.",
                "invalid_actor",
                field="remove_actors",
            )
        state["removeActors"] = list(remove_actors)
    if phases is not _UNSET and phases is not None:
        if not isinstance(phases, list):
            raise _error("phases must be a list of phase objects.", "invalid_phase", field="phases")
        state["phasesSet"] = True
        state["phases"] = [
            _normalize_phase_edit(spec, index=index)
            for index, spec in enumerate(phases)
        ]
    if actions is not _UNSET and actions is not None:
        if not isinstance(actions, list):
            raise _error("actions must be a list of action objects.", "invalid_action", field="actions")
        state["actionsSet"] = True
        state["actions"] = [
            _normalize_action(spec, index=index, field_prefix="actions", for_edit=True)
            for index, spec in enumerate(actions)
        ]
    if remove_actions is not None:
        if not isinstance(remove_actions, list):
            raise _error(
                "remove_actions must be a list of action indices or names.",
                "invalid_action",
                field="remove_actions",
            )
        state["removeActions"] = list(remove_actions)
    if order_actions is not None:
        if not isinstance(order_actions, list):
            raise _error(
                "order_actions must be a list of action indices or names.",
                "invalid_action",
                field="order_actions",
            )
        state["orderActions"] = list(order_actions)
    if conditions is not _UNSET and conditions is not None:
        state["conditionsSet"] = True
        state["conditions"] = _normalize_condition_list(conditions, field="conditions")
    if actor_behavior_settings is not _UNSET:
        state["behaviorSet"] = True
        state["behaviorSettings"] = _normalize_behavior_settings(
            actor_behavior_settings
        )
    extra_provided = any(
        value is not None
        for value in (scripts, fragments, fragment_file, vmad_operations)
    )
    if extra_provided:
        state["extraSet"] = True
        if scripts is not None and not isinstance(scripts, list):
            raise _error("scripts must be a list of script objects.", "invalid_script", field="scripts")
        if vmad_operations is not None and not isinstance(vmad_operations, list):
            raise _error(
                "vmad_operations must be a list of VMAD operation objects.",
                "invalid_operation",
                field="vmad_operations",
            )
        if fragment_file is not None and not isinstance(fragment_file, str):
            raise _error(
                "fragment_file must be a string.",
                "invalid_fragment",
                field="fragment_file",
            )
        state["scripts"] = scripts or []
        state["fragments"] = _normalize_scene_fragments(fragments)
        state["fragmentFile"] = fragment_file
        state["vmadOperations"] = copy.deepcopy(vmad_operations or [])
    return state


def edit_scene(
    target: str | Path,
    scene: Any,
    *,
    flags: Any = _UNSET,
    quest: Any = _UNSET,
    actors: Any = _UNSET,
    phases: Any = _UNSET,
    actions: Any = _UNSET,
    remove_actors: Any = None,
    remove_actions: Any = None,
    order_actions: Any = None,
    conditions: Any = _UNSET,
    actor_behavior_settings: Any = _UNSET,
    scripts: Any = None,
    fragments: Any = None,
    fragment_file: str | None = None,
    vmad_operations: Any = None,
    symbol: str | None = None,
    masters: list[str] | None = None,
    plan_id: str | None = None,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    resolve_form_id: Callable[[Any], Any] | None = None,
    lookup_record: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Plan or apply edits to an existing SCEN scene and its ordered data.

    scene selects the existing SCEN record by FormID, EditorID, plugin:FormID,
    $symbol, or reference object. Top-level fields update only when provided:
    flags, quest, conditions, and actor_behavior_settings.
    phases updates existing phases by index (or appends when new=true or index
    is absent), preserving existing phase order and indices.
    actors updates existing actors by existing token or matching actor_id, and
    appends new actors otherwise. Actors link NPCs or aliases through the linked
    quest. remove_actors removes actors by ID or alias name.
    actions updates existing actions by existing token, position, or matching
    index, and appends new actions otherwise. remove_actions removes actions by
    index or name. order_actions lists every final action in the desired order.
    The last action index is recomputed from the final ordered actions.
    scripts, fragments, fragment_file, and vmad_operations edit the SCEN VMAD
    while preserving existing scripts and fragments. Invalid actor, dialogue,
    or phase links fail before any plan or target file changes.
    The default returns a pending plan preview and does not write the target.
    apply=true applies the plan once after bethkit verification.
    """
    _dlg._validate_common_flags(apply, force, allow_official_master)
    if symbol is not None:
        try:
            clean_symbol = _new_records._normalize_symbol(symbol)
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
    else:
        clean_symbol = None
    edit_state = _normalize_scene_edit_state(
        flags=flags,
        quest=quest,
        actors=actors,
        phases=phases,
        actions=actions,
        remove_actors=remove_actors,
        remove_actions=remove_actions,
        order_actions=order_actions,
        conditions=conditions,
        actor_behavior_settings=actor_behavior_settings,
        scripts=scripts,
        fragments=fragments,
        fragment_file=fragment_file,
        vmad_operations=vmad_operations,
    )
    with EDIT_LOCK:
        target_path = resolve_target_path(target, workspace=workspace)
        if target_path.suffix.lower() not in PLUGIN_SUFFIXES:
            raise _error(
                f"Target must be an .esp, .esm, or .esl plugin: {target_path}",
                "invalid_plugin_extension",
                targetPath=str(target_path),
            )
        if target_path.name.lower() in OFFICIAL_MASTERS and not allow_official_master:
            raise _error(
                f"Refusing to edit an official master plugin: {target_path.name}. "
                "Pass allow_official_master=True only when you intentionally want this edit.",
                "official_master",
                targetPath=str(target_path),
            )
        if not target_path.is_file():
            raise _error(
                f"Target plugin not found: {target_path}",
                "plugin_not_found",
                targetPath=str(target_path),
            )
        target_name = target_path.name
        state = _dlg._load_base_state(
            target_path, plan_id=plan_id, home=home, workspace=workspace
        )
        base_bytes = state["baseBytes"]
        base_plugin = _dlg._parse_base_plugin(base_bytes, target_name, target_path)
        base_masters = list(base_plugin.masters)
        localized = bool(
            _new_records._plugin_flags(base_plugin) & LOCALIZED_FLAG
        )
        lookup = resolve_form_id or lookup_record
        if clean_symbol:
            _dlg._check_duplicate_symbols(
                state["symbolicRefs"], [(clean_symbol, "symbol")]
            )
        resolver = _dlg._DialogueResolver(
            base_plugin=base_plugin,
            target_name=target_name,
            symbolic_refs=state["symbolicRefs"],
            lookup=lookup,
            pending_symbols=None,
        )
        existing = _find_existing_scene(
            scene,
            resolver=resolver,
            base_plugin=base_plugin,
            base_masters=base_masters,
            target_name=target_name,
        )
        object_id = int(existing["objectId"])
        base_record = existing["record"]
        base_model = _parse_scene_record(
            base_record,
            masters=base_masters,
            target_name=target_name,
        )
        # Dry planning pass: validates every edit and collects reference origins.
        dry_spec = _build_edited_model(
            base_model,
            edit_state,
            resolver=resolver,
            base_plugin=base_plugin,
            base_masters=base_masters,
            target_name=target_name,
            for_alias_lookup_masters=base_masters,
            preserved_raw=False,
            existing_vmad=base_model.get("vmad"),
        )
        origins = resolver.external_origins()
        try:
            extra_masters = _dlg._collect_extra_masters(
                base_masters, target_name, masters, origins
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        final_masters = list(base_masters) + extra_masters
        # Build working plugin, apply masters, and find the remapped record.
        working = _records.parse_plugin_bytes(base_bytes, name=target_name)
        try:
            _dlg._apply_masters_to_plugin(
                working,
                base_masters=base_masters,
                final_masters=final_masters,
                target_name=target_name,
                base_bytes=base_bytes,
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        if final_masters != base_masters:
            _new_records._remap_plan_entries(
                state["allocations"],
                state["symbolicRefs"],
                state["operations"],
                len(base_masters),
                len(final_masters),
            )
        remapped = _dlg._find_record_by_identity(
            working,
            origin=target_name,
            object_id=object_id,
            signature=b"SCEN",
            masters=final_masters,
            target_name=target_name,
        )
        if remapped is None:
            raise _error(
                f"Scene record {scene!r} could not be located after applying masters.",
                "scene_not_found",
                field="scene",
            )
        remapped_raw = int(remapped.form_id)
        remapped_model = _parse_scene_record(
            remapped,
            masters=final_masters,
            target_name=target_name,
        )
        resolver2 = _dlg._DialogueResolver(
            base_plugin=base_plugin,
            target_name=target_name,
            symbolic_refs=state["symbolicRefs"],
            lookup=lookup,
            pending_symbols=None,
        )
        spec = _build_edited_model(
            remapped_model,
            edit_state,
            resolver=resolver2,
            base_plugin=base_plugin,
            base_masters=base_masters,
            target_name=target_name,
            for_alias_lookup_masters=final_masters,
            preserved_raw=True,
            existing_vmad=remapped_model.get("vmad"),
        )
        # Build or preserve VMAD.
        if spec["vmadOps"]:
            vmad_result = _build_scene_vmad(
                spec["vmadOps"],
                resolver=resolver2,
                existing_vmad=remapped_model.get("vmad"),
                masters=final_masters,
                target_name=target_name,
                scene_raw=remapped_raw,
            )
            vmad_bytes = vmad_result["vmadBytes"] if vmad_result else None
        else:
            vmad_bytes = remapped_model.get("vmad")
        expected_subrecords = _build_scene_subrecords(
            spec,
            vmad_bytes=vmad_bytes,
            masters=final_masters,
            target_name=target_name,
        )
        found = _dlg._find_record_with_path(working, remapped_raw, b"SCEN")
        if found is None:
            raise _error(
                "Scene record disappeared while applying edits.",
                "scene_not_found",
                field="scene",
            )
        _record, _ancestors, parent_children, record_index = found
        new_record = _dlg._make_record(
            SCEN_SIGNATURE, remapped_raw, expected_subrecords
        )
        parent_children[record_index] = new_record
        _records._set_num_records(working)
        draft_bytes = working.to_bytes()
        verification, schema_findings = _verify_scene_draft(
            draft_bytes,
            target_name=target_name,
            scene_raw=remapped_raw,
            expected_spec=spec,
            expected_subrecords=expected_subrecords,
            localized=localized,
        )
        symbolic_refs = copy.deepcopy(state["symbolicRefs"])
        if clean_symbol:
            new_symbol_entries = _dlg._symbol_entries_for_new_records(
                target_name=target_name,
                final_masters=final_masters,
                records=[
                    {
                        "symbol": clean_symbol,
                        "objectId": object_id,
                        "signature": SCEN_SIGNATURE,
                        "editorId": spec["editorId"],
                    }
                ],
            )
            symbolic_refs.extend(new_symbol_entries)
        _dlg._append_symbol_usages(
            symbolic_refs,
            list(resolver2.results),
            final_masters=final_masters,
            target_name=target_name,
            kind="scene_edit",
        )
        allocations = copy.deepcopy(state["allocations"])
        actor_reports = []
        for actor_index, actor in enumerate(spec["actors"]):
            link = actor.get("link") or {}
            npc_res = link.get("npcResolution")
            actor_reports.append(
                {
                    "order": actor_index,
                    "actorId": int(actor["actorId"]),
                    "flags": int(actor.get("flags", 0)),
                    "behaviourFlags": int(actor.get("behaviourFlags", 0)),
                    "link": {
                        "via": link.get("via"),
                        "aliasId": link.get("aliasId"),
                        "aliasName": link.get("aliasName"),
                        "npc": (
                            _dlg._ref_info(
                                npc_res,
                                _dlg._raw_for_masters(
                                    npc_res,
                                    final_masters,
                                    target_name,
                                    field=f"actors[{actor_index}].npc",
                                ),
                            )
                            if npc_res is not None
                            else None
                        ),
                    },
                }
            )
        phase_reports = [
            {
                "order": phase_index,
                "index": phase_index,
                "name": phase.get("name") or f"Phase {phase_index + 1}",
                "editorWidth": int(phase.get("editorWidth", 0)),
                "startConditions": [
                    _condition_report(
                        cond,
                        masters=final_masters,
                        target_name=target_name,
                        field=f"phases[{phase_index}].start_conditions[{cond_index}]",
                    )
                    for cond_index, cond in enumerate(phase.get("startConditions") or [])
                ],
                "completionConditions": [
                    _condition_report(
                        cond,
                        masters=final_masters,
                        target_name=target_name,
                        field=f"phases[{phase_index}].completion_conditions[{cond_index}]",
                    )
                    for cond_index, cond in enumerate(phase.get("completionConditions") or [])
                ],
            }
            for phase_index, phase in enumerate(spec["phases"])
        ]
        action_reports = [
            _action_report(
                action,
                order=action_index,
                masters=final_masters,
                target_name=target_name,
            )
            for action_index, action in enumerate(spec["actions"])
        ]
        dialogue_links = []
        for action_order, action in enumerate(spec["actions"]):
            if action.get("typeId") != 0:
                continue
            dialogue_links.append(
                {
                    "actionOrder": action_order,
                    "actionIndex": action.get("index"),
                    "topic": _ref_report(
                        action.get("topicRef"),
                        final_masters,
                        target_name,
                        field=f"actions[{action_order}].topic",
                    ),
                    "response": _ref_report(
                        action.get("responseRef"),
                        final_masters,
                        target_name,
                        field=f"actions[{action_order}].response",
                    ),
                }
            )
        scene_report: dict[str, Any] = {
            "signature": SCEN_SIGNATURE,
            "formId": hex32(remapped_raw),
            "rawFormId": remapped_raw,
            "objectId": hex24(object_id),
            "editorId": spec["editorId"],
            "symbol": clean_symbol,
            "flags": int(spec.get("flags") or 0) if spec.get("flags") is not None else None,
            "quest": _ref_report(
                spec.get("questRef"), final_masters, target_name, field="quest"
            ),
            "lastActionIndex": spec.get("lastActionIndex"),
            "actorBehaviorSettings": (
                {
                    field: {
                        "value": int(value),
                        "name": BEHAVIOUR_SETTING_NAMES[int(value)],
                    }
                    for field, value in zip(
                        BEHAVIOUR_SETTING_FIELDS, spec["behaviorSettings"]
                    )
                }
                if spec.get("behaviorSettings") is not None
                else None
            ),
            "conditions": [
                _condition_report(
                    cond,
                    masters=final_masters,
                    target_name=target_name,
                    field=f"conditions[{cond_index}]",
                )
                for cond_index, cond in enumerate(spec.get("conditions") or [])
            ],
            "actorCount": len(actor_reports),
            "phaseCount": len(phase_reports),
            "actionCount": len(action_reports),
            "vmad": _scene_vmad_report(vmad_bytes),
        }
        report: dict[str, Any] = {
            "action": "scene_edit",
            "mode": "edit",
            "targetPath": str(target_path),
            "plugin": target_name,
            "scene": scene_report,
            "record": scene_report,
            "signature": SCEN_SIGNATURE,
            "formId": hex32(remapped_raw),
            "rawFormId": remapped_raw,
            "objectId": hex24(object_id),
            "editorId": spec["editorId"],
            "symbol": clean_symbol,
            "actors": actor_reports,
            "phases": phase_reports,
            "actions": action_reports,
            "dialogueLinks": dialogue_links,
            "verification": verification,
            "mastersBefore": base_masters,
            "mastersAfter": final_masters,
            "addedMasters": list(final_masters[len(base_masters) :]),
            "formIdAllocations": allocations,
            "symbolicReferences": symbolic_refs,
            "schemaDecoded": True,
            "schemaError": None,
            "schemaWarnings": [item["message"] for item in schema_findings],
            "schemaFindings": schema_findings,
        }
        operations = copy.deepcopy(state["operations"])
        operations.append(
            {
                "op": "scene_edit",
                "scene": {
                    "signature": SCEN_SIGNATURE,
                    "formId": hex32(remapped_raw),
                    "rawFormId": remapped_raw,
                    "editorId": spec["editorId"],
                    "symbol": clean_symbol,
                },
                "addedMasters": report["addedMasters"],
            }
        )
        metadata = copy.deepcopy(state["metadata"])
        metadata["sceneEdit"] = report
        addition = (
            f" Edit SCEN {hex32(remapped_raw)} ({spec['editorId']})"
            + (f" as {clean_symbol}" if clean_symbol else "")
            + f" to {len(actor_reports)} actor(s), {len(phase_reports)} phase(s), and {len(action_reports)} action(s)"
            + (
                f"; added masters {', '.join(report['addedMasters'])}"
                if report["addedMasters"]
                else ""
            )
            + " verified with bethkit."
        )
        report_fields = {
            "action": "scene_edit",
            "mode": "edit",
            "targetPath": str(target_path),
            "plugin": target_name,
            "scene": scene_report,
            "record": scene_report,
            "signature": SCEN_SIGNATURE,
            "formId": hex32(remapped_raw),
            "rawFormId": remapped_raw,
            "objectId": hex24(object_id),
            "editorId": spec["editorId"],
            "symbol": clean_symbol,
            "actors": actor_reports,
            "phases": phase_reports,
            "actions": action_reports,
            "dialogueLinks": dialogue_links,
        }
        return _finalize_plan_result(
            report=report,
            metadata_key="sceneEdit",
            state=state,
            target_path=target_path,
            target_name=target_name,
            draft_bytes=draft_bytes,
            operations=operations,
            final_masters=final_masters,
            allocations=allocations,
            symbolic_refs=symbolic_refs,
            metadata=metadata,
            schema_findings=schema_findings,
            verification=verification,
            report_fields=report_fields,
            summary_addition=addition,
            plan_id=plan_id,
            apply=apply,
            force=force,
            home=home,
            workspace=workspace,
        )


scene_edit = edit_scene

