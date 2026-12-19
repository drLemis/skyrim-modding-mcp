"""High-level operations: resolution, decoded fields, and asset lookup."""

from __future__ import annotations

import json
import math
import threading
import time
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
from typing import Any

import bethkit as bk

from .config import (
    ARCHIVE_SUFFIXES,
    PLUGIN_SUFFIXES,
    Config,
    config_path,
    extracted_dir,
    index_db_path,
    plugin_list_paths,
    resolve_install,
)
from .ids import (
    archive_key,
    hex24,
    hex32,
    normalize_asset_path,
    origin_of_raw,
    parse_form_id,
    plugin_key,
    safe_relative_parts,
)
from .index import PLACED_SIGS, Progress, Store, reconcile_index
from .loadorder import OrderEntry, build_load_order
from .nif import NifError, parse_nif
from .nif import find_blocks as find_nif_blocks
from .nif import summarize as summarize_nif

MAX_PLUGIN_HANDLES = 4
MAX_MEM_FIELDS = 64
MAX_MEM_NIFS = 16
MAX_FIELD_CHARS_DEFAULT = 16000


class EngineError(Exception):
    """User-facing error that tools return as structured text."""


def _round_float(value: float) -> float | str:
    if math.isnan(value) or math.isinf(value):
        return str(value)
    return round(value, 6)


def _named_value(value: Any, depth: int = 0) -> Any:
    """Convert bethkit schema values into compact JSON-friendly data."""
    if depth > 14:
        return "<max depth>"
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return _round_float(value)
    if isinstance(value, (bytes, bytearray)):
        data = bytes(value)
        if len(data) <= 64:
            return "0x" + data.hex()
        return f"<{len(data)} bytes: 0x{data[:32].hex()}...>"
    if isinstance(value, bk.NamedField):
        return {"name": str(value.name), "value": _named_value(value.value, depth + 1)}
    active_names = getattr(value, "active_names", None)
    if active_names is not None and hasattr(value, "raw_value"):
        return {"raw": int(value.raw_value), "flags": [str(name) for name in active_names]}
    allowed = getattr(value, "allowed_sigs", None)
    raw = getattr(value, "raw", None)
    if allowed is not None and isinstance(raw, int):
        return hex32(raw)
    if isinstance(value, (list, tuple)):
        items = list(value)
        if items and all(isinstance(item, bk.NamedField) for item in items):
            names = [str(item.name) for item in items]
            if len(items) > 1 and len(set(names)) == len(names):
                return {
                    str(item.name): _named_value(item.value, depth + 1) for item in items
                }
            return [
                {"name": str(item.name), "value": _named_value(item.value, depth + 1)}
                for item in items
            ]
        return [_named_value(item, depth + 1) for item in items]
    raw_value = getattr(value, "raw_value", None)
    name = getattr(value, "name", None)
    if raw_value is not None and isinstance(name, str):
        simple = raw_value if isinstance(raw_value, (int, str, bool)) else str(raw_value)
        return {"name": name, "raw": simple}
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return _named_value(model_dump(), depth + 1)
        except Exception:
            pass
    if isinstance(value, dict):
        return {str(key): _named_value(item, depth + 1) for key, item in value.items()}
    return str(value)


def fields_to_json(named_fields: Any) -> list[dict]:
    out: list[dict] = []
    for field in named_fields:
        name = getattr(field, "name", None)
        value = getattr(field, "value", field)
        out.append({"name": str(name), "value": _named_value(value)})
    return out


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _name_matches(name: str, terms: list[str]) -> bool:
    low = name.lower()
    return any(term in low for term in terms)


def _collect_nested_matches(
    value: Any, path: str, terms: list[str], out: list[dict], depth: int = 0
) -> None:
    """Find named entries inside decoded structs and lists."""
    if depth > 12:
        return
    if isinstance(value, dict):
        if (
            len(value) == 2
            and isinstance(value.get("name"), str)
            and "value" in value
        ):
            name = value["name"]
            child = value["value"]
            child_path = f"{path} / {name}" if path else name
            if _name_matches(name, terms):
                out.append({"name": child_path, "value": child})
            else:
                _collect_nested_matches(child, child_path, terms, out, depth + 1)
            return
        for key, item in value.items():
            if not isinstance(key, str):
                continue
            child_path = f"{path} / {key}" if path else key
            if _name_matches(key, terms):
                out.append({"name": child_path, "value": item})
            else:
                _collect_nested_matches(item, child_path, terms, out, depth + 1)
    elif isinstance(value, list):
        for item in value:
            if (
                isinstance(item, dict)
                and len(item) == 2
                and isinstance(item.get("name"), str)
                and "value" in item
            ):
                name = item["name"]
                child = item["value"]
                child_path = f"{path} / {name}" if path else name
                if _name_matches(name, terms):
                    out.append({"name": child_path, "value": child})
                else:
                    _collect_nested_matches(child, child_path, terms, out, depth + 1)
            else:
                _collect_nested_matches(item, path, terms, out, depth + 1)


class Engine:
    """Owns config, index connections, native handles, and decoded caches."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.cfg: Config = Config.load_or_discover()
        self.progress = Progress()
        self._store: Store | None = None
        self._thread: threading.Thread | None = None
        self._stamp: Any = None
        self._last_stamp_check = 0.0
        self._order: list[OrderEntry] = []
        self._order_info: dict = {}
        self._plugin_handles: OrderedDict[str, bk.Plugin] = OrderedDict()
        self._field_mem: OrderedDict[str, list] = OrderedDict()
        self._nif_mem: OrderedDict[str, tuple[dict, dict]] = OrderedDict()
        self._catalog: Any = None
        self._schema_pkg: Any = None
        self._sem_ctx: Any = None
        self._full_rebuild_pending = False

    # ------------------------------------------------------------------ setup

    def _is_configured(self) -> bool:
        return bool(self.cfg.data_dir and Path(self.cfg.data_dir).is_dir())

    def _db(self) -> Store:
        if self._store is None:
            self._store = Store(index_db_path())
        return self._store

    def _compute_stamp(self) -> tuple:
        cfg = self.cfg
        if not cfg.data_dir:
            return ("unconfigured",)
        data_dir = Path(cfg.data_dir)
        if not data_dir.is_dir():
            return ("missing", str(data_dir).lower())
        parts: list[tuple] = []
        try:
            for child in data_dir.iterdir():
                try:
                    if child.is_file() and (
                        child.suffix.lower() in PLUGIN_SUFFIXES
                        or child.suffix.lower() in ARCHIVE_SUFFIXES
                    ):
                        st = child.stat()
                        parts.append(
                            (child.name.lower(), int(st.st_size), int(st.st_mtime_ns))
                        )
                except OSError:
                    continue
        except OSError:
            pass
        plugins_path, loadorder_path = plugin_list_paths(cfg, data_dir)
        for label, path in (("plugins", plugins_path), ("loadorder", loadorder_path)):
            if path is not None and path.is_file():
                try:
                    st = path.stat()
                    parts.append(
                        (
                            f"list:{label}:{str(path).lower()}",
                            int(st.st_size),
                            int(st.st_mtime_ns),
                        )
                    )
                except OSError:
                    pass
        return (str(data_dir).lower(), tuple(sorted(parts)))

    def _begin_index(self, full: bool = False) -> bool:
        with self.lock:
            if not self._is_configured():
                return False
            if self._thread is not None and self._thread.is_alive():
                if full:
                    self._full_rebuild_pending = True
                return False
            if full:
                self._full_rebuild_pending = True
            stamp = self._stamp if self._stamp is not None else self._compute_stamp()
            self._stamp = stamp
            self.progress.clear_errors()
            self.progress.reset()
            thread = threading.Thread(
                target=self._run_index,
                args=(stamp, self._full_rebuild_pending),
                name="skyrim-indexer",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return True

    def _run_index(self, stamp_snapshot: tuple, full: bool) -> None:
        writer: Store | None = None
        try:
            with self.lock:
                cfg = replace(self.cfg)
                self._full_rebuild_pending = False
            if not cfg.data_dir:
                raise EngineError("No Data folder is configured.")
            data_dir = Path(cfg.data_dir)
            plugins_path, loadorder_path = plugin_list_paths(cfg, data_dir)
            entries, info = build_load_order(data_dir, plugins_path, loadorder_path)
            writer = Store(index_db_path())
            reconcile_index(writer.conn, entries, data_dir, self.progress, full=full)
            try:
                writer.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                writer.conn.execute("PRAGMA optimize")
            except Exception:
                pass
            with self.lock:
                if replace(self.cfg) == cfg:
                    self._order = entries
                    self._order_info = info
        except Exception as exc:  # surfaced through status()
            self.progress.add_error(f"index build failed: {type(exc).__name__}: {exc}")
        finally:
            if writer is not None:
                writer.close()
            self.progress.update(
                running=False, phase="idle", current=None, finished_at=time.time()
            )

    def start(self) -> None:
        """Start (or resume) indexing when a usable install is configured."""
        with self.lock:
            if self._is_configured():
                self._last_stamp_check = 0.0
                self.before_tool(force=True)

    def before_tool(self, force: bool = False) -> None:
        with self.lock:
            if not self._is_configured():
                return
            now = time.monotonic()
            if not force and now - self._last_stamp_check < 2.0:
                return
            self._last_stamp_check = now
            if self._thread is not None and self._thread.is_alive():
                return
            stamp = self._compute_stamp()
            if stamp != self._stamp:
                self._stamp = stamp
                self._begin_index(full=False)

    def shutdown(self) -> None:
        with self.lock:
            self._close_handles()
            for obj in (self._sem_ctx, self._schema_pkg, self._catalog):
                if obj is not None:
                    try:
                        obj.close()
                    except Exception:
                        pass
            self._sem_ctx = self._schema_pkg = self._catalog = None
            if self._store is not None:
                self._store.close()
                self._store = None

    def _close_handles(self) -> None:
        while self._plugin_handles:
            _, handle = self._plugin_handles.popitem(last=False)
            try:
                handle.close()
            except Exception:
                pass

    # ------------------------------------------------------------- configure

    def configure(
        self,
        game_dir: str | None = None,
        data_dir: str | None = None,
        plugins_txt: str | None = None,
        loadorder_txt: str | None = None,
        full_rebuild: bool = False,
        wait_seconds: float = 20.0,
    ) -> dict:
        cfg = replace(self.cfg)
        try:
            if game_dir is not None or data_dir is not None:
                if data_dir is not None and game_dir is not None:
                    game, resolved_data = resolve_install(game_dir)
                    manual = Path(str(data_dir)).expanduser()
                    if not manual.is_dir():
                        raise EngineError(f"Data folder does not exist: {manual}")
                    resolved_data = manual.resolve()
                else:
                    target = game_dir if game_dir is not None else data_dir
                    game, resolved_data = resolve_install(str(target))
                cfg.game_dir = str(game) if game is not None else None
                cfg.data_dir = str(resolved_data)
                cfg.plugins_txt = None
                cfg.loadorder_txt = None
            if plugins_txt is not None:
                if plugins_txt == "":
                    cfg.plugins_txt = None
                else:
                    path = Path(plugins_txt).expanduser()
                    if not path.is_file():
                        raise EngineError(f"plugins.txt not found: {path}")
                    cfg.plugins_txt = str(path.resolve())
            if loadorder_txt is not None:
                if loadorder_txt == "":
                    cfg.loadorder_txt = None
                else:
                    path = Path(loadorder_txt).expanduser()
                    if not path.is_file():
                        raise EngineError(f"loadorder.txt not found: {path}")
                    cfg.loadorder_txt = str(path.resolve())
        except ValueError as exc:
            raise EngineError(str(exc)) from exc

        if not cfg.data_dir or not Path(cfg.data_dir).is_dir():
            raise EngineError(
                "No valid Skyrim Data folder is configured. Pass game_dir with the "
                "install folder that holds SkyrimSE.exe and Data."
            )

        cfg.save()
        with self.lock:
            self.cfg = cfg
            self._close_handles()
            self._field_mem.clear()
            self._nif_mem.clear()
            self._order = []
            self._order_info = {}
            self._stamp = None
            self._last_stamp_check = 0.0
            self._begin_index(full=full_rebuild)
            thread = self._thread
        if thread is not None and wait_seconds > 0:
            thread.join(timeout=wait_seconds)
        result = self.status()
        result["index_ready"] = not bool(result.get("indexing", {}).get("running"))
        return result

    # ------------------------------------------------------------------ status

    def status(self) -> dict:
        with self.lock:
            cfg = self.cfg
            configured = self._is_configured()
            out: dict[str, Any] = {
                "ok": True,
                "configured": configured,
                "configPath": str(config_path()),
                "gameDir": cfg.game_dir,
                "dataDir": cfg.data_dir,
                "pluginsTxt": None,
                "loadorderTxt": None,
                "indexing": self.progress.snapshot(),
            }
            if not configured:
                out["hint"] = (
                    "Not configured. Call skyrim_configure(game_dir=...) with the Skyrim "
                    "Special Edition install folder, for example "
                    "C:\\Games\\Skyrim Special Edition."
                )
                return out
            data_dir = Path(cfg.data_dir)
            plugins_path, loadorder_path = plugin_list_paths(cfg, data_dir)
            out["pluginsTxt"] = str(plugins_path) if plugins_path else None
            out["loadorderTxt"] = str(loadorder_path) if loadorder_path else None
            entries, info = self._current_order()
            conn = self._db().conn
            plugin_row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(record_count), 0) AS records, "
                "COALESCE(SUM(light), 0) AS lights FROM plugins"
            ).fetchone()
            archive_row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(file_count), 0) AS entries FROM archives"
            ).fetchone()
            db_path = index_db_path()
            db_size = 0
            for suffix in ("", "-wal"):
                candidate = Path(str(db_path) + suffix)
                try:
                    if candidate.is_file():
                        db_size += candidate.stat().st_size
                except OSError:
                    pass
            out["loadOrder"] = {
                "source": info.get("source"),
                "active": len(entries),
                "light": int(plugin_row["lights"] or 0),
                "missing": info.get("missing", []),
            }
            out["index"] = {
                "plugins": int(plugin_row["n"] or 0),
                "records": int(plugin_row["records"] or 0),
                "archives": int(archive_row["n"] or 0),
                "entries": int(archive_row["entries"] or 0),
                "dbPath": str(db_path),
                "dbSizeMb": round(db_size / (1024 * 1024), 1),
            }
            if not out["indexing"].get("running") and int(plugin_row["n"] or 0) < len(entries):
                out["hint"] = (
                    "Index is incomplete. Call skyrim_configure(full_rebuild=True) or "
                    "wait and call skyrim_status."
                )
            elif out["indexing"].get("errors"):
                out["hint"] = "Index build reported errors. See indexing.errors."
            return out

    # ------------------------------------------------------------- load order

    def _current_order(self) -> tuple[list[OrderEntry], dict]:
        if self._order:
            return self._order, self._order_info
        cfg = self.cfg
        if not cfg.data_dir:
            raise EngineError("Server is not configured. Call skyrim_configure(game_dir=...).")
        data_dir = Path(cfg.data_dir)
        plugins_path, loadorder_path = plugin_list_paths(cfg, data_dir)
        entries, info = build_load_order(data_dir, plugins_path, loadorder_path)
        self._order, self._order_info = entries, info
        return entries, info

    def _plugin_rows(self) -> dict[str, dict]:
        rows = self._db().conn.execute("SELECT * FROM plugins ORDER BY load_index").fetchall()
        return {row["name"]: dict(row) for row in rows}

    def _display_name(self, key: str) -> str:
        row = self._db().conn.execute(
            "SELECT display_name FROM plugins WHERE name = ?", (key,)
        ).fetchone()
        return str(row["display_name"]) if row is not None else key

    def _format_refid(self, origin_key: str, object_id: int, rows: dict[str, dict] | None = None) -> str:
        if rows is None:
            rows = self._plugin_rows()
        row = rows.get(origin_key)
        if row is None:
            return hex32(object_id)
        if int(row["light"]):
            lights = [item for item in sorted(rows.values(), key=lambda r: int(r["load_index"])) if int(item["light"])]
            slot = next((i for i, item in enumerate(lights) if item["name"] == origin_key), None)
            if slot is None:
                return hex32(object_id)
            return hex32(0xFE000000 | ((slot & 0xFFF) << 12) | (object_id & 0xFFF))
        index = int(row["load_index"])
        if index < 0 or index >= 0xFE:
            return hex32(object_id)
        return hex32((index << 24) | (object_id & 0xFFFFFF))

    def load_order(self) -> dict:
        with self.lock:
            self._require_configured()
            entries, info = self._current_order()
            rows = self._plugin_rows()
            plugins = []
            for position, entry in enumerate(entries):
                row = rows.get(entry.name)
                plugins.append(
                    {
                        "loadIndex": position,
                        "plugin": entry.display,
                        "light": bool(int(row["light"])) if row is not None else None,
                        "records": int(row["record_count"]) if row is not None else None,
                        "indexed": row is not None,
                    }
                )
            return {
                "ok": True,
                "source": info.get("source"),
                "pluginsTxt": info.get("plugins_txt"),
                "loadorderTxt": info.get("loadorder_txt"),
                "missing": info.get("missing", []),
                "count": len(entries),
                "plugins": plugins,
            }

    # ---------------------------------------------------------------- helpers

    def _require_configured(self) -> None:
        if not self._is_configured():
            raise EngineError(
                "Server is not configured. Call skyrim_configure(game_dir=...) with the "
                "Skyrim install folder (the one that holds SkyrimSE.exe and Data)."
            )

    def _winner(self, origin: str, object_id: int) -> dict | None:
        row = self._db().conn.execute(
            "SELECT r.plugin, r.origin, r.object_id, r.raw_form_id, r.signature, "
            "r.editor_id, r.base_form_id, r.model_path, p.display_name AS plugin_display, "
            "p.load_index, p.masters, p.light, p.mtime_ns AS plugin_mtime_ns "
            "FROM records r JOIN plugins p ON p.name = r.plugin "
            "WHERE r.origin = ? AND r.object_id = ? "
            "ORDER BY p.load_index DESC LIMIT 1",
            (origin, object_id),
        ).fetchone()
        return dict(row) if row is not None else None

    def _overrides(self, origin: str, object_id: int) -> list[str]:
        rows = self._db().conn.execute(
            "SELECT p.display_name FROM records r JOIN plugins p ON p.name = r.plugin "
            "WHERE r.origin = ? AND r.object_id = ? ORDER BY p.load_index",
            (origin, object_id),
        ).fetchall()
        return [str(row["display_name"]) for row in rows]

    def _resolve_identity(self, query: Any, plugin: str | None = None) -> dict:
        text = str(query).strip()
        explicit_plugin: str | None = None
        if ":" in text and not text.lower().startswith("formid:"):
            left, right = text.split(":", 1)
            if left.strip():
                explicit_plugin = left.strip()
            text = right.strip()
        elif text.lower().startswith("formid:"):
            text = text.split(":", 1)[1].strip()

        fid = parse_form_id(text)
        if fid is not None:
            rows = self._plugin_rows()
            plugin_arg = explicit_plugin or plugin
            if plugin_arg:
                origin = plugin_key(plugin_arg)
                object_id = fid & 0xFFFFFF
                if origin not in rows:
                    raise EngineError(
                        f"Plugin '{plugin_arg}' is not in the active load order. "
                        "Call skyrim_load_order to list active plugins."
                    )
            else:
                high = (fid >> 24) & 0xFF
                if high == 0xFF:
                    raise EngineError(
                        f"FormID {hex32(fid)} starts with 0xFF. The game uses 0xFF for "
                        "references created at runtime, so no plugin stores it. Look up "
                        "the base object or the plugin-defined reference instead."
                    )
                entries, info = self._current_order()
                if high == 0xFE:
                    light_slot = (fid >> 12) & 0xFFF
                    lights = [
                        item
                        for item in sorted(rows.values(), key=lambda r: int(r["load_index"]))
                        if int(item["light"])
                    ]
                    if light_slot >= len(lights):
                        raise EngineError(
                            f"Light slot {light_slot} is beyond the {len(lights)} light "
                            "plugins in the index. Call skyrim_status to check indexing."
                        )
                    origin = str(lights[light_slot]["name"])
                    object_id = fid & 0xFFF
                else:
                    if high >= len(entries):
                        raise EngineError(
                            f"Load-order slot 0x{high:02X} ({high}) is beyond the "
                            f"{len(entries)} active plugins from {info.get('source')}. "
                            "Call skyrim_load_order to check the active order."
                        )
                    origin = entries[high].name
                    object_id = fid & 0xFFFFFF
            record = self._winner(origin, object_id)
            if record is None:
                raise EngineError(
                    f"No record in the active load order maps to {query} "
                    f"(origin {self._display_name(origin)}, object id {hex24(object_id)}). "
                    "The slot, plugin name, or object id may be wrong, or the index may "
                    "still be building. Call skyrim_status to check indexing."
                )
            signature = str(record["signature"])
            return {
                "match": "refid" if signature in PLACED_SIGS else "formid",
                "origin": origin,
                "object_id": object_id,
                "record": record,
            }

        # EditorID search.
        conn = self._db().conn
        plugin_filter = plugin_key(explicit_plugin or plugin) if (explicit_plugin or plugin) else None
        sql = (
            "SELECT r.origin, r.object_id FROM records r JOIN plugins p ON p.name = r.plugin "
            "WHERE r.editor_id = ? COLLATE NOCASE"
        )
        params: list[Any] = [text]
        if plugin_filter:
            sql += " AND (r.origin = ? OR r.plugin = ?)"
            params.extend([plugin_filter, plugin_filter])
        sql += " ORDER BY p.load_index DESC LIMIT 1"
        hit = conn.execute(sql, params).fetchone()
        if hit is not None:
            record = self._winner(str(hit["origin"]), int(hit["object_id"]))
            if record is not None:
                return {
                    "match": "editorid",
                    "origin": str(hit["origin"]),
                    "object_id": int(hit["object_id"]),
                    "record": record,
                }
        like = f"%{_escape_like(text)}%"
        suggestions = conn.execute(
            "SELECT DISTINCT editor_id FROM records WHERE editor_id LIKE ? ESCAPE '\\' "
            "ORDER BY LENGTH(editor_id), editor_id LIMIT 5",
            (like,),
        ).fetchall()
        error = (
            f"No record has EditorID '{text}' in the active index. EditorIDs are "
            "case-sensitive in display only; check the spelling or use skyrim_find_records "
            "for partial matches."
        )
        exc = EngineError(error)
        exc.suggestions = [str(row["editor_id"]) for row in suggestions]  # type: ignore[attr-defined]
        raise exc

    def _summary_from_record(
        self, match: str, origin: str, object_id: int, record: dict, rows: dict[str, dict]
    ) -> dict:
        defn = self._display_name(str(record["origin"]))
        out: dict[str, Any] = {
            "ok": True,
            "match": match,
            "refId": self._format_refid(str(record["origin"]), int(record["object_id"]), rows),
            "objectId": hex24(int(record["object_id"])),
            "signature": str(record["signature"]),
            "editorId": record["editor_id"],
            "definitionPlugin": defn,
            "winningPlugin": str(record["plugin_display"]),
            "loadIndex": int(record["load_index"]),
        }
        return out

    # ----------------------------------------------------------------- lookup

    def resolve(self, query: Any, plugin: str | None = None) -> dict:
        with self.lock:
            self._require_configured()
            ident = self._resolve_identity(query, plugin)
            record = ident["record"]
            rows = self._plugin_rows()
            out = self._summary_from_record(
                ident["match"], ident["origin"], ident["object_id"], record, rows
            )
            out["query"] = str(query)
            overrides = [
                name for name in self._overrides(str(record["origin"]), int(record["object_id"]))
                if name != out["definitionPlugin"]
            ]
            if overrides:
                out["overrides"] = overrides[:12]
                if len(overrides) > 12:
                    out["overridesTruncated"] = True

            model = record["model_path"]
            if record["base_form_id"] is not None:
                masters = json.loads(record["masters"] or "[]")
                base_origin, base_object = origin_of_raw(
                    int(record["base_form_id"]), masters, str(record["plugin"])
                )
                base = self._winner(base_origin, base_object)
                if base is not None:
                    base_model = base["model_path"]
                    out["base"] = {
                        "refId": self._format_refid(str(base["origin"]), int(base["object_id"]), rows),
                        "objectId": hex24(int(base["object_id"])),
                        "signature": str(base["signature"]),
                        "editorId": base["editor_id"],
                        "winningPlugin": str(base["plugin_display"]),
                        "model": base_model,
                    }
                    if base_model:
                        model = base_model
                else:
                    out["base"] = {
                        "refId": hex32(int(record["base_form_id"])),
                        "resolved": False,
                    }
            if model:
                out["model"] = str(model)
            return out

    def batch_resolve(self, queries: list[str], plugin: str | None = None) -> dict:
        cleaned = [str(item) for item in queries if str(item).strip()]
        if len(cleaned) > 100:
            raise EngineError("batch_resolve accepts at most 100 queries per call.")
        results: list[dict] = []
        with self.lock:
            self._require_configured()
            for item in cleaned:
                try:
                    results.append(self.resolve(item, plugin=plugin))
                except EngineError as exc:
                    entry: dict[str, Any] = {"ok": False, "query": item, "error": str(exc)}
                    suggestions = getattr(exc, "suggestions", None)
                    if suggestions:
                        entry["suggestions"] = suggestions
                    results.append(entry)
        return {"ok": True, "count": len(results), "results": results}

    # ----------------------------------------------------------------- fields

    def _semantic(self) -> Any:
        if self._sem_ctx is None:
            self._catalog = bk.SchemaCatalog.embedded()
            self._schema_pkg = self._catalog.package(bk.Game.SKYRIM_SE)
            self._sem_ctx = bk.SemanticContext(self._schema_pkg)
        return self._sem_ctx

    def _get_plugin(self, name_key: str) -> bk.Plugin:
        handles = self._plugin_handles
        handle = handles.get(name_key)
        if handle is not None:
            handles.move_to_end(name_key)
            return handle
        row = self._db().conn.execute(
            "SELECT display_name, path FROM plugins WHERE name = ?", (name_key,)
        ).fetchone()
        if row is None:
            raise EngineError(
                f"Plugin {name_key} is not indexed. Call skyrim_status to check indexing."
            )
        path = Path(str(row["path"]))
        if not path.is_file():
            raise EngineError(f"Plugin file is missing: {path}")
        handle = bk.Plugin.open(path, bk.Game.SKYRIM_SE)
        handles[name_key] = handle
        while len(handles) > MAX_PLUGIN_HANDLES:
            _, old = handles.popitem(last=False)
            try:
                old.close()
            except Exception:
                pass
        return handle

    @staticmethod
    def _view_fields(ctx: Any, record: Any) -> Any:
        view = ctx.view(record)
        try:
            return view.fields()
        finally:
            view.close()

    def _decode_fields(self, winner: dict) -> list[dict]:
        plugin = self._get_plugin(str(winner["plugin"]))
        raw = int(winner["raw_form_id"])
        record = plugin.find_record(raw)
        if record is None:
            raise EngineError(
                f"Record {hex32(raw)} is not present in {winner['plugin_display']}. "
                "The plugin may have changed; retry after the index refresh."
            )
        try:
            named = self._view_fields(self._semantic(), record)
        except Exception:
            scoped = bk.SemanticContext.for_plugin(self._schema_pkg, plugin)
            try:
                named = self._view_fields(scoped, record)
            finally:
                try:
                    scoped.close()
                except Exception:
                    pass
        return fields_to_json(named)

    def _get_fields_full(self, winner: dict) -> list[dict]:
        key = (
            f"fields:{winner['plugin']}:{int(winner['raw_form_id']):08X}:"
            f"{int(winner['plugin_mtime_ns'])}"
        )
        cached = self._field_mem.get(key)
        if cached is not None:
            self._field_mem.move_to_end(key)
            return cached
        conn = self._db().conn
        row = conn.execute("SELECT payload FROM object_cache WHERE key = ?", (key,)).fetchone()
        if row is not None:
            try:
                payload = json.loads(row["payload"])
                self._remember_fields(key, payload)
                return payload
            except ValueError:
                pass
        payload = self._decode_fields(winner)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO object_cache(key, payload, created_at) VALUES(?, ?, ?)",
                (key, json.dumps(payload, ensure_ascii=False), time.time()),
            )
        except Exception:
            pass
        self._remember_fields(key, payload)
        return payload

    def _remember_fields(self, key: str, payload: list[dict]) -> None:
        self._field_mem[key] = payload
        self._field_mem.move_to_end(key)
        while len(self._field_mem) > MAX_MEM_FIELDS:
            self._field_mem.popitem(last=False)

    def fields(
        self,
        query: Any,
        plugin: str | None = None,
        fields: list[str] | None = None,
        contains: str | None = None,
        max_chars: int = MAX_FIELD_CHARS_DEFAULT,
    ) -> dict:
        with self.lock:
            self._require_configured()
            ident = self._resolve_identity(query, plugin)
            record = ident["record"]
            rows = self._plugin_rows()
            payload = self._get_fields_full(record)
            terms = [str(term).strip().lower() for term in (fields or []) if str(term).strip()]
            if contains and str(contains).strip():
                terms.append(str(contains).strip().lower())
            total = len(payload)
            all_names = [item["name"] for item in payload]
            if terms:
                selected: list[dict] = []
                for item in payload:
                    field_name = str(item["name"])
                    if _name_matches(field_name, terms):
                        selected.append(item)
                    else:
                        _collect_nested_matches(item["value"], field_name, terms, selected)
            else:
                selected = list(payload)
            cap = max(1000, min(int(max_chars), 60000))
            kept: list[dict] = []
            omitted: list[str] = []
            used = 0
            truncated = False
            for item in selected:
                piece = json.dumps(item, ensure_ascii=False)
                if kept and used + len(piece) > cap:
                    truncated = True
                    omitted.append(item["name"])
                    continue
                kept.append(item)
                used += len(piece) + 2
            out: dict[str, Any] = {
                "ok": True,
                "query": str(query),
                "refId": self._summary_from_record(
                    ident["match"], ident["origin"], ident["object_id"], record, rows
                )["refId"],
                "signature": str(record["signature"]),
                "editorId": record["editor_id"],
                "winningPlugin": str(record["plugin_display"]),
                "totalFields": total,
                "matchedFields": len(selected),
                "returnedFields": len(kept),
                "fields": kept,
            }
            if terms and not selected:
                out["availableFields"] = all_names
                out["hint"] = (
                    "No field name matched at the top level or inside nested values. "
                    "Use one of availableFields, try another substring, or omit the filter."
                )
            elif truncated:
                out["truncated"] = True
                out["omittedFields"] = omitted[:40]
                out["hint"] = (
                    "Response reached max_chars. Pass fields with narrower name substrings "
                    "or raise max_chars."
                )
            return out

    # ----------------------------------------------------------------- search

    def find_records(
        self,
        query: str | None = None,
        signature: str | None = None,
        plugin: str | None = None,
        limit: int = 25,
    ) -> dict:
        with self.lock:
            self._require_configured()
            where: list[str] = []
            params: list[Any] = []
            query_text = str(query).strip() if query is not None else ""
            if query_text:
                where.append("r.editor_id LIKE ? ESCAPE '\\'")
                params.append(f"%{_escape_like(query_text)}%")
            sig = str(signature).strip().upper() if signature else ""
            if sig:
                where.append("r.signature = ?")
                params.append(sig)
            if plugin:
                key = plugin_key(plugin)
                where.append("(r.plugin = ? OR r.origin = ?)")
                params.extend([key, key])
            if not where:
                raise EngineError(
                    "Provide query (EditorID text), signature (for example WATR), or "
                    "plugin to search records."
                )
            cap = max(1, min(int(limit), 100))
            sql = (
                "SELECT r.origin, r.object_id, r.signature, r.editor_id, p.display_name "
                "AS plugin_display, p.load_index FROM records r JOIN plugins p ON "
                "p.name = r.plugin WHERE "
                + " AND ".join(where)
                + " ORDER BY CASE WHEN r.editor_id = ? COLLATE NOCASE THEN 0 ELSE 1 END, "
                "p.load_index DESC, r.object_id LIMIT ?"
            )
            params.append(query_text)
            params.append(cap * 4 + 16)
            raw_rows = self._db().conn.execute(sql, params).fetchall()
            rows = self._plugin_rows()
            results: list[dict] = []
            seen: set[tuple[str, int]] = set()
            truncated = False
            for row in raw_rows:
                identity = (str(row["origin"]), int(row["object_id"]))
                if identity in seen:
                    continue
                seen.add(identity)
                if len(results) >= cap:
                    truncated = True
                    break
                item: dict[str, Any] = {
                    "refId": self._format_refid(identity[0], identity[1], rows),
                    "objectId": hex24(identity[1]),
                    "signature": str(row["signature"]),
                    "editorId": row["editor_id"],
                    "winningPlugin": str(row["plugin_display"]),
                }
                definition = self._display_name(identity[0])
                if definition != item["winningPlugin"]:
                    item["definitionPlugin"] = definition
                results.append(item)
            return {
                "ok": True,
                "count": len(results),
                "truncated": truncated,
                "results": results,
            }

    # ----------------------------------------------------------------- assets

    def find_assets(self, pattern: str, limit: int = 50) -> dict:
        with self.lock:
            self._require_configured()
            pat = normalize_asset_path(pattern)
            if not pat:
                raise EngineError("Asset pattern is empty.")
            cap = max(1, min(int(limit), 500))
            conn = self._db().conn
            if "*" in pat or "?" in pat:
                sql = (
                    "SELECT e.path, e.size, a.display_name AS archive_display FROM entries e "
                    "JOIN archives a ON a.name = e.archive WHERE e.path GLOB ? "
                    "ORDER BY e.path, a.display_name LIMIT ?"
                )
                params: list[Any] = [pat, cap + 1]
            else:
                sql = (
                    "SELECT e.path, e.size, a.display_name AS archive_display FROM entries e "
                    "JOIN archives a ON a.name = e.archive WHERE e.path LIKE ? ESCAPE '\\' "
                    "ORDER BY e.path, a.display_name LIMIT ?"
                )
                params = [f"%{_escape_like(pat)}%", cap + 1]
            raw_rows = conn.execute(sql, params).fetchall()
            truncated = len(raw_rows) > cap
            results = [
                {
                    "path": str(row["path"]),
                    "archive": str(row["archive_display"]),
                    "size": int(row["size"]),
                }
                for row in raw_rows[:cap]
            ]
            return {
                "ok": True,
                "pattern": pat,
                "count": len(results),
                "truncated": truncated,
                "results": results,
            }

    def asset_resolve(self, path: str) -> dict:
        with self.lock:
            self._require_configured()
            norm = normalize_asset_path(path)
            try:
                parts = safe_relative_parts(norm)
            except ValueError as exc:
                raise EngineError(str(exc)) from exc
            data_dir = Path(self.cfg.data_dir or "")
            loose: dict | None = None
            try:
                candidate = data_dir.joinpath(*parts)
                if candidate.is_file():
                    loose = {"path": str(candidate), "size": int(candidate.stat().st_size)}
            except OSError:
                loose = None
            conn = self._db().conn
            raw_rows = conn.execute(
                "SELECT a.display_name AS archive_display, e.size FROM entries e JOIN archives a "
                "ON a.name = e.archive WHERE e.path = ? ORDER BY a.display_name",
                (norm,),
            ).fetchall()
            archives = [
                {"archive": str(row["archive_display"]), "size": int(row["size"])}
                for row in raw_rows
            ]
            out: dict[str, Any] = {
                "ok": True,
                "path": norm,
                "found": bool(loose or archives),
                "loose": loose,
                "archives": archives,
            }
            if not out["found"]:
                basename = parts[-1]
                suggestions = conn.execute(
                    "SELECT DISTINCT path FROM entries WHERE path LIKE ? ESCAPE '\\' "
                    "ORDER BY path LIMIT 6",
                    (f"%{_escape_like(basename)}",),
                ).fetchall()
                out["suggestions"] = [str(row["path"]) for row in suggestions]
            return out

    def asset_extract(
        self,
        path: str,
        out_dir: str | None = None,
        archive: str | None = None,
    ) -> dict:
        with self.lock:
            self._require_configured()
            norm = normalize_asset_path(path)
            try:
                parts = safe_relative_parts(norm)
            except ValueError as exc:
                raise EngineError(str(exc)) from exc
            data_dir = Path(self.cfg.data_dir or "")
            conn = self._db().conn
            raw_rows = conn.execute(
                "SELECT e.archive, e.raw_path, e.size, a.display_name AS archive_display, "
                "a.path AS archive_path FROM entries e JOIN archives a ON a.name = e.archive "
                "WHERE e.path = ? ORDER BY a.display_name",
                (norm,),
            ).fetchall()
            chosen: dict | None = None
            if archive:
                wanted = archive_key(archive)
                for row in raw_rows:
                    if archive_key(str(row["archive_display"])) == wanted or archive_key(
                        str(row["archive"])
                    ) == wanted:
                        chosen = dict(row)
                        break
                if chosen is None:
                    available = [str(row["archive_display"]) for row in raw_rows]
                    raise EngineError(
                        f"Archive '{archive}' does not contain {norm}. "
                        f"Available matches: {available or 'none'}."
                    )
            elif not raw_rows:
                chosen = None
            else:
                chosen = dict(raw_rows[0])

            loose_candidate = data_dir.joinpath(*parts)
            if chosen is None:
                if loose_candidate.is_file():
                    return {
                        "ok": True,
                        "source": "loose",
                        "path": str(loose_candidate),
                        "size": int(loose_candidate.stat().st_size),
                    }
                raise EngineError(
                    f"Asset not found as a loose file or in indexed archives: {norm}"
                )

            if loose_candidate.is_file() and not archive:
                return {
                    "ok": True,
                    "source": "loose",
                    "path": str(loose_candidate),
                    "size": int(loose_candidate.stat().st_size),
                }

            archive_path = Path(str(chosen["archive_path"]))
            if not archive_path.is_file():
                raise EngineError(f"Archive file is missing: {archive_path}")
            handle = bk.Archive.open(archive_path)
            try:
                data = handle.extract(str(chosen["raw_path"]))
                if data is None:
                    data = handle.extract(norm)
            finally:
                handle.close()
            if data is None:
                raise EngineError(
                    f"Archive {chosen['archive_display']} does not yield data for {norm}."
                )

            display = str(chosen["archive_display"])
            if out_dir:
                base = Path(str(out_dir)).expanduser()
                if not base.is_absolute():
                    base = extracted_dir() / base
            else:
                base = extracted_dir() / Path(display).stem
            destination = base.joinpath(*parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            cached = destination.is_file() and destination.stat().st_size == len(data)
            if not cached:
                destination.write_bytes(data)
            return {
                "ok": True,
                "source": "archive",
                "archive": display,
                "path": str(destination),
                "size": len(data),
                "cached": cached,
            }

    # ------------------------------------------------------------------- nif

    def _load_nif(self, path: str, archive: str | None = None) -> tuple[dict, dict]:
        norm = normalize_asset_path(path)
        try:
            parts = safe_relative_parts(norm)
        except ValueError as exc:
            raise EngineError(str(exc)) from exc
        if not norm.endswith(".nif"):
            raise EngineError(f"Path is not a .nif asset: {norm}")
        data_dir = Path(self.cfg.data_dir or "")
        conn = self._db().conn
        rows = conn.execute(
            "SELECT e.archive, e.raw_path, e.size, a.display_name AS archive_display, "
            "a.path AS archive_path, a.mtime_ns AS archive_mtime_ns "
            "FROM entries e JOIN archives a ON a.name = e.archive "
            "WHERE e.path = ? ORDER BY a.display_name",
            (norm,),
        ).fetchall()
        loose_path = data_dir.joinpath(*parts)
        chosen_loose = False
        chosen_row: dict | None = None
        if archive:
            wanted = archive_key(archive)
            for row in rows:
                if (
                    archive_key(str(row["archive_display"])) == wanted
                    or archive_key(str(row["archive"])) == wanted
                ):
                    chosen_row = dict(row)
                    break
            if chosen_row is None:
                available = [str(row["archive_display"]) for row in rows]
                raise EngineError(
                    f"Archive '{archive}' does not contain {norm}. "
                    f"Available matches: {available or 'none'}."
                )
        elif loose_path.is_file():
            chosen_loose = True
        elif rows:
            chosen_row = dict(rows[0])
        else:
            raise EngineError(
                f"NIF asset not found as a loose file or in indexed archives: {norm}. "
                "Use skyrim_asset_resolve to check the path."
            )

        if chosen_loose:
            try:
                st = loose_path.stat()
            except OSError as exc:
                raise EngineError(f"Cannot read loose file {loose_path}: {exc}") from exc
            cache_key = f"nif:loose:{norm}:{int(st.st_size)}:{int(st.st_mtime_ns)}"
            source: dict[str, Any] = {"kind": "loose", "path": str(loose_path)}
        else:
            assert chosen_row is not None
            display = str(chosen_row["archive_display"])
            cache_key = (
                f"nif:archive:{norm}:{archive_key(display)}:"
                f"{int(chosen_row['archive_mtime_ns'])}:{int(chosen_row['size'])}:"
                f"{chosen_row['raw_path']}"
            )
            source = {"kind": "archive", "archive": display}

        cached = self._nif_mem.get(cache_key)
        if cached is not None:
            self._nif_mem.move_to_end(cache_key)
            parsed, cached_source = cached
            return parsed, dict(cached_source)
        row = conn.execute(
            "SELECT payload FROM nif_cache WHERE key = ?", (cache_key,)
        ).fetchone()
        if row is not None:
            try:
                parsed = json.loads(row["payload"])
                self._remember_nif(cache_key, parsed, source)
                return parsed, source
            except ValueError:
                pass

        if chosen_loose:
            try:
                data = loose_path.read_bytes()
            except OSError as exc:
                raise EngineError(f"Cannot read loose file {loose_path}: {exc}") from exc
        else:
            assert chosen_row is not None
            archive_path = Path(str(chosen_row["archive_path"]))
            if not archive_path.is_file():
                raise EngineError(f"Archive file is missing: {archive_path}")
            handle = bk.Archive.open(archive_path)
            try:
                data = handle.extract(str(chosen_row["raw_path"]))
                if data is None:
                    data = handle.extract(norm)
            finally:
                handle.close()
            if data is None:
                raise EngineError(
                    f"Archive {source.get('archive')} does not yield data for {norm}."
                )

        try:
            parsed = parse_nif(bytes(data))
        except NifError as exc:
            raise EngineError(f"Cannot decode {norm}: {exc}") from exc
        try:
            conn.execute(
                "INSERT OR REPLACE INTO nif_cache(key, payload, created_at) VALUES(?, ?, ?)",
                (cache_key, json.dumps(parsed, ensure_ascii=False), time.time()),
            )
        except Exception:
            pass
        self._remember_nif(cache_key, parsed, source)
        return parsed, source

    def _remember_nif(self, key: str, parsed: dict, source: dict) -> None:
        self._nif_mem[key] = (parsed, dict(source))
        self._nif_mem.move_to_end(key)
        while len(self._nif_mem) > MAX_MEM_NIFS:
            self._nif_mem.popitem(last=False)

    def nif_summary(self, path: str, archive: str | None = None) -> dict:
        with self.lock:
            self._require_configured()
            parsed, source = self._load_nif(path, archive)
            summary = summarize_nif(parsed)
            return {
                "ok": True,
                "path": normalize_asset_path(path),
                "source": source,
                "format": summary["format"],
                "blockCounts": summary["blockCounts"],
                "decodedBlockCount": summary["decodedBlockCount"],
                "incompleteBlocks": summary["incompleteBlocks"],
                "controllers": summary["controllers"],
                "shaders": summary["shaders"],
            }

    def nif_query(
        self,
        path: str,
        block_type: str | None = None,
        limit: int = 20,
        max_chars: int = MAX_FIELD_CHARS_DEFAULT,
        archive: str | None = None,
    ) -> dict:
        with self.lock:
            self._require_configured()
            parsed, source = self._load_nif(path, archive)
            result = find_nif_blocks(
                parsed, block_type=block_type, limit=limit, max_chars=max_chars
            )
            fmt = parsed.get("format", {})
            out: dict[str, Any] = {
                "ok": True,
                "path": normalize_asset_path(path),
                "source": source,
                "format": {
                    "version": fmt.get("version"),
                    "blocks": fmt.get("blockCount"),
                    "roots": fmt.get("roots"),
                },
            }
            out.update(result)
            return out
