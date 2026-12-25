"""Unit tests for forward record reference scanning."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import forward_refs
from skyrim_modding_mcp.engine import Engine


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
    form_id: int,
    alias_id: int,
    scripts: list[bytes],
    *,
    main_object_format: int = 2,
    version: int = 5,
    object_format: int = 2,
) -> bytes:
    return (
        _object_bytes(form_id, alias_id, main_object_format)
        + struct.pack("<HHH", version, object_format, len(scripts))
        + b"".join(scripts)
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


def _stat(editor_id: str, form_id: int, full: str | None = None) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    if full is not None:
        payload += _sub(b"FULL", full.encode("utf-8") + b"\x00")
    return _record(b"STAT", payload, form_id)


def _refr(editor_id: str, form_id: int, base_form_id: int) -> bytes:
    payload = (
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
        + _sub(b"NAME", struct.pack("<I", base_form_id))
        + _sub(b"DATA", struct.pack("<6f", 0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
    )
    return _record(b"REFR", payload, form_id)


def _quest(editor_id: str, form_id: int, vmad: bytes) -> bytes:
    payload = (
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
        + _sub(b"VMAD", vmad)
    )
    return _record(b"QUST", payload, form_id)


def _make_plugins(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)

    skyrim = _plugin(
        [],
        [
            _group(
                b"STAT",
                [
                    _stat("TargetStat", 0x00000800, "Target Name"),
                    _stat("OtherStat", 0x00000801, "Other Name"),
                ],
            )
        ],
    )
    (data_dir / "Skyrim.esm").write_bytes(skyrim)

    quest_vmad = _vmad(
        [
            _script(
                "QuestScript",
                [
                    _prop("Target", 1, (0x00000800, 0xFFFF)),
                    _prop(
                        "Targets",
                        11,
                        [
                            (0x00000800, 0x0002),
                            (0x01000800, 0xFFFF),
                            (0x00000F00, 0xFFFF),
                        ],
                    ),
                ],
            )
        ],
        tail=_qust_tail(
            "QF_RefQuest_01000900",
            [(10, 0, "QF_RefQuest_01000900", "Fragment_0")],
            [
                _alias_section(
                    0x00000801,
                    1,
                    [
                        _script(
                            "AliasScript",
                            [_prop("AliasTarget", 1, (0x01000800, 0xFFFF))],
                        )
                    ],
                )
            ],
        ),
    )
    mod_a = _plugin(
        ["Skyrim.esm"],
        [
            _group(
                b"STAT",
                [_stat("ModStat", 0x01000800, "Mod Stat Name")],
            ),
            _group(
                b"REFR",
                [
                    _refr("RefField", 0x01000801, 0x00000800),
                    _refr("NullRef", 0x01000802, 0),
                ],
            ),
            _group(
                b"QUST",
                [_quest("RefQuest", 0x01000900, quest_vmad)],
            ),
        ],
    )
    (data_dir / "ModA.esp").write_bytes(mod_a)

    mod_b = _plugin(
        ["Skyrim.esm"],
        [
            _group(
                b"STAT",
                [_stat("TargetStat", 0x00000800, "Winning Name")],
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
    _make_plugins(data_dir)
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


def test_record_references_lists_decoded_field_target(engine: Engine) -> None:
    result = forward_refs.record_references(engine, "RefField")

    assert result["ok"] is True
    assert result["query"] == "RefField"
    assert result["editorId"] == "RefField"
    assert result["signature"] == "REFR"
    assert result["winningPlugin"] == "ModA.esp"
    assert result["count"] == len(result["references"]) == 1
    assert result["unresolvedCount"] == 0

    entry = result["references"][0]
    assert entry["fieldPath"] == "Base"
    assert entry["status"] == "resolved"
    assert entry["resolved"] is True
    assert entry["rawFormId"] == "0x00000800"
    assert entry["formId"] == "0x00000800"
    assert entry["objectId"] == "0x000800"
    assert entry["sourcePlugin"] == "Skyrim.esm"
    assert entry["signature"] == "STAT"
    assert entry["editorId"] == "TargetStat"
    assert entry["name"] == "Winning Name"
    assert entry["winningPlugin"] == "ModB.esp"


def test_record_references_skips_null_formids(engine: Engine) -> None:
    result = forward_refs.record_references(engine, "NullRef")
    assert result["ok"] is True
    assert result["count"] == 0
    assert result["references"] == []
    assert result["unresolvedCount"] == 0


def test_record_references_accepts_local_formid_with_source_plugin(
    engine: Engine,
) -> None:
    by_formid = forward_refs.record_references(
        engine, "0x00000801", plugin="ModA.esp"
    )
    assert by_formid["editorId"] == "RefField"
    assert by_formid["objectId"] == "0x000801"
    assert by_formid["winningPlugin"] == "ModA.esp"
    assert by_formid["count"] == 1

    by_prefix = forward_refs.record_references(
        engine, "ModA.esp:0x01000801"
    )
    assert by_prefix["editorId"] == "RefField"
    assert by_prefix["references"] == by_formid["references"]


def test_record_references_scans_vmad_properties_fragments_and_nested_values(
    engine: Engine,
) -> None:
    result = forward_refs.record_references(engine, "RefQuest")
    assert result["ok"] is True
    assert result["editorId"] == "RefQuest"
    assert result["signature"] == "QUST"
    assert result["winningPlugin"] == "ModA.esp"
    assert result["count"] == len(result["references"]) == 6
    assert result["unresolvedCount"] == 1

    by_path = {item["fieldPath"]: item for item in result["references"]}
    assert set(by_path) == {
        "VMAD / QuestScript / Target",
        "VMAD / QuestScript / Targets[0]",
        "VMAD / QuestScript / Targets[1]",
        "VMAD / QuestScript / Targets[2]",
        "VMAD / Alias 1 / Object",
        "VMAD / Alias 1 / AliasScript / AliasTarget",
    }

    target = by_path["VMAD / QuestScript / Target"]
    assert target["signature"] == "STAT"
    assert target["editorId"] == "TargetStat"
    assert target["name"] == "Winning Name"
    assert target["winningPlugin"] == "ModB.esp"
    assert target["status"] == "resolved"
    assert target["rawFormId"] == "0x00000800"

    duplicate = by_path["VMAD / QuestScript / Targets[0]"]
    assert duplicate["editorId"] == "TargetStat"
    assert duplicate["winningPlugin"] == "ModB.esp"
    assert duplicate["alias"] == 2

    nested = by_path["VMAD / QuestScript / Targets[1]"]
    assert nested["editorId"] == "ModStat"
    assert nested["name"] == "Mod Stat Name"
    assert nested["winningPlugin"] == "ModA.esp"
    assert nested["formId"] == "0x01000800"
    assert nested["rawFormId"] == "0x01000800"

    unresolved = by_path["VMAD / QuestScript / Targets[2]"]
    assert unresolved["status"] == "unresolved"
    assert unresolved["resolved"] is False
    assert unresolved["rawFormId"] == "0x00000F00"
    assert unresolved["signature"] is None
    assert unresolved["editorId"] is None
    assert unresolved["name"] is None
    assert unresolved["winningPlugin"] is None

    alias_object = by_path["VMAD / Alias 1 / Object"]
    assert alias_object["signature"] == "STAT"
    assert alias_object["editorId"] == "OtherStat"
    assert alias_object["name"] == "Other Name"
    assert alias_object["winningPlugin"] == "Skyrim.esm"

    alias_property = by_path["VMAD / Alias 1 / AliasScript / AliasTarget"]
    assert alias_property["editorId"] == "ModStat"
    assert alias_property["name"] == "Mod Stat Name"
    assert alias_property["winningPlugin"] == "ModA.esp"


def test_record_references_preserves_duplicate_targets(engine: Engine) -> None:
    result = forward_refs.record_references(engine, "RefQuest")
    duplicates = [
        item
        for item in result["references"]
        if item.get("editorId") == "TargetStat"
    ]
    assert [item["fieldPath"] for item in duplicates] == [
        "VMAD / QuestScript / Target",
        "VMAD / QuestScript / Targets[0]",
    ]
    assert all(item["winningPlugin"] == "ModB.esp" for item in duplicates)


def test_record_references_rejects_unknown_editor_id(engine: Engine) -> None:
    from skyrim_modding_mcp.engine import EngineError

    with pytest.raises(EngineError):
        forward_refs.record_references(engine, "NoSuchRecord")


def test_tool_module_registers_record_references_tool() -> None:
    from skyrim_modding_mcp.tool_modules import forward_refs as tool_module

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
    assert mcp.names == ["skyrim_record_references"]


def test_server_registers_record_references_tool() -> None:
    import asyncio

    from skyrim_modding_mcp import server

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_record_references" in tools
    schema = tools["skyrim_record_references"].input_schema
    assert schema["required"] == ["query"]
    assert set(schema["properties"]) == {"query", "plugin"}
