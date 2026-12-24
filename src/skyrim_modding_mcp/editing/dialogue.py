"""Dialogue authoring: DIAL topics and ordered INFO responses.

This module builds and edits dialogue topics (DIAL records) and their response
records (INFO records in a type 7 topic children group labeled by the parent
DIAL FormID). It supports symbolic references to records created in the same
plan, automatic master addition, preview/apply plans, and bethkit verification
before any plan is stored.

Public reusable API:
    create_dialogue(target, ...)
    dialogue_create = create_dialogue
    edit_dialogue(target, ...)
    dialogue_edit = edit_dialogue
    DialogueAuthoringError
"""

from __future__ import annotations

import copy
import math
import re
import struct
from pathlib import Path
from typing import Any, Callable

from ..dialogue import (
    CONDITION_OPERATOR_NAMES,
    EMOTION_NAMES,
    FAVOR_LEVEL_NAMES,
    LINE_FLAG_BITS,
    RESPONSE_FLAG_BITS,
    RUN_ON_NAMES,
    TOPIC_CATEGORY_NAMES,
    TOPIC_FLAG_BITS,
)
from ..ids import hex24, hex32, parse_form_id
from ..vmad import VmadError, parse_vmad
from . import field_edit as _field_edit
from . import new_records as _new_records
from . import records as _records
from . import vmad_edit as _vmad_edit
from .errors import EditingError
from .paths import EDIT_LOCK, resolve_target_path
from .plugins import OFFICIAL_MASTERS, PLUGIN_SUFFIXES
from .service import (
    append_plan_step,
    apply_plan,
    create_plan,
    discard_plan,
    load_pending_plan,
    update_plan,
)
from .store import load_plan, read_draft
from .validation import validation_result

DIAL_SIGNATURE = "DIAL"
INFO_SIGNATURE = "INFO"
DIAL_GROUP_LABEL = b"DIAL"
TOPIC_CHILDREN_GROUP_TYPE = 7
GROUP_REST = b"\x00" * 8
LOCALIZED_FLAG = 0x00000080
DEFAULT_FORM_VERSION = 44
MAX_SUBRECORD_BYTES = 0xFFFF
NULL_FORM_ID = 0
_UNSET = object()

DIAL_ORDER = (
    "EDID",
    "FULL",
    "PNAM",
    "BNAM",
    "QNAM",
    "DATA",
    "SNAM",
    "TIFC",
)

TOPIC_CATEGORY_ALIASES = {
    str(name).casefold(): value for value, name in TOPIC_CATEGORY_NAMES.items()
}
FAVOR_ALIASES = {
    str(name).casefold(): value for value, name in FAVOR_LEVEL_NAMES.items()
}
EMOTION_ALIASES = {
    str(name).casefold(): value for value, name in EMOTION_NAMES.items()
}
RUN_ON_ALIASES = {
    str(name).casefold(): value for value, name in RUN_ON_NAMES.items()
}
OPERATOR_ALIASES = {
    str(name): value for value, name in CONDITION_OPERATOR_NAMES.items()
}
TOPIC_FLAG_ALIASES = {
    str(name).casefold(): bit for bit, name in TOPIC_FLAG_BITS
}
RESPONSE_FLAG_ALIASES = {
    str(name).casefold(): bit for bit, name in RESPONSE_FLAG_BITS
}
LINE_FLAG_ALIASES = {
    str(name).casefold(): bit for bit, name in LINE_FLAG_BITS
}

DIAL_SCHEMA_PATHS = {
    "editorId": "DIAL/0:Editor ID/payload",
    "name": "DIAL/1:Name/payload",
    "priority": "DIAL/2:Priority/payload",
    "branch": "DIAL/3:Branch/payload",
    "quest": "DIAL/4:Quest/payload",
    "topicFlags": "DIAL/5:Data/payload/0:Topic Flags",
    "category": "DIAL/5:Data/payload/1:Category",
    "subtype": "DIAL/5:Data/payload/2:Subtype",
    "subtypeName": "DIAL/6:Subtype Name/payload",
    "infoCount": "DIAL/7:Info Count/payload",
}
INFO_SCHEMA_PATHS = {
    "editorId": "INFO/0:Editor ID/payload",
    "flags": "INFO/3:Response flags/payload/0:Flags",
    "resetHours": "INFO/3:Response flags/payload/1:Reset Hours",
    "topic": "INFO/4:Topic/payload",
    "previousInfo": "INFO/5:Previous Info/payload",
    "favor": "INFO/6:Favor Level/payload",
    "responseData": "INFO/8:Response Data/payload",
    "prompt": "INFO/12:Prompt/payload",
    "speaker": "INFO/13:Speaker/payload",
    "walkAwayTopic": "INFO/14:Walk Away Topic/payload",
    "audioOutputOverride": "INFO/15:Audio Output Override/payload",
}

RESPONSE_KEY_ALIASES = {
    "text": "text",
    "responsetext": "text",
    "nam1": "text",
    "lines": "lines",
    "notes": "notes",
    "scriptnotes": "notes",
    "nam2": "notes",
    "edits": "edits",
    "nam3": "edits",
    "emotion": "emotion",
    "emotiontype": "emotion",
    "emotionvalue": "emotion_value",
    "responsenumber": "response_number",
    "sound": "sound",
    "soundref": "sound",
    "lineflags": "line_flags",
    "trdtflags": "line_flags",
    "speaker": "speaker",
    "actor": "speaker",
    "anam": "speaker",
    "speakerref": "speaker",
    "flags": "flags",
    "responseflags": "flags",
    "enamflags": "flags",
    "resethours": "reset_hours",
    "favor": "favor",
    "favorlevel": "favor",
    "cnam": "favor",
    "prompt": "prompt",
    "rnam": "prompt",
    "conditions": "conditions",
    "ctda": "conditions",
    "topic": "topic",
    "tpic": "topic",
    "previousinfo": "previous_info",
    "pnam": "previous_info",
    "linkto": "link_to",
    "links": "link_to",
    "tclt": "link_to",
    "responsedata": "response_data",
    "dnam": "response_data",
    "walkawaytopic": "walk_away_topic",
    "twat": "walk_away_topic",
    "audiooutputoverride": "audio_output_override",
    "onam": "audio_output_override",
    "voicepath": "voice_path",
    "voice": "voice_path",
    "voicefile": "voice_path",
    "scripts": "scripts",
    "fragments": "fragments",
    "fragmentfile": "fragment_file",
    "vmadoperations": "vmad_operations",
    "symbol": "symbol",
    "editorid": "editor_id",
    "formid": "form_id",
    "response": "response",
    "existing": "response",
    "ref": "response",
    "remove": "remove",
    "new": "new",
}

CONDITION_KEY_ALIASES = {
    "operator": "operator",
    "op": "operator",
    "type": "type",
    "typebyte": "type",
    "comparisonvalue": "comparison_value",
    "comparison": "comparison_value",
    "value": "comparison_value",
    "function": "function",
    "functionindex": "function",
    "parameter1": "parameter1",
    "param1": "parameter1",
    "parameter1ref": "parameter1_ref",
    "param1ref": "parameter1_ref",
    "parameter2": "parameter2",
    "param2": "parameter2",
    "parameter2ref": "parameter2_ref",
    "param2ref": "parameter2_ref",
    "parameter3": "parameter3",
    "param3": "parameter3",
    "runon": "run_on",
    "reference": "reference",
    "ref": "reference",
    "runonreference": "reference",
    "stringparameter2": "string_parameter2",
    "parameter2string": "string_parameter2",
    "cis2": "string_parameter2",
}

REFERENCE_KEYS = (
    "reference",
    "formId",
    "form_id",
    "editorId",
    "editor_id",
    "ref",
    "record",
    "id",
    "value",
)
PLUGIN_HINT_KEYS = ("plugin", "sourcePlugin", "source_plugin", "source", "pluginName")


class DialogueAuthoringError(EditingError):
    """Structured error for dialogue authoring and validation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_dialogue_create",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


def _error(
    message: str, code: str = "invalid_dialogue_create", **details: Any
) -> DialogueAuthoringError:
    return DialogueAuthoringError(message, code=code, **details)


def _canon(key: Any) -> str:
    return (
        str(key).strip().casefold().replace("_", "").replace("-", "").replace(" ", "")
    )


def _int_value(
    value: Any,
    label: str,
    minimum: int,
    maximum: int,
    code: str = "invalid_value",
    **details: Any,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _error(
            f"{label} must be an integer from {minimum} to {maximum}.",
            code,
            field=label,
            **details,
        )
    if not minimum <= value <= maximum:
        raise _error(
            f"{label} value {value} is outside the range {minimum} to {maximum}.",
            code,
            field=label,
            value=value,
            minimum=minimum,
            maximum=maximum,
            **details,
        )
    return int(value)


def _float32_value(
    value: Any, label: str, code: str = "invalid_value", **details: Any
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _error(f"{label} must be a finite number.", code, field=label, **details)
    number = float(value)
    if not math.isfinite(number):
        raise _error(f"{label} must be a finite number.", code, field=label, **details)
    try:
        struct.pack("<f", number)
    except (OverflowError, struct.error) as exc:
        raise _error(
            f"{label} value {value!r} does not fit a 32-bit float.",
            code,
            field=label,
            **details,
        ) from exc
    return number


def _normalize_editor_id(value: Any, *, field: str = "editor_id") -> str:
    if value is None:
        raise _error(
            f"{field} is required for dialogue records.",
            "missing_editor_id",
            field=field,
        )
    try:
        clean = _new_records._normalize_editor_id(value)
    except EditingError as exc:
        raise _error(exc.message, exc.code, **exc.details) from exc
    if clean is None:
        raise _error(
            f"{field} is required for dialogue records.",
            "missing_editor_id",
            field=field,
        )
    return clean


def _encode_localized_text(
    value: Any,
    label: str,
    *,
    localized: bool,
    allow_empty: bool = False,
    code: str = "invalid_text",
) -> tuple[bytes, Any]:
    if localized:
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFFFFFF:
            raise _error(
                f"Localized plugins store {label} as a 32-bit string table ID; pass an integer string ID.",
                code,
                field=label,
                localized=True,
            )
        return struct.pack("<I", int(value)), int(value)
    if not isinstance(value, str):
        raise _error(
            f"{label} must be a string.",
            code,
            field=label,
        )
    if "\x00" in value:
        raise _error(
            f"{label} must not contain NUL characters.",
            code,
            field=label,
        )
    if not allow_empty and not value.strip():
        raise _error(
            f"{label} must not be empty.",
            code,
            field=label,
        )
    try:
        raw = value.encode("cp1252")
    except UnicodeEncodeError as exc:
        raise _error(
            f"{label} cannot be encoded as Windows-1252 text: {exc}",
            code,
            field=label,
        ) from exc
    payload = raw + b"\x00"
    if len(payload) > MAX_SUBRECORD_BYTES:
        raise _error(
            f"{label} is too long for a subrecord.",
            code,
            field=label,
        )
    return payload, value


def _encode_plain_text(
    value: Any,
    label: str,
    *,
    allow_empty: bool = True,
    code: str = "invalid_text",
) -> bytes:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise _error(f"{label} must be a string.", code, field=label)
    if "\x00" in value:
        raise _error(f"{label} must not contain NUL characters.", code, field=label)
    if not allow_empty and not value.strip():
        raise _error(f"{label} must not be empty.", code, field=label)
    try:
        raw = value.encode("cp1252")
    except UnicodeEncodeError as exc:
        raise _error(
            f"{label} cannot be encoded as Windows-1252 text: {exc}",
            code,
            field=label,
        ) from exc
    payload = raw + b"\x00"
    if len(payload) > MAX_SUBRECORD_BYTES:
        raise _error(f"{label} is too long for a subrecord.", code, field=label)
    return payload


def _editor_payload(editor_id: str) -> bytes:
    return editor_id.encode("utf-8") + b"\x00"


def _parse_flags(
    value: Any,
    bits: tuple[tuple[int, str], ...],
    maximum: int,
    label: str,
    *,
    code: str,
    default: int = 0,
) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise _error(f"{label} must be an integer or a list of flag names.", code, field=label)
    if isinstance(value, int):
        if not 0 <= value <= maximum:
            raise _error(
                f"{label} value {value} is outside the range 0 to {maximum}.",
                code,
                field=label,
                value=value,
            )
        return int(value)
    aliases = {str(name).casefold(): bit for bit, name in bits}
    if isinstance(value, str):
        names = [value]
    elif isinstance(value, (list, tuple)):
        names = list(value)
    else:
        raise _error(
            f"{label} must be an integer or a list of flag names.",
            code,
            field=label,
        )
    result = 0
    for name in names:
        if not isinstance(name, str) or not name.strip():
            raise _error(
                f"{label} flag names must be non-empty strings.",
                code,
                field=label,
            )
        bit = aliases.get(name.strip().casefold())
        if bit is None:
            raise _error(
                f"Unknown {label} flag {name!r}. Expected one of {', '.join(sorted(aliases))}.",
                code,
                field=label,
                flag=name,
            )
        result |= bit
    if result > maximum:
        raise _error(
            f"{label} flags exceed the maximum value {maximum}.",
            code,
            field=label,
        )
    return result


def _parse_category(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise _error(
            "category must be an integer or category name.",
            "invalid_topic_category",
            field="category",
        )
    if isinstance(value, int):
        if not 0 <= value <= 0xFF:
            raise _error(
                f"category value {value} is outside the range 0 to 255.",
                "invalid_topic_category",
                field="category",
                value=value,
            )
        return int(value)
    if isinstance(value, str):
        key = value.strip().casefold()
        if key in TOPIC_CATEGORY_ALIASES:
            return TOPIC_CATEGORY_ALIASES[key]
        if key.isdigit():
            return _parse_category(int(key))
    raise _error(
        f"Unknown topic category {value!r}. Expected one of {', '.join(sorted(TOPIC_CATEGORY_ALIASES))}.",
        "invalid_topic_category",
        field="category",
        value=value,
    )


def _parse_favor(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise _error(
            "favor must be an integer or favor level name.",
            "invalid_favor",
            field="favor",
        )
    if isinstance(value, int):
        if not 0 <= value <= 0xFF:
            raise _error(
                f"favor value {value} is outside the range 0 to 255.",
                "invalid_favor",
                field="favor",
                value=value,
            )
        return int(value)
    if isinstance(value, str):
        key = value.strip().casefold()
        if key in FAVOR_ALIASES:
            return FAVOR_ALIASES[key]
        if key.isdigit():
            return _parse_favor(int(key))
    raise _error(
        f"Unknown favor level {value!r}. Expected one of {', '.join(sorted(FAVOR_ALIASES))}.",
        "invalid_favor",
        field="favor",
        value=value,
    )


def _normalize_subtype_name(value: Any) -> tuple[bytes, str]:
    if value is None:
        value = "CUST"
    if not isinstance(value, str) or not value.strip():
        raise _error(
            "subtype_name must be a non-empty four-character ASCII code.",
            "invalid_subtype_name",
            field="subtype_name",
        )
    text = value.strip()
    if text.casefold() == "custom":
        text = "CUST"
    try:
        raw = text.encode("ascii")
    except UnicodeEncodeError as exc:
        raise _error(
            "subtype_name must contain ASCII characters only.",
            "invalid_subtype_name",
            field="subtype_name",
        ) from exc
    if len(raw) > 4:
        raise _error(
            "subtype_name must be at most four ASCII characters.",
            "invalid_subtype_name",
            field="subtype_name",
            value=value,
        )
    padded = raw.ljust(4, b"\x00")
    display = padded.rstrip(b"\x00").decode("ascii", "replace")
    return padded, display


def _normalize_voice_path(value: Any, field: str = "voice_path") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _error(
            f"{field} must be a non-empty relative path string.",
            "invalid_voice_path",
            field=field,
        )
    if "\x00" in value:
        raise _error(
            f"{field} must not contain NUL characters.",
            "invalid_voice_path",
            field=field,
        )
    text = value.strip().replace("\\", "/")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise _error(
            f"{field} must be a relative path, not an absolute path.",
            "invalid_voice_path",
            field=field,
            value=value,
        )
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _error(
            f"{field} must not contain empty, '.', or '..' path segments.",
            "invalid_voice_path",
            field=field,
            value=value,
        )
    if len(text) > 512:
        raise _error(
            f"{field} is too long.",
            "invalid_voice_path",
            field=field,
        )
    return text


def _extract_reference_token(
    spec: Any,
    *,
    field: str,
    keys: tuple[str, ...] = (),
    label: str,
) -> Any:
    if isinstance(spec, dict):
        plugin_hint = None
        for key in PLUGIN_HINT_KEYS:
            if key in spec and spec[key] is not None:
                plugin_hint = str(spec[key]).strip()
                if plugin_hint:
                    break
                plugin_hint = None
        ref_key = None
        for key in (*keys, *REFERENCE_KEYS):
            if key in spec and spec[key] is not None:
                ref_key = key
                break
        if ref_key is None:
            raise _error(
                f"{label} requires a reference, FormID, or EditorID.",
                "invalid_reference",
                field=field,
                entry=spec,
            )
        ref_value = spec[ref_key]
        if isinstance(ref_value, bool) or not isinstance(ref_value, (int, str)):
            raise _error(
                f"{label} reference must be a FormID, EditorID, or $symbol.",
                "invalid_reference",
                field=field,
                entry=spec,
            )
        if plugin_hint is not None:
            if isinstance(ref_value, str) and (
                ":" in ref_value or ref_value.strip().startswith("$")
            ):
                return ref_value
            if isinstance(ref_value, int):
                return f"{plugin_hint}:{hex32(ref_value)}"
            return f"{plugin_hint}:{ref_value}"
        return ref_value
    if spec is None or isinstance(spec, bool) or not isinstance(spec, (int, str)):
        raise _error(
            f"{label} must be a FormID, EditorID, $symbol, or reference object.",
            "invalid_reference",
            field=field,
            entry=spec,
        )
    return spec


def _is_null_token(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and value.strip().casefold() in (
        "null",
        "none",
        "0x00000000",
        "0",
    ):
        return True
    return False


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


def _entry_object_id(entry: dict[str, Any]) -> int | None:
    raw = _entry_raw_form_id(entry)
    if raw is not None:
        return raw & 0xFFFFFF
    value = entry.get("objectId")
    if isinstance(value, int) and not isinstance(value, bool):
        return value & 0xFFFFFF
    if isinstance(value, str):
        text = value.strip()
        try:
            if text.lower().startswith("0x"):
                return int(text, 16) & 0xFFFFFF
            if any(char in "abcdefABCDEF" for char in text):
                return int(text, 16) & 0xFFFFFF
            return int(text) & 0xFFFFFF
        except ValueError:
            return None
    return None


class _DialogueResolver:
    """Resolve and type-check references for one dialogue authoring call."""

    def __init__(
        self,
        *,
        base_plugin: _records.ParsedPlugin,
        target_name: str,
        symbolic_refs: list[Any],
        lookup: Callable[[Any], Any] | None,
        pending_symbols: list[dict[str, Any]] | None = None,
    ) -> None:
        self.base_plugin = base_plugin
        self.target_name = target_name
        self.target_key = target_name.casefold()
        self.masters = list(base_plugin.masters)
        self.self_slot = len(self.masters)
        self.lookup = lookup
        self.symbolic_refs = [
            copy.deepcopy(entry)
            for entry in symbolic_refs
            if isinstance(entry, dict)
        ]
        for entry in pending_symbols or []:
            self.symbolic_refs.append(copy.deepcopy(entry))
        self.results: list[dict[str, Any]] = []
        self.local_by_raw: dict[int, dict[str, Any]] = {}
        self.local_self_by_obj: dict[int, list[dict[str, Any]]] = {}
        self.local_by_editor: dict[str, list[dict[str, Any]]] = {}
        for record in _records._iter_records(base_plugin.children):
            raw = int(record.form_id)
            origin, object_id = _records._record_origin(
                raw, self.masters, target_name
            )
            info = {
                "rawFormId": raw,
                "objectId": raw & 0xFFFFFF,
                "origin": origin,
                "signature": record.signature.decode("ascii", "replace").upper(),
                "editorId": _records._record_editor_id(record),
                "selfOwned": ((raw >> 24) & 0xFF) == self.self_slot,
            }
            self.local_by_raw[raw] = info
            if info["selfOwned"]:
                self.local_self_by_obj.setdefault(raw & 0xFFFFFF, []).append(info)
            editor = info.get("editorId")
            if editor:
                self.local_by_editor.setdefault(str(editor).casefold(), []).append(info)

    def _check_expected(
        self,
        result: dict[str, Any],
        expected: frozenset[str] | set[str] | None,
        *,
        field: str,
        value: Any,
    ) -> None:
        signature = result.get("signature")
        if expected is not None and signature is not None:
            signature_text = str(signature).upper()
            if signature_text not in expected:
                raise _error(
                    f"{field} reference {value!r} resolves to {signature_text}, expected "
                    f"{' or '.join(sorted(expected))}.",
                    "invalid_reference_type",
                    field=field,
                    value=value,
                    signature=signature_text,
                    expected=sorted(expected),
                )

    def _resolve_symbol(
        self,
        symbol: str,
        *,
        field: str,
        expected: frozenset[str] | set[str] | None,
        original: Any,
    ) -> dict[str, Any]:
        entry = next(
            (
                item
                for item in self.symbolic_refs
                if isinstance(item, dict) and item.get("symbol") == symbol
            ),
            None,
        )
        if entry is None:
            raise _error(
                f"{field} reference {symbol} is not defined in this plan.",
                "unknown_symbol",
                field=field,
                symbol=symbol,
            )
        raw = _entry_raw_form_id(entry)
        origin = str(entry.get("origin") or entry.get("plugin") or self.target_name)
        if origin.casefold() == self.target_key:
            origin = self.target_name
        signature = str(entry.get("signature") or "").upper() or None
        object_id = _entry_object_id(entry)
        pending = bool(entry.get("pending"))
        if object_id is None and not pending:
            raise _error(
                f"{field} reference {symbol} does not have a resolved FormID yet.",
                "invalid_reference",
                field=field,
                symbol=symbol,
            )
        if origin.casefold() == self.target_key and not pending:
            matches = self.local_self_by_obj.get(int(object_id or 0), [])
            if not matches:
                raise _error(
                    f"{field} reference {symbol} resolves to {self.target_name} "
                    "but the record is missing from the staged draft.",
                    "reference_not_found",
                    field=field,
                    symbol=symbol,
                    value=original,
                )
            if signature is None:
                signature = matches[0]["signature"]
        result = {
            "value": original,
            "input": original,
            "source": "symbol",
            "symbol": symbol,
            "origin": origin,
            "objectId": object_id,
            "rawFormId": raw,
            "signature": signature,
            "editorId": entry.get("editorId"),
            "resolved": True,
            "pending": pending,
        }
        self._check_expected(result, expected, field=field, value=original)
        return result

    def _from_local(
        self,
        info: dict[str, Any],
        *,
        original: Any,
        field: str,
        expected: frozenset[str] | set[str] | None,
        source: str = "plugin",
    ) -> dict[str, Any]:
        origin = self.target_name if info.get("selfOwned") else str(info.get("origin"))
        result = {
            "value": original,
            "input": original,
            "source": source,
            "origin": origin,
            "objectId": int(info["objectId"]),
            "rawFormId": int(info["rawFormId"]),
            "signature": info.get("signature"),
            "editorId": info.get("editorId"),
            "resolved": True,
        }
        self._check_expected(result, expected, field=field, value=original)
        return result

    def _lookup_result(
        self,
        info: dict[str, Any],
        *,
        original: Any,
        field: str,
        expected: frozenset[str] | set[str] | None,
        source: str = "index",
    ) -> dict[str, Any]:
        result = {
            "value": original,
            "input": original,
            "source": source,
            "origin": info["origin"],
            "objectId": int(info["objectId"]),
            "signature": str(info["signature"]).upper()
            if info.get("signature") is not None
            else None,
            "editorId": info.get("editorId"),
            "resolved": True,
        }
        self._check_expected(result, expected, field=field, value=original)
        return result

    def _resolve_numeric(
        self,
        numeric: int,
        explicit_plugin: str | None,
        *,
        field: str,
        expected: frozenset[str] | set[str] | None,
        original: Any,
        query_text: str | None,
    ) -> dict[str, Any]:
        object_id = numeric & 0xFFFFFF
        if explicit_plugin:
            if explicit_plugin.casefold() == self.target_key:
                matches = self.local_self_by_obj.get(object_id, [])
                if len(matches) > 1:
                    exact = self.local_by_raw.get(numeric)
                    matches = [exact] if exact is not None else matches
                if not matches:
                    raise _error(
                        f"{field} reference {original!r} does not exist in {self.target_name}.",
                        "reference_not_found",
                        field=field,
                        value=original,
                        plugin=self.target_name,
                    )
                return self._from_local(
                    matches[0],
                    original=original,
                    field=field,
                    expected=expected,
                )
            origin = explicit_plugin
            info = _lookup_info(original, self.lookup)
            if info is None and query_text is not None:
                info = _lookup_info(query_text, self.lookup)
            if self.lookup is not None:
                if (
                    info is None
                    or info["origin"].casefold() != origin.casefold()
                    or int(info["objectId"]) != object_id
                ):
                    raise _error(
                        f"{field} reference {original!r} was not found in the active index.",
                        "reference_not_found",
                        field=field,
                        value=original,
                        origin=origin,
                        formId=hex32(numeric),
                    )
                return self._lookup_result(
                    info, original=original, field=field, expected=expected
                )
            result = {
                "value": original,
                "input": original,
                "source": "formid",
                "origin": origin,
                "objectId": object_id,
                "signature": None,
                "editorId": None,
                "resolved": False,
            }
            self._check_expected(result, expected, field=field, value=original)
            return result

        high = (numeric >> 24) & 0xFF
        if high < len(self.masters):
            origin = self.masters[high]
            if self.lookup is not None:
                info = _lookup_info(original, self.lookup)
                if info is None and query_text is not None:
                    info = _lookup_info(query_text, self.lookup)
                if (
                    info is None
                    or info["origin"].casefold() != origin.casefold()
                    or int(info["objectId"]) != object_id
                ):
                    raise _error(
                        f"{field} reference {original!r} was not found in the active index.",
                        "reference_not_found",
                        field=field,
                        value=original,
                        origin=origin,
                        formId=hex32(numeric),
                    )
                return self._lookup_result(
                    info, original=original, field=field, expected=expected
                )
            result = {
                "value": original,
                "input": original,
                "source": "master",
                "origin": origin,
                "objectId": object_id,
                "signature": None,
                "editorId": None,
                "resolved": False,
            }
            self._check_expected(result, expected, field=field, value=original)
            return result

        matches = self.local_self_by_obj.get(object_id, [])
        if len(matches) > 1:
            exact = self.local_by_raw.get(numeric)
            matches = [exact] if exact is not None else matches
        if not matches:
            raise _error(
                f"{field} reference {original!r} does not exist in {self.target_name}.",
                "reference_not_found",
                field=field,
                value=original,
                plugin=self.target_name,
            )
        return self._from_local(
            matches[0],
            original=original,
            field=field,
            expected=expected,
        )

    def _resolve_editor(
        self,
        editor_id: str,
        explicit_plugin: str | None,
        *,
        field: str,
        expected: frozenset[str] | set[str] | None,
        original: Any,
    ) -> dict[str, Any]:
        local_allowed = (
            explicit_plugin is None or explicit_plugin.casefold() == self.target_key
        )
        if local_allowed:
            matches = self.local_by_editor.get(editor_id.casefold(), [])
            if len(matches) > 1:
                raise _error(
                    f"{field} EditorID {editor_id!r} matches more than one record in "
                    f"{self.target_name}; pass a FormID instead.",
                    "ambiguous_reference",
                    field=field,
                    value=original,
                    editorId=editor_id,
                )
            if matches:
                return self._from_local(
                    matches[0],
                    original=original,
                    field=field,
                    expected=expected,
                )
        if self.lookup is not None:
            info = _lookup_info(original, self.lookup)
            if info is None and explicit_plugin is not None:
                info = _lookup_info(f"{explicit_plugin}:{editor_id}", self.lookup)
            if info is None:
                raise _error(
                    f"{field} reference {original!r} was not found in the active index.",
                    "reference_not_found",
                    field=field,
                    value=original,
                    editorId=editor_id,
                )
            return self._lookup_result(
                info, original=original, field=field, expected=expected
            )
        raise _error(
            f"{field} reference {original!r} was not found in {self.target_name} or the active index.",
            "reference_not_found",
            field=field,
            value=original,
            editorId=editor_id,
        )

    def resolve(
        self,
        value: Any,
        *,
        field: str,
        expected: frozenset[str] | set[str] | None = None,
    ) -> dict[str, Any]:
        if value is None or isinstance(value, bool) or not isinstance(value, (int, str)):
            raise _error(
                f"{field} reference must be a FormID, EditorID, plugin:FormID string, or $symbol.",
                "invalid_reference",
                field=field,
                value=value,
            )
        if isinstance(value, int):
            result = self._resolve_numeric(
                value & 0xFFFFFFFF,
                None,
                field=field,
                expected=expected,
                original=value,
                query_text=None,
            )
            self.results.append(result)
            return result
        text = value.strip()
        if not text:
            raise _error(f"{field} reference is empty.", "invalid_reference", field=field)
        if text.startswith("$"):
            result = self._resolve_symbol(
                text, field=field, expected=expected, original=value
            )
            self.results.append(result)
            return result
        explicit_plugin: str | None = None
        numeric_text = text
        if not text.lower().startswith("formid:") and ":" in text:
            left, right = text.split(":", 1)
            explicit_plugin = left.strip() or None
            numeric_text = right.strip()
        elif text.lower().startswith("formid:"):
            numeric_text = text.split(":", 1)[1].strip()
        parsed = parse_form_id(numeric_text)
        if parsed is None:
            result = self._resolve_editor(
                numeric_text,
                explicit_plugin,
                field=field,
                expected=expected,
                original=value,
            )
            self.results.append(result)
            return result
        result = self._resolve_numeric(
            int(parsed) & 0xFFFFFFFF,
            explicit_plugin,
            field=field,
            expected=expected,
            original=value,
            query_text=text,
        )
        self.results.append(result)
        return result

    def external_origins(self) -> list[str]:
        origins: list[str] = []
        seen: set[str] = set()
        for result in self.results:
            origin = str(result.get("origin") or "").strip()
            if not origin or origin.casefold() == self.target_key:
                continue
            key = origin.casefold()
            if key in seen:
                continue
            seen.add(key)
            origins.append(origin)
        return origins


def _raw_for_masters(
    resolution: dict[str, Any],
    masters: list[str],
    target_name: str,
    *,
    field: str = "reference",
) -> int:
    origin = str(resolution.get("origin") or "")
    if not origin:
        raise _error(
            f"{field} reference has no resolved origin plugin.",
            "invalid_reference",
            field=field,
        )
    if origin.casefold() == target_name.casefold():
        slot = len(masters)
    else:
        slot = _records._master_index(list(masters), origin)
        if slot is None:
            raise _error(
                f"{field} reference origin {origin} is not a master of {target_name}.",
                "reference_missing_master",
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
    object_id = resolution.get("objectId")
    if object_id is None:
        raise _error(
            f"{field} reference does not have a resolved object ID.",
            "invalid_reference",
            field=field,
        )
    return ((slot & 0xFF) << 24) | (int(object_id) & 0xFFFFFF)


def _ref_info(
    resolution: dict[str, Any] | None,
    raw: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if resolution is None:
        return None
    out: dict[str, Any] = {
        "source": resolution.get("source"),
        "origin": resolution.get("origin"),
        "objectId": (
            hex24(int(resolution["objectId"]))
            if resolution.get("objectId") is not None
            else None
        ),
        "signature": resolution.get("signature"),
        "editorId": resolution.get("editorId"),
        "resolved": bool(resolution.get("resolved", True)),
    }
    if resolution.get("symbol"):
        out["symbol"] = resolution["symbol"]
    if raw is not None:
        out["rawFormId"] = int(raw)
        out["formId"] = hex32(int(raw))
    if extra:
        out.update(extra)
    return out


def _resolution_summary(resolution: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "origin": resolution.get("origin"),
        "objectId": (
            hex24(int(resolution["objectId"]))
            if resolution.get("objectId") is not None
            else None
        ),
        "signature": resolution.get("signature"),
        "editorId": resolution.get("editorId"),
        "resolved": bool(resolution.get("resolved", True)),
        "source": resolution.get("source"),
    }
    if resolution.get("symbol"):
        out["symbol"] = resolution["symbol"]
    return out


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------


def _normalize_topic_create(
    *,
    editor_id: Any,
    name: Any,
    prompt: Any,
    priority: Any,
    flags: Any,
    topic_flags: Any,
    category: Any,
    subtype: Any,
    subtype_name: Any,
    branch: Any,
    quest: Any,
    localized: bool,
) -> dict[str, Any]:
    clean_editor = _normalize_editor_id(editor_id)
    if name is not None and prompt is not None:
        raise _error(
            "Pass either name or prompt for the topic display name, not both.",
            "conflicting_fields",
            field="name",
        )
    display = name if name is not None else prompt
    name_payload: bytes | None = None
    name_display: Any = None
    if display is not None:
        name_payload, name_display = _encode_localized_text(
            display,
            "topic name",
            localized=localized,
            allow_empty=False,
            code="invalid_topic_name",
        )
    if flags is not None and topic_flags is not None:
        raise _error(
            "Pass either flags or topic_flags, not both.",
            "conflicting_fields",
            field="flags",
        )
    flag_value = _parse_flags(
        flags if flags is not None else topic_flags,
        TOPIC_FLAG_BITS,
        0xFF,
        "topic_flags",
        code="invalid_topic_flags",
        default=0,
    )
    priority_value = _float32_value(
        priority if priority is not None else 50.0,
        "priority",
        "invalid_priority",
    )
    category_value = _parse_category(category)
    subtype_value = _int_value(
        subtype if subtype is not None else 0,
        "subtype",
        0,
        0xFFFF,
        "invalid_topic_subtype",
    )
    subtype_bytes, subtype_display = _normalize_subtype_name(subtype_name)
    if quest is None:
        raise _error(
            "Dialogue topic creation requires a quest reference.",
            "missing_quest",
            field="quest",
        )
    quest_token = _extract_reference_token(
        quest, field="quest", keys=("quest", "questId", "quest_id"), label="Quest"
    )
    branch_token = None
    if branch is not None:
        branch_token = _extract_reference_token(
            branch, field="branch", keys=("branch", "branchId", "branch_id"), label="Branch"
        )
    return {
        "editorId": clean_editor,
        "namePayload": name_payload,
        "name": name_display,
        "priority": priority_value,
        "flags": flag_value,
        "category": category_value,
        "subtype": subtype_value,
        "subtypeNameBytes": subtype_bytes,
        "subtypeName": subtype_display,
        "questToken": quest_token,
        "branchToken": branch_token,
    }


def _normalize_line(
    spec: Any,
    *,
    index: int,
    localized: bool,
    field_prefix: str,
    require_text: bool,
) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise _error(
            f"{field_prefix}[{index}] must be an object.",
            "invalid_response_line",
            field=f"{field_prefix}[{index}]",
        )
    aliases = {
        "text": "text",
        "responsetext": "text",
        "nam1": "text",
        "notes": "notes",
        "scriptnotes": "notes",
        "nam2": "notes",
        "edits": "edits",
        "nam3": "edits",
        "emotion": "emotion",
        "emotiontype": "emotion",
        "emotionvalue": "emotion_value",
        "responsenumber": "response_number",
        "sound": "sound",
        "soundref": "sound",
        "flags": "flags",
        "lineflags": "flags",
        "trdtflags": "flags",
    }
    values: dict[str, Any] = {}
    for key, raw in spec.items():
        canon = _canon(key)
        target = aliases.get(canon)
        if target is None:
            raise _error(
                f"{field_prefix}[{index}] has unknown key {key!r}.",
                "invalid_response_line",
                field=f"{field_prefix}[{index}]",
                key=str(key),
            )
        if target in values:
            raise _error(
                f"{field_prefix}[{index}] sets {target} more than once.",
                "invalid_response_line",
                field=f"{field_prefix}[{index}]",
            )
        values[target] = raw
    present = set(values)
    if require_text and "text" not in values:
        raise _error(
            f"{field_prefix}[{index}] requires response text.",
            "missing_response_text",
            field=f"{field_prefix}[{index}].text",
        )
    out: dict[str, Any] = {"present": present}
    if "text" in values:
        payload, display = _encode_localized_text(
            values["text"],
            f"{field_prefix}[{index}].text",
            localized=localized,
            allow_empty=False,
            code="invalid_response_text",
        )
        out["textPayload"] = payload
        out["text"] = display
    if "notes" in values:
        out["notesPayload"] = _encode_plain_text(
            values["notes"], f"{field_prefix}[{index}].notes", allow_empty=True
        )
        out["notes"] = values["notes"] if isinstance(values["notes"], str) else ""
    if "edits" in values:
        out["editsPayload"] = _encode_plain_text(
            values["edits"], f"{field_prefix}[{index}].edits", allow_empty=True
        )
        out["edits"] = values["edits"] if isinstance(values["edits"], str) else ""
    if "emotion" in values:
        raw_emotion = values["emotion"]
        if isinstance(raw_emotion, str):
            key = raw_emotion.strip().casefold()
            if key in EMOTION_ALIASES:
                emotion = EMOTION_ALIASES[key]
            elif key.isdigit():
                emotion = _int_value(int(key), f"{field_prefix}[{index}].emotion", 0, 7, "invalid_emotion")
            else:
                raise _error(
                    f"Unknown emotion {raw_emotion!r}.",
                    "invalid_emotion",
                    field=f"{field_prefix}[{index}].emotion",
                )
        else:
            emotion = _int_value(
                raw_emotion,
                f"{field_prefix}[{index}].emotion",
                0,
                7,
                "invalid_emotion",
            )
        out["emotion"] = emotion
    if "emotion_value" in values:
        out["emotionValue"] = _int_value(
            values["emotion_value"],
            f"{field_prefix}[{index}].emotion_value",
            0,
            0xFFFFFFFF,
            "invalid_emotion",
        )
    if "response_number" in values:
        out["responseNumber"] = _int_value(
            values["response_number"],
            f"{field_prefix}[{index}].response_number",
            0,
            0xFF,
            "invalid_response_number",
        )
    if "sound" in values:
        raw_sound = values["sound"]
        if _is_null_token(raw_sound):
            out["soundToken"] = None
        else:
            out["soundToken"] = _extract_reference_token(
                raw_sound,
                field=f"{field_prefix}[{index}].sound",
                keys=("sound", "soundRef", "sound_ref"),
                label="Sound",
            )
    if "flags" in values:
        out["flags"] = _parse_flags(
            values["flags"],
            LINE_FLAG_BITS,
            0xFF,
            f"{field_prefix}[{index}].flags",
            code="invalid_line_flags",
            default=1,
        )
    return out


def _normalize_condition(
    spec: Any, *, index: int, field_prefix: str
) -> dict[str, Any]:
    field = f"{field_prefix}[{index}]"
    if isinstance(spec, (bytes, bytearray)):
        raw = bytes(spec)
        if len(raw) != 32:
            raise _error(
                f"{field} raw CTDA payload must be exactly 32 bytes.",
                "invalid_condition",
                field=field,
                size=len(raw),
            )
        return {"raw": raw, "report": _condition_report(raw)}
    if not isinstance(spec, dict):
        raise _error(
            f"{field} must be a condition object or a 32-byte CTDA payload.",
            "invalid_condition",
            field=field,
        )
    values: dict[str, Any] = {}
    for key, raw in spec.items():
        canon = _canon(key)
        target = CONDITION_KEY_ALIASES.get(canon)
        if target is None:
            raise _error(
                f"{field} has unknown condition key {key!r}.",
                "invalid_condition",
                field=field,
                key=str(key),
            )
        if target in values:
            raise _error(
                f"{field} sets {target} more than once.",
                "invalid_condition",
                field=field,
            )
        values[target] = raw
    if "operator" in values and "type" in values:
        raise _error(
            f"{field} cannot set both operator and type.",
            "invalid_condition",
            field=field,
        )
    if "operator" in values:
        raw_op = values["operator"]
        if isinstance(raw_op, str):
            text = raw_op.strip()
            if text in OPERATOR_ALIASES:
                operator_byte = OPERATOR_ALIASES[text]
            elif text.isdigit():
                operator_byte = _int_value(int(text), f"{field}.operator", 0, 0xFF, "invalid_condition")
            else:
                raise _error(
                    f"Unknown condition operator {raw_op!r}. Expected one of ==, !=, >, >=, <, <=.",
                    "invalid_condition",
                    field=f"{field}.operator",
                )
        else:
            operator_byte = _int_value(raw_op, f"{field}.operator", 0, 0xFF, "invalid_condition")
    elif "type" in values:
        operator_byte = _int_value(values["type"], f"{field}.type", 0, 0xFF, "invalid_condition")
    else:
        operator_byte = 0
    comparison = _float32_value(
        values.get("comparison_value", 1.0),
        f"{field}.comparisonValue",
        "invalid_condition",
    )
    if "function" not in values:
        raise _error(
            f"{field} requires a function index.",
            "invalid_condition",
            field=f"{field}.function",
        )
    function = _int_value(
        values["function"], f"{field}.function", 0, 0xFFFF, "invalid_condition"
    )
    if "parameter1" in values and "parameter1_ref" in values:
        raise _error(
            f"{field} cannot set both parameter1 and parameter1Ref.",
            "invalid_condition",
            field=field,
        )
    if "parameter2" in values and "parameter2_ref" in values:
        raise _error(
            f"{field} cannot set both parameter2 and parameter2Ref.",
            "invalid_condition",
            field=field,
        )
    parameter1 = _int_value(
        values.get("parameter1", 0),
        f"{field}.parameter1",
        -0x80000000,
        0x7FFFFFFF,
        "invalid_condition",
    )
    parameter2 = _int_value(
        values.get("parameter2", 0),
        f"{field}.parameter2",
        -0x80000000,
        0x7FFFFFFF,
        "invalid_condition",
    )
    parameter3 = _int_value(
        values.get("parameter3", -1),
        f"{field}.parameter3",
        -0x80000000,
        0x7FFFFFFF,
        "invalid_condition",
    )
    if "run_on" in values:
        raw_run = values["run_on"]
        if isinstance(raw_run, str):
            key = raw_run.strip().casefold()
            if key in RUN_ON_ALIASES:
                run_on = RUN_ON_ALIASES[key]
            elif key.isdigit():
                run_on = _int_value(int(key), f"{field}.runOn", 0, 7, "invalid_condition")
            else:
                raise _error(
                    f"Unknown runOn value {raw_run!r}.",
                    "invalid_condition",
                    field=f"{field}.runOn",
                )
        else:
            run_on = _int_value(raw_run, f"{field}.runOn", 0, 7, "invalid_condition")
    else:
        run_on = 0
    reference_token = None
    if "reference" in values and not _is_null_token(values["reference"]):
        reference_token = _extract_reference_token(
            values["reference"],
            field=f"{field}.reference",
            keys=("reference", "ref"),
            label="Condition reference",
        )
    param1_ref_token = None
    if "parameter1_ref" in values and not _is_null_token(values["parameter1_ref"]):
        param1_ref_token = _extract_reference_token(
            values["parameter1_ref"],
            field=f"{field}.parameter1Ref",
            keys=("parameter1Ref", "param1Ref"),
            label="Condition parameter1",
        )
    param2_ref_token = None
    if "parameter2_ref" in values and not _is_null_token(values["parameter2_ref"]):
        param2_ref_token = _extract_reference_token(
            values["parameter2_ref"],
            field=f"{field}.parameter2Ref",
            keys=("parameter2Ref", "param2Ref"),
            label="Condition parameter2",
        )
    cis2 = None
    if "string_parameter2" in values and values["string_parameter2"] is not None:
        cis2 = _encode_plain_text(
            values["string_parameter2"],
            f"{field}.stringParameter2",
            allow_empty=False,
            code="invalid_condition",
        )
    return {
        "operatorByte": operator_byte,
        "comparison": comparison,
        "function": function,
        "parameter1": parameter1,
        "parameter2": parameter2,
        "parameter3": parameter3,
        "runOn": run_on,
        "referenceToken": reference_token,
        "parameter1RefToken": param1_ref_token,
        "parameter2RefToken": param2_ref_token,
        "cis2": cis2,
    }


def _condition_report(raw: bytes) -> dict[str, Any]:
    if len(raw) < 32:
        return {"raw": raw.hex()}
    type_byte = raw[0]
    comparison = struct.unpack_from("<f", raw, 4)[0]
    function = struct.unpack_from("<H", raw, 8)[0]
    param1 = struct.unpack_from("<i", raw, 12)[0]
    param2 = struct.unpack_from("<i", raw, 16)[0]
    run_on = struct.unpack_from("<I", raw, 20)[0]
    reference = struct.unpack_from("<I", raw, 24)[0]
    param3 = struct.unpack_from("<i", raw, 28)[0]
    return {
        "operator": CONDITION_OPERATOR_NAMES.get(type_byte & 0x07, str(type_byte)),
        "operatorRaw": type_byte,
        "comparisonValue": round(comparison, 6),
        "functionIndex": function,
        "parameter1": param1,
        "parameter2": param2,
        "parameter3": param3,
        "runOn": RUN_ON_NAMES.get(run_on, str(run_on)),
        "runOnRaw": run_on,
        "referenceRaw": reference if reference not in (0, 0xFFFFFFFF) else None,
    }


def _normalize_response_spec(
    spec: Any,
    *,
    index: int,
    localized: bool,
    for_edit: bool,
) -> dict[str, Any]:
    field_prefix = f"responses[{index}]"
    if not isinstance(spec, dict):
        raise _error(
            f"{field_prefix} must be an object.",
            "invalid_response",
            field=field_prefix,
        )
    values: dict[str, Any] = {}
    for key, raw in spec.items():
        canon = _canon(key)
        target = RESPONSE_KEY_ALIASES.get(canon)
        if target is None:
            raise _error(
                f"{field_prefix} has unknown key {key!r}.",
                "invalid_response",
                field=field_prefix,
                key=str(key),
            )
        if target in values:
            raise _error(
                f"{field_prefix} sets {target} more than once.",
                "invalid_response",
                field=field_prefix,
            )
        values[target] = raw
    if not for_edit:
        for forbidden in ("response", "remove"):
            if forbidden in values:
                raise _error(
                    f"{field_prefix}.{forbidden} is only valid for dialogue_edit.",
                    "invalid_response",
                    field=f"{field_prefix}.{forbidden}",
                )
    present = set(values)
    out: dict[str, Any] = {
        "present": present,
        "index": index,
        "editorId": None,
        "formId": None,
        "symbol": None,
        "responseToken": None,
        "remove": False,
        "new": bool(values.get("new", False)),
    }
    if "editor_id" in values and values["editor_id"] is not None:
        out["editorId"] = _normalize_editor_id(
            values["editor_id"], field=f"{field_prefix}.editor_id"
        )
    if "form_id" in values and values["form_id"] is not None:
        out["formId"] = values["form_id"]
    if "symbol" in values and values["symbol"] is not None:
        try:
            out["symbol"] = _new_records._normalize_symbol(values["symbol"])
        except EditingError as exc:
            raise _error(exc.message, exc.code, **exc.details) from exc
    if "response" in values and values["response"] is not None:
        out["responseToken"] = _extract_reference_token(
            values["response"],
            field=f"{field_prefix}.response",
            keys=("response", "existing", "ref"),
            label="Response",
        )
    if "remove" in values:
        if not isinstance(values["remove"], bool):
            raise _error(
                f"{field_prefix}.remove must be true or false.",
                "invalid_response",
                field=f"{field_prefix}.remove",
            )
        out["remove"] = values["remove"]
    # Line fields
    line_keys = {
        "text",
        "notes",
        "edits",
        "emotion",
        "emotion_value",
        "response_number",
        "sound",
        "line_flags",
    }
    line_present = present & line_keys
    if "lines" in values and line_present:
        raise _error(
            f"{field_prefix} cannot combine lines with single-line fields.",
            "invalid_response",
            field=field_prefix,
        )
    if "lines" in values:
        raw_lines = values["lines"]
        if not isinstance(raw_lines, list) or not raw_lines:
            raise _error(
                f"{field_prefix}.lines must be a non-empty list of response lines.",
                "invalid_response",
                field=f"{field_prefix}.lines",
            )
        out["lines"] = [
            _normalize_line(
                line,
                index=line_index,
                localized=localized,
                field_prefix=f"{field_prefix}.lines",
                require_text=True,
            )
            for line_index, line in enumerate(raw_lines)
        ]
    elif line_present:
        single_spec: dict[str, Any] = {}
        for key in line_present:
            if key == "line_flags":
                single_spec["flags"] = values[key]
            else:
                single_spec[key] = values[key]
        out["singleLine"] = _normalize_line(
            single_spec,
            index=0,
            localized=localized,
            field_prefix=f"{field_prefix}.line",
            require_text=False,
        )
    if "flags" in values:
        out["flags"] = _parse_flags(
            values["flags"],
            RESPONSE_FLAG_BITS,
            0xFFFF,
            f"{field_prefix}.flags",
            code="invalid_response_flags",
            default=0,
        )
    if "reset_hours" in values:
        out["resetHours"] = _int_value(
            values["reset_hours"],
            f"{field_prefix}.reset_hours",
            0,
            0xFFFF,
            "invalid_reset_hours",
        )
    if "favor" in values:
        out["favor"] = _parse_favor(values["favor"])
    if "prompt" in values:
        raw_prompt = values["prompt"]
        if raw_prompt is None:
            out["promptPayload"] = None
            out["prompt"] = None
        else:
            payload, display = _encode_localized_text(
                raw_prompt,
                f"{field_prefix}.prompt",
                localized=localized,
                allow_empty=False,
                code="invalid_prompt",
            )
            out["promptPayload"] = payload
            out["prompt"] = display
    if "speaker" in values:
        raw_speaker = values["speaker"]
        if _is_null_token(raw_speaker):
            out["speakerToken"] = None
        else:
            out["speakerToken"] = _extract_reference_token(
                raw_speaker,
                field=f"{field_prefix}.speaker",
                keys=("speaker", "actor", "anam"),
                label="Speaker",
            )
    if "conditions" in values:
        raw_conditions = values["conditions"]
        if raw_conditions is None:
            raw_conditions = []
        if not isinstance(raw_conditions, list):
            raise _error(
                f"{field_prefix}.conditions must be a list.",
                "invalid_condition",
                field=f"{field_prefix}.conditions",
            )
        out["conditions"] = [
            _normalize_condition(
                cond,
                index=cond_index,
                field_prefix=f"{field_prefix}.conditions",
            )
            for cond_index, cond in enumerate(raw_conditions)
        ]
    if "topic" in values:
        raw_topic = values["topic"]
        out["topicToken"] = (
            None
            if _is_null_token(raw_topic)
            else _extract_reference_token(
                raw_topic,
                field=f"{field_prefix}.topic",
                keys=("topic", "tpic"),
                label="Topic",
            )
        )
    if "previous_info" in values:
        raw_prev = values["previous_info"]
        out["previousInfoToken"] = (
            None
            if _is_null_token(raw_prev)
            else _extract_reference_token(
                raw_prev,
                field=f"{field_prefix}.previous_info",
                keys=("previousInfo", "previous_info", "pnam"),
                label="Previous INFO",
            )
        )
    if "link_to" in values:
        raw_links = values["link_to"]
        if raw_links is None:
            raw_links = []
        if not isinstance(raw_links, (list, tuple)):
            raw_links = [raw_links]
        links: list[Any] = []
        for link_index, link in enumerate(raw_links):
            if _is_null_token(link):
                links.append(None)
            else:
                links.append(
                    _extract_reference_token(
                        link,
                        field=f"{field_prefix}.link_to[{link_index}]",
                        keys=("linkTo", "link_to", "tclt"),
                        label="Link To",
                    )
                )
        out["linkToTokens"] = links
    if "response_data" in values:
        raw_data = values["response_data"]
        out["responseDataToken"] = (
            None
            if _is_null_token(raw_data)
            else _extract_reference_token(
                raw_data,
                field=f"{field_prefix}.response_data",
                keys=("responseData", "response_data", "dnam"),
                label="Response Data",
            )
        )
    if "walk_away_topic" in values:
        raw_walk = values["walk_away_topic"]
        out["walkAwayToken"] = (
            None
            if _is_null_token(raw_walk)
            else _extract_reference_token(
                raw_walk,
                field=f"{field_prefix}.walk_away_topic",
                keys=("walkAwayTopic", "walk_away_topic", "twat"),
                label="Walk Away Topic",
            )
        )
    if "audio_output_override" in values:
        raw_audio = values["audio_output_override"]
        out["audioOverrideToken"] = (
            None
            if _is_null_token(raw_audio)
            else _extract_reference_token(
                raw_audio,
                field=f"{field_prefix}.audio_output_override",
                keys=("audioOutputOverride", "audio_output_override", "onam"),
                label="Audio Output Override",
            )
        )
    if "voice_path" in values:
        out["voicePath"] = _normalize_voice_path(
            values["voice_path"], f"{field_prefix}.voice_path"
        )
    if "scripts" in values:
        raw_scripts = values["scripts"]
        if raw_scripts is None:
            raw_scripts = []
        if not isinstance(raw_scripts, list):
            raise _error(
                f"{field_prefix}.scripts must be a list.",
                "invalid_script",
                field=f"{field_prefix}.scripts",
            )
        out["scripts"] = raw_scripts
    if "fragments" in values:
        raw_fragments = values["fragments"]
        if raw_fragments is None:
            raw_fragments = []
        if not isinstance(raw_fragments, list):
            raise _error(
                f"{field_prefix}.fragments must be a list.",
                "invalid_fragment",
                field=f"{field_prefix}.fragments",
            )
        out["fragments"] = raw_fragments
    if "fragment_file" in values:
        raw_file = values["fragment_file"]
        if raw_file is not None and not isinstance(raw_file, str):
            raise _error(
                f"{field_prefix}.fragment_file must be a string.",
                "invalid_fragment",
                field=f"{field_prefix}.fragment_file",
            )
        out["fragmentFile"] = raw_file
    if "vmad_operations" in values:
        raw_ops = values["vmad_operations"]
        if raw_ops is None:
            raw_ops = []
        if not isinstance(raw_ops, list):
            raise _error(
                f"{field_prefix}.vmad_operations must be a list.",
                "invalid_operation",
                field=f"{field_prefix}.vmad_operations",
            )
        out["vmadOperations"] = raw_ops
    # Create-time required response text.
    if not for_edit:
        if "lines" not in out and "singleLine" not in out:
            raise _error(
                f"{field_prefix} requires response text or lines.",
                "missing_response_text",
                field=f"{field_prefix}.text",
            )
        if "singleLine" in out and "text" not in out["singleLine"]["present"]:
            raise _error(
                f"{field_prefix} requires response text.",
                "missing_response_text",
                field=f"{field_prefix}.text",
            )
    return out


# ---------------------------------------------------------------------------
# VMAD helpers
# ---------------------------------------------------------------------------


def _vmad_ops_from_response(resp: dict[str, Any], *, field_prefix: str) -> list[dict[str, Any]]:
    ops: list[dict[str, Any]] = []
    if "fragmentFile" in resp and resp.get("fragmentFile") is not None:
        ops.append({"op": "set_fragment_file", "fileName": resp["fragmentFile"]})
    for script_index, script in enumerate(resp.get("scripts") or []):
        if isinstance(script, str):
            name = script
            status = None
            properties: list[Any] = []
        elif isinstance(script, dict):
            name = None
            for key in ("name", "script", "scriptName", "script_name"):
                if key in script and script[key] is not None:
                    name = script[key]
                    break
            status = script.get("status")
            properties = script.get("properties", [])
            if not isinstance(properties, list):
                raise _error(
                    f"{field_prefix}.scripts[{script_index}].properties must be a list.",
                    "invalid_script",
                    field=f"{field_prefix}.scripts[{script_index}].properties",
                )
        else:
            raise _error(
                f"{field_prefix}.scripts[{script_index}] must be a script name or object.",
                "invalid_script",
                field=f"{field_prefix}.scripts[{script_index}]",
            )
        if not isinstance(name, str) or not name.strip():
            raise _error(
                f"{field_prefix}.scripts[{script_index}] requires a script name.",
                "invalid_script",
                field=f"{field_prefix}.scripts[{script_index}]",
            )
        add_script: dict[str, Any] = {"op": "add_script", "script": name.strip()}
        if status is not None:
            add_script["status"] = status
        ops.append(add_script)
        for prop_index, prop in enumerate(properties):
            if not isinstance(prop, dict):
                raise _error(
                    f"{field_prefix}.scripts[{script_index}].properties[{prop_index}] must be an object.",
                    "invalid_script",
                    field=f"{field_prefix}.scripts[{script_index}].properties[{prop_index}]",
                )
            prop_name = None
            for key in ("name", "property", "propertyName", "property_name"):
                if key in prop and prop[key] is not None:
                    prop_name = prop[key]
                    break
            if not isinstance(prop_name, str) or not prop_name.strip():
                raise _error(
                    f"{field_prefix}.scripts[{script_index}].properties[{prop_index}] requires a property name.",
                    "invalid_script",
                    field=f"{field_prefix}.scripts[{script_index}].properties[{prop_index}]",
                )
            if "type" not in prop or prop.get("type") is None:
                raise _error(
                    f"{field_prefix}.scripts[{script_index}].properties[{prop_index}] requires a type.",
                    "invalid_script",
                    field=f"{field_prefix}.scripts[{script_index}].properties[{prop_index}]",
                )
            add_prop: dict[str, Any] = {
                "op": "add_property",
                "script": name.strip(),
                "property": prop_name.strip(),
                "type": prop["type"],
            }
            if "value" in prop:
                add_prop["value"] = prop["value"]
            if "status" in prop:
                add_prop["status"] = prop["status"]
            ops.append(add_prop)
    for frag_index, frag in enumerate(resp.get("fragments") or []):
        if not isinstance(frag, dict):
            raise _error(
                f"{field_prefix}.fragments[{frag_index}] must be an object.",
                "invalid_fragment",
                field=f"{field_prefix}.fragments[{frag_index}]",
            )
        kind = frag.get("kind", frag.get("flag"))
        if kind is None:
            raise _error(
                f"{field_prefix}.fragments[{frag_index}] requires kind or flag.",
                "invalid_fragment",
                field=f"{field_prefix}.fragments[{frag_index}]",
            )
        script_name = None
        for key in ("scriptName", "script_name", "script"):
            if key in frag and frag[key] is not None:
                script_name = frag[key]
                break
        fragment_name = None
        for key in ("fragmentName", "fragment_name", "fragment"):
            if key in frag and frag[key] is not None:
                fragment_name = frag[key]
                break
        if not isinstance(script_name, str) or not script_name.strip():
            raise _error(
                f"{field_prefix}.fragments[{frag_index}] requires scriptName.",
                "invalid_fragment",
                field=f"{field_prefix}.fragments[{frag_index}]",
            )
        if not isinstance(fragment_name, str) or not fragment_name.strip():
            raise _error(
                f"{field_prefix}.fragments[{frag_index}] requires fragmentName.",
                "invalid_fragment",
                field=f"{field_prefix}.fragments[{frag_index}]",
            )
        ops.append(
            {
                "op": "add_fragment",
                "kind": kind,
                "scriptName": script_name.strip(),
                "fragmentName": fragment_name.strip(),
            }
        )
    for op_index, op in enumerate(resp.get("vmadOperations") or []):
        if not isinstance(op, dict):
            raise _error(
                f"{field_prefix}.vmad_operations[{op_index}] must be an object.",
                "invalid_operation",
                field=f"{field_prefix}.vmad_operations[{op_index}]",
            )
        ops.append(copy.deepcopy(op))
    return ops


def _validate_vmad_ops(
    ops: list[dict[str, Any]],
    *,
    resolver: _DialogueResolver,
    existing_vmad: bytes | None,
    field_prefix: str,
) -> None:
    if not ops:
        return

    def dry_resolve(value: Any) -> tuple[int, dict[str, Any]]:
        resolution = resolver.resolve(value, field=f"{field_prefix}.vmad")
        return 0, _resolution_summary(resolution)

    try:
        _vmad_edit.edit_vmad_bytes(
            existing_vmad,
            record_type=INFO_SIGNATURE,
            operations=ops,
            resolve_object=dry_resolve,
        )
    except EditingError as exc:
        raise _error(exc.message, exc.code, **exc.details) from exc


def _build_vmad_bytes(
    ops: list[dict[str, Any]],
    *,
    resolver: _DialogueResolver,
    existing_vmad: bytes | None,
    masters: list[str],
    target_name: str,
    record_form_id: int,
    field_prefix: str,
) -> dict[str, Any] | None:
    if not ops:
        return None

    def final_resolve(value: Any) -> tuple[int, dict[str, Any]]:
        resolution = resolver.resolve(value, field=f"{field_prefix}.vmad")
        raw = _raw_for_masters(
            resolution, masters, target_name, field=f"{field_prefix}.vmad"
        )
        return raw, _resolution_summary(resolution)

    try:
        return _vmad_edit.edit_vmad_bytes(
            existing_vmad,
            record_type=INFO_SIGNATURE,
            operations=ops,
            resolve_object=final_resolve,
            record_form_id=record_form_id,
        )
    except EditingError as exc:
        raise _error(exc.message, exc.code, **exc.details) from exc


def _vmad_report(parsed: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(parsed, dict):
        return None
    scripts = parsed.get("scripts") or []
    frag = parsed.get("fragments") if isinstance(parsed.get("fragments"), dict) else {}
    fragments = frag.get("fragments") or []
    return {
        "scripts": [
            {
                "name": script.get("name"),
                "status": int(script.get("status", 0)),
                "properties": [
                    str(prop.get("name"))
                    for prop in (script.get("properties") or [])
                    if isinstance(prop, dict)
                ],
            }
            for script in scripts
            if isinstance(script, dict)
        ],
        "fragmentFile": frag.get("fileName"),
        "fragmentFlags": frag.get("flags"),
        "fragments": [
            {
                "kind": entry.get("kind"),
                "scriptName": entry.get("scriptName"),
                "fragmentName": entry.get("fragmentName"),
            }
            for entry in fragments
            if isinstance(entry, dict)
        ],
    }


# ---------------------------------------------------------------------------
# Reference resolution
# ---------------------------------------------------------------------------


def _resolve_optional(
    token: Any,
    resolver: _DialogueResolver,
    *,
    field: str,
    expected: frozenset[str] | set[str] | None,
) -> dict[str, Any] | None:
    if token is None:
        return None
    return resolver.resolve(token, field=field, expected=expected)


def _resolve_topic_refs(
    topic: dict[str, Any], resolver: _DialogueResolver
) -> dict[str, Any]:
    out = copy.deepcopy(topic)
    out["questResolution"] = resolver.resolve(
        topic["questToken"], field="quest", expected=frozenset({"QUST"})
    )
    out["branchResolution"] = _resolve_optional(
        topic.get("branchToken"),
        resolver,
        field="branch",
        expected=frozenset({"DLBR"}),
    )
    return out


def _resolve_condition_refs(
    cond: dict[str, Any], resolver: _DialogueResolver, *, field: str
) -> dict[str, Any]:
    if "raw" in cond:
        return copy.deepcopy(cond)
    out = copy.deepcopy(cond)
    out["referenceResolution"] = _resolve_optional(
        cond.get("referenceToken"), resolver, field=f"{field}.reference", expected=None
    )
    out["parameter1Resolution"] = _resolve_optional(
        cond.get("parameter1RefToken"),
        resolver,
        field=f"{field}.parameter1Ref",
        expected=None,
    )
    out["parameter2Resolution"] = _resolve_optional(
        cond.get("parameter2RefToken"),
        resolver,
        field=f"{field}.parameter2Ref",
        expected=None,
    )
    return out


def _resolve_line_refs(
    line: dict[str, Any], resolver: _DialogueResolver, *, field: str
) -> dict[str, Any]:
    out = copy.deepcopy(line)
    out["soundResolution"] = _resolve_optional(
        line.get("soundToken"),
        resolver,
        field=f"{field}.sound",
        expected=frozenset({"SNDR", "SOUN"}),
    )
    return out


def _resolve_response_refs(
    resp: dict[str, Any], resolver: _DialogueResolver, *, field_prefix: str
) -> dict[str, Any]:
    out = copy.deepcopy(resp)
    out["speakerResolution"] = _resolve_optional(
        resp.get("speakerToken"),
        resolver,
        field=f"{field_prefix}.speaker",
        expected=frozenset({"NPC_"}),
    )
    out["topicResolution"] = _resolve_optional(
        resp.get("topicToken"),
        resolver,
        field=f"{field_prefix}.topic",
        expected=frozenset({"DIAL"}),
    )
    out["previousInfoResolution"] = _resolve_optional(
        resp.get("previousInfoToken"),
        resolver,
        field=f"{field_prefix}.previous_info",
        expected=frozenset({"INFO"}),
    )
    links: list[dict[str, Any] | None] = []
    for link_index, token in enumerate(resp.get("linkToTokens") or []):
        links.append(
            _resolve_optional(
                token,
                resolver,
                field=f"{field_prefix}.link_to[{link_index}]",
                expected=frozenset({"DIAL", "INFO"}),
            )
        )
    out["linkToResolutions"] = links
    out["responseDataResolution"] = _resolve_optional(
        resp.get("responseDataToken"),
        resolver,
        field=f"{field_prefix}.response_data",
        expected=frozenset({"DIAL", "INFO"}),
    )
    out["walkAwayResolution"] = _resolve_optional(
        resp.get("walkAwayToken"),
        resolver,
        field=f"{field_prefix}.walk_away_topic",
        expected=frozenset({"DIAL"}),
    )
    out["audioOverrideResolution"] = _resolve_optional(
        resp.get("audioOverrideToken"),
        resolver,
        field=f"{field_prefix}.audio_output_override",
        expected=frozenset({"SOPM"}),
    )
    if "lines" in resp:
        out["lines"] = [
            _resolve_line_refs(line, resolver, field=f"{field_prefix}.lines[{line_index}]")
            for line_index, line in enumerate(resp["lines"])
        ]
    if "singleLine" in resp:
        out["singleLine"] = _resolve_line_refs(
            resp["singleLine"], resolver, field=f"{field_prefix}.line"
        )
    if "conditions" in resp:
        out["conditions"] = [
            _resolve_condition_refs(
                cond, resolver, field=f"{field_prefix}.conditions[{cond_index}]"
            )
            for cond_index, cond in enumerate(resp["conditions"])
        ]
    return out


def _encode_condition(
    cond: dict[str, Any],
    *,
    masters: list[str],
    target_name: str,
    field: str,
) -> tuple[bytes, bytes | None]:
    if "raw" in cond:
        return cond["raw"], None
    param1 = int(cond["parameter1"])
    if cond.get("parameter1Resolution") is not None:
        param1 = _raw_for_masters(
            cond["parameter1Resolution"], masters, target_name, field=f"{field}.parameter1"
        )
        if param1 >= 0x80000000:
            param1 -= 0x100000000
    param2 = int(cond["parameter2"])
    if cond.get("parameter2Resolution") is not None:
        param2 = _raw_for_masters(
            cond["parameter2Resolution"], masters, target_name, field=f"{field}.parameter2"
        )
        if param2 >= 0x80000000:
            param2 -= 0x100000000
    reference_raw = 0
    if cond.get("referenceResolution") is not None:
        reference_raw = _raw_for_masters(
            cond["referenceResolution"], masters, target_name, field=f"{field}.reference"
        )
    payload = struct.pack(
        "<B3sfH2siiIIi",
        int(cond["operatorByte"]) & 0xFF,
        b"\x00" * 3,
        float(cond["comparison"]),
        int(cond["function"]) & 0xFFFF,
        b"\x00" * 2,
        param1,
        param2,
        int(cond["runOn"]) & 0xFFFFFFFF,
        reference_raw & 0xFFFFFFFF,
        int(cond["parameter3"]),
    )
    return payload, cond.get("cis2")


def _encode_line(
    line: dict[str, Any],
    *,
    localized: bool,
    masters: list[str],
    target_name: str,
    field: str,
) -> dict[str, bytes]:
    emotion = int(line.get("emotion", 0))
    emotion_value = int(line.get("emotionValue", 50))
    response_number = int(line.get("responseNumber", 1))
    line_flags = int(line.get("flags", 1))
    sound_raw = 0
    if line.get("soundResolution") is not None:
        sound_raw = _raw_for_masters(
            line["soundResolution"], masters, target_name, field=f"{field}.sound"
        )
    trdt = struct.pack(
        "<II4sB3sIB3s",
        emotion,
        emotion_value,
        b"\x00" * 4,
        response_number,
        b"\x00" * 3,
        sound_raw,
        line_flags,
        b"\x00" * 3,
    )
    if "textPayload" in line:
        nam1 = line["textPayload"]
    else:
        nam1 = _encode_localized_text(
            line.get("text", ""),
            f"{field}.text",
            localized=localized,
            allow_empty=False,
            code="invalid_response_text",
        )[0]
    nam2 = line.get("notesPayload")
    if nam2 is None:
        nam2 = _encode_plain_text(line.get("notes", ""), f"{field}.notes")
    nam3 = line.get("editsPayload")
    if nam3 is None:
        nam3 = _encode_plain_text(line.get("edits", ""), f"{field}.edits")
    return {"trdt": trdt, "nam1": nam1, "nam2": nam2, "nam3": nam3}


def _default_line_from_single(
    single: dict[str, Any],
    *,
    localized: bool,
    masters: list[str],
    target_name: str,
    field: str,
) -> dict[str, bytes]:
    line = {
        "present": set(single.get("present") or set()),
        "textPayload": single.get("textPayload"),
        "notesPayload": single.get("notesPayload"),
        "editsPayload": single.get("editsPayload"),
        "emotion": single.get("emotion", 0),
        "emotionValue": single.get("emotionValue", 50),
        "responseNumber": single.get("responseNumber", 1),
        "flags": single.get("flags", 1),
        "soundResolution": single.get("soundResolution"),
    }
    if line["textPayload"] is None:
        raise _error(
            f"{field} requires response text.",
            "missing_response_text",
            field=f"{field}.text",
        )
    return _encode_line(
        line,
        localized=localized,
        masters=masters,
        target_name=target_name,
        field=field,
    )


def _encode_response_components(
    resp: dict[str, Any],
    *,
    localized: bool,
    masters: list[str],
    target_name: str,
    vmad_bytes: bytes | None,
    field_prefix: str,
) -> dict[str, Any]:
    comp: dict[str, Any] = {
        "edid": (
            _editor_payload(resp["editorId"])
            if resp.get("editorId") is not None
            else None
        ),
        "vmad": vmad_bytes,
        "enam": struct.pack(
            "<HH", int(resp.get("flags", 0)), int(resp.get("resetHours", 0))
        ),
        "tpic": None,
        "pnam": None,
        "cnam": bytes([int(resp.get("favor", 0)) & 0xFF]),
        "tclt": [],
        "dnam": None,
        "lines": [],
        "conditions": [],
        "rnam": resp.get("promptPayload"),
        "anam": None,
        "twat": None,
        "onam": None,
        "extra": [],
    }
    if resp.get("topicResolution") is not None:
        comp["tpic"] = struct.pack(
            "<I",
            _raw_for_masters(
                resp["topicResolution"], masters, target_name, field=f"{field_prefix}.topic"
            ),
        )
    if resp.get("previousInfoResolution") is not None:
        comp["pnam"] = struct.pack(
            "<I",
            _raw_for_masters(
                resp["previousInfoResolution"],
                masters,
                target_name,
                field=f"{field_prefix}.previous_info",
            ),
        )
    for link_index, resolution in enumerate(resp.get("linkToResolutions") or []):
        raw = (
            0
            if resolution is None
            else _raw_for_masters(
                resolution,
                masters,
                target_name,
                field=f"{field_prefix}.link_to[{link_index}]",
            )
        )
        comp["tclt"].append(struct.pack("<I", raw))
    if resp.get("responseDataResolution") is not None:
        comp["dnam"] = struct.pack(
            "<I",
            _raw_for_masters(
                resp["responseDataResolution"],
                masters,
                target_name,
                field=f"{field_prefix}.response_data",
            ),
        )
    if "lines" in resp:
        for line_index, line in enumerate(resp["lines"]):
            comp["lines"].append(
                _encode_line(
                    line,
                    localized=localized,
                    masters=masters,
                    target_name=target_name,
                    field=f"{field_prefix}.lines[{line_index}]",
                )
            )
    elif "singleLine" in resp:
        comp["lines"].append(
            _default_line_from_single(
                resp["singleLine"],
                localized=localized,
                masters=masters,
                target_name=target_name,
                field=f"{field_prefix}.line",
            )
        )
    for cond_index, cond in enumerate(resp.get("conditions") or []):
        ctda, cis2 = _encode_condition(
            cond,
            masters=masters,
            target_name=target_name,
            field=f"{field_prefix}.conditions[{cond_index}]",
        )
        comp["conditions"].append({"ctda": ctda, "cis2": cis2})
    if resp.get("speakerResolution") is not None:
        comp["anam"] = struct.pack(
            "<I",
            _raw_for_masters(
                resp["speakerResolution"],
                masters,
                target_name,
                field=f"{field_prefix}.speaker",
            ),
        )
    if resp.get("walkAwayResolution") is not None:
        comp["twat"] = struct.pack(
            "<I",
            _raw_for_masters(
                resp["walkAwayResolution"],
                masters,
                target_name,
                field=f"{field_prefix}.walk_away_topic",
            ),
        )
    if resp.get("audioOverrideResolution") is not None:
        comp["onam"] = struct.pack(
            "<I",
            _raw_for_masters(
                resp["audioOverrideResolution"],
                masters,
                target_name,
                field=f"{field_prefix}.audio_output_override",
            ),
        )
    return comp


def _parse_info_components(
    subrecords: list[tuple[bytes, bytes]]
) -> dict[str, Any]:
    comp: dict[str, Any] = {
        "edid": None,
        "vmad": None,
        "enam": None,
        "tpic": None,
        "pnam": None,
        "cnam": None,
        "tclt": [],
        "dnam": None,
        "lines": [],
        "conditions": [],
        "rnam": None,
        "anam": None,
        "twat": None,
        "onam": None,
        "extra": [],
    }
    current_line: dict[str, Any] | None = None
    current_cond: dict[str, Any] | None = None

    def ensure_line() -> dict[str, Any]:
        nonlocal current_line
        if current_line is None:
            current_line = {"trdt": None, "nam1": None, "nam2": None, "nam3": None}
            comp["lines"].append(current_line)
        return current_line

    for signature, payload in subrecords:
        if signature == b"EDID":
            comp["edid"] = payload
        elif signature == b"VMAD":
            comp["vmad"] = payload
        elif signature == b"ENAM":
            comp["enam"] = payload
        elif signature == b"TPIC":
            comp["tpic"] = payload
        elif signature == b"PNAM":
            comp["pnam"] = payload
        elif signature == b"CNAM":
            comp["cnam"] = payload
        elif signature == b"TCLT":
            comp["tclt"].append(payload)
        elif signature == b"DNAM":
            comp["dnam"] = payload
        elif signature == b"TRDT":
            current_line = {"trdt": payload, "nam1": None, "nam2": None, "nam3": None}
            comp["lines"].append(current_line)
        elif signature == b"NAM1":
            ensure_line()["nam1"] = payload
        elif signature == b"NAM2":
            ensure_line()["nam2"] = payload
        elif signature == b"NAM3":
            ensure_line()["nam3"] = payload
        elif signature == b"CTDA":
            current_cond = {"ctda": payload, "cis2": None}
            comp["conditions"].append(current_cond)
        elif signature == b"CIS2":
            if current_cond is not None and current_cond["cis2"] is None:
                current_cond["cis2"] = payload
            else:
                comp["extra"].append((signature, payload))
        elif signature == b"RNAM":
            comp["rnam"] = payload
        elif signature == b"ANAM":
            comp["anam"] = payload
        elif signature == b"TWAT":
            comp["twat"] = payload
        elif signature == b"ONAM":
            comp["onam"] = payload
        else:
            comp["extra"].append((signature, payload))
    return comp


def _rebuild_info_subrecords(comp: dict[str, Any]) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = []
    if comp.get("edid") is not None:
        out.append((b"EDID", comp["edid"]))
    if comp.get("vmad") is not None:
        out.append((b"VMAD", comp["vmad"]))
    if comp.get("enam") is not None:
        out.append((b"ENAM", comp["enam"]))
    if comp.get("tpic") is not None:
        out.append((b"TPIC", comp["tpic"]))
    if comp.get("pnam") is not None:
        out.append((b"PNAM", comp["pnam"]))
    if comp.get("cnam") is not None:
        out.append((b"CNAM", comp["cnam"]))
    for payload in comp.get("tclt") or []:
        out.append((b"TCLT", payload))
    if comp.get("dnam") is not None:
        out.append((b"DNAM", comp["dnam"]))
    for line in comp.get("lines") or []:
        if line.get("trdt") is not None:
            out.append((b"TRDT", line["trdt"]))
        if line.get("nam1") is not None:
            out.append((b"NAM1", line["nam1"]))
        if line.get("nam2") is not None:
            out.append((b"NAM2", line["nam2"]))
        if line.get("nam3") is not None:
            out.append((b"NAM3", line["nam3"]))
    for cond in comp.get("conditions") or []:
        out.append((b"CTDA", cond["ctda"]))
        if cond.get("cis2") is not None:
            out.append((b"CIS2", cond["cis2"]))
    if comp.get("rnam") is not None:
        out.append((b"RNAM", comp["rnam"]))
    if comp.get("anam") is not None:
        out.append((b"ANAM", comp["anam"]))
    if comp.get("twat") is not None:
        out.append((b"TWAT", comp["twat"]))
    if comp.get("onam") is not None:
        out.append((b"ONAM", comp["onam"]))
    for signature, payload in comp.get("extra") or []:
        out.append((signature, payload))
    return out


def _update_line_from_single(
    existing: dict[str, Any],
    single: dict[str, Any],
    *,
    localized: bool,
    masters: list[str],
    target_name: str,
    field: str,
) -> dict[str, Any]:
    line = copy.deepcopy(existing)
    trdt = line.get("trdt")
    if trdt is not None and len(trdt) >= 24:
        (
            emotion,
            emotion_value,
            unused4,
            response_number,
            unused3,
            sound,
            flags,
            unused3b,
        ) = struct.unpack_from("<II4sB3sIB3s", trdt, 0)
    else:
        emotion, emotion_value, unused4 = 0, 50, b"\x00" * 4
        response_number, unused3, sound, flags, unused3b = 1, b"\x00" * 3, 0, 1, b"\x00" * 3
    present = single.get("present") or set()
    if "emotion" in present:
        emotion = int(single.get("emotion", 0))
    if "emotionValue" in present:
        emotion_value = int(single.get("emotionValue", 50))
    if "responseNumber" in present:
        response_number = int(single.get("responseNumber", 1))
    if "flags" in present:
        flags = int(single.get("flags", 1))
    if "soundToken" in present or "soundResolution" in single:
        if single.get("soundResolution") is not None:
            sound = _raw_for_masters(
                single["soundResolution"], masters, target_name, field=f"{field}.sound"
            )
        else:
            sound = 0
    line["trdt"] = struct.pack(
        "<II4sB3sIB3s",
        emotion,
        emotion_value,
        b"\x00" * 4,
        response_number,
        b"\x00" * 3,
        sound,
        flags,
        b"\x00" * 3,
    )
    if "textPayload" in single:
        line["nam1"] = single["textPayload"]
    if "notesPayload" in single:
        line["nam2"] = single["notesPayload"]
    if "editsPayload" in single:
        line["nam3"] = single["editsPayload"]
    if line.get("nam1") is None:
        line["nam1"] = _encode_localized_text(
            "",
            f"{field}.text",
            localized=localized,
            allow_empty=False,
            code="invalid_response_text",
        )[0]
    if line.get("nam2") is None:
        line["nam2"] = _encode_plain_text("", f"{field}.notes")
    if line.get("nam3") is None:
        line["nam3"] = _encode_plain_text("", f"{field}.edits")
    return line


def _apply_response_update(
    comp: dict[str, Any],
    resp: dict[str, Any],
    *,
    localized: bool,
    masters: list[str],
    target_name: str,
    vmad_bytes: bytes | None,
    field_prefix: str,
) -> dict[str, Any]:
    present = resp.get("present") or set()
    if vmad_bytes is not None:
        comp["vmad"] = vmad_bytes
    if "flags" in present or "resetHours" in present:
        old_flags, old_reset = 0, 0
        if comp.get("enam") and len(comp["enam"]) >= 4:
            old_flags, old_reset = struct.unpack_from("<HH", comp["enam"], 0)
        flags = int(resp.get("flags", old_flags))
        reset = int(resp.get("resetHours", old_reset))
        comp["enam"] = struct.pack("<HH", flags, reset)
    if "topic" in present:
        comp["tpic"] = (
            struct.pack(
                "<I",
                _raw_for_masters(
                    resp["topicResolution"], masters, target_name, field=f"{field_prefix}.topic"
                ),
            )
            if resp.get("topicResolution") is not None
            else None
        )
    if "previous_info" in present:
        comp["pnam"] = (
            struct.pack(
                "<I",
                _raw_for_masters(
                    resp["previousInfoResolution"],
                    masters,
                    target_name,
                    field=f"{field_prefix}.previous_info",
                ),
            )
            if resp.get("previousInfoResolution") is not None
            else None
        )
    if "favor" in present:
        comp["cnam"] = bytes([int(resp.get("favor", 0)) & 0xFF])
    if "link_to" in present:
        links: list[bytes] = []
        for link_index, resolution in enumerate(resp.get("linkToResolutions") or []):
            raw = (
                0
                if resolution is None
                else _raw_for_masters(
                    resolution,
                    masters,
                    target_name,
                    field=f"{field_prefix}.link_to[{link_index}]",
                )
            )
            links.append(struct.pack("<I", raw))
        comp["tclt"] = links
    if "response_data" in present:
        comp["dnam"] = (
            struct.pack(
                "<I",
                _raw_for_masters(
                    resp["responseDataResolution"],
                    masters,
                    target_name,
                    field=f"{field_prefix}.response_data",
                ),
            )
            if resp.get("responseDataResolution") is not None
            else None
        )
    if "lines" in resp:
        comp["lines"] = [
            _encode_line(
                line,
                localized=localized,
                masters=masters,
                target_name=target_name,
                field=f"{field_prefix}.lines[{line_index}]",
            )
            for line_index, line in enumerate(resp["lines"])
        ]
    elif "singleLine" in resp:
        single = resp["singleLine"]
        if comp.get("lines"):
            comp["lines"][0] = _update_line_from_single(
                comp["lines"][0],
                single,
                localized=localized,
                masters=masters,
                target_name=target_name,
                field=f"{field_prefix}.line",
            )
        else:
            comp["lines"] = [
                _default_line_from_single(
                    single,
                    localized=localized,
                    masters=masters,
                    target_name=target_name,
                    field=f"{field_prefix}.line",
                )
            ]
    if "conditions" in present:
        conditions: list[dict[str, Any]] = []
        for cond_index, cond in enumerate(resp.get("conditions") or []):
            ctda, cis2 = _encode_condition(
                cond,
                masters=masters,
                target_name=target_name,
                field=f"{field_prefix}.conditions[{cond_index}]",
            )
            conditions.append({"ctda": ctda, "cis2": cis2})
        comp["conditions"] = conditions
    if "prompt" in present:
        comp["rnam"] = resp.get("promptPayload")
    if "speaker" in present:
        comp["anam"] = (
            struct.pack(
                "<I",
                _raw_for_masters(
                    resp["speakerResolution"],
                    masters,
                    target_name,
                    field=f"{field_prefix}.speaker",
                ),
            )
            if resp.get("speakerResolution") is not None
            else None
        )
    if "walk_away_topic" in present:
        comp["twat"] = (
            struct.pack(
                "<I",
                _raw_for_masters(
                    resp["walkAwayResolution"],
                    masters,
                    target_name,
                    field=f"{field_prefix}.walk_away_topic",
                ),
            )
            if resp.get("walkAwayResolution") is not None
            else None
        )
    if "audio_output_override" in present:
        comp["onam"] = (
            struct.pack(
                "<I",
                _raw_for_masters(
                    resp["audioOverrideResolution"],
                    masters,
                    target_name,
                    field=f"{field_prefix}.audio_output_override",
                ),
            )
            if resp.get("audioOverrideResolution") is not None
            else None
        )
    return comp


def _encode_topic_subrecords(
    topic: dict[str, Any],
    *,
    masters: list[str],
    target_name: str,
    info_count: int,
) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = [
        (b"EDID", _editor_payload(topic["editorId"]))
    ]
    if topic.get("namePayload") is not None:
        out.append((b"FULL", topic["namePayload"]))
    out.append((b"PNAM", struct.pack("<f", float(topic["priority"]))))
    if topic.get("branchResolution") is not None:
        out.append(
            (
                b"BNAM",
                struct.pack(
                    "<I",
                    _raw_for_masters(
                        topic["branchResolution"], masters, target_name, field="branch"
                    ),
                ),
            )
        )
    out.append(
        (
            b"QNAM",
            struct.pack(
                "<I",
                _raw_for_masters(
                    topic["questResolution"], masters, target_name, field="quest"
                ),
            ),
        )
    )
    out.append(
        (
            b"DATA",
            struct.pack(
                "<BBH",
                int(topic["flags"]) & 0xFF,
                int(topic["category"]) & 0xFF,
                int(topic["subtype"]) & 0xFFFF,
            ),
        )
    )
    out.append((b"SNAM", topic["subtypeNameBytes"]))
    out.append((b"TIFC", struct.pack("<I", int(info_count))))
    return out


def _parse_dial_components(subrecords: list[tuple[bytes, bytes]]) -> dict[str, Any]:
    comp: dict[str, Any] = {
        "edid": None,
        "full": None,
        "pnam": None,
        "bnam": None,
        "qnam": None,
        "data": None,
        "snam": None,
        "tifc": None,
        "extra": [],
    }
    mapping = {
        b"EDID": "edid",
        b"FULL": "full",
        b"PNAM": "pnam",
        b"BNAM": "bnam",
        b"QNAM": "qnam",
        b"DATA": "data",
        b"SNAM": "snam",
        b"TIFC": "tifc",
    }
    for signature, payload in subrecords:
        key = mapping.get(signature)
        if key is None:
            comp["extra"].append((signature, payload))
        else:
            comp[key] = payload
    return comp


def _rebuild_dial_subrecords(comp: dict[str, Any]) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = []
    for key, signature in (
        ("edid", b"EDID"),
        ("full", b"FULL"),
        ("pnam", b"PNAM"),
        ("bnam", b"BNAM"),
        ("qnam", b"QNAM"),
        ("data", b"DATA"),
        ("snam", b"SNAM"),
        ("tifc", b"TIFC"),
    ):
        if comp.get(key) is not None:
            out.append((signature, comp[key]))
    for signature, payload in comp.get("extra") or []:
        out.append((signature, payload))
    return out


# ---------------------------------------------------------------------------
# Raw record and tree helpers
# ---------------------------------------------------------------------------


def _build_record_payload(subrecords: list[tuple[bytes, bytes]]) -> bytes:
    parts: list[bytes] = []
    for signature, payload in subrecords:
        if len(payload) > MAX_SUBRECORD_BYTES:
            raise _error(
                f"Subrecord {signature.decode('ascii', 'replace')} payload is larger than {MAX_SUBRECORD_BYTES} bytes.",
                "invalid_subrecord",
                signature=signature.decode("ascii", "replace"),
                size=len(payload),
            )
        parts.append(signature + struct.pack("<H", len(payload)) + payload)
    return b"".join(parts)


def _make_record(
    signature: str,
    form_id: int,
    subrecords: list[tuple[bytes, bytes]],
    *,
    flags: int = 0,
    form_version: int = DEFAULT_FORM_VERSION,
) -> _records.RawRecord:
    return _records.RawRecord(
        signature=signature.encode("ascii"),
        flags=flags,
        form_id=int(form_id) & 0xFFFFFFFF,
        header_tail=_new_records._header_tail(form_version),
        data=_build_record_payload(subrecords),
    )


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
    found: tuple[
        _records.RawRecord,
        list[_records.RawGroup],
        list[_records.RawRecord | _records.RawGroup],
        int,
    ] | None = None

    def walk(
        children: list[_records.RawRecord | _records.RawGroup],
        groups: list[_records.RawGroup],
    ) -> None:
        nonlocal found
        if found is not None:
            return
        for index, child in enumerate(children):
            if isinstance(child, _records.RawGroup):
                walk(child.children, groups + [child])
                if found is not None:
                    return
            elif child.form_id == raw_form_id and child.signature == signature:
                found = (child, list(groups), children, index)
                return

    walk(plugin.children, [])
    return found


def _find_record_by_identity(
    plugin: _records.ParsedPlugin,
    *,
    origin: str,
    object_id: int,
    signature: bytes,
    masters: list[str],
    target_name: str,
) -> _records.RawRecord | None:
    for record in _records._iter_records(plugin.children):
        if record.signature != signature:
            continue
        rec_origin, rec_object = _records._record_origin(
            record.form_id, masters, target_name
        )
        if rec_origin.casefold() == origin.casefold() and rec_object == object_id:
            return record
    return None


def _find_topic_children_group(
    parent_children: list[_records.RawRecord | _records.RawGroup],
    topic_raw: int,
) -> _records.RawGroup | None:
    label = struct.pack("<I", topic_raw)
    for child in parent_children:
        if (
            isinstance(child, _records.RawGroup)
            and child.group_type == TOPIC_CHILDREN_GROUP_TYPE
            and child.label == label
        ):
            return child
    return None


def _ensure_topic_children_group(
    parent_children: list[_records.RawRecord | _records.RawGroup],
    topic_raw: int,
    *,
    dial_index: int,
) -> _records.RawGroup:
    group = _find_topic_children_group(parent_children, topic_raw)
    if group is not None:
        return group
    group = _records.RawGroup(
        label=struct.pack("<I", topic_raw),
        group_type=TOPIC_CHILDREN_GROUP_TYPE,
        rest=GROUP_REST,
        children=[],
    )
    parent_children.insert(dial_index + 1, group)
    return group


def _local_object_ids(plugin: _records.ParsedPlugin, target_name: str) -> set[int]:
    return _new_records._local_object_ids(plugin, target_name)


def _assign_object_ids(
    base_plugin: _records.ParsedPlugin,
    target_name: str,
    requests: list[Any],
    *,
    field_prefixes: list[str],
) -> list[int]:
    used = _local_object_ids(base_plugin, target_name)
    light = _new_records._is_light_plugin(base_plugin, target_name)
    minimum = _new_records.LIGHT_OBJECT_MIN if light else _new_records.OBJECT_MIN
    maximum = _new_records.LIGHT_OBJECT_MAX if light else _new_records.OBJECT_MAX
    assigned: list[int] = []
    for request, field_prefix in zip(requests, field_prefixes):
        if request is not None:
            try:
                allocation = _new_records.allocate_local_form_id(
                    base_plugin, target_name, requested=request
                )
            except EditingError as exc:
                raise _error(exc.message, exc.code, **exc.details) from exc
            object_id = int(allocation["objectId"])
            if object_id in used:
                raise _error(
                    f"FormID object ID {hex24(object_id)} is already used in {target_name}.",
                    "form_id_collision",
                    field=f"{field_prefix}.form_id",
                    objectId=hex24(object_id),
                    plugin=target_name,
                )
        else:
            object_id = None
            for candidate in range(minimum, maximum + 1):
                if candidate not in used:
                    object_id = candidate
                    break
            if object_id is None:
                raise _error(
                    f"No free local FormID remains in {target_name} between 0x{minimum:06X} and 0x{maximum:06X}.",
                    "form_id_space_exhausted",
                    plugin=target_name,
                    minObjectId=hex24(minimum),
                    maxObjectId=hex24(maximum),
                )
        used.add(object_id)
        assigned.append(object_id)
    return assigned


def _collect_extra_masters(
    base_masters: list[str],
    target_name: str,
    user_masters: Any,
    origins: list[str],
) -> list[str]:
    extra: list[str] = []
    if user_masters is not None:
        if not isinstance(user_masters, (list, tuple)):
            raise _error(
                "masters must be a list of master plugin names.",
                "invalid_masters",
            )
        for index, master in enumerate(user_masters):
            if not isinstance(master, str) or not master.strip() or "\x00" in master:
                raise _error(
                    f"Master name at index {index} is not a valid plugin file name.",
                    "invalid_masters",
                )
            clean = master.strip()
            if clean.casefold() == target_name.casefold():
                raise _error(
                    f"Plugin cannot list itself as a master: {clean}",
                    "invalid_masters",
                    master=clean,
                )
            if _records._master_index(base_masters, clean) is None and all(
                item.casefold() != clean.casefold() for item in extra
            ):
                extra.append(clean)
    for origin in origins:
        clean = str(origin or "").strip()
        if not clean or clean.casefold() == target_name.casefold():
            continue
        if _records._master_index(base_masters, clean) is not None:
            continue
        if all(item.casefold() != clean.casefold() for item in extra):
            extra.append(clean)
    if len(base_masters) + len(extra) > 0xFF:
        raise _error(
            "Target plugin has too many masters to store a FormID.",
            "form_id_overflow",
            plugin=target_name,
        )
    return extra


def _apply_masters_to_plugin(
    working: _records.ParsedPlugin,
    *,
    base_masters: list[str],
    final_masters: list[str],
    target_name: str,
    base_bytes: bytes,
) -> None:
    if [m.casefold() for m in final_masters] == [m.casefold() for m in base_masters]:
        return
    try:
        _records._remap_existing_self_slot(
            working,
            old_self=len(base_masters),
            new_self=len(final_masters),
            target_name=target_name,
            target_bytes=base_bytes,
        )
        _records._set_masters(working, final_masters)
    except EditingError as exc:
        raise _error(exc.message, exc.code, **exc.details) from exc


def _symbol_entries_for_new_records(
    *,
    target_name: str,
    final_masters: list[str],
    records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    self_slot = len(final_masters)
    entries: list[dict[str, Any]] = []
    for item in records:
        symbol = item.get("symbol")
        if not symbol:
            continue
        object_id = int(item["objectId"])
        raw = ((self_slot & 0xFF) << 24) | object_id
        entries.append(
            {
                "symbol": symbol,
                "formId": hex32(raw),
                "rawFormId": raw,
                "objectId": hex24(object_id),
                "signature": item["signature"],
                "editorId": item.get("editorId"),
                "plugin": target_name,
                "origin": target_name,
                "references": [],
            }
        )
    return entries


def _append_symbol_usages(
    symbolic_refs: list[dict[str, Any]],
    resolutions: list[dict[str, Any]],
    *,
    final_masters: list[str],
    target_name: str,
    kind: str,
) -> None:
    usages: list[dict[str, Any]] = []
    for resolution in resolutions:
        if resolution.get("source") != "symbol":
            continue
        symbol = str(resolution.get("symbol") or "").strip()
        if not symbol:
            continue
        raw = _raw_for_masters(resolution, final_masters, target_name)
        usages.append(
            {
                "symbol": symbol,
                "formId": hex32(raw),
                "rawFormId": raw,
            }
        )
    _field_edit._append_symbol_references(symbolic_refs, usages, kind=kind)


def _collect_resolutions_from_resp(resp: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for key in (
        "speakerResolution",
        "topicResolution",
        "previousInfoResolution",
        "responseDataResolution",
        "walkAwayResolution",
        "audioOverrideResolution",
    ):
        if resp.get(key) is not None:
            out.append(resp[key])
    for resolution in resp.get("linkToResolutions") or []:
        if resolution is not None:
            out.append(resolution)
    for line in resp.get("lines") or []:
        if line.get("soundResolution") is not None:
            out.append(line["soundResolution"])
    if resp.get("singleLine") and resp["singleLine"].get("soundResolution") is not None:
        out.append(resp["singleLine"]["soundResolution"])
    for cond in resp.get("conditions") or []:
        for key in (
            "referenceResolution",
            "parameter1Resolution",
            "parameter2Resolution",
        ):
            if cond.get(key) is not None:
                out.append(cond[key])
    return out


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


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


def _verify_dialogue_draft(
    draft: bytes,
    *,
    target_name: str,
    topic_raw: int,
    expected_topic: dict[str, Any],
    expected_responses: dict[int, dict[str, Any]],
    expected_order: list[int],
    localized: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    try:
        parsed = _records.parse_plugin_bytes(draft, name=target_name)
    except EditingError as exc:
        raise _error(
            f"Staged dialogue draft could not be reopened: {exc.message}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    found = _find_record_with_path(parsed, topic_raw, b"DIAL")
    if found is None:
        raise _error(
            "Staged dialogue draft is missing the DIAL topic record.",
            "draft_verification_failed",
            plugin=target_name,
            formId=hex32(topic_raw),
        )
    dial_record, ancestors, parent_children, dial_index = found
    if not ancestors or ancestors[0].label != DIAL_GROUP_LABEL or ancestors[0].group_type != 0:
        raise _error(
            "DIAL record is not inside the top-level DIAL group.",
            "draft_verification_failed",
            formId=hex32(topic_raw),
        )
    label = struct.pack("<I", topic_raw)
    child_groups = [
        child
        for child in parent_children
        if isinstance(child, _records.RawGroup)
        and child.group_type == TOPIC_CHILDREN_GROUP_TYPE
        and child.label == label
    ]
    if len(child_groups) != 1:
        raise _error(
            "Dialogue topic must have exactly one type 7 topic children group labeled by the DIAL FormID.",
            "draft_verification_failed",
            formId=hex32(topic_raw),
            groupCount=len(child_groups),
        )
    children_group = child_groups[0]
    if parent_children.index(children_group) <= dial_index:
        raise _error(
            "The type 7 topic children group must follow its DIAL record.",
            "draft_verification_failed",
            formId=hex32(topic_raw),
        )
    info_children = [
        child
        for child in children_group.children
        if isinstance(child, _records.RawRecord) and child.signature == b"INFO"
    ]
    if len(info_children) != len(children_group.children):
        raise _error(
            "Topic children group contains a non-INFO child.",
            "draft_verification_failed",
            formId=hex32(topic_raw),
        )
    actual_order = [int(child.form_id) for child in info_children]
    if actual_order != expected_order:
        raise _error(
            "INFO response order in the type 7 group does not match the requested order.",
            "draft_verification_failed",
            formId=hex32(topic_raw),
            expectedOrder=[hex32(item) for item in expected_order],
            actualOrder=[hex32(item) for item in actual_order],
        )
    dial_subrecords = _records._record_subrecords(dial_record)
    dial_map: dict[bytes, list[bytes]] = {}
    for signature, payload in dial_subrecords:
        dial_map.setdefault(signature, []).append(payload)
    if dial_map.get(b"TIFC") != [struct.pack("<I", len(info_children))]:
        raise _error(
            "DIAL TIFC info count does not match the number of INFO children.",
            "draft_verification_failed",
            formId=hex32(topic_raw),
            expectedCount=len(info_children),
            actualTifc=(
                struct.unpack_from("<I", dial_map[b"TIFC"][0], 0)[0]
                if dial_map.get(b"TIFC") and len(dial_map[b"TIFC"][0]) >= 4
                else None
            ),
        )
    if dial_map.get(b"EDID") != [_editor_payload(expected_topic["editorId"])]:
        raise _error(
            "DIAL Editor ID does not match the requested value.",
            "draft_verification_failed",
            formId=hex32(topic_raw),
        )
    if expected_topic.get("namePayload") is not None:
        if dial_map.get(b"FULL") != [expected_topic["namePayload"]]:
            raise _error(
                "DIAL FULL name does not match the requested value.",
                "draft_verification_failed",
                formId=hex32(topic_raw),
            )
    if dial_map.get(b"PNAM") != [struct.pack("<f", float(expected_topic["priority"]))]:
        raise _error(
            "DIAL priority does not match the requested value.",
            "draft_verification_failed",
            formId=hex32(topic_raw),
        )
    if dial_map.get(b"QNAM") != [struct.pack("<I", int(expected_topic["questRaw"]))]:
        raise _error(
            "DIAL quest reference does not match the resolved quest FormID.",
            "draft_verification_failed",
            formId=hex32(topic_raw),
        )
    expected_data = struct.pack(
        "<BBH",
        int(expected_topic["flags"]) & 0xFF,
        int(expected_topic["category"]) & 0xFF,
        int(expected_topic["subtype"]) & 0xFFFF,
    )
    if dial_map.get(b"DATA") != [expected_data]:
        raise _error(
            "DIAL DATA flags, category, or subtype do not match the requested values.",
            "draft_verification_failed",
            formId=hex32(topic_raw),
        )
    if dial_map.get(b"SNAM") != [expected_topic["subtypeNameBytes"]]:
        raise _error(
            "DIAL SNAM subtype name does not match the requested value.",
            "draft_verification_failed",
            formId=hex32(topic_raw),
        )
    if expected_topic.get("branchRaw") is not None:
        if dial_map.get(b"BNAM") != [struct.pack("<I", int(expected_topic["branchRaw"]))]:
            raise _error(
                "DIAL branch reference does not match the resolved branch FormID.",
                "draft_verification_failed",
                formId=hex32(topic_raw),
            )
    elif b"BNAM" in dial_map:
        raise _error(
            "DIAL has an unexpected BNAM branch subrecord.",
            "draft_verification_failed",
            formId=hex32(topic_raw),
        )

    # Raw INFO verification for expected records.
    for raw_form_id, expected in expected_responses.items():
        record = next(
            (child for child in info_children if int(child.form_id) == raw_form_id),
            None,
        )
        if record is None:
            raise _error(
                "Expected INFO response record is missing from the topic children group.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
            )
        subrecords = _records._record_subrecords(record)
        by_sig: dict[bytes, list[bytes]] = {}
        for signature, payload in subrecords:
            by_sig.setdefault(signature, []).append(payload)
        if expected.get("editorId") is not None:
            if by_sig.get(b"EDID") != [_editor_payload(expected["editorId"])]:
                raise _error(
                    "INFO Editor ID does not match the requested value.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
        if expected.get("enam") is not None and by_sig.get(b"ENAM") != [expected["enam"]]:
            raise _error(
                "INFO response flags or reset hours do not match the requested values.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
            )
        if expected.get("cnam") is not None and by_sig.get(b"CNAM") != [expected["cnam"]]:
            raise _error(
                "INFO favor level does not match the requested value.",
                "draft_verification_failed",
                formId=hex32(raw_form_id),
            )
        expected_lines = expected.get("lines")
        if expected_lines is not None:
            actual_lines: list[dict[str, bytes | None]] = []
            current: dict[str, bytes | None] | None = None
            for signature, payload in subrecords:
                if signature == b"TRDT":
                    current = {"trdt": payload, "nam1": None, "nam2": None, "nam3": None}
                    actual_lines.append(current)
                elif signature in (b"NAM1", b"NAM2", b"NAM3"):
                    if current is None:
                        current = {"trdt": None, "nam1": None, "nam2": None, "nam3": None}
                        actual_lines.append(current)
                    current[signature.decode("ascii").lower()] = payload
            if actual_lines != expected_lines:
                raise _error(
                    "INFO response lines do not match the requested text, notes, edits, or TRDT data.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
        expected_conditions = expected.get("conditions")
        if expected_conditions is not None:
            actual_conditions: list[dict[str, bytes | None]] = []
            current_cond: dict[str, bytes | None] | None = None
            for signature, payload in subrecords:
                if signature == b"CTDA":
                    current_cond = {"ctda": payload, "cis2": None}
                    actual_conditions.append(current_cond)
                elif signature == b"CIS2" and current_cond is not None and current_cond["cis2"] is None:
                    current_cond["cis2"] = payload
            if actual_conditions != expected_conditions:
                raise _error(
                    "INFO conditions do not match the requested CTDA payloads.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
        for key, signature in (
            ("speakerRaw", b"ANAM"),
            ("promptPayload", b"RNAM"),
            ("previousRaw", b"PNAM"),
            ("topicRaw", b"TPIC"),
            ("responseDataRaw", b"DNAM"),
            ("walkAwayRaw", b"TWAT"),
            ("audioOverrideRaw", b"ONAM"),
        ):
            if key not in expected:
                continue
            value = expected[key]
            if value is None:
                if signature in by_sig:
                    raise _error(
                        f"INFO has an unexpected {signature.decode('ascii')} subrecord.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                    )
            else:
                expected_payload = (
                    value
                    if isinstance(value, (bytes, bytearray))
                    else struct.pack("<I", int(value))
                )
                if by_sig.get(signature) != [bytes(expected_payload)]:
                    raise _error(
                        f"INFO {signature.decode('ascii')} subrecord does not match the resolved value.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                    )
        if "linksRaw" in expected:
            expected_links = [struct.pack("<I", int(item)) for item in expected["linksRaw"]]
            if by_sig.get(b"TCLT", []) != expected_links:
                raise _error(
                    "INFO TCLT link list does not match the resolved links.",
                    "draft_verification_failed",
                    formId=hex32(raw_form_id),
                )
        if "vmadBytes" in expected:
            expected_vmad = expected["vmadBytes"]
            if expected_vmad is None:
                if b"VMAD" in by_sig:
                    raise _error(
                        "INFO has an unexpected VMAD subrecord.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                    )
            else:
                if by_sig.get(b"VMAD") != [bytes(expected_vmad)]:
                    raise _error(
                        "INFO VMAD subrecord does not match the encoded scripts and fragments.",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                    )
                try:
                    parse_vmad(bytes(expected_vmad), record_type=INFO_SIGNATURE)
                except VmadError as exc:
                    raise _error(
                        f"INFO VMAD does not decode: {exc}",
                        "draft_verification_failed",
                        formId=hex32(raw_form_id),
                    ) from exc

    # Reopen with bethkit and decode/validate.
    import bethkit as bk

    findings: list[dict[str, Any]] = []
    response_reports: list[dict[str, Any]] = []
    vmad_reports: list[dict[str, Any]] = []
    try:
        with bk.Plugin.from_bytes(draft, bk.Game.SKYRIM_SE, name=target_name) as plugin:
            reopened_topic = plugin.find_record(topic_raw)
            if reopened_topic is None or bytes(reopened_topic.signature) != b"DIAL":
                raise _error(
                    "bethkit could not reopen the DIAL topic record from the draft.",
                    "draft_verification_failed",
                    formId=hex32(topic_raw),
                )
            catalog = bk.SchemaCatalog.embedded()
            package = catalog.package(bk.Game.SKYRIM_SE)
            context = bk.SemanticContext(package)
            try:
                topic_snapshot = context.snapshot(
                    reopened_topic, localized=plugin.is_localized
                )
                topic_values = _snapshot_values(topic_snapshot)
                topic_validation = context.validate(
                    reopened_topic,
                    localized=plugin.is_localized,
                    xedit_compatible=True,
                )
                for diagnostic in getattr(topic_validation, "diagnostics", ()) or ():
                    severity = str(getattr(diagnostic, "severity", "warning"))
                    message = str(getattr(diagnostic, "message", "") or "")
                    code = str(getattr(diagnostic, "code", "") or "schema_diagnostic")
                    if severity == "error":
                        raise _error(
                            f"bethkit schema validation reported an error for the DIAL topic: {message}",
                            "draft_verification_failed",
                            formId=hex32(topic_raw),
                            diagnostics=[message],
                        )
                    findings.append(
                        {
                            "severity": "info" if severity == "information" else "warning",
                            "kind": f"schema_{code}",
                            "code": code,
                            "message": message,
                            "signature": DIAL_SIGNATURE,
                            "formId": hex32(topic_raw),
                        }
                    )
                if topic_values.get(DIAL_SCHEMA_PATHS["editorId"]) != expected_topic["editorId"]:
                    raise _error(
                        "bethkit schema decode reported an unexpected DIAL Editor ID.",
                        "draft_verification_failed",
                        formId=hex32(topic_raw),
                    )
                if topic_values.get(DIAL_SCHEMA_PATHS["quest"]) != int(expected_topic["questRaw"]):
                    raise _error(
                        "bethkit schema decode reported an unexpected DIAL quest reference.",
                        "draft_verification_failed",
                        formId=hex32(topic_raw),
                    )
                if topic_values.get(DIAL_SCHEMA_PATHS["infoCount"]) != len(info_children):
                    raise _error(
                        "bethkit schema decode reported an unexpected DIAL info count.",
                        "draft_verification_failed",
                        formId=hex32(topic_raw),
                    )
                if topic_values.get(DIAL_SCHEMA_PATHS["topicFlags"]) != int(expected_topic["flags"]):
                    raise _error(
                        "bethkit schema decode reported unexpected DIAL topic flags.",
                        "draft_verification_failed",
                        formId=hex32(topic_raw),
                    )
                if topic_values.get(DIAL_SCHEMA_PATHS["category"]) != int(expected_topic["category"]):
                    raise _error(
                        "bethkit schema decode reported an unexpected DIAL category.",
                        "draft_verification_failed",
                        formId=hex32(topic_raw),
                    )
                if topic_values.get(DIAL_SCHEMA_PATHS["subtype"]) != int(expected_topic["subtype"]):
                    raise _error(
                        "bethkit schema decode reported an unexpected DIAL subtype.",
                        "draft_verification_failed",
                        formId=hex32(topic_raw),
                    )
                if not localized and expected_topic.get("name") is not None:
                    if topic_values.get(DIAL_SCHEMA_PATHS["name"]) != expected_topic["name"]:
                        raise _error(
                            "bethkit schema decode reported an unexpected DIAL name.",
                            "draft_verification_failed",
                            formId=hex32(topic_raw),
                        )

                for record in info_children:
                    raw_form_id = int(record.form_id)
                    reopened = plugin.find_record(raw_form_id)
                    if reopened is None or bytes(reopened.signature) != b"INFO":
                        raise _error(
                            "bethkit could not reopen an INFO response record from the draft.",
                            "draft_verification_failed",
                            formId=hex32(raw_form_id),
                        )
                    snapshot = context.snapshot(
                        reopened, localized=plugin.is_localized
                    )
                    values = _snapshot_values(snapshot)
                    validation = context.validate(
                        reopened,
                        localized=plugin.is_localized,
                        xedit_compatible=True,
                    )
                    for diagnostic in getattr(validation, "diagnostics", ()) or ():
                        severity = str(getattr(diagnostic, "severity", "warning"))
                        message = str(getattr(diagnostic, "message", "") or "")
                        code = str(getattr(diagnostic, "code", "") or "schema_diagnostic")
                        if severity == "error":
                            raise _error(
                                f"bethkit schema validation reported an error for INFO {hex32(raw_form_id)}: {message}",
                                "draft_verification_failed",
                                formId=hex32(raw_form_id),
                                diagnostics=[message],
                            )
                        findings.append(
                            {
                                "severity": "info" if severity == "information" else "warning",
                                "kind": f"schema_{code}",
                                "code": code,
                                "message": message,
                                "signature": INFO_SIGNATURE,
                                "formId": hex32(raw_form_id),
                            }
                        )
                    expected = expected_responses.get(raw_form_id)
                    if expected is not None:
                        if "flags" in expected and values.get(INFO_SCHEMA_PATHS["flags"]) != int(expected["flags"]):
                            raise _error(
                                "bethkit schema decode reported unexpected INFO response flags.",
                                "draft_verification_failed",
                                formId=hex32(raw_form_id),
                            )
                        if "resetHours" in expected and values.get(INFO_SCHEMA_PATHS["resetHours"]) != int(expected["resetHours"]):
                            raise _error(
                                "bethkit schema decode reported unexpected INFO reset hours.",
                                "draft_verification_failed",
                                formId=hex32(raw_form_id),
                            )
                        if "favor" in expected and values.get(INFO_SCHEMA_PATHS["favor"]) != int(expected["favor"]):
                            raise _error(
                                "bethkit schema decode reported an unexpected INFO favor level.",
                                "draft_verification_failed",
                                formId=hex32(raw_form_id),
                            )
                        if "speakerRaw" in expected:
                            actual_speaker = values.get(INFO_SCHEMA_PATHS["speaker"])
                            if expected["speakerRaw"] is None:
                                if actual_speaker not in (None, 0):
                                    raise _error(
                                        "bethkit schema decode reported an unexpected INFO speaker.",
                                        "draft_verification_failed",
                                        formId=hex32(raw_form_id),
                                    )
                            elif actual_speaker != int(expected["speakerRaw"]):
                                raise _error(
                                    "bethkit schema decode reported an unexpected INFO speaker.",
                                    "draft_verification_failed",
                                    formId=hex32(raw_form_id),
                                )
                        if "walkAwayRaw" in expected:
                            actual_walk = values.get(INFO_SCHEMA_PATHS["walkAwayTopic"])
                            if expected["walkAwayRaw"] is None:
                                if actual_walk not in (None, 0):
                                    raise _error(
                                        "bethkit schema decode reported an unexpected INFO walk away topic.",
                                        "draft_verification_failed",
                                        formId=hex32(raw_form_id),
                                    )
                            elif actual_walk != int(expected["walkAwayRaw"]):
                                raise _error(
                                    "bethkit schema decode reported an unexpected INFO walk away topic.",
                                    "draft_verification_failed",
                                    formId=hex32(raw_form_id),
                                )
                        if "audioOverrideRaw" in expected:
                            actual_audio = values.get(INFO_SCHEMA_PATHS["audioOutputOverride"])
                            if expected["audioOverrideRaw"] is None:
                                if actual_audio not in (None, 0):
                                    raise _error(
                                        "bethkit schema decode reported an unexpected INFO audio output override.",
                                        "draft_verification_failed",
                                        formId=hex32(raw_form_id),
                                    )
                            elif actual_audio != int(expected["audioOverrideRaw"]):
                                raise _error(
                                    "bethkit schema decode reported an unexpected INFO audio output override.",
                                    "draft_verification_failed",
                                    formId=hex32(raw_form_id),
                                )
                        if not localized and expected.get("textDisplay") is not None:
                            actual_text = values.get(
                                "INFO/9:Responses/repeat/0:Response/1:Response Text/payload"
                            )
                            if actual_text != expected["textDisplay"]:
                                raise _error(
                                    "bethkit schema decode reported unexpected INFO response text.",
                                    "draft_verification_failed",
                                    formId=hex32(raw_form_id),
                                )
                        if not localized and expected.get("promptDisplay") is not None:
                            if values.get(INFO_SCHEMA_PATHS["prompt"]) != expected["promptDisplay"]:
                                raise _error(
                                    "bethkit schema decode reported an unexpected INFO prompt.",
                                    "draft_verification_failed",
                                    formId=hex32(raw_form_id),
                                )
                    vmad_payload = next(
                        (
                            payload
                            for signature, payload in _records._record_subrecords(record)
                            if signature == b"VMAD"
                        ),
                        None,
                    )
                    vmad_report = None
                    if vmad_payload is not None:
                        try:
                            parsed_vmad = parse_vmad(vmad_payload, record_type=INFO_SIGNATURE)
                        except VmadError as exc:
                            raise _error(
                                f"bethkit reopened INFO VMAD does not decode: {exc}",
                                "draft_verification_failed",
                                formId=hex32(raw_form_id),
                            ) from exc
                        vmad_report = _vmad_report(parsed_vmad)
                        vmad_reports.append(
                            {"formId": hex32(raw_form_id), **vmad_report}
                        )
                    response_reports.append(
                        {
                            "formId": hex32(raw_form_id),
                            "editorId": expected.get("editorId") if expected else None,
                            "text": expected.get("textDisplay") if expected else None,
                            "vmad": vmad_report,
                        }
                    )
            finally:
                context.close()
                package.close()
                catalog.close()
    except DialogueAuthoringError:
        raise
    except Exception as exc:
        raise _error(
            f"bethkit could not reopen the staged dialogue draft: {exc}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc

    verification = {
        "verified": True,
        "bethkitDecoded": True,
        "schemaErrors": [],
        "schemaWarnings": [item["message"] for item in findings],
        "topic": {
            "formId": hex32(topic_raw),
            "editorId": expected_topic["editorId"],
            "infoCount": len(info_children),
            "questRaw": int(expected_topic["questRaw"]),
        },
        "childrenGroup": {
            "labelFormId": hex32(topic_raw),
            "labelHex": label.hex(),
            "groupType": TOPIC_CHILDREN_GROUP_TYPE,
            "infoCount": len(info_children),
            "order": [hex32(item) for item in actual_order],
        },
        "responses": response_reports,
        "vmad": vmad_reports,
        "infoCountMatches": True,
        "orderMatches": True,
    }
    return verification, findings


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


def _validate_common_flags(
    apply: Any, force: Any, allow_official_master: Any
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


def _resolve_target(
    target: str | Path,
    *,
    allow_official_master: bool,
    workspace: str | Path | None,
) -> Path:
    target_path = resolve_target_path(target, workspace=workspace)
    if target_path.suffix.lower() not in PLUGIN_SUFFIXES:
        raise _error(
            f"Target must be an .esp, .esm, or .esl plugin: {target_path}",
            "invalid_plugin_extension",
            targetPath=str(target_path),
        )
    if target_path.name.lower() in OFFICIAL_MASTERS and not allow_official_master:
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
    return target_path


def _load_base_state(
    target_path: Path,
    *,
    plan_id: str | None,
    home: str | Path | None,
    workspace: str | Path | None,
) -> dict[str, Any]:
    if plan_id is not None:
        existing_plan = load_pending_plan(
            plan_id, target_path=target_path, home=home, workspace=workspace
        )
        base_bytes = read_draft(existing_plan)
        return {
            "existingPlan": existing_plan,
            "baseBytes": base_bytes,
            "symbolicRefs": copy.deepcopy(
                list(existing_plan.get("symbolicReferences") or [])
            ),
            "allocations": copy.deepcopy(
                list(existing_plan.get("formIdAllocations") or [])
            ),
            "operations": copy.deepcopy(list(existing_plan.get("operations") or [])),
            "metadata": copy.deepcopy(dict(existing_plan.get("metadata") or {})),
        }
    return {
        "existingPlan": None,
        "baseBytes": target_path.read_bytes(),
        "symbolicRefs": [],
        "allocations": [],
        "operations": [],
        "metadata": {},
    }


def _parse_base_plugin(
    base_bytes: bytes, target_name: str, target_path: Path
) -> _records.ParsedPlugin:
    if not base_bytes:
        raise _error(
            f"Target plugin is empty: {target_path}",
            "invalid_plugin",
            targetPath=str(target_path),
        )
    try:
        return _records.parse_plugin_bytes(base_bytes, name=target_name)
    except EditingError as exc:
        raise _error(
            f"Target plugin could not be parsed: {target_name}",
            "invalid_plugin",
            targetPath=str(target_path),
            detail=getattr(exc, "message", str(exc)),
        ) from exc


def _pending_symbol_entries(
    *,
    target_name: str,
    records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for item in records:
        symbol = item.get("symbol")
        if not symbol:
            continue
        entries.append(
            {
                "symbol": symbol,
                "formId": None,
                "rawFormId": None,
                "objectId": None,
                "signature": item["signature"],
                "editorId": item.get("editorId"),
                "plugin": target_name,
                "origin": target_name,
                "references": [],
                "pending": True,
            }
        )
    return entries


def _check_duplicate_symbols(
    existing_symbols: list[Any],
    new_symbols: list[tuple[str, str]],
) -> None:
    seen: dict[str, str] = {}
    for entry in existing_symbols:
        if isinstance(entry, dict) and entry.get("symbol"):
            seen[str(entry["symbol"])] = "plan"
    for symbol, field in new_symbols:
        if not symbol:
            continue
        if symbol in seen:
            raise _error(
                f"Symbol {symbol} is already defined in this plan.",
                "duplicate_symbol",
                symbol=symbol,
                field=field,
            )
        seen[symbol] = field


def _update_pending_symbols(
    entries: list[dict[str, Any]],
    assignments: dict[str, int],
    *,
    final_masters: list[str],
) -> None:
    self_slot = len(final_masters)
    for entry in entries:
        symbol = entry.get("symbol")
        if symbol in assignments:
            object_id = int(assignments[symbol])
            raw = ((self_slot & 0xFF) << 24) | object_id
            entry["objectId"] = object_id
            entry["rawFormId"] = raw
            entry["formId"] = hex32(raw)
            entry["pending"] = True


def _response_report(
    resp: dict[str, Any],
    *,
    raw_form_id: int,
    order_index: int,
    masters: list[str],
    target_name: str,
    vmad_report: dict[str, Any] | None,
) -> dict[str, Any]:
    def raw_of(resolution: dict[str, Any] | None, field: str) -> int | None:
        if resolution is None:
            return None
        return _raw_for_masters(resolution, masters, target_name, field=field)

    lines_report: list[dict[str, Any]] = []
    if "lines" in resp:
        line_source = resp["lines"]
    elif "singleLine" in resp:
        line_source = [resp["singleLine"]]
    else:
        line_source = []
    for line_index, line in enumerate(line_source):
        sound_raw = raw_of(
            line.get("soundResolution"), f"responses[{order_index}].line[{line_index}].sound"
        )
        lines_report.append(
            {
                "text": line.get("text"),
                "notes": line.get("notes", ""),
                "edits": line.get("edits", ""),
                "emotion": line.get("emotion", 0),
                "emotionValue": line.get("emotionValue", 50),
                "responseNumber": line.get("responseNumber", 1),
                "flags": line.get("flags", 1),
                "sound": _ref_info(line.get("soundResolution"), sound_raw),
            }
        )
    conditions_report: list[dict[str, Any]] = []
    for cond_index, cond in enumerate(resp.get("conditions") or []):
        if "raw" in cond:
            conditions_report.append(cond["report"])
            continue
        ctda, cis2 = _encode_condition(
            cond,
            masters=masters,
            target_name=target_name,
            field=f"responses[{order_index}].conditions[{cond_index}]",
        )
        report = _condition_report(ctda)
        if cis2 is not None:
            report["parameter2String"] = cis2.rstrip(b"\x00").decode("cp1252", "replace")
        conditions_report.append(report)
    speaker_raw = raw_of(resp.get("speakerResolution"), "speaker")
    topic_raw = raw_of(resp.get("topicResolution"), "topic")
    previous_raw = raw_of(resp.get("previousInfoResolution"), "previous_info")
    response_data_raw = raw_of(resp.get("responseDataResolution"), "response_data")
    walk_raw = raw_of(resp.get("walkAwayResolution"), "walk_away_topic")
    audio_raw = raw_of(resp.get("audioOverrideResolution"), "audio_output_override")
    links_report = [
        _ref_info(
            resolution,
            raw_of(resolution, f"link_to[{link_index}]"),
        )
        for link_index, resolution in enumerate(resp.get("linkToResolutions") or [])
    ]
    text_display = None
    if lines_report:
        texts = [str(item["text"]) for item in lines_report if item.get("text") is not None]
        text_display = "\n".join(texts) if texts else None
    return {
        "index": order_index,
        "signature": INFO_SIGNATURE,
        "formId": hex32(raw_form_id),
        "rawFormId": raw_form_id,
        "objectId": hex24(raw_form_id & 0xFFFFFF),
        "editorId": resp.get("editorId"),
        "symbol": resp.get("symbol"),
        "text": text_display,
        "lines": lines_report,
        "speaker": _ref_info(resp.get("speakerResolution"), speaker_raw),
        "flags": int(resp.get("flags", 0)),
        "resetHours": int(resp.get("resetHours", 0)),
        "favor": int(resp.get("favor", 0)),
        "prompt": resp.get("prompt"),
        "conditions": conditions_report,
        "links": links_report,
        "topic": _ref_info(resp.get("topicResolution"), topic_raw),
        "previousInfo": _ref_info(resp.get("previousInfoResolution"), previous_raw),
        "responseData": _ref_info(resp.get("responseDataResolution"), response_data_raw),
        "walkAwayTopic": _ref_info(resp.get("walkAwayResolution"), walk_raw),
        "audioOutputOverride": _ref_info(resp.get("audioOverrideResolution"), audio_raw),
        "voicePath": resp.get("voicePath"),
        "vmad": vmad_report,
    }


def _expected_response_from_resp(
    resp: dict[str, Any],
    *,
    raw_form_id: int,
    masters: list[str],
    target_name: str,
    vmad_bytes: bytes | None,
    localized: bool,
    field_prefix: str,
) -> dict[str, Any]:
    def raw_of(resolution: dict[str, Any] | None, field: str) -> int | None:
        if resolution is None:
            return None
        return _raw_for_masters(resolution, masters, target_name, field=field)

    expected: dict[str, Any] = {
        "editorId": resp.get("editorId"),
        "flags": int(resp.get("flags", 0)),
        "resetHours": int(resp.get("resetHours", 0)),
        "favor": int(resp.get("favor", 0)),
        "enam": struct.pack(
            "<HH", int(resp.get("flags", 0)), int(resp.get("resetHours", 0))
        ),
        "cnam": bytes([int(resp.get("favor", 0)) & 0xFF]),
        "speakerRaw": raw_of(resp.get("speakerResolution"), f"{field_prefix}.speaker"),
        "promptPayload": resp.get("promptPayload"),
        "previousRaw": raw_of(
            resp.get("previousInfoResolution"), f"{field_prefix}.previous_info"
        ),
        "topicRaw": raw_of(resp.get("topicResolution"), f"{field_prefix}.topic"),
        "responseDataRaw": raw_of(
            resp.get("responseDataResolution"), f"{field_prefix}.response_data"
        ),
        "walkAwayRaw": raw_of(
            resp.get("walkAwayResolution"), f"{field_prefix}.walk_away_topic"
        ),
        "audioOverrideRaw": raw_of(
            resp.get("audioOverrideResolution"), f"{field_prefix}.audio_output_override"
        ),
        "linksRaw": [
            (
                0
                if resolution is None
                else _raw_for_masters(
                    resolution, masters, target_name, field=f"{field_prefix}.link_to"
                )
            )
            for resolution in (resp.get("linkToResolutions") or [])
        ],
        "vmadBytes": vmad_bytes,
        "promptDisplay": resp.get("prompt"),
    }
    lines: list[dict[str, bytes | None]] = []
    if "lines" in resp:
        line_source = resp["lines"]
    elif "singleLine" in resp:
        line_source = [resp["singleLine"]]
    else:
        line_source = []
    for line_index, line in enumerate(line_source):
        encoded = _encode_line(
            line,
            localized=localized,
            masters=masters,
            target_name=target_name,
            field=f"{field_prefix}.line[{line_index}]",
        )
        lines.append(
            {
                "trdt": encoded["trdt"],
                "nam1": encoded["nam1"],
                "nam2": encoded["nam2"],
                "nam3": encoded["nam3"],
            }
        )
    expected["lines"] = lines
    conditions: list[dict[str, bytes | None]] = []
    for cond_index, cond in enumerate(resp.get("conditions") or []):
        ctda, cis2 = _encode_condition(
            cond,
            masters=masters,
            target_name=target_name,
            field=f"{field_prefix}.conditions[{cond_index}]",
        )
        conditions.append({"ctda": ctda, "cis2": cis2})
    expected["conditions"] = conditions
    if lines:
        first_text = line_source[0].get("text")
        expected["textDisplay"] = first_text
    return expected


def _expected_from_comp(
    comp: dict[str, Any],
    *,
    localized: bool,
) -> dict[str, Any]:
    """Build exact raw expectations from an INFO component model."""

    def unpack_raw(payload: bytes | None) -> int | None:
        if payload is None or len(payload) < 4:
            return None
        return struct.unpack_from("<I", payload, 0)[0]

    edid = comp.get("edid")
    editor_id = (
        edid.rstrip(b"\x00").decode("utf-8", "replace") if edid is not None else None
    )
    lines = [
        {
            "trdt": line.get("trdt"),
            "nam1": line.get("nam1"),
            "nam2": line.get("nam2"),
            "nam3": line.get("nam3"),
        }
        for line in (comp.get("lines") or [])
    ]
    conditions = [
        {"ctda": cond.get("ctda"), "cis2": cond.get("cis2")}
        for cond in (comp.get("conditions") or [])
    ]
    enam = comp.get("enam")
    flags, reset_hours = 0, 0
    if enam is not None and len(enam) >= 4:
        flags, reset_hours = struct.unpack_from("<HH", enam, 0)
    cnam = comp.get("cnam")
    favor = cnam[0] if cnam else 0
    text_display = None
    if lines and lines[0].get("nam1") is not None and not localized:
        text_display = lines[0]["nam1"].rstrip(b"\x00").decode("cp1252", "replace")
    prompt_display = None
    if comp.get("rnam") is not None and not localized:
        prompt_display = comp["rnam"].rstrip(b"\x00").decode("cp1252", "replace")
    return {
        "editorId": editor_id,
        "flags": flags,
        "resetHours": reset_hours,
        "favor": favor,
        "enam": enam,
        "cnam": cnam,
        "speakerRaw": unpack_raw(comp.get("anam")),
        "promptPayload": comp.get("rnam"),
        "previousRaw": unpack_raw(comp.get("pnam")),
        "topicRaw": unpack_raw(comp.get("tpic")),
        "responseDataRaw": unpack_raw(comp.get("dnam")),
        "walkAwayRaw": unpack_raw(comp.get("twat")),
        "audioOverrideRaw": unpack_raw(comp.get("onam")),
        "linksRaw": [unpack_raw(item) or 0 for item in (comp.get("tclt") or [])],
        "vmadBytes": comp.get("vmad"),
        "lines": lines,
        "conditions": conditions,
        "textDisplay": text_display,
        "promptDisplay": prompt_display,
    }


def create_dialogue(
    target: str | Path,
    *,
    editor_id: Any = None,
    name: Any = None,
    prompt: Any = None,
    priority: Any = None,
    flags: Any = None,
    topic_flags: Any = None,
    category: Any = None,
    subtype: Any = None,
    subtype_name: Any = None,
    branch: Any = None,
    quest: Any = None,
    responses: Any = None,
    form_id: str | int | None = None,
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
    """Plan or create a DIAL topic and ordered INFO responses in one plan.

    The default returns a pending plan preview and writes nothing. Pass
    ``apply=True`` to apply the plan once after bethkit verification. Responses
    are created in list order inside a type 7 topic children group labeled by
    the new DIAL FormID. Symbolic references resolve quests, NPCs, topics, and
    responses created in the same plan. Invalid references, missing required
    data, and malformed conditions, scripts, fragments, or voice paths fail
    before any plan or target file changes.
    """
    _validate_common_flags(apply, force, allow_official_master)
    if responses is None:
        responses = []
    if not isinstance(responses, list):
        raise _error(
            "responses must be a list of response objects.",
            "invalid_response",
            field="responses",
        )
    if symbol is not None:
        try:
            clean_symbol = _new_records._normalize_symbol(symbol)
        except EditingError as exc:
            raise _error(exc.message, exc.code, **exc.details) from exc
    else:
        clean_symbol = None

    with EDIT_LOCK:
        target_path = _resolve_target(
            target,
            allow_official_master=allow_official_master,
            workspace=workspace,
        )
        target_name = target_path.name
        state = _load_base_state(
            target_path, plan_id=plan_id, home=home, workspace=workspace
        )
        base_bytes = state["baseBytes"]
        base_plugin = _parse_base_plugin(base_bytes, target_name, target_path)
        base_masters = list(base_plugin.masters)
        localized = bool(
            _new_records._plugin_flags(base_plugin) & LOCALIZED_FLAG
        )
        lookup = resolve_form_id or lookup_record

        topic_norm = _normalize_topic_create(
            editor_id=editor_id,
            name=name,
            prompt=prompt,
            priority=priority,
            flags=flags,
            topic_flags=topic_flags,
            category=category,
            subtype=subtype,
            subtype_name=subtype_name,
            branch=branch,
            quest=quest,
            localized=localized,
        )
        response_norms = [
            _normalize_response_spec(
                spec, index=index, localized=localized, for_edit=False
            )
            for index, spec in enumerate(responses)
        ]
        new_symbols: list[tuple[str, str]] = []
        if clean_symbol:
            new_symbols.append((clean_symbol, "symbol"))
        for index, resp in enumerate(response_norms):
            if resp.get("symbol"):
                new_symbols.append((resp["symbol"], f"responses[{index}].symbol"))
        _check_duplicate_symbols(state["symbolicRefs"], new_symbols)

        pending_records = [
            {
                "symbol": clean_symbol,
                "signature": DIAL_SIGNATURE,
                "editorId": topic_norm["editorId"],
            }
        ] + [
            {
                "symbol": resp.get("symbol"),
                "signature": INFO_SIGNATURE,
                "editorId": resp.get("editorId"),
            }
            for resp in response_norms
        ]
        pending_entries = _pending_symbol_entries(
            target_name=target_name, records=pending_records
        )

        # Pass 1: validate references and VMAD operations before writing.
        resolver = _DialogueResolver(
            base_plugin=base_plugin,
            target_name=target_name,
            symbolic_refs=state["symbolicRefs"],
            lookup=lookup,
            pending_symbols=pending_entries,
        )
        topic_resolved = _resolve_topic_refs(topic_norm, resolver)
        response_resolved = [
            _resolve_response_refs(resp, resolver, field_prefix=f"responses[{index}]")
            for index, resp in enumerate(response_norms)
        ]
        for index, resp in enumerate(response_resolved):
            ops = _vmad_ops_from_response(resp, field_prefix=f"responses[{index}]")
            _validate_vmad_ops(
                ops,
                resolver=resolver,
                existing_vmad=None,
                field_prefix=f"responses[{index}]",
            )
        origins = resolver.external_origins()
        extra_masters = _collect_extra_masters(
            base_masters, target_name, masters, origins
        )
        final_masters = list(base_masters) + extra_masters

        # Assign FormIDs deterministically for topic and responses.
        requests = [form_id] + [resp.get("formId") for resp in response_norms]
        field_prefixes = ["topic"] + [
            f"responses[{index}]" for index in range(len(response_norms))
        ]
        object_ids = _assign_object_ids(
            base_plugin, target_name, requests, field_prefixes=field_prefixes
        )
        topic_object_id = object_ids[0]
        response_object_ids = object_ids[1:]
        assignments: dict[str, int] = {}
        if clean_symbol:
            assignments[clean_symbol] = topic_object_id
        for resp, object_id in zip(response_norms, response_object_ids):
            if resp.get("symbol"):
                assignments[resp["symbol"]] = object_id
        _update_pending_symbols(
            pending_entries, assignments, final_masters=final_masters
        )

        # Pass 2: final resolution with assigned object IDs.
        resolver = _DialogueResolver(
            base_plugin=base_plugin,
            target_name=target_name,
            symbolic_refs=state["symbolicRefs"],
            lookup=lookup,
            pending_symbols=pending_entries,
        )
        topic_resolved = _resolve_topic_refs(topic_norm, resolver)
        response_resolved = [
            _resolve_response_refs(resp, resolver, field_prefix=f"responses[{index}]")
            for index, resp in enumerate(response_norms)
        ]
        self_slot = len(final_masters)
        topic_raw = ((self_slot & 0xFF) << 24) | topic_object_id
        response_raws = [
            ((self_slot & 0xFF) << 24) | object_id
            for object_id in response_object_ids
        ]

        # Build the working plugin tree.
        working = _records.parse_plugin_bytes(base_bytes, name=target_name)
        _apply_masters_to_plugin(
            working,
            base_masters=base_masters,
            final_masters=final_masters,
            target_name=target_name,
            base_bytes=base_bytes,
        )
        if final_masters != base_masters:
            _new_records._remap_plan_entries(
                state["allocations"],
                state["symbolicRefs"],
                state["operations"],
                len(base_masters),
                len(final_masters),
            )
        top_group = _records._find_or_create_group(
            working.children,
            label=DIAL_GROUP_LABEL,
            group_type=0,
            rest=GROUP_REST,
        )
        dial_subrecords = _encode_topic_subrecords(
            topic_resolved,
            masters=final_masters,
            target_name=target_name,
            info_count=len(response_norms),
        )
        dial_record = _make_record(DIAL_SIGNATURE, topic_raw, dial_subrecords)
        top_group.children.append(dial_record)
        children_group = _records.RawGroup(
            label=struct.pack("<I", topic_raw),
            group_type=TOPIC_CHILDREN_GROUP_TYPE,
            rest=GROUP_REST,
            children=[],
        )
        top_group.children.append(children_group)

        response_reports: list[dict[str, Any]] = []
        expected_responses: dict[int, dict[str, Any]] = {}
        vmad_reports: list[dict[str, Any]] = []
        for index, (resp, raw_form_id) in enumerate(
            zip(response_resolved, response_raws)
        ):
            field_prefix = f"responses[{index}]"
            ops = _vmad_ops_from_response(resp, field_prefix=field_prefix)
            vmad_result = _build_vmad_bytes(
                ops,
                resolver=resolver,
                existing_vmad=None,
                masters=final_masters,
                target_name=target_name,
                record_form_id=raw_form_id,
                field_prefix=field_prefix,
            )
            vmad_bytes = vmad_result["vmadBytes"] if vmad_result else None
            vmad_report = (
                _vmad_report(vmad_result["parsedAfter"]) if vmad_result else None
            )
            comp = _encode_response_components(
                resp,
                localized=localized,
                masters=final_masters,
                target_name=target_name,
                vmad_bytes=vmad_bytes,
                field_prefix=field_prefix,
            )
            subrecords = _rebuild_info_subrecords(comp)
            info_record = _make_record(INFO_SIGNATURE, raw_form_id, subrecords)
            children_group.children.append(info_record)
            expected = _expected_response_from_resp(
                resp,
                raw_form_id=raw_form_id,
                masters=final_masters,
                target_name=target_name,
                vmad_bytes=vmad_bytes,
                localized=localized,
                field_prefix=field_prefix,
            )
            expected_responses[raw_form_id] = expected
            report = _response_report(
                resp,
                raw_form_id=raw_form_id,
                order_index=index,
                masters=final_masters,
                target_name=target_name,
                vmad_report=vmad_report,
            )
            response_reports.append(report)
            if vmad_report is not None:
                vmad_reports.append({"formId": hex32(raw_form_id), **vmad_report})
        _records._set_num_records(working)
        draft_bytes = working.to_bytes()

        expected_topic = {
            "editorId": topic_resolved["editorId"],
            "namePayload": topic_resolved.get("namePayload"),
            "name": topic_resolved.get("name"),
            "priority": topic_resolved["priority"],
            "branchRaw": (
                _raw_for_masters(
                    topic_resolved["branchResolution"],
                    final_masters,
                    target_name,
                    field="branch",
                )
                if topic_resolved.get("branchResolution") is not None
                else None
            ),
            "questRaw": _raw_for_masters(
                topic_resolved["questResolution"],
                final_masters,
                target_name,
                field="quest",
            ),
            "flags": topic_resolved["flags"],
            "category": topic_resolved["category"],
            "subtype": topic_resolved["subtype"],
            "subtypeNameBytes": topic_resolved["subtypeNameBytes"],
            "infoCount": len(response_norms),
        }
        verification, schema_findings = _verify_dialogue_draft(
            draft_bytes,
            target_name=target_name,
            topic_raw=topic_raw,
            expected_topic=expected_topic,
            expected_responses=expected_responses,
            expected_order=response_raws,
            localized=localized,
        )

        # Build plan metadata, allocations, and symbols.
        symbolic_refs = copy.deepcopy(state["symbolicRefs"])
        new_symbol_entries = _symbol_entries_for_new_records(
            target_name=target_name,
            final_masters=final_masters,
            records=[
                {
                    "symbol": clean_symbol,
                    "objectId": topic_object_id,
                    "signature": DIAL_SIGNATURE,
                    "editorId": topic_resolved["editorId"],
                }
            ]
            + [
                {
                    "symbol": resp.get("symbol"),
                    "objectId": object_id,
                    "signature": INFO_SIGNATURE,
                    "editorId": resp.get("editorId"),
                }
                for resp, object_id in zip(response_norms, response_object_ids)
            ],
        )
        symbolic_refs.extend(new_symbol_entries)
        all_resolutions = list(resolver.results)
        _append_symbol_usages(
            symbolic_refs,
            all_resolutions,
            final_masters=final_masters,
            target_name=target_name,
            kind="dialogue_create",
        )
        allocations = copy.deepcopy(state["allocations"])
        allocations.append(
            {
                "formId": hex32(topic_raw),
                "rawFormId": topic_raw,
                "objectId": hex24(topic_object_id),
                "origin": target_name,
                "plugin": target_name,
                "signature": DIAL_SIGNATURE,
                "editorId": topic_resolved["editorId"],
                "symbol": clean_symbol,
                "source": "raw",
                "template": None,
            }
        )
        for resp, raw_form_id, object_id in zip(
            response_norms, response_raws, response_object_ids
        ):
            allocations.append(
                {
                    "formId": hex32(raw_form_id),
                    "rawFormId": raw_form_id,
                    "objectId": hex24(object_id),
                    "origin": target_name,
                    "plugin": target_name,
                    "signature": INFO_SIGNATURE,
                    "editorId": resp.get("editorId"),
                    "symbol": resp.get("symbol"),
                    "source": "raw",
                    "template": None,
                }
            )
        topic_report = {
            "signature": DIAL_SIGNATURE,
            "formId": hex32(topic_raw),
            "rawFormId": topic_raw,
            "objectId": hex24(topic_object_id),
            "editorId": topic_resolved["editorId"],
            "symbol": clean_symbol,
            "name": topic_resolved.get("name"),
            "priority": topic_resolved["priority"],
            "topicFlags": topic_resolved["flags"],
            "category": topic_resolved["category"],
            "subtype": topic_resolved["subtype"],
            "subtypeName": topic_resolved["subtypeName"],
            "quest": _ref_info(
                topic_resolved["questResolution"], expected_topic["questRaw"]
            ),
            "branch": _ref_info(
                topic_resolved.get("branchResolution"), expected_topic["branchRaw"]
            ),
            "infoCount": len(response_norms),
            "responseCount": len(response_norms),
            "responses": [item["formId"] for item in response_reports],
        }
        report = {
            "action": "dialogue_create",
            "mode": "create",
            "targetPath": str(target_path),
            "plugin": target_name,
            "topic": topic_report,
            "record": topic_report,
            "signature": DIAL_SIGNATURE,
            "formId": hex32(topic_raw),
            "rawFormId": topic_raw,
            "objectId": hex24(topic_object_id),
            "editorId": topic_resolved["editorId"],
            "symbol": clean_symbol,
            "responses": response_reports,
            "responseCount": len(response_reports),
            "voicePaths": [
                {"formId": item["formId"], "voicePath": item["voicePath"]}
                for item in response_reports
                if item.get("voicePath") is not None
            ],
            "verification": verification,
            "mastersBefore": base_masters,
            "mastersAfter": final_masters,
            "addedMasters": list(final_masters[len(base_masters) :]),
            "formIdAllocations": allocations,
            "symbolicReferences": symbolic_refs,
            "schemaDecoded": True,
            "schemaError": None,
            "schemaWarnings": [item["message"] for item in schema_findings],
            "schemaFindings": schema_findings,
        }
        operations = copy.deepcopy(state["operations"])
        operations.append(
            {
                "op": "dialogue_create",
                "topic": {
                    "signature": DIAL_SIGNATURE,
                    "formId": hex32(topic_raw),
                    "rawFormId": topic_raw,
                    "editorId": topic_resolved["editorId"],
                    "symbol": clean_symbol,
                },
                "responses": [
                    {
                        "signature": INFO_SIGNATURE,
                        "formId": item["formId"],
                        "rawFormId": item["rawFormId"],
                        "editorId": item["editorId"],
                        "symbol": item["symbol"],
                    }
                    for item in response_reports
                ],
                "addedMasters": report["addedMasters"],
            }
        )
        metadata = copy.deepcopy(state["metadata"])
        metadata["dialogueCreate"] = report
        preview_update = None

        def decorate(preview: dict[str, Any], combined: dict[str, Any]) -> None:
            report["validation"] = combined
            preview["dialogueCreate"] = report
            preview["dialogue"] = report
            preview["topic"] = topic_report
            preview["responses"] = response_reports
            preview["verification"] = verification
            preview["validation"] = combined
            original = str(preview.get("summary") or "")
            addition = (
                f" Create DIAL {hex32(topic_raw)} ({topic_resolved['editorId']})"
                + (f" as {clean_symbol}" if clean_symbol else "")
                + f" with {len(response_reports)} INFO response(s)"
                + (
                    f"; added masters {', '.join(report['addedMasters'])}"
                    if report["addedMasters"]
                    else ""
                )
                + " verified with bethkit."
            )
            preview["summary"] = f"{original}{addition}".strip()

        preview_update = decorate
        if state["existingPlan"] is not None:
            result = append_plan_step(
                plan_id,
                target_path=target_path,
                draft_bytes=draft_bytes,
                operations=operations,
                masters=final_masters,
                form_id_allocations=allocations,
                symbolic_references=symbolic_refs,
                metadata=metadata,
                extra_findings=schema_findings,
                preview_update=preview_update,
                home=home,
                workspace=workspace,
                apply=False,
                force=force,
            )
            combined_validation = result.get("validation") or validation_result(
                schema_findings
            )
            report["validation"] = combined_validation
            metadata["dialogueCreate"] = report
            updated = update_plan(
                plan_id,
                preview=result.get("preview"),
                validation=combined_validation,
                metadata=metadata,
                home=home,
            )
            if apply:
                applied = apply_plan(
                    plan_id, home=home, workspace=workspace, force=force
                )
                final = dict(applied)
                final["preview"] = updated.get("preview")
                final["metadata"] = metadata
                final["validation"] = combined_validation
            else:
                final = dict(updated)
        else:
            plan = create_plan(
                target_path,
                draft_bytes=draft_bytes,
                operations=operations,
                masters=final_masters,
                form_id_allocations=allocations,
                symbolic_references=symbolic_refs,
                metadata=metadata,
                home=home,
                workspace=workspace,
            )
            base_findings = list((plan.get("validation") or {}).get("findings") or [])
            combined_validation = validation_result(
                base_findings + list(schema_findings)
            )
            preview = dict(plan.get("preview") or {})
            decorate(preview, combined_validation)
            report["validation"] = combined_validation
            metadata["dialogueCreate"] = report
            updated = update_plan(
                plan["planId"],
                preview=preview,
                validation=combined_validation,
                metadata=metadata,
                home=home,
            )
            if apply:
                applied = apply_plan(
                    plan["planId"], home=home, workspace=workspace, force=force
                )
                final = dict(applied)
                final["preview"] = preview
                final["metadata"] = metadata
                final["validation"] = combined_validation
            else:
                final = dict(updated)

        final.update(
            {
                "action": "dialogue_create",
                "mode": "create",
                "targetPath": str(target_path),
                "plugin": target_name,
                "topic": topic_report,
                "record": topic_report,
                "signature": DIAL_SIGNATURE,
                "formId": hex32(topic_raw),
                "rawFormId": topic_raw,
                "objectId": hex24(topic_object_id),
                "editorId": topic_resolved["editorId"],
                "symbol": clean_symbol,
                "responses": response_reports,
                "responseCount": len(response_reports),
                "voicePaths": report["voicePaths"],
                "verification": verification,
                "mastersBefore": base_masters,
                "mastersAfter": final_masters,
                "addedMasters": report["addedMasters"],
                "formIdAllocations": allocations,
                "symbolicReferences": symbolic_refs,
                "schemaDecoded": True,
                "schemaError": None,
                "schemaWarnings": report["schemaWarnings"],
                "schemaFindings": schema_findings,
                "preview": final.get("preview", updated.get("preview")),
            }
        )
        if final.get("metadata") is None:
            final["metadata"] = metadata
        return final


dialogue_create = create_dialogue


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------


def _resolve_existing_response_ref(
    token: Any,
    *,
    resolver: _DialogueResolver,
    group_records: list[_records.RawRecord],
    topic_raw: int,
    masters: list[str],
    target_name: str,
    field: str,
) -> _records.RawRecord:
    try:
        resolution = resolver.resolve(token, field=field, expected=frozenset({"INFO"}))
    except DialogueAuthoringError as exc:
        if exc.code == "reference_not_found":
            raise _error(
                f"{field} reference {token!r} is not an INFO response in topic {hex32(topic_raw)}.",
                "response_not_found",
                field=field,
                value=token,
                topicFormId=hex32(topic_raw),
            ) from exc
        raise
    raw = _raw_for_masters(resolution, masters, target_name, field=field)
    for record in group_records:
        if int(record.form_id) == raw:
            return record
    # Match by object ID for local records whose raw FormID may use another slot.
    object_id = int(resolution.get("objectId") or 0)
    origin = str(resolution.get("origin") or "")
    for record in group_records:
        rec_origin, rec_object = _records._record_origin(
            record.form_id, masters, target_name
        )
        if rec_object == object_id and rec_origin.casefold() == origin.casefold():
            return record
    raise _error(
        f"{field} reference {token!r} is not an INFO response in topic {hex32(topic_raw)}.",
        "response_not_found",
        field=field,
        value=token,
        topicFormId=hex32(topic_raw),
    )


def _response_identity_from_spec(spec: dict[str, Any]) -> tuple[str, Any] | None:
    canon = {_canon(key): value for key, value in spec.items()}
    for key in ("response", "existing", "ref"):
        if key in canon and canon[key] is not None:
            return ("ref", canon[key])
    if canon.get("new") is True:
        return None
    if "editorid" in canon and canon["editorid"] is not None:
        return ("editor", canon["editorid"])
    if "formid" in canon and canon["formid"] is not None:
        return ("form", canon["formid"])
    return None


def _find_existing_response_by_identity(
    identity: tuple[str, Any],
    *,
    resolver: _DialogueResolver,
    group_records: list[_records.RawRecord],
    topic_raw: int,
    masters: list[str],
    target_name: str,
    field: str,
) -> _records.RawRecord | None:
    kind, value = identity
    if kind == "ref":
        return _resolve_existing_response_ref(
            value,
            resolver=resolver,
            group_records=group_records,
            topic_raw=topic_raw,
            masters=masters,
            target_name=target_name,
            field=field,
        )
    if kind == "editor":
        wanted = str(value).strip().casefold()
        matches = [
            record
            for record in group_records
            if (_records._record_editor_id(record) or "").casefold() == wanted
        ]
        if len(matches) > 1:
            raise _error(
                f"{field} EditorID {value!r} matches more than one INFO response in the topic.",
                "ambiguous_reference",
                field=field,
                editorId=value,
            )
        return matches[0] if matches else None
    if kind == "form":
        try:
            resolution = resolver.resolve(value, field=field, expected=frozenset({"INFO"}))
        except DialogueAuthoringError:
            return None
        raw = _raw_for_masters(resolution, masters, target_name, field=field)
        for record in group_records:
            if int(record.form_id) == raw:
                return record
        return None
    return None


def edit_dialogue(
    target: str | Path,
    topic: Any,
    *,
    name: Any = _UNSET,
    prompt: Any = _UNSET,
    priority: Any = _UNSET,
    flags: Any = _UNSET,
    topic_flags: Any = _UNSET,
    category: Any = _UNSET,
    subtype: Any = _UNSET,
    subtype_name: Any = _UNSET,
    branch: Any = _UNSET,
    quest: Any = _UNSET,
    responses: Any = None,
    order: Any = None,
    remove_responses: Any = None,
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
    """Plan or apply edits to an existing DIAL topic and its INFO responses.

    ``topic`` selects the existing DIAL record by FormID, EditorID, or symbol.
    Topic fields update only when provided. ``responses`` entries update an
    existing response when they identify one with ``response``, ``editor_id``,
    or ``form_id``; otherwise they create a new INFO response appended to the
    topic children group. ``remove_responses`` removes existing responses.
    ``order`` optionally lists every final response in the desired order.
    New responses support the same fields as ``create_dialogue`` responses,
    including symbolic references and VMAD scripts and fragments.
    """
    _validate_common_flags(apply, force, allow_official_master)
    if responses is None:
        responses = []
    if not isinstance(responses, list):
        raise _error(
            "responses must be a list of response objects.",
            "invalid_response",
            field="responses",
        )
    if remove_responses is not None and not isinstance(remove_responses, list):
        raise _error(
            "remove_responses must be a list of response references.",
            "invalid_response",
            field="remove_responses",
        )
    if order is not None and not isinstance(order, list):
        raise _error(
            "order must be a list of response references.",
            "invalid_order",
            field="order",
        )
    if symbol is not None:
        try:
            clean_topic_symbol = _new_records._normalize_symbol(symbol)
        except EditingError as exc:
            raise _error(exc.message, exc.code, **exc.details) from exc
    else:
        clean_topic_symbol = None

    with EDIT_LOCK:
        target_path = _resolve_target(
            target,
            allow_official_master=allow_official_master,
            workspace=workspace,
        )
        target_name = target_path.name
        state = _load_base_state(
            target_path, plan_id=plan_id, home=home, workspace=workspace
        )
        base_bytes = state["baseBytes"]
        base_plugin = _parse_base_plugin(base_bytes, target_name, target_path)
        base_masters = list(base_plugin.masters)
        localized = bool(
            _new_records._plugin_flags(base_plugin) & LOCALIZED_FLAG
        )
        lookup = resolve_form_id or lookup_record

        # Resolve the existing topic before response normalization.
        topic_token = _extract_reference_token(
            topic, field="topic", keys=("topic", "dialogue", "record"), label="Topic"
        )
        base_resolver = _DialogueResolver(
            base_plugin=base_plugin,
            target_name=target_name,
            symbolic_refs=state["symbolicRefs"],
            lookup=lookup,
        )
        topic_resolution = base_resolver.resolve(
            topic_token, field="topic", expected=frozenset({"DIAL"})
        )
        topic_raw_initial = _raw_for_masters(
            topic_resolution, base_masters, target_name, field="topic"
        )
        topic_found = _find_record_with_path(base_plugin, topic_raw_initial, b"DIAL")
        if topic_found is None:
            raise _error(
                f"Topic reference {topic!r} is not present in the target plugin draft.",
                "reference_not_found",
                field="topic",
                value=topic,
                plugin=target_name,
            )
        topic_record_initial, topic_ancestors, topic_parent_children, topic_index = topic_found
        topic_object_id = int(topic_resolution["objectId"])
        topic_origin = str(topic_resolution.get("origin") or target_name)
        if not topic_ancestors or topic_ancestors[0].label != DIAL_GROUP_LABEL:
            raise _error(
                "Existing DIAL topic is not inside the top-level DIAL group.",
                "invalid_dialogue_topic",
                formId=hex32(topic_raw_initial),
            )
        existing_group = _find_topic_children_group(
            topic_parent_children, topic_raw_initial
        )
        existing_group_records = (
            [
                child
                for child in existing_group.children
                if isinstance(child, _records.RawRecord) and child.signature == b"INFO"
            ]
            if existing_group is not None
            else []
        )
        existing_by_raw = {int(record.form_id): record for record in existing_group_records}

        # Normalize topic edits.
        topic_updates: dict[str, Any] = {}
        if name is not _UNSET and prompt is not _UNSET:
            raise _error(
                "Pass either name or prompt for the topic display name, not both.",
                "conflicting_fields",
                field="name",
            )
        display = name if name is not _UNSET else prompt
        if display is not _UNSET:
            payload, text = _encode_localized_text(
                display,
                "topic name",
                localized=localized,
                allow_empty=False,
                code="invalid_topic_name",
            )
            topic_updates["full"] = payload
            topic_updates["name"] = text
        if priority is not _UNSET:
            topic_updates["priority"] = _float32_value(
                priority, "priority", "invalid_priority"
            )
        if flags is not _UNSET and topic_flags is not _UNSET:
            raise _error(
                "Pass either flags or topic_flags, not both.",
                "conflicting_fields",
                field="flags",
            )
        flag_input = flags if flags is not _UNSET else topic_flags
        if flag_input is not _UNSET:
            topic_updates["flags"] = _parse_flags(
                flag_input,
                TOPIC_FLAG_BITS,
                0xFF,
                "topic_flags",
                code="invalid_topic_flags",
                default=0,
            )
        if category is not _UNSET:
            topic_updates["category"] = _parse_category(category)
        if subtype is not _UNSET:
            topic_updates["subtype"] = _int_value(
                subtype, "subtype", 0, 0xFFFF, "invalid_topic_subtype"
            )
        if subtype_name is not _UNSET:
            bytes_value, display_value = _normalize_subtype_name(subtype_name)
            topic_updates["snam"] = bytes_value
            topic_updates["subtypeName"] = display_value
        if quest is not _UNSET:
            topic_updates["questToken"] = _extract_reference_token(
                quest, field="quest", keys=("quest", "questId", "quest_id"), label="Quest"
            )
        if branch is not _UNSET:
            topic_updates["branchToken"] = (
                None
                if _is_null_token(branch)
                else _extract_reference_token(
                    branch,
                    field="branch",
                    keys=("branch", "branchId", "branch_id"),
                    label="Branch",
                )
            )

        # Classify response edit entries.
        response_entries: list[dict[str, Any]] = []
        new_symbols: list[tuple[str, str]] = []
        if clean_topic_symbol:
            new_symbols.append((clean_topic_symbol, "symbol"))
        for index, spec in enumerate(responses):
            if not isinstance(spec, dict):
                raise _error(
                    f"responses[{index}] must be an object.",
                    "invalid_response",
                    field=f"responses[{index}]",
                )
            identity = _response_identity_from_spec(spec)
            existing_record = None
            if identity is not None:
                existing_record = _find_existing_response_by_identity(
                    identity,
                    resolver=base_resolver,
                    group_records=existing_group_records,
                    topic_raw=topic_raw_initial,
                    masters=base_masters,
                    target_name=target_name,
                    field=f"responses[{index}]",
                )
                if existing_record is None and identity[0] == "ref":
                    # _resolve_existing_response_ref already raises; this is defensive.
                    raise _error(
                        f"responses[{index}] response reference was not found in the topic.",
                        "response_not_found",
                        field=f"responses[{index}]",
                    )
            is_existing = existing_record is not None
            norm = _normalize_response_spec(
                spec,
                index=index,
                localized=localized,
                for_edit=is_existing,
            )
            if is_existing:
                if norm.get("remove"):
                    response_entries.append(
                        {
                            "kind": "remove",
                            "record": existing_record,
                            "index": index,
                        }
                    )
                    continue
                if norm.get("editorId") is not None:
                    existing_editor = _records._record_editor_id(existing_record)
                    if existing_editor != norm["editorId"]:
                        raise _error(
                            "editor_id cannot be changed for an existing response.",
                            "invalid_dialogue_edit",
                            field=f"responses[{index}].editor_id",
                        )
                if norm.get("symbol"):
                    new_symbols.append(
                        (norm["symbol"], f"responses[{index}].symbol")
                    )
                response_entries.append(
                    {
                        "kind": "update",
                        "record": existing_record,
                        "norm": norm,
                        "index": index,
                    }
                )
            else:
                if norm.get("remove"):
                    raise _error(
                        f"responses[{index}] marks an unknown response for removal.",
                        "response_not_found",
                        field=f"responses[{index}]",
                    )
                if norm.get("responseToken") is not None:
                    raise _error(
                        f"responses[{index}] response reference was not found in the topic.",
                        "response_not_found",
                        field=f"responses[{index}]",
                    )
                if norm.get("symbol"):
                    new_symbols.append(
                        (norm["symbol"], f"responses[{index}].symbol")
                    )
                response_entries.append(
                    {
                        "kind": "new",
                        "norm": norm,
                        "index": index,
                    }
                )
        removal_entries: list[dict[str, Any]] = []
        for remove_index, token in enumerate(remove_responses or []):
            token_value = _extract_reference_token(
                token,
                field=f"remove_responses[{remove_index}]",
                keys=("response", "existing", "ref"),
                label="Response",
            )
            record = _resolve_existing_response_ref(
                token_value,
                resolver=base_resolver,
                group_records=existing_group_records,
                topic_raw=topic_raw_initial,
                masters=base_masters,
                target_name=target_name,
                field=f"remove_responses[{remove_index}]",
            )
            removal_entries.append({"kind": "remove", "record": record, "index": remove_index})
        _check_duplicate_symbols(state["symbolicRefs"], new_symbols)

        # Build pending symbol entries for new responses and optional topic alias.
        pending_records: list[dict[str, Any]] = []
        if clean_topic_symbol:
            pending_records.append(
                {
                    "symbol": clean_topic_symbol,
                    "signature": DIAL_SIGNATURE,
                    "editorId": _records._record_editor_id(topic_record_initial),
                }
            )
        for entry in response_entries:
            if entry["kind"] == "new" and entry["norm"].get("symbol"):
                pending_records.append(
                    {
                        "symbol": entry["norm"]["symbol"],
                        "signature": INFO_SIGNATURE,
                        "editorId": entry["norm"].get("editorId"),
                    }
                )
            elif entry["kind"] == "update" and entry["norm"].get("symbol"):
                pending_records.append(
                    {
                        "symbol": entry["norm"]["symbol"],
                        "signature": INFO_SIGNATURE,
                        "editorId": _records._record_editor_id(entry["record"]),
                    }
                )
        pending_entries = _pending_symbol_entries(
            target_name=target_name, records=pending_records
        )

        # Pass 1: validate all references and VMAD operations.
        resolver = _DialogueResolver(
            base_plugin=base_plugin,
            target_name=target_name,
            symbolic_refs=state["symbolicRefs"],
            lookup=lookup,
            pending_symbols=pending_entries,
        )
        topic_resolution = resolver.resolve(
            topic_token, field="topic", expected=frozenset({"DIAL"})
        )
        topic_edit_resolved: dict[str, Any] = {}
        if "questToken" in topic_updates:
            topic_edit_resolved["questResolution"] = resolver.resolve(
                topic_updates["questToken"], field="quest", expected=frozenset({"QUST"})
            )
        if "branchToken" in topic_updates:
            topic_edit_resolved["branchResolution"] = _resolve_optional(
                topic_updates["branchToken"],
                resolver,
                field="branch",
                expected=frozenset({"DLBR"}),
            )
        for entry in response_entries:
            if entry["kind"] == "update":
                norm = entry["norm"]
                resolved = _resolve_response_refs(
                    norm, resolver, field_prefix=f"responses[{entry['index']}]"
                )
                entry["resolved"] = resolved
                existing_vmad = None
                for signature, payload in _records._record_subrecords(entry["record"]):
                    if signature == b"VMAD":
                        existing_vmad = payload
                        break
                entry["existingVmad"] = existing_vmad
                ops = _vmad_ops_from_response(
                    resolved, field_prefix=f"responses[{entry['index']}]"
                )
                _validate_vmad_ops(
                    ops,
                    resolver=resolver,
                    existing_vmad=existing_vmad,
                    field_prefix=f"responses[{entry['index']}]",
                )
                entry["vmadOps"] = ops
            elif entry["kind"] == "new":
                resolved = _resolve_response_refs(
                    entry["norm"], resolver, field_prefix=f"responses[{entry['index']}]"
                )
                entry["resolved"] = resolved
                ops = _vmad_ops_from_response(
                    resolved, field_prefix=f"responses[{entry['index']}]"
                )
                _validate_vmad_ops(
                    ops,
                    resolver=resolver,
                    existing_vmad=None,
                    field_prefix=f"responses[{entry['index']}]",
                )
                entry["vmadOps"] = ops
        origins = resolver.external_origins()
        extra_masters = _collect_extra_masters(
            base_masters, target_name, masters, origins
        )
        final_masters = list(base_masters) + extra_masters

        # Assign object IDs for new responses.
        new_entries = [entry for entry in response_entries if entry["kind"] == "new"]
        requests = [entry["norm"].get("formId") for entry in new_entries]
        field_prefixes = [f"responses[{entry['index']}]" for entry in new_entries]
        new_object_ids = _assign_object_ids(
            base_plugin, target_name, requests, field_prefixes=field_prefixes
        )
        assignments: dict[str, int] = {}
        if clean_topic_symbol:
            assignments[clean_topic_symbol] = topic_object_id
        for entry, object_id in zip(new_entries, new_object_ids):
            entry["objectId"] = object_id
            if entry["norm"].get("symbol"):
                assignments[entry["norm"]["symbol"]] = object_id
        for entry in response_entries:
            if entry["kind"] == "update" and entry["norm"].get("symbol"):
                assignments[entry["norm"]["symbol"]] = int(entry["record"].form_id) & 0xFFFFFF
        _update_pending_symbols(
            pending_entries, assignments, final_masters=final_masters
        )

        # Pass 2: final resolution.
        resolver = _DialogueResolver(
            base_plugin=base_plugin,
            target_name=target_name,
            symbolic_refs=state["symbolicRefs"],
            lookup=lookup,
            pending_symbols=pending_entries,
        )
        topic_resolution = resolver.resolve(
            topic_token, field="topic", expected=frozenset({"DIAL"})
        )
        topic_edit_resolved = {}
        if "questToken" in topic_updates:
            topic_edit_resolved["questResolution"] = resolver.resolve(
                topic_updates["questToken"], field="quest", expected=frozenset({"QUST"})
            )
        if "branchToken" in topic_updates:
            topic_edit_resolved["branchResolution"] = _resolve_optional(
                topic_updates["branchToken"],
                resolver,
                field="branch",
                expected=frozenset({"DLBR"}),
            )
        for entry in response_entries:
            if entry["kind"] in ("update", "new"):
                entry["resolved"] = _resolve_response_refs(
                    entry["norm"], resolver, field_prefix=f"responses[{entry['index']}]"
                )
        self_slot = len(final_masters)
        topic_raw_final = _raw_for_masters(
            topic_resolution, final_masters, target_name, field="topic"
        )
        for entry, object_id in zip(new_entries, new_object_ids):
            entry["rawFormId"] = ((self_slot & 0xFF) << 24) | object_id

        # Apply masters and locate the topic/group in the working tree.
        working = _records.parse_plugin_bytes(base_bytes, name=target_name)
        _apply_masters_to_plugin(
            working,
            base_masters=base_masters,
            final_masters=final_masters,
            target_name=target_name,
            base_bytes=base_bytes,
        )
        if final_masters != base_masters:
            _new_records._remap_plan_entries(
                state["allocations"],
                state["symbolicRefs"],
                state["operations"],
                len(base_masters),
                len(final_masters),
            )
        topic_record = _find_record_by_identity(
            working,
            origin=topic_origin,
            object_id=topic_object_id,
            signature=b"DIAL",
            masters=final_masters,
            target_name=target_name,
        )
        if topic_record is None:
            raise _error(
                "Existing DIAL topic could not be located after master remapping.",
                "reference_not_found",
                field="topic",
                formId=hex32(topic_raw_final),
            )
        topic_found_final = _find_record_with_path(working, topic_raw_final, b"DIAL")
        if topic_found_final is None:
            # Topic may be a master override whose raw FormID uses a master slot.
            for record in _records._iter_records(working.children):
                if record is topic_record:
                    break
            raise _error(
                "Existing DIAL topic could not be located in the working tree.",
                "reference_not_found",
                field="topic",
                formId=hex32(topic_raw_final),
            )
        topic_record, topic_ancestors, topic_parent_children, topic_index = topic_found_final
        children_group = _ensure_topic_children_group(
            topic_parent_children, topic_raw_final, dial_index=topic_index
        )
        # Map existing response records to their final raw FormIDs.
        existing_group_records_final = [
            child
            for child in children_group.children
            if isinstance(child, _records.RawRecord) and child.signature == b"INFO"
        ]
        existing_by_object: dict[int, _records.RawRecord] = {}
        for record in existing_group_records_final:
            rec_origin, rec_object = _records._record_origin(
                record.form_id, final_masters, target_name
            )
            if rec_origin.casefold() == topic_origin.casefold() or rec_origin.casefold() == target_name.casefold():
                existing_by_object[rec_object] = record
        # Re-map entry records from initial tree to final tree by object ID.
        for entry in response_entries + removal_entries:
            if "record" not in entry:
                continue
            old_record = entry["record"]
            old_origin, old_object = _records._record_origin(
                old_record.form_id, base_masters, target_name
            )
            final_record = existing_by_object.get(old_object)
            if final_record is None:
                # Fallback: match by editor ID.
                old_editor = _records._record_editor_id(old_record)
                for candidate in existing_group_records_final:
                    if _records._record_editor_id(candidate) == old_editor:
                        final_record = candidate
                        break
            if final_record is None:
                raise _error(
                    "Existing response record could not be located after master remapping.",
                    "response_not_found",
                    formId=hex32(int(old_record.form_id)),
                )
            entry["record"] = final_record

        # Apply topic edits.
        dial_comp = _parse_dial_components(_records._record_subrecords(topic_record))
        if "full" in topic_updates:
            dial_comp["full"] = topic_updates["full"]
        if "priority" in topic_updates:
            dial_comp["pnam"] = struct.pack("<f", float(topic_updates["priority"]))
        if "flags" in topic_updates or "category" in topic_updates or "subtype" in topic_updates:
            old_flags, old_category, old_subtype = 0, 0, 0
            if dial_comp.get("data") and len(dial_comp["data"]) >= 4:
                old_flags, old_category, old_subtype = struct.unpack_from(
                    "<BBH", dial_comp["data"], 0
                )
            dial_comp["data"] = struct.pack(
                "<BBH",
                int(topic_updates.get("flags", old_flags)) & 0xFF,
                int(topic_updates.get("category", old_category)) & 0xFF,
                int(topic_updates.get("subtype", old_subtype)) & 0xFFFF,
            )
        if "snam" in topic_updates:
            dial_comp["snam"] = topic_updates["snam"]
        if "questResolution" in topic_edit_resolved:
            dial_comp["qnam"] = struct.pack(
                "<I",
                _raw_for_masters(
                    topic_edit_resolved["questResolution"],
                    final_masters,
                    target_name,
                    field="quest",
                ),
            )
        if "branchResolution" in topic_edit_resolved:
            dial_comp["bnam"] = (
                struct.pack(
                    "<I",
                    _raw_for_masters(
                        topic_edit_resolved["branchResolution"],
                        final_masters,
                        target_name,
                        field="branch",
                    ),
                )
                if topic_edit_resolved["branchResolution"] is not None
                else None
            )

        # Apply response updates/removals.
        removed_records: list[_records.RawRecord] = []
        updated_reports: list[dict[str, Any]] = []
        expected_responses: dict[int, dict[str, Any]] = {}
        for entry in removal_entries:
            record = entry["record"]
            if record in children_group.children:
                children_group.children.remove(record)
                removed_records.append(record)
        for entry in response_entries:
            if entry["kind"] == "remove":
                record = entry["record"]
                if record in children_group.children:
                    children_group.children.remove(record)
                    removed_records.append(record)
                continue
            if entry["kind"] == "update":
                record = entry["record"]
                resolved = entry["resolved"]
                field_prefix = f"responses[{entry['index']}]"
                comp = _parse_info_components(_records._record_subrecords(record))
                vmad_result = _build_vmad_bytes(
                    entry.get("vmadOps") or [],
                    resolver=resolver,
                    existing_vmad=entry.get("existingVmad"),
                    masters=final_masters,
                    target_name=target_name,
                    record_form_id=int(record.form_id),
                    field_prefix=field_prefix,
                )
                vmad_bytes = (
                    vmad_result["vmadBytes"]
                    if vmad_result is not None
                    else entry.get("existingVmad")
                )
                comp = _apply_response_update(
                    comp,
                    resolved,
                    localized=localized,
                    masters=final_masters,
                    target_name=target_name,
                    vmad_bytes=vmad_bytes if vmad_result is not None else None,
                    field_prefix=field_prefix,
                )
                record.data = _build_record_payload(_rebuild_info_subrecords(comp))
                expected = _expected_from_comp(comp, localized=localized)
                expected_responses[int(record.form_id)] = expected
                report = _response_report(
                    resolved,
                    raw_form_id=int(record.form_id),
                    order_index=0,
                    masters=final_masters,
                    target_name=target_name,
                    vmad_report=(
                        _vmad_report(vmad_result["parsedAfter"])
                        if vmad_result is not None
                        else None
                    ),
                )
                report["updated"] = True
                updated_reports.append(report)
            else:
                resolved = entry["resolved"]
                field_prefix = f"responses[{entry['index']}]"
                raw_form_id = int(entry["rawFormId"])
                vmad_result = _build_vmad_bytes(
                    entry.get("vmadOps") or [],
                    resolver=resolver,
                    existing_vmad=None,
                    masters=final_masters,
                    target_name=target_name,
                    record_form_id=raw_form_id,
                    field_prefix=field_prefix,
                )
                vmad_bytes = vmad_result["vmadBytes"] if vmad_result else None
                comp = _encode_response_components(
                    resolved,
                    localized=localized,
                    masters=final_masters,
                    target_name=target_name,
                    vmad_bytes=vmad_bytes,
                    field_prefix=field_prefix,
                )
                record = _make_record(
                    INFO_SIGNATURE, raw_form_id, _rebuild_info_subrecords(comp)
                )
                children_group.children.append(record)
                expected_responses[raw_form_id] = _expected_response_from_resp(
                    resolved,
                    raw_form_id=raw_form_id,
                    masters=final_masters,
                    target_name=target_name,
                    vmad_bytes=vmad_bytes,
                    localized=localized,
                    field_prefix=field_prefix,
                )
                report = _response_report(
                    resolved,
                    raw_form_id=raw_form_id,
                    order_index=0,
                    masters=final_masters,
                    target_name=target_name,
                    vmad_report=(
                        _vmad_report(vmad_result["parsedAfter"])
                        if vmad_result is not None
                        else None
                    ),
                )
                report["added"] = True
                updated_reports.append(report)

        # Reorder if requested.
        final_info_records = [
            child
            for child in children_group.children
            if isinstance(child, _records.RawRecord) and child.signature == b"INFO"
        ]
        if order is not None:
            ordered_records: list[_records.RawRecord] = []
            seen_raw: set[int] = set()
            for order_index, token in enumerate(order):
                token_value = _extract_reference_token(
                    token,
                    field=f"order[{order_index}]",
                    keys=("response", "existing", "ref"),
                    label="Response",
                )
                resolution = resolver.resolve(
                    token_value,
                    field=f"order[{order_index}]",
                    expected=frozenset({"INFO"}),
                )
                raw = _raw_for_masters(
                    resolution, final_masters, target_name, field=f"order[{order_index}]"
                )
                match = next(
                    (record for record in final_info_records if int(record.form_id) == raw),
                    None,
                )
                if match is None:
                    raise _error(
                        f"order[{order_index}] reference {token!r} is not a response in the topic.",
                        "invalid_order",
                        field=f"order[{order_index}]",
                        value=token,
                    )
                if int(match.form_id) in seen_raw:
                    raise _error(
                        f"order[{order_index}] lists response {token!r} more than once.",
                        "invalid_order",
                        field=f"order[{order_index}]",
                    )
                seen_raw.add(int(match.form_id))
                ordered_records.append(match)
            if len(ordered_records) != len(final_info_records):
                raise _error(
                    "order must list every final response in the topic exactly once.",
                    "invalid_order",
                    field="order",
                    expectedCount=len(final_info_records),
                    actualCount=len(ordered_records),
                )
            non_info = [
                child
                for child in children_group.children
                if not (isinstance(child, _records.RawRecord) and child.signature == b"INFO")
            ]
            children_group.children = ordered_records + non_info
            final_info_records = ordered_records

        # Update DIAL TIFC to match final children count.
        dial_comp["tifc"] = struct.pack("<I", len(final_info_records))
        topic_record.data = _build_record_payload(_rebuild_dial_subrecords(dial_comp))
        _records._set_num_records(working)
        draft_bytes = working.to_bytes()

        # Build expected topic for verification.
        def _dial_payload_value(key: bytes, default: bytes | None = None) -> bytes | None:
            subrecords = _records._record_subrecords(topic_record)
            for signature, payload in subrecords:
                if signature == key:
                    return payload
            return default

        edid_payload = _dial_payload_value(b"EDID") or b""
        editor_text = edid_payload.rstrip(b"\x00").decode("utf-8", "replace")
        pnam_payload = _dial_payload_value(b"PNAM") or struct.pack("<f", 50.0)
        data_payload = _dial_payload_value(b"DATA") or b"\x00\x00\x00\x00"
        snam_payload = _dial_payload_value(b"SNAM") or b"CUST"
        qnam_payload = _dial_payload_value(b"QNAM") or b"\x00\x00\x00\x00"
        bnam_payload = _dial_payload_value(b"BNAM")
        full_payload = _dial_payload_value(b"FULL")
        flags_val, category_val, subtype_val = struct.unpack_from("<BBH", data_payload, 0)
        expected_topic = {
            "editorId": editor_text,
            "namePayload": full_payload,
            "name": (
                full_payload.rstrip(b"\x00").decode("cp1252", "replace")
                if full_payload is not None and not localized
                else None
            ),
            "priority": struct.unpack_from("<f", pnam_payload, 0)[0],
            "branchRaw": (
                struct.unpack_from("<I", bnam_payload, 0)[0]
                if bnam_payload is not None and len(bnam_payload) >= 4
                else None
            ),
            "questRaw": struct.unpack_from("<I", qnam_payload, 0)[0],
            "flags": flags_val,
            "category": category_val,
            "subtype": subtype_val,
            "subtypeNameBytes": snam_payload,
            "infoCount": len(final_info_records),
        }
        expected_order = [int(record.form_id) for record in final_info_records]
        verification, schema_findings = _verify_dialogue_draft(
            draft_bytes,
            target_name=target_name,
            topic_raw=topic_raw_final,
            expected_topic=expected_topic,
            expected_responses=expected_responses,
            expected_order=expected_order,
            localized=localized,
        )

        # Build report and plan metadata.
        symbolic_refs = copy.deepcopy(state["symbolicRefs"])
        new_symbol_entries = _symbol_entries_for_new_records(
            target_name=target_name,
            final_masters=final_masters,
            records=[
                {
                    "symbol": clean_topic_symbol,
                    "objectId": topic_object_id,
                    "signature": DIAL_SIGNATURE,
                    "editorId": editor_text,
                }
            ]
            + [
                {
                    "symbol": entry["norm"].get("symbol"),
                    "objectId": entry["objectId"],
                    "signature": INFO_SIGNATURE,
                    "editorId": entry["norm"].get("editorId"),
                }
                for entry in new_entries
            ]
            + [
                {
                    "symbol": entry["norm"].get("symbol"),
                    "objectId": int(entry["record"].form_id) & 0xFFFFFF,
                    "signature": INFO_SIGNATURE,
                    "editorId": _records._record_editor_id(entry["record"]),
                }
                for entry in response_entries
                if entry["kind"] == "update" and entry["norm"].get("symbol")
            ],
        )
        symbolic_refs.extend(new_symbol_entries)
        _append_symbol_usages(
            symbolic_refs,
            list(resolver.results),
            final_masters=final_masters,
            target_name=target_name,
            kind="dialogue_edit",
        )
        allocations = copy.deepcopy(state["allocations"])
        for entry in new_entries:
            raw_form_id = int(entry["rawFormId"])
            allocations.append(
                {
                    "formId": hex32(raw_form_id),
                    "rawFormId": raw_form_id,
                    "objectId": hex24(entry["objectId"]),
                    "origin": target_name,
                    "plugin": target_name,
                    "signature": INFO_SIGNATURE,
                    "editorId": entry["norm"].get("editorId"),
                    "symbol": entry["norm"].get("symbol"),
                    "source": "raw",
                    "template": None,
                }
            )
        # Build final response reports for every response in order.
        final_reports: list[dict[str, Any]] = []
        for order_index, record in enumerate(final_info_records):
            raw_form_id = int(record.form_id)
            existing_report = next(
                (
                    item
                    for item in updated_reports
                    if item["rawFormId"] == raw_form_id
                ),
                None,
            )
            if existing_report is not None:
                report_item = dict(existing_report)
                report_item["index"] = order_index
                final_reports.append(report_item)
                continue
            subrecords = _records._record_subrecords(record)
            from ..dialogue import parse_dialogue_response_fields

            parsed = parse_dialogue_response_fields(
                [(sig.decode("ascii", "replace"), payload) for sig, payload in subrecords],
                localized=localized,
            )
            vmad_payload = next(
                (payload for sig, payload in subrecords if sig == b"VMAD"), None
            )
            vmad_report = None
            if vmad_payload is not None:
                try:
                    vmad_report = _vmad_report(
                        parse_vmad(vmad_payload, record_type=INFO_SIGNATURE)
                    )
                except VmadError:
                    vmad_report = None
            final_reports.append(
                {
                    "index": order_index,
                    "signature": INFO_SIGNATURE,
                    "formId": hex32(raw_form_id),
                    "rawFormId": raw_form_id,
                    "objectId": hex24(raw_form_id & 0xFFFFFF),
                    "editorId": parsed.get("editorId"),
                    "symbol": None,
                    "text": parsed.get("responseText"),
                    "lines": parsed.get("lines") or [],
                    "speaker": (
                        {"rawFormId": parsed.get("speakerRaw")}
                        if parsed.get("speakerRaw") is not None
                        else None
                    ),
                    "flags": parsed.get("responseFlagsRaw", 0),
                    "resetHours": parsed.get("resetHours", 0),
                    "favor": parsed.get("favorLevelValue"),
                    "prompt": parsed.get("prompt"),
                    "conditions": parsed.get("conditions") or [],
                    "links": [],
                    "topic": None,
                    "previousInfo": None,
                    "responseData": None,
                    "walkAwayTopic": None,
                    "audioOutputOverride": None,
                    "voicePath": None,
                    "vmad": vmad_report,
                    "unchanged": True,
                }
            )
        topic_report = {
            "signature": DIAL_SIGNATURE,
            "formId": hex32(topic_raw_final),
            "rawFormId": topic_raw_final,
            "objectId": hex24(topic_object_id),
            "editorId": editor_text,
            "symbol": clean_topic_symbol,
            "name": expected_topic["name"],
            "priority": expected_topic["priority"],
            "topicFlags": expected_topic["flags"],
            "category": expected_topic["category"],
            "subtype": expected_topic["subtype"],
            "subtypeName": snam_payload.rstrip(b"\x00").decode("ascii", "replace"),
            "questRaw": expected_topic["questRaw"],
            "branchRaw": expected_topic["branchRaw"],
            "infoCount": len(final_info_records),
            "responseCount": len(final_info_records),
            "responses": [item["formId"] for item in final_reports],
        }
        report = {
            "action": "dialogue_edit",
            "mode": "edit",
            "targetPath": str(target_path),
            "plugin": target_name,
            "topic": topic_report,
            "record": topic_report,
            "signature": DIAL_SIGNATURE,
            "formId": hex32(topic_raw_final),
            "rawFormId": topic_raw_final,
            "objectId": hex24(topic_object_id),
            "editorId": editor_text,
            "symbol": clean_topic_symbol,
            "responses": final_reports,
            "responseCount": len(final_reports),
            "addedResponses": [
                item["formId"] for item in final_reports if item.get("added")
            ],
            "updatedResponses": [
                item["formId"] for item in final_reports if item.get("updated")
            ],
            "removedResponses": [
                hex32(int(record.form_id)) for record in removed_records
            ],
            "verification": verification,
            "mastersBefore": base_masters,
            "mastersAfter": final_masters,
            "addedMasters": list(final_masters[len(base_masters) :]),
            "formIdAllocations": allocations,
            "symbolicReferences": symbolic_refs,
            "schemaDecoded": True,
            "schemaError": None,
            "schemaWarnings": [item["message"] for item in schema_findings],
            "schemaFindings": schema_findings,
        }
        operations = copy.deepcopy(state["operations"])
        operations.append(
            {
                "op": "dialogue_edit",
                "topic": {
                    "signature": DIAL_SIGNATURE,
                    "formId": hex32(topic_raw_final),
                    "rawFormId": topic_raw_final,
                    "editorId": editor_text,
                },
                "addedResponses": report["addedResponses"],
                "updatedResponses": report["updatedResponses"],
                "removedResponses": report["removedResponses"],
                "addedMasters": report["addedMasters"],
            }
        )
        metadata = copy.deepcopy(state["metadata"])
        metadata["dialogueEdit"] = report

        def decorate(preview: dict[str, Any], combined: dict[str, Any]) -> None:
            report["validation"] = combined
            preview["dialogueEdit"] = report
            preview["dialogue"] = report
            preview["topic"] = topic_report
            preview["responses"] = final_reports
            preview["verification"] = verification
            preview["validation"] = combined
            original = str(preview.get("summary") or "")
            addition = (
                f" Edit DIAL {hex32(topic_raw_final)} ({editor_text}): "
                f"{len(report['updatedResponses'])} updated, "
                f"{len(report['addedResponses'])} added, "
                f"{len(report['removedResponses'])} removed response(s)"
                + (
                    f"; added masters {', '.join(report['addedMasters'])}"
                    if report["addedMasters"]
                    else ""
                )
                + " verified with bethkit."
            )
            preview["summary"] = f"{original}{addition}".strip()

        if state["existingPlan"] is not None:
            result = append_plan_step(
                plan_id,
                target_path=target_path,
                draft_bytes=draft_bytes,
                operations=operations,
                masters=final_masters,
                form_id_allocations=allocations,
                symbolic_references=symbolic_refs,
                metadata=metadata,
                extra_findings=schema_findings,
                preview_update=decorate,
                home=home,
                workspace=workspace,
                apply=False,
                force=force,
            )
            combined_validation = result.get("validation") or validation_result(
                schema_findings
            )
            report["validation"] = combined_validation
            metadata["dialogueEdit"] = report
            updated = update_plan(
                plan_id,
                preview=result.get("preview"),
                validation=combined_validation,
                metadata=metadata,
                home=home,
            )
            if apply:
                applied = apply_plan(
                    plan_id, home=home, workspace=workspace, force=force
                )
                final = dict(applied)
                final["preview"] = updated.get("preview")
                final["metadata"] = metadata
                final["validation"] = combined_validation
            else:
                final = dict(updated)
        else:
            plan = create_plan(
                target_path,
                draft_bytes=draft_bytes,
                operations=operations,
                masters=final_masters,
                form_id_allocations=allocations,
                symbolic_references=symbolic_refs,
                metadata=metadata,
                home=home,
                workspace=workspace,
            )
            base_findings = list((plan.get("validation") or {}).get("findings") or [])
            combined_validation = validation_result(
                base_findings + list(schema_findings)
            )
            preview = dict(plan.get("preview") or {})
            decorate(preview, combined_validation)
            report["validation"] = combined_validation
            metadata["dialogueEdit"] = report
            updated = update_plan(
                plan["planId"],
                preview=preview,
                validation=combined_validation,
                metadata=metadata,
                home=home,
            )
            if apply:
                applied = apply_plan(
                    plan["planId"], home=home, workspace=workspace, force=force
                )
                final = dict(applied)
                final["preview"] = preview
                final["metadata"] = metadata
                final["validation"] = combined_validation
            else:
                final = dict(updated)

        final.update(
            {
                "action": "dialogue_edit",
                "mode": "edit",
                "targetPath": str(target_path),
                "plugin": target_name,
                "topic": topic_report,
                "record": topic_report,
                "signature": DIAL_SIGNATURE,
                "formId": hex32(topic_raw_final),
                "rawFormId": topic_raw_final,
                "objectId": hex24(topic_object_id),
                "editorId": editor_text,
                "symbol": clean_topic_symbol,
                "responses": final_reports,
                "responseCount": len(final_reports),
                "addedResponses": report["addedResponses"],
                "updatedResponses": report["updatedResponses"],
                "removedResponses": report["removedResponses"],
                "verification": verification,
                "mastersBefore": base_masters,
                "mastersAfter": final_masters,
                "addedMasters": report["addedMasters"],
                "formIdAllocations": allocations,
                "symbolicReferences": symbolic_refs,
                "schemaDecoded": True,
                "schemaError": None,
                "schemaWarnings": report["schemaWarnings"],
                "schemaFindings": schema_findings,
                "preview": final.get("preview", updated.get("preview")),
            }
        )
        if final.get("metadata") is None:
            final["metadata"] = metadata
        return final


dialogue_edit = edit_dialogue


__all__ = [
    "DialogueAuthoringError",
    "create_dialogue",
    "dialogue_create",
    "edit_dialogue",
    "dialogue_edit",
]
