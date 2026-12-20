"""Tests for override comparison across plugin copies of one record."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp.compare import (
    compare_engine_record,
    compare_record_fields,
    flatten_record_fields,
)
from skyrim_modding_mcp.engine import Engine, EngineError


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


def test_compare_identical_records() -> None:
    fields_a = [
        {"name": "Editor ID", "value": "SharedStat"},
        {"name": "Model FileName", "value": "Clutter\\A.nif"},
    ]
    fields_b = [
        {"name": "Editor ID", "value": "SharedStat"},
        {"name": "Model FileName", "value": "Clutter\\A.nif"},
    ]

    result = compare_record_fields({"ModA.esp": fields_a, "ModB.esp": fields_b})

    assert result["added"] == []
    assert result["removed"] == []
    assert result["changed"] == []
    assert result["identical"] is True
    assert result["counts"] == {"added": 0, "removed": 0, "changed": 0, "total": 0}
    assert result["referencePlugin"] == "ModA.esp"


def test_compare_added_field_reports_values_from_each_plugin() -> None:
    fields_a = [{"name": "Editor ID", "value": "SharedStat"}]
    fields_b = [
        {"name": "Editor ID", "value": "SharedStat"},
        {"name": "Model FileName", "value": "Clutter\\B.nif"},
    ]

    result = compare_record_fields({"ModA.esp": fields_a, "ModB.esp": fields_b})

    assert result["added"] == [
        {
            "path": "Model FileName",
            "values": {"ModA.esp": None, "ModB.esp": "Clutter\\B.nif"},
            "missing": ["ModA.esp"],
        }
    ]
    assert result["removed"] == []
    assert result["changed"] == []
    assert result["identical"] is False


def test_compare_removed_field_reports_values_from_each_plugin() -> None:
    fields_a = [
        {"name": "Editor ID", "value": "SharedStat"},
        {"name": "Model FileName", "value": "Clutter\\A.nif"},
    ]
    fields_b = [{"name": "Editor ID", "value": "SharedStat"}]

    result = compare_record_fields({"ModA.esp": fields_a, "ModB.esp": fields_b})

    assert result["removed"] == [
        {
            "path": "Model FileName",
            "values": {"ModA.esp": "Clutter\\A.nif", "ModB.esp": None},
            "missing": ["ModB.esp"],
        }
    ]
    assert result["added"] == []
    assert result["changed"] == []


def test_compare_changed_value_reports_values_from_each_plugin() -> None:
    fields_a = [
        {"name": "Editor ID", "value": "SharedStat"},
        {"name": "Model FileName", "value": "Clutter\\A.nif"},
    ]
    fields_b = [
        {"name": "Editor ID", "value": "SharedStat"},
        {"name": "Model FileName", "value": "Clutter\\B.nif"},
    ]

    result = compare_record_fields({"ModA.esp": fields_a, "ModB.esp": fields_b})

    assert result["changed"] == [
        {
            "path": "Model FileName",
            "values": {
                "ModA.esp": "Clutter\\A.nif",
                "ModB.esp": "Clutter\\B.nif",
            },
        }
    ]
    assert result["added"] == []
    assert result["removed"] == []


def test_compare_flattens_nested_field_paths() -> None:
    fields_a = [
        {
            "name": "Visual Data",
            "value": {
                "Shallow Color": {"Red": 10, "Green": 20},
                "Linear Velocity": {"X": 0.1, "Y": 0.2},
            },
        }
    ]
    fields_b = [
        {
            "name": "Visual Data",
            "value": {
                "Shallow Color": {"Red": 12, "Green": 20},
                "Linear Velocity": {"X": 0.1, "Y": 0.2},
                "Fog": "Mist",
            },
        }
    ]

    flat = flatten_record_fields(fields_a)
    assert flat == {
        "Visual Data / Shallow Color / Red": 10,
        "Visual Data / Shallow Color / Green": 20,
        "Visual Data / Linear Velocity / X": 0.1,
        "Visual Data / Linear Velocity / Y": 0.2,
    }

    result = compare_record_fields({"ModA.esp": fields_a, "ModB.esp": fields_b})

    assert result["changed"] == [
        {
            "path": "Visual Data / Shallow Color / Red",
            "values": {"ModA.esp": 10, "ModB.esp": 12},
        }
    ]
    assert result["added"] == [
        {
            "path": "Visual Data / Fog",
            "values": {"ModA.esp": None, "ModB.esp": "Mist"},
            "missing": ["ModA.esp"],
        }
    ]


def test_compare_three_plugins_groups_differences(make_engine) -> None:
    fields_a = [
        {"name": "Editor ID", "value": "Shared"},
        {"name": "Model FileName", "value": "Clutter\\A.nif"},
    ]
    fields_b = [
        {"name": "Editor ID", "value": "Shared"},
        {"name": "Model FileName", "value": "Clutter\\B.nif"},
    ]
    fields_c = [
        {"name": "Editor ID", "value": "Shared"},
        {"name": "Extra", "value": 1},
    ]

    result = compare_record_fields(
        {"A.esp": fields_a, "B.esp": fields_b, "C.esp": fields_c}
    )

    assert [item["path"] for item in result["removed"]] == ["Model FileName"]
    assert result["removed"][0]["values"] == {
        "A.esp": "Clutter\\A.nif",
        "B.esp": "Clutter\\B.nif",
        "C.esp": None,
    }
    assert result["removed"][0]["missing"] == ["C.esp"]
    assert [item["path"] for item in result["added"]] == ["Extra"]
    assert result["added"][0]["values"] == {
        "A.esp": None,
        "B.esp": None,
        "C.esp": 1,
    }
    assert result["added"][0]["missing"] == ["A.esp", "B.esp"]
    assert result["changed"] == []


def test_compare_reference_plugin_can_be_selected() -> None:
    fields_a = [{"name": "Editor ID", "value": "A"}]
    fields_b = [{"name": "Editor ID", "value": "B"}]

    result = compare_record_fields(
        {"ModA.esp": fields_a, "ModB.esp": fields_b},
        reference_plugin="ModB.esp",
    )

    assert result["referencePlugin"] == "ModB.esp"
    assert result["changed"][0]["values"] == {"ModA.esp": "A", "ModB.esp": "B"}


def test_engine_compare_record_reports_changed_fields_and_winner(make_engine) -> None:
    engine = make_engine(
        {
            "ModA.esp": [_stat_record(model="Clutter\\A.nif")],
            "ModB.esp": [_stat_record(model="Clutter\\B.nif")],
        }
    )

    result = compare_engine_record(
        engine, "0x00000800", ["ModA.esp", "ModB.esp"]
    )

    assert result["ok"] is True
    assert result["query"] == "0x00000800"
    assert result["signature"] == "STAT"
    assert result["editorId"] == "SharedStat"
    assert result["winningPlugin"] == "ModB.esp"
    assert result["loadIndex"] == 2
    assert result["referencePlugin"] == "ModA.esp"
    assert result["added"] == []
    assert result["removed"] == []
    assert result["changed"] == [
        {
            "path": "Model FileName",
            "values": {
                "ModA.esp": "Clutter\\A.nif",
                "ModB.esp": "Clutter\\B.nif",
            },
        }
    ]
    assert result["plugins"] == [
        {
            "plugin": "ModA.esp",
            "loadIndex": 1,
            "schemaDecoded": True,
            "fieldCount": 2,
            "winning": False,
        },
        {
            "plugin": "ModB.esp",
            "loadIndex": 2,
            "schemaDecoded": True,
            "fieldCount": 2,
            "winning": True,
        },
    ]


def test_engine_compare_record_added_and_removed_fields(make_engine) -> None:
    engine = make_engine(
        {
            "ModA.esp": [_stat_record(model=None)],
            "ModB.esp": [_stat_record(model="Clutter\\B.nif")],
        }
    )

    added = compare_engine_record(engine, "0x00000800", ["ModA.esp", "ModB.esp"])
    assert added["added"] == [
        {
            "path": "Model FileName",
            "values": {"ModA.esp": None, "ModB.esp": "Clutter\\B.nif"},
            "missing": ["ModA.esp"],
        }
    ]
    assert added["removed"] == []

    removed = compare_engine_record(engine, "0x00000800", ["ModB.esp", "ModA.esp"])
    assert removed["removed"] == [
        {
            "path": "Model FileName",
            "values": {"ModB.esp": "Clutter\\B.nif", "ModA.esp": None},
            "missing": ["ModA.esp"],
        }
    ]
    assert removed["added"] == []
    assert removed["winningPlugin"] == "ModB.esp"


def test_engine_compare_record_identical_copies(make_engine) -> None:
    engine = make_engine(
        {
            "ModA.esp": [_stat_record(model="Clutter\\Same.nif")],
            "ModB.esp": [_stat_record(model="Clutter\\Same.nif")],
        }
    )

    result = compare_engine_record(engine, "0x00000800", ["ModA.esp", "ModB.esp"])

    assert result["identical"] is True
    assert result["added"] == []
    assert result["removed"] == []
    assert result["changed"] == []
    assert result["counts"]["total"] == 0
    assert result["winningPlugin"] == "ModB.esp"


def test_engine_compare_record_winner_follows_active_load_order(make_engine) -> None:
    engine = make_engine(
        {
            "ModA.esp": [_stat_record(model="Clutter\\A.nif")],
            "ModB.esp": [_stat_record(model="Clutter\\B.nif")],
        },
        load_order=["Skyrim.esm", "ModB.esp", "ModA.esp"],
    )

    result = compare_engine_record(engine, "0x00000800", ["ModB.esp", "ModA.esp"])

    assert result["winningPlugin"] == "ModA.esp"
    assert result["loadIndex"] == 2
    assert [item["winning"] for item in result["plugins"]] == [False, True]

    via_engine = engine.compare_record(
        "0x00000800",
        ["ModB.esp", "ModA.esp"],
        reference_plugin="ModA.esp",
    )
    assert via_engine["referencePlugin"] == "ModA.esp"
    assert via_engine["changed"][0]["path"] == "Model FileName"


def test_engine_compare_record_validates_plugin_input(make_engine) -> None:
    engine = make_engine({"ModA.esp": [_stat_record()], "ModB.esp": [_stat_record()]})

    with pytest.raises(EngineError, match="at least two"):
        compare_engine_record(engine, "0x00000800", ["ModA.esp"])
    with pytest.raises(EngineError, match="not in the active load order"):
        compare_engine_record(engine, "0x00000800", ["ModA.esp", "Missing.esp"])
    with pytest.raises(EngineError, match="does not contain"):
        engine_without_copy = make_engine(
            {"ModA.esp": [_stat_record()], "ModB.esp": [_stat_record(form_id=0x801)]}
        )
        compare_engine_record(
            engine_without_copy, "0x00000800", ["ModA.esp", "ModB.esp"]
        )


def test_server_registers_compare_tool() -> None:
    import asyncio

    from skyrim_modding_mcp import server

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_compare_record" in tools
    schema = tools["skyrim_compare_record"].input_schema
    assert set(schema["required"]) == {"query", "plugins"}
    assert schema["properties"]["plugins"]["type"] == "array"
