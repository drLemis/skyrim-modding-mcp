"""Cell placement cache and skyrim_where_is query logic.

The cache maps every indexed REFR and ACHR record copy to its cell,
worldspace, exterior grid, coordinates, and base object. It is stored as an
optional index feature cache so an existing 0.1.0 index opens without a
rebuild.
"""

from __future__ import annotations

import hashlib
import json
import math
import struct
from pathlib import Path
from typing import Any

import bethkit as bk

from .engine import Engine, EngineError
from .ids import hex24, hex32, origin_of_raw
from .index_features import (
    FeatureContext,
    ensure_feature_cache,
    is_feature_complete,
    register_feature,
    registered_features,
)

FEATURE_NAME = "cell_placements"
FEATURE_VERSION = 1

PLACEMENT_SIGS = frozenset({"REFR", "ACHR"})
PERSISTENT_FLAG = 0x00000400
CELL_SIZE = 4096.0

CELL_PLACEMENTS_TABLE = "cell_placements"
CELL_DEFINITIONS_TABLE = "cell_definitions"
CELL_META_TABLE = "cell_cache_meta"

CELL_SCHEMA = """
CREATE TABLE IF NOT EXISTS cell_placements(
    plugin TEXT NOT NULL COLLATE NOCASE,
    raw_form_id INTEGER NOT NULL,
    origin TEXT NOT NULL COLLATE NOCASE,
    object_id INTEGER NOT NULL,
    signature TEXT NOT NULL,
    editor_id TEXT,
    persistent INTEGER NOT NULL DEFAULT 0,
    cell_origin TEXT,
    cell_object_id INTEGER,
    world_origin TEXT,
    world_object_id INTEGER,
    grid_x INTEGER,
    grid_y INTEGER,
    x REAL,
    y REAL,
    z REAL,
    rot_x REAL,
    rot_y REAL,
    rot_z REAL,
    base_origin TEXT,
    base_object_id INTEGER,
    base_raw_form_id INTEGER,
    PRIMARY KEY(plugin, raw_form_id)
);
CREATE INDEX IF NOT EXISTS idx_cell_placements_identity
    ON cell_placements(origin, object_id);
CREATE INDEX IF NOT EXISTS idx_cell_placements_base
    ON cell_placements(base_origin, base_object_id);
CREATE TABLE IF NOT EXISTS cell_definitions(
    plugin TEXT NOT NULL COLLATE NOCASE,
    raw_form_id INTEGER NOT NULL,
    origin TEXT NOT NULL COLLATE NOCASE,
    object_id INTEGER NOT NULL,
    signature TEXT NOT NULL,
    editor_id TEXT,
    name TEXT,
    interior INTEGER NOT NULL DEFAULT 0,
    world_origin TEXT,
    world_object_id INTEGER,
    grid_x INTEGER,
    grid_y INTEGER,
    PRIMARY KEY(plugin, raw_form_id)
);
CREATE INDEX IF NOT EXISTS idx_cell_definitions_identity
    ON cell_definitions(origin, object_id);
CREATE INDEX IF NOT EXISTS idx_cell_definitions_grid
    ON cell_definitions(world_origin, world_object_id, grid_x, grid_y);
CREATE TABLE IF NOT EXISTS cell_cache_meta(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def ensure_registered() -> None:
    """Register the cell placement feature cache when it is not registered."""
    if any(spec.name == FEATURE_NAME for spec in registered_features()):
        return
    register_feature(
        FEATURE_NAME,
        build_cell_cache,
        tables=(
            CELL_PLACEMENTS_TABLE,
            CELL_DEFINITIONS_TABLE,
            CELL_META_TABLE,
        ),
        schema=CELL_SCHEMA,
        version=FEATURE_VERSION,
        description="Maps REFR and ACHR records to cells, worldspaces, grids, and coordinates.",
    )


def _sig_text(sig: object) -> str:
    if isinstance(sig, (bytes, bytearray)):
        return bytes(sig).decode("ascii", "replace").rstrip("\x00")
    return str(sig).rstrip("\x00")


def _decode_text(raw: bytes) -> str | None:
    data = bytes(raw).split(b"\x00", 1)[0]
    if not data:
        return None
    if len(data) == 4 and not all(32 <= byte < 127 for byte in data):
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("cp1252", "replace")
    text = text.strip()
    if not text or any(ord(ch) < 32 for ch in text):
        return None
    return text[:400]


def _sub_bytes(rec: Any, signature: bytes) -> bytes | None:
    try:
        sub = rec.find_subrecord(signature)
    except Exception:
        return None
    if sub is None:
        return None
    try:
        return bytes(sub.raw_bytes)
    except Exception:
        return None


def _read_editor_id(rec: Any) -> str | None:
    raw = _sub_bytes(rec, b"EDID")
    return _decode_text(raw) if raw is not None else None


def _read_name(rec: Any) -> str | None:
    raw = _sub_bytes(rec, b"FULL")
    return _decode_text(raw) if raw is not None else None


def _read_coordinates(rec: Any) -> tuple[float | None, ...]:
    raw = _sub_bytes(rec, b"DATA")
    if raw is None:
        return (None, None, None, None, None, None)
    if len(raw) >= 24:
        values = struct.unpack_from("<6f", raw, 0)
    elif len(raw) >= 12:
        x, y, z = struct.unpack_from("<3f", raw, 0)
        values = (x, y, z, None, None, None)
    else:
        return (None, None, None, None, None, None)
    out: list[float | None] = []
    for value in values:
        if value is None:
            out.append(None)
        elif math.isfinite(value):
            out.append(float(value))
        else:
            out.append(None)
    return tuple(out)


def _read_grid(rec: Any) -> tuple[int, int] | None:
    raw = _sub_bytes(rec, b"XCLC")
    if raw is None or len(raw) < 8:
        return None
    grid_x, grid_y = struct.unpack_from("<ii", raw, 0)
    return int(grid_x), int(grid_y)


def _read_base_raw(rec: Any) -> int | None:
    raw = _sub_bytes(rec, b"NAME")
    if raw is None or len(raw) != 4:
        return None
    return int.from_bytes(raw, "little")


def _grid_from_coordinates(
    x: float | None, y: float | None
) -> tuple[int, int] | None:
    if x is None or y is None:
        return None
    return math.floor(x / CELL_SIZE), math.floor(y / CELL_SIZE)


class _Sink:
    """Bounded batch writer for the cell feature cache."""

    def __init__(self, conn: Any, batch_size: int = 5000) -> None:
        self.conn = conn
        self.batch_size = batch_size
        self.placements: list[tuple] = []
        self.definitions: list[tuple] = []

    def add_definition(self, row: tuple) -> None:
        self.definitions.append(row)
        if len(self.definitions) >= self.batch_size:
            self.flush_definitions()

    def add_placement(self, row: tuple) -> None:
        self.placements.append(row)
        if len(self.placements) >= self.batch_size:
            self.flush_placements()

    def flush_definitions(self) -> None:
        if not self.definitions:
            return
        self.conn.executemany(
            "INSERT OR REPLACE INTO cell_definitions(plugin, raw_form_id, origin, "
            "object_id, signature, editor_id, name, interior, world_origin, "
            "world_object_id, grid_x, grid_y) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            self.definitions,
        )
        self.definitions.clear()

    def flush_placements(self) -> None:
        if not self.placements:
            return
        self.conn.executemany(
            "INSERT OR REPLACE INTO cell_placements(plugin, raw_form_id, origin, "
            "object_id, signature, editor_id, persistent, cell_origin, "
            "cell_object_id, world_origin, world_object_id, grid_x, grid_y, "
            "x, y, z, rot_x, rot_y, rot_z, base_origin, base_object_id, "
            "base_raw_form_id) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?, ?, ?, ?, ?)",
            self.placements,
        )
        self.placements.clear()

    def flush(self) -> None:
        self.flush_definitions()
        self.flush_placements()


class _PluginContext:
    def __init__(self, plugin: str, masters: list[str], sink: _Sink) -> None:
        self.plugin = plugin
        self.masters = masters
        self.sink = sink

    def identity(self, raw_form_id: int) -> tuple[str, int]:
        return origin_of_raw(raw_form_id, self.masters, self.plugin)


def _walk_group(
    group: Any,
    pctx: _PluginContext,
    *,
    world_ctx: dict[str, Any] | None,
    cell_ctx: dict[str, Any] | None,
    in_persistent_group: bool,
) -> None:
    parent_group_type = int(group.group_type)
    last_world: dict[str, Any] | None = None
    last_cell: dict[str, Any] | None = None

    for child in group:
        if isinstance(child, bk.Record):
            sig = _sig_text(child.signature)
            raw_form_id = int(child.form_id)
            if sig == "WRLD":
                origin, object_id = pctx.identity(raw_form_id)
                info = {
                    "origin": origin,
                    "object_id": object_id,
                    "editor_id": _read_editor_id(child),
                    "name": _read_name(child),
                }
                last_world = info
                pctx.sink.add_definition(
                    (
                        pctx.plugin,
                        raw_form_id,
                        origin,
                        object_id,
                        "WRLD",
                        info["editor_id"],
                        info["name"],
                        0,
                        None,
                        None,
                        None,
                        None,
                    )
                )
            elif sig == "CELL":
                origin, object_id = pctx.identity(raw_form_id)
                persistent_cell = parent_group_type == 1
                grid = _read_grid(child)
                exterior = (
                    grid is not None
                    or world_ctx is not None
                    or persistent_cell
                )
                world = world_ctx
                info = {
                    "origin": origin,
                    "object_id": object_id,
                    "editor_id": _read_editor_id(child),
                    "name": _read_name(child),
                    "interior": not exterior,
                    "persistent_cell": persistent_cell,
                    "world": world,
                    "grid": None if persistent_cell else grid,
                }
                last_cell = info
                pctx.sink.add_definition(
                    (
                        pctx.plugin,
                        raw_form_id,
                        origin,
                        object_id,
                        "CELL",
                        info["editor_id"],
                        info["name"],
                        1 if info["interior"] else 0,
                        world["origin"] if world else None,
                        world["object_id"] if world else None,
                        info["grid"][0] if info["grid"] else None,
                        info["grid"][1] if info["grid"] else None,
                    )
                )
            elif sig in PLACEMENT_SIGS:
                _emit_placement(
                    child,
                    sig,
                    raw_form_id,
                    pctx,
                    world_ctx=world_ctx,
                    cell_ctx=cell_ctx,
                    in_persistent_group=in_persistent_group,
                )
        elif isinstance(child, bk.Group):
            group_type = int(child.group_type)
            if group_type == 1:
                next_world = last_world if last_world is not None else world_ctx
                _walk_group(
                    child,
                    pctx,
                    world_ctx=next_world,
                    cell_ctx=cell_ctx,
                    in_persistent_group=False,
                )
            elif group_type in (6, 8, 9, 10):
                next_cell = last_cell if last_cell is not None else cell_ctx
                next_world = (
                    next_cell["world"]
                    if next_cell is not None and next_cell.get("world") is not None
                    else world_ctx
                )
                _walk_group(
                    child,
                    pctx,
                    world_ctx=next_world,
                    cell_ctx=next_cell,
                    in_persistent_group=in_persistent_group or group_type == 8,
                )
            else:
                _walk_group(
                    child,
                    pctx,
                    world_ctx=world_ctx,
                    cell_ctx=cell_ctx,
                    in_persistent_group=in_persistent_group,
                )


def _emit_placement(
    rec: Any,
    sig: str,
    raw_form_id: int,
    pctx: _PluginContext,
    *,
    world_ctx: dict[str, Any] | None,
    cell_ctx: dict[str, Any] | None,
    in_persistent_group: bool,
) -> None:
    origin, object_id = pctx.identity(raw_form_id)
    x, y, z, rot_x, rot_y, rot_z = _read_coordinates(rec)
    persistent = bool(int(rec.flags) & PERSISTENT_FLAG) or in_persistent_group

    base_raw = _read_base_raw(rec)
    base_origin: str | None = None
    base_object_id: int | None = None
    if base_raw is not None:
        base_origin, base_object_id = pctx.identity(base_raw)

    cell_origin: str | None = None
    cell_object_id: int | None = None
    world_origin: str | None = None
    world_object_id: int | None = None
    grid_x: int | None = None
    grid_y: int | None = None

    if cell_ctx is not None:
        world = cell_ctx.get("world")
        if cell_ctx.get("persistent_cell"):
            # Persistent worldspace references are stored in one synthetic
            # cell. Their real exterior cell follows from their coordinates.
            grid = _grid_from_coordinates(x, y)
            if grid is not None:
                grid_x, grid_y = grid
        else:
            cell_origin = cell_ctx["origin"]
            cell_object_id = cell_ctx["object_id"]
            grid = cell_ctx.get("grid")
            if grid is not None:
                grid_x, grid_y = int(grid[0]), int(grid[1])
        if world is not None:
            world_origin = world["origin"]
            world_object_id = world["object_id"]
    elif world_ctx is not None:
        world_origin = world_ctx["origin"]
        world_object_id = world_ctx["object_id"]
        grid = _grid_from_coordinates(x, y)
        if grid is not None:
            grid_x, grid_y = grid

    pctx.sink.add_placement(
        (
            pctx.plugin,
            raw_form_id,
            origin,
            object_id,
            sig,
            _read_editor_id(rec),
            1 if persistent else 0,
            cell_origin,
            cell_object_id,
            world_origin,
            world_object_id,
            grid_x,
            grid_y,
            x,
            y,
            z,
            rot_x,
            rot_y,
            rot_z,
            base_origin,
            base_object_id,
            base_raw,
        )
    )


def _source_key(conn: Any) -> str:
    rows = conn.execute(
        "SELECT name, path, size, mtime_ns, load_index FROM plugins "
        "ORDER BY load_index, name"
    ).fetchall()
    payload = [
        [
            str(row["name"]),
            str(row["path"]),
            int(row["size"]),
            int(row["mtime_ns"]),
            int(row["load_index"]),
        ]
        for row in rows
    ]
    return hashlib.sha1(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _read_stored_source_key(conn: Any) -> str | None:
    try:
        row = conn.execute(
            "SELECT value FROM cell_cache_meta WHERE key = 'source_key'"
        ).fetchone()
    except Exception:
        return None
    return str(row["value"]) if row is not None else None


def build_cell_cache(ctx: FeatureContext) -> None:
    """Build the cell placement cache from the indexed plugin files."""
    conn = ctx.conn
    sink = _Sink(conn)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            plugins = conn.execute(
                "SELECT name, path, load_index FROM plugins ORDER BY load_index, name"
            ).fetchall()
            for row in plugins:
                name = str(row["name"])
                path = Path(str(row["path"]))
                try:
                    plugin = bk.Plugin.open(path, bk.Game.SKYRIM_SE)
                except Exception:
                    continue
                try:
                    masters = [str(master).lower() for master in plugin.masters]
                    pctx = _PluginContext(name, masters, sink)
                    for group in plugin:
                        _walk_group(
                            group,
                            pctx,
                            world_ctx=None,
                            cell_ctx=None,
                            in_persistent_group=False,
                        )
                finally:
                    try:
                        plugin.close()
                    except Exception:
                        pass
            sink.flush()
            conn.execute(
                "INSERT OR REPLACE INTO cell_cache_meta(key, value) "
                "VALUES('source_key', ?)",
                (_source_key(conn),),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except Exception:
        raise


def ensure_cell_cache(engine: Engine) -> None:
    """Build or refresh the cell placement cache for the active index."""
    ensure_registered()
    conn = engine._db().conn
    complete = is_feature_complete(conn, FEATURE_NAME)
    stale = False
    if complete:
        stored = _read_stored_source_key(conn)
        stale = stored != _source_key(conn)
    if stale:
        ensure_feature_cache(conn, FEATURE_NAME, force=True)
    else:
        ensure_feature_cache(conn, FEATURE_NAME)


def _display(rows: dict[str, dict], key: str) -> str:
    row = rows.get(key)
    return str(row["display_name"]) if row is not None else key


def _plugin_display(conn: Any, key: str) -> str:
    row = conn.execute(
        "SELECT display_name FROM plugins WHERE name = ?", (key,)
    ).fetchone()
    return str(row["display_name"]) if row is not None else key


def _definition(
    conn: Any,
    rows: dict[str, dict],
    signature: str,
    origin: str,
    object_id: int,
) -> dict[str, Any] | None:
    found = conn.execute(
        "SELECT cd.*, p.display_name AS plugin_display, p.load_index "
        "FROM cell_definitions cd JOIN plugins p ON p.name = cd.plugin "
        "WHERE cd.signature = ? AND cd.origin = ? AND cd.object_id = ? "
        "ORDER BY p.load_index DESC",
        (signature, origin, object_id),
    ).fetchall()
    if not found:
        return None
    editor_id = None
    name = None
    source_plugin = str(found[0]["plugin_display"])
    for row in found:
        if editor_id is None and row["editor_id"] is not None:
            editor_id = str(row["editor_id"])
            source_plugin = str(row["plugin_display"])
        if name is None and row["name"] is not None:
            name = str(row["name"])
            if editor_id is None:
                source_plugin = str(row["plugin_display"])
    return {
        "formId": _format_identity(rows, origin, object_id),
        "objectId": hex24(object_id),
        "editorId": editor_id,
        "name": name,
        "sourcePlugin": source_plugin,
        "definitionPlugin": _display(rows, origin),
    }


def _format_identity(
    rows: dict[str, dict], origin: str, object_id: int
) -> str:
    # Use the same load-order FormID formatting as Engine._format_refid.
    row = rows.get(origin)
    if row is None:
        return hex32(object_id)
    if int(row["light"]):
        lights = [
            item
            for item in sorted(rows.values(), key=lambda r: int(r["load_index"]))
            if int(item["light"])
        ]
        slot = next(
            (index for index, item in enumerate(lights) if item["name"] == origin),
            None,
        )
        if slot is None:
            return hex32(object_id)
        return hex32(0xFE000000 | ((slot & 0xFFF) << 12) | (object_id & 0xFFF))
    index = int(row["load_index"])
    if index < 0 or index >= 0xFE:
        return hex32(object_id)
    return hex32((index << 24) | (object_id & 0xFFFFFF))


def _cell_by_grid(
    conn: Any,
    rows: dict[str, dict],
    world_origin: str,
    world_object_id: int,
    grid_x: int,
    grid_y: int,
) -> dict[str, Any] | None:
    found = conn.execute(
        "SELECT cd.*, p.display_name AS plugin_display, p.load_index "
        "FROM cell_definitions cd JOIN plugins p ON p.name = cd.plugin "
        "WHERE cd.signature = 'CELL' AND cd.world_origin = ? AND "
        "cd.world_object_id = ? AND cd.grid_x = ? AND cd.grid_y = ? "
        "ORDER BY p.load_index DESC",
        (world_origin, world_object_id, grid_x, grid_y),
    ).fetchall()
    if not found:
        return None
    origin = str(found[0]["origin"])
    object_id = int(found[0]["object_id"])
    info = _definition(conn, rows, "CELL", origin, object_id)
    if info is None:
        return None
    info["interior"] = bool(int(found[0]["interior"]))
    return info


def _cell_payload(
    engine: Engine,
    conn: Any,
    rows: dict[str, dict],
    placement: dict[str, Any],
) -> dict[str, Any] | None:
    cell_origin = placement["cell_origin"]
    cell_object_id = placement["cell_object_id"]
    if cell_origin is not None and cell_object_id is not None:
        info = _definition(
            conn, rows, "CELL", str(cell_origin), int(cell_object_id)
        )
        if info is None:
            info = {
                "formId": _format_identity(rows, str(cell_origin), int(cell_object_id)),
                "objectId": hex24(int(cell_object_id)),
                "editorId": None,
                "name": None,
                "sourcePlugin": _display(rows, str(cell_origin)),
                "definitionPlugin": _display(rows, str(cell_origin)),
            }
        info["interior"] = placement["world_origin"] is None
        return info
    if (
        placement["world_origin"] is not None
        and placement["world_object_id"] is not None
        and placement["grid_x"] is not None
        and placement["grid_y"] is not None
    ):
        return _cell_by_grid(
            conn,
            rows,
            str(placement["world_origin"]),
            int(placement["world_object_id"]),
            int(placement["grid_x"]),
            int(placement["grid_y"]),
        )
    return None


def _worldspace_payload(
    conn: Any,
    rows: dict[str, dict],
    placement: dict[str, Any],
) -> dict[str, Any] | None:
    world_origin = placement["world_origin"]
    world_object_id = placement["world_object_id"]
    if world_origin is None or world_object_id is None:
        return None
    info = _definition(conn, rows, "WRLD", str(world_origin), int(world_object_id))
    if info is None:
        info = {
            "formId": _format_identity(rows, str(world_origin), int(world_object_id)),
            "objectId": hex24(int(world_object_id)),
            "editorId": None,
            "name": None,
            "sourcePlugin": _display(rows, str(world_origin)),
            "definitionPlugin": _display(rows, str(world_origin)),
        }
    return info


def _base_payload(
    engine: Engine,
    rows: dict[str, dict],
    placement: dict[str, Any],
) -> dict[str, Any] | None:
    base_origin = placement["base_origin"]
    base_object_id = placement["base_object_id"]
    if base_origin is None or base_object_id is None:
        return None
    origin = str(base_origin)
    object_id = int(base_object_id)
    winner = engine._winner(origin, object_id)
    out: dict[str, Any] = {
        "formId": engine._format_refid(origin, object_id, rows),
        "objectId": hex24(object_id),
        "signature": str(winner["signature"]) if winner is not None else None,
        "editorId": winner["editor_id"] if winner is not None else None,
        "sourcePlugin": _display(rows, origin),
        "winningPlugin": (
            str(winner["plugin_display"]) if winner is not None else None
        ),
        "resolved": winner is not None,
    }
    return out


def _round_coord(value: Any) -> float | None:
    if value is None:
        return None
    return round(float(value), 4)


def _coordinates_payload(placement: dict[str, Any]) -> dict[str, Any] | None:
    if (
        placement["x"] is None
        or placement["y"] is None
        or placement["z"] is None
    ):
        return None
    rotation = None
    if (
        placement["rot_x"] is not None
        or placement["rot_y"] is not None
        or placement["rot_z"] is not None
    ):
        rotation = {
            "x": _round_coord(placement["rot_x"]),
            "y": _round_coord(placement["rot_y"]),
            "z": _round_coord(placement["rot_z"]),
        }
    return {
        "x": _round_coord(placement["x"]),
        "y": _round_coord(placement["y"]),
        "z": _round_coord(placement["z"]),
        "rotation": rotation,
    }


def _placement_payload(
    engine: Engine,
    conn: Any,
    rows: dict[str, dict],
    placement: dict[str, Any],
) -> dict[str, Any]:
    origin = str(placement["origin"])
    object_id = int(placement["object_id"])
    plugin = str(placement["plugin"])
    grid = None
    if placement["grid_x"] is not None and placement["grid_y"] is not None:
        grid = {"x": int(placement["grid_x"]), "y": int(placement["grid_y"])}
    source_plugin = _display(rows, plugin)
    out: dict[str, Any] = {
        "refId": engine._format_refid(origin, object_id, rows),
        "objectId": hex24(object_id),
        "signature": str(placement["signature"]),
        "editorId": placement["editor_id"],
        "persistent": bool(int(placement["persistent"])),
        "cell": _cell_payload(engine, conn, rows, placement),
        "worldspace": _worldspace_payload(conn, rows, placement),
        "grid": grid,
        "coordinates": _coordinates_payload(placement),
        "base": _base_payload(engine, rows, placement),
        "sourcePlugin": source_plugin,
        "winningPlugin": source_plugin,
        "definitionPlugin": _display(rows, origin),
    }
    return out


def _placement_for_identity(
    conn: Any, origin: str, object_id: int
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT cp.*, p.display_name AS placement_display, p.load_index "
        "FROM cell_placements cp JOIN plugins p ON p.name = cp.plugin "
        "WHERE cp.origin = ? AND cp.object_id = ? "
        "ORDER BY p.load_index DESC LIMIT 1",
        (origin, object_id),
    ).fetchone()
    return dict(row) if row is not None else None


def _placements_for_base(
    conn: Any, origin: str, object_id: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT cp.*, p.display_name AS placement_display, p.load_index "
        "FROM cell_placements cp JOIN plugins p ON p.name = cp.plugin "
        "WHERE cp.base_origin = ? AND cp.base_object_id = ? "
        "ORDER BY p.load_index DESC, cp.object_id, cp.plugin",
        (origin, object_id),
    ).fetchall()
    seen: set[tuple[str, int]] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        identity = (str(item["origin"]), int(item["object_id"]))
        if identity in seen:
            continue
        seen.add(identity)
        out.append(item)
    return out


def _base_query_payload(
    engine: Engine,
    rows: dict[str, dict],
    origin: str,
    object_id: int,
    record: dict[str, Any],
) -> dict[str, Any]:
    return {
        "formId": engine._format_refid(origin, object_id, rows),
        "objectId": hex24(object_id),
        "signature": str(record["signature"]),
        "editorId": record["editor_id"],
        "sourcePlugin": _display(rows, origin),
        "winningPlugin": str(record["plugin_display"]),
        "definitionPlugin": _display(rows, origin),
        "resolved": True,
    }


def where_is_engine(
    engine: Engine,
    query: Any,
    plugin: str | None = None,
    kind: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Return the cell placement for one reference or base object."""
    with engine.lock:
        engine._require_configured()
        ensure_cell_cache(engine)
        ident = engine._resolve_identity(query, plugin)
        record = ident["record"]
        origin = str(ident["origin"])
        object_id = int(ident["object_id"])
        signature = str(record["signature"])
        rows = engine._plugin_rows()
        conn = engine._db().conn

        forced = str(kind).strip().lower() if kind is not None else None
        if forced not in (None, "", "reference", "base"):
            raise EngineError("kind must be 'reference', 'base', or omitted.")
        if forced == "":
            forced = None
        if forced is None:
            query_kind = "reference" if signature in PLACEMENT_SIGS else "base"
        elif forced == "reference":
            if signature not in PLACEMENT_SIGS:
                raise EngineError(
                    f"Query {query} resolves to a {signature} record, not a REFR "
                    "or ACHR reference. Omit kind or pass kind='base' to list "
                    "placements of a base object."
                )
            query_kind = "reference"
        else:
            query_kind = "base"

        if query_kind == "reference":
            placement = _placement_for_identity(conn, origin, object_id)
            if placement is None:
                raise EngineError(
                    f"Reference {query} has no indexed cell placement. "
                    "Call skyrim_configure(full_rebuild=True) if the index changed."
                )
            out: dict[str, Any] = {
                "ok": True,
                "query": str(query),
                "queryKind": "reference",
                "match": ident["match"],
            }
            out.update(_placement_payload(engine, conn, rows, placement))
            return out

        base = _base_query_payload(engine, rows, origin, object_id, record)
        all_placements = _placements_for_base(conn, origin, object_id)
        cap = max(1, min(int(limit), 200))
        selected = all_placements[:cap]
        placements = [
            _placement_payload(engine, conn, rows, placement)
            for placement in selected
        ]
        out = {
            "ok": True,
            "query": str(query),
            "queryKind": "base",
            "match": ident["match"],
            "base": base,
            "totalMatched": len(all_placements),
            "count": len(placements),
            "truncated": len(all_placements) > len(placements),
            "placements": placements,
        }
        if not placements:
            out["hint"] = (
                "No indexed REFR or ACHR record uses this record as its base object."
            )
        return out
