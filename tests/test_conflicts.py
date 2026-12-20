"""Tests for the conflict finder across the active load order."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp.conflicts import find_engine_conflicts
from skyrim_modding_mcp.engine import Engine


def _sub(signature: bytes, data: bytes) -> bytes:
    return signature + struct.pack("<H", len(data)) + data


def _record(signature: bytes, form_id: int, subrecords: list[tuple[bytes, bytes]]) -> bytes:
    payload = b"".join(_sub(sig, data) for sig, data in subrecords)
    return (
        struct.pack("<4sIIIHHHH", signature, len(payload), 0, form_id, 0, 0, 0, 0)
        + payload
    )


def _plugin(records: list[bytes], masters: tuple[str, ...] = ("Skyrim.esm",)) -> bytes:
    tes4_data = b"".join(
        _sub(b"MAST", master.encode("utf-8") + b"\x00")
        + _sub(b"DATA", b"\x00" * 8)
        for master in masters
    )
    tes4 = (
        struct.pack("<4sIIIHHHH", b"TES4", len(tes4_data), 0, 0, 0, 0, 0, 0)
        + tes4_data
    )
    if not records:
        return tes4
    blob = b"".join(records)
    group = b"GRUP" + struct.pack("<I", 24 + len(blob)) + b"STAT" + b"\x00" * 12
    return tes4 + group + blob


def _stat_record(
    form_id: int = 0x800,
    editor_id: str = "SharedStat",
    model: str | None = None,
) -> bytes:
    subs: list[tuple[bytes, bytes]] = [
        (b"EDID", editor_id.encode("utf-8") + b"\x00")
    ]
    if model is not None:
        subs.append((b"MODL", model.encode("utf-8") + b"\x00"))
    return _record(b"STAT", form_id, subs)


def _misc_record(form_id: int = 0x801, editor_id: str = "SomeItem") -> bytes:
    return _record(
        b"MISC",
        form_id,
        [(b"EDID", editor_id.encode("utf-8") + b"\x00")],
    )


@pytest.fixture
def make_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Return a factory that builds a configured Engine over synthetic plugins."""
    engines: list[Engine] = []

    def factory(
        plugin_records: dict[str, list[bytes]],
        load_order: list[str] | None = None,
    ) -> Engine:
        monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
        monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
        game_dir = tmp_path / "Skyrim Special Edition"
        data_dir = game_dir / "Data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "Skyrim.esm").write_bytes(_plugin([]))
        for name, records in plugin_records.items():
            (data_dir / name).write_bytes(_plugin(records))
        order = load_order or ["Skyrim.esm", *plugin_records.keys()]
        loadorder_path = tmp_path / "loadorder.txt"
        loadorder_path.write_text("\n".join(order) + "\n", encoding="utf-8")
        engine = Engine()
        engines.append(engine)
        engine.configure(
            game_dir=str(game_dir),
            loadorder_txt=str(loadorder_path),
            wait_seconds=15,
        )
        return engine

    yield factory
    for engine in engines:
        engine.shutdown()


def test_conflict_finder_reports_no_conflicts_for_single_override(make_engine) -> None:
    engine = make_engine(
        {
            "ModA.esp": [_stat_record(model="Clutter\\A.nif")],
            "ModB.esp": [_stat_record(form_id=0x801), _misc_record()],
        }
    )

    result = find_engine_conflicts(engine)

    assert result["ok"] is True
    assert result["count"] == 0
    assert result["totalMatched"] == 0
    assert result["truncated"] is False
    assert result["results"] == []


def test_conflict_finder_reports_two_overrides(make_engine) -> None:
    engine = make_engine(
        {
            "ModA.esp": [_stat_record(model="Clutter\\A.nif")],
            "ModB.esp": [_stat_record(model="Clutter\\B.nif")],
        }
    )

    result = find_engine_conflicts(engine)

    assert result["count"] == 1
    assert result["totalMatched"] == 1
    assert result["truncated"] is False
    item = result["results"][0]
    assert item["refId"] == "0x00000800"
    assert item["objectId"] == "0x000800"
    assert item["signature"] == "STAT"
    assert item["editorId"] == "SharedStat"
    assert item["definitionPlugin"] == "Skyrim.esm"
    assert item["overridingPlugins"] == ["ModA.esp", "ModB.esp"]
    assert item["winningPlugin"] == "ModB.esp"
    assert item["loadIndex"] == 2
    summary = item["changeSummary"]
    assert summary["referencePlugin"] == "ModA.esp"
    assert summary["identical"] is False
    assert summary["counts"]["changed"] == 1
    assert summary["changed"] == [
        {
            "path": "Model FileName",
            "values": {
                "ModA.esp": "Clutter\\A.nif",
                "ModB.esp": "Clutter\\B.nif",
            },
        }
    ]


def test_conflict_finder_reports_three_or_more_overrides(make_engine) -> None:
    engine = make_engine(
        {
            "ModA.esp": [_stat_record(model="Clutter\\A.nif")],
            "ModB.esp": [_stat_record(model="Clutter\\B.nif")],
            "ModC.esp": [_stat_record(model="Clutter\\C.nif")],
        }
    )

    result = find_engine_conflicts(engine)

    assert result["count"] == 1
    item = result["results"][0]
    assert item["overridingPlugins"] == ["ModA.esp", "ModB.esp", "ModC.esp"]
    assert item["winningPlugin"] == "ModC.esp"
    assert item["loadIndex"] == 3
    summary = item["changeSummary"]
    assert summary["referencePlugin"] == "ModA.esp"
    assert summary["counts"]["changed"] == 1
    assert summary["changed"][0]["values"] == {
        "ModA.esp": "Clutter\\A.nif",
        "ModB.esp": "Clutter\\B.nif",
        "ModC.esp": "Clutter\\C.nif",
    }


def test_conflict_finder_winning_plugin_follows_active_load_order(make_engine) -> None:
    engine = make_engine(
        {
            "ModA.esp": [_stat_record(model="Clutter\\A.nif")],
            "ModB.esp": [_stat_record(model="Clutter\\B.nif")],
        },
        load_order=["Skyrim.esm", "ModB.esp", "ModA.esp"],
    )

    result = find_engine_conflicts(engine)

    item = result["results"][0]
    assert item["overridingPlugins"] == ["ModB.esp", "ModA.esp"]
    assert item["winningPlugin"] == "ModA.esp"
    assert item["changeSummary"]["referencePlugin"] == "ModB.esp"


def test_conflict_finder_filters_by_plugin_and_signature(make_engine) -> None:
    engine = make_engine(
        {
            "ModA.esp": [_stat_record(), _misc_record()],
            "ModB.esp": [_stat_record(model="Clutter\\B.nif")],
            "ModC.esp": [_stat_record(model="Clutter\\C.nif"), _misc_record()],
        }
    )

    by_plugin = find_engine_conflicts(engine, plugin="ModB.esp")
    assert by_plugin["count"] == 1
    assert by_plugin["results"][0]["overridingPlugins"] == [
        "ModA.esp",
        "ModB.esp",
        "ModC.esp",
    ]

    by_other_plugin = find_engine_conflicts(engine, plugin="ModA.esp")
    assert by_other_plugin["count"] == 2
    assert {item["signature"] for item in by_other_plugin["results"]} == {
        "STAT",
        "MISC",
    }

    by_signature = find_engine_conflicts(engine, signature="misc")
    assert by_signature["count"] == 1
    assert by_signature["results"][0]["signature"] == "MISC"

    both = find_engine_conflicts(
        engine, plugin="ModB.esp", signature="STAT"
    )
    assert both["count"] == 1

    no_match = find_engine_conflicts(engine, plugin="ModB.esp", signature="MISC")
    assert no_match["count"] == 0
    assert no_match["results"] == []


def test_conflict_finder_bounds_results_with_limit(make_engine) -> None:
    engine = make_engine(
        {
            "ModA.esp": [_stat_record(form_id=0x800), _stat_record(form_id=0x801)],
            "ModB.esp": [_stat_record(form_id=0x800), _stat_record(form_id=0x801)],
        }
    )

    result = find_engine_conflicts(engine, limit=1)

    assert result["count"] == 1
    assert result["totalMatched"] == 2
    assert result["truncated"] is True


def test_conflict_finder_uses_compare_record_for_change_summaries(
    make_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = make_engine(
        {
            "ModA.esp": [_stat_record(model="Clutter\\A.nif")],
            "ModB.esp": [_stat_record(model="Clutter\\B.nif")],
        }
    )
    calls: list[tuple[str, list[str], str | None]] = []
    original = engine.compare_record

    def spy(query, plugins, plugin=None, reference_plugin=None):
        calls.append((str(query), list(plugins), plugin))
        return original(
            query,
            plugins,
            plugin=plugin,
            reference_plugin=reference_plugin,
        )

    monkeypatch.setattr(engine, "compare_record", spy)

    result = engine.find_conflicts()

    assert result["count"] == 1
    assert calls == [("0x000800", ["ModA.esp", "ModB.esp"], "skyrim.esm")]


def test_conflict_finder_truncates_large_field_lists_in_summary(make_engine) -> None:
    def raw_record(prefix: str) -> bytes:
        subs = [
            (b"DATA", f"{prefix}{index}".encode("utf-8"))
            for index in range(8)
        ]
        return _record(b"ZZZZ", 0x800, subs)

    engine = make_engine(
        {
            "ModA.esp": [raw_record("A")],
            "ModB.esp": [raw_record("B")],
        }
    )

    result = find_engine_conflicts(engine)

    summary = result["results"][0]["changeSummary"]
    assert len(summary["changed"]) == 5
    assert summary["truncated"] is True
    assert summary["counts"]["changed"] == 8


def test_server_registers_conflict_finder_tool() -> None:
    from skyrim_modding_mcp import server

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_find_conflicts" in tools
    schema = tools["skyrim_find_conflicts"].input_schema
    assert set(schema.get("required", [])) == set()
    assert {"plugin", "signature", "limit"} <= set(schema["properties"])
