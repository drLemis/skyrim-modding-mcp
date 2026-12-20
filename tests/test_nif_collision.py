"""Unit tests for NIF collision summary decoding."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp.engine import Engine
from skyrim_modding_mcp.nif import build_scene, parse_nif


IDENTITY = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
STONE_MATERIAL = 3741512247  # SKY_HAV_MAT_STONE
WOOD_MATERIAL = 500811281  # SKY_HAV_MAT_WOOD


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
    collision: int = -1,
    translation: tuple[float, float, float] = (0.0, 0.0, 0.0),
    rotation: tuple[float, ...] = IDENTITY,
    scale: float = 1.0,
) -> bytes:
    out = struct.pack("<iIi", name_index, 0, -1)
    out += struct.pack("<I", 0xE)
    out += struct.pack("<3f", *translation)
    out += struct.pack("<9f", *rotation)
    out += struct.pack("<f", scale)
    out += struct.pack("<i", collision)
    out += struct.pack("<I", len(children))
    for child in children:
        out += struct.pack("<i", child)
    out += struct.pack("<I", 0)
    return out


def _collision_object_payload(target: int, body: int, flags: int = 0x81) -> bytes:
    return struct.pack("<iHi", target, flags, body)


def _rigid_body_payload(
    shape: int,
    motion_type: int = 7,
    layer: int = 1,
    mass: float = 0.0,
    translation: tuple[float, float, float] = (0.0, 0.0, 0.0),
    constraints: tuple[int, ...] = (),
) -> bytes:
    out = struct.pack("<i", shape)
    out += struct.pack("<BBH", layer, 0, 0)
    out += struct.pack("<I", 0)
    out += struct.pack("<B", 1)
    out += b"\x00" * 3
    out += struct.pack("<III", 0, 0, 0)
    out += struct.pack("<B", 1)
    out += b"\x00"
    out += struct.pack("<H", 0xFFFF)
    out += struct.pack("<I", 0)
    out += struct.pack("<BBH", layer, 0, 0)
    out += b"\x00" * 4
    out += struct.pack("<I", 0)
    out += struct.pack("<BBH", 1, 0, 0xFFFF)
    out += struct.pack("<4f", translation[0], translation[1], translation[2], 0.0)
    out += struct.pack("<4f", 0.0, 0.0, 0.0, 1.0)
    out += struct.pack("<4f", 0.0, 0.0, 0.0, 0.0)
    out += struct.pack("<4f", 0.0, 0.0, 0.0, 0.0)
    out += b"\x00" * 48
    out += struct.pack("<4f", 0.0, 0.0, 0.0, 0.0)
    out += struct.pack(
        "<11f",
        mass,
        0.1,
        0.05,
        1.0,
        1.0,
        0.5,
        0.0,
        0.4,
        104.4,
        31.57,
        0.15,
    )
    out += struct.pack("<BBBBBBBB", motion_type, 1, 1, 1, 0, 0, 3, 0)
    out += b"\x00" * 12
    out += struct.pack("<I", len(constraints))
    for constraint in constraints:
        out += struct.pack("<i", constraint)
    out += struct.pack("<H", 0)
    return out


def _box_shape_payload(
    material: int = STONE_MATERIAL,
    half_extents: tuple[float, float, float] = (0.5, 1.0, 2.0),
    radius: float = 0.05,
) -> bytes:
    out = struct.pack("<If", material, radius)
    out += b"\x00" * 8
    out += struct.pack("<3f", *half_extents)
    out += struct.pack("<f", 0.0)
    return out


def _convex_vertices_shape_payload(
    material: int = WOOD_MATERIAL,
    vertices: tuple[tuple[float, float, float], ...] = (
        (0.0, 0.0, 0.0),
        (1.0, 0.0, 0.0),
        (0.0, 2.0, 0.0),
        (0.0, 0.0, 3.0),
    ),
    normals: tuple[tuple[float, float, float, float], ...] = (
        (0.0, 0.0, 1.0, 0.0),
        (1.0, 0.0, 0.0, 0.0),
    ),
    radius: float = 0.05,
) -> bytes:
    out = struct.pack("<If", material, radius)
    out += b"\x00" * 24
    out += struct.pack("<I", len(vertices))
    for x, y, z in vertices:
        out += struct.pack("<4f", x, y, z, 0.0)
    out += struct.pack("<I", len(normals))
    for nx, ny, nz, distance in normals:
        out += struct.pack("<4f", nx, ny, nz, distance)
    return out


def _compressed_mesh_shape_payload(
    data_index: int,
    radius: float = 0.005,
    scale: tuple[float, float, float, float] = (1.0, 1.0, 1.0, 0.0),
) -> bytes:
    out = struct.pack("<i", -1)
    out += struct.pack("<I", 0)
    out += struct.pack("<f", radius)
    out += struct.pack("<f", 0.0)
    out += struct.pack("<4f", *scale)
    out += struct.pack("<f", radius)
    out += struct.pack("<4f", *scale)
    out += struct.pack("<i", data_index)
    return out


def _compressed_mesh_data_payload(
    materials: tuple[int, ...] = (STONE_MATERIAL,),
    aabb_min: tuple[float, float, float] = (-1.0, -2.0, -3.0),
    aabb_max: tuple[float, float, float] = (4.0, 5.0, 6.0),
    chunk_vertex_count: int = 2,
) -> bytes:
    out = struct.pack("<IIIIf", 17, 18, 0x3FFFF, 0x1FFFF, 0.001)
    out += struct.pack("<4f", *aabb_min, 0.0)
    out += struct.pack("<4f", *aabb_max, 0.0)
    out += struct.pack("<BB", 0, 1)
    out += struct.pack("<III", 0, 0, 0)
    out += struct.pack("<I", len(materials))
    for material in materials:
        out += struct.pack("<I", material)
        out += struct.pack("<BBH", 1, 0, 0)
    out += struct.pack("<I", 0)
    out += struct.pack("<I", 1)
    out += struct.pack("<4f", 0.0, 0.0, 0.0, 0.0)
    out += struct.pack("<4f", 0.0, 0.0, 0.0, 1.0)
    out += struct.pack("<I", 0)
    out += struct.pack("<I", 0)
    out += struct.pack("<I", 1)
    out += struct.pack("<4f", 0.0, 0.0, 0.0, 0.0)
    out += struct.pack("<I", 0)
    out += struct.pack("<HH", 0xFFFF, 0)
    out += struct.pack("<I", chunk_vertex_count * 3)
    for index in range(chunk_vertex_count):
        out += struct.pack("<3H", index * 10, index * 20, index * 30)
    out += struct.pack("<I", 0)
    out += struct.pack("<I", 0)
    out += struct.pack("<I", 0)
    out += struct.pack("<I", 0)
    return out


def _mopp_shape_payload(shape_index: int, scale: float = 1.0) -> bytes:
    out = struct.pack("<i", shape_index)
    out += b"\x00" * 12
    out += struct.pack("<f", scale)
    out += struct.pack("<I", 4)
    out += struct.pack("<4f", 0.0, 0.0, 0.0, 0.0)
    out += struct.pack("<B", 1)
    out += b"\x01\x02\x03\x04"
    return out


def _list_shape_payload(sub_shapes: tuple[int, ...], material: int = WOOD_MATERIAL) -> bytes:
    out = struct.pack("<I", len(sub_shapes))
    for sub in sub_shapes:
        out += struct.pack("<i", sub)
    out += struct.pack("<I", material)
    out += b"\x00" * 24
    out += struct.pack("<I", len(sub_shapes))
    for _ in sub_shapes:
        out += struct.pack("<BBH", 1, 0, 0)
    return out


def _simple_collision_nif() -> bytes:
    """Root node with a collision object, rigid body, and box shape."""
    types = [
        "NiNode",
        "bhkCollisionObject",
        "bhkRigidBodyT",
        "bhkBoxShape",
    ]
    node = _node_payload(0, collision=1)
    collision = _collision_object_payload(target=0, body=2)
    body = _rigid_body_payload(
        shape=3,
        motion_type=7,
        layer=1,
        mass=0.0,
        translation=(1.0, 2.0, 3.0),
    )
    shape = _box_shape_payload()
    return _make_sse_nif(
        types,
        [node, collision, body, shape],
        [0, 1, 2, 3],
        ["Root"],
        roots=(0,),
    )


def test_collision_simple_body_and_box_shape() -> None:
    parsed = parse_nif(_simple_collision_nif(), include_bounds=True, scene=True)
    assert all(block["complete"] for block in parsed["parsed"])

    scene = build_scene(parsed)
    collision = scene["collision"]
    assert len(collision["objects"]) == 1
    assert len(collision["bodies"]) == 1
    assert len(collision["shapes"]) == 1
    assert collision["unsupported"] == []

    obj = collision["objects"][0]
    assert obj["index"] == 1
    assert obj["type"] == "bhkCollisionObject"
    assert obj["owner"] == {"index": 0, "type": "NiNode", "name": "Root"}
    assert obj["target"] == {"index": 0, "type": "NiNode", "name": "Root"}
    assert obj["flags"] == 0x81
    assert obj["body"] == {"index": 2, "type": "bhkRigidBodyT"}

    body = collision["bodies"][0]
    assert body["index"] == 2
    assert body["type"] == "bhkRigidBodyT"
    assert body["collisionObject"] == {"index": 1, "type": "bhkCollisionObject"}
    assert body["owner"]["name"] == "Root"
    assert body["shape"] == {"index": 3, "type": "bhkBoxShape"}
    assert body["motionType"] == "MO_SYS_FIXED"
    assert body["filter"]["layer"] == "SKYL_STATIC"
    assert body["mass"] == 0.0
    assert body["translation"] == [1.0, 2.0, 3.0, 0.0]

    shape = collision["shapes"][0]
    assert shape["index"] == 3
    assert shape["type"] == "bhkBoxShape"
    assert shape["material"] == {
        "value": STONE_MATERIAL,
        "name": "SKY_HAV_MAT_STONE",
    }
    assert shape["radius"] == 0.05
    assert shape["dimensions"] == [0.5, 1.0, 2.0]
    assert shape["bounds"] == {
        "min": [-0.5, -1.0, -2.0],
        "max": [0.5, 1.0, 2.0],
        "size": [1.0, 2.0, 4.0],
    }


def _compressed_mesh_nif() -> bytes:
    """Root -> collision -> rigid body -> MOPP tree -> compressed mesh shape."""
    types = [
        "NiNode",
        "bhkCollisionObject",
        "bhkRigidBody",
        "bhkMoppBvTreeShape",
        "bhkCompressedMeshShape",
        "bhkCompressedMeshShapeData",
    ]
    node = _node_payload(0, collision=1)
    collision = _collision_object_payload(target=0, body=2)
    body = _rigid_body_payload(shape=3, motion_type=7, layer=1)
    mopp = _mopp_shape_payload(4, scale=1.0)
    compressed = _compressed_mesh_shape_payload(data_index=5)
    mesh_data = _compressed_mesh_data_payload()
    return _make_sse_nif(
        types,
        [node, collision, body, mopp, compressed, mesh_data],
        [0, 1, 2, 3, 4, 5],
        ["Root"],
        roots=(0,),
    )


def test_collision_compressed_mesh_shape_summary_omits_raw_arrays() -> None:
    parsed = parse_nif(_compressed_mesh_nif(), include_bounds=True, scene=True)
    assert all(block["complete"] for block in parsed["parsed"])

    scene = build_scene(parsed)
    collision = scene["collision"]
    shapes = {shape["index"]: shape for shape in collision["shapes"]}
    assert set(shapes) == {3, 4}

    mopp = shapes[3]
    assert mopp["type"] == "bhkMoppBvTreeShape"
    assert mopp["shape"] == {"index": 4, "type": "bhkCompressedMeshShape"}
    assert mopp["scale"] == 1.0
    assert mopp["mopp"] == {
        "dataSize": 4,
        "offset": [0.0, 0.0, 0.0, 0.0],
        "buildType": "BUILT_WITHOUT_CHUNK_SUBDIVISION",
    }
    assert mopp["bounds"] == {
        "min": [-1.0, -2.0, -3.0],
        "max": [4.0, 5.0, 6.0],
        "size": [5.0, 7.0, 9.0],
    }

    compressed = shapes[4]
    assert compressed["type"] == "bhkCompressedMeshShape"
    assert compressed["material"] == {
        "value": STONE_MATERIAL,
        "name": "SKY_HAV_MAT_STONE",
    }
    assert compressed["materials"] == [
        {"value": STONE_MATERIAL, "name": "SKY_HAV_MAT_STONE"}
    ]
    assert compressed["radius"] == 0.005
    assert compressed["scale"] == [1.0, 1.0, 1.0, 0.0]
    assert compressed["data"] == {
        "index": 5,
        "type": "bhkCompressedMeshShapeData",
    }
    assert compressed["bounds"] == {
        "min": [-1.0, -2.0, -3.0],
        "max": [4.0, 5.0, 6.0],
        "size": [5.0, 7.0, 9.0],
    }
    assert compressed["mesh"]["chunkCount"] == 1
    assert compressed["mesh"]["vertexCount"] == 2
    assert compressed["mesh"]["transformCount"] == 1
    assert compressed["mesh"]["chunkMaterialCount"] == 1

    mesh_data = next(b for b in parsed["parsed"] if b["type"] == "bhkCompressedMeshShapeData")
    for forbidden in ("vertices", "indices", "strips", "weldingInfo", "chunks", "bigVertices"):
        assert forbidden not in mesh_data["data"]
    encoded = json.dumps(scene)
    for forbidden in ('"vertices":', '"indices":', '"triangles":'):
        assert forbidden not in encoded


def _convex_collision_nif() -> bytes:
    types = [
        "NiNode",
        "bhkCollisionObject",
        "bhkRigidBody",
        "bhkConvexVerticesShape",
    ]
    node = _node_payload(0, collision=1)
    collision = _collision_object_payload(target=0, body=2)
    body = _rigid_body_payload(shape=3)
    shape = _convex_vertices_shape_payload()
    return _make_sse_nif(
        types,
        [node, collision, body, shape],
        [0, 1, 2, 3],
        ["Root"],
        roots=(0,),
    )


def test_collision_convex_vertices_reports_bounds_without_raw_hull() -> None:
    parsed = parse_nif(_convex_collision_nif(), include_bounds=True, scene=True)
    shape_block = next(
        b for b in parsed["parsed"] if b["type"] == "bhkConvexVerticesShape"
    )
    assert "vertices" not in shape_block["data"]
    assert "normals" not in shape_block["data"]

    scene = build_scene(parsed)
    shape = scene["collision"]["shapes"][0]
    assert shape["type"] == "bhkConvexVerticesShape"
    assert shape["material"]["name"] == "SKY_HAV_MAT_WOOD"
    assert shape["vertexCount"] == 4
    assert shape["normalCount"] == 2
    assert shape["bounds"] == {
        "min": [0.0, 0.0, 0.0],
        "max": [1.0, 2.0, 3.0],
        "size": [1.0, 2.0, 3.0],
    }
    assert "vertices" not in shape
    assert "normals" not in shape
    assert "triangles" not in shape


def _missing_links_nif() -> bytes:
    """Nodes with a missing collision object, body link, and shape link."""
    types = [
        "NiNode",
        "NiNode",
        "bhkCollisionObject",
        "NiNode",
        "bhkCollisionObject",
        "bhkRigidBody",
    ]
    root = _node_payload(0, children=(1, 3), collision=99)
    missing_body_node = _node_payload(1, collision=2)
    collision_missing_body = _collision_object_payload(target=1, body=99)
    missing_shape_node = _node_payload(3, collision=4)
    collision_valid_body = _collision_object_payload(target=3, body=5)
    body_missing_shape = _rigid_body_payload(shape=99)
    return _make_sse_nif(
        types,
        [
            root,
            missing_body_node,
            collision_missing_body,
            missing_shape_node,
            collision_valid_body,
            body_missing_shape,
        ],
        [0, 0, 2, 0, 2, 5],
        ["Root", "MissingBody", "MissingShape"],
        roots=(0,),
    )


def test_collision_missing_links_are_explicit_entries() -> None:
    parsed = parse_nif(_missing_links_nif(), include_bounds=True, scene=True)
    scene = build_scene(parsed)
    collision = scene["collision"]

    objects = collision["objects"]
    assert len(objects) == 3
    missing_object = next(o for o in objects if o.get("missing"))
    assert missing_object["index"] == 99
    assert missing_object["owner"]["name"] == "Root"
    assert "does not exist" in missing_object["reason"]

    bodies = collision["bodies"]
    assert len(bodies) == 2
    missing_body = next(b for b in bodies if b.get("missing"))
    assert missing_body["index"] == 99
    assert missing_body["collisionObject"] == {
        "index": 2,
        "type": "bhkCollisionObject",
    }
    assert missing_body["owner"]["name"] == "MissingBody"
    assert "does not exist" in missing_body["reason"]

    valid_body = next(b for b in bodies if not b.get("missing"))
    assert valid_body["index"] == 5
    assert valid_body["shape"] == {"index": 99, "missing": True}

    shapes = collision["shapes"]
    assert len(shapes) == 1
    missing_shape = shapes[0]
    assert missing_shape["index"] == 99
    assert missing_shape["missing"] is True
    assert missing_shape["referencedBy"] == 5
    assert "does not exist" in missing_shape["reason"]
    assert collision["unsupported"] == []


def _unsupported_collision_nif() -> bytes:
    types = [
        "NiNode",
        "bhkCollisionObject",
        "bhkRigidBody",
        "bhkUnknownShape",
        "bhkHingeConstraint",
    ]
    node = _node_payload(0, collision=1)
    collision = _collision_object_payload(target=0, body=2)
    body = _rigid_body_payload(shape=3, constraints=(4,))
    unsupported_shape = b"\x00" * 8
    unsupported_constraint = b"\x00" * 16
    return _make_sse_nif(
        types,
        [node, collision, body, unsupported_shape, unsupported_constraint],
        [0, 1, 2, 3, 4],
        ["Root"],
        roots=(0,),
    )


def test_collision_unsupported_blocks_are_explicit_entries() -> None:
    parsed = parse_nif(_unsupported_collision_nif(), include_bounds=True, scene=True)
    scene = build_scene(parsed)
    collision = scene["collision"]

    body = collision["bodies"][0]
    assert body["shape"] == {
        "index": 3,
        "type": "bhkUnknownShape",
        "supported": False,
    }
    assert body["constraints"] == [
        {"index": 4, "type": "bhkHingeConstraint"}
    ]

    unsupported = {
        (entry["index"], entry["type"]): entry
        for entry in collision["unsupported"]
    }
    shape_entry = unsupported[(3, "bhkUnknownShape")]
    assert shape_entry["role"] == "shape"
    assert shape_entry["supported"] is False
    assert "unsupported" in shape_entry["reason"].lower()
    constraint_entry = unsupported[(4, "bhkHingeConstraint")]
    assert constraint_entry["role"] == "constraint"
    assert constraint_entry["supported"] is False
    assert "unsupported" in constraint_entry["reason"].lower()


def test_engine_nif_scene_includes_collision_summary(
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
    model = data / "meshes" / "test" / "collision.nif"
    model.parent.mkdir(parents=True)
    model.write_bytes(_simple_collision_nif())

    engine = Engine()
    monkeypatch.setattr(engine, "_begin_index", lambda full=False: False)
    try:
        engine.configure(game_dir=str(game_dir), wait_seconds=0)
        result = engine.nif_scene("Meshes/Test/Collision.nif")
        assert result["ok"] is True
        assert result["collisionObjectCount"] == 1
        assert result["collisionBodyCount"] == 1
        assert result["collisionShapeCount"] == 1
        assert result["collisionUnsupportedCount"] == 0
        assert result["collision"]["shapes"][0]["type"] == "bhkBoxShape"
        assert result["collision"]["shapes"][0]["material"]["name"] == "SKY_HAV_MAT_STONE"
        assert result["collision"]["shapes"][0]["bounds"]["size"] == [1.0, 2.0, 4.0]

        # Second call comes from the scene cache with the collision summary intact.
        cached = engine.nif_scene("Meshes/Test/Collision.nif")
        assert cached["collision"] == result["collision"]
    finally:
        engine.shutdown()
