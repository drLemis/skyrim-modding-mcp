"""Canonical lookup result helpers for authoring tool modules."""

from __future__ import annotations

from typing import Any


def _canonicalize_lookup(engine: Any, result: Any) -> Any:
    """Return a lookup result whose origin uses the on-disk plugin display name."""
    if not isinstance(result, dict):
        return result
    origin = result.get("origin")
    display_name = getattr(engine, "_display_name", None)
    if not isinstance(origin, str) or not callable(display_name):
        return result
    try:
        canonical = display_name(origin)
    except Exception:
        canonical = origin
    if not isinstance(canonical, str) or not canonical or canonical == origin:
        return result
    updated = dict(result)
    updated["origin"] = canonical
    record = updated.get("record")
    if isinstance(record, dict) and isinstance(record.get("origin"), str):
        record = dict(record)
        record["origin"] = canonical
        updated["record"] = record
    return updated


def resolve_lookup(
    engine: Any,
    query: Any,
    *,
    identity_method: str = "_resolve_identity",
) -> Any:
    """Resolve one query with the engine lock and canonicalize the origin name."""
    lookup = getattr(engine, identity_method, None)
    if lookup is None:
        lookup = getattr(engine, "_resolve_identity")
    lock = getattr(engine, "lock", None)
    if lock is not None:
        with lock:
            result = lookup(query)
    else:
        result = lookup(query)
    return _canonicalize_lookup(engine, result)
