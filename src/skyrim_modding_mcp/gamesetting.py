"""Search Skyrim game settings (GMST records) by EditorID or decoded value."""

from __future__ import annotations

import json
import math
import struct
import time
from pathlib import Path
from typing import Any

from .engine import EngineError
from .ids import hex24, plugin_key
from .suggestions import closest_matches

GMST_CACHE_PREFIX = "gmst:v1:"

TYPE_ALIASES = {
    "f": "float",
    "float": "float",
    "float32": "float",
    "i": "int",
    "int": "int",
    "integer": "int",
    "int32": "int",
    "s": "string",
    "string": "string",
    "str": "string",
    "b": "bool",
    "bool": "bool",
    "boolean": "bool",
    "unknown": "unknown",
}


def gmst_type(editor_id: str | None) -> str:
    """Infer the GMST value type from the EditorID prefix."""
    text = str(editor_id or "").strip()
    if not text:
        return "unknown"
    return {
        "f": "float",
        "i": "int",
        "s": "string",
        "b": "bool",
    }.get(text[0].lower(), "unknown")


def normalize_value_type(value: str | None) -> str | None:
    if value is None or not str(value).strip():
        return None
    key = str(value).strip().lower()
    if key in TYPE_ALIASES:
        return TYPE_ALIASES[key]
    allowed = ", ".join(("float", "int", "string", "bool"))
    raise EngineError(
        f"Unknown GMST type '{value}'. Allowed values: {allowed}."
    )


class _StringResolver:
    """Resolve localized GMST string ids from loose Strings files when present."""

    def __init__(self, plugin_path: Path | None) -> None:
        self.plugin_path = plugin_path
        self._tables: list[Any] = []
        self._loaded = False

    def _load(self) -> None:
        self._loaded = True
        if self.plugin_path is None:
            return
        strings_dir = self.plugin_path.parent / "Strings"
        if not strings_dir.is_dir():
            return
        try:
            import bethkit as bk
        except Exception:
            return
        stem = self.plugin_path.stem
        candidates = [strings_dir / f"{stem}_English.strings"]
        try:
            candidates.extend(
                path
                for path in sorted(strings_dir.glob(f"{stem}_*.strings"))
                if path not in candidates
            )
        except OSError:
            pass
        for path in candidates:
            try:
                table = bk.StringTable.open(path)
            except Exception:
                continue
            self._tables.append(table)
            break

    def resolve(self, string_id: int) -> str | None:
        if not self._loaded:
            self._load()
        for table in self._tables:
            try:
                value = table.get(string_id)
            except Exception:
                continue
            if value is None:
                continue
            if isinstance(value, (bytes, bytearray)):
                value = bytes(value).decode("utf-8", "replace")
            return str(value)
        return None

    def close(self) -> None:
        while self._tables:
            table = self._tables.pop()
            try:
                table.close()
            except Exception:
                pass


def _decode_string(raw: bytes, localized: bool, resolver: _StringResolver) -> Any:
    if localized and len(raw) == 4:
        string_id = struct.unpack_from("<I", raw, 0)[0]
        resolved = resolver.resolve(string_id)
        if resolved is not None:
            return resolved
        return f"<string 0x{string_id:08X}>"
    text = raw.split(b"\x00", 1)[0]
    if text and all(32 <= byte < 127 for byte in text):
        return text.decode("ascii")
    if text:
        try:
            decoded = text.decode("utf-8")
        except UnicodeDecodeError:
            decoded = ""
        if decoded and all(ch.isprintable() for ch in decoded):
            return decoded
    if len(raw) == 4:
        string_id = struct.unpack_from("<I", raw, 0)[0]
        if not text:
            return f"<string 0x{string_id:08X}>"
    return raw.decode("cp1252", "replace").rstrip("\x00")


def decode_gmst_value(
    editor_id: str | None,
    raw: bytes,
    *,
    localized: bool = False,
    resolver: _StringResolver | None = None,
) -> Any:
    """Decode one GMST DATA payload into a JSON-friendly value."""
    kind = gmst_type(editor_id)
    if kind == "float":
        if len(raw) < 4:
            return None
        value = struct.unpack_from("<f", raw, 0)[0]
        if math.isnan(value) or math.isinf(value):
            return str(value)
        return round(value, 6)
    if kind == "int":
        if len(raw) >= 4:
            return struct.unpack_from("<i", raw, 0)[0]
        if raw:
            return int.from_bytes(raw, "little", signed=True)
        return None
    if kind == "bool":
        if not raw:
            return None
        return any(raw[:4])
    if kind == "string":
        active_resolver = resolver or _StringResolver(None)
        try:
            return _decode_string(raw, localized, active_resolver)
        finally:
            if resolver is None:
                active_resolver.close()
    if not raw:
        return None
    return "0x" + raw.hex()


def _read_editor_id(record: Any) -> str | None:
    try:
        value = record.editor_id
    except Exception:
        return None
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", "replace").rstrip("\x00")
    text = str(value).strip()
    return text or None


def _read_data_subrecord(record: Any) -> bytes:
    try:
        sub = record.find_subrecord(b"DATA")
        if sub is not None:
            return bytes(sub.raw_bytes)
    except Exception:
        pass
    try:
        for index in range(record.subrecord_count()):
            sub = record.subrecord_at(index)
            signature = sub.signature
            if isinstance(signature, (bytes, bytearray)):
                signature = bytes(signature)
            if signature == b"DATA":
                return bytes(sub.raw_bytes)
    except Exception:
        pass
    return b""


def _decode_record(
    record: Any, editor_id: str, localized: bool, resolver: _StringResolver
) -> dict[str, Any]:
    kind = gmst_type(editor_id)
    raw = _read_data_subrecord(record)
    return {
        "type": kind,
        "value": decode_gmst_value(
            editor_id, raw, localized=localized, resolver=resolver
        ),
    }


def _load_plugin_values(
    engine: Any,
    plugin_row: dict[str, Any],
    items: list[dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    """Return decoded GMST values for one plugin, using object_cache when warm."""
    plugin_name = str(plugin_row["plugin"])
    mtime_ns = int(plugin_row["mtime_ns"])
    key = f"{GMST_CACHE_PREFIX}{plugin_name}:{mtime_ns}"
    conn = engine._db().conn
    cached: dict[int, dict[str, Any]] = {}
    row = conn.execute("SELECT payload FROM object_cache WHERE key = ?", (key,)).fetchone()
    if row is not None:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            for raw_key, entry in payload.items():
                try:
                    raw_id = int(raw_key)
                except (TypeError, ValueError):
                    continue
                if isinstance(entry, dict) and "value" in entry:
                    cached[raw_id] = entry

    missing = [
        (int(item["raw_form_id"]), str(item["editor_id"] or ""))
        for item in items
        if int(item["raw_form_id"]) not in cached
    ]
    if not missing:
        return cached

    plugin = engine._get_plugin(plugin_name)
    localized = bool(getattr(plugin, "is_localized", False))
    plugin_path = Path(str(plugin_row["path"]))
    resolver = _StringResolver(plugin_path)
    changed = False
    try:
        for raw_id, editor_id in missing:
            try:
                record = plugin.find_record(raw_id)
            except Exception:
                record = None
            if record is None:
                cached[raw_id] = {"type": gmst_type(editor_id), "value": None}
            else:
                decoded_editor = _read_editor_id(record) or editor_id
                cached[raw_id] = _decode_record(
                    record, decoded_editor, localized, resolver
                )
            changed = True
    finally:
        resolver.close()

    if changed:
        serializable = {
            str(raw_id): entry
            for raw_id, entry in cached.items()
            if entry.get("value") is not None
        }
        try:
            conn.execute(
                "INSERT OR REPLACE INTO object_cache(key, payload, created_at) "
                "VALUES(?, ?, ?)",
                (key, json.dumps(serializable, ensure_ascii=False), time.time()),
            )
        except Exception:
            pass
    return cached


def _search_text(type_name: str, value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true 1" if value else "false 0"
    if isinstance(value, float):
        return f"{value} {value:g}"
    text = str(value)
    if type_name == "string" and text.startswith("<string 0x"):
        return ""
    return text


def _winner_rows(engine: Any) -> list[dict[str, Any]]:
    conn = engine._db().conn
    rows = conn.execute(
        "SELECT r.plugin, r.origin, r.object_id, r.raw_form_id, r.editor_id, "
        "p.display_name AS plugin_display, p.load_index, p.mtime_ns, p.path "
        "FROM records r JOIN plugins p ON p.name = r.plugin "
        "WHERE r.signature = 'GMST' "
        "ORDER BY r.origin, r.object_id, p.load_index DESC"
    ).fetchall()
    winners: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for row in rows:
        identity = (str(row["origin"]), int(row["object_id"]))
        if identity in seen:
            continue
        seen.add(identity)
        winners.append(dict(row))
    return winners


def _score_match(
    editor_id: str,
    value: Any,
    type_name: str,
    value_text: str,
    needle: str,
    plugin_display: str,
) -> tuple[int, int, str, str]:
    editor_low = editor_id.lower()
    value_low = value_text.lower()
    numeric_match = False
    if (
        needle
        and type_name in ("float", "int")
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
    ):
        try:
            numeric_match = float(needle) == float(value)
        except ValueError:
            numeric_match = False
    if not needle:
        primary = 5
    elif editor_low == needle:
        primary = 0
    elif editor_low.startswith(needle):
        primary = 1
    elif numeric_match:
        primary = 2
    elif value_low == needle:
        primary = 2
    elif needle in editor_low:
        primary = 3
    elif needle in value_low:
        primary = 4
    else:
        primary = 6
    return (primary, len(editor_id), editor_low, plugin_display.lower())


def search_gamesettings(
    engine: Any,
    query: str | None = None,
    plugin: str | None = None,
    value_type: str | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Search indexed GMST records by EditorID or value."""
    with engine.lock:
        engine._require_configured()
        plugin_rows = engine._plugin_rows()
        plugin_filter = None
        if plugin is not None and str(plugin).strip():
            plugin_filter = plugin_key(plugin)
            if plugin_filter not in plugin_rows:
                names = [str(row["display_name"]) for row in plugin_rows.values()]
                raise EngineError(
                    f"Plugin '{plugin}' is not in the active load order.",
                    suggestions=closest_matches(str(plugin), names, 5),
                )
        type_filter = normalize_value_type(value_type)
        query_text = str(query).strip() if query is not None else ""
        needle = query_text.lower()

        rows = _winner_rows(engine)
        if plugin_filter is not None:
            rows = [
                row
                for row in rows
                if str(row["plugin"]) == plugin_filter
                or str(row["origin"]) == plugin_filter
            ]

        by_plugin: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_plugin.setdefault(str(row["plugin"]), []).append(row)

        decoded_by_plugin: dict[str, dict[int, dict[str, Any]]] = {}
        for plugin_name, items in by_plugin.items():
            decoded_by_plugin[plugin_name] = _load_plugin_values(engine, items[0], items)

        candidates: list[dict[str, Any]] = []
        for row in rows:
            plugin_name = str(row["plugin"])
            raw_id = int(row["raw_form_id"])
            editor_id = str(row["editor_id"] or "")
            decoded = decoded_by_plugin.get(plugin_name, {}).get(raw_id) or {
                "type": gmst_type(editor_id),
                "value": None,
            }
            type_name = str(decoded.get("type") or gmst_type(editor_id))
            if type_filter is not None and type_name != type_filter:
                continue
            value = decoded.get("value")
            value_text = _search_text(type_name, value)
            if needle and needle not in editor_id.lower() and needle not in value_text.lower():
                continue
            candidates.append(
                {
                    "row": row,
                    "editor_id": editor_id,
                    "type": type_name,
                    "value": value,
                    "value_text": value_text,
                }
            )

        candidates.sort(
            key=lambda item: _score_match(
                item["editor_id"],
                item["value"],
                item["type"],
                item["value_text"],
                needle,
                str(item["row"]["plugin_display"]),
            )
        )
        cap = max(1, min(int(limit), 100))
        selected = candidates[:cap]
        results: list[dict[str, Any]] = []
        for item in selected:
            row = item["row"]
            origin = str(row["origin"])
            object_id = int(row["object_id"])
            plugin_display = str(row["plugin_display"])
            result: dict[str, Any] = {
                "refId": engine._format_refid(origin, object_id, plugin_rows),
                "objectId": hex24(object_id),
                "signature": "GMST",
                "editorId": item["editor_id"],
                "type": item["type"],
                "value": item["value"],
                "plugin": plugin_display,
            }
            definition = engine._display_name(origin)
            if definition != plugin_display:
                result["definitionPlugin"] = definition
            results.append(result)

        out: dict[str, Any] = {
            "ok": True,
            "count": len(results),
            "totalMatched": len(candidates),
            "truncated": len(candidates) > len(results),
            "results": results,
        }
        if query is not None:
            out["query"] = query_text
        if not results and needle:
            editor_ids = []
            for row in rows:
                editor = str(row["editor_id"] or "")
                if editor:
                    editor_ids.append(editor)
            suggestions = closest_matches(query_text, editor_ids, 5)
            if suggestions:
                out["suggestions"] = suggestions
                out["hint"] = (
                    "No GMST EditorID or value matched. Check the spelling or try "
                    "skyrim_find_records with signature GMST."
                )
        return out
