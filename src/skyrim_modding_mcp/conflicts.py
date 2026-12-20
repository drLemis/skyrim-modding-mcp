"""Find records overridden by multiple active plugins."""

from __future__ import annotations

from typing import Any

from .engine import Engine
from .ids import hex24, plugin_key

# Maximum field entries kept per change kind in one compact conflict summary.
FIELD_PREVIEW_LIMIT = 5
DEFAULT_LIMIT = 25
MAX_LIMIT = 100


def _short_change_summary(comparison: dict[str, Any]) -> dict[str, Any]:
    """Keep counts plus a bounded field-level preview from a compare result."""
    summary: dict[str, Any] = {
        "referencePlugin": comparison["referencePlugin"],
        "identical": bool(comparison["identical"]),
        "counts": dict(comparison["counts"]),
        "fieldLimit": FIELD_PREVIEW_LIMIT,
        "truncated": False,
    }
    for kind in ("added", "removed", "changed"):
        items = list(comparison[kind])
        kept: list[dict[str, Any]] = []
        for item in items[:FIELD_PREVIEW_LIMIT]:
            entry: dict[str, Any] = {
                "path": item["path"],
                "values": item["values"],
            }
            if "missing" in item:
                entry["missing"] = item["missing"]
            kept.append(entry)
        summary[kind] = kept
        if len(items) > FIELD_PREVIEW_LIMIT:
            summary["truncated"] = True
    return summary


def find_engine_conflicts(
    engine: Engine,
    *,
    plugin: str | None = None,
    signature: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Find records with more than one copy in the active load order.

    Each conflict calls ``Engine.compare_record`` for field-level changes and
    keeps a compact, bounded summary. ``plugin`` matches any active plugin
    copy. ``signature`` matches a four-letter record signature.
    """
    with engine.lock:
        engine._require_configured()
        cap = max(1, min(int(limit), MAX_LIMIT))
        sig = str(signature).strip().upper() if signature else ""
        plugin_filter = plugin_key(plugin) if plugin else ""

        having: list[str] = ["COUNT(DISTINCT r.plugin) > 1"]
        params: list[Any] = []
        if plugin_filter:
            having.append(
                "EXISTS (SELECT 1 FROM records rp "
                "JOIN plugins pp ON pp.name = rp.plugin "
                "WHERE rp.origin = r.origin AND rp.object_id = r.object_id "
                "AND rp.plugin = ? AND pp.load_index >= 0)"
            )
            params.append(plugin_filter)
        if sig:
            having.append(
                "EXISTS (SELECT 1 FROM records rs "
                "JOIN plugins ps ON ps.name = rs.plugin "
                "WHERE rs.origin = r.origin AND rs.object_id = r.object_id "
                "AND rs.signature = ? AND ps.load_index >= 0)"
            )
            params.append(sig)

        sql = (
            "SELECT r.origin, r.object_id, MAX(p.load_index) AS winner_index, "
            "COUNT(*) OVER () AS total_count "
            "FROM records r JOIN plugins p ON p.name = r.plugin "
            "WHERE p.load_index >= 0 "
            "GROUP BY r.origin, r.object_id "
            "HAVING " + " AND ".join(having) + " "
            "ORDER BY winner_index DESC, r.origin, r.object_id LIMIT ?"
        )
        params.append(cap)
        rows = engine._db().conn.execute(sql, params).fetchall()
        total = int(rows[0]["total_count"]) if rows else 0
        plugin_rows = engine._plugin_rows()
        results: list[dict[str, Any]] = []
        for row in rows:
            origin = str(row["origin"])
            object_id = int(row["object_id"])
            winner = engine._winner(origin, object_id)
            if winner is None:
                continue
            copies = engine._db().conn.execute(
                "SELECT r.plugin, r.signature, r.editor_id, p.display_name, p.load_index "
                "FROM records r JOIN plugins p ON p.name = r.plugin "
                "WHERE r.origin = ? AND r.object_id = ? AND p.load_index >= 0 "
                "ORDER BY p.load_index",
                (origin, object_id),
            ).fetchall()
            overriding: list[str] = []
            for copy in copies:
                display = str(copy["display_name"])
                if display not in overriding:
                    overriding.append(display)
            summary = engine._summary_from_record(
                "conflict", origin, object_id, dict(winner), plugin_rows
            )
            comparison = engine.compare_record(
                hex24(object_id), overriding, plugin=origin
            )
            results.append(
                {
                    "refId": summary["refId"],
                    "objectId": summary["objectId"],
                    "signature": summary["signature"],
                    "editorId": summary["editorId"],
                    "definitionPlugin": summary["definitionPlugin"],
                    "winningPlugin": summary["winningPlugin"],
                    "loadIndex": summary["loadIndex"],
                    "overridingPlugins": overriding,
                    "changeSummary": _short_change_summary(comparison),
                }
            )
        return {
            "ok": True,
            "count": len(results),
            "totalMatched": total,
            "returned": len(results),
            "truncated": total > len(results),
            "results": results,
        }
