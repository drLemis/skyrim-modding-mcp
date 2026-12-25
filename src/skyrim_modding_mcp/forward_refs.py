"""Forward FormID reference scanning for one record.

The scanner reads the winning record copy through bethkit. It collects typed
FormID values from schema-decoded fields and object values from the VMAD
subrecord, including script properties, quest alias objects, alias scripts,
and nested object arrays. Each occurrence becomes one compact output entry.
"""

from __future__ import annotations

import json
from typing import Any, Iterator

import bethkit as bk

from .engine import Engine, EngineError
from .ids import hex24, hex32, origin_of_raw
from .vmad import parse_vmad

VMAD_FIELD_NAMES = frozenset({"virtual machine adapter", "vmad"})
NO_ALIAS = 0xFFFF


def _collect_named_formids(
    value: Any,
    path: str,
    out: list[tuple[str, int]],
    depth: int = 0,
) -> None:
    """Append (field_path, raw_form_id) pairs for typed FormIDs in decoded fields."""
    if depth > 16:
        return
    if isinstance(value, bk.TypedFormId):
        raw_form_id = int(value.raw)
        if path and raw_form_id:
            out.append((path[:240], raw_form_id))
        return
    if isinstance(value, bk.NamedField):
        name = str(value.name)
        child_path = f"{path} / {name}" if path else name
        _collect_named_formids(value.value, child_path, out, depth + 1)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _collect_named_formids(item, path, out, depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            child_path = f"{path} / {key}" if path else str(key)
            _collect_named_formids(item, child_path, out, depth + 1)
        return
    if hasattr(value, "model_dump") and not isinstance(
        value, (str, int, float, bool, bytes, bytearray, type(None))
    ):
        try:
            _collect_named_formids(value.model_dump(), path, out, depth + 1)
        except Exception:
            pass


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _alias_value(value: Any) -> int | None:
    alias = _as_int(value.get("alias"), NO_ALIAS)
    if alias in (0, NO_ALIAS):
        return None
    return alias


def _collect_vmad_objects(
    value: Any,
    path: str,
    out: list[tuple[str, int, int | None]],
    depth: int = 0,
) -> None:
    """Append (path, raw_form_id, alias) for raw object values in a VMAD value."""
    if depth > 16:
        return
    if isinstance(value, dict):
        if "rawFormId" in value:
            raw_form_id = _as_int(value.get("rawFormId"))
            if raw_form_id:
                out.append((path[:240], raw_form_id, _alias_value(value)))
            return
        for key, item in value.items():
            child_path = f"{path} / {key}" if path else str(key)
            _collect_vmad_objects(item, child_path, out, depth + 1)
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _collect_vmad_objects(item, f"{path}[{index}]", out, depth + 1)


def _collect_vmad_scripts(
    scripts: Any,
    prefix: str,
    out: list[tuple[str, int, int | None]],
) -> None:
    for script in scripts or []:
        if not isinstance(script, dict):
            continue
        script_name = str(script.get("name") or "")
        base = f"{prefix} / {script_name}" if script_name else prefix
        for prop in script.get("properties") or []:
            if not isinstance(prop, dict):
                continue
            prop_name = str(prop.get("name") or "")
            prop_path = f"{base} / {prop_name}" if prop_name else base
            _collect_vmad_objects(prop.get("value"), prop_path, out)


def iter_vmad_references(
    parsed: dict,
) -> Iterator[tuple[str, int, int | None]]:
    """Yield (field_path, raw_form_id, alias) for VMAD object values.

    The walk covers top-level script properties, object arrays, quest alias
    objects, and properties attached to quest alias scripts. Zero FormIDs are
    skipped because they bind to an alias or hold no target.
    """
    out: list[tuple[str, int, int | None]] = []
    _collect_vmad_scripts(parsed.get("scripts"), "VMAD", out)
    fragments = parsed.get("fragments")
    if isinstance(fragments, dict):
        for alias_entry in fragments.get("aliases") or []:
            if not isinstance(alias_entry, dict):
                continue
            raw_object = alias_entry.get("object")
            alias_id: int | None = None
            if isinstance(raw_object, dict):
                alias_id = _as_int(raw_object.get("alias"), NO_ALIAS)
                if alias_id in (0, NO_ALIAS):
                    alias_id = None
            if alias_id is not None:
                object_path = f"VMAD / Alias {alias_id} / Object"
            else:
                object_path = "VMAD / Alias / Object"
            if isinstance(raw_object, dict):
                _collect_vmad_objects(raw_object, object_path, out)
            alias_prefix = (
                f"VMAD / Alias {alias_id}"
                if alias_id is not None
                else "VMAD / Alias"
            )
            _collect_vmad_scripts(alias_entry.get("scripts"), alias_prefix, out)
    yield from out


def _decode_named_fields(
    engine: Engine,
    plugin: Any,
    record: Any,
) -> tuple[Any | None, str | None]:
    """Decode schema named fields without converting typed FormID values."""
    failures: list[str] = []
    try:
        return engine._view_fields(engine._semantic(), record), None
    except Exception as exc:
        failures.append(type(exc).__name__ + ": " + " ".join(str(exc).split())[:200])
    scoped = None
    try:
        if engine._schema_pkg is None:
            engine._semantic()
        scoped = bk.SemanticContext.for_plugin(engine._schema_pkg, plugin)
        return engine._view_fields(scoped, record), None
    except Exception as exc:
        failures.append(type(exc).__name__ + ": " + " ".join(str(exc).split())[:200])
    finally:
        if scoped is not None:
            try:
                scoped.close()
            except Exception:
                pass
    return None, failures[-1] if failures else "Schema decode failed."


def _source_masters(winner: dict, rows: dict[str, dict]) -> list[str]:
    raw = winner.get("masters")
    if raw is None:
        plugin_key_value = str(winner.get("plugin", ""))
        row = rows.get(plugin_key_value)
        raw = row.get("masters") if isinstance(row, dict) else None
    if isinstance(raw, str):
        try:
            values = json.loads(raw or "[]")
        except ValueError:
            values = []
    elif isinstance(raw, (list, tuple)):
        values = list(raw)
    else:
        values = []
    return [str(master).lower() for master in values]


def references_for_record(
    engine: Engine,
    winner: dict[str, Any],
    *,
    rows: dict[str, dict] | None = None,
) -> dict[str, Any]:
    """Return every FormID target found in one record copy.

    ``winner`` is a record row dictionary with the same keys returned by
    ``Engine._winner`` (plugin, raw_form_id, signature, masters, plugin_display).
    The result has references, count, unresolvedCount, and warnings. Each
    reference entry has fieldPath, rawFormId, formId, objectId, sourcePlugin,
    status, resolved, signature, editorId, name, and winningPlugin. This
    function is the reusable entry point for validation checks.
    """
    with engine.lock:
        plugin_rows = rows if rows is not None else engine._plugin_rows()
        plugin_key = str(winner["plugin"])
        plugin_name = str(winner.get("plugin_display") or plugin_key)
        masters = _source_masters(winner, plugin_rows)
        plugin_handle, record = engine._find_record(winner)
        signature = str(winner.get("signature") or "")
        warnings: list[str] = []
        raw_hits: list[tuple[str, int, int | None]] = []

        named_fields, decode_error = _decode_named_fields(
            engine, plugin_handle, record
        )
        if named_fields is None:
            warnings.append(
                f"Schema field decode failed for {signature} "
                f"{winner.get('editor_id') or plugin_name}: {decode_error}"
            )
        else:
            for field in named_fields:
                name = str(getattr(field, "name", "") or "")
                if name.strip().lower() in VMAD_FIELD_NAMES:
                    continue
                field_hits: list[tuple[str, int]] = []
                _collect_named_formids(field, "", field_hits)
                for path, raw_form_id in field_hits:
                    raw_hits.append((path, raw_form_id, None))

        try:
            vmad_sub = record.find_subrecord(b"VMAD")
        except Exception:
            vmad_sub = None
        if vmad_sub is not None:
            try:
                parsed = parse_vmad(bytes(vmad_sub.raw_bytes), record_type=signature)
            except Exception as exc:
                warnings.append(
                    f"VMAD decode failed for {signature} "
                    f"{winner.get('editor_id') or plugin_name}: {exc}"
                )
            else:
                raw_hits.extend(iter_vmad_references(parsed))

        target_cache: dict[tuple[str, int], dict[str, Any] | None] = {}
        references: list[dict[str, Any]] = []
        for field_path, raw_form_id, alias in raw_hits:
            origin, object_id = origin_of_raw(raw_form_id, masters, plugin_key)
            origin_row = plugin_rows.get(origin)
            source_plugin = (
                str(origin_row["display_name"])
                if isinstance(origin_row, dict)
                else origin
            )
            entry: dict[str, Any] = {
                "fieldPath": field_path,
                "rawFormId": hex32(raw_form_id),
                "formId": engine._format_refid(origin, object_id, plugin_rows),
                "objectId": hex24(object_id),
                "sourcePlugin": source_plugin,
            }
            if alias is not None:
                entry["alias"] = alias
            cache_key = (origin, object_id)
            if cache_key not in target_cache:
                target = engine._winner(origin, object_id)
                if target is None:
                    target_cache[cache_key] = None
                else:
                    target_cache[cache_key] = {
                        "signature": str(target["signature"]),
                        "editorId": target["editor_id"],
                        "name": engine._record_full_name(target),
                        "winningPlugin": str(target["plugin_display"]),
                    }
            target_info = target_cache[cache_key]
            if target_info is None:
                entry.update(
                    {
                        "status": "unresolved",
                        "resolved": False,
                        "signature": None,
                        "editorId": None,
                        "name": None,
                        "winningPlugin": None,
                    }
                )
            else:
                entry.update(
                    {
                        "status": "resolved",
                        "resolved": True,
                        "signature": target_info["signature"],
                        "editorId": target_info["editorId"],
                        "name": target_info["name"],
                        "winningPlugin": target_info["winningPlugin"],
                    }
                )
            references.append(entry)

        unresolved = sum(1 for item in references if not item["resolved"])
        return {
            "count": len(references),
            "unresolvedCount": unresolved,
            "references": references,
            "warnings": warnings,
        }


def record_references(
    engine: Engine,
    query: Any,
    plugin: str | None = None,
) -> dict[str, Any]:
    """List every FormID target referenced by one record.

    ``query`` accepts the same forms as skyrim_resolve: a RefID or FormID in
    hex, an exact EditorID, or plugin:FormID. ``plugin`` names the origin
    (source) plugin for a local FormID or filters EditorID lookup.
    """
    with engine.lock:
        engine._require_configured()
        ident = engine._resolve_identity(query, plugin)
        winner = ident["record"]
        rows = engine._plugin_rows()
        summary = engine._summary_from_record(
            ident["match"], ident["origin"], ident["object_id"], winner, rows
        )
        collected = references_for_record(engine, winner, rows=rows)
        out: dict[str, Any] = {
            "ok": True,
            "query": str(query),
            "refId": summary["refId"],
            "objectId": summary["objectId"],
            "signature": summary["signature"],
            "editorId": summary["editorId"],
            "definitionPlugin": summary["definitionPlugin"],
            "winningPlugin": summary["winningPlugin"],
            "loadIndex": summary["loadIndex"],
            "count": collected["count"],
            "unresolvedCount": collected["unresolvedCount"],
            "references": collected["references"],
        }
        if collected["warnings"]:
            out["warnings"] = collected["warnings"]
        return out


forward_references = record_references
references_for_winner = references_for_record

__all__ = [
    "EngineError",
    "forward_references",
    "iter_vmad_references",
    "record_references",
    "references_for_record",
    "references_for_winner",
]
