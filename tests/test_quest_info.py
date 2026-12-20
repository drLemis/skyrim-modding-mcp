"""Unit tests for the structured quest summary tool (skyrim_quest_info)."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp.engine import Engine, EngineError


def _sub(signature: bytes, data: bytes) -> bytes:
    return signature + struct.pack("<H", len(data)) + data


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


def _wstring(text: str) -> bytes:
    raw = text.encode("utf-8") + b"\x00"
    return struct.pack("<H", len(raw)) + raw


def _object_bytes(form_id: int, alias: int, object_format: int = 2) -> bytes:
    if object_format == 1:
        return struct.pack("<IHH", form_id, alias, 0)
    return struct.pack("<HHI", 0, alias, form_id)


def _prop(
    name: str,
    type_id: int,
    value: object = None,
    *,
    version: int = 5,
    object_format: int = 2,
    status: int = 1,
) -> bytes:
    out = _wstring(name) + bytes([type_id])
    if version >= 4:
        out += bytes([status])
    if type_id == 0:
        return out
    if type_id == 1:
        form_id, alias = value  # type: ignore[misc]
        return out + _object_bytes(int(form_id), int(alias), object_format)
    if type_id == 2:
        return out + _wstring(str(value))
    if type_id == 3:
        return out + struct.pack("<i", int(value))  # type: ignore[arg-type]
    if type_id == 4:
        return out + struct.pack("<f", float(value))  # type: ignore[arg-type]
    if type_id == 5:
        return out + bytes([1 if value else 0])
    raise AssertionError(f"unsupported test property type {type_id}")


def _script(
    name: str,
    props: list[bytes] | None = None,
    *,
    version: int = 5,
    status: int = 0,
) -> bytes:
    out = _wstring(name)
    if version >= 4:
        out += bytes([status])
    props = props or []
    out += struct.pack("<H", len(props))
    return out + b"".join(props)


def _vmad(
    scripts: list[bytes],
    *,
    tail: bytes = b"",
    version: int = 5,
    object_format: int = 2,
) -> bytes:
    return (
        struct.pack("<HHH", version, object_format, len(scripts))
        + b"".join(scripts)
        + tail
    )


def _qust_tail(
    file_name: str,
    fragments: list[tuple[int, int, str, str]],
    alias_sections: list[bytes] | None = None,
    *,
    version: int = 2,
) -> bytes:
    out = bytes([version]) + struct.pack("<H", len(fragments)) + _wstring(file_name)
    for stage, log_entry, script_name, fragment_name in fragments:
        out += struct.pack("<Hh", stage, 0)
        out += struct.pack("<i", log_entry)
        out += b"\x01" + _wstring(script_name) + _wstring(fragment_name)
    alias_sections = alias_sections or []
    out += struct.pack("<H", len(alias_sections))
    return out + b"".join(alias_sections)


def _alias_section(
    quest_form_id: int,
    alias_id: int,
    scripts: list[bytes],
    *,
    main_object_format: int = 2,
    version: int = 5,
    object_format: int = 2,
) -> bytes:
    return (
        _object_bytes(quest_form_id, alias_id, main_object_format)
        + struct.pack("<HHH", version, object_format, len(scripts))
        + b"".join(scripts)
    )


# One valid 32-byte CTDA payload: function 74, comparison 0.0, parameter 0x0004679E.
_CTDA = bytes.fromhex(
    "00000000" "00000000" "4a000000" "9e670400"
    "00000000" "00000000" "00" "000000" "ffffffff"
)


def _make_quest_test_plugin(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    alias_script = _script(
        "AliasScript",
        [
            _prop("AliasRef", 1, (0, 1)),
            _prop("Counter", 3, 42),
        ],
    )
    quest_vmad = _vmad(
        [_script("QuestScript", [_prop("StageValue", 3, 10)])],
        tail=_qust_tail(
            "QF_TestQuest_01000801",
            [
                (10, 0, "QF_TestQuest_01000801", "Fragment_0"),
                (20, 0, "QF_TestQuest_01000801", "Fragment_1"),
            ],
            [
                _alias_section(0x01000801, 1, [alias_script]),
                _alias_section(0x01000801, 3, [_script("SecondAliasScript")]),
            ],
        ),
    )
    stage_10 = (
        _sub(b"INDX", struct.pack("<HBB", 10, 0, 0))
        + _sub(b"QSDT", b"\x01")
        + _sub(b"CTDA", _CTDA)
        + _sub(b"CNAM", b"Stage ten log\x00")
        + _sub(b"NAM0", struct.pack("<I", 0x01000802))
    )
    stage_20 = (
        _sub(b"INDX", struct.pack("<HBB", 20, 0, 0))
        + _sub(b"QSDT", b"\x02")
        + _sub(b"CNAM", b"Stage twenty failed log\x00")
    )
    objective = (
        _sub(b"QOBJ", struct.pack("<H", 20))
        + _sub(b"FNAM", struct.pack("<I", 0))
        + _sub(b"NNAM", b"Objective text\x00")
        + _sub(b"QSTA", struct.pack("<I", 1) + b"\x00" * 4)
        + _sub(b"CTDA", _CTDA)
    )
    reference_alias = (
        _sub(b"ALST", struct.pack("<I", 1))
        + _sub(b"ALID", b"TargetAlias\x00")
        + _sub(b"FNAM", struct.pack("<I", 0))
        + _sub(b"CTDA", _CTDA)
        + _sub(b"ALED", b"")
    )
    location_alias = (
        _sub(b"ALLS", struct.pack("<I", 3))
        + _sub(b"ALID", b"LocationAlias\x00")
        + _sub(b"FNAM", struct.pack("<I", 0))
        + _sub(b"ALED", b"")
    )
    quest = _record(
        b"QUST",
        _sub(b"EDID", b"TestQuest\x00")
        + _sub(b"VMAD", quest_vmad)
        + _sub(b"FULL", b"Test Quest\x00")
        + _sub(
            b"DNAM",
            struct.pack("<HBB", 0x0100, 50, 0)
            + b"\x00" * 4
            + struct.pack("<I", 1),
        )
        + _sub(b"ENAM", b"LEVL")
        + _sub(b"FLTR", b"TestFilter\x00")
        + _sub(b"NEXT", b"")
        + _sub(b"CTDA", _CTDA)
        + stage_10
        + stage_20
        + objective
        + _sub(b"ANAM", struct.pack("<I", 4))
        + reference_alias
        + location_alias,
        0x01000801,
    )
    next_quest = _record(
        b"QUST",
        _sub(b"EDID", b"NextQuest\x00") + _sub(b"FULL", b"Next Quest Name\x00"),
        0x01000802,
    )
    plain_quest = _record(
        b"QUST",
        _sub(b"EDID", b"PlainQuest\x00"),
        0x01000803,
    )
    stat = _record(
        b"STAT",
        _sub(b"EDID", b"TestStat\x00"),
        0x01000804,
    )
    test_esp = _plugin(
        ["Skyrim.esm"],
        [
            _group(b"QUST", [quest, next_quest, plain_quest]),
            _group(b"STAT", [stat]),
        ],
    )
    (data_dir / "Skyrim.esm").write_bytes(_plugin([], []))
    (data_dir / "Test.esp").write_bytes(test_esp)


@pytest.fixture()
def quest_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    game_dir = tmp_path / "Skyrim Special Edition"
    data_dir = game_dir / "Data"
    _make_quest_test_plugin(data_dir)
    engine = Engine()
    try:
        result = engine.configure(game_dir=str(game_dir), wait_seconds=10)
        assert result["index_ready"] is True
        yield engine
    finally:
        engine.shutdown()


def test_quest_info_returns_full_structured_summary(quest_engine: Engine) -> None:
    result = quest_engine.quest_info("TestQuest")

    assert result["ok"] is True
    assert result["query"] == "TestQuest"
    assert result["refId"] == "0x01000801"
    assert result["signature"] == "QUST"
    assert result["editorId"] == "TestQuest"
    assert result["name"] == "Test Quest"
    assert result["schemaDecoded"] is True
    assert result["general"]["priority"] == 50
    assert result["general"]["event"] == "LEVL"
    assert result["general"]["objectWindowFilter"] == "TestFilter"
    assert result["nextAliasId"] == 4

    # Header conditions and explicit dialogue-conditions section.
    assert len(result["conditions"]) == 1
    assert result["conditions"][0]["function"] == 74
    assert result["dialogueConditions"] == []

    # Stages include log entries, completion flags, and per-entry conditions.
    chapters = {stage["stage"]: stage for stage in result["stages"]}
    assert list(chapters) == [10, 20]
    stage_10 = chapters[10]
    assert stage_10["index"] == 10
    assert len(stage_10["logEntries"]) == 1
    log_10 = stage_10["logEntries"][0]
    assert log_10["text"] == "Stage ten log"
    assert log_10["completeQuest"] is True
    assert log_10["failQuest"] is False
    assert "Complete Quest" in log_10["flags"]["flags"]
    assert len(log_10["conditions"]) == 1
    assert log_10["nextQuest"]["formId"] == "0x01000802"
    assert log_10["nextQuest"]["editorId"] == "NextQuest"
    assert log_10["nextQuest"]["signature"] == "QUST"
    assert len(log_10["fragments"]) == 1
    assert log_10["fragments"][0]["fragmentName"] == "Fragment_0"

    log_20 = chapters[20]["logEntries"][0]
    assert log_20["text"] == "Stage twenty failed log"
    assert log_20["completeQuest"] is False
    assert log_20["failQuest"] is True
    assert "Fail Quest" in log_20["flags"]["flags"]
    assert log_20["nextQuest"] is None
    assert log_20["fragments"][0]["fragmentName"] == "Fragment_1"

    assert result["nextQuests"] == [
        {
            "stage": 10,
            "logEntryIndex": 0,
            "nextQuest": log_10["nextQuest"],
        }
    ]

    # Objectives include targets and target conditions.
    assert len(result["objectives"]) == 1
    objective = result["objectives"][0]
    assert objective["index"] == 20
    assert objective["text"] == "Objective text"
    assert objective["orWithPrevious"] is False
    assert len(objective["targets"]) == 1
    assert objective["targets"][0]["alias"] == 1
    assert len(objective["targets"][0]["conditions"]) == 1
    assert objective["fragments"] == []

    # Aliases merge decoded definitions with VMAD alias scripts.
    assert [alias["alias"] for alias in result["aliases"]] == [1, 3]
    alias_1 = result["aliases"][0]
    assert alias_1["name"] == "TargetAlias"
    assert alias_1["type"] == "reference"
    assert len(alias_1["conditions"]) == 1
    assert alias_1["scriptCount"] == 1
    assert alias_1["scripts"][0]["name"] == "AliasScript"
    props = {prop["name"]: prop for prop in alias_1["scripts"][0]["properties"]}
    assert props["Counter"]["value"] == 42
    alias_3 = result["aliases"][1]
    assert alias_3["name"] == "LocationAlias"
    assert alias_3["type"] == "location"
    assert alias_3["scripts"][0]["name"] == "SecondAliasScript"

    # Quest scripts and top-level fragment sections.
    assert result["scriptCount"] == 1
    assert result["scripts"][0]["name"] == "QuestScript"
    assert result["fragmentFile"] == "QF_TestQuest_01000801"
    assert len(result["fragments"]) == 2
    assert len(result["stageFragments"]) == 2
    assert [fragment["stage"] for fragment in result["stageFragments"]] == [10, 20]
    assert result["objectiveFragments"] == []
    assert result["hasVmad"] is True


def test_quest_info_accepts_formid_input(quest_engine: Engine) -> None:
    result = quest_engine.quest_info("0x01000801")

    assert result["ok"] is True
    assert result["editorId"] == "TestQuest"
    assert result["refId"] == "0x01000801"
    assert [stage["stage"] for stage in result["stages"]] == [10, 20]


def test_quest_info_rejects_non_quest_record(quest_engine: Engine) -> None:
    with pytest.raises(EngineError) as excinfo:
        quest_engine.quest_info("TestStat")

    assert "QUST" in str(excinfo.value)


def test_quest_info_unknown_fields_are_explicit_empty_sections(
    quest_engine: Engine,
) -> None:
    result = quest_engine.quest_info("PlainQuest")

    assert result["ok"] is True
    assert result["editorId"] == "PlainQuest"
    assert result["schemaDecoded"] is True
    assert result["name"] is None
    assert result["description"] is None
    assert result["hasVmad"] is False
    assert result["nextAliasId"] is None
    assert result["general"]["priority"] is None
    assert result["general"]["event"] is None
    assert result["general"]["objectWindowFilter"] is None
    assert result["general"]["textDisplayGlobals"] == []
    assert result["general"]["flags"] == {"raw": 0, "flags": []}
    assert result["conditions"] == []
    assert result["dialogueConditions"] == []
    assert result["stages"] == []
    assert result["objectives"] == []
    assert result["aliases"] == []
    assert result["targets"] == []
    assert result["scripts"] == []
    assert result["scriptCount"] == 0
    assert result["fragments"] == []
    assert result["stageFragments"] == []
    assert result["objectiveFragments"] == []
    assert result["fragmentFile"] is None
    assert result["nextQuests"] == []
