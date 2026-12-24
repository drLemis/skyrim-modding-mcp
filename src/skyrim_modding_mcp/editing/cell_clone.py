"""Clone an interior CELL record with its children groups and references."""

from __future__ import annotations

import copy
import struct
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..ids import hex24, hex32, parse_form_id
from . import cells as _cells
from . import field_edit as _field_edit
from . import new_records as _new_records
from . import records as _records
from .errors import EditingError
from .paths import EDIT_LOCK, resolve_target_path
from .plugins import OFFICIAL_MASTERS, PLUGIN_SUFFIXES
from .service import (
    append_plan_step,
    apply_plan,
    create_plan,
    load_pending_plan,
    update_plan,
)
from .store import read_draft

CELL_SIGNATURE = b"CELL"
TOP_GROUP_TYPE = 0
INTERIOR_BLOCK_GROUP_TYPE = 2
INTERIOR_SUBBLOCK_GROUP_TYPE = 3
CELL_CHILDREN_GROUP_TYPE = 6
PERSISTENT_CHILDREN_GROUP_TYPE = 8
TEMPORARY_CHILDREN_GROUP_TYPE = 9
VISIBLE_DISTANT_CHILDREN_GROUP_TYPE = 10
GROUP_REST = b"\x00" * 8
COMPRESSED_FLAG = _records.COMPRESSED_FLAG
INTERIOR_FLAG = 0x0001
PERSISTENT_FLAG = 0x000400
DEFAULT_FORM_VERSION = _new_records.DEFAULT_FORM_VERSION

SUPPORTED_REFERENCE_SIGNATURES = frozenset(
    {
        "REFR",
        "ACHR",
        "PARW",
        "PBAR",
        "PBEA",
        "PCON",
        "PFLA",
        "PGRE",
        "PHZD",
        "PMIS",
    }
)

PLACED_FORMID_LAYOUTS: dict[bytes, tuple[int, ...]] = {
    b"NAME": (0,),
    b"XOWN": (0,),
    b"XESP": (0,),
    b"XTEL": (0,),
    b"XLKR": (0, 4),
    b"XLOC": (4,),
    b"XEMI": (0,),
    b"XMBR": (0,),
    b"XEZN": (0,),
    b"XLRT": (0,),
    b"XLCN": (0,),
    b"XLIB": (0,),
    b"XNDP": (0,),
}

CELL_FORMID_LAYOUTS: dict[bytes, tuple[int, ...]] = {
    b"LTMP": (0,),
    b"XLCN": (0,),
    b"XCWT": (0,),
    b"XCIM": (0,),
    b"XOWN": (0,),
    b"XEZN": (0,),
    b"XCMO": (0,),
    b"XCAS": (0,),
    b"XCCM": (0,),
    b"XILL": (0,),
}

PLACED_SAFE_SUBRECORDS = frozenset(
    {
        b"EDID",
        b"DATA",
        b"XSCL",
        b"XPRM",
        b"XMBO",
        b"XMBP",
        b"XRDO",
        b"XRDS",
        b"XLOD",
        b"XRGB",
        b"XSED",
        b"XLIG",
        b"XRGD",
        b"XLCM",
    }
)

CELL_SAFE_SUBRECORDS = frozenset(
    {
        b"EDID",
        b"FULL",
        b"DATA",
        b"XCLL",
        b"XCLW",
    }
)

PLACED_FORMID_ROLES = {
    (b"NAME", 0): "base",
    (b"XOWN", 0): "owner",
    (b"XESP", 0): "enableParent",
    (b"XTEL", 0): "teleportDestination",
    (b"XLKR", 0): "keyword",
    (b"XLKR", 4): "linkedReference",
    (b"XLOC", 4): "lockKey",
    (b"XEMI", 0): "emittance",
    (b"XMBR", 0): "multiBoundReference",
    (b"XEZN", 0): "encounterZone",
    (b"XLRT", 0): "locationRefType",
    (b"XLCN", 0): "location",
    (b"XLIB", 0): "leveledItemBase",
    (b"XNDP", 0): "navmeshDoorLink",
}

CELL_FORMID_ROLES = {
    (b"LTMP", 0): "lightingTemplate",
    (b"XLCN", 0): "location",
    (b"XCWT", 0): "water",
    (b"XCIM", 0): "imageSpace",
    (b"XOWN", 0): "owner",
    (b"XEZN", 0): "encounterZone",
    (b"XCMO", 0): "musicType",
    (b"XCAS", 0): "acousticSpace",
    (b"XCCM", 0): "climate",
    (b"XILL", 0): "illumination",
}

GROUP_NAMES = {
    INTERIOR_BLOCK_GROUP_TYPE: "interior_block",
    INTERIOR_SUBBLOCK_GROUP_TYPE: "interior_subblock",
    CELL_CHILDREN_GROUP_TYPE: "cell_children",
    PERSISTENT_CHILDREN_GROUP_TYPE: "persistent_children",
    TEMPORARY_CHILDREN_GROUP_TYPE: "temporary_children",
    VISIBLE_DISTANT_CHILDREN_GROUP_TYPE: "visible_distant_children",
}


class CellCloneError(EditingError):
    """Structured error for cell cloning and validation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_cell_clone",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


def _error(message: str, code: str = "invalid_cell_clone", **details: Any) -> CellCloneError:
    return CellCloneError(message, code=code, **details)


@dataclass
class _Candidate:
    record: _records.RawRecord
    group_type: int
    subrecords: list[tuple[bytes, bytes]]
    schema_decoded: bool
    occurrences: list[tuple[bytes, int, int]]
    editor_id: str | None
    new_raw_form_id: int = 0
    new_record: _records.RawRecord | None = None
    links: list[dict[str, Any]] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)


def _signature_text(signature: bytes) -> str:
    return signature.decode("ascii", "replace").upper()


def _group_name(group_type: int) -> str:
    return GROUP_NAMES.get(group_type, f"group_{group_type}")


def _editor_id_from_subrecords(subrecords: list[tuple[bytes, bytes]]) -> str | None:
    for signature, payload in subrecords:
        if signature == b"EDID":
            text = payload.rstrip(b"\x00").decode("utf-8", "replace")
            return text or None
    return None


def _data_flags(subrecords: list[tuple[bytes, bytes]]) -> int:
    for signature, payload in subrecords:
        if signature == b"DATA" and len(payload) >= 2:
            return int(struct.unpack_from("<H", payload, 0)[0])
    return 0


def _normalize_signature_set(value: Any, label: str) -> frozenset[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        parts = [item.strip() for item in value.split(",") if item.strip()]
    elif isinstance(value, (list, tuple, set, frozenset)):
        parts = list(value)
    else:
        raise _error(
            f"{label} must be a list of four-character record signatures.",
            "invalid_signature_filter",
            field=label,
        )
    normalized: set[str] = set()
    for index, item in enumerate(parts):
        if not isinstance(item, str) or len(item.strip()) != 4:
            raise _error(
                f"{label} item {index} must be a four-character record signature.",
                "invalid_signature",
                field=label,
                index=index,
                value=item,
            )
        text = item.strip().upper()
        try:
            text.encode("ascii")
        except UnicodeEncodeError as exc:
            raise _error(
                f"{label} item {index} must contain ASCII characters only.",
                "invalid_signature",
                field=label,
                index=index,
                value=item,
            ) from exc
        normalized.add(text)
    return frozenset(normalized)


def _formid_offsets(
    subrecords: list[tuple[bytes, bytes]],
    layouts: dict[bytes, tuple[int, ...]],
) -> list[tuple[bytes, int, int]]:
    occurrences: list[tuple[bytes, int, int]] = []
    for signature, payload in subrecords:
        offsets = layouts.get(signature)
        if not offsets:
            continue
        for offset in offsets:
            if offset + 4 <= len(payload):
                raw = int.from_bytes(payload[offset : offset + 4], "little")
                occurrences.append((signature, offset, raw))
    return occurrences


def _validate_formids(
    subrecords: list[tuple[bytes, bytes]],
    schema_values: list[int] | None,
    *,
    layouts: dict[bytes, tuple[int, ...]],
    safe_subrecords: frozenset[bytes],
) -> tuple[bool, list[tuple[bytes, int, int]], dict[str, Any]]:
    occurrences = _formid_offsets(subrecords, layouts)
    if schema_values is None:
        unknown = sorted(
            {
                _signature_text(signature)
                for signature, _payload in subrecords
                if signature not in layouts and signature not in safe_subrecords
            }
        )
        if unknown:
            return (
                False,
                occurrences,
                {
                    "reason": "unsupported_subrecord",
                    "subrecords": unknown,
                    "schemaDecoded": False,
                },
            )
        return True, occurrences, {"schemaDecoded": False}
    old_values = [raw for _signature, _offset, raw in occurrences]
    schema_counter = Counter(int(value) & 0xFFFFFFFF for value in schema_values)
    offset_counter = Counter(old_values)
    if schema_counter != offset_counter:
        missing = schema_counter - offset_counter
        extra = offset_counter - schema_counter
        return (
            False,
            occurrences,
            {
                "reason": "unsupported_formid_layout",
                "schemaDecoded": True,
                "unresolvedFormIds": [
                    hex32(value) for value in missing.elements()
                ],
                "unexpectedOffsetFormIds": [
                    hex32(value) for value in extra.elements()
                ],
            },
        )
    return True, occurrences, {"schemaDecoded": True}


def _origin_for_source_slot(
    raw: int,
    *,
    source_masters: list[str],
    source_name: str,
) -> str | None:
    high = (raw >> 24) & 0xFF
    if high < len(source_masters):
        return source_masters[high]
    if high == len(source_masters):
        return source_name
    return None


def _find_source_record_by(
    plugin: _records.ParsedPlugin,
    source_name: str,
    ref: Any,
) -> _records.RawRecord:
    try:
        record = _new_records._find_template_record(plugin, source_name, ref)
    except _new_records.RecordCreateError as exc:
        code = (
            "ambiguous_source_cell"
            if exc.code == "ambiguous_template"
            else "source_cell_not_found"
        )
        raise _error(
            exc.message,
            code,
            sourcePlugin=source_name,
            source=ref,
        ) from exc
    return record


def _find_source_record_by_object_id(
    plugin: _records.ParsedPlugin,
    source_name: str,
    object_id: int,
) -> _records.RawRecord | None:
    local_matches: list[_records.RawRecord] = []
    all_matches: list[_records.RawRecord] = []
    for record in _records._iter_records(plugin.children):
        if (record.form_id & 0xFFFFFF) != (object_id & 0xFFFFFF):
            continue
        all_matches.append(record)
        origin, _object = _records._record_origin(
            record.form_id, plugin.masters, source_name
        )
        if origin.casefold() == source_name.casefold():
            local_matches.append(record)
    matches = [
        record for record in local_matches if record.signature == CELL_SIGNATURE
    ] or local_matches
    if not matches:
        matches = [record for record in all_matches if record.signature == CELL_SIGNATURE] or all_matches
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise _error(
            f"Source object 0x{object_id:06X} matches more than one record in {source_name}.",
            "ambiguous_source_cell",
            sourcePlugin=source_name,
            sourceFormId=hex24(object_id),
        )
    return None


def _load_source_plugin(
    plugin_ref: Any,
    *,
    workspace: str | Path | None,
) -> tuple[Path, bytes, _records.ParsedPlugin]:
    text = str(plugin_ref).strip()
    try:
        path = _records._resolve_source_plugin(text, workspace=workspace)
        data = path.read_bytes()
        parsed = _records.parse_plugin_bytes(data, name=path.name)
    except EditingError as exc:
        raise _error(
            f"Could not open source plugin {text!r}: {exc.message}",
            "source_plugin_not_found",
            sourcePlugin=text,
        ) from exc
    return path, data, parsed


def _resolve_source_cell(
    source: Any,
    source_plugin: Any,
    *,
    target_name: str,
    workspace: str | Path | None,
    lookup_record: Callable[[Any], Any] | None,
) -> tuple[Path, bytes, _records.ParsedPlugin, _records.RawRecord]:
    if source is None or isinstance(source, bool):
        raise _error(
            "source must be a CELL EditorID, FormID, or Plugin.esp:FormID string.",
            "invalid_source",
        )
    plugin_ref, ref = _new_records._parse_template_spec(source, source_plugin)
    path: Path | None = None
    data: bytes = b""
    parsed: _records.ParsedPlugin | None = None
    record: _records.RawRecord | None = None
    if plugin_ref is not None and str(plugin_ref).strip():
        path, data, parsed = _load_source_plugin(plugin_ref, workspace=workspace)
        record = _find_source_record_by(parsed, path.name, ref)
    else:
        lookup_result: Any = None
        if lookup_record is not None:
            try:
                lookup_result = lookup_record(ref)
            except Exception:
                lookup_result = None
        origin: str | None = None
        object_id: Any = None
        if isinstance(lookup_result, dict):
            row = (
                lookup_result.get("record")
                if isinstance(lookup_result.get("record"), dict)
                else lookup_result
            )
            origin = row.get("origin", lookup_result.get("origin"))
            object_id = row.get(
                "object_id",
                row.get("objectId", lookup_result.get("object_id", lookup_result.get("objectId"))),
            )
        if origin is None and isinstance(ref, str) and ":" in ref and not ref.lower().startswith("formid:"):
            left, right = ref.split(":", 1)
            if left.strip():
                origin = left.strip()
                ref = right.strip()
        if origin is not None and object_id is not None:
            try:
                object_int = int(str(object_id), 0)
            except (TypeError, ValueError):
                try:
                    object_int = int(str(object_id), 16)
                except (TypeError, ValueError):
                    object_int = None
            if object_int is not None:
                if str(origin).casefold() == target_name.casefold():
                    # The target plugin can be a source when it already exists on disk.
                    source_ref: Any = origin
                else:
                    source_ref = origin
                path, data, parsed = _load_source_plugin(source_ref, workspace=workspace)
                record = _find_source_record_by_object_id(
                    parsed, path.name, object_int
                )
        if record is None:
            numeric = parse_form_id(ref)
            if numeric is None:
                raise _error(
                    f"Source cell {source!r} was not found. Pass source_plugin or a "
                    "Plugin.esp:FormID source value.",
                    "source_cell_not_found",
                    source=source,
                )
            raise _error(
                f"Source cell FormID {hex32(numeric)} requires a source plugin. Pass "
                "source_plugin or a Plugin.esp:FormID source value.",
                "source_cell_not_found",
                source=source,
            )
    assert path is not None and parsed is not None and record is not None
    if record.signature != CELL_SIGNATURE:
        raise _error(
            f"Source record {_signature_text(record.signature)} {hex32(record.form_id)} "
            "is not a CELL record.",
            "source_not_cell",
            sourceSignature=_signature_text(record.signature),
            sourceFormId=hex32(record.form_id),
        )
    return path, data, parsed, record


def _find_cell_context(
    plugin: _records.ParsedPlugin,
    cell_raw_form_id: int,
) -> tuple[
    _records.RawRecord,
    list[_records.RawGroup],
    list[_records.RawRecord | _records.RawGroup],
    int,
    _records.RawGroup | None,
]:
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
            elif child.form_id == cell_raw_form_id and child.signature == CELL_SIGNATURE:
                return child, path, children, index
        return None

    found = walk(plugin.children, [])
    if found is None:
        raise _error(
            f"Source CELL {hex32(cell_raw_form_id)} was not found in the source plugin.",
            "source_cell_not_found",
            sourceFormId=hex32(cell_raw_form_id),
        )
    record, ancestors, parent_children, record_index = found
    label = struct.pack("<I", cell_raw_form_id)

    def find_children_group(
        children: list[_records.RawRecord | _records.RawGroup],
    ) -> _records.RawGroup | None:
        for child in children:
            if (
                isinstance(child, _records.RawGroup)
                and child.group_type == CELL_CHILDREN_GROUP_TYPE
                and child.label == label
            ):
                return child
        return None

    children_group = find_children_group(parent_children[record_index + 1 :])
    if children_group is None:
        children_group = find_children_group(parent_children)

    def walk_groups(
        children: list[_records.RawRecord | _records.RawGroup],
    ) -> _records.RawGroup | None:
        for child in children:
            if not isinstance(child, _records.RawGroup):
                continue
            candidate = find_children_group([child])
            if candidate is not None and candidate.group_type == CELL_CHILDREN_GROUP_TYPE:
                return candidate
            nested = walk_groups(child.children)
            if nested is not None:
                return nested
        return None

    if children_group is None:
        children_group = walk_groups(plugin.children)
    return record, ancestors, parent_children, record_index, children_group


def _source_block_labels(
    ancestors: list[_records.RawGroup],
) -> tuple[int, int]:
    block = 0
    subblock = 0
    for group in ancestors:
        if group.group_type == INTERIOR_BLOCK_GROUP_TYPE and len(group.label) == 4:
            block = int.from_bytes(group.label, "little")
        elif group.group_type == INTERIOR_SUBBLOCK_GROUP_TYPE and len(group.label) == 4:
            subblock = int.from_bytes(group.label, "little")
    return block, subblock


def _header_tail_with_version(source_tail: bytes, form_version: int) -> bytes:
    if len(source_tail) >= 8:
        updated = bytearray(source_tail)
        struct.pack_into("<H", updated, 4, form_version)
        return bytes(updated)
    if len(source_tail) >= 6:
        updated = bytearray(source_tail)
        struct.pack_into("<H", updated, 4, form_version)
        return bytes(updated).ljust(8, b"\x00")
    return _new_records._header_tail(form_version)


def _record_form_version(record: _records.RawRecord) -> int:
    if len(record.header_tail) >= 6:
        return int(struct.unpack_from("<H", record.header_tail, 4)[0])
    return DEFAULT_FORM_VERSION


def _raw_target_info(
    raw: int,
    final_masters: list[str],
    target_name: str,
) -> dict[str, Any]:
    if raw == 0:
        return {
            "rawFormId": 0,
            "formId": hex32(0),
            "objectId": hex24(0),
            "origin": None,
            "null": True,
        }
    high = (raw >> 24) & 0xFF
    object_id = raw & 0xFFFFFF
    if high < len(final_masters):
        origin = final_masters[high]
    elif high == len(final_masters):
        origin = target_name
    else:
        origin = None
    return {
        "rawFormId": raw,
        "formId": hex32(raw),
        "objectId": hex24(object_id),
        "origin": origin,
        "null": False,
    }


def _make_formid_mapper(
    *,
    clone_map: dict[int, dict[str, Any]],
    source_masters: list[str],
    source_name: str,
    final_masters: list[str],
    target_name: str,
) -> Callable[[int], dict[str, Any]]:
    def map_value(raw: int) -> dict[str, Any]:
        raw = int(raw) & 0xFFFFFFFF
        if raw == 0:
            return {
                "rawFormId": 0,
                "formId": hex32(0),
                "objectId": hex24(0),
                "origin": None,
                "resolution": "null",
                "changed": False,
                "targetSignature": None,
                "targetEditorId": None,
            }
        mapped = clone_map.get(raw)
        if mapped is not None:
            return {
                "rawFormId": mapped["rawFormId"],
                "formId": hex32(mapped["rawFormId"]),
                "objectId": hex24(mapped["rawFormId"] & 0xFFFFFF),
                "origin": target_name,
                "resolution": "remapped_internal",
                "changed": mapped["rawFormId"] != raw,
                "targetSignature": mapped.get("signature"),
                "targetEditorId": mapped.get("editorId"),
            }
        origin = _origin_for_source_slot(
            raw, source_masters=source_masters, source_name=source_name
        )
        if origin is None:
            return {
                "rawFormId": raw,
                "formId": hex32(raw),
                "objectId": hex24(raw & 0xFFFFFF),
                "origin": None,
                "resolution": "unresolved",
                "changed": False,
                "targetSignature": None,
                "targetEditorId": None,
            }
        if origin.casefold() == target_name.casefold():
            new_raw = ((len(final_masters) & 0xFF) << 24) | (raw & 0xFFFFFF)
            return {
                "rawFormId": new_raw,
                "formId": hex32(new_raw),
                "objectId": hex24(new_raw & 0xFFFFFF),
                "origin": target_name,
                "resolution": "preserved_target_local",
                "changed": new_raw != raw,
                "targetSignature": None,
                "targetEditorId": None,
            }
        slot = _records._master_index(final_masters, origin)
        if slot is None:
            return {
                "rawFormId": raw,
                "formId": hex32(raw),
                "objectId": hex24(raw & 0xFFFFFF),
                "origin": origin,
                "resolution": "unresolved_missing_master",
                "changed": False,
                "targetSignature": None,
                "targetEditorId": None,
            }
        new_raw = ((slot & 0xFF) << 24) | (raw & 0xFFFFFF)
        return {
            "rawFormId": new_raw,
            "formId": hex32(new_raw),
            "objectId": hex24(new_raw & 0xFFFFFF),
            "origin": origin,
            "resolution": "preserved_external",
            "changed": new_raw != raw,
            "targetSignature": None,
            "targetEditorId": None,
        }

    return map_value


def _remap_subrecords(
    subrecords: list[tuple[bytes, bytes]],
    *,
    layouts: dict[bytes, tuple[int, ...]],
    roles: dict[tuple[bytes, int], str],
    map_value: Callable[[int], dict[str, Any]],
    record_old_raw: int,
    record_signature: str,
    record_editor_id: str | None,
) -> tuple[list[tuple[bytes, bytes]], list[dict[str, Any]]]:
    links: list[dict[str, Any]] = []
    result: list[tuple[bytes, bytes]] = []
    for signature, payload in subrecords:
        offsets = layouts.get(signature)
        if not offsets:
            result.append((signature, payload))
            continue
        mutable: bytearray | None = None
        occurrence = 0
        for offset in offsets:
            if offset + 4 > len(payload):
                continue
            old_raw = int.from_bytes(payload[offset : offset + 4], "little")
            info = map_value(old_raw)
            if info["resolution"].startswith("unresolved"):
                raise _error(
                    f"Reference in {record_signature} {hex32(record_old_raw)} "
                    f"subrecord {_signature_text(signature)} at offset {offset} "
                    f"could not be resolved: {hex32(old_raw)}.",
                    "unresolved_reference",
                    signature=record_signature,
                    formId=hex32(record_old_raw),
                    subrecord=_signature_text(signature),
                    offset=offset,
                    referencedFormId=hex32(old_raw),
                    reason=info["resolution"],
                )
            new_raw = int(info["rawFormId"])
            links.append(
                {
                    "recordSignature": record_signature,
                    "recordSourceFormId": hex32(record_old_raw),
                    "recordEditorId": record_editor_id,
                    "subrecord": _signature_text(signature),
                    "role": roles.get((signature, offset)),
                    "offset": offset,
                    "occurrence": occurrence,
                    "fromFormId": hex32(old_raw),
                    "fromRawFormId": old_raw,
                    "toFormId": hex32(new_raw),
                    "toRawFormId": new_raw,
                    "targetObjectId": hex24(new_raw & 0xFFFFFF),
                    "origin": info.get("origin"),
                    "resolution": info["resolution"],
                    "changed": bool(info["changed"]),
                    "targetSignature": info.get("targetSignature"),
                    "targetEditorId": info.get("targetEditorId"),
                }
            )
            if new_raw != old_raw:
                if mutable is None:
                    mutable = bytearray(payload)
                struct.pack_into("<I", mutable, offset, new_raw)
            occurrence += 1
        result.append((signature, bytes(mutable) if mutable is not None else payload))
    return result, links


def _group_info(
    group_type: int,
    label_form_id: int,
    rest: bytes,
    count: int,
    record_ids: list[int],
) -> dict[str, Any]:
    label = struct.pack("<I", label_form_id)
    return {
        "id": _group_name(group_type),
        "groupType": group_type,
        "type": group_type,
        "labelFormId": hex32(label_form_id),
        "rawLabelFormId": label_form_id,
        "labelHex": label.hex(),
        "labelBytes": list(label),
        "restHex": rest.hex(),
        "count": count,
        "recordCount": count,
        "empty": count == 0,
        "records": [hex32(item) for item in record_ids],
    }


def _extract_data_transform(
    subrecords: list[tuple[bytes, bytes]],
) -> tuple[dict[str, float] | None, dict[str, float] | None, float | None, bytes | None]:
    data_payload: bytes | None = None
    scale_value: float | None = None
    for signature, payload in subrecords:
        if signature == b"DATA" and len(payload) >= 24:
            data_payload = payload
        elif signature == b"XSCL" and len(payload) >= 4:
            scale_value = float(struct.unpack_from("<f", payload, 0)[0])
    if data_payload is not None:
        values = struct.unpack_from("<6f", data_payload, 0)
        position = {"x": values[0], "y": values[1], "z": values[2]}
        rotation = {"x": values[3], "y": values[4], "z": values[5]}
    else:
        position = None
        rotation = None
    return position, rotation, scale_value, data_payload


def _raw_subrecords_equal(
    record: _records.RawRecord,
    expected: list[tuple[bytes, bytes]],
) -> bool:
    return _records._record_subrecords(record) == expected


def _verify_clone_draft(
    draft: bytes,
    *,
    target_name: str,
    final_masters: list[str],
    new_cell_raw: int,
    expected_cell: _records.RawRecord,
    expected_cell_subrecords: list[tuple[bytes, bytes]],
    expected_cell_flags: int,
    expected_editor_id: str | None,
    expected_flags_data: int,
    block: int,
    subblock: int,
    candidates: list[_Candidate],
    included_group_types: list[int],
    expected_group_rest: dict[int, bytes],
    expected_ref_links: int,
) -> dict[str, Any]:
    try:
        parsed = _records.parse_plugin_bytes(draft, name=target_name)
    except EditingError as exc:
        raise _error(
            f"Staged clone draft could not be reopened: {exc.message}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    found = _cells._find_record_with_path(parsed, new_cell_raw)
    if found is None:
        raise _error(
            "Staged draft is missing the cloned CELL record.",
            "draft_verification_failed",
            formId=hex32(new_cell_raw),
        )
    cell_record, ancestors, parent_children, record_index = found
    if len(ancestors) < 3:
        raise _error(
            "Cloned interior CELL is not nested in interior block and sub-block groups.",
            "draft_verification_failed",
            formId=hex32(new_cell_raw),
        )
    top, block_group, subblock_group = ancestors[-3:]
    if (
        top.group_type != TOP_GROUP_TYPE
        or top.label != CELL_SIGNATURE
        or block_group.group_type != INTERIOR_BLOCK_GROUP_TYPE
        or block_group.label != struct.pack("<I", block)
        or subblock_group.group_type != INTERIOR_SUBBLOCK_GROUP_TYPE
        or subblock_group.label != struct.pack("<I", subblock)
    ):
        raise _error(
            "Cloned interior CELL group hierarchy does not match the requested block.",
            "draft_verification_failed",
            formId=hex32(new_cell_raw),
        )
    label = struct.pack("<I", new_cell_raw)
    children_group = next(
        (
            child
            for child in parent_children[record_index + 1 :]
            if isinstance(child, _records.RawGroup)
            and child.group_type == CELL_CHILDREN_GROUP_TYPE
            and child.label == label
        ),
        None,
    )
    if children_group is None:
        raise _error(
            "Cloned CELL is missing its type 6 cell children group.",
            "draft_verification_failed",
            formId=hex32(new_cell_raw),
        )
    groups_by_type: dict[int, _records.RawGroup] = {}
    for child in children_group.children:
        if not isinstance(child, _records.RawGroup) or child.label != label:
            raise _error(
                "Cloned CELL children group contains an unexpected child.",
                "draft_verification_failed",
                formId=hex32(new_cell_raw),
            )
        if child.group_type in groups_by_type:
            raise _error(
                "Cloned CELL children group contains duplicate child groups.",
                "draft_verification_failed",
                formId=hex32(new_cell_raw),
                groupType=child.group_type,
            )
        groups_by_type[child.group_type] = child
    if set(groups_by_type) != set(included_group_types):
        raise _error(
            "Cloned CELL children group has unexpected child group types.",
            "draft_verification_failed",
            formId=hex32(new_cell_raw),
            expectedGroupTypes=included_group_types,
            actualGroupTypes=sorted(groups_by_type),
        )
    if [child.group_type for child in children_group.children] != included_group_types:
        raise _error(
            "Cloned CELL child groups are not in canonical order.",
            "draft_verification_failed",
            formId=hex32(new_cell_raw),
        )
    expected_by_group: dict[int, list[_Candidate]] = {
        group_type: [item for item in candidates if item.group_type == group_type]
        for group_type in included_group_types
    }
    actual_ref_count = 0
    for group_type in included_group_types:
        group = groups_by_type[group_type]
        if group.rest != expected_group_rest.get(group_type, GROUP_REST):
            raise _error(
                "Cloned CELL child group rest bytes changed.",
                "draft_verification_failed",
                formId=hex32(new_cell_raw),
                groupType=group_type,
            )
        expected_members = expected_by_group[group_type]
        if len(group.children) != len(expected_members):
            raise _error(
                "Cloned CELL child group has an unexpected reference count.",
                "draft_verification_failed",
                formId=hex32(new_cell_raw),
                groupType=group_type,
                expectedCount=len(expected_members),
                actualCount=len(group.children),
            )
        for child, expected_candidate in zip(group.children, expected_members):
            if not isinstance(child, _records.RawRecord):
                raise _error(
                    "Cloned CELL child group contains an unexpected nested group.",
                    "draft_verification_failed",
                    formId=hex32(new_cell_raw),
                    groupType=group_type,
                )
            expected_record = expected_candidate.new_record
            assert expected_record is not None
            if child.to_bytes() != expected_record.to_bytes():
                raise _error(
                    "Cloned reference bytes changed in the staged draft.",
                    "draft_verification_failed",
                    formId=hex32(expected_candidate.new_raw_form_id),
                    sourceFormId=hex32(expected_candidate.record.form_id),
                )
            actual_ref_count += 1
    if cell_record.to_bytes() != expected_cell.to_bytes():
        raise _error(
            "Cloned CELL bytes changed in the staged draft.",
            "draft_verification_failed",
            formId=hex32(new_cell_raw),
        )
    if actual_ref_count != len(candidates):
        raise _error(
            "Cloned reference count does not match the staged plan.",
            "draft_verification_failed",
            formId=hex32(new_cell_raw),
            expectedCount=len(candidates),
            actualCount=actual_ref_count,
        )

    try:
        import bethkit as bk

        with bk.Plugin.from_bytes(draft, bk.Game.SKYRIM_SE, name=target_name) as plugin:
            actual_masters = [str(item) for item in (plugin.masters or [])]
            if [item.casefold() for item in actual_masters] != [
                item.casefold() for item in final_masters
            ]:
                raise _error(
                    "bethkit reopened the staged clone with unexpected masters.",
                    "draft_verification_failed",
                    expectedMasters=final_masters,
                    actualMasters=actual_masters,
                )
            reopened_cell = plugin.find_record(new_cell_raw)
            if reopened_cell is None or bytes(reopened_cell.signature) != CELL_SIGNATURE:
                raise _error(
                    "bethkit could not reopen the cloned CELL record.",
                    "draft_verification_failed",
                    formId=hex32(new_cell_raw),
                )
            if int(reopened_cell.flags) != expected_cell_flags:
                raise _error(
                    "bethkit reopened the cloned CELL with unexpected record flags.",
                    "draft_verification_failed",
                    formId=hex32(new_cell_raw),
                )
            cell_subrecords = [
                (
                    bytes(reopened_cell.subrecord_at(index).signature),
                    bytes(reopened_cell.subrecord_at(index).raw_bytes),
                )
                for index in range(reopened_cell.subrecord_count())
            ]
            if cell_subrecords != expected_cell_subrecords:
                raise _error(
                    "bethkit reopened the cloned CELL with unexpected subrecords.",
                    "draft_verification_failed",
                    formId=hex32(new_cell_raw),
                )
            catalog = bk.SchemaCatalog.embedded()
            package = catalog.package(bk.Game.SKYRIM_SE)
            context = bk.SemanticContext(package)
            try:
                snapshot = context.snapshot(reopened_cell, localized=plugin.is_localized)
                values = _cells._snapshot_values(snapshot)
                if _cells._lookup_suffix(values, ":Flags/payload") != expected_flags_data:
                    raise _error(
                        "bethkit schema decode reported unexpected cloned CELL flags.",
                        "draft_verification_failed",
                        formId=hex32(new_cell_raw),
                    )
                if expected_editor_id is not None and (
                    _cells._lookup_suffix(values, ":Editor ID/payload")
                    != expected_editor_id
                ):
                    raise _error(
                        "bethkit schema decode reported an unexpected cloned CELL Editor ID.",
                        "draft_verification_failed",
                        formId=hex32(new_cell_raw),
                    )
            finally:
                context.close()
                package.close()
                catalog.close()

            for candidate in candidates:
                expected_record = candidate.new_record
                assert expected_record is not None
                reopened = plugin.find_record(candidate.new_raw_form_id)
                if reopened is None or bytes(reopened.signature) != expected_record.signature:
                    raise _error(
                        "bethkit could not reopen a cloned reference.",
                        "draft_verification_failed",
                        formId=hex32(candidate.new_raw_form_id),
                        sourceFormId=hex32(candidate.record.form_id),
                    )
                if int(reopened.flags) != expected_record.flags:
                    raise _error(
                        "bethkit reopened a cloned reference with unexpected flags.",
                        "draft_verification_failed",
                        formId=hex32(candidate.new_raw_form_id),
                        expectedFlags=expected_record.flags,
                        actualFlags=int(reopened.flags),
                    )
                reopened_subrecords = [
                    (
                        bytes(reopened.subrecord_at(index).signature),
                        bytes(reopened.subrecord_at(index).raw_bytes),
                    )
                    for index in range(reopened.subrecord_count())
                ]
                if reopened_subrecords != _records._record_subrecords(expected_record):
                    raise _error(
                        "bethkit reopened a cloned reference with unexpected raw bytes.",
                        "draft_verification_failed",
                        formId=hex32(candidate.new_raw_form_id),
                    )
                if candidate.record.signature in (b"REFR", b"ACHR"):
                    info = candidate.info
                    _verify_reference_snapshot(
                        bk,
                        plugin,
                        reopened,
                        info,
                        candidate,
                    )
    except EditingError:
        raise
    except Exception as exc:
        raise _error(
            f"bethkit could not reopen the staged clone draft: {type(exc).__name__}: {exc}",
            "draft_verification_failed",
            formId=hex32(new_cell_raw),
        ) from exc

    return {
        "reopenedWith": "bethkit",
        "recordFound": True,
        "cellFieldsVerified": True,
        "groupHierarchyVerified": True,
        "cellChildrenVerified": True,
        "childrenGroupsVerified": True,
        "referenceCount": actual_ref_count,
        "referenceCountVerified": True,
        "referencesVerified": True,
        "baseVerified": True,
        "positionVerified": True,
        "rotationVerified": True,
        "scaleVerified": True,
        "flagsVerified": True,
        "persistentFlagsVerified": True,
        "remappedLinkCount": expected_ref_links,
        "remappedLinksVerified": True,
    }


def _verify_reference_snapshot(
    bk: Any,
    plugin: Any,
    reopened: Any,
    info: dict[str, Any],
    candidate: _Candidate,
) -> None:
    catalog = bk.SchemaCatalog.embedded()
    package = catalog.package(bk.Game.SKYRIM_SE)
    context = bk.SemanticContext(package)
    try:
        snapshot = context.snapshot(reopened, localized=plugin.is_localized)
        values = _cells._snapshot_values(snapshot)
        base = info.get("base")
        if base is not None and _cells._lookup_suffix(values, ":Base/payload") != base.get("rawFormId"):
            raise _error(
                "bethkit schema decode reported an unexpected cloned base object.",
                "draft_verification_failed",
                formId=hex32(candidate.new_raw_form_id),
            )
        scale = info.get("scale")
        if scale is not None:
            decoded_scale = _cells._lookup_suffix(values, ":Scale/payload")
            try:
                if decoded_scale is None or abs(float(decoded_scale) - float(scale)) > 1e-3 + 1e-4 * abs(float(scale)):
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise _error(
                    "bethkit schema decode reported an unexpected cloned scale.",
                    "draft_verification_failed",
                    formId=hex32(candidate.new_raw_form_id),
                ) from exc
        position = info.get("position")
        if position is not None:
            for axis, suffix in (
                ("x", ":Position/Rotation/payload/0:Position/0:X"),
                ("y", ":Position/Rotation/payload/0:Position/1:Y"),
                ("z", ":Position/Rotation/payload/0:Position/2:Z"),
            ):
                decoded = _cells._lookup_suffix(values, suffix)
                expected = struct.unpack("<f", struct.pack("<f", float(position[axis])))[0]
                try:
                    if decoded is None or abs(float(decoded) - expected) > 1e-3 + 1e-4 * abs(expected):
                        raise ValueError
                except (TypeError, ValueError) as exc:
                    raise _error(
                        "bethkit schema decode reported an unexpected cloned position.",
                        "draft_verification_failed",
                        formId=hex32(candidate.new_raw_form_id),
                        axis=axis,
                    ) from exc
        rotation = info.get("rotation")
        if rotation is not None:
            import math

            for axis, suffix in (
                ("x", ":Position/Rotation/payload/1:Rotation/0:X"),
                ("y", ":Position/Rotation/payload/1:Rotation/1:Y"),
                ("z", ":Position/Rotation/payload/1:Rotation/2:Z"),
            ):
                decoded = _cells._lookup_suffix(values, suffix)
                raw = struct.unpack("<f", struct.pack("<f", float(rotation[axis])))[0]
                expected = math.degrees(raw)
                try:
                    if decoded is None:
                        raise ValueError
                    actual = float(decoded)
                    if not math.isfinite(actual):
                        raise ValueError
                    delta = (actual - expected + 180.0) % 360.0 - 180.0
                    tolerance = 1e-3 + 1e-4 * abs(expected)
                    if abs(delta) > tolerance:
                        raise ValueError
                except (TypeError, ValueError) as exc:
                    raise _error(
                        "bethkit schema decode reported an unexpected cloned rotation.",
                        "draft_verification_failed",
                        formId=hex32(candidate.new_raw_form_id),
                        axis=axis,
                    ) from exc
    finally:
        context.close()
        package.close()
        catalog.close()


def _allocate_object_id(
    used: set[int],
    *,
    light: bool,
    requested: Any,
    old_self: int,
    new_self: int,
    plugin_name: str,
) -> int:
    min_object = _new_records.LIGHT_OBJECT_MIN if light else _new_records.OBJECT_MIN
    max_object = _new_records.LIGHT_OBJECT_MAX if light else _new_records.OBJECT_MAX
    if requested is not None:
        if isinstance(requested, bool):
            raise _error("form_id must be a FormID string or integer.", "invalid_form_id")
        parsed_value: int | None
        if isinstance(requested, str):
            parsed_value = parse_form_id(requested)
        elif isinstance(requested, int):
            parsed_value = requested & 0xFFFFFFFF if requested >= 0 else None
        else:
            parsed_value = None
        if parsed_value is None:
            raise _error(
                f"Invalid form_id: {requested!r}. Use a hex string or a 32-bit integer.",
                "invalid_form_id",
            )
        high = (parsed_value >> 24) & 0xFF
        allowed_high = {0, old_self, new_self}
        if high not in allowed_high:
            raise _error(
                f"Requested FormID {hex32(parsed_value)} is not local to {plugin_name}.",
                "form_id_not_local",
                formId=hex32(parsed_value),
                plugin=plugin_name,
                selfSlot=new_self,
            )
        object_id = parsed_value & 0xFFFFFF
        if light and not (min_object <= object_id <= max_object):
            raise _error(
                f"Requested FormID {hex32(parsed_value)} is outside the light plugin "
                "local range 0x800-0xFFF.",
                "light_form_id_out_of_range",
                formId=hex32(parsed_value),
                plugin=plugin_name,
                minObjectId=hex24(min_object),
                maxObjectId=hex24(max_object),
            )
        if not light and not (min_object <= object_id <= max_object):
            raise _error(
                f"Requested FormID {hex32(parsed_value)} is outside the local range "
                "0x800-0xFFFFFF.",
                "form_id_reserved_range",
                formId=hex32(parsed_value),
                plugin=plugin_name,
                minObjectId=hex24(min_object),
            )
        if object_id in used:
            raise _error(
                f"FormID {hex32((new_self << 24) | object_id)} already exists in {plugin_name}.",
                "form_id_collision",
                formId=hex32((new_self << 24) | object_id),
                objectId=hex24(object_id),
                plugin=plugin_name,
            )
        used.add(object_id)
        return object_id
    for candidate in range(min_object, max_object + 1):
        if candidate not in used:
            used.add(candidate)
            return candidate
    raise _error(
        f"No free local FormID remains in {plugin_name} between "
        f"0x{min_object:06X} and 0x{max_object:06X}.",
        "form_id_space_exhausted",
        plugin=plugin_name,
        minObjectId=hex24(min_object),
        maxObjectId=hex24(max_object),
    )


def clone_cell(
    target: str | Path,
    source: Any = None,
    *,
    cell: Any = None,
    source_plugin: str | Path | None = None,
    editor_id: str | None = None,
    name: Any = None,
    flags: int | None = None,
    form_id: str | int | None = None,
    interior_block: int | None = None,
    interior_subblock: int | None = None,
    lighting: Any = None,
    lighting_template: Any = None,
    water_height: float | None = None,
    water: Any = None,
    location: Any = None,
    image_space: Any = None,
    include_signatures: Any = None,
    exclude_signatures: Any = None,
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
    """Clone an interior CELL with its children groups and placed references.

    The function creates a new interior CELL record in the target plugin. It
    copies the source CELL subrecords, the type 6 cell children group, the type
    8 persistent, type 9 temporary, and type 10 visible-distant child groups,
    and each supported placed reference. Each copied record gets a new local
    FormID. Internal FormID links to copied records are remapped. Required
    masters are added automatically. Light plugins keep their local FormID
    limit. Signature filters skip references with a report. Unsupported or
    unsafe records are skipped with a report. The default returns a pending
    plan preview and does not write the target. apply=True applies the plan
    once after draft verification.
    """
    if source is None and cell is None:
        raise _error(
            "source is required as a CELL EditorID, FormID, or Plugin.esp:FormID string.",
            "invalid_source",
        )
    if source is not None and cell is not None and str(source) != str(cell):
        raise _error(
            "Pass source or cell, not both with different values.",
            "invalid_source",
        )
    source_value = source if source is not None else cell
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
    include_set = _normalize_signature_set(include_signatures, "include_signatures")
    exclude_set = _normalize_signature_set(exclude_signatures, "exclude_signatures") or frozenset()
    clean_symbol = _new_records._normalize_symbol(symbol)
    field_operations: list[dict[str, Any]] = []
    if fields:
        field_operations.extend(fields)
    if operations:
        field_operations.extend(operations)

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
        existing_plan: dict[str, Any] | None = None
        if plan_id is not None:
            existing_plan = load_pending_plan(
                plan_id, target_path=target_path, home=home, workspace=workspace
            )
            base_bytes = read_draft(existing_plan)
            prior_operations = copy.deepcopy(list(existing_plan.get("operations") or []))
            allocations = copy.deepcopy(list(existing_plan.get("formIdAllocations") or []))
            symbolic_refs = copy.deepcopy(list(existing_plan.get("symbolicReferences") or []))
            existing_metadata = copy.deepcopy(dict(existing_plan.get("metadata") or {}))
        else:
            base_bytes = target_path.read_bytes()
            prior_operations = []
            allocations = []
            symbolic_refs = []
            existing_metadata = {}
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
        base_count = _records._count_records(base_plugin.children)

        if clean_symbol is not None:
            for entry in symbolic_refs:
                if isinstance(entry, dict) and str(entry.get("symbol") or "").strip() == clean_symbol:
                    raise _error(
                        f"Symbol {clean_symbol} is already defined in this plan.",
                        "duplicate_symbol",
                        symbol=clean_symbol,
                    )

        source_path, source_bytes, source_plugin_parsed, source_cell = _resolve_source_cell(
            source_value,
            source_plugin,
            target_name=target_name,
            workspace=workspace,
            lookup_record=lookup_record,
        )
        source_name = source_path.name
        source_masters = list(source_plugin_parsed.masters)
        try:
            cell_subrecords = _records._record_subrecords(source_cell)
        except EditingError as exc:
            raise _error(
                f"Source CELL subrecords could not be read: {exc.message}",
                "invalid_source",
                sourceFormId=hex32(source_cell.form_id),
            ) from exc
        source_cell_flags = _data_flags(cell_subrecords)
        if not (source_cell_flags & INTERIOR_FLAG):
            raise _error(
                f"Source CELL {hex32(source_cell.form_id)} is not an interior CELL.",
                "source_not_interior",
                sourceFormId=hex32(source_cell.form_id),
                sourcePlugin=source_name,
                flags=source_cell_flags,
            )
        source_editor_id = _editor_id_from_subrecords(cell_subrecords)
        _source_cell, source_ancestors, _source_parent, _source_index, source_children_group = (
            _find_cell_context(source_plugin_parsed, source_cell.form_id)
        )
        default_block, default_subblock = _source_block_labels(source_ancestors)
        block = _cells._int_value(
            interior_block if interior_block is not None else default_block,
            "interior_block",
            0,
            0xFFFFFFFF,
            "invalid_grid",
        )
        subblock = _cells._int_value(
            interior_subblock if interior_subblock is not None else default_subblock,
            "interior_subblock",
            0,
            0xFFFFFFFF,
            "invalid_grid",
        )

        localized = bool(_new_records._plugin_flags(base_plugin) & _cells.LOCALIZED_FLAG)
        source_localized = bool(
            _new_records._plugin_flags(source_plugin_parsed) & _cells.LOCALIZED_FLAG
        )
        if editor_id is not None:
            clean_editor_id = _new_records._normalize_editor_id(editor_id)
        else:
            derived: str | None = None
            if isinstance(name, str):
                derived = _cells._derive_editor_id(name)
            if derived is None and source_editor_id:
                derived = f"{source_editor_id}_Clone"
            clean_editor_id = (
                _new_records._normalize_editor_id(derived) if derived else None
            )

        override_payloads: dict[bytes, bytes] = {}
        override_report: dict[str, Any] = {}
        if name is not None:
            full_payload = _cells._normalize_name(name, localized=localized)
            override_payloads[b"FULL"] = full_payload
            override_report["name"] = (
                name if isinstance(name, str) else int(name)
            )
        elif source_localized != localized and any(
            signature == b"FULL" for signature, _payload in cell_subrecords
        ):
            # FULL changes between a localized string table ID and raw text.
            # Drop a mismatched template name unless the caller supplies one.
            override_report["droppedFields"] = ["FULL"]
        if flags is not None:
            clean_flags = _cells._normalize_flags(flags, interior=True)
            override_payloads[b"DATA"] = struct.pack("<H", clean_flags)
            override_report["flags"] = clean_flags
        else:
            source_data = next(
                (payload for signature, payload in cell_subrecords if signature == b"DATA"),
                None,
            )
            if source_data is None or len(source_data) < 2:
                raise _error(
                    "Source interior CELL has no DATA flags subrecord.",
                    "invalid_source",
                    sourceFormId=hex32(source_cell.form_id),
                )
            override_payloads[b"DATA"] = struct.pack(
                "<H", _data_flags(cell_subrecords) | INTERIOR_FLAG
            )
        if lighting is not None:
            lighting_payload, lighting_report = _cells._normalize_lighting(lighting)
            assert lighting_payload is not None
            override_payloads[b"XCLL"] = lighting_payload
            override_report["lighting"] = lighting_report
        if water_height is not None:
            water_height_payload = _cells._f32(
                water_height, "water_height", "invalid_water_height"
            )
            override_payloads[b"XCLW"] = water_height_payload
            override_report["waterHeight"] = struct.unpack("<f", water_height_payload)[0]
        if record_flags is not None:
            clean_record_flags = _new_records._normalize_flags(
                record_flags, source_cell.flags & ~COMPRESSED_FLAG
            )
        else:
            clean_record_flags = source_cell.flags & ~COMPRESSED_FLAG
        source_form_version = _record_form_version(source_cell)
        clean_form_version = _new_records._normalize_form_version(
            form_version, source_form_version
        )

        override_ref_lookups: dict[str, dict[str, Any]] = {}
        for field_name, value in (
            ("lighting_template", lighting_template),
            ("water", water),
            ("location", location),
            ("image_space", image_space),
        ):
            if value is None:
                continue
            override_ref_lookups[field_name] = _cells._resolve_reference(
                value,
                field_name,
                target_name=target_name,
                base_plugin=base_plugin,
                symbolic_refs=symbolic_refs,
                lookup=lookup_record,
            )

        schema_map = _records._schema_formids_for_records(
            source_bytes,
            name=source_name,
            wanted={
                (source_cell.signature, source_cell.form_id),
                *(
                    (record.signature, record.form_id)
                    for group in (
                        source_children_group.children if source_children_group is not None else []
                    )
                    if isinstance(group, _records.RawGroup)
                    for record in group.children
                    if isinstance(record, _records.RawRecord)
                ),
            },
        )
        cell_schema_values = schema_map.get((source_cell.signature, source_cell.form_id))
        cell_ok, cell_occurrences, cell_validation = _validate_formids(
            cell_subrecords,
            cell_schema_values,
            layouts=CELL_FORMID_LAYOUTS,
            safe_subrecords=CELL_SAFE_SUBRECORDS,
        )
        if not cell_ok:
            raise _error(
                "Source CELL contains FormID fields that cannot be remapped safely.",
                "unsupported_cell_record",
                sourceFormId=hex32(source_cell.form_id),
                **cell_validation,
            )

        skipped: list[dict[str, Any]] = []
        unresolved: list[dict[str, Any]] = []
        candidates: list[_Candidate] = []
        source_group_rest: dict[int, bytes] = {}
        source_group_present: set[int] = set()
        skipped_source_ids: dict[int, dict[str, Any]] = {}
        seen_source_ids: set[int] = {source_cell.form_id}
        if source_children_group is None:
            skipped.append(
                {
                    "reason": "missing_cell_children_group",
                    "sourceFormId": hex32(source_cell.form_id),
                    "signature": "CELL",
                    "groupType": None,
                }
            )
        else:
            for child in source_children_group.children:
                if not isinstance(child, _records.RawGroup):
                    entry = {
                        "reason": "record_outside_child_group",
                        "sourceFormId": hex32(child.form_id),
                        "sourceRawFormId": child.form_id,
                        "signature": _signature_text(child.signature),
                        "editorId": None,
                        "groupType": None,
                    }
                    skipped.append(entry)
                    skipped_source_ids[child.form_id] = entry
                    continue
                if (
                    child.group_type
                    not in (
                        PERSISTENT_CHILDREN_GROUP_TYPE,
                        TEMPORARY_CHILDREN_GROUP_TYPE,
                        VISIBLE_DISTANT_CHILDREN_GROUP_TYPE,
                    )
                    or child.label != struct.pack("<I", source_cell.form_id)
                ):
                    skipped.append(
                        {
                            "reason": "unsupported_child_group",
                            "groupType": child.group_type,
                            "labelHex": child.label.hex(),
                            "recordCount": sum(
                                1
                                for item in child.children
                                if isinstance(item, _records.RawRecord)
                            ),
                        }
                    )
                    continue
                source_group_present.add(child.group_type)
                source_group_rest[child.group_type] = bytes(child.rest)
                for record in child.children:
                    if not isinstance(record, _records.RawRecord):
                        skipped.append(
                            {
                                "reason": "unsupported_nested_group",
                                "groupType": child.group_type,
                                "nestedGroupType": record.group_type,
                                "labelHex": record.label.hex(),
                            }
                        )
                        continue
                    signature_text = _signature_text(record.signature)
                    try:
                        record_subrecords = _records._record_subrecords(record)
                    except EditingError as exc:
                        entry = {
                            "reason": "unreadable_record",
                            "sourceFormId": hex32(record.form_id),
                            "sourceRawFormId": record.form_id,
                            "signature": signature_text,
                            "editorId": None,
                            "groupType": child.group_type,
                            "group": _group_name(child.group_type),
                            "detail": getattr(exc, "message", str(exc)),
                        }
                        skipped.append(entry)
                        skipped_source_ids[record.form_id] = entry
                        continue
                    record_editor_id = _editor_id_from_subrecords(record_subrecords)
                    base_entry: dict[str, Any] = {
                        "sourceFormId": hex32(record.form_id),
                        "sourceRawFormId": record.form_id,
                        "signature": signature_text,
                        "editorId": record_editor_id,
                        "groupType": child.group_type,
                        "group": _group_name(child.group_type),
                    }
                    if include_set is not None and signature_text not in include_set:
                        entry = {**base_entry, "reason": "not_included_signature"}
                        skipped.append(entry)
                        skipped_source_ids[record.form_id] = entry
                        continue
                    if signature_text in exclude_set:
                        entry = {**base_entry, "reason": "excluded_signature"}
                        skipped.append(entry)
                        skipped_source_ids[record.form_id] = entry
                        continue
                    if signature_text not in SUPPORTED_REFERENCE_SIGNATURES:
                        entry = {
                            **base_entry,
                            "reason": "unsupported_signature",
                            "supportedSignatures": sorted(SUPPORTED_REFERENCE_SIGNATURES),
                        }
                        skipped.append(entry)
                        skipped_source_ids[record.form_id] = entry
                        continue
                    if record.form_id in seen_source_ids:
                        entry = {**base_entry, "reason": "duplicate_source_formid"}
                        skipped.append(entry)
                        skipped_source_ids[record.form_id] = entry
                        continue
                    seen_source_ids.add(record.form_id)
                    ok, occurrences, validation = _validate_formids(
                        record_subrecords,
                        schema_map.get((record.signature, record.form_id)),
                        layouts=PLACED_FORMID_LAYOUTS,
                        safe_subrecords=PLACED_SAFE_SUBRECORDS,
                    )
                    if not ok:
                        entry = {
                            **base_entry,
                            "reason": "unsafe_record",
                            "detail": validation.get("reason"),
                            **{
                                key: value
                                for key, value in validation.items()
                                if key != "reason"
                            },
                        }
                        skipped.append(entry)
                        skipped_source_ids[record.form_id] = entry
                        unresolved.append(
                            {
                                "recordSignature": signature_text,
                                "sourceFormId": hex32(record.form_id),
                                "sourceRawFormId": record.form_id,
                                "editorId": record_editor_id,
                                "reason": validation.get("reason"),
                                "formIds": validation.get("unresolvedFormIds", []),
                                "subrecords": validation.get("subrecords", []),
                            }
                        )
                        continue
                    origin_problem: int | None = None
                    for _sig, _offset, raw in occurrences:
                        if raw == 0:
                            continue
                        if (
                            _origin_for_source_slot(
                                raw, source_masters=source_masters, source_name=source_name
                            )
                            is None
                        ):
                            origin_problem = raw
                            break
                    if origin_problem is not None:
                        entry = {
                            **base_entry,
                            "reason": "unresolved_formid_origin",
                            "formIds": [hex32(origin_problem)],
                        }
                        skipped.append(entry)
                        skipped_source_ids[record.form_id] = entry
                        unresolved.append(
                            {
                                "recordSignature": signature_text,
                                "sourceFormId": hex32(record.form_id),
                                "sourceRawFormId": record.form_id,
                                "editorId": record_editor_id,
                                "reason": "unresolved_formid_origin",
                                "formIds": [hex32(origin_problem)],
                            }
                        )
                        continue
                    candidates.append(
                        _Candidate(
                            record=record,
                            group_type=child.group_type,
                            subrecords=record_subrecords,
                            schema_decoded=bool(validation.get("schemaDecoded")),
                            occurrences=occurrences,
                            editor_id=record_editor_id,
                        )
                    )
        cell_origin_problem: int | None = None
        for _sig, _offset, raw in cell_occurrences:
            if raw == 0:
                continue
            if _origin_for_source_slot(
                raw, source_masters=source_masters, source_name=source_name
            ) is None:
                cell_origin_problem = raw
                break
        if cell_origin_problem is not None:
            raise _error(
                f"Source CELL FormID {hex32(cell_origin_problem)} does not match the "
                "source master list.",
                "unresolved_reference",
                sourceFormId=hex32(source_cell.form_id),
                referencedFormId=hex32(cell_origin_problem),
            )

        explicit_masters: list[str] = []
        if masters is not None:
            if not isinstance(masters, (list, tuple)):
                raise _error(
                    "masters must be a list of master plugin names.",
                    "invalid_masters",
                )
            for index, master_name in enumerate(masters):
                if (
                    not isinstance(master_name, str)
                    or not master_name.strip()
                    or "\x00" in master_name
                ):
                    raise _error(
                        f"Master name at index {index} is not a valid plugin file name.",
                        "invalid_masters",
                    )
                clean_master = master_name.strip()
                if clean_master.casefold() == target_name.casefold():
                    raise _error(
                        f"Plugin cannot list itself as a master: {clean_master}",
                        "invalid_masters",
                        master=clean_master,
                    )
                if all(
                    item.casefold() != clean_master.casefold() for item in explicit_masters
                ):
                    explicit_masters.append(clean_master)

        final_masters = list(base_masters)
        for master_name in explicit_masters:
            if _records._master_index(final_masters, master_name) is None:
                final_masters.append(master_name)
        internal_old_ids = {source_cell.form_id} | {
            item.record.form_id for item in candidates
        }

        def ensure_master(origin_name: str) -> None:
            text = str(origin_name or "").strip()
            if not text:
                raise _error(
                    "A copied FormID reference has no origin plugin.",
                    "reference_missing_master",
                )
            if text.casefold() == target_name.casefold():
                return
            if text.casefold() == source_name.casefold():
                for source_master in source_masters:
                    if source_master.casefold() == target_name.casefold():
                        continue
                    if _records._master_index(final_masters, source_master) is None:
                        final_masters.append(source_master)
            if _records._master_index(final_masters, text) is None:
                final_masters.append(text)

        all_formids = [raw for _sig, _off, raw in cell_occurrences] + [
            raw
            for candidate in candidates
            for _sig, _off, raw in candidate.occurrences
        ]
        for raw in all_formids:
            if raw == 0 or raw in internal_old_ids:
                continue
            origin_name = _origin_for_source_slot(
                raw, source_masters=source_masters, source_name=source_name
            )
            if origin_name is None:
                raise _error(
                    f"FormID {hex32(raw)} does not match the source master list.",
                    "unresolved_reference",
                    referencedFormId=hex32(raw),
                )
            ensure_master(origin_name)
        for lookup in override_ref_lookups.values():
            ensure_master(str(lookup.get("origin") or ""))
        if len(final_masters) > 0xFF:
            raise _error(
                "Target plugin has too many masters to store local FormIDs.",
                "form_id_overflow",
                plugin=target_name,
                masters=len(final_masters),
            )

        old_self_slot = len(base_masters)
        new_self_slot = len(final_masters)
        working = _records.parse_plugin_bytes(base_bytes, name=target_name)
        remapped_existing: list[dict[str, Any]] = []
        if final_masters != base_masters:
            remapped_existing = _records._remap_existing_self_slot(
                working,
                old_self=old_self_slot,
                new_self=new_self_slot,
                target_name=target_name,
                target_bytes=base_bytes,
            )
            _records._set_masters(working, final_masters)
            _new_records._remap_plan_entries(
                allocations,
                symbolic_refs,
                prior_operations,
                old_self_slot,
                new_self_slot,
            )

        used_object_ids = {
            record.form_id & 0xFFFFFF
            for record in _records._iter_records(working.children)
            if ((record.form_id >> 24) & 0xFF) == new_self_slot
        }
        light_plugin = _new_records._is_light_plugin(working, target_name)
        cell_object_id = _allocate_object_id(
            used_object_ids,
            light=light_plugin,
            requested=form_id,
            old_self=old_self_slot,
            new_self=new_self_slot,
            plugin_name=target_name,
        )
        new_cell_raw = ((new_self_slot & 0xFF) << 24) | cell_object_id
        clone_map: dict[int, dict[str, Any]] = {
            source_cell.form_id: {
                "rawFormId": new_cell_raw,
                "signature": "CELL",
                "editorId": clean_editor_id or source_editor_id,
                "role": "cell",
            }
        }
        for candidate in candidates:
            object_id = _allocate_object_id(
                used_object_ids,
                light=light_plugin,
                requested=None,
                old_self=old_self_slot,
                new_self=new_self_slot,
                plugin_name=target_name,
            )
            candidate.new_raw_form_id = ((new_self_slot & 0xFF) << 24) | object_id
            clone_map[candidate.record.form_id] = {
                "rawFormId": candidate.new_raw_form_id,
                "signature": _signature_text(candidate.record.signature),
                "editorId": candidate.editor_id,
                "role": "reference",
            }

        map_value = _make_formid_mapper(
            clone_map=clone_map,
            source_masters=source_masters,
            source_name=source_name,
            final_masters=final_masters,
            target_name=target_name,
        )

        cell_links: list[dict[str, Any]] = []
        cell_remapped_subrecords, cell_links = _remap_subrecords(
            cell_subrecords,
            layouts=CELL_FORMID_LAYOUTS,
            roles=CELL_FORMID_ROLES,
            map_value=map_value,
            record_old_raw=source_cell.form_id,
            record_signature="CELL",
            record_editor_id=clean_editor_id,
        )
        if name is None and source_localized != localized:
            cell_remapped_subrecords = [
                (signature, payload)
                for signature, payload in cell_remapped_subrecords
                if signature != b"FULL"
            ]
        for field_name, lookup in override_ref_lookups.items():
            origin_name = str(lookup.get("origin") or "")
            object_id = int(lookup.get("objectId") or 0) & 0xFFFFFF
            if origin_name.casefold() == target_name.casefold():
                slot = new_self_slot
            else:
                slot = _records._master_index(final_masters, origin_name)
                if slot is None:
                    raise _error(
                        f"{field_name} reference requires master {origin_name}.",
                        "reference_missing_master",
                        field=field_name,
                        origin=origin_name,
                    )
            raw = ((slot & 0xFF) << 24) | object_id
            signature_by_field = {
                "lighting_template": b"LTMP",
                "water": b"XCWT",
                "location": b"XLCN",
                "image_space": b"XCIM",
            }
            signature = signature_by_field[field_name]
            override_payloads[signature] = struct.pack("<I", raw)
            override_report[field_name] = {
                "formId": hex32(raw),
                "rawFormId": raw,
                "source": lookup.get("source"),
                "origin": origin_name,
                "objectId": hex24(object_id),
            }
        if override_payloads:
            desired_specs: list[tuple[str, Any]] = [
                (signature.decode("ascii"), payload)
                for signature, payload in override_payloads.items()
            ]
            cell_remapped_subrecords = _cells._overlay_template_subrecords(
                cell_remapped_subrecords,
                desired_specs,
                drop=frozenset(),
            )
            cell_remapped_subrecords = [
                (
                    signature.encode("ascii")
                    if isinstance(signature, str)
                    else signature,
                    payload,
                )
                for signature, payload in cell_remapped_subrecords
            ]
        cell_remapped_subrecords = _new_records._apply_editor_id(
            cell_remapped_subrecords, clean_editor_id
        )
        new_cell_flags = clean_record_flags & ~COMPRESSED_FLAG
        cell_header_tail = _header_tail_with_version(
            bytes(source_cell.header_tail), clean_form_version
        )
        new_cell_record = _records.RawRecord(
            signature=CELL_SIGNATURE,
            flags=new_cell_flags,
            form_id=new_cell_raw,
            header_tail=cell_header_tail,
            data=_new_records._build_record_payload(cell_remapped_subrecords),
        )

        reference_reports: list[dict[str, Any]] = []
        cloned_candidates: list[_Candidate] = []
        for candidate in candidates:
            remapped_subrecords, links = _remap_subrecords(
                candidate.subrecords,
                layouts=PLACED_FORMID_LAYOUTS,
                roles=PLACED_FORMID_ROLES,
                map_value=map_value,
                record_old_raw=candidate.record.form_id,
                record_signature=_signature_text(candidate.record.signature),
                record_editor_id=candidate.editor_id,
            )
            for link in links:
                from_exists = link["fromRawFormId"] in skipped_source_ids
                if from_exists and link["resolution"] == "preserved_external":
                    link["targetNotCloned"] = True
                    unresolved.append(
                        {
                            "recordSignature": link["recordSignature"],
                            "sourceFormId": link["recordSourceFormId"],
                            "recordEditorId": link["recordEditorId"],
                            "subrecord": link["subrecord"],
                            "role": link["role"],
                            "offset": link["offset"],
                            "formId": link["fromFormId"],
                            "reason": "link_target_not_cloned",
                            "warning": "The linked source record was filtered or skipped.",
                        }
                    )
            candidate.links = links
            new_flags = candidate.record.flags & ~COMPRESSED_FLAG
            new_record = _records.RawRecord(
                signature=candidate.record.signature,
                flags=new_flags,
                form_id=candidate.new_raw_form_id,
                header_tail=bytes(candidate.record.header_tail),
                data=_new_records._build_record_payload(remapped_subrecords),
            )
            candidate.new_record = new_record
            position, rotation, scale, data_payload = _extract_data_transform(
                remapped_subrecords
            )
            base_info: dict[str, Any] | None = None
            base_subrecord = next(
                (payload for signature, payload in candidate.subrecords if signature == b"NAME"),
                None,
            )
            if base_subrecord is not None and len(base_subrecord) >= 4:
                mapped_base = map_value(int.from_bytes(base_subrecord[:4], "little"))
                base_raw = int(mapped_base["rawFormId"])
                base_info = _raw_target_info(base_raw, final_masters, target_name)
                base_info["resolution"] = mapped_base["resolution"]
            info = {
                "sourceFormId": hex32(candidate.record.form_id),
                "sourceRawFormId": candidate.record.form_id,
                "formId": hex32(candidate.new_raw_form_id),
                "rawFormId": candidate.new_raw_form_id,
                "objectId": hex24(candidate.new_raw_form_id & 0xFFFFFF),
                "signature": _signature_text(candidate.record.signature),
                "editorId": candidate.editor_id,
                "flags": new_flags,
                "persistent": bool(new_flags & PERSISTENT_FLAG),
                "groupType": candidate.group_type,
                "group": _group_name(candidate.group_type),
                "base": base_info,
                "position": position,
                "rotation": rotation,
                "scale": scale,
                "dataHex": data_payload.hex() if data_payload is not None else None,
                "schemaDecoded": candidate.schema_decoded,
                "subrecordCount": len(remapped_subrecords),
                "links": links,
                "changedLinkCount": sum(1 for link in links if link["changed"]),
            }
            candidate.info = info
            reference_reports.append(info)
            cloned_candidates.append(candidate)

        included_group_types = [PERSISTENT_CHILDREN_GROUP_TYPE, TEMPORARY_CHILDREN_GROUP_TYPE]
        if VISIBLE_DISTANT_CHILDREN_GROUP_TYPE in source_group_present:
            included_group_types.append(VISIBLE_DISTANT_CHILDREN_GROUP_TYPE)
        expected_group_rest = {
            group_type: source_group_rest.get(group_type, GROUP_REST)
            for group_type in included_group_types
        }
        target_children_groups: list[_records.RawGroup] = []
        for group_type in included_group_types:
            group_records = [
                item.new_record
                for item in cloned_candidates
                if item.group_type == group_type and item.new_record is not None
            ]
            target_children_groups.append(
                _records.RawGroup(
                    label=struct.pack("<I", new_cell_raw),
                    group_type=group_type,
                    rest=expected_group_rest[group_type],
                    children=group_records,
                )
            )
        source_children_rest = (
            bytes(source_children_group.rest)
            if source_children_group is not None
            else GROUP_REST
        )
        new_children_group = _records.RawGroup(
            label=struct.pack("<I", new_cell_raw),
            group_type=CELL_CHILDREN_GROUP_TYPE,
            rest=source_children_rest,
            children=target_children_groups,
        )
        target_top = _records._find_or_create_group(
            working.children,
            label=CELL_SIGNATURE,
            group_type=TOP_GROUP_TYPE,
            rest=GROUP_REST,
        )
        target_block_group = _records._find_or_create_group(
            target_top.children,
            label=struct.pack("<I", block),
            group_type=INTERIOR_BLOCK_GROUP_TYPE,
            rest=GROUP_REST,
        )
        target_subblock_group = _records._find_or_create_group(
            target_block_group.children,
            label=struct.pack("<I", subblock),
            group_type=INTERIOR_SUBBLOCK_GROUP_TYPE,
            rest=GROUP_REST,
        )
        target_subblock_group.children.append(new_cell_record)
        target_subblock_group.children.append(new_children_group)
        _records._set_num_records(working)
        draft_bytes = working.to_bytes()

        symbol_entry: dict[str, Any] | None = None
        if clean_symbol is not None:
            symbol_entry = {
                "symbol": clean_symbol,
                "formId": hex32(new_cell_raw),
                "rawFormId": new_cell_raw,
                "objectId": hex24(cell_object_id),
                "signature": "CELL",
                "editorId": clean_editor_id,
                "plugin": target_name,
                "origin": target_name,
                "references": [],
            }
            symbolic_refs.append(symbol_entry)

        field_edit_result: dict[str, Any] | None = None
        if field_operations:
            symbol_resolver = (
                _field_edit._make_symbol_resolver(symbolic_refs, [])
                if symbolic_refs
                else None
            )
            try:
                field_edit_result = _field_edit.apply_record_operations_bytes(
                    draft_bytes,
                    target_name=target_name,
                    raw_form_id=new_cell_raw,
                    masters=final_masters,
                    operations=field_operations,
                    lookup=resolve_form_id,
                    symbol_resolver=symbol_resolver,
                )
            except EditingError as exc:
                raise _error(
                    f"CELL field operation failed: {exc.message}",
                    exc.code,
                    **exc.details,
                ) from exc
            draft_bytes = field_edit_result["draftBytes"]
            reparsed = _records.parse_plugin_bytes(draft_bytes, name=target_name)
            updated_found = _cells._find_record_with_path(reparsed, new_cell_raw)
            if updated_found is None:
                raise _error(
                    "Cloned CELL disappeared after field operations.",
                    "draft_verification_failed",
                    formId=hex32(new_cell_raw),
                )
            new_cell_record = updated_found[0]
            cell_remapped_subrecords = _records._record_subrecords(new_cell_record)

        verification = _verify_clone_draft(
            draft_bytes,
            target_name=target_name,
            final_masters=final_masters,
            new_cell_raw=new_cell_raw,
            expected_cell=new_cell_record,
            expected_cell_subrecords=cell_remapped_subrecords,
            expected_cell_flags=new_cell_flags,
            expected_editor_id=clean_editor_id,
            expected_flags_data=_data_flags(cell_remapped_subrecords),
            block=block,
            subblock=subblock,
            candidates=cloned_candidates,
            included_group_types=included_group_types,
            expected_group_rest=expected_group_rest,
            expected_ref_links=sum(
                1
                for report in reference_reports
                for link in report["links"]
                if link["changed"]
            ),
        )

        group_structure: dict[str, Any] = {
            "recordGroup": {"label": "CELL", "type": TOP_GROUP_TYPE},
            "interiorBlock": _cells._group_info(
                INTERIOR_BLOCK_GROUP_TYPE, struct.pack("<I", block)
            ),
            "interiorSubblock": _cells._group_info(
                INTERIOR_SUBBLOCK_GROUP_TYPE, struct.pack("<I", subblock)
            ),
            "cellChildren": _group_info(
                CELL_CHILDREN_GROUP_TYPE,
                new_cell_raw,
                source_children_rest,
                len(cloned_candidates),
                [item.new_raw_form_id for item in cloned_candidates],
            ),
            "childrenGroup": _group_info(
                CELL_CHILDREN_GROUP_TYPE,
                new_cell_raw,
                source_children_rest,
                len(cloned_candidates),
                [item.new_raw_form_id for item in cloned_candidates],
            ),
            "persistentChildren": _group_info(
                PERSISTENT_CHILDREN_GROUP_TYPE,
                new_cell_raw,
                expected_group_rest[PERSISTENT_CHILDREN_GROUP_TYPE],
                sum(
                    1
                    for item in cloned_candidates
                    if item.group_type == PERSISTENT_CHILDREN_GROUP_TYPE
                ),
                [
                    item.new_raw_form_id
                    for item in cloned_candidates
                    if item.group_type == PERSISTENT_CHILDREN_GROUP_TYPE
                ],
            ),
            "temporaryChildren": _group_info(
                TEMPORARY_CHILDREN_GROUP_TYPE,
                new_cell_raw,
                expected_group_rest[TEMPORARY_CHILDREN_GROUP_TYPE],
                sum(
                    1
                    for item in cloned_candidates
                    if item.group_type == TEMPORARY_CHILDREN_GROUP_TYPE
                ),
                [
                    item.new_raw_form_id
                    for item in cloned_candidates
                    if item.group_type == TEMPORARY_CHILDREN_GROUP_TYPE
                ],
            ),
        }
        if VISIBLE_DISTANT_CHILDREN_GROUP_TYPE in included_group_types:
            group_structure["visibleDistantChildren"] = _group_info(
                VISIBLE_DISTANT_CHILDREN_GROUP_TYPE,
                new_cell_raw,
                expected_group_rest[VISIBLE_DISTANT_CHILDREN_GROUP_TYPE],
                sum(
                    1
                    for item in cloned_candidates
                    if item.group_type == VISIBLE_DISTANT_CHILDREN_GROUP_TYPE
                ),
                [
                    item.new_raw_form_id
                    for item in cloned_candidates
                    if item.group_type == VISIBLE_DISTANT_CHILDREN_GROUP_TYPE
                ],
            )
        else:
            group_structure["visibleDistantChildren"] = None

        final_cell_subrecords = _records._record_subrecords(new_cell_record)
        final_flags_data = _data_flags(final_cell_subrecords)
        final_editor_id = _editor_id_from_subrecords(final_cell_subrecords)
        final_name_raw = next(
            (payload for signature, payload in final_cell_subrecords if signature == b"FULL"),
            None,
        )
        final_name_value: Any = None
        if final_name_raw is not None:
            if localized and len(final_name_raw) == 4:
                final_name_value = int.from_bytes(final_name_raw, "little")
            else:
                final_name_value = final_name_raw.rstrip(b"\x00").decode("utf-8", "replace")
        form_id_map = [
            {
                "sourceFormId": hex32(source_cell.form_id),
                "sourceRawFormId": source_cell.form_id,
                "targetFormId": hex32(new_cell_raw),
                "targetRawFormId": new_cell_raw,
                "signature": "CELL",
                "editorId": final_editor_id,
                "role": "cell",
            }
        ]
        for candidate in cloned_candidates:
            form_id_map.append(
                {
                    "sourceFormId": hex32(candidate.record.form_id),
                    "sourceRawFormId": candidate.record.form_id,
                    "targetFormId": hex32(candidate.new_raw_form_id),
                    "targetRawFormId": candidate.new_raw_form_id,
                    "signature": _signature_text(candidate.record.signature),
                    "editorId": candidate.editor_id,
                    "role": "reference",
                    "groupType": candidate.group_type,
                    "group": _group_name(candidate.group_type),
                }
            )
        all_links = list(cell_links) + [
            link for report in reference_reports for link in report["links"]
        ]
        changed_links = [link for link in all_links if link["changed"]]
        added_masters = list(final_masters[len(base_masters) :])
        allocation_entries = [
            {
                "formId": hex32(new_cell_raw),
                "rawFormId": new_cell_raw,
                "objectId": hex24(cell_object_id),
                "origin": target_name,
                "plugin": target_name,
                "signature": "CELL",
                "editorId": final_editor_id,
                "symbol": clean_symbol,
                "source": "cell_clone",
                "role": "cell",
                "sourceFormId": hex32(source_cell.form_id),
            }
        ]
        for candidate in cloned_candidates:
            allocation_entries.append(
                {
                    "formId": hex32(candidate.new_raw_form_id),
                    "rawFormId": candidate.new_raw_form_id,
                    "objectId": hex24(candidate.new_raw_form_id & 0xFFFFFF),
                    "origin": target_name,
                    "plugin": target_name,
                    "signature": _signature_text(candidate.record.signature),
                    "editorId": candidate.editor_id,
                    "symbol": None,
                    "source": "cell_clone",
                    "role": "reference",
                    "sourceFormId": hex32(candidate.record.form_id),
                    "groupType": candidate.group_type,
                }
            )
        allocations.extend(allocation_entries)
        report: dict[str, Any] = {
            "action": "cell_clone",
            "mode": "clone",
            "targetPath": str(target_path),
            "plugin": target_name,
            "sourcePath": str(source_path),
            "sourcePlugin": source_name,
            "sourceMasters": source_masters,
            "sourceFormId": hex32(source_cell.form_id),
            "sourceRawFormId": source_cell.form_id,
            "sourceEditorId": source_editor_id,
            "sourceFlags": source_cell_flags,
            "signature": "CELL",
            "formId": hex32(new_cell_raw),
            "rawFormId": new_cell_raw,
            "objectId": hex24(cell_object_id),
            "editorId": final_editor_id,
            "name": final_name_value,
            "flags": final_flags_data,
            "symbol": clean_symbol,
            "interior": True,
            "block": block,
            "subblock": subblock,
            "overrides": override_report,
            "groupStructure": group_structure,
            "childrenGroup": group_structure["cellChildren"],
            "references": reference_reports,
            "referenceCount": len(reference_reports),
            "clonedReferenceCount": len(reference_reports),
            "clonedReferences": reference_reports,
            "sourceReferenceCount": len(candidates)
            + len(
                [
                    item
                    for item in skipped
                    if item.get("sourceRawFormId") is not None
                ]
            ),
            "skippedReferenceCount": len(
                [item for item in skipped if item.get("sourceRawFormId") is not None]
            ),
            "skipped": skipped,
            "signatureFilter": {
                "include": sorted(include_set) if include_set is not None else None,
                "exclude": sorted(exclude_set),
                "supportedSignatures": sorted(SUPPORTED_REFERENCE_SIGNATURES),
            },
            "formIdMap": form_id_map,
            "links": all_links,
            "remappedLinks": changed_links,
            "remappedLinkCount": len(changed_links),
            "unresolved": unresolved,
            "verification": verification,
            "mastersBefore": base_masters,
            "mastersAfter": final_masters,
            "addedMasters": added_masters,
            "remappedSelfRecords": remapped_existing,
            "formIdAllocations": allocations,
            "symbolicReferences": symbolic_refs,
            "fieldOperations": (
                field_edit_result["operations"] if field_edit_result else []
            ),
            "operationCount": (
                len(field_edit_result["operations"]) if field_edit_result else 0
            ),
            "schemaWarnings": (
                list(field_edit_result["schemaWarnings"]) if field_edit_result else []
            ),
            "recordCountBefore": base_count,
            "recordCountAfter": _records._count_records(
                _records.parse_plugin_bytes(draft_bytes, name=target_name).children
            ),
        }
        operation_entry = {
            "op": "cell_clone",
            "sourcePlugin": source_name,
            "sourceFormId": hex32(source_cell.form_id),
            "sourceEditorId": source_editor_id,
            "formId": hex32(new_cell_raw),
            "rawFormId": new_cell_raw,
            "origin": target_name,
            "objectId": hex24(cell_object_id),
            "editorId": final_editor_id,
            "symbol": clean_symbol,
            "block": block,
            "subblock": subblock,
            "clonedReferences": len(cloned_candidates),
            "skippedReferences": report["skippedReferenceCount"],
            "addedMasters": added_masters,
        }
        combined_operations = list(prior_operations) + [operation_entry]
        metadata = dict(existing_metadata)
        metadata["cellClone"] = report

        def decorate(preview: dict[str, Any], combined: dict[str, Any]) -> None:
            report["validation"] = combined
            preview["cellClone"] = report
            preview["groupStructure"] = group_structure
            summary = str(preview.get("summary") or "")
            label = final_editor_id or final_name_value or hex32(new_cell_raw)
            addition = (
                f" Cloned interior CELL {hex32(new_cell_raw)} ({label}) from "
                f"{source_name} {hex32(source_cell.form_id)} with "
                f"{len(reference_reports)} references."
            )
            if added_masters:
                addition += f" Added masters {', '.join(added_masters)}."
            if skipped:
                addition += f" Skipped {len(skipped)} records."
            if changed_links:
                addition += f" Remapped {len(changed_links)} links."
            preview["summary"] = f"{summary}{addition}".strip()

        if existing_plan is not None:
            result = append_plan_step(
                plan_id,
                target_path=target_path,
                draft_bytes=draft_bytes,
                operations=combined_operations,
                masters=final_masters,
                form_id_allocations=allocations,
                symbolic_references=symbolic_refs,
                metadata=metadata,
                preview_update=decorate,
                home=home,
                workspace=workspace,
                apply=False,
            )
            if apply:
                result = apply_plan(
                    plan_id,
                    home=home,
                    workspace=workspace,
                    force=force,
                )
                result = dict(result)
                result.setdefault("metadata", metadata)
        else:
            plan = create_plan(
                target_path,
                draft_bytes=draft_bytes,
                operations=combined_operations,
                masters=final_masters,
                form_id_allocations=allocations,
                symbolic_references=symbolic_refs,
                metadata=metadata,
                home=home,
                workspace=workspace,
            )
            plan_id_value = str(plan["planId"])
            combined_validation = dict(plan.get("validation") or {})
            preview = dict(plan.get("preview") or {})
            decorate(preview, combined_validation)
            updated = update_plan(
                plan_id_value,
                preview=preview,
                metadata=metadata,
                home=home,
            )
            if apply:
                applied = apply_plan(
                    plan_id_value,
                    home=home,
                    workspace=workspace,
                    force=force,
                )
                result = dict(applied)
                result["validation"] = combined_validation
            else:
                result = dict(updated)

        final = dict(result)
        final.update(
            {
                "action": "cell_clone",
                "cell": report,
                "cellClone": report,
                "targetPath": str(target_path),
                "plugin": target_name,
                "sourcePath": str(source_path),
                "sourcePlugin": source_name,
                "sourceFormId": hex32(source_cell.form_id),
                "sourceRawFormId": source_cell.form_id,
                "sourceEditorId": source_editor_id,
                "signature": "CELL",
                "formId": hex32(new_cell_raw),
                "rawFormId": new_cell_raw,
                "objectId": hex24(cell_object_id),
                "editorId": final_editor_id,
                "name": final_name_value,
                "flags": final_flags_data,
                "symbol": clean_symbol,
                "interior": True,
                "block": block,
                "subblock": subblock,
                "groupStructure": group_structure,
                "childrenGroup": group_structure["cellChildren"],
                "references": reference_reports,
                "referenceCount": len(reference_reports),
                "clonedReferenceCount": len(reference_reports),
                "skipped": skipped,
                "skippedReferenceCount": report["skippedReferenceCount"],
                "signatureFilter": report["signatureFilter"],
                "formIdMap": form_id_map,
                "links": all_links,
                "remappedLinks": changed_links,
                "remappedLinkCount": len(changed_links),
                "unresolved": unresolved,
                "verification": verification,
                "mastersBefore": base_masters,
                "mastersAfter": final_masters,
                "addedMasters": added_masters,
                "remappedSelfRecords": remapped_existing,
                "formIdAllocations": allocations,
                "symbolicReferences": symbolic_refs,
                "recordCountBefore": base_count,
                "recordCountAfter": report["recordCountAfter"],
            }
        )
        return final


cell_clone = clone_cell


__all__ = [
    "SUPPORTED_REFERENCE_SIGNATURES",
    "CellCloneError",
    "cell_clone",
    "clone_cell",
]
