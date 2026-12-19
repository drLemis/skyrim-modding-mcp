"""Fast unit tests that do not need a Skyrim install."""

from __future__ import annotations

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
