"""Navmesh (NAVM) and navmesh info map (NAVI) authoring.

NAVM records store one NVNM geometry subrecord with a pathing cell link,
vertices, triangles, edge links (adjacency), door and cover triangles, bounds,
and a grid acceleration structure. A NAVM record lives in the linked cell's
type 9 temporary children group inside its type 6 cell children group. Every
navmesh-adding plugin also merges the navmesh into a NAVI record; when the
target has no NAVI record, this module creates an override of the Skyrim.esm
NAVI record and adds Skyrim.esm as a master when needed.
"""

from __future__ import annotations

import copy
import math
import struct
from pathlib import Path
from typing import Any, Callable

from ..ids import hex24, hex32, parse_form_id, plugin_key
from . import new_records as _new_records
from . import records as _records
from .containers_leveled import (
    AuthoringError,
    _AuthoringResolver,
    _check_target,
    _schema_findings_for,
    _stage_edit,
)
from .errors import EditingError
from .paths import EDIT_LOCK
from .service import load_pending_plan
from .store import read_draft

NAVM_SIGNATURE = b"NAVM"
NAVI_SIGNATURE = b"NAVI"
NVNM_SIGNATURE = b"NVNM"
NVER_SIGNATURE = b"NVER"
NVMI_SIGNATURE = b"NVMI"
PNAM_SIGNATURE = b"PNAM"
ONAM_SIGNATURE = b"ONAM"
NNAM_SIGNATURE = b"NNAM"
CELL_SIGNATURE = b"CELL"
WRLD_SIGNATURE = b"WRLD"
NVNM_VERSION = 12
NVER_VERSION = 12
DEFAULT_PATHING_CRC = 0xA5E9A03C
DEFAULT_DOOR_CRC = 0xE48B73F3
DEFAULT_NAVI_ORIGIN = "Skyrim.esm"
DEFAULT_NAVI_OBJECT_ID = 0x0012FB4
INTERIOR_CELL_FLAG = 0x0001
TOP_GROUP_TYPE = 0
WORLD_CHILDREN_GROUP_TYPE = 1
CELL_CHILDREN_GROUP_TYPE = 6
PERSISTENT_CHILDREN_GROUP_TYPE = 8
TEMPORARY_CHILDREN_GROUP_TYPE = 9
GROUP_REST = b"\x00" * 8

MAX_VERTICES = 32768
MAX_TRIANGLES = 65535
MAX_EDGE_LINKS = 32767
MAX_DOOR_TRIANGLES = 65535
MAX_COVER_TRIANGLES = 65535
MAX_BASE_OBJECTS = 4096
MAX_CONNECTORS = 32768
MAX_GRID_DIVISOR = 64
MAX_GRID_CELLS = MAX_GRID_DIVISOR * MAX_GRID_DIVISOR
MAX_REPORT_ITEMS = 32
MAX_NVNM_BYTES = 16 * 1024 * 1024
TRIANGLE_FLAG_EDGE_BITS = (0x0001, 0x0002, 0x0004)
BASE_OBJECT_SIGNATURES = frozenset({"CONT", "FURN", "NULL", "STAT", "TREE"})
DEGENERATE_EPSILON = 1e-12

KNOWN_NAVM_SUBRECORDS = {b"EDID", b"NVNM", b"PNAM", b"ONAM", b"NNAM"}


class NavmeshError(AuthoringError):
    """Structured error for navmesh creation, editing, and validation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_navmesh",
        **details: Any,
    ) -> None:
        super().__init__(message, code=code, **details)


def _error(message: str, code: str = "invalid_navmesh", **details: Any) -> NavmeshError:
    return NavmeshError(message, code=code, **details)


def _canon(key: Any) -> str:
    return str(key).strip().casefold().replace("_", "").replace("-", "").replace(" ", "")


def _int_value(
    value: Any,
    label: str,
    minimum: int,
    maximum: int,
    code: str = "invalid_value",
) -> int:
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


def _float_value(value: Any, label: str, code: str = "invalid_value") -> float:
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


def _f32_round(value: float) -> float:
    return struct.unpack("<f", struct.pack("<f", float(value)))[0]


def _normalize_editor_id(value: Any) -> str | None:
    try:
        return _new_records._normalize_editor_id(value)
    except EditingError as exc:
        raise _error(exc.message, exc.code, **exc.details) from exc


def _normalize_symbol(value: Any) -> str | None:
    try:
        return _new_records._normalize_symbol(value)
    except EditingError as exc:
        raise _error(exc.message, exc.code, **exc.details) from exc


def _normalize_common_flags(
    apply: Any,
    force: Any,
    allow_official_master: Any,
) -> None:
    if not isinstance(apply, bool):
        raise _error("apply must be true or false.", "invalid_apply")
    if not isinstance(force, bool):
        raise _error("force must be true or false.", "invalid_force")
    if not isinstance(allow_official_master, bool):
        raise _error(
            "allow_official_master must be true or false.",
            "invalid_allow_official_master",
        )


# ---------------------------------------------------------------------------
# Geometry input normalization
# ---------------------------------------------------------------------------


def _normalize_vertex(value: Any, label: str) -> list[float]:
    code = "invalid_vertices"
    if isinstance(value, dict):
        mapped: dict[str, Any] = {}
        for key, item in value.items():
            canon = _canon(key)
            if canon in ("x", "y", "z"):
                mapped[canon] = item
            else:
                raise _error(
                    f"{label} has unknown key {key!r}. Use x, y, and z.",
                    code,
                    field=label,
                    key=str(key),
                )
        if set(mapped) != {"x", "y", "z"}:
            raise _error(
                f"{label} requires x, y, and z coordinates.",
                code,
                field=label,
            )
        values = [mapped["x"], mapped["y"], mapped["z"]]
    elif isinstance(value, (list, tuple)):
        if len(value) != 3:
            raise _error(
                f"{label} must contain exactly three coordinates.",
                code,
                field=label,
            )
        values = list(value)
    else:
        raise _error(
            f"{label} must be an [x, y, z] list or an object with x, y, and z.",
            code,
            field=label,
        )
    return [
        _float_value(item, f"{label}[{axis}]", code)
        for axis, item in enumerate(values)
    ]


def _normalize_vertices(value: Any) -> list[list[float]]:
    if not isinstance(value, (list, tuple)):
        raise _error(
            "vertices must be a list of [x, y, z] coordinates or x/y/z objects.",
            "invalid_vertices",
            field="vertices",
        )
    if len(value) > MAX_VERTICES:
        raise _error(
            f"vertices can contain at most {MAX_VERTICES} entries; got {len(value)}.",
            "invalid_vertices",
            field="vertices",
            count=len(value),
            maximum=MAX_VERTICES,
        )
    result: list[list[float]] = []
    for index, item in enumerate(value):
        result.append(_normalize_vertex(item, f"vertices[{index}]"))
    return result


def _normalize_triangle(value: Any, label: str) -> dict[str, Any]:
    code = "invalid_triangle"
    if isinstance(value, dict):
        vertices_value: Any = None
        edges_value: Any = None
        flags_value: Any = None
        cover_value: Any = None
        v_map: dict[str, Any] = {}
        e_map: dict[str, Any] = {}
        for key, item in value.items():
            canon = _canon(key)
            if canon in ("vertices", "verts", "indices", "triangle", "vertexindices"):
                vertices_value = item
            elif canon in ("edges", "edge", "links", "adjacency", "edgelinks"):
                edges_value = item
            elif canon in ("v0", "vertex0", "a"):
                v_map["0"] = item
            elif canon in ("v1", "vertex1", "b"):
                v_map["1"] = item
            elif canon in ("v2", "vertex2", "c"):
                v_map["2"] = item
            elif canon in ("e01", "edge01", "edge0"):
                e_map["0"] = item
            elif canon in ("e12", "edge12", "edge1"):
                e_map["1"] = item
            elif canon in ("e20", "edge20", "edge2"):
                e_map["2"] = item
            elif canon in ("flags", "triangleflags"):
                flags_value = item
            elif canon in ("coverflags", "cover", "coverflag"):
                cover_value = item
            else:
                raise _error(
                    f"{label} has unknown key {key!r}.",
                    code,
                    field=label,
                    key=str(key),
                )
        if vertices_value is None:
            if set(v_map) == {"0", "1", "2"}:
                vertices_value = [v_map["0"], v_map["1"], v_map["2"]]
            else:
                raise _error(
                    f"{label} requires vertices [v0, v1, v2].",
                    code,
                    field=label,
                )
        if edges_value is None and e_map:
            if set(e_map) != {"0", "1", "2"}:
                raise _error(
                    f"{label} requires all three edge link indices or none.",
                    code,
                    field=label,
                )
            edges_value = [e_map["0"], e_map["1"], e_map["2"]]
    elif isinstance(value, (list, tuple)):
        if len(value) not in (3, 6):
            raise _error(
                f"{label} must contain three vertex indices or six vertex and edge indices.",
                code,
                field=label,
            )
        vertices_value = list(value[:3])
        edges_value = list(value[3:]) if len(value) == 6 else None
        flags_value = None
        cover_value = None
    else:
        raise _error(
            f"{label} must be a triangle object or a list of vertex indices.",
            code,
            field=label,
        )
    if not isinstance(vertices_value, (list, tuple)) or len(vertices_value) != 3:
        raise _error(
            f"{label} must provide exactly three vertex indices.",
            code,
            field=label,
        )
    indices = [
        _int_value(item, f"{label}.vertices[{index}]", 0, 0x7FFF, code)
        for index, item in enumerate(vertices_value)
    ]
    if edges_value is None:
        edges = [-1, -1, -1]
        flags_explicit = False
    else:
        if not isinstance(edges_value, (list, tuple)) or len(edges_value) != 3:
            raise _error(
                f"{label} must provide exactly three edge link indices.",
                code="invalid_edge_link_index",
                field=label,
            )
        edges = [
            _int_value(
                item,
                f"{label}.edges[{index}]",
                -1,
                0x7FFF,
                "invalid_edge_link_index",
            )
            for index, item in enumerate(edges_value)
        ]
        flags_explicit = flags_value is not None
    if flags_value is None:
        flags = 0
        for bit, edge_index in zip(TRIANGLE_FLAG_EDGE_BITS, edges):
            if edge_index >= 0:
                flags |= bit
    else:
        flags = _int_value(flags_value, f"{label}.flags", 0, 0xFFFF, code)
    cover_flags = (
        _int_value(cover_value, f"{label}.cover_flags", 0, 0xFFFF, code)
        if cover_value is not None
        else 0
    )
    del flags_explicit
    return {
        "vertices": indices,
        "edges": edges,
        "flags": int(flags),
        "coverFlags": int(cover_flags),
    }


def _normalize_triangles(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, (list, tuple)):
        raise _error(
            "triangles must be a list of triangle objects or vertex-index lists.",
            "invalid_triangle",
            field="triangles",
        )
    if len(value) > MAX_TRIANGLES:
        raise _error(
            f"triangles can contain at most {MAX_TRIANGLES} entries; got {len(value)}.",
            "invalid_triangle",
            field="triangles",
            count=len(value),
            maximum=MAX_TRIANGLES,
        )
    return [
        _normalize_triangle(item, f"triangles[{index}]")
        for index, item in enumerate(value)
    ]


def _normalize_edge_links(value: Any, label: str = "edge_links") -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise _error(
            f"{label} must be a list of edge link objects.",
            "invalid_edge_link",
            field=label,
        )
    if len(value) > MAX_EDGE_LINKS:
        raise _error(
            f"{label} can contain at most {MAX_EDGE_LINKS} entries; got {len(value)}.",
            "invalid_edge_link",
            field=label,
            count=len(value),
            maximum=MAX_EDGE_LINKS,
        )
    result: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        item_label = f"{label}[{index}]"
        if isinstance(item, dict):
            link_type: Any = 0
            triangle_value: Any = None
            ref: Any = None
            for key, entry in item.items():
                canon = _canon(key)
                if canon in ("type", "kind", "linktype"):
                    link_type = entry
                elif canon in ("triangle", "triangleindex", "tri"):
                    triangle_value = entry
                elif canon in ("navmesh", "target", "reference", "ref", "record"):
                    ref = entry
                elif canon == "symbol":
                    text = str(entry).strip()
                    ref = text if text.startswith("$") else "$" + text
                elif canon in ("formid", "form_id"):
                    ref = {"formId": entry}
                elif canon in ("editorid", "editor_id"):
                    ref = {"editorId": entry}
                elif canon == "plugin":
                    continue
                else:
                    raise _error(
                        f"{item_label} has unknown key {key!r}. Use type, navmesh, and triangle.",
                        "invalid_edge_link",
                        field=item_label,
                        key=str(key),
                    )
            if triangle_value is None:
                raise _error(
                    f"{item_label} requires triangle.",
                    "invalid_edge_link",
                    field=item_label,
                )
        elif isinstance(item, (list, tuple)):
            if len(item) == 3:
                link_type, ref, triangle_value = item
            elif len(item) == 2:
                link_type = 0
                ref, triangle_value = item
            else:
                raise _error(
                    f"{item_label} must be an object or a [type, navmesh, triangle] or [navmesh, triangle] list.",
                    "invalid_edge_link",
                    field=item_label,
                )
        else:
            raise _error(
                f"{item_label} must be an object or a list.",
                "invalid_edge_link",
                field=item_label,
            )
        if ref is None:
            raise _error(
                f"{item_label} requires a navmesh reference.",
                "invalid_edge_link",
                field=item_label,
            )
        clean_type = _int_value(
            link_type, f"{item_label}.type", 0, 0xFFFFFFFF, "invalid_edge_link"
        )
        triangle = _int_value(
            triangle_value,
            f"{item_label}.triangle",
            0,
            0x7FFF,
            "invalid_edge_link_triangle",
        )
        result.append(
            {
                "type": clean_type,
                "navmeshRef": ref,
                "triangle": triangle,
                "index": index,
            }
        )
    return result


def _normalize_door_triangles(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise _error(
            "door_triangles must be a list of door triangle objects.",
            "invalid_door_triangle",
            field="door_triangles",
        )
    if len(value) > MAX_DOOR_TRIANGLES:
        raise _error(
            f"door_triangles can contain at most {MAX_DOOR_TRIANGLES} entries; got {len(value)}.",
            "invalid_door_triangle",
            field="door_triangles",
            count=len(value),
            maximum=MAX_DOOR_TRIANGLES,
        )
    result: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        label = f"door_triangles[{index}]"
        crc_value: Any = DEFAULT_DOOR_CRC
        door_ref: Any = None
        triangle_value: Any = None
        if isinstance(item, dict):
            for key, entry in item.items():
                canon = _canon(key)
                if canon in ("triangle", "triangleindex", "tri", "beforedoor"):
                    triangle_value = entry
                elif canon in ("crc", "crchash", "pathingcrc"):
                    crc_value = entry
                elif canon in ("door", "doorref", "reference", "ref"):
                    door_ref = entry
                elif canon == "symbol":
                    text = str(entry).strip()
                    door_ref = text if text.startswith("$") else "$" + text
                elif canon in ("formid", "form_id"):
                    door_ref = {"formId": entry}
                elif canon in ("editorid", "editor_id"):
                    door_ref = {"editorId": entry}
                else:
                    raise _error(
                        f"{label} has unknown key {key!r}. Use triangle, door, and optional crc.",
                        "invalid_door_triangle",
                        field=label,
                        key=str(key),
                    )
        elif isinstance(item, (list, tuple)):
            if len(item) == 2:
                triangle_value, door_ref = item
            elif len(item) == 3:
                triangle_value, door_ref, crc_value = item
            else:
                raise _error(
                    f"{label} must contain triangle and door, with optional crc.",
                    "invalid_door_triangle",
                    field=label,
                )
        else:
            raise _error(
                f"{label} must be an object or a list.",
                "invalid_door_triangle",
                field=label,
            )
        if triangle_value is None:
            raise _error(
                f"{label} requires triangle.",
                "invalid_door_triangle",
                field=label,
            )
        if door_ref is None:
            raise _error(
                f"{label} requires a door reference.",
                "invalid_door_triangle",
                field=label,
            )
        result.append(
            {
                "triangle": _int_value(
                    triangle_value,
                    f"{label}.triangle",
                    0,
                    0x7FFF,
                    "invalid_door_triangle",
                ),
                "crc": _int_value(
                    crc_value, f"{label}.crc", 0, 0xFFFFFFFF, "invalid_door_triangle"
                ),
                "doorRef": door_ref,
                "index": index,
            }
        )
    return result


def _normalize_cover_triangles(value: Any) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise _error(
            "cover_triangles must be a list of triangle indices.",
            "invalid_cover_triangle",
            field="cover_triangles",
        )
    if len(value) > MAX_COVER_TRIANGLES:
        raise _error(
            f"cover_triangles can contain at most {MAX_COVER_TRIANGLES} entries; got {len(value)}.",
            "invalid_cover_triangle",
            field="cover_triangles",
            count=len(value),
            maximum=MAX_COVER_TRIANGLES,
        )
    return [
        _int_value(item, f"cover_triangles[{index}]", 0, 0x7FFF, "invalid_cover_triangle")
        for index, item in enumerate(value)
    ]


def _normalize_connectors(value: Any, label: str) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise _error(
            f"{label} must be a list of vertex indices.",
            "invalid_connector",
            field=label,
        )
    if len(value) > MAX_CONNECTORS:
        raise _error(
            f"{label} can contain at most {MAX_CONNECTORS} entries; got {len(value)}.",
            "invalid_connector",
            field=label,
            count=len(value),
            maximum=MAX_CONNECTORS,
        )
    return [
        _int_value(item, f"{label}[{index}]", 0, 0xFFFF, "invalid_connector")
        for index, item in enumerate(value)
    ]


def _normalize_base_objects(value: Any) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise _error(
            "base_objects must be a list of FormID, EditorID, or symbolic references.",
            "invalid_reference",
            field="base_objects",
        )
    if len(value) > MAX_BASE_OBJECTS:
        raise _error(
            f"base_objects can contain at most {MAX_BASE_OBJECTS} entries; got {len(value)}.",
            "invalid_reference",
            field="base_objects",
            count=len(value),
            maximum=MAX_BASE_OBJECTS,
        )
    return list(value)


def _normalize_grid_divisor(value: Any) -> int:
    return _int_value(
        value, "grid_divisor", 1, MAX_GRID_DIVISOR, "invalid_grid_divisor"
    )


def _parse_bounds(value: Any) -> dict[str, list[float]]:
    code = "invalid_bounds"
    if not isinstance(value, dict):
        raise _error(
            "bounds must be an object with min [x, y, z] and max [x, y, z].",
            code,
            field="bounds",
        )
    min_key = next((key for key in value if _canon(key) == "min"), None)
    max_key = next((key for key in value if _canon(key) == "max"), None)
    if min_key is not None or max_key is not None:
        if min_key is None or max_key is None:
            raise _error(
                "bounds requires both min and max triples.",
                code,
                field="bounds",
            )
        extra = set(value) - {min_key, max_key}
        if extra:
            raise _error(
                f"bounds has unknown keys: {', '.join(sorted(str(k) for k in extra))}.",
                code,
                field="bounds",
            )
        min_values = value[min_key]
        max_values = value[max_key]
    else:
        mapped: dict[str, Any] = {}
        for key, item in value.items():
            canon = _canon(key)
            if canon in ("minx", "miny", "minz", "maxx", "maxy", "maxz"):
                mapped[canon] = item
            else:
                raise _error(
                    f"bounds has unknown key {key!r}. Use min/max triples or min_x, min_y, min_z, max_x, max_y, max_z.",
                    code,
                    field="bounds",
                    key=str(key),
                )
        if set(mapped) != {"minx", "miny", "minz", "maxx", "maxy", "maxz"}:
            raise _error(
                "bounds requires min_x, min_y, min_z, max_x, max_y, and max_z.",
                code,
                field="bounds",
            )
        min_values = [mapped["minx"], mapped["miny"], mapped["minz"]]
        max_values = [mapped["maxx"], mapped["maxy"], mapped["maxz"]]
    if not isinstance(min_values, (list, tuple)) or len(min_values) != 3:
        raise _error("bounds.min must contain three finite numbers.", code, field="bounds.min")
    if not isinstance(max_values, (list, tuple)) or len(max_values) != 3:
        raise _error("bounds.max must contain three finite numbers.", code, field="bounds.max")
    minimum = [
        _f32_round(_float_value(item, f"bounds.min[{index}]", code))
        for index, item in enumerate(min_values)
    ]
    maximum = [
        _f32_round(_float_value(item, f"bounds.max[{index}]", code))
        for index, item in enumerate(max_values)
    ]
    for axis in range(3):
        if minimum[axis] > maximum[axis]:
            raise _error(
                f"bounds.min[{axis}] is greater than bounds.max[{axis}].",
                code,
                field="bounds",
            )
    return {"min": minimum, "max": maximum}


def _parse_max_distances(value: Any) -> list[float]:
    code = "invalid_max_distances"
    if isinstance(value, dict):
        mapped: dict[str, Any] = {}
        for key, item in value.items():
            canon = _canon(key)
            if canon in ("x", "maxx", "maxxdist", "maxxdistance"):
                mapped["x"] = item
            elif canon in ("y", "maxy", "maxydist", "maxydistance"):
                mapped["y"] = item
            else:
                raise _error(
                    f"max_distances has unknown key {key!r}. Use x and y.",
                    code,
                    field="max_distances",
                    key=str(key),
                )
        if set(mapped) != {"x", "y"}:
            raise _error(
                "max_distances requires x and y values.",
                code,
                field="max_distances",
            )
        values = [mapped["x"], mapped["y"]]
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        values = list(value)
    else:
        raise _error(
            "max_distances must be an object with x and y or a two-number list.",
            code,
            field="max_distances",
        )
    distances = [
        _f32_round(_float_value(item, f"max_distances[{index}]", code))
        for index, item in enumerate(values)
    ]
    if any(item < 0 for item in distances):
        raise _error(
            "max_distances values must not be negative.",
            code,
            field="max_distances",
        )
    return distances


def _parse_grid_cells(value: Any) -> list[list[int]]:
    if not isinstance(value, (list, tuple)):
        raise _error(
            "grid_cells must be a list of triangle-index lists.",
            "invalid_grid",
            field="grid_cells",
        )
    if len(value) > MAX_GRID_CELLS:
        raise _error(
            f"grid_cells can contain at most {MAX_GRID_CELLS} entries; got {len(value)}.",
            "invalid_grid",
            field="grid_cells",
            count=len(value),
            maximum=MAX_GRID_CELLS,
        )
    result: list[list[int]] = []
    total = 0
    for cell_index, cell in enumerate(value):
        if not isinstance(cell, (list, tuple)):
            raise _error(
                f"grid_cells[{cell_index}] must be a list of triangle indices.",
                "invalid_grid",
                field=f"grid_cells[{cell_index}]",
            )
        total += len(cell)
        if total > MAX_COVER_TRIANGLES:
            raise _error(
                "grid_cells contains too many triangle references.",
                "invalid_grid",
                field="grid_cells",
            )
        result.append(
            [
                _int_value(
                    item,
                    f"grid_cells[{cell_index}][{item_index}]",
                    0,
                    0x7FFF,
                    "invalid_grid",
                )
                for item_index, item in enumerate(cell)
            ]
        )
    return result


def _auto_bounds(vertices: list[list[float]]) -> dict[str, list[float]]:
    if not vertices:
        return {"min": [0.0, 0.0, 0.0], "max": [0.0, 0.0, 0.0]}
    minimum = [
        _f32_round(min(vertex[axis] for vertex in vertices)) for axis in range(3)
    ]
    maximum = [
        _f32_round(max(vertex[axis] for vertex in vertices)) for axis in range(3)
    ]
    return {"min": minimum, "max": maximum}


def _auto_max_distances(
    bounds: dict[str, list[float]], grid_divisor: int
) -> list[float]:
    if grid_divisor <= 0:
        return [0.0, 0.0]
    return [
        _f32_round(
            max(0.0, (bounds["max"][axis] - bounds["min"][axis]) / grid_divisor)
        )
        for axis in range(2)
    ]


def _validate_grid_cells(
    cells: list[list[int]], grid_divisor: int, triangle_count: int
) -> None:
    if len(cells) != grid_divisor * grid_divisor:
        raise _error(
            f"grid_cells must contain {grid_divisor * grid_divisor} cells for grid_divisor {grid_divisor}; got {len(cells)}.",
            "invalid_grid",
            divisor=grid_divisor,
            cellCount=len(cells),
        )
    for cell_index, cell in enumerate(cells):
        for item_index, triangle_index in enumerate(cell):
            if not 0 <= triangle_index < triangle_count:
                raise _error(
                    f"grid_cells[{cell_index}][{item_index}] triangle index {triangle_index} is outside the triangle range 0 to {triangle_count - 1}.",
                    "invalid_grid",
                    cell=cell_index,
                    item=item_index,
                    triangleIndex=triangle_index,
                    triangleCount=triangle_count,
                )


def _auto_grid_cells(
    vertices: list[list[float]],
    triangles: list[dict[str, Any]],
    bounds: dict[str, list[float]],
    max_distances: list[float],
    grid_divisor: int,
) -> list[list[int]]:
    cells: list[list[int]] = [[] for _ in range(grid_divisor * grid_divisor)]
    min_x, min_y = bounds["min"][0], bounds["min"][1]
    max_x_dist = max_distances[0]
    max_y_dist = max_distances[1]
    for triangle_index, triangle in enumerate(triangles):
        points = [vertices[index] for index in triangle["vertices"]]
        center_x = sum(point[0] for point in points) / 3.0
        center_y = sum(point[1] for point in points) / 3.0
        if max_x_dist > 0:
            cell_x = int((center_x - min_x) / max_x_dist)
        else:
            cell_x = 0
        if max_y_dist > 0:
            cell_y = int((center_y - min_y) / max_y_dist)
        else:
            cell_y = 0
        cell_x = max(0, min(grid_divisor - 1, cell_x))
        cell_y = max(0, min(grid_divisor - 1, cell_y))
        cells[cell_y * grid_divisor + cell_x].append(triangle_index)
    return cells


def _validate_geometry(
    vertices: list[list[float]],
    triangles: list[dict[str, Any]],
    edge_links: list[dict[str, Any]],
    door_triangles: list[dict[str, Any]],
    cover_triangles: list[int],
    *,
    edge_link_triangle_counts: dict[int, int | None] | None = None,
) -> None:
    """Validate final topology and indices before building a payload."""
    if len(vertices) < 3:
        raise _error(
            "A navmesh requires at least three vertices.",
            "invalid_topology",
            vertexCount=len(vertices),
        )
    if len(triangles) < 1:
        raise _error(
            "A navmesh requires at least one triangle.",
            "invalid_topology",
            triangleCount=0,
        )
    edge_count = len(edge_links)
    for triangle_index, triangle in enumerate(triangles):
        indices = triangle["vertices"]
        if len(set(indices)) != 3:
            raise _error(
                f"Triangle {triangle_index} repeats a vertex index; triangles must have three distinct vertices.",
                "degenerate_triangle",
                triangle=triangle_index,
                vertices=list(indices),
            )
        for corner, vertex_index in enumerate(indices):
            if not 0 <= vertex_index < len(vertices):
                raise _error(
                    f"Triangle {triangle_index} vertex {corner} index {vertex_index} is outside the vertex range 0 to {len(vertices) - 1}.",
                    "invalid_triangle_index",
                    triangle=triangle_index,
                    corner=corner,
                    vertexIndex=vertex_index,
                    vertexCount=len(vertices),
                )
        point0, point1, point2 = (vertices[index] for index in indices)
        ab = [point1[axis] - point0[axis] for axis in range(3)]
        ac = [point2[axis] - point0[axis] for axis in range(3)]
        cross = [
            ab[1] * ac[2] - ab[2] * ac[1],
            ab[2] * ac[0] - ab[0] * ac[2],
            ab[0] * ac[1] - ab[1] * ac[0],
        ]
        area_squared = cross[0] ** 2 + cross[1] ** 2 + cross[2] ** 2
        if not math.isfinite(area_squared) or area_squared <= DEGENERATE_EPSILON:
            raise _error(
                f"Triangle {triangle_index} is degenerate (zero area or collinear vertices).",
                "degenerate_triangle",
                triangle=triangle_index,
                vertices=list(indices),
            )
        for edge_corner, edge_index in enumerate(triangle["edges"]):
            if edge_index == -1:
                continue
            if not 0 <= edge_index < edge_count:
                raise _error(
                    f"Triangle {triangle_index} edge {edge_corner} links to edge index {edge_index}, outside the edge link range 0 to {edge_count - 1} (or -1).",
                    "invalid_edge_link_index",
                    triangle=triangle_index,
                    edge=edge_corner,
                    edgeLinkIndex=edge_index,
                    edgeLinkCount=edge_count,
                )
    for link_index, link in enumerate(edge_links):
        target_triangle = int(link["triangle"])
        if target_triangle < 0:
            raise _error(
                f"Edge link {link_index} has negative target triangle index {target_triangle}.",
                "invalid_edge_link_triangle",
                edgeLink=link_index,
                triangle=target_triangle,
            )
        if edge_link_triangle_counts is not None:
            count = edge_link_triangle_counts.get(link_index)
            if count is not None and target_triangle >= count:
                raise _error(
                    f"Edge link {link_index} targets triangle {target_triangle}, but the linked navmesh has {count} triangle(s).",
                    "invalid_edge_link_triangle",
                    edgeLink=link_index,
                    triangle=target_triangle,
                    targetTriangleCount=count,
                )
    for door_index, door in enumerate(door_triangles):
        triangle_index = int(door["triangle"])
        if not 0 <= triangle_index < len(triangles):
            raise _error(
                f"Door triangle {door_index} references triangle {triangle_index}, outside the triangle range 0 to {len(triangles) - 1}.",
                "invalid_door_triangle",
                doorTriangle=door_index,
                triangle=triangle_index,
                triangleCount=len(triangles),
            )
    for cover_index, triangle_index in enumerate(cover_triangles):
        if not 0 <= triangle_index < len(triangles):
            raise _error(
                f"Cover triangle {cover_index} references triangle {triangle_index}, outside the triangle range 0 to {len(triangles) - 1}.",
                "invalid_cover_triangle",
                coverIndex=cover_index,
                triangle=triangle_index,
                triangleCount=len(triangles),
            )


def _validate_connectors(
    connectors: list[int], vertices: list[list[float]], label: str
) -> None:
    for index, vertex_index in enumerate(connectors):
        if not 0 <= vertex_index < len(vertices):
            raise _error(
                f"{label}[{index}] vertex index {vertex_index} is outside the vertex range 0 to {len(vertices) - 1}.",
                "invalid_connector",
                field=label,
                index=index,
                vertexIndex=vertex_index,
                vertexCount=len(vertices),
            )


# ---------------------------------------------------------------------------
# NVNM wire format
# ---------------------------------------------------------------------------


def build_nvnm_payload(
    *,
    vertices: list[Any],
    triangles: list[Any],
    edge_links: list[dict[str, Any]] | None = None,
    pathing_worldspace: int = 0,
    pathing_cell: int | None = None,
    pathing_grid: tuple[int, int] | None = None,
    pathing_crc: int = DEFAULT_PATHING_CRC,
    door_triangles: list[dict[str, Any]] | None = None,
    cover_triangles: list[int] | None = None,
    grid_divisor: int = 1,
    bounds: dict[str, list[float]] | None = None,
    max_distances: list[float] | None = None,
    grid_cells: list[list[int]] | None = None,
    version: int = NVNM_VERSION,
) -> bytes:
    """Encode one NVNM geometry payload.

    ``edge_links`` entries use raw FormIDs in ``navmesh`` and door triangles use
    raw FormIDs in ``door``. High-level callers resolve symbolic references and
    encode master slots before calling this function.
    """
    if pathing_worldspace:
        if pathing_grid is None or pathing_cell is not None:
            raise _error(
                "Exterior NVNM pathing cells require pathing_grid and no pathing_cell.",
                "invalid_navmesh",
            )
        grid_y, grid_x = _int_value(pathing_grid[0], "pathing_grid.y", -0x8000, 0x7FFF, "invalid_navmesh"), _int_value(pathing_grid[1], "pathing_grid.x", -0x8000, 0x7FFF, "invalid_navmesh")
        parent_raw = struct.pack("<hh", grid_y, grid_x)
    else:
        if pathing_cell is None:
            raise _error(
                "Interior NVNM pathing cells require pathing_cell.",
                "invalid_navmesh",
            )
        parent_raw = struct.pack(
            "<I", _int_value(pathing_cell, "pathing_cell", 0, 0xFFFFFFFF, "invalid_navmesh")
        )
    clean_links = list(edge_links or [])
    clean_doors = list(door_triangles or [])
    clean_covers = [int(item) for item in (cover_triangles or [])]
    divisor = _normalize_grid_divisor(grid_divisor)
    if bounds is None:
        normalized_bounds = _auto_bounds(
            [[float(item) for item in vertex] for vertex in vertices]
        )
    else:
        normalized_bounds = {
            "min": [_f32_round(float(value)) for value in bounds["min"]],
            "max": [_f32_round(float(value)) for value in bounds["max"]],
        }
    if max_distances is None:
        distances = _auto_max_distances(normalized_bounds, divisor)
    else:
        distances = [_f32_round(float(value)) for value in max_distances]
    if grid_cells is None:
        cells = _auto_grid_cells(
            [[float(item) for item in vertex] for vertex in vertices],
            [
                {
                    "vertices": list(triangle["vertices"])
                    if isinstance(triangle, dict)
                    else list(triangle[:3])
                }
                for triangle in triangles
            ],
            normalized_bounds,
            distances,
            divisor,
        )
    else:
        cells = [list(cell) for cell in grid_cells]
        if len(cells) != divisor * divisor:
            raise _error(
                f"grid_cells must contain {divisor * divisor} cells for grid_divisor {divisor}; got {len(cells)}.",
                "invalid_grid",
                divisor=divisor,
                cellCount=len(cells),
            )
    _validate_grid_cells(cells, divisor, len(triangles))
    parts: list[bytes] = [
        struct.pack(
            "<III",
            int(version) & 0xFFFFFFFF,
            int(pathing_crc) & 0xFFFFFFFF,
            int(pathing_worldspace) & 0xFFFFFFFF,
        )
        + parent_raw
    ]
    parts.append(struct.pack("<I", len(vertices)))
    for vertex in vertices:
        parts.append(struct.pack("<fff", float(vertex[0]), float(vertex[1]), float(vertex[2])))
    parts.append(struct.pack("<I", len(triangles)))
    for triangle in triangles:
        indices = list(triangle["vertices"])
        edges = list(triangle["edges"])
        parts.append(
            struct.pack(
                "<hhhhhhHH",
                int(indices[0]),
                int(indices[1]),
                int(indices[2]),
                int(edges[0]),
                int(edges[1]),
                int(edges[2]),
                int(triangle.get("flags", 0)) & 0xFFFF,
                int(triangle.get("coverFlags", 0)) & 0xFFFF,
            )
        )
    parts.append(struct.pack("<I", len(clean_links)))
    for link in clean_links:
        parts.append(
            struct.pack(
                "<IIh",
                int(link.get("type", 0)) & 0xFFFFFFFF,
                int(link["navmesh"]) & 0xFFFFFFFF,
                int(link["triangle"]),
            )
        )
    parts.append(struct.pack("<I", len(clean_doors)))
    for door in clean_doors:
        parts.append(
            struct.pack(
                "<hII",
                int(door["triangle"]),
                int(door.get("crc", DEFAULT_DOOR_CRC)) & 0xFFFFFFFF,
                int(door["door"]) & 0xFFFFFFFF,
            )
        )
    parts.append(struct.pack("<I", len(clean_covers)))
    if clean_covers:
        parts.append(struct.pack(f"<{len(clean_covers)}h", *clean_covers))
    parts.append(struct.pack("<I", divisor))
    parts.append(struct.pack("<ff", float(distances[0]), float(distances[1])))
    parts.append(struct.pack("<6f", *[float(value) for value in normalized_bounds["min"]], *[float(value) for value in normalized_bounds["max"]]))
    for cell in cells:
        parts.append(struct.pack("<I", len(cell)))
        if cell:
            parts.append(struct.pack(f"<{len(cell)}h", *[int(item) for item in cell]))
    payload = b"".join(parts)
    if len(payload) > MAX_NVNM_BYTES:
        raise _error(
            f"NVNM payload is {len(payload)} bytes, above the limit of {MAX_NVNM_BYTES} bytes.",
            "invalid_topology",
            size=len(payload),
            maximum=MAX_NVNM_BYTES,
        )
    return payload


def parse_nvnm_payload(payload: bytes) -> dict[str, Any]:
    """Decode one NVNM geometry payload into structured fields."""
    data = bytes(payload)
    length = len(data)

    class Reader:
        def __init__(self) -> None:
            self.offset = 0

        def need(self, count: int, label: str = "NVNM") -> None:
            if self.offset + count > length:
                raise _error(
                    f"{label} payload is truncated at offset {self.offset}.",
                    "invalid_navm_record",
                    subrecord="NVNM",
                    offset=self.offset,
                    size=length,
                )

        def u32(self) -> int:
            self.need(4)
            value = struct.unpack_from("<I", data, self.offset)[0]
            self.offset += 4
            return int(value)

        def i16(self) -> int:
            self.need(2)
            value = struct.unpack_from("<h", data, self.offset)[0]
            self.offset += 2
            return int(value)

        def u16(self) -> int:
            self.need(2)
            value = struct.unpack_from("<H", data, self.offset)[0]
            self.offset += 2
            return int(value)

        def f32(self) -> float:
            self.need(4)
            value = struct.unpack_from("<f", data, self.offset)[0]
            self.offset += 4
            return float(value)

        def raw(self, count: int) -> bytes:
            self.need(count)
            value = data[self.offset : self.offset + count]
            self.offset += count
            return bytes(value)

    reader = Reader()
    version = reader.u32()
    pathing_crc = reader.u32()
    worldspace = reader.u32()
    parent_offset = reader.offset
    parent_raw = reader.raw(4)
    parent_cell = None
    grid = None
    if worldspace == 0:
        parent_cell = int.from_bytes(parent_raw, "little")
    else:
        grid_y, grid_x = struct.unpack("<hh", parent_raw)
        grid = {"x": int(grid_x), "y": int(grid_y)}
    vertex_count = reader.u32()
    if vertex_count > MAX_VERTICES:
        raise _error(
            f"NVNM vertex count {vertex_count} exceeds the limit of {MAX_VERTICES}.",
            "invalid_navm_record",
            subrecord="NVNM",
            vertexCount=vertex_count,
            maximum=MAX_VERTICES,
        )
    vertices: list[list[float]] = []
    for _ in range(vertex_count):
        vertices.append([reader.f32(), reader.f32(), reader.f32()])
    triangle_count = reader.u32()
    if triangle_count > MAX_TRIANGLES:
        raise _error(
            f"NVNM triangle count {triangle_count} exceeds the limit of {MAX_TRIANGLES}.",
            "invalid_navm_record",
            subrecord="NVNM",
            triangleCount=triangle_count,
            maximum=MAX_TRIANGLES,
        )
    triangles: list[dict[str, Any]] = []
    for _ in range(triangle_count):
        v0, v1, v2 = reader.i16(), reader.i16(), reader.i16()
        e01, e12, e20 = reader.i16(), reader.i16(), reader.i16()
        flags = reader.u16()
        cover_flags = reader.u16()
        triangles.append(
            {
                "vertices": [v0, v1, v2],
                "edges": [e01, e12, e20],
                "flags": flags,
                "coverFlags": cover_flags,
            }
        )
    edge_count = reader.u32()
    if edge_count > MAX_EDGE_LINKS:
        raise _error(
            f"NVNM edge link count {edge_count} exceeds the limit of {MAX_EDGE_LINKS}.",
            "invalid_navm_record",
            subrecord="NVNM",
            edgeLinkCount=edge_count,
            maximum=MAX_EDGE_LINKS,
        )
    edge_links: list[dict[str, Any]] = []
    for _ in range(edge_count):
        link_type = reader.u32()
        navmesh = reader.u32()
        triangle = reader.i16()
        edge_links.append(
            {"type": link_type, "navmesh": navmesh, "triangle": triangle}
        )
    door_count = reader.u32()
    if door_count > MAX_DOOR_TRIANGLES:
        raise _error(
            f"NVNM door triangle count {door_count} exceeds the limit of {MAX_DOOR_TRIANGLES}.",
            "invalid_navm_record",
            subrecord="NVNM",
            doorTriangleCount=door_count,
            maximum=MAX_DOOR_TRIANGLES,
        )
    door_triangles: list[dict[str, Any]] = []
    for _ in range(door_count):
        triangle = reader.i16()
        crc = reader.u32()
        door = reader.u32()
        door_triangles.append(
            {"triangle": triangle, "crc": crc, "door": door}
        )
    cover_count = reader.u32()
    if cover_count > MAX_COVER_TRIANGLES:
        raise _error(
            f"NVNM cover triangle count {cover_count} exceeds the limit of {MAX_COVER_TRIANGLES}.",
            "invalid_navm_record",
            subrecord="NVNM",
            coverTriangleCount=cover_count,
            maximum=MAX_COVER_TRIANGLES,
        )
    cover_triangles = [reader.i16() for _ in range(cover_count)]
    grid_divisor = reader.u32()
    if grid_divisor < 1 or grid_divisor > MAX_GRID_DIVISOR:
        raise _error(
            f"NVNM grid divisor {grid_divisor} is outside the supported range 1 to {MAX_GRID_DIVISOR}.",
            "invalid_navm_record",
            subrecord="NVNM",
            gridDivisor=grid_divisor,
        )
    max_x_distance = reader.f32()
    max_y_distance = reader.f32()
    minimum = [reader.f32(), reader.f32(), reader.f32()]
    maximum = [reader.f32(), reader.f32(), reader.f32()]
    grid_cells: list[list[int]] = []
    for cell_index in range(grid_divisor * grid_divisor):
        count = reader.u32()
        if count > MAX_TRIANGLES:
            raise _error(
                f"NVNM grid cell {cell_index} count {count} exceeds the triangle limit.",
                "invalid_navm_record",
                subrecord="NVNM",
                cell=cell_index,
                count=count,
            )
        grid_cells.append([reader.i16() for _ in range(count)])
    if reader.offset != length:
        raise _error(
            f"NVNM payload has {length - reader.offset} trailing byte(s).",
            "invalid_navm_record",
            subrecord="NVNM",
            size=length,
            parsed=reader.offset,
        )
    return {
        "version": version,
        "pathingCrc": pathing_crc,
        "worldspace": worldspace,
        "parentCell": parent_cell,
        "grid": grid,
        "parentRaw": parent_raw,
        "parentOffset": parent_offset,
        "vertices": vertices,
        "triangles": triangles,
        "edgeLinks": edge_links,
        "doorTriangles": door_triangles,
        "coverTriangles": cover_triangles,
        "gridDivisor": grid_divisor,
        "maxXDistance": max_x_distance,
        "maxYDistance": max_y_distance,
        "min": minimum,
        "max": maximum,
        "gridCells": grid_cells,
        "bytes": length,
    }


def _encode_nvnm_from_payload(parsed: dict[str, Any]) -> bytes:
    return build_nvnm_payload(
        vertices=parsed["vertices"],
        triangles=parsed["triangles"],
        edge_links=parsed["edgeLinks"],
        pathing_worldspace=int(parsed["worldspace"]),
        pathing_cell=parsed["parentCell"],
        pathing_grid=(
            (int(parsed["grid"]["y"]), int(parsed["grid"]["x"]))
            if parsed.get("grid") is not None
            else None
        ),
        pathing_crc=int(parsed["pathingCrc"]),
        door_triangles=parsed["doorTriangles"],
        cover_triangles=parsed["coverTriangles"],
        grid_divisor=int(parsed["gridDivisor"]),
        bounds={"min": parsed["min"], "max": parsed["max"]},
        max_distances=[parsed["maxXDistance"], parsed["maxYDistance"]],
        grid_cells=parsed["gridCells"],
        version=int(parsed["version"]),
    )


# Keep short reusable aliases for callers that do not need the longer names.
build_nvnm = build_nvnm_payload
parse_nvnm = parse_nvnm_payload


# ---------------------------------------------------------------------------
# Raw plugin tree helpers
# ---------------------------------------------------------------------------


def _raw_subrecords(record: _records.RawRecord) -> list[tuple[bytes, bytes]]:
    try:
        return [
            (bytes(signature), bytes(payload))
            for signature, payload in _records._record_subrecords(record)
        ]
    except EditingError as exc:
        raise _error(
            f"Record {hex32(record.form_id)} could not be parsed: {exc.message}",
            "invalid_plugin_record",
            formId=hex32(record.form_id),
        ) from exc


def _find_record_path(
    plugin: _records.ParsedPlugin,
    signature: bytes,
    raw_form_id: int,
) -> tuple[_records.RawRecord, list[_records.RawGroup], list[Any], int] | None:
    def walk(
        children: list[Any], path: list[_records.RawGroup]
    ) -> tuple[_records.RawRecord, list[_records.RawGroup], list[Any], int] | None:
        for index, child in enumerate(children):
            if isinstance(child, _records.RawGroup):
                found = walk(child.children, path + [child])
                if found is not None:
                    return found
            elif (
                isinstance(child, _records.RawRecord)
                and child.form_id == raw_form_id
                and child.signature == signature
            ):
                return child, path, children, index
        return None

    return walk(plugin.children, [])


def _find_cell_path(
    plugin: _records.ParsedPlugin, cell_raw_id: int
) -> tuple[_records.RawRecord, list[_records.RawGroup], list[Any], int] | None:
    return _find_record_path(plugin, CELL_SIGNATURE, cell_raw_id)


def _find_navm_path(
    plugin: _records.ParsedPlugin, raw_form_id: int
) -> tuple[_records.RawRecord, list[_records.RawGroup], list[Any], int] | None:
    return _find_record_path(plugin, NAVM_SIGNATURE, raw_form_id)


def _find_navi_records(plugin: _records.ParsedPlugin) -> list[tuple[_records.RawRecord, list[_records.RawGroup], list[Any], int]]:
    result: list[tuple[_records.RawRecord, list[_records.RawGroup], list[Any], int]] = []

    def walk(children: list[Any], path: list[_records.RawGroup]) -> None:
        for index, child in enumerate(children):
            if isinstance(child, _records.RawGroup):
                walk(child.children, path + [child])
            elif isinstance(child, _records.RawRecord) and child.signature == NAVI_SIGNATURE:
                result.append((child, path, children, index))

    walk(plugin.children, [])
    return result


def _record_origin_object(
    record: _records.RawRecord,
    plugin: _records.ParsedPlugin,
    target_name: str,
) -> tuple[str, int]:
    high = (record.form_id >> 24) & 0xFF
    if high < len(plugin.masters):
        origin = plugin.masters[high]
    elif high == len(plugin.masters):
        origin = target_name
    else:
        raise _error(
            f"Record FormID {hex32(record.form_id)} does not match the plugin master list.",
            "invalid_plugin",
            formId=hex32(record.form_id),
        )
    return origin, int(record.form_id & 0xFFFFFF)


def _encode_identity(
    origin: str,
    object_id: int,
    target_name: str,
    masters: list[str],
) -> int:
    if plugin_key(origin) == plugin_key(target_name):
        slot = len(masters)
    else:
        index = _records._master_index(masters, origin)
        if index is None:
            raise _error(
                f"Reference requires missing master {origin}.",
                "reference_missing_master",
                master=origin,
            )
        slot = index
    if slot > 0xFF:
        raise _error(
            "Target plugin has too many masters to store a FormID.",
            "form_id_overflow",
            origin=origin,
        )
    return ((slot & 0xFF) << 24) | (int(object_id) & 0xFFFFFF)


def _raw_id_for_identity(
    origin: str,
    object_id: int,
    target_name: str,
    masters: list[str],
) -> int:
    return _encode_identity(origin, object_id, target_name, masters)


def _cell_group_label(cell_raw_id: int) -> bytes:
    return struct.pack("<I", int(cell_raw_id) & 0xFFFFFFFF)


def _find_record_by_editor_id(
    plugin: _records.ParsedPlugin, editor_id: str
) -> list[_records.RawRecord]:
    wanted = editor_id.casefold()
    return [
        record
        for record in _records._iter_records(plugin.children)
        if (_records._record_editor_id(record) or "").casefold() == wanted
    ]


def _resolve_cell_reference(
    plugin: _records.ParsedPlugin,
    *,
    target_name: str,
    value: Any,
    symbolic_refs: list[Any],
) -> tuple[int, _records.RawRecord, str | None]:
    symbol_used: str | None = None
    ref = value
    if isinstance(ref, dict):
        keys = {_canon(key): key for key in ref}
        if "symbol" in keys:
            text = str(ref[keys["symbol"]]).strip()
            ref = text if text.startswith("$") else "$" + text
        elif "formid" in keys:
            ref = ref[keys["formid"]]
        elif "editorid" in keys:
            ref = str(ref[keys["editorid"]])
        else:
            chosen = None
            for option in ("reference", "cell", "record", "ref"):
                if option in keys:
                    chosen = ref[keys[option]]
                    break
            if chosen is None:
                raise _error(
                    "Cell reference object requires formId, editorId, reference, or symbol.",
                    "invalid_reference",
                    field="cell",
                )
            if isinstance(chosen, dict):
                return _resolve_cell_reference(
                    plugin,
                    target_name=target_name,
                    value=chosen,
                    symbolic_refs=symbolic_refs,
                )
            ref = chosen
    record: _records.RawRecord | None = None
    if isinstance(ref, int) and not isinstance(ref, bool):
        raw = ref & 0xFFFFFFFF
        record = next(
            (
                item
                for item in _records._iter_records(plugin.children)
                if item.signature == CELL_SIGNATURE and item.form_id == raw
            ),
            None,
        )
        if record is None:
            raise _error(
                f"Cell {hex32(raw)} was not found in {target_name}.",
                "reference_not_found",
                field="cell",
                value=value,
                plugin=target_name,
            )
        return raw, record, None
    if not isinstance(ref, str):
        raise _error(
            "Cell reference must be a FormID, EditorID, plugin:FormID, or $symbol.",
            "invalid_reference",
            field="cell",
        )
    text = ref.strip()
    if not text:
        raise _error("Cell reference is empty.", "invalid_reference", field="cell")
    if text.startswith("$"):
        symbol = text
        entry = next(
            (
                item
                for item in symbolic_refs
                if isinstance(item, dict) and str(item.get("symbol") or "").strip() == symbol
            ),
            None,
        )
        if entry is None:
            raise _error(
                f"Cell reference {symbol} is not defined in this plan.",
                "unknown_symbol",
                field="cell",
                symbol=symbol,
            )
        signature = str(entry.get("signature") or "").upper()
        if signature and signature != "CELL":
            raise _error(
                f"Cell reference {symbol} resolves to {signature}, expected CELL.",
                "invalid_reference_type",
                field="cell",
                symbol=symbol,
                signature=signature,
                expected=["CELL"],
            )
        raw_value = entry.get("rawFormId")
        if not isinstance(raw_value, int) or isinstance(raw_value, bool):
            raw_value = parse_form_id(entry.get("formId")) if entry.get("formId") is not None else None
        if raw_value is None:
            raise _error(
                f"Cell reference {symbol} does not have a resolved FormID yet.",
                "invalid_reference",
                field="cell",
                symbol=symbol,
            )
        raw = int(raw_value) & 0xFFFFFFFF
        record = next(
            (
                item
                for item in _records._iter_records(plugin.children)
                if item.signature == CELL_SIGNATURE and item.form_id == raw
            ),
            None,
        )
        if record is None:
            raise _error(
                f"Cell reference {symbol} resolves to {hex32(raw)}, which is not in {target_name}.",
                "reference_not_found",
                field="cell",
                symbol=symbol,
                formId=hex32(raw),
            )
        return raw, record, symbol
    explicit_plugin: str | None = None
    lookup_text = text
    if not text.lower().startswith("formid:") and ":" in text:
        left, right = text.split(":", 1)
        explicit_plugin = left.strip() or None
        lookup_text = right.strip()
    elif text.lower().startswith("formid:"):
        lookup_text = text.split(":", 1)[1].strip()
    parsed = parse_form_id(lookup_text)
    if parsed is not None:
        numeric = int(parsed) & 0xFFFFFFFF
        if explicit_plugin and explicit_plugin.casefold() != target_name.casefold():
            index = _records._master_index(plugin.masters, explicit_plugin)
            if index is None:
                raise _error(
                    f"Cell reference {text!r} names plugin {explicit_plugin!r}, which is not a master of {target_name}.",
                    "reference_not_found",
                    field="cell",
                    value=value,
                    plugin=target_name,
                )
            raw = ((index & 0xFF) << 24) | (numeric & 0xFFFFFF)
        else:
            raw = numeric
        matches = [
            item
            for item in _records._iter_records(plugin.children)
            if item.signature == CELL_SIGNATURE and item.form_id == raw
        ]
        if not matches and raw <= 0xFFFFFF:
            local_slot = len(plugin.masters)
            local_raw = ((local_slot & 0xFF) << 24) | (raw & 0xFFFFFF)
            matches = [
                item
                for item in _records._iter_records(plugin.children)
                if item.signature == CELL_SIGNATURE and item.form_id == local_raw
            ]
        if len(matches) == 1:
            return int(matches[0].form_id), matches[0], None
        if len(matches) > 1:
            raise _error(
                f"Cell reference {text!r} matches more than one CELL record.",
                "ambiguous_reference",
                field="cell",
                value=value,
            )
        raise _error(
            f"Cell {text!r} was not found in {target_name}.",
            "reference_not_found",
            field="cell",
            value=value,
            plugin=target_name,
        )
    matches = _find_record_by_editor_id(plugin, lookup_text)
    cell_matches = [item for item in matches if item.signature == CELL_SIGNATURE]
    if len(cell_matches) == 1:
        return int(cell_matches[0].form_id), cell_matches[0], None
    if len(cell_matches) > 1:
        raise _error(
            f"Cell EditorID {lookup_text!r} matches more than one CELL record in {target_name}.",
            "ambiguous_reference",
            field="cell",
            value=value,
        )
    if matches:
        signature = matches[0].signature.decode("ascii", "replace")
        raise _error(
            f"Cell reference {value!r} resolves to {signature}, expected CELL.",
            "invalid_reference_type",
            field="cell",
            value=value,
            signature=signature,
            expected=["CELL"],
        )
    raise _error(
        f"Cell {value!r} was not found in {target_name}.",
        "reference_not_found",
        field="cell",
        value=value,
        plugin=target_name,
    )


def _cell_link_info(
    plugin: _records.ParsedPlugin,
    cell_raw_id: int,
    *,
    target_name: str,
) -> dict[str, Any]:
    found = _find_cell_path(plugin, cell_raw_id)
    if found is None:
        raise _error(
            f"Cell {hex32(cell_raw_id)} was not found in {target_name}.",
            "reference_not_found",
            field="cell",
            cellFormId=hex32(cell_raw_id),
        )
    cell_record, ancestors, _parent_children, _index = found
    subrecords = _raw_subrecords(cell_record)
    data_payload = next((payload for sig, payload in subrecords if sig == b"DATA"), None)
    if data_payload is None or len(data_payload) < 2:
        raise _error(
            f"Cell {hex32(cell_raw_id)} has no valid DATA flags; cannot determine cell type.",
            "invalid_cell_link",
            reason="missing_cell_data",
            cellFormId=hex32(cell_raw_id),
        )
    flags = struct.unpack_from("<H", data_payload, 0)[0]
    interior = bool(flags & INTERIOR_CELL_FLAG)
    cell_origin, cell_object_id = _record_origin_object(cell_record, plugin, target_name)
    info: dict[str, Any] = {
        "rawFormId": int(cell_raw_id),
        "formId": hex32(cell_raw_id),
        "editorId": _records._record_editor_id(cell_record),
        "flags": int(flags),
        "interior": interior,
        "grid": None,
        "worldspace": None,
        "identity": {"origin": cell_origin, "objectId": int(cell_object_id)},
        "groupAncestors": [
            {"groupType": group.group_type, "labelHex": group.label.hex()}
            for group in ancestors
        ],
    }
    if interior:
        info["pathingCell"] = {
            "interior": True,
            "formId": hex32(cell_raw_id),
            "rawFormId": int(cell_raw_id),
            "parentCell": int(cell_raw_id),
            "worldspace": None,
            "grid": None,
        }
        return info
    xclc = next((payload for sig, payload in subrecords if sig == b"XCLC"), None)
    if xclc is None or len(xclc) != 12:
        raise _error(
            f"Exterior cell {hex32(cell_raw_id)} has no valid XCLC grid.",
            "invalid_cell_link",
            reason="missing_grid",
            cellFormId=hex32(cell_raw_id),
        )
    grid_x, grid_y, grid_flags = struct.unpack_from("<iiB", xclc, 0)
    grid = {"x": int(grid_x), "y": int(grid_y), "flags": int(grid_flags)}
    worldspace_raw: int | None = None
    for group in reversed(ancestors):
        if group.group_type == WORLD_CHILDREN_GROUP_TYPE and len(group.label) == 4:
            worldspace_raw = int.from_bytes(group.label, "little")
            break
    if worldspace_raw is None:
        raise _error(
            f"Exterior cell {hex32(cell_raw_id)} is not inside a type 1 worldspace children group.",
            "invalid_cell_link",
            reason="missing_worldspace_group",
            cellFormId=hex32(cell_raw_id),
        )
    world_origin, world_object_id = _records._record_origin(
        worldspace_raw, plugin.masters, target_name
    )
    world_record = next(
        (
            item
            for item in _records._iter_records(plugin.children)
            if item.signature == WRLD_SIGNATURE and item.form_id == worldspace_raw
        ),
        None,
    )
    if plugin_key(world_origin) == plugin_key(target_name) and world_record is None:
        raise _error(
            f"Exterior cell {hex32(cell_raw_id)} links to missing local worldspace {hex32(worldspace_raw)}.",
            "invalid_cell_link",
            reason="missing_worldspace_record",
            cellFormId=hex32(cell_raw_id),
            worldspaceFormId=hex32(worldspace_raw),
        )
    worldspace = {
        "rawFormId": int(worldspace_raw),
        "formId": hex32(worldspace_raw),
        "origin": world_origin,
        "objectId": int(world_object_id),
        "editorId": (
            _records._record_editor_id(world_record) if world_record is not None else None
        ),
        "identity": {"origin": world_origin, "objectId": int(world_object_id)},
    }
    info["grid"] = grid
    info["worldspace"] = worldspace
    info["pathingCell"] = {
        "interior": False,
        "parentWorldspace": int(worldspace_raw),
        "parentWorldspaceFormId": hex32(worldspace_raw),
        "grid": {"x": int(grid_x), "y": int(grid_y)},
        "parent": struct.pack("<hh", int(grid_y), int(grid_x)).hex(),
        "worldspace": worldspace,
    }
    return info


def _place_navm_in_cell(
    plugin: _records.ParsedPlugin,
    *,
    target_name: str,
    cell_origin: str,
    cell_object_id: int,
    new_record: _records.RawRecord,
) -> dict[str, Any]:
    cell_raw_id = _raw_id_for_identity(
        cell_origin, cell_object_id, target_name, list(plugin.masters)
    )
    found = _find_cell_path(plugin, cell_raw_id)
    if found is None:
        raise _error(
            f"Cell {hex32(cell_raw_id)} was not found in the working plugin.",
            "reference_not_found",
            field="cell",
            cellFormId=hex32(cell_raw_id),
        )
    _cell_record, _ancestors, parent_children, record_index = found
    label = _cell_group_label(cell_raw_id)
    cell_children = next(
        (
            child
            for child in parent_children[record_index + 1 :]
            if isinstance(child, _records.RawGroup)
            and child.group_type == CELL_CHILDREN_GROUP_TYPE
            and child.label == label
        ),
        None,
    )
    if cell_children is None:
        cell_children = next(
            (
                child
                for child in parent_children
                if isinstance(child, _records.RawGroup)
                and child.group_type == CELL_CHILDREN_GROUP_TYPE
                and child.label == label
            ),
            None,
        )
    if cell_children is None:
        cell_children = _records.RawGroup(
            label=label,
            group_type=CELL_CHILDREN_GROUP_TYPE,
            rest=GROUP_REST,
            children=[],
        )
        # Keep common persistent-before-temporary order for newly created groups.
        parent_children.insert(record_index + 1, cell_children)
    persistent_group = next(
        (
            child
            for child in cell_children.children
            if isinstance(child, _records.RawGroup)
            and child.group_type == PERSISTENT_CHILDREN_GROUP_TYPE
            and child.label == label
        ),
        None,
    )
    if persistent_group is None:
        persistent_group = _records.RawGroup(
            label=label,
            group_type=PERSISTENT_CHILDREN_GROUP_TYPE,
            rest=GROUP_REST,
            children=[],
        )
        cell_children.children.insert(0, persistent_group)
    temp_group = next(
        (
            child
            for child in cell_children.children
            if isinstance(child, _records.RawGroup)
            and child.group_type == TEMPORARY_CHILDREN_GROUP_TYPE
            and child.label == label
        ),
        None,
    )
    if temp_group is None:
        temp_group = _records.RawGroup(
            label=label,
            group_type=TEMPORARY_CHILDREN_GROUP_TYPE,
            rest=GROUP_REST,
            children=[],
        )
        cell_children.children.append(temp_group)
    temp_group.children.append(new_record)
    return {
        "cellFormId": hex32(cell_raw_id),
        "cellRawFormId": int(cell_raw_id),
        "cellChildrenLabelHex": label.hex(),
        "temporaryGroupLabelHex": label.hex(),
        "placementGroup": "temporary_children",
        "groupType": TEMPORARY_CHILDREN_GROUP_TYPE,
    }


def _linked_cell_for_navm(
    plugin: _records.ParsedPlugin,
    navm_raw_id: int,
    *,
    target_name: str,
) -> tuple[int, _records.RawRecord, list[_records.RawGroup], dict[str, Any]]:
    found = _find_navm_path(plugin, navm_raw_id)
    if found is None:
        raise _error(
            f"NAVM record {hex32(navm_raw_id)} was not found in {target_name}.",
            "reference_not_found",
            field="record",
            formId=hex32(navm_raw_id),
        )
    record, ancestors, _parent, _index = found
    if len(ancestors) < 2:
        raise _error(
            f"NAVM record {hex32(navm_raw_id)} is not inside a cell children group.",
            "invalid_cell_link",
            reason="navmesh_not_linked",
            formId=hex32(navm_raw_id),
        )
    temp_group = ancestors[-1]
    cell_children = ancestors[-2]
    if (
        temp_group.group_type != TEMPORARY_CHILDREN_GROUP_TYPE
        or cell_children.group_type != CELL_CHILDREN_GROUP_TYPE
        or temp_group.label != cell_children.label
        or len(cell_children.label) != 4
    ):
        raise _error(
            f"NAVM record {hex32(navm_raw_id)} is not in a type 9 temporary children group inside a matching type 6 cell children group.",
            "invalid_cell_link",
            reason="navmesh_not_linked",
            formId=hex32(navm_raw_id),
        )
    cell_raw_id = int.from_bytes(cell_children.label, "little")
    if _find_cell_path(plugin, cell_raw_id) is None:
        raise _error(
            f"Navmesh {hex32(navm_raw_id)} links to missing cell {hex32(cell_raw_id)}.",
            "invalid_cell_link",
            reason="missing_cell_record",
            formId=hex32(navm_raw_id),
            cellFormId=hex32(cell_raw_id),
        )
    info = _cell_link_info(plugin, cell_raw_id, target_name=target_name)
    return cell_raw_id, record, ancestors, info


# ---------------------------------------------------------------------------
# NAVI entry parsing, encoding, and remapping
# ---------------------------------------------------------------------------


def _parse_nvmi_entry(payload: bytes) -> dict[str, Any]:
    data = bytes(payload)
    length = len(data)
    offset = 0

    def need(count: int) -> None:
        if offset + count > length:
            raise _error(
                f"NVMI payload is truncated at offset {offset}.",
                "invalid_navi_record",
                subrecord="NVMI",
                offset=offset,
                size=length,
            )

    def u32() -> int:
        nonlocal offset
        need(4)
        value = struct.unpack_from("<I", data, offset)[0]
        offset += 4
        return int(value)

    def f32() -> float:
        nonlocal offset
        need(4)
        value = struct.unpack_from("<f", data, offset)[0]
        offset += 4
        return float(value)

    navmesh_offset = offset
    navmesh = u32()
    category = u32()
    center_x, center_y, center_z = f32(), f32(), f32()
    need(4)
    preferred_merges = data[offset : offset + 4]
    offset += 4
    edge_count = u32()
    edge_links: list[int] = []
    edge_link_offsets: list[int] = []
    for _ in range(edge_count):
        edge_link_offsets.append(offset)
        edge_links.append(u32())
    preferred_count = u32()
    preferred_links: list[int] = []
    preferred_offsets: list[int] = []
    for _ in range(preferred_count):
        preferred_offsets.append(offset)
        preferred_links.append(u32())
    door_count = u32()
    door_links: list[dict[str, int]] = []
    door_ref_offsets: list[int] = []
    for _ in range(door_count):
        crc = u32()
        door_ref_offsets.append(offset)
        door_ref = u32()
        door_links.append({"crc": crc, "door": door_ref})
    need(1)
    is_island = int(data[offset])
    offset += 1
    island_raw = b""
    if is_island:
        island_start = offset
        need(24)
        offset += 24
        triangle_count = u32()
        # Island triangles are fixed triples of int16 vertex indices.
        need(triangle_count * 6)
        offset += triangle_count * 6
        vertex_count = u32()
        need(vertex_count * 12)
        offset += vertex_count * 12
        island_raw = data[island_start:offset]
    pathing_crc_offset = offset
    pathing_crc = u32()
    world_offset = offset
    pathing_world = u32()
    parent_offset = offset
    need(4)
    parent_raw = data[offset : offset + 4]
    offset += 4
    if pathing_world == 0:
        parent_cell: int | None = int.from_bytes(parent_raw, "little")
        grid: dict[str, int] | None = None
    else:
        parent_cell = None
        grid_y, grid_x = struct.unpack("<hh", parent_raw)
        grid = {"x": int(grid_x), "y": int(grid_y)}
    if offset != length:
        raise _error(
            f"NVMI payload has {length - offset} trailing byte(s).",
            "invalid_navi_record",
            subrecord="NVMI",
            size=length,
            parsed=offset,
        )
    return {
        "navmesh": navmesh,
        "category": category,
        "center": [center_x, center_y, center_z],
        "preferredMerges": preferred_merges,
        "edgeLinks": edge_links,
        "preferredEdgeLinks": preferred_links,
        "doorLinks": door_links,
        "isIsland": bool(is_island),
        "islandRaw": island_raw,
        "pathingCrc": pathing_crc,
        "worldspace": pathing_world,
        "parentCell": parent_cell,
        "grid": grid,
        "parentRaw": parent_raw,
        "navmeshOffset": navmesh_offset,
        "edgeLinkOffsets": edge_link_offsets,
        "preferredOffsets": preferred_offsets,
        "doorRefOffsets": door_ref_offsets,
        "pathingCrcOffset": pathing_crc_offset,
        "worldOffset": world_offset,
        "parentOffset": parent_offset,
        "bytes": length,
    }


def _encode_nvmi_entry(entry: dict[str, Any]) -> bytes:
    parts: list[bytes] = [
        struct.pack(
            "<IIfff",
            int(entry["navmesh"]) & 0xFFFFFFFF,
            int(entry.get("category", 0)) & 0xFFFFFFFF,
            float(entry["center"][0]),
            float(entry["center"][1]),
            float(entry["center"][2]),
        ),
        bytes(entry.get("preferredMerges") or b"\x00\x00\x00\x00")[:4].ljust(4, b"\x00"),
    ]
    edges = [int(item) & 0xFFFFFFFF for item in entry.get("edgeLinks") or []]
    parts.append(struct.pack("<I", len(edges)))
    if edges:
        parts.append(struct.pack(f"<{len(edges)}I", *edges))
    preferred = [int(item) & 0xFFFFFFFF for item in entry.get("preferredEdgeLinks") or []]
    parts.append(struct.pack("<I", len(preferred)))
    if preferred:
        parts.append(struct.pack(f"<{len(preferred)}I", *preferred))
    doors = list(entry.get("doorLinks") or [])
    parts.append(struct.pack("<I", len(doors)))
    for door in doors:
        parts.append(
            struct.pack(
                "<II",
                int(door["crc"]) & 0xFFFFFFFF,
                int(door["door"]) & 0xFFFFFFFF,
            )
        )
    is_island = bool(entry.get("isIsland"))
    parts.append(bytes([1 if is_island else 0]))
    if is_island:
        parts.append(bytes(entry.get("islandRaw") or b""))
    world = int(entry.get("worldspace", 0)) & 0xFFFFFFFF
    if world == 0:
        parent = struct.pack("<I", int(entry["parentCell"]) & 0xFFFFFFFF)
    else:
        grid = entry["grid"]
        parent = struct.pack("<hh", int(grid["y"]), int(grid["x"]))
    parts.append(
        struct.pack(
            "<II",
            int(entry.get("pathingCrc", DEFAULT_PATHING_CRC)) & 0xFFFFFFFF,
            world,
        )
    )
    parts.append(parent)
    return b"".join(parts)


def _remap_formid_field(buf: bytearray, offset: int, old_self: int, new_self: int) -> None:
    raw = struct.unpack_from("<I", buf, offset)[0]
    if ((raw >> 24) & 0xFF) == old_self:
        struct.pack_into(
            "<I",
            buf,
            offset,
            ((new_self & 0xFF) << 24) | (raw & 0xFFFFFF),
        )


def _remap_nvmi_payload(payload: bytes, old_self: int, new_self: int) -> bytes:
    if old_self == new_self:
        return bytes(payload)
    parsed = _parse_nvmi_entry(payload)
    buf = bytearray(payload)
    _remap_formid_field(buf, parsed["navmeshOffset"], old_self, new_self)
    for offset in parsed["edgeLinkOffsets"]:
        _remap_formid_field(buf, offset, old_self, new_self)
    for offset in parsed["preferredOffsets"]:
        _remap_formid_field(buf, offset, old_self, new_self)
    for offset in parsed["doorRefOffsets"]:
        _remap_formid_field(buf, offset, old_self, new_self)
    world = int(parsed["worldspace"])
    if world == 0:
        _remap_formid_field(buf, parsed["parentOffset"], old_self, new_self)
    else:
        _remap_formid_field(buf, parsed["worldOffset"], old_self, new_self)
    return bytes(buf)


def _remap_nvnm_payload(payload: bytes, old_self: int, new_self: int) -> bytes:
    if old_self == new_self:
        return bytes(payload)
    parsed = parse_nvnm_payload(payload)
    buf = bytearray(payload)
    world = int(parsed["worldspace"])
    if world == 0:
        _remap_formid_field(buf, 12, old_self, new_self)
    else:
        _remap_formid_field(buf, 8, old_self, new_self)
    offset = 16
    vertex_count = struct.unpack_from("<I", buf, offset)[0]
    offset += 4 + vertex_count * 12
    triangle_count = struct.unpack_from("<I", buf, offset)[0]
    offset += 4 + triangle_count * 16
    edge_count = struct.unpack_from("<I", buf, offset)[0]
    offset += 4
    for _ in range(edge_count):
        _remap_formid_field(buf, offset + 4, old_self, new_self)
        offset += 10
    door_count = struct.unpack_from("<I", buf, offset)[0]
    offset += 4
    for _ in range(door_count):
        _remap_formid_field(buf, offset + 6, old_self, new_self)
        offset += 10
    return bytes(buf)


def _remap_formid_array(payload: bytes, old_self: int, new_self: int) -> bytes:
    if old_self == new_self or len(payload) % 4 != 0:
        return bytes(payload)
    buf = bytearray(payload)
    for offset in range(0, len(buf), 4):
        _remap_formid_field(buf, offset, old_self, new_self)
    return bytes(buf)


def _remap_land_texture_refs(
    subrecords: list[tuple[bytes, bytes]],
    *,
    old_self: int,
    new_self: int,
) -> list[tuple[bytes, bytes]]:
    updated: list[tuple[bytes, bytes]] = []
    for signature, payload in subrecords:
        data = bytes(payload)
        if signature in (b"BTXT", b"ATXT") and len(data) >= 4:
            raw = struct.unpack_from("<I", data, 0)[0]
            if ((raw >> 24) & 0xFF) == old_self:
                raw = ((new_self & 0xFF) << 24) | (raw & 0xFFFFFF)
                data = struct.pack("<I", raw) + data[4:]
        updated.append((signature, data))
    return updated


def _remap_existing_for_masters(
    plugin: _records.ParsedPlugin,
    *,
    old_self: int,
    new_self: int,
    target_name: str,
    target_bytes: bytes,
) -> list[dict[str, Any]]:
    """Remap existing target-owned records and group labels to a new self slot.

    NAVM, NAVI, and LAND payloads carry FormIDs that are rewritten here. Other
    records are checked with the schema decoder and refused when they may
    reference the old self slot.
    """
    if old_self == new_self:
        return []
    special = {NAVM_SIGNATURE, NAVI_SIGNATURE, b"LAND"}
    self_records = [
        record
        for record in _records._iter_records(plugin.children)
        if ((record.form_id >> 24) & 0xFF) == old_self
    ]
    other = [record for record in self_records if record.signature not in special]
    if other:
        wanted = {(record.signature, record.form_id) for record in other}
        schema_map = _records._schema_formids_for_records(
            target_bytes, name=target_name, wanted=wanted
        )
        for record in other:
            key = (record.signature, record.form_id)
            if _records._record_may_reference_slot(
                record, old_self, schema_formids=schema_map.get(key)
            ):
                raise _error(
                    "Cannot add a master: an existing target record may contain a "
                    "FormID reference to the plugin's own slot. The rewrite cannot "
                    "remap payload FormIDs safely.",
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
        if record.signature == NAVM_SIGNATURE:
            subrecords = _raw_subrecords(record)
            updated = []
            for signature, payload in subrecords:
                if signature == NVNM_SIGNATURE:
                    payload = _remap_nvnm_payload(payload, old_self, new_self)
                elif signature == PNAM_SIGNATURE:
                    payload = _remap_formid_array(payload, old_self, new_self)
                updated.append((signature, payload))
            if updated != subrecords:
                record.data = _new_records._build_record_payload(updated)
                record.flags = int(record.flags) & ~_records.COMPRESSED_FLAG
        elif record.signature == NAVI_SIGNATURE:
            subrecords = _raw_subrecords(record)
            updated = []
            for signature, payload in subrecords:
                if signature == NVMI_SIGNATURE:
                    payload = _remap_nvmi_payload(payload, old_self, new_self)
                updated.append((signature, payload))
            if updated != subrecords:
                record.data = _new_records._build_record_payload(updated)
                record.flags = int(record.flags) & ~_records.COMPRESSED_FLAG
        elif record.signature == b"LAND":
            subrecords = _raw_subrecords(record)
            updated = _remap_land_texture_refs(
                subrecords, old_self=old_self, new_self=new_self
            )
            if updated != subrecords:
                record.data = _new_records._build_record_payload(updated)
                record.flags = int(record.flags) & ~_records.COMPRESSED_FLAG
        if high == old_self:
            old_id = record.form_id
            record.form_id = ((new_self & 0xFF) << 24) | (record.form_id & 0xFFFFFF)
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
                ((new_self & 0xFF) << 24) | (value & 0xFFFFFF)
            ).to_bytes(4, "little")
    return remapped


# ---------------------------------------------------------------------------
# NAVI merging
# ---------------------------------------------------------------------------


def _navigate_navi_identity(
    base_plugin: _records.ParsedPlugin,
    *,
    target_name: str,
    resolver: _AuthoringResolver,
) -> dict[str, Any]:
    existing = _find_navi_records(base_plugin)
    if len(existing) > 1:
        raise _error(
            f"{target_name} contains more than one NAVI record; cannot choose which one to merge.",
            "ambiguous_navi",
            plugin=target_name,
            naviFormIds=[hex32(item[0].form_id) for item in existing],
        )
    if existing:
        record = existing[0][0]
        origin, object_id = _record_origin_object(record, base_plugin, target_name)
        return {
            "existing": True,
            "origin": origin,
            "objectId": object_id,
            "editorId": _records._record_editor_id(record),
            "resolve": False,
        }
    if plugin_key(target_name) == plugin_key(DEFAULT_NAVI_ORIGIN):
        origin = target_name
        resolve = False
    else:
        origin = DEFAULT_NAVI_ORIGIN
        resolve = True
    if resolve:
        # Make sure Skyrim.esm is added as a required master before finalize.
        resolver.origins_seen.append(origin)
    return {
        "existing": False,
        "origin": origin,
        "objectId": DEFAULT_NAVI_OBJECT_ID,
        "editorId": None,
        "resolve": True,
    }


def _merge_navi_record(
    working: _records.ParsedPlugin,
    *,
    target_name: str,
    final_masters: list[str],
    navmesh_raw_id: int,
    navi_entry: dict[str, Any],
    navi_identity: dict[str, Any],
) -> dict[str, Any]:
    navi_origin = str(navi_identity["origin"])
    navi_object_id = int(navi_identity["objectId"])
    navi_raw_id = _encode_identity(
        navi_origin, navi_object_id, target_name, final_masters
    )
    existing_entries = _find_navi_records(working)
    record: _records.RawRecord | None = next(
        (entry[0] for entry in existing_entries if entry[0].form_id == navi_raw_id),
        None,
    )
    if record is None and len(existing_entries) == 1:
        # The single existing NAVI may have moved slots after a remap; trust it.
        record = existing_entries[0][0]
        navi_raw_id = int(record.form_id)
        navi_origin, navi_object_id = _record_origin_object(
            record, working, target_name
        )
    if record is not None:
        original_subrecords = _raw_subrecords(record)
        subrecords = list(original_subrecords)
        entry_count_before = sum(
            1 for signature, _ in subrecords if signature == NVMI_SIGNATURE
        )
        replaced = False
        updated: list[tuple[bytes, bytes]] = []
        for signature, payload in subrecords:
            if signature == NVMI_SIGNATURE and not replaced:
                try:
                    parsed = _parse_nvmi_entry(payload)
                except NavmeshError:
                    updated.append((signature, payload))
                    continue
                if parsed["navmesh"] == navmesh_raw_id:
                    updated.append((signature, _encode_nvmi_entry(navi_entry)))
                    replaced = True
                    continue
            updated.append((signature, payload))
        if not replaced:
            encoded = _encode_nvmi_entry(navi_entry)
            insert_at = 0
            for index, (signature, _) in enumerate(updated):
                if signature in (NVER_SIGNATURE, NVMI_SIGNATURE, b"EDID"):
                    insert_at = index + 1
            # Place after EDID and NVER, and after all NVMI entries before NVPP.
            nver_index = next(
                (i for i, (sig, _) in enumerate(updated) if sig == NVER_SIGNATURE),
                None,
            )
            last_nvmi = max(
                (i for i, (sig, _) in enumerate(updated) if sig == NVMI_SIGNATURE),
                default=None,
            )
            if last_nvmi is not None:
                insert_at = last_nvmi + 1
            elif nver_index is not None:
                insert_at = nver_index + 1
            updated.insert(insert_at, (NVMI_SIGNATURE, encoded))
        record.data = _new_records._build_record_payload(updated)
        record.flags = int(record.flags) & ~_records.COMPRESSED_FLAG
        entry_count_after = sum(
            1 for signature, _ in updated if signature == NVMI_SIGNATURE
        )
        return {
            "action": "updated" if replaced else "merged",
            "recordFound": True,
            "rawFormId": int(record.form_id),
            "formId": hex32(record.form_id),
            "editorId": _records._record_editor_id(record),
            "origin": navi_origin,
            "objectId": int(navi_object_id),
            "entryCountBefore": entry_count_before,
            "entryCountAfter": entry_count_after,
            "entryReplaced": replaced,
            "preservedSubrecords": [
                signature.decode("ascii", "replace")
                for signature, _ in updated
                if signature not in (NVMI_SIGNATURE, NVER_SIGNATURE)
            ],
            "preservedNVPP": any(
                signature == b"NVPP" for signature, _ in updated
            ),
            "subrecordCount": len(updated),
        }
    # No existing NAVI: create an override with NVER and one NVMI entry.
    subrecords = [
        (NVER_SIGNATURE, struct.pack("<I", NVER_VERSION)),
        (NVMI_SIGNATURE, _encode_nvmi_entry(navi_entry)),
    ]
    payload = _new_records._build_record_payload(subrecords)
    new_record = _records.RawRecord(
        signature=NAVI_SIGNATURE,
        flags=0,
        form_id=navi_raw_id,
        header_tail=_new_records._header_tail(_new_records.DEFAULT_FORM_VERSION),
        data=payload,
    )
    top = _records._find_or_create_group(
        working.children,
        label=NAVI_SIGNATURE,
        group_type=TOP_GROUP_TYPE,
        rest=GROUP_REST,
    )
    top.children.append(new_record)
    return {
        "action": "created",
        "recordFound": False,
        "rawFormId": navi_raw_id,
        "formId": hex32(navi_raw_id),
        "editorId": None,
        "origin": navi_origin,
        "objectId": int(navi_object_id),
        "entryCountBefore": 0,
        "entryCountAfter": 1,
        "entryReplaced": False,
        "preservedSubrecords": [],
        "preservedNVPP": False,
        "subrecordCount": len(subrecords),
    }


# ---------------------------------------------------------------------------
# Reference resolution helpers
# ---------------------------------------------------------------------------


def _resolve_canonical_refs(
    resolver: _AuthoringResolver,
    specs: list[dict[str, Any]],
    *,
    field: str,
    expected_signatures: frozenset[str] | None = None,
    canonical_key: str = "canonical",
) -> None:
    for spec in specs:
        ref = spec.get("ref", spec.get("navmeshRef"))
        canonical = spec.get(canonical_key)
        if canonical is None:
            canonical = resolver.resolve(ref)
            spec[canonical_key] = canonical
        signature = canonical.get("signature")
        if (
            expected_signatures is not None
            and signature is not None
            and str(signature).upper() not in expected_signatures
        ):
            raise _error(
                f"{field} reference {ref!r} resolves to {str(signature).upper()}, expected {' or '.join(sorted(expected_signatures))}.",
                "invalid_reference_type",
                field=field,
                value=ref,
                signature=str(signature).upper(),
                expected=sorted(expected_signatures),
            )


def _find_local_navm_record(
    plugin: _records.ParsedPlugin,
    *,
    target_name: str,
    object_id: int,
) -> _records.RawRecord | None:
    for record in _records._iter_records(plugin.children):
        if record.signature != NAVM_SIGNATURE:
            continue
        origin, obj = _record_origin(record.form_id, plugin.masters, target_name)
        if plugin_key(origin) == plugin_key(target_name) and obj == object_id:
            return record
    return None


def _record_origin(raw_form_id: int, masters: list[str], target_name: str) -> tuple[str, int]:
    high = (raw_form_id >> 24) & 0xFF
    if high < len(masters):
        origin = masters[high]
    else:
        origin = target_name
    return origin, raw_form_id & 0xFFFFFF


def _navm_triangle_count(record: _records.RawRecord) -> int:
    subrecords = _raw_subrecords(record)
    nvnm = next((payload for sig, payload in subrecords if sig == NVNM_SIGNATURE), None)
    if nvnm is None:
        raise _error(
            f"NAVM record {hex32(record.form_id)} has no NVNM geometry subrecord.",
            "missing_navmesh_link",
            formId=hex32(record.form_id),
        )
    parsed = parse_nvnm_payload(nvnm)
    return len(parsed["triangles"])


def _validate_edge_targets(
    edge_specs: list[dict[str, Any]],
    *,
    base_plugin: _records.ParsedPlugin,
    target_name: str,
    final_masters: list[str],
    resolver: _AuthoringResolver,
    current_navm_raw: int | None = None,
) -> tuple[list[dict[str, Any]], dict[int, int | None]]:
    """Resolve edge link navmesh references, encode them, and collect target triangle counts."""
    resolved_links: list[dict[str, Any]] = []
    triangle_counts: dict[int, int | None] = {}
    for spec in edge_specs:
        canonical = spec.get("canonical")
        if canonical is None:
            canonical = resolver.resolve(spec["navmeshRef"])
        signature = canonical.get("signature")
        if signature is not None and str(signature).upper() != "NAVM":
            raise _error(
                f"Edge link {spec['index']} reference {spec['navmeshRef']!r} resolves to {str(signature).upper()}, expected NAVM.",
                "invalid_reference_type",
                edgeLink=spec["index"],
                value=spec["navmeshRef"],
                signature=str(signature).upper(),
                expected=["NAVM"],
            )
        raw_navmesh = resolver.encode(canonical)
        origin = str(canonical["origin"])
        object_id = int(canonical["objectId"]) & 0xFFFFFF
        target_count: int | None = None
        if plugin_key(origin) == plugin_key(target_name):
            if current_navm_raw is not None and raw_navmesh == current_navm_raw:
                target_count = None
            else:
                record = _find_local_navm_record(
                    base_plugin, target_name=target_name, object_id=object_id
                )
                if record is None:
                    raise _error(
                        f"Edge link {spec['index']} references missing navmesh {hex32(raw_navmesh)}.",
                        "missing_navmesh_link",
                        edgeLink=spec["index"],
                        navmesh=hex32(raw_navmesh),
                    )
                target_count = _navm_triangle_count(record)
        triangle = int(spec["triangle"])
        if target_count is not None and triangle >= target_count:
            raise _error(
                f"Edge link {spec['index']} targets triangle {triangle}, but navmesh {hex32(raw_navmesh)} has {target_count} triangle(s).",
                "invalid_edge_link_triangle",
                edgeLink=spec["index"],
                triangle=triangle,
                targetTriangleCount=target_count,
                navmesh=hex32(raw_navmesh),
            )
        triangle_counts[spec["index"]] = target_count
        resolved_links.append(
            {
                "type": int(spec["type"]),
                "navmesh": raw_navmesh,
                "triangle": triangle,
                "input": spec["navmeshRef"],
                "targetOrigin": origin,
                "targetObjectId": object_id,
                "targetTriangleCount": target_count,
                "resolved": True,
            }
        )
    return resolved_links, triangle_counts


def _validate_edge_targets_in_working(
    edge_links: list[dict[str, Any]],
    *,
    working: _records.ParsedPlugin,
    target_name: str,
    final_masters: list[str],
    current_raw_id: int,
    current_triangle_count: int,
) -> dict[int, int | None]:
    counts: dict[int, int | None] = {}
    self_slot = len(final_masters)
    for link_index, link in enumerate(edge_links):
        raw = int(link["navmesh"]) & 0xFFFFFFFF
        high = (raw >> 24) & 0xFF
        object_id = raw & 0xFFFFFF
        target_count: int | None = None
        if high == self_slot:
            if raw == current_raw_id:
                target_count = current_triangle_count
            else:
                record = next(
                    (
                        item
                        for item in _records._iter_records(working.children)
                        if item.signature == NAVM_SIGNATURE and item.form_id == raw
                    ),
                    None,
                )
                if record is None:
                    raise _error(
                        f"Edge link {link_index} references missing navmesh {hex32(raw)}.",
                        "missing_navmesh_link",
                        edgeLink=link_index,
                        navmesh=hex32(raw),
                    )
                target_count = _navm_triangle_count(record)
        elif high < len(final_masters):
            target_count = None
        else:
            raise _error(
                f"Edge link {link_index} navmesh FormID {hex32(raw)} does not match the target master list.",
                "missing_navmesh_link",
                edgeLink=link_index,
                navmesh=hex32(raw),
            )
        triangle = int(link["triangle"])
        if target_count is not None and triangle >= target_count:
            raise _error(
                f"Edge link {link_index} targets triangle {triangle}, but navmesh {hex32(raw)} has {target_count} triangle(s).",
                "invalid_edge_link_triangle",
                edgeLink=link_index,
                triangle=triangle,
                targetTriangleCount=target_count,
                navmesh=hex32(raw),
            )
        counts[link_index] = target_count
    return counts


# ---------------------------------------------------------------------------
# bethkit reopen and draft verification
# ---------------------------------------------------------------------------


def _collect_snapshot_values(snapshot: Any) -> dict[str, list[Any]]:
    result: dict[str, list[Any]] = {}

    def walk(value: Any) -> None:
        kind = getattr(value, "kind", None)
        if kind == "struct":
            for child in value.fields:
                walk(child.value)
        elif kind == "array":
            for item in value.items:
                walk(item)
        else:
            path = getattr(value, "schema_path", None)
            if path:
                result.setdefault(str(path), []).append(value.value)

    for field in snapshot.fields:
        walk(field.value)
    return result


def _verify_navmesh_draft(
    draft: bytes,
    *,
    target_name: str,
    raw_form_id: int,
    expected_subrecords: list[tuple[bytes, bytes]],
    cell_raw_id: int,
    pathing_cell_expected: dict[str, Any],
    expected_nvnm: dict[str, Any],
    navi_raw_id: int,
    expected_navi_entry: dict[str, Any],
    expected_navi_entry_count: int | None = None,
) -> dict[str, Any]:
    try:
        parsed = _records.parse_plugin_bytes(draft, name=target_name)
    except EditingError as exc:
        raise _error(
            f"Staged navmesh draft could not be parsed: {exc.message}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    found = _find_navm_path(parsed, raw_form_id)
    if found is None:
        raise _error(
            "Staged draft is missing the created or edited NAVM record.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )
    record, ancestors, _parent, _index = found
    actual_subrecords = _raw_subrecords(record)
    if actual_subrecords != list(expected_subrecords):
        raise _error(
            "Staged NAVM record subrecords do not match the expected navmesh data.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )
    label = _cell_group_label(cell_raw_id)
    if (
        len(ancestors) < 2
        or ancestors[-1].group_type != TEMPORARY_CHILDREN_GROUP_TYPE
        or ancestors[-2].group_type != CELL_CHILDREN_GROUP_TYPE
        or ancestors[-1].label != label
        or ancestors[-2].label != label
    ):
        raise _error(
            "Created or edited NAVM is not in the target cell's type 9 temporary children group.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
            cellFormId=hex32(cell_raw_id),
        )
    cell_found = _find_cell_path(parsed, cell_raw_id)
    if cell_found is None:
        raise _error(
            "Target CELL record is missing from the staged draft.",
            "draft_verification_failed",
            cellFormId=hex32(cell_raw_id),
        )
    nvnm_payload = next(
        (payload for signature, payload in actual_subrecords if signature == NVNM_SIGNATURE),
        None,
    )
    if nvnm_payload is None:
        raise _error(
            "Staged NAVM record is missing NVNM geometry.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )
    decoded_nvnm = parse_nvnm_payload(nvnm_payload)
    if decoded_nvnm["vertices"] != expected_nvnm["vertices"]:
        raise _error(
            "Staged NVNM vertices do not match the expected geometry.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )
    if decoded_nvnm["triangles"] != expected_nvnm["triangles"]:
        raise _error(
            "Staged NVNM triangles do not match the expected topology.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )
    if decoded_nvnm["edgeLinks"] != expected_nvnm["edgeLinks"]:
        raise _error(
            "Staged NVNM edge links do not match the expected adjacency.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )
    if decoded_nvnm["pathingCrc"] != int(pathing_cell_expected["crc"]):
        raise _error(
            "Staged NVNM pathing cell CRC does not match.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )
    if bool(pathing_cell_expected["interior"]):
        if decoded_nvnm["worldspace"] != 0 or decoded_nvnm["parentCell"] != int(cell_raw_id):
            raise _error(
                "Staged interior NVNM pathing cell does not link to the target CELL.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
                cellFormId=hex32(cell_raw_id),
            )
    else:
        expected_world = int(pathing_cell_expected["worldspace"])
        expected_grid = pathing_cell_expected["grid"]
        if decoded_nvnm["worldspace"] != expected_world:
            raise _error(
                "Staged exterior NVNM pathing cell does not link to the target worldspace.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
                worldspaceFormId=hex32(expected_world),
            )
        if decoded_nvnm["grid"] != {
            "x": int(expected_grid["x"]),
            "y": int(expected_grid["y"]),
        }:
            raise _error(
                "Staged exterior NVNM pathing grid coordinates do not match the cell.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
            )
    if (
        decoded_nvnm["gridDivisor"] != expected_nvnm["gridDivisor"]
        or decoded_nvnm["gridCells"] != expected_nvnm["gridCells"]
    ):
        raise _error(
            "Staged NVNM grid metadata does not match.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )

    # Verify NAVI entry and links with the raw tree.
    navi_found = next(
        (
            found_navi
            for found_navi in _find_navi_records(parsed)
            if found_navi[0].form_id == navi_raw_id
        ),
        None,
    )
    if navi_found is None:
        raise _error(
            "Staged draft is missing the expected NAVI record.",
            "draft_verification_failed",
            naviFormId=hex32(navi_raw_id),
        )
    navi_subrecords = _raw_subrecords(navi_found[0])
    nver_payload = next(
        (payload for signature, payload in navi_subrecords if signature == NVER_SIGNATURE),
        None,
    )
    if nver_payload is None or len(nver_payload) != 4 or struct.unpack("<I", nver_payload)[0] != NVER_VERSION:
        raise _error(
            "Staged NAVI record has an invalid NVER version subrecord.",
            "draft_verification_failed",
            naviFormId=hex32(navi_raw_id),
        )
    navi_entries = [
        _parse_nvmi_entry(payload)
        for signature, payload in navi_subrecords
        if signature == NVMI_SIGNATURE
    ]
    if expected_navi_entry_count is not None and len(navi_entries) != expected_navi_entry_count:
        raise _error(
            f"Staged NAVI record has {len(navi_entries)} NVMI entries; expected {expected_navi_entry_count}.",
            "draft_verification_failed",
            naviFormId=hex32(navi_raw_id),
            entryCount=len(navi_entries),
            expectedEntryCount=expected_navi_entry_count,
        )
    matching = [entry for entry in navi_entries if entry["navmesh"] == raw_form_id]
    if len(matching) != 1:
        raise _error(
            f"Staged NAVI record has {len(matching)} entries for navmesh {hex32(raw_form_id)}; expected 1.",
            "draft_verification_failed",
            naviFormId=hex32(navi_raw_id),
            formId=hex32(raw_form_id),
        )
    entry = matching[0]
    expected_edges = [int(item) for item in expected_navi_entry.get("edgeLinks") or []]
    if entry["edgeLinks"] != expected_edges:
        raise _error(
            "Staged NAVI entry edge links do not match the navmesh adjacency.",
            "draft_verification_failed",
            naviFormId=hex32(navi_raw_id),
            formId=hex32(raw_form_id),
        )
    expected_preferred = [
        int(item) for item in expected_navi_entry.get("preferredEdgeLinks") or []
    ]
    if entry["preferredEdgeLinks"] != expected_preferred:
        raise _error(
            "Staged NAVI entry preferred edge links do not match.",
            "draft_verification_failed",
            naviFormId=hex32(navi_raw_id),
            formId=hex32(raw_form_id),
        )
    expected_doors = [
        (int(item["crc"]), int(item["door"]))
        for item in expected_navi_entry.get("doorLinks") or []
    ]
    actual_doors = [
        (int(item["crc"]), int(item["door"])) for item in entry["doorLinks"]
    ]
    if actual_doors != expected_doors:
        raise _error(
            "Staged NAVI entry door links do not match the navmesh door triangles.",
            "draft_verification_failed",
            naviFormId=hex32(navi_raw_id),
            formId=hex32(raw_form_id),
        )
    if bool(pathing_cell_expected["interior"]):
        if entry["worldspace"] != 0 or entry["parentCell"] != int(cell_raw_id):
            raise _error(
                "Staged NAVI entry pathing cell does not link to the target CELL.",
                "draft_verification_failed",
                naviFormId=hex32(navi_raw_id),
                cellFormId=hex32(cell_raw_id),
            )
    else:
        expected_world = int(pathing_cell_expected["worldspace"])
        expected_grid = pathing_cell_expected["grid"]
        if entry["worldspace"] != expected_world or entry["grid"] != {
            "x": int(expected_grid["x"]),
            "y": int(expected_grid["y"]),
        }:
            raise _error(
                "Staged NAVI entry pathing cell does not link to the target worldspace and grid.",
                "draft_verification_failed",
                naviFormId=hex32(navi_raw_id),
                worldspaceFormId=hex32(expected_world),
            )

    try:
        import bethkit as bk

        with bk.Plugin.from_bytes(draft, bk.Game.SKYRIM_SE, name=target_name) as plugin:
            bk_record = plugin.find_record(raw_form_id)
            if bk_record is None or bytes(bk_record.signature) != NAVM_SIGNATURE:
                raise _error(
                    "bethkit could not reopen the NAVM record from the draft.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
            actual_bk: list[tuple[bytes, bytes]] = []
            for index in range(bk_record.subrecord_count()):
                item = bk_record.subrecord_at(index)
                actual_bk.append((bytes(item.signature), bytes(item.raw_bytes)))
            if actual_bk != list(expected_subrecords):
                raise _error(
                    "bethkit reopened the NAVM record with unexpected subrecords.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
            bk_navm = plugin.find_record(raw_form_id)
            for signature, payload in expected_subrecords:
                if signature == NVNM_SIGNATURE and len(payload) > 0xFFFF:
                    found_nvnm = next(
                        (
                            bytes(bk_navm.subrecord_at(i).raw_bytes)
                            for i in range(bk_navm.subrecord_count())
                            if bytes(bk_navm.subrecord_at(i).signature) == NVNM_SIGNATURE
                        ),
                        None,
                    )
                    if found_nvnm != payload:
                        raise _error(
                            "bethkit did not reopen the extended NVNM payload intact.",
                            "draft_verification_failed",
                            formId=hex32(raw_form_id),
                            expectedSize=len(payload),
                            actualSize=len(found_nvnm) if found_nvnm is not None else None,
                        )
            bk_navi = plugin.find_record(navi_raw_id)
            if bk_navi is None or bytes(bk_navi.signature) != NAVI_SIGNATURE:
                raise _error(
                    "bethkit could not reopen the NAVI record from the draft.",
                    "draft_verification_failed",
                    naviFormId=hex32(navi_raw_id),
                )
            bk_navi_sigs = [
                bytes(bk_navi.subrecord_at(i).signature)
                for i in range(bk_navi.subrecord_count())
            ]
            if NVER_SIGNATURE not in bk_navi_sigs or NVMI_SIGNATURE not in bk_navi_sigs:
                raise _error(
                    "bethkit reopened a NAVI record without NVER or NVMI subrecords.",
                    "draft_verification_failed",
                    naviFormId=hex32(navi_raw_id),
                )
            bk_nvmi_payloads = [
                bytes(bk_navi.subrecord_at(i).raw_bytes)
                for i in range(bk_navi.subrecord_count())
                if bytes(bk_navi.subrecord_at(i).signature) == NVMI_SIGNATURE
            ]
            bk_entries = [_parse_nvmi_entry(payload) for payload in bk_nvmi_payloads]
            if not any(item["navmesh"] == raw_form_id for item in bk_entries):
                raise _error(
                    "bethkit reopened a NAVI record without the navmesh entry link.",
                    "draft_verification_failed",
                    naviFormId=hex32(navi_raw_id),
                    formId=hex32(raw_form_id),
                )
            catalog = bk.SchemaCatalog.embedded()
            package = catalog.package(bk.Game.SKYRIM_SE)
            context = bk.SemanticContext(package)
            try:
                snapshot = context.snapshot(bk_record, localized=plugin.is_localized)
                values = _collect_snapshot_values(snapshot)
            finally:
                context.close()
                package.close()
                catalog.close()
            if not values:
                raise _error(
                    "bethkit schema decode returned no NAVM fields.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
    except EditingError:
        raise
    except Exception as exc:
        raise _error(
            f"bethkit could not reopen the staged navmesh draft: {type(exc).__name__}: {exc}",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        ) from exc

    return {
        "reopenedWith": "bethkit",
        "recordFound": True,
        "rawSubrecordsVerified": True,
        "placementVerified": True,
        "cellLinkVerified": True,
        "worldspaceLinkVerified": not bool(pathing_cell_expected["interior"]),
        "pathingCellVerified": True,
        "geometryVerified": True,
        "adjacencyVerified": True,
        "gridVerified": True,
        "naviRecordFound": True,
        "naviEntriesVerified": True,
        "naviEntryCount": len(navi_entries),
        "naviEntryCountExpected": expected_navi_entry_count,
        "schemaDecoded": True,
        "extendedNvnm": len(nvnm_payload) > 0xFFFF,
    }


def _stage_summary(
    action: str,
    raw_form_id: int,
    editor_id: str | None,
    cell_info: dict[str, Any],
    vertices_count: int,
    triangles_count: int,
    edge_links_count: int,
    navi_info: dict[str, Any],
) -> str:
    label = f" {hex32(raw_form_id)}" + (f" ({editor_id})" if editor_id else "")
    cell_label = f"CELL {cell_info.get('formId')}"
    if cell_info.get("editorId"):
        cell_label += f" ({cell_info['editorId']})"
    return (
        f"{action} NAVM{label} for {cell_label} with {vertices_count} vertex(ices), "
        f"{triangles_count} triangle(s), and {edge_links_count} edge link(s); "
        f"NAVI {navi_info.get('formId')} {navi_info.get('action')} with "
        f"{navi_info.get('entryCountAfter')} NVMI entr"
        f"{'y' if navi_info.get('entryCountAfter') == 1 else 'ies'}."
    )


def _geometry_report(
    parsed: dict[str, Any],
    *,
    raw_links: list[dict[str, Any]] | None = None,
    raw_doors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    vertices = parsed["vertices"]
    triangles = parsed["triangles"]
    edge_links = raw_links if raw_links is not None else parsed["edgeLinks"]
    doors = raw_doors if raw_doors is not None else parsed["doorTriangles"]
    return {
        "version": int(parsed["version"]),
        "pathingCrc": int(parsed["pathingCrc"]),
        "pathingWorldspace": int(parsed["worldspace"]),
        "pathingParentCell": parsed["parentCell"],
        "pathingGrid": parsed["grid"],
        "vertexCount": len(vertices),
        "vertices": [
            {"x": vertex[0], "y": vertex[1], "z": vertex[2]}
            for vertex in vertices[:MAX_REPORT_ITEMS]
        ],
        "verticesTruncated": len(vertices) > MAX_REPORT_ITEMS,
        "triangleCount": len(triangles),
        "triangles": [
            {
                "vertices": list(triangle["vertices"]),
                "edges": list(triangle["edges"]),
                "flags": int(triangle["flags"]),
                "coverFlags": int(triangle["coverFlags"]),
            }
            for triangle in triangles[:MAX_REPORT_ITEMS]
        ],
        "trianglesTruncated": len(triangles) > MAX_REPORT_ITEMS,
        "edgeLinkCount": len(edge_links),
        "edgeLinks": copy.deepcopy(edge_links[:MAX_REPORT_ITEMS]),
        "edgeLinksTruncated": len(edge_links) > MAX_REPORT_ITEMS,
        "doorTriangleCount": len(doors),
        "doorTriangles": copy.deepcopy(doors[:MAX_REPORT_ITEMS]),
        "doorTrianglesTruncated": len(doors) > MAX_REPORT_ITEMS,
        "coverTriangleCount": len(parsed["coverTriangles"]),
        "coverTriangles": list(parsed["coverTriangles"][:MAX_REPORT_ITEMS]),
        "coverTrianglesTruncated": len(parsed["coverTriangles"]) > MAX_REPORT_ITEMS,
        "gridDivisor": int(parsed["gridDivisor"]),
        "maxXDistance": float(parsed["maxXDistance"]),
        "maxYDistance": float(parsed["maxYDistance"]),
        "min": list(parsed["min"]),
        "max": list(parsed["max"]),
        "gridCellCount": len(parsed["gridCells"]),
        "gridTriangleReferences": sum(len(cell) for cell in parsed["gridCells"]),
        "nvnmBytes": int(parsed["bytes"]),
    }


def _vertices_center(vertices: list[list[float]]) -> list[float]:
    if not vertices:
        return [0.0, 0.0, 0.0]
    return [
        _f32_round(sum(vertex[axis] for vertex in vertices) / len(vertices))
        for axis in range(3)
    ]


def _unique_ints(values: list[int]) -> list[int]:
    seen: set[int] = set()
    result: list[int] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _identity_for_record(
    draft: bytes, target_name: str, raw_form_id: int
) -> dict[str, Any]:
    from . import field_edit as _field_edit

    plugin = _field_edit._open_plugin(draft, target_name)
    try:
        record = plugin.find_record(raw_form_id)
        if record is None:
            raise _error(
                f"Record {hex32(raw_form_id)} is missing from the staged draft.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
            )
        return _field_edit._record_summary(record, target_name)
    finally:
        try:
            plugin.close()
        except Exception:
            pass


def _load_plan_context(
    target: str | Path,
    *,
    plan_id: str | None,
    home: str | Path | None,
    workspace: str | Path | None,
    allow_official_master: bool,
) -> dict[str, Any]:
    target_path = _check_target(
        target,
        workspace=workspace,
        allow_official_master=allow_official_master,
        error_cls=NavmeshError,
    )
    target_name = target_path.name
    existing_plan = None
    if plan_id is not None:
        existing_plan = load_pending_plan(
            plan_id, target_path=target_path, home=home, workspace=workspace
        )
        base_bytes = read_draft(existing_plan)
        prior_operations = copy.deepcopy(list(existing_plan.get("operations") or []))
        allocations = copy.deepcopy(list(existing_plan.get("formIdAllocations") or []))
        symbolic_refs = copy.deepcopy(list(existing_plan.get("symbolicReferences") or []))
        metadata = copy.deepcopy(dict(existing_plan.get("metadata") or {}))
    else:
        base_bytes = target_path.read_bytes()
        prior_operations = []
        allocations = []
        symbolic_refs = []
        metadata = {}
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
    return {
        "target_path": target_path,
        "target_name": target_name,
        "existing_plan": existing_plan,
        "base_bytes": base_bytes,
        "base_plugin": base_plugin,
        "base_masters": list(base_plugin.masters),
        "prior_operations": prior_operations,
        "allocations": allocations,
        "symbolic_refs": symbolic_refs,
        "metadata": metadata,
    }


def _pathing_cell_report(
    *,
    interior: bool,
    cell_raw_id: int,
    worldspace_raw: int | None,
    grid: dict[str, int] | None,
    crc: int,
) -> dict[str, Any]:
    if interior:
        return {
            "interior": True,
            "formId": hex32(cell_raw_id),
            "rawFormId": int(cell_raw_id),
            "parentCell": int(cell_raw_id),
            "worldspace": None,
            "grid": None,
            "crc": int(crc),
        }
    assert worldspace_raw is not None and grid is not None
    return {
        "interior": False,
        "parentWorldspace": int(worldspace_raw),
        "parentWorldspaceFormId": hex32(worldspace_raw),
        "grid": {"x": int(grid["x"]), "y": int(grid["y"])},
        "parent": struct.pack("<hh", int(grid["y"]), int(grid["x"])).hex(),
        "worldspace": None,
        "crc": int(crc),
    }


# ---------------------------------------------------------------------------
# Public API: create
# ---------------------------------------------------------------------------


def create_navmesh(
    target: str | Path,
    *,
    cell: Any = None,
    vertices: Any = None,
    triangles: Any = None,
    edge_links: Any = None,
    adjacency: Any = None,
    door_triangles: Any = None,
    cover_triangles: Any = None,
    base_objects: Any = None,
    preferred_connectors: Any = None,
    non_connectors: Any = None,
    grid_divisor: Any = None,
    bounds: Any = None,
    max_distances: Any = None,
    grid_cells: Any = None,
    pathing_crc: Any = None,
    editor_id: str | None = None,
    form_id: str | int | None = None,
    symbol: str | None = None,
    plan_id: str | None = None,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    resolve_form_id: Callable[[Any], Any] | None = None,
    lookup_record: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Create a NAVM navmesh for an interior or exterior CELL and merge NAVI.

    The NAVM record is placed in the cell's type 9 temporary children group.
    Vertices are [x, y, z] coordinates. Triangles contain vertex indices and
    optional edge link indices in [-1, 0..len(edge_links)]. Edge links reference
    another NAVM record by FormID, EditorID, or plan symbol. The call previews a
    pending plan by default and applies it once with apply=True.
    """
    _normalize_common_flags(apply, force, allow_official_master)
    if cell is None:
        raise _error(
            "Navmesh creation requires a cell reference.",
            "missing_cell",
            field="cell",
        )
    if vertices is None:
        raise _error(
            "Navmesh creation requires vertices.",
            "invalid_vertices",
            field="vertices",
        )
    if triangles is None:
        raise _error(
            "Navmesh creation requires triangles.",
            "invalid_triangle",
            field="triangles",
        )
    if edge_links is not None and adjacency is not None:
        raise _error(
            "Pass either edge_links or adjacency, not both.",
            "invalid_edge_link",
        )
    clean_editor_id = _normalize_editor_id(editor_id)
    clean_symbol = _normalize_symbol(symbol)
    normalized_vertices = _normalize_vertices(vertices)
    normalized_triangles = _normalize_triangles(triangles)
    raw_edge_specs = _normalize_edge_links(
        edge_links if edge_links is not None else adjacency
    )
    raw_door_specs = _normalize_door_triangles(door_triangles)
    normalized_covers = _normalize_cover_triangles(cover_triangles)
    raw_base_objects = _normalize_base_objects(base_objects)
    normalized_preferred = _normalize_connectors(preferred_connectors, "preferred_connectors")
    normalized_non = _normalize_connectors(non_connectors, "non_connectors")
    clean_grid_divisor = (
        _normalize_grid_divisor(grid_divisor) if grid_divisor is not None else 1
    )
    explicit_bounds = _parse_bounds(bounds) if bounds is not None else None
    explicit_max_distances = (
        _parse_max_distances(max_distances) if max_distances is not None else None
    )
    explicit_grid_cells = _parse_grid_cells(grid_cells) if grid_cells is not None else None
    if explicit_grid_cells is not None and len(explicit_grid_cells) != clean_grid_divisor * clean_grid_divisor:
        raise _error(
            f"grid_cells must contain {clean_grid_divisor * clean_grid_divisor} cells for grid_divisor {clean_grid_divisor}; got {len(explicit_grid_cells)}.",
            "invalid_grid",
            divisor=clean_grid_divisor,
            cellCount=len(explicit_grid_cells),
        )
    clean_pathing_crc = (
        _int_value(pathing_crc, "pathing_crc", 0, 0xFFFFFFFF, "invalid_navmesh")
        if pathing_crc is not None
        else DEFAULT_PATHING_CRC
    )
    _validate_connectors(normalized_preferred, normalized_vertices, "preferred_connectors")
    _validate_connectors(normalized_non, normalized_vertices, "non_connectors")
    _validate_geometry(
        normalized_vertices,
        normalized_triangles,
        raw_edge_specs,
        raw_door_specs,
        normalized_covers,
    )

    lookup = resolve_form_id or lookup_record

    with EDIT_LOCK:
        context = _load_plan_context(
            target,
            plan_id=plan_id,
            home=home,
            workspace=workspace,
            allow_official_master=allow_official_master,
        )
        target_path = context["target_path"]
        target_name = context["target_name"]
        existing_plan = context["existing_plan"]
        base_bytes = context["base_bytes"]
        base_plugin = context["base_plugin"]
        base_masters = context["base_masters"]
        prior_operations = context["prior_operations"]
        allocations = context["allocations"]
        symbolic_refs = context["symbolic_refs"]
        metadata = context["metadata"]
        if clean_symbol is not None and any(
            isinstance(entry, dict)
            and str(entry.get("symbol") or "").strip() == clean_symbol
            for entry in symbolic_refs
        ):
            raise _error(
                f"Symbol {clean_symbol} is already defined in this plan.",
                "duplicate_symbol",
                symbol=clean_symbol,
            )
        cell_raw_base, _cell_record_base, cell_symbol = _resolve_cell_reference(
            base_plugin,
            target_name=target_name,
            value=cell,
            symbolic_refs=symbolic_refs,
        )
        cell_info_base = _cell_link_info(
            base_plugin, cell_raw_base, target_name=target_name
        )
        cell_info_base["resolution"] = (
            {"symbol": cell_symbol} if cell_symbol else {"source": "draft"}
        )
        interior = bool(cell_info_base["interior"])
        cell_identity = cell_info_base["identity"]
        world_identity = (
            cell_info_base["worldspace"]["identity"]
            if cell_info_base.get("worldspace") is not None
            else None
        )
        cell_grid = cell_info_base.get("grid")

        resolver = _AuthoringResolver(
            draft_bytes=base_bytes,
            target_name=target_name,
            base_masters=base_masters,
            symbolic_refs=symbolic_refs,
            lookup=lookup,
            error_cls=NavmeshError,
        )
        edge_canonical_specs: list[dict[str, Any]] = []
        for spec in raw_edge_specs:
            edge_canonical_specs.append(
                {
                    "index": int(spec["index"]),
                    "type": int(spec["type"]),
                    "triangle": int(spec["triangle"]),
                    "navmeshRef": spec["navmeshRef"],
                    "canonical": resolver.resolve(spec["navmeshRef"]),
                }
            )
        _resolve_canonical_refs(
            resolver,
            edge_canonical_specs,
            field="edge_links",
            expected_signatures=frozenset({"NAVM"}),
            canonical_key="canonical",
        )
        door_specs: list[dict[str, Any]] = []
        for spec in raw_door_specs:
            canonical = resolver.resolve(spec["doorRef"])
            signature = canonical.get("signature")
            if signature is not None and str(signature).upper() != "REFR":
                raise _error(
                    f"Door triangle {spec['index']} reference {spec['doorRef']!r} resolves to {str(signature).upper()}, expected REFR.",
                    "invalid_reference_type",
                    field="door_triangles",
                    value=spec["doorRef"],
                    signature=str(signature).upper(),
                    expected=["REFR"],
                )
            door_specs.append({**spec, "canonical": canonical})
        base_object_specs: list[dict[str, Any]] = []
        for index, raw_ref in enumerate(raw_base_objects):
            canonical = resolver.resolve(raw_ref)
            signature = canonical.get("signature")
            if signature is not None and str(signature).upper() not in BASE_OBJECT_SIGNATURES:
                raise _error(
                    f"Base object {index} reference {raw_ref!r} resolves to {str(signature).upper()}, expected CONT, FURN, NULL, STAT, or TREE.",
                    "invalid_reference_type",
                    field="base_objects",
                    value=raw_ref,
                    signature=str(signature).upper(),
                    expected=sorted(BASE_OBJECT_SIGNATURES),
                )
            base_object_specs.append({"index": index, "ref": raw_ref, "canonical": canonical})
        navi_identity = _navigate_navi_identity(
            base_plugin,
            target_name=target_name,
            resolver=resolver,
        )
        resolver.finalize()
        final_masters = list(resolver.final_masters)
        added_masters = list(resolver.added_masters)
        if len(final_masters) > 0xFF:
            raise _error(
                "Target plugin has too many masters to store a local FormID.",
                "form_id_overflow",
                plugin=target_name,
                masters=len(final_masters),
            )
        # Validate edge link triangle targets and encode raw FormIDs.
        edge_links_raw, edge_triangle_counts = _validate_edge_targets(
            edge_canonical_specs,
            base_plugin=base_plugin,
            target_name=target_name,
            final_masters=final_masters,
            resolver=resolver,
        )
        _validate_geometry(
            normalized_vertices,
            normalized_triangles,
            edge_links_raw,
            raw_door_specs,
            normalized_covers,
            edge_link_triangle_counts=edge_triangle_counts,
        )
        door_triangles_raw = [
            {
                "triangle": int(spec["triangle"]),
                "crc": int(spec["crc"]),
                "door": resolver.encode(spec["canonical"]),
                "input": spec["doorRef"],
            }
            for spec in door_specs
        ]
        base_objects_raw = [
            resolver.encode(spec["canonical"]) for spec in base_object_specs
        ]
        allocation = _new_records.allocate_local_form_id(
            base_plugin, target_name, requested=form_id
        )
        object_id = int(allocation["objectId"])
        self_slot = len(final_masters)
        new_raw_form_id = ((self_slot & 0xFF) << 24) | object_id
        cell_raw_final = _encode_identity(
            str(cell_identity["origin"]),
            int(cell_identity["objectId"]),
            target_name,
            final_masters,
        )
        if interior:
            world_raw_final = 0
            pathing_grid = None
        else:
            assert world_identity is not None and cell_grid is not None
            world_raw_final = _encode_identity(
                str(world_identity["origin"]),
                int(world_identity["objectId"]),
                target_name,
                final_masters,
            )
            pathing_grid = {"x": int(cell_grid["x"]), "y": int(cell_grid["y"])}
        auto_bounds = explicit_bounds or _auto_bounds(normalized_vertices)
        auto_distances = explicit_max_distances or _auto_max_distances(
            auto_bounds, clean_grid_divisor
        )
        auto_cells = explicit_grid_cells or _auto_grid_cells(
            normalized_vertices,
            normalized_triangles,
            auto_bounds,
            auto_distances,
            clean_grid_divisor,
        )
        nvnm_payload = build_nvnm_payload(
            vertices=normalized_vertices,
            triangles=normalized_triangles,
            edge_links=edge_links_raw,
            pathing_worldspace=world_raw_final,
            pathing_cell=cell_raw_final if interior else None,
            pathing_grid=(pathing_grid["y"], pathing_grid["x"]) if pathing_grid else None,
            pathing_crc=clean_pathing_crc,
            door_triangles=door_triangles_raw,
            cover_triangles=normalized_covers,
            grid_divisor=clean_grid_divisor,
            bounds=auto_bounds,
            max_distances=auto_distances,
            grid_cells=auto_cells,
        )
        decoded_nvnm = parse_nvnm_payload(nvnm_payload)
        subrecords: list[tuple[bytes, bytes]] = []
        if clean_editor_id is not None:
            subrecords.append((b"EDID", clean_editor_id.encode("utf-8") + b"\x00"))
        subrecords.append((NVNM_SIGNATURE, nvnm_payload))
        if base_objects_raw:
            subrecords.append(
                (
                    PNAM_SIGNATURE,
                    b"".join(struct.pack("<I", int(raw)) for raw in base_objects_raw),
                )
            )
        if normalized_preferred:
            subrecords.append(
                (
                    ONAM_SIGNATURE,
                    struct.pack(f"<{len(normalized_preferred)}H", *normalized_preferred),
                )
            )
        if normalized_non:
            subrecords.append(
                (
                    NNAM_SIGNATURE,
                    struct.pack(f"<{len(normalized_non)}H", *normalized_non),
                )
            )
        navi_edge_links = _unique_ints(
            [int(link["navmesh"]) for link in edge_links_raw]
        )
        seen_doors: set[tuple[int, int]] = set()
        navi_doors: list[dict[str, int]] = []
        for door in door_triangles_raw:
            key = (int(door["crc"]), int(door["door"]))
            if key not in seen_doors:
                seen_doors.add(key)
                navi_doors.append({"crc": key[0], "door": key[1]})
        navi_entry = {
            "navmesh": new_raw_form_id,
            "category": 0,
            "center": _vertices_center(decoded_nvnm["vertices"]),
            "preferredMerges": b"\x00\x00\x00\x00",
            "edgeLinks": navi_edge_links,
            "preferredEdgeLinks": [],
            "doorLinks": navi_doors,
            "isIsland": False,
            "pathingCrc": clean_pathing_crc,
            "worldspace": world_raw_final,
            "parentCell": cell_raw_final if interior else None,
            "grid": pathing_grid,
        }
        pathing_expected = {
            "interior": interior,
            "crc": clean_pathing_crc,
            "worldspace": world_raw_final,
            "grid": pathing_grid,
        }
        working = _records.parse_plugin_bytes(base_bytes, name=target_name)
        remapped: list[dict[str, Any]] = []
        if final_masters != base_masters:
            remapped = _remap_existing_for_masters(
                working,
                old_self=len(base_masters),
                new_self=len(final_masters),
                target_name=target_name,
                target_bytes=base_bytes,
            )
            _records._set_masters(working, final_masters)
        new_record = _records.RawRecord(
            signature=NAVM_SIGNATURE,
            flags=0,
            form_id=new_raw_form_id,
            header_tail=_new_records._header_tail(_new_records.DEFAULT_FORM_VERSION),
            data=_new_records._build_record_payload(subrecords),
        )
        placement = _place_navm_in_cell(
            working,
            target_name=target_name,
            cell_origin=str(cell_identity["origin"]),
            cell_object_id=int(cell_identity["objectId"]),
            new_record=new_record,
        )
        navi_raw_id = _encode_identity(
            str(navi_identity["origin"]),
            int(navi_identity["objectId"]),
            target_name,
            final_masters,
        )
        navi_info = _merge_navi_record(
            working,
            target_name=target_name,
            final_masters=final_masters,
            navmesh_raw_id=new_raw_form_id,
            navi_entry=navi_entry,
            navi_identity=navi_identity,
        )
        navi_raw_id = int(navi_info["rawFormId"])
        _records._set_num_records(working)
        final_draft = working.to_bytes()
        verification = _verify_navmesh_draft(
            final_draft,
            target_name=target_name,
            raw_form_id=new_raw_form_id,
            expected_subrecords=subrecords,
            cell_raw_id=cell_raw_final,
            pathing_cell_expected=pathing_expected,
            expected_nvnm=decoded_nvnm,
            navi_raw_id=navi_raw_id,
            expected_navi_entry=navi_entry,
        )
        identity = _identity_for_record(final_draft, target_name, new_raw_form_id)
        final_editor_id = identity.get("editorId")
        cell_info = _cell_link_info(
            _records.parse_plugin_bytes(final_draft, name=target_name),
            cell_raw_final,
            target_name=target_name,
        )
        cell_info["resolution"] = cell_info_base["resolution"]
        if final_masters != base_masters:
            _new_records._remap_plan_entries(
                allocations,
                symbolic_refs,
                prior_operations,
                len(base_masters),
                len(final_masters),
            )
        allocation_entry = {
            "formId": hex32(new_raw_form_id),
            "rawFormId": new_raw_form_id,
            "objectId": hex24(object_id),
            "origin": target_name,
            "plugin": target_name,
            "signature": "NAVM",
            "editorId": final_editor_id,
            "symbol": clean_symbol,
            "source": "raw",
            "template": None,
        }
        allocations.append(allocation_entry)
        if clean_symbol is not None:
            symbolic_refs.append(
                {
                    "symbol": clean_symbol,
                    "formId": hex32(new_raw_form_id),
                    "rawFormId": new_raw_form_id,
                    "objectId": hex24(object_id),
                    "signature": "NAVM",
                    "editorId": final_editor_id,
                    "plugin": target_name,
                    "origin": target_name,
                    "references": [],
                }
            )
        usage_list = list(resolver.usage_list)
        if cell_symbol:
            usage_list.append({"symbol": cell_symbol})
        geometry_report = _geometry_report(
            decoded_nvnm,
            raw_links=edge_links_raw,
            raw_doors=door_triangles_raw,
        )
        geometry_report["verticesInput"] = [
            {"x": vertex[0], "y": vertex[1], "z": vertex[2]}
            for vertex in normalized_vertices[:MAX_REPORT_ITEMS]
        ]
        geometry_report["verticesInputTruncated"] = len(normalized_vertices) > MAX_REPORT_ITEMS
        summary_text = _stage_summary(
            "Create",
            new_raw_form_id,
            final_editor_id,
            cell_info,
            decoded_nvnm["vertices"].__len__(),
            len(decoded_nvnm["triangles"]),
            len(decoded_nvnm["edgeLinks"]),
            navi_info,
        )
        report = {
            "action": "navmesh_create",
            "mode": "raw",
            "targetPath": str(target_path),
            "plugin": target_name,
            "record": identity,
            "signature": "NAVM",
            "formId": hex32(new_raw_form_id),
            "rawFormId": new_raw_form_id,
            "editorId": final_editor_id,
            "symbol": clean_symbol,
            "source": "raw",
            "cell": cell_info,
            "pathingCell": _pathing_cell_report(
                interior=interior,
                cell_raw_id=cell_raw_final,
                worldspace_raw=world_raw_final if not interior else None,
                grid=pathing_grid,
                crc=clean_pathing_crc,
            ),
            "geometry": geometry_report,
            "verticesCount": len(decoded_nvnm["vertices"]),
            "trianglesCount": len(decoded_nvnm["triangles"]),
            "edgeLinksCount": len(decoded_nvnm["edgeLinks"]),
            "doorTrianglesCount": len(decoded_nvnm["doorTriangles"]),
            "coverTrianglesCount": len(decoded_nvnm["coverTriangles"]),
            "baseObjects": [hex32(raw) for raw in base_objects_raw],
            "preferredConnectors": list(normalized_preferred),
            "nonConnectors": list(normalized_non),
            "gridDivisor": clean_grid_divisor,
            "bounds": {"min": list(decoded_nvnm["min"]), "max": list(decoded_nvnm["max"])},
            "maxDistances": [
                float(decoded_nvnm["maxXDistance"]),
                float(decoded_nvnm["maxYDistance"]),
            ],
            "nvnmBytes": len(nvnm_payload),
            "extendedNvnm": len(nvnm_payload) > 0xFFFF,
            "navi": navi_info,
            "placement": placement,
            "mastersBefore": list(base_masters),
            "mastersAfter": final_masters,
            "addedMasters": added_masters,
            "remappedSelfRecords": remapped,
            "formIdAllocations": copy.deepcopy(allocations),
            "symbolicReferences": copy.deepcopy(symbolic_refs),
            "verification": verification,
            "summaryText": summary_text,
        }
        schema_decoded, schema_error, schema_warnings, schema_findings = (
            _schema_findings_for(
                final_draft, target_name, new_raw_form_id, identity
            )
        )
        operation_entry = {
            "op": "navmesh_create",
            "signature": "NAVM",
            "formId": hex32(new_raw_form_id),
            "rawFormId": new_raw_form_id,
            "origin": target_name,
            "objectId": hex24(object_id),
            "editorId": final_editor_id,
            "symbol": clean_symbol,
            "cellFormId": hex32(cell_raw_final),
            "naviFormId": hex32(navi_raw_id),
            "summary": summary_text,
        }
        result = _stage_edit(
            target_path=target_path,
            target_name=target_name,
            existing_plan=existing_plan,
            final_draft=final_draft,
            final_masters=final_masters,
            base_masters=list(base_masters),
            added_masters=added_masters,
            remapped=remapped,
            prior_operations=prior_operations,
            allocations=allocations,
            symbolic_refs=symbolic_refs,
            usage_list=usage_list,
            metadata=metadata,
            report=report,
            preview_key="navmesh",
            operation_entry=operation_entry,
            identity=identity,
            raw_form_id=new_raw_form_id,
            schema_findings=schema_findings,
            schema_warnings=schema_warnings,
            schema_decoded=schema_decoded,
            schema_error=schema_error,
            kind="navmesh_create",
            action="navmesh_create",
            apply=apply,
            force=force,
            home=home,
            workspace=workspace,
        )
        result.update(
            {
                "action": "navmesh_create",
                "navmesh": report,
                "cell": cell_info,
                "mode": "raw",
            }
        )
        for key in (
            "pathingCell",
            "geometry",
            "verticesCount",
            "trianglesCount",
            "edgeLinksCount",
            "doorTrianglesCount",
            "coverTrianglesCount",
            "baseObjects",
            "preferredConnectors",
            "nonConnectors",
            "gridDivisor",
            "bounds",
            "maxDistances",
            "nvnmBytes",
            "extendedNvnm",
            "navi",
            "placement",
            "verification",
        ):
            result[key] = report[key]
        return result


# ---------------------------------------------------------------------------
# Public API: edit
# ---------------------------------------------------------------------------


def _resolve_navm_record_reference(
    plugin: _records.ParsedPlugin,
    *,
    target_name: str,
    value: Any,
    symbolic_refs: list[Any],
) -> tuple[int, _records.RawRecord, str | None]:
    ref = value
    if isinstance(ref, dict):
        for key, item in ref.items():
            canon = _canon(key)
            if canon == "symbol":
                text = str(item).strip()
                ref = text if text.startswith("$") else "$" + text
                break
            if canon in ("formid", "form_id"):
                ref = item
                break
            if canon in ("editorid", "editor_id"):
                ref = str(item)
                break
            if canon in ("reference", "record", "ref"):
                ref = item
                break
    if isinstance(ref, int) and not isinstance(ref, bool):
        raw = ref & 0xFFFFFFFF
        record = next(
            (
                item
                for item in _records._iter_records(plugin.children)
                if item.form_id == raw
            ),
            None,
        )
        if record is None and raw <= 0xFFFFFF:
            local_raw = ((len(plugin.masters) & 0xFF) << 24) | (raw & 0xFFFFFF)
            record = next(
                (
                    item
                    for item in _records._iter_records(plugin.children)
                    if item.form_id == local_raw
                ),
                None,
            )
            if record is not None:
                raw = local_raw
        if record is None:
            raise _error(
                f"NAVM record {hex32(raw)} was not found in {target_name}.",
                "reference_not_found",
                field="record",
                value=value,
            )
        if record.signature != NAVM_SIGNATURE:
            raise _error(
                f"Record {hex32(raw)} is {record.signature.decode('ascii', 'replace')}, not NAVM.",
                "invalid_record_signature",
                field="record",
                value=value,
                signature=record.signature.decode("ascii", "replace"),
            )
        return raw, record, None
    if not isinstance(ref, str):
        raise _error(
            "record must be a NAVM FormID, EditorID, plugin:FormID, or $symbol.",
            "invalid_reference",
            field="record",
        )
    text = ref.strip()
    if not text:
        raise _error("record reference is empty.", "invalid_reference", field="record")
    if text.startswith("$"):
        symbol = text
        entry = next(
            (
                item
                for item in symbolic_refs
                if isinstance(item, dict) and str(item.get("symbol") or "").strip() == symbol
            ),
            None,
        )
        if entry is None:
            raise _error(
                f"NAVM reference {symbol} is not defined in this plan.",
                "unknown_symbol",
                field="record",
                symbol=symbol,
            )
        signature = str(entry.get("signature") or "").upper()
        if signature and signature != "NAVM":
            raise _error(
                f"NAVM reference {symbol} resolves to {signature}, expected NAVM.",
                "invalid_reference_type",
                field="record",
                symbol=symbol,
                signature=signature,
                expected=["NAVM"],
            )
        raw_value = entry.get("rawFormId")
        if not isinstance(raw_value, int) or isinstance(raw_value, bool):
            raw_value = parse_form_id(entry.get("formId")) if entry.get("formId") is not None else None
        if raw_value is None:
            raise _error(
                f"NAVM reference {symbol} does not have a resolved FormID yet.",
                "invalid_reference",
                field="record",
                symbol=symbol,
            )
        raw = int(raw_value) & 0xFFFFFFFF
        record = next(
            (
                item
                for item in _records._iter_records(plugin.children)
                if item.form_id == raw
            ),
            None,
        )
        if record is None:
            raise _error(
                f"NAVM reference {symbol} resolves to {hex32(raw)}, which is not in {target_name}.",
                "reference_not_found",
                field="record",
                symbol=symbol,
                formId=hex32(raw),
            )
        if record.signature != NAVM_SIGNATURE:
            raise _error(
                f"NAVM reference {symbol} resolves to {record.signature.decode('ascii', 'replace')}, not NAVM.",
                "invalid_record_signature",
                field="record",
                symbol=symbol,
                signature=record.signature.decode("ascii", "replace"),
            )
        return raw, record, symbol
    explicit_plugin: str | None = None
    lookup_text = text
    if not text.lower().startswith("formid:") and ":" in text:
        left, right = text.split(":", 1)
        explicit_plugin = left.strip() or None
        lookup_text = right.strip()
    elif text.lower().startswith("formid:"):
        lookup_text = text.split(":", 1)[1].strip()
    parsed = parse_form_id(lookup_text)
    if parsed is not None:
        numeric = int(parsed) & 0xFFFFFFFF
        if explicit_plugin and explicit_plugin.casefold() != target_name.casefold():
            index = _records._master_index(plugin.masters, explicit_plugin)
            if index is None:
                raise _error(
                    f"NAVM reference {text!r} names plugin {explicit_plugin!r}, which is not a master of {target_name}.",
                    "reference_not_found",
                    field="record",
                    value=value,
                    plugin=target_name,
                )
            raw = ((index & 0xFF) << 24) | (numeric & 0xFFFFFF)
        else:
            raw = numeric
        matches = [
            item
            for item in _records._iter_records(plugin.children)
            if item.form_id == raw
        ]
        if not matches and raw <= 0xFFFFFF:
            local_raw = ((len(plugin.masters) & 0xFF) << 24) | (raw & 0xFFFFFF)
            matches = [
                item
                for item in _records._iter_records(plugin.children)
                if item.form_id == local_raw
            ]
        if len(matches) == 1:
            if matches[0].signature != NAVM_SIGNATURE:
                raise _error(
                    f"Record {text!r} is {matches[0].signature.decode('ascii', 'replace')}, not NAVM.",
                    "invalid_record_signature",
                    field="record",
                    value=value,
                    signature=matches[0].signature.decode("ascii", "replace"),
                )
            return int(matches[0].form_id), matches[0], None
        if len(matches) > 1:
            raise _error(
                f"NAVM reference {text!r} matches more than one record.",
                "ambiguous_reference",
                field="record",
                value=value,
            )
        raise _error(
            f"NAVM record {text!r} was not found in {target_name}.",
            "reference_not_found",
            field="record",
            value=value,
            plugin=target_name,
        )
    matches = _find_record_by_editor_id(plugin, lookup_text)
    navm_matches = [item for item in matches if item.signature == NAVM_SIGNATURE]
    if len(navm_matches) == 1:
        return int(navm_matches[0].form_id), navm_matches[0], None
    if len(navm_matches) > 1:
        raise _error(
            f"NAVM EditorID {lookup_text!r} matches more than one record in {target_name}.",
            "ambiguous_reference",
            field="record",
            value=value,
        )
    if matches:
        signature = matches[0].signature.decode("ascii", "replace")
        raise _error(
            f"Record {value!r} is {signature}, not NAVM.",
            "invalid_record_signature",
            field="record",
            value=value,
            signature=signature,
        )
    raise _error(
        f"NAVM record {value!r} was not found in {target_name}.",
        "reference_not_found",
        field="record",
        value=value,
        plugin=target_name,
    )


def _apply_vertex_updates(
    vertices: list[list[float]], updates: Any
) -> list[list[float]]:
    result = [list(vertex) for vertex in vertices]
    if updates is None:
        return result
    if not isinstance(updates, (list, tuple)):
        raise _error(
            "vertex_updates must be a list of vertex update objects.",
            "invalid_vertices",
            field="vertex_updates",
        )
    if len(updates) > MAX_VERTICES:
        raise _error(
            f"vertex_updates can contain at most {MAX_VERTICES} entries; got {len(updates)}.",
            "invalid_vertices",
            field="vertex_updates",
            count=len(updates),
            maximum=MAX_VERTICES,
        )
    for index, item in enumerate(updates):
        label = f"vertex_updates[{index}]"
        if not isinstance(item, dict):
            raise _error(
                f"{label} must be an object with index or position and x, y, z coordinates.",
                "invalid_vertices",
                field=label,
            )
        vertex_index: Any = None
        value: dict[str, Any] = {}
        for key, entry in item.items():
            canon = _canon(key)
            if canon in ("index", "vertex", "vertexindex"):
                vertex_index = entry
            elif canon in ("x", "y", "z"):
                value[canon] = entry
            elif canon in ("position", "coordinate", "coordinates", "vertex"):
                if isinstance(entry, dict):
                    for axis, axis_value in entry.items():
                        axis_canon = _canon(axis)
                        if axis_canon in ("x", "y", "z"):
                            value[axis_canon] = axis_value
                        else:
                            raise _error(
                                f"{label}.position has unknown key {axis!r}.",
                                "invalid_vertices",
                                field=label,
                            )
                elif isinstance(entry, (list, tuple)) and len(entry) == 3:
                    value.update({"x": entry[0], "y": entry[1], "z": entry[2]})
                else:
                    raise _error(
                        f"{label}.position must be a three-number list or x/y/z object.",
                        "invalid_vertices",
                        field=label,
                    )
            else:
                raise _error(
                    f"{label} has unknown key {key!r}. Use index, x, y, z, or position.",
                    "invalid_vertices",
                    field=label,
                    key=str(key),
                )
        if vertex_index is None:
            raise _error(f"{label} requires index.", "invalid_vertices", field=label)
        if set(value) != {"x", "y", "z"}:
            raise _error(
                f"{label} requires x, y, and z coordinates.",
                "invalid_vertices",
                field=label,
            )
        clean_index = _int_value(
            vertex_index,
            f"{label}.index",
            0,
            len(result) - 1,
            "invalid_triangle_index",
        )
        result[clean_index] = [
            _float_value(value["x"], f"{label}.x", "invalid_vertices"),
            _float_value(value["y"], f"{label}.y", "invalid_vertices"),
            _float_value(value["z"], f"{label}.z", "invalid_vertices"),
        ]
    return result


def _apply_triangle_updates(
    triangles: list[dict[str, Any]],
    updates: Any,
    *,
    vertex_count: int,
    edge_count: int,
) -> list[dict[str, Any]]:
    result = [
        {
            "vertices": list(triangle["vertices"]),
            "edges": list(triangle["edges"]),
            "flags": int(triangle["flags"]),
            "coverFlags": int(triangle["coverFlags"]),
        }
        for triangle in triangles
    ]
    if updates is None:
        return result
    if not isinstance(updates, (list, tuple)):
        raise _error(
            "triangle_updates must be a list of triangle update objects.",
            "invalid_triangle",
            field="triangle_updates",
        )
    for index, item in enumerate(updates):
        label = f"triangle_updates[{index}]"
        if not isinstance(item, dict):
            raise _error(
                f"{label} must be an object.",
                "invalid_triangle",
                field=label,
            )
        target_index: Any = None
        vertices_value: Any = None
        edges_value: Any = None
        flags_value: Any = None
        cover_value: Any = None
        for key, entry in item.items():
            canon = _canon(key)
            if canon in ("index", "triangle", "triangleindex"):
                target_index = entry
            elif canon in ("vertices", "verts", "indices"):
                vertices_value = entry
            elif canon in ("edges", "edge", "links", "adjacency"):
                edges_value = entry
            elif canon in ("flags", "triangleflags"):
                flags_value = entry
            elif canon in ("coverflags", "cover", "coverflag"):
                cover_value = entry
            else:
                raise _error(
                    f"{label} has unknown key {key!r}.",
                    "invalid_triangle",
                    field=label,
                    key=str(key),
                )
        if target_index is None:
            raise _error(f"{label} requires index.", "invalid_triangle", field=label)
        clean_index = _int_value(
            target_index,
            f"{label}.index",
            0,
            len(result) - 1,
            "invalid_triangle_index",
        )
        current = result[clean_index]
        if vertices_value is not None:
            if not isinstance(vertices_value, (list, tuple)) or len(vertices_value) != 3:
                raise _error(
                    f"{label}.vertices must contain exactly three vertex indices.",
                    "invalid_triangle",
                    field=label,
                )
            current["vertices"] = [
                _int_value(
                    entry,
                    f"{label}.vertices[{corner}]",
                    0,
                    0x7FFF,
                    "invalid_triangle",
                )
                for corner, entry in enumerate(vertices_value)
            ]
            for corner, vertex_index in enumerate(current["vertices"]):
                if vertex_index >= vertex_count:
                    raise _error(
                        f"Triangle {clean_index} vertex {corner} index {vertex_index} is outside the vertex range 0 to {vertex_count - 1}.",
                        "invalid_triangle_index",
                        triangle=clean_index,
                        corner=corner,
                        vertexIndex=vertex_index,
                        vertexCount=vertex_count,
                    )
        if edges_value is not None:
            if not isinstance(edges_value, (list, tuple)) or len(edges_value) != 3:
                raise _error(
                    f"{label}.edges must contain exactly three edge link indices.",
                    "invalid_edge_link_index",
                    field=label,
                )
            current["edges"] = [
                _int_value(
                    entry,
                    f"{label}.edges[{corner}]",
                    -1,
                    0x7FFF,
                    "invalid_edge_link_index",
                )
                for corner, entry in enumerate(edges_value)
            ]
            for corner, edge_index in enumerate(current["edges"]):
                if edge_index >= edge_count:
                    raise _error(
                        f"Triangle {clean_index} edge {corner} links to edge index {edge_index}, outside the edge link range 0 to {edge_count - 1} (or -1).",
                        "invalid_edge_link_index",
                        triangle=clean_index,
                        edge=corner,
                        edgeLinkIndex=edge_index,
                        edgeLinkCount=edge_count,
                    )
            if flags_value is None:
                current["flags"] = int(current["flags"]) & ~0x0007
                for bit, edge_index in zip(TRIANGLE_FLAG_EDGE_BITS, current["edges"]):
                    if edge_index >= 0:
                        current["flags"] |= bit
        elif flags_value is not None:
            pass
        if flags_value is not None:
            current["flags"] = _int_value(
                flags_value, f"{label}.flags", 0, 0xFFFF, "invalid_triangle"
            )
        if cover_value is not None:
            current["coverFlags"] = _int_value(
                cover_value, f"{label}.cover_flags", 0, 0xFFFF, "invalid_triangle"
            )
    return result


def _parse_navm_components(
    record: _records.RawRecord,
) -> dict[str, Any]:
    subrecords = _raw_subrecords(record)
    edid = None
    nvnm_payload = None
    pnam_payload = None
    onam_payload = None
    nnam_payload = None
    unknown: list[tuple[bytes, bytes]] = []
    for signature, payload in subrecords:
        if signature == b"EDID":
            edid = payload
        elif signature == NVNM_SIGNATURE:
            if nvnm_payload is not None:
                raise _error(
                    f"NAVM record {hex32(record.form_id)} has more than one NVNM subrecord.",
                    "invalid_navm_record",
                    formId=hex32(record.form_id),
                )
            nvnm_payload = payload
        elif signature == PNAM_SIGNATURE:
            pnam_payload = payload
        elif signature == ONAM_SIGNATURE:
            onam_payload = payload
        elif signature == NNAM_SIGNATURE:
            nnam_payload = payload
        elif signature not in KNOWN_NAVM_SUBRECORDS:
            unknown.append((signature, payload))
    if nvnm_payload is None:
        raise _error(
            f"NAVM record {hex32(record.form_id)} is missing the NVNM geometry subrecord.",
            "invalid_navm_record",
            formId=hex32(record.form_id),
            subrecord="NVNM",
        )

    def parse_formid_array(payload: bytes | None, label: str) -> list[int]:
        if payload is None:
            return []
        if len(payload) % 4 != 0:
            raise _error(
                f"{label} payload length {len(payload)} is not a multiple of 4.",
                "invalid_navm_record",
                subrecord=label,
            )
        return [
            int(struct.unpack_from("<I", payload, offset)[0])
            for offset in range(0, len(payload), 4)
        ]

    def parse_word_array(payload: bytes | None, label: str) -> list[int]:
        if payload is None:
            return []
        if len(payload) % 2 != 0:
            raise _error(
                f"{label} payload length {len(payload)} is not a multiple of 2.",
                "invalid_navm_record",
                subrecord=label,
            )
        return [
            int(struct.unpack_from("<H", payload, offset)[0])
            for offset in range(0, len(payload), 2)
        ]

    parsed = parse_nvnm_payload(nvnm_payload)
    return {
        "edid": edid,
        "subrecords": subrecords,
        "unknown": unknown,
        "nvnmPayload": nvnm_payload,
        "parsed": parsed,
        "baseObjects": parse_formid_array(pnam_payload, "PNAM"),
        "preferredConnectors": parse_word_array(onam_payload, "ONAM"),
        "nonConnectors": parse_word_array(nnam_payload, "NNAM"),
    }


def edit_navmesh(
    target: str | Path,
    record: Any = None,
    *,
    cell: Any = None,
    vertices: Any = None,
    vertex_updates: Any = None,
    triangles: Any = None,
    triangle_updates: Any = None,
    edge_links: Any = None,
    adjacency: Any = None,
    door_triangles: Any = None,
    cover_triangles: Any = None,
    base_objects: Any = None,
    preferred_connectors: Any = None,
    non_connectors: Any = None,
    grid_divisor: Any = None,
    bounds: Any = None,
    max_distances: Any = None,
    grid_cells: Any = None,
    pathing_crc: Any = None,
    preferred_edge_links: Any = None,
    plan_id: str | None = None,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    resolve_form_id: Callable[[Any], Any] | None = None,
    lookup_record: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Edit an existing NAVM record's vertices, triangles, adjacency, or metadata.

    Pass record to select a NAVM by FormID, EditorID, or plan symbol, or pass
    cell to select the single NAVM linked to that cell. Changes preview by
    default and apply once with apply=True. Topology is validated after all
    edits and before any plan is staged or any file is written.
    """
    _normalize_common_flags(apply, force, allow_official_master)
    if edge_links is not None and adjacency is not None:
        raise _error(
            "Pass either edge_links or adjacency, not both.",
            "invalid_edge_link",
        )
    requested_fields = [
        vertices,
        vertex_updates,
        triangles,
        triangle_updates,
        edge_links if edge_links is not None else adjacency,
        door_triangles,
        cover_triangles,
        base_objects,
        preferred_connectors,
        non_connectors,
        grid_divisor,
        bounds,
        max_distances,
        grid_cells,
        pathing_crc,
        preferred_edge_links,
    ]
    if all(item is None for item in requested_fields):
        raise _error(
            "No navmesh edits were requested.",
            "invalid_edit",
        )
    if record is None and cell is None:
        raise _error(
            "Navmesh edit requires a record or cell reference.",
            "missing_navmesh_ref",
        )
    normalized_vertices = (
        _normalize_vertices(vertices) if vertices is not None else None
    )
    normalized_triangles = (
        _normalize_triangles(triangles) if triangles is not None else None
    )
    if vertex_updates is not None and not isinstance(vertex_updates, (list, tuple)):
        raise _error(
            "vertex_updates must be a list of vertex update objects.",
            "invalid_vertices",
            field="vertex_updates",
        )
    if triangle_updates is not None and not isinstance(triangle_updates, (list, tuple)):
        raise _error(
            "triangle_updates must be a list of triangle update objects.",
            "invalid_triangle",
            field="triangle_updates",
        )
    new_edge_specs = (
        _normalize_edge_links(edge_links if edge_links is not None else adjacency)
        if (edge_links is not None or adjacency is not None)
        else None
    )
    new_door_specs = (
        _normalize_door_triangles(door_triangles) if door_triangles is not None else None
    )
    new_cover_triangles = (
        _normalize_cover_triangles(cover_triangles)
        if cover_triangles is not None
        else None
    )
    new_base_objects = (
        _normalize_base_objects(base_objects) if base_objects is not None else None
    )
    new_preferred_connectors = (
        _normalize_connectors(preferred_connectors, "preferred_connectors")
        if preferred_connectors is not None
        else None
    )
    new_non_connectors = (
        _normalize_connectors(non_connectors, "non_connectors")
        if non_connectors is not None
        else None
    )
    clean_grid_divisor = (
        _normalize_grid_divisor(grid_divisor) if grid_divisor is not None else None
    )
    explicit_bounds = _parse_bounds(bounds) if bounds is not None else None
    explicit_max_distances = (
        _parse_max_distances(max_distances) if max_distances is not None else None
    )
    explicit_grid_cells = _parse_grid_cells(grid_cells) if grid_cells is not None else None
    clean_pathing_crc = (
        _int_value(pathing_crc, "pathing_crc", 0, 0xFFFFFFFF, "invalid_navmesh")
        if pathing_crc is not None
        else None
    )
    preferred_edge_specs: list[Any] | None = None
    if preferred_edge_links is not None:
        if not isinstance(preferred_edge_links, (list, tuple)):
            raise _error(
                "preferred_edge_links must be a list of navmesh references.",
                "invalid_reference",
                field="preferred_edge_links",
            )
        preferred_edge_specs = list(preferred_edge_links)
    lookup = resolve_form_id or lookup_record

    with EDIT_LOCK:
        context = _load_plan_context(
            target,
            plan_id=plan_id,
            home=home,
            workspace=workspace,
            allow_official_master=allow_official_master,
        )
        target_path = context["target_path"]
        target_name = context["target_name"]
        existing_plan = context["existing_plan"]
        base_bytes = context["base_bytes"]
        base_plugin = context["base_plugin"]
        base_masters = context["base_masters"]
        prior_operations = context["prior_operations"]
        allocations = context["allocations"]
        symbolic_refs = context["symbolic_refs"]
        metadata = context["metadata"]

        target_symbol: str | None = None
        cell_symbol: str | None = None
        explicit_cell_raw: int | None = None
        if cell is not None:
            explicit_cell_raw, _cell_record, cell_symbol = _resolve_cell_reference(
                base_plugin,
                target_name=target_name,
                value=cell,
                symbolic_refs=symbolic_refs,
            )
            _cell_link_info(base_plugin, explicit_cell_raw, target_name=target_name)
        target_raw_base: int | None = None
        target_record_base: _records.RawRecord | None = None
        linked_cell_raw: int | None = None
        if record is not None:
            target_raw_base, target_record_base, target_symbol = _resolve_navm_record_reference(
                base_plugin,
                target_name=target_name,
                value=record,
                symbolic_refs=symbolic_refs,
            )
            (
                linked_cell_raw,
                _linked_record,
                _ancestors,
                cell_info_before,
            ) = _linked_cell_for_navm(
                base_plugin, target_raw_base, target_name=target_name
            )
            if explicit_cell_raw is not None and explicit_cell_raw != linked_cell_raw:
                raise _error(
                    f"NAVM record {hex32(target_raw_base)} is linked to cell {hex32(linked_cell_raw)}, not cell {hex32(explicit_cell_raw)}.",
                    "invalid_cell_link",
                    reason="cell_mismatch",
                    formId=hex32(target_raw_base),
                    cellFormId=hex32(explicit_cell_raw),
                    linkedCellFormId=hex32(linked_cell_raw),
                )
        else:
            assert explicit_cell_raw is not None
            linked_cell_raw = explicit_cell_raw
            cell_info_before = _cell_link_info(
                base_plugin, linked_cell_raw, target_name=target_name
            )
            label = _cell_group_label(linked_cell_raw)
            cell_found = _find_cell_path(base_plugin, linked_cell_raw)
            assert cell_found is not None
            parent_children = cell_found[2]
            cell_children = next(
                (
                    child
                    for child in parent_children
                    if isinstance(child, _records.RawGroup)
                    and child.group_type == CELL_CHILDREN_GROUP_TYPE
                    and child.label == label
                ),
                None,
            )
            temp_group = (
                next(
                    (
                        child
                        for child in cell_children.children
                        if isinstance(child, _records.RawGroup)
                        and child.group_type == TEMPORARY_CHILDREN_GROUP_TYPE
                        and child.label == label
                    ),
                    None,
                )
                if cell_children is not None
                else None
            )
            navms = (
                [
                    child
                    for child in temp_group.children
                    if isinstance(child, _records.RawRecord)
                    and child.signature == NAVM_SIGNATURE
                ]
                if temp_group is not None
                else []
            )
            if not navms:
                raise _error(
                    f"Cell {hex32(linked_cell_raw)} has no linked NAVM record.",
                    "navmesh_not_found",
                    cellFormId=hex32(linked_cell_raw),
                )
            if len(navms) > 1:
                raise _error(
                    f"Cell {hex32(linked_cell_raw)} has more than one linked NAVM record; pass record to choose one.",
                    "ambiguous_navmesh",
                    cellFormId=hex32(linked_cell_raw),
                    navmeshFormIds=[hex32(item.form_id) for item in navms],
                )
            target_raw_base = int(navms[0].form_id)
            target_record_base = navms[0]
        assert target_raw_base is not None and target_record_base is not None
        assert linked_cell_raw is not None
        target_origin, target_object_id = _record_origin_object(
            target_record_base, base_plugin, target_name
        )
        cell_info_base = _cell_link_info(
            base_plugin, linked_cell_raw, target_name=target_name
        )
        interior = bool(cell_info_base["interior"])
        cell_identity = cell_info_base["identity"]
        world_identity = (
            cell_info_base["worldspace"]["identity"]
            if cell_info_base.get("worldspace") is not None
            else None
        )
        cell_grid = cell_info_base.get("grid")

        resolver = _AuthoringResolver(
            draft_bytes=base_bytes,
            target_name=target_name,
            base_masters=base_masters,
            symbolic_refs=symbolic_refs,
            lookup=lookup,
            error_cls=NavmeshError,
        )
        edge_canonical_specs: list[dict[str, Any]] | None = None
        if new_edge_specs is not None:
            edge_canonical_specs = []
            for spec in new_edge_specs:
                edge_canonical_specs.append(
                    {
                        "index": int(spec["index"]),
                        "type": int(spec["type"]),
                        "triangle": int(spec["triangle"]),
                        "navmeshRef": spec["navmeshRef"],
                        "canonical": resolver.resolve(spec["navmeshRef"]),
                    }
                )
            _resolve_canonical_refs(
                resolver,
                edge_canonical_specs,
                field="edge_links",
                expected_signatures=frozenset({"NAVM"}),
                canonical_key="canonical",
            )
        door_specs: list[dict[str, Any]] | None = None
        if new_door_specs is not None:
            door_specs = []
            for spec in new_door_specs:
                canonical = resolver.resolve(spec["doorRef"])
                signature = canonical.get("signature")
                if signature is not None and str(signature).upper() != "REFR":
                    raise _error(
                        f"Door triangle {spec['index']} reference {spec['doorRef']!r} resolves to {str(signature).upper()}, expected REFR.",
                        "invalid_reference_type",
                        field="door_triangles",
                        value=spec["doorRef"],
                        signature=str(signature).upper(),
                        expected=["REFR"],
                    )
                door_specs.append({**spec, "canonical": canonical})
        base_object_specs: list[dict[str, Any]] | None = None
        if new_base_objects is not None:
            base_object_specs = []
            for index, raw_ref in enumerate(new_base_objects):
                canonical = resolver.resolve(raw_ref)
                signature = canonical.get("signature")
                if signature is not None and str(signature).upper() not in BASE_OBJECT_SIGNATURES:
                    raise _error(
                        f"Base object {index} reference {raw_ref!r} resolves to {str(signature).upper()}, expected CONT, FURN, NULL, STAT, or TREE.",
                        "invalid_reference_type",
                        field="base_objects",
                        value=raw_ref,
                        signature=str(signature).upper(),
                        expected=sorted(BASE_OBJECT_SIGNATURES),
                    )
                base_object_specs.append(
                    {"index": index, "ref": raw_ref, "canonical": canonical}
                )
        preferred_edge_canonicals: list[dict[str, Any]] | None = None
        if preferred_edge_specs is not None:
            preferred_edge_canonicals = []
            for index, spec in enumerate(preferred_edge_specs):
                canonical = resolver.resolve(spec)
                signature = canonical.get("signature")
                if signature is not None and str(signature).upper() != "NAVM":
                    raise _error(
                        f"preferred_edge_links[{index}] reference {spec!r} resolves to {str(signature).upper()}, expected NAVM.",
                        "invalid_reference_type",
                        field="preferred_edge_links",
                        value=spec,
                        signature=str(signature).upper(),
                        expected=["NAVM"],
                    )
                preferred_edge_canonicals.append(canonical)
        navi_identity = _navigate_navi_identity(
            base_plugin,
            target_name=target_name,
            resolver=resolver,
        )
        resolver.finalize()
        final_masters = list(resolver.final_masters)
        added_masters = list(resolver.added_masters)
        if len(final_masters) > 0xFF:
            raise _error(
                "Target plugin has too many masters to store a FormID.",
                "form_id_overflow",
                plugin=target_name,
                masters=len(final_masters),
            )
        self_slot = len(final_masters)
        target_raw_final = _encode_identity(
            target_origin, target_object_id, target_name, final_masters
        )
        cell_raw_final = _encode_identity(
            str(cell_identity["origin"]),
            int(cell_identity["objectId"]),
            target_name,
            final_masters,
        )
        if interior:
            world_raw_final = 0
            pathing_grid = None
        else:
            assert world_identity is not None and cell_grid is not None
            world_raw_final = _encode_identity(
                str(world_identity["origin"]),
                int(world_identity["objectId"]),
                target_name,
                final_masters,
            )
            pathing_grid = {"x": int(cell_grid["x"]), "y": int(cell_grid["y"])}

        working = _records.parse_plugin_bytes(base_bytes, name=target_name)
        remapped: list[dict[str, Any]] = []
        if final_masters != base_masters:
            remapped = _remap_existing_for_masters(
                working,
                old_self=len(base_masters),
                new_self=len(final_masters),
                target_name=target_name,
                target_bytes=base_bytes,
            )
            _records._set_masters(working, final_masters)
        target_record = next(
            (
                item
                for item in _records._iter_records(working.children)
                if item.signature == NAVM_SIGNATURE and item.form_id == target_raw_final
            ),
            None,
        )
        if target_record is None:
            raise _error(
                f"NAVM record {hex32(target_raw_final)} is missing from the working plugin.",
                "record_not_found",
                formId=hex32(target_raw_final),
            )
        before_components = _parse_navm_components(target_record)
        before_parsed = before_components["parsed"]
        # Verify the existing pathing cell matches the linked cell.
        if interior:
            if before_parsed["worldspace"] != 0 or before_parsed["parentCell"] != cell_raw_final:
                raise _error(
                    f"NAVM record {hex32(target_raw_final)} pathing cell does not match linked interior cell {hex32(cell_raw_final)}.",
                    "invalid_cell_link",
                    reason="pathing_mismatch",
                    formId=hex32(target_raw_final),
                    cellFormId=hex32(cell_raw_final),
                )
        else:
            if before_parsed["worldspace"] != world_raw_final or before_parsed["grid"] != {
                "x": int(pathing_grid["x"]),
                "y": int(pathing_grid["y"]),
            }:
                raise _error(
                    f"NAVM record {hex32(target_raw_final)} pathing cell does not match linked exterior cell worldspace or grid.",
                    "invalid_cell_link",
                    reason="pathing_mismatch",
                    formId=hex32(target_raw_final),
                    cellFormId=hex32(cell_raw_final),
                    worldspaceFormId=hex32(world_raw_final),
                )
        geometry_changed = False
        final_vertices = normalized_vertices if normalized_vertices is not None else [
            list(vertex) for vertex in before_parsed["vertices"]
        ]
        if normalized_vertices is not None:
            geometry_changed = True
        if vertex_updates is not None:
            final_vertices = _apply_vertex_updates(final_vertices, vertex_updates)
            geometry_changed = True
        final_edge_links: list[dict[str, Any]]
        if edge_canonical_specs is not None:
            final_edge_links, edge_triangle_counts = _validate_edge_targets(
                edge_canonical_specs,
                base_plugin=base_plugin,
                target_name=target_name,
                final_masters=final_masters,
                resolver=resolver,
                current_navm_raw=target_raw_final,
            )
            del edge_triangle_counts
        else:
            final_edge_links = [
                {
                    "type": int(link["type"]),
                    "navmesh": int(link["navmesh"]),
                    "triangle": int(link["triangle"]),
                }
                for link in before_parsed["edgeLinks"]
            ]
            # If masters changed, the record was remapped; re-parse raw links if needed.
            if remapped:
                final_edge_links = [
                    {
                        "type": int(link["type"]),
                        "navmesh": int(link["navmesh"]),
                        "triangle": int(link["triangle"]),
                    }
                    for link in before_parsed["edgeLinks"]
                ]
        if normalized_triangles is not None:
            final_triangles = _normalize_triangles(normalized_triangles)
            geometry_changed = True
        else:
            final_triangles = [
                {
                    "vertices": list(triangle["vertices"]),
                    "edges": list(triangle["edges"]),
                    "flags": int(triangle["flags"]),
                    "coverFlags": int(triangle["coverFlags"]),
                }
                for triangle in before_parsed["triangles"]
            ]
        if normalized_triangles is not None:
            for triangle in final_triangles:
                for corner, edge_index in enumerate(triangle["edges"]):
                    if edge_index != -1 and not 0 <= edge_index < len(final_edge_links):
                        raise _error(
                            f"Triangle edge index {edge_index} is outside the edge link range 0 to {len(final_edge_links) - 1} (or -1).",
                            "invalid_edge_link_index",
                            corner=corner,
                            edgeLinkIndex=edge_index,
                            edgeLinkCount=len(final_edge_links),
                        )
        if triangle_updates is not None:
            final_triangles = _apply_triangle_updates(
                final_triangles,
                triangle_updates,
                vertex_count=len(final_vertices),
                edge_count=len(final_edge_links),
            )
            geometry_changed = True
        # Keep triangle edge flags in range after edge link replacement.
        if triangle_updates is None and normalized_triangles is None:
            for triangle_index, triangle in enumerate(final_triangles):
                for corner, edge_index in enumerate(triangle["edges"]):
                    if edge_index != -1 and not 0 <= edge_index < len(final_edge_links):
                        raise _error(
                            f"Triangle {triangle_index} edge {corner} links to edge index {edge_index}, outside the edge link range 0 to {len(final_edge_links) - 1} (or -1).",
                            "invalid_edge_link_index",
                            triangle=triangle_index,
                            edge=corner,
                            edgeLinkIndex=edge_index,
                            edgeLinkCount=len(final_edge_links),
                        )
        final_doors: list[dict[str, Any]]
        if door_specs is not None:
            final_doors = [
                {
                    "triangle": int(spec["triangle"]),
                    "crc": int(spec["crc"]),
                    "door": resolver.encode(spec["canonical"]),
                    "input": spec["doorRef"],
                }
                for spec in door_specs
            ]
        else:
            final_doors = [
                {
                    "triangle": int(door["triangle"]),
                    "crc": int(door["crc"]),
                    "door": int(door["door"]),
                }
                for door in before_parsed["doorTriangles"]
            ]
        final_cover_triangles = (
            list(new_cover_triangles)
            if new_cover_triangles is not None
            else list(before_parsed["coverTriangles"])
        )
        final_base_objects = (
            [resolver.encode(spec["canonical"]) for spec in base_object_specs]
            if base_object_specs is not None
            else list(before_components["baseObjects"])
        )
        final_preferred_connectors = (
            list(new_preferred_connectors)
            if new_preferred_connectors is not None
            else list(before_components["preferredConnectors"])
        )
        final_non_connectors = (
            list(new_non_connectors)
            if new_non_connectors is not None
            else list(before_components["nonConnectors"])
        )
        _validate_connectors(final_preferred_connectors, final_vertices, "preferred_connectors")
        _validate_connectors(final_non_connectors, final_vertices, "non_connectors")
        final_divisor = (
            clean_grid_divisor
            if clean_grid_divisor is not None
            else int(before_parsed["gridDivisor"])
        )
        if explicit_grid_cells is not None and len(explicit_grid_cells) != final_divisor * final_divisor:
            raise _error(
                f"grid_cells must contain {final_divisor * final_divisor} cells for grid_divisor {final_divisor}; got {len(explicit_grid_cells)}.",
                "invalid_grid",
                divisor=final_divisor,
                cellCount=len(explicit_grid_cells),
            )
        metadata_changed = any(
            item is not None
            for item in (
                clean_grid_divisor,
                explicit_bounds,
                explicit_max_distances,
                explicit_grid_cells,
            )
        )
        final_crc = (
            clean_pathing_crc
            if clean_pathing_crc is not None
            else int(before_parsed["pathingCrc"])
        )
        edge_target_counts = _validate_edge_targets_in_working(
            final_edge_links,
            working=working,
            target_name=target_name,
            final_masters=final_masters,
            current_raw_id=target_raw_final,
            current_triangle_count=len(final_triangles),
        )
        _validate_geometry(
            final_vertices,
            final_triangles,
            final_edge_links,
            final_doors,
            final_cover_triangles,
            edge_link_triangle_counts=edge_target_counts,
        )
        if explicit_bounds is not None:
            final_bounds = explicit_bounds
        elif geometry_changed or clean_grid_divisor is not None:
            final_bounds = _auto_bounds(final_vertices)
        else:
            final_bounds = {
                "min": list(before_parsed["min"]),
                "max": list(before_parsed["max"]),
            }
        if explicit_max_distances is not None:
            final_distances = explicit_max_distances
        elif geometry_changed or clean_grid_divisor is not None or explicit_bounds is not None:
            final_distances = _auto_max_distances(final_bounds, final_divisor)
        else:
            final_distances = [
                float(before_parsed["maxXDistance"]),
                float(before_parsed["maxYDistance"]),
            ]
        if explicit_grid_cells is not None:
            final_grid_cells = explicit_grid_cells
        elif (
            geometry_changed
            or clean_grid_divisor is not None
            or explicit_bounds is not None
            or explicit_max_distances is not None
        ):
            final_grid_cells = _auto_grid_cells(
                final_vertices,
                final_triangles,
                final_bounds,
                final_distances,
                final_divisor,
            )
        else:
            final_grid_cells = [list(cell) for cell in before_parsed["gridCells"]]
        nvnm_payload = build_nvnm_payload(
            vertices=final_vertices,
            triangles=final_triangles,
            edge_links=final_edge_links,
            pathing_worldspace=world_raw_final,
            pathing_cell=cell_raw_final if interior else None,
            pathing_grid=(pathing_grid["y"], pathing_grid["x"]) if pathing_grid else None,
            pathing_crc=final_crc,
            door_triangles=final_doors,
            cover_triangles=final_cover_triangles,
            grid_divisor=final_divisor,
            bounds=final_bounds,
            max_distances=final_distances,
            grid_cells=final_grid_cells,
        )
        decoded_nvnm = parse_nvnm_payload(nvnm_payload)
        rebuilt_subrecords: list[tuple[bytes, bytes]] = []
        if before_components.get("edid") is not None:
            rebuilt_subrecords.append((b"EDID", before_components["edid"]))
        rebuilt_subrecords.append((NVNM_SIGNATURE, nvnm_payload))
        if final_base_objects:
            rebuilt_subrecords.append(
                (
                    PNAM_SIGNATURE,
                    b"".join(struct.pack("<I", int(raw)) for raw in final_base_objects),
                )
            )
        if final_preferred_connectors:
            rebuilt_subrecords.append(
                (
                    ONAM_SIGNATURE,
                    struct.pack(f"<{len(final_preferred_connectors)}H", *final_preferred_connectors),
                )
            )
        if final_non_connectors:
            rebuilt_subrecords.append(
                (
                    NNAM_SIGNATURE,
                    struct.pack(f"<{len(final_non_connectors)}H", *final_non_connectors),
                )
            )
        rebuilt_subrecords.extend(before_components["unknown"])
        if len(decoded_nvnm["vertices"]) > MAX_VERTICES:
            raise _error("Too many vertices.", "invalid_topology")
        target_record.data = _new_records._build_record_payload(rebuilt_subrecords)
        target_record.flags = int(target_record.flags) & ~_records.COMPRESSED_FLAG
        # Locate existing NAVI entry to preserve its category, merge flags, and preferred links.
        existing_navi_entry: dict[str, Any] | None = None
        navi_found = next(
            (
                entry
                for entry in _find_navi_records(working)
                if entry[0].form_id
                == _encode_identity(
                    str(navi_identity["origin"]),
                    int(navi_identity["objectId"]),
                    target_name,
                    final_masters,
                )
            ),
            None,
        )
        if navi_found is None and len(_find_navi_records(working)) == 1:
            navi_found = _find_navi_records(working)[0]
        if navi_found is not None:
            for signature, payload in _raw_subrecords(navi_found[0]):
                if signature != NVMI_SIGNATURE:
                    continue
                try:
                    parsed_entry = _parse_nvmi_entry(payload)
                except NavmeshError:
                    continue
                if parsed_entry["navmesh"] == target_raw_final:
                    existing_navi_entry = parsed_entry
                    break
        if preferred_edge_canonicals is not None:
            navi_preferred_links = [
                resolver.encode(canonical)
                for canonical in preferred_edge_canonicals
            ]
        elif existing_navi_entry is not None:
            navi_preferred_links = list(existing_navi_entry["preferredEdgeLinks"])
        else:
            navi_preferred_links = []
        navi_edge_links = _unique_ints(
            [int(link["navmesh"]) for link in final_edge_links]
        )
        seen_doors: set[tuple[int, int]] = set()
        navi_doors: list[dict[str, int]] = []
        for door in final_doors:
            key = (int(door["crc"]), int(door["door"]))
            if key not in seen_doors:
                seen_doors.add(key)
                navi_doors.append({"crc": key[0], "door": key[1]})
        navi_entry = {
            "navmesh": target_raw_final,
            "category": (
                int(existing_navi_entry["category"])
                if existing_navi_entry is not None
                else 0
            ),
            "center": _vertices_center(decoded_nvnm["vertices"]),
            "preferredMerges": (
                bytes(existing_navi_entry["preferredMerges"])
                if existing_navi_entry is not None
                else b"\x00\x00\x00\x00"
            ),
            "edgeLinks": navi_edge_links,
            "preferredEdgeLinks": navi_preferred_links,
            "doorLinks": navi_doors,
            "isIsland": False,
            "pathingCrc": final_crc,
            "worldspace": world_raw_final,
            "parentCell": cell_raw_final if interior else None,
            "grid": pathing_grid,
        }
        pathing_expected = {
            "interior": interior,
            "crc": final_crc,
            "worldspace": world_raw_final,
            "grid": pathing_grid,
        }
        navi_info = _merge_navi_record(
            working,
            target_name=target_name,
            final_masters=final_masters,
            navmesh_raw_id=target_raw_final,
            navi_entry=navi_entry,
            navi_identity=navi_identity,
        )
        navi_raw_id = int(navi_info["rawFormId"])
        _records._set_num_records(working)
        final_draft = working.to_bytes()
        verification = _verify_navmesh_draft(
            final_draft,
            target_name=target_name,
            raw_form_id=target_raw_final,
            expected_subrecords=rebuilt_subrecords,
            cell_raw_id=cell_raw_final,
            pathing_cell_expected=pathing_expected,
            expected_nvnm=decoded_nvnm,
            navi_raw_id=navi_raw_id,
            expected_navi_entry=navi_entry,
        )
        identity = _identity_for_record(final_draft, target_name, target_raw_final)
        cell_info = _cell_link_info(
            _records.parse_plugin_bytes(final_draft, name=target_name),
            cell_raw_final,
            target_name=target_name,
        )
        cell_info["resolution"] = (
            {"symbol": cell_symbol} if cell_symbol else {"source": "draft"}
        )
        changed_parts: list[str] = []
        if normalized_vertices is not None:
            changed_parts.append("vertices replaced")
        if vertex_updates is not None:
            changed_parts.append(f"{len(vertex_updates)} vertex update(s)")
        if normalized_triangles is not None:
            changed_parts.append("triangles replaced")
        if triangle_updates is not None:
            changed_parts.append(f"{len(triangle_updates)} triangle update(s)")
        if edge_canonical_specs is not None:
            changed_parts.append("edge links replaced")
        if door_specs is not None:
            changed_parts.append("door triangles replaced")
        if new_cover_triangles is not None:
            changed_parts.append("cover triangles replaced")
        if base_object_specs is not None:
            changed_parts.append("base objects replaced")
        if new_preferred_connectors is not None:
            changed_parts.append("preferred connectors replaced")
        if new_non_connectors is not None:
            changed_parts.append("non connectors replaced")
        if clean_grid_divisor is not None or metadata_changed:
            changed_parts.append("grid metadata updated")
        if clean_pathing_crc is not None:
            changed_parts.append(f"pathing CRC set to {clean_pathing_crc}")
        if preferred_edge_canonicals is not None:
            changed_parts.append("NAVI preferred edge links updated")
        if added_masters:
            changed_parts.append(f"added masters {', '.join(added_masters)}")
        changed = (
            rebuilt_subrecords != before_components["subrecords"]
            or final_masters != base_masters
            or preferred_edge_canonicals is not None
        )
        if final_masters != base_masters:
            _new_records._remap_plan_entries(
                allocations,
                symbolic_refs,
                prior_operations,
                len(base_masters),
                len(final_masters),
            )
        geometry_report = _geometry_report(
            decoded_nvnm,
            raw_links=final_edge_links,
            raw_doors=final_doors,
        )
        if not changed:
            summary_text = (
                f"Edit NAVM {hex32(target_raw_final)}: no visible change."
            )
        else:
            summary_text = _stage_summary(
                "Edit",
                target_raw_final,
                identity.get("editorId"),
                cell_info,
                len(decoded_nvnm["vertices"]),
                len(decoded_nvnm["triangles"]),
                len(decoded_nvnm["edgeLinks"]),
                navi_info,
            )
            if changed_parts:
                summary_text = summary_text.rstrip(".") + ": " + "; ".join(changed_parts) + "."
        before_geometry = _geometry_report(before_parsed)
        before_geometry["vertices"] = before_geometry["vertices"][:MAX_REPORT_ITEMS]
        report = {
            "action": "navmesh_edit",
            "mode": "raw",
            "targetPath": str(target_path),
            "plugin": target_name,
            "record": identity,
            "signature": "NAVM",
            "formId": hex32(target_raw_final),
            "rawFormId": target_raw_final,
            "editorId": identity.get("editorId"),
            "symbol": target_symbol,
            "cell": cell_info,
            "pathingCell": _pathing_cell_report(
                interior=interior,
                cell_raw_id=cell_raw_final,
                worldspace_raw=world_raw_final if not interior else None,
                grid=pathing_grid,
                crc=final_crc,
            ),
            "geometry": geometry_report,
            "geometryBefore": before_geometry,
            "verticesCount": len(decoded_nvnm["vertices"]),
            "trianglesCount": len(decoded_nvnm["triangles"]),
            "edgeLinksCount": len(decoded_nvnm["edgeLinks"]),
            "doorTrianglesCount": len(decoded_nvnm["doorTriangles"]),
            "coverTrianglesCount": len(decoded_nvnm["coverTriangles"]),
            "baseObjects": [hex32(raw) for raw in final_base_objects],
            "preferredConnectors": list(final_preferred_connectors),
            "nonConnectors": list(final_non_connectors),
            "gridDivisor": final_divisor,
            "bounds": {"min": list(decoded_nvnm["min"]), "max": list(decoded_nvnm["max"])},
            "maxDistances": [
                float(decoded_nvnm["maxXDistance"]),
                float(decoded_nvnm["maxYDistance"]),
            ],
            "nvnmBytes": len(nvnm_payload),
            "extendedNvnm": len(nvnm_payload) > 0xFFFF,
            "navi": navi_info,
            "mastersBefore": list(base_masters),
            "mastersAfter": final_masters,
            "addedMasters": added_masters,
            "remappedSelfRecords": remapped,
            "changed": changed,
            "changes": {
                "summary": list(changed_parts),
                "before": {"geometry": before_geometry},
                "after": {"geometry": geometry_report},
            },
            "verification": verification,
            "summaryText": summary_text,
        }
        schema_decoded, schema_error, schema_warnings, schema_findings = (
            _schema_findings_for(
                final_draft, target_name, target_raw_final, identity
            )
        )
        usage_list = list(resolver.usage_list)
        if target_symbol:
            usage_list.append({"symbol": target_symbol})
        if cell_symbol:
            usage_list.append({"symbol": cell_symbol})
        operation_entry = {
            "op": "navmesh_edit",
            "signature": "NAVM",
            "formId": hex32(target_raw_final),
            "rawFormId": target_raw_final,
            "origin": target_origin,
            "objectId": hex24(target_object_id),
            "editorId": identity.get("editorId"),
            "changes": list(changed_parts),
            "summary": summary_text,
        }
        result = _stage_edit(
            target_path=target_path,
            target_name=target_name,
            existing_plan=existing_plan,
            final_draft=final_draft,
            final_masters=final_masters,
            base_masters=list(base_masters),
            added_masters=added_masters,
            remapped=remapped,
            prior_operations=prior_operations,
            allocations=allocations,
            symbolic_refs=symbolic_refs,
            usage_list=usage_list,
            metadata=metadata,
            report=report,
            preview_key="navmesh",
            operation_entry=operation_entry,
            identity=identity,
            raw_form_id=target_raw_final,
            schema_findings=schema_findings,
            schema_warnings=schema_warnings,
            schema_decoded=schema_decoded,
            schema_error=schema_error,
            kind="navmesh_edit",
            action="navmesh_edit",
            apply=apply,
            force=force,
            home=home,
            workspace=workspace,
        )
        result.update(
            {
                "action": "navmesh_edit",
                "navmesh": report,
                "cell": cell_info,
                "mode": "raw",
            }
        )
        for key in (
            "pathingCell",
            "geometry",
            "geometryBefore",
            "verticesCount",
            "trianglesCount",
            "edgeLinksCount",
            "doorTrianglesCount",
            "coverTrianglesCount",
            "baseObjects",
            "preferredConnectors",
            "nonConnectors",
            "gridDivisor",
            "bounds",
            "maxDistances",
            "nvnmBytes",
            "extendedNvnm",
            "navi",
            "changed",
            "changes",
            "verification",
        ):
            result[key] = report[key]
        return result


navmesh_create = create_navmesh
navmesh_edit = edit_navmesh


__all__ = [
    "DEFAULT_DOOR_CRC",
    "DEFAULT_NAVI_OBJECT_ID",
    "DEFAULT_NAVI_ORIGIN",
    "DEFAULT_PATHING_CRC",
    "NavmeshError",
    "NVER_VERSION",
    "NVNM_VERSION",
    "build_nvnm",
    "build_nvnm_payload",
    "create_navmesh",
    "edit_navmesh",
    "navmesh_create",
    "navmesh_edit",
    "parse_nvnm",
    "parse_nvnm_payload",
]
