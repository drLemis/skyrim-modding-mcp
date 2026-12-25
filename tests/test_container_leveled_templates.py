"""Tests for template support in container and leveled list creation."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

import bethkit as bk
import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import (
    ContainerAuthoringError,
    LeveledListAuthoringError,
)

LOCAL_SWORD = 0x01000800
LOCAL_POTION = 0x01000801
LOCAL_BANDIT = 0x01000802
LOCAL_SPELL = 0x01000803
LOCAL_GLOBAL = 0x01000804
LOCAL_CONT_TEMPLATE = 0x01000900
LOCAL_LVLI_TEMPLATE = 0x01000901
LOCAL_LVLN_TEMPLATE = 0x01000902
LOCAL_LVSP_TEMPLATE = 0x01000903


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


def _record_from_subrecords(
    signature: bytes,
    form_id: int,
    subrecords: list[tuple[bytes, bytes]],
) -> bytes:
    return _record(
        signature,
        form_id,
        b"".join(_sub(sig, payload) for sig, payload in subrecords),
    )


def _simple(signature: bytes, form_id: int, editor_id: str) -> bytes:
    return _record_from_subrecords(
        signature, form_id, [(b"EDID", editor_id.encode("utf-8") + b"\x00")]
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


def _record_signature(path: Path, form_id: int) -> bytes:
    with bk.Plugin.open(path, bk.Game.SKYRIM_SE) as plugin:
        record = plugin.find_record(form_id)
        assert record is not None
        return bytes(record.signature)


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


def _container_template_subrecords(
    editor_id: str = "TemplateChest",
    *,
    flags: int = 0x02,
    weight: float = 42.5,
    item_form_id: int = LOCAL_SWORD,
    item_count: int = 7,
) -> list[tuple[bytes, bytes]]:
    return [
        (b"EDID", editor_id.encode("utf-8") + b"\x00"),
        (b"OBND", struct.pack("<6h", -20, -20, -20, 20, 20, 20)),
        (b"FULL", b"Template Chest\x00"),
        (b"MODL", b"Clutter\\Containers\\Chest.nif\x00"),
        (b"COCT", struct.pack("<I", 1)),
        (b"CNTO", struct.pack("<Ii", item_form_id, item_count)),
        (b"DATA", struct.pack("<Bf", flags, weight)),
    ]


def _leveled_template_subrecords(
    editor_id: str,
    *,
    chance: int,
    flags: int,
    entry: tuple[int, int, int],
    global_form_id: int | None = None,
) -> list[tuple[bytes, bytes]]:
    level, item_form_id, count = entry
    subrecords: list[tuple[bytes, bytes]] = [
        (b"EDID", editor_id.encode("utf-8") + b"\x00"),
        (b"OBND", b"\x00" * 12),
        (b"LVLD", bytes([chance])),
        (b"LVLF", bytes([flags])),
    ]
    if global_form_id is not None:
        subrecords.append((b"LVLG", struct.pack("<I", global_form_id)))
    subrecords.append((b"LLCT", bytes([1])))
    subrecords.append(
        (b"LVLO", struct.pack("<HHIHH", level, 0, item_form_id, count, 0))
    )
    return subrecords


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
                _group(
                    b"CONT",
                    [
                        _record_from_subrecords(
                            b"CONT",
                            LOCAL_CONT_TEMPLATE,
                            _container_template_subrecords(),
                        )
                    ],
                ),
                _group(
                    b"LVLI",
                    [
                        _record_from_subrecords(
                            b"LVLI",
                            LOCAL_LVLI_TEMPLATE,
                            _leveled_template_subrecords(
                                "TemplateItems",
                                chance=20,
                                flags=0x03,
                                entry=(2, LOCAL_SWORD, 4),
                                global_form_id=LOCAL_GLOBAL,
                            ),
                        )
                    ],
                ),
                _group(
                    b"LVLN",
                    [
                        _record_from_subrecords(
                            b"LVLN",
                            LOCAL_LVLN_TEMPLATE,
                            _leveled_template_subrecords(
                                "TemplateBandits",
                                chance=10,
                                flags=0x01,
                                entry=(1, LOCAL_BANDIT, 3),
                            ),
                        )
                    ],
                ),
                _group(
                    b"LVSP",
                    [
                        _record_from_subrecords(
                            b"LVSP",
                            LOCAL_LVSP_TEMPLATE,
                            _leveled_template_subrecords(
                                "TemplateSpells",
                                chance=5,
                                flags=0x04,
                                entry=(3, LOCAL_SPELL, 2),
                            ),
                        )
                    ],
                ),
            ],
        )
    )
    return path


def test_container_template_clones_model_flags_and_other_subrecords_with_items(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    template_before = _raw_subrecords(target, LOCAL_CONT_TEMPLATE)

    plan = editing.container_create(
        "Author.esp",
        template="TemplateChest",
        editor_id="ClonedChest",
        items=[{"item": "TestPotion", "count": 3}],
        home=home,
        workspace=workspace,
    )

    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["source"] == "template"
    assert plan["template"]["sourcePlugin"] == "Author.esp"
    assert plan["template"]["sourceEditorId"] == "TemplateChest"
    assert plan["template"]["sourceSignature"] == "CONT"
    assert plan["formId"] == "0x01000805"
    assert target.read_bytes() == before
    report = plan["container"]
    assert report["source"] == "template"
    assert report["template"]["sourceEditorId"] == "TemplateChest"
    assert report["items"] == [
        {
            "formId": "0x01000801",
            "rawFormId": LOCAL_POTION,
            "origin": "Author.esp",
            "objectId": "0x000801",
            "count": 3,
        }
    ]
    assert report["count"] == 1
    assert report["flags"] == 0x02
    assert report["flagNames"] == ["Respawns"]
    assert report["weight"] == 42.5
    assert plan["preview"]["source"] == "template"
    assert plan["preview"]["template"]["sourceEditorId"] == "TemplateChest"
    assert plan["preview"]["validation"]["ok"] is True
    assert report["schemaDecoded"] is True
    assert plan["formIdAllocations"][-1]["source"] == "template"
    assert plan["formIdAllocations"][-1]["template"]["sourceEditorId"] == "TemplateChest"

    applied = editing.apply_plan(plan["planId"], home=home, workspace=workspace)
    assert applied["status"] == "applied"
    subs = _raw_subrecords(target, plan["rawFormId"])
    by_signature: dict[bytes, list[bytes]] = {}
    for signature, payload in subs:
        by_signature.setdefault(signature, []).append(payload)
    assert by_signature[b"EDID"] == [b"ClonedChest\x00"]
    assert by_signature[b"FULL"] == [b"Template Chest\x00"]
    assert by_signature[b"MODL"] == [b"Clutter\\Containers\\Chest.nif\x00"]
    assert by_signature[b"OBND"] == [struct.pack("<6h", -20, -20, -20, 20, 20, 20)]
    assert by_signature[b"COCT"] == [struct.pack("<I", 1)]
    assert by_signature[b"CNTO"] == [struct.pack("<Ii", LOCAL_POTION, 3)]
    assert by_signature[b"DATA"] == [struct.pack("<Bf", 0x02, 42.5)]
    assert _record_signature(target, plan["rawFormId"]) == b"CONT"
    assert _raw_subrecords(target, LOCAL_CONT_TEMPLATE) == template_before


def test_container_template_preserves_items_and_allows_field_overrides(
    home: Path, workspace: Path, target: Path
) -> None:
    preserve = editing.container_create(
        "Author.esp",
        template="TemplateChest",
        editor_id="PreservedChest",
        home=home,
        workspace=workspace,
    )
    assert preserve["source"] == "template"
    assert preserve["container"]["items"][0]["rawFormId"] == LOCAL_SWORD
    assert preserve["container"]["items"][0]["count"] == 7
    assert preserve["container"]["flags"] == 0x02
    assert preserve["container"]["weight"] == 42.5
    assert preserve["preview"]["validation"]["ok"] is True
    editing.apply_plan(preserve["planId"], home=home, workspace=workspace)

    override = editing.container_create(
        "Author.esp",
        template="TemplateChest",
        editor_id="OverriddenChest",
        items=[{"item": "TestPotion", "count": 2}],
        count=9,
        weight=1.25,
        template_flags=["show_owner"],
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert override["status"] == "applied"
    assert override["container"]["count"] == 9
    assert override["container"]["flags"] == 0x04
    assert override["container"]["weight"] == 1.25
    subs = _raw_subrecords(target, override["rawFormId"])
    assert (b"COCT", struct.pack("<I", 9)) in subs
    assert (b"DATA", struct.pack("<Bf", 0x04, 1.25)) in subs
    assert (b"CNTO", struct.pack("<Ii", LOCAL_POTION, 2)) in subs
    assert any(sig == b"MODL" for sig, _ in subs)


@pytest.mark.parametrize(
    "template, kind, signature, expected_signature, expected_kind",
    [
        ("TemplateItems", None, None, "LVLI", "leveled_item"),
        ("TemplateBandits", "npc", None, "LVLN", "leveled_npc"),
        ("TemplateSpells", None, "LVSP", "LVSP", "leveled_spell"),
    ],
)
def test_leveled_list_template_creation_for_all_signatures(
    home: Path,
    workspace: Path,
    target: Path,
    template: str,
    kind: str | None,
    signature: str | None,
    expected_signature: str,
    expected_kind: str,
) -> None:
    before = target.read_bytes()
    plan = editing.leveled_list_create(
        "Author.esp",
        template=template,
        kind=kind,
        signature=signature,
        editor_id=f"Cloned{expected_signature}",
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert plan["ok"] is True
    assert plan["status"] == "applied"
    assert plan["source"] == "template"
    assert plan["template"]["sourcePlugin"] == "Author.esp"
    assert plan["template"]["sourceEditorId"] == template
    assert plan["signature"] == expected_signature
    report = plan["leveledList"]
    assert report["kind"] == expected_kind
    assert report["signature"] == expected_signature
    assert report["source"] == "template"
    assert report["template"]["sourceEditorId"] == template
    assert report["count"] == 1
    assert len(report["entries"]) == 1
    assert plan["preview"]["validation"]["ok"] is True
    assert report["schemaDecoded"] is True
    assert _record_signature(target, plan["rawFormId"]) == expected_signature.encode(
        "ascii"
    )
    # The source template remains in the plugin and keeps its original data.
    assert _record_signature(target, int(plan["template"]["sourceFormId"], 16)) == (
        expected_signature.encode("ascii")
    )
    assert target.read_bytes() != before

    if template == "TemplateItems":
        assert report["chanceNone"] == 20
        assert report["flags"] == 0x03
        assert report["global"]["rawFormId"] == LOCAL_GLOBAL
        assert report["entries"][0]["rawFormId"] == LOCAL_SWORD
        assert report["entries"][0]["level"] == 2
        assert report["entries"][0]["count"] == 4
    elif template == "TemplateBandits":
        assert report["chanceNone"] == 10
        assert report["flags"] == 0x01
        assert report["global"] is None
        assert report["entries"][0]["rawFormId"] == LOCAL_BANDIT
        assert report["entries"][0]["count"] == 3
    else:
        assert report["chanceNone"] == 5
        assert report["flags"] == 0x04
        assert report["global"] is None
        assert report["entries"][0]["rawFormId"] == LOCAL_SPELL
        assert report["entries"][0]["level"] == 3


def test_leveled_list_template_replaces_entries_and_overrides_fields(
    home: Path, workspace: Path, target: Path
) -> None:
    plan = editing.leveled_list_create(
        "Author.esp",
        template="TemplateItems",
        signature="LVLI",
        editor_id="EditedClonedItems",
        entries=[{"item": "TestPotion", "level": 5, "count": 2}],
        chance_none=0,
        template_flags=["use_all", "special_loot"],
        global_value="TestGlobal",
        home=home,
        workspace=workspace,
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["source"] == "template"
    report = plan["leveledList"]
    assert report["chanceNone"] == 0
    assert report["flags"] == 0x0C
    assert report["flagNames"] == ["Use All", "Special Loot"]
    assert report["count"] == 1
    assert report["global"]["rawFormId"] == LOCAL_GLOBAL
    assert [(entry["rawFormId"], entry["level"], entry["count"]) for entry in report["entries"]] == [
        (LOCAL_POTION, 5, 2)
    ]
    applied = editing.apply_plan(plan["planId"], home=home, workspace=workspace)
    assert applied["status"] == "applied"
    subs = _raw_subrecords(target, plan["rawFormId"])
    assert [sig for sig, _ in subs].count(b"LVLO") == 1
    assert (b"LVLD", bytes([0])) in subs
    assert (b"LVLF", bytes([0x0C])) in subs
    assert (b"LLCT", bytes([1])) in subs
    assert (b"LVLO", struct.pack("<HHIHH", 5, 0, LOCAL_POTION, 2, 0)) in subs


def test_external_template_plugin_adds_masters_and_remaps_form_ids(
    home: Path, workspace: Path, target: Path
) -> None:
    templates = workspace / "Templates.esp"
    templates.write_bytes(
        _plugin_bytes(
            ["Skyrim.esm", "Extra.esm"],
            [
                _group(
                    b"CONT",
                    [
                        _record_from_subrecords(
                            b"CONT",
                            0x02000700,
                            _container_template_subrecords(
                                "ExternalChest",
                                flags=0x04,
                                weight=9.5,
                                item_form_id=0x00000800,
                                item_count=5,
                            ),
                        )
                    ],
                ),
                _group(
                    b"LVLI",
                    [
                        _record_from_subrecords(
                            b"LVLI",
                            0x02000701,
                            _leveled_template_subrecords(
                                "ExternalItems",
                                chance=30,
                                flags=0x08,
                                entry=(4, LOCAL_SWORD, 1),
                            ),
                        )
                    ],
                ),
            ],
        )
    )
    template_bytes_before = templates.read_bytes()

    plan = editing.container_create(
        "Author.esp",
        template="Templates.esp:0x02000700",
        editor_id="ExternalClone",
        items=[{"item": "TestPotion", "count": 2}],
        home=home,
        workspace=workspace,
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["template"]["sourcePlugin"] == "Templates.esp"
    assert plan["template"]["sourceFormId"] == "0x02000700"
    assert plan["mastersBefore"] == ["Skyrim.esm"]
    assert plan["mastersAfter"] == ["Skyrim.esm", "Extra.esm"]
    assert plan["addedMasters"] == ["Extra.esm"]
    assert plan["formId"] == "0x02000805"
    assert plan["remappedSelfRecords"]
    assert plan["container"]["items"][0]["formId"] == "0x02000801"
    assert plan["preview"]["validation"]["ok"] is True
    applied = editing.apply_plan(plan["planId"], home=home, workspace=workspace)
    assert applied["status"] == "applied"
    assert editing.inspect_plugin(target)["masters"] == [
        "Skyrim.esm",
        "Extra.esm",
    ]
    subs = _raw_subrecords(target, 0x02000805)
    assert (b"MODL", b"Clutter\\Containers\\Chest.nif\x00") in subs
    assert (b"FULL", b"Template Chest\x00") in subs
    assert (b"DATA", struct.pack("<Bf", 0x04, 9.5)) in subs
    assert (b"CNTO", struct.pack("<Ii", 0x02000801, 2)) in subs
    assert templates.read_bytes() == template_bytes_before

    list_target = workspace / "ExternalList.esp"
    list_target.write_bytes(_plugin_bytes(["Skyrim.esm"], []))
    listed = editing.leveled_list_create(
        "ExternalList.esp",
        template="ExternalItems",
        template_plugin="Templates.esp",
        signature="LVLI",
        editor_id="ExternalListClone",
        entries=[
            {"item": "Extra.esm:0x00000800", "level": 6, "count": 2}
        ],
        global_value="Extra.esm:0x00000055",
        apply=True,
        home=home,
        workspace=workspace,
    )
    assert listed["ok"] is True
    assert listed["status"] == "applied"
    assert listed["template"]["sourcePlugin"] == "Templates.esp"
    assert listed["signature"] == "LVLI"
    assert listed["mastersAfter"] == ["Skyrim.esm", "Extra.esm"]
    assert listed["leveledList"]["chanceNone"] == 30
    assert listed["leveledList"]["flags"] == 0x08
    assert listed["leveledList"]["global"]["rawFormId"] == 0x01000055
    assert listed["leveledList"]["entries"][0]["rawFormId"] == 0x01000800
    assert listed["leveledList"]["entries"][0]["origin"] == "Extra.esm"
    assert listed["leveledList"]["entries"][0]["level"] == 6
    assert listed["leveledList"]["entries"][0]["count"] == 2
    assert editing.inspect_plugin(list_target)["masters"] == [
        "Skyrim.esm",
        "Extra.esm",
    ]


def test_template_slot_check_ignores_replaced_template_items(
    home: Path, workspace: Path, target: Path
) -> None:
    def lookup(query: Any) -> Any:
        text = str(query)
        if text == "ExternalGem":
            return {
                "origin": "Other.esm",
                "object_id": 0x1234,
                "record": {
                    "origin": "Other.esm",
                    "object_id": 0x1234,
                    "signature": "MISC",
                    "editor_id": "ExternalGem",
                },
            }
        raise RuntimeError(f"not indexed: {query}")

    plan = editing.container_create(
        "Author.esp",
        template="TemplateChest",
        editor_id="MasterChestFromLocalTemplate",
        items=[{"item": "ExternalGem", "count": 2}],
        resolve_form_id=lookup,
        lookup_record=lookup,
        home=home,
        workspace=workspace,
    )
    assert plan["ok"] is True
    assert plan["status"] == "pending"
    assert plan["addedMasters"] == ["Other.esm"]
    assert plan["mastersAfter"] == ["Skyrim.esm", "Other.esm"]
    assert plan["formId"] == "0x02000805"
    report = plan["container"]
    assert report["items"][0]["origin"] == "Other.esm"
    assert report["items"][0]["rawFormId"] == 0x01001234
    assert report["flags"] == 0x02
    assert report["weight"] == 42.5
    assert plan["preview"]["validation"]["ok"] is True
    applied = editing.apply_plan(plan["planId"], home=home, workspace=workspace)
    assert applied["status"] == "applied"
    subs = _raw_subrecords(target, plan["rawFormId"])
    assert (b"CNTO", struct.pack("<Ii", 0x01001234, 2)) in subs
    assert (b"MODL", b"Clutter\\Containers\\Chest.nif\x00") in subs


def test_invalid_templates_fail_before_plan_or_write(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    assert editing.list_plans(home=home) == []

    container_cases: list[tuple[dict[str, Any], str]] = [
        ({"template": "MissingChest"}, "template_not_found"),
        ({"template": "TestSword"}, "invalid_template_signature"),
        ({"template": "TemplateItems"}, "invalid_template_signature"),
        ({"template": {}}, "invalid_template"),
        (
            {"template": "TemplateChest", "template_plugin": "Missing.esp"},
            "template_plugin_not_found",
        ),
    ]
    for extra, code in container_cases:
        with pytest.raises(ContainerAuthoringError) as exc_info:
            editing.container_create(
                "Author.esp",
                editor_id="BadTemplateChest",
                items=["TestSword"],
                home=home,
                workspace=workspace,
                **extra,
            )
        assert exc_info.value.code == code, extra
        assert target.read_bytes() == before
        assert editing.list_plans(home=home) == []

    leveled_cases: list[tuple[dict[str, Any], str]] = [
        (
            {"template": "MissingList", "kind": "LVLI"},
            "template_not_found",
        ),
        (
            {"template": "TestSword", "kind": "LVLI"},
            "invalid_template_signature",
        ),
        (
            {"template": "TemplateChest", "kind": "LVLI"},
            "invalid_template_signature",
        ),
        (
            {"template": "TemplateItems", "kind": "LVLN"},
            "invalid_template_signature",
        ),
        (
            {"template": {"plugin": "Missing.esp", "editorId": "Any"}},
            "template_plugin_not_found",
        ),
    ]
    for extra, code in leveled_cases:
        with pytest.raises(LeveledListAuthoringError) as exc_info:
            editing.leveled_list_create(
                "Author.esp",
                editor_id="BadTemplateList",
                entries=["TestSword"],
                home=home,
                workspace=workspace,
                **extra,
            )
        assert exc_info.value.code == code, extra
        assert target.read_bytes() == before
        assert editing.list_plans(home=home) == []


def test_raw_container_and_leveled_creation_without_template_still_support_edits(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    container_plan = editing.container_create(
        "Author.esp",
        editor_id="RawChest",
        items=[{"item": "TestSword", "count": 2}],
        template_flags="respawns",
        home=home,
        workspace=workspace,
    )
    assert container_plan["ok"] is True
    assert container_plan["source"] == "raw"
    assert container_plan["template"] is None
    assert container_plan["container"]["flags"] == 0x02
    assert container_plan["container"]["weight"] == 0.0
    assert container_plan["preview"]["validation"]["ok"] is True
    assert target.read_bytes() == before
    applied_container = editing.apply_plan(
        container_plan["planId"], home=home, workspace=workspace
    )
    assert applied_container["status"] == "applied"

    before_list = target.read_bytes()
    list_plan = editing.leveled_list_create(
        "Author.esp",
        kind="LVLI",
        editor_id="RawList",
        entries=[{"item": "TestPotion", "level": 2, "count": 3}],
        chance_none=15,
        template_flags="special_loot",
        home=home,
        workspace=workspace,
    )
    assert list_plan["ok"] is True
    assert list_plan["source"] == "raw"
    assert list_plan["template"] is None
    assert list_plan["leveledList"]["chanceNone"] == 15
    assert list_plan["leveledList"]["flags"] == 0x08
    assert list_plan["leveledList"]["count"] == 1
    assert list_plan["preview"]["validation"]["ok"] is True
    assert target.read_bytes() == before_list
    applied_list = editing.apply_plan(
        list_plan["planId"], home=home, workspace=workspace
    )
    assert applied_list["status"] == "applied"
    container_subs = _raw_subrecords(target, container_plan["rawFormId"])
    assert [sig for sig, _ in container_subs] == [
        b"EDID",
        b"OBND",
        b"COCT",
        b"CNTO",
        b"DATA",
    ]
    list_subs = _raw_subrecords(target, list_plan["rawFormId"])
    assert [sig for sig, _ in list_subs] == [
        b"EDID",
        b"OBND",
        b"LVLD",
        b"LVLF",
        b"LLCT",
        b"LVLO",
    ]
    assert (b"CNTO", struct.pack("<Ii", LOCAL_SWORD, 2)) in container_subs
    assert (b"DATA", struct.pack("<Bf", 0x02, 0.0)) in container_subs
    assert (b"LVLD", bytes([15])) in list_subs
    assert (b"LVLF", bytes([0x08])) in list_subs
    assert (b"LVLO", struct.pack("<HHIHH", 2, 0, LOCAL_POTION, 3, 0)) in list_subs


def test_mcp_container_and_leveled_create_tools_forward_templates(
    home: Path, workspace: Path, target: Path
) -> None:
    from skyrim_modding_mcp.tool_modules import container_leveled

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

    container = fake.tools["skyrim_container_create"](
        None,
        "Author.esp",
        template="TemplateChest",
        editor_id="ToolTemplateChest",
        items=[{"item": "TestPotion", "count": 4}],
    )
    assert container["ok"] is True
    assert container["source"] == "template"
    assert container["container"]["items"][0]["formId"] == "0x01000801"
    assert container["container"]["flags"] == 0x02
    assert container["preview"]["validation"]["ok"] is True

    listed = fake.tools["skyrim_leveled_list_create"](
        None,
        "Author.esp",
        template="TemplateItems",
        editor_id="ToolTemplateList",
        entries=[{"item": "TestPotion", "level": 3, "count": 1}],
    )
    assert listed["ok"] is True
    assert listed["source"] == "template"
    assert listed["signature"] == "LVLI"
    assert listed["leveledList"]["entries"][0]["rawFormId"] == LOCAL_POTION
    assert listed["leveledList"]["chanceNone"] == 20
    assert listed["preview"]["validation"]["ok"] is True
