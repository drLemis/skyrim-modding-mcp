"""Papyrus script source authoring, compilation, and script bundle helpers.

The workspace script bundle lives next to a plugin in the editing workspace::

    Scripts/Source/<ScriptName>.psc
    Scripts/<ScriptName>.pex

Relative subfolders below ``Source`` and ``Scripts`` are supported. Script
creation and compilation are preview-by-default: they create a pending editing
plan and only write the workspace target when ``apply=True``.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .. import config
from ..pex import PexError, parse_pex
from .errors import EditingError
from .paths import (
    file_stamp,
    resolve_target_path,
    sha256_bytes,
    workspace_dir,
)
from .service import submit_edit
from .validation import validation_result

SCRIPT_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SCRIPT_FOLDER_SEGMENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
SCRIPT_DECLARATION = re.compile(
    r"(?mi)^[ \t]*ScriptName[ \t]+([A-Za-z_][A-Za-z0-9_]*)"
    r"(?:[ \t]+extends[ \t]+([A-Za-z_][A-Za-z0-9_]*))?"
)
SCRIPT_FLAGS_NAME = "TESV_Papyrus_Flags.flg"
DEFAULT_SCRIPT_EXTENDS = "Quest"
MAX_SCRIPT_NAME_LENGTH = 128
MAX_SOURCE_BYTES = 2 * 1024 * 1024
COMPILE_TIMEOUT_SECONDS = 120.0


class ScriptError(EditingError):
    """Editing error with a specific script authoring or compile code."""

    def __init__(self, message: str, *, code: str = "script_error", **details: Any) -> None:
        super().__init__(message, **details)
        self.code = code


def _error(message: str, code: str, **details: Any) -> ScriptError:
    return ScriptError(message, code=code, **details)


def _validate_identifier(value: Any, label: str, *, code: str = "invalid_script_name") -> str:
    if not isinstance(value, str) or not value.strip():
        raise _error(f"{label} must be a nonempty string.", code)
    text = value.strip()
    if len(text) > MAX_SCRIPT_NAME_LENGTH:
        raise _error(
            f"{label} is longer than {MAX_SCRIPT_NAME_LENGTH} characters: {value!r}",
            code,
            value=value,
        )
    if SCRIPT_IDENTIFIER.fullmatch(text) is None:
        raise _error(
            f"{label} must be a valid Papyrus identifier: {value!r}",
            code,
            value=value,
        )
    return text


def _normalize_script_name(value: Any, *, label: str = "Script name") -> tuple[str, str]:
    """Return (script class name, safe relative path without extension)."""
    if not isinstance(value, str):
        raise _error(f"{label} must be a string.", "invalid_script_name")
    if not value.strip():
        raise _error(f"{label} is empty.", "invalid_script_name")
    if value != value.strip():
        raise _error(
            f"{label} has leading or trailing whitespace: {value!r}",
            "invalid_script_name",
            value=value,
        )
    raw = value.replace("\\", "/")
    if raw.startswith("/") or ":" in raw or "\x00" in raw:
        raise _error(
            f"{label} must be a relative workspace script name without roots or traversal: {value!r}",
            "invalid_script_name",
            value=value,
        )
    lowered = raw.casefold()
    if lowered.endswith(".psc"):
        raw = raw[:-4]
    elif lowered.endswith(".pex"):
        raise _error(
            f"{label} must name a Papyrus source script, not a .pex file: {value!r}",
            "invalid_script_name",
            value=value,
        )
    parts = raw.split("/")
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise _error(
            f"{label} must not contain empty, '.', or '..' path segments: {value!r}",
            "invalid_script_name",
            value=value,
        )
    for part in parts:
        if any(ord(ch) < 32 for ch in part) or any(ch in '<>:"|?*' for ch in part):
            raise _error(
                f"{label} contains invalid characters: {value!r}",
                "invalid_script_name",
                value=value,
            )
    script_name = parts[-1]
    if SCRIPT_IDENTIFIER.fullmatch(script_name) is None or len(script_name) > MAX_SCRIPT_NAME_LENGTH:
        raise _error(
            f"{label} basename must be a valid Papyrus identifier: {value!r}",
            "invalid_script_name",
            value=value,
        )
    for folder in parts[:-1]:
        if (
            SCRIPT_FOLDER_SEGMENT.fullmatch(folder) is None
            or len(folder) > MAX_SCRIPT_NAME_LENGTH
        ):
            raise _error(
                f"{label} folder segment is not valid: {folder!r}",
                "invalid_script_name",
                value=value,
            )
    relative = "/".join(parts)
    if len(relative) > 240:
        raise _error(
            f"{label} is too long: {value!r}",
            "invalid_script_name",
            value=value,
        )
    return script_name, relative


def _normalize_extends(value: Any, *, label: str = "Script extends") -> str:
    if not isinstance(value, str) or not value.strip():
        raise _error(f"{label} must be a nonempty identifier.", "invalid_script_extends")
    text = value.strip()
    if SCRIPT_IDENTIFIER.fullmatch(text) is None:
        raise _error(
            f"{label} must be a valid Papyrus identifier: {value!r}",
            "invalid_script_extends",
            value=value,
        )
    return text


def render_script_source(script_name: str, extends: str = DEFAULT_SCRIPT_EXTENDS) -> str:
    """Return a minimal valid Papyrus source file for a new script."""
    return (
        f"ScriptName {script_name} extends {extends}\n"
        "\n"
        "; Add properties, functions, and events below.\n"
    )


def validate_script_source(
    source: Any,
    *,
    script_name: str,
    extends: str | None = None,
    require_extends: bool = True,
) -> dict[str, Any]:
    """Validate Papyrus source text against the expected script name and parent."""
    if not isinstance(source, str):
        raise _error("Script source must be a string.", "invalid_script_source")
    if "\x00" in source:
        raise _error(
            "Script source must not contain NUL characters.",
            "invalid_script_source",
            scriptName=script_name,
        )
    if len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise _error(
            f"Script source is larger than {MAX_SOURCE_BYTES} bytes.",
            "invalid_script_source",
            scriptName=script_name,
        )
    if not source.strip():
        raise _error(
            "Script source is empty.",
            "invalid_script_source",
            scriptName=script_name,
        )
    match = SCRIPT_DECLARATION.search(source)
    if match is None:
        raise _error(
            f"Script source is missing a ScriptName declaration for {script_name!r}.",
            "invalid_script_source",
            scriptName=script_name,
        )
    declared_name = match.group(1)
    if declared_name.casefold() != script_name.casefold():
        raise _error(
            f"Script source declares {declared_name!r}, expected {script_name!r}.",
            "invalid_script_source",
            scriptName=script_name,
            declaredName=declared_name,
        )
    declared_extends = match.group(2)
    if extends is not None:
        expected_extends = _normalize_extends(extends)
        if declared_extends is None:
            raise _error(
                f"Script source declaration is missing 'extends {expected_extends}'.",
                "invalid_script_source",
                scriptName=script_name,
                expectedExtends=expected_extends,
            )
        if declared_extends.casefold() != expected_extends.casefold():
            raise _error(
                f"Script source extends {declared_extends!r}, expected {expected_extends!r}.",
                "script_extends_mismatch",
                scriptName=script_name,
                declaredExtends=declared_extends,
                expectedExtends=expected_extends,
            )
    if declared_extends is None and require_extends:
        raise _error(
            "Script source declaration must include 'extends <ParentScript>'.",
            "invalid_script_source",
            scriptName=script_name,
        )
    return {
        "ok": True,
        "scriptName": script_name,
        "declaredName": declared_name,
        "extends": declared_extends,
        "lineCount": len(source.splitlines()),
    }


def _find_child_dir(parent: Path, name: str) -> Path | None:
    """Find a child directory by exact name, then case-insensitively."""
    if not parent.is_dir():
        return None
    exact = parent / name
    if exact.is_dir():
        return exact
    wanted = name.casefold()
    try:
        for child in parent.iterdir():
            if child.is_dir() and child.name.casefold() == wanted:
                return child
    except OSError:
        return None
    return None


def _resolve_case_path(base: Path, parts: tuple[str, ...]) -> Path | None:
    current = base
    for part in parts:
        if not current.is_dir():
            return None
        exact = current / part
        if exact.exists():
            current = exact
            continue
        wanted = part.casefold()
        try:
            match = next(
                (
                    child
                    for child in current.iterdir()
                    if child.name.casefold() == wanted
                ),
                None,
            )
        except OSError:
            return None
        if match is None:
            return None
        current = match
    return current


def _resolve_bundle_root(
    *,
    plugin: str | Path | None,
    bundle_dir: str | Path | None,
    output_dir: str | Path | None,
    workspace: str | Path | None,
) -> Path:
    selected = bundle_dir if bundle_dir is not None else output_dir
    if selected is not None and str(selected).strip():
        path = resolve_target_path(selected, workspace=workspace)
        if path.exists() and not path.is_dir():
            raise _error(
                f"Script bundle path is not a directory: {path}",
                "invalid_bundle_dir",
                bundleDir=str(path),
            )
        return path
    if plugin is not None and str(plugin).strip():
        plugin_path = resolve_target_path(plugin, workspace=workspace)
        if plugin_path.exists() and plugin_path.is_dir():
            return plugin_path
        return plugin_path.parent
    return workspace_dir(workspace)


def _first_script_input(*values: Any) -> Any:
    provided = [value for value in values if value is not None]
    if not provided:
        raise _error("Script name is required.", "invalid_script_name")
    first = provided[0]
    for value in provided[1:]:
        if str(value).strip() != str(first).strip():
            raise _error(
                "Script was provided more than once with different values.",
                "invalid_script_name",
            )
    if not str(first).strip():
        raise _error("Script name is required.", "invalid_script_name")
    return first


def _target_file_stamp(path: Path) -> dict[str, Any] | None:
    if path.exists() and not path.is_file():
        raise _error(
            f"Script target path is not a file: {path}",
            "invalid_target",
            targetPath=str(path),
        )
    return file_stamp(path)


def script_create(
    script: str | Path | None = None,
    *,
    name: str | Path | None = None,
    script_name: str | Path | None = None,
    extends: str | None = None,
    source: str | None = None,
    plugin: str | Path | None = None,
    bundle_dir: str | Path | None = None,
    output_dir: str | Path | None = None,
    overwrite: bool = False,
    apply: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Preview or create a validated Papyrus ``.psc`` file in the workspace bundle.

    ``script`` is a script name such as ``MyQuestScript`` (optionally with a
    leading relative subfolder or a ``.psc`` suffix). When ``source`` is
    omitted, a minimal source file is generated with ``extends`` (default
    ``Quest``). When ``source`` is given, its ``ScriptName`` and ``extends``
    declarations are validated against the requested values. No workspace file
    is written unless ``apply=True``.
    """
    if not isinstance(overwrite, bool):
        raise _error("overwrite must be true or false.", "invalid_overwrite")
    if not isinstance(apply, bool):
        raise _error("apply must be true or false.", "invalid_apply")

    raw_name = _first_script_input(script, name, script_name)
    resolved_name, relative = _normalize_script_name(raw_name)
    bundle_root = _resolve_bundle_root(
        plugin=plugin,
        bundle_dir=bundle_dir,
        output_dir=output_dir,
        workspace=workspace,
    )
    if source is None:
        normalized_extends = (
            _normalize_extends(extends)
            if extends is not None
            else DEFAULT_SCRIPT_EXTENDS
        )
        source_text = render_script_source(resolved_name, normalized_extends)
    else:
        normalized_extends = (
            _normalize_extends(extends) if extends is not None else None
        )
        source_text = source
    source_info = validate_script_source(
        source_text,
        script_name=resolved_name,
        extends=normalized_extends,
        require_extends=True,
    )
    extends_value = source_info["extends"]

    source_relative = f"Scripts/Source/{relative}.psc"
    pex_relative = f"Scripts/{relative}.pex"
    source_path = bundle_root / Path(source_relative)
    pex_path = bundle_root / Path(pex_relative)
    existing_stamp = _target_file_stamp(source_path)
    if existing_stamp is not None and not overwrite:
        raise _error(
            f"Script source already exists: {source_path}. Pass overwrite=True to replace it; a backup is kept on apply.",
            "target_exists",
            targetPath=str(source_path),
            existingSha256=existing_stamp.get("sha256"),
        )

    data = source_text.encode("utf-8")
    result = submit_edit(
        source_path,
        draft_bytes=data,
        operations=[
            {
                "op": "create_script",
                "scriptName": resolved_name,
                "extends": extends_value,
                "relativeSourcePath": source_relative,
            }
        ],
        metadata={
            "script": {
                "scriptName": resolved_name,
                "extends": extends_value,
                "bundleDir": str(bundle_root),
                "relativeSourcePath": source_relative,
                "relativePexPath": pex_relative,
                "overwrite": overwrite,
                "existedBefore": existing_stamp is not None,
            }
        },
        apply=apply,
        home=home,
        workspace=workspace,
    )
    result.update(
        {
            "scriptName": resolved_name,
            "script": resolved_name,
            "extends": extends_value,
            "bundleDir": str(bundle_root),
            "sourcePath": str(source_path),
            "scriptPath": str(source_path),
            "outputPath": str(source_path),
            "relativeSourcePath": source_relative,
            "relativeOutputPath": source_relative,
            "pexPath": str(pex_path),
            "relativePexPath": pex_relative,
            "sourceValidation": source_info,
            "overwrite": overwrite,
            "existedBefore": existing_stamp is not None,
            "bytes": len(data),
            "sha256": sha256_bytes(data),
        }
    )
    return result


def _resolve_compiler_path(value: str | Path, *, label: str, workspace: str | Path | None) -> Path:
    raw = str(value).strip().strip('"')
    if not raw:
        raise _error(f"{label} is empty.", "invalid_path")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = resolve_target_path(raw, workspace=workspace)
    return path.resolve()


def _compiler_candidates(folder: Path) -> list[Path]:
    names = ["PapyrusCompiler.exe", "PapyrusCompiler", "papyruscompiler.exe"]
    if os.name != "nt":
        names = ["PapyrusCompiler", "PapyrusCompiler.exe"]
    candidates: list[Path] = []
    for name in names:
        candidates.append(folder / name)
    for sub in ("Papyrus Compiler", "PapyrusCompiler"):
        for name in names:
            candidates.append(folder / sub / name)
    return candidates


def find_papyrus_compiler(
    *,
    compiler_path: str | Path | None = None,
    game_dir: str | Path | None = None,
    data_dir: str | Path | None = None,
    workspace: str | Path | None = None,
) -> Path:
    """Find the configured Papyrus compiler executable."""
    searched: list[str] = []
    if compiler_path is not None and str(compiler_path).strip():
        explicit = _resolve_compiler_path(
            compiler_path, label="compiler_path", workspace=workspace
        )
        if explicit.is_file():
            return explicit
        if explicit.is_dir():
            for candidate in _compiler_candidates(explicit):
                searched.append(str(candidate))
                if candidate.is_file():
                    return candidate.resolve()
            raise _error(
                f"Papyrus compiler was not found in {explicit}.",
                "compiler_not_found",
                compilerPath=str(explicit),
                searched=searched,
            )
        raise _error(
            f"Papyrus compiler does not exist: {explicit}",
            "compiler_not_found",
            compilerPath=str(explicit),
            searched=[str(explicit)],
        )

    cfg = config.Config.load()
    game_value = game_dir if game_dir is not None else cfg.game_dir
    data_value = data_dir if data_dir is not None else cfg.data_dir
    game_path = Path(str(game_value)).expanduser() if game_value else None
    data_path = Path(str(data_value)).expanduser() if data_value else None
    if game_path is None and data_path is not None:
        if data_path.name.casefold() == "data":
            game_path = data_path.parent
        elif (data_path / "Data").is_dir():
            game_path = data_path
    if data_path is None and game_path is not None:
        candidate_data = game_path / "Data"
        if candidate_data.is_dir():
            data_path = candidate_data

    roots: list[Path] = []
    for root in (game_path, data_path.parent if data_path is not None else None):
        if root is not None:
            resolved = root.expanduser().resolve()
            if resolved not in roots:
                roots.append(resolved)
    for root in roots:
        for candidate in _compiler_candidates(root):
            searched.append(str(candidate))
            if candidate.is_file():
                return candidate.resolve()
    for name in ("PapyrusCompiler.exe", "PapyrusCompiler"):
        found = shutil.which(name)
        if found:
            return Path(found).resolve()
        searched.append(f"PATH:{name}")
    raise _error(
        "Papyrus compiler not found. Configure the Skyrim game folder or pass compiler_path.",
        "compiler_not_found",
        searched=searched,
        gameDir=str(game_path) if game_path else None,
        dataDir=str(data_path) if data_path else None,
    )


def _resolve_data_dir(
    data_dir: str | Path | None,
    game_dir: str | Path | None,
    *,
    explicit: bool = False,
) -> tuple[Path | None, Path | None]:
    cfg = config.Config.load()
    game_value = game_dir if game_dir is not None else cfg.game_dir
    data_value = data_dir if data_dir is not None else cfg.data_dir
    game_path = Path(str(game_value)).expanduser() if game_value else None
    data_path = Path(str(data_value)).expanduser() if data_value else None
    if game_path is None and data_path is not None:
        if data_path.name.casefold() == "data":
            game_path = data_path.parent
        elif (data_path / "Data").is_dir():
            game_path = data_path
    if data_path is None and game_path is not None:
        candidate = game_path / "Data"
        if candidate.is_dir():
            data_path = candidate
    if data_path is not None:
        if data_path.is_dir():
            data_path = data_path.resolve()
        elif explicit:
            raise _error(
                f"Configured Data folder does not exist: {data_path}",
                "data_dir_not_found",
                dataDir=str(data_path),
            )
        else:
            data_path = None
    if game_path is not None:
        if game_path.is_dir():
            game_path = game_path.resolve()
        else:
            game_path = None
    return game_path, data_path


def _resolve_flags_file(
    flags_file: str | Path | None,
    flags: str | Path | None,
    *,
    data_path: Path | None,
    game_path: Path | None,
    workspace: str | Path | None,
) -> Path | None:
    bases: list[Path] = []
    for base in (data_path, game_path / "Data" if game_path is not None else None):
        if base is not None and base not in bases:
            bases.append(base)
    selected = flags_file if flags_file is not None else flags
    if flags_file is not None and flags is not None:
        left = _resolve_compiler_path(flags_file, label="flags_file", workspace=workspace)
        right = _resolve_compiler_path(flags, label="flags", workspace=workspace)
        if left != right:
            raise _error(
                "flags and flags_file were both provided with different values.",
                "invalid_flags",
            )
        explicit = left
    else:
        explicit = (
            _resolve_compiler_path(selected, label="flags_file", workspace=workspace)
            if selected is not None and str(selected).strip()
            else None
        )
    if explicit is not None:
        if explicit.is_file():
            return explicit
        raw_selected = str(selected or "").strip().strip('"')
        if raw_selected and Path(raw_selected).name == raw_selected:
            for base in bases:
                for source_parts in (
                    ("source", "scripts"),
                    ("Source", "Scripts"),
                    ("Scripts", "Source"),
                ):
                    folder = _resolve_case_path(base, source_parts)
                    if folder is None or not folder.is_dir():
                        continue
                    candidate = _resolve_case_path(folder, (raw_selected,))
                    if candidate is not None and candidate.is_file():
                        return candidate.resolve()
        raise _error(
            f"Papyrus flags file not found: {explicit}",
            "flags_file_not_found",
            flagsFile=str(explicit),
        )
    for base in bases:
        for parts in (
            ("source", "scripts", SCRIPT_FLAGS_NAME),
            ("Source", "Scripts", SCRIPT_FLAGS_NAME),
            ("Scripts", "Source", SCRIPT_FLAGS_NAME),
        ):
            candidate = _resolve_case_path(base, parts)
            if candidate is not None and candidate.is_file():
                return candidate.resolve()
    return None


def _resolve_import_paths(
    explicit: Any,
    *,
    data_path: Path | None,
    source_root: Path | None,
    target_source: Path | None,
    workspace: str | Path | None,
) -> list[Path]:
    """Return Papyrus import folders in first-match precedence order.

    The Papyrus compiler accepts one semicolon-separated ``-i=`` value and
    searches its folders in the listed order. Default imports therefore put
    workspace sources first, then loose ``Data/Scripts/Source`` sources, then
    the vanilla ``Data/source/scripts`` tree.
    """
    paths: list[Path] = []
    seen: set[str] = set()

    def add(path: Path, *, require_exists: bool = True) -> None:
        resolved = path.expanduser().resolve() if path.is_absolute() else resolve_target_path(path, workspace=workspace)
        if require_exists and not resolved.is_dir():
            raise _error(
                f"Papyrus import path does not exist or is not a folder: {resolved}",
                "import_path_not_found",
                importPath=str(resolved),
            )
        if ";" in str(resolved):
            raise _error(
                f"Papyrus import path cannot contain a semicolon: {resolved}",
                "invalid_import_paths",
                importPath=str(resolved),
            )
        key = str(resolved).casefold() if os.name == "nt" else str(resolved)
        if key not in seen:
            seen.add(key)
            paths.append(resolved)

    if explicit is not None:
        if isinstance(explicit, (str, Path)):
            raw_items: list[Any] = [explicit]
        elif isinstance(explicit, (list, tuple)):
            raw_items = list(explicit)
        else:
            raise _error(
                "import_paths must be a list of folder paths.",
                "invalid_import_paths",
            )
        if not raw_items:
            return []
        for item in raw_items:
            if not isinstance(item, (str, Path)) or not str(item).strip():
                raise _error(
                    "Each import path must be a nonempty path string.",
                    "invalid_import_paths",
                )
            add(Path(str(item).strip().strip('"')), require_exists=True)
        return paths

    if source_root is not None and source_root.is_dir():
        add(source_root)
    if data_path is not None:
        for parts in (
            ("Scripts", "Source"),
            ("source", "scripts"),
            ("Source", "Scripts"),
        ):
            candidate = _resolve_case_path(data_path, parts)
            if candidate is not None and candidate.is_dir():
                add(candidate)
    return paths


def _decorate_command(compiler: Path) -> list[str]:
    if compiler.suffix.casefold() == ".py":
        return [sys.executable, str(compiler)]
    return [str(compiler)]


def _decode_output(data: bytes | str | None) -> str:
    if not data:
        return ""
    if isinstance(data, str):
        return data
    for encoding in ("utf-8", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _compiler_error_lines(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        lowered = line.casefold()
        if (
            "error" in lowered
            or "failed" in lowered
            or "unable to" in lowered
            or "cannot" in lowered
            or re.search(r"\(\d+,\d+\)", line)
        ):
            lines.append(line)
    return lines


def _resolve_compile_source(
    script: str | Path,
    *,
    plugin: str | Path | None,
    bundle_dir: str | Path | None,
    output_dir: str | Path | None,
    workspace: str | Path | None,
) -> tuple[Path, Path, Path, Path, str, str]:
    """Return (bundle_root, source_root, source_path, output_path, script_name, relative)."""
    text = str(script)
    candidate_path: Path | None = None
    if text.strip() and ("/" in text or "\\" in text or text.casefold().endswith(".psc")):
        path = Path(text).expanduser()
        if not path.is_absolute():
            root = workspace_dir(workspace)
            maybe = (root / path).resolve()
            if maybe.is_relative_to(root) and maybe.is_file():
                candidate_path = maybe
            else:
                try:
                    resolved = resolve_target_path(text, workspace=workspace)
                except EditingError:
                    resolved = None
                if resolved is not None and resolved.is_file():
                    candidate_path = resolved
        elif path.is_file():
            candidate_path = path.resolve()

    if candidate_path is not None:
        if candidate_path.suffix.casefold() != ".psc":
            raise _error(
                f"Compile source must be a .psc file: {candidate_path}",
                "invalid_script_name",
                sourcePath=str(candidate_path),
            )
        source_path = candidate_path
        source_root = source_path.parent
        bundle_root: Path | None = None
        if (
            source_root.name.casefold() == "source"
            and source_root.parent.name.casefold() == "scripts"
        ):
            bundle_root = source_root.parent.parent
            rel_path = source_path.relative_to(source_root)
            relative = rel_path.with_suffix("").as_posix()
            script_name = source_path.stem
        else:
            script_name, relative = _normalize_script_name(source_path.name)
            bundle_root = _resolve_bundle_root(
                plugin=plugin,
                bundle_dir=bundle_dir,
                output_dir=output_dir,
                workspace=workspace,
            )
        output_path = bundle_root / "Scripts" / Path(f"{relative}.pex")
        return bundle_root, source_root, source_path, output_path, script_name, relative

    script_name, relative = _normalize_script_name(text)
    bundle_root = _resolve_bundle_root(
        plugin=plugin,
        bundle_dir=bundle_dir,
        output_dir=output_dir,
        workspace=workspace,
    )
    source_root = bundle_root / "Scripts" / "Source"
    source_path = source_root / Path(f"{relative}.psc")
    output_path = bundle_root / "Scripts" / Path(f"{relative}.pex")
    return bundle_root, source_root, source_path, output_path, script_name, relative


def script_compile(
    script: str | Path | None = None,
    *,
    name: str | Path | None = None,
    script_name: str | Path | None = None,
    plugin: str | Path | None = None,
    bundle_dir: str | Path | None = None,
    output_dir: str | Path | None = None,
    compiler_path: str | Path | None = None,
    compiler: str | Path | None = None,
    flags_file: str | Path | None = None,
    flags: str | Path | None = None,
    import_paths: list[str | Path] | None = None,
    game_dir: str | Path | None = None,
    data_dir: str | Path | None = None,
    timeout: float = COMPILE_TIMEOUT_SECONDS,
    apply: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Compile one workspace Papyrus source with the local Papyrus compiler.

    The compiler is invoked with ``subprocess`` and no shell, using ``-f=`` for
    the flags file, one ``-i=`` argument with semicolon-separated import
    folders in first-match precedence order (workspace ``Scripts/Source``,
    ``Data/Scripts/Source``, then ``Data/source/scripts`` when present), and
    ``-o=<temporary output folder>``. Explicit ``import_paths`` replace the
    default folders and keep the caller's order. The produced ``.pex`` is
    parsed before it is staged. The default is a pending plan with no workspace
    write; pass ``apply=True`` to publish the compiled ``.pex`` atomically. On
    any compiler or validation failure, no ``.pex`` is published and an
    existing workspace target stays unchanged.
    """
    if not isinstance(apply, bool):
        raise _error("apply must be true or false.", "invalid_apply")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise _error("timeout must be a positive number of seconds.", "invalid_timeout")
    if compiler_path is not None and compiler is not None:
        if str(compiler_path).strip() != str(compiler).strip():
            raise _error(
                "compiler and compiler_path were both provided with different values.",
                "invalid_path",
            )
    if compiler_path is None and compiler is not None:
        compiler_path = compiler

    raw_script = _first_script_input(script, name, script_name)
    bundle_root, source_root, source_path, output_path, script_name, relative = (
        _resolve_compile_source(
            raw_script,
            plugin=plugin,
            bundle_dir=bundle_dir,
            output_dir=output_dir,
            workspace=workspace,
        )
    )
    if not source_path.is_file():
        raise _error(
            f"Script source not found: {source_path}",
            "script_source_not_found",
            sourcePath=str(source_path),
            scriptName=script_name,
        )
    try:
        source_text = source_path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        source_text = source_path.read_bytes().decode("cp1252", "replace")
    source_info = validate_script_source(
        source_text,
        script_name=script_name,
        extends=None,
        require_extends=False,
    )

    game_path, data_path = _resolve_data_dir(
        data_dir, game_dir, explicit=data_dir is not None
    )
    compiler = find_papyrus_compiler(
        compiler_path=compiler_path,
        game_dir=game_path,
        data_dir=data_path,
        workspace=workspace,
    )
    flags_path = _resolve_flags_file(
        flags_file,
        flags,
        data_path=data_path,
        game_path=game_path,
        workspace=workspace,
    )
    resolved_imports = _resolve_import_paths(
        import_paths,
        data_path=data_path,
        source_root=source_root,
        target_source=source_path,
        workspace=workspace,
    )
    resolved_import_strings = [str(item) for item in resolved_imports]
    import_argument = ";".join(resolved_import_strings) if resolved_import_strings else None
    relative_source = source_path.relative_to(source_root).as_posix()
    cwd = source_root if source_root.is_dir() else source_path.parent
    source_argument = relative_source

    command = _decorate_command(compiler)
    command.append(source_argument)
    if flags_path is not None:
        command.append(f"-f={flags_path}")
    if import_argument is not None:
        command.append(f"-i={import_argument}")

    stdout = ""
    stderr = ""
    returncode: int | None = None
    with tempfile.TemporaryDirectory(prefix="skyrim-mcp-compile-") as temp_folder:
        temp_output = Path(temp_folder)
        command.append(f"-o={temp_output}")
        try:
            completed = subprocess.run(
                command,
                cwd=str(cwd),
                capture_output=True,
                shell=False,
                timeout=float(timeout),
                check=False,
            )
            returncode = int(completed.returncode)
            stdout = _decode_output(completed.stdout)
            stderr = _decode_output(completed.stderr)
        except subprocess.TimeoutExpired as exc:
            stdout = _decode_output(exc.stdout)
            stderr = _decode_output(exc.stderr)
            output = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
            raise _error(
                f"Papyrus compiler timed out after {timeout} seconds for {script_name}.",
                "compile_failed",
                sourcePath=str(source_path),
                scriptName=script_name,
                compilerPath=str(compiler),
                importPaths=resolved_import_strings,
                importPathArgument=import_argument,
                command=command,
                returncode=returncode,
                stdout=stdout,
                stderr=stderr,
                compilerOutput=output,
                errors=_compiler_error_lines(output),
            ) from exc
        except OSError as exc:
            raise _error(
                f"Could not start Papyrus compiler {compiler}: {type(exc).__name__}: {exc}",
                "compile_failed",
                sourcePath=str(source_path),
                scriptName=script_name,
                compilerPath=str(compiler),
                importPaths=resolved_import_strings,
                importPathArgument=import_argument,
                command=command,
                returncode=returncode,
                stdout=stdout,
                stderr=stderr,
                compilerOutput="",
                errors=[],
            ) from exc

        output = "\n".join(
            part for part in (stdout.strip(), stderr.strip()) if part
        )
        if returncode != 0:
            raise _error(
                f"Papyrus compilation failed for {script_name} (exit code {returncode}).",
                "compile_failed",
                sourcePath=str(source_path),
                scriptName=script_name,
                compilerPath=str(compiler),
                importPaths=resolved_import_strings,
                importPathArgument=import_argument,
                command=command,
                returncode=returncode,
                stdout=stdout,
                stderr=stderr,
                compilerOutput=output,
                errors=_compiler_error_lines(output),
            )

        produced: list[Path] = []
        try:
            produced = sorted(
                item
                for item in temp_output.rglob("*")
                if item.is_file() and item.suffix.casefold() == ".pex"
            )
        except OSError:
            produced = []
        matching = [
            item for item in produced if item.stem.casefold() == script_name.casefold()
        ]
        if matching:
            produced_pex = matching[0]
        elif len(produced) == 1:
            produced_pex = produced[0]
        else:
            raise _error(
                f"Papyrus compiler did not produce a .pex file for {script_name}.",
                "compile_failed",
                sourcePath=str(source_path),
                scriptName=script_name,
                compilerPath=str(compiler),
                importPaths=resolved_import_strings,
                importPathArgument=import_argument,
                command=command,
                returncode=returncode,
                stdout=stdout,
                stderr=stderr,
                compilerOutput=output,
                errors=_compiler_error_lines(output),
                producedFiles=[item.name for item in produced],
            )
        pex_bytes = produced_pex.read_bytes()

    try:
        parsed = parse_pex(pex_bytes)
    except (PexError, ValueError) as exc:
        raise _error(
            f"Compiled .pex for {script_name} could not be parsed: {exc}",
            "compile_failed",
            sourcePath=str(source_path),
            scriptName=script_name,
            compilerPath=str(compiler),
            importPaths=resolved_import_strings,
            importPathArgument=import_argument,
            command=command,
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            compilerOutput=output,
            errors=_compiler_error_lines(output),
            pexError=str(exc),
        ) from exc
    objects = parsed.get("objects") or []
    pex_summary: dict[str, Any] = {
        "size": len(pex_bytes),
        "sha256": sha256_bytes(pex_bytes),
        "objectCount": len(objects),
        "format": parsed.get("format"),
    }
    if objects:
        first = objects[0]
        pex_summary.update(
            {
                "scriptName": first.get("name"),
                "parent": first.get("parent"),
                "functionCount": len(first.get("functions") or []),
                "propertyCount": len(first.get("properties") or []),
                "variableCount": len(first.get("variables") or []),
            }
        )

    compile_info = {
        "compilerPath": str(compiler),
        "flagsFile": str(flags_path) if flags_path is not None else None,
        "importPaths": resolved_import_strings,
        "importPathArgument": import_argument,
        "command": command,
        "returncode": returncode,
        "stdout": stdout,
        "stderr": stderr,
        "output": output,
        "errors": _compiler_error_lines(output),
    }

    result = submit_edit(
        output_path,
        draft_bytes=pex_bytes,
        operations=[
            {
                "op": "compile_script",
                "scriptName": script_name,
                "sourcePath": str(source_path),
                "compilerPath": str(compiler),
                "relativePexPath": f"Scripts/{relative}.pex",
            }
        ],
        metadata={
            "scriptCompile": {
                "scriptName": script_name,
                "extends": source_info.get("extends"),
                "bundleDir": str(bundle_root),
                "sourcePath": str(source_path),
                "relativeSourcePath": f"Scripts/Source/{relative}.psc",
                "relativePexPath": f"Scripts/{relative}.pex",
                "compiler": compile_info,
                "pex": pex_summary,
            }
        },
        apply=apply,
        home=home,
        workspace=workspace,
    )
    result.update(
        {
            "scriptName": script_name,
            "script": script_name,
            "extends": source_info.get("extends"),
            "bundleDir": str(bundle_root),
            "sourcePath": str(source_path),
            "outputPath": str(output_path),
            "pexPath": str(output_path),
            "compiledPath": str(output_path),
            "relativeSourcePath": f"Scripts/Source/{relative}.psc",
            "relativeOutputPath": f"Scripts/{relative}.pex",
            "relativePexPath": f"Scripts/{relative}.pex",
            "compilerPath": str(compiler),
            "flagsFile": str(flags_path) if flags_path is not None else None,
            "importPaths": resolved_import_strings,
            "importPathArgument": import_argument,
            "command": command,
            "returncode": returncode,
            "stdout": stdout,
            "stderr": stderr,
            "compilerOutput": output,
            "errors": _compiler_error_lines(output),
            "pex": pex_summary,
            "compiled": True,
            "compiler": compile_info,
            "sourceValidation": source_info,
        }
    )
    return result


def _validate_relative_bundle_name(relative: str, label: str) -> None:
    if not relative or relative.startswith("/") or "\\" in relative or ":" in relative:
        raise _error(
            f"{label} path is unsafe: {relative!r}",
            "invalid_script_bundle",
            path=relative,
        )
    if "\x00" in relative or any(ord(ch) < 32 for ch in relative):
        raise _error(
            f"{label} path contains control characters: {relative!r}",
            "invalid_script_bundle",
            path=relative,
        )
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _error(
            f"{label} path contains traversal segments: {relative!r}",
            "invalid_script_bundle",
            path=relative,
        )
    for part in parts:
        if any(ch in '<>:"|?*' for ch in part) or part.endswith((" ", ".")):
            raise _error(
                f"{label} path contains an invalid file name: {relative!r}",
                "invalid_script_bundle",
                path=relative,
            )


def collect_script_bundle(
    bundle_root: str | Path,
    *,
    allow_stale: bool = False,
) -> dict[str, Any]:
    """Collect and validate the sibling ``Scripts`` bundle for installation.

    Compiled ``.pex`` files outside ``Scripts/Source`` map to
    ``Scripts/<relative>.pex`` in Data. Source ``.psc`` files under
    ``Scripts/Source`` map to ``Scripts/Source/<relative>.psc``. Paths are
    validated and compiled files are parsed with the PEX reader before any
    installation write happens.
    """
    root = Path(bundle_root)
    scripts_dir = _find_child_dir(root, "Scripts")
    if scripts_dir is None or not scripts_dir.is_dir():
        return {
            "sourceDir": None,
            "sourceRoot": None,
            "files": [],
            "stale": [],
            "warnings": [],
            "validation": validation_result([]),
        }
    source_dir = _find_child_dir(scripts_dir, "Source")
    findings: list[dict[str, Any]] = []
    warnings: list[str] = []
    entries: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []

    try:
        children = sorted(scripts_dir.rglob("*"), key=lambda item: item.as_posix().casefold())
    except OSError as exc:
        findings.append(
            {
                "severity": "error",
                "kind": "invalid_script_bundle",
                "message": f"Could not read script bundle {scripts_dir}: {exc}",
                "path": str(scripts_dir),
            }
        )
        children = []

    for path in children:
        if not path.is_file():
            continue
        if path.is_symlink():
            findings.append(
                {
                    "severity": "error",
                    "kind": "invalid_script_bundle",
                    "message": f"Script bundle symlinks are not allowed: {path}",
                    "path": str(path),
                }
            )
            continue
        try:
            resolved = path.resolve()
            resolved.relative_to(scripts_dir.resolve())
        except (OSError, ValueError):
            findings.append(
                {
                    "severity": "error",
                    "kind": "invalid_script_bundle",
                    "message": f"Script path escapes the script bundle: {path}",
                    "path": str(path),
                }
            )
            continue
        is_source = False
        if source_dir is not None:
            try:
                is_source = path.resolve().is_relative_to(source_dir.resolve())
            except OSError:
                is_source = False
        suffix = path.suffix.casefold()
        if is_source:
            if suffix != ".psc":
                continue
            rel_inside = path.relative_to(source_dir).as_posix()
            role = "source"
            relative_path = f"Scripts/Source/{rel_inside}"
            script_stem = path.stem
        else:
            if suffix != ".pex":
                continue
            rel_inside = path.relative_to(scripts_dir).as_posix()
            role = "compiled"
            relative_path = f"Scripts/{rel_inside}"
            script_stem = path.stem
        try:
            _validate_relative_bundle_name(rel_inside, f"Script {role}")
        except ScriptError as exc:
            findings.append(
                {
                    "severity": "error",
                    "kind": "invalid_script_bundle",
                    "message": str(exc),
                    "path": rel_inside,
                }
            )
            continue
        if SCRIPT_IDENTIFIER.fullmatch(script_stem) is None:
            findings.append(
                {
                    "severity": "error",
                    "kind": "invalid_script_bundle",
                    "message": f"Script file name is not a valid Papyrus identifier: {path.name}",
                    "path": relative_path,
                }
            )
            continue
        try:
            data = path.read_bytes()
            stat = path.stat()
        except OSError as exc:
            findings.append(
                {
                    "severity": "error",
                    "kind": "invalid_script_bundle",
                    "message": f"Could not read script file {path}: {exc}",
                    "path": relative_path,
                }
            )
            continue
        entry: dict[str, Any] = {
            "sourcePath": str(resolved),
            "relativePath": relative_path,
            "role": role,
            "size": len(data),
            "sha256": sha256_bytes(data),
            "mtimeNs": stat.st_mtime_ns,
            "scriptName": script_stem,
            "data": data,
        }
        if role == "compiled":
            try:
                parsed = parse_pex(data)
            except (PexError, ValueError) as exc:
                findings.append(
                    {
                        "severity": "error",
                        "kind": "invalid_pex",
                        "message": f"Compiled script {relative_path} is not a valid PEX file: {exc}",
                        "path": relative_path,
                    }
                )
                entry["validation"] = {"ok": False, "error": str(exc)}
            else:
                objects = parsed.get("objects") or []
                first = objects[0] if objects else {}
                entry["validation"] = {
                    "ok": True,
                    "objectName": first.get("name"),
                    "parent": first.get("parent"),
                    "functionCount": len(first.get("functions") or []),
                }
                entry["parent"] = first.get("parent")
        else:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = data.decode("cp1252", "replace")
            source_ok = True
            if not text.strip() or "\x00" in text:
                source_ok = False
                findings.append(
                    {
                        "severity": "error",
                        "kind": "invalid_script_source",
                        "message": f"Script source {relative_path} is empty or contains NUL characters.",
                        "path": relative_path,
                    }
                )
            else:
                declaration = SCRIPT_DECLARATION.search(text)
                if declaration is None:
                    warnings.append(
                        f"Script source {relative_path} has no ScriptName declaration."
                    )
                elif declaration.group(1).casefold() != script_stem.casefold():
                    source_ok = False
                    findings.append(
                        {
                            "severity": "error",
                            "kind": "invalid_script_source",
                            "message": (
                                f"Script source {relative_path} declares {declaration.group(1)!r}, "
                                f"expected {script_stem!r}."
                            ),
                            "path": relative_path,
                        }
                    )
                elif declaration.group(2) is None:
                    warnings.append(
                        f"Script source {relative_path} has no extends declaration."
                    )
            entry["validation"] = {"ok": source_ok}
        entries.append(entry)

    source_entries = {entry["relativePath"].casefold(): entry for entry in entries if entry["role"] == "source"}
    compiled_entries = {entry["relativePath"].casefold(): entry for entry in entries if entry["role"] == "compiled"}
    for entry in entries:
        if entry["role"] != "compiled":
            continue
        rel_under = entry["relativePath"][len("Scripts/") :]
        source_rel = f"Scripts/Source/{rel_under[:-4]}.psc".casefold()
        source_entry = source_entries.get(source_rel)
        if source_entry is not None and source_entry["mtimeNs"] > entry["mtimeNs"]:
            stale_item = {
                "scriptName": entry["scriptName"],
                "sourcePath": source_entry["relativePath"],
                "compiledPath": entry["relativePath"],
                "message": (
                    f"Compiled script {entry['relativePath']} is older than "
                    f"source {source_entry['relativePath']}; compile again before install."
                ),
            }
            stale.append(stale_item)
            if not allow_stale:
                findings.append(
                    {
                        "severity": "error",
                        "kind": "stale_compiled_script",
                        "message": stale_item["message"],
                        "path": entry["relativePath"],
                    }
                )
    for entry in entries:
        if entry["role"] != "source":
            continue
        rel_under = entry["relativePath"][len("Scripts/Source/") :]
        compiled_rel = f"Scripts/{rel_under[:-4]}.pex".casefold()
        if compiled_rel not in compiled_entries:
            warnings.append(
                f"Script source {entry['relativePath']} has no compiled .pex in the bundle."
            )

    validation = validation_result(findings)
    validation["files"] = [
        {
            "path": entry["relativePath"],
            "role": entry["role"],
            "scriptName": entry["scriptName"],
            "size": entry["size"],
            "sha256": entry["sha256"],
            **({"validation": entry["validation"]} if "validation" in entry else {}),
        }
        for entry in entries
    ]
    entries.sort(key=lambda item: item["relativePath"].casefold())
    return {
        "sourceDir": str(scripts_dir),
        "sourceRoot": str(source_dir) if source_dir is not None else None,
        "files": entries,
        "stale": stale,
        "warnings": warnings,
        "validation": validation,
    }


def inspect_script_bundle(
    *,
    plugin: str | Path | None = None,
    bundle_dir: str | Path | None = None,
    output_dir: str | Path | None = None,
    script: str | Path | None = None,
    name: str | Path | None = None,
    script_name: str | Path | None = None,
    workspace: str | Path | None = None,
    allow_stale: bool = False,
) -> dict[str, Any]:
    """Inspect the workspace script bundle and report source/compiled status."""
    bundle_root = _resolve_bundle_root(
        plugin=plugin,
        bundle_dir=bundle_dir,
        output_dir=output_dir,
        workspace=workspace,
    )
    bundle = collect_script_bundle(bundle_root, allow_stale=allow_stale)
    selected = None
    if script is not None or name is not None or script_name is not None:
        raw = _first_script_input(script, name, script_name)
        script_name_value, relative = _normalize_script_name(raw)
        selected = relative
    result: dict[str, Any] = {
        "ok": True,
        "bundleDir": str(bundle_root),
        "scriptsDir": str(bundle_root / "Scripts"),
        "sourceDir": str(bundle_root / "Scripts" / "Source"),
        "scripts": [],
        "counts": {"compiled": 0, "sources": 0},
        "stale": bundle["stale"],
        "warnings": bundle["warnings"],
        "validation": bundle["validation"],
        "staleCompiled": bool(bundle["stale"]),
    }
    by_relative: dict[str, dict[str, Any]] = {}
    for entry in bundle["files"]:
        relative = entry["relativePath"]
        if relative.startswith("Scripts/Source/"):
            key = relative[len("Scripts/Source/") : -4].casefold()
        else:
            key = relative[len("Scripts/") : -4].casefold()
        item = by_relative.setdefault(
            key,
            {
                "scriptName": entry["scriptName"],
                "relativeName": relative[len("Scripts/Source/") : -4]
                if relative.startswith("Scripts/Source/")
                else relative[len("Scripts/") : -4],
                "sourcePath": None,
                "compiledPath": None,
                "relativeSourcePath": None,
                "relativePexPath": None,
                "sourceExists": False,
                "compiledExists": False,
                "stale": False,
                "validation": {},
            },
        )
        if entry["role"] == "source":
            item["sourcePath"] = entry["sourcePath"]
            item["relativeSourcePath"] = relative
            item["sourceExists"] = True
            item["validation"]["source"] = entry.get("validation")
        else:
            item["compiledPath"] = entry["sourcePath"]
            item["relativePexPath"] = relative
            item["compiledExists"] = True
            item["validation"]["compiled"] = entry.get("validation")
        if selected is not None and key != selected.casefold():
            continue
    for stale_item in bundle["stale"]:
        key = stale_item["compiledPath"][len("Scripts/") : -4].casefold()
        if key in by_relative:
            by_relative[key]["stale"] = True
    entries = [
        item for key, item in sorted(by_relative.items())
        if selected is None or key == selected.casefold()
    ]
    if selected is not None and not entries:
        raise _error(
            f"Script was not found in the bundle: {selected}",
            "script_not_found",
            script=selected,
            bundleDir=str(bundle_root),
        )
    result["scripts"] = entries
    for updated in bundle["files"]:
        if updated["role"] == "compiled":
            result["counts"]["compiled"] += 1
        else:
            result["counts"]["sources"] += 1
    if selected is not None:
        result["counts"] = {
            "compiled": sum(1 for item in entries if item["compiledExists"]),
            "sources": sum(1 for item in entries if item["sourceExists"]),
        }
    return result


# Convenience aliases shared with plugin authoring naming.
create_script = script_create
compile_script = script_compile


__all__ = [
    "COMPILE_TIMEOUT_SECONDS",
    "DEFAULT_SCRIPT_EXTENDS",
    "SCRIPT_FLAGS_NAME",
    "ScriptError",
    "collect_script_bundle",
    "compile_script",
    "create_script",
    "find_papyrus_compiler",
    "inspect_script_bundle",
    "render_script_source",
    "script_compile",
    "script_create",
    "validate_script_source",
]
