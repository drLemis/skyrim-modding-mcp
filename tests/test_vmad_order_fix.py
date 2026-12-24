"""Regression tests for VMAD schema-position insertion on record edits."""

from __future__ import annotations

import importlib
import struct
from pathlib import Path

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.vmad import parse_vmad

vmad_edit_module = importlib.import_module("skyrim_modding_mcp.editing.vmad_edit")

QUST_FORM_ID = 0x0100093D
REFR_EDID_FORM_ID = 0x01000811
REFR_NO_EDID_FORM_ID = 0x01000812
ACHR_EDID_FORM_ID = 0x01000813
ACHR_NO_EDID_FORM_ID = 0x01000814
INFO_FORM_ID = 0x01000821
SCEN_FORM_ID = 0x01000822
PACK_FORM_ID = 0x01000823
PERK_FORM_ID = 0x01000824
STAT_FORM_ID = 0x01000825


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


def _plugin_bytes(groups: list[bytes]) -> bytes:
    body = b"".join(groups)
    subrecords = (
        _sub(b"HEDR", struct.pack("<fII", 1.71, _count_records(body), 0x1000))
        + _sub(b"MAST", b"Skyrim.esm\x00")
        + _sub(b"DATA", b"\x00" * 8)
        + _sub(b"SNAM", b"VmadOrderFixture\x00")
    )
    header = struct.pack("<4sIIIHHHH", b"TES4", len(subrecords), 0, 0, 0, 0, 44, 0)
    return header + subrecords + body


def _subrecords(path: Path, form_id: int) -> list[tuple[bytes, bytes]]:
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


def _validate(path: Path, form_id: int) -> tuple[bool, list[str]]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        catalog = bk.SchemaCatalog.embedded()
        package = catalog.package(bk.Game.SKYRIM_SE)
        context = bk.SemanticContext(package)
        try:
            report = context.validate(
                record,
                localized=plugin.is_localized,
                xedit_compatible=True,
            )
            return bool(report.has_errors), [str(item) for item in report.diagnostics]
        finally:
            context.close()
            package.close()
            catalog.close()


def _assert_valid(path: Path, form_id: int) -> None:
    has_errors, diagnostics = _validate(path, form_id)
    assert not has_errors, f"schema validation errors for {hex(form_id)}: {diagnostics}"
    assert not any("subrecord VMAD appears outside its schema position" in item for item in diagnostics)


def _qust_payload(*, editor_id: str, include_vmad: bytes | None = None) -> bytes:
    subrecords: list[tuple[bytes, bytes]] = [
        (b"EDID", editor_id.encode("utf-8") + b"\x00"),
    ]
    if include_vmad is not None:
        subrecords.append((b"VMAD", include_vmad))
    subrecords.extend(
        [
            (b"FULL", b"The Hall of the Dead\x00"),
            (b"DNAM", struct.pack("<HBB4sI", 0x0001, 60, 0, b"\x00" * 4, 0)),
            (b"INDX", struct.pack("<HBB", 10, 0, 0)),
            (b"QSDT", b"\x01"),
            (b"CTDA", struct.pack("<B3sI", 0, b"\x00" * 3, 0) + b"\x00" * 24),
            (b"QOBJ", struct.pack("<H", 20)),
            (b"QSTA", struct.pack("<iB3s", 1, 1, b"\x00" * 3)),
            (b"ANAM", struct.pack("<I", 2)),
            (b"ALST", struct.pack("<I", 2)),
            (b"ALID", b"QuestAlias\x00"),
            (b"ALED", b""),
        ]
    )
    return b"".join(_sub(signature, payload) for signature, payload in subrecords)


def _ref_payload(
    *,
    editor_id: str | None,
    base_form_id: int = 0x00000800,
) -> bytes:
    subrecords: list[tuple[bytes, bytes]] = []
    if editor_id is not None:
        subrecords.append((b"EDID", editor_id.encode("utf-8") + b"\x00"))
    subrecords.extend(
        [
            (b"NAME", struct.pack("<I", base_form_id)),
            (b"DATA", struct.pack("<6f", 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)),
        ]
    )
    return b"".join(_sub(signature, payload) for signature, payload in subrecords)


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


def _write_plugin(workspace: Path, name: str, groups: list[bytes]) -> Path:
    path = workspace / name
    path.write_bytes(_plugin_bytes(groups))
    return path


def test_schema_predecessors_use_bethkit_order() -> None:
    for signature in ("QUST", "REFR", "ACHR", "INFO", "SCEN", "PACK", "PERK"):
        assert vmad_edit_module._schema_vmad_predecessors(signature) == (b"EDID",)
    assert vmad_edit_module._schema_vmad_predecessors("STAT") is None
    assert vmad_edit_module._schema_vmad_predecessors("NOPE") is None


def test_qust_added_vmad_goes_after_edid_with_stages_and_aliases(
    workspace: Path,
) -> None:
    target = _write_plugin(
        workspace,
        "VmadOrderQuest.esp",
        [_group(b"QUST", [_record(b"QUST", QUST_FORM_ID, _qust_payload(editor_id="RiverwoodHallOfTheDeadQuest"))])],
    )
    _assert_valid(target, QUST_FORM_ID)
    before = _subrecords(target, QUST_FORM_ID)
    assert [signature for signature, _ in before][:2] == [b"EDID", b"FULL"]

    plan = editing.vmad_edit(
        "VmadOrderQuest.esp",
        "RiverwoodHallOfTheDeadQuest",
        [
            {"op": "add_script", "script": "RiverwoodHallQuestScript"},
            {
                "op": "add_property",
                "script": "RiverwoodHallQuestScript",
                "property": "Stage",
                "type": "Int",
                "value": 15,
            },
        ],
        apply=True,
    )
    assert plan["status"] == "applied"
    assert plan["createdVmad"] is True

    after = _subrecords(target, QUST_FORM_ID)
    assert [signature for signature, _ in after] == [
        b"EDID",
        b"VMAD",
        b"FULL",
        b"DNAM",
        b"INDX",
        b"QSDT",
        b"CTDA",
        b"QOBJ",
        b"QSTA",
        b"ANAM",
        b"ALST",
        b"ALID",
        b"ALED",
    ]
    assert after[0] == before[0]
    assert after[2:] == before[1:]
    raw_vmad = after[1][1]
    parsed = parse_vmad(raw_vmad, record_type="QUST")
    assert parsed["scripts"][0]["name"] == "RiverwoodHallQuestScript"
    assert parsed["scripts"][0]["properties"][0]["name"] == "Stage"
    assert parsed["scripts"][0]["properties"][0]["value"] == 15
    assert vmad_edit_module.encode_vmad(parsed) == raw_vmad
    _assert_valid(target, QUST_FORM_ID)


def test_refr_and_achr_added_vmad_go_after_edid_or_first(
    workspace: Path,
) -> None:
    target = _write_plugin(
        workspace,
        "VmadOrderReferences.esp",
        [
            _group(
                b"REFR",
                [
                    _record(b"REFR", REFR_EDID_FORM_ID, _ref_payload(editor_id="VmadRefEdid")),
                    _record(b"REFR", REFR_NO_EDID_FORM_ID, _ref_payload(editor_id=None)),
                ],
            ),
            _group(
                b"ACHR",
                [
                    _record(b"ACHR", ACHR_EDID_FORM_ID, _ref_payload(editor_id="VmadAchrEdid")),
                    _record(b"ACHR", ACHR_NO_EDID_FORM_ID, _ref_payload(editor_id=None)),
                ],
            ),
        ],
    )
    cases = [
        (REFR_EDID_FORM_ID, "REFR", "VmadRefEdid", True),
        (REFR_NO_EDID_FORM_ID, "REFR", "0x01000812", False),
        (ACHR_EDID_FORM_ID, "ACHR", "VmadAchrEdid", True),
        (ACHR_NO_EDID_FORM_ID, "ACHR", "0x01000814", False),
    ]
    for form_id, signature, record_query, has_edid in cases:
        before = _subrecords(target, form_id)
        assert all(sub_signature != b"VMAD" for sub_signature, _ in before)
        _assert_valid(target, form_id)
        plan = editing.vmad_edit(
            "VmadOrderReferences.esp",
            record_query,
            [{"op": "add_script", "script": f"Script{form_id:X}"}],
            apply=True,
        )
        assert plan["status"] == "applied"
        after = _subrecords(target, form_id)
        expected = [b"EDID", b"VMAD", b"NAME", b"DATA"] if has_edid else [b"VMAD", b"NAME", b"DATA"]
        assert [sub_signature for sub_signature, _ in after] == expected
        vmad_index = expected.index(b"VMAD")
        assert after[:vmad_index] + after[vmad_index + 1 :] == before
        parsed = parse_vmad(after[vmad_index][1], record_type=signature)
        assert parsed["scripts"][0]["name"] == f"Script{form_id:X}"
        assert vmad_edit_module.encode_vmad(parsed) == after[vmad_index][1]
        _assert_valid(target, form_id)


def test_updating_existing_vmad_keeps_position_and_other_subrecords(
    workspace: Path,
) -> None:
    existing_vmad = _vmad(
        [
            _script(
                "QuestScript",
                [_prop("Stage", 3, 10), _prop("Keep", 2, "kept")],
            )
        ]
    )
    target = _write_plugin(
        workspace,
        "VmadOrderUpdate.esp",
        [
            _group(
                b"QUST",
                [
                    _record(
                        b"QUST",
                        QUST_FORM_ID,
                        _qust_payload(editor_id="ExistingVmadQuest", include_vmad=existing_vmad),
                    )
                ],
            )
        ],
    )
    before = _subrecords(target, QUST_FORM_ID)
    assert [signature for signature, _ in before][:2] == [b"EDID", b"VMAD"]
    _assert_valid(target, QUST_FORM_ID)

    plan = editing.vmad_edit(
        "VmadOrderUpdate.esp",
        "ExistingVmadQuest",
        [
            {"op": "set_property", "script": "QuestScript", "property": "Stage", "value": 42},
            {
                "op": "add_property",
                "script": "QuestScript",
                "property": "Added",
                "type": "Int",
                "value": 9,
            },
        ],
        apply=True,
    )
    assert plan["status"] == "applied"
    assert plan["createdVmad"] is False

    after = _subrecords(target, QUST_FORM_ID)
    assert [signature for signature, _ in after] == [signature for signature, _ in before]
    assert after[0] == before[0]
    assert after[2:] == before[2:]
    assert after[1][0] == b"VMAD"
    parsed = parse_vmad(after[1][1], record_type="QUST")
    props = {
        prop["name"]: prop["value"]
        for prop in parsed["scripts"][0]["properties"]
    }
    assert props == {"Stage": 42, "Keep": "kept", "Added": 9}
    assert vmad_edit_module.encode_vmad(parsed) == after[1][1]
    _assert_valid(target, QUST_FORM_ID)


def test_info_scen_pack_perk_added_vmad_go_after_edid(workspace: Path) -> None:
    info_payload = (
        _sub(b"EDID", b"VmadOrderInfo\x00")
        + _sub(b"ENAM", struct.pack("<HH", 1, 0))
        + _sub(b"NAM1", b"Response text\x00")
    )
    scene_payload = (
        _sub(b"EDID", b"VmadOrderScene\x00")
        + _sub(b"FNAM", struct.pack("<I", 0))
    )
    pack_payload = (
        _sub(b"EDID", b"VmadOrderPack\x00")
        + _sub(b"PKDT", struct.pack("<IBBBBHH", 0, 18, 0, 2, 0, 0, 0))
        + _sub(b"PSDT", struct.pack("<bbBbb3si", -1, -1, 0, -1, -1, b"\x00\x00\x00", 0))
        + _sub(b"PKCU", struct.pack("<III", 0, 0, 1))
    )
    perk_payload = (
        _sub(b"EDID", b"VmadOrderPerk\x00")
        + _sub(b"DESC", b"Perk description\x00")
    )
    target = _write_plugin(
        workspace,
        "VmadOrderFragments.esp",
        [
            _group(b"INFO", [_record(b"INFO", INFO_FORM_ID, info_payload)]),
            _group(b"SCEN", [_record(b"SCEN", SCEN_FORM_ID, scene_payload)]),
            _group(b"PACK", [_record(b"PACK", PACK_FORM_ID, pack_payload)]),
            _group(b"PERK", [_record(b"PERK", PERK_FORM_ID, perk_payload)]),
        ],
    )
    cases = [
        (INFO_FORM_ID, "INFO", "VmadOrderInfo", 3),
        (SCEN_FORM_ID, "SCEN", "VmadOrderScene", 2),
        (PACK_FORM_ID, "PACK", "VmadOrderPack", 4),
        (PERK_FORM_ID, "PERK", "VmadOrderPerk", 2),
    ]
    for form_id, signature, editor_id, expected_count in cases:
        before = _subrecords(target, form_id)
        assert len(before) == expected_count
        _assert_valid(target, form_id)
        plan = editing.vmad_edit(
            "VmadOrderFragments.esp",
            editor_id,
            [{"op": "add_script", "script": f"{signature}Script"}],
            apply=True,
        )
        assert plan["status"] == "applied"
        after = _subrecords(target, form_id)
        assert [sub_signature for sub_signature, _ in after] == [
            b"EDID",
            b"VMAD",
            *[sub_signature for sub_signature, _ in before[1:]],
        ]
        assert after[0] == before[0]
        assert after[2:] == before[1:]
        parsed = parse_vmad(after[1][1], record_type=signature)
        assert parsed["scripts"][0]["name"] == f"{signature}Script"
        assert vmad_edit_module.encode_vmad(parsed) == after[1][1]
        _assert_valid(target, form_id)


def test_fallback_inserts_vmad_after_edid_when_schema_lacks_vmad(
    workspace: Path,
) -> None:
    target = _write_plugin(
        workspace,
        "VmadOrderFallback.esp",
        [
            _group(
                b"STAT",
                [
                    _record(
                        b"STAT",
                        STAT_FORM_ID,
                        _sub(b"EDID", b"FallbackStat\x00")
                        + _sub(b"FULL", b"Fallback Stat\x00")
                        + _sub(b"OBND", b"\x00" * 12),
                    )
                ],
            )
        ],
    )
    plan = editing.vmad_edit(
        "VmadOrderFallback.esp",
        "FallbackStat",
        [{"op": "add_script", "script": "FallbackScript"}],
        apply=True,
    )
    assert plan["status"] == "applied"
    after = _subrecords(target, STAT_FORM_ID)
    assert [sub_signature for sub_signature, _ in after] == [
        b"EDID",
        b"VMAD",
        b"FULL",
        b"OBND",
    ]
    parsed = parse_vmad(after[1][1], record_type="STAT")
    assert parsed["scripts"][0]["name"] == "FallbackScript"
