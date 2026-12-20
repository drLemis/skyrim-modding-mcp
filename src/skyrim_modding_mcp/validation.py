"""Plugin validation lint for masters, FormIDs, and asset references.

The validator scans the records stored in one target plugin. It reports
missing masters, unresolved FormID references, and missing model, texture,
and script assets. Asset checks use loose files and indexed archives with
loose precedence.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator

from .assets import find_asset_source
from .engine import Engine, EngineError
from .forward_refs import references_for_record
from .ids import hex24, normalize_asset_path, plugin_key
from .models import model_asset_path
from .suggestions import closest_matches
from .vmad import parse_vmad

DEFAULT_LIMIT = 100
MAX_LIMIT = 500
SEVERITIES = ("error", "warning", "info")
MODEL_SUBRECORDS = frozenset({b"MODL", b"MOD2", b"MOD3", b"MOD4"})


def _subrecord_text(raw: bytes) -> str | None:
    if not raw:
        return None
    candidate = raw.split(b"\x00", 1)[0]
    if not candidate:
        return None
    try:
        text = candidate.decode("utf-8")
    except UnicodeDecodeError:
        text = candidate.decode("cp1252", "replace")
    text = text.strip()
    if not text or len(text) > 512 or any(ord(ch) < 32 for ch in text):
        return None
    return text


def _subrecord_signature(subrecord: Any) -> bytes:
    signature = getattr(subrecord, "signature", b"")
    if isinstance(signature, (bytes, bytearray)):
        return bytes(signature).rstrip(b"\x00")
    return str(signature).rstrip("\x00").encode("ascii", "replace")


def _script_asset_path(name: str) -> str:
    norm = normalize_asset_path(name)
    if norm.endswith(".pex"):
        norm = norm[:-4]
    elif norm.endswith(".psc"):
        norm = norm[:-4]
    if norm.startswith("scripts/"):
        return norm + ".pex"
    return "scripts/" + norm + ".pex"


def _iter_vmad_scripts(parsed: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """Yield (field_path, script_name) for every script in a parsed VMAD."""
    for script in parsed.get("scripts") or []:
        if not isinstance(script, dict):
            continue
        name = str(script.get("name") or "").strip()
        if name:
            yield f"VMAD / {name}", name

    fragments = parsed.get("fragments")
    if not isinstance(fragments, dict):
        return

    for fragment in fragments.get("fragments") or []:
        if not isinstance(fragment, dict):
            continue
        name = str(fragment.get("scriptName") or "").strip()
        if not name:
            continue
        kind = str(fragment.get("kind") or "fragment").capitalize()
        index = fragment.get("index")
        if index is not None:
            yield f"VMAD / {kind} Fragment {index} / {name}", name
        else:
            yield f"VMAD / {kind} Fragment / {name}", name

    for alias_index, alias in enumerate(fragments.get("aliases") or []):
        if not isinstance(alias, dict):
            continue
        obj = alias.get("object")
        alias_id = obj.get("alias") if isinstance(obj, dict) else None
        if alias_id in (None, 0, 0xFFFF):
            alias_id = alias_index + 1
        for script in alias.get("scripts") or []:
            if not isinstance(script, dict):
                continue
            name = str(script.get("name") or "").strip()
            if name:
                yield f"VMAD / Alias {alias_id} / {name}", name


def _finding(
    *,
    severity: str,
    kind: str,
    identity: dict[str, Any],
    field_path: str,
    message: str,
    asset_path: str | None = None,
    raw_form_id: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "severity": severity,
        "kind": kind,
        "refId": identity.get("refId"),
        "objectId": identity.get("objectId"),
        "signature": identity.get("signature"),
        "editorId": identity.get("editorId"),
        "fieldPath": field_path,
    }
    if raw_form_id is not None:
        out["rawFormId"] = raw_form_id
    if asset_path is not None:
        out["assetPath"] = asset_path
    out["message"] = message
    return out


def _master_names(engine: Engine, plugin_key_value: str, row: dict[str, Any]) -> list[str]:
    try:
        handle = engine._get_plugin(plugin_key_value)
        masters = [str(master) for master in handle.masters]
        if masters:
            return masters
    except Exception:
        pass
    raw = row.get("masters")
    if isinstance(raw, str):
        try:
            values = json.loads(raw or "[]")
        except ValueError:
            values = []
    elif isinstance(raw, (list, tuple)):
        values = list(raw)
    else:
        values = []
    return [str(master) for master in values]


def validate_mod(
    engine: Engine,
    plugin: str,
    *,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Validate one active plugin and return bounded findings and counts.

    Each finding includes severity, kind, record identity, fieldPath, and
    assetPath when the finding concerns an asset. The summary includes total
    counts by severity and by finding kind.
    """
    with engine.lock:
        engine._require_configured()
        rows = engine._plugin_rows()
        key = plugin_key(plugin)
        row = rows.get(key)
        if row is None:
            names = [
                str(item["display_name"])
                for item in sorted(rows.values(), key=lambda item: int(item["load_index"]))
            ]
            raise EngineError(
                f"Plugin '{plugin}' is not in the active load order. "
                "Call skyrim_load_order to list active plugins.",
                suggestions=closest_matches(str(plugin), names, 5),
            )
        cap = max(1, min(int(limit), MAX_LIMIT))
        display = str(row["display_name"])
        data_dir = Path(engine.cfg.data_dir or "")
        conn = engine._db().conn

        findings: list[dict[str, Any]] = []
        warnings: list[str] = []
        seen: set[tuple[Any, ...]] = set()
        asset_cache: dict[str, bool] = {}

        def asset_exists(asset_path: str) -> bool:
            if asset_path not in asset_cache:
                source = find_asset_source(
                    data_dir, conn, asset_path, alias_meshes=False
                )
                asset_cache[asset_path] = bool(source.get("found"))
            return asset_cache[asset_path]

        def add(finding: dict[str, Any]) -> None:
            dedupe_key = (
                finding["kind"],
                finding["refId"],
                finding["fieldPath"],
                finding.get("assetPath"),
                finding.get("rawFormId"),
            )
            if dedupe_key in seen:
                return
            seen.add(dedupe_key)
            findings.append(finding)

        master_names = _master_names(engine, key, row)
        missing_masters: list[str] = []
        for master in master_names:
            if plugin_key(master) in rows:
                continue
            missing_masters.append(master)
            add(
                _finding(
                    severity="error",
                    kind="missing_master",
                    identity={
                        "refId": None,
                        "objectId": None,
                        "signature": "TES4",
                        "editorId": None,
                    },
                    field_path="TES4 / MAST",
                    asset_path=master,
                    message=(
                        f"Master {master} is not in the active load order."
                    ),
                )
            )

        record_rows = conn.execute(
            "SELECT r.plugin, r.origin, r.object_id, r.raw_form_id, r.signature, "
            "r.editor_id, r.base_form_id, r.model_path, "
            "p.display_name AS plugin_display, p.masters AS masters, "
            "p.load_index, p.light, p.mtime_ns AS plugin_mtime_ns "
            "FROM records r JOIN plugins p ON p.name = r.plugin "
            "WHERE r.plugin = ? ORDER BY r.object_id, r.raw_form_id",
            (key,),
        ).fetchall()

        for raw_row in record_rows:
            winner = dict(raw_row)
            origin = str(winner["origin"])
            object_id = int(winner["object_id"])
            signature = str(winner["signature"])
            identity = {
                "refId": engine._format_refid(origin, object_id, rows),
                "objectId": hex24(object_id),
                "signature": signature,
                "editorId": winner["editor_id"],
            }

            try:
                collected = references_for_record(engine, winner, rows=rows)
            except EngineError as exc:
                collected = None
                warnings.append(
                    f"{signature} {winner['editor_id'] or identity['refId']}: {exc}"
                )
            if collected is not None:
                for warning in collected.get("warnings") or []:
                    warnings.append(str(warning))
                for reference in collected.get("references") or []:
                    if reference.get("resolved"):
                        continue
                    path = str(reference.get("fieldPath") or "")
                    raw_form = str(reference.get("rawFormId") or "")
                    add(
                        _finding(
                            severity="error",
                            kind="unresolved_formid",
                            identity=identity,
                            field_path=path,
                            raw_form_id=raw_form,
                            message=(
                                f"FormID {raw_form} in {path} does not resolve "
                                "in the active load order."
                            ),
                        )
                    )

            try:
                _handle, record = engine._find_record(winner)
            except EngineError as exc:
                warnings.append(
                    f"{signature} {winner['editor_id'] or identity['refId']}: {exc}"
                )
                continue

            for index in range(int(record.subrecord_count())):
                try:
                    subrecord = record.subrecord_at(index)
                    raw = bytes(subrecord.raw_bytes)
                except Exception:
                    continue
                sub_signature = _subrecord_signature(subrecord)
                if sub_signature == b"VMAD":
                    try:
                        parsed = parse_vmad(raw, record_type=signature)
                    except Exception as exc:
                        warnings.append(
                            f"VMAD decode failed for {signature} "
                            f"{winner['editor_id'] or identity['refId']}: {exc}"
                        )
                        continue
                    for field_path, script_name in _iter_vmad_scripts(parsed):
                        asset_path = _script_asset_path(script_name)
                        if asset_exists(asset_path):
                            continue
                        add(
                            _finding(
                                severity="error",
                                kind="missing_script",
                                identity=identity,
                                field_path=field_path,
                                asset_path=asset_path,
                                message=(
                                    f"Script asset {asset_path} is missing."
                                ),
                            )
                        )
                    continue

                text = _subrecord_text(raw)
                if text is None:
                    continue
                lower = text.lower()
                field_path = sub_signature.decode("ascii", "replace")
                if sub_signature in MODEL_SUBRECORDS or lower.endswith(".nif"):
                    asset_path = model_asset_path(text)
                    if asset_exists(asset_path):
                        continue
                    add(
                        _finding(
                            severity="error",
                            kind="missing_model",
                            identity=identity,
                            field_path=field_path,
                            asset_path=asset_path,
                            message=f"Model asset {asset_path} is missing.",
                        )
                    )
                elif lower.endswith(".dds"):
                    asset_path = normalize_asset_path(text)
                    if not asset_path or asset_exists(asset_path):
                        continue
                    add(
                        _finding(
                            severity="error",
                            kind="missing_texture",
                            identity=identity,
                            field_path=field_path,
                            asset_path=asset_path,
                            message=f"Texture asset {asset_path} is missing.",
                        )
                    )
                elif lower.endswith((".pex", ".psc")):
                    asset_path = normalize_asset_path(text)
                    if not asset_path or asset_exists(asset_path):
                        continue
                    add(
                        _finding(
                            severity="error",
                            kind="missing_script",
                            identity=identity,
                            field_path=field_path,
                            asset_path=asset_path,
                            message=f"Script asset {asset_path} is missing.",
                        )
                    )

        by_severity = {severity: 0 for severity in SEVERITIES}
        by_kind: dict[str, int] = {}
        for finding in findings:
            severity = str(finding["severity"])
            by_severity[severity] = by_severity.get(severity, 0) + 1
            kind = str(finding["kind"])
            by_kind[kind] = by_kind.get(kind, 0) + 1

        total = len(findings)
        kept = findings[:cap]
        out: dict[str, Any] = {
            "ok": True,
            "plugin": display,
            "masters": master_names,
            "missingMasters": missing_masters,
            "count": len(kept),
            "totalFindings": total,
            "truncated": total > len(kept),
            "summary": {
                "total": total,
                "bySeverity": by_severity,
                "byKind": by_kind,
            },
            "findings": kept,
        }
        if warnings:
            unique_warnings = list(dict.fromkeys(warnings))
            out["warnings"] = unique_warnings[:50]
            if len(unique_warnings) > 50:
                out["warningsTruncated"] = True
        return out


__all__ = ["DEFAULT_LIMIT", "MAX_LIMIT", "validate_mod"]
