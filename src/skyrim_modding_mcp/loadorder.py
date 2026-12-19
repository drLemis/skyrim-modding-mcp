"""Active plugin load-order resolution without opening plugin files."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .config import (
    CANONICAL_MASTERS,
    PLUGIN_SUFFIXES,
    auto_plugin_lists,
)


@dataclass(frozen=True)
class OrderEntry:
    name: str  # lowercase base name, used as the key
    display: str  # file name with its on-disk case
    path: Path


def _read_names(path: Path) -> list[str]:
    names: list[str] = []
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return names
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        names.append(line)
    return names


def _parse_plugins_txt(path: Path) -> tuple[list[str], list[str]]:
    enabled: list[str] = []
    disabled: list[str] = []
    for line in _read_names(path):
        if line.startswith("*"):
            name = line[1:].strip()
            if name:
                enabled.append(name)
        else:
            disabled.append(line)
    return enabled, disabled


def _plugin_files(data_dir: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    try:
        children = sorted(data_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return files
    for child in children:
        try:
            if child.is_file() and child.suffix.lower() in PLUGIN_SUFFIXES:
                files[child.name.lower()] = child
        except OSError:
            continue
    return files


def _canonical_esm_order(names: list[str]) -> list[str]:
    canonical_rank = {name.lower(): index for index, name in enumerate(CANONICAL_MASTERS)}
    ordered = sorted(names, key=lambda name: name.lower())
    return sorted(ordered, key=lambda name: canonical_rank.get(name.lower(), len(CANONICAL_MASTERS)))


def build_load_order(
    data_dir: Path,
    plugins_txt: Path | None,
    loadorder_txt: Path | None,
) -> tuple[list[OrderEntry], dict]:
    """Build the active plugin order from plugins.txt / loadorder.txt.

    Rules:
    - With loadorder.txt present, its sequence is the base order. Enabled
      entries from plugins.txt that are missing from it are appended.
    - Without loadorder.txt, plugins.txt enabled entries follow every .esm in
      Data (official masters first). The base masters load implicitly in game.
    - With neither file, scan Data: .esm first, then the remaining plugins in
      name order.
    """
    files = _plugin_files(data_dir)
    enabled: list[str] = []
    disabled: list[str] = []
    plugins_path = plugins_txt if plugins_txt and plugins_txt.is_file() else None
    loadorder_path = loadorder_txt if loadorder_txt and loadorder_txt.is_file() else None
    if plugins_path is not None:
        enabled, disabled = _parse_plugins_txt(plugins_path)

    sequence: list[str] = []
    if loadorder_path is not None:
        source = "loadorder.txt"
        sequence = [name.lstrip("*").strip() for name in _read_names(loadorder_path)]
        sequence = [name for name in sequence if name]
        seen = {name.lower() for name in sequence}
        for name in enabled:
            if name.lower() not in seen:
                sequence.append(name)
                seen.add(name.lower())
    elif plugins_path is not None:
        source = "plugins.txt"
        esm_names = [path.name for key, path in files.items() if path.suffix.lower() == ".esm"]
        sequence = _canonical_esm_order(esm_names)
        seen = {name.lower() for name in sequence}
        for name in enabled:
            if name.lower() not in seen:
                sequence.append(name)
                seen.add(name.lower())
    else:
        source = "directory-scan"
        esm_names = [path.name for key, path in files.items() if path.suffix.lower() == ".esm"]
        other_names = [path.name for key, path in files.items() if path.suffix.lower() != ".esm"]
        sequence = _canonical_esm_order(esm_names) + sorted(other_names, key=str.lower)

    entries: list[OrderEntry] = []
    seen: set[str] = set()
    missing: list[str] = []
    for name in sequence:
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        file_path = files.get(key)
        if file_path is None:
            missing.append(name)
            continue
        entries.append(OrderEntry(name=key, display=file_path.name, path=file_path))

    info = {
        "source": source,
        "plugins_txt": str(plugins_path) if plugins_path else None,
        "loadorder_txt": str(loadorder_path) if loadorder_path else None,
        "missing": missing,
        "enabled_in_plugins_txt": len(enabled),
        "disabled_in_plugins_txt": len(disabled),
    }
    return entries, info


def autodetect_plugin_lists(data_dir: Path) -> tuple[Path | None, Path | None]:
    return auto_plugin_lists(data_dir)
