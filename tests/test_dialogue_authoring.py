"""Tests for dialogue topic and response authoring."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from typing import Any

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import EditingError, RawGroup, RawRecord
from skyrim_modding_mcp.vmad import parse_vmad

TEST_QUEST = 0x01000800
ALT_QUEST = 0x01000801
TEST_NPC = 0x01000802
ALT_NPC = 0x01000803
TEST_BRANCH = 0x01000804
EXISTING_TOPIC = 0x01000810
EXISTING_LINE1 = 0x01000811
EXISTING_LINE2 = 0x01000812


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
    subrecords += _sub(b"SNAM", b"Synthetic dialogue plugin\x00")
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


def _trdt(
    *,
    emotion: int = 0,
    emotion_value: int = 50,
    response_number: int = 1,
    sound: int = 0,
    flags: int = 1,
) -> bytes:
    return struct.pack(
        "<II4sB3sIB3s",
        emotion,
        emotion_value,
        b"\x00" * 4,
        response_number,
        b"\x00" * 3,
        sound,
        flags,
        b"\x00" * 3,
    )


def _dial_payload(
    editor_id: str,
    name: str,
    *,
    priority: float = 50.0,
    quest: int = TEST_QUEST,
    topic_flags: int = 0,
    category: int = 0,
    subtype: int = 0,
    subtype_name: bytes = b"CUST",
    info_count: int = 2,
) -> bytes:
    return (
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
        + _sub(b"FULL", name.encode("cp1252") + b"\x00")
        + _sub(b"PNAM", struct.pack("<f", priority))
        + _sub(b"QNAM", struct.pack("<I", quest))
        + _sub(b"DATA", struct.pack("<BBH", topic_flags, category, subtype))
        + _sub(b"SNAM", subtype_name)
        + _sub(b"TIFC", struct.pack("<I", info_count))
    )


def _info_payload(
    editor_id: str,
    text: str,
    *,
    speaker: int | None = None,
    flags: int = 0,
    reset_hours: int = 0,
    favor: int = 0,
) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    payload += _sub(b"ENAM", struct.pack("<HH", flags, reset_hours))
    payload += _sub(b"CNAM", bytes([favor]))
    payload += _sub(b"TRDT", _trdt())
    payload += _sub(b"NAM1", text.encode("cp1252") + b"\x00")
    payload += _sub(b"NAM2", b"\x00")
    payload += _sub(b"NAM3", b"\x00")
    if speaker is not None:
        payload += _sub(b"ANAM", struct.pack("<I", speaker))
    return payload


def _fixture_groups() -> list[bytes]:
    existing_dial = _record(
        b"DIAL",
        EXISTING_TOPIC,
        _dial_payload("ExistingTopic", "Existing Topic", info_count=2),
    )
    line1 = _record(
        b"INFO",
        EXISTING_LINE1,
        _info_payload("ExistingLine1", "Existing line one", speaker=TEST_NPC),
    )
    line2 = _record(
        b"INFO",
        EXISTING_LINE2,
        _info_payload("ExistingLine2", "Existing line two"),
    )
    info_group = _group(
        struct.pack("<I", EXISTING_TOPIC),
        [line1, line2],
        group_type=7,
    )
    return [
        _group(
            b"QUST",
            [
                _simple(b"QUST", TEST_QUEST, "TestQuest"),
                _simple(b"QUST", ALT_QUEST, "AltQuest"),
            ],
        ),
        _group(
            b"NPC_",
            [
                _simple(b"NPC_", TEST_NPC, "TestNpc"),
                _simple(b"NPC_", ALT_NPC, "AltNpc"),
            ],
        ),
        _group(b"DLBR", [_simple(b"DLBR", TEST_BRANCH, "TestBranch")]),
        _group(b"DIAL", [existing_dial, info_group]),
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


def _find_record_path(
    plugin: Any, raw_form_id: int, signature: bytes
) -> tuple[RawRecord, list[RawGroup], list[Any], int]:
    def walk(children: list[Any], path: list[RawGroup]):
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

    found = walk(plugin.children, [])
    assert found is not None
    return found


def _topic_children_group(
    plugin: Any, topic_raw: int
) -> tuple[RawGroup, list[RawRecord]]:
    _record, _ancestors, parent, _index = _find_record_path(plugin, topic_raw, b"DIAL")
    label = struct.pack("<I", topic_raw)
    group = next(
        child
        for child in parent
        if isinstance(child, RawGroup)
        and child.group_type == 7
        and child.label == label
    )
    infos = [
        child
        for child in group.children
        if isinstance(child, RawRecord) and child.signature == b"INFO"
    ]
    return group, infos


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
    path = workspace / "DialogueFixture.esp"
    path.write_bytes(_plugin_bytes(["Skyrim.esm"], _fixture_groups()))
    return path


def test_topic_and_response_creation_preview_apply_and_reopen(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    plan = editing.create_dialogue(
        "DialogueFixture.esp",
        editor_id="NewTopic",
        name="New Topic",
        quest="TestQuest",
        priority=60.0,
        flags=1,
        category="Combat",
        subtype=0,
        subtype_name="CUST",
        symbol="$topic",
        responses=[
            {
                "editor_id": "NewLine1",
                "symbol": "$line1",
                "text": "Hello there.",
                "notes": "warmly",
                "edits": "",
                "speaker": "TestNpc",
                "flags": ["Say once"],
                "reset_hours": 12,
                "favor": "Small",
                "prompt": "Ask about news",
                "conditions": [
                    {
                        "operator": "==",
                        "comparisonValue": 1.0,
                        "function": 0x48,
                        "parameter1": 7,
                        "runOn": "Subject",
                    }
                ],
                "link_to": "$line2",
                "walk_away_topic": "$topic",
                "voice_path": "Sound/Voice/DialogueFixture/line1.fuz",
                "scripts": [
                    {
                        "name": "TIF_NewLine1",
                        "properties": [
                            {"name": "QuestProp", "type": "Object", "value": "$topic"}
                        ],
                    }
                ],
                "fragment_file": "TIF_NewLine1",
                "fragments": [
                    {
                        "kind": "begin",
                        "scriptName": "TIF_NewLine1",
                        "fragmentName": "Fragment_0",
                    }
                ],
            },
            {
                "editor_id": "NewLine2",
                "symbol": "$line2",
                "text": "Goodbye.",
                "speaker": "AltNpc",
                "flags": 1,
                "previous_info": "$line1",
                "conditions": [
                    {
                        "operator": "!=",
                        "comparisonValue": 2.5,
                        "function": 0x47,
                        "parameter1": 7,
                        "runOn": "Target",
                    }
                ],
            },
            {"editor_id": "NewLine3", "text": "No speaker line."},
        ],
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "dialogue_create"
    assert plan["signature"] == "DIAL"
    assert plan["formId"] == "0x01000805"
    assert plan["editorId"] == "NewTopic"
    assert plan["symbol"] == "$topic"
    assert plan["responseCount"] == 3
    assert [item["formId"] for item in plan["responses"]] == [
        "0x01000806",
        "0x01000807",
        "0x01000808",
    ]
    assert plan["responses"][0]["voicePath"] == "Sound/Voice/DialogueFixture/line1.fuz"
    assert plan["responses"][0]["speaker"]["editorId"] == "TestNpc"
    assert plan["responses"][0]["flags"] == 4
    assert plan["responses"][0]["resetHours"] == 12
    assert plan["responses"][0]["favor"] == 1
    assert plan["responses"][0]["prompt"] == "Ask about news"
    assert plan["responses"][0]["conditions"][0]["functionIndex"] == 0x48
    assert plan["responses"][0]["links"][0]["formId"] == "0x01000807"
    assert plan["responses"][0]["walkAwayTopic"]["formId"] == "0x01000805"
    assert plan["responses"][0]["vmad"]["scripts"][0]["name"] == "TIF_NewLine1"
    assert plan["responses"][0]["vmad"]["fragments"][0]["kind"] == "begin"
    assert plan["responses"][1]["previousInfo"]["formId"] == "0x01000806"
    assert plan["verification"]["verified"] is True
    assert plan["verification"]["childrenGroup"]["groupType"] == 7
    assert plan["verification"]["childrenGroup"]["infoCount"] == 3
    assert plan["verification"]["infoCountMatches"] is True
    assert plan["verification"]["orderMatches"] is True
    symbols = {entry["symbol"] for entry in plan["symbolicReferences"]}
    assert {"$topic", "$line1", "$line2"}.issubset(symbols)
    assert target.read_bytes() == before

    applied = editing.apply_plan(plan["planId"], home=home)
    assert applied["status"] == "applied"
    assert applied["backupId"]
    assert target.read_bytes() != before

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    _dial, ancestors, parent, dial_index = _find_record_path(
        parsed, 0x01000805, b"DIAL"
    )
    assert ancestors[0].label == b"DIAL"
    assert ancestors[0].group_type == 0
    group, infos = _topic_children_group(parsed, 0x01000805)
    assert group.group_type == 7
    assert group.label == struct.pack("<I", 0x01000805)
    assert [record.form_id for record in infos] == [
        0x01000806,
        0x01000807,
        0x01000808,
    ]
    assert parent.index(group) > dial_index
    dial_raw = dict(_raw_subrecords(target, 0x01000805))
    assert dial_raw[b"EDID"] == b"NewTopic\x00"
    assert dial_raw[b"FULL"] == b"New Topic\x00"
    assert dial_raw[b"PNAM"] == struct.pack("<f", 60.0)
    assert dial_raw[b"QNAM"] == struct.pack("<I", TEST_QUEST)
    assert dial_raw[b"DATA"] == struct.pack("<BBH", 1, 3, 0)
    assert dial_raw[b"SNAM"] == b"CUST"
    assert dial_raw[b"TIFC"] == struct.pack("<I", 3)

    line1_raw = dict(_raw_subrecords(target, 0x01000806))
    assert line1_raw[b"ENAM"] == struct.pack("<HH", 4, 12)
    assert line1_raw[b"CNAM"] == bytes([1])
    assert line1_raw[b"ANAM"] == struct.pack("<I", TEST_NPC)
    assert line1_raw[b"RNAM"] == b"Ask about news\x00"
    assert line1_raw[b"TCLT"] == struct.pack("<I", 0x01000807)
    assert line1_raw[b"TWAT"] == struct.pack("<I", 0x01000805)
    assert line1_raw[b"NAM1"] == b"Hello there.\x00"
    assert line1_raw[b"NAM2"] == b"warmly\x00"
    assert line1_raw[b"NAM3"] == b"\x00"
    assert line1_raw[b"CTDA"][0] == 0
    assert struct.unpack_from("<H", line1_raw[b"CTDA"], 8)[0] == 0x48
    vmad = parse_vmad(line1_raw[b"VMAD"], record_type="INFO")
    assert vmad["scripts"][0]["name"] == "TIF_NewLine1"
    assert vmad["scripts"][0]["properties"][0]["name"] == "QuestProp"
    assert vmad["scripts"][0]["properties"][0]["value"]["rawFormId"] == 0x01000805
    assert vmad["fragments"]["fileName"] == "TIF_NewLine1"
    assert vmad["fragments"]["flags"] == 1
    assert vmad["fragments"]["fragments"][0]["kind"] == "begin"
    assert vmad["fragments"]["fragments"][0]["fragmentName"] == "Fragment_0"

    line2_raw = dict(_raw_subrecords(target, 0x01000807))
    assert line2_raw[b"ANAM"] == struct.pack("<I", ALT_NPC)
    assert line2_raw[b"PNAM"] == struct.pack("<I", 0x01000806)
    assert line2_raw[b"NAM1"] == b"Goodbye.\x00"
    line3_raw = dict(_raw_subrecords(target, 0x01000808))
    assert b"ANAM" not in line3_raw
    assert line3_raw[b"NAM1"] == b"No speaker line.\x00"

    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        dial = plugin.find_record(0x01000805)
        assert dial is not None and bytes(dial.signature) == b"DIAL"
        info = plugin.find_record(0x01000806)
        assert info is not None and bytes(info.signature) == b"INFO"


def test_topic_without_responses_creates_empty_type7_group_and_zero_tifc(
    home: Path, workspace: Path, target: Path
) -> None:
    plan = editing.create_dialogue(
        "DialogueFixture.esp",
        editor_id="EmptyTopic",
        prompt="Empty Topic Prompt",
        quest="TestQuest",
        responses=[],
        apply=True,
    )
    assert plan["ok"] is True
    assert plan["status"] == "applied"
    assert plan["formId"] == "0x01000805"
    assert plan["responseCount"] == 0
    assert plan["topic"]["infoCount"] == 0
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    group, infos = _topic_children_group(parsed, 0x01000805)
    assert group.group_type == 7
    assert infos == []
    dial_raw = dict(_raw_subrecords(target, 0x01000805))
    assert dial_raw[b"FULL"] == b"Empty Topic Prompt\x00"
    assert dial_raw[b"TIFC"] == struct.pack("<I", 0)


def test_symbolic_references_link_created_quest_npc_topic_and_responses(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    quest = editing.create_record(
        "DialogueFixture.esp",
        signature="QUST",
        editor_id="PlanQuest",
        subrecords=[],
        symbol="$quest",
    )
    plan_id = quest["planId"]
    assert quest["formId"] == "0x01000805"
    npc = editing.create_record(
        "DialogueFixture.esp",
        signature="NPC_",
        editor_id="PlanNpc",
        subrecords=[],
        symbol="$npc",
        plan_id=plan_id,
    )
    assert npc["formId"] == "0x01000806"

    dialogue = editing.create_dialogue(
        "DialogueFixture.esp",
        editor_id="PlanTopic",
        name="Plan Topic",
        quest="$quest",
        symbol="$topic",
        plan_id=plan_id,
        responses=[
            {
                "editor_id": "PlanLine1",
                "symbol": "$line1",
                "text": "Linked line one.",
                "speaker": "$npc",
                "link_to": "$line2",
                "walk_away_topic": "$topic",
            },
            {
                "editor_id": "PlanLine2",
                "symbol": "$line2",
                "text": "Linked line two.",
                "speaker": "$npc",
                "previous_info": "$line1",
            },
        ],
    )
    assert dialogue["ok"] is True
    assert dialogue["status"] == "pending"
    assert dialogue["formId"] == "0x01000807"
    assert [item["formId"] for item in dialogue["responses"]] == [
        "0x01000808",
        "0x01000809",
    ]
    assert dialogue["topic"]["quest"]["source"] == "symbol"
    assert dialogue["topic"]["quest"]["symbol"] == "$quest"
    assert dialogue["responses"][0]["speaker"]["source"] == "symbol"
    assert dialogue["responses"][0]["speaker"]["symbol"] == "$npc"
    assert dialogue["responses"][0]["links"][0]["source"] == "symbol"
    assert dialogue["responses"][0]["links"][0]["symbol"] == "$line2"
    assert dialogue["responses"][0]["walkAwayTopic"]["symbol"] == "$topic"
    assert dialogue["responses"][1]["previousInfo"]["symbol"] == "$line1"
    symbols = {entry["symbol"] for entry in dialogue["symbolicReferences"]}
    assert {"$quest", "$npc", "$topic", "$line1", "$line2"}.issubset(symbols)
    assert target.read_bytes() == before

    applied = editing.apply_plan(plan_id, home=home)
    assert applied["status"] == "applied"
    dial_raw = dict(_raw_subrecords(target, 0x01000807))
    assert dial_raw[b"QNAM"] == struct.pack("<I", 0x01000805)
    line1_raw = dict(_raw_subrecords(target, 0x01000808))
    assert line1_raw[b"ANAM"] == struct.pack("<I", 0x01000806)
    assert line1_raw[b"TCLT"] == struct.pack("<I", 0x01000809)
    assert line1_raw[b"TWAT"] == struct.pack("<I", 0x01000807)
    line2_raw = dict(_raw_subrecords(target, 0x01000809))
    assert line2_raw[b"PNAM"] == struct.pack("<I", 0x01000808)


def test_edit_topic_and_responses_updates_order_removal_and_tifc(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    plan = editing.edit_dialogue(
        "DialogueFixture.esp",
        "ExistingTopic",
        name="Updated Topic",
        priority=70.0,
        flags=["Do All Before Repeating"],
        category="Favor",
        responses=[
            {
                "response": "ExistingLine1",
                "text": "Updated line one.",
                "speaker": "AltNpc",
                "flags": ["Goodbye"],
                "reset_hours": 6,
                "conditions": [
                    {
                        "operator": "==",
                        "comparisonValue": 1.0,
                        "function": 0x48,
                        "parameter1": 7,
                    }
                ],
                "voice_path": "Sound/Voice/DialogueFixture/updated.fuz",
            },
            {
                "editor_id": "AddedLine",
                "symbol": "$added",
                "text": "Added line.",
                "speaker": "TestNpc",
            },
        ],
        remove_responses=["ExistingLine2"],
        order=["$added", "ExistingLine1"],
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "dialogue_edit"
    assert plan["formId"] == "0x01000810"
    assert plan["addedResponses"] == ["0x01000805"]
    assert plan["updatedResponses"] == ["0x01000811"]
    assert plan["removedResponses"] == ["0x01000812"]
    assert plan["topic"]["infoCount"] == 2
    assert [item["formId"] for item in plan["responses"]] == [
        "0x01000805",
        "0x01000811",
    ]
    assert plan["verification"]["verified"] is True
    assert target.read_bytes() == before

    applied = editing.apply_plan(plan["planId"], home=home)
    assert applied["status"] == "applied"
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    _group_obj, infos = _topic_children_group(parsed, 0x01000810)
    assert [record.form_id for record in infos] == [0x01000805, 0x01000811]
    dial_raw = dict(_raw_subrecords(target, 0x01000810))
    assert dial_raw[b"FULL"] == b"Updated Topic\x00"
    assert dial_raw[b"PNAM"] == struct.pack("<f", 70.0)
    assert dial_raw[b"DATA"] == struct.pack("<BBH", 1, 1, 0)
    assert dial_raw[b"TIFC"] == struct.pack("<I", 2)
    line1_raw = dict(_raw_subrecords(target, 0x01000811))
    assert line1_raw[b"NAM1"] == b"Updated line one.\x00"
    assert line1_raw[b"ANAM"] == struct.pack("<I", ALT_NPC)
    assert line1_raw[b"ENAM"] == struct.pack("<HH", 1, 6)
    assert line1_raw[b"CTDA"][0] == 0
    added_raw = dict(_raw_subrecords(target, 0x01000805))
    assert added_raw[b"NAM1"] == b"Added line.\x00"
    assert added_raw[b"ANAM"] == struct.pack("<I", TEST_NPC)


def test_invalid_inputs_fail_before_writing(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    before_plans = len(editing.list_plans())
    before_backups = len(editing.list_backups())
    base: dict[str, Any] = {
        "editor_id": "BadTopic",
        "quest": "TestQuest",
        "responses": [{"text": "Valid line."}],
    }
    cases: list[tuple[dict[str, Any], str]] = [
        ({**base, "editor_id": None}, "missing_editor_id"),
        ({**base, "quest": None}, "missing_quest"),
        ({**base, "quest": "MissingQuest"}, "reference_not_found"),
        ({**base, "quest": "TestNpc"}, "invalid_reference_type"),
        ({**base, "responses": [{"speaker": "TestNpc"}]}, "missing_response_text"),
        (
            {**base, "responses": [{"text": "Line", "speaker": "TestQuest"}]},
            "invalid_reference_type",
        ),
        (
            {**base, "responses": [{"text": "Line", "speaker": "MissingNpc"}]},
            "reference_not_found",
        ),
        (
            {**base, "responses": [{"text": "Line", "link_to": "TestNpc"}]},
            "invalid_reference_type",
        ),
        (
            {**base, "responses": [{"text": "Line", "link_to": "$missing"}]},
            "unknown_symbol",
        ),
        (
            {
                **base,
                "responses": [
                    {"text": "Line", "symbol": "$dup"},
                    {"text": "Line 2", "symbol": "$dup"},
                ],
            },
            "duplicate_symbol",
        ),
        (
            {
                **base,
                "responses": [
                    {
                        "text": "Line",
                        "conditions": [{"operator": "==", "comparisonValue": 1.0}],
                    }
                ],
            },
            "invalid_condition",
        ),
        (
            {
                **base,
                "responses": [
                    {
                        "text": "Line",
                        "conditions": [
                            {
                                "operator": "==",
                                "function": 0x48,
                                "parameter1": "not-an-int",
                            }
                        ],
                    }
                ],
            },
            "invalid_condition",
        ),
        ({**base, "priority": float("nan")}, "invalid_priority"),
        ({**base, "category": "Bogus"}, "invalid_topic_category"),
        ({**base, "flags": ["Bogus"]}, "invalid_topic_flags"),
        (
            {**base, "responses": [{"text": "Line", "flags": ["Bogus"]}]},
            "invalid_response_flags",
        ),
        (
            {**base, "responses": [{"text": "Line", "voice_path": "../escape.fuz"}]},
            "invalid_voice_path",
        ),
        (
            {**base, "responses": [{"text": "Line", "voice_path": "C:/abs.fuz"}]},
            "invalid_voice_path",
        ),
        (
            {
                **base,
                "responses": [
                    {
                        "text": "Line",
                        "fragments": [
                            {
                                "kind": "change",
                                "scriptName": "S",
                                "fragmentName": "F",
                            }
                        ],
                    }
                ],
            },
            "invalid_fragment",
        ),
        ({**base, "apply": "yes"}, "invalid_apply"),
        ({**base, "force": "yes"}, "invalid_force"),
    ]
    for kwargs, code in cases:
        with pytest.raises(EditingError) as exc_info:
            editing.create_dialogue("DialogueFixture.esp", **kwargs)
        assert exc_info.value.code == code, kwargs
        assert target.read_bytes() == before
    assert len(editing.list_plans()) == before_plans
    assert len(editing.list_backups()) == before_backups

    edit_cases: list[tuple[dict[str, Any], str]] = [
        ({"topic": "MissingTopic"}, "reference_not_found"),
        ({"topic": "TestNpc"}, "invalid_reference_type"),
        (
            {
                "topic": "ExistingTopic",
                "responses": [{"response": "MissingLine", "text": "x"}],
            },
            "response_not_found",
        ),
        (
            {
                "topic": "ExistingTopic",
                "responses": [{"response": "ExistingLine1", "speaker": "TestQuest"}],
            },
            "invalid_reference_type",
        ),
        (
            {
                "topic": "ExistingTopic",
                "order": ["ExistingLine1"],
            },
            "invalid_order",
        ),
    ]
    for kwargs, code in edit_cases:
        with pytest.raises(EditingError) as exc_info:
            editing.edit_dialogue("DialogueFixture.esp", **kwargs)
        assert exc_info.value.code == code, kwargs
        assert target.read_bytes() == before
    assert len(editing.list_plans()) == before_plans
    assert len(editing.list_backups()) == before_backups


def test_automatic_master_addition_and_esl_rules(
    home: Path, workspace: Path
) -> None:
    target = workspace / "DialogueMasterFixture.esp"
    target.write_bytes(_plugin_bytes([], []))
    lookup_map = {
        "ExtQuest": {
            "origin": "DialogueMasters.esm",
            "object_id": 0x00001234,
            "signature": "QUST",
            "editor_id": "ExtQuest",
        },
        "ExtNpc": {
            "origin": "DialogueMasters.esm",
            "object_id": 0x00001235,
            "signature": "NPC_",
            "editor_id": "ExtNpc",
        },
    }

    def lookup(query: Any) -> Any:
        if isinstance(query, str) and query in lookup_map:
            return lookup_map[query]
        raise RuntimeError("not found")

    plan = editing.create_dialogue(
        "DialogueMasterFixture.esp",
        editor_id="MasterTopic",
        quest="ExtQuest",
        responses=[{"text": "Master line.", "speaker": "ExtNpc"}],
        resolve_form_id=lookup,
        lookup_record=lookup,
    )
    assert plan["ok"] is True
    assert plan["addedMasters"] == ["DialogueMasters.esm"]
    assert plan["mastersAfter"] == ["DialogueMasters.esm"]
    assert plan["formId"] == "0x01000800"
    assert plan["responses"][0]["formId"] == "0x01000801"
    applied = editing.apply_plan(plan["planId"], home=home)
    assert applied["status"] == "applied"
    dial_raw = dict(_raw_subrecords(target, 0x01000800))
    assert dial_raw[b"QNAM"] == struct.pack("<I", 0x00001234)
    line_raw = dict(_raw_subrecords(target, 0x01000801))
    assert line_raw[b"ANAM"] == struct.pack("<I", 0x00001235)

    esl = workspace / "DialogueLight.esl"
    esl.write_bytes(_plugin_bytes(["Skyrim.esm"], [], flags=0x200))
    light_plan = editing.create_dialogue(
        "DialogueLight.esl",
        editor_id="LightTopic",
        quest="TestQuest",
        responses=[{"text": "Light line."}],
        resolve_form_id=lambda query: {
            "origin": "Skyrim.esm",
            "object_id": 0x00000800,
            "signature": "QUST",
            "editor_id": "TestQuest",
        },
    )
    assert light_plan["ok"] is True
    assert light_plan["formId"] == "0x01000800"
    assert light_plan["responses"][0]["formId"] == "0x01000801"
    with pytest.raises(EditingError) as exc_info:
        editing.create_dialogue(
            "DialogueLight.esl",
            editor_id="BadLightTopic",
            quest="TestQuest",
            form_id=0x1000,
            resolve_form_id=lambda query: {
                "origin": "Skyrim.esm",
                "object_id": 0x00000800,
                "signature": "QUST",
                "editor_id": "TestQuest",
            },
        )
    assert exc_info.value.code == "light_form_id_out_of_range"


def test_mcp_dialogue_tools_registration_preview_and_apply(
    home: Path, workspace: Path, target: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import dialogue_authoring

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_dialogue_create" in tools
    assert "skyrim_dialogue_edit" in tools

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
    dialogue_authoring.register(fake, call, object(), object())
    before = target.read_bytes()

    preview = fake.tools["skyrim_dialogue_create"](
        None,
        "DialogueFixture.esp",
        editor_id="McpTopic",
        name="MCP Topic",
        quest="TestQuest",
        responses=[{"text": "MCP line.", "speaker": "TestNpc"}],
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "dialogue_create"
    assert preview["formId"] == "0x01000805"
    assert preview["responses"][0]["formId"] == "0x01000806"
    assert preview["verification"]["verified"] is True
    assert target.read_bytes() == before

    refused = fake.tools["skyrim_dialogue_create"](
        None,
        "DialogueFixture.esp",
        editor_id="BadMcpTopic",
        quest="TestNpc",
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "invalid_reference_type"
    assert target.read_bytes() == before

    applied = fake.tools["skyrim_dialogue_create"](
        None,
        "DialogueFixture.esp",
        editor_id="McpAppliedTopic",
        quest="TestQuest",
        responses=[{"text": "Applied MCP line."}],
        apply=True,
    )
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert applied["signature"] == "DIAL"
    assert applied["backupId"]
    assert target.read_bytes() != before

    edited = fake.tools["skyrim_dialogue_edit"](
        None,
        "DialogueFixture.esp",
        "McpAppliedTopic",
        name="Edited MCP Topic",
        responses=[{"editor_id": "McpAddedLine", "text": "Edited MCP line."}],
        apply=True,
    )
    assert edited["ok"] is True
    assert edited["status"] == "applied"
    assert edited["action"] == "dialogue_edit"
    assert edited["topic"]["infoCount"] == 2
