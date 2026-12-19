"""FormID parsing, archive entry path normalization, and small helpers."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

_HEX_RE = re.compile(r"^(?:0[xX])?([0-9a-fA-F]{1,8})$")


def parse_form_id(value: object) -> int | None:
    """Return a 32-bit integer for a hex FormID or int. Return None for text."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value & 0xFFFFFFFF
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.lower().startswith("formid:"):
        text = text.split(":", 1)[1].strip()
    match = _HEX_RE.match(text)
    if not match:
        return None
    return int(match.group(1), 16)


def hex32(value: int) -> str:
    return f"0x{value & 0xFFFFFFFF:08X}"


def hex24(value: int) -> str:
    return f"0x{value & 0xFFFFFF:06X}"


def plugin_key(name: str) -> str:
    """Normalize a plugin name to the lowercase base name used as a key."""
    text = str(name).strip().strip('"').replace("\\", "/")
    base = text.rsplit("/", 1)[-1]
    return base.lower()


def archive_key(name: str) -> str:
    return plugin_key(name)


def origin_of_raw(raw_form_id: int, masters: list[str], plugin: str) -> tuple[str, int]:
    """Map a plugin-local raw FormID to (origin plugin key, object id).

    The high byte selects an entry in the plugin's master list. Values at or
    beyond that list point at the plugin's own records.
    """
    high = (raw_form_id >> 24) & 0xFF
    if high < len(masters):
        origin = plugin_key(masters[high])
    else:
        origin = plugin_key(plugin)
    return origin, raw_form_id & 0xFFFFFF


def normalize_asset_path(value: str) -> str:
    """Normalize an asset path to a lowercase, forward-slash Data-relative path."""
    text = str(value).strip().strip('"').replace("\\", "/")
    text = re.sub(r"/{2,}", "/", text)
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    if text.lower().startswith("data/"):
        text = text[5:]
    return text.lower()


def safe_relative_parts(normalized: str) -> tuple[str, ...]:
    """Split a normalized asset path into safe relative parts. Raise on traversal."""
    if not normalized:
        raise ValueError("Asset path is empty.")
    pure = PurePosixPath(normalized)
    parts = tuple(part for part in pure.parts if part not in ("", "."))
    if not parts or pure.is_absolute():
        raise ValueError(f"Unsafe asset path: {normalized}")
    for part in parts:
        if part in ("..",) or ":" in part:
            raise ValueError(f"Unsafe asset path: {normalized}")
    return parts
