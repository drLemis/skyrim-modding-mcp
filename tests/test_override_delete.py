"""Tests for record override copy and record delete."""

from __future__ import annotations

import asyncio
import struct
import zlib
from pathlib import Path
from types import SimpleNamespace

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import EditingError

COMPRESSED_FLAG = 0x00040000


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


def _stat(form_id: int, editor_id: str, value: int = 5) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    payload += _sub(b"DATA", struct.pack("<I", value))
    return _record(b"STAT", form_id, payload)


def _compressed_stat(form_id: int, editor_id: str) -> bytes:
    inner = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    inner += _sub(b"DATA", struct.pack("<I", 7))
    data = struct.pack("<I", len(inner)) + zlib.compress(inner)
    return _record(b"STAT", form_id, data, flags=COMPRESSED_FLAG)


def _misc(form_id: int, editor_id: str) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    return _record(b"MISC", form_id, payload)


def _group(
    label: bytes, children: list[bytes], *, group_type: int = 0
) -> bytes:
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
    description: str = "Synthetic plugin",
    compressed: bool = False,
) -> bytes:
    body = b"".join(groups)
    record_count = _count_records(body)
    subrecords = _sub(
        b"HEDR", struct.pack("<fII", 1.71, record_count, 0x1000)
    )
    for master in masters:
        subrecords += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        subrecords += _sub(b"DATA", b"\x00" * 8)
    if description:
        subrecords += _sub(b"SNAM", description.encode("utf-8") + b"\x00")
    header = struct.pack(
        "<4sIIIHHHH",
        b"TES4",
        len(subrecords),
        0,
        0,
        0,
        0,
        44,
        0,
    )
    return header + subrecords + body


def _record_ids(path: Path, masters: list[str]) -> list[tuple[bytes, int]]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        found: list[tuple[bytes, int]] = []

        def walk(groups):
            for group in groups:
                for child in group:
                    if isinstance(child, bk.Group):
                        walk([child])
                    else:
                        found.append((bytes(child.signature), int(child.form_id)))

        walk(list(plugin.groups))
    return sorted(found)


def _editor_id(path: Path, raw_form_id: int) -> str | None:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(raw_form_id)
        return record.editor_id if record is not None else None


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


def test_override_from_master_previews_and_applies(
    home: Path, workspace: Path
) -> None:
    master = workspace / "Skyrim.esm"
    master.write_bytes(
        _plugin_bytes(
            [],
            [
                _group(b"STAT", [_stat(0x00000800, "MasterStat")]),
                _group(b"MISC", [_misc(0x00000900, "MasterMisc")]),
            ],
        )
    )
    target = workspace / "Target.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"MISC", [_misc(0x00000901, "TargetMisc")])],
        )
    )
    original = target.read_bytes()

    plan = editing.override_record("Skyrim.esm", "0x00000800", "Target.esp")

    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "override_record"
    assert plan["origin"] == "Skyrim.esm"
    assert plan["objectId"] == "0x000800"
    assert plan["formId"] == "0x00000800"
    assert plan["addedMasters"] == []
    assert plan["mastersAfter"] == ["Skyrim.esm"]
    assert plan["editorId"] == "MasterStat"
    assert plan["preview"]["changed"] is True
    assert plan["validation"]["ok"] is True
    helper = plan["preview"]["helpers"]["plugin_records"]
    assert helper["available"] is True
    assert helper["mastersAdded"] == []
    assert [item["signature"] for item in helper["recordsAdded"]] == ["STAT"]
    assert target.read_bytes() == original
    assert plan["backupId"] is None

    applied = editing.apply_plan(plan["planId"])

    assert applied["status"] == "applied"
    assert applied["backupId"]
    assert target.read_bytes() != original
    reopened = editing.inspect_plugin(target)
    assert reopened["masters"] == ["Skyrim.esm"]
    assert _record_ids(target, reopened["masters"]) == sorted(
        [
            (b"STAT", 0x00000800),
            (b"MISC", 0x00000901),
        ]
    )
    assert _editor_id(target, 0x00000800) == "MasterStat"
    assert _editor_id(target, 0x00000901) == "TargetMisc"


def test_override_from_mod_adds_master_and_remaps_target_self_records(
    home: Path, workspace: Path
) -> None:
    source = workspace / "SourceMod.esp"
    source.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"STAT", [_stat(0x01000800, "ModStat")])],
        )
    )
    target = workspace / "TargetMod.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"MISC", [_misc(0x01000A00, "OwnMisc")])],
        )
    )

    result = editing.override_record(
        "SourceMod.esp",
        0x01000800,
        "TargetMod.esp",
        apply=True,
    )

    assert result["status"] == "applied"
    assert result["origin"] == "SourceMod.esp"
    assert result["objectId"] == "0x000800"
    assert result["formId"] == "0x01000800"
    assert result["addedMasters"] == ["SourceMod.esp"]
    assert result["mastersAfter"] == ["Skyrim.esm", "SourceMod.esp"]
    assert result["remappedSelfRecords"] == [
        {"signature": "MISC", "from": "0x01000A00", "to": "0x02000A00"}
    ]

    reopened = editing.inspect_plugin(target)
    assert reopened["masters"] == ["Skyrim.esm", "SourceMod.esp"]
    assert reopened["description"] == "Synthetic plugin"
    header_subrecords = editing.parse_plugin_bytes(
        target.read_bytes(), name=target.name
    ).subrecords
    assert [signature for signature, _ in header_subrecords] == [
        b"HEDR",
        b"MAST",
        b"DATA",
        b"MAST",
        b"DATA",
        b"SNAM",
    ]
    assert _record_ids(target, reopened["masters"]) == sorted(
        [
            (b"STAT", 0x01000800),
            (b"MISC", 0x02000A00),
        ]
    )
    assert _editor_id(target, 0x01000800) == "ModStat"
    assert _editor_id(target, 0x02000A00) == "OwnMisc"


def test_override_from_other_master_adds_required_master(
    home: Path, workspace: Path
) -> None:
    source = workspace / "Other.esm"
    source.write_bytes(
        _plugin_bytes(
            [],
            [_group(b"STAT", [_stat(0x00000801, "OtherStat")])],
        )
    )
    target = workspace / "NeedsMaster.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"MISC", [_misc(0x01000900, "Existing")])],
        )
    )

    result = editing.override_record(
        "Other.esm", "0x00000801", "NeedsMaster.esp", apply=True
    )

    assert result["origin"] == "Other.esm"
    assert result["objectId"] == "0x000801"
    assert result["formId"] == "0x01000801"
    assert result["addedMasters"] == ["Other.esm"]
    assert result["mastersAfter"] == ["Skyrim.esm", "Other.esm"]
    reopened = editing.inspect_plugin(target)
    assert reopened["masters"] == ["Skyrim.esm", "Other.esm"]
    assert _record_ids(target, reopened["masters"]) == sorted(
        [
            (b"STAT", 0x01000801),
            (b"MISC", 0x02000900),
        ]
    )
    assert _editor_id(target, 0x01000801) == "OtherStat"


def test_override_refuses_existing_record_without_replace_then_replaces(
    home: Path, workspace: Path
) -> None:
    source = workspace / "ReplaceSource.esp"
    source.write_bytes(
        _plugin_bytes(["Skyrim.esm"], [_group(b"STAT", [_stat(0x01000800, "One")])])
    )
    target = workspace / "ReplaceTarget.esp"
    # The target already contains an older copy of the source record.
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm", "ReplaceSource.esp"],
            [
                _group(b"STAT", [_stat(0x01000800, "OldCopy")]),
                _group(b"MISC", [_misc(0x02000900, "Keep")]),
            ],
        )
    )
    before = target.read_bytes()

    with pytest.raises(EditingError) as exc_info:
        editing.override_record("ReplaceSource.esp", "0x01000800", "ReplaceTarget.esp")
    assert exc_info.value.code == "record_exists"
    assert exc_info.value.to_dict()["signature"] == "STAT"
    assert exc_info.value.to_dict()["origin"] == "ReplaceSource.esp"
    assert target.read_bytes() == before

    source.write_bytes(
        _plugin_bytes(["Skyrim.esm"], [_group(b"STAT", [_stat(0x01000800, "Two")])])
    )
    replaced = editing.override_record(
        "ReplaceSource.esp",
        "0x01000800",
        "ReplaceTarget.esp",
        replace=True,
        apply=True,
    )
    assert replaced["status"] == "applied"
    assert replaced["replaced"] is True
    assert replaced["recordCountBefore"] == 2
    assert replaced["recordCountAfter"] == 2
    assert _editor_id(target, 0x01000800) == "Two"
    assert _editor_id(target, 0x02000900) == "Keep"
    assert _record_ids(target, ["Skyrim.esm", "ReplaceSource.esp"]) == sorted(
        [(b"STAT", 0x01000800), (b"MISC", 0x02000900)]
    )


def test_override_and_delete_refuse_official_master_targets(
    home: Path, workspace: Path
) -> None:
    source = workspace / "Source.esp"
    source.write_bytes(
        _plugin_bytes(["Skyrim.esm"], [_group(b"STAT", [_stat(0x01000800, "Stat")])])
    )
    for name in ("Skyrim.esm", "Update.esm", "_ResourcePack.esm"):
        target = workspace / name
        target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
        before = target.read_bytes()
        with pytest.raises(EditingError) as exc_info:
            editing.override_record("Source.esp", "0x01000800", name)
        assert exc_info.value.code == "official_master"
        with pytest.raises(EditingError) as exc_info:
            editing.delete_record(name, "0x01000800")
        assert exc_info.value.code == "official_master"
        assert target.read_bytes() == before


def test_delete_previews_removes_only_record_and_keeps_others(
    home: Path, workspace: Path
) -> None:
    target = workspace / "DeleteMe.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"STAT",
                    [
                        _stat(0x00000800, "DeleteStat"),
                        _stat(0x00000801, "KeepStat"),
                        _compressed_stat(0x00000802, "KeepCompressed"),
                    ],
                ),
                _group(b"MISC", [_misc(0x00000900, "KeepMisc")]),
            ],
        )
    )
    original = target.read_bytes()

    plan = editing.delete_record("DeleteMe.esp", "0x00000800")

    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "delete_record"
    assert plan["signature"] == "STAT"
    assert plan["formId"] == "0x00000800"
    assert plan["origin"] == "Skyrim.esm"
    assert plan["objectId"] == "0x000800"
    assert plan["editorId"] == "DeleteStat"
    assert plan["recordCountBefore"] == 4
    assert plan["recordCountAfter"] == 3
    assert plan["preview"]["changed"] is True
    assert plan["validation"]["ok"] is True
    helper = plan["preview"]["helpers"]["plugin_records"]
    assert helper["available"] is True
    assert [item["signature"] for item in helper["recordsRemoved"]] == ["STAT"]
    assert target.read_bytes() == original

    applied = editing.apply_plan(plan["planId"])

    assert applied["status"] == "applied"
    assert applied["backupId"]
    reopened = editing.inspect_plugin(target)
    assert reopened["masters"] == ["Skyrim.esm"]
    assert _record_ids(target, reopened["masters"]) == sorted(
        [
            (b"STAT", 0x00000801),
            (b"STAT", 0x00000802),
            (b"MISC", 0x00000900),
        ]
    )
    assert _editor_id(target, 0x00000800) is None
    assert _editor_id(target, 0x00000801) == "KeepStat"
    assert _editor_id(target, 0x00000802) == "KeepCompressed"
    assert _editor_id(target, 0x00000900) == "KeepMisc"

    # The compressed record still has its compressed flag and payload bytes.
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    stat_group = next(group for group in parsed.children if group.label == b"STAT")  # type: ignore[union-attr]
    records = [record for record in stat_group.children]  # type: ignore[union-attr]
    compressed = next(r for r in records if r.form_id == 0x00000802)
    assert compressed.compressed is True

    # Delete another record; the now-empty group for MISC is pruned.
    second = editing.delete_record("DeleteMe.esp", "0x900", apply=True)
    assert second["status"] == "applied"
    assert second["lookup"] == "rawFormId"
    assert _record_ids(target, reopened["masters"]) == sorted(
        [(b"STAT", 0x00000801), (b"STAT", 0x00000802)]
    )
    parsed_after = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    assert [group.label for group in parsed_after.children] == [b"STAT"]  # type: ignore[union-attr]

    # Deleting the compressed record also works and keeps the final record.
    third = editing.delete_record("DeleteMe.esp", "0x00000802", apply=True)
    assert third["status"] == "applied"
    assert third["record"]["compressed"] is True
    assert _record_ids(target, reopened["masters"]) == [(b"STAT", 0x00000801)]
    assert _editor_id(target, 0x00000801) == "KeepStat"


def test_override_copies_compressed_record_without_recompressing(
    home: Path, workspace: Path
) -> None:
    source = workspace / "Compressed.esp"
    compressed_record = _compressed_stat(0x01000800, "CompressedStat")
    source.write_bytes(
        _plugin_bytes(["Skyrim.esm"], [_group(b"STAT", [compressed_record])])
    )
    target = workspace / "CompressedTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))

    result = editing.override_record(
        "Compressed.esp", "0x01000800", "CompressedTarget.esp", apply=True
    )

    assert result["status"] == "applied"
    assert result["record"]["compressed"] is True
    assert result["formId"] == "0x01000800"
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    group = parsed.children[0]
    record = group.children[0]  # type: ignore[union-attr]
    assert record.compressed is True
    assert record.data == editing.parse_plugin_bytes(source.read_bytes()).children[0].children[0].data  # type: ignore[union-attr]
    assert _editor_id(target, 0x01000800) == "CompressedStat"


def test_override_refuses_incompatible_master_slot_reference(
    home: Path, workspace: Path
) -> None:
    # Source has no masters. Its self slot 0 becomes master slot 1 in the target.
    # The REFR NAME field is a typed FormID reference to source slot 0.
    payload = _sub(b"EDID", b"RefStat\x00") + _sub(
        b"NAME", struct.pack("<I", 0x00000805)
    )
    source = workspace / "RefSource.esp"
    source.write_bytes(
        _plugin_bytes([], [_group(b"REFR", [_record(b"REFR", 0x00000800, payload)])])
    )
    target = workspace / "RefTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    with pytest.raises(EditingError) as exc_info:
        editing.override_record(
            "RefSource.esp", "0x00000800", "RefTarget.esp"
        )
    assert exc_info.value.code == "incompatible_masters"
    assert exc_info.value.details["reason"] == "source_reference_slot_changes"
    assert target.read_bytes() == before


def test_override_refuses_master_add_when_target_self_reference_moves(
    home: Path, workspace: Path
) -> None:
    payload = _sub(b"EDID", b"OwnRef\x00") + _sub(
        b"NAME", struct.pack("<I", 0x01000805)
    )
    target = workspace / "TargetRef.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"REFR", [_record(b"REFR", 0x01000800, payload)])],
        )
    )
    source = workspace / "PlainSource.esp"
    source.write_bytes(
        _plugin_bytes(["Skyrim.esm"], [_group(b"STAT", [_stat(0x01000900, "Stat")])])
    )
    before = target.read_bytes()
    with pytest.raises(EditingError) as exc_info:
        editing.override_record(
            "PlainSource.esp", "0x01000900", "TargetRef.esp"
        )
    assert exc_info.value.code == "incompatible_masters"
    assert exc_info.value.details["reason"] == "target_self_reference"
    assert target.read_bytes() == before


def test_delete_missing_record_returns_error(
    home: Path, workspace: Path
) -> None:
    target = workspace / "NoRecord.esp"
    target.write_bytes(
        _plugin_bytes(["Skyrim.esm"], [_group(b"STAT", [_stat(0x00000800, "Only")])])
    )
    with pytest.raises(EditingError) as exc_info:
        editing.delete_record("NoRecord.esp", "0x00000999")
    assert exc_info.value.code == "record_not_found"


def test_record_tool_module_registers_and_calls_tools(
    home: Path, workspace: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import record_edit

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_record_override" in tools
    assert "skyrim_record_delete" in tools

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, object] = {}

        def tool(self, annotations=None):
            def decorate(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    fake = FakeMCP()
    record_edit.register(
        fake,
        lambda ctx, fn: fn(SimpleNamespace()),
        object(),
        object(),
    )
    source = workspace / "ToolSource.esp"
    source.write_bytes(
        _plugin_bytes(["Skyrim.esm"], [_group(b"STAT", [_stat(0x01000800, "ToolStat")])])
    )
    target = workspace / "ToolTarget.esp"
    target.write_bytes(
        _plugin_bytes(["Skyrim.esm"], [_group(b"MISC", [_misc(0x01000900, "ToolMisc")])])
    )

    overridden = fake.tools["skyrim_record_override"](
        None, "ToolSource.esp", "0x01000800", "ToolTarget.esp", apply=True
    )
    assert overridden["ok"] is True
    assert overridden["status"] == "applied"
    assert overridden["addedMasters"] == ["ToolSource.esp"]
    assert (workspace / "ToolTarget.esp").is_file()

    refused = fake.tools["skyrim_record_override"](
        None, "ToolSource.esp", "0x01000800", "ToolTarget.esp"
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "record_exists"

    deleted = fake.tools["skyrim_record_delete"](
        None, "ToolTarget.esp", "0x800", apply=True
    )
    assert deleted["ok"] is True
    assert deleted["status"] == "applied"
    assert deleted["lookup"] == "objectId"
    assert deleted["recordCountAfter"] == 1
    assert _editor_id(workspace / "ToolTarget.esp", 0x01000800) is None
