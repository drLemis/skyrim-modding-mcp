"""Tests for load-door and portal authoring."""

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


def _door_record(
    form_id: int,
    editor_id: str,
    name: str = "Template Door",
    model: str = "Architecture\\Doors\\Template.nif",
) -> bytes:
    payload = (
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
        + _sub(b"FULL", name.encode("utf-8") + b"\x00")
        + _sub(b"MODL", model.encode("utf-8") + b"\x00")
        + _sub(b"DATA", b"\x00")
    )
    return _record(b"DOOR", form_id, payload)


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
    description: str = "Synthetic plugin",
) -> bytes:
    body = b"".join(groups)
    record_count = _count_records(body)
    subrecords = _sub(b"HEDR", struct.pack("<fII", 1.71, record_count, 0x1000))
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


def _block_label(x: int, y: int, size: int) -> bytes:
    return struct.pack("<HH", (y // size) & 0xFFFF, (x // size) & 0xFFFF)


def _exterior_groups(
    *,
    world_form_id: int,
    cell_record: bytes,
    cell_form_id: int,
    x: int,
    y: int,
) -> list[bytes]:
    block_label = _block_label(x, y, 32)
    subblock_label = _block_label(x, y, 8)
    cell_label = struct.pack("<I", cell_form_id)
    return [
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
                                    [cell_record],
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


def _source_cell_plugin(path: Path) -> Path:
    world_form_id = 0x01000900
    cell_form_id = 0x01000800
    cell = _cell_record(cell_form_id, "OverrideCell", "Override Cell", 37, -17)
    path.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            _exterior_groups(
                world_form_id=world_form_id,
                cell_record=cell,
                cell_form_id=cell_form_id,
                x=37,
                y=-17,
            ),
        )
    )
    return path


def _target_with_world(workspace: Path, name: str = "DoorWorld.esp") -> Path:
    target = workspace / name
    world_form_id = 0x01000900
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"WRLD",
                    [
                        _wrld_record(world_form_id, "DoorWorld", "Door World"),
                        _group(struct.pack("<I", world_form_id), [], group_type=1),
                    ],
                )
            ],
        )
    )
    return target


def _raw_subrecords(path: Path, form_id: int) -> dict[bytes, bytes]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        return {
            bytes(record.subrecord_at(index).signature): bytes(
                record.subrecord_at(index).raw_bytes
            )
            for index in range(record.subrecord_count())
        }


def _raw_subrecord_order(path: Path, form_id: int) -> list[bytes]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        return [
            bytes(record.subrecord_at(index).signature)
            for index in range(record.subrecord_count())
        ]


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


def _bethkit_record(path: Path, form_id: int):
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        return bytes(record.signature), int(record.form_id), int(record.flags)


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


def _create_cells(
    workspace: Path,
    target_name: str = "DoorPair.esp",
) -> tuple[Path, str, str]:
    target = _target_with_world(workspace, target_name)
    interior = editing.create_cell(
        target_name,
        name="Test Interior",
        editor_id="DoorInteriorCell",
        interior=True,
        apply=True,
    )
    exterior = editing.create_cell(
        target_name,
        name="Test Exterior",
        editor_id="DoorExteriorCell",
        worldspace="DoorWorld",
        grid_x=10,
        grid_y=10,
        apply=True,
    )
    assert interior["status"] == "applied"
    assert exterior["status"] == "applied"
    return target, str(exterior["formId"]), str(interior["formId"])


def test_new_cell_door_pair_preview_apply_xtel_and_reopen(
    home: Path, workspace: Path
) -> None:
    target, exterior_cell_id, interior_cell_id = _create_cells(workspace)
    before = target.read_bytes()
    before_plans = len(editing.list_plans())
    before_backups = len(editing.list_backups())

    preview = editing.create_door(
        "DoorPair.esp",
        editor_id="TestDoorBase",
        subrecords=[
            {"signature": "FULL", "payload": {"hex": b"Test Door\x00".hex()}},
            {
                "signature": "MODL",
                "payload": {"hex": b"Architecture\\Doors\\TestDoor.nif\x00".hex()},
            },
        ],
        exterior={
            "cell": "DoorExteriorCell",
            "position": [100.0, 200.0, 300.0],
            "rotation": [0.0, 0.0, 1.25],
            "destination_position": [11.0, 12.0, 13.0],
            "destination_rotation": [0.0, 0.0, 0.5],
            "editor_id": "TestDoorExt",
            "symbol": "$doorExt",
        },
        interior={
            "cell": "DoorInteriorCell",
            "position": [11.0, 12.0, 13.0],
            "rotation": [0.0, 0.0, 0.5],
            "destination_position": [100.0, 200.0, 300.0],
            "destination_rotation": [0.0, 0.0, 1.25],
            "editor_id": "TestDoorInt",
            "symbol": "$doorInt",
        },
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "door_create"
    assert preview["signature"] == "DOOR"
    assert preview["editorId"] == "TestDoorBase"
    assert preview["baseRecord"]["signature"] == "DOOR"
    assert preview["door"]["source"] == "raw"
    assert preview["exterior"]["signature"] == "REFR"
    assert preview["interior"]["signature"] == "REFR"
    assert preview["exterior"]["base"]["signature"] == "DOOR"
    assert preview["exterior"]["base"]["formId"] == preview["formId"]
    assert preview["interior"]["base"]["formId"] == preview["formId"]
    assert preview["exterior"]["symbol"] == "$doorExt"
    assert preview["interior"]["symbol"] == "$doorInt"
    base_raw = preview["rawFormId"]
    ext_raw = preview["exterior"]["rawFormId"]
    int_raw = preview["interior"]["rawFormId"]
    assert ext_raw != base_raw and int_raw not in (base_raw, ext_raw)
    assert preview["exterior"]["xtel"]["destinationFormId"] == f"0x{int_raw:08X}"
    assert preview["interior"]["xtel"]["destinationFormId"] == f"0x{ext_raw:08X}"
    assert preview["exterior"]["xtel"]["payloadHex"] == editing.encode_xtel(
        int_raw, [11.0, 12.0, 13.0], [0.0, 0.0, 0.5]
    ).hex()
    assert preview["interior"]["xtel"]["payloadHex"] == editing.encode_xtel(
        ext_raw, [100.0, 200.0, 300.0], [0.0, 0.0, 1.25]
    ).hex()
    assert preview["groupStructure"]["exterior"]["cellFormId"] == exterior_cell_id
    assert preview["groupStructure"]["interior"]["cellFormId"] == interior_cell_id
    assert preview["verification"]["reopenedWith"] == "bethkit"
    assert preview["verification"]["xtelVerified"] is True
    assert preview["verification"]["reciprocalLinksVerified"] is True
    assert preview["verification"]["groupPlacementVerified"] is True
    assert preview["exterior"]["persistent"] is True
    assert preview["exterior"]["flags"] == 0x400
    assert preview["interior"]["persistent"] is True
    assert target.read_bytes() == before
    assert len(editing.list_plans()) == before_plans + 1
    assert len(editing.list_backups()) == before_backups

    applied = editing.apply_plan(preview["planId"])
    assert applied["status"] == "applied"
    assert applied["backupId"]
    assert target.read_bytes() != before

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    base_record, _base_ancestors, _base_parent, _base_index = _find_record_path(
        parsed, base_raw, b"DOOR"
    )
    assert _bethkit_record(target, base_raw) == (b"DOOR", base_raw, 0)
    base_subs = dict(editing.parse_subrecords(base_record.data))
    assert base_subs[b"EDID"] == b"TestDoorBase\x00"
    assert base_subs[b"FULL"] == b"Test Door\x00"
    assert base_subs[b"MODL"] == b"Architecture\\Doors\\TestDoor.nif\x00"

    ext_record, ext_ancestors, _ext_parent, _ext_index = _find_record_path(
        parsed, ext_raw, b"REFR"
    )
    int_record, int_ancestors, _int_parent, _int_index = _find_record_path(
        parsed, int_raw, b"REFR"
    )
    assert ext_record.flags == 0x400
    assert int_record.flags == 0x400
    ext_subs = dict(editing.parse_subrecords(ext_record.data))
    int_subs = dict(editing.parse_subrecords(int_record.data))
    assert ext_subs[b"NAME"] == struct.pack("<I", base_raw)
    assert int_subs[b"NAME"] == struct.pack("<I", base_raw)
    assert ext_subs[b"DATA"] == struct.pack(
        "<6f", 100.0, 200.0, 300.0, 0.0, 0.0, 1.25
    )
    assert int_subs[b"DATA"] == struct.pack(
        "<6f", 11.0, 12.0, 13.0, 0.0, 0.0, 0.5
    )
    assert ext_subs[b"XTEL"] == struct.pack(
        "<I6fI", int_raw, 11.0, 12.0, 13.0, 0.0, 0.0, 0.5, 0
    )
    assert int_subs[b"XTEL"] == struct.pack(
        "<I6fI", ext_raw, 100.0, 200.0, 300.0, 0.0, 0.0, 1.25, 0
    )
    assert len(ext_subs[b"XTEL"]) == 32
    assert len(int_subs[b"XTEL"]) == 32

    ext_cell_raw = int(preview["exterior"]["cell"]["rawFormId"])
    int_cell_raw = int(preview["interior"]["cell"]["rawFormId"])
    cell_record, cell_ancestors, _cp, _ci = _find_record_path(
        parsed, ext_cell_raw, b"CELL"
    )
    assert cell_record.signature == b"CELL"
    ext_label = struct.pack("<I", ext_cell_raw)
    assert [(group.group_type, group.label) for group in cell_ancestors] == [
        (0, b"WRLD"),
        (1, struct.pack("<I", 0x01000900)),
        (4, _block_label(10, 10, 32)),
        (5, _block_label(10, 10, 8)),
    ]
    int_label = struct.pack("<I", int_cell_raw)
    assert [(group.group_type, group.label) for group in int_ancestors[:-2]] == [
        (0, b"CELL"),
        (2, struct.pack("<I", 0)),
        (3, struct.pack("<I", 0)),
    ]
    assert [(group.group_type, group.label) for group in ext_ancestors[-2:]] == [
        (6, ext_label),
        (8, ext_label),
    ]
    assert [(group.group_type, group.label) for group in int_ancestors[-2:]] == [
        (6, int_label),
        (8, int_label),
    ]
    assert editing.inspect_plugin(target)["masters"] == ["Skyrim.esm"]


def test_exterior_override_cell_door_injection_and_temporary_group(
    home: Path, workspace: Path
) -> None:
    _source_cell_plugin(workspace / "SourceCells.esp")
    target = workspace / "OverrideDoorTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    overridden = editing.override_cell(
        "SourceCells.esp", "OverrideCell", "OverrideDoorTarget.esp", apply=True
    )
    assert overridden["status"] == "applied"
    assert overridden["formId"] == "0x01000800"
    interior = editing.create_cell(
        "OverrideDoorTarget.esp",
        name="Override Door Interior",
        editor_id="OverrideDoorInterior",
        interior=True,
        apply=True,
    )
    assert interior["status"] == "applied"
    assert interior["formId"] == "0x02000800"
    before = target.read_bytes()

    created = editing.create_door(
        "OverrideDoorTarget.esp",
        editor_id="OverrideDoorBase",
        subrecords=[
            {"signature": "FULL", "payload": {"hex": b"Override Door\x00".hex()}},
            {"signature": "MODL", "payload": {"hex": b"Doors\\Override.nif\x00".hex()}},
        ],
        exterior_cell="0x01000800",
        exterior_position=[1.0, 2.0, 3.0],
        exterior_rotation=[0.0, 0.0, 0.0],
        exterior_symbol="$outerDoor",
        exterior_persistent=False,
        interior_cell="OverrideDoorInterior",
        interior_position=[4.0, 5.0, 6.0],
        interior_rotation=[0.0, 1.0, 0.0],
        interior_symbol="$innerDoor",
    )
    assert created["ok"] is True
    assert created["status"] == "pending"
    assert created["addedMasters"] == []
    assert created["mastersAfter"] == ["Skyrim.esm", "SourceCells.esp"]
    assert created["exterior"]["cell"]["rawFormId"] == 0x01000800
    assert created["exterior"]["cell"]["origin"] == "SourceCells.esp"
    assert created["exterior"]["persistent"] is False
    assert created["exterior"]["flags"] == 0
    assert created["exterior"]["group"]["groupType"] == 9
    assert created["interior"]["group"]["groupType"] == 8
    # Destination defaults to the opposite side transforms.
    assert created["exterior"]["xtel"]["destinationPosition"] == {
        "x": 4.0,
        "y": 5.0,
        "z": 6.0,
    }
    assert created["interior"]["xtel"]["destinationPosition"] == {
        "x": 1.0,
        "y": 2.0,
        "z": 3.0,
    }
    assert target.read_bytes() == before
    applied = editing.apply_plan(created["planId"])
    assert applied["status"] == "applied"

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    ext_raw = created["exterior"]["rawFormId"]
    ext_record, ext_ancestors, _ep, _ei = _find_record_path(
        parsed, ext_raw, b"REFR"
    )
    assert ext_record.flags == 0
    # Exterior reference is injected under the overridden local CELL record.
    assert [(group.group_type, group.label) for group in ext_ancestors] == [
        (0, b"WRLD"),
        (1, struct.pack("<I", 0x01000900)),
        (4, _block_label(37, -17, 32)),
        (5, _block_label(37, -17, 8)),
        (6, struct.pack("<I", 0x01000800)),
        (9, struct.pack("<I", 0x01000800)),
    ]
    int_record, int_ancestors, _ip, _ii = _find_record_path(
        parsed, created["interior"]["rawFormId"], b"REFR"
    )
    assert int_record.flags == 0x400
    assert [(group.group_type, group.label) for group in int_ancestors[-2:]] == [
        (6, struct.pack("<I", 0x02000800)),
        (8, struct.pack("<I", 0x02000800)),
    ]
    ext_subs = dict(editing.parse_subrecords(ext_record.data))
    int_subs = dict(editing.parse_subrecords(int_record.data))
    assert ext_subs[b"XTEL"] == struct.pack(
        "<I6fI",
        created["interior"]["rawFormId"],
        4.0,
        5.0,
        6.0,
        0.0,
        1.0,
        0.0,
        0,
    )
    assert int_subs[b"XTEL"] == struct.pack(
        "<I6fI",
        ext_raw,
        1.0,
        2.0,
        3.0,
        0.0,
        0.0,
        0.0,
        0,
    )
    # Existing overridden CELL fields remain intact.
    snap = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    cell_record, _ca, _cp, _ci = _find_record_path(snap, 0x01000800, b"CELL")
    cell_subs = dict(editing.parse_subrecords(cell_record.data))
    assert cell_subs[b"EDID"] == b"OverrideCell\x00"
    assert cell_subs[b"XCLC"] == struct.pack("<iiBxxx", 37, -17, 5)


def test_cell_override_and_door_pair_compose_in_one_plan(
    home: Path, workspace: Path
) -> None:
    _source_cell_plugin(workspace / "ComposeSource.esp")
    target = workspace / "ComposeDoorTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    interior = editing.create_cell(
        "ComposeDoorTarget.esp",
        name="Compose Interior",
        editor_id="ComposeInterior",
        interior=True,
        apply=True,
    )
    assert interior["formId"] == "0x01000800"
    override = editing.override_cell(
        "ComposeSource.esp", "OverrideCell", "ComposeDoorTarget.esp"
    )
    assert override["status"] == "pending"
    plan_id = override["planId"]
    assert override["remappedSelfRecords"]
    before = target.read_bytes()

    door = editing.create_door(
        "ComposeDoorTarget.esp",
        editor_id="ComposeDoorBase",
        subrecords=[
            {"signature": "FULL", "payload": {"hex": b"Compose Door\x00".hex()}},
            {"signature": "MODL", "payload": {"hex": b"Doors\\Compose.nif\x00".hex()}},
        ],
        exterior={"cell": "OverrideCell", "position": [1.0, 2.0, 3.0]},
        interior={"cell": "ComposeInterior", "position": [4.0, 5.0, 6.0]},
        plan_id=plan_id,
    )
    assert door["ok"] is True
    assert door["status"] == "pending"
    assert door["exterior"]["cell"]["rawFormId"] == 0x01000800
    assert door["exterior"]["cell"]["origin"] == "ComposeSource.esp"
    assert door["interior"]["cell"]["rawFormId"] == 0x02000800
    assert door["mastersAfter"] == ["Skyrim.esm", "ComposeSource.esp"]
    assert door["verification"]["reciprocalLinksVerified"] is True
    assert target.read_bytes() == before
    applied = editing.apply_plan(plan_id)
    assert applied["status"] == "applied"
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    ext_ref, ext_ancestors, _ep, _ei = _find_record_path(
        parsed, door["exterior"]["rawFormId"], b"REFR"
    )
    assert ext_ref.signature == b"REFR"
    assert [(group.group_type, group.label) for group in ext_ancestors[-2:]] == [
        (6, struct.pack("<I", 0x01000800)),
        (8, struct.pack("<I", 0x01000800)),
    ]
    int_ref, int_ancestors, _ip, _ii = _find_record_path(
        parsed, door["interior"]["rawFormId"], b"REFR"
    )
    assert int_ref.signature == b"REFR"
    assert [(group.group_type, group.label) for group in int_ancestors[-2:]] == [
        (6, struct.pack("<I", 0x02000800)),
        (8, struct.pack("<I", 0x02000800)),
    ]


def test_door_template_cloning_and_external_template_plugin(
    home: Path, workspace: Path
) -> None:
    target = workspace / "TemplateDoorTarget.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"DOOR",
                    [
                        _door_record(
                            0x01000900,
                            "TemplateDoor",
                            "Cloned Door Name",
                            "Architecture\\Doors\\Cloned.nif",
                        )
                    ],
                )
            ],
        )
    )
    before = target.read_bytes()

    preview = editing.create_door(
        "TemplateDoorTarget.esp",
        template="TemplateDoor",
        editor_id="ClonedDoor",
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["mode"] == "template"
    assert preview["source"] == "template"
    assert preview["door"]["source"] == "template"
    assert preview["template"]["sourcePlugin"] == "TemplateDoorTarget.esp"
    assert preview["template"]["sourceEditorId"] == "TemplateDoor"
    assert preview["template"]["sourceSignature"] == "DOOR"
    assert preview["formId"] == "0x01000800"
    assert target.read_bytes() == before
    applied = editing.apply_plan(preview["planId"])
    assert applied["status"] == "applied"

    raw = _raw_subrecords(target, 0x01000800)
    assert raw[b"EDID"] == b"ClonedDoor\x00"
    assert raw[b"FULL"] == b"Cloned Door Name\x00"
    assert raw[b"MODL"] == b"Architecture\\Doors\\Cloned.nif\x00"
    assert raw[b"DATA"] == b"\x00"
    assert _bethkit_record(target, 0x01000800)[0] == b"DOOR"
    # Original template stays in place.
    assert _bethkit_record(target, 0x01000900)[0] == b"DOOR"

    templates = workspace / "DoorTemplates.esm"
    templates.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"DOOR", [_door_record(0x01000700, "ExternalDoorTemplate", "External Door")])],
        )
    )
    external_target = workspace / "ExternalTemplateTarget.esp"
    external_target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    external = editing.create_door(
        "ExternalTemplateTarget.esp",
        template="DoorTemplates.esm:0x01000700",
        editor_id="ExternalClone",
        apply=True,
    )
    assert external["status"] == "applied"
    assert external["formId"] == "0x01000800"
    assert external["template"]["sourcePlugin"] == "DoorTemplates.esm"
    raw_external = _raw_subrecords(external_target, 0x01000800)
    assert raw_external[b"FULL"] == b"External Door\x00"
    assert raw_external[b"MODL"] == b"Architecture\\Doors\\Template.nif\x00"


def test_door_master_addition_remaps_existing_cells_and_references(
    home: Path, workspace: Path
) -> None:
    target, exterior_cell_id, interior_cell_id = _create_cells(
        workspace, "MasterDoorTarget.esp"
    )
    before_bytes = target.read_bytes()
    before = editing.parse_plugin_bytes(before_bytes, name=target.name)
    old_exterior = _find_record_path(before, 0x01000801, b"CELL")[0]
    assert old_exterior.signature == b"CELL"

    created = editing.create_door(
        "MasterDoorTarget.esp",
        editor_id="MasterDoorBase",
        subrecords=[
            {"signature": "FULL", "payload": {"hex": b"Master Door\x00".hex()}},
            {"signature": "MODL", "payload": {"hex": b"Doors\\Master.nif\x00".hex()}},
            {"signature": "SNAM", "payload": {"formid": "Sounds.esm:0x000800"}},
        ],
        exterior={"cell": "DoorExteriorCell", "position": [1.0, 2.0, 3.0]},
        interior={"cell": "DoorInteriorCell", "position": [4.0, 5.0, 6.0]},
    )
    assert created["ok"] is True
    assert created["status"] == "pending"
    assert created["mastersBefore"] == ["Skyrim.esm"]
    assert created["addedMasters"] == ["Sounds.esm"]
    assert created["mastersAfter"] == ["Skyrim.esm", "Sounds.esm"]
    # Existing local cells moved from self slot 0x01 to self slot 0x02.
    assert created["exterior"]["cell"]["rawFormId"] == 0x02000801
    assert created["interior"]["cell"]["rawFormId"] == 0x02000800
    assert created["rawFormId"] == 0x02000802
    assert created["exterior"]["rawFormId"] == 0x02000803
    assert created["interior"]["rawFormId"] == 0x02000804
    assert created["exterior"]["base"]["rawFormId"] == 0x02000802
    assert created["interior"]["base"]["rawFormId"] == 0x02000802
    assert created["exterior"]["xtel"]["destinationRawFormId"] == 0x02000804
    assert created["interior"]["xtel"]["destinationRawFormId"] == 0x02000803
    assert created["verification"]["mastersVerified"] is True
    assert created["verification"]["reciprocalLinksVerified"] is True
    assert target.read_bytes() == before_bytes
    applied = editing.apply_plan(created["planId"])
    assert applied["status"] == "applied"

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    assert parsed.masters == ["Skyrim.esm", "Sounds.esm"]
    base_record, _anc, _parent, _index = _find_record_path(parsed, 0x02000802, b"DOOR")
    base_subs = dict(editing.parse_subrecords(base_record.data))
    assert base_subs[b"SNAM"] == struct.pack("<I", 0x01000800)
    assert editing.inspect_plugin(target)["masters"] == ["Skyrim.esm", "Sounds.esm"]
    # Both old cells were remapped under the new self slot and still hold refs.
    for cell_raw, ref_raw in ((0x02000801, 0x02000803), (0x02000800, 0x02000804)):
        _cell, _ca, _cp, _ci = _find_record_path(parsed, cell_raw, b"CELL")
        _ref, ref_ancestors, _rp, _ri = _find_record_path(parsed, ref_raw, b"REFR")
        assert [(group.group_type, group.label) for group in ref_ancestors[-2:]] == [
            (6, struct.pack("<I", cell_raw)),
            (8, struct.pack("<I", cell_raw)),
        ]
    _ = exterior_cell_id, interior_cell_id


def test_xtel_encoding_and_decoding_layout() -> None:
    payload = editing.encode_xtel(
        0x02000802, [1.5, -2.25, 3.0], [0.1, 0.2, 0.3], flags=0x5
    )
    assert len(payload) == 32
    assert payload == struct.pack(
        "<I6fI", 0x02000802, 1.5, -2.25, 3.0, 0.1, 0.2, 0.3, 0x5
    )
    decoded = editing.decode_xtel(payload)
    assert decoded["rawFormId"] == 0x02000802
    assert decoded["formId"] == "0x02000802"
    assert decoded["position"] == {"x": 1.5, "y": -2.25, "z": 3.0}
    assert decoded["rotation"] == pytest.approx({"x": 0.1, "y": 0.2, "z": 0.3})
    assert decoded["flags"] == 0x5
    # Rotation and flags default to zero when omitted.
    assert editing.encode_xtel(0x01000800, [0.0, 0.0, 0.0]) == struct.pack(
        "<I6fI", 0x01000800, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0
    )
    for bad in (
        lambda: editing.encode_xtel(True, [0.0, 0.0, 0.0]),
        lambda: editing.encode_xtel(0x100000000, [0.0, 0.0, 0.0]),
        lambda: editing.encode_xtel(1, [0.0, 0.0]),
        lambda: editing.encode_xtel(1, None),
        lambda: editing.encode_xtel(1, [float("nan"), 0.0, 0.0]),
        lambda: editing.encode_xtel(1, [0.0, 0.0, 0.0], flags=True),
        lambda: editing.encode_xtel(1, [0.0, 0.0, 0.0], flags=-1),
        lambda: editing.encode_xtel(1, [0.0, 0.0, 0.0], flags=0x100000000),
        lambda: editing.decode_xtel(b"\x00" * 27),
        lambda: editing.decode_xtel(b"\x00" * 28),
        lambda: editing.decode_xtel(b"\x00" * 31),
        lambda: editing.decode_xtel(b"\x00" * 33),
    ):
        with pytest.raises(EditingError) as exc_info:
            bad()
        assert exc_info.value.code in ("invalid_destination", "invalid_transform", "invalid_xtel")


def test_link_existing_doors_inserts_xtel_preserves_fields_and_reciprocal(
    home: Path, workspace: Path
) -> None:
    target = _target_with_world(workspace, "LinkDoors.esp")
    base = editing.create_door(
        "LinkDoors.esp",
        editor_id="LinkDoorBase",
        subrecords=[
            {"signature": "FULL", "payload": {"hex": b"Link Door\x00".hex()}},
            {"signature": "MODL", "payload": {"hex": b"Doors\\Link.nif\x00".hex()}},
        ],
        apply=True,
    )
    assert base["status"] == "applied"
    cell_a = editing.create_cell(
        "LinkDoors.esp",
        name="Link Cell A",
        editor_id="LinkCellA",
        interior=True,
        apply=True,
    )
    cell_b = editing.create_cell(
        "LinkDoors.esp",
        name="Link Cell B",
        editor_id="LinkCellB",
        interior=True,
        apply=True,
    )
    ref_a = editing.place_reference(
        "LinkDoors.esp",
        base="LinkDoorBase",
        cell="LinkCellA",
        position=[10.0, 20.0, 30.0],
        rotation=[0.0, 0.0, 1.0],
        persistent=True,
        editor_id="LinkDoorA",
        apply=True,
    )
    ref_b = editing.place_reference(
        "LinkDoors.esp",
        base="LinkDoorBase",
        cell="LinkCellB",
        position=[40.0, 50.0, 60.0],
        rotation=[0.0, 0.5, 0.0],
        persistent=True,
        editor_id="LinkDoorB",
        apply=True,
    )
    a_raw = ref_a["rawFormId"]
    b_raw = ref_b["rawFormId"]
    assert a_raw != b_raw
    before = target.read_bytes()
    before_plans = len(editing.list_plans())

    preview = editing.link_doors(
        "LinkDoors.esp", door_a="LinkDoorA", door_b="LinkDoorB"
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "door_link"
    assert preview["reciprocal"] is True
    assert preview["door_a"]["reference"]["rawFormId"] == a_raw
    assert preview["door_b"]["reference"]["rawFormId"] == b_raw
    assert preview["door_a"]["base"]["signature"] == "DOOR"
    assert preview["door_b"]["base"]["signature"] == "DOOR"
    assert preview["links"]["door_a"]["destinationFormId"] == f"0x{b_raw:08X}"
    assert preview["links"]["door_b"]["destinationFormId"] == f"0x{a_raw:08X}"
    assert preview["links"]["door_a"]["xtelHex"] == editing.encode_xtel(
        b_raw, [40.0, 50.0, 60.0], [0.0, 0.5, 0.0]
    ).hex()
    assert preview["links"]["door_b"]["xtelHex"] == editing.encode_xtel(
        a_raw, [10.0, 20.0, 30.0], [0.0, 0.0, 1.0]
    ).hex()
    assert preview["verification"]["reopenedWith"] == "bethkit"
    assert preview["verification"]["reciprocalLinksVerified"] is True
    assert preview["verification"]["preservedSubrecords"] is True
    assert target.read_bytes() == before
    assert len(editing.list_plans()) == before_plans + 1

    applied = editing.apply_plan(preview["planId"])
    assert applied["status"] == "applied"
    assert _raw_subrecord_order(target, a_raw) == [b"EDID", b"NAME", b"XTEL", b"XSCL", b"DATA"]
    assert _raw_subrecord_order(target, b_raw) == [b"EDID", b"NAME", b"XTEL", b"XSCL", b"DATA"]
    a_subs = _raw_subrecords(target, a_raw)
    b_subs = _raw_subrecords(target, b_raw)
    assert a_subs[b"NAME"] == struct.pack("<I", base["rawFormId"])
    assert b_subs[b"NAME"] == struct.pack("<I", base["rawFormId"])
    assert a_subs[b"DATA"] == struct.pack("<6f", 10.0, 20.0, 30.0, 0.0, 0.0, 1.0)
    assert b_subs[b"DATA"] == struct.pack("<6f", 40.0, 50.0, 60.0, 0.0, 0.5, 0.0)
    assert a_subs[b"XSCL"] == struct.pack("<f", 1.0)
    assert b_subs[b"XSCL"] == struct.pack("<f", 1.0)
    assert a_subs[b"XTEL"] == struct.pack(
        "<I6fI", b_raw, 40.0, 50.0, 60.0, 0.0, 0.5, 0.0, 0
    )
    assert b_subs[b"XTEL"] == struct.pack(
        "<I6fI", a_raw, 10.0, 20.0, 30.0, 0.0, 0.0, 1.0, 0
    )
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    _ref, ancestors_a, _pa, _ia = _find_record_path(parsed, a_raw, b"REFR")
    assert [(group.group_type, group.label) for group in ancestors_a[-2:]] == [
        (6, struct.pack("<I", cell_a["rawFormId"])),
        (8, struct.pack("<I", cell_a["rawFormId"])),
    ]
    _ref, ancestors_b, _pb, _ib = _find_record_path(parsed, b_raw, b"REFR")
    assert [(group.group_type, group.label) for group in ancestors_b[-2:]] == [
        (6, struct.pack("<I", cell_b["rawFormId"])),
        (8, struct.pack("<I", cell_b["rawFormId"])),
    ]

    # Relink with explicit destination transforms and replace=True.
    relinked = editing.link_doors(
        "LinkDoors.esp",
        door_a="0x{:08X}".format(a_raw),
        door_b="0x{:08X}".format(b_raw),
        destination_a={"position": [7.0, 8.0, 9.0], "rotation": [0.0, 0.0, 0.25]},
        destination_b=[-7.0, -8.0, -9.0],
        replace=True,
        apply=True,
    )
    assert relinked["status"] == "applied"
    assert relinked["reciprocal"] is True
    a_subs = _raw_subrecords(target, a_raw)
    b_subs = _raw_subrecords(target, b_raw)
    assert a_subs[b"XTEL"] == struct.pack(
        "<I6fI", b_raw, 7.0, 8.0, 9.0, 0.0, 0.0, 0.25, 0
    )
    assert b_subs[b"XTEL"] == struct.pack(
        "<I6fI", a_raw, -7.0, -8.0, -9.0, 0.0, 0.0, 1.0, 0
    )
    # Non-XTEL fields stayed intact.
    assert a_subs[b"DATA"] == struct.pack("<6f", 10.0, 20.0, 30.0, 0.0, 0.0, 1.0)
    assert b_subs[b"DATA"] == struct.pack("<6f", 40.0, 50.0, 60.0, 0.0, 0.5, 0.0)


def test_symbolic_cells_and_doors_compose_in_one_plan(
    home: Path, workspace: Path
) -> None:
    target = workspace / "SymbolicDoors.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    cell_a = editing.create_cell(
        "SymbolicDoors.esp",
        name="Sym Cell A",
        editor_id="SymCellA",
        interior=True,
        symbol="$cellA",
    )
    plan_id = cell_a["planId"]
    cell_b = editing.create_cell(
        "SymbolicDoors.esp",
        name="Sym Cell B",
        editor_id="SymCellB",
        interior=True,
        symbol="$cellB",
        plan_id=plan_id,
    )
    assert cell_b["status"] == "pending"
    assert target.read_bytes() == before

    pair = editing.create_door(
        "SymbolicDoors.esp",
        editor_id="SymDoorBase",
        subrecords=[
            {"signature": "FULL", "payload": {"hex": b"Sym Door\x00".hex()}},
            {"signature": "MODL", "payload": {"hex": b"Doors\\Sym.nif\x00".hex()}},
        ],
        exterior={"cell": "$cellA", "position": [1.0, 2.0, 3.0], "symbol": "$doorA"},
        interior={"cell": "$cellB", "position": [4.0, 5.0, 6.0], "symbol": "$doorB"},
        plan_id=plan_id,
    )
    assert pair["ok"] is True
    assert pair["status"] == "pending"
    assert pair["exterior"]["cell"]["formId"] == "0x01000800"
    assert pair["interior"]["cell"]["formId"] == "0x01000801"
    assert pair["exterior"]["symbol"] == "$doorA"
    assert pair["interior"]["symbol"] == "$doorB"
    assert pair["exterior"]["xtel"]["destinationFormId"] == pair["interior"]["formId"]
    assert pair["interior"]["xtel"]["destinationFormId"] == pair["exterior"]["formId"]
    assert target.read_bytes() == before
    applied = editing.apply_plan(plan_id)
    assert applied["status"] == "applied"

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    for raw in (pair["exterior"]["rawFormId"], pair["interior"]["rawFormId"]):
        _record_raw, ancestors, _parent, _index = _find_record_path(parsed, raw, b"REFR")
        assert ancestors[-1].group_type == 8
    # `$doorA` and `$doorB` were defined by the now-applied plan, so a fresh
    # plan must resolve the references through FormIDs instead of plan symbols.
    with pytest.raises(EditingError) as exc_info:
        editing.link_doors(
            "SymbolicDoors.esp",
            door_a="$doorA",
            door_b="$doorB",
            destination_a=[0.0, 0.0, 0.0],
            destination_b=[1.0, 1.0, 1.0],
        )
    assert exc_info.value.code == "unknown_symbol"
    target_bytes = target.read_bytes()
    assert len(editing.list_plans(status="pending")) == 0

    explicit = editing.link_doors(
        "SymbolicDoors.esp",
        door_a=pair["exterior"]["formId"],
        door_b=pair["interior"]["formId"],
        destination_a=[0.0, 0.0, 0.0],
        destination_b=[1.0, 1.0, 1.0],
        replace=True,
        apply=True,
    )
    assert explicit["status"] == "applied"
    assert explicit["reciprocal"] is True
    assert target.read_bytes() != target_bytes


def test_link_existing_doors_without_xtel_and_symbolic_plan(
    home: Path, workspace: Path
) -> None:
    target = workspace / "SymbolicLink.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    plan_id = editing.create_cell(
        "SymbolicLink.esp",
        name="Symbolic Link A",
        editor_id="SymLinkCellA",
        interior=True,
        symbol="$linkCellA",
    )["planId"]
    editing.create_cell(
        "SymbolicLink.esp",
        name="Symbolic Link B",
        editor_id="SymLinkCellB",
        interior=True,
        symbol="$linkCellB",
        plan_id=plan_id,
    )
    base = editing.create_door(
        "SymbolicLink.esp",
        editor_id="SymLinkDoorBase",
        subrecords=[
            {"signature": "FULL", "payload": {"hex": b"Sym Link Door\x00".hex()}},
            {"signature": "MODL", "payload": {"hex": b"Doors\\SymLink.nif\x00".hex()}},
        ],
        symbol="$linkBase",
        plan_id=plan_id,
    )
    assert base["status"] == "pending"
    ref_a = editing.place_reference(
        "SymbolicLink.esp",
        base="$linkBase",
        cell="$linkCellA",
        position=[1.0, 1.0, 1.0],
        rotation=[0.0, 0.0, 0.0],
        persistent=True,
        editor_id="SymLinkDoorA",
        symbol="$linkDoorA",
        plan_id=plan_id,
    )
    ref_b = editing.place_reference(
        "SymbolicLink.esp",
        base="$linkBase",
        cell="$linkCellB",
        position=[2.0, 2.0, 2.0],
        rotation=[0.0, 0.0, 0.0],
        persistent=True,
        editor_id="SymLinkDoorB",
        symbol="$linkDoorB",
        plan_id=plan_id,
    )
    assert ref_a["status"] == "pending"
    assert ref_b["status"] == "pending"
    before = target.read_bytes()
    link_preview = editing.link_doors(
        "SymbolicLink.esp",
        door_a="$linkDoorA",
        door_b="$linkDoorB",
        plan_id=plan_id,
    )
    assert link_preview["ok"] is True
    assert link_preview["status"] == "pending"
    assert link_preview["reciprocal"] is True
    assert target.read_bytes() == before
    applied = editing.apply_plan(plan_id)
    assert applied["status"] == "applied"

    a_subs = _raw_subrecords(target, ref_a["rawFormId"])
    b_subs = _raw_subrecords(target, ref_b["rawFormId"])
    assert _raw_subrecord_order(target, ref_a["rawFormId"]) == [
        b"EDID",
        b"NAME",
        b"XTEL",
        b"XSCL",
        b"DATA",
    ]
    assert a_subs[b"XTEL"] == struct.pack(
        "<I6fI", ref_b["rawFormId"], 2.0, 2.0, 2.0, 0.0, 0.0, 0.0, 0
    )
    assert b_subs[b"XTEL"] == struct.pack(
        "<I6fI", ref_a["rawFormId"], 1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0
    )


def test_invalid_door_inputs_fail_before_writing(
    home: Path, workspace: Path
) -> None:
    target, _exterior_cell, _interior_cell = _create_cells(workspace)
    before = target.read_bytes()
    before_plans = len(editing.list_plans())
    before_backups = len(editing.list_backups())
    valid_base = {
        "editor_id": "ValidDoor",
        "subrecords": [
            {"signature": "FULL", "payload": {"hex": b"Valid Door\x00".hex()}},
            {"signature": "MODL", "payload": {"hex": b"Doors\\Valid.nif\x00".hex()}},
        ],
    }
    valid_side = {
        "cell": "DoorInteriorCell",
        "position": [0.0, 0.0, 0.0],
    }
    cases = [
        # Template validation.
        ({"template": "MissingTemplate", "editor_id": "BadDoor"}, "template_not_found"),
        ({"template": "DoorExteriorCell", "editor_id": "BadDoor"}, "invalid_template_signature"),
        # Raw subrecord shape validation.
        ({"editor_id": "BadDoor"}, "missing_record_source"),
        (
            {
                "editor_id": "BadDoor",
                "subrecords": [{"signature": "DATA", "payload": {"hex": "00"}}],
            },
            "invalid_door_record",
        ),
        (
            {
                "editor_id": "BadDoor",
                "subrecords": [{"signature": "OBND", "payload": {"hex": "00"}}],
            },
            "invalid_door_record",
        ),
        (
            {
                "subrecords": [
                    {"signature": "FULL", "payload": {"hex": b"Missing EDID\x00".hex()}},
                    {"signature": "MODL", "payload": {"hex": b"Doors\\A.nif\x00".hex()}},
                ]
            },
            "invalid_door_record",
        ),
        # Side spec and cell validation.
        ({**valid_base, "exterior": valid_side}, "invalid_door_pair"),
        ({**valid_base, "exterior": {**valid_side, "cell": "MissingCell"}, "interior": valid_side}, "reference_not_found"),
        ({**valid_base, "exterior": {**valid_side, "cell": "0x01000900"}, "interior": valid_side}, "invalid_reference_type"),
        ({**valid_base, "exterior": {**valid_side, "position": [1.0, 2.0]}, "interior": valid_side}, "invalid_transform"),
        ({**valid_base, "exterior": valid_side, "interior": {**valid_side, "position": None}}, "invalid_transform"),
        ({**valid_base, "exterior": valid_side, "interior": {**valid_side, "rotation": [float("nan"), 0.0, 0.0]}}, "invalid_transform"),
        ({**valid_base, "exterior": {**valid_side, "destination_position": [1.0, float("inf"), 0.0]}, "interior": valid_side}, "invalid_transform"),
        ({**valid_base, "exterior": valid_side, "interior": {**valid_side, "cell": "$missing"}}, "unknown_symbol"),
        ({**valid_base, "exterior": {**valid_side, "cell": "DoorInteriorCell", "bogus": 1}, "interior": valid_side}, "invalid_door_side"),
        ({**valid_base, "exterior": {**valid_side, "persistent": "yes"}, "interior": valid_side}, "invalid_persistent"),
        ({**valid_base, "exterior": valid_side, "interior": {**valid_side, "cell": "DoorInteriorCell"}, "form_id": "0x00000100"}, "form_id_reserved_range"),
        ({**valid_base, "exterior": valid_side, "interior": valid_side, "apply": "yes"}, "invalid_apply"),
        ({**valid_base, "exterior": valid_side, "interior": valid_side, "force": "yes"}, "invalid_force"),
        ({**valid_base, "exterior": valid_side, "interior": valid_side, "symbol": "bad symbol"}, "invalid_symbol"),
    ]
    for kwargs, code in cases:
        with pytest.raises(EditingError) as exc_info:
            editing.create_door("DoorPair.esp", **kwargs)
        assert exc_info.value.code == code, kwargs
        assert target.read_bytes() == before
    assert len(editing.list_plans()) == before_plans
    assert len(editing.list_backups()) == before_backups

    # Duplicate explicit FormIDs fail before creating a plan.
    with pytest.raises(EditingError) as exc_info:
        editing.create_door(
            "DoorPair.esp",
            **valid_base,
            exterior={**valid_side, "form_id": "0x01000900"},
            interior={**valid_side, "form_id": "0x01000900"},
        )
    assert exc_info.value.code == "form_id_collision"
    assert target.read_bytes() == before

    # Existing plan composition rolls back cleanly on failure.
    plan = editing.create_cell(
        "DoorPair.esp",
        name="Rollback Cell",
        editor_id="RollbackCell",
        interior=True,
    )
    plan_id = plan["planId"]
    snapshot_plan = editing.load_plan(plan_id)
    snapshot_draft = Path(snapshot_plan["draftPath"]).read_bytes()
    with pytest.raises(EditingError) as exc_info:
        editing.create_door(
            "DoorPair.esp",
            **valid_base,
            exterior={"cell": "RollbackCell", "position": [0.0, 0.0, 0.0]},
            interior={"cell": "MissingCell", "position": [0.0, 0.0, 0.0]},
            plan_id=plan_id,
        )
    assert exc_info.value.code == "reference_not_found"
    restored = editing.load_plan(plan_id)
    assert Path(restored["draftPath"]).read_bytes() == snapshot_draft
    assert restored["operations"] == snapshot_plan["operations"]
    assert restored["formIdAllocations"] == snapshot_plan["formIdAllocations"]
    editing.discard_plan(plan_id)

    # Link validation: non-door base, self link, missing ref, missing master.
    stat_target = workspace / "InvalidLinkTarget.esp"
    _create_cells(workspace, "InvalidLinkTarget.esp")
    stat = editing.create_record(
        "InvalidLinkTarget.esp",
        signature="STAT",
        editor_id="LinkStat",
        subrecords=[{"signature": "DATA", "payload": {"hex": (b"\x00" * 4).hex()}}],
        apply=True,
    )
    stat_ref = editing.place_reference(
        "InvalidLinkTarget.esp",
        base="LinkStat",
        cell="DoorInteriorCell",
        position=[0.0, 0.0, 0.0],
        persistent=True,
        editor_id="StatRef",
        apply=True,
    )
    door_base = editing.create_door(
        "InvalidLinkTarget.esp",
        editor_id="GoodDoorBase",
        subrecords=[
            {"signature": "FULL", "payload": {"hex": b"Good Door\x00".hex()}},
            {"signature": "MODL", "payload": {"hex": b"Doors\\Good.nif\x00".hex()}},
        ],
        apply=True,
    )
    good_ref = editing.place_reference(
        "InvalidLinkTarget.esp",
        base="GoodDoorBase",
        cell="DoorInteriorCell",
        position=[1.0, 1.0, 1.0],
        persistent=True,
        editor_id="GoodDoorRef",
        apply=True,
    )
    link_before = stat_target.read_bytes()
    link_plans_before = len(editing.list_plans())
    for kwargs, code in (
        ({"door_a": "StatRef", "door_b": "GoodDoorRef"}, "invalid_door_base"),
        ({"door_a": "GoodDoorRef", "door_b": "GoodDoorRef"}, "invalid_destination"),
        ({"door_a": "GoodDoorRef", "door_b": "MissingRef"}, "reference_not_found"),
        ({"door_a": "GoodDoorRef", "door_b": "GoodDoorRef", "replace": "yes"}, "invalid_replace"),
        ({"door_a": "GoodDoorRef", "door_b": "GoodDoorRef", "destination_a": {"bogus": 1}}, "invalid_destination"),
        ({"door_a": "GoodDoorRef", "door_b": "GoodDoorRef", "destination_a": {"position": [0.0, 0.0, 0.0], "rotation": [0.0, 0.0, 0.0], "extra": 1}}, "invalid_destination"),
    ):
        with pytest.raises(EditingError) as exc_info:
            editing.link_doors("InvalidLinkTarget.esp", **kwargs)
        assert exc_info.value.code == code, kwargs
        assert stat_target.read_bytes() == link_before
    assert len(editing.list_plans()) == link_plans_before
    _ = stat, stat_ref, door_base, good_ref


def test_link_refuses_relinking_without_replace_and_preserves_on_replace(
    home: Path, workspace: Path
) -> None:
    target = _target_with_world(workspace, "ThreeDoors.esp")
    editing.create_door(
        "ThreeDoors.esp",
        editor_id="ThreeBase",
        subrecords=[
            {"signature": "FULL", "payload": {"hex": b"Three Door\x00".hex()}},
            {"signature": "MODL", "payload": {"hex": b"Doors\\Three.nif\x00".hex()}},
        ],
        apply=True,
    )
    cell = editing.create_cell(
        "ThreeDoors.esp",
        name="Three Cell",
        editor_id="ThreeCell",
        interior=True,
        apply=True,
    )
    refs = []
    for index, name in enumerate(("ThreeDoorA", "ThreeDoorB", "ThreeDoorC")):
        placed = editing.place_reference(
            "ThreeDoors.esp",
            base="ThreeBase",
            cell="ThreeCell",
            position=[float(index), 0.0, 0.0],
            persistent=True,
            editor_id=name,
            apply=True,
        )
        refs.append(placed)
    a_raw, b_raw, c_raw = [item["rawFormId"] for item in refs]
    linked = editing.link_doors(
        "ThreeDoors.esp",
        door_a="ThreeDoorA",
        door_b="ThreeDoorB",
        apply=True,
    )
    assert linked["status"] == "applied"
    before = target.read_bytes()
    before_plans = len(editing.list_plans())

    with pytest.raises(EditingError) as exc_info:
        editing.link_doors(
            "ThreeDoors.esp", door_a="ThreeDoorA", door_b="ThreeDoorC"
        )
    assert exc_info.value.code == "door_already_linked"
    assert exc_info.value.details["currentDestination"] == f"0x{b_raw:08X}"
    assert exc_info.value.details["requestedDestination"] == f"0x{c_raw:08X}"
    assert target.read_bytes() == before
    assert len(editing.list_plans()) == before_plans

    relinked = editing.link_doors(
        "ThreeDoors.esp",
        door_a="ThreeDoorA",
        door_b="ThreeDoorC",
        replace=True,
    )
    assert relinked["status"] == "pending"
    assert relinked["reciprocal"] is True
    assert target.read_bytes() == before
    applied = editing.apply_plan(relinked["planId"])
    assert applied["status"] == "applied"
    a_subs = _raw_subrecords(target, a_raw)
    c_subs = _raw_subrecords(target, c_raw)
    b_subs = _raw_subrecords(target, b_raw)
    assert a_subs[b"XTEL"][:4] == struct.pack("<I", c_raw)
    assert c_subs[b"XTEL"][:4] == struct.pack("<I", a_raw)
    # The untouched B link still points at A; A's other fields were preserved.
    assert b_subs[b"XTEL"][:4] == struct.pack("<I", a_raw)
    assert a_subs[b"DATA"] == struct.pack("<6f", 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)


def test_esl_door_form_ids_and_limits(home: Path, workspace: Path) -> None:
    target = workspace / "LightDoors.esl"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    editing.create_cell(
        "LightDoors.esl",
        name="Light Door Interior",
        editor_id="LightDoorInterior",
        interior=True,
        apply=True,
    )
    before = target.read_bytes()
    pair = editing.create_door(
        "LightDoors.esl",
        editor_id="LightDoorBase",
        subrecords=[
            {"signature": "FULL", "payload": {"hex": b"Light Door\x00".hex()}},
            {"signature": "MODL", "payload": {"hex": b"Doors\\Light.nif\x00".hex()}},
        ],
        exterior={
            "cell": "LightDoorInterior",
            "position": [1.0, 2.0, 3.0],
            "editor_id": "LightDoorRefA",
        },
        interior={
            "cell": "LightDoorInterior",
            "position": [4.0, 5.0, 6.0],
            "editor_id": "LightDoorRefB",
        },
    )
    assert pair["ok"] is True
    assert pair["formId"] == "0x01000801"
    assert pair["exterior"]["formId"] == "0x01000802"
    assert pair["interior"]["formId"] == "0x01000803"
    assert target.read_bytes() == before
    assert pair["verification"]["reciprocalLinksVerified"] is True

    with pytest.raises(EditingError) as exc_info:
        editing.create_door(
            "LightDoors.esl",
            editor_id="BadLightDoor",
            subrecords=[
                {"signature": "FULL", "payload": {"hex": b"Bad Light Door\x00".hex()}},
                {"signature": "MODL", "payload": {"hex": b"Doors\\Bad.nif\x00".hex()}},
            ],
            form_id="0x01001000",
        )
    assert exc_info.value.code == "light_form_id_out_of_range"
    # Exhaust the light plugin object ID range 0x800-0xFFF.
    # Existing targets in this test start at 0x800; constructing a fully used
    # fixture directly checks the allocator failure before writing.
    used = [
        _simple(b"STAT", 0x01000800 + index, f"Used{index}")
        for index in range(0x800)
    ]
    full_target = workspace / "FullLightDoors.esl"
    full_target.write_bytes(_plugin_bytes(["Skyrim.esm"], [_group(b"STAT", used)]))
    full_before = full_target.read_bytes()
    full_plans = len(editing.list_plans())
    with pytest.raises(EditingError) as exc_info:
        editing.create_door(
            "FullLightDoors.esl",
            editor_id="NoRoomDoor",
            subrecords=[
                {"signature": "FULL", "payload": {"hex": b"No Room\x00".hex()}},
                {"signature": "MODL", "payload": {"hex": b"Doors\\NoRoom.nif\x00".hex()}},
            ],
        )
    assert exc_info.value.code == "form_id_space_exhausted"
    assert full_target.read_bytes() == full_before
    assert len(editing.list_plans()) == full_plans


def test_mcp_door_tools_registration_preview_apply_and_errors(
    home: Path, workspace: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import door_authoring

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_door_create" in tools
    assert "skyrim_door_link" in tools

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
    door_authoring.register(fake, call, object(), object())

    target, _exterior_id, _interior_id = _create_cells(workspace, "McpDoors.esp")
    before = target.read_bytes()
    preview = fake.tools["skyrim_door_create"](
        None,
        "McpDoors.esp",
        editor_id="McpDoorBase",
        subrecords=[
            {"signature": "FULL", "payload": {"hex": b"Mcp Door\x00".hex()}},
            {"signature": "MODL", "payload": {"hex": b"Doors\\Mcp.nif\x00".hex()}},
        ],
        exterior_cell="DoorExteriorCell",
        exterior_position=[1.0, 2.0, 3.0],
        exterior_editor_id="McpOuter",
        interior_cell="DoorInteriorCell",
        interior_position=[4.0, 5.0, 6.0],
        interior_editor_id="McpInner",
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "door_create"
    assert preview["exterior"]["signature"] == "REFR"
    assert preview["interior"]["signature"] == "REFR"
    assert preview["verification"]["reciprocalLinksVerified"] is True
    assert target.read_bytes() == before

    refused = fake.tools["skyrim_door_create"](
        None,
        "McpDoors.esp",
        editor_id="McpBadDoor",
        subrecords=[
            {"signature": "FULL", "payload": {"hex": b"Mcp Bad\x00".hex()}},
            {"signature": "MODL", "payload": {"hex": b"Doors\\McpBad.nif\x00".hex()}},
        ],
        exterior={"cell": "Missing", "position": [0.0, 0.0, 0.0]},
        interior={"cell": "DoorInteriorCell", "position": [0.0, 0.0, 0.0]},
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "reference_not_found"
    assert target.read_bytes() == before

    applied = fake.tools["skyrim_door_create"](
        None,
        "McpDoors.esp",
        editor_id="McpAppliedDoor",
        subrecords=[
            {"signature": "FULL", "payload": {"hex": b"Mcp Applied\x00".hex()}},
            {"signature": "MODL", "payload": {"hex": b"Doors\\McpApplied.nif\x00".hex()}},
        ],
        exterior={"cell": "DoorExteriorCell", "position": [7.0, 8.0, 9.0], "editor_id": "McpAppliedA"},
        interior={"cell": "DoorInteriorCell", "position": [10.0, 11.0, 12.0], "editor_id": "McpAppliedB"},
        apply=True,
    )
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert applied["backupId"]
    assert target.read_bytes() != before

    linked = fake.tools["skyrim_door_link"](
        None,
        "McpDoors.esp",
        door_a="McpAppliedA",
        door_b="McpAppliedB",
        destination_a=[20.0, 21.0, 22.0],
        destination_b=[23.0, 24.0, 25.0],
    )
    assert linked["ok"] is True
    assert linked["status"] == "pending"
    assert linked["reciprocal"] is True
    assert linked["links"]["door_a"]["destinationFormId"] == applied["interior"]["formId"]
    assert linked["links"]["door_b"]["destinationFormId"] == applied["exterior"]["formId"]
    applied_link = editing.apply_plan(linked["planId"])
    assert applied_link["status"] == "applied"
    bad_link = fake.tools["skyrim_door_link"](
        None,
        "McpDoors.esp",
        door_a="McpAppliedA",
        door_b="MissingDoor",
    )
    assert bad_link["ok"] is False
    assert bad_link["errorType"] == "reference_not_found"
