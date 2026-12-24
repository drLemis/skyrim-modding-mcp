"""Schema-path and raw subrecord edits built on bethkit and the editing core."""

from __future__ import annotations

import base64
import binascii
import math
import struct
from pathlib import Path
from typing import Any, Callable

from ..ids import hex24, hex32, parse_form_id, plugin_key
from ..suggestions import closest_path_matches
from .errors import EditingError
from .paths import resolve_target_path
from .plugins import OFFICIAL_MASTERS
from .service import apply_plan, create_plan, update_plan
from .validation import validation_result

PLUGIN_SUFFIXES = (".esp", ".esm", ".esl")
OPS = ("set", "insert", "remove")
RAW_PAYLOAD_ENCODINGS = ("hex", "base64", "text", "ascii", "bytes")
RAW_SIG_KEYS = (
    "signature",
    "rawSignature",
    "raw_signature",
    "subrecordSignature",
    "subrecord",
)
PATH_KEYS = ("path", "field", "fieldPath")
PAYLOAD_KEYS = ("payload", "value", "rawPayload", "raw_payload", "data")
ENCODING_KEYS = ("encoding", "payloadEncoding", "rawEncoding", "payload_encoding")
FORMID_PAYLOAD_KEYS = ("formid", "formId", "formID")
PAYLOAD_PATCH_KEYS = ("formIds", "formIDPatches", "formIdPatches", "formidPatches")


class RecordEditError(EditingError):
    """Structured error for record edit validation or application."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_record_edit",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


def _error(message: str, code: str, **details: Any) -> RecordEditError:
    return RecordEditError(message, code=code, **details)


def _short_error(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    return text[:320] if text else type(exc).__name__


def _plugin_name_key(name: str) -> str:
    return plugin_key(name)


def _open_plugin(data: bytes, name: str) -> Any:
    import bethkit as bk

    try:
        return bk.Plugin.from_bytes(data, bk.Game.SKYRIM_SE, name=name)
    except Exception as exc:
        raise _error(
            f"Could not open plugin {name}: {_short_error(exc)}",
            "invalid_plugin",
            plugin=name,
        ) from exc


def _iter_records(group: Any) -> Any:
    import bethkit as bk

    for child in group:
        if isinstance(child, bk.Group):
            yield from _iter_records(child)
        else:
            yield child


def _iter_plugin_records(plugin: Any) -> Any:
    for group in plugin.groups:
        yield from _iter_records(group)


def _record_editor_id(record: Any) -> str | None:
    try:
        return record.editor_id
    except Exception:
        try:
            sub = record.find_subrecord(b"EDID")
            if sub is None:
                return None
            raw = bytes(sub.raw_bytes)
            if raw.endswith(b"\x00"):
                raw = raw[:-1]
            return raw.decode("utf-8", "replace") or None
        except Exception:
            return None


def _record_summary(record: Any, plugin_name: str) -> dict[str, Any]:
    signature = record.signature
    if isinstance(signature, (bytes, bytearray)):
        sig_text = bytes(signature).decode("ascii", "replace")
    else:
        sig_text = str(signature)
    return {
        "plugin": plugin_name,
        "signature": sig_text,
        "formId": hex32(int(record.form_id)),
        "rawFormId": int(record.form_id),
        "editorId": _record_editor_id(record),
    }


def _find_record(plugin: Any, record_ref: Any) -> Any:
    if isinstance(record_ref, bool) or record_ref is None:
        raise _error("Record must be a FormID or EditorID string.", "invalid_record")
    text = str(record_ref).strip()
    if not text:
        raise _error("Record must be a FormID or EditorID.", "record_not_found")

    if isinstance(record_ref, int):
        raw = record_ref & 0xFFFFFFFF
        found = plugin.find_record(raw)
        if found is not None:
            return found
        raise _error(
            f"No record with FormID {hex32(raw)} exists in the target plugin.",
            "record_not_found",
            record=record_ref,
        )

    explicit_plugin: str | None = None
    lookup = text
    if ":" in text and not text.lower().startswith("formid:"):
        left, right = text.split(":", 1)
        if left.strip():
            explicit_plugin = left.strip()
        lookup = right.strip()
    elif text.lower().startswith("formid:"):
        lookup = text.split(":", 1)[1].strip()

    if explicit_plugin:
        expected = _plugin_name_key(Path(explicit_plugin).name)
        actual = _plugin_name_key(plugin.source_name or "")
        if actual and expected != actual:
            raise _error(
                f"Record reference names plugin {explicit_plugin!r}, but the target "
                f"plugin is {plugin.source_name!r}.",
                "record_not_found",
                record=record_ref,
                plugin=plugin.source_name,
            )

    fid = parse_form_id(lookup)
    if fid is not None:
        found = plugin.find_record(fid)
        if found is not None:
            return found

    # EditorID search is case-insensitive and uses exact names.
    matches: list[Any] = []
    names: list[str] = []
    wanted = lookup.casefold()
    for record in _iter_plugin_records(plugin):
        editor = _record_editor_id(record)
        if editor:
            names.append(editor)
            if editor.casefold() == wanted:
                matches.append(record)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise _error(
            f"EditorID {lookup!r} matches more than one record in the plugin; "
            "pass a FormID instead.",
            "ambiguous_record",
            record=record_ref,
            matches=[
                _record_summary(item, plugin.source_name or "") for item in matches
            ],
        )
    if fid is not None:
        raise _error(
            f"No record with FormID {hex32(fid)} exists in the target plugin.",
            "record_not_found",
            record=record_ref,
        )
    suggestions = []
    try:
        from ..suggestions import closest_matches

        suggestions = closest_matches(lookup, names, 5)
    except Exception:
        suggestions = []
    details = {"record": record_ref}
    if suggestions:
        details["suggestions"] = suggestions
    raise _error(
        f"No record with EditorID {lookup!r} exists in the target plugin.",
        "record_not_found",
        **details,
    )


class _SchemaRuntime:
    """Per-call semantic context and schema node lookup."""

    def __init__(self) -> None:
        import bethkit as bk

        self._bk = bk
        self.catalog = bk.SchemaCatalog.embedded()
        self.package = self.catalog.package(bk.Game.SKYRIM_SE)
        self.context = bk.SemanticContext(self.package)
        self._graph = None
        self._indexes: dict[str, dict[str, Any] | None] = {}

    def close(self) -> None:
        for item in (self.context, self.package, self.catalog):
            if item is not None:
                try:
                    item.close()
                except Exception:
                    pass
        self.context = self.package = self.catalog = None  # type: ignore[assignment]

    def __enter__(self) -> _SchemaRuntime:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def node_index(self, signature: str) -> dict[str, Any] | None:
        key = signature.upper()
        if key in self._indexes:
            return self._indexes[key]
        if self._graph is None:
            self._graph = self.package.graph()
        target = None
        for record in self._graph.records:
            sig = bytes(record.signature).decode("ascii", "replace").upper()
            if sig == key:
                target = record
                break
        if target is None:
            self._indexes[key] = None
            return None

        index: dict[str, Any] = {}

        def walk(node: Any) -> None:
            if node is None:
                return
            path = getattr(node, "path", None)
            if path:
                index.setdefault(str(path), node)
            for attr in ("children", "fields", "alternatives", "variants"):
                for child in getattr(node, attr, ()) or ():
                    walk(child)
            payload = getattr(node, "payload", None)
            if payload is not None:
                walk(payload)
            element = getattr(node, "element", None)
            if element is not None:
                walk(element)
            child = getattr(node, "child", None)
            if child is not None:
                walk(child)

        walk(target.root)
        self._indexes[key] = index
        return index


def _placeholder_address(runtime: _SchemaRuntime, record: Any, snapshot: Any = None) -> Any:
    from bethkit.records import _wire

    if snapshot is not None and getattr(snapshot, "fields", ()):
        return snapshot.fields[0].address
    sig = record.signature
    sig_tuple = tuple(bytes(sig)) if isinstance(sig, (bytes, bytearray)) else (0, 0, 0, 0)
    schema_sha = (
        getattr(snapshot, "schema_payload_sha256", "")
        if snapshot is not None
        else ""
    )
    structure_hash = (
        getattr(snapshot, "structure_hash", "") if snapshot is not None else ""
    )
    return _wire.FieldAddress(
        schema_payload_sha256=schema_sha,
        structure_hash=structure_hash,
        record_signature=sig_tuple,
        form_id=int(record.form_id),
        subrecord_index=0,
        subrecord_path="",
        repeat_scopes=(),
        value_steps=(),
    )


def _node_scalar_kind(node: Any) -> str:
    primitive = getattr(node, "primitive", None)
    kind = str(getattr(primitive, "type", "") or "").lower()
    if kind == "form_id":
        return "form_id"
    if kind == "string":
        return "string"
    if kind == "float":
        return "float"
    if kind in ("enumeration", "enum"):
        return "enum"
    if "flag" in kind or "bit" in kind:
        return "flags"
    if kind in ("bytes", "raw", "unknown", "blob"):
        return "bytes"
    if kind in ("integer", "int"):
        integer = getattr(primitive, "integer", None)
        signed = bool(getattr(integer, "signed", True))
        return "int" if signed else "uint"
    if kind in ("boolean", "bool"):
        return "enum"
    return "string"


def _template_from_node(
    node: Any,
    address: Any,
    runtime: _SchemaRuntime,
    *,
    index: dict[str, Any] | None,
) -> Any:
    from bethkit.records import _wire

    kind = str(getattr(node, "kind", "") or "")
    if kind == "subrecord" and getattr(node, "payload", None) is not None:
        return _template_from_node(node.payload, address, runtime, index=index)
    if kind in ("struct", "optional_struct", "sequence"):
        fields = []
        for child in getattr(node, "fields", ()) or ():
            fields.append(
                _wire.WireField(
                    name=str(getattr(child, "name", "") or ""),
                    node_id=int(getattr(child, "id", 0) or 0),
                    path=str(getattr(child, "path", "") or ""),
                    origin="schema",
                    span=_wire.ByteSpan(start=0, end=0),
                    address=address,
                    value=_template_from_node(child, address, runtime, index=index),
                )
            )
        return _wire.WireStruct(
            schema_path=str(getattr(node, "path", "") or ""),
            kind="struct",
            address=address,
            fields=tuple(fields),
        )
    if kind == "array":
        return _wire.WireArray(
            schema_path=str(getattr(node, "path", "") or ""),
            kind="array",
            address=address,
            items=(),
        )
    if kind == "union":
        variants = getattr(node, "variants", ()) or ()
        if variants:
            return _template_from_node(variants[0], address, runtime, index=index)
        return _wire.WireScalar(
            schema_path=str(getattr(node, "path", "") or ""),
            kind="bytes",
            address=address,
            value=(),
        )
    scalar_kind = _node_scalar_kind(node)
    primitive = getattr(node, "primitive", None)
    targets = getattr(primitive, "targets", ()) or ()
    allowed = tuple(tuple(int(x) for x in target) for target in targets)
    if scalar_kind == "string":
        default: Any = ""
    elif scalar_kind == "float":
        default = 0.0
    elif scalar_kind == "bytes":
        default = ()
    else:
        default = 0
    return _wire.WireScalar(
        schema_path=str(getattr(node, "path", "") or ""),
        kind=scalar_kind,
        address=address,
        value=default,
        allowed_signatures=allowed,
    )


def _json_wire_value(value: Any) -> Any:
    kind = getattr(value, "kind", "")
    if kind == "struct":
        return {
            str(field.name): _json_wire_value(field.value)
            for field in (getattr(value, "fields", ()) or ())
        }
    if kind == "array":
        return [_json_wire_value(item) for item in (getattr(value, "items", ()) or ())]
    if kind == "bytes":
        raw = bytes(value.value or ())
        return "0x" + raw.hex()
    return value.value


def _format_value(value: Any, limit: int = 140) -> str:
    try:
        import json

        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except Exception:
        text = str(value)
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def _parse_hex_text(text: str, *, code: str, label: str) -> bytes:
    cleaned = "".join(text.split())
    if cleaned[:2].lower() == "0x":
        cleaned = cleaned[2:]
    if len(cleaned) % 2:
        raise _error(
            f"{label} has an odd number of hexadecimal digits.",
            code,
            encoding="hex",
        )
    try:
        return bytes.fromhex(cleaned)
    except ValueError as exc:
        raise _error(
            f"{label} is not valid hexadecimal data: {exc}.",
            code,
            encoding="hex",
        ) from exc


def _decode_bytes_value(value: Any, *, label: str, code: str) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, (list, tuple)):
        result = bytearray()
        for index, item in enumerate(value):
            if isinstance(item, bool) or not isinstance(item, int) or not 0 <= item <= 255:
                raise _error(
                    f"{label} bytes[{index}] must be an integer from 0 to 255.",
                    code,
                    index=index,
                )
            result.append(item)
        return bytes(result)
    raise _error(
        f"{label} must be a list of bytes or bytes data.",
        code,
    )


def _decode_ascii_text(value: str, *, label: str, code: str) -> bytes:
    try:
        return value.encode("ascii")
    except UnicodeEncodeError as exc:
        raise _error(
            f"{label} must contain ASCII text only.",
            code,
            encoding="text",
        ) from exc


def _parse_raw_payload(
    value: Any,
    *,
    encoding_hint: Any,
    index: int,
    signature: str,
    formid_resolver: Callable[[Any], Any] | None = None,
) -> bytes:
    patch_source: Any = None
    if isinstance(value, dict):
        if "encoding" in value or (
            "data" in value and set(value).issubset({"encoding", "data"})
        ):
            pass
        elif any(key in value for key in FORMID_PAYLOAD_KEYS):
            key = next(key for key in FORMID_PAYLOAD_KEYS if key in value)
            label = f"Raw payload for {signature} at operation {index}"
            extra = set(value) - {key, "encoding"}
            if extra:
                raise _error(
                    f"{label} cannot combine a FormID payload with other keys.",
                    "invalid_raw_payload",
                    encoding="formid",
                    keys=sorted(str(item) for item in extra),
                )
            if formid_resolver is None:
                raise _error(
                    f"{label} uses a FormID payload but no FormID resolver is available.",
                    "invalid_raw_payload",
                    encoding="formid",
                )
            resolved = formid_resolver(value[key])
            if isinstance(resolved, tuple):
                resolved = resolved[0]
            if isinstance(resolved, bool) or not isinstance(resolved, int):
                raise _error(
                    f"{label} FormID value did not resolve to an integer FormID.",
                    "invalid_form_id",
                )
            return struct.pack("<I", int(resolved) & 0xFFFFFFFF)
        elif any(key in value for key in PAYLOAD_PATCH_KEYS):
            patch_key = next(key for key in PAYLOAD_PATCH_KEYS if key in value)
            patch_source = value[patch_key]
            value = {
                key: item
                for key, item in value.items()
                if key not in PAYLOAD_PATCH_KEYS
            }
            if not value:
                raise _error(
                    f"Raw payload for {signature} at operation {index} with FormID "
                    "patches requires a base payload such as {\"hex\": \"...\"}.",
                    "invalid_raw_payload",
                )
    raw = _parse_base_raw_payload(
        value,
        encoding_hint=encoding_hint,
        index=index,
        signature=signature,
    )
    if patch_source is None:
        return raw
    label = f"Raw payload for {signature} at operation {index}"
    if isinstance(patch_source, dict):
        patches: list[Any] = []
        for offset_key, patch_value in patch_source.items():
            try:
                offset = int(str(offset_key).strip(), 0)
            except (TypeError, ValueError) as exc:
                raise _error(
                    f"{label} FormID patch offset {offset_key!r} is not an integer.",
                    "invalid_raw_payload",
                ) from exc
            patches.append({"offset": offset, "value": patch_value})
    elif isinstance(patch_source, (list, tuple)):
        patches = list(patch_source)
    else:
        raise _error(
            f"{label} FormID patches must be a list of offset/value objects "
            "or an object that maps offsets to values.",
            "invalid_raw_payload",
        )
    if formid_resolver is None:
        raise _error(
            f"{label} uses FormID patches but no FormID resolver is available.",
            "invalid_raw_payload",
        )
    result = bytearray(raw)
    for patch_index, patch in enumerate(patches):
        if not isinstance(patch, dict) or "offset" not in patch or "value" not in patch:
            raise _error(
                f"{label} FormID patch {patch_index} requires offset and value.",
                "invalid_raw_payload",
            )
        offset = patch.get("offset")
        if (
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or offset < 0
        ):
            raise _error(
                f"{label} FormID patch {patch_index} offset must be a nonnegative integer.",
                "invalid_raw_payload",
            )
        if offset + 4 > len(result):
            raise _error(
                f"{label} FormID patch {patch_index} at offset {offset} is outside "
                f"the {len(result)}-byte payload.",
                "invalid_raw_payload",
            )
        resolved = formid_resolver(patch.get("value"))
        if isinstance(resolved, tuple):
            resolved = resolved[0]
        if isinstance(resolved, bool) or not isinstance(resolved, int):
            raise _error(
                f"{label} FormID patch {patch_index} value did not resolve to an integer FormID.",
                "invalid_form_id",
            )
        struct.pack_into("<I", result, offset, int(resolved) & 0xFFFFFFFF)
    return bytes(result)


def _parse_base_raw_payload(
    value: Any,
    *,
    encoding_hint: Any,
    index: int,
    signature: str,
) -> bytes:
    code = "invalid_raw_payload"
    label = f"Raw payload for {signature} at operation {index}"
    hint: str | None = None
    if encoding_hint is not None:
        if not isinstance(encoding_hint, str) or encoding_hint.strip().lower() not in RAW_PAYLOAD_ENCODINGS:
            raise _error(
                f"{label} has invalid encoding {encoding_hint!r}. "
                "Use hex, base64, text, ascii, or bytes.",
                code,
                allowedEncodings=list(RAW_PAYLOAD_ENCODINGS),
            )
        hint = encoding_hint.strip().lower()

    if isinstance(value, (bytes, bytearray)):
        return bytes(value)

    if isinstance(value, dict):
        if "encoding" in value or (
            "data" in value and set(value).issubset({"encoding", "data"})
        ):
            enc = value.get("encoding", hint)
            if not isinstance(enc, str) or enc.strip().lower() not in RAW_PAYLOAD_ENCODINGS:
                raise _error(
                    f"{label} has invalid encoding {enc!r}. "
                    "Use hex, base64, text, ascii, or bytes.",
                    code,
                    allowedEncodings=list(RAW_PAYLOAD_ENCODINGS),
                )
            if "data" not in value:
                raise _error(
                    f"{label} encoding form requires a data member.",
                    code,
                )
            if hint is not None and enc.strip().lower() != hint:
                raise _error(
                    f"{label} has conflicting encodings {hint!r} and {enc!r}.",
                    code,
                )
            hint = enc.strip().lower()
            value = value["data"]
        else:
            keys = [key for key in ("hex", "base64", "text", "ascii", "bytes") if key in value]
            if len(keys) != 1:
                raise _error(
                    f"{label} dict must contain exactly one of hex, base64, text, ascii, or bytes.",
                    code,
                    keys=sorted(str(key) for key in value),
                )
            key = keys[0]
            if hint is not None and hint != key and not (key == "bytes" and hint == "bytes"):
                raise _error(
                    f"{label} has conflicting encodings {hint!r} and {key!r}.",
                    code,
                )
            member = value[key]
            if key == "hex":
                if not isinstance(member, str):
                    raise _error(f"{label} hex member must be a string.", code)
                return _parse_hex_text(member, code=code, label=label)
            if key == "base64":
                if not isinstance(member, str):
                    raise _error(f"{label} base64 member must be a string.", code)
                return _decode_base64(member, label=label, code=code)
            if key in ("text", "ascii"):
                if not isinstance(member, str):
                    raise _error(f"{label} {key} member must be a string.", code)
                return _decode_ascii_text(member, label=label, code=code)
            if key == "bytes":
                return _decode_bytes_value(member, label=f"{label} bytes", code=code)

    if not isinstance(value, str):
        raise _error(
            f"{label} must be a string, bytes, or payload dict.",
            code,
        )

    text = value
    embedded: str | None = None
    prefix = ""
    if ":" in text:
        prefix, rest = text.split(":", 1)
        if prefix.strip().lower() in RAW_PAYLOAD_ENCODINGS:
            embedded = prefix.strip().lower()
            text = rest
    if embedded is None and text[:2].lower() == "0x":
        embedded = "hex"
        text = text[2:]
    if embedded is not None and hint is not None and embedded != hint:
        raise _error(
            f"{label} has conflicting encodings {hint!r} and {embedded!r}.",
            code,
        )
    encoding = embedded or hint
    if encoding is None:
        raise _error(
            f"{label} string is ambiguous. Pass encoding='hex', 'base64', 'text', or "
            "'ascii', use a prefixed string such as 'hex:0102' or 'text:abc', or use a "
            "dict such as {'hex': '0102'}.",
            code,
        )
    if encoding == "hex":
        return _parse_hex_text(text, code=code, label=label)
    if encoding == "base64":
        return _decode_base64(text, label=label, code=code)
    if encoding in ("text", "ascii"):
        return _decode_ascii_text(text, label=label, code=code)
    raise _error(
        f"{label} cannot use encoding {encoding!r} with a string value; pass a list of bytes.",
        code,
    )


def _decode_base64(text: str, *, label: str, code: str) -> bytes:
    cleaned = "".join(text.split())
    try:
        return base64.b64decode(cleaned.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise _error(
            f"{label} is not valid base64 data: {exc}.",
            code,
            encoding="base64",
        ) from exc


def _raw_summary(raw: bytes | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    limit = 64
    shown = raw[:limit]
    hex_text = "0x" + shown.hex()
    if len(raw) > limit:
        hex_text += "..."
    item: dict[str, Any] = {"size": len(raw), "hex": hex_text}
    core = raw.rstrip(b"\x00")
    if (
        0 < len(core) <= limit
        and all(32 <= byte <= 126 or byte in (9, 10, 13) for byte in core)
    ):
        item["text"] = core.decode("ascii")
    return item


def _raw_hex(raw: bytes | None, limit: int = 64) -> str | None:
    if raw is None:
        return None
    shown = raw[:limit].hex()
    suffix = "..." if len(raw) > limit else ""
    return ("0x" + shown + suffix) if shown or suffix else "0x"


def _normalize_signature(value: Any, index: int) -> str:
    if isinstance(value, (bytes, bytearray)):
        try:
            text = bytes(value).decode("ascii")
        except UnicodeDecodeError as exc:
            raise _error(
                f"Raw signature at operation {index} must be ASCII.",
                "invalid_signature",
            ) from exc
    elif isinstance(value, str):
        text = value
    else:
        raise _error(
            f"Raw signature at operation {index} must be a four-character string.",
            "invalid_signature",
        )
    if len(text) != 4:
        raise _error(
            f"Raw signature at operation {index} must be exactly four characters: {value!r}.",
            "invalid_signature",
            signature=value,
        )
    if any(ord(ch) < 32 or ord(ch) > 126 for ch in text):
        raise _error(
            f"Raw signature at operation {index} must contain printable ASCII characters: {value!r}.",
            "invalid_signature",
            signature=value,
        )
    return text.upper()


def _normalize_occurrence(value: Any, *, default: int | None, label: str) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise _error(f"{label} occurrence must be a nonnegative integer.", "invalid_occurrence")
    if value < 0:
        raise _error(f"{label} occurrence must be zero or greater.", "invalid_occurrence")
    return value


def _normalize_operation(
    raw: Any,
    index: int,
    *,
    formid_resolver: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise _error(
            f"Operation {index} must be an object.",
            "invalid_operation",
            index=index,
        )
    op_key = raw.get("op", raw.get("operation"))
    if not isinstance(op_key, str) or not op_key.strip():
        raise _error(
            f"Operation {index} requires op set to set, insert, or remove.",
            "invalid_operation",
            index=index,
        )
    op = op_key.strip().lower()
    if op not in OPS:
        raise _error(
            f"Operation {index} has invalid op {op_key!r}. Use set, insert, or remove.",
            "invalid_operation",
            index=index,
            allowedOps=list(OPS),
        )

    raw_spec = raw.get("raw") if isinstance(raw.get("raw"), dict) else None
    sig_key = next((key for key in RAW_SIG_KEYS if key in raw), None)
    path_key = next((key for key in PATH_KEYS if key in raw), None)
    if raw_spec is not None:
        sig_key = sig_key or next((key for key in RAW_SIG_KEYS if key in raw_spec), None)
        if path_key:
            raise _error(
                f"Operation {index} cannot combine a schema path with a raw signature.",
                "invalid_operation",
                index=index,
            )
    if sig_key and path_key:
        raise _error(
            f"Operation {index} cannot combine a schema path with a raw signature.",
            "invalid_operation",
            index=index,
        )
    if not sig_key and not path_key:
        raise _error(
            f"Operation {index} requires path for schema edits or signature for raw edits.",
            "invalid_operation",
            index=index,
        )

    if sig_key:
        source = raw_spec if (raw_spec is not None and sig_key in raw_spec) else raw
        signature = _normalize_signature(source.get(sig_key), index)
        if op == "insert":
            occurrence = _normalize_occurrence(
                raw.get("occurrence"), default=None, label=f"Operation {index} raw"
            )
        else:
            occurrence = _normalize_occurrence(
                raw.get("occurrence"), default=0, label=f"Operation {index} raw"
            )
        payload_value = None
        payload_present = False
        if raw_spec is not None and "payload" in raw_spec:
            payload_value = raw_spec["payload"]
            payload_present = True
        else:
            for key in PAYLOAD_KEYS:
                if key in raw:
                    payload_value = raw[key]
                    payload_present = True
                    break
        if op in ("set", "insert"):
            if not payload_present:
                raise _error(
                    f"Raw {op} operation {index} for {signature} requires a payload.",
                    "invalid_raw_payload",
                    index=index,
                    signature=signature,
                )
            encoding_hint = None
            for key in ENCODING_KEYS:
                if key in raw:
                    encoding_hint = raw[key]
                    break
            payload = _parse_raw_payload(
                payload_value,
                encoding_hint=encoding_hint,
                index=index,
                signature=signature,
                formid_resolver=formid_resolver,
            )
        else:
            if payload_present:
                raise _error(
                    f"Raw remove operation {index} for {signature} does not take a payload.",
                    "invalid_operation",
                    index=index,
                    signature=signature,
                )
            payload = None
        return {
            "index": index,
            "kind": "raw",
            "op": op,
            "signature": signature,
            "occurrence": occurrence,
            "payload": payload,
        }

    source = raw_spec if (raw_spec is not None and path_key in raw_spec) else raw
    path_value = source.get(path_key)
    if not isinstance(path_value, str) or not path_value.strip():
        raise _error(
            f"Operation {index} schema path must be a nonempty string.",
            "invalid_path",
            index=index,
        )
    path = path_value.strip()
    occurrence = _normalize_occurrence(
        raw.get("occurrence"), default=0, label=f"Operation {index} schema"
    )
    if op == "insert":
        if occurrence != 0:
            raise _error(
                f"Schema insert operation {index} does not accept a nonzero occurrence.",
                "invalid_occurrence",
                index=index,
                path=path,
            )
        if "value" not in raw:
            raise _error(
                f"Schema insert operation {index} for {path} requires a value.",
                "invalid_value",
                index=index,
                path=path,
            )
        return {
            "index": index,
            "kind": "schema",
            "op": op,
            "path": path,
            "occurrence": 0,
            "value": raw["value"],
        }
    if op == "set":
        if "value" not in raw:
            raise _error(
                f"Schema set operation {index} for {path} requires a value.",
                "invalid_value",
                index=index,
                path=path,
            )
        return {
            "index": index,
            "kind": "schema",
            "op": op,
            "path": path,
            "occurrence": occurrence,
            "value": raw["value"],
        }
    return {
        "index": index,
        "kind": "schema",
        "op": op,
        "path": path,
        "occurrence": occurrence,
    }


def _flatten_snapshot_fields(snapshot: Any) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[int] = set()

    def add(field: Any) -> None:
        key = id(field)
        if key in seen:
            return
        seen.add(key)
        entries.append({"field": field, "value": field.value})

    def walk_field(field: Any) -> None:
        add(field)
        walk_value(field.value)

    def walk_value(value: Any) -> None:
        kind = getattr(value, "kind", "")
        if kind == "struct":
            for child in getattr(value, "fields", ()) or ():
                walk_field(child)
        elif kind == "array":
            for item in getattr(value, "items", ()) or ():
                walk_value(item)

    for field in getattr(snapshot, "fields", ()) or ():
        walk_field(field)
    return entries


def _match_schema_fields(snapshot: Any, path: str) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    seen: set[int] = set()
    for entry in _flatten_snapshot_fields(snapshot):
        field = entry["field"]
        value = entry["value"]
        paths = {str(field.path)}
        schema_path = getattr(value, "schema_path", None)
        if schema_path:
            paths.add(str(schema_path))
        if path in paths:
            key = id(field)
            if key not in seen:
                seen.add(key)
                matches.append(entry)
    return matches


def _available_schema_paths(snapshot: Any, limit: int = 24) -> list[str]:
    paths: list[str] = []
    for entry in _flatten_snapshot_fields(snapshot):
        field = entry["field"]
        value = entry["value"]
        candidates = [str(field.path)]
        schema_path = getattr(value, "schema_path", None)
        if schema_path and str(schema_path) not in candidates:
            candidates.append(str(schema_path))
        for candidate in candidates:
            if candidate not in paths:
                paths.append(candidate)
                if len(paths) >= limit:
                    return paths
    return paths


class _FormIdResolver:
    """Resolve a FormID value through the engine callback or the target plugin."""

    def __init__(
        self,
        *,
        plugin: Any,
        plugin_name: str,
        masters: list[str],
        lookup: Callable[[Any], Any] | None,
        symbol_resolver: Callable[[Any], Any] | None = None,
        ensure_master: Callable[[str], None] | None = None,
    ) -> None:
        self.plugin = plugin
        self.plugin_name = plugin_name
        self.masters = masters
        self.lookup = lookup
        self.symbol_resolver = symbol_resolver
        self.ensure_master = ensure_master
        self.plugin_key = _plugin_name_key(plugin_name)
        self.master_keys = [_plugin_name_key(master) for master in masters]
        self.local_records: list[dict[str, Any]] = []
        for record in _iter_plugin_records(plugin):
            raw = int(record.form_id)
            self.local_records.append(
                {
                    "raw": raw,
                    "object_id": raw & 0xFFFFFF,
                    "record": record,
                }
            )

    def _resolve_symbol(self, symbol: str) -> tuple[int, dict[str, Any]]:
        if self.symbol_resolver is None:
            raise _error(
                f"Symbolic reference {symbol!r} has no definition in this plan.",
                "unknown_symbol",
                symbol=symbol,
            )
        try:
            result = self.symbol_resolver(symbol)
        except EditingError:
            raise
        except Exception as exc:
            raise _error(
                f"Symbolic reference {symbol!r} could not be resolved: {_short_error(exc)}",
                "unknown_symbol",
                symbol=symbol,
            ) from exc
        if result is None:
            raise _error(
                f"Symbolic reference {symbol!r} is not defined by this plan.",
                "unknown_symbol",
                symbol=symbol,
            )
        meta: dict[str, Any] = {}
        raw_value: Any = result
        if isinstance(result, dict):
            meta = dict(result)
            raw_value = meta.get(
                "rawFormId", meta.get("formId", meta.get("raw"))
            )
        if isinstance(raw_value, str):
            parsed = parse_form_id(raw_value)
            if parsed is None:
                raise _error(
                    f"Symbolic reference {symbol!r} has an invalid FormID: {raw_value!r}.",
                    "invalid_form_id",
                    symbol=symbol,
                )
            raw = int(parsed) & 0xFFFFFFFF
        elif isinstance(raw_value, bool) or not isinstance(raw_value, int):
            raise _error(
                f"Symbolic reference {symbol!r} did not resolve to a FormID.",
                "invalid_form_id",
                symbol=symbol,
            )
        else:
            raw = int(raw_value) & 0xFFFFFFFF
        resolution: dict[str, Any] = {
            "query": symbol,
            "rawFormId": hex32(raw),
            "origin": str(meta.get("origin") or meta.get("plugin") or self.plugin_name),
            "objectId": hex24(raw & 0xFFFFFF),
            "resolved": True,
            "source": "symbol",
            "symbol": symbol,
        }
        for key in ("signature", "editorId", "winningPlugin"):
            if meta.get(key) is not None:
                resolution[key] = meta[key]
        return raw, resolution

    def _raw_for_origin(
        self,
        origin_key: str,
        object_id: int,
        *,
        display_origin: str | None = None,
    ) -> tuple[int, str]:
        key = _plugin_name_key(origin_key)
        object_id &= 0xFFFFFF
        if key == self.plugin_key:
            slot = len(self.masters)
            if slot > 0xFF:
                raise _error(
                    "Target plugin has too many masters to store a local FormID.",
                    "form_id_overflow",
                    origin=display_origin or origin_key,
                )
            return ((slot << 24) | object_id) & 0xFFFFFFFF, self.plugin_name
        for index, master in enumerate(self.masters):
            if self.master_keys[index] == key:
                return ((index << 24) | object_id) & 0xFFFFFFFF, master
        if self.ensure_master is not None:
            self.ensure_master(display_origin or origin_key)
            for index, master in enumerate(self.masters):
                if _plugin_name_key(master) == key:
                    return ((index << 24) | object_id) & 0xFFFFFFFF, master
            return ((len(self.masters) << 24) | object_id) & 0xFFFFFFFF, display_origin or origin_key
        raise _error(
            f"FormID target origin {origin_key!r} is not the target plugin or one of its "
            f"masters ({', '.join(self.masters) or 'none'}). Add the master before editing.",
            "form_id_missing_master",
            origin=origin_key,
            masters=list(self.masters),
        )

    def _local_record(self, origin_key: str, object_id: int, raw_hint: int | None = None) -> dict[str, Any] | None:
        if _plugin_name_key(origin_key) != self.plugin_key:
            return None
        for item in self.local_records:
            if raw_hint is not None and item["raw"] == raw_hint:
                return item
            if item["object_id"] == (object_id & 0xFFFFFF):
                return item
        return None

    def _summarize_record(self, record: Any) -> dict[str, Any]:
        summary = _record_summary(record, self.plugin_name)
        return {
            "signature": summary["signature"],
            "editorId": summary["editorId"],
            "formId": summary["formId"],
            "plugin": self.plugin_name,
        }

    def _from_callback_result(self, query: Any, result: Any) -> dict[str, Any] | None:
        if not isinstance(result, dict):
            return None
        origin = result.get("origin")
        object_id = result.get("object_id")
        row = result.get("record") if isinstance(result.get("record"), dict) else None
        if origin is None and row is not None:
            origin = row.get("origin")
        if object_id is None and row is not None:
            object_id = row.get("object_id")
        if origin is None or object_id is None:
            return None
        try:
            object_int = int(object_id)
        except (TypeError, ValueError):
            return None
        raw, display_origin = self._raw_for_origin(str(origin), object_int)
        resolution: dict[str, Any] = {
            "query": query,
            "rawFormId": hex32(raw),
            "origin": display_origin,
            "objectId": hex24(object_int),
            "resolved": True,
            "source": "index",
        }
        if row is not None:
            if row.get("signature") is not None:
                resolution["signature"] = str(row["signature"])
            if row.get("editor_id") is not None or row.get("editorId") is not None:
                resolution["editorId"] = row.get("editor_id", row.get("editorId"))
            winning = row.get("plugin_display", row.get("winningPlugin", row.get("plugin")))
            if winning is not None:
                resolution["winningPlugin"] = str(winning)
            if result.get("match") is not None:
                resolution["match"] = str(result["match"])
            if row.get("model_path") is not None:
                resolution["model"] = str(row["model_path"])
        return resolution

    def resolve(self, value: Any) -> tuple[int, dict[str, Any]]:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise _error(
                f"FormID field requires a FormID, EditorID string, or integer; got {type(value).__name__}.",
                "invalid_form_id",
            )
        query = value.strip() if isinstance(value, str) else value
        if isinstance(query, str) and not query:
            raise _error("FormID value is empty.", "invalid_form_id")
        if isinstance(query, str) and query.startswith("$"):
            return self._resolve_symbol(query)

        if self.lookup is not None:
            try:
                result = self.lookup(query)
            except Exception:
                result = None
            resolution = self._from_callback_result(query, result)
            if resolution is not None:
                raw_int = int(resolution["rawFormId"], 16)
                return raw_int, resolution

        # Parse explicit plugin prefix and numeric form.
        explicit_plugin: str | None = None
        numeric_text: Any = query
        if isinstance(query, str):
            text = query.strip()
            if text.lower().startswith("formid:"):
                numeric_text = text.split(":", 1)[1].strip()
            elif ":" in text:
                left, right = text.split(":", 1)
                explicit_plugin = left.strip() or None
                numeric_text = right.strip()
            else:
                numeric_text = text
        numeric = parse_form_id(numeric_text) if not isinstance(numeric_text, int) else (numeric_text & 0xFFFFFFFF)

        if numeric is None:
            # Exact EditorID in the current target plugin.
            wanted = str(query).strip().casefold()
            local = None
            for item in self.local_records:
                editor = _record_editor_id(item["record"])
                if editor and editor.casefold() == wanted:
                    local = item
                    break
            if local is None:
                raise _error(
                    f"FormID value {query!r} did not resolve to a FormID or an EditorID in {self.plugin_name}.",
                    "invalid_form_id",
                    value=query,
                )
            object_id = local["object_id"]
            raw, display_origin = self._raw_for_origin(self.plugin_key, object_id)
            summary = self._summarize_record(local["record"])
            return raw, {
                "query": query,
                "rawFormId": hex32(raw),
                "origin": display_origin,
                "objectId": hex24(object_id),
                "resolved": True,
                "source": "plugin",
                "match": "editorid",
                **summary,
            }

        raw_input = int(numeric) & 0xFFFFFFFF
        if explicit_plugin:
            origin_key = _plugin_name_key(explicit_plugin)
        else:
            high = (raw_input >> 24) & 0xFF
            if high < len(self.masters):
                origin_key = self.master_keys[high]
            else:
                origin_key = self.plugin_key
        object_id = raw_input & 0xFFFFFF
        is_local = origin_key == self.plugin_key

        if is_local:
            local = self._local_record(origin_key, object_id, raw_input)
            if local is None:
                raise _error(
                    f"No record with local FormID {hex32(raw_input)} exists in {self.plugin_name}.",
                    "form_id_not_found",
                    value=query,
                    formId=hex32(raw_input),
                )
            object_id = local["object_id"]
            raw, display_origin = self._raw_for_origin(self.plugin_key, object_id)
            summary = self._summarize_record(local["record"])
            return raw, {
                "query": query,
                "rawFormId": hex32(raw),
                "origin": display_origin,
                "objectId": hex24(object_id),
                "resolved": True,
                "source": "plugin",
                "match": "formid",
                **summary,
            }

        # A master reference can be stored even when the master is not indexed.
        raw, display_origin = self._raw_for_origin(
            origin_key, object_id, display_origin=explicit_plugin
        )
        return raw, {
            "query": query,
            "rawFormId": hex32(raw),
            "origin": display_origin,
            "objectId": hex24(object_id),
            "resolved": False,
            "source": "formid",
        }


def _coerce_schema_value(
    value: Any,
    template: Any,
    *,
    node: Any,
    runtime: _SchemaRuntime,
    index: dict[str, Any] | None,
    path: str,
    address: Any,
    form_ids: _FormIdResolver,
    resolutions: list[dict[str, Any]],
    index_number: int,
) -> Any:
    from bethkit.records import _wire

    kind = getattr(template, "kind", "")
    if kind == "struct":
        if not isinstance(value, dict):
            raise _error(
                f"Schema value for {path} at operation {index_number} must be an object.",
                "invalid_value",
                path=path,
            )
        child_fields = list(getattr(template, "fields", ()) or ())
        key_map: dict[str, Any] = {}
        for field in child_fields:
            for raw_key in (
                str(field.name),
                str(field.path),
                str(field.path).rsplit("/", 1)[-1],
            ):
                key_map.setdefault(raw_key.casefold(), field)
                if ":" in raw_key:
                    key_map.setdefault(raw_key.rsplit(":", 1)[-1].casefold(), field)
        supplied: dict[int, Any] = {}
        for user_key, user_value in value.items():
            if not isinstance(user_key, str) or not user_key.strip():
                raise _error(
                    f"Schema value for struct {path} at operation {index_number} has an invalid key.",
                    "invalid_value",
                    path=path,
                )
            match = key_map.get(user_key.strip().casefold())
            if match is None:
                raise _error(
                    f"Schema value for struct {path} at operation {index_number} has unknown field {user_key!r}.",
                    "invalid_value",
                    path=path,
                    field=user_key,
                    allowedFields=[str(item.name) for item in child_fields],
                )
            supplied[id(match)] = user_value
        new_fields = []
        for field in child_fields:
            if id(field) in supplied:
                child_node = index.get(str(field.path)) if index else None
                new_val = _coerce_schema_value(
                    supplied[id(field)],
                    field.value,
                    node=child_node,
                    runtime=runtime,
                    index=index,
                    path=str(field.path),
                    address=address,
                    form_ids=form_ids,
                    resolutions=resolutions,
                    index_number=index_number,
                )
                new_fields.append(field.model_copy(update={"value": new_val}))
            else:
                new_fields.append(field)
        return template.model_copy(update={"fields": tuple(new_fields)})

    if kind == "array":
        if not isinstance(value, (list, tuple)):
            raise _error(
                f"Schema value for array {path} at operation {index_number} must be a list.",
                "invalid_value",
                path=path,
            )
        if node is not None and getattr(node, "kind", "") == "subrecord":
            node = getattr(node, "payload", None)
        items = list(getattr(template, "items", ()) or ())
        item_node = getattr(node, "element", None) if node is not None else None
        fallback_item = items[0] if items else None
        if fallback_item is None and item_node is not None:
            fallback_item = _template_from_node(item_node, address, runtime, index=index)
        if fallback_item is None and value:
            raise _error(
                f"Cannot infer the array item schema for {path} at operation {index_number}.",
                "invalid_value",
                path=path,
            )
        new_items = []
        for item_index, item_value in enumerate(value):
            template_item = items[item_index] if item_index < len(items) else fallback_item
            new_items.append(
                _coerce_schema_value(
                    item_value,
                    template_item,
                    node=item_node,
                    runtime=runtime,
                    index=index,
                    path=f"{path}/[{item_index}]",
                    address=address,
                    form_ids=form_ids,
                    resolutions=resolutions,
                    index_number=index_number,
                )
            )
        return template.model_copy(update={"items": tuple(new_items)})

    scalar_kind = str(kind)
    if scalar_kind == "form_id":
        raw, resolution = form_ids.resolve(value)
        resolution = {**resolution, "fieldPath": path}
        resolutions.append(resolution)
        return template.model_copy(update={"value": raw})
    if scalar_kind == "string":
        if not isinstance(value, str):
            raise _error(
                f"Schema value for {path} at operation {index_number} must be a string.",
                "invalid_value",
                path=path,
            )
        return template.model_copy(update={"value": value})
    if scalar_kind in ("int", "uint", "enum", "flags"):
        if isinstance(value, bool):
            raise _error(
                f"Boolean values are not native integer fields; pass 0 or 1 for {path} at operation {index_number}.",
                "invalid_value",
                path=path,
            )
        if not isinstance(value, int):
            raise _error(
                f"Schema value for {path} at operation {index_number} must be an integer.",
                "invalid_value",
                path=path,
            )
        return template.model_copy(update={"value": int(value)})
    if scalar_kind == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _error(
                f"Schema value for {path} at operation {index_number} must be a number.",
                "invalid_value",
                path=path,
            )
        number = float(value)
        if not math.isfinite(number):
            raise _error(
                f"Schema value for {path} at operation {index_number} must be finite.",
                "invalid_value",
                path=path,
            )
        return template.model_copy(update={"value": number})
    if scalar_kind == "bytes":
        raw = _decode_bytes_value(
            value,
            label=f"Schema bytes value for {path} at operation {index_number}",
            code="invalid_value",
        )
        return template.model_copy(update={"value": tuple(raw)})
    raise _error(
        f"Unsupported schema scalar kind {scalar_kind!r} for {path}.",
        "invalid_value",
        path=path,
    )


def _open_record(
    data: bytes, plugin_name: str, raw_form_id: int
) -> tuple[Any, Any]:
    plugin = _open_plugin(data, plugin_name)
    try:
        record = plugin.find_record(raw_form_id)
    except Exception as exc:
        plugin.close()
        raise _error(
            f"Could not find record {hex32(raw_form_id)} after an edit: {_short_error(exc)}",
            "record_not_found",
            formId=hex32(raw_form_id),
        ) from exc
    if record is None:
        plugin.close()
        raise _error(
            f"Record {hex32(raw_form_id)} is missing from the staged plugin.",
            "record_not_found",
            formId=hex32(raw_form_id),
        )
    return plugin, record


def _patch_record_bytes(
    plugin: Any,
    raw_form_id: int,
    writable: Any,
) -> bytes:
    import bethkit as bk

    patcher = bk.PluginPatcher(plugin)
    try:
        patcher.replace_record(raw_form_id, writable)
        return patcher.write_to_bytes()
    finally:
        try:
            patcher.close()
        except Exception:
            pass


def _apply_schema_operation(
    current_bytes: bytes,
    *,
    raw_form_id: int,
    spec: dict[str, Any],
    target_name: str,
    runtime: _SchemaRuntime,
    masters: list[str],
    lookup: Callable[[Any], Any] | None,
    record_identity: dict[str, Any],
    symbol_resolver: Callable[[Any], Any] | None = None,
    ensure_master: Callable[[str], None] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    import bethkit as bk

    plugin = _open_plugin(current_bytes, target_name)
    editor = None
    writable = None
    try:
        record = plugin.find_record(raw_form_id)
        if record is None:
            raise _error(
                f"Record {hex32(raw_form_id)} is missing from the staged plugin.",
                "record_not_found",
                formId=hex32(raw_form_id),
            )
        try:
            snapshot = runtime.context.snapshot(record, localized=plugin.is_localized)
        except Exception as exc:
            signature = record.signature.decode("ascii", "replace")
            raise _error(
                f"Record {signature} {hex32(raw_form_id)} has no schema coverage for schema "
                f"edits: {_short_error(exc)}. Use a raw signature operation instead.",
                "schema_unavailable",
                signature=signature,
                formId=hex32(raw_form_id),
            ) from exc

        signature_text = bytes(record.signature).decode("ascii", "replace")
        index = runtime.node_index(signature_text)
        address = _placeholder_address(runtime, record, snapshot)
        path = spec["path"]
        op = spec["op"]
        occurrence = int(spec["occurrence"])
        form_ids = _FormIdResolver(
            plugin=plugin,
            plugin_name=target_name,
            masters=masters,
            lookup=lookup,
            symbol_resolver=symbol_resolver,
            ensure_master=ensure_master,
        )
        resolutions: list[dict[str, Any]] = []
        try:
            editor = runtime.context.edit(record, localized=plugin.is_localized)
        except Exception as exc:
            raise _error(
                f"Record {signature_text} {hex32(raw_form_id)} cannot be opened for schema "
                f"editing: {_short_error(exc)}",
                "schema_unavailable",
                signature=signature_text,
                formId=hex32(raw_form_id),
            ) from exc

        old_value = None
        new_value = None
        old_wire = None
        new_wire = None
        if op in ("set", "remove"):
            matches = _match_schema_fields(snapshot, path)
            if not matches:
                all_paths = _available_schema_paths(snapshot)
                details: dict[str, Any] = {
                    "index": spec["index"],
                    "path": path,
                    "availablePaths": all_paths,
                }
                suggestions = closest_path_matches(path, all_paths, limit=3) if all_paths else []
                if suggestions:
                    details["suggestions"] = suggestions
                if index is not None and path in index:
                    raise _error(
                        f"Schema path {path!r} exists in the schema but is absent from this "
                        "record; use insert to add it.",
                        "path_not_present",
                        **details,
                    )
                raise _error(
                    f"Schema path {path!r} does not exist on {signature_text} record "
                    f"{hex32(raw_form_id)}.",
                    "invalid_path",
                    **details,
                )
            if occurrence >= len(matches):
                raise _error(
                    f"Schema path {path!r} has {len(matches)} occurrence(s); occurrence "
                    f"{occurrence} is out of range.",
                    "invalid_occurrence",
                    index=spec["index"],
                    path=path,
                    occurrence=occurrence,
                    count=len(matches),
                )
            chosen = matches[occurrence]
            field = chosen["field"]
            old_wire = chosen["value"]
            old_value = _json_wire_value(old_wire)
            if op == "set":
                node = None
                if index:
                    schema_path = getattr(old_wire, "schema_path", None)
                    if schema_path:
                        node = index.get(str(schema_path))
                    if node is None:
                        node = index.get(str(field.path))
                    if node is None:
                        node = index.get(path)
                new_wire = _coerce_schema_value(
                    spec["value"],
                    old_wire,
                    node=node,
                    runtime=runtime,
                    index=index,
                    path=path,
                    address=address,
                    form_ids=form_ids,
                    resolutions=resolutions,
                    index_number=spec["index"],
                )
                try:
                    editor.set_at(field.address, new_wire)
                except Exception as exc:
                    raise _error(
                        f"Schema set failed for {path} occurrence {occurrence} at operation "
                        f"{spec['index']}: {_short_error(exc)}",
                        "invalid_value",
                        index=spec["index"],
                        path=path,
                        occurrence=occurrence,
                    ) from exc
                new_value = _json_wire_value(new_wire)
            else:
                try:
                    editor.remove(field.address)
                except Exception as exc:
                    raise _error(
                        f"Schema remove failed for {path} occurrence {occurrence} at operation "
                        f"{spec['index']}: {_short_error(exc)}",
                        "invalid_remove",
                        index=spec["index"],
                        path=path,
                        occurrence=occurrence,
                    ) from exc
                new_value = None
        else:
            canonical_node = None
            canonical_path = path
            if index is not None:
                canonical_path = path
                canonical_node = index.get(path)
                if canonical_node is None and path.endswith("/payload"):
                    parent = path[: -len("/payload")]
                    if parent in index and index[parent].kind == "subrecord":
                        canonical_path = parent
                        canonical_node = index[parent]
            if canonical_node is None:
                raise _error(
                    f"Schema path {path!r} does not exist in the schema for {signature_text}.",
                    "invalid_path",
                    index=spec["index"],
                    path=path,
                )
            if canonical_node.kind != "subrecord":
                raise _error(
                    f"Schema insert path {path!r} must be a schema subrecord path, not "
                    f"{canonical_node.kind}.",
                    "invalid_path",
                    index=spec["index"],
                    path=path,
                )
            existing = _match_schema_fields(snapshot, canonical_path)
            if not existing and path != canonical_path:
                existing = _match_schema_fields(snapshot, path)
            if existing:
                raise _error(
                    f"Schema path {canonical_path!r} is already present in {signature_text} "
                    f"record {hex32(raw_form_id)}; use set or remove.",
                    "path_already_exists",
                    index=spec["index"],
                    path=path,
                )
            value_node = canonical_node.payload
            template = _template_from_node(
                value_node, address, runtime, index=index
            )
            new_wire = _coerce_schema_value(
                spec["value"],
                template,
                node=value_node,
                runtime=runtime,
                index=index,
                path=canonical_path,
                address=address,
                form_ids=form_ids,
                resolutions=resolutions,
                index_number=spec["index"],
            )
            insert_value: Any
            if new_wire.kind == "bytes":
                insert_value = bytes(new_wire.value or ())
            elif new_wire.kind == "form_id":
                from bethkit.records._values import FormId

                insert_value = FormId(raw=int(new_wire.value))
            elif new_wire.kind in ("struct", "array"):
                insert_value = new_wire
            else:
                insert_value = new_wire.value
            try:
                editor.insert(canonical_path, insert_value)
            except Exception as exc:
                raise _error(
                    f"Schema insert failed for {path!r} at operation {spec['index']}: "
                    f"{_short_error(exc)}",
                    "invalid_value",
                    index=spec["index"],
                    path=path,
                ) from exc
            new_value = _json_wire_value(new_wire)

        try:
            writable = editor.finish()
            editor = None
        except Exception as exc:
            raise _error(
                f"Schema {op} failed for {path!r} at operation {spec['index']}: "
                f"{_short_error(exc)}",
                "schema_edit_failed",
                index=spec["index"],
                path=path,
                occurrence=occurrence,
            ) from exc
        new_bytes = _patch_record_bytes(plugin, raw_form_id, writable)
        result = _build_operation_result(
            spec,
            record_identity=record_identity,
            old_value=old_value,
            new_value=new_value,
            resolutions=resolutions,
        )
        return new_bytes, result
    finally:
        if editor is not None:
            try:
                editor.close()
            except Exception:
                pass
        if writable is not None:
            try:
                writable.close()
            except Exception:
                pass
        try:
            plugin.close()
        except Exception:
            pass


def _apply_raw_operation(
    current_bytes: bytes,
    *,
    raw_form_id: int,
    spec: dict[str, Any],
    target_name: str,
    record_identity: dict[str, Any],
) -> tuple[bytes, dict[str, Any]]:
    import bethkit as bk

    plugin = _open_plugin(current_bytes, target_name)
    writable = None
    try:
        record = plugin.find_record(raw_form_id)
        if record is None:
            raise _error(
                f"Record {hex32(raw_form_id)} is missing from the staged plugin.",
                "record_not_found",
                formId=hex32(raw_form_id),
            )
        signature = bytes(record.signature)
        flags = int(record.flags)
        form_version = int(record.form_version)
        subrecords: list[tuple[bytes, bytes]] = []
        count = int(record.subrecord_count())
        for sub_index in range(count):
            sub = record.subrecord_at(sub_index)
            subrecords.append((bytes(sub.signature), bytes(sub.raw_bytes)))

        target_sig = spec["signature"].encode("ascii")
        occurrence = spec["occurrence"]
        op = spec["op"]
        indices = [i for i, (sig, _) in enumerate(subrecords) if sig == target_sig]
        old_payload: bytes | None = None
        new_payload: bytes | None = None
        effective_occurrence = occurrence
        if op == "set":
            assert occurrence is not None
            if occurrence >= len(indices):
                raise _error(
                    f"Raw signature {spec['signature']} has {len(indices)} occurrence(s); "
                    f"occurrence {occurrence} at operation {spec['index']} is out of range.",
                    "invalid_occurrence",
                    index=spec["index"],
                    signature=spec["signature"],
                    occurrence=occurrence,
                    count=len(indices),
                )
            position = indices[occurrence]
            old_payload = subrecords[position][1]
            new_payload = spec["payload"]
            subrecords[position] = (subrecords[position][0], new_payload)
        elif op == "remove":
            assert occurrence is not None
            if occurrence >= len(indices):
                raise _error(
                    f"Raw signature {spec['signature']} has {len(indices)} occurrence(s); "
                    f"occurrence {occurrence} at operation {spec['index']} is out of range.",
                    "invalid_occurrence",
                    index=spec["index"],
                    signature=spec["signature"],
                    occurrence=occurrence,
                    count=len(indices),
                )
            position = indices[occurrence]
            old_payload = subrecords[position][1]
            new_payload = None
            subrecords.pop(position)
        else:
            # Insert before occurrence, or after the last existing signature occurrence.
            new_payload = spec["payload"]
            if occurrence is None:
                if indices:
                    position = indices[-1] + 1
                    effective_occurrence = len(indices)
                else:
                    position = len(subrecords)
                    effective_occurrence = 0
            else:
                if occurrence > len(indices):
                    raise _error(
                        f"Raw signature {spec['signature']} has {len(indices)} occurrence(s); "
                        f"insert occurrence {occurrence} at operation {spec['index']} is out of range.",
                        "invalid_occurrence",
                        index=spec["index"],
                        signature=spec["signature"],
                        occurrence=occurrence,
                        count=len(indices),
                    )
                if occurrence < len(indices):
                    position = indices[occurrence]
                else:
                    position = indices[-1] + 1 if indices else len(subrecords)
                effective_occurrence = occurrence
            subrecords.insert(position, (target_sig, new_payload))

        writable = bk.WritableRecord.new(signature, flags, int(record.form_id), form_version)
        for sig, payload in subrecords:
            writable.add_subrecord(sig, payload)
        new_bytes = _patch_record_bytes(plugin, raw_form_id, writable)
        result = _build_operation_result(
            spec,
            record_identity=record_identity,
            old_value=_raw_hex(old_payload),
            new_value=_raw_hex(new_payload),
            old_raw=old_payload,
            new_raw=new_payload,
            effective_occurrence=effective_occurrence,
        )
        return new_bytes, result
    finally:
        if writable is not None:
            try:
                writable.close()
            except Exception:
                pass
        try:
            plugin.close()
        except Exception:
            pass


def _build_operation_result(
    spec: dict[str, Any],
    *,
    record_identity: dict[str, Any],
    old_value: Any,
    new_value: Any,
    resolutions: list[dict[str, Any]] | None = None,
    old_raw: bytes | None = None,
    new_raw: bytes | None = None,
    effective_occurrence: int | None = None,
) -> dict[str, Any]:
    resolution_list = list(resolutions or [])
    if (
        spec.get("kind") == "raw"
        and spec.get("formIdResolutions")
        and not resolution_list
    ):
        resolution_list = list(spec.get("formIdResolutions") or [])
    occurrence = (
        effective_occurrence if effective_occurrence is not None else spec.get("occurrence")
    )
    result: dict[str, Any] = {
        "index": spec["index"],
        "op": spec["op"],
        "kind": spec["kind"],
        "record": {
            "signature": record_identity.get("signature"),
            "formId": record_identity.get("formId"),
            "editorId": record_identity.get("editorId"),
        },
        "occurrence": occurrence,
        "old": old_value,
        "new": new_value,
    }
    if spec["kind"] == "schema":
        path = spec["path"]
        result["path"] = path
        result["fieldPath"] = path
        result["changed"] = old_value != new_value
        result["oldValue"] = old_value
        result["newValue"] = new_value
        summary = (
            f"{spec['op']} {path} [occurrence {occurrence if occurrence is not None else 0}]: "
            f"{_format_value(old_value)} -> {_format_value(new_value)}"
        )
    else:
        sig = spec["signature"]
        result["signature"] = sig
        result["changed"] = old_raw != new_raw
        result["oldRaw"] = _raw_summary(old_raw)
        result["newRaw"] = _raw_summary(new_raw)
        result["oldHex"] = _raw_hex(old_raw)
        result["newHex"] = _raw_hex(new_raw)
        result["oldValue"] = result["oldHex"]
        result["newValue"] = result["newHex"]
        summary = (
            f"{spec['op']} raw {sig} "
            f"[occurrence {occurrence if occurrence is not None else 0}]: "
            f"{_format_value(old_value)} -> {_format_value(new_value)}"
        )
    if resolution_list:
        result["formIdResolutions"] = resolution_list
        if len(resolution_list) == 1:
            result["formId"] = resolution_list[0]
        primary = resolution_list[0]
        if primary.get("resolved"):
            target_bits = [
                str(bit)
                for bit in (
                    primary.get("signature"),
                    primary.get("editorId"),
                    primary.get("winningPlugin"),
                )
                if bit
            ]
            target = " ".join(target_bits) if target_bits else "resolved record"
            summary += f" (FormID {primary.get('rawFormId')} -> {target})"
        else:
            summary += (
                f" (FormID {primary.get('rawFormId')} -> {primary.get('origin')} "
                f"{primary.get('objectId')}, unresolved in index)"
            )
    result["summary"] = summary
    return result


def _inspect_schema(
    runtime: _SchemaRuntime,
    plugin: Any,
    record: Any,
    record_identity: dict[str, Any],
) -> dict[str, Any]:
    signature = record_identity["signature"]
    form_hex = record_identity["formId"]
    decoded = False
    decode_error: str | None = None
    warnings: list[str] = []
    findings: list[dict[str, Any]] = []
    try:
        runtime.context.snapshot(record, localized=plugin.is_localized)
        decoded = True
    except Exception as exc:
        decode_error = _short_error(exc)
        message = (
            f"Schema coverage is unavailable for {signature} {form_hex}: {decode_error}. "
            "Raw edits still apply without schema validation."
        )
        warnings.append(message)
        findings.append(
            {
                "severity": "warning",
                "kind": "schema_unavailable",
                "code": "schema_unavailable",
                "message": message,
                "signature": signature,
                "formId": form_hex,
            }
        )
    if decoded:
        try:
            report = runtime.context.validate(
                record,
                localized=plugin.is_localized,
                xedit_compatible=True,
            )
        except Exception as exc:
            message = (
                f"Schema validation is unavailable for {signature} {form_hex}: "
                f"{_short_error(exc)}."
            )
            warnings.append(message)
            findings.append(
                {
                    "severity": "warning",
                    "kind": "schema_validation_unavailable",
                    "code": "schema_validation_unavailable",
                    "message": message,
                    "signature": signature,
                    "formId": form_hex,
                }
            )
        else:
            for diagnostic in getattr(report, "diagnostics", ()) or ():
                native_severity = str(getattr(diagnostic, "severity", "warning"))
                severity = "info" if native_severity == "information" else "warning"
                message = str(getattr(diagnostic, "message", "") or "")
                code = str(getattr(diagnostic, "code", "") or "schema_diagnostic")
                path = getattr(diagnostic, "path", None)
                finding: dict[str, Any] = {
                    "severity": severity,
                    "kind": f"schema_{code}",
                    "code": code,
                    "message": message,
                    "signature": signature,
                    "formId": form_hex,
                    "nativeSeverity": native_severity,
                }
                if path:
                    finding["path"] = str(path)
                findings.append(finding)
                warnings.append(message)
    return {
        "decoded": decoded,
        "error": decode_error,
        "warnings": warnings,
        "findings": findings,
    }


def _json_safe_value(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    if isinstance(value, dict):
        return {str(key): _json_safe_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe_value(item) for item in value]
    return value


def _json_safe_operations(operations: list[Any]) -> list[Any]:
    return [_json_safe_value(item) for item in operations]


def apply_record_operations_bytes(
    current_bytes: bytes,
    *,
    target_name: str,
    raw_form_id: int,
    masters: list[str],
    operations: list[dict[str, Any]] | None = None,
    specs: list[dict[str, Any]] | None = None,
    lookup: Callable[[Any], Any] | None = None,
    symbol_resolver: Callable[[Any], Any] | None = None,
    ensure_master: Callable[[str], None] | None = None,
    record_identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply normalized or raw edit operations to one serialized record.

    Reusable by record_edit and new-record creation. The function always works
    on plugin bytes and reopens the result through bethkit for schema findings.
    """
    if specs is None:
        if operations is None:
            raise _error(
                "operations must be a non-empty list of edit operation objects.",
                "invalid_operation",
            )
        initial_plugin = _open_plugin(current_bytes, target_name)
        try:
            initial_record = initial_plugin.find_record(raw_form_id)
            if initial_record is None:
                raise _error(
                    f"No record with FormID {hex32(raw_form_id)} exists in the target plugin.",
                    "record_not_found",
                    record=raw_form_id,
                )
            if record_identity is None:
                record_identity = _record_summary(initial_record, target_name)
            form_ids = _FormIdResolver(
                plugin=initial_plugin,
                plugin_name=target_name,
                masters=masters,
                lookup=lookup,
                symbol_resolver=symbol_resolver,
                ensure_master=ensure_master,
            )

            specs = []
            for index, raw_op in enumerate(operations):
                raw_resolutions: list[dict[str, Any]] = []

                def payload_resolver(value: Any) -> int:
                    raw, resolution = form_ids.resolve(value)
                    raw_resolutions.append(resolution)
                    return raw

                spec = _normalize_operation(
                    raw_op,
                    index,
                    formid_resolver=payload_resolver,
                )
                if raw_resolutions and spec["kind"] == "raw":
                    spec["formIdResolutions"] = raw_resolutions
                specs.append(spec)
        finally:
            initial_plugin.close()
    else:
        if record_identity is None:
            initial_plugin = _open_plugin(current_bytes, target_name)
            try:
                initial_record = initial_plugin.find_record(raw_form_id)
                if initial_record is None:
                    raise _error(
                        f"No record with FormID {hex32(raw_form_id)} exists in the target plugin.",
                        "record_not_found",
                        record=raw_form_id,
                    )
                record_identity = _record_summary(initial_record, target_name)
            finally:
                initial_plugin.close()

    runtime: _SchemaRuntime | None = None
    try:
        runtime = _SchemaRuntime()
        current = current_bytes
        operation_results: list[dict[str, Any]] = []
        for spec in specs:
            if spec["kind"] == "raw":
                current, op_result = _apply_raw_operation(
                    current,
                    raw_form_id=raw_form_id,
                    spec=spec,
                    target_name=target_name,
                    record_identity=record_identity,
                )
            else:
                current, op_result = _apply_schema_operation(
                    current,
                    raw_form_id=raw_form_id,
                    spec=spec,
                    target_name=target_name,
                    runtime=runtime,
                    masters=masters,
                    lookup=lookup,
                    record_identity=record_identity,
                    symbol_resolver=symbol_resolver,
                    ensure_master=ensure_master,
                )
            operation_results.append(op_result)

        final_plugin = _open_plugin(current, target_name)
        try:
            final_record = final_plugin.find_record(raw_form_id)
            if final_record is None:
                raise _error(
                    f"Record {hex32(raw_form_id)} is missing after the edits.",
                    "record_not_found",
                    formId=hex32(raw_form_id),
                )
            final_identity = _record_summary(final_record, target_name)
            schema_info = _inspect_schema(
                runtime, final_plugin, final_record, final_identity
            )
        finally:
            final_plugin.close()
        return {
            "draftBytes": current,
            "initialRecord": record_identity,
            "record": final_identity,
            "operations": operation_results,
            "schemaDecoded": bool(schema_info["decoded"]),
            "schemaError": schema_info["error"],
            "schemaWarnings": list(schema_info["warnings"]),
            "schemaFindings": list(schema_info["findings"]),
            "warnings": list(schema_info["warnings"]),
        }
    finally:
        if runtime is not None:
            runtime.close()


def record_edit(
    plugin: str | Path,
    record: Any,
    operations: list[dict[str, Any]],
    *,
    apply: bool = False,
    force: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    resolve_form_id: Callable[[Any], Any] | None = None,
    plan_id: str | None = None,
) -> dict[str, Any]:
    """Plan and optionally apply schema-path or raw subrecord edits to one record.

    ``plugin`` is a workspace-relative or absolute plugin path. ``record`` accepts
    a raw FormID or an exact EditorID in that plugin. Each operation is an object
    with ``op`` set to ``set``, ``insert``, or ``remove``.

    Schema operations use ``path`` (for example
    ``"STAT/1:Object Bounds/payload/0:X1"``) and ``value`` for set/insert.
    Raw operations use ``signature``, ``occurrence``, and an explicit ``payload``
    form such as ``{"hex": "0102"}``, ``{"base64": "AQI="}``,
    ``{"text": "abc"}``, ``"hex:0102"``, or ``"0x0102"``. Raw FormID payloads
    may use ``{"formid": value}`` or a base payload with ``formIds`` patches.

    The default result is a pending editing-core plan. ``apply=True`` applies it
    once after validation, with backup support. Pass ``plan_id`` to add this
    edit to an existing pending plan that targets the same plugin; symbolic
    references defined by that plan resolve in FormID fields and raw payloads.
    Invalid operations raise ``RecordEditError`` before any plan is created or
    target file is written.
    """

    if not isinstance(apply, bool):
        raise _error("apply must be true or false.", "invalid_apply")
    if not isinstance(force, bool):
        raise _error("force must be true or false.", "invalid_force")
    if not isinstance(operations, list) or not operations:
        raise _error(
            "operations must be a non-empty list of edit operation objects.",
            "invalid_operation",
        )

    target = resolve_target_path(plugin, workspace=workspace)
    if target.suffix.lower() not in PLUGIN_SUFFIXES:
        raise _error(
            f"Target must be an .esp, .esm, or .esl plugin: {target}",
            "invalid_plugin_extension",
            targetPath=str(target),
        )
    if target.name.lower() in OFFICIAL_MASTERS:
        raise _error(
            f"Refusing to edit an official master plugin: {target.name}",
            "official_master",
            targetPath=str(target),
        )
    if not target.is_file():
        raise _error(
            f"Target plugin not found: {target}",
            "plugin_not_found",
            targetPath=str(target),
        )

    from .service import append_plan_step, load_pending_plan
    from .store import read_draft

    existing_plan: dict[str, Any] | None = None
    if plan_id is not None:
        existing_plan = load_pending_plan(
            plan_id, target_path=target, home=home, workspace=workspace
        )
        current_bytes = read_draft(existing_plan)
    else:
        current_bytes = target.read_bytes()
    if not current_bytes:
        raise _error(
            f"Target plugin is empty: {target}",
            "invalid_plugin",
            targetPath=str(target),
        )

    # Find the record once to get its raw FormID and initial identity.
    initial_plugin = _open_plugin(current_bytes, target.name)
    try:
        initial_record = _find_record(initial_plugin, record)
        raw_form_id = int(initial_record.form_id)
        initial_identity = _record_summary(initial_record, target.name)
        masters = [str(master) for master in (initial_plugin.masters or [])]
    except Exception:
        initial_plugin.close()
        raise
    initial_plugin.close()

    symbolic_refs = list((existing_plan or {}).get("symbolicReferences") or [])
    symbol_usages: list[dict[str, Any]] = []
    symbol_resolver = _make_symbol_resolver(symbolic_refs, symbol_usages)
    applied_edit = apply_record_operations_bytes(
        current_bytes,
        target_name=target.name,
        raw_form_id=raw_form_id,
        operations=operations,
        masters=masters,
        lookup=resolve_form_id,
        symbol_resolver=symbol_resolver,
        record_identity=initial_identity,
    )
    final_bytes = applied_edit["draftBytes"]
    operation_results = applied_edit["operations"]
    final_identity = applied_edit["record"]
    schema_info = {
        "decoded": applied_edit["schemaDecoded"],
        "error": applied_edit["schemaError"],
        "warnings": applied_edit["schemaWarnings"],
        "findings": applied_edit["schemaFindings"],
    }

    all_changed = any(item.get("changed") for item in operation_results)
    schema_warnings = list(schema_info["warnings"])
    schema_findings = list(schema_info["findings"])
    report = {
        "targetPath": str(target),
        "plugin": target.name,
        "record": final_identity,
        "initialRecord": initial_identity,
        "masters": masters,
        "schemaDecoded": bool(schema_info["decoded"]),
        "schemaError": schema_info["error"],
        "schemaWarnings": schema_warnings,
        "schemaFindings": schema_findings,
        "warnings": schema_warnings,
        "operationCount": len(operation_results),
        "changed": all_changed,
        "operations": operation_results,
        "summary": [
            item["summary"] for item in operation_results
        ],
    }

    if existing_plan is not None:
        _append_symbol_references(symbolic_refs, symbol_usages, kind="record_edit")
        metadata = dict(existing_plan.get("metadata") or {})
        metadata["recordEdit"] = report
        combined_operations = list(existing_plan.get("operations") or [])
        combined_operations.extend(_json_safe_operations(operations))
        record_label = f"{final_identity['signature']} {final_identity['formId']}"
        if final_identity.get("editorId"):
            record_label += f" ({final_identity['editorId']})"

        def decorate(preview: dict[str, Any], combined: dict[str, Any]) -> None:
            report["validation"] = combined
            preview["recordEdit"] = report
            original_summary = preview.get("summary") or ""
            preview["summary"] = (
                f"{original_summary} Edit {record_label}: {len(operation_results)} "
                "operation(s). " + " | ".join(item["summary"] for item in operation_results)
            ).strip()
            preview["recordSummary"] = report["summary"]
            preview["validation"] = combined

        result = append_plan_step(
            plan_id,
            target_path=target,
            draft_bytes=final_bytes,
            operations=combined_operations,
            masters=masters,
            form_id_allocations=list(existing_plan.get("formIdAllocations") or []),
            symbolic_references=symbolic_refs,
            metadata=metadata,
            extra_findings=schema_findings,
            preview_update=decorate,
            home=home,
            workspace=workspace,
            apply=apply,
            force=force,
        )
        return _decorate_result(result, report)

    plan = create_plan(
        target,
        draft_bytes=final_bytes,
        operations=_json_safe_operations(operations),
        masters=masters,
        metadata={"recordEdit": report},
        home=home,
        workspace=workspace,
    )

    base_findings = list((plan.get("validation") or {}).get("findings") or [])
    combined_validation = validation_result(base_findings + schema_findings)

    report["validation"] = combined_validation
    preview = dict(plan.get("preview") or {})
    preview["recordEdit"] = report
    original_summary = preview.get("summary") or ""
    record_label = f"{final_identity['signature']} {final_identity['formId']}"
    if final_identity.get("editorId"):
        record_label += f" ({final_identity['editorId']})"
    preview["summary"] = (
        f"{original_summary} Edit {record_label}: {len(operation_results)} operation(s). "
        + " | ".join(item["summary"] for item in operation_results)
    ).strip()
    preview["recordSummary"] = report["summary"]
    preview["validation"] = combined_validation

    updated_plan = update_plan(
        plan["planId"],
        preview=preview,
        validation=combined_validation,
        metadata={"recordEdit": report},
        home=home,
    )

    if apply:
        applied = apply_plan(
            plan["planId"],
            home=home,
            workspace=workspace,
            force=force,
        )
        # Keep the schema warning findings on the stored applied plan as well.
        try:
            update_plan(
                plan["planId"],
                validation=combined_validation,
                home=home,
            )
        except Exception:
            pass
        applied["validation"] = combined_validation
        return _decorate_result(applied, report)
    return _decorate_result(updated_plan, report)


def _make_symbol_resolver(
    symbolic_refs: list[dict[str, Any]],
    usages: list[dict[str, Any]],
) -> Callable[[str], Any]:
    def resolver(symbol: str) -> Any:
        wanted = symbol.strip()
        for entry in symbolic_refs:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("symbol") or "").strip() != wanted:
                continue
            raw = entry.get("rawFormId")
            if raw is None:
                parsed = parse_form_id(entry.get("formId"))
                raw = int(parsed) if parsed is not None else None
            if raw is None:
                continue
            form_hex = entry.get("formId") or hex32(int(raw))
            usages.append(
                {
                    "symbol": wanted,
                    "formId": form_hex,
                    "rawFormId": int(raw),
                }
            )
            return {
                "rawFormId": int(raw),
                "formId": form_hex,
                "origin": entry.get("origin") or entry.get("plugin"),
                "signature": entry.get("signature"),
                "editorId": entry.get("editorId"),
                "symbol": wanted,
            }
        return None

    return resolver


def _append_symbol_references(
    symbolic_refs: list[dict[str, Any]],
    usages: list[dict[str, Any]],
    *,
    kind: str,
) -> None:
    for usage in usages:
        symbol = str(usage.get("symbol") or "").strip()
        for entry in symbolic_refs:
            if not isinstance(entry, dict) or str(entry.get("symbol") or "").strip() != symbol:
                continue
            references = entry.setdefault("references", [])
            record = {
                "kind": kind,
                "symbol": symbol,
                "formId": usage.get("formId") or entry.get("formId"),
                "rawFormId": usage.get("rawFormId", entry.get("rawFormId")),
            }
            if record not in references:
                references.append(record)
            break


def _decorate_result(result: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    out = dict(result)
    out["recordEdit"] = report
    out["schemaWarnings"] = list(report.get("schemaWarnings") or [])
    out["schemaFindings"] = list(report.get("schemaFindings") or [])
    out["record"] = report.get("record")
    out["operationResults"] = list(report.get("operations") or [])
    return out


__all__ = [
    "RecordEditError",
    "RAW_PAYLOAD_ENCODINGS",
    "record_edit",
]
