"""Unit tests for NIF skinning data: skin instances, weights, and partitions."""

from __future__ import annotations

import struct
from contextlib import contextmanager
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp.engine import Engine
from skyrim_modding_mcp.nif import build_scene, parse_nif


IDENTITY = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)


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


def _node_payload(name_index: int, children: tuple[int, ...] = ()) -> bytes:
    out = struct.pack("<iIi", name_index, 0, -1)
    out += struct.pack("<I", 0xE)
    out += struct.pack("<3f", 0.0, 0.0, 0.0)
    out += struct.pack("<9f", *IDENTITY)
    out += struct.pack("<f", 1.0)
    out += struct.pack("<i", -1)
    out += struct.pack("<I", len(children))
    for child in children:
        out += struct.pack("<i", child)
    out += struct.pack("<I", 0)
    return out


def _shape_payload(
    name_index: int,
    vertices: list[tuple[float, float, float]],
    skin_index: int = -1,
    skin_weights: list[list[float]] | None = None,
    skin_bone_indices: list[list[int]] | None = None,
) -> bytes:
    if (skin_weights is None) != (skin_bone_indices is None):
        raise ValueError("skin_weights and skin_bone_indices must be given together")
    attrs = 0x001 | (0x040 if skin_weights is not None else 0)
    vertex_bytes = b""
    for index, (x, y, z) in enumerate(vertices):
        vertex_bytes += struct.pack("<4f", x, y, z, 0.0)
        if skin_weights is not None and skin_bone_indices is not None:
            vertex_bytes += struct.pack("<4e", *skin_weights[index])
            vertex_bytes += bytes(skin_bone_indices[index])
    stride = len(vertex_bytes) // len(vertices)
    desc = (attrs << 44) | (stride // 4)
    triangle_bytes = struct.pack("<3H", 0, 1, 2)
    data = vertex_bytes + triangle_bytes
    out = struct.pack("<iIi", name_index, 0, -1)
    out += struct.pack("<I", 0xE)
    out += struct.pack("<3f", 0.0, 0.0, 0.0)
    out += struct.pack("<9f", *IDENTITY)
    out += struct.pack("<f", 1.0)
    out += struct.pack("<i", -1)
    out += struct.pack("<4f", 0.0, 0.0, 0.0, 10.0)
    out += struct.pack("<iii", skin_index, -1, -1)
    out += struct.pack("<QHHI", desc, 1, len(vertices), len(data))
    out += data
    out += struct.pack("<I", 0)
    return out


def _transform_bytes() -> bytes:
    return struct.pack("<9f", *IDENTITY) + struct.pack("<3f", 0.0, 0.0, 0.0) + struct.pack("<f", 1.0)


def _skin_data_payload(bone_weights: list[list[tuple[int, float]]]) -> bytes:
    out = _transform_bytes()
    out += struct.pack("<I", len(bone_weights))
    out += struct.pack("<B", 1)  # has vertex weights
    for weights in bone_weights:
        out += _transform_bytes()
        out += struct.pack("<4f", 0.0, 0.0, 0.0, 1.0)
        out += struct.pack("<H", len(weights))
        for vertex_index, weight in weights:
            out += struct.pack("<Hf", vertex_index, weight)
    return out


def _skin_instance_payload(
    data_index: int,
    partition_index: int,
    skeleton_root: int,
    bones: list[int],
    dismember_partitions: list[tuple[int, int]] | None = None,
) -> bytes:
    out = struct.pack("<iii", data_index, partition_index, skeleton_root)
    out += struct.pack("<I", len(bones))
    for bone in bones:
        out += struct.pack("<i", bone)
    if dismember_partitions is not None:
        out += struct.pack("<I", len(dismember_partitions))
        for flags, body_part in dismember_partitions:
            out += struct.pack("<HH", flags, body_part)
    return out


def _skin_partition_payload(
    partitions: list[dict],
    *,
    data_blob: bytes = b"",
    vertex_size: int = 0,
    vertex_desc: int = 0,
) -> bytes:
    out = struct.pack("<IIIQ", len(partitions), len(data_blob), vertex_size, vertex_desc)
    out += data_blob
    for partition in partitions:
        weights = partition["weights"]
        bone_indices = partition["bone_indices"]
        triangles = partition["triangles"]
        vertex_map = partition.get("vertex_map")
        bones = partition["bones"]
        vertex_count = len(weights)
        weights_per_vertex = len(weights[0]) if weights else 0
        out += struct.pack(
            "<5H",
            vertex_count,
            len(triangles),
            len(bones),
            0,
            weights_per_vertex,
        )
        for bone in bones:
            out += struct.pack("<H", bone)
        if vertex_map is not None:
            out += struct.pack("<B", 1)
            for vertex in vertex_map:
                out += struct.pack("<H", vertex)
        else:
            out += struct.pack("<B", 0)
        out += struct.pack("<B", 1)  # has vertex weights
        for row in weights:
            out += struct.pack(f"<{weights_per_vertex}f", *row)
        out += struct.pack("<B", 1)  # has faces
        for triangle in triangles:
            out += struct.pack("<3H", *triangle)
        out += struct.pack("<B", 1)  # has bone indices
        for row in bone_indices:
            out += bytes(row)
        # SSE SkinPartition tail: LOD level, global VB, vertex desc, triangles copy.
        out += struct.pack("<BBQ", 0, 0, 0)
        for triangle in triangles:
            out += struct.pack("<3H", *triangle)
    return out


def _skin_nif() -> bytes:
    """Root -> three bone nodes, one skinned shape, and one unskinned shape.

    Blocks:
      0 Root NiNode
      1 BoneA NiNode
      2 BoneB NiNode
      3 BoneC NiNode
      4 SkinnedShape BSTriShape (skin instance 6)
      5 UnskinnedShape BSTriShape
      6 BSDismemberSkinInstance
      7 NiSkinData
      8 NiSkinPartition
    """
    shape_weights = [
        [1.0, 0.0, 0.0, 0.0],
        [0.5, 0.5, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.25, 0.25, 0.5, 0.0],
    ]
    shape_bones = [[0, 0, 0, 0], [0, 1, 0, 0], [1, 0, 0, 0], [0, 1, 2, 0]]
    partitions = [
        {
            "bones": [0, 1],
            "vertex_map": [0, 1, 2, 3],
            "weights": [[1.0, 0.0, 0.0, 0.0], [0.5, 0.5, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0], [0.25, 0.75, 0.0, 0.0]],
            "bone_indices": [[0, 0, 0, 0], [0, 1, 0, 0], [1, 0, 0, 0], [1, 0, 0, 0]],
            "triangles": [[0, 1, 2], [1, 2, 3]],
        },
        {
            "bones": [1, 2],
            "vertex_map": [1, 2, 3],
            "weights": [[0.5, 0.5, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0], [0.25, 0.25, 0.5, 0.0]],
            "bone_indices": [[0, 1, 0, 0], [1, 0, 0, 0], [0, 1, 0, 0]],
            "triangles": [[0, 1, 2]],
        },
    ]
    payloads = [
        _node_payload(0, children=(1, 2, 3, 4, 5)),
        _node_payload(1),
        _node_payload(2),
        _node_payload(3),
        _shape_payload(
            4,
            [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (1.0, 1.0, 0.0)],
            skin_index=6,
            skin_weights=shape_weights,
            skin_bone_indices=shape_bones,
        ),
        _shape_payload(
            5,
            [(0.0, 0.0, 2.0), (1.0, 0.0, 2.0), (0.0, 1.0, 2.0)],
            skin_index=-1,
        ),
        _skin_instance_payload(
            7,
            8,
            0,
            [1, 2, 3],
            dismember_partitions=[(0x0101, 32), (1, 33)],
        ),
        _skin_data_payload(
            [
                [(0, 1.0), (1, 0.5), (3, 0.25)],
                [(1, 0.5), (2, 1.0), (3, 0.25)],
                [(3, 0.5)],
            ]
        ),
        _skin_partition_payload(partitions),
    ]
    return _make_sse_nif(
        ["NiNode", "BSTriShape", "BSDismemberSkinInstance", "NiSkinData", "NiSkinPartition"],
        payloads,
        [0, 0, 0, 0, 1, 1, 2, 3, 4],
        ["Root", "BoneA", "BoneB", "BoneC", "SkinnedShape", "UnskinnedShape"],
        roots=(0,),
    )


@contextmanager
def _engine_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nif_bytes: bytes):
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    game_dir = tmp_path / "Skyrim Special Edition"
    data = game_dir / "Data"
    data.mkdir(parents=True)
    (data / "Skyrim.esm").write_bytes(b"TES4")
    model = data / "meshes" / "test" / "skin.nif"
    model.parent.mkdir(parents=True)
    model.write_bytes(nif_bytes)
    engine = Engine()
    monkeypatch.setattr(engine, "_begin_index", lambda full=False: False)
    try:
        engine.configure(game_dir=str(game_dir), wait_seconds=0)
        yield engine
    finally:
        engine.shutdown()


def test_parse_skin_blocks_and_scene_bone_names_indices() -> None:
    parsed = parse_nif(_skin_nif(), include_bounds=True, scene=True)
    blocks = {block["index"]: block for block in parsed["parsed"]}
    for index in (6, 7, 8):
        assert blocks[index]["complete"] is True

    instance = blocks[6]["data"]
    assert instance["skinData"] == 7
    assert instance["skinPartition"] == 8
    assert instance["skeletonRoot"] == 0
    assert instance["bones"] == [1, 2, 3]
    assert [part["bodyPart"] for part in instance["partitions"]] == [32, 33]
    assert instance["partitions"][0]["bodyPartName"] == "SBP_32_BODY"
    assert "PF_START_NET_BONESET" in instance["partitions"][0]["flags"]["active"]

    skin_data = blocks[7]["data"]
    assert skin_data["boneCount"] == 3
    assert skin_data["hasVertexWeights"] is True
    assert [bone["vertexCount"] for bone in skin_data["bones"]] == [3, 3, 1]
    assert "vertexWeights" not in skin_data["bones"][0]

    skin_partition = blocks[8]["data"]
    assert skin_partition["partitionCount"] == 2
    assert len(skin_partition["partitions"]) == 2
    assert skin_partition["partitions"][0]["vertexCount"] == 4
    assert skin_partition["partitions"][0]["triangleCount"] == 2
    assert skin_partition["partitions"][1]["vertexCount"] == 3
    assert "vertexWeights" not in skin_partition["partitions"][0]

    scene = build_scene(parsed)
    shapes = {shape["name"]: shape for shape in scene["shapes"]}
    skinned = shapes["SkinnedShape"]
    assert skinned["hasSkin"] is True
    skin = skinned["skin"]
    assert skin["index"] == 6
    assert skin["type"] == "BSDismemberSkinInstance"
    assert skin["boneCount"] == 3
    assert skin["bones"] == [
        {"index": 0, "block": 1, "name": "BoneA"},
        {"index": 1, "block": 2, "name": "BoneB"},
        {"index": 2, "block": 3, "name": "BoneC"},
    ]
    assert skin["skeletonRoot"]["name"] == "Root"
    assert skin["skinData"]["index"] == 7
    assert skin["skinPartition"]["index"] == 8
    assert skin["partitionCount"] == 2
    assert [part["vertexCount"] for part in skin["partitions"]] == [4, 3]
    assert [part["bones"] for part in skin["partitions"]] == [[0, 1], [1, 2]]
    assert "vertexWeights" not in skin["partitions"][0]
    assert len(skin["dismemberPartitions"]) == 2

    unskinned = shapes["UnskinnedShape"]
    assert unskinned["hasSkin"] is False
    assert unskinned["skin"] is None


def test_build_scene_skin_truncation_flags() -> None:
    parsed = parse_nif(_skin_nif(), include_bounds=True, scene=True)
    scene = build_scene(parsed, max_bones=2, max_partitions=1)
    shapes = {shape["name"]: shape for shape in scene["shapes"]}
    skin = shapes["SkinnedShape"]["skin"]
    assert skin["boneCount"] == 3
    assert len(skin["bones"]) == 2
    assert skin["bonesTruncated"] is True
    assert skin["partitionCount"] == 2
    assert len(skin["partitions"]) == 1
    assert skin["partitionsTruncated"] is True
    assert skin["truncated"] is True

    parsed = parse_nif(_skin_nif(), include_bounds=True, scene=True)
    scene = build_scene(parsed, max_bones=1)
    skin = {shape["name"]: shape for shape in scene["shapes"]}["SkinnedShape"]["skin"]
    assert skin["bonesTruncated"] is True
    assert skin["partitions"][0]["bonesTruncated"] is True


def test_parse_skin_weights_and_partition_arrays() -> None:
    parsed = parse_nif(_skin_nif(), geometry_fields={"skin"})
    blocks = {block["index"]: block for block in parsed["parsed"]}
    shape = blocks[4]["data"]
    assert shape["skinWeights"] == [
        [1.0, 0.0, 0.0, 0.0],
        [0.5, 0.5, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.25, 0.25, 0.5, 0.0],
    ]
    assert shape["skinBones"] == [[0, 0, 0, 0], [0, 1, 0, 0], [1, 0, 0, 0], [0, 1, 2, 0]]

    skin_data = blocks[7]["data"]
    assert skin_data["bones"][0]["vertexWeights"] == [
        [0, 1.0],
        [1, 0.5],
        [3, 0.25],
    ]

    partitions = blocks[8]["data"]["partitions"]
    assert len(partitions) == 2
    assert partitions[0]["vertexMap"] == [0, 1, 2, 3]
    assert partitions[0]["vertexWeights"][1] == [0.5, 0.5, 0.0, 0.0]
    assert partitions[0]["boneIndices"][1] == [0, 1, 0, 0]
    assert len(partitions[0]["triangles"]) == 2
    assert partitions[1]["vertexMap"] == [1, 2, 3]
    assert partitions[1]["vertexWeights"][2] == [0.25, 0.25, 0.5, 0.0]
    assert partitions[1]["boneIndices"] == [[0, 1, 0, 0], [1, 0, 0, 0], [0, 1, 0, 0]]


def test_engine_nif_geometry_skin_weights_partitions_and_unskinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _engine_for(tmp_path, monkeypatch, _skin_nif()) as engine:
        result = engine.nif_geometry("Test/Skin.nif", include=["skin"])
    assert result["ok"] is True
    geometry = {shape["name"]: shape for shape in result["geometry"]}

    skinned = geometry["SkinnedShape"]
    assert skinned["hasSkin"] is True
    assert skinned["skinWeights"][1] == [0.5, 0.5, 0.0, 0.0]
    assert skinned["skinBones"][1] == [0, 1, 0, 0]
    skin = skinned["skin"]
    assert skin["bones"] == [
        {"index": 0, "block": 1, "name": "BoneA"},
        {"index": 1, "block": 2, "name": "BoneB"},
        {"index": 2, "block": 3, "name": "BoneC"},
    ]
    assert len(skin["dismemberPartitions"]) == 2
    assert skin["partitionCount"] == 2
    assert len(skin["partitions"]) == 2
    first, second = skin["partitions"]
    assert first["vertexMap"] == [0, 1, 2, 3]
    assert first["vertexWeights"][1] == [0.5, 0.5, 0.0, 0.0]
    assert first["boneIndices"][1] == [0, 1, 0, 0]
    assert first["triangles"] == [[0, 1, 2], [1, 2, 3]]
    assert second["vertexWeights"][2] == [0.25, 0.25, 0.5, 0.0]
    assert second["triangles"] == [[0, 1, 2]]
    assert "bonesTruncated" not in skin

    unskinned = geometry["UnskinnedShape"]
    assert unskinned["hasSkin"] is False
    assert unskinned["skin"] is None


def test_engine_nif_scene_skin_bones_and_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _engine_for(tmp_path, monkeypatch, _skin_nif()) as engine:
        result = engine.nif_scene("Test/Skin.nif")
        truncated = engine.nif_scene(
            "Test/Skin.nif", max_bones=1, max_partitions=1
        )
    assert result["ok"] is True
    shapes = {shape["name"]: shape for shape in result["shapes"]}
    skinned = shapes["SkinnedShape"]
    assert skinned["hasSkin"] is True
    assert skinned["skin"]["boneCount"] == 3
    assert skinned["skin"]["bones"][0] == {
        "index": 0,
        "block": 1,
        "name": "BoneA",
    }
    assert shapes["UnskinnedShape"]["hasSkin"] is False
    assert shapes["UnskinnedShape"]["skin"] is None

    truncated_skin = {
        shape["name"]: shape for shape in truncated["shapes"]
    }["SkinnedShape"]["skin"]
    assert truncated_skin["bonesTruncated"] is True
    assert len(truncated_skin["bones"]) == 1
    assert truncated_skin["partitionsTruncated"] is True
    assert len(truncated_skin["partitions"]) == 1


def test_engine_nif_geometry_skin_truncates_vertices_bones_and_partitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _engine_for(tmp_path, monkeypatch, _skin_nif()) as engine:
        result = engine.nif_geometry(
            "Test/Skin.nif",
            include=["skin"],
            max_vertices=1,
            max_triangles=1,
            max_bones=1,
            max_partitions=1,
        )
    skinned = {shape["name"]: shape for shape in result["geometry"]}["SkinnedShape"]
    assert len(skinned["skinWeights"]) == 1
    assert len(skinned["skinBones"]) == 1
    assert skinned["verticesTruncated"] is True
    assert skinned["bonesTruncated"] is True
    assert skinned["skinTruncated"] is True

    skin = skinned["skin"]
    assert skin["boneCount"] == 3
    assert len(skin["bones"]) == 1
    assert skin["bonesTruncated"] is True
    assert skin["partitionCount"] == 2
    assert len(skin["partitions"]) == 1
    assert skin["partitionsTruncated"] is True
    assert skin["truncated"] is True

    partition = skin["partitions"][0]
    assert partition["vertexCount"] == 4
    assert len(partition["vertexMap"]) == 1
    assert len(partition["vertexWeights"]) == 1
    assert len(partition["boneIndices"]) == 1
    assert partition["verticesTruncated"] is True
    assert partition["triangleCount"] == 2
    assert len(partition["triangles"]) == 1
    assert partition["trianglesTruncated"] is True
    assert len(partition["bones"]) == 1
    assert partition["bonesTruncated"] is True
