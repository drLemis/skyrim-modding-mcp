"""Regression tests for canonical Skyrim top-level record group order."""

from __future__ import annotations

import struct

from skyrim_modding_mcp import editing
from skyrim_modding_mcp.editing import RawGroup


def _group(label: bytes) -> bytes:
    header = (
        b"GRUP"
        + struct.pack("<I", 24)
        + label
        + struct.pack("<I", 0)
        + b"\x00" * 8
    )
    return header


def test_parsed_plugin_sorts_top_level_groups_canonically() -> None:
    subrecords = (
        b"HEDR"
        + struct.pack("<H", 12)
        + struct.pack("<fII", 1.71, 0, 0x800)
        + b"MAST"
        + struct.pack("<H", 11)
        + b"Skyrim.esm\x00"
        + b"DATA"
        + struct.pack("<H", 8)
        + b"\x00" * 8
    )
    header = struct.pack("<4sIIIHHHH", b"TES4", len(subrecords), 0, 0, 0, 0, 44, 0)
    body = b"".join(_group(label) for label in (b"QUST", b"WRLD", b"CELL", b"DOOR", b"CONT"))
    parsed = editing.parse_plugin_bytes(
        header + subrecords + body, name="GroupOrder.esp"
    )
    reparsed = editing.parse_plugin_bytes(parsed.to_bytes(), name="GroupOrder.esp")
    labels = [
        child.label
        for child in reparsed.children
        if isinstance(child, RawGroup)
    ]
    assert labels == [b"CONT", b"DOOR", b"CELL", b"WRLD", b"QUST"]
