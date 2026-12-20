"""Unit tests for dialogue topic search and response info."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

import bethkit as bk
import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp.dialogue import dialogue_info, search_dialogues
from skyrim_modding_mcp.engine import Engine, EngineError


def _sub(signature: bytes, payload: bytes) -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


def _record(signature: bytes, payload: bytes, form_id: int) -> bytes:
    return (
        struct.pack("<4sIIIHHHH", signature, len(payload), 0, form_id, 0, 0, 0, 0)
        + payload
    )


def _group(
    label: bytes, records: list[bytes], group_type: int = 0
) -> bytes:
    blob = b"".join(records)
    return (
        b"GRUP"
        + struct.pack("<I", 24 + len(blob))
        + label
        + struct.pack("<i", group_type)
        + b"\x00" * 8
        + blob
    )


def _plugin(
    masters: list[str],
    groups: list[bytes],
    *,
    localized: bool = False,
) -> bytes:
    header_payload = b""
    for master in masters:
        header_payload += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        header_payload += _sub(b"DATA", b"\x00" * 8)
    flags = 0x1 if localized else 0
    header = (
        struct.pack(
            "<4sIIIHHHH",
            b"TES4",
            len(header_payload),
            flags,
            0,
            0,
            0,
            0,
            0,
        )
        + header_payload
    )
    return header + b"".join(groups)


def _wstring(text: str) -> bytes:
    raw = text.encode("utf-8") + b"\x00"
    return struct.pack("<H", len(raw)) + raw


def _vmad_info(
    script_name: str,
    fragment_file: str | None = None,
    fragment_name: str = "Fragment_0",
) -> bytes:
    script = _wstring(script_name) + bytes([0]) + struct.pack("<H", 0)
    header = struct.pack("<HHH", 5, 2, 1) + script
    if fragment_file is None:
        return header
    tail = bytes([2, 0x1]) + _wstring(fragment_file)
    tail += b"\x01" + _wstring(fragment_file) + _wstring(fragment_name)
    return header + tail


def _dial_payload(
    editor_id: str,
    name: str,
    *,
    priority: float = 50.0,
    quest: int = 0x00001010,
    branch: int | None = None,
    topic_flags: int = 0,
    category: int = 3,
    subtype: int = 0,
    subtype_name: str = "CUST",
    info_count: int = 2,
) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    payload += _sub(b"FULL", name.encode("utf-8") + b"\x00")
    payload += _sub(b"PNAM", struct.pack("<f", priority))
    if branch is not None:
        payload += _sub(b"BNAM", struct.pack("<I", branch))
    payload += _sub(b"QNAM", struct.pack("<I", quest))
    payload += _sub(
        b"DATA", struct.pack("<BBH", topic_flags, category, subtype)
    )
    payload += _sub(b"SNAM", subtype_name.encode("ascii")[:4].ljust(4, b"\x00"))
    payload += _sub(b"TIFC", struct.pack("<I", info_count))
    return payload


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


def _ctda(
    *,
    operator: int = 0,
    comparison: float = 1.0,
    function: int = 0x48,
    parameter1: int = 0x00002000,
    parameter2: int = 0,
    run_on: int = 0,
    reference: int = 0x00002000,
    parameter3: int = -1,
) -> bytes:
    return struct.pack(
        "<B3sfH2siiIIi",
        operator,
        b"\x00" * 3,
        comparison,
        function,
        b"\x00" * 2,
        parameter1,
        parameter2,
        run_on,
        reference,
        parameter3,
    )


def _info_payload(
    editor_id: str,
    responses: list[dict[str, Any]],
    *,
    response_flags: int = 0,
    reset_hours: int = 0,
    favor_level: int = 0,
    vmad: bytes | None = None,
    conditions: list[bytes] | None = None,
) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    if vmad is not None:
        payload += _sub(b"VMAD", vmad)
    payload += _sub(
        b"ENAM", struct.pack("<HH", response_flags, reset_hours)
    )
    payload += _sub(b"CNAM", bytes([favor_level]))
    for response in responses:
        payload += _sub(
            b"TRDT",
            _trdt(
                emotion=int(response.get("emotion", 0)),
                emotion_value=int(response.get("emotion_value", 50)),
                response_number=int(response.get("response_number", 1)),
                sound=int(response.get("sound", 0)),
                flags=int(response.get("flags", 1)),
            ),
        )
        payload += _sub(
            b"NAM1",
            str(response["text"]).encode("cp1252") + b"\x00",
        )
        notes = response.get("notes")
        payload += _sub(
            b"NAM2",
            (str(notes).encode("cp1252") + b"\x00") if notes else b"\x00",
        )
        edits = response.get("edits")
        payload += _sub(
            b"NAM3",
            (str(edits).encode("cp1252") + b"\x00") if edits else b"\x00",
        )
    for condition in conditions or []:
        payload += _sub(b"CTDA", condition)
    return payload


def _build_dialogue_plugins() -> tuple[bytes, bytes]:
    skyrim_dial = _record(
        b"DIAL",
        _dial_payload("TestTopic", "Original topic name", priority=50.0),
        0x00001000,
    )
    first_info = _record(
        b"INFO",
        _info_payload(
            "TestResponseFirst",
            [
                {
                    "text": "Hello there, traveler.",
                    "notes": "warmly",
                    "emotion": 5,
                    "emotion_value": 50,
                    "response_number": 1,
                }
            ],
            response_flags=0x0004,
            reset_hours=12,
            favor_level=1,
            vmad=_vmad_info(
                "ResponseScript",
                "TIF_TestResponse_00001011",
                "Fragment_0",
            ),
            conditions=[
                _ctda(
                    operator=0,
                    comparison=1.0,
                    function=0x48,
                    parameter1=0x00002000,
                    run_on=0,
                    reference=0x00002000,
                ),
                _ctda(
                    operator=1,
                    comparison=2.5,
                    function=0x47,
                    parameter1=7,
                    run_on=1,
                    reference=0,
                ),
            ],
        ),
        0x00001011,
    )
    second_info = _record(
        b"INFO",
        _info_payload(
            "TestResponseSecond",
            [
                {
                    "text": "Goodbye, friend.",
                    "emotion": 0,
                    "emotion_value": 50,
                    "response_number": 1,
                }
            ],
        ),
        0x00001002,
    )
    info_group = _group(
        struct.pack("<I", 0x00001000),
        [first_info, second_info],
        group_type=7,
    )
    skyrim = _plugin(
        [],
        [
            _group(b"QUST", [_record(b"QUST", _sub(b"EDID", b"TestQuest\x00"), 0x1010)]),
            _group(
                b"NPC_",
                [_record(b"NPC_", _sub(b"EDID", b"TestSpeaker\x00"), 0x2000)],
            ),
            _group(b"DIAL", [skyrim_dial, info_group]),
        ],
    )

    patch_dial = _record(
        b"DIAL",
        _dial_payload(
            "TestTopic",
            "Updated topic name",
            priority=60.0,
            category=0,
            topic_flags=1,
        ),
        0x00001000,
    )
    patch_info = _record(
        b"INFO",
        _info_payload(
            "TestResponseSecond",
            [
                {
                    "text": "Goodbye again, friend.",
                    "notes": "sadly",
                    "emotion": 4,
                    "emotion_value": 60,
                    "response_number": 1,
                }
            ],
        ),
        0x00001002,
    )
    patch_group = _group(
        struct.pack("<I", 0x00001000),
        [patch_info],
        group_type=7,
    )
    patch = _plugin(
        ["Skyrim.esm"],
        [_group(b"DIAL", [patch_dial, patch_group])],
    )
    return skyrim, patch


@pytest.fixture
def dialogue_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    engines: list[Engine] = []
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    game_dir = tmp_path / "Skyrim Special Edition"
    data = game_dir / "Data"
    data.mkdir(parents=True, exist_ok=True)
    skyrim, patch = _build_dialogue_plugins()
    (data / "Skyrim.esm").write_bytes(skyrim)
    (data / "Patch.esp").write_bytes(patch)
    archives = {
        "Sound.bsa": {
            "sound/voice/skyrim.esm/malenord/testquest_testtopic_00001011_1.fuz": b"voice-a",
            "sound/voice/patch.esp/malenord/testquest_testtopic_00001002_1.fuz": b"voice-b",
        }
    }
    for name, entries in archives.items():
        with bk.BsaWriter(bk.BsaVersion.SSE) as writer:
            for entry_path, content in entries.items():
                writer.add(entry_path, content)
            writer.write_to(data / name)
    engine = Engine()
    engines.append(engine)
    result = engine.configure(game_dir=str(game_dir), wait_seconds=10)
    assert result["index_ready"] is True, result
    try:
        yield engine
    finally:
        for active in engines:
            active.shutdown()


def test_dialogue_search_matches_response_text_case_insensitive(
    dialogue_engine: Engine,
) -> None:
    upper = search_dialogues(dialogue_engine, "TRAVELER")
    assert upper["ok"] is True
    assert upper["match"] == "text"
    assert upper["count"] == 1
    result = upper["results"][0]
    assert result["topic"]["editorId"] == "TestTopic"
    assert result["topic"]["winningPlugin"] == "Patch.esp"
    assert result["topic"]["sourcePlugin"] == "Patch.esp"
    assert result["topic"]["name"] == "Updated topic name"
    assert result["topicMatched"] is False
    assert len(result["responses"]) == 1
    response = result["responses"][0]
    assert response["editorId"] == "TestResponseFirst"
    assert response["responseText"] == "Hello there, traveler."
    assert response["winningPlugin"] == "Skyrim.esm"
    assert response["sourcePlugin"] == "Skyrim.esm"

    mixed = search_dialogues(dialogue_engine, "gOoDbYe AgAiN")
    assert mixed["count"] == 1
    matched = mixed["results"][0]["responses"]
    assert [item["editorId"] for item in matched] == ["TestResponseSecond"]
    assert matched[0]["responseText"] == "Goodbye again, friend."
    assert matched[0]["winningPlugin"] == "Patch.esp"

    by_topic_name = search_dialogues(dialogue_engine, "UPDATED TOPIC")
    assert by_topic_name["count"] == 1
    topic_result = by_topic_name["results"][0]
    assert topic_result["topicMatched"] is True
    assert [item["editorId"] for item in topic_result["responses"]] == [
        "TestResponseFirst",
        "TestResponseSecond",
    ]


def test_dialogue_search_accepts_formids_and_exact_editorids(
    dialogue_engine: Engine,
) -> None:
    topic_formid = search_dialogues(dialogue_engine, "0x00001000")
    assert topic_formid["match"] == "formid"
    assert topic_formid["matched"] == "topic"
    assert topic_formid["count"] == 1
    topic_result = topic_formid["results"][0]
    assert topic_result["topic"]["winningPlugin"] == "Patch.esp"
    assert len(topic_result["responses"]) == 2

    response_formid = search_dialogues(dialogue_engine, "0x00001002")
    assert response_formid["match"] == "formid"
    assert response_formid["matched"] == "response"
    result = response_formid["results"][0]
    assert [item["editorId"] for item in result["responses"]] == [
        "TestResponseSecond"
    ]
    assert result["responses"][0]["winningPlugin"] == "Patch.esp"
    assert result["responses"][0]["responseText"] == "Goodbye again, friend."

    topic_editorid = search_dialogues(dialogue_engine, "TestTopic")
    assert topic_editorid["match"] == "editorid"
    assert topic_editorid["matched"] == "topic"
    assert [item["editorId"] for item in topic_editorid["results"][0]["responses"]] == [
        "TestResponseFirst",
        "TestResponseSecond",
    ]

    response_editorid = search_dialogues(
        dialogue_engine, "testResponseFirst"
    )
    assert response_editorid["match"] == "editorid"
    assert response_editorid["matched"] == "response"
    responses = response_editorid["results"][0]["responses"]
    assert [item["editorId"] for item in responses] == ["TestResponseFirst"]
    assert responses[0]["winningPlugin"] == "Skyrim.esm"


def test_dialogue_search_empty_results(dialogue_engine: Engine) -> None:
    result = search_dialogues(dialogue_engine, "nothing matches this phrase")
    assert result["ok"] is True
    assert result["count"] == 0
    assert result["totalMatched"] == 0
    assert result["truncated"] is False
    assert result["results"] == []
    assert "hint" in result


def test_dialogue_info_returns_ordered_full_response_data(
    dialogue_engine: Engine,
) -> None:
    result = dialogue_info(dialogue_engine, "TestTopic")
    assert result["ok"] is True
    assert result["match"] == "editorid"
    assert result["matched"] == "topic"
    topic = result["topic"]
    assert topic["refId"] == "0x00001000"
    assert topic["signature"] == "DIAL"
    assert topic["editorId"] == "TestTopic"
    assert topic["name"] == "Updated topic name"
    assert topic["definitionPlugin"] == "Skyrim.esm"
    assert topic["winningPlugin"] == "Patch.esp"
    assert topic["priority"] == 60.0
    assert topic["category"] == "Topic"
    assert topic["topicFlags"] == {
        "raw": 1,
        "flags": ["Do All Before Repeating"],
    }
    assert topic["quest"]["signature"] == "QUST"
    assert topic["quest"]["editorId"] == "TestQuest"

    responses = result["responses"]
    assert [item["editorId"] for item in responses] == [
        "TestResponseFirst",
        "TestResponseSecond",
    ]
    first, second = responses
    assert first["winningPlugin"] == "Skyrim.esm"
    assert first["definitionPlugin"] == "Skyrim.esm"
    assert first["responseText"] == "Hello there, traveler."
    assert first["responseFlags"] == {
        "raw": 4,
        "flags": ["Say once"],
    }
    assert first["resetHours"] == 12
    assert first["favorLevel"] == "Small"
    assert len(first["conditions"]) == 2
    condition = first["conditions"][0]
    assert condition["operator"] == "=="
    assert condition["comparisonValue"] == 1.0
    assert condition["functionIndex"] == 0x48
    assert condition["parameter1"] == 0x00002000
    assert condition["runOn"] == "Subject"
    assert condition["reference"]["signature"] == "NPC_"
    assert condition["reference"]["editorId"] == "TestSpeaker"
    assert first["conditions"][1]["operator"] == "!="
    assert first["conditions"][1]["comparisonValue"] == 2.5
    assert first["conditions"][1]["runOn"] == "Target"
    assert first["conditions"][1]["reference"] is None

    assert first["lines"][0]["responseNumber"] == 1
    assert first["lines"][0]["responseText"] == "Hello there, traveler."
    assert first["lines"][0]["emotion"] == "Happy"
    assert first["lines"][0]["emotionValue"] == 50
    assert first["lines"][0]["scriptNotes"] == "warmly"
    assert first["lines"][0]["voicePaths"] == [
        "sound/voice/skyrim.esm/malenord/testquest_testtopic_00001011_1.fuz"
    ]
    assert first["lines"][0]["voicePattern"] == (
        "sound/voice/skyrim.esm/*/testquest_testtopic_00001011_1.fuz"
    )
    assert first["voicePaths"] == [
        "sound/voice/skyrim.esm/malenord/testquest_testtopic_00001011_1.fuz"
    ]
    assert first["hasVmad"] is True
    assert first["scripts"][0]["name"] == "ResponseScript"
    assert first["fragments"][0]["fragmentName"] == "Fragment_0"
    assert first["responseFragments"][0]["kind"] == "begin"
    assert first["topicFragments"] == []

    assert second["winningPlugin"] == "Patch.esp"
    assert second["definitionPlugin"] == "Skyrim.esm"
    assert second["responseText"] == "Goodbye again, friend."
    assert second["conditions"] == []
    assert second["lines"][0]["emotion"] == "Sad"
    assert second["lines"][0]["emotionValue"] == 60
    assert second["lines"][0]["scriptNotes"] == "sadly"
    assert second["voicePaths"] == [
        "sound/voice/patch.esp/malenord/testquest_testtopic_00001002_1.fuz"
    ]
    assert second["lines"][0]["voicePattern"] == (
        "sound/voice/patch.esp/*/testquest_testtopic_00001002_1.fuz"
    )
    assert second["hasVmad"] is False
    assert second["scripts"] == []
    assert second["fragments"] == []

    by_response = dialogue_info(dialogue_engine, "TestResponseFirst")
    assert by_response["matched"] == "response"
    assert by_response["matchedResponse"]["editorId"] == "TestResponseFirst"
    assert [item["editorId"] for item in by_response["responses"]] == [
        "TestResponseFirst",
        "TestResponseSecond",
    ]

    by_formid = dialogue_info(dialogue_engine, "0x00001002")
    assert by_formid["match"] == "formid"
    assert by_formid["matched"] == "response"
    assert by_formid["matchedResponse"]["winningPlugin"] == "Patch.esp"


def test_dialogue_info_errors_and_tool_registration(
    dialogue_engine: Engine,
) -> None:
    with pytest.raises(EngineError):
        dialogue_info(dialogue_engine, "MissingTopic")

    from skyrim_modding_mcp.tool_modules import dialogue as tool_module

    registered: list[str] = []

    class FakeMCP:
        def tool(self, annotations: Any = None):
            def decorator(function: Any) -> Any:
                registered.append(function.__name__)
                return function

            return decorator

    tool_module.register(
        FakeMCP(),
        lambda _ctx, fn: fn(dialogue_engine),
        object(),
        object(),
    )
    assert registered == ["skyrim_dialogue_search", "skyrim_dialogue_info"]
