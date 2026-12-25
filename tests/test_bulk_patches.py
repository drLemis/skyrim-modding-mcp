"""Tests for bulk override, conflict resolution, leveled list merge, and batch edits."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from typing import Any

import pytest

from skyrim_modding_mcp import config as config_mod
from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import (
    BatchEditError,
    BulkEditError,
    EditingError,
)
from skyrim_modding_mcp.editing import records as editing_records
from skyrim_modding_mcp.engine import Engine


def _sub(signature: bytes, payload: bytes) -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


def _record(
    signature: bytes,
    form_id: int,
    payload: bytes,
    *,
    flags: int = 0,
) -> bytes:
    header = struct.pack(
        "<4sIIIHHHH",
        signature,
        len(payload),
        flags,
        form_id,
        0,
        0,
        44,
        0,
    )
    return header + payload


def _stat(
    form_id: int,
    editor_id: str,
    model: str | None = None,
    value: int = 5,
) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    if model is not None:
        payload += _sub(b"MODL", model.encode("utf-8") + b"\x00")
    payload += _sub(b"DATA", struct.pack("<I", value))
    return _record(b"STAT", form_id, payload)


def _misc(form_id: int, editor_id: str) -> bytes:
    return _record(b"MISC", form_id, _sub(b"EDID", editor_id.encode("utf-8") + b"\x00"))


def _leveled(
    signature: bytes,
    form_id: int,
    editor_id: str,
    entries: list[tuple[int, int, int, bytes | None]],
    *,
    chance_none: int = 0,
    flags: int = 0,
    count: int | None = None,
    global_raw: int | None = None,
) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    payload += _sub(b"OBND", b"\x00" * 12)
    payload += _sub(b"LVLD", bytes([chance_none]))
    payload += _sub(b"LVLF", bytes([flags]))
    if global_raw is not None:
        payload += _sub(b"LVLG", struct.pack("<I", global_raw))
    payload += _sub(b"LLCT", bytes([len(entries) if count is None else count]))
    for level, raw_ref, entry_count, extra in entries:
        payload += _sub(
            b"LVLO", struct.pack("<HHIHH", level, 0, raw_ref, entry_count, 0)
        )
        if extra is not None:
            payload += _sub(b"COED", extra)
    return _record(signature, form_id, payload)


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
    description: str = "Synthetic plugin",
) -> bytes:
    body = b"".join(groups)
    subrecords = _sub(b"HEDR", struct.pack("<fII", 1.71, _count_records(body), 0x1000))
    for master in masters:
        subrecords += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        subrecords += _sub(b"DATA", b"\x00" * 8)
    if description:
        subrecords += _sub(b"SNAM", description.encode("utf-8") + b"\x00")
    header = struct.pack(
        "<4sIIIHHHH",
        b"TES4",
        len(subrecords),
        0,
        0,
        0,
        0,
        44,
        0,
    )
    return header + subrecords + body


def _plugin_from_records(masters: list[str], records: list[bytes]) -> bytes:
    by_signature: dict[bytes, list[bytes]] = {}
    for record in records:
        by_signature.setdefault(record[:4], []).append(record)
    groups = [
        _group(signature, children)
        for signature, children in by_signature.items()
    ]
    return _plugin_bytes(masters, groups)


def _records_by_editor(path: Path) -> dict[str, dict[str, Any]]:
    parsed = editing.parse_plugin_bytes(path.read_bytes(), name=path.name)
    out: dict[str, dict[str, Any]] = {}
    for record in editing_records._iter_records(parsed.children):
        editor = editing_records._record_editor_id(record)
        if editor:
            out[editor] = {
                "signature": record.signature.decode("ascii"),
                "formId": record.form_id,
                "subrecords": editing.parse_subrecords(
                    editing_records._decompress_record(record)
                ),
            }
    return out


def _subrecord_payload(path: Path, form_id: int, signature: bytes) -> bytes | None:
    parsed = editing.parse_plugin_bytes(path.read_bytes(), name=path.name)
    for record in editing_records._iter_records(parsed.children):
        if record.form_id != form_id:
            continue
        for sub_signature, payload in editing.parse_subrecords(
            editing_records._decompress_record(record)
        ):
            if sub_signature == signature:
                return payload
    return None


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


@pytest.fixture
def make_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    engines: list[Engine] = []

    def factory(
        plugin_records: dict[str, list[bytes]],
        load_order: list[str] | None = None,
    ) -> tuple[Engine, Path, Path, Path]:
        home_path = tmp_path / "engine-home"
        workspace_path = home_path / "workspace"
        workspace_path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(home_path))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
        monkeypatch.setattr(config_mod, "auto_discover_install", lambda: None)
        game_dir = tmp_path / "Skyrim Special Edition"
        data_dir = game_dir / "Data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "Skyrim.esm").write_bytes(_plugin_bytes([], []))
        for name, records in plugin_records.items():
            (data_dir / name).write_bytes(
                _plugin_bytes(
                    ["Skyrim.esm"],
                    [_group(b"STAT", records)],
                )
            )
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
        return engine, data_dir, workspace_path, home_path

    yield factory
    for engine in engines:
        engine.shutdown()


# ---------------------------------------------------------------------------
# Bulk override
# ---------------------------------------------------------------------------


def test_bulk_override_previews_and_applies_selected_records(
    home: Path, workspace: Path
) -> None:
    (workspace / "Source.esp").write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"STAT",
                    [
                        _stat(0x00000800, "MasterStatA", "A.nif"),
                        _stat(0x00000801, "MasterStatB", "B.nif"),
                    ],
                ),
                _group(b"MISC", [_misc(0x01000900, "SourceMisc")]),
            ],
        )
    )
    target = workspace / "Target.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"MISC", [_misc(0x01000A00, "Existing")])],
        )
    )
    before = target.read_bytes()

    preview = editing.bulk_override(
        "Target.esp",
        "Source.esp",
        records=["0x00000800", "MasterStatB", "0x00000800"],
        home=home,
        workspace=workspace,
    )

    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "bulk_override"
    assert target.read_bytes() == before
    assert editing.list_backups() == []
    assert preview["counts"] == {
        "requested": 3,
        "selected": 2,
        "duplicates": 1,
        "limited": 0,
        "processed": 2,
        "added": 2,
        "replaced": 0,
        "unmatchedConflicts": 0,
        "mastersAdded": 0,
    }
    assert [item["status"] for item in preview["records"]] == [
        "previewed",
        "previewed",
    ]
    assert [item["editorId"] for item in preview["records"]] == [
        "MasterStatA",
        "MasterStatB",
    ]
    assert preview["duplicates"][0]["objectId"] == "0x000800"
    assert preview["preview"]["bulkOverride"]["counts"]["selected"] == 2
    helper = preview["preview"]["helpers"]["plugin_records"]
    assert helper["counts"]["added"] == 2
    assert helper["counts"]["before"] == 1
    assert helper["counts"]["after"] == 3
    assert preview["validation"]["ok"] is True

    applied = editing.bulk_override(
        "Target.esp",
        "Source.esp",
        signatures=["STAT", "MISC"],
        replace=True,
        apply=True,
        home=home,
        workspace=workspace,
    )

    assert applied["status"] == "applied"
    assert applied["counts"]["selected"] == 3
    assert applied["counts"]["added"] == 3
    assert applied["addedMasters"] == ["Source.esp"]
    assert applied["mastersAfter"] == ["Skyrim.esm", "Source.esp"]
    assert applied["backupId"]
    assert [item["status"] for item in applied["records"]] == [
        "applied",
        "applied",
        "applied",
    ]
    assert applied["preview"]["bulkOverride"]["status"] == "applied"
    reopened = editing.inspect_plugin(target)
    assert reopened["masters"] == ["Skyrim.esm", "Source.esp"]
    records = _records_by_editor(target)
    assert sorted(records) == ["Existing", "MasterStatA", "MasterStatB", "SourceMisc"]
    assert records["MasterStatA"]["formId"] == 0x00000800
    assert records["MasterStatB"]["formId"] == 0x00000801
    assert records["SourceMisc"]["formId"] == 0x01000900
    # Adding Source.esp as master moves target-owned records to the new self slot.
    assert records["Existing"]["formId"] == 0x02000A00
    assert len(editing.list_backups()) == 1


def test_bulk_override_selects_by_signature_conflict_set_and_limit(
    home: Path, workspace: Path
) -> None:
    (workspace / "Source.esp").write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"STAT",
                    [
                        _stat(0x00000800, "MasterStatA", "A.nif"),
                        _stat(0x00000801, "MasterStatB", "B.nif"),
                    ],
                ),
                _group(b"MISC", [_misc(0x01000900, "SourceMisc")]),
            ],
        )
    )
    target = workspace / "Target.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    before = target.read_bytes()

    by_signature = editing.bulk_override(
        "Target.esp",
        "Source.esp",
        signatures="STAT",
        home=home,
        workspace=workspace,
    )
    assert by_signature["counts"]["selected"] == 2
    assert [item["signature"] for item in by_signature["records"]] == ["STAT", "STAT"]
    assert target.read_bytes() == before

    by_conflicts = editing.bulk_override(
        "Target.esp",
        "Source.esp",
        conflict_set=[
            {
                "objectId": "0x000800",
                "signature": "STAT",
                "definitionPlugin": "Skyrim.esm",
            },
            {"objectId": "0x000900", "signature": "STAT"},
        ],
        home=home,
        workspace=workspace,
    )
    assert by_conflicts["counts"]["selected"] == 1
    assert by_conflicts["counts"]["unmatchedConflicts"] == 1
    assert by_conflicts["unmatchedConflicts"][0]["reason"] == "not_in_source"
    assert by_conflicts["records"][0]["editorId"] == "MasterStatA"
    assert target.read_bytes() == before

    limited = editing.bulk_override(
        "Target.esp",
        "Source.esp",
        signatures=["STAT", "MISC"],
        limit=1,
        home=home,
        workspace=workspace,
    )
    assert limited["counts"]["selected"] == 1
    assert limited["counts"]["limited"] == 2
    assert len(limited["records"]) == 1

    with pytest.raises(BulkEditError) as exc_info:
        editing.bulk_override(
            "Target.esp",
            "Source.esp",
            conflict_set=[{"objectId": "0x000900", "signature": "STAT"}],
            home=home,
            workspace=workspace,
        )
    assert exc_info.value.code == "no_records_selected"
    assert target.read_bytes() == before
    assert editing.list_plans(status="pending") != []


def test_bulk_override_rolls_back_when_a_copy_fails(
    home: Path, workspace: Path
) -> None:
    (workspace / "Source.esp").write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"STAT",
                    [
                        _stat(0x00000800, "NewStat", "A.nif"),
                        _stat(0x00000801, "ExistingStat", "B.nif"),
                    ],
                )
            ],
        )
    )
    target = workspace / "Target.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"STAT", [_stat(0x00000801, "OldCopy", "Old.nif")])],
        )
    )
    before = target.read_bytes()

    with pytest.raises(EditingError) as exc_info:
        editing.bulk_override(
            "Target.esp",
            "Source.esp",
            records=["0x00000800", "0x00000801"],
            replace=False,
            home=home,
            workspace=workspace,
        )

    assert exc_info.value.code == "record_exists"
    details = exc_info.value.to_dict()
    assert details["rolledBack"] is True
    assert details["processedCount"] == 1
    assert target.read_bytes() == before
    assert editing.list_backups() == []
    assert editing.list_plans(status="pending") == []


# ---------------------------------------------------------------------------
# Conflict resolution
# ---------------------------------------------------------------------------


def test_resolve_conflicts_strategies_report_and_apply(
    make_engine, tmp_path: Path
) -> None:
    engine, _data_dir, workspace, home = make_engine(
        {
            "ModA.esp": [_stat(0x00000800, "SharedStat", "A.nif")],
            "ModB.esp": [_stat(0x00000800, "SharedStat", "B.nif")],
            "ModC.esp": [_stat(0x00000800, "SharedStat", "C.nif")],
        }
    )
    found = engine.find_conflicts()
    assert found["count"] == 1
    conflicts = found["results"]

    later_target = workspace / "LaterPatch.esp"
    later_target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    later_before = later_target.read_bytes()
    preview = editing.resolve_conflicts(
        later_target,
        conflicts=conflicts,
        conflict_result=found,
        strategy="prefer-later",
        home=home,
        workspace=workspace,
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "resolve_conflicts"
    assert later_target.read_bytes() == later_before
    assert preview["counts"]["conflicts"] == 1
    assert preview["counts"]["affected"] == 1
    assert preview["counts"]["skipped"] == 0
    assert preview["counts"]["copied"] == 1
    assert preview["counts"]["replaced"] == 0
    assert preview["skipped"] == []
    affected = preview["affectedRecords"][0]
    assert affected["status"] == "previewed"
    assert affected["selectedPlugin"] == "ModC.esp"
    assert affected["originalWinningPlugin"] == "ModC.esp"
    assert affected["signature"] == "STAT"
    assert affected["objectId"] == "0x000800"
    assert affected["identical"] is False
    assert preview["preview"]["conflictResolution"]["strategy"] == "prefer-later"
    assert preview["preview"]["helpers"]["plugin_records"]["counts"]["added"] == 1
    assert preview["validation"]["ok"] is True

    applied = editing.resolve_conflicts(
        later_target,
        conflicts=conflicts,
        strategy="prefer-later",
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert applied["status"] == "applied"
    assert applied["affectedRecords"][0]["status"] == "applied"
    assert applied["affectedRecords"][0]["formId"] == "0x00000800"
    assert applied["backupId"]
    assert _subrecord_payload(later_target, 0x00000800, b"MODL") == b"C.nif\x00"

    plugin_target = workspace / "PluginPatch.esp"
    plugin_target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    by_plugin = editing.resolve_conflicts(
        plugin_target,
        conflicts=conflicts,
        strategy="prefer-plugin",
        winner_plugin="ModA.esp",
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert by_plugin["status"] == "applied"
    assert by_plugin["affectedRecords"][0]["selectedPlugin"] == "ModA.esp"
    assert _subrecord_payload(plugin_target, 0x00000800, b"MODL") == b"A.nif\x00"

    manual_target = workspace / "ManualPatch.esp"
    manual_target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    by_manual = editing.resolve_conflicts(
        manual_target,
        conflicts=conflicts,
        strategy="manual",
        winner_map={"STAT:0x000800": "ModB.esp"},
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert by_manual["status"] == "applied"
    assert by_manual["affectedRecords"][0]["selectedPlugin"] == "ModB.esp"
    assert _subrecord_payload(manual_target, 0x00000800, b"MODL") == b"B.nif\x00"

    skipped_target = workspace / "SkipPatch.esp"
    skipped_target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    skip_before = skipped_target.read_bytes()
    skipped = editing.resolve_conflicts(
        skipped_target,
        conflicts=conflicts,
        strategy="manual",
        winner_map={"STAT:0x000800": "skip"},
        home=home,
        workspace=workspace,
    )
    assert skipped["status"] == "noop"
    assert skipped["planId"] is None
    assert skipped["counts"]["affected"] == 0
    assert skipped["counts"]["skipped"] == 1
    assert skipped["skipped"][0]["reason"] == "manual_skip"
    assert skipped_target.read_bytes() == skip_before

    missing_map = editing.resolve_conflicts(
        skipped_target,
        conflicts=conflicts,
        strategy="manual",
        winner_map={"0x999999": "ModA.esp"},
        home=home,
        workspace=workspace,
    )
    assert missing_map["status"] == "noop"
    assert missing_map["skipped"][0]["reason"] == "no_manual_winner"

    absent_plugin = editing.resolve_conflicts(
        skipped_target,
        conflicts=conflicts,
        strategy="prefer-plugin",
        winner_plugin="Other.esp",
        home=home,
        workspace=workspace,
    )
    assert absent_plugin["status"] == "noop"
    assert absent_plugin["skipped"][0]["reason"] == "preferred_plugin_absent"

    with pytest.raises(EditingError) as exc_info:
        editing.resolve_conflicts(
            "Skyrim.esm",
            conflicts=conflicts,
            strategy="prefer-later",
            home=home,
            workspace=workspace,
        )
    assert exc_info.value.code == "official_master"


def test_resolve_conflicts_skips_winner_already_in_target_and_invalid_args(
    home: Path, workspace: Path
) -> None:
    (workspace / "ModA.esp").write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"STAT", [_stat(0x00000800, "Shared", "A.nif")])],
        )
    )
    target = workspace / "Target.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"STAT", [_stat(0x00000800, "Shared", "A.nif")])],
        )
    )
    conflict = {
        "refId": "0x00000800",
        "objectId": "0x000800",
        "signature": "STAT",
        "editorId": "Shared",
        "definitionPlugin": "Skyrim.esm",
        "winningPlugin": "Target.esp",
        "overridingPlugins": ["ModA.esp", "Target.esp"],
    }
    before = target.read_bytes()
    result = editing.resolve_conflicts(
        target,
        conflicts=[conflict],
        strategy="prefer-later",
        home=home,
        workspace=workspace,
    )
    assert result["status"] == "noop"
    assert result["skipped"][0]["reason"] == "winner_is_target"
    assert target.read_bytes() == before

    with pytest.raises(BulkEditError) as missing_plugin:
        editing.resolve_conflicts(
            target,
            conflicts=[conflict],
            strategy="prefer-plugin",
            home=home,
            workspace=workspace,
        )
    assert missing_plugin.value.code == "missing_winner_plugin"

    with pytest.raises(BulkEditError) as missing_map:
        editing.resolve_conflicts(
            target,
            conflicts=[conflict],
            strategy="manual",
            home=home,
            workspace=workspace,
        )
    assert missing_map.value.code == "missing_winner_map"

    with pytest.raises(BulkEditError) as bad_strategy:
        editing.resolve_conflicts(
            target,
            conflicts=[conflict],
            strategy="newest-first",
            home=home,
            workspace=workspace,
        )
    assert bad_strategy.value.code == "invalid_strategy"

    with pytest.raises(BulkEditError) as no_conflicts:
        editing.resolve_conflicts(
            target,
            strategy="prefer-later",
            home=home,
            workspace=workspace,
        )
    assert no_conflicts.value.code == "missing_conflicts"


# ---------------------------------------------------------------------------
# Leveled list merge
# ---------------------------------------------------------------------------


def _merge_fixture(workspace: Path) -> tuple[Path, bytes]:
    target = workspace / "Target.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"LVLI",
                    [
                        _leveled(
                            b"LVLI",
                            0x01000800,
                            "LootList",
                            [
                                (1, 0x00000800, 2, None),
                                (1, 0x00000801, 1, None),
                            ],
                            chance_none=10,
                            count=2,
                        )
                    ],
                )
            ],
        )
    )
    (workspace / "Donor.esp").write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(b"MISC", [_misc(0x01000802, "DonorGem")]),
                _group(
                    b"LVLI",
                    [
                        _leveled(
                            b"LVLI",
                            0x01000800,
                            "DonorLoot",
                            [
                                (1, 0x00000800, 3, None),
                                (1, 0x01000802, 2, None),
                                (2, 0x00000801, 1, None),
                                (
                                    1,
                                    0x00000801,
                                    1,
                                    struct.pack("<IIf", 0x01000802, 0, 0.75),
                                ),
                            ],
                            chance_none=25,
                            flags=4,
                            count=4,
                        )
                    ],
                ),
            ],
        )
    )
    return target, target.read_bytes()


def test_merge_leveled_lists_previews_combines_and_applies(
    home: Path, workspace: Path
) -> None:
    target, before = _merge_fixture(workspace)

    preview = editing.merge_leveled_lists(
        "Target.esp",
        "LootList",
        donors=["Donor.esp:DonorLoot"],
        strategy="combine",
        chance_mode="max",
        home=home,
        workspace=workspace,
    )

    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "merge_leveled_lists"
    assert target.read_bytes() == before
    assert editing.list_backups() == []
    report = preview["leveledListMerge"]
    assert report["strategy"] == "combine"
    assert report["chanceMode"] == "max"
    assert report["chanceNone"] == {
        "before": 10,
        "after": 25,
        "target": 10,
        "donors": [25],
        "explicit": None,
        "mode": "max",
    }
    assert report["counts"] == {
        "before": 2,
        "after": 5,
        "targetEntries": 2,
        "donorEntries": 4,
        "added": 3,
        "combined": 1,
        "skippedDuplicates": 0,
        "donors": 1,
        "mastersAdded": 1,
    }
    assert report["combinedEntries"] == [
        {
            "reference": "Skyrim.esm:0x000800",
            "level": 1,
            "beforeCount": 2,
            "donorCount": 3,
            "afterCount": 5,
            "donor": "Donor.esp",
        }
    ]
    assert report["donors"][0]["added"] == 3
    assert report["donors"][0]["combined"] == 1
    assert report["donors"][0]["chanceNone"] == 25
    assert report["donors"][0]["record"]["editorId"] == "DonorLoot"
    assert [entry["reference"] for entry in report["entriesAfter"]] == [
        "Skyrim.esm:0x000800",
        "Skyrim.esm:0x000801",
        "Donor.esp:0x000802",
        "Skyrim.esm:0x000801",
        "Skyrim.esm:0x000801",
    ]
    assert [entry["count"] for entry in report["entriesAfter"]] == [5, 1, 2, 1, 1]
    assert report["entriesAfter"][3]["level"] == 2
    assert report["entriesAfter"][4]["level"] == 1
    assert report["entriesAfter"][4]["owner"] == "Donor.esp:0x000802"
    assert report["entriesAfter"][4]["condition"] == 0.75
    assert preview["addedMasters"] == ["Donor.esp"]
    assert preview["preview"]["leveledList"]["count"] == 5
    assert preview["preview"]["leveledList"]["chanceNone"] == 25
    assert [
        item["formId"] for item in preview["preview"]["leveledList"]["entries"]
    ] == ["0x00000800", "0x00000801", "0x01000802", "0x00000801", "0x00000801"]
    assert preview["preview"]["leveledListMerge"]["counts"]["after"] == 5
    assert preview["validation"]["ok"] is True

    applied = editing.merge_leveled_lists(
        "Target.esp",
        "LootList",
        donors=[{"plugin": "Donor.esp", "record": "DonorLoot"}],
        strategy="combine",
        chance_mode="max",
        apply=True,
        home=home,
        workspace=workspace,
    )

    assert applied["status"] == "applied"
    assert applied["backupId"]
    reopened = editing.inspect_plugin(target)
    assert reopened["masters"] == ["Skyrim.esm", "Donor.esp"]
    records = _records_by_editor(target)
    loot = records["LootList"]
    # Adding Donor.esp moves the target-owned record to the new self slot.
    assert loot["formId"] == 0x02000800
    subrecords = loot["subrecords"]
    assert dict(subrecords)[b"LLCT"] == bytes([5])
    assert dict(subrecords)[b"LVLD"] == bytes([25])
    lvlo = [payload for sig, payload in subrecords if sig == b"LVLO"]
    assert [struct.unpack_from("<HHIHH", payload, 0) for payload in lvlo] == [
        (1, 0, 0x00000800, 5, 0),
        (1, 0, 0x00000801, 1, 0),
        (1, 0, 0x01000802, 2, 0),
        (2, 0, 0x00000801, 1, 0),
        (1, 0, 0x00000801, 1, 0),
    ]
    coed = [payload for sig, payload in subrecords if sig == b"COED"]
    assert coed == [struct.pack("<IIf", 0x01000802, 0, 0.75)]


def test_merge_leveled_lists_strategies_and_validation(
    home: Path, workspace: Path
) -> None:
    target, before = _merge_fixture(workspace)

    keep_target = workspace / "KeepTarget.esp"
    keep_target.write_bytes(before)
    keep_first = editing.merge_leveled_lists(
        keep_target,
        "LootList",
        donors=["Donor.esp:DonorLoot"],
        strategy="keep-first",
        home=home,
        workspace=workspace,
    )
    report = keep_first["leveledListMerge"]
    assert report["strategy"] == "keep-first"
    assert report["counts"]["combined"] == 0
    assert report["counts"]["skippedDuplicates"] == 1
    assert report["counts"]["added"] == 3
    assert report["counts"]["after"] == 5
    assert report["entriesAfter"][0]["count"] == 2
    assert report["chanceNone"]["after"] == 10
    assert report["chanceNone"]["mode"] == "target"
    assert report["donors"][0]["skippedDuplicates"] == 1
    assert keep_target.read_bytes() == before

    append_target = workspace / "AppendTarget.esp"
    append_target.write_bytes(before)
    append_all = editing.merge_leveled_lists(
        append_target,
        "LootList",
        donors=["Donor.esp:DonorLoot"],
        strategy="append-all",
        chance_mode="min",
        home=home,
        workspace=workspace,
    )
    append_report = append_all["leveledListMerge"]
    assert append_report["counts"]["after"] == 6
    assert append_report["counts"]["combined"] == 0
    assert append_report["counts"]["skippedDuplicates"] == 0
    assert append_report["entriesAfter"][0]["count"] == 2
    assert append_report["entriesAfter"][2]["count"] == 3
    assert append_report["chanceNone"]["after"] == 10
    assert append_target.read_bytes() == before

    explicit_target = workspace / "ExplicitTarget.esp"
    explicit_target.write_bytes(before)
    explicit = editing.merge_leveled_lists(
        explicit_target,
        "LootList",
        donors=["Donor.esp:DonorLoot"],
        chance_none=40,
        home=home,
        workspace=workspace,
    )
    assert explicit["leveledListMerge"]["chanceMode"] == "explicit"
    assert explicit["leveledListMerge"]["chanceNone"]["after"] == 40
    assert explicit["leveledListMerge"]["chanceNone"]["explicit"] == 40

    pending_before = len(editing.list_plans(status="pending"))
    # Wrong donor signature.
    (workspace / "NpcDonor.esp").write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"LVLN",
                    [
                        _leveled(
                            b"LVLN",
                            0x01000800,
                            "NpcList",
                            [(1, 0x00000800, 1, None)],
                        )
                    ],
                )
            ],
        )
    )
    with pytest.raises(BulkEditError) as mismatch:
        editing.merge_leveled_lists(
            "Target.esp",
            "LootList",
            donors=["NpcDonor.esp:NpcList"],
            home=home,
            workspace=workspace,
        )
    assert mismatch.value.code == "signature_mismatch"
    assert target.read_bytes() == before

    # Missing donor record.
    with pytest.raises(EditingError) as missing:
        editing.merge_leveled_lists(
            "Target.esp",
            "LootList",
            donors=["Donor.esp:MissingList"],
            home=home,
            workspace=workspace,
        )
    assert missing.value.code == "record_not_found"
    assert target.read_bytes() == before

    # Unknown referenced object in a donor plugin.
    (workspace / "BadRefDonor.esp").write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"LVLI",
                    [
                        _leveled(
                            b"LVLI",
                            0x01000800,
                            "BadRefList",
                            [(1, 0x01000FFF, 1, None)],
                        )
                    ],
                )
            ],
        )
    )
    with pytest.raises(BulkEditError) as bad_ref:
        editing.merge_leveled_lists(
            "Target.esp",
            "LootList",
            donors=["BadRefDonor.esp:BadRefList"],
            home=home,
            workspace=workspace,
        )
    assert bad_ref.value.code == "reference_not_found"
    assert target.read_bytes() == before

    with pytest.raises(BulkEditError) as bad_chance:
        editing.merge_leveled_lists(
            "Target.esp",
            "LootList",
            donors=["Donor.esp:DonorLoot"],
            chance_mode="random",
            home=home,
            workspace=workspace,
        )
    assert bad_chance.value.code == "invalid_chance_mode"

    with pytest.raises(BulkEditError) as bad_chance_value:
        editing.merge_leveled_lists(
            "Target.esp",
            "LootList",
            donors=["Donor.esp:DonorLoot"],
            chance_none=101,
            home=home,
            workspace=workspace,
        )
    assert bad_chance_value.value.code == "invalid_value"

    with pytest.raises(EditingError) as official:
        editing.merge_leveled_lists(
            "Skyrim.esm",
            "LootList",
            donors=["Donor.esp:DonorLoot"],
            home=home,
            workspace=workspace,
        )
    assert official.value.code == "official_master"
    assert len(editing.list_plans(status="pending")) == pending_before
    assert editing.list_backups() == []


# ---------------------------------------------------------------------------
# Batch edits
# ---------------------------------------------------------------------------


def _batch_fixture(workspace: Path) -> tuple[Path, bytes]:
    (workspace / "Skyrim.esm").write_bytes(
        _plugin_bytes(
            [],
            [
                _group(
                    b"STAT",
                    [_stat(0x00000800, "MasterStat", "Master.nif")],
                )
            ],
        )
    )
    (workspace / "Donor.esp").write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(b"MISC", [_misc(0x01000802, "DonorGem")]),
                _group(
                    b"LVLI",
                    [
                        _leveled(
                            b"LVLI",
                            0x01000800,
                            "DonorLoot",
                            [
                                (1, 0x00000800, 2, None),
                                (1, 0x01000802, 1, None),
                            ],
                            chance_none=20,
                            count=2,
                        )
                    ],
                ),
            ],
        )
    )
    target = workspace / "Batch.esp"
    target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(b"STAT", [_stat(0x01000A00, "EditMe", "Old.nif", value=5)]),
                _group(b"MISC", [_misc(0x01000A01, "DeleteMe")]),
                _group(
                    b"LVLI",
                    [
                        _leveled(
                            b"LVLI",
                            0x01000A02,
                            "BatchLoot",
                            [(1, 0x00000800, 1, None)],
                            chance_none=0,
                            count=1,
                        )
                    ],
                ),
            ],
        )
    )
    return target, target.read_bytes()


def _batch_operations() -> list[dict[str, Any]]:
    return [
        {
            "op": "edit",
            "record": "EditMe",
            "operations": [
                {
                    "op": "set",
                    "signature": "DATA",
                    "occurrence": 0,
                    "payload": {"hex": "09000000"},
                }
            ],
        },
        {"op": "delete", "formId": "0x01000A01"},
        {"op": "override", "source": "Skyrim.esm", "formId": "0x00000800"},
        {
            "op": "merge_leveled",
            "record": "BatchLoot",
            "donors": ["Donor.esp:DonorLoot"],
            "strategy": "combine",
            "chance_mode": "max",
        },
    ]


def test_batch_edit_previews_counts_and_applies_atomically(
    home: Path, workspace: Path
) -> None:
    target, before = _batch_fixture(workspace)

    preview = editing.batch_edit(
        "Batch.esp",
        _batch_operations(),
        home=home,
        workspace=workspace,
    )

    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["action"] == "batch_edit"
    assert target.read_bytes() == before
    assert editing.list_backups() == []
    assert [step["op"] for step in preview["batchOperations"]] == [
        "edit",
        "delete",
        "override",
        "merge_leveled",
    ]
    assert [step["status"] for step in preview["batchOperations"]] == [
        "previewed",
        "previewed",
        "previewed",
        "previewed",
    ]
    assert all(step["ok"] for step in preview["batchOperations"])
    assert preview["counts"] == {
        "operations": 4,
        "succeeded": 4,
        "failed": 0,
        "affectedRecords": 4,
        "byOperation": {
            "override": 1,
            "delete": 1,
            "edit": 1,
            "create": 0,
            "merge_leveled": 1,
        },
        "mastersAdded": 1,
        "recordsAdded": 1,
        "recordsRemoved": 1,
        "recordsChanged": 2,
        "before": 3,
        "after": 3,
    }
    assert len(preview["affectedRecords"]) == 4
    assert preview["addedMasters"] == ["Donor.esp"]
    assert preview["preview"]["batchEdit"]["counts"]["affectedRecords"] == 4
    assert preview["preview"]["helpers"]["plugin_records"]["counts"] == {
        "before": 3,
        "after": 3,
        "added": 1,
        "removed": 1,
        "changed": 2,
    }
    assert preview["validation"]["ok"] is True
    merge_step = preview["batchOperations"][3]
    assert merge_step["counts"]["before"] == 1
    assert merge_step["counts"]["after"] == 2
    assert merge_step["counts"]["combined"] == 1

    applied = editing.batch_edit(
        "Batch.esp",
        _batch_operations(),
        apply=True,
        home=home,
        workspace=workspace,
    )

    assert applied["status"] == "applied"
    assert applied["backupId"]
    assert applied["rolledBack"] is False
    assert [step["status"] for step in applied["batchOperations"]] == [
        "applied",
        "applied",
        "applied",
        "applied",
    ]
    assert applied["preview"]["batchEdit"]["status"] == "applied"
    assert target.read_bytes() != before
    backups = editing.list_backups()
    assert len(backups) == 1
    assert Path(backups[0]["backupPath"]).read_bytes() == before
    reopened = editing.inspect_plugin(target)
    assert reopened["masters"] == ["Skyrim.esm", "Donor.esp"]
    records = _records_by_editor(target)
    assert sorted(records) == ["BatchLoot", "EditMe", "MasterStat"]
    assert "DeleteMe" not in records
    edit_me = records["EditMe"]
    assert edit_me["formId"] == 0x02000A00
    assert dict(edit_me["subrecords"])[b"DATA"] == struct.pack("<I", 9)
    assert records["MasterStat"]["formId"] == 0x00000800
    loot = records["BatchLoot"]
    assert loot["formId"] == 0x02000A02
    assert dict(loot["subrecords"])[b"LLCT"] == bytes([2])
    assert dict(loot["subrecords"])[b"LVLD"] == bytes([20])
    lvlo = [payload for sig, payload in loot["subrecords"] if sig == b"LVLO"]
    assert [struct.unpack_from("<HHIHH", payload, 0) for payload in lvlo] == [
        (1, 0, 0x00000800, 3, 0),
        (1, 0, 0x01000802, 1, 0),
    ]


def test_batch_edit_rolls_back_on_operation_failure_and_restores_existing_plan(
    home: Path, workspace: Path
) -> None:
    target, before = _batch_fixture(workspace)

    with pytest.raises(BatchEditError) as exc_info:
        editing.batch_edit(
            "Batch.esp",
            [
                _batch_operations()[0],
                {"op": "delete", "formId": "0x00DEAD"},
                {"op": "delete", "formId": "0x00BEEF"},
            ],
            home=home,
            workspace=workspace,
        )

    details = exc_info.value.to_dict()
    assert details["ok"] is False
    assert details["errorType"] == "batch_failed"
    assert details["rolledBack"] is True
    assert details["targetUnchanged"] is True
    assert details["backupsUnchanged"] is True
    assert details["failedIndex"] == 1
    assert details["failedStage"] == "operation"
    assert details["causeCode"] == "record_not_found"
    assert [step["status"] for step in details["operations"]] == [
        "rolled_back",
        "failed",
        "skipped",
    ]
    assert target.read_bytes() == before
    assert editing.list_backups() == []
    assert editing.list_plans(status="pending") == []

    existing = editing.override_record(
        "Skyrim.esm",
        "0x00000800",
        target,
        home=home,
        workspace=workspace,
    )
    plan_id = existing["planId"]
    draft_before = editing.plan_target_bytes(plan_id, home=home)
    stored_before = editing.load_plan(plan_id, home=home)
    assert stored_before["status"] == "pending"

    with pytest.raises(BatchEditError) as plan_failure:
        editing.batch_edit(
            target,
            [
                _batch_operations()[0],
                {"op": "delete", "formId": "0x00DEAD"},
            ],
            plan_id=plan_id,
            home=home,
            workspace=workspace,
        )
    assert plan_failure.value.to_dict()["rolledBack"] is True
    assert target.read_bytes() == before
    assert editing.list_backups() == []
    restored = editing.load_plan(plan_id, home=home)
    assert restored["status"] == "pending"
    assert restored["operations"] == stored_before["operations"]
    assert restored["masters"] == stored_before["masters"]
    assert editing.plan_target_bytes(plan_id, home=home) == draft_before


def test_batch_edit_rolls_back_on_apply_validation_failure(
    home: Path, workspace: Path
) -> None:
    target, before = _batch_fixture(workspace)

    def reject(path: Path, context: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"severity": "error", "message": "forced batch validation failure"}]

    editing.register_validator(
        "batch-reject-test", reject, extensions=[".esp"], replace=True
    )
    try:
        with pytest.raises(BatchEditError) as exc_info:
            editing.batch_edit(
                "Batch.esp",
                [_batch_operations()[0]],
                apply=True,
                home=home,
                workspace=workspace,
            )
    finally:
        editing.unregister_validator("batch-reject-test")

    details = exc_info.value.to_dict()
    assert details["rolledBack"] is True
    assert details["failedStage"] == "apply"
    assert details["causeCode"] == "validation_failed"
    assert details["targetUnchanged"] is True
    assert details["backupsUnchanged"] is True
    assert [step["status"] for step in details["operations"]] == ["rolled_back"]
    assert target.read_bytes() == before
    assert editing.list_backups() == []
    assert editing.list_plans(status="pending") == []


def test_batch_edit_create_and_plan_composition(home: Path, workspace: Path) -> None:
    target, before = _batch_fixture(workspace)
    first = editing.override_record(
        "Skyrim.esm",
        "0x00000800",
        target,
        home=home,
        workspace=workspace,
    )
    plan_id = first["planId"]

    composed = editing.batch_edit(
        target,
        [
            {
                "op": "create",
                "signature": "MISC",
                "editor_id": "BatchCreated",
                "subrecords": [
                    {"signature": "EDID", "payload": {"text": "BatchCreated"}}
                ],
            },
            _batch_operations()[0],
        ],
        plan_id=plan_id,
        home=home,
        workspace=workspace,
    )
    assert composed["ok"] is True
    assert composed["status"] == "pending"
    assert target.read_bytes() == before
    assert len(composed["operations"]) == 3
    assert [step["op"] for step in composed["batchOperations"]] == ["create", "edit"]
    assert composed["counts"]["affectedRecords"] == 2
    assert composed["preview"]["helpers"]["plugin_records"]["counts"]["added"] == 2
    assert composed["preview"]["helpers"]["plugin_records"]["counts"]["changed"] == 1

    applied = editing.apply_plan(plan_id, home=home, workspace=workspace)
    assert applied["status"] == "applied"
    records = _records_by_editor(target)
    assert "BatchCreated" in records
    assert records["MasterStat"]["formId"] == 0x00000800
    assert dict(records["EditMe"]["subrecords"])[b"DATA"] == struct.pack("<I", 9)
    assert len(editing.list_backups()) == 1


def test_bulk_and_merge_compose_with_existing_plan(
    home: Path, workspace: Path
) -> None:
    target, before = _merge_fixture(workspace)
    (workspace / "Source.esp").write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"STAT", [_stat(0x00000800, "PlanStat", "P.nif")])],
        )
    )
    first = editing.merge_leveled_lists(
        "Target.esp",
        "LootList",
        donors=["Donor.esp:DonorLoot"],
        chance_mode="max",
        home=home,
        workspace=workspace,
    )
    plan_id = first["planId"]
    assert first["status"] == "pending"
    assert target.read_bytes() == before

    composed = editing.bulk_override(
        "Target.esp",
        "Source.esp",
        records=["PlanStat"],
        plan_id=plan_id,
        home=home,
        workspace=workspace,
    )
    assert composed["ok"] is True
    assert composed["planId"] == plan_id
    assert composed["status"] == "pending"
    assert target.read_bytes() == before
    assert len(composed["operations"]) == 2
    assert [item["op"] for item in composed["operations"]] == [
        "leveled_list_edit",
        "override_record",
    ]
    assert composed["preview"]["bulkOverride"]["counts"]["added"] == 1
    assert composed["preview"]["helpers"]["plugin_records"]["counts"]["added"] == 1
    assert composed["preview"]["helpers"]["plugin_records"]["counts"]["changed"] == 1

    applied = editing.apply_plan(plan_id, home=home, workspace=workspace)
    assert applied["status"] == "applied"
    records = _records_by_editor(target)
    assert "PlanStat" in records
    assert records["PlanStat"]["formId"] == 0x00000800
    loot = records["LootList"]
    assert loot["formId"] == 0x02000800
    assert dict(loot["subrecords"])[b"LLCT"] == bytes([5])
    assert dict(loot["subrecords"])[b"LVLD"] == bytes([25])
    assert len(editing.list_backups()) == 1


# ---------------------------------------------------------------------------
# Tool module
# ---------------------------------------------------------------------------


def test_tool_module_registers_and_calls_bulk_tools(
    home: Path, workspace: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import bulk_edits

    tool_names = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    for name in (
        "skyrim_bulk_override",
        "skyrim_resolve_conflicts",
        "skyrim_merge_leveled_lists",
        "skyrim_batch_edit",
    ):
        assert name in tool_names

    (workspace / "Source.esp").write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"STAT", [_stat(0x00000800, "MasterStat", "S.nif")])],
        )
    )
    target = workspace / "ToolTarget.esp"
    target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    conflict_target = workspace / "ToolConflict.esp"
    conflict_target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    merge_target = workspace / "ToolMerge.esp"
    merge_target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"LVLI",
                    [
                        _leveled(
                            b"LVLI",
                            0x01000800,
                            "ToolList",
                            [(1, 0x00000800, 1, None)],
                            count=1,
                        )
                    ],
                )
            ],
        )
    )
    (workspace / "ToolDonor.esp").write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(b"MISC", [_misc(0x01000802, "ToolGem")]),
                _group(
                    b"LVLI",
                    [
                        _leveled(
                            b"LVLI",
                            0x01000800,
                            "ToolDonorList",
                            [
                                (1, 0x00000800, 2, None),
                                (1, 0x01000802, 1, None),
                            ],
                            chance_none=30,
                            count=2,
                        )
                    ],
                ),
            ],
        )
    )
    batch_target = workspace / "ToolBatch.esp"
    batch_target.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [_group(b"STAT", [_stat(0x01000A00, "ToolEdit", "Old.nif", value=5)])],
        )
    )

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, Any] = {}

        def tool(self, annotations: Any = None) -> Any:
            def decorate(fn: Any) -> Any:
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    class FakeEngine:
        lock = None

        def __init__(self) -> None:
            self.conflicts = {
                "ok": True,
                "count": 1,
                "totalMatched": 1,
                "truncated": False,
                "results": [
                    {
                        "refId": "0x00000800",
                        "objectId": "0x000800",
                        "signature": "STAT",
                        "editorId": "MasterStat",
                        "definitionPlugin": "Skyrim.esm",
                        "winningPlugin": "Source.esp",
                        "loadIndex": 1,
                        "overridingPlugins": ["Source.esp"],
                        "changeSummary": {"identical": False, "counts": {"changed": 1}},
                    }
                ],
            }

        def find_conflicts(
            self,
            plugin: str | None = None,
            signature: str | None = None,
            limit: int = 25,
        ) -> dict[str, Any]:
            return self.conflicts

        def _resolve_identity(self, query: Any) -> Any:
            raise RuntimeError("index unavailable")

    def call(ctx: Any, fn: Any) -> Any:
        return fn(FakeEngine())

    fake = FakeMCP()
    bulk_edits.register(fake, call, object(), object())
    tools = fake.tools

    preview = tools["skyrim_bulk_override"](
        None,
        "ToolTarget.esp",
        "Source.esp",
        records=["MasterStat"],
    )
    assert preview["ok"] is True
    assert preview["status"] == "pending"
    assert preview["counts"]["selected"] == 1
    assert preview["counts"]["processed"] == 1
    assert preview["records"][0]["editorId"] == "MasterStat"
    assert preview["preview"]["bulkOverride"]["counts"]["added"] == 1

    by_conflict = tools["skyrim_bulk_override"](
        None,
        "ToolTarget.esp",
        "Source.esp",
        conflicts_only=True,
        conflict_plugin="Source.esp",
    )
    assert by_conflict["ok"] is True
    assert by_conflict["counts"]["selected"] == 1
    assert by_conflict["records"][0]["formId"] == "0x00000800"

    resolved = tools["skyrim_resolve_conflicts"](
        None,
        "ToolConflict.esp",
        strategy="prefer-later",
    )
    assert resolved["ok"] is True
    assert resolved["status"] == "pending"
    assert resolved["affectedRecords"][0]["selectedPlugin"] == "Source.esp"
    assert resolved["counts"]["affected"] == 1

    manual_noop = tools["skyrim_resolve_conflicts"](
        None,
        "ToolConflict.esp",
        strategy="manual",
        winner_map={"0x000800": "skip"},
    )
    assert manual_noop["ok"] is True
    assert manual_noop["status"] == "noop"
    assert manual_noop["skipped"][0]["reason"] == "manual_skip"

    merged = tools["skyrim_merge_leveled_lists"](
        None,
        "ToolMerge.esp",
        "ToolList",
        donors=["ToolDonor.esp:ToolDonorList"],
        chance_mode="max",
    )
    assert merged["ok"] is True
    assert merged["status"] == "pending"
    assert merged["counts"]["combined"] == 1
    assert merged["counts"]["added"] == 1
    assert merged["counts"]["after"] == 2
    assert merged["leveledListMerge"]["chanceNone"]["after"] == 30
    assert merged["preview"]["validation"]["ok"] is True

    batch = tools["skyrim_batch_edit"](
        None,
        "ToolBatch.esp",
        [
            {
                "op": "edit",
                "record": "ToolEdit",
                "operations": [
                    {
                        "op": "set",
                        "signature": "DATA",
                        "occurrence": 0,
                        "payload": {"hex": "07000000"},
                    }
                ],
            },
            {"op": "override", "source": "Source.esp", "formId": "0x00000800"},
        ],
    )
    assert batch["ok"] is True
    assert batch["status"] == "pending"
    assert [step["status"] for step in batch["batchOperations"]] == [
        "previewed",
        "previewed",
    ]
    assert batch["counts"]["affectedRecords"] == 2
    assert batch["preview"]["helpers"]["plugin_records"]["counts"]["added"] == 1
    assert batch["preview"]["helpers"]["plugin_records"]["counts"]["changed"] == 1

    failed = tools["skyrim_batch_edit"](
        None,
        "ToolBatch.esp",
        [{"op": "delete", "formId": "0x00DEAD"}],
        apply=True,
    )
    assert failed["ok"] is False
    assert failed["errorType"] == "batch_failed"
    assert failed["rolledBack"] is True
    assert failed["targetUnchanged"] is True
    assert editing.list_backups() == []
