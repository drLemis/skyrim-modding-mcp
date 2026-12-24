"""Unit tests for the safe editing core: plans, preview, apply, backup, undo."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import (
    EditingError,
    PathOutsideWorkspaceError,
    PlanStateError,
    StaleFileError,
    ValidationFailedError,
)


def _sub(signature: bytes, payload: bytes) -> bytes:
    return signature + struct.pack("<H", len(payload)) + payload


def _record(signature: bytes, form_id: int, payload: bytes) -> bytes:
    return (
        struct.pack("<4sIIIHHHH", signature, len(payload), 0, form_id, 0, 0, 0, 0)
        + payload
    )


def _group(label: bytes, records: list[bytes]) -> bytes:
    blob = b"".join(records)
    return b"GRUP" + struct.pack("<I", 24 + len(blob)) + label + b"\x00" * 12 + blob


def _plugin(label: str = "Original", editor_id: str = "EditCoreStat") -> bytes:
    payload = _sub(b"CNAM", label.encode("utf-8") + b"\x00")
    for master in ["Skyrim.esm"]:
        payload += _sub(b"MAST", master.encode("utf-8") + b"\x00")
        payload += _sub(b"DATA", b"\x00" * 8)
    header = (
        struct.pack("<4sIIIHHHH", b"TES4", len(payload), 0, 0, 0, 0, 0, 0)
        + payload
    )
    record = _sub(b"EDID", editor_id.encode("utf-8") + b"\x00")
    stat = _record(b"STAT", 0x00000800, record)
    return header + _group(b"STAT", [stat])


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
    path = workspace / "EditCore.esp"
    path.write_bytes(_plugin("Original"))
    return path


def test_preview_creates_pending_plan_and_writes_nothing(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    draft = _plugin("Changed")

    plan = editing.create_plan("EditCore.esp", draft_bytes=draft)

    assert plan["ok"] is True
    assert plan["planId"].startswith("plan-")
    assert plan["status"] == "pending"
    assert Path(plan["targetPath"]).resolve() == target.resolve()
    assert plan["preview"]["changed"] is True
    assert plan["preview"]["sizeBefore"] == len(before)
    assert plan["preview"]["sizeAfter"] == len(draft)
    assert plan["preview"]["summary"]
    assert plan["validation"]["ok"] is True
    assert plan["validation"]["findings"] == []
    assert plan["expectedStamp"]["sha256"] == editing.sha256_bytes(before)
    assert plan["expectedHash"] == editing.sha256_bytes(before)
    assert Path(plan["draftPath"]).is_file()
    assert Path(plan["draftPath"]).read_bytes() == draft
    assert (home / "plans" / plan["planId"] / "plan.json").is_file()

    # Previewing an existing plan must not touch the target either.
    preview = editing.preview_plan(plan["planId"])
    assert preview["ok"] is True
    assert preview["planId"] == plan["planId"]
    assert preview["validation"]["ok"] is True

    target.write_bytes(before)
    assert target.read_bytes() == before
    assert editing.list_backups() == []


def test_preview_refreshes_from_staged_draft(target: Path) -> None:
    plan = editing.create_plan(target, draft_bytes=_plugin("First"))
    first_summary = plan["preview"]["summary"]

    updated = editing.stage_draft(plan["planId"], _plugin("Second"))

    assert updated["preview"]["summary"] != first_summary
    assert updated["validation"]["ok"] is True
    assert Path(updated["draftPath"]).read_bytes() == _plugin("Second")
    loaded = editing.load_plan(plan["planId"])
    assert loaded["preview"]["sizeAfter"] == len(_plugin("Second"))


def test_discard_removes_pending_plan_without_writing(target: Path) -> None:
    before = target.read_bytes()
    plan = editing.create_plan(target, draft_bytes=_plugin("DiscardMe"))

    result = editing.discard_plan(plan["planId"])

    assert result["ok"] is True
    assert result["status"] == "discarded"
    assert result["discardedAt"]
    assert not Path(plan["draftPath"]).exists()
    assert target.read_bytes() == before
    assert editing.list_backups() == []
    with pytest.raises(PlanStateError):
        editing.apply_plan(plan["planId"])


def test_apply_plan_writes_atomically_and_stores_backup_then_undo(
    home: Path, target: Path
) -> None:
    before = target.read_bytes()
    draft = _plugin("Applied")
    plan = editing.create_plan(target, draft_bytes=draft)

    applied = editing.apply_plan(plan["planId"])

    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert applied["appliedAt"]
    assert target.read_bytes() == draft
    assert not list(target.parent.glob("*.tmp*"))
    backup = applied["backup"]
    assert backup is not None
    assert backup["backupId"] == applied["backupId"]
    assert backup["kind"] == "pre-apply"
    assert Path(backup["backupPath"]).is_file()
    assert Path(backup["backupPath"]).read_bytes() == before
    assert Path(backup["backupPath"]).resolve().is_relative_to(home.resolve())

    # Applying twice is refused.
    with pytest.raises(PlanStateError):
        editing.apply_plan(plan["planId"])

    history = editing.edit_history()
    assert history["ok"] is True
    plan_ids = [item["planId"] for item in history["plans"]]
    assert plan["planId"] in plan_ids
    assert any(
        item["backupId"] == backup["backupId"] for item in history["backups"]
    )

    undo = editing.undo_edit()

    assert undo["ok"] is True
    assert target.read_bytes() == before
    assert undo["restored"]["backupId"] == backup["backupId"]
    assert undo["restored"]["restoredAt"]
    # The overwrite during undo also stores a safety backup.
    assert undo["backup"] is not None
    assert undo["backup"]["kind"] == "undo-safety"
    assert Path(undo["backup"]["backupPath"]).read_bytes() == draft
    backups = editing.list_backups()
    restored = next(b for b in backups if b["backupId"] == backup["backupId"])
    assert restored["restoredAt"] is not None
    # No pre-apply backup remains to undo.
    with pytest.raises(EditingError):
        editing.undo_edit()


def test_apply_refuses_stale_target_file(target: Path) -> None:
    plan = editing.create_plan(target, draft_bytes=_plugin("StaleDraft"))
    external = _plugin("ExternalChange")
    target.write_bytes(external)

    with pytest.raises(StaleFileError) as exc_info:
        editing.apply_plan(plan["planId"])

    assert exc_info.value.code == "stale_file"
    assert target.read_bytes() == external
    assert editing.list_backups() == []
    assert editing.load_plan(plan["planId"])["status"] == "pending"


def test_apply_refuses_when_new_target_appears(workspace: Path) -> None:
    target = workspace / "NewFile.esp"
    plan = editing.create_plan(target, draft_bytes=_plugin("New"))
    assert plan["expectedStamp"] is None
    assert plan["expectedHash"] is None
    assert plan["preview"]["changed"] is True
    target.write_bytes(_plugin("Appeared"))

    with pytest.raises(StaleFileError):
        editing.apply_plan(plan["planId"])
    assert target.read_bytes() == _plugin("Appeared")


def test_failed_validation_leaves_target_unchanged(
    home: Path, workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    plan = editing.create_plan(target, draft_bytes=b"this is not a plugin")
    assert plan["status"] == "pending"
    assert plan["validation"]["ok"] is False
    kinds = {finding["kind"] for finding in plan["validation"]["findings"]}
    assert "invalid_plugin" in kinds

    with pytest.raises(ValidationFailedError) as exc_info:
        editing.apply_plan(plan["planId"])

    error = exc_info.value
    assert error.code == "validation_failed"
    assert error.details["planId"] == plan["planId"]
    assert error.details["validation"]["ok"] is False
    assert target.read_bytes() == before
    assert editing.list_backups() == []
    assert not list(target.parent.glob("*.tmp*"))
    assert editing.load_plan(plan["planId"])["status"] == "pending"


def test_custom_validator_can_reject_draft(workspace: Path) -> None:
    target = workspace / "custom.txt"
    target.write_bytes(b"before\n")

    def reject(path: Path, context: dict) -> list[dict]:
        assert path.is_file()
        assert Path(context["targetPath"]).resolve() == target.resolve()
        return [
            {
                "severity": "error",
                "kind": "custom_rule",
                "message": "Custom rule rejected the draft.",
            }
        ]

    editing.register_validator("test-custom-reject", reject, extensions=[".txt"])
    try:
        plan = editing.create_plan(target, draft_bytes=b"after\n")
        assert plan["validation"]["ok"] is False
        assert plan["validation"]["findings"][0]["kind"] == "custom_rule"
        with pytest.raises(ValidationFailedError):
            editing.apply_plan(plan["planId"])
        assert target.read_bytes() == b"before\n"
    finally:
        editing.unregister_validator("test-custom-reject")

    plan = editing.create_plan(target, draft_bytes=b"after\n")
    applied = editing.apply_plan(plan["planId"])
    assert applied["status"] == "applied"
    assert target.read_bytes() == b"after\n"


def test_one_shot_submit_edit_applies_and_default_plans_only(
    workspace: Path, target: Path
) -> None:
    before = target.read_bytes()
    draft = _plugin("OneShot")

    applied = editing.submit_edit(target, draft_bytes=draft, apply=True)

    assert applied["ok"] is True
    assert applied["planId"]
    assert applied["status"] == "applied"
    assert target.read_bytes() == draft
    assert applied["backup"]["sha256"] == editing.sha256_bytes(before)

    pending_draft = _plugin("PendingOnly")
    pending = editing.submit_edit(
        "EditCore.esp",
        draft_bytes=pending_draft,
        workspace=workspace,
    )
    assert pending["ok"] is True
    assert pending["status"] == "pending"
    assert pending["planId"] != applied["planId"]
    assert target.read_bytes() == draft


def test_preview_helper_and_plan_metadata_are_extensible(
    workspace: Path, target: Path
) -> None:
    seen: list[bytes] = []

    def helper(before: bytes | None, after: bytes, context: dict) -> dict:
        seen.append(after)
        return {"customField": f"{len(before or b'')}->{len(after)}:{context['targetPath']}"}

    def warn(path: Path, context: dict) -> dict:
        return {"severity": "warning", "kind": "style", "message": "just a warning"}

    editing.register_preview_helper("test-helper", helper, extensions=[".esp"])
    editing.register_validator("test-warning", warn, extensions=[".esp"])
    try:
        plan = editing.create_plan(
            target,
            draft_bytes=_plugin("Extensible"),
            operations=[{"op": "set", "field": "CNAM"}],
            masters=["Skyrim.esm"],
            form_id_allocations=[{"formId": "0x00000801"}],
            symbolic_references=[{"name": "EditCoreStat"}],
            metadata={"ticket": 48},
        )
        assert plan["preview"]["helpers"]["test-helper"]["customField"].endswith(
            str(target)
        )
        assert plan["validation"]["ok"] is True
        assert plan["validation"]["summary"]["warnings"] == 1
        assert plan["operations"] == [{"op": "set", "field": "CNAM"}]
        assert plan["masters"] == ["Skyrim.esm"]
        assert plan["formIdAllocations"] == [{"formId": "0x00000801"}]
        assert plan["symbolicReferences"] == [{"name": "EditCoreStat"}]
        assert plan["metadata"] == {"ticket": 48}
        assert seen

        editing.set_preview(
            plan["planId"], {"summary": "manual preview", "changed": True}
        )
        editing.set_validation(
            plan["planId"],
            [{"severity": "info", "kind": "manual", "message": "manual"}],
        )
        updated = editing.update_plan(
            plan["planId"], operations=[{"op": "manual"}], metadata={"ticket": 48, "x": 1}
        )
        assert updated["preview"]["summary"] == "manual preview"
        assert updated["validation"]["findings"][0]["kind"] == "manual"
        assert updated["operations"] == [{"op": "manual"}]
        assert updated["metadata"]["x"] == 1
    finally:
        editing.unregister_preview_helper("test-helper")
        editing.unregister_validator("test-warning")


def test_paths_stay_inside_workspace_or_are_explicit(
    workspace: Path, tmp_path: Path
) -> None:
    with pytest.raises(PathOutsideWorkspaceError):
        editing.resolve_target_path("../escape.esp")

    explicit = tmp_path / "elsewhere" / "Explicit.esp"
    assert editing.resolve_target_path(explicit) == explicit.resolve()
    assert editing.resolve_target_path("sub/../Inside.esp") == (
        workspace / "Inside.esp"
    ).resolve()


def test_missing_plan_errors(home: Path) -> None:
    with pytest.raises(editing.PlanNotFoundError):
        editing.load_plan("plan-missing")
    with pytest.raises(editing.PlanNotFoundError):
        editing.apply_plan("plan-missing")


def test_mcp_tool_module_registers_and_calls_editing_tools(
    home: Path, target: Path
) -> None:
    from skyrim_modding_mcp import server
    from skyrim_modding_mcp.tool_modules import edit_core

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    for name in (
        "skyrim_edit_apply",
        "skyrim_edit_preview",
        "skyrim_edit_discard",
        "skyrim_edit_history",
        "skyrim_edit_undo",
    ):
        assert name in tools

    class FakeMCP:
        def __init__(self) -> None:
            self.tools: dict[str, object] = {}

        def tool(self, annotations=None):
            def decorate(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    fake = FakeMCP()
    edit_core.register(
        fake,
        lambda ctx, fn: fn(SimpleNamespace()),
        object(),
        object(),
    )

    before = target.read_bytes()
    plan = editing.create_plan(target, draft_bytes=_plugin("ToolApplied"))
    applied = fake.tools["skyrim_edit_apply"](None, plan["planId"])
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert target.read_bytes() == _plugin("ToolApplied")

    preview = fake.tools["skyrim_edit_preview"](None, plan["planId"])
    assert preview["ok"] is True
    assert preview["planId"] == plan["planId"]

    history = fake.tools["skyrim_edit_history"](None)
    assert history["ok"] is True
    assert any(item["planId"] == plan["planId"] for item in history["plans"])

    # Errors are returned as structured tool replies instead of raising.
    missing = fake.tools["skyrim_edit_apply"](None, "plan-missing")
    assert missing["ok"] is False
    assert missing["errorType"] == "plan_not_found"

    undo = fake.tools["skyrim_edit_undo"](None)
    assert undo["ok"] is True
    assert target.read_bytes() == before

    other = editing.create_plan(target, draft_bytes=_plugin("ToDiscard"))
    discarded = fake.tools["skyrim_edit_discard"](None, other["planId"])
    assert discarded["ok"] is True
    assert discarded["status"] == "discarded"
    assert target.read_bytes() == before
