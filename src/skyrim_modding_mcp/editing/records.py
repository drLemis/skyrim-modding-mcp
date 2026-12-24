"""Raw plugin record rewrite helpers for override copy and record delete.

bethkit reads plugins and validates them, but its patcher can only replace an
existing record with the same FormID and signature. Override copy and delete
must also add or remove records and rebuild group sizes and headers. This
module parses the raw plugin tree, preserves unknown headers and group
hierarchy bytes, and stages the rewrite through the editing core.
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .. import config
from ..ids import parse_form_id
from .errors import EditingError
from .paths import EDIT_LOCK, resolve_target_path, workspace_dir
from .plugins import OFFICIAL_MASTERS, PluginError
from .preview import register_preview_helper
from .service import append_plan_step, load_pending_plan, submit_edit
from .store import read_draft
from .validation import PLUGIN_SUFFIXES

HEADER_MAGIC = b"TES4"
GROUP_MAGIC = b"GRUP"
HEADER_SIZE = 24
COMPRESSED_FLAG = 0x00040000
FORMID_GROUP_TYPES = frozenset({1, 6, 7, 8, 9, 10})
TEXT_SUBRECORDS = frozenset({b"EDID", b"FULL", b"MODL", b"ICON"})
PREVIEW_RECORD_LIMIT = 50
# Skyrim loads top-level record groups in canonical form-type order. Records in
# groups that appear before CELL/WRLD (such as CONT and DOOR) must be written
# before cells so references inside cells can resolve bases defined in the same
# plugin.
TOP_LEVEL_GROUP_ORDER = (
    "GMST", "KYWD", "LCRT", "AACT", "TXST", "GLOB", "CLAS", "FACT", "HDPT",
    "HAIR", "EYES", "RACE", "SOUN", "ASPC", "MGEF", "SCPT", "LTEX", "ENCH",
    "SPEL", "SCRL", "ACTI", "TACT", "ARMO", "BOOK", "CONT", "DOOR", "INGR",
    "LIGH", "MISC", "APPA", "STAT", "SCOL", "MSTT", "PWAT", "GRAS", "TREE",
    "CLDC", "FLOR", "FURN", "WEAP", "AMMO", "NPC_", "LVLN", "KEYM", "ALCH",
    "IDLM", "COBJ", "PROJ", "HAZD", "SLGM", "LVLI", "WTHR", "CLMT", "SPGD",
    "RFCT", "REGN", "NAVI", "CELL", "WRLD", "DIAL", "QUST", "IDLE", "PACK",
    "CSTY", "LSCR", "LVSP", "ANIO", "WATR", "EFSH", "EXPL", "DEBR", "IMGS",
    "IMAD", "FLST", "PERK", "BPTD", "ADDN", "AVIF", "CAMS", "CPTH", "VTYP",
    "MATT", "IPCT", "IPDS", "ARMA", "ECZN", "LCTN", "MESG", "RGDL", "DOBJ",
    "LGTM", "MUSC", "FSTP", "FSTS", "SMBN", "SMQN", "SMEN", "DLBR", "MUST",
    "DLVW", "WOOP", "SHOU", "EQUP", "RELA", "SCEN", "ASTP", "OTFT", "ARTO",
    "MATO", "MOVT", "SNDR", "DUAL", "SNCT", "SOPM", "COLL", "CLFM", "REVB",
)
_TOP_LEVEL_GROUP_RANK = {
    signature.encode("ascii"): index
    for index, signature in enumerate(TOP_LEVEL_GROUP_ORDER)
}


def _top_level_sort_key(node: RawRecord | RawGroup) -> tuple[int, int, bytes]:
    if isinstance(node, RawGroup):
        rank = _TOP_LEVEL_GROUP_RANK.get(node.label)
        if rank is not None:
            return (0, rank, b"")
        return (1, 0, bytes(node.label))
    return (2, 0, bytes(node.signature))


@dataclass
class RawRecord:
    """One raw record with its original header fields and payload bytes."""

    signature: bytes
    flags: int
    form_id: int
    header_tail: bytes
    data: bytes

    @property
    def compressed(self) -> bool:
        return bool(self.flags & COMPRESSED_FLAG)

    def to_bytes(self) -> bytes:
        return (
            struct.pack(
                "<4sIII",
                self.signature,
                len(self.data),
                self.flags,
                self.form_id,
            )
            + self.header_tail
            + self.data
        )

    def copy_with_form_id(self, form_id: int) -> RawRecord:
        return RawRecord(
            signature=self.signature,
            flags=self.flags,
            form_id=form_id,
            header_tail=bytes(self.header_tail),
            data=bytes(self.data),
        )


@dataclass
class RawGroup:
    """One raw GRUP node that keeps its label, type, and trailing header bytes."""

    label: bytes
    group_type: int
    rest: bytes
    children: list[RawRecord | RawGroup] = field(default_factory=list)

    def to_bytes(self) -> bytes:
        body = b"".join(child.to_bytes() for child in self.children)
        return (
            GROUP_MAGIC
            + struct.pack("<I", HEADER_SIZE + len(body))
            + self.label
            + struct.pack("<I", self.group_type)
            + self.rest
            + body
        )


@dataclass
class ParsedPlugin:
    """Raw parsed plugin with editable TES4 subrecords and the record tree."""

    header_attrs: bytes
    subrecords: list[tuple[bytes, bytes]]
    children: list[RawRecord | RawGroup]
    masters: list[str]
    name: str | None = None

    def to_bytes(self) -> bytes:
        subdata = b"".join(
            signature + struct.pack("<H", len(payload)) + payload
            for signature, payload in self.subrecords
        )
        header = (
            HEADER_MAGIC
            + struct.pack("<I", len(subdata))
            + self.header_attrs
            + subdata
        )
        body = b"".join(
            child.to_bytes()
            for child in sorted(self.children, key=_top_level_sort_key)
        )
        return header + body


def parse_subrecords(blob: bytes) -> list[tuple[bytes, bytes]]:
    """Parse a record payload into (signature, payload) subrecords.

    Handles extended subrecords: an ``XXXX`` header with a 4-byte payload
    length followed by a size-zero header for the real signature and its
    payload. bethkit writes this form automatically above 65535 bytes.
    """
    result: list[tuple[bytes, bytes]] = []
    position = 0
    length = len(blob)
    while position < length:
        if position + 6 > length:
            raise PluginError(
                "Truncated subrecord header in plugin record.",
                code="invalid_plugin",
            )
        signature = blob[position : position + 4]
        size = struct.unpack_from("<H", blob, position + 4)[0]
        if signature == b"XXXX" and size == 4:
            if position + 16 > length:
                raise PluginError(
                    "Truncated extended subrecord header in plugin record.",
                    code="invalid_plugin",
                )
            extended_size = struct.unpack_from("<I", blob, position + 6)[0]
            next_signature = bytes(blob[position + 10 : position + 14])
            next_size = struct.unpack_from("<H", blob, position + 14)[0]
            if next_size != 0:
                raise PluginError(
                    "Extended subrecord is missing a size-zero header.",
                    code="invalid_plugin",
                )
            data_start = position + 16
            end = data_start + extended_size
            if end > length:
                raise PluginError(
                    "Extended subrecord size is larger than the record payload.",
                    code="invalid_plugin",
                )
            result.append((next_signature, blob[data_start:end]))
            position = end
            continue
        end = position + 6 + size
        if end > length:
            raise PluginError(
                "Subrecord size is larger than the record payload.",
                code="invalid_plugin",
            )
        result.append((signature, blob[position + 6 : end]))
        position = end
    return result


def _parse_children(data: bytes, start: int, end: int) -> list[RawRecord | RawGroup]:
    children: list[RawRecord | RawGroup] = []
    position = start
    while position < end:
        if position + HEADER_SIZE > end:
            raise PluginError(
                "Truncated record or group header in plugin.",
                code="invalid_plugin",
            )
        signature = data[position : position + 4]
        size = struct.unpack_from("<I", data, position + 4)[0]
        if signature == GROUP_MAGIC:
            if size < HEADER_SIZE or position + size > end:
                raise PluginError(
                    "Invalid group size in plugin.",
                    code="invalid_plugin",
                )
            header = data[position : position + HEADER_SIZE]
            label = bytes(header[8:12])
            group_type = struct.unpack_from("<I", header, 12)[0]
            rest = bytes(header[16:24])
            nested = _parse_children(data, position + HEADER_SIZE, position + size)
            children.append(
                RawGroup(
                    label=label,
                    group_type=group_type,
                    rest=rest,
                    children=nested,
                )
            )
            position += size
            continue
        if signature == HEADER_MAGIC:
            raise PluginError(
                "Unexpected nested TES4 header in plugin.",
                code="invalid_plugin",
            )
        total = HEADER_SIZE + size
        if position + total > end:
            raise PluginError(
                "Invalid record size in plugin.",
                code="invalid_plugin",
            )
        flags = struct.unpack_from("<I", data, position + 8)[0]
        form_id = struct.unpack_from("<I", data, position + 12)[0]
        tail = bytes(data[position + 16 : position + HEADER_SIZE])
        payload = bytes(data[position + HEADER_SIZE : position + total])
        children.append(
            RawRecord(
                signature=bytes(signature),
                flags=flags,
                form_id=form_id,
                header_tail=tail,
                data=payload,
            )
        )
        position += total
    return children


def parse_plugin_bytes(data: bytes, *, name: str | None = None) -> ParsedPlugin:
    """Parse plugin bytes into a raw tree that preserves headers and groups."""
    raw = bytes(data)
    if len(raw) < HEADER_SIZE or raw[:4] != HEADER_MAGIC:
        raise PluginError(
            "Plugin bytes do not start with a TES4 header.",
            code="invalid_plugin",
        )
    header_size = struct.unpack_from("<I", raw, 4)[0]
    header_end = HEADER_SIZE + header_size
    if header_end > len(raw):
        raise PluginError(
            "TES4 header size is larger than the plugin data.",
            code="invalid_plugin",
        )
    header_attrs = bytes(raw[8:HEADER_SIZE])
    subrecords = parse_subrecords(raw[HEADER_SIZE:header_end])
    masters = [
        payload.rstrip(b"\x00").decode("utf-8", "replace")
        for signature, payload in subrecords
        if signature == b"MAST"
    ]
    children = _parse_children(raw, header_end, len(raw))
    return ParsedPlugin(
        header_attrs=header_attrs,
        subrecords=subrecords,
        children=children,
        masters=masters,
        name=name,
    )


def _count_records(children: list[RawRecord | RawGroup]) -> int:
    count = 0
    for child in children:
        if isinstance(child, RawGroup):
            count += _count_records(child.children)
        else:
            count += 1
    return count


def _set_num_records(plugin: ParsedPlugin) -> None:
    count = _count_records(plugin.children)
    updated: list[tuple[bytes, bytes]] = []
    for signature, payload in plugin.subrecords:
        if signature == b"HEDR" and len(payload) >= 8:
            buffer = bytearray(payload)
            struct.pack_into("<I", buffer, 4, count)
            payload = bytes(buffer)
        updated.append((signature, payload))
    plugin.subrecords = updated


def _set_masters(plugin: ParsedPlugin, masters: list[str]) -> None:
    """Rewrite MAST/DATA pairs while preserving other TES4 subrecord order."""
    original = list(plugin.subrecords)
    first_mast = next(
        (index for index, (signature, _) in enumerate(original) if signature == b"MAST"),
        None,
    )
    filtered = [
        item
        for item in original
        if item[0] not in (b"MAST", b"DATA")
    ]
    if first_mast is None:
        insert_at = 0
        for index, (signature, _) in enumerate(filtered):
            if signature == b"HEDR":
                insert_at = index + 1
                break
    else:
        insert_at = sum(
            1
            for index, (signature, _) in enumerate(original)
            if index < first_mast and signature not in (b"MAST", b"DATA")
        )
    pairs: list[tuple[bytes, bytes]] = []
    for master in masters:
        pairs.append((b"MAST", master.encode("utf-8") + b"\x00"))
        pairs.append((b"DATA", b"\x00" * 8))
    plugin.subrecords = filtered[:insert_at] + pairs + filtered[insert_at:]
    plugin.masters = list(masters)


def _master_index(masters: list[str], name: str) -> int | None:
    key = name.lower()
    for index, master in enumerate(masters):
        if master.lower() == key:
            return index
    return None


def _record_origin(
    raw_form_id: int, masters: list[str], plugin_name: str
) -> tuple[str, int]:
    high = (raw_form_id >> 24) & 0xFF
    if high < len(masters):
        origin = masters[high]
    else:
        origin = plugin_name
    return origin, raw_form_id & 0xFFFFFF


def _decompress_record(record: RawRecord) -> bytes:
    if not record.compressed:
        return record.data
    if len(record.data) < 4:
        raise PluginError(
            "Compressed record data is shorter than its size prefix.",
            code="invalid_plugin",
            signature=record.signature.decode("ascii", "replace"),
            formId=record.form_id,
        )
    expected = struct.unpack_from("<I", record.data, 0)[0]
    try:
        payload = zlib.decompress(record.data[4:])
    except zlib.error as exc:
        raise PluginError(
            f"Compressed record data could not be decompressed: {exc}",
            code="invalid_plugin",
            signature=record.signature.decode("ascii", "replace"),
            formId=record.form_id,
        ) from exc
    if len(payload) != expected:
        raise PluginError(
            "Compressed record size does not match the declared size.",
            code="invalid_plugin",
            signature=record.signature.decode("ascii", "replace"),
            formId=record.form_id,
        )
    return payload


def _record_subrecords(record: RawRecord) -> list[tuple[bytes, bytes]]:
    return parse_subrecords(_decompress_record(record))


def _record_editor_id(record: RawRecord) -> str | None:
    try:
        subrecords = _record_subrecords(record)
    except Exception:
        return None
    for signature, payload in subrecords:
        if signature == b"EDID":
            return payload.rstrip(b"\x00").decode("utf-8", "replace")
    return None


def _entry_raw_matches(entry: dict[str, Any], raw_form_id: int) -> bool:
    raw = entry.get("rawFormId")
    if isinstance(raw, int) and not isinstance(raw, bool):
        if (raw & 0xFFFFFFFF) == raw_form_id:
            return True
    value = entry.get("formId")
    if isinstance(value, str):
        try:
            return (_parse_record_form_id(value) & 0xFFFFFFFF) == raw_form_id
        except Exception:
            return False
    return False


def _collect_typed_formids(value: Any, out: list[int], depth: int = 0) -> None:
    import bethkit as bk

    if depth > 16:
        return
    if isinstance(value, bk.TypedFormId):
        try:
            out.append(int(value.raw))
        except Exception:
            pass
        return
    if isinstance(value, bk.NamedField):
        _collect_typed_formids(value.value, out, depth + 1)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _collect_typed_formids(item, out, depth + 1)
        return
    if isinstance(value, dict):
        for item in value.values():
            _collect_typed_formids(item, out, depth + 1)
        return
    if hasattr(value, "model_dump") and not isinstance(
        value, (str, int, float, bool, bytes, bytearray, type(None))
    ):
        try:
            _collect_typed_formids(value.model_dump(), out, depth + 1)
        except Exception:
            pass


def _schema_formids_for_records(
    data: bytes,
    *,
    name: str,
    wanted: set[tuple[bytes, int]],
) -> dict[tuple[bytes, int], list[int] | None]:
    """Decode selected records with bethkit and collect typed FormID values."""
    result: dict[tuple[bytes, int], list[int] | None] = {
        key: None for key in wanted
    }
    if not wanted:
        return result
    try:
        import bethkit as bk

        with bk.Plugin.from_bytes(data, bk.Game.SKYRIM_SE, name=name) as plugin:
            catalog = bk.SchemaCatalog.embedded()
            package = catalog.package(bk.Game.SKYRIM_SE)
            with bk.SemanticContext(package) as context:
                def walk(groups: Any) -> None:
                    for group in groups:
                        for child in group:
                            if isinstance(child, bk.Group):
                                walk([child])
                                continue
                            key = (bytes(child.signature), int(child.form_id))
                            if key not in wanted:
                                continue
                            values: list[int] = []
                            try:
                                view = context.view(
                                    child, localized=bool(plugin.is_localized)
                                )
                                try:
                                    _collect_typed_formids(view.fields(), values)
                                finally:
                                    view.close()
                                result[key] = values
                            except Exception:
                                result[key] = None

                walk(list(plugin.groups))
    except Exception:
        return result
    return result


def _record_may_reference_slot(
    record: RawRecord,
    slot: int,
    *,
    schema_formids: list[int] | None,
) -> bool:
    """Return True when a record may reference a FormID master slot.

    Schema-decoded typed FormID values give an exact check. VMAD subrecords
    are treated as references because their object values use a custom wire
    layout. Records that the schema cannot decode are treated conservatively
    when they contain subrecords that are not plain text.
    """
    try:
        subrecords = _record_subrecords(record)
    except Exception:
        return True
    has_vmad = any(signature == b"VMAD" for signature, _ in subrecords)
    if schema_formids is not None:
        if has_vmad:
            return True
        return any(
            value and ((value >> 24) & 0xFF) == slot
            for value in schema_formids
        )
    # Schema decode failed: block only when non-text payload exists.
    return has_vmad or any(
        signature not in TEXT_SUBRECORDS for signature, _ in subrecords
    )


def _iter_groups(
    children: list[RawRecord | RawGroup],
) -> list[RawGroup]:
    groups: list[RawGroup] = []
    for child in children:
        if isinstance(child, RawGroup):
            groups.append(child)
            groups.extend(_iter_groups(child.children))
    return groups


def _iter_records(
    children: list[RawRecord | RawGroup],
) -> list[RawRecord]:
    records: list[RawRecord] = []
    for child in children:
        if isinstance(child, RawGroup):
            records.extend(_iter_records(child.children))
        else:
            records.append(child)
    return records


def _find_source_record(
    plugin: ParsedPlugin,
    *,
    raw_form_id: int,
    signature: bytes | None,
    plugin_name: str,
) -> tuple[RawRecord, list[RawGroup], list[RawRecord | RawGroup], int]:
    matches: list[
        tuple[RawRecord, list[RawGroup], list[RawRecord | RawGroup], int]
    ] = []

    def walk(
        children: list[RawRecord | RawGroup],
        groups: list[RawGroup],
    ) -> None:
        for index, child in enumerate(children):
            if isinstance(child, RawGroup):
                walk(child.children, groups + [child])
            elif child.form_id == raw_form_id and (
                signature is None or child.signature == signature
            ):
                matches.append((child, list(groups), children, index))

    walk(plugin.children, [])
    if not matches:
        raise PluginError(
            f"Record not found in {plugin_name}: formId=0x{raw_form_id:08X}"
            + (f" signature={signature.decode('ascii', 'replace')}" if signature else ""),
            code="record_not_found",
            plugin=plugin_name,
            formId=f"0x{raw_form_id:08X}",
            signature=signature.decode("ascii", "replace") if signature else None,
        )
    if len(matches) > 1:
        raise PluginError(
            f"Record lookup is ambiguous in {plugin_name}: formId=0x{raw_form_id:08X}",
            code="ambiguous_record",
            plugin=plugin_name,
            formId=f"0x{raw_form_id:08X}",
            signature=signature.decode("ascii", "replace") if signature else None,
            matches=[
                {
                    "signature": item[0].signature.decode("ascii", "replace"),
                    "formId": f"0x{item[0].form_id:08X}",
                }
                for item in matches
            ],
        )
    return matches[0]


def _find_target_record(
    plugin: ParsedPlugin,
    *,
    origin_key: str,
    object_id: int,
    signature: bytes,
    plugin_name: str,
) -> tuple[RawRecord, list[RawRecord | RawGroup], int] | None:
    found: tuple[RawRecord, list[RawRecord | RawGroup], int] | None = None

    def walk(children: list[RawRecord | RawGroup]) -> None:
        nonlocal found
        if found is not None:
            return
        for index, child in enumerate(children):
            if isinstance(child, RawGroup):
                walk(child.children)
                if found is not None:
                    return
            else:
                if child.signature != signature:
                    continue
                origin, object_value = _record_origin(
                    child.form_id, plugin.masters, plugin_name
                )
                if origin.lower() == origin_key and object_value == object_id:
                    found = (child, children, index)
                    return

    walk(plugin.children)
    return found


def _label_origin(
    label: bytes, group_type: int, masters: list[str], plugin_name: str
) -> str | None:
    if group_type not in FORMID_GROUP_TYPES:
        return None
    value = int.from_bytes(label, "little")
    high = (value >> 24) & 0xFF
    if high < len(masters):
        return masters[high]
    if high == len(masters):
        return plugin_name
    return None


def _remap_group_label(
    label: bytes,
    group_type: int,
    *,
    source_masters: list[str],
    source_name: str,
    final_masters: list[str],
    target_name: str,
) -> bytes:
    if group_type not in FORMID_GROUP_TYPES:
        return bytes(label)
    value = int.from_bytes(label, "little")
    high = (value >> 24) & 0xFF
    object_id = value & 0xFFFFFF
    if high < len(source_masters):
        origin = source_masters[high]
    elif high == len(source_masters):
        origin = source_name
    else:
        raise PluginError(
            "Group label FormID does not match the source master list.",
            code="incompatible_masters",
            groupType=group_type,
            label=f"0x{value:08X}",
        )
    if origin.lower() == target_name.lower():
        index = len(final_masters)
    else:
        index = _master_index(final_masters, origin)
        if index is None:
            raise PluginError(
                f"Required master is missing for a group label: {origin}",
                code="incompatible_masters",
                master=origin,
            )
    return ((index << 24) | object_id).to_bytes(4, "little")


def _remap_existing_self_slot(
    plugin: ParsedPlugin,
    *,
    old_self: int,
    new_self: int,
    target_name: str,
    target_bytes: bytes,
) -> list[dict[str, Any]]:
    """Move target-owned records and group labels to the new self slot.

    Refuse when an existing target record could contain a payload reference to
    the old self slot, because payload FormID values are not rewritten.
    """
    if old_self == new_self:
        return []
    self_records = [
        record
        for record in _iter_records(plugin.children)
        if ((record.form_id >> 24) & 0xFF) == old_self
    ]
    wanted = {
        (record.signature, record.form_id) for record in self_records
    }
    schema_map = _schema_formids_for_records(
        target_bytes, name=target_name, wanted=wanted
    )
    for record in self_records:
        key = (record.signature, record.form_id)
        if _record_may_reference_slot(
            record, old_self, schema_formids=schema_map.get(key)
        ):
            raise PluginError(
                "Cannot add a master: an existing target record may contain a "
                "FormID reference to the plugin's own slot. The rewrite cannot "
                "remap payload FormIDs safely.",
                code="incompatible_masters",
                reason="target_self_reference",
                target=target_name,
                signature=record.signature.decode("ascii", "replace"),
                formId=f"0x{record.form_id:08X}",
                oldSelfSlot=old_self,
                newSelfSlot=new_self,
            )
    remapped: list[dict[str, Any]] = []
    for record in _iter_records(plugin.children):
        high = (record.form_id >> 24) & 0xFF
        if high == old_self:
            old_id = record.form_id
            record.form_id = (new_self << 24) | (record.form_id & 0xFFFFFF)
            remapped.append(
                {
                    "signature": record.signature.decode("ascii", "replace"),
                    "from": f"0x{old_id:08X}",
                    "to": f"0x{record.form_id:08X}",
                }
            )
    for group in _iter_groups(plugin.children):
        if group.group_type not in FORMID_GROUP_TYPES:
            continue
        value = int.from_bytes(group.label, "little")
        if ((value >> 24) & 0xFF) == old_self:
            group.label = (
                (new_self << 24) | (value & 0xFFFFFF)
            ).to_bytes(4, "little")
    return remapped


def _find_or_create_group(
    children: list[RawRecord | RawGroup],
    *,
    label: bytes,
    group_type: int,
    rest: bytes,
) -> RawGroup:
    for child in children:
        if (
            isinstance(child, RawGroup)
            and child.label == label
            and child.group_type == group_type
        ):
            return child
    group = RawGroup(label=label, group_type=group_type, rest=bytes(rest), children=[])
    children.append(group)
    return group


def _source_group_templates(
    record: RawRecord, path: list[RawGroup]
) -> list[tuple[bytes, int, bytes]]:
    if path:
        return [
            (bytes(group.label), group.group_type, bytes(group.rest))
            for group in path
        ]
    return [(bytes(record.signature), 0, b"\x00" * 8)]


def _resolve_origin_slot(
    origin_name: str,
    final_masters: list[str],
    target_name: str,
) -> int:
    if origin_name.lower() == target_name.lower():
        return len(final_masters)
    index = _master_index(final_masters, origin_name)
    if index is None:
        raise PluginError(
            f"Required master is missing from the target list: {origin_name}",
            code="incompatible_masters",
            master=origin_name,
        )
    return index


def _resolve_source_plugin(
    source: str | Path, *, workspace: str | Path | None
) -> Path:
    raw = str(source).strip()
    if not raw:
        raise PluginError("Source plugin path is empty.", code="invalid_source")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        workspace_candidate = (workspace_dir(workspace) / path).resolve()
        if workspace_candidate.is_file():
            path = workspace_candidate
        else:
            cfg = config.Config.load()
            data_candidate: Path | None = None
            if cfg.data_dir:
                data_candidate = (Path(cfg.data_dir).expanduser() / path).resolve()
            if data_candidate is not None and data_candidate.is_file():
                path = data_candidate
            else:
                path = workspace_candidate
    else:
        path = path.resolve()
    if path.suffix.lower() not in PLUGIN_SUFFIXES:
        raise PluginError(
            f"Source path is not a plugin file: {path}",
            code="invalid_plugin_extension",
            sourcePath=str(path),
        )
    if not path.is_file():
        raise PluginError(
            f"Source plugin not found: {path}",
            code="plugin_not_found",
            sourcePath=str(path),
        )
    return path


def _parse_signature(signature: str | None) -> bytes | None:
    if signature is None:
        return None
    if not isinstance(signature, str):
        raise PluginError(
            "signature must be a four-character record signature.",
            code="invalid_signature",
        )
    text = signature.strip()
    if len(text) != 4:
        raise PluginError(
            f"Invalid record signature: {signature!r}. Use four characters, for example STAT.",
            code="invalid_signature",
        )
    try:
        return text.encode("ascii")
    except UnicodeEncodeError as exc:
        raise PluginError(
            f"Invalid record signature: {signature!r}.",
            code="invalid_signature",
        ) from exc


def _parse_record_form_id(form_id: str | int) -> int:
    if isinstance(form_id, bool):
        raise PluginError("Invalid form_id.", code="invalid_form_id")
    parsed = parse_form_id(form_id)
    if parsed is None:
        raise PluginError(
            f"Invalid form_id: {form_id!r}. Use a hex string or a 32-bit integer.",
            code="invalid_form_id",
        )
    return int(parsed) & 0xFFFFFFFF


def _check_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise PluginError(
            f"{label} must be true or false.",
            code=f"invalid_{label}",
        )
    return value


def _check_target_writable(target: Path, *, allow_official_master: bool) -> None:
    if (
        target.name.lower() in OFFICIAL_MASTERS
        and not allow_official_master
    ):
        raise PluginError(
            f"Refusing to edit an official master plugin: {target.name}. "
            "Pass allow_official_master=True only when you intentionally want this edit.",
            code="official_master",
            targetPath=str(target),
        )


def _bethkit_records(
    data: bytes, *, name: str
) -> tuple[list[str], list[tuple[bytes, int]]]:
    import bethkit as bk

    records: list[tuple[bytes, int]] = []

    def walk_groups(groups: Any) -> None:
        for group in groups:
            for child in group:
                if isinstance(child, bk.Group):
                    walk_groups([child])
                else:
                    records.append((bytes(child.signature), int(child.form_id)))

    try:
        with bk.Plugin.from_bytes(data, bk.Game.SKYRIM_SE, name=name) as plugin:
            masters = [str(master) for master in (plugin.masters or [])]
            walk_groups(list(plugin.groups))
    except Exception as exc:
        raise PluginError(
            f"bethkit could not reopen the staged draft: {type(exc).__name__}: {exc}",
            code="invalid_plugin",
            targetPath=name,
        ) from exc
    return masters, records


def _record_map(
    plugin: ParsedPlugin, *, plugin_name: str
) -> dict[tuple[bytes, str, int], bytes]:
    result: dict[tuple[bytes, str, int], bytes] = {}
    for record in _iter_records(plugin.children):
        origin, object_id = _record_origin(
            record.form_id, plugin.masters, plugin_name
        )
        result[(record.signature, origin.lower(), object_id)] = record.to_bytes()
    return result


def _verify_override_draft(
    draft: bytes,
    *,
    target_name: str,
    final_masters: list[str],
    expected_signature: bytes,
    expected_raw_form_id: int,
    before_plugin: ParsedPlugin,
    after_count: int,
) -> None:
    masters, records = _bethkit_records(draft, name=target_name)
    if masters != final_masters:
        raise PluginError(
            "Staged draft reopened with unexpected masters.",
            code="draft_verification_failed",
            expected=final_masters,
            actual=masters,
        )
    matches = [
        item
        for item in records
        if item[0] == expected_signature and item[1] == expected_raw_form_id
    ]
    if not matches:
        raise PluginError(
            "Staged draft is missing the expected override record.",
            code="draft_verification_failed",
            signature=expected_signature.decode("ascii", "replace"),
            formId=f"0x{expected_raw_form_id:08X}",
        )
    if len(records) != after_count:
        raise PluginError(
            "Staged draft reopened with an unexpected record count.",
            code="draft_verification_failed",
            expected=after_count,
            actual=len(records),
        )
    after = parse_plugin_bytes(draft, name=target_name)
    before_names = {
        (signature, origin, object_id)
        for signature, origin, object_id in _record_map(
            before_plugin, plugin_name=target_name
        )
    }
    after_names = {
        (signature, origin, object_id)
        for signature, origin, object_id in _record_map(
            after, plugin_name=target_name
        )
    }
    if not before_names.issubset(after_names):
        missing = before_names - after_names
        raise PluginError(
            "Staged draft lost one or more existing records.",
            code="draft_verification_failed",
            missing=[
                {
                    "signature": item[0].decode("ascii", "replace"),
                    "origin": item[1],
                    "objectId": f"0x{item[2]:06X}",
                }
                for item in sorted(missing)
            ],
        )


def _verify_delete_draft(
    draft: bytes,
    *,
    target_name: str,
    deleted_raw_form_id: int,
    deleted_signature: bytes,
    before_plugin: ParsedPlugin,
    remaining_expected: int,
) -> None:
    masters, records = _bethkit_records(draft, name=target_name)
    if masters != before_plugin.masters:
        raise PluginError(
            "Staged draft reopened with unexpected masters after delete.",
            code="draft_verification_failed",
            expected=before_plugin.masters,
            actual=masters,
        )
    if any(
        item[0] == deleted_signature and item[1] == deleted_raw_form_id
        for item in records
    ):
        raise PluginError(
            "Staged draft still contains the deleted record.",
            code="draft_verification_failed",
            signature=deleted_signature.decode("ascii", "replace"),
            formId=f"0x{deleted_raw_form_id:08X}",
        )
    if len(records) != remaining_expected:
        raise PluginError(
            "Staged draft reopened with an unexpected record count after delete.",
            code="draft_verification_failed",
            expected=remaining_expected,
            actual=len(records),
        )


def _plugin_record_map_or_error(
    data: bytes | None, *, name: str
) -> dict[str, Any]:
    if not data:
        return {
            "masters": [],
            "records": {},
        }
    plugin = parse_plugin_bytes(data, name=name)
    records: dict[
        tuple[bytes, str, int], tuple[str, RawRecord]
    ] = {}
    for record in _iter_records(plugin.children):
        origin, object_id = _record_origin(
            record.form_id, plugin.masters, name
        )
        records[(record.signature, origin.lower(), object_id)] = (origin, record)
    return {"masters": plugin.masters, "records": records}


def _plugin_preview_helper(
    before: bytes | None, after: bytes, context: dict[str, Any]
) -> dict[str, Any]:
    target_name = Path(context.get("targetPath") or "plugin").name
    try:
        before_map = _plugin_record_map_or_error(before, name=target_name)
        after_map = _plugin_record_map_or_error(after, name=target_name)
    except Exception as exc:
        return {
            "available": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    before_records = before_map["records"]
    after_records = after_map["records"]
    added_keys = sorted(set(after_records) - set(before_records))
    removed_keys = sorted(set(before_records) - set(after_records))
    changed_keys = sorted(
        key
        for key in set(before_records) & set(after_records)
        if before_records[key][1].to_bytes() != after_records[key][1].to_bytes()
    )

    def entry(
        key: tuple[bytes, str, int],
        map_value: dict[Any, Any] | None,
    ) -> dict[str, Any]:
        origin_display = key[1]
        record = None
        if map_value is not None and key in map_value:
            origin_display, record = map_value[key]
        return {
            "signature": key[0].decode("ascii", "replace"),
            "origin": origin_display,
            "objectId": f"0x{key[2]:06X}",
            "formId": f"0x{record.form_id:08X}" if record is not None else None,
        }

    before_masters = before_map["masters"]
    after_masters = after_map["masters"]
    before_lower = {name.lower() for name in before_masters}
    after_lower = {name.lower() for name in after_masters}
    return {
        "available": True,
        "mastersBefore": before_masters,
        "mastersAfter": after_masters,
        "mastersAdded": [
            name for name in after_masters if name.lower() not in before_lower
        ],
        "mastersRemoved": [
            name for name in before_masters if name.lower() not in after_lower
        ],
        "recordsAdded": [
            entry(key, after_records) for key in added_keys[:PREVIEW_RECORD_LIMIT]
        ],
        "recordsRemoved": [
            entry(key, before_records) for key in removed_keys[:PREVIEW_RECORD_LIMIT]
        ],
        "recordsChanged": [
            entry(key, after_records) for key in changed_keys[:PREVIEW_RECORD_LIMIT]
        ],
        "counts": {
            "before": len(before_records),
            "after": len(after_records),
            "added": len(added_keys),
            "removed": len(removed_keys),
            "changed": len(changed_keys),
        },
        "truncated": (
            len(added_keys) > PREVIEW_RECORD_LIMIT
            or len(removed_keys) > PREVIEW_RECORD_LIMIT
            or len(changed_keys) > PREVIEW_RECORD_LIMIT
        ),
    }


def override_record(
    source: str | Path,
    form_id: str | int,
    target: str | Path,
    *,
    signature: str | None = None,
    replace: bool = False,
    apply: bool = False,
    allow_official_master: bool = False,
    plan_id: str | None = None,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Copy one record from a source plugin into a target plugin as an override.

    The record keeps its origin plugin and 24-bit object ID. Required masters
    are appended to the target header. An existing record with the same
    signature, origin, and object ID is refused unless replace=True. The call
    returns a pending plan with a preview by default, and writes only when
    apply=True.
    """
    replace_flag = _check_bool(replace, "replace")
    apply_flag = _check_bool(apply, "apply")
    allow_official = _check_bool(allow_official_master, "allow_official_master")
    raw_form_id = _parse_record_form_id(form_id)
    clean_signature = _parse_signature(signature)

    with EDIT_LOCK:
        target_path = resolve_target_path(target, workspace=workspace)
        _check_target_writable(target_path, allow_official_master=allow_official)
        if target_path.suffix.lower() not in PLUGIN_SUFFIXES:
            raise PluginError(
                f"Target path is not a plugin file: {target_path}",
                code="invalid_plugin_extension",
                targetPath=str(target_path),
            )
        if not target_path.is_file():
            raise PluginError(
                f"Target plugin not found: {target_path}",
                code="plugin_not_found",
                targetPath=str(target_path),
            )
        existing_plan: dict[str, Any] | None = None
        if plan_id is not None:
            existing_plan = load_pending_plan(
                plan_id, target_path=target_path, home=home, workspace=workspace
            )
            target_bytes = read_draft(existing_plan)
        else:
            target_bytes = target_path.read_bytes()
        source_path = _resolve_source_plugin(source, workspace=workspace)
        source_bytes = source_path.read_bytes()
        try:
            source_plugin = parse_plugin_bytes(source_bytes, name=source_path.name)
        except PluginError as exc:
            raise PluginError(
                f"Source plugin could not be parsed: {source_path.name}",
                code="invalid_plugin",
                sourcePath=str(source_path),
                detail=exc.message,
            ) from exc
        try:
            target_plugin = parse_plugin_bytes(target_bytes, name=target_path.name)
        except PluginError as exc:
            raise PluginError(
                f"Target plugin could not be parsed: {target_path.name}",
                code="invalid_plugin",
                targetPath=str(target_path),
                detail=exc.message,
            ) from exc

        source_record, source_path_groups, _, _ = _find_source_record(
            source_plugin,
            raw_form_id=raw_form_id,
            signature=clean_signature,
            plugin_name=source_path.name,
        )
        origin_name, object_id = _record_origin(
            source_record.form_id, source_plugin.masters, source_path.name
        )
        origin_key = origin_name.lower()

        target_name = target_path.name
        target_masters_before = list(target_plugin.masters)
        final_masters = list(target_masters_before)

        def ensure_master(name: str) -> None:
            if name.lower() == target_name.lower():
                return
            if _master_index(final_masters, name) is None:
                final_masters.append(name)

        # Required masters: the record origin and any FormID group label origin.
        ensure_master(origin_name)
        group_templates = _source_group_templates(source_record, source_path_groups)
        for label, group_type, _ in group_templates:
            origin = _label_origin(
                label,
                group_type,
                source_plugin.masters,
                source_path.name,
            )
            if origin is not None:
                ensure_master(origin)

        # Check payload references to source slots that would move.
        source_high = (source_record.form_id >> 24) & 0xFF
        slots_to_check = set(range(len(source_plugin.masters) + 1))
        if source_high > len(source_plugin.masters):
            slots_to_check.add(source_high)
        source_schema = _schema_formids_for_records(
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
                new_slot = _master_index(final_masters, slot_origin)
            if new_slot == slot:
                continue
            if _record_may_reference_slot(
                source_record, slot, schema_formids=source_schema
            ):
                raise PluginError(
                    "Source record may contain a FormID reference to a master slot "
                    "that changes in the target plugin. The rewrite cannot remap "
                    "payload FormIDs safely.",
                    code="incompatible_masters",
                    reason="source_reference_slot_changes",
                    source=source_path.name,
                    target=target_name,
                    sourceSlot=slot,
                    slotOrigin=slot_origin,
                    targetSlot=new_slot,
                    signature=source_record.signature.decode("ascii", "replace"),
                    formId=f"0x{source_record.form_id:08X}",
                    sourceMasters=list(source_plugin.masters),
                    targetMasters=list(final_masters),
                )

        origin_slot = _resolve_origin_slot(origin_name, final_masters, target_name)
        new_raw_form_id = ((origin_slot & 0xFF) << 24) | object_id

        existing = _find_target_record(
            target_plugin,
            origin_key=origin_key,
            object_id=object_id,
            signature=source_record.signature,
            plugin_name=target_name,
        )
        if existing is not None and not replace_flag:
            existing_record = existing[0]
            raise PluginError(
                f"Target plugin already contains {source_record.signature.decode('ascii', 'replace')} "
                f"{origin_name} object 0x{object_id:06X}. Pass replace=True to replace it.",
                code="record_exists",
                targetPath=str(target_path),
                signature=source_record.signature.decode("ascii", "replace"),
                origin=origin_name,
                objectId=f"0x{object_id:06X}",
                existingFormId=f"0x{existing_record.form_id:08X}",
            )

        added_masters = final_masters[len(target_masters_before) :]
        remapped_self = _remap_existing_self_slot(
            target_plugin,
            old_self=len(target_masters_before),
            new_self=len(final_masters),
            target_name=target_name,
            target_bytes=target_bytes,
        )
        if added_masters:
            _set_masters(target_plugin, final_masters)

        new_record = source_record.copy_with_form_id(new_raw_form_id)
        replaced = False
        counts_before = _count_records(target_plugin.children)
        if existing is not None:
            # The existing record identity matches. Replace it in place.
            _, parent_children, index = existing
            parent_children[index] = new_record
            replaced = True
        else:
            group_children = target_plugin.children
            for template_label, template_type, template_rest in group_templates:
                remapped_label = _remap_group_label(
                    template_label,
                    template_type,
                    source_masters=source_plugin.masters,
                    source_name=source_path.name,
                    final_masters=final_masters,
                    target_name=target_name,
                )
                group = _find_or_create_group(
                    group_children,
                    label=remapped_label,
                    group_type=template_type,
                    rest=template_rest,
                )
                group_children = group.children
            group_children.append(new_record)

        _set_num_records(target_plugin)
        draft = target_plugin.to_bytes()
        after_count = _count_records(target_plugin.children)
        _verify_override_draft(
            draft,
            target_name=target_name,
            final_masters=final_masters,
            expected_signature=source_record.signature,
            expected_raw_form_id=new_raw_form_id,
            before_plugin=parse_plugin_bytes(target_bytes, name=target_name),
            after_count=after_count,
        )

        record_info = {
            "signature": source_record.signature.decode("ascii", "replace"),
            "sourceFormId": f"0x{source_record.form_id:08X}",
            "formId": f"0x{new_raw_form_id:08X}",
            "origin": origin_name,
            "objectId": f"0x{object_id:06X}",
            "editorId": _record_editor_id(source_record),
            "compressed": source_record.compressed,
        }
        operation = {
            "op": "override_record",
            "signature": record_info["signature"],
            "sourceFormId": record_info["sourceFormId"],
            "formId": record_info["formId"],
            "origin": origin_name,
            "objectId": record_info["objectId"],
            "replace": replaced,
            "addedMasters": list(added_masters),
        }
        plugin_metadata = {
            "operation": "override_record",
            "sourcePath": str(source_path),
            "sourceMasters": list(source_plugin.masters),
            "mastersBefore": target_masters_before,
            "mastersAfter": final_masters,
            "addedMasters": list(added_masters),
            "record": record_info,
            "replaced": replaced,
            "remappedSelfRecords": remapped_self,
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
                from .new_records import _remap_plan_entries

                _remap_plan_entries(
                    allocations,
                    symbolic_refs,
                    combined_operations,
                    len(target_masters_before),
                    len(final_masters),
                )
            combined_operations.append(operation)
            metadata = dict(existing_plan.get("metadata") or {})
            metadata["plugin"] = plugin_metadata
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
                apply=apply_flag,
            )
        else:
            result = submit_edit(
                target_path,
                draft_bytes=draft,
                operations=[operation],
                masters=final_masters,
                metadata={"plugin": plugin_metadata},
                apply=apply_flag,
                home=home,
                workspace=workspace,
            )
        result.update(
            {
                "action": "override_record",
                "sourcePath": str(source_path),
                "targetPath": str(target_path),
                "record": record_info,
                "signature": record_info["signature"],
                "formId": record_info["formId"],
                "sourceFormId": record_info["sourceFormId"],
                "origin": origin_name,
                "objectId": record_info["objectId"],
                "editorId": record_info["editorId"],
                "sourceMasters": list(source_plugin.masters),
                "mastersBefore": target_masters_before,
                "mastersAfter": final_masters,
                "addedMasters": list(added_masters),
                "replaced": replaced,
                "replace": replace_flag,
                "remappedSelfRecords": remapped_self,
                "recordCountBefore": counts_before,
                "recordCountAfter": after_count,
            }
        )
        return result


def delete_record(
    target: str | Path,
    form_id: str | int,
    *,
    signature: str | None = None,
    apply: bool = False,
    allow_official_master: bool = False,
    plan_id: str | None = None,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Delete one record from a target plugin and preserve all other records.

    form_id is the target plugin-local raw FormID. When no exact raw FormID
    matches, the low 24-bit object ID is accepted if it identifies one record.
    signature narrows the match. The call returns a pending plan with a preview
    by default, and writes only when apply=True.
    """
    apply_flag = _check_bool(apply, "apply")
    allow_official = _check_bool(allow_official_master, "allow_official_master")
    raw_form_id = _parse_record_form_id(form_id)
    clean_signature = _parse_signature(signature)

    with EDIT_LOCK:
        target_path = resolve_target_path(target, workspace=workspace)
        _check_target_writable(target_path, allow_official_master=allow_official)
        if target_path.suffix.lower() not in PLUGIN_SUFFIXES:
            raise PluginError(
                f"Target path is not a plugin file: {target_path}",
                code="invalid_plugin_extension",
                targetPath=str(target_path),
            )
        if not target_path.is_file():
            raise PluginError(
                f"Target plugin not found: {target_path}",
                code="plugin_not_found",
                targetPath=str(target_path),
            )
        existing_plan: dict[str, Any] | None = None
        if plan_id is not None:
            existing_plan = load_pending_plan(
                plan_id, target_path=target_path, home=home, workspace=workspace
            )
            target_bytes = read_draft(existing_plan)
        else:
            target_bytes = target_path.read_bytes()
        try:
            target_plugin = parse_plugin_bytes(target_bytes, name=target_path.name)
        except PluginError as exc:
            raise PluginError(
                f"Target plugin could not be parsed: {target_path.name}",
                code="invalid_plugin",
                targetPath=str(target_path),
                detail=exc.message,
            ) from exc

        target_name = target_path.name
        records = _iter_records(target_plugin.children)
        matches = [
            record
            for record in records
            if record.form_id == raw_form_id
            and (clean_signature is None or record.signature == clean_signature)
        ]
        lookup_mode = "rawFormId"
        if not matches and (raw_form_id & 0xFF000000) == 0:
            matches = [
                record
                for record in records
                if (record.form_id & 0xFFFFFF) == raw_form_id
                and (
                    clean_signature is None
                    or record.signature == clean_signature
                )
            ]
            lookup_mode = "objectId"
        if not matches:
            raise PluginError(
                f"Record not found in {target_name}: formId=0x{raw_form_id:08X}"
                + (
                    f" signature={clean_signature.decode('ascii', 'replace')}"
                    if clean_signature
                    else ""
                ),
                code="record_not_found",
                targetPath=str(target_path),
                formId=f"0x{raw_form_id:08X}",
                signature=(
                    clean_signature.decode("ascii", "replace")
                    if clean_signature
                    else None
                ),
            )
        if len(matches) > 1:
            raise PluginError(
                f"Delete lookup is ambiguous in {target_name}: formId=0x{raw_form_id:08X}",
                code="ambiguous_record",
                targetPath=str(target_path),
                formId=f"0x{raw_form_id:08X}",
                matches=[
                    {
                        "signature": item.signature.decode("ascii", "replace"),
                        "formId": f"0x{item.form_id:08X}",
                    }
                    for item in matches
                ],
            )
        deleted_record = matches[0]
        deleted_raw = deleted_record.form_id
        deleted_signature = deleted_record.signature
        origin_name, object_id = _record_origin(
            deleted_raw, target_plugin.masters, target_name
        )
        before_plugin = parse_plugin_bytes(target_bytes, name=target_name)
        before_map = _record_map(before_plugin, plugin_name=target_name)
        counts_before = len(before_map)

        def remove_from(
            children: list[RawRecord | RawGroup],
        ) -> RawRecord | None:
            for index, child in enumerate(children):
                if isinstance(child, RawGroup):
                    removed = remove_from(child.children)
                    if removed is not None:
                        if not child.children:
                            children.pop(index)
                        return removed
                elif child is deleted_record or (
                    child.form_id == deleted_raw
                    and child.signature == deleted_signature
                    and child.to_bytes() == deleted_record.to_bytes()
                ):
                    children.pop(index)
                    return child
            return None

        # Remove the node instance found in this tree. Identity compare via
        # matches list object works because _iter_records returns live nodes.
        removed_record = remove_from(target_plugin.children)
        if removed_record is None:
            raise PluginError(
                "Could not remove the matched record from the target tree.",
                code="record_delete_failed",
                targetPath=str(target_path),
            )
        _set_num_records(target_plugin)
        draft = target_plugin.to_bytes()
        remaining_expected = counts_before - 1
        _verify_delete_draft(
            draft,
            target_name=target_name,
            deleted_raw_form_id=deleted_raw,
            deleted_signature=deleted_signature,
            before_plugin=before_plugin,
            remaining_expected=remaining_expected,
        )
        after_plugin = parse_plugin_bytes(draft, name=target_name)
        after_map = _record_map(after_plugin, plugin_name=target_name)
        deleted_key = (deleted_signature, origin_name.lower(), object_id)
        expected_map = dict(before_map)
        expected_map.pop(deleted_key, None)
        if expected_map != after_map:
            raise PluginError(
                "Staged draft validation failed: remaining records changed after delete.",
                code="draft_verification_failed",
                targetPath=str(target_path),
            )

        record_info = {
            "signature": deleted_signature.decode("ascii", "replace"),
            "formId": f"0x{deleted_raw:08X}",
            "origin": origin_name,
            "objectId": f"0x{object_id:06X}",
            "editorId": _record_editor_id(deleted_record),
            "compressed": deleted_record.compressed,
        }
        operation = {
            "op": "delete_record",
            "signature": record_info["signature"],
            "formId": record_info["formId"],
            "origin": origin_name,
            "objectId": record_info["objectId"],
            "lookup": lookup_mode,
        }
        plugin_metadata = {
            "operation": "delete_record",
            "masters": list(target_plugin.masters),
            "record": record_info,
            "lookup": lookup_mode,
            "recordCountBefore": counts_before,
            "recordCountAfter": remaining_expected,
        }
        if existing_plan is not None:
            import copy

            allocations = copy.deepcopy(
                list(existing_plan.get("formIdAllocations") or [])
            )
            symbolic_refs = copy.deepcopy(
                list(existing_plan.get("symbolicReferences") or [])
            )
            allocations = [
                item
                for item in allocations
                if not (
                    isinstance(item, dict)
                    and _entry_raw_matches(item, deleted_raw)
                )
            ]
            removed_symbols = {
                item.get("symbol")
                for item in symbolic_refs
                if isinstance(item, dict)
                and _entry_raw_matches(item, deleted_raw)
            }
            symbolic_refs = [
                item
                for item in symbolic_refs
                if not (
                    isinstance(item, dict)
                    and item.get("symbol") in removed_symbols
                )
            ]
            combined_operations = copy.deepcopy(
                list(existing_plan.get("operations") or [])
            )
            combined_operations.append(operation)
            metadata = dict(existing_plan.get("metadata") or {})
            metadata["plugin"] = plugin_metadata
            result = append_plan_step(
                plan_id,
                target_path=target_path,
                draft_bytes=draft,
                operations=combined_operations,
                masters=list(target_plugin.masters),
                form_id_allocations=allocations,
                symbolic_references=symbolic_refs,
                metadata=metadata,
                home=home,
                workspace=workspace,
                apply=apply_flag,
            )
        else:
            result = submit_edit(
                target_path,
                draft_bytes=draft,
                operations=[operation],
                masters=list(target_plugin.masters),
                metadata={"plugin": plugin_metadata},
                apply=apply_flag,
                home=home,
                workspace=workspace,
            )
        result.update(
            {
                "action": "delete_record",
                "targetPath": str(target_path),
                "record": record_info,
                "deleted": record_info,
                "signature": record_info["signature"],
                "formId": record_info["formId"],
                "origin": origin_name,
                "objectId": record_info["objectId"],
                "editorId": record_info["editorId"],
                "lookup": lookup_mode,
                "masters": list(target_plugin.masters),
                "recordCountBefore": counts_before,
                "recordCountAfter": remaining_expected,
            }
        )
        return result


# Backward-friendly aliases for callers that use verb-first names.
copy_record_override = override_record
record_delete = delete_record


register_preview_helper(
    "plugin_records",
    _plugin_preview_helper,
    extensions=list(PLUGIN_SUFFIXES),
    replace=True,
)


__all__ = [
    "COMPRESSED_FLAG",
    "FORMID_GROUP_TYPES",
    "GROUP_MAGIC",
    "HEADER_MAGIC",
    "ParsedPlugin",
    "RawGroup",
    "RawRecord",
    "copy_record_override",
    "delete_record",
    "override_record",
    "parse_plugin_bytes",
    "parse_subrecords",
    "record_delete",
]
