"""Tests for reference placement in interior and exterior cells."""

from __future__ import annotations

import asyncio
import math
import struct
from pathlib import Path

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import EditingError, RawGroup, RawRecord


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
    return _record(signature, form_id, _sub(b"EDID", editor_id.encode("utf-8") + b"\x00"))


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
) -> bytes:
    body = b"".join(groups)
    record_count = _count_records(body)
    subrecords = _sub(b"HEDR", struct.pack("<fII", 1.71, record_count, 0x1000))
    for master in masters:
        subrecords += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        subrecords += _sub(b"DATA", b"\x00" * 8)
    subrecords += _sub(b"SNAM", b"Synthetic plugin\x00")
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


def _bases_groups() -> list[bytes]:
    return [
        _group(b"STAT", [_simple(b"STAT", 0x01000900, "TestStat")]),
        _group(b"FACT", [_simple(b"FACT", 0x01000901, "TestFaction")]),
        _group(b"NPC_", [_simple(b"NPC_", 0x01000902, "TestNpc")]),
        _group(b"KEYM", [_simple(b"KEYM", 0x01000903, "TestKey")]),
        _group(
            b"WRLD",
            [_wrld_record(0x01000904, "TestWorld", "Test World")],
        ),
    ]


def _target_with_bases(workspace: Path, name: str = "RefTarget.esp") -> Path:
    target = workspace / name
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], _bases_groups()))
    return target


def _find_record_path(
    parsed: editing.ParsedPlugin,
    raw_form_id: int,
    signature: bytes,
) -> tuple[RawRecord, list[RawGroup], list[object], int]:
    def walk(children, path):
        for index, child in enumerate(children):
            if isinstance(child, RawGroup):
                found = walk(child.children, path + [child])
                if found is not None:
                    return found
            elif (
                isinstance(child, RawRecord)
                and child.form_id == raw_form_id
                and child.signature == signature
            ):
                return child, path, children, index
        return None

    found = walk(parsed.children, [])
    assert found is not None
    return found


def _find_cell_children(
    parent_children: list[object], record_index: int, cell_raw_form_id: int
) -> RawGroup:
    label = struct.pack("<I", cell_raw_form_id)
    match = next(
        (
            child
            for child in parent_children[record_index + 1 :]
            if isinstance(child, RawGroup)
            and child.group_type == 6
            and child.label == label
        ),
        None,
    )
    assert match is not None
    return match


def _child_group(
    children_group: RawGroup, cell_raw_form_id: int, group_type: int
) -> RawGroup:
    label = struct.pack("<I", cell_raw_form_id)
    match = next(
        (
            child
            for child in children_group.children
            if isinstance(child, RawGroup)
            and child.group_type == group_type
            and child.label == label
        ),
        None,
    )
    assert match is not None
    return match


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


def _snapshot(path: Path, form_id: int) -> bk.RecordSnapshot:
    catalog = bk.SchemaCatalog.embedded()
    package = catalog.package(bk.Game.SKYRIM_SE)
    context = bk.SemanticContext(package)
    try:
        with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
            record = plugin.find_record(form_id)
            assert record is not None
            return context.snapshot(record, localized=plugin.is_localized)
    finally:
        context.close()
        package.close()
        catalog.close()


def _field_value(snapshot: bk.RecordSnapshot, path: str):
    missing = object()

    def walk_value(value):
        if value.kind == "struct":
            for child in value.fields:
                if child.path == path or child.value.schema_path == path:
                    return child.value.value
                if child.value.kind in ("struct", "array"):
                    found = walk_value(child.value)
                    if found is not missing:
                        return found
        elif value.kind == "array":
            for item in value.items:
                if getattr(item, "schema_path", None) == path:
                    return item.value
                found = walk_value(item)
                if found is not missing:
                    return found
        return missing

    for field in snapshot.fields:
        if field.path == path or field.value.schema_path == path:
            if field.value.kind == "struct":
                return {child.name: child.value.value for child in field.value.fields}
            if field.value.kind == "array":
                return [
                    {child.name: child.value.value for child in field.value.fields}
                    for item in field.value.items
                ]
            return field.value.value
        found = walk_value(field.value)
        if found is not missing:
            return found
    raise AssertionError(f"field path not found: {path}")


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


def test_interior_reference_preview_apply_fields_and_persistent_group(
    home: Path, workspace: Path
) -> None:
    target = _target_with_bases(workspace, "InteriorRefTarget.esp")
    cell_plan = editing.create_cell(
        "InteriorRefTarget.esp",
        name="Test Cell",
        editor_id="TestCell",
        apply=True,
    )
    assert cell_plan["status"] == "applied"
    assert cell_plan["formId"] == "0x01000800"
    before = target.read_bytes()

    plan = editing.place_reference(
        "InteriorRefTarget.esp",
        base="TestStat",
        cell="TestCell",
        position={"x": 10.0, "y": 20.5, "z": -30.25},
        rotation=[0.0, 0.0, math.pi / 2],
        scale=1.5,
        persistent=True,
        owner="TestFaction",
        faction_rank=2,
        lock={"level": 25, "key": "TestKey", "flags": 4},
        editor_id="PlacedRef",
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "place_reference"
    assert plan["signature"] == "REFR"
    assert plan["formId"] == "0x01000801"
    assert plan["rawFormId"] == 0x01000801
    assert plan["editorId"] == "PlacedRef"
    assert plan["persistent"] is True
    assert plan["flags"] == 0x400
    assert plan["position"] == {"x": 10.0, "y": 20.5, "z": -30.25}
    assert plan["coordinates"] == {"x": 10.0, "y": 20.5, "z": -30.25}
    assert plan["rotation"] == {"x": 0.0, "y": 0.0, "z": math.pi / 2}
    assert plan["scale"] == 1.5
    assert plan["base"]["formId"] == "0x01000900"
    assert plan["base"]["signature"] == "STAT"
    assert plan["base"]["recordSignature"] == "REFR"
    assert plan["cell"]["formId"] == "0x01000800"
    assert plan["cell"]["editorId"] == "TestCell"
    assert plan["cell"]["interior"] is True
    assert plan["owner"]["formId"] == "0x01000901"
    assert plan["factionRank"] == 2
    assert plan["lock"]["level"] == 25
    assert plan["lock"]["flags"] == 4
    assert plan["lock"]["key"]["formId"] == "0x01000903"
    assert plan["groupStructure"]["cellChildren"]["groupType"] == 6
    assert plan["groupStructure"]["cellChildren"]["labelFormId"] == "0x01000800"
    assert plan["groupStructure"]["cellChildren"]["labelHex"] == "00080001"
    assert plan["groupStructure"]["targetGroup"]["groupType"] == 8
    assert plan["groupStructure"]["targetGroup"]["labelHex"] == "00080001"
    assert plan["referenceGroup"]["groupType"] == 8
    verification = plan["verification"]
    assert verification["reopenedWith"] == "bethkit"
    assert verification["recordFound"] is True
    assert verification["baseVerified"] is True
    assert verification["positionVerified"] is True
    assert verification["rotationVerified"] is True
    assert verification["scaleVerified"] is True
    assert verification["flagsVerified"] is True
    assert verification["groupPlacementVerified"] is True
    assert verification["schemaValidated"] is True
    assert plan["preview"]["helpers"]["plugin_records"]["available"] is True
    assert "type 8 persistent children group" in plan["preview"]["summary"]
    assert plan["referencePlace"] == plan["reference"]
    assert target.read_bytes() == before
    assert editing.list_plans()[0]["status"] == "pending"

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert applied["backupId"]
    stored_report = applied.get("referencePlace") or (
        applied.get("metadata") or {}
    ).get("referencePlace")
    assert stored_report["action"] == "place_reference"

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    cell_record, cell_ancestors, cell_parent, cell_index = _find_record_path(
        parsed, 0x01000800, b"CELL"
    )
    assert cell_record.signature == b"CELL"
    assert [(group.group_type, group.label) for group in cell_ancestors] == [
        (0, b"CELL"),
        (2, struct.pack("<I", 0)),
        (3, struct.pack("<I", 0)),
    ]
    children = _find_cell_children(cell_parent, cell_index, 0x01000800)
    persistent_group = _child_group(children, 0x01000800, 8)
    temporary_group = _child_group(children, 0x01000800, 9)
    assert [child.form_id for child in persistent_group.children if isinstance(child, RawRecord)] == [0x01000801]
    assert temporary_group.children == []

    ref_record, ref_ancestors, _ref_parent, _ref_index = _find_record_path(
        parsed, 0x01000801, b"REFR"
    )
    assert ref_record.flags == 0x400
    assert [(group.group_type, group.label) for group in ref_ancestors] == [
        (group.group_type, group.label) for group in cell_ancestors
    ] + [(6, struct.pack("<I", 0x01000800)), (8, struct.pack("<I", 0x01000800))]

    raw = _raw_subrecords(target, 0x01000801)
    assert [signature for signature, _payload in raw] == [
        b"EDID",
        b"NAME",
        b"XSCL",
        b"XOWN",
        b"XRNK",
        b"XLOC",
        b"DATA",
    ]
    subrecords = dict(raw)
    assert subrecords[b"EDID"] == b"PlacedRef\x00"
    assert subrecords[b"NAME"] == struct.pack("<I", 0x01000900)
    assert subrecords[b"XSCL"] == struct.pack("<f", 1.5)
    assert subrecords[b"XOWN"] == struct.pack("<I", 0x01000901)
    assert subrecords[b"XRNK"] == struct.pack("<i", 2)
    assert subrecords[b"XLOC"] == struct.pack(
        "<B3xIB3x", 25, 0x01000903, 4
    )
    assert subrecords[b"DATA"] == struct.pack(
        "<6f", 10.0, 20.5, -30.25, 0.0, 0.0, struct.unpack("<f", struct.pack("<f", math.pi / 2))[0]
    )
    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(0x01000801)
        assert record is not None
        assert int(record.flags) == 0x400

    snapshot = _snapshot(target, 0x01000801)
    assert _field_value(snapshot, "REFR/0:Editor ID/payload") == "PlacedRef"
    assert _field_value(snapshot, "REFR/2:Base/payload") == 0x01000900
    assert _field_value(snapshot, "REFR/30:Scale/payload") == pytest.approx(1.5)
    assert _field_value(snapshot, "REFR/42:Ownership/0:Owner/payload") == 0x01000901
    assert _field_value(snapshot, "REFR/42:Ownership/1:Faction rank/payload") == 2
    assert _field_value(snapshot, "REFR/37:Lock Data/payload/0:Level") == 25
    assert _field_value(snapshot, "REFR/37:Lock Data/payload/2:Key") == 0x01000903
    assert _field_value(snapshot, "REFR/37:Lock Data/payload/3:Flags") == 4
    assert _field_value(snapshot, "REFR/56:Position/Rotation/payload/0:Position/0:X") == pytest.approx(10.0)
    assert _field_value(snapshot, "REFR/56:Position/Rotation/payload/0:Position/1:Y") == pytest.approx(20.5)
    assert _field_value(snapshot, "REFR/56:Position/Rotation/payload/0:Position/2:Z") == pytest.approx(-30.25)
    assert _field_value(snapshot, "REFR/56:Position/Rotation/payload/1:Rotation/2:Z") == pytest.approx(90.0, abs=1e-3)


def test_exterior_reference_temporary_group_and_achr_actor(
    home: Path, workspace: Path
) -> None:
    target = _target_with_bases(workspace, "ExteriorRefTarget.esp")
    cell_plan = editing.create_cell(
        "ExteriorRefTarget.esp",
        name="Exterior Cell",
        editor_id="ExteriorCell",
        worldspace="TestWorld",
        grid_x=3,
        grid_y=-2,
        apply=True,
    )
    assert cell_plan["status"] == "applied"
    assert cell_plan["formId"] == "0x01000800"
    assert cell_plan["interior"] is False

    placed = editing.place_reference(
        "ExteriorRefTarget.esp",
        base="TestStat",
        cell="ExteriorCell",
        position=[1.25, -2.5, 3.75],
        rotation={"x": 0.25, "z": 0.5},
        scale=2.0,
        persistent=False,
        apply=True,
    )
    assert placed["status"] == "applied"
    assert placed["action"] == "place_reference"
    assert placed["signature"] == "REFR"
    assert placed["formId"] == "0x01000801"
    assert placed["persistent"] is False
    assert placed["flags"] == 0
    assert placed["rotation"] == {"x": 0.25, "y": 0.0, "z": 0.5}
    assert placed["cell"]["interior"] is False
    assert placed["cell"]["grid"]["x"] == 3
    assert placed["cell"]["grid"]["y"] == -2
    assert placed["groupStructure"]["targetGroup"]["groupType"] == 9
    assert placed["referenceGroup"]["labelFormId"] == "0x01000800"
    assert placed["verification"]["groupPlacementVerified"] is True

    actor = editing.place_reference(
        "ExteriorRefTarget.esp",
        base="TestNpc",
        cell="ExteriorCell",
        coordinates=(4.0, 5.0, 6.0),
        rotation=[0.0, 0.0, 1.0],
        scale=0.75,
        persistent=True,
        editor_id="NpcRef",
        apply=True,
    )
    assert actor["status"] == "applied"
    assert actor["signature"] == "ACHR"
    assert actor["formId"] == "0x01000802"
    assert actor["persistent"] is True
    assert actor["flags"] == 0x400
    assert actor["base"]["signature"] == "NPC_"
    assert actor["base"]["recordSignature"] == "ACHR"
    assert actor["scale"] == 0.75
    assert actor["groupStructure"]["targetGroup"]["groupType"] == 8
    assert actor["verification"]["baseVerified"] is True

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    cell_record, cell_ancestors, cell_parent, cell_index = _find_record_path(
        parsed, 0x01000800, b"CELL"
    )
    assert cell_record.signature == b"CELL"
    assert [(group.group_type, group.label) for group in cell_ancestors] == [
        (0, b"WRLD"),
        (1, struct.pack("<I", 0x01000904)),
        (4, struct.pack("<hh", -1, 0)),
        (5, struct.pack("<hh", -1, 0)),
    ]
    children = _find_cell_children(cell_parent, cell_index, 0x01000800)
    persistent_group = _child_group(children, 0x01000800, 8)
    temporary_group = _child_group(children, 0x01000800, 9)
    assert [child.form_id for child in temporary_group.children if isinstance(child, RawRecord)] == [0x01000801]
    assert [child.form_id for child in persistent_group.children if isinstance(child, RawRecord)] == [0x01000802]

    _record_raw, ref_ancestors, _parent, _index = _find_record_path(
        parsed, 0x01000801, b"REFR"
    )
    assert [(group.group_type, group.label) for group in ref_ancestors] == [
        (group.group_type, group.label) for group in cell_ancestors
    ] + [(6, struct.pack("<I", 0x01000800)), (9, struct.pack("<I", 0x01000800))]

    ref_raw = dict(_raw_subrecords(target, 0x01000801))
    assert ref_raw[b"DATA"] == struct.pack("<6f", 1.25, -2.5, 3.75, 0.25, 0.0, 0.5)
    assert ref_raw[b"XSCL"] == struct.pack("<f", 2.0)
    assert b"EDID" not in ref_raw
    actor_raw = dict(_raw_subrecords(target, 0x01000802))
    assert actor_raw[b"NAME"] == struct.pack("<I", 0x01000902)
    assert actor_raw[b"EDID"] == b"NpcRef\x00"
    assert actor_raw[b"DATA"] == struct.pack("<6f", 4.0, 5.0, 6.0, 0.0, 0.0, 1.0)
    assert actor_raw[b"XSCL"] == struct.pack("<f", 0.75)

    snapshot = _snapshot(target, 0x01000802)
    assert _field_value(snapshot, "ACHR/0:Editor ID/payload") == "NpcRef"
    assert _field_value(snapshot, "ACHR/2:Base/payload") == 0x01000902
    assert _field_value(snapshot, "ACHR/27:Scale/payload") == pytest.approx(0.75)
    assert _field_value(snapshot, "ACHR/28:Position/Rotation/payload/0:Position/0:X") == pytest.approx(4.0)
    assert _field_value(snapshot, "ACHR/28:Position/Rotation/payload/1:Rotation/2:Z") == pytest.approx(math.degrees(1.0), abs=1e-3)


def test_symbolic_base_and_cell_references_in_one_plan(
    home: Path, workspace: Path
) -> None:
    target = workspace / "SymbolicRefs.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    world = editing.create_worldspace(
        "SymbolicRefs.esp",
        name="Symbolic World",
        editor_id="SymbolicWorld",
        symbol="$world",
    )
    plan_id = world["planId"]
    assert world["formId"] == "0x01000800"

    cell = editing.create_cell(
        "SymbolicRefs.esp",
        name="Symbolic Cell",
        editor_id="SymbolicCell",
        worldspace="$world",
        grid_x=1,
        grid_y=2,
        symbol="$cell",
        plan_id=plan_id,
    )
    assert cell["formId"] == "0x01000801"

    base = editing.create_record(
        "SymbolicRefs.esp",
        signature="STAT",
        editor_id="SymbolicBase",
        subrecords=[],
        symbol="$base",
        plan_id=plan_id,
    )
    assert base["ok"] is True
    assert base["formId"] == "0x01000802"

    preview = editing.place_reference(
        "SymbolicRefs.esp",
        base="$base",
        cell="$cell",
        position=[7.0, 8.0, 9.0],
        rotation=[0.0, 0.0, 0.0],
        scale=1.0,
        persistent=True,
        symbol="$ref",
        plan_id=plan_id,
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "place_reference"
    assert preview["formId"] == "0x01000803"
    assert preview["symbol"] == "$ref"
    assert preview["base"]["source"] == "symbol"
    assert preview["base"]["symbol"] == "$base"
    assert preview["base"]["formId"] == "0x01000802"
    assert preview["base"]["signature"] == "STAT"
    assert preview["cell"]["source"] == "symbol"
    assert preview["cell"]["symbol"] == "$cell"
    assert preview["cell"]["formId"] == "0x01000801"
    assert preview["cell"]["interior"] is False
    assert preview["referenceGroup"]["labelFormId"] == "0x01000801"
    symbols = {entry["symbol"] for entry in preview["symbolicReferences"]}
    assert {"$world", "$cell", "$base", "$ref"}.issubset(symbols)
    assert target.read_bytes() == before
    assert editing.list_plans()[0]["status"] == "pending"

    applied = editing.apply_plan(plan_id)
    assert applied["status"] == "applied"
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    world_record, _ancestors, _parent, _index = _find_record_path(
        parsed, 0x01000800, b"WRLD"
    )
    assert world_record.signature == b"WRLD"
    base_record, _base_ancestors, _base_parent, _base_index = _find_record_path(
        parsed, 0x01000802, b"STAT"
    )
    assert base_record.signature == b"STAT"
    cell_record, cell_ancestors, cell_parent, cell_index = _find_record_path(
        parsed, 0x01000801, b"CELL"
    )
    assert cell_record.signature == b"CELL"
    children = _find_cell_children(cell_parent, cell_index, 0x01000801)
    persistent_group = _child_group(children, 0x01000801, 8)
    assert [child.form_id for child in persistent_group.children if isinstance(child, RawRecord)] == [0x01000803]
    _ref_record, ref_ancestors, _ref_parent, _ref_index = _find_record_path(
        parsed, 0x01000803, b"REFR"
    )
    assert [(group.group_type, group.label) for group in ref_ancestors] == [
        (group.group_type, group.label) for group in cell_ancestors
    ] + [(6, struct.pack("<I", 0x01000801)), (8, struct.pack("<I", 0x01000801))]
    raw = dict(_raw_subrecords(target, 0x01000803))
    assert raw[b"NAME"] == struct.pack("<I", 0x01000802)
    assert raw[b"DATA"] == struct.pack("<6f", 7.0, 8.0, 9.0, 0.0, 0.0, 0.0)


def test_automatic_master_addition_remaps_local_cell_and_esl_rules(
    home: Path, workspace: Path
) -> None:
    target = workspace / "LightRef.esl"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    cell = editing.create_cell(
        "LightRef.esl",
        name="Light Cell",
        editor_id="LightCell",
        apply=True,
    )
    assert cell["formId"] == "0x01000800"
    before = target.read_bytes()

    plan = editing.place_reference(
        "LightRef.esl",
        base="Other.esm:0x000800",
        cell="LightCell",
        position=[0.0, 0.0, 100.0],
        persistent=True,
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["addedMasters"] == ["Other.esm"]
    assert plan["mastersAfter"] == ["Skyrim.esm", "Other.esm"]
    assert plan["formId"] == "0x02000801"
    assert plan["rawFormId"] == 0x02000801
    assert plan["base"]["origin"] == "Other.esm"
    assert plan["base"]["formId"] == "0x01000800"
    assert plan["cell"]["formId"] == "0x02000800"
    assert plan["payloadReferences"]["base"] == "Other.esm:0x000800"
    assert plan["remappedSelfRecords"]
    assert plan["groupStructure"]["targetGroup"]["labelFormId"] == "0x02000800"
    assert target.read_bytes() == before

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    cell_record, cell_ancestors, cell_parent, cell_index = _find_record_path(
        parsed, 0x02000800, b"CELL"
    )
    assert cell_record.signature == b"CELL"
    assert [(group.group_type, group.label) for group in cell_ancestors] == [
        (0, b"CELL"),
        (2, struct.pack("<I", 0)),
        (3, struct.pack("<I", 0)),
    ]
    children = _find_cell_children(cell_parent, cell_index, 0x02000800)
    persistent_group = _child_group(children, 0x02000800, 8)
    assert [child.form_id for child in persistent_group.children if isinstance(child, RawRecord)] == [0x02000801]
    raw = dict(_raw_subrecords(target, 0x02000801))
    assert raw[b"NAME"] == struct.pack("<I", 0x01000800)
    assert editing.inspect_plugin(target)["masters"] == ["Skyrim.esm", "Other.esm"]

    with pytest.raises(EditingError) as exc_info:
        editing.place_reference(
            "LightRef.esl",
            base="Other.esm:0x000800",
            cell="LightCell",
            position=[0.0, 0.0, 0.0],
            form_id="0x02001000",
        )
    assert exc_info.value.code == "light_form_id_out_of_range"

    with pytest.raises(EditingError) as exc_info:
        editing.place_reference(
            "LightRef.esl",
            base="Other.esm:0x000800",
            cell="LightCell",
            position=[0.0, 0.0, 0.0],
            form_id="0x02000800",
        )
    assert exc_info.value.code == "form_id_collision"


def test_invalid_reference_placement_fails_before_writing(
    home: Path, workspace: Path
) -> None:
    target = _target_with_bases(workspace, "InvalidRefTarget.esp")
    editing.create_cell(
        "InvalidRefTarget.esp",
        name="Valid Cell",
        editor_id="ValidCell",
        apply=True,
    )
    before = target.read_bytes()
    before_plan_count = len(editing.list_plans())
    before_backup_count = len(editing.list_backups())
    base_kwargs = {
        "base": "TestStat",
        "cell": "ValidCell",
        "position": [0.0, 0.0, 0.0],
    }
    cases = [
        ({**base_kwargs, "base": "MissingBase"}, "reference_not_found"),
        ({**base_kwargs, "base": "ValidCell"}, "invalid_reference_type"),
        ({**base_kwargs, "base": "TestFaction"}, "invalid_reference_type"),
        ({**base_kwargs, "base": "$missing"}, "unknown_symbol"),
        ({**base_kwargs, "cell": "MissingCell"}, "reference_not_found"),
        ({**base_kwargs, "cell": "TestStat"}, "invalid_reference_type"),
        ({**base_kwargs, "cell": "$missing"}, "unknown_symbol"),
        ({**base_kwargs, "position": None}, "invalid_transform"),
        ({**base_kwargs, "position": "bad"}, "invalid_transform"),
        ({**base_kwargs, "position": [1.0, 2.0]}, "invalid_transform"),
        ({**base_kwargs, "position": {"x": 1.0, "y": 2.0}}, "invalid_transform"),
        ({**base_kwargs, "position": {"x": 1.0, "y": 2.0, "z": 3.0, "w": 4.0}}, "invalid_transform"),
        ({**base_kwargs, "position": [float("nan"), 0.0, 0.0]}, "invalid_transform"),
        ({**base_kwargs, "position": [0.0, float("inf"), 0.0]}, "invalid_transform"),
        ({**base_kwargs, "position": [True, 0.0, 0.0]}, "invalid_transform"),
        ({**base_kwargs, "position": [1e300, 0.0, 0.0]}, "invalid_transform"),
        ({**base_kwargs, "coordinates": [0.0, 0.0, 0.0]}, "invalid_transform"),
        ({**base_kwargs, "rotation": [0.0, 0.0]}, "invalid_transform"),
        ({**base_kwargs, "rotation": {"x": float("nan")}}, "invalid_transform"),
        ({**base_kwargs, "scale": 0.0}, "invalid_transform"),
        ({**base_kwargs, "scale": -1.0}, "invalid_transform"),
        ({**base_kwargs, "scale": float("nan")}, "invalid_transform"),
        ({**base_kwargs, "scale": "1.0"}, "invalid_transform"),
        ({**base_kwargs, "persistent": "yes"}, "invalid_persistent"),
        ({**base_kwargs, "apply": "yes"}, "invalid_apply"),
        ({**base_kwargs, "force": "yes"}, "invalid_force"),
        ({**base_kwargs, "owner": "TestStat"}, "invalid_reference_type"),
        ({**base_kwargs, "owner": "MissingOwner"}, "reference_not_found"),
        ({**base_kwargs, "faction_rank": 1}, "invalid_owner"),
        ({**base_kwargs, "owner": "TestFaction", "faction_rank": 2**31}, "invalid_faction_rank"),
        ({**base_kwargs, "lock": {"level": 999}}, "invalid_lock"),
        ({**base_kwargs, "lock": {"flags": 999}}, "invalid_lock"),
        ({**base_kwargs, "lock": {"bogus": 1}}, "invalid_lock"),
        ({**base_kwargs, "lock": "bad"}, "invalid_lock"),
        ({**base_kwargs, "lock": {"key": "TestStat"}}, "invalid_reference_type"),
        ({**base_kwargs, "lock": {"key": "MissingKey"}}, "reference_not_found"),
        ({**base_kwargs, "editor_id": ""}, "invalid_editor_id"),
    ]
    for kwargs, code in cases:
        with pytest.raises(EditingError) as exc_info:
            editing.place_reference("InvalidRefTarget.esp", **kwargs)
        assert exc_info.value.code == code, kwargs
        assert target.read_bytes() == before
    assert len(editing.list_backups()) == before_backup_count
    assert len(editing.list_plans()) == before_plan_count


def test_place_reference_creates_missing_cell_children_group(
    home: Path, workspace: Path
) -> None:
    target = workspace / "ExistingCellRefTarget.esp"
    cell = _record(
        b"CELL",
        0x01000700,
        _sub(b"EDID", b"ExistingCell\x00")
        + _sub(b"FULL", b"Existing Cell\x00")
        + _sub(b"DATA", struct.pack("<H", 1)),
    )
    stat = _simple(b"STAT", 0x01000900, "TestStat")
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(b"STAT", [stat]),
                _group(
                    b"CELL",
                    [
                        _group(
                            struct.pack("<I", 0),
                            [
                                _group(
                                    struct.pack("<I", 0),
                                    [cell],
                                    group_type=3,
                                )
                            ],
                            group_type=2,
                        )
                    ],
                ),
            ],
        )
    )

    placed = editing.place_reference(
        "ExistingCellRefTarget.esp",
        base="TestStat",
        cell="ExistingCell",
        position=[2.0, 3.0, 4.0],
        persistent=True,
        apply=True,
    )
    assert placed["status"] == "applied"
    assert placed["formId"] == "0x01000800"
    assert placed["cell"]["formId"] == "0x01000700"
    assert placed["groupStructure"]["targetGroup"]["labelHex"] == "00070001"
    assert placed["verification"]["groupPlacementVerified"] is True

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    _cell_record, cell_ancestors, cell_parent, cell_index = _find_record_path(
        parsed, 0x01000700, b"CELL"
    )
    assert [(group.group_type, group.label) for group in cell_ancestors] == [
        (0, b"CELL"),
        (2, struct.pack("<I", 0)),
        (3, struct.pack("<I", 0)),
    ]
    children = _find_cell_children(cell_parent, cell_index, 0x01000700)
    assert {child.group_type for child in children.children if isinstance(child, RawGroup)} == {8, 9}
    persistent_group = _child_group(children, 0x01000700, 8)
    assert [child.form_id for child in persistent_group.children if isinstance(child, RawRecord)] == [0x01000800]
    _ref_record, ref_ancestors, _parent, _index = _find_record_path(
        parsed, 0x01000800, b"REFR"
    )
    assert [(group.group_type, group.label) for group in ref_ancestors[-2:]] == [
        (6, struct.pack("<I", 0x01000700)),
        (8, struct.pack("<I", 0x01000700)),
    ]


def test_mcp_place_reference_tool_registration_preview_and_apply(
    home: Path, workspace: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import reference_place

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_place_reference" in tools

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, object] = {}

        def tool(self, annotations=None):
            def decorate(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    class FakeEngine:
        def _resolve_identity(self, query):
            raise RuntimeError("index unavailable")

    fake_engine = FakeEngine()

    def call(ctx, fn):
        return fn(fake_engine)

    fake = FakeMCP()
    reference_place.register(fake, call, object(), object())

    target = workspace / "McpRef.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], _bases_groups()))
    editing.create_cell(
        "McpRef.esp",
        name="MCP Cell",
        editor_id="McpCell",
        apply=True,
    )
    before = target.read_bytes()

    preview = fake.tools["skyrim_place_reference"](
        None,
        "McpRef.esp",
        "TestStat",
        "McpCell",
        coordinates={"x": 1.0, "y": 2.0, "z": 3.0},
        rotation=[0.0, 0.0, 0.5],
        scale=1.25,
        persistent=True,
        editor_id="McpRef",
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "place_reference"
    assert preview["formId"] == "0x01000801"
    assert preview["referencePlace"]["cell"]["formId"] == "0x01000800"
    assert preview["groupStructure"]["targetGroup"]["groupType"] == 8
    assert target.read_bytes() == before

    refused = fake.tools["skyrim_place_reference"](
        None,
        "McpRef.esp",
        "MissingBase",
        "McpCell",
        position=[0.0, 0.0, 0.0],
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "reference_not_found"
    assert target.read_bytes() == before

    applied = fake.tools["skyrim_place_reference"](
        None,
        "McpRef.esp",
        "TestNpc",
        "McpCell",
        position=[4.0, 5.0, 6.0],
        persistent=False,
        apply=True,
    )
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert applied["signature"] == "ACHR"
    assert applied["formId"] == "0x01000801"
    assert applied["referenceGroup"]["groupType"] == 9
    assert applied["backupId"]
    assert target.read_bytes() != before
