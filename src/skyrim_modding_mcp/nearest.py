"""Spatial nearest-reference search over the cell placement cache."""

from __future__ import annotations

import math
from typing import Any

from .cells import (
    PLACEMENT_SIGS,
    _coordinates_payload,
    _placement_for_identity,
    _placement_payload,
    _worldspace_payload,
    ensure_cell_cache,
)
from .engine import Engine, EngineError

DEFAULT_LIMIT = 25
MAX_LIMIT = 200
DEFAULT_RADIUS = 1024.0
DISTANCE_EPSILON = 1e-9


def _finite_number(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise EngineError(f"{name} must be a number.") from None
    if not math.isfinite(number):
        raise EngineError(f"{name} must be a finite number.")
    return number


def _worldspace_identity(
    engine: Engine, worldspace: str, plugin: str | None
) -> tuple[str, int]:
    ident = engine._resolve_identity(worldspace, plugin)
    record = ident["record"]
    signature = str(record["signature"])
    if signature != "WRLD":
        raise EngineError(
            f"Worldspace {worldspace} resolves to a {signature} record, not a WRLD record."
        )
    return str(ident["origin"]), int(ident["object_id"])


def _source_reference(
    engine: Engine, conn: Any, ref: str, plugin: str | None
) -> tuple[dict[str, Any], tuple[str, int]]:
    ident = engine._resolve_identity(ref, plugin)
    record = ident["record"]
    signature = str(record["signature"])
    if signature not in PLACEMENT_SIGS:
        raise EngineError(
            f"Reference {ref} resolves to a {signature} record, not a REFR or ACHR reference."
        )
    origin = str(ident["origin"])
    object_id = int(ident["object_id"])
    placement = _placement_for_identity(conn, origin, object_id)
    if placement is None:
        raise EngineError(
            f"Reference {ref} has no indexed cell placement. "
            "Call skyrim_configure(full_rebuild=True) if the index changed."
        )
    if placement["world_origin"] is None or placement["world_object_id"] is None:
        raise EngineError(
            f"Reference {ref} is in an interior cell. "
            "Pass worldspace and x, y, and z coordinates for an interior search."
        )
    if (
        placement["x"] is None
        or placement["y"] is None
        or placement["z"] is None
    ):
        raise EngineError(f"Reference {ref} has no indexed coordinates.")
    return placement, (origin, object_id)


def nearest_refs_engine(
    engine: Engine,
    *,
    ref: str | None = None,
    worldspace: str | None = None,
    x: float | None = None,
    y: float | None = None,
    z: float | None = None,
    plugin: str | None = None,
    radius: float = DEFAULT_RADIUS,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Return placed references within a radius, sorted by distance."""
    ref_text = str(ref).strip() if ref is not None else None
    has_coordinates = x is not None or y is not None or z is not None
    if ref_text is not None:
        if worldspace is not None or has_coordinates:
            raise EngineError(
                "Pass either ref or worldspace with x, y, and z. Do not pass both."
            )
    else:
        if worldspace is None or str(worldspace).strip() == "":
            raise EngineError("Pass ref, or pass worldspace with x, y, and z.")
        if x is None or y is None or z is None:
            raise EngineError("x, y, and z are all required for a coordinate query.")

    radius_value = _finite_number(radius, "radius")
    if radius_value <= 0.0:
        raise EngineError("radius must be greater than 0.")
    try:
        limit_value = int(limit)
    except (TypeError, ValueError):
        raise EngineError("limit must be an integer.") from None
    cap = max(1, min(limit_value, MAX_LIMIT))

    with engine.lock:
        engine._require_configured()
        ensure_cell_cache(engine)
        conn = engine._db().conn
        rows = engine._plugin_rows()

        source_identity: tuple[str, int] | None = None
        source_payload: dict[str, Any] | None = None
        if ref_text is not None:
            placement, source_identity = _source_reference(
                engine, conn, ref_text, plugin
            )
            world_origin = str(placement["world_origin"])
            world_object_id = int(placement["world_object_id"])
            center_x = float(placement["x"])
            center_y = float(placement["y"])
            center_z = float(placement["z"])
            query_kind = "reference"
            source_payload = {
                "refId": engine._format_refid(
                    source_identity[0], source_identity[1], rows
                ),
                "signature": str(placement["signature"]),
                "editorId": placement["editor_id"],
                "coordinates": _coordinates_payload(placement),
            }
        else:
            world_text = str(worldspace).strip()
            world_origin, world_object_id = _worldspace_identity(
                engine, world_text, plugin
            )
            center_x = _finite_number(x, "x")
            center_y = _finite_number(y, "y")
            center_z = _finite_number(z, "z")
            query_kind = "coordinates"

        world_payload = _worldspace_payload(
            conn,
            rows,
            {
                "world_origin": world_origin,
                "world_object_id": world_object_id,
            },
        )

        min_x = center_x - radius_value
        max_x = center_x + radius_value
        min_y = center_y - radius_value
        max_y = center_y + radius_value
        min_z = center_z - radius_value
        max_z = center_z + radius_value
        sql = (
            "SELECT cp.* FROM cell_placements cp "
            "JOIN plugins p ON p.name = cp.plugin "
            "WHERE cp.world_origin = ? AND cp.world_object_id = ? "
            "AND cp.x IS NOT NULL AND cp.y IS NOT NULL AND cp.z IS NOT NULL "
            "AND cp.x BETWEEN ? AND ? AND cp.y BETWEEN ? AND ? "
            "AND cp.z BETWEEN ? AND ? "
            "AND NOT EXISTS ("
            "SELECT 1 FROM cell_placements cp2 "
            "JOIN plugins p2 ON p2.name = cp2.plugin "
            "WHERE cp2.origin = cp.origin AND cp2.object_id = cp.object_id "
            "AND p2.load_index > p.load_index)"
        )
        params = (
            world_origin,
            world_object_id,
            min_x,
            max_x,
            min_y,
            max_y,
            min_z,
            max_z,
        )

        matches: list[tuple[float, str, dict[str, Any]]] = []
        seen: set[tuple[str, int]] = set()
        for row in conn.execute(sql, params).fetchall():
            placement = dict(row)
            identity = (str(placement["origin"]), int(placement["object_id"]))
            if identity in seen:
                continue
            seen.add(identity)
            if source_identity is not None and identity == source_identity:
                continue
            dx = float(placement["x"]) - center_x
            dy = float(placement["y"]) - center_y
            dz = float(placement["z"]) - center_z
            distance = math.sqrt(dx * dx + dy * dy + dz * dz)
            if distance <= radius_value + DISTANCE_EPSILON:
                ref_id = engine._format_refid(
                    identity[0], identity[1], rows
                )
                matches.append((distance, ref_id, placement))

        matches.sort(key=lambda item: (item[0], item[1]))
        total_matched = len(matches)
        selected = matches[:cap]

        results: list[dict[str, Any]] = []
        for distance, _ref_id, placement in selected:
            payload = _placement_payload(engine, conn, rows, placement)
            results.append(
                {
                    "refId": payload["refId"],
                    "objectId": payload["objectId"],
                    "signature": payload["signature"],
                    "editorId": payload["editorId"],
                    "persistent": payload["persistent"],
                    "distance": round(distance, 4),
                    "coordinates": payload["coordinates"],
                    "cell": payload["cell"],
                    "base": payload["base"],
                    "sourcePlugin": payload["sourcePlugin"],
                    "winningPlugin": payload["winningPlugin"],
                    "definitionPlugin": payload["definitionPlugin"],
                }
            )

        out: dict[str, Any] = {
            "ok": True,
            "queryKind": query_kind,
            "worldspace": world_payload,
            "center": {
                "x": round(center_x, 4),
                "y": round(center_y, 4),
                "z": round(center_z, 4),
            },
            "radius": radius_value,
            "limit": cap,
            "totalMatched": total_matched,
            "count": len(results),
            "truncated": total_matched > len(results),
            "results": results,
        }
        if source_payload is not None:
            out["source"] = source_payload
        if not results:
            out["hint"] = "No indexed references are within the radius."
        return out
