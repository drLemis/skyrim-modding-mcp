"""Tests for spatial nearest-reference search."""

from __future__ import annotations

import math
import struct
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import index_features
from skyrim_modding_mcp.cells import FEATURE_NAME, ensure_registered
from skyrim_modding_mcp.engine import Engine, EngineError
from skyrim_modding_mcp.nearest import MAX_LIMIT, nearest_refs_engine


def _sub(signature: bytes, data: bytes) -> bytes:
    return signature + struct.pack("<H", len(data)) + data


def _record(
    signature: bytes,
    form_id: int,
    subrecords: list[tuple[bytes, bytes]],
    *,
    flags: int = 0,
) -> bytes:
    payload = b"".join(_sub(sig, data) for sig, data in subrecords)
    return (
        struct.pack("<4sIIIHHHH", signature, len(payload), flags, form_id, 0, 0, 0, 0)
        + payload
    )


def _group(label: bytes, group_type: int, children: list[bytes]) -> bytes:
    body = b"".join(children)
    return (
        b"GRUP"
        + struct.pack("<I", 24 + len(body))
        + label
        + struct.pack("<I", group_type)
        + b"\x00" * 8
        + body
    )


def _form_label(form_id: int) -> bytes:
    return struct.pack("<I", form_id)


def _plugin(groups: list[bytes], masters: tuple[str, ...] = ()) -> bytes:
    tes4_data = b"".join(
        _sub(b"MAST", master.encode("utf-8") + b"\x00")
        + _sub(b"DATA", b"\x00" * 8)
        for master in masters
    )
    tes4 = (
        struct.pack("<4sIIIHHHH", b"TES4", len(tes4_data), 0, 0, 0, 0, 0, 0)
        + tes4_data
    )
    return tes4 + b"".join(groups)


def _refr(
    form_id: int,
    base_form_id: int,
    position: tuple[float, float, float],
    *,
    persistent: bool = False,
    editor_id: str | None = None,
    signature: bytes = b"REFR",
) -> bytes:
    subs: list[tuple[bytes, bytes]] = []
    if editor_id is not None:
        subs.append((b"EDID", editor_id.encode("utf-8") + b"\x00"))
    subs.append((b"NAME", struct.pack("<I", base_form_id)))
    subs.append((b"DATA", struct.pack("<3f", *position)))
    return _record(signature, form_id, subs, flags=0x400 if persistent else 0)


def _cell(
    form_id: int,
    grid: tuple[int, int] | None = None,
    *,
    editor_id: str | None = None,
) -> bytes:
    subs: list[tuple[bytes, bytes]] = []
    if editor_id is not None:
        subs.append((b"EDID", editor_id.encode("utf-8") + b"\x00"))
    if grid is not None:
        subs.append((b"XCLC", struct.pack("<iiI", grid[0], grid[1], 0)))
    subs.append((b"DATA", b"\x00"))
    return _record(b"CELL", form_id, subs)


def _base_plugin() -> bytes:
    stat = _record(b"STAT", 0x0001C001, [(b"EDID", b"TestStat\x00")])
    npc = _record(b"NPC_", 0x0001F001, [(b"EDID", b"TestNpc\x00")])

    interior_cell = _cell(0x0001A001, editor_id="Breezehome")
    interior_ref = _refr(
        0x0001B001, 0x0001C001, (10.0, 20.0, 30.0), persistent=True
    )
    interior_children = _group(
        _form_label(0x0001A001),
        6,
        [
            _group(_form_label(0x0001A001), 8, [interior_ref]),
        ],
    )
    interior_block = _group(
        b"\x00" * 4,
        2,
        [
            _group(
                b"\x00" * 4,
                3,
                [interior_cell, interior_children],
            )
        ],
    )

    exterior_cell = _cell(0x0001D001, (0, 0))
    refs = [
        _refr(0x0001E001, 0x0001C001, (0.0, 0.0, 0.0)),
        _refr(0x0001E002, 0x0001C001, (100.0, 0.0, 0.0)),
        _refr(
            0x0001E003,
            0x0001F001,
            (0.0, 100.0, 0.0),
            signature=b"ACHR",
        ),
        _refr(
            0x0001E004,
            0x0001C001,
            (30.0, 40.0, 0.0),
            editor_id="SourceRef",
        ),
        _refr(0x0001E005, 0x0001C001, (300.0, 400.0, 0.0)),
    ]
    exterior_children = _group(
        _form_label(0x0001D001),
        6,
        [_group(_form_label(0x0001D001), 9, refs)],
    )
    neighbor_cell = _cell(0x0001D002, (-1, 0))
    exterior_block = _group(
        struct.pack("<hh", 0, 0),
        4,
        [
            _group(
                struct.pack("<hh", 0, 0),
                5,
                [exterior_cell, exterior_children, neighbor_cell],
            )
        ],
    )

    persistent_world_cell = _cell(0x0001D000, (0, 0))
    persistent_world_ref = _refr(
        0x0001E006,
        0x0001C001,
        (-50.0, 0.0, 0.0),
        persistent=True,
    )
    persistent_world_children = _group(
        _form_label(0x0001D000),
        6,
        [
            _group(
                _form_label(0x0001D000),
                8,
                [persistent_world_ref],
            )
        ],
    )

    world = _record(
        b"WRLD",
        0x0000003C,
        [(b"EDID", b"Tamriel\x00"), (b"FULL", b"Skyrim\x00")],
    )
    world_children = _group(
        _form_label(0x0000003C),
        1,
        [persistent_world_cell, persistent_world_children, exterior_block],
    )
    world_top = _group(b"WRLD", 0, [world, world_children])
    cell_top = _group(b"CELL", 0, [interior_block])

    return _plugin(
        [
            cell_top,
            world_top,
            _group(b"STAT", 0, [stat]),
            _group(b"NPC_", 0, [npc]),
        ]
    )


def _override_plugin() -> bytes:
    world = _record(
        b"WRLD",
        0x0000003C,
        [(b"EDID", b"Tamriel\x00"), (b"FULL", b"Skyrim\x00")],
    )
    moved_ref = _refr(0x0001E001, 0x0001C001, (1000.0, 0.0, 0.0))
    cell_override = _cell(0x0001D001, (0, 0))
    children = _group(
        _form_label(0x0001D001),
        6,
        [_group(_form_label(0x0001D001), 9, [moved_ref])],
    )
    exterior_block = _group(
        struct.pack("<hh", 0, 0),
        4,
        [
            _group(
                struct.pack("<hh", 0, 0),
                5,
                [cell_override, children],
            )
        ],
    )
    world_children = _group(
        _form_label(0x0000003C), 1, [exterior_block]
    )
    world_top = _group(b"WRLD", 0, [world, world_children])
    return _plugin([world_top], masters=("Skyrim.esm",))


@pytest.fixture(autouse=True)
def _restore_feature_registry():
    snapshot = dict(index_features._FEATURES)
    index_features._FEATURES.clear()
    try:
        yield
    finally:
        index_features._FEATURES.clear()
        index_features._FEATURES.update(snapshot)


@pytest.fixture
def make_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    engines: list[Engine] = []

    def factory(
        plugin_records: dict[str, bytes] | None = None,
        load_order: list[str] | None = None,
    ) -> Engine:
        monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
        monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
        game_dir = tmp_path / "Skyrim Special Edition"
        data_dir = game_dir / "Data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "Skyrim.esm").write_bytes(_base_plugin())
        for name, blob in (plugin_records or {}).items():
            (data_dir / name).write_bytes(blob)
        order = load_order or ["Skyrim.esm", *(plugin_records or {}).keys()]
        loadorder_path = tmp_path / "loadorder.txt"
        loadorder_path.write_text("\n".join(order) + "\n", encoding="utf-8")
        engine = Engine()
        engines.append(engine)
        engine.configure(
            game_dir=str(game_dir),
            loadorder_txt=str(loadorder_path),
            wait_seconds=15,
        )
        return engine

    yield factory
    for engine in engines:
        engine.shutdown()


def test_nearest_refs_coordinates_query_sorts_by_distance_and_returns_fields(
    make_engine,
) -> None:
    engine = make_engine()

    result = nearest_refs_engine(
        engine, worldspace="Tamriel", x=0.0, y=0.0, z=0.0, radius=200.0
    )

    assert result["ok"] is True
    assert result["queryKind"] == "coordinates"
    assert result["worldspace"]["editorId"] == "Tamriel"
    assert result["center"] == {"x": 0.0, "y": 0.0, "z": 0.0}
    assert result["radius"] == 200.0
    assert result["limit"] == 25
    assert result["totalMatched"] == 5
    assert result["count"] == 5
    assert result["truncated"] is False
    assert "source" not in result

    ref_ids = [item["refId"] for item in result["results"]]
    assert ref_ids == [
        "0x0001E001",
        "0x0001E004",
        "0x0001E006",
        "0x0001E002",
        "0x0001E003",
    ]
    distances = [item["distance"] for item in result["results"]]
    assert distances == [0.0, 50.0, 50.0, 100.0, 100.0]
    assert distances == sorted(distances)

    first = result["results"][0]
    assert first["signature"] == "REFR"
    assert first["coordinates"]["x"] == 0.0
    assert first["coordinates"]["y"] == 0.0
    assert first["coordinates"]["z"] == 0.0
    assert first["cell"]["formId"] == "0x0001D001"
    assert first["cell"]["interior"] is False
    assert first["base"]["formId"] == "0x0001C001"
    assert first["base"]["signature"] == "STAT"
    assert first["base"]["editorId"] == "TestStat"

    actor = result["results"][4]
    assert actor["signature"] == "ACHR"
    assert actor["base"]["signature"] == "NPC_"
    assert actor["base"]["editorId"] == "TestNpc"

    persistent = result["results"][2]
    assert persistent["refId"] == "0x0001E006"
    assert persistent["persistent"] is True
    assert persistent["coordinates"]["x"] == -50.0
    assert persistent["cell"]["formId"] == "0x0001D002"


def test_nearest_refs_source_reference_query_excludes_source_and_sorts(
    make_engine,
) -> None:
    engine = make_engine()

    result = nearest_refs_engine(engine, ref="0x0001E004", radius=100.0)

    assert result["ok"] is True
    assert result["queryKind"] == "reference"
    assert result["worldspace"]["editorId"] == "Tamriel"
    assert result["center"] == {"x": 30.0, "y": 40.0, "z": 0.0}
    assert result["source"]["refId"] == "0x0001E004"
    assert result["source"]["signature"] == "REFR"
    assert result["source"]["editorId"] == "SourceRef"
    assert result["source"]["coordinates"]["x"] == 30.0
    assert result["totalMatched"] == 4
    assert result["count"] == 4
    assert result["truncated"] is False

    ref_ids = [item["refId"] for item in result["results"]]
    assert ref_ids == [
        "0x0001E001",
        "0x0001E003",
        "0x0001E002",
        "0x0001E006",
    ]
    assert "0x0001E004" not in ref_ids
    distances = [item["distance"] for item in result["results"]]
    assert distances[0] == 50.0
    assert distances[1] == pytest.approx(math.hypot(30.0, 60.0), abs=1e-4)
    assert distances[2] == pytest.approx(math.hypot(70.0, 40.0), abs=1e-4)
    assert distances[3] == pytest.approx(math.hypot(80.0, 40.0), abs=1e-4)

    by_editor = nearest_refs_engine(engine, ref="SourceRef", radius=50.0)
    assert [item["refId"] for item in by_editor["results"]] == ["0x0001E001"]


def test_nearest_refs_radius_boundary_includes_exact_distance(
    make_engine,
) -> None:
    engine = make_engine()

    exact = nearest_refs_engine(
        engine, worldspace="Tamriel", x=0.0, y=0.0, z=0.0, radius=50.0
    )
    assert [item["refId"] for item in exact["results"]] == [
        "0x0001E001",
        "0x0001E004",
        "0x0001E006",
    ]
    assert exact["totalMatched"] == 3

    at_hundred = nearest_refs_engine(
        engine, worldspace="Tamriel", x=0.0, y=0.0, z=0.0, radius=100.0
    )
    assert at_hundred["totalMatched"] == 5
    assert [item["distance"] for item in at_hundred["results"]] == [
        0.0,
        50.0,
        50.0,
        100.0,
        100.0,
    ]

    just_under = nearest_refs_engine(
        engine, worldspace="Tamriel", x=0.0, y=0.0, z=0.0, radius=49.9
    )
    assert [item["refId"] for item in just_under["results"]] == ["0x0001E001"]
    assert just_under["totalMatched"] == 1


def test_nearest_refs_empty_results_return_hint(make_engine) -> None:
    engine = make_engine()

    empty = nearest_refs_engine(
        engine, worldspace="Tamriel", x=100000.0, y=100000.0, z=0.0, radius=10.0
    )
    assert empty["ok"] is True
    assert empty["results"] == []
    assert empty["count"] == 0
    assert empty["totalMatched"] == 0
    assert empty["truncated"] is False
    assert "hint" in empty

    lonely = nearest_refs_engine(engine, ref="0x0001E005", radius=10.0)
    assert lonely["results"] == []
    assert lonely["count"] == 0
    assert lonely["totalMatched"] == 0
    assert "hint" in lonely


def test_nearest_refs_enforces_maximum_result_count(make_engine) -> None:
    engine = make_engine()

    limited = nearest_refs_engine(
        engine, worldspace="Tamriel", x=0.0, y=0.0, z=0.0, radius=200.0, limit=2
    )
    assert limited["count"] == 2
    assert limited["totalMatched"] == 5
    assert limited["truncated"] is True
    assert limited["limit"] == 2
    assert [item["refId"] for item in limited["results"]] == [
        "0x0001E001",
        "0x0001E004",
    ]

    capped = nearest_refs_engine(
        engine,
        worldspace="Tamriel",
        x=0.0,
        y=0.0,
        z=0.0,
        radius=200.0,
        limit=MAX_LIMIT + 100,
    )
    assert capped["limit"] == MAX_LIMIT
    assert capped["count"] == 5
    assert capped["truncated"] is False


def test_nearest_refs_uses_winning_override_placement(make_engine) -> None:
    engine = make_engine({"Mod.esp": _override_plugin()})

    near_origin = nearest_refs_engine(
        engine, worldspace="Tamriel", x=0.0, y=0.0, z=0.0, radius=200.0
    )
    ref_ids = [item["refId"] for item in near_origin["results"]]
    assert "0x0001E001" not in ref_ids
    assert near_origin["totalMatched"] == 4

    near_moved = nearest_refs_engine(
        engine, worldspace="Tamriel", x=1000.0, y=0.0, z=0.0, radius=10.0
    )
    assert near_moved["count"] == 1
    moved = near_moved["results"][0]
    assert moved["refId"] == "0x0001E001"
    assert moved["coordinates"]["x"] == 1000.0
    assert moved["sourcePlugin"] == "Mod.esp"


def test_nearest_refs_validates_query_forms(make_engine) -> None:
    engine = make_engine()

    with pytest.raises(EngineError, match="Pass ref"):
        nearest_refs_engine(engine)

    with pytest.raises(EngineError, match="x, y, and z"):
        nearest_refs_engine(engine, worldspace="Tamriel", x=0.0, y=0.0)

    with pytest.raises(EngineError, match="Do not pass both"):
        nearest_refs_engine(
            engine,
            ref="0x0001E004",
            worldspace="Tamriel",
            x=0.0,
            y=0.0,
            z=0.0,
        )

    with pytest.raises(EngineError, match="radius must be greater than 0"):
        nearest_refs_engine(
            engine, worldspace="Tamriel", x=0.0, y=0.0, z=0.0, radius=0.0
        )

    with pytest.raises(EngineError, match="not a WRLD"):
        nearest_refs_engine(
            engine, worldspace="TestStat", x=0.0, y=0.0, z=0.0
        )

    with pytest.raises(EngineError, match="not a REFR or ACHR"):
        nearest_refs_engine(engine, ref="0x0001C001")

    with pytest.raises(EngineError, match="interior"):
        nearest_refs_engine(engine, ref="0x0001B001")


def test_nearest_refs_uses_cell_cache_and_registers_tool(make_engine) -> None:
    import asyncio

    from skyrim_modding_mcp import server

    engine = make_engine()
    conn = engine._db().conn
    tables = {
        str(row["name"])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "cell_placements" not in tables

    first = nearest_refs_engine(
        engine, worldspace="Tamriel", x=0.0, y=0.0, z=0.0, radius=100.0
    )
    assert first["count"] == 5
    state = conn.execute(
        "SELECT status FROM index_features WHERE name = ?", (FEATURE_NAME,)
    ).fetchone()
    assert state is not None
    assert state["status"] == "complete"
    completed = conn.execute(
        "SELECT completed_at FROM index_features WHERE name = ?",
        (FEATURE_NAME,),
    ).fetchone()["completed_at"]

    second = nearest_refs_engine(
        engine, worldspace="Tamriel", x=0.0, y=0.0, z=0.0, radius=50.0
    )
    assert second["count"] == 3
    assert (
        conn.execute(
            "SELECT completed_at FROM index_features WHERE name = ?",
            (FEATURE_NAME,),
        ).fetchone()["completed_at"]
        == completed
    )

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_nearest_refs" in tools
    schema = tools["skyrim_nearest_refs"].input_schema
    assert set(schema["properties"]) >= {
        "ref",
        "worldspace",
        "x",
        "y",
        "z",
        "plugin",
        "radius",
        "limit",
    }
    assert schema.get("required", []) == []


def test_ensure_registered_is_idempotent() -> None:
    ensure_registered()
    ensure_registered()
    names = [spec.name for spec in index_features.registered_features()]
    assert names.count(FEATURE_NAME) == 1
