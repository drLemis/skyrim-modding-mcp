"""Unit tests for indexed Papyrus caller lookup and call graph tools."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import script_graph
from skyrim_modding_mcp.engine import Engine, EngineError
from skyrim_modding_mcp.index import Store
from skyrim_modding_mcp.script_graph import (
    ScriptGraphError,
    call_graph,
    collect_call_sites,
    find_callers,
    parse_call_target,
)


def _add_script(
    conn,
    name: str,
    *,
    parent: str = "",
    source_key: str = "archive:base.ba2",
    source_display: str = "Base.ba2",
    is_loose: int = 0,
    path: str | None = None,
    functions: list[tuple[str, str, list[str]]] | None = None,
) -> int:
    rel_path = path or f"scripts/{name.lower()}.pex"
    cur = conn.execute(
        "INSERT INTO pex_scripts(source_key, path, script_name, source_display, "
        "is_loose, parent, function_count) VALUES(?, ?, ?, ?, ?, ?, ?)",
        (
            source_key,
            rel_path,
            name,
            source_display,
            int(is_loose),
            parent,
            len(functions or []),
        ),
    )
    script_id = int(cur.lastrowid)
    for function_name, state, calls in functions or []:
        conn.execute(
            "INSERT INTO pex_functions(script_id, name, state, calls) "
            "VALUES(?, ?, ?, ?)",
            (script_id, function_name, state, json.dumps(calls)),
        )
    return script_id


@pytest.fixture()
def store(tmp_path: Path):
    db = Store(tmp_path / "index.sqlite3")
    try:
        yield db
    finally:
        db.close()


def test_parse_call_target_classifies_method_static_and_parent() -> None:
    assert parse_call_target("SetValue") == {
        "callee": "SetValue",
        "kind": "method",
        "script": None,
        "function": "SetValue",
    }
    assert parse_call_target("Game.GetPlayer") == {
        "callee": "Game.GetPlayer",
        "kind": "static",
        "script": "Game",
        "function": "GetPlayer",
    }
    assert parse_call_target("parent.OnInit") == {
        "callee": "parent.OnInit",
        "kind": "parent",
        "script": "parent",
        "function": "OnInit",
    }


def test_find_callers_method_calls_and_no_callers(store: Store) -> None:
    conn = store.conn
    _add_script(
        conn,
        "MyScript",
        parent="Quest",
        functions=[
            ("OnInit", "", ["SetValue", "SetValue", "Game.GetPlayer"]),
        ],
    )
    _add_script(
        conn,
        "StateScript",
        parent="Quest",
        functions=[("OnThing", "Busy", ["SetValue"])],
    )

    result = find_callers(conn, function="SetValue")

    assert result["ok"] is True
    assert result["count"] == 2
    assert result["totalMatched"] == 2
    assert result["truncated"] is False
    assert result["results"] == [
        {
            "script": "MyScript",
            "parent": "Quest",
            "source": "Base.ba2",
            "state": "",
            "function": "OnInit",
            "callee": "SetValue",
            "callKind": "method",
            "count": 2,
        },
        {
            "script": "StateScript",
            "parent": "Quest",
            "source": "Base.ba2",
            "state": "Busy",
            "function": "OnThing",
            "callee": "SetValue",
            "callKind": "method",
            "count": 1,
        },
    ]

    missing = find_callers(conn, function="NoSuchFunction")
    assert missing["ok"] is True
    assert missing["count"] == 0
    assert missing["totalMatched"] == 0
    assert missing["results"] == []
    assert "hint" in missing


def test_find_callers_static_calls_events_and_multiple_callers(
    store: Store,
) -> None:
    conn = store.conn
    _add_script(
        conn,
        "CallerA",
        parent="ObjectReference",
        functions=[
            ("OnInit", "", ["Game.GetPlayer", "parent.OnInit", "Utility.Wait"]),
        ],
    )
    _add_script(
        conn,
        "CallerB",
        parent="Quest",
        functions=[("Run", "", ["Game.GetPlayer"])],
    )

    by_function = find_callers(conn, function="GetPlayer")
    assert [row["script"] for row in by_function["results"]] == [
        "CallerA",
        "CallerB",
    ]
    assert {
        (row["callee"], row["callKind"], row["count"])
        for row in by_function["results"]
    } == {("Game.GetPlayer", "static", 1)}

    qualified = find_callers(conn, function="Game.GetPlayer")
    assert qualified["totalMatched"] == 2
    wait = find_callers(conn, function="Wait")
    assert [row["callee"] for row in wait["results"]] == ["Utility.Wait"]

    events = find_callers(conn, event="OnInit")
    assert events["count"] == 1
    assert events["results"][0]["callee"] == "parent.OnInit"
    assert events["results"][0]["callKind"] == "parent"


def test_find_callers_parent_filter_includes_subclasses(store: Store) -> None:
    conn = store.conn
    _add_script(
        conn,
        "ChildQuest",
        parent="QuestBase",
        functions=[("OnInit", "", ["SetValue"])],
    )
    _add_script(
        conn,
        "GrandChild",
        parent="ChildQuest",
        functions=[("Run", "", ["SetValue"])],
    )
    _add_script(
        conn,
        "OtherScript",
        parent="ObjectReference",
        functions=[("OnInit", "", ["SetValue"])],
    )

    filtered = find_callers(conn, function="SetValue", parent="QuestBase")
    assert [row["script"] for row in filtered["results"]] == [
        "ChildQuest",
        "GrandChild",
    ]

    by_parent_only = find_callers(conn, parent="QuestBase")
    assert {row["script"] for row in by_parent_only["results"]} == {
        "ChildQuest",
        "GrandChild",
    }


def test_find_callers_spans_archives_and_uses_winning_source(
    store: Store,
) -> None:
    conn = store.conn
    _add_script(
        conn,
        "SharedCaller",
        source_key="archive:a.bsa",
        source_display="A.bsa",
        path="scripts/sharedcaller.pex",
        functions=[("Run", "", ["Target"])],
    )
    _add_script(
        conn,
        "ArchiveOnlyCaller",
        source_key="archive:b.ba2",
        source_display="B.ba2",
        path="scripts/archiveonlycaller.pex",
        functions=[("Run", "", ["Target"])],
    )
    _add_script(
        conn,
        "SharedCaller",
        source_key="loose",
        source_display="loose",
        is_loose=1,
        path="scripts/sharedcaller.pex",
        functions=[("Run", "", ["LooseTarget"])],
    )

    target = find_callers(conn, function="Target")
    assert [row["script"] for row in target["results"]] == [
        "ArchiveOnlyCaller"
    ]
    assert target["results"][0]["source"] == "B.ba2"

    loose = find_callers(conn, function="LooseTarget")
    assert loose["results"] == [
        {
            "script": "SharedCaller",
            "parent": "",
            "source": "loose",
            "state": "",
            "function": "Run",
            "callee": "LooseTarget",
            "callKind": "method",
            "count": 1,
        }
    ]


def test_call_graph_returns_incoming_and_outgoing_counts(store: Store) -> None:
    conn = store.conn
    _add_script(
        conn,
        "MyScript",
        parent="Quest",
        functions=[
            (
                "OnInit",
                "",
                ["Game.GetPlayer", "Game.GetPlayer", "SetValue"],
            ),
            ("Wait", "Busy", ["SetValue", "SetValue"]),
        ],
    )
    _add_script(
        conn,
        "CallerA",
        parent="ObjectReference",
        functions=[("Run", "", ["MyScript.OnInit"])],
    )
    _add_script(
        conn,
        "Child",
        parent="MyScript",
        functions=[("OnInit", "", ["parent.OnInit"])],
    )
    _add_script(conn, "Lonely", functions=[("OnInit", "", [])])

    graph = call_graph(conn, script="MyScript")

    assert graph["ok"] is True
    assert graph["script"] == "MyScript"
    assert graph["parent"] == "Quest"
    assert graph["incomingTotal"] == 2
    assert graph["outgoingTotal"] == 2
    assert graph["truncated"] is False
    assert {row["script"] for row in graph["incoming"]} == {
        "CallerA",
        "Child",
    }
    outgoing = {row["callee"]: row for row in graph["outgoing"]}
    assert outgoing["Game.GetPlayer"]["count"] == 2
    assert outgoing["Game.GetPlayer"]["callKind"] == "static"
    assert outgoing["SetValue"]["count"] == 3
    assert outgoing["SetValue"]["callKind"] == "method"

    function_graph = call_graph(
        conn, script="MyScript", function="OnInit"
    )
    assert function_graph["function"] == "OnInit"
    assert function_graph["incomingTotal"] == 2
    outgoing_fn = {
        row["callee"]: row["count"] for row in function_graph["outgoing"]
    }
    assert outgoing_fn == {"Game.GetPlayer": 2, "SetValue": 1}

    lonely = call_graph(conn, script="Lonely")
    assert lonely["incoming"] == []
    assert lonely["outgoing"] == []
    assert lonely["incomingTotal"] == 0
    assert lonely["outgoingTotal"] == 0


def test_call_graph_function_target_across_scripts_and_limit(
    store: Store,
) -> None:
    conn = store.conn
    _add_script(
        conn,
        "Target",
        functions=[("Run", "", ["A.Callee", "B.Callee", "C.Callee"])],
    )
    _add_script(conn, "Caller", functions=[("Go", "", ["Target.Run"])])

    by_function = call_graph(conn, function="Run")
    assert by_function["function"] == "Run"
    assert [row["callee"] for row in by_function["outgoing"]] == [
        "A.Callee",
        "B.Callee",
        "C.Callee",
    ]
    assert [row["script"] for row in by_function["incoming"]] == ["Caller"]

    limited = call_graph(conn, script="Target", limit=2)
    assert len(limited["outgoing"]) == 2
    assert limited["outgoingTotal"] == 3
    assert limited["truncated"] is True

    qualified = call_graph(conn, function="Target.Run")
    assert qualified["script"] == "Target"
    assert qualified["function"] == "Run"


def test_call_graph_rejects_missing_or_empty_target(store: Store) -> None:
    conn = store.conn
    _add_script(conn, "QuestScript", functions=[("Run", "", [])])

    with pytest.raises(ScriptGraphError) as missing:
        call_graph(conn, script="QuestSctipt")
    assert "QuestScript" in missing.value.suggestions

    with pytest.raises(ScriptGraphError):
        call_graph(conn, script="QuestScript", function="Missing")
    with pytest.raises(ScriptGraphError):
        call_graph(conn)
    with pytest.raises(ScriptGraphError):
        find_callers(conn)


def test_collect_call_sites_returns_bare_calls(store: Store) -> None:
    conn = store.conn
    _add_script(
        conn,
        "SiteScript",
        functions=[("One", "", ["Method", "Script.Static"])],
    )
    sites = collect_call_sites(conn)
    assert [(site["function"], site["callee"]) for site in sites] == [
        ("One", "Method"),
        ("One", "Script.Static"),
    ]


def test_engine_script_graph_methods_use_indexed_pex_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
    data = tmp_path / "Data"
    data.mkdir()
    engine = Engine()
    engine.cfg.data_dir = str(data)
    try:
        conn = engine._db().conn
        _add_script(
            conn,
            "Target",
            functions=[("Run", "", ["Game.GetPlayer"])],
        )
        _add_script(
            conn,
            "Caller",
            source_key="archive:mod.bsa",
            source_display="Mod.bsa",
            functions=[("OnInit", "", ["Target.Run"])],
        )

        callers = engine.script_callers(function="Run")
        assert [row["script"] for row in callers["results"]] == ["Caller"]

        graph = engine.script_call_graph(script="Target")
        assert [row["script"] for row in graph["incoming"]] == ["Caller"]
        assert graph["outgoing"][0]["callee"] == "Game.GetPlayer"

        with pytest.raises(EngineError) as exc_info:
            engine.script_call_graph(script="NoSuchScript")
        assert "No compiled script" in str(exc_info.value)
    finally:
        engine.shutdown()


def test_tool_module_registers_caller_and_graph_tools() -> None:
    from skyrim_modding_mcp.tool_modules import script_graph as tool_module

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
    assert mcp.names == [
        "skyrim_script_callers",
        "skyrim_script_call_graph",
    ]
    assert script_graph.DEFAULT_LIMIT == 50
