"""Unit tests for VMAD fragment and quest alias decoding."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp.engine import Engine
from skyrim_modding_mcp.vmad import VmadError, format_vmad, parse_vmad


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
    if type_id == 13:
        out += struct.pack("<I", len(value))  # type: ignore[arg-type]
        for item in value:  # type: ignore[union-attr]
            out += struct.pack("<i", int(item))
        return out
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


def _info_tail(
    file_name: str,
    flags: int,
    fragments: list[tuple[str, str]],
    *,
    version: int = 2,
) -> bytes:
    out = bytes([version, flags]) + _wstring(file_name)
    for script_name, fragment_name in fragments:
        out += b"\x01" + _wstring(script_name) + _wstring(fragment_name)
    return out


def _scen_tail(
    file_name: str,
    flags: int,
    start_end_fragments: list[tuple[str, str]],
    phase_fragments: list[tuple[int, int, str, str]],
    *,
    version: int = 2,
) -> bytes:
    out = bytes([version, flags]) + _wstring(file_name)
    for script_name, fragment_name in start_end_fragments:
        out += b"\x01" + _wstring(script_name) + _wstring(fragment_name)
    out += struct.pack("<H", len(phase_fragments))
    for phase_flag, phase_index, script_name, fragment_name in phase_fragments:
        out += bytes([phase_flag]) + struct.pack("<I", phase_index)
        out += b"\x01" + _wstring(script_name) + _wstring(fragment_name)
    return out


def _pack_tail(
    file_name: str,
    flags: int,
    fragments: list[tuple[str, str]],
    *,
    version: int = 2,
) -> bytes:
    out = bytes([version, flags]) + _wstring(file_name)
    for script_name, fragment_name in fragments:
        out += b"\x01" + _wstring(script_name) + _wstring(fragment_name)
    return out


def _perk_tail(
    file_name: str,
    fragments: list[tuple[int, str, str]],
    *,
    version: int = 2,
) -> bytes:
    out = bytes([version]) + _wstring(file_name)
    out += struct.pack("<H", len(fragments))
    for index, script_name, fragment_name in fragments:
        out += struct.pack("<I", index)
        out += b"\x01" + _wstring(script_name) + _wstring(fragment_name)
    return out


def _resolver(raw_form_id: int, alias: int) -> dict:
    return {
        "formId": f"0x{raw_form_id:08X}",
        "objectId": f"0x{raw_form_id & 0xFFFFFF:06X}",
        "signature": "QUST",
        "editorId": "TestQuest",
        "name": "Test Quest",
        "sourcePlugin": "Test.esp",
    }


def test_parse_qust_stage_fragments_and_aliases() -> None:
    alias_script = _script(
        "TestAliasScript",
        [
            _prop("AliasRef", 1, (0, 2), object_format=1),
            _prop("Count", 3, 3),
            _prop("RemovedProp", 3, 9, status=3),
        ],
        version=5,
    )
    second_alias_script = _script("SecondAliasScript", [_prop("Label", 2, "alt")])
    data = _vmad(
        [_script("MainScript", [_prop("Stage", 3, 10)])],
        tail=_qust_tail(
            "QF_TestQuest_01000801",
            [
                (10, 0, "QF_TestQuest_01000801", "Fragment_0"),
                (20, 2, "QF_TestQuest_01000801", "Fragment_1"),
            ],
            [
                _alias_section(
                    0x01000801,
                    2,
                    [alias_script],
                    main_object_format=1,
                    object_format=1,
                ),
                _alias_section(
                    0x01000801,
                    4,
                    [second_alias_script],
                    main_object_format=1,
                    object_format=2,
                ),
            ],
        ),
        object_format=1,
    )

    parsed = parse_vmad(data, record_type="QUST")

    assert parsed["trailingBytes"] == 0
    fragments = parsed["fragments"]
    assert fragments["recordType"] == "QUST"
    assert fragments["version"] == 2
    assert fragments["fileName"] == "QF_TestQuest_01000801"
    assert len(fragments["fragments"]) == 2
    assert fragments["fragments"][0] == {
        "kind": "stage",
        "index": 10,
        "stage": 10,
        "logEntry": 0,
        "scriptName": "QF_TestQuest_01000801",
        "fragmentName": "Fragment_0",
    }
    assert fragments["fragments"][1]["stage"] == 20
    assert fragments["fragments"][1]["logEntry"] == 2
    assert fragments["fragments"][1]["fragmentName"] == "Fragment_1"

    assert len(fragments["aliases"]) == 2
    first_alias = fragments["aliases"][0]
    assert first_alias["object"] == {"rawFormId": 0x01000801, "alias": 2}
    assert first_alias["version"] == 5
    assert first_alias["objectFormat"] == 1
    assert first_alias["scripts"][0]["name"] == "TestAliasScript"
    assert first_alias["scripts"][0]["properties"][0]["value"] == {
        "rawFormId": 0,
        "alias": 2,
    }

    formatted = format_vmad(parsed, _resolver)

    assert formatted["scriptCount"] == 1
    assert formatted["scripts"][0]["name"] == "MainScript"
    assert formatted["fragmentFile"] == "QF_TestQuest_01000801"
    assert formatted["stageFragments"] == formatted["fragments"]
    assert formatted["objectiveFragments"] == []
    assert len(formatted["stageFragments"]) == 2
    for fragment in formatted["stageFragments"]:
        assert fragment["scriptName"] == "QF_TestQuest_01000801"
        assert fragment["fragmentName"].startswith("Fragment_")
        assert fragment["index"] in (10, 20)

    aliases = formatted["aliases"]
    assert [alias["alias"] for alias in aliases] == [2, 4]
    assert aliases[0]["object"]["editorId"] == "TestQuest"
    assert aliases[0]["object"]["alias"] == 2
    assert aliases[0]["scriptCount"] == 1
    assert aliases[0]["scripts"][0]["name"] == "TestAliasScript"
    alias_props = {
        prop["name"]: prop for prop in aliases[0]["scripts"][0]["properties"]
    }
    assert alias_props["AliasRef"]["value"] == {
        "formId": None,
        "alias": 2,
        "resolved": False,
    }
    assert alias_props["Count"] == {"name": "Count", "type": "Int", "value": 3}
    assert alias_props["RemovedProp"]["status"] == 3
    assert aliases[1]["alias"] == 4
    assert aliases[1]["scripts"][0]["name"] == "SecondAliasScript"


def test_parse_info_begin_and_end_fragments() -> None:
    data = _vmad(
        [_script("ResponseScript")],
        tail=_info_tail(
            "TIF_TestResponse_01000802",
            0x3,
            [
                ("TIF_TestResponse_01000802", "Fragment_0"),
                ("TIF_TestResponse_01000802", "Fragment_1"),
            ],
        ),
    )

    parsed = parse_vmad(data, record_type="INFO")
    formatted = format_vmad(parsed, _resolver)

    assert parsed["fragments"]["flags"] == 3
    assert formatted["fragmentFlags"] == 3
    assert formatted["fragmentFile"] == "TIF_TestResponse_01000802"
    assert formatted["topicFragments"] == []
    assert len(formatted["fragments"]) == 2
    assert formatted["responseFragments"] == formatted["fragments"]
    assert formatted["responseFragments"][0] == {
        "kind": "begin",
        "index": 0,
        "scriptName": "TIF_TestResponse_01000802",
        "fragmentName": "Fragment_0",
        "flag": 1,
    }
    assert formatted["responseFragments"][1]["kind"] == "end"
    assert formatted["responseFragments"][1]["index"] == 1
    assert formatted["responseFragments"][1]["flag"] == 2

    end_only = _vmad(
        [],
        tail=_info_tail(
            "TIF_EndOnly_01000803",
            0x2,
            [("TIF_EndOnly_01000803", "Fragment_9")],
        ),
    )
    end_parsed = parse_vmad(end_only, record_type="INFO")
    end_formatted = format_vmad(end_parsed)
    assert [entry["kind"] for entry in end_formatted["responseFragments"]] == ["end"]
    assert end_formatted["responseFragments"][0]["index"] == 1


def test_parse_scen_scene_and_phase_fragments() -> None:
    data = _vmad(
        [_script("SceneScript")],
        tail=_scen_tail(
            "SF_TestScene_01000804",
            0x3,
            [
                ("SF_TestScene_01000804", "Fragment_0"),
                ("SF_TestScene_01000804", "Fragment_1"),
            ],
            [
                (0x1, 0, "SF_TestScene_01000804", "Fragment_2"),
                (0x2, 4, "SF_TestScene_01000804", "Fragment_3"),
            ],
        ),
    )

    parsed = parse_vmad(data, record_type="SCEN")
    formatted = format_vmad(parsed, _resolver)

    assert parsed["fragments"]["flags"] == 3
    assert formatted["fragmentFile"] == "SF_TestScene_01000804"
    assert len(formatted["sceneFragments"]) == 2
    assert [entry["kind"] for entry in formatted["sceneFragments"]] == [
        "begin",
        "end",
    ]
    assert len(formatted["phaseFragments"]) == 2
    assert formatted["phaseFragments"][0] == {
        "kind": "phase",
        "index": 0,
        "scriptName": "SF_TestScene_01000804",
        "fragmentName": "Fragment_2",
        "phase": 0,
        "phaseFlag": 1,
    }
    assert formatted["phaseFragments"][1]["index"] == 4
    assert formatted["phaseFragments"][1]["phase"] == 4
    assert formatted["phaseFragments"][1]["phaseFlag"] == 2
    assert formatted["actionFragments"] == []
    assert len(formatted["fragments"]) == 4


def test_parse_pack_and_perk_fragments() -> None:
    pack_data = _vmad(
        [_script("PackageScript")],
        tail=_pack_tail(
            "PF_TestPackage_01000805",
            0x7,
            [
                ("PF_TestPackage_01000805", "Fragment_0"),
                ("PF_TestPackage_01000805", "Fragment_1"),
                ("PF_TestPackage_01000805", "Fragment_2"),
            ],
        ),
    )
    pack = format_vmad(parse_vmad(pack_data, record_type="PACK"))
    assert pack["fragmentFile"] == "PF_TestPackage_01000805"
    assert [entry["kind"] for entry in pack["packageFragments"]] == [
        "begin",
        "end",
        "change",
    ]
    assert [entry["index"] for entry in pack["packageFragments"]] == [0, 1, 2]
    for entry in pack["packageFragments"]:
        assert entry["scriptName"] == "PF_TestPackage_01000805"
        assert entry["fragmentName"].startswith("Fragment_")

    perk_data = _vmad(
        [],
        tail=_perk_tail(
            "PerkFragments",
            [
                (0, "PerkFragments", "Fragment_0"),
                (3, "PerkFragments", "Fragment_1"),
            ],
        ),
    )
    perk = format_vmad(parse_vmad(perk_data, record_type="PERK"))
    assert perk["fragmentFile"] == "PerkFragments"
    assert len(perk["perkFragments"]) == 2
    assert perk["perkFragments"][0]["index"] == 0
    assert perk["perkFragments"][0]["fragmentIndex"] == 0
    assert perk["perkFragments"][1]["index"] == 3
    assert perk["perkFragments"][1]["scriptName"] == "PerkFragments"
    assert perk["perkFragments"][1]["fragmentName"] == "Fragment_1"


def test_parse_fragments_reject_bad_tails() -> None:
    with pytest.raises(VmadError):
        parse_vmad(_vmad([], tail=b"\x02"), record_type="QUST")

    with pytest.raises(VmadError):
        parse_vmad(
            _vmad(
                [],
                tail=bytes([2, 0x4]) + _wstring("TIF_Bad"),
            ),
            record_type="INFO",
        )

    with pytest.raises(VmadError):
        parse_vmad(
            _vmad(
                [],
                tail=_info_tail("TIF_Extra", 0x1, [("TIF_Extra", "Fragment_0")])
                + b"extra",
            ),
            record_type="INFO",
        )

    with pytest.raises(VmadError):
        parse_vmad(
            _vmad(
                [],
                tail=_scen_tail(
                    "SF_Bad",
                    0,
                    [],
                    [(0x8, 0, "SF_Bad", "Fragment_0")],
                ),
            ),
            record_type="SCEN",
        )

    bad_alias = (
        _object_bytes(0x01000801, 1)
        + struct.pack("<HHH", 1, 2, 0)
    )
    with pytest.raises(VmadError):
        parse_vmad(
            _vmad([], tail=_qust_tail("QF_Bad", [], [bad_alias])),
            record_type="QUST",
        )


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


def _make_fragment_test_plugin(data_dir: Path) -> None:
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
                (20, 1, "QF_TestQuest_01000801", "Fragment_1"),
            ],
            [
                _alias_section(0x01000801, 1, [alias_script]),
                _alias_section(0x01000801, 3, [_script("SecondAliasScript")]),
            ],
        ),
    )
    # Include a realistic quest alias definition with a condition. VMAD reads
    # alias scripts independently of these QUST subrecords.
    alias_definition = (
        _sub(b"ANAM", struct.pack("<I", 4))
        + _sub(b"ALST", struct.pack("<I", 1))
        + _sub(b"ALID", b"QuestTarget\x00")
        + _sub(b"FNAM", struct.pack("<I", 0))
        + _sub(b"CTDA", struct.pack("<B3sI", 0, b"\x00\x00\x00", 0) + b"\x00" * 24)
        + _sub(b"ALED", b"")
    )
    quest = _record(
        b"QUST",
        _sub(b"EDID", b"TestQuest\x00")
        + _sub(b"VMAD", quest_vmad)
        + alias_definition,
        0x01000801,
    )
    no_fragments = _record(
        b"QUST",
        _sub(b"EDID", b"PlainQuest\x00")
        + _sub(b"VMAD", _vmad([_script("PlainScript")])),
        0x01000802,
    )
    info = _record(
        b"INFO",
        _sub(b"EDID", b"TestResponse\x00")
        + _sub(
            b"VMAD",
            _vmad(
                [_script("ResponseScript")],
                tail=_info_tail(
                    "TIF_TestResponse_01000803",
                    0x3,
                    [
                        ("TIF_TestResponse_01000803", "Fragment_0"),
                        ("TIF_TestResponse_01000803", "Fragment_1"),
                    ],
                ),
            ),
        ),
        0x01000803,
    )
    scene = _record(
        b"SCEN",
        _sub(b"EDID", b"TestScene\x00")
        + _sub(
            b"VMAD",
            _vmad(
                [_script("SceneScript")],
                tail=_scen_tail(
                    "SF_TestScene_01000804",
                    0x3,
                    [
                        ("SF_TestScene_01000804", "Fragment_0"),
                        ("SF_TestScene_01000804", "Fragment_1"),
                    ],
                    [
                        (0x1, 0, "SF_TestScene_01000804", "Fragment_2"),
                        (0x2, 1, "SF_TestScene_01000804", "Fragment_3"),
                    ],
                ),
            ),
        ),
        0x01000804,
    )
    package = _record(
        b"PACK",
        _sub(b"EDID", b"TestPackage\x00")
        + _sub(
            b"VMAD",
            _vmad(
                [],
                tail=_pack_tail(
                    "PF_TestPackage_01000805",
                    0x3,
                    [
                        ("PF_TestPackage_01000805", "Fragment_0"),
                        ("PF_TestPackage_01000805", "Fragment_1"),
                    ],
                ),
            ),
        ),
        0x01000805,
    )
    perk = _record(
        b"PERK",
        _sub(b"EDID", b"TestPerk\x00")
        + _sub(
            b"VMAD",
            _vmad(
                [],
                tail=_perk_tail(
                    "PerkFragments",
                    [(2, "PerkFragments", "Fragment_0")],
                ),
            ),
        ),
        0x01000806,
    )
    test_esp = _plugin(
        ["Skyrim.esm"],
        [
            _group(b"QUST", [quest, no_fragments]),
            _group(b"INFO", [info]),
            _group(b"SCEN", [scene]),
            _group(b"PACK", [package]),
            _group(b"PERK", [perk]),
        ],
    )
    (data_dir / "Test.esp").write_bytes(test_esp)


def test_engine_vmad_surfaces_fragments_and_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    game_dir = tmp_path / "Skyrim Special Edition"
    data_dir = game_dir / "Data"
    _make_fragment_test_plugin(data_dir)

    engine = Engine()
    try:
        result = engine.configure(game_dir=str(game_dir), wait_seconds=10)
        assert result["index_ready"] is True

        quest = engine.vmad("TestQuest")
        assert quest["ok"] is True
        assert quest["signature"] == "QUST"
        assert quest["scripts"][0]["name"] == "QuestScript"
        assert quest["fragmentFile"] == "QF_TestQuest_01000801"
        assert quest["objectiveFragments"] == []
        assert [entry["stage"] for entry in quest["stageFragments"]] == [10, 20]
        assert [entry["logEntry"] for entry in quest["stageFragments"]] == [0, 1]
        for entry in quest["stageFragments"]:
            assert entry["scriptName"] == "QF_TestQuest_01000801"
            assert entry["fragmentName"].startswith("Fragment_")
            assert entry["index"] == entry["stage"]
        assert len(quest["aliases"]) == 2
        assert [alias["alias"] for alias in quest["aliases"]] == [1, 3]
        first_alias = quest["aliases"][0]
        assert first_alias["scriptCount"] == 1
        assert first_alias["scripts"][0]["name"] == "AliasScript"
        alias_props = {
            prop["name"]: prop for prop in first_alias["scripts"][0]["properties"]
        }
        assert alias_props["Counter"] == {
            "name": "Counter",
            "type": "Int",
            "value": 42,
        }
        assert alias_props["AliasRef"]["value"] == {
            "formId": None,
            "alias": 1,
            "resolved": False,
        }

        plain = engine.vmad("PlainQuest")
        assert plain["stageFragments"] == []
        assert plain["objectiveFragments"] == []
        assert plain["aliases"] == []

        response = engine.vmad("TestResponse")
        assert response["signature"] == "INFO"
        assert response["topicFragments"] == []
        assert [entry["kind"] for entry in response["responseFragments"]] == [
            "begin",
            "end",
        ]
        assert [entry["index"] for entry in response["responseFragments"]] == [0, 1]
        assert all(
            entry["scriptName"] == "TIF_TestResponse_01000803"
            for entry in response["responseFragments"]
        )

        scene = engine.vmad("TestScene")
        assert scene["signature"] == "SCEN"
        assert [entry["kind"] for entry in scene["sceneFragments"]] == [
            "begin",
            "end",
        ]
        assert scene["actionFragments"] == []
        assert [entry["index"] for entry in scene["phaseFragments"]] == [0, 1]
        assert [entry["phaseFlag"] for entry in scene["phaseFragments"]] == [1, 2]
        for entry in scene["phaseFragments"]:
            assert entry["scriptName"] == "SF_TestScene_01000804"
            assert entry["fragmentName"].startswith("Fragment_")

        package = engine.vmad("TestPackage")
        assert [entry["kind"] for entry in package["packageFragments"]] == [
            "begin",
            "end",
        ]
        perk = engine.vmad("TestPerk")
        assert len(perk["perkFragments"]) == 1
        assert perk["perkFragments"][0]["index"] == 2
        assert perk["perkFragments"][0]["scriptName"] == "PerkFragments"
        assert perk["perkFragments"][0]["fragmentName"] == "Fragment_0"
    finally:
        engine.shutdown()
