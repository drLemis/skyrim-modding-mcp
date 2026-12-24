"""Tests for enabling and disabling installed plugins in list files."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import (
    EditingError,
    StaleFileError,
)
from skyrim_modding_mcp.engine import Engine


def _bytes_for(name: str, masters: list[str] | None = None, kind: str = "esp") -> bytes:
    return editing.build_plugin_bytes(
        kind=kind,
        masters=list(masters or []),
        name=name,
    )


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    return path


@pytest.fixture
def lists(home: Path, tmp_path: Path) -> SimpleNamespace:
    data = tmp_path / "Data"
    data.mkdir()
    (data / "Skyrim.esm").write_bytes(_bytes_for("Skyrim.esm", [], kind="esm"))
    (data / "ModA.esp").write_bytes(_bytes_for("ModA.esp", ["Skyrim.esm"]))
    (data / "ModB.esp").write_bytes(_bytes_for("ModB.esp", ["Skyrim.esm"]))
    (data / "NewMod.esp").write_bytes(_bytes_for("NewMod.esp", ["Skyrim.esm"]))
    folder = tmp_path / "lists"
    folder.mkdir()
    plugins = folder / "plugins.txt"
    loadorder = folder / "loadorder.txt"
    plugins.write_bytes(b"# Plugin list\r\n*ModA.esp\r\n*ModB.esp\r\n")
    loadorder.write_bytes(b"# Load order\r\nSkyrim.esm\r\nModA.esp\r\nModB.esp\r\n")
    return SimpleNamespace(
        tmp=tmp_path,
        home=home,
        data=data,
        folder=folder,
        plugins=plugins,
        loadorder=loadorder,
    )


def _enable(lists: SimpleNamespace, plugin: str, **kwargs):
    return editing.enable_plugin(
        plugin,
        data_dir=lists.data,
        plugins_txt=lists.plugins,
        loadorder_txt=lists.loadorder,
        **kwargs,
    )


def _disable(lists: SimpleNamespace, plugin: str, **kwargs):
    return editing.disable_plugin(
        plugin,
        data_dir=lists.data,
        plugins_txt=lists.plugins,
        loadorder_txt=lists.loadorder,
        **kwargs,
    )


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8-sig").splitlines()


def _entry(lines: list[str], plugin: str) -> list[str]:
    return [line for line in lines if line.strip().lstrip("*").lower() == plugin.lower()]


def _order_lines(path: Path) -> list[str]:
    return [
        line.strip().lstrip("*").strip()
        for line in _lines(path)
        if line.strip() and not line.strip().startswith("#")
    ]


def test_enable_preview_writes_nothing_and_returns_plan_preview(lists: SimpleNamespace) -> None:
    plugins_before = lists.plugins.read_bytes()
    loadorder_before = lists.loadorder.read_bytes()
    plugin_before = (lists.data / "NewMod.esp").read_bytes()

    result = _enable(lists, "newmod.esp")

    assert result["ok"] is True
    assert result["status"] == "pending"
    assert result["applied"] is False
    assert result["planId"].startswith("plan-")
    assert result["plugin"] == "NewMod.esp"
    assert result["changed"] is True
    assert result["affectedRoles"] == ["plugins.txt", "loadorder.txt"]
    assert len(result["affectedFiles"]) == 2
    assert result["backupExpected"] is True
    assert len(result["backupsExpected"]) == 2
    assert result["backups"] == []
    assert result["backupIds"] == []
    assert result["backupId"] is None
    assert result["warnings"] == []
    assert result["validation"]["ok"] is True
    files = {item["role"]: item for item in result["files"]}
    assert set(files) == {"plugins.txt", "loadorder.txt"}
    assert files["plugins.txt"]["changed"] is True
    assert files["plugins.txt"]["before"] == lists.plugins.read_bytes().decode("utf-8")
    assert "*NewMod.esp" in files["plugins.txt"]["after"]
    assert "+*NewMod.esp" in files["plugins.txt"]["diff"]
    assert files["loadorder.txt"]["after"].splitlines()[-1] == "NewMod.esp"
    assert files["plugins.txt"]["backupExpected"] is True
    assert result["ordering"]["finalSequence"][-1] == "NewMod.esp"
    assert result["masters"] == ["Skyrim.esm"]

    assert lists.plugins.read_bytes() == plugins_before
    assert lists.loadorder.read_bytes() == loadorder_before
    assert (lists.data / "NewMod.esp").read_bytes() == plugin_before
    assert editing.list_backups() == []
    assert (lists.home / "plans" / result["planId"] / "plan.json").is_file()


def test_enable_apply_updates_both_lists_backs_up_and_refreshes(lists: SimpleNamespace) -> None:
    plugins_before = lists.plugins.read_bytes()
    loadorder_before = lists.loadorder.read_bytes()
    refresh_calls: list[int] = []

    def refresh() -> dict:
        refresh_calls.append(1)
        return {"refreshed": True, "running": False, "errors": []}

    result = _enable(lists, "NewMod.esp", apply=True, refresh_callback=refresh)

    assert result["ok"] is True
    assert result["status"] == "applied"
    assert result["applied"] is True
    assert result["appliedAt"]
    assert result["indexRefresh"] == {
        "refreshed": True,
        "running": False,
        "errors": [],
    }
    assert refresh_calls == [1]
    plugin_lines = _lines(lists.plugins)
    load_lines = _lines(lists.loadorder)
    assert "*NewMod.esp" in plugin_lines
    assert plugin_lines[-1] == "*NewMod.esp"
    assert load_lines[-1] == "NewMod.esp"
    assert load_lines.index("Skyrim.esm") < load_lines.index("NewMod.esp")

    assert len(result["backups"]) == 2
    assert len(result["backupIds"]) == 2
    assert result["backupId"] == result["backupIds"][0]
    by_path = {item["targetPath"]: item for item in result["backups"]}
    assert by_path[str(lists.plugins)]["kind"] == "plugin-list"
    assert Path(by_path[str(lists.plugins)]["backupPath"]).read_bytes() == plugins_before
    assert Path(by_path[str(lists.loadorder)]["backupPath"]).read_bytes() == loadorder_before
    assert by_path[str(lists.plugins)]["appliedStamp"] is not None
    assert set(result["appliedStamps"]) == {"plugins.txt", "loadorder.txt"}
    assert editing.load_plan(result["planId"])["status"] == "applied"

    events = [item["event"] for item in editing.edit_history()["events"]]
    assert "plugin_enabled" in events

    again = _enable(lists, "NewMod.esp", apply=True)
    assert again["status"] == "unchanged"
    assert again["changed"] is False
    assert again["planId"] is None
    assert again["applied"] is False
    assert again["backups"] == []
    assert len(editing.list_backups()) == 2


def test_enable_disable_round_trip_keeps_plugin_file(lists: SimpleNamespace) -> None:
    plugin_file = lists.data / "NewMod.esp"
    original_plugin = plugin_file.read_bytes()

    enabled = _enable(lists, "NewMod.esp", apply=True)
    assert enabled["status"] == "applied"
    assert plugin_file.read_bytes() == original_plugin

    disabled = _disable(lists, "NewMod.esp", apply=True)
    assert disabled["ok"] is True
    assert disabled["status"] == "applied"
    assert disabled["applied"] is True
    assert disabled["action"] == "disable"
    assert plugin_file.is_file()
    assert plugin_file.read_bytes() == original_plugin

    plugin_entries = _entry(_lines(lists.plugins), "NewMod.esp")
    assert plugin_entries == ["NewMod.esp"]
    assert _entry(_lines(lists.loadorder), "NewMod.esp") == []
    assert len(disabled["backups"]) == 2
    backup_count = len(editing.list_backups())

    again = _disable(lists, "NewMod.esp", apply=True)
    assert again["status"] == "unchanged"
    assert again["changed"] is False
    assert again["message"].lower().find("already disabled") >= 0
    assert again["planId"] is None
    assert len(editing.list_backups()) == backup_count
    assert plugin_file.is_file()


def test_enable_ordering_end_after_before_and_master_guard(lists: SimpleNamespace) -> None:
    after = _enable(lists, "NewMod.esp", after="ModA.esp", apply=True)
    assert after["status"] == "applied"
    order = _order_lines(lists.loadorder)
    assert order[order.index("ModA.esp") + 1] == "NewMod.esp"
    assert order.index("NewMod.esp") < order.index("ModB.esp")
    assert after["ordering"]["anchor"] == "ModA.esp"
    assert after["ordering"]["loadOrderPlacement"] == "after"

    # Fresh lists for before ordering.
    lists.plugins.write_bytes(b"*ModA.esp\n*ModB.esp\n")
    lists.loadorder.write_bytes(b"Skyrim.esm\nModA.esp\nModB.esp\n")
    before = _enable(lists, "NewMod.esp", before="ModB.esp", apply=True)
    assert before["status"] == "applied"
    order = _order_lines(lists.loadorder)
    assert order == ["Skyrim.esm", "ModA.esp", "NewMod.esp", "ModB.esp"]

    # Default appends at the end so the plugin wins overrides.
    lists.plugins.write_bytes(b"*ModA.esp\n*ModB.esp\n")
    lists.loadorder.write_bytes(b"Skyrim.esm\nModA.esp\nModB.esp\n")
    appended = _enable(lists, "NewMod.esp", apply=True)
    assert appended["status"] == "applied"
    assert _order_lines(lists.loadorder) == [
        "Skyrim.esm",
        "ModA.esp",
        "ModB.esp",
        "NewMod.esp",
    ]


def test_enable_adjusts_placement_when_anchor_is_required_master(lists: SimpleNamespace) -> None:
    (lists.data / "MasterMod.esp").write_bytes(
        _bytes_for("MasterMod.esp", ["Skyrim.esm", "ModA.esp"])
    )

    result = _enable(lists, "MasterMod.esp", before="ModA.esp", apply=True)

    assert result["status"] == "applied"
    assert result["ordering"]["adjustedForMasters"] is True
    order = _order_lines(lists.loadorder)
    assert order == ["Skyrim.esm", "ModA.esp", "MasterMod.esp", "ModB.esp"]
    assert order.index("ModA.esp") < order.index("MasterMod.esp")


def test_enable_inserts_missing_required_master_in_loadorder(lists: SimpleNamespace) -> None:
    (lists.data / "MasterNew.esp").write_bytes(_bytes_for("MasterNew.esp", ["Skyrim.esm"]))
    (lists.data / "Child.esp").write_bytes(
        _bytes_for("Child.esp", ["Skyrim.esm", "MasterNew.esp"])
    )

    result = _enable(lists, "Child.esp", before="ModA.esp", apply=True)

    assert result["status"] == "applied"
    assert result["ordering"]["mastersAddedToLoadOrder"] == ["MasterNew.esp"]
    order = _order_lines(lists.loadorder)
    assert order.index("MasterNew.esp") < order.index("Child.esp")
    assert order.index("Skyrim.esm") < order.index("Child.esp")


def test_enable_missing_loadorder_updates_plugins_only(lists: SimpleNamespace) -> None:
    lists.loadorder.unlink()

    preview = _enable(lists, "NewMod.esp")
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["loadorderMissing"] is True
    assert preview["loadorderTxt"] is None
    assert preview["affectedRoles"] == ["plugins.txt"]
    assert any("loadorder.txt was not found" in note for note in preview["notes"])

    applied = _enable(lists, "NewMod.esp", apply=True)
    assert applied["status"] == "applied"
    assert applied["loadorderMissing"] is True
    assert "*NewMod.esp" in _lines(lists.plugins)
    assert not lists.loadorder.exists()
    assert [item["targetPath"] for item in applied["backups"]] == [str(lists.plugins)]

    disabled = _disable(lists, "NewMod.esp", apply=True)
    assert disabled["status"] == "applied"
    assert disabled["loadorderMissing"] is True
    assert _entry(_lines(lists.plugins), "NewMod.esp") == ["NewMod.esp"]
    assert not lists.loadorder.exists()


def test_enable_preserves_comments_blank_lines_bom_and_crlf(lists: SimpleNamespace) -> None:
    plugins_text = (
        "# keep this comment\r\n"
        "\r\n"
        "*ModA.esp\r\n"
        "# middle comment\r\n"
        "*ModB.esp\r\n"
    )
    loadorder_text = (
        "# load order comment\r\n"
        "\r\n"
        "Skyrim.esm\r\n"
        "ModA.esp\r\n"
        "# tail comment\r\n"
        "ModB.esp\r\n"
    )
    lists.plugins.write_bytes(b"\xef\xbb\xbf" + plugins_text.encode("utf-8"))
    lists.loadorder.write_bytes(b"\xef\xbb\xbf" + loadorder_text.encode("utf-8"))

    result = _enable(lists, "NewMod.esp", apply=True)

    assert result["status"] == "applied"
    plugins_bytes = lists.plugins.read_bytes()
    loadorder_bytes = lists.loadorder.read_bytes()
    assert plugins_bytes.startswith(b"\xef\xbb\xbf")
    assert loadorder_bytes.startswith(b"\xef\xbb\xbf")
    for payload in (plugins_bytes, loadorder_bytes):
        assert b"\r\n" in payload
        assert b"\n" not in payload.replace(b"\r\n", b"")
    plugins_out = plugins_bytes[3:].decode("utf-8")
    loadorder_out = loadorder_bytes[3:].decode("utf-8")
    assert "# keep this comment" in plugins_out
    assert "\r\n\r\n" in plugins_out
    assert "# middle comment" in plugins_out
    assert "# load order comment" in loadorder_out
    assert "# tail comment" in loadorder_out
    assert "*NewMod.esp" in plugins_out
    assert "NewMod.esp" in loadorder_out
    assert result["files"][0]["bom"] is True
    assert result["files"][0]["lineEnding"] == "CRLF"

    preview = _disable(lists, "NewMod.esp")
    assert preview["files"][0]["encoding"] == "utf-8"
    disable = _disable(lists, "NewMod.esp", apply=True)
    assert disable["status"] == "applied"
    disabled_out = lists.plugins.read_bytes()[3:].decode("utf-8")
    assert "# keep this comment" in disabled_out
    assert "# middle comment" in disabled_out
    assert "NewMod.esp" in disabled_out
    assert "*NewMod.esp" not in disabled_out


def test_enable_preserves_cp1252_encoding(lists: SimpleNamespace) -> None:
    source = "# caf\xe9 comment\n*ModA.esp\n*ModB.esp\n".encode("cp1252")
    lists.plugins.write_bytes(source)

    result = _enable(lists, "NewMod.esp", apply=True)

    assert result["status"] == "applied"
    assert result["files"][0]["encoding"] == "cp1252"
    assert result["files"][0]["bom"] is False
    data = lists.plugins.read_bytes()
    assert b"# caf\xe9 comment\n" in data
    assert b"*NewMod.esp\n" in data
    assert data.decode("cp1252").splitlines()[-1] == "*NewMod.esp"


def test_enable_and_disable_collapse_duplicate_entries(lists: SimpleNamespace) -> None:
    lists.plugins.write_bytes(
        b"# comment\n"
        b"*NewMod.esp\n"
        b"ModB.esp\n"
        b"NewMod.esp\n"
        b"*ModA.esp\n"
        b"*NewMod.esp\n"
    )
    lists.loadorder.write_bytes(
        b"Skyrim.esm\n"
        b"NewMod.esp\n"
        b"NewMod.esp\n"
        b"ModA.esp\n"
        b"ModB.esp\n"
    )

    enabled = _enable(lists, "NewMod.esp", apply=True)
    assert enabled["status"] == "applied"
    assert _entry(_lines(lists.plugins), "NewMod.esp") == ["*NewMod.esp"]
    assert _entry(_lines(lists.loadorder), "NewMod.esp") == ["NewMod.esp"]
    assert "# comment" in _lines(lists.plugins)
    assert "ModB.esp" in _lines(lists.plugins)
    assert "*ModA.esp" in _lines(lists.plugins)

    lists.plugins.write_bytes(
        b"# comment\n*NewMod.esp\nNewMod.esp\n*ModA.esp\n*NewMod.esp\n"
    )
    lists.loadorder.write_bytes(
        b"Skyrim.esm\nNewMod.esp\nModA.esp\nNewMod.esp\n"
    )
    disabled = _disable(lists, "NewMod.esp", apply=True)
    assert disabled["status"] == "applied"
    assert _entry(_lines(lists.plugins), "NewMod.esp") == ["NewMod.esp"]
    assert _entry(_lines(lists.loadorder), "NewMod.esp") == []
    assert "# comment" in _lines(lists.plugins)


def test_manager_generated_warning_requires_explicit_confirmation(
    lists: SimpleNamespace,
) -> None:
    lists.plugins.write_bytes(
        b"# This file is automatically generated by Vortex\n"
        b"*ModA.esp\n*ModB.esp\n"
    )
    plugins_before = lists.plugins.read_bytes()
    loadorder_before = lists.loadorder.read_bytes()

    preview = _enable(lists, "NewMod.esp")
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["managed"] is True
    assert preview["requiresConfirmation"] is True
    assert preview["allowManagedFlag"] == "allow_managed"
    assert preview["managerFiles"][0]["role"] == "plugins.txt"
    assert "Vortex" in preview["managerFiles"][0]["markers"]
    assert any("Vortex" in warning for warning in preview["warnings"])
    assert preview["validation"]["summary"]["warnings"] >= 1
    assert lists.plugins.read_bytes() == plugins_before
    assert lists.loadorder.read_bytes() == loadorder_before
    assert editing.list_backups() == []

    with pytest.raises(EditingError) as exc_info:
        _enable(lists, "NewMod.esp", apply=True)
    assert exc_info.value.code == "managed_list_file"
    assert exc_info.value.details["requiresConfirmation"] is True
    assert exc_info.value.details["allowManagedFlag"] == "allow_managed"
    assert lists.plugins.read_bytes() == plugins_before
    assert lists.loadorder.read_bytes() == loadorder_before
    assert editing.list_backups() == []

    with pytest.raises(EditingError) as exc_info:
        editing.apply_plugin_list_plan(preview["planId"])
    assert exc_info.value.code == "managed_list_file"
    assert lists.plugins.read_bytes() == plugins_before

    applied = editing.apply_plugin_list_plan(preview["planId"], allow_managed=True)
    assert applied["status"] == "applied"
    assert lists.plugins.read_bytes().startswith(
        b"# This file is automatically generated by Vortex"
    )
    assert "*NewMod.esp" in _lines(lists.plugins)
    assert len(applied["backups"]) == 2

    lists.plugins.write_bytes(b"*ModA.esp\n*ModB.esp\n")
    lists.loadorder.write_bytes(
        b"# Managed by Mod Organizer\nSkyrim.esm\nModA.esp\nModB.esp\n"
    )
    one_shot = _enable(lists, "NewMod.esp", apply=True, allow_managed=True)
    assert one_shot["status"] == "applied"
    assert one_shot["managed"] is True
    assert one_shot["requiresConfirmation"] is True
    assert any("Mod Organizer" in marker for item in one_shot["managerFiles"] for marker in item["markers"])


def test_apply_refuses_stale_list_files_without_changes(lists: SimpleNamespace) -> None:
    preview = _enable(lists, "NewMod.esp")
    plan_id = preview["planId"]
    original_loadorder = lists.loadorder.read_bytes()
    lists.plugins.write_bytes(lists.plugins.read_bytes() + b"# external edit\n")
    external_plugins = lists.plugins.read_bytes()

    with pytest.raises(StaleFileError) as exc_info:
        editing.apply_plugin_list_plan(plan_id)

    assert exc_info.value.code == "stale_file"
    assert exc_info.value.details["planId"] == plan_id
    assert exc_info.value.details["staleFiles"][0]["role"] == "plugins.txt"
    assert lists.plugins.read_bytes() == external_plugins
    assert lists.loadorder.read_bytes() == original_loadorder
    assert editing.list_backups() == []
    assert editing.load_plan(plan_id)["status"] == "pending"

    # Stale loadorder.txt is detected too, before any write.
    lists.plugins.write_bytes(b"*ModA.esp\n*ModB.esp\n")
    preview2 = _enable(lists, "NewMod.esp")
    lists.loadorder.write_bytes(lists.loadorder.read_bytes() + b"# edit\n")
    external_loadorder = lists.loadorder.read_bytes()
    with pytest.raises(StaleFileError) as exc_info:
        editing.apply_plugin_list_plan(preview2["planId"])
    assert exc_info.value.details["staleFiles"][0]["role"] == "loadorder.txt"
    assert lists.plugins.read_bytes() == b"*ModA.esp\n*ModB.esp\n"
    assert lists.loadorder.read_bytes() == external_loadorder
    assert editing.list_backups() == []

    with pytest.raises(StaleFileError) as exc_info:
        _enable(lists, "NewMod.esp", expected_plugins_sha256="0" * 64)
    assert exc_info.value.code == "stale_file"
    with pytest.raises(StaleFileError):
        _disable(lists, "ModA.esp", expected_loadorder_sha256="0" * 64)


def test_unknown_plugins_invalid_names_and_anchors_are_rejected(lists: SimpleNamespace) -> None:
    with pytest.raises(EditingError) as exc_info:
        _enable(lists, "Missing.esp")
    assert exc_info.value.code == "plugin_not_found"
    assert exc_info.value.details["suggestions"]

    with pytest.raises(EditingError) as exc_info:
        _disable(lists, "Missing.esp")
    assert exc_info.value.code == "plugin_not_found"

    for bad_name in ("../NewMod.esp", "sub/NewMod.esp", "NewMod.txt", ""):
        with pytest.raises(EditingError):
            _enable(lists, bad_name)

    with pytest.raises(EditingError) as exc_info:
        _enable(lists, "NewMod.esp", after="NoSuch.esp")
    assert exc_info.value.code == "anchor_not_found"

    with pytest.raises(EditingError) as exc_info:
        _enable(lists, "NewMod.esp", after="ModA.esp", before="ModB.esp")
    assert exc_info.value.code == "invalid_order_arguments"

    with pytest.raises(EditingError) as exc_info:
        _enable(lists, "NewMod.esp", after="NewMod.esp")
    assert exc_info.value.code == "invalid_order_arguments"

    assert _lines(lists.plugins) == ["# Plugin list", "*ModA.esp", "*ModB.esp"]
    assert editing.list_backups() == []


def test_missing_and_disabled_masters_fail_before_writing(lists: SimpleNamespace) -> None:
    (lists.data / "NeedsGhost.esp").write_bytes(
        _bytes_for("NeedsGhost.esp", ["Skyrim.esm", "Ghost.esm"])
    )
    with pytest.raises(EditingError) as exc_info:
        _enable(lists, "NeedsGhost.esp")
    assert exc_info.value.code == "missing_master"
    assert exc_info.value.details["missingMasters"] == ["Ghost.esm"]

    (lists.data / "MasterX.esp").write_bytes(_bytes_for("MasterX.esp", ["Skyrim.esm"]))
    (lists.data / "ChildOfX.esp").write_bytes(
        _bytes_for("ChildOfX.esp", ["Skyrim.esm", "MasterX.esp"])
    )
    lists.loadorder.unlink()
    lists.plugins.write_bytes(b"*ModA.esp\n*ModB.esp\n")
    with pytest.raises(EditingError) as exc_info:
        _enable(lists, "ChildOfX.esp")
    assert exc_info.value.code == "master_not_enabled"
    assert exc_info.value.details["master"] == "MasterX.esp"
    assert _lines(lists.plugins) == ["*ModA.esp", "*ModB.esp"]
    assert not lists.loadorder.exists()
    assert editing.list_backups() == []


def test_plugin_list_tool_registration_calls_preview_apply_and_disable(
    lists: SimpleNamespace,
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import plugin_lists

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    for name in (
        "skyrim_plugin_enable",
        "skyrim_plugin_disable",
        "skyrim_plugin_install",
        "skyrim_plugin_create",
    ):
        assert name in tools

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, object] = {}

        def tool(self, annotations=None):
            def decorate(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    refresh_calls: list[int] = []

    def fake_refresh(*, wait_seconds: float = 10.0) -> dict:
        refresh_calls.append(1)
        return {
            "refreshed": True,
            "started": True,
            "running": False,
            "waitSeconds": wait_seconds,
        }

    cfg = config_mod.Config(
        data_dir=str(lists.data),
        plugins_txt=str(lists.plugins),
        loadorder_txt=str(lists.loadorder),
    )
    engine = SimpleNamespace(cfg=cfg, refresh_index=fake_refresh)
    fake = FakeMCP()
    plugin_lists.register(
        fake,
        lambda ctx, fn: fn(engine),
        object(),
        object(),
    )

    preview = fake.tools["skyrim_plugin_enable"](None, "NewMod.esp")
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["planId"]
    assert refresh_calls == []
    assert _entry(_lines(lists.plugins), "NewMod.esp") == []

    applied = fake.tools["skyrim_plugin_enable"](
        None, "NewMod.esp", after="ModA.esp", apply=True
    )
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert applied["indexRefresh"]["refreshed"] is True
    assert refresh_calls == [1]
    assert "*NewMod.esp" in _lines(lists.plugins)
    order = _order_lines(lists.loadorder)
    assert order[order.index("ModA.esp") + 1] == "NewMod.esp"

    plan_preview = fake.tools["skyrim_plugin_disable"](None, "NewMod.esp")
    assert plan_preview["status"] == "pending"
    # Apply the stored disable plan by plan id through the tool.
    planned_apply = fake.tools["skyrim_plugin_disable"](
        None, plan_id=plan_preview["planId"]
    )
    assert planned_apply["ok"] is True
    assert planned_apply["status"] == "applied"
    assert _entry(_lines(lists.plugins), "NewMod.esp") == ["NewMod.esp"]
    assert _entry(_lines(lists.loadorder), "NewMod.esp") == []
    assert len(refresh_calls) == 2

    missing = fake.tools["skyrim_plugin_enable"](None, "Missing.esp")
    assert missing["ok"] is False
    assert missing["errorType"] == "plugin_not_found"

    no_plugin = fake.tools["skyrim_plugin_disable"](None)
    assert no_plugin["ok"] is False
    assert no_plugin["errorType"] == "invalid_plugin"

    stale_missing = fake.tools["skyrim_plugin_enable"](
        None, plan_id="plan-missing"
    )
    assert stale_missing["ok"] is False
    assert stale_missing["errorType"] == "plan_not_found"

    # Managed list warning turns into a structured tool error without allow_managed.
    lists.plugins.write_bytes(
        b"# Automatically generated by Vortex\n*ModA.esp\n*ModB.esp\n"
    )
    managed = fake.tools["skyrim_plugin_disable"](None, "ModA.esp", apply=True)
    assert managed["ok"] is False
    assert managed["errorType"] == "managed_list_file"
    assert managed["requiresConfirmation"] is True


def test_enable_and_disable_refresh_engine_load_order_and_index(
    lists: SimpleNamespace,
) -> None:
    plugin_lists_module = __import__(
        "skyrim_modding_mcp.tool_modules.plugin_lists", fromlist=["register"]
    )

    engine = Engine()
    try:
        configured = engine.configure(
            data_dir=str(lists.data),
            plugins_txt=str(lists.plugins),
            loadorder_txt=str(lists.loadorder),
            wait_seconds=15,
        )
        assert configured["ok"] is True
        assert configured["index"]["plugins"] == 3

        class FakeMCP:
            def __init__(self) -> None:
                self.tools: dict[str, object] = {}

            def tool(self, annotations=None):
                def decorate(fn):
                    self.tools[fn.__name__] = fn
                    return fn

                return decorate

        fake = FakeMCP()
        plugin_lists_module.register(
            fake,
            lambda ctx, fn: fn(engine),
            object(),
            object(),
        )

        enabled = fake.tools["skyrim_plugin_enable"](
            None, "NewMod.esp", apply=True
        )
        assert enabled["ok"] is True
        assert enabled["status"] == "applied"
        assert enabled["indexRefresh"]["refreshed"] is True
        assert enabled["indexRefresh"]["running"] is False
        assert enabled["indexRefresh"]["errors"] == []
        order = engine.load_order()
        names = [item["plugin"] for item in order["plugins"]]
        assert names[-1] == "NewMod.esp"
        assert "NewMod.esp" in names

        disabled = fake.tools["skyrim_plugin_disable"](
            None, "NewMod.esp", apply=True
        )
        assert disabled["ok"] is True
        assert disabled["status"] == "applied"
        assert disabled["indexRefresh"]["refreshed"] is True
        assert disabled["indexRefresh"]["running"] is False
        order = engine.load_order()
        names = [item["plugin"] for item in order["plugins"]]
        assert "NewMod.esp" not in names
        assert (lists.data / "NewMod.esp").is_file()
    finally:
        engine.shutdown()
