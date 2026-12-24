"""VMAD encoder and VMAD edit operations for scripts, aliases, and fragments.

The read-only decoder in ``skyrim_modding_mcp.vmad`` parses VMAD subrecord
bytes into a compact dictionary. This module adds a canonical encoder for that
dictionary and an editor built on top of it. The encoder checks that the
original bytes round-trip before any edit, so layouts that cannot be preserved
safely are refused instead of rewritten with lost data.
"""

from __future__ import annotations

import copy
import json
import math
import struct
import zlib
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from ..ids import hex32, parse_form_id
from ..vmad import (
    ARRAY_ELEMENT_TYPE_IDS,
    ARRAY_TYPE_IDS,
    FRAGMENT_PARSERS,
    FRAGMENT_SLOTS,
    PROPERTY_TYPE_NAMES,
    VmadError,
    format_vmad,
    parse_vmad,
)
from . import field_edit as _field_edit
from . import records as _records
from .errors import EditingError
from .paths import resolve_target_path
from .plugins import OFFICIAL_MASTERS
from .service import append_plan_step, apply_plan, create_plan, update_plan
from .validation import PLUGIN_SUFFIXES, validation_result

TYPE_IDS: dict[str, int] = {
    name: type_id for type_id, name in PROPERTY_TYPE_NAMES.items()
}
TYPE_ALIASES: dict[str, str] = {
    "none": "None",
    "null": "None",
    "object": "Object",
    "objectreference": "Object",
    "objectreferencearray": "ObjectArray",
    "string": "String",
    "int": "Int",
    "integer": "Int",
    "float": "Float",
    "bool": "Bool",
    "boolean": "Bool",
    "objectarray": "ObjectArray",
    "stringarray": "StringArray",
    "intarray": "IntArray",
    "integerarray": "IntArray",
    "floatarray": "FloatArray",
    "boolarray": "BoolArray",
    "booleanarray": "BoolArray",
}
for _type_name in PROPERTY_TYPE_NAMES.values():
    TYPE_ALIASES[_type_name.lower()] = _type_name

FLAG_KINDS: dict[int, str] = {bit: kind for bit, (_index, kind) in FRAGMENT_SLOTS.items()}
KIND_FLAGS: dict[str, int] = {kind: bit for bit, (_index, kind) in FRAGMENT_SLOTS.items()}
ALLOWED_FLAG_BITS: dict[str, int] = {
    "INFO": 0x3,
    "SCEN": 0x3,
    "PACK": 0x7,
}
FLAG_RECORD_TYPES = frozenset(ALLOWED_FLAG_BITS)
SUPPORTED_OPERATIONS = (
    "add_script",
    "remove_script",
    "set_property",
    "add_property",
    "remove_property",
    "add_alias",
    "set_alias",
    "remove_alias",
    "set_fragment_file",
    "add_fragment",
    "set_fragment",
    "remove_fragment",
)


class VmadEditError(EditingError):
    """Structured error for VMAD edit validation, encoding, or application."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_vmad_edit",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


def _error(message: str, code: str = "invalid_vmad_edit", **details: Any) -> VmadEditError:
    return VmadEditError(message, code=code, **details)


def _short_error(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    return text[:320] if text else type(exc).__name__


def _int_value(
    value: Any,
    *,
    label: str,
    minimum: int,
    maximum: int,
    code: str = "invalid_value",
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _error(
            f"{label} must be an integer, got {type(value).__name__}.",
            code,
            field=label,
        )
    if value < minimum or value > maximum:
        raise _error(
            f"{label} must be between {minimum} and {maximum}; got {value}.",
            code,
            field=label,
            value=value,
        )
    return int(value)


def _string_value(value: Any, *, label: str, allow_empty: bool = True) -> str:
    if not isinstance(value, str):
        raise _error(
            f"{label} must be a string, got {type(value).__name__}.",
            "invalid_value",
            field=label,
        )
    if "\x00" in value:
        raise _error(
            f"{label} must not contain a NUL character.",
            "invalid_value",
            field=label,
        )
    if not allow_empty and not value.strip():
        raise _error(f"{label} must not be empty.", "invalid_value", field=label)
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _error(
            f"{label} cannot be encoded as UTF-8: {exc}",
            "invalid_value",
            field=label,
        ) from exc
    if len(encoded) + 1 > 0xFFFF:
        raise _error(
            f"{label} is too long for a VMAD string ({len(encoded) + 1} bytes).",
            "invalid_value",
            field=label,
        )
    return value


def _encode_wstring(value: Any, *, label: str) -> bytes:
    text = _string_value(value, label=label)
    raw = text.encode("utf-8") + b"\x00"
    return struct.pack("<H", len(raw)) + raw


def _normalize_type(value: Any, *, label: str = "type") -> str:
    if isinstance(value, bool):
        raise _error(
            f"{label} must be a VMAD property type name or id.",
            "invalid_property_type",
            field=label,
        )
    if isinstance(value, int):
        if value not in PROPERTY_TYPE_NAMES:
            raise _error(
                f"Unknown VMAD property type id {value}.",
                "invalid_property_type",
                type=value,
            )
        return PROPERTY_TYPE_NAMES[value]
    if not isinstance(value, str) or not value.strip():
        raise _error(
            f"{label} must be a VMAD property type name or id.",
            "invalid_property_type",
            field=label,
        )
    text = value.strip()
    if text.isdigit():
        numeric = int(text)
        if numeric in PROPERTY_TYPE_NAMES:
            return PROPERTY_TYPE_NAMES[numeric]
    key = text.replace("_", "").replace(" ", "").lower()
    canonical = TYPE_ALIASES.get(key)
    if canonical is None:
        raise _error(
            f"Unknown VMAD property type {value!r}. Expected one of "
            f"{', '.join(PROPERTY_TYPE_NAMES.values())}.",
            "invalid_property_type",
            type=value,
        )
    return canonical


def _normalize_status(value: Any, *, default: int, label: str) -> int:
    if value is None:
        return default
    return _int_value(value, label=label, minimum=0, maximum=255)


def _normalize_alias_id(value: Any, *, label: str = "alias") -> int:
    return _int_value(value, label=label, minimum=0, maximum=0xFFFF, code="invalid_alias")


def _normalize_alias_object_form_id(value: Any, *, label: str = "objectFormId") -> int:
    if isinstance(value, str) and not isinstance(value, bool):
        parsed = parse_form_id(value)
        if parsed is not None:
            return int(parsed) & 0xFFFFFFFF
    return _int_value(
        value,
        label=label,
        minimum=0,
        maximum=0xFFFFFFFF,
        code="invalid_alias",
    )


def _empty_fragments_model(record_type: str) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "recordType": record_type,
        "version": None,
        "fileName": None,
        "fragments": [],
    }
    if record_type == "QUST":
        empty["aliases"] = []
    elif record_type in ("INFO", "SCEN", "PACK"):
        empty["flags"] = 0
    return empty


def _fragments_have_tail(frag_data: dict[str, Any]) -> bool:
    if frag_data.get("version") is not None or frag_data.get("fileName") is not None:
        return True
    if frag_data.get("fragments"):
        return True
    if frag_data.get("aliases"):
        return True
    if int(frag_data.get("flags") or 0):
        return True
    return False


# --- Encoder ---------------------------------------------------------------


def _encode_object_value(value: Any, object_format: int, *, label: str) -> bytes:
    if not isinstance(value, dict):
        raise _error(
            f"{label} must be an object dictionary with rawFormId and alias.",
            "invalid_vmad_model",
            field=label,
        )
    raw = _int_value(
        value.get("rawFormId", 0),
        label=f"{label}.rawFormId",
        minimum=0,
        maximum=0xFFFFFFFF,
        code="invalid_vmad_model",
    )
    alias = _int_value(
        value.get("alias", 0xFFFF),
        label=f"{label}.alias",
        minimum=0,
        maximum=0xFFFF,
        code="invalid_vmad_model",
    )
    if object_format == 1:
        return struct.pack("<IHH", raw, alias, 0)
    return struct.pack("<HHI", 0, alias, raw)


def _encode_scalar(
    type_id: int,
    value: Any,
    object_format: int,
    *,
    label: str,
) -> bytes:
    if type_id == 0:
        return b""
    if type_id == 1:
        return _encode_object_value(value, object_format, label=label)
    if type_id == 2:
        return _encode_wstring(value, label=label)
    if type_id == 3:
        numeric = _int_value(
            value,
            label=label,
            minimum=-0x80000000,
            maximum=0x7FFFFFFF,
            code="invalid_vmad_model",
        )
        return struct.pack("<i", numeric)
    if type_id == 4:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _error(
                f"{label} must be a number.",
                "invalid_vmad_model",
                field=label,
            )
        try:
            return struct.pack("<f", float(value))
        except (OverflowError, ValueError) as exc:
            raise _error(
                f"{label} cannot be stored as a 32-bit float: {exc}",
                "invalid_vmad_model",
                field=label,
            ) from exc
    if type_id == 5:
        if isinstance(value, bool):
            return bytes([1 if value else 0])
        if isinstance(value, int) and value in (0, 1):
            return bytes([value])
        raise _error(
            f"{label} must be true or false.",
            "invalid_vmad_model",
            field=label,
        )
    raise _error(
        f"Unknown VMAD property type id {type_id}.",
        "invalid_vmad_model",
        field=label,
    )


def _encode_array(
    type_id: int,
    value: Any,
    object_format: int,
    *,
    label: str,
) -> bytes:
    if not isinstance(value, list):
        raise _error(
            f"{label} must be a list.",
            "invalid_vmad_model",
            field=label,
        )
    if len(value) > 0xFFFFFFFF:
        raise _error(f"{label} has too many elements.", "invalid_vmad_model")
    element_type = ARRAY_ELEMENT_TYPE_IDS[type_id]
    out = bytearray(struct.pack("<I", len(value)))
    for index, item in enumerate(value):
        out += _encode_scalar(
            element_type,
            item,
            object_format,
            label=f"{label}[{index}]",
        )
    return bytes(out)


def _encode_property(
    prop: Any,
    *,
    version: int,
    object_format: int,
    label: str,
) -> bytes:
    if not isinstance(prop, dict):
        raise _error(f"{label} must be a dictionary.", "invalid_vmad_model")
    name = _string_value(prop.get("name"), label=f"{label}.name", allow_empty=False)
    type_name = _normalize_type(prop.get("type"), label=f"{label}.type")
    type_id = TYPE_IDS[type_name]
    if type_id in ARRAY_TYPE_IDS and version < 5:
        raise _error(
            f"{label} uses array type {type_name}, which requires VMAD version 5.",
            "invalid_vmad_model",
            property=name,
        )
    status = _normalize_status(
        prop.get("status"), default=1, label=f"{label}.status"
    )
    out = bytearray(_encode_wstring(name, label=f"{label}.name"))
    out.append(type_id)
    if version >= 4:
        out.append(status)
    value = prop.get("value")
    if type_id in ARRAY_TYPE_IDS:
        out += _encode_array(
            type_id,
            value,
            object_format,
            label=f"{label}.value",
        )
    else:
        out += _encode_scalar(
            type_id,
            value,
            object_format,
            label=f"{label}.value",
        )
    return bytes(out)


def _encode_script(
    script: Any,
    *,
    version: int,
    object_format: int,
    label: str,
) -> bytes:
    if not isinstance(script, dict):
        raise _error(f"{label} must be a dictionary.", "invalid_vmad_model")
    name = _string_value(script.get("name"), label=f"{label}.name", allow_empty=False)
    status = _normalize_status(
        script.get("status"), default=0, label=f"{label}.status"
    )
    properties = script.get("properties", [])
    if not isinstance(properties, list):
        raise _error(f"{label}.properties must be a list.", "invalid_vmad_model")
    if len(properties) > 0xFFFF:
        raise _error(f"{label} has too many properties.", "invalid_vmad_model")
    out = bytearray(_encode_wstring(name, label=f"{label}.name"))
    if version >= 4:
        out.append(status)
    out += struct.pack("<H", len(properties))
    for index, prop in enumerate(properties):
        out += _encode_property(
            prop,
            version=version,
            object_format=object_format,
            label=f"{label}.properties[{index}]",
        )
    return bytes(out)


def _encode_scripts(
    scripts: Any,
    *,
    version: int,
    object_format: int,
    label: str,
) -> bytes:
    if not isinstance(scripts, list):
        raise _error(f"{label} must be a list.", "invalid_vmad_model")
    if len(scripts) > 0xFFFF:
        raise _error(f"{label} has too many scripts.", "invalid_vmad_model")
    out = bytearray(struct.pack("<H", len(scripts)))
    for index, script in enumerate(scripts):
        out += _encode_script(
            script,
            version=version,
            object_format=object_format,
            label=f"{label}[{index}]",
        )
    return bytes(out)


def _encode_qust_tail(
    frag_data: dict[str, Any],
    *,
    object_format: int,
) -> bytes:
    tail_version = _int_value(
        frag_data.get("version") if frag_data.get("version") is not None else 2,
        label="fragments.version",
        minimum=0,
        maximum=255,
        code="invalid_vmad_model",
    )
    file_name = _string_value(
        frag_data.get("fileName") if frag_data.get("fileName") is not None else "",
        label="fragments.fileName",
    )
    fragments = frag_data.get("fragments", [])
    if not isinstance(fragments, list):
        raise _error("fragments.fragments must be a list.", "invalid_vmad_model")
    if len(fragments) > 0xFFFF:
        raise _error("Too many quest fragments.", "invalid_vmad_model")
    out = bytearray(bytes([tail_version]))
    out += struct.pack("<H", len(fragments))
    out += _encode_wstring(file_name, label="fragments.fileName")
    for index, entry in enumerate(fragments):
        label = f"fragments[{index}]"
        if not isinstance(entry, dict):
            raise _error(f"{label} must be a dictionary.", "invalid_vmad_model")
        kind = str(entry.get("kind") or "stage")
        if kind != "stage":
            raise _error(
                f"{label} has unsupported quest fragment kind {kind!r}.",
                "invalid_vmad_model",
            )
        stage = _int_value(
            entry.get("stage", entry.get("index")),
            label=f"{label}.stage",
            minimum=0,
            maximum=0xFFFF,
            code="invalid_vmad_model",
        )
        log_entry = _int_value(
            entry.get("logEntry", 0),
            label=f"{label}.logEntry",
            minimum=-0x80000000,
            maximum=0x7FFFFFFF,
            code="invalid_vmad_model",
        )
        script_name = _string_value(
            entry.get("scriptName", ""),
            label=f"{label}.scriptName",
        )
        fragment_name = _string_value(
            entry.get("fragmentName", ""),
            label=f"{label}.fragmentName",
        )
        out += struct.pack("<HH", stage, 0)
        out += struct.pack("<i", log_entry)
        out.append(1)
        out += _encode_wstring(script_name, label=f"{label}.scriptName")
        out += _encode_wstring(fragment_name, label=f"{label}.fragmentName")
    aliases = frag_data.get("aliases", [])
    if not isinstance(aliases, list):
        raise _error("fragments.aliases must be a list.", "invalid_vmad_model")
    if len(aliases) > 0xFFFF:
        raise _error("Too many quest aliases.", "invalid_vmad_model")
    out += struct.pack("<H", len(aliases))
    for index, alias in enumerate(aliases):
        label = f"fragments.aliases[{index}]"
        if not isinstance(alias, dict):
            raise _error(f"{label} must be a dictionary.", "invalid_vmad_model")
        alias_object = alias.get("object")
        if not isinstance(alias_object, dict):
            raise _error(
                f"{label}.object must be an object dictionary.",
                "invalid_vmad_model",
            )
        out += _encode_object_value(
            alias_object,
            object_format,
            label=f"{label}.object",
        )
        alias_version = _int_value(
            alias.get("version", 5),
            label=f"{label}.version",
            minimum=2,
            maximum=5,
            code="invalid_vmad_model",
        )
        alias_format = _int_value(
            alias.get("objectFormat", object_format),
            label=f"{label}.objectFormat",
            minimum=1,
            maximum=2,
            code="invalid_vmad_model",
        )
        out += struct.pack("<HH", alias_version, alias_format)
        out += _encode_scripts(
            alias.get("scripts", []),
            version=alias_version,
            object_format=alias_format,
            label=f"{label}.scripts",
        )
    return bytes(out)


def _encode_flag_entries(
    record_type: str,
    frag_data: dict[str, Any],
) -> tuple[int, bytes, list[dict[str, Any]]]:
    allowed = ALLOWED_FLAG_BITS[record_type]
    flags = _int_value(
        frag_data.get("flags", 0) or 0,
        label="fragments.flags",
        minimum=0,
        maximum=0xFF,
        code="invalid_vmad_model",
    )
    if flags & ~allowed:
        raise _error(
            f"{record_type} fragment flags 0x{flags:02X} use unsupported bits; "
            f"allowed bits are 0x{allowed:02X}.",
            "invalid_vmad_model",
            flags=flags,
        )
    fragments = frag_data.get("fragments", [])
    if not isinstance(fragments, list):
        raise _error("fragments.fragments must be a list.", "invalid_vmad_model")
    by_flag: dict[int, dict[str, Any]] = {}
    phase_entries: list[dict[str, Any]] = []
    for index, entry in enumerate(fragments):
        label = f"fragments[{index}]"
        if not isinstance(entry, dict):
            raise _error(f"{label} must be a dictionary.", "invalid_vmad_model")
        kind = str(entry.get("kind") or "")
        if record_type == "SCEN" and kind == "phase":
            phase_entries.append(entry)
            continue
        flag_value = entry.get("flag")
        if flag_value is None:
            if kind not in KIND_FLAGS:
                raise _error(
                    f"{label} has unsupported {record_type} fragment kind {kind!r}.",
                    "invalid_vmad_model",
                )
            flag_value = KIND_FLAGS[kind]
        bit = _int_value(
            flag_value,
            label=f"{label}.flag",
            minimum=1,
            maximum=0xFF,
            code="invalid_vmad_model",
        )
        if bit not in FRAGMENT_SLOTS:
            raise _error(
                f"{label} has unsupported fragment flag bit {bit}.",
                "invalid_vmad_model",
            )
        expected_kind = FLAG_KINDS[bit]
        if kind and kind != expected_kind:
            raise _error(
                f"{label} kind {kind!r} does not match fragment flag bit {bit} "
                f"({expected_kind}).",
                "invalid_vmad_model",
            )
        if bit & ~allowed:
            raise _error(
                f"{label} uses fragment flag bit {bit}, which is not allowed for "
                f"{record_type}.",
                "invalid_vmad_model",
            )
        if not (flags & bit):
            raise _error(
                f"{label} has fragment flag bit {bit}, but fragments.flags is "
                f"0x{flags:02X}.",
                "invalid_vmad_model",
            )
        if bit in by_flag:
            raise _error(
                f"Duplicate fragment entry for flag bit {bit}.",
                "invalid_vmad_model",
            )
        by_flag[bit] = entry
    out = bytearray()
    for bit in sorted(FRAGMENT_SLOTS):
        if not (flags & bit):
            continue
        if bit & ~allowed:
            raise _error(
                f"{record_type} flags use unsupported fragment bit {bit}.",
                "invalid_vmad_model",
            )
        entry = by_flag.get(bit)
        if entry is None:
            raise _error(
                f"{record_type} fragment flags 0x{flags:02X} set bit {bit}, but no "
                "fragment entry exists for that bit.",
                "invalid_vmad_model",
            )
        script_name = _string_value(
            entry.get("scriptName", ""),
            label=f"fragments.{FLAG_KINDS[bit]}.scriptName",
        )
        fragment_name = _string_value(
            entry.get("fragmentName", ""),
            label=f"fragments.{FLAG_KINDS[bit]}.fragmentName",
        )
        out.append(1)
        out += _encode_wstring(script_name, label=f"fragments.{FLAG_KINDS[bit]}.scriptName")
        out += _encode_wstring(fragment_name, label=f"fragments.{FLAG_KINDS[bit]}.fragmentName")
    return flags, bytes(out), phase_entries


def _encode_flag_tail(record_type: str, frag_data: dict[str, Any]) -> bytes:
    tail_version = _int_value(
        frag_data.get("version") if frag_data.get("version") is not None else 2,
        label="fragments.version",
        minimum=0,
        maximum=255,
        code="invalid_vmad_model",
    )
    file_name = _string_value(
        frag_data.get("fileName") if frag_data.get("fileName") is not None else "",
        label="fragments.fileName",
    )
    flags, entries_out, phase_entries = _encode_flag_entries(record_type, frag_data)
    out = bytearray(bytes([tail_version, flags]))
    out += _encode_wstring(file_name, label="fragments.fileName")
    out += entries_out
    if record_type == "SCEN":
        if len(phase_entries) > 0xFFFF:
            raise _error("Too many scene phase fragments.", "invalid_vmad_model")
        out += struct.pack("<H", len(phase_entries))
        for index, entry in enumerate(phase_entries):
            label = f"phaseFragments[{index}]"
            phase_flag = _int_value(
                entry.get("phaseFlag", entry.get("flag", 1)),
                label=f"{label}.phaseFlag",
                minimum=0,
                maximum=3,
                code="invalid_vmad_model",
            )
            phase_index = _int_value(
                entry.get("phase", entry.get("index")),
                label=f"{label}.index",
                minimum=0,
                maximum=0xFFFFFFFF,
                code="invalid_vmad_model",
            )
            script_name = _string_value(
                entry.get("scriptName", ""),
                label=f"{label}.scriptName",
            )
            fragment_name = _string_value(
                entry.get("fragmentName", ""),
                label=f"{label}.fragmentName",
            )
            out.append(phase_flag)
            out += struct.pack("<I", phase_index)
            out.append(1)
            out += _encode_wstring(script_name, label=f"{label}.scriptName")
            out += _encode_wstring(fragment_name, label=f"{label}.fragmentName")
    return bytes(out)


def _encode_perk_tail(frag_data: dict[str, Any]) -> bytes:
    tail_version = _int_value(
        frag_data.get("version") if frag_data.get("version") is not None else 2,
        label="fragments.version",
        minimum=0,
        maximum=255,
        code="invalid_vmad_model",
    )
    file_name = _string_value(
        frag_data.get("fileName") if frag_data.get("fileName") is not None else "",
        label="fragments.fileName",
    )
    fragments = frag_data.get("fragments", [])
    if not isinstance(fragments, list):
        raise _error("fragments.fragments must be a list.", "invalid_vmad_model")
    if len(fragments) > 0xFFFF:
        raise _error("Too many perk fragments.", "invalid_vmad_model")
    out = bytearray(bytes([tail_version]))
    out += _encode_wstring(file_name, label="fragments.fileName")
    out += struct.pack("<H", len(fragments))
    for index, entry in enumerate(fragments):
        label = f"fragments[{index}]"
        if not isinstance(entry, dict):
            raise _error(f"{label} must be a dictionary.", "invalid_vmad_model")
        kind = str(entry.get("kind") or "perk")
        if kind != "perk":
            raise _error(
                f"{label} has unsupported perk fragment kind {kind!r}.",
                "invalid_vmad_model",
            )
        fragment_index = _int_value(
            entry.get("fragmentIndex", entry.get("index")),
            label=f"{label}.index",
            minimum=0,
            maximum=0xFFFFFFFF,
            code="invalid_vmad_model",
        )
        script_name = _string_value(
            entry.get("scriptName", ""),
            label=f"{label}.scriptName",
        )
        fragment_name = _string_value(
            entry.get("fragmentName", ""),
            label=f"{label}.fragmentName",
        )
        out += struct.pack("<I", fragment_index)
        out.append(1)
        out += _encode_wstring(script_name, label=f"{label}.scriptName")
        out += _encode_wstring(fragment_name, label=f"{label}.fragmentName")
    return bytes(out)


def encode_vmad(parsed: dict[str, Any]) -> bytes:
    """Encode a parsed VMAD dictionary into raw VMAD subrecord bytes.

    The input uses the dictionary shape returned by ``vmad.parse_vmad``. The
    encoder is canonical: statuses, fragment markers, and zero padding are
    written with the same defaults as the decoder. Callers that edit existing
    VMAD bytes must compare the encoded original with the original bytes first
    (``vmad_edit`` does this) and refuse edits when the bytes do not round-trip.
    """
    if not isinstance(parsed, dict):
        raise _error("VMAD model must be a dictionary.", "invalid_vmad_model")
    version = _int_value(
        parsed.get("version"),
        label="version",
        minimum=2,
        maximum=5,
        code="invalid_vmad_model",
    )
    object_format = _int_value(
        parsed.get("objectFormat"),
        label="objectFormat",
        minimum=1,
        maximum=2,
        code="invalid_vmad_model",
    )
    scripts = parsed.get("scripts", [])
    encoded_scripts = _encode_scripts(
        scripts,
        version=version,
        object_format=object_format,
        label="scripts",
    )
    out = bytearray(struct.pack("<HH", version, object_format))
    out += encoded_scripts
    frag_data = parsed.get("fragments")
    if isinstance(frag_data, dict):
        record_type = str(
            frag_data.get("recordType") or parsed.get("recordType") or ""
        ).upper()
        if _fragments_have_tail(frag_data):
            if record_type not in FRAGMENT_PARSERS:
                raise _error(
                    f"Cannot encode fragment tail for unsupported record type "
                    f"{record_type or 'none'!r}.",
                    "invalid_vmad_model",
                )
            if record_type == "QUST":
                out += _encode_qust_tail(frag_data, object_format=object_format)
            elif record_type == "PERK":
                out += _encode_perk_tail(frag_data)
            else:
                out += _encode_flag_tail(record_type, frag_data)
    elif int(parsed.get("trailingBytes") or 0):
        raise _error(
            f"VMAD data has {parsed.get('trailingBytes')} trailing byte(s) that "
            "this encoder cannot preserve.",
            "vmad_unsupported_layout",
        )
    if int(parsed.get("trailingBytes") or 0) and not isinstance(frag_data, dict):
        raise _error(
            f"VMAD data has {parsed.get('trailingBytes')} trailing byte(s) that "
            "this encoder cannot preserve.",
            "vmad_unsupported_layout",
        )
    return bytes(out)


# --- Display and value coercion -------------------------------------------


def _format_object_display(obj: Any, resolution: dict[str, Any] | None) -> Any:
    if not isinstance(obj, dict):
        return None
    raw = int(obj.get("rawFormId", 0))
    alias = int(obj.get("alias", 0xFFFF))
    if raw == 0:
        if alias not in (0, 0xFFFF):
            return {"formId": None, "alias": alias, "resolved": False}
        return None
    out: dict[str, Any] = {"formId": hex32(raw)}
    if alias not in (0, 0xFFFF):
        out["alias"] = alias
    if isinstance(resolution, dict):
        for key, value in resolution.items():
            out[key] = value
        out["formId"] = hex32(raw)
        if alias not in (0, 0xFFFF):
            out["alias"] = alias
    return out


def _display_stored_value(type_name: str, value: Any) -> Any:
    if type_name == "Object":
        return _format_object_display(value, None)
    if type_name == "ObjectArray":
        return [
            _format_object_display(item, None)
            for item in (value or [])
        ]
    return copy.deepcopy(value)


def _resolve_object_ref(
    value: Any,
    *,
    resolve_object: Callable[[Any], Any] | None,
    label: str,
) -> tuple[int, dict[str, Any]]:
    if resolve_object is None:
        raise _error(
            f"{label} needs a FormID resolver for value {value!r}.",
            "invalid_object_value",
            field=label,
        )
    try:
        raw, resolution = resolve_object(value)
    except EditingError:
        raise
    except Exception as exc:
        raise _error(
            f"{label} could not resolve value {value!r}: {_short_error(exc)}",
            "invalid_object_value",
            field=label,
        ) from exc
    raw_int = _int_value(
        raw,
        label=f"{label}.rawFormId",
        minimum=0,
        maximum=0xFFFFFFFF,
        code="invalid_object_value",
    )
    if not isinstance(resolution, dict):
        resolution = {"query": value}
    return raw_int, dict(resolution)


def _coerce_object_value(
    value: Any,
    *,
    resolve_object: Callable[[Any], Any] | None,
    label: str,
) -> tuple[dict[str, int], Any, dict[str, Any] | None]:
    if value is None:
        internal = {"rawFormId": 0, "alias": 0xFFFF}
        return internal, None, None
    if isinstance(value, dict):
        alias = 0xFFFF
        if "alias" in value and value.get("alias") is not None:
            alias = _int_value(
                value.get("alias"),
                label=f"{label}.alias",
                minimum=0,
                maximum=0xFFFF,
                code="invalid_object_value",
            )
        form_key = None
        for key in ("formId", "formID", "formid", "rawFormId", "raw_form_id"):
            if key in value:
                form_key = key
                break
        form_value = value.get(form_key) if form_key is not None else None
        if isinstance(form_value, str) and not form_value.strip():
            form_value = None
        if form_value is not None:
            if (
                isinstance(form_value, int)
                and not isinstance(form_value, bool)
                and form_value == 0
            ):
                internal = {"rawFormId": 0, "alias": alias}
                return internal, _format_object_display(internal, None), None
            parsed_zero = parse_form_id(form_value) if isinstance(form_value, str) else None
            if isinstance(form_value, str) and parsed_zero == 0:
                internal = {"rawFormId": 0, "alias": alias}
                return internal, _format_object_display(internal, None), None
            raw, resolution = _resolve_object_ref(
                form_value,
                resolve_object=resolve_object,
                label=f"{label}.{form_key}",
            )
            internal = {"rawFormId": raw, "alias": alias}
            return internal, _format_object_display(internal, resolution), resolution
        if alias != 0xFFFF or form_key is not None:
            internal = {"rawFormId": 0, "alias": alias}
            return internal, _format_object_display(internal, None), None
        raise _error(
            f"{label} object dictionary needs formId/rawFormId or alias.",
            "invalid_object_value",
            field=label,
        )
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise _error(
            f"{label} must be a FormID, EditorID, symbolic reference, or object "
            f"dictionary; got {type(value).__name__}.",
            "invalid_object_value",
            field=label,
        )
    raw, resolution = _resolve_object_ref(
        value,
        resolve_object=resolve_object,
        label=label,
    )
    internal = {"rawFormId": raw, "alias": 0xFFFF}
    return internal, _format_object_display(internal, resolution), resolution


def _coerce_value(
    type_name: str,
    value: Any,
    *,
    resolve_object: Callable[[Any], Any] | None,
    label: str,
) -> tuple[Any, Any, list[dict[str, Any]]]:
    if type_name == "None":
        return None, None, []
    if type_name == "Object":
        internal, display, resolution = _coerce_object_value(
            value,
            resolve_object=resolve_object,
            label=label,
        )
        return internal, display, [resolution] if resolution else []
    if type_name == "ObjectArray":
        if not isinstance(value, list):
            raise _error(
                f"{label} must be a list of object values.",
                "invalid_value",
                field=label,
            )
        internal_items: list[dict[str, int]] = []
        display_items: list[Any] = []
        resolutions: list[dict[str, Any]] = []
        for index, item in enumerate(value):
            internal, display, resolution = _coerce_object_value(
                item,
                resolve_object=resolve_object,
                label=f"{label}[{index}]",
            )
            internal_items.append(internal)
            display_items.append(display)
            if resolution:
                tagged = dict(resolution)
                tagged["elementIndex"] = index
                resolutions.append(tagged)
        return internal_items, display_items, resolutions
    if type_name == "String":
        text = _string_value(value, label=label)
        return text, text, []
    if type_name == "StringArray":
        if not isinstance(value, list):
            raise _error(
                f"{label} must be a list of strings.",
                "invalid_value",
                field=label,
            )
        items = [
            _string_value(item, label=f"{label}[{index}]")
            for index, item in enumerate(value)
        ]
        return items, list(items), []
    if type_name == "Int":
        numeric = _int_value(
            value,
            label=label,
            minimum=-0x80000000,
            maximum=0x7FFFFFFF,
        )
        return numeric, numeric, []
    if type_name == "IntArray":
        if not isinstance(value, list):
            raise _error(
                f"{label} must be a list of integers.",
                "invalid_value",
                field=label,
            )
        items = [
            _int_value(
                item,
                label=f"{label}[{index}]",
                minimum=-0x80000000,
                maximum=0x7FFFFFFF,
            )
            for index, item in enumerate(value)
        ]
        return items, list(items), []
    if type_name == "Float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _error(
                f"{label} must be a finite number.",
                "invalid_value",
                field=label,
            )
        numeric = float(value)
        if not math.isfinite(numeric):
            raise _error(
                f"{label} must be a finite number.",
                "invalid_value",
                field=label,
            )
        return numeric, numeric, []
    if type_name == "FloatArray":
        if not isinstance(value, list):
            raise _error(
                f"{label} must be a list of finite numbers.",
                "invalid_value",
                field=label,
            )
        items: list[float] = []
        for index, item in enumerate(value):
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                raise _error(
                    f"{label}[{index}] must be a finite number.",
                    "invalid_value",
                    field=label,
                )
            numeric = float(item)
            if not math.isfinite(numeric):
                raise _error(
                    f"{label}[{index}] must be a finite number.",
                    "invalid_value",
                    field=label,
                )
            items.append(numeric)
        return items, list(items), []
    if type_name == "Bool":
        if isinstance(value, bool):
            return value, value, []
        if isinstance(value, int) and value in (0, 1):
            return bool(value), bool(value), []
        raise _error(
            f"{label} must be true or false.",
            "invalid_value",
            field=label,
        )
    if type_name == "BoolArray":
        if not isinstance(value, list):
            raise _error(
                f"{label} must be a list of bool values.",
                "invalid_value",
                field=label,
            )
        items_bool: list[bool] = []
        for index, item in enumerate(value):
            if isinstance(item, bool):
                items_bool.append(item)
            elif isinstance(item, int) and item in (0, 1):
                items_bool.append(bool(item))
            else:
                raise _error(
                    f"{label}[{index}] must be true or false.",
                    "invalid_value",
                    field=label,
                )
        return items_bool, list(items_bool), []
    raise _error(f"Unsupported VMAD property type {type_name!r}.", "invalid_property_type")


def _short_json(value: Any, limit: int = 160) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        text = repr(value)
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def _property_display(
    type_name: str,
    status: int,
    value: Any,
    *,
    resolutions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if type_name == "Object":
        resolution = resolutions[0] if resolutions else None
        display = _format_object_display(value, resolution)
    elif type_name == "ObjectArray":
        items = value or []
        resolution_by_index: dict[int, dict[str, Any]] = {}
        for item in resolutions or []:
            if isinstance(item.get("elementIndex"), int):
                resolution_by_index[int(item["elementIndex"])] = item
        display = [
            _format_object_display(
                entry,
                resolution_by_index.get(index),
            )
            for index, entry in enumerate(items)
        ]
    else:
        display = copy.deepcopy(value)
    return {"type": type_name, "status": status, "value": display}


# --- Edit operations -------------------------------------------------------


def _record_type_of(parsed: dict[str, Any], record_type: str) -> str:
    frag = parsed.get("fragments")
    if isinstance(frag, dict) and frag.get("recordType"):
        return str(frag["recordType"]).upper()
    return str(record_type or parsed.get("recordType") or "").upper()


def _target_label(alias_id: int | None) -> str:
    return "record" if alias_id is None else f"alias {alias_id}"


def _aliases(parsed: dict[str, Any], record_type: str, alias_id: int) -> tuple[list[dict[str, Any]], int]:
    if record_type != "QUST":
        raise _error(
            f"Quest alias operations need a QUST record; this record is "
            f"{record_type or 'unknown'}.",
            "alias_not_supported",
            alias=alias_id,
            recordType=record_type,
        )
    frag = parsed.get("fragments")
    if isinstance(frag, dict) and _fragments_have_tail(frag):
        aliases = frag.get("aliases", [])
        if isinstance(aliases, list):
            for index, entry in enumerate(aliases):
                if not isinstance(entry, dict):
                    continue
                obj = entry.get("object")
                if isinstance(obj, dict) and int(obj.get("alias", -1)) == alias_id:
                    return aliases, index
            raise _error(
                f"Quest alias {alias_id} does not exist in the VMAD.",
                "alias_not_found",
                alias=alias_id,
                aliases=[
                    int((entry.get("object") or {}).get("alias", -1))
                    for entry in aliases
                    if isinstance(entry, dict)
                    and isinstance(entry.get("object"), dict)
                ],
            )
    raise _error(
        f"Quest alias {alias_id} does not exist in the VMAD.",
        "alias_not_found",
        alias=alias_id,
        aliases=[],
    )


def _ensure_fragments_tail(parsed: dict[str, Any], record_type: str) -> dict[str, Any]:
    if record_type not in FRAGMENT_PARSERS:
        raise _error(
            f"Fragment edits need one of {', '.join(sorted(FRAGMENT_PARSERS))}; "
            f"this record is {record_type or 'unknown'}.",
            "fragment_not_supported",
            recordType=record_type,
        )
    frag = parsed.get("fragments")
    if not isinstance(frag, dict):
        frag = _empty_fragments_model(record_type)
    if not _fragments_have_tail(frag):
        frag = dict(frag)
        frag["recordType"] = record_type
        frag["version"] = 2
        if frag.get("fileName") is None:
            frag["fileName"] = ""
        if not isinstance(frag.get("fragments"), list):
            frag["fragments"] = []
        if record_type == "QUST" and not isinstance(frag.get("aliases"), list):
            frag["aliases"] = []
        if record_type in FLAG_RECORD_TYPES and frag.get("flags") is None:
            frag["flags"] = 0
    parsed["fragments"] = frag
    return frag


def _fragment_display(entry: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "kind",
        "index",
        "stage",
        "logEntry",
        "phase",
        "phaseFlag",
        "flag",
        "fragmentIndex",
        "scriptName",
        "fragmentName",
    )
    return {key: entry[key] for key in keys if key in entry}


def _script_summary(script: dict[str, Any]) -> dict[str, Any]:
    properties = script.get("properties") or []
    return {
        "name": script.get("name"),
        "status": int(script.get("status", 0)),
        "propertyCount": len(properties),
        "propertyNames": [
            str(prop.get("name")) for prop in properties if isinstance(prop, dict)
        ],
    }


def _alias_summary(alias: dict[str, Any]) -> dict[str, Any]:
    obj = alias.get("object") or {}
    scripts = alias.get("scripts") or []
    return {
        "alias": int(obj.get("alias", 0)),
        "objectRawFormId": hex32(int(obj.get("rawFormId", 0))),
        "version": int(alias.get("version", 0)),
        "objectFormat": int(alias.get("objectFormat", 0)),
        "scriptCount": len(scripts),
        "scriptNames": [
            str(script.get("name")) for script in scripts if isinstance(script, dict)
        ],
    }


def _find_script(
    scripts: list[Any],
    name: str,
    *,
    label: str,
) -> tuple[int, dict[str, Any]]:
    wanted = name.casefold()
    for index, script in enumerate(scripts):
        if not isinstance(script, dict):
            continue
        if str(script.get("name", "")).casefold() == wanted:
            return index, script
    raise _error(
        f"Script {name!r} does not exist on {label}.",
        "script_not_found",
        script=name,
        target=label,
        scripts=[
            str(script.get("name"))
            for script in scripts
            if isinstance(script, dict)
        ],
    )


def _resolve_script_context(
    parsed: dict[str, Any],
    record_type: str,
    op: dict[str, Any],
) -> tuple[list[Any], str, int | None]:
    alias_value = op.get("alias")
    alias_id: int | None = None
    if alias_value is not None:
        alias_id = _normalize_alias_id(alias_value)
        aliases, alias_index = _aliases(parsed, record_type, alias_id)
        alias = aliases[alias_index]
        scripts = alias.setdefault("scripts", [])
        if not isinstance(scripts, list):
            raise _error(
                f"Quest alias {alias_id} has invalid scripts data.",
                "invalid_vmad_model",
            )
        return scripts, _target_label(alias_id), alias_id
    scripts = parsed.setdefault("scripts", [])
    if not isinstance(scripts, list):
        raise _error("VMAD record scripts are invalid.", "invalid_vmad_model")
    return scripts, "record", alias_id


def _normalize_script_name(op: dict[str, Any], *, label: str = "script") -> str:
    value = op.get(label)
    if not isinstance(value, str) or not value.strip():
        raise _error(
            f"Operation needs a non-empty {label} name.",
            "invalid_operation",
            field=label,
        )
    return _string_value(value.strip(), label=label, allow_empty=False)


def _normalize_property_name(op: dict[str, Any]) -> str:
    value = op.get("property")
    if not isinstance(value, str) or not value.strip():
        raise _error(
            "Operation needs a non-empty property name.",
            "invalid_operation",
            field="property",
        )
    return _string_value(value.strip(), label="property", allow_empty=False)


def _parse_fragment_kind_value(
    op: dict[str, Any],
    record_type: str,
) -> tuple[str, int | None]:
    kind_value = op.get("kind")
    flag_value = op.get("flag")
    if kind_value is None and flag_value is not None:
        bit = _int_value(
            flag_value,
            label="flag",
            minimum=1,
            maximum=0xFF,
            code="invalid_fragment",
        )
        if bit not in FLAG_KINDS:
            raise _error(
                f"Unsupported fragment flag bit {bit}.",
                "invalid_fragment",
                flag=bit,
            )
        kind = FLAG_KINDS[bit]
    elif kind_value is None:
        if record_type == "QUST":
            kind = "stage"
        elif record_type == "PERK":
            kind = "perk"
        else:
            raise _error(
                f"Fragment operation on {record_type} needs a kind.",
                "invalid_fragment",
                recordType=record_type,
            )
    else:
        kind = str(kind_value).strip().lower()
    if record_type == "QUST" and kind != "stage":
        raise _error(
            f"QUST supports stage fragments, not {kind!r}.",
            "invalid_fragment",
            kind=kind,
        )
    if record_type == "PERK" and kind != "perk":
        raise _error(
            f"PERK supports perk fragments, not {kind!r}.",
            "invalid_fragment",
            kind=kind,
        )
    if record_type in ("INFO", "PACK") and kind not in ("begin", "end", "change"):
        raise _error(
            f"{record_type} supports begin, end, or change fragments, not {kind!r}.",
            "invalid_fragment",
            kind=kind,
        )
    if record_type == "SCEN" and kind not in ("begin", "end", "change", "phase"):
        raise _error(
            f"SCEN supports begin, end, phase, or change fragments, not {kind!r}.",
            "invalid_fragment",
            kind=kind,
        )
    if kind == "change" and record_type != "PACK":
        raise _error(
            f"{record_type} does not allow change fragments.",
            "invalid_fragment",
            kind=kind,
        )
    if kind in KIND_FLAGS:
        bit = KIND_FLAGS[kind]
        allowed = ALLOWED_FLAG_BITS.get(record_type, 0)
        if bit & ~allowed:
            raise _error(
                f"{record_type} does not allow {kind} fragments (flag bit {bit}).",
                "invalid_fragment",
                kind=kind,
            )
        return kind, bit
    return kind, None


def _fragment_index(op: dict[str, Any], kind: str, record_type: str) -> int:
    candidates = ["index"]
    if kind == "stage":
        candidates.insert(0, "stage")
        maximum = 0xFFFF
    elif kind == "phase":
        candidates.insert(0, "phase")
        maximum = 0xFFFFFFFF
    elif kind == "perk":
        candidates.insert(0, "fragmentIndex")
        maximum = 0xFFFFFFFF
    else:
        maximum = 0xFFFF
    raw: Any = None
    for key in candidates:
        if key in op:
            raw = op[key]
            break
    if raw is None:
        raise _error(
            f"{kind} fragment operation needs an index.",
            "invalid_fragment",
            kind=kind,
        )
    return _int_value(
        raw,
        label="index",
        minimum=0,
        maximum=maximum,
        code="invalid_fragment",
    )


def _find_fragment(
    fragments: list[Any],
    kind: str,
    index: int,
    flag: int | None,
) -> tuple[int, dict[str, Any]] | None:
    for position, entry in enumerate(fragments):
        if not isinstance(entry, dict):
            continue
        entry_kind = str(entry.get("kind") or "")
        if flag is not None:
            entry_flag = entry.get("flag")
            if entry_flag is None and entry_kind in KIND_FLAGS:
                entry_flag = KIND_FLAGS[entry_kind]
            if entry_flag == flag and entry_kind == kind:
                return position, entry
            continue
        if entry_kind != kind:
            continue
        if kind == "stage":
            entry_index = entry.get("stage", entry.get("index"))
        elif kind == "phase":
            entry_index = entry.get("phase", entry.get("index"))
        elif kind == "perk":
            entry_index = entry.get("fragmentIndex", entry.get("index"))
        else:
            entry_index = entry.get("index")
        if entry_index == index:
            return position, entry
    return None


def _new_fragment_entry(
    op: dict[str, Any],
    *,
    kind: str,
    index: int,
    flag: int | None,
    record_type: str,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    base = copy.deepcopy(existing) if existing is not None else {}
    if "scriptName" in op or existing is None:
        base["scriptName"] = _string_value(
            op.get("scriptName"),
            label="scriptName",
            allow_empty=False,
        )
    if "fragmentName" in op or existing is None:
        base["fragmentName"] = _string_value(
            op.get("fragmentName"),
            label="fragmentName",
            allow_empty=False,
        )
    if kind == "stage":
        if existing is None or "logEntry" in op:
            if "logEntry" in op:
                log_entry = _int_value(
                    op.get("logEntry"),
                    label="logEntry",
                    minimum=-0x80000000,
                    maximum=0x7FFFFFFF,
                    code="invalid_fragment",
                )
            elif existing is None:
                log_entry = 0
            else:
                log_entry = int(existing.get("logEntry", 0))
        else:
            log_entry = int(existing.get("logEntry", 0))
        base.update(
            {
                "kind": "stage",
                "index": index,
                "stage": index,
                "logEntry": log_entry,
            }
        )
    elif kind == "phase":
        if existing is None or "phaseFlag" in op or "flag" in op:
            raw_phase_flag = op.get("phaseFlag", op.get("flag", 1 if existing is None else existing.get("phaseFlag", 1)))
            phase_flag = _int_value(
                raw_phase_flag,
                label="phaseFlag",
                minimum=0,
                maximum=3,
                code="invalid_fragment",
            )
        else:
            phase_flag = int(existing.get("phaseFlag", 1))
        base.update(
            {
                "kind": "phase",
                "index": index,
                "phase": index,
                "phaseFlag": phase_flag,
            }
        )
    elif kind == "perk":
        base.update(
            {
                "kind": "perk",
                "index": index,
                "fragmentIndex": index,
            }
        )
    elif flag is not None:
        base.update({"kind": kind, "index": FRAGMENT_SLOTS[flag][0], "flag": flag})
    else:
        raise _error(
            f"Unsupported {record_type} fragment kind {kind!r}.",
            "invalid_fragment",
            kind=kind,
        )
    # Keep canonical key order for stable output.
    ordered_keys = (
        "kind",
        "index",
        "stage",
        "logEntry",
        "phase",
        "phaseFlag",
        "flag",
        "fragmentIndex",
        "scriptName",
        "fragmentName",
    )
    return {key: base[key] for key in ordered_keys if key in base}


def _apply_operation(
    parsed: dict[str, Any],
    raw_op: Any,
    index: int,
    *,
    record_type: str,
    record_form_id: int,
    resolve_object: Callable[[Any], Any] | None,
) -> dict[str, Any]:
    if not isinstance(raw_op, dict):
        raise _error(
            f"Operation at index {index} must be an object.",
            "invalid_operation",
            index=index,
        )
    op_name = raw_op.get("op")
    if not isinstance(op_name, str) or not op_name.strip():
        raise _error(
            f"Operation at index {index} needs an op name.",
            "invalid_operation",
            index=index,
            availableOperations=list(SUPPORTED_OPERATIONS),
        )
    op_name = op_name.strip().lower()
    if op_name not in SUPPORTED_OPERATIONS:
        raise _error(
            f"Unknown VMAD operation {op_name!r} at index {index}. Expected one of "
            f"{', '.join(SUPPORTED_OPERATIONS)}.",
            "invalid_operation",
            index=index,
            op=op_name,
            availableOperations=list(SUPPORTED_OPERATIONS),
        )
    result: dict[str, Any] = {
        "index": index,
        "op": op_name,
        "changed": False,
        "resolvedFormIds": [],
    }

    if op_name in ("add_script", "remove_script"):
        script_name = _normalize_script_name(raw_op)
        scripts, target_label, alias_id = _resolve_script_context(
            parsed, record_type, raw_op
        )
        result["target"] = target_label
        if alias_id is not None:
            result["alias"] = alias_id
        result["script"] = script_name
        if op_name == "add_script":
            if any(
                isinstance(script, dict)
                and str(script.get("name", "")).casefold() == script_name.casefold()
                for script in scripts
            ):
                raise _error(
                    f"Script {script_name!r} already exists on {target_label}.",
                    "script_exists",
                    script=script_name,
                    target=target_label,
                    index=index,
                )
            status = _normalize_status(
                raw_op.get("status"),
                default=0,
                label="status",
            )
            script = {"name": script_name, "status": status, "properties": []}
            scripts.append(script)
            result["old"] = None
            result["new"] = _script_summary(script)
            result["changed"] = True
            result["summary"] = f"Add script {script_name} to {target_label}"
        else:
            position, script = _find_script(
                scripts, script_name, label=target_label
            )
            old_summary = _script_summary(script)
            scripts.pop(position)
            result["old"] = old_summary
            result["new"] = None
            result["changed"] = True
            result["summary"] = f"Remove script {script_name} from {target_label}"
        return result

    if op_name in ("set_property", "add_property", "remove_property"):
        script_name = _normalize_script_name(raw_op)
        property_name = _normalize_property_name(raw_op)
        scripts, target_label, alias_id = _resolve_script_context(
            parsed, record_type, raw_op
        )
        result["target"] = target_label
        if alias_id is not None:
            result["alias"] = alias_id
        result["script"] = script_name
        result["property"] = property_name
        script_position, script = _find_script(
            scripts, script_name, label=target_label
        )
        del script_position
        properties = script.setdefault("properties", [])
        if not isinstance(properties, list):
            raise _error(
                f"Script {script_name!r} on {target_label} has invalid properties.",
                "invalid_vmad_model",
            )
        prop_position: int | None = None
        existing: dict[str, Any] | None = None
        wanted = property_name.casefold()
        for position, prop in enumerate(properties):
            if isinstance(prop, dict) and str(prop.get("name", "")).casefold() == wanted:
                prop_position = position
                existing = prop
                break
        if op_name == "add_property":
            if existing is not None:
                raise _error(
                    f"Property {property_name!r} already exists on script "
                    f"{script_name!r} ({target_label}).",
                    "property_exists",
                    index=index,
                    script=script_name,
                    property=property_name,
                    target=target_label,
                )
            if "type" not in raw_op or raw_op.get("type") is None:
                raise _error(
                    f"add_property for {property_name!r} needs a type.",
                    "invalid_property_type",
                    index=index,
                    property=property_name,
                )
            type_name = _normalize_type(raw_op.get("type"))
            if type_name != "None" and "value" not in raw_op:
                raise _error(
                    f"add_property for {property_name!r} with type {type_name} needs "
                    "a value.",
                    "invalid_value",
                    index=index,
                    property=property_name,
                    type=type_name,
                )
            internal, display, resolutions = _coerce_value(
                type_name,
                raw_op.get("value"),
                resolve_object=resolve_object,
                label=f"{target_label} script {script_name} property {property_name}",
            )
            status = _normalize_status(
                raw_op.get("status"),
                default=1,
                label="status",
            )
            new_prop = {
                "name": property_name,
                "type": type_name,
                "status": status,
                "value": internal,
            }
            properties.append(new_prop)
            result["old"] = None
            result["new"] = _property_display(
                type_name,
                status,
                internal,
                resolutions=resolutions,
            )
            result["resolvedFormIds"] = resolutions
            result["changed"] = True
            result["summary"] = (
                f"Add {target_label} script {script_name} property "
                f"{property_name} ({type_name}) = {_short_json(display)}"
            )
            return result
        if op_name == "set_property":
            if existing is None or prop_position is None:
                raise _error(
                    f"Property {property_name!r} does not exist on script "
                    f"{script_name!r} ({target_label}); use add_property to create it.",
                    "property_not_found",
                    index=index,
                    script=script_name,
                    property=property_name,
                    target=target_label,
                    properties=[
                        str(prop.get("name"))
                        for prop in properties
                        if isinstance(prop, dict)
                    ],
                )
            old_type = _normalize_type(existing.get("type"), label="existing type")
            old_status = int(existing.get("status", 1))
            old_internal = copy.deepcopy(existing.get("value"))
            old_display = _property_display(
                old_type,
                old_status,
                old_internal,
            )
            type_name = (
                _normalize_type(raw_op.get("type"))
                if raw_op.get("type") is not None
                else old_type
            )
            if "value" in raw_op:
                value_input = raw_op.get("value")
            elif type_name == "None":
                value_input = None
            else:
                raise _error(
                    f"set_property for {property_name!r} needs a value.",
                    "invalid_value",
                    index=index,
                    property=property_name,
                    type=type_name,
                )
            internal, display, resolutions = _coerce_value(
                type_name,
                value_input,
                resolve_object=resolve_object,
                label=f"{target_label} script {script_name} property {property_name}",
            )
            status = (
                _normalize_status(
                    raw_op.get("status"),
                    default=old_status,
                    label="status",
                )
                if "status" in raw_op
                else old_status
            )
            new_prop = {
                "name": existing.get("name", property_name),
                "type": type_name,
                "status": status,
                "value": internal,
            }
            properties[prop_position] = new_prop
            new_display = _property_display(
                type_name,
                status,
                internal,
                resolutions=resolutions,
            )
            result["old"] = old_display
            result["new"] = new_display
            result["resolvedFormIds"] = resolutions
            result["changed"] = old_type != type_name or old_status != status or old_internal != internal
            result["summary"] = (
                f"Set {target_label} script {script_name} property {property_name} "
                f"= {_short_json(display)}"
            )
            return result
        # remove_property
        if existing is None or prop_position is None:
            raise _error(
                f"Property {property_name!r} does not exist on script "
                f"{script_name!r} ({target_label}).",
                "property_not_found",
                index=index,
                script=script_name,
                property=property_name,
                target=target_label,
                properties=[
                    str(prop.get("name"))
                    for prop in properties
                    if isinstance(prop, dict)
                ],
            )
        old_type = _normalize_type(existing.get("type"), label="existing type")
        old_status = int(existing.get("status", 1))
        old_internal = copy.deepcopy(existing.get("value"))
        old_display = _property_display(old_type, old_status, old_internal)
        properties.pop(prop_position)
        result["old"] = old_display
        result["new"] = None
        result["changed"] = True
        result["summary"] = (
            f"Remove {target_label} script {script_name} property {property_name}"
        )
        return result

    if op_name in ("add_alias", "set_alias", "remove_alias"):
        if record_type != "QUST":
            raise _error(
                f"Quest alias operations need a QUST record; this record is "
                f"{record_type or 'unknown'}.",
                "alias_not_supported",
                index=index,
                recordType=record_type,
            )
        alias_raw = raw_op.get("alias")
        if alias_raw is None:
            raise _error(
                f"{op_name} needs an alias id.",
                "invalid_alias",
                index=index,
            )
        alias_id = _normalize_alias_id(alias_raw)
        result["alias"] = alias_id
        result["target"] = _target_label(alias_id)
        if op_name == "add_alias":
            frag = _ensure_fragments_tail(parsed, "QUST")
            aliases = frag.setdefault("aliases", [])
            if not isinstance(aliases, list):
                raise _error("fragments.aliases is invalid.", "invalid_vmad_model")
            for entry in aliases:
                if not isinstance(entry, dict):
                    continue
                obj = entry.get("object")
                if isinstance(obj, dict) and int(obj.get("alias", -1)) == alias_id:
                    raise _error(
                        f"Quest alias {alias_id} already exists in the VMAD.",
                        "alias_exists",
                        index=index,
                        alias=alias_id,
                    )
            version = _int_value(
                raw_op.get("version", 5),
                label="version",
                minimum=2,
                maximum=5,
                code="invalid_alias",
            )
            object_format = _int_value(
                raw_op.get("objectFormat", parsed.get("objectFormat", 2)),
                label="objectFormat",
                minimum=1,
                maximum=2,
                code="invalid_alias",
            )
            object_raw = raw_op.get("objectFormId", raw_op.get("rawFormId", record_form_id))
            object_raw_id = _normalize_alias_object_form_id(
                object_raw,
                label="objectFormId",
            )
            alias_entry = {
                "object": {"rawFormId": object_raw_id, "alias": alias_id},
                "version": version,
                "objectFormat": object_format,
                "scripts": [],
            }
            aliases.append(alias_entry)
            result["old"] = None
            result["new"] = _alias_summary(alias_entry)
            result["changed"] = True
            result["summary"] = f"Add quest alias {alias_id}"
            return result
        aliases, position = _aliases(parsed, "QUST", alias_id)
        alias_entry = aliases[position]
        old_summary = _alias_summary(alias_entry)
        if op_name == "remove_alias":
            aliases.pop(position)
            result["old"] = old_summary
            result["new"] = None
            result["changed"] = True
            result["summary"] = f"Remove quest alias {alias_id}"
            return result
        # set_alias
        changed = False
        if "version" in raw_op:
            alias_entry["version"] = _int_value(
                raw_op.get("version"),
                label="version",
                minimum=2,
                maximum=5,
                code="invalid_alias",
            )
            changed = True
        if "objectFormat" in raw_op:
            alias_entry["objectFormat"] = _int_value(
                raw_op.get("objectFormat"),
                label="objectFormat",
                minimum=1,
                maximum=2,
                code="invalid_alias",
            )
            changed = True
        if "objectFormId" in raw_op or "rawFormId" in raw_op:
            raw_key = "objectFormId" if "objectFormId" in raw_op else "rawFormId"
            raw_value = _normalize_alias_object_form_id(
                raw_op.get(raw_key),
                label=raw_key,
            )
            obj = alias_entry.setdefault("object", {"alias": alias_id})
            if not isinstance(obj, dict):
                raise _error("Alias object data is invalid.", "invalid_vmad_model")
            obj["rawFormId"] = raw_value
            obj.setdefault("alias", alias_id)
            changed = True
        if not changed:
            raise _error(
                f"set_alias for {alias_id} needs version, objectFormat, or "
                "objectFormId.",
                "invalid_operation",
                index=index,
                alias=alias_id,
            )
        result["old"] = old_summary
        result["new"] = _alias_summary(alias_entry)
        result["changed"] = old_summary != result["new"]
        result["summary"] = f"Update quest alias {alias_id}"
        return result

    # Fragment operations
    if op_name == "set_fragment_file":
        if record_type not in FRAGMENT_PARSERS:
            raise _error(
                f"Fragment edits need one of {', '.join(sorted(FRAGMENT_PARSERS))}; "
                f"this record is {record_type or 'unknown'}.",
                "fragment_not_supported",
                index=index,
                recordType=record_type,
            )
        if "fileName" not in raw_op:
            raise _error(
                "set_fragment_file needs fileName.",
                "invalid_fragment",
                index=index,
            )
        file_name = _string_value(
            raw_op.get("fileName"),
            label="fileName",
        )
        frag = _ensure_fragments_tail(parsed, record_type)
        old_display = {
            "fileName": frag.get("fileName"),
            "version": frag.get("version"),
        }
        frag["fileName"] = file_name
        if "version" in raw_op:
            frag["version"] = _int_value(
                raw_op.get("version"),
                label="version",
                minimum=0,
                maximum=255,
                code="invalid_fragment",
            )
        elif frag.get("version") is None:
            frag["version"] = 2
        result["old"] = old_display
        result["new"] = {
            "fileName": frag.get("fileName"),
            "version": frag.get("version"),
        }
        result["changed"] = old_display != result["new"]
        result["summary"] = f"Set fragment file name to {file_name}"
        return result

    if record_type not in FRAGMENT_PARSERS:
        raise _error(
            f"Fragment edits need one of {', '.join(sorted(FRAGMENT_PARSERS))}; "
            f"this record is {record_type or 'unknown'}.",
            "fragment_not_supported",
            index=index,
            recordType=record_type,
        )
    kind, flag = _parse_fragment_kind_value(raw_op, record_type)
    index_value = 0 if kind in KIND_FLAGS else _fragment_index(raw_op, kind, record_type)
    frag = _ensure_fragments_tail(parsed, record_type)
    fragments = frag.setdefault("fragments", [])
    if not isinstance(fragments, list):
        raise _error("fragments.fragments is invalid.", "invalid_vmad_model")
    result["kind"] = kind
    if kind not in KIND_FLAGS:
        result["index"] = index_value
    else:
        result["flag"] = flag
    found = _find_fragment(fragments, kind, index_value, flag)

    if op_name == "add_fragment":
        if found is not None:
            raise _error(
                f"{record_type} {kind} fragment {index_value if flag is None else f'(flag {flag})'} "
                "already exists in the VMAD.",
                "fragment_exists",
                index=index,
                kind=kind,
                fragmentIndex=index_value,
                flag=flag,
            )
        entry = _new_fragment_entry(
            raw_op,
            kind=kind,
            index=index_value,
            flag=flag,
            record_type=record_type,
        )
        fragments.append(entry)
        if flag is not None:
            frag["flags"] = int(frag.get("flags", 0) or 0) | flag
        result["old"] = None
        result["new"] = _fragment_display(entry)
        result["changed"] = True
        result["summary"] = (
            f"Add {record_type} {kind} fragment {_fragment_label(entry)}"
        )
        return result

    if found is None:
        raise _error(
            f"{record_type} {kind} fragment {index_value if flag is None else f'(flag {flag})'} "
            "does not exist in the VMAD.",
            "fragment_not_found",
            index=index,
            kind=kind,
            fragmentIndex=index_value,
            flag=flag,
        )
    position, entry = found
    old_display = _fragment_display(entry)
    if op_name == "remove_fragment":
        fragments.pop(position)
        if flag is not None:
            frag["flags"] = int(frag.get("flags", 0) or 0) & ~flag
        result["old"] = old_display
        result["new"] = None
        result["changed"] = True
        result["summary"] = (
            f"Remove {record_type} {kind} fragment {_fragment_label(entry)}"
        )
        return result
    # set_fragment
    if not any(key in raw_op for key in ("scriptName", "fragmentName", "logEntry", "phaseFlag", "flag")):
        raise _error(
            f"set_fragment for {kind} needs scriptName, fragmentName, logEntry, or "
            "phaseFlag.",
            "invalid_operation",
            index=index,
            kind=kind,
        )
    updated = _new_fragment_entry(
        raw_op,
        kind=kind,
        index=index_value,
        flag=flag,
        record_type=record_type,
        existing=entry,
    )
    fragments[position] = updated
    result["old"] = old_display
    result["new"] = _fragment_display(updated)
    result["changed"] = old_display != result["new"]
    result["summary"] = (
        f"Update {record_type} {kind} fragment {_fragment_label(updated)}"
    )
    return result


def _fragment_label(entry: dict[str, Any]) -> str:
    if entry.get("kind") == "phase":
        index = entry.get("phase", entry.get("index"))
    elif entry.get("kind") == "perk":
        index = entry.get("fragmentIndex", entry.get("index"))
    else:
        index = entry.get("stage", entry.get("index"))
    script = entry.get("scriptName", "")
    fragment = entry.get("fragmentName", "")
    label = f"{index}"
    if script or fragment:
        label += f" ({script}.{fragment})"
    return label


def edit_vmad_bytes(
    current_vmad: bytes | None,
    *,
    record_type: str,
    operations: list[dict[str, Any]],
    resolve_object: Callable[[Any], Any] | None = None,
    record_form_id: int = 0,
) -> dict[str, Any]:
    """Apply VMAD operations to raw VMAD bytes and return the new bytes.

    This is the reusable VMAD editing core. ``current_vmad`` may be None to
    create a minimal VMAD subrecord. Existing bytes must decode and round-trip
    through ``parse_vmad`` and ``encode_vmad`` before any edit; otherwise a
    ``VmadEditError`` is raised with code ``invalid_vmad`` or
    ``vmad_unsupported_layout``.

    Returns vmadBytes, parsedBefore, parsedAfter, operations, changed,
    createdVmad, beforeSummary, afterSummary, and symbolUsages.
    """
    if not isinstance(operations, list) or not operations:
        raise _error(
            "operations must be a non-empty list of VMAD operation objects.",
            "invalid_operation",
        )
    signature = str(record_type or "").strip().upper()
    created_vmad = current_vmad is None
    if current_vmad is None:
        parsed: dict[str, Any] = {
            "version": 5,
            "objectFormat": 2,
            "scripts": [],
            "trailingBytes": 0,
        }
        if signature:
            parsed["recordType"] = signature
        if signature in FRAGMENT_PARSERS:
            parsed["fragments"] = _empty_fragments_model(signature)
        parsed_before = copy.deepcopy(parsed)
    else:
        raw = bytes(current_vmad)
        try:
            parsed_before = parse_vmad(raw, record_type=signature or None)
        except VmadError as exc:
            raise _error(
                f"Malformed VMAD bytes for {signature or 'record'}: {exc}",
                "invalid_vmad",
                recordType=signature,
                reason=str(exc),
            ) from exc
        try:
            canonical = encode_vmad(parsed_before)
        except VmadEditError as exc:
            raise _error(
                f"VMAD bytes for {signature or 'record'} cannot be preserved safely: "
                f"{exc.message}",
                "vmad_unsupported_layout",
                recordType=signature,
                reason=exc.message,
            ) from exc
        if canonical != raw:
            raise _error(
                f"VMAD bytes for {signature or 'record'} do not round-trip safely "
                f"({len(raw)} input bytes, {len(canonical)} canonical bytes). "
                "Refusing to edit this VMAD layout.",
                "vmad_unsupported_layout",
                recordType=signature,
                inputSize=len(raw),
                canonicalSize=len(canonical),
            )
        parsed = copy.deepcopy(parsed_before)
    if not isinstance(parsed.get("scripts"), list):
        raise _error(
            "VMAD model has invalid scripts data.",
            "invalid_vmad",
            recordType=signature,
        )
    operation_results: list[dict[str, Any]] = []
    for index, raw_op in enumerate(operations):
        op_result = _apply_operation(
            parsed,
            raw_op,
            index,
            record_type=signature,
            record_form_id=record_form_id,
            resolve_object=resolve_object,
        )
        operation_results.append(op_result)
    try:
        encoded = encode_vmad(parsed)
    except VmadEditError as exc:
        raise _error(
            f"Edited VMAD could not be encoded: {exc.message}",
            "vmad_encode_failed",
            recordType=signature,
            detail=exc.message,
        ) from exc
    try:
        parsed_after = parse_vmad(encoded, record_type=signature or None)
    except VmadError as exc:
        raise _error(
            f"Edited VMAD does not decode after encoding: {exc}",
            "vmad_encode_failed",
            recordType=signature,
            detail=str(exc),
        ) from exc
    formatted_after = format_vmad(parsed_after)
    before_summary = _vmad_summary(parsed_before)
    after_summary = _vmad_summary(parsed_after)
    changed = (
        created_vmad
        or (current_vmad is not None and bytes(current_vmad) != encoded)
    )
    return {
        "vmadBytes": encoded,
        "parsedBefore": parsed_before,
        "parsedAfter": parsed_after,
        "formattedAfter": formatted_after,
        "operations": operation_results,
        "changed": changed,
        "createdVmad": created_vmad,
        "beforeSummary": before_summary,
        "afterSummary": after_summary,
        "symbolUsages": [],
    }


def _vmad_summary(parsed: dict[str, Any]) -> dict[str, Any]:
    scripts = parsed.get("scripts") or []
    frag = parsed.get("fragments")
    out: dict[str, Any] = {
        "version": int(parsed.get("version", 0)),
        "objectFormat": int(parsed.get("objectFormat", 0)),
        "scriptCount": len(scripts),
        "scriptNames": [
            str(script.get("name")) for script in scripts if isinstance(script, dict)
        ],
        "fragmentCount": 0,
        "aliasCount": 0,
    }
    if isinstance(frag, dict):
        fragments = frag.get("fragments") or []
        aliases = frag.get("aliases") or []
        out["fragmentCount"] = len(fragments)
        out["aliasCount"] = len(aliases)
        out["fragmentFile"] = frag.get("fileName")
        if frag.get("flags") is not None:
            out["fragmentFlags"] = int(frag["flags"])
    return out


# --- Plugin rewrite and plan composition ----------------------------------


_SCHEMA_SUBRECORD_SIGNATURES: dict[str, bytes] = {
    "Editor ID": b"EDID",
    "Virtual Machine Adapter": b"VMAD",
}
_VMAD_SCHEMA_NAME = "Virtual Machine Adapter"
_FALLBACK_VMAD_PREDECESSORS: tuple[bytes, ...] = (b"EDID",)


@lru_cache(maxsize=256)
def _schema_vmad_predecessors(record_type: str) -> tuple[bytes, ...] | None:
    """Return subrecord signatures that precede VMAD in the bethkit schema.

    The schema exposes ordered root subrecord nodes by name. Returning None
    lets callers use the safe Editor ID fallback when the record type is not
    covered, the schema cannot be loaded, or a predecessor has no signature
    mapping.
    """
    signature = str(record_type or "").strip().upper()
    if not signature:
        return None
    try:
        import bethkit as bk
    except Exception:
        return None
    catalog = None
    package = None
    try:
        catalog = bk.SchemaCatalog.embedded()
        package = catalog.package(bk.Game.SKYRIM_SE)
        graph = package.graph()
        record = next(
            (
                item
                for item in graph.records
                if bytes(item.signature).decode("ascii", "replace").upper()
                == signature
            ),
            None,
        )
        if record is None:
            return None
        children = tuple(record.root.children or ())
        vmad_index = next(
            (
                index
                for index, child in enumerate(children)
                if str(getattr(child, "name", "") or "") == _VMAD_SCHEMA_NAME
            ),
            None,
        )
        if vmad_index is None:
            return None
        predecessors: list[bytes] = []
        for child in children[:vmad_index]:
            name = str(getattr(child, "name", "") or "")
            subrecord_signature = _SCHEMA_SUBRECORD_SIGNATURES.get(name)
            if subrecord_signature is None:
                return None
            predecessors.append(subrecord_signature)
        return tuple(predecessors)
    except Exception:
        return None
    finally:
        for item in (package, catalog):
            if item is not None:
                try:
                    item.close()
                except Exception:
                    pass


def _vmad_insert_index(
    subrecords: list[tuple[bytes, bytes]],
    record_type: str,
) -> int:
    """Choose the insertion index for a newly added VMAD subrecord."""
    predecessors = _schema_vmad_predecessors(record_type)
    if predecessors is None:
        predecessors = _FALLBACK_VMAD_PREDECESSORS
    last_predecessor: int | None = None
    for predecessor in predecessors:
        for index, (sub_signature, _payload) in enumerate(subrecords):
            if sub_signature == predecessor:
                last_predecessor = (
                    index if last_predecessor is None else max(last_predecessor, index)
                )
    if last_predecessor is not None:
        return last_predecessor + 1
    return 0


def _find_raw_record(
    plugin: _records.ParsedPlugin,
    raw_form_id: int,
    signature: bytes,
) -> _records.RawRecord:
    for record in _records._iter_records(plugin.children):
        if int(record.form_id) == raw_form_id and bytes(record.signature) == signature:
            return record
    raise _error(
        f"Record {signature.decode('ascii', 'replace')} {hex32(raw_form_id)} could "
        "not be found in the raw plugin tree.",
        "record_not_found",
        formId=hex32(raw_form_id),
    )


def _rewrite_vmad_subrecord(
    current_bytes: bytes,
    *,
    raw_form_id: int,
    signature: str,
    occurrence: int,
    new_vmad: bytes,
    target_name: str,
) -> bytes:
    try:
        plugin = _records.parse_plugin_bytes(current_bytes, name=target_name)
    except EditingError as exc:
        raise _error(
            f"Target plugin could not be parsed: {target_name}",
            "invalid_plugin",
            detail=getattr(exc, "message", str(exc)),
        ) from exc
    record = _find_raw_record(plugin, raw_form_id, signature.encode("ascii"))
    try:
        payload = _records._decompress_record(record)
    except EditingError as exc:
        raise _error(
            f"Target record data could not be read: {exc.message}",
            "invalid_plugin",
            formId=hex32(raw_form_id),
        ) from exc
    subrecords = _records.parse_subrecords(payload)
    indices = [
        index
        for index, (sub_signature, _payload) in enumerate(subrecords)
        if sub_signature == b"VMAD"
    ]
    if not indices:
        if occurrence != 0:
            raise _error(
                f"Record {hex32(raw_form_id)} has no VMAD subrecord at occurrence "
                f"{occurrence}.",
                "vmad_not_found",
                formId=hex32(raw_form_id),
                occurrence=occurrence,
            )
        insert_at = _vmad_insert_index(subrecords, signature)
        subrecords.insert(insert_at, (b"VMAD", new_vmad))
    else:
        if occurrence >= len(indices):
            raise _error(
                f"Record {hex32(raw_form_id)} has {len(indices)} VMAD subrecord(s); "
                f"occurrence {occurrence} is out of range.",
                "invalid_occurrence",
                formId=hex32(raw_form_id),
                occurrence=occurrence,
                count=len(indices),
            )
        position = indices[occurrence]
        subrecords[position] = (b"VMAD", new_vmad)
    new_payload = b"".join(
        sub_signature + struct.pack("<H", len(sub_payload)) + sub_payload
        for sub_signature, sub_payload in subrecords
    )
    if record.compressed:
        compressed = zlib.compress(new_payload)
        record.data = struct.pack("<I", len(new_payload)) + compressed
    else:
        record.data = new_payload
    return plugin.to_bytes()


def _verify_reopened_vmad(
    draft_bytes: bytes,
    *,
    target_name: str,
    raw_form_id: int,
    signature: str,
    expected_vmad: bytes,
) -> None:
    plugin = _field_edit._open_plugin(draft_bytes, target_name)
    try:
        try:
            record = plugin.find_record(raw_form_id)
        except Exception as exc:
            raise _error(
                f"Edited plugin could not find record {hex32(raw_form_id)}: "
                f"{_short_error(exc)}",
                "vmad_verify_failed",
                formId=hex32(raw_form_id),
            ) from exc
        if record is None:
            raise _error(
                f"Record {hex32(raw_form_id)} is missing from the edited plugin.",
                "vmad_verify_failed",
                formId=hex32(raw_form_id),
            )
        sub = record.find_subrecord(b"VMAD")
        if sub is None:
            raise _error(
                f"Edited record {hex32(raw_form_id)} has no VMAD subrecord after the edit.",
                "vmad_verify_failed",
                formId=hex32(raw_form_id),
            )
        raw = bytes(sub.raw_bytes)
        if raw != expected_vmad:
            raise _error(
                f"Edited record {hex32(raw_form_id)} VMAD bytes changed during the "
                "plugin rewrite.",
                "vmad_verify_failed",
                formId=hex32(raw_form_id),
            )
        try:
            parse_vmad(raw, record_type=signature or None)
        except VmadError as exc:
            raise _error(
                f"Edited VMAD does not decode after reopening the plugin: {exc}",
                "vmad_verify_failed",
                formId=hex32(raw_form_id),
                detail=str(exc),
            ) from exc
    finally:
        try:
            plugin.close()
        except Exception:
            pass


def _json_safe_operations(operations: list[Any]) -> list[Any]:
    return copy.deepcopy(operations)


def _decorate_result(result: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    out = dict(result)
    out["vmadEdit"] = report
    out["record"] = report.get("record")
    out["vmadOperations"] = list(report.get("operations") or [])
    out["operationResults"] = list(report.get("operations") or [])
    out["vmadSummary"] = list(report.get("summary") or [])
    out["resolvedFormIds"] = list(report.get("resolvedFormIds") or [])
    out["createdVmad"] = bool(report.get("createdVmad"))
    out["changed"] = bool(report.get("changed"))
    return out


def vmad_edit(
    plugin: str | Path,
    record: Any,
    operations: list[dict[str, Any]],
    *,
    apply: bool = False,
    force: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    resolve_form_id: Callable[[Any], Any] | None = None,
    plan_id: str | None = None,
    occurrence: int = 0,
) -> dict[str, Any]:
    """Plan and optionally apply VMAD script, alias, and fragment edits.

    ``plugin`` is a workspace-relative or absolute plugin path. ``record``
    accepts a FormID or exact EditorID in that plugin. ``operations`` is a
    non-empty list of VMAD operation objects with ``op`` values such as
    ``set_property``, ``add_property``, ``remove_property``, ``add_script``,
    ``remove_script``, ``add_alias``, ``set_alias``, ``remove_alias``,
    ``set_fragment_file``, ``add_fragment``, ``set_fragment``, and
    ``remove_fragment``.

    Pass ``plan_id`` to append this edit to an existing pending plan for the
    same plugin. Symbolic references defined by that plan resolve in object
    property values. The default returns a pending plan and writes nothing.
    ``apply=True`` applies the plan once after validation and keeps a backup.
    """
    if not isinstance(apply, bool):
        raise _error("apply must be true or false.", "invalid_apply")
    if not isinstance(force, bool):
        raise _error("force must be true or false.", "invalid_force")
    if isinstance(occurrence, bool) or not isinstance(occurrence, int) or occurrence < 0:
        raise _error("occurrence must be a non-negative integer.", "invalid_occurrence")
    if not isinstance(operations, list) or not operations:
        raise _error(
            "operations must be a non-empty list of VMAD operation objects.",
            "invalid_operation",
        )

    target = resolve_target_path(plugin, workspace=workspace)
    if target.suffix.lower() not in PLUGIN_SUFFIXES:
        raise _error(
            f"Target must be an .esp, .esm, or .esl plugin: {target}",
            "invalid_plugin_extension",
            targetPath=str(target),
        )
    if target.name.lower() in OFFICIAL_MASTERS:
        raise _error(
            f"Refusing to edit an official master plugin: {target.name}",
            "official_master",
            targetPath=str(target),
        )
    if not target.is_file():
        raise _error(
            f"Target plugin not found: {target}",
            "plugin_not_found",
            targetPath=str(target),
        )

    from .service import load_pending_plan
    from .store import read_draft

    existing_plan: dict[str, Any] | None = None
    if plan_id is not None:
        existing_plan = load_pending_plan(
            plan_id, target_path=target, home=home, workspace=workspace
        )
        current_bytes = read_draft(existing_plan)
    else:
        current_bytes = target.read_bytes()
    if not current_bytes:
        raise _error(
            f"Target plugin is empty: {target}",
            "invalid_plugin",
            targetPath=str(target),
        )

    symbolic_refs = copy.deepcopy(
        list((existing_plan or {}).get("symbolicReferences") or [])
    )
    symbol_usages: list[dict[str, Any]] = []
    symbol_resolver = _field_edit._make_symbol_resolver(symbolic_refs, symbol_usages)

    initial_plugin = _field_edit._open_plugin(current_bytes, target.name)
    try:
        initial_record = _field_edit._find_record(initial_plugin, record)
        raw_form_id = int(initial_record.form_id)
        initial_identity = _field_edit._record_summary(initial_record, target.name)
        signature = str(initial_identity["signature"])
        masters = [str(master) for master in (initial_plugin.masters or [])]
        form_ids = _field_edit._FormIdResolver(
            plugin=initial_plugin,
            plugin_name=target.name,
            masters=masters,
            lookup=resolve_form_id,
            symbol_resolver=symbol_resolver,
        )

        def resolve_object(value: Any) -> Any:
            return form_ids.resolve(value)

        raw_plugin = _records.parse_plugin_bytes(current_bytes, name=target.name)
        raw_record = _find_raw_record(
            raw_plugin,
            raw_form_id,
            signature.encode("ascii"),
        )
        subrecords = _records._record_subrecords(raw_record)
        vmad_indices = [
            index
            for index, (sub_signature, _payload) in enumerate(subrecords)
            if sub_signature == b"VMAD"
        ]
        if not vmad_indices:
            if occurrence != 0:
                raise _error(
                    f"Record {signature} {hex32(raw_form_id)} has no VMAD subrecord.",
                    "vmad_not_found",
                    formId=hex32(raw_form_id),
                    occurrence=occurrence,
                )
            current_vmad: bytes | None = None
        else:
            if occurrence >= len(vmad_indices):
                raise _error(
                    f"Record {signature} {hex32(raw_form_id)} has "
                    f"{len(vmad_indices)} VMAD subrecord(s); occurrence {occurrence} "
                    "is out of range.",
                    "invalid_occurrence",
                    formId=hex32(raw_form_id),
                    occurrence=occurrence,
                    count=len(vmad_indices),
                )
            current_vmad = subrecords[vmad_indices[occurrence]][1]

        edit_result = edit_vmad_bytes(
            current_vmad,
            record_type=signature,
            operations=operations,
            resolve_object=resolve_object,
            record_form_id=raw_form_id,
        )
        new_vmad = edit_result["vmadBytes"]
        if current_vmad is not None and bytes(current_vmad) == new_vmad:
            draft_bytes = bytes(current_bytes)
        else:
            draft_bytes = _rewrite_vmad_subrecord(
                current_bytes,
                raw_form_id=raw_form_id,
                signature=signature,
                occurrence=occurrence,
                new_vmad=new_vmad,
                target_name=target.name,
            )
        _verify_reopened_vmad(
            draft_bytes,
            target_name=target.name,
            raw_form_id=raw_form_id,
            signature=signature,
            expected_vmad=new_vmad,
        )
    finally:
        try:
            initial_plugin.close()
        except Exception:
            pass

    _field_edit._append_symbol_references(
        symbolic_refs,
        symbol_usages,
        kind="vmad_edit",
    )
    operation_results = list(edit_result["operations"])
    resolved_form_ids = [
        resolution
        for operation in operation_results
        for resolution in (operation.get("resolvedFormIds") or [])
    ]
    record_label = f"{signature} {initial_identity['formId']}"
    if initial_identity.get("editorId"):
        record_label += f" ({initial_identity['editorId']})"
    report = {
        "action": "vmad_edit",
        "targetPath": str(target),
        "plugin": target.name,
        "record": initial_identity,
        "signature": signature,
        "formId": initial_identity["formId"],
        "masters": masters,
        "vmadOccurrence": occurrence,
        "createdVmad": bool(edit_result["createdVmad"]),
        "changed": bool(edit_result["changed"]),
        "operationCount": len(operation_results),
        "operations": operation_results,
        "summary": [item["summary"] for item in operation_results],
        "before": edit_result["beforeSummary"],
        "after": edit_result["afterSummary"],
        "resolvedFormIds": resolved_form_ids,
        "symbolicReferences": symbolic_refs,
    }
    metadata = copy.deepcopy(dict((existing_plan or {}).get("metadata") or {}))
    metadata["vmadEdit"] = report

    def decorate(preview: dict[str, Any], combined: dict[str, Any]) -> None:
        report["validation"] = combined
        preview["vmadEdit"] = report
        original_summary = preview.get("summary") or ""
        preview["summary"] = (
            f"{original_summary} Edit VMAD for {record_label}: "
            f"{len(operation_results)} operation(s). "
            + " | ".join(report["summary"])
        ).strip()
        preview["vmadSummary"] = report["summary"]
        preview["validation"] = combined

    if existing_plan is not None:
        combined_operations = list(existing_plan.get("operations") or [])
        combined_operations.extend(_json_safe_operations(operations))
        result = append_plan_step(
            plan_id,
            target_path=target,
            draft_bytes=draft_bytes,
            operations=combined_operations,
            masters=masters,
            form_id_allocations=list(existing_plan.get("formIdAllocations") or []),
            symbolic_references=symbolic_refs,
            metadata=metadata,
            preview_update=decorate,
            home=home,
            workspace=workspace,
            apply=apply,
            force=force,
        )
        return _decorate_result(result, report)

    plan = create_plan(
        target,
        draft_bytes=draft_bytes,
        operations=_json_safe_operations(operations),
        masters=masters,
        symbolic_references=symbolic_refs,
        metadata={"vmadEdit": report},
        home=home,
        workspace=workspace,
    )
    base_findings = list((plan.get("validation") or {}).get("findings") or [])
    combined_validation = validation_result(base_findings)
    report["validation"] = combined_validation
    preview = dict(plan.get("preview") or {})
    decorate(preview, combined_validation)
    updated_plan = update_plan(
        plan["planId"],
        preview=preview,
        validation=combined_validation,
        metadata={"vmadEdit": report},
        home=home,
    )
    if apply:
        applied = apply_plan(
            plan["planId"],
            home=home,
            workspace=workspace,
            force=force,
        )
        try:
            update_plan(
                plan["planId"],
                validation=combined_validation,
                home=home,
            )
        except Exception:
            pass
        applied["validation"] = combined_validation
        return _decorate_result(applied, report)
    return _decorate_result(updated_plan, report)


__all__ = [
    "SUPPORTED_OPERATIONS",
    "VmadEditError",
    "edit_vmad_bytes",
    "encode_vmad",
    "vmad_edit",
]
