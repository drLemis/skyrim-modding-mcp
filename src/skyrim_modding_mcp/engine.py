"""High-level operations: resolution, decoded fields, and asset lookup."""

from __future__ import annotations

import hashlib
import json
import math
import re
import struct
import threading
import time
from collections import OrderedDict
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import bethkit as bk

from .config import (
    ARCHIVE_SUFFIXES,
    PLUGIN_SUFFIXES,
    Config,
    bounds_dir,
    config_path,
    extracted_dir,
    index_db_path,
    plugin_list_paths,
    resolve_install,
    validate_load_order_mode,
)
from .assets import AssetError, AssetNotFound, find_asset_source, read_asset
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
from .disasm import (
    DEFAULT_MAX_INSTRUCTIONS,
    DisasmError,
    bound_instructions,
    disassemble_pex,
)
from .index import PLACED_SIGS, Progress, Store, reconcile_index
from .index_features import (
    FeatureError,
    feature_cache_status,
    register_builtin_features,
)
from .index_features import ensure_feature_cache as _ensure_feature_cache
from .loadorder import OrderEntry, auto_mode_warnings, build_load_order
from .models import model_asset_path, model_pattern_matches, normalize_model_pattern
from .nif import (
    DEFAULT_MAX_SKIN_BONES,
    DEFAULT_MAX_SKIN_PARTITIONS,
    GEOMETRY_BLOCK_TYPES,
    NifError,
    parse_nif,
)
from .pex import PexError
from .nif import build_scene as build_nif_scene
from .nif import enrich_block as enrich_nif_block
from .nif import find_blocks as find_nif_blocks
from .nif import resolve_skin_info as resolve_nif_skin_info
from .nif import summarize as summarize_nif
from .textures import DdsError, parse_dds

NIF_CACHE_PREFIX = "nif:v3:"
NIF_SCENE_CACHE_VERSION = "scene-collision-1"
from .references import bounds_file_path, scan_plugin_references
from . import script_graph
from .vmad import VmadError, format_vmad, parse_vmad
from .suggestions import closest_matches, closest_path_matches

MAX_PLUGIN_HANDLES = 4
MAX_MEM_FIELDS = 64
MAX_MEM_NIFS = 16
MAX_FIELD_CHARS_DEFAULT = 16000


def _trim_skin_partition_arrays(skin_info: dict[str, Any]) -> bool:
    """Halve oversized skin partition arrays for the response budget."""
    changed = False
    partitions = skin_info.get("partitions")
    if not isinstance(partitions, list):
        return False
    for partition in partitions:
        if not isinstance(partition, dict):
            continue
        for key in ("vertexMap", "vertexWeights", "boneIndices"):
            value = partition.get(key)
            if isinstance(value, list) and len(value) > 1:
                partition[key] = value[: max(1, len(value) // 2)]
                partition["verticesTruncated"] = True
                changed = True
        for key, flag in (
            ("triangles", "trianglesTruncated"),
            ("strips", "trianglesTruncated"),
        ):
            value = partition.get(key)
            if isinstance(value, list) and len(value) > 1:
                partition[key] = value[: max(1, len(value) // 2)]
                partition[flag] = True
                changed = True
    if changed:
        skin_info["truncated"] = True
    return changed


class EngineError(Exception):
    """User-facing error that tools return as structured text."""

    def __init__(self, message: str, suggestions: list[str] | None = None) -> None:
        super().__init__(message)
        self.suggestions: list[str] = list(suggestions or [])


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


def _model_asset_path(model: str) -> str:
    """Return the Data-relative meshes asset path for a record model path."""
    return model_asset_path(model)


def _subrecord_preview(raw: bytes, text_limit: int = 256, hex_limit: int = 32) -> dict:
    """Return a compact preview for one raw subrecord payload."""
    size = len(raw)
    if size == 0:
        return {}
    if size == 1:
        return {"u8": raw[0]}
    if size == 2:
        return {"u16": struct.unpack("<H", raw)[0]}
    if size == 4:
        return {"u32": struct.unpack("<I", raw)[0]}
    core = raw.rstrip(b"\x00")
    if (
        0 < len(core) <= text_limit
        and b"\x00" not in core
        and all(32 <= byte <= 126 or byte in (9, 10, 13) for byte in core)
    ):
        return {"text": core.decode("ascii")}
    hex_text = raw[:hex_limit].hex()
    if size > hex_limit:
        hex_text += "..."
    return {"hex": hex_text}


def _raw_subrecords_from_record(record: Any) -> list[dict]:
    """Build compact previews for all subrecords of one bethkit record."""
    out: list[dict] = []
    count = int(record.subrecord_count())
    for index in range(count):
        sub = record.subrecord_at(index)
        signature = sub.signature
        if isinstance(signature, (bytes, bytearray)):
            sig = bytes(signature).decode("ascii", "replace")
        else:
            sig = str(signature)
        raw = bytes(sub.raw_bytes)
        item: dict[str, Any] = {"signature": sig, "size": len(raw)}
        item.update(_subrecord_preview(raw))
        out.append(item)
    return out


def _short_error(exc: Exception) -> str:
    text = " ".join(str(exc).split())
    return text[:240] if text else type(exc).__name__


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _normalize_stamp_value(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [_normalize_stamp_value(item) for item in value]
    return value


def _tuplize_stamp(value: Any) -> Any:
    if isinstance(value, list):
        return tuple(_tuplize_stamp(item) for item in value)
    return value


def _encode_stamp(stamp: Any) -> str:
    """Serialize a source stamp to normalized compact JSON."""
    return json.dumps(
        _normalize_stamp_value(stamp), separators=(",", ":"), sort_keys=True
    )


def _decode_stamp(text: str) -> tuple | None:
    """Read a persisted source stamp and restore nested tuples."""
    try:
        value = json.loads(str(text))
    except (TypeError, ValueError):
        return None
    if not isinstance(value, list):
        return None
    return _tuplize_stamp(value)


def _name_matches(name: str, terms: list[str]) -> bool:
    low = name.lower()
    return any(term in low for term in terms)


def _iso_time(timestamp: Any) -> str | None:
    try:
        value = int(float(timestamp))
    except (TypeError, ValueError, OverflowError):
        return None
    if value < 315532800 or value > 4102444800:  # outside 1980..2100
        return None
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def _script_name_key(value: str) -> str:
    """Return a lowercase script base name without directories or extension."""
    text = str(value).strip().strip('"').replace("\\", "/").lower()
    if text.startswith("data/"):
        text = text[5:]
    base = text.rsplit("/", 1)[-1]
    for suffix in (".pex", ".psc"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base.strip()


def _script_path_key(value: str) -> str:
    """Normalize a script path argument to a lowercase .psc path."""
    text = normalize_asset_path(str(value).strip().strip('"'))
    for suffix in (".pex", ".psc"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
            break
    return text + ".psc"


def _collect_formid_paths(named_fields: Any, raw_target: int, limit: int = 12) -> list[str]:
    """Find named field paths whose decoded value is the target raw FormID."""
    hits: list[str] = []

    def walk(value: Any, path: str) -> None:
        if len(hits) >= limit:
            return
        if isinstance(value, bk.TypedFormId):
            if int(value.raw) == raw_target:
                clean = path[:220]
                if clean not in hits:
                    hits.append(clean)
        elif isinstance(value, bk.NamedField):
            name = str(value.name)
            walk(value.value, f"{path} / {name}" if path else name)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item, path)
        elif isinstance(value, dict):
            for key, item in value.items():
                walk(item, f"{path} / {key}" if path else str(key))
        elif hasattr(value, "model_dump") and not isinstance(
            value, (str, int, float, bool, bytes, bytearray, type(None))
        ):
            try:
                walk(value.model_dump(), path)
            except Exception:
                pass

    for field in named_fields:
        walk(field, "")
        if len(hits) >= limit:
            break
    return hits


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
            return ("missing", str(data_dir).lower(), cfg.load_order_mode)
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
        return (str(data_dir).lower(), cfg.load_order_mode, tuple(sorted(parts)))

    def _persisted_stamp(self) -> tuple | None:
        try:
            row = self._db().conn.execute(
                "SELECT value FROM meta WHERE key = 'source_stamp'"
            ).fetchone()
        except Exception:
            return None
        if row is None:
            return None
        return _decode_stamp(str(row["value"]))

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
            entries, info = build_load_order(
                data_dir, plugins_path, loadorder_path, mode=cfg.load_order_mode
            )
            writer = Store(index_db_path())
            reconcile_index(writer.conn, entries, data_dir, self.progress, full=full)
            writer.conn.execute(
                "INSERT INTO meta(key, value) VALUES('source_stamp', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_encode_stamp(stamp_snapshot),),
            )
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
            with self.lock:
                if self._stamp == stamp_snapshot:
                    self._stamp = None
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
            if self._stamp is None:
                persisted = self._persisted_stamp()
                if persisted is not None and persisted == stamp:
                    self._stamp = stamp
                    return
            if stamp != self._stamp:
                self._stamp = stamp
                self._begin_index(full=False)

    def refresh_index(self, *, wait_seconds: float = 10.0) -> dict[str, Any]:
        """Trigger an incremental index reconcile and wait for it to finish."""
        wait = max(0.0, float(wait_seconds))
        deadline = time.monotonic() + wait
        with self.lock:
            if not self._is_configured():
                return {
                    "refreshed": False,
                    "started": False,
                    "running": False,
                    "reason": "not_configured",
                }
            existing = self._thread
        if existing is not None and existing.is_alive():
            existing.join(timeout=max(0.0, deadline - time.monotonic()))
        with self.lock:
            if self._thread is not None and self._thread.is_alive():
                snapshot = self.progress.snapshot()
                return {
                    "refreshed": False,
                    "started": False,
                    "running": True,
                    "phase": snapshot.get("phase"),
                    "done": snapshot.get("done"),
                    "total": snapshot.get("total"),
                    "errors": list(snapshot.get("errors") or []),
                    "reason": "index_busy",
                }
            self._last_stamp_check = 0.0
            self._stamp = self._compute_stamp()
            started = self._begin_index(full=False)
            thread = self._thread
        if deadline > time.monotonic() and thread is not None and thread.is_alive():
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        with self.lock:
            running = bool(thread is not None and thread.is_alive())
            snapshot = self.progress.snapshot()
        return {
            "refreshed": True,
            "started": bool(started),
            "running": running,
            "phase": snapshot.get("phase"),
            "done": snapshot.get("done"),
            "total": snapshot.get("total"),
            "errors": list(snapshot.get("errors") or []),
        }

    def refresh_load_order(self, *, wait_seconds: float = 10.0) -> dict[str, Any]:
        """Clear the cached load order and refresh the index and load order."""
        with self.lock:
            self._order = []
            self._order_info = {}
        return self.refresh_index(wait_seconds=wait_seconds)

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
        load_order_mode: str | None = None,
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
            if load_order_mode is not None:
                cfg.load_order_mode = validate_load_order_mode(load_order_mode)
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
                "loadOrderMode": cfg.load_order_mode,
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
            register_builtin_features()
            plugin_row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(record_count), 0) AS records, "
                "COALESCE(SUM(light), 0) AS lights FROM plugins"
            ).fetchone()
            archive_row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(file_count), 0) AS entries FROM archives"
            ).fetchone()
            cache_row = conn.execute(
                "SELECT (SELECT COUNT(*) FROM pex_scripts) AS pex_scripts, "
                "(SELECT COUNT(*) FROM pex_functions) AS pex_functions, "
                "(SELECT COUNT(*) FROM psc_sources) AS psc_sources, "
                "(SELECT COUNT(*) FROM nif_cache) AS nif_cache, "
                "(SELECT COUNT(*) FROM ref_cache) AS ref_cache"
            ).fetchone()
            meta_row = conn.execute(
                "SELECT value FROM meta WHERE key = 'last_indexed_at'"
            ).fetchone()
            feature_info = feature_cache_status(conn)
            db_path = index_db_path()
            db_size = 0
            for suffix in ("", "-wal"):
                candidate = Path(str(db_path) + suffix)
                try:
                    if candidate.is_file():
                        db_size += candidate.stat().st_size
                except OSError:
                    pass
            load_order_out: dict[str, Any] = {
                "mode": cfg.load_order_mode,
                "source": info.get("source"),
                "active": len(entries),
                "light": int(plugin_row["lights"] or 0),
                "missing": info.get("missing", []),
                "enabledInPluginsTxt": int(info.get("enabled_in_plugins_txt", 0)),
            }
            if info.get("note"):
                load_order_out["note"] = info["note"]
            if cfg.load_order_mode == "auto":
                warnings = auto_mode_warnings(plugins_path, loadorder_path)
                if warnings:
                    load_order_out["warnings"] = warnings
            out["loadOrder"] = load_order_out
            out["index"] = {
                "plugins": int(plugin_row["n"] or 0),
                "records": int(plugin_row["records"] or 0),
                "archives": int(archive_row["n"] or 0),
                "entries": int(archive_row["entries"] or 0),
                "pexScripts": int(cache_row["pex_scripts"] or 0),
                "pexFunctions": int(cache_row["pex_functions"] or 0),
                "pscSources": int(cache_row["psc_sources"] or 0),
                "nifCache": int(cache_row["nif_cache"] or 0),
                "refCache": int(cache_row["ref_cache"] or 0),
                "featureLevel": feature_info["featureLevel"],
                "missingCaches": feature_info["missingCaches"],
                "dbPath": str(db_path),
                "dbSizeMb": round(db_size / (1024 * 1024), 1),
            }
            if meta_row is not None:
                indexed_at = _iso_time(meta_row["value"])
                if indexed_at:
                    out["index"]["lastIndexedAt"] = indexed_at
            if not out["indexing"].get("running") and int(plugin_row["n"] or 0) < len(entries):
                out["hint"] = (
                    "Index is incomplete. Call skyrim_configure(full_rebuild=True) or "
                    "wait and call skyrim_status."
                )
            elif out["indexing"].get("errors"):
                out["hint"] = "Index build reported errors. See indexing.errors."
            return out

    def ensure_feature_cache(self, name: str, *, force: bool = False) -> bool:
        """Build one optional feature cache when missing, without a full re-index."""
        with self.lock:
            self._require_configured()
            try:
                return _ensure_feature_cache(
                    self._db().conn,
                    name,
                    data_dir=Path(self.cfg.data_dir) if self.cfg.data_dir else None,
                    progress=self.progress,
                    force=force,
                )
            except FeatureError as exc:
                raise EngineError(str(exc)) from exc

    # ------------------------------------------------------------- load order

    def _current_order(self) -> tuple[list[OrderEntry], dict]:
        if self._order:
            return self._order, self._order_info
        cfg = self.cfg
        if not cfg.data_dir:
            raise EngineError("Server is not configured. Call skyrim_configure(game_dir=...).")
        data_dir = Path(cfg.data_dir)
        plugins_path, loadorder_path = plugin_list_paths(cfg, data_dir)
        entries, info = build_load_order(
            data_dir, plugins_path, loadorder_path, mode=cfg.load_order_mode
        )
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
            out: dict[str, Any] = {
                "ok": True,
                "mode": info.get("mode"),
                "source": info.get("source"),
                "pluginsTxt": info.get("plugins_txt"),
                "loadorderTxt": info.get("loadorder_txt"),
                "missing": info.get("missing", []),
                "count": len(entries),
                "plugins": plugins,
            }
            if info.get("note"):
                out["note"] = info["note"]
            return out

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
                    names = [str(row["display_name"]) for row in rows.values()]
                    raise EngineError(
                        f"Plugin '{plugin_arg}' is not in the active load order. "
                        "Call skyrim_load_order to list active plugins.",
                        suggestions=closest_matches(str(plugin_arg), names, 5),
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
        candidate_sql = (
            "SELECT DISTINCT editor_id FROM records WHERE editor_id IS NOT NULL"
        )
        candidate_params: list[Any] = []
        if plugin_filter:
            candidate_sql += " AND (origin = ? OR plugin = ?)"
            candidate_params.extend([plugin_filter, plugin_filter])
        candidate_rows = conn.execute(candidate_sql, candidate_params).fetchall()
        suggestions = closest_matches(
            text, (str(row["editor_id"]) for row in candidate_rows), 5
        )
        error = (
            f"No record has EditorID '{text}' in the active index. EditorIDs are "
            "case-sensitive in display only; check the spelling or use skyrim_find_records "
            "for partial matches."
        )
        raise EngineError(error, suggestions=suggestions)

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
                    base_out: dict[str, Any] = {
                        "refId": self._format_refid(str(base["origin"]), int(base["object_id"]), rows),
                        "objectId": hex24(int(base["object_id"])),
                        "signature": str(base["signature"]),
                        "editorId": base["editor_id"],
                        "winningPlugin": str(base["plugin_display"]),
                        "model": base_model,
                    }
                    if base_model:
                        base_out["modelAssetPath"] = _model_asset_path(str(base_model))
                        model = base_model
                    out["base"] = base_out
                else:
                    out["base"] = {
                        "refId": hex32(int(record["base_form_id"])),
                        "resolved": False,
                    }
            if model:
                out["model"] = str(model)
                out["modelAssetPath"] = _model_asset_path(str(model))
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
            names = [
                str(item["display_name"])
                for item in self._db().conn.execute(
                    "SELECT display_name FROM plugins ORDER BY load_index"
                )
            ]
            raise EngineError(
                f"Plugin {name_key} is not indexed. Call skyrim_status to check indexing.",
                suggestions=closest_matches(name_key, names, 5),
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

    def _find_record(self, winner: dict) -> tuple[Any, Any]:
        plugin = self._get_plugin(str(winner["plugin"]))
        raw = int(winner["raw_form_id"])
        record = plugin.find_record(raw)
        if record is None:
            raise EngineError(
                f"Record {hex32(raw)} is not present in {winner['plugin_display']}. "
                "The plugin may have changed; retry after the index refresh."
            )
        return plugin, record

    def _vmad_bytes(self, winner: dict) -> bytes | None:
        _, record = self._find_record(winner)
        sub = record.find_subrecord(b"VMAD")
        if sub is None:
            return None
        return bytes(sub.raw_bytes)

    def _record_full_name(self, winner: dict) -> str | None:
        try:
            plugin = self._get_plugin(str(winner["plugin"]))
            record = plugin.find_record(int(winner["raw_form_id"]))
            if record is None:
                return None
            sub = record.find_subrecord(b"FULL")
            if sub is None:
                return None
            raw = bytes(sub.raw_bytes)
        except Exception:
            return None
        if not raw:
            return None
        if len(raw) == 4:
            candidate = raw.split(b"\x00", 1)[0]
            if candidate and all(32 <= byte < 127 for byte in candidate):
                return candidate.decode("ascii")
            return None
        candidate = raw.split(b"\x00", 1)[0]
        if not candidate:
            return None
        try:
            text = candidate.decode("utf-8")
        except UnicodeDecodeError:
            text = candidate.decode("cp1252", "replace")
        text = text.strip()
        return text or None

    def _resolve_vmad_identity(self, query: Any, plugin: str | None = None) -> dict:
        """Prefer an exact EditorID for plain text that is also valid hex."""
        text = str(query).strip()
        explicit_formid = (
            not isinstance(query, str)
            or text.lower().startswith("formid:")
            or text.lower().startswith("0x")
            or ":" in text
        )
        if not explicit_formid and text:
            conn = self._db().conn
            plugin_filter = plugin_key(plugin) if plugin else None
            sql = (
                "SELECT r.origin, r.object_id FROM records r "
                "JOIN plugins p ON p.name = r.plugin "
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
        return self._resolve_identity(query, plugin)

    def scene_info(self, query: Any, plugin: str | None = None) -> dict:
        """Return a structured summary view of one SCEN record."""
        from .scene_info import scene_info

        return scene_info(self, query, plugin=plugin)

    def vmad(self, query: Any, plugin: str | None = None) -> dict:
        """Decode attached Papyrus scripts and properties from a record VMAD."""
        with self.lock:
            self._require_configured()
            ident = self._resolve_vmad_identity(query, plugin)
            record = ident["record"]
            rows = self._plugin_rows()
            summary = self._summary_from_record(
                ident["match"], ident["origin"], ident["object_id"], record, rows
            )
            out: dict[str, Any] = {"ok": True, "query": str(query)}
            for key in (
                "refId",
                "signature",
                "editorId",
                "definitionPlugin",
                "winningPlugin",
                "loadIndex",
            ):
                if key in summary:
                    out[key] = summary[key]
            raw = self._vmad_bytes(record)
            if raw is None:
                out["hasVmad"] = False
                out["scriptCount"] = 0
                out["scripts"] = []
                out["hint"] = "This record has no VMAD subrecord."
                return out
            try:
                parsed = parse_vmad(raw, record_type=str(record["signature"]))
            except VmadError as exc:
                raise EngineError(
                    f"Cannot decode VMAD for {record['editor_id'] or query}: {exc}"
                ) from exc
            plugin_name = str(record["plugin"])
            masters = [
                str(master).lower()
                for master in json.loads(record["masters"] or "[]")
            ]

            def resolve_formid(raw_form_id: int, alias: int) -> dict:
                origin, object_id = origin_of_raw(
                    raw_form_id, masters, plugin_name
                )
                origin_row = rows.get(origin)
                source_plugin = (
                    str(origin_row["display_name"])
                    if origin_row is not None
                    else origin
                )
                resolved: dict[str, Any] = {
                    "formId": self._format_refid(origin, object_id, rows),
                    "objectId": hex24(object_id),
                    "sourcePlugin": source_plugin,
                }
                winner = self._winner(origin, object_id)
                if winner is None:
                    resolved["resolved"] = False
                    return resolved
                resolved["signature"] = str(winner["signature"])
                resolved["editorId"] = winner["editor_id"]
                resolved["name"] = self._record_full_name(winner)
                winning_plugin = str(winner["plugin_display"])
                if winning_plugin.lower() != source_plugin.lower():
                    resolved["winningPlugin"] = winning_plugin
                return resolved

            formatted = format_vmad(parsed, resolve_formid)
            out["hasVmad"] = True
            out["version"] = formatted["version"]
            out["objectFormat"] = formatted["objectFormat"]
            out["scriptCount"] = formatted["scriptCount"]
            out["scripts"] = formatted["scripts"]
            for key, value in formatted.items():
                if key in ("version", "objectFormat", "scriptCount", "scripts"):
                    continue
                out[key] = value
            return out

    def _decode_fields(self, winner: dict) -> tuple[list[dict] | None, str | None]:
        """Decode schema fields. Return (None, error message) on schema failures."""
        plugin, record = self._find_record(winner)
        failures: list[str] = []
        try:
            named = self._view_fields(self._semantic(), record)
            return fields_to_json(named), None
        except Exception as exc:
            failures.append(_short_error(exc))
        scoped = None
        try:
            scoped = bk.SemanticContext.for_plugin(self._schema_pkg, plugin)
            named = self._view_fields(scoped, record)
            return fields_to_json(named), None
        except Exception as exc:
            failures.append(_short_error(exc))
        finally:
            if scoped is not None:
                try:
                    scoped.close()
                except Exception:
                    pass
        return None, failures[0] if failures else "Schema decode failed."

    def _get_fields_full(self, winner: dict) -> tuple[list[dict] | None, str | None]:
        key = (
            f"fields:{winner['plugin']}:{int(winner['raw_form_id']):08X}:"
            f"{int(winner['plugin_mtime_ns'])}"
        )
        cached = self._field_mem.get(key)
        if cached is not None:
            self._field_mem.move_to_end(key)
            return cached, None
        conn = self._db().conn
        row = conn.execute("SELECT payload FROM object_cache WHERE key = ?", (key,)).fetchone()
        if row is not None:
            try:
                payload = json.loads(row["payload"])
                self._remember_fields(key, payload)
                return payload, None
            except ValueError:
                pass
        payload, decode_error = self._decode_fields(winner)
        if payload is None:
            return None, decode_error
        try:
            conn.execute(
                "INSERT OR REPLACE INTO object_cache(key, payload, created_at) VALUES(?, ?, ?)",
                (key, json.dumps(payload, ensure_ascii=False), time.time()),
            )
        except Exception:
            pass
        self._remember_fields(key, payload)
        return payload, None

    def _get_raw_subrecords(self, winner: dict) -> list[dict]:
        _, record = self._find_record(winner)
        return _raw_subrecords_from_record(record)

    def _fields_raw_fallback(
        self,
        query: Any,
        ident: dict,
        record: dict,
        rows: dict[str, dict],
        fields: list[str] | None,
        contains: str | None,
        max_chars: int,
        decode_error: str,
    ) -> dict:
        subrecords = self._get_raw_subrecords(record)
        terms = [str(term).strip().lower() for term in (fields or []) if str(term).strip()]
        if contains and str(contains).strip():
            terms.append(str(contains).strip().lower())
        total = len(subrecords)
        all_signatures = [str(item["signature"]) for item in subrecords]
        if terms:
            selected = [
                item for item in subrecords if _name_matches(str(item["signature"]), terms)
            ]
        else:
            selected = list(subrecords)
        cap = max(1000, min(int(max_chars), 60000))
        kept: list[dict] = []
        omitted: list[str] = []
        used = 0
        truncated = False
        for item in selected:
            piece = json.dumps(item, ensure_ascii=False)
            if kept and used + len(piece) > cap:
                truncated = True
                omitted.append(str(item["signature"]))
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
            "schemaDecoded": False,
            "decodeError": decode_error,
            "totalFields": total,
            "matchedFields": len(selected),
            "returnedFields": len(kept),
            "subrecords": kept,
        }
        if terms and not selected:
            out["availableSignatures"] = list(dict.fromkeys(all_signatures))
            out["hint"] = (
                "No subrecord signature matched. Use one of availableSignatures, "
                "try another substring, or omit the filter."
            )
        elif truncated:
            out["truncated"] = True
            out["omittedSubrecords"] = omitted[:40]
            out["hint"] = (
                "Response reached max_chars. Pass fields or contains with narrower "
                "signature substrings or raise max_chars."
            )
        return out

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
            payload, decode_error = self._get_fields_full(record)
            if payload is None:
                return self._fields_raw_fallback(
                    query,
                    ident,
                    record,
                    rows,
                    fields,
                    contains,
                    max_chars,
                    decode_error or "Schema decode failed.",
                )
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
                "schemaDecoded": True,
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

    def gamesetting(
        self,
        query: str | None = None,
        plugin: str | None = None,
        value_type: str | None = None,
        limit: int = 25,
    ) -> dict:
        from .gamesetting import search_gamesettings

        return search_gamesettings(
            self, query=query, plugin=plugin, value_type=value_type, limit=limit
        )

    def quest_info(self, query: Any, plugin: str | None = None) -> dict:
        from .quest_info import quest_info

        return quest_info(self, query, plugin=plugin)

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
            requested = normalize_asset_path(path)
            try:
                safe_relative_parts(requested)
            except ValueError as exc:
                raise EngineError(str(exc)) from exc
            data_dir = Path(self.cfg.data_dir or "")
            conn = self._db().conn

            def probe(asset_path: str) -> tuple[tuple[str, ...], dict | None, list]:
                parts = safe_relative_parts(asset_path)
                loose_item: dict | None = None
                try:
                    candidate = data_dir.joinpath(*parts)
                    if candidate.is_file():
                        loose_item = {
                            "path": str(candidate),
                            "size": int(candidate.stat().st_size),
                        }
                except OSError:
                    loose_item = None
                rows = conn.execute(
                    "SELECT a.display_name AS archive_display, e.size FROM entries e "
                    "JOIN archives a ON a.name = e.archive WHERE e.path = ? "
                    "ORDER BY a.display_name",
                    (asset_path,),
                ).fetchall()
                return parts, loose_item, list(rows)

            norm = requested
            alias_used = False
            parts, loose, raw_rows = probe(norm)
            if not loose and not raw_rows and not norm.startswith("meshes/"):
                alt = "meshes/" + norm
                alt_parts, alt_loose, alt_rows = probe(alt)
                if alt_loose or alt_rows:
                    norm = alt
                    alias_used = True
                    parts, loose, raw_rows = alt_parts, alt_loose, alt_rows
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
            if alias_used:
                out["requestedPath"] = requested
            if not out["found"]:
                basename = parts[-1]
                path_rows = conn.execute("SELECT DISTINCT path FROM entries").fetchall()
                out["suggestions"] = closest_path_matches(
                    basename, (str(row["path"]) for row in path_rows), 5
                )
            return out

    def asset_extract(
        self,
        path: str,
        out_dir: str | None = None,
        archive: str | None = None,
    ) -> dict:
        with self.lock:
            self._require_configured()
            requested = normalize_asset_path(path)
            try:
                safe_relative_parts(requested)
            except ValueError as exc:
                raise EngineError(str(exc)) from exc
            data_dir = Path(self.cfg.data_dir or "")
            conn = self._db().conn

            def probe(asset_path: str) -> tuple[tuple[str, ...], list, Path | None]:
                parts = safe_relative_parts(asset_path)
                rows = conn.execute(
                    "SELECT e.archive, e.raw_path, e.size, a.display_name AS archive_display, "
                    "a.path AS archive_path FROM entries e JOIN archives a ON a.name = e.archive "
                    "WHERE e.path = ? ORDER BY a.display_name",
                    (asset_path,),
                ).fetchall()
                candidate = data_dir.joinpath(*parts)
                loose_file: Path | None = None
                try:
                    if candidate.is_file():
                        loose_file = candidate
                except OSError:
                    loose_file = None
                return parts, list(rows), loose_file

            norm = requested
            alias_used = False
            parts, raw_rows, loose_candidate = probe(norm)
            if not raw_rows and loose_candidate is None and not norm.startswith("meshes/"):
                alt = "meshes/" + norm
                alt_parts, alt_rows, alt_loose = probe(alt)
                if alt_rows or alt_loose is not None:
                    norm = alt
                    alias_used = True
                    parts, raw_rows, loose_candidate = alt_parts, alt_rows, alt_loose
            alias_keys: dict[str, Any] = {"assetPath": norm}
            if alias_used:
                alias_keys["requestedPath"] = requested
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
                    archive_rows = conn.execute(
                        "SELECT display_name FROM archives ORDER BY display_name"
                    ).fetchall()
                    archive_suggestions = closest_matches(
                        str(archive),
                        (str(row["display_name"]) for row in archive_rows),
                        5,
                    )
                    raise EngineError(
                        f"Archive '{archive}' does not contain {norm}. "
                        f"Available matches: {available or 'none'}.",
                        suggestions=archive_suggestions,
                    )
            elif not raw_rows:
                chosen = None
            else:
                chosen = dict(raw_rows[0])

            if chosen is None:
                if loose_candidate is not None:
                    return {
                        "ok": True,
                        "source": "loose",
                        "path": str(loose_candidate),
                        "size": int(loose_candidate.stat().st_size),
                        **alias_keys,
                    }
                path_rows = conn.execute("SELECT DISTINCT path FROM entries").fetchall()
                raise EngineError(
                    f"Asset not found as a loose file or in indexed archives: {norm}",
                    suggestions=closest_path_matches(
                        norm, (str(row["path"]) for row in path_rows), 5
                    ),
                )

            if loose_candidate is not None and not archive:
                return {
                    "ok": True,
                    "source": "loose",
                    "path": str(loose_candidate),
                    "size": int(loose_candidate.stat().st_size),
                    **alias_keys,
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
                **alias_keys,
            }

    def find_by_model(
        self,
        pattern: str,
        plugin: str | None = None,
        signature: str | None = None,
        limit: int = 50,
    ) -> dict:
        with self.lock:
            self._require_configured()
            raw_pattern = str(pattern).strip()
            if not raw_pattern:
                raise EngineError("Model pattern is empty.")
            pat = normalize_model_pattern(raw_pattern)
            if not pat:
                raise EngineError("Model pattern is empty.")
            cap = max(1, min(int(limit), 200))
            where = ["r.model_path IS NOT NULL", "r.model_path != ''"]
            params: list[Any] = []
            sig = str(signature).strip().upper() if signature else ""
            if sig:
                where.append("r.signature = ?")
                params.append(sig)
            if plugin:
                key = plugin_key(plugin)
                where.append("(r.plugin = ? OR r.origin = ?)")
                params.extend([key, key])
            sql = (
                "SELECT r.origin, r.object_id, r.signature, r.editor_id, r.model_path, "
                "p.display_name AS plugin_display, p.load_index FROM records r "
                "JOIN plugins p ON p.name = r.plugin WHERE "
                + " AND ".join(where)
                + " ORDER BY p.load_index DESC, r.object_id, r.plugin"
            )
            conn = self._db().conn
            cursor = conn.execute(sql, params)
            rows = self._plugin_rows()
            data_dir = Path(self.cfg.data_dir or "")
            results: list[dict] = []
            seen: set[tuple[str, int]] = set()
            truncated = False
            for row in cursor:
                identity = (str(row["origin"]), int(row["object_id"]))
                if identity in seen:
                    continue
                seen.add(identity)
                model = str(row["model_path"])
                if not model_pattern_matches(pat, model):
                    continue
                if len(results) >= cap:
                    truncated = True
                    break
                asset_path = _model_asset_path(model)
                item: dict[str, Any] = {
                    "refId": self._format_refid(identity[0], identity[1], rows),
                    "objectId": hex24(identity[1]),
                    "signature": str(row["signature"]),
                    "editorId": row["editor_id"],
                    "model": model,
                    "modelAssetPath": asset_path,
                    "winningPlugin": str(row["plugin_display"]),
                    "asset": find_asset_source(data_dir, conn, asset_path),
                }
                definition = self._display_name(identity[0])
                if definition != item["winningPlugin"]:
                    item["definitionPlugin"] = definition
                results.append(item)
            return {
                "ok": True,
                "pattern": pat,
                "count": len(results),
                "truncated": truncated,
                "results": results,
            }

    def texture_info(self, path: str, archive: str | None = None) -> dict:
        with self.lock:
            self._require_configured()
            requested = normalize_asset_path(path)
            try:
                safe_relative_parts(requested)
            except ValueError as exc:
                raise EngineError(str(exc)) from exc
            if not requested.endswith(".dds"):
                raise EngineError(f"Path is not a .dds texture: {requested}")
            data_dir = Path(self.cfg.data_dir or "")
            conn = self._db().conn
            try:
                data, source, resolved_path, requested_path = read_asset(
                    data_dir,
                    conn,
                    requested,
                    archive=archive,
                    alias_meshes=False,
                )
            except AssetNotFound as exc:
                basename = requested.rsplit("/", 1)[-1]
                suggestions = conn.execute(
                    "SELECT DISTINCT path FROM entries WHERE path LIKE ? ESCAPE '\\' "
                    "ORDER BY path LIMIT 6",
                    (f"%{_escape_like(basename)}",),
                ).fetchall()
                error = EngineError(str(exc))
                if suggestions:
                    error.suggestions = [str(row["path"]) for row in suggestions]  # type: ignore[attr-defined]
                raise error from exc
            except AssetError as exc:
                raise EngineError(str(exc)) from exc
            try:
                info = parse_dds(data)
            except DdsError as exc:
                raise EngineError(f"Cannot decode {resolved_path}: {exc}") from exc
            out: dict[str, Any] = {
                "ok": True,
                "path": resolved_path,
                "source": source,
            }
            if requested_path is not None:
                out["requestedPath"] = requested_path
            out.update(info)
            return out

    # ------------------------------------------------------------------- nif

    def _load_nif(
        self,
        path: str,
        archive: str | None = None,
        geometry_fields: frozenset[str] | None = None,
        scene: bool = False,
    ) -> tuple[dict, dict, str, str | None]:
        requested = normalize_asset_path(path)
        try:
            safe_relative_parts(requested)
        except ValueError as exc:
            raise EngineError(str(exc)) from exc
        if not requested.endswith(".nif"):
            raise EngineError(f"Path is not a .nif asset: {requested}")
        data_dir = Path(self.cfg.data_dir or "")
        conn = self._db().conn

        def probe(asset_path: str) -> tuple[tuple[str, ...], list, Path, bool]:
            parts = safe_relative_parts(asset_path)
            rows = conn.execute(
                "SELECT e.archive, e.raw_path, e.size, a.display_name AS archive_display, "
                "a.path AS archive_path, a.mtime_ns AS archive_mtime_ns "
                "FROM entries e JOIN archives a ON a.name = e.archive "
                "WHERE e.path = ? ORDER BY a.display_name",
                (asset_path,),
            ).fetchall()
            loose_file = data_dir.joinpath(*parts)
            loose_exists = False
            try:
                loose_exists = loose_file.is_file()
            except OSError:
                loose_exists = False
            return parts, list(rows), loose_file, loose_exists

        norm = requested
        requested_path: str | None = None
        parts, rows, loose_path, loose_exists = probe(norm)
        if not loose_exists and not rows and not norm.startswith("meshes/"):
            alt = "meshes/" + norm
            alt_parts, alt_rows, alt_loose_path, alt_loose_exists = probe(alt)
            if alt_loose_exists or alt_rows:
                norm = alt
                requested_path = requested
                parts, rows, loose_path, loose_exists = (
                    alt_parts,
                    alt_rows,
                    alt_loose_path,
                    alt_loose_exists,
                )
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
                archive_rows = conn.execute(
                    "SELECT display_name FROM archives ORDER BY display_name"
                ).fetchall()
                raise EngineError(
                    f"Archive '{archive}' does not contain {norm}. "
                    f"Available matches: {available or 'none'}.",
                    suggestions=closest_matches(
                        str(archive),
                        (str(row["display_name"]) for row in archive_rows),
                        5,
                    ),
                )
        elif loose_exists:
            chosen_loose = True
        elif rows:
            chosen_row = dict(rows[0])
        else:
            path_rows = conn.execute("SELECT DISTINCT path FROM entries").fetchall()
            raise EngineError(
                f"NIF asset not found as a loose file or in indexed archives: {norm}. "
                "Use skyrim_asset_resolve to check the path.",
                suggestions=closest_path_matches(
                    norm, (str(row["path"]) for row in path_rows), 5
                ),
            )

        cache_prefix = (
            f"{NIF_CACHE_PREFIX}scene:{NIF_SCENE_CACHE_VERSION}:"
            if scene
            else NIF_CACHE_PREFIX
        )
        if chosen_loose:
            try:
                st = loose_path.stat()
            except OSError as exc:
                raise EngineError(f"Cannot read loose file {loose_path}: {exc}") from exc
            cache_key = (
                f"{cache_prefix}loose:{norm}:{int(st.st_size)}:{int(st.st_mtime_ns)}"
            )
            source: dict[str, Any] = {"kind": "loose", "path": str(loose_path)}
        else:
            assert chosen_row is not None
            display = str(chosen_row["archive_display"])
            cache_key = (
                f"{cache_prefix}archive:{norm}:{archive_key(display)}:"
                f"{int(chosen_row['archive_mtime_ns'])}:{int(chosen_row['size'])}:"
                f"{chosen_row['raw_path']}"
            )
            source = {"kind": "archive", "archive": display}

        raw_mode = geometry_fields is not None
        if not raw_mode:
            cached = self._nif_mem.get(cache_key)
            if cached is not None:
                self._nif_mem.move_to_end(cache_key)
                parsed, cached_source = cached
                return parsed, dict(cached_source), norm, requested_path
            row = conn.execute(
                "SELECT payload FROM nif_cache WHERE key = ?", (cache_key,)
            ).fetchone()
            if row is not None:
                try:
                    parsed = json.loads(row["payload"])
                    self._remember_nif(cache_key, parsed, source)
                    return parsed, source, norm, requested_path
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
            parsed = parse_nif(
                bytes(data),
                geometry_fields=geometry_fields,
                include_bounds=True,
                scene=scene,
            )
        except NifError as exc:
            raise EngineError(f"Cannot decode {norm}: {exc}") from exc
        if not raw_mode:
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO nif_cache(key, payload, created_at) VALUES(?, ?, ?)",
                    (cache_key, json.dumps(parsed, ensure_ascii=False), time.time()),
                )
            except Exception:
                pass
            self._remember_nif(cache_key, parsed, source)
        return parsed, source, norm, requested_path

    def _remember_nif(self, key: str, parsed: dict, source: dict) -> None:
        self._nif_mem[key] = (parsed, dict(source))
        self._nif_mem.move_to_end(key)
        while len(self._nif_mem) > MAX_MEM_NIFS:
            self._nif_mem.popitem(last=False)

    def nif_summary(self, path: str, archive: str | None = None) -> dict:
        with self.lock:
            self._require_configured()
            parsed, source, resolved_path, requested_path = self._load_nif(path, archive)
            summary = summarize_nif(parsed)
            out: dict[str, Any] = {
                "ok": True,
                "path": resolved_path,
                "source": source,
                "format": summary["format"],
                "blockCounts": summary["blockCounts"],
                "decodedBlockCount": summary["decodedBlockCount"],
                "incompleteBlocks": summary["incompleteBlocks"],
                "controllers": summary["controllers"],
                "shaders": summary["shaders"],
                "geometry": summary["geometry"],
            }
            if summary.get("geometryTruncated"):
                out["geometryTruncated"] = True
                out["geometryTotal"] = summary.get("geometryTotal", len(summary["geometry"]))
            if requested_path is not None:
                out["requestedPath"] = requested_path
            return out

    def nif_scene(
        self,
        path: str,
        archive: str | None = None,
        max_bones: int = DEFAULT_MAX_SKIN_BONES,
        max_partitions: int = DEFAULT_MAX_SKIN_PARTITIONS,
    ) -> dict:
        with self.lock:
            self._require_configured()
            parsed, source, resolved_path, requested_path = self._load_nif(
                path, archive, scene=True
            )
            scene = build_nif_scene(
                parsed, max_bones=max_bones, max_partitions=max_partitions
            )
            collision = scene.get(
                "collision",
                {"objects": [], "bodies": [], "shapes": [], "unsupported": []},
            )
            fmt = parsed.get("format", {})
            out: dict[str, Any] = {
                "ok": True,
                "path": resolved_path,
                "source": source,
                "format": {
                    "version": fmt.get("version"),
                    "blocks": fmt.get("blockCount"),
                    "roots": fmt.get("roots"),
                },
                "nodeCount": len(scene["nodes"]),
                "shapeCount": len(scene["shapes"]),
                "nodes": scene["nodes"],
                "shapes": scene["shapes"],
                "collisionObjectCount": len(collision.get("objects", [])),
                "collisionBodyCount": len(collision.get("bodies", [])),
                "collisionShapeCount": len(collision.get("shapes", [])),
                "collisionUnsupportedCount": len(
                    collision.get("unsupported", [])
                ),
                "collision": collision,
            }
            if requested_path is not None:
                out["requestedPath"] = requested_path
            return out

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
            parsed, source, resolved_path, requested_path = self._load_nif(path, archive)
            result = find_nif_blocks(
                parsed, block_type=block_type, limit=limit, max_chars=max_chars
            )
            fmt = parsed.get("format", {})
            out: dict[str, Any] = {
                "ok": True,
                "path": resolved_path,
                "source": source,
                "format": {
                    "version": fmt.get("version"),
                    "blocks": fmt.get("blockCount"),
                    "roots": fmt.get("roots"),
                },
            }
            if requested_path is not None:
                out["requestedPath"] = requested_path
            out.update(result)
            return out

    def nif_geometry(
        self,
        path: str,
        shape: str | None = None,
        block_index: int | None = None,
        include: list[str] | None = None,
        limit: int = 20,
        max_vertices: int = 512,
        max_triangles: int = 1024,
        max_chars: int = MAX_FIELD_CHARS_DEFAULT,
        archive: str | None = None,
        max_bones: int = DEFAULT_MAX_SKIN_BONES,
        max_partitions: int = DEFAULT_MAX_SKIN_PARTITIONS,
    ) -> dict:
        with self.lock:
            self._require_configured()
            allowed = {
                "positions",
                "uvs",
                "normals",
                "tangents",
                "colors",
                "skin",
                "triangles",
            }
            want: set[str] = set()
            if include:
                for entry in include:
                    key = str(entry).strip().lower()
                    if key in ("all", "*"):
                        want.update(allowed)
                    elif key in ("vertices", "positions"):
                        want.add("positions")
                    elif key in ("bones", "skinning", "skin", "skinweights"):
                        want.add("skin")
                    elif key in allowed:
                        want.add(key)
                    else:
                        raise EngineError(
                            f"Unknown include entry '{entry}'. Allowed: positions (or vertices), "
                            "uvs, normals, tangents, colors, skin, triangles, or all."
                        )
            parsed, source, resolved_path, requested_path = self._load_nif(
                path, archive, geometry_fields=frozenset(want) if want else None
            )
            parsed_blocks = parsed.get("parsed", [])
            all_shapes = [
                block
                for block in parsed_blocks
                if block["type"] in GEOMETRY_BLOCK_TYPES
            ]
            if not all_shapes:
                raise EngineError(f"No decoded geometry blocks in {resolved_path}.")
            if block_index is not None:
                selected = [
                    block
                    for block in all_shapes
                    if int(block["index"]) == int(block_index)
                ]
                if not selected:
                    available = [int(block["index"]) for block in all_shapes]
                    raise EngineError(
                        f"Block index {block_index} is not a geometry block in "
                        f"{resolved_path}. Geometry indexes: {available[:30]}."
                    )
            elif shape is not None and str(shape).strip():
                term = str(shape).strip().lower()
                selected = [
                    block
                    for block in all_shapes
                    if term in str(block.get("data", {}).get("name", "")).lower()
                ]
                if not selected:
                    names = [
                        str(block.get("data", {}).get("name"))
                        for block in all_shapes
                        if block.get("data", {}).get("name")
                    ]
                    raise EngineError(
                        f"No geometry shape name contains '{shape}' in {resolved_path}.",
                        suggestions=closest_matches(str(shape), names, 5),
                    )
            else:
                selected = all_shapes

            matched = len(selected)
            shape_cap = max(1, min(int(limit), 100))
            vertex_cap = max(1, min(int(max_vertices), 50000))
            triangle_cap = max(1, min(int(max_triangles), 100000))
            bone_cap = max(1, min(int(max_bones), 4096))
            partition_cap = max(1, min(int(max_partitions), 1024))
            budget = max(1000, min(int(max_chars), 60000))
            by_index = {int(block["index"]): block for block in parsed_blocks}
            vertex_keys = (
                "positions",
                "uvs",
                "normals",
                "tangents",
                "colors",
                "skinWeights",
                "skinBones",
            )
            results: list[dict] = []
            used = 0
            truncated_shapes = matched > shape_cap
            for block in selected:
                if len(results) >= shape_cap:
                    break
                view = enrich_nif_block(parsed, block, by_index)
                skin_info = resolve_nif_skin_info(
                    parsed,
                    block.get("data", {}),
                    max_bones=bone_cap,
                    max_partitions=partition_cap,
                    max_vertices=vertex_cap,
                    max_triangles=triangle_cap,
                    include_partition_data="skin" in want,
                    by_index=by_index,
                )
                has_skin = bool(skin_info.get("hasSkin"))
                view["hasSkin"] = has_skin
                view["skin"] = skin_info if has_skin else None
                vertices_truncated = False
                for key in vertex_keys:
                    value = view.get(key)
                    if isinstance(value, list) and len(value) > vertex_cap:
                        view[key] = value[:vertex_cap]
                        vertices_truncated = True
                if vertices_truncated and any(
                    key in view for key in ("skinWeights", "skinBones")
                ):
                    view["skinTruncated"] = True
                triangles_truncated = False
                triangle_value = view.get("triangles")
                if (
                    isinstance(triangle_value, list)
                    and len(triangle_value) > triangle_cap
                ):
                    view["triangles"] = triangle_value[:triangle_cap]
                    triangles_truncated = True
                if vertices_truncated:
                    view["verticesTruncated"] = True
                if triangles_truncated:
                    view["trianglesTruncated"] = True
                if has_skin:
                    if skin_info.get("bonesTruncated"):
                        view["bonesTruncated"] = True
                    if skin_info.get("truncated"):
                        view["skinTruncated"] = True
                piece = len(json.dumps(view, ensure_ascii=False))
                if piece > budget:
                    for _ in range(24):
                        changed = False
                        for key in vertex_keys + ("triangles",):
                            value = view.get(key)
                            if isinstance(value, list) and len(value) > 1:
                                half = max(1, len(value) // 2)
                                view[key] = value[:half]
                                if key == "triangles":
                                    view["trianglesTruncated"] = True
                                else:
                                    view["verticesTruncated"] = True
                                    if key in ("skinWeights", "skinBones"):
                                        view["skinTruncated"] = True
                                changed = True
                        if has_skin and _trim_skin_partition_arrays(skin_info):
                            view["skinTruncated"] = True
                            changed = True
                        piece = len(json.dumps(view, ensure_ascii=False))
                        if piece <= budget or not changed:
                            break
                if results and used + piece > budget:
                    truncated_shapes = True
                    break
                if piece > budget:
                    truncated_shapes = True
                    break
                results.append(view)
                used += piece + 2

            fmt = parsed.get("format", {})
            out: dict[str, Any] = {
                "ok": True,
                "path": resolved_path,
                "source": source,
                "format": {
                    "version": fmt.get("version"),
                    "blocks": fmt.get("blockCount"),
                    "roots": fmt.get("roots"),
                },
                "matchedShapes": matched,
                "returnedShapes": len(results),
                "truncatedShapes": truncated_shapes,
                "geometry": results,
            }
            if requested_path is not None:
                out["requestedPath"] = requested_path
            return out

    # --------------------------------------------------------------- scripts

    def _archive_priority(self, display: str, plugin_rows: dict[str, dict]) -> int:
        stem = str(display).lower()
        for suffix in (".bsa", ".ba2"):
            if stem.endswith(suffix):
                stem = stem[: -len(suffix)]
        best = 0
        for name_key, row in plugin_rows.items():
            plugin_stem = name_key.rsplit(".", 1)[0]
            if plugin_stem == stem:
                best = max(best, int(row["load_index"]) + 1)
        return best

    def _sort_pex_rows(self, rows: list[dict]) -> list[dict]:
        plugin_rows = self._plugin_rows()

        def sort_key(row: dict):
            loose = 0 if int(row["is_loose"]) else 1
            priority = (
                10_000 if int(row["is_loose"]) else self._archive_priority(str(row["source_display"]), plugin_rows)
            )
            return (loose, -priority, str(row["source_display"]).lower(), int(row["id"]))

        return sorted(rows, key=sort_key)

    def _pick_pex_row(self, rows: list[dict]) -> dict:
        return self._sort_pex_rows(rows)[0]

    def _select_pex_row(self, script: str, archive: str | None = None) -> tuple[dict, list[dict]]:
        text = str(script).strip()
        name_key = _script_name_key(text)
        if not name_key:
            raise EngineError("Script name is empty.")
        raw_path = text.strip().strip('"').replace("\\", "/").lower()
        if raw_path.startswith("data/"):
            raw_path = raw_path[5:]
        has_dir = "/" in raw_path
        conn = self._db().conn
        rows = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM pex_scripts WHERE script_name = ? COLLATE NOCASE", (name_key,)
            )
        ]
        if has_dir and rows:
            stem = raw_path
            for suffix in (".pex", ".psc"):
                if stem.endswith(suffix):
                    stem = stem[: -len(suffix)]
                    break
            path_rows = [row for row in rows if str(row["path"]).rsplit(".", 1)[0] == stem]
            if path_rows:
                rows = path_rows
        if archive:
            wanted = archive_key(archive)
            filtered = [
                row
                for row in rows
                if archive_key(str(row["source_display"])) == wanted
                or str(row["source_key"]).lower() == f"archive:{wanted}"
            ]
            if not filtered:
                available = sorted({str(row["source_display"]) for row in rows})
                archive_rows = conn.execute(
                    "SELECT display_name FROM archives ORDER BY display_name"
                ).fetchall()
                raise EngineError(
                    f"Archive '{archive}' does not provide script '{text}'. "
                    f"Available sources: {available or 'none'}.",
                    suggestions=closest_matches(
                        str(archive),
                        (str(row["display_name"]) for row in archive_rows),
                        5,
                    ),
                )
            rows = filtered
        if not rows:
            sources_count = conn.execute("SELECT COUNT(*) AS n FROM pex_sources").fetchone()["n"]
            if not sources_count:
                raise EngineError(
                    "The compiled script index is empty. The index may still be building; "
                    "call skyrim_status to check indexing."
                )
            script_rows = conn.execute(
                "SELECT DISTINCT script_name FROM pex_scripts"
            ).fetchall()
            suggestions = closest_matches(
                name_key, (str(row["script_name"]) for row in script_rows), 5
            )
            raise EngineError(
                f"No compiled script named '{text}' is indexed. "
                "Pass a script name such as Quest or a path such as source\\scripts\\quest.psc.",
                suggestions=suggestions,
            )
        row = self._pick_pex_row(rows)
        return row, rows

    def _read_pex_bytes(self, row: dict) -> bytes:
        """Read the .pex bytes for one indexed pex_scripts row."""
        rel_path = str(row["path"])
        if int(row["is_loose"]) or str(row["source_key"]) == "loose":
            try:
                parts = safe_relative_parts(rel_path)
            except ValueError as exc:
                raise EngineError(str(exc)) from exc
            data_dir = Path(self.cfg.data_dir or "")
            file_path = data_dir
            for index, part in enumerate(parts):
                want_file = index == len(parts) - 1
                candidate = file_path / part
                found = candidate.is_file() if want_file else candidate.is_dir()
                if not found:
                    try:
                        match = next(
                            (
                                child
                                for child in file_path.iterdir()
                                if child.name.lower() == part.lower()
                                and (
                                    child.is_file()
                                    if want_file
                                    else child.is_dir()
                                )
                            ),
                            None,
                        )
                    except OSError:
                        match = None
                    if match is not None:
                        candidate = match
                        found = True
                file_path = candidate
                if not found:
                    break
            if not file_path.is_file():
                raise EngineError(f"Loose PEX file is missing: {file_path}")
            try:
                return file_path.read_bytes()
            except OSError as exc:
                raise EngineError(f"Cannot read loose PEX file {file_path}: {exc}") from exc

        conn = self._db().conn
        source_key = str(row["source_key"])
        if source_key.startswith("archive:"):
            archive_name = source_key.split(":", 1)[1]
        else:
            archive_name = archive_key(str(row["source_display"]))
        archive_row = conn.execute(
            "SELECT path, display_name FROM archives WHERE name = ?",
            (archive_name,),
        ).fetchone()
        if archive_row is None:
            raise EngineError(
                f"Archive '{row['source_display']}' is not indexed for script "
                f"'{row['script_name']}'. Re-index with skyrim_configure(full_rebuild=True)."
            )
        entry = conn.execute(
            "SELECT raw_path FROM entries WHERE archive = ? AND path = ?",
            (archive_name, rel_path),
        ).fetchone()
        if entry is None:
            raise EngineError(
                f"Archive '{archive_row['display_name']}' no longer contains "
                f"{rel_path}. Re-index with skyrim_configure(full_rebuild=True)."
            )
        archive_path = Path(str(archive_row["path"]))
        if not archive_path.is_file():
            raise EngineError(f"Archive file is missing: {archive_path}")
        raw_path = str(entry["raw_path"])
        handle = bk.Archive.open(archive_path)
        try:
            data = handle.extract(raw_path)
            if data is None:
                data = handle.extract(rel_path)
        finally:
            handle.close()
        if data is None:
            raise EngineError(
                f"Archive {archive_row['display_name']} does not yield data for {rel_path}."
            )
        return bytes(data)

    def _raise_script_graph_error(self, exc: script_graph.ScriptGraphError) -> None:
        error = EngineError(str(exc))
        if exc.suggestions:
            error.suggestions = exc.suggestions  # type: ignore[attr-defined]
        raise error from exc

    def script_callers(
        self,
        function: str | None = None,
        event: str | None = None,
        parent: str | None = None,
        limit: int = 50,
    ) -> dict:
        with self.lock:
            self._require_configured()
            try:
                return script_graph.find_callers(
                    self._db().conn,
                    function=function,
                    event=event,
                    parent=parent,
                    limit=limit,
                    pick_row=self._pick_pex_row,
                )
            except script_graph.ScriptGraphError as exc:
                self._raise_script_graph_error(exc)

    def script_call_graph(
        self,
        script: str | None = None,
        function: str | None = None,
        limit: int = 50,
    ) -> dict:
        with self.lock:
            self._require_configured()
            try:
                return script_graph.call_graph(
                    self._db().conn,
                    script=script,
                    function=function,
                    limit=limit,
                    pick_row=self._pick_pex_row,
                )
            except script_graph.ScriptGraphError as exc:
                self._raise_script_graph_error(exc)

    def script_info(
        self,
        script: str,
        archive: str | None = None,
        function: str | None = None,
        max_chars: int = MAX_FIELD_CHARS_DEFAULT,
    ) -> dict:
        with self.lock:
            self._require_configured()
            text = str(script).strip()
            name_key = _script_name_key(text)
            row, rows = self._select_pex_row(script, archive)
            conn = self._db().conn
            script_id = int(row["id"])
            function_rows = conn.execute(
                "SELECT * FROM pex_functions WHERE script_id = ? ORDER BY rowid", (script_id,)
            ).fetchall()
            property_rows = conn.execute(
                "SELECT * FROM pex_properties WHERE script_id = ? ORDER BY rowid", (script_id,)
            ).fetchall()
            variable_rows = conn.execute(
                "SELECT * FROM pex_variables WHERE script_id = ? ORDER BY rowid", (script_id,)
            ).fetchall()

            properties: list[dict] = []
            for row_p in property_rows:
                flags = int(row_p["flags"])
                access = [name for bit, name in ((1, "read"), (2, "write"), (4, "auto")) if flags & bit]
                item: dict[str, Any] = {
                    "name": row_p["name"],
                    "type": row_p["type"],
                    "flags": access,
                }
                if row_p["doc"]:
                    item["doc"] = row_p["doc"]
                properties.append(item)

            variables = [
                {
                    "name": row_v["name"],
                    "type": row_v["type"],
                    "default": json.loads(row_v["default_value"]),
                }
                for row_v in variable_rows
            ]

            filter_term = function.strip().lower() if function and str(function).strip() else None
            budget = max(1000, min(int(max_chars), 60000))
            functions: list[dict] = []
            omitted: list[str] = []
            used = 0
            all_names: list[str] = []
            for row_f in function_rows:
                fname = str(row_f["name"])
                if filter_term is not None:
                    all_names.append(fname)
                    if filter_term not in fname.lower():
                        continue
                params = json.loads(row_f["params"] or "[]")
                calls = json.loads(row_f["calls"] or "[]")
                flags = int(row_f["flags"])
                f_item: dict[str, Any] = {
                    "name": fname,
                    "returnType": row_f["return_type"],
                    "params": [f"{param.get('name')}: {param.get('type')}" for param in params],
                }
                if row_f["state"]:
                    f_item["state"] = row_f["state"]
                if flags & 2:
                    f_item["native"] = True
                if flags & 1:
                    f_item["global"] = True
                if row_f["doc"]:
                    f_item["doc"] = row_f["doc"]
                if calls:
                    f_item["calls"] = calls
                if row_f["lines"]:
                    try:
                        f_item["lines"] = json.loads(row_f["lines"])
                    except ValueError:
                        pass
                piece = len(json.dumps(f_item, ensure_ascii=False))
                if functions and used + piece > budget:
                    omitted.append(fname)
                    continue
                functions.append(f_item)
                used += piece + 2

            compiled_at = int(row["compiled_at"] or 0)
            out: dict[str, Any] = {
                "ok": True,
                "script": str(row["script_name"]),
                "parent": str(row["parent"]),
                "source": (
                    {"kind": "loose", "path": str(row["path"])}
                    if int(row["is_loose"])
                    else {"kind": "archive", "archive": str(row["source_display"])}
                ),
            }
            if len(rows) > 1:
                out["sources"] = sorted(
                    {"loose" if int(item["is_loose"]) else str(item["source_display"]) for item in rows}
                )
            if row["doc"]:
                out["doc"] = row["doc"]
            if row["auto_state"]:
                out["autoState"] = row["auto_state"]
            try:
                flag_names = json.loads(row["user_flag_names"] or "[]")
            except ValueError:
                flag_names = []
            if flag_names:
                out["userFlags"] = flag_names
            if row["source_file"]:
                out["sourceFile"] = row["source_file"]
            if compiled_at:
                out["compiledAt"] = _iso_time(compiled_at) or compiled_at
            if row["compiler_user"]:
                out["compiledBy"] = row["compiler_user"]
            source_text = conn.execute(
                "SELECT display_path FROM psc_sources WHERE file_name = ? COLLATE NOCASE "
                "ORDER BY LENGTH(display_path), display_path LIMIT 1",
                (f"{name_key}.psc",),
            ).fetchone()
            if source_text is not None:
                out["sourceTextPath"] = str(source_text["display_path"])
            if variables:
                out["variables"] = variables
            out["properties"] = properties
            out["functions"] = functions
            out["functionCount"] = len(function_rows)
            if filter_term is not None and not functions and (not omitted):
                out["availableFunctions"] = sorted(set(all_names))[:80]
                out["hint"] = (
                    "No function name matched. Use one of availableFunctions or omit function."
                )
            elif omitted:
                out["truncated"] = True
                out["omittedFunctions"] = omitted[:80]
                out["hint"] = (
                    "Response reached max_chars. Pass function with a function-name substring "
                    "or raise max_chars."
                )
            return out

    def script_disassemble(
        self,
        script: str,
        function: str,
        state: str | None = None,
        archive: str | None = None,
        max_instructions: int = DEFAULT_MAX_INSTRUCTIONS,
        max_chars: int = MAX_FIELD_CHARS_DEFAULT,
    ) -> dict:
        with self.lock:
            self._require_configured()
            if not str(function).strip():
                raise EngineError("Function name is empty.")
            row, _rows = self._select_pex_row(script, archive)
            data = self._read_pex_bytes(row)
            try:
                decoded = disassemble_pex(
                    data,
                    str(function),
                    state=state,
                    script=str(row["script_name"]),
                )
            except DisasmError as exc:
                raise EngineError(str(exc), suggestions=exc.suggestions) from exc
            except PexError as exc:
                raise EngineError(
                    f"Cannot decode PEX for script '{row['script_name']}': {exc}"
                ) from exc
            bounded = bound_instructions(
                decoded["instructions"],
                max_instructions=max_instructions,
                max_chars=max_chars,
            )
            flags = int(decoded.get("flags", 0))
            out: dict[str, Any] = {
                "ok": True,
                "script": str(row["script_name"]),
                "state": decoded["state"],
                "function": decoded["function"],
                "returnType": decoded["returnType"],
                "params": [
                    f"{item.get('name')}: {item.get('type')}"
                    for item in decoded["params"]
                ],
                "locals": [
                    f"{item.get('name')}: {item.get('type')}"
                    for item in decoded["locals"]
                ],
                "source": (
                    {"kind": "loose", "path": str(row["path"])}
                    if int(row["is_loose"])
                    else {"kind": "archive", "archive": str(row["source_display"])}
                ),
                "path": str(row["path"]),
                "instructionCount": int(decoded["instructionCount"]),
                "returnedInstructions": int(bounded["returnedInstructions"]),
                "instructions": bounded["instructions"],
                "truncated": bool(bounded["truncated"]),
            }
            if flags & 2:
                out["native"] = True
            if flags & 1:
                out["global"] = True
            if decoded.get("doc"):
                out["doc"] = str(decoded["doc"])
            if bounded["truncated"]:
                out["truncatedBy"] = bounded["truncatedBy"]
                out["omittedInstructions"] = int(bounded["omittedInstructions"])
                out["hint"] = (
                    "The instruction listing reached a size limit. Pass a higher "
                    "max_instructions or max_chars to read more of this function."
                )
            return out

    def find_scripts(
        self,
        query: str | None = None,
        extends: str | None = None,
        has_function: str | None = None,
        has_property: str | None = None,
        calls: str | None = None,
        limit: int = 30,
    ) -> dict:
        with self.lock:
            self._require_configured()
            if not any(
                value and str(value).strip()
                for value in (query, extends, has_function, has_property, calls)
            ):
                raise EngineError(
                    "Provide at least one filter: query, extends, has_function, "
                    "has_property, or calls."
                )
            conn = self._db().conn
            where: list[str] = []
            params: list[Any] = []
            q = str(query).strip() if query else ""
            if q:
                where.append("s.script_name LIKE ? ESCAPE '\\'")
                params.append(f"%{_escape_like(q)}%")
            fn = str(has_function).strip() if has_function else ""
            if fn:
                where.append(
                    "EXISTS (SELECT 1 FROM pex_functions f WHERE f.script_id = s.id "
                    "AND f.name = ? COLLATE NOCASE)"
                )
                params.append(fn)
            prop = str(has_property).strip() if has_property else ""
            if prop:
                where.append(
                    "EXISTS (SELECT 1 FROM pex_properties p WHERE p.script_id = s.id "
                    "AND p.name = ? COLLATE NOCASE)"
                )
                params.append(prop)
            call_term = str(calls).strip() if calls else ""
            if call_term:
                where.append(
                    "EXISTS (SELECT 1 FROM pex_functions f WHERE f.script_id = s.id "
                    "AND f.calls LIKE ? ESCAPE '\\')"
                )
                params.append(f"%{_escape_like(call_term)}%")
            sql = "SELECT s.* FROM pex_scripts s"
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY s.script_name COLLATE NOCASE, s.id"
            rows = [dict(row) for row in conn.execute(sql, params)]

            descendants: set[str] | None = None
            ext = str(extends).strip() if extends else ""
            if ext:
                target = _script_name_key(ext)
                parent_rows = conn.execute(
                    "SELECT LOWER(script_name) AS name, LOWER(parent) AS parent FROM pex_scripts"
                ).fetchall()
                children: dict[str, set[str]] = {}
                for item in parent_rows:
                    children.setdefault(str(item["parent"]), set()).add(str(item["name"]))
                seen: set[str] = set()
                stack = [target]
                while stack:
                    current = stack.pop()
                    for child in children.get(current, ()):
                        if child not in seen:
                            seen.add(child)
                            stack.append(child)
                descendants = seen

            if descendants is not None:
                rows = [row for row in rows if str(row["script_name"]).lower() in descendants]
            grouped: dict[str, list[dict]] = {}
            for row in rows:
                grouped.setdefault(str(row["script_name"]).lower(), []).append(row)
            chosen = [self._pick_pex_row(group) for group in grouped.values()]
            chosen.sort(key=lambda row: (str(row["script_name"]).lower(), str(row["source_display"]).lower()))
            cap = max(1, min(int(limit), 100))
            results = []
            for row in chosen[:cap]:
                results.append(
                    {
                        "script": str(row["script_name"]),
                        "parent": str(row["parent"]),
                        "source": "loose" if int(row["is_loose"]) else str(row["source_display"]),
                        "functions": int(row["function_count"]),
                        "properties": int(row["property_count"]),
                    }
                )
            out: dict[str, Any] = {
                "ok": True,
                "count": len(results),
                "totalMatched": len(chosen),
                "truncated": len(chosen) > cap,
                "results": results,
            }
            if not chosen and conn.execute("SELECT COUNT(*) AS n FROM pex_sources").fetchone()["n"] == 0:
                out["hint"] = (
                    "The compiled script index is empty. The index may still be building; "
                    "call skyrim_status to check indexing."
                )
            return out

    def script_source(
        self,
        script: str | None = None,
        path: str | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        max_lines: int = 120,
        max_chars: int = 12000,
    ) -> dict:
        with self.lock:
            self._require_configured()
            if not script and not path:
                raise EngineError("Pass script (a source script name) or path.")
            conn = self._db().conn
            rows: list[Any] = []
            if path:
                key = _script_path_key(path)
                rows = conn.execute(
                    "SELECT path, display_path, content FROM psc_sources WHERE path = ?", (key,)
                ).fetchall()
            else:
                raw = str(script).strip().strip('"').replace("\\", "/")
                name_key = _script_name_key(str(script))
                if "/" in raw:
                    key = _script_path_key(raw)
                    rows = conn.execute(
                        "SELECT path, display_path, content FROM psc_sources WHERE path = ?", (key,)
                    ).fetchall()
                if not rows:
                    rows = conn.execute(
                        "SELECT path, display_path, content FROM psc_sources "
                        "WHERE file_name = ? COLLATE NOCASE ORDER BY LENGTH(display_path), display_path",
                        (f"{name_key}.psc",),
                    ).fetchall()
            if not rows:
                total = int(conn.execute("SELECT COUNT(*) AS n FROM psc_sources").fetchone()["n"])
                if total == 0:
                    raise EngineError(
                        "No loose .psc source files are indexed under the Data folder. "
                        "Compiled PEX metadata tools still work; source text needs loose .psc files."
                    )
                source_rows = conn.execute(
                    "SELECT DISTINCT display_path FROM psc_sources"
                ).fetchall()
                suggestions = closest_path_matches(
                    str(path or script or ""),
                    (str(item["display_path"]) for item in source_rows),
                    5,
                )
                raise EngineError(
                    f"No loose .psc source file matches '{path or script}'. "
                    "Pass a script file name such as Quest or a path such as source\\scripts\\quest.psc.",
                    suggestions=suggestions,
                )

            row = rows[0]
            content = str(row["content"])
            lines = content.splitlines()
            total_lines = len(lines)
            start = max(1, int(start_line) if start_line is not None else 1)
            if start > total_lines:
                raise EngineError(
                    f"start_line {start} is beyond the file length of {total_lines} lines for {row['display_path']}."
                )
            end = total_lines if end_line is None else min(total_lines, int(end_line))
            if end < start:
                raise EngineError(f"end_line {end} is before start_line {start}.")
            max_lines_clamped = max(1, min(int(max_lines), 400))
            last_allowed = min(end, start + max_lines_clamped - 1)
            budget = max(500, min(int(max_chars), 30000))
            out_lines: list[dict] = []
            used = 0
            last_returned = start - 1
            for number in range(start, last_allowed + 1):
                text_line = lines[number - 1]
                if len(text_line) > 1000:
                    text_line = text_line[:1000] + "...<line trimmed>"
                piece = len(text_line) + 20
                if out_lines and used + piece > budget:
                    break
                out_lines.append({"line": number, "text": text_line})
                used += piece
                last_returned = number

            out: dict[str, Any] = {
                "ok": True,
                "script": Path(str(row["display_path"])).stem,
                "path": str(row["display_path"]),
                "totalLines": total_lines,
                "startLine": start,
                "endLine": last_returned,
                "lines": out_lines,
                "truncated": last_returned < end,
            }
            if len(rows) > 1:
                out["otherPaths"] = [str(item["display_path"]) for item in rows[1:6]]
            if out["truncated"]:
                out["hint"] = (
                    f"Pass start_line={last_returned + 1} to read the next part, or set path to "
                    "choose another matching source file."
                )
            return out

    def search_scripts(
        self,
        pattern: str,
        path_filter: str | None = None,
        case_sensitive: bool = False,
        regex: bool = False,
        limit: int = 30,
    ) -> dict:
        with self.lock:
            self._require_configured()
            text = str(pattern)
            if not text.strip():
                raise EngineError("Search pattern is empty.")
            conn = self._db().conn
            total_rows = int(conn.execute("SELECT COUNT(*) AS n FROM psc_sources").fetchone()["n"])
            if total_rows == 0:
                raise EngineError(
                    "No loose .psc source files are indexed under the Data folder, so text "
                    "search has nothing to scan. PEX metadata tools still work."
                )
            sql = "SELECT display_path, content FROM psc_sources"
            params: list[Any] = []
            if path_filter and str(path_filter).strip():
                needle = normalize_asset_path(str(path_filter))
                sql += " WHERE LOWER(display_path) LIKE ? ESCAPE '\\'"
                params.append(f"%{_escape_like(needle)}%")
            sql += " ORDER BY display_path COLLATE NOCASE"
            rows = conn.execute(sql, params).fetchall()
            flags = 0 if case_sensitive else re.IGNORECASE
            try:
                compiled = re.compile(text if regex else re.escape(text), flags)
            except re.error as exc:
                raise EngineError(f"Invalid regular expression: {exc}") from exc
            cap = max(1, min(int(limit), 100))
            matches: list[dict] = []
            truncated = False
            files_scanned = 0
            for row in rows:
                files_scanned += 1
                content = str(row["content"])
                for number, line in enumerate(content.splitlines(), 1):
                    if not compiled.search(line):
                        continue
                    if len(matches) >= cap:
                        truncated = True
                        break
                    snippet = line.strip()
                    if len(snippet) > 240:
                        snippet = snippet[:240] + "...<trimmed>"
                    matches.append(
                        {"path": str(row["display_path"]), "line": number, "text": snippet}
                    )
                if truncated:
                    break
            return {
                "ok": True,
                "pattern": text,
                "returned": len(matches),
                "truncated": truncated,
                "filesSearched": files_scanned,
                "filesTotal": len(rows),
                "matches": matches,
            }

    # ----------------------------------------------------- reverse references

    def _describe_reference(self, prow: dict, raw_fid: int, raw_target: int) -> dict:
        pname = str(prow["name"])
        masters = [str(master).lower() for master in json.loads(prow["masters"] or "[]")]
        high = (raw_fid >> 24) & 0xFF
        origin = masters[high] if high < len(masters) else pname
        object_id = raw_fid & 0xFFFFFF
        fields: list[str] = []
        subrecords: list[str] = []
        record = None
        plugin = None
        try:
            plugin = self._get_plugin(pname)
            record = plugin.find_record(raw_fid)
        except Exception:
            record = None
        if record is None:
            return {
                "origin": origin,
                "object": object_id,
                "fields": fields,
                "subrecords": subrecords,
            }
        try:
            pattern = struct.pack("<I", raw_target)
            for index in range(record.subrecord_count()):
                try:
                    sub = record.subrecord_at(index)
                    raw_bytes = sub.raw_bytes
                except Exception:
                    continue
                if pattern in raw_bytes:
                    sig = sub.signature
                    text = (
                        bytes(sig).decode("ascii", "replace")
                        if isinstance(sig, (bytes, bytearray))
                        else str(sig)
                    )
                    if text not in subrecords:
                        subrecords.append(text)
                    if len(subrecords) >= 12:
                        break
        except Exception:
            pass
        try:
            named = None
            try:
                named = self._view_fields(self._semantic(), record)
            except Exception:
                try:
                    if self._schema_pkg is None:
                        self._semantic()
                    scoped = bk.SemanticContext.for_plugin(self._schema_pkg, plugin)
                    try:
                        named = self._view_fields(scoped, record)
                    finally:
                        scoped.close()
                except Exception:
                    named = None
            if named is not None:
                fields = _collect_formid_paths(named, raw_target)
        except Exception:
            fields = []
        return {
            "origin": origin,
            "object": object_id,
            "fields": fields,
            "subrecords": subrecords,
        }

    def _scan_reference_plugins(
        self,
        plugin_rows: list[dict],
        target_origin: str,
        target_object: int,
        sig_filter: bytes | None,
    ) -> tuple[list[tuple[dict, list[dict], int]], int, int, list[str]]:
        """Scan plugin files for the target bytes without holding self.lock."""
        bounds_root = bounds_dir()
        scans: list[tuple[dict, list[dict], int]] = []
        total_records_scanned = 0
        scanned_plugins = 0
        warnings: list[str] = []
        for prow in plugin_rows:
            pname = str(prow["name"])
            masters = [str(master).lower() for master in json.loads(prow["masters"] or "[]")]
            if pname == target_origin:
                high = len(masters)
            elif target_origin in masters:
                high = masters.index(target_origin)
            else:
                continue
            raw_target = ((high & 0xFF) << 24) | (target_object & 0xFFFFFF)
            pattern = struct.pack("<I", raw_target)
            hits, scanned, error = scan_plugin_references(
                Path(str(prow["path"])),
                pattern,
                sig_filter,
                bounds_path=bounds_file_path(bounds_root, pname),
            )
            total_records_scanned += scanned
            scanned_plugins += 1
            if error:
                warnings.append(f"{prow['display_name']}: {error}")
            scans.append((prow, hits, raw_target))
        return scans, total_records_scanned, scanned_plugins, warnings

    def find_references(
        self,
        query: Any,
        plugin: str | None = None,
        signature: str | None = None,
        limit: int = 50,
    ) -> dict:
        with self.lock:
            self._require_configured()
            ident = self._resolve_identity(query, plugin)
            record = ident["record"]
            rows_map = self._plugin_rows()
            summary = self._summary_from_record(
                ident["match"], ident["origin"], ident["object_id"], record, rows_map
            )
            target_origin = str(record["origin"])
            target_object = int(record["object_id"])

            sig_text = ""
            sig_filter: bytes | None = None
            if signature is not None and str(signature).strip():
                sig_text = str(signature).strip().upper()
                if len(sig_text) != 4:
                    raise EngineError(
                        "signature must be four characters, for example QUST, REFR, or WEAP."
                    )
                try:
                    sig_filter = sig_text.encode("ascii")
                except UnicodeEncodeError as exc:
                    raise EngineError("signature must use ASCII letters or digits.") from exc

            conn = self._db().conn
            plugin_rows = [
                dict(row) for row in conn.execute("SELECT * FROM plugins ORDER BY load_index")
            ]
            if not plugin_rows:
                raise EngineError(
                    "The plugin index is empty. Call skyrim_status to check indexing."
                )
            stamp_source = json.dumps(
                [
                    (
                        row["name"],
                        int(row["size"]),
                        int(row["mtime_ns"]),
                        int(row["load_index"]),
                        row["masters"],
                    )
                    for row in plugin_rows
                ],
                separators=(",", ":"),
            )
            stamp = hashlib.sha1(stamp_source.encode("utf-8")).hexdigest()[:16]
            prefix = f"refs:{target_origin}:{target_object:06X}:{sig_text or '*'}:"
            cache_key = prefix + stamp
            payload = None
            cached_row = conn.execute(
                "SELECT payload FROM ref_cache WHERE cache_key = ?", (cache_key,)
            ).fetchone()
            if cached_row is not None:
                try:
                    payload = json.loads(cached_row["payload"])
                except ValueError:
                    payload = None

        if payload is None:
            scans, total_records_scanned, scanned_plugins, warnings = (
                self._scan_reference_plugins(
                    plugin_rows, target_origin, target_object, sig_filter
                )
            )
            with self.lock:
                self._require_configured()
                conn = self._db().conn
                payload = None
                cached_row = conn.execute(
                    "SELECT payload FROM ref_cache WHERE cache_key = ?", (cache_key,)
                ).fetchone()
                if cached_row is not None:
                    try:
                        payload = json.loads(cached_row["payload"])
                    except ValueError:
                        payload = None
                if payload is None:
                    results_map: dict[tuple[str, int], dict] = {}
                    for prow, hits, raw_target in scans:
                        pname = str(prow["name"])
                        seen_fids: set[int] = set()
                        for hit in hits:
                            raw_fid = int(hit["rawFormId"])
                            if raw_fid in seen_fids:
                                continue
                            seen_fids.add(raw_fid)
                            info = self._describe_reference(prow, raw_fid, raw_target)
                            identity = (info["origin"], int(info["object"]))
                            entry = results_map.get(identity)
                            if entry is None:
                                entry = {
                                    "origin": info["origin"],
                                    "object": int(info["object"]),
                                    "hits": {},
                                    "maxLoad": -1,
                                }
                                results_map[identity] = entry
                            hit_entry = entry["hits"].get(pname)
                            if hit_entry is None:
                                hit_entry = {"plugin": str(prow["display_name"])}
                                entry["hits"][pname] = hit_entry
                            fields_list = hit_entry.setdefault("fields", [])
                            for path in info["fields"]:
                                if path not in fields_list and len(fields_list) < 12:
                                    fields_list.append(path)
                            sub_list = hit_entry.setdefault("subrecords", [])
                            for sr in info["subrecords"]:
                                if sr not in sub_list and len(sub_list) < 12:
                                    sub_list.append(sr)
                            entry["maxLoad"] = max(
                                entry["maxLoad"], int(prow["load_index"])
                            )

                    built: list[tuple[tuple, dict]] = []
                    for entry in results_map.values():
                        origin_key = str(entry["origin"])
                        object_id = int(entry["object"])
                        winner = self._winner(origin_key, object_id)
                        hits_sorted = sorted(
                            entry["hits"].values(),
                            key=lambda item: str(item["plugin"]).lower(),
                        )
                        clean_hits: list[dict] = []
                        for hit in hits_sorted:
                            item_hit: dict[str, Any] = {"plugin": hit["plugin"]}
                            if hit.get("fields"):
                                item_hit["fields"] = hit["fields"]
                            if hit.get("subrecords"):
                                item_hit["subrecords"] = hit["subrecords"]
                            clean_hits.append(item_hit)
                        signature_name = (
                            str(winner["signature"])
                            if winner is not None
                            else str(rows_map.get(origin_key, {}).get("signature", ""))
                        )
                        item: dict[str, Any] = {
                            "refId": self._format_refid(origin_key, object_id, rows_map),
                            "objectId": hex24(object_id),
                            "signature": signature_name,
                            "editorId": winner["editor_id"] if winner is not None else None,
                        }
                        definition_name = str(
                            rows_map.get(origin_key, {}).get("display_name") or origin_key
                        )
                        winning_name = (
                            str(winner["plugin_display"])
                            if winner is not None
                            else definition_name
                        )
                        item["winningPlugin"] = winning_name
                        if definition_name != winning_name:
                            item["definitionPlugin"] = definition_name
                        item["hits"] = clean_hits
                        sort_key = (
                            -int(entry["maxLoad"]),
                            signature_name,
                            str(item["editorId"] or "").lower(),
                            object_id,
                        )
                        built.append((sort_key, item))
                    built.sort(key=lambda pair: pair[0])
                    all_items = [item for _, item in built]
                    payload = {
                        "totalMatched": len(all_items),
                        "results": all_items[:3000],
                        "storedTruncated": len(all_items) > 3000,
                        "scannedPlugins": scanned_plugins,
                        "scannedRecords": total_records_scanned,
                        "warnings": warnings[:20],
                    }
                    try:
                        conn.execute(
                            "DELETE FROM ref_cache WHERE cache_key LIKE ?", (prefix + "%",)
                        )
                        conn.execute(
                            "INSERT OR REPLACE INTO ref_cache(cache_key, payload, created_at) "
                            "VALUES(?, ?, ?)",
                            (
                                cache_key,
                                json.dumps(payload, ensure_ascii=False),
                                time.time(),
                            ),
                        )
                    except Exception:
                        pass

        cap = max(1, min(int(limit), 100))
        all_results = payload.get("results", [])
        selected = all_results[:cap]
        truncated = bool(payload.get("storedTruncated")) or int(
            payload.get("totalMatched", 0)
        ) > len(selected)
        target_out = {
            key: summary[key]
            for key in (
                "refId",
                "signature",
                "editorId",
                "definitionPlugin",
                "winningPlugin",
                "loadIndex",
            )
            if key in summary
        }
        out: dict[str, Any] = {
            "ok": True,
            "target": target_out,
            "referencedBy": {
                "totalMatched": int(payload.get("totalMatched", 0)),
                "returned": len(selected),
                "truncated": truncated,
                "results": selected,
            },
            "scanned": {
                "plugins": int(payload.get("scannedPlugins", 0)),
                "records": int(payload.get("scannedRecords", 0)),
            },
        }
        if payload.get("warnings"):
            out["warnings"] = payload["warnings"]
        return out

    # ------------------------------------------------------- override compare

    def compare_record(
        self,
        query: Any,
        plugins: list[str],
        plugin: str | None = None,
        reference_plugin: str | None = None,
    ) -> dict:
        from .compare import compare_engine_record

        return compare_engine_record(
            self,
            query,
            plugins,
            plugin=plugin,
            reference_plugin=reference_plugin,
        )

    # ------------------------------------------------------------ cell placement

    def where_is(
        self,
        query: Any,
        plugin: str | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> dict:
        from .cells import where_is_engine

        return where_is_engine(
            self, query, plugin=plugin, kind=kind, limit=limit
        )

    def cell_info(
        self,
        query: Any,
        plugin: str | None = None,
    ) -> dict:
        from .cell_details import cell_info_engine

        return cell_info_engine(self, query, plugin=plugin)

    def cell_refs(
        self,
        query: Any,
        plugin: str | None = None,
        signature: str | None = None,
        name: str | None = None,
        base: str | None = None,
        base_object: str | None = None,
        limit: int = 100,
    ) -> dict:
        from .cell_details import cell_refs_engine

        return cell_refs_engine(
            self,
            query,
            plugin=plugin,
            signature=signature,
            name=name,
            base=base,
            base_object=base_object,
            limit=limit,
        )

    # -------------------------------------------------------- conflict finder

    def find_conflicts(
        self,
        plugin: str | None = None,
        signature: str | None = None,
        limit: int = 25,
    ) -> dict:
        from .conflicts import find_engine_conflicts

        return find_engine_conflicts(
            self, plugin=plugin, signature=signature, limit=limit
        )
