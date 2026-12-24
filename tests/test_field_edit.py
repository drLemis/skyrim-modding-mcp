"""Tests for schema-path and raw subrecord edits."""

from __future__ import annotations

import asyncio
import struct
import threading
from pathlib import Path
from types import SimpleNamespace

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import EditingError, ValidationFailedError

LOCAL_STAT = 0x01000800
LOCAL_WATER = 0x01000801
LOCAL_RAW = 0x01000802
LOCAL_MAT = 0x01000803


def _build_plugin() -> bytes:
    records = [
        (
            b"STAT",
            LOCAL_STAT,
            [
                (b"EDID", b"TestStat\x00"),
                (b"OBND", struct.pack("<6h", 0, 0, 0, 1, 2, 3)),
                (b"MODS", struct.pack("<I", 0)),
                (b"ZZZZ", b"hello"),
            ],
        ),
        (
            b"WATR",
            LOCAL_WATER,
            [
                (b"EDID", b"TestWater\x00"),
                (b"TNAM", struct.pack("<I", 0x111)),
            ],
        ),
        (
            b"MATT",
            LOCAL_MAT,
            [(b"EDID", b"TestMaterial\x00")],
        ),
        (
            b"ZZZZ",
            LOCAL_RAW,
            [
                (b"EDID", b"RawOnly\x00"),
                (b"DATA", b"\x01\x02\x03"),
            ],
        ),
    ]
    with bk.PluginWriter(bk.Game.SKYRIM_SE) as writer:
        writer.add_master("Skyrim.esm")
        groups: dict[bytes, list[bk.WritableRecord]] = {}
        for signature, form_id, subrecords in records:
            record = bk.WritableRecord.new(signature, 0, form_id, 44)
            for sub_sig, payload in subrecords:
                record.add_subrecord(sub_sig, payload)
            groups.setdefault(signature, []).append(record)
        for signature, group_records in groups.items():
            group = bk.WritableGroup.new(signature)
            for record in group_records:
                group.add_record(record)
            writer.add_group(group)
        return writer.write_to_bytes()


def _raw_subrecords(path: Path, form_id: int) -> list[tuple[bytes, bytes]]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        return [
            (bytes(record.subrecord_at(i).signature), bytes(record.subrecord_at(i).raw_bytes))
            for i in range(record.subrecord_count())
        ]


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
                    {
                        child.name: child.value.value
                        for child in item.fields
                    }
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


@pytest.fixture
def target(workspace: Path) -> Path:
    path = workspace / "EditFixture.esp"
    path.write_bytes(_build_plugin())
    return path


def test_schema_edit_previews_old_and_new_values_without_writing(target: Path) -> None:
    before = target.read_bytes()
    target_identity = {
        "signature": "STAT",
        "formId": "0x01000800",
        "editorId": "TestStat",
    }

    plan = editing.record_edit(
        "EditFixture.esp",
        "TestStat",
        [
            {"op": "set", "path": "STAT/0:Editor ID", "value": "RenamedStat"},
            {
                "op": "set",
                "path": "STAT/1:Object Bounds/payload/0:X1",
                "value": 42,
            },
            {
                "op": "set",
                "path": "STAT/2:Model/2:Alternate Textures",
                "value": [
                    {
                        "3D Name": "foo",
                        "New Texture": "TestMaterial",
                        "3D Index": 7,
                    }
                ],
            },
        ],
    )

    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert target.read_bytes() == before
    assert editing.list_backups() == []
    report = plan["recordEdit"]
    assert report["record"]["signature"] == "STAT"
    assert report["record"]["formId"] == "0x01000800"
    assert report["record"]["editorId"] == "RenamedStat"
    assert report["operationCount"] == 3
    operations = report["operations"]
    assert operations[0]["path"] == "STAT/0:Editor ID"
    assert operations[0]["old"] == "TestStat"
    assert operations[0]["new"] == "RenamedStat"
    assert operations[1]["path"] == "STAT/1:Object Bounds/payload/0:X1"
    assert operations[1]["old"] == 0
    assert operations[1]["new"] == 42
    assert operations[2]["path"] == "STAT/2:Model/2:Alternate Textures"
    assert operations[2]["old"] == []
    assert operations[2]["new"][0]["3D Name"] == "foo"
    assert operations[2]["new"][0]["New Texture"] == LOCAL_MAT
    assert operations[2]["formId"]["resolved"] is True
    assert operations[2]["formId"]["signature"] == "MATT"
    assert operations[2]["formId"]["editorId"] == "TestMaterial"
    assert operations[2]["formId"]["rawFormId"] == "0x01000803"
    assert "STAT/1:Object Bounds/payload/0:X1" in plan["preview"]["summary"]
    assert "FormID" in operations[2]["summary"]
    assert plan["preview"]["recordEdit"]["record"]["formId"] == "0x01000800"
    assert plan["validation"]["ok"] is True

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert applied["backup"]["kind"] == "pre-apply"
    assert target.read_bytes() != before
    snapshot = _snapshot(target, LOCAL_STAT)
    assert _field_value(snapshot, "STAT/0:Editor ID") == "RenamedStat"
    assert _field_value(snapshot, "STAT/1:Object Bounds/payload/0:X1") == 42
    array_value = _field_value(snapshot, "STAT/2:Model/2:Alternate Textures")
    assert array_value[0]["3D Name"] == "foo"
    assert array_value[0]["New Texture"] == LOCAL_MAT
    assert array_value[0]["3D Index"] == 7
    assert (b"ZZZZ", b"hello") in _raw_subrecords(target, LOCAL_STAT)


def test_schema_insert_remove_and_occurrence_errors(target: Path) -> None:
    plan = editing.record_edit(
        "EditFixture.esp",
        "TestStat",
        [
            {
                "op": "insert",
                "path": "STAT/2:Model/0:Model FileName",
                "value": "clutter/test.nif",
            },
            {"op": "remove", "path": "STAT/1:Object Bounds"},
        ],
        apply=True,
    )
    assert plan["status"] == "applied"
    assert plan["recordEdit"]["operations"][0]["old"] is None
    assert plan["recordEdit"]["operations"][0]["new"] == "clutter/test.nif"
    assert plan["recordEdit"]["operations"][1]["old"]["X1"] == 0
    assert plan["recordEdit"]["operations"][1]["new"] is None
    snapshot = _snapshot(target, LOCAL_STAT)
    assert _field_value(snapshot, "STAT/2:Model/0:Model FileName") == "clutter/test.nif"
    assert all(field.path != "STAT/1:Object Bounds" for field in snapshot.fields)
    assert (b"ZZZZ", b"hello") in _raw_subrecords(target, LOCAL_STAT)


def test_formid_fields_resolve_and_show_target_in_preview(target: Path) -> None:
    plan = editing.record_edit(
        "EditFixture.esp",
        "TestWater",
        [
            {
                "op": "set",
                "path": "WATR/6:Material",
                "value": "TestMaterial",
            }
        ],
    )
    operation = plan["recordEdit"]["operations"][0]
    assert operation["old"] == 0x111
    assert operation["new"] == LOCAL_MAT
    assert operation["formId"]["resolved"] is True
    assert operation["formId"]["origin"] == "EditFixture.esp"
    assert operation["formId"]["signature"] == "MATT"
    assert operation["formId"]["editorId"] == "TestMaterial"
    assert operation["formId"]["rawFormId"] == "0x01000803"
    assert "TestMaterial" in operation["summary"]

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    snapshot = _snapshot(target, LOCAL_WATER)
    assert _field_value(snapshot, "WATR/6:Material") == LOCAL_MAT


def test_formid_resolver_callback_uses_existing_lookup_rules(target: Path) -> None:
    calls: list[object] = []

    def lookup(query):
        calls.append(query)
        return {
            "match": "formid",
            "origin": "skyrim.esm",
            "object_id": 0x123,
            "record": {
                "origin": "skyrim.esm",
                "object_id": 0x123,
                "signature": "KYWD",
                "editor_id": "TestKeyword",
                "plugin_display": "Skyrim.esm",
            },
        }

    plan = editing.record_edit(
        "EditFixture.esp",
        "TestWater",
        [
            {
                "op": "set",
                "path": "WATR/6:Material",
                "value": "0x00000123",
                "occurrence": 0,
            }
        ],
        resolve_form_id=lookup,
    )
    operation = plan["recordEdit"]["operations"][0]
    assert calls == ["0x00000123"]
    assert operation["formId"]["resolved"] is True
    assert operation["formId"]["source"] == "index"
    assert operation["formId"]["rawFormId"] == "0x00000123"
    assert operation["formId"]["editorId"] == "TestKeyword"
    assert operation["formId"]["signature"] == "KYWD"
    assert operation["formId"]["winningPlugin"] == "Skyrim.esm"
    assert "TestKeyword" in operation["summary"]

    with pytest.raises(EditingError) as exc_info:
        editing.record_edit(
            "EditFixture.esp",
            "TestWater",
            [
                {
                    "op": "set",
                    "path": "WATR/6:Material",
                    "value": "Other.esp:0x123",
                }
            ],
            resolve_form_id=lambda query: {
                "origin": "Other.esp",
                "object_id": 0x123,
                "record": {"signature": "KYWD", "editor_id": "Elsewhere"},
            },
        )
    assert exc_info.value.code == "form_id_missing_master"


def test_raw_edits_support_set_insert_and_remove_by_occurrence(target: Path) -> None:
    before = target.read_bytes()
    plan = editing.record_edit(
        "EditFixture.esp",
        "TestStat",
        [
            {
                "op": "insert",
                "signature": "TEST",
                "payload": {"text": "abc"},
            },
            {
                "op": "set",
                "signature": "ZZZZ",
                "occurrence": 0,
                "payload": "hex:0102",
            },
            {
                "op": "insert",
                "signature": "ZZZZ",
                "occurrence": 1,
                "payload": {"base64": "aGVsbG8="},
            },
            {
                "op": "remove",
                "signature": "ZZZZ",
                "occurrence": 0,
            },
        ],
    )
    assert plan["ok"] is True
    assert target.read_bytes() == before
    operations = plan["recordEdit"]["operations"]
    assert operations[0]["signature"] == "TEST"
    assert operations[0]["old"] is None
    assert operations[0]["newHex"] == "0x616263"
    assert operations[0]["newRaw"]["text"] == "abc"
    assert operations[1]["oldHex"] == "0x68656c6c6f"
    assert operations[1]["newHex"] == "0x0102"
    assert operations[1]["occurrence"] == 0
    assert operations[2]["occurrence"] == 1
    assert operations[2]["newHex"] == "0x68656c6c6f"
    assert operations[3]["oldHex"] == "0x0102"
    assert operations[3]["newHex"] is None
    assert "raw ZZZZ" in operations[1]["summary"]

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    subs = _raw_subrecords(target, LOCAL_STAT)
    assert [sig for sig, _ in subs] == [b"EDID", b"OBND", b"MODS", b"ZZZZ", b"TEST"]
    assert subs[3] == (b"ZZZZ", b"hello")
    assert subs[4] == (b"TEST", b"abc")


def test_raw_edit_on_uncovered_record_works_and_reports_schema_warning(
    target: Path,
) -> None:
    before = target.read_bytes()
    result = editing.record_edit(
        "EditFixture.esp",
        "RawOnly",
        [
            {
                "op": "set",
                "signature": "DATA",
                "payload": {"bytes": [9, 8, 7]},
            },
            {
                "op": "insert",
                "signature": "NEW1",
                "payload": "text:ok",
            },
        ],
        apply=True,
    )
    assert result["status"] == "applied"
    assert result["recordEdit"]["schemaDecoded"] is False
    assert result["recordEdit"]["schemaWarnings"]
    assert any(
        finding["kind"] == "schema_unavailable"
        for finding in result["recordEdit"]["schemaFindings"]
    )
    assert result["schemaWarnings"]
    assert result["validation"]["ok"] is True
    assert any(
        finding["severity"] == "warning" and finding["kind"] == "schema_unavailable"
        for finding in result["validation"]["findings"]
    )
    assert result["backup"]["kind"] == "pre-apply"
    assert target.read_bytes() != before
    subs = _raw_subrecords(target, LOCAL_RAW)
    assert subs == [
        (b"EDID", b"RawOnly\x00"),
        (b"DATA", b"\x09\x08\x07"),
        (b"NEW1", b"ok"),
    ]


@pytest.mark.parametrize(
    ("operations", "expected_code"),
    [
        ([{"op": "replace", "path": "STAT/0:Editor ID", "value": "X"}], "invalid_operation"),
        (
            [
                {
                    "op": "set",
                    "path": "STAT/0:Editor ID",
                    "signature": "EDID",
                    "value": "X",
                }
            ],
            "invalid_operation",
        ),
        ([{"op": "set", "value": 1}], "invalid_operation"),
        ([{"op": "set", "path": "STAT/99:Missing", "value": 1}], "invalid_path"),
        (
            [
                {
                    "op": "set",
                    "path": "STAT/2:Model/0:Model FileName",
                    "value": "a.nif",
                }
            ],
            "path_not_present",
        ),
        (
            [
                {
                    "op": "insert",
                    "path": "STAT/0:Editor ID",
                    "value": "Dup",
                }
            ],
            "path_already_exists",
        ),
        (
            [
                {
                    "op": "set",
                    "path": "STAT/1:Object Bounds/payload/0:X1",
                    "value": "not-int",
                }
            ],
            "invalid_value",
        ),
        (
            [
                {
                    "op": "set",
                    "path": "STAT/1:Object Bounds/payload/0:X1",
                    "value": True,
                }
            ],
            "invalid_value",
        ),
        (
            [
                {
                    "op": "set",
                    "path": "STAT/1:Object Bounds/payload/0:X1",
                    "value": None,
                }
            ],
            "invalid_value",
        ),
        (
            [
                {
                    "op": "set",
                    "path": "STAT/2:Model/2:Alternate Textures",
                    "value": "not-a-list",
                }
            ],
            "invalid_value",
        ),
        (
            [
                {
                    "op": "set",
                    "path": "STAT/0:Editor ID",
                    "value": "X",
                    "occurrence": 3,
                }
            ],
            "invalid_occurrence",
        ),
        (
            [
                {
                    "op": "set",
                    "signature": "ZZZZ",
                    "occurrence": 5,
                    "payload": "hex:00",
                }
            ],
            "invalid_occurrence",
        ),
        (
            [
                {
                    "op": "insert",
                    "signature": "ZZZZ",
                    "occurrence": 5,
                    "payload": "hex:00",
                }
            ],
            "invalid_occurrence",
        ),
        ([{"op": "set", "signature": "ZZZZ"}], "invalid_raw_payload"),
        (
            [{"op": "set", "signature": "ZZZZ", "payload": "0102"}],
            "invalid_raw_payload",
        ),
        (
            [{"op": "set", "signature": "ZZZZ", "payload": {"hex": "zz"}}],
            "invalid_raw_payload",
        ),
        (
            [{"op": "set", "signature": "ZZZZ", "payload": {"base64": "!!!"}}],
            "invalid_raw_payload",
        ),
        (
            [{"op": "set", "signature": "ZZZZ", "payload": {"text": "é"}}],
            "invalid_raw_payload",
        ),
        (
            [{"op": "set", "signature": "ZZZZ", "payload": {"bytes": [256]}}],
            "invalid_raw_payload",
        ),
        (
            [
                {
                    "op": "set",
                    "signature": "TOOLONG",
                    "payload": "text:abc",
                }
            ],
            "invalid_signature",
        ),
        (
            [
                {
                    "op": "remove",
                    "signature": "ZZZZ",
                    "payload": "text:abc",
                }
            ],
            "invalid_operation",
        ),
    ],
)
def test_rejected_edits_return_clear_errors_without_writing(
    target: Path,
    operations: list[dict],
    expected_code: str,
) -> None:
    before = target.read_bytes()
    with pytest.raises(EditingError) as exc_info:
        editing.record_edit("EditFixture.esp", "TestStat", operations)
    assert exc_info.value.code == expected_code
    assert exc_info.value.message
    assert target.read_bytes() == before
    assert editing.list_plans() == []
    assert editing.list_backups() == []


def test_rejected_record_formid_and_schema_coverage(target: Path) -> None:
    before = target.read_bytes()
    with pytest.raises(EditingError) as exc_info:
        editing.record_edit(
            "EditFixture.esp",
            "NoSuchRecord",
            [{"op": "set", "path": "STAT/0:Editor ID", "value": "X"}],
        )
    assert exc_info.value.code == "record_not_found"

    with pytest.raises(EditingError) as exc_info:
        editing.record_edit(
            "EditFixture.esp",
            "RawOnly",
            [{"op": "set", "path": "ZZZZ/0:Editor ID", "value": "X"}],
        )
    assert exc_info.value.code == "schema_unavailable"

    with pytest.raises(EditingError) as exc_info:
        editing.record_edit(
            "EditFixture.esp",
            "TestWater",
            [
                {
                    "op": "set",
                    "path": "WATR/6:Material",
                    "value": "MissingEditorId",
                }
            ],
        )
    assert exc_info.value.code == "invalid_form_id"
    assert target.read_bytes() == before
    assert editing.list_plans() == []
    assert editing.list_backups() == []


def test_failed_validation_leaves_target_unchanged(target: Path) -> None:
    before = target.read_bytes()
    editing.register_validator(
        "reject-record-edit-test",
        lambda path: "forced validation failure",
        extensions=[".esp"],
    )
    try:
        with pytest.raises(ValidationFailedError):
            editing.record_edit(
                "EditFixture.esp",
                "TestStat",
                [{"op": "set", "path": "STAT/0:Editor ID", "value": "Rejected"}],
                apply=True,
            )
    finally:
        editing.unregister_validator("reject-record-edit-test")
    assert target.read_bytes() == before
    assert target.read_bytes() != b""
    assert editing.list_backups() == []


def test_tool_module_registers_and_calls_record_edit(
    workspace: Path, target: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import record_edit

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_record_edit" in tools
    schema = tools["skyrim_record_edit"].input_schema
    assert {"plugin", "record", "operations"}.issubset(schema["properties"])

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, object] = {}

        def tool(self, annotations=None):
            def decorate(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    fake = FakeMCP()
    fake_engine = SimpleNamespace(
        lock=threading.RLock(),
        _resolve_identity=lambda query: (_ for _ in ()).throw(RuntimeError("no index")),
    )
    record_edit.register(
        fake,
        lambda ctx, fn: fn(fake_engine),
        object(),
        object(),
    )
    result = fake.tools["skyrim_record_edit"](
        None,
        "EditFixture.esp",
        "TestStat",
        [{"op": "set", "path": "STAT/0:Editor ID", "value": "ViaTool"}],
        apply=True,
    )
    assert result["ok"] is True
    assert result["status"] == "applied"
    assert result["recordEdit"]["record"]["editorId"] == "ViaTool"
    assert (workspace / "EditFixture.esp").is_file()

    refused = fake.tools["skyrim_record_edit"](
        None,
        "EditFixture.esp",
        "0x01000800",
        [{"op": "set", "path": "STAT/99:Missing", "value": 1}],
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "invalid_path"
