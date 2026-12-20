"""Model path normalization, matching, and asset path helpers."""

from __future__ import annotations

import re
from fnmatch import fnmatchcase

from .ids import normalize_asset_path


def normalize_model_pattern(pattern: str) -> str:
    """Normalize a model lookup pattern to lowercase forward-slash form."""
    return normalize_asset_path(pattern)


def model_asset_path(model: str) -> str:
    """Return the Data-relative meshes asset path for a record model path."""
    norm = normalize_asset_path(model)
    if norm.startswith("meshes/"):
        return norm
    return "meshes/" + norm


def _path_variants(model: str) -> tuple[str, ...]:
    norm = normalize_asset_path(model)
    if not norm:
        return ()
    if norm.startswith("meshes/"):
        variants = [norm, norm[len("meshes/") :]]
    else:
        variants = [norm, "meshes/" + norm]
    return tuple(dict.fromkeys(variants))


def _pattern_variants(pattern: str) -> tuple[str, ...]:
    norm = normalize_model_pattern(pattern)
    if not norm:
        return ()
    if norm.startswith("meshes/"):
        variants = [norm, norm[len("meshes/") :]]
    else:
        variants = [norm, "meshes/" + norm]
    return tuple(dict.fromkeys(variants))


def has_wildcard(pattern: str) -> bool:
    """Return True when a model pattern contains glob wildcard syntax."""
    return any(char in str(pattern) for char in "*?[")


def model_pattern_matches(pattern: str, model_path: str) -> bool:
    """Return True when a record model path matches a pattern.

    Patterns are case-insensitive, accept either slash style, and may include
    an optional meshes/ prefix. A pattern with * or ? is matched as a glob.
    A pattern without wildcard syntax is matched as a substring.
    """
    if not str(model_path).strip():
        return False
    patterns = _pattern_variants(pattern)
    paths = _path_variants(model_path)
    if not patterns or not paths:
        return False
    if has_wildcard(pattern):
        return any(
            fnmatchcase(candidate, item)
            for item in patterns
            for candidate in paths
        )
    return any(item in candidate for item in patterns for candidate in paths)


def model_pattern_hint(pattern: str) -> str:
    """Return a literal lowercase substring from a pattern for SQL prefilters."""
    norm = normalize_model_pattern(pattern)
    if norm.startswith("meshes/"):
        norm = norm[len("meshes/") :]
    parts = re.split(r"[*?\[]", norm)
    return max(parts, key=len) if parts else ""
