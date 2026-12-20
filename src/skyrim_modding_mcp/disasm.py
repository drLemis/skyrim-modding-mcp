"""Decode and bound Papyrus instruction listings for one function.

This module builds on the PEX reader in :mod:`skyrim_modding_mcp.pex`. The
public helpers work with parsed dictionaries or raw PEX bytes, select a
function by name and optional state, and enforce instruction and character
limits for tool responses.
"""

from __future__ import annotations

import difflib
import json
from typing import Any

from .pex import parse_pex

DEFAULT_MAX_INSTRUCTIONS = 200
DEFAULT_MAX_CHARS = 16000


class DisasmError(ValueError):
    """Raised when a script, state, or function cannot be selected."""

    def __init__(self, message: str, suggestions: list[str] | None = None) -> None:
        super().__init__(message)
        self.suggestions = list(suggestions or [])


def _suggest(term: str, candidates: list[str], limit: int = 5) -> list[str]:
    """Return candidate names that resemble a missing name."""
    unique: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = candidate.lower()
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    low_term = term.strip().lower()
    if not low_term:
        return unique[:limit]

    ordered: list[str] = []
    seen.clear()

    def add(name: str) -> None:
        key = name.lower()
        if key not in seen:
            seen.add(key)
            ordered.append(name)

    for candidate in unique:
        low = candidate.lower()
        if low.startswith(low_term) or low_term in low:
            add(candidate)
    by_lower = {candidate.lower(): candidate for candidate in unique}
    for match in difflib.get_close_matches(
        low_term, list(by_lower), n=limit, cutoff=0.35
    ):
        add(by_lower[match])
    for candidate in unique:
        add(candidate)
    return ordered[:limit]


def _select_object(parsed: dict, script: str | None) -> dict:
    objects = parsed.get("objects") or []
    if not objects:
        raise DisasmError("The PEX file contains no script objects.")
    if script is None or not str(script).strip():
        return objects[0]
    wanted = str(script).strip().lower()
    for obj in objects:
        if str(obj.get("name", "")).lower() == wanted:
            return obj
    names = [str(obj.get("name", "")) for obj in objects]
    raise DisasmError(
        f"No script object named '{script}' exists in this PEX file.",
        suggestions=_suggest(wanted, names),
    )


def find_function(
    parsed: dict,
    function: str,
    state: str | None = None,
    script: str | None = None,
) -> tuple[dict, dict]:
    """Return (object, function) from a parsed PEX dictionary.

    Function names are matched case-insensitively. When state is omitted, the
    default state wins if it defines the function. An explicit state selects
    that state, including state="" for the default state.
    """
    obj = _select_object(parsed, script)
    functions = obj.get("functions") or []
    function_text = str(function).strip()
    if not function_text:
        names = [str(fn.get("name", "")) for fn in functions]
        raise DisasmError("Function name is empty.", suggestions=_suggest("", names))

    func_key = function_text.lower()
    matches = [
        fn for fn in functions if str(fn.get("name", "")).lower() == func_key
    ]
    if not matches:
        names = [str(fn.get("name", "")) for fn in functions]
        raise DisasmError(
            f"Function '{function_text}' was not found in script "
            f"'{obj.get('name', '')}'.",
            suggestions=_suggest(func_key, names),
        )

    if state is not None:
        state_key = str(state).strip().lower()
        state_matches = [
            fn for fn in matches if str(fn.get("state", "")).lower() == state_key
        ]
        if not state_matches:
            states = sorted({str(fn.get("state", "")) for fn in matches})
            raise DisasmError(
                f"State '{state}' does not define function '{function_text}' in "
                f"script '{obj.get('name', '')}'.",
                suggestions=_suggest(state_key, states),
            )
        return obj, state_matches[0]

    default_matches = [
        fn for fn in matches if not str(fn.get("state", "")).strip()
    ]
    if default_matches:
        return obj, default_matches[0]
    if len(matches) == 1:
        return obj, matches[0]
    states = sorted({str(fn.get("state", "")) for fn in matches})
    raise DisasmError(
        f"Function '{function_text}' is defined in multiple states in script "
        f"'{obj.get('name', '')}'. Pass state to select one.",
        suggestions=states,
    )


def disassemble_parsed(
    parsed: dict,
    function: str,
    state: str | None = None,
    script: str | None = None,
) -> dict:
    """Return the decoded instruction listing for one function.

    parsed must come from parse_pex(..., include_instructions=True). The
    instruction list is complete and not bounded; call bound_instructions on
    its instructions for a bounded response.
    """
    obj, fn = find_function(parsed, function, state=state, script=script)
    if "instructions" not in fn:
        raise DisasmError(
            "Parsed PEX data has no instructions. Pass include_instructions=True "
            "to parse_pex or call disassemble_pex."
        )
    instructions = [dict(item) for item in (fn.get("instructions") or [])]
    out: dict[str, Any] = {
        "script": str(obj.get("name", "")),
        "parent": str(obj.get("parent", "")),
        "state": str(fn.get("state", "")),
        "function": str(fn.get("name", "")),
        "returnType": str(fn.get("returnType", "")),
        "params": list(fn.get("params") or []),
        "locals": list(fn.get("locals") or []),
        "flags": int(fn.get("flags", 0)),
        "instructionCount": len(instructions),
        "instructions": instructions,
    }
    if fn.get("doc"):
        out["doc"] = str(fn["doc"])
    return out


def disassemble_pex(
    data: bytes,
    function: str,
    state: str | None = None,
    script: str | None = None,
) -> dict:
    """Decode one function from raw PEX bytes. The instruction list is unbounded."""
    parsed = parse_pex(data, include_instructions=True)
    return disassemble_parsed(parsed, function, state=state, script=script)


def bound_instructions(
    instructions: list[dict],
    max_instructions: int = DEFAULT_MAX_INSTRUCTIONS,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict:
    """Apply instruction-count and character budgets to an instruction listing.

    Returns the kept instructions plus total, returned, and omitted counts and
    the limit that stopped the list (max_instructions or max_chars).
    """
    instr_limit = max(1, min(int(max_instructions), 1000))
    char_limit = max(200, min(int(max_chars), 60000))
    kept: list[dict] = []
    used = 0
    truncated_by: str | None = None
    for item in instructions:
        if len(kept) >= instr_limit:
            truncated_by = "max_instructions"
            break
        piece = json.dumps(item, ensure_ascii=False)
        if used + len(piece) + 2 > char_limit:
            truncated_by = "max_chars"
            break
        kept.append(item)
        used += len(piece) + 2
    total = len(instructions)
    return {
        "instructions": kept,
        "totalInstructions": total,
        "returnedInstructions": len(kept),
        "omittedInstructions": total - len(kept),
        "truncated": truncated_by is not None,
        "truncatedBy": truncated_by,
    }
