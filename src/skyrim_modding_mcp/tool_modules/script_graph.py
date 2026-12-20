"""Script caller lookup and call graph tool wrappers."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_script_callers(
        ctx: Context[Any],
        function: str | None = None,
        event: str | None = None,
        parent: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Find indexed scripts and functions that call a target function or event.

        function matches a callee function name, with or without a Script. or parent. prefix. Example: function="GetPlayer" matches Game.GetPlayer and function="Game.GetPlayer" matches only that target.
        event matches an event name such as OnInit or OnActivate, with or without a parent. prefix.
        parent restricts caller scripts to one parent class and its indexed subclasses, for example parent="Quest". Use parent alone to list all calls made by matching scripts.
        Each result lists the caller script, parent, state, function, source, callee target, call kind, and call count. Results are bounded by limit and report totalMatched and truncated.
        """
        return call(
            ctx,
            lambda engine: engine.script_callers(
                function=function, event=event, parent=parent, limit=limit
            ),
        )

    @mcp.tool(annotations=READ_ONLY)
    def skyrim_script_call_graph(
        ctx: Context[Any],
        script: str | None = None,
        function: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Return incoming and outgoing call edges for one script or function with call counts.

        script accepts a script name such as Quest or a path such as source\\scripts\\quest.pex. function narrows the graph to one function or event name in that script.
        Pass function alone to build a graph for functions with that name across scripts. A qualified value such as Game.GetPlayer also sets the script target.
        Incoming edges list caller script, parent, state, function, callee, call kind, source, and count. Outgoing edges list callee, call kind, and count.
        Static calls match their qualified script name, parent calls match the caller's direct parent, and unqualified method calls match functions defined by the target script. Both lists are bounded by limit.
        """
        return call(
            ctx,
            lambda engine: engine.script_call_graph(
                script=script, function=function, limit=limit
            ),
        )
