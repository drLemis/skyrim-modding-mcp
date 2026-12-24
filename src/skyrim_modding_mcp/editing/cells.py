"""Cell (CELL) creation for interior and exterior cells with group hierarchy."""

from __future__ import annotations

import math
import struct
from pathlib import Path
from typing import Any, Callable

from ..ids import hex24, hex32, parse_form_id
from . import field_edit as _field_edit
from . import new_records as _new_records
from . import records as _records
from .errors import EditingError
from .paths import EDIT_LOCK, resolve_target_path
from .plugins import OFFICIAL_MASTERS, PLUGIN_SUFFIXES, PluginError
from .service import (
    append_plan_step,
    apply_plan,
    load_pending_plan,
    submit_edit,
    update_plan,
)
from .store import load_plan, read_draft

CELL_SIGNATURE = "CELL"
CELL_SIGNATURE_BYTES = b"CELL"
WORLDSPACE_SIGNATURE = "WRLD"
TOP_GROUP_TYPE = 0
INTERIOR_BLOCK_GROUP_TYPE = 2
INTERIOR_SUBBLOCK_GROUP_TYPE = 3
EXTERIOR_BLOCK_GROUP_TYPE = 4
EXTERIOR_SUBBLOCK_GROUP_TYPE = 5
CELL_CHILDREN_GROUP_TYPE = 6
PERSISTENT_CHILDREN_GROUP_TYPE = 8
TEMPORARY_CHILDREN_GROUP_TYPE = 9
GROUP_REST = b"\x00" * 8
LOCALIZED_FLAG = 0x00000080
MAX_SUBRECORD_BYTES = 0xFFFF
LIGHTING_SIZE = 92
XCLC_SIZE = 12
INTERIOR_FLAG = 0x0001

REFERENCE_SIGNATURES = {
    "worldspace": frozenset({"WRLD"}),
    "lighting_template": frozenset({"LGTM", "NULL"}),
    "water": frozenset({"WATR"}),
    "location": frozenset({"LCTN"}),
    "image_space": frozenset({"IMGS"}),
}
REFERENCE_SUBRECORDS = {
    "lighting_template": "LTMP",
    "water": "XCWT",
    "location": "XLCN",
    "image_space": "XCIM",
}

CELL_SUBRECORD_ORDER = (
    "EDID",
    "FULL",
    "DATA",
    "XCLC",
    "XCLL",
    "LTMP",
    "XCLW",
    "XCWT",
    "XLCN",
    "XCMO",
    "XCIM",
    "XCCM",
    "XEZN",
    "XCAS",
)


class CellCreateError(EditingError):
    """Structured error for cell creation and validation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_cell_create",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


def _error(message: str, code: str = "invalid_cell_create", **details: Any) -> CellCreateError:
    return CellCreateError(message, code=code, **details)


class CellOverrideError(EditingError):
    """Structured error for exterior CELL override operations."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_cell_override",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


def _override_error(
    message: str, code: str = "invalid_cell_override", **details: Any
) -> CellOverrideError:
    return CellOverrideError(message, code=code, **details)


def _canon(key: Any) -> str:
    return str(key).strip().casefold().replace("_", "").replace("-", "").replace(" ", "")


def _int_value(value: Any, label: str, minimum: int, maximum: int, code: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _error(
            f"{label} must be an integer from {minimum} to {maximum}.",
            code,
            field=label,
        )
    if not minimum <= value <= maximum:
        raise _error(
            f"{label} value {value} is outside the range {minimum} to {maximum}.",
            code,
            field=label,
            value=value,
            minimum=minimum,
            maximum=maximum,
        )
    return int(value)


def _float_value(value: Any, label: str, code: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _error(f"{label} must be a finite number.", code, field=label)
    number = float(value)
    if not math.isfinite(number):
        raise _error(f"{label} must be a finite number.", code, field=label)
    try:
        struct.pack("<f", number)
    except (OverflowError, struct.error) as exc:
        raise _error(
            f"{label} value {value!r} does not fit a 32-bit float.",
            code,
            field=label,
        ) from exc
    return number


def _f32(value: Any, label: str, code: str) -> bytes:
    return struct.pack("<f", _float_value(value, label, code))


def _text_bytes(value: Any, label: str, code: str) -> bytes:
    if not isinstance(value, str) or not value.strip():
        raise _error(f"{label} must be a nonempty string.", code, field=label)
    if "\x00" in value:
        raise _error(f"{label} must not contain NUL characters.", code, field=label)
    encoded = value.encode("utf-8") + b"\x00"
    if len(encoded) > MAX_SUBRECORD_BYTES:
        raise _error(f"{label} is too long for a subrecord.", code, field=label)
    return encoded


def _decode_raw_bytes(value: Any, label: str, code: str) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, (list, tuple)):
        result = bytearray()
        for index, item in enumerate(value):
            if isinstance(item, bool) or not isinstance(item, int) or not 0 <= item <= 255:
                raise _error(
                    f"{label} byte at index {index} must be an integer from 0 to 255.",
                    code,
                    field=label,
                    index=index,
                )
            result.append(item)
        return bytes(result)
    if isinstance(value, (dict, str)):
        try:
            return _field_edit._parse_raw_payload(
                value,
                encoding_hint=None,
                index=0,
                signature=label[:4].upper().ljust(4, "X"),
                formid_resolver=None,
            )
        except EditingError as exc:
            raise _error(
                f"{label} raw payload is invalid: {exc.message}",
                code,
                field=label,
                **exc.details,
            ) from exc
    raise _error(
        f"{label} must be bytes, a byte list, or a raw payload object with hex, base64, or bytes.",
        code,
        field=label,
    )


def _fixed_bytes(value: Any, label: str, size: int, code: str) -> bytes:
    raw = _decode_raw_bytes(value, label, code)
    if len(raw) != size:
        raise _error(
            f"{label} must contain exactly {size} bytes; got {len(raw)}.",
            code,
            field=label,
            size=len(raw),
            expectedSize=size,
        )
    return raw


def _normalize_name(name: Any, *, localized: bool) -> bytes:
    if localized:
        if isinstance(name, bool) or not isinstance(name, int) or not 0 <= name <= 0xFFFFFFFF:
            raise _error(
                "Localized plugins store FULL as a 32-bit string table ID; pass name as an integer string ID.",
                "invalid_cell_name",
                field="name",
                localized=True,
            )
        return struct.pack("<I", name)
    if not isinstance(name, str) or not name.strip():
        raise _error(
            "name must be a nonempty display name string.",
            "invalid_cell_name",
            field="name",
        )
    return _text_bytes(name, "name", "invalid_cell_name")


def _normalize_flags(value: Any, *, interior: bool) -> int:
    code = "invalid_cell_flags"
    if value is None:
        clean = INTERIOR_FLAG if interior else 0
    else:
        clean = _int_value(value, "flags", 0, 0xFFFF, code)
    if interior:
        clean |= INTERIOR_FLAG
    elif clean & INTERIOR_FLAG:
        raise _error(
            "Exterior cells cannot set the Is Interior Cell flag (0x1).",
            code,
            field="flags",
            flags=clean,
        )
    return clean


def _color_bytes(value: Any, label: str, code: str) -> bytes:
    if isinstance(value, (list, tuple)):
        if len(value) not in (3, 4):
            raise _error(
                f"{label} must contain three or four color values.",
                code,
                field=label,
            )
        items = list(value)
        if len(items) == 3:
            items.append(0)
    elif isinstance(value, dict):
        mapped: dict[str, Any] = {}
        for key, item in value.items():
            canon = _canon(key)
            if canon in ("red", "r", "0"):
                mapped["red"] = item
            elif canon in ("green", "g", "1"):
                mapped["green"] = item
            elif canon in ("blue", "b", "2"):
                mapped["blue"] = item
            elif canon in ("alpha", "unused", "a", "3"):
                mapped["alpha"] = item
            else:
                raise _error(
                    f"{label} has unknown color key {key!r}.",
                    code,
                    field=label,
                    key=str(key),
                )
        if not {"red", "green", "blue"}.issubset(mapped):
            raise _error(
                f"{label} requires red, green, and blue values.",
                code,
                field=label,
            )
        items = [
            mapped["red"],
            mapped["green"],
            mapped["blue"],
            mapped.get("alpha", 0),
        ]
    else:
        raise _error(
            f"{label} must be a three-or-four item list or a color object.",
            code,
            field=label,
        )
    result = bytearray()
    for index, item in enumerate(items):
        result.append(_int_value(item, f"{label}[{index}]", 0, 255, code))
    return bytes(result)


def _decode_color(raw: bytes, offset: int) -> dict[str, int]:
    return {
        "red": raw[offset],
        "green": raw[offset + 1],
        "blue": raw[offset + 2],
    }


def _decode_lighting(raw: bytes) -> dict[str, Any]:
    fog_near, fog_far, rot_xy, rot_z, fade, clip, power = struct.unpack_from(
        "<ffiifff", raw, 12
    )
    fog_max, fade_begin, fade_end, inherits = struct.unpack_from("<fffI", raw, 76)
    return {
        "ambientColor": _decode_color(raw, 0),
        "directionalColor": _decode_color(raw, 4),
        "fogColorNear": _decode_color(raw, 8),
        "fogNear": struct.unpack_from("<f", raw, 12)[0],
        "fogFar": struct.unpack_from("<f", raw, 16)[0],
        "directionalRotation": {"xy": int(rot_xy), "z": int(rot_z)},
        "directionalFade": struct.unpack_from("<f", raw, 28)[0],
        "fogClipDistance": struct.unpack_from("<f", raw, 32)[0],
        "fogPower": struct.unpack_from("<f", raw, 36)[0],
        "fogColorFar": _decode_color(raw, 72),
        "fogMax": fog_max,
        "lightFadeBegin": fade_begin,
        "lightFadeEnd": fade_end,
        "inherits": int(inherits),
        "hex": raw.hex(),
    }


_LIGHTING_FLOAT_OFFSETS = {
    "fognear": ("fogNear", 12),
    "fogfar": ("fogFar", 16),
    "directionalfade": ("directionalFade", 28),
    "fogclipdistance": ("fogClipDistance", 32),
    "fogpower": ("fogPower", 36),
    "fogmax": ("fogMax", 76),
    "lightfadebegin": ("lightFadeBegin", 80),
    "lightfadeend": ("lightFadeEnd", 84),
}
_LIGHTING_COLOR_OFFSETS = {
    "ambientcolor": ("ambientColor", 0),
    "directionalcolor": ("directionalColor", 4),
    "fogcolornear": ("fogColorNear", 8),
    "fogcolorfar": ("fogColorFar", 72),
}


def _normalize_lighting(value: Any) -> tuple[bytes, dict[str, Any]] | tuple[None, None]:
    if value is None:
        return None, None
    code = "invalid_lighting"
    if isinstance(value, dict) and not any(
        key in value for key in ("hex", "base64", "bytes", "text", "ascii", "encoding")
    ):
        raw = bytearray(LIGHTING_SIZE)
        seen: set[str] = set()
        for key, item in value.items():
            canon = _canon(key)
            if canon in _LIGHTING_COLOR_OFFSETS:
                name, offset = _LIGHTING_COLOR_OFFSETS[canon]
                raw[offset : offset + 4] = _color_bytes(item, f"lighting.{name}", code)
                seen.add(name)
            elif canon in _LIGHTING_FLOAT_OFFSETS:
                name, offset = _LIGHTING_FLOAT_OFFSETS[canon]
                struct.pack_into(
                    "<f", raw, offset, _float_value(item, f"lighting.{name}", code)
                )
                seen.add(name)
            elif canon in ("directionalrotationxy", "rotxy"):
                clean = _int_value(
                    item,
                    "lighting.directionalRotationXY",
                    -0x80000000,
                    0x7FFFFFFF,
                    code,
                )
                struct.pack_into("<i", raw, 20, clean)
                seen.add("directionalRotationXY")
            elif canon in ("directionalrotationz", "rotz"):
                clean = _int_value(
                    item,
                    "lighting.directionalRotationZ",
                    -0x80000000,
                    0x7FFFFFFF,
                    code,
                )
                struct.pack_into("<i", raw, 24, clean)
                seen.add("directionalRotationZ")
            elif canon == "directionalrotation":
                if not isinstance(item, dict):
                    raise _error(
                        "lighting.directionalRotation must be an object with xy and z.",
                        code,
                        field="lighting.directionalRotation",
                    )
                for sub_key, sub_value in item.items():
                    sub_canon = _canon(sub_key)
                    if sub_canon == "xy":
                        struct.pack_into(
                            "<i",
                            raw,
                            20,
                            _int_value(
                                sub_value,
                                "lighting.directionalRotation.xy",
                                -0x80000000,
                                0x7FFFFFFF,
                                code,
                            ),
                        )
                        seen.add("directionalRotationXY")
                    elif sub_canon == "z":
                        struct.pack_into(
                            "<i",
                            raw,
                            24,
                            _int_value(
                                sub_value,
                                "lighting.directionalRotation.z",
                                -0x80000000,
                                0x7FFFFFFF,
                                code,
                            ),
                        )
                        seen.add("directionalRotationZ")
                    else:
                        raise _error(
                            f"lighting.directionalRotation has unknown key {sub_key!r}.",
                            code,
                            field="lighting.directionalRotation",
                        )
            elif canon == "ambientcolors":
                raw[40:72] = _fixed_bytes(
                    item, "lighting.ambientColors", 32, code
                )
                seen.add("ambientColors")
            elif canon == "inherits":
                clean = _int_value(item, "lighting.inherits", 0, 0xFFFFFFFF, code)
                struct.pack_into("<I", raw, 88, clean)
                seen.add("inherits")
            else:
                raise _error(
                    f"lighting has unknown key {key!r}.",
                    code,
                    field="lighting",
                    key=str(key),
                )
        payload = bytes(raw)
    else:
        payload = _fixed_bytes(value, "lighting", LIGHTING_SIZE, code)
    return payload, _decode_lighting(payload)


def _parse_grid_input(
    grid: Any,
    grid_x: Any,
    grid_y: Any,
    grid_flags: Any,
) -> dict[str, int] | None:
    code = "invalid_grid"
    if grid is None and grid_x is None and grid_y is None and grid_flags is None:
        return None
    if grid is not None:
        if grid_x is not None or grid_y is not None or grid_flags is not None:
            raise _error(
                "Pass either grid or grid_x/grid_y/grid_flags, not both.",
                code,
                field="grid",
            )
        if not isinstance(grid, dict):
            raise _error(
                "grid must be an object with x, y, and optional flags.",
                code,
                field="grid",
            )
        values: dict[str, Any] = {}
        for key, item in grid.items():
            canon = _canon(key)
            if canon == "x":
                values["x"] = item
            elif canon == "y":
                values["y"] = item
            elif canon in ("flags", "landflags", "gridflags"):
                values["flags"] = item
            else:
                raise _error(
                    f"grid has unknown key {key!r}. Use x, y, and optional flags.",
                    code,
                    field="grid",
                    key=str(key),
                )
        if "x" not in values or "y" not in values:
            raise _error(
                "grid requires both x and y coordinates.",
                code,
                field="grid",
            )
        x_value = values["x"]
        y_value = values["y"]
        flags_value = values.get("flags", 0)
    else:
        if (grid_x is None) != (grid_y is None):
            raise _error(
                "grid_x and grid_y must be provided together.",
                code,
                field="grid",
            )
        if grid_x is None and grid_y is None:
            return None
        x_value = grid_x
        y_value = grid_y
        flags_value = grid_flags if grid_flags is not None else 0
    return {
        "x": _int_value(x_value, "grid.x", -0x8000, 0x7FFF, code),
        "y": _int_value(y_value, "grid.y", -0x8000, 0x7FFF, code),
        "flags": _int_value(flags_value, "grid.flags", 0, 0xFF, code),
    }


def build_cell_subrecords(
    *,
    name: Any = None,
    flags: Any = None,
    interior: bool = False,
    grid_x: Any = None,
    grid_y: Any = None,
    grid_flags: Any = None,
    lighting: Any = None,
    lighting_template: Any = None,
    water_height: Any = None,
    water: Any = None,
    location: Any = None,
    image_space: Any = None,
    localized: bool = False,
    include_default_flags: bool = True,
) -> tuple[list[tuple[str, Any]], dict[str, Any]]:
    """Build CELL subrecord specs and a normalized report.

    The returned list contains ``(signature, payload)`` pairs in canonical CELL
    subrecord order. FormID references use ``{"formid": value}`` so the
    record-creation resolver can resolve them and add required masters.
    ``EDID`` is applied by the record creator and is not part of the returned
    specs.
    """
    if not isinstance(interior, bool):
        raise _error("interior must be true or false.", "invalid_cell_placement")
    specs: list[tuple[str, Any]] = []
    report: dict[str, Any] = {
        "name": None,
        "flags": None,
        "interior": interior,
        "grid": None,
        "lighting": None,
        "waterHeight": None,
        "references": {},
        "fields": {},
    }

    if name is not None:
        full = _normalize_name(name, localized=localized)
        specs.append(("FULL", full))
        report["name"] = name
        report["fields"]["FULL"] = {
            "hex": full.hex(),
            **({"text": name} if isinstance(name, str) else {"stringId": name}),
        }

    if include_default_flags or flags is not None or interior:
        clean_flags = _normalize_flags(flags, interior=interior)
        specs.append(("DATA", struct.pack("<H", clean_flags)))
        report["flags"] = clean_flags
        report["fields"]["DATA"] = {
            "value": clean_flags,
            "hex": struct.pack("<H", clean_flags).hex(),
        }
    else:
        clean_flags = 0

    grid_report = None
    if interior:
        if grid_x is not None or grid_y is not None or grid_flags not in (None, 0):
            raise _error(
                "Interior cells do not use grid coordinates.",
                "invalid_grid",
                field="grid",
            )
    else:
        x = _int_value(grid_x, "grid.x", -0x8000, 0x7FFF, "invalid_grid")
        y = _int_value(grid_y, "grid.y", -0x8000, 0x7FFF, "invalid_grid")
        land_flags = _int_value(
            grid_flags if grid_flags is not None else 0,
            "grid.flags",
            0,
            0xFF,
            "invalid_grid",
        )
        payload = struct.pack("<iiBxxx", x, y, land_flags)
        specs.append(("XCLC", payload))
        grid_report = {
            "x": x,
            "y": y,
            "flags": land_flags,
            "hex": payload.hex(),
        }
        report["grid"] = grid_report
        report["fields"]["XCLC"] = grid_report

    lighting_payload, lighting_report = _normalize_lighting(lighting)
    if lighting_payload is not None:
        specs.append(("XCLL", lighting_payload))
        report["lighting"] = lighting_report
        report["fields"]["XCLL"] = lighting_report

    if lighting_template is not None:
        specs.append(("LTMP", {"formid": lighting_template}))
        report["references"]["lightingTemplate"] = lighting_template

    if water_height is not None:
        payload = _f32(water_height, "water_height", "invalid_water_height")
        specs.append(("XCLW", payload))
        value = struct.unpack("<f", payload)[0]
        report["waterHeight"] = value
        report["fields"]["XCLW"] = {"value": value, "hex": payload.hex()}

    if water is not None:
        specs.append(("XCWT", {"formid": water}))
        report["references"]["water"] = water

    if location is not None:
        specs.append(("XLCN", {"formid": location}))
        report["references"]["location"] = location

    if image_space is not None:
        specs.append(("XCIM", {"formid": image_space}))
        report["references"]["imageSpace"] = image_space

    return specs, report


def _overlay_template_subrecords(
    existing: list[tuple[bytes, bytes]],
    specs: list[tuple[str, Any]],
    *,
    drop: frozenset[str] = frozenset(),
) -> list[tuple[str, Any]]:
    """Merge cell overrides into template subrecords in CELL order."""
    desired: dict[str, list[Any]] = {}
    for signature, payload in specs:
        desired.setdefault(signature.upper(), []).append(payload)
    existing_by_signature: dict[str, list[bytes]] = {}
    unknown: list[tuple[str, Any]] = []
    for signature, payload in existing:
        signature_text = signature.decode("ascii", "replace").upper()
        if signature_text in CELL_SUBRECORD_ORDER:
            if signature_text not in drop:
                existing_by_signature.setdefault(signature_text, []).append(payload)
        else:
            unknown.append((signature_text, payload))
    result: list[tuple[str, Any]] = []
    for signature in CELL_SUBRECORD_ORDER:
        payloads = desired.get(signature)
        if payloads is None:
            payloads = existing_by_signature.get(signature, [])
        for payload in payloads:
            result.append((signature, payload))
    result.extend(unknown)
    for signature, payloads in desired.items():
        if signature not in CELL_SUBRECORD_ORDER:
            for payload in payloads:
                result.append((signature, payload))
    return result


def _record_signature(record: _records.RawRecord) -> str:
    return record.signature.decode("ascii", "replace").upper()


def _derive_editor_id(name: Any) -> str | None:
    if not isinstance(name, str):
        return None
    cleaned = "".join(ch for ch in name if ch.isalnum() or ch in ("_", "-"))
    return cleaned or None


def _entry_raw_form_id(entry: dict[str, Any]) -> int | None:
    raw = entry.get("rawFormId")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw & 0xFFFFFFFF
    for key in ("formId", "formid"):
        value = entry.get(key)
        if isinstance(value, str):
            parsed = parse_form_id(value)
            if parsed is not None:
                return int(parsed) & 0xFFFFFFFF
        elif isinstance(value, int) and not isinstance(value, bool):
            return value & 0xFFFFFFFF
    return None


def _resolve_reference(
    value: Any,
    field: str,
    *,
    target_name: str,
    base_plugin: _records.ParsedPlugin,
    symbolic_refs: list[Any],
    lookup: Callable[[Any], Any] | None,
) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise _error(
            f"{field} reference must be a FormID, EditorID, plugin:FormID string, or $symbol.",
            "invalid_reference",
            field=field,
        )
    expected = REFERENCE_SIGNATURES[field]
    if isinstance(value, int):
        numeric = value & 0xFFFFFFFF
        text = None
        explicit_plugin = None
    else:
        text = value.strip()
        if not text:
            raise _error(
                f"{field} reference is empty.",
                "invalid_reference",
                field=field,
            )
        if text.startswith("$"):
            entry = next(
                (
                    item
                    for item in symbolic_refs
                    if isinstance(item, dict) and item.get("symbol") == text
                ),
                None,
            )
            if entry is None:
                raise _error(
                    f"{field} reference {text} is not defined in this plan.",
                    "unknown_symbol",
                    field=field,
                    symbol=text,
                )
            signature = str(entry.get("signature") or "").upper()
            if signature and signature not in expected:
                raise _error(
                    f"{field} reference {text} resolves to {signature}, expected {' or '.join(sorted(expected))}.",
                    "invalid_reference_type",
                    field=field,
                    symbol=text,
                    signature=signature,
                    expected=list(sorted(expected)),
                )
            raw = _entry_raw_form_id(entry)
            if raw is None:
                raise _error(
                    f"{field} reference {text} does not have a resolved FormID yet.",
                    "invalid_reference",
                    field=field,
                    symbol=text,
                )
            origin = str(entry.get("origin") or entry.get("plugin") or target_name)
            if origin.casefold() == target_name.casefold():
                origin = target_name
            return {
                "value": value,
                "source": "symbol",
                "symbol": text,
                "signature": signature or None,
                "origin": origin,
                "objectId": raw & 0xFFFFFF,
                "rawFormId": raw,
                "editorId": entry.get("editorId"),
            }
        explicit_plugin = None
        numeric_text: Any = text
        if not text.lower().startswith("formid:") and ":" in text:
            left, right = text.split(":", 1)
            explicit_plugin = left.strip() or None
            numeric_text = right.strip()
        elif text.lower().startswith("formid:"):
            numeric_text = text.split(":", 1)[1].strip()
        parsed = parse_form_id(numeric_text) if not isinstance(numeric_text, int) else numeric_text
        if parsed is None:
            lookup_result: Any = None
            if lookup is not None:
                try:
                    lookup_result = lookup(text)
                except Exception:
                    lookup_result = None
            if isinstance(lookup_result, dict):
                row = (
                    lookup_result.get("record")
                    if isinstance(lookup_result.get("record"), dict)
                    else lookup_result
                )
                signature = row.get("signature") or lookup_result.get("signature")
                origin = row.get("origin") or lookup_result.get("origin")
                object_id = row.get("object_id", lookup_result.get("object_id"))
                if origin is not None and object_id is not None:
                    signature_text = str(signature).upper() if signature else None
                    if signature_text and signature_text not in expected:
                        raise _error(
                            f"{field} reference {value!r} resolves to {signature_text}, expected {' or '.join(sorted(expected))}.",
                            "invalid_reference_type",
                            field=field,
                            value=value,
                            signature=signature_text,
                            expected=list(sorted(expected)),
                        )
                    return {
                        "value": value,
                        "source": "index",
                        "origin": str(origin),
                        "objectId": int(object_id) & 0xFFFFFF,
                        "signature": signature_text,
                        "editorId": row.get("editor_id", row.get("editorId")),
                    }
            wanted = text.casefold()
            local_record = next(
                (
                    record
                    for record in _records._iter_records(base_plugin.children)
                    if (_records._record_editor_id(record) or "").casefold() == wanted
                ),
                None,
            )
            if local_record is None:
                raise _error(
                    f"{field} reference {value!r} was not found in {target_name} or the active index.",
                    "reference_not_found",
                    field=field,
                    value=value,
                    plugin=target_name,
                )
            signature = _record_signature(local_record)
            if signature not in expected:
                raise _error(
                    f"{field} reference {value!r} resolves to {signature}, expected {' or '.join(sorted(expected))}.",
                    "invalid_reference_type",
                    field=field,
                    value=value,
                    signature=signature,
                    expected=list(sorted(expected)),
                )
            return {
                "value": value,
                "source": "plugin",
                "origin": target_name,
                "objectId": local_record.form_id & 0xFFFFFF,
                "signature": signature,
                "editorId": _records._record_editor_id(local_record),
            }
        numeric = int(parsed) & 0xFFFFFFFF

    if explicit_plugin:
        origin = explicit_plugin
    else:
        high = (numeric >> 24) & 0xFF
        if high < len(base_plugin.masters):
            origin = base_plugin.masters[high]
        else:
            origin = target_name
    object_id = numeric & 0xFFFFFF
    if origin.casefold() == target_name.casefold():
        self_slot = len(base_plugin.masters)
        local_record = None
        for record in _records._iter_records(base_plugin.children):
            if (
                (record.form_id & 0xFFFFFF) == object_id
                and ((record.form_id >> 24) & 0xFF) == self_slot
            ):
                local_record = record
                break
        if local_record is None:
            raise _error(
                f"{field} reference {value!r} does not exist in {target_name}.",
                "reference_not_found",
                field=field,
                value=value,
                plugin=target_name,
            )
        signature = _record_signature(local_record)
        if signature not in expected:
            raise _error(
                f"{field} reference {value!r} resolves to {signature}, expected {' or '.join(sorted(expected))}.",
                "invalid_reference_type",
                field=field,
                value=value,
                signature=signature,
                expected=list(sorted(expected)),
            )
        return {
            "value": value,
            "source": "plugin",
            "origin": target_name,
            "objectId": object_id,
            "signature": signature,
            "editorId": _records._record_editor_id(local_record),
        }
    return {
        "value": value,
        "source": "master",
        "origin": origin,
        "objectId": object_id,
        "resolved": False,
    }


def _worldspace_raw_id(
    lookup: dict[str, Any],
    masters: list[str],
    target_name: str,
) -> int:
    origin = str(lookup.get("origin") or "")
    if not origin:
        raise _error(
            "Worldspace reference has no resolved origin plugin.",
            "invalid_reference",
            field="worldspace",
        )
    object_id = int(lookup.get("objectId") or 0) & 0xFFFFFF
    if origin.casefold() == target_name.casefold():
        slot = len(masters)
    else:
        slot = _records._master_index(list(masters), origin)
        if slot is None:
            raise _error(
                f"Worldspace reference requires missing master {origin}.",
                "reference_missing_master",
                field="worldspace",
                master=origin,
            )
    if slot > 0xFF:
        raise _error(
            "Target plugin has too many masters to store a worldspace FormID.",
            "form_id_overflow",
        )
    return ((slot & 0xFF) << 24) | object_id


def _block_coords(x: int, y: int, size: int) -> tuple[int, int]:
    return y // size, x // size


def _label_bytes_for_form_id(raw_form_id: int) -> bytes:
    return struct.pack("<I", int(raw_form_id) & 0xFFFFFFFF)


def _make_placer(
    *,
    target_name: str,
    interior: bool,
    block: int,
    subblock: int,
    grid: dict[str, int] | None,
    worldspace_lookup: dict[str, Any] | None,
) -> Callable[[_records.ParsedPlugin, _records.RawRecord, int], None]:
    def place(
        working: _records.ParsedPlugin,
        record: _records.RawRecord,
        cell_raw_form_id: int,
    ) -> None:
        if interior:
            top = _records._find_or_create_group(
                working.children,
                label=CELL_SIGNATURE_BYTES,
                group_type=TOP_GROUP_TYPE,
                rest=GROUP_REST,
            )
            block_group = _records._find_or_create_group(
                top.children,
                label=struct.pack("<I", block),
                group_type=INTERIOR_BLOCK_GROUP_TYPE,
                rest=GROUP_REST,
            )
            parent = _records._find_or_create_group(
                block_group.children,
                label=struct.pack("<I", subblock),
                group_type=INTERIOR_SUBBLOCK_GROUP_TYPE,
                rest=GROUP_REST,
            )
        else:
            assert grid is not None and worldspace_lookup is not None
            worldspace_raw = _worldspace_raw_id(
                worldspace_lookup, working.masters, target_name
            )
            top = _records._find_or_create_group(
                working.children,
                label=WORLDSPACE_SIGNATURE.encode("ascii"),
                group_type=TOP_GROUP_TYPE,
                rest=GROUP_REST,
            )
            world_children = _records._find_or_create_group(
                top.children,
                label=_label_bytes_for_form_id(worldspace_raw),
                group_type=1,
                rest=GROUP_REST,
            )
            block_y, block_x = _block_coords(grid["x"], grid["y"], 32)
            block_group = _records._find_or_create_group(
                world_children.children,
                label=struct.pack("<hh", block_y, block_x),
                group_type=EXTERIOR_BLOCK_GROUP_TYPE,
                rest=GROUP_REST,
            )
            sub_y, sub_x = _block_coords(grid["x"], grid["y"], 8)
            parent = _records._find_or_create_group(
                block_group.children,
                label=struct.pack("<hh", sub_y, sub_x),
                group_type=EXTERIOR_SUBBLOCK_GROUP_TYPE,
                rest=GROUP_REST,
            )
        parent.children.append(record)
        children_label = _label_bytes_for_form_id(cell_raw_form_id)
        parent.children.append(
            _records.RawGroup(
                label=children_label,
                group_type=CELL_CHILDREN_GROUP_TYPE,
                rest=GROUP_REST,
                children=[
                    _records.RawGroup(
                        label=children_label,
                        group_type=PERSISTENT_CHILDREN_GROUP_TYPE,
                        rest=GROUP_REST,
                        children=[],
                    ),
                    _records.RawGroup(
                        label=children_label,
                        group_type=TEMPORARY_CHILDREN_GROUP_TYPE,
                        rest=GROUP_REST,
                        children=[],
                    ),
                ],
            )
        )

    return place


def _group_info(
    group_type: int,
    label: bytes,
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    info: dict[str, Any] = {
        "id": {
            2: "interior_block",
            3: "interior_subblock",
            4: "exterior_block",
            5: "exterior_subblock",
            6: "cell_children",
            8: "persistent_children",
            9: "temporary_children",
            1: "worldspace_children",
            0: "record_group",
        }.get(group_type, f"group_{group_type}"),
        "groupType": group_type,
        "type": group_type,
        "labelHex": label.hex(),
        "labelBytes": list(label),
    }
    if group_type in (1, 6, 8, 9):
        raw = int.from_bytes(label, "little")
        info["labelFormId"] = hex32(raw)
        info["rawLabelFormId"] = raw
    elif group_type in (2, 3):
        info["label"] = int.from_bytes(label, "little")
    elif group_type in (4, 5):
        first, second = struct.unpack("<hh", label)
        info["label"] = {"y": first, "x": second}
    else:
        text = label.decode("ascii", "replace").rstrip("\x00")
        info["label"] = text
    if extra:
        info.update(extra)
    return info


def _build_group_structure(
    *,
    interior: bool,
    raw_form_id: int,
    block: int,
    subblock: int,
    grid: dict[str, int] | None,
    worldspace_raw: int | None,
) -> dict[str, Any]:
    cell_label = _label_bytes_for_form_id(raw_form_id)
    cell_children = _group_info(
        CELL_CHILDREN_GROUP_TYPE, cell_label, extra={"empty": True}
    )
    structure: dict[str, Any] = {
        "cellChildren": cell_children,
        "childrenGroup": cell_children,
        "persistentChildren": _group_info(
            PERSISTENT_CHILDREN_GROUP_TYPE, cell_label, extra={"empty": True}
        ),
        "temporaryChildren": _group_info(
            TEMPORARY_CHILDREN_GROUP_TYPE, cell_label, extra={"empty": True}
        ),
    }
    if interior:
        structure.update(
            {
                "recordGroup": {"label": "CELL", "type": TOP_GROUP_TYPE},
                "interiorBlock": _group_info(
                    INTERIOR_BLOCK_GROUP_TYPE, struct.pack("<I", block)
                ),
                "interiorSubblock": _group_info(
                    INTERIOR_SUBBLOCK_GROUP_TYPE, struct.pack("<I", subblock)
                ),
            }
        )
    else:
        assert grid is not None and worldspace_raw is not None
        block_y, block_x = _block_coords(grid["x"], grid["y"], 32)
        sub_y, sub_x = _block_coords(grid["x"], grid["y"], 8)
        structure.update(
            {
                "recordGroup": {"label": "WRLD", "type": TOP_GROUP_TYPE},
                "worldspaceChildren": _group_info(
                    1,
                    _label_bytes_for_form_id(worldspace_raw),
                    extra={
                        "labelFormId": hex32(worldspace_raw),
                        "worldspaceRawFormId": worldspace_raw,
                    },
                ),
                "exteriorBlock": _group_info(
                    EXTERIOR_BLOCK_GROUP_TYPE,
                    struct.pack("<hh", block_y, block_x),
                    extra={"coordinates": {"x": block_x, "y": block_y}},
                ),
                "exteriorSubblock": _group_info(
                    EXTERIOR_SUBBLOCK_GROUP_TYPE,
                    struct.pack("<hh", sub_y, sub_x),
                    extra={"coordinates": {"x": sub_x, "y": sub_y}},
                ),
            }
        )
    return structure


def _find_record_with_path(
    plugin: _records.ParsedPlugin, raw_form_id: int
) -> tuple[_records.RawRecord, list[_records.RawGroup], list[Any], int] | None:
    def walk(
        children: list[Any], path: list[_records.RawGroup]
    ) -> tuple[_records.RawRecord, list[_records.RawGroup], list[Any], int] | None:
        for index, child in enumerate(children):
            if isinstance(child, _records.RawGroup):
                found = walk(child.children, path + [child])
                if found is not None:
                    return found
            elif child.form_id == raw_form_id and child.signature == CELL_SIGNATURE_BYTES:
                return child, path, children, index
        return None

    return walk(plugin.children, [])


def _snapshot_values(snapshot: Any) -> dict[str, Any]:
    values: dict[str, Any] = {}

    def collect(value: Any) -> None:
        kind = getattr(value, "kind", None)
        if kind == "struct":
            for child in value.fields:
                collect(child.value)
        elif kind == "array":
            for item in value.items:
                collect(item)
        else:
            path = getattr(value, "schema_path", None)
            if path:
                values[str(path)] = value.value

    for field in snapshot.fields:
        collect(field.value)
    return values


def _lookup_suffix(values: dict[str, Any], suffix: str) -> Any:
    for path, value in values.items():
        if path.endswith(suffix):
            return value
    return None


def _verify_cell_draft(
    draft: bytes,
    *,
    target_name: str,
    raw_form_id: int,
    interior: bool,
    block: int,
    subblock: int,
    grid: dict[str, int] | None,
    worldspace_raw: int | None,
    expected_editor_id: str | None,
    expected_name: Any,
    localized: bool,
    expected_flags: int,
    expected_lighting_hex: str | None,
    expected_water_height: tuple[float, bytes] | None,
    reference_lookups: dict[str, dict[str, Any]],
    masters_after: list[str],
) -> dict[str, Any]:
    try:
        parsed = _records.parse_plugin_bytes(draft, name=target_name)
    except EditingError as exc:
        raise _error(
            f"Staged cell draft could not be reopened: {exc.message}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    found = _find_record_with_path(parsed, raw_form_id)
    if found is None:
        raise _error(
            "Staged draft is missing the created CELL record.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )
    _record, ancestors, parent_children, record_index = found
    if interior:
        if len(ancestors) < 3:
            raise _error(
                "Created interior CELL is not nested in interior block and sub-block groups.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
            )
        top, block_group, subblock_group = ancestors[-3:]
        if (
            top.group_type != TOP_GROUP_TYPE
            or top.label != CELL_SIGNATURE_BYTES
            or block_group.group_type != INTERIOR_BLOCK_GROUP_TYPE
            or block_group.label != struct.pack("<I", block)
            or subblock_group.group_type != INTERIOR_SUBBLOCK_GROUP_TYPE
            or subblock_group.label != struct.pack("<I", subblock)
        ):
            raise _error(
                "Created interior CELL group hierarchy does not match the requested block.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
            )
    else:
        assert grid is not None and worldspace_raw is not None
        block_y, block_x = _block_coords(grid["x"], grid["y"], 32)
        sub_y, sub_x = _block_coords(grid["x"], grid["y"], 8)
        if len(ancestors) < 4:
            raise _error(
                "Created exterior CELL is not nested in a worldspace cell group hierarchy.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
            )
        top, world_children, block_group, subblock_group = ancestors[-4:]
        if (
            top.group_type != TOP_GROUP_TYPE
            or top.label != b"WRLD"
            or world_children.group_type != 1
            or world_children.label != _label_bytes_for_form_id(worldspace_raw)
            or block_group.group_type != EXTERIOR_BLOCK_GROUP_TYPE
            or block_group.label != struct.pack("<hh", block_y, block_x)
            or subblock_group.group_type != EXTERIOR_SUBBLOCK_GROUP_TYPE
            or subblock_group.label != struct.pack("<hh", sub_y, sub_x)
        ):
            raise _error(
                "Created exterior CELL worldspace or grid group hierarchy does not match the requested placement.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
                worldspaceFormId=hex32(worldspace_raw),
            )
    children_label = _label_bytes_for_form_id(raw_form_id)
    sibling = next(
        (
            child
            for child in parent_children[record_index + 1 :]
            if isinstance(child, _records.RawGroup)
            and child.group_type == CELL_CHILDREN_GROUP_TYPE
            and child.label == children_label
        ),
        None,
    )
    if sibling is None:
        raise _error(
            "Created CELL is missing its type 6 cell children group.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )
    child_types = {
        child.group_type: child
        for child in sibling.children
        if isinstance(child, _records.RawGroup) and child.label == children_label
    }
    if (
        PERSISTENT_CHILDREN_GROUP_TYPE not in child_types
        or TEMPORARY_CHILDREN_GROUP_TYPE not in child_types
    ):
        raise _error(
            "Created CELL children group is missing persistent or temporary child groups.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )

    try:
        import bethkit as bk

        with bk.Plugin.from_bytes(
            draft, bk.Game.SKYRIM_SE, name=target_name
        ) as plugin:
            record = plugin.find_record(raw_form_id)
            if record is None or bytes(record.signature) != CELL_SIGNATURE_BYTES:
                raise _error(
                    "bethkit could not reopen the created CELL record from the draft.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
            raw_subrecords: dict[bytes, bytes] = {}
            for index in range(record.subrecord_count()):
                item = record.subrecord_at(index)
                raw_subrecords[bytes(item.signature)] = bytes(item.raw_bytes)
            if raw_subrecords.get(b"DATA") != struct.pack("<H", expected_flags):
                raise _error(
                    "bethkit reopened the CELL with unexpected flags.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                    expectedFlags=expected_flags,
                )
            if expected_editor_id is not None and raw_subrecords.get(b"EDID") != (
                expected_editor_id.encode("utf-8") + b"\x00"
            ):
                raise _error(
                    "bethkit reopened the CELL with an unexpected Editor ID.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
            if expected_name is not None:
                if localized:
                    if raw_subrecords.get(b"FULL") != struct.pack("<I", int(expected_name)):
                        raise _error(
                            "bethkit reopened the CELL with an unexpected localized name ID.",
                            "draft_verification_failed",
                            formId=hex32(raw_form_id),
                        )
                elif raw_subrecords.get(b"FULL") != expected_name.encode("utf-8") + b"\x00":
                    raise _error(
                        "bethkit reopened the CELL with an unexpected name.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                    )
            if interior:
                if b"XCLC" in raw_subrecords:
                    raise _error(
                        "Interior CELL unexpectedly contains an exterior grid subrecord.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                    )
            else:
                assert grid is not None
                expected_grid = struct.pack(
                    "<iiBxxx", grid["x"], grid["y"], grid["flags"]
                )
                if raw_subrecords.get(b"XCLC") != expected_grid:
                    raise _error(
                        "bethkit reopened the exterior CELL with an unexpected grid.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                    )
            if expected_lighting_hex is not None:
                if raw_subrecords.get(b"XCLL") != bytes.fromhex(expected_lighting_hex):
                    raise _error(
                        "bethkit reopened the CELL with unexpected lighting data.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                    )
            if expected_water_height is not None:
                if raw_subrecords.get(b"XCLW") != expected_water_height[1]:
                    raise _error(
                        "bethkit reopened the CELL with an unexpected water height.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                    )
            for field, subrecord in REFERENCE_SUBRECORDS.items():
                lookup = reference_lookups.get(field)
                if lookup is None:
                    continue
                expected_raw = _worldspace_raw_id(lookup, masters_after, target_name)
                if raw_subrecords.get(subrecord.encode("ascii")) != struct.pack(
                    "<I", expected_raw
                ):
                    raise _error(
                        f"bethkit reopened the CELL with an unexpected {subrecord} reference.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                        field=field,
                    )
            catalog = bk.SchemaCatalog.embedded()
            package = catalog.package(bk.Game.SKYRIM_SE)
            context = bk.SemanticContext(package)
            try:
                snapshot = context.snapshot(record, localized=plugin.is_localized)
                values = _snapshot_values(snapshot)
            finally:
                context.close()
                package.close()
                catalog.close()
            if _lookup_suffix(values, ":Flags/payload") != expected_flags:
                raise _error(
                    "bethkit schema decode reported unexpected CELL flags.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
            if not interior:
                assert grid is not None
                if (
                    _lookup_suffix(values, "Grid/payload/0:X") != grid["x"]
                    or _lookup_suffix(values, "Grid/payload/1:Y") != grid["y"]
                ):
                    raise _error(
                        "bethkit schema decode reported an unexpected CELL grid.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                    )
            elif _lookup_suffix(values, "Grid/payload/0:X") is not None:
                raise _error(
                    "bethkit schema decode reported a grid on an interior CELL.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
            if expected_editor_id is not None:
                decoded = _lookup_suffix(values, ":Editor ID/payload")
                if decoded != expected_editor_id:
                    raise _error(
                        "bethkit schema decode reported an unexpected CELL Editor ID.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                    )
    except EditingError:
        raise
    except Exception as exc:
        raise _error(
            f"bethkit could not reopen the staged cell draft: {type(exc).__name__}: {exc}",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        ) from exc
    return {
        "reopenedWith": "bethkit",
        "recordFound": True,
        "groupHierarchyVerified": True,
        "cellChildrenVerified": True,
        "fieldsVerified": True,
        "placementVerified": True,
    }


def _cell_record_details(
    record: _records.RawRecord,
) -> tuple[int, dict[str, Any] | None]:
    flags = 0
    grid: dict[str, Any] | None = None
    for signature, payload in _records._record_subrecords(record):
        if signature == b"DATA" and len(payload) >= 2:
            flags = struct.unpack_from("<H", payload, 0)[0]
        elif signature == b"XCLC" and len(payload) >= 8:
            x_value, y_value = struct.unpack_from("<ii", payload, 0)
            land_flags = payload[8] if len(payload) >= 9 else 0
            grid = {
                "x": int(x_value),
                "y": int(y_value),
                "flags": int(land_flags),
                "hex": payload.hex(),
            }
    return flags, grid


def _empty_cell_children_group(label: bytes) -> _records.RawGroup:
    return _records.RawGroup(
        label=label,
        group_type=CELL_CHILDREN_GROUP_TYPE,
        rest=GROUP_REST,
        children=[
            _records.RawGroup(
                label=label,
                group_type=PERSISTENT_CHILDREN_GROUP_TYPE,
                rest=GROUP_REST,
                children=[],
            ),
            _records.RawGroup(
                label=label,
                group_type=TEMPORARY_CHILDREN_GROUP_TYPE,
                rest=GROUP_REST,
                children=[],
            ),
        ],
    )


def _sibling_children_group(
    children: list[_records.RawRecord | _records.RawGroup], label: bytes
) -> _records.RawGroup | None:
    return next(
        (
            child
            for child in children
            if isinstance(child, _records.RawGroup)
            and child.group_type == CELL_CHILDREN_GROUP_TYPE
            and child.label == label
        ),
        None,
    )


def _find_group_global(
    children: list[_records.RawRecord | _records.RawGroup],
    *,
    label: bytes,
    group_type: int,
) -> _records.RawGroup | None:
    for child in children:
        if isinstance(child, _records.RawGroup):
            if child.label == label and child.group_type == group_type:
                return child
            found = _find_group_global(
                child.children, label=label, group_type=group_type
            )
            if found is not None:
                return found
    return None


def _detach_group(
    children: list[_records.RawRecord | _records.RawGroup],
    target: _records.RawGroup,
) -> bool:
    for index, child in enumerate(children):
        if child is target:
            del children[index]
            return True
        if isinstance(child, _records.RawGroup) and _detach_group(
            child.children, target
        ):
            return True
    return False


def _children_group_counts(group: _records.RawGroup) -> tuple[int, int]:
    persistent = 0
    temporary = 0
    for child in group.children:
        if not isinstance(child, _records.RawGroup):
            continue
        if child.group_type == PERSISTENT_CHILDREN_GROUP_TYPE:
            persistent += _records._count_records(child.children)
        elif child.group_type == TEMPORARY_CHILDREN_GROUP_TYPE:
            temporary += _records._count_records(child.children)
    return persistent, temporary


def _source_cell_form_id(
    form_id: str | int,
    *,
    source_plugin: _records.ParsedPlugin,
    source_name: str,
) -> int:
    if isinstance(form_id, bool) or form_id is None:
        raise _override_error(
            "form_id must be a FormID string, integer, or CELL EditorID.",
            "invalid_form_id",
        )
    text: str | None = None
    parsed: int | None = None
    if isinstance(form_id, int):
        parsed = form_id & 0xFFFFFFFF
    elif isinstance(form_id, str):
        text = form_id.strip()
        if not text:
            raise _override_error("form_id is empty.", "invalid_form_id")
        numeric_text = text
        if not text.lower().startswith("formid:") and ":" in text:
            left, right = text.split(":", 1)
            if left.strip() and left.strip().casefold() != source_name.casefold():
                raise _override_error(
                    f"form_id plugin prefix {left.strip()!r} does not match source plugin {source_name}.",
                    "invalid_form_id",
                    field="form_id",
                    value=form_id,
                )
            numeric_text = right.strip()
        elif text.lower().startswith("formid:"):
            numeric_text = text.split(":", 1)[1].strip()
        parsed = parse_form_id(numeric_text)
    else:
        raise _override_error(
            "form_id must be a FormID string, integer, or CELL EditorID.",
            "invalid_form_id",
        )
    if parsed is not None:
        return int(parsed) & 0xFFFFFFFF
    assert text is not None
    wanted = text.casefold()
    matches = [
        record
        for record in _records._iter_records(source_plugin.children)
        if record.signature == CELL_SIGNATURE_BYTES
        and (_records._record_editor_id(record) or "").casefold() == wanted
    ]
    if len(matches) == 1:
        return matches[0].form_id
    if len(matches) > 1:
        raise _override_error(
            f"CELL EditorID {text!r} is ambiguous in {source_name}.",
            "ambiguous_record",
            signature=CELL_SIGNATURE,
            editorId=text,
        )
    raise _override_error(
        f"CELL record {form_id!r} was not found in {source_name}.",
        "record_not_found",
        signature=CELL_SIGNATURE,
        plugin=source_name,
        formId=form_id,
    )


def _find_source_cell(
    source_plugin: _records.ParsedPlugin,
    raw_form_id: int,
    *,
    source_name: str,
) -> tuple[_records.RawRecord, list[_records.RawGroup], list[Any], int]:
    try:
        return _records._find_source_record(
            source_plugin,
            raw_form_id=raw_form_id,
            signature=CELL_SIGNATURE_BYTES,
            plugin_name=source_name,
        )
    except PluginError as exc:
        if exc.code != "record_not_found" or raw_form_id > 0xFFFFFF:
            raise
        matches = [
            record
            for record in _records._iter_records(source_plugin.children)
            if record.signature == CELL_SIGNATURE_BYTES
            and (record.form_id & 0xFFFFFF) == raw_form_id
        ]
        if len(matches) == 1:
            return _records._find_source_record(
                source_plugin,
                raw_form_id=matches[0].form_id,
                signature=CELL_SIGNATURE_BYTES,
                plugin_name=source_name,
            )
        raise


def _verify_cell_override_draft(
    draft: bytes,
    *,
    target_name: str,
    raw_form_id: int,
    source_record: _records.RawRecord,
    world_label: bytes,
    block_label: bytes,
    subblock_label: bytes,
    expected_children_records: int | None,
) -> dict[str, Any]:
    try:
        parsed = _records.parse_plugin_bytes(draft, name=target_name)
    except EditingError as exc:
        raise _override_error(
            f"Staged cell override draft could not be reopened: {exc.message}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    found = _find_record_with_path(parsed, raw_form_id)
    if found is None:
        raise _override_error(
            "Staged draft is missing the overridden CELL record.",
            "draft_verification_failed",
            signature=CELL_SIGNATURE,
            formId=hex32(raw_form_id),
        )
    record, ancestors, parent_children, record_index = found
    expected_path = [
        (TOP_GROUP_TYPE, WORLDSPACE_SIGNATURE.encode("ascii")),
        (1, world_label),
        (EXTERIOR_BLOCK_GROUP_TYPE, block_label),
        (EXTERIOR_SUBBLOCK_GROUP_TYPE, subblock_label),
    ]
    actual_path = [(group.group_type, group.label) for group in ancestors]
    if actual_path != expected_path:
        raise _override_error(
            "Overridden CELL record is not in the expected WRLD children, block, and sub-block group path.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
            expectedGroups=[
                {"groupType": group_type, "labelHex": label.hex()}
                for group_type, label in expected_path
            ],
            actualGroups=[
                {"groupType": group_type, "labelHex": label.hex()}
                for group_type, label in actual_path
            ],
        )
    if (
        record.signature != source_record.signature
        or record.flags != source_record.flags
        or record.header_tail != source_record.header_tail
        or record.data != source_record.data
    ):
        raise _override_error(
            "Overridden CELL record bytes do not match the source CELL record.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )
    label = _label_bytes_for_form_id(raw_form_id)
    children_group = _sibling_children_group(parent_children, label)
    if children_group is None:
        raise _override_error(
            "Overridden CELL record is missing its type 6 cell children group.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
            labelHex=label.hex(),
        )
    children_count = _records._count_records(children_group.children)
    if (
        expected_children_records is not None
        and children_count != expected_children_records
    ):
        raise _override_error(
            "Existing local cell children groups changed during the CELL override.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
            expectedChildrenRecords=expected_children_records,
            actualChildrenRecords=children_count,
        )
    # Type 6 groups normally follow their CELL record; ensure the sibling exists
    # after the record so reopen helpers find the expected layout.
    children_index = next(
        (
            index
            for index, child in enumerate(parent_children)
            if child is children_group
        ),
        -1,
    )
    if children_index < record_index:
        raise _override_error(
            "Type 6 cell children group is ordered before its CELL record.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )
    persistent_count, temporary_count = _children_group_counts(children_group)
    try:
        import bethkit as bk

        with bk.Plugin.from_bytes(draft, bk.Game.SKYRIM_SE, name=target_name) as plugin:
            reopened = plugin.find_record(raw_form_id)
            if reopened is None or bytes(reopened.signature) != CELL_SIGNATURE_BYTES:
                raise _override_error(
                    "bethkit could not reopen the overridden CELL record.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
    except EditingError:
        raise
    except Exception as exc:
        raise _override_error(
            f"bethkit could not reopen the staged cell override draft: {type(exc).__name__}: {exc}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    return {
        "reopenedWith": "bethkit",
        "cellOverrideVerified": True,
        "recordDataPreserved": True,
        "groupHierarchyVerified": True,
        "childrenGroupVerified": True,
        "childrenGroupPreservedCount": children_count,
        "persistentReferenceCount": persistent_count,
        "temporaryReferenceCount": temporary_count,
    }


def override_cell(
    source: str | Path,
    form_id: str | int | None = None,
    target: str | Path | None = None,
    *,
    cell: str | int | None = None,
    replace: bool = False,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    plan_id: str | None = None,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Override an existing exterior CELL record in a target plugin.

    The source CELL record is copied from a master or active plugin into the
    target plugin with its original origin and 24-bit object ID. Its fields,
    flags, XCLC grid data, and record header bytes are preserved. Required
    masters for the CELL origin and worldspace group are added automatically.

    The override is placed in the exterior hierarchy: the top-level WRLD group,
    the type 1 worldspace children group labeled by the worldspace FormID, the
    type 4 exterior block group, and the type 5 exterior sub-block group.
    Existing target children groups are preserved; source master child
    references are not copied. Missing type 6 children groups are created with
    empty type 8 persistent and type 9 temporary groups.

    If the target already overrides the cell, replace=False refuses with
    record_exists. replace=True replaces the CELL record in place while keeping
    existing local cell children groups and references.
    """
    if form_id is None:
        form_id = cell
    if form_id is None:
        raise _override_error(
            "form_id or cell is required to identify the source exterior CELL.",
            "invalid_form_id",
        )
    if target is None:
        raise _override_error("target plugin path is required.", "plugin_not_found")
    replace_flag = _records._check_bool(replace, "replace")
    apply_flag = _records._check_bool(apply, "apply")
    force_flag = _records._check_bool(force, "force")
    allow_official = _records._check_bool(
        allow_official_master, "allow_official_master"
    )

    with EDIT_LOCK:
        target_path = resolve_target_path(target, workspace=workspace)
        if (
            target_path.name.lower() in OFFICIAL_MASTERS
            and not allow_official
        ):
            raise _override_error(
                f"Refusing to edit an official master plugin: {target_path.name}. "
                "Pass allow_official_master=True only when you intentionally want this edit.",
                "official_master",
                targetPath=str(target_path),
            )
        if target_path.suffix.lower() not in PLUGIN_SUFFIXES:
            raise _override_error(
                f"Target must be an .esp, .esm, or .esl plugin: {target_path}",
                "invalid_plugin_extension",
                targetPath=str(target_path),
            )
        if not target_path.is_file():
            raise _override_error(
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
            target_bytes = read_draft(existing_plan)
        else:
            target_bytes = target_path.read_bytes()
        if not target_bytes:
            raise _override_error(
                f"Target plugin is empty: {target_path}",
                "invalid_plugin",
                targetPath=str(target_path),
            )
        source_path = _records._resolve_source_plugin(source, workspace=workspace)
        source_bytes = source_path.read_bytes()
        try:
            source_plugin = _records.parse_plugin_bytes(
                source_bytes, name=source_path.name
            )
        except EditingError as exc:
            raise _override_error(
                f"Source plugin could not be parsed: {source_path.name}",
                "invalid_plugin",
                sourcePath=str(source_path),
                detail=getattr(exc, "message", str(exc)),
            ) from exc
        try:
            target_plugin = _records.parse_plugin_bytes(
                target_bytes, name=target_name
            )
        except EditingError as exc:
            raise _override_error(
                f"Target plugin could not be parsed: {target_name}",
                "invalid_plugin",
                targetPath=str(target_path),
                detail=getattr(exc, "message", str(exc)),
            ) from exc

        source_raw_request = _source_cell_form_id(
            form_id, source_plugin=source_plugin, source_name=source_path.name
        )
        source_record, source_ancestors, _source_parent, _source_index = (
            _find_source_cell(
                source_plugin,
                source_raw_request,
                source_name=source_path.name,
            )
        )
        source_flags, source_grid = _cell_record_details(source_record)
        if source_flags & INTERIOR_FLAG:
            raise _override_error(
                "CELL override requires an exterior CELL record, not an interior cell.",
                "cell_not_exterior",
                signature=CELL_SIGNATURE,
                formId=hex32(source_record.form_id),
                flags=source_flags,
            )
        if source_grid is None:
            raise _override_error(
                "Exterior CELL record is missing XCLC grid data.",
                "missing_cell_grid",
                signature=CELL_SIGNATURE,
                formId=hex32(source_record.form_id),
            )
        if (
            len(source_ancestors) < 4
            or [(group.group_type) for group in source_ancestors[-4:]]
            != [
                TOP_GROUP_TYPE,
                1,
                EXTERIOR_BLOCK_GROUP_TYPE,
                EXTERIOR_SUBBLOCK_GROUP_TYPE,
            ]
            or source_ancestors[-4].label
            != WORLDSPACE_SIGNATURE.encode("ascii")
        ):
            raise _override_error(
                "Source exterior CELL record is not under a WRLD children, block, and sub-block group path.",
                "invalid_cell_group_path",
                signature=CELL_SIGNATURE,
                formId=hex32(source_record.form_id),
            )
        source_world_label = bytes(source_ancestors[-3].label)
        grid_x = int(source_grid["x"])
        grid_y = int(source_grid["y"])
        block_x, block_y = grid_x // 32, grid_y // 32
        sub_x, sub_y = grid_x // 8, grid_y // 8
        block_label = struct.pack("<HH", block_y & 0xFFFF, block_x & 0xFFFF)
        subblock_label = struct.pack("<HH", sub_y & 0xFFFF, sub_x & 0xFFFF)

        origin_name, object_id = _records._record_origin(
            source_record.form_id, source_plugin.masters, source_path.name
        )
        origin_key = origin_name.lower()
        target_masters_before = list(target_plugin.masters)
        final_masters = list(target_masters_before)

        def ensure_master(name: str) -> None:
            if name.lower() == target_name.lower():
                return
            if _records._master_index(final_masters, name) is None:
                final_masters.append(name)

        ensure_master(origin_name)
        world_origin = _records._label_origin(
            source_world_label,
            1,
            source_plugin.masters,
            source_path.name,
        )
        if world_origin is None:
            raise PluginError(
                "Worldspace children group label FormID does not match the source master list.",
                code="incompatible_masters",
                groupLabel=source_world_label.hex(),
                source=source_path.name,
                sourceMasters=list(source_plugin.masters),
            )
        ensure_master(world_origin)

        # Check payload references to source slots that would move.
        source_high = (source_record.form_id >> 24) & 0xFF
        slots_to_check = set(range(len(source_plugin.masters) + 1))
        if source_high > len(source_plugin.masters):
            slots_to_check.add(source_high)
        source_schema = _records._schema_formids_for_records(
            source_bytes,
            name=source_path.name,
            wanted={(source_record.signature, source_record.form_id)},
        ).get((source_record.signature, source_record.form_id))
        for slot in sorted(slots_to_check):
            if slot < len(source_plugin.masters):
                slot_origin = source_plugin.masters[slot]
            else:
                slot_origin = source_path.name
            if slot_origin.lower() == target_name.lower():
                new_slot: int | None = len(final_masters)
            else:
                new_slot = _records._master_index(final_masters, slot_origin)
            if new_slot == slot:
                continue
            if _records._record_may_reference_slot(
                source_record, slot, schema_formids=source_schema
            ):
                raise _override_error(
                    "Source CELL record may contain a FormID reference to a master "
                    "slot that changes in the target plugin. The rewrite cannot remap "
                    "payload FormIDs safely.",
                    "incompatible_masters",
                    reason="source_reference_slot_changes",
                    source=source_path.name,
                    target=target_name,
                    sourceSlot=slot,
                    slotOrigin=slot_origin,
                    targetSlot=new_slot,
                    signature=CELL_SIGNATURE,
                    formId=hex32(source_record.form_id),
                    sourceMasters=list(source_plugin.masters),
                    targetMasters=list(final_masters),
                )

        final_world_label = _records._remap_group_label(
            source_world_label,
            1,
            source_masters=list(source_plugin.masters),
            source_name=source_path.name,
            final_masters=final_masters,
            target_name=target_name,
        )
        origin_slot = _records._resolve_origin_slot(
            origin_name, final_masters, target_name
        )
        final_raw_form_id = ((origin_slot & 0xFF) << 24) | object_id
        final_label = _label_bytes_for_form_id(final_raw_form_id)
        added_masters = final_masters[len(target_masters_before) :]

        existing = _records._find_target_record(
            target_plugin,
            origin_key=origin_key,
            object_id=object_id,
            signature=CELL_SIGNATURE_BYTES,
            plugin_name=target_name,
        )
        if existing is not None and not replace_flag:
            existing_record, _parent, _index = existing
            raise PluginError(
                f"Target plugin already contains CELL {origin_name} object "
                f"0x{object_id:06X}. Pass replace=True to replace it.",
                code="record_exists",
                targetPath=str(target_path),
                signature=CELL_SIGNATURE,
                origin=origin_name,
                objectId=hex24(object_id),
                existingFormId=hex32(existing_record.form_id),
            )

        remapped_self: list[dict[str, Any]] = []
        if added_masters:
            remapped_self = _records._remap_existing_self_slot(
                target_plugin,
                old_self=len(target_masters_before),
                new_self=len(final_masters),
                target_name=target_name,
                target_bytes=target_bytes,
            )
            _records._set_masters(target_plugin, final_masters)

        counts_before = _records._count_records(target_plugin.children)
        top = _records._find_or_create_group(
            target_plugin.children,
            label=WORLDSPACE_SIGNATURE.encode("ascii"),
            group_type=TOP_GROUP_TYPE,
            rest=GROUP_REST,
        )
        world_children = _records._find_or_create_group(
            top.children,
            label=final_world_label,
            group_type=1,
            rest=GROUP_REST,
        )
        block_group = _records._find_or_create_group(
            world_children.children,
            label=block_label,
            group_type=EXTERIOR_BLOCK_GROUP_TYPE,
            rest=GROUP_REST,
        )
        subblock_group = _records._find_or_create_group(
            block_group.children,
            label=subblock_label,
            group_type=EXTERIOR_SUBBLOCK_GROUP_TYPE,
            rest=GROUP_REST,
        )

        new_record = source_record.copy_with_form_id(final_raw_form_id)
        replaced = False
        children_preserved = False
        children_created = False
        expected_children_records: int | None = 0
        if existing is not None:
            replaced = True
            existing_record, existing_parent, existing_index = existing
            old_children = _sibling_children_group(
                existing_parent, _label_bytes_for_form_id(existing_record.form_id)
            )
            if old_children is None and existing_record.form_id != final_raw_form_id:
                old_children = _sibling_children_group(existing_parent, final_label)
            if existing_parent is subblock_group.children:
                if existing_index < len(existing_parent) and existing_parent[existing_index] is existing_record:
                    existing_parent[existing_index] = new_record
                else:
                    existing_parent[existing_parent.index(existing_record)] = new_record
                if old_children is not None:
                    if old_children not in existing_parent:
                        existing_parent.append(old_children)
                    current_index = existing_parent.index(old_children)
                    record_index = existing_parent.index(new_record)
                    if current_index != record_index + 1:
                        existing_parent.pop(current_index)
                        record_index = existing_parent.index(new_record)
                        existing_parent.insert(record_index + 1, old_children)
                    children_preserved = True
                    expected_children_records = _records._count_records(
                        old_children.children
                    )
                else:
                    children = _empty_cell_children_group(final_label)
                    record_index = existing_parent.index(new_record)
                    existing_parent.insert(record_index + 1, children)
                    children_created = True
                    expected_children_records = 0
            else:
                _detach_record = False
                for index, child in enumerate(existing_parent):
                    if child is existing_record:
                        del existing_parent[index]
                        _detach_record = True
                        break
                if not _detach_record:
                    existing_parent.remove(existing_record)
                if old_children is not None:
                    _detach_group(target_plugin.children, old_children)
                subblock_group.children.append(new_record)
                if old_children is not None:
                    subblock_group.children.append(old_children)
                    children_preserved = True
                    expected_children_records = _records._count_records(
                        old_children.children
                    )
                else:
                    subblock_group.children.append(
                        _empty_cell_children_group(final_label)
                    )
                    children_created = True
                    expected_children_records = 0
        else:
            sibling_group = _sibling_children_group(
                subblock_group.children, final_label
            )
            if sibling_group is not None:
                insert_at = subblock_group.children.index(sibling_group)
                subblock_group.children.insert(insert_at, new_record)
                children_preserved = True
                expected_children_records = _records._count_records(
                    sibling_group.children
                )
            else:
                orphan_group = _find_group_global(
                    target_plugin.children,
                    label=final_label,
                    group_type=CELL_CHILDREN_GROUP_TYPE,
                )
                subblock_group.children.append(new_record)
                if orphan_group is not None:
                    _detach_group(target_plugin.children, orphan_group)
                    subblock_group.children.append(orphan_group)
                    children_preserved = True
                    expected_children_records = _records._count_records(
                        orphan_group.children
                    )
                else:
                    subblock_group.children.append(
                        _empty_cell_children_group(final_label)
                    )
                    children_created = True
                    expected_children_records = 0

        _records._set_num_records(target_plugin)
        draft = target_plugin.to_bytes()
        after_count = _records._count_records(target_plugin.children)
        _records._verify_override_draft(
            draft,
            target_name=target_name,
            final_masters=final_masters,
            expected_signature=CELL_SIGNATURE_BYTES,
            expected_raw_form_id=final_raw_form_id,
            before_plugin=_records.parse_plugin_bytes(
                target_bytes, name=target_name
            ),
            after_count=after_count,
        )
        verification = _verify_cell_override_draft(
            draft,
            target_name=target_name,
            raw_form_id=final_raw_form_id,
            source_record=source_record,
            world_label=final_world_label,
            block_label=block_label,
            subblock_label=subblock_label,
            expected_children_records=expected_children_records,
        )

        world_source_raw = int.from_bytes(source_world_label, "little")
        world_editor_id: str | None = None
        for candidate in _records._iter_records(source_plugin.children):
            if (
                candidate.signature == WORLDSPACE_SIGNATURE.encode("ascii")
                and candidate.form_id == world_source_raw
            ):
                world_editor_id = _records._record_editor_id(candidate)
                break
        world_final_raw = int.from_bytes(final_world_label, "little")
        worldspace_info = {
            "formId": hex32(world_final_raw),
            "rawFormId": world_final_raw,
            "objectId": hex24(world_final_raw & 0xFFFFFF),
            "origin": world_origin,
            "sourceFormId": hex32(world_source_raw),
            "editorId": world_editor_id,
        }
        editor_id = _records._record_editor_id(source_record)
        cell_children_group = next(
            (
                child
                for child in subblock_group.children
                if isinstance(child, _records.RawGroup)
                and child.group_type == CELL_CHILDREN_GROUP_TYPE
                and child.label == final_label
            ),
            None,
        )
        assert cell_children_group is not None
        persistent_count, temporary_count = _children_group_counts(
            cell_children_group
        )
        group_structure = {
            "recordGroup": {"label": "WRLD", "type": TOP_GROUP_TYPE},
            "worldspaceChildren": _group_info(
                1,
                final_world_label,
                extra={
                    "labelFormId": hex32(world_final_raw),
                    "worldspaceRawFormId": world_final_raw,
                },
            ),
            "exteriorBlock": _group_info(
                EXTERIOR_BLOCK_GROUP_TYPE,
                block_label,
                extra={"coordinates": {"x": block_x, "y": block_y}},
            ),
            "exteriorSubblock": _group_info(
                EXTERIOR_SUBBLOCK_GROUP_TYPE,
                subblock_label,
                extra={"coordinates": {"x": sub_x, "y": sub_y}},
            ),
            "cellChildren": _group_info(
                CELL_CHILDREN_GROUP_TYPE,
                final_label,
                extra={
                    "preserved": children_preserved,
                    "created": children_created,
                    "recordCount": _records._count_records(
                        cell_children_group.children
                    ),
                },
            ),
            "persistentChildren": _group_info(
                PERSISTENT_CHILDREN_GROUP_TYPE,
                final_label,
                extra={"recordCount": persistent_count},
            ),
            "temporaryChildren": _group_info(
                TEMPORARY_CHILDREN_GROUP_TYPE,
                final_label,
                extra={"recordCount": temporary_count},
            ),
        }
        group_structure["childrenGroup"] = group_structure["cellChildren"]
        record_info = {
            "signature": CELL_SIGNATURE,
            "sourceFormId": hex32(source_record.form_id),
            "formId": hex32(final_raw_form_id),
            "rawFormId": final_raw_form_id,
            "origin": origin_name,
            "objectId": hex24(object_id),
            "editorId": editor_id,
            "flags": source_flags,
            "grid": dict(source_grid),
            "compressed": source_record.compressed,
        }
        report = {
            "action": "cell_override",
            "mode": "override",
            "targetPath": str(target_path),
            "sourcePath": str(source_path),
            "plugin": target_name,
            "signature": CELL_SIGNATURE,
            "formId": hex32(final_raw_form_id),
            "rawFormId": final_raw_form_id,
            "sourceFormId": hex32(source_record.form_id),
            "sourceRawFormId": source_record.form_id,
            "origin": origin_name,
            "objectId": hex24(object_id),
            "editorId": editor_id,
            "interior": False,
            "flags": source_flags,
            "grid": dict(source_grid),
            "worldspace": worldspace_info,
            "replaced": replaced,
            "replace": replace_flag,
            "record": record_info,
            "groupStructure": group_structure,
            "childrenGroup": group_structure["cellChildren"],
            "childrenGroupPreserved": children_preserved,
            "childrenGroupCreated": children_created,
            "verification": verification,
            "sourceMasters": list(source_plugin.masters),
            "mastersBefore": target_masters_before,
            "mastersAfter": final_masters,
            "addedMasters": list(added_masters),
            "remappedSelfRecords": remapped_self,
            "recordCountBefore": counts_before,
            "recordCountAfter": after_count,
            "backupId": None,
            "status": "pending",
            "planId": None,
        }
        operation = {
            "op": "cell_override",
            "signature": CELL_SIGNATURE,
            "sourceFormId": hex32(source_record.form_id),
            "formId": hex32(final_raw_form_id),
            "origin": origin_name,
            "objectId": hex24(object_id),
            "replace": replaced,
            "addedMasters": list(added_masters),
            "groupPath": [
                "WRLD",
                hex32(world_final_raw),
                block_label.hex(),
                subblock_label.hex(),
            ],
        }
        plugin_metadata = {
            "operation": "cell_override",
            "sourcePath": str(source_path),
            "sourceMasters": list(source_plugin.masters),
            "mastersBefore": target_masters_before,
            "mastersAfter": final_masters,
            "addedMasters": list(added_masters),
            "record": record_info,
            "replaced": replaced,
            "remappedSelfRecords": remapped_self,
            "cellOverride": report,
        }

        if existing_plan is not None:
            import copy

            allocations = copy.deepcopy(
                list(existing_plan.get("formIdAllocations") or [])
            )
            symbolic_refs = copy.deepcopy(
                list(existing_plan.get("symbolicReferences") or [])
            )
            combined_operations = copy.deepcopy(
                list(existing_plan.get("operations") or [])
            )
            if added_masters:
                _new_records._remap_plan_entries(
                    allocations,
                    symbolic_refs,
                    combined_operations,
                    len(target_masters_before),
                    len(final_masters),
                )
            combined_operations.append(operation)
            metadata = dict(existing_plan.get("metadata") or {})
            metadata["plugin"] = plugin_metadata
            metadata["cellOverride"] = report
            result = append_plan_step(
                plan_id,
                target_path=target_path,
                draft_bytes=draft,
                operations=combined_operations,
                masters=final_masters,
                form_id_allocations=allocations,
                symbolic_references=symbolic_refs,
                metadata=metadata,
                home=home,
                workspace=workspace,
                apply=False,
            )
        else:
            metadata = {"plugin": plugin_metadata, "cellOverride": report}
            result = submit_edit(
                target_path,
                draft_bytes=draft,
                operations=[operation],
                masters=final_masters,
                metadata=metadata,
                apply=False,
                home=home,
                workspace=workspace,
            )
        stored_plan_id = result.get("planId")
        if stored_plan_id:
            report["planId"] = stored_plan_id
            metadata["cellOverride"] = report
            plugin_metadata["cellOverride"] = report
            metadata["plugin"] = plugin_metadata
            preview = dict(result.get("preview") or {})
            existing_summary = str(preview.get("summary") or "")
            display = f"CELL {hex32(final_raw_form_id)}" + (
                f" ({editor_id})" if editor_id else ""
            )
            addition = (
                f" Overrode {display} from {source_path.name} in WRLD children "
                f"group {hex32(world_final_raw)}, type 4 block {block_label.hex()}, "
                f"and type 5 sub-block {subblock_label.hex()} with type 6 cell "
                f"children group label {final_label.hex()} ("
                f"{'preserved' if children_preserved else 'created'})."
            )
            preview["summary"] = f"{existing_summary}{addition}".strip()
            preview["cellOverride"] = report
            preview["groupStructure"] = group_structure
            update_plan(
                stored_plan_id,
                preview=preview,
                metadata=metadata,
                home=home,
            )
            result["preview"] = preview
            result["metadata"] = metadata
            if apply_flag:
                applied = apply_plan(
                    stored_plan_id,
                    home=home,
                    workspace=workspace,
                    force=force_flag,
                )
                final = dict(applied)
            else:
                final = dict(result)
        else:
            final = dict(result)
        report["status"] = final.get("status")
        report["backupId"] = final.get("backupId")
        report["verification"] = verification
        final.update(
            {
                "action": "cell_override",
                "mode": "override",
                "targetPath": str(target_path),
                "sourcePath": str(source_path),
                "plugin": target_name,
                "signature": CELL_SIGNATURE,
                "formId": hex32(final_raw_form_id),
                "rawFormId": final_raw_form_id,
                "sourceFormId": hex32(source_record.form_id),
                "sourceRawFormId": source_record.form_id,
                "origin": origin_name,
                "objectId": hex24(object_id),
                "editorId": editor_id,
                "interior": False,
                "flags": source_flags,
                "grid": dict(source_grid),
                "worldspace": worldspace_info,
                "replaced": replaced,
                "replace": replace_flag,
                "record": record_info,
                "cell": report,
                "cellOverride": report,
                "groupStructure": group_structure,
                "childrenGroup": group_structure["cellChildren"],
                "childrenGroupPreserved": children_preserved,
                "childrenGroupCreated": children_created,
                "verification": verification,
                "sourceMasters": list(source_plugin.masters),
                "mastersBefore": target_masters_before,
                "mastersAfter": final_masters,
                "addedMasters": list(added_masters),
                "remappedSelfRecords": remapped_self,
                "recordCountBefore": counts_before,
                "recordCountAfter": after_count,
            }
        )
        return final


cell_override = override_cell


def create_cell(
    target: str | Path,
    *,
    name: Any = None,
    editor_id: str | None = None,
    form_id: str | int | None = None,
    interior: bool | None = None,
    worldspace: Any = None,
    grid: Any = None,
    grid_x: int | None = None,
    grid_y: int | None = None,
    grid_flags: int | None = None,
    interior_block: int | None = None,
    interior_subblock: int | None = None,
    flags: int | None = None,
    lighting: Any = None,
    lighting_template: Any = None,
    water_height: float | None = None,
    water: Any = None,
    location: Any = None,
    image_space: Any = None,
    template: Any = None,
    template_plugin: str | Path | None = None,
    fields: list[dict[str, Any]] | None = None,
    operations: list[dict[str, Any]] | None = None,
    record_flags: int | None = None,
    form_version: int | None = None,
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
    """Create a CELL record with interior or exterior cell children groups.

    Interior cells live in top-level ``CELL`` group hierarchy: a type 2
    interior cell block group and a type 3 interior sub-block group. Exterior
    cells live in the worldspace's type 1 children group, a type 4 exterior
    cell block group, and a type 5 exterior sub-block group. Each cell gets a
    type 6 cell children group labeled by its FormID with empty type 8
    persistent and type 9 temporary children groups.

    The tool previews a pending plan by default and applies it once with
    ``apply=True``. Referenced records resolve through EditorID/FormID lookups
    or plan symbols, and required masters are added before the draft is saved.
    The draft is reopened with bethkit and verified before apply.
    """
    if not isinstance(apply, bool):
        raise _error("apply must be true or false.", "invalid_apply")
    if not isinstance(force, bool):
        raise _error("force must be true or false.", "invalid_force")
    if not isinstance(allow_official_master, bool):
        raise _error(
            "allow_official_master must be true or false.",
            "invalid_allow_official_master",
        )
    if interior is not None and not isinstance(interior, bool):
        raise _error("interior must be true or false.", "invalid_cell_placement")
    if template is not None and template_plugin is not None and not template_plugin:
        raise _error("template_plugin must be a plugin file name.", "invalid_template")
    if name is not None and isinstance(name, bool):
        raise _error(
            "name must be a display name string or a localized string table ID integer.",
            "invalid_cell_name",
            field="name",
        )
    if name is not None and not isinstance(name, (str, int)):
        raise _error(
            "name must be a display name string or a localized string table ID integer.",
            "invalid_cell_name",
            field="name",
        )
    if editor_id is not None and not isinstance(editor_id, str):
        raise _error("editor_id must be a string.", "invalid_editor_id")
    if fields is not None and not isinstance(fields, list):
        raise _error("fields must be a list of operation objects.", "invalid_operation")
    if operations is not None and not isinstance(operations, list):
        raise _error("operations must be a list of operation objects.", "invalid_operation")
    if name is None and editor_id is None and template is None:
        raise _error(
            "Cell creation requires a name or editor_id.",
            "invalid_cell_name",
            field="name",
        )

    with EDIT_LOCK:
        target_path = resolve_target_path(target, workspace=workspace)
        if target_path.suffix.lower() not in PLUGIN_SUFFIXES:
            raise _error(
                f"Target must be an .esp, .esm, or .esl plugin: {target_path}",
                "invalid_plugin_extension",
                targetPath=str(target_path),
            )
        if (
            target_path.name.lower() in OFFICIAL_MASTERS
            and not allow_official_master
        ):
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
        if plan_id is not None:
            existing_plan = load_pending_plan(
                plan_id, target_path=target_path, home=home, workspace=workspace
            )
            base_bytes = read_draft(existing_plan)
            symbolic_refs = list(existing_plan.get("symbolicReferences") or [])
        else:
            base_bytes = target_path.read_bytes()
            symbolic_refs = []
        if not base_bytes:
            raise _error(
                f"Target plugin is empty: {target_path}",
                "invalid_plugin",
                targetPath=str(target_path),
            )
        try:
            base_plugin = _records.parse_plugin_bytes(base_bytes, name=target_name)
        except EditingError as exc:
            raise _error(
                f"Target plugin could not be parsed: {target_name}",
                "invalid_plugin",
                targetPath=str(target_path),
                detail=getattr(exc, "message", str(exc)),
            ) from exc
        localized = bool(_new_records._plugin_flags(base_plugin) & LOCALIZED_FLAG)

        grid_values = _parse_grid_input(grid, grid_x, grid_y, grid_flags)
        if interior is None:
            interior = not (worldspace is not None or grid_values is not None)
        if interior:
            if worldspace is not None:
                raise _error(
                    "Interior cells cannot reference a worldspace.",
                    "invalid_cell_placement",
                    field="worldspace",
                )
            if grid_values is not None:
                raise _error(
                    "Interior cells do not use grid coordinates.",
                    "invalid_grid",
                    field="grid",
                )
            block = _int_value(
                interior_block if interior_block is not None else 0,
                "interior_block",
                0,
                0xFFFFFFFF,
                "invalid_grid",
            )
            subblock = _int_value(
                interior_subblock if interior_subblock is not None else 0,
                "interior_subblock",
                0,
                0xFFFFFFFF,
                "invalid_grid",
            )
        else:
            if worldspace is None:
                raise _error(
                    "Exterior cells require a worldspace reference.",
                    "missing_worldspace",
                    field="worldspace",
                )
            if grid_values is None:
                raise _error(
                    "Exterior cells require grid x and y coordinates.",
                    "invalid_grid",
                    field="grid",
                )
            block = 0
            subblock = 0

        if editor_id is None and name is not None:
            derived = _derive_editor_id(name)
            if derived is None:
                raise _error(
                    "editor_id could not be derived from name; pass editor_id explicitly.",
                    "invalid_editor_id",
                    field="editor_id",
                )
            editor_id = derived

        lookups: dict[str, dict[str, Any]] = {}
        for field, value in (
            ("worldspace", worldspace if not interior else None),
            ("lighting_template", lighting_template),
            ("water", water),
            ("location", location),
            ("image_space", image_space),
        ):
            if value is None:
                continue
            lookups[field] = _resolve_reference(
                value,
                field,
                target_name=target_name,
                base_plugin=base_plugin,
                symbolic_refs=symbolic_refs,
                lookup=lookup_record,
            )  # type: ignore[assignment]

        specs, field_report = build_cell_subrecords(
            name=name,
            flags=flags,
            interior=interior,
            grid_x=grid_values["x"] if grid_values is not None else None,
            grid_y=grid_values["y"] if grid_values is not None else None,
            grid_flags=grid_values["flags"] if grid_values is not None else None,
            lighting=lighting,
            lighting_template=lighting_template,
            water_height=water_height,
            water=water,
            location=location,
            image_space=image_space,
            localized=localized,
            include_default_flags=True,
        )

        extra_masters: list[str] = []
        if masters is not None:
            if not isinstance(masters, (list, tuple)):
                raise _error(
                    "masters must be a list of master plugin names.",
                    "invalid_masters",
                )
            for index, master in enumerate(masters):
                if (
                    not isinstance(master, str)
                    or not master.strip()
                    or "\x00" in master
                ):
                    raise _error(
                        f"Master name at index {index} is not a valid plugin file name.",
                        "invalid_masters",
                    )
                clean_master = master.strip()
                if clean_master.casefold() == target_name.casefold():
                    raise _error(
                        f"Plugin cannot list itself as a master: {clean_master}",
                        "invalid_masters",
                        master=clean_master,
                    )
                if (
                    _records._master_index(base_plugin.masters, clean_master) is None
                    and all(
                        item.casefold() != clean_master.casefold()
                        for item in extra_masters
                    )
                ):
                    extra_masters.append(clean_master)
        if not interior:
            worldspace_lookup = lookups["worldspace"]
            origin = str(worldspace_lookup.get("origin") or "")
            if origin and origin.casefold() != target_name.casefold():
                if (
                    _records._master_index(base_plugin.masters, origin) is None
                    and all(item.casefold() != origin.casefold() for item in extra_masters)
                ):
                    extra_masters.append(origin)

        placer = _make_placer(
            target_name=target_name,
            interior=interior,
            block=block,
            subblock=subblock,
            grid=grid_values if not interior else None,
            worldspace_lookup=lookups.get("worldspace") if not interior else None,
        )
        template_builder = None
        if template is not None:
            drop = frozenset({"XCLC"}) if interior else frozenset()

            def template_builder(
                existing: list[tuple[bytes, bytes]],
                *,
                _specs: list[tuple[str, Any]] = specs,
                _drop: frozenset[str] = drop,
            ) -> list[tuple[str, Any]]:
                return _overlay_template_subrecords(existing, _specs, drop=_drop)

        create_kwargs: dict[str, Any] = {
            "signature": CELL_SIGNATURE,
            "editor_id": editor_id,
            "form_id": form_id,
            "template": template,
            "template_plugin": template_plugin,
            "fields": fields,
            "operations": operations,
            "flags": record_flags,
            "form_version": form_version,
            "symbol": symbol,
            "masters": extra_masters if extra_masters else None,
            "plan_id": plan_id,
            "apply": False,
            "force": force,
            "allow_official_master": allow_official_master,
            "home": home,
            "workspace": workspace,
            "resolve_form_id": resolve_form_id,
            "lookup_record": lookup_record,
            "_record_placer": placer,
        }
        if template is not None:
            create_kwargs["_template_specs_builder"] = template_builder
        else:
            create_kwargs["subrecords"] = [
                {"signature": signature, "payload": payload}
                for signature, payload in specs
            ]
        create_result = _new_records.create_record(target_path, **create_kwargs)

        raw_form_id = int(create_result.get("rawFormId") or 0)
        form_id_text = create_result.get("formId") or hex32(raw_form_id)
        masters_after = list(create_result.get("mastersAfter") or [])
        worldspace_raw: int | None = None
        worldspace_info: dict[str, Any] | None = None
        if not interior:
            worldspace_lookup = lookups["worldspace"]
            worldspace_raw = _worldspace_raw_id(
                worldspace_lookup, masters_after, target_name
            )
            worldspace_info = {
                "formId": hex32(worldspace_raw),
                "rawFormId": worldspace_raw,
                "objectId": hex24(worldspace_raw & 0xFFFFFF),
                "editorId": worldspace_lookup.get("editorId"),
                "resolution": worldspace_lookup,
            }
        group_structure = _build_group_structure(
            interior=interior,
            raw_form_id=raw_form_id,
            block=block,
            subblock=subblock,
            grid=grid_values if not interior else None,
            worldspace_raw=worldspace_raw,
        )

        stored_plan_id = create_result.get("planId")
        if not stored_plan_id:
            raise _error(
                "Cell creation did not produce a pending plan.",
                "cell_create_failed",
            )
        plan = load_plan(stored_plan_id, home=home)
        draft = read_draft(plan)
        verification = _verify_cell_draft(
            draft,
            target_name=target_name,
            raw_form_id=raw_form_id,
            interior=interior,
            block=block,
            subblock=subblock,
            grid=grid_values if not interior else None,
            worldspace_raw=worldspace_raw,
            expected_editor_id=create_result.get("editorId"),
            expected_name=field_report.get("name"),
            localized=localized,
            expected_flags=int(field_report.get("flags") or 0),
            expected_lighting_hex=(
                (field_report.get("fields", {}).get("XCLL") or {}).get("hex")
            ),
            expected_water_height=(
                (
                    field_report.get("waterHeight"),
                    bytes.fromhex(
                        field_report.get("fields", {}).get("XCLW", {}).get("hex")
                    ),
                )
                if field_report.get("waterHeight") is not None
                and field_report.get("fields", {}).get("XCLW", {}).get("hex")
                else None
            ),
            reference_lookups=lookups,
            masters_after=masters_after,
        )

        report = {
            "action": "cell_create",
            "mode": create_result.get(
                "source", "template" if template is not None else "raw"
            ),
            "targetPath": create_result.get("targetPath"),
            "plugin": target_name,
            "signature": CELL_SIGNATURE,
            "formId": form_id_text,
            "rawFormId": raw_form_id,
            "editorId": create_result.get("editorId"),
            "symbol": create_result.get("symbol"),
            "source": create_result.get("source"),
            "template": create_result.get("template"),
            "interior": interior,
            "name": field_report.get("name"),
            "flags": field_report.get("flags"),
            "fields": field_report,
            "references": field_report.get("references"),
            "referenceResolutions": lookups,
            "worldspace": worldspace_info,
            "grid": field_report.get("grid"),
            "lighting": field_report.get("lighting"),
            "waterHeight": field_report.get("waterHeight"),
            "block": None if not interior else block,
            "subblock": None if not interior else subblock,
            "groupStructure": group_structure,
            "childrenGroup": group_structure["cellChildren"],
            "verification": verification,
            "mastersBefore": create_result.get("mastersBefore"),
            "mastersAfter": masters_after,
            "addedMasters": create_result.get("addedMasters"),
            "remappedSelfRecords": create_result.get("remappedSelfRecords"),
            "formIdAllocations": create_result.get("formIdAllocations"),
            "symbolicReferences": create_result.get("symbolicReferences"),
        }

        preview = dict(create_result.get("preview") or {})
        preview["cellCreate"] = report
        preview["groupStructure"] = group_structure
        existing_summary = str(preview.get("summary") or "")
        label = field_report.get("name") or create_result.get("editorId") or form_id_text
        if interior:
            addition = (
                f" Created CELL interior {form_id_text} ({label}) in type 2 block "
                f"{block} and type 3 sub-block {subblock} with type 6 cell children "
                f"group label {_label_bytes_for_form_id(raw_form_id).hex()}."
            )
        else:
            assert worldspace_raw is not None
            addition = (
                f" Created CELL exterior {form_id_text} ({label}) in worldspace "
                f"{hex32(worldspace_raw)} type 1 children group and type 4/5 cell "
                f"groups with type 6 cell children group label "
                f"{_label_bytes_for_form_id(raw_form_id).hex()}."
            )
        preview["summary"] = f"{existing_summary}{addition}".strip()

        metadata = dict(plan.get("metadata") or {})
        metadata["cellCreate"] = report
        update_plan(
            stored_plan_id,
            preview=preview,
            metadata=metadata,
            home=home,
        )

        if apply:
            applied = apply_plan(
                stored_plan_id,
                home=home,
                workspace=workspace,
                force=force,
            )
            final = dict(applied)
        else:
            final = dict(create_result)
            final["preview"] = preview
            final["metadata"] = metadata
        final.update(
            {
                "action": "cell_create",
                "cell": report,
                "cellCreate": report,
                "mode": report.get("mode"),
                "signature": CELL_SIGNATURE,
                "formId": form_id_text,
                "rawFormId": raw_form_id,
                "editorId": create_result.get("editorId"),
                "symbol": create_result.get("symbol"),
                "source": report.get("source"),
                "template": report.get("template"),
                "interior": interior,
                "name": field_report.get("name"),
                "flags": field_report.get("flags"),
                "fields": field_report,
                "block": None if not interior else block,
                "subblock": None if not interior else subblock,
                "worldspace": worldspace_info,
                "grid": field_report.get("grid"),
                "lighting": field_report.get("lighting"),
                "waterHeight": field_report.get("waterHeight"),
                "references": lookups,
                "groupStructure": group_structure,
                "childrenGroup": group_structure["cellChildren"],
                "verification": verification,
                "mastersBefore": report.get("mastersBefore"),
                "mastersAfter": report.get("mastersAfter"),
                "addedMasters": report.get("addedMasters"),
                "remappedSelfRecords": report.get("remappedSelfRecords"),
                "formIdAllocations": report.get("formIdAllocations"),
                "symbolicReferences": report.get("symbolicReferences"),
            }
        )
        return final


cell_create = create_cell


__all__ = [
    "CELL_SUBRECORD_ORDER",
    "CellCreateError",
    "build_cell_subrecords",
    "cell_create",
    "create_cell",
]
