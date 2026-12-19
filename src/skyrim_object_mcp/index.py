"""SQLite index for plugins and archives, with incremental rebuilds."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import bethkit as bk

from .config import ARCHIVE_SUFFIXES
from .ids import normalize_asset_path, plugin_key
from .loadorder import OrderEntry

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
"""

DROP_TABLES = (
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
        self.conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
            (SCHEMA_VERSION,),
        )

    def _reset_schema(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for table in DROP_TABLES:
                self.conn.execute(f"DROP TABLE IF EXISTS {table}")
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
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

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
    progress.update(done=len(archive_files), current=None, phase="done")
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('last_indexed_at', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(time.time()),),
    )
