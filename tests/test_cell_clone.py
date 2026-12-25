"""Tests for interior CELL cloning with references and FormID remapping."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import EditingError, RawGroup, RawRecord

SOURCE_CELL = 0x02000800
SOURCE_PERSISTENT = 0x02000801
SOURCE_TEMP_REFR = 0x02000802
SOURCE_TEMP_ACHR = 0x02000803
SOURCE_DISTANT = 0x02000804
SOURCE_UNSAFE = 0x02000805
SOURCE_NAVM = 0x02000810

SKYRIM_STAT_A = 0x00000900
SKYRIM_STAT_B = 0x00000901
SKYRIM_NPC = 0x00000902
SKYRIM_FACT = 0x00000903
SKYRIM_KEYM_A = 0x00000904
SKYRIM_KEYM_B = 0x00000905
SKYRIM_STAT_C = 0x00000906
SKYRIM_STAT_D = 0x00000907

OTHER_LGTM = 0x01000A00
OTHER_LOCATION = 0x01000A02
OTHER_ENCOUNTER = 0x01000A10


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
    return (
        struct.pack(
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
        + payload
    )


def _group(
    label: bytes,
    children: list[bytes],
    *,
    group_type: int = 0,
    rest: bytes = b"\x00" * 8,
) -> bytes:
    blob = b"".join(children)
    header = (
        b"GRUP"
        + struct.pack("<I", 24 + len(blob))
        + label
        + struct.pack("<I", group_type)
        + rest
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


def _simple(signature: bytes, form_id: int, editor_id: str) -> bytes:
    return _record(
        signature,
        form_id,
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00"),
    )


def _ref_payload(
    *,
    editor_id: str,
    base: int,
    position: tuple[float, float, float],
    rotation: tuple[float, float, float],
    scale: float,
    extra: bytes = b"",
) -> bytes:
    data = struct.pack("<6f", *position, *rotation)
    return (
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
        + _sub(b"NAME", struct.pack("<I", base))
        + extra
        + _sub(b"DATA", data)
        + _sub(b"XSCL", struct.pack("<f", scale))
    )


def _source_plugin_bytes() -> bytes:
    xtel = (
        struct.pack("<I", SOURCE_TEMP_REFR)
        + struct.pack("<6f", 10.0, 20.0, 30.0, 0.0, 0.0, 1.5)
        + struct.pack("<I", 0)
    )
    assert len(xtel) == 32
    persistent_extra = (
        _sub(
            b"XESP",
            struct.pack("<I", SOURCE_TEMP_REFR) + b"\x01\x00\x00\x00",
        )
        + _sub(b"XTEL", xtel)
        + _sub(
            b"XLKR",
            struct.pack("<II", SKYRIM_KEYM_A, SOURCE_TEMP_REFR),
        )
        + _sub(
            b"XLOC",
            struct.pack("<B3xIB3x", 25, SKYRIM_KEYM_B, 0),
        )
    )
    persistent_ref = _record(
        b"REFR",
        SOURCE_PERSISTENT,
        _ref_payload(
            editor_id="SourcePersistent",
            base=SKYRIM_STAT_A,
            position=(100.0, 200.0, 300.0),
            rotation=(0.1, 0.2, 0.3),
            scale=1.25,
            extra=persistent_extra,
        ),
        flags=0x400,
    )
    temp_ref = _record(
        b"REFR",
        SOURCE_TEMP_REFR,
        _ref_payload(
            editor_id="SourceTemp",
            base=SKYRIM_STAT_B,
            position=(-10.0, 20.0, 30.0),
            rotation=(0.0, 0.5, 0.0),
            scale=0.75,
            extra=_sub(b"XEZN", struct.pack("<I", OTHER_ENCOUNTER)),
        ),
    )
    temp_achr = _record(
        b"ACHR",
        SOURCE_TEMP_ACHR,
        _ref_payload(
            editor_id="SourceNpc",
            base=SKYRIM_NPC,
            position=(1.0, 2.0, 3.0),
            rotation=(0.0, 0.0, 0.0),
            scale=1.0,
            extra=_sub(b"XOWN", struct.pack("<I", SKYRIM_FACT)),
        ),
    )
    distant_ref = _record(
        b"REFR",
        SOURCE_DISTANT,
        _ref_payload(
            editor_id="SourceDistant",
            base=SKYRIM_STAT_C,
            position=(5.0, 6.0, 7.0),
            rotation=(0.0, 0.0, 0.0),
            scale=2.0,
        ),
    )
    navm = _simple(b"NAVM", SOURCE_NAVM, "SourceNav")
    unsafe = _record(
        b"REFR",
        SOURCE_UNSAFE,
        _ref_payload(
            editor_id="SourceUnsafe",
            base=SKYRIM_STAT_D,
            position=(0.0, 0.0, 0.0),
            rotation=(0.0, 0.0, 0.0),
            scale=1.0,
        )
        + _sub(b"VMAD", b"\x00\x00\x00\x00"),
    )
    lighting = bytearray(92)
    struct.pack_into("<f", lighting, 12, 12.5)
    cell = _record(
        b"CELL",
        SOURCE_CELL,
        _sub(b"EDID", b"SourceCell\x00")
        + _sub(b"FULL", b"Source Cell\x00")
        + _sub(b"DATA", struct.pack("<H", 0x43))
        + _sub(b"XCLL", bytes(lighting))
        + _sub(b"LTMP", struct.pack("<I", OTHER_LGTM))
        + _sub(b"XCLW", struct.pack("<f", 4.5))
        + _sub(b"XLCN", struct.pack("<I", OTHER_LOCATION)),
    )
    children = _group(
        struct.pack("<I", SOURCE_CELL),
        [
            _group(
                struct.pack("<I", SOURCE_CELL),
                [persistent_ref],
                group_type=8,
            ),
            _group(
                struct.pack("<I", SOURCE_CELL),
                [temp_ref, temp_achr, navm, unsafe],
                group_type=9,
            ),
            _group(
                struct.pack("<I", SOURCE_CELL),
                [distant_ref],
                group_type=10,
            ),
        ],
        group_type=6,
        rest=b"\x00" * 8,
    )
    return _plugin_bytes(
        ["Skyrim.esm", "Other.esm"],
        [
            _group(
                b"CELL",
                [
                    _group(
                        struct.pack("<I", 7),
                        [
                            _group(
                                struct.pack("<I", 3),
                                [cell, children],
                                group_type=3,
                            )
                        ],
                        group_type=2,
                    )
                ],
            )
        ],
        description="Source cell plugin",
    )


def _target_with_dummy_master(workspace: Path, name: str = "Target.esp") -> Path:
    path = workspace / name
    path.write_bytes(_plugin_bytes(["Dummy.esm"], []))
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


def _subrecord_map(
    subrecords: list[tuple[bytes, bytes]],
) -> dict[bytes, bytes]:
    return {signature: payload for signature, payload in subrecords}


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
    (path / "Source.esp").write_bytes(_source_plugin_bytes())
    return path


def test_interior_cell_clone_preview_apply_and_reopen(
    home: Path, workspace: Path
) -> None:
    target = _target_with_dummy_master(workspace)
    before = target.read_bytes()

    plan = editing.clone_cell(
        "Target.esp",
        "SourceCell",
        source_plugin="Source.esp",
        editor_id="ClonedCell",
        name="Cloned Cell",
    )

    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "cell_clone"
    assert plan["plugin"] == "Target.esp"
    assert plan["sourcePlugin"] == "Source.esp"
    assert plan["sourceFormId"] == "0x02000800"
    assert plan["formId"] == "0x03000800"
    assert plan["rawFormId"] == 0x03000800
    assert plan["editorId"] == "ClonedCell"
    assert plan["name"] == "Cloned Cell"
    assert plan["interior"] is True
    assert plan["block"] == 7
    assert plan["subblock"] == 3
    assert plan["flags"] == 0x43
    assert plan["mastersBefore"] == ["Dummy.esm"]
    assert plan["mastersAfter"] == ["Dummy.esm", "Other.esm", "Skyrim.esm"]
    assert plan["addedMasters"] == ["Other.esm", "Skyrim.esm"]
    assert plan["clonedReferenceCount"] == 4
    assert plan["referenceCount"] == 4
    assert plan["skippedReferenceCount"] == 2
    reasons = {(item["signature"], item["reason"]) for item in plan["skipped"]}
    assert ("NAVM", "unsupported_signature") in reasons
    assert ("REFR", "unsafe_record") in reasons
    assert any(item["reason"] == "unsupported_signature" for item in plan["skipped"])
    assert any(item["reason"] == "unsafe_record" for item in plan["skipped"])
    assert plan["unresolved"]
    assert any(item["reason"] == "unsupported_subrecord" for item in plan["unresolved"])

    structure = plan["groupStructure"]
    assert structure["recordGroup"] == {"label": "CELL", "type": 0}
    assert structure["interiorBlock"]["groupType"] == 2
    assert structure["interiorBlock"]["label"] == 7
    assert structure["interiorSubblock"]["groupType"] == 3
    assert structure["interiorSubblock"]["label"] == 3
    assert structure["cellChildren"]["groupType"] == 6
    assert structure["cellChildren"]["labelFormId"] == "0x03000800"
    assert structure["cellChildren"]["count"] == 4
    assert structure["persistentChildren"]["groupType"] == 8
    assert structure["persistentChildren"]["count"] == 1
    assert structure["temporaryChildren"]["groupType"] == 9
    assert structure["temporaryChildren"]["count"] == 2
    assert structure["visibleDistantChildren"]["groupType"] == 10
    assert structure["visibleDistantChildren"]["count"] == 1

    verification = plan["verification"]
    assert verification["reopenedWith"] == "bethkit"
    assert verification["recordFound"] is True
    assert verification["cellFieldsVerified"] is True
    assert verification["groupHierarchyVerified"] is True
    assert verification["childrenGroupsVerified"] is True
    assert verification["referenceCount"] == 4
    assert verification["referenceCountVerified"] is True
    assert verification["baseVerified"] is True
    assert verification["positionVerified"] is True
    assert verification["rotationVerified"] is True
    assert verification["scaleVerified"] is True
    assert verification["persistentFlagsVerified"] is True
    assert verification["remappedLinksVerified"] is True

    assert target.read_bytes() == before
    assert editing.list_backups() == []
    assert editing.list_plans()[0]["status"] == "pending"
    assert "Cloned interior CELL 0x03000800" in plan["preview"]["summary"]
    assert plan["preview"]["helpers"]["plugin_records"]["available"] is True

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert applied["backupId"]
    assert target.read_bytes() != before

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    cell, ancestors, parent_children, record_index = _find_record_path(
        parsed, 0x03000800, b"CELL"
    )
    assert cell.signature == b"CELL"
    assert [(group.group_type, group.label) for group in ancestors] == [
        (0, b"CELL"),
        (2, struct.pack("<I", 7)),
        (3, struct.pack("<I", 3)),
    ]
    children = next(
        child
        for child in parent_children[record_index + 1 :]
        if isinstance(child, RawGroup)
        and child.group_type == 6
        and child.label == struct.pack("<I", 0x03000800)
    )
    assert [child.group_type for child in children.children] == [8, 9, 10]
    by_type = {
        child.group_type: [
            item for item in child.children if isinstance(item, RawRecord)
        ]
        for child in children.children
    }
    assert [item.form_id for item in by_type[8]] == [0x03000801]
    assert sorted(item.form_id for item in by_type[9]) == [0x03000802, 0x03000803]
    assert [item.form_id for item in by_type[10]] == [0x03000804]
    assert all(group.rest == b"\x00" * 8 for group in children.children)

    cell_snapshot = _snapshot(target, 0x03000800)
    assert _field_value(cell_snapshot, "CELL/0:Editor ID/payload") == "ClonedCell"
    assert _field_value(cell_snapshot, "CELL/1:Name/payload") == "Cloned Cell"
    assert _field_value(cell_snapshot, "CELL/2:Flags/payload") == 0x43
    assert _field_value(cell_snapshot, "CELL/4:Lighting/payload/3:Fog Near") == pytest.approx(12.5)
    cell_subs = _subrecord_map(_raw_subrecords(target, 0x03000800))
    assert cell_subs[b"LTMP"] == struct.pack("<I", 0x01000A00)
    assert cell_subs[b"XLCN"] == struct.pack("<I", 0x01000A02)
    assert cell_subs[b"XCLW"] == struct.pack("<f", 4.5)
    assert cell_subs[b"DATA"] == struct.pack("<H", 0x43)

    persistent_subs = _subrecord_map(_raw_subrecords(target, 0x03000801))
    assert persistent_subs[b"NAME"] == struct.pack("<I", 0x02000900)
    assert persistent_subs[b"XESP"] == (
        struct.pack("<I", 0x03000802) + b"\x01\x00\x00\x00"
    )
    assert persistent_subs[b"XTEL"][:4] == struct.pack("<I", 0x03000802)
    assert persistent_subs[b"XLKR"] == struct.pack(
        "<II", 0x02000904, 0x03000802
    )
    assert persistent_subs[b"XLOC"] == struct.pack(
        "<B3xIB3x", 25, 0x02000905, 0
    )
    assert len(persistent_subs[b"DATA"]) == 24
    assert persistent_subs[b"DATA"] == struct.pack(
        "<6f", 100.0, 200.0, 300.0, 0.1, 0.2, 0.3
    )
    assert persistent_subs[b"XSCL"] == struct.pack("<f", 1.25)

    temp_ref_subs = _subrecord_map(_raw_subrecords(target, 0x03000802))
    assert temp_ref_subs[b"NAME"] == struct.pack("<I", 0x02000901)
    assert temp_ref_subs[b"XEZN"] == struct.pack("<I", 0x01000A10)
    assert temp_ref_subs[b"DATA"] == struct.pack(
        "<6f", -10.0, 20.0, 30.0, 0.0, 0.5, 0.0
    )
    assert temp_ref_subs[b"XSCL"] == struct.pack("<f", 0.75)

    achr_subs = _subrecord_map(_raw_subrecords(target, 0x03000803))
    assert achr_subs[b"NAME"] == struct.pack("<I", 0x02000902)
    assert achr_subs[b"XOWN"] == struct.pack("<I", 0x02000903)
    assert achr_subs[b"XSCL"] == struct.pack("<f", 1.0)

    distant_subs = _subrecord_map(_raw_subrecords(target, 0x03000804))
    assert distant_subs[b"NAME"] == struct.pack("<I", 0x02000906)
    assert distant_subs[b"XSCL"] == struct.pack("<f", 2.0)

    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        assert [str(master) for master in plugin.masters] == [
            "Dummy.esm",
            "Other.esm",
            "Skyrim.esm",
        ]
        reopened_cell = plugin.find_record(0x03000800)
        assert reopened_cell is not None
        assert bytes(reopened_cell.signature) == b"CELL"
        assert int(reopened_cell.flags) == 0
        assert plugin.find_record(0x03000801) is not None
        assert plugin.find_record(0x03000802) is not None
        assert plugin.find_record(0x03000803) is not None
        assert plugin.find_record(0x03000804) is not None
        persistent = plugin.find_record(0x03000801)
        assert int(persistent.flags) == 0x400

    cell_map = {
        item["sourceFormId"]: item["targetFormId"] for item in plan["formIdMap"]
    }
    assert cell_map["0x02000800"] == "0x03000800"
    assert cell_map["0x02000801"] == "0x03000801"
    assert cell_map["0x02000802"] == "0x03000802"
    assert cell_map["0x02000803"] == "0x03000803"
    assert cell_map["0x02000804"] == "0x03000804"
    persistent_report = next(
        item for item in plan["references"] if item["formId"] == "0x03000801"
    )
    assert persistent_report["persistent"] is True
    assert persistent_report["base"]["rawFormId"] == 0x02000900
    assert persistent_report["base"]["origin"] == "Skyrim.esm"
    assert persistent_report["position"] == {
        "x": 100.0,
        "y": 200.0,
        "z": 300.0,
    }
    assert persistent_report["rotation"] == {
        "x": pytest.approx(0.1),
        "y": pytest.approx(0.2),
        "z": pytest.approx(0.3),
    }
    assert persistent_report["scale"] == 1.25
    remapped = {
        (item["subrecord"], item["role"]): item
        for item in persistent_report["links"]
    }
    assert (
        remapped[("XESP", "enableParent")]["toFormId"] == "0x03000802"
    )
    assert (
        remapped[("XTEL", "teleportDestination")]["toFormId"] == "0x03000802"
    )
    assert remapped[("XLKR", "linkedReference")]["toFormId"] == "0x03000802"
    assert remapped[("XLKR", "keyword")]["toFormId"] == "0x02000904"
    assert remapped[("XLOC", "lockKey")]["toFormId"] == "0x02000905"
    assert plan["remappedLinkCount"] >= 5


def test_signature_filters_and_plan_composition(
    home: Path, workspace: Path
) -> None:
    target = _target_with_dummy_master(workspace, "FilterTarget.esp")
    before = target.read_bytes()

    excluded = editing.clone_cell(
        "FilterTarget.esp",
        f"Source.esp:0x{SOURCE_CELL:08X}",
        exclude_signatures=["ACHR", "NAVM"],
        symbol="$clonedCell",
    )
    assert excluded["ok"] is True
    assert excluded["status"] == "pending"
    assert excluded["symbol"] == "$clonedCell"
    assert excluded["editorId"] == "SourceCell_Clone"
    assert excluded["clonedReferenceCount"] == 3
    excluded_report = {
        (item["signature"], item["sourceFormId"]): item
        for item in excluded["skipped"]
    }
    assert (
        excluded_report[("ACHR", "0x02000803")]["reason"] == "excluded_signature"
    )
    assert (
        excluded_report[("NAVM", "0x02000810")]["reason"] == "excluded_signature"
    )
    assert "SourceNpc" not in [
        item["editorId"] for item in excluded["references"]
    ]
    assert excluded["signatureFilter"]["exclude"] == ["ACHR", "NAVM"]
    assert target.read_bytes() == before

    included = editing.clone_cell(
        "FilterTarget.esp",
        "SourceCell",
        source_plugin="Source.esp",
        include_signatures=["ACHR"],
        editor_id="IncludedCell",
    )
    assert included["ok"] is True
    assert included["clonedReferenceCount"] == 1
    assert [item["signature"] for item in included["references"]] == ["ACHR"]
    skipped_reasons = {
        (item["signature"], item["reason"]) for item in included["skipped"]
    }
    assert ("REFR", "not_included_signature") in skipped_reasons
    assert ("NAVM", "not_included_signature") in skipped_reasons
    assert target.read_bytes() == before

    # The plan symbol from the first clone is usable by a later plan step.
    placed = editing.place_reference(
        "FilterTarget.esp",
        base="Skyrim.esm:0x00000900",
        cell="$clonedCell",
        position={"x": 9.0, "y": 8.0, "z": 7.0},
        plan_id=excluded["planId"],
    )
    assert placed["ok"] is True
    assert placed["cell"]["formId"] == "0x03000800"
    assert target.read_bytes() == before

    applied = editing.apply_plan(excluded["planId"])
    assert applied["status"] == "applied"
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    cell, _ancestors, parent_children, record_index = _find_record_path(
        parsed, 0x03000800, b"CELL"
    )
    children = next(
        child
        for child in parent_children[record_index + 1 :]
        if isinstance(child, RawGroup) and child.group_type == 6
    )
    type9 = next(group for group in children.children if group.group_type == 9)
    assert len(type9.children) == 2


def test_clone_light_plugin_formid_limits_and_errors(
    home: Path, workspace: Path
) -> None:
    target = workspace / "Light.esp"
    target.write_bytes(_plugin_bytes([], []))
    plan = editing.clone_cell(
        "Light.esp",
        "SourceCell",
        source_plugin="Source.esp",
        editor_id="LightClone",
        apply=True,
    )
    assert plan["status"] == "applied"
    assert plan["addedMasters"] == ["Other.esm", "Skyrim.esm"]
    assert plan["rawFormId"] == 0x02000800
    assert all(
        0x800 <= item["rawFormId"] & 0xFFFFFF <= 0xFFF
        for item in [plan["cell"], *plan["references"]]
    )

    target_esl = workspace / "Light.esl"
    target_esl.write_bytes(_plugin_bytes([], []))
    before = target_esl.read_bytes()
    backups_before = len(editing.list_backups())
    plans_before = len(editing.list_plans())
    with pytest.raises(EditingError) as exc_info:
        editing.clone_cell(
            "Light.esl",
            "SourceCell",
            source_plugin="Source.esp",
            form_id="0x00001000",
        )
    assert exc_info.value.code == "light_form_id_out_of_range"
    assert target_esl.read_bytes() == before
    assert len(editing.list_backups()) == backups_before
    assert len(editing.list_plans()) == plans_before

    # Fill the light plugin local range so cloning cannot allocate references.
    full_records = [
        _simple(b"STAT", object_id, f"Filler{index}")
        for index, object_id in enumerate(range(0x800, 0x1000))
    ]
    target_full = workspace / "FullLight.esl"
    target_full.write_bytes(
        _plugin_bytes(
            [],
            [_group(b"STAT", full_records)],
            flags=0x00000200,
        )
    )
    before_full = target_full.read_bytes()
    backups_before_full = len(editing.list_backups())
    with pytest.raises(EditingError) as exc_info:
        editing.clone_cell(
            "FullLight.esl",
            "SourceCell",
            source_plugin="Source.esp",
            apply=True,
        )
    assert exc_info.value.code == "form_id_space_exhausted"
    assert target_full.read_bytes() == before_full
    assert len(editing.list_backups()) == backups_before_full


def test_exterior_source_is_refused_and_preview_writes_nothing(
    home: Path, workspace: Path
) -> None:
    target = _target_with_dummy_master(workspace, "ExteriorTarget.esp")
    before = target.read_bytes()
    exterior = _record(
        b"CELL",
        SOURCE_CELL,
        _sub(b"EDID", b"ExteriorCell\x00")
        + _sub(b"FULL", b"Exterior Cell\x00")
        + _sub(b"DATA", struct.pack("<H", 0))
        + _sub(b"XCLC", struct.pack("<iiBxxx", 1, 2, 0)),
    )
    exterior_world = _record(
        b"WRLD",
        0x01000900,
        _sub(b"EDID", b"TestWorld\x00"),
    )
    (workspace / "Exterior.esp").write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"WRLD",
                    [
                        exterior_world,
                        _group(
                            struct.pack("<I", 0x01000900),
                            [
                                _group(
                                    struct.pack("<hh", 0, 0),
                                    [
                                        _group(
                                            struct.pack("<hh", 0, 0),
                                            [exterior],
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
            ],
        )
    )
    with pytest.raises(EditingError) as exc_info:
        editing.clone_cell(
            "ExteriorTarget.esp",
            "ExteriorCell",
            source_plugin="Exterior.esp",
        )
    assert exc_info.value.code == "source_not_interior"
    assert target.read_bytes() == before
    assert editing.list_plans() == []


def test_mcp_cell_clone_tool_resolves_lookup_and_applies(
    home: Path, workspace: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import cell_clone

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_cell_clone" in tools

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
            if str(query).casefold() == "sourcecell":
                return {
                    "record": {
                        "signature": "CELL",
                        "origin": "Source.esp",
                        "object_id": SOURCE_CELL & 0xFFFFFF,
                        "editor_id": "SourceCell",
                    },
                    "origin": "Source.esp",
                    "object_id": SOURCE_CELL & 0xFFFFFF,
                    "signature": "CELL",
                }
            if str(query).casefold() == "skyrim.esm:0x00000900":
                return {
                    "record": {
                        "signature": "STAT",
                        "origin": "Skyrim.esm",
                        "object_id": SKYRIM_STAT_A & 0xFFFFFF,
                    },
                    "origin": "Skyrim.esm",
                    "object_id": SKYRIM_STAT_A & 0xFFFFFF,
                    "signature": "STAT",
                }
            raise RuntimeError("not found")

    fake_engine = FakeEngine()

    def call(ctx, fn):
        return fn(fake_engine)

    fake = FakeMCP()
    cell_clone.register(fake, call, object(), object())
    tool = fake.tools["skyrim_cell_clone"]

    target = _target_with_dummy_master(workspace, "McpTarget.esp")
    before = target.read_bytes()
    preview = tool(
        None,
        "McpTarget.esp",
        source="SourceCell",
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "cell_clone"
    assert preview["sourcePlugin"] == "Source.esp"
    assert preview["formId"] == "0x03000800"
    assert preview["verification"]["reopenedWith"] == "bethkit"
    assert target.read_bytes() == before

    refused = tool(None, "McpTarget.esp", source="MissingCell")
    assert refused["ok"] is False
    assert refused["errorType"] == "source_cell_not_found"
    assert target.read_bytes() == before

    applied = editing.apply_plan(preview["planId"])
    assert applied["status"] == "applied"
    assert target.read_bytes() != before
    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        assert plugin.find_record(0x03000800) is not None
