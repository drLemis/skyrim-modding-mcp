"""Landscape (LAND) record authoring linked to exterior cells.

LAND records store a 33x33 vertex height map, optional vertex normals and
colors, and terrain texture layers. A landscape belongs to an exterior CELL
and lives in that cell's type 9 temporary children group, inside the type 6
cell children group labeled by the cell FormID.
"""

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
    _check_target,
    _schema_findings_for,
    _stage_edit,
)
from .errors import EditingError
from .paths import EDIT_LOCK
from .service import load_pending_plan
from .store import read_draft

LAND_SIGNATURE = "LAND"
GRID_SIZE = 33
SAMPLE_COUNT = GRID_SIZE * GRID_SIZE
HEIGHT_DELTA_SCALE = 8.0 / 255.0
DATA_SIZE = 4
VNML_SIZE = SAMPLE_COUNT * 3
VHGT_SIZE = 4 + SAMPLE_COUNT + 3
VCLR_SIZE = SAMPLE_COUNT * 3
LAYER_HEADER_SIZE = 8
ALPHA_ENTRY_SIZE = 8
MAX_LAYERS = 64
MAX_ALPHA_SAMPLES = SAMPLE_COUNT
MAX_HEIGHT_UPDATES = SAMPLE_COUNT
MAX_LAYER_UPDATES = 64

INTERIOR_CELL_FLAG = 0x0001
LAND_FLAG_VERTEX_NORMALS_HEIGHT = 0x1
LAND_FLAG_VERTEX_COLORS = 0x2
LAND_FLAG_LAYERS = 0x4
LAND_FLAG_UNKNOWN_4 = 0x8
LAND_FLAG_AUTO_CALC_NORMALS = 0x10
DEFAULT_LAND_FLAGS = (
    LAND_FLAG_VERTEX_NORMALS_HEIGHT
    | LAND_FLAG_VERTEX_COLORS
    | LAND_FLAG_UNKNOWN_4
    | LAND_FLAG_AUTO_CALC_NORMALS
)
BTXT_UNUSED = 0xA1
ATXT_UNUSED = 0xAD
GROUP_REST = b"\x00" * 8
CELL_CHILDREN_GROUP_TYPE = 6
PERSISTENT_CHILDREN_GROUP_TYPE = 8
TEMPORARY_CHILDREN_GROUP_TYPE = 9
DEFAULT_NORMALS = bytes([0, 0, 127]) * SAMPLE_COUNT
DEFAULT_COLORS = b"\xff" * VCLR_SIZE

KNOWN_LAND_SUBRECORDS = {
    b"EDID",
    b"DATA",
    b"VNML",
    b"VHGT",
    b"VCLR",
    b"BTXT",
    b"ATXT",
    b"VTXT",
}

_TEXTURE_KEYS = (
    "texture",
    "ltex",
    "reference",
    "ref",
    "textureref",
    "formid",
    "editorid",
    "symbol",
)
_QUADRANT_KEYS = ("quadrant", "quad", "q")
_LAYER_KEYS = ("layer", "layerindex", "index")
_KIND_KEYS = ("kind", "type")
_SAMPLE_KEYS = ("samples", "alpha", "alphadata", "data", "entries", "vtx", "points")
_UNUSED_KEYS = ("unused", "unusedbyte")


class LandscapeError(AuthoringError):
    """Structured error for landscape authoring and validation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_landscape",
        **details: Any,
    ) -> None:
        super().__init__(message, code=code, **details)


def _error(message: str, code: str = "invalid_landscape", **details: Any) -> LandscapeError:
    return LandscapeError(message, code=code, **details)


def _canon(key: Any) -> str:
    return str(key).strip().casefold().replace("_", "").replace("-", "").replace(" ", "")


def _int_value(
    value: Any,
    label: str,
    minimum: int,
    maximum: int,
    code: str = "invalid_landscape",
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


def _float_value(value: Any, label: str, code: str = "invalid_landscape") -> float:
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


def _fixed_payload(value: Any, label: str, size: int, code: str) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    elif isinstance(value, (list, tuple)):
        if len(value) > size:
            raise _error(
                f"{label} must contain exactly {size} bytes; got {len(value)} items.",
                code,
                field=label,
                expectedSize=size,
            )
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
        raw = bytes(result)
    elif isinstance(value, (dict, str)):
        try:
            raw = _field_edit._parse_raw_payload(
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
    else:
        raise _error(
            f"{label} must be bytes, a byte list, or a raw payload object with hex, base64, or bytes.",
            code,
            field=label,
        )
    if len(raw) != size:
        raise _error(
            f"{label} must contain exactly {size} bytes; got {len(raw)}.",
            code,
            field=label,
            size=len(raw),
            expectedSize=size,
        )
    return raw


# ---------------------------------------------------------------------------
# Height map encoding and decoding
# ---------------------------------------------------------------------------


def _height_values(value: Any, label: str = "heightmap") -> list[float]:
    code = "invalid_heightmap"
    if isinstance(value, dict):
        selected = None
        for key, item in value.items():
            canon = _canon(key)
            if canon in ("rows", "samples", "heights", "values", "heightmap") and selected is None:
                selected = item
            else:
                raise _error(
                    f"{label} object has unknown key {key!r}. Use rows or samples.",
                    code,
                    field=label,
                    key=str(key),
                )
        if selected is None:
            raise _error(
                f"{label} object requires rows or samples.",
                code,
                field=label,
            )
        value = selected
    if not isinstance(value, (list, tuple)):
        raise _error(
            f"{label} must be a 33 by 33 nested array or a flat list of 1089 finite numbers.",
            code,
            field=label,
        )
    if not value:
        raise _error(
            f"{label} must contain 1089 samples; got an empty list.",
            code,
            field=label,
        )
    first = value[0]
    if isinstance(first, (list, tuple)):
        if len(value) != GRID_SIZE:
            raise _error(
                f"{label} must contain 33 rows; got {len(value)}.",
                code,
                field=label,
                rows=len(value),
                expectedRows=GRID_SIZE,
            )
        flat: list[float] = []
        for row_index, row in enumerate(value):
            if not isinstance(row, (list, tuple)) or len(row) != GRID_SIZE:
                length = len(row) if isinstance(row, (list, tuple)) else None
                raise _error(
                    f"{label} row {row_index} must contain 33 columns; got {length}.",
                    code,
                    field=label,
                    row=row_index,
                    columns=length,
                    expectedColumns=GRID_SIZE,
                )
            for column_index, item in enumerate(row):
                flat.append(
                    _float_value(
                        item,
                        f"{label}[{row_index}][{column_index}]",
                        code,
                    )
                )
        return flat
    if len(value) != SAMPLE_COUNT:
        raise _error(
            f"{label} must contain 1089 flat samples or a 33 by 33 nested array; got {len(value)}.",
            code,
            field=label,
            samples=len(value),
            expectedSamples=SAMPLE_COUNT,
        )
    return [
        _float_value(item, f"{label}[{index}]", code)
        for index, item in enumerate(value)
    ]


def _parse_height_updates(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    code = "invalid_height_update"
    if not isinstance(value, (list, tuple)):
        raise _error(
            "height_updates must be a list of sample updates.",
            code,
            field="height_updates",
        )
    if len(value) > MAX_HEIGHT_UPDATES:
        raise _error(
            f"height_updates can contain at most {MAX_HEIGHT_UPDATES} entries; got {len(value)}.",
            code,
            field="height_updates",
            count=len(value),
            maximum=MAX_HEIGHT_UPDATES,
        )
    updates: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        label = f"height_updates[{index}]"
        if isinstance(item, dict):
            mapped: dict[str, Any] = {}
            for key, entry in item.items():
                canon = _canon(key)
                if canon in ("x", "column", "col"):
                    mapped["x"] = entry
                elif canon in ("y", "row"):
                    mapped["y"] = entry
                elif canon in ("height", "value"):
                    mapped["height"] = entry
                elif canon in ("index", "position", "flatindex"):
                    mapped["index"] = entry
                else:
                    raise _error(
                        f"{label} has unknown key {key!r}. Use x, y, height, or index and height.",
                        code,
                        field=label,
                        key=str(key),
                    )
            if "height" not in mapped:
                raise _error(f"{label} requires height.", code, field=label)
            if "index" in mapped:
                if "x" in mapped or "y" in mapped:
                    raise _error(
                        f"{label} cannot combine index with x or y.",
                        code,
                        field=label,
                    )
                flat_index = _int_value(
                    mapped["index"],
                    f"{label}.index",
                    0,
                    SAMPLE_COUNT - 1,
                    code,
                )
                x_value = flat_index % GRID_SIZE
                y_value = flat_index // GRID_SIZE
            else:
                if "x" not in mapped or "y" not in mapped:
                    raise _error(
                        f"{label} requires x and y coordinates or an index.",
                        code,
                        field=label,
                    )
                x_value = _int_value(mapped["x"], f"{label}.x", 0, GRID_SIZE - 1, code)
                y_value = _int_value(mapped["y"], f"{label}.y", 0, GRID_SIZE - 1, code)
            height_value = _float_value(mapped["height"], f"{label}.height", code)
        elif isinstance(item, (list, tuple)):
            if len(item) != 3:
                raise _error(
                    f"{label} must contain x, y, and height or be an object.",
                    code,
                    field=label,
                )
            x_value = _int_value(item[0], f"{label}[0]", 0, GRID_SIZE - 1, code)
            y_value = _int_value(item[1], f"{label}[1]", 0, GRID_SIZE - 1, code)
            height_value = _float_value(item[2], f"{label}[2]", code)
        else:
            raise _error(
                f"{label} must be an object or an x, y, height list.",
                code,
                field=label,
            )
        updates.append(
            {
                "x": int(x_value),
                "y": int(y_value),
                "index": int(y_value) * GRID_SIZE + int(x_value),
                "height": float(height_value),
            }
        )
    return updates


def _apply_height_updates(
    heights: list[float], updates: list[dict[str, Any]]
) -> list[float]:
    result = list(heights)
    for update in updates:
        result[int(update["index"])] = float(update["height"])
    return result


def _decode_vhgt(payload: bytes) -> tuple[float, list[float], bytes]:
    if len(payload) != VHGT_SIZE:
        raise _error(
            f"VHGT payload must contain exactly {VHGT_SIZE} bytes; got {len(payload)}.",
            "invalid_landscape_record",
            subrecord="VHGT",
            size=len(payload),
            expectedSize=VHGT_SIZE,
        )
    offset = struct.unpack_from("<f", payload, 0)[0]
    if not math.isfinite(offset):
        raise _error(
            "VHGT height offset is not finite.",
            "invalid_landscape_record",
            subrecord="VHGT",
        )
    heights: list[float] = []
    current = float(offset)
    for index in range(SAMPLE_COUNT):
        delta = struct.unpack_from("<b", payload, 4 + index)[0]
        current += delta * HEIGHT_DELTA_SCALE
        heights.append(current)
    tail = bytes(payload[4 + SAMPLE_COUNT : 4 + SAMPLE_COUNT + 3])
    return float(offset), heights, tail


def _encode_vhgt(
    heights: list[float],
    *,
    tail: bytes = b"\x00\x00\x00",
    code: str = "invalid_heightmap",
) -> tuple[bytes, float, list[float]]:
    if len(heights) != SAMPLE_COUNT:
        raise _error(
            f"Heightmap must contain {SAMPLE_COUNT} samples; got {len(heights)}.",
            code,
            field="heightmap",
        )
    if not isinstance(tail, (bytes, bytearray)) or len(tail) != 3:
        tail = b"\x00\x00\x00"
    first = _float_value(heights[0], "heightmap[0]", code)
    offset_bytes = struct.pack("<f", first)
    offset = struct.unpack("<f", offset_bytes)[0]
    decoded = [float(offset)]
    deltas = bytearray([0])
    previous = float(offset)
    for index in range(1, SAMPLE_COUNT):
        desired = _float_value(heights[index], f"heightmap[{index}]", code)
        delta = int(round((desired - previous) / HEIGHT_DELTA_SCALE))
        if delta < -128 or delta > 127:
            row = index // GRID_SIZE
            column = index % GRID_SIZE
            raise _error(
                f"Heightmap sample at row {row}, column {column} needs a VHGT delta "
                f"of {delta}; the range is -128 to 127. Adjacent samples can differ "
                f"by at most {127 * HEIGHT_DELTA_SCALE:.4f} game units.",
                code,
                field="heightmap",
                row=row,
                column=column,
                delta=delta,
                minimumDelta=-128,
                maximumDelta=127,
            )
        previous = previous + delta * HEIGHT_DELTA_SCALE
        decoded.append(previous)
        deltas.append(delta & 0xFF)
    payload = offset_bytes + bytes(deltas) + bytes(tail)
    return payload, float(offset), decoded


def _height_report(
    payload: bytes,
    *,
    updates_count: int | None = None,
) -> dict[str, Any]:
    offset, heights, _tail = _decode_vhgt(payload)
    min_height = min(heights)
    max_height = max(heights)
    report: dict[str, Any] = {
        "rows": GRID_SIZE,
        "columns": GRID_SIZE,
        "sampleCount": SAMPLE_COUNT,
        "offset": offset,
        "minHeight": min_height,
        "maxHeight": max_height,
        "firstHeight": heights[0],
        "lastHeight": heights[-1],
        "deltas": {
            "minimum": min(
                struct.unpack_from("<b", payload, 4 + i)[0]
                for i in range(SAMPLE_COUNT)
            ),
            "maximum": max(
                struct.unpack_from("<b", payload, 4 + i)[0]
                for i in range(SAMPLE_COUNT)
            ),
        },
        "bytes": len(payload),
    }
    if updates_count is not None:
        report["updatedSampleCount"] = updates_count
    return report


# ---------------------------------------------------------------------------
# Texture layers
# ---------------------------------------------------------------------------


def _parse_alpha_samples(value: Any, label: str) -> list[dict[str, Any]]:
    code = "invalid_alpha_layer"
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise _error(
            f"{label} must be a list of alpha layer samples.",
            code,
            field=label,
        )
    if len(value) > MAX_ALPHA_SAMPLES:
        raise _error(
            f"{label} can contain at most {MAX_ALPHA_SAMPLES} entries; got {len(value)}.",
            code,
            field=label,
            count=len(value),
            maximum=MAX_ALPHA_SAMPLES,
        )
    samples: list[dict[str, Any]] = []
    seen: set[int] = set()
    for index, item in enumerate(value):
        item_label = f"{label}[{index}]"
        if isinstance(item, dict):
            position = None
            opacity = None
            unused = 0
            for key, entry in item.items():
                canon = _canon(key)
                if canon in ("position", "pos", "index") and position is None:
                    position = entry
                elif canon in ("opacity", "alpha", "value") and opacity is None:
                    opacity = entry
                elif canon in ("unused", "flags") and unused == 0:
                    unused = entry
                else:
                    raise _error(
                        f"{item_label} has unknown key {key!r}. Use position, opacity, and optional unused.",
                        code,
                        field=item_label,
                        key=str(key),
                    )
            if position is None or opacity is None:
                raise _error(
                    f"{item_label} requires position and opacity.",
                    code,
                    field=item_label,
                )
        elif isinstance(item, (list, tuple)):
            if len(item) not in (2, 3):
                raise _error(
                    f"{item_label} must contain position, opacity, and optional unused.",
                    code,
                    field=item_label,
                )
            position = item[0]
            opacity = item[1]
            unused = item[2] if len(item) == 3 else 0
        else:
            raise _error(
                f"{item_label} must be an object or a position and opacity list.",
                code,
                field=item_label,
            )
        pos = _int_value(position, f"{item_label}.position", 0, SAMPLE_COUNT - 1, code)
        op = _float_value(opacity, f"{item_label}.opacity", code)
        if not 0.0 <= op <= 1.0:
            raise _error(
                f"{item_label}.opacity must be from 0.0 to 1.0.",
                code,
                field=item_label,
                opacity=op,
            )
        raw_unused = _int_value(unused, f"{item_label}.unused", 0, 0xFFFF, code)
        if pos in seen:
            raise _error(
                f"{label} contains duplicate position {pos}.",
                code,
                field=label,
                position=pos,
            )
        seen.add(pos)
        samples.append(
            {
                "position": pos,
                "unused": raw_unused,
                "opacity": float(op),
            }
        )
    return samples


def _parse_layer_specs(
    value: Any,
    resolver: _AuthoringResolver,
    *,
    default_quadrant: int | None = None,
    default_kind: str | None = None,
) -> list[dict[str, Any]]:
    """Normalize layer input and resolve every LTEX reference."""
    code = "invalid_layer"
    if not isinstance(value, (list, tuple)):
        raise _error(
            "layers must be a list of layer objects or a quadrant map.",
            code,
            field="layers",
        )
    if len(value) > MAX_LAYERS * 4:
        raise _error(
            f"layers list is too long; got {len(value)} entries.",
            code,
            field="layers",
            count=len(value),
        )
    layers: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        label = f"layers[{index}]"
        if not isinstance(item, dict):
            if default_kind is not None and isinstance(item, (str, int)) and not isinstance(item, bool):
                item = {"texture": item, "kind": default_kind}
            else:
                raise _error(
                    f"{label} must be an object with texture and quadrant.",
                    code,
                    field=label,
                )
        quadrant_value: Any = default_quadrant
        kind_value: Any = default_kind
        layer_value: Any = None
        has_layer = False
        samples_value: Any = None
        has_samples = False
        unused_value: Any = None
        texture_ref: Any = None
        texture_entries: dict[str, Any] = {}
        for key, entry in item.items():
            canon = _canon(key)
            if canon in _TEXTURE_KEYS and texture_ref is None:
                if canon == "formid":
                    texture_entries["formId"] = entry
                    texture_ref = {"formId": entry}
                elif canon == "editorid":
                    texture_entries["editorId"] = entry
                    texture_ref = {"editorId": entry}
                elif canon == "symbol":
                    text = str(entry).strip()
                    if not text.startswith("$"):
                        text = "$" + text
                    texture_ref = text
                else:
                    texture_ref = entry
            elif canon in _QUADRANT_KEYS:
                quadrant_value = entry
            elif canon in _LAYER_KEYS:
                layer_value = entry
                has_layer = True
            elif canon in _KIND_KEYS:
                kind_value = entry
            elif canon in _SAMPLE_KEYS:
                samples_value = entry
                has_samples = True
            elif canon in _UNUSED_KEYS:
                unused_value = entry
            else:
                raise _error(
                    f"{label} has unknown key {key!r}.",
                    code,
                    field=label,
                    key=str(key),
                )
        if texture_ref is None:
            raise _error(
                f"{label} requires a texture reference.",
                code,
                field=label,
            )
        if quadrant_value is None:
            quadrant_value = 0
        quadrant = _int_value(quadrant_value, f"{label}.quadrant", 0, 3, code)
        kind_text: str | None = None
        if kind_value is not None:
            if not isinstance(kind_value, str):
                raise _error(
                    f"{label}.kind must be base or alpha.",
                    code,
                    field=label,
                )
            kind_canon = _canon(kind_value)
            if kind_canon in ("base", "baselayer"):
                kind_text = "base"
            elif kind_canon in ("alpha", "alphalayer"):
                kind_text = "alpha"
            else:
                raise _error(
                    f"{label}.kind must be base or alpha.",
                    code,
                    field=label,
                )
        if has_layer:
            layer_index = _int_value(layer_value, f"{label}.layer", -1, 32767, code)
            if kind_text is None:
                kind_text = "base" if layer_index == -1 else "alpha"
            elif kind_text == "base" and layer_index != -1:
                raise _error(
                    f"{label} base layer must use layer -1.",
                    code,
                    field=label,
                )
            elif kind_text == "alpha" and layer_index < 0:
                raise _error(
                    f"{label} alpha layer must use a layer index from 0 to 32767.",
                    code,
                    field=label,
                )
        else:
            if kind_text is None:
                if has_samples:
                    kind_text = "alpha"
                else:
                    kind_text = "base"
            layer_index = -1 if kind_text == "base" else None
        if kind_text == "base":
            if has_samples and samples_value is not None:
                if isinstance(samples_value, (list, tuple)) and len(samples_value) == 0:
                    pass
                else:
                    raise _error(
                        f"{label} base layer cannot have alpha samples.",
                        code,
                        field=label,
                    )
            samples: list[dict[str, Any]] = []
            unused_default = BTXT_UNUSED
        else:
            samples = _parse_alpha_samples(
                samples_value if has_samples else [], f"{label}.samples"
            )
            unused_default = ATXT_UNUSED
        unused = (
            _int_value(unused_value, f"{label}.unused", 0, 255, code)
            if unused_value is not None
            else unused_default
        )
        canonical = _resolve_texture(resolver, texture_ref, f"{label}.texture")
        layers.append(
            {
                "kind": kind_text,
                "quadrant": quadrant,
                "layer": layer_index,
                "unused": unused,
                "samples": samples,
                "textureInput": texture_ref,
                "textureResolution": copy.deepcopy(canonical),
                "textureRaw": None,
            }
        )
    return layers


def _parse_layers_input(
    value: Any,
    resolver: _AuthoringResolver,
) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        layers = _parse_layer_specs(value, resolver)
    elif isinstance(value, dict):
        collected: list[dict[str, Any]] = []
        for key, item in value.items():
            canon = _canon(key)
            quadrant_text = canon
            if quadrant_text.startswith("quadrant"):
                quadrant_text = quadrant_text[len("quadrant") :]
            elif quadrant_text.startswith("quad"):
                quadrant_text = quadrant_text[len("quad") :]
            elif quadrant_text.startswith("q"):
                quadrant_text = quadrant_text[1:]
            if quadrant_text not in ("0", "1", "2", "3"):
                raise _error(
                    f"layers quadrant map has unknown quadrant key {key!r}. Use 0 to 3.",
                    "invalid_layer",
                    field="layers",
                    key=str(key),
                )
            quadrant = int(quadrant_text)
            if not isinstance(item, dict):
                raise _error(
                    f"layers[{quadrant}] must be an object with base and alpha entries.",
                    "invalid_layer",
                    field=f"layers.{quadrant}",
                )
            for sub_key, sub_value in item.items():
                sub_canon = _canon(sub_key)
                if sub_canon in ("base", "basetexture", "baselayer"):
                    if sub_value is None:
                        continue
                    if isinstance(sub_value, dict):
                        spec = dict(sub_value)
                        spec.setdefault("kind", "base")
                        spec["quadrant"] = quadrant
                        collected.append(spec)
                    elif isinstance(sub_value, (str, int)) and not isinstance(sub_value, bool):
                        collected.append(
                            {
                                "texture": sub_value,
                                "quadrant": quadrant,
                                "kind": "base",
                            }
                        )
                    else:
                        raise _error(
                            f"layers[{quadrant}].base must be a texture reference or layer object.",
                            "invalid_layer",
                            field=f"layers.{quadrant}.base",
                        )
                elif sub_canon in ("alpha", "alphalayers", "layers"):
                    if sub_value is None:
                        continue
                    if not isinstance(sub_value, (list, tuple)):
                        raise _error(
                            f"layers[{quadrant}].alpha must be a list of texture references or layer objects.",
                            "invalid_layer",
                            field=f"layers.{quadrant}.alpha",
                        )
                    for alpha_item in sub_value:
                        if isinstance(alpha_item, dict):
                            spec = dict(alpha_item)
                            spec.setdefault("kind", "alpha")
                            spec["quadrant"] = quadrant
                            collected.append(spec)
                        elif isinstance(alpha_item, (str, int)) and not isinstance(alpha_item, bool):
                            collected.append(
                                {
                                    "texture": alpha_item,
                                    "quadrant": quadrant,
                                    "kind": "alpha",
                                }
                            )
                        else:
                            raise _error(
                                f"layers[{quadrant}].alpha entries must be texture references or layer objects.",
                                "invalid_layer",
                                field=f"layers.{quadrant}.alpha",
                            )
                else:
                    raise _error(
                        f"layers[{quadrant}] has unknown key {sub_key!r}. Use base and alpha.",
                        "invalid_layer",
                        field=f"layers.{quadrant}",
                        key=str(sub_key),
                    )
        if not collected:
            layers = []
        else:
            layers = _parse_layer_specs(collected, resolver)
    else:
        raise _error(
            "layers must be a list of layer objects or a quadrant map.",
            "invalid_layer",
            field="layers",
        )
    return _finalize_layer_indices(layers)


def _finalize_layer_indices(layers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(layers) > MAX_LAYERS:
        raise _error(
            f"At most {MAX_LAYERS} terrain layers are allowed; got {len(layers)}.",
            "invalid_layer",
            field="layers",
            count=len(layers),
            maximum=MAX_LAYERS,
        )
    bases: dict[int, int] = {}
    explicit_alpha: dict[int, set[int]] = {}
    for index, layer in enumerate(layers):
        quadrant = int(layer["quadrant"])
        if layer["kind"] == "base":
            if quadrant in bases:
                raise _error(
                    f"Quadrant {quadrant} has more than one base layer.",
                    "invalid_layer",
                    field="layers",
                    quadrant=quadrant,
                )
            bases[quadrant] = index
            layer["layer"] = -1
        else:
            layer_index = layer.get("layer")
            if layer_index is not None:
                layer_index = int(layer_index)
                used = explicit_alpha.setdefault(quadrant, set())
                if layer_index in used:
                    raise _error(
                        f"Quadrant {quadrant} has duplicate alpha layer index {layer_index}.",
                        "invalid_layer",
                        field="layers",
                        quadrant=quadrant,
                        layer=layer_index,
                    )
                used.add(layer_index)
                layer["layer"] = layer_index
    next_layer: dict[int, int] = {}
    for quadrant in range(4):
        explicit = sorted(explicit_alpha.get(quadrant, set()))
        if explicit:
            expected = list(range(len(explicit)))
            if explicit != expected:
                raise _error(
                    f"Quadrant {quadrant} alpha layer indices must be contiguous from 0; got {explicit}.",
                    "invalid_layer",
                    field="layers",
                    quadrant=quadrant,
                    layerIndices=explicit,
                )
            next_layer[quadrant] = max(explicit) + 1
        else:
            next_layer[quadrant] = 0
    for layer in layers:
        if layer["kind"] != "alpha":
            continue
        if layer.get("layer") is None:
            quadrant = int(layer["quadrant"])
            candidate = next_layer[quadrant]
            layer["layer"] = candidate
            next_layer[quadrant] = candidate + 1
    # Confirm contiguous indices after automatic assignment.
    for quadrant in range(4):
        indices = sorted(
            int(layer["layer"])
            for layer in layers
            if layer["kind"] == "alpha" and int(layer["quadrant"]) == quadrant
        )
        if indices and indices != list(range(len(indices))):
            raise _error(
                f"Quadrant {quadrant} alpha layer indices must be contiguous from 0; got {indices}.",
                "invalid_layer",
                field="layers",
                quadrant=quadrant,
                layerIndices=indices,
            )
    return sorted(
        layers,
        key=lambda layer: (
            int(layer["quadrant"]),
            0 if layer["kind"] == "base" else 1,
            int(layer["layer"]),
        ),
    )


def _resolve_texture(
    resolver: _AuthoringResolver,
    value: Any,
    label: str,
) -> dict[str, Any]:
    if isinstance(value, bool) or value is None:
        raise _error(
            f"{label} must be an LTEX reference, FormID, EditorID, or plan symbol.",
            "invalid_reference",
            field=label,
        )
    canonical = resolver.resolve(value)
    signature = canonical.get("signature")
    if signature is not None and str(signature).upper() != "LTEX":
        raise _error(
            f"{label} reference {value!r} resolves to {str(signature).upper()}, expected LTEX.",
            "invalid_reference_type",
            field=label,
            value=value,
            signature=str(signature).upper(),
            expected=["LTEX"],
        )
    canonical = copy.deepcopy(canonical)
    canonical["field"] = label
    return canonical


def _layer_texture_report(
    layer: dict[str, Any],
    *,
    masters: list[str],
    target_name: str,
    raw_override: int | None = None,
) -> dict[str, Any]:
    raw = int(raw_override if raw_override is not None else layer.get("textureRaw") or 0)
    high = (raw >> 24) & 0xFF
    if high < len(masters):
        origin = masters[high]
    elif high == len(masters):
        origin = target_name
    else:
        origin = None
    resolution = layer.get("textureResolution")
    report: dict[str, Any] = {
        "rawFormId": raw,
        "formId": hex32(raw),
        "origin": origin,
        "objectId": hex24(raw & 0xFFFFFF),
    }
    if layer.get("textureInput") is not None:
        report["input"] = layer.get("textureInput")
    if isinstance(resolution, dict):
        report["resolution"] = copy.deepcopy(resolution)
    return report


def _layer_report(
    layer: dict[str, Any],
    *,
    masters: list[str],
    target_name: str,
) -> dict[str, Any]:
    samples = list(layer.get("samples") or [])
    preview = [dict(item) for item in samples[:8]]
    report: dict[str, Any] = {
        "kind": layer["kind"],
        "quadrant": int(layer["quadrant"]),
        "layer": int(layer["layer"]),
        "unused": int(layer.get("unused", BTXT_UNUSED if layer["kind"] == "base" else ATXT_UNUSED)),
        "texture": _layer_texture_report(
            layer, masters=masters, target_name=target_name
        ),
        "sampleCount": len(samples),
        "samples": preview,
        "samplesTruncated": len(samples) > len(preview),
    }
    return report


def _build_layer_subrecords(layers: list[dict[str, Any]]) -> list[tuple[bytes, bytes]]:
    specs: list[tuple[bytes, bytes]] = []
    for layer in sorted(
        layers,
        key=lambda item: (
            int(item["quadrant"]),
            0 if item["kind"] == "base" else 1,
            int(item["layer"]),
        ),
    ):
        raw = int(layer.get("textureRaw") or 0) & 0xFFFFFFFF
        quadrant = int(layer["quadrant"])
        unused = int(layer.get("unused", BTXT_UNUSED if layer["kind"] == "base" else ATXT_UNUSED))
        layer_index = -1 if layer["kind"] == "base" else int(layer["layer"])
        header = struct.pack("<IBBh", raw, quadrant, unused, layer_index)
        if layer["kind"] == "base":
            specs.append((b"BTXT", header))
        else:
            specs.append((b"ATXT", header))
            samples = list(layer.get("samples") or [])
            if samples:
                payload = bytearray()
                for sample in samples:
                    payload += struct.pack(
                        "<HHf",
                        int(sample["position"]),
                        int(sample.get("unused", 0)),
                        float(sample["opacity"]),
                    )
                specs.append((b"VTXT", bytes(payload)))
    return specs


def _parse_existing_layers(
    subrecords: list[tuple[bytes, bytes]]
) -> list[dict[str, Any]]:
    layers: list[dict[str, Any]] = []
    current_alpha: dict[str, Any] | None = None
    for signature, payload in subrecords:
        if signature in (b"BTXT", b"ATXT"):
            if len(payload) != LAYER_HEADER_SIZE:
                raise _error(
                    f"{signature.decode('ascii')} payload must contain exactly 8 bytes; got {len(payload)}.",
                    "invalid_landscape_record",
                    subrecord=signature.decode("ascii"),
                    size=len(payload),
                )
            raw, quadrant, unused, layer_index = struct.unpack("<IBBh", payload)
            if not 0 <= quadrant <= 3:
                raise _error(
                    f"{signature.decode('ascii')} has invalid quadrant {quadrant}.",
                    "invalid_landscape_record",
                    subrecord=signature.decode("ascii"),
                    quadrant=quadrant,
                )
            if signature == b"BTXT":
                if layer_index != -1:
                    raise _error(
                        f"BTXT base layer must have layer -1; got {layer_index}.",
                        "invalid_landscape_record",
                        subrecord="BTXT",
                        layer=layer_index,
                    )
                layer = {
                    "kind": "base",
                    "quadrant": int(quadrant),
                    "layer": -1,
                    "unused": int(unused),
                    "samples": [],
                    "textureInput": None,
                    "textureResolution": None,
                    "textureRaw": int(raw),
                }
                layers.append(layer)
                current_alpha = None
            else:
                if layer_index < 0:
                    raise _error(
                        f"ATXT alpha layer must use a layer index from 0 to 32767; got {layer_index}.",
                        "invalid_landscape_record",
                        subrecord="ATXT",
                        layer=layer_index,
                    )
                layer = {
                    "kind": "alpha",
                    "quadrant": int(quadrant),
                    "layer": int(layer_index),
                    "unused": int(unused),
                    "samples": [],
                    "textureInput": None,
                    "textureResolution": None,
                    "textureRaw": int(raw),
                }
                layers.append(layer)
                current_alpha = layer
        elif signature == b"VTXT":
            if current_alpha is None:
                raise _error(
                    "VTXT alpha layer data appears before an ATXT header.",
                    "invalid_landscape_record",
                    subrecord="VTXT",
                )
            if len(payload) % ALPHA_ENTRY_SIZE != 0:
                raise _error(
                    f"VTXT payload length {len(payload)} is not a multiple of 8.",
                    "invalid_landscape_record",
                    subrecord="VTXT",
                    size=len(payload),
                )
            for offset in range(0, len(payload), ALPHA_ENTRY_SIZE):
                position, unused, opacity = struct.unpack_from("<HHf", payload, offset)
                current_alpha["samples"].append(
                    {
                        "position": int(position),
                        "unused": int(unused),
                        "opacity": float(opacity),
                    }
                )
    return _finalize_layer_indices(layers)


def _parse_land_subrecords(
    subrecords: list[tuple[bytes, bytes]]
) -> dict[str, Any]:
    components: dict[str, Any] = {
        "edid": None,
        "flags": None,
        "vnml": None,
        "vhgt": None,
        "vclr": None,
        "layers": [],
        "unknown": [],
    }
    for signature, payload in subrecords:
        data = bytes(payload)
        if signature == b"EDID":
            components["edid"] = data
        elif signature == b"DATA":
            if len(data) != DATA_SIZE:
                raise _error(
                    f"LAND DATA payload must contain exactly 4 bytes; got {len(data)}.",
                    "invalid_landscape_record",
                    subrecord="DATA",
                    size=len(data),
                )
            components["flags"] = struct.unpack_from("<I", data, 0)[0]
        elif signature == b"VNML":
            if len(data) != VNML_SIZE:
                raise _error(
                    f"VNML payload must contain exactly {VNML_SIZE} bytes; got {len(data)}.",
                    "invalid_landscape_record",
                    subrecord="VNML",
                    size=len(data),
                    expectedSize=VNML_SIZE,
                )
            components["vnml"] = data
        elif signature == b"VHGT":
            if len(data) != VHGT_SIZE:
                raise _error(
                    f"VHGT payload must contain exactly {VHGT_SIZE} bytes; got {len(data)}.",
                    "invalid_landscape_record",
                    subrecord="VHGT",
                    size=len(data),
                    expectedSize=VHGT_SIZE,
                )
            components["vhgt"] = data
        elif signature == b"VCLR":
            if len(data) != VCLR_SIZE:
                raise _error(
                    f"VCLR payload must contain exactly {VCLR_SIZE} bytes; got {len(data)}.",
                    "invalid_landscape_record",
                    subrecord="VCLR",
                    size=len(data),
                    expectedSize=VCLR_SIZE,
                )
            components["vclr"] = data
        elif signature in (b"BTXT", b"ATXT", b"VTXT"):
            # Layer subrecords are parsed together below so order and VTXT
            # ownership are validated.
            continue
        elif signature in KNOWN_LAND_SUBRECORDS:
            continue
        else:
            components["unknown"].append((signature, data))
    components["layers"] = _parse_existing_layers(subrecords)
    return components


def _rebuild_land_subrecords(components: dict[str, Any]) -> list[tuple[bytes, bytes]]:
    flags = components.get("flags")
    if flags is None:
        flags = DEFAULT_LAND_FLAGS
    result: list[tuple[bytes, bytes]] = []
    if components.get("edid") is not None:
        result.append((b"EDID", bytes(components["edid"])))
    result.append((b"DATA", struct.pack("<I", int(flags) & 0xFFFFFFFF)))
    if components.get("vnml") is not None:
        result.append((b"VNML", bytes(components["vnml"])))
    if components.get("vhgt") is not None:
        result.append((b"VHGT", bytes(components["vhgt"])))
    if components.get("vclr") is not None:
        result.append((b"VCLR", bytes(components["vclr"])))
    result.extend(_build_layer_subrecords(list(components.get("layers") or [])))
    for signature, payload in components.get("unknown") or []:
        result.append((signature, bytes(payload)))
    return result


def _parse_layer_updates(
    value: Any,
    resolver: _AuthoringResolver,
) -> list[dict[str, Any]]:
    code = "invalid_layer_update"
    if not isinstance(value, (list, tuple)):
        raise _error(
            "layer_updates must be a list of layer update objects.",
            code,
            field="layer_updates",
        )
    if len(value) > MAX_LAYER_UPDATES:
        raise _error(
            f"layer_updates can contain at most {MAX_LAYER_UPDATES} entries; got {len(value)}.",
            code,
            field="layer_updates",
            count=len(value),
            maximum=MAX_LAYER_UPDATES,
        )
    updates: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        label = f"layer_updates[{index}]"
        if not isinstance(item, dict):
            raise _error(
                f"{label} must be an object.",
                code,
                field=label,
            )
        quadrant = 0
        layer_index = -1
        texture_ref = None
        has_texture = False
        samples: list[dict[str, Any]] | None = None
        has_samples = False
        for key, entry in item.items():
            canon = _canon(key)
            if canon in _QUADRANT_KEYS:
                quadrant = _int_value(entry, f"{label}.quadrant", 0, 3, code)
            elif canon in _LAYER_KEYS:
                layer_index = _int_value(entry, f"{label}.layer", -1, 32767, code)
            elif canon in _TEXTURE_KEYS:
                if canon == "formid":
                    texture_ref = {"formId": entry}
                elif canon == "editorid":
                    texture_ref = {"editorId": entry}
                elif canon == "symbol":
                    text = str(entry).strip()
                    if not text.startswith("$"):
                        text = "$" + text
                    texture_ref = text
                else:
                    texture_ref = entry
                has_texture = True
            elif canon in _SAMPLE_KEYS:
                samples = _parse_alpha_samples(entry, f"{label}.samples")
                has_samples = True
            else:
                raise _error(
                    f"{label} has unknown key {key!r}. Use quadrant, layer, texture, and samples.",
                    code,
                    field=label,
                    key=str(key),
                )
        if not has_texture and not has_samples:
            raise _error(
                f"{label} requires texture or samples.",
                code,
                field=label,
            )
        if layer_index == -1 and has_samples:
            raise _error(
                f"{label} targets the base layer; base layers cannot have alpha samples.",
                code,
                field=label,
            )
        canonical = (
            _resolve_texture(resolver, texture_ref, f"{label}.texture")
            if has_texture
            else None
        )
        updates.append(
            {
                "quadrant": int(quadrant),
                "layer": int(layer_index),
                "textureInput": texture_ref,
                "textureResolution": canonical,
                "hasSamples": has_samples,
                "samples": samples,
            }
        )
    return updates


# ---------------------------------------------------------------------------
# Raw plugin tree and cell link helpers
# ---------------------------------------------------------------------------


def _find_cell_path(
    plugin: _records.ParsedPlugin, cell_raw_id: int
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
                and child.form_id == cell_raw_id
                and child.signature == b"CELL"
            ):
                return child, path, children, index
        return None

    return walk(plugin.children, [])


def _find_land_path(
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
            elif (
                isinstance(child, _records.RawRecord)
                and child.form_id == raw_form_id
                and child.signature == b"LAND"
            ):
                return child, path, children, index
        return None

    return walk(plugin.children, [])


def _raw_subrecords(record: _records.RawRecord) -> list[tuple[bytes, bytes]]:
    try:
        return [
            (bytes(signature), bytes(payload))
            for signature, payload in _records._record_subrecords(record)
        ]
    except EditingError as exc:
        raise _error(
            f"LAND record could not be parsed: {exc.message}",
            "invalid_landscape_record",
            formId=hex32(record.form_id),
        ) from exc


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


def _raw_id_for_identity(
    origin: str,
    object_id: int,
    target_name: str,
    masters: list[str],
) -> int:
    if origin.casefold() == target_name.casefold():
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
        )
    return ((slot & 0xFF) << 24) | (int(object_id) & 0xFFFFFF)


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
    """Resolve a cell reference to a record in the target draft.

    Returns raw FormID, CELL record, and a plan symbol name when the input was
    a ``$symbol``.
    """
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
                if item.signature == b"CELL" and item.form_id == raw
            ),
            None,
        )
        if record is None:
            raise _error(
                f"Exterior cell {hex32(raw)} was not found in {target_name}.",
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
                if item.signature == b"CELL" and item.form_id == raw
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
            if item.signature == b"CELL" and item.form_id == raw
        ]
        if not matches and raw <= 0xFFFFFF:
            local_slot = len(plugin.masters)
            local_raw = ((local_slot & 0xFF) << 24) | (raw & 0xFFFFFF)
            matches = [
                item
                for item in _records._iter_records(plugin.children)
                if item.signature == b"CELL" and item.form_id == local_raw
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
            f"Exterior cell {text!r} was not found in {target_name}.",
            "reference_not_found",
            field="cell",
            value=value,
            plugin=target_name,
        )
    matches = _find_record_by_editor_id(plugin, lookup_text)
    cell_matches = [item for item in matches if item.signature == b"CELL"]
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
        f"Exterior cell {value!r} was not found in {target_name}.",
        "reference_not_found",
        field="cell",
        value=value,
        plugin=target_name,
    )


def _check_exterior_cell(
    cell_record: _records.RawRecord, cell_raw_id: int
) -> dict[str, Any]:
    subrecords = _raw_subrecords(cell_record)
    data_payload = next((payload for sig, payload in subrecords if sig == b"DATA"), None)
    if data_payload is None or len(data_payload) < 2:
        raise _error(
            f"Cell {hex32(cell_raw_id)} has no valid DATA flags; cannot verify it is exterior.",
            "invalid_cell_link",
            reason="missing_cell_data",
            cellFormId=hex32(cell_raw_id),
        )
    flags = struct.unpack_from("<H", data_payload, 0)[0]
    if flags & INTERIOR_CELL_FLAG:
        raise _error(
            f"Cell {hex32(cell_raw_id)} is an interior CELL. A LAND record requires an exterior cell.",
            "invalid_cell_link",
            reason="interior_cell",
            cellFormId=hex32(cell_raw_id),
            cellFlags=flags,
        )
    xclc = next((payload for sig, payload in subrecords if sig == b"XCLC"), None)
    if xclc is None or len(xclc) != 12:
        raise _error(
            f"Cell {hex32(cell_raw_id)} has no valid XCLC grid; cannot verify it is exterior.",
            "invalid_cell_link",
            reason="missing_grid",
            cellFormId=hex32(cell_raw_id),
        )
    grid_x, grid_y, grid_flags = struct.unpack_from("<iiB", xclc, 0)
    return {
        "rawFormId": int(cell_raw_id),
        "formId": hex32(cell_raw_id),
        "editorId": _records._record_editor_id(cell_record),
        "flags": int(flags),
        "interior": False,
        "grid": {"x": int(grid_x), "y": int(grid_y), "flags": int(grid_flags)},
    }


def _cell_group_label(cell_raw_id: int) -> bytes:
    return struct.pack("<I", int(cell_raw_id) & 0xFFFFFFFF)


def _landscape_cell_info(
    plugin: _records.ParsedPlugin,
    cell_raw_id: int,
    *,
    require_empty: bool,
) -> dict[str, Any]:
    found = _find_cell_path(plugin, cell_raw_id)
    if found is None:
        raise _error(
            f"Exterior cell {hex32(cell_raw_id)} was not found in the target plugin.",
            "reference_not_found",
            field="cell",
            cellFormId=hex32(cell_raw_id),
        )
    cell_record, ancestors, parent_children, record_index = found
    info = _check_exterior_cell(cell_record, cell_raw_id)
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
    temp_group = None
    if cell_children is not None:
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
    existing_landscapes: list[int] = []
    if temp_group is not None:
        existing_landscapes = [
            int(child.form_id)
            for child in temp_group.children
            if isinstance(child, _records.RawRecord)
            and child.signature == b"LAND"
        ]
    if require_empty and existing_landscapes:
        raise _error(
            f"Cell {hex32(cell_raw_id)} already has a linked LAND record "
            f"{hex32(existing_landscapes[0])}. Use landscape edit instead.",
            "landscape_exists",
            cellFormId=hex32(cell_raw_id),
            landscapeFormId=hex32(existing_landscapes[0]),
        )
    info.update(
        {
            "groupAncestors": [
                {"groupType": group.group_type, "labelHex": group.label.hex()}
                for group in ancestors
            ],
            "cellChildrenGroupType": CELL_CHILDREN_GROUP_TYPE,
            "cellChildrenLabelHex": label.hex(),
            "hasCellChildrenGroup": cell_children is not None,
            "hasTemporaryGroup": temp_group is not None,
            "existingLandscapeFormIds": [hex32(item) for item in existing_landscapes],
        }
    )
    return info


def _place_landscape_in_cell(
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
            f"Exterior cell {hex32(cell_raw_id)} was not found in the working plugin.",
            "reference_not_found",
            field="cell",
            cellFormId=hex32(cell_raw_id),
        )
    cell_record, _ancestors, parent_children, record_index = found
    _check_exterior_cell(cell_record, cell_raw_id)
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
        parent_children.insert(record_index + 1, cell_children)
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
    existing = next(
        (
            child
            for child in temp_group.children
            if isinstance(child, _records.RawRecord)
            and child.signature == b"LAND"
        ),
        None,
    )
    if existing is not None:
        raise _error(
            f"Cell {hex32(cell_raw_id)} already has a linked LAND record {hex32(existing.form_id)}.",
            "landscape_exists",
            cellFormId=hex32(cell_raw_id),
            landscapeFormId=hex32(existing.form_id),
        )
    temp_group.children.append(new_record)
    return {
        "cellFormId": hex32(cell_raw_id),
        "cellRawFormId": cell_raw_id,
        "cellChildrenLabelHex": label.hex(),
        "temporaryGroupLabelHex": label.hex(),
        "placementGroup": "temporary_children",
    }


def _resolve_land_record_reference(
    plugin: _records.ParsedPlugin,
    *,
    target_name: str,
    value: Any,
    symbolic_refs: list[Any],
) -> tuple[int, _records.RawRecord, str | None]:
    symbol_used: str | None = None
    ref = value
    if isinstance(ref, dict):
        for key, item in ref.items():
            canon = _canon(key)
            if canon in ("symbol",):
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
        if record is None:
            raise _error(
                f"LAND record {hex32(raw)} was not found in {target_name}.",
                "reference_not_found",
                field="record",
                value=value,
            )
        if record.signature != b"LAND":
            raise _error(
                f"Record {hex32(raw)} is {record.signature.decode('ascii', 'replace')}, not LAND.",
                "invalid_record_signature",
                field="record",
                value=value,
                signature=record.signature.decode("ascii", "replace"),
            )
        return raw, record, None
    if not isinstance(ref, str):
        raise _error(
            "record must be a LAND FormID, EditorID, plugin:FormID, or $symbol.",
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
                f"LAND reference {symbol} is not defined in this plan.",
                "unknown_symbol",
                field="record",
                symbol=symbol,
            )
        signature = str(entry.get("signature") or "").upper()
        if signature and signature != "LAND":
            raise _error(
                f"LAND reference {symbol} resolves to {signature}, expected LAND.",
                "invalid_reference_type",
                field="record",
                symbol=symbol,
                signature=signature,
                expected=["LAND"],
            )
        raw_value = entry.get("rawFormId")
        if not isinstance(raw_value, int) or isinstance(raw_value, bool):
            raw_value = parse_form_id(entry.get("formId")) if entry.get("formId") is not None else None
        if raw_value is None:
            raise _error(
                f"LAND reference {symbol} does not have a resolved FormID yet.",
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
        if record is not None and record.signature != b"LAND":
            raise _error(
                f"LAND reference {symbol} resolves to {record.signature.decode('ascii', 'replace')}, not LAND.",
                "invalid_reference_type",
                field="record",
                symbol=symbol,
                signature=record.signature.decode("ascii", "replace"),
                expected=["LAND"],
            )
        if record is None:
            raise _error(
                f"LAND reference {symbol} resolves to {hex32(raw)}, which is not in {target_name}.",
                "reference_not_found",
                field="record",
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
                    f"LAND reference {text!r} names plugin {explicit_plugin!r}, which is not a master of {target_name}.",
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
            local_slot = len(plugin.masters)
            local_raw = ((local_slot & 0xFF) << 24) | (raw & 0xFFFFFF)
            matches = [
                item
                for item in _records._iter_records(plugin.children)
                if item.form_id == local_raw
            ]
        if len(matches) == 1:
            if matches[0].signature != b"LAND":
                raise _error(
                    f"Record {text!r} is {matches[0].signature.decode('ascii', 'replace')}, not LAND.",
                    "invalid_record_signature",
                    field="record",
                    value=value,
                    signature=matches[0].signature.decode("ascii", "replace"),
                )
            return int(matches[0].form_id), matches[0], None
        if len(matches) > 1:
            raise _error(
                f"LAND reference {text!r} matches more than one record.",
                "ambiguous_reference",
                field="record",
                value=value,
            )
        raise _error(
            f"LAND record {text!r} was not found in {target_name}.",
            "reference_not_found",
            field="record",
            value=value,
            plugin=target_name,
        )
    matches = _find_record_by_editor_id(plugin, lookup_text)
    land_matches = [item for item in matches if item.signature == b"LAND"]
    if len(land_matches) == 1:
        return int(land_matches[0].form_id), land_matches[0], None
    if len(land_matches) > 1:
        raise _error(
            f"LAND EditorID {lookup_text!r} matches more than one record in {target_name}.",
            "ambiguous_reference",
            field="record",
            value=value,
        )
    if matches:
        signature = matches[0].signature.decode("ascii", "replace")
        raise _error(
            f"Record {value!r} is {signature}, not LAND.",
            "invalid_record_signature",
            field="record",
            value=value,
            signature=signature,
        )
    raise _error(
        f"LAND record {value!r} was not found in {target_name}.",
        "reference_not_found",
        field="record",
        value=value,
        plugin=target_name,
    )


def _linked_cell_for_landscape(
    plugin: _records.ParsedPlugin,
    land_raw_id: int,
) -> tuple[int, dict[str, Any]]:
    found = _find_land_path(plugin, land_raw_id)
    if found is None:
        raise _error(
            f"LAND record {hex32(land_raw_id)} was not found in the target plugin.",
            "reference_not_found",
            formId=hex32(land_raw_id),
        )
    _record, ancestors, _parent, _index = found
    if len(ancestors) < 2:
        raise _error(
            f"LAND record {hex32(land_raw_id)} is not inside a cell children group.",
            "invalid_cell_link",
            reason="landscape_not_linked",
            formId=hex32(land_raw_id),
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
            f"LAND record {hex32(land_raw_id)} is not in a type 9 temporary children group inside a matching type 6 cell children group.",
            "invalid_cell_link",
            reason="landscape_not_linked",
            formId=hex32(land_raw_id),
        )
    cell_raw_id = int.from_bytes(cell_children.label, "little")
    cell_found = _find_cell_path(plugin, cell_raw_id)
    if cell_found is None:
        raise _error(
            f"Landscape {hex32(land_raw_id)} links to missing cell {hex32(cell_raw_id)}.",
            "invalid_cell_link",
            reason="missing_cell_record",
            formId=hex32(land_raw_id),
            cellFormId=hex32(cell_raw_id),
        )
    info = _landscape_cell_info(plugin, cell_raw_id, require_empty=False)
    return cell_raw_id, info


# ---------------------------------------------------------------------------
# Master-slot remap that keeps LAND texture references valid
# ---------------------------------------------------------------------------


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


def _remap_self_slot_safe_landscape(
    plugin: _records.ParsedPlugin,
    *,
    old_self: int,
    new_self: int,
    target_name: str,
    target_bytes: bytes,
) -> list[dict[str, Any]]:
    """Add masters while remapping LAND texture FormIDs and other records safely."""
    if old_self == new_self:
        return []
    self_records = [
        record
        for record in _records._iter_records(plugin.children)
        if ((record.form_id >> 24) & 0xFF) == old_self
    ]
    other = [record for record in self_records if record.signature != b"LAND"]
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
        if record.signature == b"LAND":
            subrecords = _raw_subrecords(record)
            new_subrecords = _remap_land_texture_refs(
                subrecords, old_self=old_self, new_self=new_self
            )
            record.data = _new_records._build_record_payload(new_subrecords)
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
# bethkit reopen and verification
# ---------------------------------------------------------------------------


def _collect_snapshot_values(snapshot: Any) -> dict[str, list[Any]]:
    result: dict[str, list[Any]] = {}

    def add(path: str, value: Any) -> None:
        result.setdefault(path, []).append(value)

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
                add(str(path), value.value)

    for field in snapshot.fields:
        walk(field.value)
    return result


def _verify_land_draft(
    draft: bytes,
    *,
    target_name: str,
    raw_form_id: int,
    expected_subrecords: list[tuple[bytes, bytes]],
    cell_raw_id: int,
    expected_layers: list[dict[str, Any]],
    expected_flags: int,
    expected_vhgt: bytes | None,
) -> dict[str, Any]:
    try:
        parsed = _records.parse_plugin_bytes(draft, name=target_name)
    except EditingError as exc:
        raise _error(
            f"Staged landscape draft could not be parsed: {exc.message}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    found = _find_land_path(parsed, raw_form_id)
    if found is None:
        raise _error(
            "Staged draft is missing the LAND record.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )
    record, ancestors, _parent, _index = found
    actual_subrecords = _raw_subrecords(record)
    if actual_subrecords != list(expected_subrecords):
        raise _error(
            "Staged LAND record subrecords do not match the expected landscape data.",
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
            "Created or edited LAND is not in the target cell's type 9 temporary children group.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
            cellFormId=hex32(cell_raw_id),
        )
    cell_found = _find_cell_path(parsed, cell_raw_id)
    if cell_found is None:
        raise _error(
            "Target exterior CELL record is missing from the staged draft.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
            cellFormId=hex32(cell_raw_id),
        )
    _check_exterior_cell(cell_found[0], cell_raw_id)

    try:
        import bethkit as bk

        with bk.Plugin.from_bytes(draft, bk.Game.SKYRIM_SE, name=target_name) as plugin:
            bk_record = plugin.find_record(raw_form_id)
            if bk_record is None or bytes(bk_record.signature) != b"LAND":
                raise _error(
                    "bethkit could not reopen the LAND record from the draft.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
            actual_bk: list[tuple[bytes, bytes]] = []
            for index in range(bk_record.subrecord_count()):
                item = bk_record.subrecord_at(index)
                actual_bk.append((bytes(item.signature), bytes(item.raw_bytes)))
            if actual_bk != list(expected_subrecords):
                raise _error(
                    "bethkit reopened the LAND record with unexpected subrecords.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
            catalog = bk.SchemaCatalog.embedded()
            package = catalog.package(bk.Game.SKYRIM_SE)
            context = bk.SemanticContext(package)
            try:
                snapshot = context.snapshot(
                    bk_record, localized=plugin.is_localized
                )
                values = _collect_snapshot_values(snapshot)
            finally:
                context.close()
                package.close()
                catalog.close()
    except EditingError:
        raise
    except Exception as exc:
        raise _error(
            f"bethkit could not reopen the staged landscape draft: {type(exc).__name__}: {exc}",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        ) from exc

    flags_values = values.get("LAND/0:Flags/payload") or []
    if not flags_values or int(flags_values[0]) != int(expected_flags):
        raise _error(
            "bethkit schema decode reported unexpected LAND flags.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
            expectedFlags=int(expected_flags),
            decodedFlags=flags_values[:1],
        )
    height_verified = False
    if expected_vhgt is not None:
        offset, _heights, _tail = _decode_vhgt(expected_vhgt)
        decoded_offsets = values.get(
            "LAND/2:Vertex Height Map/payload/0:Offset"
        ) or []
        if not decoded_offsets or abs(float(decoded_offsets[0]) - float(offset)) > 1e-6:
            raise _error(
                "bethkit schema decode reported an unexpected VHGT height offset.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
            )
        expected_deltas = [
            struct.unpack_from("<b", expected_vhgt, 4 + i)[0]
            for i in range(SAMPLE_COUNT)
        ]
        decoded_deltas = values.get(
            "LAND/2:Vertex Height Map/payload/1:Rows/element/0:Columns/element"
        ) or []
        if len(decoded_deltas) != SAMPLE_COUNT or [
            int(item) for item in decoded_deltas
        ] != expected_deltas:
            raise _error(
                "bethkit schema decode reported unexpected VHGT height samples.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
                decodedSamples=len(decoded_deltas),
            )
        height_verified = True
    normal_values = values.get(
        "LAND/1:Vertex Normals/payload/element/0:Columns/element/2:Z"
    ) or []
    if normal_values and len(normal_values) != SAMPLE_COUNT:
        raise _error(
            "bethkit schema decode reported an unexpected VNML size.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )
    base_layers = [layer for layer in expected_layers if layer["kind"] == "base"]
    alpha_layers = [layer for layer in expected_layers if layer["kind"] == "alpha"]
    base_textures = [
        int(item)
        for item in (
            values.get(
                "LAND/4:Layers/repeat/0:Layer/0:Base Layer/0:Base Layer Header/payload/0:Texture"
            )
            or []
        )
    ]
    expected_base_textures = [int(layer.get("textureRaw") or 0) for layer in base_layers]
    if base_textures != expected_base_textures:
        raise _error(
            "bethkit schema decode reported unexpected base layer textures.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
            expected=expected_base_textures,
            decoded=base_textures,
        )
    alpha_textures = [
        int(item)
        for item in (
            values.get(
                "LAND/4:Layers/repeat/0:Layer/1:Alpha Layer/0:Alpha Layer Header/payload/0:Texture"
            )
            or []
        )
    ]
    expected_alpha_textures = [int(layer.get("textureRaw") or 0) for layer in alpha_layers]
    if alpha_textures != expected_alpha_textures:
        raise _error(
            "bethkit schema decode reported unexpected alpha layer textures.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
            expected=expected_alpha_textures,
            decoded=alpha_textures,
        )
    alpha_positions = [
        int(item)
        for item in (
            values.get(
                "LAND/4:Layers/repeat/0:Layer/1:Alpha Layer/1:Alpha Layer Data/payload/element/0:Position"
            )
            or []
        )
    ]
    expected_positions = [
        int(sample["position"])
        for layer in alpha_layers
        for sample in (layer.get("samples") or [])
    ]
    if alpha_positions != expected_positions:
        raise _error(
            "bethkit schema decode reported unexpected alpha layer positions.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
            expectedCount=len(expected_positions),
            decodedCount=len(alpha_positions),
        )
    alpha_opacities = [
        float(item)
        for item in (
            values.get(
                "LAND/4:Layers/repeat/0:Layer/1:Alpha Layer/1:Alpha Layer Data/payload/element/2:Opacity"
            )
            or []
        )
    ]
    expected_opacities = [
        float(sample["opacity"])
        for layer in alpha_layers
        for sample in (layer.get("samples") or [])
    ]
    if len(alpha_opacities) != len(expected_opacities) or any(
        abs(a - b) > 1e-6 for a, b in zip(alpha_opacities, expected_opacities)
    ):
        raise _error(
            "bethkit schema decode reported unexpected alpha layer opacities.",
            "draft_verification_failed",
            formId=hex32(raw_form_id),
        )
    return {
        "reopenedWith": "bethkit",
        "recordFound": True,
        "rawSubrecordsVerified": True,
        "placementVerified": True,
        "cellLinkVerified": True,
        "cellExteriorVerified": True,
        "fieldsVerified": True,
        "heightmapVerified": bool(height_verified),
        "layersVerified": True,
        "schemaDecoded": True,
        "baseLayerCount": len(base_layers),
        "alphaLayerCount": len(alpha_layers),
        "alphaSampleCount": len(expected_positions),
    }


def _identity_for_record(
    draft: bytes, target_name: str, raw_form_id: int
) -> dict[str, Any]:
    plugin = _field_edit._open_plugin(draft, target_name)
    try:
        record = plugin.find_record(raw_form_id)
        if record is None:
            raise _error(
                f"LAND record {hex32(raw_form_id)} is missing from the staged draft.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
            )
        return _field_edit._record_summary(record, target_name)
    finally:
        try:
            plugin.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Shared input normalization
# ---------------------------------------------------------------------------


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
        error_cls=LandscapeError,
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


def _symbol_name_from_ref(value: Any) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("$") and len(text) > 1:
            return text
        return None
    if isinstance(value, dict):
        for key, item in value.items():
            if _canon(key) == "symbol" and isinstance(item, str):
                text = item.strip()
                return text if text.startswith("$") else "$" + text
            if _canon(key) in ("reference", "ref", "record", "cell") and isinstance(item, str):
                text = item.strip()
                if text.startswith("$") and len(text) > 1:
                    return text
    return None


def _layer_counts(layers: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(layers),
        "base": sum(1 for layer in layers if layer["kind"] == "base"),
        "alpha": sum(1 for layer in layers if layer["kind"] == "alpha"),
        "alphaSamples": sum(
            len(layer.get("samples") or [])
            for layer in layers
            if layer["kind"] == "alpha"
        ),
    }


def _layer_signatures(layers: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    result: list[tuple[Any, ...]] = []
    for layer in sorted(
        layers,
        key=lambda item: (
            int(item["quadrant"]),
            0 if item["kind"] == "base" else 1,
            int(item["layer"]),
        ),
    ):
        samples = tuple(
            (
                int(sample["position"]),
                int(sample.get("unused", 0)),
                round(float(sample["opacity"]), 6),
            )
            for sample in (layer.get("samples") or [])
        )
        result.append(
            (
                layer["kind"],
                int(layer["quadrant"]),
                int(layer["layer"]),
                int(layer.get("unused", 0)),
                int(layer.get("textureRaw") or 0),
                samples,
            )
        )
    return result


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def create_landscape(
    target: str | Path,
    *,
    cell: Any = None,
    editor_id: str | None = None,
    form_id: str | int | None = None,
    heightmap: Any = None,
    height_updates: Any = None,
    normals: Any = None,
    vertex_colors: Any = None,
    layers: Any = None,
    flags: Any = None,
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
    """Create a LAND record for an exterior CELL and link it to that cell.

    The LAND record is placed in the cell's type 9 temporary children group
    inside the type 6 cell children group labeled by the cell FormID. Height
    map input accepts a 33 by 33 nested array or a flat list of 1089 finite
    heights. Height updates accept selected x, y, height samples. Terrain
    layers accept a list of layer objects or a quadrant map with base and
    alpha textures that resolve to LTEX records. The call previews a pending
    plan by default and applies it once with apply=True. Missing textures,
    interior cell targets, invalid dimensions, and out-of-range samples fail
    before any plan is staged or any file is written.
    """
    _normalize_common_flags(apply, force, allow_official_master)
    if cell is None:
        raise _error(
            "Landscape creation requires an exterior cell reference.",
            "missing_cell",
            field="cell",
        )
    clean_editor_id = _normalize_editor_id(editor_id)
    clean_symbol = _normalize_symbol(symbol)
    if flags is not None:
        clean_flags_override = _int_value(flags, "flags", 0, 0xFFFFFFFF, "invalid_landscape_flags")
    else:
        clean_flags_override = None
    lookup = resolve_form_id or lookup_record
    if heightmap is not None:
        base_heights = _height_values(heightmap)
    else:
        base_heights = [0.0] * SAMPLE_COUNT
    updates = _parse_height_updates(height_updates)
    if updates:
        base_heights = _apply_height_updates(base_heights, updates)
    normal_payload = (
        _fixed_payload(normals, "normals", VNML_SIZE, "invalid_landscape_raw")
        if normals is not None
        else DEFAULT_NORMALS
    )
    color_payload = (
        _fixed_payload(vertex_colors, "vertex_colors", VCLR_SIZE, "invalid_landscape_raw")
        if vertex_colors is not None
        else DEFAULT_COLORS
    )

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

        cell_raw_base, cell_record_base, cell_symbol = _resolve_cell_reference(
            base_plugin,
            target_name=target_name,
            value=cell,
            symbolic_refs=symbolic_refs,
        )
        cell_origin, cell_object_id = _record_origin_object(
            cell_record_base, base_plugin, target_name
        )
        cell_info_base = _landscape_cell_info(
            base_plugin, cell_raw_base, require_empty=True
        )
        cell_info_base["resolution"] = (
            {"symbol": cell_symbol} if cell_symbol else {"source": "draft"}
        )

        resolver = _AuthoringResolver(
            draft_bytes=base_bytes,
            target_name=target_name,
            base_masters=base_masters,
            symbolic_refs=symbolic_refs,
            lookup=lookup,
            error_cls=LandscapeError,
        )
        parsed_layers = _parse_layers_input(layers, resolver)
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
        for layer in parsed_layers:
            canonical = layer["textureResolution"]
            raw = resolver.encode(canonical)
            layer["textureRaw"] = raw
            canonical["rawFormId"] = raw
            canonical["formId"] = hex32(raw)

        allocation = _new_records.allocate_local_form_id(
            base_plugin, target_name, requested=form_id
        )
        object_id = int(allocation["objectId"])
        new_raw_form_id = ((len(final_masters) & 0xFF) << 24) | object_id

        land_flags = (
            clean_flags_override
            if clean_flags_override is not None
            else DEFAULT_LAND_FLAGS | (LAND_FLAG_LAYERS if parsed_layers else 0)
        )
        vhgt_payload, height_offset, decoded_heights = _encode_vhgt(base_heights)
        subrecords: list[tuple[bytes, bytes]] = [
            (b"DATA", struct.pack("<I", int(land_flags) & 0xFFFFFFFF)),
            (b"VNML", normal_payload),
            (b"VHGT", vhgt_payload),
            (b"VCLR", color_payload),
        ]
        subrecords.extend(_build_layer_subrecords(parsed_layers))
        subrecords = _new_records._apply_editor_id(subrecords, clean_editor_id)
        payload = _new_records._build_record_payload(subrecords)
        new_record = _records.RawRecord(
            signature=b"LAND",
            flags=0,
            form_id=new_raw_form_id,
            header_tail=_new_records._header_tail(_new_records.DEFAULT_FORM_VERSION),
            data=payload,
        )

        working = _records.parse_plugin_bytes(base_bytes, name=target_name)
        remapped: list[dict[str, Any]] = []
        if final_masters != base_masters:
            remapped = _remap_self_slot_safe_landscape(
                working,
                old_self=len(base_masters),
                new_self=len(final_masters),
                target_name=target_name,
                target_bytes=base_bytes,
            )
            _records._set_masters(working, final_masters)
        placement = _place_landscape_in_cell(
            working,
            target_name=target_name,
            cell_origin=cell_origin,
            cell_object_id=cell_object_id,
            new_record=new_record,
        )
        _records._set_num_records(working)
        final_draft = working.to_bytes()
        final_cell_raw = int(placement["cellRawFormId"])
        verification = _verify_land_draft(
            final_draft,
            target_name=target_name,
            raw_form_id=new_raw_form_id,
            expected_subrecords=subrecords,
            cell_raw_id=final_cell_raw,
            expected_layers=parsed_layers,
            expected_flags=int(land_flags),
            expected_vhgt=vhgt_payload,
        )
        identity = _identity_for_record(final_draft, target_name, new_raw_form_id)
        final_editor_id = identity.get("editorId")
        cell_info = _landscape_cell_info(
            _records.parse_plugin_bytes(final_draft, name=target_name),
            final_cell_raw,
            require_empty=False,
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
            "signature": "LAND",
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
                    "signature": "LAND",
                    "editorId": final_editor_id,
                    "plugin": target_name,
                    "origin": target_name,
                    "references": [],
                }
            )
        usage_list = list(resolver.usage_list)
        if cell_symbol:
            usage_list.append({"symbol": cell_symbol})
        layer_reports = [
            _layer_report(layer, masters=final_masters, target_name=target_name)
            for layer in parsed_layers
        ]
        texture_references = [
            {
                "quadrant": int(layer["quadrant"]),
                "layer": int(layer["layer"]),
                "kind": layer["kind"],
                **(_layer_texture_report(layer, masters=final_masters, target_name=target_name)),
            }
            for layer in parsed_layers
        ]
        counts = _layer_counts(parsed_layers)
        height_report = _height_report(
            vhgt_payload, updates_count=len(updates) if updates else None
        )
        schema_decoded, schema_error, schema_warnings, schema_findings = (
            _schema_findings_for(
                final_draft, target_name, new_raw_form_id, identity
            )
        )
        summary_text = (
            f"Create LAND {hex32(new_raw_form_id)}"
            + (f" ({final_editor_id})" if final_editor_id else "")
            + f" for exterior CELL {hex32(final_cell_raw)}"
            + (f" ({cell_info.get('editorId')})" if cell_info.get("editorId") else "")
            + f" with 33x33 heightmap ({height_report['minHeight']:.3f} to "
            f"{height_report['maxHeight']:.3f}) and {counts['total']} terrain layer(s)"
            + (f", {counts['alphaSamples']} alpha sample(s)" if counts["alphaSamples"] else "")
            + "."
        )
        report = {
            "action": "landscape_create",
            "mode": "raw",
            "targetPath": str(target_path),
            "plugin": target_name,
            "record": identity,
            "signature": "LAND",
            "formId": hex32(new_raw_form_id),
            "rawFormId": new_raw_form_id,
            "editorId": final_editor_id,
            "symbol": clean_symbol,
            "source": "raw",
            "cell": cell_info,
            "flags": int(land_flags),
            "heightmap": height_report,
            "vnmlBytes": len(normal_payload),
            "vclrBytes": len(color_payload),
            "layers": layer_reports,
            "layerCount": counts["total"],
            "baseLayerCount": counts["base"],
            "alphaLayerCount": counts["alpha"],
            "alphaSampleCount": counts["alphaSamples"],
            "textureReferences": texture_references,
            "references": {
                "cell": cell_info,
                "textures": texture_references,
            },
            "mastersBefore": list(base_masters),
            "mastersAfter": final_masters,
            "addedMasters": added_masters,
            "remappedSelfRecords": remapped,
            "formIdAllocations": copy.deepcopy(allocations),
            "symbolicReferences": copy.deepcopy(symbolic_refs),
            "verification": verification,
            "schemaDecoded": schema_decoded,
            "schemaError": schema_error,
            "schemaWarnings": schema_warnings,
            "schemaFindings": schema_findings,
            "summaryText": summary_text,
        }
        operation_entry = {
            "op": "landscape_create",
            "signature": "LAND",
            "formId": hex32(new_raw_form_id),
            "rawFormId": new_raw_form_id,
            "origin": target_name,
            "objectId": hex24(object_id),
            "editorId": final_editor_id,
            "symbol": clean_symbol,
            "cellFormId": hex32(final_cell_raw),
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
            preview_key="landscape",
            operation_entry=operation_entry,
            identity=identity,
            raw_form_id=new_raw_form_id,
            schema_findings=schema_findings,
            schema_warnings=schema_warnings,
            schema_decoded=schema_decoded,
            schema_error=schema_error,
            kind="landscape_create",
            action="landscape_create",
            apply=apply,
            force=force,
            home=home,
            workspace=workspace,
        )
        result.update(
            {
                "action": "landscape_create",
                "landscape": report,
                "cell": cell_info,
                "flags": int(land_flags),
                "heightmap": height_report,
                "layers": layer_reports,
                "layerCount": counts["total"],
                "baseLayerCount": counts["base"],
                "alphaLayerCount": counts["alpha"],
                "alphaSampleCount": counts["alphaSamples"],
                "textureReferences": texture_references,
                "verification": verification,
                "mode": "raw",
            }
        )
        return result


def edit_landscape(
    target: str | Path,
    record: Any = None,
    *,
    cell: Any = None,
    heightmap: Any = None,
    height_updates: Any = None,
    normals: Any = None,
    vertex_colors: Any = None,
    layers: Any = None,
    layer_updates: Any = None,
    flags: Any = None,
    plan_id: str | None = None,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    resolve_form_id: Callable[[Any], Any] | None = None,
    lookup_record: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Edit an existing LAND record's height map, layers, or textures.

    Pass record to select a LAND record by FormID, EditorID, or plan symbol,
    or pass cell to select the LAND linked to that exterior cell. heightmap
    replaces all 1089 height samples. height_updates updates selected samples.
    layers replaces all terrain layers. layer_updates updates existing layer
    textures or replaces alpha samples for one layer. normals, vertex_colors,
    and flags replace the matching fields. The default previews changes and
    validation without writing; apply=True applies the plan once.
    """
    _normalize_common_flags(apply, force, allow_official_master)
    if (
        heightmap is None
        and height_updates is None
        and normals is None
        and vertex_colors is None
        and layers is None
        and layer_updates is None
        and flags is None
    ):
        raise _error(
            "No landscape edits were requested.",
            "invalid_edit",
        )
    if height_updates is not None:
        _parse_height_updates(height_updates)
    if normals is not None:
        _fixed_payload(normals, "normals", VNML_SIZE, "invalid_landscape_raw")
    if vertex_colors is not None:
        _fixed_payload(vertex_colors, "vertex_colors", VCLR_SIZE, "invalid_landscape_raw")
    if flags is not None:
        _int_value(flags, "flags", 0, 0xFFFFFFFF, "invalid_landscape_flags")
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
            explicit_cell_raw, explicit_cell_record, cell_symbol = _resolve_cell_reference(
                base_plugin,
                target_name=target_name,
                value=cell,
                symbolic_refs=symbolic_refs,
            )
            _landscape_cell_info(
                base_plugin, explicit_cell_raw, require_empty=False
            )
        if record is not None:
            target_raw_base, target_record_base, target_symbol = _resolve_land_record_reference(
                base_plugin,
                target_name=target_name,
                value=record,
                symbolic_refs=symbolic_refs,
            )
            linked_cell_raw, cell_info_before = _linked_cell_for_landscape(
                base_plugin, target_raw_base
            )
            if explicit_cell_raw is not None and explicit_cell_raw != linked_cell_raw:
                raise _error(
                    f"LAND record {hex32(target_raw_base)} is linked to cell "
                    f"{hex32(linked_cell_raw)}, not cell {hex32(explicit_cell_raw)}.",
                    "invalid_cell_link",
                    reason="cell_mismatch",
                    formId=hex32(target_raw_base),
                    cellFormId=hex32(explicit_cell_raw),
                    linkedCellFormId=hex32(linked_cell_raw),
                )
            cell_raw_base = linked_cell_raw
        elif explicit_cell_raw is not None:
            cell_raw_base = explicit_cell_raw
            cell_info_before = _landscape_cell_info(
                base_plugin, cell_raw_base, require_empty=False
            )
            cell_found = _find_cell_path(base_plugin, cell_raw_base)
            assert cell_found is not None
            label = _cell_group_label(cell_raw_base)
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
            landscapes = (
                [
                    child
                    for child in temp_group.children
                    if isinstance(child, _records.RawRecord)
                    and child.signature == b"LAND"
                ]
                if temp_group is not None
                else []
            )
            if not landscapes:
                raise _error(
                    f"Exterior cell {hex32(cell_raw_base)} has no linked LAND record.",
                    "landscape_not_found",
                    cellFormId=hex32(cell_raw_base),
                )
            if len(landscapes) > 1:
                raise _error(
                    f"Exterior cell {hex32(cell_raw_base)} has more than one linked LAND record.",
                    "ambiguous_landscape",
                    cellFormId=hex32(cell_raw_base),
                    landscapeFormIds=[hex32(item.form_id) for item in landscapes],
                )
            target_raw_base = int(landscapes[0].form_id)
            target_record_base = landscapes[0]
            cell_info_before["existingLandscapeFormIds"] = [
                hex32(target_raw_base)
            ]
        else:
            raise _error(
                "Landscape edit requires a record or cell reference.",
                "missing_landscape_ref",
            )
        target_origin, target_object_id = _record_origin_object(
            target_record_base, base_plugin, target_name
        )
        cell_found = _find_cell_path(base_plugin, cell_raw_base)
        assert cell_found is not None
        cell_origin, cell_object_id = _record_origin_object(
            cell_found[0], base_plugin, target_name
        )
        before_components = _parse_land_subrecords(
            _raw_subrecords(target_record_base)
        )

        resolver = _AuthoringResolver(
            draft_bytes=base_bytes,
            target_name=target_name,
            base_masters=base_masters,
            symbolic_refs=symbolic_refs,
            lookup=lookup,
            error_cls=LandscapeError,
        )
        replacement_layers = (
            _parse_layers_input(layers, resolver) if layers is not None else None
        )
        update_specs = (
            _parse_layer_updates(layer_updates, resolver)
            if layer_updates is not None
            else []
        )

        update_list = (
            _parse_height_updates(height_updates)
            if height_updates is not None
            else []
        )
        new_heights: list[float] | None = None
        new_tail = b"\x00\x00\x00"
        if heightmap is not None:
            new_heights = _height_values(heightmap)
        if height_updates is not None:
            if new_heights is None:
                if before_components.get("vhgt") is None:
                    raise _error(
                        "Cannot update heightmap samples: LAND has no VHGT subrecord.",
                        "missing_heightmap",
                        subrecord="VHGT",
                    )
                _old_offset, existing_heights, new_tail = _decode_vhgt(
                    before_components["vhgt"]
                )
                new_heights = _apply_height_updates(existing_heights, update_list)
            else:
                new_heights = _apply_height_updates(new_heights, update_list)
        new_normals = (
            _fixed_payload(normals, "normals", VNML_SIZE, "invalid_landscape_raw")
            if normals is not None
            else None
        )
        new_colors = (
            _fixed_payload(vertex_colors, "vertex_colors", VCLR_SIZE, "invalid_landscape_raw")
            if vertex_colors is not None
            else None
        )
        explicit_flags = (
            _int_value(flags, "flags", 0, 0xFFFFFFFF, "invalid_landscape_flags")
            if flags is not None
            else None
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

        working = _records.parse_plugin_bytes(base_bytes, name=target_name)
        remapped: list[dict[str, Any]] = []
        if final_masters != base_masters:
            remapped = _remap_self_slot_safe_landscape(
                working,
                old_self=len(base_masters),
                new_self=len(final_masters),
                target_name=target_name,
                target_bytes=base_bytes,
            )
            _records._set_masters(working, final_masters)
        new_target_raw = _raw_id_for_identity(
            target_origin, target_object_id, target_name, final_masters
        )
        new_cell_raw = _raw_id_for_identity(
            cell_origin, cell_object_id, target_name, final_masters
        )
        target_record_working = next(
            (
                item
                for item in _records._iter_records(working.children)
                if item.form_id == new_target_raw and item.signature == b"LAND"
            ),
            None,
        )
        if target_record_working is None:
            raise _error(
                f"LAND record {hex32(new_target_raw)} is missing from the working plugin.",
                "record_not_found",
                formId=hex32(new_target_raw),
            )
        cell_info = _landscape_cell_info(
            working, new_cell_raw, require_empty=False
        )
        components = _parse_land_subrecords(
            _raw_subrecords(target_record_working)
        )
        before_snapshot = {
            "flags": components.get("flags"),
            "heightmap": (
                _height_report(components["vhgt"])
                if components.get("vhgt") is not None
                else None
            ),
            "layers": copy.deepcopy(
                [
                    _layer_report(
                        layer, masters=base_masters, target_name=target_name
                    )
                    for layer in components.get("layers") or []
                ]
            ),
        }

        changed_parts: list[str] = []
        if new_heights is not None:
            if components.get("vhgt") is not None:
                _o, _h, new_tail = _decode_vhgt(components["vhgt"])
            vhgt_payload, _offset, _decoded = _encode_vhgt(
                new_heights, tail=new_tail
            )
            components["vhgt"] = vhgt_payload
            if components.get("vnml") is None:
                components["vnml"] = DEFAULT_NORMALS
            changed_parts.append(
                "heightmap updated"
                + (f" ({len(update_list)} sample(s))" if update_list else " (replaced)")
            )
        if new_normals is not None:
            components["vnml"] = new_normals
            changed_parts.append("vertex normals replaced")
        if new_colors is not None:
            components["vclr"] = new_colors
            changed_parts.append("vertex colors replaced")
        if replacement_layers is not None:
            encoded_layers: list[dict[str, Any]] = []
            for layer in replacement_layers:
                canonical = layer["textureResolution"]
                raw = resolver.encode(canonical)
                layer["textureRaw"] = raw
                canonical["rawFormId"] = raw
                canonical["formId"] = hex32(raw)
                encoded_layers.append(layer)
            components["layers"] = encoded_layers
            changed_parts.append(
                f"layers replaced ({len(encoded_layers)} layer(s))"
            )
        if update_specs:
            for update in update_specs:
                quadrant = int(update["quadrant"])
                layer_index = int(update["layer"])
                kind = "base" if layer_index == -1 else "alpha"
                matches = [
                    layer
                    for layer in components.get("layers") or []
                    if layer["kind"] == kind
                    and int(layer["quadrant"]) == quadrant
                    and int(layer["layer"]) == layer_index
                ]
                if not matches:
                    raise _error(
                        f"Layer {(quadrant, layer_index)} does not exist in LAND {hex32(new_target_raw)}.",
                        "layer_not_found",
                        quadrant=quadrant,
                        layer=layer_index,
                        formId=hex32(new_target_raw),
                    )
                layer = matches[0]
                changed_here = False
                if update.get("textureResolution") is not None:
                    canonical = update["textureResolution"]
                    raw = resolver.encode(canonical)
                    layer["textureRaw"] = raw
                    layer["textureInput"] = update.get("textureInput")
                    layer["textureResolution"] = canonical
                    canonical["rawFormId"] = raw
                    canonical["formId"] = hex32(raw)
                    changed_here = True
                if update.get("hasSamples"):
                    if layer["kind"] == "base":
                        raise _error(
                            "Base layers cannot have alpha samples.",
                            "invalid_layer_update",
                            quadrant=quadrant,
                            layer=layer_index,
                        )
                    layer["samples"] = copy.deepcopy(update["samples"])
                    changed_here = True
                if changed_here:
                    changed_parts.append(
                        f"layer {(quadrant, layer_index)} updated"
                    )
        if explicit_flags is not None:
            components["flags"] = explicit_flags
            changed_parts.append(f"flags set to {explicit_flags}")
        else:
            current_flags = components.get("flags")
            if current_flags is None:
                current_flags = DEFAULT_LAND_FLAGS
            current_flags = int(current_flags)
            if components.get("vhgt") is not None or components.get("vnml") is not None:
                current_flags |= LAND_FLAG_VERTEX_NORMALS_HEIGHT
            if components.get("vclr") is not None:
                current_flags |= LAND_FLAG_VERTEX_COLORS
            else:
                current_flags &= ~LAND_FLAG_VERTEX_COLORS
            if components.get("layers"):
                current_flags |= LAND_FLAG_LAYERS
            else:
                current_flags &= ~LAND_FLAG_LAYERS
            if current_flags != components.get("flags"):
                changed_parts.append(
                    f"flags {components.get('flags')} -> {current_flags}"
                )
            components["flags"] = current_flags

        rebuilt_subrecords = _rebuild_land_subrecords(components)
        rebuilt_payload = _new_records._build_record_payload(rebuilt_subrecords)
        target_record_working.data = rebuilt_payload
        target_record_working.flags = (
            int(target_record_working.flags) & ~_records.COMPRESSED_FLAG
        )
        _records._set_num_records(working)
        final_draft = working.to_bytes()
        verification = _verify_land_draft(
            final_draft,
            target_name=target_name,
            raw_form_id=new_target_raw,
            expected_subrecords=rebuilt_subrecords,
            cell_raw_id=new_cell_raw,
            expected_layers=list(components.get("layers") or []),
            expected_flags=int(components.get("flags") or 0),
            expected_vhgt=components.get("vhgt"),
        )
        identity = _identity_for_record(final_draft, target_name, new_target_raw)

        before_sigs = _layer_signatures(before_components.get("layers") or [])
        after_sigs = _layer_signatures(components.get("layers") or [])
        if before_sigs != after_sigs and not any(
            item.startswith("layers") or item.startswith("layer ")
            for item in changed_parts
        ):
            changed_parts.append("layers changed")
        before_height_hex = (
            before_components["vhgt"].hex()
            if before_components.get("vhgt") is not None
            else None
        )
        after_height_hex = (
            components["vhgt"].hex()
            if components.get("vhgt") is not None
            else None
        )
        changed = (
            bool(changed_parts)
            or before_height_hex != after_height_hex
            or before_components.get("flags") != components.get("flags")
            or before_sigs != after_sigs
            or before_components.get("vnml") != components.get("vnml")
            or before_components.get("vclr") != components.get("vclr")
        )
        if final_masters != base_masters:
            _new_records._remap_plan_entries(
                allocations,
                symbolic_refs,
                prior_operations,
                len(base_masters),
                len(final_masters),
            )
        after_layers = list(components.get("layers") or [])
        layer_reports = [
            _layer_report(layer, masters=final_masters, target_name=target_name)
            for layer in after_layers
        ]
        texture_references = [
            {
                "quadrant": int(layer["quadrant"]),
                "layer": int(layer["layer"]),
                "kind": layer["kind"],
                **(_layer_texture_report(layer, masters=final_masters, target_name=target_name)),
            }
            for layer in after_layers
        ]
        counts = _layer_counts(after_layers)
        after_height = (
            _height_report(components["vhgt"])
            if components.get("vhgt") is not None
            else None
        )
        before_height = (
            _height_report(before_components["vhgt"])
            if before_components.get("vhgt") is not None
            else None
        )
        before_layer_count = _layer_counts(
            list(before_components.get("layers") or [])
        )
        if before_layer_count != counts and not any(
            item.startswith("layers") or item.startswith("layer ")
            for item in changed_parts
        ):
            changed_parts.append(
                f"layers {before_layer_count['total']} -> {counts['total']}"
            )
        if added_masters:
            changed_parts.append(
                f"added masters {', '.join(added_masters)}"
            )
        if not changed:
            summary_text = (
                f"Edit LAND {hex32(new_target_raw)}: no visible change."
            )
        else:
            summary_text = (
                f"Edit LAND {hex32(new_target_raw)}"
                + (
                    f" ({identity.get('editorId')})"
                    if identity.get("editorId")
                    else ""
                )
                + f" for exterior CELL {hex32(new_cell_raw)}: "
                + ("; ".join(changed_parts) if changed_parts else "landscape data updated")
                + "."
            )
        schema_decoded, schema_error, schema_warnings, schema_findings = (
            _schema_findings_for(
                final_draft, target_name, new_target_raw, identity
            )
        )
        cell_info["resolution"] = (
            {"symbol": cell_symbol} if cell_symbol else {"source": "draft"}
        )
        report = {
            "action": "landscape_edit",
            "mode": "raw",
            "targetPath": str(target_path),
            "plugin": target_name,
            "record": identity,
            "signature": "LAND",
            "formId": hex32(new_target_raw),
            "rawFormId": new_target_raw,
            "editorId": identity.get("editorId"),
            "symbol": target_symbol,
            "cell": cell_info,
            "flags": int(components.get("flags") or 0),
            "heightmap": after_height,
            "heightmapBefore": before_height,
            "layers": layer_reports,
            "layersBefore": before_snapshot["layers"],
            "layerCount": counts["total"],
            "baseLayerCount": counts["base"],
            "alphaLayerCount": counts["alpha"],
            "alphaSampleCount": counts["alphaSamples"],
            "textureReferences": texture_references,
            "references": {
                "cell": cell_info,
                "textures": texture_references,
            },
            "mastersBefore": list(base_masters),
            "mastersAfter": final_masters,
            "addedMasters": added_masters,
            "remappedSelfRecords": remapped,
            "changed": changed,
            "changes": {
                "summary": list(changed_parts),
                "before": before_snapshot,
                "after": {
                    "flags": int(components.get("flags") or 0),
                    "heightmap": after_height,
                    "layerCount": counts["total"],
                },
            },
            "verification": verification,
            "schemaDecoded": schema_decoded,
            "schemaError": schema_error,
            "schemaWarnings": schema_warnings,
            "schemaFindings": schema_findings,
            "summaryText": summary_text,
        }
        usage_list = list(resolver.usage_list)
        if target_symbol:
            usage_list.append({"symbol": target_symbol})
        if cell_symbol:
            usage_list.append({"symbol": cell_symbol})
        operation_entry = {
            "op": "landscape_edit",
            "signature": "LAND",
            "formId": hex32(new_target_raw),
            "rawFormId": new_target_raw,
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
            preview_key="landscape",
            operation_entry=operation_entry,
            identity=identity,
            raw_form_id=new_target_raw,
            schema_findings=schema_findings,
            schema_warnings=schema_warnings,
            schema_decoded=schema_decoded,
            schema_error=schema_error,
            kind="landscape_edit",
            action="landscape_edit",
            apply=apply,
            force=force,
            home=home,
            workspace=workspace,
        )
        result.update(
            {
                "action": "landscape_edit",
                "landscape": report,
                "cell": cell_info,
                "flags": int(components.get("flags") or 0),
                "heightmap": after_height,
                "layers": layer_reports,
                "layerCount": counts["total"],
                "baseLayerCount": counts["base"],
                "alphaLayerCount": counts["alpha"],
                "alphaSampleCount": counts["alphaSamples"],
                "textureReferences": texture_references,
                "verification": verification,
                "changed": changed,
                "changes": report["changes"],
                "mode": "raw",
            }
        )
        return result


landscape_create = create_landscape
landscape_edit = edit_landscape


__all__ = [
    "DEFAULT_LAND_FLAGS",
    "GRID_SIZE",
    "LandscapeError",
    "SAMPLE_COUNT",
    "create_landscape",
    "edit_landscape",
    "landscape_create",
    "landscape_edit",
]
