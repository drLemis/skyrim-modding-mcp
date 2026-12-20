"""Pure-Python decoder for Skyrim VMAD subrecord data.

VMAD stores the Papyrus scripts attached to a record and the initial values of
their properties. This module parses raw VMAD bytes directly, without using
the generic record schema decoder. It keeps compact, JSON-ready values so
later features (fragments, aliases, search) can build on the same parser.
"""

from __future__ import annotations

import math
import struct
from typing import Any, Callable

PROPERTY_TYPE_NAMES: dict[int, str] = {
    0: "None",
    1: "Object",
    2: "String",
    3: "Int",
    4: "Float",
    5: "Bool",
    11: "ObjectArray",
    12: "StringArray",
    13: "IntArray",
    14: "FloatArray",
    15: "BoolArray",
}

ARRAY_TYPE_IDS = frozenset({11, 12, 13, 14, 15})
OBJECT_TYPE_IDS = frozenset({1, 11})
ARRAY_MIN_ELEMENT_SIZES: dict[int, int] = {
    11: 8,
    12: 2,
    13: 4,
    14: 4,
    15: 1,
}
ARRAY_ELEMENT_TYPE_IDS: dict[int, int] = {
    11: 1,
    12: 2,
    13: 3,
    14: 4,
    15: 5,
}

FRAGMENT_RECORD_TYPES = frozenset({"QUST", "INFO", "SCEN", "PACK", "PERK"})
FRAGMENT_SLOTS: dict[int, tuple[int, str]] = {
    1: (0, "begin"),
    2: (1, "end"),
    4: (2, "change"),
}


class VmadError(ValueError):
    """Raised when bytes do not form a supported Skyrim VMAD subrecord."""


class _Reader:
    __slots__ = ("data", "pos", "end")

    def __init__(self, data: bytes, pos: int = 0, end: int | None = None):
        self.data = data
        self.pos = pos
        self.end = len(data) if end is None else end

    def remaining(self) -> int:
        return self.end - self.pos

    def take(self, size: int) -> bytes:
        if size < 0 or self.pos + size > self.end:
            raise VmadError(
                f"read past end: need {size} bytes, have {self.remaining()}"
            )
        chunk = self.data[self.pos : self.pos + size]
        self.pos += size
        return chunk

    def _unpack(self, fmt: str, size: int) -> Any:
        if self.pos + size > self.end:
            raise VmadError(
                f"read past end: need {size} bytes, have {self.remaining()}"
            )
        value = struct.unpack_from(fmt, self.data, self.pos)[0]
        self.pos += size
        return value

    def u8(self) -> int:
        return self._unpack("<B", 1)

    def u16(self) -> int:
        return self._unpack("<H", 2)

    def u32(self) -> int:
        return self._unpack("<I", 4)

    def i32(self) -> int:
        return self._unpack("<i", 4)

    def f32(self) -> float:
        return self._unpack("<f", 4)

    def wstring(self) -> str:
        size = self.u16()
        raw = self.take(size)
        if b"\x00" in raw:
            raw = raw.split(b"\x00", 1)[0]
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("cp1252", "replace")


def _float_value(value: float) -> float | str:
    if math.isnan(value) or math.isinf(value):
        return str(value)
    return round(value, 6)


def _read_object(r: _Reader, object_format: int) -> dict[str, int]:
    raw = r.take(8)
    if object_format == 1:
        form_id = struct.unpack_from("<I", raw, 0)[0]
        alias = struct.unpack_from("<H", raw, 4)[0]
    else:
        alias = struct.unpack_from("<H", raw, 2)[0]
        form_id = struct.unpack_from("<I", raw, 4)[0]
    return {"rawFormId": form_id, "alias": alias}


def _read_value(r: _Reader, type_id: int, object_format: int) -> Any:
    if type_id == 0:
        return None
    if type_id == 1:
        return _read_object(r, object_format)
    if type_id == 2:
        return r.wstring()
    if type_id == 3:
        return r.i32()
    if type_id == 4:
        return _float_value(r.f32())
    if type_id == 5:
        return bool(r.u8())
    raise VmadError(f"unknown VMAD property type {type_id}")


def _read_array(r: _Reader, type_id: int, object_format: int) -> list[Any]:
    count = r.u32()
    min_size = ARRAY_MIN_ELEMENT_SIZES[type_id]
    if count > r.remaining() // min_size:
        raise VmadError(
            f"array count {count} needs at least {count * min_size} bytes, "
            f"have {r.remaining()}"
        )
    element_type = ARRAY_ELEMENT_TYPE_IDS[type_id]
    return [_read_value(r, element_type, object_format) for _ in range(count)]


def _read_scripts(
    r: _Reader,
    version: int,
    object_format: int,
    script_count: int,
) -> list[dict[str, Any]]:
    scripts: list[dict[str, Any]] = []
    for _ in range(script_count):
        name = r.wstring()
        status = r.u8() if version >= 4 else 0
        property_count = r.u16()
        min_property = 3 + (1 if version >= 4 else 0)
        if property_count > r.remaining() // min_property:
            raise VmadError(
                f"property count {property_count} for script '{name}' exceeds "
                "the remaining VMAD data."
            )
        properties: list[dict[str, Any]] = []
        for _ in range(property_count):
            property_name = r.wstring()
            type_id = r.u8()
            if type_id not in PROPERTY_TYPE_NAMES:
                raise VmadError(
                    f"Unknown VMAD property type {type_id} for '{property_name}'."
                )
            if type_id in ARRAY_TYPE_IDS and version < 5:
                raise VmadError(
                    f"Array property type {type_id} requires VMAD version 5."
                )
            property_status = r.u8() if version >= 4 else 1
            if type_id in ARRAY_TYPE_IDS:
                value = _read_array(r, type_id, object_format)
            else:
                value = _read_value(r, type_id, object_format)
            properties.append(
                {
                    "name": property_name,
                    "type": PROPERTY_TYPE_NAMES[type_id],
                    "status": property_status,
                    "value": value,
                }
            )
        scripts.append(
            {
                "name": name,
                "status": status,
                "properties": properties,
            }
        )
    return scripts


def _normalize_record_type(record_type: str | bytes | None) -> str | None:
    if record_type is None:
        return None
    if isinstance(record_type, (bytes, bytearray)):
        text = bytes(record_type).decode("ascii", "ignore")
    else:
        text = str(record_type)
    text = text.strip().upper()
    return text or None


def _empty_fragments(record_type: str) -> dict[str, Any]:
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


def _parse_qust_fragments(
    r: _Reader,
    object_format: int,
) -> dict[str, Any]:
    tail_version = r.u8()
    fragment_count = r.u16()
    min_fragment = 2 + 2 + 4 + 1 + 2 + 2
    if fragment_count > r.remaining() // min_fragment:
        raise VmadError(
            f"quest fragment count {fragment_count} exceeds the remaining VMAD data."
        )
    file_name = r.wstring()
    fragments: list[dict[str, Any]] = []
    for _ in range(fragment_count):
        stage = r.u16()
        r.u16()  # unused
        log_entry = r.i32()
        r.u8()  # unused marker
        script_name = r.wstring()
        fragment_name = r.wstring()
        fragments.append(
            {
                "kind": "stage",
                "index": stage,
                "stage": stage,
                "logEntry": log_entry,
                "scriptName": script_name,
                "fragmentName": fragment_name,
            }
        )
    alias_count = r.u16()
    aliases: list[dict[str, Any]] = []
    for _ in range(alias_count):
        obj = _read_object(r, object_format)
        alias_version = r.u16()
        alias_format = r.u16()
        if alias_version < 2 or alias_version > 5:
            raise VmadError(
                f"Unsupported alias VMAD version {alias_version}; "
                "only versions 2 through 5 are decoded."
            )
        if alias_format not in (1, 2):
            raise VmadError(
                f"Unsupported alias VMAD object format {alias_format}; "
                "expected 1 or 2."
            )
        script_count = r.u16()
        min_script = 4 + (1 if alias_version >= 4 else 0)
        if script_count > r.remaining() // min_script:
            raise VmadError(
                f"alias script count {script_count} exceeds the remaining VMAD data."
            )
        alias_scripts = _read_scripts(r, alias_version, alias_format, script_count)
        aliases.append(
            {
                "object": obj,
                "version": alias_version,
                "objectFormat": alias_format,
                "scripts": alias_scripts,
            }
        )
    return {
        "recordType": "QUST",
        "version": tail_version,
        "fileName": file_name,
        "fragments": fragments,
        "aliases": aliases,
    }


def _read_flag_fragments(
    r: _Reader,
    flags: int,
    allowed: int,
) -> list[dict[str, Any]]:
    fragments: list[dict[str, Any]] = []
    for bit in sorted(FRAGMENT_SLOTS):
        if not flags & bit:
            continue
        if not allowed & bit:
            raise VmadError(
                f"Unsupported fragment flag bit {bit} in flags 0x{flags:02X}."
            )
        index, kind = FRAGMENT_SLOTS[bit]
        r.u8()  # unused marker
        script_name = r.wstring()
        fragment_name = r.wstring()
        fragments.append(
            {
                "kind": kind,
                "index": index,
                "flag": bit,
                "scriptName": script_name,
                "fragmentName": fragment_name,
            }
        )
    return fragments


def _parse_info_fragments(r: _Reader, object_format: int) -> dict[str, Any]:
    del object_format
    tail_version = r.u8()
    flags = r.u8()
    if flags & ~0x3:
        raise VmadError(
            f"Unsupported dialogue fragment flags 0x{flags:02X}; expected 0x1 or 0x2 bits."
        )
    file_name = r.wstring()
    fragments = _read_flag_fragments(r, flags, 0x3)
    return {
        "recordType": "INFO",
        "version": tail_version,
        "flags": flags,
        "fileName": file_name,
        "fragments": fragments,
    }


def _parse_scen_fragments(r: _Reader, object_format: int) -> dict[str, Any]:
    del object_format
    tail_version = r.u8()
    flags = r.u8()
    if flags & ~0x3:
        raise VmadError(
            f"Unsupported scene fragment flags 0x{flags:02X}; expected 0x1 or 0x2 bits."
        )
    file_name = r.wstring()
    fragments = _read_flag_fragments(r, flags, 0x3)
    phase_count = r.u16()
    min_phase = 1 + 4 + 1 + 2 + 2
    if phase_count > r.remaining() // min_phase:
        raise VmadError(
            f"scene phase fragment count {phase_count} exceeds the remaining VMAD data."
        )
    for _ in range(phase_count):
        phase_flag = r.u8()
        if phase_flag & ~0x3:
            raise VmadError(
                f"Unsupported scene phase fragment flags 0x{phase_flag:02X}; "
                "expected 0x1 or 0x2 bits."
            )
        phase_index = r.u32()
        r.u8()  # unused marker
        script_name = r.wstring()
        fragment_name = r.wstring()
        fragments.append(
            {
                "kind": "phase",
                "index": phase_index,
                "phase": phase_index,
                "phaseFlag": phase_flag,
                "scriptName": script_name,
                "fragmentName": fragment_name,
            }
        )
    return {
        "recordType": "SCEN",
        "version": tail_version,
        "flags": flags,
        "fileName": file_name,
        "fragments": fragments,
    }


def _parse_pack_fragments(r: _Reader, object_format: int) -> dict[str, Any]:
    del object_format
    tail_version = r.u8()
    flags = r.u8()
    if flags & ~0x7:
        raise VmadError(
            f"Unsupported package fragment flags 0x{flags:02X}; expected 0x1, 0x2, or 0x4 bits."
        )
    file_name = r.wstring()
    fragments = _read_flag_fragments(r, flags, 0x7)
    return {
        "recordType": "PACK",
        "version": tail_version,
        "flags": flags,
        "fileName": file_name,
        "fragments": fragments,
    }


def _parse_perk_fragments(r: _Reader, object_format: int) -> dict[str, Any]:
    del object_format
    tail_version = r.u8()
    file_name = r.wstring()
    fragment_count = r.u16()
    min_fragment = 4 + 1 + 2 + 2
    if fragment_count > r.remaining() // min_fragment:
        raise VmadError(
            f"perk fragment count {fragment_count} exceeds the remaining VMAD data."
        )
    fragments: list[dict[str, Any]] = []
    for _ in range(fragment_count):
        fragment_index = r.u32()
        r.u8()  # unused marker
        script_name = r.wstring()
        fragment_name = r.wstring()
        fragments.append(
            {
                "kind": "perk",
                "index": fragment_index,
                "fragmentIndex": fragment_index,
                "scriptName": script_name,
                "fragmentName": fragment_name,
            }
        )
    return {
        "recordType": "PERK",
        "version": tail_version,
        "fileName": file_name,
        "fragments": fragments,
    }


FRAGMENT_PARSERS: dict[str, Callable[[_Reader, int], dict[str, Any]]] = {
    "QUST": _parse_qust_fragments,
    "INFO": _parse_info_fragments,
    "SCEN": _parse_scen_fragments,
    "PACK": _parse_pack_fragments,
    "PERK": _parse_perk_fragments,
}


def parse_vmad(
    data: bytes,
    record_type: str | bytes | None = None,
) -> dict:
    """Parse one raw VMAD subrecord into a compact dictionary.

    The result has version, objectFormat, scripts, and trailingBytes. Each
    script carries name, status, and properties. Each property carries name,
    type, status, and value. Object values stay unresolved as
    {"rawFormId": int, "alias": int}; call format_vmad to resolve them.

    When record_type is one of QUST, INFO, SCEN, PACK, or PERK, the optional
    trailing fragment table is decoded into a fragments dictionary. QUST
    aliases are decoded in the same table. Extra trailing bytes on a supported
    record type raise VmadError.
    """
    raw = bytes(data)
    r = _Reader(raw)
    if r.remaining() < 6:
        raise VmadError("VMAD data is too small to hold a header.")
    version = r.u16()
    if version < 2 or version > 5:
        raise VmadError(
            f"Unsupported VMAD version {version}; only versions 2 through 5 are decoded."
        )
    object_format = r.u16()
    if object_format not in (1, 2):
        raise VmadError(
            f"Unsupported VMAD object format {object_format}; expected 1 or 2."
        )
    script_count = r.u16()
    min_script = 4 + (1 if version >= 4 else 0)
    if script_count > r.remaining() // min_script:
        raise VmadError(
            f"script count {script_count} exceeds the remaining VMAD data."
        )
    scripts = _read_scripts(r, version, object_format, script_count)
    result: dict[str, Any] = {
        "version": version,
        "objectFormat": object_format,
        "scripts": scripts,
        "trailingBytes": r.remaining(),
    }
    signature = _normalize_record_type(record_type)
    if signature:
        result["recordType"] = signature
        if signature in FRAGMENT_PARSERS:
            parser = FRAGMENT_PARSERS[signature]
            if r.remaining() > 0:
                fragments = parser(r, object_format)
                if r.remaining() != 0:
                    raise VmadError(
                        f"{signature} fragment table has {r.remaining()} unexpected "
                        "trailing bytes."
                    )
                result["trailingBytes"] = 0
            else:
                fragments = _empty_fragments(signature)
            result["fragments"] = fragments
    return result


def _hex32(value: int) -> str:
    return f"0x{value & 0xFFFFFFFF:08X}"


def _format_object_value(
    value: Any,
    resolve_formid: Callable[[int, int], dict] | None,
) -> Any:
    if not isinstance(value, dict):
        return None
    raw_form_id = int(value.get("rawFormId", 0))
    alias = int(value.get("alias", 0xFFFF))
    if raw_form_id == 0:
        if alias not in (0, 0xFFFF):
            return {"formId": None, "alias": alias, "resolved": False}
        return None
    resolved = resolve_formid(raw_form_id, alias) if resolve_formid else None
    if resolved is None:
        out: dict[str, Any] = {
            "formId": _hex32(raw_form_id),
            "resolved": False,
        }
    else:
        out = dict(resolved)
    if alias not in (0, 0xFFFF):
        out["alias"] = alias
    return out


def _format_scripts(
    scripts: list[dict],
    resolve_formid: Callable[[int, int], dict] | None,
) -> list[dict[str, Any]]:
    scripts_out: list[dict[str, Any]] = []
    for script in scripts:
        script_item: dict[str, Any] = {"name": script["name"]}
        script_status = int(script.get("status", 0))
        if script_status != 0:
            script_item["status"] = script_status
        properties_out: list[dict[str, Any]] = []
        for prop in script.get("properties", []):
            prop_type = str(prop["type"])
            item: dict[str, Any] = {
                "name": prop["name"],
                "type": prop_type,
            }
            prop_status = int(prop.get("status", 1))
            if prop_status != 1:
                item["status"] = prop_status
            value = prop.get("value")
            if prop_type == "Object":
                item["value"] = _format_object_value(value, resolve_formid)
            elif prop_type == "ObjectArray":
                item["value"] = [
                    _format_object_value(entry, resolve_formid)
                    for entry in (value or [])
                ]
            else:
                item["value"] = value
            properties_out.append(item)
        script_item["properties"] = properties_out
        scripts_out.append(script_item)
    return scripts_out


def _format_fragments(
    entries: list[dict],
) -> list[dict[str, Any]]:
    formatted: list[dict[str, Any]] = []
    for entry in entries:
        item: dict[str, Any] = {
            "kind": str(entry.get("kind", "")),
            "index": int(entry.get("index", 0)),
            "scriptName": str(entry.get("scriptName", "")),
            "fragmentName": str(entry.get("fragmentName", "")),
        }
        for key in ("stage", "logEntry", "phase", "phaseFlag", "flag", "fragmentIndex"):
            if key in entry:
                item[key] = entry[key]
        formatted.append(item)
    return formatted


def _format_alias(
    alias: dict,
    resolve_formid: Callable[[int, int], dict] | None,
) -> dict[str, Any]:
    raw_object = alias.get("object") or {}
    alias_id = int(raw_object.get("alias", 0xFFFF))
    scripts = _format_scripts(alias.get("scripts", []), resolve_formid)
    return {
        "alias": alias_id,
        "object": _format_object_value(raw_object, resolve_formid),
        "version": int(alias.get("version", 0)),
        "objectFormat": int(alias.get("objectFormat", 0)),
        "scriptCount": len(scripts),
        "scripts": scripts,
    }


def format_vmad(
    parsed: dict,
    resolve_formid: Callable[[int, int], dict] | None = None,
) -> dict:
    """Return the public JSON view of a parsed VMAD dictionary.

    resolve_formid receives (rawFormId, alias) and returns the resolved target
    dictionary, or None. Object and object-array values are passed through it.

    Scripts keep the same shape for the record and for quest aliases. Fragment
    entries always include kind, index, scriptName, and fragmentName. Quest
    output groups stage fragments under stageFragments and alias bindings under
    aliases. Dialogue output groups fragments under responseFragments. Scene
    output groups scene-level fragments under sceneFragments and phase fragments
    under phaseFragments. Skyrim VMAD has no objective, topic, or scene-action
    fragment table, so objectiveFragments, topicFragments, and actionFragments
    are explicit empty lists for a stable output shape.
    """
    scripts_out = _format_scripts(parsed.get("scripts", []), resolve_formid)
    out: dict[str, Any] = {
        "version": int(parsed.get("version", 0)),
        "objectFormat": int(parsed.get("objectFormat", 0)),
        "scriptCount": len(scripts_out),
        "scripts": scripts_out,
    }
    fragments_data = parsed.get("fragments")
    if isinstance(fragments_data, dict):
        record_type = str(
            fragments_data.get("recordType") or parsed.get("recordType") or ""
        ).upper()
        entries = _format_fragments(fragments_data.get("fragments", []))
        if fragments_data.get("fileName") is not None:
            out["fragmentFile"] = str(fragments_data["fileName"])
        if fragments_data.get("version") is not None:
            out["fragmentVersion"] = int(fragments_data["version"])
        if fragments_data.get("flags") is not None:
            out["fragmentFlags"] = int(fragments_data["flags"])
        out["fragments"] = entries
        if record_type == "QUST":
            out["stageFragments"] = [
                entry for entry in entries if entry["kind"] == "stage"
            ]
            out["objectiveFragments"] = [
                entry for entry in entries if entry["kind"] == "objective"
            ]
            out["aliases"] = [
                _format_alias(alias, resolve_formid)
                for alias in fragments_data.get("aliases", [])
            ]
        elif record_type == "INFO":
            out["topicFragments"] = [
                entry for entry in entries if entry["kind"] == "topic"
            ]
            out["responseFragments"] = [
                entry for entry in entries if entry["kind"] in ("begin", "end")
            ]
        elif record_type == "SCEN":
            out["sceneFragments"] = [
                entry for entry in entries if entry["kind"] in ("begin", "end")
            ]
            out["phaseFragments"] = [
                entry for entry in entries if entry["kind"] == "phase"
            ]
            out["actionFragments"] = [
                entry for entry in entries if entry["kind"] == "action"
            ]
        elif record_type == "PACK":
            out["packageFragments"] = entries
        elif record_type == "PERK":
            out["perkFragments"] = entries
    return out
