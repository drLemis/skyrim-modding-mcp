"""Plugin creation and installation built on bethkit and the editing core."""

from __future__ import annotations

import json
import os
import re
import struct
import tempfile
from pathlib import Path
from typing import Any, Callable

from .. import config
from .errors import EditingError, StaleFileError
from .paths import (
    EDIT_LOCK,
    file_stamp,
    resolve_target_path,
    sha256_bytes,
    stamps_equal,
)
from .service import submit_edit
from .scripts import ScriptError, collect_script_bundle
from .store import create_backup, record_history_event, save_backup_meta, utc_now
from .validation import PLUGIN_SUFFIXES, run_validators

PLUGIN_KINDS = {"esp": ".esp", "esm": ".esm", "esl": ".esl"}
PLUGIN_EXTENSIONS = {".esp": "esp", ".esm": "esm", ".esl": "esl"}
TES4_FLAG_ESM = 0x00000001
TES4_FLAG_LOCALIZED = 0x00000080
TES4_FLAG_LIGHT = 0x00000200
SKYRIM_SE_HEDR_VERSION = 1.71
OFFICIAL_MASTERS = frozenset(
    name.lower() for name in (*config.CANONICAL_MASTERS, "_ResourcePack.esm")
)
STRING_TABLE_SUFFIXES = (".strings", ".dlstrings", ".ilstrings")
MAX_DESCRIPTION_LENGTH = 1024
MAX_FILENAME_LENGTH = 255
_INVALID_FILENAME_CHARS = set('<>:"/\\|?*')
_FLAG_MASK = TES4_FLAG_ESM | TES4_FLAG_LOCALIZED | TES4_FLAG_LIGHT


class PluginError(EditingError):
    """Editing error with a specific plugin creation or install code."""

    def __init__(self, message: str, *, code: str = "invalid_plugin", **details: Any) -> None:
        super().__init__(message, **details)
        self.code = code


def _write_temp_file(target: Path, data: bytes) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=target.parent,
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


def _validate_filename(value: Any, label: str, *, require_plugin_suffix: bool) -> str:
    if not isinstance(value, str):
        raise PluginError(
            f"{label} must be a string.",
            code="invalid_filename",
        )
    name = value.strip()
    if not name:
        raise PluginError(f"{label} is empty.", code="invalid_filename")
    if name != value:
        raise PluginError(
            f"{label} has leading or trailing whitespace: {value!r}",
            code="invalid_filename",
        )
    if name in (".", "..") or name.endswith((".", " ")):
        raise PluginError(f"{label} is not a valid file name: {value!r}", code="invalid_filename")
    if len(name) > MAX_FILENAME_LENGTH:
        raise PluginError(
            f"{label} is longer than {MAX_FILENAME_LENGTH} characters: {value!r}",
            code="invalid_filename",
        )
    if any(ord(ch) < 32 for ch in name):
        raise PluginError(
            f"{label} contains control characters: {value!r}",
            code="invalid_filename",
        )
    if any(ch in _INVALID_FILENAME_CHARS for ch in name):
        raise PluginError(
            f"{label} must be a plain file name without path separators or reserved characters: {value!r}",
            code="invalid_filename",
        )
    suffix = Path(name).suffix.lower()
    if require_plugin_suffix:
        if suffix not in PLUGIN_SUFFIXES:
            raise PluginError(
                f"{label} must end with .esp, .esm, or .esl: {value!r}",
                code="invalid_plugin_extension",
            )
    elif suffix and suffix not in PLUGIN_SUFFIXES:
        raise PluginError(
            f"{label} must end with .esp, .esm, or .esl: {value!r}",
            code="invalid_plugin_extension",
        )
    return name


def _normalize_kind(kind: Any) -> str | None:
    if kind is None:
        return None
    if not isinstance(kind, str) or not kind.strip():
        raise PluginError(
            "Plugin kind must be esp, esm, or esl.",
            code="invalid_plugin_kind",
            allowed=["esp", "esm", "esl"],
        )
    value = kind.strip().lower().lstrip(".")
    if value not in PLUGIN_KINDS:
        raise PluginError(
            f"Invalid plugin kind: {kind!r}. Allowed values: esp, esm, esl.",
            code="invalid_plugin_kind",
            allowed=["esp", "esm", "esl"],
        )
    return value


def _resolve_output_target(
    name: Any,
    kind: Any,
    output_path: str | Path | None,
    *,
    workspace: str | Path | None,
) -> tuple[Path, str]:
    clean_name = _validate_filename(name, "Plugin name", require_plugin_suffix=False)
    explicit_kind = _normalize_kind(kind)
    name_suffix = Path(clean_name).suffix.lower()
    suffix_kind = PLUGIN_EXTENSIONS.get(name_suffix)
    if explicit_kind and suffix_kind and explicit_kind != suffix_kind:
        raise PluginError(
            f"Plugin name {clean_name!r} does not match kind {explicit_kind!r}.",
            code="invalid_plugin_kind",
        )
    kind_key = explicit_kind or suffix_kind

    if output_path is None or not str(output_path).strip():
        initial_name = clean_name
        if not Path(initial_name).suffix:
            initial_name += PLUGIN_KINDS[kind_key or "esp"]
        target = resolve_target_path(initial_name, workspace=workspace)
    else:
        raw_output = str(output_path).strip()
        resolved = resolve_target_path(raw_output, workspace=workspace)
        is_directory = raw_output.endswith(("/", "\\")) or resolved.is_dir()
        if is_directory:
            filename = clean_name
            if not Path(filename).suffix:
                filename += PLUGIN_KINDS[kind_key or "esp"]
            target = (resolved / filename).resolve()
        else:
            target = resolved

    target_suffix = target.suffix.lower()
    if target_suffix in PLUGIN_EXTENSIONS:
        target_kind = PLUGIN_EXTENSIONS[target_suffix]
        if kind_key and target_kind != kind_key:
            raise PluginError(
                f"Output path {target.name!r} does not match plugin kind {kind_key!r}.",
                code="invalid_plugin_kind",
                targetPath=str(target),
            )
        kind_key = kind_key or target_kind
    elif not target_suffix:
        kind_key = kind_key or "esp"
        target = target.with_suffix(PLUGIN_KINDS[kind_key])
    else:
        raise PluginError(
            f"Output path must end with .esp, .esm, or .esl: {target}",
            code="invalid_plugin_extension",
            targetPath=str(target),
        )

    final_name = _validate_filename(target.name, "Output plugin name", require_plugin_suffix=True)
    final_kind = PLUGIN_EXTENSIONS[Path(final_name).suffix.lower()]
    if kind_key and final_kind != kind_key:
        raise PluginError(
            f"Output path {final_name!r} does not match plugin kind {kind_key!r}.",
            code="invalid_plugin_kind",
            targetPath=str(target),
        )
    return target, final_kind


def _normalize_masters(
    masters: Any,
    *,
    plugin_name: str,
) -> list[str]:
    if masters is None:
        raw_masters: list[Any] = ["Skyrim.esm"]
    elif isinstance(masters, str):
        raw_masters = [masters]
    elif isinstance(masters, (list, tuple)):
        raw_masters = list(masters)
    else:
        raise PluginError(
            "masters must be a list of master plugin file names.",
            code="invalid_masters",
        )
    result: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_masters):
        master = _validate_filename(
            raw,
            f"Master name at index {index}",
            require_plugin_suffix=True,
        )
        key = master.lower()
        if key == plugin_name.lower():
            raise PluginError(
                f"Plugin cannot list itself as a master: {master}",
                code="invalid_masters",
                master=master,
            )
        if key in seen:
            continue
        seen.add(key)
        result.append(master)
    return result


def _validate_description(description: Any) -> str:
    if description is None:
        return ""
    if not isinstance(description, str):
        raise PluginError("Plugin description must be a string.", code="invalid_description")
    if "\x00" in description:
        raise PluginError(
            "Plugin description must not contain NUL characters.",
            code="invalid_description",
        )
    if len(description) > MAX_DESCRIPTION_LENGTH:
        raise PluginError(
            f"Plugin description is longer than {MAX_DESCRIPTION_LENGTH} characters.",
            code="invalid_description",
        )
    return description


def _resolve_flags(
    kind: str,
    *,
    light: Any,
    localized: Any,
) -> dict[str, bool]:
    if light is not None and not isinstance(light, bool):
        raise PluginError("light must be true, false, or omitted.", code="invalid_plugin_flags")
    if not isinstance(localized, bool):
        raise PluginError("localized must be true or false.", code="invalid_plugin_flags")
    if kind == "esl":
        if light is False:
            raise PluginError(
                "Plugin kind esl requires the light flag; omit light or pass light=True.",
                code="invalid_plugin_flags",
            )
        light_flag = True
    else:
        light_flag = bool(light) if light is not None else False
    esm_flag = kind == "esm"
    return {
        "esm": esm_flag,
        "light": light_flag,
        "localized": localized,
    }


def _read_tes4_flags(data: bytes) -> int:
    if len(data) < 24 or data[:4] != b"TES4":
        raise PluginError("Plugin bytes do not start with a TES4 header.", code="invalid_plugin")
    flags = struct.unpack_from("<I", data, 8)[0]
    return int(flags)


def _patch_tes4_flags(
    data: bytes,
    *,
    esm: bool,
    light: bool,
    localized: bool,
) -> bytes:
    if len(data) < 24 or data[:4] != b"TES4":
        raise PluginError("PluginWriter did not produce a TES4 header.", code="invalid_plugin")
    header_size = struct.unpack_from("<I", data, 4)[0]
    if 24 + header_size > len(data):
        raise PluginError("TES4 header size is larger than the plugin data.", code="invalid_plugin")
    flags = _read_tes4_flags(data)
    flags &= ~_FLAG_MASK
    if esm:
        flags |= TES4_FLAG_ESM
    if light:
        flags |= TES4_FLAG_LIGHT
    if localized:
        flags |= TES4_FLAG_LOCALIZED
    buf = bytearray(data)
    struct.pack_into("<I", buf, 8, flags)
    return bytes(buf)


def _read_tes4_hedr_version(data: bytes) -> float | None:
    if len(data) < 24 or data[:4] != b"TES4":
        return None
    header_size = struct.unpack_from("<I", data, 4)[0]
    end = min(len(data), 24 + header_size)
    pos = 24
    while pos + 6 <= end:
        signature = data[pos : pos + 4]
        size = struct.unpack_from("<H", data, pos + 4)[0]
        payload_start = pos + 6
        payload_end = payload_start + size
        if payload_end > end:
            return None
        if signature == b"HEDR" and size >= 4:
            return float(struct.unpack_from("<f", data, payload_start)[0])
        pos = payload_end
    return None


def _flag_names(flags: int) -> list[str]:
    names: list[str] = []
    if flags & TES4_FLAG_ESM:
        names.append("ESM")
    if flags & TES4_FLAG_LIGHT:
        names.append("Light")
    if flags & TES4_FLAG_LOCALIZED:
        names.append("Localized")
    return names


def inspect_plugin_bytes(data: bytes, *, name: str | None = None) -> dict[str, Any]:
    """Reopen plugin bytes with bethkit and return header and group details."""
    import bethkit as bk

    raw = bytes(data)
    flags = _read_tes4_flags(raw)
    hedr_version = _read_tes4_hedr_version(raw)
    try:
        with bk.Plugin.from_bytes(raw, bk.Game.SKYRIM_SE, name=name) as plugin:
            masters = [str(master) for master in (plugin.masters or [])]
            description = plugin.description or ""
            localized = bool(plugin.is_localized)
            kind_value = getattr(plugin.kind, "name", str(plugin.kind)).upper()
            groups = [
                {
                    "groupType": int(getattr(group, "group_type", 0)),
                    "childCount": int(group.child_count),
                }
                for group in plugin.groups
            ]
            group_count = int(plugin.group_count)
    except Exception as exc:
        raise PluginError(
            f"bethkit could not reopen plugin {name or '<bytes>'}: {type(exc).__name__}: {exc}",
            code="invalid_plugin",
        ) from exc
    return {
        "masters": masters,
        "description": description,
        "localized": localized,
        "flags": flags,
        "flagNames": _flag_names(flags),
        "hedrVersion": hedr_version,
        "esm": bool(flags & TES4_FLAG_ESM),
        "light": bool(flags & TES4_FLAG_LIGHT),
        "pluginKind": kind_value,
        "groups": groups,
        "groupCount": group_count,
    }


def inspect_plugin(path: str | Path) -> dict[str, Any]:
    """Reopen a plugin file with bethkit and return its header and group details."""
    source = Path(path)
    if not source.is_file():
        raise PluginError(f"Plugin file not found: {source}", code="plugin_not_found")
    return inspect_plugin_bytes(source.read_bytes(), name=source.name)


def build_plugin_bytes(
    *,
    kind: str = "esp",
    masters: list[str] | None = None,
    description: str = "",
    light: bool | None = None,
    localized: bool = False,
    name: str | None = None,
) -> bytes:
    """Build a minimal empty plugin with validated TES4 masters, flags, and description."""
    import bethkit as bk

    kind_key = _normalize_kind(kind)
    if kind_key is None:
        kind_key = "esp"
    guess_name = name or f"Plugin{PLUGIN_KINDS[kind_key]}"
    clean_name = _validate_filename(guess_name, "Plugin name", require_plugin_suffix=False)
    if not Path(clean_name).suffix:
        clean_name += PLUGIN_KINDS[kind_key]
    suffix_kind = PLUGIN_EXTENSIONS.get(Path(clean_name).suffix.lower())
    if suffix_kind and suffix_kind != kind_key:
        raise PluginError(
            f"Plugin name {clean_name!r} does not match kind {kind_key!r}.",
            code="invalid_plugin_kind",
        )
    clean_masters = _normalize_masters(masters, plugin_name=clean_name)
    clean_description = _validate_description(description)
    flags = _resolve_flags(kind_key, light=light, localized=localized)

    with bk.PluginWriter(
        bk.Game.SKYRIM_SE, hedr_version=SKYRIM_SE_HEDR_VERSION
    ) as writer:
        for master in clean_masters:
            writer.add_master(master)
        if clean_description:
            writer.set_description(clean_description)
        if flags["localized"]:
            writer.set_localized(True)
        raw = writer.write_to_bytes()

    patched = _patch_tes4_flags(raw, **flags)
    info = inspect_plugin_bytes(patched, name=clean_name)
    if (
        info["hedrVersion"] is None
        or abs(float(info["hedrVersion"]) - SKYRIM_SE_HEDR_VERSION) > 0.005
    ):
        raise PluginError(
            "Created plugin reopened with an unexpected HEDR version.",
            code="invalid_plugin",
            expected=SKYRIM_SE_HEDR_VERSION,
            actual=info.get("hedrVersion"),
        )
    if info["masters"] != clean_masters:
        raise PluginError(
            "Created plugin reopened with unexpected masters.",
            code="invalid_plugin",
            expected=clean_masters,
            actual=info["masters"],
        )
    if info["description"] != clean_description:
        raise PluginError(
            "Created plugin reopened with an unexpected description.",
            code="invalid_plugin",
            expected=clean_description,
            actual=info["description"],
        )
    if info["localized"] != flags["localized"] or info["light"] != flags["light"]:
        raise PluginError(
            "Created plugin reopened with unexpected flags.",
            code="invalid_plugin",
            expected=flags,
            actual={
                "localized": info["localized"],
                "light": info["light"],
                "esm": info["esm"],
            },
        )
    if info["esm"] != flags["esm"]:
        raise PluginError(
            "Created plugin reopened with an unexpected ESM flag.",
            code="invalid_plugin",
            expected=flags["esm"],
            actual=info["esm"],
        )
    if info["groupCount"] != 0:
        raise PluginError(
            "Created plugin reopened with unexpected groups.",
            code="invalid_plugin",
            groupCount=info["groupCount"],
        )
    return patched


def create_plugin(
    name: str,
    *,
    kind: str | None = None,
    masters: list[str] | None = None,
    description: str = "",
    light: bool | None = None,
    localized: bool = False,
    output_path: str | Path | None = None,
    overwrite: bool = False,
    apply: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Create a plugin plan, or apply it when apply=True.

    The default target is inside the editing workspace. Existing targets are
    refused unless overwrite=True. The created plugin is reopened with bethkit
    and validated before it is returned or written.
    """
    if not isinstance(overwrite, bool):
        raise PluginError("overwrite must be true or false.", code="invalid_overwrite")
    if not isinstance(apply, bool):
        raise PluginError("apply must be true or false.", code="invalid_apply")

    target, kind_key = _resolve_output_target(
        name, kind, output_path, workspace=workspace
    )
    clean_masters = _normalize_masters(masters, plugin_name=target.name)
    clean_description = _validate_description(description)
    flags = _resolve_flags(kind_key, light=light, localized=localized)

    existing_stamp = file_stamp(target)
    if existing_stamp is not None and not overwrite:
        raise PluginError(
            f"Target plugin already exists: {target}. Pass overwrite=True to replace it; a backup is kept on apply.",
            code="target_exists",
            targetPath=str(target),
            existingSha256=existing_stamp.get("sha256"),
        )

    data = build_plugin_bytes(
        kind=kind_key,
        masters=clean_masters,
        description=clean_description,
        light=flags["light"],
        localized=flags["localized"],
        name=target.name,
    )
    info = inspect_plugin_bytes(data, name=target.name)
    result = submit_edit(
        target,
        draft_bytes=data,
        operations=[
            {
                "op": "create_plugin",
                "kind": kind_key,
                "masters": clean_masters,
                "description": clean_description,
                "flags": flags,
            }
        ],
        masters=clean_masters,
        metadata={
            "plugin": {
                "kind": kind_key,
                "masters": clean_masters,
                "description": clean_description,
                "flags": flags,
                "overwrite": overwrite,
                "existedBefore": existing_stamp is not None,
            }
        },
        apply=apply,
        home=home,
        workspace=workspace,
    )
    result["kind"] = kind_key
    result["flags"] = flags
    result["pluginKind"] = info["pluginKind"]
    result["description"] = clean_description
    result["localized"] = flags["localized"]
    result["masters"] = clean_masters
    result["groups"] = info["groups"]
    result["groupCount"] = info["groupCount"]
    result["overwrite"] = overwrite
    return result


def _manifest_for_source(source: Path) -> dict[str, Any] | None:
    manifest_path = source.parent / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PluginError(
            f"Could not read bundle manifest {manifest_path}: {exc}",
            code="invalid_bundle",
            manifestPath=str(manifest_path),
        ) from exc
    if not isinstance(raw, dict):
        raise PluginError(
            f"Bundle manifest is not an object: {manifest_path}",
            code="invalid_bundle",
            manifestPath=str(manifest_path),
        )
    listed_plugin = raw.get("plugin")
    if isinstance(listed_plugin, str) and listed_plugin.lower() != source.name.lower():
        # Shared workspace folders can contain one manifest for another plugin.
        return None
    try:
        from .strings import read_bundle_manifest
    except Exception as exc:
        raise PluginError(
            f"String bundle support is unavailable: {exc}",
            code="invalid_bundle",
            manifestPath=str(manifest_path),
        ) from exc
    try:
        return read_bundle_manifest(
            source.parent,
            expected_plugin=source.name,
            require_match=True,
        )
    except EditingError as exc:
        details = dict(getattr(exc, "details", {}))
        details.setdefault("manifestPath", str(manifest_path))
        raise PluginError(
            f"Invalid bundle manifest {manifest_path}: {exc}",
            code=getattr(exc, "code", "invalid_bundle"),
            **details,
        ) from exc


def _collect_string_tables(
    source: Path,
    *,
    localized: bool = False,
) -> tuple[Path | None, list[Path], dict[str, Any] | None]:
    strings_dir = source.parent / "Strings"
    manifest = _manifest_for_source(source)
    manifest_info: dict[str, Any] | None = None
    if manifest is not None:
        manifest_info = {
            "path": manifest["manifestPath"],
            "plugin": manifest["plugin"],
            "language": manifest["language"],
            "sha256": manifest["manifestSha256"],
            "verified": True,
            "files": [entry["path"] for entry in manifest["files"]],
        }
        files: list[Path] = []
        for entry in manifest["files"]:
            rel = entry["path"]
            if rel.casefold() == source.name.casefold():
                continue
            candidate = source.parent / rel
            if candidate.suffix.lower() in STRING_TABLE_SUFFIXES:
                files.append(candidate)
        files.sort(key=lambda item: item.name.lower())
        return strings_dir if strings_dir.is_dir() else None, files, manifest_info

    if not strings_dir.is_dir():
        return None, [], None
    try:
        children = sorted(strings_dir.iterdir(), key=lambda item: item.name.lower())
    except OSError as exc:
        raise PluginError(
            f"Could not read sibling Strings folder {strings_dir}: {exc}",
            code="invalid_strings",
            stringsDir=str(strings_dir),
        ) from exc
    pattern = re.compile(
        rf"^{re.escape(source.stem)}_([A-Za-z0-9_-]+)\.(strings|dlstrings|ilstrings)$",
        re.IGNORECASE,
    )
    files = []
    for child in children:
        if not child.is_file() or child.suffix.lower() not in STRING_TABLE_SUFFIXES:
            continue
        if pattern.match(child.name) is None:
            continue
        files.append(child)
    return strings_dir, files, None


def _validate_localized_tables(
    source: Path,
    string_files: list[Path],
    manifest_info: dict[str, Any] | None,
) -> dict[str, Any]:
    import bethkit as bk

    pattern = re.compile(
        rf"^{re.escape(source.stem)}_([A-Za-z0-9_-]+)\.(strings|dlstrings|ilstrings)$",
        re.IGNORECASE,
    )
    tokens: list[str] = []
    for table in string_files:
        match = pattern.match(table.name)
        if match is None:
            raise PluginError(
                f"String table name does not match plugin {source.name}: {table.name}",
                code="invalid_strings",
                sourcePath=str(source),
                tablePath=str(table),
            )
        token = match.group(1)
        if token.casefold() not in {item.casefold() for item in tokens}:
            tokens.append(token)
    manifest_language = (
        str(manifest_info.get("language")) if manifest_info else None
    )
    selected_token = tokens[0] if tokens else None
    if manifest_language and selected_token is not None:
        for token in tokens:
            if token.casefold() == manifest_language.casefold():
                selected_token = token
                break
        else:
            raise PluginError(
                f"Bundle manifest language {manifest_language!r} does not match the "
                f"string tables for {source.name}.",
                code="invalid_bundle",
                sourcePath=str(source),
                language=manifest_language,
                tables=[item.name for item in string_files],
            )
    catalog = None
    package = None
    context = None
    tables = None
    checked = 0
    try:
        catalog = bk.SchemaCatalog.embedded()
        package = catalog.package(bk.Game.SKYRIM_SE)
        context = bk.SemanticContext(package)
        with bk.Plugin.open(source, bk.Game.SKYRIM_SE) as plugin:
            if selected_token is not None:
                tables = bk.LocalizationSet.open(source, selected_token)
            else:
                tables = bk.LocalizationSet.new()
            for _ref in bk.iter_strings(plugin, context, tables):
                checked += 1
    except Exception as exc:
        message = " ".join(str(exc).split())[:320]
        code = (
            "missing_string_tables"
            if type(exc).__name__ == "StringTableError"
            else "invalid_strings"
        )
        raise PluginError(
            f"Could not validate string tables for {source.name}: {message}",
            code=code,
            sourcePath=str(source),
            language=selected_token,
            expectedTables=[
                f"Strings/{source.stem}_<language>.{extension}"
                for extension in ("STRINGS", "DLSTRINGS", "ILSTRINGS")
            ],
            tables=[item.name for item in string_files],
        ) from exc
    finally:
        for item in (tables, context, package, catalog):
            if item is not None:
                try:
                    item.close()
                except Exception:
                    pass
    return {
        "ok": True,
        "language": (
            manifest_language.lower()
            if manifest_language
            else (selected_token.lower() if selected_token else None)
        ),
        "tableLanguageToken": selected_token,
        "tables": [item.name for item in string_files],
        "checkedReferences": checked,
    }


def install_plugin(
    plugin: str | Path,
    *,
    data_dir: str | Path | None = None,
    overwrite: bool = True,
    force: bool = False,
    expected_target_sha256: str | None = None,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
    refresh_callback: Callable[[Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Copy a validated workspace plugin and its Strings tables into Data.

    Existing destination files are backed up and replaced by default. Pass
    overwrite=False to refuse an existing destination without changing it.
    The optional refresh_callback is called with the installed Data path after
    the copy succeeds and its result is returned as indexRefresh.
    """
    if not isinstance(overwrite, bool):
        raise PluginError("overwrite must be true or false.", code="invalid_overwrite")
    if not isinstance(force, bool):
        raise PluginError("force must be true or false.", code="invalid_force")

    with EDIT_LOCK:
        source = resolve_target_path(plugin, workspace=workspace)
        if source.suffix.lower() not in PLUGIN_SUFFIXES:
            raise PluginError(
                f"Refusing to install a non-plugin path: {source}. Only .esp, .esm, and .esl files are allowed.",
                code="invalid_plugin_extension",
                sourcePath=str(source),
            )
        if not source.is_file():
            raise PluginError(
                f"Source plugin not found: {source}",
                code="plugin_not_found",
                sourcePath=str(source),
            )
        if source.name.lower() in OFFICIAL_MASTERS:
            raise PluginError(
                f"Refusing to install an official master plugin: {source.name}",
                code="official_master",
                sourcePath=str(source),
            )

        if data_dir is None:
            cfg = config.Config.load()
            if not cfg.data_dir:
                raise PluginError(
                    "No Data folder is configured. Call skyrim_configure first.",
                    code="not_configured",
                )
            data_path = Path(cfg.data_dir).expanduser()
        else:
            data_path = Path(data_dir).expanduser()
        if not data_path.is_dir():
            raise PluginError(
                f"Configured Data folder does not exist: {data_path}",
                code="data_dir_not_found",
                dataDir=str(data_path),
            )
        data_path = data_path.resolve()

        target = data_path / source.name
        if target.name.lower() in OFFICIAL_MASTERS:
            raise PluginError(
                f"Refusing to modify an official master plugin: {target.name}",
                code="official_master",
                targetPath=str(target),
            )
        if source.resolve() == target.resolve():
            raise PluginError(
                "Source plugin is already the destination path; nothing to install.",
                code="same_source_and_target",
                sourcePath=str(source),
                targetPath=str(target),
            )

        source_bytes = source.read_bytes()
        validation = run_validators(source, target_path=target)
        if not validation["ok"]:
            raise PluginError(
                f"Source plugin failed validation: {source}",
                code="validation_failed",
                sourcePath=str(source),
                validation=validation,
            )
        info = inspect_plugin_bytes(source_bytes, name=source.name)
        kind_key = PLUGIN_EXTENSIONS.get(source.suffix.lower())

        if target.exists() and not target.is_file():
            raise PluginError(
                f"Destination path is not a file: {target}",
                code="invalid_target",
                targetPath=str(target),
            )
        existing_stamp = file_stamp(target) if target.exists() else None
        if expected_target_sha256 is not None:
            expected = str(expected_target_sha256).strip().lower()
            if existing_stamp is None:
                raise StaleFileError(
                    f"Destination plugin does not exist: {target}",
                    targetPath=str(target),
                    expectedSha256=expected,
                    currentStamp=None,
                )
            if existing_stamp.get("sha256") != expected:
                raise StaleFileError(
                    f"Destination plugin changed before install: {target}",
                    targetPath=str(target),
                    expectedSha256=expected,
                    currentStamp=existing_stamp,
                )
        if existing_stamp is not None and not overwrite:
            raise PluginError(
                f"Destination plugin already exists: {target}. Pass overwrite=True to replace it; a backup is kept.",
                code="target_exists",
                targetPath=str(target),
                existingSha256=existing_stamp.get("sha256"),
            )

        strings_dir, string_files, manifest_info = _collect_string_tables(
            source, localized=bool(info["localized"])
        )
        table_validation: dict[str, Any] | None = None
        if info["localized"]:
            table_validation = _validate_localized_tables(
                source, string_files, manifest_info
            )
        string_targets: list[tuple[Path, Path, bytes]] = []
        string_conflicts: list[str] = []
        strings_dest = data_path / "Strings"
        for table in string_files:
            destination = strings_dest / table.name
            if destination.exists() and not destination.is_file():
                raise PluginError(
                    f"Destination string table is not a file: {destination}",
                    code="invalid_target",
                    targetPath=str(destination),
                )
            if destination.exists() and not overwrite:
                string_conflicts.append(str(destination))
            string_targets.append((table, destination, table.read_bytes()))
        if string_conflicts:
            raise PluginError(
                "Destination string table already exists; pass overwrite=True to replace it: "
                + ", ".join(string_conflicts),
                code="target_exists",
                targetPath=string_conflicts[0],
                conflicts=string_conflicts,
            )

        script_bundle = collect_script_bundle(source.parent, allow_stale=force)
        script_validation = script_bundle["validation"]
        if not script_validation.get("ok", False):
            raise PluginError(
                f"Source plugin script bundle failed validation: {source.parent}",
                code="validation_failed",
                sourcePath=str(source),
                scriptBundleDir=script_bundle["sourceDir"],
                validation=script_validation,
            )
        script_targets: list[tuple[Path, Path, bytes, dict[str, Any]]] = []
        script_conflicts: list[str] = []
        for entry in script_bundle["files"]:
            destination = data_path / Path(entry["relativePath"])
            if destination.exists() and not destination.is_file():
                raise PluginError(
                    f"Destination script path is not a file: {destination}",
                    code="invalid_target",
                    targetPath=str(destination),
                )
            if destination.exists() and not overwrite:
                script_conflicts.append(str(destination))
            script_targets.append(
                (
                    Path(entry["sourcePath"]),
                    destination,
                    entry["data"],
                    entry,
                )
            )
        if script_conflicts:
            raise PluginError(
                "Destination script file already exists; pass overwrite=True to replace it: "
                + ", ".join(script_conflicts),
                code="target_exists",
                targetPath=script_conflicts[0],
                conflicts=script_conflicts,
            )

        initial_stamp = file_stamp(target) if target.exists() else None
        initial_other_stamps: dict[Path, dict[str, Any] | None] = {}
        for _, destination, _, _ in script_targets:
            initial_other_stamps[destination] = (
                file_stamp(destination) if destination.exists() else None
            )
        for _, destination, _ in string_targets:
            initial_other_stamps[destination] = (
                file_stamp(destination) if destination.exists() else None
            )
        backup = None
        if initial_stamp is not None:
            backup = create_backup(target, home=home, kind="install")
        string_backup_metas: list[dict[str, Any]] = []
        for _, destination, _ in string_targets:
            if destination.is_file():
                saved = create_backup(destination, home=home, kind="install-strings")
                if saved is not None:
                    string_backup_metas.append(saved)
        string_backups = [str(saved["backupId"]) for saved in string_backup_metas]
        script_backup_metas: list[dict[str, Any]] = []
        for _, destination, _, _ in script_targets:
            if destination.is_file():
                saved = create_backup(destination, home=home, kind="install-scripts")
                if saved is not None:
                    script_backup_metas.append(saved)
        script_backups = [str(saved["backupId"]) for saved in script_backup_metas]

        backup_by_path: dict[Path, Path] = {}
        if backup is not None:
            backup_by_path[target] = Path(backup["backupPath"])
        for saved in string_backup_metas:
            backup_by_path[Path(saved["targetPath"])] = Path(saved["backupPath"])
        for saved in script_backup_metas:
            backup_by_path[Path(saved["targetPath"])] = Path(saved["backupPath"])

        staged_paths: list[Path | None] = []
        staged_dests: list[Path] = []
        replaced: list[Path] = []
        created_dirs: list[Path] = []
        install_failed = False

        def note_created_dirs(destination: Path) -> None:
            current = destination.parent
            while not current.exists():
                created_dirs.append(current)
                if current.parent == current:
                    break
                current = current.parent

        try:
            for _, destination, data in string_targets:
                note_created_dirs(destination)
                staged_paths.append(_write_temp_file(destination, data))
                staged_dests.append(destination)
            for _, destination, data, _ in script_targets:
                note_created_dirs(destination)
                staged_paths.append(_write_temp_file(destination, data))
                staged_dests.append(destination)
            note_created_dirs(target)
            staged_paths.append(_write_temp_file(target, source_bytes))
            staged_dests.append(target)
            current_stamp = file_stamp(target) if target.exists() else None
            if not force and not stamps_equal(initial_stamp, current_stamp):
                raise StaleFileError(
                    f"Destination plugin changed while installing: {target}",
                    targetPath=str(target),
                    expectedStamp=initial_stamp,
                    currentStamp=current_stamp,
                )
            if not force:
                for destination, expected_stamp in initial_other_stamps.items():
                    current_other = (
                        file_stamp(destination) if destination.exists() else None
                    )
                    if not stamps_equal(expected_stamp, current_other):
                        raise StaleFileError(
                            f"Destination file changed while installing: {destination}",
                            targetPath=str(destination),
                            expectedStamp=expected_stamp,
                            currentStamp=current_other,
                        )
            for index, destination in enumerate(staged_dests):
                temp_path = staged_paths[index]
                assert temp_path is not None
                os.replace(temp_path, destination)
                staged_paths[index] = None
                replaced.append(destination)
        except BaseException:
            install_failed = True
            for destination in reversed(replaced):
                backup_path = backup_by_path.get(destination)
                try:
                    if backup_path is not None and backup_path.is_file():
                        restore_temp = _write_temp_file(
                            destination, backup_path.read_bytes()
                        )
                        try:
                            os.replace(restore_temp, destination)
                        finally:
                            _unlink_quiet(restore_temp)
                    elif destination.exists():
                        destination.unlink()
                except OSError:
                    pass
            raise
        finally:
            for temp_path in staged_paths:
                if temp_path is not None:
                    _unlink_quiet(temp_path)
            if install_failed:
                for directory in sorted(
                    set(created_dirs),
                    key=lambda item: len(item.parts),
                    reverse=True,
                ):
                    try:
                        if directory.is_dir():
                            directory.rmdir()
                    except OSError:
                        pass

        new_stamp = file_stamp(target)
        if backup is not None:
            backup = save_backup_meta({**backup, "appliedStamp": new_stamp}, home=home)
        updated_string_backups: list[dict[str, Any]] = []
        for saved in string_backup_metas:
            updated_string_backups.append(
                save_backup_meta(
                    {
                        **saved,
                        "appliedStamp": file_stamp(Path(saved["targetPath"])),
                    },
                    home=home,
                )
            )
        updated_script_backups: list[dict[str, Any]] = []
        for saved in script_backup_metas:
            updated_script_backups.append(
                save_backup_meta(
                    {
                        **saved,
                        "appliedStamp": file_stamp(Path(saved["targetPath"])),
                    },
                    home=home,
                )
            )
        script_backups = [
            str(saved["backupId"]) for saved in updated_script_backups
        ]
        record_history_event(
            "plugin_installed",
            home=home,
            sourcePath=str(source),
            targetPath=str(target),
            plugin=target.name,
            backupId=backup["backupId"] if backup else None,
            kind=kind_key,
            sha256=new_stamp["sha256"] if new_stamp else None,
            strings=len(string_targets),
            scripts=len(script_targets),
            localized=bool(info["localized"]),
        )

        index_refresh: dict[str, Any] | None = None
        if refresh_callback is not None:
            try:
                index_refresh = refresh_callback(target)
            except Exception as exc:
                index_refresh = {
                    "refreshed": False,
                    "running": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }

        copied_scripts = [
            entry["relativePath"]
            for _, _, _, entry in sorted(
                script_targets, key=lambda item: item[3]["relativePath"].casefold()
            )
        ]
        compiled_scripts = [
            entry["relativePath"]
            for _, _, _, entry in script_targets
            if entry["role"] == "compiled"
        ]
        source_scripts = [
            entry["relativePath"]
            for _, _, _, entry in script_targets
            if entry["role"] == "source"
        ]
        return {
            "ok": True,
            "installed": True,
            "plugin": target.name,
            "sourcePath": str(source),
            "targetPath": str(target),
            "dataDir": str(data_path),
            "kind": kind_key,
            "pluginKind": info["pluginKind"],
            "flags": {
                "esm": info["esm"],
                "light": info["light"],
                "localized": info["localized"],
            },
            "masters": info["masters"],
            "description": info["description"],
            "localized": info["localized"],
            "overwroteExisting": initial_stamp is not None,
            "backupId": backup["backupId"] if backup else None,
            "backup": backup,
            "strings": {
                "sourceDir": str(strings_dir) if strings_dir else None,
                "copied": [
                    f"Strings/{destination.name}"
                    for _, destination, _ in string_targets
                ],
                "backupIds": string_backups,
                "language": (
                    table_validation.get("language")
                    if table_validation is not None
                    else (
                        str(manifest_info.get("language")).lower()
                        if manifest_info and manifest_info.get("language")
                        else None
                    )
                ),
                "validation": table_validation,
            },
            "scripts": {
                "sourceDir": script_bundle["sourceDir"],
                "copied": copied_scripts,
                "compiled": compiled_scripts,
                "sources": source_scripts,
                "count": len(copied_scripts),
                "compiledCount": len(compiled_scripts),
                "sourceCount": len(source_scripts),
                "backupIds": script_backups,
                "backups": updated_script_backups,
                "validation": script_validation,
                "stale": script_bundle["stale"],
                "warnings": script_bundle["warnings"],
            },
            "bundle": {
                "manifest": manifest_info,
                "verified": bool(manifest_info) if manifest_info else False,
                "localized": bool(info["localized"]),
                "language": (
                    table_validation.get("language")
                    if table_validation is not None
                    else None
                ),
            },
            "targetStamp": new_stamp,
            "validation": validation,
            "indexRefresh": index_refresh,
            "installedAt": utc_now(),
            "sha256": sha256_bytes(source_bytes),
        }


__all__ = [
    "MAX_DESCRIPTION_LENGTH",
    "OFFICIAL_MASTERS",
    "PLUGIN_EXTENSIONS",
    "PLUGIN_KINDS",
    "STRING_TABLE_SUFFIXES",
    "TES4_FLAG_ESM",
    "TES4_FLAG_LIGHT",
    "TES4_FLAG_LOCALIZED",
    "build_plugin_bytes",
    "create_plugin",
    "inspect_plugin",
    "inspect_plugin_bytes",
    "install_plugin",
]
