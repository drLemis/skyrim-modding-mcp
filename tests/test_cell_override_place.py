"""Tests for exterior CELL overrides and reference injection."""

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


def _simple(signature: bytes, form_id: int, editor_id: str) -> bytes:
    return _record(signature, form_id, _sub(b"EDID", editor_id.encode("utf-8") + b"\x00"))


def _wrld_record(form_id: int, editor_id: str, name: str = "World") -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00") + _sub(
        b"FULL", name.encode("utf-8") + b"\x00"
    )
    return _record(b"WRLD", form_id, payload)


def _cell_record(
    form_id: int,
    editor_id: str,
    name: str,
    x: int,
    y: int,
    *,
    flags: int = 0x2,
    land_flags: int = 5,
) -> bytes:
    payload = (
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
        + _sub(b"FULL", name.encode("utf-8") + b"\x00")
        + _sub(b"DATA", struct.pack("<H", flags))
        + _sub(b"XCLC", struct.pack("<iiBxxx", x, y, land_flags))
    )
    return _record(b"CELL", form_id, payload)


def _refr_record(form_id: int, base_form_id: int) -> bytes:
    payload = _sub(b"NAME", struct.pack("<I", base_form_id)) + _sub(
        b"DATA", struct.pack("<6f", 1.0, 2.0, 3.0, 0.0, 0.0, 0.0)
    )
    return _record(b"REFR", form_id, payload)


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


def _block_label(x: int, y: int, size: int) -> bytes:
    return struct.pack("<HH", (y // size) & 0xFFFF, (x // size) & 0xFFFF)


def _exterior_groups(
    *,
    world_form_id: int,
    cell_record: bytes,
    cell_raw_form_id: int,
    x: int,
    y: int,
    extra_cell_children: list[bytes] | None = None,
    extra_groups: list[bytes] | None = None,
) -> list[bytes]:
    block_label = _block_label(x, y, 32)
    subblock_label = _block_label(x, y, 8)
    cell_label = struct.pack("<I", cell_raw_form_id)
    subblock_children = [cell_record] + list(extra_cell_children or [])
    groups = [
        _group(
            b"WRLD",
            [
                _wrld_record(world_form_id, "OverrideWorld", "Override World"),
                _group(
                    struct.pack("<I", world_form_id),
                    [
                        _group(
                            block_label,
                            [
                                _group(
                                    subblock_label,
                                    subblock_children,
                                    group_type=5,
                                )
                            ],
                            group_type=4,
                        )
                    ],
                    group_type=1,
                ),
            ],
        )
    ]
    groups.extend(extra_groups or [])
    return groups


def _source_cell_plugin(
    path: Path,
    *,
    masters: list[str] | None = None,
    world_form_id: int = 0x01000900,
    cell_form_id: int = 0x01000800,
    x: int = 37,
    y: int = -17,
    flags: int = 0x2,
    land_flags: int = 5,
    editor_id: str = "OverrideCell",
    name: str = "Override Cell",
    include_master_child: bool = True,
) -> Path:
    masters = ["Skyrim.esm"] if masters is None else masters
    cell = _cell_record(
        cell_form_id,
        editor_id,
        name,
        x,
        y,
        flags=flags,
        land_flags=land_flags,
    )
    extra_children: list[bytes] = []
    if include_master_child:
        cell_label = struct.pack("<I", cell_form_id)
        extra_children.append(
            _group(
                cell_label,
                [
                    _group(
                        cell_label,
                        [_refr_record(0x01000C00, 0x01000B00)],
                        group_type=8,
                    ),
                    _group(cell_label, [], group_type=9),
                ],
                group_type=6,
            )
        )
    extra_groups = [
        _group(b"STAT", [_simple(b"STAT", 0x01000B00, "SourceStat")])
    ]
    path.write_bytes(
        _plugin_bytes(
            masters,
            _exterior_groups(
                world_form_id=world_form_id,
                cell_record=cell,
                cell_raw_form_id=cell_form_id,
                x=x,
                y=y,
                extra_cell_children=extra_children,
                extra_groups=extra_groups,
            ),
        )
    )
    return path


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


def _cell_children_group(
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


def test_cell_override_preview_apply_preserves_fields_and_group_path(
    home: Path, workspace: Path
) -> None:
    source = _source_cell_plugin(workspace / "SourceCells.esp")
    target = workspace / "OverrideTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    plan = editing.override_cell(
        "SourceCells.esp", "0x01000800", "OverrideTarget.esp"
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "cell_override"
    assert plan["signature"] == "CELL"
    assert plan["formId"] == "0x01000800"
    assert plan["rawFormId"] == 0x01000800
    assert plan["sourceFormId"] == "0x01000800"
    assert plan["origin"] == "SourceCells.esp"
    assert plan["objectId"] == "0x000800"
    assert plan["editorId"] == "OverrideCell"
    assert plan["interior"] is False
    assert plan["flags"] == 0x2
    assert plan["grid"]["x"] == 37
    assert plan["grid"]["y"] == -17
    assert plan["grid"]["flags"] == 5
    assert plan["addedMasters"] == ["SourceCells.esp"]
    assert plan["mastersAfter"] == ["Skyrim.esm", "SourceCells.esp"]
    assert plan["replaced"] is False
    assert plan["worldspace"]["formId"] == "0x01000900"
    assert plan["worldspace"]["editorId"] == "OverrideWorld"
    structure = plan["groupStructure"]
    assert structure["recordGroup"] == {"label": "WRLD", "type": 0}
    assert structure["worldspaceChildren"]["groupType"] == 1
    assert structure["worldspaceChildren"]["labelFormId"] == "0x01000900"
    assert structure["exteriorBlock"]["groupType"] == 4
    assert structure["exteriorBlock"]["labelHex"] == "ffff0100"
    assert structure["exteriorBlock"]["label"] == {"y": -1, "x": 1}
    assert structure["exteriorSubblock"]["groupType"] == 5
    assert structure["exteriorSubblock"]["labelHex"] == "fdff0400"
    assert structure["exteriorSubblock"]["label"] == {"y": -3, "x": 4}
    assert structure["cellChildren"]["groupType"] == 6
    assert structure["cellChildren"]["labelFormId"] == "0x01000800"
    assert structure["cellChildren"]["labelHex"] == "00080001"
    assert structure["cellChildren"]["created"] is True
    assert structure["persistentChildren"]["groupType"] == 8
    assert structure["temporaryChildren"]["groupType"] == 9
    assert plan["verification"]["reopenedWith"] == "bethkit"
    assert plan["verification"]["cellOverrideVerified"] is True
    assert plan["verification"]["groupHierarchyVerified"] is True
    assert plan["verification"]["recordDataPreserved"] is True
    assert plan["preview"]["cellOverride"]["action"] == "cell_override"
    assert "Overrode CELL 0x01000800" in plan["preview"]["summary"]
    assert target.read_bytes() == before
    assert editing.list_plans()[0]["status"] == "pending"

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert applied["backupId"]
    assert target.read_bytes() != before

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    record, ancestors, parent_children, record_index = _find_record_path(
        parsed, 0x01000800, b"CELL"
    )
    assert record.signature == b"CELL"
    assert [(group.group_type, group.label) for group in ancestors] == [
        (0, b"WRLD"),
        (1, struct.pack("<I", 0x01000900)),
        (4, _block_label(37, -17, 32)),
        (5, _block_label(37, -17, 8)),
    ]
    children = _cell_children_group(parent_children, record_index, 0x01000800)
    assert [(child.group_type, child.label) for child in children.children] == [
        (8, struct.pack("<I", 0x01000800)),
        (9, struct.pack("<I", 0x01000800)),
    ]
    assert all(
        isinstance(child, RawGroup) and child.children == []
        for child in children.children
    )
    from skyrim_modding_mcp.editing import records as editing_records

    assert all(
        item.form_id != 0x01000C00
        for item in editing_records._iter_records(parsed.children)
    )

    source_parsed = editing.parse_plugin_bytes(source.read_bytes(), name=source.name)
    source_cell, _source_ancestors, _source_parent, _source_index = _find_record_path(
        source_parsed, 0x01000800, b"CELL"
    )
    assert record.data == source_cell.data
    assert record.flags == source_cell.flags
    assert record.header_tail == source_cell.header_tail

    snapshot = _snapshot(target, 0x01000800)
    assert _field_value(snapshot, "CELL/0:Editor ID/payload") == "OverrideCell"
    assert _field_value(snapshot, "CELL/1:Name/payload") == "Override Cell"
    assert _field_value(snapshot, "CELL/2:Flags/payload") == 0x2
    assert _field_value(snapshot, "CELL/3:Grid/payload/0:X") == 37
    assert _field_value(snapshot, "CELL/3:Grid/payload/1:Y") == -17
    assert _field_value(snapshot, "CELL/3:Grid/payload/2:Land Flags") == 5
    raw = dict(_raw_subrecords(target, 0x01000800))
    assert raw[b"DATA"] == struct.pack("<H", 0x2)
    assert raw[b"XCLC"] == struct.pack("<iiBxxx", 37, -17, 5)
    assert editing.inspect_plugin(target)["masters"] == [
        "Skyrim.esm",
        "SourceCells.esp",
    ]


def test_place_persistent_and_temporary_references_in_overridden_exterior_cell(
    home: Path, workspace: Path
) -> None:
    _source_cell_plugin(workspace / "SourceCells.esp")
    target = workspace / "InjectTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))

    overridden = editing.override_cell(
        "SourceCells.esp", "OverrideCell", "InjectTarget.esp", apply=True
    )
    assert overridden["status"] == "applied"
    assert overridden["formId"] == "0x01000800"

    persistent = editing.place_reference(
        "InjectTarget.esp",
        base="SourceCells.esp:0x000B00",
        cell="OverrideCell",
        position=[11.0, 12.0, 13.0],
        rotation=[0.0, 0.0, 0.25],
        persistent=True,
        editor_id="PersistentRef",
        apply=True,
    )
    assert persistent["status"] == "applied"
    assert persistent["signature"] == "REFR"
    assert persistent["formId"] == "0x02000800"
    assert persistent["persistent"] is True
    assert persistent["flags"] == 0x400
    assert persistent["cell"]["formId"] == "0x01000800"
    assert persistent["cell"]["interior"] is False
    assert persistent["cell"]["grid"]["x"] == 37
    assert persistent["cell"]["grid"]["y"] == -17
    assert persistent["groupStructure"]["targetGroup"]["groupType"] == 8
    assert persistent["groupStructure"]["targetGroup"]["labelFormId"] == "0x01000800"
    assert persistent["verification"]["groupPlacementVerified"] is True

    temporary = editing.place_reference(
        "InjectTarget.esp",
        base="SourceCells.esp:0x000B00",
        cell="OverrideCell",
        position=[21.0, 22.0, 23.0],
        persistent=False,
        apply=True,
    )
    assert temporary["status"] == "applied"
    assert temporary["signature"] == "REFR"
    assert temporary["formId"] == "0x02000801"
    assert temporary["persistent"] is False
    assert temporary["flags"] == 0
    assert temporary["groupStructure"]["targetGroup"]["groupType"] == 9
    assert temporary["groupStructure"]["targetGroup"]["labelFormId"] == "0x01000800"
    assert temporary["verification"]["groupPlacementVerified"] is True

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    cell_record, cell_ancestors, cell_parent, cell_index = _find_record_path(
        parsed, 0x01000800, b"CELL"
    )
    assert cell_record.signature == b"CELL"
    assert [(group.group_type, group.label) for group in cell_ancestors] == [
        (0, b"WRLD"),
        (1, struct.pack("<I", 0x01000900)),
        (4, _block_label(37, -17, 32)),
        (5, _block_label(37, -17, 8)),
    ]
    children = _cell_children_group(cell_parent, cell_index, 0x01000800)
    persistent_group = _child_group(children, 0x01000800, 8)
    temporary_group = _child_group(children, 0x01000800, 9)
    assert [
        child.form_id for child in persistent_group.children if isinstance(child, RawRecord)
    ] == [0x02000800]
    assert [
        child.form_id for child in temporary_group.children if isinstance(child, RawRecord)
    ] == [0x02000801]

    for ref_form_id, group_type in ((0x02000800, 8), (0x02000801, 9)):
        _ref, ref_ancestors, _parent, _index = _find_record_path(
            parsed, ref_form_id, b"REFR"
        )
        assert [(group.group_type, group.label) for group in ref_ancestors] == [
            (group.group_type, group.label) for group in cell_ancestors
        ] + [(6, struct.pack("<I", 0x01000800)), (group_type, struct.pack("<I", 0x01000800))]

    persistent_raw = dict(_raw_subrecords(target, 0x02000800))
    assert persistent_raw[b"NAME"] == struct.pack("<I", 0x01000B00)
    assert persistent_raw[b"DATA"] == struct.pack(
        "<6f", 11.0, 12.0, 13.0, 0.0, 0.0, 0.25
    )
    temporary_raw = dict(_raw_subrecords(target, 0x02000801))
    assert temporary_raw[b"NAME"] == struct.pack("<I", 0x01000B00)
    assert temporary_raw[b"DATA"] == struct.pack(
        "<6f", 21.0, 22.0, 23.0, 0.0, 0.0, 0.0
    )


def test_cell_override_and_place_reference_compose_in_one_plan(
    home: Path, workspace: Path
) -> None:
    _source_cell_plugin(workspace / "SourceCells.esp")
    target = workspace / "ComposeTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    preview = editing.override_cell(
        "SourceCells.esp", "0x01000800", "ComposeTarget.esp"
    )
    assert preview["status"] == "pending"
    plan_id = preview["planId"]
    assert target.read_bytes() == before

    ref_preview = editing.place_reference(
        "ComposeTarget.esp",
        base="SourceCells.esp:0x000B00",
        cell="OverrideCell",
        position=[4.0, 5.0, 6.0],
        persistent=True,
        plan_id=plan_id,
    )
    assert ref_preview["status"] == "pending"
    assert ref_preview["formId"] == "0x02000800"
    assert ref_preview["cell"]["formId"] == "0x01000800"
    assert target.read_bytes() == before
    assert len(editing.list_plans()) == 1

    applied = editing.apply_plan(plan_id)
    assert applied["status"] == "applied"
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    cell_record, cell_ancestors, cell_parent, cell_index = _find_record_path(
        parsed, 0x01000800, b"CELL"
    )
    assert cell_record.signature == b"CELL"
    assert [(group.group_type, group.label) for group in cell_ancestors] == [
        (0, b"WRLD"),
        (1, struct.pack("<I", 0x01000900)),
        (4, _block_label(37, -17, 32)),
        (5, _block_label(37, -17, 8)),
    ]
    children = _cell_children_group(cell_parent, cell_index, 0x01000800)
    persistent_group = _child_group(children, 0x01000800, 8)
    assert [
        child.form_id for child in persistent_group.children if isinstance(child, RawRecord)
    ] == [0x02000800]


def test_place_reference_creates_missing_type_6_8_9_children_groups(
    home: Path, workspace: Path
) -> None:
    target = workspace / "MissingGroupsTarget.esp"
    world_form_id = 0x01000900
    cell_form_id = 0x01000800
    cell = _cell_record(cell_form_id, "BareCell", "Bare Cell", 37, -17)
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            _exterior_groups(
                world_form_id=world_form_id,
                cell_record=cell,
                cell_raw_form_id=cell_form_id,
                x=37,
                y=-17,
                extra_groups=[
                    _group(b"STAT", [_simple(b"STAT", 0x01000A00, "BareStat")])
                ],
            ),
        )
    )
    parsed_before = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    _cell, ancestors_before, _parent_before, _index_before = _find_record_path(
        parsed_before, cell_form_id, b"CELL"
    )
    assert [(group.group_type) for group in ancestors_before] == [0, 1, 4, 5]

    persistent = editing.place_reference(
        "MissingGroupsTarget.esp",
        base="BareStat",
        cell="BareCell",
        position=[1.0, 2.0, 3.0],
        persistent=True,
        apply=True,
    )
    assert persistent["status"] == "applied"
    assert persistent["formId"] == "0x01000801"
    assert persistent["groupStructure"]["targetGroup"]["groupType"] == 8
    assert persistent["groupStructure"]["targetGroup"]["labelFormId"] == "0x01000800"
    assert persistent["verification"]["groupPlacementVerified"] is True

    temporary = editing.place_reference(
        "MissingGroupsTarget.esp",
        base="BareStat",
        cell="BareCell",
        position=[4.0, 5.0, 6.0],
        persistent=False,
        apply=True,
    )
    assert temporary["status"] == "applied"
    assert temporary["formId"] == "0x01000802"
    assert temporary["groupStructure"]["targetGroup"]["groupType"] == 9

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    cell_record, cell_ancestors, cell_parent, cell_index = _find_record_path(
        parsed, cell_form_id, b"CELL"
    )
    assert cell_record.signature == b"CELL"
    assert [(group.group_type, group.label) for group in cell_ancestors] == [
        (0, b"WRLD"),
        (1, struct.pack("<I", world_form_id)),
        (4, _block_label(37, -17, 32)),
        (5, _block_label(37, -17, 8)),
    ]
    children = _cell_children_group(cell_parent, cell_index, cell_form_id)
    assert {child.group_type for child in children.children if isinstance(child, RawGroup)} == {
        8,
        9,
    }
    persistent_group = _child_group(children, cell_form_id, 8)
    temporary_group = _child_group(children, cell_form_id, 9)
    assert [
        child.form_id for child in persistent_group.children if isinstance(child, RawRecord)
    ] == [0x01000801]
    assert [
        child.form_id for child in temporary_group.children if isinstance(child, RawRecord)
    ] == [0x01000802]


def test_cell_override_refuses_existing_and_replace_preserves_local_children(
    home: Path, workspace: Path
) -> None:
    source = _source_cell_plugin(workspace / "SourceCells.esp")
    target = workspace / "ReplaceCellTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    first = editing.override_cell(
        "SourceCells.esp", "0x01000800", "ReplaceCellTarget.esp", apply=True
    )
    assert first["status"] == "applied"
    placed = editing.place_reference(
        "ReplaceCellTarget.esp",
        base="SourceCells.esp:0x000B00",
        cell="OverrideCell",
        position=[7.0, 8.0, 9.0],
        persistent=True,
        apply=True,
    )
    assert placed["status"] == "applied"
    assert placed["formId"] == "0x02000800"
    before_refused = target.read_bytes()

    with pytest.raises(EditingError) as exc_info:
        editing.override_cell("SourceCells.esp", "0x01000800", "ReplaceCellTarget.esp")
    assert exc_info.value.code == "record_exists"
    assert exc_info.value.to_dict()["signature"] == "CELL"
    assert target.read_bytes() == before_refused

    _source_cell_plugin(
        source,
        name="Updated Override Cell",
        flags=0x4,
        land_flags=9,
        include_master_child=False,
    )
    replace_preview = editing.override_cell(
        "SourceCells.esp",
        "0x01000800",
        "ReplaceCellTarget.esp",
        replace=True,
    )
    assert replace_preview["status"] == "pending"
    assert replace_preview["replaced"] is True
    assert replace_preview["cell"]["replaced"] is True
    assert replace_preview["groupStructure"]["cellChildren"]["preserved"] is True
    assert replace_preview["groupStructure"]["cellChildren"]["created"] is False
    assert replace_preview["verification"]["childrenGroupPreservedCount"] == 1
    assert target.read_bytes() == before_refused

    applied = editing.apply_plan(replace_preview["planId"])
    assert applied["status"] == "applied"
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    cell_record, cell_ancestors, cell_parent, cell_index = _find_record_path(
        parsed, 0x01000800, b"CELL"
    )
    assert [(group.group_type, group.label) for group in cell_ancestors] == [
        (0, b"WRLD"),
        (1, struct.pack("<I", 0x01000900)),
        (4, _block_label(37, -17, 32)),
        (5, _block_label(37, -17, 8)),
    ]
    assert _field_value(_snapshot(target, 0x01000800), "CELL/1:Name/payload") == (
        "Updated Override Cell"
    )
    assert _field_value(_snapshot(target, 0x01000800), "CELL/2:Flags/payload") == 0x4
    children = _cell_children_group(cell_parent, cell_index, 0x01000800)
    persistent_group = _child_group(children, 0x01000800, 8)
    assert [
        child.form_id for child in persistent_group.children if isinstance(child, RawRecord)
    ] == [0x02000800]
    assert cell_record.signature == b"CELL"


def test_cell_override_from_master_adds_master_and_remaps_target_self_records(
    home: Path, workspace: Path
) -> None:
    source = _source_cell_plugin(
        workspace / "MasterCells.esm",
        masters=[],
        world_form_id=0x00000900,
        cell_form_id=0x00000800,
        editor_id="MasterExteriorCell",
        name="Master Exterior Cell",
        include_master_child=False,
    )
    assert source.is_file()
    target = workspace / "MasterAddTarget.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"STAT", [_simple(b"STAT", 0x01000A00, "LocalStat")])],
        )
    )

    preview = editing.override_cell(
        "MasterCells.esm", "0x00000800", "MasterAddTarget.esp"
    )
    assert preview["status"] == "pending"
    assert preview["origin"] == "MasterCells.esm"
    assert preview["formId"] == "0x01000800"
    assert preview["sourceFormId"] == "0x00000800"
    assert preview["worldspace"]["formId"] == "0x01000900"
    assert preview["worldspace"]["sourceFormId"] == "0x00000900"
    assert preview["addedMasters"] == ["MasterCells.esm"]
    assert preview["mastersAfter"] == ["Skyrim.esm", "MasterCells.esm"]
    assert preview["remappedSelfRecords"] == [
        {"signature": "STAT", "from": "0x01000A00", "to": "0x02000A00"}
    ]
    applied = editing.apply_plan(preview["planId"])
    assert applied["status"] == "applied"

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    cell_record, cell_ancestors, cell_parent, cell_index = _find_record_path(
        parsed, 0x01000800, b"CELL"
    )
    assert cell_record.signature == b"CELL"
    assert [(group.group_type, group.label) for group in cell_ancestors] == [
        (0, b"WRLD"),
        (1, struct.pack("<I", 0x01000900)),
        (4, _block_label(37, -17, 32)),
        (5, _block_label(37, -17, 8)),
    ]
    children = _cell_children_group(cell_parent, cell_index, 0x01000800)
    assert [(child.group_type, child.label) for child in children.children] == [
        (8, struct.pack("<I", 0x01000800)),
        (9, struct.pack("<I", 0x01000800)),
    ]
    _stat, _stat_ancestors, _stat_parent, _stat_index = _find_record_path(
        parsed, 0x02000A00, b"STAT"
    )
    assert _field_value(_snapshot(target, 0x01000800), "CELL/1:Name/payload") == (
        "Master Exterior Cell"
    )
    assert editing.inspect_plugin(target)["masters"] == [
        "Skyrim.esm",
        "MasterCells.esm",
    ]


def test_cell_override_keeps_target_local_cell_with_same_raw_form_id(
    home: Path, workspace: Path
) -> None:
    _source_cell_plugin(workspace / "SourceCells.esp")
    target = workspace / "LocalCellCollision.esp"
    local_cell = _cell_record(0x01000800, "LocalCell", "Local Cell", 0, 0)
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            _exterior_groups(
                world_form_id=0x01000900,
                cell_record=local_cell,
                cell_raw_form_id=0x01000800,
                x=0,
                y=0,
            ),
        )
    )

    applied = editing.override_cell(
        "SourceCells.esp", "0x01000800", "LocalCellCollision.esp", apply=True
    )
    assert applied["status"] == "applied"
    assert applied["replaced"] is False
    assert applied["addedMasters"] == ["SourceCells.esp"]
    assert applied["formId"] == "0x01000800"
    remapped = {
        (entry["signature"], entry["from"]): entry["to"]
        for entry in applied["remappedSelfRecords"]
    }
    assert remapped[("CELL", "0x01000800")] == "0x02000800"
    assert remapped[("WRLD", "0x01000900")] == "0x02000900"

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    override_cell, override_ancestors, _parent, _index = _find_record_path(
        parsed, 0x01000800, b"CELL"
    )
    assert override_cell.signature == b"CELL"
    assert [(group.group_type, group.label) for group in override_ancestors] == [
        (0, b"WRLD"),
        (1, struct.pack("<I", 0x01000900)),
        (4, _block_label(37, -17, 32)),
        (5, _block_label(37, -17, 8)),
    ]
    local_record, local_ancestors, _local_parent, _local_index = _find_record_path(
        parsed, 0x02000800, b"CELL"
    )
    assert local_record.signature == b"CELL"
    assert [(group.group_type, group.label) for group in local_ancestors] == [
        (0, b"WRLD"),
        (1, struct.pack("<I", 0x02000900)),
        (4, _block_label(0, 0, 32)),
        (5, _block_label(0, 0, 8)),
    ]
    assert _field_value(_snapshot(target, 0x02000800), "CELL/1:Name/payload") == (
        "Local Cell"
    )
    assert _field_value(_snapshot(target, 0x01000800), "CELL/1:Name/payload") == (
        "Override Cell"
    )


def test_cell_override_validates_inputs_and_refuses_official_master(
    home: Path, workspace: Path
) -> None:
    _source_cell_plugin(workspace / "SourceCells.esp")
    target = workspace / "ValidationTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    cases = [
        (("SourceCells.esp", "MissingCell", "ValidationTarget.esp"), "record_not_found"),
        (("SourceCells.esp", "0x01000800", "MissingTarget.esp"), "plugin_not_found"),
    ]
    for args, code in cases:
        with pytest.raises(EditingError) as exc_info:
            editing.override_cell(*args)
        assert exc_info.value.code == code
        assert target.read_bytes() == before
    assert editing.list_plans() == []
    assert editing.list_backups() == []

    official = workspace / "Skyrim.esm"
    official.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    official_before = official.read_bytes()
    with pytest.raises(EditingError) as exc_info:
        editing.override_cell("SourceCells.esp", "0x01000800", "Skyrim.esm")
    assert exc_info.value.code == "official_master"
    assert official.read_bytes() == official_before

    interior_source = workspace / "InteriorSource.esp"
    interior_cell = _record(
        b"CELL",
        0x01000800,
        _sub(b"EDID", b"InteriorOnly\x00")
        + _sub(b"DATA", struct.pack("<H", 1)),
    )
    interior_source.write_bytes(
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
                                    [interior_cell],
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
    with pytest.raises(EditingError) as exc_info:
        editing.override_cell("InteriorSource.esp", "0x01000800", "ValidationTarget.esp")
    assert exc_info.value.code == "cell_not_exterior"
    assert target.read_bytes() == before


def test_mcp_cell_override_tool_registration_preview_and_apply(
    home: Path, workspace: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import cell_override

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_cell_override" in tools

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, object] = {}

        def tool(self, annotations=None):
            def decorate(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    fake = FakeMCP()
    cell_override.register(
        fake,
        lambda ctx, fn: fn(None),
        object(),
        object(),
    )
    _source_cell_plugin(workspace / "McpSourceCells.esp")
    target = workspace / "McpCellTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    preview = fake.tools["skyrim_cell_override"](
        None, "McpSourceCells.esp", "0x01000800", "McpCellTarget.esp"
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "cell_override"
    assert preview["formId"] == "0x01000800"
    assert preview["addedMasters"] == ["McpSourceCells.esp"]
    assert preview["groupStructure"]["worldspaceChildren"]["labelFormId"] == "0x01000900"
    assert target.read_bytes() == before

    refused = fake.tools["skyrim_cell_override"](
        None, "McpSourceCells.esp", "MissingCell", "McpCellTarget.esp"
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "record_not_found"
    assert target.read_bytes() == before

    applied = fake.tools["skyrim_cell_override"](
        None, "McpSourceCells.esp", "OverrideCell", "McpCellTarget.esp", apply=True
    )
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert applied["formId"] == "0x01000800"
    assert applied["backupId"]
    assert target.read_bytes() != before
