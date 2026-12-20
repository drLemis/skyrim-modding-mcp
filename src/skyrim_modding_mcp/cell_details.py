"""Cell detail queries built on the cell placement cache."""

from __future__ import annotations

import json
import math
import struct
from typing import Any

from .cells import (
    PLACEMENT_SIGS,
    _base_payload,
    _definition,
    _display,
    _read_grid,
    _read_name,
    _round_coord,
    _sub_bytes,
    _worldspace_payload,
    ensure_cell_cache,
)
from .engine import Engine, EngineError
from .ids import hex24, origin_of_raw

CELL_FLAG_NAMES = (
    "Is Interior Cell",
    "Has Water",
    "Can Travel From Here",
    "No LOD Water",
    "Unknown 5",
    "Public Area",
    "Hand Changed",
    "Show Sky",
    "Use Sky Lighting",
)

LIGHTING_INHERIT_NAMES = (
    "Ambient Color",
    "Directional Color",
    "Fog Color",
    "Fog Near",
    "Fog Far",
    "Directional Rotation",
    "Directional Fade",
    "Clip Distance",
    "Fog Power",
    "Fog Max",
    "Light Fade Distances",
)


def _flag_payload(raw: int, names: tuple[str, ...]) -> dict[str, Any]:
    return {
        "raw": raw,
        "names": [name for bit, name in enumerate(names) if raw & (1 << bit)],
    }


def _round_float(value: float) -> float | None:
    if not math.isfinite(value):
        return None
    return round(float(value), 4)


def _color(raw: bytes, offset: int) -> dict[str, int]:
    return {
        "red": raw[offset],
        "green": raw[offset + 1],
        "blue": raw[offset + 2],
    }


def _parse_lighting(raw: bytes | None) -> dict[str, Any] | None:
    if raw is None or len(raw) < 12:
        return None
    out: dict[str, Any] = {
        "ambientColor": _color(raw, 0),
        "directionalColor": _color(raw, 4),
        "fogColorNear": _color(raw, 8),
    }
    if len(raw) >= 40:
        fog_near, fog_far, rot_xy, rot_z, fade, clip, power = struct.unpack_from(
            "<ffiifff", raw, 12
        )
        out["fogNear"] = _round_float(fog_near)
        out["fogFar"] = _round_float(fog_far)
        out["directionalRotation"] = {"xy": int(rot_xy), "z": int(rot_z)}
        out["directionalFade"] = _round_float(fade)
        out["fogClipDistance"] = _round_float(clip)
        out["fogPower"] = _round_float(power)
    if len(raw) >= 92:
        out["fogColorFar"] = _color(raw, 72)
        fog_max, fade_begin, fade_end, inherits = struct.unpack_from(
            "<fffI", raw, 76
        )
        out["fogMax"] = _round_float(fog_max)
        out["lightFadeBegin"] = _round_float(fade_begin)
        out["lightFadeEnd"] = _round_float(fade_end)
        out["inherits"] = _flag_payload(int(inherits), LIGHTING_INHERIT_NAMES)
    return out


def _form_raw(rec: Any, signature: bytes) -> int | None:
    raw = _sub_bytes(rec, signature)
    if raw is None or len(raw) < 4:
        return None
    value = int.from_bytes(raw[:4], "little")
    return value or None


def _form_payload(
    engine: Engine,
    rows: dict[str, dict],
    raw_form_id: int | None,
    source_record: dict[str, Any],
) -> dict[str, Any] | None:
    if raw_form_id is None:
        return None
    masters = [
        str(master).lower() for master in json.loads(source_record["masters"] or "[]")
    ]
    origin, object_id = origin_of_raw(
        raw_form_id, masters, str(source_record["plugin"])
    )
    out: dict[str, Any] = {
        "formId": engine._format_refid(origin, object_id, rows),
        "objectId": hex24(object_id),
        "sourcePlugin": _display(rows, origin),
    }
    winner = engine._winner(origin, object_id)
    if winner is None:
        out["resolved"] = False
        return out
    out["signature"] = str(winner["signature"])
    out["editorId"] = winner["editor_id"]
    name = engine._record_full_name(winner)
    if name is not None:
        out["name"] = name
    out["winningPlugin"] = str(winner["plugin_display"])
    out["resolved"] = True
    return out


def _cell_definition_row(
    conn: Any, origin: str, object_id: int
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT cd.*, p.display_name AS plugin_display, p.load_index "
        "FROM cell_definitions cd JOIN plugins p ON p.name = cd.plugin "
        "WHERE cd.signature = 'CELL' AND cd.origin = ? AND cd.object_id = ? "
        "ORDER BY p.load_index DESC LIMIT 1",
        (origin, object_id),
    ).fetchone()
    return dict(row) if row is not None else None


def _cell_info_payload(
    engine: Engine,
    ident: dict[str, Any],
    rows: dict[str, dict],
    conn: Any,
) -> dict[str, Any]:
    record = ident["record"]
    origin = str(ident["origin"])
    object_id = int(ident["object_id"])
    top = _cell_definition_row(conn, origin, object_id)
    definition = _definition(conn, rows, "CELL", origin, object_id)
    _, rec = engine._find_record(record)

    data_raw = _sub_bytes(rec, b"DATA") or b""
    flags_raw = int.from_bytes(data_raw[:2], "little") if data_raw else 0
    if top is not None:
        interior = bool(int(top["interior"]))
    else:
        interior = bool(flags_raw & 0x1) or _read_grid(rec) is None

    editor_id = record["editor_id"] or (
        definition["editorId"] if definition is not None else None
    )
    name = _read_name(rec)
    if name is None and definition is not None:
        name = definition["name"]

    worldspace = None
    grid = None
    if not interior:
        if top is not None and top["world_origin"] is not None:
            worldspace = _worldspace_payload(
                conn,
                rows,
                {
                    "world_origin": top["world_origin"],
                    "world_object_id": top["world_object_id"],
                },
            )
        if (
            top is not None
            and top["grid_x"] is not None
            and top["grid_y"] is not None
        ):
            grid = {"x": int(top["grid_x"]), "y": int(top["grid_y"])}
        else:
            raw_grid = _read_grid(rec)
            if raw_grid is not None:
                grid = {"x": raw_grid[0], "y": raw_grid[1]}

    lighting = _parse_lighting(_sub_bytes(rec, b"XCLL"))
    template = _form_payload(engine, rows, _form_raw(rec, b"LTMP"), record)
    if template is not None:
        if lighting is None:
            lighting = {}
        lighting["template"] = template

    xclw = _sub_bytes(rec, b"XCLW")
    water_height = None
    if xclw is not None and len(xclw) >= 4:
        water_height = _round_float(struct.unpack_from("<f", xclw, 0)[0])
    water_type = _form_payload(engine, rows, _form_raw(rec, b"XCWT"), record)
    has_water = bool(flags_raw & 0x2)
    water = None
    if has_water or water_height is not None or water_type is not None:
        water = {
            "hasWater": has_water,
            "height": water_height,
            "type": water_type,
        }

    location = _form_payload(engine, rows, _form_raw(rec, b"XLCN"), record)

    return {
        "formId": engine._format_refid(origin, object_id, rows),
        "objectId": hex24(object_id),
        "signature": "CELL",
        "editorId": editor_id,
        "name": name,
        "interior": interior,
        "flags": _flag_payload(flags_raw, CELL_FLAG_NAMES),
        "worldspace": worldspace,
        "grid": grid,
        "lighting": lighting,
        "water": water,
        "location": location,
        "definitionPlugin": _display(rows, origin),
        "winningPlugin": str(record["plugin_display"]),
    }


def cell_info_engine(
    engine: Engine,
    query: Any,
    plugin: str | None = None,
) -> dict[str, Any]:
    """Return detailed cell metadata for one CELL record."""
    with engine.lock:
        engine._require_configured()
        ensure_cell_cache(engine)
        ident = engine._resolve_identity(query, plugin)
        signature = str(ident["record"]["signature"])
        if signature != "CELL":
            raise EngineError(
                f"Query {query} resolves to a {signature} record, not a CELL. "
                "Pass an exact CELL EditorID or FormID."
            )
        rows = engine._plugin_rows()
        conn = engine._db().conn
        out: dict[str, Any] = {
            "ok": True,
            "query": str(query),
            "match": ident["match"],
        }
        out.update(_cell_info_payload(engine, ident, rows, conn))
        return out


def _position_payload(placement: dict[str, Any]) -> dict[str, float] | None:
    if (
        placement["x"] is None
        or placement["y"] is None
        or placement["z"] is None
    ):
        return None
    return {
        "x": _round_coord(placement["x"]),
        "y": _round_coord(placement["y"]),
        "z": _round_coord(placement["z"]),
    }


def _rotation_payload(placement: dict[str, Any]) -> dict[str, float | None] | None:
    if (
        placement["rot_x"] is None
        and placement["rot_y"] is None
        and placement["rot_z"] is None
    ):
        return None
    return {
        "x": _round_coord(placement["rot_x"]),
        "y": _round_coord(placement["rot_y"]),
        "z": _round_coord(placement["rot_z"]),
    }


def _base_with_name(
    engine: Engine,
    rows: dict[str, dict],
    placement: dict[str, Any],
    cache: dict[tuple[str, int], tuple[dict[str, Any] | None, str | None]],
) -> tuple[dict[str, Any] | None, str | None]:
    base_origin = placement["base_origin"]
    base_object_id = placement["base_object_id"]
    if base_origin is None or base_object_id is None:
        return None, None
    key = (str(base_origin), int(base_object_id))
    cached = cache.get(key)
    if cached is not None:
        payload, full_name = cached
        return (dict(payload) if payload is not None else None), full_name
    payload = _base_payload(engine, rows, placement)
    full_name = None
    if payload is not None and payload.get("resolved"):
        winner = engine._winner(key[0], key[1])
        if winner is not None:
            full_name = engine._record_full_name(winner)
            if full_name is not None:
                payload["name"] = full_name
    cache[key] = (dict(payload) if payload is not None else None, full_name)
    return payload, full_name


def _cell_placements(
    conn: Any,
    ident: dict[str, Any],
    top: dict[str, Any] | None,
    interior: bool,
) -> list[dict[str, Any]]:
    origin = str(ident["origin"])
    object_id = int(ident["object_id"])
    if interior:
        where = "(cp.cell_origin = ? AND cp.cell_object_id = ?)"
        params: list[Any] = [origin, object_id]
    else:
        clauses: list[str] = []
        params = []
        if (
            top is not None
            and top["world_origin"] is not None
            and top["world_object_id"] is not None
            and top["grid_x"] is not None
            and top["grid_y"] is not None
        ):
            # Persistent worldspace references have no cell identity. Their
            # grid comes from their coordinates.
            clauses.append(
                "(cp.world_origin = ? AND cp.world_object_id = ? AND "
                "cp.grid_x = ? AND cp.grid_y = ?)"
            )
            params.extend(
                [
                    top["world_origin"],
                    int(top["world_object_id"]),
                    int(top["grid_x"]),
                    int(top["grid_y"]),
                ]
            )
        clauses.append("(cp.cell_origin = ? AND cp.cell_object_id = ?)")
        params.extend([origin, object_id])
        where = " OR ".join(clauses)
    sql = (
        "SELECT cp.*, p.display_name AS plugin_display, p.load_index "
        "FROM cell_placements cp JOIN plugins p ON p.name = cp.plugin "
        "WHERE " + where + " "
        "ORDER BY p.load_index DESC, cp.object_id, cp.plugin"
    )
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def cell_refs_engine(
    engine: Engine,
    query: Any,
    plugin: str | None = None,
    signature: str | None = None,
    name: str | None = None,
    base: str | None = None,
    base_object: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """List placed references in one CELL with optional combined filters."""
    with engine.lock:
        engine._require_configured()
        ensure_cell_cache(engine)
        ident = engine._resolve_identity(query, plugin)
        cell_signature = str(ident["record"]["signature"])
        if cell_signature != "CELL":
            raise EngineError(
                f"Query {query} resolves to a {cell_signature} record, not a CELL. "
                "Pass an exact CELL EditorID or FormID."
            )
        rows = engine._plugin_rows()
        conn = engine._db().conn
        cell_info = _cell_info_payload(engine, ident, rows, conn)
        top = _cell_definition_row(
            conn, str(ident["origin"]), int(ident["object_id"])
        )

        sig_filter = str(signature).strip().upper() if signature is not None else ""
        name_filter = str(name).strip().lower() if name is not None else ""
        base_origin: str | None = None
        base_object_id: int | None = None
        base_query: str | None = None
        if (
            base is not None
            and base_object is not None
            and str(base).strip()
            and str(base_object).strip()
        ):
            raise EngineError("Pass base or base_object, not both.")
        effective_base = (
            base if base is not None and str(base).strip() else base_object
        )
        if effective_base is not None and str(effective_base).strip():
            base_query = str(effective_base).strip()
            base_ident = engine._resolve_identity(base_query, None)
            base_origin = str(base_ident["origin"])
            base_object_id = int(base_ident["object_id"])

        cell_summary = {
            key: cell_info[key]
            for key in (
                "formId",
                "objectId",
                "editorId",
                "name",
                "interior",
                "worldspace",
                "grid",
            )
        }
        base_cache: dict[
            tuple[str, int], tuple[dict[str, Any] | None, str | None]
        ] = {}
        seen: set[tuple[str, int]] = set()
        matched: list[dict[str, Any]] = []
        for placement in _cell_placements(
            conn, ident, top, bool(cell_info["interior"])
        ):
            identity = (str(placement["origin"]), int(placement["object_id"]))
            if identity in seen:
                continue
            seen.add(identity)
            placement_sig = str(placement["signature"])
            if placement_sig not in PLACEMENT_SIGS:
                continue
            if sig_filter and placement_sig != sig_filter:
                continue
            if base_origin is not None and base_object_id is not None:
                if (
                    placement["base_origin"] != base_origin
                    or placement["base_object_id"] is None
                    or int(placement["base_object_id"]) != base_object_id
                ):
                    continue
            base_payload, base_name = _base_with_name(
                engine, rows, placement, base_cache
            )
            if name_filter:
                ref_editor = str(placement["editor_id"] or "").lower()
                base_editor = (
                    str(base_payload.get("editorId") or "").lower()
                    if base_payload is not None
                    else ""
                )
                base_full = str(base_name or "").lower()
                if (
                    name_filter not in ref_editor
                    and name_filter not in base_editor
                    and name_filter not in base_full
                ):
                    continue
            plugin_display = str(placement["plugin_display"])
            matched.append(
                {
                    "refId": engine._format_refid(identity[0], identity[1], rows),
                    "objectId": hex24(identity[1]),
                    "signature": placement_sig,
                    "editorId": placement["editor_id"],
                    "persistent": bool(int(placement["persistent"])),
                    "base": base_payload,
                    "position": _position_payload(placement),
                    "rotation": _rotation_payload(placement),
                    "sourcePlugin": plugin_display,
                    "winningPlugin": plugin_display,
                    "definitionPlugin": _display(rows, identity[0]),
                }
            )

        cap = max(1, min(int(limit), 500))
        selected = matched[:cap]
        out: dict[str, Any] = {
            "ok": True,
            "query": str(query),
            "match": ident["match"],
            "cell": cell_summary,
            "filters": {
                "signature": sig_filter or None,
                "name": name_filter or None,
                "base": base_query,
            },
            "totalMatched": len(matched),
            "count": len(selected),
            "truncated": len(matched) > len(selected),
            "references": selected,
        }
        if not selected:
            out["hint"] = "No placed references match the cell and filters."
        return out
