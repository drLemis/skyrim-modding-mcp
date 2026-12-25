"""Tests for Papyrus compiler import resolution and precedence on real installs."""

from __future__ import annotations

import base64
import json
import struct
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import ScriptError
from skyrim_modding_mcp.editing import scripts as scripts_mod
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


STUB_COMPILER_SOURCE = r"""
import base64
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
log_path = os.environ.get("STUB_COMPILER_LOG")
source = Path(args[0])
import_arg = next((arg[3:] for arg in args if arg.startswith("-i=")), None)
import_dirs = [Path(item) for item in import_arg.split(";")] if import_arg else []
flags_arg = next((arg[3:] for arg in args if arg.startswith("-f=")), None)
out_arg = next((arg[3:] for arg in args if arg.startswith("-o=")), None)
resolved = {}
for name in os.environ.get("STUB_RESOLVE_NAMES", "").split(","):
    name = name.strip()
    if not name:
        continue
    for folder in import_dirs:
        candidate = folder / name
        if candidate.is_file():
            resolved[name] = {
                "path": str(candidate),
                "text": candidate.read_text(encoding="utf-8"),
            }
            break
if log_path:
    Path(log_path).write_text(
        json.dumps(
            {
                "args": args,
                "cwd": str(Path.cwd()),
                "imports": [str(item) for item in import_dirs],
                "flags": flags_arg,
                "output": out_arg,
                "resolved": resolved,
            }
        ),
        encoding="utf-8",
    )
mode = os.environ.get("STUB_COMPILER_MODE", "success")
if mode == "fail":
    print("Starting 1 compile threads for 1 files...")
    print(f"{source.name}(1,1): error: synthetic compile failure", file=sys.stderr)
    if out_arg and os.environ.get("STUB_WRITE_PARTIAL") == "1":
        (Path(out_arg) / (source.stem + ".pex")).write_bytes(b"partial pex")
    sys.exit(int(os.environ.get("STUB_COMPILER_EXIT", "5")))
if mode == "no-output":
    print("No output generated")
    sys.exit(0)
target = Path(out_arg) / (source.stem + ".pex")
if mode == "invalid-pex":
    target.write_bytes(b"not a valid pex")
else:
    target.write_bytes(base64.b64decode(os.environ["STUB_COMPILER_PEX_B64"]))
print("Compiled " + source.stem)
"""


@pytest.fixture
def stub_compiler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "stub compiler.py"
    path.write_text(STUB_COMPILER_SOURCE, encoding="utf-8")
    monkeypatch.setenv(
        "STUB_COMPILER_PEX_B64",
        base64.b64encode(_make_pex("MyScript")).decode("ascii"),
    )
    for name in (
        "STUB_COMPILER_LOG",
        "STUB_COMPILER_MODE",
        "STUB_COMPILER_EXIT",
        "STUB_WRITE_PARTIAL",
        "STUB_RESOLVE_NAMES",
    ):
        monkeypatch.delenv(name, raising=False)
    return path


def _set_stub_pex(monkeypatch: pytest.MonkeyPatch, script_name: str) -> None:
    monkeypatch.setenv(
        "STUB_COMPILER_PEX_B64",
        base64.b64encode(_make_pex(script_name)).decode("ascii"),
    )


def _make_real_like_install(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    game = tmp_path / "Skyrim Special Edition"
    data = game / "Data"
    vanilla = data / "source" / "scripts"
    loose = data / "Scripts" / "Source"
    vanilla.mkdir(parents=True)
    loose.mkdir(parents=True)
    flags = vanilla / "TESV_Papyrus_Flags.flg"
    flags.write_text("Flag Hidden 0 1\n", encoding="utf-8")
    (vanilla / "Quest.psc").write_text(
        "ScriptName Quest extends Form\n; vanilla Quest\n", encoding="utf-8"
    )
    (vanilla / "Form.psc").write_text(
        "ScriptName Form Hidden\n; vanilla Form\n", encoding="utf-8"
    )
    (vanilla / "GlobalVariable.psc").write_text(
        "ScriptName GlobalVariable extends Form\n", encoding="utf-8"
    )
    (vanilla / "LocalBase.psc").write_text(
        "ScriptName LocalBase extends Form\n; vanilla LocalBase\n", encoding="utf-8"
    )
    (loose / "Quest.psc").write_text(
        "ScriptName Quest extends Form\n; SKSE-enhanced Quest\n", encoding="utf-8"
    )
    (loose / "Form.psc").write_text(
        "ScriptName Form Hidden\n; SKSE-enhanced Form\n", encoding="utf-8"
    )
    (loose / "LocalBase.psc").write_text(
        "ScriptName LocalBase extends Form\n; loose LocalBase\n", encoding="utf-8"
    )
    loose_only = loose / "LooseOnly.psc"
    loose_only.write_text("ScriptName LooseOnly extends Form\n", encoding="utf-8")
    return game, data, vanilla, loose


def test_default_import_paths_resolve_workspace_loose_then_vanilla(
    workspace: Path,
    tmp_path: Path,
    stub_compiler: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    game, data, vanilla, loose = _make_real_like_install(tmp_path)
    log = tmp_path / "stub-log.json"
    monkeypatch.setenv("STUB_COMPILER_LOG", str(log))
    monkeypatch.setenv(
        "STUB_RESOLVE_NAMES", "Quest.psc,LocalBase.psc,GlobalVariable.psc,LooseOnly.psc"
    )
    editing.script_create("MyScript", extends="Quest", apply=True)
    workspace_base = workspace / "Scripts" / "Source" / "LocalBase.psc"
    workspace_base.write_text(
        "ScriptName LocalBase extends Form\n; workspace LocalBase\n", encoding="utf-8"
    )
    _set_stub_pex(monkeypatch, "MyScript")

    result = editing.script_compile(
        "MyScript",
        compiler_path=stub_compiler,
        data_dir=data,
        apply=True,
    )

    workspace_source = (workspace / "Scripts" / "Source").resolve()
    expected_imports = [
        str(workspace_source),
        str(loose.resolve()),
        str(vanilla.resolve()),
    ]
    expected_argument = ";".join(expected_imports)
    assert result["ok"] is True
    assert result["status"] == "applied"
    assert result["importPaths"] == expected_imports
    assert result["importPathArgument"] == expected_argument
    assert result["flagsFile"] == str(
        (vanilla / "TESV_Papyrus_Flags.flg").resolve()
    )
    assert result["compiler"]["importPaths"] == expected_imports
    assert result["compiler"]["importPathArgument"] == expected_argument
    assert result["compiler"]["flagsFile"] == result["flagsFile"]
    assert result["compiler"]["compilerPath"] == str(stub_compiler.resolve())
    assert "MyScript" == result["scriptName"]
    assert result["pex"]["scriptName"] == "MyScript"
    assert result["pex"]["parent"] == "Quest"
    assert parse_pex((workspace / "Scripts" / "MyScript.pex").read_bytes())["objects"][0][
        "name"
    ] == "MyScript"

    recorded = json.loads(log.read_text(encoding="utf-8"))
    assert recorded["cwd"] == str(workspace_source)
    assert recorded["imports"] == expected_imports
    assert recorded["flags"] == str((vanilla / "TESV_Papyrus_Flags.flg").resolve())
    assert sum(1 for arg in recorded["args"] if arg.startswith("-i=")) == 1
    assert f"-i={expected_argument}" in recorded["args"]
    assert recorded["resolved"]["Quest.psc"]["path"] == str(
        (loose / "Quest.psc").resolve()
    )
    assert "SKSE-enhanced Quest" in recorded["resolved"]["Quest.psc"]["text"]
    assert recorded["resolved"]["GlobalVariable.psc"]["path"] == str(
        (vanilla / "GlobalVariable.psc").resolve()
    )
    assert recorded["resolved"]["LooseOnly.psc"]["path"] == str(
        (loose / "LooseOnly.psc").resolve()
    )
    assert recorded["resolved"]["LocalBase.psc"]["path"] == str(workspace_base.resolve())
    assert "workspace LocalBase" in recorded["resolved"]["LocalBase.psc"]["text"]


def test_explicit_import_paths_and_flags_keep_caller_order(
    workspace: Path,
    tmp_path: Path,
    stub_compiler: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    game, data, vanilla, loose = _make_real_like_install(tmp_path)
    first = tmp_path / "First Import Folder"
    second = tmp_path / "Second Import Folder"
    first.mkdir()
    second.mkdir()
    (first / "Base.psc").write_text(
        "ScriptName Base extends Form\n; first import\n", encoding="utf-8"
    )
    (second / "Base.psc").write_text(
        "ScriptName Base extends Form\n; second import\n", encoding="utf-8"
    )
    flags = tmp_path / "Custom Flags Folder" / "Custom.flg"
    flags.parent.mkdir()
    flags.write_text("Flag Hidden 0 1\n", encoding="utf-8")
    log = tmp_path / "stub-log.json"
    monkeypatch.setenv("STUB_COMPILER_LOG", str(log))
    monkeypatch.setenv("STUB_RESOLVE_NAMES", "Base.psc")
    editing.script_create("MyScript", extends="Base", apply=True)
    _set_stub_pex(monkeypatch, "MyScript")

    result = editing.script_compile(
        "MyScript",
        compiler_path=stub_compiler,
        flags_file=flags,
        import_paths=[first, second],
        data_dir=data,
        apply=True,
    )

    expected_imports = [str(first.resolve()), str(second.resolve())]
    assert result["status"] == "applied"
    assert result["importPaths"] == expected_imports
    assert result["importPathArgument"] == ";".join(expected_imports)
    assert result["flagsFile"] == str(flags.resolve())
    recorded = json.loads(log.read_text(encoding="utf-8"))
    assert recorded["imports"] == expected_imports
    assert recorded["flags"] == str(flags.resolve())
    assert sum(1 for arg in recorded["args"] if arg.startswith("-i=")) == 1
    assert recorded["resolved"]["Base.psc"]["path"] == str((first / "Base.psc").resolve())
    assert "first import" in recorded["resolved"]["Base.psc"]["text"]
    assert str(loose.resolve()) not in result["importPaths"]
    assert str(vanilla.resolve()) not in result["importPaths"]

    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile(
            "MyScript",
            compiler_path=stub_compiler,
            import_paths=[tmp_path / "Missing Import Folder"],
        )
    assert exc_info.value.code == "import_path_not_found"

    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile(
            "MyScript",
            compiler_path=stub_compiler,
            flags_file=tmp_path / "Missing.flg",
        )
    assert exc_info.value.code == "flags_file_not_found"

    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile(
            "MyScript", compiler_path=tmp_path / "MissingCompiler.exe"
        )
    assert exc_info.value.code == "compiler_not_found"


def test_import_path_with_semicolon_is_rejected(
    workspace: Path, tmp_path: Path, stub_compiler: Path
) -> None:
    editing.script_create("MyScript", extends="Quest", apply=True)
    semicolon_dir = tmp_path / "Bad;Import"
    semicolon_dir.mkdir()
    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile(
            "MyScript",
            compiler_path=stub_compiler,
            import_paths=[semicolon_dir],
        )
    assert exc_info.value.code == "invalid_import_paths"
    assert not (workspace / "Scripts" / "MyScript.pex").exists()


def test_resolve_import_paths_deduplicates_and_orders_defaults(
    workspace: Path, tmp_path: Path
) -> None:
    game, data, vanilla, loose = _make_real_like_install(tmp_path)
    source_root = workspace / "Scripts" / "Source"
    source_root.mkdir(parents=True)
    resolved = scripts_mod._resolve_import_paths(
        None,
        data_path=data,
        source_root=source_root,
        target_source=source_root / "MyScript.psc",
        workspace=workspace,
    )
    assert resolved == [source_root.resolve(), loose.resolve(), vanilla.resolve()]

    explicit = scripts_mod._resolve_import_paths(
        [loose, vanilla],
        data_path=data,
        source_root=source_root,
        target_source=None,
        workspace=workspace,
    )
    assert explicit == [loose.resolve(), vanilla.resolve()]


def test_compile_failure_reports_output_and_publishes_no_partial_pex(
    workspace: Path,
    tmp_path: Path,
    stub_compiler: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    game, data, vanilla, loose = _make_real_like_install(tmp_path)
    editing.script_create("MyScript", extends="Quest", apply=True)
    _set_stub_pex(monkeypatch, "MyScript")

    preview = editing.script_compile(
        "MyScript", compiler_path=stub_compiler, data_dir=data, apply=True
    )
    pex_path = workspace / "Scripts" / "MyScript.pex"
    assert preview["status"] == "applied"
    original = pex_path.read_bytes()

    monkeypatch.setenv("STUB_COMPILER_MODE", "fail")
    monkeypatch.setenv("STUB_COMPILER_EXIT", "9")
    monkeypatch.setenv("STUB_WRITE_PARTIAL", "1")
    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile(
            "MyScript", compiler_path=stub_compiler, data_dir=data, apply=True
        )
    error = exc_info.value
    assert error.code == "compile_failed"
    assert error.details["returncode"] == 9
    assert "synthetic compile failure" in error.details["compilerOutput"]
    assert error.details["errors"]
    assert error.details["command"]
    assert error.details["importPathArgument"] == ";".join(
        [
            str((workspace / "Scripts" / "Source").resolve()),
            str(loose.resolve()),
            str(vanilla.resolve()),
        ]
    )
    assert pex_path.read_bytes() == original
    assert not list(workspace.rglob("*.tmp"))
    assert not list(workspace.rglob("*.asm"))
    output_dir = Path(
        next(arg[3:] for arg in error.details["command"] if arg.startswith("-o="))
    )
    assert not output_dir.exists()

    monkeypatch.delenv("STUB_WRITE_PARTIAL")
    monkeypatch.setenv("STUB_COMPILER_MODE", "invalid-pex")
    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile(
            "MyScript", compiler_path=stub_compiler, data_dir=data, apply=True
        )
    assert exc_info.value.code == "compile_failed"
    assert "pexError" in exc_info.value.details
    assert pex_path.read_bytes() == original

    monkeypatch.setenv("STUB_COMPILER_MODE", "no-output")
    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile(
            "MyScript", compiler_path=stub_compiler, data_dir=data, apply=True
        )
    assert exc_info.value.code == "compile_failed"
    assert pex_path.read_bytes() == original

    editing.script_create("FreshScript", extends="Quest", apply=True)
    _set_stub_pex(monkeypatch, "FreshScript")
    monkeypatch.setenv("STUB_COMPILER_MODE", "fail")
    with pytest.raises(ScriptError) as exc_info:
        editing.script_compile(
            "FreshScript", compiler_path=stub_compiler, data_dir=data, apply=True
        )
    assert exc_info.value.code == "compile_failed"
    assert not (workspace / "Scripts" / "FreshScript.pex").exists()
