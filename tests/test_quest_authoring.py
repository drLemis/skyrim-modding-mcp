"""Tests for quest authoring: QUST records, stages, objectives, aliases, VMAD."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from typing import Any

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import EditingError
from skyrim_modding_mcp.vmad import parse_vmad

TEST_QUEST = 0x01000800
TEST_NPC = 0x01000802
TEST_REF = 0x01000803
TEST_TOPIC = 0x01000804
TEST_GLOBAL = 0x01000805
TEST_KEYWORD = 0x01000806
TEST_REF_TYPE = 0x01000807
TEST_LOCATION = 0x01000808
TEST_SCENE = 0x01000809
TEST_MESSAGE = 0x0100080A
TEST_FORM_LIST = 0x0100080B
TEST_REF2 = 0x0100080C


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


def _simple(signature: bytes, form_id: int, editor_id: str) -> bytes:
    return _record(
        signature,
        form_id,
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00"),
    )


def _group(label: bytes, children: list[bytes], *, group_type: int = 0) -> bytes:
    blob = b"".join(children)
    return (
        b"GRUP"
        + struct.pack("<I", 24 + len(blob))
        + label
        + struct.pack("<I", group_type)
        + b"\x00" * 8
        + blob
    )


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
    subrecords += _sub(b"SNAM", b"Synthetic quest plugin\x00")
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


def _quest_payload(
    editor_id: str,
    *,
    flags: int = 17,
    priority: int = 5,
    quest_type: int = 0,
    extra: bytes = b"",
) -> bytes:
    return (
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
        + _sub(
            b"DNAM",
            struct.pack("<HBB4sI", flags, priority, 0, b"\x00" * 4, quest_type),
        )
        + extra
    )


def _fixture_groups() -> list[bytes]:
    return [
        _group(
            b"QUST",
            [_record(b"QUST", TEST_QUEST, _quest_payload("TestQuest"))],
        ),
        _group(b"NPC_", [_simple(b"NPC_", TEST_NPC, "TestNpc")]),
        _group(
            b"REFR",
            [
                _simple(b"REFR", TEST_REF, "TestRef"),
                _simple(b"REFR", TEST_REF2, "TestRef2"),
            ],
        ),
        _group(b"DIAL", [_simple(b"DIAL", TEST_TOPIC, "TestTopic")]),
        _group(b"GLOB", [_simple(b"GLOB", TEST_GLOBAL, "TestGlobal")]),
        _group(b"KYWD", [_simple(b"KYWD", TEST_KEYWORD, "TestKeyword")]),
        _group(b"LCRT", [_simple(b"LCRT", TEST_REF_TYPE, "TestRefType")]),
        _group(b"LCTN", [_simple(b"LCTN", TEST_LOCATION, "TestLocation")]),
        _group(b"SCEN", [_simple(b"SCEN", TEST_SCENE, "TestScene")]),
        _group(b"MESG", [_simple(b"MESG", TEST_MESSAGE, "TestMessage")]),
        _group(b"FLST", [_simple(b"FLST", TEST_FORM_LIST, "TestFormList")]),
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
            for index in range(int(record.subrecord_count()))
        ]


def _raw_map(path: Path, form_id: int) -> dict[bytes, list[bytes]]:
    out: dict[bytes, list[bytes]] = {}
    for signature, payload in _raw_subrecords(path, form_id):
        out.setdefault(signature, []).append(payload)
    return out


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
    path = workspace / "QuestFixture.esp"
    path.write_bytes(_plugin_bytes(["Skyrim.esm"], _fixture_groups()))
    return path


def test_quest_create_preview_apply_and_reopen(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    plan = editing.create_quest(
        "QuestFixture.esp",
        editor_id="NewQuest",
        name="New Quest",
        flags=["Start Game Enabled", "Run Once"],
        priority=60,
        quest_type="Main Quest",
        form_version=2,
        event="SCPT",
        filter="Faction\\Test\\",
        text_display_globals=["TestGlobal"],
        conditions=[
            {
                "operator": "==",
                "comparisonValue": 1.0,
                "function": 0x4A,
                "parameter1": 0,
            }
        ],
        dialogue_conditions=[
            {
                "operator": "==",
                "comparisonValue": 1.0,
                "function": 0x48,
                "parameter1": 7,
            }
        ],
        stages=[
            {
                "stage": 20,
                "flags": ["Start Up Stage"],
                "log_entries": [
                    {
                        "text": "Stage twenty done.",
                        "complete_quest": True,
                        "next_quest": "TestQuest",
                        "conditions": [
                            {
                                "operator": "==",
                                "comparisonValue": 1.0,
                                "function": 0x48,
                                "parameter1": 7,
                            }
                        ],
                    },
                    {
                        "text": "Second log entry.",
                        "fail_quest": True,
                    },
                ],
            },
            {
                "stage": 10,
                "flags": 0,
                "log_entries": [],
            },
            {
                "stage": 30,
                "flags": ["Shut Down Stage"],
                "log_entries": [{"text": "Shutdown.", "flags": ["Fail Quest"]}],
            },
        ],
        objectives=[
            {
                "objective": 20,
                "display_text": "Second objective",
                "or_with_previous": True,
                "targets": [
                    {
                        "alias": 1,
                        "flags": ["Compass Marker Ignores Locks"],
                        "conditions": [
                            {
                                "operator": "==",
                                "comparisonValue": 1.0,
                                "function": 0x48,
                                "parameter1": 7,
                            }
                        ],
                    }
                ],
            },
            {
                "objective": 10,
                "display_text": "First objective",
                "targets": [],
            },
        ],
        aliases=[
            {
                "alias": 1,
                "name": "Hero",
                "flags": ["Stores Text", "Optional"],
                "forced_reference": "TestRef",
                "conditions": [
                    {
                        "operator": "==",
                        "comparisonValue": 1.0,
                        "function": 0x48,
                        "parameter1": 7,
                    }
                ],
                "scripts": [
                    {
                        "name": "AliasScript",
                        "properties": [
                            {"name": "Count", "type": "Int", "value": 1}
                        ],
                    }
                ],
            }
        ],
        scripts=[
            {
                "name": "QuestScript",
                "properties": [
                    {"name": "Count", "type": "Int", "value": 3},
                    {"name": "TopicProp", "type": "Object", "value": "TestTopic"},
                ],
            }
        ],
        fragments=[
            {
                "stage": 20,
                "log_entry": 0,
                "scriptName": "QF_NewQuest",
                "fragmentName": "Fragment_0",
            }
        ],
        fragment_file="QF_NewQuest",
        symbol="$newquest",
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "quest_create"
    assert plan["signature"] == "QUST"
    assert plan["formId"] == "0x01000801"
    assert plan["editorId"] == "NewQuest"
    assert plan["symbol"] == "$newquest"
    assert plan["quest"]["flags"] == 0x101
    assert plan["quest"]["priority"] == 60
    assert plan["quest"]["questType"] == 1
    assert plan["quest"]["formVersion"] == 2
    assert plan["quest"]["event"] == "SCPT"
    assert plan["quest"]["filter"] == "Faction\\Test\\"
    assert plan["quest"]["nextAliasId"] == 2
    assert [stage["stage"] for stage in plan["stages"]] == [20, 10, 30]
    assert [log["index"] for log in plan["stages"][0]["logEntries"]] == [0, 1]
    assert plan["stages"][0]["logEntries"][0]["completeQuest"] is True
    assert plan["stages"][0]["logEntries"][0]["nextQuest"]["formId"] == "0x01000800"
    assert plan["stages"][0]["logEntries"][1]["failQuest"] is True
    assert [objective["objective"] for objective in plan["objectives"]] == [20, 10]
    assert plan["objectives"][0]["orWithPrevious"] is True
    assert plan["objectives"][0]["targets"][0]["alias"] == 1
    assert plan["aliases"][0]["alias"] == 1
    assert plan["aliases"][0]["forcedReference"]["formId"] == "0x01000803"
    assert plan["aliases"][0]["vmad"]["scripts"][0]["name"] == "AliasScript"
    assert plan["nextQuests"][0]["nextQuest"]["formId"] == "0x01000800"
    assert plan["verification"]["verified"] is True
    assert plan["verification"]["bethkitDecoded"] is True
    assert plan["verification"]["quest"]["stageCount"] == 3
    assert plan["verification"]["vmad"]["scripts"][0]["name"] == "QuestScript"
    symbols = {entry["symbol"] for entry in plan["symbolicReferences"]}
    assert "$newquest" in symbols
    assert target.read_bytes() == before

    applied = editing.apply_plan(plan["planId"], home=home)
    assert applied["status"] == "applied"
    assert applied["backupId"]
    assert target.read_bytes() != before

    raw = _raw_subrecords(target, 0x01000801)
    signatures = [signature for signature, _payload in raw]
    assert signatures[:8] == [
        b"EDID",
        b"VMAD",
        b"FULL",
        b"DNAM",
        b"ENAM",
        b"QTGL",
        b"FLTR",
        b"CTDA",
    ]
    assert b"NEXT" in signatures
    raw_map = _raw_map(target, 0x01000801)
    assert raw_map[b"EDID"] == [b"NewQuest\x00"]
    assert raw_map[b"FULL"] == [b"New Quest\x00"]
    assert raw_map[b"ENAM"] == [b"SCPT"]
    assert raw_map[b"QTGL"] == [struct.pack("<I", TEST_GLOBAL)]
    assert raw_map[b"FLTR"] == [b"Faction\\Test\\\x00"]
    assert raw_map[b"NEXT"] == [b""]
    flags, priority, form_version, _unknown, quest_type = struct.unpack(
        "<HBB4sI", raw_map[b"DNAM"][0]
    )
    assert (flags, priority, form_version, quest_type) == (0x101, 60, 2, 1)
    assert raw_map[b"ANAM"] == [struct.pack("<I", 2)]
    # Stages preserve the requested order and log-entry order.
    indx_values = [
        struct.unpack("<HBB", payload)
        for payload in raw_map[b"INDX"]
    ]
    assert [item[0] for item in indx_values] == [20, 10, 30]
    assert indx_values[0][1] == 2
    assert raw_map[b"QSDT"] == [b"\x01", b"\x02", b"\x02"]
    assert raw_map[b"CNAM"] == [
        b"Stage twenty done.\x00",
        b"Second log entry.\x00",
        b"Shutdown.\x00",
    ]
    assert raw_map[b"NAM0"] == [struct.pack("<I", TEST_QUEST)]
    # Objectives preserve order and target conditions.
    assert raw_map[b"QOBJ"] == [
        struct.pack("<H", 20),
        struct.pack("<H", 10),
    ]
    assert raw_map[b"NNAM"] == [
        b"Second objective\x00",
        b"First objective\x00",
    ]
    assert raw_map[b"FNAM"][0] == struct.pack("<I", 1)
    assert raw_map[b"QSTA"] == [struct.pack("<iB3s", 1, 1, b"\x00\x00\x00")]
    # Alias subrecords and VMAD script/fragment decoding.
    assert raw_map[b"ALST"] == [struct.pack("<I", 1)]
    assert raw_map[b"ALID"] == [b"Hero\x00"]
    assert raw_map[b"ALFR"] == [struct.pack("<I", TEST_REF)]
    vmad = parse_vmad(raw_map[b"VMAD"][0], record_type="QUST")
    assert vmad["scripts"][0]["name"] == "QuestScript"
    assert [prop["name"] for prop in vmad["scripts"][0]["properties"]] == [
        "Count",
        "TopicProp",
    ]
    assert vmad["scripts"][0]["properties"][1]["value"]["rawFormId"] == TEST_TOPIC
    assert vmad["fragments"]["fileName"] == "QF_NewQuest"
    assert vmad["fragments"]["fragments"][0]["stage"] == 20
    assert vmad["fragments"]["fragments"][0]["logEntry"] == 0
    assert vmad["fragments"]["aliases"][0]["object"]["alias"] == 1
    assert vmad["fragments"]["aliases"][0]["object"]["rawFormId"] == 0x01000801
    assert vmad["fragments"]["aliases"][0]["scripts"][0]["name"] == "AliasScript"

    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(0x01000801)
        assert record is not None and bytes(record.signature) == b"QUST"


def test_quest_edit_preserves_order_updates_entries_aliases_and_vmad(
    home: Path, workspace: Path, target: Path
) -> None:
    seed = editing.create_quest(
        "QuestFixture.esp",
        editor_id="EditFixture",
        name="Edit Fixture",
        priority=10,
        stages=[
            {
                "stage": 10,
                "flags": ["Start Up Stage"],
                "log_entries": [
                    {
                        "text": "Old stage ten.",
                        "conditions": [
                            {
                                "operator": "==",
                                "comparisonValue": 1.0,
                                "function": 0x48,
                                "parameter1": 7,
                            }
                        ],
                    }
                ],
            },
            {
                "stage": 20,
                "flags": 0,
                "log_entries": [{"text": "Old stage twenty."}],
            },
        ],
        objectives=[
            {"objective": 10, "display_text": "Old objective ten", "targets": []},
            {
                "objective": 20,
                "display_text": "Old objective twenty",
                "targets": [{"alias": 1}],
            },
        ],
        aliases=[
            {
                "alias": 1,
                "name": "Hero",
                "flags": ["Stores Text"],
                "scripts": [{"name": "ExistingAliasScript"}],
            },
            {"alias": 3, "name": "RemovedAlias"},
        ],
        scripts=[{"name": "ExistingQuestScript"}],
        fragments=[
            {
                "stage": 10,
                "logEntry": 0,
                "scriptName": "QF_EditFixture",
                "fragmentName": "Fragment_0",
            }
        ],
        fragment_file="QF_EditFixture",
        apply=True,
    )
    assert seed["status"] == "applied"
    before = target.read_bytes()
    plan = editing.edit_quest(
        "QuestFixture.esp",
        "EditFixture",
        name="Edited Quest",
        flags=["Run Once"],
        priority=42,
        quest_type="Side Quest",
        conditions=[
            {
                "operator": ">=",
                "comparisonValue": 2.0,
                "function": 0x48,
                "parameter1": 7,
            }
        ],
        stages=[
            {
                "stage": 20,
                "flags": ["Shut Down Stage"],
                "log_entries": [
                    {
                        "text": "Updated stage twenty.",
                        "complete_quest": True,
                        "next_quest": "TestQuest",
                        "conditions": [
                            {
                                "operator": "==",
                                "comparisonValue": 1.0,
                                "function": 0x48,
                                "parameter1": 7,
                            }
                        ],
                    }
                ],
            },
            {
                "stage": 15,
                "flags": 0,
                "log_entries": [{"text": "Inserted stage fifteen."}],
            },
        ],
        objectives=[
            {
                "objective": 20,
                "display_text": "Updated objective twenty",
                "targets": [
                    {
                        "alias": "Hero",
                        "conditions": [
                            {
                                "operator": "==",
                                "comparisonValue": 1.0,
                                "function": 0x48,
                                "parameter1": 7,
                            }
                        ],
                    }
                ],
            },
            {"objective": 15, "display_text": "Inserted objective fifteen"},
        ],
        order_objectives=[20, 15, 10],
        aliases=[
            {
                "alias": 1,
                "name": "Hero",
                "flags": ["Optional", "Essential"],
                "forced_reference": "TestRef",
                "conditions": [
                    {
                        "operator": "==",
                        "comparisonValue": 1.0,
                        "function": 0x48,
                        "parameter1": 7,
                    }
                ],
                "scripts": [
                    {
                        "name": "NewAliasScript",
                        "properties": [{"name": "Stage", "type": "Int", "value": 20}],
                    }
                ],
            },
            {"alias": 2, "name": "SecondAlias", "symbol": "$second"},
        ],
        remove_aliases=[3],
        order_aliases=[2, 1],
        scripts=[
            {
                "name": "ExistingQuestScript",
                "properties": [{"name": "Flag", "type": "Bool", "value": True}],
            }
        ],
        fragments=[
            {
                "stage": 20,
                "logEntry": 0,
                "scriptName": "QF_EditFixture",
                "fragmentName": "Fragment_20",
            }
        ],
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "quest_edit"
    assert plan["editorId"] == "EditFixture"
    assert [stage["stage"] for stage in plan["stages"]] == [10, 20, 15]
    assert [objective["objective"] for objective in plan["objectives"]] == [
        20,
        15,
        10,
    ]
    assert [alias["alias"] for alias in plan["aliases"]] == [2, 1]
    assert plan["quest"]["name"] == "Edited Quest"
    assert plan["quest"]["flags"] == 256
    assert plan["quest"]["priority"] == 42
    assert plan["quest"]["questType"] == 8
    assert plan["quest"]["nextAliasId"] == 4
    assert plan["stages"][1]["logEntries"][0]["completeQuest"] is True
    assert plan["stages"][1]["logEntries"][0]["nextQuest"]["formId"] == "0x01000800"
    assert plan["stages"][0]["logEntries"][0]["text"] == "Old stage ten."
    assert plan["verification"]["verified"] is True
    assert target.read_bytes() == before

    applied = editing.apply_plan(plan["planId"], home=home)
    assert applied["status"] == "applied"
    raw_map = _raw_map(target, 0x01000801)
    assert [struct.unpack("<HBB", payload)[0] for payload in raw_map[b"INDX"]] == [
        10,
        20,
        15,
    ]
    assert raw_map[b"CNAM"] == [
        b"Old stage ten.\x00",
        b"Updated stage twenty.\x00",
        b"Inserted stage fifteen.\x00",
    ]
    assert raw_map[b"NAM0"] == [struct.pack("<I", TEST_QUEST)]
    assert raw_map[b"QOBJ"] == [
        struct.pack("<H", 20),
        struct.pack("<H", 15),
        struct.pack("<H", 10),
    ]
    assert raw_map[b"NNAM"] == [
        b"Updated objective twenty\x00",
        b"Inserted objective fifteen\x00",
        b"Old objective ten\x00",
    ]
    assert raw_map[b"QSTA"] == [struct.pack("<iB3s", 1, 0, b"\x00\x00\x00")]
    assert raw_map[b"ANAM"] == [struct.pack("<I", 4)]
    assert raw_map[b"ALST"] == [
        struct.pack("<I", 2),
        struct.pack("<I", 1),
    ]
    assert raw_map[b"ALID"] == [b"SecondAlias\x00", b"Hero\x00"]
    assert raw_map[b"ALFR"] == [struct.pack("<I", TEST_REF)]
    flags_payloads = raw_map[b"FNAM"]
    assert struct.unpack("<HH", flags_payloads[-1]) == (66, 0)
    vmad = parse_vmad(raw_map[b"VMAD"][0], record_type="QUST")
    assert vmad["scripts"][0]["name"] == "ExistingQuestScript"
    assert vmad["scripts"][0]["properties"][0]["name"] == "Flag"
    assert vmad["fragments"]["fragments"][0]["stage"] == 10
    assert vmad["fragments"]["fragments"][1]["stage"] == 20
    alias_scripts = {
        item["object"]["alias"]: [script["name"] for script in item["scripts"]]
        for item in vmad["fragments"]["aliases"]
    }
    assert alias_scripts[1] == ["ExistingAliasScript", "NewAliasScript"]


def test_quest_aliases_scripts_object_links_and_conditions(
    home: Path, workspace: Path, target: Path
) -> None:
    plan = editing.create_quest(
        "QuestFixture.esp",
        editor_id="AliasQuest",
        name="Alias Quest",
        aliases=[
            {
                "alias": 1,
                "name": "Hero",
                "symbol": "$hero",
                "flags": ["Optional", "Essential"],
                "additional_flags": ["Allow Cleared"],
                "forced_reference": "TestRef",
                "conditions": [
                    {
                        "operator": "==",
                        "comparisonValue": 1.0,
                        "function": 0x48,
                        "parameter1": 7,
                    }
                ],
                "scripts": [
                    {
                        "name": "HeroAliasScript",
                        "properties": [
                            {"name": "Talked", "type": "Bool", "value": True},
                            {"name": "HeroRef", "type": "Object", "value": "$hero"},
                        ],
                    }
                ],
            },
            {
                "alias": 2,
                "name": "Dungeon",
                "type": "location",
                "flags": ["Stores Text"],
                "specific_location": "TestLocation",
                "location_alias_reference": {
                    "alias": "$hero",
                    "ref_type": "TestRefType",
                },
                "display_name": "TestMessage",
                "voice_type": "TestFormList",
            },
            {
                "alias": 3,
                "name": "Spawn",
                "create_reference_to_object": {
                    "object": "TestRef2",
                    "alias": "Dungeon",
                    "create": "in",
                    "level": "Medium",
                },
                "external_alias_reference": {
                    "quest": "TestQuest",
                    "alias": 1,
                },
            },
        ],
        objectives=[
            {
                "objective": 10,
                "display_text": "Find the hero",
                "targets": [
                    {
                        "alias": "$hero",
                        "conditions": [
                            {
                                "operator": "==",
                                "comparisonValue": 1.0,
                                "function": 0x48,
                                "parameter1_alias": "$hero",
                            }
                        ],
                    }
                ],
            }
        ],
        apply=True,
    )
    assert plan["status"] == "applied"
    raw_map = _raw_map(target, 0x01000801)
    assert raw_map[b"ALST"] == [
        struct.pack("<I", 1),
        struct.pack("<I", 3),
    ]
    assert raw_map[b"ALLS"] == [struct.pack("<I", 2)]
    assert raw_map[b"ALID"] == [
        b"Hero\x00",
        b"Dungeon\x00",
        b"Spawn\x00",
    ]
    assert struct.unpack("<HH", raw_map[b"FNAM"][1]) == (66, 1)
    assert raw_map[b"ALFL"] == [struct.pack("<I", TEST_LOCATION)]
    assert raw_map[b"ALFA"] == [struct.pack("<I", 1)]
    assert raw_map[b"ALRT"] == [struct.pack("<I", TEST_REF_TYPE)]
    assert raw_map[b"ALDN"] == [struct.pack("<I", TEST_MESSAGE)]
    assert raw_map[b"VTCK"] == [struct.pack("<I", TEST_FORM_LIST)]
    assert raw_map[b"ALCO"] == [struct.pack("<I", TEST_REF2)]
    assert raw_map[b"ALCA"] == [struct.pack("<HH", 2, 0x8000)]
    assert raw_map[b"ALCL"] == [struct.pack("<I", 1)]
    assert raw_map[b"ALEQ"] == [struct.pack("<I", TEST_QUEST)]
    assert raw_map[b"ALEA"] == [struct.pack("<I", 1)]
    assert raw_map[b"QSTA"] == [struct.pack("<iB3s", 1, 0, b"\x00\x00\x00")]
    # Alias condition on alias 1 and condition alias parameter on the target.
    ctda = raw_map[b"CTDA"]
    assert len(ctda) == 2
    assert struct.unpack_from("<i", ctda[0], 12)[0] == 1
    assert struct.unpack_from("<i", ctda[1], 12)[0] == 7
    vmad = parse_vmad(raw_map[b"VMAD"][0], record_type="QUST")
    hero_alias = next(
        item for item in vmad["fragments"]["aliases"] if item["object"]["alias"] == 1
    )
    assert hero_alias["scripts"][0]["name"] == "HeroAliasScript"
    assert hero_alias["scripts"][0]["properties"][0]["value"] is True
    assert hero_alias["scripts"][0]["properties"][1]["value"] == {
        "rawFormId": 0,
        "alias": 1,
    }
    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        catalog = bk.SchemaCatalog.embedded()
        package = catalog.package(bk.Game.SKYRIM_SE)
        context = bk.SemanticContext(package)
        try:
            from bethkit.records.skyrim_se.qust import QuestRecord

            model = QuestRecord.from_record(
                plugin.find_record(0x01000801), context, localized=False
            )
            assert len(model.aliases) == 3
            assert model.aliases[0].forced_reference.raw == TEST_REF
            assert model.aliases[1].specific_location.raw == TEST_LOCATION
            assert model.aliases[1].location_alias_reference.alias == 1
            assert model.aliases[1].location_alias_reference.ref_type.raw == TEST_REF_TYPE
            assert model.aliases[2].create_reference_to_object.object.raw == TEST_REF2
            assert model.aliases[2].external_alias_reference.quest.raw == TEST_QUEST
        finally:
            context.close()
            package.close()
            catalog.close()


def test_symbolic_references_for_quest_dialogue_scene_and_alias(
    home: Path, workspace: Path, target: Path
) -> None:
    scene = editing.create_record(
        "QuestFixture.esp",
        signature="SCEN",
        editor_id="PlanScene",
        subrecords=[],
        symbol="$scene",
    )
    plan_id = scene["planId"]
    scene_id = scene["formId"]
    topic = editing.create_dialogue(
        "QuestFixture.esp",
        editor_id="PlanTopic",
        name="Plan Topic",
        quest="TestQuest",
        symbol="$topic",
        plan_id=plan_id,
        responses=[{"text": "Plan line."}],
    )
    topic_id = topic["formId"]
    next_quest = editing.create_quest(
        "QuestFixture.esp",
        editor_id="NextQuest",
        name="Next Quest",
        symbol="$next",
        plan_id=plan_id,
    )
    next_id = next_quest["formId"]
    main = editing.create_quest(
        "QuestFixture.esp",
        editor_id="MainQuest",
        name="Main Quest",
        symbol="$main",
        plan_id=plan_id,
        conditions=[
            {
                "operator": "==",
                "comparisonValue": 1.0,
                "function": 0x48,
                "parameter1_ref": "$topic",
            },
            {
                "operator": "==",
                "comparisonValue": 1.0,
                "function": 0x49,
                "parameter1_ref": "$scene",
            },
            {
                "operator": "==",
                "comparisonValue": 1.0,
                "function": 0x48,
                "parameter1_ref": "$hero",
            },
            {
                "operator": "==",
                "comparisonValue": 1.0,
                "function": 0x48,
                "parameter1_alias": "$hero",
            },
        ],
        stages=[
            {
                "stage": 10,
                "log_entries": [
                    {
                        "text": "Continue to the next quest.",
                        "complete_quest": True,
                        "next_quest": "$next",
                    }
                ],
            }
        ],
        objectives=[
            {
                "objective": 10,
                "display_text": "Talk to the hero",
                "targets": [{"alias": "$hero"}],
            }
        ],
        aliases=[
            {
                "alias": 1,
                "name": "Hero",
                "symbol": "$hero",
                "scripts": [
                    {
                        "name": "SymbolAliasScript",
                        "properties": [
                            {"name": "Topic", "type": "Object", "value": "$topic"},
                            {"name": "Scene", "type": "Object", "value": "$scene"},
                            {"name": "Quest", "type": "Object", "value": "$main"},
                        ],
                    }
                ],
            }
        ],
    )
    main_id = main["formId"]
    assert main["ok"] is True
    assert main["status"] == "pending"
    assert main["nextQuests"][0]["nextQuest"]["formId"] == next_id
    assert main["quest"]["conditions"][0]["functionIndex"] == 0x48
    assert main["quest"]["conditions"][2]["parameter1"] == 1
    assert main["quest"]["conditions"][3]["parameter1"] == 1
    symbols = {entry["symbol"] for entry in main["symbolicReferences"]}
    assert {"$scene", "$topic", "$next", "$main"}.issubset(symbols)
    # Dialogue created after the quest can use the quest symbol.
    dialogue = editing.create_dialogue(
        "QuestFixture.esp",
        editor_id="QuestLinkedTopic",
        name="Quest Linked Topic",
        quest="$main",
        symbol="$linked",
        plan_id=plan_id,
        responses=[{"text": "Linked line."}],
    )
    assert dialogue["topic"]["quest"]["symbol"] == "$main"
    applied = editing.apply_plan(plan_id, home=home)
    assert applied["status"] == "applied"
    raw_map = _raw_map(target, int(main_id, 16))
    assert raw_map[b"NAM0"] == [struct.pack("<I", int(next_id, 16))]
    ctda = raw_map[b"CTDA"]
    assert struct.unpack_from("<i", ctda[0], 12)[0] == int(topic_id, 16)
    assert struct.unpack_from("<i", ctda[1], 12)[0] == int(scene_id, 16)
    assert struct.unpack_from("<i", ctda[2], 12)[0] == 1
    assert struct.unpack_from("<i", ctda[3], 12)[0] == 1
    vmad = parse_vmad(raw_map[b"VMAD"][0], record_type="QUST")
    alias_script = vmad["fragments"]["aliases"][0]["scripts"][0]
    assert [prop["name"] for prop in alias_script["properties"]] == [
        "Topic",
        "Scene",
        "Quest",
    ]
    assert alias_script["properties"][0]["value"]["rawFormId"] == int(topic_id, 16)
    assert alias_script["properties"][1]["value"]["rawFormId"] == int(scene_id, 16)
    assert alias_script["properties"][2]["value"]["rawFormId"] == int(main_id, 16)
    linked_raw = _raw_map(target, int(dialogue["formId"], 16))
    assert linked_raw[b"QNAM"] == [struct.pack("<I", int(main_id, 16))]


def test_invalid_inputs_fail_before_writing(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    before_plans = len(editing.list_plans())
    before_backups = len(editing.list_backups())
    base: dict[str, Any] = {"editor_id": "BadQuest", "name": "Bad Quest"}
    cases: list[tuple[dict[str, Any], str]] = [
        ({**base, "editor_id": None}, "missing_editor_id"),
        ({**base, "flags": ["Bogus"]}, "invalid_quest_flags"),
        ({**base, "priority": 999}, "invalid_priority"),
        ({**base, "quest_type": "Bogus"}, "invalid_quest_type"),
        ({**base, "event": "TOOLONG"}, "invalid_event"),
        ({**base, "stages": [{"stage": 10}, {"stage": 10}]}, "duplicate_stage"),
        ({**base, "stages": [{"flags": 0}]}, "invalid_stage"),
        (
            {**base, "stages": [{"stage": 10, "log_entries": [{"flags": 300}]}]},
            "invalid_log_entry",
        ),
        (
            {
                **base,
                "stages": [
                    {"stage": 10, "log_entries": [{"flags": ["Bogus"]}]}
                ],
            },
            "invalid_log_entry",
        ),
        (
            {
                **base,
                "stages": [
                    {"stage": 10, "log_entries": [{"next_quest": "TestNpc"}]}
                ],
            },
            "invalid_reference_type",
        ),
        (
            {
                **base,
                "stages": [
                    {"stage": 10, "log_entries": [{"next_quest": "$missing"}]}
                ],
            },
            "unknown_symbol",
        ),
        (
            {**base, "objectives": [{"objective": 10, "display_text": "One"}, {"objective": 10, "display_text": "Two"}]},
            "duplicate_objective",
        ),
        (
            {**base, "objectives": [{"objective": 10}]},
            "missing_objective_text",
        ),
        (
            {
                **base,
                "objectives": [
                    {
                        "objective": 10,
                        "display_text": "One",
                        "targets": [{"alias": "MissingAlias"}],
                    }
                ],
            },
            "invalid_alias_reference",
        ),
        (
            {**base, "aliases": [{"alias": 1, "name": "A"}, {"alias": 1, "name": "B"}]},
            "duplicate_alias",
        ),
        (
            {**base, "aliases": [{"alias": 1, "name": "A"}, {"alias": 2, "name": "A"}]},
            "duplicate_alias",
        ),
        ({**base, "aliases": [{"alias": 1, "name": "A", "symbol": "$dup"}, {"alias": 2, "name": "B", "symbol": "$dup"}]}, "duplicate_symbol"),
        (
            {
                **base,
                "aliases": [
                    {
                        "alias": 1,
                        "name": "A",
                        "forced_reference": "TestQuest",
                    }
                ],
            },
            "invalid_reference_type",
        ),
        (
            {
                **base,
                "aliases": [
                    {
                        "alias": 1,
                        "name": "A",
                        "location_alias_reference": {"alias": 2},
                    }
                ],
            },
            "invalid_alias_reference",
        ),
        (
            {
                **base,
                "aliases": [
                    {
                        "alias": 1,
                        "name": "A",
                        "location_alias_reference": {"alias": 0, "keyword": "TestKeyword", "ref_type": "TestRefType"},
                    },
                    {"alias": 0, "name": "Zero"},
                ],
            },
            "invalid_alias",
        ),
        (
            {
                **base,
                "aliases": [{"alias": 1, "name": "A", "scripts": [{"properties": []}]}],
            },
            "invalid_script",
        ),
        (
            {
                **base,
                "fragments": [
                    {
                        "stage": 99,
                        "scriptName": "QF",
                        "fragmentName": "F",
                    }
                ]
            },
            "invalid_fragment",
        ),
        (
            {
                **base,
                "stages": [{"stage": 10, "log_entries": [{"text": "x"}]}],
                "fragments": [
                    {
                        "stage": 10,
                        "logEntry": 4,
                        "scriptName": "QF",
                        "fragmentName": "F",
                    }
                ],
            },
            "invalid_fragment",
        ),
        (
            {
                **base,
                "stages": [{"stage": 10, "log_entries": [{"text": "x"}]}],
                "fragments": [
                    {
                        "kind": "begin",
                        "stage": 10,
                        "scriptName": "QF",
                        "fragmentName": "F",
                    }
                ],
            },
            "invalid_fragment",
        ),
        (
            {
                **base,
                "conditions": [{"operator": "==", "comparisonValue": 1.0}],
            },
            "invalid_condition",
        ),
        (
            {
                **base,
                "conditions": [
                    {
                        "operator": "==",
                        "comparisonValue": 1.0,
                        "function": 0x48,
                        "parameter1_alias": "MissingAlias",
                    }
                ],
            },
            "invalid_alias_reference",
        ),
        ({**base, "next_alias_id": 0, "aliases": [{"alias": 1, "name": "A"}]}, "invalid_next_alias_id"),
        ({**base, "apply": "yes"}, "invalid_apply"),
    ]
    for kwargs, code in cases:
        with pytest.raises(EditingError) as exc_info:
            editing.create_quest("QuestFixture.esp", **kwargs)
        assert exc_info.value.code == code, kwargs
        assert target.read_bytes() == before
    assert len(editing.list_plans()) == before_plans
    assert len(editing.list_backups()) == before_backups

    edit_cases: list[tuple[dict[str, Any], str]] = [
        ({"quest": "MissingQuest"}, "reference_not_found"),
        ({"quest": "TestNpc"}, "invalid_reference_type"),
        ({"quest": "TestQuest", "remove_stages": [99]}, "stage_not_found"),
        ({"quest": "TestQuest", "remove_objectives": [99]}, "objective_not_found"),
        ({"quest": "TestQuest", "remove_aliases": [99]}, "alias_not_found"),
        ({"quest": "TestQuest", "order_stages": [10]}, "invalid_order"),
        (
            {
                "quest": "TestQuest",
                "stages": [
                    {
                        "stage": 10,
                        "log_entries": [{"next_quest": "TestNpc"}],
                    }
                ],
            },
            "invalid_reference_type",
        ),
        (
            {
                "quest": "TestQuest",
                "aliases": [
                    {
                        "alias": 1,
                        "name": "Bad",
                        "forced_reference": "TestQuest",
                    }
                ],
            },
            "invalid_reference_type",
        ),
        (
            {
                "quest": "TestQuest",
                "aliases": [
                    {
                        "alias": 1,
                        "name": "Bad",
                        "location_alias_reference": {"alias": 9},
                    }
                ],
            },
            "invalid_alias_reference",
        ),
        (
            {
                "quest": "TestQuest",
                "fragments": [
                    {"stage": 99, "scriptName": "QF", "fragmentName": "F"}
                ],
            },
            "invalid_fragment",
        ),
    ]
    for kwargs, code in edit_cases:
        with pytest.raises(EditingError) as exc_info:
            editing.edit_quest("QuestFixture.esp", **kwargs)
        assert exc_info.value.code == code, kwargs
        assert target.read_bytes() == before
    assert len(editing.list_plans()) == before_plans
    assert len(editing.list_backups()) == before_backups


def test_automatic_master_addition_and_esl_rules(home: Path, workspace: Path) -> None:
    target = workspace / "QuestMasterFixture.esp"
    target.write_bytes(_plugin_bytes([], []))
    lookup_map = {
        "ExtQuest": {
            "origin": "QuestMasters.esm",
            "object_id": 0x00001234,
            "signature": "QUST",
            "editor_id": "ExtQuest",
        },
        "ExtNpc": {
            "origin": "QuestMasters.esm",
            "object_id": 0x00001235,
            "signature": "NPC_",
            "editor_id": "ExtNpc",
        },
        "ExtRef": {
            "origin": "QuestMasters.esm",
            "object_id": 0x00001236,
            "signature": "REFR",
            "editor_id": "ExtRef",
        },
    }

    def lookup(query: Any) -> Any:
        if isinstance(query, str) and query in lookup_map:
            return lookup_map[query]
        raise RuntimeError("not found")

    plan = editing.create_quest(
        "QuestMasterFixture.esp",
        editor_id="MasterQuest",
        name="Master Quest",
        stages=[
            {
                "stage": 10,
                "log_entries": [{"next_quest": "ExtQuest"}],
            }
        ],
        aliases=[
            {
                "alias": 1,
                "name": "External",
                "forced_reference": "ExtRef",
                "unique_actor": "ExtNpc",
            }
        ],
        resolve_form_id=lookup,
        lookup_record=lookup,
    )
    assert plan["ok"] is True
    assert plan["addedMasters"] == ["QuestMasters.esm"]
    assert plan["mastersAfter"] == ["QuestMasters.esm"]
    assert plan["formId"] == "0x01000800"
    applied = editing.apply_plan(plan["planId"], home=home)
    assert applied["status"] == "applied"
    raw_map = _raw_map(target, 0x01000800)
    assert raw_map[b"NAM0"] == [struct.pack("<I", 0x00001234)]
    assert raw_map[b"ALFR"] == [struct.pack("<I", 0x00001236)]
    assert raw_map[b"ALUA"] == [struct.pack("<I", 0x00001235)]

    esl = workspace / "QuestLight.esl"
    esl.write_bytes(_plugin_bytes(["Skyrim.esm"], [], flags=0x200))
    light_plan = editing.create_quest(
        "QuestLight.esl",
        editor_id="LightQuest",
        name="Light Quest",
        resolve_form_id=lambda query: {
            "origin": "Skyrim.esm",
            "object_id": 0x00000800,
            "signature": "QUST",
            "editor_id": "TestQuest",
        },
    )
    assert light_plan["ok"] is True
    assert light_plan["formId"] == "0x01000800"
    with pytest.raises(EditingError) as exc_info:
        editing.create_quest(
            "QuestLight.esl",
            editor_id="BadLightQuest",
            form_id=0x1000,
        )
    assert exc_info.value.code == "light_form_id_out_of_range"


def test_mcp_quest_tools_registration_preview_and_apply(
    home: Path, workspace: Path, target: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import quest_authoring

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_quest_create" in tools
    assert "skyrim_quest_edit" in tools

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
    quest_authoring.register(fake, call, object(), object())
    before = target.read_bytes()
    preview = fake.tools["skyrim_quest_create"](
        None,
        "QuestFixture.esp",
        editor_id="McpQuest",
        name="MCP Quest",
        stages=[{"stage": 10, "log_entries": [{"text": "MCP stage."}]}],
        objectives=[{"objective": 10, "display_text": "MCP objective"}],
        aliases=[{"alias": 1, "name": "McpAlias"}],
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "quest_create"
    assert preview["formId"] == "0x01000801"
    assert preview["verification"]["verified"] is True
    assert target.read_bytes() == before

    refused = fake.tools["skyrim_quest_create"](
        None,
        "QuestFixture.esp",
        editor_id="BadMcpQuest",
        stages=[
            {"stage": 10, "log_entries": [{"next_quest": "TestNpc"}]}
        ],
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "invalid_reference_type"
    assert target.read_bytes() == before

    applied = fake.tools["skyrim_quest_create"](
        None,
        "QuestFixture.esp",
        editor_id="McpAppliedQuest",
        name="Applied MCP Quest",
        stages=[{"stage": 10, "log_entries": [{"text": "Applied."}]}],
        apply=True,
    )
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert applied["signature"] == "QUST"
    assert applied["backupId"]
    assert target.read_bytes() != before

    edited = fake.tools["skyrim_quest_edit"](
        None,
        "QuestFixture.esp",
        "McpAppliedQuest",
        name="Edited MCP Quest",
        stages=[
            {
                "stage": 10,
                "log_entries": [{"text": "Edited.", "complete_quest": True}],
            },
            {"stage": 20, "log_entries": [{"text": "Added."}]},
        ],
        apply=True,
    )
    assert edited["ok"] is True
    assert edited["status"] == "applied"
    assert edited["action"] == "quest_edit"
    assert [stage["stage"] for stage in edited["stages"]] == [10, 20]
    assert edited["quest"]["name"] == "Edited MCP Quest"
