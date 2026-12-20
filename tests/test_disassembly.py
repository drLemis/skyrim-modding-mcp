"""Tests for Papyrus bytecode instruction decoding and disassembly."""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp.disasm import (
    DisasmError,
    bound_instructions,
    disassemble_parsed,
    disassemble_pex,
)
from skyrim_modding_mcp.engine import Engine, EngineError
from skyrim_modding_mcp.pex import OPCODES, parse_pex

OPCODE_BY_NAME = {spec[0]: opcode for opcode, spec in OPCODES.items()}


def _wstring(text: str) -> bytes:
    raw = text.encode("utf-8") + b"\x00"
    return struct.pack(">H", len(raw)) + raw


class PexBuilder:
    """Build a small synthetic Skyrim PEX file with optional debug lines."""

    def __init__(self, script_name: str = "MyScript", debug: bool = True) -> None:
        self.script_name = script_name
        self.debug = debug
        self.parent = "Quest"
        self.doc = ""
        self.auto_state = ""
        self.strings: list[str] = []
        self.string_index: dict[str, int] = {}
        self.states: dict[str, list[dict[str, Any]]] = {}

    def string_id(self, text: str) -> int:
        if text not in self.string_index:
            self.string_index[text] = len(self.strings)
            self.strings.append(text)
        return self.string_index[text]

    def idx(self, text: str) -> bytes:
        return struct.pack(">H", self.string_id(text))

    def value(self, kind: int, payload: Any) -> bytes:
        out = bytes([kind])
        if kind in (1, 2):
            out += self.idx(str(payload))
        elif kind == 3:
            out += struct.pack(">i", int(payload))
        elif kind == 4:
            out += struct.pack(">f", float(payload))
        elif kind == 5:
            out += bytes([1 if payload else 0])
        return out

    def add_function(
        self,
        name: str,
        instructions: list[tuple[str, list[tuple[int, Any]], int | None]],
        *,
        state: str = "",
        return_type: str = "None",
        params: list[tuple[str, str]] | None = None,
        locals_: list[tuple[str, str]] | None = None,
        doc: str = "",
        flags: int = 0,
    ) -> None:
        self.states.setdefault(state, []).append(
            {
                "name": name,
                "return_type": return_type,
                "params": params or [],
                "locals": locals_ or [],
                "instructions": instructions,
                "doc": doc,
                "flags": flags,
            }
        )

    def _instruction_bytes(self, name: str, operands: list[tuple[int, Any]]) -> bytes:
        opcode = OPCODE_BY_NAME[name]
        expected = OPCODES[opcode][1]
        assert not OPCODES[opcode][2], "test builder only encodes fixed operands"
        assert len(operands) == expected, (name, operands)
        return bytes([opcode]) + b"".join(
            self.value(kind, payload) for kind, payload in operands
        )

    def _function_body(self, fn: dict[str, Any]) -> bytes:
        out = self.idx(fn["return_type"]) + self.idx(fn["doc"])
        out += struct.pack(">IB", 0, int(fn["flags"]))
        out += struct.pack(">H", len(fn["params"]))
        for name, type_name in fn["params"]:
            out += self.idx(name) + self.idx(type_name)
        out += struct.pack(">H", len(fn["locals"]))
        for name, type_name in fn["locals"]:
            out += self.idx(name) + self.idx(type_name)
        out += struct.pack(">H", len(fn["instructions"]))
        for opcode, operands, _line in fn["instructions"]:
            out += self._instruction_bytes(opcode, operands)
        return out

    def _debug_bytes(self) -> bytes:
        entries: list[tuple[str, str, dict[str, Any]]] = []
        for state, functions in self.states.items():
            for fn in functions:
                entries.append((state, fn["name"], fn))
        out = struct.pack(">Q", 1786808882)
        out += struct.pack(">H", len(entries))
        for state, name, fn in entries:
            out += self.idx(self.script_name) + self.idx(state) + self.idx(name)
            out += bytes([0])
            lines = [line if line is not None else 0 for _, _, line in fn["instructions"]]
            out += struct.pack(">H", len(lines))
            out += b"".join(struct.pack(">H", line) for line in lines)
        return out

    def _payload(self) -> bytes:
        out = self.idx(self.parent) + self.idx(self.doc)
        out += struct.pack(">I", 0) + self.idx(self.auto_state)
        out += struct.pack(">H", 0)  # variables
        out += struct.pack(">H", 0)  # properties
        out += struct.pack(">H", len(self.states))
        for state, functions in self.states.items():
            out += self.idx(state) + struct.pack(">H", len(functions))
            for fn in functions:
                out += self.idx(fn["name"]) + self._function_body(fn)
        return out

    def build(self) -> bytes:
        debug_bytes = self._debug_bytes() if self.debug else b""
        payload = self._payload()
        script_name_index = self.string_id(self.script_name)
        out = struct.pack(">IBBHQ", 0xFA57C0DE, 3, 2, 1, 1786808882)
        out += _wstring(f"{self.script_name}.psc") + _wstring("tester") + _wstring("machine")
        out += struct.pack(">H", len(self.strings))
        out += b"".join(_wstring(text) for text in self.strings)
        out += bytes([1 if self.debug else 0]) + debug_bytes
        out += struct.pack(">H", 0)  # user flags
        out += struct.pack(">H", 1)  # objects
        out += struct.pack(">H", script_name_index)
        out += struct.pack(">I", len(payload) + 4) + payload
        return out


def _sample_pex(debug: bool = True) -> bytes:
    builder = PexBuilder(debug=debug)
    builder.add_function(
        "AddOne",
        [
            ("assign", [(1, "result"), (3, 41)], 10),
            ("iadd", [(1, "result"), (1, "result"), (1, "x")], 11),
            ("return", [(1, "result")], 12),
        ],
        params=[("x", "Int")],
        locals_=[("result", "Int")],
        doc="Add one.",
    )
    builder.add_function(
        "Branchy",
        [
            ("jmpt", [(1, "flag"), (3, 3)], 20),
            ("assign", [(1, "result"), (3, 0)], 21),
            ("jmp", [(3, 4)], 22),
            ("assign", [(1, "result"), (3, 1)], 23),
            ("assign", [(1, "msg"), (2, "hello")], 24),
            ("return", [(1, "result")], 25),
        ],
        params=[("flag", "Bool")],
        locals_=[("result", "Int"), ("msg", "String")],
    )
    builder.add_function("OnActivate", [("return", [(0, None)], 40)])
    builder.add_function(
        "OnActivate",
        [("return", [(0, None)], 50)],
        state="Busy",
    )
    builder.add_function(
        "LongFn",
        [
            ("assign", [(1, "x"), (3, number)], 100 + number)
            for number in range(30)
        ],
        locals_=[("x", "Int")],
    )
    return builder.build()


def test_parse_pex_exposes_instructions_only_when_requested() -> None:
    data = _sample_pex()
    compact = parse_pex(data)
    assert "instructions" not in compact["objects"][0]["functions"][0]
    detailed = parse_pex(data, include_instructions=True)
    fn = detailed["objects"][0]["functions"][0]
    assert [item["opcode"] for item in fn["instructions"]] == [
        "assign",
        "iadd",
        "return",
    ]
    assert fn["lines"] == [10, 12]


def test_disassemble_simple_function_has_operands_literals_and_lines() -> None:
    decoded = disassemble_pex(_sample_pex(), "AddOne", script="MyScript")
    assert decoded["script"] == "MyScript"
    assert decoded["function"] == "AddOne"
    assert decoded["returnType"] == "None"
    assert decoded["doc"] == "Add one."
    assert decoded["instructionCount"] == 3
    assert decoded["params"] == [{"name": "x", "type": "Int"}]
    assert decoded["locals"] == [{"name": "result", "type": "Int"}]

    instructions = decoded["instructions"]
    assert [item["index"] for item in instructions] == [0, 1, 2]
    assert [item["opcode"] for item in instructions] == ["assign", "iadd", "return"]
    assert [item["line"] for item in instructions] == [10, 11, 12]
    assert instructions[0]["operands"] == [
        {"type": "identifier", "value": "result"},
        {"type": "integer", "value": 41},
    ]
    assert instructions[0]["literals"] == [41]
    assert instructions[1]["literals"] == []
    assert instructions[1]["operands"][2] == {"type": "identifier", "value": "x"}


def test_disassemble_branches_and_string_literal() -> None:
    decoded = disassemble_pex(_sample_pex(), "Branchy")
    instructions = decoded["instructions"]
    assert [item["opcode"] for item in instructions] == [
        "jmpt",
        "assign",
        "jmp",
        "assign",
        "assign",
        "return",
    ]
    assert instructions[0]["literals"] == [3]
    assert instructions[0]["line"] == 20
    assert instructions[2]["literals"] == [4]
    assert instructions[4]["literals"] == ["hello"]
    assert instructions[4]["operands"][1] == {"type": "string", "value": "hello"}
    assert [item["line"] for item in instructions] == [20, 21, 22, 23, 24, 25]


def test_disassemble_without_debug_uses_null_lines() -> None:
    decoded = disassemble_pex(_sample_pex(debug=False), "AddOne")
    assert [item["line"] for item in decoded["instructions"]] == [None, None, None]


def test_disassemble_selects_state_and_prefers_default_state() -> None:
    data = _sample_pex()
    default = disassemble_pex(data, "OnActivate")
    assert default["state"] == ""
    assert default["instructions"][0]["line"] == 40

    busy = disassemble_pex(data, "OnActivate", state="Busy")
    assert busy["state"] == "Busy"
    assert busy["instructions"][0]["line"] == 50
    assert busy["instructions"][0]["literals"] == [None]

    parsed = parse_pex(data, include_instructions=True)
    same = disassemble_parsed(parsed, "onactivate", state="busy")
    assert same["state"] == "Busy"

    with pytest.raises(DisasmError) as exc_info:
        disassemble_pex(data, "OnActivate", state="Sleeping")
    assert "Sleeping" in str(exc_info.value)
    assert "Busy" in exc_info.value.suggestions


def test_disassemble_invalid_script_and_function_names_suggest_matches() -> None:
    data = _sample_pex()
    with pytest.raises(DisasmError) as fn_exc:
        disassemble_pex(data, "AddOn")
    assert "AddOn" in str(fn_exc.value)
    assert "AddOne" in fn_exc.value.suggestions

    with pytest.raises(DisasmError) as script_exc:
        disassemble_pex(data, "AddOne", script="MyScrpt")
    assert "MyScrpt" in str(script_exc.value)
    assert "MyScript" in script_exc.value.suggestions


def test_disassemble_suggestions_are_capped_at_five() -> None:
    parsed = {
        "objects": [
            {
                "name": "ManyFunctions",
                "functions": [
                    {"name": f"MissingThing{i}", "state": ""}
                    for i in range(8)
                ],
            }
        ]
    }
    with pytest.raises(DisasmError) as exc_info:
        disassemble_parsed(parsed, "MissingThin")
    assert 0 < len(exc_info.value.suggestions) <= 5


def test_bound_instructions_reports_instruction_and_char_truncation() -> None:
    decoded = disassemble_pex(_sample_pex(), "LongFn")
    instructions = decoded["instructions"]
    assert decoded["instructionCount"] == 30

    by_count = bound_instructions(instructions, max_instructions=5)
    assert by_count["returnedInstructions"] == 5
    assert len(by_count["instructions"]) == 5
    assert by_count["totalInstructions"] == 30
    assert by_count["omittedInstructions"] == 25
    assert by_count["truncated"] is True
    assert by_count["truncatedBy"] == "max_instructions"

    by_chars = bound_instructions(instructions, max_instructions=100, max_chars=300)
    assert 0 < by_chars["returnedInstructions"] < 30
    assert by_chars["truncated"] is True
    assert by_chars["truncatedBy"] == "max_chars"
    assert by_chars["omittedInstructions"] == 30 - by_chars["returnedInstructions"]
    used = sum(len(json.dumps(item, ensure_ascii=False)) + 2 for item in by_chars["instructions"])
    assert used <= 300

    exact = bound_instructions(instructions, max_instructions=30, max_chars=60000)
    assert exact["truncated"] is False
    assert exact["truncatedBy"] is None
    assert exact["returnedInstructions"] == 30


def test_engine_script_disassemble_reads_loose_pex_and_reports_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    data = tmp_path / "Skyrim Special Edition" / "Data"
    data.mkdir(parents=True)
    (data / "MyScript.pex").write_bytes(_sample_pex())

    engine = Engine()
    try:
        result = engine.configure(data_dir=str(data), wait_seconds=10)
        assert result["index_ready"] is True, result
        assert result["index"]["pexScripts"] == 1

        out = engine.script_disassemble("MyScript", "AddOne")
        assert out["ok"] is True
        assert out["script"] == "MyScript"
        assert out["function"] == "AddOne"
        assert out["source"] == {"kind": "loose", "path": "myscript.pex"}
        assert out["path"] == "myscript.pex"
        assert out["params"] == ["x: Int"]
        assert out["locals"] == ["result: Int"]
        assert out["instructionCount"] == 3
        assert out["returnedInstructions"] == 3
        assert out["truncated"] is False
        assert [item["opcode"] for item in out["instructions"]] == [
            "assign",
            "iadd",
            "return",
        ]
        assert out["instructions"][0]["literals"] == [41]

        busy = engine.script_disassemble("MyScript", "OnActivate", state="Busy")
        assert busy["state"] == "Busy"
        assert busy["instructions"][0]["line"] == 50

        truncated = engine.script_disassemble(
            "MyScript", "LongFn", max_instructions=4, max_chars=16000
        )
        assert truncated["truncated"] is True
        assert truncated["truncatedBy"] == "max_instructions"
        assert truncated["returnedInstructions"] == 4
        assert truncated["omittedInstructions"] == 26
        assert len(truncated["instructions"]) == 4
        assert "max_instructions" in truncated["hint"]

        by_chars = engine.script_disassemble(
            "MyScript", "LongFn", max_instructions=100, max_chars=250
        )
        assert by_chars["truncated"] is True
        assert by_chars["truncatedBy"] == "max_chars"
        assert 0 < by_chars["returnedInstructions"] < 30

        with pytest.raises(EngineError) as fn_error:
            engine.script_disassemble("MyScript", "AddOn")
        assert "Function" in str(fn_error.value)
        assert "AddOne" in getattr(fn_error.value, "suggestions", [])

        with pytest.raises(EngineError) as script_error:
            engine.script_disassemble("MyScrpt", "AddOne")
        assert "No compiled script" in str(script_error.value)
        assert "MyScript" in getattr(script_error.value, "suggestions", [])
    finally:
        engine.shutdown()


def test_disassembly_tool_module_registers_skyrim_script_disassemble() -> None:
    from skyrim_modding_mcp.tool_modules import disassembly

    registered: dict[str, Any] = {}

    class FakeMCP:
        def tool(self, annotations: Any = None):
            def decorate(fn):
                registered[fn.__name__] = (fn, annotations)
                return fn

            return decorate

    disassembly.register(FakeMCP(), lambda ctx, fn: fn, "READ_ONLY", "MUTATES")
    assert "skyrim_script_disassemble" in registered
    function, annotations = registered["skyrim_script_disassemble"]
    assert annotations == "READ_ONLY"
    params = function.__code__.co_varnames[: function.__code__.co_argcount]
    assert "script" in params and "function" in params and "state" in params
