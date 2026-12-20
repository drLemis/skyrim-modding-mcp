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


def parse_vmad(data: bytes) -> dict:
    """Parse one raw VMAD subrecord into a compact dictionary.

    The result has version, objectFormat, scripts, and trailingBytes. Each
    script carries name, status, and properties. Each property carries name,
    type, status, and value. Object values stay unresolved as
    {"rawFormId": int, "alias": int}; call format_vmad to resolve them.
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
    return {
        "version": version,
        "objectFormat": object_format,
        "scripts": scripts,
        "trailingBytes": r.remaining(),
    }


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


def format_vmad(
    parsed: dict,
    resolve_formid: Callable[[int, int], dict] | None = None,
) -> dict:
    """Return the public JSON view of a parsed VMAD dictionary.

    resolve_formid receives (rawFormId, alias) and returns the resolved target
    dictionary, or None. Object and object-array values are passed through it.
    """
    scripts_out: list[dict[str, Any]] = []
    for script in parsed.get("scripts", []):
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
    return {
        "version": int(parsed.get("version", 0)),
        "objectFormat": int(parsed.get("objectFormat", 0)),
        "scriptCount": len(scripts_out),
        "scripts": scripts_out,
    }
