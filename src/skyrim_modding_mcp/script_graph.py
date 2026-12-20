"""Reusable Papyrus caller lookup and call graph queries.

The helpers in this module read the indexed ``pex_scripts`` and
``pex_functions`` tables. They do not open plugin or archive files, and they
work for every script source that the index reconciled, including loose files
and all active archives.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from typing import Any

DEFAULT_LIMIT = 50
MAX_LIMIT = 100


class ScriptGraphError(ValueError):
    """User-facing error from a caller lookup or call graph request."""

    def __init__(self, message: str, suggestions: list[str] | None = None) -> None:
        super().__init__(message)
        self.suggestions = list(suggestions or [])


def _script_name_key(value: str) -> str:
    """Return a lowercase script base name without directories or extension."""
    text = str(value).strip().strip('"').replace("\\", "/").lower()
    if text.startswith("data/"):
        text = text[5:]
    base = text.rsplit("/", 1)[-1]
    for suffix in (".pex", ".psc"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base.strip()


def parse_call_target(callee: str) -> dict[str, str | None]:
    """Split one indexed call target into its kind, script, and function.

    Skyrim PEX stores method calls as a bare function name, static calls as
    ``Script.Function``, and parent calls as ``parent.Function``.
    """
    text = str(callee).strip()
    if "." in text:
        script, function = text.rsplit(".", 1)
        kind = "parent" if script.strip().lower() == "parent" else "static"
        return {
            "callee": text,
            "kind": kind,
            "script": script.strip() or None,
            "function": function.strip(),
        }
    return {
        "callee": text,
        "kind": "method",
        "script": None,
        "function": text,
    }


def _default_pick_row(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Pick one script copy: loose first, then path and id order."""

    def key(row: dict[str, Any]) -> tuple[int, str, str, int]:
        return (
            0 if int(row.get("is_loose") or 0) else 1,
            str(row.get("source_display") or "").lower(),
            str(row.get("path") or "").lower(),
            int(row.get("id") or 0),
        )

    return min(rows, key=key)


def select_script_rows(
    conn: Any,
    pick_row: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return one winning script row per script name across all sources."""
    rows = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM pex_scripts ORDER BY script_name COLLATE NOCASE, id"
        )
    ]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = str(row.get("script_name") or "").lower()
        grouped.setdefault(key, []).append(row)
    chooser = pick_row or _default_pick_row
    chosen = [chooser(group) for group in grouped.values() if group]
    chosen.sort(
        key=lambda row: (
            str(row.get("script_name") or "").lower(),
            int(row.get("id") or 0),
        )
    )
    return chosen


def _function_rows(conn: Any, script_id: int) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT rowid, * FROM pex_functions WHERE script_id = ? ORDER BY rowid",
            (script_id,),
        )
    ]


def _parse_calls(raw: Any) -> list[str]:
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if isinstance(raw, str):
        try:
            value = json.loads(raw or "[]")
        except ValueError:
            return []
    elif isinstance(raw, list):
        value = raw
    else:
        return []
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def collect_call_sites(
    conn: Any,
    pick_row: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return every indexed call site from the winning copy of each script.

    Each site has caller ``script``, ``parent``, ``source``, ``state``,
    ``function``, and the stored ``callee`` target.
    """
    sites: list[dict[str, Any]] = []
    for row in select_script_rows(conn, pick_row=pick_row):
        script_name = str(row.get("script_name") or "")
        parent = str(row.get("parent") or "")
        source = (
            "loose"
            if int(row.get("is_loose") or 0)
            else str(row.get("source_display") or "")
        )
        for function in _function_rows(conn, int(row["id"])):
            state = str(function.get("state") or "")
            function_name = str(function.get("name") or "")
            for callee in _parse_calls(function.get("calls", "[]")):
                sites.append(
                    {
                        "script": script_name,
                        "parent": parent,
                        "source": source,
                        "state": state,
                        "function": function_name,
                        "callee": callee,
                    }
                )
    return sites


def _callee_matches(callee: str, term: str) -> bool:
    query = term.strip().lower()
    if not query:
        return True
    callee_low = callee.strip().lower()
    if "." in query:
        return callee_low == query
    return str(parse_call_target(callee)["function"] or "").lower() == query


def _ancestors(parent: str, parents_by_script: dict[str, str]) -> set[str]:
    seen: set[str] = set()
    current = parent.strip().lower()
    while current and current not in seen:
        seen.add(current)
        current = parents_by_script.get(current, "")
    return seen


def _matches_parent(
    caller_parent: str,
    target_parent: str,
    parents_by_script: dict[str, str],
) -> bool:
    wanted = _script_name_key(target_parent)
    if not wanted:
        return True
    return wanted in _ancestors(caller_parent, parents_by_script)


def _cap_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = DEFAULT_LIMIT
    return max(1, min(value, MAX_LIMIT))


def find_callers(
    conn: Any,
    function: str | None = None,
    event: str | None = None,
    parent: str | None = None,
    limit: int = DEFAULT_LIMIT,
    pick_row: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Find indexed functions that call a target function or event.

    ``function`` and ``event`` match a callee function name, with or without a
    ``Script.`` or ``parent.`` prefix. ``parent`` restricts caller scripts to
    one parent class and its indexed subclasses. Providing only ``parent``
    lists all calls made by matching scripts.
    """
    fn_term = str(function).strip() if function is not None else ""
    ev_term = str(event).strip() if event is not None else ""
    par_term = str(parent).strip() if parent is not None else ""
    if not (fn_term or ev_term or par_term):
        raise ScriptGraphError(
            "Provide function, event, or parent to find callers."
        )
    if fn_term and ev_term and fn_term.lower() != ev_term.lower():
        raise ScriptGraphError("Pass function or event, not both.")

    chosen = select_script_rows(conn, pick_row=pick_row)
    parents_by_script = {
        str(row.get("script_name") or "").strip().lower(): str(
            row.get("parent") or ""
        ).strip().lower()
        for row in chosen
    }
    sites = collect_call_sites(conn, pick_row=pick_row)

    target = fn_term or ev_term
    aggregated: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    counts: Counter[tuple[str, str, str, str]] = Counter()
    for site in sites:
        if target and not _callee_matches(str(site["callee"]), target):
            continue
        if par_term and not _matches_parent(
            str(site["parent"]), par_term, parents_by_script
        ):
            continue
        key = (
            str(site["script"]).lower(),
            str(site["state"]).lower(),
            str(site["function"]).lower(),
            str(site["callee"]).lower(),
        )
        counts[key] += 1
        if key not in aggregated:
            parsed = parse_call_target(str(site["callee"]))
            aggregated[key] = {
                "script": str(site["script"]),
                "parent": str(site["parent"]),
                "source": str(site["source"]),
                "state": str(site["state"]),
                "function": str(site["function"]),
                "callee": str(site["callee"]),
                "callKind": parsed["kind"],
                "count": 0,
            }
    rows = []
    for key in sorted(aggregated):
        item = aggregated[key]
        item["count"] = counts[key]
        rows.append(item)

    cap = _cap_limit(limit)
    selected = rows[:cap]
    out: dict[str, Any] = {
        "ok": True,
        "count": len(selected),
        "totalMatched": len(rows),
        "truncated": len(rows) > cap,
        "results": selected,
    }
    if not rows:
        total_scripts = int(
            conn.execute("SELECT COUNT(*) AS n FROM pex_scripts").fetchone()[0]
        )
        if total_scripts == 0:
            out["hint"] = (
                "The compiled script index is empty. The index may still be "
                "building; call skyrim_status to check indexing."
            )
        else:
            out["hint"] = (
                "No caller matched the filter. Check the function or event name, "
                "or pass a parent class filter without a target to list its calls."
            )
    return out


def _resolve_script(
    chosen: list[dict[str, Any]], script: str
) -> dict[str, Any]:
    text = str(script).strip().strip('"')
    raw_path = text.replace("\\", "/").lower()
    if raw_path.startswith("data/"):
        raw_path = raw_path[5:]
    name_key = _script_name_key(text)
    matches = [
        row
        for row in chosen
        if str(row.get("script_name") or "").lower() == name_key
    ]
    if "/" in raw_path and matches:
        stem = raw_path
        for suffix in (".pex", ".psc"):
            if stem.endswith(suffix):
                stem = stem[: -len(suffix)]
                break
        path_matches = [
            row
            for row in matches
            if str(row.get("path") or "").rsplit(".", 1)[0].lower() == stem
        ]
        if path_matches:
            matches = path_matches
    if matches:
        return matches[0]
    suggestions = sorted(
        {
            str(row.get("script_name") or "")
            for row in chosen
            if name_key in str(row.get("script_name") or "").lower()
        },
        key=lambda name: (len(name), name.lower()),
    )[:6]
    if not suggestions:
        suggestions = [str(row.get("script_name") or "") for row in chosen[:6]]
    raise ScriptGraphError(
        f"No compiled script named '{text}' is indexed.", suggestions
    )


def call_graph(
    conn: Any,
    script: str | None = None,
    function: str | None = None,
    limit: int = DEFAULT_LIMIT,
    pick_row: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return incoming and outgoing call edges for one script or function.

    Incoming edges group call sites by caller script, state, function, and
    callee. Outgoing edges group call sites by callee. Every edge carries its
    occurrence count. Static calls match their qualified script name, parent
    calls match the caller's direct parent, and unqualified method calls match
    functions defined by the target script.
    """
    script_arg = str(script).strip() if script is not None else ""
    function_arg = str(function).strip() if function is not None else ""
    if not script_arg and not function_arg:
        raise ScriptGraphError("Pass script or function for the call graph.")
    if not script_arg and "." in function_arg:
        left, right = function_arg.rsplit(".", 1)
        if left.strip().lower() != "parent" and left.strip() and right.strip():
            script_arg = left.strip()
            function_arg = right.strip()

    chosen = select_script_rows(conn, pick_row=pick_row)
    sites = collect_call_sites(conn, pick_row=pick_row)
    target_row: dict[str, Any] | None = None
    target_function_key = ""
    target_function_display = ""
    script_functions: list[dict[str, Any]] = []
    if script_arg:
        target_row = _resolve_script(chosen, script_arg)
        script_functions = _function_rows(conn, int(target_row["id"]))
        if function_arg:
            matches = [
                fn
                for fn in script_functions
                if str(fn.get("name") or "").lower() == function_arg.lower()
            ]
            if not matches:
                names = sorted(
                    {str(fn.get("name") or "") for fn in script_functions},
                    key=lambda name: (len(name), name.lower()),
                )
                raise ScriptGraphError(
                    f"Script '{target_row.get('script_name')}' has no function or "
                    f"event named '{function_arg}'.",
                    names[:20],
                )
            target_function_key = function_arg.lower()
            target_function_display = str(matches[0].get("name") or function_arg)
    else:
        target_function_key = function_arg.lower()
        target_function_display = function_arg

    script_low = (
        str(target_row.get("script_name") or "").strip().lower()
        if target_row is not None
        else ""
    )
    defined_functions = {
        str(fn.get("name") or "").strip().lower() for fn in script_functions
    }

    incoming: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    incoming_counts: Counter[tuple[str, str, str, str]] = Counter()
    outgoing: dict[str, dict[str, Any]] = {}
    outgoing_counts: Counter[str] = Counter()

    for site in sites:
        parsed = parse_call_target(str(site["callee"]))
        callee_kind = str(parsed["kind"] or "")
        callee_script = str(parsed["script"] or "").strip().lower()
        callee_function = str(parsed["function"] or "").strip().lower()
        caller_script = str(site["script"]).strip().lower()
        caller_function = str(site["function"]).strip().lower()

        # Incoming edges point to the requested script and/or function.
        incoming_match = False
        if target_row is not None:
            if target_function_key and callee_function != target_function_key:
                incoming_match = False
            elif callee_kind == "static":
                incoming_match = callee_script == script_low
            elif callee_kind == "parent":
                incoming_match = (
                    str(site["parent"]).strip().lower() == script_low
                )
            else:
                incoming_match = bool(
                    target_function_key
                    or callee_function in defined_functions
                )
        else:
            incoming_match = callee_function == target_function_key
        if incoming_match:
            key = (
                caller_script,
                str(site["state"]).lower(),
                caller_function,
                str(site["callee"]).lower(),
            )
            incoming_counts[key] += 1
            if key not in incoming:
                incoming[key] = {
                    "script": str(site["script"]),
                    "parent": str(site["parent"]),
                    "source": str(site["source"]),
                    "state": str(site["state"]),
                    "function": str(site["function"]),
                    "callee": str(site["callee"]),
                    "callKind": callee_kind,
                    "count": 0,
                }

        # Outgoing edges leave the requested script and/or function.
        outgoing_match = False
        if target_row is not None:
            outgoing_match = caller_script == script_low and (
                not target_function_key or caller_function == target_function_key
            )
        else:
            outgoing_match = caller_function == target_function_key
        if outgoing_match:
            callee_key = str(site["callee"]).lower()
            outgoing_counts[callee_key] += 1
            if callee_key not in outgoing:
                outgoing[callee_key] = {
                    "callee": str(site["callee"]),
                    "callKind": callee_kind,
                    "count": 0,
                }

    incoming_rows = []
    for key in sorted(incoming):
        item = incoming[key]
        item["count"] = incoming_counts[key]
        incoming_rows.append(item)
    outgoing_rows = []
    for key in sorted(
        outgoing, key=lambda item: (-outgoing_counts[item], item)
    ):
        item = outgoing[key]
        item["count"] = outgoing_counts[key]
        outgoing_rows.append(item)

    cap = _cap_limit(limit)
    incoming_selected = incoming_rows[:cap]
    outgoing_selected = outgoing_rows[:cap]
    out: dict[str, Any] = {
        "ok": True,
        "incoming": incoming_selected,
        "outgoing": outgoing_selected,
        "incomingTotal": len(incoming_rows),
        "outgoingTotal": len(outgoing_rows),
        "truncated": len(incoming_rows) > cap or len(outgoing_rows) > cap,
    }
    if target_row is not None:
        out["script"] = str(target_row.get("script_name") or "")
        if target_row.get("parent"):
            out["parent"] = str(target_row["parent"])
        if target_function_display:
            out["function"] = target_function_display
    else:
        out["function"] = target_function_display
    return out
