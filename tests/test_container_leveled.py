"""Tests for container and leveled list authoring."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from typing import Any

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import (
    ContainerAuthoringError,
    EditingError,
    LeveledListAuthoringError,
)

LOCAL_SWORD = 0x01000800
LOCAL_POTION = 0x01000801
LOCAL_BANDIT = 0x01000802
LOCAL_SPELL = 0x01000803
LOCAL_GLOBAL = 0x01000804


def _sub(signature: bytes, payload: bytes) -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


def _record(signature: bytes, form_id: int, payload: bytes) -> bytes:
    header = struct.pack(
        "<4sIIIHHHH",
        signature,
        len(payload),
        0,
        form_id,
        0,
        0,
        44,
        0,
    )
    return header + payload


def _simple(signature: bytes, form_id: int, editor_id: str) -> bytes:
    payload = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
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


def _plugin_bytes(masters: list[str], groups: list[bytes]) -> bytes:
    body = b"".join(groups)
    subrecords = _sub(b"HEDR", struct.pack("<fII", 1.71, _count_records(body), 0x1000))
    for master in masters:
        subrecords += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        subrecords += _sub(b"DATA", b"\x00" * 8)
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


def _record_ids(path: Path) -> list[tuple[bytes, int]]:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        found: list[tuple[bytes, int]] = []

        def walk(groups: Any) -> None:
            for group in groups:
                for child in group:
                    if isinstance(child, bk.Group):
                        walk([child])
                    else:
                        found.append((bytes(child.signature), int(child.form_id)))

        walk(list(plugin.groups))
    return sorted(found)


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
def target(workspace: Path) -> Path:
    path = workspace / "Author.esp"
    path.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm"],
            [
                _group(
                    b"MISC",
                    [
                        _simple(b"MISC", LOCAL_SWORD, "TestSword"),
                        _simple(b"MISC", LOCAL_POTION, "TestPotion"),
                    ],
                ),
                _group(b"NPC_", [_simple(b"NPC_", LOCAL_BANDIT, "TestBandit")]),
                _group(b"SPEL", [_simple(b"SPEL", LOCAL_SPELL, "TestSpell")]),
                _group(b"GLOB", [_simple(b"GLOB", LOCAL_GLOBAL, "TestGlobal")]),
            ],
        )
    )
    return path


def test_container_create_previews_then_applies_in_order(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    plan = editing.container_create(
        "Author.esp",
        editor_id="LootChest",
        items=[
            {"item": "TestSword", "count": 2},
            {
                "item": "TestPotion",
                "count": 5,
                "owner": "TestSword",
                "requiredRank": 3,
                "condition": 0.5,
            },
            {"item": "TestSword", "count": 1},
        ],
        flags=["allow_sounds_when_animation", "respawns"],
        weight=12.5,
        home=home,
        workspace=workspace,
    )

    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert target.read_bytes() == before
    assert editing.list_backups() == []
    report = plan["container"]
    assert report["signature"] == "CONT"
    assert [item["rawFormId"] for item in report["items"]] == [
        LOCAL_SWORD,
        LOCAL_POTION,
        LOCAL_SWORD,
    ]
    assert [item["count"] for item in report["items"]] == [2, 5, 1]
    assert report["count"] == 3
    assert report["flags"] == 3
    assert report["flagNames"] == [
        "Allow Sounds When Animation",
        "Respawns",
    ]
    extra = report["items"][1]["extra"]
    assert extra["ownerFormId"] == "0x01000800"
    assert extra["globalOrRequiredRankRawInt"] == 3
    assert extra["condition"] == 0.5
    assert plan["preview"]["entryChanges"]["after"] == report["items"]
    assert "added 0x01000800 x2" in plan["preview"]["summary"]
    assert plan["preview"]["validation"]["ok"] is True
    assert report["schemaDecoded"] is True

    applied = editing.apply_plan(plan["planId"], home=home)
    assert applied["status"] == "applied"
    subrecords = _raw_subrecords(target, plan["rawFormId"])
    assert [signature for signature, _ in subrecords] == [
        b"EDID",
        b"OBND",
        b"COCT",
        b"CNTO",
        b"CNTO",
        b"COED",
        b"CNTO",
        b"DATA",
    ]
    assert struct.unpack("<I", subrecords[2][1])[0] == 3
    assert subrecords[3][1] == struct.pack("<Ii", LOCAL_SWORD, 2)
    assert subrecords[4][1] == struct.pack("<Ii", LOCAL_POTION, 5)
    assert subrecords[5][1] == struct.pack("<IIf", LOCAL_SWORD, 3, 0.5)
    assert subrecords[6][1] == struct.pack("<Ii", LOCAL_SWORD, 1)
    assert subrecords[7][1] == struct.pack("<Bf", 3, 12.5)


def test_container_edit_previews_and_applies_counts_flags_items(
    home: Path, workspace: Path, target: Path
) -> None:
    created = editing.container_create(
        "Author.esp",
        editor_id="EditChest",
        items=[
            {"item": "TestSword", "count": 2},
            {"item": "TestPotion", "count": 1},
        ],
        template_flags="respawns",
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert created["status"] == "applied"
    form_id = created["rawFormId"]
    before = target.read_bytes()

    plan = editing.container_edit(
        "Author.esp",
        "EditChest",
        add_items=[{"item": "TestSword", "count": 4}],
        remove_items=["TestPotion"],
        template_flags="show_owner",
        count=5,
        weight=20.0,
        home=home,
        workspace=workspace,
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert target.read_bytes() == before
    report = plan["container"]
    assert [item["rawFormId"] for item in report["itemsBefore"]] == [
        LOCAL_SWORD,
        LOCAL_POTION,
    ]
    assert [(item["rawFormId"], item["count"]) for item in report["items"]] == [
        (LOCAL_SWORD, 2),
        (LOCAL_SWORD, 4),
    ]
    assert report["count"] == 5
    assert report["flags"] == 4
    assert report["flagNames"] == ["Show Owner"]
    assert report["weight"] == 20.0
    summary = " | ".join(plan["preview"]["entryChanges"]["summary"])
    assert "added 0x01000800 x4" in summary
    assert "removed 0x01000801 x1" in summary
    assert "flags 2 -> 4" in summary
    assert "count 2 -> 5" in summary
    assert "weight 12.5 -> 20.0" in summary or "weight" in summary
    assert plan["preview"]["validation"]["ok"] is True

    applied = editing.apply_plan(plan["planId"], home=home)
    assert applied["status"] == "applied"
    subrecords = _raw_subrecords(target, form_id)
    assert [signature for signature, _ in subrecords] == [
        b"EDID",
        b"OBND",
        b"COCT",
        b"CNTO",
        b"CNTO",
        b"DATA",
    ]
    assert struct.unpack("<I", subrecords[2][1])[0] == 5
    assert subrecords[3][1] == struct.pack("<Ii", LOCAL_SWORD, 2)
    assert subrecords[4][1] == struct.pack("<Ii", LOCAL_SWORD, 4)
    assert subrecords[5][1] == struct.pack("<Bf", 4, 20.0)

    indexed = editing.container_edit(
        "Author.esp",
        "EditChest",
        remove_indices=[0],
        home=home,
        workspace=workspace,
    )
    assert indexed["container"]["count"] == 1
    assert [(item["rawFormId"], item["count"]) for item in indexed["container"]["items"]] == [
        (LOCAL_SWORD, 4)
    ]
    assert editing.apply_plan(indexed["planId"], home=home)["status"] == "applied"
    one_shot = editing.container_edit(
        "Author.esp",
        "EditChest",
        remove_indices=[0],
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert one_shot["status"] == "applied"
    reopened = _raw_subrecords(target, form_id)
    assert not any(signature == b"CNTO" for signature, _ in reopened)
    assert struct.unpack("<I", reopened[2][1])[0] == 0


def test_leveled_item_create_and_edit_preserve_order(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    plan = editing.leveled_list_create(
        "Author.esp",
        kind="LVLI",
        editor_id="LootList",
        entries=[
            {"item": "TestSword", "level": 1, "count": 2},
            {
                "reference": "TestPotion",
                "level": 5,
                "count": 1,
                "owner": "TestSword",
                "requiredRank": 2,
                "condition": 0.75,
            },
        ],
        chance_none=25,
        template_flags=["use_all", "special_loot"],
        global_value="TestGlobal",
        home=home,
        workspace=workspace,
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert target.read_bytes() == before
    report = plan["leveledList"]
    assert report["signature"] == "LVLI"
    assert report["kind"] == "leveled_item"
    assert [(entry["rawFormId"], entry["level"], entry["count"]) for entry in report["entries"]] == [
        (LOCAL_SWORD, 1, 2),
        (LOCAL_POTION, 5, 1),
    ]
    assert report["count"] == 2
    assert report["chanceNone"] == 25
    assert report["flags"] == 12
    assert report["flagNames"] == ["Use All", "Special Loot"]
    assert report["global"]["rawFormId"] == LOCAL_GLOBAL
    assert report["entries"][1]["extra"]["ownerFormId"] == "0x01000800"
    assert report["entries"][1]["extra"]["globalOrRequiredRankRawInt"] == 2
    assert report["entries"][1]["extra"]["condition"] == 0.75
    assert "entries 0 -> 2" in plan["preview"]["summary"]
    assert plan["preview"]["entryChanges"]["after"] == report["entries"]
    assert plan["preview"]["validation"]["ok"] is True

    applied = editing.apply_plan(plan["planId"], home=home)
    assert applied["status"] == "applied"
    subrecords = _raw_subrecords(target, plan["rawFormId"])
    assert [signature for signature, _ in subrecords] == [
        b"EDID",
        b"OBND",
        b"LVLD",
        b"LVLF",
        b"LVLG",
        b"LLCT",
        b"LVLO",
        b"LVLO",
        b"COED",
    ]
    assert subrecords[2][1] == bytes([25])
    assert subrecords[3][1] == bytes([12])
    assert struct.unpack("<I", subrecords[4][1])[0] == LOCAL_GLOBAL
    assert subrecords[5][1] == bytes([2])
    assert subrecords[6][1] == struct.pack("<HHIHH", 1, 0, LOCAL_SWORD, 2, 0)
    assert subrecords[7][1] == struct.pack("<HHIHH", 5, 0, LOCAL_POTION, 1, 0)
    assert subrecords[8][1] == struct.pack("<IIf", LOCAL_SWORD, 2, 0.75)

    before_edit = target.read_bytes()
    edit_plan = editing.leveled_list_edit(
        "Author.esp",
        "LootList",
        add_entries=[{"item": "TestPotion", "level": 2, "count": 4}],
        remove_indices=[0],
        chance_none=50,
        template_flags="calculate_each_item",
        home=home,
        workspace=workspace,
    )
    assert edit_plan["status"] == "pending"
    assert target.read_bytes() == before_edit
    edited = edit_plan["leveledList"]
    assert [(entry["rawFormId"], entry["level"], entry["count"]) for entry in edited["entries"]] == [
        (LOCAL_POTION, 5, 1),
        (LOCAL_POTION, 2, 4),
    ]
    assert edited["chanceNone"] == 50
    assert edited["flags"] == 2
    assert edited["count"] == 2
    edited_summary = " | ".join(edit_plan["preview"]["entryChanges"]["summary"])
    assert "added 0x01000801 x4 at level 2" in edited_summary
    assert "removed 0x01000800 x2 at level 1" in edited_summary
    assert "chanceNone 25 -> 50" in edited_summary
    assert edit_plan["preview"]["validation"]["ok"] is True

    applied_edit = editing.apply_plan(edit_plan["planId"], home=home)
    assert applied_edit["status"] == "applied"
    reopened = _raw_subrecords(target, plan["rawFormId"])
    assert reopened[2][1] == bytes([50])
    assert reopened[3][1] == bytes([2])
    assert reopened[5][1] == bytes([2])
    levels = [
        struct.unpack("<HHIHH", payload)
        for signature, payload in reopened
        if signature == b"LVLO"
    ]
    assert [(level, ref, count) for level, _u1, ref, count, _u2 in levels] == [
        (5, LOCAL_POTION, 1),
        (2, LOCAL_POTION, 4),
    ]


def test_leveled_npc_and_spell_create_with_chances_and_templates(
    home: Path, workspace: Path, target: Path
) -> None:
    npc = editing.leveled_list_create(
        "Author.esp",
        signature="LVLN",
        editor_id="BanditList",
        entries=[{"npc": "TestBandit", "level": 3, "count": 1}],
        chance_none=10,
        template_flags=["calculate_for_each_item_in_count"],
        global_value="TestGlobal",
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert npc["status"] == "applied"
    assert npc["leveledList"]["kind"] == "leveled_npc"
    npc_subs = _raw_subrecords(target, npc["rawFormId"])
    assert [signature for signature, _ in npc_subs] == [
        b"EDID",
        b"OBND",
        b"LVLD",
        b"LVLF",
        b"LVLG",
        b"LLCT",
        b"LVLO",
    ]
    assert npc_subs[2][1] == bytes([10])
    assert npc_subs[3][1] == bytes([2])
    assert struct.unpack("<I", npc_subs[4][1])[0] == LOCAL_GLOBAL
    assert npc_subs[5][1] == bytes([1])
    assert npc_subs[6][1] == struct.pack("<HHIHH", 3, 0, LOCAL_BANDIT, 1, 0)

    spell = editing.leveled_list_create(
        "Author.esp",
        kind="spell",
        editor_id="SpellList",
        entries=[{"spell": "TestSpell", "level": 4, "count": 2}],
        chance_none=0,
        template_flags="use_all_spells",
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert spell["status"] == "applied"
    assert spell["leveledList"]["kind"] == "leveled_spell"
    assert spell["leveledList"]["flags"] == 4
    assert spell["leveledList"]["flagNames"] == ["Use All Spells"]
    spell_subs = _raw_subrecords(target, spell["rawFormId"])
    assert [signature for signature, _ in spell_subs] == [
        b"EDID",
        b"OBND",
        b"LVLD",
        b"LVLF",
        b"LLCT",
        b"LVLO",
    ]
    assert spell_subs[2][1] == bytes([0])
    assert spell_subs[3][1] == bytes([4])
    assert spell_subs[5][1] == struct.pack("<HHIHH", 4, 0, LOCAL_SPELL, 2, 0)

    with pytest.raises(LeveledListAuthoringError) as exc_info:
        editing.leveled_list_create(
            "Author.esp",
            kind="UNKNOWN",
            editor_id="BadKind",
            home=home,
            workspace=workspace,
        )
    assert exc_info.value.code == "invalid_signature"

    with pytest.raises(LeveledListAuthoringError) as exc_info:
        editing.leveled_list_create(
            "Author.esp",
            kind="LVSP",
            editor_id="BadGlobal",
            entries=[{"spell": "TestSpell"}],
            global_value="TestGlobal",
            home=home,
            workspace=workspace,
        )
    assert exc_info.value.code == "invalid_value"


def test_invalid_references_and_flags_fail_before_plan_or_write(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    assert editing.list_plans(home=home) == []

    with pytest.raises(ContainerAuthoringError) as exc_info:
        editing.container_create(
            "Author.esp",
            editor_id="BadChest",
            items=[{"item": "MissingItem", "count": 1}],
            home=home,
            workspace=workspace,
        )
    assert exc_info.value.code == "reference_not_found"
    assert "MissingItem" in exc_info.value.message
    assert target.read_bytes() == before
    assert editing.list_plans(home=home) == []

    with pytest.raises(LeveledListAuthoringError) as exc_info:
        editing.leveled_list_create(
            "Author.esp",
            kind="LVLI",
            editor_id="BadList",
            entries=[{"item": "MissingItem", "level": 1, "count": 1}],
            home=home,
            workspace=workspace,
        )
    assert exc_info.value.code == "reference_not_found"
    assert target.read_bytes() == before
    assert editing.list_plans(home=home) == []

    with pytest.raises(ContainerAuthoringError) as exc_info:
        editing.container_create(
            "Author.esp",
            editor_id="BadLocalFormId",
            items=["0x0100FFFF"],
            home=home,
            workspace=workspace,
        )
    assert exc_info.value.code == "reference_not_found"

    with pytest.raises(ContainerAuthoringError) as exc_info:
        editing.container_create(
            "Author.esp",
            editor_id="BadSymbol",
            items=["$missing"],
            home=home,
            workspace=workspace,
        )
    assert exc_info.value.code == "unknown_symbol"

    with pytest.raises(ContainerAuthoringError) as exc_info:
        editing.container_create(
            "Author.esp",
            editor_id="BadFlags",
            items=["TestSword"],
            template_flags="not_a_real_flag",
            home=home,
            workspace=workspace,
        )
    assert exc_info.value.code == "invalid_template_flags"

    with pytest.raises(LeveledListAuthoringError) as exc_info:
        editing.leveled_list_create(
            "Author.esp",
            kind="LVLI",
            editor_id="BadChance",
            entries=["TestSword"],
            chance_none=101,
            home=home,
            workspace=workspace,
        )
    assert exc_info.value.code == "invalid_value"

    def failing_lookup(query: str) -> Any:
        raise RuntimeError(f"no record for {query}")

    with pytest.raises(ContainerAuthoringError) as exc_info:
        editing.container_create(
            "Author.esp",
            editor_id="BadLookup",
            items=["GhostItem"],
            resolve_form_id=failing_lookup,
            home=home,
            workspace=workspace,
        )
    assert exc_info.value.code == "reference_not_found"
    assert "GhostItem" in exc_info.value.message
    assert target.read_bytes() == before
    assert editing.list_plans(home=home) == []
    assert editing.list_backups() == []

    created = editing.container_create(
        "Author.esp",
        editor_id="GoodChest",
        items=["TestSword"],
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert created["status"] == "applied"
    list_created = editing.leveled_list_create(
        "Author.esp",
        kind="LVLI",
        editor_id="GoodList",
        entries=["TestSword"],
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert list_created["status"] == "applied"
    applied_bytes = target.read_bytes()
    plans_before = len(editing.list_plans(home=home))

    with pytest.raises(ContainerAuthoringError) as exc_info:
        editing.container_edit(
            "Author.esp",
            "GoodChest",
            add_items=["MissingItem"],
            home=home,
            workspace=workspace,
        )
    assert exc_info.value.code == "reference_not_found"
    assert target.read_bytes() == applied_bytes
    assert len(editing.list_plans(home=home)) == plans_before

    with pytest.raises(LeveledListAuthoringError) as exc_info:
        editing.leveled_list_edit(
            "Author.esp",
            "GoodList",
            add_entries=["MissingItem"],
            home=home,
            workspace=workspace,
        )
    assert exc_info.value.code == "reference_not_found"
    assert target.read_bytes() == applied_bytes
    assert len(editing.list_plans(home=home)) == plans_before


def test_symbolic_references_compose_plans_for_create_and_edit(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    first = editing.create_record(
        "Author.esp",
        signature="MISC",
        editor_id="SymbolSword",
        subrecords=[],
        symbol="$sword",
        home=home,
        workspace=workspace,
    )
    assert first["status"] == "pending"
    plan_id = first["planId"]
    assert first["formId"] == "0x01000805"

    second = editing.container_create(
        "Author.esp",
        editor_id="SymbolChest",
        items=[{"item": "$sword", "count": 2}],
        symbol="$chest",
        plan_id=plan_id,
        home=home,
        workspace=workspace,
    )
    assert second["status"] == "pending"
    assert second["formId"] == "0x01000806"
    assert second["container"]["items"][0]["formId"] == "0x01000805"
    sword_symbol = next(
        entry for entry in second["symbolicReferences"] if entry["symbol"] == "$sword"
    )
    assert sword_symbol["references"][-1]["kind"] == "container_create"
    assert target.read_bytes() == before

    edited = editing.container_edit(
        "Author.esp",
        "SymbolChest",
        add_items=[{"item": "$sword", "count": 1}],
        plan_id=plan_id,
        home=home,
        workspace=workspace,
    )
    assert edited["status"] == "pending"
    assert [item["formId"] for item in edited["container"]["items"]] == [
        "0x01000805",
        "0x01000805",
    ]
    sword_symbol = next(
        entry for entry in edited["symbolicReferences"] if entry["symbol"] == "$sword"
    )
    assert sword_symbol["references"][-1]["kind"] == "container_edit"
    assert target.read_bytes() == before

    listed = editing.leveled_list_create(
        "Author.esp",
        kind="LVLI",
        editor_id="SymbolList",
        entries=[{"item": "$chest", "level": 1, "count": 1}],
        symbol="$list",
        plan_id=plan_id,
        home=home,
        workspace=workspace,
    )
    assert listed["status"] == "pending"
    assert listed["formId"] == "0x01000807"
    assert listed["leveledList"]["entries"][0]["formId"] == "0x01000806"
    chest_symbol = next(
        entry for entry in listed["symbolicReferences"] if entry["symbol"] == "$chest"
    )
    assert chest_symbol["references"][-1]["kind"] == "leveled_list_create"
    assert target.read_bytes() == before

    applied = editing.apply_plan(plan_id, home=home)
    assert applied["status"] == "applied"
    assert all(entry.get("resolved") is True for entry in applied["symbolicReferences"])
    assert _record_ids(target) == sorted(
        [
            (b"CONT", 0x01000806),
            (b"GLOB", LOCAL_GLOBAL),
            (b"LVLI", 0x01000807),
            (b"MISC", LOCAL_SWORD),
            (b"MISC", LOCAL_POTION),
            (b"MISC", 0x01000805),
            (b"NPC_", LOCAL_BANDIT),
            (b"SPEL", LOCAL_SPELL),
        ]
    )
    subs = _raw_subrecords(target, 0x01000806)
    assert [
        struct.unpack("<Ii", payload)
        for signature, payload in subs
        if signature == b"CNTO"
    ] == [(0x01000805, 2), (0x01000805, 1)]
    list_subs = _raw_subrecords(target, 0x01000807)
    assert [
        struct.unpack("<HHIHH", payload)
        for signature, payload in list_subs
        if signature == b"LVLO"
    ] == [(1, 0, 0x01000806, 1, 0)]


def test_lookup_resolves_master_references_and_remaps_existing_records(
    home: Path, workspace: Path, target: Path
) -> None:
    container = editing.container_create(
        "Author.esp",
        editor_id="BaseChest",
        items=[{"item": "TestSword", "count": 1}],
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert container["status"] == "applied"
    old_container_id = container["rawFormId"]
    assert old_container_id == 0x01000805

    external_record = {
        "origin": "Other.esm",
        "object_id": 0x1234,
        "record": {
            "origin": "Other.esm",
            "object_id": 0x1234,
            "signature": "MISC",
            "editor_id": "ExternalGem",
        },
    }

    def lookup(query: Any) -> dict[str, Any]:
        text = str(query).strip()
        if text in ("ExternalGem", "Other.esm:0x00001234"):
            return external_record
        raise RuntimeError(f"not indexed: {query}")

    before = target.read_bytes()
    plan = editing.leveled_list_create(
        "Author.esp",
        kind="LVLI",
        editor_id="ExternalLoot",
        entries=[{"item": "ExternalGem", "level": 1, "count": 1}],
        resolve_form_id=lookup,
        lookup_record=lookup,
        home=home,
        workspace=workspace,
    )
    assert plan["status"] == "pending"
    assert target.read_bytes() == before
    assert plan["addedMasters"] == ["Other.esm"]
    assert plan["mastersAfter"] == ["Skyrim.esm", "Other.esm"]
    assert plan["formId"] == "0x02000806"
    assert plan["leveledList"]["entries"][0]["formId"] == "0x01001234"
    assert plan["remappedSelfRecords"]

    applied = editing.apply_plan(plan["planId"], home=home)
    assert applied["status"] == "applied"
    assert editing.inspect_plugin(target)["masters"] == [
        "Skyrim.esm",
        "Other.esm",
    ]
    assert _raw_subrecords(target, 0x02000805)[3][1] == struct.pack(
        "<Ii", 0x02000800, 1
    )
    assert _raw_subrecords(target, 0x02000806)[5][1] == struct.pack(
        "<HHIHH", 1, 0, 0x01001234, 1, 0
    )

    edit_plan = editing.container_edit(
        "Author.esp",
        "BaseChest",
        add_items=[{"item": "ExternalGem", "count": 3}],
        resolve_form_id=lookup,
        lookup_record=lookup,
        home=home,
        workspace=workspace,
    )
    assert edit_plan["status"] == "pending"
    assert edit_plan["addedMasters"] == []
    assert [(item["formId"], item["count"]) for item in edit_plan["container"]["items"]] == [
        ("0x02000800", 1),
        ("0x01001234", 3),
    ]
    applied_edit = editing.apply_plan(edit_plan["planId"], home=home)
    assert applied_edit["status"] == "applied"
    subs = _raw_subrecords(target, 0x02000805)
    assert [
        struct.unpack("<Ii", payload)
        for signature, payload in subs
        if signature == b"CNTO"
    ] == [(0x02000800, 1), (0x01001234, 3)]

    def third_lookup(query: Any) -> dict[str, Any]:
        text = str(query).strip()
        if text in ("ThirdGem", "Third.esm:0x00000055"):
            return {
                "origin": "Third.esm",
                "object_id": 0x55,
                "record": {
                    "origin": "Third.esm",
                    "object_id": 0x55,
                    "signature": "MISC",
                    "editor_id": "ThirdGem",
                },
            }
        raise RuntimeError(f"not indexed: {query}")

    third_plan = editing.container_edit(
        "Author.esp",
        "BaseChest",
        add_items=[{"item": "ThirdGem", "count": 2}],
        resolve_form_id=third_lookup,
        lookup_record=third_lookup,
        home=home,
        workspace=workspace,
    )
    assert third_plan["status"] == "pending"
    assert third_plan["addedMasters"] == ["Third.esm"]
    assert third_plan["mastersAfter"] == ["Skyrim.esm", "Other.esm", "Third.esm"]
    assert third_plan["formId"] == "0x03000805"
    assert [
        (item["formId"], item["count"]) for item in third_plan["container"]["items"]
    ] == [
        ("0x03000800", 1),
        ("0x01001234", 3),
        ("0x02000055", 2),
    ]
    applied_third = editing.apply_plan(third_plan["planId"], home=home)
    assert applied_third["status"] == "applied"
    assert editing.inspect_plugin(target)["masters"] == [
        "Skyrim.esm",
        "Other.esm",
        "Third.esm",
    ]
    subs = _raw_subrecords(target, 0x03000805)
    assert [
        struct.unpack("<Ii", payload)
        for signature, payload in subs
        if signature == b"CNTO"
    ] == [(0x03000800, 1), (0x01001234, 3), (0x02000055, 2)]


def test_tool_module_registers_and_calls_authoring_tools(
    home: Path, workspace: Path, target: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import container_leveled

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    for name in (
        "skyrim_container_create",
        "skyrim_container_edit",
        "skyrim_leveled_list_create",
        "skyrim_leveled_list_edit",
    ):
        assert name in tools

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, Any] = {}

        def tool(self, annotations: Any = None) -> Any:
            def decorate(fn: Any) -> Any:
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    class FakeEngine:
        def _resolve_identity(self, query: Any) -> Any:
            raise RuntimeError("index unavailable")

    def call(ctx: Any, fn: Any) -> Any:
        return fn(FakeEngine())

    fake = FakeMCP()
    container_leveled.register(fake, call, object(), object())
    before = target.read_bytes()

    refused = fake.tools["skyrim_container_create"](
        None,
        "Author.esp",
        editor_id="ToolBad",
        items=["MissingItem"],
    )
    assert refused["ok"] is False
    assert refused["errorType"] == "reference_not_found"
    assert target.read_bytes() == before

    created = fake.tools["skyrim_container_create"](
        None,
        "Author.esp",
        editor_id="ToolChest",
        items=[{"item": "TestSword", "count": 2}],
        template_flags=["respawns"],
    )
    assert created["ok"] is True
    assert created["status"] == "pending"
    assert created["container"]["items"][0]["formId"] == "0x01000800"
    assert created["preview"]["validation"]["ok"] is True

    edited = fake.tools["skyrim_container_edit"](
        None,
        "Author.esp",
        "ToolChest",
        add_items=[{"item": "TestPotion", "count": 2}],
        template_flags="show_owner",
        plan_id=created["planId"],
    )
    assert edited["ok"] is True
    assert edited["status"] == "pending"
    assert [item["formId"] for item in edited["container"]["items"]] == [
        "0x01000800",
        "0x01000801",
    ]

    listed = fake.tools["skyrim_leveled_list_create"](
        None,
        "Author.esp",
        kind="LVLI",
        editor_id="ToolList",
        entries=[{"item": "TestPotion", "level": 2, "count": 3}],
        chance_none=15,
        flags="special_loot",
        apply=True,
    )
    assert listed["ok"] is True
    assert listed["status"] == "applied"
    assert listed["leveledList"]["chanceNone"] == 15
    assert listed["leveledList"]["flags"] == 8

    list_edited = fake.tools["skyrim_leveled_list_edit"](
        None,
        "Author.esp",
        "ToolList",
        chance_none=5,
        count=1,
        apply=True,
    )
    assert list_edited["ok"] is True
    assert list_edited["status"] == "applied"
    assert list_edited["leveledList"]["chanceNone"] == 5
