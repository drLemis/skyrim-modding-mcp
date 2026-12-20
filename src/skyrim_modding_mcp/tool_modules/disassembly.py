"""Papyrus bytecode disassembly tool."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_script_disassemble(
        ctx: Context,
        script: str,
        function: str,
        state: str | None = None,
        archive: str | None = None,
        max_instructions: int = 200,
        max_chars: int = 16000,
    ) -> dict[str, Any]:
        """Return a bounded instruction listing for one function in a compiled Papyrus script.

        script accepts a script name such as "Quest" or a path such as source\\scripts\\quest.pex.
        function is the exact function name, matched without case.
        state selects one script state; omit it to prefer the default state. State "" also selects the default state.
        Each instruction lists index, opcode, typed operands, literals, and the debug source line when available. Operands carry type and value. Literals hold the non-identifier operand values.
        Output stops at max_instructions and max_chars. truncated is true when instructions are omitted, with truncatedBy and omittedInstructions.
        Invalid script, state, or function names return an error with suggestions.
        """
        return call(
            ctx,
            lambda engine: engine.script_disassemble(
                script,
                function,
                state=state,
                archive=archive,
                max_instructions=max_instructions,
                max_chars=max_chars,
            ),
        )
