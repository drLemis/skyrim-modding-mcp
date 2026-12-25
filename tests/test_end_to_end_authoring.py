"""End-to-end authoring validation over the MCP tool surface.

The scenario starts from a clean temporary server home and a synthetic Data
folder. It authors a complete plugin through public MCP calls only, reopens
and validates it, installs it into the temporary Data folder with backups and
index refresh, and checks that failures never leave partial files.
"""

from __future__ import annotations

import asyncio
import json
import struct
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import bethkit as bk
import pytest
from mcp.client._memory import InMemoryTransport
from mcp.client.session import ClientSession

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import editing
from skyrim_modding_mcp import server
from skyrim_modding_mcp.editing import plugins as editing_plugins
from skyrim_modding_mcp.editing import records as editing_records
from skyrim_modding_mcp.vmad import parse_vmad

PLUGIN_NAME = "AuthoringE2E.esp"
DESCRIPTION = "End-to-end authoring validation"
MASTER_EXTRA = "Additional.esm"
SCRIPTS = (
    "E2EQuestScript",
    "E2EAliasScript",
    "QF_E2EQuest",
    "E2ESceneScript",
    "SF_E2EScene",
)


# ---------------------------------------------------------------------------
# Synthetic fixture plugins
# ---------------------------------------------------------------------------


def _sub(signature: bytes, payload: bytes) -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


def _z(text: str) -> bytes:
    return text.encode("utf-8") + b"\x00"


def _record(
    signature: bytes,
    form_id: int,
    payload: bytes,
    *,
    flags: int = 0,
    form_version: int = 44,
) -> bytes:
    header = struct.pack(
        "<4sIIIHHHH",
        signature,
        len(payload),
        flags,
        form_id,
        0,
        0,
        form_version,
        0,
    )
    return header + payload


def _simple(signature: bytes, form_id: int, editor_id: str, extra: bytes = b"") -> bytes:
    return _record(signature, form_id, _sub(b"EDID", _z(editor_id)) + extra)


def _group(label: bytes, children: list[bytes], *, group_type: int = 0) -> bytes:
    blob = b"".join(children)
    header = (
        b"GRUP"
        + struct.pack("<I", 24 + len(blob))
        + label
        + struct.pack("<I", group_type)
        + b"\x00" * 8
    )
    return header + blob


def _count_records(blob: bytes) -> int:
    position = 0
    count = 0
    while position < len(blob):
        signature = blob[position : position + 4]
        size = struct.unpack_from("<I", blob, position + 4)[0]
        if signature == b"GRUP":
            count += _count_records(blob[position + 24 : position + size])
            position += size
        else:
            count += 1
            position += 24 + size
    return count


def _plugin_bytes(
    masters: list[str],
    groups: list[bytes],
    *,
    description: str = "Synthetic fixture plugin",
    flags: int = 0,
) -> bytes:
    body = b"".join(groups)
    subrecords = _sub(b"HEDR", struct.pack("<fII", 1.71, _count_records(body), 0x1000))
    for master in masters:
        subrecords += _sub(b"MAST", _z(master))
        subrecords += _sub(b"DATA", b"\x00" * 8)
    if description:
        subrecords += _sub(b"SNAM", _z(description))
    header = struct.pack(
        "<4sIIIHHHH",
        b"TES4",
        len(subrecords),
        flags,
        0,
        0,
        0,
        44,
        0,
    )
    return header + subrecords + body


def _acbs_bytes() -> bytes:
    return struct.pack(
        "<Ihhhhhhhhhh",
        0,
        0,
        0,
        1,
        1,
        1,
        100,
        35,
        0,
        0,
        0,
    )


def _aidt_bytes() -> bytes:
    return bytes([0, 2, 50, 3, 0, 2, 0, 0]) + struct.pack("<III", 0, 0, 0)


def _pack_payload(subrecords: list[tuple[bytes, bytes]]) -> bytes:
    return b"".join(_sub(signature, payload) for signature, payload in subrecords)


def _fixture_pack_record(form_id: int) -> bytes:
    payload = _pack_payload(
        [
            (b"EDID", _z("FixturePackage")),
            (b"PKDT", struct.pack("<IBBBBHH", 0, 18, 0, 2, 0, 0, 0)),
            (b"PSDT", struct.pack("<bbBbb3si", -1, -1, 0, -1, -1, b"\x00\x00\x00", 0)),
            (b"PKCU", struct.pack("<III", 0, 0, 1)),
            (b"XNAM", b"\x02"),
        ]
    )
    for marker in (b"POBA", b"POEA", b"POCA"):
        payload += _sub(marker, b"") + _sub(b"INAM", struct.pack("<I", 0)) + _sub(
            b"PDTO", b"\x00" * 8
        )
    return _record(b"PACK", form_id, payload)


def _fixture_npc_template_record(form_id: int) -> bytes:
    subrecords = [
        (b"EDID", _z("FixtureNpcTemplate")),
        (b"OBND", b"\x00" * 12),
        (b"ACBS", _acbs_bytes()),
        (b"SNAM", struct.pack("<IB3x", 0x00000906, 1)),
        (b"VTCK", struct.pack("<I", 0x0000090A)),
        (b"RNAM", struct.pack("<I", 0x00000904)),
        (b"COCT", struct.pack("<I", 1)),
        (b"CNTO", struct.pack("<Ii", 0x00000909, 1)),
        (b"AIDT", _aidt_bytes()),
        (b"PKID", struct.pack("<I", 0x0000090C)),
        (b"CNAM", struct.pack("<I", 0x00000905)),
        (b"FULL", _z("Fixture Npc Template")),
        (b"DATA", b""),
        (b"DNAM", b"\x00" * 52),
        (b"NAM5", struct.pack("<H", 0)),
        (b"NAM6", struct.pack("<f", 1.0)),
        (b"NAM7", struct.pack("<f", 0.7)),
        (b"NAM8", struct.pack("<I", 0)),
        (b"DOFT", struct.pack("<I", 0x00000907)),
        (b"QNAM", b"\x00" * 12),
    ]
    return _record(b"NPC_", form_id, _pack_payload(subrecords))


def _skyrim_fixture_bytes() -> bytes:
    """Minimal synthetic Skyrim.esm with template and reference records."""
    groups = [
        _group(
            b"CLMT",
            [_simple(b"CLMT", 0x00000902, "TamrielClimate")],
        ),
        _group(
            b"WATR",
            [_simple(b"WATR", 0x00000903, "TamrielWater")],
        ),
        _group(
            b"LTEX",
            [
                _simple(b"LTEX", 0x00000900, "DirtTexture"),
                _simple(b"LTEX", 0x00000901, "StoneTexture"),
            ],
        ),
        _group(b"RACE", [_simple(b"RACE", 0x00000904, "NordRace")]),
        _group(b"CLAS", [_simple(b"CLAS", 0x00000905, "WarriorClass")]),
        _group(b"FACT", [_simple(b"FACT", 0x00000906, "TestFaction")]),
        _group(b"OTFT", [_simple(b"OTFT", 0x00000907, "TestOutfit")]),
        _group(
            b"MISC",
            [
                _simple(b"MISC", 0x00000908, "FixtureSword"),
                _simple(b"MISC", 0x00000909, "FixturePotion"),
            ],
        ),
        _group(b"VTYP", [_simple(b"VTYP", 0x0000090A, "MaleNordVoice")]),
        _group(b"KYWD", [_simple(b"KYWD", 0x0000090B, "TestKeyword")]),
        _group(b"PACK", [_fixture_pack_record(0x0000090C)]),
        _group(b"NPC_", [_fixture_npc_template_record(0x00000920)]),
    ]
    return _plugin_bytes(
        [],
        groups,
        description="Synthetic Skyrim fixture master",
        flags=0x1,
    )


def _additional_fixture_bytes() -> bytes:
    groups = [
        _group(b"MISC", [_simple(b"MISC", 0x00000800, "PackGem")]),
    ]
    return _plugin_bytes(
        [],
        groups,
        description="Synthetic additional fixture master",
        flags=0x1,
    )


# ---------------------------------------------------------------------------
# Minimal valid compiled Papyrus script placeholder
# ---------------------------------------------------------------------------


def _pex_str(text: str) -> bytes:
    raw = text.encode("utf-8") + b"\x00"
    return struct.pack(">H", len(raw)) + raw


def _pex_value(kind: int, value: object = None) -> bytes:
    out = bytes([kind])
    if kind in (1, 2):
        out += struct.pack(">H", int(value))
    elif kind == 3:
        out += struct.pack(">i", int(value))
    elif kind == 4:
        out += struct.pack(">f", float(value))
    elif kind == 5:
        out += bytes([1 if value else 0])
    return out


def _make_pex(script_name: str) -> bytes:
    strings = [
        script_name,
        "Quest",
        "E2E fixture script",
        "",
        "counter",
        "Int",
        "SomeProp",
        "Float",
        "::SomeProp_var",
        "OnInit",
        "None",
        "Function doc",
        "Game",
        "GetPlayer",
        "form",
        "SetValue",
        "val",
    ]
    index = {name: number for number, name in enumerate(strings)}

    def w_index(name: str) -> bytes:
        return struct.pack(">H", index[name])

    def ident(name: str) -> bytes:
        return _pex_value(1, index[name])

    calls = (
        b"\x19"
        + ident("Game")
        + ident("GetPlayer")
        + _pex_value(0)
        + _pex_value(3, 0)
        + b"\x17"
        + ident("SetValue")
        + ident("form")
        + ident("form")
        + _pex_value(3, 1)
        + ident("val")
        + b"\x1A"
        + _pex_value(0)
    )
    function_body = (
        w_index("None")
        + w_index("Function doc")
        + struct.pack(">IB", 0, 0)
        + struct.pack(">H", 0)
        + struct.pack(">H", 0)
        + struct.pack(">H", 3)
        + calls
    )
    payload = (
        w_index("Quest")
        + w_index("E2E fixture script")
        + struct.pack(">I", 0)
        + w_index("")
        + struct.pack(">H", 1)
        + w_index("counter")
        + w_index("Int")
        + struct.pack(">I", 0)
        + _pex_value(3, 5)
        + struct.pack(">H", 1)
        + w_index("SomeProp")
        + w_index("Float")
        + w_index("")
        + struct.pack(">IB", 0, 4)
        + w_index("::SomeProp_var")
        + struct.pack(">H", 1)
        + w_index("")
        + struct.pack(">H", 1)
        + w_index("OnInit")
        + function_body
    )
    out = struct.pack(">IBBHQ", 0xFA57C0DE, 3, 2, 1, 1786808882)
    out += _pex_str(script_name + ".psc") + _pex_str("tester") + _pex_str("machine")
    out += struct.pack(">H", len(strings)) + b"".join(_pex_str(item) for item in strings)
    out += bytes([0])
    out += struct.pack(">H", 0)
    out += struct.pack(">H", 1)
    out += w_index(script_name) + struct.pack(">I", len(payload) + 4) + payload
    return out


# ---------------------------------------------------------------------------
# Fixtures and MCP harness
# ---------------------------------------------------------------------------


@pytest.fixture
def authoring_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    home = tmp_path / "server-home"
    local_app_data = tmp_path / "localappdata"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.delenv("SKYRIM_DATA_DIR", raising=False)
    monkeypatch.delenv("SKYRIM_GAME_DIR", raising=False)
    discovery_calls: list[str] = []

    def _no_discovery() -> None:
        discovery_calls.append("auto_discover_install")
        return None

    monkeypatch.setattr(config_mod, "auto_discover_install", _no_discovery)

    game_dir = tmp_path / "Skyrim Special Edition"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    (data_dir / "Skyrim.esm").write_bytes(_skyrim_fixture_bytes())
    (data_dir / MASTER_EXTRA).write_bytes(_additional_fixture_bytes())
    scripts_dir = data_dir / "scripts"
    scripts_dir.mkdir()
    for script_name in SCRIPTS:
        (scripts_dir / f"{script_name.lower()}.pex").write_bytes(
            _make_pex(script_name)
        )

    return {
        "tmp": tmp_path,
        "home": home,
        "workspace": home / "workspace",
        "game_dir": game_dir,
        "data_dir": data_dir,
        "discovery_calls": discovery_calls,
    }


@asynccontextmanager
async def _mcp_session():
    async with InMemoryTransport(server.mcp, raise_exceptions=False) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            async def call(tool_name: str, /, **arguments: Any) -> dict[str, Any]:
                result = await session.call_tool(tool_name, arguments)
                if getattr(result, "isError", False):
                    raise AssertionError(f"MCP tool error from {tool_name}: {result}")
                text = result.content[0].text if result.content else "{}"
                return json.loads(text)

            yield call


def _ok(result: dict[str, Any], label: str) -> dict[str, Any]:
    assert result.get("ok") is True, f"{label} failed: {result}"
    return result


def _raw_subrecords(path: Path, form_id: int) -> dict[bytes, list[bytes]]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None, f"record {form_id:#010x} not found"
        out: dict[bytes, list[bytes]] = {}
        for index in range(int(record.subrecord_count())):
            subrecord = record.subrecord_at(index)
            out.setdefault(bytes(subrecord.signature), []).append(
                bytes(subrecord.raw_bytes)
            )
        return out


def _snapshot_values(path: Path, form_id: int) -> dict[str, list[Any]]:
    catalog = bk.SchemaCatalog.embedded()
    package = catalog.package(bk.Game.SKYRIM_SE)
    context = bk.SemanticContext(package)
    try:
        with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
            record = plugin.find_record(form_id)
            assert record is not None
            snapshot = context.snapshot(record, localized=plugin.is_localized)
    finally:
        context.close()
        package.close()
        catalog.close()
    result: dict[str, list[Any]] = {}

    def walk(value: Any) -> None:
        kind = getattr(value, "kind", None)
        if kind == "struct":
            for child in value.fields:
                walk(child.value)
        elif kind == "array":
            for item in value.items:
                walk(item)
        else:
            schema_path = getattr(value, "schema_path", None)
            if schema_path:
                result.setdefault(str(schema_path), []).append(
                    getattr(value, "value", None)
                )

    for field in snapshot.fields:
        walk(field.value)
    return result


def _plugin_records(path: Path) -> list[dict[str, Any]]:
    parsed = editing.parse_plugin_bytes(path.read_bytes(), name=path.name)
    records: list[dict[str, Any]] = []

    def walk(children: list[Any], groups: list[Any]) -> None:
        for child in children:
            if isinstance(child, editing.RawGroup):
                walk(child.children, groups + [child])
            else:
                records.append(
                    {
                        "signature": child.signature,
                        "formId": child.form_id,
                        "editorId": editing_records._record_editor_id(child),
                        "groups": [
                            (group.group_type, group.label.hex()) for group in groups
                        ],
                    }
                )

    walk(parsed.children, [])
    return records


def _assert_no_tmp_files(directory: Path) -> None:
    leftovers = [child.name for child in directory.iterdir() if child.name.endswith(".tmp")]
    assert leftovers == []


# ---------------------------------------------------------------------------
# Main scenario
# ---------------------------------------------------------------------------


def test_end_to_end_authoring_scenario(authoring_env: dict[str, Any]) -> None:
    data_dir: Path = authoring_env["data_dir"]
    workspace: Path = authoring_env["workspace"]
    home: Path = authoring_env["home"]

    async def scenario() -> None:
        async with _mcp_session() as call:
            # 1. Start clean and configure the temporary synthetic Data folder.
            status = _ok(await call("skyrim_status"), "status before configure")
            assert status["configured"] is False
            configured = _ok(
                await call("skyrim_configure", data_dir=str(data_dir)),
                "configure",
            )
            assert configured["index_ready"] is True, configured
            assert Path(configured["dataDir"]).resolve() == data_dir.resolve()
            assert Path(configured["configPath"]).resolve().is_relative_to(
                home.resolve()
            )
            assert configured["index"]["plugins"] == 2
            assert (
                Path(configured["index"]["dbPath"]).resolve().is_relative_to(
                    home.resolve()
                )
            )
            order = _ok(await call("skyrim_load_order"), "load order")
            assert {item["plugin"] for item in order["plugins"]} == {
                "Skyrim.esm",
                MASTER_EXTRA,
            }

            # 2. Preview and apply creation of the empty plugin.
            preview = _ok(
                await call(
                    "skyrim_plugin_create",
                    name=PLUGIN_NAME,
                    masters=["Skyrim.esm"],
                    description=DESCRIPTION,
                ),
                "plugin create preview",
            )
            assert preview["status"] == "pending"
            assert not (workspace / PLUGIN_NAME).exists()
            applied = _ok(
                await call("skyrim_edit_apply", plan_id=preview["planId"]),
                "plugin create apply",
            )
            assert applied["status"] == "applied"
            target = workspace / PLUGIN_NAME
            assert target.is_file()
            reopened = editing.inspect_plugin(target)
            assert reopened["masters"] == ["Skyrim.esm"]
            assert reopened["description"] == DESCRIPTION

            # 3. Compose the complete authoring plan from preview tool calls.
            # The first step references Additional.esm, so the plan adds that
            # master and remaps the plugin-form slot before more records exist.
            loot = _ok(
                await call(
                    "skyrim_leveled_list_create",
                    target=PLUGIN_NAME,
                    kind="LVLI",
                    editor_id="E2ELootList",
                    entries=[
                        {"item": "FixtureSword", "level": 1, "count": 1},
                        {"item": "FixturePotion", "level": 1, "count": 2},
                        {"item": "PackGem", "level": 1, "count": 1},
                    ],
                    chance_none=25,
                    flags="special_loot",
                    symbol="$lootList",
                ),
                "leveled list",
            )
            plan_id = loot["planId"]
            assert loot["status"] == "pending"
            assert loot["addedMasters"] == [MASTER_EXTRA]
            assert loot["mastersAfter"] == ["Skyrim.esm", MASTER_EXTRA]
            assert loot["formId"] == "0x02000800"

            world = _ok(
                await call(
                    "skyrim_worldspace_create",
                    target=PLUGIN_NAME,
                    name="E2E Worldspace",
                    editor_id="E2EWorldspace",
                    climate="TamrielClimate",
                    water="TamrielWater",
                    symbol="$world",
                    plan_id=plan_id,
                ),
                "worldspace",
            )
            assert world["status"] == "pending"
            assert world["formId"] == "0x02000801"
            assert target.exists()

            ext_cell = _ok(
                await call(
                    "skyrim_cell_create",
                    target=PLUGIN_NAME,
                    name="E2E Exterior Cell",
                    editor_id="E2EExteriorCell",
                    worldspace="$world",
                    grid={"x": 1, "y": -2},
                    symbol="$extCell",
                    plan_id=plan_id,
                ),
                "exterior cell",
            )
            assert ext_cell["status"] == "pending"

            int_cell = _ok(
                await call(
                    "skyrim_cell_create",
                    target=PLUGIN_NAME,
                    name="E2E Interior Cell",
                    editor_id="E2EInteriorCell",
                    interior=True,
                    symbol="$intCell",
                    plan_id=plan_id,
                ),
                "interior cell",
            )
            assert int_cell["status"] == "pending"

            static_record = _ok(
                await call(
                    "skyrim_record_create",
                    target=PLUGIN_NAME,
                    signature="STAT",
                    editor_id="E2EStatic",
                    subrecords=[
                        {"signature": "DATA", "payload": {"bytes": [1, 0, 0, 0]}},
                        {"signature": "OBND", "payload": {"bytes": [0] * 12}},
                        {"signature": "MODS", "payload": {"bytes": [0, 0, 0, 0]}},
                    ],
                    symbol="$static",
                    plan_id=plan_id,
                ),
                "static record",
            )
            assert static_record["status"] == "pending"

            static_ref = _ok(
                await call(
                    "skyrim_place_reference",
                    target=PLUGIN_NAME,
                    base="$static",
                    cell="$extCell",
                    position=[10.0, 20.0, 30.0],
                    rotation=[0.0, 0.0, 0.0],
                    persistent=True,
                    editor_id="E2EStaticRef",
                    symbol="$staticRef",
                    plan_id=plan_id,
                ),
                "static reference",
            )
            assert static_ref["signature"] == "REFR"
            assert static_ref["status"] == "pending"

            chest = _ok(
                await call(
                    "skyrim_container_create",
                    target=PLUGIN_NAME,
                    editor_id="E2EChest",
                    items=[
                        {"item": "$lootList", "count": 1},
                        {"item": "FixturePotion", "count": 2},
                        {"item": "PackGem", "count": 1},
                    ],
                    weight=15.0,
                    flags=["respawns"],
                    symbol="$chest",
                    plan_id=plan_id,
                ),
                "container",
            )
            assert chest["status"] == "pending"
            assert chest["addedMasters"] == []
            assert chest["mastersAfter"] == ["Skyrim.esm", MASTER_EXTRA]

            chest_ref = _ok(
                await call(
                    "skyrim_place_reference",
                    target=PLUGIN_NAME,
                    base="$chest",
                    cell="$intCell",
                    position=[1.0, 2.0, 3.0],
                    persistent=True,
                    editor_id="E2EChestRef",
                    symbol="$chestRef",
                    plan_id=plan_id,
                ),
                "container reference",
            )
            assert chest_ref["status"] == "pending"

            npc = _ok(
                await call(
                    "skyrim_npc_create",
                    target=PLUGIN_NAME,
                    template="FixtureNpcTemplate",
                    template_plugin="Skyrim.esm",
                    editor_id="E2EHero",
                    name="E2E Hero",
                    race="NordRace",
                    class_id="WarriorClass",
                    outfit="TestOutfit",
                    voice="MaleNordVoice",
                    factions=[{"faction": "TestFaction", "rank": 1}],
                    inventory=[
                        {"item": "$lootList", "count": 1},
                        {"item": "FixturePotion", "count": 2},
                    ],
                    cell="$intCell",
                    position=[5.0, 6.0, 7.0],
                    rotation=[0.0, 0.0, 0.5],
                    scale=1.1,
                    persistent=True,
                    placement_editor_id="E2EHeroRef",
                    placement_symbol="$npcRef",
                    symbol="$npc",
                    plan_id=plan_id,
                ),
                "npc",
            )
            assert npc["status"] == "pending"
            assert npc["placement"]["signature"] == "ACHR"

            next_quest = _ok(
                await call(
                    "skyrim_quest_create",
                    target=PLUGIN_NAME,
                    editor_id="E2ENextQuest",
                    name="E2E Next Quest",
                    symbol="$nextQuest",
                    plan_id=plan_id,
                ),
                "next quest",
            )
            assert next_quest["status"] == "pending"

            quest = _ok(
                await call(
                    "skyrim_quest_create",
                    target=PLUGIN_NAME,
                    editor_id="E2EQuest",
                    name="E2E Main Quest",
                    flags=["Start Game Enabled", "Run Once"],
                    priority=60,
                    quest_type="Side Quest",
                    form_version=2,
                    event="SCPT",
                    filter="E2E",
                    stages=[
                        {
                            "stage": 10,
                            "flags": ["Start Up Stage"],
                            "log_entries": [
                                {
                                    "text": "The E2E stage is complete.",
                                    "complete_quest": True,
                                    "next_quest": "$nextQuest",
                                }
                            ],
                        },
                        {
                            "stage": 20,
                            "flags": ["Shut Down Stage"],
                            "log_entries": [
                                {"text": "The E2E quest failed.", "fail_quest": True}
                            ],
                        },
                    ],
                    objectives=[
                        {
                            "objective": 10,
                            "display_text": "Find the E2E hero.",
                            "targets": [{"alias": "$heroAlias"}],
                        }
                    ],
                    aliases=[
                        {
                            "alias": 1,
                            "name": "Hero",
                            "symbol": "$heroAlias",
                            "flags": ["Stores Text", "Optional"],
                            "forced_reference": "$npcRef",
                            "scripts": [
                                {
                                    "name": "E2EAliasScript",
                                    "properties": [
                                        {
                                            "name": "HeroNpc",
                                            "type": "Object",
                                            "value": "$npc",
                                        }
                                    ],
                                }
                            ],
                        },
                        {
                            "alias": 2,
                            "name": "Guide",
                            "symbol": "$guideAlias",
                            "unique_actor": "$npc",
                        },
                    ],
                    scripts=[
                        {
                            "name": "E2EQuestScript",
                            "properties": [
                                {
                                    "name": "HomeWorld",
                                    "type": "Object",
                                    "value": "$world",
                                },
                                {"name": "StageCounter", "type": "Int", "value": 3},
                            ],
                        }
                    ],
                    fragments=[
                        {
                            "stage": 10,
                            "log_entry": 0,
                            "scriptName": "QF_E2EQuest",
                            "fragmentName": "Fragment_10_0",
                        }
                    ],
                    fragment_file="QF_E2EQuest",
                    symbol="$quest",
                    plan_id=plan_id,
                ),
                "quest",
            )
            assert quest["status"] == "pending"
            assert quest["nextQuests"][0]["nextQuest"]["formId"] == next_quest["formId"]

            dialogue = _ok(
                await call(
                    "skyrim_dialogue_create",
                    target=PLUGIN_NAME,
                    editor_id="E2ETopic",
                    name="E2E Topic",
                    quest="$quest",
                    priority=60.0,
                    flags=1,
                    category="Combat",
                    subtype_name="CUST",
                    symbol="$topic",
                    responses=[
                        {
                            "editor_id": "E2ELine1",
                            "symbol": "$line1",
                            "text": "Welcome to the end-to-end test.",
                            "speaker": "$npc",
                            "flags": ["Say once"],
                            "reset_hours": 12,
                            "favor": "Small",
                            "prompt": "Ask about the E2E quest",
                            "link_to": "$line2",
                            "walk_away_topic": "$topic",
                        },
                        {
                            "editor_id": "E2ELine2",
                            "symbol": "$line2",
                            "text": "Goodbye from the E2E hero.",
                            "speaker": "$npc",
                            "previous_info": "$line1",
                        },
                    ],
                    plan_id=plan_id,
                ),
                "dialogue",
            )
            assert dialogue["status"] == "pending"
            assert dialogue["responseCount"] == 2

            package = _ok(
                await call(
                    "skyrim_package_create",
                    target=PLUGIN_NAME,
                    editor_id="E2EHeroPackage",
                    owner_quest="$quest",
                    link_npc="$npc",
                    schedule={
                        "month": -1,
                        "day_of_week": "weekdays",
                        "date": 0,
                        "hour": 8,
                        "minute": 30,
                        "duration": 120,
                    },
                    locations=[
                        {
                            "type": "in_cell",
                            "cell": "$intCell",
                            "radius": 128,
                            "activity_id": 0,
                        }
                    ],
                    targets=[
                        {
                            "type": "specific_reference",
                            "target": "$staticRef",
                            "count": 0,
                            "activity_id": 1,
                        }
                    ],
                    data_inputs=[{"type": "Bool", "value": True, "activity_id": 2}],
                    procedures=[
                        {
                            "branch_type": "Procedure",
                            "procedure_type": "Sandbox",
                            "flags": 1,
                            "data_inputs": [0, 1, 2],
                        }
                    ],
                    symbol="$pkg",
                    plan_id=plan_id,
                ),
                "package",
            )
            assert package["status"] == "pending"
            assert package["packageCreate"]["linkedNpcs"][0]["added"] is True

            scene = _ok(
                await call(
                    "skyrim_scene_create",
                    target=PLUGIN_NAME,
                    editor_id="E2EScene",
                    flags=["Begin on Quest Start", "Show All Text"],
                    quest="$quest",
                    actors=[
                        {
                            "alias": "Hero",
                            "flags": ["Optional"],
                            "behaviour_flags": ["Death End"],
                        },
                        {"npc": "$npc"},
                    ],
                    phases=[
                        {
                            "name": "Greeting",
                            "editor_width": 120,
                            "start_conditions": [
                                {
                                    "operator": "==",
                                    "comparisonValue": 1.0,
                                    "function": 10,
                                    "parameter1": 0,
                                }
                            ],
                            "completion_conditions": [
                                {
                                    "operator": "==",
                                    "comparisonValue": 2.0,
                                    "function": 12,
                                    "parameter1": 0,
                                }
                            ],
                        },
                        {"name": "Farewell", "editor_width": 240},
                    ],
                    actions=[
                        {
                            "type": "Dialogue",
                            "name": "Greet",
                            "actor": "Hero",
                            "start_phase": 0,
                            "end_phase": 0,
                            "topic": "$topic",
                        },
                        {
                            "type": "Dialogue",
                            "name": "Reply",
                            "actor": "Hero",
                            "start_phase": 0,
                            "end_phase": 1,
                            "response": "$line1",
                        },
                        {
                            "type": "Package",
                            "name": "Walk",
                            "actor": "Hero",
                            "start_phase": 1,
                            "end_phase": 1,
                            "packages": ["$pkg"],
                        },
                        {
                            "type": "Timer",
                            "name": "Wait",
                            "actor": 2,
                            "start_phase": 1,
                            "end_phase": 1,
                            "duration_seconds": 2.5,
                        },
                    ],
                    scripts=[
                        {
                            "name": "E2ESceneScript",
                            "properties": [
                                {"name": "Counter", "type": "Int", "value": 7}
                            ],
                        }
                    ],
                    fragments=[
                        {
                            "kind": "begin",
                            "scriptName": "SF_E2EScene",
                            "fragmentName": "Fragment_Begin",
                        },
                        {
                            "kind": "phase",
                            "phase": 0,
                            "phaseFlag": 1,
                            "scriptName": "SF_E2EScene",
                            "fragmentName": "Fragment_Phase0Start",
                        },
                    ],
                    fragment_file="SF_E2EScene",
                    symbol="$scene",
                    plan_id=plan_id,
                ),
                "scene",
            )
            assert scene["status"] == "pending"
            assert scene["verification"]["verified"] is True
            assert scene["actions"][1]["response"]["editorId"] == "E2ELine1"
            assert scene["actors"][1]["link"]["aliasName"] == "Guide"

            landscape = _ok(
                await call(
                    "skyrim_landscape_create",
                    target=PLUGIN_NAME,
                    cell="$extCell",
                    editor_id="E2ELandscape",
                    heightmap=[[20.0 for _ in range(33)] for _ in range(33)],
                    layers=[
                        {"kind": "base", "quadrant": 0, "texture": "DirtTexture"},
                        {
                            "kind": "alpha",
                            "quadrant": 0,
                            "layer": 0,
                            "texture": "StoneTexture",
                            "samples": [
                                {"position": 0, "opacity": 0.75},
                                {"position": 1, "opacity": 0.25},
                            ],
                        },
                    ],
                    symbol="$landscape",
                    plan_id=plan_id,
                ),
                "landscape",
            )
            assert landscape["status"] == "pending"

            navmesh = _ok(
                await call(
                    "skyrim_navmesh_create",
                    target=PLUGIN_NAME,
                    cell="$intCell",
                    editor_id="E2EInteriorNavmesh",
                    vertices=[
                        [0.0, 0.0, 0.0],
                        [100.0, 0.0, 0.0],
                        [100.0, 100.0, 0.0],
                        [0.0, 100.0, 0.0],
                    ],
                    triangles=[
                        {"vertices": [0, 1, 2]},
                        {"vertices": [0, 2, 3]},
                    ],
                    door_triangles=[{"triangle": 0, "door": "$chestRef"}],
                    cover_triangles=[1],
                    base_objects=["$static"],
                    preferred_connectors=[0, 1],
                    non_connectors=[2],
                    symbol="$navmesh",
                    plan_id=plan_id,
                ),
                "navmesh",
            )
            assert navmesh["status"] == "pending"
            assert navmesh["navi"]["action"] == "created"

            # The composed plan has not changed the target yet.
            before_apply = target.read_bytes()
            plan_preview = _ok(
                await call("skyrim_edit_preview", plan_id=plan_id),
                "plan preview",
            )
            assert plan_preview["status"] == "pending"
            assert plan_preview["validation"]["ok"] is True
            assert target.read_bytes() == before_apply

            applied_plan = _ok(
                await call("skyrim_edit_apply", plan_id=plan_id),
                "plan apply",
            )
            assert applied_plan["status"] == "applied"
            assert target.read_bytes() != before_apply

            # 4. Reopen with bethkit and verify structure, records, and refs.
            info = editing.inspect_plugin(target)
            assert info["masters"] == ["Skyrim.esm", MASTER_EXTRA]
            assert info["description"] == DESCRIPTION
            assert info["flags"] == 0
            assert info["groupCount"] >= 10

            parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
            assert parsed.masters == ["Skyrim.esm", MASTER_EXTRA]
            records = _plugin_records(target)
            by_editor = {
                record["editorId"]: record
                for record in records
                if record["editorId"]
            }
            expected_signatures = {
                "E2EWorldspace": b"WRLD",
                "E2EExteriorCell": b"CELL",
                "E2EInteriorCell": b"CELL",
                "E2EStatic": b"STAT",
                "E2EStaticRef": b"REFR",
                "E2ELootList": b"LVLI",
                "E2EChest": b"CONT",
                "E2EChestRef": b"REFR",
                "E2EHero": b"NPC_",
                "E2EHeroRef": b"ACHR",
                "E2ENextQuest": b"QUST",
                "E2EQuest": b"QUST",
                "E2ETopic": b"DIAL",
                "E2ELine1": b"INFO",
                "E2ELine2": b"INFO",
                "E2EHeroPackage": b"PACK",
                "E2EScene": b"SCEN",
                "E2ELandscape": b"LAND",
                "E2EInteriorNavmesh": b"NAVM",
            }
            for editor_id, signature in expected_signatures.items():
                assert editor_id in by_editor, f"missing authored record {editor_id}"
                assert by_editor[editor_id]["signature"] == signature
            # Unique local FormIDs for all authored records, including NAVI.
            local_form_ids = [
                record["formId"] for record in records if record["formId"] >> 24 == 2
            ]
            assert len(local_form_ids) == len(set(local_form_ids))
            assert len(local_form_ids) >= len(expected_signatures)
            assert any(
                record["signature"] == b"NAVI" and record["editorId"] is None
                for record in records
            )

            # Worldspace and cell group structure with master-slot remap.
            world_id = by_editor["E2EWorldspace"]["formId"]
            assert by_editor["E2EWorldspace"]["groups"][0][0] == 0
            world_group = next(
                group
                for group in parsed.children
                if isinstance(group, editing.RawGroup)
                and group.group_type == 0
                and group.label == b"WRLD"
            )
            child_groups = [
                child
                for child in world_group.children
                if isinstance(child, editing.RawGroup)
                and child.group_type == 1
            ]
            assert child_groups
            assert child_groups[0].label == struct.pack("<I", world_id)
            world_values = _snapshot_values(target, world_id)
            assert world_values["WRLD/9:Climate/payload"] == [0x00000902]
            assert world_values["WRLD/10:Water/payload"] == [0x00000903]

            # Cells exist in the expected interior and exterior hierarchies.
            ext_id = by_editor["E2EExteriorCell"]["formId"]
            int_id = by_editor["E2EInteriorCell"]["formId"]
            assert by_editor["E2EExteriorCell"]["groups"][:4] == [
                (0, b"WRLD".hex()),
                (1, struct.pack("<I", world_id).hex()),
                (4, struct.pack("<hh", -1, 0).hex()),
                (5, struct.pack("<hh", -1, 0).hex()),
            ]
            assert by_editor["E2EInteriorCell"]["groups"][:3] == [
                (0, b"CELL".hex()),
                (2, struct.pack("<I", 0).hex()),
                (3, struct.pack("<I", 0).hex()),
            ]

            # Static reference resolves to the created STAT in the exterior cell.
            static_id = by_editor["E2EStatic"]["formId"]
            static_ref_id = by_editor["E2EStaticRef"]["formId"]
            static_ref_raw = _raw_subrecords(target, static_ref_id)
            assert static_ref_raw[b"NAME"] == [struct.pack("<I", static_id)]
            assert static_ref_raw[b"DATA"] == [
                struct.pack("<6f", 10.0, 20.0, 30.0, 0.0, 0.0, 0.0)
            ]
            assert by_editor["E2EStaticRef"]["groups"][-2:] == [
                (6, struct.pack("<I", ext_id).hex()),
                (8, struct.pack("<I", ext_id).hex()),
            ]

            # Leveled list, container, and extra-master item references.
            loot_id = by_editor["E2ELootList"]["formId"]
            chest_id = by_editor["E2EChest"]["formId"]
            chest_ref_id = by_editor["E2EChestRef"]["formId"]
            chest_raw = _raw_subrecords(target, chest_id)
            assert chest_raw[b"CNTO"][0] == struct.pack("<Ii", loot_id, 1)
            assert chest_raw[b"CNTO"][1] == struct.pack("<Ii", 0x00000909, 2)
            assert chest_raw[b"CNTO"][2] == struct.pack("<Ii", 0x01000800, 1)
            assert _raw_subrecords(target, chest_ref_id)[b"NAME"] == [
                struct.pack("<I", chest_id)
            ]
            assert by_editor["E2EChestRef"]["groups"][-2:] == [
                (6, struct.pack("<I", int_id).hex()),
                (8, struct.pack("<I", int_id).hex()),
            ]

            # NPC placement and package link.
            npc_id = by_editor["E2EHero"]["formId"]
            npc_ref_id = by_editor["E2EHeroRef"]["formId"]
            package_id = by_editor["E2EHeroPackage"]["formId"]
            npc_raw = _raw_subrecords(target, npc_id)
            assert npc_raw[b"RNAM"] == [struct.pack("<I", 0x00000904)]
            assert npc_raw[b"CNAM"] == [struct.pack("<I", 0x00000905)]
            assert struct.pack("<I", package_id) in npc_raw[b"PKID"]
            assert struct.pack("<I", 0x0000090C) in npc_raw[b"PKID"]
            npc_ref_raw = _raw_subrecords(target, npc_ref_id)
            assert npc_ref_raw[b"NAME"] == [struct.pack("<I", npc_id)]
            package_raw = _raw_subrecords(target, package_id)
            quest_id = by_editor["E2EQuest"]["formId"]
            assert package_raw[b"QNAM"] == [struct.pack("<I", quest_id)]

            # Dialogue topic and responses link to quest, NPC, and each other.
            topic_id = by_editor["E2ETopic"]["formId"]
            line1_id = by_editor["E2ELine1"]["formId"]
            line2_id = by_editor["E2ELine2"]["formId"]
            topic_raw = _raw_subrecords(target, topic_id)
            assert topic_raw[b"QNAM"] == [struct.pack("<I", quest_id)]
            assert topic_raw[b"TIFC"] == [struct.pack("<I", 2)]
            assert by_editor["E2ETopic"]["groups"][0] == (0, b"DIAL".hex())
            line1_raw = _raw_subrecords(target, line1_id)
            line2_raw = _raw_subrecords(target, line2_id)
            assert line1_raw[b"ANAM"] == [struct.pack("<I", npc_id)]
            assert line1_raw[b"TCLT"] == [struct.pack("<I", line2_id)]
            assert line1_raw[b"TWAT"] == [struct.pack("<I", topic_id)]
            assert line2_raw[b"PNAM"] == [struct.pack("<I", line1_id)]
            dialogue_groups = [
                (group_type, label)
                for group_type, label in by_editor["E2ELine1"]["groups"]
            ]
            assert dialogue_groups[-1] == (7, struct.pack("<I", topic_id).hex())

            # Quest links to next quest, aliases, objectives, and VMAD props.
            next_quest_id = by_editor["E2ENextQuest"]["formId"]
            quest_raw = _raw_subrecords(target, quest_id)
            assert quest_raw[b"NAM0"] == [struct.pack("<I", next_quest_id)]
            assert quest_raw[b"ALFR"] == [struct.pack("<I", npc_ref_id)]
            assert quest_raw[b"ALUA"] == [struct.pack("<I", npc_id)]
            assert quest_raw[b"NEXT"] == [b""]
            vmad = parse_vmad(quest_raw[b"VMAD"][0], record_type="QUST")
            assert {script["name"] for script in vmad["scripts"]} >= {
                "E2EQuestScript"
            }
            assert vmad["fragments"]["fragments"][0]["scriptName"] == "QF_E2EQuest"

            scene_id = by_editor["E2EScene"]["formId"]
            scene_raw = _raw_subrecords(target, scene_id)
            assert struct.pack("<I", quest_id) in scene_raw[b"PNAM"]
            assert struct.pack("<I", topic_id) in scene_raw[b"DATA"]
            assert struct.pack("<I", package_id) in scene_raw[b"PNAM"] or (
                struct.pack("<I", package_id) in scene_raw[b"DATA"]
            )

            # Landscape and navmesh links inside exterior/interior cells.
            land_id = by_editor["E2ELandscape"]["formId"]
            assert by_editor["E2ELandscape"]["groups"][-2:] == [
                (6, struct.pack("<I", ext_id).hex()),
                (9, struct.pack("<I", ext_id).hex()),
            ]
            land_values = _snapshot_values(target, land_id)
            assert land_values[
                "LAND/4:Layers/repeat/0:Layer/0:Base Layer/0:Base Layer Header/payload/0:Texture"
            ] == [0x00000900]
            assert land_values[
                "LAND/4:Layers/repeat/0:Layer/1:Alpha Layer/0:Alpha Layer Header/payload/0:Texture"
            ] == [0x00000901]

            navm_id = by_editor["E2EInteriorNavmesh"]["formId"]
            assert by_editor["E2EInteriorNavmesh"]["groups"][-2:] == [
                (6, struct.pack("<I", int_id).hex()),
                (9, struct.pack("<I", int_id).hex()),
            ]
            navm_raw = _raw_subrecords(target, navm_id)
            assert navm_raw[b"ONAM"] == [struct.pack("<I", static_id)]
            assert navm_raw[b"PNAM"] == [struct.pack("<HH", 0, 1)]
            assert navm_raw[b"NNAM"] == [struct.pack("<H", 2)]
            nvnm = editing.parse_nvnm_payload(navm_raw[b"NVNM"][0])
            assert nvnm["parentCell"] == int_id
            assert nvnm["doorTriangles"][0]["door"] == chest_ref_id
            assert nvnm["vertices"][0] == [0.0, 0.0, 0.0]

            # 5. Install into the temporary Data folder and refresh the index.
            first_install = _ok(
                await call("skyrim_plugin_install", plugin=PLUGIN_NAME),
                "first install",
            )
            installed_target = data_dir / PLUGIN_NAME
            assert installed_target.is_file()
            assert first_install["installed"] is True
            assert first_install["overwroteExisting"] is False
            assert first_install["backupId"] is None
            assert first_install["indexRefresh"]["refreshed"] is True
            assert first_install["indexRefresh"]["running"] is False
            assert first_install["indexRefresh"]["errors"] == []
            first_installed_bytes = installed_target.read_bytes()
            assert first_installed_bytes == target.read_bytes()

            status_after_install = _ok(
                await call("skyrim_status"), "status after install"
            )
            assert status_after_install["index"]["plugins"] == 3
            order_after_install = _ok(
                await call("skyrim_load_order"), "load order after install"
            )
            assert any(
                item["plugin"].lower() == PLUGIN_NAME.lower()
                for item in order_after_install["plugins"]
            )

            resolved = _ok(
                await call("skyrim_batch_resolve", queries=list(expected_signatures)),
                "batch resolve authored records",
            )
            resolved_by_query = {
                entry["query"]: entry for entry in resolved["results"]
            }
            for editor_id, signature in expected_signatures.items():
                entry = resolved_by_query[editor_id]
                assert entry["signature"] == signature.decode("ascii")
                assert entry["definitionPlugin"].lower() == PLUGIN_NAME.lower()
                assert entry["winningPlugin"].lower() == PLUGIN_NAME.lower()

            validation = _ok(
                await call("skyrim_validate_mod", plugin=PLUGIN_NAME),
                "validate installed plugin",
            )
            assert validation["missingMasters"] == [], validation
            assert validation["summary"]["bySeverity"]["error"] == 0, validation
            assert validation["summary"]["total"] == 0, validation
            assert validation.get("warnings", []) == [], validation

            references = _ok(
                await call("skyrim_find_references", query="E2EHero"),
                "find references to NPC",
            )
            referencing = {
                entry["signature"]
                for entry in references["referencedBy"]["results"]
            }
            assert {"INFO", "QUST"}.issubset(referencing), references
            quest_refs = _ok(
                await call("skyrim_find_references", query="E2EQuest"),
                "find references to quest",
            )
            quest_referencing = {
                entry["signature"]
                for entry in quest_refs["referencedBy"]["results"]
            }
            assert {"DIAL", "PACK", "SCEN"}.issubset(
                quest_referencing
            ), quest_refs

            # 6. Author an addendum via MCP, then install over the existing file.
            addendum = _ok(
                await call(
                    "skyrim_record_create",
                    target=PLUGIN_NAME,
                    signature="STAT",
                    editor_id="E2EAddendum",
                    subrecords=[
                        {"signature": "DATA", "payload": {"bytes": [2, 0, 0, 0]}},
                        {"signature": "OBND", "payload": {"bytes": [0] * 12}},
                        {"signature": "MODS", "payload": {"bytes": [0, 0, 0, 0]}},
                    ],
                    apply=True,
                ),
                "addendum record",
            )
            assert addendum["status"] == "applied"
            assert target.read_bytes() != first_installed_bytes

            second_install = _ok(
                await call(
                    "skyrim_plugin_install",
                    plugin=PLUGIN_NAME,
                    expected_target_sha256=first_install["targetStamp"]["sha256"],
                ),
                "second install",
            )
            assert second_install["installed"] is True
            assert second_install["overwroteExisting"] is True
            assert second_install["backupId"]
            assert second_install["backup"]["kind"] == "install"
            backup_path = Path(second_install["backup"]["backupPath"])
            assert backup_path.is_file()
            assert backup_path.resolve().is_relative_to(home.resolve())
            assert backup_path.read_bytes() == first_installed_bytes
            assert installed_target.read_bytes() == target.read_bytes()
            assert second_install["indexRefresh"]["refreshed"] is True
            assert second_install["indexRefresh"]["running"] is False
            assert second_install["indexRefresh"]["errors"] == []

            addendum_resolved = _ok(
                await call("skyrim_resolve", query="E2EAddendum"),
                "resolve addendum after reindex",
            )
            assert addendum_resolved["definitionPlugin"].lower() == PLUGIN_NAME.lower()

    asyncio.run(scenario())

    # Environment isolation: nothing touched outside the temporary tree.
    assert all(
        Path(path).resolve().is_relative_to(authoring_env["tmp"].resolve())
        for path in (home, workspace, data_dir)
    )


def test_authoring_and_install_failures_leave_no_partial_destinations(
    authoring_env: dict[str, Any],
) -> None:
    data_dir: Path = authoring_env["data_dir"]
    workspace: Path = authoring_env["workspace"]
    home: Path = authoring_env["home"]

    async def scenario() -> None:
        async with _mcp_session() as call:
            _ok(
                await call("skyrim_configure", data_dir=str(data_dir)),
                "configure",
            )
            plugin = "FailureCase.esp"
            created = _ok(
                await call(
                    "skyrim_plugin_create",
                    name=plugin,
                    masters=["Skyrim.esm"],
                    description="Failure safety",
                    apply=True,
                ),
                "create failure case plugin",
            )
            assert created["status"] == "applied"
            target = workspace / plugin
            initial = target.read_bytes()

            # Invalid authoring calls fail before a plan or target change.
            bad_container = await call(
                "skyrim_container_create",
                target=plugin,
                editor_id="BadChest",
                items=[{"item": "MissingItem"}],
            )
            assert bad_container.get("ok") is False
            assert bad_container.get("errorType") == "reference_not_found"
            assert target.read_bytes() == initial
            assert not (workspace / "FailureCase.esp.tmp").exists()

            bad_world = await call(
                "skyrim_worldspace_create",
                target=plugin,
                name="Bad World",
                editor_id="BadWorld",
                climate="MissingClimate",
            )
            assert bad_world.get("ok") is False
            assert bad_world.get("errorType") == "reference_not_found"
            assert target.read_bytes() == initial

            # A stale pending plan fails on apply without changing the target.
            plan_a = _ok(
                await call(
                    "skyrim_container_create",
                    target=plugin,
                    editor_id="ChestA",
                    items=[{"item": "FixtureSword", "count": 1}],
                ),
                "pending plan A",
            )
            plan_b = _ok(
                await call(
                    "skyrim_container_create",
                    target=plugin,
                    editor_id="ChestB",
                    items=[{"item": "FixtureSword", "count": 1}],
                ),
                "pending plan B",
            )
            applied_b = _ok(
                await call("skyrim_edit_apply", plan_id=plan_b["planId"]),
                "apply plan B",
            )
            assert applied_b["status"] == "applied"
            after_b = target.read_bytes()
            assert after_b != initial
            stale = await call("skyrim_edit_apply", plan_id=plan_a["planId"])
            assert stale.get("ok") is False
            assert stale.get("errorType") == "stale_file"
            assert target.read_bytes() == after_b
            _assert_no_tmp_files(workspace)
            reopened = editing.inspect_plugin(target)
            assert reopened["description"] == "Failure safety"

            # Install refusal and validation failure preserve an existing file.
            refuse_plugin = "RefuseOverwrite.esp"
            created_refuse = _ok(
                await call(
                    "skyrim_plugin_create",
                    name=refuse_plugin,
                    masters=["Skyrim.esm"],
                    apply=True,
                ),
                "create refuse plugin",
            )
            assert created_refuse["status"] == "applied"
            sentinel = b"existing destination sentinel"
            destination = data_dir / refuse_plugin
            destination.write_bytes(sentinel)
            refused = await call(
                "skyrim_plugin_install",
                plugin=refuse_plugin,
                overwrite=False,
            )
            assert refused.get("ok") is False
            assert refused.get("errorType") == "target_exists"
            assert destination.read_bytes() == sentinel
            _assert_no_tmp_files(data_dir)

            broken = workspace / "BrokenInstall.esp"
            broken.write_bytes(b"not a valid plugin")
            broken_dest = data_dir / "BrokenInstall.esp"
            broken_dest.write_bytes(sentinel)
            failed_install = await call(
                "skyrim_plugin_install",
                plugin="BrokenInstall.esp",
            )
            assert failed_install.get("ok") is False
            assert failed_install.get("errorType") in (
                "validation_failed",
                "invalid_plugin",
            )
            assert broken_dest.read_bytes() == sentinel
            _assert_no_tmp_files(data_dir)

    asyncio.run(scenario())
    assert home.is_dir()


def test_install_replace_failure_keeps_existing_destination(
    authoring_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir: Path = authoring_env["data_dir"]
    workspace: Path = authoring_env["workspace"]
    plugin = "AtomicFail.esp"
    destination = data_dir / plugin
    sentinel = b"previous installed plugin bytes"
    destination.write_bytes(sentinel)

    async def prepare() -> None:
        async with _mcp_session() as call:
            _ok(
                await call("skyrim_configure", data_dir=str(data_dir)),
                "configure",
            )
            created = _ok(
                await call(
                    "skyrim_plugin_create",
                    name=plugin,
                    masters=["Skyrim.esm"],
                    description="Atomic failure check",
                    apply=True,
                ),
                "create atomic failure plugin",
            )
            assert created["status"] == "applied"
            assert (workspace / plugin).is_file()

    asyncio.run(prepare())

    real_replace = editing_plugins.os.replace

    def fail_destination_replace(source: Any, target: Any, *args: Any, **kwargs: Any) -> None:
        if Path(target).resolve() == destination.resolve():
            raise OSError("simulated replace failure")
        real_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(editing_plugins.os, "replace", fail_destination_replace)

    async def attempt_install() -> dict[str, Any]:
        async with _mcp_session() as call:
            return await call("skyrim_plugin_install", plugin=plugin)

    failed = asyncio.run(attempt_install())
    assert failed.get("ok") is False
    assert "simulated replace failure" in str(failed.get("error"))
    assert destination.read_bytes() == sentinel
    _assert_no_tmp_files(data_dir)
    assert sorted(child.name for child in data_dir.iterdir() if child.is_file()) == [
        "Additional.esm",
        "AtomicFail.esp",
        "Skyrim.esm",
    ]
