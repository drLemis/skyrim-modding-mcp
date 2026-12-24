"""Tests for NPC creation, editing groups, placement, and symbolic references."""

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

TEST_RACE = 0x01000900
TEST_CLASS = 0x01000901
TEST_FACTION = 0x01000902
TEST_OUTFIT = 0x01000903
TEST_SWORD = 0x01000904
TEST_POTION = 0x01000905
TEST_SPELL = 0x01000906
TEST_PERK = 0x01000907
TEST_PACKAGE = 0x01000908
TEST_KEYWORD = 0x01000909
TEST_VOICE = 0x0100090A
ALT_RACE = 0x01000910
ALT_CLASS = 0x01000911
ALT_OUTFIT = 0x01000912
ALT_VOICE = 0x01000913
ALT_FACTION = 0x01000914
ALT_ITEM = 0x01000915
ALT_SPELL = 0x01000916
ALT_PERK = 0x01000917
ALT_PACKAGE = 0x01000918
ALT_KEYWORD = 0x01000919
TEMPLATE_NPC = 0x01000920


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


def _acbs_bytes(
    *,
    flags: int = 0,
    magicka_offset: int = 0,
    stamina_offset: int = 0,
    level: int = 1,
    calc_min_level: int = 1,
    calc_max_level: int = 1,
    speed_multiplier: int = 100,
    disposition_base: int = 35,
    template_flags: int = 0,
    health_offset: int = 0,
    bleedout_override: int = 0,
) -> bytes:
    return struct.pack(
        "<Ihhhhhhhhhh",
        flags,
        magicka_offset,
        stamina_offset,
        level,
        calc_min_level,
        calc_max_level,
        speed_multiplier,
        disposition_base,
        template_flags,
        health_offset,
        bleedout_override,
    )


def _aidt_bytes(
    *,
    aggression: int = 0,
    confidence: int = 2,
    energy_level: int = 50,
    responsibility: int = 3,
    mood: int = 0,
    assistance: int = 2,
    aggro_radius_behavior: int = 0,
    unused: int = 0,
    warn: int = 0,
    warn_attack: int = 0,
    attack: int = 0,
) -> bytes:
    return (
        bytes(
            [
                aggression,
                confidence,
                energy_level,
                responsibility,
                mood,
                assistance,
                aggro_radius_behavior,
                unused,
            ]
        )
        + struct.pack("<III", warn, warn_attack, attack)
    )


def _template_npc_record() -> bytes:
    subrecords = [
        (b"EDID", b"TemplateNpc\x00"),
        (b"OBND", b"\x00" * 12),
        (b"ACBS", _acbs_bytes()),
        (b"SNAM", struct.pack("<IB3x", TEST_FACTION, 0)),
        (b"VTCK", struct.pack("<I", TEST_VOICE)),
        (b"RNAM", struct.pack("<I", TEST_RACE)),
        (b"COCT", struct.pack("<I", 1)),
        (b"CNTO", struct.pack("<Ii", TEST_POTION, 1)),
        (b"AIDT", _aidt_bytes()),
        (b"CNAM", struct.pack("<I", TEST_CLASS)),
        (b"FULL", b"Template Name\x00"),
        (b"DATA", b""),
        (b"DNAM", b"\x00" * 52),
        (b"NAM5", struct.pack("<H", 0)),
        (b"NAM6", struct.pack("<f", 1.0)),
        (b"NAM7", struct.pack("<f", 0.75)),
        (b"NAM8", struct.pack("<I", 0)),
        (b"DOFT", struct.pack("<I", TEST_OUTFIT)),
        (b"QNAM", b"\x00" * 12),
    ]
    return _record(
        b"NPC_",
        TEMPLATE_NPC,
        b"".join(_sub(signature, payload) for signature, payload in subrecords),
    )


def _fixture_groups() -> list[bytes]:
    return [
        _group(
            b"RACE",
            [
                _simple(b"RACE", TEST_RACE, "TestRace"),
                _simple(b"RACE", ALT_RACE, "AltRace"),
            ],
        ),
        _group(
            b"CLAS",
            [
                _simple(b"CLAS", TEST_CLASS, "TestClass"),
                _simple(b"CLAS", ALT_CLASS, "AltClass"),
            ],
        ),
        _group(
            b"FACT",
            [
                _simple(b"FACT", TEST_FACTION, "TestFaction"),
                _simple(b"FACT", ALT_FACTION, "AltFaction"),
            ],
        ),
        _group(
            b"OTFT",
            [
                _simple(b"OTFT", TEST_OUTFIT, "TestOutfit"),
                _simple(b"OTFT", ALT_OUTFIT, "AltOutfit"),
            ],
        ),
        _group(
            b"MISC",
            [
                _simple(b"MISC", TEST_SWORD, "TestSword"),
                _simple(b"MISC", TEST_POTION, "TestPotion"),
                _simple(b"MISC", ALT_ITEM, "AltItem"),
            ],
        ),
        _group(
            b"SPEL",
            [
                _simple(b"SPEL", TEST_SPELL, "TestSpell"),
                _simple(b"SPEL", ALT_SPELL, "AltSpell"),
            ],
        ),
        _group(
            b"PERK",
            [
                _simple(b"PERK", TEST_PERK, "TestPerk"),
                _simple(b"PERK", ALT_PERK, "AltPerk"),
            ],
        ),
        _group(
            b"PACK",
            [
                _simple(b"PACK", TEST_PACKAGE, "TestPackage"),
                _simple(b"PACK", ALT_PACKAGE, "AltPackage"),
            ],
        ),
        _group(
            b"KYWD",
            [
                _simple(b"KYWD", TEST_KEYWORD, "TestKeyword"),
                _simple(b"KYWD", ALT_KEYWORD, "AltKeyword"),
            ],
        ),
        _group(
            b"VTYP",
            [
                _simple(b"VTYP", TEST_VOICE, "TestVoice"),
                _simple(b"VTYP", ALT_VOICE, "AltVoice"),
            ],
        ),
        _group(b"NPC_", [_template_npc_record()]),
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
    path = workspace / "NpcFixture.esp"
    path.write_bytes(_plugin_bytes(["Skyrim.esm"], _fixture_groups()))
    return path


def test_template_clone_preview_apply_and_reopen(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()

    plan = editing.create_npc(
        "NpcFixture.esp",
        template="TemplateNpc",
        editor_id="ClonedNpc",
        name="Cloned Npc",
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "npc_create"
    assert plan["signature"] == "NPC_"
    assert plan["formId"] == "0x01000800"
    assert plan["rawFormId"] == 0x01000800
    assert plan["editorId"] == "ClonedNpc"
    assert plan["template"]["sourceEditorId"] == "TemplateNpc"
    assert plan["template"]["sourcePlugin"] == "NpcFixture.esp"
    assert plan["preview"]["npcCreate"]["formId"] == "0x01000800"
    assert plan["preview"]["npcCreate"]["template"]["sourceEditorId"] == "TemplateNpc"
    assert "ClonedNpc" in plan["preview"]["summary"]
    verification = plan["verification"]
    assert verification["reopenedWith"] == "bethkit"
    assert verification["recordFound"] is True
    assert verification["fieldsVerified"] is True
    assert verification["groupsVerified"] is True
    assert verification["schemaDecoded"] is True
    assert verification["schemaValidated"] is True
    assert verification["placementVerified"] is False
    assert plan["schemaDecoded"] is True
    assert target.read_bytes() == before
    assert editing.list_plans()[0]["status"] == "pending"

    applied = editing.apply_plan(plan["planId"], home=home)
    assert applied["status"] == "applied"
    assert applied["backupId"]
    assert target.read_bytes() != before

    raw = dict(_raw_subrecords(target, 0x01000800))
    assert raw[b"EDID"] == b"ClonedNpc\x00"
    assert raw[b"FULL"] == b"Cloned Npc\x00"
    assert raw[b"OBND"] == b"\x00" * 12
    assert raw[b"RNAM"] == struct.pack("<I", TEST_RACE)
    assert raw[b"CNAM"] == struct.pack("<I", TEST_CLASS)
    assert raw[b"DOFT"] == struct.pack("<I", TEST_OUTFIT)
    assert raw[b"SNAM"] == struct.pack("<IB3x", TEST_FACTION, 0)
    assert raw[b"COCT"] == struct.pack("<I", 1)
    assert raw[b"CNTO"] == struct.pack("<Ii", TEST_POTION, 1)
    assert raw[b"DATA"] == b""
    assert len(raw[b"DNAM"]) == 52
    assert raw[b"NAM6"] == struct.pack("<f", 1.0)
    assert raw[b"NAM7"] == struct.pack("<f", 0.75)
    assert raw[b"QNAM"] == b"\x00" * 12

    snapshot = _snapshot(target, 0x01000800)
    assert _field_value(snapshot, "NPC_/0:Editor ID") == "ClonedNpc"
    assert _field_value(snapshot, "NPC_/29:Name") == "Cloned Npc"
    assert _field_value(snapshot, "NPC_/8:Race") == TEST_RACE
    assert _field_value(snapshot, "NPC_/28:Class") == TEST_CLASS
    assert _field_value(snapshot, "NPC_/43:Default outfit") == TEST_OUTFIT
    assert (
        _field_value(snapshot, "NPC_/24:AI Data/payload/2:Energy Level") == 50
    )
    assert (
        _field_value(snapshot, "NPC_/32:Player Skills/payload/2:Health") == 0
    )


def test_edit_race_class_outfit_voice_ai_and_configuration(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    result = editing.create_npc(
        "NpcFixture.esp",
        template="TemplateNpc",
        editor_id="EditedNpc",
        race="AltRace",
        class_id="AltClass",
        outfit="AltOutfit",
        voice="AltVoice",
        ai_data={
            "aggression": "aggressive",
            "confidence": 3,
            "energy_level": 75,
            "responsibility": "no crime",
            "mood": "happy",
            "assistance": 1,
            "aggro": {
                "radiusBehavior": 1,
                "warn": 100,
                "warnAttack": 200,
                "attack": 300,
            },
        },
        configuration={
            "flags": 0x2B1,
            "magicka_offset": 15,
            "stamina_offset": -10,
            "level": 5,
            "calc_min_level": 4,
            "calc_max_level": 20,
            "speed_multiplier": 110,
            "disposition_base": 40,
            "template_flags": 7,
            "health_offset": -5,
            "bleedout_override": 10,
        },
        apply=True,
    )
    assert result["status"] == "applied"
    assert result["formId"] == "0x01000800"
    assert result["race"]["formId"] == "0x01000910"
    assert result["race"]["signature"] == "RACE"
    assert result["class"]["formId"] == "0x01000911"
    assert result["outfit"]["formId"] == "0x01000912"
    assert result["voice"]["formId"] == "0x01000913"
    assert result["aiData"]["energyLevel"] == 75
    assert result["configuration"]["calcMaxLevel"] == 20
    verification = result["verification"]
    assert verification["fieldsVerified"] is True
    assert verification["groupsVerified"] is True

    raw = dict(_raw_subrecords(target, 0x01000800))
    assert raw[b"RNAM"] == struct.pack("<I", ALT_RACE)
    assert raw[b"CNAM"] == struct.pack("<I", ALT_CLASS)
    assert raw[b"DOFT"] == struct.pack("<I", ALT_OUTFIT)
    assert raw[b"VTCK"] == struct.pack("<I", ALT_VOICE)
    assert raw[b"AIDT"] == _aidt_bytes(
        aggression=1,
        confidence=3,
        energy_level=75,
        responsibility=3,
        mood=3,
        assistance=1,
        aggro_radius_behavior=1,
        warn=100,
        warn_attack=200,
        attack=300,
    )
    assert raw[b"ACBS"] == _acbs_bytes(
        flags=0x2B1,
        magicka_offset=15,
        stamina_offset=-10,
        level=5,
        calc_min_level=4,
        calc_max_level=20,
        speed_multiplier=110,
        disposition_base=40,
        template_flags=7,
        health_offset=-5,
        bleedout_override=10,
    )

    snapshot = _snapshot(target, 0x01000800)
    assert _field_value(snapshot, "NPC_/8:Race") == ALT_RACE
    assert _field_value(snapshot, "NPC_/28:Class") == ALT_CLASS
    assert _field_value(snapshot, "NPC_/43:Default outfit") == ALT_OUTFIT
    assert _field_value(snapshot, "NPC_/6:Voice") == ALT_VOICE
    assert (
        _field_value(snapshot, "NPC_/24:AI Data/payload/0:Aggression")
        == 1
    )
    assert (
        _field_value(snapshot, "NPC_/24:AI Data/payload/2:Energy Level")
        == 75
    )
    assert (
        _field_value(snapshot, "NPC_/3:Configuration/payload/5:Calc max level")
        == 20
    )
    assert target.read_bytes() != before


def test_edit_factions_inventory_spells_perks_packages_and_keywords(
    home: Path, workspace: Path, target: Path
) -> None:
    result = editing.create_npc(
        "NpcFixture.esp",
        template="TemplateNpc",
        editor_id="GroupNpc",
        factions=[
            {"faction": "AltFaction", "rank": 2},
            "TestFaction",
        ],
        inventory=[
            {"item": "TestSword", "count": 2},
            {"item": "AltItem", "count": 5},
        ],
        spells=["AltSpell", "TestSpell"],
        perks=[
            {"perk": "AltPerk", "rank": 3},
            "TestPerk",
        ],
        packages=["AltPackage", "TestPackage"],
        keywords=["AltKeyword", "TestKeyword"],
        apply=True,
    )
    assert result["status"] == "applied"
    assert result["formId"] == "0x01000800"
    assert result["counts"] == {
        "factions": 2,
        "inventory": 2,
        "spells": 2,
        "perks": 2,
        "packages": 2,
        "keywords": 2,
    }
    assert [item["formId"] for item in result["factions"]] == [
        "0x01000914",
        "0x01000902",
    ]
    assert [item["rank"] for item in result["factions"]] == [2, 0]
    assert [item["count"] for item in result["inventory"]] == [2, 5]
    assert [item["rank"] for item in result["perks"]] == [3, 1]
    assert result["verification"]["groupsVerified"] is True
    assert result["verification"]["countsVerified"] is True

    raw = dict(_raw_subrecords(target, 0x01000800))
    assert raw[b"COCT"] == struct.pack("<I", 2)
    assert raw[b"KSIZ"] == struct.pack("<I", 2)
    assert raw[b"KWDA"] == struct.pack("<II", ALT_KEYWORD, TEST_KEYWORD)

    subrecords = _raw_subrecords(target, 0x01000800)
    signatures = [signature for signature, _payload in subrecords]
    assert signatures.count(b"SNAM") == 2
    assert signatures.count(b"CNTO") == 2
    assert signatures.count(b"SPLO") == 2
    assert signatures.count(b"PRKR") == 2
    assert signatures.count(b"PKID") == 2
    assert signatures.count(b"KWDA") == 1
    assert signatures.count(b"COED") == 0
    assert [payload for sig, payload in subrecords if sig == b"SNAM"] == [
        struct.pack("<IB3x", ALT_FACTION, 2),
        struct.pack("<IB3x", TEST_FACTION, 0),
    ]
    assert [payload for sig, payload in subrecords if sig == b"CNTO"] == [
        struct.pack("<Ii", TEST_SWORD, 2),
        struct.pack("<Ii", ALT_ITEM, 5),
    ]
    assert [payload for sig, payload in subrecords if sig == b"SPLO"] == [
        struct.pack("<I", ALT_SPELL),
        struct.pack("<I", TEST_SPELL),
    ]
    assert [payload for sig, payload in subrecords if sig == b"PRKR"] == [
        struct.pack("<IB3x", ALT_PERK, 3),
        struct.pack("<IB3x", TEST_PERK, 1),
    ]
    assert [payload for sig, payload in subrecords if sig == b"PKID"] == [
        struct.pack("<I", ALT_PACKAGE),
        struct.pack("<I", TEST_PACKAGE),
    ]
    assert [payload for sig, payload in subrecords if sig == b"KWDA"] == [
        struct.pack("<II", ALT_KEYWORD, TEST_KEYWORD)
    ]

    snapshot = _snapshot(target, 0x01000800)
    assert _field_value(snapshot, "NPC_/22:Count") == 2


def test_empty_lists_clear_template_groups(
    home: Path, workspace: Path, target: Path
) -> None:
    result = editing.create_npc(
        "NpcFixture.esp",
        template="TemplateNpc",
        editor_id="ClearedNpc",
        factions=[],
        inventory=[],
        spells=[],
        perks=[],
        packages=[],
        keywords=[],
        apply=True,
    )
    assert result["status"] == "applied"
    signatures = [sig for sig, _ in _raw_subrecords(target, 0x01000800)]
    for signature in (
        b"SNAM",
        b"CNTO",
        b"SPLO",
        b"PRKR",
        b"PKID",
        b"KSIZ",
        b"KWDA",
    ):
        assert signature not in signatures
    raw = dict(_raw_subrecords(target, 0x01000800))
    assert raw[b"COCT"] == struct.pack("<I", 0)


def test_optional_placement_creates_achr_in_cell_group(
    home: Path, workspace: Path, target: Path
) -> None:
    cell_plan = editing.create_cell(
        "NpcFixture.esp",
        name="Test Cell",
        editor_id="TestCell",
        apply=True,
    )
    assert cell_plan["status"] == "applied"
    assert cell_plan["formId"] == "0x01000800"
    before = target.read_bytes()

    plan = editing.create_npc(
        "NpcFixture.esp",
        template="TemplateNpc",
        editor_id="PlacedNpc",
        name="Placed Npc",
        cell="TestCell",
        position=[10.0, 20.5, -30.25],
        rotation=[0.0, 0.0, 0.5],
        scale=1.25,
        persistent=True,
        placement_editor_id="PlacedNpcRef",
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "npc_create"
    assert plan["formId"] == "0x01000801"
    assert plan["symbol"] == "$npc"
    assert plan["placement"]["formId"] == "0x01000802"
    assert plan["placement"]["rawFormId"] == 0x01000802
    assert plan["placement"]["signature"] == "ACHR"
    assert plan["placement"]["base"]["formId"] == "0x01000801"
    assert plan["placement"]["cell"]["formId"] == "0x01000800"
    assert plan["placement"]["cell"]["editorId"] == "TestCell"
    assert plan["placement"]["persistent"] is True
    assert plan["placement"]["referenceGroup"]["groupType"] == 8
    assert plan["referencePlace"]["signature"] == "ACHR"
    assert plan["reference"]["signature"] == "ACHR"
    verification = plan["verification"]
    assert verification["placementVerified"] is True
    assert verification["placementRecordFound"] is True
    assert verification["groupPlacementVerified"] is True
    assert verification["groupHierarchyVerified"] is True
    assert verification["placement"]["baseVerified"] is True
    assert "Placed ACHR" in plan["preview"]["summary"]
    assert target.read_bytes() == before
    symbols = {entry["symbol"] for entry in plan["symbolicReferences"]}
    assert "$npc" in symbols

    applied = editing.apply_plan(plan["planId"], home=home)
    assert applied["status"] == "applied"
    assert applied["backupId"]

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    cell_record, cell_ancestors, cell_parent, cell_index = _find_record_path(
        parsed, 0x01000800, b"CELL"
    )
    assert cell_record.signature == b"CELL"
    children = next(
        child
        for child in cell_parent[cell_index + 1 :]
        if isinstance(child, RawGroup) and child.group_type == 6
    )
    persistent_group = _child_group(children, 0x01000800, 8)
    assert [
        child.form_id
        for child in persistent_group.children
        if isinstance(child, RawRecord)
    ] == [0x01000802]
    _achr_record, achr_ancestors, _parent, _index = _find_record_path(
        parsed, 0x01000802, b"ACHR"
    )
    assert [(group.group_type, group.label) for group in achr_ancestors] == [
        (group.group_type, group.label) for group in cell_ancestors
    ] + [
        (6, struct.pack("<I", 0x01000800)),
        (8, struct.pack("<I", 0x01000800)),
    ]
    raw = dict(_raw_subrecords(target, 0x01000802))
    assert raw[b"EDID"] == b"PlacedNpcRef\x00"
    assert raw[b"NAME"] == struct.pack("<I", 0x01000801)
    assert raw[b"DATA"] == struct.pack("<6f", 10.0, 20.5, -30.25, 0.0, 0.0, 0.5)
    assert raw[b"XSCL"] == struct.pack("<f", 1.25)

    snapshot = _snapshot(target, 0x01000802)
    assert _field_value(snapshot, "ACHR/0:Editor ID/payload") == "PlacedNpcRef"
    assert _field_value(snapshot, "ACHR/2:Base/payload") == 0x01000801
    assert _field_value(snapshot, "ACHR/27:Scale/payload") == pytest.approx(1.25)


def test_optional_placement_dict_coordinates_and_temporary_group(
    home: Path, workspace: Path, target: Path
) -> None:
    editing.create_cell(
        "NpcFixture.esp",
        name="Temp Cell",
        editor_id="TempCell",
        apply=True,
    )
    result = editing.create_npc(
        "NpcFixture.esp",
        template="TemplateNpc",
        editor_id="TempNpc",
        placement={
            "cell": "TempCell",
            "coordinates": [4.0, 5.0, 6.0],
            "rotation": [0.0, 0.0, 1.0],
            "scale": 0.75,
            "persistent": False,
        },
        apply=True,
    )
    assert result["status"] == "applied"
    assert result["formId"] == "0x01000801"
    assert result["placement"]["formId"] == "0x01000802"
    assert result["placement"]["persistent"] is False
    assert result["placement"]["referenceGroup"]["groupType"] == 9
    assert result["placement"]["cell"]["interior"] is True
    assert result["verification"]["placementVerified"] is True
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    _cell_record, _cell_ancestors, cell_parent, cell_index = _find_record_path(
        parsed, 0x01000800, b"CELL"
    )
    children = next(
        child
        for child in cell_parent[cell_index + 1 :]
        if isinstance(child, RawGroup) and child.group_type == 6
    )
    temporary_group = _child_group(children, 0x01000800, 9)
    assert [
        child.form_id
        for child in temporary_group.children
        if isinstance(child, RawRecord)
    ] == [0x01000802]
    raw = dict(_raw_subrecords(target, 0x01000802))
    assert raw[b"DATA"] == struct.pack("<6f", 4.0, 5.0, 6.0, 0.0, 0.0, 1.0)
    assert raw[b"XSCL"] == struct.pack("<f", 0.75)


def test_symbolic_references_for_new_faction_item_and_cell(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    faction = editing.create_record(
        "NpcFixture.esp",
        signature="FACT",
        editor_id="PlanFaction",
        subrecords=[],
        symbol="$faction",
    )
    plan_id = faction["planId"]
    assert faction["formId"] == "0x01000800"
    item = editing.create_record(
        "NpcFixture.esp",
        signature="MISC",
        editor_id="PlanItem",
        subrecords=[],
        symbol="$item",
        plan_id=plan_id,
    )
    assert item["formId"] == "0x01000801"
    cell = editing.create_cell(
        "NpcFixture.esp",
        name="Plan Cell",
        editor_id="PlanCell",
        interior=True,
        symbol="$cell",
        plan_id=plan_id,
    )
    assert cell["formId"] == "0x01000802"

    npc = editing.create_npc(
        "NpcFixture.esp",
        template="TemplateNpc",
        editor_id="SymbolNpc",
        factions=["$faction"],
        inventory=[{"item": "$item", "count": 3}],
        cell="$cell",
        coordinates=[1.0, 2.0, 3.0],
        persistent=False,
        symbol="$hero",
        plan_id=plan_id,
    )
    assert npc["ok"] is True
    assert npc["status"] == "pending"
    assert npc["formId"] == "0x01000803"
    assert npc["symbol"] == "$hero"
    assert npc["factions"][0]["source"] == "symbol"
    assert npc["factions"][0]["symbol"] == "$faction"
    assert npc["factions"][0]["formId"] == "0x01000800"
    assert npc["inventory"][0]["source"] == "symbol"
    assert npc["inventory"][0]["formId"] == "0x01000801"
    assert npc["placement"]["formId"] == "0x01000804"
    assert npc["placement"]["base"]["formId"] == "0x01000803"
    assert npc["placement"]["cell"]["source"] == "symbol"
    assert npc["placement"]["cell"]["formId"] == "0x01000802"
    symbols = {entry["symbol"] for entry in npc["symbolicReferences"]}
    assert {"$faction", "$item", "$cell", "$hero"}.issubset(symbols)
    assert target.read_bytes() == before

    applied = editing.apply_plan(plan_id, home=home)
    assert applied["status"] == "applied"
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    raw = dict(_raw_subrecords(target, 0x01000803))
    assert raw[b"SNAM"] == struct.pack("<IB3x", 0x01000800, 0)
    assert raw[b"COCT"] == struct.pack("<I", 1)
    assert raw[b"CNTO"] == struct.pack("<Ii", 0x01000801, 3)
    _cell_record, cell_ancestors, cell_parent, cell_index = _find_record_path(
        parsed, 0x01000802, b"CELL"
    )
    children = next(
        child
        for child in cell_parent[cell_index + 1 :]
        if isinstance(child, RawGroup) and child.group_type == 6
    )
    temporary_group = _child_group(children, 0x01000802, 9)
    assert [
        child.form_id
        for child in temporary_group.children
        if isinstance(child, RawRecord)
    ] == [0x01000804]
    achr_raw = dict(_raw_subrecords(target, 0x01000804))
    assert achr_raw[b"NAME"] == struct.pack("<I", 0x01000803)


def test_invalid_references_and_placement_fail_before_writing(
    home: Path, workspace: Path, target: Path
) -> None:
    editing.create_cell(
        "NpcFixture.esp",
        name="Valid Cell",
        editor_id="ValidCell",
        apply=True,
    )
    before = target.read_bytes()
    before_plan_count = len(editing.list_plans())
    before_backup_count = len(editing.list_backups())
    base_kwargs: dict[str, Any] = {
        "template": "TemplateNpc",
        "editor_id": "BadNpc",
    }
    cases: list[tuple[dict[str, Any], str]] = [
        ({**base_kwargs, "template": None}, "missing_template"),
        ({**base_kwargs, "template": "MissingTemplate"}, "template_not_found"),
        ({**base_kwargs, "template": "TestRace"}, "invalid_template_signature"),
        ({**base_kwargs, "race": "MissingRace"}, "reference_not_found"),
        ({**base_kwargs, "race": "TestFaction"}, "invalid_reference_type"),
        ({**base_kwargs, "class_id": "MissingClass"}, "reference_not_found"),
        ({**base_kwargs, "class_id": "TestRace"}, "invalid_reference_type"),
        ({**base_kwargs, "outfit": "TestRace"}, "invalid_reference_type"),
        ({**base_kwargs, "voice": "TestRace"}, "invalid_reference_type"),
        ({**base_kwargs, "factions": ["MissingFaction"]}, "reference_not_found"),
        ({**base_kwargs, "factions": ["TestRace"]}, "invalid_reference_type"),
        (
            {**base_kwargs, "factions": [{"faction": "TestFaction", "rank": 999}]},
            "invalid_faction_rank",
        ),
        (
            {**base_kwargs, "inventory": [{"item": "TestRace", "count": 1}]},
            "invalid_reference_type",
        ),
        (
            {**base_kwargs, "inventory": [{"item": "TestSword", "count": -1}]},
            "invalid_inventory_count",
        ),
        ({**base_kwargs, "spells": ["TestRace"]}, "invalid_reference_type"),
        (
            {**base_kwargs, "perks": [{"perk": "TestRace", "rank": 1}]},
            "invalid_reference_type",
        ),
        ({**base_kwargs, "packages": ["TestRace"]}, "invalid_reference_type"),
        ({**base_kwargs, "keywords": ["TestRace"]}, "invalid_reference_type"),
        ({**base_kwargs, "ai_data": {"aggression": 99}}, "invalid_ai_data"),
        ({**base_kwargs, "ai_data": {"bogus": 1}}, "invalid_ai_data"),
        (
            {**base_kwargs, "configuration": {"level": "bad"}},
            "invalid_configuration",
        ),
        ({**base_kwargs, "name": ""}, "invalid_npc_name"),
        (
            {**base_kwargs, "cell": "MissingCell", "position": [0.0, 0.0, 0.0]},
            "reference_not_found",
        ),
        (
            {**base_kwargs, "cell": "TestRace", "position": [0.0, 0.0, 0.0]},
            "invalid_reference_type",
        ),
        ({**base_kwargs, "cell": "ValidCell"}, "invalid_transform"),
        (
            {
                **base_kwargs,
                "cell": "ValidCell",
                "position": [float("nan"), 0.0, 0.0],
            },
            "invalid_transform",
        ),
        (
            {
                **base_kwargs,
                "cell": "ValidCell",
                "position": [0.0, 0.0, 0.0],
                "scale": 0.0,
            },
            "invalid_transform",
        ),
        (
            {
                **base_kwargs,
                "cell": "ValidCell",
                "position": [0.0, 0.0, 0.0],
                "persistent": "yes",
            },
            "invalid_persistent",
        ),
        ({**base_kwargs, "apply": "yes"}, "invalid_apply"),
        ({**base_kwargs, "force": "yes"}, "invalid_force"),
    ]
    for kwargs, code in cases:
        with pytest.raises(EditingError) as exc_info:
            editing.create_npc("NpcFixture.esp", **kwargs)
        assert exc_info.value.code == code, kwargs
        assert target.read_bytes() == before
    assert len(editing.list_plans()) == before_plan_count
    assert len(editing.list_backups()) == before_backup_count


def test_automatic_master_addition_and_esl_rules(
    home: Path, workspace: Path
) -> None:
    templates = workspace / "NpcTemplates.esp"
    template_subrecords = [
        (b"EDID", b"ExternalTemplate\x00"),
        (b"OBND", b"\x00" * 12),
        (b"ACBS", _acbs_bytes()),
        (b"RNAM", struct.pack("<I", 0x00000900)),
        (b"AIDT", _aidt_bytes()),
        (b"CNAM", struct.pack("<I", 0x00000901)),
        (b"DATA", b""),
        (b"DNAM", b"\x00" * 52),
        (b"NAM5", struct.pack("<H", 0)),
        (b"NAM6", struct.pack("<f", 1.0)),
        (b"NAM7", struct.pack("<f", 1.0)),
        (b"NAM8", struct.pack("<I", 0)),
        (b"QNAM", b"\x00" * 12),
    ]
    templates.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"NPC_",
                    [
                        _record(
                            b"NPC_",
                            0x01000920,
                            b"".join(
                                _sub(signature, payload)
                                for signature, payload in template_subrecords
                            ),
                        )
                    ],
                )
            ],
        )
    )
    target = workspace / "MasterNpc.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))

    def lookup(query: Any) -> Any:
        if str(query).startswith("ExternalRace"):
            return {
                "match": "editorid",
                "origin": "Other.esm",
                "object_id": 0x123,
                "record": {
                    "origin": "Other.esm",
                    "object_id": 0x123,
                    "signature": "RACE",
                    "editor_id": "ExternalRace",
                },
            }
        raise RuntimeError("not found")

    plan = editing.create_npc(
        "MasterNpc.esp",
        template="ExternalTemplate",
        template_plugin="NpcTemplates.esp",
        editor_id="MasterNpc",
        race="ExternalRace",
        lookup_record=lookup,
        resolve_form_id=lookup,
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["addedMasters"] == ["Other.esm"]
    assert plan["mastersBefore"] == ["Skyrim.esm"]
    assert plan["mastersAfter"] == ["Skyrim.esm", "Other.esm"]
    assert plan["formId"] == "0x02000800"
    assert plan["race"]["origin"] == "Other.esm"
    assert plan["race"]["formId"] == "0x01000123"
    assert plan["verification"]["fieldsVerified"] is True

    applied = editing.apply_plan(plan["planId"], home=home)
    assert applied["status"] == "applied"
    raw = dict(_raw_subrecords(target, 0x02000800))
    assert raw[b"RNAM"] == struct.pack("<I", 0x01000123)

    light_target = workspace / "LightNpc.esp"
    light_target.write_bytes(
        _plugin_bytes(["Skyrim.esm"], _fixture_groups(), flags=0x200)
    )
    light_plan = editing.create_npc(
        "LightNpc.esp",
        template="TemplateNpc",
        editor_id="LightNpc",
    )
    assert light_plan["ok"] is True
    assert light_plan["formId"] == "0x01000800"
    with pytest.raises(EditingError) as exc_info:
        editing.create_npc(
            "LightNpc.esp",
            template="TemplateNpc",
            editor_id="OutsideLightNpc",
            form_id="0x01001000",
        )
    assert exc_info.value.code == "light_form_id_out_of_range"


def test_template_from_master_plugin_without_self_master_slot(
    home: Path, workspace: Path
) -> None:
    master_subrecords = [
        (b"EDID", b"TemplateNpc\x00"),
        (b"OBND", b"\x00" * 12),
        (b"ACBS", _acbs_bytes()),
        (b"RNAM", struct.pack("<I", 0x00000900)),
        (b"AIDT", _aidt_bytes()),
        (b"CNAM", struct.pack("<I", 0x00000901)),
        (b"DATA", b""),
        (b"DNAM", b"\x00" * 52),
        (b"NAM5", struct.pack("<H", 0)),
        (b"NAM6", struct.pack("<f", 1.0)),
        (b"NAM7", struct.pack("<f", 1.0)),
        (b"NAM8", struct.pack("<I", 0)),
        (b"QNAM", b"\x00" * 12),
    ]
    master = workspace / "Skyrim.esm"
    master.write_bytes(
        _plugin_bytes(
            [],
            [
                _group(
                    b"NPC_",
                    [
                        _record(
                            b"NPC_",
                            0x00000920,
                            b"".join(
                                _sub(signature, payload)
                                for signature, payload in master_subrecords
                            ),
                        )
                    ],
                )
            ],
        )
    )
    target = workspace / "MasterTemplateTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    plan = editing.create_npc(
        "MasterTemplateTarget.esp",
        template={"plugin": "Skyrim.esm", "editorId": "TemplateNpc"},
        editor_id="FromMasterTemplate",
        apply=True,
    )
    assert plan["status"] == "applied"
    assert plan["formId"] == "0x01000800"
    assert plan["template"]["sourcePlugin"] == "Skyrim.esm"
    raw = dict(_raw_subrecords(target, 0x01000800))
    assert raw[b"RNAM"] == struct.pack("<I", 0x00000900)
    assert raw[b"CNAM"] == struct.pack("<I", 0x00000901)


def test_mcp_npc_create_tool_registration_preview_and_apply(
    home: Path, workspace: Path, target: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import cell_create, npc_create

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_npc_create" in tools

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
    cell_create.register(fake, call, object(), object())
    npc_create.register(fake, call, object(), object())

    cell = fake.tools["skyrim_cell_create"](
        None,
        "NpcFixture.esp",
        name="MCP Cell",
        editor_id="McpCell",
        apply=True,
    )
    assert cell["status"] == "applied"
    before = target.read_bytes()

    preview = fake.tools["skyrim_npc_create"](
        None,
        "NpcFixture.esp",
        template="TemplateNpc",
        editor_id="McpNpc",
        name="MCP Npc",
        class_id="AltClass",
        factions=[{"faction": "AltFaction", "rank": 1}],
        inventory=[{"item": "TestSword", "count": 4}],
        ai_data={"aggression": 1, "energy_level": 60},
        cell="McpCell",
        coordinates={"x": 1.0, "y": 2.0, "z": 3.0},
        persistent=True,
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "npc_create"
    assert preview["formId"] == "0x01000801"
    assert preview["placement"]["formId"] == "0x01000802"
    assert preview["verification"]["placementVerified"] is True
    assert target.read_bytes() == before

    refused = fake.tools["skyrim_npc_create"](
        None,
        "NpcFixture.esp",
        template="TemplateNpc",
        editor_id="BadMcpNpc",
        race="TestFaction",
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "invalid_reference_type"
    assert target.read_bytes() == before

    applied = fake.tools["skyrim_npc_create"](
        None,
        "NpcFixture.esp",
        template="TemplateNpc",
        editor_id="McpAppliedNpc",
        race="AltRace",
        apply=True,
    )
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert applied["signature"] == "NPC_"
    assert applied["formId"] == "0x01000801"
    assert applied["backupId"]
    assert target.read_bytes() != before
    raw = dict(_raw_subrecords(target, 0x01000801))
    assert raw[b"RNAM"] == struct.pack("<I", ALT_RACE)
