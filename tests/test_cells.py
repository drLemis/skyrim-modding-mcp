"""Tests for cell placement indexing and skyrim_where_is."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import index_features
from skyrim_modding_mcp.cells import FEATURE_NAME, ensure_registered
from skyrim_modding_mcp.engine import Engine, EngineError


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


def _plugin(
    groups: list[bytes],
    masters: tuple[str, ...] = (),
) -> bytes:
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
    rotation: tuple[float, float, float] | None = None,
    persistent: bool = False,
    editor_id: str | None = None,
    signature: bytes = b"REFR",
) -> bytes:
    subs: list[tuple[bytes, bytes]] = []
    if editor_id is not None:
        subs.append((b"EDID", editor_id.encode("utf-8") + b"\x00"))
    subs.append((b"NAME", struct.pack("<I", base_form_id)))
    if rotation is not None:
        data = struct.pack("<6f", *position, *rotation)
    else:
        data = struct.pack("<3f", *position)
    subs.append((b"DATA", data))
    return _record(signature, form_id, subs, flags=0x400 if persistent else 0)


def _base_plugin() -> bytes:
    stat = _record(b"STAT", 0x0001C001, [(b"EDID", b"TestStat\x00")])
    npc = _record(b"NPC_", 0x0001F001, [(b"EDID", b"TestNpc\x00")])

    interior_cell = _record(
        b"CELL",
        0x0001A001,
        [
            (b"EDID", b"Breezehome\x00"),
            (b"FULL", b"Breezehome\x00"),
            (b"DATA", b"\x00"),
        ],
    )
    persistent_ref = _refr(
        0x0001B001,
        0x0001C001,
        (10.0, 20.0, 30.0),
        rotation=(0.0, 0.0, 45.0),
        persistent=True,
        editor_id="BreezehomeDoor",
    )
    temporary_ref = _refr(0x0001B002, 0x0001C001, (-1.5, 2.5, 3.5))
    interior_children = _group(
        _form_label(0x0001A001),
        6,
        [
            _group(_form_label(0x0001A001), 8, [persistent_ref]),
            _group(_form_label(0x0001A001), 9, [temporary_ref]),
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
    cell_top = _group(b"CELL", 0, [interior_block])

    world = _record(
        b"WRLD",
        0x0000003C,
        [(b"EDID", b"Tamriel\x00"), (b"FULL", b"Skyrim\x00")],
    )
    exterior_cell = _record(
        b"CELL",
        0x0001D001,
        [(b"XCLC", struct.pack("<iiI", 4, -2, 0)), (b"DATA", b"\x00")],
    )
    exterior_ref = _refr(
        0x0001E001,
        0x0001C001,
        (16484.0, -8092.0, 100.0),
        rotation=(0.0, 0.0, 90.0),
        persistent=True,
    )
    exterior_achr = _refr(
        0x0001E002,
        0x0001F001,
        (16500.0, -8100.0, 101.0),
        signature=b"ACHR",
    )
    exterior_children = _group(
        _form_label(0x0001D001),
        6,
        [
            _group(_form_label(0x0001D001), 8, [exterior_ref]),
            _group(_form_label(0x0001D001), 9, [exterior_achr]),
        ],
    )
    exterior_block = _group(
        struct.pack("<hh", -2, 4),
        4,
        [
            _group(
                struct.pack("<hh", -2, 4),
                5,
                [exterior_cell, exterior_children],
            )
        ],
    )

    # Persistent worldspace cell stored directly in the world children group.
    persistent_world_cell = _record(
        b"CELL",
        0x0001D000,
        [(b"XCLC", struct.pack("<iiI", 0, 0, 0)), (b"DATA", b"\x00")],
    )
    persistent_world_ref = _refr(
        0x0001E003,
        0x0001C001,
        (16490.0, -8095.0, 50.0),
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
    world_children = _group(
        _form_label(0x0000003C),
        1,
        [persistent_world_cell, persistent_world_children, exterior_block],
    )
    world_top = _group(b"WRLD", 0, [world, world_children])

    return _plugin(
        [
            cell_top,
            world_top,
            _group(b"STAT", 0, [stat]),
            _group(b"NPC_", 0, [npc]),
        ]
    )


def _override_plugin() -> bytes:
    cell_override = _record(
        b"CELL",
        0x0001A001,
        [
            (b"EDID", b"Breezehome\x00"),
            (b"FULL", b"Breezehome\x00"),
            (b"DATA", b"\x00"),
        ],
    )
    ref_override = _refr(
        0x0001B001,
        0x0001C001,
        (99.0, 98.0, 97.0),
        persistent=True,
        editor_id="BreezehomeDoor",
    )
    new_ref = _refr(
        0x01000800,
        0x0001C001,
        (1.0, 2.0, 3.0),
    )
    children = _group(
        _form_label(0x0001A001),
        6,
        [
            _group(_form_label(0x0001A001), 8, [ref_override]),
            _group(_form_label(0x0001A001), 9, [new_ref]),
        ],
    )
    block = _group(
        b"\x00" * 4,
        2,
        [
            _group(
                b"\x00" * 4,
                3,
                [cell_override, children],
            )
        ],
    )
    return _plugin([_group(b"CELL", 0, [block])], masters=("Skyrim.esm",))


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


def test_where_is_interior_reference_returns_consistent_fields(make_engine) -> None:
    engine = make_engine()

    result = engine.where_is("0x0001B001")

    assert result["ok"] is True
    assert result["queryKind"] == "reference"
    assert result["refId"] == "0x0001B001"
    assert result["signature"] == "REFR"
    assert result["editorId"] == "BreezehomeDoor"
    assert result["persistent"] is True
    assert result["cell"] == {
        "formId": "0x0001A001",
        "objectId": "0x01A001",
        "editorId": "Breezehome",
        "name": "Breezehome",
        "sourcePlugin": "Skyrim.esm",
        "definitionPlugin": "Skyrim.esm",
        "interior": True,
    }
    assert result["worldspace"] is None
    assert result["grid"] is None
    assert result["coordinates"] == {
        "x": 10.0,
        "y": 20.0,
        "z": 30.0,
        "rotation": {"x": 0.0, "y": 0.0, "z": 45.0},
    }
    assert result["base"] == {
        "formId": "0x0001C001",
        "objectId": "0x01C001",
        "signature": "STAT",
        "editorId": "TestStat",
        "sourcePlugin": "Skyrim.esm",
        "winningPlugin": "Skyrim.esm",
        "resolved": True,
    }
    assert result["sourcePlugin"] == "Skyrim.esm"
    assert result["winningPlugin"] == "Skyrim.esm"
    assert result["definitionPlugin"] == "Skyrim.esm"

    temporary = engine.where_is("0x0001B002")
    assert temporary["persistent"] is False
    assert temporary["coordinates"] == {
        "x": -1.5,
        "y": 2.5,
        "z": 3.5,
        "rotation": None,
    }
    assert temporary["cell"]["formId"] == "0x0001A001"


def test_where_is_exterior_reference_and_actor(make_engine) -> None:
    engine = make_engine()

    result = engine.where_is("0x0001E001")

    assert result["queryKind"] == "reference"
    assert result["persistent"] is True
    assert result["cell"]["formId"] == "0x0001D001"
    assert result["cell"]["interior"] is False
    assert result["worldspace"] == {
        "formId": "0x0000003C",
        "objectId": "0x00003C",
        "editorId": "Tamriel",
        "name": "Skyrim",
        "sourcePlugin": "Skyrim.esm",
        "definitionPlugin": "Skyrim.esm",
    }
    assert result["grid"] == {"x": 4, "y": -2}
    assert result["coordinates"] == {
        "x": 16484.0,
        "y": -8092.0,
        "z": 100.0,
        "rotation": {"x": 0.0, "y": 0.0, "z": 90.0},
    }
    assert result["base"]["signature"] == "STAT"
    assert result["sourcePlugin"] == "Skyrim.esm"

    actor = engine.where_is("0x0001E002")
    assert actor["signature"] == "ACHR"
    assert actor["persistent"] is False
    assert actor["cell"]["formId"] == "0x0001D001"
    assert actor["worldspace"]["editorId"] == "Tamriel"
    assert actor["grid"] == {"x": 4, "y": -2}
    assert actor["base"]["signature"] == "NPC_"
    assert actor["base"]["editorId"] == "TestNpc"
    assert actor["coordinates"]["z"] == 101.0


def test_where_is_persistent_worldspace_reference_uses_coordinate_grid(
    make_engine,
) -> None:
    engine = make_engine()

    result = engine.where_is("0x0001E003")

    assert result["persistent"] is True
    assert result["worldspace"]["editorId"] == "Tamriel"
    assert result["grid"] == {"x": 4, "y": -2}
    assert result["cell"]["formId"] == "0x0001D001"
    assert result["coordinates"]["x"] == 16490.0


def test_where_is_base_formid_lists_placements_and_deduplicates_overrides(
    make_engine,
) -> None:
    engine = make_engine({"Mod.esp": _override_plugin()})

    result = engine.where_is("0x0001C001")

    assert result["ok"] is True
    assert result["queryKind"] == "base"
    assert result["base"]["formId"] == "0x0001C001"
    assert result["base"]["signature"] == "STAT"
    assert result["base"]["editorId"] == "TestStat"
    assert result["totalMatched"] == 5
    assert result["count"] == 5
    assert result["truncated"] is False
    by_ref = {item["refId"]: item for item in result["placements"]}
    assert set(by_ref) == {
        "0x0001B001",
        "0x0001B002",
        "0x0001E001",
        "0x0001E003",
        "0x01000800",
    }
    overridden = by_ref["0x0001B001"]
    assert overridden["sourcePlugin"] == "Mod.esp"
    assert overridden["definitionPlugin"] == "Skyrim.esm"
    assert overridden["coordinates"]["x"] == 99.0
    assert overridden["cell"]["formId"] == "0x0001A001"
    assert by_ref["0x01000800"]["sourcePlugin"] == "Mod.esp"
    assert by_ref["0x01000800"]["cell"]["editorId"] == "Breezehome"
    assert by_ref["0x0001E001"]["worldspace"]["editorId"] == "Tamriel"
    assert by_ref["0x0001E001"]["grid"] == {"x": 4, "y": -2}

    limited = engine.where_is("0x0001C001", limit=2)
    assert limited["count"] == 2
    assert limited["truncated"] is True
    assert limited["totalMatched"] == 5


def test_where_is_override_plugin_wins_for_reference_query(make_engine) -> None:
    engine = make_engine({"Mod.esp": _override_plugin()})

    result = engine.where_is("0x0001B001")

    assert result["sourcePlugin"] == "Mod.esp"
    assert result["winningPlugin"] == "Mod.esp"
    assert result["definitionPlugin"] == "Skyrim.esm"
    assert result["coordinates"]["x"] == 99.0
    assert result["cell"]["formId"] == "0x0001A001"
    assert result["base"]["editorId"] == "TestStat"


def test_where_is_disambiguation_rule_and_kind_override(make_engine) -> None:
    engine = make_engine()

    reference = engine.where_is("0x0001B001")
    assert reference["queryKind"] == "reference"

    base = engine.where_is("0x0001C001")
    assert base["queryKind"] == "base"

    with pytest.raises(EngineError, match="not a REFR or ACHR"):
        engine.where_is("0x0001C001", kind="reference")

    forced_base = engine.where_is("0x0001B001", kind="base")
    assert forced_base["queryKind"] == "base"
    assert forced_base["count"] == 0
    assert forced_base["placements"] == []
    assert "hint" in forced_base

    with pytest.raises(EngineError, match="kind must be"):
        engine.where_is("0x0001B001", kind="other")

    by_editor = engine.where_is("TestStat")
    assert by_editor["queryKind"] == "base"
    assert by_editor["base"]["editorId"] == "TestStat"

    with pytest.raises(EngineError, match="not a REFR or ACHR"):
        engine.where_is("0x0000003C", kind="reference")


def test_cell_cache_builds_lazily_on_old_index_and_reuses_complete_cache(
    make_engine,
) -> None:
    engine = make_engine()
    conn = engine._db().conn
    tables = {
        str(row["name"])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "cell_placements" not in tables
    assert "cell_definitions" not in tables

    first = engine.where_is("0x0001B001")
    assert first["cell"]["editorId"] == "Breezehome"
    assert "cell_placements" in {
        str(row["name"])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    state = conn.execute(
        "SELECT status, version FROM index_features WHERE name = ?",
        (FEATURE_NAME,),
    ).fetchone()
    assert state is not None
    assert state["status"] == "complete"
    assert int(state["version"]) == 1
    completed = conn.execute(
        "SELECT completed_at FROM index_features WHERE name = ?",
        (FEATURE_NAME,),
    ).fetchone()["completed_at"]
    assert conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] > 0

    second = engine.where_is("0x0001E001")
    assert second["worldspace"]["editorId"] == "Tamriel"
    assert (
        conn.execute(
            "SELECT completed_at FROM index_features WHERE name = ?",
            (FEATURE_NAME,),
        ).fetchone()["completed_at"]
        == completed
    )


def test_ensure_registered_is_idempotent() -> None:
    ensure_registered()
    ensure_registered()
    names = [spec.name for spec in index_features.registered_features()]
    assert names.count(FEATURE_NAME) == 1


def test_server_registers_where_is_tool() -> None:
    import asyncio

    from skyrim_modding_mcp import server

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_where_is" in tools
    schema = tools["skyrim_where_is"].input_schema
    assert schema["required"] == ["query"]
    assert set(schema["properties"]) >= {"query", "plugin", "kind", "limit"}
