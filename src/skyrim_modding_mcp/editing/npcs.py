"""NPC authoring built on template cloning, schema edits, and reference placement."""

from __future__ import annotations

import copy
import math
import struct
from pathlib import Path
from typing import Any, Callable

from ..ids import hex24, hex32, parse_form_id
from . import new_records as _new_records
from . import records as _records
from .reference_place import (
    CELL_CHILDREN_GROUP_TYPE,
    PERSISTENT_CHILDREN_GROUP_TYPE,
    PERSISTENT_FLAG,
    TEMPORARY_CHILDREN_GROUP_TYPE,
    _find_record_with_path as _ref_find_record_with_path,
    _lookup_info as _ref_lookup_info,
    _normalize_transform as _ref_normalize_transform,
    _snapshot_values as _ref_snapshot_values,
    place_reference as _place_reference,
)
from .errors import EditingError
from .paths import EDIT_LOCK, resolve_target_path
from .plugins import OFFICIAL_MASTERS, PLUGIN_SUFFIXES
from .service import apply_plan, load_pending_plan, update_plan
from .store import load_plan, read_draft

NPC_SIGNATURE = "NPC_"
LOCALIZED_FLAG = 0x00000080
MAX_SUBRECORD_BYTES = _new_records.MAX_SUBRECORD_BYTES

RACE_SIGNATURES = frozenset({"RACE"})
CLASS_SIGNATURES = frozenset({"CLAS"})
OUTFIT_SIGNATURES = frozenset({"OTFT"})
VOICE_SIGNATURES = frozenset({"VTYP"})
FACTION_SIGNATURES = frozenset({"FACT"})
SPELL_SIGNATURES = frozenset({"SPEL"})
PERK_SIGNATURES = frozenset({"PERK"})
PACKAGE_SIGNATURES = frozenset({"PACK"})
KEYWORD_SIGNATURES = frozenset({"KYWD"})
ITEM_SIGNATURES = frozenset(
    {
        "ALCH",
        "AMMO",
        "ARMO",
        "BOOK",
        "INGR",
        "KEYM",
        "LVLI",
        "MISC",
        "SCRL",
        "SLGM",
        "WEAP",
    }
)
CELL_SIGNATURES = frozenset({"CELL"})

# Schema paths for NPC_ fields covered by the embedded bethkit schema.
PATH_RACE = "NPC_/8:Race"
PATH_CLASS = "NPC_/28:Class"
PATH_OUTFIT = "NPC_/43:Default outfit"
PATH_VOICE = "NPC_/6:Voice"
PATH_NAME = "NPC_/29:Name"

AI_SCHEMA_PATHS = {
    "aggression": "NPC_/24:AI Data/payload/0:Aggression",
    "confidence": "NPC_/24:AI Data/payload/1:Confidence",
    "energyLevel": "NPC_/24:AI Data/payload/2:Energy Level",
    "responsibility": "NPC_/24:AI Data/payload/3:Responsibility",
    "mood": "NPC_/24:AI Data/payload/4:Mood",
    "assistance": "NPC_/24:AI Data/payload/5:Assistance",
    "aggroRadiusBehavior": "NPC_/24:AI Data/payload/6:Aggro/0:Aggro Radius Behavior",
    "unused": "NPC_/24:AI Data/payload/6:Aggro/1:Unused",
    "warn": "NPC_/24:AI Data/payload/6:Aggro/2:Warn",
    "warnAttack": "NPC_/24:AI Data/payload/6:Aggro/3:Warn/Attack",
    "attack": "NPC_/24:AI Data/payload/6:Aggro/4:Attack",
}

# offset, struct format, minimum, maximum, schema path
AI_FIELD_SPECS: dict[str, tuple[int, str, int, int, str]] = {
    "aggression": (0, "<B", 0, 3, AI_SCHEMA_PATHS["aggression"]),
    "confidence": (1, "<B", 0, 4, AI_SCHEMA_PATHS["confidence"]),
    "energyLevel": (2, "<B", 0, 100, AI_SCHEMA_PATHS["energyLevel"]),
    "responsibility": (3, "<B", 0, 3, AI_SCHEMA_PATHS["responsibility"]),
    "mood": (4, "<B", 0, 7, AI_SCHEMA_PATHS["mood"]),
    "assistance": (5, "<B", 0, 2, AI_SCHEMA_PATHS["assistance"]),
    "aggroRadiusBehavior": (
        6,
        "<B",
        0,
        3,
        AI_SCHEMA_PATHS["aggroRadiusBehavior"],
    ),
    "unused": (7, "<B", 0, 255, AI_SCHEMA_PATHS["unused"]),
    "warn": (8, "<I", 0, 0xFFFFFFFF, AI_SCHEMA_PATHS["warn"]),
    "warnAttack": (12, "<I", 0, 0xFFFFFFFF, AI_SCHEMA_PATHS["warnAttack"]),
    "attack": (16, "<I", 0, 0xFFFFFFFF, AI_SCHEMA_PATHS["attack"]),
}
AI_ENUM_NAMES = {
    "aggression": {
        "unaggressive": 0,
        "aggressive": 1,
        "veryaggressive": 2,
        "frenzied": 3,
    },
    "confidence": {
        "cowardly": 0,
        "cautious": 1,
        "average": 2,
        "brave": 3,
        "foolhardy": 4,
    },
    "responsibility": {
        "anycrime": 0,
        "violenceagainstenemies": 1,
        "propertycrime": 2,
        "nocrime": 3,
    },
    "mood": {
        "neutral": 0,
        "angry": 1,
        "fearful": 2,
        "happy": 3,
        "sad": 4,
        "surprised": 5,
        "puzzled": 6,
        "disgusted": 7,
    },
    "assistance": {
        "helpsnobody": 0,
        "helpsallies": 1,
        "helpsfriends": 1,
        "helpsfriendsandallies": 2,
    },
    "aggroRadiusBehavior": {
        "false": 0,
        "true": 1,
    },
}

CONFIG_SCHEMA_PATHS = {
    "flags": "NPC_/3:Configuration/payload/0:Flags",
    "magickaOffset": "NPC_/3:Configuration/payload/1:Magicka Offset",
    "staminaOffset": "NPC_/3:Configuration/payload/2:Stamina Offset",
    "level": "NPC_/3:Configuration/payload/3:Level/variants/0:Level",
    "calcMinLevel": "NPC_/3:Configuration/payload/4:Calc min level",
    "calcMaxLevel": "NPC_/3:Configuration/payload/5:Calc max level",
    "speedMultiplier": "NPC_/3:Configuration/payload/6:Speed Multiplier",
    "dispositionBase": "NPC_/3:Configuration/payload/7:Disposition Base (unused)",
    "templateFlags": "NPC_/3:Configuration/payload/8:Template Flags",
    "healthOffset": "NPC_/3:Configuration/payload/9:Health Offset",
    "bleedoutOverride": "NPC_/3:Configuration/payload/10:Bleedout Override",
}
# offset, struct format, minimum, maximum, schema path
CONFIG_FIELD_SPECS: dict[str, tuple[int, str, int, int, str]] = {
    "flags": (0, "<I", 0, 0xFFFFFFFF, CONFIG_SCHEMA_PATHS["flags"]),
    "magickaOffset": (
        4,
        "<h",
        -32768,
        32767,
        CONFIG_SCHEMA_PATHS["magickaOffset"],
    ),
    "staminaOffset": (
        6,
        "<h",
        -32768,
        32767,
        CONFIG_SCHEMA_PATHS["staminaOffset"],
    ),
    "level": (8, "<h", -32768, 32767, CONFIG_SCHEMA_PATHS["level"]),
    "calcMinLevel": (10, "<H", 0, 65535, CONFIG_SCHEMA_PATHS["calcMinLevel"]),
    "calcMaxLevel": (12, "<H", 0, 65535, CONFIG_SCHEMA_PATHS["calcMaxLevel"]),
    "speedMultiplier": (
        14,
        "<H",
        0,
        65535,
        CONFIG_SCHEMA_PATHS["speedMultiplier"],
    ),
    "dispositionBase": (
        16,
        "<h",
        -32768,
        32767,
        CONFIG_SCHEMA_PATHS["dispositionBase"],
    ),
    "templateFlags": (
        18,
        "<H",
        0,
        65535,
        CONFIG_SCHEMA_PATHS["templateFlags"],
    ),
    "healthOffset": (
        20,
        "<h",
        -32768,
        32767,
        CONFIG_SCHEMA_PATHS["healthOffset"],
    ),
    "bleedoutOverride": (
        22,
        "<H",
        0,
        65535,
        CONFIG_SCHEMA_PATHS["bleedoutOverride"],
    ),
}

AI_KEY_ALIASES = {
    "aggression": "aggression",
    "confidence": "confidence",
    "energylevel": "energyLevel",
    "energy": "energyLevel",
    "responsibility": "responsibility",
    "mood": "mood",
    "assistance": "assistance",
    "aggroradiusbehavior": "aggroRadiusBehavior",
    "aggrobehavior": "aggroRadiusBehavior",
    "aggroradius": "aggroRadiusBehavior",
    "radiusbehavior": "aggroRadiusBehavior",
    "behavior": "aggroRadiusBehavior",
    "warn": "warn",
    "warnattack": "warnAttack",
    "warn/attack": "warnAttack",
    "attack": "attack",
    "unused": "unused",
    "aggro": "aggro",
}
CONFIG_KEY_ALIASES = {
    "flags": "flags",
    "magickaoffset": "magickaOffset",
    "magicka": "magickaOffset",
    "staminaoffset": "staminaOffset",
    "stamina": "staminaOffset",
    "level": "level",
    "calcminlevel": "calcMinLevel",
    "minlevel": "calcMinLevel",
    "calcmaxlevel": "calcMaxLevel",
    "maxlevel": "calcMaxLevel",
    "speedmultiplier": "speedMultiplier",
    "speed": "speedMultiplier",
    "dispositionbase": "dispositionBase",
    "disposition": "dispositionBase",
    "templateflags": "templateFlags",
    "healthoffset": "healthOffset",
    "health": "healthOffset",
    "bleedoutoverride": "bleedoutOverride",
    "bleedout": "bleedoutOverride",
}

# Canonical NPC_ subrecord order used to merge template and authored groups.
NPC_SUBRECORD_ORDER = (
    "EDID",
    "VMAD",
    "OBND",
    "ACBS",
    "SNAM",
    "VTCK",
    "RNAM",
    "SPLO",
    "PRKR",
    "COCT",
    "CNTO",
    "COED",
    "AIDT",
    "PKID",
    "KSIZ",
    "KWDA",
    "CNAM",
    "FULL",
    "DATA",
    "DNAM",
    "PNAM",
    "HCLF",
    "NAM5",
    "NAM6",
    "NAM7",
    "NAM8",
    "DOFT",
    "CRIF",
    "FTST",
    "QNAM",
    "NAM9",
    "NAMA",
    "TINI",
    "TINC",
    "TINV",
    "TIAS",
)
NPC_SUBRECORD_RANK = {
    signature: index for index, signature in enumerate(NPC_SUBRECORD_ORDER)
}
UNKNOWN_SUBRECORD_RANK = 10000

GENERAL_REFERENCE_KEYS = (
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
FIELD_REFERENCE_KEYS = {
    "faction": ("faction", "factionId", "faction_id"),
    "item": ("item", "itemId", "item_id"),
    "spell": ("spell", "spellId", "spell_id"),
    "perk": ("perk", "perkId", "perk_id"),
    "package": ("package", "packageId", "package_id"),
    "keyword": ("keyword", "keywordId", "keyword_id"),
    "outfit": ("outfit", "outfitId", "outfit_id"),
    "race": ("race", "raceId", "race_id"),
    "class": ("class", "class_id", "classId"),
    "voice": ("voice", "voiceId", "voice_id"),
    "cell": ("cell", "cellId", "cell_id"),
    "base": ("base", "baseId", "base_id", "npc", "npcId", "npc_id"),
}
PLUGIN_HINT_KEYS = ("plugin", "sourcePlugin", "source_plugin", "source", "pluginName")


class NpcCreateError(EditingError):
    """Structured error for NPC creation and validation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_npc_create",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


def _error(message: str, code: str = "invalid_npc_create", **details: Any) -> NpcCreateError:
    return NpcCreateError(message, code=code, **details)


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


def _normalize_name(name: Any, *, localized: bool) -> tuple[bytes, Any]:
    if localized:
        if isinstance(name, bool) or not isinstance(name, int) or not 0 <= name <= 0xFFFFFFFF:
            raise _error(
                "Localized plugins store the NPC FULL name as a 32-bit string table ID; pass name as an integer string ID.",
                "invalid_npc_name",
                field="name",
                localized=True,
            )
        return struct.pack("<I", name), int(name)
    if not isinstance(name, str) or not name.strip():
        raise _error(
            "name must be a nonempty display name string.",
            "invalid_npc_name",
            field="name",
        )
    if "\x00" in name:
        raise _error(
            "name must not contain NUL characters.",
            "invalid_npc_name",
            field="name",
        )
    payload = name.encode("utf-8") + b"\x00"
    if len(payload) > MAX_SUBRECORD_BYTES:
        raise _error(
            "name is too long for a FULL subrecord.",
            "invalid_npc_name",
            field="name",
        )
    return payload, name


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


def _record_origin(raw_form_id: int, masters: list[str], target_name: str) -> tuple[str, int]:
    return _records._record_origin(raw_form_id, masters, target_name)


def _record_signature(record: _records.RawRecord) -> str:
    return record.signature.decode("ascii", "replace").upper()


def _lookup_info(value: Any, lookup: Callable[[Any], Any] | None) -> dict[str, Any] | None:
    return _ref_lookup_info(value, lookup)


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
    return ((slot & 0xFF) << 24) | (int(result.get("objectId") or 0) & 0xFFFFFF)


class _NpcResolver:
    """Resolve and type-check references for one NPC authoring call."""

    def __init__(
        self,
        *,
        base_plugin: _records.ParsedPlugin,
        target_name: str,
        symbolic_refs: list[Any],
        lookup: Callable[[Any], Any] | None,
    ) -> None:
        self.base_plugin = base_plugin
        self.target_name = target_name
        self.target_key = target_name.casefold()
        self.masters = list(base_plugin.masters)
        self.self_slot = len(self.masters)
        self.symbolic_refs = symbolic_refs
        self.lookup = lookup
        self.local_by_raw: dict[int, dict[str, Any]] = {}
        self.local_self_by_obj: dict[int, list[dict[str, Any]]] = {}
        self.local_by_editor: dict[str, list[dict[str, Any]]] = {}
        for record in _records._iter_records(base_plugin.children):
            raw = int(record.form_id)
            origin, object_id = _record_origin(raw, self.masters, target_name)
            info = {
                "rawFormId": raw,
                "objectId": raw & 0xFFFFFF,
                "origin": origin,
                "signature": _record_signature(record),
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
        if raw is None:
            raise _error(
                f"{field} reference {symbol} does not have a resolved FormID yet.",
                "invalid_reference",
                field=field,
                symbol=symbol,
            )
        origin = str(entry.get("origin") or entry.get("plugin") or self.target_name)
        if origin.casefold() == self.target_key:
            origin = self.target_name
        signature = str(entry.get("signature") or "").upper() or None
        object_id = raw & 0xFFFFFF
        if origin.casefold() == self.target_key:
            matches = self.local_self_by_obj.get(object_id, [])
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

        # Self-slot reference, or a FormID whose high byte does not select a
        # master; resolve it against target-owned records by object ID.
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
            plugin=self.target_name,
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
            return self._resolve_numeric(
                value & 0xFFFFFFFF,
                None,
                field=field,
                expected=expected,
                original=value,
                query_text=None,
            )
        text = value.strip()
        if not text:
            raise _error(f"{field} reference is empty.", "invalid_reference", field=field)
        if text.startswith("$"):
            return self._resolve_symbol(
                text, field=field, expected=expected, original=value
            )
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
            return self._resolve_editor(
                numeric_text,
                explicit_plugin,
                field=field,
                expected=expected,
                original=value,
            )
        return self._resolve_numeric(
            int(parsed) & 0xFFFFFFFF,
            explicit_plugin,
            field=field,
            expected=expected,
            original=value,
            query_text=text,
        )


def _extract_reference(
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
        for key in (*keys, *GENERAL_REFERENCE_KEYS):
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


def _spec_int(
    spec: Any,
    keys: tuple[str, ...],
    default: int,
    *,
    label: str,
    minimum: int,
    maximum: int,
    code: str,
) -> int:
    if not isinstance(spec, dict):
        return default
    value = None
    for key in keys:
        if key in spec and spec[key] is not None:
            value = spec[key]
            break
    if value is None:
        return default
    return _int_value(value, label, minimum, maximum, code)


def _parse_factions(value: Any, resolver: _NpcResolver) -> list[dict[str, Any]] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise _error(
            "factions must be a list of faction references or objects.",
            "invalid_factions",
        )
    parsed: list[dict[str, Any]] = []
    for index, spec in enumerate(value):
        token = _extract_reference(
            spec,
            field="factions",
            keys=FIELD_REFERENCE_KEYS["faction"],
            label=f"Faction {index}",
        )
        resolved = resolver.resolve(
            token, field=f"factions[{index}]", expected=FACTION_SIGNATURES
        )
        rank = _spec_int(
            spec,
            ("rank", "factionRank", "faction_rank"),
            0,
            label=f"Faction {index} rank",
            minimum=-128,
            maximum=127,
            code="invalid_faction_rank",
        )
        parsed.append({"reference": token, "resolution": resolved, "rank": rank})
    return parsed


def _parse_inventory(value: Any, resolver: _NpcResolver) -> list[dict[str, Any]] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise _error(
            "inventory must be a list of item references or objects.",
            "invalid_inventory",
        )
    parsed: list[dict[str, Any]] = []
    for index, spec in enumerate(value):
        token = _extract_reference(
            spec,
            field="inventory",
            keys=FIELD_REFERENCE_KEYS["item"],
            label=f"Item {index}",
        )
        resolved = resolver.resolve(
            token, field=f"inventory[{index}]", expected=ITEM_SIGNATURES
        )
        count = _spec_int(
            spec,
            ("count", "itemCount", "item_count"),
            1,
            label=f"Item {index} count",
            minimum=0,
            maximum=0x7FFFFFFF,
            code="invalid_inventory_count",
        )
        parsed.append({"reference": token, "resolution": resolved, "count": count})
    return parsed


def _parse_reference_list(
    value: Any,
    resolver: _NpcResolver,
    *,
    field: str,
    keys: tuple[str, ...],
    expected: frozenset[str] | set[str],
    code: str,
) -> list[dict[str, Any]] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise _error(
            f"{field} must be a list of references or objects.",
            code,
            field=field,
        )
    parsed: list[dict[str, Any]] = []
    for index, spec in enumerate(value):
        label = f"{field[:-1].title()} {index}" if field.endswith("s") else f"{field} {index}"
        token = _extract_reference(
            spec,
            field=field,
            keys=keys,
            label=label,
        )
        resolved = resolver.resolve(
            token, field=f"{field}[{index}]", expected=expected
        )
        parsed.append({"reference": token, "resolution": resolved})
    return parsed


def _parse_perks(value: Any, resolver: _NpcResolver) -> list[dict[str, Any]] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise _error(
            "perks must be a list of perk references or objects.",
            "invalid_perks",
        )
    parsed: list[dict[str, Any]] = []
    for index, spec in enumerate(value):
        token = _extract_reference(
            spec,
            field="perks",
            keys=FIELD_REFERENCE_KEYS["perk"],
            label=f"Perk {index}",
        )
        resolved = resolver.resolve(
            token, field=f"perks[{index}]", expected=PERK_SIGNATURES
        )
        rank = _spec_int(
            spec,
            ("rank", "perkRank", "perk_rank"),
            1,
            label=f"Perk {index} rank",
            minimum=0,
            maximum=255,
            code="invalid_perk_rank",
        )
        parsed.append({"reference": token, "resolution": resolved, "rank": rank})
    return parsed


def _enum_int(
    value: Any,
    *,
    label: str,
    names: dict[str, int],
    minimum: int,
    maximum: int,
    code: str,
) -> int:
    if isinstance(value, bool):
        raise _error(
            f"{label} must be an integer from {minimum} to {maximum} or a name.",
            code,
            field=label,
        )
    if isinstance(value, int):
        return _int_value(value, label, minimum, maximum, code)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise _error(f"{label} is empty.", code, field=label)
        canonical = _canon(text)
        if canonical in names:
            return names[canonical]
        try:
            number = int(text, 0)
        except ValueError as exc:
            allowed = ", ".join(sorted(names)) if names else "an integer"
            raise _error(
                f"{label} value {value!r} is not valid. Use {allowed}.",
                code,
                field=label,
                value=value,
            ) from exc
        return _int_value(number, label, minimum, maximum, code)
    raise _error(
        f"{label} must be an integer from {minimum} to {maximum} or a name.",
        code,
        field=label,
    )


def _parse_ai_data(value: Any) -> dict[str, int] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _error(
            "ai_data must be an object with AI data field names.",
            "invalid_ai_data",
        )
    result: dict[str, int] = {}
    pending = list(value.items())
    while pending:
        key, item = pending.pop(0)
        canonical_key = AI_KEY_ALIASES.get(_canon(key))
        if canonical_key is None:
            raise _error(
                f"Unknown AI data field {key!r}.",
                "invalid_ai_data",
                field=str(key),
                allowedFields=sorted(AI_FIELD_SPECS),
            )
        if canonical_key == "aggro":
            if not isinstance(item, dict):
                raise _error(
                    "ai_data.aggro must be an object with radius behavior, warn, warn/attack, and attack values.",
                    "invalid_ai_data",
                    field=str(key),
                )
            for nested_key, nested_value in item.items():
                nested_canon = AI_KEY_ALIASES.get(_canon(nested_key))
                if nested_canon is None or nested_canon == "aggro":
                    raise _error(
                        f"Unknown AI data aggro field {nested_key!r}.",
                        "invalid_ai_data",
                        field=str(nested_key),
                        allowedFields=sorted(
                            {"radiusBehavior", "warn", "warnAttack", "attack", "unused"}
                        ),
                    )
                pending.append((nested_key, nested_value))
            continue
        _, _, minimum, maximum, _ = AI_FIELD_SPECS[canonical_key]
        if canonical_key in AI_ENUM_NAMES:
            number = _enum_int(
                item,
                label=f"ai_data.{canonical_key}",
                names=AI_ENUM_NAMES[canonical_key],
                minimum=minimum,
                maximum=maximum,
                code="invalid_ai_data",
            )
        else:
            number = _int_value(
                item,
                f"ai_data.{canonical_key}",
                minimum,
                maximum,
                "invalid_ai_data",
            )
        result[canonical_key] = number
    return result


def _parse_configuration(value: Any) -> dict[str, int] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _error(
            "configuration must be an object with configuration field names.",
            "invalid_configuration",
        )
    result: dict[str, int] = {}
    for key, item in value.items():
        canonical_key = CONFIG_KEY_ALIASES.get(_canon(key))
        if canonical_key is None:
            raise _error(
                f"Unknown configuration field {key!r}.",
                "invalid_configuration",
                field=str(key),
                allowedFields=sorted(CONFIG_FIELD_SPECS),
            )
        _, _, minimum, maximum, _ = CONFIG_FIELD_SPECS[canonical_key]
        result[canonical_key] = _int_value(
            item,
            f"configuration.{canonical_key}",
            minimum,
            maximum,
            "invalid_configuration",
        )
    return result


def _template_payload(
    template_info: dict[str, Any], signature: bytes, *, size: int | None = None
) -> bytes | None:
    for sub_signature, payload in template_info.get("subrecords", []):
        if sub_signature == signature:
            if size is not None and len(payload) != size:
                return None
            return bytes(payload)
    return None


def _apply_ai_expected(
    template_info: dict[str, Any], ai_data: dict[str, int]
) -> bytes:
    base = _template_payload(template_info, b"AIDT", size=20)
    buffer = bytearray(base if base is not None else b"\x00" * 20)
    for key, value in ai_data.items():
        offset, fmt, _, _, _ = AI_FIELD_SPECS[key]
        struct.pack_into(fmt, buffer, offset, value)
    return bytes(buffer)


def _apply_config_expected(
    template_info: dict[str, Any], configuration: dict[str, int]
) -> bytes:
    base = _template_payload(template_info, b"ACBS", size=24)
    buffer = bytearray(base if base is not None else b"\x00" * 24)
    for key, value in configuration.items():
        offset, fmt, _, _, _ = CONFIG_FIELD_SPECS[key]
        struct.pack_into(fmt, buffer, offset, value)
    return bytes(buffer)


def _template_record_flags(template_info: dict[str, Any]) -> int:
    return int(template_info["record"].flags) & ~_records.COMPRESSED_FLAG


def _build_template_editor(
    existing: list[tuple[bytes, bytes]],
    *,
    removed: frozenset[str],
    new_groups: list[tuple[int, list[tuple[str, Any]]]],
) -> list[tuple[str, Any]]:
    kept = [
        (signature.decode("ascii", "replace").upper(), payload)
        for signature, payload in existing
        if signature.decode("ascii", "replace").upper() not in removed
    ]
    ordered_groups = sorted(new_groups, key=lambda item: item[0])
    result: list[tuple[str, Any]] = []
    group_index = 0
    for signature_text, payload in kept:
        item_rank = NPC_SUBRECORD_RANK.get(
            signature_text, UNKNOWN_SUBRECORD_RANK
        )
        while (
            group_index < len(ordered_groups)
            and ordered_groups[group_index][0] < item_rank
        ):
            result.extend(ordered_groups[group_index][1])
            group_index += 1
        result.append((signature_text, payload))
    while group_index < len(ordered_groups):
        result.extend(ordered_groups[group_index][1])
        group_index += 1
    return result


def _formid_patch_payload(raw_hex: bytes, reference: Any) -> dict[str, Any]:
    return {
        "hex": raw_hex.hex(),
        "formIds": [{"offset": 0, "value": reference}],
    }


def _reference_info(
    result: dict[str, Any] | None,
    raw_form_id: int | None,
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if result is None or raw_form_id is None:
        return None
    info: dict[str, Any] = {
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
    if extra:
        info.update(extra)
    return info


def _list_item_info(
    item: dict[str, Any],
    raw_form_id: int,
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    info = _reference_info(item["resolution"], raw_form_id, extra=extra)
    assert info is not None
    return info


def _verify_expected_subrecords(
    subrecords: list[tuple[bytes, bytes]],
    expected: dict[bytes, list[bytes]],
    *,
    target_name: str,
    raw_form_id: int,
    stage: str,
) -> None:
    for signature, payloads in expected.items():
        actual = [
            payload for sub_signature, payload in subrecords if sub_signature == signature
        ]
        if actual != payloads:
            raise _error(
                f"Staged NPC {stage} has unexpected {signature.decode('ascii', 'replace')} subrecords.",
                "draft_verification_failed",
                plugin=target_name,
                formId=hex32(raw_form_id),
                subrecord=signature.decode("ascii", "replace"),
                expectedHex=[payload.hex() for payload in payloads],
                actualHex=[payload.hex() for payload in actual],
            )


def _snapshot_values(snapshot: Any) -> dict[str, Any]:
    return _ref_snapshot_values(snapshot)


def _verify_npc_draft(
    draft: bytes,
    *,
    target_name: str,
    npc_object_id: int,
    expected_editor_id: str | None,
    expected_flags: int,
    expected_editor: bytes | None,
    expected_single: dict[bytes, dict[str, Any]],
    expected_groups: dict[bytes, list[dict[str, Any]]],
    expected_inventory: dict[str, Any] | None,
    expected_perks: dict[str, Any] | None,
    expected_keywords: list[dict[str, Any]] | None,
    expected_ai: tuple[bytes, dict[str, int]] | None,
    expected_config: tuple[bytes, dict[str, int]] | None,
    expected_name: tuple[bytes, Any] | None,
    localized: bool,
    placement: dict[str, Any] | None,
    masters_after: list[str],
) -> tuple[dict[str, Any], int, list[str]]:
    try:
        parsed = _records.parse_plugin_bytes(draft, name=target_name)
    except EditingError as exc:
        raise _error(
            f"Staged NPC draft could not be reopened: {exc.message}",
            "draft_verification_failed",
            plugin=target_name,
        ) from exc
    final_masters = list(parsed.masters)
    if [m.casefold() for m in final_masters] != [m.casefold() for m in masters_after]:
        raise _error(
            "Staged NPC draft has unexpected masters.",
            "draft_verification_failed",
            plugin=target_name,
        )
    self_slot = len(final_masters)
    candidates = [
        record
        for record in _records._iter_records(parsed.children)
        if record.signature == b"NPC_"
        and (record.form_id & 0xFFFFFF) == npc_object_id
        and ((record.form_id >> 24) & 0xFF) == self_slot
    ]
    if len(candidates) != 1:
        raise _error(
            "Staged NPC draft is missing the created NPC_ record.",
            "draft_verification_failed",
            plugin=target_name,
            objectId=hex24(npc_object_id),
        )
    npc_record = candidates[0]
    npc_raw_final = int(npc_record.form_id)
    if int(npc_record.flags) != expected_flags:
        raise _error(
            "Staged NPC has unexpected record flags.",
            "draft_verification_failed",
            formId=hex32(npc_raw_final),
            expectedFlags=expected_flags,
            actualFlags=int(npc_record.flags),
        )

    expected: dict[bytes, list[bytes]] = {}
    for signature, result in expected_single.items():
        raw = _raw_for_masters(result, final_masters, target_name)
        expected[signature] = [struct.pack("<I", raw)]
    if expected_editor is not None:
        expected[b"EDID"] = [expected_editor]
    if expected_name is not None:
        expected[b"FULL"] = [expected_name[0]]
    if expected_ai is not None:
        expected[b"AIDT"] = [expected_ai[0]]
    if expected_config is not None:
        expected[b"ACBS"] = [expected_config[0]]

    faction_items = expected_groups.get(b"SNAM")
    if faction_items is not None:
        expected[b"SNAM"] = [
            struct.pack(
                "<IB3x",
                _raw_for_masters(item["resolution"], final_masters, target_name, field="factions"),
                int(item["rank"]) & 0xFF,
            )
            for item in faction_items
        ]

    if expected_inventory is not None:
        items = expected_inventory["items"]
        expected[b"COCT"] = [struct.pack("<I", len(items))]
        expected[b"CNTO"] = [
            struct.pack(
                "<Ii",
                _raw_for_masters(item["resolution"], final_masters, target_name, field="inventory"),
                int(item["count"]),
            )
            for item in items
        ]
        expected[b"COED"] = []

    spell_items = expected_groups.get(b"SPLO")
    if spell_items is not None:
        expected[b"SPLO"] = [
            struct.pack(
                "<I",
                _raw_for_masters(item["resolution"], final_masters, target_name, field="spells"),
            )
            for item in spell_items
        ]

    if expected_perks is not None:
        items = expected_perks["items"]
        expected[b"PRKR"] = [
            struct.pack(
                "<IB3x",
                _raw_for_masters(item["resolution"], final_masters, target_name, field="perks"),
                int(item["rank"]),
            )
            for item in items
        ]

    package_items = expected_groups.get(b"PKID")
    if package_items is not None:
        expected[b"PKID"] = [
            struct.pack(
                "<I",
                _raw_for_masters(item["resolution"], final_masters, target_name, field="packages"),
            )
            for item in package_items
        ]

    if expected_keywords is not None:
        expected[b"KSIZ"] = (
            [struct.pack("<I", len(expected_keywords))] if expected_keywords else []
        )
        expected[b"KWDA"] = (
            [
                b"".join(
                    struct.pack(
                        "<I",
                        _raw_for_masters(
                            item["resolution"],
                            final_masters,
                            target_name,
                            field="keywords",
                        ),
                    )
                    for item in expected_keywords
                )
            ]
            if expected_keywords
            else []
        )

    tree_subrecords = _records._record_subrecords(npc_record)
    _verify_expected_subrecords(
        tree_subrecords,
        expected,
        target_name=target_name,
        raw_form_id=npc_raw_final,
        stage="raw draft",
    )

    expected_single_raw: dict[str, int] = {}
    for signature, result in expected_single.items():
        expected_single_raw[signature.decode("ascii")] = _raw_for_masters(
            result, final_masters, target_name
        )

    placement_verification: dict[str, Any] | None = None
    import bethkit as bk

    try:
        with bk.Plugin.from_bytes(
            draft, bk.Game.SKYRIM_SE, name=target_name
        ) as plugin:
            if [str(m).casefold() for m in plugin.masters] != [
                m.casefold() for m in final_masters
            ]:
                raise _error(
                    "bethkit reopened the staged NPC with unexpected masters.",
                    "draft_verification_failed",
                    formId=hex32(npc_raw_final),
                )
            reopened = plugin.find_record(npc_raw_final)
            if reopened is None or bytes(reopened.signature) != b"NPC_":
                raise _error(
                    "bethkit could not reopen the created NPC_ record from the draft.",
                    "draft_verification_failed",
                    formId=hex32(npc_raw_final),
                )
            if int(reopened.flags) != expected_flags:
                raise _error(
                    "bethkit reopened the NPC with unexpected record flags.",
                    "draft_verification_failed",
                    formId=hex32(npc_raw_final),
                    expectedFlags=expected_flags,
                    actualFlags=int(reopened.flags),
                )
            reopened_subrecords: list[tuple[bytes, bytes]] = []
            for index in range(int(reopened.subrecord_count())):
                item = reopened.subrecord_at(index)
                reopened_subrecords.append(
                    (bytes(item.signature), bytes(item.raw_bytes))
                )
            _verify_expected_subrecords(
                reopened_subrecords,
                expected,
                target_name=target_name,
                raw_form_id=npc_raw_final,
                stage="bethkit record",
            )

            catalog = bk.SchemaCatalog.embedded()
            package = catalog.package(bk.Game.SKYRIM_SE)
            context = bk.SemanticContext(package)
            try:
                snapshot = context.snapshot(reopened, localized=plugin.is_localized)
                values = _snapshot_values(snapshot)
                validation = context.validate(
                    reopened,
                    localized=plugin.is_localized,
                    xedit_compatible=True,
                )
                if getattr(validation, "has_errors", False):
                    raise _error(
                        "bethkit schema validation reported errors for the created NPC.",
                        "draft_verification_failed",
                        formId=hex32(npc_raw_final),
                        diagnostics=[
                            str(item)
                            for item in getattr(validation, "diagnostics", ())
                        ],
                    )
            finally:
                context.close()
                package.close()
                catalog.close()

            if expected_editor_id is not None:
                if values.get("NPC_/0:Editor ID/payload") != expected_editor_id:
                    raise _error(
                        "bethkit schema decode reported an unexpected NPC Editor ID.",
                        "draft_verification_failed",
                        formId=hex32(npc_raw_final),
                    )
            single_paths = {
                b"RNAM": "NPC_/8:Race/payload",
                b"CNAM": "NPC_/28:Class/payload",
                b"DOFT": "NPC_/43:Default outfit/payload",
                b"VTCK": "NPC_/6:Voice/payload",
            }
            for signature, raw in expected_single_raw.items():
                path = single_paths.get(signature.encode("ascii"))
                if path is not None and values.get(path) != raw:
                    raise _error(
                        "bethkit schema decode reported an unexpected NPC reference.",
                        "draft_verification_failed",
                        formId=hex32(npc_raw_final),
                        subrecord=signature,
                    )
            if expected_name is not None and not localized:
                if values.get("NPC_/29:Name/payload") != expected_name[1]:
                    raise _error(
                        "bethkit schema decode reported an unexpected NPC name.",
                        "draft_verification_failed",
                        formId=hex32(npc_raw_final),
                    )
            if expected_ai is not None:
                for key, expected_value in expected_ai[1].items():
                    path = AI_SCHEMA_PATHS[key]
                    if values.get(path) != expected_value:
                        raise _error(
                            "bethkit schema decode reported an unexpected NPC AI field.",
                            "draft_verification_failed",
                            formId=hex32(npc_raw_final),
                            field=path,
                        )
            if expected_config is not None:
                for key, expected_value in expected_config[1].items():
                    if key == "level":
                        actual = values.get(
                            "NPC_/3:Configuration/payload/3:Level/variants/0:Level"
                        )
                        if actual is None:
                            actual = values.get(
                                "NPC_/3:Configuration/payload/3:Level/variants/1:Level Mult"
                            )
                        path = CONFIG_SCHEMA_PATHS[key]
                    else:
                        path = CONFIG_SCHEMA_PATHS[key]
                        actual = values.get(path)
                    if actual != expected_value:
                        raise _error(
                            "bethkit schema decode reported an unexpected NPC configuration field.",
                            "draft_verification_failed",
                            formId=hex32(npc_raw_final),
                            field=path,
                        )

            if placement is not None:
                placement_verification = _verify_placement_draft(
                    parsed,
                    plugin,
                    placement,
                    target_name=target_name,
                    final_masters=final_masters,
                    npc_raw_final=npc_raw_final,
                )
    except EditingError:
        raise
    except Exception as exc:
        raise _error(
            f"bethkit could not reopen the staged NPC draft: {type(exc).__name__}: {exc}",
            "draft_verification_failed",
            plugin=target_name,
            formId=hex32(npc_raw_final),
        ) from exc

    verification: dict[str, Any] = {
        "reopenedWith": "bethkit",
        "recordFound": True,
        "signatureVerified": True,
        "flagsVerified": True,
        "editorIdVerified": True,
        "fieldsVerified": True,
        "groupsVerified": True,
        "countsVerified": True,
        "schemaDecoded": True,
        "schemaValidated": True,
        "placementVerified": placement is not None,
        "placementRecordFound": placement is not None,
        "groupPlacementVerified": placement is not None,
        "groupHierarchyVerified": placement is not None,
    }
    if placement_verification is not None:
        verification["placement"] = placement_verification
    return verification, npc_raw_final, final_masters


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
    return _ref_find_record_with_path(plugin, raw_form_id, signature)


def _verify_placement_draft(
    parsed: _records.ParsedPlugin,
    bk_plugin: Any,
    placement: dict[str, Any],
    *,
    target_name: str,
    final_masters: list[str],
    npc_raw_final: int,
) -> dict[str, Any]:
    place_result = placement["result"]
    achr_raw = int(place_result.get("rawFormId") or 0)
    cell_raw = _raw_for_masters(
        placement["cellResolution"], final_masters, target_name, field="cell"
    )
    found = _find_record_with_path(parsed, achr_raw, b"ACHR")
    if found is None:
        raise _error(
            "Staged draft is missing the placed ACHR reference record.",
            "draft_verification_failed",
            formId=hex32(achr_raw),
            signature="ACHR",
        )
    record, ancestors, _parent_children, _index = found
    reopened = bk_plugin.find_record(achr_raw)
    if reopened is None or bytes(reopened.signature) != b"ACHR":
        raise _error(
            "bethkit could not reopen the placed ACHR record from the draft.",
            "draft_verification_failed",
            formId=hex32(achr_raw),
            signature="ACHR",
        )
    persistent = bool(placement["persistent"])
    expected_flags = PERSISTENT_FLAG if persistent else 0
    if int(record.flags) != expected_flags:
        raise _error(
            "Placed ACHR record has unexpected flags.",
            "draft_verification_failed",
            formId=hex32(achr_raw),
            expectedFlags=expected_flags,
            actualFlags=int(record.flags),
        )
    cell_found = _find_record_with_path(parsed, cell_raw, b"CELL")
    if cell_found is None:
        raise _error(
            "Staged draft is missing the placement target CELL record.",
            "draft_verification_failed",
            cellFormId=hex32(cell_raw),
        )
    _cell_record, cell_ancestors, _cell_parent, _cell_index = cell_found
    expected_label = struct.pack("<I", cell_raw)
    if len(ancestors) < 2 or ancestors[:-2] != cell_ancestors:
        raise _error(
            "Placed ACHR record is outside the target cell hierarchy.",
            "draft_verification_failed",
            formId=hex32(achr_raw),
            cellFormId=hex32(cell_raw),
        )
    cell_children_group, target_group = ancestors[-2], ancestors[-1]
    if (
        cell_children_group.group_type
        != CELL_CHILDREN_GROUP_TYPE
        or cell_children_group.label != expected_label
    ):
        raise _error(
            "Placed ACHR record is not in the type 6 cell children group.",
            "draft_verification_failed",
            formId=hex32(achr_raw),
            cellFormId=hex32(cell_raw),
        )
    expected_group_type = (
        PERSISTENT_CHILDREN_GROUP_TYPE
        if persistent
        else TEMPORARY_CHILDREN_GROUP_TYPE
    )
    if target_group.group_type != expected_group_type or target_group.label != expected_label:
        raise _error(
            "Placed ACHR record is not in the expected persistent or temporary children group.",
            "draft_verification_failed",
            formId=hex32(achr_raw),
            expectedGroupType=expected_group_type,
            actualGroupType=target_group.group_type,
        )
    expected_data = struct.pack(
        "<6f",
        placement["position"]["x"],
        placement["position"]["y"],
        placement["position"]["z"],
        placement["rotation"]["x"],
        placement["rotation"]["y"],
        placement["rotation"]["z"],
    )
    expected_scale = struct.pack("<f", placement["scale"])
    subrecords = dict(_records._record_subrecords(record))
    if subrecords.get(b"NAME") != struct.pack("<I", npc_raw_final):
        raise _error(
            "Placed ACHR NAME does not hold the created NPC FormID.",
            "draft_verification_failed",
            formId=hex32(achr_raw),
            expectedBase=hex32(npc_raw_final),
        )
    if subrecords.get(b"DATA") != expected_data:
        raise _error(
            "Placed ACHR DATA does not hold the requested transform.",
            "draft_verification_failed",
            formId=hex32(achr_raw),
        )
    if subrecords.get(b"XSCL") != expected_scale:
        raise _error(
            "Placed ACHR XSCL does not hold the requested scale.",
            "draft_verification_failed",
            formId=hex32(achr_raw),
        )
    reopened_subrecords: dict[bytes, bytes] = {}
    for index in range(int(reopened.subrecord_count())):
        item = reopened.subrecord_at(index)
        reopened_subrecords[bytes(item.signature)] = bytes(item.raw_bytes)
    if reopened_subrecords.get(b"NAME") != struct.pack("<I", npc_raw_final):
        raise _error(
            "bethkit reopened the ACHR with an unexpected base object.",
            "draft_verification_failed",
            formId=hex32(achr_raw),
        )
    if reopened_subrecords.get(b"DATA") != expected_data:
        raise _error(
            "bethkit reopened the ACHR with an unexpected transform.",
            "draft_verification_failed",
            formId=hex32(achr_raw),
        )
    if reopened_subrecords.get(b"XSCL") != expected_scale:
        raise _error(
            "bethkit reopened the ACHR with an unexpected scale.",
            "draft_verification_failed",
            formId=hex32(achr_raw),
        )
    return {
        "reopenedWith": "bethkit",
        "recordFound": True,
        "baseVerified": True,
        "positionVerified": True,
        "rotationVerified": True,
        "scaleVerified": True,
        "flagsVerified": True,
        "groupPlacementVerified": True,
        "groupHierarchyVerified": True,
        "placement": place_result.get("verification"),
    }


def _normalize_placement_inputs(
    *,
    placement: Any,
    cell: Any,
    position: Any,
    coordinates: Any,
    rotation: Any,
    scale: Any,
    persistent: Any,
    placement_editor_id: Any,
    placement_symbol: Any,
) -> dict[str, Any] | None:
    values: dict[str, Any] = {}
    if placement is not None:
        if not isinstance(placement, dict):
            raise _error(
                "placement must be an object with cell, position or coordinates, rotation, scale, persistent, editor_id, and symbol.",
                "invalid_placement",
            )
        allowed = {
            "cell",
            "position",
            "coordinates",
            "rotation",
            "scale",
            "persistent",
            "editor_id",
            "placement_editor_id",
            "symbol",
            "placement_symbol",
        }
        unknown = sorted(str(key) for key in placement if key not in allowed)
        if unknown:
            raise _error(
                f"placement has unknown key {unknown[0]!r}.",
                "invalid_placement",
                key=unknown[0],
                allowedKeys=sorted(allowed),
            )
        values.update(placement)
    direct = {
        "cell": cell,
        "position": position,
        "coordinates": coordinates,
        "rotation": rotation,
        "scale": scale,
        "persistent": persistent,
        "placement_editor_id": placement_editor_id,
        "placement_symbol": placement_symbol,
    }
    for key, value in direct.items():
        if value is not None:
            values[key] = value
    if not values:
        return None
    cell_value = values.get("cell")
    if cell_value is None:
        raise _error(
            "Placement requires a cell reference.",
            "invalid_reference",
            field="cell",
        )
    if "position" in values and "coordinates" in values:
        raise _error(
            "Pass either position or coordinates, not both.",
            "invalid_transform",
            field="position",
        )
    position_value = values.get("position")
    coordinates_value = values.get("coordinates")
    if position_value is None and coordinates_value is None:
        raise _error(
            "Reference placement requires position or coordinates.",
            "invalid_transform",
            field="position",
        )
    persistent_value = values.get("persistent", False)
    if not isinstance(persistent_value, bool):
        raise _error(
            "persistent must be true or false.",
            "invalid_persistent",
            field="persistent",
        )
    scale_value = values.get("scale", 1.0)
    try:
        normalized_position, normalized_rotation, normalized_scale, data_bytes = (
            _ref_normalize_transform(
                position=position_value,
                coordinates=coordinates_value,
                rotation=values.get("rotation"),
                scale=scale_value,
            )
        )
    except EditingError as exc:
        raise _error(exc.message, exc.code, **exc.details) from exc
    editor_id = values.get("placement_editor_id", values.get("editor_id"))
    symbol = values.get("placement_symbol", values.get("symbol"))
    clean_editor_id = (
        _new_records._normalize_editor_id(editor_id) if editor_id is not None else None
    )
    clean_symbol = _new_records._normalize_symbol(symbol) if symbol is not None else None
    return {
        "cell": cell_value,
        "position": normalized_position,
        "rotation": normalized_rotation,
        "scale": normalized_scale,
        "data": data_bytes,
        "persistent": persistent_value,
        "editorId": clean_editor_id,
        "symbol": clean_symbol,
    }


def _choose_symbol(
    symbol: str | None, symbolic_refs: list[Any], *, placement_active: bool
) -> str | None:
    clean_symbol = _new_records._normalize_symbol(symbol)
    if clean_symbol is not None or not placement_active:
        return clean_symbol
    existing = {
        str(entry.get("symbol"))
        for entry in symbolic_refs
        if isinstance(entry, dict) and entry.get("symbol")
    }
    candidate = "$npc"
    suffix = 2
    while candidate in existing:
        candidate = f"$npc_{suffix}"
        suffix += 1
    return candidate


def create_npc(
    target: str | Path,
    *,
    template: Any = None,
    template_plugin: str | Path | None = None,
    editor_id: str | None = None,
    name: Any = None,
    form_id: str | int | None = None,
    race: Any = None,
    class_id: Any = None,
    npc_class: Any = None,
    class_: Any = None,
    factions: Any = None,
    outfit: Any = None,
    default_outfit: Any = None,
    inventory: Any = None,
    items: Any = None,
    spells: Any = None,
    perks: Any = None,
    packages: Any = None,
    keywords: Any = None,
    voice: Any = None,
    ai_data: Any = None,
    ai: Any = None,
    configuration: Any = None,
    acbs: Any = None,
    placement: Any = None,
    cell: Any = None,
    position: Any = None,
    coordinates: Any = None,
    rotation: Any = None,
    scale: Any = None,
    persistent: Any = None,
    placement_editor_id: Any = None,
    placement_symbol: Any = None,
    fields: list[dict[str, Any]] | None = None,
    operations: list[dict[str, Any]] | None = None,
    masters: list[str] | None = None,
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
    """Create and stage or apply a new NPC_ record from a template.

    The template record is cloned from the target plugin or template_plugin,
    then race, class, factions, outfit, inventory, spells, perks, packages,
    keywords, AI data, and optional configuration edits are applied. References
    resolve through the target draft, active index lookups, and plan symbols.
    Missing or wrong-type references fail before a plan or target file changes.
    Optional placement appends an ACHR placement step in the same plan, using
    the created NPC as the base object. The default returns a pending preview;
    pass apply=True to apply the plan once after bethkit draft verification.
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
    if template is None:
        raise _error(
            "NPC creation requires a template NPC_ record.",
            "missing_template",
            field="template",
        )
    if editor_id is not None and not isinstance(editor_id, str):
        raise _error("editor_id must be a string.", "invalid_editor_id")
    class_aliases = [
        (label, value)
        for label, value in (
            ("class_id", class_id),
            ("npc_class", npc_class),
            ("class_", class_),
        )
        if value is not None
    ]
    if len(class_aliases) > 1:
        raise _error(
            "Pass only one of class_id, npc_class, or class_.",
            "invalid_reference",
            field="class",
        )
    class_value = class_aliases[0][1] if class_aliases else None
    if outfit is not None and default_outfit is not None:
        raise _error(
            "Pass either outfit or default_outfit, not both.",
            "invalid_reference",
            field="outfit",
        )
    outfit_value = outfit if outfit is not None else default_outfit
    if inventory is not None and items is not None:
        raise _error(
            "Pass either inventory or items, not both.",
            "invalid_inventory",
            field="inventory",
        )
    inventory_value = inventory if inventory is not None else items
    if ai_data is not None and ai is not None:
        raise _error(
            "Pass either ai_data or ai, not both.",
            "invalid_ai_data",
            field="ai_data",
        )
    ai_value = ai_data if ai_data is not None else ai
    if configuration is not None and acbs is not None:
        raise _error(
            "Pass either configuration or acbs, not both.",
            "invalid_configuration",
            field="configuration",
        )
    config_value = configuration if configuration is not None else acbs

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
        localized = bool(
            _new_records._plugin_flags(base_plugin) & LOCALIZED_FLAG
        )
        lookup = resolve_form_id or lookup_record

        template_info = _new_records._load_template(
            template,
            template_plugin,
            target_name=target_name,
            target_path=target_path,
            base_bytes=base_bytes,
            base_plugin=base_plugin,
            workspace=workspace,
            lookup_record=lookup_record or resolve_form_id,
        )
        if template_info["record"].signature != b"NPC_":
            source_signature = template_info["record"].signature.decode(
                "ascii", "replace"
            )
            raise _error(
                f"NPC template {template!r} resolves to {source_signature}, expected NPC_.",
                "invalid_template_signature",
                template=template,
                signature=source_signature,
                expected=[NPC_SIGNATURE],
            )
        template_subs = list(template_info["subrecords"])
        present_signatures = {signature for signature, _payload in template_subs}
        source_localized = bool(
            _new_records._plugin_flags(template_info["sourcePlugin"]) & LOCALIZED_FLAG
        )

        placement_values = _normalize_placement_inputs(
            placement=placement,
            cell=cell,
            position=position,
            coordinates=coordinates,
            rotation=rotation,
            scale=scale,
            persistent=persistent,
            placement_editor_id=placement_editor_id,
            placement_symbol=placement_symbol,
        )
        chosen_symbol = _choose_symbol(
            symbol, symbolic_refs, placement_active=placement_values is not None
        )

        resolver = _NpcResolver(
            base_plugin=base_plugin,
            target_name=target_name,
            symbolic_refs=symbolic_refs,
            lookup=lookup,
        )

        race_token = (
            _extract_reference(
                race,
                field="race",
                keys=FIELD_REFERENCE_KEYS["race"],
                label="Race",
            )
            if race is not None
            else None
        )
        race_res = (
            resolver.resolve(race_token, field="race", expected=RACE_SIGNATURES)
            if race_token is not None
            else None
        )
        class_token = (
            _extract_reference(
                class_value,
                field="class",
                keys=FIELD_REFERENCE_KEYS["class"],
                label="Class",
            )
            if class_value is not None
            else None
        )
        class_res = (
            resolver.resolve(class_token, field="class", expected=CLASS_SIGNATURES)
            if class_token is not None
            else None
        )
        outfit_token = (
            _extract_reference(
                outfit_value,
                field="outfit",
                keys=FIELD_REFERENCE_KEYS["outfit"],
                label="Outfit",
            )
            if outfit_value is not None
            else None
        )
        outfit_res = (
            resolver.resolve(
                outfit_token, field="outfit", expected=OUTFIT_SIGNATURES
            )
            if outfit_token is not None
            else None
        )
        voice_token = (
            _extract_reference(
                voice,
                field="voice",
                keys=FIELD_REFERENCE_KEYS["voice"],
                label="Voice",
            )
            if voice is not None
            else None
        )
        voice_res = (
            resolver.resolve(voice_token, field="voice", expected=VOICE_SIGNATURES)
            if voice_token is not None
            else None
        )
        faction_items = _parse_factions(factions, resolver)
        inventory_items = _parse_inventory(inventory_value, resolver)
        spell_items = _parse_reference_list(
            spells,
            resolver,
            field="spells",
            keys=FIELD_REFERENCE_KEYS["spell"],
            expected=SPELL_SIGNATURES,
            code="invalid_spells",
        )
        perk_items = _parse_perks(perks, resolver)
        package_items = _parse_reference_list(
            packages,
            resolver,
            field="packages",
            keys=FIELD_REFERENCE_KEYS["package"],
            expected=PACKAGE_SIGNATURES,
            code="invalid_packages",
        )
        keyword_items = _parse_reference_list(
            keywords,
            resolver,
            field="keywords",
            keys=FIELD_REFERENCE_KEYS["keyword"],
            expected=KEYWORD_SIGNATURES,
            code="invalid_keywords",
        )
        ai_values = _parse_ai_data(ai_value)
        config_values = _parse_configuration(config_value)
        name_payload: tuple[bytes, Any] | None = None
        if name is not None:
            name_payload = _normalize_name(name, localized=localized)

        cell_resolution: dict[str, Any] | None = None
        if placement_values is not None:
            cell_token = _extract_reference(
                placement_values["cell"],
                field="cell",
                keys=FIELD_REFERENCE_KEYS["cell"],
                label="Cell",
            )
            cell_resolution = resolver.resolve(
                cell_token, field="cell", expected=CELL_SIGNATURES
            )
            try:
                cell_raw_initial = _raw_for_masters(
                    cell_resolution,
                    base_masters,
                    target_name,
                    field="cell",
                )
            except EditingError as exc:
                raise _error(
                    exc.message,
                    exc.code,
                    field="cell",
                    value=placement_values["cell"],
                    **exc.details,
                ) from exc
            cell_found = _find_record_with_path(
                base_plugin, cell_raw_initial, b"CELL"
            )
            if cell_found is None:
                raise _error(
                    f"cell reference {placement_values['cell']!r} was not found in {target_name}.",
                    "reference_not_found",
                    field="cell",
                    value=placement_values["cell"],
                    plugin=target_name,
                )
            cell_resolution["signature"] = "CELL"

        raw_fields: list[dict[str, Any]] = []
        expected_single_res: dict[bytes, dict[str, Any]] = {}
        removed: set[str] = set()
        new_groups: list[tuple[int, list[tuple[str, Any]]]] = []

        def add_scalar_resolution(
            signature_text: str,
            signature_bytes: bytes,
            path: str,
            resolution: dict[str, Any] | None,
            reference_token: Any,
        ) -> None:
            if resolution is None:
                return
            expected_single_res[signature_bytes] = resolution
            if signature_bytes in present_signatures:
                raw_fields.append({"op": "set", "path": path, "value": reference_token})
            else:
                new_groups.append(
                    (
                        NPC_SUBRECORD_RANK[signature_text],
                        [(signature_text, {"formid": reference_token})],
                    )
                )

        add_scalar_resolution("RNAM", b"RNAM", PATH_RACE, race_res, race_token)
        add_scalar_resolution(
            "CNAM", b"CNAM", PATH_CLASS, class_res, class_token
        )
        add_scalar_resolution(
            "DOFT", b"DOFT", PATH_OUTFIT, outfit_res, outfit_token
        )
        add_scalar_resolution(
            "VTCK", b"VTCK", PATH_VOICE, voice_res, voice_token
        )

        if name_payload is not None:
            removed.add("FULL")
            new_groups.append(
                (NPC_SUBRECORD_RANK["FULL"], [("FULL", name_payload[0])])
            )
        elif source_localized != localized:
            # FULL changes between a localized string table ID and raw text.
            # Drop a mismatched template name unless the caller supplies one.
            removed.add("FULL")

        if faction_items is not None:
            removed.add("SNAM")
            payloads = [
                (
                    "SNAM",
                    _formid_patch_payload(
                        struct.pack("<IB3x", 0, int(item["rank"]) & 0xFF),
                        item["reference"],
                    ),
                )
                for item in faction_items
            ]
            if payloads:
                new_groups.append((NPC_SUBRECORD_RANK["SNAM"], payloads))

        if inventory_items is not None:
            removed.update({"COCT", "CNTO", "COED"})
            payloads: list[tuple[str, Any]] = [
                ("COCT", struct.pack("<I", len(inventory_items)))
            ]
            for item in inventory_items:
                payloads.append(
                    (
                        "CNTO",
                        _formid_patch_payload(
                            struct.pack("<Ii", 0, int(item["count"])),
                            item["reference"],
                        ),
                    )
                )
            new_groups.append((NPC_SUBRECORD_RANK["COCT"], payloads))

        if spell_items is not None:
            removed.add("SPLO")
            payloads = [("SPLO", {"formid": item["reference"]}) for item in spell_items]
            if payloads:
                new_groups.append((NPC_SUBRECORD_RANK["SPLO"], payloads))

        if perk_items is not None:
            removed.add("PRKR")
            payloads = [
                (
                    "PRKR",
                    _formid_patch_payload(
                        struct.pack("<IB3x", 0, int(item["rank"])),
                        item["reference"],
                    ),
                )
                for item in perk_items
            ]
            if payloads:
                new_groups.append((NPC_SUBRECORD_RANK["PRKR"], payloads))

        if package_items is not None:
            removed.add("PKID")
            payloads = [
                ("PKID", {"formid": item["reference"]})
                for item in package_items
            ]
            if payloads:
                new_groups.append((NPC_SUBRECORD_RANK["PKID"], payloads))

        if keyword_items is not None:
            removed.update({"KSIZ", "KWDA"})
            if keyword_items:
                payloads = [
                    ("KSIZ", struct.pack("<I", len(keyword_items)))
                ]
                payloads.append(
                    (
                        "KWDA",
                        {
                            "hex": (b"\x00\x00\x00\x00" * len(keyword_items)).hex(),
                            "formIds": [
                                {"offset": index * 4, "value": item["reference"]}
                                for index, item in enumerate(keyword_items)
                            ],
                        },
                    )
                )
                new_groups.append((NPC_SUBRECORD_RANK["KSIZ"], payloads))

        expected_ai: tuple[bytes, dict[str, int]] | None = None
        if ai_values is not None:
            expected_ai_payload = _apply_ai_expected(template_info, ai_values)
            expected_ai = (expected_ai_payload, ai_values)
            if b"AIDT" in present_signatures:
                for key, value in ai_values.items():
                    raw_fields.append(
                        {
                            "op": "set",
                            "path": AI_SCHEMA_PATHS[key],
                            "value": value,
                        }
                    )
            else:
                new_groups.append(
                    (NPC_SUBRECORD_RANK["AIDT"], [("AIDT", expected_ai_payload)])
                )

        expected_config: tuple[bytes, dict[str, int]] | None = None
        if config_values is not None:
            expected_config_payload = _apply_config_expected(
                template_info, config_values
            )
            expected_config = (expected_config_payload, config_values)
            removed.add("ACBS")
            new_groups.append(
                (NPC_SUBRECORD_RANK["ACBS"], [("ACBS", expected_config_payload)])
            )

        extra_master_names: list[str] = []
        if masters is not None:
            if not isinstance(masters, (list, tuple)):
                raise _error(
                    "masters must be a list of master plugin names.",
                    "invalid_masters",
                )
            for index, master in enumerate(masters):
                if not isinstance(master, str) or not master.strip() or "\x00" in master:
                    raise _error(
                        f"Master name at index {index} is not a valid plugin file name.",
                        "invalid_masters",
                    )
                clean_master = master.strip()
                if clean_master.casefold() == target_name.casefold():
                    raise _error(
                        f"Plugin cannot list itself as a master: {clean_master}",
                        "invalid_masters",
                        master=clean_master,
                    )
                if _records._master_index(base_masters, clean_master) is None and all(
                    item.casefold() != clean_master.casefold()
                    for item in extra_master_names
                ):
                    extra_master_names.append(clean_master)

        removed_frozen = frozenset(removed)
        new_groups_frozen = list(new_groups)

        def template_builder(
            existing: list[tuple[bytes, bytes]],
            *,
            _removed: frozenset[str] = removed_frozen,
            _groups: list[tuple[int, list[tuple[str, Any]]]] = new_groups_frozen,
        ) -> list[tuple[str, Any]]:
            return _build_template_editor(
                existing,
                removed=_removed,
                new_groups=_groups,
            )

        all_fields = list(raw_fields)
        if fields is not None:
            all_fields.extend(fields)
        if operations is not None:
            all_fields.extend(operations)

        create_result = _new_records.create_record(
            target_path,
            signature=NPC_SIGNATURE,
            editor_id=editor_id,
            form_id=form_id,
            template=template,
            template_plugin=template_plugin,
            fields=all_fields if all_fields else None,
            flags=None,
            form_version=None,
            symbol=chosen_symbol,
            masters=extra_master_names if extra_master_names else None,
            plan_id=plan_id,
            apply=False,
            force=force,
            allow_official_master=allow_official_master,
            home=home,
            workspace=workspace,
            resolve_form_id=resolve_form_id,
            lookup_record=lookup_record,
            _template_specs_builder=template_builder,
        )
        raw_form_id = int(create_result.get("rawFormId") or 0)
        npc_object_id = raw_form_id & 0xFFFFFF
        stored_plan_id = create_result.get("planId")
        if not stored_plan_id:
            raise _error(
                "NPC creation did not produce a pending plan.",
                "npc_create_failed",
            )

        placement_result: dict[str, Any] | None = None
        placement_spec: dict[str, Any] | None = None
        if placement_values is not None:
            assert cell_resolution is not None
            cell_origin = str(cell_resolution.get("origin") or target_name)
            if cell_origin.casefold() == target_name.casefold():
                cell_origin = target_name
            cell_reference = f"{cell_origin}:0x{int(cell_resolution['objectId']):06X}"
            base_reference: Any = chosen_symbol
            if base_reference is None:
                base_reference = f"{target_name}:0x{npc_object_id:06X}"
            placement_kwargs: dict[str, Any] = {
                "base": base_reference,
                "cell": cell_reference,
                "position": None,
                "coordinates": None,
                "rotation": placement_values["rotation"],
                "scale": placement_values["scale"],
                "persistent": placement_values["persistent"],
                "editor_id": placement_values["editorId"],
                "symbol": placement_values["symbol"],
                "plan_id": stored_plan_id,
                "apply": False,
                "force": force,
                "allow_official_master": allow_official_master,
                "home": home,
                "workspace": workspace,
                "resolve_form_id": resolve_form_id,
                "lookup_record": lookup_record,
            }
            if placement is not None and isinstance(placement, dict) and "coordinates" in placement and "position" not in placement:
                placement_kwargs["coordinates"] = placement_values["position"]
            else:
                placement_kwargs["position"] = placement_values["position"]
            try:
                placement_result = _place_reference(
                    target_path, **placement_kwargs
                )
            except EditingError as exc:
                raise _error(exc.message, exc.code, **exc.details) from exc
            placement_spec = {
                "cellResolution": cell_resolution,
                "persistent": placement_values["persistent"],
                "position": placement_values["position"],
                "rotation": placement_values["rotation"],
                "scale": placement_values["scale"],
                "result": placement_result,
            }

        plan = load_plan(stored_plan_id, home=home)
        draft = read_draft(plan)
        masters_after = list(plan.get("masters") or [])
        expected_editor_text = create_result.get("editorId")
        expected_editor = (
            expected_editor_text.encode("utf-8") + b"\x00"
            if isinstance(expected_editor_text, str)
            else None
        )
        expected_flags = _template_record_flags(template_info)
        if isinstance(create_result.get("record"), dict):
            expected_flags = int(create_result["record"].get("flags") or 0)
        expected_groups: dict[bytes, list[dict[str, Any]]] = {}
        if faction_items is not None:
            expected_groups[b"SNAM"] = faction_items
        if spell_items is not None:
            expected_groups[b"SPLO"] = spell_items
        if package_items is not None:
            expected_groups[b"PKID"] = package_items
        verification, npc_raw_final, final_masters = _verify_npc_draft(
            draft,
            target_name=target_name,
            npc_object_id=npc_object_id,
            expected_editor_id=expected_editor_text,
            expected_flags=expected_flags,
            expected_editor=expected_editor,
            expected_single=expected_single_res,
            expected_groups=expected_groups,
            expected_inventory=(
                {"items": inventory_items} if inventory_items is not None else None
            ),
            expected_perks=(
                {"items": perk_items} if perk_items is not None else None
            ),
            expected_keywords=keyword_items,
            expected_ai=expected_ai,
            expected_config=expected_config,
            expected_name=name_payload,
            localized=localized,
            placement=placement_spec,
            masters_after=masters_after,
        )

        def resolved_for_report(result: dict[str, Any] | None) -> int | None:
            if result is None:
                return None
            return _raw_for_masters(result, final_masters, target_name)

        race_info = _reference_info(race_res, resolved_for_report(race_res))
        class_info = _reference_info(class_res, resolved_for_report(class_res))
        outfit_info = _reference_info(outfit_res, resolved_for_report(outfit_res))
        voice_info = _reference_info(voice_res, resolved_for_report(voice_res))
        faction_report = [
            _list_item_info(
                item,
                _raw_for_masters(
                    item["resolution"], final_masters, target_name, field="factions"
                ),
                extra={"rank": int(item["rank"])},
            )
            for item in (faction_items or [])
        ]
        inventory_report = [
            _list_item_info(
                item,
                _raw_for_masters(
                    item["resolution"], final_masters, target_name, field="inventory"
                ),
                extra={"count": int(item["count"])},
            )
            for item in (inventory_items or [])
        ]
        spell_report = [
            _list_item_info(
                item,
                _raw_for_masters(
                    item["resolution"], final_masters, target_name, field="spells"
                ),
            )
            for item in (spell_items or [])
        ]
        perk_report = [
            _list_item_info(
                item,
                _raw_for_masters(
                    item["resolution"], final_masters, target_name, field="perks"
                ),
                extra={"rank": int(item["rank"])},
            )
            for item in (perk_items or [])
        ]
        package_report = [
            _list_item_info(
                item,
                _raw_for_masters(
                    item["resolution"], final_masters, target_name, field="packages"
                ),
            )
            for item in (package_items or [])
        ]
        keyword_report = [
            _list_item_info(
                item,
                _raw_for_masters(
                    item["resolution"], final_masters, target_name, field="keywords"
                ),
            )
            for item in (keyword_items or [])
        ]
        placement_report: dict[str, Any] | None = None
        if placement_result is not None and placement_spec is not None:
            assert cell_resolution is not None
            achr_raw = int(placement_result.get("rawFormId") or 0)
            placement_report = {
                "formId": placement_result.get("formId") or hex32(achr_raw),
                "rawFormId": achr_raw,
                "signature": "ACHR",
                "base": _reference_info(
                    {
                        "source": "symbol" if chosen_symbol is not None else "formid",
                        "symbol": chosen_symbol,
                        "origin": target_name,
                        "objectId": npc_object_id,
                        "signature": NPC_SIGNATURE,
                        "editorId": expected_editor_text,
                        "resolved": True,
                    },
                    npc_raw_final,
                    extra={"recordSignature": "ACHR"},
                ),
                "cell": _reference_info(
                    cell_resolution,
                    _raw_for_masters(
                        cell_resolution, final_masters, target_name, field="cell"
                    ),
                    extra={
                        "interior": (placement_result.get("cell") or {}).get(
                            "interior"
                        ),
                        "grid": (placement_result.get("cell") or {}).get("grid"),
                    },
                ),
                "position": dict(placement_spec["position"]),
                "coordinates": dict(placement_spec["position"]),
                "rotation": dict(placement_spec["rotation"]),
                "scale": placement_spec["scale"],
                "persistent": placement_spec["persistent"],
                "flags": placement_result.get("flags"),
                "editorId": placement_result.get("editorId"),
                "symbol": placement_result.get("symbol"),
                "groupStructure": placement_result.get("groupStructure"),
                "referenceGroup": placement_result.get("referenceGroup"),
                "verification": placement_result.get("verification"),
            }

        schema_decoded = create_result.get("schemaDecoded")
        schema_error = create_result.get("schemaError")
        inner_record_create = create_result.get("recordCreate")
        if isinstance(inner_record_create, dict):
            if schema_decoded is None:
                schema_decoded = inner_record_create.get("schemaDecoded")
            if schema_error is None:
                schema_error = inner_record_create.get("schemaError")
        schema_warnings = list(create_result.get("schemaWarnings") or [])
        schema_findings = list(create_result.get("schemaFindings") or [])
        if not schema_warnings and isinstance(inner_record_create, dict):
            schema_warnings = list(inner_record_create.get("schemaWarnings") or [])
        if not schema_findings and isinstance(inner_record_create, dict):
            schema_findings = list(inner_record_create.get("schemaFindings") or [])
        added_masters = list(final_masters[len(base_masters):])
        report = {
            "action": "npc_create",
            "mode": "template",
            "targetPath": str(target_path),
            "plugin": target_name,
            "record": {
                "signature": NPC_SIGNATURE,
                "formId": hex32(npc_raw_final),
                "rawFormId": npc_raw_final,
                "objectId": hex24(npc_object_id),
                "editorId": expected_editor_text,
                "flags": expected_flags,
                "symbol": chosen_symbol,
                "source": "template",
                "template": create_result.get("template"),
            },
            "signature": NPC_SIGNATURE,
            "formId": hex32(npc_raw_final),
            "rawFormId": npc_raw_final,
            "objectId": hex24(npc_object_id),
            "editorId": expected_editor_text,
            "symbol": chosen_symbol,
            "source": "template",
            "template": create_result.get("template"),
            "race": race_info,
            "class": class_info,
            "outfit": outfit_info,
            "voice": voice_info,
            "factions": faction_report,
            "inventory": inventory_report,
            "inventoryCount": len(inventory_report),
            "items": inventory_report,
            "spells": spell_report,
            "perks": perk_report,
            "packages": package_report,
            "keywords": keyword_report,
            "aiData": dict(ai_values) if ai_values is not None else None,
            "configuration": dict(config_values)
            if config_values is not None
            else None,
            "name": name_payload[1] if name_payload is not None else None,
            "counts": {
                "factions": (
                    len(faction_report) if faction_items is not None else None
                ),
                "inventory": (
                    len(inventory_report)
                    if inventory_items is not None
                    else None
                ),
                "spells": (
                    len(spell_report) if spell_items is not None else None
                ),
                "perks": len(perk_report) if perk_items is not None else None,
                "packages": (
                    len(package_report) if package_items is not None else None
                ),
                "keywords": (
                    len(keyword_report) if keyword_items is not None else None
                ),
            },
            "groups": {
                "edited": {
                    "race": race_res is not None,
                    "class": class_res is not None,
                    "outfit": outfit_res is not None,
                    "voice": voice_res is not None,
                    "name": name_payload is not None,
                    "factions": faction_items is not None,
                    "inventory": inventory_items is not None,
                    "spells": spell_items is not None,
                    "perks": perk_items is not None,
                    "packages": package_items is not None,
                    "keywords": keyword_items is not None,
                    "aiData": ai_values is not None,
                    "configuration": config_values is not None,
                }
            },
            "placement": placement_report,
            "verification": verification,
            "mastersBefore": create_result.get("mastersBefore"),
            "mastersAfter": final_masters,
            "addedMasters": added_masters,
            "remappedSelfRecords": (
                placement_result.get("remappedSelfRecords")
                if placement_result is not None
                else create_result.get("remappedSelfRecords")
            ),
            "formIdAllocations": plan.get("formIdAllocations"),
            "symbolicReferences": plan.get("symbolicReferences"),
            "schemaDecoded": schema_decoded,
            "schemaError": schema_error,
            "schemaWarnings": schema_warnings,
            "schemaFindings": schema_findings,
        }

        preview = dict(plan.get("preview") or {})
        preview["npcCreate"] = report
        preview["npc"] = report
        if placement_report is not None:
            preview["referencePlace"] = placement_report
            preview["groupStructure"] = placement_report.get("groupStructure")
        preview["validation"] = plan.get("validation")
        existing_summary = str(preview.get("summary") or "")
        edited_labels = [
            label
            for label, edited in (
                ("race", race_res is not None),
                ("class", class_res is not None),
                ("factions", faction_items is not None),
                ("outfit", outfit_res is not None),
                ("inventory", inventory_items is not None),
                ("spells", spell_items is not None),
                ("perks", perk_items is not None),
                ("ai", ai_values is not None),
            )
            if edited
        ]
        addition = (
            f" NPC {NPC_SIGNATURE} {hex32(npc_raw_final)}"
            + (f" ({expected_editor_text})" if expected_editor_text else "")
            + " verified with bethkit"
            + (f"; edited groups: {', '.join(edited_labels)}" if edited_labels else "")
            + "."
        )
        preview["summary"] = f"{existing_summary}{addition}".strip()
        metadata = dict(plan.get("metadata") or {})
        metadata["npcCreate"] = report
        updated = update_plan(
            stored_plan_id,
            preview=preview,
            metadata=metadata,
            home=home,
        )

        if apply:
            try:
                applied = apply_plan(
                    stored_plan_id,
                    home=home,
                    workspace=workspace,
                    force=force,
                )
            except EditingError as exc:
                raise _error(exc.message, exc.code, **exc.details) from exc
            final = dict(applied)
            final["preview"] = preview
            final["metadata"] = metadata
            final["validation"] = (
                final.get("validation") or updated.get("validation")
            )
        else:
            final = dict(updated)
        final.update(
            {
                "action": "npc_create",
                "mode": "template",
                "targetPath": str(target_path),
                "plugin": target_name,
                "record": report["record"],
                "npc": report,
                "npcCreate": report,
                "signature": NPC_SIGNATURE,
                "formId": hex32(npc_raw_final),
                "rawFormId": npc_raw_final,
                "objectId": hex24(npc_object_id),
                "editorId": expected_editor_text,
                "symbol": chosen_symbol,
                "source": "template",
                "template": create_result.get("template"),
                "race": race_info,
                "class": class_info,
                "outfit": outfit_info,
                "voice": voice_info,
                "factions": faction_report,
                "inventory": inventory_report,
                "inventoryCount": len(inventory_report),
                "items": inventory_report,
                "spells": spell_report,
                "perks": perk_report,
                "packages": package_report,
                "keywords": keyword_report,
                "aiData": report["aiData"],
                "configuration": report["configuration"],
                "name": report["name"],
                "counts": report["counts"],
                "placement": placement_report,
                "verification": verification,
                "mastersBefore": report["mastersBefore"],
                "mastersAfter": final_masters,
                "addedMasters": added_masters,
                "remappedSelfRecords": report["remappedSelfRecords"],
                "formIdAllocations": final.get(
                    "formIdAllocations", create_result.get("formIdAllocations")
                ),
                "symbolicReferences": final.get(
                    "symbolicReferences",
                    create_result.get("symbolicReferences"),
                ),
                "fieldOperations": create_result.get("fieldOperations"),
                "schemaDecoded": report["schemaDecoded"],
                "schemaError": report["schemaError"],
                "schemaWarnings": report["schemaWarnings"],
                "schemaFindings": report["schemaFindings"],
                "preview": preview,
            }
        )
        if placement_result is not None:
            final["referencePlace"] = placement_result.get("referencePlace")
            final["reference"] = placement_result.get("reference")
            final["groupStructure"] = placement_result.get("groupStructure")
            final["referenceGroup"] = placement_result.get("referenceGroup")
            if final.get("metadata") is None:
                final["metadata"] = metadata
        if final.get("metadata") is None:
            final["metadata"] = metadata
        return final


npc_create = create_npc


__all__ = [
    "NpcCreateError",
    "create_npc",
    "npc_create",
]
