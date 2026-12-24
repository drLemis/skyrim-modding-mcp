"""Tests for VMAD editing: properties, aliases, fragments, errors, and plans."""

from __future__ import annotations

import asyncio
import math
import struct
import threading
from pathlib import Path

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import EditingError
from skyrim_modding_mcp.vmad import parse_vmad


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
    marker: int = 1,
) -> bytes:
    out = bytes([version]) + struct.pack("<H", len(fragments)) + _wstring(file_name)
    for stage, log_entry, script_name, fragment_name in fragments:
        out += struct.pack("<HH", stage, 0) + struct.pack("<i", log_entry)
        out += bytes([marker]) + _wstring(script_name) + _wstring(fragment_name)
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


def _info_tail(file_name: str, flags: int, fragments: list[tuple[str, str]]) -> bytes:
    out = bytes([2, flags]) + _wstring(file_name)
    for script_name, fragment_name in fragments:
        out += b"\x01" + _wstring(script_name) + _wstring(fragment_name)
    return out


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


def _pack_tail(file_name: str, flags: int, fragments: list[tuple[str, str]]) -> bytes:
    out = bytes([2, flags]) + _wstring(file_name)
    for script_name, fragment_name in fragments:
        out += b"\x01" + _wstring(script_name) + _wstring(fragment_name)
    return out


def _perk_tail(file_name: str, fragments: list[tuple[int, str, str]]) -> bytes:
    out = bytes([2]) + _wstring(file_name) + struct.pack("<H", len(fragments))
    for index, script_name, fragment_name in fragments:
        out += struct.pack("<I", index) + b"\x01"
        out += _wstring(script_name) + _wstring(fragment_name)
    return out


def _sub(signature: bytes, payload: bytes) -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


def _record(signature: bytes, form_id: int, payload: bytes) -> bytes:
    return (
        struct.pack("<4sIIIHHHH", signature, len(payload), 0, form_id, 0, 0, 44, 0)
        + payload
    )


def _group(label: bytes, children: list[bytes]) -> bytes:
    blob = b"".join(children)
    header = (
        b"GRUP"
        + struct.pack("<I", 24 + len(blob))
        + label
        + struct.pack("<I", 0)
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


def _plugin_bytes(masters: list[str], groups: list[bytes]) -> bytes:
    body = b"".join(groups)
    subrecords = _sub(b"HEDR", struct.pack("<fII", 1.71, _count_records(body), 0x1000))
    for master in masters:
        subrecords += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        subrecords += _sub(b"DATA", b"\x00" * 8)
    subrecords += _sub(b"SNAM", b"VmadFixture\x00")
    header = struct.pack(
        "<4sIIIHHHH", b"TES4", len(subrecords), 0, 0, 0, 0, 44, 0
    )
    return header + subrecords + body


def _quest_vmad() -> bytes:
    main_script = _script(
        "MainScript",
        [
            _prop("IntProp", 3, 7),
            _prop("FloatProp", 4, 0.5),
            _prop("StringProp", 2, "hello"),
            _prop("BoolProp", 5, True),
            _prop("NullProp", 0),
            _prop("ObjectProp", 1, (0x00000800, 0xFFFF)),
            _prop("ObjectArray", 11, [(0x00000800, 0xFFFF)]),
            _prop("IntArray", 13, [1, 2]),
            _prop("StringArray", 12, ["a", "b"]),
            _prop("FloatArray", 14, [0.25, 0.5]),
            _prop("BoolArray", 15, [True, False]),
            _prop("RemovableProp", 3, 9),
            _prop("RemovableObject", 1, (0x01000806, 0xFFFF)),
        ],
    )
    second_script = _script(
        "SecondScript",
        [
            _prop("KeepInt", 3, 123),
            _prop("KeepString", 2, "keep"),
        ],
    )
    alias_script = _script(
        "AliasScript",
        [
            _prop("AliasInt", 3, 3, object_format=1),
            _prop("AliasObject", 1, (0x00000800, 0xFFFF), object_format=1),
            _prop("AliasKeep", 2, "keep", object_format=1),
        ],
    )
    second_alias_script = _script(
        "SecondAliasScript",
        [_prop("Label", 2, "alt", object_format=2)],
    )
    tail = _qust_tail(
        "QF_VmadQuest_01000801",
        [
            (10, 0, "QF_VmadQuest_01000801", "Fragment_0"),
            (20, 2, "QF_VmadQuest_01000801", "Fragment_1"),
        ],
        [
            _alias_section(
                0x01000801,
                2,
                [alias_script],
                main_object_format=2,
                version=5,
                object_format=1,
            ),
            _alias_section(
                0x01000801,
                4,
                [second_alias_script],
                main_object_format=2,
                version=5,
                object_format=2,
            ),
        ],
    )
    return _vmad([main_script, second_script], tail=tail)


def _build_fixture() -> tuple[bytes, bytes]:
    skyrim = _plugin_bytes(
        [],
        [
            _group(
                b"STAT",
                [
                    _record(
                        b"STAT",
                        0x00000800,
                        _sub(b"EDID", b"TargetStat\x00")
                        + _sub(b"FULL", b"Target Name\x00"),
                    )
                ],
            )
        ],
    )
    own_stat = _record(
        b"STAT",
        0x01000806,
        _sub(b"EDID", b"OwnStat\x00") + _sub(b"FULL", b"Own Name\x00"),
    )
    trailing_vmad = _record(
        b"STAT",
        0x01000809,
        _sub(b"EDID", b"TrailingVmad\x00")
        + _sub(
            b"VMAD",
            _vmad([_script("TrailingScript", [_prop("Value", 3, 1)])], tail=b"\x01"),
        ),
    )
    quest = _record(
        b"QUST",
        0x01000801,
        _sub(b"EDID", b"VmadQuest\x00")
        + _sub(b"VMAD", _quest_vmad())
        + _sub(b"FULL", b"Vmad Quest Name\x00"),
    )
    bad_vmad = _record(
        b"QUST",
        0x01000807,
        _sub(b"EDID", b"BadVmad\x00") + _sub(b"VMAD", b"\x01\x02\x03\x04"),
    )
    odd_marker = _record(
        b"QUST",
        0x01000808,
        _sub(b"EDID", b"OddMarkerQuest\x00")
        + _sub(
            b"VMAD",
            _vmad(
                [_script("MainScript", [_prop("IntProp", 3, 1)])],
                tail=_qust_tail(
                    "QF_Odd", [(10, 0, "OddScript", "OddFrag")], marker=2
                ),
            ),
        ),
    )
    no_vmad_quest = _record(
        b"QUST",
        0x0100080A,
        _sub(b"EDID", b"NoVmadQuest\x00") + _sub(b"FULL", b"No Scripts\x00"),
    )
    info = _record(
        b"INFO",
        0x01000802,
        _sub(b"EDID", b"VmadInfo\x00")
        + _sub(
            b"VMAD",
            _vmad(
                [_script("InfoScript", [_prop("Count", 3, 1)])],
                tail=_info_tail(
                    "QF_VmadInfo",
                    0x3,
                    [("InfoScript", "FragBegin"), ("InfoScript", "FragEnd")],
                ),
            ),
        ),
    )
    scene = _record(
        b"SCEN",
        0x01000803,
        _sub(b"EDID", b"VmadScene\x00")
        + _sub(
            b"VMAD",
            _vmad(
                [_script("SceneScript", [_prop("Count", 3, 2)])],
                tail=_scen_tail(
                    "QF_VmadScene",
                    0x1,
                    [("SceneScript", "SceneBegin")],
                    [
                        (1, 0, "SceneScript", "PhaseFrag0"),
                        (2, 1, "SceneScript", "PhaseFrag1"),
                    ],
                ),
            ),
        ),
    )
    package = _record(
        b"PACK",
        0x01000804,
        _sub(b"EDID", b"VmadPackage\x00")
        + _sub(
            b"VMAD",
            _vmad(
                [_script("PackScript", [_prop("Count", 3, 3)])],
                tail=_pack_tail(
                    "QF_VmadPackage",
                    0x1,
                    [("PackScript", "PackBegin")],
                ),
            ),
        ),
    )
    perk = _record(
        b"PERK",
        0x01000805,
        _sub(b"EDID", b"VmadPerk\x00")
        + _sub(
            b"VMAD",
            _vmad(
                [_script("PerkScript", [_prop("Count", 3, 4)])],
                tail=_perk_tail(
                    "QF_VmadPerk",
                    [
                        (0, "PerkScript", "PerkFrag0"),
                        (1, "PerkScript", "PerkFrag1"),
                    ],
                ),
            ),
        ),
    )
    target = _plugin_bytes(
        ["Skyrim.esm"],
        [
            _group(b"STAT", [own_stat, trailing_vmad]),
            _group(b"QUST", [quest, bad_vmad, odd_marker, no_vmad_quest]),
            _group(b"INFO", [info]),
            _group(b"SCEN", [scene]),
            _group(b"PACK", [package]),
            _group(b"PERK", [perk]),
        ],
    )
    return skyrim, target


def _read_vmad(path: Path, form_id: int, signature: str) -> dict:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        sub = record.find_subrecord(b"VMAD")
        assert sub is not None
        raw = bytes(sub.raw_bytes)
    return parse_vmad(raw, record_type=signature)


def _subrecords(path: Path, form_id: int) -> list[tuple[bytes, bytes]]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        return [
            (bytes(record.subrecord_at(i).signature), bytes(record.subrecord_at(i).raw_bytes))
            for i in range(record.subrecord_count())
        ]


def _props(parsed: dict, script_name: str) -> dict[str, dict]:
    matches = [
        script
        for script in parsed.get("scripts", [])
        if script.get("name") == script_name
    ]
    if not matches:
        for alias in parsed.get("fragments", {}).get("aliases", []):
            for script in alias.get("scripts", []):
                if script.get("name") == script_name:
                    matches = [script]
                    break
            if matches:
                break
    assert matches, f"script not found: {script_name}"
    return {prop["name"]: prop for prop in matches[0]["properties"]}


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
    _skyrim, plugin = _build_fixture()
    path = workspace / "VmadFixture.esp"
    path.write_bytes(plugin)
    return path


def test_scalar_and_array_property_edits_preview_apply_and_preserve(
    target: Path,
) -> None:
    before = target.read_bytes()
    before_subrecords = _subrecords(target, 0x01000801)
    operations = [
        {"op": "set_property", "script": "MainScript", "property": "IntProp", "value": 42},
        {"op": "set_property", "script": "MainScript", "property": "FloatProp", "value": 1.25},
        {"op": "set_property", "script": "MainScript", "property": "StringProp", "value": "world"},
        {"op": "set_property", "script": "MainScript", "property": "BoolProp", "value": False},
        {"op": "set_property", "script": "MainScript", "property": "NullProp", "value": None},
        {
            "op": "set_property",
            "script": "MainScript",
            "property": "IntArray",
            "value": [3, -4, 5],
        },
        {
            "op": "set_property",
            "script": "MainScript",
            "property": "StringArray",
            "value": ["x", "y"],
        },
        {
            "op": "set_property",
            "script": "MainScript",
            "property": "FloatArray",
            "value": [0.5, 2.25],
        },
        {
            "op": "set_property",
            "script": "MainScript",
            "property": "BoolArray",
            "value": [True, False, True],
        },
        {
            "op": "add_property",
            "script": "MainScript",
            "property": "NewInt",
            "type": "Int",
            "value": 5,
        },
        {
            "op": "add_property",
            "script": "MainScript",
            "property": "NewStringArray",
            "type": "StringArray",
            "value": ["alpha", "beta"],
        },
        {
            "op": "add_property",
            "script": "MainScript",
            "property": "NewBoolArray",
            "type": "BoolArray",
            "value": [True, False],
        },
        {
            "op": "add_property",
            "script": "MainScript",
            "property": "NewFloatArray",
            "type": "FloatArray",
            "value": [0.5, 3.5],
        },
        {
            "op": "remove_property",
            "script": "MainScript",
            "property": "RemovableProp",
        },
        {
            "op": "remove_property",
            "script": "MainScript",
            "property": "RemovableObject",
        },
    ]

    plan = editing.vmad_edit("VmadFixture.esp", "VmadQuest", operations)

    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert target.read_bytes() == before
    assert editing.list_backups() == []
    report = plan["vmadEdit"]
    assert report["record"]["signature"] == "QUST"
    assert report["record"]["formId"] == "0x01000801"
    assert report["record"]["editorId"] == "VmadQuest"
    assert report["operationCount"] == len(operations)
    assert report["changed"] is True
    assert report["createdVmad"] is False
    by_op = {}
    for result in report["operations"]:
        by_op.setdefault((result["op"], result.get("property")), result)
    int_result = by_op[("set_property", "IntProp")]
    assert int_result["old"] == {"type": "Int", "status": 1, "value": 7}
    assert int_result["new"] == {"type": "Int", "status": 1, "value": 42}
    assert by_op[("set_property", "FloatProp")]["new"]["value"] == 1.25
    assert by_op[("set_property", "StringProp")]["new"]["value"] == "world"
    assert by_op[("set_property", "BoolProp")]["new"]["value"] is False
    assert by_op[("set_property", "IntArray")]["new"]["value"] == [3, -4, 5]
    assert by_op[("remove_property", "RemovableProp")]["old"]["value"] == 9
    assert by_op[("remove_property", "RemovableProp")]["new"] is None
    assert "Set record script MainScript property IntProp" in plan["preview"]["summary"]
    assert plan["validation"]["ok"] is True

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert applied["backupId"]

    parsed = _read_vmad(target, 0x01000801, "QUST")
    main = _props(parsed, "MainScript")
    assert main["IntProp"]["value"] == 42
    assert main["FloatProp"]["value"] == 1.25
    assert main["StringProp"]["value"] == "world"
    assert main["BoolProp"]["value"] is False
    assert main["NullProp"]["value"] is None
    assert main["IntArray"]["value"] == [3, -4, 5]
    assert main["StringArray"]["value"] == ["x", "y"]
    assert main["FloatArray"]["value"] == [0.5, 2.25]
    assert main["BoolArray"]["value"] == [True, False, True]
    assert main["NewInt"]["type"] == "Int"
    assert main["NewInt"]["value"] == 5
    assert main["NewStringArray"]["value"] == ["alpha", "beta"]
    assert main["NewBoolArray"]["value"] == [True, False]
    assert main["NewFloatArray"]["value"] == [0.5, 3.5]
    assert "RemovableProp" not in main
    assert "RemovableObject" not in main
    # Untouched script, properties, aliases, and fragments remain intact.
    second = _props(parsed, "SecondScript")
    assert second["KeepInt"]["value"] == 123
    assert second["KeepString"]["value"] == "keep"
    assert parsed["fragments"]["fileName"] == "QF_VmadQuest_01000801"
    assert len(parsed["fragments"]["fragments"]) == 2
    assert len(parsed["fragments"]["aliases"]) == 2
    # VMAD stays in the same subrecord slot and other subrecords stay unchanged.
    after_subrecords = _subrecords(target, 0x01000801)
    assert [sig for sig, _ in after_subrecords] == [sig for sig, _ in before_subrecords]
    assert after_subrecords[0] == before_subrecords[0]
    assert after_subrecords[2] == before_subrecords[2]


def test_object_property_values_accept_formid_editorid_and_symbol(
    target: Path,
) -> None:
    created = editing.create_record(
        "VmadFixture.esp",
        signature="STAT",
        editor_id="SymTargetStat",
        subrecords=[
            {"signature": "EDID", "payload": {"text": "SymTargetStat"}},
            {"signature": "OBND", "payload": {"bytes": [0] * 12}},
        ],
        symbol="$sym_stat",
    )
    plan_id = created["planId"]
    symbol_raw = int(created["formId"], 16)
    assert target.read_bytes() != b""

    operations = [
        {
            "op": "set_property",
            "script": "MainScript",
            "property": "ObjectProp",
            "value": "0x00000800",
        },
        {
            "op": "set_property",
            "script": "MainScript",
            "property": "ObjectArray",
            "value": ["OwnStat", "$sym_stat", None, {"alias": 2}],
        },
        {
            "op": "add_property",
            "script": "MainScript",
            "property": "TargetObject",
            "type": "Object",
            "value": "$sym_stat",
        },
        {
            "op": "add_property",
            "script": "MainScript",
            "property": "TargetObjectArray",
            "type": "ObjectArray",
            "value": ["0x00000800", "OwnStat"],
        },
    ]
    preview = editing.vmad_edit(
        "VmadFixture.esp", "VmadQuest", operations, plan_id=plan_id
    )
    assert preview["status"] == "pending"
    report = preview["vmadEdit"]
    results = report["operations"]
    object_result = results[0]
    assert object_result["new"]["value"]["formId"] == "0x00000800"
    assert object_result["resolvedFormIds"][0]["rawFormId"] == "0x00000800"
    array_display = results[1]["new"]["value"]
    assert array_display[0]["formId"] == "0x01000806"
    assert array_display[1]["formId"] == created["formId"]
    assert array_display[2] is None
    assert array_display[3]["alias"] == 2
    symbol_resolution = results[2]["resolvedFormIds"][0]
    assert symbol_resolution["source"] == "symbol"
    assert symbol_resolution["symbol"] == "$sym_stat"
    assert symbol_resolution["rawFormId"] == created["formId"]
    assert results[3]["resolvedFormIds"][0]["rawFormId"] == "0x00000800"
    assert results[3]["resolvedFormIds"][1]["rawFormId"] == "0x01000806"
    assert any(
        entry["symbol"] == "$sym_stat"
        and entry["references"]
        and entry["references"][-1]["kind"] == "vmad_edit"
        for entry in preview["symbolicReferences"]
    )
    assert preview["preview"]["vmadEdit"]["resolvedFormIds"]
    assert any(
        item.get("rawFormId") == "0x00000800"
        for item in preview["vmadEdit"]["resolvedFormIds"]
    )
    assert target.read_bytes() != b""

    applied = editing.apply_plan(plan_id)
    assert applied["status"] == "applied"
    parsed = _read_vmad(target, 0x01000801, "QUST")
    main = _props(parsed, "MainScript")
    assert main["ObjectProp"]["value"] == {"rawFormId": 0x00000800, "alias": 0xFFFF}
    assert main["ObjectArray"]["value"] == [
        {"rawFormId": 0x01000806, "alias": 0xFFFF},
        {"rawFormId": symbol_raw, "alias": 0xFFFF},
        {"rawFormId": 0, "alias": 0xFFFF},
        {"rawFormId": 0, "alias": 2},
    ]
    assert main["TargetObject"]["value"] == {"rawFormId": symbol_raw, "alias": 0xFFFF}
    assert main["TargetObjectArray"]["value"] == [
        {"rawFormId": 0x00000800, "alias": 0xFFFF},
        {"rawFormId": 0x01000806, "alias": 0xFFFF},
    ]


def test_quest_alias_edits_preserve_other_aliases_and_fragments(
    target: Path,
) -> None:
    before = _read_vmad(target, 0x01000801, "QUST")
    operations = [
        {
            "op": "set_property",
            "alias": 2,
            "script": "AliasScript",
            "property": "AliasInt",
            "value": 11,
        },
        {
            "op": "set_property",
            "alias": 2,
            "script": "AliasScript",
            "property": "AliasObject",
            "value": "OwnStat",
        },
        {
            "op": "add_property",
            "alias": 2,
            "script": "AliasScript",
            "property": "AliasBool",
            "type": "Bool",
            "value": True,
        },
        {
            "op": "remove_property",
            "alias": 2,
            "script": "AliasScript",
            "property": "AliasKeep",
        },
        {
            "op": "add_alias",
            "alias": 7,
            "version": 4,
            "objectFormat": 2,
            "objectFormId": "0x01000801",
        },
        {"op": "add_script", "alias": 7, "script": "NewAliasScript"},
        {
            "op": "add_property",
            "alias": 7,
            "script": "NewAliasScript",
            "property": "Stage",
            "type": "Int",
            "value": 5,
        },
        {"op": "set_alias", "alias": 7, "version": 5, "objectFormat": 1},
        {"op": "add_alias", "alias": 8},
        {"op": "remove_alias", "alias": 8},
    ]
    plan = editing.vmad_edit("VmadFixture.esp", "VmadQuest", operations)
    assert plan["status"] == "pending"
    report = plan["vmadEdit"]
    alias_results = [item for item in report["operations"] if "alias" in item]
    assert any(item["op"] == "set_property" and item["alias"] == 2 for item in alias_results)
    assert any(
        item["op"] == "add_alias" and item["alias"] == 7 and item["new"]["alias"] == 7
        for item in alias_results
    )
    assert any(item["op"] == "remove_alias" and item["alias"] == 8 for item in alias_results)
    assert "alias 2" in plan["preview"]["summary"]

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    parsed = _read_vmad(target, 0x01000801, "QUST")
    aliases = parsed["fragments"]["aliases"]
    by_alias = {int(alias["object"]["alias"]): alias for alias in aliases}
    assert set(by_alias) == {2, 4, 7}
    alias2_scripts = {script["name"]: script for script in by_alias[2]["scripts"]}
    assert by_alias[2]["version"] == 5
    assert by_alias[2]["objectFormat"] == 1
    alias2_props = {
        prop["name"]: prop for prop in alias2_scripts["AliasScript"]["properties"]
    }
    assert alias2_props["AliasInt"]["value"] == 11
    assert alias2_props["AliasObject"]["value"] == {
        "rawFormId": 0x01000806,
        "alias": 0xFFFF,
    }
    assert alias2_props["AliasBool"]["value"] is True
    assert "AliasKeep" not in alias2_props
    # Untouched alias 4 and record scripts/fragments are identical.
    assert by_alias[4] == before["fragments"]["aliases"][1]
    assert parsed["scripts"] == before["scripts"]
    assert parsed["fragments"]["fileName"] == before["fragments"]["fileName"]
    assert parsed["fragments"]["fragments"] == before["fragments"]["fragments"]
    alias7 = by_alias[7]
    assert alias7["version"] == 5
    assert alias7["objectFormat"] == 1
    assert alias7["object"] == {"rawFormId": 0x01000801, "alias": 7}
    alias7_script = alias7["scripts"][0]
    assert alias7_script["name"] == "NewAliasScript"
    assert alias7_script["properties"][0]["name"] == "Stage"
    assert alias7_script["properties"][0]["value"] == 5


def test_quest_fragment_edits_preserve_scripts_aliases_and_other_fragments(
    target: Path,
) -> None:
    before = _read_vmad(target, 0x01000801, "QUST")
    operations = [
        {"op": "set_fragment_file", "fileName": "QF_VmadQuest_Edited"},
        {
            "op": "set_fragment",
            "kind": "stage",
            "index": 10,
            "fragmentName": "Fragment_0_Renamed",
        },
        {
            "op": "add_fragment",
            "kind": "stage",
            "stage": 30,
            "logEntry": 5,
            "scriptName": "QF_VmadQuest_Edited",
            "fragmentName": "Fragment_2",
        },
        {"op": "remove_fragment", "kind": "stage", "index": 20},
    ]
    plan = editing.vmad_edit("VmadFixture.esp", "VmadQuest", operations)
    assert plan["status"] == "pending"
    report = plan["vmadEdit"]
    assert report["operations"][0]["new"] == {
        "fileName": "QF_VmadQuest_Edited",
        "version": 2,
    }
    assert report["operations"][1]["new"]["fragmentName"] == "Fragment_0_Renamed"
    assert report["operations"][1]["new"]["scriptName"] == "QF_VmadQuest_01000801"
    assert report["operations"][2]["new"]["stage"] == 30
    assert report["operations"][3]["old"]["stage"] == 20

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    parsed = _read_vmad(target, 0x01000801, "QUST")
    fragments = parsed["fragments"]
    assert fragments["fileName"] == "QF_VmadQuest_Edited"
    stages = {entry["stage"]: entry for entry in fragments["fragments"]}
    assert set(stages) == {10, 30}
    assert stages[10]["fragmentName"] == "Fragment_0_Renamed"
    assert stages[10]["scriptName"] == "QF_VmadQuest_01000801"
    assert stages[10]["logEntry"] == 0
    assert stages[30] == {
        "kind": "stage",
        "stage": 30,
        "index": 30,
        "logEntry": 5,
        "scriptName": "QF_VmadQuest_Edited",
        "fragmentName": "Fragment_2",
    }
    assert parsed["scripts"] == before["scripts"]
    assert fragments["aliases"] == before["fragments"]["aliases"]


def test_info_scene_package_and_perk_fragment_edits(target: Path) -> None:
    info_plan = editing.vmad_edit(
        "VmadFixture.esp",
        "VmadInfo",
        [
            {"op": "remove_fragment", "kind": "end"},
            {
                "op": "add_fragment",
                "kind": "end",
                "scriptName": "InfoScript",
                "fragmentName": "FragEndNew",
            },
            {"op": "set_fragment", "kind": "begin", "fragmentName": "FragBeginNew"},
        ],
    )
    assert info_plan["status"] == "pending"
    editing.apply_plan(info_plan["planId"])
    info = _read_vmad(target, 0x01000802, "INFO")
    assert info["fragments"]["flags"] == 0x3
    assert {entry["kind"]: entry for entry in info["fragments"]["fragments"]} == {
        "begin": {
            "kind": "begin",
            "index": 0,
            "flag": 1,
            "scriptName": "InfoScript",
            "fragmentName": "FragBeginNew",
        },
        "end": {
            "kind": "end",
            "index": 1,
            "flag": 2,
            "scriptName": "InfoScript",
            "fragmentName": "FragEndNew",
        },
    }
    assert info["scripts"][0]["name"] == "InfoScript"

    scene_plan = editing.vmad_edit(
        "VmadFixture.esp",
        "VmadScene",
        [
            {"op": "set_fragment", "kind": "phase", "index": 1, "phaseFlag": 1},
            {
                "op": "add_fragment",
                "kind": "phase",
                "phase": 2,
                "phaseFlag": 2,
                "scriptName": "SceneScript",
                "fragmentName": "PhaseFrag2",
            },
            {"op": "remove_fragment", "kind": "phase", "index": 0},
        ],
    )
    assert scene_plan["status"] == "pending"
    editing.apply_plan(scene_plan["planId"])
    scene = _read_vmad(target, 0x01000803, "SCEN")
    assert scene["fragments"]["flags"] == 0x1
    scene_fragments = scene["fragments"]["fragments"]
    scene_by_kind = {(entry["kind"], entry["index"]): entry for entry in scene_fragments}
    assert scene_by_kind[("begin", 0)]["fragmentName"] == "SceneBegin"
    assert scene_by_kind[("phase", 1)]["phase"] == 1
    assert scene_by_kind[("phase", 1)]["phaseFlag"] == 1
    assert scene_by_kind[("phase", 2)]["phaseFlag"] == 2
    assert scene_by_kind[("phase", 2)]["fragmentName"] == "PhaseFrag2"
    assert ("phase", 0) not in scene_by_kind

    pack_plan = editing.vmad_edit(
        "VmadFixture.esp",
        "VmadPackage",
        [
            {"op": "remove_fragment", "kind": "begin"},
            {
                "op": "add_fragment",
                "kind": "change",
                "scriptName": "PackScript",
                "fragmentName": "PackChange",
            },
        ],
    )
    assert pack_plan["status"] == "pending"
    editing.apply_plan(pack_plan["planId"])
    package = _read_vmad(target, 0x01000804, "PACK")
    assert package["fragments"]["flags"] == 0x4
    assert package["fragments"]["fragments"] == [
        {
            "kind": "change",
            "index": 2,
            "flag": 4,
            "scriptName": "PackScript",
            "fragmentName": "PackChange",
        }
    ]

    perk_plan = editing.vmad_edit(
        "VmadFixture.esp",
        "VmadPerk",
        [
            {"op": "set_fragment", "kind": "perk", "fragmentIndex": 1, "fragmentName": "PerkFrag1New"},
            {
                "op": "add_fragment",
                "kind": "perk",
                "fragmentIndex": 2,
                "scriptName": "PerkScript",
                "fragmentName": "PerkFrag2",
            },
            {"op": "remove_fragment", "kind": "perk", "index": 0},
        ],
    )
    assert perk_plan["status"] == "pending"
    editing.apply_plan(perk_plan["planId"])
    perk = _read_vmad(target, 0x01000805, "PERK")
    assert [entry["index"] for entry in perk["fragments"]["fragments"]] == [1, 2]
    assert perk["fragments"]["fragments"][0]["fragmentName"] == "PerkFrag1New"
    assert perk["fragments"]["fragments"][1]["fragmentName"] == "PerkFrag2"


def test_add_script_creates_vmad_when_record_has_none(target: Path) -> None:
    before = _subrecords(target, 0x0100080A)
    assert all(sig != b"VMAD" for sig, _ in before)
    plan = editing.vmad_edit(
        "VmadFixture.esp",
        "NoVmadQuest",
        [
            {"op": "add_script", "script": "NewQuestScript"},
            {
                "op": "add_property",
                "script": "NewQuestScript",
                "property": "Stage",
                "type": "Int",
                "value": 15,
            },
        ],
    )
    assert plan["status"] == "pending"
    assert plan["vmadEdit"]["createdVmad"] is True
    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    parsed = _read_vmad(target, 0x0100080A, "QUST")
    assert parsed["scripts"][0]["name"] == "NewQuestScript"
    assert parsed["scripts"][0]["properties"][0]["value"] == 15
    after = _subrecords(target, 0x0100080A)
    assert [sig for sig, _ in after[: len(before)]] == [sig for sig, _ in before]
    assert after[-1][0] == b"VMAD"


def test_malformed_and_unsupported_vmad_errors_write_nothing(target: Path) -> None:
    before = target.read_bytes()
    assert editing.list_plans() == []

    with pytest.raises(EditingError) as exc_info:
        editing.vmad_edit(
            "VmadFixture.esp",
            "BadVmad",
            [
                {
                    "op": "add_property",
                    "script": "MainScript",
                    "property": "Value",
                    "type": "Int",
                    "value": 1,
                }
            ],
            apply=True,
        )
    error = exc_info.value
    assert error.code == "invalid_vmad"
    assert "Malformed VMAD" in error.message
    assert target.read_bytes() == before
    assert editing.list_plans() == []
    assert editing.list_backups() == []

    with pytest.raises(EditingError) as exc_info:
        editing.vmad_edit(
            "VmadFixture.esp",
            "OddMarkerQuest",
            [
                {
                    "op": "set_property",
                    "script": "MainScript",
                    "property": "IntProp",
                    "value": 2,
                }
            ],
            apply=True,
        )
    assert exc_info.value.code == "vmad_unsupported_layout"
    assert "round-trip" in exc_info.value.message
    assert target.read_bytes() == before
    assert editing.list_plans() == []
    assert editing.list_backups() == []

    with pytest.raises(EditingError) as exc_info:
        editing.vmad_edit(
            "VmadFixture.esp",
            "TrailingVmad",
            [
                {
                    "op": "set_property",
                    "script": "TrailingScript",
                    "property": "Value",
                    "value": 2,
                }
            ],
        )
    assert exc_info.value.code == "vmad_unsupported_layout"
    assert target.read_bytes() == before
    assert editing.list_plans() == []


def test_invalid_operations_return_clear_errors_without_plan_writes(
    target: Path,
) -> None:
    before = target.read_bytes()
    invalid_cases: list[tuple[list[dict], str]] = [
        ([{"op": "bogus"}], "invalid_operation"),
        ([{"op": "set_property", "script": "MainScript", "property": "Missing", "value": 1}], "property_not_found"),
        (
            [
                {
                    "op": "add_property",
                    "script": "MainScript",
                    "property": "IntProp",
                    "type": "Int",
                    "value": 1,
                }
            ],
            "property_exists",
        ),
        (
            [
                {
                    "op": "add_property",
                    "script": "MainScript",
                    "property": "BadType",
                    "type": "Bogus",
                    "value": 1,
                }
            ],
            "invalid_property_type",
        ),
        (
            [
                {
                    "op": "set_property",
                    "script": "MainScript",
                    "property": "IntProp",
                    "value": 0x80000000,
                }
            ],
            "invalid_value",
        ),
        (
            [
                {
                    "op": "set_property",
                    "script": "MainScript",
                    "property": "FloatProp",
                    "value": math.nan,
                }
            ],
            "invalid_value",
        ),
        (
            [
                {
                    "op": "set_property",
                    "script": "MainScript",
                    "property": "StringProp",
                    "value": "bad\x00text",
                }
            ],
            "invalid_value",
        ),
        (
            [
                {
                    "op": "set_property",
                    "script": "MainScript",
                    "property": "ObjectProp",
                    "value": "$missing_symbol",
                }
            ],
            "unknown_symbol",
        ),
        (
            [{"op": "remove_script", "script": "MissingScript"}],
            "script_not_found",
        ),
        (
            [
                {
                    "op": "set_property",
                    "alias": 99,
                    "script": "AliasScript",
                    "property": "AliasInt",
                    "value": 1,
                }
            ],
            "alias_not_found",
        ),
    ]
    for index, (operations, expected_code) in enumerate(invalid_cases):
        with pytest.raises(EditingError) as exc_info:
            editing.vmad_edit("VmadFixture.esp", "VmadQuest", operations)
        assert exc_info.value.code == expected_code, (index, exc_info.value.to_dict())
        assert exc_info.value.message
    with pytest.raises(EditingError) as exc_info:
        editing.vmad_edit(
            "VmadFixture.esp",
            "VmadQuest",
            [{"op": "remove_fragment", "kind": "stage", "index": 999}],
        )
    assert exc_info.value.code == "fragment_not_found"
    with pytest.raises(EditingError) as exc_info:
        editing.vmad_edit(
            "VmadFixture.esp",
            "OwnStat",
            [{"op": "set_fragment_file", "fileName": "QF_Bad"}],
        )
    assert exc_info.value.code == "fragment_not_supported"
    with pytest.raises(EditingError) as exc_info:
        editing.vmad_edit(
            "VmadFixture.esp",
            "OwnStat",
            [{"op": "add_alias", "alias": 1}],
        )
    assert exc_info.value.code == "alias_not_supported"
    with pytest.raises(EditingError) as exc_info:
        editing.vmad_edit(
            "VmadFixture.esp",
            "VmadQuest",
            [{"op": "set_property", "alias": 2, "script": "AliasScript", "property": "AliasInt", "value": 1}],
            plan_id="plan_missing",
        )
    assert exc_info.value.code == "plan_not_found"

    assert target.read_bytes() == before
    assert editing.list_plans() == []
    assert editing.list_backups() == []


def test_vmad_edit_tool_registers_and_resolves_engine_formids(
    target: Path,
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import vmad_edit as vmad_edit_module

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_vmad_edit" in tools
    schema = tools["skyrim_vmad_edit"].input_schema
    assert {"plugin", "record", "operations"}.issubset(schema["properties"])

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, object] = {}

        def tool(self, annotations=None):
            def decorate(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    class FakeEngine:
        lock = threading.RLock()

        def _resolve_identity(self, query):
            if str(query).strip() == "TargetStat":
                return {
                    "origin": "Skyrim.esm",
                    "object_id": 0x000800,
                    "record": {
                        "origin": "Skyrim.esm",
                        "object_id": 0x000800,
                        "signature": "STAT",
                        "editor_id": "TargetStat",
                        "plugin": "Skyrim.esm",
                        "plugin_display": "Skyrim.esm",
                    },
                }
            raise RuntimeError("not indexed")

    fake = FakeMCP()
    vmad_edit_module.register(
        fake,
        lambda ctx, fn: fn(FakeEngine()),
        object(),
        object(),
    )
    result = fake.tools["skyrim_vmad_edit"](
        None,
        "VmadFixture.esp",
        "VmadQuest",
        [
            {
                "op": "set_property",
                "script": "MainScript",
                "property": "ObjectProp",
                "value": "TargetStat",
            },
            {
                "op": "set_property",
                "script": "MainScript",
                "property": "ObjectArray",
                "value": ["TargetStat", "OwnStat"],
            },
        ],
    )
    assert result["ok"] is True
    assert result["status"] == "pending"
    resolved = result["resolvedFormIds"]
    assert resolved[0]["query"] == "TargetStat"
    assert resolved[0]["rawFormId"] == "0x00000800"
    assert resolved[0]["origin"] == "Skyrim.esm"
    assert resolved[0]["signature"] == "STAT"
    assert resolved[0]["editorId"] == "TargetStat"
    assert result["vmadEdit"]["operations"][1]["resolvedFormIds"][0]["elementIndex"] == 0
    assert result["vmadEdit"]["operations"][1]["resolvedFormIds"][1]["rawFormId"] == "0x01000806"

    refused = fake.tools["skyrim_vmad_edit"](
        None,
        "VmadFixture.esp",
        "BadVmad",
        [
            {
                "op": "add_property",
                "script": "S",
                "property": "P",
                "type": "Int",
                "value": 1,
            }
        ],
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "invalid_vmad"


def test_reopened_plugin_decodes_with_existing_vmad_formatter(
    target: Path,
) -> None:
    from skyrim_modding_mcp.vmad import format_vmad

    plan = editing.vmad_edit(
        "VmadFixture.esp",
        "VmadQuest",
        [
            {
                "op": "set_property",
                "script": "MainScript",
                "property": "IntProp",
                "value": 99,
            },
            {
                "op": "add_property",
                "alias": 2,
                "script": "AliasScript",
                "property": "AliasNew",
                "type": "String",
                "value": "new",
            },
        ],
        apply=True,
    )
    assert plan["status"] == "applied"
    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(0x01000801)
        assert record is not None
        sub = record.find_subrecord(b"VMAD")
        assert sub is not None
        raw = bytes(sub.raw_bytes)
    parsed = parse_vmad(raw, record_type="QUST")
    formatted = format_vmad(
        parsed,
        lambda raw_form_id, alias: {
            "formId": f"0x{raw_form_id:08X}",
            "resolved": True,
        },
    )
    assert formatted["scripts"][0]["name"] == "MainScript"
    props = {prop["name"]: prop for prop in formatted["scripts"][0]["properties"]}
    assert props["IntProp"]["value"] == 99
    assert formatted["aliases"][0]["alias"] == 2
    alias_props = {
        prop["name"]: prop for prop in formatted["aliases"][0]["scripts"][0]["properties"]
    }
    assert alias_props["AliasNew"]["value"] == "new"
    assert formatted["stageFragments"][0]["fragmentName"] == "Fragment_0"
