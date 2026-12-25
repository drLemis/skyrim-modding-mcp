"""Tests for NAVM navmesh authoring, NAVI links, edits, and validation."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from typing import Any

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import EditingError, RawGroup, RawRecord

WRLD_FORM_ID = 0x01000900
NAVI_FORM_ID = 0x00012FB4


def _sub(signature: bytes, payload: bytes) -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


def _record(
    signature: bytes,
    form_id: int,
    payload: bytes,
    *,
    flags: int = 0,
    form_version: int = 44,
) -> bytes:
    header = struct.pack(
        "<4sIIIHHHH",
        signature,
        len(payload),
        flags,
        form_id,
        0,
        0,
        form_version,
        0,
    )
    return header + payload


def _simple(signature: bytes, form_id: int, editor_id: str) -> bytes:
    return _record(
        signature,
        form_id,
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00"),
    )


def _wrld_record(form_id: int, editor_id: str, name: str = "World") -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00") + _sub(
        b"FULL", name.encode("utf-8") + b"\x00"
    )
    return _record(b"WRLD", form_id, payload)


def _group(label: bytes, children: list[bytes], *, group_type: int = 0) -> bytes:
    blob = b"".join(children)
    header = (
        b"GRUP"
        + struct.pack("<I", 24 + len(blob))
        + label
        + struct.pack("<I", group_type)
        + b"\x00" * 8
    )
    return header + blob


def _count_records(blob: bytes) -> int:
    position = 0
    count = 0
    while position < len(blob):
        signature = blob[position : position + 4]
        size = struct.unpack_from("<I", blob, position + 4)[0]
        if signature == b"GRUP":
            count += _count_records(blob[position + 24 : position + size])
            position += size
        else:
            count += 1
            position += 24 + size
    return count


def _plugin_bytes(
    masters: list[str],
    groups: list[bytes],
    *,
    flags: int = 0,
    description: str = "Synthetic navmesh plugin",
) -> bytes:
    body = b"".join(groups)
    subrecords = _sub(
        b"HEDR", struct.pack("<fII", 1.71, _count_records(body), 0x1000)
    )
    for master in masters:
        subrecords += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        subrecords += _sub(b"DATA", b"\x00" * 8)
    subrecords += _sub(b"SNAM", description.encode("utf-8") + b"\x00")
    header = struct.pack(
        "<4sIIIHHHH",
        b"TES4",
        len(subrecords),
        flags,
        0,
        0,
        0,
        44,
        0,
    )
    return header + subrecords + body


def _nvmi_payload(
    navmesh: int,
    *,
    category: int = 64,
    center: tuple[float, float, float] = (0.0, 0.0, 0.0),
    edge_links: list[int] | None = None,
    preferred_links: list[int] | None = None,
    door_links: list[tuple[int, int]] | None = None,
    pathing_crc: int = 0xA5E9A03C,
    worldspace: int = 0,
    parent_cell: int | None = None,
    grid: tuple[int, int] | None = None,
) -> bytes:
    parts = [
        struct.pack("<IIfff", navmesh, category, *center),
        b"\x00\x00\x00\x00",
        struct.pack("<I", len(edge_links or [])),
    ]
    for item in edge_links or []:
        parts.append(struct.pack("<I", item))
    parts.append(struct.pack("<I", len(preferred_links or [])))
    for item in preferred_links or []:
        parts.append(struct.pack("<I", item))
    parts.append(struct.pack("<I", len(door_links or [])))
    for crc, ref in door_links or []:
        parts.append(struct.pack("<II", crc, ref))
    parts.append(b"\x00")
    parts.append(struct.pack("<II", pathing_crc, worldspace))
    if worldspace == 0:
        parts.append(struct.pack("<I", parent_cell or 0))
    else:
        assert grid is not None
        parts.append(struct.pack("<hh", grid[1], grid[0]))
    return b"".join(parts)


def _base_target(
    workspace: Path,
    name: str = "Navmesh.esp",
    *,
    masters: list[str] | None = None,
    extra_groups: list[bytes] | None = None,
    flags: int = 0,
) -> Path:
    target = workspace / name
    master_list = ["Skyrim.esm"] if masters is None else masters
    groups = [
        _group(
            b"WRLD",
            [
                _wrld_record(WRLD_FORM_ID, "TestWorld", "Test World"),
                _group(struct.pack("<I", WRLD_FORM_ID), [], group_type=1),
            ],
        )
    ]
    if extra_groups:
        groups.extend(extra_groups)
    target.write_bytes(_plugin_bytes(master_list, groups, flags=flags))
    return target


def _target_without_masters(workspace: Path, name: str = "NoMasters.esp") -> Path:
    target = workspace / name
    world_form_id = 0x00000900
    target.write_bytes(
        _plugin_bytes(
            [],
            [
                _group(
                    b"WRLD",
                    [
                        _wrld_record(world_form_id, "TestWorld", "Test World"),
                        _group(struct.pack("<I", world_form_id), [], group_type=1),
                    ],
                )
            ],
        )
    )
    return target


def _navi_override_record(payloads: list[tuple[bytes, bytes]]) -> bytes:
    return _record(b"NAVI", NAVI_FORM_ID, b"".join(_sub(sig, data) for sig, data in payloads))


def _add_interior_cell(
    target: Path, *, editor_id: str = "InteriorCell", name: str = "Interior"
) -> int:
    plan = editing.create_cell(target, name=name, editor_id=editor_id, apply=True)
    assert plan["status"] == "applied"
    return int(plan["rawFormId"])


def _add_exterior_cell(
    target: Path,
    *,
    editor_id: str = "ExteriorCell",
    grid: dict[str, int] | None = None,
    worldspace: str = "TestWorld",
) -> int:
    plan = editing.create_cell(
        target,
        name="Exterior Cell",
        editor_id=editor_id,
        worldspace=worldspace,
        grid=grid or {"x": 3, "y": -2, "flags": 1},
        apply=True,
    )
    assert plan["status"] == "applied"
    return int(plan["rawFormId"])


def _square_vertices(size: float = 100.0) -> list[list[float]]:
    return [[0.0, 0.0, 0.0], [size, 0.0, 0.0], [size, size, 0.0], [0.0, size, 0.0]]


def _square_triangles() -> list[dict[str, Any]]:
    return [{"vertices": [0, 1, 2]}, {"vertices": [0, 2, 3]}]


def _find_record_path(
    parsed: editing.ParsedPlugin, signature: bytes, raw_form_id: int
) -> tuple[RawRecord, list[RawGroup], list[Any], int] | None:
    def walk(children: Any, path: list[RawGroup]):
        for index, child in enumerate(children):
            if isinstance(child, RawGroup):
                found = walk(child.children, path + [child])
                if found is not None:
                    return found
            elif (
                isinstance(child, RawRecord)
                and child.signature == signature
                and child.form_id == raw_form_id
            ):
                return child, path, children, index
        return None

    return walk(parsed.children, [])


def _raw_subrecords(path: Path, form_id: int) -> list[tuple[bytes, bytes]]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        return [
            (
                bytes(record.subrecord_at(index).signature),
                bytes(record.subrecord_at(index).raw_bytes),
            )
            for index in range(record.subrecord_count())
        ]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(path))
    return path


@pytest.fixture
def workspace(home: Path) -> Path:
    path = home / "workspace"
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_interior_navmesh_create_preview_apply_reopens_and_links_cell(
    home: Path, workspace: Path
) -> None:
    target = _base_target(workspace)
    cell_raw = _add_interior_cell(target)
    before = target.read_bytes()

    plan = editing.create_navmesh(
        "Navmesh.esp",
        cell="InteriorCell",
        editor_id="TestInteriorNavmesh",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
        door_triangles=[
            {"triangle": 0, "door": "Skyrim.esm:0x00012345"},
        ],
        cover_triangles=[1],
        base_objects=["Skyrim.esm:0x00012346"],
        preferred_connectors=[0, 1],
        non_connectors=[2],
        grid_divisor=2,
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "navmesh_create"
    assert plan["signature"] == "NAVM"
    assert plan["formId"] == "0x01000801"
    assert plan["rawFormId"] == 0x01000801
    assert plan["editorId"] == "TestInteriorNavmesh"
    assert plan["cell"]["formId"] == f"0x{cell_raw:08X}"
    assert plan["cell"]["editorId"] == "InteriorCell"
    assert plan["cell"]["interior"] is True
    assert plan["pathingCell"]["interior"] is True
    assert plan["pathingCell"]["parentCell"] == cell_raw
    assert plan["pathingCell"]["crc"] == editing.DEFAULT_PATHING_CRC
    assert plan["verticesCount"] == 4
    assert plan["trianglesCount"] == 2
    assert plan["edgeLinksCount"] == 0
    assert plan["doorTrianglesCount"] == 1
    assert plan["coverTrianglesCount"] == 1
    assert plan["baseObjects"] == ["0x00012346"]
    assert plan["preferredConnectors"] == [0, 1]
    assert plan["nonConnectors"] == [2]
    assert plan["gridDivisor"] == 2
    assert plan["geometry"]["gridCellCount"] == 4
    assert plan["geometry"]["gridTriangleReferences"] == 2
    assert plan["navi"]["action"] == "created"
    assert plan["navi"]["formId"] == "0x00012FB4"
    assert plan["navi"]["origin"] == "Skyrim.esm"
    assert plan["navi"]["entryCountAfter"] == 1
    assert plan["verification"]["reopenedWith"] == "bethkit"
    assert plan["verification"]["recordFound"] is True
    assert plan["verification"]["rawSubrecordsVerified"] is True
    assert plan["verification"]["placementVerified"] is True
    assert plan["verification"]["cellLinkVerified"] is True
    assert plan["verification"]["naviEntriesVerified"] is True
    assert plan["verification"]["schemaDecoded"] is True
    assert plan["preview"]["helpers"]["plugin_records"]["available"] is True
    assert "Create NAVM 0x01000801" in plan["preview"]["summary"]
    assert target.read_bytes() == before
    assert editing.list_plans()[0]["status"] == "pending"

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert applied["backupId"]

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    found = _find_record_path(parsed, b"NAVM", 0x01000801)
    assert found is not None
    record, ancestors, _parent, _index = found
    cell_label = struct.pack("<I", cell_raw)
    assert [(group.group_type, group.label) for group in ancestors[-2:]] == [
        (6, cell_label),
        (9, cell_label),
    ]
    subrecords = dict(_raw_subrecords(target, 0x01000801))
    assert set(subrecords) == {b"EDID", b"NVNM", b"PNAM", b"ONAM", b"NNAM"}
    assert subrecords[b"EDID"] == b"TestInteriorNavmesh\x00"
    assert subrecords[b"ONAM"] == struct.pack("<I", 0x00012346)
    assert subrecords[b"PNAM"] == struct.pack("<HH", 0, 1)
    assert subrecords[b"NNAM"] == struct.pack("<H", 2)
    nvnm = editing.parse_nvnm_payload(subrecords[b"NVNM"])
    assert nvnm["version"] == 12
    assert nvnm["worldspace"] == 0
    assert nvnm["parentCell"] == cell_raw
    assert nvnm["vertices"] == _square_vertices()
    assert nvnm["triangles"][0]["vertices"] == [0, 1, 2]
    assert nvnm["doorTriangles"][0]["triangle"] == 0
    assert nvnm["doorTriangles"][0]["door"] == 0x00012345
    assert nvnm["coverTriangles"] == [1]
    assert nvnm["gridDivisor"] == 2
    assert sorted(item for cell in nvnm["gridCells"] for item in cell) == [0, 1]

    navi_records = _raw_subrecords(target, NAVI_FORM_ID)
    assert navi_records[0] == (b"NVER", struct.pack("<I", 12))
    assert b"NVMI" in [sig for sig, _ in navi_records]
    # Verify via the public parser and bethkit snapshot helper.
    navi_parsed = editing.parse_nvnm_payload(subrecords[b"NVNM"])
    assert navi_parsed["parentCell"] == cell_raw
    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        navi_record = plugin.find_record(NAVI_FORM_ID)
        assert navi_record is not None
        assert bytes(navi_record.signature) == b"NAVI"
        assert bytes(navi_record.subrecord_at(0).signature) == b"NVER"
        assert bytes(navi_record.subrecord_at(1).signature) == b"NVMI"


def test_exterior_navmesh_create_merges_existing_navi_and_links_worldspace(
    home: Path, workspace: Path
) -> None:
    existing_nvmi = _nvmi_payload(
        0x00012345,
        category=64,
        grid=(0, 0),
        worldspace=0x01000900,
    )
    navi = _navi_override_record(
        [
            (b"NVER", struct.pack("<I", 12)),
            (b"NVMI", existing_nvmi),
            (b"NVPP", b"\x00" * 24),
        ]
    )
    target = _base_target(
        workspace, extra_groups=[_group(b"NAVI", [navi])]
    )
    cell_raw = _add_exterior_cell(target, grid={"x": 3, "y": -2, "flags": 1})
    before = target.read_bytes()

    plan = editing.create_navmesh(
        "Navmesh.esp",
        cell="ExteriorCell",
        editor_id="ExteriorNavmesh",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["pathingCell"]["interior"] is False
    assert plan["pathingCell"]["parentWorldspaceFormId"] == "0x01000900"
    assert plan["pathingCell"]["grid"] == {"x": 3, "y": -2}
    assert plan["pathingCell"]["parent"] == struct.pack("<hh", -2, 3).hex()
    assert plan["navi"]["action"] == "merged"
    assert plan["navi"]["entryCountBefore"] == 1
    assert plan["navi"]["entryCountAfter"] == 2
    assert plan["navi"]["preservedNVPP"] is True
    assert "NVPP" in plan["navi"]["preservedSubrecords"]
    assert plan["verification"]["worldspaceLinkVerified"] is True
    assert plan["verification"]["naviEntryCount"] == 2
    assert target.read_bytes() == before

    editing.apply_plan(plan["planId"])
    subrecords = dict(_raw_subrecords(target, 0x01000801))
    nvnm = editing.parse_nvnm_payload(subrecords[b"NVNM"])
    assert nvnm["worldspace"] == WRLD_FORM_ID
    assert nvnm["grid"] == {"x": 3, "y": -2}
    assert nvnm["parentCell"] is None
    navi_subs = _raw_subrecords(target, NAVI_FORM_ID)
    assert [sig for sig, _ in navi_subs] == [b"NVER", b"NVMI", b"NVMI", b"NVPP"]
    assert navi_subs[1][1] == existing_nvmi
    assert navi_subs[3] == (b"NVPP", b"\x00" * 24)
    # New entry follows the existing entry and matches the exterior cell grid.
    new_entry_payload = navi_subs[2][1]
    assert struct.unpack_from("<I", new_entry_payload, 0)[0] == 0x01000801
    assert struct.unpack_from("<I", new_entry_payload, len(new_entry_payload) - 12)[0] == editing.DEFAULT_PATHING_CRC
    assert struct.unpack_from("<I", new_entry_payload, len(new_entry_payload) - 8)[0] == WRLD_FORM_ID
    assert struct.unpack_from("<hh", new_entry_payload, len(new_entry_payload) - 4) == (-2, 3)


def test_plan_symbols_two_navmeshes_adjacency_and_edit(
    home: Path, workspace: Path
) -> None:
    target = _base_target(workspace)
    before = target.read_bytes()

    cell_preview = editing.create_cell(
        "Navmesh.esp",
        name="Interior",
        editor_id="InteriorCell",
        symbol="$cell",
    )
    plan_id = cell_preview["planId"]
    first = editing.create_navmesh(
        "Navmesh.esp",
        cell="$cell",
        editor_id="NavOne",
        symbol="$nav1",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
        plan_id=plan_id,
    )
    assert first["status"] == "pending"
    second = editing.create_navmesh(
        "Navmesh.esp",
        cell="$cell",
        editor_id="NavTwo",
        symbol="$nav2",
        vertices=[[200.0, 0.0, 0.0], [300.0, 0.0, 0.0], [300.0, 100.0, 0.0]],
        triangles=[{"vertices": [0, 1, 2], "edges": [0, -1, -1]}],
        edge_links=[{"type": 2, "navmesh": "$nav1", "triangle": 0}],
        plan_id=plan_id,
    )
    assert second["status"] == "pending"
    assert second["edgeLinksCount"] == 1
    assert second["geometry"]["edgeLinks"][0]["navmesh"] == first["rawFormId"]
    assert second["navi"]["entryCountAfter"] == 2
    assert target.read_bytes() == before
    assert editing.list_plans()[0]["status"] == "pending"

    applied = editing.apply_plan(plan_id)
    assert applied["status"] == "applied"
    nav1_raw = first["rawFormId"]
    nav2_raw = second["rawFormId"]
    assert nav1_raw == 0x01000801
    assert nav2_raw == 0x01000802
    nav2_nvnm = editing.parse_nvnm_payload(
        dict(_raw_subrecords(target, nav2_raw))[b"NVNM"]
    )
    assert nav2_nvnm["edgeLinks"][0]["navmesh"] == nav1_raw
    assert nav2_nvnm["triangles"][0]["edges"] == [0, -1, -1]
    assert nav2_nvnm["triangles"][0]["flags"] & 0x0001

    after_apply = target.read_bytes()
    edit_preview = editing.edit_navmesh(
        "Navmesh.esp",
        record="NavOne",
        edge_links=[{"type": 2, "navmesh": "NavTwo", "triangle": 0}],
        preferred_edge_links=["NavTwo"],
    )
    assert edit_preview["ok"] is True
    assert edit_preview["status"] == "pending"
    assert edit_preview["changed"] is True
    assert edit_preview["edgeLinksCount"] == 1
    assert edit_preview["geometry"]["edgeLinks"][0]["navmesh"] == nav2_raw
    assert edit_preview["navi"]["entryReplaced"] is True
    assert edit_preview["navi"]["entryCountAfter"] == 2
    assert edit_preview["verification"]["naviEntriesVerified"] is True
    assert target.read_bytes() == after_apply

    editing.apply_plan(edit_preview["planId"])
    nav1_nvnm = editing.parse_nvnm_payload(
        dict(_raw_subrecords(target, nav1_raw))[b"NVNM"]
    )
    assert nav1_nvnm["edgeLinks"][0]["navmesh"] == nav2_raw
    assert nav1_nvnm["edgeLinks"][0]["triangle"] == 0
    # The NAVI entry for NavOne now records the NavTwo edge and preferred link.
    navi_subs = _raw_subrecords(target, NAVI_FORM_ID)
    nvmi_payloads = [payload for sig, payload in navi_subs if sig == b"NVMI"]
    matching = [
        payload
        for payload in nvmi_payloads
        if struct.unpack_from("<I", payload, 0)[0] == nav1_raw
    ]
    assert len(matching) == 1
    parsed_entry = matching[0]
    # Header is 24 bytes, followed by edge count, one edge, preferred count, one preferred.
    assert struct.unpack_from("<I", parsed_entry, 24)[0] == 1
    assert struct.unpack_from("<I", parsed_entry, 28)[0] == nav2_raw
    assert struct.unpack_from("<I", parsed_entry, 32)[0] == 1
    assert struct.unpack_from("<I", parsed_entry, 36)[0] == nav2_raw


def test_navmesh_edit_vertices_triangles_adjacency_metadata_and_targeted_updates(
    home: Path, workspace: Path
) -> None:
    target = _base_target(workspace)
    cell_raw = _add_interior_cell(target)
    first = editing.create_navmesh(
        "Navmesh.esp",
        cell="InteriorCell",
        editor_id="EditNav",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
        apply=True,
    )
    second = editing.create_navmesh(
        "Navmesh.esp",
        cell="InteriorCell",
        editor_id="LinkNav",
        vertices=[[200.0, 0.0, 0.0], [300.0, 0.0, 0.0], [300.0, 100.0, 0.0]],
        triangles=[{"vertices": [0, 1, 2]}],
        apply=True,
    )
    assert first["status"] == "applied"
    assert second["status"] == "applied"
    nav_raw = first["rawFormId"]
    link_raw = second["rawFormId"]
    before = target.read_bytes()

    new_verts = [[0.0, 0.0, 5.0], [120.0, 0.0, 5.0], [120.0, 120.0, 5.0], [0.0, 120.0, 5.0]]
    new_tris = [
        {"vertices": [0, 1, 2], "edges": [0, -1, -1], "cover_flags": 3},
        {"vertices": [0, 2, 3]},
    ]
    preview = editing.edit_navmesh(
        "Navmesh.esp",
        record=nav_raw,
        vertices=new_verts,
        triangles=new_tris,
        edge_links=[{"type": 1, "navmesh": "LinkNav", "triangle": 0}],
        grid_divisor=1,
        pathing_crc=0x11223344,
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["changed"] is True
    assert preview["geometry"]["vertices"][0]["z"] == pytest.approx(5.0)
    assert preview["geometry"]["triangles"][0]["flags"] & 0x0001
    assert preview["geometry"]["triangles"][0]["coverFlags"] == 3
    assert preview["geometry"]["edgeLinkCount"] == 1
    assert preview["geometry"]["edgeLinks"][0]["navmesh"] == link_raw
    assert preview["pathingCell"]["crc"] == 0x11223344
    assert preview["verification"]["cellLinkVerified"] is True
    assert preview["verification"]["naviEntriesVerified"] is True
    assert target.read_bytes() == before

    editing.apply_plan(preview["planId"])
    nvnm = editing.parse_nvnm_payload(
        dict(_raw_subrecords(target, nav_raw))[b"NVNM"]
    )
    assert nvnm["vertices"] == new_verts
    assert nvnm["triangles"][0]["coverFlags"] == 3
    assert nvnm["edgeLinks"][0]["navmesh"] == link_raw
    assert nvnm["pathingCrc"] == 0x11223344
    assert nvnm["gridCells"] == [[0, 1]]

    after_first_edit = target.read_bytes()
    targeted = editing.edit_navmesh(
        "Navmesh.esp",
        cell=cell_raw,
        record=nav_raw,
        vertex_updates=[{"index": 0, "x": 1.0, "y": 2.0, "z": 3.0}],
        triangle_updates=[
            {"index": 0, "edges": [-1, -1, -1], "cover_flags": 9},
            {"index": 1, "flags": 0x0040},
        ],
    )
    assert targeted["ok"] is True
    assert targeted["status"] == "pending"
    assert targeted["changed"] is True
    assert targeted["geometry"]["vertices"][0] == {
        "x": pytest.approx(1.0),
        "y": pytest.approx(2.0),
        "z": pytest.approx(3.0),
    }
    assert targeted["geometry"]["triangles"][0]["flags"] == 0
    assert targeted["geometry"]["triangles"][0]["coverFlags"] == 9
    assert targeted["geometry"]["triangles"][1]["flags"] == 0x0040
    assert target.read_bytes() == after_first_edit
    editing.apply_plan(targeted["planId"])
    final_nvnm = editing.parse_nvnm_payload(
        dict(_raw_subrecords(target, nav_raw))[b"NVNM"]
    )
    assert final_nvnm["vertices"][0][:3] == [1.0, 2.0, 3.0]
    assert final_nvnm["triangles"][0]["edges"] == [-1, -1, -1]
    assert final_nvnm["triangles"][0]["flags"] == 0
    assert final_nvnm["triangles"][0]["coverFlags"] == 9


def test_navmesh_invalid_topology_and_missing_links_fail_before_writing(
    home: Path, workspace: Path
) -> None:
    target = _base_target(workspace)
    _add_interior_cell(target, editor_id="InteriorCell")
    _add_interior_cell(target, editor_id="EmptyCell", name="Empty")
    existing = editing.create_navmesh(
        "Navmesh.esp",
        cell="InteriorCell",
        editor_id="ExistingNav",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
        apply=True,
    )
    existing_raw = existing["rawFormId"]
    before = target.read_bytes()

    def expect_error(code: str, **kwargs: Any) -> None:
        with pytest.raises(EditingError) as exc_info:
            editing.create_navmesh("Navmesh.esp", **kwargs)
        assert exc_info.value.code == code
        assert target.read_bytes() == before

    expect_error(
        "invalid_vertices",
        cell="InteriorCell",
        vertices=[[0.0, 0.0, float("nan")], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]],
        triangles=[{"vertices": [0, 1, 2]}],
    )
    expect_error(
        "invalid_triangle_index",
        cell="InteriorCell",
        vertices=_square_vertices(),
        triangles=[{"vertices": [0, 1, 9]}],
    )
    expect_error(
        "degenerate_triangle",
        cell="InteriorCell",
        vertices=[[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [2.0, 0.0, 0.0]],
        triangles=[{"vertices": [0, 1, 2]}],
    )
    expect_error(
        "degenerate_triangle",
        cell="InteriorCell",
        vertices=_square_vertices(),
        triangles=[{"vertices": [0, 1, 1]}],
    )
    expect_error(
        "invalid_edge_link_index",
        cell="InteriorCell",
        vertices=_square_vertices(),
        triangles=[{"vertices": [0, 1, 2], "edges": [0, -1, -1]}],
    )
    expect_error(
        "invalid_edge_link_triangle",
        cell="InteriorCell",
        vertices=_square_vertices(),
        triangles=[{"vertices": [0, 1, 2]}],
        edge_links=[{"type": 0, "navmesh": "ExistingNav", "triangle": 5}],
    )
    expect_error(
        "reference_not_found",
        cell="InteriorCell",
        vertices=_square_vertices(),
        triangles=[{"vertices": [0, 1, 2]}],
        edge_links=[{"type": 0, "navmesh": "MissingNav", "triangle": 0}],
    )
    expect_error(
        "unknown_symbol",
        cell="InteriorCell",
        vertices=_square_vertices(),
        triangles=[{"vertices": [0, 1, 2]}],
        edge_links=[{"type": 0, "navmesh": "$missing", "triangle": 0}],
    )
    expect_error(
        "reference_not_found",
        cell="MissingCell",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
    )
    expect_error(
        "invalid_reference_type",
        cell="TestWorld",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
    )
    expect_error(
        "invalid_door_triangle",
        cell="InteriorCell",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
        door_triangles=[{"triangle": 9, "door": "Skyrim.esm:0x00012345"}],
    )
    expect_error(
        "invalid_cover_triangle",
        cell="InteriorCell",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
        cover_triangles=[9],
    )
    expect_error(
        "invalid_connector",
        cell="InteriorCell",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
        preferred_connectors=[9],
    )
    expect_error(
        "invalid_grid",
        cell="InteriorCell",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
        grid_divisor=2,
        grid_cells=[[0], [1]],
    )
    expect_error(
        "invalid_grid",
        cell="InteriorCell",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
        grid_divisor=1,
        grid_cells=[[7]],
    )

    # Edit errors fail before writing and preserve the original plugin bytes.
    with pytest.raises(EditingError) as exc_info:
        editing.edit_navmesh(
            "Navmesh.esp",
            record="MissingNav",
            vertices=_square_vertices(),
        )
    assert exc_info.value.code == "reference_not_found"
    assert target.read_bytes() == before

    with pytest.raises(EditingError) as exc_info:
        editing.edit_navmesh("Navmesh.esp", cell="EmptyCell", vertices=_square_vertices())
    assert exc_info.value.code == "navmesh_not_found"
    assert target.read_bytes() == before

    with pytest.raises(EditingError) as exc_info:
        editing.edit_navmesh(
            "Navmesh.esp",
            record=existing_raw,
            triangle_updates=[{"index": 0, "vertices": [0, 1, 9]}],
        )
    assert exc_info.value.code == "invalid_triangle_index"
    assert target.read_bytes() == before

    with pytest.raises(EditingError) as exc_info:
        editing.edit_navmesh(
            "Navmesh.esp",
            record=existing_raw,
            vertex_updates=[{"index": 9, "position": [0.0, 0.0, 0.0]}],
        )
    assert exc_info.value.code == "invalid_triangle_index"
    assert target.read_bytes() == before

    with pytest.raises(EditingError) as exc_info:
        editing.edit_navmesh(
            "Navmesh.esp",
            record=existing_raw,
            vertices=[[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [2.0, 0.0, 0.0]],
        )
    assert exc_info.value.code == "degenerate_triangle"
    assert target.read_bytes() == before

    with pytest.raises(EditingError) as exc_info:
        editing.edit_navmesh(
            "Navmesh.esp",
            record=existing_raw,
            edge_links=[],
            triangles=[{"vertices": [0, 1, 2], "edges": [0, -1, -1]}],
        )
    assert exc_info.value.code == "invalid_edge_link_index"
    assert target.read_bytes() == before

    with pytest.raises(EditingError) as exc_info:
        editing.edit_navmesh(
            "Navmesh.esp",
            record=existing_raw,
            edge_links=[{"type": 0, "navmesh": "MissingNav", "triangle": 0}],
        )
    assert exc_info.value.code == "reference_not_found"
    assert target.read_bytes() == before


def test_navmesh_large_nvnm_uses_extended_subrecord(
    home: Path, workspace: Path
) -> None:
    target = _base_target(workspace)
    _add_interior_cell(target)
    vertices = [
        [float(column), float(row), 0.0,]
        for row in range(55)
        for column in range(100)
    ]
    triangles = [
        {"vertices": [0, 1, 100]},
        {"vertices": [1, 101, 100]},
        {"vertices": [100, 101, 200]},
    ]
    plan = editing.create_navmesh(
        "Navmesh.esp",
        cell="InteriorCell",
        editor_id="LargeNav",
        vertices=vertices,
        triangles=triangles,
    )
    assert plan["ok"] is True
    assert plan["nvnmBytes"] > 0xFFFF
    assert plan["extendedNvnm"] is True
    assert plan["verification"]["extendedNvnm"] is True
    assert plan["verification"]["geometryVerified"] is True
    editing.apply_plan(plan["planId"])

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    found = _find_record_path(parsed, b"NAVM", plan["rawFormId"])
    assert found is not None
    record = found[0]
    # Raw record bytes contain the XXXX extended subrecord marker before NVNM.
    assert b"XXXX" in record.data
    assert record.data.find(b"XXXX") < record.data.find(b"NVNM")
    subrecords = dict(_raw_subrecords(target, plan["rawFormId"]))
    assert len(subrecords[b"NVNM"]) > 0xFFFF
    nvnm = editing.parse_nvnm_payload(subrecords[b"NVNM"])
    assert len(nvnm["vertices"]) == 5500
    assert nvnm["vertices"][0] == [0.0, 0.0, 0.0]
    assert nvnm["vertices"][-1] == [99.0, 54.0, 0.0]
    assert len(nvnm["triangles"]) == 3
    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        record_bk = plugin.find_record(plan["rawFormId"])
        assert record_bk is not None
        nvnm_bk = next(
            bytes(record_bk.subrecord_at(i).raw_bytes)
            for i in range(record_bk.subrecord_count())
            if bytes(record_bk.subrecord_at(i).signature) == b"NVNM"
        )
        assert nvnm_bk == subrecords[b"NVNM"]


def test_navmesh_adds_required_master_and_remaps_self_slots(
    home: Path, workspace: Path
) -> None:
    target = _target_without_masters(workspace)
    cell_plan = editing.create_cell(
        target,
        name="Exterior Cell",
        editor_id="ExteriorCell",
        worldspace="TestWorld",
        grid={"x": 1, "y": 2},
        apply=True,
    )
    assert cell_plan["status"] == "applied"
    assert cell_plan["mastersAfter"] == []

    plan = editing.create_navmesh(
        "NoMasters.esp",
        cell="ExteriorCell",
        editor_id="MasteredNav",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
    )
    assert plan["ok"] is True
    assert plan["mastersBefore"] == []
    assert plan["mastersAfter"] == ["Skyrim.esm"]
    assert plan["addedMasters"] == ["Skyrim.esm"]
    assert {item["signature"] for item in plan["remappedSelfRecords"]} >= {"WRLD", "CELL"}
    assert plan["formId"] == "0x01000801"
    assert plan["navi"]["action"] == "created"
    assert plan["navi"]["formId"] == "0x00012FB4"
    assert plan["verification"]["worldspaceLinkVerified"] is True
    editing.apply_plan(plan["planId"])

    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        assert list(plugin.masters) == ["Skyrim.esm"]
        assert plugin.find_record(WRLD_FORM_ID) is not None
        assert plugin.find_record(0x01000800) is not None
        navm = plugin.find_record(0x01000801)
        assert navm is not None and bytes(navm.signature) == b"NAVM"
        navi = plugin.find_record(NAVI_FORM_ID)
        assert navi is not None and bytes(navi.signature) == b"NAVI"
    nvnm = editing.parse_nvnm_payload(
        dict(_raw_subrecords(target, 0x01000801))[b"NVNM"]
    )
    assert nvnm["worldspace"] == WRLD_FORM_ID
    assert nvnm["grid"] == {"x": 1, "y": 2}


def test_navmesh_form_id_rules_for_light_plugin(
    home: Path, workspace: Path
) -> None:
    target = _base_target(workspace, "LightNav.esp", flags=0x00000200)
    _add_interior_cell(target)
    before = target.read_bytes()

    with pytest.raises(EditingError) as exc_info:
        editing.create_navmesh(
            "LightNav.esp",
            cell="InteriorCell",
            form_id=0x1000,
            vertices=_square_vertices(),
            triangles=_square_triangles(),
        )
    assert exc_info.value.code == "light_form_id_out_of_range"
    assert target.read_bytes() == before

    with pytest.raises(EditingError) as exc_info:
        editing.create_navmesh(
            "LightNav.esp",
            cell="InteriorCell",
            form_id=0x500,
            vertices=_square_vertices(),
            triangles=_square_triangles(),
        )
    assert exc_info.value.code == "light_form_id_out_of_range"
    assert target.read_bytes() == before

    plan = editing.create_navmesh(
        "LightNav.esp",
        cell="InteriorCell",
        form_id=0x801,
        vertices=_square_vertices(),
        triangles=_square_triangles(),
    )
    assert plan["ok"] is True
    assert plan["formId"] == "0x01000801"
    assert plan["status"] == "pending"
    assert target.read_bytes() == before


def test_mcp_navmesh_tools_preview_and_apply(
    home: Path, workspace: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import navmesh as tool_module

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_navmesh_create" in tools
    assert "skyrim_navmesh_edit" in tools

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, Any] = {}

        def tool(self, annotations=None):
            def decorate(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    class FakeEngine:
        def _resolve_identity(self, query: Any) -> Any:
            raise RuntimeError("index unavailable")

    fake_engine = FakeEngine()

    def call(ctx: Any, fn: Any) -> Any:
        return fn(fake_engine)

    fake = FakeMCP()
    tool_module.register(fake, call, object(), object())

    target = _base_target(workspace, "McpNavmesh.esp")
    cell_raw = _add_interior_cell(target)
    before = target.read_bytes()

    preview = fake.tools["skyrim_navmesh_create"](
        None,
        "McpNavmesh.esp",
        cell=cell_raw,
        vertices=_square_vertices(),
        triangles=_square_triangles(),
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "navmesh_create"
    assert preview["formId"] == "0x01000801"
    assert target.read_bytes() == before

    refused = fake.tools["skyrim_navmesh_create"](
        None,
        "McpNavmesh.esp",
        cell="MissingCell",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "reference_not_found"

    applied = fake.tools["skyrim_navmesh_create"](
        None,
        "McpNavmesh.esp",
        cell="InteriorCell",
        vertices=_square_vertices(),
        triangles=_square_triangles(),
        apply=True,
    )
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    nav_raw = applied["rawFormId"]

    edit_preview = fake.tools["skyrim_navmesh_edit"](
        None,
        "McpNavmesh.esp",
        record=nav_raw,
        vertex_updates=[{"index": 0, "position": [5.0, 5.0, 5.0]}],
    )
    assert edit_preview["ok"] is True
    assert edit_preview["status"] == "pending"
    assert edit_preview["action"] == "navmesh_edit"
    assert edit_preview["changed"] is True
    assert edit_preview["geometry"]["vertices"][0]["x"] == pytest.approx(5.0)

    edit_applied = fake.tools["skyrim_navmesh_edit"](
        None,
        "McpNavmesh.esp",
        cell=cell_raw,
        triangle_updates=[{"index": 0, "cover_flags": 4}],
        apply=True,
    )
    assert edit_applied["ok"] is True
    assert edit_applied["status"] == "applied"
    nvnm = editing.parse_nvnm_payload(
        dict(_raw_subrecords(target, nav_raw))[b"NVNM"]
    )
    assert nvnm["triangles"][0]["coverFlags"] == 4
