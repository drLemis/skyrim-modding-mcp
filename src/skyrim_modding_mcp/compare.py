"""Field-level comparison of one record across plugin overrides."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from .engine import Engine, EngineError
from .ids import plugin_key


def _named_field_pair(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and len(value) == 2
        and isinstance(value.get("name"), str)
        and "value" in value
    )


def _flatten_value(value: Any, path: str, out: dict[str, Any], depth: int = 0) -> None:
    if depth > 16:
        out[path] = "<max depth>"
        return
    if isinstance(value, dict):
        if _named_field_pair(value):
            name = str(value["name"])
            child_path = f"{path} / {name}" if path else name
            _flatten_value(value["value"], child_path, out, depth + 1)
            return
        if not value:
            out[path] = {}
            return
        for key, item in value.items():
            child_path = f"{path} / {key}" if path else str(key)
            _flatten_value(item, child_path, out, depth + 1)
        return
    if isinstance(value, list):
        if not value:
            out[path] = []
            return
        named = all(_named_field_pair(item) for item in value)
        names = [str(item["name"]) for item in value] if named else []
        duplicate_names = named and len(set(names)) != len(names)
        for index, item in enumerate(value):
            if named and not duplicate_names:
                segment = str(item["name"])
                child_path = f"{path} / {segment}" if path else segment
                _flatten_value(item["value"], child_path, out, depth + 1)
            elif named:
                segment = f"{item['name']}[{index}]"
                child_path = f"{path} / {segment}" if path else segment
                _flatten_value(item["value"], child_path, out, depth + 1)
            else:
                child_path = f"{path}[{index}]"
                _flatten_value(item, child_path, out, depth + 1)
        return
    out[path] = value


def flatten_record_fields(fields: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Flatten decoded record fields into ordered path -> value pairs.

    Each input item is a dict with ``name`` and ``value`` keys, as returned by
    ``fields_to_json``. Nested structs and named lists use ``" / "`` path
    separators. Generic lists use ``[index]`` path suffixes.
    """
    flat: dict[str, Any] = {}
    for item in fields:
        name = str(item.get("name", ""))
        value = item.get("value")
        _flatten_value(value, name, flat)
    return flat


def _value_key(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def compare_record_fields(
    fields_by_plugin: Mapping[
        str, Sequence[Mapping[str, Any]] | Mapping[str, Any]
    ],
    *,
    reference_plugin: str | None = None,
) -> dict[str, Any]:
    """Compare field maps or decoded field lists across two or more plugins.

    The first plugin key is the reference copy unless ``reference_plugin`` is
    set. A path absent from the reference is added. A path present in the
    reference and absent from another plugin is removed. A path present in
    every plugin with different values is changed. Each difference includes
    the path and the value for every plugin, with ``None`` for missing paths.
    """
    plugins = list(fields_by_plugin.keys())
    if not plugins:
        raise ValueError("Provide at least one plugin field map.")
    reference = reference_plugin if reference_plugin is not None else plugins[0]
    if reference not in fields_by_plugin:
        raise ValueError(f"Reference plugin '{reference}' is not in the comparison.")

    maps: dict[str, dict[str, Any]] = {}
    for name, payload in fields_by_plugin.items():
        if isinstance(payload, Mapping):
            maps[name] = dict(payload)
        else:
            maps[name] = flatten_record_fields(payload)

    paths: list[str] = []
    seen: set[str] = set()
    for name in plugins:
        for path in maps[name]:
            if path not in seen:
                seen.add(path)
                paths.append(path)

    reference_map = maps[reference]
    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    for path in paths:
        values = {name: maps[name].get(path) for name in plugins}
        missing = [name for name in plugins if path not in maps[name]]
        item: dict[str, Any] = {"path": path, "values": values}
        if path not in reference_map:
            if missing:
                item["missing"] = missing
            added.append(item)
            continue
        if missing:
            item["missing"] = missing
            removed.append(item)
            continue
        keys = {_value_key(values[name]) for name in plugins}
        if len(keys) > 1:
            changed.append(item)

    return {
        "referencePlugin": reference,
        "added": added,
        "removed": removed,
        "changed": changed,
        "counts": {
            "added": len(added),
            "removed": len(removed),
            "changed": len(changed),
            "total": len(added) + len(removed) + len(changed),
        },
        "identical": not added and not removed and not changed,
    }


def _raw_fallback_fields(engine: Engine, winner: dict[str, Any]) -> list[dict[str, Any]]:
    """Build compact field items from raw subrecord previews."""
    subrecords = engine._get_raw_subrecords(winner)
    counts: dict[str, int] = {}
    fields: list[dict[str, Any]] = []
    for item in subrecords:
        signature = str(item.get("signature", ""))
        counts[signature] = counts.get(signature, 0) + 1
        name = signature if counts[signature] == 1 else f"{signature} [{counts[signature]}]"
        value = {
            key: item[key]
            for key in item
            if key not in ("signature", "size")
        }
        if not value:
            value = {"size": item.get("size", 0)}
        fields.append({"name": name, "value": value})
    return fields


def compare_engine_record(
    engine: Engine,
    query: Any,
    plugins: Sequence[str],
    *,
    plugin: str | None = None,
    reference_plugin: str | None = None,
) -> dict[str, Any]:
    """Compare copies of one record across indexed active plugins.

    ``query`` accepts the same values as ``skyrim_resolve``. The requested
    plugin order sets the reference copy unless ``reference_plugin`` names
    another requested plugin. The reply identifies the active load-order
    winner from the index.
    """
    with engine.lock:
        engine._require_configured()
        requested: list[str] = []
        for raw_name in plugins:
            key = plugin_key(raw_name)
            if key and key not in requested:
                requested.append(key)
        if len(requested) < 2:
            raise EngineError("Provide at least two plugins to compare.")

        ident = engine._resolve_identity(query, plugin)
        origin = str(ident["origin"])
        object_id = int(ident["object_id"])
        rows = engine._plugin_rows()

        missing_plugins: list[str] = []
        for key in requested:
            if key not in rows:
                raise EngineError(
                    f"Plugin '{key}' is not in the active load order. "
                    "Call skyrim_load_order to list active plugins."
                )

        display_by_key: dict[str, str] = {}
        load_index_by_key: dict[str, int] = {}
        field_lists: dict[str, list[dict[str, Any]]] = {}
        schema_decoded: dict[str, bool] = {}
        decode_errors: dict[str, str] = {}
        conn = engine._db().conn
        for key in requested:
            prow = rows[key]
            display = str(prow["display_name"])
            display_by_key[key] = display
            load_index_by_key[key] = int(prow["load_index"])
            row = conn.execute(
                "SELECT r.plugin, r.origin, r.object_id, r.raw_form_id, r.signature, "
                "r.editor_id, r.base_form_id, r.model_path, "
                "p.display_name AS plugin_display, p.load_index, p.masters, p.light, "
                "p.mtime_ns AS plugin_mtime_ns "
                "FROM records r JOIN plugins p ON p.name = r.plugin "
                "WHERE r.plugin = ? AND r.origin = ? AND r.object_id = ? LIMIT 1",
                (key, origin, object_id),
            ).fetchone()
            if row is None:
                missing_plugins.append(display)
                continue
            winner_row = dict(row)
            payload, decode_error = engine._get_fields_full(winner_row)
            if payload is None:
                schema_decoded[key] = False
                decode_errors[key] = decode_error or "Schema decode failed."
                field_lists[display] = _raw_fallback_fields(engine, winner_row)
            else:
                schema_decoded[key] = True
                field_lists[display] = payload

        if missing_plugins:
            record_label = f"{origin}:{object_id & 0xFFFFFF:06X}"
            if len(missing_plugins) == 1:
                message = (
                    f"Plugin {missing_plugins[0]} does not contain record "
                    f"{record_label}."
                )
            else:
                names = ", ".join(missing_plugins)
                message = (
                    f"Plugins {names} do not contain record {record_label}."
                )
            raise EngineError(message)

        reference_display: str | None = None
        if reference_plugin is not None:
            ref_key = plugin_key(reference_plugin)
            if ref_key not in display_by_key:
                raise EngineError(
                    f"Reference plugin '{reference_plugin}' is not in the comparison list."
                )
            reference_display = display_by_key[ref_key]

        comparison = compare_record_fields(
            field_lists, reference_plugin=reference_display
        )
        winner = engine._winner(origin, object_id)
        winner_key = str(winner["plugin"]) if winner is not None else None
        summary = engine._summary_from_record(
            str(ident["match"]),
            origin,
            object_id,
            dict(winner) if winner is not None else dict(ident["record"]),
            rows,
        )

        plugin_meta: list[dict[str, Any]] = []
        for key in requested:
            meta: dict[str, Any] = {
                "plugin": display_by_key[key],
                "loadIndex": load_index_by_key[key],
                "schemaDecoded": schema_decoded[key],
                "fieldCount": len(field_lists[display_by_key[key]]),
                "winning": key == winner_key,
            }
            if key in decode_errors:
                meta["decodeError"] = decode_errors[key]
            plugin_meta.append(meta)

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
            "referencePlugin": comparison["referencePlugin"],
            "plugins": plugin_meta,
            "added": comparison["added"],
            "removed": comparison["removed"],
            "changed": comparison["changed"],
            "counts": comparison["counts"],
            "identical": comparison["identical"],
        }
        return out
