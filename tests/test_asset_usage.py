"""Unit tests for the NIF texture usage graph tool."""

from __future__ import annotations

import struct
from pathlib import Path

import bethkit as bk
import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import index_features
from skyrim_modding_mcp.asset_usage import (
    FEATURE_NAME,
    extract_texture_references,
    find_asset_usage,
    texture_query_candidates,
)
from skyrim_modding_mcp.engine import Engine, EngineError


def _subrecord(signature: bytes, payload: bytes) -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


def _record(signature: bytes, form_id: int, payload: bytes) -> bytes:
    return (
        struct.pack("<4sIIIHHHH", signature, len(payload), 0, form_id, 0, 0, 0, 0)
        + payload
    )


def _make_plugin(records: list[bytes], masters: list[str] | None = None) -> bytes:
    tes4_payload = b""
    for master in masters or []:
        tes4_payload += _subrecord(b"MAST", master.encode("utf-8") + b"\x00")
    if masters:
        tes4_payload += _subrecord(b"DATA", struct.pack("<Q", 0))
    tes4 = _record(b"TES4", 0, tes4_payload)
    blob = b"".join(records)
    group = b"GRUP" + struct.pack("<I", 24 + len(blob)) + b"TEST" + b"\x00" * 12
    return tes4 + group + blob


def _model_record(
    signature: bytes,
    form_id: int,
    editor_id: str,
    model_path: str,
) -> bytes:
    payload = _subrecord(b"EDID", editor_id.encode("utf-8") + b"\x00")
    payload += _subrecord(b"MODL", model_path.encode("utf-8") + b"\x00")
    return _record(signature, form_id, payload)


def _sized(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def _make_sse_nif(
    type_names: list[str],
    payloads: list[bytes],
    type_indices: list[int],
    strings: list[str],
    roots: tuple[int, ...] = (0,),
) -> bytes:
    out = b"Gamebryo File Format, Version 20.2.0.7\n"
    out += struct.pack("<IBI", 0x14020007, 1, 12)
    out += struct.pack("<I", len(payloads))
    out += struct.pack("<I", 100)
    out += b"\x01\x00" * 3
    out += struct.pack("<H", len(type_names))
    for name in type_names:
        out += _sized(name)
    for index in type_indices:
        out += struct.pack("<H", index)
    for payload in payloads:
        out += struct.pack("<I", len(payload))
    out += struct.pack("<II", len(strings), 8)
    for text in strings:
        out += _sized(text)
    out += struct.pack("<I", 0)
    out += b"".join(payloads)
    out += struct.pack("<I", len(roots))
    for root in roots:
        out += struct.pack("<i", root)
    return out


def _shader_payload(name_index: int, texture_set_index: int) -> bytes:
    out = struct.pack("<I", 0)
    out += struct.pack("<iIi", name_index, 0, -1)
    out += struct.pack("<II", 0, 0)
    out += struct.pack("<2f", 0.0, 0.0)
    out += struct.pack("<2f", 1.0, 1.0)
    out += struct.pack("<i", texture_set_index)
    out += struct.pack("<3f", 0.0, 0.0, 0.0)
    out += struct.pack("<f", 1.0)
    out += struct.pack("<I", 3)
    out += struct.pack("<f", 1.0)
    out += struct.pack("<f", 0.0)
    out += struct.pack("<f", 80.0)
    out += struct.pack("<3f", 0.0, 0.0, 0.0)
    out += struct.pack("<f", 1.0)
    out += struct.pack("<f", 0.3)
    out += struct.pack("<f", 2.0)
    return out


def _texture_set_payload(textures: list[str]) -> bytes:
    out = struct.pack("<I", len(textures))
    for texture in textures:
        out += _sized(texture)
    return out


def _nif_with_textures(textures: list[str]) -> bytes:
    return _make_sse_nif(
        ["BSLightingShaderProperty", "BSShaderTextureSet"],
        [_shader_payload(0, 1), _texture_set_payload(textures)],
        [0, 1],
        ["Shader", "TexSet"],
        roots=(0,),
    )


@pytest.fixture(autouse=True)
def _restore_feature_registry():
    snapshot = dict(index_features._FEATURES)
    index_features._FEATURES.clear()
    try:
        yield
    finally:
        index_features._FEATURES.clear()
        index_features._FEATURES.update(snapshot)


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
        engine = Engine()
        engines.append(engine)
        result = engine.configure(game_dir=str(game_dir), wait_seconds=10)
        assert result["index_ready"] is True, result
        return engine, data

    yield build
    for engine in engines:
        engine.shutdown()


def test_extract_texture_references_reads_texture_sets_and_effect_fields() -> None:
    parsed = {
        "parsed": [
            {
                "type": "BSShaderTextureSet",
                "data": {
                    "textures": [
                        r"Textures\Shared\Stone.DDS",
                        "",
                        r"textures\shared\stone.dds",
                    ]
                },
            },
            {
                "type": "BSEffectShaderProperty",
                "data": {
                    "sourceTexture": r"Textures\FX\Glow.dds",
                    "greyscaleTexture": r"Textures\FX\Grey.dds",
                },
            },
        ]
    }

    assert extract_texture_references(parsed) == [
        "textures/fx/glow.dds",
        "textures/fx/grey.dds",
        "textures/shared/stone.dds",
    ]
    assert texture_query_candidates(r"Shared\Stone.DDS") == [
        "shared/stone.dds",
        "textures/shared/stone.dds",
    ]
    assert texture_query_candidates("textures/shared/stone.dds") == [
        "textures/shared/stone.dds",
        "shared/stone.dds",
    ]


def test_find_asset_usage_direct_model_match(make_engine) -> None:
    skyrim = _make_plugin(
        [
            _model_record(b"STAT", 0x800, "Wall", r"Architecture\Wall.nif"),
            _model_record(b"STAT", 0x801, "Statue", r"Architecture\Statue.nif"),
        ]
    )
    engine, data = make_engine(
        {"Skyrim.esm": skyrim},
        loose={
            "meshes/architecture/wall.nif": _nif_with_textures(
                [r"Textures\Shared\Stone.dds"]
            )
        },
    )

    result = find_asset_usage(engine, r"Architecture\Wall.nif")

    assert result["ok"] is True
    assert result["queryType"] == "model"
    assert result["model"] == "meshes/architecture/wall.nif"
    assert result["count"] == 1
    assert result["recordCount"] == 1
    assert result["truncated"] is False
    group = result["results"][0]
    assert group["nif"] == "meshes/architecture/wall.nif"
    assert group["textures"] == ["textures/shared/stone.dds"]
    assert group["source"] == {
        "found": True,
        "kind": "loose",
        "path": str(
            data / "meshes" / "architecture" / "wall.nif"
        ),
    }
    assert group["records"] == [
        {
            "refId": "0x00000800",
            "objectId": "0x000800",
            "signature": "STAT",
            "editorId": "Wall",
            "sourcePlugin": "Skyrim.esm",
        }
    ]

    alias = find_asset_usage(engine, "meshes/architecture/wall.nif")
    assert alias["count"] == 1
    assert alias["results"][0]["nif"] == "meshes/architecture/wall.nif"

    missing = find_asset_usage(engine, r"Architecture\Missing.nif")
    assert missing["ok"] is True
    assert missing["count"] == 0
    assert missing["results"] == []


def test_find_asset_usage_shared_texture_groups_nifs_and_records(make_engine) -> None:
    skyrim = _make_plugin(
        [
            _model_record(b"STAT", 0x800, "Wall", r"Architecture\Wall.nif"),
        ]
    )
    mod = _make_plugin(
        [
            _model_record(b"STAT", 0x800, "Floor", r"Architecture\Floor.nif"),
        ],
        masters=["Skyrim.esm"],
    )
    engine, _ = make_engine(
        {"Skyrim.esm": skyrim, "Mod.esp": mod},
        loose={
            "meshes/architecture/wall.nif": _nif_with_textures(
                [r"Textures\Shared\Stone.dds", r"Textures\Wall\Detail.dds"]
            )
        },
        archives={
            "Test.bsa": {
                "meshes/architecture/floor.nif": _nif_with_textures(
                    [r"Textures\Shared\Stone.dds"]
                )
            }
        },
    )

    result = find_asset_usage(engine, r"Textures\Shared\Stone.dds")

    assert result["ok"] is True
    assert result["queryType"] == "texture"
    assert result["texture"] == "textures/shared/stone.dds"
    assert result["count"] == 2
    assert result["recordCount"] == 2
    assert [group["nif"] for group in result["results"]] == [
        "meshes/architecture/floor.nif",
        "meshes/architecture/wall.nif",
    ]
    floor, wall = result["results"]
    assert floor["source"] == {
        "found": True,
        "kind": "archive",
        "archive": "Test.bsa",
    }
    assert floor["records"] == [
        {
            "refId": "0x00000800",
            "objectId": "0x000800",
            "signature": "STAT",
            "editorId": "Floor",
            "sourcePlugin": "Mod.esp",
            "definitionPlugin": "Skyrim.esm",
        }
    ]
    assert wall["source"]["kind"] == "loose"
    assert wall["records"] == [
        {
            "refId": "0x00000800",
            "objectId": "0x000800",
            "signature": "STAT",
            "editorId": "Wall",
            "sourcePlugin": "Skyrim.esm",
        }
    ]
    assert index_features.is_feature_complete(engine._db().conn, FEATURE_NAME)

    alias = find_asset_usage(engine, r"Shared\Stone.dds")
    assert alias["count"] == 2
    assert [group["nif"] for group in alias["results"]] == [
        "meshes/architecture/floor.nif",
        "meshes/architecture/wall.nif",
    ]

    detail = find_asset_usage(engine, "textures/wall/detail.dds")
    assert [group["nif"] for group in detail["results"]] == [
        "meshes/architecture/wall.nif"
    ]

    limited = find_asset_usage(engine, "textures/shared/stone.dds", limit=1)
    assert limited["count"] == 1
    assert limited["truncated"] is True


def test_find_asset_usage_no_usage(make_engine) -> None:
    skyrim = _make_plugin(
        [
            _model_record(b"STAT", 0x800, "Wall", r"Architecture\Wall.nif"),
        ]
    )
    engine, _ = make_engine(
        {"Skyrim.esm": skyrim},
        loose={
            "meshes/architecture/wall.nif": _nif_with_textures(
                [r"Textures\Shared\Stone.dds"]
            ),
            "meshes/unused/lonely.nif": _nif_with_textures(
                [r"Textures\Unused\Lonely.dds"]
            ),
        },
    )

    missing_texture = find_asset_usage(engine, "textures/missing/none.dds")
    assert missing_texture["ok"] is True
    assert missing_texture["count"] == 0
    assert missing_texture["recordCount"] == 0
    assert missing_texture["results"] == []

    unreferenced_nif_texture = find_asset_usage(
        engine, "textures/unused/lonely.dds"
    )
    assert unreferenced_nif_texture["count"] == 0
    assert unreferenced_nif_texture["results"] == []

    direct_unused = find_asset_usage(engine, r"Unused\Lonely.nif")
    assert direct_unused["count"] == 1
    assert direct_unused["results"][0]["records"] == []
    assert direct_unused["results"][0]["source"]["found"] is True


def test_find_asset_usage_loose_nif_wins_over_archive(make_engine) -> None:
    skyrim = _make_plugin(
        [
            _model_record(b"STAT", 0x800, "Wall", r"Architecture\Wall.nif"),
        ]
    )
    engine, _ = make_engine(
        {"Skyrim.esm": skyrim},
        loose={
            "meshes/architecture/wall.nif": _nif_with_textures(
                [r"Textures\Loose\Wall.dds"]
            )
        },
        archives={
            "Test.bsa": {
                "meshes/architecture/wall.nif": _nif_with_textures(
                    [r"Textures\Archive\Wall.dds"]
                )
            }
        },
    )

    loose = find_asset_usage(engine, "textures/loose/wall.dds")
    assert loose["count"] == 1
    assert loose["results"][0]["source"]["kind"] == "loose"

    archive = find_asset_usage(engine, "textures/archive/wall.dds")
    assert archive["count"] == 0
    assert archive["results"] == []


def test_find_asset_usage_rejects_invalid_queries(make_engine) -> None:
    engine, _ = make_engine({"Skyrim.esm": _make_plugin([])})

    with pytest.raises(EngineError, match="\\.nif"):
        find_asset_usage(engine, "textures/water/defaultwater.bin")
    with pytest.raises(EngineError, match="empty"):
        find_asset_usage(engine, "   ")
    with pytest.raises(EngineError, match="Unsafe"):
        find_asset_usage(engine, "../outside.nif")


def test_asset_usage_tool_registers() -> None:
    from skyrim_modding_mcp.tool_modules import asset_usage

    registered: list[str] = []

    class FakeMCP:
        def tool(self, annotations=None):
            def decorate(fn):
                registered.append(fn.__name__)
                return fn

            return decorate

    asset_usage.register(FakeMCP(), lambda ctx, fn: fn, None, None)
    assert registered == ["skyrim_find_asset_usage"]
