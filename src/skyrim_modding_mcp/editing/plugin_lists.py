"""Enable and disable installed plugins in plugins.txt and loadorder.txt."""

from __future__ import annotations

import difflib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .. import config
from ..suggestions import closest_matches
from . import store
from .errors import EditingError, PlanStateError, StaleFileError
from .paths import EDIT_LOCK, file_stamp, sha256_bytes, stamps_equal
from .plugins import PluginError, inspect_plugin

PLUGIN_LIST_KIND = "plugin-list"
PLUGIN_SUFFIXES = {".esm", ".esp", ".esl"}
_INVALID_FILENAME_CHARS = set('<>:"/|?*')

_MANAGER_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Vortex", re.compile(r"vortex", re.IGNORECASE)),
    ("Mod Organizer", re.compile(r"mod\s*organizer|modorganizer|\bmo2\b", re.IGNORECASE)),
    ("Nexus Mod Manager", re.compile(r"nexus\s*mod\s*manager|\bnmm\b", re.IGNORECASE)),
    ("Wabbajack", re.compile(r"wabbajack", re.IGNORECASE)),
    ("LOOT", re.compile(r"\bloot\b", re.IGNORECASE)),
    (
        "generated list header",
        re.compile(r"automatically generated|managed by|do not edit", re.IGNORECASE),
    ),
)


@dataclass
class _ListFile:
    path: Path
    text: str
    encoding: str
    bom: bytes
    newline: str
    trailing_newline: bool
    raw_bytes: bytes


def _error(message: str, code: str, **details: Any) -> PluginError:
    return PluginError(message, code=code, **details)


# ---------------------------------------------------------------------------
# Paths, names, and list file parsing
# ---------------------------------------------------------------------------


def _validate_plugin_name(value: Any, *, label: str = "Plugin name") -> str:
    if not isinstance(value, str):
        raise _error(f"{label} must be a string.", "invalid_filename")
    if not value.strip():
        raise _error(f"{label} is empty.", "invalid_filename")
    if value != value.strip():
        raise _error(
            f"{label} has leading or trailing whitespace: {value!r}",
            "invalid_filename",
        )
    if value in (".", "..") or value.endswith((".", " ")):
        raise _error(f"{label} is not a valid file name: {value!r}", "invalid_filename")
    if any(ord(ch) < 32 for ch in value):
        raise _error(
            f"{label} contains control characters: {value!r}",
            "invalid_filename",
        )
    if any(ch in _INVALID_FILENAME_CHARS or ch in "\\/" for ch in value):
        raise _error(
            f"{label} must be a plain file name without path separators: {value!r}",
            "invalid_filename",
        )
    if Path(value).suffix.lower() not in PLUGIN_SUFFIXES:
        raise _error(
            f"{label} must end with .esp, .esm, or .esl: {value!r}",
            "invalid_plugin_extension",
        )
    return value


def _resolve_context(
    *,
    cfg: Any = None,
    data_dir: str | Path | None = None,
    plugins_txt: str | Path | None = None,
    loadorder_txt: str | Path | None = None,
) -> tuple[Path, Path, Path | None]:
    if cfg is None:
        if data_dir is None and plugins_txt is None and loadorder_txt is None:
            loaded = config.Config.load_or_discover()
            base_data = loaded.data_dir
            cfg_plugins = loaded.plugins_txt
            cfg_loadorder = loaded.loadorder_txt
        else:
            loaded = (
                config.Config.load_or_discover()
                if data_dir is None
                else config.Config()
            )
            base_data = str(data_dir) if data_dir is not None else loaded.data_dir
            cfg_plugins = loaded.plugins_txt if plugins_txt is None else None
            cfg_loadorder = loaded.loadorder_txt if loadorder_txt is None else None
    else:
        base_data = (
            str(data_dir) if data_dir is not None else getattr(cfg, "data_dir", None)
        )
        cfg_plugins = getattr(cfg, "plugins_txt", None)
        cfg_loadorder = getattr(cfg, "loadorder_txt", None)
    if not base_data:
        raise _error(
            "No Data folder is configured. Call skyrim_configure first.",
            "not_configured",
        )
    data_path = Path(str(base_data)).expanduser()
    if not data_path.is_dir():
        raise _error(
            f"Configured Data folder does not exist: {data_path}",
            "data_dir_not_found",
            dataDir=str(data_path),
        )
    data_path = data_path.resolve()
    list_cfg = config.Config(
        data_dir=str(data_path),
        plugins_txt=(
            str(plugins_txt)
            if plugins_txt is not None
            else cfg_plugins
        ),
        loadorder_txt=(
            str(loadorder_txt)
            if loadorder_txt is not None
            else cfg_loadorder
        ),
    )
    plugins_path, loadorder_path = config.plugin_list_paths(list_cfg, data_path)
    if plugins_path is None:
        raise _error(
            "plugins.txt was not found. Configure plugins_txt or create the list file "
            "before enabling or disabling plugins.",
            "plugins_txt_not_found",
            dataDir=str(data_path),
            pluginsTxt=list_cfg.plugins_txt,
        )
    plugins_path = plugins_path.resolve()
    if loadorder_path is not None:
        loadorder_path = loadorder_path.resolve()
    return data_path, plugins_path, loadorder_path


def _plugin_files(data_dir: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    try:
        children = sorted(data_dir.iterdir(), key=lambda item: item.name.lower())
    except OSError:
        return files
    for child in children:
        try:
            if child.is_file() and child.suffix.lower() in PLUGIN_SUFFIXES:
                files[child.name.lower()] = child
        except OSError:
            continue
    return files


def _canonical_plugin(
    data_dir: Path, plugin: str
) -> tuple[str, Path, list[str]]:
    name = _validate_plugin_name(plugin)
    files = _plugin_files(data_dir)
    path = files.get(name.lower())
    if path is None:
        suggestions = closest_matches(name, [item.name for item in files.values()])
        raise _error(
            f"Plugin not found in Data folder: {name}",
            "plugin_not_found",
            plugin=name,
            dataDir=str(data_dir),
            suggestions=suggestions,
        )
    return path.name, path, [item.name for item in files.values()]


def _read_list_file(path: Path) -> _ListFile:
    raw = path.read_bytes()
    bom = b""
    encoding = "utf-8"
    body = raw
    if raw.startswith(b"\xef\xbb\xbf"):
        bom = b"\xef\xbb\xbf"
        body = raw[3:]
    elif raw.startswith(b"\xff\xfe"):
        bom = b"\xff\xfe"
        encoding = "utf-16-le"
        body = raw[2:]
    elif raw.startswith(b"\xfe\xff"):
        bom = b"\xfe\xff"
        encoding = "utf-16-be"
        body = raw[2:]
    try:
        text = body.decode(encoding)
    except UnicodeDecodeError as exc:
        if bom:
            raise _error(
                f"Could not decode {path.name}: {exc}",
                "invalid_list_encoding",
                path=str(path),
                encoding=encoding,
            ) from exc
        try:
            text = body.decode("utf-8")
            encoding = "utf-8"
        except UnicodeDecodeError:
            text = body.decode("cp1252")
            encoding = "cp1252"
    if "\r\n" in text:
        newline = "\r\n"
    elif "\r" in text:
        newline = "\r"
    else:
        newline = "\n"
    trailing = text.endswith(("\n", "\r")) if text else True
    return _ListFile(
        path=path,
        text=text,
        encoding=encoding,
        bom=bom,
        newline=newline,
        trailing_newline=trailing,
        raw_bytes=raw,
    )


def _render_text(lines: list[str], newline: str, trailing_newline: bool) -> str:
    if not lines:
        return ""
    rendered = newline.join(lines)
    if trailing_newline:
        rendered += newline
    return rendered


def _encode_text(text: str, encoding: str, bom: bytes) -> bytes:
    return bom + text.encode(encoding)


def _parse_plugins_lines(lines: list[str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("*"):
            name = stripped[1:].strip()
            if not name:
                continue
            entries.append({"index": index, "name": name, "enabled": True})
        else:
            entries.append({"index": index, "name": stripped, "enabled": False})
    return entries


def _parse_loadorder_lines(lines: list[str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name = stripped.lstrip("*").strip()
        if not name:
            continue
        entries.append({"index": index, "name": name})
    return entries


def _detect_manager(list_file: _ListFile) -> list[str]:
    markers: list[str] = []
    for line in list_file.text.splitlines()[:40]:
        if not line.strip().startswith("#"):
            continue
        for label, pattern in _MANAGER_MARKERS:
            if label not in markers and pattern.search(line):
                markers.append(label)
    return markers


def _entry_matches(name: str, target: str) -> bool:
    return name.lower() == target.lower()


def _resolve_anchor(
    anchor: str, candidates: list[str]
) -> str | None:
    if _entry_matches(anchor, ""):
        return None
    for candidate in candidates:
        if candidate.lower() == anchor.lower():
            return candidate
    if Path(anchor).suffix == "":
        for candidate in candidates:
            if Path(candidate).stem.lower() == anchor.lower():
                return candidate
    return None


def _canonical_esm_order(names: list[str]) -> list[str]:
    rank = {name.lower(): index for index, name in enumerate(config.CANONICAL_MASTERS)}
    ordered = sorted(names, key=lambda name: name.lower())
    return sorted(
        ordered, key=lambda name: rank.get(name.lower(), len(config.CANONICAL_MASTERS))
    )


def _sequence_from_draft(
    plugins_text: str,
    loadorder_text: str | None,
    esm_names: list[str],
) -> list[str]:
    plugins_lines = plugins_text.splitlines()
    enabled = [
        entry["name"]
        for entry in _parse_plugins_lines(plugins_lines)
        if entry["enabled"]
    ]
    seen: set[str] = set()
    sequence: list[str] = []
    if loadorder_text is not None:
        for entry in _parse_loadorder_lines(loadorder_text.splitlines()):
            key = entry["name"].lower()
            if key not in seen:
                sequence.append(entry["name"])
                seen.add(key)
    else:
        for name in _canonical_esm_order(esm_names):
            key = name.lower()
            if key not in seen:
                sequence.append(name)
                seen.add(key)
    for name in enabled:
        key = name.lower()
        if key not in seen:
            sequence.append(name)
            seen.add(key)
    return sequence


def _validate_master_order(
    *,
    plugin: str,
    masters: list[str],
    plugins_text: str,
    loadorder_text: str | None,
    esm_names: list[str],
) -> dict[str, Any]:
    sequence = _sequence_from_draft(plugins_text, loadorder_text, esm_names)
    positions = {name.lower(): index for index, name in enumerate(sequence)}
    target_key = plugin.lower()
    if target_key not in positions:
        raise _error(
            f"Could not place {plugin} in the active plugin sequence.",
            "master_order_unsatisfiable",
            plugin=plugin,
            masters=masters,
            sequence=sequence,
        )
    target_position = positions[target_key]
    missing = [m for m in masters if m.lower() not in positions]
    after: list[dict[str, Any]] = []
    for master in masters:
        master_key = master.lower()
        if master_key not in positions:
            continue
        if positions[master_key] >= target_position:
            after.append(
                {
                    "master": master,
                    "masterPosition": positions[master_key],
                    "pluginPosition": target_position,
                }
            )
    if missing or after:
        parts = []
        if missing:
            parts.append("missing from the active order: " + ", ".join(missing))
        if after:
            parts.append(
                "placed after the plugin: "
                + ", ".join(str(item["master"]) for item in after)
            )
        raise _error(
            f"Cannot enable {plugin} with its required masters before it ("
            + "; ".join(parts)
            + ").",
            "master_order_unsatisfiable",
            plugin=plugin,
            masters=masters,
            missingMasters=missing,
            mastersAfterPlugin=after,
            sequence=sequence,
        )
    return {
        "ok": True,
        "sequence": sequence,
        "pluginPosition": target_position,
        "masterPositions": {
            master: positions.get(master.lower()) for master in masters
        },
    }


# ---------------------------------------------------------------------------
# Draft builders
# ---------------------------------------------------------------------------


def _remap_remaining(
    lines: list[str], removed_indices: set[int]
) -> tuple[list[str], dict[int, int]]:
    remaining: list[str] = []
    remap: dict[int, int] = {}
    for index, line in enumerate(lines):
        if index in removed_indices:
            continue
        remap[index] = len(remaining)
        remaining.append(line)
    return remaining, remap


def _build_enable_plugins_text(
    *,
    plugin: str,
    plugin_file: _ListFile,
    masters: list[str],
    data_files: dict[str, Path],
    loadorder_present: bool,
    anchor: str | None,
    placement: str | None,
    warnings: list[str],
) -> tuple[str, dict[str, Any]]:
    lines = list(plugin_file.text.splitlines())
    entries = _parse_plugins_lines(lines)
    key = plugin.lower()
    target_entries = [entry for entry in entries if _entry_matches(entry["name"], key)]
    target_indices = {entry["index"] for entry in target_entries}
    remaining, remap = _remap_remaining(lines, target_indices)
    other_entries = [entry for entry in entries if entry["index"] not in target_indices]

    target_line = f"*{plugin}"
    info: dict[str, Any] = {
        "adjustedForMasters": False,
        "anchorInPluginsTxt": None,
        "pluginsTxtPlacement": "append",
        "repositionedForOrdering": False,
    }

    anchor_entry: dict[str, Any] | None = None
    if anchor is not None:
        matching = [
            entry for entry in other_entries if _entry_matches(entry["name"], anchor)
        ]
        if matching:
            enabled_matches = [entry for entry in matching if entry["enabled"]]
            anchor_entry = (enabled_matches or matching)[0]
            info["anchorInPluginsTxt"] = anchor_entry["name"]

    anchor_is_implicit_esm = False
    if anchor is not None and anchor_entry is None and not loadorder_present:
        # The anchor may be an .esm loaded implicitly from Data.
        anchor_is_implicit_esm = any(
            name.lower() == anchor.lower() and Path(name).suffix.lower() == ".esm"
            for name in data_files
        )

    desired_position: int | None = None
    if anchor is not None and anchor_entry is not None:
        anchor_pos = remap[anchor_entry["index"]]
        if placement == "after":
            desired_position = anchor_pos + 1
            info["pluginsTxtPlacement"] = "after"
        else:
            desired_position = anchor_pos
            info["pluginsTxtPlacement"] = "before"
        info["repositionedForOrdering"] = True
    elif anchor_is_implicit_esm:
        if placement == "before":
            raise _error(
                f"Cannot place {plugin} before {anchor} in plugins.txt without "
                "loadorder.txt: .esm files load before other plugins.",
                "order_unsatisfiable",
                plugin=plugin,
                anchor=anchor,
                placement="before",
                reason="esm_loads_first",
            )
        first_enabled = next(
            (entry for entry in other_entries if entry["enabled"]), None
        )
        if first_enabled is not None:
            desired_position = remap[first_enabled["index"]]
            info["pluginsTxtPlacement"] = "after_esm"
        else:
            desired_position = len(remaining)
            info["pluginsTxtPlacement"] = "end"
        info["repositionedForOrdering"] = True
    elif target_entries:
        first_target = min(target_entries, key=lambda entry: entry["index"])
        # first_target is the earliest removed line, so every line before it is
        # still present in remaining.
        desired_position = first_target["index"]
        info["pluginsTxtPlacement"] = "in_place"
    else:
        desired_position = len(remaining)
        info["pluginsTxtPlacement"] = "end"

    assert desired_position is not None
    if not loadorder_present:
        # Without loadorder.txt, required non-.esm masters must be enabled and
        # must appear before the plugin in plugins.txt.
        master_positions: list[int] = []
        for master in masters:
            if Path(master).suffix.lower() == ".esm":
                continue
            master_entries = [
                entry
                for entry in other_entries
                if _entry_matches(entry["name"], master)
            ]
            enabled_master = next(
                (entry for entry in master_entries if entry["enabled"]), None
            )
            if enabled_master is None:
                raise _error(
                    f"Required master {master} for {plugin} is not enabled in "
                    "plugins.txt, and loadorder.txt is missing.",
                    "master_not_enabled",
                    plugin=plugin,
                    master=master,
                    masters=masters,
                )
            master_positions.append(remap[enabled_master["index"]])
        if master_positions:
            required_position = max(master_positions) + 1
            if desired_position < required_position:
                desired_position = required_position
                info["adjustedForMasters"] = True
                info["pluginsTxtPlacement"] = "after_master"
    else:
        enabled_names = {
            entry["name"].lower() for entry in other_entries if entry["enabled"]
        }
        for master in masters:
            if Path(master).suffix.lower() == ".esm":
                continue
            if master.lower() not in enabled_names:
                warnings.append(
                    f"Required master {master} is not enabled in plugins.txt; the game "
                    "may not load the plugin until the master is enabled."
                )

    new_lines = (
        remaining[:desired_position] + [target_line] + remaining[desired_position:]
    )
    new_text = _render_text(
        new_lines, plugin_file.newline, plugin_file.trailing_newline
    )
    return new_text, info


def _build_enable_loadorder_text(
    *,
    plugin: str,
    loadorder_file: _ListFile,
    masters: list[str],
    anchor: str | None,
    placement: str | None,
) -> tuple[str, dict[str, Any]]:
    lines = list(loadorder_file.text.splitlines())
    entries = _parse_loadorder_lines(lines)
    key = plugin.lower()
    target_entries = [entry for entry in entries if _entry_matches(entry["name"], key)]
    target_indices = {entry["index"] for entry in target_entries}
    remaining, remap = _remap_remaining(lines, target_indices)
    other_entries = [entry for entry in entries if entry["index"] not in target_indices]

    info: dict[str, Any] = {
        "adjustedForMasters": False,
        "mastersAddedToLoadOrder": [],
        "loadOrderPlacement": "end",
    }

    if anchor is not None:
        anchor_matches = [
            entry for entry in other_entries if _entry_matches(entry["name"], anchor)
        ]
        if not anchor_matches:
            candidates = [entry["name"] for entry in other_entries]
            raise _error(
                f"Ordering anchor plugin not found in loadorder.txt: {anchor}",
                "anchor_not_found",
                plugin=plugin,
                anchor=anchor,
                placement=placement,
                suggestions=closest_matches(anchor, candidates),
            )
        anchor_entry = anchor_matches[0]
        anchor_pos = remap[anchor_entry["index"]]
        if placement == "after":
            desired_position = anchor_pos + 1
            info["loadOrderPlacement"] = "after"
        else:
            desired_position = anchor_pos
            info["loadOrderPlacement"] = "before"
        info["anchor"] = anchor_entry["name"]
    elif target_entries:
        first_target = min(target_entries, key=lambda entry: entry["index"])
        desired_position = first_target["index"]
        info["loadOrderPlacement"] = "in_place"
    else:
        desired_position = len(remaining)
        info["loadOrderPlacement"] = "end"

    for master in masters:
        master_entries = [
            entry for entry in other_entries if _entry_matches(entry["name"], master)
        ]
        if master_entries:
            master_pos = remap[master_entries[0]["index"]]
            if desired_position <= master_pos:
                desired_position = master_pos + 1
                info["adjustedForMasters"] = True
                if info["loadOrderPlacement"] not in ("in_place",):
                    info["loadOrderPlacement"] = (
                        info["loadOrderPlacement"] + "_after_master"
                    )
        else:
            if master not in info["mastersAddedToLoadOrder"]:
                info["mastersAddedToLoadOrder"].append(master)

    inserted = list(info["mastersAddedToLoadOrder"]) + [plugin]
    new_lines = remaining[:desired_position] + inserted + remaining[desired_position:]
    new_text = _render_text(
        new_lines, loadorder_file.newline, loadorder_file.trailing_newline
    )
    return new_text, info


def _build_disable_plugins_text(
    plugin: str, plugin_file: _ListFile
) -> str:
    lines = list(plugin_file.text.splitlines())
    entries = _parse_plugins_lines(lines)
    key = plugin.lower()
    target_entries = [entry for entry in entries if _entry_matches(entry["name"], key)]
    if not target_entries:
        return plugin_file.text
    first_index = min(entry["index"] for entry in target_entries)
    target_indices = {entry["index"] for entry in target_entries}
    new_lines: list[str] = []
    for index, line in enumerate(lines):
        if index == first_index:
            new_lines.append(plugin)
        elif index in target_indices:
            continue
        else:
            new_lines.append(line)
    return _render_text(new_lines, plugin_file.newline, plugin_file.trailing_newline)


def _build_disable_loadorder_text(plugin: str, loadorder_file: _ListFile) -> str:
    lines = list(loadorder_file.text.splitlines())
    entries = _parse_loadorder_lines(lines)
    target_indices = {
        entry["index"]
        for entry in entries
        if _entry_matches(entry["name"], plugin)
    }
    if not target_indices:
        return loadorder_file.text
    new_lines = [
        line for index, line in enumerate(lines) if index not in target_indices
    ]
    return _render_text(
        new_lines, loadorder_file.newline, loadorder_file.trailing_newline
    )


def _file_result(
    *,
    role: str,
    list_file: _ListFile,
    new_text: str,
    note: str | None = None,
) -> dict[str, Any]:
    after_bytes = _encode_text(new_text, list_file.encoding, list_file.bom)
    changed = after_bytes != list_file.raw_bytes
    before_lines = list_file.text.splitlines()
    after_lines = new_text.splitlines()
    diff_text = ""
    if changed:
        diff_text = "\n".join(
            difflib.unified_diff(
                before_lines,
                after_lines,
                fromfile=f"{role} (before)",
                tofile=f"{role} (after)",
                lineterm="",
            )
        )
    result: dict[str, Any] = {
        "role": role,
        "path": str(list_file.path),
        "exists": True,
        "changed": changed,
        "encoding": list_file.encoding,
        "bom": bool(list_file.bom),
        "newline": list_file.newline,
        "lineEnding": (
            "CRLF" if list_file.newline == "\r\n" else "CR" if list_file.newline == "\r" else "LF"
        ),
        "beforeSha256": sha256_bytes(list_file.raw_bytes),
        "afterSha256": sha256_bytes(after_bytes),
        "beforeSize": len(list_file.raw_bytes),
        "afterSize": len(after_bytes),
        "lineCountBefore": len(before_lines),
        "lineCountAfter": len(after_lines),
        "backupExpected": changed,
        "draftPath": None,
        "expectedStamp": file_stamp(list_file.path),
        "before": list_file.text,
        "after": new_text,
        "diff": diff_text,
    }
    if note:
        result["note"] = note
    return result


def _manager_results(
    list_files: dict[str, _ListFile],
) -> tuple[list[dict[str, Any]], list[str]]:
    manager_files: list[dict[str, Any]] = []
    warnings: list[str] = []
    for role, list_file in list_files.items():
        markers = _detect_manager(list_file)
        if not markers:
            continue
        manager_files.append(
            {
                "role": role,
                "path": str(list_file.path),
                "markers": markers,
            }
        )
        warnings.append(
            f"{role} looks manager-generated ({', '.join(markers)}): "
            f"{list_file.path}. Applying changes requires allow_managed=True and "
            "creates backups first."
        )
    return manager_files, warnings


def _validation_payload(
    *,
    warnings: list[str],
    notes: list[str],
    master_check: dict[str, Any] | None,
) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    for warning in warnings:
        findings.append(
            {
                "severity": "warning",
                "kind": "managed_list_file",
                "message": warning,
            }
        )
    for note in notes:
        findings.append(
            {
                "severity": "info",
                "kind": "list_note",
                "message": note,
            }
        )
    return {
        "ok": True,
        "findings": findings,
        "summary": {
            "total": len(findings),
            "errors": 0,
            "warnings": len(warnings),
            "info": len(notes),
        },
        "masters": master_check,
    }


# ---------------------------------------------------------------------------
# Plan creation and application
# ---------------------------------------------------------------------------


def _write_temp_file(target: Path, data: bytes) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise
    return temp_path


def _unlink_quiet(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass


def _check_expected_hash(
    *,
    role: str,
    path: Path | None,
    expected_sha256: str | None,
) -> None:
    if expected_sha256 is None:
        return
    expected = str(expected_sha256).strip().lower()
    current = file_stamp(path) if path is not None and path.is_file() else None
    if current is None or current.get("sha256") != expected:
        raise StaleFileError(
            f"{role} changed before planning the list update.",
            role=role,
            targetPath=str(path) if path is not None else None,
            expectedSha256=expected,
            currentStamp=current,
        )


def _save_plan_record(plan: dict[str, Any], *, home: str | Path | None) -> dict[str, Any]:
    return store.save_plan(plan, home=home)


def _apply_plan_record(
    plan: dict[str, Any],
    *,
    allow_managed: bool,
    force: bool,
    home: str | Path | None,
    refresh_callback: Callable[[], dict[str, Any]] | None,
) -> dict[str, Any]:
    with EDIT_LOCK:
        plan_id = str(plan["planId"])
        status = plan.get("status")
        if status != "pending":
            raise PlanStateError(
                f"Plan {plan_id} is {status}, not pending.",
                planId=plan_id,
                status=status,
            )
        if plan.get("requiresConfirmation") and not allow_managed:
            raise _error(
                "Refusing to modify a manager-generated plugin list without "
                "allow_managed=True.",
                "managed_list_file",
                planId=plan_id,
                warnings=list(plan.get("warnings") or []),
                managerFiles=list(plan.get("managerFiles") or []),
                requiresConfirmation=True,
                allowManagedFlag="allow_managed",
            )
        changed_files = [
            item for item in plan.get("files", []) if item.get("changed")
        ]
        if not force:
            stale_files: list[dict[str, Any]] = []
            for item in changed_files:
                target = Path(item["path"])
                current = file_stamp(target)
                if not stamps_equal(item.get("expectedStamp"), current):
                    stale_files.append(
                        {
                            "role": item["role"],
                            "path": str(target),
                            "expectedStamp": item.get("expectedStamp"),
                            "currentStamp": current,
                        }
                    )
            if stale_files:
                roles = ", ".join(str(item["role"]) for item in stale_files)
                raise StaleFileError(
                    f"Plugin list file changed since plan {plan_id} was created: {roles}",
                    planId=plan_id,
                    staleFiles=stale_files,
                    affectedFiles=[str(item["path"]) for item in stale_files],
                )

        staged: list[tuple[Path, Path]] = []
        backups: list[dict[str, Any]] = []
        backup_by_path: dict[Path, Path] = {}
        replaced: list[Path] = []
        try:
            for item in changed_files:
                target = Path(item["path"])
                draft_path = Path(item["draftPath"])
                if not draft_path.is_file():
                    raise EditingError(
                        f"Pending plan draft is missing for {target}.",
                        planId=plan_id,
                        draftPath=str(draft_path),
                    )
                data = draft_path.read_bytes()
                if sha256_bytes(data) != item.get("afterSha256"):
                    raise EditingError(
                        f"Pending plan draft for {target} was modified.",
                        planId=plan_id,
                        draftPath=str(draft_path),
                    )
                with EDIT_LOCK:
                    staged.append((_write_temp_file(target, data), target))
            if not force:
                stale_files = []
                for item in changed_files:
                    target = Path(item["path"])
                    current = file_stamp(target)
                    if not stamps_equal(item.get("expectedStamp"), current):
                        stale_files.append(
                            {
                                "role": item["role"],
                                "path": str(target),
                                "expectedStamp": item.get("expectedStamp"),
                                "currentStamp": current,
                            }
                        )
                if stale_files:
                    raise StaleFileError(
                        f"Plugin list file changed while applying plan {plan_id}.",
                        planId=plan_id,
                        staleFiles=stale_files,
                        affectedFiles=[str(item["path"]) for item in stale_files],
                    )
            for item in changed_files:
                target = Path(item["path"])
                saved = store.create_backup(
                    target, home=home, plan_id=plan_id, kind=PLUGIN_LIST_KIND
                )
                if saved is not None:
                    backups.append(saved)
                    backup_by_path[target] = Path(saved["backupPath"])
            for temp_path, target in staged:
                os.replace(temp_path, target)
                replaced.append(target)
        except BaseException:
            for target in reversed(replaced):
                backup_path = backup_by_path.get(target)
                try:
                    if backup_path is not None and backup_path.is_file():
                        restore_temp = _write_temp_file(
                            target, backup_path.read_bytes()
                        )
                        try:
                            os.replace(restore_temp, target)
                        finally:
                            _unlink_quiet(restore_temp)
                    elif target.exists():
                        target.unlink()
                except OSError:
                    pass
            for temp_path, _ in staged:
                _unlink_quiet(temp_path)
            raise

        applied_stamps: dict[str, dict[str, Any] | None] = {}
        updated_backups: list[dict[str, Any]] = []
        for item in changed_files:
            target = Path(item["path"])
            stamp = file_stamp(target)
            applied_stamps[item["role"]] = stamp
            item["appliedStamp"] = stamp
        for saved in backups:
            stamp = file_stamp(Path(saved["targetPath"]))
            updated = store.save_backup_meta(
                {**saved, "appliedStamp": stamp}, home=home
            )
            updated_backups.append(updated)
        backups = updated_backups

        action = str(plan.get("action") or "change")
        plugin = str(plan.get("plugin") or "")
        event = "plugin_enabled" if action == "enable" else "plugin_disabled"
        store.record_history_event(
            event,
            home=home,
            planId=plan_id,
            plugin=plugin,
            action=action,
            files=[str(item["path"]) for item in changed_files],
            backupIds=[str(item["backupId"]) for item in backups],
        )

        now = store.utc_now()
        plan["status"] = "applied"
        plan["appliedAt"] = now
        plan["updatedAt"] = now
        plan["backups"] = backups
        plan["backupIds"] = [str(item["backupId"]) for item in backups]
        plan["backupId"] = plan["backupIds"][0] if plan["backupIds"] else None
        plan["appliedStamps"] = applied_stamps
        plan["files"] = plan.get("files", [])
        plan.pop("lastError", None)
        saved_plan = _save_plan_record(plan, home=home)

        index_refresh: dict[str, Any] | None = None
        if refresh_callback is not None:
            try:
                index_refresh = refresh_callback()
            except Exception as exc:
                index_refresh = {
                    "refreshed": False,
                    "running": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }

        preview_result = dict(saved_plan.get("previewResult") or {})
        preview_result.update(
            {
                "ok": True,
                "planId": plan_id,
                "status": "applied",
                "applied": True,
                "appliedAt": now,
                "backups": backups,
                "backupIds": list(plan["backupIds"]),
                "backupId": plan["backupId"],
                "appliedStamps": applied_stamps,
                "indexRefresh": index_refresh,
            }
        )
        saved_plan["previewResult"] = preview_result
        # Persist the applied result without clobbering status fields.
        store.save_plan(saved_plan, home=home)
        return preview_result


def _finish_preview(
    *,
    action: str,
    plugin: str,
    data_path: Path,
    plugin_path: Path,
    plugin_file: _ListFile,
    loadorder_file: _ListFile | None,
    loadorder_path: Path | None,
    plugins_text: str,
    loadorder_text: str | None,
    ordering: dict[str, Any],
    masters: list[str],
    master_check: dict[str, Any] | None,
    notes: list[str],
    apply: bool,
    allow_managed: bool,
    home: str | Path | None,
    refresh_callback: Callable[[], dict[str, Any]] | None,
) -> dict[str, Any]:
    list_files: dict[str, _ListFile] = {"plugins.txt": plugin_file}
    if loadorder_file is not None:
        list_files["loadorder.txt"] = loadorder_file
    manager_files, warnings = _manager_results(list_files)
    all_warnings = list(warnings)
    all_notes = list(notes)
    plugins_entry = _file_result(
        role="plugins.txt", list_file=plugin_file, new_text=plugins_text
    )
    files = [plugins_entry]
    if loadorder_file is not None:
        files.append(
            _file_result(
                role="loadorder.txt",
                list_file=loadorder_file,
                new_text=loadorder_text if loadorder_text is not None else loadorder_file.text,
            )
        )
    changed_files = [item for item in files if item["changed"]]
    changed_paths = {item["path"].lower() for item in changed_files}
    requires_confirmation = any(
        str(manager["path"]).lower() in changed_paths for manager in manager_files
    )

    result: dict[str, Any] = {
        "action": action,
        "plugin": plugin,
        "pluginPath": str(plugin_path),
        "dataDir": str(data_path),
        "pluginsTxt": str(plugin_file.path),
        "loadorderTxt": str(loadorder_path) if loadorder_path is not None else None,
        "loadorderMissing": loadorder_path is None,
        "changed": bool(changed_files),
        "affectedFiles": [str(item["path"]) for item in changed_files],
        "affectedRoles": [item["role"] for item in changed_files],
        "backupExpected": bool(changed_files),
        "backupsExpected": [str(item["path"]) for item in changed_files],
        "files": files,
        "masters": masters,
        "ordering": ordering,
        "managed": bool(manager_files),
        "managerFiles": manager_files,
        "requiresConfirmation": requires_confirmation,
        "allowManagedFlag": "allow_managed",
        "warnings": all_warnings,
        "notes": all_notes,
        "validation": _validation_payload(
            warnings=all_warnings, notes=all_notes, master_check=master_check
        ),
    }
    validation = result["validation"]
    if loadorder_file is None:
        validation["findings"].append(
            {
                "severity": "info",
                "kind": "loadorder_missing",
                "message": notes[-1] if notes else "loadorder.txt was not found.",
            }
        )
        validation["summary"]["total"] += 1
        validation["summary"]["info"] += 1

    if not changed_files:
        result.update(
            {
                "ok": True,
                "planId": None,
                "status": "unchanged",
                "applied": False,
                "backups": [],
                "backupIds": [],
                "backupId": None,
                "message": (
                    f"{plugin} is already enabled."
                    if action == "enable"
                    else f"{plugin} is already disabled."
                ),
            }
        )
        return result

    if apply and requires_confirmation and not allow_managed:
        raise _error(
            "Refusing to modify a manager-generated plugin list without "
            "allow_managed=True.",
            "managed_list_file",
            plugin=plugin,
            warnings=all_warnings,
            managerFiles=manager_files,
            requiresConfirmation=True,
            allowManagedFlag="allow_managed",
        )

    plan_id = store.new_id("plan")
    folder = store.plan_dir(plan_id, home=home)
    folder.mkdir(parents=True, exist_ok=True)
    role_bom = {
        "plugins.txt": plugin_file.bom,
        "loadorder.txt": loadorder_file.bom if loadorder_file is not None else b"",
    }
    for item in files:
        if not item["changed"]:
            continue
        draft_path = folder / f"{item['role']}.draft"
        after_bytes = _encode_text(
            item["after"],
            item["encoding"],
            role_bom.get(item["role"], b""),
        )
        store._atomic_write(draft_path, after_bytes)
        item["draftPath"] = str(draft_path)
    now = store.utc_now()
    preview_result = {
        key: value
        for key, value in result.items()
        if key != "ok"
    }
    preview_result.update(
        {
            "planId": plan_id,
            "status": "pending",
            "applied": False,
            "backups": [],
            "backupIds": [],
            "backupId": None,
        }
    )
    plan: dict[str, Any] = {
        "planId": plan_id,
        "kind": PLUGIN_LIST_KIND,
        "action": action,
        "plugin": plugin,
        "status": "pending",
        "targetPath": str(plugin_file.path),
        "expectedStamp": plugins_entry["expectedStamp"],
        "expectedHash": (
            plugins_entry["expectedStamp"]["sha256"]
            if plugins_entry["expectedStamp"]
            else None
        ),
        "draftPath": plugins_entry["draftPath"],
        "createdAt": now,
        "updatedAt": now,
        "appliedAt": None,
        "discardedAt": None,
        "backupId": None,
        "dataDir": str(data_path),
        "ordering": ordering,
        "masters": masters,
        "managed": result["managed"],
        "requiresConfirmation": requires_confirmation,
        "managerFiles": manager_files,
        "warnings": all_warnings,
        "notes": all_notes,
        "files": [
            {
                "role": item["role"],
                "path": item["path"],
                "changed": item["changed"],
                "expectedStamp": item.get("expectedStamp"),
                "afterSha256": item["afterSha256"],
                "draftPath": item.get("draftPath"),
                "encoding": item["encoding"],
                "bom": item["bom"],
                "newline": item["newline"],
                "backupExpected": item["backupExpected"],
            }
            for item in files
        ],
        "previewResult": preview_result,
    }
    saved = _save_plan_record(plan, home=home)
    if apply:
        return _apply_plan_record(
            saved,
            allow_managed=allow_managed,
            force=False,
            home=home,
            refresh_callback=refresh_callback,
        )
    return {"ok": True, **saved["previewResult"]}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def enable_plugin(
    plugin: str,
    *,
    after: str | None = None,
    before: str | None = None,
    apply: bool = False,
    allow_managed: bool = False,
    expected_plugins_sha256: str | None = None,
    expected_loadorder_sha256: str | None = None,
    cfg: Any = None,
    data_dir: str | Path | None = None,
    plugins_txt: str | Path | None = None,
    loadorder_txt: str | Path | None = None,
    home: str | Path | None = None,
    refresh_callback: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Preview or apply enabling an installed plugin in the plugin lists.

    The plugin must exist in Data (case-insensitive). It is starred in
    plugins.txt and placed at the end of loadorder.txt by default, or after or
    before the named anchor plugin. Required masters must exist in Data and end
    up before the plugin. Preview writes nothing; apply=True applies at once.
    Manager-generated files require allow_managed=True.
    """
    if not isinstance(apply, bool):
        raise _error("apply must be true or false.", "invalid_apply")
    if not isinstance(allow_managed, bool):
        raise _error("allow_managed must be true or false.", "invalid_allow_managed")
    if after is not None and before is not None:
        raise _error(
            "Pass only one of after or before, not both.",
            "invalid_order_arguments",
        )
    placement: str | None = None
    raw_anchor: str | None = None
    if after is not None:
        placement, raw_anchor = "after", after
    elif before is not None:
        placement, raw_anchor = "before", before
    if raw_anchor is not None:
        if not isinstance(raw_anchor, str) or not raw_anchor.strip():
            raise _error(
                f"{placement} must be a nonempty plugin name.",
                "invalid_order_arguments",
            )
        raw_anchor = raw_anchor.strip()
        if any(ch in raw_anchor for ch in "/\\") or any(ord(ch) < 32 for ch in raw_anchor):
            raise _error(
                f"Ordering anchor must be a plain plugin name: {raw_anchor!r}",
                "invalid_order_arguments",
            )
    data_path, plugins_path, loadorder_path = _resolve_context(
        cfg=cfg,
        data_dir=data_dir,
        plugins_txt=plugins_txt,
        loadorder_txt=loadorder_txt,
    )
    canonical, plugin_path, _data_names = _canonical_plugin(data_path, plugin)
    if raw_anchor is not None and raw_anchor.lower() == canonical.lower():
        raise _error(
            "The ordering anchor must be a different plugin.",
            "invalid_order_arguments",
            plugin=canonical,
            anchor=raw_anchor,
        )
    _check_expected_hash(
        role="plugins.txt", path=plugins_path, expected_sha256=expected_plugins_sha256
    )
    _check_expected_hash(
        role="loadorder.txt", path=loadorder_path, expected_sha256=expected_loadorder_sha256
    )
    plugin_file = _read_list_file(plugins_path)
    loadorder_file = (
        _read_list_file(loadorder_path) if loadorder_path is not None else None
    )
    info = inspect_plugin(plugin_path)
    masters: list[str] = []
    seen_masters: set[str] = set()
    for raw_master in info.get("masters") or []:
        master = str(raw_master).strip()
        if not master:
            continue
        if master.lower() == canonical.lower():
            raise _error(
                f"Plugin cannot list itself as a master: {master}",
                "invalid_masters",
                plugin=canonical,
            )
        if master.lower() in seen_masters:
            continue
        seen_masters.add(master.lower())
        masters.append(master)
    files_by_key = _plugin_files(data_path)
    missing_masters = [
        master for master in masters if master.lower() not in files_by_key
    ]
    if missing_masters:
        raise _error(
            "Required master plugin(s) not found in Data folder: "
            + ", ".join(missing_masters),
            "missing_master",
            plugin=canonical,
            masters=masters,
            missingMasters=missing_masters,
            dataDir=str(data_path),
        )
    master_names = [files_by_key[master.lower()].name for master in masters]
    esm_names = [
        path.name for path in files_by_key.values() if path.suffix.lower() == ".esm"
    ]
    notes: list[str] = []
    warnings: list[str] = []

    # Resolve the ordering anchor against the active sequence.
    anchor: str | None = None
    if raw_anchor is not None:
        if loadorder_file is not None:
            sequence = [
                entry["name"]
                for entry in _parse_loadorder_lines(loadorder_file.text.splitlines())
            ]
            enabled_plugins = [
                entry["name"]
                for entry in _parse_plugins_lines(plugin_file.text.splitlines())
                if entry["enabled"]
            ]
            for name in enabled_plugins:
                if name.lower() not in {item.lower() for item in sequence}:
                    sequence.append(name)
            anchor = _resolve_anchor(raw_anchor, sequence)
            if anchor is None:
                raise _error(
                    f"Ordering anchor plugin not found in loadorder.txt: {raw_anchor}",
                    "anchor_not_found",
                    plugin=canonical,
                    anchor=raw_anchor,
                    placement=placement,
                    suggestions=closest_matches(raw_anchor, sequence),
                )
            if anchor.lower() == canonical.lower():
                raise _error(
                    "The ordering anchor must be a different plugin.",
                    "invalid_order_arguments",
                    plugin=canonical,
                    anchor=raw_anchor,
                )
        else:
            enabled_plugins = [
                entry["name"]
                for entry in _parse_plugins_lines(plugin_file.text.splitlines())
                if entry["enabled"]
            ]
            effective = _sequence_from_draft(
                plugin_file.text, None, esm_names
            )
            anchor = _resolve_anchor(raw_anchor, effective)
            if anchor is None:
                raise _error(
                    f"Ordering anchor plugin is not active: {raw_anchor}",
                    "anchor_not_found",
                    plugin=canonical,
                    anchor=raw_anchor,
                    placement=placement,
                    suggestions=closest_matches(raw_anchor, effective),
                )
            if anchor.lower() == canonical.lower():
                raise _error(
                    "The ordering anchor must be a different plugin.",
                    "invalid_order_arguments",
                    plugin=canonical,
                    anchor=raw_anchor,
                )

    plugins_text, plugins_order = _build_enable_plugins_text(
        plugin=canonical,
        plugin_file=plugin_file,
        masters=master_names,
        data_files=files_by_key,
        loadorder_present=loadorder_file is not None,
        anchor=anchor,
        placement=placement,
        warnings=warnings,
    )
    ordering: dict[str, Any] = {
        "requested": (
            {"placement": placement, "anchor": raw_anchor}
            if placement is not None
            else {"placement": "end", "anchor": None}
        ),
        "anchor": anchor,
        "plugin": canonical,
        "masters": master_names,
        **plugins_order,
    }
    loadorder_text: str | None = None
    if loadorder_file is not None:
        loadorder_text, load_order_info = _build_enable_loadorder_text(
            plugin=canonical,
            loadorder_file=loadorder_file,
            masters=master_names,
            anchor=anchor,
            placement=placement,
        )
        ordering.update(load_order_info)
    else:
        notes.append(
            "loadorder.txt was not found; only plugins.txt was updated."
        )

    master_check = _validate_master_order(
        plugin=canonical,
        masters=master_names,
        plugins_text=plugins_text,
        loadorder_text=loadorder_text,
        esm_names=esm_names,
    )
    ordering["finalSequence"] = master_check["sequence"]
    ordering["pluginPosition"] = master_check["pluginPosition"]
    ordering["masterPositions"] = master_check["masterPositions"]
    return _finish_preview(
        action="enable",
        plugin=canonical,
        data_path=data_path,
        plugin_path=plugin_path,
        plugin_file=plugin_file,
        loadorder_file=loadorder_file,
        loadorder_path=loadorder_path,
        plugins_text=plugins_text,
        loadorder_text=loadorder_text,
        ordering=ordering,
        masters=master_names,
        master_check=master_check,
        notes=notes,
        apply=apply,
        allow_managed=allow_managed,
        home=home,
        refresh_callback=refresh_callback,
    )


def disable_plugin(
    plugin: str,
    *,
    apply: bool = False,
    allow_managed: bool = False,
    expected_plugins_sha256: str | None = None,
    expected_loadorder_sha256: str | None = None,
    cfg: Any = None,
    data_dir: str | Path | None = None,
    plugins_txt: str | Path | None = None,
    loadorder_txt: str | Path | None = None,
    home: str | Path | None = None,
    refresh_callback: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Preview or apply disabling an installed plugin in the plugin lists.

    The plugin is changed to a disabled plain entry in plugins.txt and removed
    from loadorder.txt. Plugin files in Data are never deleted. Preview writes
    nothing; apply=True applies at once. Manager-generated files require
    allow_managed=True.
    """
    if not isinstance(apply, bool):
        raise _error("apply must be true or false.", "invalid_apply")
    if not isinstance(allow_managed, bool):
        raise _error("allow_managed must be true or false.", "invalid_allow_managed")
    data_path, plugins_path, loadorder_path = _resolve_context(
        cfg=cfg,
        data_dir=data_dir,
        plugins_txt=plugins_txt,
        loadorder_txt=loadorder_txt,
    )
    canonical, plugin_path, _ = _canonical_plugin(data_path, plugin)
    _check_expected_hash(
        role="plugins.txt", path=plugins_path, expected_sha256=expected_plugins_sha256
    )
    _check_expected_hash(
        role="loadorder.txt", path=loadorder_path, expected_sha256=expected_loadorder_sha256
    )
    plugin_file = _read_list_file(plugins_path)
    loadorder_file = (
        _read_list_file(loadorder_path) if loadorder_path is not None else None
    )
    plugins_text = _build_disable_plugins_text(canonical, plugin_file)
    notes: list[str] = []
    warnings: list[str] = []
    ordering: dict[str, Any] = {"action": "disable", "plugin": canonical}
    loadorder_text: str | None = None
    if loadorder_file is not None:
        loadorder_text = _build_disable_loadorder_text(canonical, loadorder_file)
    else:
        notes.append(
            "loadorder.txt was not found; only plugins.txt was updated."
        )
    return _finish_preview(
        action="disable",
        plugin=canonical,
        data_path=data_path,
        plugin_path=plugin_path,
        plugin_file=plugin_file,
        loadorder_file=loadorder_file,
        loadorder_path=loadorder_path,
        plugins_text=plugins_text,
        loadorder_text=loadorder_text,
        ordering=ordering,
        masters=[],
        master_check=None,
        notes=notes,
        apply=apply,
        allow_managed=allow_managed,
        home=home,
        refresh_callback=refresh_callback,
    )


def apply_plugin_list_plan(
    plan_id: str,
    *,
    allow_managed: bool = False,
    force: bool = False,
    home: str | Path | None = None,
    refresh_callback: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Apply a pending plugin list plan after stale checks and backups."""
    if not isinstance(allow_managed, bool):
        raise _error("allow_managed must be true or false.", "invalid_allow_managed")
    with EDIT_LOCK:
        plan = store.load_plan_raw(plan_id, home=home)
        if plan.get("kind") != PLUGIN_LIST_KIND:
            raise PlanStateError(
                f"Plan {plan_id} is not a plugin list plan.",
                planId=plan_id,
                kind=plan.get("kind"),
            )
        result = _apply_plan_record(
            plan,
            allow_managed=allow_managed,
            force=force,
            home=home,
            refresh_callback=refresh_callback,
        )
        return result


def preview_plugin_list_plan(
    plan_id: str,
    *,
    home: str | Path | None = None,
) -> dict[str, Any]:
    """Return a stored plugin list plan without writing any file."""
    with EDIT_LOCK:
        plan = store.load_plan_raw(plan_id, home=home)
        if plan.get("kind") != PLUGIN_LIST_KIND:
            raise PlanStateError(
                f"Plan {plan_id} is not a plugin list plan.",
                planId=plan_id,
                kind=plan.get("kind"),
            )
        result = dict(plan.get("previewResult") or {})
        result["ok"] = True
        result["planId"] = plan_id
        result["status"] = plan.get("status")
        return result


plugin_enable = enable_plugin
plugin_disable = disable_plugin


__all__ = [
    "PLUGIN_LIST_KIND",
    "apply_plugin_list_plan",
    "disable_plugin",
    "enable_plugin",
    "plugin_disable",
    "plugin_enable",
    "preview_plugin_list_plan",
]
