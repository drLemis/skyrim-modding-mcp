"""Unit tests for plugin validation lint."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path

import bethkit as bk
import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import validation
from skyrim_modding_mcp.engine import Engine, EngineError


def _sub(signature: bytes, payload: bytes) -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


def _record(signature: bytes, form_id: int, payload: bytes) -> bytes:
    return (
        struct.pack("<4sIIIHHHH", signature, len(payload), 0, form_id, 0, 0, 0, 0)
        + payload
    )


def _group(label: bytes, records: list[bytes]) -> bytes:
    blob = b"".join(records)
    return b"GRUP" + struct.pack("<I", 24 + len(blob)) + label + b"\x00" * 12 + blob


def _plugin(masters: list[str], groups: list[bytes]) -> bytes:
    payload = b""
    for master in masters:
        payload += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        payload += _sub(b"DATA", b"\x00" * 8)
    header = (
        struct.pack("<4sIIIHHHH", b"TES4", len(payload), 0, 0, 0, 0, 0, 0)
        + payload
    )
    return header + b"".join(groups)


def _wstring(text: str) -> bytes:
    raw = text.encode("utf-8") + b"\x00"
    return struct.pack("<H", len(raw)) + raw


def _script(name: str, props: list[bytes] | None = None) -> bytes:
    props = props or []
    return _wstring(name) + b"\x00" + struct.pack("<H", len(props)) + b"".join(props)


def _object_prop(name: str, form_id: int) -> bytes:
    return (
        _wstring(name)
        + b"\x01\x01"
        + struct.pack("<HHI", 0, 0xFFFF, form_id)
    )


def _vmad(scripts: list[bytes]) -> bytes:
    return struct.pack("<HHH", 5, 2, len(scripts)) + b"".join(scripts)


def _stat(
    editor_id: str,
    form_id: int,
    model: str | None = None,
) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    if model is not None:
        payload += _sub(b"MODL", model.encode("utf-8") + b"\x00")
    return _record(b"STAT", form_id, payload)


def _txst(
    editor_id: str,
    form_id: int,
    textures: dict[bytes, str],
) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    for signature, path in textures.items():
        payload += _sub(signature, path.encode("utf-8") + b"\x00")
    return _record(b"TXST", form_id, payload)


def _quest(editor_id: str, form_id: int, vmad: bytes | None = None) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    if vmad is not None:
        payload += _sub(b"VMAD", vmad)
    return _record(b"QUST", form_id, payload)


@pytest.fixture
def make_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    engines: list[Engine] = []

    def build(
        plugins: dict[str, bytes],
        *,
        loose: dict[str, bytes] | None = None,
        archives: dict[str, dict[str, bytes]] | None = None,
    ) -> tuple[Engine, Path]:
        home = tmp_path / "home"
        monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
        monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
        game_dir = tmp_path / "Skyrim Special Edition"
        data = game_dir / "Data"
        data.mkdir(parents=True, exist_ok=True)
        for name, content in plugins.items():
            (data / name).write_bytes(content)
        for rel_path, content in (loose or {}).items():
            path = data.joinpath(*rel_path.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        for name, entries in (archives or {}).items():
            with bk.BsaWriter(bk.BsaVersion.SSE) as writer:
                for entry_path, content in entries.items():
                    writer.add(entry_path, content)
                writer.write_to(data / name)
        loadorder = tmp_path / "loadorder.txt"
        loadorder.write_text("\n".join(plugins) + "\n", encoding="utf-8")
        engine = Engine()
        engines.append(engine)
        result = engine.configure(
            game_dir=str(game_dir),
            loadorder_txt=str(loadorder),
            wait_seconds=10,
        )
        assert result["index_ready"] is True, result
        return engine, data

    yield build
    for engine in engines:
        engine.shutdown()


def _base_skyrim() -> bytes:
    return _plugin(
        [],
        [
            _group(
                b"STAT",
                [_stat("TargetStat", 0x00000800)],
            )
        ],
    )


def test_validate_mod_reports_clean_plugin(make_engine) -> None:
    mod = _plugin(
        ["Skyrim.esm"],
        [
            _group(
                b"STAT",
                [
                    _stat(
                        "CleanStat",
                        0x01000800,
                        r"Architecture\Clean.nif",
                    )
                ],
            ),
            _group(
                b"TXST",
                [
                    _txst(
                        "CleanTex",
                        0x01000801,
                        {b"TX00": r"Textures\Clean\Diffuse.dds"},
                    )
                ],
            ),
            _group(
                b"QUST",
                [
                    _quest(
                        "CleanQuest",
                        0x01000802,
                        _vmad(
                            [
                                _script(
                                    "CleanScript",
                                    [_object_prop("Target", 0x00000800)],
                                )
                            ]
                        ),
                    )
                ],
            ),
        ],
    )
    engine, _ = make_engine(
        {"Skyrim.esm": _base_skyrim(), "Mod.esp": mod},
        loose={
            "scripts/cleanscript.pex": b"loose-script",
            "textures/clean/diffuse.dds": b"loose-texture",
        },
        archives={
            "Test.bsa": {
                "meshes/architecture/clean.nif": b"archive-model",
            }
        },
    )

    result = validation.validate_mod(engine, "Mod.esp")

    assert result["ok"] is True
    assert result["plugin"] == "Mod.esp"
    assert result["findings"] == []
    assert result["count"] == 0
    assert result["totalFindings"] == 0
    assert result["truncated"] is False
    assert result["summary"]["total"] == 0
    assert result["summary"]["bySeverity"]["error"] == 0
    assert result["summary"]["bySeverity"]["warning"] == 0
    assert result["summary"]["bySeverity"]["info"] == 0


def test_validate_mod_reports_missing_master(make_engine) -> None:
    broken = _plugin(
        ["Skyrim.esm", "Missing.esm"],
        [
            _group(
                b"STAT",
                [_stat("BrokenStat", 0x02000800)],
            )
        ],
    )
    engine, _ = make_engine(
        {"Skyrim.esm": _base_skyrim(), "Broken.esp": broken}
    )

    result = validation.validate_mod(engine, "Broken.esp")

    master_findings = [
        item for item in result["findings"] if item["kind"] == "missing_master"
    ]
    assert master_findings == [
        {
            "severity": "error",
            "kind": "missing_master",
            "refId": None,
            "objectId": None,
            "signature": "TES4",
            "editorId": None,
            "fieldPath": "TES4 / MAST",
            "assetPath": "Missing.esm",
            "message": "Master Missing.esm is not in the active load order.",
        }
    ]
    assert result["missingMasters"] == ["Missing.esm"]
    assert result["summary"]["bySeverity"]["error"] == 1
    assert result["summary"]["byKind"]["missing_master"] == 1


def test_validate_mod_reports_unresolved_formid(make_engine) -> None:
    mod = _plugin(
        ["Skyrim.esm"],
        [
            _group(
                b"QUST",
                [
                    _quest(
                        "BadQuest",
                        0x01000900,
                        _vmad(
                            [
                                _script(
                                    "QuestScript",
                                    [_object_prop("Target", 0x00000F00)],
                                )
                            ]
                        ),
                    )
                ],
            )
        ],
    )
    engine, _ = make_engine(
        {"Skyrim.esm": _base_skyrim(), "Mod.esp": mod},
        loose={"scripts/questscript.pex": b"loose-script"},
    )

    result = validation.validate_mod(engine, "Mod.esp")

    assert result["findings"] == [
        {
            "severity": "error",
            "kind": "unresolved_formid",
            "refId": "0x01000900",
            "objectId": "0x000900",
            "signature": "QUST",
            "editorId": "BadQuest",
            "fieldPath": "VMAD / QuestScript / Target",
            "rawFormId": "0x00000F00",
            "message": "FormID 0x00000F00 in VMAD / QuestScript / Target does not resolve in the active load order.",
        }
    ]


def test_validate_mod_reports_missing_model(make_engine) -> None:
    mod = _plugin(
        ["Skyrim.esm"],
        [
            _group(
                b"STAT",
                [
                    _stat(
                        "MissingModel",
                        0x01000800,
                        r"Architecture\Missing.nif",
                    )
                ],
            )
        ],
    )
    engine, _ = make_engine(
        {"Skyrim.esm": _base_skyrim(), "Mod.esp": mod}
    )

    result = validation.validate_mod(engine, "Mod.esp")

    assert result["findings"] == [
        {
            "severity": "error",
            "kind": "missing_model",
            "refId": "0x01000800",
            "objectId": "0x000800",
            "signature": "STAT",
            "editorId": "MissingModel",
            "fieldPath": "MODL",
            "assetPath": "meshes/architecture/missing.nif",
            "message": "Model asset meshes/architecture/missing.nif is missing.",
        }
    ]


def test_validate_mod_reports_missing_texture(make_engine) -> None:
    mod = _plugin(
        ["Skyrim.esm"],
        [
            _group(
                b"TXST",
                [
                    _txst(
                        "MissingTexture",
                        0x01000801,
                        {
                            b"TX00": r"Textures\Clean\Diffuse.dds",
                            b"TX01": r"Textures\Shared\Missing.dds",
                        },
                    )
                ],
            )
        ],
    )
    engine, _ = make_engine(
        {"Skyrim.esm": _base_skyrim(), "Mod.esp": mod},
        loose={"textures/clean/diffuse.dds": b"loose-texture"},
    )

    result = validation.validate_mod(engine, "Mod.esp")

    assert result["findings"] == [
        {
            "severity": "error",
            "kind": "missing_texture",
            "refId": "0x01000801",
            "objectId": "0x000801",
            "signature": "TXST",
            "editorId": "MissingTexture",
            "fieldPath": "TX01",
            "assetPath": "textures/shared/missing.dds",
            "message": "Texture asset textures/shared/missing.dds is missing.",
        }
    ]


def test_validate_mod_reports_missing_script(make_engine) -> None:
    mod = _plugin(
        ["Skyrim.esm"],
        [
            _group(
                b"QUST",
                [
                    _quest(
                        "MissingScriptQuest",
                        0x01000900,
                        _vmad([_script("MissingScript")]),
                    )
                ],
            )
        ],
    )
    engine, _ = make_engine(
        {"Skyrim.esm": _base_skyrim(), "Mod.esp": mod}
    )

    result = validation.validate_mod(engine, "Mod.esp")

    assert result["findings"] == [
        {
            "severity": "error",
            "kind": "missing_script",
            "refId": "0x01000900",
            "objectId": "0x000900",
            "signature": "QUST",
            "editorId": "MissingScriptQuest",
            "fieldPath": "VMAD / MissingScript",
            "assetPath": "scripts/missingscript.pex",
            "message": "Script asset scripts/missingscript.pex is missing.",
        }
    ]


def test_validate_mod_checks_script_assets_in_archives(make_engine) -> None:
    mod = _plugin(
        ["Skyrim.esm"],
        [
            _group(
                b"QUST",
                [
                    _quest(
                        "ArchiveScriptQuest",
                        0x01000900,
                        _vmad([_script("ArchiveScript")]),
                    )
                ],
            )
        ],
    )
    engine, _ = make_engine(
        {"Skyrim.esm": _base_skyrim(), "Mod.esp": mod},
        archives={
            "Test.bsa": {
                "scripts/archivescript.pex": b"not-a-real-pex",
            }
        },
    )

    result = validation.validate_mod(engine, "Mod.esp")

    assert [
        item for item in result["findings"] if item["kind"] == "missing_script"
    ] == []


def test_validate_mod_limit_and_summary(make_engine) -> None:
    mod = _plugin(
        ["Skyrim.esm"],
        [
            _group(
                b"STAT",
                [
                    _stat(
                        f"Missing{i}",
                        0x01000800 + i,
                        rf"Architecture\Missing{i}.nif",
                    )
                    for i in range(3)
                ],
            )
        ],
    )
    engine, _ = make_engine(
        {"Skyrim.esm": _base_skyrim(), "Mod.esp": mod}
    )

    result = validation.validate_mod(engine, "Mod.esp", limit=2)

    assert result["count"] == 2
    assert len(result["findings"]) == 2
    assert result["totalFindings"] == 3
    assert result["truncated"] is True
    assert result["summary"] == {
        "total": 3,
        "bySeverity": {"error": 3, "warning": 0, "info": 0},
        "byKind": {"missing_model": 3},
    }
    assert [item["editorId"] for item in result["findings"]] == [
        "Missing0",
        "Missing1",
    ]


def test_validate_mod_unknown_plugin(make_engine) -> None:
    engine, _ = make_engine({"Skyrim.esm": _base_skyrim()})

    with pytest.raises(EngineError):
        validation.validate_mod(engine, "NoSuch.esp")


def test_tool_module_registers_validate_mod_tool() -> None:
    from skyrim_modding_mcp import server  # noqa: F401
    from skyrim_modding_mcp.tool_modules import validation as tool_module

    class FakeMCP:
        def __init__(self) -> None:
            self.names: list[str] = []

        def tool(self, annotations=None):
            def decorator(fn):
                self.names.append(fn.__name__)
                return fn

            return decorator

    mcp = FakeMCP()
    tool_module.register(mcp, lambda ctx, fn: fn(None), object(), object())
    assert mcp.names == ["skyrim_validate_mod"]


def test_server_registers_validate_mod_tool() -> None:
    from skyrim_modding_mcp import server

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_validate_mod" in tools
    schema = tools["skyrim_validate_mod"].input_schema
    assert schema["required"] == ["plugin"]
    assert set(schema["properties"]) == {"plugin", "limit"}
