"""Tests for new records, templates, FormID allocation, and symbols."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from types import SimpleNamespace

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


def _stat(form_id: int, editor_id: str, value: int = 5) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    payload += _sub(b"DATA", struct.pack("<I", value))
    payload += _sub(b"OBND", struct.pack("<6h", 0, 0, 0, 1, 2, 3))
    payload += _sub(b"MODS", struct.pack("<I", 0))
    return _record(b"STAT", form_id, payload)


def _misc(form_id: int, editor_id: str) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    return _record(b"MISC", form_id, payload)


def _simple(signature: bytes, form_id: int, editor_id: str) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    return _record(signature, form_id, payload)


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


def _plugin_bytes(
    masters: list[str],
    groups: list[bytes],
    *,
    description: str = "Synthetic plugin",
    flags: int = 0,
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
        flags,
        0,
        0,
        0,
        44,
        0,
    )
    return header + subrecords + body


def _raw_subrecords(path: Path, form_id: int) -> list[tuple[bytes, bytes]]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        return [
            (bytes(record.subrecord_at(i).signature), bytes(record.subrecord_at(i).raw_bytes))
            for i in range(record.subrecord_count())
        ]


def _record_ids(path: Path) -> list[tuple[bytes, int]]:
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


def _snapshot(path: Path, form_id: int) -> bk.RecordSnapshot:
    catalog = bk.SchemaCatalog.embedded()
    package = catalog.package(bk.Game.SKYRIM_SE)
    context = bk.SemanticContext(package)
    try:
        with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
            record = plugin.find_record(form_id)
            assert record is not None
            return context.snapshot(record, localized=plugin.is_localized)
    finally:
        context.close()
        package.close()
        catalog.close()


def _field_value(snapshot: bk.RecordSnapshot, path: str):
    def walk_value(value):
        if value.kind == "struct":
            for child in value.fields:
                if child.path == path or child.value.schema_path == path:
                    return child.value.value
                if child.value.kind in ("struct", "array"):
                    found = walk_value(child.value)
                    if found is not _MISSING:
                        return found
        elif value.kind == "array":
            for item in value.items:
                if getattr(item, "schema_path", None) == path:
                    return item.value
                found = walk_value(item)
                if found is not _MISSING:
                    return found
        return _MISSING

    _MISSING = object()
    for field in snapshot.fields:
        if field.path == path or field.value.schema_path == path:
            if field.value.kind == "struct":
                return {child.name: child.value.value for child in field.value.fields}
            if field.value.kind == "array":
                return [
                    {child.name: child.value.value for child in item.fields}
                    for item in field.value.items
                ]
            return field.value.value
        found = walk_value(field.value)
        if found is not _MISSING:
            return found
    raise AssertionError(f"field path not found: {path}")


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


def test_template_clone_copies_subrecords_and_applies_overrides(
    home: Path, workspace: Path
) -> None:
    target = workspace / "TemplateTarget.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"STAT", [_stat(0x01000900, "TemplateStat", 5)])],
        )
    )
    before = target.read_bytes()

    plan = editing.create_record(
        "TemplateTarget.esp",
        template="TemplateStat",
        editor_id="ClonedStat",
        fields=[
            {
                "op": "set",
                "signature": "DATA",
                "payload": {"bytes": [9, 0, 0, 0]},
            }
        ],
    )

    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "record_create"
    assert plan["source"] == "template"
    assert plan["signature"] == "STAT"
    assert plan["editorId"] == "ClonedStat"
    assert plan["formId"] == "0x01000800"
    assert plan["rawFormId"] == 0x01000800
    assert plan["objectId"] == "0x000800"
    assert plan["template"]["sourcePlugin"] == "TemplateTarget.esp"
    assert plan["template"]["sourceEditorId"] == "TemplateStat"
    assert plan["recordCreate"]["record"]["signature"] == "STAT"
    assert plan["recordCreate"]["fieldOperations"][0]["signature"] == "DATA"
    assert plan["preview"]["changed"] is True
    assert plan["preview"]["recordCreate"]["formId"] == "0x01000800"
    helper = plan["preview"]["helpers"]["plugin_records"]
    assert helper["available"] is True
    assert any(item["signature"] == "STAT" for item in helper["recordsAdded"])
    assert plan["validation"]["ok"] is True
    assert target.read_bytes() == before

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert applied["backupId"]
    assert _record_ids(target) == sorted(
        [(b"STAT", 0x01000800), (b"STAT", 0x01000900)]
    )
    assert _raw_subrecords(target, 0x01000800) == [
        (b"EDID", b"ClonedStat\x00"),
        (b"DATA", struct.pack("<I", 9)),
        (b"OBND", struct.pack("<6h", 0, 0, 0, 1, 2, 3)),
        (b"MODS", struct.pack("<I", 0)),
    ]


def test_template_lookup_by_plugin_and_form_id(
    home: Path, workspace: Path
) -> None:
    templates = workspace / "Templates.esp"
    templates.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"STAT", [_stat(0x01000800, "ExternalTemplate", 4)])],
        )
    )
    target = workspace / "ExternalTarget.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"MISC", [_misc(0x01000900, "KeepMisc")])],
        )
    )

    result = editing.create_record(
        "ExternalTarget.esp",
        template={"plugin": "Templates.esp", "formId": "0x01000800"},
        editor_id="ExternalClone",
        apply=True,
    )

    assert result["status"] == "applied"
    assert result["template"]["sourcePlugin"] == "Templates.esp"
    assert result["template"]["sourceFormId"] == "0x01000800"
    assert result["formId"] == "0x01000800"
    assert _raw_subrecords(target, 0x01000800)[0] == (b"EDID", b"ExternalClone\x00")
    assert _raw_subrecords(target, 0x01000800)[1] == (
        b"DATA",
        struct.pack("<I", 4),
    )
    assert _record_ids(target) == sorted(
        [(b"STAT", 0x01000800), (b"MISC", 0x01000900)]
    )


def test_raw_create_validates_subrecords_and_applies_field_operations(
    home: Path, workspace: Path
) -> None:
    target = workspace / "RawTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    plan = editing.create_record(
        "RawTarget.esp",
        signature="ZZZZ",
        editor_id="RawRecord",
        flags=0,
        form_version=44,
        subrecords=[
            {"signature": "EDID", "payload": {"text": "OldName"}},
            {"signature": "DATA", "payload": {"bytes": [1, 2, 3]}},
            {"signature": "NAME", "payload": {"formid": "Skyrim.esm:0x00000800"}},
        ],
        fields=[
            {
                "op": "set",
                "signature": "DATA",
                "payload": {"hex": "090807"},
            }
        ],
    )

    assert plan["ok"] is True
    assert plan["source"] == "raw"
    assert plan["formId"] == "0x01000800"
    assert plan["recordCreate"]["fieldOperations"][0]["newHex"] == "0x090807"
    assert any(
        finding.get("code") == "schema_unavailable"
        or finding.get("kind", "").startswith("schema_")
        for finding in plan["recordCreate"]["schemaFindings"]
    )
    assert plan["validation"]["ok"] is True
    assert target.read_bytes() == before

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert _raw_subrecords(target, 0x01000800) == [
        (b"EDID", b"RawRecord\x00"),
        (b"DATA", b"\x09\x08\x07"),
        (b"NAME", struct.pack("<I", 0x00000800)),
    ]

    invalid_before = target.read_bytes()
    with pytest.raises(EditingError) as exc_info:
        editing.create_record(
            "RawTarget.esp",
            signature="ZZZZ",
            subrecords=[{"signature": "DATA", "payload": {"bytes": [256]}}],
        )
    assert exc_info.value.code == "invalid_raw_payload"
    assert target.read_bytes() == invalid_before
    assert editing.list_backups()[0]["backupId"] == applied["backupId"]


def test_esl_allocation_limits_and_light_range(
    home: Path, workspace: Path
) -> None:
    target = workspace / "Light.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"STAT",
                    [
                        _simple(b"STAT", 0x01000800, "LightOne"),
                        _simple(b"STAT", 0x01000801, "LightTwo"),
                    ],
                )
            ],
            flags=0x200,
        )
    )
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    allocated = editing.allocate_local_form_id(parsed, target.name)
    assert allocated["objectId"] == 0x802
    assert allocated["formId"] == "0x01000802"
    assert allocated["light"] is True
    assert allocated["minObjectId"] == "0x000800"
    assert allocated["maxObjectId"] == "0x000FFF"

    plan = editing.create_record(
        "Light.esp",
        signature="STAT",
        editor_id="LightNew",
        subrecords=[],
    )
    assert plan["formId"] == "0x01000802"
    assert plan["objectId"] == "0x000802"
    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert _record_ids(target) == sorted(
        [
            (b"STAT", 0x01000800),
            (b"STAT", 0x01000801),
            (b"STAT", 0x01000802),
        ]
    )

    with pytest.raises(EditingError) as exc_info:
        editing.create_record(
            "Light.esp",
            signature="STAT",
            editor_id="OutsideLight",
            form_id="0x01001000",
            subrecords=[],
        )
    assert exc_info.value.code == "light_form_id_out_of_range"
    assert "0x01001000" not in applied.get("formId", "")

    with pytest.raises(EditingError) as exc_info:
        editing.create_record(
            "Light.esp",
            signature="STAT",
            editor_id="ReservedLight",
            form_id="0x01000400",
            subrecords=[],
        )
    assert exc_info.value.code == "light_form_id_out_of_range"

    # A light plugin with all 0x800-0xFFF object IDs used has no free local ID.
    full_records = [
        _simple(b"STAT", 0x01000000 | object_id, f"Filled{object_id:03X}")
        for object_id in range(0x800, 0x1000)
    ]
    full_path = workspace / "FullLight.esl"
    full_path.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"STAT", full_records)],
            flags=0x200,
        )
    )
    full_plugin = editing.parse_plugin_bytes(full_path.read_bytes(), name=full_path.name)
    with pytest.raises(EditingError) as exc_info:
        editing.allocate_local_form_id(full_plugin, full_path.name)
    assert exc_info.value.code == "form_id_space_exhausted"


def test_collision_refusal_and_allocator_skips_existing_ids(
    home: Path, workspace: Path
) -> None:
    target = workspace / "Collision.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"STAT", [_stat(0x01000800, "Existing")])],
        )
    )
    before = target.read_bytes()

    with pytest.raises(EditingError) as exc_info:
        editing.create_record(
            "Collision.esp",
            signature="STAT",
            editor_id="Collides",
            form_id="0x01000800",
            subrecords=[],
        )
    assert exc_info.value.code == "form_id_collision"
    assert target.read_bytes() == before
    assert editing.list_backups() == []

    allocated = editing.allocate_local_form_id(
        editing.parse_plugin_bytes(before, name=target.name), target.name
    )
    assert allocated["objectId"] == 0x801
    plan = editing.create_record(
        "Collision.esp",
        signature="STAT",
        editor_id="NoCollision",
        subrecords=[],
        apply=True,
    )
    assert plan["status"] == "applied"
    assert plan["formId"] == "0x01000801"
    assert _record_ids(target) == sorted(
        [(b"STAT", 0x01000800), (b"STAT", 0x01000801)]
    )


def test_required_master_added_and_target_records_remapped(
    home: Path, workspace: Path
) -> None:
    target = workspace / "NeedsMaster.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"MISC", [_simple(b"MISC", 0x01000900, "KeepMisc")])],
        )
    )

    plan = editing.create_record(
        "NeedsMaster.esp",
        signature="ZZZZ",
        editor_id="MasterRefRecord",
        subrecords=[
            {"signature": "NAME", "payload": {"formid": "Other.esm:0x00000800"}}
        ],
        symbol="$ref",
    )

    assert plan["ok"] is True
    assert plan["addedMasters"] == ["Other.esm"]
    assert plan["mastersBefore"] == ["Skyrim.esm"]
    assert plan["mastersAfter"] == ["Skyrim.esm", "Other.esm"]
    assert plan["formId"] == "0x02000800"
    assert plan["remappedSelfRecords"] == [
        {"signature": "MISC", "from": "0x01000900", "to": "0x02000900"}
    ]
    assert plan["preview"]["helpers"]["plugin_records"]["mastersAdded"] == [
        "Other.esm"
    ]
    assert plan["recordCreate"]["addedMasters"] == ["Other.esm"]
    assert plan["recordCreate"]["symbolicReferences"][0]["symbol"] == "$ref"

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    reopened = editing.inspect_plugin(target)
    assert reopened["masters"] == ["Skyrim.esm", "Other.esm"]
    assert _record_ids(target) == sorted(
        [(b"MISC", 0x02000900), (b"ZZZZ", 0x02000800)]
    )
    assert _raw_subrecords(target, 0x02000800) == [
        (b"EDID", b"MasterRefRecord\x00"),
        (b"NAME", struct.pack("<I", 0x01000800)),
    ]
    assert _raw_subrecords(target, 0x02000900) == [(b"EDID", b"KeepMisc\x00")]


def test_symbolic_reference_chain_resolves_across_plan_steps(
    home: Path, workspace: Path
) -> None:
    target = workspace / "Chain.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    first = editing.create_record(
        "Chain.esp",
        signature="MATT",
        editor_id="SymMaterial",
        subrecords=[{"signature": "EDID", "payload": {"text": "SymMaterial"}}],
        symbol="$mat",
    )
    plan_id = first["planId"]
    assert first["formId"] == "0x01000800"
    assert first["formIdAllocations"][0]["symbol"] == "$mat"
    assert first["symbolicReferences"][0]["symbol"] == "$mat"
    assert first["symbolicReferences"][0]["formId"] == "0x01000800"
    assert "$mat" in first["preview"]["summary"]
    assert "0x01000800" in first["preview"]["summary"]
    assert target.read_bytes() == before

    second = editing.create_record(
        "Chain.esp",
        signature="STAT",
        editor_id="SymStat",
        subrecords=[
            {"signature": "EDID", "payload": {"text": "SymStat"}},
            {"signature": "OBND", "payload": {"bytes": [0] * 12}},
            {"signature": "MODS", "payload": {"bytes": [0, 0, 0, 0]}},
        ],
        symbol="$stat",
        fields=[
            {
                "op": "set",
                "path": "STAT/2:Model/2:Alternate Textures",
                "value": [
                    {"3D Name": "sym", "New Texture": "$mat", "3D Index": 1}
                ],
            }
        ],
        plan_id=plan_id,
    )
    assert second["formId"] == "0x01000801"
    assert second["recordCreate"]["fieldOperations"][0]["formId"]["source"] == "symbol"
    assert second["recordCreate"]["fieldOperations"][0]["formId"]["symbol"] == "$mat"
    assert second["recordCreate"]["fieldOperations"][0]["formId"]["rawFormId"] == "0x01000800"
    assert [entry["symbol"] for entry in second["symbolicReferences"]] == [
        "$mat",
        "$stat",
    ]
    assert second["symbolicReferences"][0]["references"][0]["symbol"] == "$mat"
    assert second["symbolicReferences"][0]["references"][0]["formId"] == "0x01000800"

    third = editing.create_record(
        "Chain.esp",
        signature="REFR",
        editor_id="SymRef",
        subrecords=[
            {"signature": "NAME", "payload": {"formid": "$stat"}},
            {
                "signature": "PNAM",
                "payload": {
                    "hex": "0000000000000000",
                    "formIds": [
                        {"offset": 0, "value": "$mat"},
                        {"offset": 4, "value": "$stat"},
                    ],
                },
            },
        ],
        symbol="$ref",
        plan_id=plan_id,
    )
    assert third["formId"] == "0x01000802"
    assert third["recordCreate"]["symbolicReferences"][1]["symbol"] == "$stat"
    assert third["recordCreate"]["symbolicReferences"][1]["references"][-1]["formId"] == "0x01000801"
    assert target.read_bytes() == before

    edited = editing.record_edit(
        "Chain.esp",
        "SymRef",
        [
            {
                "op": "insert",
                "signature": "SNAM",
                "payload": {"formid": "$mat"},
            }
        ],
        plan_id=plan_id,
    )
    assert edited["status"] == "pending"
    assert edited["recordEdit"]["operations"][0]["formId"]["symbol"] == "$mat"
    assert edited["symbolicReferences"][0]["references"][-1]["kind"] == "record_edit"
    assert target.read_bytes() == before

    applied = editing.apply_plan(plan_id)
    assert applied["status"] == "applied"
    assert [entry["formId"] for entry in applied["formIdAllocations"]] == [
        "0x01000800",
        "0x01000801",
        "0x01000802",
    ]
    assert all(entry["resolved"] is True for entry in applied["symbolicReferences"])
    assert _record_ids(target) == sorted(
        [
            (b"MATT", 0x01000800),
            (b"STAT", 0x01000801),
            (b"REFR", 0x01000802),
        ]
    )
    stat_snapshot = _snapshot(target, 0x01000801)
    alternate = _field_value(stat_snapshot, "STAT/2:Model/2:Alternate Textures")
    assert alternate[0]["New Texture"] == 0x01000800
    refr_snapshot = _snapshot(target, 0x01000802)
    assert _field_value(refr_snapshot, "REFR/2:Base") == 0x01000801
    assert (b"SNAM", struct.pack("<I", 0x01000800)) in _raw_subrecords(
        target, 0x01000802
    )
    assert (
        b"PNAM",
        struct.pack("<II", 0x01000800, 0x01000801),
    ) in _raw_subrecords(target, 0x01000802)


def test_plan_composition_override_delete_and_unknown_symbol(
    home: Path, workspace: Path
) -> None:
    source = workspace / "PlanSource.esp"
    source.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"MISC", [_misc(0x01000800, "PlanMisc")])],
        )
    )
    target = workspace / "PlanTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))

    created = editing.create_record(
        "PlanTarget.esp",
        signature="STAT",
        editor_id="PlanStat",
        subrecords=[],
        symbol="$stat",
    )
    plan_id = created["planId"]
    overridden = editing.override_record(
        "PlanSource.esp", "0x01000800", "PlanTarget.esp", plan_id=plan_id
    )
    assert overridden["status"] == "pending"
    assert overridden["addedMasters"] == ["PlanSource.esp"]
    assert overridden["mastersAfter"] == ["Skyrim.esm", "PlanSource.esp"]
    # The created record is remapped when the override adds a master.
    assert overridden["formIdAllocations"][0]["formId"] == "0x02000800"
    assert overridden["symbolicReferences"][0]["formId"] == "0x02000800"

    with pytest.raises(EditingError) as exc_info:
        editing.create_record(
            "PlanTarget.esp",
            signature="STAT",
            editor_id="BadSymbolUse",
            subrecords=[{"signature": "NAME", "payload": {"formid": "$missing"}}],
            plan_id=plan_id,
        )
    assert exc_info.value.code == "unknown_symbol"
    assert not (workspace / "PlanTarget.esp").read_bytes().count(b"BadSymbolUse")

    deleted = editing.delete_record(
        "PlanTarget.esp", "0x02000800", plan_id=plan_id
    )
    assert deleted["status"] == "pending"
    assert [entry["formId"] for entry in deleted["formIdAllocations"]] == [
        "0x02000800"
    ] or deleted["formIdAllocations"] == []
    assert deleted["symbolicReferences"] == []

    applied = editing.apply_plan(plan_id)
    assert applied["status"] == "applied"
    assert _record_ids(target) == [(b"MISC", 0x01000800)]


def test_record_create_tool_registers_and_composes_plan(
    home: Path, workspace: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import record_create, record_edit

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_record_create" in tools

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, object] = {}

        def tool(self, annotations=None):
            def decorate(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    class FakeEngine:
        def _resolve_identity(self, query):
            raise RuntimeError("index unavailable")

    fake_engine = FakeEngine()

    def call(ctx, fn):
        return fn(fake_engine)

    fake = FakeMCP()
    record_create.register(fake, call, object(), object())
    record_edit.register(fake, call, object(), object())

    target = workspace / "ToolTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))

    first = fake.tools["skyrim_record_create"](
        None,
        "ToolTarget.esp",
        signature="STAT",
        editor_id="ToolCreated",
        subrecords=[],
        symbol="$tool",
    )
    assert first["ok"] is True
    assert first["status"] == "pending"
    assert first["formId"] == "0x01000800"
    assert first["symbolicReferences"][0]["symbol"] == "$tool"

    second = fake.tools["skyrim_record_create"](
        None,
        "ToolTarget.esp",
        signature="REFR",
        editor_id="ToolRef",
        subrecords=[{"signature": "NAME", "payload": {"formid": "$tool"}}],
        plan_id=first["planId"],
    )
    assert second["ok"] is True
    assert second["formId"] == "0x01000801"
    assert second["recordCreate"]["symbolicReferences"][0]["references"]

    edited = fake.tools["skyrim_record_edit"](
        None,
        "ToolTarget.esp",
        "ToolRef",
        [
            {
                "op": "set",
                "signature": "EDID",
                "payload": {"text": "ToolRefRenamed"},
            }
        ],
        plan_id=first["planId"],
    )
    assert edited["ok"] is True
    assert edited["status"] == "pending"

    applied = editing.apply_plan(first["planId"])
    assert applied["status"] == "applied"
    assert _record_ids(target) == sorted(
        [(b"STAT", 0x01000800), (b"REFR", 0x01000801)]
    )
    assert (b"EDID", b"ToolRefRenamed") in _raw_subrecords(target, 0x01000801)

    refused = fake.tools["skyrim_record_create"](
        None,
        "ToolTarget.esp",
        signature="STAT",
        editor_id="Collision",
        form_id="0x01000800",
        subrecords=[],
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "form_id_collision"
    assert target.read_bytes() != b""


def test_required_master_added_for_schema_formid_field(
    home: Path, workspace: Path
) -> None:
    target = workspace / "SchemaMaster.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"MISC", [_simple(b"MISC", 0x01000900, "KeepMisc")])],
        )
    )

    plan = editing.create_record(
        "SchemaMaster.esp",
        signature="REFR",
        editor_id="SchemaRef",
        subrecords=[],
        fields=[
            {
                "op": "insert",
                "path": "REFR/2:Base",
                "value": "Other.esm:0x00000800",
            }
        ],
    )
    assert plan["addedMasters"] == ["Other.esm"]
    assert plan["formId"] == "0x02000800"
    assert plan["remappedSelfRecords"] == [
        {"signature": "MISC", "from": "0x01000900", "to": "0x02000900"}
    ]
    resolution = plan["fieldOperations"][0]["formIdResolutions"][0]
    assert resolution["origin"] == "Other.esm"
    assert resolution["rawFormId"] == "0x01000800"

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert editing.inspect_plugin(target)["masters"] == [
        "Skyrim.esm",
        "Other.esm",
    ]
    assert _field_value(_snapshot(target, 0x02000800), "REFR/2:Base") == 0x01000800
    assert _record_ids(target) == sorted(
        [(b"MISC", 0x02000900), (b"REFR", 0x02000800)]
    )


def test_apply_rechecks_formid_collision_with_forced_target_change(
    home: Path, workspace: Path
) -> None:
    target = workspace / "Recheck.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    plan = editing.create_record(
        "Recheck.esp",
        signature="STAT",
        editor_id="NewStat",
        subrecords=[],
    )
    assert plan["formId"] == "0x01000800"
    assert plan["validation"]["ok"] is True

    external = _plugin_bytes(
        ["Skyrim.esm"],
        [_group(b"STAT", [_simple(b"STAT", 0x01000800, "ExternalStat")])],
    )
    target.write_bytes(external)

    with pytest.raises(EditingError) as exc_info:
        editing.apply_plan(plan["planId"], force=True)
    assert exc_info.value.code == "form_id_collision"
    assert target.read_bytes() == external

