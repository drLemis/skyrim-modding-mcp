"""Unit tests for model lookup and DDS texture info."""

from __future__ import annotations

import struct
from pathlib import Path

import bethkit as bk
import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp.engine import Engine, EngineError
from skyrim_modding_mcp.models import (
    model_asset_path,
    model_pattern_hint,
    model_pattern_matches,
    normalize_model_pattern,
)
from skyrim_modding_mcp.textures import DdsError, parse_dds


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


def _dds_header(
    width: int,
    height: int,
    *,
    pf_flags: int,
    fourcc: bytes = b"\x00\x00\x00\x00",
    bit_count: int = 0,
    masks: tuple[int, int, int, int] = (0, 0, 0, 0),
    mip_count: int = 1,
    depth: int = 0,
    caps2: int = 0,
    dx10: tuple[int, int, int, int, int] | None = None,
) -> bytes:
    flags = 0x1 | 0x2 | 0x4 | 0x1000
    if mip_count > 1:
        flags |= 0x20000
    if depth > 1:
        flags |= 0x800000
    header = struct.pack("<7I", 124, flags, height, width, 0, depth, mip_count)
    header += b"\x00" * 44
    header += struct.pack("<II4sIIIII", 32, pf_flags, fourcc, bit_count, *masks)
    header += struct.pack("<5I", 0x1000, caps2, 0, 0, 0)
    out = b"DDS " + header
    if dx10 is not None:
        out += struct.pack("<5I", *dx10)
    return out


def _dds_legacy(
    width: int,
    height: int,
    *,
    fourcc: bytes,
    mip_count: int = 1,
    depth: int = 0,
    caps2: int = 0,
) -> bytes:
    return (
        _dds_header(
            width,
            height,
            pf_flags=0x4,
            fourcc=fourcc,
            mip_count=mip_count,
            depth=depth,
            caps2=caps2,
        )
        + b"\x00" * 64
    )


def _dds_bgra8(width: int, height: int, *, mip_count: int = 1) -> bytes:
    return (
        _dds_header(
            width,
            height,
            pf_flags=0x40 | 0x1,
            bit_count=32,
            masks=(0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000),
            mip_count=mip_count,
        )
        + b"\x00" * 64
    )


def _dds_dx10(
    width: int,
    height: int,
    *,
    dxgi_format: int,
    mip_count: int = 1,
    cubemap: bool = False,
    array_size: int = 1,
    resource_dimension: int = 3,
) -> bytes:
    misc_flag = 0x4 if cubemap else 0
    return (
        _dds_header(
            width,
            height,
            pf_flags=0x4,
            fourcc=b"DX10",
            mip_count=mip_count,
            dx10=(dxgi_format, resource_dimension, misc_flag, array_size, 0),
        )
        + b"\x00" * 64
    )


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


def test_parse_dds_legacy_dxt1_mips() -> None:
    info = parse_dds(_dds_legacy(8, 8, fourcc=b"DXT1", mip_count=3))

    assert info["width"] == 8
    assert info["height"] == 8
    assert info["depth"] == 1
    assert info["dimensions"] == {"width": 8, "height": 8, "depth": 1}
    assert info["format"] == "DXT1"
    assert info["formatKind"] == "block"
    assert info["blockCompression"] == "BC1"
    assert info["blockBytes"] == 8
    assert info["bitsPerPixel"] == 4
    assert info["fourCC"] == "DXT1"
    assert info["mipCount"] == 3
    assert info["cubemap"] is False
    assert info["faces"] == 1
    assert info["arraySize"] == 1
    # 8x8 = 4 blocks, 4x4 = 1 block, 2x2 = 1 block, each 8 bytes.
    assert info["estimatedVramBytes"] == 48
    assert info["estimatedVramMb"] == 0.0


def test_parse_dds_legacy_dxt5_cubemap() -> None:
    info = parse_dds(_dds_legacy(4, 4, fourcc=b"DXT5", caps2=0x200))

    assert info["format"] == "DXT5"
    assert info["blockCompression"] == "BC3"
    assert info["cubemap"] is True
    assert info["faces"] == 6
    assert info["estimatedVramBytes"] == 96


def test_parse_dds_uncompressed_bgra8_mips() -> None:
    info = parse_dds(_dds_bgra8(4, 4, mip_count=2))

    assert info["format"] == "BGRA8"
    assert info["formatKind"] == "uncompressed"
    assert info["bitsPerPixel"] == 32
    assert info["mipCount"] == 2
    assert info["cubemap"] is False
    # 4x4x4 bytes + 2x2x4 bytes.
    assert info["estimatedVramBytes"] == 80


def test_parse_dds_dx10_bc7_cubemap_array() -> None:
    info = parse_dds(
        _dds_dx10(4, 4, dxgi_format=98, cubemap=True, array_size=2)
    )

    assert info["format"] == "BC7_UNORM"
    assert info["formatKind"] == "block"
    assert info["blockCompression"] == "BC7"
    assert info["fourCC"] == "DX10"
    assert info["dxgiFormat"] == 98
    assert info["resourceDimension"] == 3
    assert info["cubemap"] is True
    assert info["arraySize"] == 2
    assert info["faces"] == 12
    assert info["estimatedVramBytes"] == 192


def test_parse_dds_dx10_rgba8_uncompressed() -> None:
    info = parse_dds(_dds_dx10(4, 4, dxgi_format=28))

    assert info["format"] == "R8G8B8A8_UNORM"
    assert info["formatKind"] == "uncompressed"
    assert info["bitsPerPixel"] == 32
    assert info["estimatedVramBytes"] == 64


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"", "magic"),
        (b"not a dds file", "magic"),
        (b"DDS " + b"\x00" * 10, "truncated"),
        (b"DDS " + struct.pack("<I", 100) + b"\x00" * 120, "header size"),
        (
            b"DDS "
            + struct.pack("<7I", 124, 0, 4, 4, 0, 0, 1)
            + b"\x00" * 44
            + struct.pack("<II4sIIIII", 28, 0x40, b"\x00" * 4, 32, 0, 0, 0, 0)
            + b"\x00" * 20,
            "pixel format size",
        ),
        (
            _dds_header(0, 4, pf_flags=0x4, fourcc=b"DXT1"),
            "dimensions",
        ),
        (_dds_legacy(4, 4, fourcc=b"XXXX"), "FourCC"),
        (
            _dds_header(4, 4, pf_flags=0x4, fourcc=b"DX10"),
            "DX10",
        ),
        (_dds_dx10(4, 4, dxgi_format=9999), "DXGI"),
        (_dds_legacy(4, 4, fourcc=b"DXT1", mip_count=33), "mip count"),
    ],
)
def test_parse_dds_rejects_invalid_data(data: bytes, message: str) -> None:
    with pytest.raises(DdsError, match=message):
        parse_dds(data)


def test_model_pattern_helpers() -> None:
    assert normalize_model_pattern(r"Architecture\Dragon\*.NIF") == "architecture/dragon/*.nif"
    assert model_asset_path(r"Architecture\Dragon\Wall.nif") == "meshes/architecture/dragon/wall.nif"
    assert model_pattern_matches("*dragon*.nif", r"Architecture\Dragon\DragonWall.nif")
    assert model_pattern_matches("architecture/*", r"Architecture\Dragon\DragonWall.nif")
    assert model_pattern_matches(
        "meshes/architecture/dragon/*", r"Architecture\Dragon\DragonWall.nif"
    )
    assert model_pattern_matches("waterfall", "Landscape/Water/Waterfall.nif")
    assert not model_pattern_matches("landscape/*.dds", "Landscape/Water/Waterfall.nif")
    assert model_pattern_matches("ARCHITECTURE\\*.NIF", "Architecture/Foo.nif")
    assert model_pattern_hint("architecture/*.nif") == "architecture/"


def test_engine_find_by_model_matches_wildcards_and_assets(make_engine) -> None:
    skyrim = _make_plugin(
        [
            _model_record(
                b"STAT", 0x800, "DragonWall", r"Architecture\Dragon\DragonWall.nif"
            ),
            _model_record(
                b"STAT", 0x801, "Waterfall", r"Landscape\Water\Waterfall.nif"
            ),
            _model_record(b"WEAP", 0x802, "DragonSword", r"Weapons\DragonSword.nif"),
        ]
    )
    mod = _make_plugin(
        [
            _model_record(
                b"STAT",
                0x800,
                "ModDragonStatue",
                r"Architecture\Dragon\ModDragonStatue.nif",
            )
        ]
    )
    engine, _ = make_engine(
        {"Skyrim.esm": skyrim, "Mod.esp": mod},
        loose={"meshes/architecture/dragon/dragonwall.nif": b"loose"},
        archives={
            "Test.bsa": {
                "meshes/weapons/dragonsword.nif": b"archive-sword",
                "meshes/architecture/dragon/dragonwall.nif": b"archive-wall",
                "meshes/landscape/water/waterfall.nif": b"archive-water",
            }
        },
    )

    result = engine.find_by_model("*dragon*.nif")

    assert result["ok"] is True
    assert result["pattern"] == "*dragon*.nif"
    assert result["count"] == 3
    assert result["truncated"] is False
    by_editor = {item["editorId"]: item for item in result["results"]}
    assert set(by_editor) == {"DragonWall", "ModDragonStatue", "DragonSword"}

    wall = by_editor["DragonWall"]
    assert wall["refId"] == "0x00000800"
    assert wall["objectId"] == "0x000800"
    assert wall["signature"] == "STAT"
    assert wall["model"] == r"Architecture\Dragon\DragonWall.nif"
    assert wall["modelAssetPath"] == "meshes/architecture/dragon/dragonwall.nif"
    assert wall["winningPlugin"] == "Skyrim.esm"
    assert wall["asset"] == {
        "found": True,
        "kind": "loose",
        "path": str(Path(engine.cfg.data_dir or "") / "meshes" / "architecture" / "dragon" / "dragonwall.nif"),
    }

    sword = by_editor["DragonSword"]
    assert sword["winningPlugin"] == "Skyrim.esm"
    assert sword["asset"] == {
        "found": True,
        "kind": "archive",
        "archive": "Test.bsa",
    }

    statue = by_editor["ModDragonStatue"]
    assert statue["winningPlugin"] == "Mod.esp"
    assert statue["asset"] == {"found": False}

    architecture = engine.find_by_model("architecture/*")
    assert {item["editorId"] for item in architecture["results"]} == {
        "DragonWall",
        "ModDragonStatue",
    }

    meshes_alias = engine.find_by_model("meshes/landscape/*")
    assert [item["editorId"] for item in meshes_alias["results"]] == ["Waterfall"]
    assert meshes_alias["results"][0]["asset"]["archive"] == "Test.bsa"

    weapons = engine.find_by_model("*dragon*", signature="WEAP")
    assert [item["editorId"] for item in weapons["results"]] == ["DragonSword"]

    only_mod = engine.find_by_model("*dragon*", plugin="Mod.esp")
    assert [item["editorId"] for item in only_mod["results"]] == ["ModDragonStatue"]

    limited = engine.find_by_model("*dragon*", limit=1)
    assert limited["count"] == 1
    assert limited["truncated"] is True

    with pytest.raises(EngineError):
        engine.find_by_model("   ")


def test_engine_find_by_model_deduplicates_overrides(make_engine) -> None:
    skyrim = _make_plugin(
        [_model_record(b"STAT", 0x800, "OldWall", r"Architecture\OldWall.nif")]
    )
    mod = _make_plugin(
        [_model_record(b"STAT", 0x800, "NewWall", r"Architecture\NewWall.nif")],
        masters=["Skyrim.esm"],
    )
    engine, _ = make_engine({"Skyrim.esm": skyrim, "Mod.esp": mod})

    old = engine.find_by_model("*oldwall*")
    assert old["count"] == 0

    new = engine.find_by_model("*newwall*")
    assert new["count"] == 1
    item = new["results"][0]
    assert item["winningPlugin"] == "Mod.esp"
    assert item["definitionPlugin"] == "Skyrim.esm"
    assert item["editorId"] == "NewWall"


def test_engine_texture_info_loose_archive_and_errors(make_engine) -> None:
    engine, _ = make_engine(
        {"Skyrim.esm": _make_plugin([])},
        loose={
            "textures/test/both.dds": _dds_legacy(8, 8, fourcc=b"DXT5"),
            "textures/test/loose.dds": _dds_bgra8(4, 4, mip_count=2),
            "textures/test/broken.dds": b"not a dds file",
        },
        archives={
            "Textures.bsa": {
                "textures/test/archive.dds": _dds_legacy(4, 4, fourcc=b"DXT1"),
                "textures/test/both.dds": _dds_legacy(4, 4, fourcc=b"DXT1"),
            }
        },
    )

    archived = engine.texture_info("textures/test/archive.dds")
    assert archived["ok"] is True
    assert archived["path"] == "textures/test/archive.dds"
    assert archived["source"] == {"kind": "archive", "archive": "Textures.bsa"}
    assert archived["width"] == 4
    assert archived["height"] == 4
    assert archived["format"] == "DXT1"
    assert archived["mipCount"] == 1
    assert archived["cubemap"] is False
    assert archived["estimatedVramBytes"] == 8

    loose_wins = engine.texture_info("textures/test/both.dds")
    assert loose_wins["source"]["kind"] == "loose"
    assert loose_wins["format"] == "DXT5"
    assert loose_wins["width"] == 8
    assert loose_wins["estimatedVramBytes"] == 64

    forced_archive = engine.texture_info("textures/test/both.dds", archive="Textures.bsa")
    assert forced_archive["source"] == {"kind": "archive", "archive": "Textures.bsa"}
    assert forced_archive["format"] == "DXT1"
    assert forced_archive["width"] == 4

    loose_only = engine.texture_info("textures/test/loose.dds")
    assert loose_only["format"] == "BGRA8"
    assert loose_only["mipCount"] == 2
    assert loose_only["estimatedVramBytes"] == 80

    with pytest.raises(EngineError, match="Cannot decode"):
        engine.texture_info("textures/test/broken.dds")
    with pytest.raises(EngineError, match="not found"):
        engine.texture_info("textures/test/missing.dds")
    with pytest.raises(EngineError, match="\\.dds"):
        engine.texture_info("textures/test/archive.nif")
    with pytest.raises(EngineError, match="Unsafe"):
        engine.texture_info("../outside.dds")
    with pytest.raises(EngineError, match="does not contain"):
        engine.texture_info("textures/test/archive.dds", archive="Other.bsa")


def test_assets_extra_registers_tools() -> None:
    from skyrim_modding_mcp.tool_modules import assets_extra

    registered: list[str] = []

    class FakeMCP:
        def tool(self, annotations=None):
            def decorate(fn):
                registered.append(fn.__name__)
                return fn

            return decorate

    assets_extra.register(FakeMCP(), lambda ctx, fn: fn, None, None)
    assert registered == ["skyrim_find_by_model", "skyrim_texture_info"]
