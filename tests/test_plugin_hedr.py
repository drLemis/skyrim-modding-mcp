"""Regression tests for the Skyrim SE TES4 HEDR version."""

from __future__ import annotations

from pathlib import Path

import pytest

from skyrim_modding_mcp import editing


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    monkeypatch.setenv("SKYRIM_MODDING_MCP_HOME", str(path))
    return path


def test_build_plugin_bytes_uses_skyrim_se_hedr_version() -> None:
    data = editing.build_plugin_bytes(
        kind="esp", masters=["Skyrim.esm"], description="HEDR test"
    )
    info = editing.inspect_plugin_bytes(data, name="HedrTest.esp")
    assert info["hedrVersion"] == pytest.approx(1.71, abs=0.001)
    assert info["masters"] == ["Skyrim.esm"]


def test_created_plugin_reports_hedr_version_171(home: Path) -> None:
    result = editing.create_plugin("HedrCreated.esp", apply=True)
    assert result["ok"] is True
    info = editing.inspect_plugin(Path(result["targetPath"]))
    assert info["hedrVersion"] == pytest.approx(1.71, abs=0.001)
