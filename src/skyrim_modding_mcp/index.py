"""SQLite index for plugins and archives, with incremental rebuilds."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import bethkit as bk

from .config import ARCHIVE_SUFFIXES, bounds_dir
from .ids import normalize_asset_path, plugin_key
from .index_features import (
    clear_feature_caches,
    drop_feature_objects,
    ensure_feature_marker,
    ensure_feature_schema,
)
from .loadorder import OrderEntry
from .pex import PexError, parse_pex
from .references import (
    bounds_file_path,
    build_bounds,
    clear_bounds_cache,
    read_bounds,
    write_bounds,
)

SCHEMA_VERSION = "1"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS plugins(
    name TEXT PRIMARY KEY COLLATE NOCASE,
    display_name TEXT NOT NULL,
    path TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    light INTEGER NOT NULL DEFAULT 0,
    masters TEXT NOT NULL DEFAULT '[]',
    record_count INTEGER NOT NULL DEFAULT 0,
    indexed_at REAL NOT NULL DEFAULT 0,
    load_index INTEGER NOT NULL DEFAULT -1
);
CREATE TABLE IF NOT EXISTS records(
    plugin TEXT NOT NULL COLLATE NOCASE,
    origin TEXT NOT NULL COLLATE NOCASE,
    object_id INTEGER NOT NULL,
    raw_form_id INTEGER NOT NULL,
    signature TEXT NOT NULL,
    editor_id TEXT,
    base_form_id INTEGER,
    model_path TEXT
);
CREATE INDEX IF NOT EXISTS idx_records_identity ON records(origin, object_id);
CREATE INDEX IF NOT EXISTS idx_records_editor ON records(editor_id COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_records_sig ON records(signature);
CREATE INDEX IF NOT EXISTS idx_records_plugin ON records(plugin);
CREATE TABLE IF NOT EXISTS archives(
    name TEXT PRIMARY KEY COLLATE NOCASE,
    display_name TEXT NOT NULL,
    path TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    format TEXT,
    file_count INTEGER NOT NULL DEFAULT 0,
    indexed_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS entries(
    archive TEXT NOT NULL COLLATE NOCASE,
    path TEXT NOT NULL,
    raw_path TEXT NOT NULL,
    size INTEGER NOT NULL,
    PRIMARY KEY(archive, path)
);
CREATE INDEX IF NOT EXISTS idx_entries_path ON entries(path);
CREATE TABLE IF NOT EXISTS object_cache(
    key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS nif_cache(
    key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS pex_sources(
    source_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    identity TEXT NOT NULL,
    script_count INTEGER NOT NULL DEFAULT 0,
    indexed_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pex_scripts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT NOT NULL,
    path TEXT NOT NULL,
    script_name TEXT NOT NULL COLLATE NOCASE,
    source_display TEXT NOT NULL,
    is_loose INTEGER NOT NULL DEFAULT 0,
    parent TEXT NOT NULL DEFAULT '',
    doc TEXT NOT NULL DEFAULT '',
    auto_state TEXT NOT NULL DEFAULT '',
    user_flags INTEGER NOT NULL DEFAULT 0,
    user_flag_names TEXT NOT NULL DEFAULT '[]',
    source_file TEXT NOT NULL DEFAULT '',
    compiled_at INTEGER NOT NULL DEFAULT 0,
    compiler_user TEXT NOT NULL DEFAULT '',
    compiler_machine TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '',
    has_debug INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL DEFAULT 0,
    property_count INTEGER NOT NULL DEFAULT 0,
    function_count INTEGER NOT NULL DEFAULT 0,
    variable_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_pex_scripts_name ON pex_scripts(script_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_pex_scripts_parent ON pex_scripts(parent COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_pex_scripts_source ON pex_scripts(source_key);
CREATE TABLE IF NOT EXISTS pex_functions(
    script_id INTEGER NOT NULL,
    name TEXT NOT NULL COLLATE NOCASE,
    state TEXT NOT NULL DEFAULT '',
    return_type TEXT NOT NULL DEFAULT '',
    flags INTEGER NOT NULL DEFAULT 0,
    params TEXT NOT NULL DEFAULT '[]',
    locals TEXT NOT NULL DEFAULT '[]',
    doc TEXT NOT NULL DEFAULT '',
    instruction_count INTEGER NOT NULL DEFAULT 0,
    calls TEXT NOT NULL DEFAULT '[]',
    lines TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_pex_functions_name ON pex_functions(name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_pex_functions_script ON pex_functions(script_id);
CREATE TABLE IF NOT EXISTS pex_properties(
    script_id INTEGER NOT NULL,
    name TEXT NOT NULL COLLATE NOCASE,
    type TEXT NOT NULL DEFAULT '',
    flags INTEGER NOT NULL DEFAULT 0,
    auto_var TEXT NOT NULL DEFAULT '',
    doc TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_pex_properties_script ON pex_properties(script_id);
CREATE INDEX IF NOT EXISTS idx_pex_properties_name ON pex_properties(name COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS pex_variables(
    script_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT '',
    default_value TEXT NOT NULL DEFAULT '',
    user_flags INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_pex_variables_script ON pex_variables(script_id);
CREATE TABLE IF NOT EXISTS psc_sources(
    path TEXT PRIMARY KEY,
    display_path TEXT NOT NULL,
    file_name TEXT NOT NULL,
    content TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_psc_sources_name ON psc_sources(file_name COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS ref_cache(
    cache_key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""

DROP_TABLES = (
    "ref_cache",
    "psc_sources",
    "pex_variables",
    "pex_properties",
    "pex_functions",
    "pex_scripts",
    "pex_sources",
    "nif_cache",
    "object_cache",
    "entries",
    "archives",
    "records",
    "plugins",
    "meta",
)


class Store:
    """One SQLite connection with the index schema applied."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=30.0,
            isolation_level=None,
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.execute("PRAGMA temp_store=MEMORY")
        self.conn.executescript(SCHEMA)
        version = self.conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        if version is not None and version["value"] != SCHEMA_VERSION:
            self._reset_schema()
        ensure_feature_schema(self.conn)
        ensure_feature_marker(self.conn)
        self.conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
            (SCHEMA_VERSION,),
        )

    def _reset_schema(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for table in DROP_TABLES:
                self.conn.execute(f"DROP TABLE IF EXISTS {table}")
            drop_feature_objects(self.conn)
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass


class Progress:
    """Thread-safe snapshot of the background index build."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict = {
            "running": False,
            "phase": "idle",
            "current": None,
            "done": 0,
            "total": 0,
            "records_done": 0,
            "archives_done": 0,
            "archives_total": 0,
            "started_at": None,
            "finished_at": None,
            "errors": [],
            "full": False,
        }

    def reset(self) -> None:
        with self._lock:
            errors = self._state.get("errors") or []
            self._state.update(
                {
                    "running": False,
                    "phase": "starting",
                    "current": None,
                    "done": 0,
                    "total": 0,
                    "records_done": 0,
                    "archives_done": 0,
                    "archives_total": 0,
                    "started_at": time.time(),
                    "finished_at": None,
                    "errors": errors,
                }
            )

    def update(self, **values) -> None:
        with self._lock:
            self._state.update(values)

    def add_error(self, message: str) -> None:
        with self._lock:
            errors = self._state.get("errors")
            if not isinstance(errors, list):
                errors = []
                self._state["errors"] = errors
            errors.append(message)

    def clear_errors(self) -> None:
        with self._lock:
            self._state["errors"] = []

    @property
    def started_at(self) -> float | None:
        with self._lock:
            return self._state.get("started_at")

    def snapshot(self) -> dict:
        with self._lock:
            state = dict(self._state)
            state["errors"] = list(self._state.get("errors") or [])
            return state


# Signatures whose NAME subrecord holds the base object FormID.
PLACED_SIGS = frozenset(
    {
        "REFR",
        "ACHR",
        "ACRE",
        "PHZD",
        "PGRE",
        "PMIS",
        "PARW",
        "PBAR",
        "PBEA",
        "PCON",
        "PFLA",
    }
)

INSERT_RECORD = (
    "INSERT INTO records(plugin, origin, object_id, raw_form_id, signature, "
    "editor_id, base_form_id, model_path) VALUES(?, ?, ?, ?, ?, ?, ?, ?)"
)


def stat_key(path: Path) -> tuple[int, int]:
    st = path.stat()
    return int(st.st_size), int(st.st_mtime_ns)


def _sig_text(sig: object) -> str:
    if isinstance(sig, (bytes, bytearray)):
        return bytes(sig).decode("ascii", "replace").rstrip("\x00")
    return str(sig).rstrip("\x00")


def _read_editor_id(rec: object) -> str | None:
    try:
        value = rec.editor_id
    except Exception:
        return None
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", "replace").rstrip("\x00")
    text = str(value).strip()
    if not text:
        return None
    return text[:400]


def _read_model_path(rec: object) -> str | None:
    try:
        sub = rec.find_subrecord(b"MODL")
    except Exception:
        return None
    if sub is None:
        return None
    try:
        raw = bytes(sub.raw_bytes)
    except Exception:
        return None
    if not raw:
        return None
    raw = raw.split(b"\x00", 1)[0]
    if len(raw) > 512:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", "replace")
    text = text.strip()
    if not text or any(ord(ch) < 32 for ch in text):
        return None
    if "." not in text and "\\" not in text and "/" not in text:
        return None
    return text[:512]


def _read_base_form_id(rec: object, sig: str) -> int | None:
    if sig not in PLACED_SIGS:
        return None
    try:
        sub = rec.find_subrecord(b"NAME")
    except Exception:
        return None
    if sub is None:
        return None
    try:
        raw = bytes(sub.raw_bytes)
    except Exception:
        return None
    if len(raw) != 4:
        return None
    return int.from_bytes(raw, "little")


def _walk_group(group: object):
    for index in range(group.child_count):
        if group.child_is_record(index):
            yield group.child_as_record(index)
        else:
            yield from _walk_group(group.child_as_group(index))


def iter_plugin_records(plugin: object):
    for group in plugin:
        yield from _walk_group(group)


def index_plugin(
    entry: OrderEntry,
    size: int,
    mtime_ns: int,
    load_index: int,
    conn: sqlite3.Connection,
) -> int:
    name = entry.name
    plugin = bk.Plugin.open(entry.path, bk.Game.SKYRIM_SE)
    try:
        kind = plugin.kind
        kind_name = getattr(kind, "name", str(kind)).upper()
        light = 1 if kind_name == "LIGHT" else 0
        masters = [str(master).lower() for master in plugin.masters]
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM records WHERE plugin = ?", (name,))
            batch: list[tuple] = []
            count = 0
            for rec in iter_plugin_records(plugin):
                raw = int(rec.form_id)
                high = (raw >> 24) & 0xFF
                origin = masters[high] if high < len(masters) else name
                object_id = raw & 0xFFFFFF
                sig = _sig_text(rec.signature)
                editor = _read_editor_id(rec)
                base = _read_base_form_id(rec, sig)
                model = _read_model_path(rec)
                batch.append((name, origin, object_id, raw, sig, editor, base, model))
                count += 1
                if len(batch) >= 20000:
                    conn.executemany(INSERT_RECORD, batch)
                    batch.clear()
            if batch:
                conn.executemany(INSERT_RECORD, batch)
                batch.clear()
            conn.execute(
                "INSERT INTO plugins(name, display_name, path, size, mtime_ns, kind, "
                "light, masters, record_count, indexed_at, load_index) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET display_name=excluded.display_name, "
                "path=excluded.path, size=excluded.size, mtime_ns=excluded.mtime_ns, "
                "kind=excluded.kind, light=excluded.light, masters=excluded.masters, "
                "record_count=excluded.record_count, indexed_at=excluded.indexed_at, "
                "load_index=excluded.load_index",
                (
                    name,
                    entry.display,
                    str(entry.path),
                    size,
                    mtime_ns,
                    kind_name,
                    light,
                    json.dumps(masters),
                    count,
                    time.time(),
                    load_index,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return count
    finally:
        plugin.close()


def _delete_plugin(conn: sqlite3.Connection, name: str) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM records WHERE plugin = ?", (name,))
        conn.execute("DELETE FROM plugins WHERE name = ?", (name,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def index_archive(
    display: str,
    path: Path,
    size: int,
    mtime_ns: int,
    conn: sqlite3.Connection,
) -> int:
    name = display.lower()
    archive = bk.Archive.open(path)
    try:
        fmt = str(archive.format_name)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM entries WHERE archive = ?", (name,))
            batch: list[tuple] = []
            count = 0
            for item in archive.entries():
                raw = str(item.path)
                norm = normalize_asset_path(raw)
                if not norm:
                    continue
                batch.append((name, norm, raw, int(item.uncompressed_size)))
                count += 1
                if len(batch) >= 20000:
                    conn.executemany(
                        "INSERT OR REPLACE INTO entries(archive, path, raw_path, size) "
                        "VALUES(?, ?, ?, ?)",
                        batch,
                    )
                    batch.clear()
            if batch:
                conn.executemany(
                    "INSERT OR REPLACE INTO entries(archive, path, raw_path, size) "
                    "VALUES(?, ?, ?, ?)",
                    batch,
                )
                batch.clear()
            conn.execute(
                "INSERT INTO archives(name, display_name, path, size, mtime_ns, format, "
                "file_count, indexed_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET display_name=excluded.display_name, "
                "path=excluded.path, size=excluded.size, mtime_ns=excluded.mtime_ns, "
                "format=excluded.format, file_count=excluded.file_count, "
                "indexed_at=excluded.indexed_at",
                (
                    name,
                    display,
                    str(path),
                    size,
                    mtime_ns,
                    fmt,
                    count,
                    time.time(),
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return count
    finally:
        archive.close()


def reconcile_index(
    conn: sqlite3.Connection,
    entries: list[OrderEntry],
    data_dir: Path,
    progress: Progress,
    full: bool = False,
) -> None:
    """Bring the SQLite index in line with the active load order and Data dir."""
    if full:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM records")
            conn.execute("DELETE FROM plugins")
            conn.execute("DELETE FROM entries")
            conn.execute("DELETE FROM archives")
            conn.execute("DELETE FROM object_cache")
            conn.execute("DELETE FROM nif_cache")
            conn.execute("DELETE FROM pex_variables")
            conn.execute("DELETE FROM pex_properties")
            conn.execute("DELETE FROM pex_functions")
            conn.execute("DELETE FROM pex_scripts")
            conn.execute("DELETE FROM pex_sources")
            conn.execute("DELETE FROM psc_sources")
            conn.execute("DELETE FROM ref_cache")
            clear_feature_caches(conn)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        clear_bounds_cache(bounds_dir())

    progress.update(
        running=True,
        phase="plugins",
        done=0,
        total=len(entries),
        current=None,
        records_done=0,
        archives_done=0,
        archives_total=0,
        errors=[],
        full=full,
        started_at=progress.started_at or time.time(),
        finished_at=None,
    )

    existing = {row["name"]: row for row in conn.execute("SELECT * FROM plugins")}
    order_keys = {entry.name for entry in entries}
    for name in list(existing):
        if name not in order_keys:
            _delete_plugin(conn, name)

    records_total = 0
    for position, entry in enumerate(entries):
        progress.update(current=entry.display, done=position, phase="plugins")
        try:
            size, mtime_ns = stat_key(entry.path)
        except OSError as exc:
            progress.add_error(f"{entry.display}: {exc}")
            continue
        row = existing.get(entry.name)
        same = (
            row is not None
            and int(row["size"]) == size
            and int(row["mtime_ns"]) == mtime_ns
            and int(row["record_count"]) > 0
            and str(row["path"]).lower() == str(entry.path).lower()
        )
        if same and not full:
            if int(row["load_index"]) != position or str(row["display_name"]) != entry.display:
                conn.execute(
                    "UPDATE plugins SET load_index = ?, display_name = ? WHERE name = ?",
                    (position, entry.display, entry.name),
                )
            records_total += int(row["record_count"])
        else:
            try:
                records_total += index_plugin(entry, size, mtime_ns, position, conn)
            except Exception as exc:
                progress.add_error(f"{entry.display}: {type(exc).__name__}: {exc}")
                if row is not None:
                    _delete_plugin(conn, entry.name)
        progress.update(records_done=records_total)
    progress.update(done=len(entries), current=None)

    # Record bounds cache: compact per-plugin tables for reverse-reference scans.
    progress.update(phase="bounds", done=0, total=len(entries), current=None)
    bounds_root = bounds_dir()
    active_bounds: set[str] = set()
    for position, entry in enumerate(entries):
        progress.update(current=entry.display, done=position, phase="bounds")
        cache_path = bounds_file_path(bounds_root, entry.name)
        active_bounds.add(cache_path.name)
        try:
            existing_bounds = read_bounds(cache_path, entry.path)
            if existing_bounds is None:
                write_bounds(cache_path, build_bounds(entry.path))
        except Exception as exc:
            progress.add_error(f"{entry.display} bounds: {type(exc).__name__}: {exc}")
        progress.update(done=position + 1)
    progress.update(done=len(entries), current=None)
    try:
        for child in bounds_root.glob("*.bounds"):
            if child.name not in active_bounds:
                try:
                    child.unlink()
                except OSError:
                    pass
    except OSError:
        pass

    # Archives: every .bsa / .ba2 in the Data folder root.
    archive_files: list[Path] = []
    try:
        for child in sorted(data_dir.iterdir(), key=lambda p: p.name.lower()):
            try:
                if child.is_file() and child.suffix.lower() in ARCHIVE_SUFFIXES:
                    archive_files.append(child)
            except OSError:
                continue
    except OSError as exc:
        progress.add_error(f"archive scan: {exc}")

    progress.update(phase="archives", done=0, total=len(archive_files), archives_total=len(archive_files))
    existing_archives = {row["name"]: row for row in conn.execute("SELECT * FROM archives")}
    active_archive_keys = {path.name.lower() for path in archive_files}
    for name in list(existing_archives):
        if name not in active_archive_keys:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM entries WHERE archive = ?", (name,))
                conn.execute("DELETE FROM archives WHERE name = ?", (name,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    for position, path in enumerate(archive_files):
        display = path.name
        name = display.lower()
        progress.update(current=display, done=position, phase="archives")
        try:
            size, mtime_ns = stat_key(path)
        except OSError as exc:
            progress.add_error(f"{display}: {exc}")
            continue
        row = existing_archives.get(name)
        same = (
            row is not None
            and int(row["size"]) == size
            and int(row["mtime_ns"]) == mtime_ns
            and int(row["file_count"]) > 0
            and str(row["path"]).lower() == str(path).lower()
        )
        if same and not full:
            continue
        try:
            index_archive(display, path, size, mtime_ns, conn)
        except Exception as exc:
            progress.add_error(f"{display}: {type(exc).__name__}: {exc}")
            if row is not None:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute("DELETE FROM entries WHERE archive = ?", (name,))
                    conn.execute("DELETE FROM archives WHERE name = ?", (name,))
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        progress.update(archives_done=position + 1)

    reconcile_pex_sources(conn, data_dir, progress)
    progress.update(done=0, total=0, current=None, phase="done")
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('last_indexed_at', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(time.time()),),
    )


# ---------------------------------------------------------------------------
# Papyrus scripts: compiled PEX metadata and loose PSC source text
# ---------------------------------------------------------------------------


def _delete_pex_source(conn: sqlite3.Connection, source_key: str) -> None:
    ids = [
        int(row["id"])
        for row in conn.execute(
            "SELECT id FROM pex_scripts WHERE source_key = ?", (source_key,)
        )
    ]
    if not ids:
        return
    for table in ("pex_functions", "pex_properties", "pex_variables"):
        conn.executemany(
            f"DELETE FROM {table} WHERE script_id = ?", [(script_id,) for script_id in ids]
        )
    conn.executemany(
        "DELETE FROM pex_scripts WHERE id = ?", [(script_id,) for script_id in ids]
    )


def _store_pex_script(
    conn: sqlite3.Connection,
    source_key: str,
    source_display: str,
    is_loose: bool,
    rel_path: str,
    script_name: str,
    size: int,
    parsed: dict,
) -> int:
    objects = parsed.get("objects") or []
    obj = objects[0] if objects else {}
    fmt = parsed.get("format", {})
    source_file = str(fmt.get("sourceFile", ""))
    display_name = script_name
    if source_file:
        candidate = Path(source_file.replace("\\", "/")).stem
        if candidate.lower() == script_name.lower():
            display_name = candidate
    script_name = display_name
    functions = obj.get("functions", [])
    properties = obj.get("properties", [])
    variables = obj.get("variables", [])
    cur = conn.execute(
        "INSERT INTO pex_scripts(source_key, path, script_name, source_display, "
        "is_loose, parent, doc, auto_state, user_flags, user_flag_names, source_file, "
        "compiled_at, compiler_user, compiler_machine, version, has_debug, size, "
        "property_count, function_count, variable_count) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            source_key,
            rel_path,
            script_name,
            source_display,
            1 if is_loose else 0,
            str(obj.get("parent", "")),
            str(obj.get("doc", "")),
            str(obj.get("autoState", "")),
            int(obj.get("userFlags", 0)),
            json.dumps(obj.get("userFlagNames", []), ensure_ascii=False),
            str(fmt.get("sourceFile", "")),
            int(fmt.get("compiledAt") or 0),
            str(fmt.get("user", "")),
            str(fmt.get("machine", "")),
            f"{fmt.get('major')}.{fmt.get('minor')}",
            1 if fmt.get("hasDebug") else 0,
            int(size),
            len(properties),
            len(functions),
            len(variables),
        ),
    )
    script_id = int(cur.lastrowid)
    if functions:
        conn.executemany(
            "INSERT INTO pex_functions(script_id, name, state, return_type, flags, "
            "params, locals, doc, instruction_count, calls, lines) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    script_id,
                    str(fn.get("name", "")),
                    str(fn.get("state", "")),
                    str(fn.get("returnType", "")),
                    int(fn.get("flags", 0)),
                    json.dumps(fn.get("params", []), ensure_ascii=False),
                    json.dumps(fn.get("locals", []), ensure_ascii=False),
                    str(fn.get("doc", "")),
                    int(fn.get("instructionCount", 0)),
                    json.dumps(fn.get("calls", []), ensure_ascii=False),
                    json.dumps(fn.get("lines", [])) if fn.get("lines") else "",
                )
                for fn in functions
            ],
        )
    if properties:
        conn.executemany(
            "INSERT INTO pex_properties(script_id, name, type, flags, auto_var, doc) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            [
                (
                    script_id,
                    str(prop.get("name", "")),
                    str(prop.get("type", "")),
                    int(prop.get("flags", 0)),
                    str(prop.get("autoVar", "")),
                    str(prop.get("doc", "")),
                )
                for prop in properties
            ],
        )
    if variables:
        conn.executemany(
            "INSERT INTO pex_variables(script_id, name, type, default_value, user_flags) "
            "VALUES(?, ?, ?, ?, ?)",
            [
                (
                    script_id,
                    str(var.get("name", "")),
                    str(var.get("type", "")),
                    json.dumps(var.get("default"), ensure_ascii=False),
                    int(var.get("userFlags", 0)),
                )
                for var in variables
            ],
        )
    return script_id


def _write_psc_batch(conn: sqlite3.Connection, batch: list[tuple]) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany(
            "INSERT INTO psc_sources(path, display_path, file_name, content, size, mtime_ns) "
            "VALUES(?, ?, ?, ?, ?, ?) ON CONFLICT(path) DO UPDATE SET "
            "display_path=excluded.display_path, file_name=excluded.file_name, "
            "content=excluded.content, size=excluded.size, mtime_ns=excluded.mtime_ns",
            batch,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def reconcile_pex_sources(
    conn: sqlite3.Connection, data_dir: Path, progress: Progress
) -> None:
    """Index compiled .pex metadata from archives and loose files, plus loose .psc text."""
    loose_pex: list[dict] = []
    psc_files: list[dict] = []
    try:
        for root, dirs, names in os.walk(data_dir):
            dirs.sort(key=str.lower)
            for name in sorted(names, key=str.lower):
                low = name.lower()
                if not (low.endswith(".pex") or low.endswith(".psc")):
                    continue
                abs_path = Path(root) / name
                try:
                    st = abs_path.stat()
                    display = abs_path.relative_to(data_dir).as_posix()
                except OSError:
                    continue
                item = {
                    "path": display.lower(),
                    "display": display,
                    "abs": abs_path,
                    "size": int(st.st_size),
                    "mtime_ns": int(st.st_mtime_ns),
                }
                if low.endswith(".pex"):
                    loose_pex.append(item)
                else:
                    psc_files.append(item)
    except OSError as exc:
        progress.add_error(f"source scan: {exc}")

    archive_files: list[Path] = []
    try:
        for child in sorted(data_dir.iterdir(), key=lambda p: p.name.lower()):
            try:
                if child.is_file() and child.suffix.lower() in ARCHIVE_SUFFIXES:
                    archive_files.append(child)
            except OSError:
                continue
    except OSError:
        pass

    pex_counts: dict[str, int] = {}
    for path in archive_files:
        key = path.name.lower()
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM entries WHERE archive = ? AND path LIKE '%.pex'",
            (key,),
        ).fetchone()
        pex_counts[key] = int(row["n"] or 0)

    total_pex = sum(pex_counts.values()) + len(loose_pex)
    progress.update(phase="pex", done=0, total=total_pex, current=None)
    existing_sources = {
        row["source_key"]: dict(row)
        for row in conn.execute("SELECT * FROM pex_sources")
    }
    active_keys = {
        f"archive:{path.name.lower()}"
        for path in archive_files
        if pex_counts.get(path.name.lower(), 0) > 0
    }
    active_keys.add("loose")
    for key in list(existing_sources):
        if key.startswith("archive:") and key not in active_keys:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _delete_pex_source(conn, key)
                conn.execute("DELETE FROM pex_sources WHERE source_key = ?", (key,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    done = 0
    for path in archive_files:
        display = path.name
        key = display.lower()
        source_key = f"archive:{key}"
        count_expected = pex_counts.get(key, 0)
        if count_expected == 0:
            continue
        try:
            size, mtime_ns = stat_key(path)
        except OSError as exc:
            progress.add_error(f"{display}: {exc}")
            continue
        identity = f"{size}:{mtime_ns}"
        existing = existing_sources.get(source_key)
        if existing is not None and existing["identity"] == identity:
            done += count_expected
            progress.update(done=min(done, total_pex), current=display)
            continue
        progress.update(current=display)
        archive = bk.Archive.open(path)
        try:
            names = [
                str(item.path)
                for item in archive.entries()
                if str(item.path).lower().endswith(".pex")
            ]
            conn.execute("BEGIN IMMEDIATE")
            try:
                _delete_pex_source(conn, source_key)
                stored = 0
                for raw_path in names:
                    done += 1
                    try:
                        data = archive.extract(raw_path)
                        if data is None:
                            raise PexError("archive returned no data")
                        parsed = parse_pex(bytes(data))
                    except Exception as exc:
                        progress.add_error(f"{display}:{raw_path}: {exc}")
                        continue
                    rel = normalize_asset_path(raw_path)
                    script_name = Path(str(raw_path).replace("\\", "/")).stem
                    _store_pex_script(
                        conn, source_key, display, False, rel, script_name, len(data), parsed
                    )
                    stored += 1
                    if done % 200 == 0:
                        progress.update(done=min(done, total_pex), current=raw_path)
                conn.execute(
                    "INSERT INTO pex_sources(source_key, kind, name, identity, script_count, indexed_at) "
                    "VALUES(?, 'archive', ?, ?, ?, ?) ON CONFLICT(source_key) DO UPDATE SET "
                    "kind=excluded.kind, name=excluded.name, identity=excluded.identity, "
                    "script_count=excluded.script_count, indexed_at=excluded.indexed_at",
                    (source_key, display, identity, stored, time.time()),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            archive.close()
        progress.update(done=min(done, total_pex), current=None)

    loose_identity = (
        hashlib.sha1(
            "|".join(
                f"{item['path']}:{item['size']}:{item['mtime_ns']}" for item in loose_pex
            ).encode("utf-8")
        ).hexdigest()
        if loose_pex
        else "empty"
    )
    existing_loose = existing_sources.get("loose")
    if not loose_pex:
        if existing_loose is not None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _delete_pex_source(conn, "loose")
                conn.execute("DELETE FROM pex_sources WHERE source_key = 'loose'")
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
    elif existing_loose is None or existing_loose["identity"] != loose_identity:
        progress.update(current="loose scripts")
        conn.execute("BEGIN IMMEDIATE")
        try:
            _delete_pex_source(conn, "loose")
            stored = 0
            for item in loose_pex:
                done += 1
                try:
                    data = item["abs"].read_bytes()
                    parsed = parse_pex(data)
                except Exception as exc:
                    progress.add_error(f"{item['display']}: {exc}")
                    continue
                script_name = Path(item["display"]).stem
                _store_pex_script(
                    conn, "loose", "loose", True, item["path"], script_name, len(data), parsed
                )
                stored += 1
            conn.execute(
                "INSERT INTO pex_sources(source_key, kind, name, identity, script_count, indexed_at) "
                "VALUES('loose', 'loose', 'loose', ?, ?, ?) ON CONFLICT(source_key) DO UPDATE SET "
                "identity=excluded.identity, script_count=excluded.script_count, "
                "indexed_at=excluded.indexed_at",
                (loose_identity, stored, time.time()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    else:
        done += len(loose_pex)
    progress.update(done=min(done, total_pex), current=None)

    # Loose .psc source text.
    progress.update(phase="psc", done=0, total=len(psc_files), current=None)
    existing_psc = {
        row["path"]: (int(row["size"]), int(row["mtime_ns"]))
        for row in conn.execute("SELECT path, size, mtime_ns FROM psc_sources")
    }
    current_keys = {item["path"] for item in psc_files}
    removed = [key for key in existing_psc if key not in current_keys]
    if removed:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(
                "DELETE FROM psc_sources WHERE path = ?", [(key,) for key in removed]
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    changed = [
        item
        for item in psc_files
        if existing_psc.get(item["path"]) != (item["size"], item["mtime_ns"])
    ]
    processed = len(psc_files) - len(changed)
    progress.update(done=processed)

    def _read_one(item: dict) -> tuple[dict, str | None, OSError | None]:
        try:
            raw = item["abs"].read_bytes()
            return item, raw.decode("utf-8", "replace"), None
        except OSError as exc:
            return item, None, exc

    if changed:
        batch: list[tuple] = []
        done_psc = processed
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(16, max(1, len(changed)))
        ) as pool:
            for item, text, error in pool.map(_read_one, changed):
                done_psc += 1
                if error is not None:
                    progress.add_error(f"{item['display']}: {error}")
                else:
                    batch.append(
                        (
                            item["path"],
                            item["display"],
                            Path(item["path"]).name.lower(),
                            text,
                            item["size"],
                            item["mtime_ns"],
                        )
                    )
                if len(batch) >= 500:
                    _write_psc_batch(conn, batch)
                    batch.clear()
                    progress.update(done=done_psc, current=item["display"])
            if batch:
                _write_psc_batch(conn, batch)
                batch.clear()
                progress.update(done=done_psc)
    progress.update(done=len(psc_files), current=None)
