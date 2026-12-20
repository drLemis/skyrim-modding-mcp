"""Tests for the 0.2 index feature cache upgrade guard."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import index_features
from skyrim_modding_mcp.engine import Engine
from skyrim_modding_mcp.index import SCHEMA, Store
from skyrim_modding_mcp.index_features import (
    INDEX_FEATURE_LEVEL,
    ensure_feature_cache,
    feature_cache_status,
    feature_level,
    missing_feature_caches,
    register_feature,
    unregister_feature,
)


@pytest.fixture(autouse=True)
def _isolate_feature_registry():
    snapshot = dict(index_features._FEATURES)
    index_features._FEATURES.clear()
    try:
        yield
    finally:
        index_features._FEATURES.clear()
        index_features._FEATURES.update(snapshot)


def _old_cache(path: Path, *, plugin: str = "skyrim.esm") -> Path:
    """Write a schema version 1 cache with no feature metadata or tables."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO meta(key, value) VALUES('schema_version', '1')")
        conn.execute(
            "INSERT INTO plugins(name, display_name, path, size, mtime_ns, kind, "
            "light, masters, record_count, indexed_at, load_index) "
            "VALUES(?, ?, ?, ?, ?, 'ESM', 0, '[]', 1, 1.0, 0)",
            (plugin, "Skyrim.esm", str(path.parent / "Skyrim.esm"), 4, 1),
        )
        conn.execute(
            "INSERT INTO records(plugin, origin, object_id, raw_form_id, signature, "
            "editor_id, base_form_id, model_path) VALUES(?, ?, ?, ?, ?, ?, NULL, NULL)",
            (plugin, plugin, 0x14, 0x14, "WATR", "DefaultWater"),
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _register_table_feature(
    name: str,
    *,
    calls: list[str] | None = None,
    fail_times: int = 0,
    keys: tuple[str, ...] = ("a", "b"),
) -> str:
    table = f"{name}_cache"
    schema = (
        f"CREATE TABLE IF NOT EXISTS {table}("
        "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    attempts = {"n": 0}

    def builder(ctx) -> None:
        attempts["n"] += 1
        if calls is not None:
            calls.append(name)
        ctx.conn.execute(
            f"INSERT OR REPLACE INTO {table}(key, value) VALUES('partial', 'x')"
        )
        if attempts["n"] <= fail_times:
            raise RuntimeError(f"{name} interrupted")
        for key in keys:
            ctx.conn.execute(
                f"INSERT OR REPLACE INTO {table}(key, value) VALUES(?, ?)",
                (key, f"{name}:{key}"),
            )
        ctx.conn.execute(f"DELETE FROM {table} WHERE key = 'partial'")

    register_feature(name, builder, tables=(table,), schema=schema)
    return table


def _table_keys(conn: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[0]) for row in conn.execute(f"SELECT key FROM {table} ORDER BY key")]


def test_old_010_cache_opens_without_reset_and_reports_missing_cache(
    tmp_path: Path,
) -> None:
    _register_table_feature("cell_map")
    db_path = _old_cache(tmp_path / "index.sqlite3")

    store = Store(db_path)
    try:
        schema_version = store.conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()["value"]
        assert schema_version == "1"
        assert store.conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 1
        assert store.conn.execute("SELECT COUNT(*) FROM plugins").fetchone()[0] == 1
        assert feature_level(store.conn) == INDEX_FEATURE_LEVEL == 2
        marker = store.conn.execute(
            "SELECT value FROM meta WHERE key = 'index_feature_level'"
        ).fetchone()
        assert marker is not None and int(marker["value"]) == INDEX_FEATURE_LEVEL
        tables = {
            str(row["name"])
            for row in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "index_features" in tables
        assert "cell_map_cache" in tables
        assert feature_cache_status(store.conn) == {
            "featureLevel": INDEX_FEATURE_LEVEL,
            "missingCaches": ["cell_map"],
        }

        assert ensure_feature_cache(store.conn, "cell_map") is True
        assert _table_keys(store.conn, "cell_map_cache") == ["a", "b"]
        assert store.conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 1
        assert feature_cache_status(store.conn)["missingCaches"] == []
    finally:
        store.close()


def test_engine_status_reports_feature_level_and_missing_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register_table_feature("cell_map")
    _register_table_feature("asset_usage")
    home = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    game_dir = tmp_path / "Skyrim Special Edition"
    data = game_dir / "Data"
    data.mkdir(parents=True)
    (data / "Skyrim.esm").write_bytes(b"TES4")
    cfg = config_mod.Config(
        game_dir=str(game_dir.resolve()),
        data_dir=str(data.resolve()),
    )
    cfg.save()
    _old_cache(home / "cache" / "index.sqlite3")

    engine = Engine()
    try:
        status = engine.status()
        assert status["index"]["featureLevel"] == INDEX_FEATURE_LEVEL
        assert status["index"]["missingCaches"] == [
            "cell_map",
            "asset_usage",
            "cell_placements",
            "nif_texture_usage",
        ]
        assert status["index"]["records"] == 1
        assert status["index"]["plugins"] == 1
    finally:
        engine.shutdown()


def test_query_builds_only_the_missing_cache_it_needs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    _register_table_feature("cell_map", calls=calls)
    _register_table_feature("asset_usage", calls=calls)
    home = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    game_dir = tmp_path / "Skyrim Special Edition"
    data = game_dir / "Data"
    data.mkdir(parents=True)
    (data / "Skyrim.esm").write_bytes(b"TES4")
    config_mod.Config(
        game_dir=str(game_dir.resolve()),
        data_dir=str(data.resolve()),
    ).save()
    _old_cache(home / "cache" / "index.sqlite3")

    engine = Engine()
    try:
        assert engine.ensure_feature_cache("cell_map") is True
        assert calls == ["cell_map"]
        assert engine.ensure_feature_cache("cell_map") is False
        assert calls == ["cell_map"]

        conn = engine._db().conn
        assert missing_feature_caches(conn) == ["asset_usage"]
        assert _table_keys(conn, "cell_map_cache") == ["a", "b"]
        assert conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 1
        status = engine.status()
        assert status["index"]["missingCaches"] == [
            "asset_usage",
            "cell_placements",
            "nif_texture_usage",
        ]
        assert status["index"]["records"] == 1
    finally:
        engine.shutdown()


def test_partial_cache_only_builds_missing_feature_and_complete_cache_stays_complete(
    tmp_path: Path,
) -> None:
    calls: list[str] = []
    _register_table_feature("cell_map", calls=calls)
    _register_table_feature("asset_usage", calls=calls)
    db_path = _old_cache(tmp_path / "index.sqlite3")

    store = Store(db_path)
    try:
        assert missing_feature_caches(store.conn) == ["cell_map", "asset_usage"]
        ensure_feature_cache(store.conn, "cell_map")
        assert calls == ["cell_map"]
        assert missing_feature_caches(store.conn) == ["asset_usage"]
        assert _table_keys(store.conn, "asset_usage_cache") == []
    finally:
        store.close()

    # A partial cache opens without reset and keeps the completed feature.
    store = Store(db_path)
    try:
        assert missing_feature_caches(store.conn) == ["asset_usage"]
        assert _table_keys(store.conn, "cell_map_cache") == ["a", "b"]
        ensure_feature_cache(store.conn, "asset_usage")
        assert calls == ["cell_map", "asset_usage"]
        assert missing_feature_caches(store.conn) == []
    finally:
        store.close()

    # A complete cache needs no builder call when reopened.
    store = Store(db_path)
    try:
        assert feature_cache_status(store.conn) == {
            "featureLevel": INDEX_FEATURE_LEVEL,
            "missingCaches": [],
        }
        assert ensure_feature_cache(store.conn, "cell_map") is False
        assert ensure_feature_cache(store.conn, "asset_usage") is False
        assert calls == ["cell_map", "asset_usage"]
    finally:
        store.close()


def test_interrupted_cache_build_restarts_safely(tmp_path: Path) -> None:
    calls: list[str] = []
    _register_table_feature("cell_map", calls=calls, fail_times=1)
    db_path = _old_cache(tmp_path / "index.sqlite3")

    store = Store(db_path)
    try:
        with pytest.raises(RuntimeError, match="cell_map interrupted"):
            ensure_feature_cache(store.conn, "cell_map")
        row = store.conn.execute(
            "SELECT status FROM index_features WHERE name = 'cell_map'"
        ).fetchone()
        assert row is not None and row["status"] == "failed"
        assert "cell_map" in missing_feature_caches(store.conn)

        assert ensure_feature_cache(store.conn, "cell_map") is True
        assert calls == ["cell_map", "cell_map"]
        assert _table_keys(store.conn, "cell_map_cache") == ["a", "b"]
        assert missing_feature_caches(store.conn) == []
        assert store.conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 1
    finally:
        store.close()


def test_stale_building_state_from_crash_clears_partial_rows_and_restarts(
    tmp_path: Path,
) -> None:
    calls: list[str] = []
    _register_table_feature("cell_map", calls=calls)
    db_path = _old_cache(tmp_path / "index.sqlite3")

    store = Store(db_path)
    try:
        ensure_feature_cache(store.conn, "cell_map", force=True)
        # Simulate a hard process stop that leaves the building marker and rows.
        store.conn.execute("UPDATE index_features SET status = 'building' WHERE name = 'cell_map'")
        store.conn.execute("DELETE FROM cell_map_cache")
        store.conn.execute(
            "INSERT INTO cell_map_cache(key, value) VALUES('stale', 'leftover')"
        )
        assert missing_feature_caches(store.conn) == ["cell_map"]

        assert ensure_feature_cache(store.conn, "cell_map") is True
        assert calls == ["cell_map", "cell_map"]
        assert _table_keys(store.conn, "cell_map_cache") == ["a", "b"]
        status = store.conn.execute(
            "SELECT status, version FROM index_features WHERE name = 'cell_map'"
        ).fetchone()
        assert status["status"] == "complete"
        assert int(status["version"]) == 1
    finally:
        store.close()


def test_unknown_feature_raises_clear_error(tmp_path: Path) -> None:
    db_path = tmp_path / "index.sqlite3"
    store = Store(db_path)
    try:
        with pytest.raises(index_features.FeatureError, match="Unknown index feature cache"):
            ensure_feature_cache(store.conn, "missing_feature")
    finally:
        store.close()


def test_feature_version_bump_marks_cache_missing_and_rebuilds(tmp_path: Path) -> None:
    calls: list[str] = []
    table = _register_table_feature("cell_map", calls=calls)
    db_path = _old_cache(tmp_path / "index.sqlite3")
    store = Store(db_path)
    try:
        ensure_feature_cache(store.conn, "cell_map")
        unregister_feature("cell_map")
        _register_table_feature("cell_map", calls=calls)
        # Same version remains complete.
        assert missing_feature_caches(store.conn) == []
        unregister_feature("cell_map")
        rebuild_calls: list[str] = []

        def rebuild(ctx) -> None:
            rebuild_calls.append("v2")
            ctx.conn.execute(
                f"INSERT INTO {table}(key, value) VALUES('new', 'v2')"
            )

        schema = f"CREATE TABLE IF NOT EXISTS {table}(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        register_feature(
            "cell_map",
            rebuild,
            tables=(table,),
            schema=schema,
            version=2,
        )
        assert missing_feature_caches(store.conn) == ["cell_map"]
        assert ensure_feature_cache(store.conn, "cell_map") is True
        assert rebuild_calls == ["v2"]
        assert _table_keys(store.conn, table) == ["new"]
        assert missing_feature_caches(store.conn) == []
    finally:
        store.close()
