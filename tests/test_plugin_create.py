"""Tests for plugin creation, reopening, and separate installation."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from types import SimpleNamespace

import bethkit as bk
import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import (
    EditingError,
    PathOutsideWorkspaceError,
    StaleFileError,
    apply_plan,
)
from skyrim_modding_mcp.engine import Engine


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


def _reopen(path: Path) -> dict:
    return editing.inspect_plugin(path)


def _bethkit_flags(path: Path) -> int:
    return struct.unpack_from("<I", path.read_bytes(), 8)[0]


def test_create_previews_plan_and_writes_nothing_by_default(
    home: Path, workspace: Path
) -> None:
    result = editing.create_plugin(
        "PreviewMod.esp",
        description="Preview only",
        masters=["Skyrim.esm", "Update.esm"],
    )

    target = workspace / "PreviewMod.esp"
    assert result["ok"] is True
    assert result["planId"].startswith("plan-")
    assert result["status"] == "pending"
    assert Path(result["targetPath"]).resolve() == target.resolve()
    assert result["kind"] == "esp"
    assert result["flags"] == {"esm": False, "light": False, "localized": False}
    assert result["masters"] == ["Skyrim.esm", "Update.esm"]
    assert result["description"] == "Preview only"
    assert result["localized"] is False
    assert result["groupCount"] == 0
    assert result["groups"] == []
    assert result["preview"]["operation"] == "create"
    assert result["preview"]["changed"] is True
    assert result["validation"]["ok"] is True
    assert result["backupId"] is None
    assert not target.exists()
    assert (home / "plans" / result["planId"] / "plan.json").is_file()

    applied = apply_plan(result["planId"])
    assert applied["status"] == "applied"
    assert target.is_file()
    assert target.read_bytes() == Path(result["draftPath"]).read_bytes()
    assert _reopen(target)["description"] == "Preview only"


def test_create_applies_esp_and_reopens_with_expected_header(
    workspace: Path,
) -> None:
    result = editing.create_plugin(
        "MyMod",
        kind="esp",
        masters=["Skyrim.esm", "skyrim.esm", "Update.esm"],
        description="Hello from MyMod",
        apply=True,
    )
    target = workspace / "MyMod.esp"

    assert result["status"] == "applied"
    assert target.is_file()
    assert result["masters"] == ["Skyrim.esm", "Update.esm"]

    reopened = _reopen(target)
    assert reopened["masters"] == ["Skyrim.esm", "Update.esm"]
    assert reopened["description"] == "Hello from MyMod"
    assert reopened["flags"] == 0
    assert reopened["flagNames"] == []
    assert reopened["esm"] is False
    assert reopened["light"] is False
    assert reopened["localized"] is False
    assert reopened["pluginKind"] == "FULL"
    assert reopened["groups"] == []
    assert reopened["groupCount"] == 0
    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        assert list(plugin.masters) == ["Skyrim.esm", "Update.esm"]
        assert plugin.description == "Hello from MyMod"
        assert plugin.is_localized is False
        assert plugin.group_count == 0
        assert list(plugin.groups) == []


def test_create_applies_esm_with_esm_flag(workspace: Path) -> None:
    result = editing.create_plugin(
        "MasterMod.esm",
        masters=["Skyrim.esm", "Update.esm", "Dawnguard.esm"],
        description="Master plugin",
        apply=True,
    )
    target = workspace / "MasterMod.esm"

    assert result["status"] == "applied"
    assert result["kind"] == "esm"
    assert result["flags"] == {"esm": True, "light": False, "localized": False}
    reopened = _reopen(target)
    assert reopened["masters"] == ["Skyrim.esm", "Update.esm", "Dawnguard.esm"]
    assert reopened["description"] == "Master plugin"
    assert reopened["esm"] is True
    assert reopened["light"] is False
    assert reopened["localized"] is False
    assert "ESM" in reopened["flagNames"]
    assert reopened["flags"] & 0x1
    assert _bethkit_flags(target) & 0x1


def test_create_applies_esl_with_light_and_localized_flags(
    workspace: Path,
) -> None:
    result = editing.create_plugin(
        "LightMod",
        kind="esl",
        masters=["Skyrim.esm"],
        description="Light localized plugin",
        localized=True,
        apply=True,
    )
    target = workspace / "LightMod.esl"

    assert result["status"] == "applied"
    assert result["kind"] == "esl"
    assert result["flags"] == {"esm": False, "light": True, "localized": True}
    assert result["localized"] is True
    reopened = _reopen(target)
    assert reopened["masters"] == ["Skyrim.esm"]
    assert reopened["description"] == "Light localized plugin"
    assert reopened["esm"] is False
    assert reopened["light"] is True
    assert reopened["localized"] is True
    assert reopened["pluginKind"] == "LIGHT"
    assert set(reopened["flagNames"]) == {"Light", "Localized"}
    assert reopened["flags"] == 0x280
    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        assert plugin.kind == bk.PluginKind.LIGHT
        assert plugin.is_localized is True
        assert plugin.group_count == 0


def test_esp_can_set_light_flag_and_esm_can_be_light(
    workspace: Path,
) -> None:
    esp = editing.create_plugin(
        "LightEsp.esp",
        light=True,
        masters=["Skyrim.esm"],
        apply=True,
    )
    assert esp["kind"] == "esp"
    assert esp["flags"]["light"] is True
    assert _reopen(workspace / "LightEsp.esp")["light"] is True

    esm = editing.create_plugin(
        "LightMaster.esm",
        kind="esm",
        light=True,
        masters=["Skyrim.esm"],
        apply=True,
    )
    assert esm["kind"] == "esm"
    reopened = _reopen(workspace / "LightMaster.esm")
    assert reopened["esm"] is True
    assert reopened["light"] is True
    assert reopened["flags"] == 0x201


def test_create_validates_kind_flags_masters_and_description(
    workspace: Path,
) -> None:
    with pytest.raises(EditingError) as exc_info:
        editing.create_plugin("BadKind", kind="ba2")
    assert exc_info.value.code == "invalid_plugin_kind"

    with pytest.raises(EditingError) as exc_info:
        editing.create_plugin("BadName.txt", masters=["Skyrim.esm"])
    assert exc_info.value.code == "invalid_plugin_extension"

    with pytest.raises(EditingError) as exc_info:
        editing.create_plugin("Mismatch.esp", kind="esm")
    assert exc_info.value.code == "invalid_plugin_kind"

    with pytest.raises(EditingError) as exc_info:
        editing.create_plugin("BadFlags.esl", light=False)
    assert exc_info.value.code == "invalid_plugin_flags"

    with pytest.raises(EditingError) as exc_info:
        editing.create_plugin("BadFlags.esp", light="yes")  # type: ignore[arg-type]
    assert exc_info.value.code == "invalid_plugin_flags"

    for bad_master in (
        "",
        "Skyrim",
        "../Skyrim.esm",
        "sub/Skyrim.esm",
        "Skyrim.esm ",
        "Bad<Name>.esm",
    ):
        with pytest.raises(EditingError) as exc_info:
            editing.create_plugin("MasterCheck.esp", masters=[bad_master])
        assert exc_info.value.code in ("invalid_filename", "invalid_plugin_extension")

    with pytest.raises(EditingError) as exc_info:
        editing.create_plugin("SelfMaster.esp", masters=["selfmaster.esp"])
    assert exc_info.value.code == "invalid_masters"

    with pytest.raises(EditingError) as exc_info:
        editing.create_plugin("BadDesc.esp", description="has\x00nul")
    assert exc_info.value.code == "invalid_description"

    with pytest.raises(EditingError) as exc_info:
        editing.create_plugin("LongDesc.esp", description="x" * 2000)
    assert exc_info.value.code == "invalid_description"

    assert not (workspace / "BadKind.esp").exists()
    assert not (workspace / "MasterCheck.esp").exists()


def test_create_validates_output_path_and_allows_explicit_absolute_path(
    workspace: Path, tmp_path: Path
) -> None:
    with pytest.raises(EditingError) as exc_info:
        editing.create_plugin("../escape.esp", masters=["Skyrim.esm"])
    assert exc_info.value.code == "invalid_filename"

    with pytest.raises(PathOutsideWorkspaceError):
        editing.create_plugin(
            "Escape.esp", masters=["Skyrim.esm"], output_path="../escape.esp"
        )

    with pytest.raises(EditingError) as exc_info:
        editing.create_plugin("Notes.txt", masters=["Skyrim.esm"])
    assert exc_info.value.code == "invalid_plugin_extension"

    with pytest.raises(EditingError) as exc_info:
        editing.create_plugin(
            "MyMod.esp", kind="esm", output_path="Other.esm"
        )
    assert exc_info.value.code == "invalid_plugin_kind"

    subfolder = workspace / "sub"
    subfolder.mkdir()
    in_folder = editing.create_plugin(
        "InFolder", kind="esm", masters=["Skyrim.esm"], output_path=str(subfolder), apply=True
    )
    assert in_folder["status"] == "applied"
    assert (subfolder / "InFolder.esm").is_file()

    explicit = tmp_path / "elsewhere" / "Explicit.esl"
    outside = editing.create_plugin(
        "Explicit.esl",
        masters=["Skyrim.esm"],
        output_path=str(explicit),
        localized=True,
        apply=True,
    )
    assert outside["status"] == "applied"
    assert explicit.is_file()
    assert _reopen(explicit)["light"] is True


def test_create_refuses_overwrite_then_backs_up_when_overwrite_is_true(
    home: Path, workspace: Path
) -> None:
    first = editing.create_plugin(
        "Overwrite.esp", description="First", masters=["Skyrim.esm"], apply=True
    )
    assert first["status"] == "applied"
    target = workspace / "Overwrite.esp"
    original = target.read_bytes()

    with pytest.raises(EditingError) as exc_info:
        editing.create_plugin(
            "Overwrite.esp", description="Second", masters=["Skyrim.esm"]
        )
    assert exc_info.value.code == "target_exists"
    assert exc_info.value.details["targetPath"] == str(target)
    assert target.read_bytes() == original

    second = editing.create_plugin(
        "Overwrite.esp",
        description="Second",
        masters=["Skyrim.esm"],
        overwrite=True,
        apply=True,
    )
    assert second["status"] == "applied"
    assert second["backupId"]
    assert target.read_bytes() != original
    assert _reopen(target)["description"] == "Second"
    backup = second["backup"]
    assert backup["kind"] == "pre-apply"
    assert Path(backup["backupPath"]).is_file()
    assert Path(backup["backupPath"]).read_bytes() == original
    assert Path(backup["backupPath"]).resolve().is_relative_to(home.resolve())


def test_install_copies_plugin_and_strings_to_data_and_records_history(
    home: Path, workspace: Path, tmp_path: Path
) -> None:
    created = editing.create_plugin(
        "InstallMe.esp",
        description="Install test",
        masters=["Skyrim.esm"],
        apply=True,
    )
    assert created["status"] == "applied"
    plugin_path = workspace / "InstallMe.esp"

    strings = workspace / "Strings"
    strings.mkdir()
    (strings / "InstallMe_ENGLISH.STRINGS").write_bytes(b"strings-data")
    (strings / "InstallMe_ENGLISH.DLSTRINGS").write_bytes(b"dlstrings-data")
    (strings / "Ignored.txt").write_text("not a table", encoding="utf-8")

    data = tmp_path / "Skyrim" / "Data"
    data.mkdir(parents=True)
    (data / "Skyrim.esm").write_bytes(
        editing.build_plugin_bytes(kind="esm", masters=[], description="Synthetic master")
    )

    result = editing.install_plugin(
        "InstallMe.esp",
        data_dir=data,
    )

    assert result["ok"] is True
    assert result["installed"] is True
    assert result["plugin"] == "InstallMe.esp"
    assert Path(result["sourcePath"]).resolve() == plugin_path.resolve()
    assert Path(result["targetPath"]).resolve() == (data / "InstallMe.esp").resolve()
    assert result["kind"] == "esp"
    assert result["masters"] == ["Skyrim.esm"]
    assert result["description"] == "Install test"
    assert result["localized"] is False
    assert result["backupId"] is None
    assert result["backup"] is None
    assert (data / "InstallMe.esp").read_bytes() == plugin_path.read_bytes()
    assert _reopen(data / "InstallMe.esp")["description"] == "Install test"
    assert (data / "Strings" / "InstallMe_ENGLISH.STRINGS").read_bytes() == b"strings-data"
    assert (data / "Strings" / "InstallMe_ENGLISH.DLSTRINGS").read_bytes() == b"dlstrings-data"
    assert not (data / "Strings" / "Ignored.txt").exists()
    assert result["strings"]["copied"] == [
        "Strings/InstallMe_ENGLISH.DLSTRINGS",
        "Strings/InstallMe_ENGLISH.STRINGS",
    ]

    history = editing.edit_history()
    events = [event["event"] for event in history["events"]]
    assert "plugin_installed" in events


def test_install_refuses_non_plugin_official_master_and_invalid_plugin(
    workspace: Path, tmp_path: Path
) -> None:
    data = tmp_path / "Data"
    data.mkdir()
    (data / "Skyrim.esm").write_bytes(
        editing.build_plugin_bytes(kind="esm", masters=[], description="Synthetic master")
    )

    (workspace / "readme.txt").write_text("not a plugin", encoding="utf-8")
    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin("readme.txt", data_dir=data)
    assert exc_info.value.code == "invalid_plugin_extension"

    (workspace / "Skyrim.esm").write_bytes(
        editing.build_plugin_bytes(kind="esm", masters=[], description="Local master")
    )
    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin("Skyrim.esm", data_dir=data)
    assert exc_info.value.code == "official_master"

    (workspace / "Broken.esp").write_bytes(b"not a plugin")
    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin("Broken.esp", data_dir=data)
    assert exc_info.value.code in ("validation_failed", "invalid_plugin")

    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin("Missing.esp", data_dir=data)
    assert exc_info.value.code == "plugin_not_found"

    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin("readme.txt", data_dir=tmp_path / "NoData")
    assert exc_info.value.code == "invalid_plugin_extension"


def test_install_requires_configured_data_folder(
    home: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    editing.create_plugin("NoConfig.esp", masters=["Skyrim.esm"], apply=True)
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin("NoConfig.esp")
    assert exc_info.value.code == "not_configured"

    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin("NoConfig.esp", data_dir=workspace / "MissingData")
    assert exc_info.value.code == "data_dir_not_found"


def test_install_refuses_existing_then_backs_up_and_checks_stale(
    home: Path, workspace: Path, tmp_path: Path
) -> None:
    editing.create_plugin(
        "Replace.esp", description="Version one", masters=["Skyrim.esm"], apply=True
    )
    data = tmp_path / "Data"
    data.mkdir()
    (data / "Skyrim.esm").write_bytes(
        editing.build_plugin_bytes(kind="esm", masters=[], description="Synthetic master")
    )
    first = editing.install_plugin("Replace.esp", data_dir=data)
    assert first["backupId"] is None
    original = (data / "Replace.esp").read_bytes()
    original_sha = first["targetStamp"]["sha256"]

    editing.create_plugin(
        "Replace.esp",
        description="Version two",
        masters=["Skyrim.esm"],
        overwrite=True,
        apply=True,
    )
    assert (workspace / "Replace.esp").read_bytes() != original

    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin("Replace.esp", data_dir=data, overwrite=False)
    assert exc_info.value.code == "target_exists"
    assert (data / "Replace.esp").read_bytes() == original

    with pytest.raises(StaleFileError) as exc_info:
        editing.install_plugin(
            "Replace.esp",
            data_dir=data,
            expected_target_sha256="0" * 64,
        )
    assert exc_info.value.code == "stale_file"
    assert (data / "Replace.esp").read_bytes() == original

    second = editing.install_plugin(
        "Replace.esp",
        data_dir=data,
        expected_target_sha256=original_sha,
    )
    assert second["overwroteExisting"] is True
    assert second["backupId"]
    assert _reopen(data / "Replace.esp")["description"] == "Version two"
    backup = second["backup"]
    assert backup["kind"] == "install"
    assert Path(backup["backupPath"]).read_bytes() == original
    assert Path(backup["backupPath"]).resolve().is_relative_to(home.resolve())

    # String table overwrite conflicts are refused unless overwrite=True and are backed up.
    strings = workspace / "Strings"
    strings.mkdir()
    (strings / "Replace_ENGLISH.STRINGS").write_bytes(b"new table")
    data_strings = data / "Strings"
    data_strings.mkdir()
    (data_strings / "Replace_ENGLISH.STRINGS").write_bytes(b"old table")
    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin("Replace.esp", data_dir=data, overwrite=False)
    assert exc_info.value.code == "target_exists"
    assert (data_strings / "Replace_ENGLISH.STRINGS").read_bytes() == b"old table"

    third = editing.install_plugin("Replace.esp", data_dir=data)
    assert (data_strings / "Replace_ENGLISH.STRINGS").read_bytes() == b"new table"
    assert third["strings"]["backupIds"]
    string_backup = editing.load_backup(third["strings"]["backupIds"][0])
    assert Path(string_backup["backupPath"]).read_bytes() == b"old table"


def test_install_refreshes_engine_index(
    home: Path, workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    data = tmp_path / "Skyrim Special Edition" / "Data"
    data.mkdir(parents=True)
    (data / "Skyrim.esm").write_bytes(
        editing.build_plugin_bytes(kind="esm", masters=[], description="Synthetic master")
    )
    engine = Engine()
    try:
        configured = engine.configure(data_dir=str(data), wait_seconds=15)
        assert configured["ok"] is True
        assert configured["index"]["plugins"] == 1

        editing.create_plugin(
            "Reindexed.esp",
            description="Install and reindex",
            masters=["Skyrim.esm"],
            apply=True,
        )
        result = editing.install_plugin(
            "Reindexed.esp",
            data_dir=engine.cfg.data_dir,
            refresh_callback=lambda target: engine.refresh_index(wait_seconds=10.0),
        )

        assert result["indexRefresh"]["refreshed"] is True
        assert result["indexRefresh"]["running"] is False
        assert result["indexRefresh"]["errors"] == []
        status = engine.status()
        assert status["index"]["plugins"] == 2
        names = {entry.name for entry in engine._current_order()[0]}
        assert "reindexed.esp" in names
        order = engine.load_order()
        assert any(item["plugin"] == "Reindexed.esp" for item in order["plugins"])
    finally:
        engine.shutdown()


def test_plugin_tool_module_registers_and_calls_create_and_install(
    home: Path, workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import plugin_create

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_plugin_create" in tools
    assert "skyrim_plugin_install" in tools

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, object] = {}

        def tool(self, annotations=None):
            def decorate(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    fake = FakeMCP()
    plugin_create.register(
        fake,
        lambda ctx, fn: fn(SimpleNamespace()),
        object(),
        object(),
    )

    created = fake.tools["skyrim_plugin_create"](
        None,
        "ToolMod",
        kind="esl",
        masters=["Skyrim.esm"],
        description="Tool created",
        localized=True,
        apply=True,
    )
    assert created["ok"] is True
    assert created["status"] == "applied"
    assert created["kind"] == "esl"
    assert created["flags"] == {"esm": False, "light": True, "localized": True}
    assert (workspace / "ToolMod.esl").is_file()

    refused = fake.tools["skyrim_plugin_create"](None, "ToolMod.esl")
    assert refused["ok"] is False
    assert refused["errorType"] == "target_exists"

    data = tmp_path / "Data"
    data.mkdir()
    (data / "Skyrim.esm").write_bytes(
        editing.build_plugin_bytes(kind="esm", masters=[], description="Synthetic master")
    )
    refresh_calls: list[int] = []

    def fake_refresh(*, wait_seconds: float = 10.0) -> dict:
        refresh_calls.append(1)
        return {"refreshed": True, "started": True, "running": False, "waitSeconds": wait_seconds}

    installing_engine = SimpleNamespace(
        cfg=SimpleNamespace(data_dir=str(data)),
        refresh_index=fake_refresh,
    )
    engine_fake = FakeMCP()
    plugin_create.register(
        engine_fake,
        lambda ctx, fn: fn(installing_engine),
        object(),
        object(),
    )
    installed = engine_fake.tools["skyrim_plugin_install"](None, "ToolMod.esl")
    assert installed["ok"] is True
    assert Path(installed["targetPath"]).resolve() == (data / "ToolMod.esl").resolve()
    assert installed["backupId"] is None
    assert installed["indexRefresh"]["refreshed"] is True
    assert refresh_calls

    missing = engine_fake.tools["skyrim_plugin_install"](None, "missing.esp")
    assert missing["ok"] is False
    assert missing["errorType"] == "plugin_not_found"
