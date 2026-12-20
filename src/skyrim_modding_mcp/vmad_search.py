"""Search active plugin records for attached Papyrus scripts and properties.

The scan reads winning plugin records through bethkit and decodes their VMAD
subrecords with :mod:`skyrim_modding_mcp.vmad`. Parsed results are cached in a
small bounded in-memory cache keyed by the active plugin stamp, so repeated
searches do not rescan plugin files until a plugin or the load order changes.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict
from typing import Any

from .engine import Engine, EngineError
from .ids import hex24, hex32, origin_of_raw
from .index import iter_plugin_records
from .vmad import format_vmad, parse_vmad

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
MAX_CACHED_SCANS = 4

_SCAN_CACHE: "OrderedDict[tuple[str, str], dict[str, Any]]" = OrderedDict()
_SCAN_CACHE_LOCK = threading.Lock()


def _cap_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(1, min(value, MAX_LIMIT))


def _normalize_script_name(value: str) -> str:
    """Return a lowercase script base name without directories or extension."""
    text = str(value).strip().strip('"').replace("\\", "/").lower()
    if text.startswith("data/"):
        text = text[5:]
    base = text.rsplit("/", 1)[-1]
    for suffix in (".pex", ".psc"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base.strip()


def _plugin_stamp(plugin_rows: list[dict]) -> str:
    source = json.dumps(
        [
            (
                row["name"],
                int(row["size"]),
                int(row["mtime_ns"]),
                int(row["load_index"]),
                row["masters"],
                str(row["path"]),
            )
            for row in plugin_rows
        ],
        separators=(",", ":"),
    )
    return hashlib.sha1(source.encode("utf-8")).hexdigest()[:16]


def _cache_get(key: tuple[str, str]) -> dict[str, Any] | None:
    with _SCAN_CACHE_LOCK:
        value = _SCAN_CACHE.get(key)
        if value is not None:
            _SCAN_CACHE.move_to_end(key)
        return value


def _cache_put(key: tuple[str, str], value: dict[str, Any]) -> None:
    with _SCAN_CACHE_LOCK:
        _SCAN_CACHE[key] = value
        _SCAN_CACHE.move_to_end(key)
        while len(_SCAN_CACHE) > MAX_CACHED_SCANS:
            _SCAN_CACHE.popitem(last=False)


def _winning_records(conn: Any) -> dict[str, dict[int, dict[str, Any]]]:
    """Return winning records grouped by plugin key and raw FormID."""
    rows = conn.execute(
        "SELECT plugin, raw_form_id, origin, object_id, signature, editor_id FROM ("
        " SELECT r.plugin AS plugin, r.raw_form_id AS raw_form_id, "
        "r.origin AS origin, r.object_id AS object_id, "
        "r.signature AS signature, r.editor_id AS editor_id, "
        "ROW_NUMBER() OVER ("
        "PARTITION BY r.origin, r.object_id ORDER BY p.load_index DESC"
        ") AS rn "
        "FROM records r JOIN plugins p ON p.name = r.plugin"
        ") WHERE rn = 1"
    ).fetchall()
    grouped: dict[str, dict[int, dict[str, Any]]] = {}
    for row in rows:
        plugin = str(row["plugin"])
        grouped.setdefault(plugin, {})[int(row["raw_form_id"])] = {
            "origin": str(row["origin"]),
            "object_id": int(row["object_id"]),
            "signature": str(row["signature"]),
            "editor_id": row["editor_id"],
        }
    return grouped


def _scan_attachments(engine: Engine, conn: Any, plugin_rows: list[dict]) -> dict[str, Any]:
    """Scan winning records in active plugins and cache parsed VMAD data."""
    data_dir = str(engine.cfg.data_dir or "").lower()
    cache_key = (data_dir, _plugin_stamp(plugin_rows))
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    winners = _winning_records(conn)
    entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    scanned_plugins = 0
    scanned_records = 0

    for prow in plugin_rows:
        pname = str(prow["name"])
        wanted = winners.get(pname)
        if not wanted:
            continue
        display = str(prow["display_name"])
        try:
            masters = [
                str(master).lower()
                for master in json.loads(prow["masters"] or "[]")
            ]
        except ValueError:
            masters = []
        try:
            plugin = engine._get_plugin(pname)
        except Exception as exc:
            warnings.append(f"{display}: {exc}")
            continue
        scanned_plugins += 1
        try:
            for record in iter_plugin_records(plugin):
                scanned_records += 1
                raw_form_id = int(record.form_id)
                meta = wanted.get(raw_form_id)
                if meta is None:
                    continue
                sub = record.find_subrecord(b"VMAD")
                if sub is None:
                    continue
                try:
                    parsed = parse_vmad(bytes(sub.raw_bytes))
                except Exception as exc:
                    warnings.append(
                        f"{display}: {meta['signature']} "
                        f"{hex32(raw_form_id)}: {exc}"
                    )
                    continue
                entries.append(
                    {
                        "plugin": pname,
                        "plugin_display": display,
                        "load_index": int(prow["load_index"]),
                        "masters": masters,
                        "origin": meta["origin"],
                        "object_id": int(meta["object_id"]),
                        "raw_form_id": raw_form_id,
                        "signature": meta["signature"],
                        "editor_id": meta["editor_id"],
                        "version": parsed["version"],
                        "objectFormat": parsed["objectFormat"],
                        "scripts": parsed["scripts"],
                    }
                )
        except Exception as exc:
            warnings.append(f"{display}: {exc}")

    value = {
        "entries": entries,
        "warnings": warnings,
        "scanned_plugins": scanned_plugins,
        "scanned_records": scanned_records,
    }
    _cache_put(cache_key, value)
    return value


def _object_values(prop: dict[str, Any]) -> list[dict[str, Any]]:
    prop_type = str(prop.get("type", ""))
    value = prop.get("value")
    if prop_type == "Object":
        return [value] if isinstance(value, dict) else []
    if prop_type == "ObjectArray":
        return [item for item in (value or []) if isinstance(item, dict)]
    return []


def _prop_references_target(
    prop: dict[str, Any],
    target_origin: str,
    target_object: int,
    masters: list[str],
    plugin_name: str,
) -> bool:
    for value in _object_values(prop):
        raw_form_id = int(value.get("rawFormId", 0))
        if raw_form_id == 0:
            continue
        origin, object_id = origin_of_raw(raw_form_id, masters, plugin_name)
        if origin == target_origin and object_id == target_object:
            return True
    return False


def _resolver_for(
    engine: Engine, entry: dict[str, Any], rows: dict[str, dict]
):
    plugin_name = str(entry["plugin"])
    masters = list(entry["masters"])

    def resolve_formid(raw_form_id: int, alias: int) -> dict:
        origin, object_id = origin_of_raw(raw_form_id, masters, plugin_name)
        origin_row = rows.get(origin)
        source_plugin = (
            str(origin_row["display_name"])
            if origin_row is not None
            else origin
        )
        resolved: dict[str, Any] = {
            "formId": engine._format_refid(origin, object_id, rows),
            "objectId": hex24(object_id),
            "sourcePlugin": source_plugin,
        }
        winner = engine._winner(origin, object_id)
        if winner is None:
            resolved["resolved"] = False
            return resolved
        resolved["signature"] = str(winner["signature"])
        resolved["editorId"] = winner["editor_id"]
        resolved["name"] = engine._record_full_name(winner)
        winning_plugin = str(winner["plugin_display"])
        if winning_plugin.lower() != source_plugin.lower():
            resolved["winningPlugin"] = winning_plugin
        return resolved

    return resolve_formid


def _format_scripts(
    engine: Engine,
    entry: dict[str, Any],
    matched: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    rows: dict[str, dict],
) -> list[dict[str, Any]]:
    synthetic = {
        "version": entry["version"],
        "objectFormat": entry["objectFormat"],
        "scripts": [
            {
                "name": script["name"],
                "status": script.get("status", 0),
                "properties": props,
            }
            for script, props in matched
        ],
    }
    formatted = format_vmad(synthetic, _resolver_for(engine, entry, rows))
    return formatted["scripts"]


def find_script_attachments(
    engine: Engine,
    script: str | None = None,
    property_name: str | None = None,
    formid: str | None = None,
    plugin: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Find active records with attached Papyrus scripts matching filters.

    ``script`` matches an attached script base name, case-insensitively.
    ``property_name`` matches an attached property name, case-insensitively.
    ``formid`` accepts any FormID or EditorID that skyrim_resolve accepts and
    matches Object and ObjectArray property values that resolve to that target.
    Filters combine with AND. Results group matching scripts and properties by
    record and report the winning plugin for each record.
    """
    script_text = str(script).strip() if script is not None else ""
    prop_text = str(property_name).strip() if property_name is not None else ""
    formid_text = str(formid).strip() if formid is not None else ""
    if not (script_text or prop_text or formid_text):
        raise EngineError(
            "Provide at least one filter: script, property_name, or formid."
        )
    script_key = ""
    if script_text:
        script_key = _normalize_script_name(script_text)
        if not script_key:
            raise EngineError("Script name is empty.")
    prop_key = prop_text.lower()

    with engine.lock:
        engine._require_configured()
        conn = engine._db().conn
        plugin_rows = [
            dict(row) for row in conn.execute("SELECT * FROM plugins ORDER BY load_index")
        ]
        if not plugin_rows:
            raise EngineError(
                "The plugin index is empty. Call skyrim_status to check indexing."
            )
        rows = engine._plugin_rows()
        target_origin = ""
        target_object = -1
        target_out: dict[str, Any] | None = None
        if formid_text:
            ident = engine._resolve_identity(formid, plugin)
            record = ident["record"]
            target_origin = str(record["origin"])
            target_object = int(record["object_id"])
            summary = engine._summary_from_record(
                ident["match"],
                ident["origin"],
                ident["object_id"],
                record,
                rows,
            )
            target_out = {"query": formid_text}
            for key in (
                "refId",
                "objectId",
                "signature",
                "editorId",
                "definitionPlugin",
                "winningPlugin",
                "loadIndex",
            ):
                if key in summary:
                    target_out[key] = summary[key]

        scan = _scan_attachments(engine, conn, plugin_rows)
        results: list[tuple[tuple, dict[str, Any]]] = []
        for entry in scan["entries"]:
            matched: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
            for attached in entry["scripts"]:
                if (
                    script_key
                    and str(attached.get("name", "")).strip().lower() != script_key
                ):
                    continue
                properties = attached.get("properties", [])
                if prop_key or target_out is not None:
                    selected: list[dict[str, Any]] = []
                    for prop in properties:
                        if (
                            prop_key
                            and str(prop.get("name", "")).strip().lower() != prop_key
                        ):
                            continue
                        if target_out is not None and not _prop_references_target(
                            prop,
                            target_origin,
                            target_object,
                            entry["masters"],
                            entry["plugin"],
                        ):
                            continue
                        selected.append(prop)
                    if not selected:
                        continue
                    matched.append((attached, selected))
                else:
                    matched.append((attached, list(properties)))
            if not matched:
                continue
            scripts_out = _format_scripts(engine, entry, matched, rows)
            origin_key = str(entry["origin"])
            object_id = int(entry["object_id"])
            winning_plugin = str(entry["plugin_display"])
            definition_plugin = engine._display_name(origin_key)
            item: dict[str, Any] = {
                "refId": engine._format_refid(origin_key, object_id, rows),
                "objectId": hex24(object_id),
                "signature": str(entry["signature"]),
                "editorId": entry["editor_id"],
                "sourcePlugin": winning_plugin,
                "winningPlugin": winning_plugin,
            }
            if definition_plugin.lower() != winning_plugin.lower():
                item["definitionPlugin"] = definition_plugin
            item["scripts"] = scripts_out
            sort_key = (
                -int(entry["load_index"]),
                str(entry["signature"]),
                str(entry["editor_id"] or "").lower(),
                object_id,
            )
            results.append((sort_key, item))

        results.sort(key=lambda pair: pair[0])
        all_items = [item for _, item in results]
        cap = _cap_limit(limit)
        selected = all_items[:cap]
        query_out: dict[str, Any] = {}
        if script_text:
            query_out["script"] = script_text
        if prop_text:
            query_out["propertyName"] = prop_text
        if formid_text:
            query_out["formid"] = formid_text
        out: dict[str, Any] = {
            "ok": True,
            "query": query_out,
            "count": len(selected),
            "totalMatched": len(all_items),
            "truncated": len(all_items) > cap,
            "results": selected,
            "scanned": {
                "plugins": int(scan["scanned_plugins"]),
                "records": int(scan["scanned_records"]),
            },
        }
        if target_out is not None:
            out["target"] = target_out
        if scan["warnings"]:
            out["warnings"] = scan["warnings"][:20]
        if not all_items:
            out["hint"] = (
                "No active record matched the script attachment filter. Check the "
                "script name, property name, or FormID, or try another filter."
            )
        return out
