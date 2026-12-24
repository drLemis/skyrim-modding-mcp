"""Tests for LAND landscape creation, editing, layers, and cell links."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from typing import Any

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import EditingError, RawGroup, RawRecord

WRLD_FORM_ID = 0x01000900
LTEX_DIRT = 0x01000800
LTEX_STONE = 0x01000801
LTEX_MUD = 0x01000802


def _sub(signature: bytes, payload: bytes) -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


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


def _simple(signature: bytes, form_id: int, editor_id: str) -> bytes:
    return _record(
        signature,
        form_id,
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00"),
    )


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
    flags: int = 0,
) -> bytes:
    body = b"".join(groups)
    subrecords = _sub(
        b"HEDR", struct.pack("<fII", 1.71, _count_records(body), 0x1000)
    )
    for master in masters:
        subrecords += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        subrecords += _sub(b"DATA", b"\x00" * 8)
    subrecords += _sub(b"SNAM", b"Synthetic landscape plugin\x00")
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


def _wrld_record(form_id: int, editor_id: str, name: str = "World") -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00") + _sub(
        b"FULL", name.encode("utf-8") + b"\x00"
    )
    return _record(b"WRLD", form_id, payload)


def _base_target(
    workspace: Path,
    name: str = "Landscape.esp",
    *,
    masters: list[str] | None = None,
    flags: int = 0,
) -> Path:
    target = workspace / name
    master_list = ["Skyrim.esm"] if masters is None else masters
    target.write_bytes(
        _plugin_bytes(
            master_list,
            [
                _group(
                    b"WRLD",
                    [
                        _wrld_record(WRLD_FORM_ID, "TestWorld", "Test World"),
                        _group(
                            struct.pack("<I", WRLD_FORM_ID),
                            [],
                            group_type=1,
                        ),
                    ],
                ),
                _group(
                    b"LTEX",
                    [
                        _simple(b"LTEX", LTEX_DIRT, "DirtTexture"),
                        _simple(b"LTEX", LTEX_STONE, "StoneTexture"),
                        _simple(b"LTEX", LTEX_MUD, "MudTexture"),
                    ],
                ),
            ],
            flags=flags,
        )
    )
    return target


def _add_exterior_cell(
    target: Path,
    *,
    editor_id: str = "ExteriorCell",
    form_id: int | None = None,
) -> int:
    plan = editing.create_cell(
        target,
        name="Exterior Cell",
        editor_id=editor_id,
        form_id=form_id,
        worldspace="TestWorld",
        grid={"x": 3, "y": -2, "flags": 1},
        apply=True,
    )
    assert plan["status"] == "applied"
    return int(plan["rawFormId"])


def _flat_heights(base: float = 100.0, step: float = 0.05) -> list[list[float]]:
    return [
        [base + step * (row * 33 + column) for column in range(33)]
        for row in range(33)
    ]


def _decode_vhgt(payload: bytes) -> list[float]:
    assert len(payload) == 1096
    offset = struct.unpack_from("<f", payload, 0)[0]
    current = offset
    heights: list[float] = []
    for index in range(1089):
        delta = struct.unpack_from("<b", payload, 4 + index)[0]
        current += delta * (8.0 / 255.0)
        heights.append(current)
    return heights


def _raw_subrecords(path: Path, form_id: int) -> list[tuple[bytes, bytes]]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        return [
            (
                bytes(record.subrecord_at(index).signature),
                bytes(record.subrecord_at(index).raw_bytes),
            )
            for index in range(record.subrecord_count())
        ]


def _snapshot_values(path: Path, form_id: int) -> dict[str, list[Any]]:
    catalog = bk.SchemaCatalog.embedded()
    package = catalog.package(bk.Game.SKYRIM_SE)
    context = bk.SemanticContext(package)
    result: dict[str, list[Any]] = {}
    try:
        with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
            record = plugin.find_record(form_id)
            assert record is not None
            snapshot = context.snapshot(record, localized=plugin.is_localized)
    finally:
        context.close()
        package.close()
        catalog.close()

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
                result.setdefault(str(schema_path), []).append(getattr(value, "value", None))

    for field in snapshot.fields:
        walk(field.value)
    return result


def _find_land_path(
    parsed: editing.ParsedPlugin, raw_form_id: int
) -> tuple[RawRecord, list[RawGroup], list[Any], int] | None:
    def walk(children: Any, path: list[RawGroup]):
        for index, child in enumerate(children):
            if isinstance(child, RawGroup):
                found = walk(child.children, path + [child])
                if found is not None:
                    return found
            elif (
                isinstance(child, RawRecord)
                and child.form_id == raw_form_id
                and child.signature == b"LAND"
            ):
                return child, path, children, index
        return None

    return walk(parsed.children, [])


def _parse_layers_from_subrecords(
    subrecords: list[tuple[bytes, bytes]]
) -> list[dict[str, Any]]:
    layers: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for signature, payload in subrecords:
        if signature in (b"BTXT", b"ATXT"):
            raw, quadrant, unused, layer_index = struct.unpack("<IBBh", payload)
            current = {
                "kind": "base" if signature == b"BTXT" else "alpha",
                "texture": raw,
                "quadrant": quadrant,
                "unused": unused,
                "layer": layer_index,
                "samples": [],
            }
            layers.append(current)
        elif signature == b"VTXT":
            assert current is not None
            for offset in range(0, len(payload), 8):
                position, unused, opacity = struct.unpack_from("<HHf", payload, offset)
                current["samples"].append(
                    {"position": position, "unused": unused, "opacity": opacity}
                )
    return layers


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(path))
    return path


@pytest.fixture
def workspace(home: Path) -> Path:
    path = home / "workspace"
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_landscape_create_preview_apply_reopens_fields_layers_and_cell_link(
    home: Path, workspace: Path
) -> None:
    target = _base_target(workspace)
    cell_raw = _add_exterior_cell(target)
    before = target.read_bytes()

    plan = editing.create_landscape(
        "Landscape.esp",
        cell="ExteriorCell",
        editor_id="TestLandscape",
        heightmap=_flat_heights(),
        layers=[
            {"kind": "base", "quadrant": 0, "texture": "DirtTexture"},
            {
                "kind": "alpha",
                "quadrant": 0,
                "layer": 0,
                "texture": "StoneTexture",
                "samples": [
                    {"position": 0, "opacity": 1.0},
                    {"position": 1, "opacity": 0.5},
                ],
            },
            {"kind": "base", "quadrant": 1, "texture": "StoneTexture"},
            {
                "kind": "alpha",
                "quadrant": 1,
                "texture": "DirtTexture",
                "samples": [[2, 0.75], [3, 0.25, 7]],
            },
        ],
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["action"] == "landscape_create"
    assert plan["signature"] == "LAND"
    assert plan["formId"] == "0x01000804"
    assert plan["rawFormId"] == 0x01000804
    assert plan["editorId"] == "TestLandscape"
    assert plan["flags"] == 0x1F
    assert plan["cell"]["formId"] == f"0x{cell_raw:08X}"
    assert plan["cell"]["editorId"] == "ExteriorCell"
    assert plan["cell"]["interior"] is False
    assert plan["cell"]["grid"] == {"x": 3, "y": -2, "flags": 1}
    assert plan["heightmap"]["rows"] == 33
    assert plan["heightmap"]["columns"] == 33
    assert plan["heightmap"]["sampleCount"] == 1089
    assert plan["heightmap"]["minHeight"] == pytest.approx(100.0, abs=0.05)
    assert plan["heightmap"]["maxHeight"] == pytest.approx(154.4, abs=0.1)
    assert plan["layerCount"] == 4
    assert plan["baseLayerCount"] == 2
    assert plan["alphaLayerCount"] == 2
    assert plan["alphaSampleCount"] == 4
    assert [layer["kind"] for layer in plan["layers"]] == [
        "base",
        "alpha",
        "base",
        "alpha",
    ]
    assert plan["layers"][0]["texture"]["formId"] == "0x01000800"
    assert plan["layers"][1]["texture"]["formId"] == "0x01000801"
    assert plan["layers"][1]["samples"][1]["opacity"] == pytest.approx(0.5)
    assert plan["layers"][3]["layer"] == 0
    assert plan["layers"][3]["samples"][1]["unused"] == 7
    assert plan["verification"]["reopenedWith"] == "bethkit"
    assert plan["verification"]["recordFound"] is True
    assert plan["verification"]["heightmapVerified"] is True
    assert plan["verification"]["layersVerified"] is True
    assert plan["verification"]["cellLinkVerified"] is True
    assert plan["verification"]["cellExteriorVerified"] is True
    assert plan["verification"]["placementVerified"] is True
    assert plan["preview"]["helpers"]["plugin_records"]["available"] is True
    assert "Create LAND 0x01000804" in plan["preview"]["summary"]
    assert target.read_bytes() == before
    assert editing.list_plans()[0]["status"] == "pending"

    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert applied["backupId"]
    stored = applied.get("landscape") or (applied.get("metadata") or {}).get(
        "landscape"
    )
    assert stored["action"] == "landscape_create"
    assert stored["verification"]["schemaDecoded"] is True

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    found = _find_land_path(parsed, 0x01000804)
    assert found is not None
    record, ancestors, parent_children, _index = found
    assert record.signature == b"LAND"
    cell_label = struct.pack("<I", cell_raw)
    assert [(group.group_type, group.label) for group in ancestors[-2:]] == [
        (6, cell_label),
        (9, cell_label),
    ]
    assert [child.group_type for child in ancestors[-2].children] == [8, 9]
    assert ancestors[-2].children[-1] is ancestors[-1]

    subrecords = _raw_subrecords(target, 0x01000804)
    by_sig: dict[bytes, list[bytes]] = {}
    for signature, payload in subrecords:
        by_sig.setdefault(signature, []).append(payload)
    assert by_sig[b"DATA"] == [struct.pack("<I", 0x1F)]
    assert len(by_sig[b"VNML"][0]) == 3267
    assert len(by_sig[b"VHGT"][0]) == 1096
    assert len(by_sig[b"VCLR"][0]) == 3267
    heights = _decode_vhgt(by_sig[b"VHGT"][0])
    assert heights[0] == pytest.approx(100.0, abs=0.05)
    assert heights[1] == pytest.approx(100.05, abs=0.05)
    assert heights[33] == pytest.approx(101.65, abs=0.05)
    assert heights[-1] == pytest.approx(154.4, abs=0.1)
    assert [layer["kind"] for layer in _parse_layers_from_subrecords(subrecords)] == [
        "base",
        "alpha",
        "base",
        "alpha",
    ]
    layers = _parse_layers_from_subrecords(subrecords)
    assert layers[0]["texture"] == LTEX_DIRT
    assert layers[0]["quadrant"] == 0
    assert layers[0]["layer"] == -1
    assert layers[0]["unused"] == 0xA1
    assert layers[1]["texture"] == LTEX_STONE
    assert layers[1]["quadrant"] == 0
    assert layers[1]["layer"] == 0
    assert layers[1]["unused"] == 0xAD
    assert layers[1]["samples"] == [
        {"position": 0, "unused": 0, "opacity": 1.0},
        {"position": 1, "unused": 0, "opacity": 0.5},
    ]
    assert layers[3]["texture"] == LTEX_DIRT
    assert layers[3]["samples"][1] == {"position": 3, "unused": 7, "opacity": 0.25}

    values = _snapshot_values(target, 0x01000804)
    assert values["LAND/0:Flags/payload"] == [0x1F]
    assert values["LAND/2:Vertex Height Map/payload/0:Offset"][0] == pytest.approx(
        100.0, abs=0.01
    )
    assert values[
        "LAND/4:Layers/repeat/0:Layer/0:Base Layer/0:Base Layer Header/payload/0:Texture"
    ] == [LTEX_DIRT, LTEX_STONE]
    assert values[
        "LAND/4:Layers/repeat/0:Layer/1:Alpha Layer/0:Alpha Layer Header/payload/0:Texture"
    ] == [LTEX_STONE, LTEX_DIRT]
    assert values[
        "LAND/4:Layers/repeat/0:Layer/1:Alpha Layer/1:Alpha Layer Data/payload/element/0:Position"
    ] == [0, 1, 2, 3]
    assert values[
        "LAND/4:Layers/repeat/0:Layer/1:Alpha Layer/1:Alpha Layer Data/payload/element/2:Opacity"
    ] == pytest.approx([1.0, 0.5, 0.75, 0.25])
    assert editing.inspect_plugin(target)["masters"] == ["Skyrim.esm"]


def test_landscape_edit_heightmap_samples_layers_and_textures(
    home: Path, workspace: Path
) -> None:
    target = _base_target(workspace)
    cell_raw = _add_exterior_cell(target)
    created = editing.create_landscape(
        "Landscape.esp",
        cell=cell_raw,
        heightmap=_flat_heights(),
        layers={
            "0": {
                "base": "DirtTexture",
                "alpha": [
                    {
                        "texture": "StoneTexture",
                        "samples": [{"position": 0, "opacity": 1.0}],
                    }
                ],
            }
        },
        apply=True,
    )
    assert created["status"] == "applied"
    land_raw = created["rawFormId"]
    before = target.read_bytes()

    preview = editing.edit_landscape(
        "Landscape.esp",
        record=f"0x{land_raw:08X}",
        height_updates=[
            {"x": 0, "y": 0, "height": 99.9},
            [1, 0, 100.1],
            {"index": 33, "height": 101.75},
        ],
        layer_updates=[
            {
                "quadrant": 0,
                "layer": 0,
                "texture": "MudTexture",
                "samples": [
                    {"position": 10, "opacity": 0.8},
                    {"position": 11, "opacity": 0.4},
                ],
            }
        ],
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "landscape_edit"
    assert preview["changed"] is True
    assert preview["formId"] == f"0x{land_raw:08X}"
    assert preview["heightmap"]["firstHeight"] == pytest.approx(99.9, abs=0.05)
    assert preview["layers"][1]["texture"]["formId"] == "0x01000802"
    assert preview["layers"][1]["sampleCount"] == 2
    assert preview["verification"]["heightmapVerified"] is True
    assert preview["verification"]["layersVerified"] is True
    assert preview["verification"]["cellLinkVerified"] is True
    assert preview["cell"]["formId"] == f"0x{cell_raw:08X}"
    assert target.read_bytes() == before

    applied = editing.apply_plan(preview["planId"])
    assert applied["status"] == "applied"
    stored_edit = applied.get("landscape") or (applied.get("metadata") or {}).get(
        "landscape"
    )
    assert stored_edit["changed"] is True
    heights = _decode_vhgt(dict(_raw_subrecords(target, land_raw))[b"VHGT"])
    assert heights[0] == pytest.approx(99.9, abs=0.05)
    assert heights[1] == pytest.approx(100.1, abs=0.05)
    assert heights[33] == pytest.approx(101.75, abs=0.05)
    assert heights[1088] == pytest.approx(154.4, abs=0.1)
    layers = _parse_layers_from_subrecords(_raw_subrecords(target, land_raw))
    assert layers[0]["texture"] == LTEX_DIRT
    assert layers[1]["texture"] == LTEX_MUD
    assert layers[1]["samples"] == [
        {"position": 10, "unused": 0, "opacity": pytest.approx(0.8)},
        {"position": 11, "unused": 0, "opacity": pytest.approx(0.4)},
    ]

    # Replace the full heightmap and add a second quadrant with a quadrant map.
    replaced = editing.edit_landscape(
        "Landscape.esp",
        cell="ExteriorCell",
        heightmap=[[50.0 + column * 0.1 for column in range(33)] for _ in range(33)],
        layers={
            "0": {"base": "StoneTexture", "alpha": ["DirtTexture"]},
            "2": {"base": "MudTexture"},
        },
    )
    assert replaced["ok"] is True
    assert replaced["layers"][0]["kind"] == "base"
    assert replaced["layerCount"] == 3
    assert replaced["baseLayerCount"] == 2
    assert replaced["alphaLayerCount"] == 1
    assert replaced["heightmap"]["minHeight"] == pytest.approx(50.0, abs=0.05)
    assert replaced["heightmap"]["maxHeight"] == pytest.approx(53.2, abs=0.1)
    applied2 = editing.apply_plan(replaced["planId"])
    assert applied2["status"] == "applied"
    subrecords = _raw_subrecords(target, land_raw)
    assert _decode_vhgt(dict(subrecords)[b"VHGT"])[0] == pytest.approx(
        50.0, abs=0.05
    )
    layers2 = _parse_layers_from_subrecords(subrecords)
    assert [(layer["quadrant"], layer["kind"], layer["layer"]) for layer in layers2] == [
        (0, "base", -1),
        (0, "alpha", 0),
        (2, "base", -1),
    ]
    assert layers2[0]["texture"] == LTEX_STONE
    assert layers2[1]["texture"] == LTEX_DIRT
    assert layers2[2]["texture"] == LTEX_MUD

    # Clearing layers clears the layer flag.
    cleared = editing.edit_landscape(
        "Landscape.esp", record=land_raw, layers=[], apply=True
    )
    assert cleared["status"] == "applied"
    assert cleared["flags"] == 0x1B
    subrecords_after_clear = _raw_subrecords(target, land_raw)
    assert not any(
        signature in (b"BTXT", b"ATXT", b"VTXT")
        for signature, _ in subrecords_after_clear
    )


def test_landscape_plan_composition_symbols_masters_and_esl_rules(
    home: Path, workspace: Path
) -> None:
    target = _base_target(workspace, "PlanLandscape.esp")
    # Compose LTEX, exterior CELL, and linked LAND in one pending plan.
    dirt = editing.create_record(
        target,
        signature="LTEX",
        editor_id="PlanDirt",
        form_id="0x01000810",
        subrecords=[{"signature": "EDID", "payload": b"PlanDirt\x00"}],
        symbol="$planDirt",
    )
    assert dirt["status"] == "pending"
    plan_id = dirt["planId"]
    cell_plan = editing.create_cell(
        target,
        name="Plan Cell",
        editor_id="PlanExteriorCell",
        worldspace="TestWorld",
        grid={"x": 1, "y": 2},
        symbol="$planCell",
        plan_id=plan_id,
    )
    assert cell_plan["status"] == "pending"
    preview = editing.create_landscape(
        target,
        cell="$planCell",
        symbol="$land",
        form_id="0x01000820",
        heightmap=[[10.0 for _ in range(33)] for _ in range(33)],
        layers=[
            {"kind": "base", "quadrant": 0, "texture": "$planDirt"},
            {
                "kind": "alpha",
                "quadrant": 0,
                "texture": "$planDirt",
                "samples": [[5, 0.5]],
            },
        ],
        plan_id=plan_id,
    )
    assert preview["status"] == "pending"
    assert preview["formId"] == "0x01000820"
    assert preview["layers"][0]["texture"]["formId"] == "0x01000810"
    assert preview["layers"][1]["texture"]["formId"] == "0x01000810"
    assert preview["cell"]["formId"] == "0x01000803"
    assert editing.inspect_plugin(target)["masters"] == ["Skyrim.esm"]
    applied = editing.apply_plan(plan_id)
    assert applied["status"] == "applied"
    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    assert _find_land_path(parsed, 0x01000820) is not None
    subrecords = _raw_subrecords(target, 0x01000820)
    assert _parse_layers_from_subrecords(subrecords)[0]["texture"] == 0x01000810

    # A light plugin uses the light object ID range and adds required masters.
    light_target = _base_target(workspace, "LightLandscape.esl")
    cell_raw = _add_exterior_cell(light_target, form_id=0x01000803)

    def lookup(query: Any) -> Any:
        if str(query) == "MasterDirt":
            return {
                "record": {
                    "signature": "LTEX",
                    "origin": "Other.esm",
                    "object_id": 0x000123,
                }
            }
        raise RuntimeError("index unavailable")

    light_plan = editing.create_landscape(
        light_target,
        cell=cell_raw,
        layers=[{"kind": "base", "quadrant": 0, "texture": "MasterDirt"}],
        lookup_record=lookup,
    )
    assert light_plan["ok"] is True
    assert light_plan["status"] == "pending"
    assert light_plan["addedMasters"] == ["Other.esm"]
    assert light_plan["mastersAfter"] == ["Skyrim.esm", "Other.esm"]
    assert light_plan["rawFormId"] == 0x02000804
    assert light_plan["layers"][0]["texture"]["formId"] == "0x01000123"
    assert light_plan["cell"]["formId"] == "0x02000803"
    applied_light = editing.apply_plan(light_plan["planId"])
    assert applied_light["status"] == "applied"
    assert editing.inspect_plugin(light_target)["masters"] == [
        "Skyrim.esm",
        "Other.esm",
    ]
    parsed_light = editing.parse_plugin_bytes(
        light_target.read_bytes(), name=light_target.name
    )
    found = _find_land_path(parsed_light, 0x02000804)
    assert found is not None
    label = struct.pack("<I", 0x02000803)
    assert [(group.group_type, group.label) for group in found[1][-2:]] == [
        (6, label),
        (9, label),
    ]
    light_layers = _parse_layers_from_subrecords(_raw_subrecords(light_target, 0x02000804))
    assert light_layers[0]["texture"] == 0x01000123

    light_error_target = _base_target(workspace, "LightError.esl")
    light_error_cell = _add_exterior_cell(light_error_target, form_id=0x01000803)
    with pytest.raises(EditingError) as exc_info:
        editing.create_landscape(
            light_error_target,
            cell=light_error_cell,
            form_id="0x01001000",
        )
    assert exc_info.value.code == "light_form_id_out_of_range"

    # Adding a master to an existing LAND keeps its local LTEX references valid.
    edit_target = _base_target(workspace, "EditMasters.esp")
    edit_cell = _add_exterior_cell(edit_target)
    edit_created = editing.create_landscape(
        edit_target,
        cell=edit_cell,
        layers=[{"kind": "base", "quadrant": 0, "texture": "DirtTexture"}],
        apply=True,
    )
    assert edit_created["status"] == "applied"
    edit_before = _raw_subrecords(edit_target, edit_created["rawFormId"])
    assert _parse_layers_from_subrecords(edit_before)[0]["texture"] == LTEX_DIRT
    edit_plan = editing.edit_landscape(
        edit_target,
        record=edit_created["rawFormId"],
        layer_updates=[
            {"quadrant": 0, "layer": -1, "texture": "MasterStone"}
        ],
        lookup_record=lambda query: {
            "record": {
                "signature": "LTEX",
                "origin": "Other.esm",
                "object_id": 0x000456,
            }
        }
        if str(query) == "MasterStone"
        else None,
    )
    assert edit_plan["ok"] is True
    assert edit_plan["addedMasters"] == ["Other.esm"]
    assert edit_plan["rawFormId"] == 0x02000804
    assert edit_plan["cell"]["formId"] == "0x02000803"
    assert edit_plan["layers"][0]["texture"]["formId"] == "0x01000456"
    applied_edit = editing.apply_plan(edit_plan["planId"])
    assert applied_edit["status"] == "applied"
    after_subs = _raw_subrecords(edit_target, 0x02000804)
    assert _parse_layers_from_subrecords(after_subs)[0]["texture"] == 0x01000456
    assert editing.inspect_plugin(edit_target)["masters"] == [
        "Skyrim.esm",
        "Other.esm",
    ]


def test_landscape_invalid_inputs_fail_before_writing(
    home: Path, workspace: Path
) -> None:
    target = _base_target(workspace, "InvalidLandscape.esp")
    cell_raw = _add_exterior_cell(target)
    interior = editing.create_cell(
        target, name="Interior", editor_id="InteriorCell", apply=True
    )
    assert interior["status"] == "applied"
    before = target.read_bytes()
    plans_before = editing.list_plans()
    backups_before = editing.list_backups()

    def expect_code(code: str, **kwargs: Any) -> None:
        with pytest.raises(EditingError) as exc_info:
            editing.create_landscape("InvalidLandscape.esp", **kwargs)
        assert exc_info.value.code == code, (kwargs, exc_info.value.to_dict())
        assert target.read_bytes() == before

    cell_ref = f"0x{cell_raw:08X}"
    # Invalid dimensions and bounded input sizes.
    expect_code("invalid_heightmap", cell=cell_ref, heightmap=[[0.0] * 33] * 32)
    expect_code("invalid_heightmap", cell=cell_ref, heightmap=[[0.0] * 32] * 33)
    expect_code("invalid_heightmap", cell=cell_ref, heightmap=[0.0] * 100)
    expect_code("invalid_heightmap", cell=cell_ref, heightmap=[0.0] * 2000)
    expect_code("invalid_heightmap", cell=cell_ref, heightmap=[[True] * 33] * 33)
    expect_code(
        "invalid_heightmap",
        cell=cell_ref,
        heightmap=[[float("nan")] * 33] * 33,
    )
    expect_code(
        "invalid_heightmap",
        cell=cell_ref,
        heightmap=[0.0] * 1088 + [1000.0],
    )
    expect_code(
        "invalid_height_update",
        cell=cell_ref,
        height_updates=[{"x": 33, "y": 0, "height": 1.0}],
    )
    expect_code(
        "invalid_height_update",
        cell=cell_ref,
        height_updates=[{"x": 0, "y": -1, "height": 1.0}],
    )
    expect_code(
        "invalid_height_update",
        cell=cell_ref,
        height_updates=[{"x": 0, "y": 0, "height": "high"}],
    )
    expect_code(
        "invalid_height_update",
        cell=cell_ref,
        height_updates=[[0, 0, 1.0]] * 1090,
    )
    expect_code(
        "invalid_landscape_raw",
        cell=cell_ref,
        normals=b"\x00" * 10,
    )
    # Invalid cell links.
    expect_code("reference_not_found", cell="MissingCell")
    expect_code("invalid_reference_type", cell="DirtTexture")
    expect_code(
        "invalid_cell_link",
        cell="InteriorCell",
        heightmap=_flat_heights(),
    )
    expect_code("missing_cell", heightmap=_flat_heights())
    # Invalid layer inputs and missing textures.
    expect_code(
        "reference_not_found",
        cell=cell_ref,
        layers=[{"kind": "base", "quadrant": 0, "texture": "MissingDirt"}],
    )
    expect_code(
        "invalid_reference_type",
        cell=cell_ref,
        layers=[{"kind": "base", "quadrant": 0, "texture": "ExteriorCell"}],
    )
    expect_code(
        "invalid_layer",
        cell=cell_ref,
        layers=[{"kind": "base", "quadrant": 4, "texture": "DirtTexture"}],
    )
    expect_code(
        "invalid_layer",
        cell=cell_ref,
        layers=[
            {"kind": "base", "quadrant": 0, "texture": "DirtTexture"},
            {"kind": "base", "quadrant": 0, "texture": "StoneTexture"},
        ],
    )
    expect_code(
        "invalid_layer",
        cell=cell_ref,
        layers=[
            {"kind": "alpha", "quadrant": 0, "layer": 1, "texture": "DirtTexture"}
        ],
    )
    expect_code(
        "invalid_layer",
        cell=cell_ref,
        layers=[
            {"kind": "base", "quadrant": 0, "texture": "DirtTexture"},
            {"kind": "base", "quadrant": 0, "texture": "StoneTexture"},
        ],
    )
    expect_code(
        "invalid_layer",
        cell=cell_ref,
        layers=[
            {"kind": "base", "quadrant": 0, "texture": "DirtTexture", "bogus": 1}
        ],
    )
    expect_code(
        "invalid_alpha_layer",
        cell=cell_ref,
        layers=[
            {
                "kind": "alpha",
                "quadrant": 0,
                "texture": "DirtTexture",
                "samples": [{"position": 1089, "opacity": 0.5}],
            }
        ],
    )
    expect_code(
        "invalid_alpha_layer",
        cell=cell_ref,
        layers=[
            {
                "kind": "alpha",
                "quadrant": 0,
                "texture": "DirtTexture",
                "samples": [
                    {"position": 0, "opacity": 0.5},
                    {"position": 0, "opacity": 0.6},
                ],
            }
        ],
    )
    expect_code(
        "invalid_alpha_layer",
        cell=cell_ref,
        layers=[
            {
                "kind": "alpha",
                "quadrant": 0,
                "texture": "DirtTexture",
                "samples": [{"position": 0, "opacity": 1.5}],
            }
        ],
    )
    expect_code(
        "invalid_alpha_layer",
        cell=cell_ref,
        layers=[
            {
                "kind": "alpha",
                "quadrant": 0,
                "texture": "DirtTexture",
                "samples": [[0, 0.5]] * 1090,
            }
        ],
    )
    expect_code(
        "invalid_layer",
        cell=cell_ref,
        layers=[
            {
                "kind": "base",
                "quadrant": 0,
                "texture": "DirtTexture",
                "samples": [[0, 0.5]],
            }
        ],
    )
    expect_code(
        "invalid_layer",
        cell=cell_ref,
        layers={"5": {"base": "DirtTexture"}},
    )
    assert editing.list_plans() == plans_before
    assert editing.list_backups() == backups_before

    # A second LAND for the same cell fails before writing.
    created = editing.create_landscape("InvalidLandscape.esp", cell=cell_ref, apply=True)
    assert created["status"] == "applied"
    after_first = target.read_bytes()
    with pytest.raises(EditingError) as exc_info:
        editing.create_landscape("InvalidLandscape.esp", cell=cell_ref)
    assert exc_info.value.code == "landscape_exists"
    assert target.read_bytes() == after_first

    # Invalid edit targets and values fail before writing.
    with pytest.raises(EditingError) as exc_info:
        editing.edit_landscape("InvalidLandscape.esp")
    assert exc_info.value.code == "invalid_edit"
    with pytest.raises(EditingError) as exc_info:
        editing.edit_landscape(
            "InvalidLandscape.esp", height_updates=[{"x": 0, "y": 0, "height": 1.0}]
        )
    assert exc_info.value.code == "missing_landscape_ref"
    with pytest.raises(EditingError) as exc_info:
        editing.edit_landscape(
            "InvalidLandscape.esp",
            record=created["rawFormId"],
            heightmap=[[0.0] * 33] * 32,
        )
    assert exc_info.value.code == "invalid_heightmap"
    with pytest.raises(EditingError) as exc_info:
        editing.edit_landscape(
            "InvalidLandscape.esp",
            record=created["rawFormId"],
            layer_updates=[
                {"quadrant": 1, "layer": -1, "texture": "DirtTexture"}
            ],
        )
    assert exc_info.value.code == "layer_not_found"
    with pytest.raises(EditingError) as exc_info:
        editing.edit_landscape(
            "InvalidLandscape.esp",
            record=created["rawFormId"],
            layer_updates=[{"quadrant": 0, "layer": -1, "samples": [[0, 0.5]]}],
        )
    assert exc_info.value.code == "invalid_layer_update"
    with pytest.raises(EditingError) as exc_info:
        editing.edit_landscape(
            "InvalidLandscape.esp",
            record=created["rawFormId"],
            layer_updates=[
                {"quadrant": 0, "layer": -1, "texture": "MissingDirt"}
            ],
        )
    assert exc_info.value.code == "reference_not_found"
    with pytest.raises(EditingError) as exc_info:
        editing.edit_landscape(
            "InvalidLandscape.esp",
            record=created["rawFormId"],
            cell="InteriorCell",
            height_updates=[{"x": 0, "y": 0, "height": 0.0}],
        )
    assert exc_info.value.code == "invalid_cell_link"
    assert target.read_bytes() == after_first


def test_mcp_landscape_tools_preview_and_apply(
    home: Path, workspace: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import landscape

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "skyrim_landscape_create" in tools
    assert "skyrim_landscape_edit" in tools

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, Any] = {}

        def tool(self, annotations=None):
            def decorate(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    class FakeEngine:
        def _resolve_identity(self, query: Any) -> Any:
            raise RuntimeError("index unavailable")

    fake_engine = FakeEngine()

    def call(ctx: Any, fn: Any) -> Any:
        return fn(fake_engine)

    fake = FakeMCP()
    landscape.register(fake, call, object(), object())

    target = _base_target(workspace, "McpLandscape.esp")
    cell_raw = _add_exterior_cell(target)
    before = target.read_bytes()

    preview = fake.tools["skyrim_landscape_create"](
        None,
        "McpLandscape.esp",
        cell=cell_raw,
        heightmap=[[20.0 for _ in range(33)] for _ in range(33)],
        layers=[{"kind": "base", "quadrant": 0, "texture": "DirtTexture"}],
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "landscape_create"
    assert preview["formId"] == "0x01000804"
    assert target.read_bytes() == before

    refused = fake.tools["skyrim_landscape_create"](
        None,
        "McpLandscape.esp",
        cell="InteriorCell",
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "reference_not_found"

    applied = fake.tools["skyrim_landscape_create"](
        None,
        "McpLandscape.esp",
        cell="ExteriorCell",
        heightmap=[[20.0 for _ in range(33)] for _ in range(33)],
        layers=[{"kind": "base", "quadrant": 0, "texture": "DirtTexture"}],
        apply=True,
    )
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    land_raw = applied["rawFormId"]

    edit_preview = fake.tools["skyrim_landscape_edit"](
        None,
        "McpLandscape.esp",
        record=land_raw,
        height_updates=[{"x": 0, "y": 0, "height": 21.0}],
    )
    assert edit_preview["ok"] is True
    assert edit_preview["status"] == "pending"
    assert edit_preview["action"] == "landscape_edit"
    assert edit_preview["changed"] is True
    assert edit_preview["heightmap"]["firstHeight"] == pytest.approx(21.0, abs=0.05)

    edit_applied = fake.tools["skyrim_landscape_edit"](
        None,
        "McpLandscape.esp",
        cell=cell_raw,
        layer_updates=[{"quadrant": 0, "layer": -1, "texture": "StoneTexture"}],
        apply=True,
    )
    assert edit_applied["ok"] is True
    assert edit_applied["status"] == "applied"
    layers = _parse_layers_from_subrecords(_raw_subrecords(target, land_raw))
    assert layers[0]["texture"] == LTEX_STONE
