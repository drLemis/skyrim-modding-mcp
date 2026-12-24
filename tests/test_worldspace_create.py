"""Tests for worldspace (WRLD) creation and world children groups."""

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


def _wrld_template(form_id: int, editor_id: str, name: str, extra: bytes = b"") -> bytes:
    payload = (
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
        + _sub(b"FULL", name.encode("utf-8") + b"\x00")
        + extra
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


def _raw_subrecords(path: Path, form_id: int) -> list[tuple[bytes, bytes]]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        return [
            (bytes(record.subrecord_at(i).signature), bytes(record.subrecord_at(i).raw_bytes))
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


def _raw_wrld_groups(path: Path) -> tuple[RawGroup, list[RawRecord], list[RawGroup]]:
    parsed = editing.parse_plugin_bytes(path.read_bytes(), name=path.name)
    top = [
        child
        for child in parsed.children
        if isinstance(child, RawGroup)
        and child.group_type == 0
        and child.label == b"WRLD"
    ]
    assert len(top) == 1
    group = top[0]
    records = [
        child
        for child in group.children
        if isinstance(child, RawRecord) and child.signature == b"WRLD"
    ]
    child_groups = [
        child
        for child in group.children
        if isinstance(child, RawGroup) and child.group_type == 1
    ]
    return group, records, child_groups


def _bethkit_wrld_groups(
    path: Path, form_id: int
) -> list[tuple[list[tuple[bytes, int]], list[int]]]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        assert bytes(record.signature) == b"WRLD"
        found: list[tuple[list[tuple[bytes, int]], list[int]]] = []

        def walk(groups):
            for group in groups:
                children = list(group)
                child_groups = [child for child in children if isinstance(child, bk.Group)]
                if child_groups:
                    records = [
                        (bytes(child.signature), int(child.form_id))
                        for child in children
                        if isinstance(child, bk.Record)
                    ]
                    found.append((records, [len(list(inner)) for inner in child_groups]))
                for child in child_groups:
                    walk([child])

        walk(list(plugin.groups))
        return found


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


def _target_with_refs(workspace: Path, name: str = "WorldTarget.esp") -> Path:
    target = workspace / name
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"CLMT",
                    [_simple(b"CLMT", 0x01000900, "TestClimate")],
                ),
                _group(
                    b"WATR",
                    [_simple(b"WATR", 0x01000901, "TestWater")],
                ),
                _group(
                    b"MUSC",
                    [_simple(b"MUSC", 0x01000902, "TestMusic")],
                ),
            ],
        )
    )
    return target


def test_minimal_worldspace_preview_and_apply_reopens_fields_and_groups(
    home: Path, workspace: Path
) -> None:
    target = workspace / "MinimalWorld.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    plan = editing.create_worldspace(
        "MinimalWorld.esp", name="Minimal World"
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "worldspace_create"
    assert plan["signature"] == "WRLD"
    assert plan["editorId"] == "MinimalWorld"
    assert plan["name"] == "Minimal World"
    assert plan["formId"] == "0x01000800"
    assert plan["rawFormId"] == 0x01000800
    assert plan["groupStructure"]["worldspaceGroup"] == {"label": "WRLD", "type": 0}
    assert plan["groupStructure"]["childrenGroup"]["groupType"] == 1
    assert plan["groupStructure"]["childrenGroup"]["labelFormId"] == "0x01000800"
    assert plan["groupStructure"]["childrenGroup"]["labelHex"] == "00080001"
    assert plan["childrenGroup"]["labelBytes"] == [0x00, 0x08, 0x00, 0x01]
    assert plan["worldspaceCreate"]["action"] == "worldspace_create"
    assert plan["preview"]["helpers"]["plugin_records"]["available"] is True
    assert "world children group" in plan["preview"]["summary"]
    assert plan["worldspaceCreate"] == plan["worldspace"]
    assert target.read_bytes() == before

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert applied["backupId"]
    stored_report = applied.get("worldspaceCreate") or (
        applied.get("metadata") or {}
    ).get("worldspaceCreate")
    assert stored_report["action"] == "worldspace_create"

    group, records, child_groups = _raw_wrld_groups(target)
    assert any(record.form_id == 0x01000800 for record in records)
    assert len(child_groups) == 1
    assert child_groups[0].label == struct.pack("<I", 0x01000800)
    assert child_groups[0].rest == b"\x00" * 8
    assert child_groups[0].children == []
    record_position = next(
        index
        for index, child in enumerate(group.children)
        if isinstance(child, RawRecord) and child.form_id == 0x01000800
    )
    group_position = group.children.index(child_groups[0])
    assert record_position < group_position

    reopened = editing.inspect_plugin(target)
    assert reopened["masters"] == ["Skyrim.esm"]
    found_groups = _bethkit_wrld_groups(target, 0x01000800)
    assert any(
        (b"WRLD", 0x01000800) in children and 0 in inner_counts
        for children, inner_counts in found_groups
    )

    snapshot = _snapshot(target, 0x01000800)
    assert _field_value(snapshot, "WRLD/0:Editor ID/payload") == "MinimalWorld"
    assert _field_value(snapshot, "WRLD/3:Name/payload") == "Minimal World"
    assert _field_value(snapshot, "WRLD/19:Flags/payload") == 0


def test_referenced_climate_water_music_and_lod_water_resolve(
    home: Path, workspace: Path
) -> None:
    target = _target_with_refs(workspace)

    plan = editing.create_worldspace(
        "WorldTarget.esp",
        name="Referenced World",
        editor_id="ReferencedWorld",
        climate="TestClimate",
        water="TestWater",
        lod_water_type="TestWater",
        lod_water_height=123.5,
        music="TestMusic",
        apply=True,
    )
    assert plan["status"] == "applied"
    assert plan["addedMasters"] == []
    assert plan["rawFormId"] == 0x01000800
    assert plan["references"]["climate"]["source"] == "plugin"
    assert plan["references"]["water"]["signature"] == "WATR"
    assert plan["references"]["music"]["signature"] == "MUSC"

    snapshot = _snapshot(target, 0x01000800)
    assert _field_value(snapshot, "WRLD/9:Climate/payload") == 0x01000900
    assert _field_value(snapshot, "WRLD/10:Water/payload") == 0x01000901
    assert _field_value(snapshot, "WRLD/11:LOD Water Type/payload") == 0x01000901
    assert _field_value(snapshot, "WRLD/12:LOD Water Height/payload") == pytest.approx(123.5)
    assert _field_value(snapshot, "WRLD/21:Music/payload") == 0x01000902
    subrecords = dict(_raw_subrecords(target, 0x01000800))
    assert subrecords[b"CNAM"] == struct.pack("<I", 0x01000900)
    assert subrecords[b"NAM2"] == struct.pack("<I", 0x01000901)
    assert subrecords[b"ZNAM"] == struct.pack("<I", 0x01000902)


def test_worldspace_flags_map_data_and_grid_fields(
    home: Path, workspace: Path
) -> None:
    target = workspace / "MapWorld.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))

    plan = editing.create_worldspace(
        "MapWorld.esp",
        name="Map World",
        editor_id="MapWorld",
        flags=0x0D,
        record_flags=0x00000400,
        land_data={"default_land_height": 12.5, "default_water_height": -3.25},
        map_data={
            "usable_width": 2048,
            "usable_height": 1536,
            "min_height": -500.5,
            "max_height": 4000.0,
            "initial_pitch": 45.0,
        },
        grid={
            "nw_cell_x": -2,
            "nw_cell_y": 3,
            "se_cell_x": 5,
            "se_cell_y": -4,
        },
        world_map_offset={
            "world_map_scale": 1.5,
            "cell_x_offset": 10.0,
            "cell_y_offset": -20.0,
            "cell_z_offset": 30.0,
        },
        distant_lod_multiplier=2.5,
        object_bounds={"min": [-100.0, -200.0], "max": [300.0, 400.0]},
        hd_lod_diffuse_texture="textures\\world\\lod.dds",
        hd_lod_normal_texture="textures\\world\\lod_n.dds",
        apply=True,
    )
    assert plan["status"] == "applied"
    assert plan["flags"] == 0x0D
    assert plan["grid"]["nwCellX"] == -2
    assert plan["mapData"]["usableWidth"] == 2048
    assert plan["mapData"]["seCellY"] == -4

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    group, records, _child_groups = _raw_wrld_groups(target)
    record = next(item for item in records if item.form_id == 0x01000800)
    assert record.flags == 0x00000400

    snapshot = _snapshot(target, 0x01000800)
    assert _field_value(snapshot, "WRLD/19:Flags/payload") == 0x0D
    assert _field_value(
        snapshot, "WRLD/16:Map Data/payload/0:Usable Dimensions/0:X"
    ) == 2048
    assert _field_value(
        snapshot, "WRLD/16:Map Data/payload/0:Usable Dimensions/1:Y"
    ) == 1536
    assert _field_value(
        snapshot, "WRLD/16:Map Data/payload/1:Cell Coordinates/0:NW Cell/0:X"
    ) == -2
    assert _field_value(
        snapshot, "WRLD/16:Map Data/payload/1:Cell Coordinates/0:NW Cell/1:Y"
    ) == 3
    assert _field_value(
        snapshot, "WRLD/16:Map Data/payload/1:Cell Coordinates/1:SE Cell/0:X"
    ) == 5
    assert _field_value(
        snapshot, "WRLD/16:Map Data/payload/1:Cell Coordinates/1:SE Cell/1:Y"
    ) == -4
    assert _field_value(
        snapshot, "WRLD/16:Map Data/payload/2:Camera Data/0:Min Height"
    ) == pytest.approx(-500.5)
    assert _field_value(
        snapshot, "WRLD/16:Map Data/payload/2:Camera Data/1:Max Height"
    ) == pytest.approx(4000.0)
    assert _field_value(
        snapshot, "WRLD/16:Map Data/payload/2:Camera Data/2:Initial Pitch"
    ) == pytest.approx(45.0)
    assert _field_value(
        snapshot, "WRLD/13:Land Data/payload/0:Default Land Height"
    ) == pytest.approx(12.5)
    assert _field_value(
        snapshot, "WRLD/13:Land Data/payload/1:Default Water Height"
    ) == pytest.approx(-3.25)
    assert _field_value(
        snapshot, "WRLD/17:World Map Offset Data/payload/0:World Map Scale"
    ) == pytest.approx(1.5)
    assert _field_value(snapshot, "WRLD/18:Distant LOD Multiplier/payload") == pytest.approx(2.5)
    # bethkit decodes WRLD object bounds with the 1/4096 world-to-map scale.
    assert _field_value(snapshot, "WRLD/20:Object Bounds/0:Min/payload/0:X") == pytest.approx(-100.0 * 0.00024414, abs=1e-5)
    assert _field_value(snapshot, "WRLD/20:Object Bounds/1:Max/payload/1:Y") == pytest.approx(400.0 * 0.00024414, abs=1e-5)
    assert _field_value(snapshot, "WRLD/24:HD LOD Diffuse Texture/payload") == "textures\\world\\lod.dds"
    assert _field_value(snapshot, "WRLD/25:HD LOD Normal Texture/payload") == "textures\\world\\lod_n.dds"

    subrecords = dict(_raw_subrecords(target, 0x01000800))
    assert subrecords[b"DATA"] == b"\x0d"
    assert subrecords[b"MNAM"] == struct.pack(
        "<iihhhhfff", 2048, 1536, -2, 3, 5, -4, -500.5, 4000.0, 45.0
    )
    assert subrecords[b"DNAM"] == struct.pack("<ff", 12.5, -3.25)
    assert subrecords[b"NAM0"] == struct.pack("<2f", -100.0, -200.0)
    assert subrecords[b"NAM9"] == struct.pack("<2f", 300.0, 400.0)
    assert subrecords[b"NAMA"] == struct.pack("<f", 2.5)
    assert parsed.masters == ["Skyrim.esm"]


def test_required_master_added_for_reference_and_group_label_remapped(
    home: Path, workspace: Path
) -> None:
    target = _target_with_refs(workspace, "MasterWorld.esp")

    plan = editing.create_worldspace(
        "MasterWorld.esp",
        name="Master World",
        editor_id="MasterWorld",
        climate="Other.esm:0x00000800",
        water="TestWater",
    )
    assert plan["status"] == "pending"
    assert plan["addedMasters"] == ["Other.esm"]
    assert plan["mastersBefore"] == ["Skyrim.esm"]
    assert plan["mastersAfter"] == ["Skyrim.esm", "Other.esm"]
    assert plan["rawFormId"] == 0x02000800
    assert plan["groupStructure"]["childrenGroup"]["labelHex"] == "00080002"
    assert plan["remappedSelfRecords"] == [
        {"signature": "CLMT", "from": "0x01000900", "to": "0x02000900"},
        {"signature": "WATR", "from": "0x01000901", "to": "0x02000901"},
        {"signature": "MUSC", "from": "0x01000902", "to": "0x02000902"},
    ]

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    reopened = editing.inspect_plugin(target)
    assert reopened["masters"] == ["Skyrim.esm", "Other.esm"]
    _group, records, child_groups = _raw_wrld_groups(target)
    assert {record.form_id for record in records} == {0x02000800}
    assert child_groups[0].label == struct.pack("<I", 0x02000800)
    subrecords = dict(_raw_subrecords(target, 0x02000800))
    assert subrecords[b"CNAM"] == struct.pack("<I", 0x01000800)
    assert subrecords[b"NAM2"] == struct.pack("<I", 0x02000901)


def test_invalid_references_fail_before_writing(home: Path, workspace: Path) -> None:
    target = _target_with_refs(workspace, "InvalidWorld.esp")
    before = target.read_bytes()

    cases = [
        ({"climate": "MissingClimate"}, "reference_not_found"),
        ({"water": "0x0100FFFF"}, "reference_not_found"),
        ({"climate": "TestWater"}, "invalid_reference_type"),
        ({"music": "$missing"}, "unknown_symbol"),
        ({"climate": "not a formid"}, "reference_not_found"),
    ]
    for kwargs, code in cases:
        with pytest.raises(EditingError) as exc_info:
            editing.create_worldspace(
                "InvalidWorld.esp", name="Invalid World", **kwargs
            )
        assert exc_info.value.code == code
        assert target.read_bytes() == before
    assert editing.list_backups() == []
    assert editing.list_plans() == []

    with pytest.raises(EditingError) as exc_info:
        editing.create_worldspace(
            "InvalidWorld.esp",
            name="Bad Map",
            map_data={"usable_width": "wide"},
        )
    assert exc_info.value.code == "invalid_map_data"
    assert target.read_bytes() == before

    with pytest.raises(EditingError) as exc_info:
        editing.create_worldspace(
            "InvalidWorld.esp",
            name="Bad Grid",
            grid={"nw_cell_x": 1, "unexpected": 2},
        )
    assert exc_info.value.code == "invalid_grid"
    assert target.read_bytes() == before


def test_template_worldspace_clone_overlays_fields_and_adds_children_group(
    home: Path, workspace: Path
) -> None:
    target = workspace / "TemplateWorld.esp"
    texture = b"textures\\template\\lod.dds\x00"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"WRLD",
                    [
                        _wrld_template(
                            0x01000900,
                            "TemplateWorldspace",
                            "Template World",
                            extra=_sub(b"TNAM", texture),
                        )
                    ],
                )
            ],
        )
    )

    plan = editing.create_worldspace(
        "TemplateWorld.esp",
        template="TemplateWorldspace",
        name="Cloned World",
        editor_id="ClonedWorld",
        flags=0x03,
    )
    assert plan["ok"] is True
    assert plan["source"] == "template"
    assert plan["template"]["sourceEditorId"] == "TemplateWorldspace"
    assert plan["rawFormId"] == 0x01000800
    assert plan["groupStructure"]["childrenGroup"]["labelFormId"] == "0x01000800"

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    _group_raw, records, child_groups = _raw_wrld_groups(target)
    assert {record.form_id for record in records} == {0x01000800, 0x01000900}
    assert [struct.unpack("<I", group.label)[0] for group in child_groups] == [0x01000800]
    snapshot = _snapshot(target, 0x01000800)
    assert _field_value(snapshot, "WRLD/0:Editor ID/payload") == "ClonedWorld"
    assert _field_value(snapshot, "WRLD/3:Name/payload") == "Cloned World"
    assert _field_value(snapshot, "WRLD/19:Flags/payload") == 0x03
    assert _field_value(snapshot, "WRLD/24:HD LOD Diffuse Texture/payload") == "textures\\template\\lod.dds"


def test_worldspace_symbolic_reference_and_mcp_tool_plan_composition(
    home: Path, workspace: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import record_create, worldspace_create

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_worldspace_create" in tools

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
    record_create.register(fake, call, object(), object())
    worldspace_create.register(fake, call, object(), object())

    target = workspace / "SymbolWorld.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    climate = editing.create_record(
        "SymbolWorld.esp",
        signature="CLMT",
        editor_id="SymbolClimate",
        subrecords=[],
        symbol="$clmt",
    )
    plan_id = climate["planId"]
    assert climate["formId"] == "0x01000800"
    water = editing.create_record(
        "SymbolWorld.esp",
        signature="WATR",
        editor_id="SymbolWater",
        subrecords=[],
        symbol="$watr",
        plan_id=plan_id,
    )
    assert water["formId"] == "0x01000801"

    preview = fake.tools["skyrim_worldspace_create"](
        None,
        "SymbolWorld.esp",
        name="Symbol World",
        editor_id="SymbolWorld",
        climate="$clmt",
        water="$watr",
        plan_id=plan_id,
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "worldspace_create"
    assert preview["formId"] == "0x01000802"
    assert preview["references"]["climate"]["symbol"] == "$clmt"
    assert preview["references"]["water"]["symbol"] == "$watr"
    assert target.read_bytes() == before

    applied = editing.apply_plan(plan_id)
    assert applied["status"] == "applied"
    assert target.read_bytes() != before
    _group_raw, records, child_groups = _raw_wrld_groups(target)
    assert {record.form_id for record in records} == {0x01000802}
    assert child_groups[0].label == struct.pack("<I", 0x01000802)
    snapshot = _snapshot(target, 0x01000802)
    assert _field_value(snapshot, "WRLD/9:Climate/payload") == 0x01000800
    assert _field_value(snapshot, "WRLD/10:Water/payload") == 0x01000801

    refused = fake.tools["skyrim_worldspace_create"](
        None,
        "SymbolWorld.esp",
        name="Bad Ref",
        climate="MissingClimate",
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "reference_not_found"
