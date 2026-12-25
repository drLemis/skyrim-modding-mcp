"""Tests for scene authoring: SCEN records, actors, phases, actions, VMAD."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import EditingError
from skyrim_modding_mcp.editing import scenes as scene_authoring
from skyrim_modding_mcp.tool_modules import scene_authoring as scene_authoring_tool
from skyrim_modding_mcp.vmad import parse_vmad

TEST_QUEST = 0x01000800
TEST_NPC = 0x01000802
TEST_REF = 0x01000803
TEST_TOPIC = 0x01000999
TEST_RESPONSE = 0x01000998
TEST_PACKAGE = 0x01000888
TEST_SCENE = 0x0100080A


def _sub(signature: bytes, payload: bytes = b"") -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


def _z(text: str) -> bytes:
    return text.encode("cp1252") + b"\x00"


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
    return _record(signature, form_id, _sub(b"EDID", _z(editor_id)))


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


def _plugin_bytes(masters: list[str], groups: list[bytes], *, flags: int = 0) -> bytes:
    body = b"".join(groups)
    record_count = _count_records(body)
    subrecords = _sub(b"HEDR", struct.pack("<fII", 1.71, record_count, 0x1000))
    for master in masters:
        subrecords += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        subrecords += _sub(b"DATA", b"\x00" * 8)
    subrecords += _sub(b"SNAM", b"Synthetic scene plugin\x00")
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


def _quest_payload() -> bytes:
    dnam = struct.pack("<HBB4sI", 0x0011, 50, 0, b"\x00" * 4, 0)
    aliases = (
        _sub(b"ALST", struct.pack("<I", 0))
        + _sub(b"ALID", _z("Hero"))
        + _sub(b"ALFR", struct.pack("<I", TEST_REF))
        + _sub(b"ALED")
        + _sub(b"ALST", struct.pack("<I", 1))
        + _sub(b"ALID", _z("Guard"))
        + _sub(b"ALUA", struct.pack("<I", TEST_NPC))
        + _sub(b"ALED")
        + _sub(b"ALST", struct.pack("<I", 2))
        + _sub(b"ALID", _z("Guide"))
        + _sub(b"ALED")
    )
    return (
        _sub(b"EDID", _z("SceneQuest"))
        + _sub(b"FULL", _z("Scene Quest"))
        + _sub(b"DNAM", dnam)
        + aliases
        + _sub(b"ANAM", struct.pack("<I", 3))
    )


def _existing_scene_record() -> bytes:
    phase = (
        _sub(b"HNAM")
        + _sub(b"NAM0", _z("Existing Phase"))
        + _sub(b"NEXT")
        + _sub(b"NEXT")
        + _sub(b"WNAM", struct.pack("<I", 100))
        + _sub(b"HNAM")
    )
    actor = (
        _sub(b"ALID", struct.pack("<I", 0))
        + _sub(b"LNAM", struct.pack("<I", 0))
        + _sub(b"DNAM", struct.pack("<I", 0))
    )
    action = (
        _sub(b"ANAM", struct.pack("<H", 0))
        + _sub(b"NAM0", _z("Existing Action"))
        + _sub(b"ALID", struct.pack("<i", 0))
        + _sub(b"INAM", struct.pack("<I", 0))
        + _sub(b"FNAM", struct.pack("<I", 0))
        + _sub(b"SNAM", struct.pack("<I", 0))
        + _sub(b"ENAM", struct.pack("<I", 0))
        + _sub(b"DATA", struct.pack("<I", TEST_TOPIC))
        + _sub(b"ANAM")
    )
    payload = (
        _sub(b"EDID", _z("ExistingScene"))
        + _sub(b"FNAM", struct.pack("<I", 0))
        + phase
        + actor
        + action
        + _sub(b"NEXT")
        + _sub(b"PNAM", struct.pack("<I", TEST_QUEST))
        + _sub(b"INAM", struct.pack("<I", 0))
        + _sub(b"VNAM", struct.pack("<IIII", 0, 0, 0, 0))
    )
    return _record(b"SCEN", TEST_SCENE, payload)


def _fixture_groups() -> list[bytes]:
    return [
        _group(b"QUST", [_record(b"QUST", TEST_QUEST, _quest_payload())]),
        _group(b"NPC_", [_simple(b"NPC_", TEST_NPC, "TestNpc")]),
        _group(b"REFR", [_simple(b"REFR", TEST_REF, "TestRef")]),
        _group(
            b"DIAL",
            [
                _simple(b"DIAL", TEST_TOPIC, "TestTopic"),
                _group(
                    struct.pack("<I", TEST_TOPIC),
                    [_simple(b"INFO", TEST_RESPONSE, "TestResponse")],
                    group_type=7,
                ),
            ],
        ),
        _group(b"PACK", [_simple(b"PACK", TEST_PACKAGE, "TestPackage")]),
        _group(b"SCEN", [_existing_scene_record()]),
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
    path = workspace / "SceneFixture.esp"
    path.write_bytes(_plugin_bytes(["Skyrim.esm"], _fixture_groups()))
    return path


def test_scene_create_preview_apply_and_reopen(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    arguments: dict[str, Any] = {
        "editor_id": "NewScene",
        "flags": ["Begin on Quest Start", "Show All Text"],
        "quest": "SceneQuest",
        "actors": [
            {
                "alias": "Hero",
                "flags": ["Optional"],
                "behaviour_flags": ["Death End", "Combat End"],
            },
            {"npc": "TestNpc", "flags": 0},
            {"actor_id": 5, "flags": ["No Player Activation"]},
        ],
        "phases": [
            {
                "name": "Start",
                "editor_width": 120,
                "start_conditions": [
                    {
                        "operator": "==",
                        "comparisonValue": 1.0,
                        "function": 10,
                        "parameter1": 0,
                        "reference": "TestRef",
                    }
                ],
                "completion_conditions": [
                    {
                        "operator": "==",
                        "comparisonValue": 2.0,
                        "function": 12,
                        "parameter1": 0,
                    }
                ],
            },
            {"name": "Done", "editor_width": 240},
        ],
        "actions": [
            {
                "type": "Dialogue",
                "name": "Greet",
                "actor": "Hero",
                "start_phase": 0,
                "end_phase": 0,
                "topic": "TestTopic",
                "headtrack_actor_id": 1,
                "looping_max": 3.0,
                "looping_min": 1.0,
                "emotion_type": "Happy",
                "emotion_value": 70,
            },
            {
                "type": "Dialogue",
                "name": "Reply",
                "actor": 1,
                "start_phase": 0,
                "end_phase": 1,
                "response": "TestResponse",
            },
            {
                "type": "Package",
                "name": "Walk",
                "actor": 5,
                "start_phase": 1,
                "end_phase": 1,
                "packages": ["TestPackage"],
            },
            {
                "type": "Timer",
                "name": "Wait",
                "actor": 0,
                "start_phase": 1,
                "end_phase": 1,
                "duration_seconds": 2.5,
            },
        ],
        "conditions": [
            {
                "operator": "==",
                "comparisonValue": 3.0,
                "function": 14,
                "parameter1": 1,
            }
        ],
        "actor_behavior_settings": {
            "death": "Set All Normal",
            "combat": 0,
            "dialogue": "Set All Pause",
            "observe_combat": "Don't Set All",
        },
        "scripts": [
            {
                "name": "SceneScript",
                "properties": [
                    {"name": "Counter", "type": "Int", "value": 7}
                ],
            }
        ],
        "fragments": [
            {
                "kind": "begin",
                "scriptName": "SF_NewScene",
                "fragmentName": "Fragment_Begin",
            },
            {
                "kind": "end",
                "scriptName": "SF_NewScene",
                "fragmentName": "Fragment_End",
            },
            {
                "kind": "phase",
                "phase": 0,
                "phaseFlag": 1,
                "scriptName": "SF_NewScene",
                "fragmentName": "Fragment_Phase0Start",
            },
            {
                "kind": "phase",
                "phase": 1,
                "phaseFlag": 2,
                "scriptName": "SF_NewScene",
                "fragmentName": "Fragment_Phase1Done",
            },
        ],
        "fragment_file": "SF_NewScene_0100080B",
        "symbol": "$scene",
    }

    preview = editing.create_scene("SceneFixture.esp", **arguments)
    assert preview["status"] == "pending"
    assert preview["planId"]
    assert target.read_bytes() == before
    assert preview["scene"]["editorId"] == "NewScene"
    assert preview["scene"]["flags"] == 0x05
    assert preview["scene"]["quest"]["editorId"] == "SceneQuest"
    assert preview["scene"]["lastActionIndex"] == 3
    assert [actor["actorId"] for actor in preview["actors"]] == [0, 1, 5]
    assert preview["actors"][0]["link"]["aliasName"] == "Hero"
    assert preview["actors"][1]["link"]["npc"]["editorId"] == "TestNpc"
    assert [phase["name"] for phase in preview["phases"]] == ["Start", "Done"]
    assert [action["index"] for action in preview["actions"]] == [0, 1, 2, 3]
    assert preview["actions"][0]["topic"]["editorId"] == "TestTopic"
    assert preview["actions"][1]["topic"]["editorId"] == "TestTopic"
    assert preview["actions"][1]["response"]["editorId"] == "TestResponse"
    assert preview["actions"][2]["packages"][0]["editorId"] == "TestPackage"
    assert preview["actions"][3]["durationSeconds"] == 2.5
    assert preview["verification"]["verified"] is True
    assert preview["verification"]["bethkitDecoded"] is True
    assert preview["verification"]["vmad"]["scripts"][0]["name"] == "SceneScript"
    assert [
        item["fragmentName"]
        for item in preview["verification"]["vmad"]["phaseFragments"]
    ] == ["Fragment_Phase0Start", "Fragment_Phase1Done"]
    assert any(
        entry["symbol"] == "$scene"
        for entry in preview["symbolicReferences"]
    )

    applied_args = {key: value for key, value in arguments.items() if key != "symbol"}
    applied = editing.create_scene(
        "SceneFixture.esp", apply=True, **applied_args
    )
    assert applied["status"] == "applied"
    assert target.read_bytes() != before
    scene_raw = applied["rawFormId"]
    raw = _raw_subrecords(target, scene_raw)
    signatures = [signature for signature, _ in raw]
    assert signatures[0] == b"EDID"
    assert signatures[1] == b"VMAD"
    assert signatures[2] == b"FNAM"
    assert raw[2][1] == struct.pack("<I", 0x05)
    assert signatures.count(b"HNAM") == 4
    assert signatures.count(b"NEXT") == 5
    assert signatures.count(b"ANAM") == 8

    # Reopen with bethkit and inspect decoded subrecords and VMAD.
    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        reopened = plugin.find_record(scene_raw)
        assert reopened is not None
        assert bytes(reopened.signature) == b"SCEN"
        vmad_sub = reopened.find_subrecord(b"VMAD")
        assert vmad_sub is not None
        parsed_vmad = parse_vmad(bytes(vmad_sub.raw_bytes), record_type="SCEN")
        assert [script["name"] for script in parsed_vmad["scripts"]] == [
            "SceneScript"
        ]
        assert parsed_vmad["fragments"]["fileName"] == "SF_NewScene_0100080B"

    # Verify order, indices, conditions, links, and fragments through the
    # module parser and the verification report.
    parsed_plugin = editing.parse_plugin_bytes(target.read_bytes(), name="SceneFixture.esp")
    found = next(
        record
        for record in __import__(
            "skyrim_modding_mcp.editing.records", fromlist=["_iter_records"]
        )._iter_records(parsed_plugin.children)
        if record.form_id == scene_raw and record.signature == b"SCEN"
    )
    model = scene_authoring._parse_scene_record(
        found, masters=["Skyrim.esm"], target_name="SceneFixture.esp"
    )
    assert model["editorId"] == "NewScene"
    assert model["flags"] == 0x05
    assert model["questRaw"] == TEST_QUEST
    assert model["lastActionIndex"] == 3
    assert model["behaviorSettings"] == [0, 0, 1, 3]
    assert [actor["actorId"] for actor in model["actors"]] == [0, 1, 5]
    assert model["actors"][0]["flags"] == 2
    assert model["actors"][0]["behaviourFlags"] == 0x0A
    assert [phase["name"] for phase in model["phases"]] == ["Start", "Done"]
    assert [phase["editorWidth"] for phase in model["phases"]] == [120, 240]
    assert len(model["phases"][0]["startConditions"]) == 1
    assert len(model["phases"][0]["completionConditions"]) == 1
    assert len(model["conditions"]) == 1
    assert [action["type"] for action in model["actions"]] == [
        "Dialogue",
        "Dialogue",
        "Package",
        "Timer",
    ]
    assert [action["index"] for action in model["actions"]] == [0, 1, 2, 3]
    assert [action["actorId"] for action in model["actions"]] == [0, 1, 5, 0]
    assert [action["startPhase"] for action in model["actions"]] == [0, 0, 1, 1]
    assert [action["endPhase"] for action in model["actions"]] == [0, 1, 1, 1]
    assert [action["topicRaw"] for action in model["actions"][:2]] == [
        TEST_TOPIC,
        TEST_TOPIC,
    ]
    assert model["actions"][0]["headtrackActorId"] == 1
    assert model["actions"][0]["loopingMax"] == 3.0
    assert model["actions"][0]["loopingMin"] == 1.0
    assert model["actions"][0]["emotionType"] == 5
    assert model["actions"][0]["emotionValue"] == 70
    assert model["actions"][1]["name"] == "Reply"
    assert model["actions"][2]["packageRaws"] == [TEST_PACKAGE]
    assert model["actions"][3]["durationSeconds"] == 2.5
    assert applied["verification"]["actions"][1]["index"] == 1
    assert applied["verification"]["scene"]["lastActionIndex"] == 3


def test_scene_edit_preserves_order_and_updates_links(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    preview = editing.edit_scene(
        "SceneFixture.esp",
        "ExistingScene",
        flags=["Stop Quest on End"],
        actors=[
            {"existing": 0, "flags": ["Optional"]},
            {"alias": "Guide", "behaviour_flags": ["Dialogue End"]},
        ],
        phases=[
            {"index": 0, "name": "Existing Phase Updated", "editor_width": 150},
            {"new": True, "name": "Added Phase", "editor_width": 200},
        ],
        actions=[
            {
                "existing": 0,
                "name": "Existing Action Updated",
                "actor": "Guide",
                "end_phase": 1,
            },
            {
                "new": True,
                "type": "Dialogue",
                "name": "Added Action",
                "actor": 0,
                "start_phase": 0,
                "end_phase": 1,
                "topic": "TestTopic",
                "response": "TestResponse",
            },
        ],
        order_actions=[1, 0],
        actor_behavior_settings={"death": "Set All End", "combat": "Set All Pause"},
        fragments=[
            {
                "kind": "phase",
                "phase": 1,
                "phaseFlag": 2,
                "scriptName": "SF_ExistingScene",
                "fragmentName": "Fragment_Phase1Done",
            }
        ],
        fragment_file="SF_ExistingScene",
        symbol="$editedScene",
    )
    assert preview["status"] == "pending"
    assert target.read_bytes() == before
    assert [actor["actorId"] for actor in preview["actors"]] == [0, 2]
    assert preview["actors"][0]["flags"] == 2
    assert preview["actors"][0]["link"]["via"] == "preserved"
    assert preview["actors"][1]["link"]["aliasName"] == "Guide"
    assert preview["actors"][1]["behaviourFlags"] == 0x20
    assert [phase["name"] for phase in preview["phases"]] == [
        "Existing Phase Updated",
        "Added Phase",
    ]
    assert [phase["editorWidth"] for phase in preview["phases"]] == [150, 200]
    assert [action["index"] for action in preview["actions"]] == [1, 0]
    assert [action["name"] for action in preview["actions"]] == [
        "Added Action",
        "Existing Action Updated",
    ]
    assert preview["actions"][0]["topic"]["formId"] == f"0x{TEST_TOPIC:08X}"
    assert preview["actions"][0]["response"]["editorId"] == "TestResponse"
    assert preview["actions"][1]["topic"]["formId"] == f"0x{TEST_TOPIC:08X}"
    assert preview["actions"][1]["actorId"] == 2
    assert preview["actions"][1]["endPhase"] == 1
    assert preview["scene"]["lastActionIndex"] == 0
    assert preview["scene"]["flags"] == 0x02
    assert preview["verification"]["vmad"]["phaseFragments"][0]["fragmentName"] == (
        "Fragment_Phase1Done"
    )

    applied = editing.edit_scene(
        "SceneFixture.esp",
        "ExistingScene",
        apply=True,
        flags=["Stop Quest on End"],
        actors=[
            {"existing": 0, "flags": ["Optional"]},
            {"alias": "Guide", "behaviour_flags": ["Dialogue End"]},
        ],
        phases=[
            {"index": 0, "name": "Existing Phase Updated", "editor_width": 150},
            {"new": True, "name": "Added Phase", "editor_width": 200},
        ],
        actions=[
            {
                "existing": 0,
                "name": "Existing Action Updated",
                "actor": "Guide",
                "end_phase": 1,
            },
            {
                "new": True,
                "type": "Dialogue",
                "name": "Added Action",
                "actor": 0,
                "start_phase": 0,
                "end_phase": 1,
                "topic": "TestTopic",
                "response": "TestResponse",
            },
        ],
        order_actions=[1, 0],
        actor_behavior_settings={"death": "Set All End", "combat": "Set All Pause"},
        fragments=[
            {
                "kind": "phase",
                "phase": 1,
                "phaseFlag": 2,
                "scriptName": "SF_ExistingScene",
                "fragmentName": "Fragment_Phase1Done",
            }
        ],
        fragment_file="SF_ExistingScene",
    )
    assert applied["status"] == "applied"
    assert target.read_bytes() != before
    raw = _raw_subrecords(target, TEST_SCENE)
    by_sig: dict[bytes, list[bytes]] = {}
    for signature, payload in raw:
        by_sig.setdefault(signature, []).append(payload)
    assert by_sig[b"FNAM"] == [
        struct.pack("<I", 0x02),
        struct.pack("<I", 0),
        struct.pack("<I", 0),
    ]
    # Action INAM values appear in list order, then the top-level last index.
    assert by_sig[b"INAM"] == [struct.pack("<I", 1), struct.pack("<I", 0), struct.pack("<I", 0)]
    assert [payload for payload in by_sig[b"NAM0"]] == [
        _z("Existing Phase Updated"),
        _z("Added Phase"),
        _z("Added Action"),
        _z("Existing Action Updated"),
    ]
    assert by_sig[b"ALID"] == [
        struct.pack("<I", 0),
        struct.pack("<I", 2),
        struct.pack("<i", 0),
        struct.pack("<i", 2),
    ]
    assert by_sig[b"VNAM"] == [struct.pack("<IIII", 2, 1, 0, 0)]
    assert applied["verification"]["scene"]["actorCount"] == 2
    assert applied["verification"]["scene"]["phaseCount"] == 2
    assert applied["verification"]["scene"]["actionCount"] == 2
    assert applied["verification"]["scene"]["lastActionIndex"] == 0
    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        reopened = plugin.find_record(TEST_SCENE)
        assert reopened is not None
        vmad_sub = reopened.find_subrecord(b"VMAD")
        assert vmad_sub is not None
        parsed = parse_vmad(bytes(vmad_sub.raw_bytes), record_type="SCEN")
        assert parsed["fragments"]["fileName"] == "SF_ExistingScene"
        assert parsed["fragments"]["fragments"][0]["kind"] == "phase"
        assert parsed["fragments"]["fragments"][0]["index"] == 1
        assert parsed["fragments"]["fragments"][0]["phaseFlag"] == 2


def test_scene_edit_update_existing_action_topic_and_remove_action(
    home: Path, workspace: Path, target: Path
) -> None:
    preview = editing.edit_scene(
        "SceneFixture.esp",
        "ExistingScene",
        actions=[
            {"existing": "Existing Action", "topic": "TestResponse"},
            {
                "new": True,
                "type": "Timer",
                "name": "Pause",
                "actor": 0,
                "duration_seconds": 1.5,
            },
        ],
    )
    assert preview["status"] == "pending"
    assert preview["actions"][0]["topic"]["editorId"] == "TestTopic"
    assert preview["actions"][0]["response"]["editorId"] == "TestResponse"
    assert preview["actions"][1]["type"] == "Timer"
    assert preview["scene"]["lastActionIndex"] == 1

    applied = editing.edit_scene(
        "SceneFixture.esp",
        TEST_SCENE,
        apply=True,
        actions=[
            {"existing": "Existing Action", "topic": "TestResponse"},
            {
                "new": True,
                "type": "Timer",
                "name": "Pause",
                "actor": 0,
                "duration_seconds": 1.5,
            },
        ],
    )
    assert applied["status"] == "applied"
    model = scene_authoring._parse_scene_record(
        next(
            record
            for record in __import__(
                "skyrim_modding_mcp.editing.records", fromlist=["_iter_records"]
            )._iter_records(
                editing.parse_plugin_bytes(target.read_bytes(), name="SceneFixture.esp").children
            )
            if record.form_id == TEST_SCENE and record.signature == b"SCEN"
        ),
        masters=["Skyrim.esm"],
        target_name="SceneFixture.esp",
    )
    assert model["actions"][0]["topicRaw"] == TEST_TOPIC
    assert model["actions"][1]["durationSeconds"] == 1.5
    assert model["lastActionIndex"] == 1

    removed = editing.edit_scene(
        "SceneFixture.esp",
        "ExistingScene",
        apply=True,
        remove_actions=["Pause"],
        order_actions=[0],
    )
    assert removed["status"] == "applied"
    assert removed["scene"]["lastActionIndex"] == 0
    assert [action["name"] for action in removed["actions"]] == [
        "Existing Action"
    ]


def _assert_invalid_create(target: Path, **kwargs: Any) -> None:
    before = target.read_bytes()
    with pytest.raises(EditingError):
        editing.create_scene("SceneFixture.esp", **kwargs)
    assert target.read_bytes() == before


def test_scene_create_rejects_invalid_links_before_writing(
    home: Path, workspace: Path, target: Path
) -> None:
    base: dict[str, Any] = {
        "editor_id": "BrokenScene",
        "quest": "SceneQuest",
        "phases": [{"name": "Only Phase"}],
        "actors": [{"alias": "Hero"}],
    }
    _assert_invalid_create(
        target, **{**base, "actors": [{"alias": "MissingAlias"}]}
    )
    _assert_invalid_create(target, **{**base, "actors": [{"npc": "TestTopic"}]})
    _assert_invalid_create(target, **{**base, "quest": "TestTopic"})
    _assert_invalid_create(
        target,
        **{
            **base,
            "actions": [
                {
                    "type": "Dialogue",
                    "name": "NoTopic",
                    "actor": "Hero",
                    "start_phase": 0,
                    "end_phase": 0,
                }
            ],
        },
    )
    _assert_invalid_create(
        target,
        **{
            **base,
            "actions": [
                {
                    "type": "Dialogue",
                    "name": "BadTopic",
                    "actor": "Hero",
                    "start_phase": 0,
                    "end_phase": 0,
                    "topic": "TestNpc",
                }
            ],
        },
    )
    _assert_invalid_create(
        target,
        **{
            **base,
            "actions": [
                {
                    "type": "Dialogue",
                    "name": "BadResponse",
                    "actor": "Hero",
                    "start_phase": 0,
                    "end_phase": 0,
                    "response": "TestTopic",
                }
            ],
        },
    )
    _assert_invalid_create(
        target,
        **{
            **base,
            "actions": [
                {
                    "type": "Dialogue",
                    "name": "BadActor",
                    "actor": 9,
                    "start_phase": 0,
                    "end_phase": 0,
                    "topic": "TestTopic",
                }
            ],
        },
    )
    _assert_invalid_create(
        target,
        **{
            **base,
            "actions": [
                {
                    "type": "Dialogue",
                    "name": "BadPhase",
                    "actor": "Hero",
                    "start_phase": 5,
                    "end_phase": 0,
                    "topic": "TestTopic",
                }
            ],
        },
    )
    _assert_invalid_create(
        target,
        **{**base, "fragments": [
            {
                "kind": "phase",
                "phase": 4,
                "scriptName": "SF_Bad",
                "fragmentName": "Bad",
            }
        ]},
    )
    _assert_invalid_create(
        target,
        **{
            **base,
            "actions": [
                {"type": "Dialogue", "name": "A", "actor": "Hero", "index": 0, "topic": "TestTopic"},
                {"type": "Dialogue", "name": "B", "actor": "Hero", "index": 0, "topic": "TestTopic"},
            ],
        },
    )
    _assert_invalid_create(
        target,
        **{
            **base,
            "actions": [
                {
                    "type": "Package",
                    "name": "NoPackage",
                    "actor": "Hero",
                    "start_phase": 0,
                    "end_phase": 0,
                }
            ],
        },
    )
    _assert_invalid_create(
        target,
        **{
            **base,
            "actions": [
                {
                    "type": "Timer",
                    "name": "NoDuration",
                    "actor": "Hero",
                    "start_phase": 0,
                    "end_phase": 0,
                }
            ],
        },
    )
    _assert_invalid_create(
        target,
        **{
            **base,
            "actions": [
                {
                    "type": "Dialogue",
                    "name": "Conditions",
                    "actor": "Hero",
                    "topic": "TestTopic",
                    "conditions": [{"function": 10}],
                }
            ],
        },
    )


def test_scene_edit_rejects_invalid_links_before_writing(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    cases = [
        {"scene": "MissingScene"},
        {"scene": "ExistingScene", "phases": [{"index": 3, "name": "Bad"}]},
        {"scene": "ExistingScene", "actors": [{"alias": "MissingAlias"}]},
        {
            "scene": "ExistingScene",
            "actions": [{"existing": 0, "topic": "TestNpc"}],
        },
        {"scene": "ExistingScene", "remove_actors": [0]},
        {"scene": "ExistingScene", "order_actions": [0, 1]},
        {
            "scene": "ExistingScene",
            "phases": [{"new": True, "name": "Two"}],
            "fragments": [
                {
                    "kind": "phase",
                    "phase": 3,
                    "scriptName": "SF_Bad",
                    "fragmentName": "Bad",
                }
            ],
        },
    ]
    for case in cases:
        kwargs = dict(case)
        scene = kwargs.pop("scene")
        with pytest.raises(EditingError):
            editing.edit_scene("SceneFixture.esp", scene, **kwargs)
        assert target.read_bytes() == before


def test_scene_create_in_existing_plan_uses_quest_symbol_and_alias(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    quest_plan = editing.create_quest(
        "SceneFixture.esp",
        editor_id="PlanQuest",
        aliases=[{"alias": 1, "name": "PlanHero", "flags": ["Optional"]}],
        symbol="$planQuest",
    )
    assert quest_plan["status"] == "pending"
    assert target.read_bytes() == before
    scene_plan = editing.create_scene(
        "SceneFixture.esp",
        editor_id="PlanScene",
        quest="$planQuest",
        actors=[{"alias": "PlanHero"}],
        phases=[{"name": "Only Phase"}],
        actions=[
            {
                "type": "Dialogue",
                "name": "PlanLine",
                "actor": "PlanHero",
                "start_phase": 0,
                "end_phase": 0,
                "topic": "TestTopic",
            }
        ],
        plan_id=quest_plan["planId"],
        symbol="$planScene",
    )
    assert scene_plan["status"] == "pending"
    assert scene_plan["scene"]["quest"]["symbol"] == "$planQuest"
    assert scene_plan["actors"][0]["actorId"] == 1
    assert scene_plan["actors"][0]["link"]["aliasName"] == "PlanHero"
    assert target.read_bytes() == before
    assert any(
        entry["symbol"] == "$planScene" for entry in scene_plan["symbolicReferences"]
    )
    applied = editing.apply_plan(scene_plan["planId"], home=home)
    assert applied["status"] == "applied"
    assert target.read_bytes() != before


class _FakeMCP:
    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self, annotations: Any = None):
        def decorator(fn: Any) -> Any:
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def test_scene_authoring_tool_module_registers_tools() -> None:
    fake_mcp = _FakeMCP()

    class FakeEngine:
        lock = None

        def _resolve_identity(self, query: Any) -> Any:
            return {"query": query}

    scene_authoring_tool.register(
        fake_mcp,
        lambda ctx, fn: fn(FakeEngine()),
        "RO",
        "MUT",
    )
    assert "skyrim_scene_create" in fake_mcp.tools
    assert "skyrim_scene_edit" in fake_mcp.tools
