"""Container and leveled list authoring built on the editing core."""

from __future__ import annotations

import copy
import math
import re
import struct
from pathlib import Path
from typing import Any, Callable

from ..ids import hex24, hex32, parse_form_id, plugin_key
from . import field_edit as _field_edit
from . import new_records as _new_records
from . import records as _records
from .errors import EditingError
from .paths import resolve_target_path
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

CONTAINER_SIGNATURE = "CONT"
LEVELED_SIGNATURES = {
    "LVLI": "leveled_item",
    "LVLN": "leveled_npc",
    "LVSP": "leveled_spell",
}
LEVELED_KIND_ALIASES = {
    "LVLI": "LVLI",
    "LEVELEDITEM": "LVLI",
    "LEVELED_ITEM": "LVLI",
    "LEVELEDITEM": "LVLI",
    "ITEM": "LVLI",
    "LVLN": "LVLN",
    "LEVELEDNPC": "LVLN",
    "LEVELED_NPC": "LVLN",
    "NPC": "LVLN",
    "LVSP": "LVSP",
    "LEVELEDSPELL": "LVSP",
    "LEVELED_SPELL": "LVSP",
    "SPELL": "LVSP",
}
MAX_SUBRECORD_BYTES = _new_records.MAX_SUBRECORD_BYTES
COMPRESSED_FLAG = _records.COMPRESSED_FLAG
DEFAULT_FORM_VERSION = _new_records.DEFAULT_FORM_VERSION

_OBND_ZERO = b"\x00" * 12

_CONTAINER_FLAG_DEFS = [
    (
        0x01,
        "Allow Sounds When Animation",
        ("allow_sounds_when_animation", "allow_sounds", "sounds"),
    ),
    (0x02, "Respawns", ("respawns", "respawn")),
    (0x04, "Show Owner", ("show_owner", "showowner")),
]

_LVLI_FLAG_DEFS = [
    (
        0x01,
        "Calculate from all levels <= player's level",
        (
            "calculate_from_all_levels",
            "calculate_from_all_levels_player_s_level",
            "calculate_from_all_levels_players_level",
            "all_levels",
        ),
    ),
    (
        0x02,
        "Calculate for each item in count",
        ("calculate_for_each_item_in_count", "calculate_each_item", "each_item"),
    ),
    (0x04, "Use All", ("use_all",)),
    (0x08, "Special Loot", ("special_loot", "specialloot")),
]

_LVLN_FLAG_DEFS = _LVLI_FLAG_DEFS[:2]
_LVSP_FLAG_DEFS = [
    (
        0x01,
        "Calculate from all levels <= player's level",
        (
            "calculate_from_all_levels",
            "calculate_from_all_levels_player_s_level",
            "calculate_from_all_levels_players_level",
            "all_levels",
        ),
    ),
    (
        0x02,
        "Calculate for each item in count",
        ("calculate_for_each_item_in_count", "calculate_each_item", "each_item"),
    ),
    (0x04, "Use All Spells", ("use_all_spells", "use_all", "all_spells")),
]

_REFERENCE_KEYS = (
    "item",
    "reference",
    "record",
    "formId",
    "form_id",
    "editorId",
    "editor_id",
    "ref",
    "npc",
    "spell",
)


class AuthoringError(EditingError):
    """Structured error for container and leveled list authoring."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_authoring",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


class ContainerAuthoringError(AuthoringError):
    """Authoring error for container records."""


class LeveledListAuthoringError(AuthoringError):
    """Authoring error for leveled list records."""


def _norm_token(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text).strip().lower()).strip("_")


def _flag_defs(kind: str) -> list[tuple[int, str, tuple[str, ...]]]:
    if kind == "container":
        return _CONTAINER_FLAG_DEFS
    if kind == "LVLI":
        return _LVLI_FLAG_DEFS
    if kind == "LVLN":
        return _LVLN_FLAG_DEFS
    return _LVSP_FLAG_DEFS


def _flag_names(value: int, kind: str) -> list[str]:
    return [
        label
        for bit, label, _aliases in _flag_defs(kind)
        if value & bit
    ]


def _parse_flags(
    value: Any,
    kind: str,
    error_cls: type[AuthoringError],
) -> int | None:
    if value is None:
        return None
    defs = _flag_defs(kind)
    name_map: dict[str, int] = {}
    allowed: list[str] = []
    for mask, label, aliases in defs:
        allowed.append(label)
        for text in (label, *aliases):
            name_map[_norm_token(text)] = mask

    def fail(message: str, **details: Any) -> None:
        raise error_cls(message, code="invalid_template_flags", **details)

    if isinstance(value, bool):
        fail("Template flags must be an integer, flag name, list of names, or name map.")
    if isinstance(value, int):
        if not 0 <= value <= 0xFF:
            fail("Template flags integer must be from 0 to 255.", flags=value)
        return value

    tokens: list[Any]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        if re.fullmatch(r"0[xX][0-9a-fA-F]+|\d+", text):
            return _parse_flags(int(text, 0), kind, error_cls)
        tokens = [part.strip() for part in re.split(r"[,;|]+", text) if part.strip()]
    elif isinstance(value, dict):
        tokens = [key for key, enabled in value.items() if enabled]
    elif isinstance(value, (list, tuple, set, frozenset)):
        tokens = list(value)
    else:
        fail(
            "Template flags must be an integer, flag name, list of names, or name map.",
            value=value,
        )

    mask = 0
    for token in tokens:
        if isinstance(token, bool):
            fail("Template flag entries must be names or integers.")
        if isinstance(token, int):
            if not 0 <= token <= 0xFF:
                fail("Template flag mask entries must be from 0 to 255.", flag=token)
            mask |= token
            continue
        if not isinstance(token, str):
            fail("Template flag entries must be names or integers.", flag=token)
        normalized = _norm_token(token)
        if normalized not in name_map:
            raise error_cls(
                f"Unknown template flag {token!r}. Allowed flags: {', '.join(allowed)}.",
                code="invalid_template_flags",
                flag=token,
                allowedFlags=allowed,
            )
        mask |= name_map[normalized]
    if not 0 <= mask <= 0xFF:
        fail("Template flags value must be from 0 to 255.", flags=mask)
    return mask


def _resolve_flags_argument(
    flags: Any,
    template_flags: Any,
    kind: str,
    error_cls: type[AuthoringError],
) -> int | None:
    if flags is not None and template_flags is not None:
        raise error_cls(
            "Pass either flags or template_flags, not both.",
            code="conflicting_flags",
        )
    chosen = template_flags if template_flags is not None else flags
    return _parse_flags(chosen, kind, error_cls)


def _error(
    error_cls: type[AuthoringError],
    message: str,
    code: str,
    **details: Any,
) -> AuthoringError:
    return error_cls(message, code=code, **details)


def _validate_apply_flags(
    apply: Any,
    force: Any,
    allow_official_master: Any,
    error_cls: type[AuthoringError],
) -> None:
    if not isinstance(apply, bool):
        raise _error(error_cls, "apply must be true or false.", "invalid_apply")
    if not isinstance(force, bool):
        raise _error(error_cls, "force must be true or false.", "invalid_force")
    if not isinstance(allow_official_master, bool):
        raise _error(
            error_cls,
            "allow_official_master must be true or false.",
            "invalid_allow_official_master",
        )


def _check_target(
    target: str | Path,
    *,
    workspace: str | Path | None,
    allow_official_master: bool,
    error_cls: type[AuthoringError],
) -> Path:
    target_path = resolve_target_path(target, workspace=workspace)
    if target_path.suffix.lower() not in PLUGIN_SUFFIXES:
        raise _error(
            error_cls,
            f"Target must be an .esp, .esm, or .esl plugin: {target_path}",
            "invalid_plugin_extension",
            targetPath=str(target_path),
        )
    if target_path.name.lower() in OFFICIAL_MASTERS and not allow_official_master:
        raise _error(
            error_cls,
            f"Refusing to edit an official master plugin: {target_path.name}. "
            "Pass allow_official_master=True only when you intentionally want this edit.",
            "official_master",
            targetPath=str(target_path),
        )
    if not target_path.is_file():
        raise _error(
            error_cls,
            f"Target plugin not found: {target_path}",
            "plugin_not_found",
            targetPath=str(target_path),
        )
    if target_path.stat().st_size == 0:
        raise _error(
            error_cls,
            f"Target plugin is empty: {target_path}",
            "invalid_plugin",
            targetPath=str(target_path),
        )
    return target_path


def _wrap_authoring_error(
    error_cls: type[AuthoringError], exc: EditingError
) -> AuthoringError:
    if isinstance(exc, error_cls):
        return exc
    return error_cls(exc.message, code=exc.code, **exc.details)


def _load_template_info(
    template: Any,
    template_plugin: Any,
    *,
    target_name: str,
    target_path: Path,
    base_bytes: bytes,
    base_plugin: _records.ParsedPlugin,
    workspace: str | Path | None,
    lookup_record: Callable[[Any], Any] | None,
    error_cls: type[AuthoringError],
) -> dict[str, Any] | None:
    if template is None:
        return None
    try:
        return _new_records._load_template(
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
        raise _wrap_authoring_error(error_cls, exc) from exc


def _template_plugin_masters(
    template_info: dict[str, Any] | None, *, target_name: str
) -> list[str]:
    if template_info is None:
        return []
    if template_info["sourceName"].lower() == target_name.lower():
        return []
    return list(template_info["sourcePlugin"].masters)


def _template_brief(template_info: dict[str, Any] | None) -> dict[str, Any] | None:
    return _new_records._read_template_brief(template_info)


def _check_template_preserved(
    template_info: dict[str, Any],
    preserved_subrecords: list[tuple[bytes, bytes]],
    *,
    final_masters: list[str],
    target_name: str,
    error_cls: type[AuthoringError],
) -> None:
    """Validate template FormID slots after dropped template fields are removed."""
    try:
        _new_records._check_template_slots(
            template_info,
            final_masters=final_masters,
            target_name=target_name,
        )
        return
    except EditingError as original:
        record = template_info["record"]
        source_plugin = template_info["sourcePlugin"]
        source_name = template_info["sourceName"]
        try:
            synthetic_record = _records.RawRecord(
                signature=record.signature,
                flags=int(record.flags) & ~COMPRESSED_FLAG,
                form_id=record.form_id,
                header_tail=bytes(record.header_tail),
                data=_new_records._build_record_payload(list(preserved_subrecords)),
            )
            synthetic_plugin = _records.ParsedPlugin(
                header_attrs=bytes(source_plugin.header_attrs),
                subrecords=list(source_plugin.subrecords),
                children=[
                    _records.RawGroup(
                        label=record.signature,
                        group_type=0,
                        rest=b"\x00" * 8,
                        children=[synthetic_record],
                    )
                ],
                masters=list(source_plugin.masters),
                name=source_name,
            )
            _records._set_num_records(synthetic_plugin)
            key = (synthetic_record.signature, synthetic_record.form_id)
            schema_map = _records._schema_formids_for_records(
                synthetic_plugin.to_bytes(),
                name=source_name,
                wanted={key},
            )
            check_info = dict(template_info)
            check_info["record"] = synthetic_record
            check_info["schemaFormIds"] = schema_map.get(key)
            _new_records._check_template_slots(
                check_info,
                final_masters=final_masters,
                target_name=target_name,
            )
        except Exception:
            raise _wrap_authoring_error(error_cls, original) from original


def _validate_container_template(
    template: Any,
    template_info: dict[str, Any],
    *,
    error_cls: type[AuthoringError],
) -> None:
    record = template_info["record"]
    source_signature = record.signature.decode("ascii", "replace")
    if record.signature != CONTAINER_SIGNATURE.encode("ascii"):
        raise _error(
            error_cls,
            f"Container template {template!r} resolves to {source_signature}, "
            "expected CONT.",
            "invalid_template_signature",
            template=template,
            signature=source_signature,
            expected=[CONTAINER_SIGNATURE],
            source=template_info["sourceName"],
            sourceFormId=hex32(record.form_id),
        )


def _validate_leveled_template(
    template: Any,
    template_info: dict[str, Any],
    *,
    requested_signature: str | None,
    error_cls: type[AuthoringError],
) -> str:
    record = template_info["record"]
    source_signature = record.signature.decode("ascii", "replace")
    if source_signature not in LEVELED_SIGNATURES:
        raise _error(
            error_cls,
            f"Leveled list template {template!r} resolves to {source_signature}, "
            "expected LVLI, LVLN, or LVSP.",
            "invalid_template_signature",
            template=template,
            signature=source_signature,
            expected=list(LEVELED_SIGNATURES),
            source=template_info["sourceName"],
            sourceFormId=hex32(record.form_id),
        )
    if requested_signature is not None and source_signature != requested_signature:
        raise _error(
            error_cls,
            f"Leveled list template {template!r} resolves to {source_signature}, "
            f"not requested {requested_signature}.",
            "invalid_template_signature",
            template=template,
            signature=source_signature,
            requestedSignature=requested_signature,
            expected=[requested_signature],
            source=template_info["sourceName"],
            sourceFormId=hex32(record.form_id),
        )
    return source_signature


def _masters_of(draft_bytes: bytes, target_name: str) -> list[str]:
    parsed = _records.parse_plugin_bytes(draft_bytes, name=target_name)
    return list(parsed.masters)


class _AuthoringResolver:
    """Resolve item and entry references for one authoring operation."""

    def __init__(
        self,
        *,
        draft_bytes: bytes,
        target_name: str,
        base_masters: list[str],
        symbolic_refs: list[Any],
        lookup: Callable[[Any], Any] | None,
        error_cls: type[AuthoringError],
        template_masters: list[str] | None = None,
    ) -> None:
        self.draft_bytes = draft_bytes
        self.target_name = target_name
        self.target_key = plugin_key(target_name)
        self.base_masters = list(base_masters)
        self.template_masters: list[str] = []
        for master in template_masters or []:
            text = str(master).strip()
            if not text or plugin_key(text) == self.target_key:
                continue
            if _records._master_index(self.base_masters, text) is not None:
                continue
            if _records._master_index(self.template_masters, text) is not None:
                continue
            self.template_masters.append(text)
        self.symbolic_refs = list(symbolic_refs)
        self.lookup = lookup
        self.error_cls = error_cls
        self.local_by_raw: dict[int, dict[str, Any]] = {}
        self.local_by_obj: dict[int, list[dict[str, Any]]] = {}
        self.local_by_editor: dict[str, list[dict[str, Any]]] = {}
        self.origins_seen: list[str] = []
        self.usage_list: list[dict[str, Any]] = []
        self.final_masters: list[str] = list(base_masters) + list(
            self.template_masters
        )
        self.added_masters: list[str] = list(self.template_masters)
        self._load_local_records()

    def _fail(self, message: str, code: str = "reference_not_found", **details: Any) -> None:
        raise self.error_cls(message, code=code, **details)

    def _load_local_records(self) -> None:
        plugin = _field_edit._open_plugin(self.draft_bytes, self.target_name)
        try:
            for record in _field_edit._iter_plugin_records(plugin):
                raw = int(record.form_id)
                info = {
                    "rawFormId": raw,
                    "objectId": raw & 0xFFFFFF,
                    "signature": bytes(record.signature).decode("ascii", "replace"),
                    "editorId": _field_edit._record_editor_id(record),
                }
                self.local_by_raw[raw] = info
                self.local_by_obj.setdefault(raw & 0xFFFFFF, []).append(info)
                editor = info["editorId"]
                if editor:
                    self.local_by_editor.setdefault(editor.casefold(), []).append(info)
        finally:
            try:
                plugin.close()
            except Exception:
                pass

    def _remember_origin(self, origin: str) -> None:
        self.origins_seen.append(origin)

    def _local_canonical(self, info: dict[str, Any], *, match: str) -> dict[str, Any]:
        canonical = {
            "origin": self.target_name,
            "objectId": int(info["objectId"]),
            "signature": info.get("signature"),
            "editorId": info.get("editorId"),
            "resolved": True,
            "source": "target",
            "match": match,
        }
        self._remember_origin(self.target_name)
        return canonical

    def _canonical_from_lookup(self, query: Any, result: Any) -> dict[str, Any] | None:
        if not isinstance(result, dict):
            return None
        row = result.get("record") if isinstance(result.get("record"), dict) else None
        origin = result.get("origin")
        object_id = result.get("object_id")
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
        origin_text = str(origin)
        if plugin_key(origin_text) == self.target_key:
            origin_text = self.target_name
        signature = result.get("signature")
        if signature is None and row is not None:
            signature = row.get("signature")
        editor_id = result.get("editorId", result.get("editor_id"))
        if editor_id is None and row is not None:
            editor_id = row.get("editor_id", row.get("editorId"))
        winning = result.get("winningPlugin")
        if winning is None and row is not None:
            winning = row.get("plugin_display", row.get("winningPlugin", row.get("plugin")))
        canonical = {
            "origin": origin_text,
            "objectId": object_int & 0xFFFFFF,
            "signature": signature,
            "editorId": editor_id,
            "winningPlugin": winning,
            "resolved": True,
            "source": "index",
            "match": str(result.get("match") or "lookup"),
            "query": query,
        }
        self._remember_origin(origin_text)
        return canonical

    def _call_lookup(self, query: Any) -> tuple[Any, BaseException | None]:
        if self.lookup is None:
            return None, None
        try:
            return self.lookup(query), None
        except Exception as exc:  # lookup errors become structured missing references
            return None, exc

    def _resolve_symbol(self, symbol: str) -> dict[str, Any]:
        for entry in self.symbolic_refs:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("symbol") or "").strip() != symbol:
                continue
            raw = entry.get("rawFormId")
            if raw is None:
                parsed = parse_form_id(entry.get("formId"))
                raw = int(parsed) if parsed is not None else None
            if raw is None:
                continue
            origin = str(
                entry.get("origin")
                or entry.get("plugin")
                or self.target_name
            )
            if plugin_key(origin) == self.target_key:
                origin = self.target_name
            self.usage_list.append({"symbol": symbol})
            canonical = {
                "origin": origin,
                "objectId": int(raw) & 0xFFFFFF,
                "signature": entry.get("signature"),
                "editorId": entry.get("editorId"),
                "resolved": True,
                "source": "symbol",
                "match": "symbol",
                "symbol": symbol,
            }
            self._remember_origin(origin)
            return canonical
        self._fail(
            f"Symbolic reference {symbol!r} is not defined in this plan.",
            "unknown_symbol",
            symbol=symbol,
        )

    def resolve(self, value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            plugin_hint = value.get("plugin") or value.get("sourcePlugin")
            ref_value = None
            key_used = None
            for key in _REFERENCE_KEYS:
                if key in value and value[key] is not None:
                    ref_value = value[key]
                    key_used = key
                    break
            if ref_value is None:
                self._fail(
                    "Reference object requires item, reference, formId, or editorId.",
                    "invalid_reference",
                    reference=value,
                )
            if plugin_hint is not None and isinstance(ref_value, (str, int)) and not isinstance(ref_value, bool):
                if isinstance(ref_value, str) and ":" in ref_value:
                    value = ref_value
                elif isinstance(ref_value, int):
                    value = f"{plugin_hint}:{hex32(ref_value)}"
                else:
                    value = f"{plugin_hint}:{ref_value}"
            else:
                value = ref_value
            del key_used
        if value is None or isinstance(value, bool):
            self._fail(
                "Reference must be a FormID, EditorID, or symbolic name such as $item.",
                "invalid_reference",
                value=value,
            )
        if isinstance(value, int):
            return self._resolve_numeric(
                value & 0xFFFFFFFF,
                None,
                original=value,
                query_text=None,
            )
        if not isinstance(value, str):
            self._fail(
                "Reference must be a FormID, EditorID, or symbolic name such as $item.",
                "invalid_reference",
                value=value,
            )
        text = value.strip()
        if not text:
            self._fail("Reference is empty.", "invalid_reference")
        if text.startswith("$"):
            return self._resolve_symbol(text)

        explicit_plugin: str | None = None
        rest = text
        if ":" in text and not text.lower().startswith("formid:"):
            left, right = text.split(":", 1)
            if left.strip():
                explicit_plugin = left.strip()
            rest = right.strip()
        elif text.lower().startswith("formid:"):
            rest = text.split(":", 1)[1].strip()
        if not rest:
            self._fail(f"Reference {text!r} is missing a FormID or EditorID.", "invalid_reference")

        fid = parse_form_id(rest)
        if fid is not None:
            return self._resolve_numeric(
                int(fid) & 0xFFFFFFFF,
                explicit_plugin,
                original=value,
                query_text=text,
            )
        return self._resolve_editor_id(
            rest,
            explicit_plugin,
            original=value,
            query_text=text,
        )

    def _resolve_numeric(
        self,
        fid: int,
        explicit_plugin: str | None,
        *,
        original: Any,
        query_text: str | None,
    ) -> dict[str, Any]:
        if explicit_plugin:
            if plugin_key(explicit_plugin) == self.target_key:
                matches = self.local_by_obj.get(fid & 0xFFFFFF, [])
                if len(matches) == 1:
                    return self._local_canonical(matches[0], match="formid")
                exact = self.local_by_raw.get(fid)
                if exact is not None:
                    return self._local_canonical(exact, match="formid")
                self._fail(
                    f"No record with local FormID {hex32(fid)} exists in {self.target_name}.",
                    "reference_not_found",
                    reference=original,
                    formId=hex32(fid),
                    plugin=self.target_name,
                )
            if self.lookup is not None:
                result, exc = self._call_lookup(query_text or original)
                canonical = self._canonical_from_lookup(original, result)
                if canonical is not None:
                    return canonical
                detail = f": {exc}" if exc is not None else ""
                self._fail(
                    f"Reference {original!r} was not found in the active index{detail}",
                    "reference_not_found",
                    reference=original,
                    origin=explicit_plugin,
                    formId=hex32(fid),
                )
            index = _records._master_index(self.base_masters, explicit_plugin)
            origin: str | None = None
            if index is not None:
                origin = self.base_masters[index]
            else:
                template_index = _records._master_index(
                    self.template_masters, explicit_plugin
                )
                if template_index is not None:
                    origin = self.template_masters[template_index]
            if origin is None:
                self._fail(
                    f"Reference {original!r} could not be resolved: plugin "
                    f"{explicit_plugin!r} is not an existing master in {self.target_name} "
                    "and no lookup callback is available.",
                    "reference_not_found",
                    reference=original,
                    origin=explicit_plugin,
                    formId=hex32(fid),
                )
            self._remember_origin(origin)
            return {
                "origin": origin,
                "objectId": fid & 0xFFFFFF,
                "signature": None,
                "editorId": None,
                "resolved": True,
                "source": "master",
                "match": "formid",
            }

        lookup_error: BaseException | None = None
        if self.lookup is not None:
            result, exc = self._call_lookup(original)
            lookup_error = exc
            canonical = self._canonical_from_lookup(original, result)
            if canonical is not None:
                return canonical

        exact = self.local_by_raw.get(fid)
        if exact is not None:
            return self._local_canonical(exact, match="formid")

        high = (fid >> 24) & 0xFF
        if high < len(self.base_masters):
            if self.lookup is not None:
                detail = f": {lookup_error}" if lookup_error is not None else ""
                self._fail(
                    f"Reference {hex32(fid)} was not found in the active index{detail}",
                    "reference_not_found",
                    reference=original,
                    formId=hex32(fid),
                    origin=self.base_masters[high],
                )
            origin = self.base_masters[high]
            self._remember_origin(origin)
            return {
                "origin": origin,
                "objectId": fid & 0xFFFFFF,
                "signature": None,
                "editorId": None,
                "resolved": True,
                "source": "master",
                "match": "formid",
            }

        matches = self.local_by_obj.get(fid & 0xFFFFFF, [])
        if len(matches) == 1:
            return self._local_canonical(matches[0], match="formid")
        if len(matches) > 1:
            self._fail(
                f"FormID {hex32(fid)} matches more than one local record in {self.target_name}.",
                "ambiguous_reference",
                reference=original,
                formId=hex32(fid),
            )
        detail = f": {lookup_error}" if lookup_error is not None else ""
        self._fail(
            f"No record with local FormID {hex32(fid)} exists in {self.target_name}{detail}",
            "reference_not_found",
            reference=original,
            formId=hex32(fid),
            plugin=self.target_name,
        )

    def _resolve_editor_id(
        self,
        editor_id: str,
        explicit_plugin: str | None,
        *,
        original: Any,
        query_text: str | None,
    ) -> dict[str, Any]:
        local_allowed = (
            explicit_plugin is None
            or plugin_key(explicit_plugin) == self.target_key
        )
        if local_allowed:
            matches = self.local_by_editor.get(editor_id.casefold(), [])
            if len(matches) == 1:
                return self._local_canonical(matches[0], match="editorid")
            if len(matches) > 1:
                self._fail(
                    f"EditorID {editor_id!r} matches more than one record in "
                    f"{self.target_name}; pass a FormID instead.",
                    "ambiguous_reference",
                    reference=original,
                    editorId=editor_id,
                )
        if self.lookup is not None:
            result, exc = self._call_lookup(query_text or original)
            canonical = self._canonical_from_lookup(original, result)
            if canonical is not None:
                return canonical
            detail = f": {exc}" if exc is not None else ""
            self._fail(
                f"Reference {original!r} was not found in the active index{detail}",
                "reference_not_found",
                reference=original,
                editorId=editor_id,
            )
        if explicit_plugin and plugin_key(explicit_plugin) != self.target_key:
            self._fail(
                f"EditorID reference {original!r} cannot be resolved without a lookup "
                "callback.",
                "reference_not_found",
                reference=original,
                editorId=editor_id,
            )
        self._fail(
            f"No record with EditorID {editor_id!r} exists in {self.target_name}.",
            "reference_not_found",
            reference=original,
            editorId=editor_id,
        )

    def finalize(self) -> list[str]:
        missing: list[str] = []
        for origin in self.origins_seen:
            if plugin_key(origin) == self.target_key:
                continue
            if _records._master_index(self.base_masters, origin) is not None:
                continue
            if _records._master_index(self.template_masters, origin) is not None:
                continue
            if _records._master_index(missing, origin) is not None:
                continue
            missing.append(origin)
        self.added_masters = list(self.template_masters) + missing
        self.final_masters = list(self.base_masters) + list(self.added_masters)
        return self.final_masters

    def encode(self, canonical: dict[str, Any]) -> int:
        origin = str(canonical["origin"])
        object_id = int(canonical["objectId"]) & 0xFFFFFF
        if plugin_key(origin) == self.target_key:
            slot = len(self.final_masters)
        else:
            index = _records._master_index(self.final_masters, origin)
            if index is None:
                raise self.error_cls(
                    f"Reference origin {origin!r} was not added to the master list.",
                    code="reference_master_missing",
                    origin=origin,
                )
            slot = index
        if slot > 0xFF:
            raise self.error_cls(
                "Target plugin has too many masters to store a FormID.",
                code="form_id_overflow",
                origin=origin,
            )
        return ((slot & 0xFF) << 24) | object_id


def _int_value(
    value: Any,
    *,
    label: str,
    minimum: int,
    maximum: int,
    error_cls: type[AuthoringError],
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _error(
            error_cls,
            f"{label} must be an integer from {minimum} to {maximum}.",
            "invalid_value",
            field=label,
            value=value,
        )
    if not minimum <= value <= maximum:
        raise _error(
            error_cls,
            f"{label} must be from {minimum} to {maximum}; got {value}.",
            "invalid_value",
            field=label,
            value=value,
            minimum=minimum,
            maximum=maximum,
        )
    return int(value)


def _float_value(
    value: Any,
    *,
    label: str,
    error_cls: type[AuthoringError],
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _error(
            error_cls,
            f"{label} must be a finite number.",
            "invalid_value",
            field=label,
            value=value,
        )
    number = float(value)
    if not math.isfinite(number):
        raise _error(
            error_cls,
            f"{label} must be a finite number.",
            "invalid_value",
            field=label,
            value=value,
        )
    return number


def _extract_reference_from_spec(
    spec: Any,
    *,
    label: str,
    error_cls: type[AuthoringError],
) -> Any:
    if isinstance(spec, dict):
        for key in _REFERENCE_KEYS:
            if key in spec and spec[key] is not None:
                return spec[key]
        raise _error(
            error_cls,
            f"{label} requires item, reference, formId, or editorId.",
            "invalid_reference",
            entry=spec,
        )
    if spec is None or isinstance(spec, bool):
        raise _error(
            error_cls,
            f"{label} must be a FormID, EditorID, or object.",
            "invalid_reference",
            entry=spec,
        )
    return spec


def _entry_extra_specs(
    spec: dict[str, Any],
) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    for key in ("extra", "extraData", "extra_data"):
        if key in spec and spec[key] is not None:
            if isinstance(spec[key], dict):
                sources.append(spec[key])
    sources.append(spec)
    return sources


def _first_extra(sources: list[dict[str, Any]], keys: tuple[str, ...]) -> Any:
    for source in sources:
        for key in keys:
            if key in source and source[key] is not None:
                return source[key]
    return None


def _parse_extra(
    spec: dict[str, Any],
    resolver: _AuthoringResolver,
    *,
    label: str,
    allow_extra: bool,
    error_cls: type[AuthoringError],
) -> dict[str, Any] | None:
    sources = _entry_extra_specs(spec)
    owner_value = _first_extra(sources, ("owner", "ownerFormId", "owner_form_id"))
    global_value = _first_extra(
        sources,
        ("global", "globalValue", "global_value", "globalVariable", "global_variable"),
    )
    rank_value = _first_extra(sources, ("requiredRank", "required_rank", "rank"))
    condition_value = _first_extra(
        sources,
        ("condition", "itemCondition", "item_condition"),
    )
    has_extra = any(
        item is not None
        for item in (owner_value, global_value, rank_value, condition_value)
    )
    if not has_extra:
        return None
    if not allow_extra:
        raise _error(
            error_cls,
            f"{label} does not support extra data in this record type.",
            "invalid_entry",
            entry=spec,
        )
    if global_value is not None and rank_value is not None:
        raise _error(
            error_cls,
            f"{label} cannot set both global and requiredRank extra data.",
            "conflicting_extra_data",
            entry=spec,
        )
    owner = resolver.resolve(owner_value) if owner_value is not None else None
    global_ref = (
        resolver.resolve(global_value) if global_value is not None else None
    )
    required_rank = (
        _int_value(
            rank_value,
            label=f"{label} requiredRank",
            minimum=0,
            maximum=0x7FFFFFFF,
            error_cls=error_cls,
        )
        if rank_value is not None
        else None
    )
    condition = (
        _float_value(
            condition_value,
            label=f"{label} condition",
            error_cls=error_cls,
        )
        if condition_value is not None
        else 1.0
    )
    return {
        "owner": owner,
        "global": global_ref,
        "requiredRank": required_rank,
        "condition": condition,
    }


def _parse_container_items(
    items: Any,
    resolver: _AuthoringResolver,
    *,
    error_cls: type[AuthoringError],
) -> list[dict[str, Any]]:
    if items is None:
        return []
    if not isinstance(items, (list, tuple)):
        raise _error(
            error_cls,
            "items must be a list of item references or objects.",
            "invalid_items",
        )
    parsed: list[dict[str, Any]] = []
    for index, spec in enumerate(items):
        label = f"Item {index}"
        ref_value = _extract_reference_from_spec(
            spec, label=label, error_cls=error_cls
        )
        resolved = resolver.resolve(ref_value)
        if isinstance(spec, dict):
            raw_count = spec.get("count", spec.get("itemCount", spec.get("item_count", 1)))
            extra = _parse_extra(
                spec,
                resolver,
                label=label,
                allow_extra=True,
                error_cls=error_cls,
            )
        else:
            raw_count = 1
            extra = None
        count = _int_value(
            raw_count,
            label=f"{label} count",
            minimum=0,
            maximum=0x7FFFFFFF,
            error_cls=error_cls,
        )
        parsed.append(
            {
                "reference": resolved,
                "count": count,
                "extra": extra,
                "index": index,
            }
        )
    return parsed


def _normalize_leveled_signature(
    *,
    kind: Any,
    signature: Any,
    error_cls: type[AuthoringError],
) -> str:
    kind_sig: str | None = None
    signature_sig: str | None = None
    if kind is not None:
        if not isinstance(kind, str) or not kind.strip():
            raise _error(
                error_cls,
                "kind must be LVLI, LVLN, LVSP, item, npc, or spell.",
                "invalid_signature",
                kind=kind,
            )
        key = _norm_token(kind).upper()
        kind_sig = LEVELED_KIND_ALIASES.get(key)
        if kind_sig is None:
            raise _error(
                error_cls,
                f"Unsupported leveled list kind {kind!r}. Use LVLI, LVLN, or LVSP.",
                "invalid_signature",
                kind=kind,
                allowedKinds=["LVLI", "LVLN", "LVSP"],
            )
    if signature is not None:
        if not isinstance(signature, str) or not signature.strip():
            raise _error(
                error_cls,
                "signature must be LVLI, LVLN, or LVSP.",
                "invalid_signature",
                signature=signature,
            )
        signature_sig = signature.strip().upper()
        if signature_sig not in LEVELED_SIGNATURES:
            raise _error(
                error_cls,
                f"Unsupported leveled list signature {signature!r}. Use LVLI, LVLN, or LVSP.",
                "invalid_signature",
                signature=signature,
                allowedSignatures=list(LEVELED_SIGNATURES),
            )
    if kind_sig and signature_sig and kind_sig != signature_sig:
        raise _error(
            error_cls,
            f"kind {kind!r} conflicts with signature {signature!r}.",
            "conflicting_signature",
            kind=kind,
            signature=signature,
        )
    final = signature_sig or kind_sig
    if final is None:
        raise _error(
            error_cls,
            "Pass kind or signature set to LVLI, LVLN, or LVSP.",
            "invalid_signature",
            allowedSignatures=list(LEVELED_SIGNATURES),
        )
    return final


def _parse_leveled_entries(
    entries: Any,
    resolver: _AuthoringResolver,
    *,
    signature: str,
    error_cls: type[AuthoringError],
) -> list[dict[str, Any]]:
    if entries is None:
        return []
    if not isinstance(entries, (list, tuple)):
        raise _error(
            error_cls,
            "entries must be a list of entry references or objects.",
            "invalid_entries",
        )
    allow_extra = signature in ("LVLI", "LVLN")
    parsed: list[dict[str, Any]] = []
    for index, spec in enumerate(entries):
        label = f"Entry {index}"
        ref_value = _extract_reference_from_spec(
            spec, label=label, error_cls=error_cls
        )
        resolved = resolver.resolve(ref_value)
        if isinstance(spec, dict):
            raw_level = spec.get(
                "level",
                spec.get("playerLevel", spec.get("player_level", 1)),
            )
            raw_count = spec.get("count", spec.get("entryCount", 1))
            extra = _parse_extra(
                spec,
                resolver,
                label=label,
                allow_extra=allow_extra,
                error_cls=error_cls,
            )
        else:
            raw_level = 1
            raw_count = 1
            extra = None
        level = _int_value(
            raw_level,
            label=f"{label} level",
            minimum=0,
            maximum=0xFFFF,
            error_cls=error_cls,
        )
        count = _int_value(
            raw_count,
            label=f"{label} count",
            minimum=0,
            maximum=0xFFFF,
            error_cls=error_cls,
        )
        parsed.append(
            {
                "reference": resolved,
                "level": level,
                "count": count,
                "extra": extra,
                "index": index,
            }
        )
    return parsed


def _encode_extra(
    extra: dict[str, Any] | None,
    resolver: _AuthoringResolver,
) -> bytes | None:
    if extra is None:
        return None
    owner = extra.get("owner")
    owner_raw = resolver.encode(owner) if owner is not None else 0
    global_ref = extra.get("global")
    if global_ref is not None:
        union_raw = resolver.encode(global_ref)
    elif extra.get("requiredRank") is not None:
        union_raw = int(extra["requiredRank"]) & 0xFFFFFFFF
    else:
        union_raw = 0
    return struct.pack("<IIf", owner_raw, union_raw, float(extra["condition"]))


def _encode_container_entry(
    entry: dict[str, Any],
    resolver: _AuthoringResolver,
) -> list[tuple[bytes, bytes]]:
    raw_ref = resolver.encode(entry["reference"])
    count = int(entry["count"]) & 0x7FFFFFFF
    subrecords = [(b"CNTO", struct.pack("<Ii", raw_ref, count))]
    extra_payload = _encode_extra(entry.get("extra"), resolver)
    if extra_payload is not None:
        subrecords.append((b"COED", extra_payload))
    return subrecords


def _encode_leveled_entry(
    entry: dict[str, Any],
    resolver: _AuthoringResolver,
) -> list[tuple[bytes, bytes]]:
    raw_ref = resolver.encode(entry["reference"])
    level = int(entry["level"]) & 0xFFFF
    count = int(entry["count"]) & 0xFFFF
    payload = struct.pack("<HHIHH", level, 0, raw_ref, count, 0)
    subrecords = [(b"LVLO", payload)]
    extra_payload = _encode_extra(entry.get("extra"), resolver)
    if extra_payload is not None:
        subrecords.append((b"COED", extra_payload))
    return subrecords


def _decode_origin(
    raw: int,
    masters: list[str],
    target_name: str,
) -> tuple[str, int]:
    return _records._record_origin(raw, masters, target_name)


def _parse_extra_payload(
    payload: bytes,
    masters: list[str],
    target_name: str,
) -> dict[str, Any]:
    owner_raw, union_raw, condition = struct.unpack_from("<IIf", payload, 0)
    owner_origin, owner_object = _decode_origin(owner_raw, masters, target_name)
    return {
        "ownerFormId": hex32(owner_raw),
        "ownerRawFormId": owner_raw,
        "ownerOrigin": owner_origin,
        "ownerObjectId": hex24(owner_object),
        "globalOrRequiredRankRaw": hex32(union_raw),
        "globalOrRequiredRankRawInt": union_raw,
        "condition": round(float(condition), 6),
        "rawSize": len(payload),
    }


def _parse_container_subrecords(
    subrecords: list[tuple[bytes, bytes]],
    masters: list[str],
    target_name: str,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    flags = 0
    weight = 0.0
    declared_count: int | None = None
    for signature, payload in subrecords:
        if signature == b"COCT" and len(payload) >= 4:
            declared_count = struct.unpack_from("<I", payload, 0)[0]
        elif signature == b"DATA" and len(payload) >= 5:
            flags = payload[0]
            weight = struct.unpack_from("<f", payload, 1)[0]
        elif signature == b"CNTO" and len(payload) >= 8:
            raw_ref, count = struct.unpack_from("<Ii", payload, 0)
            origin, object_id = _decode_origin(raw_ref, masters, target_name)
            items.append(
                {
                    "formId": hex32(raw_ref),
                    "rawFormId": raw_ref,
                    "origin": origin,
                    "objectId": hex24(object_id),
                    "count": count,
                }
            )
        elif signature == b"COED" and items and len(payload) >= 12:
            if "extra" not in items[-1]:
                items[-1]["extra"] = _parse_extra_payload(payload, masters, target_name)
    return {
        "items": items,
        "count": declared_count if declared_count is not None else len(items),
        "declaredCount": declared_count,
        "flags": flags,
        "flagNames": _flag_names(flags, "container"),
        "templateFlags": flags,
        "templateFlagNames": _flag_names(flags, "container"),
        "weight": round(float(weight), 6),
    }


def _parse_leveled_subrecords(
    subrecords: list[tuple[bytes, bytes]],
    masters: list[str],
    target_name: str,
    *,
    signature: str,
) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    chance_none = 0
    flags = 0
    declared_count: int | None = None
    global_ref: dict[str, Any] | None = None
    for sub_signature, payload in subrecords:
        if sub_signature == b"LVLD" and len(payload) >= 1:
            chance_none = payload[0]
        elif sub_signature == b"LVLF" and len(payload) >= 1:
            flags = payload[0]
        elif sub_signature == b"LVLG" and len(payload) >= 4:
            raw_ref = struct.unpack_from("<I", payload, 0)[0]
            origin, object_id = _decode_origin(raw_ref, masters, target_name)
            global_ref = {
                "formId": hex32(raw_ref),
                "rawFormId": raw_ref,
                "origin": origin,
                "objectId": hex24(object_id),
            }
        elif sub_signature == b"LLCT" and len(payload) >= 1:
            declared_count = payload[0]
        elif sub_signature == b"LVLO" and len(payload) >= 12:
            level, _unknown1, raw_ref, count, _unknown2 = struct.unpack_from(
                "<HHIHH", payload, 0
            )
            origin, object_id = _decode_origin(raw_ref, masters, target_name)
            entries.append(
                {
                    "formId": hex32(raw_ref),
                    "rawFormId": raw_ref,
                    "origin": origin,
                    "objectId": hex24(object_id),
                    "level": level,
                    "count": count,
                }
            )
        elif sub_signature == b"COED" and entries and len(payload) >= 12:
            if signature in ("LVLI", "LVLN") and "extra" not in entries[-1]:
                entries[-1]["extra"] = _parse_extra_payload(
                    payload, masters, target_name
                )
    return {
        "entries": entries,
        "count": declared_count if declared_count is not None else len(entries),
        "declaredCount": declared_count,
        "chanceNone": chance_none,
        "flags": flags,
        "flagNames": _flag_names(flags, signature),
        "templateFlags": flags,
        "templateFlagNames": _flag_names(flags, signature),
        "global": global_ref,
    }


def _extract_container_raw_entries(
    subrecords: list[tuple[bytes, bytes]],
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for signature, payload in subrecords:
        if signature == b"CNTO" and len(payload) >= 8:
            raw_ref, count = struct.unpack_from("<Ii", payload, 0)
            entries.append(
                {
                    "rawFormId": raw_ref,
                    "count": count,
                    "payloads": [(b"CNTO", bytes(payload))],
                }
            )
        elif signature == b"COED" and entries and len(payload) >= 12:
            if len(entries[-1]["payloads"]) == 1:
                entries[-1]["payloads"].append((b"COED", bytes(payload)))
    return entries


def _extract_leveled_raw_entries(
    subrecords: list[tuple[bytes, bytes]],
    *,
    signature: str,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for sub_signature, payload in subrecords:
        if sub_signature == b"LVLO" and len(payload) >= 12:
            level, _u1, raw_ref, count, _u2 = struct.unpack_from("<HHIHH", payload, 0)
            entries.append(
                {
                    "rawFormId": raw_ref,
                    "level": level,
                    "count": count,
                    "payloads": [(b"LVLO", bytes(payload))],
                }
            )
        elif sub_signature == b"COED" and entries and len(payload) >= 12:
            if signature in ("LVLI", "LVLN") and len(entries[-1]["payloads"]) == 1:
                entries[-1]["payloads"].append((b"COED", bytes(payload)))
    return entries


def _remap_authored_subrecords(
    signature: bytes,
    subrecords: list[tuple[bytes, bytes]],
    *,
    old_self: int,
    new_self: int,
) -> list[tuple[bytes, bytes]]:
    def remap_raw(raw: int) -> int:
        if ((raw >> 24) & 0xFF) == old_self:
            return (new_self << 24) | (raw & 0xFFFFFF)
        return raw

    updated: list[tuple[bytes, bytes]] = []
    for sub_signature, payload in subrecords:
        data = bytes(payload)
        if sub_signature in (b"CNTO",) and len(data) >= 4:
            raw = struct.unpack_from("<I", data, 0)[0]
            packed = struct.pack("<I", remap_raw(raw))
            data = packed + data[4:]
        elif sub_signature == b"LVLO" and len(data) >= 8:
            raw = struct.unpack_from("<I", data, 4)[0]
            packed = struct.pack("<I", remap_raw(raw))
            data = data[:4] + packed + data[8:]
        elif sub_signature == b"COED" and len(data) >= 8:
            owner = struct.unpack_from("<I", data, 0)[0]
            union = struct.unpack_from("<I", data, 4)[0]
            data = (
                struct.pack("<I", remap_raw(owner))
                + struct.pack("<I", remap_raw(union))
                + data[8:]
            )
        elif sub_signature in (b"LVLG", b"SNAM", b"QNAM") and len(data) >= 4:
            raw = struct.unpack_from("<I", data, 0)[0]
            packed = struct.pack("<I", remap_raw(raw))
            data = packed + data[4:]
        updated.append((sub_signature, data))
    return updated


def _remap_self_slot_safe(
    plugin: _records.ParsedPlugin,
    *,
    old_self: int,
    new_self: int,
    target_name: str,
    target_bytes: bytes,
) -> list[dict[str, Any]]:
    """Add masters while remapping authored container and leveled records."""
    if old_self == new_self:
        return []
    self_records = [
        record
        for record in _records._iter_records(plugin.children)
        if ((record.form_id >> 24) & 0xFF) == old_self
    ]
    authored = {b"CONT", b"LVLI", b"LVLN", b"LVSP"}
    other = [record for record in self_records if record.signature not in authored]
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
                    AuthoringError,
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
        if record.signature in authored:
            subrecords = _records._record_subrecords(record)
            new_subrecords = _remap_authored_subrecords(
                record.signature,
                subrecords,
                old_self=old_self,
                new_self=new_self,
            )
            record.data = _new_records._build_record_payload(new_subrecords)
            record.flags = int(record.flags) & ~COMPRESSED_FLAG
        if high == old_self:
            old_id = record.form_id
            record.form_id = (new_self << 24) | (record.form_id & 0xFFFFFF)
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
                (new_self << 24) | (value & 0xFFFFFF)
            ).to_bytes(4, "little")
    return remapped


def _read_record_subrecords(
    data: bytes,
    target_name: str,
    raw_form_id: int,
) -> tuple[list[tuple[bytes, bytes]], dict[str, Any]]:
    plugin = _field_edit._open_plugin(data, target_name)
    try:
        record = plugin.find_record(raw_form_id)
        if record is None:
            raise _error(
                AuthoringError,
                f"Record {hex32(raw_form_id)} is missing from the staged plugin.",
                "record_not_found",
                formId=hex32(raw_form_id),
            )
        subrecords = [
            (
                bytes(record.subrecord_at(index).signature),
                bytes(record.subrecord_at(index).raw_bytes),
            )
            for index in range(int(record.subrecord_count()))
        ]
        identity = _field_edit._record_summary(record, target_name)
        return subrecords, identity
    finally:
        try:
            plugin.close()
        except Exception:
            pass


def _entry_semantic(entry: dict[str, Any], *, leveled: bool) -> tuple[Any, ...]:
    extra = entry.get("extra")
    if isinstance(extra, dict):
        extra_key = (
            extra.get("ownerRawFormId"),
            extra.get("globalOrRequiredRankRawInt"),
            round(float(extra.get("condition", 0.0)), 4),
        )
    else:
        extra_key = None
    origin_key = plugin_key(str(entry.get("origin") or ""))
    if leveled:
        return (
            origin_key,
            int(entry.get("rawFormId") or 0) & 0xFFFFFF,
            entry.get("level"),
            entry.get("count"),
            extra_key,
        )
    return (
        origin_key,
        int(entry.get("rawFormId") or 0) & 0xFFFFFF,
        entry.get("count"),
        extra_key,
    )


def _entry_change_summary(
    before: list[dict[str, Any]],
    after: list[dict[str, Any]],
    *,
    leveled: bool,
    label: str,
) -> dict[str, Any]:
    before_sem = [_entry_semantic(entry, leveled=leveled) for entry in before]
    after_sem = [_entry_semantic(entry, leveled=leveled) for entry in after]
    remaining = list(before_sem)
    added: list[str] = []
    removed: list[str] = []
    for entry, sem in zip(after, after_sem):
        if sem in remaining:
            remaining.remove(sem)
        else:
            added.append(_format_entry_brief(entry, leveled=leveled))
    for entry, sem in zip(before, before_sem):
        if sem in after_sem:
            continue
        if sem in remaining:
            remaining.remove(sem)
            removed.append(_format_entry_brief(entry, leveled=leveled))
    lines: list[str] = []
    if len(before) != len(after):
        lines.append(f"{label} {len(before)} -> {len(after)}")
    for text in added:
        lines.append(f"added {text}")
    for text in removed:
        lines.append(f"removed {text}")
    if not lines and before_sem != after_sem:
        lines.append(f"{label} order or fields changed")
    return {
        "before": before,
        "after": after,
        "added": added,
        "removed": removed,
        "changed": bool(added or removed or before_sem != after_sem),
        "summary": lines,
    }


def _format_entry_brief(entry: dict[str, Any], *, leveled: bool) -> str:
    ref = str(entry.get("formId") or hex32(int(entry.get("rawFormId") or 0)))
    if leveled:
        return f"{ref} x{entry.get('count')} at level {entry.get('level')}"
    return f"{ref} x{entry.get('count')}"


def _record_label(identity: dict[str, Any]) -> str:
    label = f"{identity['signature']} {identity['formId']}"
    if identity.get("editorId"):
        label += f" ({identity['editorId']})"
    return label


def _schema_findings_for(
    data: bytes,
    target_name: str,
    raw_form_id: int,
    identity: dict[str, Any],
) -> tuple[bool, str | None, list[str], list[dict[str, Any]]]:
    runtime = _field_edit._SchemaRuntime()
    plugin = None
    try:
        plugin = _field_edit._open_plugin(data, target_name)
        record = plugin.find_record(raw_form_id)
        if record is None:
            return (
                False,
                "record missing",
                ["Record is missing after authoring."],
                [],
            )
        info = _field_edit._inspect_schema(runtime, plugin, record, identity)
        return (
            bool(info["decoded"]),
            info["error"],
            list(info["warnings"]),
            list(info["findings"]),
        )
    finally:
        if plugin is not None:
            try:
                plugin.close()
            except Exception:
                pass
        runtime.close()


def _normalize_container_count(
    count: Any,
    entries: list[dict[str, Any]],
    *,
    error_cls: type[AuthoringError],
) -> int:
    if count is None:
        return len(entries)
    return _int_value(
        count,
        label="count",
        minimum=0,
        maximum=0xFFFFFFFF,
        error_cls=error_cls,
    )


def _normalize_leveled_count(
    count: Any,
    entries: list[dict[str, Any]],
    *,
    error_cls: type[AuthoringError],
) -> tuple[int, bool]:
    if count is None:
        if len(entries) > 0xFF:
            raise _error(
                error_cls,
                "A leveled list can hold at most 255 entries in its count byte; pass count explicitly.",
                "invalid_value",
                field="count",
                entryCount=len(entries),
            )
        return len(entries), True
    return (
        _int_value(
            count,
            label="count",
            minimum=0,
            maximum=0xFF,
            error_cls=error_cls,
        ),
        False,
    )


def _create_authored_record(
    *,
    target_path: Path,
    target_name: str,
    existing_plan: dict[str, Any] | None,
    base_bytes: bytes,
    base_masters: list[str],
    prior_operations: list[Any],
    allocations: list[Any],
    symbolic_refs: list[Any],
    metadata: dict[str, Any],
    resolver: _AuthoringResolver,
    raw_subrecords: list[tuple[bytes, bytes]],
    signature: str,
    editor_id: Any,
    form_id: Any,
    symbol: Any,
    preview_key: str,
    action: str,
    kind: str,
    report_builder: Callable[
        [list[tuple[bytes, bytes]], dict[str, Any], list[str], int],
        dict[str, Any],
    ],
    apply: bool,
    force: bool,
    home: str | Path | None,
    workspace: str | Path | None,
    error_cls: type[AuthoringError],
    template_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    clean_editor_id = _new_records._normalize_editor_id(editor_id)
    clean_symbol = _new_records._normalize_symbol(symbol)
    if clean_symbol is not None:
        for entry in symbolic_refs:
            if (
                isinstance(entry, dict)
                and str(entry.get("symbol") or "").strip() == clean_symbol
            ):
                raise _error(
                    error_cls,
                    f"Symbol {clean_symbol} is already defined in this plan.",
                    "duplicate_symbol",
                    symbol=clean_symbol,
                )
    base_plugin = _records.parse_plugin_bytes(base_bytes, name=target_name)
    allocation = _new_records.allocate_local_form_id(
        base_plugin, target_name, requested=form_id
    )
    object_id = int(allocation["objectId"])
    old_self = len(base_masters)
    final_masters = resolver.final_masters
    new_self = len(final_masters)
    if new_self > 0xFF:
        raise _error(
            error_cls,
            "Target plugin has too many masters to store a local FormID.",
            "form_id_overflow",
            plugin=target_name,
            masters=new_self,
        )
    working = _records.parse_plugin_bytes(base_bytes, name=target_name)
    remapped: list[dict[str, Any]] = []
    if final_masters != base_masters:
        remapped = _remap_self_slot_safe(
            working,
            old_self=old_self,
            new_self=new_self,
            target_name=target_name,
            target_bytes=base_bytes,
        )
        _records._set_masters(working, final_masters)
    new_raw_form_id = ((new_self & 0xFF) << 24) | object_id
    subrecords = _new_records._apply_editor_id(
        list(raw_subrecords), clean_editor_id
    )
    payload = _new_records._build_record_payload(subrecords)
    if template_info is not None:
        record_flags = int(template_info["record"].flags) & ~COMPRESSED_FLAG
        record_form_version = _new_records._record_form_version(
            template_info["record"]
        )
    else:
        record_flags = 0
        record_form_version = _new_records.DEFAULT_FORM_VERSION
    new_record = _records.RawRecord(
        signature=signature.encode("ascii"),
        flags=record_flags,
        form_id=new_raw_form_id,
        header_tail=_new_records._header_tail(record_form_version),
        data=payload,
    )
    group = _records._find_or_create_group(
        working.children,
        label=signature.encode("ascii"),
        group_type=0,
        rest=b"\x00" * 8,
    )
    group.children.append(new_record)
    _records._set_num_records(working)
    final_draft = working.to_bytes()

    if final_masters != base_masters:
        _new_records._remap_plan_entries(
            allocations,
            symbolic_refs,
            prior_operations,
            old_self,
            new_self,
        )

    final_subs, identity = _read_record_subrecords(
        final_draft, target_name, new_raw_form_id
    )
    final_editor_id = identity.get("editorId")
    source_mode = "template" if template_info is not None else "raw"
    template_brief = _template_brief(template_info)
    allocation_entry = {
        "formId": hex32(new_raw_form_id),
        "rawFormId": new_raw_form_id,
        "objectId": hex24(object_id),
        "origin": target_name,
        "plugin": target_name,
        "signature": signature,
        "editorId": final_editor_id,
        "symbol": clean_symbol,
        "source": source_mode,
        "template": template_brief,
    }
    allocations.append(allocation_entry)
    if clean_symbol is not None:
        symbolic_refs.append(
            {
                "symbol": clean_symbol,
                "formId": hex32(new_raw_form_id),
                "rawFormId": new_raw_form_id,
                "objectId": hex24(object_id),
                "signature": signature,
                "editorId": final_editor_id,
                "plugin": target_name,
                "origin": target_name,
                "references": [],
            }
        )

    report = report_builder(final_subs, identity, final_masters, new_raw_form_id)
    report.update(
        {
            "action": action,
            "targetPath": str(target_path),
            "plugin": target_name,
            "record": identity,
            "signature": signature,
            "formId": hex32(new_raw_form_id),
            "rawFormId": new_raw_form_id,
            "editorId": final_editor_id,
            "symbol": clean_symbol,
            "masters": list(final_masters),
            "addedMasters": list(resolver.added_masters),
            "source": source_mode,
            "mode": source_mode,
            "template": template_brief,
        }
    )
    schema_decoded, schema_error, schema_warnings, schema_findings = (
        _schema_findings_for(
            final_draft, target_name, new_raw_form_id, identity
        )
    )
    report["schemaDecoded"] = schema_decoded
    report["schemaError"] = schema_error
    report["schemaWarnings"] = schema_warnings
    report["schemaFindings"] = schema_findings
    operation_entry = {
        "op": action,
        "signature": signature,
        "formId": hex32(new_raw_form_id),
        "rawFormId": new_raw_form_id,
        "origin": target_name,
        "objectId": hex24(object_id),
        "editorId": final_editor_id,
        "symbol": clean_symbol,
        "source": source_mode,
        "template": template_brief,
        "summary": report["summaryText"],
    }
    result = _stage_edit(
        target_path=target_path,
        target_name=target_name,
        existing_plan=existing_plan,
        final_draft=final_draft,
        final_masters=final_masters,
        base_masters=base_masters,
        added_masters=list(resolver.added_masters),
        remapped=remapped,
        prior_operations=prior_operations,
        allocations=allocations,
        symbolic_refs=symbolic_refs,
        usage_list=resolver.usage_list,
        metadata=metadata,
        report=report,
        preview_key=preview_key,
        operation_entry=operation_entry,
        identity=identity,
        raw_form_id=new_raw_form_id,
        schema_findings=schema_findings,
        schema_warnings=schema_warnings,
        schema_decoded=schema_decoded,
        schema_error=schema_error,
        kind=kind,
        action=action,
        apply=apply,
        force=force,
        home=home,
        workspace=workspace,
    )
    result["source"] = source_mode
    result["mode"] = source_mode
    result["template"] = template_brief
    result["symbol"] = clean_symbol
    result["objectId"] = hex24(object_id)
    result["editorId"] = final_editor_id
    return result


def container_create(
    target: str | Path,
    *,
    template: Any = None,
    template_plugin: Any = None,
    editor_id: str | None = None,
    name: Any = None,
    items: Any = None,
    count: Any = None,
    weight: Any = None,
    flags: Any = None,
    template_flags: Any = None,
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
    """Create and stage or apply a new CONT container record.

    When template is supplied, the template record's model, flags, weight,
    and other subrecords are cloned before any supplied item, name, count,
    weight, or flag overrides are applied. name sets the FULL display name as
    inline text for a non-localized target plugin or as a 32-bit string table
    ID for a localized target plugin. Raw creation without a template builds
    OBND, optional FULL, COCT, items, and DATA. Items are ordered and each entry accepts an item
    reference plus an optional count and extra data. Count defaults to the
    number of items and may be set explicitly. Template flags accept an
    integer, names, a name list, or a name map. Missing references raise a
    structured error before any plan is created or target file is written.
    """
    error_cls = ContainerAuthoringError
    _validate_apply_flags(apply, force, allow_official_master, error_cls)
    flag_value = _resolve_flags_argument(flags, template_flags, "container", error_cls)
    weight_value = (
        _float_value(weight, label="weight", error_cls=error_cls)
        if weight is not None
        else None
    )

    target_path = _check_target(
        target,
        workspace=workspace,
        allow_official_master=allow_official_master,
        error_cls=error_cls,
    )
    target_name = target_path.name
    lookup = resolve_form_id or lookup_record

    if plan_id is not None:
        existing_plan = load_pending_plan(
            plan_id, target_path=target_path, home=home, workspace=workspace
        )
        base_bytes = read_draft(existing_plan)
        prior_operations = copy.deepcopy(
            list(existing_plan.get("operations") or [])
        )
        allocations = copy.deepcopy(
            list(existing_plan.get("formIdAllocations") or [])
        )
        symbolic_refs = copy.deepcopy(
            list(existing_plan.get("symbolicReferences") or [])
        )
        metadata = copy.deepcopy(dict(existing_plan.get("metadata") or {}))
    else:
        existing_plan = None
        base_bytes = target_path.read_bytes()
        prior_operations = []
        allocations = []
        symbolic_refs = []
        metadata = {}
    base_plugin = _records.parse_plugin_bytes(base_bytes, name=target_name)
    base_masters = list(base_plugin.masters)
    target_localized = _new_records._is_localized_plugin(base_plugin)
    name_payload: bytes | None = None
    if name is not None:
        try:
            name_payload, _name_value = _new_records.encode_display_name(
                name,
                localized=target_localized,
                code="invalid_container_name",
                label="name",
            )
        except EditingError as exc:
            raise _wrap_authoring_error(error_cls, exc) from exc
    template_info = _load_template_info(
        template,
        template_plugin,
        target_name=target_name,
        target_path=target_path,
        base_bytes=base_bytes,
        base_plugin=base_plugin,
        workspace=workspace,
        lookup_record=lookup_record or resolve_form_id,
        error_cls=error_cls,
    )
    if template_info is not None:
        _validate_container_template(template, template_info, error_cls=error_cls)
    resolver = _AuthoringResolver(
        draft_bytes=base_bytes,
        target_name=target_name,
        base_masters=base_masters,
        symbolic_refs=symbolic_refs,
        lookup=lookup,
        error_cls=error_cls,
        template_masters=_template_plugin_masters(
            template_info, target_name=target_name
        ),
    )
    parsed_items = _parse_container_items(items, resolver, error_cls=error_cls)
    resolver.finalize()
    final_masters = resolver.final_masters

    preserved_template_subs: list[tuple[bytes, bytes]] = []
    if template_info is not None:
        template_subs = list(template_info["subrecords"])
        if name_payload is not None:
            template_subs = _with_container_name(template_subs, name_payload)
        template_has_data = any(sig == b"DATA" for sig, _ in template_subs)
        flags_override = flag_value
        weight_override = weight_value
        if not template_has_data:
            if flags_override is None:
                flags_override = 0
            if weight_override is None:
                weight_override = 0.0
        if items is not None:
            final_count = _normalize_container_count(
                count, parsed_items, error_cls=error_cls
            )
            entry_subs: list[tuple[bytes, bytes]] = []
            for entry in parsed_items:
                entry_subs.extend(_encode_container_entry(entry, resolver))
        else:
            entry_subs = [
                (signature, bytes(payload))
                for signature, payload in template_subs
                if signature in (b"CNTO", b"COED")
            ]
            if count is not None:
                final_count = _normalize_container_count(
                    count, parsed_items, error_cls=error_cls
                )
            elif not any(sig == b"COCT" for sig, _ in template_subs):
                final_count = sum(
                    1 for sig, _ in template_subs if sig == b"CNTO"
                )
            else:
                final_count = None
        if final_count is not None and final_count > 0xFFFFFFFF:
            raise _error(
                error_cls,
                "Container count must fit in an unsigned 32-bit integer.",
                "invalid_value",
                field="count",
                value=final_count,
            )
        for signature, payload in template_subs:
            if signature in (b"CNTO", b"COED"):
                if items is None:
                    preserved_template_subs.append((signature, bytes(payload)))
            elif signature == b"COCT":
                if final_count is None:
                    preserved_template_subs.append((signature, bytes(payload)))
            elif signature == b"DATA":
                if flags_override is None and weight_override is None:
                    preserved_template_subs.append((signature, bytes(payload)))
            elif signature == b"EDID" and editor_id is not None:
                continue
            else:
                preserved_template_subs.append((signature, bytes(payload)))
        raw_subrecords = _rebuild_container_subrecords(
            template_subs,
            entry_subs,
            flags_value=flags_override,
            weight_value=weight_override,
            final_count=final_count,
            error_cls=error_cls,
        )
        _check_template_preserved(
            template_info,
            preserved_template_subs,
            final_masters=final_masters,
            target_name=target_name,
            error_cls=error_cls,
        )
    else:
        final_flags = 0 if flag_value is None else int(flag_value)
        final_weight = 0.0 if weight_value is None else weight_value
        final_count = _normalize_container_count(
            count, parsed_items, error_cls=error_cls
        )
        if final_count > 0xFFFFFFFF:
            raise _error(
                error_cls,
                "Container count must fit in an unsigned 32-bit integer.",
                "invalid_value",
                field="count",
                value=final_count,
            )
        raw_subrecords = [(b"OBND", _OBND_ZERO)]
        if name_payload is not None:
            raw_subrecords.append((b"FULL", name_payload))
        raw_subrecords.append((b"COCT", struct.pack("<I", final_count)))
        for entry in parsed_items:
            raw_subrecords.extend(_encode_container_entry(entry, resolver))
        raw_subrecords.append(
            (b"DATA", struct.pack("<Bf", final_flags, final_weight))
        )

    def build_report(
        final_subs: list[tuple[bytes, bytes]],
        identity: dict[str, Any],
        final_masters: list[str],
        _raw_form_id: int,
    ) -> dict[str, Any]:
        parsed = _parse_container_subrecords(
            final_subs, final_masters, target_name
        )
        report = {
            "items": parsed["items"],
            "count": parsed["count"],
            "declaredCount": parsed["declaredCount"],
            "weight": parsed["weight"],
            "flags": parsed["flags"],
            "flagNames": parsed["flagNames"],
            "templateFlags": parsed["templateFlags"],
            "templateFlagNames": parsed["templateFlagNames"],
            "source": "template" if template_info is not None else "raw",
            "template": _template_brief(template_info),
        }
        if name is not None:
            report["name"] = name
        change = _entry_change_summary(
            [], parsed["items"], leveled=False, label="items"
        )
        report["changes"] = change
        report["entryChanges"] = change
        summary_text = (
            f"Container {_record_label(identity)} with "
            f"{len(parsed['items'])} item(s), count {parsed['count']}, "
            f"flags {parsed['flags']}"
            f"{' (' + ', '.join(parsed['flagNames']) + ')' if parsed['flagNames'] else ''}."
        )
        if change["summary"]:
            summary_text += f" Changes: {'; '.join(change['summary'])}."
        report["summaryText"] = summary_text
        return report

    return _create_authored_record(
        target_path=target_path,
        target_name=target_name,
        existing_plan=existing_plan,
        base_bytes=base_bytes,
        base_masters=base_masters,
        prior_operations=prior_operations,
        allocations=allocations,
        symbolic_refs=symbolic_refs,
        metadata=metadata,
        resolver=resolver,
        raw_subrecords=raw_subrecords,
        signature=CONTAINER_SIGNATURE,
        editor_id=editor_id,
        form_id=form_id,
        symbol=symbol,
        preview_key="container",
        action="container_create",
        kind="container_create",
        report_builder=build_report,
        apply=apply,
        force=force,
        home=home,
        workspace=workspace,
        error_cls=error_cls,
        template_info=template_info,
    )


def leveled_list_create(
    target: str | Path,
    *,
    template: Any = None,
    template_plugin: Any = None,
    kind: Any = None,
    signature: Any = None,
    editor_id: str | None = None,
    entries: Any = None,
    chance_none: Any = None,
    count: Any = None,
    flags: Any = None,
    template_flags: Any = None,
    global_value: Any = None,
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
    """Create and stage or apply a new LVLI, LVLN, or LVSP record.

    When template is supplied, the template record's header, flags, chance,
    global, and other subrecords are cloned before supplied entry or field
    overrides are applied. The template signature is inferred when kind and
    signature are omitted. Raw creation without a template builds OBND, LVLD,
    LVLF, LLCT, and entries. Entries are ordered and each entry accepts a
    reference, level, count, and optional extra data for LVLI and LVLN.
    chance_none sets the Chance None byte. Template flags accept an integer,
    names, a name list, or a name map. Missing references raise a structured
    error before any plan is created or target file is written.
    """
    error_cls = LeveledListAuthoringError
    _validate_apply_flags(apply, force, allow_official_master, error_cls)
    requested_signature: str | None = None
    if kind is not None or signature is not None:
        requested_signature = _normalize_leveled_signature(
            kind=kind, signature=signature, error_cls=error_cls
        )
    elif template is None:
        requested_signature = _normalize_leveled_signature(
            kind=kind, signature=signature, error_cls=error_cls
        )
    chance_value = (
        _int_value(
            chance_none,
            label="chance_none",
            minimum=0,
            maximum=100,
            error_cls=error_cls,
        )
        if chance_none is not None
        else None
    )

    target_path = _check_target(
        target,
        workspace=workspace,
        allow_official_master=allow_official_master,
        error_cls=error_cls,
    )
    target_name = target_path.name
    lookup = resolve_form_id or lookup_record

    if plan_id is not None:
        existing_plan = load_pending_plan(
            plan_id, target_path=target_path, home=home, workspace=workspace
        )
        base_bytes = read_draft(existing_plan)
        prior_operations = copy.deepcopy(
            list(existing_plan.get("operations") or [])
        )
        allocations = copy.deepcopy(
            list(existing_plan.get("formIdAllocations") or [])
        )
        symbolic_refs = copy.deepcopy(
            list(existing_plan.get("symbolicReferences") or [])
        )
        metadata = copy.deepcopy(dict(existing_plan.get("metadata") or {}))
    else:
        existing_plan = None
        base_bytes = target_path.read_bytes()
        prior_operations = []
        allocations = []
        symbolic_refs = []
        metadata = {}
    base_plugin = _records.parse_plugin_bytes(base_bytes, name=target_name)
    base_masters = list(base_plugin.masters)
    template_info = _load_template_info(
        template,
        template_plugin,
        target_name=target_name,
        target_path=target_path,
        base_bytes=base_bytes,
        base_plugin=base_plugin,
        workspace=workspace,
        lookup_record=lookup_record or resolve_form_id,
        error_cls=error_cls,
    )
    if template_info is not None:
        final_signature = _validate_leveled_template(
            template,
            template_info,
            requested_signature=requested_signature,
            error_cls=error_cls,
        )
    else:
        assert requested_signature is not None
        final_signature = requested_signature
    flag_value = _resolve_flags_argument(
        flags, template_flags, final_signature, error_cls
    )
    if global_value is not None and final_signature not in ("LVLI", "LVLN"):
        raise _error(
            error_cls,
            "Leveled spell lists do not have a Global field.",
            "invalid_value",
            field="global_value",
        )
    resolver = _AuthoringResolver(
        draft_bytes=base_bytes,
        target_name=target_name,
        base_masters=base_masters,
        symbolic_refs=symbolic_refs,
        lookup=lookup,
        error_cls=error_cls,
        template_masters=_template_plugin_masters(
            template_info, target_name=target_name
        ),
    )
    parsed_entries = _parse_leveled_entries(
        entries,
        resolver,
        signature=final_signature,
        error_cls=error_cls,
    )
    global_canonical = (
        resolver.resolve(global_value) if global_value is not None else None
    )
    resolver.finalize()
    final_masters = resolver.final_masters

    preserved_template_subs: list[tuple[bytes, bytes]] = []
    if template_info is not None:
        template_subs = list(template_info["subrecords"])
        has_lvld = any(sig == b"LVLD" for sig, _ in template_subs)
        has_lvlf = any(sig == b"LVLF" for sig, _ in template_subs)
        has_llct = any(sig == b"LLCT" for sig, _ in template_subs)
        if entries is not None:
            final_count, _auto_count = _normalize_leveled_count(
                count, parsed_entries, error_cls=error_cls
            )
            entry_subs: list[tuple[bytes, bytes]] = []
            for entry in parsed_entries:
                entry_subs.extend(_encode_leveled_entry(entry, resolver))
        else:
            entry_subs = [
                (signature_bytes, bytes(payload))
                for signature_bytes, payload in template_subs
                if signature_bytes in (b"LVLO", b"COED")
            ]
            if count is not None:
                final_count, _auto_count = _normalize_leveled_count(
                    count, parsed_entries, error_cls=error_cls
                )
            elif has_llct:
                final_count = None
            else:
                entry_count = sum(
                    1 for sig, _ in template_subs if sig == b"LVLO"
                )
                if entry_count > 0xFF:
                    raise _error(
                        error_cls,
                        "A leveled list can hold at most 255 entries in its count "
                        "byte; pass count explicitly.",
                        "invalid_value",
                        field="count",
                        entryCount=entry_count,
                    )
                final_count = entry_count
        chance_override = chance_value
        if chance_override is None and not has_lvld:
            chance_override = 0
        flags_override = flag_value
        if flags_override is None and not has_lvlf:
            flags_override = 0
        global_raw = (
            resolver.encode(global_canonical)
            if global_canonical is not None
            else None
        )
        for signature_bytes, payload in template_subs:
            if signature_bytes in (b"LVLO", b"COED"):
                if entries is None:
                    preserved_template_subs.append(
                        (signature_bytes, bytes(payload))
                    )
            elif signature_bytes == b"LVLD":
                if chance_override is None:
                    preserved_template_subs.append(
                        (signature_bytes, bytes(payload))
                    )
            elif signature_bytes == b"LVLF":
                if flags_override is None:
                    preserved_template_subs.append(
                        (signature_bytes, bytes(payload))
                    )
            elif signature_bytes == b"LVLG":
                if global_raw is None:
                    preserved_template_subs.append(
                        (signature_bytes, bytes(payload))
                    )
            elif signature_bytes == b"LLCT":
                if final_count is None:
                    preserved_template_subs.append(
                        (signature_bytes, bytes(payload))
                    )
            elif signature_bytes == b"EDID" and editor_id is not None:
                continue
            else:
                preserved_template_subs.append(
                    (signature_bytes, bytes(payload))
                )
        raw_subrecords = _rebuild_leveled_subrecords(
            template_subs,
            entry_subs,
            signature=final_signature,
            chance_none=chance_override,
            flags_value=flags_override,
            count_value=final_count,
            global_raw=global_raw,
            error_cls=error_cls,
        )
        _check_template_preserved(
            template_info,
            preserved_template_subs,
            final_masters=final_masters,
            target_name=target_name,
            error_cls=error_cls,
        )
    else:
        final_count, _auto_count = _normalize_leveled_count(
            count, parsed_entries, error_cls=error_cls
        )
        chance = 0 if chance_value is None else chance_value
        final_flags = 0 if flag_value is None else int(flag_value)
        raw_subrecords = [
            (b"OBND", _OBND_ZERO),
            (b"LVLD", bytes([chance])),
            (b"LVLF", bytes([final_flags])),
        ]
        if global_canonical is not None:
            raw_subrecords.append(
                (b"LVLG", struct.pack("<I", resolver.encode(global_canonical)))
            )
        raw_subrecords.append((b"LLCT", bytes([final_count])))
        for entry in parsed_entries:
            raw_subrecords.extend(_encode_leveled_entry(entry, resolver))

    def build_report(
        final_subs: list[tuple[bytes, bytes]],
        identity: dict[str, Any],
        final_masters: list[str],
        _raw_form_id: int,
    ) -> dict[str, Any]:
        parsed = _parse_leveled_subrecords(
            final_subs,
            final_masters,
            target_name,
            signature=final_signature,
        )
        report = {
            "kind": LEVELED_SIGNATURES[final_signature],
            "entries": parsed["entries"],
            "count": parsed["count"],
            "declaredCount": parsed["declaredCount"],
            "chanceNone": parsed["chanceNone"],
            "flags": parsed["flags"],
            "flagNames": parsed["flagNames"],
            "templateFlags": parsed["templateFlags"],
            "templateFlagNames": parsed["templateFlagNames"],
            "global": parsed["global"],
            "source": "template" if template_info is not None else "raw",
            "template": _template_brief(template_info),
        }
        change = _entry_change_summary(
            [], parsed["entries"], leveled=True, label="entries"
        )
        report["changes"] = change
        report["entryChanges"] = change
        summary_text = (
            f"Leveled list {final_signature} {_record_label(identity)} with "
            f"{len(parsed['entries'])} entries, count {parsed['count']}, "
            f"chance none {parsed['chanceNone']}, flags {parsed['flags']}"
            f"{' (' + ', '.join(parsed['flagNames']) + ')' if parsed['flagNames'] else ''}."
        )
        if change["summary"]:
            summary_text += f" Changes: {'; '.join(change['summary'])}."
        report["summaryText"] = summary_text
        return report

    return _create_authored_record(
        target_path=target_path,
        target_name=target_name,
        existing_plan=existing_plan,
        base_bytes=base_bytes,
        base_masters=base_masters,
        prior_operations=prior_operations,
        allocations=allocations,
        symbolic_refs=symbolic_refs,
        metadata=metadata,
        resolver=resolver,
        raw_subrecords=raw_subrecords,
        signature=final_signature,
        editor_id=editor_id,
        form_id=form_id,
        symbol=symbol,
        preview_key="leveledList",
        action="leveled_list_create",
        kind="leveled_list_create",
        report_builder=build_report,
        apply=apply,
        force=force,
        home=home,
        workspace=workspace,
        error_cls=error_cls,
        template_info=template_info,
    )


def _target_spec_for_edit(
    target: str | Path,
    record: Any,
    *,
    expected_signatures: tuple[str, ...],
    plan_id: str | None,
    allow_official_master: bool,
    home: str | Path | None,
    workspace: str | Path | None,
    error_cls: type[AuthoringError],
) -> dict[str, Any]:
    target_path = _check_target(
        target,
        workspace=workspace,
        allow_official_master=allow_official_master,
        error_cls=error_cls,
    )
    target_name = target_path.name
    existing_plan = None
    if plan_id is not None:
        existing_plan = load_pending_plan(
            plan_id, target_path=target_path, home=home, workspace=workspace
        )
        current_bytes = read_draft(existing_plan)
        prior_operations = copy.deepcopy(
            list(existing_plan.get("operations") or [])
        )
        allocations = copy.deepcopy(
            list(existing_plan.get("formIdAllocations") or [])
        )
        symbolic_refs = copy.deepcopy(
            list(existing_plan.get("symbolicReferences") or [])
        )
        metadata = copy.deepcopy(dict(existing_plan.get("metadata") or {}))
    else:
        current_bytes = target_path.read_bytes()
        prior_operations = []
        allocations = []
        symbolic_refs = []
        metadata = {}
    base_masters = _masters_of(current_bytes, target_name)
    plugin = _field_edit._open_plugin(current_bytes, target_name)
    try:
        found = _field_edit._find_record(plugin, record)
        raw_form_id = int(found.form_id)
        signature = bytes(found.signature).decode("ascii", "replace")
        identity = _field_edit._record_summary(found, target_name)
        subrecords = [
            (
                bytes(found.subrecord_at(index).signature),
                bytes(found.subrecord_at(index).raw_bytes),
            )
            for index in range(int(found.subrecord_count()))
        ]
    finally:
        try:
            plugin.close()
        except Exception:
            pass
    if signature not in expected_signatures:
        allowed = ", ".join(expected_signatures)
        raise _error(
            error_cls,
            f"Record {record!r} is {signature} {hex32(raw_form_id)}, not a "
            f"{allowed} record.",
            "invalid_record_signature",
            record=record,
            signature=signature,
            formId=hex32(raw_form_id),
            allowedSignatures=list(expected_signatures),
        )
    return {
        "target_path": target_path,
        "target_name": target_name,
        "existing_plan": existing_plan,
        "current_bytes": current_bytes,
        "prior_operations": prior_operations,
        "allocations": allocations,
        "symbolic_refs": symbolic_refs,
        "metadata": metadata,
        "base_masters": base_masters,
        "raw_form_id": raw_form_id,
        "signature": signature,
        "identity": identity,
        "subrecords": subrecords,
    }


def _stage_edit(
    *,
    target_path: Path,
    target_name: str,
    existing_plan: dict[str, Any] | None,
    final_draft: bytes,
    final_masters: list[str],
    base_masters: list[str],
    added_masters: list[str],
    remapped: list[dict[str, Any]],
    prior_operations: list[Any],
    allocations: list[Any],
    symbolic_refs: list[Any],
    usage_list: list[dict[str, Any]],
    metadata: dict[str, Any],
    report: dict[str, Any],
    preview_key: str,
    operation_entry: dict[str, Any],
    identity: dict[str, Any],
    raw_form_id: int,
    schema_findings: list[dict[str, Any]],
    schema_warnings: list[str],
    schema_decoded: bool,
    schema_error: str | None,
    kind: str,
    action: str,
    apply: bool,
    force: bool,
    home: str | Path | None,
    workspace: str | Path | None,
) -> dict[str, Any]:
    _field_edit._append_symbol_references(symbolic_refs, usage_list, kind=kind)
    metadata = dict(metadata)
    metadata[preview_key] = report
    report["schemaDecoded"] = schema_decoded
    report["schemaError"] = schema_error
    report["schemaWarnings"] = schema_warnings
    report["schemaFindings"] = schema_findings

    def decorate(preview: dict[str, Any], combined: dict[str, Any]) -> None:
        report["validation"] = combined
        preview[preview_key] = report
        preview["entryChanges"] = report.get("changes")
        if "source" in report:
            preview["source"] = report["source"]
            preview["mode"] = report["source"]
        if "template" in report:
            preview["template"] = report["template"]
        original_summary = str(preview.get("summary") or "")
        preview["summary"] = f"{original_summary} {report['summaryText']}".strip()
        preview["validation"] = combined

    if existing_plan is not None:
        plan_identifier = str(existing_plan["planId"])
        combined_operations = list(prior_operations) + [operation_entry]
        result = append_plan_step(
            plan_identifier,
            target_path=target_path,
            draft_bytes=final_draft,
            operations=combined_operations,
            masters=final_masters,
            form_id_allocations=allocations,
            symbolic_references=symbolic_refs,
            metadata=metadata,
            extra_findings=schema_findings,
            preview_update=decorate,
            home=home,
            workspace=workspace,
            apply=apply,
            force=force,
        )
        if apply:
            result = dict(result)
            result["validation"] = dict(report.get("validation") or result.get("validation") or {})
    else:
        plan = create_plan(
            target_path,
            draft_bytes=final_draft,
            operations=[operation_entry],
            masters=final_masters,
            form_id_allocations=allocations,
            symbolic_references=symbolic_refs,
            metadata=metadata,
            home=home,
            workspace=workspace,
        )
        plan_identifier = str(plan["planId"])
        base_findings = list((plan.get("validation") or {}).get("findings") or [])
        combined_validation = validation_result(base_findings + schema_findings)
        preview = dict(plan.get("preview") or {})
        decorate(preview, combined_validation)
        updated = update_plan(
            plan_identifier,
            preview=preview,
            validation=combined_validation,
            metadata=metadata,
            home=home,
        )
        if apply:
            applied = apply_plan(
                plan_identifier,
                home=home,
                workspace=workspace,
                force=force,
            )
            try:
                update_plan(
                    plan_identifier,
                    validation=combined_validation,
                    metadata=metadata,
                    home=home,
                )
            except Exception:
                pass
            applied["validation"] = combined_validation
            result = applied
        else:
            result = updated

    result = dict(result)
    result.update(
        {
            "action": action,
            "targetPath": str(target_path),
            "plugin": target_name,
            "record": identity,
            "signature": identity["signature"],
            "formId": hex32(raw_form_id),
            "rawFormId": raw_form_id,
            "editorId": identity.get("editorId"),
            "mastersBefore": list(base_masters),
            "mastersAfter": list(final_masters),
            "addedMasters": list(added_masters),
            "remappedSelfRecords": list(remapped),
            "formIdAllocations": copy.deepcopy(
                list(
                    result.get("formIdAllocations")
                    if result.get("formIdAllocations") is not None
                    else allocations
                )
            ),
            "symbolicReferences": copy.deepcopy(
                list(
                    result.get("symbolicReferences")
                    if result.get("symbolicReferences") is not None
                    else symbolic_refs
                )
            ),
            "schemaDecoded": schema_decoded,
            "schemaError": schema_error,
            "schemaWarnings": schema_warnings,
            "schemaFindings": schema_findings,
            "entryChanges": report.get("changes"),
            preview_key: report,
        }
    )
    return result


def container_edit(
    target: str | Path,
    record: Any,
    *,
    items: Any = None,
    add_items: Any = None,
    remove_items: Any = None,
    remove_indices: Any = None,
    count: Any = None,
    weight: Any = None,
    flags: Any = None,
    template_flags: Any = None,
    plan_id: str | None = None,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    resolve_form_id: Callable[[Any], Any] | None = None,
    lookup_record: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Edit an existing CONT container's items, counts, flags, or weight.

    Pass items to replace the full ordered list, or add_items, remove_items,
    and remove_indices to modify existing entries in place. Removing by
    reference requires the reference to resolve. Pass count to override the
    COCT count, weight to set DATA weight, and flags or template_flags to set
    DATA flags. The default previews the entry changes and validation findings
    without writing; apply=True applies the plan once.
    """
    error_cls = ContainerAuthoringError
    _validate_apply_flags(apply, force, allow_official_master, error_cls)
    if (
        items is not None
        and (
            add_items is not None
            or remove_items is not None
            or remove_indices is not None
        )
    ):
        raise _error(
            error_cls,
            "Use items alone to replace the list, or add_items/remove_items/"
            "remove_indices to modify existing items.",
            "conflicting_edits",
        )
    flag_changed = flags is not None or template_flags is not None
    flag_value = _resolve_flags_argument(flags, template_flags, "container", error_cls)
    weight_value = (
        _float_value(weight, label="weight", error_cls=error_cls)
        if weight is not None
        else None
    )
    entries_touched = (
        items is not None
        or add_items is not None
        or remove_items is not None
        or remove_indices is not None
    )
    if (
        not entries_touched
        and count is None
        and weight_value is None
        and not flag_changed
    ):
        raise _error(
            error_cls,
            "No container edits were requested.",
            "invalid_edit",
        )
    if add_items is not None and not isinstance(add_items, (list, tuple)):
        raise _error(
            error_cls,
            "add_items must be a list of item references or objects.",
            "invalid_items",
        )
    if remove_items is not None and not isinstance(remove_items, (list, tuple)):
        raise _error(
            error_cls,
            "remove_items must be a list of item references.",
            "invalid_items",
        )
    if remove_indices is not None and not isinstance(remove_indices, (list, tuple)):
        raise _error(
            error_cls,
            "remove_indices must be a list of zero-based item indices.",
            "invalid_index",
        )

    spec = _target_spec_for_edit(
        target,
        record,
        expected_signatures=(CONTAINER_SIGNATURE,),
        plan_id=plan_id,
        allow_official_master=allow_official_master,
        home=home,
        workspace=workspace,
        error_cls=error_cls,
    )
    target_path = spec["target_path"]
    target_name = spec["target_name"]
    lookup = resolve_form_id or lookup_record
    base_masters = spec["base_masters"]
    resolver = _AuthoringResolver(
        draft_bytes=spec["current_bytes"],
        target_name=target_name,
        base_masters=base_masters,
        symbolic_refs=spec["symbolic_refs"],
        lookup=lookup,
        error_cls=error_cls,
    )
    replace_specs = (
        _parse_container_items(items, resolver, error_cls=error_cls)
        if items is not None
        else None
    )
    add_specs = (
        _parse_container_items(add_items, resolver, error_cls=error_cls)
        if add_items is not None
        else []
    )
    remove_canonicals = [
        resolver.resolve(value) for value in (remove_items or [])
    ]
    bad_indices: list[Any] = []
    for value in remove_indices or []:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            bad_indices.append(value)
    if bad_indices:
        raise _error(
            error_cls,
            "remove_indices entries must be nonnegative integers.",
            "invalid_index",
            indices=bad_indices,
        )
    resolver.finalize()
    final_masters = resolver.final_masters
    added_masters = resolver.added_masters

    before_parsed = _parse_container_subrecords(
        spec["subrecords"], base_masters, target_name
    )
    base_plugin = _records.parse_plugin_bytes(
        spec["current_bytes"], name=target_name
    )
    old_raw_form_id = int(spec["raw_form_id"])
    target_record = next(
        record_obj
        for record_obj in _records._iter_records(base_plugin.children)
        if record_obj.form_id == old_raw_form_id
        and record_obj.signature == CONTAINER_SIGNATURE.encode("ascii")
    )
    old_self = len(base_masters)
    new_self = len(final_masters)
    remapped = _remap_self_slot_safe(
        base_plugin,
        old_self=old_self,
        new_self=new_self,
        target_name=target_name,
        target_bytes=spec["current_bytes"],
    )
    if added_masters:
        _records._set_masters(base_plugin, final_masters)
    current_subs = _records._record_subrecords(target_record)

    existing_raw = _extract_container_raw_entries(current_subs)
    if replace_specs is not None:
        desired_entries: list[dict[str, Any]] = list(replace_specs)
        preserved_raw: list[dict[str, Any]] = []
    else:
        preserved_raw = list(existing_raw)
        remove_raw_ids = {resolver.encode(item) for item in remove_canonicals}
        if remove_indices:
            for value in sorted(set(remove_indices), reverse=True):
                if value >= len(preserved_raw):
                    raise _error(
                        error_cls,
                        f"remove_indices index {value} is out of range for "
                        f"{len(preserved_raw)} existing item(s).",
                        "invalid_index",
                        index=value,
                        count=len(preserved_raw),
                    )
                del preserved_raw[value]
        if remove_raw_ids:
            found_removals: set[int] = set()
            kept: list[dict[str, Any]] = []
            for raw_entry in preserved_raw:
                if raw_entry["rawFormId"] in remove_raw_ids:
                    found_removals.add(raw_entry["rawFormId"])
                else:
                    kept.append(raw_entry)
            missing = sorted(remove_raw_ids - found_removals)
            if missing:
                raise _error(
                    error_cls,
                    "remove_items references record(s) that are not present in this "
                    f"container: {', '.join(hex32(item) for item in missing)}.",
                    "entry_not_found",
                    missingFormIds=[hex32(item) for item in missing],
                )
            preserved_raw = kept
        desired_entries = list(add_specs)

    new_entry_subs: list[tuple[bytes, bytes]] = []
    for raw_entry in preserved_raw:
        new_entry_subs.extend(
            (sig, bytes(payload)) for sig, payload in raw_entry["payloads"]
        )
    for entry in desired_entries:
        new_entry_subs.extend(_encode_container_entry(entry, resolver))

    items_changed = entries_touched
    final_count = (
        _normalize_container_count(count, [], error_cls=error_cls)
        if count is not None
        else None
    )
    if final_count is None and items_changed:
        final_count = len(preserved_raw) + len(desired_entries)
    elif final_count is None and count is None:
        final_count = None

    new_subs = _rebuild_container_subrecords(
        current_subs,
        new_entry_subs,
        flags_value=flag_value if flag_changed else None,
        weight_value=weight_value,
        final_count=final_count,
        error_cls=error_cls,
    )
    target_record.data = _new_records._build_record_payload(new_subs)
    target_record.flags = int(target_record.flags) & ~COMPRESSED_FLAG
    _records._set_num_records(base_plugin)
    final_draft = base_plugin.to_bytes()
    final_raw_form_id = int(target_record.form_id)

    final_subs, final_identity = _read_record_subrecords(
        final_draft, target_name, final_raw_form_id
    )
    after_parsed = _parse_container_subrecords(
        final_subs, final_masters, target_name
    )
    schema_decoded, schema_error, schema_warnings, schema_findings = (
        _schema_findings_for(
            final_draft, target_name, final_raw_form_id, final_identity
        )
    )
    change = _entry_change_summary(
        before_parsed["items"], after_parsed["items"], leveled=False, label="items"
    )
    changes_summary: list[str] = list(change["summary"])
    if before_parsed["flags"] != after_parsed["flags"]:
        changes_summary.append(
            f"flags {before_parsed['flags']} -> {after_parsed['flags']}"
        )
    if before_parsed["weight"] != after_parsed["weight"]:
        changes_summary.append(
            f"weight {before_parsed['weight']} -> {after_parsed['weight']}"
        )
    if before_parsed["count"] != after_parsed["count"]:
        changes_summary.append(
            f"count {before_parsed['count']} -> {after_parsed['count']}"
        )
    change["summary"] = changes_summary
    change["fields"] = {
        "flags": {"before": before_parsed["flags"], "after": after_parsed["flags"]},
        "weight": {"before": before_parsed["weight"], "after": after_parsed["weight"]},
        "count": {"before": before_parsed["count"], "after": after_parsed["count"]},
    }
    report = {
        "action": "container_edit",
        "targetPath": str(target_path),
        "plugin": target_name,
        "record": final_identity,
        "signature": CONTAINER_SIGNATURE,
        "formId": hex32(final_raw_form_id),
        "rawFormId": final_raw_form_id,
        "editorId": final_identity.get("editorId"),
        "items": after_parsed["items"],
        "itemsBefore": before_parsed["items"],
        "count": after_parsed["count"],
        "declaredCount": after_parsed["declaredCount"],
        "weight": after_parsed["weight"],
        "flags": after_parsed["flags"],
        "flagNames": after_parsed["flagNames"],
        "templateFlags": after_parsed["templateFlags"],
        "templateFlagNames": after_parsed["templateFlagNames"],
        "changes": change,
        "entryChanges": change,
        "changed": bool(changes_summary) or (
            [sig for sig, _ in final_subs] != [sig for sig, _ in current_subs]
        ),
        "summaryText": (
            f"Edit {CONTAINER_SIGNATURE} {_record_label(final_identity)}"
            f"{': ' + '; '.join(changes_summary) if changes_summary else ': no visible change'}."
        ),
    }
    metadata = spec["metadata"]
    if added_masters:
        _new_records._remap_plan_entries(
            spec["allocations"],
            spec["symbolic_refs"],
            spec["prior_operations"],
            old_self,
            new_self,
        )
    operation_entry = {
        "op": "container_edit",
        "signature": CONTAINER_SIGNATURE,
        "formId": hex32(final_raw_form_id),
        "rawFormId": final_raw_form_id,
        "origin": target_name,
        "editorId": final_identity.get("editorId"),
        "changes": changes_summary,
        "summary": report["summaryText"],
    }
    return _stage_edit(
        target_path=target_path,
        target_name=target_name,
        existing_plan=spec["existing_plan"],
        final_draft=final_draft,
        final_masters=final_masters,
        base_masters=base_masters,
        added_masters=added_masters,
        remapped=remapped,
        prior_operations=spec["prior_operations"],
        allocations=spec["allocations"],
        symbolic_refs=spec["symbolic_refs"],
        usage_list=resolver.usage_list,
        metadata=metadata,
        report=report,
        preview_key="container",
        operation_entry=operation_entry,
        identity=final_identity,
        raw_form_id=final_raw_form_id,
        schema_findings=schema_findings,
        schema_warnings=schema_warnings,
        schema_decoded=schema_decoded,
        schema_error=schema_error,
        kind="container_edit",
        action="container_edit",
        apply=apply,
        force=force,
        home=home,
        workspace=workspace,
    )


def _with_container_name(
    subrecords: list[tuple[bytes, bytes]], payload: bytes
) -> list[tuple[bytes, bytes]]:
    """Replace or insert a CONT FULL subrecord in schema order."""
    updated: list[tuple[bytes, bytes]] = []
    replaced = False
    for signature, item_payload in subrecords:
        if signature == b"FULL":
            if not replaced:
                updated.append((b"FULL", bytes(payload)))
                replaced = True
            continue
        updated.append((signature, bytes(item_payload)))
    if not replaced:
        insert_at = next(
            (
                index
                for index, (signature, _payload) in enumerate(updated)
                if signature in (b"MODL", b"MODS")
            ),
            None,
        )
        if insert_at is None:
            insert_at = next(
                (
                    index + 1
                    for index, (signature, _payload) in enumerate(updated)
                    if signature == b"OBND"
                ),
                None,
            )
        if insert_at is None:
            insert_at = next(
                (
                    index + 1
                    for index, (signature, _payload) in enumerate(updated)
                    if signature == b"EDID"
                ),
                0,
            )
        updated.insert(insert_at, (b"FULL", bytes(payload)))
    return updated


def _rebuild_container_subrecords(
    subrecords: list[tuple[bytes, bytes]],
    entry_subrecords: list[tuple[bytes, bytes]],
    *,
    flags_value: int | None,
    weight_value: float | None,
    final_count: int | None,
    error_cls: type[AuthoringError],
) -> list[tuple[bytes, bytes]]:
    cleaned: list[tuple[bytes, bytes]] = []
    insert_at: int | None = None
    for signature, payload in subrecords:
        if signature in (b"CNTO", b"COED"):
            if insert_at is None:
                insert_at = len(cleaned)
            continue
        cleaned.append((signature, bytes(payload)))
    if insert_at is None:
        data_index = next(
            (i for i, (sig, _) in enumerate(cleaned) if sig == b"DATA"),
            None,
        )
        coct_index = next(
            (i for i, (sig, _) in enumerate(cleaned) if sig == b"COCT"),
            None,
        )
        if data_index is not None:
            insert_at = data_index
        elif coct_index is not None:
            insert_at = coct_index + 1
        else:
            insert_at = len(cleaned)

    if final_count is not None:
        coct_index = next(
            (i for i, (sig, _) in enumerate(cleaned) if sig == b"COCT"),
            None,
        )
        if coct_index is not None:
            cleaned[coct_index] = (b"COCT", struct.pack("<I", int(final_count)))
        else:
            cleaned.insert(insert_at, (b"COCT", struct.pack("<I", int(final_count))))
            insert_at += 1

    cleaned[insert_at:insert_at] = entry_subrecords

    data_index = next(
        (i for i, (sig, _) in enumerate(cleaned) if sig == b"DATA"),
        None,
    )
    if data_index is not None:
        old_payload = cleaned[data_index][1]
        old_flags = old_payload[0] if len(old_payload) >= 1 else 0
        old_weight = (
            struct.unpack_from("<f", old_payload, 1)[0]
            if len(old_payload) >= 5
            else 0.0
        )
        new_flags = old_flags if flags_value is None else flags_value
        new_weight = old_weight if weight_value is None else weight_value
        if flags_value is not None or weight_value is not None:
            cleaned[data_index] = (
                b"DATA",
                struct.pack("<Bf", int(new_flags) & 0xFF, float(new_weight)),
            )
    elif flags_value is not None or weight_value is not None:
        new_flags = 0 if flags_value is None else int(flags_value)
        new_weight = 0.0 if weight_value is None else float(weight_value)
        insert_index = len(cleaned)
        for index, (sig, _) in enumerate(cleaned):
            if sig in (b"SNAM", b"QNAM"):
                insert_index = index
                break
        cleaned.insert(
            insert_index,
            (b"DATA", struct.pack("<Bf", new_flags & 0xFF, new_weight)),
        )
    return cleaned


def _rebuild_leveled_subrecords(
    subrecords: list[tuple[bytes, bytes]],
    entry_subrecords: list[tuple[bytes, bytes]],
    *,
    signature: str,
    chance_none: int | None,
    flags_value: int | None,
    count_value: int | None,
    global_raw: int | None,
    error_cls: type[AuthoringError],
) -> list[tuple[bytes, bytes]]:
    cleaned: list[tuple[bytes, bytes]] = []
    insert_at: int | None = None
    for sub_signature, payload in subrecords:
        if sub_signature in (b"LVLO", b"COED"):
            if insert_at is None:
                insert_at = len(cleaned)
            continue
        cleaned.append((sub_signature, bytes(payload)))
    if insert_at is None:
        insert_at = len(cleaned)

    def set_or_insert(
        sub_signature: bytes,
        payload: bytes,
        *,
        before_entries: bool = False,
    ) -> None:
        nonlocal insert_at
        index = next(
            (i for i, (sig, _) in enumerate(cleaned) if sig == sub_signature),
            None,
        )
        if index is not None:
            cleaned[index] = (sub_signature, payload)
            return
        if before_entries:
            cleaned.insert(insert_at, (sub_signature, payload))
            insert_at += 1
        else:
            cleaned.append((sub_signature, payload))

    if chance_none is not None:
        set_or_insert(b"LVLD", bytes([int(chance_none) & 0xFF]))
    if flags_value is not None:
        set_or_insert(b"LVLF", bytes([int(flags_value) & 0xFF]))
    if global_raw is not None and signature in ("LVLI", "LVLN"):
        set_or_insert(b"LVLG", struct.pack("<I", int(global_raw) & 0xFFFFFFFF))
    if count_value is not None:
        set_or_insert(b"LLCT", bytes([int(count_value) & 0xFF]))

    # Recompute insertion point after field changes: entries go after the last
    # header subrecord (LVLD/LVLF/LVLG/LLCT) and before any trailing unknown data.
    if insert_at is None:
        insert_at = len(cleaned)
    last_header = -1
    for index, (sig, _) in enumerate(cleaned):
        if sig in (b"LVLD", b"LVLF", b"LVLG", b"LLCT"):
            last_header = index
    if last_header >= 0:
        insert_at = last_header + 1
    cleaned[insert_at:insert_at] = entry_subrecords
    return cleaned


def leveled_list_edit(
    target: str | Path,
    record: Any,
    *,
    entries: Any = None,
    add_entries: Any = None,
    remove_entries: Any = None,
    remove_indices: Any = None,
    chance_none: Any = None,
    count: Any = None,
    flags: Any = None,
    template_flags: Any = None,
    global_value: Any = None,
    plan_id: str | None = None,
    apply: bool = False,
    force: bool = False,
    allow_official_master: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    resolve_form_id: Callable[[Any], Any] | None = None,
    lookup_record: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Edit an existing LVLI, LVLN, or LVSP leveled list in place.

    Pass entries to replace the full ordered list, or add_entries,
    remove_entries, and remove_indices to modify existing entries. chance_none
    sets Chance None, count overrides LLCT, flags or template_flags set the
    template flags byte, and global_value sets LVLG for LVLI and LVLN. The
    default previews entry changes and validation findings without writing;
    apply=True applies the plan once.
    """
    error_cls = LeveledListAuthoringError
    _validate_apply_flags(apply, force, allow_official_master, error_cls)
    if (
        entries is not None
        and (
            add_entries is not None
            or remove_entries is not None
            or remove_indices is not None
        )
    ):
        raise _error(
            error_cls,
            "Use entries alone to replace the list, or add_entries/remove_entries/"
            "remove_indices to modify existing entries.",
            "conflicting_edits",
        )
    flag_changed = flags is not None or template_flags is not None
    if chance_none is not None:
        chance_value = _int_value(
            chance_none,
            label="chance_none",
            minimum=0,
            maximum=100,
            error_cls=error_cls,
        )
    else:
        chance_value = None
    if count is not None:
        count_value = _int_value(
            count,
            label="count",
            minimum=0,
            maximum=0xFF,
            error_cls=error_cls,
        )
    else:
        count_value = None
    entries_touched = (
        entries is not None
        or add_entries is not None
        or remove_entries is not None
        or remove_indices is not None
    )
    if (
        not entries_touched
        and chance_value is None
        and count_value is None
        and not flag_changed
        and global_value is None
    ):
        raise _error(
            error_cls,
            "No leveled list edits were requested.",
            "invalid_edit",
        )
    if add_entries is not None and not isinstance(add_entries, (list, tuple)):
        raise _error(
            error_cls,
            "add_entries must be a list of entry references or objects.",
            "invalid_entries",
        )
    if remove_entries is not None and not isinstance(remove_entries, (list, tuple)):
        raise _error(
            error_cls,
            "remove_entries must be a list of entry references.",
            "invalid_entries",
        )
    if remove_indices is not None and not isinstance(remove_indices, (list, tuple)):
        raise _error(
            error_cls,
            "remove_indices must be a list of zero-based entry indices.",
            "invalid_index",
        )

    spec = _target_spec_for_edit(
        target,
        record,
        expected_signatures=tuple(LEVELED_SIGNATURES),
        plan_id=plan_id,
        allow_official_master=allow_official_master,
        home=home,
        workspace=workspace,
        error_cls=error_cls,
    )
    target_path = spec["target_path"]
    target_name = spec["target_name"]
    signature = spec["signature"]
    lookup = resolve_form_id or lookup_record
    base_masters = spec["base_masters"]
    flag_value = (
        _resolve_flags_argument(flags, template_flags, signature, error_cls)
        if flag_changed
        else None
    )
    if global_value is not None and signature not in ("LVLI", "LVLN"):
        raise _error(
            error_cls,
            "Leveled spell lists do not have a Global field.",
            "invalid_value",
            field="global_value",
        )
    resolver = _AuthoringResolver(
        draft_bytes=spec["current_bytes"],
        target_name=target_name,
        base_masters=base_masters,
        symbolic_refs=spec["symbolic_refs"],
        lookup=lookup,
        error_cls=error_cls,
    )
    replace_specs = (
        _parse_leveled_entries(
            entries,
            resolver,
            signature=signature,
            error_cls=error_cls,
        )
        if entries is not None
        else None
    )
    add_specs = (
        _parse_leveled_entries(
            add_entries,
            resolver,
            signature=signature,
            error_cls=error_cls,
        )
        if add_entries is not None
        else []
    )
    remove_canonicals = [
        resolver.resolve(value) for value in (remove_entries or [])
    ]
    bad_indices: list[Any] = []
    for value in remove_indices or []:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            bad_indices.append(value)
    if bad_indices:
        raise _error(
            error_cls,
            "remove_indices entries must be nonnegative integers.",
            "invalid_index",
            indices=bad_indices,
        )
    global_canonical = None
    if global_value is not None:
        global_canonical = resolver.resolve(global_value)
    resolver.finalize()
    final_masters = resolver.final_masters
    added_masters = resolver.added_masters

    before_parsed = _parse_leveled_subrecords(
        spec["subrecords"],
        base_masters,
        target_name,
        signature=signature,
    )
    base_plugin = _records.parse_plugin_bytes(
        spec["current_bytes"], name=target_name
    )
    old_raw_form_id = int(spec["raw_form_id"])
    target_record = next(
        record_obj
        for record_obj in _records._iter_records(base_plugin.children)
        if record_obj.form_id == old_raw_form_id
        and record_obj.signature == signature.encode("ascii")
    )
    old_self = len(base_masters)
    new_self = len(final_masters)
    remapped = _remap_self_slot_safe(
        base_plugin,
        old_self=old_self,
        new_self=new_self,
        target_name=target_name,
        target_bytes=spec["current_bytes"],
    )
    if added_masters:
        _records._set_masters(base_plugin, final_masters)
    current_subs = _records._record_subrecords(target_record)

    existing_raw = _extract_leveled_raw_entries(
        current_subs, signature=signature
    )
    if replace_specs is not None:
        desired_entries: list[dict[str, Any]] = list(replace_specs)
        preserved_raw: list[dict[str, Any]] = []
    else:
        preserved_raw = list(existing_raw)
        remove_raw_ids = {resolver.encode(item) for item in remove_canonicals}
        if remove_indices:
            for value in sorted(set(remove_indices), reverse=True):
                if value >= len(preserved_raw):
                    raise _error(
                        error_cls,
                        f"remove_indices index {value} is out of range for "
                        f"{len(preserved_raw)} existing entries.",
                        "invalid_index",
                        index=value,
                        count=len(preserved_raw),
                    )
                del preserved_raw[value]
        if remove_raw_ids:
            found_removals: set[int] = set()
            kept: list[dict[str, Any]] = []
            for raw_entry in preserved_raw:
                if raw_entry["rawFormId"] in remove_raw_ids:
                    found_removals.add(raw_entry["rawFormId"])
                else:
                    kept.append(raw_entry)
            missing = sorted(remove_raw_ids - found_removals)
            if missing:
                raise _error(
                    error_cls,
                    "remove_entries references record(s) that are not present in this "
                    f"leveled list: {', '.join(hex32(item) for item in missing)}.",
                    "entry_not_found",
                    missingFormIds=[hex32(item) for item in missing],
                )
            preserved_raw = kept
        desired_entries = list(add_specs)

    new_entry_subs: list[tuple[bytes, bytes]] = []
    for raw_entry in preserved_raw:
        new_entry_subs.extend(
            (sig, bytes(payload)) for sig, payload in raw_entry["payloads"]
        )
    for entry in desired_entries:
        new_entry_subs.extend(_encode_leveled_entry(entry, resolver))

    final_count = count_value
    if final_count is None and entries_touched:
        total = len(preserved_raw) + len(desired_entries)
        if total > 0xFF:
            raise _error(
                error_cls,
                "A leveled list can hold at most 255 entries in its count byte; pass count explicitly.",
                "invalid_value",
                field="count",
                entryCount=total,
            )
        final_count = total
    global_raw = (
        resolver.encode(global_canonical)
        if global_canonical is not None
        else None
    )
    new_subs = _rebuild_leveled_subrecords(
        current_subs,
        new_entry_subs,
        signature=signature,
        chance_none=chance_value,
        flags_value=flag_value,
        count_value=final_count,
        global_raw=global_raw,
        error_cls=error_cls,
    )
    target_record.data = _new_records._build_record_payload(new_subs)
    target_record.flags = int(target_record.flags) & ~COMPRESSED_FLAG
    _records._set_num_records(base_plugin)
    final_draft = base_plugin.to_bytes()
    final_raw_form_id = int(target_record.form_id)

    final_subs, final_identity = _read_record_subrecords(
        final_draft, target_name, final_raw_form_id
    )
    after_parsed = _parse_leveled_subrecords(
        final_subs,
        final_masters,
        target_name,
        signature=signature,
    )
    schema_decoded, schema_error, schema_warnings, schema_findings = (
        _schema_findings_for(
            final_draft, target_name, final_raw_form_id, final_identity
        )
    )
    change = _entry_change_summary(
        before_parsed["entries"],
        after_parsed["entries"],
        leveled=True,
        label="entries",
    )
    changes_summary: list[str] = list(change["summary"])
    if before_parsed["chanceNone"] != after_parsed["chanceNone"]:
        changes_summary.append(
            f"chanceNone {before_parsed['chanceNone']} -> {after_parsed['chanceNone']}"
        )
    if before_parsed["flags"] != after_parsed["flags"]:
        changes_summary.append(
            f"flags {before_parsed['flags']} -> {after_parsed['flags']}"
        )
    if before_parsed["count"] != after_parsed["count"]:
        changes_summary.append(
            f"count {before_parsed['count']} -> {after_parsed['count']}"
        )
    if before_parsed["global"] != after_parsed["global"]:
        changes_summary.append("global updated")
    change["summary"] = changes_summary
    change["fields"] = {
        "chanceNone": {
            "before": before_parsed["chanceNone"],
            "after": after_parsed["chanceNone"],
        },
        "flags": {
            "before": before_parsed["flags"],
            "after": after_parsed["flags"],
        },
        "count": {
            "before": before_parsed["count"],
            "after": after_parsed["count"],
        },
        "global": {
            "before": before_parsed["global"],
            "after": after_parsed["global"],
        },
    }
    report = {
        "action": "leveled_list_edit",
        "targetPath": str(target_path),
        "plugin": target_name,
        "record": final_identity,
        "kind": LEVELED_SIGNATURES[signature],
        "signature": signature,
        "formId": hex32(final_raw_form_id),
        "rawFormId": final_raw_form_id,
        "editorId": final_identity.get("editorId"),
        "entries": after_parsed["entries"],
        "entriesBefore": before_parsed["entries"],
        "count": after_parsed["count"],
        "declaredCount": after_parsed["declaredCount"],
        "chanceNone": after_parsed["chanceNone"],
        "flags": after_parsed["flags"],
        "flagNames": after_parsed["flagNames"],
        "templateFlags": after_parsed["templateFlags"],
        "templateFlagNames": after_parsed["templateFlagNames"],
        "global": after_parsed["global"],
        "changes": change,
        "entryChanges": change,
        "changed": bool(changes_summary) or (
            [sig for sig, _ in final_subs] != [sig for sig, _ in current_subs]
        ),
        "summaryText": (
            f"Edit {signature} {_record_label(final_identity)}"
            f"{': ' + '; '.join(changes_summary) if changes_summary else ': no visible change'}."
        ),
    }
    metadata = spec["metadata"]
    if added_masters:
        _new_records._remap_plan_entries(
            spec["allocations"],
            spec["symbolic_refs"],
            spec["prior_operations"],
            old_self,
            new_self,
        )
    operation_entry = {
        "op": "leveled_list_edit",
        "signature": signature,
        "formId": hex32(final_raw_form_id),
        "rawFormId": final_raw_form_id,
        "origin": target_name,
        "editorId": final_identity.get("editorId"),
        "changes": changes_summary,
        "summary": report["summaryText"],
    }
    return _stage_edit(
        target_path=target_path,
        target_name=target_name,
        existing_plan=spec["existing_plan"],
        final_draft=final_draft,
        final_masters=final_masters,
        base_masters=base_masters,
        added_masters=added_masters,
        remapped=remapped,
        prior_operations=spec["prior_operations"],
        allocations=spec["allocations"],
        symbolic_refs=spec["symbolic_refs"],
        usage_list=resolver.usage_list,
        metadata=metadata,
        report=report,
        preview_key="leveledList",
        operation_entry=operation_entry,
        identity=final_identity,
        raw_form_id=final_raw_form_id,
        schema_findings=schema_findings,
        schema_warnings=schema_warnings,
        schema_decoded=schema_decoded,
        schema_error=schema_error,
        kind="leveled_list_edit",
        action="leveled_list_edit",
        apply=apply,
        force=force,
        home=home,
        workspace=workspace,
    )


__all__ = [
    "AuthoringError",
    "ContainerAuthoringError",
    "LeveledListAuthoringError",
    "CONTAINER_SIGNATURE",
    "LEVELED_SIGNATURES",
    "container_create",
    "container_edit",
    "leveled_list_create",
    "leveled_list_edit",
]
