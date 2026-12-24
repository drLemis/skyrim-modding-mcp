"""Tests for interior and exterior CELL creation and group hierarchy."""

from __future__ import annotations

import asyncio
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


def _simple(signature: bytes, form_id: int, editor_id: str, extra: bytes = b"") -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00") + extra
    return _record(signature, form_id, payload)


def _wrld_record(form_id: int, editor_id: str, name: str = "World") -> bytes:
    payload = (
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
        + _sub(b"FULL", name.encode("utf-8") + b"\x00")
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
    description: str = "Synthetic plugin",
    flags: int = 0,
) -> bytes:
    body = b"".join(groups)
    record_count = _count_records(body)
    subrecords = _sub(b"HEDR", struct.pack("<fII", 1.71, record_count, 0x1000))
    for master in masters:
        subrecords += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        subrecords += _sub(b"DATA", b"\x00" * 8)
    if description:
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


def _find_cell_path(
    parsed: editing.ParsedPlugin, raw_form_id: int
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
                and child.signature == b"CELL"
            ):
                return child, path, children, index
        return None

    found = walk(parsed.children, [])
    assert found is not None
    return found


def _cell_children_group(
    parent_children: list[object], record_index: int, raw_form_id: int
) -> RawGroup:
    label = struct.pack("<I", raw_form_id)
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


def _raw_subrecords(path: Path, form_id: int) -> list[tuple[bytes, bytes]]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        return [
            (
                bytes(record.subrecord_at(i).signature),
                bytes(record.subrecord_at(i).raw_bytes),
            )
            for i in range(record.subrecord_count())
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
                    {child.name: child.value.value for child in item.fields}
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


def _target_with_worldspace(workspace: Path, name: str = "ExistingWorld.esp") -> Path:
    target = workspace / name
    world_form_id = 0x01000900
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"WRLD",
                    [
                        _wrld_record(world_form_id, "TestWorld", "Test World"),
                        _group(
                            struct.pack("<I", world_form_id),
                            [],
                            group_type=1,
                        ),
                    ],
                )
            ],
        )
    )
    return target


def _target_with_cell_refs(workspace: Path, name: str = "CellRefs.esp") -> Path:
    target = workspace / name
    world_form_id = 0x01000900
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"WRLD",
                    [
                        _wrld_record(world_form_id, "TestWorld", "Test World"),
                        _group(
                            struct.pack("<I", world_form_id),
                            [],
                            group_type=1,
                        ),
                    ],
                ),
                _group(
                    b"LGTM",
                    [_simple(b"LGTM", 0x01000A00, "TestLightingTemplate")],
                ),
                _group(
                    b"WATR",
                    [_simple(b"WATR", 0x01000A01, "TestWater")],
                ),
                _group(
                    b"LCTN",
                    [_simple(b"LCTN", 0x01000A02, "TestLocation")],
                ),
                _group(
                    b"IMGS",
                    [_simple(b"IMGS", 0x01000A03, "TestImageSpace")],
                ),
            ],
        )
    )
    return target


def test_interior_cell_preview_apply_reopens_fields_and_groups(
    home: Path, workspace: Path
) -> None:
    target = workspace / "Interior.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    plan = editing.create_cell(
        "Interior.esp",
        name="Test Interior",
        editor_id="TestInterior",
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "cell_create"
    assert plan["signature"] == "CELL"
    assert plan["formId"] == "0x01000800"
    assert plan["rawFormId"] == 0x01000800
    assert plan["editorId"] == "TestInterior"
    assert plan["name"] == "Test Interior"
    assert plan["interior"] is True
    assert plan["flags"] == 1
    assert plan["block"] == 0
    assert plan["subblock"] == 0
    structure = plan["groupStructure"]
    assert structure["recordGroup"] == {"label": "CELL", "type": 0}
    assert structure["interiorBlock"]["groupType"] == 2
    assert structure["interiorBlock"]["label"] == 0
    assert structure["interiorBlock"]["labelHex"] == "00000000"
    assert structure["interiorSubblock"]["groupType"] == 3
    assert structure["cellChildren"]["groupType"] == 6
    assert structure["cellChildren"]["labelFormId"] == "0x01000800"
    assert structure["cellChildren"]["labelHex"] == "00080001"
    assert structure["cellChildren"]["labelBytes"] == [0x00, 0x08, 0x00, 0x01]
    assert structure["persistentChildren"]["groupType"] == 8
    assert structure["temporaryChildren"]["groupType"] == 9
    assert plan["verification"]["reopenedWith"] == "bethkit"
    assert plan["verification"]["groupHierarchyVerified"] is True
    assert plan["verification"]["cellChildrenVerified"] is True
    assert plan["verification"]["placementVerified"] is True
    assert plan["cellCreate"]["action"] == "cell_create"
    assert plan["cellCreate"] == plan["cell"]
    assert plan["preview"]["helpers"]["plugin_records"]["available"] is True
    assert "type 6 cell children group" in plan["preview"]["summary"]
    assert target.read_bytes() == before
    assert editing.list_plans()[0]["status"] == "pending"

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert applied["backupId"]
    stored_report = applied.get("cellCreate") or (
        applied.get("metadata") or {}
    ).get("cellCreate")
    assert stored_report["action"] == "cell_create"

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    record, ancestors, parent_children, record_index = _find_cell_path(parsed, 0x01000800)
    assert record.signature == b"CELL"
    assert [(group.group_type, group.label) for group in ancestors] == [
        (0, b"CELL"),
        (2, struct.pack("<I", 0)),
        (3, struct.pack("<I", 0)),
    ]
    children = _cell_children_group(parent_children, record_index, 0x01000800)
    assert [(child.group_type, child.label) for child in children.children] == [
        (8, struct.pack("<I", 0x01000800)),
        (9, struct.pack("<I", 0x01000800)),
    ]
    assert all(child.children == [] for child in children.children if isinstance(child, RawGroup))
    assert children.rest == b"\x00" * 8

    snapshot = _snapshot(target, 0x01000800)
    assert _field_value(snapshot, "CELL/0:Editor ID/payload") == "TestInterior"
    assert _field_value(snapshot, "CELL/1:Name/payload") == "Test Interior"
    assert _field_value(snapshot, "CELL/2:Flags/payload") == 1
    with pytest.raises(AssertionError):
        _field_value(snapshot, "CELL/3:Grid/payload/0:X")
    subrecords = dict(_raw_subrecords(target, 0x01000800))
    assert subrecords[b"EDID"] == b"TestInterior\x00"
    assert subrecords[b"FULL"] == b"Test Interior\x00"
    assert subrecords[b"DATA"] == struct.pack("<H", 1)
    assert b"XCLC" not in subrecords
    assert editing.inspect_plugin(target)["masters"] == ["Skyrim.esm"]


def test_exterior_cell_in_existing_worldspace_reopens_placement(
    home: Path, workspace: Path
) -> None:
    target = _target_with_worldspace(workspace, "ExistingPlacement.esp")

    plan = editing.create_cell(
        "ExistingPlacement.esp",
        name="Exterior Cell",
        editor_id="ExteriorCell",
        worldspace="TestWorld",
        grid={"x": 3, "y": -2, "flags": 5},
        flags=0x2,
        apply=True,
    )
    assert plan["status"] == "applied"
    assert plan["interior"] is False
    assert plan["flags"] == 0x2
    assert plan["formId"] == "0x01000800"
    assert plan["worldspace"]["formId"] == "0x01000900"
    assert plan["worldspace"]["editorId"] == "TestWorld"
    assert plan["grid"] == {
        "x": 3,
        "y": -2,
        "flags": 5,
        "hex": struct.pack("<iiBxxx", 3, -2, 5).hex(),
    }
    structure = plan["groupStructure"]
    assert structure["recordGroup"] == {"label": "WRLD", "type": 0}
    assert structure["worldspaceChildren"]["groupType"] == 1
    assert structure["worldspaceChildren"]["labelFormId"] == "0x01000900"
    assert structure["exteriorBlock"]["groupType"] == 4
    assert structure["exteriorBlock"]["labelHex"] == "ffff0000"
    assert structure["exteriorBlock"]["label"] == {"y": -1, "x": 0}
    assert structure["exteriorSubblock"]["groupType"] == 5
    assert structure["exteriorSubblock"]["labelHex"] == "ffff0000"
    assert structure["cellChildren"]["groupType"] == 6
    assert plan["verification"]["placementVerified"] is True

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    record, ancestors, parent_children, record_index = _find_cell_path(parsed, 0x01000800)
    assert record.signature == b"CELL"
    assert [(group.group_type, group.label) for group in ancestors] == [
        (0, b"WRLD"),
        (1, struct.pack("<I", 0x01000900)),
        (4, struct.pack("<hh", -1, 0)),
        (5, struct.pack("<hh", -1, 0)),
    ]
    children = _cell_children_group(parent_children, record_index, 0x01000800)
    assert {child.group_type for child in children.children if isinstance(child, RawGroup)} == {8, 9}
    top_group = ancestors[0]
    child_groups = [child for child in top_group.children if isinstance(child, RawGroup)]
    assert sum(1 for group in child_groups if group.group_type == 1) == 1
    assert any(
        isinstance(child, RawRecord) and child.signature == b"WRLD"
        for child in top_group.children
    )

    snapshot = _snapshot(target, 0x01000800)
    assert _field_value(snapshot, "CELL/0:Editor ID/payload") == "ExteriorCell"
    assert _field_value(snapshot, "CELL/1:Name/payload") == "Exterior Cell"
    assert _field_value(snapshot, "CELL/2:Flags/payload") == 0x2
    assert _field_value(snapshot, "CELL/3:Grid/payload/0:X") == 3
    assert _field_value(snapshot, "CELL/3:Grid/payload/1:Y") == -2
    assert _field_value(snapshot, "CELL/3:Grid/payload/2:Land Flags") == 5
    subrecords = dict(_raw_subrecords(target, 0x01000800))
    assert subrecords[b"DATA"] == struct.pack("<H", 0x2)
    assert subrecords[b"XCLC"] == struct.pack("<iiBxxx", 3, -2, 5)


def test_exterior_cell_in_new_worldspace_symbol_plan_composition(
    home: Path, workspace: Path
) -> None:
    target = workspace / "NewWorldPlan.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    world = editing.create_worldspace(
        "NewWorldPlan.esp",
        name="New World",
        editor_id="NewWorld",
        symbol="$world",
    )
    plan_id = world["planId"]
    assert world["formId"] == "0x01000800"

    preview = editing.create_cell(
        "NewWorldPlan.esp",
        name="Grid Cell",
        editor_id="GridCell",
        worldspace="$world",
        grid_x=1,
        grid_y=2,
        symbol="$cell",
        plan_id=plan_id,
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "cell_create"
    assert preview["formId"] == "0x01000801"
    assert preview["symbol"] == "$cell"
    assert preview["interior"] is False
    assert preview["worldspace"]["formId"] == "0x01000800"
    assert preview["references"]["worldspace"]["source"] == "symbol"
    assert preview["references"]["worldspace"]["symbol"] == "$world"
    assert preview["groupStructure"]["worldspaceChildren"]["labelFormId"] == "0x01000800"
    assert preview["groupStructure"]["exteriorBlock"]["label"] == {"y": 0, "x": 0}
    assert preview["groupStructure"]["exteriorSubblock"]["label"] == {"y": 0, "x": 0}
    assert target.read_bytes() == before
    assert editing.list_plans()[0]["status"] == "pending"

    applied = editing.apply_plan(plan_id)
    assert applied["status"] == "applied"
    assert target.read_bytes() != before

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    record, ancestors, parent_children, record_index = _find_cell_path(parsed, 0x01000801)
    assert record.signature == b"CELL"
    assert [(group.group_type, group.label) for group in ancestors] == [
        (0, b"WRLD"),
        (1, struct.pack("<I", 0x01000800)),
        (4, struct.pack("<hh", 0, 0)),
        (5, struct.pack("<hh", 0, 0)),
    ]
    world_record = next(
        child
        for child in ancestors[0].children
        if isinstance(child, RawRecord) and child.signature == b"WRLD"
    )
    assert world_record.form_id == 0x01000800
    children = _cell_children_group(parent_children, record_index, 0x01000801)
    assert {child.group_type for child in children.children if isinstance(child, RawGroup)} == {8, 9}

    world_snapshot = _snapshot(target, 0x01000800)
    assert _field_value(world_snapshot, "WRLD/0:Editor ID/payload") == "NewWorld"
    snapshot = _snapshot(target, 0x01000801)
    assert _field_value(snapshot, "CELL/0:Editor ID/payload") == "GridCell"
    assert _field_value(snapshot, "CELL/1:Name/payload") == "Grid Cell"
    assert _field_value(snapshot, "CELL/3:Grid/payload/0:X") == 1
    assert _field_value(snapshot, "CELL/3:Grid/payload/1:Y") == 2


def test_cell_lighting_water_location_and_flags(home: Path, workspace: Path) -> None:
    target = _target_with_cell_refs(workspace, "RichCellTarget.esp")

    lighting = {
        "ambient_color": {"red": 10, "green": 20, "blue": 30, "alpha": 40},
        "directional_color": [50, 60, 70],
        "fog_color_near": [80, 90, 100, 110],
        "fog_color_far": [120, 130, 140, 150],
        "fog_near": 1.5,
        "fog_far": 250.0,
        "directional_rotation": {"xy": -1234, "z": 5678},
        "directional_fade": 1.25,
        "fog_clip_distance": 500.5,
        "fog_power": 2.25,
        "fog_max": 0.75,
        "light_fade_begin": 100.0,
        "light_fade_end": 200.0,
        "inherits": 0x155,
    }
    plan = editing.create_cell(
        "RichCellTarget.esp",
        name="Rich Cell",
        editor_id="RichCell",
        flags=0x43,
        lighting=lighting,
        lighting_template="TestLightingTemplate",
        water="TestWater",
        water_height=12.5,
        location="TestLocation",
        image_space="TestImageSpace",
        apply=True,
    )
    assert plan["status"] == "applied"
    assert plan["flags"] == 0x43
    assert plan["waterHeight"] == pytest.approx(12.5)
    assert plan["references"]["lighting_template"]["signature"] == "LGTM"
    assert plan["references"]["water"]["signature"] == "WATR"
    assert plan["references"]["location"]["signature"] == "LCTN"
    assert plan["references"]["image_space"]["signature"] == "IMGS"
    assert plan["lighting"]["inherits"] == 0x155
    assert plan["lighting"]["directionalRotation"] == {"xy": -1234, "z": 5678}

    snapshot = _snapshot(target, 0x01000800)
    assert _field_value(snapshot, "CELL/2:Flags/payload") == 0x43
    assert _field_value(snapshot, "CELL/4:Lighting/payload/0:Ambient Color/0:Red") == 10
    assert _field_value(snapshot, "CELL/4:Lighting/payload/0:Ambient Color/1:Green") == 20
    assert _field_value(snapshot, "CELL/4:Lighting/payload/0:Ambient Color/2:Blue") == 30
    assert _field_value(snapshot, "CELL/4:Lighting/payload/0:Ambient Color/3:Unused") == (40,)
    assert _field_value(snapshot, "CELL/4:Lighting/payload/1:Directional Color/0:Red") == 50
    assert _field_value(snapshot, "CELL/4:Lighting/payload/2:Fog Color Near/2:Blue") == 100
    assert _field_value(snapshot, "CELL/4:Lighting/payload/3:Fog Near") == pytest.approx(1.5)
    assert _field_value(snapshot, "CELL/4:Lighting/payload/4:Fog Far") == pytest.approx(250.0)
    assert _field_value(snapshot, "CELL/4:Lighting/payload/5:Directional Rotation XY") == -1234
    assert _field_value(snapshot, "CELL/4:Lighting/payload/6:Directional Rotation Z") == 5678
    assert _field_value(snapshot, "CELL/4:Lighting/payload/7:Directional Fade") == pytest.approx(1.25)
    assert _field_value(snapshot, "CELL/4:Lighting/payload/8:Fog Clip Distance") == pytest.approx(500.5)
    assert _field_value(snapshot, "CELL/4:Lighting/payload/9:Fog Power") == pytest.approx(2.25)
    assert _field_value(snapshot, "CELL/4:Lighting/payload/11:Fog Color Far/0:Red") == 120
    assert _field_value(snapshot, "CELL/4:Lighting/payload/12:Fog Max") == pytest.approx(0.75)
    assert _field_value(snapshot, "CELL/4:Lighting/payload/13:Light Fade Begin") == pytest.approx(100.0)
    assert _field_value(snapshot, "CELL/4:Lighting/payload/14:Light Fade End") == pytest.approx(200.0)
    assert _field_value(snapshot, "CELL/4:Lighting/payload/15:Inherits") == 0x155
    assert _field_value(snapshot, "CELL/7:Lighting Template/payload") == 0x01000A00
    assert _field_value(snapshot, "CELL/9:Water Height/payload") == pytest.approx(12.5)
    assert _field_value(snapshot, "CELL/16:Water/payload") == 0x01000A01
    assert _field_value(snapshot, "CELL/12:Location/payload") == 0x01000A02
    assert _field_value(snapshot, "CELL/24:Image Space/payload") == 0x01000A03

    raw = _raw_subrecords(target, 0x01000800)
    signatures = [signature for signature, _payload in raw]
    assert signatures == [b"EDID", b"FULL", b"DATA", b"XCLL", b"LTMP", b"XCLW", b"XCWT", b"XLCN", b"XCIM"]
    subrecords = dict(raw)
    assert subrecords[b"DATA"] == struct.pack("<H", 0x43)
    assert len(subrecords[b"XCLL"]) == 92
    assert subrecords[b"XCLL"][0:4] == bytes([10, 20, 30, 40])
    assert subrecords[b"LTMP"] == struct.pack("<I", 0x01000A00)
    assert subrecords[b"XCLW"] == struct.pack("<f", 12.5)
    assert subrecords[b"XCWT"] == struct.pack("<I", 0x01000A01)
    assert subrecords[b"XLCN"] == struct.pack("<I", 0x01000A02)
    assert subrecords[b"XCIM"] == struct.pack("<I", 0x01000A03)


def test_invalid_cell_inputs_fail_before_writing(home: Path, workspace: Path) -> None:
    target = _target_with_cell_refs(workspace, "InvalidCellTarget.esp")
    before = target.read_bytes()

    cases = [
        ({"worldspace": "MissingWorld", "grid_x": 0, "grid_y": 0}, "reference_not_found"),
        ({"worldspace": "TestWater", "grid_x": 0, "grid_y": 0}, "invalid_reference_type"),
        ({"worldspace": "TestWorld"}, "invalid_grid"),
        ({"worldspace": "TestWorld", "grid": {"x": "three", "y": 1}}, "invalid_grid"),
        ({"worldspace": "TestWorld", "grid_x": 40000, "grid_y": 0}, "invalid_grid"),
        ({"worldspace": "TestWorld", "grid": {"x": 1}}, "invalid_grid"),
        ({"worldspace": "TestWorld", "grid_x": 0, "grid_y": 0, "flags": 1}, "invalid_cell_flags"),
        ({"interior": True, "worldspace": "TestWorld"}, "invalid_cell_placement"),
        ({"interior": True, "grid_x": 0, "grid_y": 0}, "invalid_grid"),
        ({"grid_x": 0, "grid_y": 0}, "missing_worldspace"),
        ({"flags": 70000}, "invalid_cell_flags"),
        ({"water": "MissingWater"}, "reference_not_found"),
        ({"water": "TestLocation"}, "invalid_reference_type"),
        ({"lighting_template": "MissingTemplate"}, "reference_not_found"),
        ({"lighting_template": "TestWater"}, "invalid_reference_type"),
        ({"location": "MissingLocation"}, "reference_not_found"),
        ({"location": "TestWater"}, "invalid_reference_type"),
        ({"image_space": "MissingImageSpace"}, "reference_not_found"),
        ({"image_space": "TestWater"}, "invalid_reference_type"),
        ({"worldspace": "$missing", "grid_x": 0, "grid_y": 0}, "unknown_symbol"),
        ({"lighting": {"hex": "00"}}, "invalid_lighting"),
        ({"lighting": {"bogus": 1}}, "invalid_lighting"),
        ({"water_height": "deep"}, "invalid_water_height"),
        (
            {"worldspace": "TestWorld", "grid_x": 0, "grid_y": 0, "form_id": "0x01000900"},
            "form_id_collision",
        ),
    ]
    for kwargs, code in cases:
        with pytest.raises(EditingError) as exc_info:
            editing.create_cell(
                "InvalidCellTarget.esp",
                name="Invalid Cell",
                **kwargs,
            )
        assert exc_info.value.code == code, kwargs
        assert target.read_bytes() == before
    assert editing.list_backups() == []
    assert editing.list_plans() == []

    with pytest.raises(EditingError) as exc_info:
        editing.create_cell(
            "InvalidCellTarget.esp",
            name="Bad Lighting Light",
            lighting={"ambient_color": [1, 2, 999]},
        )
    assert exc_info.value.code == "invalid_lighting"
    assert target.read_bytes() == before
    assert editing.list_plans() == []


def test_interior_cell_block_selection_and_lighting_raw_payload(
    home: Path, workspace: Path
) -> None:
    target = workspace / "BlockCell.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    raw_lighting = bytearray(92)
    raw_lighting[0:4] = bytes([1, 2, 3, 4])
    struct.pack_into("<f", raw_lighting, 12, 42.5)

    plan = editing.create_cell(
        "BlockCell.esp",
        name="Block Cell",
        interior_block=7,
        interior_subblock=3,
        lighting={"hex": bytes(raw_lighting).hex()},
        apply=True,
    )
    assert plan["status"] == "applied"
    assert plan["editorId"] == "BlockCell"
    assert plan["block"] == 7
    assert plan["subblock"] == 3
    assert plan["flags"] == 1
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    _record_raw, ancestors, _parent, _index = _find_cell_path(parsed, 0x01000800)
    assert [(group.group_type, group.label) for group in ancestors] == [
        (0, b"CELL"),
        (2, struct.pack("<I", 7)),
        (3, struct.pack("<I", 3)),
    ]
    snapshot = _snapshot(target, 0x01000800)
    assert _field_value(snapshot, "CELL/4:Lighting/payload/3:Fog Near") == pytest.approx(42.5)
    assert _field_value(snapshot, "CELL/4:Lighting/payload/0:Ambient Color/2:Blue") == 3


def test_template_cell_clone_overlays_fields_and_groups(home: Path, workspace: Path) -> None:
    target = workspace / "TemplateCell.esp"
    template_form_id = 0x01000900
    template_cell = _record(
        b"CELL",
        template_form_id,
        _sub(b"EDID", b"TemplateCell\x00")
        + _sub(b"FULL", b"Template Cell\x00")
        + _sub(b"DATA", struct.pack("<H", 0x41))
        + _sub(b"XCLL", bytes(92))
        + _sub(b"LTMP", struct.pack("<I", 0x01000A00))
        + _sub(b"XLCN", struct.pack("<I", 0x01000A02)),
    )
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"CELL",
                    [
                        _group(
                            struct.pack("<I", 0),
                            [
                                _group(
                                    struct.pack("<I", 0),
                                    [template_cell],
                                    group_type=3,
                                )
                            ],
                            group_type=2,
                        )
                    ],
                )
            ],
        )
    )

    plan = editing.create_cell(
        "TemplateCell.esp",
        template="TemplateCell",
        name="Cloned Cell",
        flags=0x43,
        apply=True,
    )
    assert plan["status"] == "applied"
    assert plan["mode"] == "template"
    assert plan["formId"] == "0x01000800"
    assert plan["editorId"] == "ClonedCell"
    snapshot = _snapshot(target, 0x01000800)
    assert _field_value(snapshot, "CELL/0:Editor ID/payload") == "ClonedCell"
    assert _field_value(snapshot, "CELL/1:Name/payload") == "Cloned Cell"
    assert _field_value(snapshot, "CELL/2:Flags/payload") == 0x43
    assert _field_value(snapshot, "CELL/7:Lighting Template/payload") == 0x01000A00
    assert _field_value(snapshot, "CELL/12:Location/payload") == 0x01000A02
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    _record_raw, ancestors, _parent, _index = _find_cell_path(parsed, 0x01000800)
    assert [(group.group_type, group.label) for group in ancestors] == [
        (0, b"CELL"),
        (2, struct.pack("<I", 0)),
        (3, struct.pack("<I", 0)),
    ]


def test_cell_esl_form_id_rules_and_master_addition(home: Path, workspace: Path) -> None:
    target = workspace / "LightCell.esl"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    plan = editing.create_cell(
        "LightCell.esl",
        name="Light Cell",
        worldspace="Other.esm:0x000003C",
        grid_x=-4,
        grid_y=9,
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["addedMasters"] == ["Other.esm"]
    assert plan["mastersAfter"] == ["Skyrim.esm", "Other.esm"]
    assert plan["rawFormId"] == 0x02000800
    assert plan["worldspace"]["formId"] == "0x0100003C"
    assert plan["worldspace"]["resolution"]["origin"] == "Other.esm"
    # Negative block math: -4 // 32 = -1 and -4 // 8 = -1; 9 // 32 = 0 and 9 // 8 = 1.
    assert plan["groupStructure"]["exteriorBlock"]["label"] == {"y": 0, "x": -1}
    assert plan["groupStructure"]["exteriorSubblock"]["label"] == {"y": 1, "x": -1}
    assert plan["groupStructure"]["worldspaceChildren"]["labelHex"] == "3c000001"

    with pytest.raises(EditingError) as exc_info:
        editing.create_cell(
            "LightCell.esl",
            name="Bad Light ID",
            interior_block=1,
            form_id="0x01001000",
        )
    assert exc_info.value.code == "light_form_id_out_of_range"


def test_mcp_cell_create_tool_preview_apply_and_composition(
    home: Path, workspace: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import cell_create, worldspace_create

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_cell_create" in tools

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
    worldspace_create.register(fake, call, object(), object())
    cell_create.register(fake, call, object(), object())

    target = workspace / "McpCell.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    world = fake.tools["skyrim_worldspace_create"](
        None,
        "McpCell.esp",
        name="MCP World",
        editor_id="McpWorld",
        symbol="$world",
    )
    assert world["ok"] is True
    plan_id = world["planId"]

    preview = fake.tools["skyrim_cell_create"](
        None,
        "McpCell.esp",
        name="MCP Exterior",
        worldspace="$world",
        grid_x=5,
        grid_y=6,
        symbol="$cell",
        plan_id=plan_id,
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "cell_create"
    assert preview["formId"] == "0x01000801"
    assert preview["worldspace"]["formId"] == "0x01000800"
    assert target.read_bytes() == before

    refused = fake.tools["skyrim_cell_create"](
        None,
        "McpCell.esp",
        name="Bad MCP Cell",
        worldspace="MissingWorld",
        grid_x=0,
        grid_y=0,
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "reference_not_found"
    assert target.read_bytes() == before

    applied = editing.apply_plan(plan_id)
    assert applied["status"] == "applied"
    target_bytes = target.read_bytes()
    assert target_bytes != before
    parsed = editing.parse_plugin_bytes(target_bytes, name=target.name)
    _record_raw, ancestors, _parent_children, _index = _find_cell_path(parsed, 0x01000801)
    assert [(group.group_type, group.label) for group in ancestors] == [
        (0, b"WRLD"),
        (1, struct.pack("<I", 0x01000800)),
        (4, struct.pack("<hh", 0, 0)),
        (5, struct.pack("<hh", 0, 0)),
    ]
