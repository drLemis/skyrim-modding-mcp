"""Unit tests for NIF scene graph decoding and world-space bounds."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp.engine import Engine
from skyrim_modding_mcp.nif import build_scene, parse_nif
from skyrim_modding_mcp.tool_modules import nif_scene as nif_scene_module


IDENTITY = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
ROTATE_Z_90 = (0.0, 1.0, 0.0, -1.0, 0.0, 0.0, 0.0, 0.0, 1.0)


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
    out += struct.pack("<I", len(roots))
    for root in roots:
        out += struct.pack("<i", root)
    return out


def _node_payload(
    name_index: int,
    children: tuple[int, ...] = (),
    translation: tuple[float, float, float] = (0.0, 0.0, 0.0),
    rotation: tuple[float, ...] = IDENTITY,
    scale: float = 1.0,
) -> bytes:
    out = struct.pack("<iIi", name_index, 0, -1)
    out += struct.pack("<I", 0xE)
    out += struct.pack("<3f", *translation)
    out += struct.pack("<9f", *rotation)
    out += struct.pack("<f", scale)
    out += struct.pack("<i", -1)
    out += struct.pack("<I", len(children))
    for child in children:
        out += struct.pack("<i", child)
    out += struct.pack("<I", 0)
    return out


def _shape_payload(
    name_index: int,
    vertices: list[tuple[float, float, float]],
    shader_index: int,
    translation: tuple[float, float, float] = (0.0, 0.0, 0.0),
    rotation: tuple[float, ...] = IDENTITY,
    scale: float = 1.0,
) -> bytes:
    vertex_bytes = b"".join(struct.pack("<4f", x, y, z, 0.0) for x, y, z in vertices)
    triangle_bytes = struct.pack("<3H", 0, 1, 2)
    data = vertex_bytes + triangle_bytes
    desc = (0x001 << 44) | 4
    out = struct.pack("<iIi", name_index, 0, -1)
    out += struct.pack("<I", 0xE)
    out += struct.pack("<3f", *translation)
    out += struct.pack("<9f", *rotation)
    out += struct.pack("<f", scale)
    out += struct.pack("<i", -1)
    out += struct.pack("<4f", 0.0, 0.0, 0.0, 10.0)
    out += struct.pack("<iii", -1, shader_index, -1)
    out += struct.pack("<QHHI", desc, 1, len(vertices), len(data))
    out += data
    out += struct.pack("<I", 0)
    return out


def _shader_payload(
    name_index: int,
    shader_flags1: int = 0,
    shader_flags2: int = 0,
) -> bytes:
    out = struct.pack("<I", 0)  # shader type Default
    out += struct.pack("<iIi", name_index, 0, -1)
    out += struct.pack("<II", shader_flags1, shader_flags2)
    out += struct.pack("<2f", 0.0, 0.0)
    out += struct.pack("<2f", 1.0, 1.0)
    out += struct.pack("<i", -1)
    out += struct.pack("<3f", 0.0, 0.0, 0.0)
    out += struct.pack("<f", 1.0)
    out += struct.pack("<I", 3)
    out += struct.pack("<f", 1.0)
    out += struct.pack("<f", 0.0)
    out += struct.pack("<f", 80.0)
    out += struct.pack("<3f", 0.0, 0.0, 0.0)
    out += struct.pack("<f", 1.0)
    out += struct.pack("<f", 0.3)
    out += struct.pack("<f", 2.0)
    return out


def _scene_nif() -> bytes:
    """Root -> Group -> NestedShape and Root -> RootShape.

    Root has translation (10, 0, 0), Z rotation 90 degrees, and scale 2.
    Group has translation (1, 0, 0).
    NestedShape has translation (0, 1, 0).
    RootShape has translation (0, 0, 5) and scale 0.5.
    """
    root = _node_payload(
        0,
        children=(1, 3),
        translation=(10.0, 0.0, 0.0),
        rotation=ROTATE_Z_90,
        scale=2.0,
    )
    group = _node_payload(1, children=(2,), translation=(1.0, 0.0, 0.0))
    nested = _shape_payload(
        2,
        [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 2.0, 3.0)],
        shader_index=4,
        translation=(0.0, 1.0, 0.0),
    )
    root_shape = _shape_payload(
        3,
        [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (0.0, 1.0, 1.0)],
        shader_index=5,
        translation=(0.0, 0.0, 5.0),
        scale=0.5,
    )
    cast_shader = _shader_payload(4, shader_flags1=1 << 9)
    receive_shader = _shader_payload(5, shader_flags1=1 << 8)
    return _make_sse_nif(
        ["NiNode", "BSTriShape", "BSLightingShaderProperty"],
        [root, group, nested, root_shape, cast_shader, receive_shader],
        [0, 0, 1, 1, 2, 2],
        [
            "Root",
            "Group",
            "NestedShape",
            "RootShape",
            "CastShader",
            "ReceiveShader",
        ],
        roots=(0,),
    )


def test_build_scene_nested_nodes_and_world_transforms() -> None:
    parsed = parse_nif(_scene_nif(), include_bounds=True, scene=True)
    assert [block["type"] for block in parsed["parsed"][:2]] == ["NiNode", "NiNode"]
    assert parsed["parsed"][0]["data"]["children"] == [1, 3]
    assert parsed["parsed"][0]["complete"] is True

    scene = build_scene(parsed)
    assert scene["roots"] == [0]
    nodes = {node["index"]: node for node in scene["nodes"]}
    assert list(nodes) == [0, 1]

    root = nodes[0]
    assert root["name"] == "Root"
    assert root["type"] == "NiNode"
    assert root["parent"] is None
    assert root["depth"] == 0
    assert root["children"] == [1, 3]
    assert root["local"] == {
        "translation": [10.0, 0.0, 0.0],
        "rotation": list(ROTATE_Z_90),
        "scale": 2.0,
    }
    assert root["world"] == root["local"]

    group = nodes[1]
    assert group["name"] == "Group"
    assert group["parent"] == 0
    assert group["depth"] == 1
    assert group["children"] == [2]
    assert group["local"] == {
        "translation": [1.0, 0.0, 0.0],
        "rotation": list(IDENTITY),
        "scale": 1.0,
    }
    # Parent transform applies to the child translation: Rz90 * (2 * (1,0,0))
    # plus the root translation gives (10, 2, 0).
    assert group["world"] == {
        "translation": [10.0, 2.0, 0.0],
        "rotation": list(ROTATE_Z_90),
        "scale": 2.0,
    }


def test_build_scene_multiple_shape_placements_and_world_bounds() -> None:
    parsed = parse_nif(_scene_nif(), include_bounds=True, scene=True)
    scene = build_scene(parsed)
    shapes = {shape["index"]: shape for shape in scene["shapes"]}
    assert list(shapes) == [2, 3]
    assert len(shapes) == 2

    nested = shapes[2]
    assert nested["name"] == "NestedShape"
    assert nested["parent"] == 1
    assert nested["parentName"] == "Group"
    assert nested["depth"] == 2
    assert nested["local"] == {
        "translation": [0.0, 1.0, 0.0],
        "rotation": list(IDENTITY),
        "scale": 1.0,
    }
    assert nested["world"] == {
        "translation": [8.0, 2.0, 0.0],
        "rotation": list(ROTATE_Z_90),
        "scale": 2.0,
    }
    assert nested["bounds"] == {
        "min": [0.0, 0.0, 0.0],
        "max": [1.0, 2.0, 3.0],
        "size": [1.0, 2.0, 3.0],
    }
    assert nested["worldBounds"] == {
        "min": [4.0, 2.0, 0.0],
        "max": [8.0, 4.0, 6.0],
        "size": [4.0, 2.0, 6.0],
    }

    root_shape = shapes[3]
    assert root_shape["name"] == "RootShape"
    assert root_shape["parent"] == 0
    assert root_shape["parentName"] == "Root"
    assert root_shape["world"] == {
        "translation": [10.0, 0.0, 10.0],
        "rotation": list(ROTATE_Z_90),
        "scale": 1.0,
    }
    assert root_shape["worldBounds"] == {
        "min": [9.0, 0.0, 10.0],
        "max": [10.0, 2.0, 11.0],
        "size": [1.0, 2.0, 1.0],
    }


def test_build_scene_shape_shader_links_and_shadow_flags() -> None:
    parsed = parse_nif(_scene_nif(), include_bounds=True, scene=True)
    scene = build_scene(parsed)
    shapes = {shape["index"]: shape for shape in scene["shapes"]}

    nested_shader = shapes[2]["shader"]
    assert nested_shader["index"] == 4
    assert nested_shader["type"] == "BSLightingShaderProperty"
    assert nested_shader["name"] == "CastShader"
    assert nested_shader["castShadows"] is True
    assert nested_shader["receivesShadows"] is False
    assert "Cast_Shadows" in nested_shader["shaderFlags1"]["active"]
    assert shapes[2]["shadowFlags"] == {
        "castShadows": True,
        "receivesShadows": False,
    }

    root_shader = shapes[3]["shader"]
    assert root_shader["index"] == 5
    assert root_shader["name"] == "ReceiveShader"
    assert root_shader["castShadows"] is False
    assert root_shader["receivesShadows"] is True
    assert shapes[3]["shadowFlags"] == {
        "castShadows": False,
        "receivesShadows": True,
    }


def test_build_scene_shapes_without_shader_keep_explicit_fields() -> None:
    root = _node_payload(0, children=(1,))
    shape = _shape_payload(
        1,
        [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)],
        shader_index=-1,
    )
    data = _make_sse_nif(
        ["NiNode", "BSTriShape"],
        [root, shape],
        [0, 1],
        ["Root", "NoShader"],
        roots=(0,),
    )
    scene = build_scene(parse_nif(data, include_bounds=True, scene=True))
    shape_out = scene["shapes"][0]
    assert shape_out["shader"] is None
    assert shape_out["shadowFlags"] == {
        "castShadows": None,
        "receivesShadows": None,
    }


def test_tool_module_registers_skyrim_nif_scene() -> None:
    captured: dict[str, object] = {}

    class FakeMCP:
        def tool(self, annotations=None):
            captured["annotations"] = annotations

            def decorator(fn):
                captured["fn"] = fn
                return fn

            return decorator

    class FakeEngine:
        def nif_scene(self, path: str, archive: str | None = None) -> dict:
            return {"path": path, "archive": archive}

    nif_scene_module.register(FakeMCP(), lambda ctx, fn: fn(FakeEngine()), "RO", "MUT")
    assert captured["annotations"] == "RO"
    tool = captured["fn"]
    assert callable(tool)
    assert tool.__name__ == "skyrim_nif_scene"
    assert tool(None, "meshes/test/scene.nif") == {
        "path": "meshes/test/scene.nif",
        "archive": None,
    }
    assert "world-space bounds" in (tool.__doc__ or "")


def test_engine_nif_scene_accepts_loose_data_relative_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    game_dir = tmp_path / "Skyrim Special Edition"
    data = game_dir / "Data"
    data.mkdir(parents=True)
    (data / "Skyrim.esm").write_bytes(b"TES4")
    model = data / "meshes" / "test" / "scene.nif"
    model.parent.mkdir(parents=True)
    model.write_bytes(_scene_nif())

    engine = Engine()
    monkeypatch.setattr(engine, "_begin_index", lambda full=False: False)
    try:
        engine.configure(game_dir=str(game_dir), wait_seconds=0)
        summary = engine.nif_summary("Meshes/Test/Scene.nif")
        assert summary["ok"] is True

        result = engine.nif_scene("Test/Scene.nif")
        assert result["ok"] is True
        assert result["path"] == "meshes/test/scene.nif"
        assert result["requestedPath"] == "test/scene.nif"
        assert result["nodeCount"] == 2
        assert result["shapeCount"] == 2
        assert result["format"]["roots"] == [0]
        assert {node["name"] for node in result["nodes"]} == {"Root", "Group"}
        assert {shape["name"] for shape in result["shapes"]} == {
            "NestedShape",
            "RootShape",
        }

        direct = engine.nif_scene("Meshes/Test/Scene.nif")
        assert direct["path"] == "meshes/test/scene.nif"
        assert "requestedPath" not in direct
        assert len(direct["shapes"]) == 2
    finally:
        engine.shutdown()
