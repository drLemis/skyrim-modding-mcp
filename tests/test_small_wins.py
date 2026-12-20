"""Unit tests for small lookup wins: GMST search, suggestions, audit flag."""

from __future__ import annotations

import importlib.util
import struct
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp.engine import Engine, EngineError
from skyrim_modding_mcp.gamesetting import decode_gmst_value, gmst_type
from skyrim_modding_mcp.suggestions import closest_matches, closest_path_matches

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "audit_vanilla.py"


def _load_audit_module():
    import sys

    spec = importlib.util.spec_from_file_location("audit_vanilla", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["audit_vanilla"] = module
    spec.loader.exec_module(module)
    return module


audit_vanilla = _load_audit_module()


def _subrecord(signature: bytes, payload: bytes) -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


def _record_bytes(signature: bytes, payload: bytes, form_id: int) -> bytes:
    return (
        struct.pack("<4sIIIHHHH", signature, len(payload), 0, form_id, 0, 0, 0, 0)
        + payload
    )


def _gmst_record(editor_id: str, data: bytes, form_id: int) -> bytes:
    payload = _subrecord(b"EDID", editor_id.encode("utf-8") + b"\x00")
    payload += _subrecord(b"DATA", data)
    return _record_bytes(b"GMST", payload, form_id)


def _make_gmst_plugin(records: list[bytes]) -> bytes:
    blob = b"".join(records)
    tes4 = struct.pack("<4sIIIHHHH", b"TES4", 0, 0, 0, 0, 0, 0, 0)
    group = b"GRUP" + struct.pack("<I", 24 + len(blob)) + b"GMST" + b"\x00" * 12
    return tes4 + group + blob


@pytest.fixture
def engine_with_gmst(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    game_dir = tmp_path / "Skyrim Special Edition"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    records = [
        _gmst_record("fJumpHeightMin", struct.pack("<f", 76.0), 0x800),
        _gmst_record("iMaxLevel", struct.pack("<i", 81), 0x801),
        _gmst_record("sGreeting", b"Hello\x00", 0x802),
        _gmst_record("bEnabled", struct.pack("<I", 1), 0x803),
        _gmst_record("fJumpFallHeightMin", struct.pack("<f", 200.0), 0x804),
        _gmst_record("fJumpSwimmingMult", struct.pack("<f", 1.0), 0x805),
        _gmst_record("fJumpHeightMax", struct.pack("<f", 500.0), 0x806),
        _gmst_record("fJumpFallVelocityMin", struct.pack("<f", 400.0), 0x807),
        _gmst_record("fJumpFallHeightExponent", struct.pack("<f", 1.5), 0x808),
    ]
    (data_dir / "Skyrim.esm").write_bytes(_make_gmst_plugin(records))
    engine = Engine()
    try:
        result = engine.configure(game_dir=str(game_dir), wait_seconds=10)
        assert result["index_ready"] is True
        yield engine
    finally:
        engine.shutdown()


def test_closest_matches_finds_typo_and_caps_at_five() -> None:
    candidates = [
        "fJumpHeightMin",
        "fJumpHeightMax",
        "fJumpFallHeightMin",
        "fJumpSwimmingMult",
        "fJumpFallVelocityMin",
        "fJumpFallHeightExponent",
        "fJumpFallHeightExponentNPC",
    ]
    matches = closest_matches("fJumpHieghtMin", candidates)
    assert matches[0] == "fJumpHeightMin"
    assert len(matches) <= 5

    many = [f"thing{index}" for index in range(20)]
    assert len(closest_matches("thing", many, limit=5)) == 5
    assert closest_matches("", candidates) == []
    assert closest_matches("Skyrim.ESM", ["Skyrim.esm", "Update.esm"])[0] == "Skyrim.esm"


def test_closest_path_matches_compares_basenames() -> None:
    paths = [
        "meshes/effects/fxfoo.nif",
        "meshes/effects/foo.nif",
        "textures/effects/foo.dds",
        "meshes/architecture/bar.nif",
    ]
    matches = closest_path_matches("meshes/effects/fo.nif", paths, limit=5)
    assert matches[0] == "meshes/effects/foo.nif"
    assert len(matches) <= 5
    assert closest_path_matches("", paths) == []


def test_gmst_decode_types() -> None:
    assert gmst_type("fJumpHeightMin") == "float"
    assert gmst_type("iMaxLevel") == "int"
    assert gmst_type("sGreeting") == "string"
    assert gmst_type("bEnabled") == "bool"
    assert decode_gmst_value("fJumpHeightMin", struct.pack("<f", 76.0)) == 76.0
    assert decode_gmst_value("iMaxLevel", struct.pack("<i", -5)) == -5
    assert decode_gmst_value("bEnabled", struct.pack("<I", 1)) is True
    assert decode_gmst_value("bEnabled", struct.pack("<I", 0)) is False
    assert decode_gmst_value("sGreeting", b"Hello\x00") == "Hello"


def test_gamesetting_searches_editor_ids_and_values(engine_with_gmst: Engine) -> None:
    by_editor = engine_with_gmst.gamesetting("Jump", limit=5)
    assert by_editor["ok"] is True
    assert by_editor["count"] == len(by_editor["results"]) == 5
    assert by_editor["totalMatched"] >= 5
    assert by_editor["truncated"] is True
    first = by_editor["results"][0]
    assert set(("editorId", "type", "value", "plugin")).issubset(first)

    float_hit = engine_with_gmst.gamesetting("fJumpHeightMin")["results"][0]
    assert float_hit["editorId"] == "fJumpHeightMin"
    assert float_hit["type"] == "float"
    assert float_hit["value"] == 76.0
    assert float_hit["plugin"] == "Skyrim.esm"

    value_hit = engine_with_gmst.gamesetting("76")["results"]
    assert any(item["editorId"] == "fJumpHeightMin" for item in value_hit)

    string_hit = engine_with_gmst.gamesetting("Hello")["results"]
    assert string_hit == [
        {
            "refId": "0x00000802",
            "objectId": "0x000802",
            "signature": "GMST",
            "editorId": "sGreeting",
            "type": "string",
            "value": "Hello",
            "plugin": "Skyrim.esm",
        }
    ]

    int_hit = engine_with_gmst.gamesetting("81")["results"][0]
    assert int_hit["editorId"] == "iMaxLevel"
    assert int_hit["type"] == "int"
    assert int_hit["value"] == 81

    bool_hit = engine_with_gmst.gamesetting("true")["results"][0]
    assert bool_hit["editorId"] == "bEnabled"
    assert bool_hit["type"] == "bool"
    assert bool_hit["value"] is True


def test_gamesetting_filters_and_suggestions(engine_with_gmst: Engine) -> None:
    filtered = engine_with_gmst.gamesetting("Jump", value_type="float", limit=2)
    assert filtered["count"] == 2
    assert filtered["totalMatched"] >= 5
    assert all(item["type"] == "float" for item in filtered["results"])

    no_int = engine_with_gmst.gamesetting("Jump", value_type="int")
    assert no_int["count"] == 0
    assert no_int["results"] == []

    plugin_filtered = engine_with_gmst.gamesetting("Jump", plugin="Skyrim.esm")
    assert plugin_filtered["count"] > 0
    assert all(item["plugin"] == "Skyrim.esm" for item in plugin_filtered["results"])

    with pytest.raises(EngineError) as excinfo:
        engine_with_gmst.gamesetting("Jump", plugin="Skyrm.esm")
    assert excinfo.value.suggestions[0] == "Skyrim.esm"
    assert len(excinfo.value.suggestions) <= 5

    miss = engine_with_gmst.gamesetting("fJumpHieghtMin")
    assert miss["ok"] is True
    assert miss["count"] == 0
    assert miss["results"] == []
    assert miss["suggestions"][0] == "fJumpHeightMin"
    assert len(miss["suggestions"]) <= 5


def test_lookup_suggestions_on_miss_and_stable_success_shape(
    engine_with_gmst: Engine,
) -> None:
    hit = engine_with_gmst.resolve("fJumpHeightMin")
    assert hit["ok"] is True
    assert "suggestions" not in hit

    with pytest.raises(EngineError) as excinfo:
        engine_with_gmst.resolve("fJumpHieghtMin")
    assert excinfo.value.suggestions[0] == "fJumpHeightMin"
    assert len(excinfo.value.suggestions) <= 5


def test_audit_option_parser() -> None:
    default = audit_vanilla.parse_args([])
    assert default.path is None
    assert default.as_json is False
    assert default.deep_geometry is False

    deep = audit_vanilla.parse_args(["--deep-geometry"])
    assert deep.deep_geometry is True
    assert deep.as_json is False

    both = audit_vanilla.parse_args(["C:/Skyrim/Data", "--json", "--deep-geometry"])
    assert both.path == "C:/Skyrim/Data"
    assert both.as_json is True
    assert both.deep_geometry is True


def _sized(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def _make_sse_nif(
    type_names: list[str],
    payloads: list[bytes],
    type_indices: list[int],
    strings: list[str],
) -> bytes:
    out = b"Gamebryo File Format, Version 20.2.0.7\n"
    out += struct.pack("<IBI", 0x14020007, 1, 12)
    out += struct.pack("<I", len(payloads))
    out += struct.pack("<I", 100)
    out += b"\x01\x00" * 3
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
    out += struct.pack("<I", 1)
    out += struct.pack("<i", 0)
    return out


def _make_bstri_shape_nif() -> bytes:
    positions = [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (0.0, 3.0, 4.0)]
    vertices = b"".join(struct.pack("<4f", x, y, z, 0.0) for x, y, z in positions)
    data = vertices + struct.pack("<3H", 0, 1, 2)
    desc = (0x001 << 44) | 4
    payload = struct.pack("<iIi", 0, 0, -1)
    payload += struct.pack("<I", 0xE)
    payload += struct.pack("<3f", 0.0, 0.0, 0.0)
    payload += struct.pack("<9f", 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
    payload += struct.pack("<f", 1.0)
    payload += struct.pack("<i", -1)
    payload += struct.pack("<4f", 0.0, 0.0, 0.0, 10.0)
    payload += struct.pack("<iii", -1, -1, -1)
    payload += struct.pack("<QHHI", desc, 1, 3, len(data))
    payload += data + struct.pack("<I", 0)
    return _make_sse_nif(["BSTriShape"], [payload], [0], ["TestShape"])


def test_audit_deep_geometry_reports_coverage(tmp_path: Path) -> None:
    data_dir = tmp_path / "Data"
    data_dir.mkdir()
    (data_dir / "mesh.nif").write_bytes(_make_bstri_shape_nif())

    default = audit_vanilla.run_audit(data_dir)
    assert default["ok"] is True
    assert "geometry" not in default

    deep = audit_vanilla.run_audit(data_dir, deep_geometry=True)
    assert deep["ok"] is True
    geometry = deep["geometry"]
    assert geometry["deep"] is True
    assert geometry["filesWithGeometry"] == 1
    assert geometry["shapes"] == 1
    assert geometry["shapesWithBounds"] == 1
    assert geometry["shapesWithVertices"] == 1
    assert geometry["shapesWithTriangles"] == 1
    assert geometry["vertices"] == 3
    assert geometry["triangles"] == 1
    assert geometry["shapesByType"] == {"BSTriShape": 1}
