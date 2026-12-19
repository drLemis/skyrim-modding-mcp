"""Fast unit tests that do not need a Skyrim install."""

from __future__ import annotations

import struct
from pathlib import Path

import bethkit as bk
import pytest

from skyrim_object_mcp import config as config_mod
from skyrim_object_mcp.engine import (
    Engine,
    EngineError,
    _collect_nested_matches,
    fields_to_json,
)
from skyrim_object_mcp.ids import (
    hex24,
    hex32,
    normalize_asset_path,
    origin_of_raw,
    parse_form_id,
    plugin_key,
    safe_relative_parts,
)
from skyrim_object_mcp.loadorder import build_load_order
from skyrim_object_mcp.nif import NifError, parse_nif
from skyrim_object_mcp.nif import find_blocks as find_nif_blocks
from skyrim_object_mcp.nif import summarize as summarize_nif


def _sized(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def _make_sse_nif(
    type_names: list[str],
    payloads: list[bytes],
    type_indices: list[int],
    strings: list[str],
    roots: tuple[int, ...] = (0,),
) -> bytes:
    """Build a minimal Skyrim SE (20.2.0.7, user 12, stream 100) NIF container."""
    out = b"Gamebryo File Format, Version 20.2.0.7\n"
    out += struct.pack("<IBI", 0x14020007, 1, 12)
    out += struct.pack("<I", len(payloads))
    out += struct.pack("<I", 100)
    out += b"\x01\x00" * 3  # author, process script, export script
    out += struct.pack("<H", len(type_names))
    for name in type_names:
        out += _sized(name)
    for index in type_indices:
        out += struct.pack("<H", index)
    for payload in payloads:
        out += struct.pack("<I", len(payload))
    out += struct.pack("<II", len(strings), 8)
    for text in strings:
        out += _sized(text)
    out += struct.pack("<I", 0)
    out += b"".join(payloads)
    out += struct.pack("<I", len(roots))
    for root in roots:
        out += struct.pack("<i", root)
    return out


def _key_nif(controller_type: str, controller_payload: bytes) -> bytes:
    node = struct.pack("<iIi", -1, 0, -1)
    interpolator = struct.pack("<fi", 0.5, 2)
    key_group = (
        struct.pack("<II", 2, 1)
        + struct.pack("<ff", 0.0, 0.0)
        + struct.pack("<ff", 2.0, -1.0)
    )
    return _make_sse_nif(
        ["NiNode", "NiFloatInterpolator", "NiFloatData", controller_type],
        [node, interpolator, key_group, controller_payload],
        [0, 1, 2, 3],
        ["SomeName"],
    )


def _touch(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(b"TES4")
    return path


def test_parse_form_id_accepts_hex_forms() -> None:
    assert parse_form_id("000EBEBF") == 0x000EBEBF
    assert parse_form_id("0x0010CC8E") == 0x0010CC8E
    assert parse_form_id("FormID: 0xFE00083F") == 0xFE00083F
    assert parse_form_id(0x10CC8E) == 0x10CC8E
    assert parse_form_id("FXNecroTendrilRingRef") is None
    assert parse_form_id("123456789") is None
    assert parse_form_id("") is None


def test_hex_formatters() -> None:
    assert hex32(0xEBEBF) == "0x000EBEBF"
    assert hex24(0xEBEBF) == "0x0EBEBF"


def test_plugin_key_strips_path_and_case() -> None:
    assert plugin_key(r"C:\Games\Data\Skyrim.ESM") == "skyrim.esm"
    assert plugin_key("Data/Mod.esp") == "mod.esp"


def test_asset_path_normalization() -> None:
    assert normalize_asset_path(r"Data\Textures\Water\DefaultWater.dds") == "textures/water/defaultwater.dds"
    assert normalize_asset_path("./meshes//Foo.NIF") == "meshes/foo.nif"
    assert normalize_asset_path("/meshes/foo.nif") == "meshes/foo.nif"


def test_safe_relative_parts_rejects_traversal() -> None:
    assert safe_relative_parts("meshes/actors/skeleton.nif") == ("meshes", "actors", "skeleton.nif")
    for bad in ("../secret.txt", "meshes/../../x", "/abs/path", "c:/windows/x", ""):
        with pytest.raises(ValueError):
            safe_relative_parts(bad)


def test_origin_of_raw_uses_master_list() -> None:
    assert origin_of_raw(0x000EBEBF, [], "Skyrim.esm") == ("skyrim.esm", 0x000EBEBF)
    assert origin_of_raw(0x00000123, ["Skyrim.esm"], "Mod.esp") == ("skyrim.esm", 0x00000123)
    assert origin_of_raw(0x01000123, ["Skyrim.esm"], "Mod.esp") == ("mod.esp", 0x00000123)


def test_load_order_from_loadorder_txt(tmp_path: Path) -> None:
    data = tmp_path / "Data"
    for name in ("Skyrim.esm", "Update.esm", "ModA.esp", "Light.esl"):
        _touch(data, name)
    lists = tmp_path / "lists"
    lists.mkdir()
    plugins = lists / "plugins.txt"
    plugins.write_text("# comment\n*ModA.esp\n*Light.esl\n", encoding="utf-8")
    loadorder = lists / "loadorder.txt"
    loadorder.write_text("Skyrim.esm\nUpdate.esm\nModA.esp\nLight.esl\n", encoding="utf-8")

    entries, info = build_load_order(data, plugins, loadorder)

    assert [entry.name for entry in entries] == ["skyrim.esm", "update.esm", "moda.esp", "light.esl"]
    assert info["source"] == "loadorder.txt"
    assert info["missing"] == []
    assert entries[2].display == "ModA.esp"


def test_load_order_plugins_txt_only_adds_masters(tmp_path: Path) -> None:
    data = tmp_path / "Data"
    for name in ("Skyrim.esm", "Update.esm", "ModB.esp"):
        _touch(data, name)
    plugins = tmp_path / "plugins.txt"
    plugins.write_text("*ModB.esp\n", encoding="utf-8")

    entries, info = build_load_order(data, plugins, None)

    assert [entry.name for entry in entries] == ["skyrim.esm", "update.esm", "modb.esp"]
    assert info["source"] == "plugins.txt"


def test_load_order_directory_scan(tmp_path: Path) -> None:
    data = tmp_path / "Data"
    for name in ("Skyrim.esm", "ModA.esp", "Light.esl"):
        _touch(data, name)

    entries, info = build_load_order(data, None, None)

    assert entries[0].name == "skyrim.esm"
    assert {entry.name for entry in entries[1:]} == {"light.esl", "moda.esp"}
    assert info["source"] == "directory-scan"


def test_resolve_install_accepts_game_root_and_data(tmp_path: Path) -> None:
    data = tmp_path / "Skyrim Special Edition" / "Data"
    _touch(data, "Skyrim.esm")

    game, resolved_data = config_mod.resolve_install(data.parent)
    assert game == data.parent.resolve()
    assert resolved_data == data.resolve()

    game2, data2 = config_mod.resolve_install(data)
    assert game2 == data.parent.resolve()
    assert data2 == data.resolve()

    with pytest.raises(ValueError):
        config_mod.resolve_install(tmp_path)


def test_fields_to_json_converts_schema_values() -> None:
    named = [
        bk.NamedField(name="A", value=1),
        bk.NamedField(
            name="B",
            value=[
                bk.NamedField(name="X", value=0.30000001192092896),
                bk.NamedField(name="Y", value=2.0),
            ],
        ),
        bk.NamedField(name="C", value=bk.TypedFormId(raw=0x000EBEB5, allowed_sigs=(b"STAT",))),
        bk.NamedField(name="D", value=bk.FlagsVal(raw_value=4, active_names=("Flag",))),
        bk.NamedField(name="E", value=b"\x01\x02"),
        bk.NamedField(
            name="F",
            value=[
                bk.NamedField(name="U", value=1),
                bk.NamedField(name="U", value=2),
            ],
        ),
    ]

    result = fields_to_json(named)

    assert result[0] == {"name": "A", "value": 1}
    assert result[1] == {"name": "B", "value": {"X": 0.3, "Y": 2.0}}
    assert result[2] == {"name": "C", "value": "0x000EBEB5"}
    assert result[3] == {"name": "D", "value": {"raw": 4, "flags": ["Flag"]}}
    assert result[4] == {"name": "E", "value": "0x0102"}
    assert result[5] == {
        "name": "F",
        "value": [{"name": "U", "value": 1}, {"name": "U", "value": 2}],
    }


def test_collect_nested_matches_finds_visual_data_fields() -> None:
    payload = [
        {"name": "Editor ID", "value": "DefaultWater"},
        {
            "name": "Visual Data",
            "value": [
                {"name": "Unknown", "value": 0.1},
                {"name": "Noise Properties - Layer One - UV Scale", "value": 1993.0},
                {"name": "Shallow Color", "value": {"Red": 37, "Green": 52}},
            ],
        },
        {"name": "Linear Velocity", "value": {"X": 0.22, "Y": 0.22, "Z": 0.0}},
    ]
    selected: list[dict] = []
    terms = ["uv scale"]
    for item in payload:
        if any(term in item["name"].lower() for term in terms):
            selected.append(item)
        else:
            _collect_nested_matches(item["value"], item["name"], terms, selected)

    assert selected == [
        {
            "name": "Visual Data / Noise Properties - Layer One - UV Scale",
            "value": 1993.0,
        }
    ]


def test_parse_nif_lighting_float_controller_chain() -> None:
    payload = struct.pack("<iHffffiiI", -1, 0, 1.0, 0.0, 0.0, 0.0, 0, 1, 20)
    parsed = parse_nif(_key_nif("BSLightingShaderPropertyFloatController", payload))

    fmt = parsed["format"]
    assert fmt["version"] == "20.2.0.7"
    assert fmt["userVersion"] == 12
    assert fmt["stream"] == 100
    assert fmt["blockCount"] == 4
    assert fmt["roots"] == [0]
    assert fmt["footerOk"] is True
    assert parsed["blockTypes"] == ["NiNode", "NiFloatInterpolator", "NiFloatData", "BSLightingShaderPropertyFloatController"]
    assert all(block["complete"] for block in parsed["parsed"])

    result = find_nif_blocks(parsed, block_type="controllers")
    assert result["matchedBlocks"] == 1
    block = result["blocks"][0]
    assert block["type"] == "BSLightingShaderPropertyFloatController"
    assert block["controlledVariable"] == "U Offset"
    assert block["target"] == {"index": 0, "type": "NiNode"}
    assert block["animation"]["interpolatorType"] == "NiFloatInterpolator"
    assert block["animation"]["interpolation"] == "LINEAR_KEY"
    assert block["animation"]["keys"] == [
        {"time": 0.0, "value": 0.0},
        {"time": 2.0, "value": -1.0},
    ]
    assert "poseValue" not in block["animation"]

    summary = summarize_nif(parsed)
    assert summary["format"]["blockCount"] == 4
    assert "headerLine" not in summary["format"]
    assert summary["controllers"][0]["controlledVariable"] == "U Offset"
    assert summary["controllers"][0]["animation"]["keyValues"] == [0.0, -1.0]
    assert summary["incompleteBlocks"] == 0


def test_parse_nif_texture_transform_controller() -> None:
    payload = struct.pack("<iHffffiiBII", -1, 0, 1.0, 0.0, 0.0, 0.0, 0, 1, 1, 6, 0)
    parsed = parse_nif(_key_nif("NiTextureTransformController", payload))

    block = find_nif_blocks(parsed, block_type="NiTextureTransformController")["blocks"][0]
    assert block["shaderMap"] is True
    assert block["textureSlot"] == "NORMAL_MAP"
    assert block["operation"] == "TT_TRANSLATE_U"
    assert block["animation"]["keys"][1] == {"time": 2.0, "value": -1.0}


def test_nif_query_reports_unparsed_and_missing_types() -> None:
    node = struct.pack("<iIi", -1, 0, -1)
    data = _make_sse_nif(["BSTriShape"], [node], [0], ["SomeName"])
    parsed = parse_nif(data)

    unparsed = find_nif_blocks(parsed, block_type="BSTriShape")
    assert unparsed["matchedBlocks"] == 0
    assert unparsed["typeInFile"] == 1
    assert unparsed["indices"] == [0]
    assert "not decoded" in unparsed["hint"]

    missing = find_nif_blocks(parsed, block_type="NoSuchBlock")
    assert missing["typeInFile"] == 0
    assert "No block" in missing["hint"]


def test_parse_nif_rejects_non_nif_data() -> None:
    with pytest.raises(NifError):
        parse_nif(b"this is not a nif file at all")
    with pytest.raises(NifError):
        parse_nif(b"Gamebryo File Format, Version 4.0.0.2\n" + b"\x00" * 40)


def test_engine_status_when_unconfigured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SKYRIM_OBJECT_MCP_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    engine = Engine()
    try:
        status = engine.status()
        assert status["ok"] is True
        assert status["configured"] is False
        assert "skyrim_configure" in status["hint"]
        with pytest.raises(EngineError):
            engine.configure(game_dir=str(tmp_path / "missing"))
    finally:
        engine.shutdown()


def test_engine_configure_persists_paths_without_indexing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_OBJECT_MCP_HOME", str(home))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    game_dir = tmp_path / "Skyrim Special Edition"
    _touch(game_dir / "Data", "Skyrim.esm")

    engine = Engine()
    monkeypatch.setattr(engine, "_begin_index", lambda full=False: False)
    try:
        result = engine.configure(game_dir=str(game_dir), wait_seconds=0)
        assert result["ok"] is True
        assert result["configured"] is True
        assert Path(result["dataDir"]) == (game_dir / "Data").resolve()
        saved = config_mod.Config.load()
        assert saved.data_dir == str((game_dir / "Data").resolve())
        assert saved.game_dir == str(game_dir.resolve())
        assert (home / "config.json").is_file()
    finally:
        engine.shutdown()

    reloaded = Engine()
    try:
        assert reloaded.cfg.data_dir == str((game_dir / "Data").resolve())
        assert reloaded.status()["configured"] is True
    finally:
        reloaded.shutdown()
