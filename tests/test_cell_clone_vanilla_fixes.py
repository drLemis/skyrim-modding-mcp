"""Regression tests for vanilla interior CELL cloning fixes.

Covers XCCM/XILL CELL subrecords, negative raw rotations, room references, and
real-install cloning of the six vanilla Hall of the Dead interiors when the
configured Skyrim SE install is available.
"""

from __future__ import annotations

import math
import struct
from pathlib import Path

import bethkit as bk
import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import RawGroup, RawRecord

SOURCE_CELL = 0x02000800
SOURCE_PERSISTENT = 0x02000801
SOURCE_TEMP_REFR = 0x02000802
SOURCE_TEMP_ACHR = 0x02000803
SOURCE_NAVM = 0x02000810

SKYRIM_STAT = 0x00000900
SKYRIM_NPC = 0x00000901
SKYRIM_LCRT = 0x00000902
SKYRIM_LCTN = 0x00000903
SKYRIM_LVLI = 0x00000904
SKYRIM_NAVM = 0x00000905
OTHER_LGTM = 0x01000A00
OTHER_CLMT = 0x00070408
OTHER_ILL = 0x0001338C

LOCALIZED_FLAG = 0x00000080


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
    return (
        struct.pack(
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
        + payload
    )


def _group(
    label: bytes,
    children: list[bytes],
    *,
    group_type: int = 0,
    rest: bytes = b"\x00" * 8,
) -> bytes:
    blob = b"".join(children)
    return (
        b"GRUP"
        + struct.pack("<I", 24 + len(blob))
        + label
        + struct.pack("<I", group_type)
        + rest
        + blob
    )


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
    record_count = _count_records(body)
    subrecords = _sub(b"HEDR", struct.pack("<fII", 1.71, record_count, 0x1000))
    for master in masters:
        subrecords += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        subrecords += _sub(b"DATA", b"\x00" * 8)
    subrecords += _sub(b"SNAM", b"Synthetic plugin\x00")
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


def _cell_record(
    *,
    localized: bool,
    owner_name: str = "Source Cell",
) -> bytes:
    subrecords = _sub(b"EDID", b"SourceCell\x00")
    if localized:
        subrecords += _sub(b"FULL", struct.pack("<I", 0x00001234))
    else:
        subrecords += _sub(b"FULL", owner_name.encode("utf-8") + b"\x00")
    subrecords += _sub(b"DATA", struct.pack("<H", 0x21))
    subrecords += _sub(b"XCLL", bytes(92))
    subrecords += _sub(b"LTMP", struct.pack("<I", OTHER_LGTM))
    subrecords += _sub(b"XCLW", struct.pack("<f", 4.5))
    subrecords += _sub(b"XLCN", struct.pack("<I", SKYRIM_LCTN))
    subrecords += _sub(b"XCMO", struct.pack("<I", SKYRIM_STAT))
    subrecords += _sub(b"XCIM", struct.pack("<I", SKYRIM_STAT))
    subrecords += _sub(b"XCCM", struct.pack("<I", OTHER_CLMT))
    subrecords += _sub(b"XILL", struct.pack("<I", OTHER_ILL))
    subrecords += _sub(b"XCAS", struct.pack("<I", SKYRIM_STAT))
    return _record(b"CELL", SOURCE_CELL, subrecords)


def _ref_payload(
    *,
    editor_id: str,
    base: int,
    position: tuple[float, float, float],
    rotation: tuple[float, float, float],
    scale: float,
    extra: bytes = b"",
) -> bytes:
    return (
        _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
        + _sub(b"NAME", struct.pack("<I", base))
        + extra
        + _sub(b"DATA", struct.pack("<6f", *position, *rotation))
        + _sub(b"XSCL", struct.pack("<f", scale))
    )


def _source_plugin_bytes(
    *,
    localized: bool = False,
) -> bytes:
    persistent_extra = (
        _sub(b"XLRT", struct.pack("<I", SKYRIM_LCRT))
        + _sub(b"XLCN", struct.pack("<I", SKYRIM_LCTN))
        + _sub(b"XLIB", struct.pack("<I", SKYRIM_LVLI))
        + _sub(b"XNDP", struct.pack("<IHH", SKYRIM_NAVM, 7, 0))
        + _sub(b"XLCM", struct.pack("<I", 0))
        + _sub(b"XLIG", b"\x00" * 16)
        + _sub(b"XRGD", b"\x00" * 28)
    )
    persistent_ref = _record(
        b"REFR",
        SOURCE_PERSISTENT,
        _ref_payload(
            editor_id="SourcePersistent",
            base=SKYRIM_STAT,
            position=(100.0, 200.0, 300.0),
            rotation=(-1.5, 0.0, -90.0),
            scale=1.25,
            extra=persistent_extra,
        ),
        flags=0x400,
    )
    temp_ref = _record(
        b"REFR",
        SOURCE_TEMP_REFR,
        _ref_payload(
            editor_id="SourceTemp",
            base=SKYRIM_STAT,
            position=(-10.0, 20.0, 30.0),
            rotation=(-0.75, 0.0, 3.5),
            scale=0.75,
        ),
    )
    temp_achr = _record(
        b"ACHR",
        SOURCE_TEMP_ACHR,
        _ref_payload(
            editor_id="SourceNpc",
            base=SKYRIM_NPC,
            position=(1.0, 2.0, 3.0),
            rotation=(0.0, 0.0, -3.1),
            scale=1.0,
        ),
    )
    navm = _record(
        b"NAVM",
        SOURCE_NAVM,
        _sub(b"EDID", b"SourceNav\x00"),
    )
    cell = _cell_record(
        localized=localized,
    )
    children = _group(
        struct.pack("<I", SOURCE_CELL),
        [
            _group(
                struct.pack("<I", SOURCE_CELL),
                [persistent_ref],
                group_type=8,
            ),
            _group(
                struct.pack("<I", SOURCE_CELL),
                [temp_ref, temp_achr, navm],
                group_type=9,
            ),
        ],
        group_type=6,
    )
    return _plugin_bytes(
        ["Skyrim.esm", "Other.esm"],
        [
            _group(
                b"CELL",
                [
                    _group(
                        struct.pack("<I", 7),
                        [
                            _group(
                                struct.pack("<I", 3),
                                [cell, children],
                                group_type=3,
                            )
                        ],
                        group_type=2,
                    )
                ],
            )
        ],
        flags=LOCALIZED_FLAG if localized else 0,
    )


def _target_path(
    workspace: Path,
    name: str,
    *,
    masters: list[str],
    flags: int = 0,
) -> Path:
    path = workspace / name
    path.write_bytes(_plugin_bytes(masters, [], flags=flags))
    return path


def _raw_subrecords(path: Path, form_id: int) -> dict[bytes, bytes]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        return {
            bytes(record.subrecord_at(index).signature): bytes(
                record.subrecord_at(index).raw_bytes
            )
            for index in range(record.subrecord_count())
        }


def _find_cell_path(
    parsed: editing.ParsedPlugin,
    raw_form_id: int,
) -> tuple[RawRecord, list[RawGroup], list[object], int]:
    def walk(children, path):
        for index, child in enumerate(children):
            if isinstance(child, RawGroup):
                found = walk(child.children, path + [child])
                if found is not None:
                    return found
            elif (
                isinstance(child, RawRecord)
                and child.form_id == raw_form_id
                and child.signature == b"CELL"
            ):
                return child, path, children, index
        return None

    found = walk(parsed.children, [])
    assert found is not None
    return found


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(path))
    return path


def test_xccm_xill_preserved_and_localized_full_dropped(
    home: Path, tmp_path: Path
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "Source.esp").write_bytes(_source_plugin_bytes(localized=True))
    target = _target_path(workspace, "Target.esp", masters=["Dummy.esm"])

    plan = editing.clone_cell(
        "Target.esp",
        "SourceCell",
        source_plugin="Source.esp",
        editor_id="ClonedCell",
        workspace=workspace,
        home=home,
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["verification"]["cellFieldsVerified"] is True
    assert plan["verification"]["flagsVerified"] is True
    assert plan["mastersAfter"] == ["Dummy.esm", "Other.esm", "Skyrim.esm"]
    assert plan["cell"]["overrides"]["droppedFields"] == ["FULL"]

    cloned_form_id = plan["rawFormId"]
    applied = editing.apply_plan(plan["planId"], home=home, workspace=workspace)
    assert applied["status"] == "applied"

    subs = _raw_subrecords(target, cloned_form_id)
    assert b"FULL" not in subs
    assert subs[b"XCCM"] == struct.pack("<I", 0x02070408)
    assert subs[b"XILL"] == struct.pack("<I", 0x0201338C)
    assert subs[b"XLCN"] == struct.pack("<I", 0x02000903)
    assert subs[b"XCMO"] == struct.pack("<I", 0x02000900)
    assert subs[b"XCAS"] == struct.pack("<I", 0x02000900)
    assert subs[b"LTMP"] == struct.pack("<I", 0x01000A00)
    cell_links = {
        link["subrecord"]: link
        for link in plan["cell"]["links"]
        if link["subrecord"] in ("XCCM", "XILL")
    }
    assert cell_links["XCCM"]["role"] == "climate"
    assert cell_links["XCCM"]["toFormId"] == "0x02070408"
    assert cell_links["XILL"]["role"] == "illumination"
    assert cell_links["XILL"]["toFormId"] == "0x0201338C"


def test_negative_rotations_clone_without_verifier_failure(
    home: Path, tmp_path: Path
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "Source.esp").write_bytes(_source_plugin_bytes())
    target = _target_path(workspace, "RotTarget.esp", masters=["Dummy.esm"])

    plan = editing.clone_cell(
        "RotTarget.esp",
        "SourceCell",
        source_plugin="Source.esp",
        editor_id="RotClone",
        workspace=workspace,
        home=home,
    )
    assert plan["ok"] is True
    assert plan["verification"]["rotationVerified"] is True
    by_source = {
        item["sourceFormId"]: item for item in plan["references"]
    }
    persistent = by_source["0x02000801"]
    assert persistent["rotation"]["x"] == pytest.approx(-1.5)
    assert persistent["rotation"]["z"] == pytest.approx(-90.0)
    assert by_source["0x02000802"]["rotation"]["x"] == pytest.approx(-0.75)
    assert by_source["0x02000803"]["rotation"]["z"] == pytest.approx(-3.1)

    applied = editing.apply_plan(plan["planId"], home=home, workspace=workspace)
    assert applied["status"] == "applied"
    path_by_source = {
        item["sourceFormId"]: item["rawFormId"] for item in plan["references"]
    }
    persistent_subs = _raw_subrecords(target, path_by_source["0x02000801"])
    expected_data = struct.pack(
        "<6f", 100.0, 200.0, 300.0, -1.5, 0.0, -90.0
    )
    assert persistent_subs[b"DATA"] == expected_data
    temp_subs = _raw_subrecords(target, path_by_source["0x02000802"])
    assert temp_subs[b"DATA"] == struct.pack(
        "<6f", -10.0, 20.0, 30.0, -0.75, 0.0, 3.5
    )


def test_full_interior_clone_preserves_room_references_and_fields(
    home: Path, tmp_path: Path
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "Source.esp").write_bytes(_source_plugin_bytes())
    target = _target_path(workspace, "FullTarget.esp", masters=["Dummy.esm"])
    before = target.read_bytes()

    plan = editing.clone_cell(
        "FullTarget.esp",
        "SourceCell",
        source_plugin="Source.esp",
        editor_id="FullClone",
        name="Full Clone",
        workspace=workspace,
        home=home,
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert target.read_bytes() == before
    assert plan["clonedReferenceCount"] == 3
    skipped = [(item["signature"], item["reason"]) for item in plan["skipped"]]
    assert skipped == [("NAVM", "unsupported_signature")]
    assert not any(item["reason"] == "unsafe_record" for item in plan["skipped"])
    assert plan["verification"]["reopenedWith"] == "bethkit"
    assert plan["verification"]["rotationVerified"] is True
    assert plan["verification"]["referencesVerified"] is True
    assert plan["mastersAfter"] == ["Dummy.esm", "Other.esm", "Skyrim.esm"]

    applied = editing.apply_plan(plan["planId"], home=home, workspace=workspace)
    assert applied["status"] == "applied"

    parsed = editing.parse_plugin_bytes(target.read_bytes(), name=target.name)
    cell, ancestors, parent_children, record_index = _find_cell_path(
        parsed, plan["rawFormId"]
    )
    assert [(group.group_type, group.label) for group in ancestors] == [
        (0, b"CELL"),
        (2, struct.pack("<I", 7)),
        (3, struct.pack("<I", 3)),
    ]
    children = next(
        child
        for child in parent_children[record_index + 1 :]
        if isinstance(child, RawGroup)
        and child.group_type == 6
        and child.label == struct.pack("<I", plan["rawFormId"])
    )
    assert [child.group_type for child in children.children] == [8, 9]
    assert [len(child.children) for child in children.children] == [1, 2]
    cloned_ids = {
        child.form_id
        for group in children.children
        for child in group.children
        if isinstance(child, RawRecord)
    }
    assert cloned_ids == {item["rawFormId"] for item in plan["references"]}

    cell_subs = _raw_subrecords(target, plan["rawFormId"])
    assert cell_subs[b"EDID"] == b"FullClone\x00"
    assert cell_subs[b"FULL"] == b"Full Clone\x00"
    assert cell_subs[b"XCCM"] == struct.pack("<I", 0x02070408)
    assert cell_subs[b"XILL"] == struct.pack("<I", 0x0201338C)

    persistent = next(
        item for item in plan["references"] if item["sourceFormId"] == "0x02000801"
    )
    persistent_subs = _raw_subrecords(target, persistent["rawFormId"])
    assert persistent_subs[b"XLRT"] == struct.pack("<I", 0x02000902)
    assert persistent_subs[b"XLCN"] == struct.pack("<I", 0x02000903)
    assert persistent_subs[b"XLIB"] == struct.pack("<I", 0x02000904)
    assert persistent_subs[b"XNDP"] == struct.pack("<IHH", 0x02000905, 7, 0)
    assert persistent_subs[b"XLCM"] == struct.pack("<I", 0)
    assert persistent_subs[b"XLIG"] == b"\x00" * 16
    assert persistent_subs[b"XRGD"] == b"\x00" * 28
    assert persistent_subs[b"DATA"] == struct.pack(
        "<6f", 100.0, 200.0, 300.0, -1.5, 0.0, -90.0
    )
    link_roles = {
        (link["subrecord"], link["role"]): link
        for link in persistent["links"]
    }
    assert link_roles[("XLRT", "locationRefType")]["toFormId"] == "0x02000902"
    assert link_roles[("XLCN", "location")]["toFormId"] == "0x02000903"
    assert link_roles[("XLIB", "leveledItemBase")]["toFormId"] == "0x02000904"
    assert link_roles[("XNDP", "navmeshDoorLink")]["toFormId"] == "0x02000905"

    with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
        assert [str(master) for master in plugin.masters] == [
            "Dummy.esm",
            "Other.esm",
            "Skyrim.esm",
        ]
        reopened = plugin.find_record(plan["rawFormId"])
        assert reopened is not None
        assert bytes(reopened.signature) == b"CELL"
        for item in plan["references"]:
            record = plugin.find_record(item["rawFormId"])
            assert record is not None
            assert bytes(record.signature) == item["signature"].encode("ascii")


def _configured_skyrim_data_dir() -> Path | None:
    candidates: list[Path] = []
    configured = config_mod.Config.load()
    if configured.data_dir:
        candidates.append(Path(configured.data_dir))
    discovered = config_mod.auto_discover_install()
    if discovered is not None:
        candidates.append(discovered[1])
    for candidate in candidates:
        if (candidate / "Skyrim.esm").is_file():
            return candidate
    return None


def test_real_install_vanilla_hall_cells_clone_apply_reopen(
    tmp_path: Path,
) -> None:
    data_dir = _configured_skyrim_data_dir()
    if data_dir is None:
        pytest.skip("Skyrim SE install is not configured or not available.")
    skyrim_esm = data_dir / "Skyrim.esm"
    cells = [
        ("WhiterunHalloftheDead", 0x000165AA),
        ("MarkarthHalloftheDead", 0x00023FD4),
        ("WindhelmHalloftheDead", 0x00016786),
        ("SolitudeHalloftheDead", 0x00016A03),
        ("WhiterunHalloftheDeadCatacombs", 0x00094BAB),
        ("SolitudeHalloftheDeadCatacombs", 0x000DD216),
    ]
    source_subrecords: dict[str, dict[bytes, bytes]] = {}
    with bk.Plugin.open(skyrim_esm, bk.Game.SKYRIM_SE) as plugin:
        for name, form_id in cells:
            record = plugin.find_record(form_id)
            assert record is not None, name
            source_subrecords[name] = {
                bytes(record.subrecord_at(index).signature): bytes(
                    record.subrecord_at(index).raw_bytes
                )
                for index in range(record.subrecord_count())
            }

    for index, (name, source_form_id) in enumerate(cells):
        workspace = tmp_path / f"workspace-{name}"
        workspace.mkdir()
        home = tmp_path / f"home-{name}"
        target = _target_path(workspace, f"VanillaClone{index}.esp", masters=[])
        before = target.read_bytes()

        plan = editing.clone_cell(
            target.name,
            source_form_id,
            source_plugin=str(skyrim_esm),
            editor_id=f"{name}_Clone99",
            workspace=workspace,
            home=home,
        )
        assert plan["ok"] is True, name
        assert plan["status"] == "pending", name
        assert plan["sourceEditorId"] == name, name
        assert target.read_bytes() == before, name
        assert plan["mastersBefore"] == [], name
        assert plan["mastersAfter"] == ["Skyrim.esm"], name
        assert plan["addedMasters"] == ["Skyrim.esm"], name
        verification = plan["verification"]
        assert verification["reopenedWith"] == "bethkit", name
        assert verification["rotationVerified"] is True, name
        assert verification["referencesVerified"] is True, name
        assert not any(
            item.get("reason") == "unsafe_record" for item in plan["skipped"]
        ), (name, plan["skipped"])
        assert all(
            item.get("signature") == "NAVM"
            and item.get("reason") == "unsupported_signature"
            for item in plan["skipped"]
        ), (name, plan["skipped"])
        assert plan["clonedReferenceCount"] > 300, name
        assert plan["cell"]["overrides"].get("droppedFields") == ["FULL"], name

        applied = editing.apply_plan(
            plan["planId"], home=home, workspace=workspace
        )
        assert applied["status"] == "applied", name
        assert target.read_bytes() != before, name

        parsed = editing.parse_plugin_bytes(
            target.read_bytes(), name=target.name
        )
        cell, ancestors, parent_children, record_index = _find_cell_path(
            parsed, plan["rawFormId"]
        )
        assert [(group.group_type, group.label) for group in ancestors] == [
            (0, b"CELL"),
            (
                2,
                struct.pack("<I", plan["block"]),
            ),
            (
                3,
                struct.pack("<I", plan["subblock"]),
            ),
        ], name
        children = next(
            child
            for child in parent_children[record_index + 1 :]
            if isinstance(child, RawGroup)
            and child.group_type == 6
            and child.label == struct.pack("<I", plan["rawFormId"])
        )
        cloned_ids = {
            child.form_id
            for group in children.children
            if isinstance(group, RawGroup)
            for child in group.children
            if isinstance(child, RawRecord)
        }
        assert cloned_ids == {
            item["rawFormId"] for item in plan["references"]
        }, name
        assert len(cloned_ids) == plan["clonedReferenceCount"], name

        with bk.Plugin.open(target, bk.Game.SKYRIM_SE) as plugin:
            assert [str(master) for master in plugin.masters] == [
                "Skyrim.esm"
            ], name
            reopened_cell = plugin.find_record(plan["rawFormId"])
            assert reopened_cell is not None, name
            assert bytes(reopened_cell.signature) == b"CELL", name
            reopened_subs = {
                bytes(reopened_cell.subrecord_at(index).signature): bytes(
                    reopened_cell.subrecord_at(index).raw_bytes
                )
                for index in range(reopened_cell.subrecord_count())
            }
            assert b"FULL" not in reopened_subs, name
            for signature in (b"XCCM", b"XILL"):
                if signature in source_subrecords[name]:
                    assert (
                        reopened_subs[signature]
                        == source_subrecords[name][signature]
                    ), (name, signature)
            negative_refs = [
                item
                for item in plan["references"]
                if item.get("rotation")
                and any(value < 0 for value in item["rotation"].values())
            ]
            assert negative_refs, name
            sample = negative_refs[0]
            reopened_ref = plugin.find_record(sample["rawFormId"])
            assert reopened_ref is not None, name
            data_payload = next(
                bytes(reopened_ref.subrecord_at(index).raw_bytes)
                for index in range(reopened_ref.subrecord_count())
                if bytes(reopened_ref.subrecord_at(index).signature) == b"DATA"
            )
            rotation = struct.unpack_from("<3f", data_payload, 12)
            assert any(value < 0 for value in rotation), (name, rotation)
            expected_rotation = tuple(
                sample["rotation"][axis] for axis in ("x", "y", "z")
            )
            assert all(
                math.isclose(actual, expected, abs_tol=1e-5)
                for actual, expected in zip(rotation, expected_rotation)
            ), (name, rotation, expected_rotation)
            for item in plan["references"]:
                record = plugin.find_record(item["rawFormId"])
                assert record is not None, (name, item["rawFormId"])
                assert bytes(record.signature) == item["signature"].encode(
                    "ascii"
                ), (name, item["formId"])
