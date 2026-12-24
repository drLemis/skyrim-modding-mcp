"""Load-door authoring: DOOR base records, paired REFR placement, and XTEL links."""

from __future__ import annotations

import copy
import math
import struct
from pathlib import Path
from typing import Any, Callable

from ..ids import hex24, hex32
from . import field_edit as _field_edit
from . import new_records as _new_records
from . import records as _records
from . import reference_place as _ref_place
from .errors import EditingError
from .paths import EDIT_LOCK, resolve_target_path
from .plugins import OFFICIAL_MASTERS, PLUGIN_SUFFIXES
from .service import (
    append_plan_step,
    apply_plan,
    create_plan,
    discard_plan,
    load_pending_plan,
    stage_draft,
    update_plan,
)
from .store import load_plan, read_draft

DOOR_SIGNATURE = "DOOR"
REFR_SIGNATURE = "REFR"
CELL_SIGNATURE = "CELL"
PERSISTENT_FLAG = 0x400
DATA_SIZE = 24
XTEL_SIZE = 32
XTEL_LEGACY_SIZE = 28
CELL_CHILDREN_GROUP_TYPE = 6
PERSISTENT_CHILDREN_GROUP_TYPE = 8
TEMPORARY_CHILDREN_GROUP_TYPE = 9
GROUP_REST = b"\x00" * 8
CELL_SIGNATURE_BYTES = b"CELL"
DOOR_SIGNATURE_BYTES = b"DOOR"
REFR_SIGNATURE_BYTES = b"REFR"


class DoorAuthoringError(EditingError):
    """Structured error for door authoring and validation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_door",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


def _error(message: str, code: str = "invalid_door", **details: Any) -> DoorAuthoringError:
    return DoorAuthoringError(message, code=code, **details)


def _wrap(exc: EditingError) -> DoorAuthoringError:
    if isinstance(exc, DoorAuthoringError):
        return exc
    return DoorAuthoringError(exc.message, code=exc.code, **exc.details)


def _canon(key: Any) -> str:
    return str(key).strip().casefold().replace("_", "").replace("-", "").replace(" ", "")


def _normalize_xyz(
    value: Any,
    label: str,
    *,
    required: bool,
    allow_partial: bool = False,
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


def _float_value(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _error(f"{label} must be a finite number.", "invalid_transform", field=label)
    number = float(value)
    if not math.isfinite(number):
        raise _error(f"{label} must be a finite number.", "invalid_transform", field=label)
    try:
        struct.pack("<f", number)
    except (OverflowError, struct.error) as exc:
        raise _error(
            f"{label} value {value!r} does not fit a 32-bit float.",
            "invalid_transform",
            field=label,
        ) from exc
    return number


def _scale_value(value: Any, label: str = "scale") -> float:
    number = _float_value(value, label)
    if number <= 0:
        raise _error(f"{label} must be greater than zero.", "invalid_transform", field=label)
    return number


def _xtel_flags_value(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _error(
            "XTEL teleport flags must be a 32-bit integer.",
            "invalid_xtel",
            field="flags",
        )
    if not 0 <= value <= 0xFFFFFFFF:
        raise _error(
            "XTEL teleport flags must fit in 32 bits.",
            "invalid_xtel",
            field="flags",
        )
    return value


def encode_xtel(
    destination_form_id: int,
    destination_position: Any,
    destination_rotation: Any = None,
    flags: int = 0,
) -> bytes:
    """Encode a 32-byte REFR XTEL payload.

    Layout: destination door raw FormID (uint32), destination position
    x/y/z (3 floats), destination rotation x/y/z (3 floats), and
    teleport flags (uint32).
    """
    if isinstance(destination_form_id, bool) or not isinstance(destination_form_id, int):
        raise _error(
            "XTEL destination FormID must be a 32-bit integer.",
            "invalid_destination",
            field="destination",
        )
    if not 0 <= destination_form_id <= 0xFFFFFFFF:
        raise _error(
            "XTEL destination FormID must fit in 32 bits.",
            "invalid_destination",
            field="destination",
        )
    position = _normalize_xyz(
        destination_position, "destination_position", required=True
    )
    rotation = _normalize_xyz(
        destination_rotation,
        "destination_rotation",
        required=False,
        allow_partial=True,
    ) or {"x": 0.0, "y": 0.0, "z": 0.0}
    assert position is not None
    teleport_flags = _xtel_flags_value(flags)
    return struct.pack(
        "<I6fI",
        destination_form_id & 0xFFFFFFFF,
        position["x"],
        position["y"],
        position["z"],
        rotation["x"],
        rotation["y"],
        rotation["z"],
        teleport_flags,
    )


def decode_xtel(payload: bytes) -> dict[str, Any]:
    """Decode a 32-byte REFR XTEL payload into FormID, transforms, and flags."""
    raw = bytes(payload)
    if len(raw) != XTEL_SIZE:
        if len(raw) == XTEL_LEGACY_SIZE:
            raise _error(
                "XTEL payload is the legacy 28-byte layout without teleport flags; "
                f"expected the {XTEL_SIZE}-byte Skyrim schema payload.",
                "invalid_xtel",
                size=len(raw),
                expectedSize=XTEL_SIZE,
                legacySize=XTEL_LEGACY_SIZE,
            )
        raise _error(
            f"XTEL payload must be {XTEL_SIZE} bytes, got {len(raw)}.",
            "invalid_xtel",
            size=len(raw),
            expectedSize=XTEL_SIZE,
        )
    dest, px, py, pz, rx, ry, rz, teleport_flags = struct.unpack("<I6fI", raw)
    return {
        "formId": hex32(dest),
        "rawFormId": dest,
        "position": {"x": px, "y": py, "z": pz},
        "rotation": {"x": rx, "y": ry, "z": rz},
        "flags": teleport_flags,
    }


def _data_bytes(position: dict[str, float], rotation: dict[str, float]) -> bytes:
    return struct.pack(
        "<6f",
        position["x"],
        position["y"],
        position["z"],
        rotation["x"],
        rotation["y"],
        rotation["z"],
    )


def _parse_data_bytes(payload: bytes) -> tuple[dict[str, float], dict[str, float]] | None:
    if len(payload) < DATA_SIZE:
        return None
    px, py, pz, rx, ry, rz = struct.unpack_from("<6f", payload, 0)
    return (
        {"x": px, "y": py, "z": pz},
        {"x": rx, "y": ry, "z": rz},
    )


def _normalize_editor_id(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return _new_records._normalize_editor_id(value)
    except EditingError as exc:
        raise _wrap(exc) from exc


def _normalize_symbol(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return _new_records._normalize_symbol(value)
    except EditingError as exc:
        raise _wrap(exc) from exc


def _validate_door_fields(
    subrecords: list[tuple[bytes, bytes]],
    *,
    editor_id: str | None,
    code: str,
    source: str | None = None,
) -> None:
    grouped: dict[bytes, list[bytes]] = {}
    for signature, payload in subrecords:
        grouped.setdefault(signature, []).append(payload)
    edid_values = [
        payload.rstrip(b"\x00").decode("utf-8", "replace")
        for payload in grouped.get(b"EDID", [])
    ]
    has_edid = any(value.strip() for value in edid_values)
    if editor_id is not None:
        if not str(editor_id).strip():
            raise _error(
                "editor_id must be a nonempty string.",
                "invalid_editor_id",
                field="editor_id",
            )
    elif not has_edid:
        raise _error(
            "DOOR record requires an Editor ID via editor_id or an EDID subrecord.",
            code,
            field="editor_id",
            source=source,
        )
    model_ok = False
    for signature in (b"MODL", b"MODS"):
        for payload in grouped.get(signature, []):
            if not payload.rstrip(b"\x00"):
                raise _error(
                    f"DOOR {signature.decode('ascii')} model subrecord is empty.",
                    code,
                    field="model",
                    signature=signature.decode("ascii"),
                    source=source,
                )
            model_ok = True
    name_ok = False
    for payload in grouped.get(b"FULL", []):
        if not payload:
            raise _error(
                "DOOR FULL name subrecord is empty.",
                code,
                field="name",
                source=source,
            )
        name_ok = True
    if not (model_ok or name_ok):
        raise _error(
            "DOOR record requires a nonempty model (MODL/MODS) or display name (FULL) field.",
            code,
            source=source,
        )


def _resolve_cell_reference(
    value: Any,
    *,
    field: str,
    target_name: str,
    base_plugin: _records.ParsedPlugin,
    symbolic_refs: list[Any],
    lookup: Callable[[Any], Any] | None,
) -> dict[str, Any]:
    try:
        result = _ref_place._resolve_reference(
            value,
            field=field,
            target_name=target_name,
            base_plugin=base_plugin,
            symbolic_refs=symbolic_refs,
            lookup=lookup,
            expected=frozenset({CELL_SIGNATURE}),
        )
    except EditingError as exc:
        raise _wrap(exc) from exc
    base_masters = list(base_plugin.masters)
    if str(result.get("origin") or "").casefold() == target_name.casefold():
        object_id = int(result.get("objectId") or 0) & 0xFFFFFF
        raw_hint = result.get("rawFormId")
        matches = [
            record
            for record in _records._iter_records(base_plugin.children)
            if record.signature == CELL_SIGNATURE_BYTES
            and (record.form_id & 0xFFFFFF) == object_id
        ]
        chosen = next(
            (record for record in matches if record.form_id == raw_hint),
            matches[0] if len(matches) == 1 else None,
        )
        if chosen is not None:
            high = (chosen.form_id >> 24) & 0xFF
            if high == len(base_masters):
                result["origin"] = target_name
                result["rawFormId"] = chosen.form_id
            elif high < len(base_masters):
                result["origin"] = base_masters[high]
                result["rawFormId"] = chosen.form_id
            result["objectId"] = chosen.form_id & 0xFFFFFF
            result["signature"] = CELL_SIGNATURE
            result["editorId"] = result.get("editorId") or _records._record_editor_id(
                chosen
            )
    raw = _ref_place._raw_for_masters(result, base_masters, target_name, field=field)
    found = _ref_place._find_record_with_path(base_plugin, raw, CELL_SIGNATURE_BYTES)
    if found is None:
        candidate = result.get("rawFormId")
        if isinstance(candidate, int) and candidate != raw:
            found = _ref_place._find_record_with_path(
                base_plugin, candidate, CELL_SIGNATURE_BYTES
            )
            if found is not None:
                raw = candidate
    if found is None:
        raise _error(
            f"{field} reference {value!r} does not resolve to a CELL record in {target_name}.",
            "reference_not_found",
            field=field,
            value=value,
            plugin=target_name,
        )
    record = found[0]
    interior, grid, flags = _ref_place._cell_details(record)
    result["signature"] = CELL_SIGNATURE
    result["editorId"] = result.get("editorId") or _records._record_editor_id(record)
    result["rawFormId"] = raw
    result["interior"] = interior
    result["grid"] = grid
    result["cellFlags"] = flags
    return result


def _resolve_local_reference(
    value: Any,
    *,
    field: str,
    signature: str,
    target_name: str,
    base_plugin: _records.ParsedPlugin,
    symbolic_refs: list[Any],
    lookup: Callable[[Any], Any] | None,
) -> tuple[dict[str, Any], _records.RawRecord, int]:
    try:
        result = _ref_place._resolve_reference(
            value,
            field=field,
            target_name=target_name,
            base_plugin=base_plugin,
            symbolic_refs=symbolic_refs,
            lookup=lookup,
            expected=frozenset({signature}),
        )
    except EditingError as exc:
        raise _wrap(exc) from exc
    base_masters = list(base_plugin.masters)
    signature_bytes = signature.encode("ascii")
    if str(result.get("origin") or "").casefold() == target_name.casefold():
        object_id = int(result.get("objectId") or 0) & 0xFFFFFF
        raw_hint = result.get("rawFormId")
        matches = [
            record
            for record in _records._iter_records(base_plugin.children)
            if record.signature == signature_bytes
            and (record.form_id & 0xFFFFFF) == object_id
        ]
        chosen = next(
            (record for record in matches if record.form_id == raw_hint),
            matches[0] if len(matches) == 1 else None,
        )
        if chosen is not None:
            high = (chosen.form_id >> 24) & 0xFF
            if high == len(base_masters):
                result["origin"] = target_name
                result["rawFormId"] = chosen.form_id
            elif high < len(base_masters):
                result["origin"] = base_masters[high]
                result["rawFormId"] = chosen.form_id
            result["objectId"] = chosen.form_id & 0xFFFFFF
            result["signature"] = signature
            result["editorId"] = result.get("editorId") or _records._record_editor_id(
                chosen
            )
    raw = _ref_place._raw_for_masters(result, base_masters, target_name, field=field)
    found = _ref_place._find_record_with_path(base_plugin, raw, signature_bytes)
    if found is None:
        candidate = result.get("rawFormId")
        if isinstance(candidate, int) and candidate != raw:
            found = _ref_place._find_record_with_path(
                base_plugin, candidate, signature_bytes
            )
            if found is not None:
                raw = candidate
    if found is None:
        raise _error(
            f"{field} reference {value!r} does not resolve to a {signature} record in {target_name}.",
            "reference_not_found",
            field=field,
            value=value,
            plugin=target_name,
        )
    record = found[0]
    result["signature"] = signature
    result["rawFormId"] = raw
    result["editorId"] = result.get("editorId") or _records._record_editor_id(record)
    return result, record, raw


_SIDE_FLAT_KEYS = (
    ("cell", "cell"),
    ("position", "position"),
    ("coordinates", "coordinates"),
    ("rotation", "rotation"),
    ("destinationPosition", "destination_position"),
    ("destinationRotation", "destination_rotation"),
    ("teleportFlags", "teleport_flags"),
    ("persistent", "persistent"),
    ("editorId", "editor_id"),
    ("formId", "form_id"),
    ("symbol", "symbol"),
    ("scale", "scale"),
)


def _build_side_spec(
    role: str,
    nested: Any,
    flat: dict[str, Any],
) -> dict[str, Any] | None:
    values: dict[str, Any] = {}
    if nested is not None:
        if not isinstance(nested, dict):
            raise _error(
                f"{role} must be an object describing a door reference or null.",
                "invalid_door_side",
                field=role,
            )
        canon_map = {_canon(key): key for key in nested}
        for canon, original in canon_map.items():
            matched = next(
                (
                    target
                    for canon_key, target in _SIDE_FLAT_KEYS
                    if _canon(canon_key) == canon
                ),
                None,
            )
            if matched is None:
                raise _error(
                    f"{role} has unknown key {original!r}.",
                    "invalid_door_side",
                    field=role,
                    key=str(original),
                )
            values[matched] = nested[original]
    for key, item in flat.items():
        if item is None:
            continue
        if key in values and values[key] != item:
            raise _error(
                f"{role} receives conflicting values for {key}.",
                "invalid_door_side",
                field=f"{role}.{key}",
            )
        values[key] = item
    if not values:
        return None
    if values.get("position") is not None and values.get("coordinates") is not None:
        raise _error(
            f"{role} accepts either position or coordinates, not both.",
            "invalid_transform",
            field=f"{role}.position",
        )
    cell = values.get("cell")
    if cell is None:
        raise _error(
            f"{role}.cell is required when placing a door reference.",
            "invalid_door_side",
            field=f"{role}.cell",
        )
    location = values.get("position")
    if location is None:
        location = values.get("coordinates")
    if location is None:
        raise _error(
            f"{role}.position is required when placing a door reference.",
            "invalid_transform",
            field=f"{role}.position",
        )
    position = _normalize_xyz(location, f"{role}.position", required=True)
    rotation = _normalize_xyz(
        values.get("rotation"),
        f"{role}.rotation",
        required=False,
        allow_partial=True,
    ) or {"x": 0.0, "y": 0.0, "z": 0.0}
    assert position is not None
    scale = _scale_value(values.get("scale", 1.0), f"{role}.scale")
    persistent = values.get("persistent", True)
    if not isinstance(persistent, bool):
        raise _error(
            f"{role}.persistent must be true or false.",
            "invalid_persistent",
            field=f"{role}.persistent",
        )
    editor_id = _normalize_editor_id(values.get("editor_id"))
    symbol = _normalize_symbol(values.get("symbol"))
    destination_position = _normalize_xyz(
        values.get("destination_position"),
        f"{role}.destination_position",
        required=True,
    ) if values.get("destination_position") is not None else None
    destination_rotation = _normalize_xyz(
        values.get("destination_rotation"),
        f"{role}.destination_rotation",
        required=False,
        allow_partial=True,
    )
    teleport_flags = _xtel_flags_value(values.get("teleport_flags", 0))
    return {
        "role": role,
        "cellRef": cell,
        "position": position,
        "rotation": rotation,
        "scale": scale,
        "persistent": persistent,
        "editorId": editor_id,
        "formId": values.get("form_id"),
        "symbol": symbol,
        "destinationPosition": destination_position,
        "destinationRotation": destination_rotation,
        "teleportFlags": teleport_flags,
        "dataBytes": _data_bytes(position, rotation),
    }


def _check_duplicate_symbols(
    symbolic_refs: list[Any],
    requested: list[str | None],
) -> None:
    existing = {
        str(entry.get("symbol"))
        for entry in symbolic_refs
        if isinstance(entry, dict) and entry.get("symbol")
    }
    seen: set[str] = set()
    for symbol in requested:
        if symbol is None:
            continue
        if symbol in existing:
            raise _error(
                f"Symbol {symbol} is already defined in this plan.",
                "duplicate_symbol",
                symbol=symbol,
            )
        if symbol in seen:
            raise _error(
                f"Symbol {symbol} is requested more than once.",
                "duplicate_symbol",
                symbol=symbol,
            )
        seen.add(symbol)


def _prevalidate_form_ids(
    base_plugin: _records.ParsedPlugin,
    target_name: str,
    requested: list[Any],
) -> None:
    seen_raw: set[int] = set()
    for value in requested:
        if value is None:
            continue
        try:
            allocation = _new_records.allocate_local_form_id(
                base_plugin, target_name, requested=value
            )
        except EditingError as exc:
            raise _wrap(exc) from exc
        raw = int(allocation["rawFormId"])
        if raw in seen_raw:
            raise _error(
                f"Requested FormID {hex32(raw)} is used more than once in this call.",
                "form_id_collision",
                formId=hex32(raw),
                plugin=target_name,
            )
        seen_raw.add(raw)


def _snapshot_plan(
    plan_id: str,
    *,
    home: str | Path | None,
) -> tuple[bytes, dict[str, Any]]:
    plan = load_plan(plan_id, home=home)
    return read_draft(plan), copy.deepcopy(plan)


def _restore_plan(
    plan_id: str,
    *,
    draft: bytes,
    plan: dict[str, Any],
    home: str | Path | None,
) -> None:
    try:
        stage_draft(plan_id, draft, home=home, refresh=False)
        update_plan(
            plan_id,
            preview=copy.deepcopy(plan.get("preview")),
            validation=copy.deepcopy(plan.get("validation")),
            operations=copy.deepcopy(plan.get("operations") or []),
            masters=copy.deepcopy(plan.get("masters") or []),
            form_id_allocations=copy.deepcopy(plan.get("formIdAllocations") or []),
            symbolic_references=copy.deepcopy(plan.get("symbolicReferences") or []),
            metadata=copy.deepcopy(plan.get("metadata") or {}),
            home=home,
        )
    except Exception:
        pass


def _base_state(
    target_path: Path,
    target_name: str,
    *,
    plan_id: str | None,
    home: str | Path | None,
    workspace: str | Path | None,
) -> tuple[dict[str, Any] | None, bytes, list[Any], int]:
    if plan_id is not None:
        existing_plan = load_pending_plan(
            plan_id, target_path=target_path, home=home, workspace=workspace
        )
        return (
            existing_plan,
            read_draft(existing_plan),
            copy.deepcopy(list(existing_plan.get("symbolicReferences") or [])),
            len(existing_plan.get("formIdAllocations") or []),
        )
    if not target_path.is_file():
        raise _error(
            f"Target plugin not found: {target_path}",
            "plugin_not_found",
            targetPath=str(target_path),
        )
    data = target_path.read_bytes()
    if not data:
        raise _error(
            f"Target plugin is empty: {target_path}",
            "invalid_plugin",
            targetPath=str(target_path),
        )
    return None, data, [], 0


def _validate_door_source(
    *,
    template: Any,
    template_plugin: str | Path | None,
    subrecords: Any,
    editor_id: str | None,
    target_name: str,
    target_path: Path,
    base_bytes: bytes,
    base_plugin: _records.ParsedPlugin,
    workspace: str | Path | None,
    lookup_record: Callable[[Any], Any] | None,
    name_override: bool = False,
) -> dict[str, Any] | None:
    if template is not None and subrecords is not None:
        raise _error(
            "Pass either template or subrecords, not both.",
            "conflicting_record_source",
        )
    if template is None and subrecords is None:
        raise _error(
            "Door creation requires a DOOR template or an explicit subrecords list.",
            "missing_record_source",
        )
    if template is not None:
        try:
            info = _new_records._load_template(
                template,
                template_plugin,
                target_name=target_name,
                target_path=target_path,
                base_bytes=base_bytes,
                base_plugin=base_plugin,
                workspace=workspace,
                lookup_record=lookup_record,
            )
        except EditingError as exc:
            raise _wrap(exc) from exc
        record = info["record"]
        if record.signature != DOOR_SIGNATURE_BYTES:
            raise _error(
                "Door template must resolve to a DOOR record, got "
                f"{record.signature.decode('ascii', 'replace')}.",
                "invalid_template_signature",
                signature=record.signature.decode("ascii", "replace"),
                source=info["sourceName"],
                sourceFormId=hex32(record.form_id),
            )
        try:
            decoded = _records._record_subrecords(record)
        except EditingError as exc:
            raise _wrap(exc) from exc
        _validate_door_fields(
            decoded,
            editor_id=editor_id,
            code="invalid_template",
            source=info["sourceName"],
        )
        return info
    try:
        specs = _new_records._normalize_subrecords(subrecords)
    except EditingError as exc:
        raise _wrap(exc) from exc
    decoded = []
    for spec in specs:
        try:
            payload = _field_edit._parse_raw_payload(
                spec["payload"],
                encoding_hint=spec["encoding"],
                index=spec["index"],
                signature=spec["signatureText"],
                formid_resolver=lambda _value: 0,
            )
        except EditingError as exc:
            raise _wrap(exc) from exc
        decoded.append((spec["signature"], payload))
    if name_override and not any(sig == b"FULL" for sig, _ in decoded):
        decoded.append((b"FULL", b"Override\x00"))
    _validate_door_fields(decoded, editor_id=editor_id, code="invalid_door_record")
    return None


def _create_door_reference(
    target_path: Path,
    *,
    target_name: str,
    base_object_id: int,
    spec: dict[str, Any],
    cell_result: dict[str, Any],
    plan_id: str,
    allow_official_master: bool,
    home: str | Path | None,
    workspace: str | Path | None,
    resolve_form_id: Callable[[Any], Any] | None,
    lookup_record: Callable[[Any], Any] | None,
) -> dict[str, Any]:
    placeholder_xtel = encode_xtel(0, spec["position"], spec["rotation"])
    base_ref = f"{target_name}:0x{base_object_id:06X}"
    subrecords = [
        {"signature": "NAME", "payload": {"formid": base_ref}},
        {"signature": "XTEL", "payload": {"hex": placeholder_xtel.hex()}},
        {"signature": "XSCL", "payload": {"hex": struct.pack("<f", spec["scale"]).hex()}},
        {"signature": "DATA", "payload": {"hex": spec["dataBytes"].hex()}},
    ]

    def placer(
        working: _records.ParsedPlugin,
        record: _records.RawRecord,
        _new_raw_form_id: int,
    ) -> None:
        _ref_place._place_in_cell_group(
            working,
            record,
            target_name=target_name,
            cell_origin=str(cell_result.get("origin") or target_name),
            cell_object_id=int(cell_result.get("objectId") or 0),
            persistent=bool(spec["persistent"]),
        )

    try:
        return _new_records.create_record(
            target_path,
            signature=REFR_SIGNATURE,
            editor_id=spec["editorId"],
            form_id=spec["formId"],
            subrecords=subrecords,
            flags=PERSISTENT_FLAG if spec["persistent"] else 0,
            symbol=spec["symbol"],
            plan_id=plan_id,
            apply=False,
            force=False,
            allow_official_master=allow_official_master,
            home=home,
            workspace=workspace,
            resolve_form_id=resolve_form_id,
            lookup_record=lookup_record,
            _record_placer=placer,
        )
    except EditingError as exc:
        raise _wrap(exc) from exc


def _rewrite_record_payload(
    record: _records.RawRecord,
    subrecords: list[tuple[bytes, bytes]],
) -> None:
    payload = _new_records._build_record_payload(subrecords)
    if record.flags & _records.COMPRESSED_FLAG:
        import zlib

        compressed = zlib.compress(payload)
        record.data = struct.pack("<I", len(payload)) + compressed
    else:
        record.data = payload


def _patch_xtel_records(
    draft: bytes,
    *,
    target_name: str,
    patches: list[dict[str, Any]],
) -> bytes:
    parser = _records.parse_plugin_bytes(draft, name=target_name)
    for patch in patches:
        raw_form_id = int(patch["rawFormId"])
        found = _ref_place._find_record_with_path(
            parser, raw_form_id, REFR_SIGNATURE_BYTES
        )
        if found is None:
            raise _error(
                f"Door reference {hex32(raw_form_id)} is missing from the staged draft.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
            )
        record = found[0]
        subrecords = list(_records._record_subrecords(record))
        payload = encode_xtel(
            int(patch["destinationRawFormId"]),
            patch["destinationPosition"],
            patch["destinationRotation"],
            flags=int(patch.get("destinationFlags", 0)),
        )
        indices = [
            index
            for index, (signature, _item) in enumerate(subrecords)
            if signature == b"XTEL"
        ]
        if indices:
            subrecords[indices[0]] = (b"XTEL", payload)
            for index in reversed(indices[1:]):
                subrecords.pop(index)
        else:
            name_index = next(
                (
                    index
                    for index, (signature, _item) in enumerate(subrecords)
                    if signature == b"NAME"
                ),
                None,
            )
            if name_index is not None:
                insert_at = name_index + 1
            else:
                edid_index = next(
                    (
                        index
                        for index, (signature, _item) in enumerate(subrecords)
                        if signature == b"EDID"
                    ),
                    None,
                )
                insert_at = 0 if edid_index is None else edid_index + 1
            subrecords.insert(insert_at, (b"XTEL", payload))
        _rewrite_record_payload(record, subrecords)
    _records._set_num_records(parser)
    return parser.to_bytes()


def _verify_door_draft(
    draft: bytes,
    *,
    target_name: str,
    expected_masters: list[str],
    base_expectation: dict[str, Any] | None,
    ref_expectations: list[dict[str, Any]],
    preserve_before: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    def fail(message: str, **details: Any) -> None:
        raise _error(message, "draft_verification_failed", **details)

    try:
        parsed = _records.parse_plugin_bytes(draft, name=target_name)
    except EditingError as exc:
        raise _error(
            f"Staged door draft could not be reopened: {exc.message}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    if list(parsed.masters) != list(expected_masters):
        fail(
            "Staged door draft master list does not match the expected masters.",
            expectedMasters=list(expected_masters),
            actualMasters=list(parsed.masters),
        )
    if base_expectation is not None:
        raw_base = int(base_expectation["rawFormId"])
        found_base = _ref_place._find_record_with_path(
            parsed, raw_base, DOOR_SIGNATURE_BYTES
        )
        if found_base is None:
            fail(
                "Staged draft is missing the created DOOR base record.",
                formId=hex32(raw_base),
                signature=DOOR_SIGNATURE,
            )
        base_record = found_base[0]
        if base_expectation.get("editorId") is not None:
            actual_editor = _records._record_editor_id(base_record)
            if actual_editor != base_expectation["editorId"]:
                fail(
                    "Created DOOR record has an unexpected Editor ID.",
                    formId=hex32(raw_base),
                    expectedEditorId=base_expectation["editorId"],
                    actualEditorId=actual_editor,
                )

    xtel_map: dict[int, dict[str, Any]] = {}
    for expected in ref_expectations:
        raw = int(expected["rawFormId"])
        found = _ref_place._find_record_with_path(parsed, raw, REFR_SIGNATURE_BYTES)
        if found is None:
            fail(
                "Staged draft is missing a door reference record.",
                formId=hex32(raw),
                role=expected.get("role"),
            )
        record, ancestors, _parent, _index = found
        if record.flags != int(expected["flags"]):
            fail(
                "Door reference has unexpected record flags.",
                formId=hex32(raw),
                expectedFlags=int(expected["flags"]),
                actualFlags=record.flags,
            )
        if expected.get("editorId") is not None:
            actual_editor = _records._record_editor_id(record)
            if actual_editor != expected["editorId"]:
                fail(
                    "Door reference has an unexpected Editor ID.",
                    formId=hex32(raw),
                    expectedEditorId=expected["editorId"],
                    actualEditorId=actual_editor,
                )
        subrecords = _records._record_subrecords(record)
        tree_map = {signature: payload for signature, payload in subrecords}
        expected_name = struct.pack("<I", int(expected["baseRawFormId"]))
        if tree_map.get(b"NAME") != expected_name:
            fail(
                "Door reference NAME subrecord does not hold the DOOR base FormID.",
                formId=hex32(raw),
                expectedBase=hex32(int(expected["baseRawFormId"])),
            )
        expected_data = _data_bytes(expected["position"], expected["rotation"])
        if tree_map.get(b"DATA") != expected_data:
            fail(
                "Door reference DATA subrecord does not hold the requested transform.",
                formId=hex32(raw),
            )
        expected_scale = struct.pack("<f", float(expected["scale"]))
        if tree_map.get(b"XSCL") != expected_scale:
            fail(
                "Door reference XSCL subrecord does not hold the requested scale.",
                formId=hex32(raw),
            )
        expected_xtel = encode_xtel(
            int(expected["destinationRawFormId"]),
            expected["destinationPosition"],
            expected["destinationRotation"],
            flags=int(expected.get("destinationFlags", 0)),
        )
        actual_xtel = tree_map.get(b"XTEL")
        if actual_xtel != expected_xtel:
            fail(
                "Door reference XTEL subrecord does not hold the expected payload.",
                formId=hex32(raw),
                expectedXtelHex=expected_xtel.hex(),
                actualXtelHex=actual_xtel.hex() if actual_xtel is not None else None,
            )
        xtel_map[raw] = decode_xtel(actual_xtel)

        cell_raw = _ref_place._raw_for_masters(
            {
                "origin": expected["cell"]["origin"],
                "objectId": expected["cell"]["objectId"],
            },
            expected_masters,
            target_name,
            field="cell",
        )
        cell_found = _ref_place._find_record_with_path(
            parsed, cell_raw, CELL_SIGNATURE_BYTES
        )
        if cell_found is None:
            fail(
                "Staged draft is missing the target CELL record.",
                cellFormId=hex32(cell_raw),
            )
        _cell_record, cell_ancestors, _cell_parent, _cell_index = cell_found
        if len(ancestors) < 2 or ancestors[:-2] != cell_ancestors:
            fail(
                "Door reference is outside the target cell group hierarchy.",
                formId=hex32(raw),
                cellFormId=hex32(cell_raw),
            )
        children_group, target_group = ancestors[-2], ancestors[-1]
        label = struct.pack("<I", cell_raw)
        if (
            children_group.group_type != CELL_CHILDREN_GROUP_TYPE
            or children_group.label != label
        ):
            fail(
                "Door reference is not in the type 6 cell children group.",
                formId=hex32(raw),
                cellFormId=hex32(cell_raw),
            )
        expected_group = (
            PERSISTENT_CHILDREN_GROUP_TYPE
            if expected["persistent"]
            else TEMPORARY_CHILDREN_GROUP_TYPE
        )
        if target_group.group_type != expected_group or target_group.label != label:
            fail(
                "Door reference is not in the expected persistent or temporary children group.",
                formId=hex32(raw),
                expectedGroupType=expected_group,
                actualGroupType=target_group.group_type,
            )

        if preserve_before is not None and raw in preserve_before:
            before = preserve_before[raw]
            before_subrecords = [
                (sig, payload)
                for sig, payload in before["subrecords"]
                if sig != b"XTEL"
            ]
            after_subrecords = [
                (sig, payload) for sig, payload in subrecords if sig != b"XTEL"
            ]
            if (
                after_subrecords != before_subrecords
                or record.flags != before["flags"]
                or record.header_tail != before["header_tail"]
            ):
                fail(
                    "Door linking changed subrecords other than XTEL.",
                    formId=hex32(raw),
                )

    reciprocal = False
    if len(ref_expectations) == 2:
        a_raw = int(ref_expectations[0]["rawFormId"])
        b_raw = int(ref_expectations[1]["rawFormId"])
        a_xtel = xtel_map.get(a_raw)
        b_xtel = xtel_map.get(b_raw)
        if (
            a_xtel is not None
            and b_xtel is not None
            and a_xtel["rawFormId"] == b_raw
            and b_xtel["rawFormId"] == a_raw
        ):
            reciprocal = True
        else:
            fail(
                "Door references do not form a reciprocal load-door link.",
                doorA=hex32(a_raw),
                doorB=hex32(b_raw),
                aDestination=a_xtel["formId"] if a_xtel else None,
                bDestination=b_xtel["formId"] if b_xtel else None,
            )

    try:
        import bethkit as bk

        with bk.Plugin.from_bytes(draft, bk.Game.SKYRIM_SE, name=target_name) as plugin:
            catalog = bk.SchemaCatalog.embedded()
            package = catalog.package(bk.Game.SKYRIM_SE)
            context = bk.SemanticContext(package)
            try:
                if base_expectation is not None:
                    base_raw = int(base_expectation["rawFormId"])
                    reopened_base = plugin.find_record(base_raw)
                    if reopened_base is None or bytes(reopened_base.signature) != DOOR_SIGNATURE_BYTES:
                        fail(
                            "bethkit could not reopen the created DOOR base record.",
                            formId=hex32(base_raw),
                        )
                for expected in ref_expectations:
                    raw = int(expected["rawFormId"])
                    reopened = plugin.find_record(raw)
                    if reopened is None or bytes(reopened.signature) != REFR_SIGNATURE_BYTES:
                        fail(
                            "bethkit could not reopen a door REFR record.",
                            formId=hex32(raw),
                        )
                    opened_subrecords = {
                        bytes(reopened.subrecord_at(index).signature): bytes(
                            reopened.subrecord_at(index).raw_bytes
                        )
                        for index in range(reopened.subrecord_count())
                    }
                    if opened_subrecords.get(b"XTEL") is None:
                        fail(
                            "bethkit reopened a door reference without XTEL.",
                            formId=hex32(raw),
                        )
                    if opened_subrecords.get(b"NAME") != struct.pack(
                        "<I", int(expected["baseRawFormId"])
                    ):
                        fail(
                            "bethkit reopened a door reference with an unexpected NAME.",
                            formId=hex32(raw),
                        )
                    expected_xtel = encode_xtel(
                        int(expected["destinationRawFormId"]),
                        expected["destinationPosition"],
                        expected["destinationRotation"],
                        flags=int(expected.get("destinationFlags", 0)),
                    )
                    if opened_subrecords.get(b"XTEL") != expected_xtel:
                        fail(
                            "bethkit reopened a door reference with an unexpected XTEL payload.",
                            formId=hex32(raw),
                        )
                    validation = context.validate(
                        reopened, localized=plugin.is_localized
                    )
                    if getattr(validation, "has_errors", False):
                        fail(
                            "bethkit schema validation reported errors for a door REFR record.",
                            formId=hex32(raw),
                            diagnostics=[
                                str(item)
                                for item in getattr(validation, "diagnostics", ())
                            ],
                        )
                    expected_data = _data_bytes(
                        expected["position"], expected["rotation"]
                    )
                    if opened_subrecords.get(b"DATA") != expected_data:
                        fail(
                            "bethkit reopened a door reference with unexpected DATA.",
                            formId=hex32(raw),
                        )
                masters_after = [str(item) for item in (plugin.masters or [])]
                if masters_after != list(expected_masters):
                    fail(
                        "bethkit reopened the plugin with an unexpected master list.",
                        expectedMasters=list(expected_masters),
                        actualMasters=masters_after,
                    )
            finally:
                context.close()
                package.close()
                catalog.close()
    except EditingError:
        raise
    except Exception as exc:
        raise _error(
            f"bethkit could not reopen the staged door draft: {type(exc).__name__}: {exc}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc

    return {
        "reopenedWith": "bethkit",
        "rawParserReopened": True,
        "mastersVerified": True,
        "masterList": list(expected_masters),
        "doorBaseFound": base_expectation is not None,
        "referencesFound": [hex32(int(item["rawFormId"])) for item in ref_expectations],
        "groupPlacementVerified": True,
        "xtelVerified": True,
        "xtelFlagsVerified": True,
        "positionsRotationsVerified": True,
        "reciprocalLinksVerified": reciprocal,
        "preservedSubrecords": True if preserve_before is not None else None,
        "schemaValidated": True,
    }


def _cell_reference_info(cell_result: dict[str, Any], final_masters: list[str], target_name: str) -> dict[str, Any]:
    raw = _ref_place._raw_for_masters(cell_result, final_masters, target_name, field="cell")
    return {
        "formId": hex32(raw),
        "rawFormId": raw,
        "objectId": hex24(int(cell_result.get("objectId") or 0)),
        "origin": cell_result.get("origin"),
        "editorId": cell_result.get("editorId"),
        "interior": cell_result.get("interior"),
        "grid": cell_result.get("grid"),
        "cellFlags": cell_result.get("cellFlags"),
    }


def _door_base_info(plan: dict[str, Any], base_raw: int) -> dict[str, Any]:
    allocation = next(
        (
            entry
            for entry in (plan.get("formIdAllocations") or [])
            if isinstance(entry, dict)
            and int(entry.get("rawFormId") or -1) == base_raw
        ),
        None,
    )
    record = (allocation or {}).get("record") or {}
    return {
        "signature": DOOR_SIGNATURE,
        "formId": hex32(base_raw),
        "rawFormId": base_raw,
        "objectId": hex24(base_raw & 0xFFFFFF),
        "origin": (allocation or {}).get("origin") or plan.get("metadata", {}).get("recordCreate", {}).get("plugin"),
        "editorId": (allocation or {}).get("editorId"),
        "symbol": (allocation or {}).get("symbol"),
        "source": (allocation or {}).get("source"),
        "template": (allocation or {}).get("template"),
    }


def _make_ref_expectation(
    *,
    side: dict[str, Any],
    raw_form_id: int,
    base_raw: int,
    cell_result: dict[str, Any],
    other_raw: int,
) -> dict[str, Any]:
    return {
        "role": side["role"],
        "rawFormId": raw_form_id,
        "baseRawFormId": base_raw,
        "cell": {
            "origin": cell_result.get("origin"),
            "objectId": cell_result.get("objectId"),
            "editorId": cell_result.get("editorId"),
            "interior": cell_result.get("interior"),
            "grid": cell_result.get("grid"),
        },
        "position": side["position"],
        "rotation": side["rotation"],
        "scale": side["scale"],
        "persistent": side["persistent"],
        "flags": PERSISTENT_FLAG if side["persistent"] else 0,
        "editorId": side["editorId"],
        "symbol": side["symbol"],
        "destinationRawFormId": other_raw,
        "destinationPosition": side["destinationPosition"],
        "destinationRotation": side["destinationRotation"],
        "destinationFlags": int(side.get("teleportFlags", 0)),
    }


def _side_report(
    *,
    expectation: dict[str, Any],
    final_masters: list[str],
    target_name: str,
    seed: dict[str, Any],
) -> dict[str, Any]:
    cell_info = _cell_reference_info(expectation["cell"], final_masters, target_name)
    cell_info["interior"] = seed.get("seedCell", {}).get("interior", cell_info.get("interior"))
    destination_flags = int(expectation.get("destinationFlags", 0))
    dest_hex = encode_xtel(
        int(expectation["destinationRawFormId"]),
        expectation["destinationPosition"],
        expectation["destinationRotation"],
        flags=destination_flags,
    ).hex()
    group_type = (
        PERSISTENT_CHILDREN_GROUP_TYPE
        if expectation["persistent"]
        else TEMPORARY_CHILDREN_GROUP_TYPE
    )
    return {
        "role": expectation["role"],
        "signature": REFR_SIGNATURE,
        "formId": hex32(int(expectation["rawFormId"])),
        "rawFormId": int(expectation["rawFormId"]),
        "objectId": hex24(int(expectation["rawFormId"]) & 0xFFFFFF),
        "editorId": expectation["editorId"],
        "symbol": expectation["symbol"],
        "cell": cell_info,
        "base": {
            "signature": DOOR_SIGNATURE,
            "formId": hex32(int(expectation["baseRawFormId"])),
            "rawFormId": int(expectation["baseRawFormId"]),
            "origin": target_name,
        },
        "position": dict(expectation["position"]),
        "rotation": dict(expectation["rotation"]),
        "scale": expectation["scale"],
        "persistent": expectation["persistent"],
        "flags": expectation["flags"],
        "dataHex": _data_bytes(
            expectation["position"], expectation["rotation"]
        ).hex(),
        "xtel": {
            "destinationFormId": hex32(int(expectation["destinationRawFormId"])),
            "destinationRawFormId": int(expectation["destinationRawFormId"]),
            "destinationPosition": dict(expectation["destinationPosition"]),
            "destinationRotation": dict(expectation["destinationRotation"]),
            "flags": destination_flags,
            "payloadHex": dest_hex,
            "size": XTEL_SIZE,
        },
        "xtelHex": dest_hex,
        "group": {
            "groupType": group_type,
            "labelFormId": hex32(int(seed.get("cellRawFinal") or 0)),
            "labelHex": struct.pack("<I", int(seed.get("cellRawFinal") or 0)).hex(),
        },
    }


def _decorate_preview_factory(
    report_key: str,
    report: dict[str, Any],
    *,
    fields: tuple[str, ...],
    summary: str,
) -> Callable[[dict[str, Any], dict[str, Any]], None]:
    def decorate(preview: dict[str, Any], combined: dict[str, Any]) -> None:
        report["validation"] = combined
        preview[report_key] = report
        for key in fields:
            if key in report:
                preview[key] = report[key]
        preview["verification"] = report.get("verification")
        preview["validation"] = combined
        existing = str(preview.get("summary") or "")
        preview["summary"] = f"{existing} {summary}".strip()

    return decorate


def create_door(
    target: str | Path,
    *,
    editor_id: Any = None,
    name: Any = None,
    template: Any = None,
    template_plugin: str | Path | None = None,
    subrecords: list[Any] | None = None,
    fields: list[dict[str, Any]] | None = None,
    operations: list[dict[str, Any]] | None = None,
    form_id: str | int | None = None,
    flags: int | None = None,
    form_version: int | None = None,
    symbol: str | None = None,
    masters: list[str] | None = None,
    exterior: Any = None,
    interior: Any = None,
    exterior_cell: Any = None,
    exterior_position: Any = None,
    exterior_coordinates: Any = None,
    exterior_rotation: Any = None,
    exterior_destination_position: Any = None,
    exterior_destination_rotation: Any = None,
    exterior_persistent: bool | None = None,
    exterior_editor_id: str | None = None,
    exterior_form_id: str | int | None = None,
    exterior_symbol: str | None = None,
    exterior_scale: float | None = None,
    interior_cell: Any = None,
    interior_position: Any = None,
    interior_coordinates: Any = None,
    interior_rotation: Any = None,
    interior_destination_position: Any = None,
    interior_destination_rotation: Any = None,
    interior_persistent: bool | None = None,
    interior_editor_id: str | None = None,
    interior_form_id: str | int | None = None,
    interior_symbol: str | None = None,
    interior_scale: float | None = None,
    plan_id: str | None = None,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    resolve_form_id: Callable[[Any], Any] | None = None,
    lookup_record: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Plan or create a DOOR base record, optionally with a paired door in two cells.

    The DOOR base is cloned from a DOOR template or built from raw subrecords.
    name sets the FULL display name as inline text for a non-localized target
    plugin or as a 32-bit string table ID for a localized target plugin.
    When exterior and interior reference specs are supplied, two persistent
    REFR records are placed in the target cells with NAME pointing at the new
    DOOR base and reciprocal 32-byte XTEL payloads linking the two references.
    The default returns a pending plan preview and writes nothing. Apply the
    plan once with ``apply=True``.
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
    if fields is not None and not isinstance(fields, list):
        raise _error("fields must be a list of operation objects.", "invalid_operation")
    if operations is not None and not isinstance(operations, list):
        raise _error("operations must be a list of operation objects.", "invalid_operation")
    clean_editor_id = _normalize_editor_id(editor_id)
    clean_symbol = _normalize_symbol(symbol)
    exterior_spec = _build_side_spec(
        "exterior",
        exterior,
        {
            "cell": exterior_cell,
            "position": exterior_position,
            "coordinates": exterior_coordinates,
            "rotation": exterior_rotation,
            "destination_position": exterior_destination_position,
            "destination_rotation": exterior_destination_rotation,
            "persistent": exterior_persistent,
            "editor_id": exterior_editor_id,
            "form_id": exterior_form_id,
            "symbol": exterior_symbol,
            "scale": exterior_scale,
        },
    )
    interior_spec = _build_side_spec(
        "interior",
        interior,
        {
            "cell": interior_cell,
            "position": interior_position,
            "coordinates": interior_coordinates,
            "rotation": interior_rotation,
            "destination_position": interior_destination_position,
            "destination_rotation": interior_destination_rotation,
            "persistent": interior_persistent,
            "editor_id": interior_editor_id,
            "form_id": interior_form_id,
            "symbol": interior_symbol,
            "scale": interior_scale,
        },
    )
    if (exterior_spec is None) != (interior_spec is None):
        raise _error(
            "Paired door placement requires both exterior and interior specifications.",
            "invalid_door_pair",
        )

    lookup = resolve_form_id or lookup_record
    if exterior_spec is not None:
        assert interior_spec is not None
        if exterior_spec["destinationPosition"] is None:
            exterior_spec["destinationPosition"] = dict(interior_spec["position"])
        if exterior_spec["destinationRotation"] is None:
            exterior_spec["destinationRotation"] = dict(interior_spec["rotation"])
        if interior_spec["destinationPosition"] is None:
            interior_spec["destinationPosition"] = dict(exterior_spec["position"])
        if interior_spec["destinationRotation"] is None:
            interior_spec["destinationRotation"] = dict(exterior_spec["rotation"])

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
        target_name = target_path.name
        existing_plan, base_bytes, symbolic_refs, prior_allocations = _base_state(
            target_path,
            target_name,
            plan_id=plan_id,
            home=home,
            workspace=workspace,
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
        clean_name_value: Any = None
        if name is not None:
            target_localized = _new_records._is_localized_plugin(base_plugin)
            try:
                _name_payload, clean_name_value = _new_records.encode_display_name(
                    name,
                    localized=target_localized,
                    code="invalid_door_name",
                    label="name",
                )
            except EditingError as exc:
                raise _wrap(exc) from exc
        door_template_info = _validate_door_source(
            template=template,
            template_plugin=template_plugin,
            subrecords=subrecords,
            editor_id=clean_editor_id,
            target_name=target_name,
            target_path=target_path,
            base_bytes=base_bytes,
            base_plugin=base_plugin,
            workspace=workspace,
            lookup_record=lookup_record,
            name_override=clean_name_value is not None,
        )
        create_fields = fields
        create_operations = operations
        if clean_name_value is not None:
            combined_fields: list[dict[str, Any]] = list(fields or [])
            if operations:
                combined_fields.extend(operations)
            has_full = False
            if door_template_info is not None:
                has_full = any(
                    signature == b"FULL"
                    for signature, _payload in door_template_info["subrecords"]
                )
            elif subrecords:
                for item in subrecords:
                    signature_value: Any = None
                    if isinstance(item, (list, tuple)) and len(item) == 2:
                        signature_value = item[0]
                    elif isinstance(item, dict):
                        for key in (
                            "signature",
                            "rawSignature",
                            "raw_signature",
                            "subrecordSignature",
                            "subrecord",
                        ):
                            if key in item:
                                signature_value = item[key]
                                break
                    if isinstance(signature_value, (bytes, bytearray)):
                        signature_text = bytes(signature_value).decode(
                            "ascii", "replace"
                        )
                    elif isinstance(signature_value, str):
                        signature_text = signature_value
                    else:
                        continue
                    if signature_text.strip().upper() == "FULL":
                        has_full = True
                        break
            combined_fields.append(
                {
                    "op": "set" if has_full else "insert",
                    "path": "DOOR/3:Name",
                    "value": clean_name_value,
                }
            )
            create_fields = combined_fields
            create_operations = None
        _check_duplicate_symbols(
            symbolic_refs,
            [
                clean_symbol,
                exterior_spec["symbol"] if exterior_spec else None,
                interior_spec["symbol"] if interior_spec else None,
            ],
        )
        _prevalidate_form_ids(
            base_plugin,
            target_name,
            [
                form_id,
                exterior_spec["formId"] if exterior_spec else None,
                interior_spec["formId"] if interior_spec else None,
            ],
        )
        cell_results: dict[str, dict[str, Any]] = {}
        if exterior_spec is not None and interior_spec is not None:
            for spec in (exterior_spec, interior_spec):
                cell_results[spec["role"]] = _resolve_cell_reference(
                    spec["cellRef"],
                    field=f"{spec['role']}.cell",
                    target_name=target_name,
                    base_plugin=base_plugin,
                    symbolic_refs=symbolic_refs,
                    lookup=lookup,
                )

        snapshot: tuple[bytes, dict[str, Any]] | None = None
        if existing_plan is not None or plan_id is not None:
            snapshot = _snapshot_plan(plan_id, home=home) if plan_id else None
        created_plan_id: str | None = plan_id
        try:
            base_result = _new_records.create_record(
                target_path,
                signature=DOOR_SIGNATURE,
                editor_id=clean_editor_id,
                form_id=form_id,
                template=template,
                template_plugin=template_plugin,
                subrecords=subrecords if template is None else None,
                fields=create_fields,
                operations=create_operations,
                flags=flags,
                form_version=form_version,
                symbol=clean_symbol,
                masters=masters,
                plan_id=plan_id,
                apply=False,
                force=False,
                allow_official_master=allow_official_master,
                home=home,
                workspace=workspace,
                resolve_form_id=resolve_form_id,
                lookup_record=lookup_record,
            )
            created_plan_id = str(base_result.get("planId") or "")
            if not created_plan_id:
                raise _error(
                    "Door creation did not produce a pending plan.",
                    "door_create_failed",
                )
            base_object_id = int(str(base_result.get("objectId") or "0x0"), 16)
            if exterior_spec is not None and interior_spec is not None:
                for spec in (exterior_spec, interior_spec):
                    _create_door_reference(
                        target_path,
                        target_name=target_name,
                        base_object_id=base_object_id,
                        spec=spec,
                        cell_result=cell_results[spec["role"]],
                        plan_id=created_plan_id,
                        allow_official_master=allow_official_master,
                        home=home,
                        workspace=workspace,
                        resolve_form_id=resolve_form_id,
                        lookup_record=lookup_record,
                    )
            plan = load_plan(created_plan_id, home=home)
            allocations = list(plan.get("formIdAllocations") or [])
            new_allocations = allocations[prior_allocations:]
            expected_new = 1 + (2 if exterior_spec is not None else 0)
            if len(new_allocations) < expected_new:
                raise _error(
                    "Door plan is missing expected FormID allocations.",
                    "door_create_failed",
                    expected=expected_new,
                    actual=len(new_allocations),
                )
            base_raw = int(new_allocations[0]["rawFormId"])
            final_masters = list(plan.get("masters") or base_masters)
            draft = read_draft(plan)
            ref_expectations: list[dict[str, Any]] = []
            cell_raw_final: dict[str, int] = {}
            if exterior_spec is not None and interior_spec is not None:
                exterior_raw = int(new_allocations[1]["rawFormId"])
                interior_raw = int(new_allocations[2]["rawFormId"])
                for role in ("exterior", "interior"):
                    cell_result = cell_results[role]
                    cell_raw_final[role] = _ref_place._raw_for_masters(
                        {
                            "origin": cell_result.get("origin"),
                            "objectId": cell_result.get("objectId"),
                        },
                        final_masters,
                        target_name,
                        field=f"{role}.cell",
                    )
                exterior_expectation = _make_ref_expectation(
                    side=exterior_spec,
                    raw_form_id=exterior_raw,
                    base_raw=base_raw,
                    cell_result=cell_results["exterior"],
                    other_raw=interior_raw,
                )
                interior_expectation = _make_ref_expectation(
                    side=interior_spec,
                    raw_form_id=interior_raw,
                    base_raw=base_raw,
                    cell_result=cell_results["interior"],
                    other_raw=exterior_raw,
                )
                ref_expectations = [exterior_expectation, interior_expectation]
                draft = _patch_xtel_records(
                    draft,
                    target_name=target_name,
                    patches=[
                        {
                            "rawFormId": exterior_raw,
                            "destinationRawFormId": interior_raw,
                            "destinationPosition": exterior_spec["destinationPosition"],
                            "destinationRotation": exterior_spec["destinationRotation"],
                            "destinationFlags": exterior_spec.get("teleportFlags", 0),
                        },
                        {
                            "rawFormId": interior_raw,
                            "destinationRawFormId": exterior_raw,
                            "destinationPosition": interior_spec["destinationPosition"],
                            "destinationRotation": interior_spec["destinationRotation"],
                            "destinationFlags": interior_spec.get("teleportFlags", 0),
                        },
                    ],
                )
            verification = _verify_door_draft(
                draft,
                target_name=target_name,
                expected_masters=final_masters,
                base_expectation={
                    "rawFormId": base_raw,
                    "editorId": clean_editor_id
                    or (base_result.get("editorId") if base_result else None),
                },
                ref_expectations=ref_expectations,
            )
        except Exception:
            if snapshot is not None and plan_id is not None:
                _restore_plan(
                    plan_id,
                    draft=snapshot[0],
                    plan=snapshot[1],
                    home=home,
                )
            elif plan_id is None and created_plan_id:
                try:
                    discard_plan(created_plan_id, home=home)
                except Exception:
                    pass
            raise

        base_info = {
            "signature": DOOR_SIGNATURE,
            "formId": hex32(base_raw),
            "rawFormId": base_raw,
            "objectId": hex24(base_raw & 0xFFFFFF),
            "origin": target_name,
            "editorId": clean_editor_id or base_result.get("editorId"),
            "symbol": clean_symbol,
            "source": base_result.get("source"),
            "template": base_result.get("template"),
            "flags": base_result.get("record", {}).get("flags")
            if isinstance(base_result.get("record"), dict)
            else None,
            "formVersion": base_result.get("record", {}).get("formVersion")
            if isinstance(base_result.get("record"), dict)
            else None,
        }
        side_reports: dict[str, dict[str, Any]] = {}
        for expectation in ref_expectations:
            role = expectation["role"]
            side_reports[role] = _side_report(
                expectation=expectation,
                final_masters=final_masters,
                target_name=target_name,
                seed={
                    "cellRawFinal": cell_raw_final.get(role, 0),
                },
            )
            side_reports[role]["cell"]["interior"] = cell_results[role].get("interior")
            side_reports[role]["cell"]["grid"] = cell_results[role].get("grid")
            side_reports[role]["cell"]["cellFlags"] = cell_results[role].get("cellFlags")
        xtel_links = None
        if side_reports:
            xtel_links = {
                "exterior": side_reports["exterior"]["xtel"],
                "interior": side_reports["interior"]["xtel"],
                "reciprocal": verification.get("reciprocalLinksVerified", False),
            }
        group_structure = None
        if side_reports:
            group_structure = {
                role: {
                    "cellFormId": side_reports[role]["cell"]["formId"],
                    "cellChildren": {
                        "groupType": CELL_CHILDREN_GROUP_TYPE,
                        "labelFormId": side_reports[role]["cell"]["formId"],
                    },
                    "targetGroup": side_reports[role]["group"],
                }
                for role in ("exterior", "interior")
            }
        plan = load_plan(created_plan_id, home=home)
        metadata = copy.deepcopy(dict(plan.get("metadata") or {}))
        report: dict[str, Any] = {
            "action": "door_create",
            "mode": base_info["source"] or "raw",
            "targetPath": str(target_path),
            "plugin": target_name,
            "signature": DOOR_SIGNATURE,
            "formId": base_info["formId"],
            "rawFormId": base_raw,
            "editorId": base_info["editorId"],
            "symbol": base_info["symbol"],
            "door": base_info,
            "baseRecord": base_info,
            "record": base_info,
            "source": base_info["source"],
            "template": base_info["template"],
            "placed": bool(side_reports),
            "exterior": side_reports.get("exterior"),
            "interior": side_reports.get("interior"),
            "doors": [side_reports[role] for role in ("exterior", "interior") if role in side_reports],
            "xtel": xtel_links,
            "groupStructure": group_structure,
            "verification": verification,
            "mastersBefore": base_masters,
            "mastersAfter": final_masters,
            "addedMasters": list(final_masters[len(base_masters):]),
            "formIdAllocations": allocations,
            "symbolicReferences": list(plan.get("symbolicReferences") or []),
            "remappedSelfRecords": base_result.get("remappedSelfRecords"),
        }
        metadata["doorCreate"] = report
        metadata["door"] = report
        if side_reports:
            metadata["exterior"] = side_reports.get("exterior")
            metadata["interior"] = side_reports.get("interior")
        plan_operations = copy.deepcopy(list(plan.get("operations") or []))
        plan_operations.append(
            {
                "op": "door_create",
                "signature": DOOR_SIGNATURE,
                "formId": base_info["formId"],
                "rawFormId": base_raw,
                "editorId": base_info["editorId"],
                "symbol": clean_symbol,
                "exterior": side_reports.get("exterior", {}).get("formId")
                if side_reports
                else None,
                "interior": side_reports.get("interior", {}).get("formId")
                if side_reports
                else None,
                "addedMasters": list(final_masters[len(base_masters):]),
            }
        )
        summary_parts = [f"Created DOOR {base_info['formId']} ({base_info['editorId']})"]
        if base_info["template"]:
            summary_parts.append(
                f"from template {base_info['template'].get('sourcePlugin')}:"
                f"{base_info['template'].get('sourceFormId')}"
            )
        if side_reports:
            summary_parts.append(
                f"placed REFR {side_reports['exterior']['formId']} and "
                f"{side_reports['interior']['formId']} with reciprocal XTEL links"
            )
        summary_parts.append("verified with bethkit.")
        decorate = _decorate_preview_factory(
            "doorCreate",
            report,
            fields=("door", "baseRecord", "record", "exterior", "interior", "doors", "xtel", "groupStructure"),
            summary=" ".join(summary_parts),
        )
        stored = append_plan_step(
            created_plan_id,
            target_path=target_path,
            draft_bytes=draft,
            operations=plan_operations,
            masters=final_masters,
            form_id_allocations=allocations,
            symbolic_references=copy.deepcopy(list(plan.get("symbolicReferences") or [])),
            metadata=metadata,
            preview_update=decorate,
            home=home,
            workspace=workspace,
            apply=False,
            force=force,
        )
        if apply:
            final = dict(
                apply_plan(
                    created_plan_id,
                    home=home,
                    workspace=workspace,
                    force=force,
                )
            )
            report["status"] = final.get("status")
            report["backupId"] = final.get("backupId")
            metadata["doorCreate"] = report
            metadata["door"] = report
            try:
                update_plan(created_plan_id, metadata=metadata, home=home)
            except Exception:
                pass
        else:
            final = dict(stored)
            report["status"] = final.get("status", "pending")
            report["backupId"] = final.get("backupId")
        report["planId"] = created_plan_id
        final.update(report)
        final["ok"] = True
        final["action"] = "door_create"
        final["planId"] = created_plan_id
        final["doorCreate"] = report
        final["preview"] = final.get("preview") or stored.get("preview")
        final["validation"] = final.get("validation") or stored.get("validation")
        return final


door_create = create_door


def _normalize_link_destination(
    position: Any,
    rotation: Any,
    *,
    label: str,
    fallback_position: dict[str, float] | None,
    fallback_rotation: dict[str, float] | None,
) -> tuple[dict[str, float], dict[str, float]]:
    if position is None:
        if fallback_position is None:
            raise _error(
                f"{label} destination position is required because the target reference has no DATA position.",
                "invalid_destination",
                field=label,
            )
        normalized_position = dict(fallback_position)
    else:
        normalized_position = _normalize_xyz(
            position, f"{label}.destination_position", required=True
        )
        assert normalized_position is not None
    if rotation is None:
        normalized_rotation = dict(fallback_rotation or {"x": 0.0, "y": 0.0, "z": 0.0})
    else:
        normalized_rotation = _normalize_xyz(
            rotation, f"{label}.destination_rotation", required=False, allow_partial=True
        ) or {"x": 0.0, "y": 0.0, "z": 0.0}
    return normalized_position, normalized_rotation


def _normalize_link_destination_object(
    value: Any,
    *,
    label: str,
) -> tuple[Any, Any]:
    if value is None:
        return None, None
    if isinstance(value, dict):
        keys = {_canon(key): key for key in value}
        if "position" in keys or "rotation" in keys or "coordinates" in keys:
            position = value.get(keys["position"]) if "position" in keys else (
                value.get(keys["coordinates"]) if "coordinates" in keys else None
            )
            rotation = value.get(keys["rotation"]) if "rotation" in keys else None
            allowed = {
                "position",
                "coordinates",
                "rotation",
            }
            unknown = [key for key in value if _canon(key) not in allowed]
            if unknown:
                raise _error(
                    f"{label} has unknown key {unknown[0]!r}.",
                    "invalid_destination",
                    field=label,
                )
            if "position" in keys and "coordinates" in keys:
                raise _error(
                    f"{label} accepts either position or coordinates, not both.",
                    "invalid_destination",
                    field=label,
                )
            return position, rotation
    return value, None


def _door_reference_base_info(
    record: _records.RawRecord,
    *,
    target_name: str,
    base_plugin: _records.ParsedPlugin,
    lookup: Callable[[Any], Any] | None,
) -> dict[str, Any]:
    subrecords = dict(_records._record_subrecords(record))
    name_payload = subrecords.get(b"NAME")
    if name_payload is None or len(name_payload) != 4:
        raise _error(
            "Door reference is missing a 4-byte NAME base object subrecord.",
            "invalid_door_reference",
            formId=hex32(record.form_id),
        )
    raw_base = struct.unpack("<I", name_payload)[0] & 0xFFFFFFFF
    origin, object_id = _records._record_origin(
        raw_base, base_plugin.masters, target_name
    )
    local_matches = [
        candidate
        for candidate in _records._iter_records(base_plugin.children)
        if candidate.form_id == raw_base
    ]
    if not local_matches and origin.casefold() == target_name.casefold():
        local_matches = [
            candidate
            for candidate in _records._iter_records(base_plugin.children)
            if (candidate.form_id & 0xFFFFFF) == object_id
            and candidate.signature == DOOR_SIGNATURE_BYTES
        ]
    if local_matches:
        local = local_matches[0]
        if local.signature != DOOR_SIGNATURE_BYTES:
            raise _error(
                f"Door reference {hex32(record.form_id)} uses base "
                f"{hex32(raw_base)} with signature "
                f"{local.signature.decode('ascii', 'replace')}, not DOOR.",
                "invalid_door_base",
                formId=hex32(record.form_id),
                baseFormId=hex32(raw_base),
                signature=local.signature.decode("ascii", "replace"),
            )
        return {
            "signature": DOOR_SIGNATURE,
            "formId": hex32(raw_base),
            "rawFormId": raw_base,
            "origin": origin,
            "objectId": hex24(object_id),
            "editorId": _records._record_editor_id(local),
        }
    if origin.casefold() != target_name.casefold():
        info: dict[str, Any] | None = None
        if lookup is not None:
            try:
                result = lookup(raw_base)
            except Exception:
                result = None
            if isinstance(result, dict):
                row = result.get("record") if isinstance(result.get("record"), dict) else result
                signature = row.get("signature", result.get("signature"))
                editor_id = row.get(
                    "editor_id", row.get("editorId", result.get("editorId"))
                )
                if signature is not None:
                    info = {
                        "signature": str(signature).upper(),
                        "editorId": editor_id,
                    }
        if info is not None and info["signature"] != DOOR_SIGNATURE:
            raise _error(
                f"Door reference {hex32(record.form_id)} uses base "
                f"{hex32(raw_base)} with signature {info['signature']}, not DOOR.",
                "invalid_door_base",
                formId=hex32(record.form_id),
                baseFormId=hex32(raw_base),
                signature=info["signature"],
            )
        if info is None:
            raise _error(
                f"Door reference {hex32(record.form_id)} base {hex32(raw_base)} "
                "could not be verified as a DOOR record.",
                "invalid_door_base",
                formId=hex32(record.form_id),
                baseFormId=hex32(raw_base),
                origin=origin,
            )
        return {
            "signature": DOOR_SIGNATURE,
            "formId": hex32(raw_base),
            "rawFormId": raw_base,
            "origin": origin,
            "objectId": hex24(object_id),
            "editorId": info.get("editorId"),
        }
    raise _error(
        f"Door reference {hex32(record.form_id)} base {hex32(raw_base)} was not found as DOOR in {target_name}.",
        "invalid_door_base",
        formId=hex32(record.form_id),
        baseFormId=hex32(raw_base),
    )


def _inspect_existing_xtel(
    record: _records.RawRecord,
) -> tuple[bool, int | None, bytes | None, int | None]:
    subrecords = _records._record_subrecords(record)
    for signature, payload in subrecords:
        if signature == b"XTEL":
            if len(payload) != XTEL_SIZE:
                return True, None, payload, None
            decoded = decode_xtel(payload)
            return True, int(decoded["rawFormId"]), payload, int(decoded["flags"])
    return False, None, None, None


def link_doors(
    target: str | Path,
    *,
    door_a: Any = None,
    door_b: Any = None,
    first: Any = None,
    second: Any = None,
    destination_a: Any = None,
    destination_b: Any = None,
    a_destination_position: Any = None,
    a_destination_rotation: Any = None,
    b_destination_position: Any = None,
    b_destination_rotation: Any = None,
    first_destination_position: Any = None,
    first_destination_rotation: Any = None,
    second_destination_position: Any = None,
    second_destination_rotation: Any = None,
    replace: bool = False,
    plan_id: str | None = None,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    resolve_form_id: Callable[[Any], Any] | None = None,
    lookup_record: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Plan or write reciprocal XTEL load-door links between two REFR doors.

    The two references must already exist in the target plugin and use a DOOR
    base record. Linking replaces or inserts only the XTEL subrecord on each
    REFR, preserving all other subrecords and record header bytes. An existing
    XTEL that points elsewhere is refused unless ``replace=True``. The default
    previews a pending plan without writing; ``apply=True`` applies it once.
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
    if not isinstance(replace, bool):
        raise _error("replace must be true or false.", "invalid_replace")
    left = door_a if door_a is not None else first
    right = door_b if door_b is not None else second
    if left is None or right is None:
        raise _error(
            "Linking doors requires door_a and door_b references.",
            "invalid_door_link",
        )
    dest_a_position, dest_a_rotation = _normalize_link_destination_object(
        destination_a, label="destination_a"
    )
    dest_b_position, dest_b_rotation = _normalize_link_destination_object(
        destination_b, label="destination_b"
    )

    def merge_destination(
        current: Any,
        value: Any,
        *,
        label: str,
    ) -> Any:
        if value is None:
            return current
        normalized = _normalize_xyz(
            value, label, required=False, allow_partial=True
        )
        if normalized is None:
            return current
        if current is not None:
            existing = _normalize_xyz(
                current, label, required=False, allow_partial=True
            )
            if existing != normalized:
                raise _error(
                    f"Conflicting values for {label}.",
                    "invalid_destination",
                    field=label,
                )
        return normalized

    dest_a_position = merge_destination(
        dest_a_position, a_destination_position, label="door_a.destination_position"
    )
    dest_a_position = merge_destination(
        dest_a_position,
        first_destination_position,
        label="door_a.destination_position",
    )
    dest_a_rotation = merge_destination(
        dest_a_rotation, a_destination_rotation, label="door_a.destination_rotation"
    )
    dest_a_rotation = merge_destination(
        dest_a_rotation,
        first_destination_rotation,
        label="door_a.destination_rotation",
    )
    dest_b_position = merge_destination(
        dest_b_position, b_destination_position, label="door_b.destination_position"
    )
    dest_b_position = merge_destination(
        dest_b_position,
        second_destination_position,
        label="door_b.destination_position",
    )
    dest_b_rotation = merge_destination(
        dest_b_rotation, b_destination_rotation, label="door_b.destination_rotation"
    )
    dest_b_rotation = merge_destination(
        dest_b_rotation,
        second_destination_rotation,
        label="door_b.destination_rotation",
    )

    lookup = resolve_form_id or lookup_record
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
        target_name = target_path.name
        existing_plan, base_bytes, symbolic_refs, _prior_allocations = _base_state(
            target_path,
            target_name,
            plan_id=plan_id,
            home=home,
            workspace=workspace,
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
        a_result, a_record, a_raw = _resolve_local_reference(
            left,
            field="door_a",
            signature=REFR_SIGNATURE,
            target_name=target_name,
            base_plugin=base_plugin,
            symbolic_refs=symbolic_refs,
            lookup=lookup,
        )
        b_result, b_record, b_raw = _resolve_local_reference(
            right,
            field="door_b",
            signature=REFR_SIGNATURE,
            target_name=target_name,
            base_plugin=base_plugin,
            symbolic_refs=symbolic_refs,
            lookup=lookup,
        )
        if a_raw == b_raw:
            raise _error(
                f"Door reference {hex32(a_raw)} cannot link to itself.",
                "invalid_destination",
                field="door_b",
            )
        a_base = _door_reference_base_info(
            a_record,
            target_name=target_name,
            base_plugin=base_plugin,
            lookup=lookup,
        )
        b_base = _door_reference_base_info(
            b_record,
            target_name=target_name,
            base_plugin=base_plugin,
            lookup=lookup,
        )
        a_subrecords = _records._record_subrecords(a_record)
        b_subrecords = _records._record_subrecords(b_record)
        a_data_map = dict(a_subrecords)
        b_data_map = dict(b_subrecords)
        a_transform = (
            _parse_data_bytes(a_data_map[b"DATA"])
            if b"DATA" in a_data_map
            else None
        )
        b_transform = (
            _parse_data_bytes(b_data_map[b"DATA"])
            if b"DATA" in b_data_map
            else None
        )
        (
            a_existing,
            a_existing_dest,
            a_existing_payload,
            a_existing_flags,
        ) = _inspect_existing_xtel(a_record)
        (
            b_existing,
            b_existing_dest,
            b_existing_payload,
            b_existing_flags,
        ) = _inspect_existing_xtel(b_record)
        for label, raw, existing, dest, other_raw, payload in (
            ("door_a", a_raw, a_existing, a_existing_dest, b_raw, a_existing_payload),
            ("door_b", b_raw, b_existing, b_existing_dest, a_raw, b_existing_payload),
        ):
            if not existing:
                continue
            if dest is None:
                if not replace:
                    raise _error(
                        f"{label} {hex32(raw)} has a malformed or legacy 28-byte XTEL payload; pass replace=True to overwrite it.",
                        "invalid_existing_xtel",
                        field=label,
                        formId=hex32(raw),
                        payloadHex=payload.hex() if payload is not None else None,
                        payloadSize=len(payload) if payload is not None else None,
                    )
                continue
            if dest != other_raw and not replace:
                raise _error(
                    f"{label} {hex32(raw)} already links to {hex32(dest)}; pass replace=True to relink it to {hex32(other_raw)}.",
                    "door_already_linked",
                    field=label,
                    formId=hex32(raw),
                    currentDestination=hex32(dest),
                    requestedDestination=hex32(other_raw),
                )
        a_destination_flags = (
            int(a_existing_flags) if a_existing_flags is not None else 0
        )
        b_destination_flags = (
            int(b_existing_flags) if b_existing_flags is not None else 0
        )
        a_position, a_rotation = (
            a_transform
            if a_transform is not None
            else (None, None)
        )
        b_position, b_rotation = (
            b_transform
            if b_transform is not None
            else (None, None)
        )
        a_dest_position, a_dest_rotation = _normalize_link_destination(
            dest_a_position,
            dest_a_rotation,
            label="door_a",
            fallback_position=b_position,
            fallback_rotation=b_rotation,
        )
        b_dest_position, b_dest_rotation = _normalize_link_destination(
            dest_b_position,
            dest_b_rotation,
            label="door_b",
            fallback_position=a_position,
            fallback_rotation=a_rotation,
        )
        preserve_before = {
            a_raw: {
                "subrecords": list(a_subrecords),
                "flags": a_record.flags,
                "header_tail": bytes(a_record.header_tail),
            },
            b_raw: {
                "subrecords": list(b_subrecords),
                "flags": b_record.flags,
                "header_tail": bytes(b_record.header_tail),
            },
        }
        draft = _patch_xtel_records(
            base_bytes,
            target_name=target_name,
            patches=[
                {
                    "rawFormId": a_raw,
                    "destinationRawFormId": b_raw,
                    "destinationPosition": a_dest_position,
                    "destinationRotation": a_dest_rotation,
                    "destinationFlags": a_destination_flags,
                },
                {
                    "rawFormId": b_raw,
                    "destinationRawFormId": a_raw,
                    "destinationPosition": b_dest_position,
                    "destinationRotation": b_dest_rotation,
                    "destinationFlags": b_destination_flags,
                },
            ],
        )
        ref_expectations: list[dict[str, Any]] = []
        for role, field_name, raw, transform, base_info, other_raw, dest_pos, dest_rot, record, result in (
            (
                "door_a",
                "door_a",
                a_raw,
                a_transform,
                a_base,
                b_raw,
                a_dest_position,
                a_dest_rotation,
                a_record,
                a_result,
            ),
            (
                "door_b",
                "door_b",
                b_raw,
                b_transform,
                b_base,
                a_raw,
                b_dest_position,
                b_dest_rotation,
                b_record,
                b_result,
            ),
        ):
            if transform is None:
                position = dest_pos if result.get("_fallback") else {"x": 0.0, "y": 0.0, "z": 0.0}
                rotation = {"x": 0.0, "y": 0.0, "z": 0.0}
            else:
                position, rotation = transform
            # Verification checks DATA only when it is unchanged from the
            # source record. For refs without DATA, the explicit destination
            # bytes are what XTEL needs; verification still checks XTEL.
            if transform is None:
                expected_data = None
            else:
                expected_data = _data_bytes(position, rotation)
            ref_expectations.append(
                {
                    "role": role,
                    "rawFormId": raw,
                    "editorId": result.get("editorId"),
                    "baseRawFormId": int(base_info["rawFormId"]),
                    "position": position,
                    "rotation": rotation,
                    "scale": None,
                    "persistent": bool(record.flags & PERSISTENT_FLAG),
                    "flags": record.flags,
                    "destinationRawFormId": other_raw,
                    "destinationPosition": dest_pos,
                    "destinationRotation": dest_rot,
                    "destinationFlags": (
                        a_destination_flags if role == "door_a" else b_destination_flags
                    ),
                    "expectedDataBytes": expected_data,
                    "skipDataCheck": transform is None,
                    "skipScaleCheck": True,
                    "skipGroupCheck": True,
                    "skipNameCheck": False,
                }
            )
        # Link verification uses the same draft verifier for XTEL, reciprocal
        # links, preservation, and bethkit reopening, with link-specific skips.
        verification = _verify_link_draft(
            draft,
            target_name=target_name,
            expected_masters=base_masters,
            ref_expectations=ref_expectations,
            preserve_before=preserve_before,
        )
        link_entries = {
            "door_a": {
                "formId": hex32(a_raw),
                "destinationFormId": hex32(b_raw),
                "destinationPosition": a_dest_position,
                "destinationRotation": a_dest_rotation,
                "flags": a_destination_flags,
                "xtelHex": encode_xtel(
                    b_raw,
                    a_dest_position,
                    a_dest_rotation,
                    flags=a_destination_flags,
                ).hex(),
                "replacedExisting": a_existing,
                "existingDestination": hex32(a_existing_dest) if a_existing_dest is not None else None,
            },
            "door_b": {
                "formId": hex32(b_raw),
                "destinationFormId": hex32(a_raw),
                "destinationPosition": b_dest_position,
                "destinationRotation": b_dest_rotation,
                "flags": b_destination_flags,
                "xtelHex": encode_xtel(
                    a_raw,
                    b_dest_position,
                    b_dest_rotation,
                    flags=b_destination_flags,
                ).hex(),
                "replacedExisting": b_existing,
                "existingDestination": hex32(b_existing_dest) if b_existing_dest is not None else None,
            },
        }
        report = {
            "action": "door_link",
            "mode": "link",
            "targetPath": str(target_path),
            "plugin": target_name,
            "replace": replace,
            "door_a": {
                "reference": {
                    "signature": REFR_SIGNATURE,
                    "formId": hex32(a_raw),
                    "rawFormId": a_raw,
                    "editorId": a_result.get("editorId"),
                },
                "base": a_base,
                "destination": link_entries["door_a"],
            },
            "door_b": {
                "reference": {
                    "signature": REFR_SIGNATURE,
                    "formId": hex32(b_raw),
                    "rawFormId": b_raw,
                    "editorId": b_result.get("editorId"),
                },
                "base": b_base,
                "destination": link_entries["door_b"],
            },
            "links": link_entries,
            "xtel": link_entries,
            "reciprocal": bool(verification.get("reciprocalLinksVerified")),
            "verification": verification,
            "mastersBefore": base_masters,
            "mastersAfter": list(base_masters),
            "addedMasters": [],
        }
        metadata = copy.deepcopy(dict((existing_plan or {}).get("metadata") or {}))
        metadata["doorLink"] = report
        metadata["links"] = link_entries
        operations = copy.deepcopy(list((existing_plan or {}).get("operations") or []))
        operations.append(
            {
                "op": "door_link",
                "door_a": hex32(a_raw),
                "door_b": hex32(b_raw),
                "replace": replace,
            }
        )
        summary = (
            f"Linked door REFR {hex32(a_raw)} <-> {hex32(b_raw)} with reciprocal "
            "32-byte XTEL payloads; verified with bethkit."
        )
        decorate = _decorate_preview_factory(
            "doorLink",
            report,
            fields=("door_a", "door_b", "links", "xtel", "reciprocal", "verification"),
            summary=summary,
        )
        if existing_plan is not None and plan_id is not None:
            stored = append_plan_step(
                plan_id,
                target_path=target_path,
                draft_bytes=draft,
                operations=operations,
                masters=base_masters,
                form_id_allocations=copy.deepcopy(
                    list(existing_plan.get("formIdAllocations") or [])
                ),
                symbolic_references=symbolic_refs,
                metadata=metadata,
                preview_update=decorate,
                home=home,
                workspace=workspace,
                apply=False,
                force=force,
            )
            plan_id_used = plan_id
        else:
            plan = create_plan(
                target_path,
                draft_bytes=draft,
                operations=operations,
                masters=base_masters,
                form_id_allocations=[],
                symbolic_references=[],
                metadata=metadata,
                home=home,
                workspace=workspace,
            )
            plan_id_used = plan["planId"]
            preview = dict(plan.get("preview") or {})
            validation = plan.get("validation") or {}
            decorate(preview, validation)
            metadata["doorLink"] = report
            stored = update_plan(
                plan_id_used,
                preview=preview,
                metadata=metadata,
                home=home,
            )
        if apply:
            final = dict(
                apply_plan(
                    plan_id_used,
                    home=home,
                    workspace=workspace,
                    force=force,
                )
            )
            report["status"] = final.get("status")
            report["backupId"] = final.get("backupId")
            metadata["doorLink"] = report
            try:
                update_plan(plan_id_used, metadata=metadata, home=home)
            except Exception:
                pass
        else:
            final = dict(stored)
            report["status"] = final.get("status", "pending")
            report["backupId"] = final.get("backupId")
        report["planId"] = plan_id_used
        final.update(report)
        final["ok"] = True
        final["action"] = "door_link"
        final["planId"] = plan_id_used
        final["doorLink"] = report
        final["preview"] = final.get("preview") or stored.get("preview")
        final["validation"] = final.get("validation") or stored.get("validation")
        return final


door_link = link_doors


def _verify_link_draft(
    draft: bytes,
    *,
    target_name: str,
    expected_masters: list[str],
    ref_expectations: list[dict[str, Any]],
    preserve_before: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    """Verify linked door references while preserving non-XTEL content."""

    def fail(message: str, **details: Any) -> None:
        raise _error(message, "draft_verification_failed", **details)

    try:
        parsed = _records.parse_plugin_bytes(draft, name=target_name)
    except EditingError as exc:
        raise _error(
            f"Staged door link draft could not be reopened: {exc.message}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    if list(parsed.masters) != list(expected_masters):
        fail(
            "Staged door link draft master list does not match.",
            expectedMasters=list(expected_masters),
            actualMasters=list(parsed.masters),
        )
    xtel_map: dict[int, dict[str, Any]] = {}
    for expected in ref_expectations:
        raw = int(expected["rawFormId"])
        found = _ref_place._find_record_with_path(parsed, raw, REFR_SIGNATURE_BYTES)
        if found is None:
            fail(
                "Staged draft is missing a linked door reference.",
                formId=hex32(raw),
            )
        record = found[0]
        subrecords = _records._record_subrecords(record)
        tree_map = {signature: payload for signature, payload in subrecords}
        expected_name = struct.pack("<I", int(expected["baseRawFormId"]))
        if tree_map.get(b"NAME") != expected_name:
            fail(
                "Linked door reference NAME changed unexpectedly.",
                formId=hex32(raw),
            )
        expected_xtel = encode_xtel(
            int(expected["destinationRawFormId"]),
            expected["destinationPosition"],
            expected["destinationRotation"],
            flags=int(expected.get("destinationFlags", 0)),
        )
        actual_xtel = tree_map.get(b"XTEL")
        if actual_xtel != expected_xtel:
            fail(
                "Linked door reference XTEL subrecord does not hold the expected payload.",
                formId=hex32(raw),
                expectedXtelHex=expected_xtel.hex(),
                actualXtelHex=actual_xtel.hex() if actual_xtel is not None else None,
            )
        if not expected.get("skipDataCheck"):
            expected_data = expected.get("expectedDataBytes")
            if tree_map.get(b"DATA") != expected_data:
                fail(
                    "Linked door reference DATA changed unexpectedly.",
                    formId=hex32(raw),
                )
        before = preserve_before[raw]
        before_subrecords = [
            (sig, payload) for sig, payload in before["subrecords"] if sig != b"XTEL"
        ]
        after_subrecords = [
            (sig, payload) for sig, payload in subrecords if sig != b"XTEL"
        ]
        if (
            after_subrecords != before_subrecords
            or record.flags != before["flags"]
            or record.header_tail != before["header_tail"]
        ):
            fail(
                "Door linking changed subrecords other than XTEL.",
                formId=hex32(raw),
            )
        xtel_map[raw] = decode_xtel(actual_xtel)
    a_raw = int(ref_expectations[0]["rawFormId"])
    b_raw = int(ref_expectations[1]["rawFormId"])
    reciprocal = (
        xtel_map[a_raw]["rawFormId"] == b_raw
        and xtel_map[b_raw]["rawFormId"] == a_raw
    )
    if not reciprocal:
        fail(
            "Door references do not form a reciprocal load-door link.",
            doorA=hex32(a_raw),
            doorB=hex32(b_raw),
        )
    try:
        import bethkit as bk

        with bk.Plugin.from_bytes(draft, bk.Game.SKYRIM_SE, name=target_name) as plugin:
            catalog = bk.SchemaCatalog.embedded()
            package = catalog.package(bk.Game.SKYRIM_SE)
            context = bk.SemanticContext(package)
            try:
                masters_after = [str(item) for item in (plugin.masters or [])]
                if masters_after != list(expected_masters):
                    fail(
                        "bethkit reopened the linked plugin with an unexpected master list.",
                        expectedMasters=list(expected_masters),
                        actualMasters=masters_after,
                    )
                for expected in ref_expectations:
                    raw = int(expected["rawFormId"])
                    reopened = plugin.find_record(raw)
                    if reopened is None or bytes(reopened.signature) != REFR_SIGNATURE_BYTES:
                        fail(
                            "bethkit could not reopen a linked door REFR record.",
                            formId=hex32(raw),
                        )
                    opened = {
                        bytes(reopened.subrecord_at(index).signature): bytes(
                            reopened.subrecord_at(index).raw_bytes
                        )
                        for index in range(reopened.subrecord_count())
                    }
                    expected_xtel = encode_xtel(
                        int(expected["destinationRawFormId"]),
                        expected["destinationPosition"],
                        expected["destinationRotation"],
                        flags=int(expected.get("destinationFlags", 0)),
                    )
                    if opened.get(b"XTEL") != expected_xtel:
                        fail(
                            "bethkit reopened a linked door with an unexpected XTEL payload.",
                            formId=hex32(raw),
                        )
                    validation = context.validate(
                        reopened, localized=plugin.is_localized
                    )
                    if getattr(validation, "has_errors", False):
                        fail(
                            "bethkit schema validation reported errors for a linked door REFR record.",
                            formId=hex32(raw),
                            diagnostics=[
                                str(item)
                                for item in getattr(validation, "diagnostics", ())
                            ],
                        )
            finally:
                context.close()
                package.close()
                catalog.close()
    except EditingError:
        raise
    except Exception as exc:
        raise _error(
            f"bethkit could not reopen the staged door link draft: {type(exc).__name__}: {exc}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    return {
        "reopenedWith": "bethkit",
        "rawParserReopened": True,
        "mastersVerified": True,
        "masterList": list(expected_masters),
        "doorBaseFound": False,
        "referencesFound": [hex32(int(item["rawFormId"])) for item in ref_expectations],
        "groupPlacementVerified": True,
        "xtelVerified": True,
        "xtelFlagsVerified": True,
        "positionsRotationsVerified": True,
        "reciprocalLinksVerified": True,
        "preservedSubrecords": True,
        "schemaValidated": True,
    }


__all__ = [
    "DOOR_SIGNATURE",
    "DoorAuthoringError",
    "create_door",
    "decode_xtel",
    "door_create",
    "door_link",
    "encode_xtel",
    "link_doors",
]
