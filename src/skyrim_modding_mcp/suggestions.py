"""Reusable close-match suggestions for failed lookups."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from difflib import SequenceMatcher

MAX_SUGGESTIONS = 5
DEFAULT_CUTOFF = 0.45


def _dedupe(candidates: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    items: list[str] = []
    for raw in candidates:
        if raw is None:
            continue
        value = str(raw).strip()
        if not value:
            continue
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        items.append(value)
    return items


def closest_matches(
    query: str,
    candidates: Iterable[str],
    limit: int = MAX_SUGGESTIONS,
    *,
    key: Callable[[str], str] | None = None,
    cutoff: float = DEFAULT_CUTOFF,
) -> list[str]:
    """Return up to limit close matches for query from candidate strings.

    Matching is case-insensitive. Exact matches rank first, then prefix and
    substring matches, then fuzzy ratio matches at or above cutoff. The
    original candidate text is returned.
    """
    text = str(query).strip()
    if not text:
        return []
    cap = max(1, int(limit))
    items = _dedupe(candidates)
    if not items:
        return []

    needle = text.lower()
    scored: list[tuple[int, float, int, str, str]] = []
    matcher = SequenceMatcher(None, needle, "")
    for value in items:
        target = str(key(value)) if key is not None else value
        low = target.strip().lower()
        if not low:
            continue
        if low == needle:
            rank, score = 0, 1.0
        elif low.startswith(needle):
            rank, score = 1, 0.95
        elif needle in low:
            rank, score = 2, 0.9
        elif low in needle:
            rank, score = 3, 0.85
        else:
            matcher.set_seq2(low)
            ratio = matcher.ratio()
            if ratio < cutoff:
                continue
            rank, score = 4, ratio
        scored.append((rank, -score, len(value), value.lower(), value))
    scored.sort()
    return [item[4] for item in scored[:cap]]


def closest_path_matches(
    query: str,
    paths: Iterable[str],
    limit: int = MAX_SUGGESTIONS,
    *,
    cutoff: float = DEFAULT_CUTOFF,
) -> list[str]:
    """Return close asset path matches, comparing full paths and basenames."""
    text = str(query).strip().replace("\\", "/").lower()
    if not text:
        return []
    cap = max(1, int(limit))
    items = _dedupe(paths)
    if not items:
        return []

    query_base = text.rsplit("/", 1)[-1]
    scored: list[tuple[int, float, int, str, str]] = []
    matcher = SequenceMatcher(None, query_base, "")
    for value in items:
        norm = value.replace("\\", "/").lower()
        base = norm.rsplit("/", 1)[-1]
        if norm == text:
            rank, score = 0, 1.0
        elif base == query_base:
            rank, score = 1, 0.98
        elif norm.startswith(text):
            rank, score = 2, 0.95
        elif base.startswith(query_base):
            rank, score = 3, 0.93
        elif text in norm:
            rank, score = 4, 0.9
        elif query_base in base:
            rank, score = 5, 0.88
        else:
            matcher.set_seq2(base)
            base_ratio = matcher.ratio()
            matcher.set_seq2(norm)
            path_ratio = matcher.ratio()
            ratio = max(base_ratio, path_ratio)
            if ratio < cutoff:
                continue
            rank, score = 6, ratio
        scored.append((rank, -score, len(value), norm, value))
    scored.sort()
    return [item[4] for item in scored[:cap]]
