"""Quest authoring: QUST records with stages, objectives, aliases, and VMAD.

This module creates and edits quest records (QUST) with ordered stages and
log entries, ordered objectives and targets, reference and location aliases,
quest scripts, stage fragments, conditions, and next-quest links. It supports
symbolic references to records created in the same plan, automatic master
addition, preview/apply plans, and bethkit verification before any plan is
stored.

Public reusable API:
    create_quest(target, ...)
    quest_create = create_quest
    edit_quest(target, ...)
    quest_edit = edit_quest
    QuestAuthoringError
"""

from __future__ import annotations

import copy
import struct
from pathlib import Path
from typing import Any, Callable

from ..ids import hex24, hex32
from ..vmad import VmadError, parse_vmad
from . import new_records as _new_records
from . import records as _records
from . import vmad_edit as _vmad_edit
from . import dialogue as _dlg
from .errors import EditingError
from .paths import EDIT_LOCK
from .service import (
    append_plan_step,
    apply_plan,
    create_plan,
    load_pending_plan,
    update_plan,
)
from .store import read_draft
from .validation import validation_result

QUST_SIGNATURE = "QUST"
QUST_GROUP_LABEL = b"QUST"
GROUP_REST = b"\x00" * 8
DEFAULT_FORM_VERSION = 44
MAX_SUBRECORD_BYTES = 0xFFFF
_UNSET = object()

QUEST_FLAG_BITS: tuple[tuple[int, str], ...] = (
    (1, "Start Game Enabled"),
    (2, "Completed"),
    (4, "Add Idle Topic To Hello"),
    (8, "Allow Repeated Stages"),
    (16, "Starts Enabled"),
    (32, "Displayed In HUD"),
    (64, "Failed"),
    (128, "Stage Wait"),
    (256, "Run Once"),
    (512, "Exclude From Dialogue Export"),
    (1024, "Warn On Alias Fill Failure"),
    (2048, "Active"),
    (4096, "Repeats Conditions"),
    (8192, "Keep Instance"),
    (16384, "Want Dormant"),
    (32768, "Has Dialogue Data"),
)

QUEST_TYPE_ALIASES: dict[str, int] = {
    "none": 0,
    "main": 1,
    "mainquest": 1,
    "mages": 2,
    "magesguild": 2,
    "thieves": 3,
    "thievesguild": 3,
    "darkbrotherhood": 4,
    "companion": 5,
    "companions": 5,
    "companionquests": 5,
    "misc": 6,
    "miscellaneous": 6,
    "daedric": 7,
    "side": 8,
    "sidequest": 8,
    "civilwar": 9,
    "dlc01vampire": 10,
    "dlc02dragonborn": 11,
}

STAGE_FLAG_BITS: tuple[tuple[int, str], ...] = (
    (1, "Unknown 1"),
    (2, "Start Up Stage"),
    (4, "Shut Down Stage"),
    (8, "Keep Instance Data From Here On"),
)

LOG_FLAG_BITS: tuple[tuple[int, str], ...] = (
    (1, "Complete Quest"),
    (2, "Fail Quest"),
)

OBJECTIVE_FLAG_BITS: tuple[tuple[int, str], ...] = (
    (1, "Ored With Previous"),
    (1, "Or With Previous"),
)

TARGET_FLAG_BITS: tuple[tuple[int, str], ...] = (
    (1, "Compass Marker Ignores Locks"),
)

ALIAS_FLAG_BITS: tuple[tuple[int, str], ...] = (
    (1, "Reserves Location Reference"),
    (2, "Optional"),
    (4, "Quest Object"),
    (8, "Allow Reuse In Quest"),
    (16, "Allow Dead"),
    (32, "Matching Ref In Loaded Area"),
    (64, "Essential"),
    (128, "Allow Disabled"),
    (256, "Stores Text"),
    (512, "Allow Reserved"),
    (1024, "Protected"),
    (2048, "Forced By Aliases"),
    (4096, "Allow Destroyed"),
    (8192, "Matching Ref Closest"),
    (16384, "Uses Stored Text"),
    (32768, "Initially Disabled"),
)

ALIAS_ADDITIONAL_FLAG_BITS: tuple[tuple[int, str], ...] = (
    (1, "Allow Cleared"),
    (2, "Clear Names When Removed"),
)

CREATE_LEVEL_ALIASES: dict[str, int] = {
    "easy": 0,
    "medium": 1,
    "hard": 2,
    "veryhard": 3,
    "none": 4,
}

CONDITION_KEY_ALIASES = {
    "parameter1alias": "parameter1_alias",
    "param1alias": "parameter1_alias",
    "alias1": "parameter1_alias",
    "parameter1_alias": "parameter1_alias",
    "parameter2alias": "parameter2_alias",
    "param2alias": "parameter2_alias",
    "alias2": "parameter2_alias",
    "parameter2_alias": "parameter2_alias",
}

STAGE_KEY_ALIASES = {
    "stage": "stage",
    "index": "stage",
    "stageindex": "stage",
    "flags": "flags",
    "stageflags": "flags",
    "unknown": "unknown",
    "logentries": "log_entries",
    "entries": "log_entries",
    "logs": "log_entries",
}

LOG_KEY_ALIASES = {
    "flags": "flags",
    "stageflags": "flags",
    "logflags": "flags",
    "completequest": "complete_quest",
    "complete": "complete_quest",
    "failquest": "fail_quest",
    "fail": "fail_quest",
    "text": "text",
    "log": "text",
    "logentry": "text",
    "log_entry": "text",
    "conditions": "conditions",
    "ctda": "conditions",
    "nextquest": "next_quest",
    "next_quest": "next_quest",
    "nam0": "next_quest",
}

OBJECTIVE_KEY_ALIASES = {
    "objective": "objective",
    "index": "objective",
    "objectiveindex": "objective",
    "flags": "flags",
    "objectiveflags": "flags",
    "orwithprevious": "or_with_previous",
    "or_with_previous": "or_with_previous",
    "oredwithprevious": "or_with_previous",
    "displaytext": "display_text",
    "display_text": "display_text",
    "text": "display_text",
    "nnam": "display_text",
    "targets": "targets",
    "conditions": "conditions",
    "ctda": "conditions",
    "targetalias": "target_alias",
    "target_alias": "target_alias",
}

TARGET_KEY_ALIASES = {
    "alias": "alias",
    "aliasid": "alias",
    "alias_id": "alias",
    "target": "alias",
    "flags": "flags",
    "targetflags": "flags",
    "conditions": "conditions",
    "ctda": "conditions",
}

ALIAS_KEY_ALIASES = {
    "alias": "alias",
    "aliasid": "alias",
    "alias_id": "alias",
    "id": "alias",
    "type": "type",
    "aliastype": "type",
    "alias_type": "type",
    "name": "name",
    "aliasname": "name",
    "alias_name": "name",
    "symbol": "symbol",
    "flags": "flags",
    "aliasflags": "flags",
    "additional_flags": "additional_flags",
    "additionalflags": "additional_flags",
    "additionalfalgs": "additional_flags",
    "additionalfags": "additional_flags",
    "additional": "additional_flags",
    "conditions": "conditions",
    "ctda": "conditions",
    "scripts": "scripts",
    "forced_reference": "forced_reference",
    "forcedreference": "forced_reference",
    "alrf": "forced_reference",
    "unique_actor": "unique_actor",
    "uniqueactor": "unique_actor",
    "alua": "unique_actor",
    "specific_location": "specific_location",
    "specificlocation": "specific_location",
    "alfl": "specific_location",
    "location_alias_reference": "location_alias_reference",
    "locationaliasreference": "location_alias_reference",
    "location_alias": "location_alias_reference",
    "create_reference_to_object": "create_reference_to_object",
    "createreferencetoobject": "create_reference_to_object",
    "create_reference": "create_reference_to_object",
    "external_alias_reference": "external_alias_reference",
    "externalaliasreference": "external_alias_reference",
    "external_alias": "external_alias_reference",
    "display_name": "display_name",
    "displayname": "display_name",
    "voice_type": "voice_type",
    "voicetype": "voice_type",
    "voicetypes": "voice_type",
}

LOCATION_ALIAS_REF_KEYS = {
    "alias": "alias",
    "aliasid": "alias",
    "alias_id": "alias",
    "keyword": "keyword",
    "knam": "keyword",
    "ref_type": "ref_type",
    "reftype": "ref_type",
    "alrt": "ref_type",
}

CREATE_REF_KEYS = {
    "object": "object",
    "formid": "object",
    "form_id": "object",
    "ref": "object",
    "reference": "object",
    "alias": "alias",
    "aliasid": "alias",
    "alias_id": "alias",
    "create": "create",
    "level": "level",
}

EXTERNAL_ALIAS_KEYS = {
    "quest": "quest",
    "questid": "quest",
    "quest_id": "quest",
    "alias": "alias",
    "aliasid": "alias",
    "alias_id": "alias",
}


class QuestAuthoringError(EditingError):
    """Structured error for quest authoring and validation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_quest_create",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


def _error(
    message: str, code: str = "invalid_quest_create", **details: Any
) -> QuestAuthoringError:
    return QuestAuthoringError(message, code=code, **details)


def _canon(key: Any) -> str:
    return _dlg._canon(key)


def _wrap_editing(exc: EditingError) -> QuestAuthoringError:
    if isinstance(exc, QuestAuthoringError):
        return exc
    return QuestAuthoringError(
        exc.message,
        code=getattr(exc, "code", "invalid_quest_create"),
        **dict(getattr(exc, "details", {}) or {}),
    )


def _object_values(
    spec: Any,
    allowed: dict[str, str],
    *,
    field: str,
    code: str,
) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise _error(f"{field} must be an object.", code, field=field)
    values: dict[str, Any] = {}
    for key, raw in spec.items():
        target = allowed.get(_canon(key))
        if target is None:
            raise _error(
                f"{field} has unknown key {key!r}.",
                code,
                field=field,
                key=str(key),
            )
        if target in values:
            raise _error(
                f"{field} sets {target} more than once.",
                code,
                field=field,
            )
        values[target] = raw
    return values


def _parse_bit_flags(
    value: Any,
    bits: tuple[tuple[int, str], ...],
    maximum: int,
    label: str,
    *,
    code: str,
    default: int = 0,
) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise _error(
            f"{label} must be an integer or a list of flag names.",
            code,
            field=label,
        )
    if isinstance(value, int):
        if not 0 <= value <= maximum:
            raise _error(
                f"{label} value {value} is outside the range 0 to {maximum}.",
                code,
                field=label,
                value=value,
            )
        return int(value)
    aliases: dict[str, int] = {}
    for bit, name in bits:
        aliases[_canon(name)] = bit
    if isinstance(value, str):
        names = [value]
    elif isinstance(value, (list, tuple)):
        names = list(value)
    else:
        raise _error(
            f"{label} must be an integer or a list of flag names.",
            code,
            field=label,
        )
    result = 0
    for name in names:
        if not isinstance(name, str) or not name.strip():
            raise _error(
                f"{label} flag names must be non-empty strings.",
                code,
                field=label,
            )
        bit = aliases.get(_canon(name))
        if bit is None:
            raise _error(
                f"Unknown {label} flag {name!r}.",
                code,
                field=label,
                flag=name,
            )
        result |= bit
    if result > maximum:
        raise _error(
            f"{label} flags exceed the maximum value {maximum}.",
            code,
            field=label,
        )
    return result


def _parse_quest_type(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise _error(
            "quest_type must be an integer or quest type name.",
            "invalid_quest_type",
            field="quest_type",
        )
    if isinstance(value, int):
        if not 0 <= value <= 0xFFFFFFFF:
            raise _error(
                f"quest_type value {value} is outside the range 0 to 4294967295.",
                "invalid_quest_type",
                field="quest_type",
                value=value,
            )
        return int(value)
    if isinstance(value, str):
        key = _canon(value)
        if key in QUEST_TYPE_ALIASES:
            return QUEST_TYPE_ALIASES[key]
        if key.isdigit():
            return _parse_quest_type(int(key))
    raise _error(
        f"Unknown quest type {value!r}.",
        "invalid_quest_type",
        field="quest_type",
        value=value,
    )


def _normalize_name(
    value: Any, *, localized: bool, field: str = "name", allow_none: bool = False
) -> tuple[bytes | None, Any]:
    if value is None:
        if allow_none:
            return None, None
        return None, None
    try:
        payload, display = _dlg._encode_localized_text(
            value,
            "quest name",
            localized=localized,
            allow_empty=False,
            code="invalid_quest_name",
        )
    except EditingError as exc:
        raise _wrap_editing(exc) from exc
    return payload, display


def _normalize_event(value: Any) -> bytes | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _error(
            "event must be a four-character ASCII code.", "invalid_event", field="event"
        )
    text = value.strip()
    if text == "":
        return None
    if len(text) != 4:
        raise _error(
            f"event must be exactly four ASCII characters: {value!r}.",
            "invalid_event",
            field="event",
            value=value,
        )
    try:
        raw = text.encode("ascii")
    except UnicodeEncodeError as exc:
        raise _error(
            "event must contain ASCII characters only.",
            "invalid_event",
            field="event",
        ) from exc
    return raw


def _normalize_filter(value: Any) -> bytes | None:
    if value is None:
        return None
    try:
        return _dlg._encode_plain_text(
            value, "filter", allow_empty=True, code="invalid_filter"
        )
    except EditingError as exc:
        raise _wrap_editing(exc) from exc


def _decode_text_payload(payload: bytes | None, *, localized: bool) -> Any:
    if payload is None:
        return None
    if localized:
        if len(payload) >= 4:
            return struct.unpack_from("<I", payload, 0)[0]
        return None
    return payload.rstrip(b"\x00").decode("cp1252", "replace")


def _normalize_condition_list(
    value: Any, *, field: str
) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _error(
            f"{field} must be a list of conditions.",
            "invalid_condition",
            field=field,
        )
    out: list[dict[str, Any]] = []
    for index, spec in enumerate(value):
        item_field = f"{field}[{index}]"
        if isinstance(spec, dict):
            cleaned: dict[str, Any] = {}
            aliases: dict[str, Any] = {}
            for key, raw in spec.items():
                alias_slot = CONDITION_KEY_ALIASES.get(_canon(key))
                if alias_slot is not None:
                    if alias_slot in aliases:
                        raise _error(
                            f"{item_field} sets {alias_slot} more than once.",
                            "invalid_condition",
                            field=item_field,
                        )
                    aliases[alias_slot] = raw
                else:
                    cleaned[key] = raw
            condition = _dlg._normalize_condition(
                cleaned, index=index, field_prefix=field
            )
            for slot, raw in aliases.items():
                if raw is None:
                    raise _error(
                        f"{item_field}.{slot} requires an alias id or alias name.",
                        "invalid_condition",
                        field=f"{item_field}.{slot}",
                    )
                condition[
                    "parameter1AliasToken"
                    if slot == "parameter1_alias"
                    else "parameter2AliasToken"
                ] = raw
            out.append(condition)
        else:
            out.append(
                _dlg._normalize_condition(spec, index=index, field_prefix=field)
            )
    return out


def _normalize_scripts(value: Any, *, field: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _error(
            f"{field} must be a list of scripts.",
            "invalid_script",
            field=field,
        )
    out: list[dict[str, Any]] = []
    for index, raw in enumerate(value):
        item_field = f"{field}[{index}]"
        if isinstance(raw, str):
            name = raw
            status = None
            properties: list[Any] = []
        elif isinstance(raw, dict):
            name = None
            for key in ("name", "script", "scriptName", "script_name"):
                if key in raw and raw[key] is not None:
                    name = raw[key]
                    break
            status = raw.get("status")
            properties = raw.get("properties", [])
            if not isinstance(properties, list):
                raise _error(
                    f"{item_field}.properties must be a list.",
                    "invalid_script",
                    field=f"{item_field}.properties",
                )
        else:
            raise _error(
                f"{item_field} must be a script name or object.",
                "invalid_script",
                field=item_field,
            )
        if not isinstance(name, str) or not name.strip():
            raise _error(
                f"{item_field} requires a script name.",
                "invalid_script",
                field=item_field,
            )
        props: list[dict[str, Any]] = []
        for prop_index, prop in enumerate(properties):
            prop_field = f"{item_field}.properties[{prop_index}]"
            if not isinstance(prop, dict):
                raise _error(
                    f"{prop_field} must be an object.",
                    "invalid_script",
                    field=prop_field,
                )
            prop_name = None
            for key in ("name", "property", "propertyName", "property_name"):
                if key in prop and prop[key] is not None:
                    prop_name = prop[key]
                    break
            if not isinstance(prop_name, str) or not prop_name.strip():
                raise _error(
                    f"{prop_field} requires a property name.",
                    "invalid_script",
                    field=prop_field,
                )
            if "type" not in prop or prop.get("type") is None:
                raise _error(
                    f"{prop_field} requires a type.",
                    "invalid_script",
                    field=prop_field,
                )
            item: dict[str, Any] = {
                "name": prop_name.strip(),
                "type": prop["type"],
            }
            if "value" in prop:
                item["value"] = prop["value"]
            if "status" in prop:
                item["status"] = prop["status"]
            props.append(item)
        entry: dict[str, Any] = {"name": name.strip(), "status": status, "properties": props}
        out.append(entry)
    return out


def _normalize_fragments(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _error(
            "fragments must be a list of fragment objects.",
            "invalid_fragment",
            field="fragments",
        )
    out: list[dict[str, Any]] = []
    seen_stages: set[int] = set()
    for index, raw in enumerate(value):
        field = f"fragments[{index}]"
        if not isinstance(raw, dict):
            raise _error(
                f"{field} must be an object.",
                "invalid_fragment",
                field=field,
            )
        kind = raw.get("kind")
        if kind is not None and str(kind).strip().lower() != "stage":
            raise _error(
                f"{field} has unsupported quest fragment kind {kind!r}.",
                "invalid_fragment",
                field=field,
                kind=kind,
            )
        stage_raw = raw.get("stage", raw.get("index"))
        if stage_raw is None:
            raise _error(
                f"{field} requires a stage index.",
                "invalid_fragment",
                field=f"{field}.stage",
            )
        try:
            stage = _dlg._int_value(stage_raw, "fragments.stage", 0, 0xFFFF, "invalid_fragment")
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        if stage in seen_stages:
            raise _error(
                f"{field} duplicates the stage fragment for stage {stage}.",
                "invalid_fragment",
                field=field,
                stage=stage,
            )
        seen_stages.add(stage)
        log_raw = raw.get("logEntry", raw.get("log_entry", 0))
        try:
            log_entry = _dlg._int_value(
                log_raw, "fragments.logEntry", -0x80000000, 0x7FFFFFFF, "invalid_fragment"
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        script_name = None
        for key in ("scriptName", "script_name", "script"):
            if key in raw and raw[key] is not None:
                script_name = raw[key]
                break
        fragment_name = None
        for key in ("fragmentName", "fragment_name", "fragment"):
            if key in raw and raw[key] is not None:
                fragment_name = raw[key]
                break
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
        out.append(
            {
                "kind": "stage",
                "stage": stage,
                "logEntry": log_entry,
                "scriptName": script_name.strip(),
                "fragmentName": fragment_name.strip(),
            }
        )
    return out


def _validate_fragment_stages(
    fragments: list[dict[str, Any]], stages: list[dict[str, Any]]
) -> None:
    by_stage = {int(stage["stage"]): stage for stage in stages}
    for index, frag in enumerate(fragments):
        field = f"fragments[{index}]"
        stage_number = int(frag["stage"])
        stage = by_stage.get(stage_number)
        if stage is None:
            raise _error(
                f"{field} references stage {stage_number}, which is not defined in this quest.",
                "invalid_fragment",
                field=field,
                stage=stage_number,
            )
        entries = stage.get("logEntries") or []
        log_entry = int(frag["logEntry"])
        if entries and not (0 <= log_entry < len(entries)):
            raise _error(
                f"{field} logEntry {log_entry} is outside the log entries of stage {stage_number}.",
                "invalid_fragment",
                field=field,
                stage=stage_number,
                logEntry=log_entry,
            )
        if not entries and log_entry not in (0,):
            raise _error(
                f"{field} logEntry {log_entry} is invalid for stage {stage_number}, which has no log entries.",
                "invalid_fragment",
                field=field,
                stage=stage_number,
                logEntry=log_entry,
            )


def _normalize_log_entry(
    spec: Any, *, index: int, localized: bool, field_prefix: str
) -> dict[str, Any]:
    field = f"{field_prefix}[{index}]"
    values = _object_values(spec, LOG_KEY_ALIASES, field=field, code="invalid_log_entry")
    flags_value = values.get("flags")
    flags = _parse_bit_flags(
        flags_value,
        LOG_FLAG_BITS,
        0xFF,
        f"{field}.flags",
        code="invalid_log_entry",
        default=0,
    )
    for key, bit in (("complete_quest", 1), ("fail_quest", 2)):
        if key in values:
            flag = values[key]
            if not isinstance(flag, bool):
                raise _error(
                    f"{field}.{key} must be true or false.",
                    "invalid_log_entry",
                    field=f"{field}.{key}",
                )
            if flag:
                flags |= bit
            else:
                flags &= ~bit
    payload = None
    display = None
    if "text" in values and values["text"] is not None:
        try:
            payload, display = _dlg._encode_localized_text(
                values["text"],
                f"{field}.text",
                localized=localized,
                allow_empty=False,
                code="invalid_text",
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
    conditions = _normalize_condition_list(
        values.get("conditions"), field=f"{field}.conditions"
    ) if "conditions" in values else []
    next_token = None
    if "next_quest" in values:
        raw_next = values["next_quest"]
        if not _dlg._is_null_token(raw_next):
            try:
                next_token = _dlg._extract_reference_token(
                    raw_next,
                    field=f"{field}.next_quest",
                    keys=("nextQuest", "next_quest", "nam0"),
                    label="Next Quest",
                )
            except EditingError as exc:
                raise _wrap_editing(exc) from exc
    return {
        "flags": flags,
        "textPayload": payload,
        "textDisplay": display,
        "conditions": conditions,
        "nextQuestToken": next_token,
        "hasNextQuest": "next_quest" in values,
    }


def _normalize_stage(
    spec: Any,
    *,
    index: int,
    localized: bool,
    existing: dict[str, Any] | None,
    field_prefix: str,
) -> dict[str, Any]:
    field = f"{field_prefix}[{index}]"
    values = _object_values(spec, STAGE_KEY_ALIASES, field=field, code="invalid_stage")
    if "stage" not in values or values["stage"] is None:
        raise _error(
            f"{field} requires a stage index.",
            "invalid_stage",
            field=f"{field}.stage",
        )
    try:
        stage_number = _dlg._int_value(
            values["stage"], f"{field}.stage", 0, 0xFFFF, "invalid_stage"
        )
    except EditingError as exc:
        raise _wrap_editing(exc) from exc
    present = set(values)
    if existing is None:
        out = {
            "stage": stage_number,
            "flags": 0,
            "unknown": 0,
            "logEntries": [],
            "present": present,
        }
    else:
        out = copy.deepcopy(existing)
        out["present"] = present
        out.setdefault("unknown", 0)
    if "flags" in values:
        out["flags"] = _parse_bit_flags(
            values["flags"],
            STAGE_FLAG_BITS,
            0xFF,
            f"{field}.flags",
            code="invalid_stage",
        )
    if "unknown" in values:
        try:
            out["unknown"] = _dlg._int_value(
                values["unknown"], f"{field}.unknown", 0, 0xFF, "invalid_stage"
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
    if "log_entries" in values:
        raw_entries = values["log_entries"]
        if raw_entries is None:
            raw_entries = []
        if not isinstance(raw_entries, list):
            raise _error(
                f"{field}.log_entries must be a list.",
                "invalid_log_entry",
                field=f"{field}.log_entries",
            )
        out["logEntries"] = [
            _normalize_log_entry(
                entry,
                index=entry_index,
                localized=localized,
                field_prefix=f"{field}.log_entries",
            )
            for entry_index, entry in enumerate(raw_entries)
        ]
    return out


def _normalize_target(
    spec: Any, *, index: int, field_prefix: str
) -> dict[str, Any]:
    field = f"{field_prefix}[{index}]"
    values = _object_values(spec, TARGET_KEY_ALIASES, field=field, code="invalid_target")
    if "alias" not in values or values["alias"] is None:
        raise _error(
            f"{field} requires an alias id or alias name.",
            "invalid_alias_reference",
            field=f"{field}.alias",
        )
    alias_token = values["alias"]
    if isinstance(alias_token, bool) or not isinstance(alias_token, (int, str)):
        raise _error(
            f"{field}.alias must be an alias id, alias name, or $symbol.",
            "invalid_alias_reference",
            field=f"{field}.alias",
        )
    flags = _parse_bit_flags(
        values.get("flags"),
        TARGET_FLAG_BITS,
        0xFF,
        f"{field}.flags",
        code="invalid_target",
        default=0,
    )
    conditions = (
        _normalize_condition_list(values.get("conditions"), field=f"{field}.conditions")
        if "conditions" in values
        else []
    )
    return {
        "aliasToken": alias_token,
        "flags": flags,
        "conditions": conditions,
    }


def _normalize_objective(
    spec: Any,
    *,
    index: int,
    localized: bool,
    existing: dict[str, Any] | None,
    field_prefix: str,
) -> dict[str, Any]:
    field = f"{field_prefix}[{index}]"
    values = _object_values(
        spec, OBJECTIVE_KEY_ALIASES, field=field, code="invalid_objective"
    )
    if "objective" not in values or values["objective"] is None:
        raise _error(
            f"{field} requires an objective index.",
            "invalid_objective",
            field=f"{field}.objective",
        )
    try:
        objective_number = _dlg._int_value(
            values["objective"], f"{field}.objective", 0, 0xFFFF, "invalid_objective"
        )
    except EditingError as exc:
        raise _wrap_editing(exc) from exc
    present = set(values)
    if existing is None:
        out = {
            "objective": objective_number,
            "flags": 0,
            "displayPayload": None,
            "displayText": None,
            "targets": [],
            "present": present,
        }
    else:
        out = copy.deepcopy(existing)
        out["present"] = present
    if "flags" in values or "or_with_previous" in values:
        if "flags" in values:
            flags = _parse_bit_flags(
                values["flags"],
                OBJECTIVE_FLAG_BITS,
                0xFFFFFFFF,
                f"{field}.flags",
                code="invalid_objective",
                default=0,
            )
        else:
            flags = int(out.get("flags", 0))
        if "or_with_previous" in values:
            flag = values["or_with_previous"]
            if not isinstance(flag, bool):
                raise _error(
                    f"{field}.or_with_previous must be true or false.",
                    "invalid_objective",
                    field=f"{field}.or_with_previous",
                )
            if flag:
                flags |= 1
            else:
                flags &= ~1
        out["flags"] = flags
    if "display_text" in values:
        try:
            payload, display = _dlg._encode_localized_text(
                values["display_text"],
                f"{field}.display_text",
                localized=localized,
                allow_empty=False,
                code="invalid_objective",
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        out["displayPayload"] = payload
        out["displayText"] = display
    if existing is None and out.get("displayPayload") is None:
        raise _error(
            f"{field} requires display_text.",
            "missing_objective_text",
            field=f"{field}.display_text",
        )
    objective_conditions = (
        _normalize_condition_list(
            values.get("conditions"), field=f"{field}.conditions"
        )
        if "conditions" in values
        else None
    )
    if "targets" in values:
        raw_targets = values["targets"]
        if raw_targets is None:
            raw_targets = []
        if not isinstance(raw_targets, list):
            raise _error(
                f"{field}.targets must be a list.",
                "invalid_target",
                field=f"{field}.targets",
            )
        out["targets"] = [
            _normalize_target(
                target, index=target_index, field_prefix=f"{field}.targets"
            )
            for target_index, target in enumerate(raw_targets)
        ]
    elif objective_conditions is None:
        out.setdefault("targets", [])
    if objective_conditions is not None:
        if out.get("targets"):
            for target in out["targets"]:
                target["conditions"] = copy.deepcopy(objective_conditions) + list(
                    target.get("conditions") or []
                )
        else:
            alias_token = values.get("target_alias", 0)
            if isinstance(alias_token, bool) or not isinstance(alias_token, (int, str)):
                raise _error(
                    f"{field}.target_alias must be an alias id, alias name, or $symbol.",
                    "invalid_alias_reference",
                    field=f"{field}.target_alias",
                )
            out["targets"] = [
                {
                    "aliasToken": alias_token,
                    "flags": 0,
                    "conditions": copy.deepcopy(objective_conditions),
                }
            ]
    return out


def _raw_ref_value(raw: int) -> dict[str, int]:
    return {"__rawFormId": int(raw) & 0xFFFFFFFF}


def _raw_alias_value(alias_id: int) -> dict[str, int]:
    return {"__aliasId": int(alias_id)}


def _is_raw_ref(value: Any) -> bool:
    return isinstance(value, dict) and "__rawFormId" in value


def _is_raw_alias(value: Any) -> bool:
    return isinstance(value, dict) and "__aliasId" in value


def _normalize_optional_ref(
    value: Any, *, field: str, label: str, null_means_none: bool = True
) -> Any:
    if value is None:
        return None
    if null_means_none and _dlg._is_null_token(value):
        return None
    return _dlg._extract_reference_token(value, field=field, label=label)


def _normalize_alias_type(value: Any, *, field: str) -> str:
    if value is None:
        return "reference"
    if not isinstance(value, str):
        raise _error(
            f"{field} must be 'reference' or 'location'.",
            "invalid_alias",
            field=field,
        )
    key = value.strip().casefold()
    if key in ("reference", "ref"):
        return "reference"
    if key == "location":
        return "location"
    raise _error(
        f"Unknown alias type {value!r}. Expected reference or location.",
        "invalid_alias",
        field=field,
        value=value,
    )


def _normalize_location_alias_ref(spec: Any, *, field: str) -> dict[str, Any] | None:
    if spec is None:
        return None
    values = _object_values(
        spec, LOCATION_ALIAS_REF_KEYS, field=field, code="invalid_alias"
    )
    if "alias" not in values or values["alias"] is None:
        raise _error(
            f"{field} requires an alias reference.",
            "invalid_alias_reference",
            field=f"{field}.alias",
        )
    alias_token = values["alias"]
    if isinstance(alias_token, bool) or not isinstance(alias_token, (int, str)):
        raise _error(
            f"{field}.alias must be an alias id, alias name, or $symbol.",
            "invalid_alias_reference",
            field=f"{field}.alias",
        )
    keyword = None
    if "keyword" in values and values["keyword"] is not None and not _dlg._is_null_token(values["keyword"]):
        keyword = _normalize_optional_ref(
            values["keyword"], field=f"{field}.keyword", label="Keyword"
        )
    ref_type = None
    if "ref_type" in values and values["ref_type"] is not None and not _dlg._is_null_token(values["ref_type"]):
        ref_type = _normalize_optional_ref(
            values["ref_type"], field=f"{field}.refType", label="Ref Type"
        )
    if keyword is not None and ref_type is not None:
        raise _error(
            f"{field} cannot set both keyword and ref_type.",
            "invalid_alias",
            field=field,
        )
    return {"alias": alias_token, "keyword": keyword, "refType": ref_type}


def _normalize_create_ref(spec: Any, *, field: str) -> dict[str, Any] | None:
    if spec is None:
        return None
    values = _object_values(spec, CREATE_REF_KEYS, field=field, code="invalid_alias")
    if "object" not in values or values["object"] is None:
        raise _error(
            f"{field} requires an object reference.",
            "invalid_alias_reference",
            field=f"{field}.object",
        )
    if "alias" not in values or values["alias"] is None:
        raise _error(
            f"{field} requires an alias reference.",
            "invalid_alias_reference",
            field=f"{field}.alias",
        )
    alias_token = values["alias"]
    if isinstance(alias_token, bool) or not isinstance(alias_token, (int, str)):
        raise _error(
            f"{field}.alias must be an alias id, alias name, or $symbol.",
            "invalid_alias_reference",
            field=f"{field}.alias",
        )
    object_token = _normalize_optional_ref(
        values["object"], field=f"{field}.object", label="Object"
    )
    create_raw = values.get("create", "in")
    if isinstance(create_raw, bool):
        raise _error(
            f"{field}.create must be 'at', 'in', or an integer.",
            "invalid_alias",
            field=f"{field}.create",
        )
    if isinstance(create_raw, str):
        key = create_raw.strip().casefold()
        if key == "at":
            create_value = 0
        elif key == "in":
            create_value = 0x8000
        elif key.isdigit():
            create_value = int(key)
        else:
            raise _error(
                f"Unknown create mode {create_raw!r}. Expected at or in.",
                "invalid_alias",
                field=f"{field}.create",
            )
    elif isinstance(create_raw, int):
        create_value = create_raw
    else:
        raise _error(
            f"{field}.create must be 'at', 'in', or an integer.",
            "invalid_alias",
            field=f"{field}.create",
        )
    if create_value not in (0, 0x8000):
        raise _error(
            f"{field}.create value must be at (0) or in (32768).",
            "invalid_alias",
            field=f"{field}.create",
        )
    level_raw = values.get("level", 0)
    if isinstance(level_raw, bool):
        raise _error(
            f"{field}.level must be an integer or level name.",
            "invalid_alias",
            field=f"{field}.level",
        )
    if isinstance(level_raw, str):
        key = _canon(level_raw)
        if key in CREATE_LEVEL_ALIASES:
            level = CREATE_LEVEL_ALIASES[key]
        elif key.isdigit():
            level = int(key)
        else:
            raise _error(
                f"Unknown create level {level_raw!r}.",
                "invalid_alias",
                field=f"{field}.level",
            )
    elif isinstance(level_raw, int):
        level = level_raw
    else:
        raise _error(
            f"{field}.level must be an integer or level name.",
            "invalid_alias",
            field=f"{field}.level",
        )
    if not 0 <= level <= 4:
        raise _error(
            f"{field}.level value {level} is outside the range 0 to 4.",
            "invalid_alias",
            field=f"{field}.level",
        )
    return {
        "object": object_token,
        "alias": alias_token,
        "create": create_value,
        "level": level,
    }


def _normalize_external_alias_ref(spec: Any, *, field: str) -> dict[str, Any] | None:
    if spec is None:
        return None
    values = _object_values(
        spec, EXTERNAL_ALIAS_KEYS, field=field, code="invalid_alias"
    )
    if "quest" not in values or values["quest"] is None:
        raise _error(
            f"{field} requires a quest reference.",
            "invalid_alias_reference",
            field=f"{field}.quest",
        )
    if "alias" not in values or values["alias"] is None:
        raise _error(
            f"{field} requires an alias reference.",
            "invalid_alias_reference",
            field=f"{field}.alias",
        )
    quest_token = _normalize_optional_ref(
        values["quest"], field=f"{field}.quest", label="Quest"
    )
    alias_token = values["alias"]
    if isinstance(alias_token, bool) or not isinstance(alias_token, (int, str)):
        raise _error(
            f"{field}.alias must be an alias id, alias name, or $symbol.",
            "invalid_alias_reference",
            field=f"{field}.alias",
        )
    return {"quest": quest_token, "alias": alias_token}


def _resolve_alias_spec_token_for_edit(
    token: Any,
    aliases: list[dict[str, Any]],
    *,
    field: str,
    allow_missing: bool = False,
) -> dict[str, Any] | None:
    if token is None:
        return None
    if _is_raw_alias(token):
        alias_id = int(token["__aliasId"])
        return next((a for a in aliases if int(a["aliasId"]) == alias_id), None)
    if isinstance(token, bool) or not isinstance(token, (int, str)):
        raise _error(
            f"{field} must be an alias id, alias name, or $symbol.",
            "invalid_alias_reference",
            field=field,
        )
    if isinstance(token, int):
        for alias in aliases:
            if int(alias["aliasId"]) == token:
                return alias
    else:
        text = token.strip()
        if text.isdigit():
            numeric = int(text)
            for alias in aliases:
                if int(alias["aliasId"]) == numeric:
                    return alias
        if text.startswith("$"):
            for alias in aliases:
                if alias.get("symbol") == text:
                    return alias
        else:
            wanted = text.casefold()
            matches = [
                alias
                for alias in aliases
                if str(alias.get("name") or "").casefold() == wanted
            ]
            if len(matches) > 1:
                raise _error(
                    f"{field} alias name {token!r} is ambiguous.",
                    "ambiguous_alias",
                    field=field,
                    value=token,
                )
            if matches:
                return matches[0]
    if allow_missing:
        return None
    raise _error(
        f"{field} references unknown alias {token!r}.",
        "alias_not_found",
        field=field,
        value=token,
    )


def _normalize_alias(
    spec: Any,
    *,
    index: int,
    localized: bool,
    existing: dict[str, Any] | None,
    aliases_so_far: list[dict[str, Any]],
    for_edit: bool,
) -> dict[str, Any]:
    field = f"aliases[{index}]"
    values = _object_values(spec, ALIAS_KEY_ALIASES, field=field, code="invalid_alias")
    if existing is None:
        if "alias" not in values or values["alias"] is None:
            raise _error(
                f"{field} requires an alias id.",
                "invalid_alias",
                field=f"{field}.alias",
            )
        raw_id = values["alias"]
        if _is_raw_alias(raw_id) or isinstance(raw_id, bool):
            raise _error(
                f"{field}.alias must be an integer alias id.",
                "invalid_alias",
                field=f"{field}.alias",
            )
        if isinstance(raw_id, str) and raw_id.strip().isdigit():
            raw_id = int(raw_id.strip())
        if not isinstance(raw_id, int) or not 0 <= raw_id <= 0xFFFF:
            raise _error(
                f"{field}.alias must be an integer from 0 to 65535.",
                "invalid_alias",
                field=f"{field}.alias",
                value=raw_id,
            )
        alias_id = int(raw_id)
        out = {
            "aliasId": alias_id,
            "type": "reference",
            "namePayload": None,
            "name": None,
            "flags": 0,
            "additionalFlags": 0,
            "symbol": None,
            "conditions": [],
            "forcedReference": None,
            "uniqueActor": None,
            "specificLocation": None,
            "locationAliasReference": None,
            "createReferenceToObject": None,
            "externalAliasReference": None,
            "displayName": None,
            "voiceType": None,
            "extra": [],
            "scripts": [],
        }
    else:
        out = copy.deepcopy(existing)
        if "alias" in values and values["alias"] is not None:
            # An explicit id on an update must match the existing alias.
            probe = values["alias"]
            if isinstance(probe, str) and probe.strip().isdigit():
                probe = int(probe.strip())
            if not isinstance(probe, int) or isinstance(probe, bool):
                raise _error(
                    f"{field}.alias must be an integer alias id when updating an alias.",
                    "invalid_alias",
                    field=f"{field}.alias",
                )
            if int(probe) != int(out["aliasId"]):
                raise _error(
                    f"{field} changes alias id {out['aliasId']} to {probe}; remove and add a separate alias instead.",
                    "invalid_alias",
                    field=f"{field}.alias",
                )
    present = set(values)
    out["present"] = present
    out.setdefault("extra", [])
    out.setdefault("scripts", [])
    if "type" in values:
        out["type"] = _normalize_alias_type(values["type"], field=f"{field}.type")
    if "name" in values:
        try:
            payload, display = _dlg._encode_plain_text(
                values["name"],
                f"{field}.name",
                allow_empty=False,
                code="invalid_alias",
            ), values["name"]
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        if not isinstance(display, str):
            raise _error(
                f"{field}.name must be a string.",
                "invalid_alias",
                field=f"{field}.name",
            )
        out["namePayload"] = payload
        out["name"] = display
    elif existing is None:
        raise _error(
            f"{field} requires name for a new alias.",
            "missing_alias_name",
            field=f"{field}.name",
        )
    if "symbol" in values:
        sym = values["symbol"]
        if sym is None:
            out["symbol"] = None
        else:
            try:
                out["symbol"] = _new_records._normalize_symbol(sym)
            except EditingError as exc:
                raise _wrap_editing(exc) from exc
    if "flags" in values:
        out["flags"] = _parse_bit_flags(
            values["flags"],
            ALIAS_FLAG_BITS,
            0xFFFF,
            f"{field}.flags",
            code="invalid_alias",
        )
    if "additional_flags" in values:
        out["additionalFlags"] = _parse_bit_flags(
            values["additional_flags"],
            ALIAS_ADDITIONAL_FLAG_BITS,
            0xFFFF,
            f"{field}.additional_flags",
            code="invalid_alias",
        )
    if "conditions" in values:
        out["conditions"] = _normalize_condition_list(
            values.get("conditions"), field=f"{field}.conditions"
        )
    for key, target_key, label in (
        ("forced_reference", "forcedReference", "Forced Reference"),
        ("unique_actor", "uniqueActor", "Unique Actor"),
        ("specific_location", "specificLocation", "Specific Location"),
        ("display_name", "displayName", "Display Name"),
    ):
        if key in values:
            out[target_key] = _normalize_optional_ref(
                values[key],
                field=f"{field}.{key}",
                label=label,
            )
    if "voice_type" in values:
        raw_voice = values["voice_type"]
        if raw_voice is None:
            out["voiceType"] = None
        elif (
            _dlg._is_null_token(raw_voice)
            or (isinstance(raw_voice, int) and not isinstance(raw_voice, bool) and raw_voice == 0)
        ):
            out["voiceType"] = _raw_ref_value(0)
        else:
            out["voiceType"] = _normalize_optional_ref(
                raw_voice,
                field=f"{field}.voice_type",
                label="Voice Type",
                null_means_none=False,
            )
    if "location_alias_reference" in values:
        out["locationAliasReference"] = _normalize_location_alias_ref(
            values["location_alias_reference"],
            field=f"{field}.location_alias_reference",
        )
    if "create_reference_to_object" in values:
        out["createReferenceToObject"] = _normalize_create_ref(
            values["create_reference_to_object"],
            field=f"{field}.create_reference_to_object",
        )
    if "external_alias_reference" in values:
        out["externalAliasReference"] = _normalize_external_alias_ref(
            values["external_alias_reference"],
            field=f"{field}.external_alias_reference",
        )
    if "scripts" in values:
        out["scripts"] = _normalize_scripts(
            values.get("scripts"), field=f"{field}.scripts"
        )
    return out


def _build_alias_maps(
    aliases: list[dict[str, Any]], *, code: str = "invalid_alias"
) -> dict[str, Any]:
    by_id: dict[int, dict[str, Any]] = {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    by_symbol: dict[str, dict[str, Any]] = {}
    for index, alias in enumerate(aliases):
        alias_id = int(alias["aliasId"])
        if alias_id in by_id:
            raise _error(
                f"Duplicate alias id {alias_id}.",
                "duplicate_alias",
                field=f"aliases[{index}].alias",
                alias=alias_id,
            )
        by_id[alias_id] = alias
        name = alias.get("name")
        if isinstance(name, str) and name.strip():
            by_name.setdefault(name.casefold(), []).append(alias)
        symbol = alias.get("symbol")
        if symbol:
            if symbol in by_symbol:
                raise _error(
                    f"Alias symbol {symbol} is defined more than once.",
                    "duplicate_symbol",
                    field=f"aliases[{index}].symbol",
                    symbol=symbol,
                )
            by_symbol[symbol] = alias
    for name_key, matches in by_name.items():
        if len(matches) > 1:
            raise _error(
                f"Alias name {matches[0].get('name')!r} is defined more than once.",
                "duplicate_alias",
                field="aliases",
                aliasName=matches[0].get("name"),
            )
    return {"byId": by_id, "byName": by_name, "bySymbol": by_symbol}


def _resolve_alias_token(
    token: Any,
    maps: dict[str, Any],
    *,
    field: str,
    require_exists: bool = True,
    allow_zero: bool = False,
) -> int:
    if _is_raw_alias(token):
        alias_id = int(token["__aliasId"])
        if not 0 <= alias_id <= 0xFFFF:
            raise _error(
                f"{field} alias id {alias_id} is outside 0 to 65535.",
                "invalid_alias_reference",
                field=field,
                value=token,
            )
        return alias_id
    if isinstance(token, bool) or not isinstance(token, (int, str)):
        raise _error(
            f"{field} must be an alias id, alias name, or $symbol.",
            "invalid_alias_reference",
            field=field,
            value=token,
        )
    if isinstance(token, int):
        alias_id = token
    else:
        text = token.strip()
        if not text:
            raise _error(
                f"{field} alias reference is empty.",
                "invalid_alias_reference",
                field=field,
            )
        if text.startswith("$"):
            alias = maps["bySymbol"].get(text)
            if alias is None:
                raise _error(
                    f"{field} alias symbol {text} is not defined in this quest.",
                    "invalid_alias_reference",
                    field=field,
                    value=token,
                )
            return int(alias["aliasId"])
        if text.isdigit() or (text.lower().startswith("0x") and re_match_hex(text)):
            alias_id = int(text, 16) if text.lower().startswith("0x") else int(text)
        else:
            matches = maps["byName"].get(text.casefold(), [])
            if not matches:
                raise _error(
                    f"{field} alias name {token!r} is not defined in this quest.",
                    "invalid_alias_reference",
                    field=field,
                    value=token,
                )
            if len(matches) > 1:
                raise _error(
                    f"{field} alias name {token!r} is ambiguous.",
                    "invalid_alias_reference",
                    field=field,
                    value=token,
                )
            return int(matches[0]["aliasId"])
    if not 0 <= alias_id <= 0xFFFF:
        raise _error(
            f"{field} alias id {alias_id} is outside 0 to 65535.",
            "invalid_alias_reference",
            field=field,
            value=token,
        )
    if require_exists and alias_id not in maps["byId"]:
        if not (allow_zero and alias_id == 0):
            raise _error(
                f"{field} references alias {alias_id}, which is not defined in this quest.",
                "invalid_alias_reference",
                field=field,
                value=token,
            )
    return int(alias_id)


def re_match_hex(text: str) -> bool:
    try:
        int(text, 16)
    except ValueError:
        return False
    return True


# ---------------------------------------------------------------------------
# Existing QUST parsing
# ---------------------------------------------------------------------------


def _append_condition(
    conditions: list[dict[str, Any]],
    signature: bytes,
    payload: bytes,
    current: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if signature == b"CTDA":
        item = {"rawExisting": {"ctda": payload, "cis2": None}}
        conditions.append(item)
        return item
    if signature == b"CIS2":
        if current is not None and current["rawExisting"]["cis2"] is None:
            current["rawExisting"]["cis2"] = payload
            return current
        item = {"rawExisting": {"ctda": b"", "cis2": payload}}
        conditions.append(item)
        return item
    return current


def _parse_alias_subrecords(
    subrecords: list[tuple[bytes, bytes]], *, localized: bool
) -> list[dict[str, Any]]:
    aliases: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    current_cond: dict[str, Any] | None = None

    def finish() -> None:
        nonlocal current, current_cond
        if current is not None:
            aliases.append(current)
        current = None
        current_cond = None

    for signature, payload in subrecords:
        if signature in (b"ALST", b"ALLS"):
            finish()
            if len(payload) < 4:
                raise _error(
                    "Alias start subrecord is shorter than 4 bytes.",
                    "invalid_quest_record",
                )
            alias_id = struct.unpack_from("<I", payload, 0)[0]
            alias_type = "reference" if signature == b"ALST" else "location"
            current = {
                "aliasId": alias_id,
                "type": alias_type,
                "namePayload": None,
                "name": None,
                "flags": 0,
                "additionalFlags": 0,
                "symbol": None,
                "conditions": [],
                "forcedReference": None,
                "uniqueActor": None,
                "specificLocation": None,
                "locationAliasReference": None,
                "createReferenceToObject": None,
                "externalAliasReference": None,
                "displayName": None,
                "voiceType": None,
                "extra": [],
                "scripts": [],
                "present": set(),
            }
            continue
        if current is None:
            continue
        if signature == b"ALED":
            finish()
            continue
        if signature == b"ALID":
            current["namePayload"] = payload
            current["name"] = payload.rstrip(b"\x00").decode("cp1252", "replace")
        elif signature == b"FNAM":
            if len(payload) >= 4:
                flags, additional = struct.unpack_from("<HH", payload, 0)
                current["flags"] = flags
                current["additionalFlags"] = additional
            elif len(payload) == 2:
                current["flags"] = struct.unpack_from("<H", payload, 0)[0]
            else:
                current["extra"].append((signature, payload))
        elif signature in (b"CTDA", b"CIS2"):
            current_cond = _append_condition(
                current["conditions"], signature, payload, current_cond
            )
        elif signature == b"ALFA":
            alias_ref = (
                struct.unpack_from("<I", payload, 0)[0] if len(payload) >= 4 else 0
            )
            current["locationAliasReference"] = {
                "alias": _raw_alias_value(alias_ref),
                "keyword": None,
                "refType": None,
            }
        elif signature in (b"KNAM", b"ALRT"):
            loc_ref = current.get("locationAliasReference")
            if loc_ref is not None:
                raw = struct.unpack_from("<I", payload, 0)[0] if len(payload) >= 4 else 0
                if signature == b"KNAM":
                    loc_ref["keyword"] = _raw_ref_value(raw)
                else:
                    loc_ref["refType"] = _raw_ref_value(raw)
            else:
                current["extra"].append((signature, payload))
        elif signature == b"ALFL":
            current["specificLocation"] = (
                _raw_ref_value(struct.unpack_from("<I", payload, 0)[0])
                if len(payload) >= 4
                else _raw_ref_value(0)
            )
        elif signature == b"ALFR":
            current["forcedReference"] = (
                _raw_ref_value(struct.unpack_from("<I", payload, 0)[0])
                if len(payload) >= 4
                else _raw_ref_value(0)
            )
        elif signature == b"ALUA":
            current["uniqueActor"] = (
                _raw_ref_value(struct.unpack_from("<I", payload, 0)[0])
                if len(payload) >= 4
                else _raw_ref_value(0)
            )
        elif signature == b"ALCO":
            raw_obj = struct.unpack_from("<I", payload, 0)[0] if len(payload) >= 4 else 0
            current["createReferenceToObject"] = {
                "object": _raw_ref_value(raw_obj),
                "alias": _raw_alias_value(0),
                "create": 0,
                "level": 0,
            }
        elif signature == b"ALCA":
            create_ref = current.get("createReferenceToObject")
            if create_ref is not None and len(payload) >= 4:
                alias_id, create_flag = struct.unpack_from("<HH", payload, 0)
                create_ref["alias"] = _raw_alias_value(alias_id)
                create_ref["create"] = create_flag
            else:
                current["extra"].append((signature, payload))
        elif signature == b"ALCL":
            create_ref = current.get("createReferenceToObject")
            if create_ref is not None and len(payload) >= 4:
                create_ref["level"] = struct.unpack_from("<I", payload, 0)[0]
            else:
                current["extra"].append((signature, payload))
        elif signature == b"ALEQ":
            raw_quest = struct.unpack_from("<I", payload, 0)[0] if len(payload) >= 4 else 0
            current["externalAliasReference"] = {
                "quest": _raw_ref_value(raw_quest),
                "alias": _raw_alias_value(0),
            }
        elif signature == b"ALEA":
            external = current.get("externalAliasReference")
            if external is not None and len(payload) >= 4:
                external["alias"] = _raw_alias_value(
                    struct.unpack_from("<I", payload, 0)[0]
                )
            else:
                current["extra"].append((signature, payload))
        elif signature == b"ALDN":
            current["displayName"] = (
                _raw_ref_value(struct.unpack_from("<I", payload, 0)[0])
                if len(payload) >= 4
                else _raw_ref_value(0)
            )
        elif signature == b"VTCK":
            current["voiceType"] = (
                _raw_ref_value(struct.unpack_from("<I", payload, 0)[0])
                if len(payload) >= 4
                else _raw_ref_value(0)
            )
        else:
            current["extra"].append((signature, payload))
    finish()
    return aliases


def _parse_qust_record(record: _records.RawRecord, *, localized: bool) -> dict[str, Any]:
    subrecords = _records._record_subrecords(record)
    editor_id = None
    vmad = None
    full = None
    dnam = None
    enam = None
    qtgl: list[dict[str, int]] = []
    fltr = None
    dialogue_conditions: list[dict[str, Any]] = []
    conditions: list[dict[str, Any]] = []
    stages: list[dict[str, Any]] = []
    objectives: list[dict[str, Any]] = []
    anam = None
    alias_subrecords: list[tuple[bytes, bytes]] = []
    extra: list[tuple[bytes, bytes]] = []
    seen_next = False
    section = "header"
    current_cond: dict[str, Any] | None = None
    current_stage: dict[str, Any] | None = None
    current_log: dict[str, Any] | None = None
    current_objective: dict[str, Any] | None = None
    current_target: dict[str, Any] | None = None
    alias_mode = False
    alias_done = False
    for signature, payload in subrecords:
        if signature in (b"ALST", b"ALLS"):
            alias_mode = True
            alias_done = False
            alias_subrecords.append((signature, payload))
            continue
        if alias_mode and not alias_done:
            alias_subrecords.append((signature, payload))
            if signature == b"ALED":
                alias_done = True
            continue
        if alias_mode and alias_done:
            alias_mode = False
        if signature == b"EDID":
            editor_id = payload
            continue
        if signature == b"VMAD":
            vmad = payload
            continue
        if signature == b"FULL":
            full = payload
            continue
        if signature == b"DNAM":
            dnam = payload
            continue
        if signature == b"ENAM":
            enam = payload
            continue
        if signature == b"QTGL":
            if len(payload) < 4:
                raise _error(
                    "QTGL subrecord is shorter than 4 bytes.",
                    "invalid_quest_record",
                )
            qtgl.append(_raw_ref_value(struct.unpack_from("<I", payload, 0)[0]))
            continue
        if signature == b"FLTR":
            fltr = payload
            continue
        if signature == b"CTDA" or signature == b"CIS2":
            if section == "header":
                current_cond = _append_condition(
                    dialogue_conditions, signature, payload, current_cond
                )
            elif section == "conditions":
                current_cond = _append_condition(
                    conditions, signature, payload, current_cond
                )
            elif section == "stages":
                if current_log is None:
                    raise _error(
                        "Quest stage conditions appear before a log entry.",
                        "invalid_quest_record",
                    )
                current_cond = _append_condition(
                    current_log["conditions"], signature, payload, current_cond
                )
            elif section == "objectives":
                if current_target is None:
                    raise _error(
                        "Quest target conditions appear before a target.",
                        "invalid_quest_record",
                    )
                current_cond = _append_condition(
                    current_target["conditions"], signature, payload, current_cond
                )
            else:
                extra.append((signature, payload))
            continue
        if signature == b"NEXT":
            if payload == b"":
                seen_next = True
                section = "conditions"
                current_cond = None
            else:
                extra.append((signature, payload))
            continue
        if signature == b"INDX":
            if len(payload) < 4:
                raise _error(
                    "INDX subrecord is shorter than 4 bytes.",
                    "invalid_quest_record",
                )
            stage_number, stage_flags, unknown = struct.unpack_from("<HBB", payload, 0)
            current_stage = {
                "stage": stage_number,
                "flags": stage_flags,
                "unknown": unknown,
                "logEntries": [],
                "present": set(),
            }
            stages.append(current_stage)
            current_log = None
            section = "stages"
            current_cond = None
            continue
        if signature == b"QSDT":
            if current_stage is None:
                raise _error(
                    "QSDT appears outside a stage.",
                    "invalid_quest_record",
                )
            current_log = {
                "flags": payload[0] if payload else 0,
                "textPayload": None,
                "textDisplay": None,
                "conditions": [],
                "nextQuestToken": None,
                "hasNextQuest": False,
            }
            current_stage["logEntries"].append(current_log)
            current_cond = None
            continue
        if signature == b"CNAM":
            if current_log is None:
                raise _error(
                    "CNAM log entry text appears before a QSDT log entry.",
                    "invalid_quest_record",
                )
            current_log["textPayload"] = payload
            current_log["textDisplay"] = _decode_text_payload(
                payload, localized=localized
            )
            continue
        if signature == b"NAM0":
            if current_log is None or len(payload) < 4:
                raise _error(
                    "NAM0 next quest appears outside a log entry or is too short.",
                    "invalid_quest_record",
                )
            current_log["nextQuestToken"] = _raw_ref_value(
                struct.unpack_from("<I", payload, 0)[0]
            )
            current_log["hasNextQuest"] = True
            continue
        if signature == b"QOBJ":
            if len(payload) < 2:
                raise _error(
                    "QOBJ subrecord is shorter than 2 bytes.",
                    "invalid_quest_record",
                )
            current_objective = {
                "objective": struct.unpack_from("<H", payload, 0)[0],
                "flags": 0,
                "displayPayload": None,
                "displayText": None,
                "targets": [],
                "present": set(),
            }
            objectives.append(current_objective)
            current_target = None
            section = "objectives"
            current_cond = None
            continue
        if signature == b"FNAM" and section == "objectives":
            if current_objective is None:
                raise _error(
                    "Objective FNAM appears before QOBJ.",
                    "invalid_quest_record",
                )
            if len(payload) >= 4:
                current_objective["flags"] = struct.unpack_from("<I", payload, 0)[0]
            elif len(payload) >= 2:
                current_objective["flags"] = struct.unpack_from("<H", payload, 0)[0]
            continue
        if signature == b"NNAM" and section == "objectives":
            if current_objective is None:
                raise _error(
                    "Objective NNAM appears before QOBJ.",
                    "invalid_quest_record",
                )
            current_objective["displayPayload"] = payload
            current_objective["displayText"] = _decode_text_payload(
                payload, localized=localized
            )
            continue
        if signature == b"QSTA":
            if current_objective is None or len(payload) < 8:
                raise _error(
                    "QSTA target appears outside an objective or is too short.",
                    "invalid_quest_record",
                )
            alias_id, target_flags, unused = struct.unpack_from("<iB3s", payload, 0)
            current_target = {
                "aliasToken": _raw_alias_value(alias_id),
                "flags": target_flags,
                "conditions": [],
                "unused": unused,
            }
            current_objective["targets"].append(current_target)
            current_cond = None
            continue
        if signature == b"ANAM":
            if len(payload) < 4:
                raise _error(
                    "ANAM subrecord is shorter than 4 bytes.",
                    "invalid_quest_record",
                )
            anam = struct.unpack_from("<I", payload, 0)[0]
            section = "aliases"
            current_cond = None
            continue
        extra.append((signature, payload))
    if editor_id is None:
        raise _error(
            "Quest record is missing its EDID subrecord.",
            "invalid_quest_record",
        )
    if dnam is None or len(dnam) < 12:
        raise _error(
            "Quest record is missing its 12-byte DNAM data subrecord.",
            "invalid_quest_record",
        )
    if alias_mode and not alias_done and alias_subrecords:
        # Last alias without ALED terminator; still parse it.
        pass
    flags, priority, form_version, _unknown_general, quest_type = struct.unpack_from(
        "<HBB4sI", dnam, 0
    )
    # Handle missing NEXT marker by splitting conditions that appeared after
    # CTDA but before stages: already classified if NEXT present. If absent,
    # top-level conditions were treated as dialogue conditions; keep that.
    aliases = _parse_alias_subrecords(alias_subrecords, localized=localized)
    if anam is None:
        max_alias = max((int(a["aliasId"]) for a in aliases), default=-1)
        anam = max_alias + 1 if aliases else 0
    event_payload = enam
    return {
        "editorId": editor_id.rstrip(b"\x00").decode("utf-8", "replace"),
        "namePayload": full,
        "name": _decode_text_payload(full, localized=localized),
        "flags": flags,
        "priority": priority,
        "formVersion": form_version,
        "questType": quest_type,
        "eventPayload": event_payload,
        "filterPayload": fltr,
        "globalTokens": qtgl,
        "dialogueConditions": dialogue_conditions,
        "conditions": conditions,
        "stages": stages,
        "objectives": objectives,
        "nextAliasId": anam,
        "aliases": aliases,
        "baseVmad": vmad,
        "extraSubrecords": extra,
        "hadNextMarker": seen_next,
    }


# ---------------------------------------------------------------------------
# Reference resolution
# ---------------------------------------------------------------------------


def _resolve_record_ref(
    token: Any,
    *,
    resolver: Any,
    masters: list[str] | None,
    target_name: str | None,
    field: str,
    expected: frozenset[str] | set[str] | None,
    final: bool,
) -> Any:
    if token is None:
        return None
    if _is_raw_ref(token):
        return int(token["__rawFormId"]) & 0xFFFFFFFF
    if _is_raw_alias(token):
        return int(token["__aliasId"])
    if final:
        resolution = resolver.resolve(token, field=field, expected=expected)
        assert masters is not None and target_name is not None
        raw = _dlg._raw_for_masters(resolution, masters, target_name, field=field)
        return raw
    resolver.resolve(token, field=field, expected=expected)
    return token


def _resolve_condition_entry(
    cond: dict[str, Any],
    *,
    resolver: Any,
    alias_maps: dict[str, Any],
    masters: list[str] | None,
    target_name: str | None,
    field: str,
    final: bool,
) -> dict[str, Any]:
    if "rawExisting" in cond or "raw" in cond:
        return copy.deepcopy(cond)
    out = copy.deepcopy(cond)
    # Explicit parameter alias overrides.
    for slot in ("parameter1", "parameter2"):
        key = f"{slot}AliasToken"
        if key in out and out[key] is not None:
            alias_id = _resolve_alias_token(
                out[key], alias_maps, field=f"{field}.{slot}Alias"
            )
            out[key] = alias_id
    # Standard reference tokens (record or alias symbol for parameter slots).
    if out.get("referenceToken") is not None:
        out["referenceResolution"] = _resolve_record_ref(
            out["referenceToken"],
            resolver=resolver,
            masters=masters,
            target_name=target_name,
            field=f"{field}.reference",
            expected=None,
            final=final,
        ) if final else _validate_condition_token(
            out["referenceToken"],
            resolver=resolver,
            alias_maps=alias_maps,
            field=f"{field}.reference",
            allow_alias=False,
        )
    for slot, token_key, res_key in (
        ("parameter1", "parameter1RefToken", "parameter1Resolution"),
        ("parameter2", "parameter2RefToken", "parameter2Resolution"),
    ):
        token = out.get(token_key)
        if token is None:
            continue
        if isinstance(token, str) and token.strip().startswith("$") and token.strip() in alias_maps["bySymbol"]:
            alias_id = _resolve_alias_token(
                token, alias_maps, field=f"{field}.{slot}Ref"
            )
            out[f"{slot}AliasToken"] = alias_id
        elif final:
            resolution = resolver.resolve(
                token, field=f"{field}.{slot}Ref", expected=None
            )
            out[res_key] = resolution
        else:
            resolver.resolve(token, field=f"{field}.{slot}Ref", expected=None)
    if final:
        # Apply explicit alias override to the packed parameter value.
        for slot in ("parameter1", "parameter2"):
            key = f"{slot}AliasToken"
            if key in out and out[key] is not None and not isinstance(out[key], dict):
                out[slot] = int(out[key])
                out.pop(f"{slot}Resolution", None)
        final_out: dict[str, Any] = {}
        for key, value in out.items():
            if key.endswith("Token") or key.endswith("AliasToken"):
                continue
            final_out[key] = value
        return final_out
    return out


def _resolve_quest_spec_checked(
    spec: dict[str, Any], **kwargs: Any
) -> dict[str, Any]:
    try:
        return _resolve_quest_spec(spec, **kwargs)
    except EditingError as exc:
        raise _wrap_editing(exc) from exc


def _validate_condition_token(
    token: Any,
    *,
    resolver: Any,
    alias_maps: dict[str, Any],
    field: str,
    allow_alias: bool,
) -> None:
    if allow_alias and isinstance(token, str) and token.strip().startswith("$") and token.strip() in alias_maps["bySymbol"]:
        return
    resolver.resolve(token, field=field, expected=None)


def _resolve_quest_spec(
    spec: dict[str, Any],
    *,
    resolver: Any,
    alias_maps: dict[str, Any],
    masters: list[str] | None,
    target_name: str | None,
    self_identity: tuple[str, int],
    final: bool,
) -> dict[str, Any]:
    out = copy.deepcopy(spec)
    out["globalTokens"] = [
        _resolve_record_ref(
            token,
            resolver=resolver,
            masters=masters,
            target_name=target_name,
            field=f"text_display_globals[{index}]",
            expected=frozenset({"GLOB"}),
            final=final,
        )
        for index, token in enumerate(spec.get("globalTokens") or [])
    ]
    out["dialogueConditions"] = [
        _resolve_condition_entry(
            cond,
            resolver=resolver,
            alias_maps=alias_maps,
            masters=masters,
            target_name=target_name,
            field=f"dialogue_conditions[{index}]",
            final=final,
        )
        for index, cond in enumerate(spec.get("dialogueConditions") or [])
    ]
    out["conditions"] = [
        _resolve_condition_entry(
            cond,
            resolver=resolver,
            alias_maps=alias_maps,
            masters=masters,
            target_name=target_name,
            field=f"conditions[{index}]",
            final=final,
        )
        for index, cond in enumerate(spec.get("conditions") or [])
    ]
    out_stages: list[dict[str, Any]] = []
    for stage_index, stage in enumerate(spec.get("stages") or []):
        stage_out = copy.deepcopy(stage)
        logs_out: list[dict[str, Any]] = []
        for log_index, log in enumerate(stage.get("logEntries") or []):
            log_out = copy.deepcopy(log)
            token = log_out.get("nextQuestToken")
            if token is not None:
                log_out["nextQuestToken"] = _resolve_record_ref(
                    token,
                    resolver=resolver,
                    masters=masters,
                    target_name=target_name,
                    field=f"stages[{stage_index}].log_entries[{log_index}].next_quest",
                    expected=frozenset({"QUST"}),
                    final=final,
                )
            log_out["conditions"] = [
                _resolve_condition_entry(
                    cond,
                    resolver=resolver,
                    alias_maps=alias_maps,
                    masters=masters,
                    target_name=target_name,
                    field=f"stages[{stage_index}].log_entries[{log_index}].conditions[{cond_index}]",
                    final=final,
                )
                for cond_index, cond in enumerate(log.get("conditions") or [])
            ]
            logs_out.append(log_out)
        stage_out["logEntries"] = logs_out
        out_stages.append(stage_out)
    out["stages"] = out_stages
    out_objectives: list[dict[str, Any]] = []
    for obj_index, objective in enumerate(spec.get("objectives") or []):
        obj_out = copy.deepcopy(objective)
        targets_out: list[dict[str, Any]] = []
        for target_index, target in enumerate(objective.get("targets") or []):
            target_out = copy.deepcopy(target)
            target_out["aliasToken"] = _resolve_alias_token(
                target.get("aliasToken"),
                alias_maps,
                field=f"objectives[{obj_index}].targets[{target_index}].alias",
                allow_zero=True,
            )
            target_out["conditions"] = [
                _resolve_condition_entry(
                    cond,
                    resolver=resolver,
                    alias_maps=alias_maps,
                    masters=masters,
                    target_name=target_name,
                    field=f"objectives[{obj_index}].targets[{target_index}].conditions[{cond_index}]",
                    final=final,
                )
                for cond_index, cond in enumerate(target.get("conditions") or [])
            ]
            targets_out.append(target_out)
        obj_out["targets"] = targets_out
        out_objectives.append(obj_out)
    out["objectives"] = out_objectives
    aliases_out: list[dict[str, Any]] = []
    for alias_index, alias in enumerate(spec.get("aliases") or []):
        alias_out = copy.deepcopy(alias)
        prefix = f"aliases[{alias_index}]"
        alias_out["conditions"] = [
            _resolve_condition_entry(
                cond,
                resolver=resolver,
                alias_maps=alias_maps,
                masters=masters,
                target_name=target_name,
                field=f"{prefix}.conditions[{cond_index}]",
                final=final,
            )
            for cond_index, cond in enumerate(alias.get("conditions") or [])
        ]
        for key, expected in (
            ("forcedReference", frozenset({"REFR", "ACHR"})),
            ("uniqueActor", frozenset({"NPC_"})),
            ("specificLocation", frozenset({"LCTN"})),
            ("displayName", frozenset({"MESG"})),
            ("voiceType", frozenset({"FLST", "NPC_"})),
        ):
            token = alias_out.get(key)
            if token is not None:
                if _is_raw_ref(token) and int(token["__rawFormId"]) == 0 and key == "voiceType":
                    alias_out[key] = 0
                else:
                    alias_out[key] = _resolve_record_ref(
                        token,
                        resolver=resolver,
                        masters=masters,
                        target_name=target_name,
                        field=f"{prefix}.{key}",
                        expected=expected,
                        final=final,
                    )
        loc_ref = alias_out.get("locationAliasReference")
        if loc_ref is not None:
            loc_ref["alias"] = _resolve_alias_token(
                loc_ref.get("alias"),
                alias_maps,
                field=f"{prefix}.location_alias_reference.alias",
            )
            for key, field_name, expected in (
                ("keyword", "keyword", frozenset({"KYWD"})),
                ("refType", "ref_type", frozenset({"LCRT"})),
            ):
                token = loc_ref.get(key)
                if token is not None:
                    loc_ref[key] = _resolve_record_ref(
                        token,
                        resolver=resolver,
                        masters=masters,
                        target_name=target_name,
                        field=f"{prefix}.location_alias_reference.{field_name}",
                        expected=expected,
                        final=final,
                    )
        create_ref = alias_out.get("createReferenceToObject")
        if create_ref is not None:
            create_ref["alias"] = _resolve_alias_token(
                create_ref.get("alias"),
                alias_maps,
                field=f"{prefix}.create_reference_to_object.alias",
            )
            create_ref["object"] = _resolve_record_ref(
                create_ref.get("object"),
                resolver=resolver,
                masters=masters,
                target_name=target_name,
                field=f"{prefix}.create_reference_to_object.object",
                expected=None,
                final=final,
            )
        external = alias_out.get("externalAliasReference")
        if external is not None:
            quest_token = external.get("quest")
            if _is_raw_ref(quest_token):
                raw_quest = int(quest_token["__rawFormId"]) & 0xFFFFFFFF
                origin_guess, object_guess = _records._record_origin(
                    raw_quest,
                    list(getattr(resolver, "masters", []) or []),
                    str(getattr(resolver, "target_name", "") or ""),
                )
                is_self = (
                    origin_guess.casefold() == self_identity[0].casefold()
                    and object_guess == int(self_identity[1])
                )
                if final:
                    external["quest"] = raw_quest
            else:
                quest_resolution = resolver.resolve(
                    quest_token,
                    field=f"{prefix}.external_alias_reference.quest",
                    expected=frozenset({"QUST"}),
                )
                if final:
                    assert masters is not None and target_name is not None
                    quest_raw = _dlg._raw_for_masters(
                        quest_resolution,
                        masters,
                        target_name,
                        field=f"{prefix}.external_alias_reference.quest",
                    )
                    external["quest"] = quest_raw
                is_self = (
                    str(quest_resolution.get("origin") or "").casefold()
                    == self_identity[0].casefold()
                    and int(quest_resolution.get("objectId") or 0)
                    == int(self_identity[1])
                )
            external_alias_token = external.get("alias")
            if is_self:
                external["alias"] = _resolve_alias_token(
                    external_alias_token,
                    alias_maps,
                    field=f"{prefix}.external_alias_reference.alias",
                )
            else:
                if _is_raw_alias(external_alias_token):
                    external["alias"] = int(external_alias_token["__aliasId"])
                elif isinstance(external_alias_token, int) and not isinstance(external_alias_token, bool):
                    if not 0 <= external_alias_token <= 0xFFFF:
                        raise _error(
                            f"{prefix}.external_alias_reference.alias is outside 0 to 65535.",
                            "invalid_alias_reference",
                            field=f"{prefix}.external_alias_reference.alias",
                        )
                    external["alias"] = int(external_alias_token)
                elif isinstance(external_alias_token, str) and external_alias_token.strip().isdigit():
                    value = int(external_alias_token.strip())
                    if not 0 <= value <= 0xFFFF:
                        raise _error(
                            f"{prefix}.external_alias_reference.alias is outside 0 to 65535.",
                            "invalid_alias_reference",
                            field=f"{prefix}.external_alias_reference.alias",
                        )
                    external["alias"] = value
                else:
                    raise _error(
                        f"{prefix}.external_alias_reference.alias must be an integer alias id when the quest is external.",
                        "invalid_alias_reference",
                        field=f"{prefix}.external_alias_reference.alias",
                    )
        aliases_out.append(alias_out)
    out["aliases"] = aliases_out
    return out


# ---------------------------------------------------------------------------
# VMAD operations
# ---------------------------------------------------------------------------


def _existing_script_names(scripts: list[Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for script in scripts or []:
        if isinstance(script, dict) and isinstance(script.get("name"), str):
            out[script["name"].casefold()] = script
    return out


def _transform_vmad_value(value: Any, alias_maps: dict[str, Any] | None) -> Any:
    if not alias_maps:
        return value
    if isinstance(value, str) and value.strip().startswith("$"):
        alias = alias_maps.get("bySymbol", {}).get(value.strip())
        if alias is not None:
            return {"alias": int(alias["aliasId"])}
        return value
    if isinstance(value, list):
        return [_transform_vmad_value(item, alias_maps) for item in value]
    if isinstance(value, dict):
        return {
            key: _transform_vmad_value(item, alias_maps)
            for key, item in value.items()
        }
    return value


def _script_ops_for_target(
    scripts: list[dict[str, Any]],
    *,
    existing_scripts: list[Any],
    alias_id: int | None = None,
    field_prefix: str,
    alias_maps: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    ops: list[dict[str, Any]] = []
    existing = _existing_script_names(existing_scripts)
    for script_index, script in enumerate(scripts):
        name = script["name"]
        existing_script = existing.get(name.casefold())
        base_alias = {"alias": alias_id} if alias_id is not None else {}
        if existing_script is None:
            op: dict[str, Any] = {
                "op": "add_script",
                "script": name,
                **base_alias,
            }
            if script.get("status") is not None:
                op["status"] = script["status"]
            ops.append(op)
            existing_props: set[str] = set()
        else:
            existing_props = {
                str(prop.get("name", "")).casefold()
                for prop in (existing_script.get("properties") or [])
                if isinstance(prop, dict)
            }
        for prop in script.get("properties") or []:
            prop_name = prop["name"]
            exists = prop_name.casefold() in existing_props
            op = {
                "op": "set_property" if exists else "add_property",
                "script": name,
                "property": prop_name,
                **base_alias,
            }
            if not exists:
                op["type"] = prop["type"]
            elif prop.get("type") is not None:
                op["type"] = prop["type"]
            if "value" in prop:
                op["value"] = _transform_vmad_value(prop["value"], alias_maps)
            elif not exists:
                op["value"] = None
            if "status" in prop:
                op["status"] = prop["status"]
            if exists and "type" not in prop:
                # For set_property, omit type unless explicitly supplied.
                op.pop("type", None)
            ops.append(op)
            existing_props.add(prop_name.casefold())
    return ops


def _build_vmad_ops(
    spec: dict[str, Any],
    *,
    existing_parsed: dict[str, Any] | None,
    quest_raw: int,
    fragment_file: Any = _UNSET,
    alias_maps: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    ops: list[dict[str, Any]] = []
    frag_spec = spec.get("fragmentFile")
    if fragment_file is not _UNSET:
        frag_spec = fragment_file
    if frag_spec is not None:
        ops.append({"op": "set_fragment_file", "fileName": frag_spec})
    existing_record_scripts = (
        list(existing_parsed.get("scripts") or [])
        if isinstance(existing_parsed, dict)
        else []
    )
    ops.extend(
        _script_ops_for_target(
            spec.get("scripts") or [],
            existing_scripts=existing_record_scripts,
            field_prefix="scripts",
            alias_maps=alias_maps,
        )
    )
    existing_frag = (
        existing_parsed.get("fragments")
        if isinstance(existing_parsed, dict)
        and isinstance(existing_parsed.get("fragments"), dict)
        else {}
    )
    existing_fragments = existing_frag.get("fragments") or []
    existing_stage_fragments = {
        int(entry.get("stage", entry.get("index", -1))): entry
        for entry in existing_fragments
        if isinstance(entry, dict)
    }
    for index, frag in enumerate(spec.get("fragments") or []):
        stage = int(frag["stage"])
        existing_entry = existing_stage_fragments.get(stage)
        op_name = "set_fragment" if existing_entry is not None else "add_fragment"
        ops.append(
            {
                "op": op_name,
                "kind": "stage",
                "stage": stage,
                "logEntry": int(frag["logEntry"]),
                "scriptName": frag["scriptName"],
                "fragmentName": frag["fragmentName"],
            }
        )
    existing_aliases = {
        int(entry.get("object", {}).get("alias", -1)): entry
        for entry in (existing_frag.get("aliases") or [])
        if isinstance(entry, dict)
        and isinstance(entry.get("object"), dict)
        and int(entry.get("object", {}).get("alias", -1)) >= 0
    }
    alias_ops = list(ops)
    for alias_index, alias in enumerate(spec.get("aliases") or []):
        scripts = alias.get("scripts") or []
        if not scripts:
            continue
        alias_id = int(alias["aliasId"])
        existing_alias = existing_aliases.get(alias_id)
        if existing_alias is None:
            alias_ops.append(
                {
                    "op": "add_alias",
                    "alias": alias_id,
                    "objectFormId": int(quest_raw) & 0xFFFFFFFF,
                }
            )
            existing_alias_scripts: list[Any] = []
        else:
            existing_alias_scripts = list(existing_alias.get("scripts") or [])
        alias_ops.extend(
            _script_ops_for_target(
                scripts,
                existing_scripts=existing_alias_scripts,
                alias_id=alias_id,
                field_prefix=f"aliases[{alias_index}].scripts",
                alias_maps=alias_maps,
            )
        )
    ops = alias_ops
    for op_index, raw in enumerate(spec.get("vmadOperations") or []):
        if not isinstance(raw, dict):
            raise _error(
                f"vmad_operations[{op_index}] must be an object.",
                "invalid_operation",
                field=f"vmad_operations[{op_index}]",
            )
        ops.append(copy.deepcopy(raw))
    return ops


def _vmad_existing_parsed(vmad: bytes | None) -> dict[str, Any] | None:
    if vmad is None:
        return None
    try:
        return parse_vmad(vmad, record_type=QUST_SIGNATURE)
    except VmadError:
        return None


def _vmad_report(parsed: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(parsed, dict):
        return None
    frag = parsed.get("fragments") if isinstance(parsed.get("fragments"), dict) else {}
    aliases = []
    for alias in frag.get("aliases") or []:
        if not isinstance(alias, dict):
            continue
        obj = alias.get("object") if isinstance(alias.get("object"), dict) else {}
        aliases.append(
            {
                "alias": int(obj.get("alias", -1)),
                "objectFormId": int(obj.get("rawFormId", 0)),
                "version": int(alias.get("version", 0)),
                "objectFormat": int(alias.get("objectFormat", 0)),
                "scripts": [
                    {
                        "name": script.get("name"),
                        "status": int(script.get("status", 0)),
                        "properties": [
                            str(prop.get("name"))
                            for prop in (script.get("properties") or [])
                            if isinstance(prop, dict)
                        ],
                    }
                    for script in (alias.get("scripts") or [])
                    if isinstance(script, dict)
                ],
            }
        )
    return {
        "scripts": [
            {
                "name": script.get("name"),
                "status": int(script.get("status", 0)),
                "properties": [
                    str(prop.get("name"))
                    for prop in (script.get("properties") or [])
                    if isinstance(prop, dict)
                ],
            }
            for script in (parsed.get("scripts") or [])
            if isinstance(script, dict)
        ],
        "fragmentFile": frag.get("fileName"),
        "fragments": [
            {
                "kind": entry.get("kind"),
                "stage": entry.get("stage", entry.get("index")),
                "logEntry": entry.get("logEntry"),
                "scriptName": entry.get("scriptName"),
                "fragmentName": entry.get("fragmentName"),
            }
            for entry in (frag.get("fragments") or [])
            if isinstance(entry, dict)
        ],
        "aliases": aliases,
    }


def _build_vmad(
    spec: dict[str, Any],
    *,
    resolver: Any,
    existing_vmad: bytes | None,
    existing_parsed: dict[str, Any] | None,
    masters: list[str] | None,
    target_name: str | None,
    quest_raw: int,
    final: bool,
    alias_maps: dict[str, Any] | None = None,
    field_prefix: str = "vmad",
) -> dict[str, Any] | None:
    ops = _build_vmad_ops(
        spec,
        existing_parsed=existing_parsed,
        quest_raw=quest_raw,
        alias_maps=alias_maps,
    )
    if not ops:
        return None

    if final:
        assert masters is not None and target_name is not None

        def resolve_object(value: Any) -> tuple[int, dict[str, Any]]:
            resolution = resolver.resolve(value, field=f"{field_prefix}.script")
            raw = _dlg._raw_for_masters(
                resolution, masters, target_name, field=f"{field_prefix}.script"
            )
            return raw, _dlg._resolution_summary(resolution)

    else:

        def resolve_object(value: Any) -> tuple[int, dict[str, Any]]:
            resolution = resolver.resolve(value, field=f"{field_prefix}.script")
            return 0, _dlg._resolution_summary(resolution)

    try:
        return _vmad_edit.edit_vmad_bytes(
            existing_vmad,
            record_type=QUST_SIGNATURE,
            operations=ops,
            resolve_object=resolve_object,
            record_form_id=int(quest_raw) & 0xFFFFFFFF,
        )
    except EditingError as exc:
        raise _error(
            exc.message,
            getattr(exc, "code", "invalid_vmad_edit"),
            **dict(getattr(exc, "details", {}) or {}),
        ) from exc


# ---------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------


def _encode_condition_entry(
    cond: dict[str, Any],
    *,
    masters: list[str],
    target_name: str,
    field: str,
) -> list[tuple[bytes, bytes]]:
    if "rawExisting" in cond:
        raw = cond["rawExisting"]
        out: list[tuple[bytes, bytes]] = []
        if raw.get("ctda"):
            out.append((b"CTDA", raw["ctda"]))
        if raw.get("cis2") is not None:
            out.append((b"CIS2", raw["cis2"]))
        return out
    ctda, cis2 = _dlg._encode_condition(
        cond, masters=masters, target_name=target_name, field=field
    )
    out = [(b"CTDA", ctda)]
    if cis2 is not None:
        out.append((b"CIS2", cis2))
    return out


def _encode_condition_list(
    conditions: list[dict[str, Any]],
    *,
    masters: list[str],
    target_name: str,
    field_prefix: str,
) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = []
    for index, cond in enumerate(conditions):
        out.extend(
            _encode_condition_entry(
                cond,
                masters=masters,
                target_name=target_name,
                field=f"{field_prefix}[{index}]",
            )
        )
    return out


def _condition_report(cond: dict[str, Any]) -> dict[str, Any]:
    if "rawExisting" in cond:
        raw = cond["rawExisting"]
        report = _dlg._condition_report(raw.get("ctda") or b"")
        if raw.get("cis2") is not None:
            report["parameter2String"] = raw["cis2"].rstrip(b"\x00").decode(
                "cp1252", "replace"
            )
        return report
    if "raw" in cond:
        return cond.get("report") or _dlg._condition_report(cond["raw"])
    return cond.get("_report") or _condition_report_from_fields(cond)


def _condition_report_from_fields(cond: dict[str, Any]) -> dict[str, Any]:
    operator_byte = int(cond.get("operatorByte", 0))
    return {
        "operator": _dlg.CONDITION_OPERATOR_NAMES.get(
            operator_byte & 0x07, str(operator_byte)
        ),
        "operatorRaw": operator_byte,
        "comparisonValue": round(float(cond.get("comparison", 1.0)), 6),
        "functionIndex": int(cond.get("function", 0)),
        "parameter1": int(cond.get("parameter1", 0)),
        "parameter2": int(cond.get("parameter2", 0)),
        "parameter3": int(cond.get("parameter3", -1)),
        "runOn": _dlg.RUN_ON_NAMES.get(int(cond.get("runOn", 0)), str(cond.get("runOn", 0))),
        "runOnRaw": int(cond.get("runOn", 0)),
        "referenceRaw": None,
    }


def _encode_alias_subrecords(
    alias: dict[str, Any],
    *,
    masters: list[str],
    target_name: str,
    field_prefix: str,
) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = []
    alias_id = int(alias["aliasId"])
    start_sig = b"ALST" if alias.get("type") != "location" else b"ALLS"
    out.append((start_sig, struct.pack("<I", alias_id)))
    out.append((b"ALID", alias["namePayload"]))
    out.append(
        (
            b"FNAM",
            struct.pack(
                "<HH",
                int(alias.get("flags", 0)) & 0xFFFF,
                int(alias.get("additionalFlags", 0)) & 0xFFFF,
            ),
        )
    )
    if alias.get("specificLocation") is not None:
        out.append(
            (
                b"ALFL",
                struct.pack("<I", int(alias["specificLocation"]) & 0xFFFFFFFF),
            )
        )
    if alias.get("forcedReference") is not None:
        out.append(
            (
                b"ALFR",
                struct.pack("<I", int(alias["forcedReference"]) & 0xFFFFFFFF),
            )
        )
    if alias.get("uniqueActor") is not None:
        out.append(
            (b"ALUA", struct.pack("<I", int(alias["uniqueActor"]) & 0xFFFFFFFF))
        )
    loc_ref = alias.get("locationAliasReference")
    if loc_ref is not None:
        out.append((b"ALFA", struct.pack("<I", int(loc_ref.get("alias", 0)) & 0xFFFFFFFF)))
        if loc_ref.get("keyword") is not None:
            out.append(
                (b"KNAM", struct.pack("<I", int(loc_ref["keyword"]) & 0xFFFFFFFF))
            )
        if loc_ref.get("refType") is not None:
            out.append(
                (b"ALRT", struct.pack("<I", int(loc_ref["refType"]) & 0xFFFFFFFF))
            )
    external = alias.get("externalAliasReference")
    if external is not None:
        out.append(
            (b"ALEQ", struct.pack("<I", int(external["quest"]) & 0xFFFFFFFF))
        )
        out.append(
            (b"ALEA", struct.pack("<I", int(external["alias"]) & 0xFFFFFFFF))
        )
    create_ref = alias.get("createReferenceToObject")
    if create_ref is not None:
        out.append(
            (
                b"ALCO",
                struct.pack("<I", int(create_ref["object"]) & 0xFFFFFFFF),
            )
        )
        out.append(
            (
                b"ALCA",
                struct.pack(
                    "<HH",
                    int(create_ref.get("alias", 0)) & 0xFFFF,
                    int(create_ref.get("create", 0)) & 0xFFFF,
                ),
            )
        )
        out.append(
            (
                b"ALCL",
                struct.pack("<I", int(create_ref.get("level", 0)) & 0xFFFFFFFF),
            )
        )
    out.extend(
        _encode_condition_list(
            alias.get("conditions") or [],
            masters=masters,
            target_name=target_name,
            field_prefix=f"{field_prefix}.conditions",
        )
    )
    if alias.get("displayName") is not None:
        out.append(
            (b"ALDN", struct.pack("<I", int(alias["displayName"]) & 0xFFFFFFFF))
        )
    for signature, payload in alias.get("extra") or []:
        out.append((signature, payload))
    if alias.get("voiceType") is not None:
        out.append(
            (b"VTCK", struct.pack("<I", int(alias["voiceType"]) & 0xFFFFFFFF))
        )
    out.append((b"ALED", b""))
    return out


def _build_qust_subrecords(
    spec: dict[str, Any],
    *,
    masters: list[str],
    target_name: str,
    vmad_bytes: bytes | None,
) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = [
        (b"EDID", _dlg._editor_payload(spec["editorId"]))
    ]
    if vmad_bytes is not None:
        out.append((b"VMAD", bytes(vmad_bytes)))
    if spec.get("namePayload") is not None:
        out.append((b"FULL", spec["namePayload"]))
    out.append(
        (
            b"DNAM",
            struct.pack(
                "<HBB4sI",
                int(spec.get("flags", 0)) & 0xFFFF,
                int(spec.get("priority", 0)) & 0xFF,
                int(spec.get("formVersion", 0)) & 0xFF,
                b"\x00" * 4,
                int(spec.get("questType", 0)) & 0xFFFFFFFF,
            ),
        )
    )
    if spec.get("eventPayload") is not None:
        out.append((b"ENAM", spec["eventPayload"]))
    for token in spec.get("globalTokens") or []:
        raw = (
            int(token["__rawFormId"])
            if _is_raw_ref(token)
            else int(token)
        )
        out.append((b"QTGL", struct.pack("<I", raw & 0xFFFFFFFF)))
    if spec.get("filterPayload") is not None:
        out.append((b"FLTR", spec["filterPayload"]))
    out.extend(
        _encode_condition_list(
            spec.get("dialogueConditions") or [],
            masters=masters,
            target_name=target_name,
            field_prefix="dialogue_conditions",
        )
    )
    out.append((b"NEXT", b""))
    out.extend(
        _encode_condition_list(
            spec.get("conditions") or [],
            masters=masters,
            target_name=target_name,
            field_prefix="conditions",
        )
    )
    for stage_index, stage in enumerate(spec.get("stages") or []):
        out.append(
            (
                b"INDX",
                struct.pack(
                    "<HBB",
                    int(stage["stage"]) & 0xFFFF,
                    int(stage.get("flags", 0)) & 0xFF,
                    int(stage.get("unknown", 0)) & 0xFF,
                ),
            )
        )
        for log_index, log in enumerate(stage.get("logEntries") or []):
            out.append((b"QSDT", bytes([int(log.get("flags", 0)) & 0xFF])))
            out.extend(
                _encode_condition_list(
                    log.get("conditions") or [],
                    masters=masters,
                    target_name=target_name,
                    field_prefix=f"stages[{stage_index}].log_entries[{log_index}].conditions",
                )
            )
            if log.get("textPayload") is not None:
                out.append((b"CNAM", log["textPayload"]))
            next_raw = log.get("nextQuestToken")
            if next_raw is not None:
                if _is_raw_ref(next_raw):
                    next_raw = int(next_raw["__rawFormId"])
                out.append((b"NAM0", struct.pack("<I", int(next_raw) & 0xFFFFFFFF)))
    for obj_index, objective in enumerate(spec.get("objectives") or []):
        out.append((b"QOBJ", struct.pack("<H", int(objective["objective"]) & 0xFFFF)))
        out.append((b"FNAM", struct.pack("<I", int(objective.get("flags", 0)) & 0xFFFFFFFF)))
        if objective.get("displayPayload") is not None:
            out.append((b"NNAM", objective["displayPayload"]))
        for target_index, target in enumerate(objective.get("targets") or []):
            alias_token = target.get("aliasToken", 0)
            if _is_raw_alias(alias_token):
                alias_id = int(alias_token["__aliasId"])
            else:
                alias_id = int(alias_token)
            out.append(
                (
                    b"QSTA",
                    struct.pack(
                        "<iB3s",
                        alias_id,
                        int(target.get("flags", 0)) & 0xFF,
                        target.get("unused", b"\x00\x00\x00") if isinstance(target.get("unused"), bytes) and len(target.get("unused")) == 3 else b"\x00\x00\x00",
                    ),
                )
            )
            out.extend(
                _encode_condition_list(
                    target.get("conditions") or [],
                    masters=masters,
                    target_name=target_name,
                    field_prefix=f"objectives[{obj_index}].targets[{target_index}].conditions",
                )
            )
    out.append((b"ANAM", struct.pack("<I", int(spec["nextAliasId"]) & 0xFFFFFFFF)))
    for alias_index, alias in enumerate(spec.get("aliases") or []):
        out.extend(
            _encode_alias_subrecords(
                alias,
                masters=masters,
                target_name=target_name,
                field_prefix=f"aliases[{alias_index}]",
            )
        )
    for signature, payload in spec.get("extraSubrecords") or []:
        out.append((signature, payload))
    return out


# ---------------------------------------------------------------------------
# Reports and verification
# ---------------------------------------------------------------------------


def _alias_report(alias: dict[str, Any], *, index: int, vmad: dict[str, Any] | None, target_name: str, masters: list[str]) -> dict[str, Any]:
    def ref_report(value: Any) -> dict[str, Any] | None:
        if value is None:
            return None
        if _is_raw_ref(value):
            raw = int(value["__rawFormId"])
            return {"rawFormId": raw, "formId": hex32(raw)}
        raw = int(value)
        return {"rawFormId": raw, "formId": hex32(raw)}

    loc_ref = alias.get("locationAliasReference")
    loc_report = None
    if loc_ref is not None:
        loc_report = {
            "alias": (
                int(loc_ref["alias"]["__aliasId"])
                if _is_raw_alias(loc_ref.get("alias"))
                else loc_ref.get("alias")
            ),
            "keyword": ref_report(loc_ref.get("keyword")),
            "refType": ref_report(loc_ref.get("refType")),
        }
    create_ref = alias.get("createReferenceToObject")
    create_report = None
    if create_ref is not None:
        create_report = {
            "object": ref_report(create_ref.get("object")),
            "alias": (
                int(create_ref["alias"]["__aliasId"])
                if _is_raw_alias(create_ref.get("alias"))
                else create_ref.get("alias")
            ),
            "create": int(create_ref.get("create", 0)),
            "level": int(create_ref.get("level", 0)),
        }
    external = alias.get("externalAliasReference")
    external_report = None
    if external is not None:
        external_report = {
            "quest": ref_report(external.get("quest")),
            "alias": (
                int(external["alias"]["__aliasId"])
                if _is_raw_alias(external.get("alias"))
                else external.get("alias")
            ),
        }
    alias_vmad = None
    if vmad is not None:
        alias_vmad = next(
            (
                item
                for item in vmad.get("aliases") or []
                if item.get("alias") == int(alias["aliasId"])
            ),
            None,
        )
    return {
        "index": index,
        "alias": int(alias["aliasId"]),
        "type": alias.get("type"),
        "name": alias.get("name"),
        "symbol": alias.get("symbol"),
        "flags": int(alias.get("flags", 0)),
        "additionalFlags": int(alias.get("additionalFlags", 0)),
        "conditions": [_condition_report(c) for c in (alias.get("conditions") or [])],
        "forcedReference": ref_report(alias.get("forcedReference")),
        "uniqueActor": ref_report(alias.get("uniqueActor")),
        "specificLocation": ref_report(alias.get("specificLocation")),
        "locationAliasReference": loc_report,
        "createReferenceToObject": create_report,
        "externalAliasReference": external_report,
        "displayName": ref_report(alias.get("displayName")),
        "voiceType": ref_report(alias.get("voiceType")),
        "vmad": alias_vmad,
        "scripts": (alias_vmad or {}).get("scripts") if alias_vmad else [],
    }


def _stage_report(stage: dict[str, Any], *, index: int) -> dict[str, Any]:
    logs = []
    for log_index, log in enumerate(stage.get("logEntries") or []):
        logs.append(
            {
                "index": log_index,
                "flags": int(log.get("flags", 0)),
                "completeQuest": bool(int(log.get("flags", 0)) & 1),
                "failQuest": bool(int(log.get("flags", 0)) & 2),
                "text": log.get("textDisplay"),
                "conditions": [
                    _condition_report(c) for c in (log.get("conditions") or [])
                ],
                "nextQuest": _quest_next_report(log.get("nextQuestToken")),
            }
        )
    return {
        "index": index,
        "stage": int(stage["stage"]),
        "flags": int(stage.get("flags", 0)),
        "unknown": int(stage.get("unknown", 0)),
        "logEntries": logs,
    }


def _objective_report(objective: dict[str, Any], *, index: int) -> dict[str, Any]:
    targets = []
    for target_index, target in enumerate(objective.get("targets") or []):
        alias_token = target.get("aliasToken")
        alias_id = (
            int(alias_token["__aliasId"])
            if _is_raw_alias(alias_token)
            else int(alias_token)
        )
        targets.append(
            {
                "index": target_index,
                "alias": alias_id,
                "flags": int(target.get("flags", 0)),
                "conditions": [
                    _condition_report(c) for c in (target.get("conditions") or [])
                ],
            }
        )
    return {
        "index": index,
        "objective": int(objective["objective"]),
        "flags": int(objective.get("flags", 0)),
        "orWithPrevious": bool(int(objective.get("flags", 0)) & 1),
        "displayText": objective.get("displayText"),
        "targets": targets,
    }


def _quest_next_report(token: Any) -> dict[str, Any] | None:
    if token is None:
        return None
    if _is_raw_ref(token):
        raw = int(token["__rawFormId"])
    else:
        raw = int(token)
    return {"rawFormId": raw, "formId": hex32(raw)}


def _model_int(value: Any) -> int:
    if hasattr(value, "raw"):
        return int(value.raw)
    if hasattr(value, "value"):
        return int(value.value)
    return int(value)


def _model_ref(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return int(value.get("raw", 0))
    if hasattr(value, "raw"):
        return int(value.raw)
    if hasattr(value, "raw_form_id"):
        return int(value.raw_form_id)
    return int(value)


def _verify_condition_model(conds: Any, expected: list[dict[str, Any]], *, label: str, localized: bool) -> None:
    actual = list(conds or ())
    if len(actual) != len(expected):
        raise _error(
            f"bethkit decoded {len(actual)} {label} condition(s), expected {len(expected)}.",
            "draft_verification_failed",
        )
    for index, (cond_model, exp) in enumerate(zip(actual, expected)):
        if "rawExisting" in exp:
            raw = exp["rawExisting"].get("ctda") or b""
            expected_function = struct.unpack_from("<H", raw, 8)[0] if len(raw) >= 32 else None
        elif "raw" in exp:
            raw = exp["raw"]
            expected_function = struct.unpack_from("<H", raw, 8)[0] if len(raw) >= 32 else None
        else:
            expected_function = int(exp.get("function", 0))
        if expected_function is None:
            continue
        ctda = getattr(cond_model, "ctda", None)
        if ctda is not None and hasattr(ctda, "function"):
            if _model_int(ctda.function) != expected_function:
                raise _error(
                    f"bethkit decoded unexpected {label} condition {index} function.",
                    "draft_verification_failed",
                )


def _verify_quest_draft(
    draft: bytes,
    *,
    target_name: str,
    quest_raw: int,
    expected_spec: dict[str, Any],
    expected_subrecords: list[tuple[bytes, bytes]],
    expected_vmad_report: dict[str, Any] | None,
    localized: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    try:
        parsed = _records.parse_plugin_bytes(draft, name=target_name)
    except EditingError as exc:
        raise _error(
            f"Staged quest draft could not be reopened: {exc.message}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    found = _dlg._find_record_with_path(parsed, quest_raw, b"QUST")
    if found is None:
        raise _error(
            "Staged quest draft is missing the QUST record.",
            "draft_verification_failed",
            plugin=target_name,
            formId=hex32(quest_raw),
        )
    quest_record, ancestors, _parent, _index = found
    if ancestors and ancestors[0].label == QUST_GROUP_LABEL and ancestors[0].group_type != 0:
        raise _error(
            "QUST record is not inside a top-level QUST group.",
            "draft_verification_failed",
            formId=hex32(quest_raw),
        )
    reopened_subrecords = _records._record_subrecords(quest_record)
    if reopened_subrecords != expected_subrecords:
        raise _error(
            "Reopened QUST subrecords do not match the staged quest data or order.",
            "draft_verification_failed",
            formId=hex32(quest_raw),
        )
    # Confirm the structured parser round-trips the staged record.
    try:
        parsed_spec = _parse_qust_record(quest_record, localized=localized)
    except QuestAuthoringError as exc:
        raise _error(
            f"Reopened QUST record could not be parsed: {exc.message}",
            "draft_verification_failed",
            formId=hex32(quest_raw),
        ) from exc
    if parsed_spec["editorId"] != expected_spec["editorId"]:
        raise _error(
            "Reopened QUST Editor ID does not match the requested value.",
            "draft_verification_failed",
            formId=hex32(quest_raw),
        )
    if [int(s["stage"]) for s in parsed_spec["stages"]] != [
        int(s["stage"]) for s in expected_spec["stages"]
    ]:
        raise _error(
            "Reopened QUST stage order does not match the requested order.",
            "draft_verification_failed",
            formId=hex32(quest_raw),
        )
    if [int(o["objective"]) for o in parsed_spec["objectives"]] != [
        int(o["objective"]) for o in expected_spec["objectives"]
    ]:
        raise _error(
            "Reopened QUST objective order does not match the requested order.",
            "draft_verification_failed",
            formId=hex32(quest_raw),
        )
    if [int(a["aliasId"]) for a in parsed_spec["aliases"]] != [
        int(a["aliasId"]) for a in expected_spec["aliases"]
    ]:
        raise _error(
            "Reopened QUST alias order does not match the requested order.",
            "draft_verification_failed",
            formId=hex32(quest_raw),
        )

    import bethkit as bk

    findings: list[dict[str, Any]] = []
    verification: dict[str, Any] = {
        "verified": True,
        "bethkitDecoded": True,
        "schemaErrors": [],
        "schemaWarnings": [],
        "quest": {
            "formId": hex32(quest_raw),
            "editorId": expected_spec["editorId"],
            "stageCount": len(expected_spec["stages"]),
            "objectiveCount": len(expected_spec["objectives"]),
            "aliasCount": len(expected_spec["aliases"]),
            "conditionCount": len(expected_spec["conditions"]),
            "dialogueConditionCount": len(expected_spec["dialogueConditions"]),
        },
    }
    try:
        with bk.Plugin.from_bytes(draft, bk.Game.SKYRIM_SE, name=target_name) as plugin:
            reopened = plugin.find_record(quest_raw)
            if reopened is None or bytes(reopened.signature) != b"QUST":
                raise _error(
                    "bethkit could not reopen the QUST record from the draft.",
                    "draft_verification_failed",
                    formId=hex32(quest_raw),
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
                            f"bethkit schema validation reported an error for the QUST record: {message}",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                            diagnostics=[message],
                        )
                    findings.append(
                        {
                            "severity": "info" if severity == "information" else "warning",
                            "kind": f"schema_{code}",
                            "code": code,
                            "message": message,
                            "signature": QUST_SIGNATURE,
                            "formId": hex32(quest_raw),
                        }
                    )
                if values.get("QUST/0:Editor ID/payload") != expected_spec["editorId"]:
                    raise _error(
                        "bethkit schema decode reported an unexpected QUST Editor ID.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                if values.get("QUST/3:General/payload/0:Flags") != int(
                    expected_spec.get("flags", 0)
                ):
                    raise _error(
                        "bethkit schema decode reported unexpected QUST flags.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                if values.get("QUST/3:General/payload/1:Priority") != int(
                    expected_spec.get("priority", 0)
                ):
                    raise _error(
                        "bethkit schema decode reported an unexpected QUST priority.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                if values.get("QUST/3:General/payload/2:Form Version") != int(
                    expected_spec.get("formVersion", 0)
                ):
                    raise _error(
                        "bethkit schema decode reported an unexpected QUST form version.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                if values.get("QUST/3:General/payload/4:Type") != int(
                    expected_spec.get("questType", 0)
                ):
                    raise _error(
                        "bethkit schema decode reported an unexpected QUST type.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                if values.get("QUST/12:Next Alias ID/payload") != int(
                    expected_spec["nextAliasId"]
                ):
                    raise _error(
                        "bethkit schema decode reported an unexpected QUST next alias ID.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                if expected_spec.get("namePayload") is not None and not localized:
                    if values.get("QUST/2:Name/payload") != expected_spec.get("name"):
                        raise _error(
                            "bethkit schema decode reported an unexpected QUST name.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                        )
                if expected_spec.get("eventPayload") is not None:
                    expected_event = (
                        expected_spec["eventPayload"]
                        .rstrip(b"\x00")
                        .decode("ascii", "replace")
                    )
                    if values.get("QUST/4:Event/payload") != expected_event:
                        raise _error(
                            "bethkit schema decode reported an unexpected QUST event.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                        )
                if expected_spec.get("filterPayload") is not None:
                    expected_filter = (
                        expected_spec["filterPayload"]
                        .rstrip(b"\x00")
                        .decode("cp1252", "replace")
                    )
                    if values.get("QUST/6:Object Window Filter/payload") != expected_filter:
                        raise _error(
                            "bethkit schema decode reported an unexpected QUST filter.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                        )
                # Decode the structured quest model with bethkit and verify
                # ordered stages, objectives, aliases, conditions, and links.
                from bethkit.records.skyrim_se.qust import QuestRecord

                model = QuestRecord.from_record(
                    reopened, context, localized=localized
                )
                if model.editor_id != expected_spec["editorId"]:
                    raise _error(
                        "bethkit quest decode reported an unexpected Editor ID.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                general = model.general
                if general is None:
                    raise _error(
                        "bethkit quest decode did not return general quest data.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                if _model_int(general.flags) != int(expected_spec.get("flags", 0)):
                    raise _error(
                        "bethkit quest decode reported unexpected general flags.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                if _model_int(general.priority) != int(expected_spec.get("priority", 0)):
                    raise _error(
                        "bethkit quest decode reported an unexpected priority.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                if _model_int(general.form_version) != int(expected_spec.get("formVersion", 0)):
                    raise _error(
                        "bethkit quest decode reported an unexpected form version.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                if _model_int(general.type) != int(expected_spec.get("questType", 0)):
                    raise _error(
                        "bethkit quest decode reported an unexpected quest type.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                if _model_ref(model.next_alias_id) != int(expected_spec["nextAliasId"]):
                    raise _error(
                        "bethkit quest decode reported an unexpected next alias ID.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                if expected_spec.get("namePayload") is not None:
                    if localized:
                        expected_name = struct.unpack_from(
                            "<I", expected_spec["namePayload"], 0
                        )[0]
                        if _model_int(model.name) != expected_name:
                            raise _error(
                                "bethkit quest decode reported an unexpected name.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                            )
                    elif model.name != expected_spec.get("name"):
                        raise _error(
                            "bethkit quest decode reported an unexpected name.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                        )
                if expected_spec.get("eventPayload") is not None:
                    expected_event = (
                        expected_spec["eventPayload"]
                        .rstrip(b"\x00")
                        .decode("ascii", "replace")
                    )
                    if model.event != expected_event:
                        raise _error(
                            "bethkit quest decode reported an unexpected event.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                        )
                if expected_spec.get("filterPayload") is not None:
                    expected_filter = (
                        expected_spec["filterPayload"]
                        .rstrip(b"\x00")
                        .decode("cp1252", "replace")
                    )
                    if model.object_window_filter != expected_filter:
                        raise _error(
                            "bethkit quest decode reported an unexpected filter.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                        )
                expected_globals = [
                    int(t["__rawFormId"]) if _is_raw_ref(t) else int(t)
                    for t in expected_spec.get("globalTokens") or []
                ]
                actual_globals = [_model_ref(item) for item in model.text_display_globals]
                if actual_globals != expected_globals:
                    raise _error(
                        "bethkit quest decode reported unexpected text display globals.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                _verify_condition_model(
                    model.conditions,
                    expected_spec.get("conditions") or [],
                    label="quest",
                    localized=localized,
                )
                dialogue_conditions_obj = model.quest_dialogue_conditions
                dialogue_conditions = (
                    getattr(dialogue_conditions_obj, "conditions", ())
                    if dialogue_conditions_obj is not None
                    else ()
                )
                _verify_condition_model(
                    dialogue_conditions,
                    expected_spec.get("dialogueConditions") or [],
                    label="dialogue",
                    localized=localized,
                )
                model_stages = list(model.stages)
                expected_stages = expected_spec.get("stages") or []
                if len(model_stages) != len(expected_stages):
                    raise _error(
                        "bethkit quest decode reported an unexpected stage count.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                for stage_index, (stage_model, stage_exp) in enumerate(
                    zip(model_stages, expected_stages)
                ):
                    stage_idx = stage_model.stage_index
                    if stage_idx is None:
                        raise _error(
                            f"bethkit quest decode omitted stage index for stage {stage_index}.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                        )
                    if _model_int(stage_idx.stage_index) != int(stage_exp["stage"]):
                        raise _error(
                            "bethkit quest decode reported an unexpected stage order or index.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                            stage=stage_exp["stage"],
                        )
                    if _model_int(stage_idx.flags) != int(stage_exp.get("flags", 0)):
                        raise _error(
                            "bethkit quest decode reported unexpected stage flags.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                            stage=stage_exp["stage"],
                        )
                    if _model_int(stage_idx.unknown) != int(stage_exp.get("unknown", 0)):
                        raise _error(
                            "bethkit quest decode reported an unexpected stage unknown byte.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                            stage=stage_exp["stage"],
                        )
                    logs_exp = stage_exp.get("logEntries") or []
                    logs_model = list(stage_model.log_entries or ())
                    if len(logs_model) != len(logs_exp):
                        raise _error(
                            "bethkit quest decode reported an unexpected log entry count.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                            stage=stage_exp["stage"],
                        )
                    for log_index, (log_model, log_exp) in enumerate(
                        zip(logs_model, logs_exp)
                    ):
                        if _model_int(log_model.stage_flags) != int(log_exp.get("flags", 0)):
                            raise _error(
                                "bethkit quest decode reported unexpected log entry flags.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                                stage=stage_exp["stage"],
                                logEntry=log_index,
                            )
                        if log_exp.get("textPayload") is None:
                            if log_model.log_entry is not None:
                                raise _error(
                                    "bethkit quest decode reported an unexpected log entry text.",
                                    "draft_verification_failed",
                                    formId=hex32(quest_raw),
                                )
                        elif localized:
                            expected_text = struct.unpack_from(
                                "<I", log_exp["textPayload"], 0
                            )[0]
                            if _model_int(log_model.log_entry) != expected_text:
                                raise _error(
                                    "bethkit quest decode reported unexpected log entry text.",
                                    "draft_verification_failed",
                                    formId=hex32(quest_raw),
                                )
                        elif log_model.log_entry != log_exp.get("textDisplay"):
                            raise _error(
                                "bethkit quest decode reported unexpected log entry text.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                            )
                        expected_next = log_exp.get("nextQuestToken")
                        expected_next_raw = None
                        if expected_next is not None:
                            expected_next_raw = (
                                int(expected_next["__rawFormId"])
                                if _is_raw_ref(expected_next)
                                else int(expected_next)
                            )
                        if _model_ref(log_model.next_quest) != expected_next_raw:
                            raise _error(
                                "bethkit quest decode reported an unexpected next quest link.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                                stage=stage_exp["stage"],
                                logEntry=log_index,
                            )
                        _verify_condition_model(
                            log_model.conditions,
                            log_exp.get("conditions") or [],
                            label=f"log entry {stage_exp['stage']}/{log_index}",
                            localized=localized,
                        )
                model_objectives = list(model.objectives)
                expected_objectives = expected_spec.get("objectives") or []
                if len(model_objectives) != len(expected_objectives):
                    raise _error(
                        "bethkit quest decode reported an unexpected objective count.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                for obj_index, (obj_model, obj_exp) in enumerate(
                    zip(model_objectives, expected_objectives)
                ):
                    if _model_int(obj_model.objective_index) != int(obj_exp["objective"]):
                        raise _error(
                            "bethkit quest decode reported an unexpected objective order or index.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                            objective=obj_exp["objective"],
                        )
                    if _model_int(obj_model.flags) != int(obj_exp.get("flags", 0)):
                        raise _error(
                            "bethkit quest decode reported unexpected objective flags.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                            objective=obj_exp["objective"],
                        )
                    if obj_exp.get("displayPayload") is not None:
                        if localized:
                            expected_display = struct.unpack_from(
                                "<I", obj_exp["displayPayload"], 0
                            )[0]
                            if _model_int(obj_model.display_text) != expected_display:
                                raise _error(
                                    "bethkit quest decode reported unexpected objective display text.",
                                    "draft_verification_failed",
                                    formId=hex32(quest_raw),
                                )
                        elif obj_model.display_text != obj_exp.get("displayText"):
                            raise _error(
                                "bethkit quest decode reported unexpected objective display text.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                            )
                    targets_model = list(obj_model.targets or ())
                    targets_exp = obj_exp.get("targets") or []
                    if len(targets_model) != len(targets_exp):
                        raise _error(
                            "bethkit quest decode reported an unexpected objective target count.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                        )
                    for target_index, (target_model, target_exp) in enumerate(
                        zip(targets_model, targets_exp)
                    ):
                        target_data = getattr(target_model, "target", None)
                        if target_data is None:
                            raise _error(
                                "bethkit quest decode omitted an objective target.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                            )
                        token = target_exp.get("aliasToken", 0)
                        expected_alias = (
                            int(token["__aliasId"])
                            if _is_raw_alias(token)
                            else int(token)
                        )
                        if _model_int(target_data.alias) != expected_alias:
                            raise _error(
                                "bethkit quest decode reported an unexpected objective target alias.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                            )
                        if _model_int(target_data.flags) != int(target_exp.get("flags", 0)):
                            raise _error(
                                "bethkit quest decode reported unexpected objective target flags.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                            )
                        _verify_condition_model(
                            target_model.conditions,
                            target_exp.get("conditions") or [],
                            label="objective target",
                            localized=localized,
                        )
                model_aliases = list(model.aliases)
                expected_aliases = expected_spec.get("aliases") or []
                if len(model_aliases) != len(expected_aliases):
                    raise _error(
                        "bethkit quest decode reported an unexpected alias count.",
                        "draft_verification_failed",
                        formId=hex32(quest_raw),
                    )
                for alias_index, (alias_model, alias_exp) in enumerate(
                    zip(model_aliases, expected_aliases)
                ):
                    if alias_exp.get("type") == "location":
                        actual_id = _model_ref(getattr(alias_model, "location_alias_id", None))
                    else:
                        actual_id = _model_ref(getattr(alias_model, "reference_alias_id", None))
                    if actual_id != int(alias_exp["aliasId"]):
                        raise _error(
                            "bethkit quest decode reported an unexpected alias order or id.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                            alias=alias_exp["aliasId"],
                        )
                    if alias_model.alias_name != alias_exp.get("name"):
                        raise _error(
                            "bethkit quest decode reported an unexpected alias name.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                            alias=alias_exp["aliasId"],
                        )
                    flags_obj = alias_model.alias_flags
                    if flags_obj is None:
                        raise _error(
                            "bethkit quest decode omitted alias flags.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                        )
                    if _model_int(flags_obj.flags) != int(alias_exp.get("flags", 0)):
                        raise _error(
                            "bethkit quest decode reported unexpected alias flags.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                            alias=alias_exp["aliasId"],
                        )
                    if _model_int(flags_obj.additional_flags) != int(
                        alias_exp.get("additionalFlags", 0)
                    ):
                        raise _error(
                            "bethkit quest decode reported unexpected alias additional flags.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                            alias=alias_exp["aliasId"],
                        )
                    _verify_condition_model(
                        alias_model.conditions,
                        alias_exp.get("conditions") or [],
                        label="alias",
                        localized=localized,
                    )
                    for attr, key in (
                        ("forced_reference", "forcedReference"),
                        ("unique_actor", "uniqueActor"),
                        ("specific_location", "specificLocation"),
                        ("display_name", "displayName"),
                        ("voice_types", "voiceType"),
                    ):
                        expected_value = alias_exp.get(key)
                        expected_raw = None
                        if expected_value is not None:
                            expected_raw = (
                                int(expected_value["__rawFormId"])
                                if _is_raw_ref(expected_value)
                                else int(expected_value)
                            )
                        actual_raw = _model_ref(getattr(alias_model, attr, None))
                        if actual_raw != expected_raw:
                            raise _error(
                                f"bethkit quest decode reported an unexpected alias {key}.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                                alias=alias_exp["aliasId"],
                            )
                    if alias_exp.get("locationAliasReference") is not None:
                        loc_model = getattr(alias_model, "location_alias_reference", None)
                        loc_exp = alias_exp["locationAliasReference"]
                        if loc_model is None:
                            raise _error(
                                "bethkit quest decode omitted alias location reference.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                            )
                        exp_alias = (
                            int(loc_exp["alias"]["__aliasId"])
                            if _is_raw_alias(loc_exp.get("alias"))
                            else int(loc_exp.get("alias"))
                        )
                        if _model_int(loc_model.alias) != exp_alias:
                            raise _error(
                                "bethkit quest decode reported an unexpected alias location reference.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                            )
                    if alias_exp.get("createReferenceToObject") is not None:
                        create_model = getattr(alias_model, "create_reference_to_object", None)
                        create_exp = alias_exp["createReferenceToObject"]
                        if create_model is None:
                            raise _error(
                                "bethkit quest decode omitted alias create reference data.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                            )
                        exp_obj = int(create_exp["object"])
                        if _model_ref(getattr(create_model, "object", None)) != exp_obj:
                            raise _error(
                                "bethkit quest decode reported an unexpected alias create object.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                            )
                    if alias_exp.get("externalAliasReference") is not None:
                        ext_model = getattr(alias_model, "external_alias_reference", None)
                        ext_exp = alias_exp["externalAliasReference"]
                        if ext_model is None:
                            raise _error(
                                "bethkit quest decode omitted alias external reference.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                            )
                        if _model_ref(getattr(ext_model, "quest", None)) != int(ext_exp["quest"]):
                            raise _error(
                                "bethkit quest decode reported an unexpected alias external quest.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                            )
                        exp_ext_alias = (
                            int(ext_exp["alias"]["__aliasId"])
                            if _is_raw_alias(ext_exp.get("alias"))
                            else int(ext_exp["alias"])
                        )
                        if _model_int(getattr(ext_model, "alias", 0)) != exp_ext_alias:
                            raise _error(
                                "bethkit quest decode reported an unexpected alias external alias.",
                                "draft_verification_failed",
                                formId=hex32(quest_raw),
                            )
                # VMAD: verify exact payload and decoded summary.
                vmad_payload = next(
                    (
                        payload
                        for signature, payload in reopened_subrecords
                        if signature == b"VMAD"
                    ),
                    None,
                )
                if expected_vmad_report is None:
                    if vmad_payload is not None:
                        raise _error(
                            "QUST record has an unexpected VMAD subrecord.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                        )
                else:
                    if vmad_payload is None:
                        raise _error(
                            "QUST VMAD subrecord is missing from the draft.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                        )
                    try:
                        reopened_vmad = parse_vmad(
                            vmad_payload, record_type=QUST_SIGNATURE
                        )
                    except VmadError as exc:
                        raise _error(
                            f"bethkit reopened QUST VMAD does not decode: {exc}",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                        ) from exc
                    reopened_report = _vmad_report(reopened_vmad)
                    if reopened_report != expected_vmad_report:
                        raise _error(
                            "bethkit reopened QUST VMAD does not match the encoded scripts, fragments, and aliases.",
                            "draft_verification_failed",
                            formId=hex32(quest_raw),
                        )
                    verification["vmad"] = reopened_report
            finally:
                context.close()
                package.close()
                catalog.close()
    except QuestAuthoringError:
        raise
    except Exception as exc:
        raise _error(
            f"bethkit could not reopen the staged quest draft: {exc}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    verification["schemaWarnings"] = [item["message"] for item in findings]
    return verification, findings


# ---------------------------------------------------------------------------
# Plan finalization helpers
# ---------------------------------------------------------------------------


def _validate_common_flags(apply: Any, force: Any, allow_official_master: Any) -> None:
    if not isinstance(apply, bool):
        raise _error("apply must be true or false.", "invalid_apply")
    if not isinstance(force, bool):
        raise _error("force must be true or false.", "invalid_force")
    if not isinstance(allow_official_master, bool):
        raise _error(
            "allow_official_master must be true or false.",
            "invalid_allow_official_master",
        )


def _resolve_target(
    target: str | Path,
    *,
    allow_official_master: bool,
    workspace: str | Path | None,
) -> Path:
    try:
        return _dlg._resolve_target(
            target,
            allow_official_master=allow_official_master,
            workspace=workspace,
        )
    except EditingError as exc:
        raise _wrap_editing(exc) from exc


def _load_base_state(
    target_path: Path,
    *,
    plan_id: str | None,
    home: str | Path | None,
    workspace: str | Path | None,
) -> dict[str, Any]:
    return _dlg._load_base_state(
        target_path, plan_id=plan_id, home=home, workspace=workspace
    )


def _parse_base_plugin(
    base_bytes: bytes, target_name: str, target_path: Path
) -> _records.ParsedPlugin:
    try:
        return _dlg._parse_base_plugin(base_bytes, target_name, target_path)
    except EditingError as exc:
        raise _wrap_editing(exc) from exc


def _collect_extra_masters(
    base_masters: list[str],
    target_name: str,
    user_masters: Any,
    origins: list[str],
) -> list[str]:
    try:
        return _dlg._collect_extra_masters(
            base_masters, target_name, user_masters, origins
        )
    except EditingError as exc:
        raise _wrap_editing(exc) from exc


def _apply_masters_to_plugin(
    working: _records.ParsedPlugin,
    *,
    base_masters: list[str],
    final_masters: list[str],
    target_name: str,
    base_bytes: bytes,
) -> None:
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


def _make_record(
    signature: str,
    form_id: int,
    subrecords: list[tuple[bytes, bytes]],
    *,
    form_version: int = DEFAULT_FORM_VERSION,
) -> _records.RawRecord:
    try:
        return _dlg._make_record(
            signature,
            form_id,
            subrecords,
            form_version=form_version,
        )
    except EditingError as exc:
        raise _wrap_editing(exc) from exc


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
        preview["quest"] = report.get("quest", report)
        for key in ("stages", "objectives", "aliases", "nextQuests"):
            if key in report:
                preview[key] = report[key]
        preview["verification"] = verification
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


def _validate_unique_stages_objectives_aliases(spec: dict[str, Any]) -> None:
    stage_numbers = [int(s["stage"]) for s in spec.get("stages") or []]
    seen: set[int] = set()
    for number in stage_numbers:
        if number in seen:
            raise _error(
                f"Duplicate stage index {number}.",
                "duplicate_stage",
                field="stages",
                stage=number,
            )
        seen.add(number)
    objective_numbers = [int(o["objective"]) for o in spec.get("objectives") or []]
    seen = set()
    for number in objective_numbers:
        if number in seen:
            raise _error(
                f"Duplicate objective index {number}.",
                "duplicate_objective",
                field="objectives",
                objective=number,
            )
        seen.add(number)


def _finalize_next_alias_id(spec: dict[str, Any], *, requested: Any, for_edit: bool) -> int:
    aliases = spec.get("aliases") or []
    max_alias = max((int(a["aliasId"]) for a in aliases), default=-1)
    minimum = max_alias + 1 if aliases else 0
    if requested is not None and requested is not _UNSET:
        try:
            value = _dlg._int_value(
                requested, "next_alias_id", 0, 0xFFFFFFFF, "invalid_next_alias_id"
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        if value < minimum:
            raise _error(
                f"next_alias_id {value} is lower than the next free alias id {minimum}.",
                "invalid_next_alias_id",
                field="next_alias_id",
                value=value,
                minimum=minimum,
            )
        return value
    if for_edit:
        existing = int(spec.get("nextAliasId", 0))
        if aliases and existing < minimum:
            return minimum
        return existing
    return minimum


def create_quest(
    target: str | Path,
    *,
    editor_id: Any = None,
    name: Any = None,
    flags: Any = None,
    quest_flags: Any = None,
    priority: Any = None,
    quest_type: Any = None,
    form_version: Any = None,
    event: Any = None,
    filter: Any = None,
    text_display_globals: Any = None,
    conditions: Any = None,
    dialogue_conditions: Any = None,
    stages: Any = None,
    objectives: Any = None,
    aliases: Any = None,
    scripts: Any = None,
    fragments: Any = None,
    fragment_file: Any = None,
    vmad_operations: Any = None,
    next_alias_id: Any = None,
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
    """Plan or create a QUST record with ordered quest data in one plan.

    The default returns a pending plan preview and writes nothing. Pass
    ``apply=True`` to apply the plan once after bethkit verification. Stages,
    log entries, objectives, targets, and aliases are created in list order.
    Symbolic references resolve records created in the same plan. Invalid
    references, missing required data, and malformed conditions, stages,
    objectives, aliases, scripts, or fragments fail before any plan or target
    file changes.
    """
    _validate_common_flags(apply, force, allow_official_master)
    if flags is not None and quest_flags is not None:
        raise _error(
            "Pass either flags or quest_flags, not both.",
            "conflicting_fields",
            field="flags",
        )
    if symbol is not None:
        try:
            clean_symbol = _new_records._normalize_symbol(symbol)
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
    else:
        clean_symbol = None
    if stages is None:
        stages = []
    if objectives is None:
        objectives = []
    if aliases is None:
        aliases = []
    if not isinstance(stages, list):
        raise _error("stages must be a list of stage objects.", "invalid_stage", field="stages")
    if not isinstance(objectives, list):
        raise _error(
            "objectives must be a list of objective objects.",
            "invalid_objective",
            field="objectives",
        )
    if not isinstance(aliases, list):
        raise _error(
            "aliases must be a list of alias objects.",
            "invalid_alias",
            field="aliases",
        )
    if text_display_globals is None:
        text_display_globals = []
    if not isinstance(text_display_globals, list):
        raise _error(
            "text_display_globals must be a list of GLOB references.",
            "invalid_reference",
            field="text_display_globals",
        )
    if vmad_operations is None:
        vmad_operations = []
    if not isinstance(vmad_operations, list):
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
        target_path = _resolve_target(
            target,
            allow_official_master=allow_official_master,
            workspace=workspace,
        )
        target_name = target_path.name
        state = _load_base_state(
            target_path, plan_id=plan_id, home=home, workspace=workspace
        )
        base_bytes = state["baseBytes"]
        base_plugin = _parse_base_plugin(base_bytes, target_name, target_path)
        base_masters = list(base_plugin.masters)
        localized = bool(
            _new_records._plugin_flags(base_plugin) & _dlg.LOCALIZED_FLAG
        )
        lookup = resolve_form_id or lookup_record
        try:
            clean_editor = _dlg._normalize_editor_id(editor_id)
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        name_payload, name_display = _normalize_name(
            name, localized=localized, allow_none=True
        )
        flags_value = _parse_bit_flags(
            flags if flags is not None else quest_flags,
            QUEST_FLAG_BITS,
            0xFFFF,
            "quest_flags",
            code="invalid_quest_flags",
            default=0,
        )
        try:
            priority_value = _dlg._int_value(
                priority if priority is not None else 0,
                "priority",
                0,
                255,
                "invalid_priority",
            )
            form_version_value = _dlg._int_value(
                form_version if form_version is not None else 0,
                "form_version",
                0,
                255,
                "invalid_form_version",
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        event_payload = _normalize_event(event)
        filter_payload = _normalize_filter(filter)
        global_tokens = []
        for index, token in enumerate(text_display_globals):
            try:
                global_tokens.append(
                    _dlg._extract_reference_token(
                        token,
                        field=f"text_display_globals[{index}]",
                        label="Global",
                    )
                )
            except EditingError as exc:
                raise _wrap_editing(exc) from exc
        dialogue_condition_list = _normalize_condition_list(
            dialogue_conditions, field="dialogue_conditions"
        )
        condition_list = _normalize_condition_list(conditions, field="conditions")
        spec: dict[str, Any] = {
            "editorId": clean_editor,
            "namePayload": name_payload,
            "name": name_display,
            "flags": flags_value,
            "priority": priority_value,
            "formVersion": form_version_value,
            "questType": _parse_quest_type(quest_type),
            "eventPayload": event_payload,
            "filterPayload": filter_payload,
            "globalTokens": global_tokens,
            "dialogueConditions": dialogue_condition_list,
            "conditions": condition_list,
            "stages": [],
            "objectives": [],
            "aliases": [],
            "nextAliasId": 0,
            "baseVmad": None,
            "extraSubrecords": [],
            "scripts": _normalize_scripts(scripts, field="scripts"),
            "fragments": _normalize_fragments(fragments),
            "fragmentFile": fragment_file,
            "vmadOperations": copy.deepcopy(vmad_operations),
        }
        alias_so_far: list[dict[str, Any]] = []
        for index, stage in enumerate(stages):
            normalized = _normalize_stage(
                stage,
                index=index,
                localized=localized,
                existing=None,
                field_prefix="stages",
            )
            if any(
                existing["stage"] == normalized["stage"] for existing in spec["stages"]
            ):
                raise _error(
                    f"Duplicate stage index {normalized['stage']}.",
                    "duplicate_stage",
                    field=f"stages[{index}].stage",
                )
            spec["stages"].append(normalized)
        for index, objective in enumerate(objectives):
            normalized = _normalize_objective(
                objective,
                index=index,
                localized=localized,
                existing=None,
                field_prefix="objectives",
            )
            if any(
                existing["objective"] == normalized["objective"]
                for existing in spec["objectives"]
            ):
                raise _error(
                    f"Duplicate objective index {normalized['objective']}.",
                    "duplicate_objective",
                    field=f"objectives[{index}].objective",
                )
            spec["objectives"].append(normalized)
        for index, alias in enumerate(aliases):
            normalized = _normalize_alias(
                alias,
                index=index,
                localized=localized,
                existing=None,
                aliases_so_far=alias_so_far,
                for_edit=False,
            )
            alias_so_far.append(normalized)
            spec["aliases"].append(normalized)
        alias_maps = _build_alias_maps(spec["aliases"])
        _validate_unique_stages_objectives_aliases(spec)
        _validate_fragment_stages(spec["fragments"], spec["stages"])
        spec["nextAliasId"] = _finalize_next_alias_id(
            spec, requested=next_alias_id, for_edit=False
        )
        new_symbols: list[tuple[str, str]] = []
        if clean_symbol:
            new_symbols.append((clean_symbol, "symbol"))
        _dlg._check_duplicate_symbols(state["symbolicRefs"], new_symbols)
        try:
            object_ids = _dlg._assign_object_ids(
                base_plugin,
                target_name,
                [form_id],
                field_prefixes=["quest"],
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        object_id = int(object_ids[0])
        pending_entries = _dlg._pending_symbol_entries(
            target_name=target_name,
            records=[
                {
                    "symbol": clean_symbol,
                    "signature": QUST_SIGNATURE,
                    "editorId": clean_editor,
                }
            ],
        )
        # Pass 1: validate references and VMAD operations before writing.
        resolver = _dlg._DialogueResolver(
            base_plugin=base_plugin,
            target_name=target_name,
            symbolic_refs=state["symbolicRefs"],
            lookup=lookup,
            pending_symbols=pending_entries,
        )
        provisional_raw = ((len(base_masters) & 0xFF) << 24) | object_id
        _resolve_quest_spec_checked(
            spec,
            resolver=resolver,
            alias_maps=alias_maps,
            masters=None,
            target_name=None,
            self_identity=(target_name, object_id),
            final=False,
        )
        _build_vmad(
            spec,
            resolver=resolver,
            existing_vmad=None,
            existing_parsed=None,
            masters=None,
            target_name=None,
            quest_raw=provisional_raw,
            final=False,
            alias_maps=alias_maps,
        )
        origins = resolver.external_origins()
        extra_masters = _collect_extra_masters(
            base_masters, target_name, masters, origins
        )
        final_masters = list(base_masters) + extra_masters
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
        resolved_spec = _resolve_quest_spec_checked(
            spec,
            resolver=resolver,
            alias_maps=alias_maps,
            masters=final_masters,
            target_name=target_name,
            self_identity=(target_name, object_id),
            final=True,
        )
        self_slot = len(final_masters)
        quest_raw = ((self_slot & 0xFF) << 24) | object_id
        vmad_result = _build_vmad(
            resolved_spec,
            resolver=resolver,
            existing_vmad=None,
            existing_parsed=None,
            masters=final_masters,
            target_name=target_name,
            quest_raw=quest_raw,
            final=True,
            alias_maps=alias_maps,
        )
        vmad_bytes = vmad_result["vmadBytes"] if vmad_result is not None else None
        vmad_report = (
            _vmad_report(vmad_result["parsedAfter"]) if vmad_result is not None else None
        )
        expected_subrecords = _build_qust_subrecords(
            resolved_spec,
            masters=final_masters,
            target_name=target_name,
            vmad_bytes=vmad_bytes,
        )
        working = _records.parse_plugin_bytes(base_bytes, name=target_name)
        _apply_masters_to_plugin(
            working,
            base_masters=base_masters,
            final_masters=final_masters,
            target_name=target_name,
            base_bytes=base_bytes,
        )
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
            label=QUST_GROUP_LABEL,
            group_type=0,
            rest=GROUP_REST,
        )
        quest_record = _make_record(
            QUST_SIGNATURE, quest_raw, expected_subrecords
        )
        top_group.children.append(quest_record)
        _records._set_num_records(working)
        draft_bytes = working.to_bytes()
        verification, schema_findings = _verify_quest_draft(
            draft_bytes,
            target_name=target_name,
            quest_raw=quest_raw,
            expected_spec=resolved_spec,
            expected_subrecords=expected_subrecords,
            expected_vmad_report=vmad_report,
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
                    "signature": QUST_SIGNATURE,
                    "editorId": clean_editor,
                }
            ],
        )
        symbolic_refs.extend(new_symbol_entries)
        _dlg._append_symbol_usages(
            symbolic_refs,
            list(resolver.results),
            final_masters=final_masters,
            target_name=target_name,
            kind="quest_create",
        )
        allocations = copy.deepcopy(state["allocations"])
        allocations.append(
            {
                "formId": hex32(quest_raw),
                "rawFormId": quest_raw,
                "objectId": hex24(object_id),
                "origin": target_name,
                "plugin": target_name,
                "signature": QUST_SIGNATURE,
                "editorId": clean_editor,
                "symbol": clean_symbol,
                "source": "raw",
                "template": None,
            }
        )
        stage_reports = [
            _stage_report(stage, index=index)
            for index, stage in enumerate(resolved_spec.get("stages") or [])
        ]
        objective_reports = [
            _objective_report(objective, index=index)
            for index, objective in enumerate(resolved_spec.get("objectives") or [])
        ]
        alias_reports = [
            _alias_report(
                alias,
                index=index,
                vmad=vmad_report,
                target_name=target_name,
                masters=final_masters,
            )
            for index, alias in enumerate(resolved_spec.get("aliases") or [])
        ]
        next_quests = []
        for stage in stage_reports:
            for log in stage["logEntries"]:
                if log["nextQuest"] is not None:
                    next_quests.append(
                        {
                            "stage": stage["stage"],
                            "logEntryIndex": log["index"],
                            "nextQuest": log["nextQuest"],
                        }
                    )
        quest_report: dict[str, Any] = {
            "signature": QUST_SIGNATURE,
            "formId": hex32(quest_raw),
            "rawFormId": quest_raw,
            "objectId": hex24(object_id),
            "editorId": clean_editor,
            "symbol": clean_symbol,
            "name": resolved_spec.get("name"),
            "flags": int(resolved_spec.get("flags", 0)),
            "priority": int(resolved_spec.get("priority", 0)),
            "formVersion": int(resolved_spec.get("formVersion", 0)),
            "questType": int(resolved_spec.get("questType", 0)),
            "event": (
                resolved_spec["eventPayload"].rstrip(b"\x00").decode("ascii", "replace")
                if resolved_spec.get("eventPayload") is not None
                else None
            ),
            "filter": (
                resolved_spec["filterPayload"]
                .rstrip(b"\x00")
                .decode("cp1252", "replace")
                if resolved_spec.get("filterPayload") is not None
                else None
            ),
            "nextAliasId": int(resolved_spec["nextAliasId"]),
            "conditionCount": len(resolved_spec.get("conditions") or []),
            "dialogueConditionCount": len(
                resolved_spec.get("dialogueConditions") or []
            ),
            "conditions": [
                _condition_report(c)
                for c in resolved_spec.get("conditions") or []
            ],
            "dialogueConditions": [
                _condition_report(c)
                for c in resolved_spec.get("dialogueConditions") or []
            ],
            "stageCount": len(stage_reports),
            "objectiveCount": len(objective_reports),
            "aliasCount": len(alias_reports),
            "stages": [stage["stage"] for stage in stage_reports],
            "objectives": [item["objective"] for item in objective_reports],
            "aliases": [item["alias"] for item in alias_reports],
            "vmad": vmad_report,
        }
        report: dict[str, Any] = {
            "action": "quest_create",
            "mode": "create",
            "targetPath": str(target_path),
            "plugin": target_name,
            "quest": quest_report,
            "record": quest_report,
            "signature": QUST_SIGNATURE,
            "formId": hex32(quest_raw),
            "rawFormId": quest_raw,
            "objectId": hex24(object_id),
            "editorId": clean_editor,
            "symbol": clean_symbol,
            "stages": stage_reports,
            "stageCount": len(stage_reports),
            "objectives": objective_reports,
            "objectiveCount": len(objective_reports),
            "aliases": alias_reports,
            "aliasCount": len(alias_reports),
            "nextQuests": next_quests,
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
                "op": "quest_create",
                "quest": {
                    "signature": QUST_SIGNATURE,
                    "formId": hex32(quest_raw),
                    "rawFormId": quest_raw,
                    "editorId": clean_editor,
                    "symbol": clean_symbol,
                },
                "addedMasters": report["addedMasters"],
            }
        )
        metadata = copy.deepcopy(state["metadata"])
        metadata["questCreate"] = report
        addition = (
            f" Create QUST {hex32(quest_raw)} ({clean_editor})"
            + (f" as {clean_symbol}" if clean_symbol else "")
            + f" with {len(stage_reports)} stage(s), {len(objective_reports)} objective(s), and {len(alias_reports)} alias(es)"
            + (
                f"; added masters {', '.join(report['addedMasters'])}"
                if report["addedMasters"]
                else ""
            )
            + " verified with bethkit."
        )
        report_fields = {
            "action": "quest_create",
            "mode": "create",
            "targetPath": str(target_path),
            "plugin": target_name,
            "quest": quest_report,
            "record": quest_report,
            "signature": QUST_SIGNATURE,
            "formId": hex32(quest_raw),
            "rawFormId": quest_raw,
            "objectId": hex24(object_id),
            "editorId": clean_editor,
            "symbol": clean_symbol,
            "stages": stage_reports,
            "stageCount": len(stage_reports),
            "objectives": objective_reports,
            "objectiveCount": len(objective_reports),
            "aliases": alias_reports,
            "aliasCount": len(alias_reports),
            "nextQuests": next_quests,
        }
        return _finalize_plan_result(
            report=report,
            metadata_key="questCreate",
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


quest_create = create_quest


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------


def _normalize_stage_removal_list(value: Any, *, field: str) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _error(f"{field} must be a list of stage indexes.", "invalid_stage", field=field)
    out: list[int] = []
    for index, raw in enumerate(value):
        try:
            number = _dlg._int_value(raw, f"{field}[{index}]", 0, 0xFFFF, "invalid_stage")
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        out.append(number)
    return out


def _normalize_objective_removal_list(value: Any, *, field: str) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _error(
            f"{field} must be a list of objective indexes.",
            "invalid_objective",
            field=field,
        )
    out: list[int] = []
    for index, raw in enumerate(value):
        try:
            number = _dlg._int_value(
                raw, f"{field}[{index}]", 0, 0xFFFF, "invalid_objective"
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        out.append(number)
    return out


def _normalize_order_list(
    value: Any, *, allowed: list[int], field: str, code: str, noun: str
) -> list[int]:
    if not isinstance(value, list):
        raise _error(f"{field} must be a list of {noun} indexes.", code, field=field)
    out: list[int] = []
    for index, raw in enumerate(value):
        if isinstance(raw, str) and raw.strip().isdigit():
            raw = int(raw.strip())
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise _error(
                f"{field}[{index}] must be an integer {noun} index.",
                code,
                field=f"{field}[{index}]",
            )
        out.append(raw)
    if len(out) != len(set(out)):
        raise _error(
            f"{field} lists a {noun} more than once.",
            code,
            field=field,
        )
    if set(out) != set(allowed) or len(out) != len(allowed):
        raise _error(
            f"{field} must list every final {noun} exactly once.",
            "invalid_order",
            field=field,
            expected=allowed,
            actual=out,
        )
    return out


def edit_quest(
    target: str | Path,
    quest: Any,
    *,
    name: Any = _UNSET,
    flags: Any = _UNSET,
    quest_flags: Any = _UNSET,
    priority: Any = _UNSET,
    quest_type: Any = _UNSET,
    form_version: Any = _UNSET,
    event: Any = _UNSET,
    filter: Any = _UNSET,
    text_display_globals: Any = _UNSET,
    conditions: Any = _UNSET,
    dialogue_conditions: Any = _UNSET,
    stages: Any = None,
    objectives: Any = None,
    aliases: Any = None,
    order_stages: Any = None,
    remove_stages: Any = None,
    order_objectives: Any = None,
    remove_objectives: Any = None,
    remove_aliases: Any = None,
    order_aliases: Any = None,
    next_alias_id: Any = _UNSET,
    scripts: Any = None,
    fragments: Any = None,
    fragment_file: Any = _UNSET,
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
    """Plan or apply edits to an existing QUST record.

    ``quest`` selects the existing QUST record by FormID, EditorID, plugin:FormID,
    or ``$symbol``. Top-level fields update only when provided. ``stages``,
    ``objectives``, and ``aliases`` update existing entries or add new entries
    in list order; ``remove_*`` and ``order_*`` remove and reorder them.
    Log entries, targets, conditions, aliases, scripts, fragments, VMAD
    operations, and next-quest links support symbolic references to records in
    the same plan. Invalid data fails before any plan or target file changes.
    """
    _validate_common_flags(apply, force, allow_official_master)
    if flags is not _UNSET and quest_flags is not _UNSET:
        raise _error(
            "Pass either flags or quest_flags, not both.",
            "conflicting_fields",
            field="flags",
        )
    if symbol is not None:
        try:
            clean_symbol = _new_records._normalize_symbol(symbol)
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
    else:
        clean_symbol = None
    if stages is not None and not isinstance(stages, list):
        raise _error("stages must be a list of stage objects.", "invalid_stage", field="stages")
    if objectives is not None and not isinstance(objectives, list):
        raise _error(
            "objectives must be a list of objective objects.",
            "invalid_objective",
            field="objectives",
        )
    if aliases is not None and not isinstance(aliases, list):
        raise _error(
            "aliases must be a list of alias objects.",
            "invalid_alias",
            field="aliases",
        )
    if vmad_operations is None:
        vmad_operations = []
    if not isinstance(vmad_operations, list):
        raise _error(
            "vmad_operations must be a list of VMAD operation objects.",
            "invalid_operation",
            field="vmad_operations",
        )

    with EDIT_LOCK:
        target_path = _resolve_target(
            target,
            allow_official_master=allow_official_master,
            workspace=workspace,
        )
        target_name = target_path.name
        state = _load_base_state(
            target_path, plan_id=plan_id, home=home, workspace=workspace
        )
        base_bytes = state["baseBytes"]
        base_plugin = _parse_base_plugin(base_bytes, target_name, target_path)
        base_masters = list(base_plugin.masters)
        localized = bool(
            _new_records._plugin_flags(base_plugin) & _dlg.LOCALIZED_FLAG
        )
        lookup = resolve_form_id or lookup_record
        base_resolver = _dlg._DialogueResolver(
            base_plugin=base_plugin,
            target_name=target_name,
            symbolic_refs=state["symbolicRefs"],
            lookup=lookup,
        )
        try:
            quest_resolution = base_resolver.resolve(
                quest, field="quest", expected=frozenset({"QUST"})
            )
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        quest_origin = str(quest_resolution.get("origin") or "")
        quest_object_id = int(quest_resolution.get("objectId") or 0)
        quest_record_initial = _dlg._find_record_by_identity(
            base_plugin,
            origin=quest_origin,
            object_id=quest_object_id,
            signature=b"QUST",
            masters=base_masters,
            target_name=target_name,
        )
        if quest_record_initial is None:
            raise _error(
                f"Quest reference {quest!r} was not found in {target_name}.",
                "reference_not_found",
                field="quest",
                value=quest,
            )
        try:
            spec = _parse_qust_record(quest_record_initial, localized=localized)
        except QuestAuthoringError:
            raise
        except EditingError as exc:
            raise _wrap_editing(exc) from exc
        editor_text = spec["editorId"]
        base_vmad = spec.get("baseVmad")
        existing_vmad_parsed = _vmad_existing_parsed(base_vmad)
        # Apply top-level field updates.
        if name is not _UNSET:
            payload, display = _normalize_name(name, localized=localized)
            spec["namePayload"] = payload
            spec["name"] = display
        if flags is not _UNSET or quest_flags is not _UNSET:
            raw_flags = flags if flags is not _UNSET else quest_flags
            spec["flags"] = _parse_bit_flags(
                raw_flags,
                QUEST_FLAG_BITS,
                0xFFFF,
                "quest_flags",
                code="invalid_quest_flags",
            )
        if priority is not _UNSET:
            try:
                spec["priority"] = _dlg._int_value(
                    priority, "priority", 0, 255, "invalid_priority"
                )
            except EditingError as exc:
                raise _wrap_editing(exc) from exc
        if form_version is not _UNSET:
            try:
                spec["formVersion"] = _dlg._int_value(
                    form_version, "form_version", 0, 255, "invalid_form_version"
                )
            except EditingError as exc:
                raise _wrap_editing(exc) from exc
        if quest_type is not _UNSET:
            spec["questType"] = _parse_quest_type(quest_type)
        if event is not _UNSET:
            spec["eventPayload"] = _normalize_event(event)
        if filter is not _UNSET:
            spec["filterPayload"] = _normalize_filter(filter)
        if text_display_globals is not _UNSET:
            if not isinstance(text_display_globals, list):
                raise _error(
                    "text_display_globals must be a list of GLOB references.",
                    "invalid_reference",
                    field="text_display_globals",
                )
            tokens = []
            for index, token in enumerate(text_display_globals):
                try:
                    tokens.append(
                        _dlg._extract_reference_token(
                            token,
                            field=f"text_display_globals[{index}]",
                            label="Global",
                        )
                    )
                except EditingError as exc:
                    raise _wrap_editing(exc) from exc
            spec["globalTokens"] = tokens
        if conditions is not _UNSET:
            spec["conditions"] = _normalize_condition_list(
                conditions, field="conditions"
            )
        if dialogue_conditions is not _UNSET:
            spec["dialogueConditions"] = _normalize_condition_list(
                dialogue_conditions, field="dialogue_conditions"
            )
        # Stages.
        if remove_stages is not None:
            remove_numbers = _normalize_stage_removal_list(
                remove_stages, field="remove_stages"
            )
            known = {int(stage["stage"]) for stage in spec["stages"]}
            for number in remove_numbers:
                if number not in known:
                    raise _error(
                        f"remove_stages references unknown stage {number}.",
                        "stage_not_found",
                        field="remove_stages",
                        stage=number,
                    )
                known.remove(number)
            spec["stages"] = [
                stage
                for stage in spec["stages"]
                if int(stage["stage"]) not in set(remove_numbers)
            ]
        if stages is not None:
            touched: set[int] = set()
            by_stage = {int(stage["stage"]): stage for stage in spec["stages"]}
            for index, stage_spec in enumerate(stages):
                existing = None
                if isinstance(stage_spec, dict):
                    probe_values = _object_values(
                        stage_spec,
                        STAGE_KEY_ALIASES,
                        field=f"stages[{index}]",
                        code="invalid_stage",
                    )
                    raw_stage = probe_values.get("stage")
                    if raw_stage is not None:
                        if isinstance(raw_stage, str) and raw_stage.strip().isdigit():
                            raw_stage = int(raw_stage.strip())
                        if isinstance(raw_stage, int) and not isinstance(raw_stage, bool):
                            existing = by_stage.get(raw_stage)
                normalized = _normalize_stage(
                    stage_spec,
                    index=index,
                    localized=localized,
                    existing=existing,
                    field_prefix="stages",
                )
                number = int(normalized["stage"])
                if number in touched:
                    raise _error(
                        f"stages lists stage {number} more than once.",
                        "duplicate_stage",
                        field=f"stages[{index}].stage",
                    )
                touched.add(number)
                if existing is not None:
                    spec["stages"][spec["stages"].index(existing)] = normalized
                else:
                    spec["stages"].append(normalized)
                by_stage[number] = normalized
        if order_stages is not None:
            allowed = [int(stage["stage"]) for stage in spec["stages"]]
            order = _normalize_order_list(
                order_stages,
                allowed=allowed,
                field="order_stages",
                code="invalid_order",
                noun="stage",
            )
            by_number = {int(stage["stage"]): stage for stage in spec["stages"]}
            spec["stages"] = [by_number[number] for number in order]
        _validate_unique_stages_objectives_aliases(spec)
        # Objectives.
        if remove_objectives is not None:
            remove_numbers = _normalize_objective_removal_list(
                remove_objectives, field="remove_objectives"
            )
            known = {int(obj["objective"]) for obj in spec["objectives"]}
            for number in remove_numbers:
                if number not in known:
                    raise _error(
                        f"remove_objectives references unknown objective {number}.",
                        "objective_not_found",
                        field="remove_objectives",
                        objective=number,
                    )
                known.remove(number)
            spec["objectives"] = [
                obj
                for obj in spec["objectives"]
                if int(obj["objective"]) not in set(remove_numbers)
            ]
        if objectives is not None:
            touched: set[int] = set()
            by_objective = {
                int(obj["objective"]): obj for obj in spec["objectives"]
            }
            for index, obj_spec in enumerate(objectives):
                existing = None
                if isinstance(obj_spec, dict):
                    probe_values = _object_values(
                        obj_spec,
                        OBJECTIVE_KEY_ALIASES,
                        field=f"objectives[{index}]",
                        code="invalid_objective",
                    )
                    raw_obj = probe_values.get("objective")
                    if raw_obj is not None:
                        if isinstance(raw_obj, str) and raw_obj.strip().isdigit():
                            raw_obj = int(raw_obj.strip())
                        if isinstance(raw_obj, int) and not isinstance(raw_obj, bool):
                            existing = by_objective.get(raw_obj)
                normalized = _normalize_objective(
                    obj_spec,
                    index=index,
                    localized=localized,
                    existing=existing,
                    field_prefix="objectives",
                )
                number = int(normalized["objective"])
                if number in touched:
                    raise _error(
                        f"objectives lists objective {number} more than once.",
                        "duplicate_objective",
                        field=f"objectives[{index}].objective",
                    )
                touched.add(number)
                if existing is not None:
                    spec["objectives"][spec["objectives"].index(existing)] = normalized
                else:
                    spec["objectives"].append(normalized)
                by_objective[number] = normalized
        if order_objectives is not None:
            allowed = [int(obj["objective"]) for obj in spec["objectives"]]
            order = _normalize_order_list(
                order_objectives,
                allowed=allowed,
                field="order_objectives",
                code="invalid_order",
                noun="objective",
            )
            by_number = {int(obj["objective"]): obj for obj in spec["objectives"]}
            spec["objectives"] = [by_number[number] for number in order]
        # Aliases.
        if remove_aliases is not None:
            if not isinstance(remove_aliases, list):
                raise _error(
                    "remove_aliases must be a list of alias ids or names.",
                    "invalid_alias",
                    field="remove_aliases",
                )
            remove_ids: list[int] = []
            for index, token in enumerate(remove_aliases):
                alias = _resolve_alias_spec_token_for_edit(
                    token,
                    spec["aliases"],
                    field=f"remove_aliases[{index}]",
                )
                assert alias is not None
                alias_id = int(alias["aliasId"])
                if alias_id not in remove_ids:
                    remove_ids.append(alias_id)
            spec["aliases"] = [
                alias
                for alias in spec["aliases"]
                if int(alias["aliasId"]) not in set(remove_ids)
            ]
        if aliases is not None:
            touched: set[int] = set()
            known_ids = {int(alias["aliasId"]) for alias in spec["aliases"]}
            for index, alias_spec in enumerate(aliases):
                existing = None
                if isinstance(alias_spec, dict):
                    probe_values = _object_values(
                        alias_spec,
                        ALIAS_KEY_ALIASES,
                        field=f"aliases[{index}]",
                        code="invalid_alias",
                    )
                    probe_token = probe_values.get("alias")
                    if probe_token is None and "name" in probe_values:
                        existing = _resolve_alias_spec_token_for_edit(
                            probe_values.get("name"),
                            spec["aliases"],
                            field=f"aliases[{index}].name",
                            allow_missing=True,
                        )
                    elif probe_token is not None:
                        existing = _resolve_alias_spec_token_for_edit(
                            probe_token,
                            spec["aliases"],
                            field=f"aliases[{index}].alias",
                            allow_missing=True,
                        )
                normalized = _normalize_alias(
                    alias_spec,
                    index=index,
                    localized=localized,
                    existing=existing,
                    aliases_so_far=spec["aliases"],
                    for_edit=True,
                )
                alias_id = int(normalized["aliasId"])
                if alias_id in touched:
                    raise _error(
                        f"aliases lists alias {alias_id} more than once.",
                        "duplicate_alias",
                        field=f"aliases[{index}].alias",
                    )
                touched.add(alias_id)
                if existing is not None:
                    spec["aliases"][spec["aliases"].index(existing)] = normalized
                else:
                    spec["aliases"].append(normalized)
        if order_aliases is not None:
            if not isinstance(order_aliases, list):
                raise _error(
                    "order_aliases must be a list of alias ids or names.",
                    "invalid_order",
                    field="order_aliases",
                )
            ordered: list[dict[str, Any]] = []
            seen_ids: set[int] = set()
            for index, token in enumerate(order_aliases):
                alias = _resolve_alias_spec_token_for_edit(
                    token,
                    spec["aliases"],
                    field=f"order_aliases[{index}]",
                )
                assert alias is not None
                alias_id = int(alias["aliasId"])
                if alias_id in seen_ids:
                    raise _error(
                        f"order_aliases lists alias {alias_id} more than once.",
                        "invalid_order",
                        field="order_aliases",
                    )
                seen_ids.add(alias_id)
                ordered.append(alias)
            if len(ordered) != len(spec["aliases"]):
                raise _error(
                    "order_aliases must list every final alias exactly once.",
                    "invalid_order",
                    field="order_aliases",
                )
            spec["aliases"] = ordered
        alias_maps = _build_alias_maps(spec["aliases"])
        spec["fragments"] = _normalize_fragments(fragments)
        _validate_fragment_stages(spec["fragments"], spec["stages"])
        if isinstance(existing_vmad_parsed, dict):
            existing_frag = existing_vmad_parsed.get("fragments")
            if isinstance(existing_frag, dict):
                effective_fragments: dict[int, dict[str, Any]] = {}
                for entry in existing_frag.get("fragments") or []:
                    if not isinstance(entry, dict):
                        continue
                    stage_number = int(entry.get("stage", entry.get("index", -1)))
                    if stage_number >= 0:
                        effective_fragments[stage_number] = {
                            "stage": stage_number,
                            "logEntry": int(entry.get("logEntry", 0)),
                            "scriptName": str(entry.get("scriptName", "")),
                            "fragmentName": str(entry.get("fragmentName", "")),
                        }
                for frag in spec["fragments"]:
                    effective_fragments[int(frag["stage"])] = frag
                if effective_fragments:
                    _validate_fragment_stages(
                        list(effective_fragments.values()), spec["stages"]
                    )
        spec["scripts"] = _normalize_scripts(scripts, field="scripts")
        if fragment_file is not _UNSET:
            if fragment_file is not None and not isinstance(fragment_file, str):
                raise _error(
                    "fragment_file must be a string.",
                    "invalid_fragment",
                    field="fragment_file",
                )
            spec["fragmentFile"] = fragment_file
        else:
            spec["fragmentFile"] = None
            # Preserve creation of a fragment tail only when the user asked for
            # one via scripts/aliases/fragments; set_fragment_file not emitted.
        spec["vmadOperations"] = copy.deepcopy(vmad_operations)
        spec["nextAliasId"] = _finalize_next_alias_id(
            spec, requested=next_alias_id, for_edit=True
        )
        new_symbols: list[tuple[str, str]] = []
        if clean_symbol:
            new_symbols.append((clean_symbol, "symbol"))
        _dlg._check_duplicate_symbols(state["symbolicRefs"], new_symbols)
        if clean_symbol:
            pending_entries = [
                {
                    "symbol": clean_symbol,
                    "formId": None,
                    "rawFormId": None,
                    "objectId": quest_object_id,
                    "signature": QUST_SIGNATURE,
                    "editorId": editor_text,
                    "plugin": target_name,
                    "origin": target_name,
                    "references": [],
                    "pending": True,
                }
            ]
        else:
            pending_entries = []
        # Pass 1 validation.
        resolver = _dlg._DialogueResolver(
            base_plugin=base_plugin,
            target_name=target_name,
            symbolic_refs=state["symbolicRefs"],
            lookup=lookup,
            pending_symbols=pending_entries,
        )
        _resolve_quest_spec_checked(
            spec,
            resolver=resolver,
            alias_maps=alias_maps,
            masters=None,
            target_name=None,
            self_identity=(quest_origin, quest_object_id),
            final=False,
        )
        _build_vmad(
            spec,
            resolver=resolver,
            existing_vmad=base_vmad,
            existing_parsed=existing_vmad_parsed,
            masters=None,
            target_name=None,
            quest_raw=((len(base_masters) & 0xFF) << 24) | quest_object_id,
            final=False,
            alias_maps=alias_maps,
        )
        origins = resolver.external_origins()
        extra_masters = _collect_extra_masters(
            base_masters, target_name, masters, origins
        )
        final_masters = list(base_masters) + extra_masters
        if clean_symbol:
            _dlg._update_pending_symbols(
                pending_entries,
                {clean_symbol: quest_object_id},
                final_masters=final_masters,
            )
        # Pass 2 final resolution.
        resolver = _dlg._DialogueResolver(
            base_plugin=base_plugin,
            target_name=target_name,
            symbolic_refs=state["symbolicRefs"],
            lookup=lookup,
            pending_symbols=pending_entries,
        )
        resolved_spec = _resolve_quest_spec_checked(
            spec,
            resolver=resolver,
            alias_maps=alias_maps,
            masters=final_masters,
            target_name=target_name,
            self_identity=(quest_origin, quest_object_id),
            final=True,
        )
        self_slot = len(final_masters)
        quest_raw_final = ((self_slot & 0xFF) << 24) | quest_object_id
        vmad_result = _build_vmad(
            resolved_spec,
            resolver=resolver,
            existing_vmad=base_vmad,
            existing_parsed=existing_vmad_parsed,
            masters=final_masters,
            target_name=target_name,
            quest_raw=quest_raw_final,
            final=True,
            alias_maps=alias_maps,
        )
        vmad_bytes = (
            vmad_result["vmadBytes"]
            if vmad_result is not None
            else base_vmad
        )
        vmad_report = (
            _vmad_report(
                vmad_result["parsedAfter"]
                if vmad_result is not None
                else _vmad_existing_parsed(base_vmad)
            )
            if vmad_bytes is not None
            else None
        )
        expected_subrecords = _build_qust_subrecords(
            resolved_spec,
            masters=final_masters,
            target_name=target_name,
            vmad_bytes=vmad_bytes,
        )
        working = _records.parse_plugin_bytes(base_bytes, name=target_name)
        _apply_masters_to_plugin(
            working,
            base_masters=base_masters,
            final_masters=final_masters,
            target_name=target_name,
            base_bytes=base_bytes,
        )
        if final_masters != base_masters:
            _new_records._remap_plan_entries(
                state["allocations"],
                state["symbolicRefs"],
                state["operations"],
                len(base_masters),
                len(final_masters),
            )
        quest_record = _dlg._find_record_by_identity(
            working,
            origin=quest_origin,
            object_id=quest_object_id,
            signature=b"QUST",
            masters=final_masters,
            target_name=target_name,
        )
        if quest_record is None:
            raise _error(
                "Existing QUST record could not be located after master remapping.",
                "reference_not_found",
                field="quest",
                formId=hex32(quest_raw_final),
            )
        quest_record.data = _dlg._build_record_payload(expected_subrecords)
        _records._set_num_records(working)
        draft_bytes = working.to_bytes()
        verification, schema_findings = _verify_quest_draft(
            draft_bytes,
            target_name=target_name,
            quest_raw=int(quest_record.form_id),
            expected_spec=resolved_spec,
            expected_subrecords=expected_subrecords,
            expected_vmad_report=vmad_report,
            localized=localized,
        )
        symbolic_refs = copy.deepcopy(state["symbolicRefs"])
        new_symbol_entries = _dlg._symbol_entries_for_new_records(
            target_name=target_name,
            final_masters=final_masters,
            records=[
                {
                    "symbol": clean_symbol,
                    "objectId": quest_object_id,
                    "signature": QUST_SIGNATURE,
                    "editorId": editor_text,
                }
            ],
        )
        symbolic_refs.extend(new_symbol_entries)
        _dlg._append_symbol_usages(
            symbolic_refs,
            list(resolver.results),
            final_masters=final_masters,
            target_name=target_name,
            kind="quest_edit",
        )
        allocations = copy.deepcopy(state["allocations"])
        stage_reports = [
            _stage_report(stage, index=index)
            for index, stage in enumerate(resolved_spec.get("stages") or [])
        ]
        objective_reports = [
            _objective_report(objective, index=index)
            for index, objective in enumerate(resolved_spec.get("objectives") or [])
        ]
        alias_reports = [
            _alias_report(
                alias,
                index=index,
                vmad=vmad_report,
                target_name=target_name,
                masters=final_masters,
            )
            for index, alias in enumerate(resolved_spec.get("aliases") or [])
        ]
        next_quests = []
        for stage in stage_reports:
            for log in stage["logEntries"]:
                if log["nextQuest"] is not None:
                    next_quests.append(
                        {
                            "stage": stage["stage"],
                            "logEntryIndex": log["index"],
                            "nextQuest": log["nextQuest"],
                        }
                    )
        quest_report: dict[str, Any] = {
            "signature": QUST_SIGNATURE,
            "formId": hex32(quest_raw_final),
            "rawFormId": quest_raw_final,
            "objectId": hex24(quest_object_id),
            "editorId": editor_text,
            "symbol": clean_symbol,
            "name": resolved_spec.get("name"),
            "flags": int(resolved_spec.get("flags", 0)),
            "priority": int(resolved_spec.get("priority", 0)),
            "formVersion": int(resolved_spec.get("formVersion", 0)),
            "questType": int(resolved_spec.get("questType", 0)),
            "nextAliasId": int(resolved_spec["nextAliasId"]),
            "conditionCount": len(resolved_spec.get("conditions") or []),
            "dialogueConditionCount": len(
                resolved_spec.get("dialogueConditions") or []
            ),
            "conditions": [
                _condition_report(c)
                for c in resolved_spec.get("conditions") or []
            ],
            "dialogueConditions": [
                _condition_report(c)
                for c in resolved_spec.get("dialogueConditions") or []
            ],
            "stageCount": len(stage_reports),
            "objectiveCount": len(objective_reports),
            "aliasCount": len(alias_reports),
            "stages": [stage["stage"] for stage in stage_reports],
            "objectives": [item["objective"] for item in objective_reports],
            "aliases": [item["alias"] for item in alias_reports],
            "vmad": vmad_report,
        }
        report: dict[str, Any] = {
            "action": "quest_edit",
            "mode": "edit",
            "targetPath": str(target_path),
            "plugin": target_name,
            "quest": quest_report,
            "record": quest_report,
            "signature": QUST_SIGNATURE,
            "formId": hex32(quest_raw_final),
            "rawFormId": quest_raw_final,
            "objectId": hex24(quest_object_id),
            "editorId": editor_text,
            "symbol": clean_symbol,
            "stages": stage_reports,
            "stageCount": len(stage_reports),
            "objectives": objective_reports,
            "objectiveCount": len(objective_reports),
            "aliases": alias_reports,
            "aliasCount": len(alias_reports),
            "nextQuests": next_quests,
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
                "op": "quest_edit",
                "quest": {
                    "signature": QUST_SIGNATURE,
                    "formId": hex32(quest_raw_final),
                    "rawFormId": quest_raw_final,
                    "editorId": editor_text,
                },
                "addedMasters": report["addedMasters"],
            }
        )
        metadata = copy.deepcopy(state["metadata"])
        metadata["questEdit"] = report
        addition = (
            f" Edit QUST {hex32(quest_raw_final)} ({editor_text}): "
            f"{len(stage_reports)} stage(s), {len(objective_reports)} objective(s), and {len(alias_reports)} alias(es)"
            + (
                f"; added masters {', '.join(report['addedMasters'])}"
                if report["addedMasters"]
                else ""
            )
            + " verified with bethkit."
        )
        report_fields = {
            "action": "quest_edit",
            "mode": "edit",
            "targetPath": str(target_path),
            "plugin": target_name,
            "quest": quest_report,
            "record": quest_report,
            "signature": QUST_SIGNATURE,
            "formId": hex32(quest_raw_final),
            "rawFormId": quest_raw_final,
            "objectId": hex24(quest_object_id),
            "editorId": editor_text,
            "symbol": clean_symbol,
            "stages": stage_reports,
            "stageCount": len(stage_reports),
            "objectives": objective_reports,
            "objectiveCount": len(objective_reports),
            "aliases": alias_reports,
            "aliasCount": len(alias_reports),
            "nextQuests": next_quests,
        }
        return _finalize_plan_result(
            report=report,
            metadata_key="questEdit",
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


quest_edit = edit_quest
