"""Localized and inline string editing built on bethkit and the editing core."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from ..ids import hex32
from .errors import EditingError, StaleFileError, ValidationFailedError
from .paths import (
    EDIT_LOCK,
    file_stamp,
    resolve_target_path,
    sha256_bytes,
    stamps_equal,
    workspace_dir,
)
from .plugins import OFFICIAL_MASTERS, inspect_plugin_bytes
from .service import apply_plan, create_plan, update_plan
from .store import (
    create_backup,
    plan_dir,
    record_history_event,
    save_backup_meta,
    utc_now,
)
from .validation import PLUGIN_SUFFIXES, validation_result

MANIFEST_FILENAME = "manifest.json"
MANIFEST_FORMAT_VERSION = 1
STRING_TABLE_EXTENSIONS = {
    "STRINGS": "STRINGS",
    "DL_STRINGS": "DLSTRINGS",
    "IL_STRINGS": "ILSTRINGS",
}
TABLE_SUFFIXES = (".strings", ".dlstrings", ".ilstrings")
LANGUAGE_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
MAX_SHARED_REFERENCES = 200
INLINE_ENCODINGS = ("utf-8", "windows-1252", "cp1252")


class StringEditError(EditingError):
    """Structured error for string edit validation or application."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_string_edit",
        **details: Any,
    ) -> None:
        super().__init__(message, **details)
        self.code = code


def _error(message: str, code: str, **details: Any) -> StringEditError:
    return StringEditError(message, code=code, **details)


def _short_error(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    return text[:320] if text else type(exc).__name__


def _normalize_language(language: Any) -> str:
    if not isinstance(language, str) or not language.strip():
        raise _error(
            "language must be a nonempty string such as english.",
            "invalid_language",
        )
    value = language.strip()
    if LANGUAGE_PATTERN.fullmatch(value) is None:
        raise _error(
            f"Invalid language {language!r}. Use letters, digits, '_' or '-'.",
            "invalid_language",
            language=language,
        )
    return value.lower()


def _normalize_inline_encoding(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _error(
            "inline_encoding must be utf-8 or windows-1252.",
            "invalid_inline_encoding",
        )
    text = value.strip()
    if text.lower() not in INLINE_ENCODINGS:
        raise _error(
            f"Unsupported inline_encoding {value!r}. Use utf-8 or windows-1252.",
            "invalid_inline_encoding",
            encoding=value,
        )
    return text


def _validate_relative_path(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise _error("Bundle manifest file path must be a nonempty string.", "invalid_bundle")
    if "\\" in value or ":" in value or value.startswith("/"):
        raise _error(
            f"Bundle manifest path is unsafe: {value!r}",
            "invalid_bundle",
            path=value,
        )
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _error(
            f"Bundle manifest path is unsafe: {value!r}",
            "invalid_bundle",
            path=value,
        )
    return value


def _resolve_bundle_file(bundle_dir: Path, rel: str) -> Path:
    root = bundle_dir.resolve()
    target = (root / rel).resolve()
    if not target.is_relative_to(root):
        raise _error(
            f"Bundle manifest path escapes the bundle: {rel!r}",
            "invalid_bundle",
            path=rel,
        )
    return target


def read_bundle_manifest(
    bundle_dir: str | Path,
    *,
    expected_plugin: str | None = None,
    require_match: bool = True,
) -> dict[str, Any] | None:
    """Read and verify a bethkit bundle manifest.

    Returns None when no manifest.json exists. When a manifest is present, its
    format, file list, sizes, and SHA-256 hashes are validated. A manifest for
    another plugin raises unless require_match is False, in which case None is
    returned.
    """
    folder = Path(bundle_dir)
    manifest_path = folder / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return None
    try:
        raw = manifest_path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise _error(
            f"Could not read bundle manifest {manifest_path}: {exc}",
            "invalid_bundle",
            manifestPath=str(manifest_path),
        ) from exc
    if not isinstance(data, dict):
        raise _error(
            f"Bundle manifest is not an object: {manifest_path}",
            "invalid_bundle",
            manifestPath=str(manifest_path),
        )
    if data.get("format_version") != MANIFEST_FORMAT_VERSION:
        raise _error(
            f"Unsupported bundle manifest format version: {data.get('format_version')!r}",
            "invalid_bundle",
            manifestPath=str(manifest_path),
        )
    plugin = data.get("plugin")
    if not isinstance(plugin, str) or not plugin or Path(plugin).name != plugin:
        raise _error(
            f"Bundle manifest has an invalid plugin name: {plugin!r}",
            "invalid_bundle",
            manifestPath=str(manifest_path),
        )
    if Path(plugin).suffix.lower() not in PLUGIN_SUFFIXES:
        raise _error(
            f"Bundle manifest plugin must end with .esp, .esm, or .esl: {plugin!r}",
            "invalid_bundle",
            manifestPath=str(manifest_path),
        )
    language = data.get("language")
    if not isinstance(language, str) or LANGUAGE_PATTERN.fullmatch(language) is None:
        raise _error(
            f"Bundle manifest has an invalid language: {language!r}",
            "invalid_bundle",
            manifestPath=str(manifest_path),
        )
    if expected_plugin is not None:
        wanted = Path(str(expected_plugin)).name.lower()
        if plugin.lower() != wanted:
            if not require_match:
                return None
            raise _error(
                f"Bundle manifest is for {plugin!r}, not {Path(str(expected_plugin)).name!r}.",
                "invalid_bundle",
                manifestPath=str(manifest_path),
                expectedPlugin=expected_plugin,
                manifestPlugin=plugin,
            )
    entries = data.get("files")
    if not isinstance(entries, list) or not entries:
        raise _error(
            "Bundle manifest files must be a nonempty list.",
            "invalid_bundle",
            manifestPath=str(manifest_path),
        )
    verified: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise _error(
                "Bundle manifest file entry must be an object.",
                "invalid_bundle",
                manifestPath=str(manifest_path),
            )
        rel = _validate_relative_path(entry.get("path"))
        folded = rel.casefold()
        if folded in seen:
            raise _error(
                f"Bundle manifest lists a duplicate file: {rel}",
                "invalid_bundle",
                manifestPath=str(manifest_path),
                path=rel,
            )
        seen.add(folded)
        size = entry.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise _error(
                f"Bundle manifest file has an invalid size: {rel}",
                "invalid_bundle",
                manifestPath=str(manifest_path),
                path=rel,
            )
        digest = entry.get("sha256")
        if not isinstance(digest, str) or SHA256_PATTERN.fullmatch(digest.lower()) is None:
            raise _error(
                f"Bundle manifest file has an invalid sha256: {rel}",
                "invalid_bundle",
                manifestPath=str(manifest_path),
                path=rel,
            )
        target = _resolve_bundle_file(folder, rel)
        if not target.is_file():
            raise _error(
                f"Bundle manifest file is missing: {target}",
                "invalid_bundle",
                manifestPath=str(manifest_path),
                path=rel,
                filePath=str(target),
            )
        content = target.read_bytes()
        if len(content) != size or sha256_bytes(content) != digest.lower():
            raise _error(
                f"Bundle manifest hash mismatch for {rel}.",
                "bundle_hash_mismatch",
                manifestPath=str(manifest_path),
                path=rel,
                filePath=str(target),
                expectedSize=size,
                actualSize=len(content),
                expectedSha256=digest.lower(),
                actualSha256=sha256_bytes(content),
            )
        verified.append(
            {
                "path": rel,
                "size": size,
                "sha256": digest.lower(),
                "filePath": str(target),
            }
        )
    if not any(item["path"].casefold() == plugin.casefold() for item in verified):
        raise _error(
            f"Bundle manifest does not list its plugin file: {plugin}",
            "invalid_bundle",
            manifestPath=str(manifest_path),
        )
    result = dict(data)
    result["files"] = verified
    result["manifestPath"] = str(manifest_path)
    result["manifestSha256"] = sha256_bytes(raw)
    result["manifestSize"] = len(raw)
    return result


def _open_runtime() -> tuple[Any, Any, Any, Any]:
    import bethkit as bk

    catalog = bk.SchemaCatalog.embedded()
    package = catalog.package(bk.Game.SKYRIM_SE)
    context = bk.SemanticContext(package)
    return bk, catalog, package, context


def _close_runtime(parts: tuple[Any, Any, Any]) -> None:
    for item in parts:
        if item is not None:
            try:
                item.close()
            except Exception:
                pass


def _signature_text(record_context: Any) -> str | None:
    if record_context is None:
        return None
    sig = getattr(record_context, "subrecord_signature", None)
    if sig is None:
        return None
    if isinstance(sig, str):
        return sig
    try:
        return bytes(sig).decode("ascii", "replace")
    except Exception:
        return None


def _ref_table_name(ref: Any) -> str:
    kind = ref.table_kind
    if kind is None:
        return "INLINE"
    return str(getattr(kind, "name", kind))


def _ref_table_file(source: Path, language: str, ref: Any) -> str | None:
    kind = _ref_table_name(ref)
    extension = STRING_TABLE_EXTENSIONS.get(kind)
    if extension is None:
        return None
    return f"Strings/{source.stem}_{language}.{extension}"


def _ref_paths(ref: Any) -> set[str]:
    candidates: set[str] = set()
    identity = ref.identity
    subrecord_path = str(identity.subrecord_path or "")
    if subrecord_path:
        candidates.add(subrecord_path)
        candidates.add(subrecord_path + "/payload")
        short = subrecord_path.rsplit("/", 1)[-1]
        candidates.add(short)
        if ":" in short:
            candidates.add(short.split(":", 1)[1])
    schema_path = ref.schema_path
    if schema_path:
        candidates.add(str(schema_path))
        if str(schema_path).endswith("/payload"):
            candidates.add(str(schema_path)[: -len("/payload")])
    return {item.strip().casefold() for item in candidates if item and item.strip()}


def _display_path(ref: Any) -> str:
    if ref.schema_path:
        return str(ref.schema_path)
    return str(ref.identity.subrecord_path or "")


def _identity_dict(ref: Any) -> dict[str, Any]:
    return ref.identity.model_dump(mode="json")


def _identity_key_from_dict(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _ref_signature(
    ref: Any, signatures: dict[str, str] | None = None
) -> str | None:
    if signatures:
        found = signatures.get(_identity_key_from_dict(_identity_dict(ref)))
        if found:
            return found
    return _signature_text(ref.record_context)


def _candidate_summary(
    ref: Any, signatures: dict[str, str] | None = None
) -> dict[str, Any]:
    return {
        "path": _display_path(ref),
        "subrecordPath": str(ref.identity.subrecord_path or ""),
        "subrecord": _ref_signature(ref, signatures),
        "storage": ref.storage,
        "text": ref.text,
        "table": _ref_table_name(ref),
        "stringId": ref.string_id,
    }


def _parse_string_id(value: Any) -> int:
    if isinstance(value, bool):
        raise _error("string_id must be an integer or hexadecimal string.", "invalid_string_id")
    if isinstance(value, int):
        if value < 0:
            raise _error("string_id must be nonnegative.", "invalid_string_id")
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            parsed = int(text, 0)
        except ValueError as exc:
            raise _error(
                f"Invalid string_id: {value!r}",
                "invalid_string_id",
            ) from exc
        if parsed < 0:
            raise _error("string_id must be nonnegative.", "invalid_string_id")
        return parsed
    raise _error("string_id must be an integer or hexadecimal string.", "invalid_string_id")


def _select_reference(
    refs: list[Any],
    *,
    path: str | None,
    subrecord: str | None,
    string_id: Any,
    occurrence: int,
    signatures: dict[str, str] | None = None,
) -> Any:
    if isinstance(occurrence, bool) or not isinstance(occurrence, int) or occurrence < 0:
        raise _error(
            "occurrence must be a nonnegative integer.",
            "invalid_occurrence",
        )
    matches = list(refs)
    if path is not None:
        if not isinstance(path, str) or not path.strip():
            raise _error("path must be a nonempty string.", "invalid_path")
        wanted = path.strip().casefold()
        matches = [ref for ref in matches if wanted in _ref_paths(ref)]
    if subrecord is not None:
        if not isinstance(subrecord, str) or not subrecord.strip():
            raise _error("subrecord must be a nonempty signature.", "invalid_subrecord")
        wanted_sig = subrecord.strip().upper()
        matches = [
            ref
            for ref in matches
            if (_ref_signature(ref, signatures) or "").upper() == wanted_sig
        ]
    if string_id is not None:
        wanted_id = _parse_string_id(string_id)
        matches = [
            ref
            for ref in matches
            if ref.storage == "external" and ref.string_id == wanted_id
        ]
    available = [_candidate_summary(ref, signatures) for ref in refs[:50]]
    if not matches:
        if not refs:
            raise _error(
                "The record has no editable translatable strings.",
                "string_not_found",
                available=[],
            )
        raise _error(
            "No string matched the selector. "
            + ", ".join(_display_path(ref) for ref in refs[:8]),
            "string_not_found",
            path=path,
            subrecord=subrecord,
            stringId=string_id,
            available=available,
        )
    if path is None and subrecord is None and string_id is None and len(matches) > 1:
        raise _error(
            "The record has more than one editable string; pass path, subrecord, or string_id.",
            "ambiguous_string",
            available=available,
        )
    if occurrence >= len(matches):
        raise _error(
            f"occurrence {occurrence} is out of range; only {len(matches)} matching string(s) exist.",
            "invalid_occurrence",
            occurrence=occurrence,
            matchCount=len(matches),
            available=[_candidate_summary(ref, signatures) for ref in matches],
        )
    return matches[occurrence]


def _find_by_identity(refs: list[Any], identity_dump: dict[str, Any]) -> Any | None:
    wanted = _identity_key_from_dict(identity_dump)
    for ref in refs:
        if _identity_key_from_dict(_identity_dict(ref)) == wanted:
            return ref
    return None


def _reopen_and_verify(
    bundle_dir: Path,
    *,
    plugin_name: str,
    verification: dict[str, Any],
    localized: bool,
    language: str,
) -> dict[str, Any]:
    """Reopen a staged or published bundle and decode the expected strings."""
    import bethkit as bk

    plugin_path = bundle_dir / plugin_name
    if not plugin_path.is_file():
        raise _error(
            f"Bundle plugin is missing: {plugin_path}",
            "invalid_bundle",
            pluginPath=str(plugin_path),
        )
    parts = _open_runtime()
    bk_mod, catalog, package, context = parts
    tables = None
    try:
        with bk_mod.Plugin.open(plugin_path, bk_mod.Game.SKYRIM_SE) as plugin:
            if bool(plugin.is_localized) != bool(localized):
                raise _error(
                    "Reopened plugin localized flag does not match the expected value.",
                    "invalid_bundle",
                    expectedLocalized=bool(localized),
                    actualLocalized=bool(plugin.is_localized),
                )
            if localized:
                try:
                    tables = bk_mod.LocalizationSet.open(plugin_path, language)
                except Exception as exc:
                    raise _error(
                        f"Could not reopen string tables for {plugin_name} ({language}): {_short_error(exc)}",
                        "invalid_string_tables",
                        pluginPath=str(plugin_path),
                        language=language,
                    ) from exc
            refs = list(bk_mod.iter_strings(plugin, context, tables))
            target = _find_by_identity(refs, verification["identity"])
            if target is None:
                raise _error(
                    "The edited string address was not found after reopening the bundle.",
                    "string_not_found",
                    identity=verification["identity"],
                )
            expected_text = verification["expectedText"]
            if target.text != expected_text:
                raise _error(
                    "The edited string did not reopen with the expected text.",
                    "string_mismatch",
                    expectedText=expected_text,
                    actualText=target.text,
                    path=_display_path(target),
                )
            if target.storage != verification["storage"]:
                raise _error(
                    "The edited string changed storage kind after reopening.",
                    "string_mismatch",
                    expectedStorage=verification["storage"],
                    actualStorage=target.storage,
                )
            expected_new_id = verification.get("newStringId")
            if verification["storage"] == "external" and expected_new_id is not None:
                if target.string_id != expected_new_id:
                    raise _error(
                        "The edited string reopened with an unexpected string ID.",
                        "string_mismatch",
                        expectedStringId=expected_new_id,
                        actualStringId=target.string_id,
                    )
            unchanged = 0
            for entry in verification.get("sharedReferences") or []:
                shared = _find_by_identity(refs, entry["identity"])
                if shared is None:
                    raise _error(
                        "A string that shared the old ID disappeared after reopening.",
                        "string_mismatch",
                        path=entry.get("path"),
                    )
                if shared.text != entry.get("text"):
                    raise _error(
                        "Another user of the old string ID changed.",
                        "string_mismatch",
                        expectedText=entry.get("text"),
                        actualText=shared.text,
                        path=_display_path(shared),
                    )
                unchanged += 1
            return {
                "ok": True,
                "referenceCount": len(refs),
                "text": target.text,
                "storage": target.storage,
                "stringId": target.string_id,
                "table": _ref_table_name(target),
                "sharedReferencesUnchanged": unchanged,
            }
    except StringEditError:
        raise
    except Exception as exc:
        raise _error(
            f"Could not decode reopened bundle plugin {plugin_name}: {_short_error(exc)}",
            "invalid_string_tables",
            pluginPath=str(plugin_path),
        ) from exc
    finally:
        if tables is not None:
            try:
                tables.close()
            except Exception:
                pass
        _close_runtime((context, package, catalog))


def _expected_table_paths(source: Path, language: str) -> list[Path]:
    return [
        source.parent / "Strings" / f"{source.stem}_{language}.{extension}"
        for extension in STRING_TABLE_EXTENSIONS.values()
    ]


def _discover_matching_source_tables(source: Path, language: str) -> list[Path]:
    strings_dir = source.parent / "Strings"
    if not strings_dir.is_dir():
        return []
    wanted_names = {
        f"{source.stem}_{language}.{extension}".casefold()
        for extension in STRING_TABLE_EXTENSIONS.values()
    }
    preferred_names = {
        f"{source.stem}_{language}.{extension}": extension
        for extension in STRING_TABLE_EXTENSIONS.values()
    }
    found: list[Path] = []
    try:
        children = sorted(strings_dir.iterdir(), key=lambda item: item.name.lower())
    except OSError:
        return []
    # On case-sensitive filesystems an older table set may still exist beside
    # the current lowercase bundle. Prefer the exact language name when it is
    # present and return only one file per table extension.
    by_extension: dict[str, Path] = {}
    for child in children:
        if not child.is_file():
            continue
        if child.name in preferred_names:
            by_extension.setdefault(preferred_names[child.name], child)
    for child in children:
        if not child.is_file() or child.name.casefold() not in wanted_names:
            continue
        extension = child.suffix.lstrip(".").upper()
        by_extension.setdefault(extension, child)
    for extension in STRING_TABLE_EXTENSIONS.values():
        table = by_extension.get(extension)
        if table is not None:
            found.append(table)
    return found


def _table_language_token(
    source: Path, language: str, tables: list[Path]
) -> str:
    """Return the actual filename language token for case-sensitive loading."""
    pattern = re.compile(
        rf"^{re.escape(source.stem)}_([A-Za-z0-9_-]+)\.(strings|dlstrings|ilstrings)$",
        re.IGNORECASE,
    )
    for table in tables:
        match = pattern.match(table.name)
        if match is not None and match.group(1).casefold() == language.casefold():
            return match.group(1)
    return language


def _resolve_output_dir(
    source: Path,
    output_dir: str | Path | None,
    *,
    workspace: str | Path | None,
) -> Path:
    if output_dir is None or not str(output_dir).strip():
        root = workspace_dir(workspace)
        if source.is_relative_to(root):
            return source.parent
        return root
    resolved = resolve_target_path(str(output_dir), workspace=workspace)
    if resolved.exists() and not resolved.is_dir():
        raise _error(
            f"Output bundle path is not a directory: {resolved}",
            "invalid_output_dir",
            outputPath=str(resolved),
        )
    return resolved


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


def _dedupe_protected_stamps(
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        key = str(Path(entry["path"]).resolve()).casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(entry)
    return result


def _bundle_from_plan(plan: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    metadata = plan.get("metadata") if isinstance(plan.get("metadata"), dict) else {}
    string_edit = metadata.get("stringEdit") if isinstance(metadata, dict) else None
    if not isinstance(string_edit, dict):
        return None, None
    bundle = string_edit.get("bundle")
    if not isinstance(bundle, dict):
        return None, None
    if not bundle.get("stagedDir") or not bundle.get("outputDir"):
        return None, None
    return string_edit, bundle


def has_bundle_plan(plan: dict[str, Any]) -> bool:
    """Return True when an edit plan carries a staged string bundle."""
    return _bundle_from_plan(plan)[1] is not None


def check_plan_bundle_stamps(plan: dict[str, Any], *, force: bool = False) -> None:
    """Raise StaleFileError when a source or output bundle file changed."""
    if force:
        return
    string_edit, _ = _bundle_from_plan(plan)
    if string_edit is None:
        return
    for entry in string_edit.get("protectedStamps") or []:
        path = Path(str(entry.get("path") or ""))
        expected = entry.get("stamp")
        current = file_stamp(path) if str(path) else None
        if not stamps_equal(expected, current):
            raise StaleFileError(
                f"File changed since string edit plan {plan.get('planId')} was created: {path}",
                planId=plan.get("planId"),
                targetPath=str(path),
                role=entry.get("role"),
                expectedStamp=expected,
                currentStamp=current,
            )


def validate_plan_bundle(plan: dict[str, Any], draft: bytes) -> dict[str, Any]:
    """Validate staged string-bundle files, manifest hashes, and reopened text."""
    string_edit, bundle = _bundle_from_plan(plan)
    if string_edit is None or bundle is None:
        return validation_result([])
    findings: list[dict[str, Any]] = []
    try:
        staged_dir = Path(bundle["stagedDir"])
        manifest = read_bundle_manifest(
            staged_dir,
            expected_plugin=bundle["pluginName"],
            require_match=True,
        )
        if manifest is None:
            raise _error(
                f"Staged bundle manifest is missing: {staged_dir / MANIFEST_FILENAME}",
                "invalid_bundle",
                stagedDir=str(staged_dir),
            )
        staged_plugin = staged_dir / bundle["pluginName"]
        if not staged_plugin.is_file():
            raise _error(
                f"Staged bundle plugin is missing: {staged_plugin}",
                "invalid_bundle",
                stagedDir=str(staged_dir),
            )
        if staged_plugin.read_bytes() != bytes(draft):
            raise _error(
                "Staged bundle plugin bytes do not match the plan draft.",
                "invalid_bundle",
                stagedDir=str(staged_dir),
            )
        verification = string_edit.get("verification")
        if not isinstance(verification, dict):
            raise _error(
                "String edit plan is missing verification data.",
                "invalid_bundle",
                planId=plan.get("planId"),
            )
        reopened = _reopen_and_verify(
            staged_dir,
            plugin_name=bundle["pluginName"],
            verification=verification,
            localized=bool(bundle.get("localized")),
            language=str(bundle.get("language") or "english"),
        )
        expected_files = {entry["path"] for entry in bundle.get("files") or []}
        manifest_files = {entry["path"] for entry in manifest["files"]}
        manifest_files.add(MANIFEST_FILENAME)
        if expected_files != manifest_files:
            raise _error(
                "Staged bundle files do not match the recorded bundle manifest.",
                "invalid_bundle",
                stagedDir=str(staged_dir),
            )
        string_edit["reopen"] = reopened
    except EditingError as exc:
        findings.append(
            {
                "severity": "error",
                "kind": "string_bundle_invalid",
                "code": exc.code,
                "message": str(exc),
                "details": dict(exc.details),
            }
        )
    except Exception as exc:
        findings.append(
            {
                "severity": "error",
                "kind": "string_bundle_invalid",
                "code": "invalid_bundle",
                "message": f"{type(exc).__name__}: {exc}",
            }
        )
    return validation_result(findings)


def publish_plan_bundle(
    plan: dict[str, Any],
    draft: bytes,
    *,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Back up and publish a validated staged string bundle to its workspace target."""
    string_edit, bundle = _bundle_from_plan(plan)
    if string_edit is None or bundle is None:
        raise _error("Plan does not contain a string bundle.", "invalid_bundle")
    staged_dir = Path(bundle["stagedDir"])
    output_dir = Path(bundle["outputDir"])
    plugin_name = str(bundle["pluginName"])
    manifest = read_bundle_manifest(
        staged_dir,
        expected_plugin=plugin_name,
        require_match=True,
    )
    if manifest is None:
        raise _error(
            f"Staged bundle manifest is missing: {staged_dir / MANIFEST_FILENAME}",
            "invalid_bundle",
        )
    if (staged_dir / plugin_name).read_bytes() != bytes(draft):
        raise _error(
            "Staged bundle plugin bytes do not match the plan draft.",
            "invalid_bundle",
        )
    if output_dir.exists() and not output_dir.is_dir():
        raise _error(
            f"Output bundle path is not a directory: {output_dir}",
            "invalid_output_dir",
            outputPath=str(output_dir),
        )
    payloads: dict[str, bytes] = {}
    for entry in manifest["files"]:
        payloads[entry["path"]] = (staged_dir / entry["path"]).read_bytes()
    payloads[MANIFEST_FILENAME] = (staged_dir / MANIFEST_FILENAME).read_bytes()

    target_plugin = output_dir / plugin_name
    for rel in payloads:
        destination = output_dir / rel
        if destination.exists() and not destination.is_file():
            raise _error(
                f"Bundle destination path is not a file: {destination}",
                "invalid_target",
                targetPath=str(destination),
            )
    primary_backup = None
    if target_plugin.is_file():
        primary_backup = create_backup(
            target_plugin,
            home=home,
            plan_id=plan.get("planId"),
            kind="pre-apply",
        )
    supporting_backups: list[dict[str, Any]] = []
    for rel in sorted(payloads):
        if rel == plugin_name:
            continue
        destination = output_dir / rel
        if destination.is_file():
            saved = create_backup(
                destination,
                home=home,
                plan_id=plan.get("planId"),
                kind="pre-apply-strings",
            )
            if saved is not None:
                supporting_backups.append(saved)

    backup_by_path: dict[Path, Path] = {}
    if primary_backup is not None:
        backup_by_path[Path(primary_backup["targetPath"])] = Path(
            primary_backup["backupPath"]
        )
    for saved in supporting_backups:
        backup_by_path[Path(saved["targetPath"])] = Path(saved["backupPath"])

    published_files: list[dict[str, Any]] = []
    replaced: list[Path] = []
    created_dir = False
    try:
        if not output_dir.exists():
            output_dir.parent.mkdir(parents=True, exist_ok=True)
            temp_dir = Path(
                tempfile.mkdtemp(prefix=f".{output_dir.name}.", dir=output_dir.parent)
            )
            try:
                for rel, data in payloads.items():
                    destination = temp_dir / rel
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with destination.open("wb") as stream:
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                os.rename(temp_dir, output_dir)
                temp_dir = None  # type: ignore[assignment]
                created_dir = True
                replaced = [output_dir / rel for rel in payloads]
            finally:
                if temp_dir is not None and temp_dir.exists():
                    shutil.rmtree(temp_dir, ignore_errors=True)
        else:
            for rel in sorted(payloads):
                data = payloads[rel]
                destination = output_dir / rel
                destination.parent.mkdir(parents=True, exist_ok=True)
                temp_path = _write_temp_file(destination, data)
                try:
                    os.replace(temp_path, destination)
                    temp_path = None  # type: ignore[assignment]
                    replaced.append(destination)
                finally:
                    _unlink_quiet(temp_path)
    except BaseException:
        if created_dir and output_dir.exists():
            shutil.rmtree(output_dir, ignore_errors=True)
        else:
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

    new_stamp = file_stamp(target_plugin)
    if primary_backup is not None:
        primary_backup = save_backup_meta(
            {**primary_backup, "appliedStamp": new_stamp},
            home=home,
        )
    updated_backups: list[dict[str, Any]] = []
    for saved in supporting_backups:
        destination = Path(saved["targetPath"])
        updated = save_backup_meta(
            {**saved, "appliedStamp": file_stamp(destination)},
            home=home,
        )
        updated_backups.append(updated)
    for rel in sorted(payloads):
        data = payloads[rel]
        role = (
            "plugin"
            if rel == plugin_name
            else ("manifest" if rel == MANIFEST_FILENAME else "stringTable")
        )
        published_files.append(
            {
                "path": rel,
                "size": len(data),
                "sha256": sha256_bytes(data),
                "role": role,
                "destinationPath": str(output_dir / rel),
            }
        )
    published_at = utc_now()
    published_bundle = {
        "outputDir": str(output_dir),
        "pluginName": plugin_name,
        "pluginPath": str(target_plugin),
        "manifestPath": str(output_dir / MANIFEST_FILENAME),
        "language": bundle.get("language"),
        "localized": bool(bundle.get("localized")),
        "manifest": {
            "format_version": manifest.get("format_version"),
            "plugin": manifest.get("plugin"),
            "language": manifest.get("language"),
            "schema_payload_sha256": manifest.get("schema_payload_sha256"),
            "sha256": manifest.get("manifestSha256"),
        },
        "files": published_files,
        "stringTables": [
            item["path"] for item in published_files if item["role"] == "stringTable"
        ],
        "published": True,
        "publishedAt": published_at,
        "backupId": primary_backup["backupId"] if primary_backup else None,
        "backupIds": [
            saved["backupId"]
            for saved in updated_backups
            if saved is not None
        ],
        "stringBackupIds": [
            saved["backupId"]
            for saved in updated_backups
            if saved is not None
        ],
    }
    return {
        "backup": primary_backup,
        "backups": ([primary_backup] if primary_backup else []) + updated_backups,
        "stringBackups": updated_backups,
        "targetStamp": new_stamp,
        "bundle": published_bundle,
    }


def string_edit(
    plugin: str | Path,
    record: Any,
    new_text: str | None = None,
    *,
    text: str | None = None,
    path: str | None = None,
    field_path: str | None = None,
    schema_path: str | None = None,
    subrecord: str | None = None,
    string_id: int | str | None = None,
    occurrence: int = 0,
    language: str = "english",
    output_dir: str | Path | None = None,
    overwrite: bool = False,
    inline_encoding: str | None = None,
    apply: bool = False,
    force: bool = False,
    home: str | Path | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Preview or apply one inline or localized string edit.

    ``plugin`` is a workspace-relative or absolute .esp, .esm, or .esl file.
    ``record`` accepts a FormID or exact EditorID in that plugin. The target
    string is selected by ``path``, ``subrecord``, ``string_id``, or
    automatically when the record has exactly one translatable string.

    Inline strings are edited directly in the plugin. Localized strings allocate
    a fresh ID in the matching STRINGS, DLSTRINGS, or ILSTRINGS table and leave
    all other users of the old ID unchanged. The default is a pending plan with
    a staged bundle and no workspace writes. ``apply=True`` applies the plan and
    publishes the plugin, string tables, and manifest atomically to the output
    bundle. ``output_dir`` defaults to the source plugin folder when it is inside
    the editing workspace, otherwise the workspace root.
    """
    if not isinstance(overwrite, bool):
        raise _error("overwrite must be true or false.", "invalid_overwrite")
    if not isinstance(apply, bool):
        raise _error("apply must be true or false.", "invalid_apply")
    if not isinstance(force, bool):
        raise _error("force must be true or false.", "invalid_force")

    value = new_text if new_text is not None else text
    if new_text is not None and text is not None and new_text != text:
        raise _error(
            "new_text and text were both provided with different values.",
            "invalid_string",
        )
    if not isinstance(value, str):
        raise _error("new_text must be a string.", "invalid_string")
    if "\x00" in value:
        raise _error("String replacements cannot contain NUL characters.", "invalid_string")
    clean_language = _normalize_language(language)
    clean_encoding = _normalize_inline_encoding(inline_encoding)
    selected_path = path if path is not None else (
        field_path if field_path is not None else schema_path
    )

    with EDIT_LOCK:
        source = resolve_target_path(plugin, workspace=workspace)
        if source.suffix.lower() not in PLUGIN_SUFFIXES:
            raise _error(
                f"Target must be an .esp, .esm, or .esl plugin: {source}",
                "invalid_plugin_extension",
                targetPath=str(source),
            )
        if source.name.lower() in OFFICIAL_MASTERS:
            raise _error(
                f"Refusing to edit an official master plugin: {source.name}",
                "official_master",
                targetPath=str(source),
            )
        if not source.is_file():
            raise _error(
                f"Source plugin not found: {source}",
                "plugin_not_found",
                sourcePath=str(source),
            )
        source_bytes = source.read_bytes()
        try:
            info = inspect_plugin_bytes(source_bytes, name=source.name)
        except EditingError as exc:
            raise _error(
                str(exc),
                getattr(exc, "code", "invalid_plugin"),
                sourcePath=str(source),
            ) from exc
        localized = bool(info["localized"])
        out_dir = _resolve_output_dir(source, output_dir, workspace=workspace)
        output_plugin = (out_dir / source.name).resolve()
        if output_plugin.exists() and not output_plugin.is_file():
            raise _error(
                f"Output plugin path is not a file: {output_plugin}",
                "invalid_output_dir",
                targetPath=str(output_plugin),
            )
        if (
            output_plugin.exists()
            and output_plugin.resolve() != source.resolve()
            and not overwrite
        ):
            raise _error(
                f"Output plugin already exists: {output_plugin}. Pass overwrite=True to replace it; a backup is kept.",
                "target_exists",
                targetPath=str(output_plugin),
            )

        expected_tables = _expected_table_paths(source, clean_language)
        source_tables = _discover_matching_source_tables(source, clean_language)
        if localized and not source_tables:
            raise _error(
                f"Localized plugin {source.name} has no string tables for language "
                f"{clean_language!r}. Expected: "
                + ", ".join(str(path) for path in expected_tables),
                "missing_string_tables",
                sourcePath=str(source),
                language=clean_language,
                expectedTables=[str(path) for path in expected_tables],
            )

        protected_entries: list[dict[str, Any]] = [
            {
                "path": str(source.resolve()),
                "stamp": file_stamp(source),
                "role": "source-plugin",
            }
        ]
        for table in source_tables:
            protected_entries.append(
                {
                    "path": str(table.resolve()),
                    "stamp": file_stamp(table),
                    "role": "source-table",
                }
            )
        probe = source.parent / MANIFEST_FILENAME
        if probe.is_file():
            protected_entries.append(
                {
                    "path": str(probe.resolve()),
                    "stamp": file_stamp(probe),
                    "role": "source-manifest",
                }
            )

        import bethkit as bk

        parts = _open_runtime()
        bk_mod, catalog, package, context = parts
        tables = None
        stage_parent: Path | None = None
        try:
            try:
                with bk_mod.Plugin.open(source, bk_mod.Game.SKYRIM_SE) as open_plugin:
                    if bool(open_plugin.is_localized) != localized:
                        raise _error(
                            "Plugin localized flag is inconsistent with its header.",
                            "invalid_plugin",
                            sourcePath=str(source),
                        )
                    from .field_edit import _find_record, _record_summary

                    found = _find_record(open_plugin, record)
                    raw_form_id = int(found.form_id)
                    record_identity = _record_summary(found, source.name)
                    if localized:
                        try:
                            source_language = _table_language_token(
                                source, clean_language, source_tables
                            )
                            tables = bk_mod.LocalizationSet.open(
                                source, source_language
                            )
                        except Exception as exc:
                            raise _error(
                                f"Could not load string tables for {source.name} "
                                f"({clean_language}): {_short_error(exc)}",
                                "missing_string_tables",
                                sourcePath=str(source),
                                language=clean_language,
                                expectedTables=[str(path) for path in expected_tables],
                            ) from exc
                    with bk_mod.LocalizationEditor(
                        open_plugin, context, tables
                    ) as editor:
                        try:
                            all_refs = list(editor.iter_strings())
                        except Exception as exc:
                            if type(exc).__name__ == "StringTableError":
                                raise _error(
                                    f"Localized plugin {source.name} is missing required "
                                    f"string table data for {clean_language!r}: {_short_error(exc)}",
                                    "missing_string_tables",
                                    sourcePath=str(source),
                                    language=clean_language,
                                    expectedTables=[str(path) for path in expected_tables],
                                ) from exc
                            raise _error(
                                f"Could not enumerate strings in {source.name}: {_short_error(exc)}",
                                "string_scan_failed",
                                sourcePath=str(source),
                            ) from exc
                        record_obj = open_plugin.find_record(raw_form_id)
                        signatures: dict[str, str] = {}
                        if record_obj is not None:
                            for ref in all_refs:
                                index = int(ref.identity.subrecord_index)
                                try:
                                    if 0 <= index < record_obj.subrecord_count():
                                        sig = bytes(
                                            record_obj.subrecord_at(index).signature
                                        ).decode("ascii", "replace")
                                        signatures[
                                            _identity_key_from_dict(_identity_dict(ref))
                                        ] = sig
                                except Exception:
                                    continue
                        refs = [
                            ref
                            for ref in all_refs
                            if int(ref.identity.form_id) == raw_form_id
                        ]
                        selected = _select_reference(
                            refs,
                            path=selected_path,
                            subrecord=subrecord,
                            string_id=string_id,
                            occurrence=occurrence,
                            signatures=signatures,
                        )
                        old_text = selected.text
                        old_storage = selected.storage
                        old_id = selected.string_id
                        old_table = _ref_table_name(selected)
                        table_file = _ref_table_file(
                            source, clean_language, selected
                        )
                        identity = _identity_dict(selected)
                        shared_refs = [
                            ref
                            for ref in all_refs
                            if _identity_dict(ref) != identity
                            and (
                                ref.storage == selected.storage
                                and (
                                    selected.storage == "inline"
                                    or (
                                        ref.string_id == selected.string_id
                                        and _ref_table_name(ref) == old_table
                                    )
                                )
                            )
                        ]
                        if (
                            selected.storage == "inline"
                            and selected.raw_bytes is not None
                            and clean_encoding is None
                        ):
                            raise _error(
                                "This inline string has ambiguous encoding; pass "
                                "inline_encoding='windows-1252' or 'utf-8'.",
                                "ambiguous_inline_encoding",
                                path=_display_path(selected),
                                warning=selected.decoding_warning,
                                bestEffortText=selected.best_effort_text,
                                bestEffortEncoding=selected.best_effort_encoding,
                            )
                        try:
                            if clean_encoding is not None:
                                editor.replace(
                                    selected, value, inline_encoding=clean_encoding
                                )
                            else:
                                editor.replace(selected, value)
                        except Exception as exc:
                            exc_name = type(exc).__name__
                            if exc_name == "UnsupportedEditError":
                                raise _error(
                                    f"Unsupported string edit: {_short_error(exc)}",
                                    "unsupported_string_edit",
                                    path=_display_path(selected),
                                ) from exc
                            if isinstance(exc, (ValueError, UnicodeEncodeError)):
                                raise _error(
                                    f"Invalid string replacement: {_short_error(exc)}",
                                    "invalid_string",
                                    path=_display_path(selected),
                                ) from exc
                            raise _error(
                                f"Could not edit string: {_short_error(exc)}",
                                "string_edit_failed",
                                path=_display_path(selected),
                            ) from exc
                        try:
                            refs_after = list(editor.iter_strings())
                        except Exception as exc:
                            raise _error(
                                f"Could not re-enumerate strings after edit: {_short_error(exc)}",
                                "string_edit_failed",
                            ) from exc
                        updated = _find_by_identity(refs_after, identity)
                        if updated is None:
                            raise _error(
                                "Edited string address was not found after re-enumeration.",
                                "string_edit_failed",
                                path=_display_path(selected),
                            )
                        if updated.text != value:
                            raise _error(
                                "Edited string did not decode with the new text.",
                                "string_edit_failed",
                                expectedText=value,
                                actualText=updated.text,
                            )
                        new_id = updated.string_id
                        shared_entries: list[dict[str, Any]] = []
                        for before_ref in shared_refs:
                            before_identity = _identity_dict(before_ref)
                            after_ref = _find_by_identity(
                                refs_after, before_identity
                            )
                            if after_ref is not None and after_ref.text != before_ref.text:
                                raise _error(
                                    "Another user of the old string value changed.",
                                    "string_edit_failed",
                                    path=_display_path(before_ref),
                                    expectedText=before_ref.text,
                                    actualText=after_ref.text,
                                )
                            if (
                                selected.storage == "external"
                                and before_ref.string_id == old_id
                            ):
                                if len(shared_entries) < MAX_SHARED_REFERENCES:
                                    shared_entries.append(
                                        {
                                            "identity": before_identity,
                                            "text": before_ref.text,
                                            "stringId": before_ref.string_id,
                                            "table": _ref_table_name(before_ref),
                                            "path": _display_path(before_ref),
                                        }
                                    )
                        stage_parent = Path(
                            tempfile.mkdtemp(prefix="skyrim-string-stage-")
                        )
                        stage_dir = stage_parent / "bundle"
                        try:
                            editor.save_bundle(
                                stage_dir,
                                source.name,
                                language=clean_language,
                                exist_ok=False,
                            )
                        except Exception as exc:
                            raise _error(
                                f"Could not stage string bundle: {_short_error(exc)}",
                                "bundle_publish_failed",
                            ) from exc
            finally:
                if tables is not None:
                    try:
                        tables.close()
                    except Exception:
                        pass
                _close_runtime((context, package, catalog))

            assert stage_parent is not None
            stage_dir = stage_parent / "bundle"
            manifest = read_bundle_manifest(
                stage_dir,
                expected_plugin=source.name,
                require_match=True,
            )
            if manifest is None:
                raise _error(
                    "bethkit did not write a bundle manifest.",
                    "invalid_bundle",
                )
            verification = {
                "identity": identity,
                "expectedText": value,
                "oldText": old_text,
                "storage": old_storage,
                "oldStringId": old_id,
                "newStringId": new_id if old_storage == "external" else None,
                "table": old_table,
                "tableKind": old_table if old_storage == "external" else None,
                "language": clean_language if localized else None,
                "sharedReferences": shared_entries,
            }
            reopened = _reopen_and_verify(
                stage_dir,
                plugin_name=source.name,
                verification=verification,
                localized=localized,
                language=clean_language,
            )
            staged_plugin_bytes = (stage_dir / source.name).read_bytes()
            staged_manifest_bytes = (stage_dir / MANIFEST_FILENAME).read_bytes()

            file_records: list[dict[str, Any]] = []
            for entry in manifest["files"]:
                rel = entry["path"]
                role = (
                    "plugin"
                    if rel == source.name
                    else ("stringTable" if rel.startswith("Strings/") else "other")
                )
                file_records.append(
                    {
                        "path": rel,
                        "size": entry["size"],
                        "sha256": entry["sha256"],
                        "role": role,
                        "destinationPath": str(out_dir / rel),
                    }
                )
            file_records.append(
                {
                    "path": MANIFEST_FILENAME,
                    "size": len(staged_manifest_bytes),
                    "sha256": sha256_bytes(staged_manifest_bytes),
                    "role": "manifest",
                    "destinationPath": str(out_dir / MANIFEST_FILENAME),
                }
            )
            bundle_info: dict[str, Any] = {
                "outputDir": str(out_dir),
                "pluginName": source.name,
                "pluginPath": str(output_plugin),
                "manifestPath": str(out_dir / MANIFEST_FILENAME),
                "language": clean_language,
                "localized": localized,
                "manifest": {
                    "format_version": manifest.get("format_version"),
                    "plugin": manifest.get("plugin"),
                    "language": manifest.get("language"),
                    "schema_payload_sha256": manifest.get("schema_payload_sha256"),
                },
                "files": file_records,
                "stringTables": [
                    item["path"]
                    for item in file_records
                    if item["role"] == "stringTable"
                ],
                "stagedDir": None,
            }
            if localized:
                for extension in STRING_TABLE_EXTENSIONS.values():
                    output_table = out_dir / "Strings" / f"{source.stem}_{clean_language}.{extension}"
                    protected_entries.append(
                        {
                            "path": str(output_table.resolve()),
                            "stamp": file_stamp(output_table),
                            "role": "output-table",
                        }
                    )
            protected_entries.append(
                {
                    "path": str((out_dir / MANIFEST_FILENAME).resolve()),
                    "stamp": file_stamp(out_dir / MANIFEST_FILENAME),
                    "role": "output-manifest",
                }
            )

            record_label = (
                f"{record_identity['signature']} {record_identity['formId']}"
            )
            if record_identity.get("editorId"):
                record_label += f" ({record_identity['editorId']})"
            display_path = _display_path(selected)
            if selected.storage == "external":
                detail = (
                    f"table {old_table} id {old_id} -> {new_id} "
                    f"({table_file})"
                )
            else:
                detail = "inline"
            summary = (
                f"Edit {record_label} {display_path}: {old_text!r} -> {value!r} "
                f"in {old_table} ({detail})."
            )
            report: dict[str, Any] = {
                "sourcePath": str(source),
                "plugin": source.name,
                "record": record_identity,
                "path": display_path,
                "subrecord": _ref_signature(selected, signatures),
                "storage": old_storage,
                "language": clean_language,
                "oldText": old_text,
                "newText": value,
                "changed": old_text != value,
                "table": old_table,
                "tableKind": old_table if old_storage == "external" else None,
                "tableFile": table_file,
                "oldStringId": old_id,
                "newStringId": new_id if old_storage == "external" else None,
                "allocatedNewId": bool(
                    old_storage == "external"
                    and new_id is not None
                    and old_id is not None
                    and new_id != old_id
                ),
                "inlineEncoding": clean_encoding or selected.encoding,
                "identity": identity,
                "sharedOldIdReferenceCount": len(shared_entries),
                "sharedOldIdReferences": shared_entries,
                "verification": verification,
                "reopen": reopened,
                "bundle": bundle_info,
                "protectedStamps": _dedupe_protected_stamps(protected_entries),
                "rawFormId": raw_form_id,
                "summary": summary,
            }

            plan = create_plan(
                output_plugin,
                draft_bytes=staged_plugin_bytes,
                operations=[
                    {
                        "op": "string_edit",
                        "plugin": source.name,
                        "record": record_identity,
                        "path": display_path,
                        "oldText": old_text,
                        "newText": value,
                        "table": old_table,
                        "tableFile": table_file,
                        "oldStringId": old_id,
                        "newStringId": new_id if old_storage == "external" else None,
                    }
                ],
                masters=list(info.get("masters") or []),
                metadata={"stringEdit": report},
                home=home,
                workspace=workspace,
            )
            plan_id = plan["planId"]
            plan_folder = plan_dir(plan_id, home=home)
            staged_target = plan_folder / "bundle"
            if staged_target.exists():
                shutil.rmtree(staged_target, ignore_errors=True)
            shutil.copytree(stage_dir, staged_target)
            bundle_info["stagedDir"] = str(staged_target)
            base_validation = plan.get("validation") or validation_result([])
            report["validation"] = base_validation
            preview = dict(plan.get("preview") or {})
            preview["stringEdit"] = report
            preview["oldText"] = old_text
            preview["newText"] = value
            preview["targetTable"] = old_table
            preview["tableFile"] = table_file
            preview["summary"] = (
                f"{preview.get('summary') or ''} {summary}"
            ).strip()
            preview["validation"] = base_validation
            updated = update_plan(
                plan_id,
                preview=preview,
                validation=base_validation,
                metadata={"stringEdit": report},
                home=home,
            )

            def decorate(result: dict[str, Any]) -> dict[str, Any]:
                result["stringEdit"] = report
                result["oldText"] = old_text
                result["newText"] = value
                result["targetTable"] = old_table
                result["tableFile"] = table_file
                result["storage"] = old_storage
                result["oldStringId"] = old_id
                result["newStringId"] = new_id if old_storage == "external" else None
                result["allocatedNewId"] = report["allocatedNewId"]
                result["changed"] = report["changed"]
                result["sharedOldIdReferenceCount"] = report[
                    "sharedOldIdReferenceCount"
                ]
                result["sharedOldIdReferences"] = report["sharedOldIdReferences"]
                result["bundle"] = report.get("bundle", bundle_info)
                result["sourcePath"] = str(source)
                return result

            if apply:
                applied = apply_plan(
                    plan_id,
                    home=home,
                    workspace=workspace,
                    force=force,
                )
                try:
                    applied_metadata = dict(applied.get("metadata") or {})
                    applied_report = dict(
                        (applied_metadata.get("stringEdit") or report)
                    )
                    applied_bundle = (
                        (applied_metadata.get("stringEdit") or {}).get("bundle")
                        or bundle_info
                    )
                    report["bundle"] = applied_bundle
                    applied["stringEdit"] = applied_report
                    applied["bundle"] = applied_bundle
                except Exception:
                    pass
                try:
                    update_plan(
                        plan_id,
                        validation=base_validation,
                        home=home,
                    )
                except Exception:
                    pass
                return decorate(applied)
            return decorate(updated)
        finally:
            if stage_parent is not None and stage_parent.exists():
                shutil.rmtree(stage_parent, ignore_errors=True)


# Convenient aliases for callers using alternate names.
edit_string = string_edit
localized_string_edit = string_edit


__all__ = [
    "INLINE_ENCODINGS",
    "LANGUAGE_PATTERN",
    "MANIFEST_FILENAME",
    "MANIFEST_FORMAT_VERSION",
    "MAX_SHARED_REFERENCES",
    "STRING_TABLE_EXTENSIONS",
    "StringEditError",
    "check_plan_bundle_stamps",
    "edit_string",
    "has_bundle_plan",
    "localized_string_edit",
    "publish_plan_bundle",
    "read_bundle_manifest",
    "string_edit",
    "validate_plan_bundle",
]
