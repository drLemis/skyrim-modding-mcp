"""Unit tests for active-record script attachment search."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import vmad_search
from skyrim_modding_mcp.engine import Engine, EngineError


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


def _quest(editor_id: str, form_id: int, vmad: bytes | None = None) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    if vmad is not None:
        payload += _sub(b"VMAD", vmad)
    return _record(b"QUST", payload, form_id)


def _stat(editor_id: str, form_id: int, full: str | None = None) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    if full is not None:
        payload += _sub(b"FULL", full.encode("utf-8") + b"\x00")
    return _record(b"STAT", payload, form_id)


def _make_test_plugins(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)

    base_vmad = _vmad(
        [
            _script(
                "BaseScript",
                [_prop("BaseCount", 3, 5)],
            )
        ]
    )
    skyrim = _plugin(
        [],
        [
            _group(
                b"STAT",
                [
                    _stat("TargetStat", 0x00000800, "Target Name"),
                    _stat("UnusedStat", 0x00000803),
                ],
            ),
            _group(b"QUST", [_quest("BaseQuest", 0x00001000, base_vmad)]),
        ],
    )
    (data_dir / "Skyrim.esm").write_bytes(skyrim)

    quest_a_vmad = _vmad(
        [
            _script(
                "ScriptA",
                [
                    _prop("ObjectProp", 1, (0x00000800, 0xFFFF)),
                    _prop("IntProp", 3, 7),
                    _prop("StringProp", 2, "hello"),
                    _prop("FloatProp", 4, 0.5),
                    _prop("BoolProp", 5, True),
                    _prop(
                        "ObjectArray",
                        11,
                        [(0x00000800, 0xFFFF), (0x01000802, 0xFFFF)],
                    ),
                ],
            ),
            _script(
                "ScriptB",
                [
                    _prop("PropB", 3, 3),
                    _prop("TargetB", 1, (0x01000802, 0xFFFF)),
                ],
            ),
        ]
    )
    quest_b_vmad = _vmad(
        [
            _script(
                "ScriptA",
                [
                    _prop("PropX", 2, "x"),
                    _prop("Targets", 11, [(0x00000800, 0xFFFF)]),
                ],
            ),
            _script(
                "ScriptC",
                [_prop("OnlyC", 3, 11)],
            ),
        ]
    )
    override_vmad = _vmad(
        [
            _script(
                "OverrideScript",
                [_prop("NewProp", 3, 1)],
            )
        ]
    )
    mod_a = _plugin(
        ["Skyrim.esm"],
        [
            _group(b"STAT", [_stat("OwnStat", 0x01000802, "Own Name")]),
            _group(
                b"QUST",
                [
                    _quest("QuestA", 0x01000801, quest_a_vmad),
                    _quest("QuestB", 0x01000805, quest_b_vmad),
                    _quest("BaseQuest", 0x00001000, override_vmad),
                    _quest("NoScriptQuest", 0x01000806),
                ],
            ),
        ],
    )
    (data_dir / "ModA.esp").write_bytes(mod_a)

    quest_c_vmad = _vmad(
        [
            _script(
                "ScriptA",
                [
                    _prop("ObjectProp", 1, (0x00000800, 0xFFFF)),
                    _prop("IntProp", 3, 9),
                ],
            )
        ]
    )
    bad_quest = _quest("BadVmadQuest", 0x01000901, b"\x09\x00")
    mod_b = _plugin(
        ["Skyrim.esm"],
        [
            _group(
                b"QUST",
                [_quest("QuestC", 0x01000900, quest_c_vmad), bad_quest],
            )
        ],
    )
    (data_dir / "ModB.esp").write_bytes(mod_b)


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    game_dir = tmp_path / "Skyrim Special Edition"
    data_dir = game_dir / "Data"
    _make_test_plugins(data_dir)
    loadorder_path = tmp_path / "loadorder.txt"
    loadorder_path.write_text(
        "Skyrim.esm\nModA.esp\nModB.esp\n", encoding="utf-8"
    )
    eng = Engine()
    try:
        result = eng.configure(
            game_dir=str(game_dir),
            loadorder_txt=str(loadorder_path),
            wait_seconds=15,
        )
        assert result["index_ready"] is True
        yield eng
    finally:
        eng.shutdown()


def test_find_by_script_name_groups_by_record_and_uses_winning_plugin(
    engine: Engine,
) -> None:
    result = vmad_search.find_script_attachments(engine, script="ScriptA")

    assert result["ok"] is True
    assert result["count"] == 3
    assert result["totalMatched"] == 3
    assert result["truncated"] is False
    by_editor = {item["editorId"]: item for item in result["results"]}
    assert set(by_editor) == {"QuestA", "QuestB", "QuestC"}

    quest_a = by_editor["QuestA"]
    assert quest_a["refId"] == "0x01000801"
    assert quest_a["objectId"] == "0x000801"
    assert quest_a["signature"] == "QUST"
    assert quest_a["winningPlugin"] == "ModA.esp"
    assert quest_a["sourcePlugin"] == "ModA.esp"
    assert "definitionPlugin" not in quest_a
    assert [item["name"] for item in quest_a["scripts"]] == ["ScriptA"]
    props = {item["name"]: item for item in quest_a["scripts"][0]["properties"]}
    assert set(props) == {
        "ObjectProp",
        "IntProp",
        "StringProp",
        "FloatProp",
        "BoolProp",
        "ObjectArray",
    }
    assert props["IntProp"]["value"] == 7

    quest_c = by_editor["QuestC"]
    assert quest_c["winningPlugin"] == "ModB.esp"
    assert quest_c["sourcePlugin"] == "ModB.esp"
    assert [item["name"] for item in quest_c["scripts"]] == ["ScriptA"]

    # The active BaseQuest copy overrides Skyrim.esm and drops BaseScript.
    old = vmad_search.find_script_attachments(engine, script="BaseScript")
    assert old["count"] == 0
    assert old["results"] == []
    assert "hint" in old

    override = vmad_search.find_script_attachments(engine, script="OverrideScript")
    assert override["count"] == 1
    base = override["results"][0]
    assert base["editorId"] == "BaseQuest"
    assert base["refId"] == "0x00001000"
    assert base["winningPlugin"] == "ModA.esp"
    assert base["definitionPlugin"] == "Skyrim.esm"
    assert base["sourcePlugin"] == "ModA.esp"


def test_find_by_property_name_lists_matching_properties_and_values(
    engine: Engine,
) -> None:
    result = vmad_search.find_script_attachments(engine, property_name="ObjectProp")

    assert result["count"] == 2
    by_editor = {item["editorId"]: item for item in result["results"]}
    assert set(by_editor) == {"QuestA", "QuestC"}

    quest_a = by_editor["QuestA"]
    assert [s["name"] for s in quest_a["scripts"]] == ["ScriptA"]
    props = quest_a["scripts"][0]["properties"]
    assert len(props) == 1
    prop = props[0]
    assert prop["name"] == "ObjectProp"
    assert prop["type"] == "Object"
    value = prop["value"]
    assert value["formId"] == "0x00000800"
    assert value["objectId"] == "0x000800"
    assert value["signature"] == "STAT"
    assert value["editorId"] == "TargetStat"
    assert value["name"] == "Target Name"
    assert value["sourcePlugin"] == "Skyrim.esm"

    quest_c = by_editor["QuestC"]
    assert quest_c["scripts"][0]["properties"][0]["value"]["editorId"] == "TargetStat"

    ints = vmad_search.find_script_attachments(engine, property_name="IntProp")
    int_values = {
        (item["editorId"], item["scripts"][0]["properties"][0]["value"])
        for item in ints["results"]
    }
    assert int_values == {("QuestA", 7), ("QuestC", 9)}

    # Property search finds a property on a secondary script only.
    prop_b = vmad_search.find_script_attachments(engine, property_name="PropB")
    assert prop_b["count"] == 1
    assert prop_b["results"][0]["editorId"] == "QuestA"
    assert [s["name"] for s in prop_b["results"][0]["scripts"]] == ["ScriptB"]
    assert prop_b["results"][0]["scripts"][0]["properties"][0]["value"] == 3

    # Combining script and property narrows the matching script.
    combined = vmad_search.find_script_attachments(
        engine, script="ScriptB", property_name="TargetB"
    )
    assert combined["count"] == 1
    assert combined["results"][0]["scripts"][0]["properties"][0]["name"] == "TargetB"


def test_find_by_formid_property_value_resolves_target_and_references(
    engine: Engine,
) -> None:
    result = vmad_search.find_script_attachments(engine, formid="0x00000800")

    assert result["ok"] is True
    assert result["target"]["refId"] == "0x00000800"
    assert result["target"]["signature"] == "STAT"
    assert result["target"]["editorId"] == "TargetStat"
    assert result["target"]["winningPlugin"] == "Skyrim.esm"
    assert result["count"] == 3
    by_editor = {item["editorId"]: item for item in result["results"]}
    assert set(by_editor) == {"QuestA", "QuestB", "QuestC"}

    quest_a = by_editor["QuestA"]
    scripts = {s["name"]: s for s in quest_a["scripts"]}
    assert set(scripts) == {"ScriptA"}
    props = scripts["ScriptA"]["properties"]
    assert {p["name"] for p in props} == {"ObjectProp", "ObjectArray"}
    by_prop = {p["name"]: p for p in props}
    assert by_prop["ObjectProp"]["value"]["editorId"] == "TargetStat"
    assert by_prop["ObjectArray"]["value"][0]["editorId"] == "TargetStat"

    quest_b = by_editor["QuestB"]
    assert [s["name"] for s in quest_b["scripts"]] == ["ScriptA"]
    assert [p["name"] for p in quest_b["scripts"][0]["properties"]] == ["Targets"]

    # EditorID resolution works too.
    by_editorid = vmad_search.find_script_attachments(engine, formid="TargetStat")
    assert by_editorid["target"]["refId"] == "0x00000800"
    assert {item["editorId"] for item in by_editorid["results"]} == {
        "QuestA",
        "QuestB",
        "QuestC",
    }

    # Plugin-local FormID resolves to the ModA-owned target.
    own = vmad_search.find_script_attachments(engine, formid="0x01000802")
    assert own["target"]["editorId"] == "OwnStat"
    assert own["count"] == 1
    assert own["results"][0]["editorId"] == "QuestA"
    names = {s["name"] for s in own["results"][0]["scripts"]}
    assert names == {"ScriptA", "ScriptB"}
    script_a = {
        s["name"]: s for s in own["results"][0]["scripts"]
    }["ScriptA"]
    assert [p["name"] for p in script_a["properties"]] == ["ObjectArray"]

    # A valid target with no property references returns an empty result set.
    unused = vmad_search.find_script_attachments(engine, formid="UnusedStat")
    assert unused["ok"] is True
    assert unused["target"]["editorId"] == "UnusedStat"
    assert unused["count"] == 0
    assert unused["results"] == []
    assert "hint" in unused


def test_find_by_script_name_no_matches_and_validation(engine: Engine) -> None:
    missing_script = vmad_search.find_script_attachments(
        engine, script="NoSuchScript"
    )
    assert missing_script["ok"] is True
    assert missing_script["count"] == 0
    assert missing_script["totalMatched"] == 0
    assert missing_script["results"] == []
    assert "hint" in missing_script

    missing_prop = vmad_search.find_script_attachments(
        engine, property_name="NoSuchProperty"
    )
    assert missing_prop["count"] == 0
    assert missing_prop["results"] == []

    with pytest.raises(EngineError, match="Provide at least one"):
        vmad_search.find_script_attachments(engine)

    # Limit bounds results while totalMatched reports the full count.
    limited = vmad_search.find_script_attachments(engine, script="ScriptA", limit=1)
    assert limited["count"] == 1
    assert limited["totalMatched"] == 3
    assert limited["truncated"] is True


def test_find_attachments_warns_on_bad_vmad_and_keeps_valid_matches(
    engine: Engine,
) -> None:
    result = vmad_search.find_script_attachments(engine, script="ScriptA")
    assert result["count"] == 3
    assert result["scanned"]["plugins"] == 3
    assert result["scanned"]["records"] == 10
    assert any(
        "ModB.esp" in warning and "0x01000901" in warning
        for warning in result["warnings"]
    )
    assert all(item["editorId"] != "BadVmadQuest" for item in result["results"])


def test_tool_module_registers_script_attachments_tool() -> None:
    from skyrim_modding_mcp.tool_modules import vmad_search as tool_module

    class FakeMCP:
        def __init__(self) -> None:
            self.names: list[str] = []

        def tool(self, annotations=None):
            def decorator(fn):
                self.names.append(fn.__name__)
                return fn

            return decorator

    mcp = FakeMCP()
    tool_module.register(mcp, lambda ctx, fn: fn(None), object(), object())
    assert mcp.names == ["skyrim_find_script_attachments"]


def test_server_registers_script_attachments_tool() -> None:
    import asyncio

    from skyrim_modding_mcp import server

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_find_script_attachments" in tools
    schema = tools["skyrim_find_script_attachments"].input_schema
    for name in ("script", "property_name", "formid"):
        assert name in schema["properties"]
        assert {"type": "string"} in schema["properties"][name]["anyOf"]
    assert schema["properties"]["limit"]["type"] == "integer"
