"""Package (PACK) and AI authoring built on template cloning and plan composition."""

from __future__ import annotations

import copy
import math
import struct
from pathlib import Path
from typing import Any, Callable

from ..ids import hex24, hex32, parse_form_id
from . import field_edit as _field_edit
from . import new_records as _new_records
from . import records as _records
from .containers_leveled import (
    AuthoringError,
    _AuthoringResolver,
    _error,
    _schema_findings_for,
    _target_spec_for_edit,
    _validate_apply_flags,
)
from .errors import EditingError
from .paths import EDIT_LOCK, resolve_target_path
from .plugins import OFFICIAL_MASTERS, PLUGIN_SUFFIXES
from .reference_place import _snapshot_values
from .service import (
    append_plan_step,
    apply_plan,
    create_plan,
    load_pending_plan,
    update_plan,
)
from .store import load_plan, read_draft
from .validation import validation_result

PACK_SIGNATURE = "PACK"
COMPRESSED_FLAG = 0x00040000
MAX_SUBRECORD_BYTES = _new_records.MAX_SUBRECORD_BYTES

PACKAGE_TYPE_NAMES = {
    "package": 18,
    "normal": 18,
    "instance": 18,
    "template": 19,
    "packagetemplate": 19,
}
PACKAGE_TYPE_LABELS = {18: "Package", 19: "Package Template"}
INTERRUPT_OVERRIDE_NAMES = {
    "none": 0,
    "spectator": 1,
    "observedeath": 2,
    "observe_dead": 2,
    "observe_dead_body": 2,
    "guardwarn": 3,
    "guard_warn": 3,
    "combat": 4,
}
PREFERRED_SPEED_NAMES = {
    "walk": 0,
    "jog": 1,
    "run": 2,
    "fastwalk": 3,
    "fast_walk": 3,
}
DAY_OF_WEEK_NAMES = {
    "any": -1,
    "sunday": 0,
    "sundas": 0,
    "monday": 1,
    "morndas": 1,
    "tuesday": 2,
    "tirdas": 2,
    "wednesday": 3,
    "middas": 3,
    "thursday": 4,
    "turdas": 4,
    "friday": 5,
    "fredas": 5,
    "saturday": 6,
    "loredas": 6,
    "weekdays": 7,
    "mondayfriday": 7,
    "weekends": 8,
    "mondaywednesdayfriday": 9,
    "tuesdaythursday": 10,
}
LOCATION_TYPE_NAMES = {
    "near_reference": 0,
    "nearreference": 0,
    "reference": 0,
    "in_cell": 1,
    "incell": 1,
    "cell": 1,
    "near_package_start": 2,
    "nearpackagestart": 2,
    "package_start": 2,
    "near_editor_location": 3,
    "neareditorlocation": 3,
    "editor_location": 3,
    "object_id": 4,
    "objectid": 4,
    "object": 4,
    "base": 4,
    "object_type": 5,
    "objecttype": 5,
    "near_linked_reference": 6,
    "nearlinkedreference": 6,
    "linked_reference": 6,
    "keyword": 6,
    "at_package_location": 7,
    "atpackagelocation": 7,
    "package_location": 7,
    "alias_reference": 8,
    "aliasreference": 8,
    "alias_ref": 8,
    "ref_alias": 8,
    "alias": 8,
    "alias_location": 9,
    "aliaslocation": 9,
    "location_alias": 9,
    "near_self": 12,
    "nearself": 12,
    "self": 12,
}
TARGET_TYPE_NAMES = {
    "specific_reference": 0,
    "specificreference": 0,
    "reference": 0,
    "ref": 0,
    "object_id": 1,
    "objectid": 1,
    "object": 1,
    "base": 1,
    "object_type": 2,
    "objecttype": 2,
    "linked_reference": 3,
    "linkedreference": 3,
    "ref_alias": 4,
    "refalias": 4,
    "alias": 4,
    "self": 6,
}
RUN_ON_NAMES = {
    "subject": 0,
    "target": 1,
    "reference": 2,
    "combat_target": 3,
    "combattarget": 3,
    "linked_reference": 4,
    "linkedreference": 4,
    "quest_alias": 5,
    "questalias": 5,
    "package_data": 6,
    "packagedata": 6,
    "event_data": 7,
    "eventdata": 7,
}
DATA_INPUT_TYPES = {
    "bool": "Bool",
    "float": "Float",
    "int": "Int",
    "integer": "Int",
    "objectlist": "ObjectList",
    "object_list": "ObjectList",
    "topic": "Topic",
    "location": "Location",
    "singleref": "SingleRef",
    "single_ref": "SingleRef",
    "targetselector": "TargetSelector",
    "target_selector": "TargetSelector",
}
INPUT_VALUE_SIGNATURES = {
    "Bool": b"CNAM",
    "Float": b"CNAM",
    "Int": b"CNAM",
    "ObjectList": b"CNAM",
    "Location": b"PLDT",
    "SingleRef": b"PTDA",
    "TargetSelector": b"PTDA",
    "Topic": b"PDTO",
}
PROCEDURE_BRANCH_TYPES = {
    "procedure": "Procedure",
    "random": "Random",
    "sequence": "Sequence",
    "simultaneous": "Simultaneous",
    "stacked": "Stacked",
}
PROCEDURE_FLAG_DEFS = (
    (0x01, "success_completes_package", ("success completes package",)),
)
PKDT_FLAG_DEFS = (
    (0x00000001, "offers_services", ("offers services",)),
    (0x00000004, "must_complete", ("must complete",)),
    (0x00000008, "maintain_speed_at_goal", ("maintain speed at goal",)),
    (0x00000040, "unlock_doors_start", ("unlock doors at package start",)),
    (0x00000080, "unlock_doors_end", ("unlock doors at package end",)),
    (0x00000400, "once_per_day", ("once per day",)),
    (0x00002000, "preferred_speed", ("preferred speed",)),
    (0x00020000, "always_sneak", ("always sneak",)),
    (0x00040000, "allow_swimming", ("allow swimming",)),
    (0x00100000, "ignore_combat", ("ignore combat",)),
    (0x00200000, "weapons_unequipped", ("weapons unequipped",)),
    (0x00800000, "weapon_drawn", ("weapon drawn",)),
    (0x08000000, "no_combat_alert", ("no combat alert",)),
    (0x20000000, "wear_sleep_outfit", ("wear sleep outfit",)),
)
INTERRUPT_FLAG_DEFS = (
    (0x0001, "hellos_to_player", ("hellos to player",)),
    (0x0002, "random_conversations", ("random conversations",)),
    (0x0004, "observe_combat", ("observe combat behavior",)),
    (0x0008, "greet_corpse", ("greet corpse behavior",)),
    (0x0010, "player_actions", ("reaction to player actions",)),
    (0x0020, "friendly_fire", ("friendly fire comments",)),
    (0x0040, "aggro_radius_behavior", ("aggro radius behavior",)),
    (0x0080, "allow_idle_chatter", ("allow idle chatter",)),
    (0x0200, "world_interactions", ("world interactions",)),
)
FIELD_REFERENCE_KEYS = (
    "reference",
    "ref",
    "formId",
    "form_id",
    "editorId",
    "editor_id",
    "record",
    "id",
    "value",
)
BASE_OBJECT_SIGNATURES = frozenset(
    {
        "ACTI",
        "ALCH",
        "AMMO",
        "ARMO",
        "BOOK",
        "CONT",
        "DOOR",
        "FLOR",
        "FURN",
        "INGR",
        "KEYM",
        "LIGH",
        "MISC",
        "NPC_",
        "PROJ",
        "SCRL",
        "SHOU",
        "SLGM",
        "SPEL",
        "STAT",
        "TXST",
        "WEAP",
        "PLYR",
    }
)
REFERENCE_SIGNATURES = frozenset(
    {
        "ACHR",
        "REFR",
        "PARW",
        "PBAR",
        "PBEA",
        "PCON",
        "PFLA",
        "PGRE",
        "PHZD",
        "PLYR",
        "PMIS",
        "DOOR",
    }
)
NPC_SIGNATURES = frozenset({"NPC_"})
QUEST_SIGNATURES = frozenset({"QUST"})
CELL_SIGNATURES = frozenset({"CELL"})
LOCATION_SIGNATURES = frozenset({"LCTN"})
KEYWORD_SIGNATURES = frozenset({"KYWD"})
IDLE_SIGNATURES = frozenset({"IDLE"})
DIALOGUE_SIGNATURES = frozenset({"DIAL"})
GLOBAL_SIGNATURES = frozenset({"GLOB"})
PACKAGE_SIGNATURES = frozenset({"PACK"})


class PackageAuthoringError(AuthoringError):
    """Structured error for package authoring and validation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_package",
        **details: Any,
    ) -> None:
        super().__init__(message, code=code, **details)


def _err(message: str, code: str = "invalid_package", **details: Any) -> PackageAuthoringError:
    return PackageAuthoringError(message, code=code, **details)


def _canon_key(value: Any) -> str:
    return (
        str(value)
        .strip()
        .casefold()
        .replace("_", "")
        .replace("-", "")
        .replace(" ", "")
    )


def _int_in_range(
    value: Any,
    label: str,
    minimum: int,
    maximum: int,
    *,
    code: str = "invalid_value",
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _err(
            f"{label} must be an integer from {minimum} to {maximum}.",
            code,
            field=label,
        )
    if not minimum <= value <= maximum:
        raise _err(
            f"{label} value {value} is outside the range {minimum} to {maximum}.",
            code,
            field=label,
            value=value,
            minimum=minimum,
            maximum=maximum,
        )
    return int(value)


def _enum_value(
    value: Any,
    *,
    label: str,
    names: dict[str, int],
    minimum: int,
    maximum: int,
    code: str,
) -> int:
    if isinstance(value, bool):
        raise _err(
            f"{label} must be an integer from {minimum} to {maximum} or a name.",
            code,
            field=label,
        )
    if isinstance(value, int):
        return _int_in_range(value, label, minimum, maximum, code=code)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise _err(f"{label} is empty.", code, field=label)
        canonical = _canon_key(text)
        if canonical in names:
            return int(names[canonical])
        try:
            number = int(text, 0)
        except ValueError as exc:
            raise _err(
                f"{label} value {value!r} is not valid. Allowed names: "
                f"{', '.join(sorted(names))}.",
                code,
                field=label,
                value=value,
            ) from exc
        return _int_in_range(number, label, minimum, maximum, code=code)
    raise _err(
        f"{label} must be an integer from {minimum} to {maximum} or a name.",
        code,
        field=label,
    )


def _parse_flag_bits(
    value: Any,
    *,
    label: str,
    defs: tuple[tuple[int, str, tuple[str, ...]], ...],
    bits: int,
    code: str,
) -> int:
    if isinstance(value, bool):
        raise _err(f"{label} must be an integer, flag name, list, or map.", code, field=label)
    if isinstance(value, int):
        if not 0 <= value <= (1 << bits) - 1:
            raise _err(
                f"{label} integer must be from 0 to {(1 << bits) - 1}.",
                code,
                field=label,
                value=value,
            )
        return value
    name_map: dict[str, int] = {}
    allowed: list[str] = []
    for mask, name, aliases in defs:
        allowed.append(name)
        for token in (name, name.replace("_", " "), *aliases):
            name_map[_canon_key(token)] = mask
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        if text.lower().startswith("0x") or text.isdigit():
            try:
                number = int(text, 0)
            except ValueError as exc:
                raise _err(f"{label} value {value!r} is not a valid flag mask.", code) from exc
            return _parse_flag_bits(value=number, label=label, defs=defs, bits=bits, code=code)
        tokens: list[Any] = [
            part.strip()
            for part in text.replace("|", ",").split(",")
            if part.strip()
        ]
    elif isinstance(value, dict):
        tokens = [key for key, enabled in value.items() if enabled]
    elif isinstance(value, (list, tuple, set, frozenset)):
        tokens = list(value)
    else:
        raise _err(f"{label} must be an integer, flag name, list, or map.", code, field=label)
    mask_out = 0
    for token in tokens:
        if isinstance(token, bool):
            raise _err(f"{label} entries must be flag names or integers.", code, field=label)
        if isinstance(token, int):
            if not 0 <= token <= (1 << bits) - 1:
                raise _err(
                    f"{label} mask entries must be from 0 to {(1 << bits) - 1}.",
                    code,
                    field=label,
                    flag=token,
                )
            mask_out |= token
            continue
        if not isinstance(token, str):
            raise _err(f"{label} entries must be flag names or integers.", code, field=label)
        key = _canon_key(token)
        if key not in name_map:
            raise _err(
                f"Unknown {label} flag {token!r}. Allowed flags: {', '.join(allowed)}.",
                code,
                field=label,
                flag=token,
                allowedFlags=allowed,
            )
        mask_out |= name_map[key]
    if not 0 <= mask_out <= (1 << bits) - 1:
        raise _err(f"{label} value must fit in {bits} bits.", code, field=label)
    return mask_out


def _decode_zstring(payload: bytes, *, label: str, code: str = "invalid_pack") -> str:
    data = bytes(payload)
    if data.endswith(b"\x00"):
        data = data[:-1]
    if b"\x00" in data:
        raise _err(f"{label} contains embedded NUL bytes.", code)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("windows-1252", "replace")


def _encode_zstring(text: str, *, label: str, code: str = "invalid_value") -> bytes:
    if not isinstance(text, str):
        raise _err(f"{label} must be a string.", code)
    if "\x00" in text:
        raise _err(f"{label} must not contain NUL characters.", code)
    payload = text.encode("utf-8") + b"\x00"
    if len(payload) > MAX_SUBRECORD_BYTES:
        raise _err(f"{label} is too long for a subrecord.", code)
    return payload


def _decode_editor_id(payload: bytes) -> str:
    return _decode_zstring(payload, label="Editor ID")


def _split_formid(raw: int, masters: list[str], plugin_name: str) -> dict[str, Any]:
    origin, object_id = _records._record_origin(int(raw) & 0xFFFFFFFF, masters, plugin_name)
    return {"origin": origin, "objectId": object_id}


def _formid_or_none(
    raw: int, masters: list[str], plugin_name: str
) -> dict[str, Any] | None:
    value = int(raw) & 0xFFFFFFFF
    if value == 0:
        return None
    return _split_formid(value, masters, plugin_name)


def _check_signature(
    canonical: dict[str, Any],
    expected: frozenset[str] | None,
    *,
    field: str,
    original: Any,
) -> None:
    if expected is None:
        return
    signature = canonical.get("signature")
    if signature is None:
        return
    signature_text = str(signature).upper()
    if signature_text not in expected:
        raise _err(
            f"{field} reference {original!r} resolves to {signature_text}, expected "
            f"{' or '.join(sorted(expected))}.",
            "invalid_reference_type",
            field=field,
            value=original,
            signature=signature_text,
            expected=sorted(expected),
        )


def _resolve_typed(
    resolver: _AuthoringResolver,
    value: Any,
    *,
    expected: frozenset[str] | None,
    field: str,
) -> dict[str, Any]:
    canonical = resolver.resolve(value)
    canonical = dict(canonical)
    canonical.setdefault("input", value)
    _check_signature(canonical, expected, field=field, original=value)
    return canonical


def _register_canonical(
    resolver: _AuthoringResolver, canonical: dict[str, Any] | None
) -> None:
    if canonical is None:
        return
    origin = canonical.get("origin")
    if origin is not None:
        resolver._remember_origin(str(origin))


def _encode_canonical(resolver: _AuthoringResolver, canonical: dict[str, Any] | None) -> int:
    if canonical is None:
        return 0
    return int(resolver.encode(canonical)) & 0xFFFFFFFF


def _parse_pkdt(
    payload: bytes, *, code: str = "invalid_package_data"
) -> dict[str, int]:
    if len(payload) != 12:
        raise _err(
            f"PACK Pack Data (PKDT) must be 12 bytes, got {len(payload)}.",
            code,
            subrecord="PKDT",
            size=len(payload),
        )
    flags, package_type, interrupt_override, speed, unknown, interrupt_flags, unknown2 = (
        struct.unpack("<IBBBBHH", payload)
    )
    return {
        "flags": flags,
        "type": package_type,
        "interruptOverride": interrupt_override,
        "preferredSpeed": speed,
        "unknown": unknown,
        "interruptFlags": interrupt_flags,
        "unknown2": unknown2,
    }


def _encode_pkdt(pkdt: dict[str, int]) -> bytes:
    return struct.pack(
        "<IBBBBHH",
        int(pkdt["flags"]) & 0xFFFFFFFF,
        int(pkdt["type"]) & 0xFF,
        int(pkdt["interruptOverride"]) & 0xFF,
        int(pkdt["preferredSpeed"]) & 0xFF,
        int(pkdt.get("unknown", 0)) & 0xFF,
        int(pkdt.get("interruptFlags", 0)) & 0xFFFF,
        int(pkdt.get("unknown2", 0)) & 0xFFFF,
    )


def _parse_psdt(payload: bytes) -> dict[str, int]:
    if len(payload) != 12:
        raise _err(
            f"PACK Schedule (PSDT) must be 12 bytes, got {len(payload)}.",
            "invalid_schedule",
            subrecord="PSDT",
            size=len(payload),
        )
    month, day, date, hour, minute, unused, duration = struct.unpack(
        "<bbBbb3si", payload
    )
    return {
        "month": month,
        "dayOfWeek": day,
        "date": date,
        "hour": hour,
        "minute": minute,
        "unused": bytes(unused),
        "duration": duration,
    }


def _encode_psdt(schedule: dict[str, Any]) -> bytes:
    unused = bytes(schedule.get("unused", b"\x00\x00\x00"))
    if len(unused) != 3:
        unused = b"\x00\x00\x00"
    return struct.pack(
        "<bbBbb3si",
        int(schedule["month"]),
        int(schedule["dayOfWeek"]),
        int(schedule["date"]),
        int(schedule["hour"]),
        int(schedule["minute"]),
        unused,
        int(schedule["duration"]),
    )


def _parse_schedule_spec(
    value: Any, base: dict[str, Any] | None = None
) -> dict[str, Any]:
    if value is None:
        return copy.deepcopy(base) if base is not None else _default_schedule()
    if not isinstance(value, dict):
        raise _err("schedule must be an object.", "invalid_schedule")
    result = copy.deepcopy(base) if base is not None else _default_schedule()
    aliases = {
        "month": ("month",),
        "dayOfWeek": ("dayOfWeek", "day_of_week", "day", "weekday", "day_of_week_flag"),
        "date": ("date", "dayOfMonth", "day_of_month"),
        "hour": ("hour", "startHour", "start_hour"),
        "minute": ("minute", "startMinute", "start_minute", "minutes"),
        "duration": ("duration", "durationMinutes", "duration_minutes"),
        "unused": ("unused",),
    }
    for key, names in aliases.items():
        for name in names:
            if name in value and value[name] is not None:
                raw = value[name]
                if key == "unused":
                    if isinstance(raw, str):
                        text = raw.strip()
                        if text.lower().startswith("0x"):
                            raw = bytes.fromhex(text[2:].zfill(6))
                        elif len(text) == 6:
                            try:
                                raw = bytes.fromhex(text)
                            except ValueError as exc:
                                raise _err("schedule.unused must be 3 bytes.", "invalid_schedule") from exc
                        else:
                            raise _err("schedule.unused must be 3 bytes.", "invalid_schedule")
                    if not isinstance(raw, (bytes, bytearray)) or len(raw) != 3:
                        raise _err("schedule.unused must be 3 bytes.", "invalid_schedule")
                    result["unused"] = bytes(raw)
                elif key == "dayOfWeek":
                    result[key] = _enum_value(
                        raw,
                        label="schedule.day_of_week",
                        names=DAY_OF_WEEK_NAMES,
                        minimum=-1,
                        maximum=10,
                        code="invalid_schedule",
                    )
                elif key == "month":
                    result[key] = _int_in_range(
                        raw, "schedule.month", -1, 11, code="invalid_schedule"
                    )
                elif key == "date":
                    result[key] = _int_in_range(
                        raw, "schedule.date", 0, 31, code="invalid_schedule"
                    )
                elif key == "hour":
                    result[key] = _int_in_range(
                        raw, "schedule.hour", -1, 23, code="invalid_schedule"
                    )
                elif key == "minute":
                    result[key] = _int_in_range(
                        raw, "schedule.minute", -1, 59, code="invalid_schedule"
                    )
                elif key == "duration":
                    result[key] = _int_in_range(
                        raw,
                        "schedule.duration",
                        0,
                        0x7FFFFFFF,
                        code="invalid_schedule",
                    )
                break
    unknown = [
        key
        for key in value
        if not any(key in names for names in aliases.values())
    ]
    if unknown:
        raise _err(
            f"Unknown schedule field {unknown[0]!r}.",
            "invalid_schedule",
            field=str(unknown[0]),
            allowedFields=sorted(
                {"month", "day_of_week", "date", "hour", "minute", "duration"}
            ),
        )
    _validate_schedule_model(result)
    return result


def _default_schedule() -> dict[str, Any]:
    return {
        "month": -1,
        "dayOfWeek": -1,
        "date": 0,
        "hour": -1,
        "minute": -1,
        "unused": b"\x00\x00\x00",
        "duration": 0,
    }


def _validate_schedule_model(schedule: dict[str, Any]) -> None:
    _int_in_range(schedule["month"], "schedule.month", -1, 11, code="invalid_schedule")
    _int_in_range(schedule["dayOfWeek"], "schedule.day_of_week", -1, 10, code="invalid_schedule")
    _int_in_range(schedule["date"], "schedule.date", 0, 31, code="invalid_schedule")
    _int_in_range(schedule["hour"], "schedule.hour", -1, 23, code="invalid_schedule")
    _int_in_range(schedule["minute"], "schedule.minute", -1, 59, code="invalid_schedule")
    _int_in_range(schedule["duration"], "schedule.duration", 0, 0x7FFFFFFF, code="invalid_schedule")
    if not isinstance(schedule.get("unused", b"\x00\x00\x00"), (bytes, bytearray)) or len(schedule.get("unused", b"\x00\x00\x00")) != 3:
        raise _err("schedule.unused must be 3 bytes.", "invalid_schedule")


def _parse_condition_spec(
    spec: Any,
    resolver: _AuthoringResolver,
    *,
    field: str,
) -> dict[str, Any]:
    if isinstance(spec, (bytes, bytearray)):
        raw = bytes(spec)
        if len(raw) != 32:
            raise _err(f"{field} condition must be 32 bytes.", "invalid_condition", field=field)
        return {"raw": raw, "aux": []}
    if isinstance(spec, str) and _looks_like_hex(spec) and len(spec.strip()) == 64:
        raw = bytes.fromhex(spec.strip())
        return {"raw": raw, "aux": []}
    if not isinstance(spec, dict):
        raise _err(
            f"{field} condition must be an object with CTDA fields.",
            "invalid_condition",
            field=field,
        )
    normalized: dict[str, Any] = {}
    for key, value in spec.items():
        normalized[_canon_key(key)] = value

    def take(*names: str, default: Any = None) -> Any:
        for name in names:
            key = _canon_key(name)
            if key in normalized and normalized[key] is not None:
                return normalized[key]
        return default

    raw_type = take("type", "comparison", "operator", "comparisonType", default=0)
    if isinstance(raw_type, str):
        try:
            type_byte = _int_in_range(int(raw_type, 0), f"{field}.type", 0, 255, code="invalid_condition")
        except ValueError as exc:
            raise _err(
                f"{field}.type must be an integer from 0 to 255.", "invalid_condition", field=field
            ) from exc
    else:
        type_byte = _int_in_range(raw_type, f"{field}.type", 0, 255, code="invalid_condition")
    unused = take("unused", default=b"\x00\x00\x00")
    if isinstance(unused, str) and _looks_like_hex(unused):
        unused_bytes = bytes.fromhex(unused.strip()[2:] if unused.strip().lower().startswith("0x") else unused.strip()).rjust(3, b"\x00")
    elif isinstance(unused, (bytes, bytearray)):
        unused_bytes = bytes(unused)
    else:
        raise _err(f"{field}.unused must be 3 bytes.", "invalid_condition", field=field)
    if len(unused_bytes) != 3:
        raise _err(f"{field}.unused must be 3 bytes.", "invalid_condition", field=field)

    raw_function = take("function", "functionId", "function_id", default=None)
    if raw_function is None:
        raise _err(
            f"{field}.function is required for a condition.",
            "invalid_condition",
            field=f"{field}.function",
        )
    if isinstance(raw_function, str):
        try:
            function = int(raw_function, 0)
        except ValueError as exc:
            raise _err(
                f"{field}.function must be an integer from 0 to 65535.",
                "invalid_condition",
                field=f"{field}.function",
            ) from exc
    elif isinstance(raw_function, bool) or not isinstance(raw_function, int):
        raise _err(
            f"{field}.function must be an integer from 0 to 65535.",
            "invalid_condition",
            field=f"{field}.function",
        )
    else:
        function = raw_function
    function = _int_in_range(function, f"{field}.function", 0, 0xFFFF, code="invalid_condition")

    global_value = take("global", "comparisonGlobal", "comparison_global")
    raw_value = take("comparison_value", "comparisonValue", "value", default=1.0)
    if global_value is not None:
        canonical = _resolve_typed(
            resolver,
            global_value,
            expected=GLOBAL_SIGNATURES,
            field=f"{field}.global",
        )
        comparison_raw = _encode_canonical(resolver, canonical)
    elif isinstance(raw_value, dict) and any(
        key in raw_value for key in FIELD_REFERENCE_KEYS + ("global",)
    ):
        token = _extract_reference_value(raw_value, label=f"{field}.comparison_value")
        canonical = _resolve_typed(
            resolver,
            token,
            expected=GLOBAL_SIGNATURES,
            field=f"{field}.comparison_value",
        )
        comparison_raw = _encode_canonical(resolver, canonical)
    else:
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
            raise _err(
                f"{field}.comparison_value must be a float or a GLOB reference.",
                "invalid_condition",
                field=f"{field}.comparison_value",
            )
        number = float(raw_value)
        if not math.isfinite(number):
            raise _err(
                f"{field}.comparison_value must be finite.",
                "invalid_condition",
                field=f"{field}.comparison_value",
            )
        try:
            comparison_raw = struct.unpack("<I", struct.pack("<f", number))[0]
        except OverflowError as exc:
            raise _err(
                f"{field}.comparison_value is outside the float32 range.",
                "invalid_condition",
                field=f"{field}.comparison_value",
            ) from exc

    def encode_param(key: str) -> int:
        value = take(key, default=0)
        if isinstance(value, bool):
            raise _err(f"{field}.{key} cannot be a boolean.", "invalid_condition", field=f"{field}.{key}")
        if isinstance(value, int):
            return value & 0xFFFFFFFF
        if isinstance(value, float):
            if not math.isfinite(value):
                raise _err(f"{field}.{key} must be finite.", "invalid_condition", field=f"{field}.{key}")
            return struct.unpack("<I", struct.pack("<f", value))[0]
        if isinstance(value, dict):
            token = _extract_reference_value(value, label=f"{field}.{key}")
            canonical = resolver.resolve(token)
            _register_canonical(resolver, canonical)
            return _encode_canonical(resolver, canonical)
        if isinstance(value, str):
            text = value.strip()
            parsed = parse_form_id(text)
            if parsed is not None:
                return int(parsed) & 0xFFFFFFFF
            canonical = resolver.resolve(text)
            _register_canonical(resolver, canonical)
            return _encode_canonical(resolver, canonical)
        raise _err(f"{field}.{key} must be an integer, float, or reference.", "invalid_condition", field=f"{field}.{key}")

    param1 = encode_param("parameter_1")
    if param1 == 0:
        alt = take("param1", "param_1")
        if alt is not None:
            # Re-run through the same encoder by shadowing the value in a sub-spec.
            param1 = _encode_condition_param(
                alt, resolver, field=f"{field}.parameter_1"
            )
    param2 = encode_param("parameter_2")
    if param2 == 0:
        alt = take("param2", "param_2")
        if alt is not None:
            param2 = _encode_condition_param(alt, resolver, field=f"{field}.parameter_2")

    run_on_raw = take("run_on", "runOn", default=0)
    run_on = _enum_value(
        run_on_raw,
        label=f"{field}.run_on",
        names=RUN_ON_NAMES,
        minimum=0,
        maximum=7,
        code="invalid_condition",
    )
    reference_value = take("reference", "ref", "referenceFormId", "reference_form_id", default=0)
    if isinstance(reference_value, int) and not isinstance(reference_value, bool):
        reference_raw = reference_value & 0xFFFFFFFF
    elif isinstance(reference_value, str):
        text = reference_value.strip()
        parsed = parse_form_id(text)
        if parsed is not None and not text.startswith("$") and ":" not in text:
            reference_raw = int(parsed) & 0xFFFFFFFF
        elif not text or text == "0":
            reference_raw = 0
        else:
            canonical = resolver.resolve(text)
            _register_canonical(resolver, canonical)
            reference_raw = _encode_canonical(resolver, canonical)
    elif isinstance(reference_value, dict):
        token = _extract_reference_value(reference_value, label=f"{field}.reference")
        if (isinstance(token, int) and token == 0) or token == "0":
            reference_raw = 0
        else:
            canonical = resolver.resolve(token)
            _register_canonical(resolver, canonical)
            reference_raw = _encode_canonical(resolver, canonical)
    else:
        raise _err(
            f"{field}.reference must be a reference, FormID, or 0.",
            "invalid_condition",
            field=f"{field}.reference",
        )

    param3 = take("parameter_3", "param3", "param_3", default=-1)
    param3 = _int_in_range(
        param3, f"{field}.parameter_3", -0x80000000, 0x7FFFFFFF, code="invalid_condition"
    )
    payload = struct.pack(
        "<B3sIH2sIIIIi",
        type_byte,
        unused_bytes,
        comparison_raw,
        function,
        b"\x00\x00",
        param1 & 0xFFFFFFFF,
        param2 & 0xFFFFFFFF,
        run_on & 0xFFFFFFFF,
        reference_raw & 0xFFFFFFFF,
        param3,
    )
    if len(payload) != 32:
        raise _err(f"{field} condition encoded to {len(payload)} bytes, expected 32.", "invalid_condition")
    return {"raw": payload, "aux": []}


def _encode_condition_param(
    value: Any, resolver: _AuthoringResolver, *, field: str
) -> int:
    if isinstance(value, bool):
        raise _err(f"{field} cannot be a boolean.", "invalid_condition", field=field)
    if isinstance(value, int):
        return value & 0xFFFFFFFF
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _err(f"{field} must be finite.", "invalid_condition", field=field)
        return struct.unpack("<I", struct.pack("<f", value))[0]
    if isinstance(value, dict):
        token = _extract_reference_value(value, label=field)
        canonical = resolver.resolve(token)
        _register_canonical(resolver, canonical)
        return _encode_canonical(resolver, canonical)
    if isinstance(value, str):
        text = value.strip()
        parsed = parse_form_id(text)
        if parsed is not None:
            return int(parsed) & 0xFFFFFFFF
        canonical = resolver.resolve(text)
        _register_canonical(resolver, canonical)
        return _encode_canonical(resolver, canonical)
    raise _err(
        f"{field} must be an integer, float, or reference.",
        "invalid_condition",
        field=field,
    )


def _parse_conditions(
    value: Any, resolver: _AuthoringResolver, *, field: str
) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise _err(f"{field} must be a list of condition objects.", "invalid_condition", field=field)
    return [
        _parse_condition_spec(spec, resolver, field=f"{field}[{index}]")
        for index, spec in enumerate(value)
    ]


def _looks_like_hex(text: str) -> bool:
    stripped = text.strip()
    if stripped.lower().startswith("0x"):
        stripped = stripped[2:]
    if not stripped or len(stripped) % 2:
        return False
    try:
        bytes.fromhex(stripped)
    except ValueError:
        return False
    return True


def _extract_reference_value(spec: Any, *, label: str) -> Any:
    if isinstance(spec, dict):
        plugin_hint = None
        for key in ("plugin", "sourcePlugin", "source_plugin", "source", "pluginName"):
            if key in spec and spec[key] is not None and str(spec[key]).strip():
                plugin_hint = str(spec[key]).strip()
                break
        ref_key = None
        for key in (*FIELD_REFERENCE_KEYS, "target", "object_id", "formid"):
            if key in spec and spec[key] is not None:
                ref_key = key
                break
        if ref_key is None:
            # Maybe the dict itself is a direct reference object with editorId/cell etc.
            raise _err(
                f"{label} reference object requires a reference, formId, or editorId.",
                "invalid_reference",
                field=label,
                reference=spec,
            )
        value = spec[ref_key]
        if plugin_hint is not None and isinstance(value, (str, int)) and not isinstance(value, bool):
            if isinstance(value, int):
                return f"{plugin_hint}:{hex32(value & 0xFFFFFFFF)}"
            if ":" in value or value.strip().startswith("$"):
                return value
            return f"{plugin_hint}:{value}"
        return value
    if spec is None or isinstance(spec, bool) or not isinstance(spec, (int, str)):
        raise _err(
            f"{label} reference must be a FormID, EditorID, or $symbol.",
            "invalid_reference",
            field=label,
        )
    return spec


def _parse_location_spec(spec: Any, resolver: _AuthoringResolver, *, field: str) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise _err(
            f"{field} must be a location object.",
            "invalid_location_data",
            field=field,
        )
    normalized = {_canon_key(key): (key, value) for key, value in spec.items()}

    def take(*names: str, default: Any = None) -> Any:
        for name in names:
            key = _canon_key(name)
            if key in normalized and normalized[key][1] is not None:
                return normalized[key][1]
        return default

    raw_type = take("type", "location_type", "locationType", "kind")
    if raw_type is None:
        if take("cell", "cellId", "cell_id") is not None:
            raw_type = "in_cell"
        elif take("keyword") is not None:
            raw_type = "near_linked_reference"
        elif take("alias", "alias_id", "aliasId") is not None and take("reference", "ref", "formId") is None:
            raw_type = "alias_reference"
        elif take("reference", "ref", "formId", "form_id") is not None:
            raw_type = "near_reference"
        elif take("location") is not None:
            raw_type = "alias_location"
        else:
            raise _err(
                f"{field} requires a location type or a cell/reference value.",
                "invalid_location_data",
                field=field,
            )
    loc_type = _enum_value(
        raw_type,
        label=f"{field}.type",
        names=LOCATION_TYPE_NAMES,
        minimum=0,
        maximum=12,
        code="invalid_location_data",
    )
    if loc_type not in {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 12}:
        raise _err(
            f"{field}.type {loc_type} is not a supported location type.",
            "invalid_location_data",
            field=f"{field}.type",
            value=loc_type,
        )
    radius = take("radius", default=0)
    radius = _int_in_range(radius, f"{field}.radius", 0, 0x7FFFFFFF, code="invalid_location_data")
    canonical: dict[str, Any] | None = None
    raw_value = 0
    if loc_type in (0, 1, 4, 6, 9):
        ref_keys = {
            0: ("reference", "ref", "formId", "form_id", "target", "value"),
            1: ("cell", "cellId", "cell_id", "reference", "ref", "formId", "form_id", "value"),
            4: ("object_id", "objectId", "object", "base", "reference", "ref", "formId", "form_id", "value"),
            6: ("keyword", "reference", "ref", "formId", "form_id", "value"),
            9: ("location", "location_id", "locationId", "reference", "ref", "formId", "form_id", "value"),
        }[loc_type]
        token = None
        for key in ref_keys:
            value = take(key)
            if value is not None:
                if isinstance(value, dict):
                    token = _extract_reference_value(value, label=f"{field}.{key}")
                else:
                    token = value
                break
        if token is None:
            raise _err(
                f"{field} location type {loc_type} requires a reference value.",
                "invalid_location_data",
                field=field,
                locationType=loc_type,
            )
        expected = {
            0: REFERENCE_SIGNATURES,
            1: CELL_SIGNATURES,
            4: BASE_OBJECT_SIGNATURES,
            6: KEYWORD_SIGNATURES,
            9: LOCATION_SIGNATURES,
        }[loc_type]
        canonical = _resolve_typed(resolver, token, expected=expected, field=field)
    elif loc_type == 5:
        obj_type = take("object_type", "objectType", "type_id", "value")
        if obj_type is None:
            raise _err(f"{field} object_type location requires object_type.", "invalid_location_data", field=field)
        raw_value = _int_in_range(obj_type, f"{field}.object_type", 0, 0xFFFFFFFF, code="invalid_location_data")
    elif loc_type == 8:
        alias = take("alias", "alias_id", "aliasId", "ref_alias", "value")
        if alias is None:
            raise _err(f"{field} alias location requires alias.", "invalid_location_data", field=field)
        raw_value = _int_in_range(alias, f"{field}.alias", 0, 0x7FFFFFFF, code="invalid_location_data")
    else:
        raw_value = 0
    return {
        "type": loc_type,
        "canonical": canonical,
        "rawValue": raw_value,
        "radius": radius,
    }


def _parse_target_spec(spec: Any, resolver: _AuthoringResolver, *, field: str) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise _err(
            f"{field} must be a target object.",
            "invalid_target_data",
            field=field,
        )
    normalized = {_canon_key(key): (key, value) for key, value in spec.items()}

    def take(*names: str, default: Any = None) -> Any:
        for name in names:
            key = _canon_key(name)
            if key in normalized and normalized[key][1] is not None:
                return normalized[key][1]
        return default

    raw_type = take("type", "target_type", "targetType", "kind")
    if raw_type is None:
        if take("alias", "alias_id", "aliasId", "ref_alias") is not None and take("reference", "ref", "formId") is None:
            raw_type = "ref_alias"
        elif take("object_type", "objectType") is not None:
            raw_type = "object_type"
        elif take("object_id", "objectId", "object", "base") is not None:
            raw_type = "object_id"
        elif take("reference", "ref", "formId", "form_id") is not None:
            raw_type = "specific_reference"
        else:
            raise _err(
                f"{field} requires a target type or target value.",
                "invalid_target_data",
                field=field,
            )
    target_type = _enum_value(
        raw_type,
        label=f"{field}.type",
        names=TARGET_TYPE_NAMES,
        minimum=0,
        maximum=6,
        code="invalid_target_data",
    )
    if target_type == 5:
        raise _err(
            f"{field}.type 5 is not a supported target type.",
            "invalid_target_data",
            field=f"{field}.type",
            value=5,
        )
    canonical: dict[str, Any] | None = None
    raw_value = 0
    if target_type in (0, 1, 3):
        ref_keys = (
            ("reference", "ref", "formId", "form_id", "target", "value")
            if target_type != 1
            else ("object_id", "objectId", "object", "base", "reference", "ref", "formId", "form_id", "target", "value")
        )
        token = None
        for key in ref_keys:
            value = take(key)
            if value is not None:
                token = (
                    _extract_reference_value(value, label=f"{field}.{key}")
                    if isinstance(value, dict)
                    else value
                )
                break
        if token is None:
            raise _err(
                f"{field} target type {target_type} requires a target reference.",
                "invalid_target_data",
                field=field,
                targetType=target_type,
            )
        expected = {
            0: REFERENCE_SIGNATURES,
            1: BASE_OBJECT_SIGNATURES,
            3: None,
        }[target_type]
        canonical = _resolve_typed(resolver, token, expected=expected, field=field)
    elif target_type == 2:
        obj_type = take("object_type", "objectType", "type_id", "value")
        if obj_type is None:
            raise _err(f"{field} object_type target requires object_type.", "invalid_target_data", field=field)
        raw_value = _int_in_range(obj_type, f"{field}.object_type", 0, 0xFFFFFFFF, code="invalid_target_data")
    elif target_type == 4:
        alias = take("alias", "alias_id", "aliasId", "ref_alias", "value")
        if alias is None:
            raise _err(f"{field} alias target requires alias.", "invalid_target_data", field=field)
        raw_value = _int_in_range(alias, f"{field}.alias", 0, 0x7FFFFFFF, code="invalid_target_data")
    else:
        raw_value = 0
    count = take("count", "distance", "count_or_distance", "countOrDistance", "countDistance", default=0)
    count = _int_in_range(count, f"{field}.count", -0x80000000, 0x7FFFFFFF, code="invalid_target_data")
    return {
        "type": target_type,
        "canonical": canonical,
        "rawValue": raw_value,
        "count": count,
    }


def _parse_topic_spec(spec: Any, resolver: _AuthoringResolver, *, field: str) -> dict[str, Any]:
    if isinstance(spec, (bytes, bytearray)) and len(spec) == 8:
        return {"kind": "raw", "raw": bytes(spec)}
    if isinstance(spec, str) and _looks_like_hex(spec):
        raw = bytes.fromhex(spec.strip()[2:] if spec.strip().lower().startswith("0x") else spec.strip())
        if len(raw) == 8:
            return {"kind": "raw", "raw": raw}
        raise _err(f"{field} topic hex must be 8 bytes.", "invalid_value", field=field)
    if not isinstance(spec, dict):
        raise _err(f"{field} topic must be an object.", "invalid_value", field=field)
    normalized = {_canon_key(key): (key, value) for key, value in spec.items()}

    def take(*names: str, default: Any = None) -> Any:
        for name in names:
            key = _canon_key(name)
            if key in normalized and normalized[key][1] is not None:
                return normalized[key][1]
        return default

    raw_type = take("type", "kind", default=None)
    if raw_type is None:
        if take("subtype") is not None:
            raw_type = "subtype"
        else:
            raw_type = "dialogue"
    if isinstance(raw_type, str):
        key = _canon_key(raw_type)
        if key in ("dialogue", "topic", "topicref", "0"):
            topic_type = 0
        elif key in ("subtype", "topicsubtype", "1"):
            topic_type = 1
        else:
            raise _err(
                f"{field}.type must be dialogue or subtype.",
                "invalid_value",
                field=f"{field}.type",
            )
    else:
        topic_type = _int_in_range(raw_type, f"{field}.type", 0, 1, code="invalid_value")
    if topic_type == 0:
        token = take("dialogue", "reference", "ref", "formId", "form_id", "value")
        if token is None:
            return {"kind": "raw", "raw": b"\x00" * 8}
        if isinstance(token, dict):
            token = _extract_reference_value(token, label=f"{field}.dialogue")
        canonical = _resolve_typed(
            resolver, token, expected=DIALOGUE_SIGNATURES, field=f"{field}.dialogue"
        )
        return {"kind": "dialogue", "canonical": canonical}
    subtype = take("subtype", "topic_subtype", "value")
    if not isinstance(subtype, str) or len(subtype) != 4:
        raise _err(
            f"{field}.subtype must be a four-character string.",
            "invalid_value",
            field=f"{field}.subtype",
        )
    try:
        subtype_bytes = subtype.encode("ascii")
    except UnicodeEncodeError as exc:
        raise _err(
            f"{field}.subtype must be four ASCII characters.",
            "invalid_value",
            field=f"{field}.subtype",
        ) from exc
    return {"kind": "subtype", "subtype": subtype_bytes}


def _parse_pdto_raw(raw: bytes, masters: list[str], plugin_name: str) -> dict[str, Any]:
    if len(raw) != 8:
        raise _err("PDTO topic payload must be 8 bytes.", "invalid_value", subrecord="PDTO")
    topic_type, value_raw = struct.unpack("<II", raw)
    if topic_type == 0:
        canonical = _formid_or_none(value_raw, masters, plugin_name)
        return {"kind": "dialogue", "canonical": canonical}
    if topic_type == 1:
        return {"kind": "subtype", "subtype": raw[4:8]}
    return {"kind": "raw", "raw": raw}


def _encode_pdto(topic: dict[str, Any], resolver: _AuthoringResolver) -> bytes:
    kind = topic.get("kind")
    if kind == "dialogue":
        canonical = topic.get("canonical")
        return struct.pack("<II", 0, _encode_canonical(resolver, canonical))
    if kind == "subtype":
        value = bytes(topic.get("subtype", b"\x00\x00\x00\x00"))
        if len(value) != 4:
            raise _err("PDTO subtype must be 4 bytes.", "invalid_value")
        return struct.pack("<I", 1) + value
    raw = bytes(topic.get("raw", b"\x00" * 8))
    if len(raw) != 8:
        raw = (raw + b"\x00" * 8)[:8]
    return raw


def _parse_data_input_value(
    input_type: str,
    value_sig: bytes,
    payload: bytes,
    masters: list[str],
    plugin_name: str,
) -> dict[str, Any]:
    sig = value_sig.decode("ascii", "replace")
    if input_type == "Location":
        if value_sig != b"PLDT" or len(payload) != 12:
            raise _err(
                f"Location data input requires a 12-byte PLDT payload, got {sig} ({len(payload)} bytes).",
                "invalid_location_data",
            )
        loc_type, loc_raw, radius = struct.unpack("<iIi", payload)
        canonical = None
        if loc_type in (0, 1, 4, 6, 9):
            canonical = _formid_or_none(loc_raw, masters, plugin_name)
        return {
            "type": "Location",
            "valueSignature": "PLDT",
            "location": {
                "type": loc_type,
                "canonical": canonical,
                "rawValue": loc_raw if canonical is None else 0,
                "radius": radius,
            },
        }
    if input_type in ("SingleRef", "TargetSelector"):
        if value_sig != b"PTDA" or len(payload) != 12:
            raise _err(
                f"{input_type} data input requires a 12-byte PTDA payload, got {sig} ({len(payload)} bytes).",
                "invalid_target_data",
            )
        target_type, target_raw, count = struct.unpack("<iIi", payload)
        canonical = None
        if target_type in (0, 1, 3):
            canonical = _formid_or_none(target_raw, masters, plugin_name)
        return {
            "type": input_type,
            "valueSignature": "PTDA",
            "target": {
                "type": target_type,
                "canonical": canonical,
                "rawValue": target_raw if canonical is None else 0,
                "count": count,
            },
        }
    if input_type == "Bool":
        if value_sig != b"CNAM" or len(payload) not in (1,):
            return {
                "type": "Bool",
                "valueSignature": sig,
                "raw": bytes(payload),
            }
        return {"type": "Bool", "valueSignature": "CNAM", "value": int(payload[0]) != 0}
    if input_type in ("Float", "ObjectList"):
        if value_sig != b"CNAM" or len(payload) != 4:
            return {
                "type": input_type,
                "valueSignature": sig,
                "raw": bytes(payload),
            }
        return {
            "type": input_type,
            "valueSignature": "CNAM",
            "value": struct.unpack("<f", payload)[0],
        }
    if input_type == "Int":
        if value_sig != b"CNAM" or len(payload) != 4:
            return {"type": "Int", "valueSignature": sig, "raw": bytes(payload)}
        return {
            "type": "Int",
            "valueSignature": "CNAM",
            "value": struct.unpack("<I", payload)[0],
        }
    if input_type == "Topic":
        if value_sig == b"PDTO" and len(payload) == 8:
            return {
                "type": "Topic",
                "valueSignature": "PDTO",
                "topic": _parse_pdto_raw(payload, masters, plugin_name),
            }
        return {"type": "Topic", "valueSignature": sig, "raw": bytes(payload)}
    return {
        "type": input_type,
        "valueSignature": sig,
        "raw": bytes(payload),
    }


def _serialize_data_input_value(
    entry: dict[str, Any], resolver: _AuthoringResolver
) -> tuple[bytes, bytes]:
    input_type = entry["type"]
    if entry.get("raw") is not None and "value" not in entry and "location" not in entry and "target" not in entry and "topic" not in entry:
        sig = str(entry.get("valueSignature") or INPUT_VALUE_SIGNATURES.get(input_type, "CNAM")).encode("ascii")
        return sig, bytes(entry["raw"])
    if input_type == "Location":
        loc = entry["location"]
        raw_loc = (
            _encode_canonical(resolver, loc.get("canonical"))
            if loc.get("canonical") is not None
            else int(loc.get("rawValue", 0)) & 0xFFFFFFFF
        )
        payload = struct.pack(
            "<iIi",
            int(loc["type"]),
            raw_loc & 0xFFFFFFFF,
            int(loc.get("radius", 0)),
        )
        return b"PLDT", payload
    if input_type in ("SingleRef", "TargetSelector"):
        target = entry["target"]
        raw_target = (
            _encode_canonical(resolver, target.get("canonical"))
            if target.get("canonical") is not None
            else int(target.get("rawValue", 0)) & 0xFFFFFFFF
        )
        payload = struct.pack(
            "<iIi",
            int(target["type"]),
            raw_target & 0xFFFFFFFF,
            int(target.get("count", 0)),
        )
        return b"PTDA", payload
    if input_type == "Bool":
        return b"CNAM", bytes([1 if entry.get("value") else 0])
    if input_type in ("Float", "ObjectList"):
        number = float(entry.get("value", 0.0))
        if not math.isfinite(number):
            raise _err(f"{input_type} data input value must be finite.", "invalid_data_input")
        return b"CNAM", struct.pack("<f", number)
    if input_type == "Int":
        return b"CNAM", struct.pack("<I", int(entry.get("value", 0)) & 0xFFFFFFFF)
    if input_type == "Topic":
        topic = entry.get("topic")
        if topic is not None:
            return b"PDTO", _encode_pdto(topic, resolver)
        return b"PDTO", b"\x00" * 8
    raise _err(
        f"Unsupported data input type {input_type!r}.",
        "invalid_data_input",
        inputType=input_type,
    )


def _parse_pack_model(
    subrecords: list[tuple[bytes, bytes]],
    masters: list[str],
    plugin_name: str,
) -> dict[str, Any]:
    """Parse PACK subrecords into a semantic authoring model."""
    model: dict[str, Any] = {
        "editorId": None,
        "vmad": [],
        "prePkdtUnknown": [],
        "pkdt": None,
        "psdt": None,
        "conditions": [],
        "headerExtras": [],
        "qnam": None,
        "pkcu": None,
        "dataInputs": [],
        "xnam": 0,
        "procedureTree": [],
        "procedureData": [],
        "events": {
            "begin": {"idle": None, "topic": {"kind": "raw", "raw": b"\x00" * 8}, "extras": []},
            "end": {"idle": None, "topic": {"kind": "raw", "raw": b"\x00" * 8}, "extras": []},
            "change": {"idle": None, "topic": {"kind": "raw", "raw": b"\x00" * 8}, "extras": []},
        },
        "trailing": [],
    }
    index = 0
    total = len(subrecords)

    def sig_at(pos: int) -> bytes | None:
        return subrecords[pos][0] if 0 <= pos < total else None

    # Leading fields before PKDT.
    while index < total and subrecords[index][0] != b"PKDT":
        signature, payload = subrecords[index]
        if signature == b"EDID":
            model["editorId"] = _decode_editor_id(payload)
        elif signature == b"VMAD":
            model["vmad"].append((signature, bytes(payload)))
        else:
            model["prePkdtUnknown"].append((signature, bytes(payload)))
        index += 1
    if index >= total or subrecords[index][0] != b"PKDT":
        raise _err("PACK record is missing the required PKDT subrecord.", "invalid_pack", reason="missing_pkdt")
    model["pkdt"] = _parse_pkdt(subrecords[index][1])
    index += 1
    if index >= total or subrecords[index][0] != b"PSDT":
        raise _err("PACK record is missing the required PSDT subrecord.", "invalid_pack", reason="missing_psdt")
    model["psdt"] = _parse_psdt(subrecords[index][1])
    index += 1

    # Header data between PSDT and PKCU.
    while index < total and subrecords[index][0] != b"PKCU":
        signature, payload = subrecords[index]
        if signature == b"CTDA":
            if len(payload) != 32:
                raise _err(
                    "PACK CTDA condition payload must be 32 bytes.",
                    "invalid_condition",
                    size=len(payload),
                )
            model["conditions"].append({"raw": bytes(payload), "aux": []})
        elif signature in (b"CIS1", b"CIS2") and model["conditions"]:
            model["conditions"][-1]["aux"].append((signature, bytes(payload)))
        elif signature == b"QNAM":
            if len(payload) != 4:
                raise _err("PACK QNAM owner quest must be 4 bytes.", "invalid_pack")
            model["qnam"] = _formid_or_none(
                struct.unpack("<I", payload)[0], masters, plugin_name
            )
        else:
            model["headerExtras"].append((signature, bytes(payload)))
        index += 1
    if index >= total or subrecords[index][0] != b"PKCU":
        raise _err("PACK record is missing the required PKCU subrecord.", "invalid_pack", reason="missing_pkcu")
    pkcu_payload = subrecords[index][1]
    if len(pkcu_payload) != 12:
        raise _err("PACK PKCU counter payload must be 12 bytes.", "invalid_pack", size=len(pkcu_payload))
    data_count, template_raw, version = struct.unpack("<III", pkcu_payload)
    model["pkcu"] = {
        "dataInputCount": data_count,
        "template": _formid_or_none(template_raw, masters, plugin_name),
        "version": version,
    }
    index += 1

    # Public package data up to XNAM.
    unams: list[int] = []
    while index < total and subrecords[index][0] != b"XNAM":
        signature, payload = subrecords[index]
        if signature == b"ANAM":
            input_type = _decode_zstring(payload, label="ANAM data input type").strip()
            if index + 1 >= total:
                raise _err("ANAM data input is missing its value subrecord.", "invalid_pack")
            value_sig, value_payload = subrecords[index + 1]
            entry = _parse_data_input_value(
                input_type, value_sig, value_payload, masters, plugin_name
            )
            model["dataInputs"].append(entry)
            index += 2
        elif signature == b"UNAM":
            if len(payload) != 1:
                raise _err("PACK public data UNAM payload must be one byte.", "invalid_pack")
            unams.append(int(payload[0]))
            index += 1
        else:
            raise _err(
                f"Unexpected subrecord {signature.decode('ascii', 'replace')} in PACK public package data.",
                "invalid_pack",
                subrecord=signature.decode("ascii", "replace"),
            )
    if index >= total or subrecords[index][0] != b"XNAM":
        raise _err("PACK record is missing the XNAM marker.", "invalid_pack", reason="missing_xnam")
    xnam_payload = subrecords[index][1]
    if not xnam_payload:
        raise _err("PACK XNAM marker payload is empty.", "invalid_pack")
    model["xnam"] = int(xnam_payload[0])
    index += 1
    if len(unams) != len(model["dataInputs"]):
        raise _err(
            f"PACK has {len(model['dataInputs'])} data input(s) but {len(unams)} UNAM activity id(s).",
            "invalid_pack",
            dataInputCount=len(model["dataInputs"]),
            unamCount=len(unams),
        )
    for entry, activity_id in zip(model["dataInputs"], unams):
        entry["activityId"] = activity_id
    if model["pkcu"]["dataInputCount"] != len(model["dataInputs"]):
        # Preserve the parsed value in the model; validation decides whether to fix on serialize.
        pass

    # Procedure tree branches.
    while index < total and subrecords[index][0] == b"ANAM":
        branch, index = _parse_procedure_branch(
            subrecords, index, masters, plugin_name
        )
        model["procedureTree"].append(branch)

    # Procedure data entries (UNAM/BNAM/PNAM triples).
    while (
        index + 2 < total
        and subrecords[index][0] == b"UNAM"
        and subrecords[index + 1][0] == b"BNAM"
    ):
        unam_sig, unam_payload = subrecords[index]
        bnam_sig, bnam_payload = subrecords[index + 1]
        pnam_sig, pnam_payload = subrecords[index + 2]
        if len(unam_payload) != 1 or len(pnam_payload) != 4:
            raise _err("PACK procedure data entry has an invalid size.", "invalid_pack")
        model["procedureData"].append(
            {
                "id": int(unam_payload[0]),
                "name": _decode_zstring(bnam_payload, label="BNAM activity name"),
                "flag": struct.unpack("<I", pnam_payload)[0],
            }
        )
        index += 3

    # Begin/End/Change event blocks.
    marker_map = {b"POBA": "begin", b"POEA": "end", b"POCA": "change"}
    seen_events: set[str] = set()
    while index < total and subrecords[index][0] in marker_map:
        key = marker_map[subrecords[index][0]]
        seen_events.add(key)
        event = {
            "idle": None,
            "topic": {"kind": "raw", "raw": b"\x00" * 8},
            "extras": [],
        }
        index += 1
        while index < total and subrecords[index][0] not in marker_map:
            signature, payload = subrecords[index]
            if signature == b"INAM" and len(payload) == 4 and event["idle"] is None and not event.get("_idle_seen"):
                event["idle"] = _formid_or_none(
                    struct.unpack("<I", payload)[0], masters, plugin_name
                )
                event["_idle_seen"] = True
            elif signature == b"PDTO" and len(payload) == 8 and not event.get("_topic_seen"):
                event["topic"] = _parse_pdto_raw(payload, masters, plugin_name)
                event["_topic_seen"] = True
            else:
                event["extras"].append((signature, bytes(payload)))
            index += 1
        event.pop("_idle_seen", None)
        event.pop("_topic_seen", None)
        model["events"][key] = event
    model["trailing"] = [(sig, bytes(payload)) for sig, payload in subrecords[index:]]
    return model


def _parse_procedure_branch(
    subrecords: list[tuple[bytes, bytes]],
    index: int,
    masters: list[str],
    plugin_name: str,
) -> tuple[dict[str, Any], int]:
    total = len(subrecords)
    if index >= total or subrecords[index][0] != b"ANAM":
        raise _err("Procedure branch is missing its ANAM branch type.", "invalid_procedure_data")
    branch_type_text = _decode_zstring(subrecords[index][1], label="ANAM branch type").strip()
    index += 1
    branch_type = PROCEDURE_BRANCH_TYPES.get(_canon_key(branch_type_text))
    if branch_type is None:
        raise _err(
            f"Unknown procedure branch type {branch_type_text!r}.",
            "invalid_procedure_data",
            branchType=branch_type_text,
        )
    if index >= total or subrecords[index][0] != b"CITC" or len(subrecords[index][1]) != 4:
        raise _err(
            "Procedure branch is missing its 4-byte CITC condition count.",
            "invalid_procedure_data",
            branchType=branch_type,
        )
    condition_count = struct.unpack("<I", subrecords[index][1])[0]
    index += 1
    conditions: list[dict[str, Any]] = []
    for _ in range(condition_count):
        if index >= total or subrecords[index][0] != b"CTDA" or len(subrecords[index][1]) != 32:
            raise _err(
                "Procedure branch condition count does not match its CTDA subrecords.",
                "invalid_procedure_data",
                branchType=branch_type,
            )
        conditions.append({"raw": bytes(subrecords[index][1]), "aux": []})
        index += 1
    if branch_type == "Procedure":
        if index >= total or subrecords[index][0] != b"PNAM":
            raise _err(
                "Procedure branch is missing its PNAM procedure type.",
                "invalid_procedure_data",
                branchType=branch_type,
            )
        procedure_type = _decode_zstring(subrecords[index][1], label="PNAM procedure type").strip()
        index += 1
        if index >= total or subrecords[index][0] != b"FNAM" or len(subrecords[index][1]) != 4:
            raise _err(
                "Procedure branch is missing its 4-byte FNAM flags.",
                "invalid_procedure_data",
                branchType=branch_type,
            )
        flags = struct.unpack("<I", subrecords[index][1])[0]
        index += 1
        data_inputs: list[int] = []
        while index < total and subrecords[index][0] == b"PKC2":
            payload = subrecords[index][1]
            if len(payload) != 1:
                raise _err("PKC2 data input index payload must be one byte.", "invalid_procedure_data")
            value = int(payload[0])
            index += 1
            if value == 0xFF:
                break
            data_inputs.append(value)
        return (
            {
                "branchType": "Procedure",
                "procedureType": procedure_type,
                "flags": flags,
                "dataInputs": data_inputs,
                "conditions": conditions,
            },
            index,
        )
    # Container branch.
    if index >= total or subrecords[index][0] != b"PRCB" or len(subrecords[index][1]) != 8:
        raise _err(
            f"{branch_type} branch is missing its 8-byte PRCB root data.",
            "invalid_procedure_data",
            branchType=branch_type,
        )
    branch_count, branch_flags = struct.unpack("<II", subrecords[index][1])
    index += 1
    children: list[dict[str, Any]] = []
    for _ in range(branch_count):
        child, index = _parse_procedure_branch(subrecords, index, masters, plugin_name)
        children.append(child)
    return (
        {
            "branchType": branch_type,
            "flags": branch_flags,
            "branches": children,
            "conditions": conditions,
        },
        index,
    )


def _serialize_pack_model(
    model: dict[str, Any], resolver: _AuthoringResolver
) -> list[tuple[bytes, bytes]]:
    """Serialize a semantic PACK model to raw subrecords using final masters."""
    subrecords: list[tuple[bytes, bytes]] = []

    def emit(signature: bytes, payload: bytes) -> None:
        if len(payload) > MAX_SUBRECORD_BYTES:
            raise _err(f"Subrecord {signature.decode('ascii', 'replace')} is too large.", "invalid_value")
        subrecords.append((signature, bytes(payload)))

    if model.get("editorId") is not None:
        emit(b"EDID", _encode_zstring(str(model["editorId"]), label="editor_id"))
    for signature, payload in model.get("vmad", []):
        emit(signature, payload)
    for signature, payload in model.get("prePkdtUnknown", []):
        emit(signature, payload)
    emit(b"PKDT", _encode_pkdt(model["pkdt"]))
    emit(b"PSDT", _encode_psdt(model["psdt"]))
    for condition in model.get("conditions", []):
        emit(b"CTDA", bytes(condition["raw"]))
        for aux_sig, aux_payload in condition.get("aux", []):
            emit(aux_sig, aux_payload)
    for signature, payload in model.get("headerExtras", []):
        emit(signature, payload)
    if model.get("qnam") is not None:
        emit(b"QNAM", struct.pack("<I", _encode_canonical(resolver, model["qnam"])))
    pkcu = model["pkcu"]
    emit(
        b"PKCU",
        struct.pack(
            "<III",
            len(model["dataInputs"]),
            _encode_canonical(resolver, pkcu.get("template")),
            int(pkcu.get("version", 0)) & 0xFFFFFFFF,
        ),
    )
    for entry in model["dataInputs"]:
        emit(b"ANAM", _encode_zstring(entry["type"], label="ANAM data input type"))
        value_sig, value_payload = _serialize_data_input_value(entry, resolver)
        emit(value_sig, value_payload)
    for entry in model["dataInputs"]:
        activity_id = int(entry.get("activityId", 0))
        emit(b"UNAM", bytes([activity_id & 0xFF]))
    emit(b"XNAM", bytes([int(model.get("xnam", 0)) & 0xFF]))
    for branch in model.get("procedureTree", []):
        _emit_procedure_branch(branch, resolver, emit)
    for entry in model.get("procedureData", []):
        emit(b"UNAM", bytes([int(entry["id"]) & 0xFF]))
        emit(b"BNAM", _encode_zstring(entry["name"], label="BNAM activity name"))
        emit(b"PNAM", struct.pack("<I", int(entry.get("flag", 0)) & 0xFFFFFFFF))
    marker_map = {"begin": b"POBA", "end": b"POEA", "change": b"POCA"}
    for key in ("begin", "end", "change"):
        event = model["events"][key]
        emit(marker_map[key], b"")
        idle = event.get("idle")
        emit(b"INAM", struct.pack("<I", _encode_canonical(resolver, idle)))
        for signature, payload in event.get("extras", []):
            emit(signature, payload)
        emit(b"PDTO", _encode_pdto(event.get("topic", {"kind": "raw", "raw": b"\x00" * 8}), resolver))
    for signature, payload in model.get("trailing", []):
        emit(signature, payload)
    return subrecords


def _emit_procedure_branch(
    branch: dict[str, Any],
    resolver: _AuthoringResolver,
    emit: Callable[[bytes, bytes], None],
) -> None:
    branch_type = branch["branchType"]
    emit(b"ANAM", _encode_zstring(branch_type, label="branch type"))
    emit(b"CITC", struct.pack("<I", len(branch.get("conditions", []))))
    for condition in branch.get("conditions", []):
        emit(b"CTDA", bytes(condition["raw"]))
    if branch_type == "Procedure":
        emit(b"PNAM", _encode_zstring(branch["procedureType"], label="procedure type"))
        emit(b"FNAM", struct.pack("<I", int(branch.get("flags", 0)) & 0xFFFFFFFF))
        for value in branch.get("dataInputs", []):
            emit(b"PKC2", bytes([int(value) & 0xFF]))
        emit(b"PKC2", b"\xff")
    else:
        children = branch.get("branches", [])
        emit(
            b"PRCB",
            struct.pack("<II", len(children), int(branch.get("flags", 0)) & 0xFFFFFFFF),
        )
        for child in children:
            _emit_procedure_branch(child, resolver, emit)


def _register_model_origins(model: dict[str, Any], resolver: _AuthoringResolver) -> None:
    _register_canonical(resolver, model.get("qnam"))
    pkcu = model.get("pkcu") or {}
    _register_canonical(resolver, pkcu.get("template"))
    for entry in model.get("dataInputs", []):
        if entry["type"] == "Location":
            _register_canonical(resolver, entry["location"].get("canonical"))
        elif entry["type"] in ("SingleRef", "TargetSelector"):
            _register_canonical(resolver, entry["target"].get("canonical"))
        elif entry["type"] == "Topic":
            topic = entry.get("topic")
            if isinstance(topic, dict):
                _register_canonical(resolver, topic.get("canonical"))
    for key in ("begin", "end", "change"):
        event = model["events"][key]
        _register_canonical(resolver, event.get("idle"))
        topic = event.get("topic")
        if isinstance(topic, dict):
            _register_canonical(resolver, topic.get("canonical"))


def _default_pack_model() -> dict[str, Any]:
    return {
        "editorId": None,
        "vmad": [],
        "prePkdtUnknown": [],
        "pkdt": {
            "flags": 0,
            "type": 18,
            "interruptOverride": 0,
            "preferredSpeed": 0,
            "unknown": 0,
            "interruptFlags": 0,
            "unknown2": 0,
        },
        "psdt": _default_schedule(),
        "conditions": [],
        "headerExtras": [],
        "qnam": None,
        "pkcu": {"dataInputCount": 0, "template": None, "version": 0},
        "dataInputs": [],
        "xnam": 0,
        "procedureTree": [],
        "procedureData": [],
        "events": {
            "begin": {"idle": None, "topic": {"kind": "raw", "raw": b"\x00" * 8}, "extras": []},
            "end": {"idle": None, "topic": {"kind": "raw", "raw": b"\x00" * 8}, "extras": []},
            "change": {"idle": None, "topic": {"kind": "raw", "raw": b"\x00" * 8}, "extras": []},
        },
        "trailing": [],
    }


def _parse_package_type(
    package_type: Any, is_template: Any, base_type: int
) -> int:
    if package_type is not None and is_template is not None:
        raise _err(
            "Pass either package_type or is_template, not both.",
            "conflicting_package_type",
        )
    if package_type is None and is_template is None:
        return base_type
    if package_type is not None:
        if isinstance(package_type, bool):
            raise _err("package_type must be 'package' or 'template'.", "invalid_package_type")
        if isinstance(package_type, int):
            return _int_in_range(package_type, "package_type", 0, 255, code="invalid_package_type")
        if isinstance(package_type, str):
            key = _canon_key(package_type)
            if key in PACKAGE_TYPE_NAMES:
                return PACKAGE_TYPE_NAMES[key]
            raise _err(
                f"Unknown package_type {package_type!r}; use 'package' or 'template'.",
                "invalid_package_type",
                value=package_type,
            )
        raise _err("package_type must be 'package' or 'template'.", "invalid_package_type")
    if not isinstance(is_template, bool):
        raise _err("is_template must be true or false.", "invalid_package_type")
    return 19 if is_template else 18


def _parse_procedure_data_spec(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise _err("procedure_data must be a list of activity entries.", "invalid_procedure_data")
    result: list[dict[str, Any]] = []
    seen: set[int] = set()
    for index, spec in enumerate(value):
        if not isinstance(spec, dict):
            raise _err(
                f"procedure_data[{index}] must be an object with id, name, and flag.",
                "invalid_procedure_data",
            )
        normalized = {_canon_key(key): item for key, item in spec.items()}
        raw_id = normalized.get("id", normalized.get("activityid", normalized.get("unam")))
        if raw_id is None:
            raise _err(
                f"procedure_data[{index}] requires id.",
                "invalid_procedure_data",
                field=f"procedure_data[{index}].id",
            )
        activity_id = _int_in_range(
            raw_id,
            f"procedure_data[{index}].id",
            0,
            254,
            code="invalid_procedure_data",
        )
        if activity_id in seen:
            raise _err(
                f"procedure_data activity id {activity_id} is duplicated.",
                "invalid_procedure_data",
                activityId=activity_id,
            )
        seen.add(activity_id)
        name = normalized.get("name", normalized.get("bnam"))
        if not isinstance(name, str) or not name.strip():
            raise _err(
                f"procedure_data[{index}] requires a nonempty name.",
                "invalid_procedure_data",
                field=f"procedure_data[{index}].name",
            )
        raw_flag = normalized.get("flag", normalized.get("pnam", normalized.get("public", 1)))
        if isinstance(raw_flag, bool):
            flag = 1 if raw_flag else 0
        else:
            flag = _int_in_range(
                raw_flag,
                f"procedure_data[{index}].flag",
                0,
                0xFFFFFFFF,
                code="invalid_procedure_data",
            )
        result.append({"id": activity_id, "name": name, "flag": flag})
    return result


def _activity_name_map(model: dict[str, Any]) -> dict[str, list[int]]:
    names: dict[str, list[int]] = {}
    for entry in model["dataInputs"]:
        activity_id = entry.get("activityId")
        if activity_id is None:
            continue
        for candidate in (entry.get("name"), entry["type"]):
            if isinstance(candidate, str) and candidate.strip():
                names.setdefault(_canon_key(candidate), []).append(int(activity_id))
    for entry in model["procedureData"]:
        names.setdefault(_canon_key(entry["name"]), []).append(int(entry["id"]))
    return names


def _known_activity_ids(model: dict[str, Any]) -> set[int]:
    ids = {int(entry["activityId"]) for entry in model["dataInputs"] if entry.get("activityId") is not None}
    ids.update(int(entry["id"]) for entry in model["procedureData"])
    return ids


def _parse_procedure_branch_spec(
    spec: Any,
    resolver: _AuthoringResolver,
    model: dict[str, Any],
    *,
    field: str,
) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise _err(f"{field} must be a procedure branch object.", "invalid_procedure_data", field=field)
    normalized = {_canon_key(key): (key, value) for key, value in spec.items()}

    def take(*names: str, default: Any = None) -> Any:
        for name in names:
            key = _canon_key(name)
            if key in normalized and normalized[key][1] is not None:
                return normalized[key][1]
        return default

    raw_type = take("branch_type", "branchType", "branch", "kind")
    if raw_type is None:
        raw_type = "Sequence" if take("branches", "children") is not None else "Procedure"
    branch_type = PROCEDURE_BRANCH_TYPES.get(_canon_key(raw_type))
    if branch_type is None:
        raise _err(
            f"{field}.branch_type {raw_type!r} is not valid; use Procedure, Sequence, Random, Simultaneous, or Stacked.",
            "invalid_procedure_data",
            field=f"{field}.branch_type",
            value=raw_type,
        )
    conditions = _parse_conditions(
        take("conditions", default=None), resolver, field=f"{field}.conditions"
    )
    if branch_type == "Procedure":
        procedure_type = take("procedure_type", "procedureType", "type", "pnam", "name")
        if not isinstance(procedure_type, str) or not procedure_type.strip():
            raise _err(
                f"{field} procedure requires a nonempty procedure_type.",
                "invalid_procedure_data",
                field=f"{field}.procedure_type",
            )
        if "\x00" in procedure_type:
            raise _err(
                f"{field}.procedure_type must not contain NUL.",
                "invalid_procedure_data",
                field=f"{field}.procedure_type",
            )
        flags = take("flags", "flag", "fnam", default=0)
        if not isinstance(flags, (int, str, list, tuple, dict)) or isinstance(flags, bool):
            raise _err(
                f"{field}.flags must be an integer or procedure flag name.",
                "invalid_procedure_data",
                field=f"{field}.flags",
            )
        if isinstance(flags, int):
            flag_value = _int_in_range(
                flags, f"{field}.flags", 0, 0xFFFFFFFF, code="invalid_procedure_data"
            )
        elif isinstance(flags, str):
            flag_value = _parse_procedure_flags(flags, field=f"{field}.flags")
        elif isinstance(flags, dict):
            flag_value = _parse_procedure_flags(flags, field=f"{field}.flags")
        elif isinstance(flags, (list, tuple)):
            flag_value = _parse_procedure_flags(list(flags), field=f"{field}.flags")
        else:
            flag_value = 0
        raw_inputs = take("data_inputs", "dataInputs", "inputs", "indices", "pkc2", default=[])
        if raw_inputs is None:
            raw_inputs = []
        if not isinstance(raw_inputs, (list, tuple)):
            raise _err(
                f"{field}.data_inputs must be a list of activity ids or names.",
                "invalid_procedure_data",
                field=f"{field}.data_inputs",
            )
        name_map = _activity_name_map(model)
        known_ids = _known_activity_ids(model)
        parsed_inputs: list[int] = []
        for index, item in enumerate(raw_inputs):
            if isinstance(item, bool):
                raise _err(
                    f"{field}.data_inputs[{index}] cannot be a boolean.",
                    "invalid_procedure_data",
                    field=f"{field}.data_inputs[{index}]",
                )
            if isinstance(item, str):
                key = _canon_key(item)
                matches = name_map.get(key) or []
                if len(matches) == 1:
                    value = int(matches[0])
                elif len(matches) > 1:
                    raise _err(
                        f"{field}.data_inputs[{index}] name {item!r} is ambiguous; pass an activity id.",
                        "invalid_procedure_data",
                        field=f"{field}.data_inputs[{index}]",
                        value=item,
                    )
                else:
                    try:
                        value = int(item, 0)
                    except ValueError as exc:
                        raise _err(
                            f"{field}.data_inputs[{index}] {item!r} does not match a package data input.",
                            "invalid_procedure_data",
                            field=f"{field}.data_inputs[{index}]",
                            value=item,
                            knownActivityIds=sorted(known_ids),
                        ) from exc
            elif isinstance(item, int):
                value = item
            else:
                raise _err(
                    f"{field}.data_inputs[{index}] must be an integer or string.",
                    "invalid_procedure_data",
                    field=f"{field}.data_inputs[{index}]",
                )
            if not 0 <= value <= 254:
                raise _err(
                    f"{field}.data_inputs[{index}] activity id {value} is outside 0 to 254.",
                    "invalid_procedure_data",
                    field=f"{field}.data_inputs[{index}]",
                    value=value,
                )
            if value not in known_ids:
                raise _err(
                    f"{field}.data_inputs[{index}] activity id {value} is not defined by the package data inputs or procedure data.",
                    "invalid_procedure_data",
                    field=f"{field}.data_inputs[{index}]",
                    value=value,
                    knownActivityIds=sorted(known_ids),
                )
            parsed_inputs.append(value)
        return {
            "branchType": "Procedure",
            "procedureType": procedure_type,
            "flags": flag_value,
            "dataInputs": parsed_inputs,
            "conditions": conditions,
        }
    raw_branches = take("branches", "children")
    if raw_branches is None:
        raise _err(
            f"{field} {branch_type} branch requires branches.",
            "invalid_procedure_data",
            field=f"{field}.branches",
        )
    if not isinstance(raw_branches, (list, tuple)):
        raise _err(
            f"{field}.branches must be a list of procedure branches.",
            "invalid_procedure_data",
            field=f"{field}.branches",
        )
    if len(raw_branches) > 0xFFFFFFFF:
        raise _err(f"{field}.branches is too large.", "invalid_procedure_data")
    branch_flags = take("flags", "branch_flags", "root_flags", "prcb", default=0)
    branch_flags = _int_in_range(
        branch_flags,
        f"{field}.flags",
        0,
        0xFFFFFFFF,
        code="invalid_procedure_data",
    )
    children = [
        _parse_procedure_branch_spec(
            child, resolver, model, field=f"{field}.branches[{index}]"
        )
        for index, child in enumerate(raw_branches)
    ]
    return {
        "branchType": branch_type,
        "flags": branch_flags,
        "branches": children,
        "conditions": conditions,
    }


def _parse_procedure_flags(value: Any, *, field: str) -> int:
    if isinstance(value, int):
        return _int_in_range(value, field, 0, 0xFFFFFFFF, code="invalid_procedure_data")
    if isinstance(value, str):
        tokens: list[Any] = [
            part.strip()
            for part in value.replace("|", ",").split(",")
            if part.strip()
        ]
    elif isinstance(value, dict):
        tokens = [key for key, enabled in value.items() if enabled]
    elif isinstance(value, (list, tuple)):
        tokens = list(value)
    else:
        raise _err(f"{field} must be an integer or procedure flag name.", "invalid_procedure_data")
    name_map = {
        "successcompletespackage": 0x01,
        "success_completes_package": 0x01,
    }
    mask = 0
    for token in tokens:
        if isinstance(token, int) and not isinstance(token, bool):
            mask |= _int_in_range(token, field, 0, 0xFFFFFFFF, code="invalid_procedure_data")
            continue
        if not isinstance(token, str):
            raise _err(f"{field} flag entries must be names or integers.", "invalid_procedure_data")
        key = _canon_key(token)
        aliases = key.replace("_", "")
        if key in name_map:
            mask |= name_map[key]
        elif aliases in name_map:
            mask |= name_map[aliases]
        else:
            raise _err(
                f"Unknown procedure flag {token!r}.",
                "invalid_procedure_data",
                field=field,
                flag=token,
                allowedFlags=["Success Completes Package"],
            )
    return mask


def _parse_event_spec(
    value: Any,
    resolver: _AuthoringResolver,
    base: dict[str, Any],
    *,
    field: str,
) -> dict[str, Any]:
    if value is None:
        return copy.deepcopy(base)
    if not isinstance(value, dict):
        raise _err(f"{field} must be an event object.", "invalid_value", field=field)
    result = copy.deepcopy(base)
    normalized = {_canon_key(key): item for key, item in value.items()}
    if "idle" in normalized and normalized["idle"] is not None:
        idle_value = normalized["idle"]
        if isinstance(idle_value, int) and not isinstance(idle_value, bool) and idle_value == 0:
            result["idle"] = None
        else:
            if isinstance(idle_value, dict):
                idle_value = _extract_reference_value(idle_value, label=f"{field}.idle")
            result["idle"] = _resolve_typed(
                resolver, idle_value, expected=IDLE_SIGNATURES, field=f"{field}.idle"
            )
    if "topic" in normalized and normalized["topic"] is not None:
        topic_value = normalized["topic"]
        if isinstance(topic_value, int) and not isinstance(topic_value, bool) and topic_value == 0:
            result["topic"] = {"kind": "raw", "raw": b"\x00" * 8}
        else:
            result["topic"] = _parse_topic_spec(topic_value, resolver, field=f"{field}.topic")
    return result


def _coerce_bool(value: Any, label: str, code: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise _err(f"{label} must be true or false.", code, field=label)


def _parse_data_input_entry(
    spec: Any,
    resolver: _AuthoringResolver,
    model: dict[str, Any],
    *,
    field: str,
) -> dict[str, Any] | None:
    if not isinstance(spec, dict):
        raise _err(f"{field} must be a data input object.", "invalid_data_input", field=field)
    normalized = {_canon_key(key): (key, value) for key, value in spec.items()}

    def take(*names: str, default: Any = None) -> Any:
        for name in names:
            key = _canon_key(name)
            if key in normalized and normalized[key][1] is not None:
                return normalized[key][1]
        return default

    raw_type = take("type", "input_type", "inputType", "data_type", "kind")
    if raw_type is None:
        raise _err(f"{field} requires a data input type.", "invalid_data_input", field=field)
    canonical_type = DATA_INPUT_TYPES.get(_canon_key(raw_type))
    if canonical_type is None:
        raise _err(
            f"{field} data input type {raw_type!r} is not supported.",
            "invalid_data_input",
            field=f"{field}.type",
            value=raw_type,
            allowedTypes=sorted(set(DATA_INPUT_TYPES.values())),
        )
    activity_id_value = take("activity_id", "activityId", "unam")
    activity_id: int | None = None
    if activity_id_value is not None:
        activity_id = _int_in_range(
            activity_id_value, f"{field}.activity_id", 0, 254, code="invalid_data_input"
        )
    entry_name = take("name", "activity_name", "activityName")
    if entry_name is not None and (not isinstance(entry_name, str) or not entry_name.strip()):
        raise _err(f"{field}.name must be a nonempty string.", "invalid_data_input", field=f"{field}.name")
    if canonical_type == "Location":
        location_spec = take("location")
        if location_spec is None:
            location_spec = {
                key: value
                for key, value in spec.items()
                if _canon_key(key)
                not in {"type", "inputtype", "datatype", "kind", "activityid", "unam", "name", "activityname"}
            }
        parsed = _parse_location_spec(location_spec, resolver, field=f"{field}.location")
        entry = {"type": "Location", "valueSignature": "PLDT", "location": parsed}
    elif canonical_type in ("SingleRef", "TargetSelector"):
        target_spec = take("target")
        if target_spec is None:
            target_spec = {
                key: value
                for key, value in spec.items()
                if _canon_key(key)
                not in {"type", "inputtype", "datatype", "kind", "activityid", "unam", "name", "activityname"}
            }
        if not isinstance(target_spec, dict):
            target_spec = {"reference": target_spec}
        parsed = _parse_target_spec(target_spec, resolver, field=f"{field}.target")
        entry = {
            "type": canonical_type,
            "valueSignature": "PTDA",
            "target": parsed,
        }
    elif canonical_type == "Bool":
        raw_value = take("value", "bool")
        if raw_value is None:
            raise _err(f"{field} requires a Bool value.", "invalid_data_input", field=f"{field}.value")
        entry = {
            "type": "Bool",
            "valueSignature": "CNAM",
            "value": _coerce_bool(raw_value, f"{field}.value", "invalid_data_input"),
        }
    elif canonical_type in ("Float", "ObjectList"):
        raw_value = take("value", "float")
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
            raise _err(f"{field} requires a numeric value.", "invalid_data_input", field=f"{field}.value")
        value_f = float(raw_value)
        if not math.isfinite(value_f):
            raise _err(f"{field}.value must be finite.", "invalid_data_input", field=f"{field}.value")
        entry = {"type": canonical_type, "valueSignature": "CNAM", "value": value_f}
    elif canonical_type == "Int":
        raw_value = take("value", "int")
        if raw_value is None:
            raise _err(f"{field} requires an Int value.", "invalid_data_input", field=f"{field}.value")
        entry = {
            "type": "Int",
            "valueSignature": "CNAM",
            "value": _int_in_range(raw_value, f"{field}.value", -0x80000000, 0xFFFFFFFF, code="invalid_data_input") & 0xFFFFFFFF,
        }
    elif canonical_type == "Topic":
        raw_value = take("topic", "value")
        if raw_value is None:
            raise _err(f"{field} requires a Topic value.", "invalid_data_input", field=f"{field}.value")
        entry = {
            "type": "Topic",
            "valueSignature": "PDTO",
            "topic": _parse_topic_spec(raw_value, resolver, field=f"{field}.topic"),
        }
    else:
        raise _err(f"{field} data input type is not supported.", "invalid_data_input")
    if activity_id is not None:
        entry["activityId"] = activity_id
    if entry_name is not None:
        entry["name"] = entry_name
    return entry


def _assign_activity_ids(
    entries: list[dict[str, Any]],
    *,
    preferred_ids: list[int] | None = None,
) -> None:
    """Assign unique UNAM activity ids in 0..254 to entries lacking one."""
    used = {int(entry["activityId"]) for entry in entries if entry.get("activityId") is not None}
    if len(used) != len([entry for entry in entries if entry.get("activityId") is not None]):
        raise _err("Duplicate activity_id values in package data inputs.", "invalid_data_input")
    free = [value for value in range(0, 255) if value not in used]
    preferred = list(preferred_ids or [])
    for entry in entries:
        if entry.get("activityId") is not None:
            continue
        if not free:
            raise _err(
                "No free activity id remains in the 0..254 range.",
                "invalid_data_input",
            )
        choice = None
        while preferred:
            candidate = preferred.pop(0)
            if candidate in free:
                choice = candidate
                break
        if choice is None:
            choice = free[0]
        free.remove(choice)
        entry["activityId"] = choice


def _assign_new_subset_ids(
    entries: list[dict[str, Any]],
    *,
    preserved_entries: list[dict[str, Any]],
    preferred_ids: list[int] | None = None,
) -> None:
    """Assign unique activity ids to new entries while preserving other entries."""
    used: set[int] = {
        int(entry["activityId"])
        for entry in preserved_entries
        if entry.get("activityId") is not None
    }
    explicit: set[int] = set()
    for entry in entries:
        if entry.get("activityId") is None:
            continue
        value = int(entry["activityId"])
        if value in used or value in explicit:
            raise _err(
                f"Duplicate or conflicting package activity id {value}.",
                "invalid_data_input",
                activityId=value,
            )
        explicit.add(value)
    used |= explicit
    preferred = [int(value) for value in (preferred_ids or []) if int(value) not in used]
    for entry in entries:
        if entry.get("activityId") is not None:
            continue
        choice = None
        while preferred:
            candidate = preferred.pop(0)
            if candidate not in used:
                choice = candidate
                break
        if choice is None:
            choice = next((value for value in range(0, 255) if value not in used), None)
        if choice is None:
            raise _err("No free activity id remains in the 0..254 range.", "invalid_data_input")
        entry["activityId"] = choice
        used.add(choice)


def _validate_model(
    model: dict[str, Any],
) -> None:
    pkdt = model["pkdt"]
    flags = _int_in_range(pkdt["flags"], "pkdt.flags", 0, 0xFFFFFFFF, code="invalid_package_data")
    package_type = _int_in_range(pkdt["type"], "pkdt.type", 0, 255, code="invalid_package_type")
    if package_type not in (18, 19):
        raise _err(
            f"PACK package type must be 18 (Package) or 19 (Package Template), got {package_type}.",
            "invalid_package_type",
            value=package_type,
        )
    _int_in_range(pkdt["interruptOverride"], "pkdt.interrupt_override", 0, 4, code="invalid_package_data")
    _int_in_range(pkdt["preferredSpeed"], "pkdt.preferred_speed", 0, 3, code="invalid_package_data")
    _int_in_range(pkdt["interruptFlags"], "pkdt.interrupt_flags", 0, 0xFFFF, code="invalid_package_data")
    _int_in_range(pkdt["unknown"], "pkdt.unknown", 0, 255, code="invalid_package_data")
    _int_in_range(pkdt["unknown2"], "pkdt.unknown2", 0, 0xFFFF, code="invalid_package_data")
    del flags
    _validate_schedule_model(model["psdt"])
    for condition in model["conditions"]:
        if len(condition["raw"]) != 32:
            raise _err("PACK header CTDA condition must be 32 bytes.", "invalid_condition")
    entries = model["dataInputs"]
    if len(entries) > 255:
        raise _err(
            "A PACK package supports at most 255 public data inputs.",
            "invalid_data_input",
            count=len(entries),
        )
    seen_ids: set[int] = set()
    for entry in entries:
        if entry["type"] not in DATA_INPUT_TYPES.values():
            raise _err(
                f"Unsupported package data input type {entry['type']!r}.",
                "invalid_data_input",
            )
        activity_id = entry.get("activityId")
        if activity_id is None:
            raise _err("Package data input is missing its assigned activity id.", "invalid_data_input")
        _int_in_range(activity_id, "dataInput.activity_id", 0, 254, code="invalid_data_input")
        if activity_id in seen_ids:
            raise _err(
                f"Duplicate package activity id {activity_id} in public data inputs.",
                "invalid_data_input",
                activityId=activity_id,
            )
        seen_ids.add(activity_id)
    proc_data_seen: set[int] = set()
    for item in model["procedureData"]:
        activity_id = _int_in_range(item["id"], "procedure_data.id", 0, 254, code="invalid_procedure_data")
        if activity_id in proc_data_seen:
            raise _err(
                f"Duplicate procedure_data activity id {activity_id}.",
                "invalid_procedure_data",
                activityId=activity_id,
            )
        proc_data_seen.add(activity_id)
        if not isinstance(item["name"], str) or not item["name"].strip() or "\x00" in item["name"]:
            raise _err("procedure_data name must be a nonempty string.", "invalid_procedure_data")
        _int_in_range(item["flag"], "procedure_data.flag", 0, 0xFFFFFFFF, code="invalid_procedure_data")
    known_ids = _known_activity_ids(model)

    def validate_branch(branch: dict[str, Any], field: str) -> None:
        branch_type = branch.get("branchType")
        if branch_type not in PROCEDURE_BRANCH_TYPES.values():
            raise _err(
                f"{field} has invalid branch type {branch_type!r}.",
                "invalid_procedure_data",
                field=field,
            )
        if len(branch.get("conditions", [])) > 0xFFFFFFFF:
            raise _err(f"{field} has too many conditions.", "invalid_procedure_data")
        for condition in branch.get("conditions", []):
            if len(condition["raw"]) != 32:
                raise _err(f"{field} procedure CTDA condition must be 32 bytes.", "invalid_condition")
        if branch_type == "Procedure":
            procedure_type = branch.get("procedureType")
            if not isinstance(procedure_type, str) or not procedure_type.strip() or "\x00" in procedure_type:
                raise _err(
                    f"{field}.procedure_type must be a nonempty string.",
                    "invalid_procedure_data",
                    field=f"{field}.procedure_type",
                )
            _int_in_range(branch.get("flags", 0), f"{field}.flags", 0, 0xFFFFFFFF, code="invalid_procedure_data")
            for index, value in enumerate(branch.get("dataInputs", [])):
                value_int = _int_in_range(
                    value,
                    f"{field}.data_inputs[{index}]",
                    0,
                    254,
                    code="invalid_procedure_data",
                )
                if value_int not in known_ids:
                    raise _err(
                        f"{field}.data_inputs[{index}] activity id {value_int} is not defined by package data inputs or procedure data.",
                        "invalid_procedure_data",
                        field=f"{field}.data_inputs[{index}]",
                        value=value_int,
                        knownActivityIds=sorted(known_ids),
                    )
            return
        children = branch.get("branches")
        if not isinstance(children, list):
            raise _err(f"{field}.branches must be a list.", "invalid_procedure_data")
        if len(children) > 0xFFFFFFFF:
            raise _err(f"{field}.branches is too large.", "invalid_procedure_data")
        _int_in_range(branch.get("flags", 0), f"{field}.flags", 0, 0xFFFFFFFF, code="invalid_procedure_data")
        for index, child in enumerate(children):
            validate_branch(child, f"{field}.branches[{index}]")

    for index, branch in enumerate(model.get("procedureTree", [])):
        validate_branch(branch, f"procedureTree[{index}]")
    _int_in_range(model.get("xnam", 0), "xnam", 0, 255, code="invalid_package_data")
    pkcu = model["pkcu"]
    if int(pkcu.get("dataInputCount", 0)) != len(entries):
        raise _err(
            f"PKCU data input count {pkcu.get('dataInputCount')} does not match {len(entries)} "
            "public package data input(s).",
            "invalid_data_input_count",
            dataInputCount=pkcu.get("dataInputCount"),
            actualCount=len(entries),
        )
    _int_in_range(pkcu.get("version", 0), "package_version", 0, 0xFFFFFFFF, code="invalid_package_data")
    for key in ("begin", "end", "change"):
        event = model["events"][key]
        if not isinstance(event, dict):
            raise _err(f"events.{key} is missing.", "invalid_value")


def _build_package_model(
    *,
    template_model: dict[str, Any] | None,
    editor_id: Any,
    base_bytes: bytes,
    base_masters: list[str],
    target_name: str,
    resolver: _AuthoringResolver,
    package_type: Any,
    is_template: Any,
    flags: Any,
    package_flags: Any,
    interrupt_override: Any,
    preferred_speed: Any,
    interrupt_flags: Any,
    schedule: Any,
    month: Any,
    day_of_week: Any,
    date: Any,
    hour: Any,
    minute: Any,
    duration: Any,
    conditions: Any,
    locations: Any,
    targets: Any,
    data_inputs: Any,
    procedures: Any,
    procedure_data: Any,
    owner_quest: Any,
    xnam: Any,
    package_version: Any,
    template_package: Any,
    template_source: dict[str, Any] | None,
    on_begin: Any,
    on_end: Any,
    on_change: Any,
    is_create: bool,
) -> dict[str, Any]:
    model = copy.deepcopy(template_model) if template_model is not None else _default_pack_model()
    if editor_id is not None:
        if not isinstance(editor_id, str) or not editor_id.strip():
            raise _err("editor_id must be a nonempty string.", "invalid_editor_id")
        model["editorId"] = editor_id
    base_type = 18
    model["pkdt"]["type"] = _parse_package_type(package_type, is_template, base_type)
    if flags is not None and package_flags is not None:
        raise _err("Pass either flags or package_flags, not both.", "conflicting_flags")
    flag_value = flags if flags is not None else package_flags
    if flag_value is not None:
        model["pkdt"]["flags"] = _parse_flag_bits(
            flag_value,
            label="flags",
            defs=PKDT_FLAG_DEFS,
            bits=32,
            code="invalid_package_data",
        )
    if interrupt_override is not None:
        model["pkdt"]["interruptOverride"] = _enum_value(
            interrupt_override,
            label="interrupt_override",
            names=INTERRUPT_OVERRIDE_NAMES,
            minimum=0,
            maximum=4,
            code="invalid_package_data",
        )
    if preferred_speed is not None:
        model["pkdt"]["preferredSpeed"] = _enum_value(
            preferred_speed,
            label="preferred_speed",
            names=PREFERRED_SPEED_NAMES,
            minimum=0,
            maximum=3,
            code="invalid_package_data",
        )
    if interrupt_flags is not None:
        model["pkdt"]["interruptFlags"] = _parse_flag_bits(
            interrupt_flags,
            label="interrupt_flags",
            defs=INTERRUPT_FLAG_DEFS,
            bits=16,
            code="invalid_package_data",
        )
    # Schedule edits: whole object and/or individual fields.
    schedule_fields = {
        "month": month,
        "dayOfWeek": day_of_week,
        "date": date,
        "hour": hour,
        "minute": minute,
        "duration": duration,
    }
    if schedule is not None:
        model["psdt"] = _parse_schedule_spec(schedule, model["psdt"])
    for key, value in schedule_fields.items():
        if value is not None:
            alias = {
                "dayOfWeek": "day_of_week",
            }.get(key, key)
            parsed = _parse_schedule_spec({alias: value}, model["psdt"])
            model["psdt"] = parsed
    _validate_schedule_model(model["psdt"])

    if conditions is not None:
        model["conditions"] = _parse_conditions(conditions, resolver, field="conditions")

    # Data inputs: create replaces the whole list if any input source is given;
    # edit replaces only Location or target entries when those lists are given,
    # or the whole list when data_inputs is given.
    any_input_args = any(value is not None for value in (data_inputs, locations, targets))
    if not is_create and data_inputs is not None and (locations is not None or targets is not None):
        raise _err(
            "On edit, pass data_inputs alone, or locations/targets without data_inputs.",
            "conflicting_data_inputs",
        )
    if is_create:
        if any_input_args:
            built: list[dict[str, Any]] = []
            if locations is not None:
                if not isinstance(locations, (list, tuple)):
                    raise _err("locations must be a list of location objects.", "invalid_location_data")
                for index, spec in enumerate(locations):
                    parsed_loc = _parse_location_spec(spec, resolver, field=f"locations[{index}]")
                    entry: dict[str, Any] = {
                        "type": "Location",
                        "valueSignature": "PLDT",
                        "location": parsed_loc,
                    }
                    if isinstance(spec, dict):
                        for key in ("activity_id", "activityId", "unam"):
                            if spec.get(key) is not None:
                                entry["activityId"] = _int_in_range(
                                    spec[key],
                                    f"locations[{index}].activity_id",
                                    0,
                                    254,
                                    code="invalid_location_data",
                                )
                                break
                        if spec.get("name") is not None:
                            entry["name"] = spec["name"]
                    built.append(entry)
            if targets is not None:
                if not isinstance(targets, (list, tuple)):
                    raise _err("targets must be a list of target objects.", "invalid_target_data")
                for index, spec in enumerate(targets):
                    parsed_target = _parse_target_spec(spec, resolver, field=f"targets[{index}]")
                    input_type = "SingleRef"
                    if isinstance(spec, dict):
                        raw_input_type = spec.get("input_type") or spec.get("inputType") or spec.get("type_input")
                        if raw_input_type is not None:
                            canonical_input = DATA_INPUT_TYPES.get(_canon_key(raw_input_type))
                            if canonical_input not in ("SingleRef", "TargetSelector"):
                                raise _err(
                                    f"targets[{index}].input_type must be SingleRef or TargetSelector.",
                                    "invalid_target_data",
                                    field=f"targets[{index}].input_type",
                                )
                            input_type = canonical_input
                    entry = {
                        "type": input_type,
                        "valueSignature": "PTDA",
                        "target": parsed_target,
                    }
                    if isinstance(spec, dict):
                        for key in ("activity_id", "activityId", "unam"):
                            if spec.get(key) is not None:
                                entry["activityId"] = _int_in_range(
                                    spec[key],
                                    f"targets[{index}].activity_id",
                                    0,
                                    254,
                                    code="invalid_target_data",
                                )
                                break
                        if spec.get("name") is not None:
                            entry["name"] = spec["name"]
                    built.append(entry)
            if data_inputs is not None:
                if not isinstance(data_inputs, (list, tuple)):
                    raise _err("data_inputs must be a list of data input objects.", "invalid_data_input")
                for index, spec in enumerate(data_inputs):
                    built.append(
                        _parse_data_input_entry(
                            spec, resolver, model, field=f"data_inputs[{index}]"
                        )
                    )
            model["dataInputs"] = built
            _assign_activity_ids(model["dataInputs"])
    else:
        if any_input_args:
            old_entries = model["dataInputs"]
            old_ids = [int(entry["activityId"]) for entry in old_entries]
            if data_inputs is not None:
                if not isinstance(data_inputs, (list, tuple)):
                    raise _err("data_inputs must be a list of data input objects.", "invalid_data_input")
                new_entries = [
                    _parse_data_input_entry(
                        spec, resolver, model, field=f"data_inputs[{index}]"
                    )
                    for index, spec in enumerate(data_inputs)
                ]
                new_entries = [entry for entry in new_entries if entry is not None]
                model["dataInputs"] = new_entries
                _assign_activity_ids(new_entries, preferred_ids=old_ids)
            if locations is not None:
                if not isinstance(locations, (list, tuple)):
                    raise _err("locations must be a list of location objects.", "invalid_location_data")
                non_locations = [entry for entry in model["dataInputs"] if entry["type"] != "Location"]
                old_location_ids = [
                    int(entry["activityId"])
                    for entry in model["dataInputs"]
                    if entry["type"] == "Location"
                ]
                new_locations: list[dict[str, Any]] = []
                for index, spec in enumerate(locations):
                    parsed_loc = _parse_location_spec(spec, resolver, field=f"locations[{index}]")
                    entry = {
                        "type": "Location",
                        "valueSignature": "PLDT",
                        "location": parsed_loc,
                    }
                    if isinstance(spec, dict):
                        for key in ("activity_id", "activityId", "unam"):
                            if spec.get(key) is not None:
                                entry["activityId"] = _int_in_range(
                                    spec[key],
                                    f"locations[{index}].activity_id",
                                    0,
                                    254,
                                    code="invalid_location_data",
                                )
                                break
                        if spec.get("name") is not None:
                            entry["name"] = spec["name"]
                    new_locations.append(entry)
                model["dataInputs"] = non_locations + new_locations
                _assign_new_subset_ids(
                    new_locations,
                    preserved_entries=non_locations,
                    preferred_ids=old_location_ids,
                )
            if targets is not None:
                if not isinstance(targets, (list, tuple)):
                    raise _err("targets must be a list of target objects.", "invalid_target_data")
                target_types = {"SingleRef", "TargetSelector"}
                non_targets = [entry for entry in model["dataInputs"] if entry["type"] not in target_types]
                old_target_ids = [
                    int(entry["activityId"])
                    for entry in model["dataInputs"]
                    if entry["type"] in target_types
                ]
                new_targets: list[dict[str, Any]] = []
                for index, spec in enumerate(targets):
                    parsed_target = _parse_target_spec(spec, resolver, field=f"targets[{index}]")
                    input_type = "SingleRef"
                    if isinstance(spec, dict):
                        raw_input_type = spec.get("input_type") or spec.get("inputType") or spec.get("type_input")
                        if raw_input_type is not None:
                            canonical_input = DATA_INPUT_TYPES.get(_canon_key(raw_input_type))
                            if canonical_input not in target_types:
                                raise _err(
                                    f"targets[{index}].input_type must be SingleRef or TargetSelector.",
                                    "invalid_target_data",
                                    field=f"targets[{index}].input_type",
                                )
                            input_type = canonical_input
                    entry = {"type": input_type, "valueSignature": "PTDA", "target": parsed_target}
                    if isinstance(spec, dict):
                        for key in ("activity_id", "activityId", "unam"):
                            if spec.get(key) is not None:
                                entry["activityId"] = _int_in_range(
                                    spec[key],
                                    f"targets[{index}].activity_id",
                                    0,
                                    254,
                                    code="invalid_target_data",
                                )
                                break
                        if spec.get("name") is not None:
                            entry["name"] = spec["name"]
                    new_targets.append(entry)
                model["dataInputs"] = non_targets + new_targets
                used_ids = {
                    int(entry["activityId"])
                    for entry in model["dataInputs"]
                    if entry.get("activityId") is not None
                }
                preferred = [value for value in old_target_ids if value not in used_ids]
                for entry in new_targets:
                    if entry.get("activityId") is None:
                        choice = next((value for value in preferred if value not in used_ids), None)
                        if choice is not None:
                            preferred.remove(choice)
                        else:
                            choice = next((value for value in range(0, 255) if value not in used_ids), None)
                        if choice is None:
                            raise _err("No free activity id remains.", "invalid_target_data")
                        entry["activityId"] = choice
                        used_ids.add(choice)

    # Procedures and procedure data.
    if procedure_data is not None:
        model["procedureData"] = _parse_procedure_data_spec(procedure_data)
    elif procedures is not None and is_create:
        model["procedureData"] = []
    if procedures is not None:
        if not isinstance(procedures, (list, tuple)):
            raise _err("procedures must be a list of procedure branches.", "invalid_procedure_data")
        if procedure_data is None and not model["procedureData"]:
            model["procedureData"] = [
                {
                    "id": int(entry["activityId"]),
                    "name": str(entry.get("name") or entry["type"]),
                    "flag": 1,
                }
                for entry in model["dataInputs"]
            ]
        parsed_branches: list[dict[str, Any]] = []
        for index, spec in enumerate(procedures):
            # Validate activity references after optional auto procedure data is present.
            parsed_branch = _parse_procedure_branch_spec(
                spec, resolver, model, field=f"procedures[{index}]"
            )
            parsed_branches.append(parsed_branch)
        model["procedureTree"] = parsed_branches
    elif procedures is None and model["procedureTree"] and not model["procedureData"]:
        model["procedureData"] = [
            {
                "id": int(entry["activityId"]),
                "name": str(entry.get("name") or entry["type"]),
                "flag": 1,
            }
            for entry in model["dataInputs"]
        ]

    # Owner quest.
    if owner_quest is not None:
        if (isinstance(owner_quest, int) and not isinstance(owner_quest, bool) and owner_quest == 0) or owner_quest == "0":
            model["qnam"] = None
        else:
            token = _extract_reference_value(owner_quest, label="owner_quest") if isinstance(owner_quest, dict) else owner_quest
            model["qnam"] = _resolve_typed(
                resolver, token, expected=QUEST_SIGNATURES, field="owner_quest"
            )
    # XNAM marker byte.
    if xnam is not None:
        value_int = _int_in_range(xnam, "xnam", -128, 255, code="invalid_package_data")
        model["xnam"] = value_int & 0xFF
    # PKCU version counter.
    if package_version is not None:
        model["pkcu"]["version"] = _int_in_range(
            package_version, "package_version", 0, 0xFFFFFFFF, code="invalid_package_data"
        )
    # PKCU template package reference.
    if template_package is not None:
        token = (
            _extract_reference_value(template_package, label="template_package")
            if isinstance(template_package, dict)
            else template_package
        )
        if isinstance(token, int) and not isinstance(token, bool) and token == 0:
            model["pkcu"]["template"] = None
        elif token == "0":
            model["pkcu"]["template"] = None
        else:
            canonical = _resolve_typed(
                resolver, token, expected=PACKAGE_SIGNATURES, field="template_package"
            )
            _check_local_package_template(canonical, base_bytes, base_masters, target_name)
            model["pkcu"]["template"] = canonical
    elif is_create and template_source is not None and template_model is not None:
        if int(template_model["pkdt"]["type"]) == 19 and model["pkcu"].get("template") is None:
            origin, object_id = template_source["origin"], template_source["object_id"]
            canonical = {
                "origin": origin,
                "objectId": object_id,
                "signature": "PACK",
            }
            resolver._remember_origin(origin)
            model["pkcu"]["template"] = canonical
    # Events.
    model["events"]["begin"] = _parse_event_spec(
        on_begin, resolver, model["events"]["begin"], field="on_begin"
    )
    model["events"]["end"] = _parse_event_spec(
        on_end, resolver, model["events"]["end"], field="on_end"
    )
    model["events"]["change"] = _parse_event_spec(
        on_change, resolver, model["events"]["change"], field="on_change"
    )
    _register_model_origins(model, resolver)
    # dataInputCount is derived and must always align with ANAM/UNAM pairs.
    model["pkcu"]["dataInputCount"] = len(model["dataInputs"])
    _validate_model(model)
    return model


def _check_local_package_template(
    canonical: dict[str, Any],
    base_bytes: bytes,
    base_masters: list[str],
    target_name: str,
) -> None:
    origin = str(canonical.get("origin") or "")
    if origin.casefold() != target_name.casefold():
        return
    object_id = int(canonical.get("objectId") or 0)
    try:
        parsed = _records.parse_plugin_bytes(base_bytes, name=target_name)
    except EditingError:
        return
    self_slot = len(base_masters)
    for record in _records._iter_records(parsed.children):
        if record.signature != b"PACK":
            continue
        if (record.form_id & 0xFFFFFF) != object_id:
            continue
        if ((record.form_id >> 24) & 0xFF) != self_slot:
            continue
        subs = dict(_records._record_subrecords(record))
        payload = subs.get(b"PKDT")
        if payload is not None and len(payload) >= 5:
            template_type = payload[4]
            if template_type != 19:
                raise _err(
                    f"template_package {hex32(record.form_id)} is not a Package Template (PKDT type 19).",
                    "invalid_package_template_type",
                    formId=hex32(record.form_id),
                    packageType=template_type,
                )
        return


def _package_report(
    model: dict[str, Any],
    resolver: _AuthoringResolver,
    *,
    raw_form_id: int | None,
    editor_id: str | None,
    symbol: str | None,
    template_brief: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build a JSON-friendly package report from the semantic model."""
    entries: list[dict[str, Any]] = []
    for entry in model["dataInputs"]:
        item: dict[str, Any] = {
            "type": entry["type"],
            "activityId": entry.get("activityId"),
        }
        if entry.get("name"):
            item["name"] = entry["name"]
        if entry["type"] == "Location":
            loc = entry["location"]
            item["locationType"] = loc["type"]
            item["radius"] = loc.get("radius", 0)
            if loc.get("canonical") is not None:
                item["reference"] = _canonical_info(loc["canonical"], resolver)
            else:
                item["locationValue"] = loc.get("rawValue", 0)
        elif entry["type"] in ("SingleRef", "TargetSelector"):
            target = entry["target"]
            item["targetType"] = target["type"]
            item["count"] = target.get("count", 0)
            if target.get("canonical") is not None:
                item["reference"] = _canonical_info(target["canonical"], resolver)
            else:
                item["targetValue"] = target.get("rawValue", 0)
        elif entry.get("value") is not None:
            item["value"] = entry["value"]
        elif entry.get("topic") is not None:
            item["topic"] = _topic_report(entry["topic"], resolver)
        entries.append(item)
    pkdt = dict(model["pkdt"])
    psdt = dict(model["psdt"])
    report: dict[str, Any] = {
        "action": "package",
        "signature": PACK_SIGNATURE,
        "formId": hex32(raw_form_id) if raw_form_id is not None else None,
        "rawFormId": raw_form_id,
        "objectId": hex24(raw_form_id & 0xFFFFFF) if raw_form_id is not None else None,
        "editorId": editor_id or model.get("editorId"),
        "symbol": symbol,
        "packageType": pkdt["type"],
        "packageTypeName": PACKAGE_TYPE_LABELS.get(pkdt["type"], str(pkdt["type"])),
        "isTemplate": pkdt["type"] == 19,
        "packData": pkdt,
        "schedule": psdt,
        "conditions": [
            {"hex": condition["raw"].hex(), "size": len(condition["raw"])}
            for condition in model["conditions"]
        ],
        "conditionCount": len(model["conditions"]),
        "dataInputs": entries,
        "dataInputCount": len(entries),
        "locations": [item for item in entries if item["type"] == "Location"],
        "targets": [
            item for item in entries if item["type"] in ("SingleRef", "TargetSelector")
        ],
        "procedures": copy.deepcopy(model["procedureTree"]),
        "procedureTree": copy.deepcopy(model["procedureTree"]),
        "procedureData": copy.deepcopy(model["procedureData"]),
        "xnam": model.get("xnam", 0),
        "ownerQuest": _canonical_info(model["qnam"], resolver) if model.get("qnam") is not None else None,
        "packageTemplate": (
            _canonical_info(model["pkcu"]["template"], resolver)
            if model["pkcu"].get("template") is not None
            else None
        ),
        "pkcu": {
            "dataInputCount": len(entries),
            "template": _canonical_info(model["pkcu"]["template"], resolver)
            if model["pkcu"].get("template") is not None
            else None,
            "version": model["pkcu"].get("version", 0),
        },
        "events": {
            key: {
                "idle": (
                    _canonical_info(model["events"][key]["idle"], resolver)
                    if model["events"][key].get("idle") is not None
                    else None
                ),
                "topic": _topic_report(model["events"][key]["topic"], resolver),
            }
            for key in ("begin", "end", "change")
        },
        "template": copy.deepcopy(template_brief),
    }
    return _json_safe(report)


def _json_safe(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _canonical_info(
    canonical: dict[str, Any] | None, resolver: _AuthoringResolver
) -> dict[str, Any] | None:
    if canonical is None:
        return None
    raw = resolver.encode(canonical)
    return {
        "formId": hex32(raw),
        "rawFormId": raw,
        "objectId": hex24(raw & 0xFFFFFF),
        "origin": canonical.get("origin"),
        "signature": canonical.get("signature"),
        "editorId": canonical.get("editorId"),
        "source": canonical.get("source"),
    }


def _topic_report(topic: dict[str, Any], resolver: _AuthoringResolver) -> dict[str, Any]:
    kind = topic.get("kind")
    if kind == "dialogue":
        return {
            "type": 0,
            "typeName": "dialogue",
            "dialogue": _canonical_info(topic.get("canonical"), resolver),
        }
    if kind == "subtype":
        return {
            "type": 1,
            "typeName": "subtype",
            "subtype": bytes(topic.get("subtype", b"")).decode("ascii", "replace"),
        }
    raw = bytes(topic.get("raw", b"\x00" * 8))
    return {"type": int.from_bytes(raw[:4], "little"), "hex": raw.hex()}


def _verify_package_draft(
    draft: bytes,
    *,
    target_name: str,
    raw_form_id: int,
    expected_subrecords: list[tuple[bytes, bytes]],
    expected_masters: list[str],
    expected_editor_id: str | None,
    expected_model: dict[str, Any],
    npc_link_expectations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Reopen the staged draft with bethkit and verify PACK fields and NPC links."""
    try:
        parsed = _records.parse_plugin_bytes(draft, name=target_name)
    except EditingError as exc:
        raise _err(
            f"Staged PACK draft could not be reopened: {exc.message}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    final_masters = list(parsed.masters)
    if [item.casefold() for item in final_masters] != [
        item.casefold() for item in expected_masters
    ]:
        raise _err(
            "Staged PACK draft has unexpected masters.",
            "draft_verification_failed",
            plugin=target_name,
        )
    self_slot = len(final_masters)
    candidates = [
        record
        for record in _records._iter_records(parsed.children)
        if record.signature == b"PACK"
        and record.form_id == raw_form_id
        and ((record.form_id >> 24) & 0xFF) == self_slot
    ]
    if len(candidates) != 1:
        raise _err(
            "Staged PACK draft is missing the authored package record.",
            "draft_verification_failed",
            plugin=target_name,
            formId=hex32(raw_form_id),
        )
    record = candidates[0]
    actual_subrecords = _records._record_subrecords(record)
    if actual_subrecords != expected_subrecords:
        raise _err(
            "Staged PACK record subrecords do not match the authored package fields.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
            expectedSignatures=[sig.decode("ascii", "replace") for sig, _ in expected_subrecords],
            actualSignatures=[sig.decode("ascii", "replace") for sig, _ in actual_subrecords],
        )

    npc_verification: list[dict[str, Any]] = []
    try:
        import bethkit as bk

        with bk.Plugin.from_bytes(draft, bk.Game.SKYRIM_SE, name=target_name) as plugin:
            if [str(m).casefold() for m in plugin.masters] != [
                m.casefold() for m in final_masters
            ]:
                raise _err(
                    "bethkit reopened the staged PACK plugin with unexpected masters.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
            reopened = plugin.find_record(raw_form_id)
            if reopened is None or bytes(reopened.signature) != b"PACK":
                raise _err(
                    "bethkit could not reopen the authored PACK record from the draft.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
            reopened_subrecords = [
                (
                    bytes(reopened.subrecord_at(index).signature),
                    bytes(reopened.subrecord_at(index).raw_bytes),
                )
                for index in range(int(reopened.subrecord_count()))
            ]
            if reopened_subrecords != expected_subrecords:
                raise _err(
                    "bethkit reopened PACK subrecords with unexpected values.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
            catalog = bk.SchemaCatalog.embedded()
            package = catalog.package(bk.Game.SKYRIM_SE)
            context = bk.SemanticContext(package)
            try:
                snapshot = context.snapshot(reopened, localized=plugin.is_localized)
                values = _snapshot_values(snapshot)
                validation = context.validate(
                    reopened,
                    localized=plugin.is_localized,
                    xedit_compatible=True,
                )
                diagnostics = [
                    str(item)
                    for item in getattr(validation, "diagnostics", ())
                ]
                if getattr(validation, "has_errors", False):
                    raise _err(
                        "bethkit schema validation reported errors for the authored PACK record.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                        diagnostics=diagnostics,
                    )
                if expected_editor_id is not None:
                    if values.get("PACK/0:Editor ID/payload") != expected_editor_id:
                        raise _err(
                            "bethkit schema decode reported an unexpected PACK Editor ID.",
                            "draft_verification_failed",
                            formId=hex32(raw_form_id),
                        )
                count_value = values.get("PACK/8:Counter/payload/0:Data Input Count")
                if count_value is None or int(count_value) != len(expected_model["dataInputs"]):
                    raise _err(
                        "bethkit schema decode reported an unexpected PKCU data input count.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                        expected=len(expected_model["dataInputs"]),
                        actual=count_value,
                    )
                schedule = expected_model["psdt"]
                schedule_checks = {
                    "PACK/3:Schedule/payload/0:Month": int(schedule["month"]),
                    "PACK/3:Schedule/payload/1:Day of week": int(schedule["dayOfWeek"]),
                    "PACK/3:Schedule/payload/2:Date": int(schedule["date"]),
                    "PACK/3:Schedule/payload/3:Hour": int(schedule["hour"]),
                    "PACK/3:Schedule/payload/4:Minute": int(schedule["minute"]),
                    "PACK/3:Schedule/payload/6:Duration (minutes)": int(schedule["duration"]),
                }
                for path, expected_value in schedule_checks.items():
                    if values.get(path) != expected_value:
                        raise _err(
                            "bethkit schema decode reported an unexpected PACK schedule field.",
                            "draft_verification_failed",
                            formId=hex32(raw_form_id),
                            field=path,
                            expected=expected_value,
                            actual=values.get(path),
                        )
            finally:
                context.close()
                package.close()
                catalog.close()
            # Verify NPC PKID links with bethkit too.
            for expectation in npc_link_expectations or []:
                npc_raw = int(expectation["npcRawFormId"])
                package_raw = int(expectation["packageRawFormId"])
                npc_record = plugin.find_record(npc_raw)
                if npc_record is None or bytes(npc_record.signature) != b"NPC_":
                    raise _err(
                        f"Linked NPC record {hex32(npc_raw)} is missing from the staged draft.",
                        "draft_verification_failed",
                        formId=hex32(npc_raw),
                    )
                pkids = [
                    int.from_bytes(bytes(npc_record.subrecord_at(index).raw_bytes), "little")
                    for index in range(int(npc_record.subrecord_count()))
                    if bytes(npc_record.subrecord_at(index).signature) == b"PKID"
                    and len(bytes(npc_record.subrecord_at(index).raw_bytes)) == 4
                ]
                if pkids.count(package_raw) != 1:
                    raise _err(
                        f"NPC {hex32(npc_raw)} PKID list does not contain the package {hex32(package_raw)} exactly once.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                        npcFormId=hex32(npc_raw),
                        packageFormId=hex32(package_raw),
                        existingPkidFormIds=[hex32(item) for item in pkids],
                    )
                for expected_existing in expectation.get("preservedPackages", []):
                    if int(expected_existing) not in pkids:
                        raise _err(
                            "NPC PKID list lost an existing package during linking.",
                            "draft_verification_failed",
                            formId=hex32(raw_form_id),
                            npcFormId=hex32(npc_raw),
                            missingPackage=hex32(int(expected_existing)),
                        )
                npc_verification.append(
                    {
                        "npcFormId": hex32(npc_raw),
                        "editorId": expectation.get("editorId"),
                        "packageFormId": hex32(package_raw),
                        "pkidFormIds": [hex32(item) for item in pkids],
                        "existingPackagesPreserved": True,
                    }
                )
    except EditingError:
        raise
    except Exception as exc:
        raise _err(
            f"bethkit could not reopen the staged PACK draft: {type(exc).__name__}: {exc}",
            "draft_verification_failed",
            plugin=target_name,
            formId=hex32(raw_form_id),
        ) from exc

    verification: dict[str, Any] = {
        "reopenedWith": "bethkit",
        "recordFound": True,
        "signatureVerified": True,
        "fieldsVerified": True,
        "pkcuCountVerified": True,
        "scheduleVerified": True,
        "locationsVerified": True,
        "targetsVerified": True,
        "proceduresVerified": True,
        "conditionsVerified": True,
        "eventsVerified": True,
        "schemaDecoded": True,
        "schemaValidated": True,
        "npcLinksVerified": bool(npc_verification),
        "npcLinks": npc_verification,
    }
    return verification


def _resolve_local_npc_list(
    resolver: _AuthoringResolver,
    link_npc: Any,
    *,
    field: str = "link_npc",
) -> list[dict[str, Any]]:
    if link_npc is None:
        return []
    specs = list(link_npc) if isinstance(link_npc, (list, tuple)) else [link_npc]
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for index, spec in enumerate(specs):
        token = (
            _extract_reference_value(spec, label=f"{field}[{index}]")
            if isinstance(spec, dict)
            else spec
        )
        canonical = _resolve_typed(
            resolver, token, expected=NPC_SIGNATURES, field=f"{field}[{index}]"
        )
        if _cl_plugin_key(canonical.get("origin")) != resolver.target_key:
            raise _err(
                f"{field}[{index}] reference {token!r} is not a local target record; "
                "create an override or NPC in the target plugin before linking.",
                "npc_not_local",
                field=f"{field}[{index}]",
                value=token,
                origin=canonical.get("origin"),
            )
        key = (str(canonical.get("origin")), int(canonical["objectId"]))
        if key not in seen:
            seen.add(key)
            result.append(canonical)
    return result


def _cl_plugin_key(value: Any) -> str:
    from .containers_leveled import plugin_key

    return plugin_key(str(value or ""))


def _add_package_to_npc_subrecords(
    subrecords: list[tuple[bytes, bytes]],
    package_raw: int,
    *,
    slot_map: dict[int, int] | None = None,
) -> tuple[list[tuple[bytes, bytes]], list[int], list[int]]:
    """Return updated NPC subrecords, existing PKID ids, and preserved list."""
    from .npcs import NPC_SUBRECORD_ORDER, UNKNOWN_SUBRECORD_RANK

    rank_map = {signature: index for index, signature in enumerate(NPC_SUBRECORD_ORDER)}
    updated: list[tuple[bytes, bytes]] = []
    existing: list[int] = []
    for signature, payload in subrecords:
        if signature == b"PKID" and len(payload) == 4:
            raw = int.from_bytes(payload, "little")
            existing.append(raw)
            if slot_map and ((raw >> 24) & 0xFF) in slot_map:
                high = slot_map[(raw >> 24) & 0xFF]
                raw = (high << 24) | (raw & 0xFFFFFF)
            updated.append((signature, struct.pack("<I", raw)))
        else:
            updated.append((signature, payload))
    preserved = list(existing)
    if package_raw in [int.from_bytes(payload, "little") for sig, payload in updated if sig == b"PKID"]:
        return updated, existing, preserved
    insert_at = None
    for index, (signature, _payload) in enumerate(updated):
        sig_text = signature.decode("ascii", "replace").upper()
        rank = rank_map.get(sig_text, UNKNOWN_SUBRECORD_RANK)
        if sig_text == "PKID":
            insert_at = index + 1
        elif insert_at is None and rank > rank_map["PKID"]:
            insert_at = index
            break
    if insert_at is None:
        insert_at = len(updated)
    updated.insert(insert_at, (b"PKID", struct.pack("<I", package_raw & 0xFFFFFFFF)))
    return updated, existing, preserved


def _patch_npcs_in_draft(
    draft: bytes,
    *,
    target_name: str,
    target_path: Path,
    npc_canonicals: list[dict[str, Any]],
    resolver: _AuthoringResolver,
    package_raw: int,
    slot_map: dict[int, int] | None = None,
) -> tuple[bytes, list[dict[str, Any]], list[dict[str, Any]]]:
    if not npc_canonicals:
        return draft, [], []
    parsed = _records.parse_plugin_bytes(draft, name=target_name)
    records = list(_records._iter_records(parsed.children))
    by_raw: dict[int, list[_records.RawRecord]] = {}
    for record in records:
        by_raw.setdefault(record.form_id, []).append(record)
    link_reports: list[dict[str, Any]] = []
    expectations: list[dict[str, Any]] = []
    seen_npc_raw: set[int] = set()
    for canonical in npc_canonicals:
        npc_raw = int(resolver.encode(canonical)) & 0xFFFFFFFF
        if npc_raw in seen_npc_raw:
            continue
        seen_npc_raw.add(npc_raw)
        candidates = [
            record
            for record in by_raw.get(npc_raw, [])
            if record.signature == b"NPC_"
        ]
        if len(candidates) != 1:
            raise _err(
                f"NPC reference does not resolve to one local NPC_ record at {hex32(npc_raw)}.",
                "reference_not_found",
                formId=hex32(npc_raw),
                plugin=target_name,
            )
        npc_record = candidates[0]
        subrecords = _records._record_subrecords(npc_record)
        updated, existing, preserved = _add_package_to_npc_subrecords(
            subrecords, package_raw, slot_map=slot_map
        )
        if updated != subrecords:
            npc_record.data = _new_records._build_record_payload(updated)
            npc_record.flags = int(npc_record.flags) & ~COMPRESSED_FLAG
        editor_id = _records._record_editor_id(npc_record)
        new_pkids = [
            int.from_bytes(payload, "little")
            for signature, payload in updated
            if signature == b"PKID" and len(payload) == 4
        ]
        link_reports.append(
            {
                "npcFormId": hex32(npc_raw),
                "rawFormId": npc_raw,
                "editorId": editor_id,
                "packageFormId": hex32(package_raw),
                "alreadyLinked": package_raw in existing,
                "existingPackages": [hex32(item) for item in existing],
                "pkidFormIds": [hex32(item) for item in new_pkids],
                "pkidCount": len(new_pkids),
                "added": updated != subrecords,
            }
        )
        expectations.append(
            {
                "npcRawFormId": npc_raw,
                "editorId": editor_id,
                "packageRawFormId": package_raw,
                "preservedPackages": preserved,
            }
        )
    return parsed.to_bytes(), link_reports, expectations


def create_package(
    target: str | Path,
    *,
    template: Any = None,
    template_plugin: str | Path | None = None,
    editor_id: str | None = None,
    form_id: str | int | None = None,
    symbol: str | None = None,
    package_type: Any = None,
    is_template: bool | None = None,
    flags: Any = None,
    package_flags: Any = None,
    interrupt_override: Any = None,
    preferred_speed: Any = None,
    interrupt_flags: Any = None,
    schedule: Any = None,
    month: Any = None,
    day_of_week: Any = None,
    date: Any = None,
    hour: Any = None,
    minute: Any = None,
    duration: Any = None,
    conditions: Any = None,
    locations: Any = None,
    targets: Any = None,
    data_inputs: Any = None,
    procedures: Any = None,
    procedure_data: Any = None,
    owner_quest: Any = None,
    xnam: Any = None,
    package_version: Any = None,
    template_package: Any = None,
    on_begin: Any = None,
    on_end: Any = None,
    on_change: Any = None,
    link_npc: Any = None,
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
    """Create and stage or apply a new PACK AI package record.

    The package can be built from raw fields or cloned from an existing PACK
    template record. It supports schedules, public data inputs (locations,
    targets, Bool/Float/Int/ObjectList/Topic values), procedure trees,
    conditions, event blocks, package-template flags, symbolic references,
    automatic masters, and linking to NPC records in the same plan. The default
    returns a pending plan preview; apply=True applies the plan once.
    """
    _validate_apply_flags(apply, force, allow_official_master, PackageAuthoringError)
    lookup = resolve_form_id or lookup_record
    if isinstance(link_npc, bool):
        raise _err("link_npc must be a reference, symbol, or list of them.", "invalid_reference")
    with EDIT_LOCK:
        target_path = resolve_target_path(target, workspace=workspace)
        if target_path.suffix.lower() not in PLUGIN_SUFFIXES:
            raise _err(
                f"Target must be an .esp, .esm, or .esl plugin: {target_path}",
                "invalid_plugin_extension",
                targetPath=str(target_path),
            )
        if target_path.name.lower() in OFFICIAL_MASTERS and not allow_official_master:
            raise _err(
                f"Refusing to edit an official master plugin: {target_path.name}. "
                "Pass allow_official_master=True only when you intentionally want this edit.",
                "official_master",
                targetPath=str(target_path),
            )
        if not target_path.is_file():
            raise _err(
                f"Target plugin not found: {target_path}",
                "plugin_not_found",
                targetPath=str(target_path),
            )
        target_name = target_path.name
        existing_plan: dict[str, Any] | None = None
        if plan_id is not None:
            existing_plan = load_pending_plan(
                plan_id, target_path=target_path, home=home, workspace=workspace
            )
            base_bytes = read_draft(existing_plan)
            symbolic_refs = copy.deepcopy(
                list(existing_plan.get("symbolicReferences") or [])
            )
        else:
            base_bytes = target_path.read_bytes()
            symbolic_refs = []
        if not base_bytes:
            raise _err(
                f"Target plugin is empty: {target_path}",
                "invalid_plugin",
                targetPath=str(target_path),
            )
        try:
            base_plugin = _records.parse_plugin_bytes(base_bytes, name=target_name)
        except EditingError as exc:
            raise _err(
                f"Target plugin could not be parsed: {target_name}",
                "invalid_plugin",
                targetPath=str(target_path),
                detail=getattr(exc, "message", str(exc)),
            ) from exc
        base_masters = list(base_plugin.masters)
        resolver = _AuthoringResolver(
            draft_bytes=base_bytes,
            target_name=target_name,
            base_masters=base_masters,
            symbolic_refs=symbolic_refs,
            lookup=lookup,
            error_cls=PackageAuthoringError,
        )
        template_info: dict[str, Any] | None = None
        template_model: dict[str, Any] | None = None
        template_source: dict[str, Any] | None = None
        template_brief: dict[str, Any] | None = None
        if template is not None:
            template_info = _new_records._load_template(
                template,
                template_plugin,
                target_name=target_name,
                target_path=target_path,
                base_bytes=base_bytes,
                base_plugin=base_plugin,
                workspace=workspace,
                lookup_record=lookup_record or resolve_form_id,
            )
            if template_info["record"].signature != b"PACK":
                source_sig = template_info["record"].signature.decode("ascii", "replace")
                raise _err(
                    f"Package template {template!r} resolves to {source_sig}, expected PACK.",
                    "invalid_template_signature",
                    template=template,
                    signature=source_sig,
                    expected=["PACK"],
                )
            template_subs = list(template_info["subrecords"])
            template_model = _parse_pack_model(
                template_subs,
                list(template_info["sourcePlugin"].masters),
                template_info["sourceName"],
            )
            origin, object_id = _records._record_origin(
                template_info["record"].form_id,
                list(template_info["sourcePlugin"].masters),
                template_info["sourceName"],
            )
            template_source = {"origin": origin, "object_id": object_id}
            template_brief = _new_records._read_template_brief(template_info)

        try:
            model = _build_package_model(
                template_model=template_model,
                editor_id=editor_id,
                base_bytes=base_bytes,
                base_masters=base_masters,
                target_name=target_name,
                resolver=resolver,
                package_type=package_type,
                is_template=is_template,
                flags=flags,
                package_flags=package_flags,
                interrupt_override=interrupt_override,
                preferred_speed=preferred_speed,
                interrupt_flags=interrupt_flags,
                schedule=schedule,
                month=month,
                day_of_week=day_of_week,
                date=date,
                hour=hour,
                minute=minute,
                duration=duration,
                conditions=conditions,
                locations=locations,
                targets=targets,
                data_inputs=data_inputs,
                procedures=procedures,
                procedure_data=procedure_data,
                owner_quest=owner_quest,
                xnam=xnam,
                package_version=package_version,
                template_package=template_package,
                template_source=template_source,
                on_begin=on_begin,
                on_end=on_end,
                on_change=on_change,
                is_create=True,
            )
            npc_canonicals = _resolve_local_npc_list(resolver, link_npc)
            extra_masters: list[str] = []
            if masters is not None:
                if not isinstance(masters, (list, tuple)):
                    raise _err("masters must be a list of master plugin names.", "invalid_masters")
                for index, name in enumerate(masters):
                    if not isinstance(name, str) or not name.strip() or "\x00" in name:
                        raise _err(
                            f"Master name at index {index} is not a valid plugin file name.",
                            "invalid_masters",
                        )
                    clean = name.strip()
                    if clean.casefold() == target_name.casefold():
                        raise _err(
                            f"Plugin cannot list itself as a master: {clean}",
                            "invalid_masters",
                            master=clean,
                        )
                    if _records._master_index(base_masters, clean) is None and all(
                        item.casefold() != clean.casefold() for item in extra_masters
                    ):
                        extra_masters.append(clean)
            resolver.finalize()
            for extra in extra_masters:
                if _records._master_index(resolver.final_masters, extra) is None:
                    resolver.final_masters.append(extra)
                    resolver.added_masters.append(extra)
            raw_subrecords = _serialize_pack_model(model, resolver)
            final_subrecords = [
                {"sig": signature.decode("ascii"), "payload": {"hex": payload.hex()}}
                for signature, payload in raw_subrecords
            ]
        except PackageAuthoringError:
            raise
        except EditingError as exc:
            raise _err(exc.message, getattr(exc, "code", "invalid_package"), **getattr(exc, "details", {})) from exc

        added_masters = list(resolver.final_masters[len(base_masters):])
        try:
            create_result = _new_records.create_record(
                target_path,
                signature=PACK_SIGNATURE,
                editor_id=editor_id if editor_id is not None else model.get("editorId"),
                form_id=form_id,
                template=None,
                subrecords=final_subrecords,
                symbol=symbol,
                masters=added_masters if added_masters else None,
                plan_id=plan_id,
                apply=False,
                force=force,
                allow_official_master=allow_official_master,
                home=home,
                workspace=workspace,
                resolve_form_id=resolve_form_id,
                lookup_record=lookup_record,
            )
        except EditingError as exc:
            code = getattr(exc, "code", "invalid_package")
            details = getattr(exc, "details", {})
            raise _err(exc.message, code, **details) from exc
        stored_plan_id = create_result.get("planId")
        if not stored_plan_id:
            raise _err("Package creation did not produce a pending plan.", "package_create_failed")
        raw_form_id = int(create_result.get("rawFormId") or 0)
        final_masters = list(create_result.get("mastersAfter") or resolver.final_masters)
        if final_masters != resolver.final_masters:
            # The resolver encoded with resolver.final_masters; create_record should match.
            resolver.final_masters = list(final_masters)
        editor_text = create_result.get("editorId") or model.get("editorId")
        report = _package_report(
            model,
            resolver,
            raw_form_id=raw_form_id,
            editor_id=editor_text,
            symbol=create_result.get("symbol"),
            template_brief=template_brief,
        )
        report["action"] = "package_create"
        report["source"] = "template" if template_info is not None else "raw"
        report["template"] = copy.deepcopy(template_brief)
        report["addedMasters"] = added_masters
        report["mastersBefore"] = base_masters
        report["mastersAfter"] = final_masters

        plan_obj = load_plan(stored_plan_id, home=home)
        draft = read_draft(plan_obj)
        slot_map: dict[int, int] | None = None
        if len(final_masters) != len(base_masters):
            if len(base_masters) < len(final_masters):
                slot_map = {len(base_masters): len(final_masters)}
        draft, link_reports, link_expectations = _patch_npcs_in_draft(
            draft,
            target_name=target_name,
            target_path=target_path,
            npc_canonicals=npc_canonicals,
            resolver=resolver,
            package_raw=raw_form_id,
            slot_map=slot_map,
        )
        verification = _verify_package_draft(
            draft,
            target_name=target_name,
            raw_form_id=raw_form_id,
            expected_subrecords=raw_subrecords,
            expected_masters=final_masters,
            expected_editor_id=editor_text,
            expected_model=model,
            npc_link_expectations=link_expectations,
        )
        report["verification"] = verification
        report["npcLinks"] = link_reports
        report["linkedNpcs"] = link_reports
        metadata = dict(plan_obj.get("metadata") or {})
        metadata["packageCreate"] = report
        if link_reports:
            metadata["packageLink"] = {"action": "package_link", "links": link_reports, "packageFormId": hex32(raw_form_id)}

        preview = dict(plan_obj.get("preview") or {})
        def decorate(preview_dict: dict[str, Any], combined: dict[str, Any]) -> None:
            report["validation"] = combined
            preview_dict["package"] = report
            preview_dict["packageCreate"] = report
            preview_dict["verification"] = verification
            if link_reports:
                preview_dict["packageLink"] = {"links": link_reports}
            original_summary = str(preview_dict.get("summary") or "")
            additions = [
                f"Create PACK {hex32(raw_form_id)}"
                + (f" ({editor_text})" if editor_text else "")
                + f" type={report['packageTypeName']} inputs={report['dataInputCount']}"
                + f" conditions={report['conditionCount']} procedures={len(report['procedures'])}"
                + " verified with bethkit"
            ]
            if link_reports:
                additions.append(
                    "link NPC "
                    + ", ".join(
                        f"{item['npcFormId']} ({item['editorId']})" if item.get("editorId") else item["npcFormId"]
                        for item in link_reports
                    )
                )
            preview_dict["summary"] = (
                f"{original_summary} {'; '.join(additions)}.".strip()
            )
            preview_dict["validation"] = combined

        if link_reports:
            operations = list(plan_obj.get("operations") or [])
            operations.append(
                {
                    "op": "package_link",
                    "packageFormId": hex32(raw_form_id),
                    "packageRawFormId": raw_form_id,
                    "links": link_reports,
                }
            )
            result = append_plan_step(
                stored_plan_id,
                target_path=target_path,
                draft_bytes=draft,
                operations=operations,
                masters=final_masters,
                form_id_allocations=list(plan_obj.get("formIdAllocations") or []),
                symbolic_references=list(plan_obj.get("symbolicReferences") or []),
                metadata=metadata,
                preview_update=decorate,
                home=home,
                workspace=workspace,
                apply=False,
                force=force,
            )
        else:
            base_preview = dict(preview)
            base_validation = dict(plan_obj.get("validation") or {})
            combined_validation = validation_result(
                list(base_validation.get("findings") or [])
            )
            decorate(base_preview, combined_validation)
            result = update_plan(
                stored_plan_id,
                preview=base_preview,
                validation=combined_validation,
                metadata=metadata,
                home=home,
            )
        if apply:
            try:
                applied = apply_plan(
                    stored_plan_id,
                    home=home,
                    workspace=workspace,
                    force=force,
                )
            except EditingError as exc:
                raise _err(exc.message, getattr(exc, "code", "invalid_package"), **getattr(exc, "details", {})) from exc
            final = dict(applied)
            final["preview"] = result.get("preview", base_preview if not link_reports else {})
            final["validation"] = final.get("validation") or result.get("validation")
            final["metadata"] = metadata
        else:
            final = dict(result)
        final.update(
            {
                "action": "package_create",
                "targetPath": str(target_path),
                "plugin": target_name,
                "signature": PACK_SIGNATURE,
                "formId": hex32(raw_form_id),
                "rawFormId": raw_form_id,
                "objectId": hex24(raw_form_id & 0xFFFFFF),
                "editorId": editor_text,
                "symbol": create_result.get("symbol"),
                "source": report["source"],
                "record": {
                    "signature": PACK_SIGNATURE,
                    "formId": hex32(raw_form_id),
                    "rawFormId": raw_form_id,
                    "objectId": hex24(raw_form_id & 0xFFFFFF),
                    "editorId": editor_text,
                    "symbol": create_result.get("symbol"),
                    "source": report["source"],
                    "template": copy.deepcopy(template_brief),
                },
                "package": report,
                "packageCreate": report,
                "verification": verification,
                "npcLinks": link_reports,
                "linkedNpcs": link_reports,
                "template": copy.deepcopy(template_brief),
                "addedMasters": added_masters,
                "mastersBefore": base_masters,
                "mastersAfter": final_masters,
                "formIdAllocations": final.get(
                    "formIdAllocations", plan_obj.get("formIdAllocations")
                ),
                "symbolicReferences": final.get(
                    "symbolicReferences", plan_obj.get("symbolicReferences")
                ),
                "preview": final.get("preview") or result.get("preview"),
            }
        )
        return final


def edit_package(
    target: str | Path,
    record: Any,
    *,
    package_type: Any = None,
    is_template: bool | None = None,
    flags: Any = None,
    package_flags: Any = None,
    interrupt_override: Any = None,
    preferred_speed: Any = None,
    interrupt_flags: Any = None,
    schedule: Any = None,
    month: Any = None,
    day_of_week: Any = None,
    date: Any = None,
    hour: Any = None,
    minute: Any = None,
    duration: Any = None,
    conditions: Any = None,
    locations: Any = None,
    targets: Any = None,
    data_inputs: Any = None,
    procedures: Any = None,
    procedure_data: Any = None,
    owner_quest: Any = None,
    xnam: Any = None,
    package_version: Any = None,
    template_package: Any = None,
    on_begin: Any = None,
    on_end: Any = None,
    on_change: Any = None,
    link_npc: Any = None,
    plan_id: str | None = None,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    resolve_form_id: Callable[[Any], Any] | None = None,
    lookup_record: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Edit an existing PACK package and preview it by default.

    Every reference is resolved and validated before a plan is staged. Invalid
    schedule, location, target, condition, procedure, or NPC link data raises a
    structured error without changing the target or creating a plan.
    """
    return _edit_package_impl(
        target,
        record,
        action="package_edit",
        package_type=package_type,
        is_template=is_template,
        flags=flags,
        package_flags=package_flags,
        interrupt_override=interrupt_override,
        preferred_speed=preferred_speed,
        interrupt_flags=interrupt_flags,
        schedule=schedule,
        month=month,
        day_of_week=day_of_week,
        date=date,
        hour=hour,
        minute=minute,
        duration=duration,
        conditions=conditions,
        locations=locations,
        targets=targets,
        data_inputs=data_inputs,
        procedures=procedures,
        procedure_data=procedure_data,
        owner_quest=owner_quest,
        xnam=xnam,
        package_version=package_version,
        template_package=template_package,
        on_begin=on_begin,
        on_end=on_end,
        on_change=on_change,
        link_npc=link_npc,
        plan_id=plan_id,
        apply=apply,
        force=force,
        allow_official_master=allow_official_master,
        home=home,
        workspace=workspace,
        resolve_form_id=resolve_form_id,
        lookup_record=lookup_record,
    )


def _edit_package_impl(
    target: str | Path,
    record: Any,
    *,
    action: str,
    package_type: Any,
    is_template: bool | None,
    flags: Any,
    package_flags: Any,
    interrupt_override: Any,
    preferred_speed: Any,
    interrupt_flags: Any,
    schedule: Any,
    month: Any,
    day_of_week: Any,
    date: Any,
    hour: Any,
    minute: Any,
    duration: Any,
    conditions: Any,
    locations: Any,
    targets: Any,
    data_inputs: Any,
    procedures: Any,
    procedure_data: Any,
    owner_quest: Any,
    xnam: Any,
    package_version: Any,
    template_package: Any,
    on_begin: Any,
    on_end: Any,
    on_change: Any,
    link_npc: Any,
    plan_id: str | None,
    apply: bool,
    force: bool,
    allow_official_master: bool,
    home: str | Path | None,
    workspace: str | Path | None,
    resolve_form_id: Callable[[Any], Any] | None,
    lookup_record: Callable[[Any], Any] | None,
) -> dict[str, Any]:
    _validate_apply_flags(apply, force, allow_official_master, PackageAuthoringError)
    any_edit = any(
        value is not None
        for value in (
            package_type,
            is_template,
            flags,
            package_flags,
            interrupt_override,
            preferred_speed,
            interrupt_flags,
            schedule,
            month,
            day_of_week,
            date,
            hour,
            minute,
            duration,
            conditions,
            locations,
            targets,
            data_inputs,
            procedures,
            procedure_data,
            owner_quest,
            xnam,
            package_version,
            template_package,
            on_begin,
            on_end,
            on_change,
            link_npc,
        )
    )
    if not any_edit:
        raise _err("No package edits were requested.", "invalid_edit")
    lookup = resolve_form_id or lookup_record
    spec = _target_spec_for_edit(
        target,
        record,
        expected_signatures=(PACK_SIGNATURE,),
        plan_id=plan_id,
        allow_official_master=allow_official_master,
        home=home,
        workspace=workspace,
        error_cls=PackageAuthoringError,
    )
    target_path = spec["target_path"]
    target_name = spec["target_name"]
    base_masters = spec["base_masters"]
    old_raw_form_id = int(spec["raw_form_id"])
    current_bytes = spec["current_bytes"]
    current_subrecords = list(spec["subrecords"])
    resolver = _AuthoringResolver(
        draft_bytes=current_bytes,
        target_name=target_name,
        base_masters=base_masters,
        symbolic_refs=spec["symbolic_refs"],
        lookup=lookup,
        error_cls=PackageAuthoringError,
    )
    before_model = _parse_pack_model(current_subrecords, base_masters, target_name)
    _register_model_origins(before_model, resolver)
    try:
        after_model = _build_package_model(
            template_model=before_model,
            editor_id=None,
            base_bytes=current_bytes,
            base_masters=base_masters,
            target_name=target_name,
            resolver=resolver,
            package_type=package_type,
            is_template=is_template,
            flags=flags,
            package_flags=package_flags,
            interrupt_override=interrupt_override,
            preferred_speed=preferred_speed,
            interrupt_flags=interrupt_flags,
            schedule=schedule,
            month=month,
            day_of_week=day_of_week,
            date=date,
            hour=hour,
            minute=minute,
            duration=duration,
            conditions=conditions,
            locations=locations,
            targets=targets,
            data_inputs=data_inputs,
            procedures=procedures,
            procedure_data=procedure_data,
            owner_quest=owner_quest,
            xnam=xnam,
            package_version=package_version,
            template_package=template_package,
            template_source=None,
            on_begin=on_begin,
            on_end=on_end,
            on_change=on_change,
            is_create=False,
        )
        npc_canonicals = _resolve_local_npc_list(resolver, link_npc)
        resolver.finalize()
        final_subrecords = _serialize_pack_model(after_model, resolver)
    except PackageAuthoringError:
        raise
    except EditingError as exc:
        raise _err(exc.message, getattr(exc, "code", "invalid_package"), **getattr(exc, "details", {})) from exc

    final_masters = list(resolver.final_masters)
    added_masters = list(resolver.added_masters)
    old_self = len(base_masters)
    new_self = len(final_masters)
    base_plugin = _records.parse_plugin_bytes(current_bytes, name=target_name)
    records = list(_records._iter_records(base_plugin.children))
    target_record = next(
        (
            item
            for item in records
            if item.form_id == old_raw_form_id and item.signature == b"PACK"
        ),
        None,
    )
    if target_record is None:
        raise _err(
            f"PACK record {record!r} is missing from the staged plugin.",
            "record_not_found",
            formId=hex32(old_raw_form_id),
        )
    remapped: list[dict[str, Any]] = []
    if added_masters:
        remapped = _remap_for_package_edit(
            base_plugin,
            target_record=target_record,
            old_self=old_self,
            new_self=new_self,
            target_name=target_name,
            target_bytes=current_bytes,
        )
        _records._set_masters(base_plugin, final_masters)
    target_record.data = _new_records._build_record_payload(final_subrecords)
    target_record.flags = int(target_record.flags) & ~COMPRESSED_FLAG
    _records._set_num_records(base_plugin)
    final_raw_form_id = int(target_record.form_id)
    final_draft = base_plugin.to_bytes()

    slot_map: dict[int, int] | None = None
    if old_self != new_self:
        slot_map = {old_self: new_self}
    final_draft, link_reports, link_expectations = _patch_npcs_in_draft(
        final_draft,
        target_name=target_name,
        target_path=target_path,
        npc_canonicals=npc_canonicals,
        resolver=resolver,
        package_raw=final_raw_form_id,
        slot_map=slot_map,
    )
    # Re-serializing with the resolved final masters should give the expected raw subrecords.
    expected_subrecords = final_subrecords
    verification = _verify_package_draft(
        final_draft,
        target_name=target_name,
        raw_form_id=final_raw_form_id,
        expected_subrecords=expected_subrecords,
        expected_masters=final_masters,
        expected_editor_id=after_model.get("editorId"),
        expected_model=after_model,
        npc_link_expectations=link_expectations,
    )
    final_subrecords_read, final_identity = _read_pack_record(
        final_draft, target_name, final_raw_form_id
    )
    schema_decoded, schema_error, schema_warnings, schema_findings = _schema_findings_for(
        final_draft, target_name, final_raw_form_id, final_identity
    )
    changes = _package_changes(before_model, after_model, link_reports)
    report = _package_report(
        after_model,
        resolver,
        raw_form_id=final_raw_form_id,
        editor_id=final_identity.get("editorId"),
        symbol=None,
        template_brief=None,
    )
    report["action"] = action
    report["targetPath"] = str(target_path)
    report["plugin"] = target_name
    report["record"] = final_identity
    report["changes"] = changes
    report["verification"] = verification
    report["npcLinks"] = link_reports
    report["linkedNpcs"] = link_reports
    report["addedMasters"] = added_masters
    report["mastersBefore"] = base_masters
    report["mastersAfter"] = final_masters
    report["remappedSelfRecords"] = remapped
    report["schemaDecoded"] = schema_decoded
    report["schemaError"] = schema_error
    report["schemaWarnings"] = schema_warnings
    report["schemaFindings"] = schema_findings
    report["changed"] = bool(changes) or link_reports != []
    report["summaryText"] = (
        f"{'Edit' if action == 'package_edit' else 'Link'} PACK {hex32(final_raw_form_id)}"
        + (f" ({final_identity.get('editorId')})" if final_identity.get("editorId") else "")
        + (f": {'; '.join(changes)}" if changes else "")
        + (
            f"; linked NPCs: "
            + ", ".join(item["npcFormId"] for item in link_reports)
            if link_reports
            else ""
        )
        + "."
    )
    preview_key = "packageEdit" if action == "package_edit" else "packageLink"
    metadata = copy.deepcopy(dict(spec["metadata"] or {}))
    metadata[preview_key] = report
    operation_entry = {
        "op": action,
        "signature": PACK_SIGNATURE,
        "formId": hex32(final_raw_form_id),
        "rawFormId": final_raw_form_id,
        "origin": target_name,
        "editorId": final_identity.get("editorId"),
        "changes": changes,
        "summary": report["summaryText"],
    }
    result = _stage_package_plan(
        spec=spec,
        target_path=target_path,
        target_name=target_name,
        final_draft=final_draft,
        final_masters=final_masters,
        base_masters=base_masters,
        added_masters=added_masters,
        remapped=remapped,
        prior_operations=list(spec["prior_operations"]),
        allocations=list(spec["allocations"]),
        symbolic_refs=list(spec["symbolic_refs"]),
        usage_list=list(resolver.usage_list),
        metadata=metadata,
        report=report,
        preview_key=preview_key,
        operation_entry=operation_entry,
        schema_findings=schema_findings,
        schema_warnings=schema_warnings,
        schema_decoded=schema_decoded,
        schema_error=schema_error,
        apply=apply,
        force=force,
        home=home,
        workspace=workspace,
    )
    result = dict(result)
    result.update(
        {
            "action": action,
            "targetPath": str(target_path),
            "plugin": target_name,
            "record": final_identity,
            "signature": PACK_SIGNATURE,
            "formId": hex32(final_raw_form_id),
            "rawFormId": final_raw_form_id,
            "editorId": final_identity.get("editorId"),
            "package": report,
            preview_key: report,
            "verification": verification,
            "npcLinks": link_reports,
            "linkedNpcs": link_reports,
            "changes": changes,
            "mastersBefore": base_masters,
            "mastersAfter": final_masters,
            "addedMasters": added_masters,
            "remappedSelfRecords": remapped,
            "schemaDecoded": schema_decoded,
            "schemaError": schema_error,
            "schemaWarnings": schema_warnings,
            "schemaFindings": schema_findings,
        }
    )
    return result


def link_package(
    target: str | Path,
    package: Any,
    npc: Any,
    *,
    plan_id: str | None = None,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    resolve_form_id: Callable[[Any], Any] | None = None,
    lookup_record: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Link an existing PACK package into one or more NPC PKID lists."""
    if npc is None:
        raise _err("link_package requires an NPC reference or symbol.", "invalid_reference")
    return _edit_package_impl(
        target,
        package,
        action="package_link",
        package_type=None,
        is_template=None,
        flags=None,
        package_flags=None,
        interrupt_override=None,
        preferred_speed=None,
        interrupt_flags=None,
        schedule=None,
        month=None,
        day_of_week=None,
        date=None,
        hour=None,
        minute=None,
        duration=None,
        conditions=None,
        locations=None,
        targets=None,
        data_inputs=None,
        procedures=None,
        procedure_data=None,
        owner_quest=None,
        xnam=None,
        package_version=None,
        template_package=None,
        on_begin=None,
        on_end=None,
        on_change=None,
        link_npc=npc,
        plan_id=plan_id,
        apply=apply,
        force=force,
        allow_official_master=allow_official_master,
        home=home,
        workspace=workspace,
        resolve_form_id=resolve_form_id,
        lookup_record=lookup_record,
    )


def _remap_for_package_edit(
    plugin: _records.ParsedPlugin,
    *,
    target_record: _records.RawRecord,
    old_self: int,
    new_self: int,
    target_name: str,
    target_bytes: bytes,
) -> list[dict[str, Any]]:
    """Move target records and groups to a new self slot, excluding the edited PACK."""
    if old_self == new_self:
        return []
    self_records = [
        record
        for record in _records._iter_records(plugin.children)
        if ((record.form_id >> 24) & 0xFF) == old_self
    ]
    other_records = [record for record in self_records if record is not target_record]
    wanted = {(record.signature, record.form_id) for record in other_records}
    schema_map = _records._schema_formids_for_records(
        target_bytes, name=target_name, wanted=wanted
    )
    for record in other_records:
        key = (record.signature, record.form_id)
        if _records._record_may_reference_slot(
            record, old_self, schema_formids=schema_map.get(key)
        ):
            raise _err(
                "Cannot add a master: an existing target record may contain a FormID "
                "reference to the plugin's own slot. The rewrite cannot remap payload "
                "FormIDs safely.",
                "incompatible_masters",
                reason="target_self_reference",
                target=target_name,
                signature=record.signature.decode("ascii", "replace"),
                formId=hex32(record.form_id),
                oldSelfSlot=old_self,
                newSelfSlot=new_self,
            )
    remapped: list[dict[str, Any]] = []
    for record in _records._iter_records(plugin.children):
        high = (record.form_id >> 24) & 0xFF
        if high == old_self:
            old_id = record.form_id
            record.form_id = (new_self << 24) | (record.form_id & 0xFFFFFF)
            remapped.append(
                {
                    "signature": record.signature.decode("ascii", "replace"),
                    "from": hex32(old_id),
                    "to": hex32(record.form_id),
                }
            )
    for group in _records._iter_groups(plugin.children):
        if group.group_type not in _records.FORMID_GROUP_TYPES:
            continue
        value = int.from_bytes(group.label, "little")
        if ((value >> 24) & 0xFF) == old_self:
            group.label = (
                (new_self << 24) | (value & 0xFFFFFF)
            ).to_bytes(4, "little")
    return remapped


def _read_pack_record(
    data: bytes, target_name: str, raw_form_id: int
) -> tuple[list[tuple[bytes, bytes]], dict[str, Any]]:
    plugin = _field_edit._open_plugin(data, target_name)
    try:
        record = plugin.find_record(raw_form_id)
        if record is None:
            raise _err(
                f"PACK record {hex32(raw_form_id)} is missing from the staged plugin.",
                "record_not_found",
                formId=hex32(raw_form_id),
            )
        subrecords = [
            (bytes(record.subrecord_at(index).signature), bytes(record.subrecord_at(index).raw_bytes))
            for index in range(int(record.subrecord_count()))
        ]
        identity = _field_edit._record_summary(record, target_name)
        return subrecords, identity
    finally:
        try:
            plugin.close()
        except Exception:
            pass


def _package_changes(
    before: dict[str, Any],
    after: dict[str, Any],
    link_reports: list[dict[str, Any]],
) -> list[str]:
    changes: list[str] = []
    if before["pkdt"] != after["pkdt"]:
        changes.append(
            f"packData type {before['pkdt']['type']} -> {after['pkdt']['type']}, flags {before['pkdt']['flags']} -> {after['pkdt']['flags']}"
        )
    if before["psdt"] != after["psdt"]:
        changes.append("schedule")
    if [item["raw"] for item in before["conditions"]] != [
        item["raw"] for item in after["conditions"]
    ]:
        changes.append(
            f"conditions {len(before['conditions'])} -> {len(after['conditions'])}"
        )
    if _data_input_signature(before) != _data_input_signature(after):
        changes.append(
            f"data inputs {len(before['dataInputs'])} -> {len(after['dataInputs'])}"
        )
    if before["procedureTree"] != after["procedureTree"]:
        changes.append("procedures")
    if before["procedureData"] != after["procedureData"]:
        changes.append("procedure data")
    if before["pkcu"].get("template") != after["pkcu"].get("template"):
        changes.append("package template")
    if before["pkcu"].get("version") != after["pkcu"].get("version"):
        changes.append(f"version {before['pkcu'].get('version')} -> {after['pkcu'].get('version')}")
    if before.get("qnam") != after.get("qnam"):
        changes.append("owner quest")
    if before.get("xnam") != after.get("xnam"):
        changes.append(f"xnam {before.get('xnam')} -> {after.get('xnam')}")
    if before["events"] != after["events"]:
        changes.append("events")
    if link_reports:
        changes.append(
            "link NPC "
            + ", ".join(
                f"{item['npcFormId']} ({item.get('editorId')})"
                if item.get("editorId")
                else item["npcFormId"]
                for item in link_reports
            )
        )
    return changes


def _data_input_signature(model: dict[str, Any]) -> list[Any]:
    result = []
    for entry in model["dataInputs"]:
        clone = copy.deepcopy(entry)
        result.append(clone)
    return result


def _stage_package_plan(
    *,
    spec: dict[str, Any],
    target_path: Path,
    target_name: str,
    final_draft: bytes,
    final_masters: list[str],
    base_masters: list[str],
    added_masters: list[str],
    remapped: list[dict[str, Any]],
    prior_operations: list[Any],
    allocations: list[Any],
    symbolic_refs: list[Any],
    usage_list: list[dict[str, Any]],
    metadata: dict[str, Any],
    report: dict[str, Any],
    preview_key: str,
    operation_entry: dict[str, Any],
    schema_findings: list[dict[str, Any]],
    schema_warnings: list[str],
    schema_decoded: bool,
    schema_error: str | None,
    apply: bool,
    force: bool,
    home: str | Path | None,
    workspace: str | Path | None,
) -> dict[str, Any]:
    _field_edit._append_symbol_references(symbolic_refs, usage_list, kind=preview_key)
    metadata = dict(metadata)
    metadata[preview_key] = report
    report["schemaDecoded"] = schema_decoded
    report["schemaError"] = schema_error
    report["schemaWarnings"] = schema_warnings
    report["schemaFindings"] = schema_findings

    def decorate(preview: dict[str, Any], combined: dict[str, Any]) -> None:
        report["validation"] = combined
        preview[preview_key] = report
        preview["package"] = report
        preview["verification"] = report.get("verification")
        preview["validation"] = combined
        original_summary = str(preview.get("summary") or "")
        preview["summary"] = f"{original_summary} {report['summaryText']}".strip()

    existing_plan = spec["existing_plan"]
    if existing_plan is not None:
        plan_identifier = str(existing_plan["planId"])
        combined_operations = list(prior_operations) + [operation_entry]
        result = append_plan_step(
            plan_identifier,
            target_path=target_path,
            draft_bytes=final_draft,
            operations=combined_operations,
            masters=final_masters,
            form_id_allocations=allocations,
            symbolic_references=symbolic_refs,
            metadata=metadata,
            extra_findings=schema_findings,
            preview_update=decorate,
            home=home,
            workspace=workspace,
            apply=apply,
            force=force,
        )
        if apply:
            result = dict(result)
            result["validation"] = dict(report.get("validation") or result.get("validation") or {})
    else:
        plan = create_plan(
            target_path,
            draft_bytes=final_draft,
            operations=[operation_entry],
            masters=final_masters,
            form_id_allocations=allocations,
            symbolic_references=symbolic_refs,
            metadata=metadata,
            home=home,
            workspace=workspace,
        )
        plan_identifier = str(plan["planId"])
        base_findings = list((plan.get("validation") or {}).get("findings") or [])
        combined_validation = validation_result(base_findings + schema_findings)
        preview = dict(plan.get("preview") or {})
        decorate(preview, combined_validation)
        updated = update_plan(
            plan_identifier,
            preview=preview,
            validation=combined_validation,
            metadata=metadata,
            home=home,
        )
        if apply:
            applied = apply_plan(
                plan_identifier,
                home=home,
                workspace=workspace,
                force=force,
            )
            try:
                update_plan(
                    plan_identifier,
                    validation=combined_validation,
                    metadata=metadata,
                    home=home,
                )
            except Exception:
                pass
            applied["validation"] = combined_validation
            result = applied
        else:
            result = updated
    result = dict(result)
    result.update(
        {
            "mastersBefore": list(base_masters),
            "mastersAfter": list(final_masters),
            "addedMasters": list(added_masters),
            "remappedSelfRecords": list(remapped),
            "formIdAllocations": copy.deepcopy(
                list(
                    result.get("formIdAllocations")
                    if result.get("formIdAllocations") is not None
                    else allocations
                )
            ),
            "symbolicReferences": copy.deepcopy(
                list(
                    result.get("symbolicReferences")
                    if result.get("symbolicReferences") is not None
                    else symbolic_refs
                )
            ),
            "schemaDecoded": schema_decoded,
            "schemaError": schema_error,
            "schemaWarnings": schema_warnings,
            "schemaFindings": schema_findings,
            preview_key: report,
        }
    )
    return result


__all__ = [
    "PackageAuthoringError",
    "create_package",
    "edit_package",
    "link_package",
    "package_create",
    "package_edit",
    "package_link",
]

package_create = create_package
package_edit = edit_package
package_link = link_package
