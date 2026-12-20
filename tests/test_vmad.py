"""Unit tests for the VMAD decoder and skyrim_vmad engine operation."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp.engine import Engine
from skyrim_modding_mcp.vmad import VmadError, format_vmad, parse_vmad


def _wstring(text: str) -> bytes:
    raw = text.encode("utf-8") + b"\x00"
    return struct.pack("<H", len(raw)) + raw


def _object_bytes(form_id: int, alias: int, object_format: int) -> bytes:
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
        return out + struct.pack("<i", int(value))
    if type_id == 4:
        return out + struct.pack("<f", float(value))
    if type_id == 5:
        return out + bytes([1 if value else 0])
    if type_id == 11:
        out += struct.pack("<I", len(value))  # type: ignore[arg-type]
        for form_id, alias in value:  # type: ignore[union-attr]
            out += _object_bytes(int(form_id), int(alias), object_format)
        return out
    if type_id == 12:
        out += struct.pack("<I", len(value))  # type: ignore[arg-type]
        for item in value:  # type: ignore[union-attr]
            out += _wstring(str(item))
        return out
    if type_id == 13:
        out += struct.pack("<I", len(value))  # type: ignore[arg-type]
        for item in value:  # type: ignore[union-attr]
            out += struct.pack("<i", int(item))
        return out
    if type_id == 14:
        out += struct.pack("<I", len(value))  # type: ignore[arg-type]
        for item in value:  # type: ignore[union-attr]
            out += struct.pack("<f", float(item))
        return out
    if type_id == 15:
        out += struct.pack("<I", len(value))  # type: ignore[arg-type]
        for item in value:  # type: ignore[union-attr]
            out += bytes([1 if item else 0])
        return out
    raise AssertionError(f"unsupported test property type {type_id}")


def _script(
    name: str,
    props: list[bytes],
    *,
    version: int = 5,
    status: int = 0,
) -> bytes:
    out = _wstring(name)
    if version >= 4:
        out += bytes([status])
    out += struct.pack("<H", len(props))
    return out + b"".join(props)


def _vmad(
    scripts: list[bytes],
    *,
    version: int = 5,
    object_format: int = 2,
    trailing: bytes = b"",
) -> bytes:
    out = struct.pack("<HHH", version, object_format, len(scripts))
    return out + b"".join(scripts) + trailing


def test_parse_vmad_decodes_scalar_and_array_properties() -> None:
    props = [
        _prop("NullProp", 0),
        _prop("ObjectProp", 1, (0x00000800, 0xFFFF)),
        _prop("StringProp", 2, "Hello"),
        _prop("IntProp", 3, -42),
        _prop("FloatProp", 4, 1.5),
        _prop("BoolProp", 5, True),
        _prop("BoolFalse", 5, False),
        _prop("ObjectArray", 11, [(0x00000800, 0xFFFF), (0x00000801, 0x0001)]),
        _prop("StringArray", 12, ["alpha", "beta"]),
        _prop("IntArray", 13, [1, -2, 3]),
        _prop("FloatArray", 14, [0.25, -2.0]),
        _prop("BoolArray", 15, [True, False, True]),
    ]
    data = _vmad(
        [_script("TestScript", props)],
        trailing=b"\x01\x00fragment-bytes",
    )

    parsed = parse_vmad(data)

    assert parsed["version"] == 5
    assert parsed["objectFormat"] == 2
    assert parsed["trailingBytes"] == len(b"\x01\x00fragment-bytes")
    assert len(parsed["scripts"]) == 1
    script = parsed["scripts"][0]
    assert script["name"] == "TestScript"
    assert script["status"] == 0
    by_name = {prop["name"]: prop for prop in script["properties"]}
    assert by_name["NullProp"] == {
        "name": "NullProp",
        "type": "None",
        "status": 1,
        "value": None,
    }
    assert by_name["ObjectProp"]["type"] == "Object"
    assert by_name["ObjectProp"]["value"] == {
        "rawFormId": 0x00000800,
        "alias": 0xFFFF,
    }
    assert by_name["StringProp"]["value"] == "Hello"
    assert by_name["IntProp"]["value"] == -42
    assert by_name["FloatProp"]["value"] == 1.5
    assert by_name["BoolProp"]["value"] is True
    assert by_name["BoolFalse"]["value"] is False
    assert by_name["ObjectArray"]["type"] == "ObjectArray"
    assert by_name["ObjectArray"]["value"] == [
        {"rawFormId": 0x00000800, "alias": 0xFFFF},
        {"rawFormId": 0x00000801, "alias": 1},
    ]
    assert by_name["StringArray"]["value"] == ["alpha", "beta"]
    assert by_name["IntArray"]["value"] == [1, -2, 3]
    assert by_name["FloatArray"]["value"] == [0.25, -2.0]
    assert by_name["BoolArray"]["value"] == [True, False, True]


def test_format_vmad_resolves_object_values() -> None:
    props = [
        _prop("Target", 1, (0x00000800, 0xFFFF)),
        _prop("AliasTarget", 1, (0x00000800, 2)),
        _prop("Targets", 11, [(0x00000800, 0xFFFF), (0x00000801, 0xFFFF)]),
        _prop("NullObject", 1, (0, 0xFFFF)),
        _prop("Number", 3, 5),
        _prop("RemovedProp", 3, 9, status=3),
    ]
    parsed = parse_vmad(_vmad([_script("ScriptA", props, status=1)]))

    def resolver(raw_form_id: int, alias: int) -> dict:
        return {
            "formId": f"0x{raw_form_id:08X}",
            "objectId": f"0x{raw_form_id & 0xFFFFFF:06X}",
            "signature": "STAT",
            "editorId": "Target",
            "name": "Target Name",
            "sourcePlugin": "Skyrim.esm",
        }

    formatted = format_vmad(parsed, resolver)

    assert formatted["version"] == 5
    assert formatted["objectFormat"] == 2
    assert formatted["scriptCount"] == 1
    script = formatted["scripts"][0]
    assert script["name"] == "ScriptA"
    assert script["status"] == 1
    by_name = {prop["name"]: prop for prop in script["properties"]}
    assert by_name["Target"]["value"] == {
        "formId": "0x00000800",
        "objectId": "0x000800",
        "signature": "STAT",
        "editorId": "Target",
        "name": "Target Name",
        "sourcePlugin": "Skyrim.esm",
    }
    assert by_name["AliasTarget"]["value"]["alias"] == 2
    assert by_name["Targets"]["value"][0]["editorId"] == "Target"
    assert by_name["Targets"]["value"][1]["formId"] == "0x00000801"
    assert by_name["NullObject"]["value"] is None
    assert by_name["Number"] == {"name": "Number", "type": "Int", "value": 5}
    assert by_name["RemovedProp"]["status"] == 3


def test_parse_vmad_object_format_one_swaps_word_order() -> None:
    data = _vmad(
        [
            _script(
                "LegacyScript",
                [_prop("Target", 1, (0x0010CC8E, 0xFFFF), object_format=1)],
            )
        ],
        object_format=1,
    )

    parsed = parse_vmad(data)

    assert parsed["objectFormat"] == 1
    prop = parsed["scripts"][0]["properties"][0]
    assert prop["value"] == {"rawFormId": 0x0010CC8E, "alias": 0xFFFF}


def test_parse_vmad_old_version_uses_default_statuses() -> None:
    data = _vmad(
        [
            _script(
                "OldScript",
                [_prop("Count", 3, 12, version=3)],
                version=3,
            )
        ],
        version=3,
    )

    parsed = parse_vmad(data)

    assert parsed["version"] == 3
    script = parsed["scripts"][0]
    assert script["status"] == 0
    assert script["properties"][0]["status"] == 1
    assert script["properties"][0]["value"] == 12


def test_parse_vmad_rejects_bad_data() -> None:
    with pytest.raises(VmadError):
        parse_vmad(b"")
    with pytest.raises(VmadError):
        parse_vmad(struct.pack("<HHH", 9, 2, 0))
    with pytest.raises(VmadError):
        parse_vmad(struct.pack("<HHH", 5, 3, 0))
    with pytest.raises(VmadError):
        parse_vmad(struct.pack("<HHH", 5, 2, 1) + b"\x02\x00")

    unknown_type = _vmad([_script("S", [_wstring("P") + bytes([9, 1])])])
    with pytest.raises(VmadError):
        parse_vmad(unknown_type)

    huge_array = _vmad(
        [_script("S", [_wstring("A") + bytes([13, 1]) + struct.pack("<I", 0xFFFFFFFF)])]
    )
    with pytest.raises(VmadError):
        parse_vmad(huge_array)

    array_in_v4 = _vmad(
        [
            _script(
                "S",
                [
                    _prop(
                        "A",
                        13,
                        [1],
                        version=4,
                    )
                ],
                version=4,
            )
        ],
        version=4,
    )
    with pytest.raises(VmadError):
        parse_vmad(array_in_v4)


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
        name = master.encode("utf-8") + b"\x00"
        header_payload += _sub(b"MAST", name)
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


def _make_vmad_test_plugins(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)

    skyrim_stat = _record(
        b"STAT",
        _sub(b"EDID", b"TargetStat\x00") + _sub(b"FULL", b"Target Name\x00"),
        0x00000800,
    )
    skyrim = _plugin([], [_group(b"STAT", [skyrim_stat])])
    (data_dir / "Skyrim.esm").write_bytes(skyrim)

    own_stat = _record(
        b"STAT",
        _sub(b"EDID", b"OwnStat\x00") + _sub(b"FULL", b"Own Name\x00"),
        0x01000802,
    )
    vmad_bytes = _vmad(
        [
            _script(
                "TestScript",
                [
                    _prop("ObjectProp", 1, (0x00000800, 0xFFFF)),
                    _prop("OwnObject", 1, (0x01000802, 0xFFFF)),
                    _prop("IntProp", 3, 7),
                    _prop("FloatProp", 4, 0.5),
                    _prop("StringProp", 2, "hello"),
                    _prop("BoolProp", 5, True),
                    _prop("NullProp", 0),
                    _prop(
                        "ObjectArray",
                        11,
                        [(0x00000800, 0xFFFF), (0x01000802, 0xFFFF)],
                    ),
                    _prop("IntArray", 13, [1, 2]),
                ]
            )
        ]
    )
    quest = _record(
        b"QUST",
        _sub(b"EDID", b"TestQuest\x00") + _sub(b"VMAD", vmad_bytes),
        0x01000801,
    )
    no_script = _record(
        b"QUST",
        _sub(b"EDID", b"NoScriptQuest\x00"),
        0x01000803,
    )
    hex_editor_quest = _record(
        b"QUST",
        _sub(b"EDID", b"DA09\x00")
        + _sub(
            b"VMAD",
            _vmad([_script("HexEditorScript", [_prop("Stage", 3, 10)])]),
        ),
        0x01000804,
    )
    test_esp = _plugin(
        ["Skyrim.esm"],
        [
            _group(b"STAT", [own_stat]),
            _group(b"QUST", [quest, no_script, hex_editor_quest]),
        ],
    )
    (data_dir / "Test.esp").write_bytes(test_esp)


def test_engine_vmad_returns_scripts_and_resolves_formids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    game_dir = tmp_path / "Skyrim Special Edition"
    data_dir = game_dir / "Data"
    _make_vmad_test_plugins(data_dir)

    engine = Engine()
    try:
        result = engine.configure(game_dir=str(game_dir), wait_seconds=10)
        assert result["index_ready"] is True

        by_editor = engine.vmad("TestQuest")
        assert by_editor["ok"] is True
        assert by_editor["query"] == "TestQuest"
        assert by_editor["refId"] == "0x01000801"
        assert by_editor["signature"] == "QUST"
        assert by_editor["editorId"] == "TestQuest"
        assert by_editor["hasVmad"] is True
        assert by_editor["version"] == 5
        assert by_editor["objectFormat"] == 2
        assert by_editor["scriptCount"] == 1
        script = by_editor["scripts"][0]
        assert script["name"] == "TestScript"
        props = {prop["name"]: prop for prop in script["properties"]}

        assert props["IntProp"] == {"name": "IntProp", "type": "Int", "value": 7}
        assert props["FloatProp"] == {"name": "FloatProp", "type": "Float", "value": 0.5}
        assert props["StringProp"] == {
            "name": "StringProp",
            "type": "String",
            "value": "hello",
        }
        assert props["BoolProp"] == {"name": "BoolProp", "type": "Bool", "value": True}
        assert props["NullProp"] == {"name": "NullProp", "type": "None", "value": None}
        assert props["IntArray"] == {
            "name": "IntArray",
            "type": "IntArray",
            "value": [1, 2],
        }

        target = props["ObjectProp"]["value"]
        assert target["formId"] == "0x00000800"
        assert target["objectId"] == "0x000800"
        assert target["signature"] == "STAT"
        assert target["editorId"] == "TargetStat"
        assert target["name"] == "Target Name"
        assert target["sourcePlugin"] == "Skyrim.esm"
        assert "alias" not in target

        own = props["OwnObject"]["value"]
        assert own["formId"] == "0x01000802"
        assert own["objectId"] == "0x000802"
        assert own["signature"] == "STAT"
        assert own["editorId"] == "OwnStat"
        assert own["name"] == "Own Name"
        assert own["sourcePlugin"] == "Test.esp"

        array = props["ObjectArray"]["value"]
        assert [item["editorId"] for item in array] == ["TargetStat", "OwnStat"]
        assert array[0]["sourcePlugin"] == "Skyrim.esm"
        assert array[1]["sourcePlugin"] == "Test.esp"

        by_formid = engine.vmad("0x01000801")
        assert by_formid["editorId"] == "TestQuest"
        assert by_formid["scripts"] == by_editor["scripts"]

        by_local_formid = engine.vmad("0x00000801", plugin="Test.esp")
        assert by_local_formid["editorId"] == "TestQuest"

        no_vmad = engine.vmad("NoScriptQuest")
        assert no_vmad["ok"] is True
        assert no_vmad["editorId"] == "NoScriptQuest"
        assert no_vmad["hasVmad"] is False
        assert no_vmad["scriptCount"] == 0
        assert no_vmad["scripts"] == []

        # "DA09" is valid hex too; an exact EditorID match must win.
        hex_editor = engine.vmad("DA09")
        assert hex_editor["editorId"] == "DA09"
        assert hex_editor["signature"] == "QUST"
        assert hex_editor["scripts"][0]["name"] == "HexEditorScript"
        assert hex_editor["scripts"][0]["properties"][0]["value"] == 10

        hex_by_formid = engine.vmad("0x01000804")
        assert hex_by_formid["editorId"] == "DA09"

        # The VMAD path reads raw subrecord bytes and never invokes schema decoding.
        def fail_decode(_winner: dict) -> tuple[None, str]:
            raise AssertionError("schema decoder must not be called")

        monkeypatch.setattr(engine, "_decode_fields", fail_decode)
        raw_decoded = engine.vmad("TestQuest")
        assert raw_decoded["scripts"][0]["name"] == "TestScript"
    finally:
        engine.shutdown()
