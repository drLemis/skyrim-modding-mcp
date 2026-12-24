"""Tests for the 32-byte Skyrim REFR XTEL payload with teleport flags."""

from __future__ import annotations

import struct
from pathlib import Path

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import EditingError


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


def _group(label: bytes, children: list[bytes], *, group_type: int = 0) -> bytes:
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


def _plugin_bytes(masters: list[str], groups: list[bytes]) -> bytes:
    body = b"".join(groups)
    record_count = _count_records(body)
    subrecords = _sub(b"HEDR", struct.pack("<fII", 1.71, record_count, 0x1000))
    for master in masters:
        subrecords += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        subrecords += _sub(b"DATA", b"\x00" * 8)
    subrecords += _sub(b"SNAM", b"XTEL fix synthetic plugin\x00")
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


def _empty_target(workspace: Path, name: str = "XtelFix.esp") -> Path:
    target = workspace / name
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    return target


def _base_door_record(form_id: int = 0x01000800) -> bytes:
    payload = (
        _sub(b"EDID", b"XtelDoorBase\x00")
        + _sub(b"FULL", b"XTEL Door\x00")
        + _sub(b"MODL", b"Doors\\XtelDoor.nif\x00")
        + _sub(b"DATA", b"\x00")
    )
    return _record(b"DOOR", form_id, payload)


def _refr_record(
    form_id: int,
    editor_id: str,
    base_raw: int,
    position: tuple[float, float, float],
    rotation: tuple[float, float, float],
    xtel: bytes,
) -> bytes:
    payload = (
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
        + _sub(b"NAME", struct.pack("<I", base_raw))
        + _sub(b"XTEL", xtel)
        + _sub(b"DATA", struct.pack("<6f", *position, *rotation))
    )
    return _record(b"REFR", form_id, payload, flags=0x400)


def _raw_subrecords(path: Path, form_id: int) -> dict[bytes, bytes]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        return {
            bytes(record.subrecord_at(index).signature): bytes(
                record.subrecord_at(index).raw_bytes
            )
            for index in range(record.subrecord_count())
        }


def _schema_check(path: Path, form_id: int) -> tuple[bool, dict[str, object]]:
    catalog = bk.SchemaCatalog.embedded()
    package = catalog.package(bk.Game.SKYRIM_SE)
    context = bk.SemanticContext(package)
    try:
        with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
            record = plugin.find_record(form_id)
            assert record is not None
            validation = context.validate(record, localized=plugin.is_localized)
            snapshot = context.snapshot(record, localized=plugin.is_localized)
            values: dict[str, object] = {}

            def collect(value) -> None:
                kind = getattr(value, "kind", None)
                if kind == "struct":
                    for child in value.fields:
                        collect(child.value)
                elif kind == "array":
                    for item in value.items:
                        collect(item)
                else:
                    schema_path = getattr(value, "schema_path", None)
                    if schema_path:
                        values[str(schema_path)] = value.value

            for field in snapshot.fields:
                collect(field.value)
            return bool(validation.has_errors), values
    finally:
        context.close()
        package.close()
        catalog.close()


def _value_by_suffix(values: dict[str, object], suffix: str) -> object:
    for path, value in values.items():
        if path.endswith(suffix):
            return value
    raise AssertionError(f"schema path suffix not found: {suffix}")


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


def test_encode_decode_xtel_32_bytes_and_flags() -> None:
    payload = editing.encode_xtel(
        0x02000802,
        [1.5, -2.25, 3.0],
        [0.1, 0.2, 0.3],
        flags=0xA5,
    )
    assert len(payload) == 32
    assert payload == struct.pack(
        "<I6fI", 0x02000802, 1.5, -2.25, 3.0, 0.1, 0.2, 0.3, 0xA5
    )
    decoded = editing.decode_xtel(payload)
    assert decoded["rawFormId"] == 0x02000802
    assert decoded["formId"] == "0x02000802"
    assert decoded["position"] == {"x": 1.5, "y": -2.25, "z": 3.0}
    assert decoded["rotation"] == pytest.approx({"x": 0.1, "y": 0.2, "z": 0.3})
    assert decoded["flags"] == 0xA5

    # Rotation and flags default to zero when omitted.
    default_payload = editing.encode_xtel(0x01000800, [0.0, 0.0, 0.0])
    assert len(default_payload) == 32
    assert default_payload == struct.pack(
        "<I6fI", 0x01000800, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0
    )
    assert editing.decode_xtel(default_payload)["flags"] == 0

    legacy = struct.pack("<I6f", 0x01000800, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    assert len(legacy) == 28
    with pytest.raises(EditingError) as legacy_info:
        editing.decode_xtel(legacy)
    assert legacy_info.value.code == "invalid_xtel"
    assert legacy_info.value.details["size"] == 28
    assert legacy_info.value.details["expectedSize"] == 32
    assert legacy_info.value.details["legacySize"] == 28
    assert "legacy 28-byte" in legacy_info.value.message

    for bad in (
        lambda: editing.encode_xtel(True, [0.0, 0.0, 0.0]),
        lambda: editing.encode_xtel(0x100000000, [0.0, 0.0, 0.0]),
        lambda: editing.encode_xtel(1, [0.0, 0.0]),
        lambda: editing.encode_xtel(1, None),
        lambda: editing.encode_xtel(1, [float("nan"), 0.0, 0.0]),
        lambda: editing.encode_xtel(1, [0.0, 0.0, 0.0], flags=True),
        lambda: editing.encode_xtel(1, [0.0, 0.0, 0.0], flags=-1),
        lambda: editing.encode_xtel(1, [0.0, 0.0, 0.0], flags=0x100000000),
        lambda: editing.encode_xtel(1, [0.0, 0.0, 0.0], flags="1"),
        lambda: editing.decode_xtel(b""),
        lambda: editing.decode_xtel(b"\x00" * 27),
        lambda: editing.decode_xtel(b"\x00" * 31),
        lambda: editing.decode_xtel(b"\x00" * 33),
    ):
        with pytest.raises(EditingError) as exc_info:
            bad()
        assert exc_info.value.code in (
            "invalid_destination",
            "invalid_transform",
            "invalid_xtel",
        )


def test_create_door_emits_32_byte_xtel_and_passes_schema_validation(
    home: Path, workspace: Path
) -> None:
    target = _empty_target(workspace, "CreateXtel.esp")
    cell_ids = []
    for index, editor_id in enumerate(("XtelCellA", "XtelCellB")):
        created_cell = editing.create_cell(
            "CreateXtel.esp",
            name=f"XTEL Cell {index}",
            editor_id=editor_id,
            interior=True,
            apply=True,
        )
        cell_ids.append(created_cell["formId"])

    preview = editing.create_door(
        "CreateXtel.esp",
        editor_id="XtelPairBase",
        subrecords=[
            {"signature": "FULL", "payload": {"hex": b"XTEL Pair\x00".hex()}},
            {"signature": "MODL", "payload": {"hex": b"Doors\\XtelPair.nif\x00".hex()}},
        ],
        exterior={
            "cell": "XtelCellA",
            "position": [100.0, 200.0, 300.0],
            "rotation": [0.0, 0.0, 1.25],
            "destination_position": [11.0, 12.0, 13.0],
            "destination_rotation": [0.0, 0.0, 0.5],
            "teleport_flags": 2,
            "editor_id": "XtelRefOuter",
        },
        interior={
            "cell": "XtelCellB",
            "position": [11.0, 12.0, 13.0],
            "rotation": [0.0, 0.0, 0.5],
            "destination_position": [100.0, 200.0, 300.0],
            "destination_rotation": [0.0, 0.0, 1.25],
            "teleport_flags": 4,
            "editor_id": "XtelRefInner",
        },
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["verification"]["schemaValidated"] is True
    assert preview["verification"]["xtelFlagsVerified"] is True
    assert preview["verification"]["reciprocalLinksVerified"] is True
    assert preview["verification"]["positionsRotationsVerified"] is True
    assert preview["exterior"]["xtel"]["flags"] == 2
    assert preview["interior"]["xtel"]["flags"] == 4
    assert preview["exterior"]["xtel"]["size"] == 32
    assert len(preview["exterior"]["xtel"]["payloadHex"]) == 64
    ext_raw = preview["exterior"]["rawFormId"]
    int_raw = preview["interior"]["rawFormId"]
    assert preview["exterior"]["xtel"]["payloadHex"] == editing.encode_xtel(
        int_raw, [11.0, 12.0, 13.0], [0.0, 0.0, 0.5], flags=2
    ).hex()
    assert preview["interior"]["xtel"]["payloadHex"] == editing.encode_xtel(
        ext_raw, [100.0, 200.0, 300.0], [0.0, 0.0, 1.25], flags=4
    ).hex()

    applied = editing.apply_plan(preview["planId"])
    assert applied["status"] == "applied"
    ext_subs = _raw_subrecords(target, ext_raw)
    int_subs = _raw_subrecords(target, int_raw)
    assert len(ext_subs[b"XTEL"]) == 32
    assert len(int_subs[b"XTEL"]) == 32
    assert ext_subs[b"XTEL"] == struct.pack(
        "<I6fI", int_raw, 11.0, 12.0, 13.0, 0.0, 0.0, 0.5, 2
    )
    assert int_subs[b"XTEL"] == struct.pack(
        "<I6fI", ext_raw, 100.0, 200.0, 300.0, 0.0, 0.0, 1.25, 4
    )
    assert editing.decode_xtel(ext_subs[b"XTEL"])["rawFormId"] == int_raw
    assert editing.decode_xtel(int_subs[b"XTEL"])["rawFormId"] == ext_raw
    assert editing.decode_xtel(ext_subs[b"XTEL"])["flags"] == 2
    assert editing.decode_xtel(int_subs[b"XTEL"])["flags"] == 4

    for raw, expected_flags, expected_dest, expected_pos in (
        (ext_raw, 2, int_raw, (11.0, 12.0, 13.0)),
        (int_raw, 4, ext_raw, (100.0, 200.0, 300.0)),
    ):
        has_errors, values = _schema_check(target, raw)
        assert has_errors is False
        assert int(_value_by_suffix(values, ":Teleport Destination/payload/2:Flags")) == expected_flags
        assert int(_value_by_suffix(values, ":Teleport Destination/payload/0:Door")) == expected_dest
        assert float(
            _value_by_suffix(
                values,
                ":Teleport Destination/payload/1:Position/Rotation/0:Position/0:X",
            )
        ) == pytest.approx(expected_pos[0])
        assert float(
            _value_by_suffix(
                values,
                ":Teleport Destination/payload/1:Position/Rotation/0:Position/1:Y",
            )
        ) == pytest.approx(expected_pos[1])
        assert float(
            _value_by_suffix(
                values,
                ":Teleport Destination/payload/1:Position/Rotation/0:Position/2:Z",
            )
        ) == pytest.approx(expected_pos[2])
    assert cell_ids


def _link_fixture(
    workspace: Path,
    name: str,
    *,
    xtel_size: int = 32,
) -> tuple[Path, int, int]:
    a_raw = 0x01000801
    b_raw = 0x01000802
    base_raw = 0x01000800
    if xtel_size == 32:
        a_xtel = struct.pack(
            "<I6fI", b_raw, 40.0, 50.0, 60.0, 0.0, 0.5, 0.0, 0x7
        )
        b_xtel = struct.pack(
            "<I6fI", a_raw, 10.0, 20.0, 30.0, 0.0, 0.0, 1.0, 0x3
        )
    else:
        a_xtel = struct.pack(
            "<I6f", b_raw, 40.0, 50.0, 60.0, 0.0, 0.5, 0.0
        )[:xtel_size]
        b_xtel = struct.pack(
            "<I6f", a_raw, 10.0, 20.0, 30.0, 0.0, 0.0, 1.0
        )[:xtel_size]
    assert len(a_xtel) == xtel_size
    assert len(b_xtel) == xtel_size
    target = workspace / name
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(b"DOOR", [_base_door_record(base_raw)]),
                _group(
                    b"CELL",
                    [
                        _refr_record(
                            a_raw,
                            "XtelLinkA",
                            base_raw,
                            (10.0, 20.0, 30.0),
                            (0.0, 0.0, 1.0),
                            a_xtel,
                        ),
                        _refr_record(
                            b_raw,
                            "XtelLinkB",
                            base_raw,
                            (40.0, 50.0, 60.0),
                            (0.0, 0.5, 0.0),
                            b_xtel,
                        ),
                    ],
                ),
            ],
        )
    )
    return target, a_raw, b_raw


def test_link_doors_uses_32_byte_xtel_preserves_flags_and_schema_validates(
    home: Path, workspace: Path
) -> None:
    target, a_raw, b_raw = _link_fixture(workspace, "LinkXtel.esp")
    preview = editing.link_doors(
        "LinkXtel.esp", door_a="XtelLinkA", door_b="XtelLinkB"
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["reciprocal"] is True
    assert preview["verification"]["schemaValidated"] is True
    assert preview["verification"]["xtelFlagsVerified"] is True
    assert preview["links"]["door_a"]["flags"] == 0x7
    assert preview["links"]["door_b"]["flags"] == 0x3
    assert len(preview["links"]["door_a"]["xtelHex"]) == 64
    assert preview["links"]["door_a"]["xtelHex"] == editing.encode_xtel(
        b_raw, [40.0, 50.0, 60.0], [0.0, 0.5, 0.0], flags=0x7
    ).hex()
    assert preview["links"]["door_b"]["xtelHex"] == editing.encode_xtel(
        a_raw, [10.0, 20.0, 30.0], [0.0, 0.0, 1.0], flags=0x3
    ).hex()
    applied = editing.apply_plan(preview["planId"])
    assert applied["status"] == "applied"
    a_subs = _raw_subrecords(target, a_raw)
    b_subs = _raw_subrecords(target, b_raw)
    assert len(a_subs[b"XTEL"]) == 32
    assert len(b_subs[b"XTEL"]) == 32
    assert a_subs[b"XTEL"] == struct.pack(
        "<I6fI", b_raw, 40.0, 50.0, 60.0, 0.0, 0.5, 0.0, 0x7
    )
    assert b_subs[b"XTEL"] == struct.pack(
        "<I6fI", a_raw, 10.0, 20.0, 30.0, 0.0, 0.0, 1.0, 0x3
    )
    for raw, expected_flags in ((a_raw, 0x7), (b_raw, 0x3)):
        has_errors, values = _schema_check(target, raw)
        assert has_errors is False
        assert int(
            _value_by_suffix(values, ":Teleport Destination/payload/2:Flags")
        ) == expected_flags

    # Relinking with replace=True still preserves existing teleport flags.
    relinked = editing.link_doors(
        "LinkXtel.esp",
        door_a="XtelLinkA",
        door_b="XtelLinkB",
        destination_a=[7.0, 8.0, 9.0],
        destination_b=[-7.0, -8.0, -9.0],
        replace=True,
        apply=True,
    )
    assert relinked["status"] == "applied"
    assert relinked["links"]["door_a"]["flags"] == 0x7
    assert relinked["links"]["door_b"]["flags"] == 0x3
    a_subs = _raw_subrecords(target, a_raw)
    b_subs = _raw_subrecords(target, b_raw)
    assert len(a_subs[b"XTEL"]) == 32
    assert len(b_subs[b"XTEL"]) == 32
    assert a_subs[b"XTEL"] == struct.pack(
        "<I6fI", b_raw, 7.0, 8.0, 9.0, 0.0, 0.5, 0.0, 0x7
    )
    assert b_subs[b"XTEL"] == struct.pack(
        "<I6fI", a_raw, -7.0, -8.0, -9.0, 0.0, 0.0, 1.0, 0x3
    )


def test_link_refuses_legacy_28_byte_xtel_and_replace_writes_32_bytes(
    home: Path, workspace: Path
) -> None:
    target, a_raw, b_raw = _link_fixture(
        workspace, "LegacyXtel.esp", xtel_size=28
    )
    before = target.read_bytes()
    plans_before = len(editing.list_plans())

    with pytest.raises(EditingError) as exc_info:
        editing.link_doors("LegacyXtel.esp", door_a="XtelLinkA", door_b="XtelLinkB")
    assert exc_info.value.code == "invalid_existing_xtel"
    assert exc_info.value.details["payloadSize"] == 28
    assert "28-byte" in exc_info.value.message
    assert target.read_bytes() == before
    assert len(editing.list_plans()) == plans_before

    replaced = editing.link_doors(
        "LegacyXtel.esp",
        door_a="XtelLinkA",
        door_b="XtelLinkB",
        replace=True,
    )
    assert replaced["ok"] is True
    assert replaced["status"] == "pending"
    assert replaced["reciprocal"] is True
    assert replaced["verification"]["schemaValidated"] is True
    assert replaced["links"]["door_a"]["flags"] == 0
    assert replaced["links"]["door_b"]["flags"] == 0
    applied = editing.apply_plan(replaced["planId"])
    assert applied["status"] == "applied"
    a_subs = _raw_subrecords(target, a_raw)
    b_subs = _raw_subrecords(target, b_raw)
    assert len(a_subs[b"XTEL"]) == 32
    assert len(b_subs[b"XTEL"]) == 32
    assert editing.decode_xtel(a_subs[b"XTEL"])["flags"] == 0
    assert editing.decode_xtel(b_subs[b"XTEL"])["flags"] == 0
    assert editing.decode_xtel(a_subs[b"XTEL"])["rawFormId"] == b_raw
    assert editing.decode_xtel(b_subs[b"XTEL"])["rawFormId"] == a_raw
    for raw in (a_raw, b_raw):
        has_errors, _values = _schema_check(target, raw)
        assert has_errors is False
