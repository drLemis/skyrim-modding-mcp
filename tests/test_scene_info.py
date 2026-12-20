"""Unit tests for the scene summary view and skyrim_scene_info tool."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp.engine import Engine, EngineError
from skyrim_modding_mcp.tool_modules import scene_info as scene_info_module


def _wstring(text: str) -> bytes:
    raw = text.encode("utf-8") + b"\x00"
    return struct.pack("<H", len(raw)) + raw


def _prop(name: str, type_id: int, value: object = None) -> bytes:
    out = _wstring(name) + bytes([type_id, 1])
    if type_id == 3:
        return out + struct.pack("<i", int(value))  # type: ignore[arg-type]
    if type_id == 2:
        return out + _wstring(str(value))
    raise AssertionError(f"unsupported test property type {type_id}")


def _script(name: str, props: list[bytes] | None = None) -> bytes:
    props = props or []
    return _wstring(name) + b"\x00" + struct.pack("<H", len(props)) + b"".join(props)


def _vmad(scripts: list[bytes], *, tail: bytes = b"") -> bytes:
    return (
        struct.pack("<HHH", 5, 2, len(scripts))
        + b"".join(scripts)
        + tail
    )


def _scen_tail(
    file_name: str,
    flags: int,
    start_end_fragments: list[tuple[str, str]],
    phase_fragments: list[tuple[int, int, str, str]],
) -> bytes:
    out = bytes([2, flags]) + _wstring(file_name)
    for script_name, fragment_name in start_end_fragments:
        out += b"\x01" + _wstring(script_name) + _wstring(fragment_name)
    out += struct.pack("<H", len(phase_fragments))
    for phase_flag, phase_index, script_name, fragment_name in phase_fragments:
        out += bytes([phase_flag]) + struct.pack("<I", phase_index)
        out += b"\x01" + _wstring(script_name) + _wstring(fragment_name)
    return out


def _sub(signature: bytes, data: bytes = b"") -> bytes:
    return signature + struct.pack("<H", len(data)) + data


def _z(text: str) -> bytes:
    return text.encode("utf-8") + b"\x00"


def _record(signature: bytes, payload: bytes, form_id: int) -> bytes:
    return (
        struct.pack("<4sIIIHHHH", signature, len(payload), 0, form_id, 0, 0, 0, 0)
        + payload
    )


def _group(label: bytes, records: list[bytes]) -> bytes:
    blob = b"".join(records)
    return b"GRUP" + struct.pack("<I", 24 + len(blob)) + label + b"\x00" * 12 + blob


def _plugin(masters: list[str], groups: list[bytes]) -> bytes:
    header_payload = b""
    for master in masters:
        header_payload += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        header_payload += _sub(b"DATA", b"\x00" * 8)
    header = (
        struct.pack(
            "<4sIIIHHHH",
            b"TES4",
            len(header_payload),
            0,
            0,
            0,
            0,
            0,
            0,
        )
        + header_payload
    )
    return header + b"".join(groups)


def _ctda(*, function: int = 0, comparison: float = 0.0) -> bytes:
    return struct.pack(
        "<B3sfH2sIIIIi",
        0,
        b"\x00\x00\x00",
        comparison,
        function,
        b"\x00\x00",
        0,
        0,
        0,
        0,
        -1,
    )


def _full_scene_record() -> bytes:
    phase_one = (
        _sub(b"HNAM")
        + _sub(b"NAM0", _z("Phase One"))
        + _sub(b"CTDA", _ctda(function=10, comparison=1.5))
        + _sub(b"NEXT")
        + _sub(b"CTDA", _ctda(function=20, comparison=2.5))
        + _sub(b"NEXT")
        + _sub(b"WNAM", struct.pack("<I", 120))
        + _sub(b"HNAM")
    )
    phase_two = (
        _sub(b"HNAM")
        + _sub(b"NAM0", _z("Phase Two"))
        + _sub(b"NEXT")
        + _sub(b"NEXT")
        + _sub(b"WNAM", struct.pack("<I", 240))
        + _sub(b"HNAM")
    )
    actor_one = (
        _sub(b"ALID", struct.pack("<I", 1))
        + _sub(b"LNAM", struct.pack("<I", 0))
        + _sub(b"DNAM", struct.pack("<I", 0x1A))
    )
    actor_two = (
        _sub(b"ALID", struct.pack("<I", 2))
        + _sub(b"LNAM", struct.pack("<I", 1))
        + _sub(b"DNAM", struct.pack("<I", 0x0A))
    )
    action_dialogue = (
        _sub(b"ANAM", struct.pack("<H", 0))
        + _sub(b"NAM0", _z("Greeting"))
        + _sub(b"ALID", struct.pack("<I", 1))
        + _sub(b"INAM", struct.pack("<I", 2))
        + _sub(b"FNAM", struct.pack("<I", 0))
        + _sub(b"SNAM", struct.pack("<I", 0))
        + _sub(b"ENAM", struct.pack("<I", 1))
        + _sub(b"DATA", struct.pack("<I", 0x01000999))
        + _sub(b"HTID", struct.pack("<I", 2))
        + _sub(b"DMAX", struct.pack("<f", 3.0))
        + _sub(b"DMIN", struct.pack("<f", 1.0))
        + _sub(b"DEMO", struct.pack("<I", 0))
        + _sub(b"DEVA", struct.pack("<I", 50))
        + _sub(b"ANAM")
    )
    action_package = (
        _sub(b"ANAM", struct.pack("<H", 1))
        + _sub(b"NAM0", _z("Walk"))
        + _sub(b"ALID", struct.pack("<I", 2))
        + _sub(b"INAM", struct.pack("<I", 0))
        + _sub(b"FNAM", struct.pack("<I", 0))
        + _sub(b"SNAM", struct.pack("<I", 0))
        + _sub(b"ENAM", struct.pack("<I", 1))
        + _sub(b"PNAM", struct.pack("<I", 0x01000888))
        + _sub(b"ANAM")
    )
    action_timer = (
        _sub(b"ANAM", struct.pack("<H", 2))
        + _sub(b"NAM0", _z("Wait"))
        + _sub(b"ALID", struct.pack("<I", 1))
        + _sub(b"INAM", struct.pack("<I", 3))
        + _sub(b"FNAM", struct.pack("<I", 0))
        + _sub(b"SNAM", struct.pack("<I", 1))
        + _sub(b"ENAM", struct.pack("<I", 1))
        + _sub(b"SNAM", struct.pack("<f", 2.5))
        + _sub(b"ANAM")
    )
    vmrad = _vmad(
        [_script("SceneScript", [_prop("Counter", 3, 7)])],
        tail=_scen_tail(
            "SF_FullScene_01000804",
            0x3,
            [
                ("SF_FullScene_01000804", "Fragment_Begin"),
                ("SF_FullScene_01000804", "Fragment_End"),
            ],
            [
                (0x1, 0, "SF_FullScene_01000804", "Fragment_Phase0Start"),
                (0x2, 0, "SF_FullScene_01000804", "Fragment_Phase0Done"),
                (0x1, 1, "SF_FullScene_01000804", "Fragment_Phase1Start"),
            ],
        ),
    )
    payload = (
        _sub(b"EDID", _z("FullScene"))
        + _sub(b"VMAD", vmrad)
        + _sub(b"FNAM", struct.pack("<I", 1))
        + phase_one
        + phase_two
        + actor_one
        + actor_two
        + action_dialogue
        + action_package
        + action_timer
        + _sub(b"PNAM", struct.pack("<I", 0x01000001))
        + _sub(b"INAM", struct.pack("<I", 3))
        + _sub(b"VNAM", struct.pack("<IIII", 0, 0, 0, 0))
        + _sub(b"CTDA", _ctda(function=30, comparison=3.5))
    )
    return _record(b"SCEN", payload, 0x01000804)


def _make_scene_plugin(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    empty_scene = _record(
        b"SCEN",
        _sub(b"EDID", _z("EmptyScene")),
        0x01000805,
    )
    quest = _record(
        b"QUST",
        _sub(b"EDID", _z("TestSceneQuest")) + _sub(b"FULL", _z("Test Scene Quest")),
        0x01000001,
    )
    topic = _record(
        b"DIAL",
        _sub(b"EDID", _z("TestSceneTopic")) + _sub(b"FULL", _z("Test Scene Topic")),
        0x01000999,
    )
    package = _record(
        b"PACK",
        _sub(b"EDID", _z("TestScenePackage")),
        0x01000888,
    )
    test_esp = _plugin(
        ["Skyrim.esm"],
        [
            _group(b"SCEN", [_full_scene_record(), empty_scene]),
            _group(b"QUST", [quest]),
            _group(b"DIAL", [topic]),
            _group(b"PACK", [package]),
        ],
    )
    (data_dir / "Test.esp").write_bytes(test_esp)


@pytest.fixture()
def scene_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    game_dir = tmp_path / "Skyrim Special Edition"
    _make_scene_plugin(game_dir / "Data")
    engine = Engine()
    try:
        result = engine.configure(game_dir=str(game_dir), wait_seconds=10)
        assert result["index_ready"] is True
        yield engine
    finally:
        engine.shutdown()


def test_scene_info_multiple_phases_actions_and_fragments(scene_engine: Engine) -> None:
    result = scene_engine.scene_info("FullScene")

    assert result["ok"] is True
    assert result["signature"] == "SCEN"
    assert result["editorId"] == "FullScene"
    assert result["schemaDecoded"] is True
    assert result["flags"] == {"raw": 1, "flags": ["Begin on Quest Start"]}
    assert result["quest"]["signature"] == "QUST"
    assert result["quest"]["editorId"] == "TestSceneQuest"
    assert result["quest"]["name"] == "Test Scene Quest"
    assert result["lastActionIndex"] == 3
    assert result["actorBehaviorSettings"] == {
        "Death": {"value": 0, "name": "Set All Normal"},
        "Combat": {"value": 0, "name": "Set All Normal"},
        "Dialogue": {"value": 0, "name": "Set All Normal"},
        "Observe Combat": {"value": 0, "name": "Set All Normal"},
    }

    assert [actor["actorId"] for actor in result["actors"]] == [1, 2]
    assert result["actors"][0]["flags"] == {"raw": 0, "flags": []}
    assert result["actors"][0]["behaviourFlags"] == {
        "raw": 0x1A,
        "flags": ["Death End", "Combat End", "Dialogue Pause"],
    }
    assert result["actors"][1]["flags"] == {
        "raw": 1,
        "flags": ["No Player Activation"],
    }

    phases = result["phases"]
    assert [phase["index"] for phase in phases] == [0, 1]
    assert [phase["name"] for phase in phases] == ["Phase One", "Phase Two"]
    assert [phase["editorWidth"] for phase in phases] == [120, 240]
    assert phases[0]["startConditions"][0]["function"] == 10
    assert phases[0]["startConditions"][0]["comparisonValue"] == 1.5
    assert phases[0]["completionConditions"][0]["function"] == 20
    assert phases[0]["completionConditions"][0]["comparisonValue"] == 2.5
    assert phases[1]["startConditions"] == []
    assert phases[1]["completionConditions"] == []

    actions = result["actions"]
    assert [action["order"] for action in actions] == [0, 1, 2]
    assert [action["index"] for action in actions] == [2, 0, 3]
    assert [action["type"] for action in actions] == [
        "Dialogue",
        "Package",
        "Timer",
    ]
    assert [action["name"] for action in actions] == ["Greeting", "Walk", "Wait"]
    assert [action["startPhase"] for action in actions] == [0, 0, 1]
    assert [action["endPhase"] for action in actions] == [1, 1, 1]
    assert actions[0]["actorId"] == 1
    assert actions[0]["headtrackActorId"] == 2
    assert actions[0]["loopingMax"] == 3.0
    assert actions[0]["loopingMin"] == 1.0
    assert actions[0]["emotionType"] == "Neutral"
    assert actions[0]["emotionValue"] == 50
    assert actions[0]["topic"]["signature"] == "DIAL"
    assert actions[0]["topic"]["editorId"] == "TestSceneTopic"
    assert actions[1]["packages"][0]["editorId"] == "TestScenePackage"
    assert actions[2]["durationSeconds"] == 2.5

    assert len(result["conditions"]) == 1
    assert result["conditions"][0]["function"] == 30
    assert result["conditions"][0]["comparisonValue"] == 3.5
    assert result["conditions"][0]["runOn"] == "Subject"

    assert [script["name"] for script in result["scripts"]] == ["SceneScript"]
    assert result["scripts"][0]["properties"][0]["name"] == "Counter"
    assert result["scripts"][0]["properties"][0]["value"] == 7
    assert result["fragmentFile"] == "SF_FullScene_01000804"
    assert result["fragmentVersion"] == 2
    assert result["fragmentFlags"] == 3
    assert [fragment["kind"] for fragment in result["sceneFragments"]] == [
        "begin",
        "end",
    ]
    assert [fragment["kind"] for fragment in result["phaseFragments"]] == [
        "phase",
        "phase",
        "phase",
    ]
    assert [fragment["index"] for fragment in result["phaseFragments"]] == [0, 0, 1]
    assert result["phaseFragments"][2]["fragmentName"] == "Fragment_Phase1Start"
    assert result["actionFragments"] == []
    assert len(result["fragments"]) == 5


def test_scene_info_accepts_editorid_and_formid(scene_engine: Engine) -> None:
    by_editor = scene_engine.scene_info("FullScene")
    by_form = scene_engine.scene_info(by_editor["refId"])

    assert by_form["ok"] is True
    assert by_form["editorId"] == "FullScene"
    assert by_form["refId"] == by_editor["refId"]
    assert by_form["match"] == "formid"


def test_scene_info_empty_scene_has_explicit_empty_sections(
    scene_engine: Engine,
) -> None:
    result = scene_engine.scene_info("EmptyScene")

    assert result["ok"] is True
    assert result["editorId"] == "EmptyScene"
    assert result["schemaDecoded"] is True
    assert result["flags"] is None
    assert result["quest"] is None
    assert result["lastActionIndex"] is None
    assert result["actorBehaviorSettings"] is None
    assert result["actors"] == []
    assert result["phases"] == []
    assert result["actions"] == []
    assert result["conditions"] == []
    assert result["scripts"] == []
    assert result["fragments"] == []
    assert result["fragmentFile"] is None
    assert result["fragmentVersion"] is None
    assert result["fragmentFlags"] is None
    assert result["sceneFragments"] == []
    assert result["phaseFragments"] == []
    assert result["actionFragments"] == []


def test_scene_info_rejects_non_scene_record(scene_engine: Engine) -> None:
    with pytest.raises(EngineError, match="requires a SCEN record"):
        scene_engine.scene_info("TestSceneQuest")


class _FakeMCP:
    def __init__(self) -> None:
        self.tool_obj: Any = None

    def tool(self, annotations: Any = None):
        def decorator(fn: Any) -> Any:
            self.tool_obj = fn
            return fn

        return decorator


def test_scene_info_tool_module_registers_skyrim_scene_info() -> None:
    fake_mcp = _FakeMCP()

    class FakeEngine:
        def scene_info(self, query: str, plugin: str | None = None) -> dict:
            return {"query": query, "plugin": plugin}

    scene_info_module.register(
        fake_mcp,
        lambda ctx, fn: fn(FakeEngine()),
        "RO",
        "MUT",
    )
    tool = fake_mcp.tool_obj
    assert tool.__name__ == "skyrim_scene_info"
    assert tool(None, "FullScene", plugin="Test.esp") == {
        "query": "FullScene",
        "plugin": "Test.esp",
    }
