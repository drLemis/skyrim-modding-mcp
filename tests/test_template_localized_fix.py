"""Tests for localized string template cloning into non-localized plugins."""

from __future__ import annotations

import struct
from pathlib import Path

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing

DOOR_ID = 0x01000804
CONT_ID = 0x01000939
MISC_ID = 0x01000A00
LOCALIZED_FLAG = 0x80


def _sub(signature: bytes, payload: bytes) -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


def _record(
    signature: bytes,
    form_id: int,
    payload: bytes,
    *,
    flags: int = 0,
) -> bytes:
    return (
        struct.pack(
            "<4sIIIHHHH",
            signature,
            len(payload),
            flags,
            form_id,
            0,
            0,
            44,
            0,
        )
        + payload
    )


def _group(label: bytes, children: list[bytes]) -> bytes:
    blob = b"".join(children)
    return (
        b"GRUP"
        + struct.pack("<I", 24 + len(blob))
        + label
        + struct.pack("<I", 0)
        + b"\x00" * 8
        + blob
    )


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
    flags: int = 0,
) -> bytes:
    body = b"".join(groups)
    subrecords = _sub(
        b"HEDR", struct.pack("<fII", 1.71, _count_records(body), 0x1000)
    )
    for master in masters:
        subrecords += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        subrecords += _sub(b"DATA", b"\x00" * 8)
    header = struct.pack(
        "<4sIIIHHHH",
        b"TES4",
        len(subrecords),
        flags,
        0,
        0,
        0,
        44,
        0,
    )
    return header + subrecords + body


def _localized_template_bytes() -> bytes:
    door = _record(
        b"DOOR",
        DOOR_ID,
        _sub(b"EDID", b"RiverwoodHallOfTheDeadDoor\x00")
        + _sub(b"OBND", struct.pack("<6h", -20, -20, 0, 20, 20, 100))
        + _sub(b"FULL", struct.pack("<I", 1234))
        + _sub(b"MODL", b"Architecture\\Door.nif\x00")
        + _sub(b"FNAM", bytes([1])),
    )
    container = _record(
        b"CONT",
        CONT_ID,
        _sub(b"EDID", b"RiverwoodHallTomatoChest\x00")
        + _sub(b"OBND", struct.pack("<6h", -20, -20, 0, 20, 20, 20))
        + _sub(b"FULL", struct.pack("<I", 5678))
        + _sub(b"MODL", b"Clutter\\Containers\\Chest.nif\x00")
        + _sub(b"COCT", struct.pack("<I", 1))
        + _sub(b"CNTO", struct.pack("<Ii", 0x00000800, 1))
        + _sub(b"DATA", struct.pack("<Bf", 0, 5.0)),
    )
    misc = _record(
        b"MISC",
        MISC_ID,
        _sub(b"EDID", b"LocalizedMisc\x00")
        + _sub(b"OBND", b"\x00" * 12)
        + _sub(b"FULL", struct.pack("<I", 777))
        + _sub(b"DATA", struct.pack("<If", 5, 1.0)),
    )
    return _plugin_bytes(
        ["Skyrim.esm"],
        [
            _group(b"DOOR", [door]),
            _group(b"CONT", [container]),
            _group(b"MISC", [misc]),
        ],
        flags=LOCALIZED_FLAG,
    )


def _raw_subrecords(path: Path, form_id: int) -> list[tuple[bytes, bytes]]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        return [
            (
                bytes(record.subrecord_at(index).signature),
                bytes(record.subrecord_at(index).raw_bytes),
            )
            for index in range(record.subrecord_count())
        ]


def _assert_bethkit_valid(
    path: Path, form_id: int, *, localized: bool = False
) -> None:
    catalog = bk.SchemaCatalog.embedded()
    package = catalog.package(bk.Game.SKYRIM_SE)
    context = bk.SemanticContext(package)
    try:
        with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
            record = plugin.find_record(form_id)
            assert record is not None
            report = context.validate(record, localized=localized)
            errors = [
                diagnostic.message
                for diagnostic in report.diagnostics
                if diagnostic.severity == "error"
            ]
            assert not report.has_errors, errors
            assert errors == []
            snapshot = context.snapshot(record, localized=localized)
            assert snapshot.fields
    finally:
        context.close()
        package.close()
        catalog.close()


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
def templates(workspace: Path) -> Path:
    path = workspace / "Templates.esm"
    path.write_bytes(_localized_template_bytes())
    return path


@pytest.fixture
def target(workspace: Path) -> Path:
    path = workspace / "Author.esp"
    path.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    return path


def test_door_template_localized_to_nonlocalized_drops_full_and_validates(
    home: Path, workspace: Path, templates: Path, target: Path
) -> None:
    template_before = templates.read_bytes()
    result = editing.create_door(
        "Author.esp",
        template="Templates.esm:0x01000804",
        editor_id="RiverwoodHallOfTheDeadDoor",
        apply=True,
        home=home,
        workspace=workspace,
    )

    assert result["ok"] is True
    assert result["status"] == "applied"
    assert result["template"]["sourcePlugin"] == "Templates.esm"
    assert result["template"]["droppedLocalizedSubrecords"] == ["FULL"]
    assert result["validation"]["ok"] is True
    raw = _raw_subrecords(target, result["rawFormId"])
    assert [signature for signature, _ in raw] == [
        b"EDID",
        b"OBND",
        b"MODL",
        b"FNAM",
    ]
    assert dict(raw)[b"EDID"] == b"RiverwoodHallOfTheDeadDoor\x00"
    assert dict(raw)[b"MODL"] == b"Architecture\\Door.nif\x00"
    _assert_bethkit_valid(target, result["rawFormId"], localized=False)
    assert templates.read_bytes() == template_before


def test_container_template_localized_to_nonlocalized_drops_full_and_validates(
    home: Path, workspace: Path, templates: Path, target: Path
) -> None:
    result = editing.container_create(
        "Author.esp",
        template="Templates.esm:0x01000939",
        editor_id="RiverwoodHallTomatoChest",
        apply=True,
        home=home,
        workspace=workspace,
    )

    assert result["ok"] is True
    assert result["status"] == "applied"
    assert result["template"]["droppedLocalizedSubrecords"] == ["FULL"]
    assert result["container"]["schemaDecoded"] is True
    assert result["container"]["schemaError"] is None
    assert result["validation"]["ok"] is True
    raw = _raw_subrecords(target, result["rawFormId"])
    signatures = [signature for signature, _ in raw]
    assert b"FULL" not in signatures
    assert signatures == [b"EDID", b"OBND", b"MODL", b"COCT", b"CNTO", b"DATA"]
    by_signature = dict(raw)
    assert by_signature[b"EDID"] == b"RiverwoodHallTomatoChest\x00"
    assert by_signature[b"CNTO"] == struct.pack("<Ii", 0x00000800, 1)
    _assert_bethkit_valid(target, result["rawFormId"], localized=False)


def test_caller_name_override_supplies_inline_text_for_localized_templates(
    home: Path, workspace: Path, templates: Path, target: Path
) -> None:
    door = editing.create_door(
        "Author.esp",
        template="Templates.esm:0x01000804",
        editor_id="NamedRiverwoodDoor",
        name="Riverwood Hall Door",
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert door["status"] == "applied"
    assert door["template"]["droppedLocalizedSubrecords"] == ["FULL"]
    assert dict(_raw_subrecords(target, door["rawFormId"]))[b"FULL"] == (
        b"Riverwood Hall Door\x00"
    )
    _assert_bethkit_valid(target, door["rawFormId"], localized=False)

    container = editing.container_create(
        "Author.esp",
        template="Templates.esm:0x01000939",
        editor_id="NamedRiverwoodChest",
        name="Riverwood Hall Chest",
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert container["status"] == "applied"
    assert container["template"]["droppedLocalizedSubrecords"] == ["FULL"]
    assert container["container"]["name"] == "Riverwood Hall Chest"
    container_raw = dict(_raw_subrecords(target, container["rawFormId"]))
    assert container_raw[b"FULL"] == b"Riverwood Hall Chest\x00"
    assert [sig for sig, _ in _raw_subrecords(target, container["rawFormId"])] == [
        b"EDID",
        b"OBND",
        b"FULL",
        b"MODL",
        b"COCT",
        b"CNTO",
        b"DATA",
    ]
    _assert_bethkit_valid(target, container["rawFormId"], localized=False)

    # Schema set operations against a dropped localized field become inserts.
    legacy = editing.create_record(
        "Author.esp",
        template="Templates.esm:0x01000A00",
        editor_id="FieldOverrideMisc",
        fields=[
            {
                "op": "set",
                "path": "MISC/3:Name",
                "value": "Field Override Misc",
            }
        ],
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert legacy["status"] == "applied"
    assert legacy["template"]["droppedLocalizedSubrecords"] == ["FULL"]
    assert legacy["fieldOperations"][0]["op"] == "insert"
    assert dict(_raw_subrecords(target, legacy["rawFormId"]))[b"FULL"] == (
        b"Field Override Misc\x00"
    )
    _assert_bethkit_valid(target, legacy["rawFormId"], localized=False)


def test_localized_template_to_localized_target_preserves_string_ids(
    home: Path, workspace: Path, templates: Path
) -> None:
    localized_target = workspace / "LocalizedAuthor.esp"
    localized_target.write_bytes(
        _plugin_bytes(["Skyrim.esm"], [], flags=LOCALIZED_FLAG)
    )
    door = editing.create_door(
        "LocalizedAuthor.esp",
        template="Templates.esm:0x01000804",
        editor_id="LocalizedTargetDoor",
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert door["status"] == "applied"
    assert "droppedLocalizedSubrecords" not in door["template"]
    door_raw = dict(_raw_subrecords(localized_target, door["rawFormId"]))
    assert door_raw[b"FULL"] == struct.pack("<I", 1234)
    _assert_bethkit_valid(localized_target, door["rawFormId"], localized=True)

    container = editing.container_create(
        "LocalizedAuthor.esp",
        template="Templates.esm:0x01000939",
        editor_id="LocalizedTargetChest",
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert container["status"] == "applied"
    assert "droppedLocalizedSubrecords" not in container["template"]
    container_raw = dict(
        _raw_subrecords(localized_target, container["rawFormId"])
    )
    assert container_raw[b"FULL"] == struct.pack("<I", 5678)
    _assert_bethkit_valid(
        localized_target, container["rawFormId"], localized=True
    )

    named = editing.container_create(
        "LocalizedAuthor.esp",
        template="Templates.esm:0x01000939",
        editor_id="LocalizedNamedChest",
        name=42,
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert named["status"] == "applied"
    assert dict(_raw_subrecords(localized_target, named["rawFormId"]))[b"FULL"] == (
        struct.pack("<I", 42)
    )
    _assert_bethkit_valid(localized_target, named["rawFormId"], localized=True)


def test_generic_template_path_drops_localized_misc_field(
    home: Path, workspace: Path, templates: Path, target: Path
) -> None:
    result = editing.create_record(
        "Author.esp",
        template="Templates.esm:0x01000A00",
        editor_id="ClonedMisc",
        apply=True,
        home=home,
        workspace=workspace,
    )

    assert result["ok"] is True
    assert result["status"] == "applied"
    assert result["template"]["droppedLocalizedSubrecords"] == ["FULL"]
    raw = _raw_subrecords(target, result["rawFormId"])
    assert [signature for signature, _ in raw] == [b"EDID", b"OBND", b"DATA"]
    assert dict(raw)[b"DATA"] == struct.pack("<If", 5, 1.0)
    _assert_bethkit_valid(target, result["rawFormId"], localized=False)


def test_raw_creation_with_inline_full_still_works(
    home: Path, workspace: Path, target: Path
) -> None:
    door = editing.create_record(
        "Author.esp",
        signature="DOOR",
        editor_id="RawDoor",
        subrecords=[
            {"signature": "EDID", "payload": {"text": "RawDoor"}},
            {
                "signature": "OBND",
                "payload": {"bytes": [0] * 12},
            },
            {
                "signature": "FULL",
                "payload": {"hex": b"Raw Inline Door\x00".hex()},
            },
            {
                "signature": "MODL",
                "payload": {"hex": b"Doors\\Raw.nif\x00".hex()},
            },
            {"signature": "FNAM", "payload": {"bytes": [1]}},
        ],
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert door["status"] == "applied"
    assert door["source"] == "raw"
    assert dict(_raw_subrecords(target, door["rawFormId"]))[b"FULL"] == (
        b"Raw Inline Door\x00"
    )
    _assert_bethkit_valid(target, door["rawFormId"], localized=False)

    container = editing.container_create(
        "Author.esp",
        editor_id="RawNamedChest",
        name="Raw Named Chest",
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert container["status"] == "applied"
    assert container["source"] == "raw"
    raw = _raw_subrecords(target, container["rawFormId"])
    assert [signature for signature, _ in raw] == [
        b"EDID",
        b"OBND",
        b"FULL",
        b"COCT",
        b"DATA",
    ]
    assert dict(raw)[b"FULL"] == b"Raw Named Chest\x00"
    _assert_bethkit_valid(target, container["rawFormId"], localized=False)
