"""Fast unit tests that do not need a Skyrim install."""

from __future__ import annotations

import json
import os
import struct
import time
import zlib
from pathlib import Path

import bethkit as bk
import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import engine as engine_mod
from skyrim_modding_mcp.engine import (
    Engine,
    EngineError,
    _collect_formid_paths,
    _collect_nested_matches,
    _model_asset_path,
    _raw_subrecords_from_record,
    _subrecord_preview,
    fields_to_json,
)
from skyrim_modding_mcp.references import (
    BOUNDS_VERSION,
    bounds_file_path,
    ensure_bounds,
    read_bounds,
    scan_plugin_references,
)
from skyrim_modding_mcp.ids import (
    hex24,
    hex32,
    normalize_asset_path,
    origin_of_raw,
    parse_form_id,
    plugin_key,
    safe_relative_parts,
)
from skyrim_modding_mcp.loadorder import auto_mode_warnings, build_load_order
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
    data = _make_sse_nif(["NiNode"], [node], [0], ["SomeName"])
    parsed = parse_nif(data)

    unparsed = find_nif_blocks(parsed, block_type="NiNode")
    assert unparsed["matchedBlocks"] == 0
    assert unparsed["typeInFile"] == 1
    assert unparsed["indices"] == [0]
    assert "not decoded" in unparsed["hint"]

    missing = find_nif_blocks(parsed, block_type="NoSuchBlock")
    assert missing["typeInFile"] == 0
    assert "No block" in missing["hint"]


def _shape_header(
    name_index: int,
    vertex_desc: int,
    triangle_count: int,
    vertex_count: int,
    data_size: int,
    shader: int = -1,
    scale: float = 1.0,
) -> bytes:
    out = struct.pack("<iIi", name_index, 0, -1)  # name, no extra data, no controller
    out += struct.pack("<I", 0xE)
    out += struct.pack("<3f", 0.0, 0.0, 0.0)
    out += struct.pack("<9f", 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
    out += struct.pack("<f", scale)
    out += struct.pack("<i", -1)  # collision
    out += struct.pack("<4f", 0.0, 0.0, 0.0, 10.0)  # bounding sphere
    out += struct.pack("<iii", -1, shader, -1)  # skin, shader, alpha
    out += struct.pack("<QHHI", vertex_desc, triangle_count, vertex_count, data_size)
    return out


def _make_bstri_shape_nif() -> bytes:
    positions = [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (0.0, 3.0, 4.0)]
    triangles = [(0, 1, 2)]
    vertices = b"".join(struct.pack("<4f", x, y, z, 0.0) for x, y, z in positions)
    tri_bytes = b"".join(struct.pack("<3H", *tri) for tri in triangles)
    data = vertices + tri_bytes
    desc = (0x001 << 44) | 4  # vertex attribute only, stride = 16 bytes
    payload = _shape_header(0, desc, len(triangles), len(positions), len(data))
    payload += data + struct.pack("<I", 0)  # zero particle data size
    return _make_sse_nif(["BSTriShape"], [payload], [0], ["TestShape"])


def _make_dynamic_shape_nif() -> bytes:
    positions = [(1.0, 2.0, 3.0), (3.0, 6.0, 9.0)]
    desc = (0x45A << 44) | 6  # UVs, normals, tangents, skinned, full precision
    payload = _shape_header(0, desc, 0, len(positions), 0)
    payload += struct.pack("<I", 0)  # particle data size
    payload += struct.pack("<I", len(positions) * 16)
    payload += b"".join(struct.pack("<4f", x, y, z, 1.0) for x, y, z in positions)
    return _make_sse_nif(["BSDynamicTriShape"], [payload], [0], ["FaceShape"])


def test_parse_nif_bstri_shape_geometry_summary() -> None:
    quick = parse_nif(_make_bstri_shape_nif())
    assert "bounds" not in quick["parsed"][0]["data"]
    parsed = parse_nif(_make_bstri_shape_nif(), include_bounds=True)
    shapes = [block for block in parsed["parsed"] if block["type"] == "BSTriShape"]
    assert len(shapes) == 1 and shapes[0]["complete"] is True
    data = shapes[0]["data"]
    assert data["name"] == "TestShape"
    assert data["vertexCount"] == 3
    assert data["triangleCount"] == 1
    assert data["vertexSize"] == 16
    assert data["vertexAttributes"] == ["Vertex"]
    assert data["bounds"] == {
        "min": [0.0, 0.0, 0.0],
        "max": [2.0, 3.0, 4.0],
        "size": [2.0, 3.0, 4.0],
    }
    assert "positions" not in data
    assert "triangles" not in data

    summary = summarize_nif(parsed)
    item = summary["geometry"][0]
    assert item["name"] == "TestShape"
    assert item["vertexCount"] == 3
    assert item["triangleCount"] == 1
    assert item["bounds"]["size"] == [2.0, 3.0, 4.0]

    geometry = find_nif_blocks(parsed, block_type="geometry")
    assert geometry["matchedBlocks"] == 1
    assert geometry["blocks"][0]["index"] == 0


def test_parse_nif_bstri_shape_geometry_arrays() -> None:
    parsed = parse_nif(
        _make_bstri_shape_nif(),
        geometry_fields={"positions", "triangles", "uvs"},
        include_bounds=True,
    )
    data = parsed["parsed"][0]["data"]
    assert data["positions"] == [[0.0, 0.0, 0.0], [2.0, 0.0, 0.0], [0.0, 3.0, 4.0]]
    assert data["triangles"] == [[0, 1, 2]]
    assert "uvs" not in data  # the synthetic vertex layout has no UV attribute


def test_parse_nif_dynamic_tri_shape_bounds_from_dynamic_vertices() -> None:
    quick = parse_nif(_make_dynamic_shape_nif())
    assert "bounds" not in quick["parsed"][0]["data"]
    parsed = parse_nif(_make_dynamic_shape_nif(), include_bounds=True)
    block = parsed["parsed"][0]
    assert block["type"] == "BSDynamicTriShape"
    assert block["complete"] is True
    data = block["data"]
    assert data["dataSize"] == 0
    assert data["dynamicDataSize"] == 32
    assert data["dynamicVertexCount"] == 2
    assert data["bounds"] == {
        "min": [1.0, 2.0, 3.0],
        "max": [3.0, 6.0, 9.0],
        "size": [2.0, 4.0, 6.0],
    }
    raw = parse_nif(_make_dynamic_shape_nif(), geometry_fields={"positions"})
    assert raw["parsed"][0]["data"]["positions"] == [[1.0, 2.0, 3.0], [3.0, 6.0, 9.0]]


def _make_legacy_tri_shape_nif() -> bytes:
    positions = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 2.0, 0.0)]
    shape = struct.pack("<iIi", 0, 0, -1)  # name, extra data count, controller
    shape += struct.pack("<I", 0xE)
    shape += struct.pack("<3f", 0.0, 0.0, 0.0)
    shape += struct.pack("<9f", 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
    shape += struct.pack("<f", 1.0) + struct.pack("<i", -1)
    shape += struct.pack("<ii", 1, -1)  # data ref 1, skin -1
    shape += struct.pack("<I", 0)  # zero materials
    shape += struct.pack("<i", 0) + bytes([0])  # active material, needs update
    shape += struct.pack("<ii", -1, -1)  # shader, alpha

    data = struct.pack("<IHBB", 0, 3, 0, 0) + bytes([1])
    data += b"".join(struct.pack("<3f", *position) for position in positions)
    data += struct.pack("<HI", 0x1, 0)  # BS data flags (UV), material CRC
    data += bytes([0])  # no normals
    data += struct.pack("<4f", 0.5, 1.0, 0.0, 2.0)  # bounding sphere
    data += bytes([0])  # no colors
    data += b"".join(struct.pack("<2f", 0.0, 1.0) for _ in positions)  # UVs
    data += struct.pack("<HiHIB", 0, -1, 1, 3, 1)  # consistency, extra, tris, points, has tris
    data += struct.pack("<3H", 0, 1, 2)
    data += struct.pack("<H", 0)  # match groups
    return _make_sse_nif(
        ["NiTriShape", "NiTriShapeData"], [shape, data], [0, 1], ["LegacyShape"]
    )


def test_parse_nif_legacy_ni_tri_shape_geometry() -> None:
    parsed = parse_nif(_make_legacy_tri_shape_nif(), include_bounds=True)
    shape_block = parsed["parsed"][0]
    data_block = parsed["parsed"][1]
    assert shape_block["type"] == "NiTriShape" and shape_block["complete"] is True
    assert data_block["type"] == "NiTriShapeData" and data_block["complete"] is True
    assert data_block["data"]["vertexCount"] == 3
    assert data_block["data"]["triangleCount"] == 1
    assert data_block["data"]["vertexAttributes"] == ["Vertex", "UVs"]

    geometry = find_nif_blocks(parsed, block_type="geometry")
    assert geometry["matchedBlocks"] == 1
    view = geometry["blocks"][0]
    assert view["name"] == "LegacyShape"
    assert view["geometryData"] == {"index": 1, "type": "NiTriShapeData"}
    assert view["bounds"] == {
        "min": [0.0, 0.0, 0.0],
        "max": [1.0, 2.0, 0.0],
        "size": [1.0, 2.0, 0.0],
    }

    raw = parse_nif(
        _make_legacy_tri_shape_nif(),
        geometry_fields={"positions", "uvs", "triangles"},
        include_bounds=True,
    )
    view = find_nif_blocks(raw, block_type="NiTriShape")["blocks"][0]
    assert view["positions"] == [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 2.0, 0.0]]
    assert view["uvs"][0] == [0.0, 1.0]
    assert view["triangles"] == [[0, 1, 2]]


def test_parse_nif_geometry_rejects_bad_triangle_index() -> None:
    vertices = b"".join(
        struct.pack("<4f", float(i), 0.0, 0.0, 0.0) for i in range(3)
    )
    triangles = struct.pack("<3H", 0, 1, 5)
    data = vertices + triangles
    desc = (0x001 << 44) | 4
    payload = _shape_header(0, desc, 1, 3, len(data))
    payload += data + struct.pack("<I", 0)
    nif = _make_sse_nif(["BSTriShape"], [payload], [0], ["BadShape"])
    parsed = parse_nif(nif, include_bounds=True)
    block = parsed["parsed"][0]
    assert block["complete"] is False
    assert "triangle index" in block["error"]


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


def test_load_order_modes_plugins_txt_loadorder_and_auto(tmp_path: Path) -> None:
    data = tmp_path / "Data"
    for name in ("Skyrim.esm", "Update.esm", "ModA.esp", "Light.esl"):
        _touch(data, name)
    lists = tmp_path / "lists"
    lists.mkdir()
    plugins = lists / "plugins.txt"
    plugins.write_text("*ModA.esp\n*Light.esl\n", encoding="utf-8")
    loadorder = lists / "loadorder.txt"
    loadorder.write_text("Skyrim.esm\nUpdate.esm\nLight.esl\nModA.esp\n", encoding="utf-8")

    auto_entries, auto_info = build_load_order(data, plugins, loadorder)
    assert [entry.name for entry in auto_entries] == [
        "skyrim.esm",
        "update.esm",
        "light.esl",
        "moda.esp",
    ]
    assert auto_info["source"] == "loadorder.txt"
    assert auto_info["mode"] == "auto"

    txt_entries, txt_info = build_load_order(data, plugins, loadorder, mode="plugins_txt")
    assert [entry.name for entry in txt_entries] == [
        "skyrim.esm",
        "update.esm",
        "moda.esp",
        "light.esl",
    ]
    assert txt_info["source"] == "plugins.txt"
    assert txt_info["mode"] == "plugins_txt"

    order_entries, order_info = build_load_order(data, plugins, loadorder, mode="loadorder")
    assert [entry.name for entry in order_entries] == [
        "skyrim.esm",
        "update.esm",
        "light.esl",
        "moda.esp",
    ]
    assert order_info["source"] == "loadorder.txt"
    assert order_info["mode"] == "loadorder"
    assert "note" not in order_info


def test_load_order_loadorder_mode_falls_back_with_note(tmp_path: Path) -> None:
    data = tmp_path / "Data"
    for name in ("Skyrim.esm", "ModA.esp", "Light.esl"):
        _touch(data, name)
    plugins = tmp_path / "plugins.txt"
    plugins.write_text("*Light.esl\n", encoding="utf-8")

    entries, info = build_load_order(data, plugins, None, mode="loadorder")

    assert [entry.name for entry in entries] == ["skyrim.esm", "light.esl"]
    assert info["source"] == "plugins.txt"
    assert info["mode"] == "loadorder"
    assert "note" in info
    assert "loadorder.txt" in info["note"]


def test_load_order_rejects_invalid_mode(tmp_path: Path) -> None:
    data = tmp_path / "Data"
    for name in ("Skyrim.esm", "ModA.esp", "Light.esl"):
        _touch(data, name)

    with pytest.raises(ValueError):
        build_load_order(data, None, None, mode="bogus")


def test_auto_mode_warnings_lists_unstarred_non_esm_entries(tmp_path: Path) -> None:
    plugins = tmp_path / "plugins.txt"
    plugins.write_text("*ModA.esp\n", encoding="utf-8")
    loadorder = tmp_path / "loadorder.txt"
    loadorder.write_text(
        "Skyrim.esm\nUpdate.esm\nccTest.esl\nModA.esp\nDev.esp\n", encoding="utf-8"
    )

    warnings = auto_mode_warnings(plugins, loadorder)

    assert len(warnings) == 1
    assert "ccTest.esl" in warnings[0]
    assert "Dev.esp" in warnings[0]
    assert "Skyrim.esm" not in warnings[0]
    assert "load_order_mode" in warnings[0]
    assert auto_mode_warnings(plugins, None) == []


def test_config_load_order_mode_default_and_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(tmp_path))
    (tmp_path / "config.json").write_text(
        json.dumps({"version": 1, "data_dir": None}), encoding="utf-8"
    )

    old = config_mod.Config.load()
    assert old.load_order_mode == "auto"

    old.load_order_mode = "plugins_txt"
    old.save()
    assert config_mod.Config.load().load_order_mode == "plugins_txt"


def test_engine_configure_load_order_mode_persists_and_rejects_bad_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    game_dir = tmp_path / "Skyrim Special Edition"
    _touch(game_dir / "Data", "Skyrim.esm")

    engine = Engine()
    monkeypatch.setattr(engine, "_begin_index", lambda full=False: False)
    try:
        result = engine.configure(
            game_dir=str(game_dir), load_order_mode="plugins_txt", wait_seconds=0
        )
        assert result["loadOrderMode"] == "plugins_txt"
        assert result["loadOrder"]["mode"] == "plugins_txt"
        assert config_mod.Config.load().load_order_mode == "plugins_txt"

        stamp_before = engine._compute_stamp()
        engine.cfg.load_order_mode = "loadorder"
        assert engine._compute_stamp() != stamp_before

        with pytest.raises(EngineError):
            engine.configure(load_order_mode="bogus", wait_seconds=0)
        assert config_mod.Config.load().load_order_mode == "plugins_txt"
    finally:
        engine.shutdown()


def test_subrecord_preview_compact_rules() -> None:
    assert _subrecord_preview(b"") == {}
    assert _subrecord_preview(b"\x05") == {"u8": 5}
    assert _subrecord_preview(b"\x34\x12") == {"u16": 0x1234}
    assert _subrecord_preview(b"\x78\x56\x34\x12") == {"u32": 0x12345678}
    assert _subrecord_preview(b"DA09\x00") == {"text": "DA09"}
    assert _subrecord_preview(b"hello") == {"text": "hello"}

    long_raw = bytes(range(40))
    assert _subrecord_preview(long_raw) == {"hex": long_raw[:32].hex() + "..."}
    long_text = b"A" * 300
    assert _subrecord_preview(long_text) == {"hex": long_text[:32].hex() + "..."}
    assert "hex" in _subrecord_preview(b"ab\x00cd")
    assert "hex" in _subrecord_preview(b"\xff\xfe\xfd")


def test_raw_subrecords_from_record_builds_previews() -> None:
    class FakeSubrecord:
        def __init__(self, signature: bytes, raw: bytes) -> None:
            self.signature = signature
            self.raw_bytes = raw

    class FakeRecord:
        def __init__(self, subrecords: list[FakeSubrecord]) -> None:
            self._subrecords = subrecords

        def subrecord_count(self) -> int:
            return len(self._subrecords)

        def subrecord_at(self, index: int) -> FakeSubrecord:
            return self._subrecords[index]

    record = FakeRecord(
        [
            FakeSubrecord(b"EDID", b"Test\x00"),
            FakeSubrecord(b"DATA", b"\x01\x00\x00\x00"),
            FakeSubrecord(b"VMAD", b"\x05\x00\x02\x00"),
        ]
    )

    result = _raw_subrecords_from_record(record)

    assert result == [
        {"signature": "EDID", "size": 5, "text": "Test"},
        {"signature": "DATA", "size": 4, "u32": 1},
        {"signature": "VMAD", "size": 4, "u32": 0x00020005},
    ]


def test_model_asset_path_adds_meshes_prefix() -> None:
    assert (
        _model_asset_path(r"Architecture\WhiteRun\WRTerrain\WRTreeCircleWater01.nif")
        == "meshes/architecture/whiterun/wrterrain/wrtreecirclewater01.nif"
    )
    assert _model_asset_path("meshes/Effects/Foo.NIF") == "meshes/effects/foo.nif"


def test_stamp_encoding_normalizes_tuples_and_lists() -> None:
    stamp = (
        "d:\\games\\data",
        "auto",
        (("a.esm", 10, 20), ("b.bsa", 3, 4)),
    )
    as_lists = [
        "d:\\games\\data",
        "auto",
        [["a.esm", 10, 20], ["b.bsa", 3, 4]],
    ]
    encoded = engine_mod._encode_stamp(stamp)
    assert encoded == engine_mod._encode_stamp(as_lists)
    assert encoded == '["d:\\\\games\\\\data","auto",[["a.esm",10,20],["b.bsa",3,4]]]'
    assert engine_mod._decode_stamp(encoded) == stamp
    assert engine_mod._decode_stamp("not json") is None
    assert engine_mod._decode_stamp('{"a": 1}') is None


def test_engine_warm_start_skips_reconcile_and_persists_stamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    game_dir = tmp_path / "Skyrim Special Edition"
    data = game_dir / "Data"
    _touch(data, "Skyrim.esm")

    calls: list[tuple[bool, list[str]]] = []
    fail = {"on": False}

    def fake_reconcile(conn, entries, data_dir, progress, full=False):
        calls.append((full, [entry.name for entry in entries]))
        if fail["on"]:
            raise RuntimeError("boom")

    monkeypatch.setattr(engine_mod, "reconcile_index", fake_reconcile)

    engine = Engine()
    try:
        result = engine.configure(game_dir=str(game_dir), wait_seconds=5)
        assert result["index_ready"] is True
        assert len(calls) == 1
        stamp = engine._compute_stamp()
        row = engine._db().conn.execute(
            "SELECT value FROM meta WHERE key = 'source_stamp'"
        ).fetchone()
        assert row is not None
        assert row["value"] == engine_mod._encode_stamp(stamp)
        assert engine._persisted_stamp() == stamp
    finally:
        engine.shutdown()

    calls.clear()
    warm = Engine()
    try:
        warm.start()
        assert calls == []
        assert warm._thread is None
        assert warm.progress.snapshot()["running"] is False
        assert warm._stamp == warm._compute_stamp()
        assert warm.status()["indexing"]["running"] is False

        # A new plugin file changes the stamp and starts one reconcile.
        _touch(data, "Update.esm")
        warm.start()
        thread = warm._thread
        assert thread is not None
        thread.join(5)
        assert len(calls) == 1
        new_stamp = warm._compute_stamp()
        assert warm._persisted_stamp() == new_stamp
        assert warm._stamp == new_stamp

        # A fatal reconcile failure keeps the old stamp and retries later.
        time.sleep(0.01)
        (data / "Update.esm").write_bytes(b"TES4changed")
        old_persisted = warm._persisted_stamp()
        assert old_persisted is not None
        fail["on"] = True
        warm.start()
        assert warm._thread is not None
        warm._thread.join(5)
        assert len(calls) == 2
        assert warm._persisted_stamp() == old_persisted
        assert warm._stamp is None
        assert any("boom" in item for item in warm.status()["indexing"]["errors"])

        fail["on"] = False
        warm.start()
        assert warm._thread is not None
        warm._thread.join(5)
        assert len(calls) == 3
        assert warm._persisted_stamp() == warm._compute_stamp()
        assert warm.status()["indexing"]["errors"] == []

        # configure still forces a reconcile when the mode changes.
        result = warm.configure(load_order_mode="plugins_txt", wait_seconds=5)
        assert result["index_ready"] is True
        assert len(calls) == 4
        assert warm._compute_stamp()[1] == "plugins_txt"
        assert warm._persisted_stamp() == warm._compute_stamp()
    finally:
        warm.shutdown()


def _record_bytes(
    signature: bytes, payload: bytes, form_id: int, flags: int = 0
) -> bytes:
    return (
        struct.pack("<4sIIIHHHH", signature, len(payload), flags, form_id, 0, 0, 0, 0)
        + payload
    )


def _make_plugin_records(records: list[bytes]) -> bytes:
    blob = b"".join(records)
    tes4 = struct.pack("<4sIIIHHHH", b"TES4", 0, 0, 0, 0, 0, 0, 0)
    group = b"GRUP" + struct.pack("<I", 24 + len(blob)) + b"TEST" + b"\x00" * 12
    return tes4 + group + blob


def _compressed_payload(logical: bytes) -> bytes:
    return struct.pack("<I", len(logical)) + zlib.compress(logical)


def test_bounds_scan_matches_walk_with_compressed_records(tmp_path: Path) -> None:
    target = 0x0010CC8E
    pattern = struct.pack("<I", target)
    hit_payload = b"WNAM" + struct.pack("<H", 4) + pattern
    duplicate_payload = b"DATA" + pattern + b"TAIL" + pattern
    records = [
        _record_bytes(b"TEST", hit_payload, 0x805),
        # The raw FormID in the record header matches the target, not the payload.
        _record_bytes(b"QUST", b"DATA\x00\x00\x00\x00", target),
        _record_bytes(b"REFR", _compressed_payload(duplicate_payload), 0x807, 0x00040000),
        _record_bytes(
            b"REFR",
            _compressed_payload(b"DATA" + struct.pack("<I", 0x14)),
            0x808,
            0x00040000,
        ),
        _record_bytes(b"TEST", duplicate_payload, 0x809),
        _record_bytes(b"STAT", b"DATA" + pattern, 0x80A),
    ]
    plugin_file = tmp_path / "Test.esp"
    plugin_file.write_bytes(_make_plugin_records(records))
    bounds_path = tmp_path / "bounds" / "test.esp.bounds"

    walk_hits, walk_records, walk_error = scan_plugin_references(plugin_file, pattern)
    fast_hits, fast_records, fast_error = scan_plugin_references(
        plugin_file, pattern, bounds_path=bounds_path
    )

    expected = [
        {"rawFormId": 0x805, "signature": "TEST", "compressed": False},
        {"rawFormId": 0x807, "signature": "REFR", "compressed": True},
        {"rawFormId": 0x809, "signature": "TEST", "compressed": False},
        {"rawFormId": 0x80A, "signature": "STAT", "compressed": False},
    ]
    sort_key = lambda hit: hit["rawFormId"]  # noqa: E731
    assert walk_error is None and fast_error is None
    assert walk_records == fast_records == 6
    assert sorted(walk_hits, key=sort_key) == expected
    assert sorted(fast_hits, key=sort_key) == expected
    assert bounds_path.is_file()

    for sig, expected_ids in (
        (b"REFR", [0x807]),
        (b"QUST", []),
        (b"TEST", [0x805, 0x809]),
    ):
        filtered_walk, _, _ = scan_plugin_references(plugin_file, pattern, sig)
        filtered_fast, _, _ = scan_plugin_references(
            plugin_file, pattern, sig, bounds_path=bounds_path
        )
        assert sorted(hit["rawFormId"] for hit in filtered_walk) == expected_ids
        assert sorted(hit["rawFormId"] for hit in filtered_fast) == expected_ids


def test_bounds_cache_validates_plugin_stamp_and_version(tmp_path: Path) -> None:
    target = 0x0010CC8E
    pattern = struct.pack("<I", target)
    other_target = 0x0010CC8F
    other_pattern = struct.pack("<I", other_target)
    payload = b"WNAM" + struct.pack("<H", 4) + pattern
    record = _record_bytes(b"TEST", payload, 0x805)
    plugin_file = tmp_path / "Test.esp"
    plugin_file.write_bytes(_make_plugin_records([record]))
    bounds_path = tmp_path / "bounds" / "test.bounds"

    bounds = ensure_bounds(plugin_file, bounds_path)
    assert bounds.count == 1
    assert int(bounds.offsets[0]) == 48
    assert int(bounds.data_starts[0]) == 72
    assert int(bounds.data_ends[0]) == 72 + len(payload)
    assert int(bounds.raw_form_ids[0]) == 0x805
    assert bounds.signature_at(0) == b"TEST"
    assert bounds.compressed == b"\x00"
    assert read_bounds(bounds_path, plugin_file) is not None

    # Corrupt or old-version cache files are ignored and rebuilt lazily.
    header_version_offset = 8
    raw = bytearray(bounds_path.read_bytes())
    struct.pack_into("<I", raw, header_version_offset, BOUNDS_VERSION + 99)
    bounds_path.write_bytes(bytes(raw))
    assert read_bounds(bounds_path, plugin_file) is None
    bounds_path.write_bytes(b"not a bounds cache")
    hits, _, error = scan_plugin_references(
        plugin_file, pattern, bounds_path=bounds_path
    )
    assert error is None
    assert [hit["rawFormId"] for hit in hits] == [0x805]
    assert read_bounds(bounds_path, plugin_file) is not None

    # Same-size content change with a new mtime invalidates the cache.
    plugin_file.write_bytes(
        _make_plugin_records([_record_bytes(b"TEST", b"WNAM" + struct.pack("<H", 4) + other_pattern, 0x805)])
    )
    st = plugin_file.stat()
    os.utime(plugin_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert read_bounds(bounds_path, plugin_file) is None
    hits, _, error = scan_plugin_references(
        plugin_file, other_pattern, bounds_path=bounds_path
    )
    assert error is None
    assert [hit["rawFormId"] for hit in hits] == [0x805]
    rebuilt = read_bounds(bounds_path, plugin_file)
    assert rebuilt is not None
    assert rebuilt.plugin_mtime_ns == plugin_file.stat().st_mtime_ns
    assert rebuilt.plugin_size == plugin_file.stat().st_size

    # A size change also invalidates the cache.
    plugin_file.write_bytes(
        _make_plugin_records(
            [record, _record_bytes(b"STAT", b"DATA" + other_pattern, 0x806)]
        )
    )
    assert read_bounds(bounds_path, plugin_file) is None
    rebuilt_hits, records, error = scan_plugin_references(
        plugin_file, other_pattern, bounds_path=bounds_path
    )
    assert error is None
    assert records == 2
    assert sorted(hit["rawFormId"] for hit in rebuilt_hits) == [0x806]


def test_bounds_scan_finds_pattern_crossing_search_chunk_boundary(tmp_path: Path) -> None:
    from skyrim_modding_mcp import references as references_mod

    target = 0x44332211
    pattern = struct.pack("<I", target)
    data_start = 24 + 24
    boundary = references_mod.SEARCH_CHUNK_BYTES
    offset_in_payload = boundary - data_start - 2
    payload = b"\x55" * offset_in_payload + pattern + b"\x55" * 64
    plugin_file = tmp_path / "Big.esp"
    plugin_file.write_bytes(
        _make_plugin_records([_record_bytes(b"TEST", payload, 0x805)])
    )
    bounds_path = tmp_path / "bounds" / "big.bounds"

    hits, records, error = scan_plugin_references(
        plugin_file, pattern, bounds_path=bounds_path
    )

    assert error is None
    assert records == 1
    assert hits == [{"rawFormId": 0x805, "signature": "TEST", "compressed": False}]


def test_bounds_cache_path_is_stable_per_plugin(tmp_path: Path) -> None:
    first = bounds_file_path(tmp_path, "Skyrim.esm")
    assert first == bounds_file_path(tmp_path, "skyrim.esm")
    assert first.suffix == ".bounds"
    assert first != bounds_file_path(tmp_path, "Update.esm")
    assert first.parent == tmp_path
