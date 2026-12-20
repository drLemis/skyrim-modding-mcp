"""Pure-Python reader for Skyrim compiled Papyrus scripts (PEX 3.x).

Skyrim PEX files are big-endian. This reader walks the header, string table,
debug line info, user flag table, and every object with its variables,
properties, states, functions, and instructions. It keeps compact metadata:
signatures, defaults, docs, source line ranges, and the call targets of each
function. It validates that the whole file is consumed.
"""

from __future__ import annotations

import math
import struct
from typing import Any

PEX_MAGIC = 0xFA57C0DE

# opcode -> (name, fixed operand count, has variable-length operand tail)
OPCODES: dict[int, tuple[str, int, bool]] = {
    0x00: ("nop", 0, False),
    0x01: ("iadd", 3, False),
    0x02: ("fadd", 3, False),
    0x03: ("isub", 3, False),
    0x04: ("fsub", 3, False),
    0x05: ("imul", 3, False),
    0x06: ("fmul", 3, False),
    0x07: ("idiv", 3, False),
    0x08: ("fdiv", 3, False),
    0x09: ("imod", 3, False),
    0x0A: ("not", 2, False),
    0x0B: ("ineg", 2, False),
    0x0C: ("fneg", 2, False),
    0x0D: ("assign", 2, False),
    0x0E: ("cast", 2, False),
    0x0F: ("cmp_eq", 3, False),
    0x10: ("cmp_lt", 3, False),
    0x11: ("cmp_le", 3, False),
    0x12: ("cmp_gt", 3, False),
    0x13: ("cmp_ge", 3, False),
    0x14: ("jmp", 1, False),
    0x15: ("jmpt", 2, False),
    0x16: ("jmpf", 2, False),
    0x17: ("callmethod", 3, True),
    0x18: ("callparent", 2, True),
    0x19: ("callstatic", 3, True),
    0x1A: ("return", 1, False),
    0x1B: ("strcat", 3, False),
    0x1C: ("propget", 3, False),
    0x1D: ("propset", 3, False),
    0x1E: ("array_create", 2, False),
    0x1F: ("array_length", 2, False),
    0x20: ("array_getelement", 3, False),
    0x21: ("array_setelement", 3, False),
    0x22: ("array_findelement", 4, False),
    0x23: ("array_rfindelement", 4, False),
}

VALUE_NULL = 0
VALUE_IDENTIFIER = 1
VALUE_STRING = 2
VALUE_INTEGER = 3
VALUE_FLOAT = 4
VALUE_BOOL = 5

VALUE_TYPE_NAMES: dict[int, str] = {
    VALUE_NULL: "null",
    VALUE_IDENTIFIER: "identifier",
    VALUE_STRING: "string",
    VALUE_INTEGER: "integer",
    VALUE_FLOAT: "float",
    VALUE_BOOL: "bool",
}


class PexError(ValueError):
    """Raised when bytes do not form a supported Skyrim PEX file."""


class _Reader:
    __slots__ = ("data", "pos", "end")

    def __init__(self, data: bytes, pos: int = 0, end: int | None = None):
        self.data = data
        self.pos = pos
        self.end = len(data) if end is None else end

    def remaining(self) -> int:
        return self.end - self.pos

    def take(self, size: int) -> bytes:
        if size < 0 or self.pos + size > self.end:
            raise PexError(
                f"read past end: need {size} bytes, have {self.remaining()}"
            )
        chunk = self.data[self.pos : self.pos + size]
        self.pos += size
        return chunk

    def _unpack(self, fmt: str, size: int) -> Any:
        if self.pos + size > self.end:
            raise PexError(
                f"read past end: need {size} bytes, have {self.remaining()}"
            )
        value = struct.unpack_from(fmt, self.data, self.pos)[0]
        self.pos += size
        return value

    def u8(self) -> int:
        return self._unpack(">B", 1)

    def u16(self) -> int:
        return self._unpack(">H", 2)

    def u32(self) -> int:
        return self._unpack(">I", 4)

    def i32(self) -> int:
        return self._unpack(">i", 4)

    def u64(self) -> int:
        return self._unpack(">Q", 8)

    def f32(self) -> float | str:
        value = self._unpack(">f", 4)
        if math.isnan(value) or math.isinf(value):
            return str(value)
        return round(value, 6)

    def wstring(self) -> str:
        size = self.u16()
        raw = self.take(size)
        if b"\x00" in raw:
            raw = raw.split(b"\x00", 1)[0]
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("cp1252", "replace")


def _string(strings: list[str], index: int) -> str:
    if index < 0 or index >= len(strings):
        raise PexError(f"string index {index} is out of range ({len(strings)} strings)")
    return strings[index]


def _read_value(r: _Reader, strings: list[str]) -> tuple[int, Any]:
    vtype = r.u8()
    if vtype == VALUE_NULL:
        return vtype, None
    if vtype in (VALUE_IDENTIFIER, VALUE_STRING):
        return vtype, _string(strings, r.u16())
    if vtype == VALUE_INTEGER:
        return vtype, r.i32()
    if vtype == VALUE_FLOAT:
        return vtype, r.f32()
    if vtype == VALUE_BOOL:
        return vtype, bool(r.u8())
    raise PexError(f"unknown variable value type {vtype}")


def _value_json(value: tuple[int, Any]) -> Any:
    return value[1]


def _operand_name(value: tuple[int, Any]) -> str | None:
    kind, payload = value
    if kind in (VALUE_IDENTIFIER, VALUE_STRING) and isinstance(payload, str):
        return payload
    return None


def _instruction_json(
    name: str,
    operands: list[tuple[int, Any]],
    index: int,
    line: int | None,
) -> dict[str, Any]:
    return {
        "index": index,
        "opcode": name,
        "operands": [
            {"type": VALUE_TYPE_NAMES.get(kind, str(kind)), "value": value}
            for kind, value in operands
        ],
        "literals": [
            value for kind, value in operands if kind != VALUE_IDENTIFIER
        ],
        "line": line,
    }


def _parse_instructions(
    r: _Reader,
    strings: list[str],
    count: int,
    *,
    include_instructions: bool = False,
    instruction_lines: list[int] | None = None,
) -> tuple[int, list[str], list[dict[str, Any]] | None]:
    calls: list[str] = []
    instructions: list[dict[str, Any]] | None = [] if include_instructions else None
    for index in range(count):
        opcode = r.u8()
        spec = OPCODES.get(opcode)
        if spec is None:
            raise PexError(f"unknown instruction opcode 0x{opcode:02X}")
        name, fixed, variadic = spec
        operands = [_read_value(r, strings) for _ in range(fixed)]
        if variadic:
            count_kind, extra_count = _read_value(r, strings)
            if count_kind != VALUE_INTEGER or not isinstance(extra_count, int):
                raise PexError("call instruction has a non-integer argument count")
            if extra_count < 0 or extra_count > 100_000:
                raise PexError(f"call instruction argument count {extra_count} is unreasonable")
            operands.extend(_read_value(r, strings) for _ in range(extra_count))
        if instructions is not None:
            line: int | None = None
            if instruction_lines is not None and index < len(instruction_lines):
                raw_line = instruction_lines[index]
                line = raw_line if raw_line > 0 else None
            instructions.append(_instruction_json(name, operands, index, line))
        if name == "callmethod" and operands:
            target = _operand_name(operands[0])
            if target:
                calls.append(target)
        elif name == "callparent" and operands:
            target = _operand_name(operands[0])
            if target:
                calls.append(f"parent.{target}")
        elif name == "callstatic" and len(operands) >= 2:
            script_name = _operand_name(operands[0])
            function_name = _operand_name(operands[1])
            if function_name:
                calls.append(
                    f"{script_name}.{function_name}" if script_name else function_name
                )
    return count, calls, instructions


def _read_type_name(r: _Reader, strings: list[str]) -> str:
    return _string(strings, r.u16())


def _parse_function(
    r: _Reader,
    strings: list[str],
    *,
    include_instructions: bool = False,
    instruction_lines: list[int] | None = None,
) -> dict:
    return_type = _read_type_name(r, strings)
    doc = _string(strings, r.u16())
    user_flags = r.u32()
    flags = r.u8()
    num_params = r.u16()
    if num_params > 4096:
        raise PexError(f"parameter count {num_params} is unreasonable")
    params = []
    for _ in range(num_params):
        param_name = _string(strings, r.u16())
        param_type = _read_type_name(r, strings)
        params.append({"name": param_name, "type": param_type})
    num_locals = r.u16()
    if num_locals > 100_000:
        raise PexError(f"local count {num_locals} is unreasonable")
    locals_ = []
    for _ in range(num_locals):
        local_name = _string(strings, r.u16())
        local_type = _read_type_name(r, strings)
        locals_.append({"name": local_name, "type": local_type})
    num_instructions = r.u16()
    _, calls, instructions = _parse_instructions(
        r,
        strings,
        num_instructions,
        include_instructions=include_instructions,
        instruction_lines=instruction_lines,
    )
    out: dict[str, Any] = {
        "returnType": return_type,
        "params": params,
        "locals": locals_,
        "flags": flags,
        "instructionCount": num_instructions,
        "calls": calls,
    }
    if instructions is not None:
        out["instructions"] = instructions
    if doc:
        out["doc"] = doc
    if user_flags:
        out["userFlags"] = user_flags
    return out


def _parse_object(
    data: bytes,
    name: str,
    strings: list[str],
    *,
    debug_lines: dict[tuple[str, str, str], list[int]] | None = None,
    include_instructions: bool = False,
) -> dict:
    r = _Reader(data)
    parent = _string(strings, r.u16())
    doc = _string(strings, r.u16())
    user_flags = r.u32()
    auto_state = _string(strings, r.u16())

    num_variables = r.u16()
    if num_variables > 100_000:
        raise PexError(f"variable count {num_variables} is unreasonable")
    variables = []
    for _ in range(num_variables):
        var_name = _string(strings, r.u16())
        var_type = _read_type_name(r, strings)
        var_user_flags = r.u32()
        default = _value_json(_read_value(r, strings))
        item: dict[str, Any] = {"name": var_name, "type": var_type, "default": default}
        if var_user_flags:
            item["userFlags"] = var_user_flags
        variables.append(item)

    num_properties = r.u16()
    if num_properties > 100_000:
        raise PexError(f"property count {num_properties} is unreasonable")
    properties = []
    for _ in range(num_properties):
        prop_name = _string(strings, r.u16())
        prop_type = _read_type_name(r, strings)
        prop_doc = _string(strings, r.u16())
        prop_user_flags = r.u32()
        prop_flags = r.u8()
        item = {
            "name": prop_name,
            "type": prop_type,
            "flags": prop_flags,
        }
        if prop_doc:
            item["doc"] = prop_doc
        if prop_user_flags:
            item["userFlags"] = prop_user_flags
        if prop_flags & 4:
            item["autoVar"] = _string(strings, r.u16())
        else:
            if prop_flags & 1:
                _parse_function(r, strings)  # getter body
            if prop_flags & 2:
                _parse_function(r, strings)  # setter body
        properties.append(item)

    num_states = r.u16()
    if num_states > 1000:
        raise PexError(f"state count {num_states} is unreasonable")
    functions = []
    for _ in range(num_states):
        state_name = _string(strings, r.u16())
        num_functions = r.u16()
        if num_functions > 10_000:
            raise PexError(f"function count {num_functions} is unreasonable")
        for _ in range(num_functions):
            function_name = _string(strings, r.u16())
            function_lines = (
                debug_lines.get((name, state_name, function_name))
                if debug_lines is not None
                else None
            )
            body = _parse_function(
                r,
                strings,
                include_instructions=include_instructions,
                instruction_lines=function_lines,
            )
            body["name"] = function_name
            body["state"] = state_name
            functions.append(body)

    if r.remaining() != 0:
        raise PexError(
            f"object {name} has {r.remaining()} unparsed bytes; the PEX layout is unsupported"
        )

    out: dict[str, Any] = {
        "name": name,
        "parent": parent,
        "autoState": auto_state,
        "userFlags": user_flags,
        "variables": variables,
        "properties": properties,
        "functions": functions,
    }
    if doc:
        out["doc"] = doc
    return out


def parse_pex(data: bytes, *, include_instructions: bool = False) -> dict:
    """Parse a Skyrim PEX file into a compact JSON-ready dictionary.

    Set include_instructions=True to add an ``instructions`` list to every
    function. Each instruction has index, opcode, typed operands, literals, and
    the debug source line (or None) when the file has debug line info.
    """
    r = _Reader(data)
    if len(data) < 16:
        raise PexError("Data is too small to be a PEX file.")
    magic = r.u32()
    if magic != PEX_MAGIC:
        raise PexError(
            f"Not a Skyrim PEX file: magic is 0x{magic:08X}, expected 0x{PEX_MAGIC:08X}."
        )
    major = r.u8()
    minor = r.u8()
    game_id = r.u16()
    if major != 3:
        raise PexError(
            f"Unsupported PEX version {major}.{minor}; only Skyrim PEX 3.x is decoded."
        )
    compiled_at = r.u64()
    source_file = r.wstring()
    username = r.wstring()
    machine = r.wstring()

    string_count = r.u16()
    strings = [r.wstring() for _ in range(string_count)]

    has_debug = r.u8()
    debug_modified = None
    debug_lines: dict[tuple[str, str, str], list[int]] = {}
    if has_debug:
        debug_modified = r.u64()
        function_count = r.u16()
        if function_count > 100_000:
            raise PexError(f"debug function count {function_count} is unreasonable")
        for _ in range(function_count):
            object_name = _string(strings, r.u16())
            state_name = _string(strings, r.u16())
            function_name = _string(strings, r.u16())
            r.u8()  # function type
            instruction_count = r.u16()
            if instruction_count > 100_000:
                raise PexError(
                    f"debug instruction count {instruction_count} for {function_name} is unreasonable"
                )
            lines = [r.u16() for _ in range(instruction_count)]
            if any(lines):
                debug_lines.setdefault(
                    (object_name, state_name, function_name),
                    lines,
                )

    flag_count = r.u16()
    user_flag_names: dict[int, str] = {}
    for _ in range(flag_count):
        flag_name = _string(strings, r.u16())
        flag_index = r.u8()
        user_flag_names.setdefault(flag_index, flag_name)

    object_count = r.u16()
    if object_count > 1000:
        raise PexError(f"object count {object_count} is unreasonable")
    objects = []
    size_variant = False
    for _ in range(object_count):
        name = _string(strings, r.u16())
        raw_size = r.take(4)
        size_be = int.from_bytes(raw_size, "big")
        if size_be >= 4 and size_be - 4 <= r.remaining():
            payload = r.take(size_be - 4)
        else:
            # Some community compilers write the object size little-endian and
            # without the 4-byte size field included. Accept it when it fits.
            size_le = int.from_bytes(raw_size, "little")
            if size_le <= r.remaining():
                payload = r.take(size_le)
                size_variant = True
            else:
                raise PexError(
                    f"object {name} has invalid size {size_be}; the file is corrupt or uses an unsupported layout"
                )
        objects.append(
            _parse_object(
                payload,
                name,
                strings,
                debug_lines=debug_lines,
                include_instructions=include_instructions,
            )
        )

    if r.remaining() != 0:
        raise PexError(f"{r.remaining()} unparsed bytes remain after the object table")

    for obj in objects:
        obj_name = obj["name"]
        active_flags = [
            flag_name
            for bit, flag_name in sorted(user_flag_names.items())
            if (obj["userFlags"] >> bit) & 1
        ]
        if active_flags:
            obj["userFlagNames"] = active_flags
        for function in obj["functions"]:
            lines = debug_lines.get((obj_name, function["state"], function["name"]))
            if lines is not None:
                first = next((line for line in lines if line), None)
                last = next((line for line in reversed(lines) if line), None)
                if first is not None and last is not None:
                    function["lines"] = [first, last]

    out_format: dict[str, Any] = {
        "major": major,
        "minor": minor,
        "gameId": game_id,
        "sourceFile": source_file,
        "compiledAt": compiled_at,
        "user": username,
        "machine": machine,
        "hasDebug": bool(has_debug),
        "debugModifiedAt": debug_modified,
    }
    if size_variant:
        out_format["nonstandardObjectSize"] = True
    return {
        "format": out_format,
        "objects": objects,
    }
