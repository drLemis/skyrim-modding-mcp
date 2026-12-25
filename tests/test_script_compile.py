"""Tests for Papyrus script authoring, compilation, and script bundle install."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import struct
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import EditingError, ScriptError
from skyrim_modding_mcp.editing import plugins as plugins_mod
from skyrim_modding_mcp.pex import parse_pex


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    return path


@pytest.fixture
def workspace(home: Path) -> Path:
    path = home / "workspace"
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# Minimal valid compiled Papyrus script builder for fake compiler tests
# ---------------------------------------------------------------------------


def _pex_str(text: str) -> bytes:
    raw = text.encode("utf-8") + b"\x00"
    return struct.pack(">H", len(raw)) + raw


def _pex_value(kind: int, value: object = None) -> bytes:
    out = bytes([kind])
    if kind in (1, 2):
        out += struct.pack(">H", int(value))
    elif kind == 3:
        out += struct.pack(">i", int(value))
    elif kind == 4:
        out += struct.pack(">f", float(value))
    elif kind == 5:
        out += bytes([1 if value else 0])
    return out


def _make_pex(script_name: str = "MyScript", parent: str = "Quest") -> bytes:
    strings = [
        script_name,
        parent,
        "Fixture script",
        "",
        "counter",
        "Int",
        "OnInit",
        "None",
        "Game",
        "GetPlayer",
    ]
    index = {name: number for number, name in enumerate(strings)}

    def w_index(name: str) -> bytes:
        return struct.pack(">H", index[name])

    def ident(name: str) -> bytes:
        return _pex_value(1, index[name])

    calls = (
        b"\x19"
        + ident("Game")
        + ident("GetPlayer")
        + _pex_value(0)
        + _pex_value(3, 0)
        + b"\x1A"
        + _pex_value(0)
    )
    function_body = (
        w_index("None")
        + w_index("")
        + struct.pack(">IB", 0, 0)
        + struct.pack(">H", 0)
        + struct.pack(">H", 0)
        + struct.pack(">H", 2)
        + calls
    )
    payload = (
        w_index(parent)
        + w_index("Fixture script")
        + struct.pack(">I", 0)
        + w_index("")
        + struct.pack(">H", 1)
        + w_index("counter")
        + w_index("Int")
        + struct.pack(">I", 0)
        + _pex_value(3, 5)
        + struct.pack(">H", 0)
        + struct.pack(">H", 1)
        + w_index("")
        + struct.pack(">H", 1)
        + w_index("OnInit")
        + function_body
    )
    out = struct.pack(">IBBHQ", 0xFA57C0DE, 3, 2, 1, 1786808882)
    out += _pex_str(script_name + ".psc") + _pex_str("tester") + _pex_str("machine")
    out += struct.pack(">H", len(strings)) + b"".join(_pex_str(item) for item in strings)
    out += bytes([0])
    out += struct.pack(">H", 0)
    out += struct.pack(">H", 1)
    out += w_index(script_name) + struct.pack(">I", len(payload) + 4) + payload
    return out


FAKE_COMPILER_SOURCE = r"""
import base64
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
log = os.environ.get("FAKE_COMPILER_LOG")
if log:
    Path(log).write_text(json.dumps(args), encoding="utf-8")
if os.environ.get("FAKE_COMPILER_FAIL") == "1":
    print("Starting 1 compile threads for 1 files...")
    print("MyScript.psc(1,1): error: fake compile failure", file=sys.stderr)
    sys.exit(int(os.environ.get("FAKE_COMPILER_EXIT", "3")))
out_dir = None
for arg in args:
    if arg.startswith("-o="):
        out_dir = Path(arg[3:])
if out_dir is None:
    print("missing -o", file=sys.stderr)
    sys.exit(2)
source = Path(args[0])
if os.environ.get("FAKE_COMPILER_NO_OUTPUT") == "1":
    print("No output generated")
    sys.exit(0)
target = out_dir / (source.stem + ".pex")
if os.environ.get("FAKE_COMPILER_INVALID_PEX") == "1":
    target.write_bytes(b"not a pex file")
else:
    target.write_bytes(base64.b64decode(os.environ["FAKE_COMPILER_PEX_B64"]))
print("Compiled " + source.stem)
"""


@pytest.fixture
def fake_compiler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "fake compiler.py"
    path.write_text(FAKE_COMPILER_SOURCE, encoding="utf-8")
    monkeypatch.setenv("FAKE_COMPILER_PEX_B64", base64.b64encode(_make_pex()).decode("ascii"))
    monkeypatch.delenv("FAKE_COMPILER_FAIL", raising=False)
    monkeypatch.delenv("FAKE_COMPILER_NO_OUTPUT", raising=False)
    monkeypatch.delenv("FAKE_COMPILER_INVALID_PEX", raising=False)
    return path


def _set_fake_pex(monkeypatch: pytest.MonkeyPatch, script_name: str) -> None:
    monkeypatch.setenv(
        "FAKE_COMPILER_PEX_B64",
        base64.b64encode(_make_pex(script_name)).decode("ascii"),
    )


def _make_data(tmp_path: Path, *, with_scripts: bool = True) -> Path:
    data = tmp_path / "Game Install" / "Data"
    data.mkdir(parents=True)
    (data / "Skyrim.esm").write_bytes(
        editing.build_plugin_bytes(kind="esm", masters=[], description="Synthetic master")
    )
    source_scripts = data / "source" / "scripts"
    source_scripts.mkdir(parents=True)
    (source_scripts / "TESV_Papyrus_Flags.flg").write_text(
        "Flag Hidden 0 1\n", encoding="utf-8"
    )
    (source_scripts / "Quest.psc").write_text(
        "ScriptName Quest extends Form\n", encoding="utf-8"
    )
    if with_scripts:
        loose_sources = data / "Scripts" / "Source"
        loose_sources.mkdir(parents=True)
        (loose_sources / "Extra.psc").write_text(
            "ScriptName Extra extends Form\n", encoding="utf-8"
        )
    return data


# ---------------------------------------------------------------------------
# Script creation
# ---------------------------------------------------------------------------


def test_script_create_previews_and_applies_with_bundle_layout(
    home: Path, workspace: Path
) -> None:
    preview = editing.script_create("MyQuestScript", extends="Quest")

    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["scriptName"] == "MyQuestScript"
    assert preview["extends"] == "Quest"
    assert preview["relativeSourcePath"] == "Scripts/Source/MyQuestScript.psc"
    assert preview["relativePexPath"] == "Scripts/MyQuestScript.pex"
    assert Path(preview["targetPath"]).resolve() == (
        workspace / "Scripts" / "Source" / "MyQuestScript.psc"
    ).resolve()
    assert preview["sourceValidation"]["ok"] is True
    assert not (workspace / "Scripts").exists()
    assert (home / "plans" / preview["planId"] / "plan.json").is_file()

    applied = editing.apply_plan(preview["planId"])
    assert applied["status"] == "applied"
    source_path = workspace / "Scripts" / "Source" / "MyQuestScript.psc"
    assert source_path.is_file()
    text = source_path.read_text(encoding="utf-8")
    assert "ScriptName MyQuestScript extends Quest" in text

    custom = editing.script_create(
        "SubFolder\\Helper.psc",
        extends="ObjectReference",
        source="ScriptName Helper extends ObjectReference\n\nFunction Run()\nEndFunction\n",
        apply=True,
    )
    assert custom["status"] == "applied"
    assert custom["scriptName"] == "Helper"
    assert custom["relativeSourcePath"] == "Scripts/Source/SubFolder/Helper.psc"
    assert (workspace / "Scripts" / "Source" / "SubFolder" / "Helper.psc").is_file()
    assert "Function Run()" in (
        workspace / "Scripts" / "Source" / "SubFolder" / "Helper.psc"
    ).read_text(encoding="utf-8")

    bundle_preview = editing.script_create(
        "SiblingScript", plugin="MyMod.esp", extends="Quest"
    )
    assert bundle_preview["bundleDir"] == str(workspace.resolve())
    assert bundle_preview["relativeSourcePath"] == "Scripts/Source/SiblingScript.psc"
    assert not (workspace / "Scripts" / "Source" / "SiblingScript.psc").exists()


def test_script_create_refuses_overwrite_then_backs_up(
    home: Path, workspace: Path
) -> None:
    first = editing.script_create("OverwriteScript", extends="Quest", apply=True)
    assert first["status"] == "applied"
    source_path = workspace / "Scripts" / "Source" / "OverwriteScript.psc"
    original = source_path.read_bytes()

    with pytest.raises(ScriptError) as exc_info:
        editing.script_create("OverwriteScript", extends="Quest")
    assert exc_info.value.code == "target_exists"
    assert source_path.read_bytes() == original

    second = editing.script_create(
        "OverwriteScript",
        extends="Quest",
        source="ScriptName OverwriteScript extends Quest\n\nFunction Run()\nEndFunction\n",
        overwrite=True,
        apply=True,
    )
    assert second["status"] == "applied"
    assert second["backupId"]
    assert source_path.read_bytes() != original
    backup = editing.load_backup(second["backupId"])
    assert Path(backup["backupPath"]).read_bytes() == original


def test_script_create_validates_names_extends_and_source(
    home: Path, workspace: Path
) -> None:
    for bad_name in (
        "",
        " ",
        "../Escape",
        "Sub/../Escape",
        "/Absolute",
        "C:\\Bad",
        "Bad Name",
        "1Bad",
        "Bad.pex",
        "Bad<Name>",
    ):
        with pytest.raises(ScriptError) as exc_info:
            editing.script_create(bad_name, extends="Quest")
        assert exc_info.value.code == "invalid_script_name"

    for bad_extends in ("", "Quest[]", "../Quest", "Bad Name"):
        with pytest.raises(ScriptError) as exc_info:
            editing.script_create("ValidName", extends=bad_extends)
        assert exc_info.value.code == "invalid_script_extends"

    bad_sources = [
        "Function Run()\nEndFunction\n",
        "ScriptName Other extends Quest\n",
        "ScriptName ValidName\n",
        "ScriptName ValidName extends Quest\x00\n",
        "   \n",
    ]
    for source in bad_sources:
        with pytest.raises(ScriptError) as exc_info:
            editing.script_create("ValidName", extends="Quest", source=source)
        assert exc_info.value.code in ("invalid_script_source", "script_extends_mismatch")

    with pytest.raises(ScriptError) as exc_info:
        editing.script_create(
            "ValidName",
            extends="Quest",
            source="ScriptName ValidName extends ObjectReference\n",
        )
    assert exc_info.value.code == "script_extends_mismatch"

    assert not (workspace / "Scripts").exists()


# ---------------------------------------------------------------------------
# Script compilation
# ---------------------------------------------------------------------------


def test_script_compile_builds_command_and_publishes_validated_pex(
    home: Path,
    workspace: Path,
    tmp_path: Path,
    fake_compiler: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _make_data(tmp_path)
    log = tmp_path / "compiler-args.json"
    monkeypatch.setenv("FAKE_COMPILER_LOG", str(log))
    _set_fake_pex(monkeypatch, "MyScript")
    editing.script_create("MyScript", extends="Quest", apply=True)

    result = editing.script_compile(
        "MyScript",
        compiler_path=fake_compiler,
        data_dir=data,
        apply=True,
    )

    assert result["ok"] is True
    assert result["status"] == "applied"
    assert result["scriptName"] == "MyScript"
    assert result["relativeSourcePath"] == "Scripts/Source/MyScript.psc"
    assert result["relativePexPath"] == "Scripts/MyScript.pex"
    target = workspace / "Scripts" / "MyScript.pex"
    assert target.is_file()
    parsed = parse_pex(target.read_bytes())
    assert parsed["objects"][0]["name"] == "MyScript"
    assert result["pex"]["scriptName"] == "MyScript"
    assert result["pex"]["parent"] == "Quest"
    assert result["returncode"] == 0
    assert result["compilerOutput"]
    assert "Compiled MyScript" in result["stdout"]
    assert result["compiler"]["returncode"] == 0

    args = json.loads(log.read_text(encoding="utf-8"))
    flags = data / "source" / "scripts" / "TESV_Papyrus_Flags.flg"
    source_dir = data / "source" / "scripts"
    loose_dir = data / "Scripts" / "Source"
    workspace_source = workspace / "Scripts" / "Source"
    expected_imports = [
        str(workspace_source.resolve()),
        str(loose_dir.resolve()),
        str(source_dir.resolve()),
    ]
    expected_argument = ";".join(expected_imports)
    assert args[0] == "MyScript.psc"
    assert f"-f={flags.resolve()}" in args
    assert f"-i={expected_argument}" in args
    assert sum(1 for arg in args if arg.startswith("-i=")) == 1
    output_args = [arg for arg in args if arg.startswith("-o=")]
    assert len(output_args) == 1
    output_temp = Path(output_args[0][3:])
    assert not output_temp.exists()
    assert result["command"][2:] == args
    assert result["flagsFile"] == str(flags.resolve())
    assert result["importPaths"] == expected_imports
    assert result["importPathArgument"] == expected_argument
    assert result["compiler"]["importPaths"] == expected_imports


def test_script_compile_preview_writes_nothing_until_applied(
    home: Path,
    workspace: Path,
    fake_compiler: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_fake_pex(monkeypatch, "PreviewScript")
    editing.script_create("PreviewScript", extends="Quest", apply=True)
    pex_path = workspace / "Scripts" / "PreviewScript.pex"

    preview = editing.script_compile(
        "PreviewScript",
        compiler_path=fake_compiler,
        apply=False,
    )

    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["compiled"] is True
    assert not pex_path.exists()
    assert not list((workspace / "Scripts").glob("*.tmp"))
    assert (home / "plans" / preview["planId"] / "draft.bin").read_bytes() == _make_pex(
        "PreviewScript"
    )

    applied = editing.apply_plan(preview["planId"])
    assert applied["status"] == "applied"
    assert pex_path.is_file()
    assert parse_pex(pex_path.read_bytes())["objects"][0]["name"] == "PreviewScript"


def test_script_compile_failure_reports_output_and_leaves_no_partial_output(
    home: Path,
    workspace: Path,
    fake_compiler: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    editing.script_create("MyScript", extends="Quest", apply=True)
    pex_path = workspace / "Scripts" / "MyScript.pex"
    monkeypatch.setenv("FAKE_COMPILER_FAIL", "1")
    monkeypatch.setenv("FAKE_COMPILER_EXIT", "7")

    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile("MyScript", compiler_path=fake_compiler, apply=True)
    error = exc_info.value
    assert error.code == "compile_failed"
    assert error.details["returncode"] == 7
    assert "fake compile failure" in error.details["compilerOutput"]
    assert error.details["errors"]
    assert error.details["command"]
    assert not pex_path.exists()
    assert not list(workspace.rglob("*.pex"))
    assert not list(workspace.rglob("*.tmp"))

    monkeypatch.delenv("FAKE_COMPILER_FAIL")
    _set_fake_pex(monkeypatch, "MyScript")
    editing.script_compile("MyScript", compiler_path=fake_compiler, apply=True)
    original = pex_path.read_bytes()

    monkeypatch.setenv("FAKE_COMPILER_FAIL", "1")
    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile("MyScript", compiler_path=fake_compiler, apply=True)
    assert exc_info.value.code == "compile_failed"
    assert pex_path.read_bytes() == original

    monkeypatch.delenv("FAKE_COMPILER_FAIL")
    monkeypatch.setenv("FAKE_COMPILER_INVALID_PEX", "1")
    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile("MyScript", compiler_path=fake_compiler, apply=True)
    assert exc_info.value.code == "compile_failed"
    assert "pexError" in exc_info.value.details
    assert pex_path.read_bytes() == original

    monkeypatch.delenv("FAKE_COMPILER_INVALID_PEX")
    monkeypatch.setenv("FAKE_COMPILER_NO_OUTPUT", "1")
    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile("MyScript", compiler_path=fake_compiler, apply=True)
    assert exc_info.value.code == "compile_failed"
    assert pex_path.read_bytes() == original


def test_script_compile_supports_explicit_flags_imports_and_spaces(
    home: Path,
    workspace: Path,
    tmp_path: Path,
    fake_compiler: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = tmp_path / "Workspace Folder" / "Bundle"
    data = _make_data(tmp_path)
    flags = tmp_path / "Custom Flags Dir" / "Flags File.flg"
    flags.parent.mkdir()
    flags.write_text("Flag Hidden 0 1\n", encoding="utf-8")
    imports = tmp_path / "Import Folder"
    imports.mkdir()
    log = tmp_path / "compiler-args.json"
    monkeypatch.setenv("FAKE_COMPILER_LOG", str(log))
    _set_fake_pex(monkeypatch, "SpacedScript")
    editing.script_create("SpacedScript", extends="Quest", bundle_dir=bundle, apply=True)

    result = editing.script_compile(
        "SpacedScript",
        bundle_dir=bundle,
        compiler_path=fake_compiler,
        flags_file=flags,
        import_paths=[imports],
        data_dir=data,
        apply=True,
    )
    assert result["status"] == "applied"
    assert (bundle / "Scripts" / "SpacedScript.pex").is_file()
    args = json.loads(log.read_text(encoding="utf-8"))
    assert f"-f={flags.resolve()}" in args
    assert f"-i={imports.resolve()}" in args
    assert sum(1 for arg in args if arg.startswith("-i=")) == 1

    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile(
            "SpacedScript",
            bundle_dir=bundle,
            compiler_path=fake_compiler,
            import_paths=[tmp_path / "Missing Imports"],
        )
    assert exc_info.value.code == "import_path_not_found"

    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile(
            "SpacedScript",
            bundle_dir=bundle,
            compiler_path=fake_compiler,
            flags_file=tmp_path / "Missing.flg",
        )
    assert exc_info.value.code == "flags_file_not_found"


def test_script_compile_missing_source_and_compiler_errors(
    home: Path, workspace: Path
) -> None:
    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile("MissingScript")
    assert exc_info.value.code == "script_source_not_found"

    editing.script_create("NoCompiler", extends="Quest", apply=True)
    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile("NoCompiler", compiler_path=workspace / "missing.exe")
    assert exc_info.value.code == "compiler_not_found"


def test_find_papyrus_compiler_auto_detects_from_config(
    home: Path, tmp_path: Path
) -> None:
    game = tmp_path / "Skyrim Special Edition"
    data = game / "Data"
    data.mkdir(parents=True)
    compiler = game / "Papyrus Compiler" / "PapyrusCompiler.exe"
    compiler.parent.mkdir(parents=True)
    compiler.write_bytes(b"synthetic compiler placeholder")
    cfg = config_mod.Config(game_dir=str(game), data_dir=str(data))
    cfg.save()

    found = editing.find_papyrus_compiler()
    assert found == compiler.resolve()

    found_by_dir = editing.find_papyrus_compiler(compiler_path=compiler.parent)
    assert found_by_dir == compiler.resolve()
    found_by_file = editing.find_papyrus_compiler(compiler_path=compiler)
    assert found_by_file == compiler.resolve()

    with pytest.raises(ScriptError) as exc_info:
        editing.find_papyrus_compiler(compiler_path=tmp_path / "Empty")
    assert exc_info.value.code == "compiler_not_found"


def test_script_compile_uses_local_compiler_import_paths_and_no_partial_output(
    home: Path,
    workspace: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A stub run function checks the command construction without a Skyrim install.
    calls: list[dict] = []

    class Completed:
        returncode = 0
        stdout = b"Compiled ImportScript\n"
        stderr = b""

    def fake_run(command, **kwargs):
        calls.append({"command": command, **kwargs})
        out_arg = next(arg for arg in command if arg.startswith("-o="))
        out_dir = Path(out_arg[3:])
        (out_dir / "ImportScript.pex").write_bytes(_make_pex("ImportScript"))
        return Completed()

    editing.script_create("ImportScript", extends="Quest", apply=True)
    monkeypatch.setattr("skyrim_modding_mcp.editing.scripts.subprocess.run", fake_run)

    data = _make_data(tmp_path)
    compiler_stub = tmp_path / "FakePapyrusCompiler.exe"
    compiler_stub.write_bytes(b"stub")
    result = editing.script_compile(
        "ImportScript", compiler_path=compiler_stub, data_dir=data, apply=True
    )
    assert result["status"] == "applied"
    assert len(calls) == 1
    assert calls[0]["shell"] is False
    assert calls[0]["cwd"] == str(
        (workspace / "Scripts" / "Source").resolve()
    )
    command = calls[0]["command"]
    assert command[0] == str(compiler_stub.resolve())
    assert command[1] == "ImportScript.psc"
    assert any(arg.startswith("-f=") for arg in command)
    assert sum(1 for arg in command if arg.startswith("-i=")) == 1
    import_arg = next(arg for arg in command if arg.startswith("-i="))
    loose_dir = data / "Scripts" / "Source"
    source_dir = data / "source" / "scripts"
    assert import_arg[3:].split(";") == [
        str((workspace / "Scripts" / "Source").resolve()),
        str(loose_dir.resolve()),
        str(source_dir.resolve()),
    ]


# ---------------------------------------------------------------------------
# Script bundle installation through plugin install
# ---------------------------------------------------------------------------


def _setup_plugin_scripts(
    workspace: Path,
    fake_compiler: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    plugin_name: str = "ScriptMod.esp",
    script_name: str = "ScriptModScript",
) -> tuple[Path, Path]:
    editing.create_plugin(
        plugin_name,
        description="Script bundle install test",
        masters=["Skyrim.esm"],
        apply=True,
    )
    _set_fake_pex(monkeypatch, script_name)
    editing.script_create(script_name, extends="Quest", apply=True)
    editing.script_compile(
        script_name,
        compiler_path=fake_compiler,
        apply=True,
    )
    return workspace / plugin_name, workspace / "Scripts"


def test_install_copies_script_bundle_with_backups_validation_and_refresh(
    home: Path,
    workspace: Path,
    tmp_path: Path,
    fake_compiler: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_path, scripts_dir = _setup_plugin_scripts(
        workspace, fake_compiler, monkeypatch
    )
    nested_source = scripts_dir / "Source" / "Sub" / "Nested.psc"
    nested_source.parent.mkdir(parents=True)
    nested_source.write_text("ScriptName Nested extends Quest\n", encoding="utf-8")
    nested_pex = scripts_dir / "Sub" / "Nested.pex"
    nested_pex.parent.mkdir(parents=True)
    nested_pex.write_bytes(_make_pex("Nested"))

    data = _make_data(tmp_path)
    (data / "Scripts" / "Source").mkdir(parents=True, exist_ok=True)
    (data / "Scripts" / "ScriptModScript.pex").write_bytes(b"old pex")
    (data / "Scripts" / "Source" / "ScriptModScript.psc").write_bytes(b"old psc")
    (data / "Strings").mkdir()
    (data / "Strings" / "ScriptMod_ENGLISH.STRINGS").write_bytes(b"old table")

    refresh_calls: list[Path] = []

    def refresh(target: Path) -> dict:
        refresh_calls.append(target)
        return {"refreshed": True, "running": False, "errors": []}

    installed = editing.install_plugin(
        "ScriptMod.esp", data_dir=data, refresh_callback=refresh
    )

    assert installed["ok"] is True
    assert installed["installed"] is True
    assert installed["scripts"]["sourceDir"] == str(scripts_dir.resolve())
    assert installed["scripts"]["copied"] == [
        "Scripts/ScriptModScript.pex",
        "Scripts/Source/ScriptModScript.psc",
        "Scripts/Source/Sub/Nested.psc",
        "Scripts/Sub/Nested.pex",
    ]
    assert installed["scripts"]["compiled"] == [
        "Scripts/ScriptModScript.pex",
        "Scripts/Sub/Nested.pex",
    ]
    assert installed["scripts"]["sources"] == [
        "Scripts/Source/ScriptModScript.psc",
        "Scripts/Source/Sub/Nested.psc",
    ]
    assert installed["scripts"]["validation"]["ok"] is True
    assert installed["scripts"]["backupIds"]
    assert len(installed["scripts"]["backupIds"]) == 2
    assert (data / "Scripts" / "ScriptModScript.pex").read_bytes() == (
        scripts_dir / "ScriptModScript.pex"
    ).read_bytes()
    assert (data / "Scripts" / "Source" / "ScriptModScript.psc").read_bytes() == (
        scripts_dir / "Source" / "ScriptModScript.psc"
    ).read_bytes()
    assert (data / "Scripts" / "Sub" / "Nested.pex").is_file()
    assert (data / "Scripts" / "Source" / "Sub" / "Nested.psc").is_file()
    assert refresh_calls and refresh_calls[0].resolve() == (
        data / "ScriptMod.esp"
    ).resolve()
    assert installed["indexRefresh"]["refreshed"] is True

    backups = [editing.load_backup(item) for item in installed["scripts"]["backupIds"]]
    assert {Path(item["backupPath"]).read_bytes() for item in backups} == {
        b"old pex",
        b"old psc",
    }
    assert all(item["kind"] == "install-scripts" for item in backups)

    # overwrite=False refuses existing script files and changes nothing.
    (scripts_dir / "Source" / "ScriptModScript.psc").write_text(
        "ScriptName ScriptModScript extends Quest\n; changed\n", encoding="utf-8"
    )
    editing.script_compile(
        "ScriptModScript",
        compiler_path=fake_compiler,
        apply=True,
    )
    before_plugin = (data / "ScriptMod.esp").read_bytes()
    before_pex = (data / "Scripts" / "ScriptModScript.pex").read_bytes()
    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin("ScriptMod.esp", data_dir=data, overwrite=False)
    assert exc_info.value.code == "target_exists"
    assert (data / "ScriptMod.esp").read_bytes() == before_plugin
    assert (data / "Scripts" / "ScriptModScript.pex").read_bytes() == before_pex


def test_install_refuses_invalid_script_bundle_and_stale_compiled_script(
    home: Path,
    workspace: Path,
    tmp_path: Path,
    fake_compiler: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    editing.create_plugin("BrokenScripts.esp", masters=["Skyrim.esm"], apply=True)
    data = _make_data(tmp_path, with_scripts=False)
    scripts = workspace / "Scripts"
    (scripts / "Source").mkdir(parents=True)
    (scripts / "Source" / "Bad.psc").write_text(
        "ScriptName Bad extends Quest\n", encoding="utf-8"
    )
    (scripts / "Bad.pex").write_bytes(b"not a pex")
    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin("BrokenScripts.esp", data_dir=data)
    assert exc_info.value.code == "validation_failed"
    assert exc_info.value.details["validation"]["ok"] is False
    assert not (data / "BrokenScripts.esp").exists()
    assert not (data / "Scripts").exists()

    (scripts / "Bad.pex").unlink()
    (scripts / "Source" / "Bad.psc").unlink()
    _setup_plugin_scripts(
        workspace, fake_compiler, monkeypatch, plugin_name="Stale.esp", script_name="StaleScript"
    )
    source = workspace / "Scripts" / "Source" / "StaleScript.psc"
    future = time.time() + 20
    os.utime(source, (future, future))
    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin("Stale.esp", data_dir=data)
    assert exc_info.value.code == "validation_failed"
    assert any(
        finding["kind"] == "stale_compiled_script"
        for finding in exc_info.value.details["validation"]["findings"]
    )
    assert not (data / "Stale.esp").exists()
    assert not (data / "Scripts").exists()


def test_install_does_not_copy_scripts_when_plugin_install_fails(
    home: Path,
    workspace: Path,
    tmp_path: Path,
    fake_compiler: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    editing.create_plugin(
        "BadPlugin.esp", description="First", masters=["Skyrim.esm"], apply=True
    )
    data = _make_data(tmp_path, with_scripts=False)
    editing.install_plugin("BadPlugin.esp", data_dir=data)
    original_plugin = (data / "BadPlugin.esp").read_bytes()
    first = editing.script_create("ScriptA", extends="Quest", apply=True)
    _set_fake_pex(monkeypatch, "ScriptA")
    editing.script_compile("ScriptA", compiler_path=fake_compiler, apply=True)
    assert (workspace / "Scripts" / "ScriptA.pex").is_file()
    assert first["status"] == "applied"
    assert not (data / "Scripts").exists()

    # A stale destination hash fails before plugin validation and script copy.
    with pytest.raises(EditingError) as exc_info:
        editing.install_plugin(
            "BadPlugin.esp",
            data_dir=data,
            expected_target_sha256="0" * 64,
        )
    assert exc_info.value.code == "stale_file"
    assert (data / "BadPlugin.esp").read_bytes() == original_plugin
    assert not (data / "Scripts").exists()

    # A broken workspace plugin fails validation and copies no scripts either.
    (workspace / "Invalid.esp").write_bytes(b"not a plugin")
    with pytest.raises(EditingError):
        editing.install_plugin("Invalid.esp", data_dir=data)
    assert not (data / "Invalid.esp").exists()
    assert not (data / "Scripts").exists()


def test_install_rolls_back_plugin_strings_and_scripts_on_replace_failure(
    home: Path,
    workspace: Path,
    tmp_path: Path,
    fake_compiler: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    editing.create_plugin(
        "Rollback.esp", description="New version", masters=["Skyrim.esm"], apply=True
    )
    strings = workspace / "Strings"
    strings.mkdir()
    (strings / "Rollback_ENGLISH.STRINGS").write_bytes(b"new strings")
    _set_fake_pex(monkeypatch, "RollbackScript")
    editing.script_create("RollbackScript", extends="Quest", apply=True)
    editing.script_compile("RollbackScript", compiler_path=fake_compiler, apply=True)
    # A second new script has no destination backup.
    extra_source = workspace / "Scripts" / "Source" / "ExtraNew.psc"
    extra_source.write_text("ScriptName ExtraNew extends Quest\n", encoding="utf-8")
    (workspace / "Scripts" / "ExtraNew.pex").write_bytes(_make_pex("ExtraNew"))

    data = _make_data(tmp_path, with_scripts=False)
    data_strings = data / "Strings"
    data_strings.mkdir()
    (data / "Rollback.esp").write_bytes(
        editing.build_plugin_bytes(
            kind="esp", masters=["Skyrim.esm"], description="Old version"
        )
    )
    (data_strings / "Rollback_ENGLISH.STRINGS").write_bytes(b"old strings")
    (data / "Scripts" / "RollbackScript.pex").parent.mkdir(parents=True)
    (data / "Scripts" / "RollbackScript.pex").write_bytes(b"old pex")
    (data / "Scripts" / "Source").mkdir(parents=True)
    (data / "Scripts" / "Source" / "RollbackScript.psc").write_bytes(b"old psc")
    old_plugin = (data / "Rollback.esp").read_bytes()
    target = data / "Rollback.esp"

    real_replace = os.replace
    failed = {"done": False}

    def failing_replace(src, dst):
        if Path(dst).resolve() == target.resolve() and not failed["done"]:
            failed["done"] = True
            raise OSError("simulated replace failure")
        return real_replace(src, dst)

    monkeypatch.setattr(plugins_mod.os, "replace", failing_replace)
    with pytest.raises(OSError):
        editing.install_plugin("Rollback.esp", data_dir=data, force=True)

    assert failed["done"] is True
    assert (data / "Rollback.esp").read_bytes() == old_plugin
    assert (data_strings / "Rollback_ENGLISH.STRINGS").read_bytes() == b"old strings"
    assert (data / "Scripts" / "RollbackScript.pex").read_bytes() == b"old pex"
    assert (data / "Scripts" / "Source" / "RollbackScript.psc").read_bytes() == b"old psc"
    assert not (data / "Scripts" / "ExtraNew.pex").exists()
    assert not (data / "Scripts" / "Source" / "ExtraNew.psc").exists()
    assert not list(data.rglob("*.tmp"))


def test_install_removes_new_script_directories_after_rollback(
    home: Path,
    workspace: Path,
    tmp_path: Path,
    fake_compiler: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_plugin_scripts(
        workspace, fake_compiler, monkeypatch, plugin_name="NewDirs.esp", script_name="NewDirScript"
    )
    data = _make_data(tmp_path, with_scripts=False)
    target = data / "NewDirs.esp"
    real_replace = os.replace
    failed = {"done": False}

    def failing_replace(src, dst):
        if Path(dst).resolve() == target.resolve() and not failed["done"]:
            failed["done"] = True
            raise OSError("simulated plugin replace failure")
        return real_replace(src, dst)

    monkeypatch.setattr(plugins_mod.os, "replace", failing_replace)
    with pytest.raises(OSError):
        editing.install_plugin("NewDirs.esp", data_dir=data)

    assert failed["done"] is True
    assert not target.exists()
    assert not (data / "Scripts").exists()


# ---------------------------------------------------------------------------
# Bundle inspection and MCP tool registration
# ---------------------------------------------------------------------------


def test_script_tools_register_and_call_create_compile_and_inspect(
    home: Path,
    workspace: Path,
    fake_compiler: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import script_compile

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_script_create" in tools
    assert "skyrim_script_compile" in tools
    assert "skyrim_script_inspect" in tools

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, object] = {}

        def tool(self, annotations=None):
            def decorate(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    fake = FakeMCP()
    engine = SimpleNamespace(
        cfg=SimpleNamespace(game_dir=None, data_dir=None),
    )
    script_compile.register(
        fake,
        lambda ctx, fn: fn(engine),
        object(),
        object(),
    )

    previewed = fake.tools["skyrim_script_create"](
        None,
        "ToolScript",
        extends="Quest",
    )
    assert previewed["ok"] is True
    assert previewed["status"] == "pending"
    assert not (workspace / "Scripts" / "Source" / "ToolScript.psc").exists()

    created = fake.tools["skyrim_script_create"](
        None, "ToolScript", extends="Quest", apply=True
    )
    assert created["ok"] is True
    assert created["status"] == "applied"
    assert (workspace / "Scripts" / "Source" / "ToolScript.psc").is_file()

    _set_fake_pex(monkeypatch, "ToolScript")
    compiled = fake.tools["skyrim_script_compile"](
        None,
        "ToolScript",
        compiler_path=str(fake_compiler),
        apply=True,
    )
    assert compiled["ok"] is True
    assert compiled["status"] == "applied"
    assert (workspace / "Scripts" / "ToolScript.pex").is_file()

    inspected = fake.tools["skyrim_script_inspect"](None, script="ToolScript")
    assert inspected["ok"] is True
    assert inspected["scripts"][0]["scriptName"] == "ToolScript"
    assert inspected["scripts"][0]["compiledExists"] is True

    monkeypatch.setenv("FAKE_COMPILER_FAIL", "1")
    failed = fake.tools["skyrim_script_compile"](
        None,
        "ToolScript",
        compiler_path=str(fake_compiler),
        apply=True,
    )
    assert failed["ok"] is False
    assert failed["errorType"] == "compile_failed"
    assert "fake compile failure" in failed["compilerOutput"]
