"""Tests for package (PACK) and AI authoring."""

from __future__ import annotations

import asyncio
import math
import struct
from pathlib import Path
from typing import Any

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import EditingError, RawGroup, RawRecord
from skyrim_modding_mcp.editing.reference_place import _snapshot_values

TEST_CELL = 0x01000A00
TEST_LOCATION = 0x01000A01
TEST_QUEST = 0x01000A02
TEST_KEYWORD = 0x01000A03
TEST_IDLE = 0x01000A04
TEST_DIALOGUE = 0x01000A05
TEST_SWORD = 0x01000A06
TEST_PACKAGE = 0x01000A07
TEMPLATE_PACKAGE = 0x01000A08
TEMPLATE_NPC = 0x01000A09
TEST_GLOBAL = 0x01000A0A
TEST_NPC = 0x01000A0B

TEST_RACE = 0x01000A10
TEST_CLASS = 0x01000A11
TEST_VOICE = 0x01000A12
TEST_FACTION = 0x01000A13
TEST_OUTFIT = 0x01000A14


def _sub(signature: bytes, payload: bytes) -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


def _zstring(text: str) -> bytes:
    return text.encode("utf-8") + b"\x00"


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
    return _record(signature, form_id, _sub(b"EDID", _zstring(editor_id)))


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
        subrecords += _sub(b"MAST", _zstring(master))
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


def _pkdt_bytes(
    *,
    flags: int = 0,
    package_type: int = 18,
    interrupt_override: int = 0,
    preferred_speed: int = 2,
    unknown: int = 0,
    interrupt_flags: int = 0,
    unknown2: int = 0,
) -> bytes:
    return struct.pack(
        "<IBBBBHH",
        flags,
        package_type,
        interrupt_override,
        preferred_speed,
        unknown,
        interrupt_flags,
        unknown2,
    )


def _psdt_bytes(
    *,
    month: int = -1,
    day_of_week: int = -1,
    date: int = 0,
    hour: int = -1,
    minute: int = -1,
    duration: int = 0,
) -> bytes:
    return struct.pack(
        "<bbBbb3si",
        month,
        day_of_week,
        date,
        hour,
        minute,
        b"\x00\x00\x00",
        duration,
    )


def _pkcu_bytes(count: int = 0, template: int = 0, version: int = 0) -> bytes:
    return struct.pack("<III", count, template, version)


def _event_bytes(marker: bytes, *, idle: int = 0, topic: bytes = b"\x00" * 8) -> bytes:
    return _sub(marker, b"") + _sub(b"INAM", struct.pack("<I", idle)) + _sub(b"PDTO", topic)


def _pack_payload(subrecords: list[tuple[bytes, bytes]]) -> bytes:
    return b"".join(_sub(signature, payload) for signature, payload in subrecords)


def _existing_pack_payload(editor_id: str = "TestPackage") -> bytes:
    return _pack_payload(
        [
            (b"EDID", _zstring(editor_id)),
            (b"PKDT", _pkdt_bytes()),
            (b"PSDT", _psdt_bytes()),
            (b"PKCU", _pkcu_bytes(0, 0, 1)),
            (b"XNAM", b"\x02"),
        ]
    ) + _event_bytes(b"POBA") + _event_bytes(b"POEA") + _event_bytes(b"POCA")


def _template_pack_payload() -> bytes:
    return _pack_payload(
        [
            (b"EDID", _zstring("TemplatePackage")),
            (b"PKDT", _pkdt_bytes(package_type=19, preferred_speed=1, interrupt_flags=0x40)),
            (b"PSDT", _psdt_bytes(duration=60)),
            (b"PKCU", _pkcu_bytes(2, 0, 1)),
            (b"ANAM", _zstring("Location")),
            (b"PLDT", struct.pack("<iIi", 1, TEST_CELL, 128)),
            (b"ANAM", _zstring("Bool")),
            (b"CNAM", b"\x01"),
            (b"UNAM", b"\x00"),
            (b"UNAM", b"\x01"),
            (b"XNAM", b"\x05"),
            (b"POBA", b""),
            (b"INAM", struct.pack("<I", 0)),
            (b"PDTO", b"\x00" * 8),
            (b"POEA", b""),
            (b"INAM", struct.pack("<I", 0)),
            (b"PDTO", b"\x00" * 8),
            (b"POCA", b""),
            (b"INAM", struct.pack("<I", 0)),
            (b"PDTO", b"\x00" * 8),
        ]
    )


def _acbs_bytes() -> bytes:
    return struct.pack(
        "<Ihhhhhhhhhh",
        0,
        0,
        0,
        1,
        1,
        1,
        100,
        35,
        0,
        0,
        0,
    )


def _aidt_bytes() -> bytes:
    return bytes([0, 2, 50, 3, 0, 2, 0, 0]) + struct.pack("<III", 0, 0, 0)


def _template_npc_record() -> bytes:
    subrecords = [
        (b"EDID", _zstring("TemplateNpc")),
        (b"OBND", b"\x00" * 12),
        (b"ACBS", _acbs_bytes()),
        (b"SNAM", struct.pack("<IB3x", TEST_FACTION, 0)),
        (b"VTCK", struct.pack("<I", TEST_VOICE)),
        (b"RNAM", struct.pack("<I", TEST_RACE)),
        (b"AIDT", _aidt_bytes()),
        (b"PKID", struct.pack("<I", TEST_PACKAGE)),
        (b"CNAM", struct.pack("<I", TEST_CLASS)),
        (b"FULL", _zstring("Template Npc")),
        (b"DATA", b""),
        (b"DNAM", b"\x00" * 52),
        (b"QNAM", b"\x00" * 12),
    ]
    return _record(b"NPC_", TEMPLATE_NPC, _pack_payload(subrecords))


def _existing_npc_record() -> bytes:
    subrecords = [
        (b"EDID", _zstring("TestNpc")),
        (b"OBND", b"\x00" * 12),
        (b"ACBS", _acbs_bytes()),
        (b"AIDT", _aidt_bytes()),
        (b"PKID", struct.pack("<I", TEST_PACKAGE)),
        (b"RNAM", struct.pack("<I", TEST_RACE)),
        (b"CNAM", struct.pack("<I", TEST_CLASS)),
        (b"FULL", _zstring("Test Npc")),
        (b"DATA", b""),
        (b"DNAM", b"\x00" * 52),
        (b"QNAM", b"\x00" * 12),
    ]
    return _record(b"NPC_", TEST_NPC, _pack_payload(subrecords))


def _fixture_groups() -> list[bytes]:
    return [
        _group(b"CELL", [_simple(b"CELL", TEST_CELL, "TestCell")]),
        _group(b"LCTN", [_simple(b"LCTN", TEST_LOCATION, "TestLocation")]),
        _group(b"QUST", [_simple(b"QUST", TEST_QUEST, "TestQuest")]),
        _group(b"KYWD", [_simple(b"KYWD", TEST_KEYWORD, "TestKeyword")]),
        _group(b"IDLE", [_simple(b"IDLE", TEST_IDLE, "TestIdle")]),
        _group(b"DIAL", [_simple(b"DIAL", TEST_DIALOGUE, "TestDialogue")]),
        _group(b"MISC", [_simple(b"MISC", TEST_SWORD, "TestSword")]),
        _group(b"GLOB", [_simple(b"GLOB", TEST_GLOBAL, "TestGlobal")]),
        _group(
            b"RACE",
            [_simple(b"RACE", TEST_RACE, "TestRace")],
        ),
        _group(
            b"CLAS",
            [_simple(b"CLAS", TEST_CLASS, "TestClass")],
        ),
        _group(
            b"VTYP",
            [_simple(b"VTYP", TEST_VOICE, "TestVoice")],
        ),
        _group(
            b"FACT",
            [_simple(b"FACT", TEST_FACTION, "TestFaction")],
        ),
        _group(
            b"OTFT",
            [_simple(b"OTFT", TEST_OUTFIT, "TestOutfit")],
        ),
        _group(
            b"PACK",
            [
                _record(b"PACK", TEST_PACKAGE, _existing_pack_payload()),
                _record(b"PACK", TEMPLATE_PACKAGE, _template_pack_payload()),
            ],
        ),
        _group(
            b"NPC_",
            [_template_npc_record(), _existing_npc_record()],
        ),
    ]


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


def _raw_dict(path: Path, form_id: int) -> dict[bytes, list[bytes]]:
    result: dict[bytes, list[bytes]] = {}
    for signature, payload in _raw_subrecords(path, form_id):
        result.setdefault(signature, []).append(payload)
    return result


def _field_values(path: Path, form_id: int) -> dict[str, Any]:
    catalog = bk.SchemaCatalog.embedded()
    package = catalog.package(bk.Game.SKYRIM_SE)
    context = bk.SemanticContext(package)
    try:
        with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
            record = plugin.find_record(form_id)
            assert record is not None
            snapshot = context.snapshot(record, localized=plugin.is_localized)
            return _snapshot_values(snapshot)
    finally:
        context.close()
        package.close()
        catalog.close()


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


@pytest.fixture
def target(workspace: Path) -> Path:
    path = workspace / "PkgFixture.esp"
    path.write_bytes(_plugin_bytes(["Skyrim.esm"], _fixture_groups()))
    return path


def _valid_condition() -> dict[str, Any]:
    return {
        "type": 0,
        "comparison_value": 1.0,
        "function": 612,
        "parameter_1": 14,
        "parameter_2": 0,
        "run_on": "subject",
        "reference": 0,
        "parameter_3": -1,
    }


def test_create_package_preview_link_npc_apply_and_reopen(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    npc_plan = editing.create_npc(
        "PkgFixture.esp",
        template="TemplateNpc",
        editor_id="LinkedNpc",
        symbol="$npc",
    )
    assert npc_plan["status"] == "pending"
    plan_id = npc_plan["planId"]
    npc_raw = int(npc_plan["rawFormId"])

    result = editing.create_package(
        "PkgFixture.esp",
        plan_id=plan_id,
        template="TemplatePackage",
        editor_id="AuthoredPackage",
        symbol="$pkg",
        package_type="package",
        flags=["preferred_speed", "allow_swimming"],
        preferred_speed="run",
        interrupt_flags=["hellos_to_player", "allow_idle_chatter"],
        schedule={
            "month": 2,
            "day_of_week": "weekdays",
            "date": 0,
            "hour": 8,
            "minute": 30,
            "duration": 120,
        },
        locations=[
            {"type": "in_cell", "cell": "TestCell", "radius": 256, "activity_id": 0}
        ],
        targets=[
            {
                "type": "object_id",
                "target": "TestSword",
                "count": 0,
                "activity_id": 1,
            }
        ],
        data_inputs=[{"type": "Bool", "value": True, "activity_id": 2}],
        procedures=[
            {
                "branch_type": "Procedure",
                "procedure_type": "Sandbox",
                "flags": 1,
                "data_inputs": [0, 1, 2],
                "conditions": [_valid_condition()],
            }
        ],
        conditions=[_valid_condition(), _valid_condition()],
        owner_quest="TestQuest",
        xnam=7,
        package_version=4,
        on_begin={"idle": "TestIdle"},
        link_npc="$npc",
    )
    assert result["ok"] is True
    assert result["status"] == "pending"
    assert result["action"] == "package_create"
    assert result["editorId"] == "AuthoredPackage"
    assert result["symbol"] == "$pkg"
    package_raw = int(result["rawFormId"])
    assert target.read_bytes() == before
    package = result["packageCreate"]
    assert package["packageType"] == 18
    assert package["isTemplate"] is False
    assert package["dataInputCount"] == 3
    assert package["conditionCount"] == 2
    assert package["schedule"]["hour"] == 8
    assert package["schedule"]["duration"] == 120
    assert package["locations"][0]["radius"] == 256
    assert package["targets"][0]["targetType"] == 1
    assert package["procedures"][0]["procedureType"] == "Sandbox"
    assert package["pkcu"]["dataInputCount"] == 3
    assert package["pkcu"]["template"]["formId"] == "0x01000A08"
    assert package["events"]["begin"]["idle"]["formId"] == "0x01000A04"
    assert package["linkedNpcs"][0]["npcFormId"] == f"0x{npc_raw:08X}"
    assert package["linkedNpcs"][0]["existingPackages"] == ["0x01000A07"]
    assert package["linkedNpcs"][0]["pkidFormIds"] == [
        "0x01000A07",
        f"0x{package_raw:08X}",
    ]
    verification = result["verification"]
    assert verification["reopenedWith"] == "bethkit"
    assert verification["recordFound"] is True
    assert verification["fieldsVerified"] is True
    assert verification["pkcuCountVerified"] is True
    assert verification["scheduleVerified"] is True
    assert verification["locationsVerified"] is True
    assert verification["targetsVerified"] is True
    assert verification["proceduresVerified"] is True
    assert verification["conditionsVerified"] is True
    assert verification["npcLinksVerified"] is True
    assert verification["npcLinks"][0]["packageFormId"] == f"0x{package_raw:08X}"
    assert result["preview"]["packageCreate"]["editorId"] == "AuthoredPackage"
    assert result["preview"]["packageLink"]["links"][0]["added"] is True
    assert "verified with bethkit" in result["preview"]["summary"]

    applied = editing.apply_plan(plan_id, home=home)
    assert applied["status"] == "applied"
    assert applied["backupId"]

    raw = _raw_dict(target, package_raw)
    assert raw[b"EDID"] == [_zstring("AuthoredPackage")]
    assert raw[b"PKDT"] == [
        _pkdt_bytes(
            flags=0x00042000,
            package_type=18,
            preferred_speed=2,
            interrupt_flags=0x0081,
        )
    ]
    assert raw[b"PSDT"] == [
        _psdt_bytes(
            month=2,
            day_of_week=7,
            date=0,
            hour=8,
            minute=30,
            duration=120,
        )
    ]
    assert raw[b"PKCU"] == [_pkcu_bytes(3, TEMPLATE_PACKAGE, 4)]
    assert raw[b"ANAM"][:3] == [
        _zstring("Location"),
        _zstring("SingleRef"),
        _zstring("Bool"),
    ]
    assert raw[b"PLDT"] == [struct.pack("<iIi", 1, TEST_CELL, 256)]
    assert raw[b"PTDA"] == [struct.pack("<iIi", 1, TEST_SWORD, 0)]
    assert raw[b"CNAM"] == [b"\x01"]
    assert raw[b"UNAM"][:3] == [b"\x00", b"\x01", b"\x02"]
    assert raw[b"XNAM"] == [b"\x07"]
    assert raw[b"QNAM"] == [struct.pack("<I", TEST_QUEST)]
    assert len(raw[b"CTDA"]) == 3
    assert all(len(payload) == 32 for payload in raw[b"CTDA"])
    assert raw[b"ANAM"][3:] == [_zstring("Procedure")]
    assert raw[b"PNAM"][0] == _zstring("Sandbox")
    assert raw[b"FNAM"] == [struct.pack("<I", 1)]
    assert raw[b"PKC2"] == [b"\x00", b"\x01", b"\x02", b"\xff"]
    # Auto-generated procedure data for the three data input activity ids.
    assert raw[b"BNAM"][:3] == [
        _zstring("Location"),
        _zstring("SingleRef"),
        _zstring("Bool"),
    ]
    assert raw[b"INAM"][0] == struct.pack("<I", TEST_IDLE)
    assert raw[b"POBA"] == [b""]
    assert raw[b"POEA"] == [b""]
    assert raw[b"POCA"] == [b""]

    fields = _field_values(target, package_raw)
    assert fields["PACK/0:Editor ID/payload"] == "AuthoredPackage"
    assert fields["PACK/2:Pack Data/payload/1:Type"] == 18
    assert fields["PACK/3:Schedule/payload/3:Hour"] == 8
    assert fields["PACK/3:Schedule/payload/4:Minute"] == 30
    assert fields["PACK/3:Schedule/payload/6:Duration (minutes)"] == 120
    assert fields["PACK/8:Counter/payload/0:Data Input Count"] == 3
    assert fields["PACK/8:Counter/payload/1:Package Template"] == TEMPLATE_PACKAGE
    assert fields["PACK/8:Counter/payload/2:Version Counter (autoincremented)"] == 4

    npc_raws = _raw_dict(target, npc_raw)
    assert npc_raws[b"PKID"] == [
        struct.pack("<I", TEST_PACKAGE),
        struct.pack("<I", package_raw),
    ]


def test_edit_package_previews_by_default_and_applies(
    home: Path, workspace: Path, target: Path
) -> None:
    created = editing.create_package(
        "PkgFixture.esp",
        template="TemplatePackage",
        editor_id="EditablePackage",
        locations=[
            {"type": "in_cell", "cell": "TestCell", "radius": 100, "activity_id": 0}
        ],
        targets=[{"type": "self", "count": 0, "activity_id": 1}],
        conditions=[_valid_condition()],
        procedures=[
            {
                "procedure_type": "Travel",
                "flags": 0,
                "data_inputs": [0],
            }
        ],
        apply=True,
    )
    assert created["status"] == "applied"
    package_raw = int(created["rawFormId"])
    before = target.read_bytes()

    preview = editing.edit_package(
        "PkgFixture.esp",
        "EditablePackage",
        schedule={
            "month": -1,
            "day_of_week": "weekends",
            "date": 0,
            "hour": 9,
            "minute": 15,
            "duration": 45,
        },
        locations=[
            {
                "type": "near_linked_reference",
                "keyword": "TestKeyword",
                "radius": 64,
                "activity_id": 0,
            }
        ],
        data_inputs=None,
        owner_quest="TestQuest",
        xnam=3,
        package_version=5,
        conditions=[
            {
                **_valid_condition(),
                "comparison_value": 2.5,
                "global": None,
            }
        ],
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "package_edit"
    assert preview["editorId"] == "EditablePackage"
    assert target.read_bytes() == before
    edit_report = preview["packageEdit"]
    assert edit_report["schedule"]["hour"] == 9
    assert edit_report["ownerQuest"]["formId"] == "0x01000A02"
    assert edit_report["pkcu"]["version"] == 5
    assert edit_report["xnam"] == 3
    assert edit_report["changes"]
    assert preview["verification"]["fieldsVerified"] is True
    assert preview["verification"]["scheduleVerified"] is True

    applied = editing.apply_plan(preview["planId"], home=home)
    assert applied["status"] == "applied"
    assert target.read_bytes() != before
    raw = _raw_dict(target, package_raw)
    assert raw[b"PSDT"] == [
        _psdt_bytes(
            month=-1,
            day_of_week=8,
            date=0,
            hour=9,
            minute=15,
            duration=45,
        )
    ]
    assert raw[b"PKCU"] == [_pkcu_bytes(2, TEMPLATE_PACKAGE, 5)]
    assert raw[b"PLDT"] == [struct.pack("<iIi", 6, TEST_KEYWORD, 64)]
    assert raw[b"PTDA"] == [struct.pack("<iIi", 6, 0, 0)]
    assert raw[b"QNAM"] == [struct.pack("<I", TEST_QUEST)]
    assert raw[b"XNAM"] == [b"\x03"]
    assert len(raw[b"CTDA"]) == 1
    assert struct.unpack("<I", raw[b"CTDA"][0][4:8])[0] == struct.unpack(
        "<I", struct.pack("<f", 2.5)
    )[0]

    second = editing.edit_package(
        "PkgFixture.esp",
        "EditablePackage",
        targets=[{"type": "object_id", "target": "TestSword", "activity_id": 1}],
        procedures=[
            {
                "branch_type": "Sequence",
                "branches": [
                    {
                        "branch_type": "Procedure",
                        "procedure_type": "Sandbox",
                        "flags": 0,
                        "data_inputs": [0],
                    }
                ],
            }
        ],
        apply=True,
    )
    assert second["status"] == "applied"
    raw2 = _raw_dict(target, package_raw)
    assert raw2[b"PTDA"] == [struct.pack("<iIi", 1, TEST_SWORD, 0)]
    assert raw2[b"ANAM"][-2:] == [_zstring("Sequence"), _zstring("Procedure")]
    assert raw2[b"PNAM"][0] == _zstring("Sandbox")
    assert second["verification"]["proceduresVerified"] is True


def test_invalid_package_data_fails_before_writing(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    initial_plans = len(editing.list_plans())

    def expect_error(fn, code: str) -> EditingError:
        with pytest.raises(EditingError) as info:
            fn()
        assert info.value.code == code
        assert target.read_bytes() == before
        assert len(editing.list_plans()) == initial_plans
        return info.value

    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp", editor_id="BadScheduleHour", schedule={"hour": 24}
        ),
        "invalid_schedule",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="BadScheduleDay",
            schedule={"day_of_week": "Funday"},
        ),
        "invalid_schedule",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp", editor_id="BadScheduleDate", date=32
        ),
        "invalid_schedule",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp", editor_id="BadScheduleDuration", duration=-1
        ),
        "invalid_schedule",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="BadTargetType",
            targets=[{"type": "teleport", "reference": "TestCell"}],
        ),
        "invalid_target_data",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="MissingTarget",
            targets=[{"type": "specific_reference"}],
        ),
        "invalid_target_data",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="WrongTargetSignature",
            targets=[{"type": "object_id", "target": "TestCell"}],
        ),
        "invalid_reference_type",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="UnknownTargetSymbol",
            targets=[{"type": "specific_reference", "target": "$missing"}],
        ),
        "unknown_symbol",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="BadLocationType",
            locations=[{"type": "far_reference", "reference": "TestCell"}],
        ),
        "invalid_location_data",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="BadLocationRadius",
            locations=[{"type": "in_cell", "cell": "TestCell", "radius": -1}],
        ),
        "invalid_location_data",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="WrongLocationSignature",
            locations=[
                {"type": "in_cell", "cell": "TestKeyword", "radius": 1}
            ],
        ),
        "invalid_reference_type",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="BadConditionFunction",
            conditions=[{"function": 70000}],
        ),
        "invalid_condition",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="BadConditionRunOn",
            conditions=[{"function": 612, "run_on": 9}],
        ),
        "invalid_condition",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="BadProcedureType",
            locations=[
                {"type": "in_cell", "cell": "TestCell", "activity_id": 0}
            ],
            procedures=[{"procedure_type": ""}],
        ),
        "invalid_procedure_data",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="BadProcedureBranch",
            procedures=[{"branch_type": "Teleport"}],
        ),
        "invalid_procedure_data",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="BadProcedureFlags",
            locations=[
                {"type": "in_cell", "cell": "TestCell", "activity_id": 0}
            ],
            procedures=[{"procedure_type": "Travel", "flags": "warp"}],
        ),
        "invalid_procedure_data",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="BadProcedureInput",
            locations=[
                {"type": "in_cell", "cell": "TestCell", "activity_id": 0}
            ],
            procedures=[{"procedure_type": "Travel", "data_inputs": [99]}],
        ),
        "invalid_procedure_data",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="BadProcedureContainer",
            procedures=[{"branch_type": "Sequence"}],
        ),
        "invalid_procedure_data",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="BadLinkSignature",
            link_npc="TestCell",
        ),
        "invalid_reference_type",
    )
    expect_error(
        lambda: editing.create_package(
            "PkgFixture.esp",
            editor_id="BadLinkSymbol",
            link_npc="$missing",
        ),
        "unknown_symbol",
    )

    # Invalid edit data also leaves the target and plan list untouched.
    existing = editing.create_package(
        "PkgFixture.esp",
        editor_id="ValidBeforeInvalidEdit",
        locations=[{"type": "in_cell", "cell": "TestCell", "activity_id": 0}],
        apply=True,
    )
    assert existing["status"] == "applied"
    before = target.read_bytes()
    initial_plans = len(editing.list_plans())
    expect_error(
        lambda: editing.edit_package(
            "PkgFixture.esp", "ValidBeforeInvalidEdit", schedule={"minute": 60}
        ),
        "invalid_schedule",
    )
    expect_error(
        lambda: editing.edit_package(
            "PkgFixture.esp",
            "ValidBeforeInvalidEdit",
            targets=[{"type": "ref_alias"}],
        ),
        "invalid_target_data",
    )
    expect_error(
        lambda: editing.edit_package(
            "PkgFixture.esp",
            "ValidBeforeInvalidEdit",
            procedures=[{"procedure_type": "Sandbox", "data_inputs": [77]}],
        ),
        "invalid_procedure_data",
    )


def test_package_link_dedicated_tool_preserves_existing_and_is_idempotent(
    home: Path, workspace: Path, target: Path
) -> None:
    created = editing.create_package(
        "PkgFixture.esp",
        editor_id="LinkTargetPackage",
        apply=True,
    )
    assert created["status"] == "applied"
    package_raw = int(created["rawFormId"])
    before = target.read_bytes()

    preview = editing.link_package("PkgFixture.esp", "LinkTargetPackage", "TestNpc")
    assert preview["status"] == "pending"
    assert preview["action"] == "package_link"
    assert target.read_bytes() == before
    link_report = preview["packageLink"]["npcLinks"][0]
    assert link_report["npcFormId"] == f"0x{TEST_NPC:08X}"
    assert link_report["existingPackages"] == [f"0x{TEST_PACKAGE:08X}"]
    assert link_report["added"] is True
    verification = preview["verification"]
    assert verification["npcLinksVerified"] is True
    assert verification["npcLinks"][0]["pkidFormIds"] == [
        f"0x{TEST_PACKAGE:08X}",
        f"0x{package_raw:08X}",
    ]

    applied = editing.apply_plan(preview["planId"], home=home)
    assert applied["status"] == "applied"
    raw = _raw_dict(target, TEST_NPC)
    assert raw[b"PKID"] == [
        struct.pack("<I", TEST_PACKAGE),
        struct.pack("<I", package_raw),
    ]

    duplicate = editing.link_package(
        "PkgFixture.esp", "LinkTargetPackage", "TestNpc", apply=True
    )
    assert duplicate["status"] == "applied"
    assert duplicate["packageLink"]["npcLinks"][0]["alreadyLinked"] is True
    raw2 = _raw_dict(target, TEST_NPC)
    assert raw2[b"PKID"].count(struct.pack("<I", package_raw)) == 1
    assert raw2[b"PKID"][0] == struct.pack("<I", TEST_PACKAGE)


def test_package_template_flag_automatic_masters_and_esl_rules(
    home: Path, workspace: Path, target: Path
) -> None:
    minimal_groups = [
        _group(
            b"PACK",
            [
                _record(b"PACK", 0x00000A08, _template_pack_payload()),
            ],
        )
    ]
    light_path = workspace / "PkgLight.esl"
    light_path.write_bytes(_plugin_bytes([], minimal_groups))

    def lookup(query: Any) -> dict[str, Any]:
        text = str(query)
        if "ExternalLocation" in text or "123456" in text.lower():
            return {
                "origin": "Skyrim.esm",
                "object_id": 0x00123456,
                "signature": "LCTN",
                "editor_id": "ExternalLocation",
            }
        raise RuntimeError("not found")

    result = editing.create_package(
        "PkgLight.esl",
        template="TemplatePackage",
        editor_id="TemplateAuthored",
        is_template=True,
        locations=[
            {
                "type": "alias_location",
                "location": "ExternalLocation",
                "radius": 32,
                "activity_id": 0,
            }
        ],
        resolve_form_id=lookup,
    )
    assert result["status"] == "pending"
    assert result["rawFormId"] == 0x01000800
    assert result["addedMasters"] == ["Skyrim.esm"]
    assert result["mastersBefore"] == []
    assert result["mastersAfter"] == ["Skyrim.esm"]
    assert result["package"]["packageType"] == 19
    assert result["package"]["isTemplate"] is True
    assert result["package"]["pkcu"]["template"]["formId"] == "0x01000A08"
    assert result["package"]["locations"][0]["reference"]["origin"] == "Skyrim.esm"
    assert result["verification"]["recordFound"] is True

    applied = editing.apply_plan(result["planId"], home=home)
    assert applied["status"] == "applied"
    with bk.Plugin.open(light_path, bk.Game.SKYRIM_SE) as plugin:
        assert list(plugin.masters) == ["Skyrim.esm"]
    raw = _raw_dict(light_path, 0x01000800)
    assert raw[b"PKDT"][0][4] == 19
    assert raw[b"PLDT"] == [struct.pack("<iIi", 9, 0x00123456, 32)]
    assert raw[b"PKCU"] == [_pkcu_bytes(1, 0x01000A08, 1)]

    with pytest.raises(EditingError) as info:
        editing.create_package(
            "PkgLight.esl",
            editor_id="OutOfRange",
            form_id="0x00000400",
        )
    assert info.value.code == "light_form_id_out_of_range"

    valid_request = editing.create_package(
        "PkgLight.esl",
        editor_id="InLightRange",
        form_id="0x00000FFF",
        apply=True,
    )
    assert valid_request["status"] == "applied"
    assert valid_request["rawFormId"] == 0x01000FFF


def test_mcp_package_tools_registration_preview_apply_and_errors(
    home: Path, workspace: Path, target: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import package_create

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_package_create" in tools
    assert "skyrim_package_edit" in tools
    assert "skyrim_package_link" in tools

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

    def call(ctx, fn):
        return fn(FakeEngine())

    fake = FakeMCP()
    package_create.register(fake, call, object(), object())

    before = target.read_bytes()
    preview = fake.tools["skyrim_package_create"](
        None,
        "PkgFixture.esp",
        template="TemplatePackage",
        editor_id="McpPackage",
        schedule={"hour": 6, "minute": 5, "duration": 30},
        locations=[
            {"type": "in_cell", "cell": "TestCell", "radius": 10, "activity_id": 0}
        ],
        targets=[{"type": "self", "activity_id": 1}],
        procedures=[
            {"procedure_type": "Travel", "flags": 0, "data_inputs": [0]}
        ],
        conditions=[_valid_condition()],
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "package_create"
    assert preview["verification"]["fieldsVerified"] is True
    assert target.read_bytes() == before
    package_raw = int(preview["rawFormId"])

    refused = fake.tools["skyrim_package_create"](
        None,
        "PkgFixture.esp",
        editor_id="McpBad",
        schedule={"hour": 99},
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "invalid_schedule"
    assert target.read_bytes() == before

    applied = fake.tools["skyrim_package_create"](
        None,
        "PkgFixture.esp",
        editor_id="McpApplied",
        locations=[
            {"type": "in_cell", "cell": "TestCell", "activity_id": 0}
        ],
        apply=True,
    )
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert applied["signature"] == "PACK"
    assert applied["backupId"]
    assert target.read_bytes() != before

    edit_preview = fake.tools["skyrim_package_edit"](
        None,
        "PkgFixture.esp",
        "McpApplied",
        schedule={"day_of_week": "any", "hour": 4, "minute": 10},
        apply=False,
    )
    assert edit_preview["ok"] is True
    assert edit_preview["status"] == "pending"
    assert edit_preview["action"] == "package_edit"
    assert edit_preview["packageEdit"]["schedule"]["hour"] == 4

    link_preview = fake.tools["skyrim_package_link"](
        None,
        "PkgFixture.esp",
        "McpApplied",
        "TestNpc",
    )
    assert link_preview["ok"] is True
    assert link_preview["status"] == "pending"
    assert link_preview["action"] == "package_link"
    assert link_preview["packageLink"]["npcLinks"][0]["added"] is True
    del package_raw
