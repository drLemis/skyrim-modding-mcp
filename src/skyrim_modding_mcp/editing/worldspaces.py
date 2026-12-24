"""Worldspace (WRLD) creation, world children group, and reference validation."""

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
from .plugins import OFFICIAL_MASTERS, PLUGIN_SUFFIXES
from .service import load_pending_plan, update_plan
from .store import load_plan, read_draft

WORLDSPACE_SIGNATURE = "WRLD"
WORLD_CHILDREN_GROUP_TYPE = 1
TOP_GROUP_TYPE = 0
GROUP_REST = b"\x00" * 8
LOCALIZED_FLAG = 0x00000080
MAX_SUBRECORD_BYTES = 0xFFFF
LAND_DATA_SIZE = 8
MAP_DATA_SIZE = 28
WORLD_MAP_OFFSET_SIZE = 16
OBJ_BOUNDS_SIZE = 8

REFERENCE_FIELDS = {
    "climate": "CNAM",
    "water": "NAM2",
    "lod_water_type": "NAM3",
    "music": "ZNAM",
}
REFERENCE_SIGNATURES = {
    "climate": frozenset({"CLMT"}),
    "water": frozenset({"WATR"}),
    "lod_water_type": frozenset({"WATR"}),
    "music": frozenset({"MUSC"}),
}


class WorldspaceCreateError(EditingError):
    """Structured error for worldspace creation and validation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_worldspace_create",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


def _error(message: str, code: str = "invalid_worldspace_create", **details: Any) -> WorldspaceCreateError:
    return WorldspaceCreateError(message, code=code, **details)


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


def _pair_values(value: Any, label: str, names: tuple[str, str], code: str) -> tuple[Any, Any]:
    if isinstance(value, (list, tuple)):
        if len(value) != 2:
            raise _error(
                f"{label} must contain exactly two numbers.",
                code,
                field=label,
            )
        return value[0], value[1]
    if isinstance(value, dict):
        first_key = next((key for key in value if _canon(key) in ("x", names[0])), None)
        second_key = next(
            (key for key in value if _canon(key) in ("y", "z", names[1])), None
        )
        if first_key is None or second_key is None:
            raise _error(
                f"{label} requires x and y values.",
                code,
                field=label,
            )
        extra = set(value) - {first_key, second_key}
        if extra:
            raise _error(
                f"{label} has unknown keys: {', '.join(sorted(str(k) for k in extra))}.",
                code,
                field=label,
            )
        return value[first_key], value[second_key]
    raise _error(f"{label} must be a two-number list or an x/y object.", code, field=label)


def _normalize_name(name: Any, *, localized: bool) -> bytes:
    if localized:
        if isinstance(name, bool) or not isinstance(name, int) or not 0 <= name <= 0xFFFFFFFF:
            raise _error(
                "Localized plugins store FULL as a 32-bit string table ID; pass name as an integer string ID.",
                "invalid_worldspace_name",
                field="name",
                localized=True,
            )
        return struct.pack("<I", name)
    if not isinstance(name, str) or not name.strip():
        raise _error(
            "name must be a nonempty display name string.",
            "invalid_worldspace_name",
            field="name",
        )
    return _text_bytes(name, "name", "invalid_worldspace_name")


def _normalize_world_flags(value: Any) -> int:
    return _int_value(value, "flags", 0, 0xFF, "invalid_worldspace_flags")


def _normalize_land_data(value: Any) -> tuple[bytes, dict[str, float]]:
    code = "invalid_land_data"
    if isinstance(value, dict) and not any(
        key in value for key in ("hex", "base64", "bytes", "text", "ascii", "encoding")
    ):
        mapped = {"landHeight": 0.0, "waterHeight": 0.0}
        keys = {
            "defaultlandheight": "landHeight",
            "landheight": "landHeight",
            "defaultwaterheight": "waterHeight",
            "waterheight": "waterHeight",
        }
        for key, item in value.items():
            target = keys.get(_canon(key))
            if target is None:
                raise _error(
                    f"land_data has unknown key {key!r}. Use default_land_height and default_water_height.",
                    code,
                    field="land_data",
                    key=str(key),
                )
            mapped[target] = _float_value(item, f"land_data.{target}", code)
        raw = struct.pack("<ff", mapped["landHeight"], mapped["waterHeight"])
        return raw, mapped
    raw = _fixed_bytes(value, "land_data", LAND_DATA_SIZE, code)
    land, water = struct.unpack("<ff", raw)
    return raw, {"landHeight": land, "waterHeight": water}


_MAP_KEYS = {
    "usablewidth": ("usableWidth", "int", -0x80000000, 0x7FFFFFFF),
    "usablex": ("usableWidth", "int", -0x80000000, 0x7FFFFFFF),
    "usableheight": ("usableHeight", "int", -0x80000000, 0x7FFFFFFF),
    "usabley": ("usableHeight", "int", -0x80000000, 0x7FFFFFFF),
    "nwcellx": ("nwCellX", "int16", -0x8000, 0x7FFF),
    "northwestcellx": ("nwCellX", "int16", -0x8000, 0x7FFF),
    "northwestx": ("nwCellX", "int16", -0x8000, 0x7FFF),
    "nwcelly": ("nwCellY", "int16", -0x8000, 0x7FFF),
    "northwestcelly": ("nwCellY", "int16", -0x8000, 0x7FFF),
    "northwesty": ("nwCellY", "int16", -0x8000, 0x7FFF),
    "secellx": ("seCellX", "int16", -0x8000, 0x7FFF),
    "southeastcellx": ("seCellX", "int16", -0x8000, 0x7FFF),
    "southeastx": ("seCellX", "int16", -0x8000, 0x7FFF),
    "secelly": ("seCellY", "int16", -0x8000, 0x7FFF),
    "southeastcelly": ("seCellY", "int16", -0x8000, 0x7FFF),
    "southeasty": ("seCellY", "int16", -0x8000, 0x7FFF),
    "minheight": ("minHeight", "float", 0, 0),
    "cameraminheight": ("minHeight", "float", 0, 0),
    "maxheight": ("maxHeight", "float", 0, 0),
    "cameramaxheight": ("maxHeight", "float", 0, 0),
    "initialpitch": ("initialPitch", "float", 0, 0),
    "camerainitialpitch": ("initialPitch", "float", 0, 0),
}
_MAP_GRID_KEYS = {
    "nwcellx": "nwCellX",
    "northwestcellx": "nwCellX",
    "northwestx": "nwCellX",
    "nwcelly": "nwCellY",
    "northwestcelly": "nwCellY",
    "northwesty": "nwCellY",
    "secellx": "seCellX",
    "southeastcellx": "seCellX",
    "southeastx": "seCellX",
    "secelly": "seCellY",
    "southeastcelly": "seCellY",
    "southeasty": "seCellY",
}


def _set_map_value(target: dict[str, Any], key: str, value: Any, code: str) -> None:
    entry = _MAP_KEYS.get(_canon(key))
    if entry is None:
        raise _error(
            f"map_data has unknown key {key!r}. Use usable_width, usable_height, "
            "nw_cell_x, nw_cell_y, se_cell_x, se_cell_y, min_height, max_height, initial_pitch, or a grid object.",
            code,
            field="map_data",
            key=str(key),
        )
    name, kind, minimum, maximum = entry
    if kind == "float":
        target[name] = _float_value(value, f"map_data.{name}", code)
    else:
        target[name] = _int_value(value, f"map_data.{name}", minimum, maximum, code)


def _apply_map_dict(target: dict[str, Any], value: dict[str, Any], code: str) -> None:
    for key, item in value.items():
        canon = _canon(key)
        if canon in ("usabledimensions", "usabledimension") and isinstance(item, dict):
            for axis, axis_value in item.items():
                axis_canon = _canon(axis)
                if axis_canon in ("x", "width"):
                    _set_map_value(target, "usableWidth", axis_value, code)
                elif axis_canon in ("y", "height"):
                    _set_map_value(target, "usableHeight", axis_value, code)
                else:
                    raise _error(
                        f"map_data usable_dimensions has unknown key {axis!r}.",
                        code,
                        field="map_data",
                    )
            continue
        if canon in ("cellcoordinates", "cells") and isinstance(item, dict):
            for side, side_value in item.items():
                side_canon = _canon(side)
                if side_canon in ("nwcell", "northwest", "nw"):
                    x, y = _pair_values(side_value, "map_data.nwCell", ("x", "y"), code)
                    _set_map_value(target, "nwCellX", x, code)
                    _set_map_value(target, "nwCellY", y, code)
                elif side_canon in ("secell", "southeast", "se"):
                    x, y = _pair_values(side_value, "map_data.seCell", ("x", "y"), code)
                    _set_map_value(target, "seCellX", x, code)
                    _set_map_value(target, "seCellY", y, code)
                else:
                    raise _error(
                        f"map_data cell_coordinates has unknown key {side!r}.",
                        code,
                        field="map_data",
                    )
            continue
        if canon in ("cameradata", "camera") and isinstance(item, dict):
            for camera_key, camera_value in item.items():
                _set_map_value(target, camera_key, camera_value, code)
            continue
        if canon in ("nw", "northwest", "nwcell") and isinstance(item, (dict, list, tuple)):
            x, y = _pair_values(item, "map_data.nwCell", ("x", "y"), code)
            _set_map_value(target, "nwCellX", x, code)
            _set_map_value(target, "nwCellY", y, code)
            continue
        if canon in ("se", "southeast", "secell") and isinstance(item, (dict, list, tuple)):
            x, y = _pair_values(item, "map_data.seCell", ("x", "y"), code)
            _set_map_value(target, "seCellX", x, code)
            _set_map_value(target, "seCellY", y, code)
            continue
        _set_map_value(target, key, item, code)


def _apply_grid(target: dict[str, Any], grid: Any) -> dict[str, int]:
    code = "invalid_grid"
    if not isinstance(grid, dict):
        raise _error(
            "grid must be an object with nw_cell_x, nw_cell_y, se_cell_x, and se_cell_y.",
            code,
            field="grid",
        )
    result: dict[str, int] = {}
    for key, item in grid.items():
        canon = _canon(key)
        if canon in ("nw", "northwest", "nwcell"):
            x, y = _pair_values(item, "grid.nwCell", ("x", "y"), code)
            target["nwCellX"] = _int_value(x, "grid.nwCellX", -0x8000, 0x7FFF, code)
            target["nwCellY"] = _int_value(y, "grid.nwCellY", -0x8000, 0x7FFF, code)
            result["nwCellX"] = target["nwCellX"]
            result["nwCellY"] = target["nwCellY"]
            continue
        if canon in ("se", "southeast", "secell"):
            x, y = _pair_values(item, "grid.seCell", ("x", "y"), code)
            target["seCellX"] = _int_value(x, "grid.seCellX", -0x8000, 0x7FFF, code)
            target["seCellY"] = _int_value(y, "grid.seCellY", -0x8000, 0x7FFF, code)
            result["seCellX"] = target["seCellX"]
            result["seCellY"] = target["seCellY"]
            continue
        name = _MAP_GRID_KEYS.get(canon)
        if name is None:
            raise _error(
                f"grid has unknown key {key!r}. Use nw_cell_x, nw_cell_y, se_cell_x, and se_cell_y.",
                code,
                field="grid",
                key=str(key),
            )
        parsed = _int_value(item, f"grid.{name}", -0x8000, 0x7FFF, code)
        target[name] = parsed
        result[name] = parsed
    return result


def _normalize_map_data(
    map_data: Any, grid: Any
) -> tuple[bytes | None, dict[str, Any] | None, dict[str, int] | None]:
    if map_data is None and grid is None:
        return None, None, None
    code = "invalid_map_data"
    values: dict[str, Any] = {
        "usableWidth": 0,
        "usableHeight": 0,
        "nwCellX": 0,
        "nwCellY": 0,
        "seCellX": 0,
        "seCellY": 0,
        "minHeight": 0.0,
        "maxHeight": 0.0,
        "initialPitch": 0.0,
    }
    if map_data is not None:
        if isinstance(map_data, dict):
            raw_keys = ("hex", "base64", "bytes", "text", "ascii", "encoding")
            if any(key in map_data for key in raw_keys):
                raw = _fixed_bytes(map_data, "map_data", MAP_DATA_SIZE, code)
                unpacked = struct.unpack("<iihhhhfff", raw)
                names = (
                    "usableWidth",
                    "usableHeight",
                    "nwCellX",
                    "nwCellY",
                    "seCellX",
                    "seCellY",
                    "minHeight",
                    "maxHeight",
                    "initialPitch",
                )
                values.update(dict(zip(names, unpacked)))
            else:
                _apply_map_dict(values, map_data, code)
        else:
            raw = _fixed_bytes(map_data, "map_data", MAP_DATA_SIZE, code)
            unpacked = struct.unpack("<iihhhhfff", raw)
            names = (
                "usableWidth",
                "usableHeight",
                "nwCellX",
                "nwCellY",
                "seCellX",
                "seCellY",
                "minHeight",
                "maxHeight",
                "initialPitch",
            )
            values.update(dict(zip(names, unpacked)))
    grid_report: dict[str, int] | None = None
    if grid is not None:
        grid_report = _apply_grid(values, grid)
    raw = struct.pack(
        "<iihhhhfff",
        values["usableWidth"],
        values["usableHeight"],
        values["nwCellX"],
        values["nwCellY"],
        values["seCellX"],
        values["seCellY"],
        values["minHeight"],
        values["maxHeight"],
        values["initialPitch"],
    )
    reported = dict(values)
    reported["hex"] = raw.hex()
    return raw, reported, grid_report


def _normalize_world_map_offset(value: Any) -> tuple[bytes, dict[str, float]]:
    code = "invalid_world_map_offset"
    if isinstance(value, dict) and not any(
        key in value for key in ("hex", "base64", "bytes", "text", "ascii", "encoding")
    ):
        mapped = {
            "worldMapScale": 0.0,
            "cellXOffset": 0.0,
            "cellYOffset": 0.0,
            "cellZOffset": 0.0,
        }
        keys = {
            "worldmapscale": "worldMapScale",
            "mapscale": "worldMapScale",
            "scalex": "worldMapScale",
            "cellxoffset": "cellXOffset",
            "cellyoffset": "cellYOffset",
            "cellzoffset": "cellZOffset",
        }
        for key, item in value.items():
            target = keys.get(_canon(key))
            if target is None:
                raise _error(
                    f"world_map_offset has unknown key {key!r}. Use world_map_scale, cell_x_offset, cell_y_offset, and cell_z_offset.",
                    code,
                    field="world_map_offset",
                    key=str(key),
                )
            mapped[target] = _float_value(item, f"world_map_offset.{target}", code)
        raw = struct.pack(
            "<ffff",
            mapped["worldMapScale"],
            mapped["cellXOffset"],
            mapped["cellYOffset"],
            mapped["cellZOffset"],
        )
        return raw, mapped
    raw = _fixed_bytes(value, "world_map_offset", WORLD_MAP_OFFSET_SIZE, code)
    scale, offset_x, offset_y, offset_z = struct.unpack("<ffff", raw)
    return raw, {
        "worldMapScale": scale,
        "cellXOffset": offset_x,
        "cellYOffset": offset_y,
        "cellZOffset": offset_z,
    }


def _normalize_object_bounds(value: Any) -> tuple[bytes, bytes, dict[str, Any]]:
    code = "invalid_object_bounds"
    if not isinstance(value, dict):
        raise _error(
            "object_bounds must be an object with min [x, y] and max [x, y].",
            code,
            field="object_bounds",
        )
    min_key = next((key for key in value if _canon(key) == "min"), None)
    max_key = next((key for key in value if _canon(key) == "max"), None)
    if min_key is not None or max_key is not None:
        if min_key is None or max_key is None:
            raise _error(
                "object_bounds requires both min and max pairs.",
                code,
                field="object_bounds",
            )
        extra = set(value) - {min_key, max_key}
        if extra:
            raise _error(
                f"object_bounds has unknown keys: {', '.join(sorted(str(k) for k in extra))}.",
                code,
                field="object_bounds",
            )
        min_pair = _pair_values(value[min_key], "object_bounds.min", ("x", "y"), code)
        max_pair = _pair_values(value[max_key], "object_bounds.max", ("x", "y"), code)
    else:
        min_values: dict[str, Any] = {}
        max_values: dict[str, Any] = {}
        for key, item in value.items():
            canon = _canon(key)
            if canon in ("minx", "miny"):
                min_values[canon] = item
            elif canon in ("maxx", "maxy"):
                max_values[canon] = item
            else:
                raise _error(
                    f"object_bounds has unknown key {key!r}. Use min/max pairs or min_x, min_y, max_x, max_y.",
                    code,
                    field="object_bounds",
                    key=str(key),
                )
        if set(min_values) != {"minx", "miny"} or set(max_values) != {"maxx", "maxy"}:
            raise _error(
                "object_bounds requires min_x, min_y, max_x, and max_y.",
                code,
                field="object_bounds",
            )
        min_pair = (min_values["minx"], min_values["miny"])
        max_pair = (max_values["maxx"], max_values["maxy"])
    min_raw = struct.pack(
        "<ff",
        _float_value(min_pair[0], "object_bounds.min.x", code),
        _float_value(min_pair[1], "object_bounds.min.y", code),
    )
    max_raw = struct.pack(
        "<ff",
        _float_value(max_pair[0], "object_bounds.max.x", code),
        _float_value(max_pair[1], "object_bounds.max.y", code),
    )
    reported = {
        "min": [struct.unpack("<f", min_raw[0:4])[0], struct.unpack("<f", min_raw[4:8])[0]],
        "max": [struct.unpack("<f", max_raw[0:4])[0], struct.unpack("<f", max_raw[4:8])[0]],
    }
    return min_raw, max_raw, reported


def _normalize_offset_data(value: Any) -> list[bytes] | None:
    if value is None:
        return None
    code = "invalid_offset_data"
    if isinstance(value, (bytes, bytearray, str, dict)):
        return [_decode_raw_bytes(value, "offset_data", code)]
    if isinstance(value, (list, tuple)):
        if all(isinstance(item, int) and not isinstance(item, bool) for item in value):
            return [_decode_raw_bytes(list(value), "offset_data", code)]
        return [_decode_raw_bytes(item, "offset_data", code) for item in value]
    raise _error(
        "offset_data must be a raw payload, a byte list, or a list of raw OFST payloads.",
        code,
        field="offset_data",
    )


def build_worldspace_subrecords(
    *,
    name: Any = None,
    flags: Any = None,
    climate: Any = None,
    water: Any = None,
    lod_water_type: Any = None,
    lod_water_height: Any = None,
    land_data: Any = None,
    map_data: Any = None,
    grid: Any = None,
    world_map_offset: Any = None,
    distant_lod_multiplier: Any = None,
    object_bounds: Any = None,
    music: Any = None,
    hd_lod_diffuse_texture: Any = None,
    hd_lod_normal_texture: Any = None,
    offset_data: Any = None,
    localized: bool = False,
    include_default_flags: bool = True,
) -> tuple[list[tuple[str, Any]], dict[str, Any]]:
    """Build WRLD subrecord specs and a normalized report.

    The returned list contains ``(signature, payload)`` pairs in canonical WRLD
    subrecord order. Payload is raw bytes except for FormID references, which
    use ``{"formid": value}`` so the record-creation resolver can resolve them
    and add required masters.
    """
    specs: list[tuple[str, Any]] = []
    report: dict[str, Any] = {
        "name": None,
        "flags": None,
        "references": {},
        "fields": {},
        "mapData": None,
        "grid": None,
    }

    if name is not None:
        full = _normalize_name(name, localized=localized)
        specs.append(("FULL", full))
        report["name"] = name
        report["fields"]["FULL"] = {"hex": full.hex(), **({"text": name} if isinstance(name, str) else {"stringId": name})}

    if climate is not None:
        specs.append(("CNAM", {"formid": climate}))
        report["references"]["climate"] = climate
    if water is not None:
        specs.append(("NAM2", {"formid": water}))
        report["references"]["water"] = water
    if lod_water_type is not None:
        specs.append(("NAM3", {"formid": lod_water_type}))
        report["references"]["lodWaterType"] = lod_water_type

    if lod_water_height is not None:
        payload = _f32(lod_water_height, "lod_water_height", "invalid_lod_water_height")
        specs.append(("NAM4", payload))
        report["fields"]["NAM4"] = {"value": struct.unpack("<f", payload)[0], "hex": payload.hex()}

    if land_data is not None:
        payload, land_report = _normalize_land_data(land_data)
        specs.append(("DNAM", payload))
        report["fields"]["DNAM"] = {**land_report, "hex": payload.hex()}

    map_payload, map_report, grid_report = _normalize_map_data(map_data, grid)
    if map_payload is not None:
        specs.append(("MNAM", map_payload))
        report["mapData"] = map_report
        report["grid"] = grid_report
        report["fields"]["MNAM"] = map_report

    if world_map_offset is not None:
        payload, offset_report = _normalize_world_map_offset(world_map_offset)
        specs.append(("ONAM", payload))
        report["fields"]["ONAM"] = {**offset_report, "hex": payload.hex()}

    if distant_lod_multiplier is not None:
        payload = _f32(
            distant_lod_multiplier,
            "distant_lod_multiplier",
            "invalid_distant_lod_multiplier",
        )
        specs.append(("NAMA", payload))
        report["fields"]["NAMA"] = {
            "value": struct.unpack("<f", payload)[0],
            "hex": payload.hex(),
        }

    if flags is not None:
        clean_flags = _normalize_world_flags(flags)
        specs.append(("DATA", bytes([clean_flags])))
        report["flags"] = clean_flags
        report["fields"]["DATA"] = {"value": clean_flags, "hex": f"{clean_flags:02x}"}
    elif include_default_flags:
        specs.append(("DATA", b"\x00"))
        report["flags"] = 0
        report["fields"]["DATA"] = {"value": 0, "hex": "00"}

    if object_bounds is not None:
        min_raw, max_raw, bounds_report = _normalize_object_bounds(object_bounds)
        specs.append(("NAM0", min_raw))
        specs.append(("NAM9", max_raw))
        report["fields"]["NAM0"] = {"value": bounds_report["min"], "hex": min_raw.hex()}
        report["fields"]["NAM9"] = {"value": bounds_report["max"], "hex": max_raw.hex()}

    if music is not None:
        specs.append(("ZNAM", {"formid": music}))
        report["references"]["music"] = music

    if hd_lod_diffuse_texture is not None:
        payload = _text_bytes(
            hd_lod_diffuse_texture,
            "hd_lod_diffuse_texture",
            "invalid_hd_lod_texture",
        )
        specs.append(("TNAM", payload))
        report["fields"]["TNAM"] = {
            "value": hd_lod_diffuse_texture,
            "hex": payload.hex(),
        }
    if hd_lod_normal_texture is not None:
        payload = _text_bytes(
            hd_lod_normal_texture,
            "hd_lod_normal_texture",
            "invalid_hd_lod_texture",
        )
        specs.append(("UNAM", payload))
        report["fields"]["UNAM"] = {
            "value": hd_lod_normal_texture,
            "hex": payload.hex(),
        }

    if offset_data is not None:
        payloads = _normalize_offset_data(offset_data)
        assert payloads is not None
        for payload in payloads:
            specs.append(("OFST", payload))
        report["fields"]["OFST"] = [payload.hex() for payload in payloads]

    return specs, report


def _record_signature(record: _records.RawRecord) -> str:
    return record.signature.decode("ascii", "replace").upper()


def _validate_reference(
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
            return {
                "value": value,
                "source": "symbol",
                "symbol": text,
                "signature": signature or None,
                "formId": entry.get("formId"),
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
            # EditorID: consult the active index first, then local plugin records.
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
                        "objectId": hex24(int(object_id)),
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
                "objectId": hex24(local_record.form_id & 0xFFFFFF),
                "signature": signature,
                "editorId": _records._record_editor_id(local_record),
            }
        numeric = int(parsed) & 0xFFFFFFFF

    origin: str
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
        local_record = None
        self_slot = len(base_plugin.masters)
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
            "objectId": hex24(object_id),
            "signature": signature,
            "editorId": _records._record_editor_id(local_record),
        }
    return {
        "value": value,
        "source": "master",
        "origin": origin,
        "objectId": hex24(object_id),
        "resolved": False,
    }


def _derive_editor_id(name: Any) -> str | None:
    if not isinstance(name, str):
        return None
    cleaned = "".join(ch for ch in name if ch.isalnum() or ch in ("_", "-"))
    return cleaned or None


WRLD_SUBRECORD_ORDER = (
    "EDID",
    "FULL",
    "CNAM",
    "NAM2",
    "NAM3",
    "NAM4",
    "DNAM",
    "MNAM",
    "ONAM",
    "NAMA",
    "DATA",
    "NAM0",
    "NAM9",
    "ZNAM",
    "TNAM",
    "UNAM",
    "OFST",
)


def _overlay_template_subrecords(
    existing: list[tuple[bytes, bytes]],
    specs: list[tuple[str, Any]],
) -> list[tuple[str, Any]]:
    """Merge worldspace overrides into template subrecords in WRLD order."""
    desired: dict[str, list[Any]] = {}
    for signature, payload in specs:
        desired.setdefault(signature.upper(), []).append(payload)
    existing_by_signature: dict[str, list[bytes]] = {}
    unknown: list[tuple[str, Any]] = []
    for signature, payload in existing:
        signature_text = signature.decode("ascii", "replace").upper()
        if signature_text in WRLD_SUBRECORD_ORDER:
            existing_by_signature.setdefault(signature_text, []).append(payload)
        else:
            unknown.append((signature_text, payload))
    result: list[tuple[str, Any]] = []
    for signature in WRLD_SUBRECORD_ORDER:
        payloads = desired.get(signature)
        if payloads is None:
            payloads = existing_by_signature.get(signature, [])
        for payload in payloads:
            result.append((signature, payload))
    result.extend(unknown)
    for signature, payloads in desired.items():
        if signature not in WRLD_SUBRECORD_ORDER:
            for payload in payloads:
                result.append((signature, payload))
    return result


def create_worldspace(
    target: str | Path,
    *,
    name: Any = None,
    editor_id: str | None = None,
    form_id: str | int | None = None,
    template: Any = None,
    template_plugin: str | Path | None = None,
    flags: int | None = None,
    climate: Any = None,
    water: Any = None,
    lod_water_type: Any = None,
    lod_water_height: float | None = None,
    land_data: Any = None,
    map_data: Any = None,
    grid: Any = None,
    world_map_offset: Any = None,
    distant_lod_multiplier: float | None = None,
    object_bounds: Any = None,
    music: Any = None,
    hd_lod_diffuse_texture: str | None = None,
    hd_lod_normal_texture: str | None = None,
    offset_data: Any = None,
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
    """Create a WRLD record with its worldspace children group.

    The record is placed in a top-level ``WRLD`` group followed by a type 1
    world children group whose 4-byte label is the new worldspace FormID. The
    tool previews a pending plan by default and applies it once with
    ``apply=True``. Referenced records resolve through EditorID/FormID lookups
    or plan symbols, and required masters are added before the draft is saved.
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
    if template is not None and template_plugin is not None and not template_plugin:
        raise _error("template_plugin must be a plugin file name.", "invalid_template")
    if name is None and editor_id is None and template is None:
        raise _error(
            "Worldspace creation requires a name or editor_id.",
            "invalid_worldspace_name",
            field="name",
        )
    if name is not None and not isinstance(name, (str, int)):
        raise _error(
            "name must be a display name string or a localized string table ID integer.",
            "invalid_worldspace_name",
            field="name",
        )
    if name is not None and isinstance(name, bool):
        raise _error(
            "name must be a display name string or a localized string table ID integer.",
            "invalid_worldspace_name",
            field="name",
        )
    if editor_id is not None and not isinstance(editor_id, str):
        raise _error("editor_id must be a string.", "invalid_editor_id")
    if fields is not None and not isinstance(fields, list):
        raise _error("fields must be a list of operation objects.", "invalid_operation")
    if operations is not None and not isinstance(operations, list):
        raise _error("operations must be a list of operation objects.", "invalid_operation")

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
        if template is not None and name is None and editor_id is None:
            # Keep the template's display name and editor ID unless overridden.
            pass
        elif template is None and editor_id is None:
            derived = _derive_editor_id(name)
            if derived is None:
                raise _error(
                    "editor_id could not be derived from name; pass editor_id explicitly.",
                    "invalid_editor_id",
                    field="editor_id",
                )
            editor_id = derived

        # Validate references before building subrecords or staging a plan.
        lookups: dict[str, Any] = {}
        for field, value in (
            ("climate", climate),
            ("water", water),
            ("lod_water_type", lod_water_type),
            ("music", music),
        ):
            if value is None:
                continue
            lookups[field] = _validate_reference(
                value,
                field,
                target_name=target_name,
                base_plugin=base_plugin,
                symbolic_refs=symbolic_refs,
                lookup=lookup_record,
            )

        if template is not None:
            specs, field_report = build_worldspace_subrecords(
                name=name,
                flags=flags,
                climate=climate,
                water=water,
                lod_water_type=lod_water_type,
                lod_water_height=lod_water_height,
                land_data=land_data,
                map_data=map_data,
                grid=grid,
                world_map_offset=world_map_offset,
                distant_lod_multiplier=distant_lod_multiplier,
                object_bounds=object_bounds,
                music=music,
                hd_lod_diffuse_texture=hd_lod_diffuse_texture,
                hd_lod_normal_texture=hd_lod_normal_texture,
                offset_data=offset_data,
                localized=localized,
                include_default_flags=False,
            )
            create_result = _new_records.create_record(
                target_path,
                signature="WRLD",
                editor_id=editor_id,
                form_id=form_id,
                template=template,
                template_plugin=template_plugin,
                fields=fields,
                operations=operations,
                flags=record_flags,
                form_version=form_version,
                symbol=symbol,
                masters=masters,
                plan_id=plan_id,
                apply=apply,
                force=force,
                allow_official_master=allow_official_master,
                home=home,
                workspace=workspace,
                resolve_form_id=resolve_form_id,
                lookup_record=lookup_record,
                _extra_groups=_world_children_group_builder,
                _template_specs_builder=lambda existing: _overlay_template_subrecords(
                    existing, specs
                ),
            )
        else:
            specs, field_report = build_worldspace_subrecords(
                name=name,
                flags=flags,
                climate=climate,
                water=water,
                lod_water_type=lod_water_type,
                lod_water_height=lod_water_height,
                land_data=land_data,
                map_data=map_data,
                grid=grid,
                world_map_offset=world_map_offset,
                distant_lod_multiplier=distant_lod_multiplier,
                object_bounds=object_bounds,
                music=music,
                hd_lod_diffuse_texture=hd_lod_diffuse_texture,
                hd_lod_normal_texture=hd_lod_normal_texture,
                offset_data=offset_data,
                localized=localized,
                include_default_flags=True,
            )
            subrecord_specs = [
                {"signature": signature, "payload": payload}
                for signature, payload in specs
            ]
            create_result = _new_records.create_record(
                target_path,
                signature="WRLD",
                editor_id=editor_id,
                form_id=form_id,
                subrecords=subrecord_specs,
                fields=fields,
                operations=operations,
                flags=record_flags,
                form_version=form_version,
                symbol=symbol,
                masters=masters,
                plan_id=plan_id,
                apply=apply,
                force=force,
                allow_official_master=allow_official_master,
                home=home,
                workspace=workspace,
                resolve_form_id=resolve_form_id,
                lookup_record=lookup_record,
                _extra_groups=_world_children_group_builder,
            )

        result = dict(create_result)
        raw_form_id = int(result.get("rawFormId") or 0)
        form_id_text = result.get("formId") or hex32(raw_form_id)
        children_label_hex = struct.pack("<I", raw_form_id & 0xFFFFFFFF).hex()
        group_structure = {
            "worldspaceGroup": {
                "label": WORLDSPACE_SIGNATURE,
                "type": TOP_GROUP_TYPE,
            },
            "childrenGroup": {
                "id": "worldspace_children",
                "groupType": WORLD_CHILDREN_GROUP_TYPE,
                "type": WORLD_CHILDREN_GROUP_TYPE,
                "labelFormId": form_id_text,
                "labelHex": children_label_hex,
                "labelBytes": list(struct.pack("<I", raw_form_id & 0xFFFFFFFF)),
                "empty": True,
            },
            "recordGroupType": TOP_GROUP_TYPE,
            "childrenGroupType": WORLD_CHILDREN_GROUP_TYPE,
        }
        report = {
            "action": "worldspace_create",
            "mode": result.get("source", "template" if template is not None else "raw"),
            "targetPath": result.get("targetPath"),
            "plugin": target_name,
            "signature": WORLDSPACE_SIGNATURE,
            "formId": form_id_text,
            "rawFormId": raw_form_id,
            "editorId": result.get("editorId"),
            "symbol": result.get("symbol"),
            "source": result.get("source"),
            "template": result.get("template"),
            "name": field_report.get("name"),
            "flags": field_report.get("flags"),
            "fields": field_report,
            "references": field_report.get("references"),
            "referenceResolutions": lookups,
            "mapData": field_report.get("mapData"),
            "grid": field_report.get("grid"),
            "groupStructure": group_structure,
            "childrenGroup": group_structure["childrenGroup"],
            "mastersBefore": result.get("mastersBefore"),
            "mastersAfter": result.get("mastersAfter"),
            "addedMasters": result.get("addedMasters"),
            "remappedSelfRecords": result.get("remappedSelfRecords"),
            "formIdAllocations": result.get("formIdAllocations"),
            "symbolicReferences": result.get("symbolicReferences"),
        }
        preview = result.get("preview")
        if isinstance(preview, dict):
            preview["worldspaceCreate"] = report
            preview["groupStructure"] = group_structure
            existing_summary = str(preview.get("summary") or "")
            label = field_report.get("name") or result.get("editorId") or form_id_text
            addition = (
                f" Created WRLD worldspace {form_id_text} ({label}) with type 1 "
                f"world children group label {children_label_hex}."
            )
            preview["summary"] = f"{existing_summary}{addition}".strip()
            result["preview"] = preview
        result.update(
            {
                "action": "worldspace_create",
                "worldspace": report,
                "worldspaceCreate": report,
                "groupStructure": group_structure,
                "childrenGroup": group_structure["childrenGroup"],
                "name": field_report.get("name"),
                "flags": field_report.get("flags"),
                "mapData": field_report.get("mapData"),
                "grid": field_report.get("grid"),
                "references": lookups,
            }
        )
        stored_plan_id = result.get("planId")
        if stored_plan_id and result.get("status") == "pending":
            plan = load_plan(stored_plan_id, home=home)
            metadata = dict(plan.get("metadata") or {})
            metadata["worldspaceCreate"] = report
            updated = update_plan(
                stored_plan_id,
                preview=result.get("preview"),
                metadata=metadata,
                home=home,
            )
            for key, value in updated.items():
                if key not in ("preview", "metadata"):
                    result.setdefault(key, value)
        return result


def _world_children_group_builder(form_id: int) -> list[_records.RawGroup]:
    label = struct.pack("<I", int(form_id) & 0xFFFFFFFF)
    return [
        _records.RawGroup(
            label=label,
            group_type=WORLD_CHILDREN_GROUP_TYPE,
            rest=GROUP_REST,
            children=[],
        )
    ]


worldspace_create = create_worldspace


__all__ = [
    "WorldspaceCreateError",
    "build_worldspace_subrecords",
    "create_worldspace",
    "worldspace_create",
]
