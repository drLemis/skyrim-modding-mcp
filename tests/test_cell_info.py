"""Tests for skyrim_cell_info and skyrim_cell_refs."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import index_features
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


def _color(r: int, g: int, b: int) -> bytes:
    return bytes((r, g, b, 0))


def _xcll(
    *,
    ambient: tuple[int, int, int] = (10, 20, 30),
    directional: tuple[int, int, int] = (40, 50, 60),
    fog_near_color: tuple[int, int, int] = (70, 80, 90),
    fog_near: float = 100.0,
    fog_far: float = 500.0,
    rotation_xy: int = 7,
    rotation_z: int = 11,
    directional_fade: float = 0.75,
    fog_clip: float = 1234.0,
    fog_power: float = 1.25,
    fog_max: float = 0.9,
    fade_begin: float = 200.0,
    fade_end: float = 400.0,
    inherits: int = 0x1FF,
) -> bytes:
    base = (
        _color(*ambient)
        + _color(*directional)
        + _color(*fog_near_color)
        + struct.pack(
            "<ffiifff",
            fog_near,
            fog_far,
            rotation_xy,
            rotation_z,
            directional_fade,
            fog_clip,
            fog_power,
        )
    )
    # Optional directional ambient colors, specular, scale, far fog color.
    optional = b"\x00" * 32 + _color(1, 2, 3)
    tail = struct.pack("<fffI", fog_max, fade_begin, fade_end, inherits)
    return base + optional + tail


def _cell(
    form_id: int,
    *,
    editor_id: str,
    name: str | None,
    flags: int,
    grid: tuple[int, int] | None = None,
    lighting_template: int | None = None,
    lighting: bytes | None = None,
    water_height: float | None = None,
    water_type: int | None = None,
    location: int | None = None,
) -> bytes:
    subs: list[tuple[bytes, bytes]] = [
        (b"EDID", editor_id.encode("utf-8") + b"\x00"),
    ]
    if name is not None:
        subs.append((b"FULL", name.encode("utf-8") + b"\x00"))
    subs.append((b"DATA", struct.pack("<H", flags)))
    if grid is not None:
        subs.append((b"XCLC", struct.pack("<iiI", grid[0], grid[1], 0)))
    if lighting is not None:
        subs.append((b"XCLL", lighting))
    if lighting_template is not None:
        subs.append((b"LTMP", struct.pack("<I", lighting_template)))
    if water_height is not None:
        subs.append((b"XCLW", struct.pack("<f", water_height)))
    if water_type is not None:
        subs.append((b"XCWT", struct.pack("<I", water_type)))
    if location is not None:
        subs.append((b"XLCN", struct.pack("<I", location)))
    return _record(b"CELL", form_id, subs)


def _base_plugin() -> bytes:
    lighting_template = _record(
        b"LGTM",
        0x0002A001,
        [(b"EDID", b"TestLightingTemplate\x00")],
    )
    water_type = _record(
        b"WATR",
        0x0002B001,
        [(b"EDID", b"TestWater\x00"), (b"FULL", b"Test Water\x00")],
    )
    location = _record(
        b"LCTN",
        0x0002C001,
        [(b"EDID", b"TestLocation\x00"), (b"FULL", b"Test Location\x00")],
    )
    stat = _record(
        b"STAT",
        0x0001C001,
        [(b"EDID", b"TestStat\x00"), (b"FULL", b"Test Statue\x00")],
    )
    chest = _record(
        b"STAT",
        0x0001C002,
        [(b"EDID", b"TestChest\x00")],
    )
    npc = _record(b"NPC_", 0x0001F001, [(b"EDID", b"TestNpc\x00")])

    interior_cell = _cell(
        0x0001A001,
        editor_id="Breezehome",
        name="Breezehome",
        flags=0x0003,
        lighting_template=0x0002A001,
        lighting=_xcll(),
        water_height=42.5,
        water_type=0x0002B001,
        location=0x0002C001,
    )
    interior_refs = _group(
        _form_label(0x0001A001),
        6,
        [
            _group(
                _form_label(0x0001A001),
                8,
                [
                    _refr(
                        0x0001B001,
                        0x0001C001,
                        (10.0, 20.0, 30.0),
                        rotation=(0.0, 0.0, 45.0),
                        persistent=True,
                        editor_id="BreezehomeDoor",
                    )
                ],
            ),
            _group(
                _form_label(0x0001A001),
                9,
                [
                    _refr(
                        0x0001B002,
                        0x0001C001,
                        (-1.5, 2.5, 3.5),
                        editor_id="BreezehomeLamp",
                    ),
                    _refr(
                        0x0001B003,
                        0x0001F001,
                        (5.0, 6.0, 7.0),
                        signature=b"ACHR",
                        editor_id="BreezehomeGuard",
                    ),
                    _refr(
                        0x0001B004,
                        0x0001C002,
                        (8.0, 9.0, 10.0),
                        editor_id="BreezehomeChest",
                    ),
                ],
            ),
        ],
    )
    interior_block = _group(
        b"\x00" * 4,
        2,
        [
            _group(
                b"\x00" * 4,
                3,
                [interior_cell, interior_refs],
            )
        ],
    )

    empty_cell = _cell(
        0x0001A002,
        editor_id="EmptyCell",
        name="Empty Cell",
        flags=0x0001,
    )
    empty_block = _group(
        b"\x00" * 4,
        2,
        [
            _group(
                b"\x00" * 4,
                3,
                [empty_cell],
            )
        ],
    )
    cell_top = _group(b"CELL", 0, [interior_block, empty_block])

    world = _record(
        b"WRLD",
        0x0000003C,
        [(b"EDID", b"Tamriel\x00"), (b"FULL", b"Skyrim\x00")],
    )
    exterior_cell = _cell(
        0x0001D001,
        editor_id="Wilderness",
        name="Whiterun Plains",
        flags=0,
        grid=(4, -2),
    )
    exterior_children = _group(
        _form_label(0x0001D001),
        6,
        [
            _group(
                _form_label(0x0001D001),
                8,
                [
                    _refr(
                        0x0001E001,
                        0x0001C001,
                        (16484.0, -8092.0, 100.0),
                        rotation=(0.0, 0.0, 90.0),
                        persistent=True,
                        editor_id="PlainsStatue",
                    )
                ],
            ),
            _group(
                _form_label(0x0001D001),
                9,
                [
                    _refr(
                        0x0001E002,
                        0x0001F001,
                        (16500.0, -8100.0, 101.0),
                        signature=b"ACHR",
                        editor_id="PlainsGuard",
                    )
                ],
            ),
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

    persistent_world_cell = _cell(
        0x0001D000,
        editor_id="PersistentWorld",
        name=None,
        flags=0,
        grid=(0, 0),
    )
    persistent_world_ref = _refr(
        0x0001E003,
        0x0001C001,
        (16490.0, -8095.0, 50.0),
        persistent=True,
        editor_id="PlainsPersistent",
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
        [
            persistent_world_cell,
            persistent_world_children,
            exterior_block,
        ],
    )
    world_top = _group(b"WRLD", 0, [world, world_children])

    return _plugin(
        [
            cell_top,
            world_top,
            _group(b"STAT", 0, [stat, chest]),
            _group(b"NPC_", 0, [npc]),
            _group(b"LGTM", 0, [lighting_template]),
            _group(b"WATR", 0, [water_type]),
            _group(b"LCTN", 0, [location]),
        ]
    )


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

    def factory() -> Engine:
        monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
        monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
        game_dir = tmp_path / "Skyrim Special Edition"
        data_dir = game_dir / "Data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "Skyrim.esm").write_bytes(_base_plugin())
        loadorder_path = tmp_path / "loadorder.txt"
        loadorder_path.write_text("Skyrim.esm\n", encoding="utf-8")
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


def test_cell_info_interior_reports_status_names_lighting_water_location(
    make_engine,
) -> None:
    engine = make_engine()

    result = engine.cell_info("Breezehome")

    assert result["ok"] is True
    assert result["formId"] == "0x0001A001"
    assert result["objectId"] == "0x01A001"
    assert result["signature"] == "CELL"
    assert result["editorId"] == "Breezehome"
    assert result["name"] == "Breezehome"
    assert result["interior"] is True
    assert result["worldspace"] is None
    assert result["grid"] is None
    assert result["flags"]["raw"] == 3
    assert "Is Interior Cell" in result["flags"]["names"]
    assert "Has Water" in result["flags"]["names"]

    lighting = result["lighting"]
    assert lighting["template"]["editorId"] == "TestLightingTemplate"
    assert lighting["template"]["signature"] == "LGTM"
    assert lighting["template"]["resolved"] is True
    assert lighting["ambientColor"] == {"red": 10, "green": 20, "blue": 30}
    assert lighting["directionalColor"] == {"red": 40, "green": 50, "blue": 60}
    assert lighting["fogColorNear"] == {"red": 70, "green": 80, "blue": 90}
    assert lighting["fogNear"] == 100.0
    assert lighting["fogFar"] == 500.0
    assert lighting["directionalRotation"] == {"xy": 7, "z": 11}
    assert lighting["directionalFade"] == 0.75
    assert lighting["fogClipDistance"] == 1234.0
    assert lighting["fogPower"] == 1.25
    assert lighting["fogMax"] == 0.9
    assert lighting["lightFadeBegin"] == 200.0
    assert lighting["lightFadeEnd"] == 400.0
    assert "Ambient Color" in lighting["inherits"]["names"]

    assert result["water"]["hasWater"] is True
    assert result["water"]["height"] == 42.5
    assert result["water"]["type"]["editorId"] == "TestWater"
    assert result["water"]["type"]["name"] == "Test Water"
    assert result["water"]["type"]["signature"] == "WATR"

    assert result["location"]["editorId"] == "TestLocation"
    assert result["location"]["name"] == "Test Location"
    assert result["location"]["signature"] == "LCTN"
    assert result["location"]["resolved"] is True


def test_cell_info_exterior_reports_worldspace_and_grid(make_engine) -> None:
    engine = make_engine()

    result = engine.cell_info("0x0001D001")

    assert result["ok"] is True
    assert result["formId"] == "0x0001D001"
    assert result["editorId"] == "Wilderness"
    assert result["name"] == "Whiterun Plains"
    assert result["interior"] is False
    assert result["worldspace"]["editorId"] == "Tamriel"
    assert result["worldspace"]["name"] == "Skyrim"
    assert result["grid"] == {"x": 4, "y": -2}
    assert result["lighting"] is None
    assert result["water"] is None
    assert result["location"] is None


def test_cell_info_accepts_exact_editorid_and_formid_and_rejects_other_records(
    make_engine,
) -> None:
    engine = make_engine()

    by_editor = engine.cell_info("breezehome")
    by_formid = engine.cell_info("0x0001A001")
    assert by_editor["formId"] == by_formid["formId"]
    assert by_editor["editorId"] == by_formid["editorId"]

    with pytest.raises(EngineError, match="not a CELL"):
        engine.cell_info("0x0001C001")


def test_cell_refs_lists_references_with_refid_base_signature_position(
    make_engine,
) -> None:
    engine = make_engine()

    result = engine.cell_refs("Breezehome")

    assert result["ok"] is True
    assert result["cell"]["formId"] == "0x0001A001"
    assert result["totalMatched"] == 4
    assert result["count"] == 4
    assert result["truncated"] is False
    by_ref = {item["refId"]: item for item in result["references"]}
    assert set(by_ref) == {
        "0x0001B001",
        "0x0001B002",
        "0x0001B003",
        "0x0001B004",
    }
    door = by_ref["0x0001B001"]
    assert door["signature"] == "REFR"
    assert door["editorId"] == "BreezehomeDoor"
    assert door["persistent"] is True
    assert door["position"] == {"x": 10.0, "y": 20.0, "z": 30.0}
    assert door["rotation"] == {"x": 0.0, "y": 0.0, "z": 45.0}
    assert door["base"]["formId"] == "0x0001C001"
    assert door["base"]["signature"] == "STAT"
    assert door["base"]["editorId"] == "TestStat"
    assert door["base"]["name"] == "Test Statue"

    guard = by_ref["0x0001B003"]
    assert guard["signature"] == "ACHR"
    assert guard["base"]["editorId"] == "TestNpc"
    assert guard["base"]["signature"] == "NPC_"


def test_cell_refs_filters_by_signature_name_and_base_together(
    make_engine,
) -> None:
    engine = make_engine()

    by_signature = engine.cell_refs("Breezehome", signature="achr")
    assert [item["refId"] for item in by_signature["references"]] == ["0x0001B003"]

    by_ref_name = engine.cell_refs("Breezehome", name="Door")
    assert [item["refId"] for item in by_ref_name["references"]] == ["0x0001B001"]

    by_base_editor = engine.cell_refs("Breezehome", base="TestStat")
    assert {item["refId"] for item in by_base_editor["references"]} == {
        "0x0001B001",
        "0x0001B002",
    }

    by_base_formid = engine.cell_refs("Breezehome", base="0x0001C002")
    assert [item["refId"] for item in by_base_formid["references"]] == ["0x0001B004"]

    by_base_name = engine.cell_refs("Breezehome", name="Statue")
    assert {item["refId"] for item in by_base_name["references"]} == {
        "0x0001B001",
        "0x0001B002",
    }

    by_base_alias = engine.cell_refs("Breezehome", base_object="TestChest")
    assert [item["refId"] for item in by_base_alias["references"]] == [
        "0x0001B004"
    ]

    combined = engine.cell_refs(
        "Breezehome",
        signature="REFR",
        name="Breezehome",
        base="TestStat",
    )
    assert combined["totalMatched"] == 2
    assert {item["refId"] for item in combined["references"]} == {
        "0x0001B001",
        "0x0001B002",
    }

    none = engine.cell_refs("Breezehome", signature="ACHR", base="TestStat")
    assert none["totalMatched"] == 0
    assert none["count"] == 0
    assert none["references"] == []


def test_cell_refs_exterior_and_empty_cells(make_engine) -> None:
    engine = make_engine()

    exterior = engine.cell_refs("0x0001D001")
    assert exterior["cell"]["interior"] is False
    assert exterior["cell"]["worldspace"]["editorId"] == "Tamriel"
    assert exterior["cell"]["grid"] == {"x": 4, "y": -2}
    assert {item["refId"] for item in exterior["references"]} == {
        "0x0001E001",
        "0x0001E002",
        "0x0001E003",
    }
    actor = next(
        item for item in exterior["references"] if item["refId"] == "0x0001E002"
    )
    assert actor["signature"] == "ACHR"
    assert actor["position"] == {"x": 16500.0, "y": -8100.0, "z": 101.0}

    empty = engine.cell_refs("EmptyCell")
    assert empty["ok"] is True
    assert empty["cell"]["editorId"] == "EmptyCell"
    assert empty["cell"]["interior"] is True
    assert empty["totalMatched"] == 0
    assert empty["count"] == 0
    assert empty["truncated"] is False
    assert empty["references"] == []

    info = engine.cell_info("EmptyCell")
    assert info["ok"] is True
    assert info["name"] == "Empty Cell"
    assert info["interior"] is True
    assert info["lighting"] is None
    assert info["water"] is None
    assert info["location"] is None


def test_cell_refs_limit_and_invalid_cell(make_engine) -> None:
    engine = make_engine()

    limited = engine.cell_refs("Breezehome", limit=2)
    assert limited["count"] == 2
    assert limited["totalMatched"] == 4
    assert limited["truncated"] is True

    with pytest.raises(EngineError, match="not a CELL"):
        engine.cell_refs("TestStat")


def test_server_registers_cell_tools() -> None:
    import asyncio

    from skyrim_modding_mcp import server

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_cell_info" in tools
    assert "skyrim_cell_refs" in tools
    info_schema = tools["skyrim_cell_info"].input_schema
    assert info_schema["required"] == ["query"]
    assert set(info_schema["properties"]) >= {"query", "plugin"}
    refs_schema = tools["skyrim_cell_refs"].input_schema
    assert refs_schema["required"] == ["query"]
    assert set(refs_schema["properties"]) >= {
        "query",
        "plugin",
        "signature",
        "name",
        "base",
        "base_object",
        "limit",
    }
