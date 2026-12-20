"""Optional index feature caches and the 0.2 cache upgrade guard.

The 0.1.0 index schema stays at schema version 1 so an existing cache opens
without a full rebuild. Feature modules register their cache tables and builder
functions here. Each feature tracks completion in ``index_features`` and the
database stores the highest supported feature marker in ``meta``.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BASE_FEATURE_LEVEL = 1
INDEX_FEATURE_LEVEL = 2
FEATURE_LEVEL_META_KEY = "index_feature_level"
FEATURE_STATE_TABLE = "index_features"

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FEATURE_NAME = re.compile(r"^[a-z][a-z0-9_]*$")

STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS index_features(
    name TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'missing',
    started_at REAL NOT NULL DEFAULT 0,
    completed_at REAL NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT ''
);
"""


class FeatureError(Exception):
    """Raised when a feature cache cannot be registered or built."""


@dataclass
class FeatureContext:
    """Inputs passed to a feature cache builder."""

    conn: sqlite3.Connection
    data_dir: Path | None
    progress: Any
    spec: "FeatureSpec"
    restarted: bool = False


@dataclass(frozen=True)
class FeatureSpec:
    """Description and builder for one optional index feature cache."""

    name: str
    builder: Callable[[FeatureContext], None]
    tables: tuple[str, ...] = ()
    schema: str = ""
    version: int = 1
    level: int = INDEX_FEATURE_LEVEL
    description: str = ""


_FEATURES: "OrderedDict[str, FeatureSpec]" = OrderedDict()


def _check_identifier(value: str, label: str) -> str:
    text = str(value)
    if not _IDENTIFIER.match(text):
        raise FeatureError(f"Invalid {label} identifier: {value!r}")
    return text


def register_feature(
    name: str,
    builder: Callable[[FeatureContext], None],
    *,
    tables: Iterable[str] = (),
    schema: str = "",
    version: int = 1,
    level: int = INDEX_FEATURE_LEVEL,
    description: str = "",
) -> FeatureSpec:
    """Register an optional feature cache and its builder.

    ``tables`` lists every table that belongs to the cache. The upgrade guard
    clears those tables before a build or restart. ``schema`` creates the
    tables and must use ``CREATE TABLE IF NOT EXISTS`` statements. Raise the
    ``version`` value when the builder output format changes.
    """
    key = str(name).strip().lower()
    if not _FEATURE_NAME.match(key):
        raise FeatureError(
            f"Invalid feature cache name: {name!r}. Use lowercase letters, digits, and underscores."
        )
    if not callable(builder):
        raise FeatureError(f"Feature cache builder for {name!r} is not callable.")
    table_names = tuple(_check_identifier(table, "table") for table in tables)
    if key in _FEATURES:
        raise FeatureError(f"Feature cache is already registered: {key}")
    spec = FeatureSpec(
        name=key,
        builder=builder,
        tables=table_names,
        schema=str(schema or ""),
        version=int(version),
        level=int(level),
        description=str(description or ""),
    )
    _FEATURES[key] = spec
    return spec


def unregister_feature(name: str) -> None:
    """Remove a feature cache registration. Intended for tests."""
    _FEATURES.pop(str(name).strip().lower(), None)


def registered_features() -> list[FeatureSpec]:
    """Return registered feature specs in registration order."""
    return list(_FEATURES.values())


def register_builtin_features() -> None:
    """Register the feature caches that ship with the server.

    Engine startup calls this before opening the store so status reports the
    real missing caches on an upgraded 0.1.0 index. Imports stay local to avoid
    a circular import between engine.py and the feature modules.
    """
    from . import asset_usage, cells

    cells.ensure_registered()
    asset_usage.register_feature_cache()


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def ensure_feature_schema(conn: sqlite3.Connection) -> None:
    """Create the feature state table and registered feature tables."""
    conn.executescript(STATE_SCHEMA)
    for spec in _FEATURES.values():
        if spec.schema:
            conn.executescript(spec.schema)


def _apply_feature_schema(conn: sqlite3.Connection, spec: FeatureSpec) -> None:
    if spec.schema:
        conn.executescript(spec.schema)


def drop_feature_objects(conn: sqlite3.Connection) -> None:
    """Drop feature tables and state rows for a full schema reset."""
    for spec in _FEATURES.values():
        for table in spec.tables:
            conn.execute(f"DROP TABLE IF EXISTS {_check_identifier(table, 'table')}")
    conn.execute(f"DROP TABLE IF EXISTS {FEATURE_STATE_TABLE}")


def ensure_feature_marker(conn: sqlite3.Connection) -> int:
    """Record the index feature level without resetting existing tables."""
    level = feature_level(conn)
    new_level = max(level, INDEX_FEATURE_LEVEL)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (FEATURE_LEVEL_META_KEY, str(new_level)),
    )
    return new_level


def feature_level(conn: sqlite3.Connection) -> int:
    """Return the stored index feature level, defaulting to the 0.1.0 level."""
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (FEATURE_LEVEL_META_KEY,)
        ).fetchone()
    except sqlite3.Error:
        return BASE_FEATURE_LEVEL
    if row is None:
        return BASE_FEATURE_LEVEL
    try:
        return int(str(row["value"]))
    except (TypeError, ValueError):
        return BASE_FEATURE_LEVEL


def _state_row(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    if not _table_exists(conn, FEATURE_STATE_TABLE):
        return None
    return conn.execute(
        "SELECT name, version, status, started_at, completed_at, detail "
        "FROM index_features WHERE name = ?",
        (name,),
    ).fetchone()


def _row_complete(
    conn: sqlite3.Connection, spec: FeatureSpec, row: sqlite3.Row | None
) -> bool:
    if row is None:
        return False
    if str(row["status"]) != "complete":
        return False
    if int(row["version"] or 0) != int(spec.version):
        return False
    return all(_table_exists(conn, table) for table in spec.tables)


def is_feature_complete(conn: sqlite3.Connection, name: str) -> bool:
    """Return True when a registered feature cache is complete and current."""
    key = str(name).strip().lower()
    spec = _FEATURES.get(key)
    if spec is None:
        raise FeatureError(f"Unknown index feature cache: {name}")
    return _row_complete(conn, spec, _state_row(conn, key))


def missing_feature_caches(conn: sqlite3.Connection) -> list[str]:
    """Return registered feature caches that are absent or incomplete."""
    missing: list[str] = []
    for spec in _FEATURES.values():
        if not _row_complete(conn, spec, _state_row(conn, spec.name)):
            missing.append(spec.name)
    return missing


def feature_cache_status(conn: sqlite3.Connection) -> dict:
    """Return compact status fields for Engine.status()."""
    return {
        "featureLevel": feature_level(conn),
        "missingCaches": missing_feature_caches(conn),
    }


def _reset_and_mark_building(
    conn: sqlite3.Connection, spec: FeatureSpec, *, reset_schema: bool
) -> None:
    if reset_schema:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table in spec.tables:
                conn.execute(f"DROP TABLE IF EXISTS {_check_identifier(table, 'table')}")
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        _apply_feature_schema(conn, spec)
    else:
        _apply_feature_schema(conn, spec)

    conn.execute("BEGIN IMMEDIATE")
    try:
        for table in spec.tables:
            conn.execute(f"DELETE FROM {_check_identifier(table, 'table')}")
        conn.execute(
            "INSERT INTO index_features(name, version, status, started_at, completed_at, detail) "
            "VALUES(?, ?, 'building', ?, 0, '') "
            "ON CONFLICT(name) DO UPDATE SET version=excluded.version, status='building', "
            "started_at=excluded.started_at, completed_at=0, detail=''",
            (spec.name, spec.version, time.time()),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _mark_failed(conn: sqlite3.Connection, spec: FeatureSpec, exc: BaseException) -> None:
    try:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE index_features SET status = 'failed', detail = ? WHERE name = ?",
            (f"{type(exc).__name__}: {exc}"[:500], spec.name),
        )
        conn.execute("COMMIT")
    except sqlite3.Error:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass


def ensure_feature_cache(
    conn: sqlite3.Connection,
    name: str,
    *,
    data_dir: Path | None = None,
    progress: Any = None,
    force: bool = False,
) -> bool:
    """Build one missing feature cache and leave all other data untouched.

    Returns True when the cache was built and False when it was already
    complete. A failed or interrupted build leaves the cache marked missing.
    The next call clears the feature tables and restarts safely.
    """
    key = str(name).strip().lower()
    spec = _FEATURES.get(key)
    if spec is None:
        raise FeatureError(f"Unknown index feature cache: {name}")
    conn.executescript(STATE_SCHEMA)
    previous = _state_row(conn, spec.name)
    if not force and _row_complete(conn, spec, previous):
        return False

    reset_schema = (
        previous is not None and int(previous["version"] or 0) != int(spec.version)
    )
    _reset_and_mark_building(conn, spec, reset_schema=reset_schema)
    restarted = previous is not None and str(previous["status"]) != "complete"
    ctx = FeatureContext(
        conn=conn,
        data_dir=Path(data_dir) if data_dir is not None else None,
        progress=progress,
        spec=spec,
        restarted=restarted,
    )
    try:
        spec.builder(ctx)
        if conn.in_transaction:
            conn.execute("COMMIT")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE index_features SET version = ?, status = 'complete', "
                "completed_at = ?, detail = '' WHERE name = ?",
                (spec.version, time.time(), spec.name),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except BaseException as exc:
        _mark_failed(conn, spec, exc)
        raise
    return True


def clear_feature_caches(conn: sqlite3.Connection) -> None:
    """Clear feature state and rows, for example during a full rebuild."""
    for spec in _FEATURES.values():
        for table in spec.tables:
            table_name = _check_identifier(table, "table")
            if _table_exists(conn, table_name):
                conn.execute(f"DELETE FROM {table_name}")
    if _table_exists(conn, FEATURE_STATE_TABLE):
        conn.execute(f"DELETE FROM {FEATURE_STATE_TABLE}")
