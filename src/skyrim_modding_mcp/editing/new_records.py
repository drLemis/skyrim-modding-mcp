"""New record creation, FormID allocation, and symbolic references."""

from __future__ import annotations

import copy
import re
import struct
from pathlib import Path
from typing import Any, Callable

from ..ids import hex24, hex32, parse_form_id
from . import field_edit as _field_edit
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
from .validation import validation_result

LIGHT_FLAG = 0x00000200
LOCALIZED_FLAG = 0x00000080
COMPRESSED_FLAG = _records.COMPRESSED_FLAG
LIGHT_OBJECT_MIN = 0x000800
LIGHT_OBJECT_MAX = 0x000FFF
OBJECT_MIN = 0x000800
OBJECT_MAX = 0xFFFFFF
DEFAULT_FORM_VERSION = 44
MAX_SUBRECORD_BYTES = 0xFFFF
MAX_CREATE_ATTEMPTS = 64
SYMBOL_PATTERN = re.compile(r"^\$[A-Za-z_][A-Za-z0-9_.-]*$")
TEMPLATE_PLUGIN_KEYS = ("plugin", "sourcePlugin", "source_plugin", "source", "pluginName")
TEMPLATE_RECORD_KEYS = (
    "record",
    "ref",
    "formId",
    "form_id",
    "editorId",
    "editor_id",
)


class RecordCreateError(EditingError):
    """Structured error for new-record creation and allocation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_record_create",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


class _NeedMaster(Exception):
    def __init__(self, origin: str) -> None:
        super().__init__(origin)
        self.origin = origin


def _error(message: str, code: str = "invalid_record_create", **details: Any) -> RecordCreateError:
    return RecordCreateError(message, code=code, **details)


def _plugin_flags(plugin: _records.ParsedPlugin) -> int:
    if len(plugin.header_attrs) < 4:
        return 0
    return int(struct.unpack_from("<I", plugin.header_attrs, 0)[0])


def _is_light_plugin(plugin: _records.ParsedPlugin, plugin_name: str) -> bool:
    return bool(_plugin_flags(plugin) & LIGHT_FLAG) or plugin_name.lower().endswith(".esl")


def _is_localized_plugin(plugin: _records.ParsedPlugin) -> bool:
    return bool(_plugin_flags(plugin) & LOCALIZED_FLAG)


def _local_object_ids(
    plugin: _records.ParsedPlugin, plugin_name: str
) -> set[int]:
    used: set[int] = set()
    for record in _records._iter_records(plugin.children):
        origin, _object_id = _records._record_origin(
            record.form_id, plugin.masters, plugin_name
        )
        if origin.lower() == plugin_name.lower():
            used.add(record.form_id & 0xFFFFFF)
    return used


def allocate_local_form_id(
    plugin: _records.ParsedPlugin | bytes,
    plugin_name: str = "Plugin.esp",
    *,
    requested: str | int | None = None,
) -> dict[str, Any]:
    """Allocate one unused local object ID for a plugin.

    Light plugins are limited to object IDs 0x800-0xFFF. Full plugins use
    0x800-0xFFFFFF. The allocator skips every existing local record identity
    and refuses an explicit request that is out of range, reserved, or already
    used.
    """
    parsed = (
        plugin
        if isinstance(plugin, _records.ParsedPlugin)
        else _records.parse_plugin_bytes(bytes(plugin), name=plugin_name)
    )
    self_slot = len(parsed.masters)
    if self_slot > 0xFF:
        raise _error(
            "Target plugin has too many masters to store a local FormID.",
            "form_id_overflow",
            plugin=plugin_name,
            masters=len(parsed.masters),
        )
    light = _is_light_plugin(parsed, plugin_name)
    used = _local_object_ids(parsed, plugin_name)
    min_object = LIGHT_OBJECT_MIN if light else OBJECT_MIN
    max_object = LIGHT_OBJECT_MAX if light else OBJECT_MAX
    object_id: int | None = None
    if requested is not None:
        if isinstance(requested, bool):
            raise _error("form_id must be a FormID string or integer.", "invalid_form_id")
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
        if high not in (0, self_slot):
            raise _error(
                f"Requested FormID {hex32(parsed_value)} is not local to {plugin_name} "
                f"(self slot is 0x{self_slot:02X}).",
                "form_id_not_local",
                formId=hex32(parsed_value),
                plugin=plugin_name,
                selfSlot=self_slot,
            )
        object_id = parsed_value & 0xFFFFFF
        if light and not (LIGHT_OBJECT_MIN <= object_id <= LIGHT_OBJECT_MAX):
            raise _error(
                f"Requested FormID {hex32(parsed_value)} is outside the light plugin "
                "local range 0x800-0xFFF.",
                "light_form_id_out_of_range",
                formId=hex32(parsed_value),
                plugin=plugin_name,
                minObjectId=hex24(LIGHT_OBJECT_MIN),
                maxObjectId=hex24(LIGHT_OBJECT_MAX),
            )
        if not light and not (OBJECT_MIN <= object_id <= OBJECT_MAX):
            raise _error(
                f"Requested FormID {hex32(parsed_value)} is outside the local range "
                "0x800-0xFFFFFF.",
                "form_id_reserved_range",
                formId=hex32(parsed_value),
                plugin=plugin_name,
                minObjectId=hex24(OBJECT_MIN),
            )
        if object_id in used:
            raise _error(
                f"FormID {hex32((self_slot << 24) | object_id)} already exists in "
                f"{plugin_name}.",
                "form_id_collision",
                formId=hex32((self_slot << 24) | object_id),
                objectId=hex24(object_id),
                plugin=plugin_name,
            )
    else:
        for candidate in range(min_object, max_object + 1):
            if candidate not in used:
                object_id = candidate
                break
        if object_id is None:
            raise _error(
                f"No free local FormID remains in {plugin_name} between "
                f"0x{min_object:06X} and 0x{max_object:06X}.",
                "form_id_space_exhausted",
                plugin=plugin_name,
                minObjectId=hex24(min_object),
                maxObjectId=hex24(max_object),
            )
    raw_form_id = ((self_slot & 0xFF) << 24) | int(object_id)
    return {
        "objectId": int(object_id),
        "objectIdHex": hex24(int(object_id)),
        "rawFormId": raw_form_id,
        "formId": hex32(raw_form_id),
        "selfSlot": self_slot,
        "light": light,
        "minObjectId": hex24(min_object),
        "maxObjectId": hex24(max_object),
        "existingLocalRecordCount": len(used),
    }


def _normalize_symbol(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _error("symbol must be a string such as $cell.", "invalid_symbol")
    text = value.strip()
    if not text:
        raise _error("symbol is empty.", "invalid_symbol")
    if not text.startswith("$"):
        text = "$" + text
    if not SYMBOL_PATTERN.match(text):
        raise _error(
            f"Invalid symbolic name {value!r}. Use a $ followed by a letter or "
            "underscore and letters, digits, underscores, dots, or dashes.",
            "invalid_symbol",
            symbol=value,
        )
    return text


def _normalize_signature(value: Any) -> str:
    try:
        return _field_edit._normalize_signature(value, 0)
    except EditingError as exc:
        raise _error(exc.message, "invalid_signature", **exc.details) from exc


def _normalize_editor_id(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _error("editor_id must be a string.", "invalid_editor_id")
    if not value.strip():
        raise _error("editor_id is empty.", "invalid_editor_id")
    if "\x00" in value:
        raise _error("editor_id must not contain NUL characters.", "invalid_editor_id")
    if len(value.encode("utf-8")) + 1 > MAX_SUBRECORD_BYTES:
        raise _error("editor_id is too long for an EDID subrecord.", "invalid_editor_id")
    return value


def _normalize_flags(value: Any, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFFFFFF:
        raise _error("flags must be an unsigned 32-bit integer.", "invalid_flags")
    return int(value)


def _normalize_form_version(value: Any, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFF:
        raise _error("form_version must be an integer from 0 to 65535.", "invalid_form_version")
    return int(value)


def _record_form_version(record: _records.RawRecord) -> int:
    if len(record.header_tail) >= 6:
        return int(struct.unpack_from("<H", record.header_tail, 4)[0])
    return DEFAULT_FORM_VERSION


def _header_tail(form_version: int) -> bytes:
    return b"\x00\x00\x00\x00" + struct.pack("<H", form_version) + b"\x00\x00"


def encode_display_name(
    value: Any,
    *,
    localized: bool,
    code: str = "invalid_name",
    label: str = "name",
) -> tuple[bytes, Any]:
    """Encode a FULL display name for a localized or non-localized plugin.

    Localized plugins store a 32-bit string table ID; non-localized plugins
    store inline Windows-compatible text with a terminating NUL. Returns the
    raw subrecord payload and the normalized schema value.
    """
    if localized:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= 0xFFFFFFFF
        ):
            raise _error(
                f"Localized plugins store {label} as a 32-bit string table ID; "
                "pass an integer string ID.",
                code,
                field=label,
                localized=True,
            )
        return struct.pack("<I", int(value)), int(value)
    if not isinstance(value, str) or not value.strip():
        raise _error(
            f"{label} must be a nonempty display name string.",
            code,
            field=label,
        )
    if "\x00" in value:
        raise _error(
            f"{label} must not contain NUL characters.",
            code,
            field=label,
        )
    try:
        payload = value.encode("cp1252") + b"\x00"
    except UnicodeEncodeError as exc:
        raise _error(
            f"{label} cannot be encoded as Windows-1252 text: {exc}",
            code,
            field=label,
        ) from exc
    if len(payload) > MAX_SUBRECORD_BYTES:
        raise _error(
            f"{label} is too long for a FULL subrecord.",
            code,
            field=label,
        )
    return payload, value


def _apply_editor_id(
    subrecords: list[tuple[bytes, bytes]], editor_id: str | None
) -> list[tuple[bytes, bytes]]:
    if editor_id is None:
        return subrecords
    payload = editor_id.encode("utf-8") + b"\x00"
    updated = list(subrecords)
    for index, (signature, _payload) in enumerate(updated):
        if signature == b"EDID":
            updated[index] = (signature, payload)
            return updated
    updated.insert(0, (b"EDID", payload))
    return updated


def _build_record_payload(subrecords: list[tuple[bytes, bytes]]) -> bytes:
    parts: list[bytes] = []
    for signature, payload in subrecords:
        if len(payload) > MAX_SUBRECORD_BYTES:
            # Extended subrecord layout: XXXX carries the real 32-bit length,
            # then the named subrecord has a zero 16-bit size and raw payload.
            parts.append(
                b"XXXX"
                + struct.pack("<H", 4)
                + struct.pack("<I", len(payload))
                + signature
                + struct.pack("<H", 0)
                + payload
            )
            continue
        parts.append(signature + struct.pack("<H", len(payload)) + payload)
    return b"".join(parts)


def _normalize_subrecords(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, (list, tuple)):
        raise _error("subrecords must be a list of subrecord objects.", "invalid_subrecords")
    specs: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        if isinstance(item, (list, tuple)) and len(item) == 2:
            signature_raw, payload = item
            encoding_hint = None
        elif isinstance(item, dict):
            sig_key = next(
                (key for key in _field_edit.RAW_SIG_KEYS if key in item), None
            )
            if sig_key is None:
                sig_key = next(
                    (key for key in ("sig", "recordSignature") if key in item), None
                )
            if sig_key is None:
                raise _error(
                    f"Subrecord {index} requires a four-character signature.",
                    "invalid_subrecord",
                    index=index,
                )
            signature_raw = item[sig_key]
            payload_key = next(
                (
                    key
                    for key in _field_edit.PAYLOAD_KEYS
                    if key in item
                ),
                None,
            )
            if payload_key is None and "payload" in item:
                payload_key = "payload"
            if payload_key is None:
                raise _error(
                    f"Subrecord {index} requires a payload.",
                    "invalid_subrecord",
                    index=index,
                )
            payload = item[payload_key]
            encoding_hint = None
            for key in _field_edit.ENCODING_KEYS:
                if key in item:
                    encoding_hint = item[key]
                    break
        else:
            raise _error(
                f"Subrecord {index} must be an object or a [signature, payload] pair.",
                "invalid_subrecord",
                index=index,
            )
        signature = _normalize_signature(signature_raw)
        specs.append(
            {
                "index": index,
                "signature": signature.encode("ascii"),
                "signatureText": signature,
                "payload": payload,
                "encoding": encoding_hint,
            }
        )
    return specs


def _resolve_subrecord_specs(
    specs: list[dict[str, Any]], resolver: Callable[[Any], int]
) -> list[tuple[bytes, bytes]]:
    result: list[tuple[bytes, bytes]] = []
    for spec in specs:
        try:
            payload = _field_edit._parse_raw_payload(
                spec["payload"],
                encoding_hint=spec["encoding"],
                index=spec["index"],
                signature=spec["signatureText"],
                formid_resolver=resolver,
            )
        except EditingError as exc:
            raise _error(exc.message, exc.code, **exc.details) from exc
        if len(payload) > MAX_SUBRECORD_BYTES:
            raise _error(
                f"Subrecord {spec['signatureText']} payload is larger than "
                f"{MAX_SUBRECORD_BYTES} bytes.",
                "invalid_subrecord",
                signature=spec["signatureText"],
                size=len(payload),
            )
        result.append((spec["signature"], payload))
    return result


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
    return None


def _set_entry_raw_form_id(entry: dict[str, Any], raw: int) -> None:
    entry["rawFormId"] = int(raw) & 0xFFFFFFFF
    if "formId" in entry or "rawFormId" in entry:
        entry["formId"] = hex32(int(raw) & 0xFFFFFFFF)


def _remap_entry(
    entry: Any, old_self: int, new_self: int
) -> bool:
    if not isinstance(entry, dict):
        return False
    raw = _entry_raw_form_id(entry)
    if raw is None:
        return False
    if ((raw >> 24) & 0xFF) != old_self:
        return False
    updated = ((new_self & 0xFF) << 24) | (raw & 0xFFFFFF)
    _set_entry_raw_form_id(entry, updated)
    if "objectId" not in entry:
        entry["objectId"] = hex24(updated & 0xFFFFFF)
    return True


def _remap_plan_entries(
    allocations: list[Any],
    symbolic_refs: list[Any],
    operations: list[Any],
    old_self: int,
    new_self: int,
) -> None:
    if old_self == new_self:
        return
    for entry in allocations:
        _remap_entry(entry, old_self, new_self)
    for entry in symbolic_refs:
        if not isinstance(entry, dict):
            continue
        _remap_entry(entry, old_self, new_self)
        references = entry.get("references")
        if isinstance(references, list):
            for reference in references:
                _remap_entry(reference, old_self, new_self)
    for entry in operations:
        if not isinstance(entry, dict):
            continue
        if "rawFormId" not in entry and "formId" not in entry:
            continue
        _remap_entry(entry, old_self, new_self)


def _remapped_symbol_entries(
    symbolic_refs: list[Any], old_self: int, new_self: int
) -> list[dict[str, Any]]:
    result = copy.deepcopy(symbolic_refs)
    if old_self != new_self:
        for entry in result:
            _remap_entry(entry, old_self, new_self)
    return [entry for entry in result if isinstance(entry, dict)]


def _locate_plugin(
    plugin_ref: Any,
    *,
    target_name: str,
    target_path: Path,
    base_bytes: bytes,
    base_plugin: _records.ParsedPlugin,
    workspace: str | Path | None,
) -> tuple[str, bytes, _records.ParsedPlugin]:
    if plugin_ref is None:
        return target_name, base_bytes, base_plugin
    text = str(plugin_ref).strip()
    if not text or Path(text).name.lower() == target_name.lower():
        return target_name, base_bytes, base_plugin
    try:
        source_path = _records._resolve_source_plugin(text, workspace=workspace)
        source_bytes = source_path.read_bytes()
        parsed = _records.parse_plugin_bytes(source_bytes, name=source_path.name)
    except EditingError as exc:
        raise _error(
            f"Could not open template plugin {text!r}: {exc.message}",
            "template_plugin_not_found",
            plugin=text,
        ) from exc
    return source_path.name, source_bytes, parsed


def _find_template_record(
    plugin: _records.ParsedPlugin,
    plugin_name: str,
    ref: Any,
) -> _records.RawRecord:
    records = _records._iter_records(plugin.children)
    if isinstance(ref, bool) or ref is None:
        raise _error("template record reference is empty.", "template_not_found")
    if isinstance(ref, int):
        numeric = ref & 0xFFFFFFFF
        editor_lookup = None
    else:
        text = str(ref).strip()
        if not text:
            raise _error("template record reference is empty.", "template_not_found")
        parsed = parse_form_id(text)
        if parsed is not None:
            numeric = int(parsed) & 0xFFFFFFFF
            editor_lookup = None
        else:
            numeric = None
            editor_lookup = text
    if numeric is not None:
        matches = [record for record in records if record.form_id == numeric]
        if not matches and numeric <= 0xFFFFFF:
            matches = [
                record
                for record in records
                if (record.form_id & 0xFFFFFF) == numeric
                and _records._record_origin(
                    record.form_id, plugin.masters, plugin_name
                )[0].lower()
                == plugin_name.lower()
            ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise _error(
                f"Template FormID {hex32(numeric)} matches more than one record in "
                f"{plugin_name}.",
                "ambiguous_template",
                plugin=plugin_name,
                templateFormId=hex32(numeric),
            )
        raise _error(
            f"Template record {hex32(numeric)} was not found in {plugin_name}.",
            "template_not_found",
            plugin=plugin_name,
            templateFormId=hex32(numeric),
        )
    wanted = str(editor_lookup).casefold()
    matches = [
        record
        for record in records
        if (_records._record_editor_id(record) or "").casefold() == wanted
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise _error(
            f"Template EditorID {editor_lookup!r} matches more than one record in "
            f"{plugin_name}.",
            "ambiguous_template",
            plugin=plugin_name,
            editorId=editor_lookup,
        )
    raise _error(
        f"Template record with EditorID {editor_lookup!r} was not found in {plugin_name}.",
        "template_not_found",
        plugin=plugin_name,
        editorId=editor_lookup,
    )


def _parse_template_spec(
    template: Any, template_plugin: Any
) -> tuple[Any, Any]:
    plugin_ref = template_plugin
    ref: Any = template
    if isinstance(template, dict):
        plugin_key = next(
            (key for key in TEMPLATE_PLUGIN_KEYS if key in template), None
        )
        record_key = next(
            (key for key in TEMPLATE_RECORD_KEYS if key in template), None
        )
        if record_key is None and "object_id" in template:
            record_key = "object_id"
        if plugin_key is None and "origin" in template and "object_id" in template:
            plugin_key = "origin"
        if record_key is None:
            raise _error(
                "template object requires record, formId, or editorId.",
                "invalid_template",
            )
        plugin_ref = template.get(plugin_key) if plugin_key else template_plugin
        ref = template[record_key]
    elif isinstance(template, (list, tuple)) and len(template) == 2:
        plugin_ref, ref = template
    elif isinstance(template, str):
        text = template.strip()
        if ":" in text and not text.lower().startswith("formid:"):
            left, right = text.split(":", 1)
            if left.strip():
                plugin_ref = left.strip()
                ref = right.strip()
    return plugin_ref, ref


def _localized_template_subrecord_paths(
    source_bytes: bytes,
    *,
    name: str,
    record: _records.RawRecord,
    subrecords: list[tuple[bytes, bytes]],
) -> dict[bytes, tuple[str, ...]]:
    """Return schema-localized string subrecords and paths for one record.

    Opens the source plugin bytes in bethkit and decodes the record as a
    localized plugin. Wire scalars with a schema string table identify the
    localized string subrecords; their subrecord index maps back to the raw
    source subrecord signature.
    """
    try:
        import bethkit as bk
    except Exception:
        return {}
    catalog = package = context = None
    try:
        with bk.Plugin.from_bytes(
            source_bytes, bk.Game.SKYRIM_SE, name=name
        ) as plugin:
            bk_record = plugin.find_record(int(record.form_id))
            if bk_record is None:
                return {}
            catalog = bk.SchemaCatalog.embedded()
            package = catalog.package(bk.Game.SKYRIM_SE)
            context = bk.SemanticContext(package)
            snapshot = context.snapshot(bk_record, localized=True)
            found: dict[bytes, list[str]] = {}

            def walk(value: Any) -> None:
                kind = getattr(value, "kind", None)
                if kind == "struct":
                    for child in getattr(value, "fields", ()) or ():
                        walk(child.value)
                    return
                if kind == "array":
                    for item in getattr(value, "items", ()) or ():
                        walk(item)
                    return
                if getattr(value, "string_table", None) is None:
                    return
                address = getattr(value, "address", None)
                index = getattr(address, "subrecord_index", None)
                if (
                    isinstance(index, bool)
                    or not isinstance(index, int)
                    or not 0 <= index < len(subrecords)
                ):
                    return
                signature = subrecords[index][0]
                paths = found.setdefault(signature, [])
                for candidate in (
                    str(getattr(address, "subrecord_path", "") or ""),
                    str(getattr(value, "schema_path", "") or ""),
                ):
                    if candidate and candidate not in paths:
                        paths.append(candidate)

            for field in snapshot.fields:
                walk(field.value)
            return {
                signature: tuple(paths)
                for signature, paths in found.items()
            }
    except Exception:
        return {}
    finally:
        for item in (context, package, catalog):
            if item is not None:
                try:
                    item.close()
                except Exception:
                    pass


def _filter_localized_template_subrecords(
    template: dict[str, Any],
    *,
    target_plugin: _records.ParsedPlugin,
) -> None:
    """Drop localized string subrecords when cloning into a non-localized plugin."""
    if not _is_localized_plugin(template["sourcePlugin"]):
        return
    if _is_localized_plugin(target_plugin):
        return
    subrecords = list(template.get("subrecords") or [])
    localized = _localized_template_subrecord_paths(
        template["sourceBytes"],
        name=template["sourceName"],
        record=template["record"],
        subrecords=subrecords,
    )
    if not localized:
        return
    present = {signature for signature, _payload in subrecords}
    drop = {signature for signature in localized if signature in present}
    if not drop:
        return
    filtered: list[tuple[bytes, bytes]] = []
    dropped_order: list[str] = []
    for signature, payload in subrecords:
        if signature in drop:
            signature_text = signature.decode("ascii", "replace").upper()
            if signature_text not in dropped_order:
                dropped_order.append(signature_text)
            continue
        filtered.append((signature, payload))
    if not dropped_order:
        return
    template["subrecords"] = filtered
    template["localizedSubrecordPaths"] = {
        signature.decode("ascii", "replace").upper(): list(paths)
        for signature, paths in localized.items()
        if signature in drop
    }
    template["droppedLocalizedSubrecords"] = dropped_order
    brief = template.get("brief")
    if isinstance(brief, dict):
        brief["droppedLocalizedSubrecords"] = list(dropped_order)


def _rewrite_dropped_localized_operations(
    operations: list[dict[str, Any]],
    template: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Turn schema set operations on dropped localized fields into inserts."""
    if not template or not template.get("droppedLocalizedSubrecords"):
        return operations
    path_map = template.get("localizedSubrecordPaths")
    if not isinstance(path_map, dict):
        return operations
    dropped_paths = [
        str(path)
        for paths in path_map.values()
        if isinstance(paths, (list, tuple))
        for path in paths
        if str(path)
    ]
    if not dropped_paths:
        return operations
    rewritten: list[dict[str, Any]] = []
    for item in operations:
        if not isinstance(item, dict):
            rewritten.append(item)
            continue
        op_value = item.get("op", item.get("operation"))
        if not isinstance(op_value, str) or op_value.strip().lower() != "set":
            rewritten.append(item)
            continue
        raw_spec = item.get("raw") if isinstance(item.get("raw"), dict) else None
        path_key = None
        target = item
        nested_key = (
            next((key for key in _field_edit.PATH_KEYS if key in raw_spec), None)
            if raw_spec is not None
            else None
        )
        top_key = next((key for key in _field_edit.PATH_KEYS if key in item), None)
        if nested_key is not None and top_key is None:
            path_key = nested_key
            target = raw_spec
        elif top_key is not None:
            path_key = top_key
        if path_key is None:
            rewritten.append(item)
            continue
        path_value = target.get(path_key)
        if not isinstance(path_value, str):
            rewritten.append(item)
            continue
        path = path_value.strip()
        if not any(
            path == dropped or path.startswith(dropped + "/")
            for dropped in dropped_paths
        ):
            rewritten.append(item)
            continue
        cloned = copy.deepcopy(item)
        if target is raw_spec and isinstance(cloned.get("raw"), dict):
            clone_target = cloned["raw"]
        else:
            clone_target = cloned
        op_key = "op" if "op" in clone_target or "operation" not in clone_target else "operation"
        clone_target[op_key] = "insert"
        if "occurrence" in clone_target:
            clone_target["occurrence"] = 0
        rewritten.append(cloned)
    return rewritten


def _load_template(
    template: Any,
    template_plugin: Any,
    *,
    target_name: str,
    target_path: Path,
    base_bytes: bytes,
    base_plugin: _records.ParsedPlugin,
    workspace: str | Path | None,
    lookup_record: Callable[[Any], Any] | None,
) -> dict[str, Any]:
    plugin_ref, ref = _parse_template_spec(template, template_plugin)
    source_name, source_bytes, source_plugin = _locate_plugin(
        plugin_ref,
        target_name=target_name,
        target_path=target_path,
        base_bytes=base_bytes,
        base_plugin=base_plugin,
        workspace=workspace,
    )
    try:
        source_record = _find_template_record(source_plugin, source_name, ref)
    except RecordCreateError as exc:
        if lookup_record is None or plugin_ref is not None:
            raise
        if exc.code != "template_not_found":
            raise
        # Fallback: resolve an EditorID through the active index and open its origin plugin.
        try:
            result = lookup_record(ref)
        except Exception:
            raise exc
        if not isinstance(result, dict):
            raise exc
        origin = result.get("origin")
        object_id = result.get("object_id")
        if origin is None or object_id is None:
            row = result.get("record") if isinstance(result.get("record"), dict) else None
            if row is not None:
                origin = row.get("origin", origin)
                object_id = row.get("object_id", object_id)
        if origin is None or object_id is None:
            raise exc
        try:
            object_int = int(object_id)
        except (TypeError, ValueError):
            raise exc
        source_name, source_bytes, source_plugin = _locate_plugin(
            str(origin),
            target_name=target_name,
            target_path=target_path,
            base_bytes=base_bytes,
            base_plugin=base_plugin,
            workspace=workspace,
        )
        source_record = _find_template_record(source_plugin, source_name, object_int)
    subrecords = _records._record_subrecords(source_record)
    key = (source_record.signature, source_record.form_id)
    schema_map = _records._schema_formids_for_records(
        source_bytes, name=source_name, wanted={key}
    ).get(key)
    template = {
        "sourceName": source_name,
        "sourceBytes": source_bytes,
        "sourcePlugin": source_plugin,
        "record": source_record,
        "subrecords": subrecords,
        "schemaFormIds": schema_map,
        "brief": {
            "sourcePlugin": source_name,
            "sourceFormId": hex32(source_record.form_id),
            "sourceEditorId": _records._record_editor_id(source_record),
            "sourceSignature": source_record.signature.decode("ascii", "replace"),
            "compressed": source_record.compressed,
        },
    }
    _filter_localized_template_subrecords(
        template, target_plugin=base_plugin
    )
    return template


def _check_template_slots(
    template: dict[str, Any],
    *,
    final_masters: list[str],
    target_name: str,
) -> None:
    source_plugin = template["sourcePlugin"]
    source_name = template["sourceName"]
    record = template["record"]
    schema_map = template.get("schemaFormIds")
    for slot in range(len(source_plugin.masters) + 1):
        origin = (
            source_plugin.masters[slot]
            if slot < len(source_plugin.masters)
            else source_name
        )
        if origin.lower() == source_name.lower() and source_name.lower() != target_name.lower():
            source_master_index = _records._master_index(final_masters, origin)
            if source_master_index is not None:
                if source_master_index == slot or not _records._record_may_reference_slot(
                    record, slot, schema_formids=schema_map
                ):
                    continue
                raise _error(
                    "Template record may contain a FormID reference to a master slot that "
                    "changes in the target plugin.",
                    "incompatible_masters",
                    reason="template_reference_slot_changes",
                    source=source_name,
                    target=target_name,
                    sourceSlot=slot,
                    slotOrigin=origin,
                    targetSlot=source_master_index,
                    signature=record.signature.decode("ascii", "replace"),
                    formId=hex32(record.form_id),
                )
            if _records._record_may_reference_slot(
                record, slot, schema_formids=schema_map
            ):
                raise _error(
                    "Template record may contain a FormID reference to its own source "
                    "plugin slot, which cannot be preserved in a new local record.",
                    "incompatible_masters",
                    reason="template_self_reference",
                    source=source_name,
                    target=target_name,
                    sourceSlot=slot,
                    signature=record.signature.decode("ascii", "replace"),
                    formId=hex32(record.form_id),
                )
            continue
        if origin.lower() == target_name.lower():
            new_slot = len(final_masters)
        else:
            index = _records._master_index(final_masters, origin)
            if index is None:
                raise _error(
                    f"Template record requires master {origin}, which is missing.",
                    "incompatible_masters",
                    reason="template_master_missing",
                    master=origin,
                    target=target_name,
                )
            new_slot = index
        if new_slot != slot and _records._record_may_reference_slot(
            record, slot, schema_formids=schema_map
        ):
            raise _error(
                "Template record may contain a FormID reference to a master slot that "
                "changes in the target plugin.",
                "incompatible_masters",
                reason="template_reference_slot_changes",
                source=source_name,
                target=target_name,
                sourceSlot=slot,
                slotOrigin=origin,
                targetSlot=new_slot,
                signature=record.signature.decode("ascii", "replace"),
                formId=hex32(record.form_id),
            )


def _need_master_callback(origin: str) -> None:
    raise _NeedMaster(origin)


def _add_required_master(
    final_masters: list[str], origin: str, target_name: str
) -> bool:
    text = str(origin or "").strip()
    if not text:
        return False
    if text.lower() == target_name.lower():
        return False
    if _records._master_index(final_masters, text) is not None:
        return False
    final_masters.append(text)
    return True


def _read_template_brief(template: dict[str, Any] | None) -> dict[str, Any] | None:
    return copy.deepcopy(template["brief"]) if template else None


def _collect_prior_symbols(
    symbolic_refs: list[Any],
) -> list[dict[str, Any]]:
    return [copy.deepcopy(entry) for entry in symbolic_refs if isinstance(entry, dict)]


def create_record(
    target: str | Path,
    *,
    signature: str | None = None,
    editor_id: str | None = None,
    form_id: str | int | None = None,
    template: Any = None,
    template_plugin: str | Path | None = None,
    subrecords: list[Any] | None = None,
    fields: list[dict[str, Any]] | None = None,
    operations: list[dict[str, Any]] | None = None,
    flags: int | None = None,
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
    _extra_groups: Callable[[int], list[_records.RawGroup]] | None = None,
    _record_placer: Callable[
        [_records.ParsedPlugin, _records.RawRecord, int], None
    ]
    | None = None,
    _template_specs_builder: Callable[
        [list[tuple[bytes, bytes]]], list[tuple[str, Any]]
    ]
    | None = None,
) -> dict[str, Any]:
    """Create a new local record from a template or raw subrecord list.

    The new record receives an unused local FormID, honors the 0x800-0xFFF
    limit for light plugins, and adds required masters from template or FormID
    references. Pass ``symbol`` (for example ``$cell``) to define a plan symbol
    that later field operations and raw payloads can reference. Pass ``plan_id``
    to compose several calls into one pending plan. The default returns a
    pending plan preview; ``apply=True`` applies it once after validation.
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
    if template is not None and subrecords is not None:
        raise _error(
            "Pass either template or subrecords, not both.",
            "conflicting_record_source",
        )
    if template is None and subrecords is None:
        raise _error(
            "Record creation requires a template or an explicit subrecords list.",
            "missing_record_source",
        )
    clean_editor_id = _normalize_editor_id(editor_id)
    clean_symbol = _normalize_symbol(symbol)
    field_operations: list[dict[str, Any]] = []
    if fields is not None:
        if not isinstance(fields, list):
            raise _error("fields must be a list of operation objects.", "invalid_operation")
        field_operations.extend(fields)
    if operations is not None:
        if not isinstance(operations, list):
            raise _error("operations must be a list of operation objects.", "invalid_operation")
        field_operations.extend(operations)
    extra_masters: list[str] = []
    if masters is not None:
        if not isinstance(masters, (list, tuple)):
            raise _error("masters must be a list of master plugin names.", "invalid_masters")
        for index, name in enumerate(masters):
            if not isinstance(name, str) or not name.strip() or "\x00" in name:
                raise _error(
                    f"Master name at index {index} is not a valid plugin file name.",
                    "invalid_masters",
                )
            extra_masters.append(name.strip())
    if subrecords is not None:
        subrecord_specs = _normalize_subrecords(subrecords)
    else:
        subrecord_specs = None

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

        allocation = allocate_local_form_id(
            base_plugin, target_name, requested=form_id
        )
        object_id = int(allocation["objectId"])

        template_info: dict[str, Any] | None = None
        if template is not None:
            template_info = _load_template(
                template,
                template_plugin,
                target_name=target_name,
                target_path=target_path,
                base_bytes=base_bytes,
                base_plugin=base_plugin,
                workspace=workspace,
                lookup_record=lookup_record,
            )
            template_info["_target_name"] = target_name
            template_signature = template_info["record"].signature.decode("ascii", "replace")
            default_signature = template_signature
            default_flags = int(template_info["record"].flags) & ~COMPRESSED_FLAG
            default_version = _record_form_version(template_info["record"])
        else:
            default_signature = None
            default_flags = 0
            default_version = DEFAULT_FORM_VERSION
        if signature is not None:
            final_signature_text = _normalize_signature(signature)
        elif default_signature is not None:
            final_signature_text = default_signature.upper()
        else:
            raise _error(
                "signature is required when creating a record from raw subrecords.",
                "invalid_signature",
            )
        if len(final_signature_text) != 4:
            raise _error("signature must be four ASCII characters.", "invalid_signature")
        final_signature = final_signature_text.encode("ascii")
        final_flags = _normalize_flags(flags, default_flags)
        final_form_version = _normalize_form_version(form_version, default_version)
        effective_field_operations = _rewrite_dropped_localized_operations(
            field_operations, template_info
        )

        final_masters = list(base_masters)
        for extra_master in extra_masters:
            if extra_master.lower() == target_name.lower():
                raise _error(
                    f"Plugin cannot list itself as a master: {extra_master}",
                    "invalid_masters",
                    master=extra_master,
                )
            if _records._master_index(final_masters, extra_master) is None:
                final_masters.append(extra_master)
        if template_info is not None:
            # Add the template plugin's masters in stable appended order.
            if template_info["sourceName"].lower() != target_name.lower():
                for master in template_info["sourcePlugin"].masters:
                    if _records._master_index(final_masters, master) is None:
                        final_masters.append(master)

        success: dict[str, Any] | None = None
        for _attempt in range(MAX_CREATE_ATTEMPTS):
            if template_info is not None:
                _check_template_slots(
                    template_info,
                    final_masters=final_masters,
                    target_name=target_name,
                )
            working = _records.parse_plugin_bytes(base_bytes, name=target_name)
            remapped: list[dict[str, Any]] = []
            old_self_slot = len(base_masters)
            new_self_slot = len(final_masters)
            if final_masters != base_masters:
                try:
                    remapped = _records._remap_existing_self_slot(
                        working,
                        old_self=old_self_slot,
                        new_self=new_self_slot,
                        target_name=target_name,
                        target_bytes=base_bytes,
                    )
                    _records._set_masters(working, final_masters)
                except EditingError:
                    raise
            new_raw_form_id = ((new_self_slot & 0xFF) << 24) | object_id
            attempt_symbols = _remapped_symbol_entries(
                symbolic_refs, old_self_slot, new_self_slot
            )
            usage_list: list[dict[str, Any]] = []
            if clean_symbol is not None:
                attempt_symbols.append(
                    {
                        "symbol": clean_symbol,
                        "formId": hex32(new_raw_form_id),
                        "rawFormId": new_raw_form_id,
                        "objectId": hex24(object_id),
                        "signature": final_signature_text,
                        "editorId": clean_editor_id,
                        "origin": target_name,
                        "plugin": target_name,
                    }
                )
            symbol_resolver = _field_edit._make_symbol_resolver(
                attempt_symbols, usage_list
            )
            try:
                specs_to_resolve: list[dict[str, Any]] | None = None
                if template_info is not None:
                    if _template_specs_builder is not None:
                        built_specs = _template_specs_builder(
                            list(template_info["subrecords"])
                        )
                        specs_to_resolve = _normalize_subrecords(
                            [
                                {"signature": signature, "payload": payload}
                                for signature, payload in built_specs
                            ]
                        )
                    else:
                        raw_subrecords = list(template_info["subrecords"])
                else:
                    assert subrecord_specs is not None
                    specs_to_resolve = subrecord_specs
                if specs_to_resolve is not None:
                    # Resolve raw FormID payloads against the base draft with final masters.
                    working_draft_bytes = _records.ParsedPlugin.to_bytes(working)
                    resolver_plugin = _field_edit._open_plugin(
                        working_draft_bytes, target_name
                    )
                    try:
                        raw_form_ids = _field_edit._FormIdResolver(
                            plugin=resolver_plugin,
                            plugin_name=target_name,
                            masters=final_masters,
                            lookup=resolve_form_id,
                            symbol_resolver=symbol_resolver,
                            ensure_master=_need_master_callback,
                        )

                        def raw_payload_resolver(value: Any) -> int:
                            raw, _resolution = raw_form_ids.resolve(value)
                            return raw

                        raw_subrecords = _resolve_subrecord_specs(
                            specs_to_resolve, raw_payload_resolver
                        )
                    finally:
                        resolver_plugin.close()
                raw_subrecords = _apply_editor_id(raw_subrecords, clean_editor_id)
                payload = _build_record_payload(raw_subrecords)
                new_record = _records.RawRecord(
                    signature=final_signature,
                    flags=final_flags,
                    form_id=new_raw_form_id,
                    header_tail=_header_tail(final_form_version),
                    data=payload,
                )
                if _record_placer is not None:
                    _record_placer(working, new_record, new_raw_form_id)
                else:
                    group = _records._find_or_create_group(
                        working.children,
                        label=final_signature,
                        group_type=0,
                        rest=b"\x00" * 8,
                    )
                    group.children.append(new_record)
                    if _extra_groups is not None:
                        group.children.extend(_extra_groups(new_raw_form_id))
                _records._set_num_records(working)
                draft_bytes = working.to_bytes()
                try:
                    edit_result = _field_edit.apply_record_operations_bytes(
                        draft_bytes,
                        target_name=target_name,
                        raw_form_id=new_raw_form_id,
                        masters=final_masters,
                        operations=effective_field_operations,
                        lookup=resolve_form_id,
                        symbol_resolver=symbol_resolver,
                        ensure_master=_need_master_callback,
                    )
                except _NeedMaster as exc:
                    if _add_required_master(final_masters, exc.origin, target_name):
                        continue
                    raise _error(
                        f"Required master {exc.origin} could not be added.",
                        "form_id_missing_master",
                        origin=exc.origin,
                    ) from exc
            except _NeedMaster as exc:
                if _add_required_master(final_masters, exc.origin, target_name):
                    continue
                raise _error(
                    f"Required master {exc.origin} could not be added.",
                    "form_id_missing_master",
                    origin=exc.origin,
                ) from exc
            success = {
                "editResult": edit_result,
                "draftBytes": edit_result["draftBytes"],
                "remapped": remapped,
                "usageList": usage_list,
                "newRawFormId": new_raw_form_id,
                "oldSelfSlot": old_self_slot,
                "newSelfSlot": new_self_slot,
                "attemptSymbols": attempt_symbols,
            }
            break
        if success is None:
            raise _error(
                "Record creation did not converge while resolving required masters.",
                "record_create_failed",
                targetPath=str(target_path),
            )

        final_draft = success["draftBytes"]
        new_raw_form_id = int(success["newRawFormId"])
        old_self_slot = int(success["oldSelfSlot"])
        new_self_slot = int(success["newSelfSlot"])
        remapped = list(success["remapped"])
        usage_list = list(success["usageList"])
        edit_result = success["editResult"]
        final_record_identity = edit_result["record"]
        final_editor_id = final_record_identity.get("editorId")
        added_masters = list(final_masters[len(base_masters):])

        if final_masters != base_masters:
            _remap_plan_entries(
                allocations,
                symbolic_refs,
                prior_operations,
                old_self_slot,
                new_self_slot,
            )

        allocation_entry = {
            "formId": hex32(new_raw_form_id),
            "rawFormId": new_raw_form_id,
            "objectId": hex24(object_id),
            "origin": target_name,
            "plugin": target_name,
            "signature": final_signature_text,
            "editorId": final_editor_id,
            "symbol": clean_symbol,
            "source": "template" if template_info is not None else "raw",
            "template": _read_template_brief(template_info),
        }
        allocations.append(allocation_entry)
        if clean_symbol is not None:
            symbolic_entry = {
                "symbol": clean_symbol,
                "formId": hex32(new_raw_form_id),
                "rawFormId": new_raw_form_id,
                "objectId": hex24(object_id),
                "signature": final_signature_text,
                "editorId": final_editor_id,
                "plugin": target_name,
                "origin": target_name,
                "references": [],
            }
            symbolic_refs.append(symbolic_entry)
        _field_edit._append_symbol_references(
            symbolic_refs, usage_list, kind="record_create"
        )

        record_info = {
            "signature": final_signature_text,
            "formId": hex32(new_raw_form_id),
            "rawFormId": new_raw_form_id,
            "origin": target_name,
            "objectId": hex24(object_id),
            "editorId": final_editor_id,
            "flags": final_flags,
            "formVersion": final_form_version,
            "compressed": False,
            "symbol": clean_symbol,
            "source": "template" if template_info is not None else "raw",
            "template": _read_template_brief(template_info),
        }
        final_count = _records._count_records(
            _records.parse_plugin_bytes(final_draft, name=target_name).children
        )
        operation_entry = {
            "op": "record_create",
            "signature": record_info["signature"],
            "formId": record_info["formId"],
            "rawFormId": record_info["rawFormId"],
            "origin": target_name,
            "objectId": record_info["objectId"],
            "editorId": final_editor_id,
            "symbol": clean_symbol,
            "source": record_info["source"],
            "template": _read_template_brief(template_info),
            "fields": _field_edit._json_safe_operations(effective_field_operations),
            "addedMasters": added_masters,
        }
        report = {
            "action": "record_create",
            "mode": record_info["source"],
            "targetPath": str(target_path),
            "plugin": target_name,
            "record": record_info,
            "signature": final_signature_text,
            "formId": record_info["formId"],
            "rawFormId": new_raw_form_id,
            "editorId": final_editor_id,
            "symbol": clean_symbol,
            "template": _read_template_brief(template_info),
            "mastersBefore": base_masters,
            "mastersAfter": list(final_masters),
            "addedMasters": added_masters,
            "remappedSelfRecords": remapped,
            "formIdAllocations": allocations,
            "symbolicReferences": symbolic_refs,
            "fieldOperations": edit_result["operations"],
            "operationCount": len(edit_result["operations"]),
            "recordCountBefore": base_count,
            "recordCountAfter": final_count,
            "schemaDecoded": bool(edit_result["schemaDecoded"]),
            "schemaError": edit_result["schemaError"],
            "schemaWarnings": list(edit_result["schemaWarnings"]),
            "schemaFindings": list(edit_result["schemaFindings"]),
            "warnings": list(edit_result["schemaWarnings"]),
            "summary": [
                item["summary"] for item in edit_result["operations"]
            ],
        }
        metadata["recordCreate"] = report
        combined_operations = list(prior_operations) + [operation_entry]
        record_label = f"{final_signature_text} {hex32(new_raw_form_id)}"
        if final_editor_id:
            record_label += f" ({final_editor_id})"

        def decorate(preview: dict[str, Any], combined: dict[str, Any]) -> None:
            report["validation"] = combined
            preview["recordCreate"] = report
            original_summary = preview.get("summary") or ""
            summary = f"Create {record_label} from {record_info['source']}"
            if clean_symbol:
                summary += f" as {clean_symbol}"
            if added_masters:
                summary += f"; added masters {', '.join(added_masters)}"
            if edit_result["operations"]:
                summary += "; fields: " + " | ".join(report["summary"])
            preview["summary"] = f"{original_summary} {summary}.".strip()
            preview["recordSummary"] = report["summary"]
            preview["validation"] = combined

        if existing_plan is not None:
            result = append_plan_step(
                plan_id,
                target_path=target_path,
                draft_bytes=final_draft,
                operations=combined_operations,
                masters=final_masters,
                form_id_allocations=allocations,
                symbolic_references=symbolic_refs,
                metadata=metadata,
                extra_findings=list(edit_result["schemaFindings"]),
                preview_update=decorate,
                home=home,
                workspace=workspace,
                apply=apply,
                force=force,
            )
        else:
            plan = create_plan(
                target_path,
                draft_bytes=final_draft,
                operations=combined_operations,
                masters=final_masters,
                form_id_allocations=allocations,
                symbolic_references=symbolic_refs,
                metadata=metadata,
                home=home,
                workspace=workspace,
            )
            base_findings = list((plan.get("validation") or {}).get("findings") or [])
            combined_validation = validation_result(
                base_findings + list(edit_result["schemaFindings"])
            )
            preview = dict(plan.get("preview") or {})
            decorate(preview, combined_validation)
            updated = update_plan(
                plan["planId"],
                preview=preview,
                validation=combined_validation,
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
                    update_plan(plan["planId"], validation=combined_validation, home=home)
                except Exception:
                    pass
                applied["validation"] = combined_validation
                result = applied
            else:
                result = updated

        result = dict(result)
        result.update(
            {
                "action": "record_create",
                "targetPath": str(target_path),
                "record": record_info,
                "signature": record_info["signature"],
                "formId": record_info["formId"],
                "rawFormId": new_raw_form_id,
                "origin": target_name,
                "objectId": record_info["objectId"],
                "editorId": final_editor_id,
                "symbol": clean_symbol,
                "source": record_info["source"],
                "template": _read_template_brief(template_info),
                "mastersBefore": base_masters,
                "mastersAfter": list(final_masters),
                "addedMasters": added_masters,
                "remappedSelfRecords": remapped,
                "recordCreate": report,
                "fieldOperations": edit_result["operations"],
                "operationResults": edit_result["operations"],
                "schemaWarnings": list(edit_result["schemaWarnings"]),
                "schemaFindings": list(edit_result["schemaFindings"]),
                "formIdAllocations": allocations,
                "symbolicReferences": symbolic_refs,
                "recordCountBefore": base_count,
                "recordCountAfter": final_count,
            }
        )
        return result


record_create = create_record


def resolve_plan_for_apply(
    plan: dict[str, Any],
    draft: bytes,
    *,
    target_path: Path,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> bytes:
    """Resolve and verify plan FormID allocations and symbols during apply."""
    allocations = plan.get("formIdAllocations") or []
    symbolic_refs = plan.get("symbolicReferences") or []
    if not allocations and not symbolic_refs:
        return draft
    target_name = Path(plan.get("targetPath") or target_path).name
    try:
        parsed = _records.parse_plugin_bytes(draft, name=target_name)
    except EditingError as exc:
        raise _error(
            f"Plan draft could not be parsed before apply: {exc.message}",
            "draft_verification_failed",
            planId=plan.get("planId"),
        ) from exc
    records = _records._iter_records(parsed.children)
    by_raw: dict[int, list[_records.RawRecord]] = {}
    for record in records:
        by_raw.setdefault(record.form_id, []).append(record)
    allocation_by_symbol: dict[str, dict[str, Any]] = {}
    allocated_raw_ids: set[int] = set()
    light = _is_light_plugin(parsed, target_name)
    target_records: list[_records.RawRecord] = []
    target_masters: list[str] = []
    if target_path.is_file():
        try:
            target_parsed = _records.parse_plugin_bytes(
                target_path.read_bytes(), name=target_name
            )
            target_masters = list(target_parsed.masters)
            target_records = _records._iter_records(target_parsed.children)
        except Exception:
            target_records = []
    target_raw_ids: set[int] = set()
    deleted_raw_ids: set[int] = set()
    for operation in plan.get("operations") or []:
        if not isinstance(operation, dict) or operation.get("op") != "delete_record":
            continue
        raw = _entry_raw_form_id(operation)
        if raw is not None:
            deleted_raw_ids.add(raw)
    for record in target_records:
        if _records._record_origin(record.form_id, target_masters, target_name)[0].lower() == target_name.lower():
            if record.form_id not in deleted_raw_ids:
                target_raw_ids.add(record.form_id)
    for allocation in allocations:
        if not isinstance(allocation, dict):
            continue
        raw = _entry_raw_form_id(allocation)
        if raw is None:
            raise _error(
                "Plan contains a FormID allocation without a valid FormID.",
                "invalid_form_id_allocation",
                planId=plan.get("planId"),
            )
        if raw in allocated_raw_ids:
            raise _error(
                f"Plan allocates FormID {hex32(raw)} more than once.",
                "form_id_collision",
                planId=plan.get("planId"),
                formId=hex32(raw),
            )
        allocated_raw_ids.add(raw)
        high = (raw >> 24) & 0xFF
        if high != len(parsed.masters):
            raise _error(
                f"Plan allocation {hex32(raw)} does not match the draft self slot "
                f"0x{len(parsed.masters):02X}.",
                "form_id_allocation_stale",
                planId=plan.get("planId"),
                formId=hex32(raw),
                selfSlot=len(parsed.masters),
            )
        if light and not (LIGHT_OBJECT_MIN <= (raw & 0xFFFFFF) <= LIGHT_OBJECT_MAX):
            raise _error(
                f"Plan allocation {hex32(raw)} is outside the light plugin range "
                "0x800-0xFFF.",
                "light_form_id_out_of_range",
                planId=plan.get("planId"),
                formId=hex32(raw),
            )
        matches = by_raw.get(raw, [])
        if not matches:
            raise _error(
                f"Plan allocation {hex32(raw)} is missing from the staged draft.",
                "draft_verification_failed",
                planId=plan.get("planId"),
                formId=hex32(raw),
                reason="missing_allocated_record",
            )
        expected_signature = str(allocation.get("signature") or "").upper()
        if expected_signature and not any(
            record.signature.decode("ascii", "replace").upper() == expected_signature
            for record in matches
        ):
            raise _error(
                f"Plan allocation {hex32(raw)} does not match the staged record signature.",
                "draft_verification_failed",
                planId=plan.get("planId"),
                formId=hex32(raw),
                signature=expected_signature,
            )
        if raw in target_raw_ids:
            raise _error(
                f"Plan allocation {hex32(raw)} collides with an existing record in "
                f"{target_name}.",
                "form_id_collision",
                planId=plan.get("planId"),
                formId=hex32(raw),
                plugin=target_name,
            )
        symbol = allocation.get("symbol")
        if isinstance(symbol, str) and symbol.strip():
            allocation_by_symbol[symbol.strip()] = allocation
            allocation["resolved"] = True

    for entry in symbolic_refs:
        if not isinstance(entry, dict):
            continue
        symbol = str(entry.get("symbol") or "").strip()
        if not symbol:
            continue
        allocation = allocation_by_symbol.get(symbol)
        if allocation is None and _entry_raw_form_id(entry) is None:
            raise _error(
                f"Plan symbol {symbol} has no allocated FormID.",
                "unknown_symbol",
                planId=plan.get("planId"),
                symbol=symbol,
            )
        if allocation is not None:
            raw = _entry_raw_form_id(allocation)
            assert raw is not None
            _set_entry_raw_form_id(entry, raw)
            for key in ("signature", "editorId", "origin", "plugin", "objectId"):
                if entry.get(key) is None and allocation.get(key) is not None:
                    entry[key] = allocation[key]
            entry["symbol"] = symbol
        raw = _entry_raw_form_id(entry)
        assert raw is not None
        if raw not in by_raw:
            raise _error(
                f"Plan symbol {symbol} resolves to {hex32(raw)}, which is missing from "
                "the staged draft.",
                "draft_verification_failed",
                planId=plan.get("planId"),
                symbol=symbol,
                formId=hex32(raw),
            )
        entry["resolved"] = True
        references = entry.get("references")
        if isinstance(references, list):
            for reference in references:
                if not isinstance(reference, dict):
                    continue
                if _entry_raw_form_id(reference) is None:
                    _set_entry_raw_form_id(reference, raw)
                reference["resolved"] = True
    return draft


__all__ = [
    "RecordCreateError",
    "allocate_local_form_id",
    "create_record",
    "record_create",
    "resolve_plan_for_apply",
]
