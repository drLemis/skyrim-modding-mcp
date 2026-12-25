"""Reference (REFR/ACHR) placement in existing interior and exterior cells."""

from __future__ import annotations

import copy
import math
import struct
from pathlib import Path
from typing import Any, Callable

from ..ids import hex24, hex32, parse_form_id
from . import new_records as _new_records
from . import records as _records
from .errors import EditingError
from .paths import EDIT_LOCK, resolve_target_path
from .plugins import OFFICIAL_MASTERS, PLUGIN_SUFFIXES
from .service import apply_plan, load_pending_plan, update_plan
from .store import load_plan, read_draft

REFR_SIGNATURE = "REFR"
ACHR_SIGNATURE = "ACHR"
CELL_SIGNATURE = "CELL"
ACTOR_BASE_SIGNATURE = "NPC_"
PERSISTENT_FLAG = 0x400
MAX_SUBRECORD_BYTES = 0xFFFF
GROUP_REST = b"\x00" * 8
CELL_CHILDREN_GROUP_TYPE = 6
PERSISTENT_CHILDREN_GROUP_TYPE = 8
TEMPORARY_CHILDREN_GROUP_TYPE = 9
CELL_INTERIOR_FLAG = 0x1
DATA_SIZE = 24
XLOC_SIZE = 12

PLACEABLE_BASE_SIGNATURES = frozenset(
    {
        "ACTI",
        "ANIO",
        "CONT",
        "DOOR",
        "FLOR",
        "FURN",
        "GRAS",
        "HAZD",
        "LIGH",
        "MSTT",
        "MOVT",
        "NPC_",
        "SCOL",
        "STAT",
        "TREE",
        "WATR",
    }
)
OWNER_SIGNATURES = frozenset({"FACT", "NPC_"})
KEY_SIGNATURES = frozenset({"KEYM"})


class ReferencePlaceError(EditingError):
    """Structured error for reference placement and validation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_reference_place",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


def _error(
    message: str, code: str = "invalid_reference_place", **details: Any
) -> ReferencePlaceError:
    return ReferencePlaceError(message, code=code, **details)


def _canon(key: Any) -> str:
    return str(key).strip().casefold().replace("_", "").replace("-", "").replace(" ", "")


def _int_value(
    value: Any,
    label: str,
    minimum: int,
    maximum: int,
    code: str,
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


def _float_value(
    value: Any,
    label: str,
    code: str = "invalid_transform",
    *,
    positive: bool = False,
) -> float:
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
    if positive and number <= 0:
        raise _error(
            f"{label} must be greater than zero.",
            code,
            field=label,
            value=number,
        )
    return number


def _vector3(
    value: Any,
    label: str,
    *,
    required: bool,
    allow_partial: bool,
) -> dict[str, float] | None:
    if value is None:
        if required:
            raise _error(
                f"{label} is required as an x/y/z object or three-number list.",
                "invalid_transform",
                field=label,
            )
        return None
    if isinstance(value, dict):
        values: dict[str, Any] = {}
        for key, item in value.items():
            canon = _canon(key)
            if canon not in ("x", "y", "z"):
                raise _error(
                    f"{label} has unknown coordinate key {key!r}.",
                    "invalid_transform",
                    field=label,
                    key=str(key),
                )
            values[canon] = item
        if not allow_partial and not {"x", "y", "z"}.issubset(values):
            raise _error(
                f"{label} requires x, y, and z values.",
                "invalid_transform",
                field=label,
            )
        return {
            axis: _float_value(values.get(axis, 0.0), f"{label}.{axis}")
            for axis in ("x", "y", "z")
        }
    if isinstance(value, (list, tuple)):
        if len(value) != 3:
            raise _error(
                f"{label} must contain exactly three numbers.",
                "invalid_transform",
                field=label,
                size=len(value),
            )
        return {
            axis: _float_value(value[index], f"{label}.{axis}")
            for index, axis in enumerate(("x", "y", "z"))
        }
    raise _error(
        f"{label} must be an x/y/z object or a three-number list.",
        "invalid_transform",
        field=label,
    )


def _normalize_transform(
    *,
    position: Any,
    coordinates: Any,
    rotation: Any,
    scale: Any,
) -> tuple[dict[str, float], dict[str, float], float, bytes]:
    if position is not None and coordinates is not None:
        raise _error(
            "Pass either position or coordinates, not both.",
            "invalid_transform",
            field="position",
        )
    location = position if position is not None else coordinates
    if location is None:
        raise _error(
            "Reference placement requires position or coordinates.",
            "invalid_transform",
            field="position",
        )
    normalized_position = _vector3(
        location, "position" if position is not None else "coordinates",
        required=True,
        allow_partial=False,
    )
    assert normalized_position is not None
    normalized_rotation = _vector3(
        rotation, "rotation", required=False, allow_partial=True
    ) or {"x": 0.0, "y": 0.0, "z": 0.0}
    normalized_scale = _float_value(scale, "scale", positive=True)
    data = struct.pack(
        "<6f",
        normalized_position["x"],
        normalized_position["y"],
        normalized_position["z"],
        normalized_rotation["x"],
        normalized_rotation["y"],
        normalized_rotation["z"],
    )
    return normalized_position, normalized_rotation, normalized_scale, data


def _normalize_lock(lock: Any) -> dict[str, Any]:
    if lock is None:
        raise _error("lock is not set.", "invalid_lock", field="lock")
    if isinstance(lock, int) and not isinstance(lock, bool):
        level = _int_value(lock, "lock.level", 0, 255, "invalid_lock")
        return {"level": level, "key": None, "flags": 0}
    if not isinstance(lock, dict):
        raise _error(
            "lock must be a lock level integer or an object with level, key, and flags.",
            "invalid_lock",
            field="lock",
        )
    values: dict[str, Any] = {}
    for key, item in lock.items():
        canon = _canon(key)
        if canon in ("level", "locklevel"):
            values["level"] = item
        elif canon in ("key", "lockkey", "keyref"):
            values["key"] = item
        elif canon == "flags":
            values["flags"] = item
        else:
            raise _error(
                f"lock has unknown key {key!r}.",
                "invalid_lock",
                field="lock",
                key=str(key),
            )
    return {
        "level": _int_value(values.get("level", 1), "lock.level", 0, 255, "invalid_lock"),
        "key": values.get("key"),
        "flags": _int_value(values.get("flags", 0), "lock.flags", 0, 255, "invalid_lock"),
    }


def _lock_payload(level: int, key_raw: int, flags: int) -> bytes:
    return struct.pack("<B3xIB3x", level, key_raw & 0xFFFFFFFF, flags)


def build_reference_subrecords(
    *,
    signature: str = REFR_SIGNATURE,
    base: Any,
    position: Any = None,
    coordinates: Any = None,
    rotation: Any = None,
    scale: Any = 1.0,
    owner: Any = None,
    faction_rank: Any = None,
    lock: Any = None,
) -> tuple[list[tuple[str, Any]], dict[str, Any]]:
    """Build REFR or ACHR subrecord specs and a normalized report.

    The result contains ``(signature, payload)`` pairs in record order. FormID
    values use ``{"formid": value}`` so the record-creation resolver can resolve
    them and add required masters. ``EDID`` is applied by the record creator.
    """
    if signature not in (REFR_SIGNATURE, ACHR_SIGNATURE):
        raise _error(
            f"reference signature must be {REFR_SIGNATURE} or {ACHR_SIGNATURE}.",
            "invalid_signature",
            field="signature",
            signature=signature,
        )
    if base is None:
        raise _error("base reference is required.", "invalid_reference", field="base")
    normalized_position, normalized_rotation, normalized_scale, data = (
        _normalize_transform(
            position=position,
            coordinates=coordinates,
            rotation=rotation,
            scale=scale,
        )
    )
    specs: list[tuple[str, Any]] = [
        ("NAME", {"formid": base}),
        ("XSCL", {"hex": struct.pack("<f", normalized_scale).hex()}),
    ]
    rank: int | None = None
    if faction_rank is not None:
        if owner is None:
            raise _error(
                "faction_rank requires an owner reference.",
                "invalid_owner",
                field="faction_rank",
            )
        rank = _int_value(
            faction_rank, "faction_rank", -2147483648, 2147483647, "invalid_faction_rank"
        )
    if owner is not None:
        specs.append(("XOWN", {"formid": owner}))
    if rank is not None:
        specs.append(("XRNK", {"hex": struct.pack("<i", rank).hex()}))
    lock_report: dict[str, Any] | None = None
    if lock is not None:
        lock_info = _normalize_lock(lock)
        key = lock_info.get("key")
        if key is not None:
            payload: Any = {
                "hex": _lock_payload(lock_info["level"], 0, lock_info["flags"]).hex(),
                "formIds": [{"offset": 4, "value": key}],
            }
        else:
            payload = {
                "hex": _lock_payload(lock_info["level"], 0, lock_info["flags"]).hex()
            }
        specs.append(("XLOC", payload))
        lock_report = {
            "level": lock_info["level"],
            "key": key,
            "flags": lock_info["flags"],
            "payloadHex": _lock_payload(
                lock_info["level"], 0, lock_info["flags"]
            ).hex(),
        }
    specs.append(("DATA", {"hex": data.hex()}))
    report = {
        "signature": signature,
        "base": base,
        "position": dict(normalized_position),
        "coordinates": dict(normalized_position),
        "rotation": dict(normalized_rotation),
        "scale": normalized_scale,
        "dataHex": data.hex(),
        "owner": owner,
        "factionRank": rank,
        "lock": lock_report,
    }
    return specs, report


def _entry_raw_form_id(entry: Any) -> int | None:
    if not isinstance(entry, dict):
        return None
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


def _record_signature(record: _records.RawRecord) -> str:
    return record.signature.decode("ascii", "replace").upper()


def _lookup_info(value: Any, lookup: Callable[[Any], Any] | None) -> dict[str, Any] | None:
    if lookup is None:
        return None
    try:
        result = lookup(value)
    except Exception:
        return None
    if not isinstance(result, dict):
        return None
    row = result.get("record") if isinstance(result.get("record"), dict) else result
    assert isinstance(row, dict)
    origin = row.get("origin", result.get("origin"))
    object_id = row.get(
        "object_id",
        row.get("objectId", result.get("object_id", result.get("objectId"))),
    )
    signature = row.get("signature", result.get("signature"))
    editor_id = row.get(
        "editor_id", row.get("editorId", result.get("editorId"))
    )
    if origin is None or object_id is None:
        return None
    try:
        if isinstance(object_id, str):
            text = object_id.strip()
            if text.lower().startswith("0x"):
                parsed_object = int(text, 16)
            elif any(char in "abcdefABCDEF" for char in text):
                parsed_object = int(text, 16)
            else:
                parsed_object = int(text)
        else:
            parsed_object = int(object_id)
    except (TypeError, ValueError):
        return None
    return {
        "origin": str(origin),
        "objectId": parsed_object & 0xFFFFFF,
        "signature": str(signature).upper() if signature is not None else None,
        "editorId": editor_id,
    }


def _check_expected(
    result: dict[str, Any],
    expected: set[str] | frozenset[str] | None,
    *,
    field: str,
    value: Any,
) -> None:
    signature = result.get("signature")
    if expected is not None and signature is not None and signature not in expected:
        raise _error(
            f"{field} reference {value!r} resolves to {signature}, expected "
            f"{' or '.join(sorted(expected))}.",
            "invalid_reference_type",
            field=field,
            value=value,
            signature=signature,
            expected=sorted(expected),
        )


def _resolve_reference(
    value: Any,
    *,
    field: str,
    target_name: str,
    base_plugin: _records.ParsedPlugin,
    symbolic_refs: list[Any],
    lookup: Callable[[Any], Any] | None,
    expected: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, str)):
        raise _error(
            f"{field} reference must be a FormID, EditorID, plugin:FormID string, or $symbol.",
            "invalid_reference",
            field=field,
        )
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise _error(
                f"{field} reference is empty.", "invalid_reference", field=field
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
            signature = str(entry.get("signature") or "").upper() or None
            raw = _entry_raw_form_id(entry)
            if raw is None:
                raise _error(
                    f"{field} reference {text} does not have a resolved FormID yet.",
                    "invalid_reference",
                    field=field,
                    symbol=text,
                )
            origin = str(
                entry.get("origin") or entry.get("plugin") or target_name
            )
            if origin.casefold() == target_name.casefold():
                origin = target_name
            result = {
                "value": value,
                "source": "symbol",
                "symbol": text,
                "origin": origin,
                "objectId": raw & 0xFFFFFF,
                "rawFormId": raw,
                "signature": signature,
                "editorId": entry.get("editorId"),
                "resolved": True,
            }
            _check_expected(result, expected, field=field, value=value)
            return result
    else:
        text = None

    if isinstance(value, int):
        parsed: Any = value & 0xFFFFFFFF
        explicit_plugin: str | None = None
    else:
        assert isinstance(text, str)
        explicit_plugin = None
        numeric_text = text
        if not text.lower().startswith("formid:") and ":" in text:
            left, right = text.split(":", 1)
            explicit_plugin = left.strip() or None
            numeric_text = right.strip()
        elif text.lower().startswith("formid:"):
            numeric_text = text.split(":", 1)[1].strip()
        parsed = parse_form_id(numeric_text)

    if parsed is None:
        info = _lookup_info(value, lookup)
        if info is not None:
            result = {
                "value": value,
                "source": "index",
                "origin": info["origin"],
                "objectId": info["objectId"],
                "signature": info.get("signature"),
                "editorId": info.get("editorId"),
                "resolved": True,
            }
            _check_expected(result, expected, field=field, value=value)
            return result
        wanted = str(value).strip().casefold()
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
        record_origin, record_object_id = _records._record_origin(
            local_record.form_id, base_plugin.masters, target_name
        )
        result = {
            "value": value,
            "source": "plugin",
            "origin": record_origin,
            "objectId": record_object_id,
            "rawFormId": local_record.form_id,
            "signature": _record_signature(local_record),
            "editorId": _records._record_editor_id(local_record),
            "resolved": True,
        }
        _check_expected(result, expected, field=field, value=value)
        return result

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
        result = {
            "value": value,
            "source": "plugin",
            "origin": target_name,
            "objectId": object_id,
            "rawFormId": numeric,
            "signature": _record_signature(local_record),
            "editorId": _records._record_editor_id(local_record),
            "resolved": True,
        }
        _check_expected(result, expected, field=field, value=value)
        return result

    info = _lookup_info(value, lookup)
    matched = (
        info is not None
        and info["origin"].casefold() == origin.casefold()
        and info["objectId"] == object_id
    )
    result = {
        "value": value,
        "source": "master",
        "origin": origin,
        "objectId": object_id,
        "signature": info.get("signature") if matched else None,
        "editorId": info.get("editorId") if matched else None,
        "resolved": bool(matched),
    }
    _check_expected(result, expected, field=field, value=value)
    return result


def _enrich_local_reference(
    result: dict[str, Any],
    *,
    field: str,
    base_plugin: _records.ParsedPlugin,
    target_name: str,
) -> dict[str, Any]:
    if str(result.get("origin") or "").casefold() != target_name.casefold():
        return result
    self_slot = len(base_plugin.masters)
    object_id = int(result.get("objectId") or 0) & 0xFFFFFF
    local_record = next(
        (
            record
            for record in _records._iter_records(base_plugin.children)
            if (record.form_id & 0xFFFFFF) == object_id
            and ((record.form_id >> 24) & 0xFF) == self_slot
        ),
        None,
    )
    if local_record is None:
        raise _error(
            f"{field} reference {result.get('value')!r} does not exist in {target_name}.",
            "reference_not_found",
            field=field,
            value=result.get("value"),
            plugin=target_name,
        )
    if not result.get("signature"):
        result["signature"] = _record_signature(local_record)
    if not result.get("editorId"):
        result["editorId"] = _records._record_editor_id(local_record)
    result["resolved"] = True
    return result


def _payload_ref(result: dict[str, Any], target_name: str) -> str:
    origin = str(result.get("origin") or "")
    if origin.casefold() == target_name.casefold():
        origin = target_name
    object_id = int(result.get("objectId") or 0) & 0xFFFFFF
    return f"{origin}:0x{object_id:06X}"


def _raw_for_masters(
    result: dict[str, Any],
    masters: list[str],
    target_name: str,
    *,
    field: str = "reference",
) -> int:
    origin = str(result.get("origin") or "")
    if not origin:
        raise _error(
            f"{field} reference has no resolved origin plugin.",
            "invalid_reference",
            field=field,
        )
    if origin.casefold() == target_name.casefold():
        slot = len(masters)
    else:
        slot = _records._master_index(masters, origin)
        if slot is None:
            raise _error(
                f"{field} reference origin {origin} is not a master of {target_name}.",
                "reference_not_found",
                field=field,
                origin=origin,
                plugin=target_name,
            )
    if slot > 0xFF:
        raise _error(
            "Target plugin has too many masters to store a FormID.",
            "form_id_overflow",
            plugin=target_name,
            origin=origin,
        )
    return ((slot & 0xFF) << 24) | (int(result.get("objectId") or 0) & 0xFFFFFF)


def _find_record_with_path(
    plugin: _records.ParsedPlugin,
    raw_form_id: int,
    signature: bytes,
) -> tuple[
    _records.RawRecord,
    list[_records.RawGroup],
    list[_records.RawRecord | _records.RawGroup],
    int,
] | None:
    def walk(
        children: list[_records.RawRecord | _records.RawGroup],
        path: list[_records.RawGroup],
    ) -> tuple[
        _records.RawRecord,
        list[_records.RawGroup],
        list[_records.RawRecord | _records.RawGroup],
        int,
    ] | None:
        for index, child in enumerate(children):
            if isinstance(child, _records.RawGroup):
                found = walk(child.children, path + [child])
                if found is not None:
                    return found
            elif child.form_id == raw_form_id and child.signature == signature:
                return child, path, children, index
        return None

    return walk(plugin.children, [])


def _cell_details(record: _records.RawRecord) -> tuple[bool, dict[str, Any] | None, int]:
    flags = 0
    grid: dict[str, Any] | None = None
    for signature, payload in _records._record_subrecords(record):
        if signature == b"DATA" and len(payload) >= 2:
            flags = struct.unpack_from("<H", payload, 0)[0]
        elif signature == b"XCLC" and len(payload) >= 9:
            x_value, y_value, land_flags = struct.unpack_from("<iiB", payload, 0)
            grid = {
                "x": int(x_value),
                "y": int(y_value),
                "flags": int(land_flags),
                "hex": payload.hex(),
            }
    return bool(flags & CELL_INTERIOR_FLAG), grid, flags


def _place_in_cell_group(
    working: _records.ParsedPlugin,
    new_record: _records.RawRecord,
    *,
    target_name: str,
    cell_origin: str,
    cell_object_id: int,
    persistent: bool,
) -> None:
    origin = target_name if cell_origin.casefold() == target_name.casefold() else cell_origin
    cell_result = {"origin": origin, "objectId": cell_object_id}
    cell_raw = _raw_for_masters(
        cell_result, working.masters, target_name, field="cell"
    )
    found = _find_record_with_path(working, cell_raw, CELL_SIGNATURE.encode("ascii"))
    if found is None:
        raise _error(
            f"Cell {hex32(cell_raw)} was not found in the staged draft.",
            "reference_not_found",
            field="cell",
            plugin=target_name,
        )
    _cell_record, _ancestors, parent_children, record_index = found
    label = struct.pack("<I", cell_raw)
    children_group = next(
        (
            child
            for child in parent_children
            if isinstance(child, _records.RawGroup)
            and child.group_type == CELL_CHILDREN_GROUP_TYPE
            and child.label == label
        ),
        None,
    )
    if children_group is None:
        children_group = _records.RawGroup(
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
        parent_children.insert(record_index + 1, children_group)
    target_type = (
        PERSISTENT_CHILDREN_GROUP_TYPE if persistent else TEMPORARY_CHILDREN_GROUP_TYPE
    )
    target_group = next(
        (
            child
            for child in children_group.children
            if isinstance(child, _records.RawGroup)
            and child.group_type == target_type
            and child.label == label
        ),
        None,
    )
    if target_group is None:
        target_group = _records.RawGroup(
            label=label,
            group_type=target_type,
            rest=GROUP_REST,
            children=[],
        )
        if target_type == PERSISTENT_CHILDREN_GROUP_TYPE:
            temporary_index = next(
                (
                    index
                    for index, child in enumerate(children_group.children)
                    if isinstance(child, _records.RawGroup)
                    and child.group_type == TEMPORARY_CHILDREN_GROUP_TYPE
                    and child.label == label
                ),
                None,
            )
            if temporary_index is None:
                children_group.children.append(target_group)
            else:
                children_group.children.insert(temporary_index, target_group)
        else:
            children_group.children.append(target_group)
    target_group.children.append(new_record)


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


def _same_int(value: Any, expected: int) -> bool:
    try:
        return int(value) == int(expected)
    except (TypeError, ValueError):
        return False


def _approx(value: Any, expected: float, *, tolerance: float = 1e-3) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return abs(number - expected) <= tolerance + 1e-4 * abs(expected)


def _verify_failure(message: str, **details: Any) -> None:
    raise _error(message, "draft_verification_failed", **details)


def _verify_reference_draft(
    draft: bytes,
    *,
    target_name: str,
    raw_form_id: int,
    expected_signature: str,
    expected_base_raw: int,
    expected_position: dict[str, float],
    expected_rotation: dict[str, float],
    expected_scale: float,
    persistent: bool,
    expected_record_flags: int,
    expected_editor_id: str | None,
    cell_raw_final: int,
    cell_interior: bool,
    expected_owner_raw: int | None,
    expected_faction_rank: int | None,
    expected_lock: dict[str, Any] | None,
    masters_after: list[str],
) -> dict[str, Any]:
    try:
        parsed = _records.parse_plugin_bytes(draft, name=target_name)
    except EditingError as exc:
        _verify_failure(
            f"Staged reference draft could not be reopened: {exc.message}",
            plugin=target_name,
        )
    signature_bytes = expected_signature.encode("ascii")
    found = _find_record_with_path(parsed, raw_form_id, signature_bytes)
    if found is None:
        _verify_failure(
            "Staged draft is missing the placed reference record.",
            formId=hex32(raw_form_id),
            signature=expected_signature,
        )
    record, ancestors, _parent_children, _index = found
    if (record.flags & PERSISTENT_FLAG) != (
        PERSISTENT_FLAG if persistent else 0
    ) or record.flags != expected_record_flags:
        _verify_failure(
            "Placed reference has unexpected record flags.",
            formId=hex32(raw_form_id),
            expectedFlags=expected_record_flags,
            actualFlags=record.flags,
        )

    cell_found = _find_record_with_path(
        parsed, cell_raw_final, CELL_SIGNATURE.encode("ascii")
    )
    if cell_found is None:
        _verify_failure(
            "Staged draft is missing the target CELL record.",
            cellFormId=hex32(cell_raw_final),
        )
    cell_record, cell_ancestors, _cell_parent, _cell_index = cell_found
    actual_interior, _grid, _cell_flags = _cell_details(cell_record)
    if actual_interior != cell_interior:
        _verify_failure(
            "Target CELL interior state changed in the staged draft.",
            cellFormId=hex32(cell_raw_final),
        )
    expected_label = struct.pack("<I", cell_raw_final)
    if len(ancestors) < 2 or ancestors[:-2] != cell_ancestors:
        _verify_failure(
            "Placed reference is outside the target cell group hierarchy.",
            formId=hex32(raw_form_id),
            cellFormId=hex32(cell_raw_final),
        )
    cell_children_group, target_group = ancestors[-2], ancestors[-1]
    if (
        cell_children_group.group_type != CELL_CHILDREN_GROUP_TYPE
        or cell_children_group.label != expected_label
    ):
        _verify_failure(
            "Placed reference is not in the type 6 cell children group labeled by the cell FormID.",
            formId=hex32(raw_form_id),
            cellFormId=hex32(cell_raw_final),
        )
    expected_group_type = (
        PERSISTENT_CHILDREN_GROUP_TYPE if persistent else TEMPORARY_CHILDREN_GROUP_TYPE
    )
    if (
        target_group.group_type != expected_group_type
        or target_group.label != expected_label
    ):
        _verify_failure(
            "Placed reference is not in the expected persistent or temporary children group.",
            formId=hex32(raw_form_id),
            expectedGroupType=expected_group_type,
            actualGroupType=target_group.group_type,
        )

    expected_data = struct.pack(
        "<6f",
        expected_position["x"],
        expected_position["y"],
        expected_position["z"],
        expected_rotation["x"],
        expected_rotation["y"],
        expected_rotation["z"],
    )
    expected_scale_bytes = struct.pack("<f", expected_scale)
    expected_owner_bytes = (
        struct.pack("<I", expected_owner_raw)
        if expected_owner_raw is not None
        else None
    )
    expected_rank_bytes = (
        struct.pack("<i", expected_faction_rank)
        if expected_faction_rank is not None
        else None
    )
    expected_lock_bytes = None
    if expected_lock is not None:
        expected_lock_bytes = _lock_payload(
            int(expected_lock["level"]),
            int(expected_lock.get("keyRawFormId") or 0),
            int(expected_lock["flags"]),
        )

    tree_subrecords = _records._record_subrecords(record)
    tree_map = {sig: payload for sig, payload in tree_subrecords}
    if tree_map.get(b"NAME") != struct.pack("<I", expected_base_raw):
        _verify_failure(
            "Placed reference NAME subrecord does not hold the resolved base FormID.",
            formId=hex32(raw_form_id),
            expectedBase=hex32(expected_base_raw),
        )
    if tree_map.get(b"DATA") != expected_data or len(tree_map.get(b"DATA", b"")) != DATA_SIZE:
        _verify_failure(
            "Placed reference DATA subrecord does not hold the requested transform.",
            formId=hex32(raw_form_id),
        )
    if tree_map.get(b"XSCL") != expected_scale_bytes:
        _verify_failure(
            "Placed reference XSCL subrecord does not hold the requested scale.",
            formId=hex32(raw_form_id),
        )
    if expected_editor_id is not None:
        if tree_map.get(b"EDID") != expected_editor_id.encode("utf-8") + b"\x00":
            _verify_failure(
                "Placed reference EDID subrecord does not hold the requested Editor ID.",
                formId=hex32(raw_form_id),
            )
    elif b"EDID" in tree_map:
        _verify_failure(
            "Placed reference has an unexpected EDID subrecord.",
            formId=hex32(raw_form_id),
        )
    if expected_owner_bytes is not None:
        if tree_map.get(b"XOWN") != expected_owner_bytes:
            _verify_failure(
                "Placed reference XOWN subrecord does not hold the resolved owner FormID.",
                formId=hex32(raw_form_id),
            )
    elif b"XOWN" in tree_map:
        _verify_failure(
            "Placed reference has an unexpected XOWN subrecord.",
            formId=hex32(raw_form_id),
        )
    if expected_rank_bytes is not None:
        if tree_map.get(b"XRNK") != expected_rank_bytes:
            _verify_failure(
                "Placed reference XRNK subrecord does not hold the requested faction rank.",
                formId=hex32(raw_form_id),
            )
    elif b"XRNK" in tree_map:
        _verify_failure(
            "Placed reference has an unexpected XRNK subrecord.",
            formId=hex32(raw_form_id),
        )
    if expected_lock_bytes is not None:
        if tree_map.get(b"XLOC") != expected_lock_bytes:
            _verify_failure(
                "Placed reference XLOC subrecord does not hold the requested lock data.",
                formId=hex32(raw_form_id),
            )
    elif b"XLOC" in tree_map:
        _verify_failure(
            "Placed reference has an unexpected XLOC subrecord.",
            formId=hex32(raw_form_id),
        )

    try:
        import bethkit as bk

        with bk.Plugin.from_bytes(
            draft, bk.Game.SKYRIM_SE, name=target_name
        ) as plugin:
            if [str(m).casefold() for m in plugin.masters] != [
                m.casefold() for m in masters_after
            ]:
                _verify_failure(
                    "bethkit reopened the staged reference with unexpected masters.",
                    formId=hex32(raw_form_id),
                )
            reopened = plugin.find_record(raw_form_id)
            if reopened is None or bytes(reopened.signature) != signature_bytes:
                _verify_failure(
                    "bethkit could not reopen the placed reference record from the draft.",
                    formId=hex32(raw_form_id),
                    signature=expected_signature,
                )
            if int(reopened.flags) != expected_record_flags:
                _verify_failure(
                    "bethkit reopened the reference with unexpected flags.",
                    formId=hex32(raw_form_id),
                    expectedFlags=expected_record_flags,
                    actualFlags=int(reopened.flags),
                )
            raw_subrecords: dict[bytes, bytes] = {}
            for index in range(reopened.subrecord_count()):
                item = reopened.subrecord_at(index)
                raw_subrecords[bytes(item.signature)] = bytes(item.raw_bytes)
            if raw_subrecords.get(b"NAME") != struct.pack("<I", expected_base_raw):
                _verify_failure(
                    "bethkit reopened the reference with an unexpected base object.",
                    formId=hex32(raw_form_id),
                )
            if raw_subrecords.get(b"DATA") != expected_data:
                _verify_failure(
                    "bethkit reopened the reference with an unexpected transform.",
                    formId=hex32(raw_form_id),
                )
            if raw_subrecords.get(b"XSCL") != expected_scale_bytes:
                _verify_failure(
                    "bethkit reopened the reference with an unexpected scale.",
                    formId=hex32(raw_form_id),
                )
            if expected_owner_bytes is not None and raw_subrecords.get(
                b"XOWN"
            ) != expected_owner_bytes:
                _verify_failure(
                    "bethkit reopened the reference with an unexpected owner.",
                    formId=hex32(raw_form_id),
                )
            if expected_rank_bytes is not None and raw_subrecords.get(
                b"XRNK"
            ) != expected_rank_bytes:
                _verify_failure(
                    "bethkit reopened the reference with an unexpected faction rank.",
                    formId=hex32(raw_form_id),
                )
            if expected_lock_bytes is not None and raw_subrecords.get(
                b"XLOC"
            ) != expected_lock_bytes:
                _verify_failure(
                    "bethkit reopened the reference with unexpected lock data.",
                    formId=hex32(raw_form_id),
                )
            if expected_editor_id is not None and raw_subrecords.get(
                b"EDID"
            ) != expected_editor_id.encode("utf-8") + b"\x00":
                _verify_failure(
                    "bethkit reopened the reference with an unexpected Editor ID.",
                    formId=hex32(raw_form_id),
                )

            catalog = bk.SchemaCatalog.embedded()
            package = catalog.package(bk.Game.SKYRIM_SE)
            context = bk.SemanticContext(package)
            try:
                snapshot = context.snapshot(reopened, localized=plugin.is_localized)
                values = _snapshot_values(snapshot)
                validation = context.validate(reopened)
                if getattr(validation, "has_errors", False):
                    _verify_failure(
                        "bethkit schema validation reported errors for the placed reference.",
                        formId=hex32(raw_form_id),
                        diagnostics=[
                            str(item) for item in getattr(validation, "diagnostics", ())
                        ],
                    )
            finally:
                context.close()
                package.close()
                catalog.close()

            if not _same_int(_lookup_suffix(values, ":Base/payload"), expected_base_raw):
                _verify_failure(
                    "bethkit schema decode reported an unexpected base object.",
                    formId=hex32(raw_form_id),
                )
            scale_f32 = struct.unpack("<f", expected_scale_bytes)[0]
            if not _approx(_lookup_suffix(values, ":Scale/payload"), scale_f32):
                _verify_failure(
                    "bethkit schema decode reported an unexpected scale.",
                    formId=hex32(raw_form_id),
                )
            for axis, path_suffix in (
                ("x", ":Position/Rotation/payload/0:Position/0:X"),
                ("y", ":Position/Rotation/payload/0:Position/1:Y"),
                ("z", ":Position/Rotation/payload/0:Position/2:Z"),
            ):
                expected_axis = struct.unpack(
                    "<f", struct.pack("<f", expected_position[axis])
                )[0]
                if not _approx(_lookup_suffix(values, path_suffix), expected_axis):
                    _verify_failure(
                        "bethkit schema decode reported an unexpected position coordinate.",
                        formId=hex32(raw_form_id),
                        axis=axis,
                    )
            for axis, path_suffix in (
                ("x", ":Position/Rotation/payload/1:Rotation/0:X"),
                ("y", ":Position/Rotation/payload/1:Rotation/1:Y"),
                ("z", ":Position/Rotation/payload/1:Rotation/2:Z"),
            ):
                raw_rotation = struct.unpack(
                    "<f", struct.pack("<f", expected_rotation[axis])
                )[0]
                decoded_degrees = math.degrees(raw_rotation)
                if not _approx(_lookup_suffix(values, path_suffix), decoded_degrees):
                    _verify_failure(
                        "bethkit schema decode reported an unexpected rotation coordinate.",
                        formId=hex32(raw_form_id),
                        axis=axis,
                    )
            if expected_editor_id is not None and (
                _lookup_suffix(values, ":Editor ID/payload") != expected_editor_id
            ):
                _verify_failure(
                    "bethkit schema decode reported an unexpected Editor ID.",
                    formId=hex32(raw_form_id),
                )
            if expected_owner_raw is not None and not _same_int(
                _lookup_suffix(values, ":Ownership/0:Owner/payload"), expected_owner_raw
            ):
                _verify_failure(
                    "bethkit schema decode reported an unexpected owner.",
                    formId=hex32(raw_form_id),
                )
            if expected_faction_rank is not None and not _same_int(
                _lookup_suffix(values, ":Ownership/1:Faction rank/payload"),
                expected_faction_rank,
            ):
                _verify_failure(
                    "bethkit schema decode reported an unexpected faction rank.",
                    formId=hex32(raw_form_id),
                )
            if expected_lock is not None:
                if not _same_int(
                    _lookup_suffix(values, ":Lock Data/payload/0:Level"),
                    int(expected_lock["level"]),
                ):
                    _verify_failure(
                        "bethkit schema decode reported an unexpected lock level.",
                        formId=hex32(raw_form_id),
                    )
                if not _same_int(
                    _lookup_suffix(values, ":Lock Data/payload/2:Key"),
                    int(expected_lock.get("keyRawFormId") or 0),
                ):
                    _verify_failure(
                        "bethkit schema decode reported an unexpected lock key.",
                        formId=hex32(raw_form_id),
                    )
                if not _same_int(
                    _lookup_suffix(values, ":Lock Data/payload/3:Flags"),
                    int(expected_lock["flags"]),
                ):
                    _verify_failure(
                        "bethkit schema decode reported unexpected lock flags.",
                        formId=hex32(raw_form_id),
                    )
    except EditingError:
        raise
    except Exception as exc:
        _verify_failure(
            f"bethkit could not reopen the staged reference draft: {type(exc).__name__}: {exc}",
            formId=hex32(raw_form_id),
        )
    return {
        "reopenedWith": "bethkit",
        "recordFound": True,
        "signatureVerified": True,
        "baseVerified": True,
        "positionVerified": True,
        "rotationVerified": True,
        "scaleVerified": True,
        "flagsVerified": True,
        "fieldsVerified": True,
        "schemaDecoded": True,
        "schemaValidated": True,
        "groupHierarchyVerified": True,
        "cellChildrenVerified": True,
        "groupPlacementVerified": True,
    }


def _reference_info(result: dict[str, Any], raw_form_id: int) -> dict[str, Any]:
    return {
        "formId": hex32(raw_form_id),
        "rawFormId": raw_form_id,
        "objectId": hex24(int(result.get("objectId") or 0)),
        "origin": result.get("origin"),
        "signature": result.get("signature"),
        "editorId": result.get("editorId"),
        "source": result.get("source"),
        "symbol": result.get("symbol"),
        "resolved": bool(result.get("resolved")),
    }


def _group_info(cell_raw_form_id: int, group_type: int, identifier: str) -> dict[str, Any]:
    label = struct.pack("<I", cell_raw_form_id)
    return {
        "id": identifier,
        "groupType": group_type,
        "type": group_type,
        "labelFormId": hex32(cell_raw_form_id),
        "rawLabelFormId": cell_raw_form_id,
        "labelHex": label.hex(),
        "labelBytes": list(label),
    }


def _normalize_editor_id(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return _new_records._normalize_editor_id(value)
    except EditingError as exc:
        raise _error(exc.message, exc.code, **exc.details) from exc


def place_reference(
    target: str | Path,
    *,
    base: Any,
    cell: Any,
    position: Any = None,
    coordinates: Any = None,
    rotation: Any = None,
    scale: Any = 1.0,
    persistent: bool = False,
    owner: Any = None,
    faction_rank: Any = None,
    lock: Any = None,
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
    """Place a base object reference in an existing cell.

    The function creates a REFR record for placeable base objects and an ACHR
    record for NPC_ base objects. The record is appended to the target cell's
    type 6 cell children group, then to the type 8 persistent children group
    when persistent is true or to the type 9 temporary children group when
    persistent is false. Coordinates and rotation are written as raw float
    values in the 24-byte DATA subrecord. Rotation values stay in the plugin
    float units (radians in the game). Scale is written to XSCL.

    The default returns a pending plan preview and does not write the target
    plugin. Pass apply=True to apply the plan once. Pass plan_id to append this
    placement to an existing pending plan. Base, cell, owner, and lock key
    references accept an EditorID, a FormID, a "Plugin.esm:FormID" string, or a
    plan symbol such as "$cell". The draft is reopened with bethkit and
    verified before the call returns or applies the plan.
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
    if not isinstance(persistent, bool):
        raise _error(
            "persistent must be true or false.", "invalid_persistent", field="persistent"
        )
    if base is None:
        raise _error("base reference is required.", "invalid_reference", field="base")
    if cell is None:
        raise _error("cell reference is required.", "invalid_reference", field="cell")

    clean_editor_id = _normalize_editor_id(editor_id)
    normalized_position, normalized_rotation, normalized_scale, data_bytes = (
        _normalize_transform(
            position=position,
            coordinates=coordinates,
            rotation=rotation,
            scale=scale,
        )
    )
    lock_info = _normalize_lock(lock) if lock is not None else None
    normalized_rank: int | None = None
    if faction_rank is not None:
        normalized_rank = _int_value(
            faction_rank,
            "faction_rank",
            -2147483648,
            2147483647,
            "invalid_faction_rank",
        )
        if owner is None:
            raise _error(
                "faction_rank requires an owner reference.",
                "invalid_owner",
                field="faction_rank",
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
            symbolic_refs = copy.deepcopy(
                list(existing_plan.get("symbolicReferences") or [])
            )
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
        base_masters = list(base_plugin.masters)

        base_result = _resolve_reference(
            base,
            field="base",
            target_name=target_name,
            base_plugin=base_plugin,
            symbolic_refs=symbolic_refs,
            lookup=lookup_record,
        )
        _enrich_local_reference(
            base_result,
            field="base",
            base_plugin=base_plugin,
            target_name=target_name,
        )
        base_signature = base_result.get("signature")
        if base_signature is not None and base_signature not in PLACEABLE_BASE_SIGNATURES:
            raise _error(
                f"base reference {base!r} resolves to {base_signature}, expected a placeable base object.",
                "invalid_reference_type",
                field="base",
                value=base,
                signature=base_signature,
                expected=sorted(PLACEABLE_BASE_SIGNATURES),
            )
        final_signature = (
            ACHR_SIGNATURE
            if base_signature == ACTOR_BASE_SIGNATURE
            else REFR_SIGNATURE
        )

        cell_result = _resolve_reference(
            cell,
            field="cell",
            target_name=target_name,
            base_plugin=base_plugin,
            symbolic_refs=symbolic_refs,
            lookup=lookup_record,
            expected={CELL_SIGNATURE},
        )
        cell_result = _enrich_local_reference(
            cell_result,
            field="cell",
            base_plugin=base_plugin,
            target_name=target_name,
        )
        if (
            cell_result.get("signature") is not None
            and cell_result.get("signature") != CELL_SIGNATURE
        ):
            raise _error(
                f"cell reference {cell!r} resolves to {cell_result.get('signature')}, expected CELL.",
                "invalid_reference_type",
                field="cell",
                value=cell,
                signature=cell_result.get("signature"),
                expected=[CELL_SIGNATURE],
            )
        cell_current_raw = _raw_for_masters(
            cell_result,
            base_masters,
            target_name,
            field="cell",
        )
        cell_found = _find_record_with_path(
            base_plugin, cell_current_raw, CELL_SIGNATURE.encode("ascii")
        )
        if cell_found is None:
            raise _error(
                f"cell reference {cell!r} was not found in {target_name}.",
                "reference_not_found",
                field="cell",
                value=cell,
                plugin=target_name,
            )
        cell_record, cell_ancestors, _cell_parent, _cell_index = cell_found
        cell_interior, cell_grid, cell_flags = _cell_details(cell_record)
        cell_result["signature"] = CELL_SIGNATURE
        if not cell_result.get("editorId"):
            for signature, payload in _records._record_subrecords(cell_record):
                if signature == b"EDID":
                    cell_result["editorId"] = payload.rstrip(b"\x00").decode(
                        "utf-8", "replace"
                    )
                    break

        owner_result: dict[str, Any] | None = None
        if owner is not None:
            owner_result = _resolve_reference(
                owner,
                field="owner",
                target_name=target_name,
                base_plugin=base_plugin,
                symbolic_refs=symbolic_refs,
                lookup=lookup_record,
                expected=OWNER_SIGNATURES,
            )
            owner_result = _enrich_local_reference(
                owner_result,
                field="owner",
                base_plugin=base_plugin,
                target_name=target_name,
            )
            if (
                owner_result.get("signature") is not None
                and owner_result.get("signature") not in OWNER_SIGNATURES
            ):
                raise _error(
                    f"owner reference {owner!r} resolves to {owner_result.get('signature')}, expected {' or '.join(sorted(OWNER_SIGNATURES))}.",
                    "invalid_reference_type",
                    field="owner",
                    value=owner,
                    signature=owner_result.get("signature"),
                    expected=sorted(OWNER_SIGNATURES),
                )

        key_result: dict[str, Any] | None = None
        if lock_info is not None and lock_info.get("key") is not None:
            key_result = _resolve_reference(
                lock_info["key"],
                field="lock.key",
                target_name=target_name,
                base_plugin=base_plugin,
                symbolic_refs=symbolic_refs,
                lookup=lookup_record,
                expected=KEY_SIGNATURES,
            )
            key_result = _enrich_local_reference(
                key_result,
                field="lock.key",
                base_plugin=base_plugin,
                target_name=target_name,
            )
            if (
                key_result.get("signature") is not None
                and key_result.get("signature") not in KEY_SIGNATURES
            ):
                raise _error(
                    f"lock key reference {lock_info['key']!r} resolves to {key_result.get('signature')}, expected KEYM.",
                    "invalid_reference_type",
                    field="lock.key",
                    value=lock_info["key"],
                    signature=key_result.get("signature"),
                    expected=sorted(KEY_SIGNATURES),
                )

        base_payload_ref = _payload_ref(base_result, target_name)
        owner_payload_ref = (
            _payload_ref(owner_result, target_name) if owner_result is not None else None
        )
        key_payload_ref = (
            _payload_ref(key_result, target_name) if key_result is not None else None
        )
        lock_arg: Any = None
        if lock_info is not None:
            lock_arg = {
                "level": lock_info["level"],
                "flags": lock_info["flags"],
                "key": key_payload_ref,
            }
        specs, field_report = build_reference_subrecords(
            signature=final_signature,
            base=base_payload_ref,
            position=normalized_position,
            rotation=normalized_rotation,
            scale=normalized_scale,
            owner=owner_payload_ref,
            faction_rank=normalized_rank,
            lock=lock_arg,
        )

        cell_origin = str(cell_result.get("origin") or target_name)
        cell_object_id = int(cell_result.get("objectId") or 0)

        def placer(
            working: _records.ParsedPlugin,
            record: _records.RawRecord,
            _new_raw_form_id: int,
        ) -> None:
            _place_in_cell_group(
                working,
                record,
                target_name=target_name,
                cell_origin=cell_origin,
                cell_object_id=cell_object_id,
                persistent=persistent,
            )

        record_flags = PERSISTENT_FLAG if persistent else 0
        create_result = _new_records.create_record(
            target_path,
            signature=final_signature,
            editor_id=clean_editor_id,
            form_id=form_id,
            subrecords=[
                {"signature": signature, "payload": payload}
                for signature, payload in specs
            ],
            flags=record_flags,
            symbol=symbol,
            plan_id=plan_id,
            apply=False,
            force=force,
            allow_official_master=allow_official_master,
            home=home,
            workspace=workspace,
            resolve_form_id=resolve_form_id,
            lookup_record=lookup_record,
            _record_placer=placer,
        )
        raw_form_id = int(create_result.get("rawFormId") or 0)
        form_id_text = create_result.get("formId") or hex32(raw_form_id)
        masters_after = list(create_result.get("mastersAfter") or [])
        base_raw_final = _raw_for_masters(
            base_result, masters_after, target_name, field="base"
        )
        cell_raw_final = _raw_for_masters(
            cell_result, masters_after, target_name, field="cell"
        )
        owner_raw_final = (
            _raw_for_masters(owner_result, masters_after, target_name, field="owner")
            if owner_result is not None
            else None
        )
        key_raw_final = (
            _raw_for_masters(
                key_result, masters_after, target_name, field="lock.key"
            )
            if key_result is not None
            else None
        )
        expected_lock = None
        if lock_info is not None:
            expected_lock = {
                "level": lock_info["level"],
                "flags": lock_info["flags"],
                "keyRawFormId": key_raw_final,
            }

        stored_plan_id = create_result.get("planId")
        if not stored_plan_id:
            raise _error(
                "Reference placement did not produce a pending plan.",
                "reference_place_failed",
            )
        plan = load_plan(stored_plan_id, home=home)
        draft = read_draft(plan)
        verification = _verify_reference_draft(
            draft,
            target_name=target_name,
            raw_form_id=raw_form_id,
            expected_signature=final_signature,
            expected_base_raw=base_raw_final,
            expected_position=normalized_position,
            expected_rotation=normalized_rotation,
            expected_scale=normalized_scale,
            persistent=persistent,
            expected_record_flags=record_flags,
            expected_editor_id=create_result.get("editorId"),
            cell_raw_final=cell_raw_final,
            cell_interior=cell_interior,
            expected_owner_raw=owner_raw_final,
            expected_faction_rank=normalized_rank,
            expected_lock=expected_lock,
            masters_after=masters_after,
        )

        target_group_type = (
            PERSISTENT_CHILDREN_GROUP_TYPE
            if persistent
            else TEMPORARY_CHILDREN_GROUP_TYPE
        )
        target_group_id = (
            "persistent_children" if persistent else "temporary_children"
        )
        cell_children = _group_info(
            cell_raw_final, CELL_CHILDREN_GROUP_TYPE, "cell_children"
        )
        persistent_group = _group_info(
            cell_raw_final,
            PERSISTENT_CHILDREN_GROUP_TYPE,
            "persistent_children",
        )
        temporary_group = _group_info(
            cell_raw_final,
            TEMPORARY_CHILDREN_GROUP_TYPE,
            "temporary_children",
        )
        target_group = _group_info(
            cell_raw_final, target_group_type, target_group_id
        )
        group_structure = {
            "cellFormId": hex32(cell_raw_final),
            "cellChildren": cell_children,
            "persistentChildren": persistent_group,
            "temporaryChildren": temporary_group,
            "targetGroup": target_group,
            "labelHex": struct.pack("<I", cell_raw_final).hex(),
            "labelBytes": list(struct.pack("<I", cell_raw_final)),
        }

        base_info = _reference_info(base_result, base_raw_final)
        base_info["recordSignature"] = final_signature
        cell_info = _reference_info(cell_result, cell_raw_final)
        cell_info["interior"] = cell_interior
        cell_info["grid"] = cell_grid
        cell_info["cellFlags"] = cell_flags
        owner_info = (
            _reference_info(owner_result, owner_raw_final)
            if owner_result is not None and owner_raw_final is not None
            else None
        )
        lock_report: dict[str, Any] | None = None
        if lock_info is not None:
            lock_report = {
                "level": lock_info["level"],
                "flags": lock_info["flags"],
                "key": (
                    _reference_info(key_result, key_raw_final)
                    if key_result is not None and key_raw_final is not None
                    else None
                ),
                "payloadHex": _lock_payload(
                    lock_info["level"], key_raw_final or 0, lock_info["flags"]
                ).hex(),
            }
        payload_refs = {
            "base": base_payload_ref,
            "owner": owner_payload_ref,
            "lockKey": key_payload_ref,
        }
        report = {
            "action": "place_reference",
            "mode": create_result.get("source", "raw"),
            "targetPath": create_result.get("targetPath") or str(target_path),
            "plugin": target_name,
            "signature": final_signature,
            "formId": form_id_text,
            "rawFormId": raw_form_id,
            "editorId": create_result.get("editorId"),
            "symbol": create_result.get("symbol"),
            "source": create_result.get("source", "raw"),
            "base": base_info,
            "cell": cell_info,
            "position": dict(normalized_position),
            "coordinates": dict(normalized_position),
            "rotation": dict(normalized_rotation),
            "scale": normalized_scale,
            "persistent": persistent,
            "flags": record_flags,
            "recordFlags": record_flags,
            "dataHex": field_report.get("dataHex"),
            "owner": owner_info,
            "factionRank": normalized_rank,
            "lock": lock_report,
            "groupStructure": group_structure,
            "referenceGroup": target_group,
            "payloadReferences": payload_refs,
            "verification": verification,
            "mastersBefore": create_result.get("mastersBefore"),
            "mastersAfter": masters_after,
            "addedMasters": create_result.get("addedMasters"),
            "remappedSelfRecords": create_result.get("remappedSelfRecords"),
            "formIdAllocations": create_result.get("formIdAllocations"),
            "symbolicReferences": create_result.get("symbolicReferences"),
        }

        preview = dict(create_result.get("preview") or {})
        preview["referencePlace"] = report
        preview["groupStructure"] = group_structure
        existing_summary = str(preview.get("summary") or "")
        label = create_result.get("editorId") or ""
        display = f"{final_signature} {form_id_text}" + (
            f" ({label})" if label else ""
        )
        group_text = (
            "type 8 persistent children group"
            if persistent
            else "type 9 temporary children group"
        )
        addition = (
            f" Placed {display} in cell {hex32(cell_raw_final)} at "
            f"({normalized_position['x']}, {normalized_position['y']}, {normalized_position['z']}) "
            f"in type 6 cell children group and {group_text} labeled "
            f"{struct.pack('<I', cell_raw_final).hex()}."
        )
        preview["summary"] = f"{existing_summary}{addition}".strip()

        metadata = dict(plan.get("metadata") or {})
        metadata["referencePlace"] = report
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
                "action": "place_reference",
                "mode": report["mode"],
                "signature": final_signature,
                "formId": form_id_text,
                "rawFormId": raw_form_id,
                "editorId": create_result.get("editorId"),
                "symbol": create_result.get("symbol"),
                "reference": report,
                "referencePlace": report,
                "base": base_info,
                "cell": cell_info,
                "position": dict(normalized_position),
                "coordinates": dict(normalized_position),
                "rotation": dict(normalized_rotation),
                "scale": normalized_scale,
                "persistent": persistent,
                "flags": record_flags,
                "recordFlags": record_flags,
                "owner": owner_info,
                "factionRank": normalized_rank,
                "lock": lock_report,
                "groupStructure": group_structure,
                "referenceGroup": target_group,
                "payloadReferences": payload_refs,
                "verification": verification,
                "mastersBefore": report["mastersBefore"],
                "mastersAfter": report["mastersAfter"],
                "addedMasters": report["addedMasters"],
                "remappedSelfRecords": report["remappedSelfRecords"],
                "formIdAllocations": report["formIdAllocations"],
                "symbolicReferences": report["symbolicReferences"],
            }
        )
        return final


reference_place = place_reference


__all__ = [
    "ACHR_SIGNATURE",
    "CELL_CHILDREN_GROUP_TYPE",
    "PERSISTENT_CHILDREN_GROUP_TYPE",
    "PERSISTENT_FLAG",
    "PLACEABLE_BASE_SIGNATURES",
    "REFR_SIGNATURE",
    "ReferencePlaceError",
    "TEMPORARY_CHILDREN_GROUP_TYPE",
    "build_reference_subrecords",
    "place_reference",
    "reference_place",
]
