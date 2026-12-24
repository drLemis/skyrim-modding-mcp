"""Tests for inline and localized string editing, bundles, and install."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from types import SimpleNamespace

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import EditingError, StaleFileError

BOOK_A = 0x01000800
BOOK_B = 0x01000801
SHARED_TEXT_ID = 1
BOOK_DESC_ID = 2
OTHER_DESC_ID = 3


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


def _build_books(localized: bool) -> bytes:
    with bk.PluginWriter(bk.Game.SKYRIM_SE) as writer:
        writer.add_master("Skyrim.esm")
        if localized:
            writer.set_localized(True)
        records: list[tuple[int, str, bytes, bytes]] = []
        if localized:
            records = [
                (BOOK_A, "TestBook", struct.pack("<I", SHARED_TEXT_ID), struct.pack("<I", BOOK_DESC_ID)),
                (BOOK_B, "SecondBook", struct.pack("<I", SHARED_TEXT_ID), struct.pack("<I", OTHER_DESC_ID)),
            ]
        else:
            records = [
                (BOOK_A, "TestBook", b"Inline Name\x00", b"Inline Desc\x00"),
                (BOOK_B, "SecondBook", b"Second Name\x00", b"Second Desc\x00"),
            ]
        group = bk.WritableGroup.new(b"BOOK")
        for form_id, editor_id, full_payload, desc_payload in records:
            record = bk.WritableRecord.new(b"BOOK", 0, form_id, 44)
            record.add_subrecord(b"EDID", editor_id.encode("ascii") + b"\x00")
            record.add_subrecord(b"OBND", struct.pack("<6h", 0, 0, 0, 1, 1, 1))
            record.add_subrecord(b"FULL", full_payload)
            record.add_subrecord(b"DESC", desc_payload)
            group.add_record(record)
        writer.add_group(group)
        return writer.write_to_bytes()


def _write_localized_tables(
    folder: Path, stem: str = "Loc", *, uppercase: bool = True
) -> None:
    strings = folder / "Strings"
    strings.mkdir(parents=True, exist_ok=True)
    language = "ENGLISH" if uppercase else "english"
    with bk.StringTable.new(bk.StringFileKind.STRINGS) as table:
        table.insert(SHARED_TEXT_ID, b"Shared Name\x00")
        table.insert(9, b"Unused Name\x00")
        table.write_to_file(strings / f"{stem}_{language}.STRINGS")
    with bk.StringTable.new(bk.StringFileKind.DL_STRINGS) as table:
        table.insert(BOOK_DESC_ID, b"Book Desc\x00")
        table.insert(OTHER_DESC_ID, b"Other Desc\x00")
        table.write_to_file(strings / f"{stem}_{language}.DLSTRINGS")
    with bk.StringTable.new(bk.StringFileKind.IL_STRINGS) as table:
        table.write_to_file(strings / f"{stem}_{language}.ILSTRINGS")


def _write_inline_fixture(workspace: Path, name: str = "Inline.esp") -> Path:
    path = workspace / name
    path.write_bytes(_build_books(localized=False))
    return path


def _write_localized_fixture(
    workspace: Path, name: str = "Loc.esp", *, uppercase: bool = True
) -> Path:
    path = workspace / name
    path.write_bytes(_build_books(localized=True))
    _write_localized_tables(workspace, path.stem, uppercase=uppercase)
    return path


def _decode_strings(
    plugin_path: Path, language: str = "english"
) -> list[dict[str, object]]:
    catalog = bk.SchemaCatalog.embedded()
    package = catalog.package(bk.Game.SKYRIM_SE)
    context = bk.SemanticContext(package)
    tables = None
    try:
        with bk.Plugin.open(plugin_path, bk.Game.SKYRIM_SE) as plugin:
            if plugin.is_localized:
                tables = bk.LocalizationSet.open(plugin_path, language)
            result = []
            for ref in bk.iter_strings(plugin, context, tables):
                result.append(
                    {
                        "formId": int(ref.identity.form_id),
                        "path": str(ref.identity.subrecord_path),
                        "text": ref.text,
                        "storage": ref.storage,
                        "stringId": ref.string_id,
                        "table": ref.table_kind.name if ref.table_kind is not None else None,
                    }
                )
            return result
    finally:
        if tables is not None:
            tables.close()
        context.close()
        package.close()
        catalog.close()


def _decode_installed_strings(
    plugin_path: Path, language: str = "english"
) -> list[dict[str, object]]:
    return _decode_strings(plugin_path, language)


def _table_text(plugin_path: Path, kind: bk.StringFileKind, language: str, string_id: int):
    with bk.LocalizationSet.open(plugin_path, language) as tables:
        return tables.get_str(kind, string_id)


def test_inline_string_edit_previews_and_applies_expected_text(
    home: Path, workspace: Path
) -> None:
    plugin_path = _write_inline_fixture(workspace)
    original = plugin_path.read_bytes()

    plan = editing.string_edit(
        "Inline.esp",
        "TestBook",
        new_text="New Inline Name",
        path="BOOK/3:Name",
    )

    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["oldText"] == "Inline Name"
    assert plan["newText"] == "New Inline Name"
    assert plan["targetTable"] == "INLINE"
    assert plan["tableFile"] is None
    assert plan["storage"] == "inline"
    assert plan["oldStringId"] is None
    assert plan["newStringId"] is None
    assert plan["allocatedNewId"] is False
    assert plan["changed"] is True
    assert plan["preview"]["oldText"] == "Inline Name"
    assert plan["preview"]["newText"] == "New Inline Name"
    assert plan["preview"]["targetTable"] == "INLINE"
    assert plan["preview"]["stringEdit"]["oldText"] == "Inline Name"
    assert plan["bundle"]["outputDir"] == str(workspace.resolve())
    assert [item["role"] for item in plan["bundle"]["files"]] == ["plugin", "manifest"]
    assert plugin_path.read_bytes() == original
    assert not (workspace / "manifest.json").exists()

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert applied["backupId"]
    assert applied["backup"]["kind"] == "pre-apply"
    assert plugin_path.read_bytes() != original
    assert (workspace / "manifest.json").is_file()
    manifest = editing.read_bundle_manifest(workspace, expected_plugin="Inline.esp")
    assert manifest is not None
    assert manifest["plugin"] == "Inline.esp"
    assert [item["path"] for item in manifest["files"]] == ["Inline.esp"]

    decoded = _decode_strings(plugin_path)
    assert [(item["formId"], item["path"], item["text"]) for item in decoded] == [
        (BOOK_A, "BOOK/3:Name", "New Inline Name"),
        (BOOK_A, "BOOK/6:Book Text", "Inline Desc"),
        (BOOK_B, "BOOK/3:Name", "Second Name"),
        (BOOK_B, "BOOK/6:Book Text", "Second Desc"),
    ]

    plan2 = editing.string_edit(
        "Inline.esp",
        BOOK_A,
        text="Updated Desc",
        subrecord="DESC",
        apply=True,
    )
    assert plan2["ok"] is True
    assert plan2["status"] == "applied"
    assert plan2["oldText"] == "Inline Desc"
    assert plan2["newText"] == "Updated Desc"
    decoded2 = _decode_strings(plugin_path)
    assert next(
        item["text"]
        for item in decoded2
        if item["formId"] == BOOK_A and item["path"] == "BOOK/6:Book Text"
    ) == "Updated Desc"


def test_localized_edit_allocates_fresh_id_and_keeps_shared_old_id(
    home: Path, workspace: Path, tmp_path: Path
) -> None:
    plugin_path = _write_localized_fixture(workspace, uppercase=False)
    source_table = workspace / "Strings" / "Loc_english.STRINGS"
    before_plugin = plugin_path.read_bytes()
    before_table = source_table.read_bytes()

    plan = editing.string_edit(
        "Loc.esp",
        "TestBook",
        new_text="Changed Shared Name",
        path="BOOK/3:Name",
    )

    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["storage"] == "external"
    assert plan["oldText"] == "Shared Name"
    assert plan["newText"] == "Changed Shared Name"
    assert plan["targetTable"] == "STRINGS"
    assert plan["tableFile"] == "Strings/Loc_english.STRINGS"
    assert plan["oldStringId"] == SHARED_TEXT_ID
    assert plan["newStringId"] is not None
    assert plan["newStringId"] != SHARED_TEXT_ID
    assert plan["allocatedNewId"] is True
    assert plan["sharedOldIdReferenceCount"] == 1
    assert plan["preview"]["oldText"] == "Shared Name"
    assert plan["preview"]["newText"] == "Changed Shared Name"
    assert plan["preview"]["targetTable"] == "STRINGS"
    assert plan["preview"]["tableFile"] == "Strings/Loc_english.STRINGS"
    assert plan["bundle"]["stringTables"] == [
        "Strings/Loc_english.DLSTRINGS",
        "Strings/Loc_english.ILSTRINGS",
        "Strings/Loc_english.STRINGS",
    ]
    assert all(
        (Path(plan["bundle"]["stagedDir"]) / rel).is_file()
        for rel in [
            "Loc.esp",
            "manifest.json",
            "Strings/Loc_english.DLSTRINGS",
            "Strings/Loc_english.ILSTRINGS",
            "Strings/Loc_english.STRINGS",
        ]
    )
    # Preview writes only to the plan workspace; source files stay unchanged.
    assert plugin_path.read_bytes() == before_plugin
    assert source_table.read_bytes() == before_table
    assert not (workspace / "manifest.json").exists()
    assert len(list((workspace / "Strings").iterdir())) == 3

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert applied["backupId"]
    assert applied["backup"]["kind"] == "pre-apply"
    assert len(applied["bundle"]["stringBackupIds"]) >= 1
    assert (workspace / "manifest.json").is_file()
    manifest = editing.read_bundle_manifest(workspace, expected_plugin="Loc.esp")
    assert manifest is not None
    assert manifest["language"] == "english"
    assert {item["path"] for item in manifest["files"]} == {
        "Loc.esp",
        "Strings/Loc_english.DLSTRINGS",
        "Strings/Loc_english.ILSTRINGS",
        "Strings/Loc_english.STRINGS",
    }
    assert {
        item["role"] for item in applied["bundle"]["files"]
    } == {"plugin", "stringTable", "manifest"}
    for item in manifest["files"]:
        assert (workspace / item["path"]).is_file()

    decoded = _decode_strings(plugin_path)
    by_key = {(item["formId"], item["path"]): item for item in decoded}
    changed = by_key[(BOOK_A, "BOOK/3:Name")]
    shared = by_key[(BOOK_B, "BOOK/3:Name")]
    assert changed["text"] == "Changed Shared Name"
    assert changed["stringId"] == plan["newStringId"]
    assert changed["table"] == "STRINGS"
    assert shared["text"] == "Shared Name"
    assert shared["stringId"] == SHARED_TEXT_ID
    assert by_key[(BOOK_A, "BOOK/6:Book Text")]["text"] == "Book Desc"
    assert by_key[(BOOK_B, "BOOK/6:Book Text")]["text"] == "Other Desc"

    # The old ID remains intact for its other users, and the new ID has the new text.
    assert (
        _table_text(plugin_path, bk.StringFileKind.STRINGS, "english", SHARED_TEXT_ID)
        == "Shared Name"
    )
    assert (
        _table_text(
            plugin_path,
            bk.StringFileKind.STRINGS,
            "english",
            int(plan["newStringId"]),
        )
        == "Changed Shared Name"
    )

    history = editing.edit_history()
    events = [event["event"] for event in history["events"]]
    assert "plan_applied" in events


def test_localized_desc_edits_dlstrings_and_selector_errors(
    workspace: Path,
) -> None:
    _write_localized_fixture(workspace, uppercase=False)

    plan = editing.string_edit(
        "Loc.esp",
        BOOK_A,
        new_text="Changed Book Desc",
        path="BOOK/6:Book Text",
    )
    assert plan["oldText"] == "Book Desc"
    assert plan["targetTable"] == "DL_STRINGS"
    assert plan["tableFile"] == "Strings/Loc_english.DLSTRINGS"
    assert plan["oldStringId"] == BOOK_DESC_ID
    assert plan["allocatedNewId"] is True

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    decoded = _decode_strings(workspace / "Loc.esp")
    by_key = {(item["formId"], item["path"]): item for item in decoded}
    assert by_key[(BOOK_A, "BOOK/6:Book Text")]["text"] == "Changed Book Desc"
    assert by_key[(BOOK_B, "BOOK/6:Book Text")]["text"] == "Other Desc"
    assert (
        _table_text(
            workspace / "Loc.esp",
            bk.StringFileKind.DL_STRINGS,
            "english",
            BOOK_DESC_ID,
        )
        == "Book Desc"
    )
    assert (
        _table_text(
            workspace / "Loc.esp",
            bk.StringFileKind.DL_STRINGS,
            "english",
            int(plan["newStringId"]),
        )
        == "Changed Book Desc"
    )

    with pytest.raises(EditingError) as exc_info:
        editing.string_edit("Loc.esp", BOOK_A, new_text="Ambiguous")
    assert exc_info.value.code == "ambiguous_string"

    with pytest.raises(EditingError) as exc_info:
        editing.string_edit(
            "Loc.esp",
            BOOK_A,
            new_text="Missing",
            path="BOOK/99:Missing",
        )
    assert exc_info.value.code == "string_not_found"

    with pytest.raises(EditingError) as exc_info:
        editing.string_edit(
            "Loc.esp",
            BOOK_A,
            new_text="Bad occurrence",
            path="BOOK/3:Name",
            occurrence=3,
        )
    assert exc_info.value.code == "invalid_occurrence"

    with pytest.raises(EditingError) as exc_info:
        editing.string_edit(
            "Loc.esp",
            BOOK_A,
            new_text="Bad language",
            path="BOOK/3:Name",
            language="../english",
        )
    assert exc_info.value.code == "invalid_language"

    with pytest.raises(EditingError) as exc_info:
        editing.string_edit(
            "Loc.esp",
            BOOK_A,
            new_text="Has\x00nul",
            path="BOOK/3:Name",
        )
    assert exc_info.value.code == "invalid_string"


def test_localized_missing_tables_and_stale_source_fail_clearly(
    workspace: Path,
) -> None:
    plugin_path = workspace / "MissingTables.esp"
    plugin_path.write_bytes(_build_books(localized=True))

    with pytest.raises(EditingError) as exc_info:
        editing.string_edit(
            "MissingTables.esp",
            BOOK_A,
            new_text="New",
            path="BOOK/3:Name",
        )
    assert exc_info.value.code == "missing_string_tables"
    assert any("MissingTables_english.STRINGS" in path for path in exc_info.value.details["expectedTables"])

    strings = workspace / "Strings"
    strings.mkdir()
    with bk.StringTable.new(bk.StringFileKind.STRINGS) as table:
        table.insert(SHARED_TEXT_ID, b"Shared Name\x00")
        table.write_to_file(strings / "MissingTables_ENGLISH.STRINGS")

    # DLSTRINGS is missing, so the DESC reference cannot resolve.
    with pytest.raises(EditingError) as exc_info:
        editing.string_edit(
            "MissingTables.esp",
            BOOK_A,
            new_text="New",
            path="BOOK/3:Name",
        )
    assert exc_info.value.code == "missing_string_tables"

    # Build a valid fixture, preview, then change a source table before apply.
    for child in strings.iterdir():
        child.unlink()
    strings.rmdir()
    _write_localized_fixture(workspace, name="Loc.esp")
    plan = editing.string_edit(
        "Loc.esp",
        BOOK_A,
        new_text="Stale Name",
        path="BOOK/3:Name",
    )
    assert plan["status"] == "pending"
    source_table = workspace / "Strings" / "Loc_ENGLISH.STRINGS"
    original_plugin = (workspace / "Loc.esp").read_bytes()
    with bk.StringTable.new(bk.StringFileKind.STRINGS) as table:
        table.insert(SHARED_TEXT_ID, b"Changed Outside\x00")
        table.write_to_file(source_table)
    with pytest.raises(StaleFileError) as exc_info:
        editing.apply_plan(plan["planId"])
    assert exc_info.value.code == "stale_file"
    assert (workspace / "Loc.esp").read_bytes() == original_plugin


def test_install_copies_full_localized_bundle_with_backup_and_validation(
    home: Path, workspace: Path, tmp_path: Path
) -> None:
    _write_localized_fixture(workspace, name="Loc.esp")
    edited = editing.string_edit(
        "Loc.esp",
        BOOK_A,
        new_text="Installed Name",
        path="BOOK/3:Name",
        apply=True,
    )
    assert edited["status"] == "applied"
    assert edited["newText"] == "Installed Name"

    strings_dir = workspace / "Strings"
    (strings_dir / "Other_ENGLISH.STRINGS").write_bytes(b"unrelated table")
    (strings_dir / "Loc_FRENCH.STRINGS").write_bytes(b"other language")
    (strings_dir / "Ignored.txt").write_text("not a table", encoding="utf-8")

    data = tmp_path / "Skyrim" / "Data"
    data.mkdir(parents=True)
    (data / "Skyrim.esm").write_bytes(
        editing.build_plugin_bytes(kind="esm", masters=[], description="Synthetic master")
    )
    data_strings = data / "Strings"
    data_strings.mkdir()
    (data / "Loc.esp").write_bytes(
        editing.build_plugin_bytes(kind="esp", masters=["Skyrim.esm"], description="Old install")
    )
    (data_strings / "Loc_english.STRINGS").write_bytes(b"old strings")
    (data_strings / "Keep_ENGLISH.STRINGS").write_bytes(b"keep me")

    refresh_calls: list[Path] = []

    def refresh(target: Path) -> dict:
        refresh_calls.append(target)
        return {"refreshed": True, "running": False, "errors": []}

    installed = editing.install_plugin(
        "Loc.esp",
        data_dir=data,
        refresh_callback=refresh,
    )

    assert installed["ok"] is True
    assert installed["installed"] is True
    assert installed["localized"] is True
    assert installed["backupId"]
    assert Path(installed["backup"]["backupPath"]).is_file()
    assert installed["backup"]["kind"] == "install"
    assert installed["strings"]["copied"] == [
        "Strings/Loc_english.DLSTRINGS",
        "Strings/Loc_english.ILSTRINGS",
        "Strings/Loc_english.STRINGS",
    ]
    assert installed["strings"]["validation"]["ok"] is True
    assert installed["strings"]["validation"]["checkedReferences"] == 4
    assert installed["strings"]["language"] == "english"
    assert installed["bundle"]["verified"] is True
    assert installed["bundle"]["manifest"]["language"] == "english"
    assert installed["strings"]["backupIds"]
    saved_string_backup = editing.load_backup(installed["strings"]["backupIds"][0])
    assert Path(saved_string_backup["backupPath"]).read_bytes() == b"old strings"
    assert refresh_calls and refresh_calls[0].resolve() == (data / "Loc.esp").resolve()
    assert installed["indexRefresh"]["refreshed"] is True

    assert (data / "Loc.esp").read_bytes() == (workspace / "Loc.esp").read_bytes()
    assert not (data / "manifest.json").exists()
    assert not (data_strings / "Other_ENGLISH.STRINGS").exists()
    assert not (data_strings / "Loc_FRENCH.STRINGS").exists()
    assert not (data_strings / "Ignored.txt").exists()
    assert (data_strings / "Keep_ENGLISH.STRINGS").read_bytes() == b"keep me"
    assert (data_strings / "Loc_english.DLSTRINGS").is_file()
    assert (data_strings / "Loc_english.ILSTRINGS").is_file()
    assert (data_strings / "Loc_english.STRINGS").is_file()

    decoded = _decode_installed_strings(data / "Loc.esp")
    by_key = {(item["formId"], item["path"]): item for item in decoded}
    assert by_key[(BOOK_A, "BOOK/3:Name")]["text"] == "Installed Name"
    assert by_key[(BOOK_B, "BOOK/3:Name")]["text"] == "Shared Name"

    # Tampered bundle files fail manifest hash validation before Data changes.
    tampered = workspace / "Strings" / "Loc_english.STRINGS"
    original_table = tampered.read_bytes()
    tampered.write_bytes(original_table + b"tamper")
    before_data_plugin = (data / "Loc.esp").read_bytes()
    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin("Loc.esp", data_dir=data)
    assert exc_info.value.code == "bundle_hash_mismatch"
    assert (data / "Loc.esp").read_bytes() == before_data_plugin
    tampered.write_bytes(original_table)


def test_install_refuses_localized_plugin_with_missing_required_tables(
    workspace: Path, tmp_path: Path
) -> None:
    plugin_path = workspace / "Missing.esp"
    plugin_path.write_bytes(_build_books(localized=True))
    data = tmp_path / "Data"
    data.mkdir()
    (data / "Skyrim.esm").write_bytes(
        editing.build_plugin_bytes(kind="esm", masters=[], description="Synthetic master")
    )

    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin("Missing.esp", data_dir=data)
    assert exc_info.value.code == "missing_string_tables"
    assert not (data / "Missing.esp").exists()


def test_string_edit_tool_module_registers_and_calls(
    home: Path, workspace: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import string_edit

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_string_edit" in tools

    _write_localized_fixture(workspace, name="ToolLoc.esp")

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, object] = {}

        def tool(self, annotations=None):
            def decorate(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    fake = FakeMCP()
    string_edit.register(
        fake,
        lambda ctx, fn: fn(SimpleNamespace()),
        object(),
        object(),
    )

    previewed = fake.tools["skyrim_string_edit"](
        None,
        "ToolLoc.esp",
        "TestBook",
        new_text="Tool New Name",
        path="BOOK/3:Name",
    )
    assert previewed["ok"] is True
    assert previewed["status"] == "pending"
    assert previewed["oldText"] == "Shared Name"
    assert previewed["newText"] == "Tool New Name"
    assert previewed["targetTable"] == "STRINGS"
    assert (workspace / "manifest.json").exists() is False

    applied = fake.tools["skyrim_string_edit"](
        None,
        "ToolLoc.esp",
        BOOK_A,
        text="Tool Desc",
        subrecord="DESC",
        apply=True,
    )
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert applied["targetTable"] == "DL_STRINGS"

    failed = fake.tools["skyrim_string_edit"](
        None,
        "ToolLoc.esp",
        BOOK_A,
        new_text="Ambiguous",
    )
    assert failed["ok"] is False
    assert failed["errorType"] == "ambiguous_string"
