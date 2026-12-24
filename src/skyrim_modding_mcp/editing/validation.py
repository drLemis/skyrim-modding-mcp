"""Validation hooks and the built-in bethkit plugin re-open validator."""

from __future__ import annotations

import inspect
import tempfile
from pathlib import Path
from typing import Any, Callable

Validator = Callable[..., Any]

PLUGIN_SUFFIXES = (".esm", ".esp", ".esl")
SEVERITIES = ("error", "warning", "info")

_VALIDATORS: dict[str, dict[str, Any]] = {}


def register_validator(
    name: str,
    fn: Validator,
    *,
    extensions: list[str] | tuple[str, ...] | set[str] | None = None,
    replace: bool = False,
) -> None:
    """Register a validator called with ``(path, context)`` or ``(path,)``.

    The validator may return None, a string, a finding dict, or a list of
    finding dicts/strings. When ``extensions`` is set it only runs for matching
    target suffixes.
    """
    if not name or not callable(fn):
        raise ValueError("Validator needs a name and a callable.")
    if name in _VALIDATORS and not replace:
        raise ValueError(f"Validator already registered: {name}")
    suffix_set = (
        {ext.lower() if ext.startswith(".") else f".{ext.lower()}" for ext in extensions}
        if extensions
        else None
    )
    _VALIDATORS[name] = {"fn": fn, "extensions": suffix_set}


def unregister_validator(name: str) -> None:
    _VALIDATORS.pop(name, None)


def clear_validators() -> None:
    _VALIDATORS.clear()


def _normalize_finding(raw: Any, validator_name: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return {
            "severity": "error",
            "kind": validator_name,
            "message": raw,
            "validator": validator_name,
        }
    if not isinstance(raw, dict):
        raw = {"message": str(raw)}
    finding = dict(raw)
    severity = str(finding.get("severity") or "error").lower()
    if severity not in SEVERITIES:
        severity = "error"
    finding["severity"] = severity
    finding.setdefault("kind", validator_name)
    finding.setdefault("message", str(finding.get("kind") or validator_name))
    finding.setdefault("validator", validator_name)
    return finding


def _extract_findings(result: Any, validator_name: str) -> list[dict[str, Any]]:
    if result is None:
        return []
    items: list[Any]
    if isinstance(result, dict):
        if "findings" in result and isinstance(result["findings"], (list, tuple)):
            items = list(result["findings"])
        elif "message" in result or "severity" in result or "kind" in result:
            items = [result]
        elif result.get("ok") is False:
            items = [{"severity": "error", "message": result.get("error") or "Validation failed."}]
        else:
            items = []
    elif isinstance(result, (list, tuple)):
        items = list(result)
    else:
        items = [result]
    findings = []
    for item in items:
        normalized = _normalize_finding(item, validator_name)
        if normalized is not None:
            findings.append(normalized)
    return findings


def _call_validator(fn: Validator, path: Path, context: dict[str, Any]) -> Any:
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(path, context)
    positional = [
        param
        for param in signature.parameters.values()
        if param.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(
        param.kind == inspect.Parameter.VAR_POSITIONAL
        for param in signature.parameters.values()
    )
    if len(positional) >= 2 or has_varargs:
        return fn(path, context)
    return fn(path)


def run_validators(
    path: Path,
    *,
    target_path: Path | None = None,
    plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run all applicable validators against a file on disk."""
    check_path = Path(path)
    resolved_target = Path(target_path) if target_path is not None else check_path
    context: dict[str, Any] = {
        "targetPath": str(resolved_target),
        "validationPath": str(check_path),
        "planId": plan.get("planId") if plan else None,
        "plan": plan,
    }
    findings: list[dict[str, Any]] = []
    suffix = resolved_target.suffix.lower()
    for name, entry in list(_VALIDATORS.items()):
        extensions = entry.get("extensions")
        if extensions and suffix not in extensions:
            continue
        try:
            result = _call_validator(entry["fn"], check_path, context)
        except Exception as exc:
            findings.append(
                {
                    "severity": "error",
                    "kind": "validator_error",
                    "message": f"Validator {name} failed: {type(exc).__name__}: {exc}",
                    "validator": name,
                }
            )
            continue
        findings.extend(_extract_findings(result, name))
    return validation_result(findings)


def validation_result(findings: list[dict[str, Any]] | None) -> dict[str, Any]:
    items = [dict(item) for item in (findings or [])]
    counts = {severity: 0 for severity in SEVERITIES}
    for finding in items:
        severity = str(finding.get("severity") or "error").lower()
        counts[severity if severity in counts else "error"] += 1
    return {
        "ok": counts["error"] == 0,
        "findings": items,
        "summary": {
            "total": len(items),
            "errors": counts["error"],
            "warnings": counts["warning"],
            "info": counts["info"],
        },
    }


def validate_draft_bytes(
    target_path: Path,
    draft: bytes,
    *,
    plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate draft bytes by writing a temporary file and re-opening it."""
    suffix = target_path.suffix or ".tmp"
    with tempfile.TemporaryDirectory(prefix="skyrim-mcp-edit-") as folder:
        temp_path = Path(folder) / f"draft{suffix}"
        temp_path.write_bytes(draft)
        context_plan = dict(plan) if plan else {"planId": None}
        context_plan["draftValidation"] = True
        return run_validators(temp_path, target_path=target_path, plan=context_plan)


def _walk_group(group: Any) -> int:
    count = 0
    group_type = beth_group_type()
    for child in group:
        if isinstance(child, group_type):
            count += _walk_group(child)
        else:
            count += 1
            subrecord_count = getattr(child, "subrecord_count", None)
            if callable(subrecord_count):
                total = int(subrecord_count())
            elif subrecord_count is not None:
                total = int(subrecord_count)
            else:
                total = 0
            for index in range(total):
                child.subrecord_at(index)
    return count


def beth_group_type() -> type:
    import bethkit as bk

    return bk.Group


def bethkit_plugin_validator(path: Path, context: dict[str, Any]) -> list[dict[str, Any]]:
    """Re-open a plugin with bethkit and walk all groups and records."""
    target = Path(context.get("targetPath") or path)
    if target.suffix.lower() not in PLUGIN_SUFFIXES:
        return []
    try:
        import bethkit as bk

        with bk.Plugin.open(Path(path), bk.Game.SKYRIM_SE) as plugin:
            masters = list(plugin.masters or [])
            groups = list(plugin.groups)
            for group in groups:
                _walk_group(group)
            if not groups:
                # Header-only plugins are readable; no extra requirement.
                pass
            _ = masters
    except Exception as exc:
        return [
            {
                "severity": "error",
                "kind": "invalid_plugin",
                "message": f"Failed to reopen plugin: {type(exc).__name__}: {exc}",
            }
        ]
    return []


register_validator("bethkit-plugin", bethkit_plugin_validator, extensions=list(PLUGIN_SUFFIXES))
