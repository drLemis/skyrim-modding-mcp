"""Fast unit tests that do not need a Skyrim install."""

from __future__ import annotations

import struct
from pathlib import Path

import bethkit as bk
import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp.engine import (
    Engine,
    EngineError,
    _collect_formid_paths,
    _collect_nested_matches,
    fields_to_json,
)
from skyrim_modding_mcp.references import scan_plugin_references
from skyrim_modding_mcp.ids import (
    hex24,
    hex32,
    normalize_asset_path,
    origin_of_raw,
    parse_form_id,
    plugin_key,
    safe_relative_parts,
)
from skyrim_modding_mcp.loadorder import build_load_order
from skyrim_modding_mcp.pex import PexError, parse_pex
from skyrim_modding_mcp.nif import NifError, parse_nif
from skyrim_modding_mcp.nif import find_blocks as find_nif_blocks
from skyrim_modding_mcp.nif import summarize as summarize_nif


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


def _pex_str(text: str) -> bytes:
    raw = text.encode("utf-8") + b"\x00"
    return struct.pack(">H", len(raw)) + raw


def _pex_value(kind: int, value: object = None) -> bytes:
    out = bytes([kind])
    if kind in (1, 2):
        out += struct.pack(">H", int(value))
    elif kind == 3:
        out += struct.pack(">i", int(value))
    elif kind == 4:
        out += struct.pack(">f", float(value))
    elif kind == 5:
        out += bytes([1 if value else 0])
    return out


def _make_sse_pex() -> bytes:
    strings = [
        "MyScript",        # 0
        "Quest",           # 1
        "My doc",          # 2
        "",                # 3
        "counter",         # 4
        "Int",             # 5
        "SomeProp",        # 6
        "Float",           # 7
        "::SomeProp_var",  # 8
        "OnInit",          # 9
        "None",            # 10
        "Function doc",    # 11
        "Game",            # 12
        "GetPlayer",       # 13
        "form",            # 14
        "SetValue",        # 15
        "val",             # 16
    ]
    idx = {name: number for number, name in enumerate(strings)}

    def w_idx(name: str) -> bytes:
        return struct.pack(">H", idx[name])

    def ident(name: str) -> bytes:
        return _pex_value(1, idx[name])

    def function_body() -> bytes:
        # callstatic Game.GetPlayer(null) with zero extra args; the variadic
        # count is a typed integer 0.
        calls = (
            b"\x19"
            + ident("Game")
            + ident("GetPlayer")
            + _pex_value(0)
            + _pex_value(3, 0)
            # callmethod SetValue(form, form, val) with one extra arg
            + b"\x17"
            + ident("SetValue")
            + ident("form")
            + ident("form")
            + _pex_value(3, 1)
            + ident("val")
            # return null
            + b"\x1A"
            + _pex_value(0)
        )
        out = w_idx("None") + w_idx("Function doc") + struct.pack(">IB", 0, 0)
        out += struct.pack(">H", 0)  # params
        out += struct.pack(">H", 0)  # locals
        out += struct.pack(">H", 3) + calls
        return out

    payload = w_idx("Quest") + w_idx("My doc") + struct.pack(">I", 0) + w_idx("")
    payload += struct.pack(">H", 1)  # variables
    payload += w_idx("counter") + w_idx("Int") + struct.pack(">I", 0) + _pex_value(3, 5)
    payload += struct.pack(">H", 1)  # properties
    payload += w_idx("SomeProp") + w_idx("Float") + w_idx("") + struct.pack(">IB", 0, 4) + w_idx("::SomeProp_var")
    payload += struct.pack(">H", 1)  # states
    payload += w_idx("") + struct.pack(">H", 1) + w_idx("OnInit") + function_body()

    out = struct.pack(">IBBHQ", 0xFA57C0DE, 3, 2, 1, 1786808882)
    out += _pex_str("MyScript.psc") + _pex_str("tester") + _pex_str("machine")
    out += struct.pack(">H", len(strings)) + b"".join(_pex_str(text) for text in strings)
    out += bytes([0])  # no debug info
    out += struct.pack(">H", 0)  # user flag count
    out += struct.pack(">H", 1)  # object count
    out += w_idx("MyScript") + struct.pack(">I", len(payload) + 4) + payload
    return out


def test_parse_pex_reads_metadata_and_calls() -> None:
    parsed = parse_pex(_make_sse_pex())
    fmt = parsed["format"]
    assert fmt["major"] == 3 and fmt["minor"] == 2 and fmt["gameId"] == 1
    assert fmt["sourceFile"] == "MyScript.psc"
    assert fmt["compiledAt"] == 1786808882
    assert fmt["hasDebug"] is False
    assert len(parsed["objects"]) == 1
    obj = parsed["objects"][0]
    assert obj["name"] == "MyScript"
    assert obj["parent"] == "Quest"
    assert obj["doc"] == "My doc"
    assert obj["variables"] == [{"name": "counter", "type": "Int", "default": 5}]
    assert obj["properties"] == [
        {"name": "SomeProp", "type": "Float", "flags": 4, "autoVar": "::SomeProp_var"}
    ]
    assert len(obj["functions"]) == 1
    fn = obj["functions"][0]
    assert fn["name"] == "OnInit" and fn["state"] == ""
    assert fn["returnType"] == "None"
    assert fn["doc"] == "Function doc"
    assert fn["flags"] == 0
    assert fn["instructionCount"] == 3
    assert fn["calls"] == ["Game.GetPlayer", "SetValue"]


def test_parse_pex_accepts_little_endian_object_size_variant() -> None:
    data = bytearray(_make_sse_pex())
    marker = b"\x00\x01\x00\x02"  # parent "Quest", doc "My doc"
    pos = data.rfind(marker)
    assert pos > 0
    size_off = pos - 4  # name index is the 2 bytes before the size field
    payload_len = len(data) - pos
    data[size_off : size_off + 4] = struct.pack("<I", payload_len)
    parsed = parse_pex(bytes(data))
    assert parsed["format"].get("nonstandardObjectSize") is True
    assert parsed["objects"][0]["parent"] == "Quest"


def test_parse_pex_rejects_invalid_data() -> None:
    with pytest.raises(PexError):
        parse_pex(b"not a pex file")
    with pytest.raises(PexError):
        parse_pex(struct.pack(">IBBHQ", 0xFA57C0DE, 9, 0, 1, 0) + b"\x00" * 32)


def test_collect_formid_paths_finds_typed_formids() -> None:
    target = 0x0010CC8E
    named = [
        bk.NamedField(name="Editor ID", value="Test"),
        bk.NamedField(
            name="Water",
            value=bk.TypedFormId(raw=target, allowed_sigs=(b"WATR",)),
        ),
        bk.NamedField(
            name="Conditions",
            value=[
                bk.NamedField(
                    name="Entry",
                    value=[
                        bk.NamedField(
                            name="Value",
                            value=bk.TypedFormId(raw=target, allowed_sigs=(b"WATR",)),
                        ),
                        bk.NamedField(
                            name="Other",
                            value=bk.TypedFormId(raw=0x00000014, allowed_sigs=(b"REFR",)),
                        ),
                    ],
                )
            ],
        ),
    ]
    hits = _collect_formid_paths(named, target)
    assert hits == ["Water", "Conditions / Entry / Value"]


def _make_plugin_with_reference(payload: bytes, form_id: int = 0x800) -> bytes:
    tes4 = struct.pack("<4sIIIHHHH", b"TES4", 0, 0, 0, 0, 0, 0, 0)
    record = struct.pack("<4sIIIHHHH", b"TEST", len(payload), 0, form_id, 0, 0, 0, 0) + payload
    group_size = 24 + len(record)
    group = b"GRUP" + struct.pack("<I", group_size) + b"TEST" + b"\x00" * 12
    return tes4 + group + record


def test_scan_plugin_references_finds_matching_record(tmp_path: Path) -> None:
    target = 0x0010CC8E
    payload = b"WNAM" + struct.pack("<H", 4) + struct.pack("<I", target)
    plugin_file = tmp_path / "Test.esp"
    plugin_file.write_bytes(_make_plugin_with_reference(payload, 0x805))

    hits, scanned, error = scan_plugin_references(plugin_file, struct.pack("<I", target))
    assert error is None
    assert scanned == 1
    assert hits == [{"rawFormId": 0x805, "signature": "TEST", "compressed": False}]

    filtered, _, _ = scan_plugin_references(plugin_file, struct.pack("<I", target), b"QUST")
    assert filtered == []
    misses, _, _ = scan_plugin_references(plugin_file, struct.pack("<I", 0x00000014))
    assert misses == []


def test_engine_status_when_unconfigured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(tmp_path / "home"))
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
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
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
