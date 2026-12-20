"""NIF texture usage graph: map model and texture paths to NIFs and records."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from .assets import AssetError, find_asset_source, read_asset
from .engine import Engine, EngineError
from .ids import hex24, normalize_asset_path, safe_relative_parts
from .index_features import (
    FeatureContext,
    register_feature,
    registered_features,
)
from .models import model_asset_path
from .nif import NifError, parse_nif

FEATURE_NAME = "nif_texture_usage"
TABLE = "asset_usage_nif_textures"
MAX_GROUPS_DEFAULT = 50
MAX_GROUPS_LIMIT = 200
MAX_RECORDS_PER_NIF = 200

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE}(
    nif_path TEXT NOT NULL,
    texture_path TEXT NOT NULL,
    PRIMARY KEY(nif_path, texture_path)
);
CREATE INDEX IF NOT EXISTS idx_{TABLE}_texture ON {TABLE}(texture_path);
"""


def extract_texture_references(parsed: dict) -> list[str]:
    """Return sorted unique normalized texture paths referenced by a parsed NIF."""
    refs: set[str] = set()
    for block in parsed.get("parsed", []):
        data = block.get("data") or {}
        candidates: list[Any] = []
        textures = data.get("textures")
        if isinstance(textures, list):
            candidates.extend(textures)
        for key in ("sourceTexture", "greyscaleTexture"):
            value = data.get(key)
            if value:
                candidates.append(value)
        for value in candidates:
            if not isinstance(value, str):
                continue
            norm = normalize_asset_path(value)
            if norm:
                refs.add(norm)
    return sorted(refs)


def load_nif_texture_references(
    data_dir: Path,
    conn: sqlite3.Connection,
    asset_path: str,
) -> list[str] | None:
    """Read and parse one NIF asset and return its texture references.

    Loose files win over archive entries. Return None when the asset is missing
    or cannot be decoded as a NIF.
    """
    try:
        data, _source, _resolved, _requested = read_asset(
            data_dir, conn, asset_path, alias_meshes=False
        )
    except (AssetError, OSError):
        return None
    try:
        parsed = parse_nif(bytes(data))
    except NifError:
        return None
    return extract_texture_references(parsed)


def texture_query_candidates(path: str) -> list[str]:
    """Return normalized texture path variants with and without textures/."""
    norm = normalize_asset_path(path)
    if not norm:
        return []
    candidates = [norm]
    if norm.startswith("textures/"):
        stripped = norm[len("textures/") :]
        if stripped:
            candidates.append(stripped)
    else:
        candidates.append("textures/" + norm)
    return list(dict.fromkeys(candidates))


def _build_feature(ctx: FeatureContext) -> None:
    conn = ctx.conn
    data_dir = ctx.data_dir
    if data_dir is None or not Path(data_dir).is_dir():
        return
    rows = conn.execute(
        "SELECT DISTINCT model_path FROM records "
        "WHERE model_path IS NOT NULL AND model_path != ''"
    ).fetchall()
    asset_paths = sorted(
        {model_asset_path(str(row["model_path"])) for row in rows}
    )
    batch: list[tuple[str, str]] = []
    for asset_path in asset_paths:
        refs = load_nif_texture_references(data_dir, conn, asset_path)
        if not refs:
            continue
        for texture in refs:
            batch.append((asset_path, texture))
        if len(batch) >= 1000:
            conn.executemany(
                f"INSERT OR REPLACE INTO {TABLE}(nif_path, texture_path) VALUES(?, ?)",
                batch,
            )
            batch.clear()
    if batch:
        conn.executemany(
            f"INSERT OR REPLACE INTO {TABLE}(nif_path, texture_path) VALUES(?, ?)",
            batch,
        )


def register_feature_cache() -> None:
    """Register the NIF texture usage feature cache once per process."""
    if any(spec.name == FEATURE_NAME for spec in registered_features()):
        return
    register_feature(
        FEATURE_NAME,
        _build_feature,
        tables=(TABLE,),
        schema=SCHEMA,
        description="Texture references extracted from indexed model NIF assets.",
    )


def _classify_query(query: str) -> tuple[str, str]:
    raw = str(query).strip().strip('"')
    if not raw:
        raise EngineError("Asset usage query is empty.")
    norm = normalize_asset_path(raw)
    if not norm:
        raise EngineError("Asset usage query is empty.")
    try:
        safe_relative_parts(norm)
    except ValueError as exc:
        raise EngineError(str(exc)) from exc
    if norm.endswith(".nif"):
        return "model", model_asset_path(norm)
    if norm.endswith(".dds"):
        return "texture", norm
    raise EngineError(
        f"Query must be a .nif model path or a .dds texture path: {raw}"
    )


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _records_for_models(
    engine: Engine,
    asset_paths: set[str],
) -> dict[str, list[dict[str, Any]]]:
    """Return winning records grouped by normalized model asset path."""
    out: dict[str, list[dict[str, Any]]] = {path: [] for path in asset_paths}
    if not asset_paths:
        return out
    conn = engine._db().conn
    rows = engine._plugin_rows()
    basenames = sorted({path.rsplit("/", 1)[-1] for path in asset_paths})
    where = ["r.model_path IS NOT NULL", "r.model_path != ''"]
    params: list[Any] = []
    if len(basenames) <= 50:
        clauses: list[str] = []
        for base in basenames:
            clauses.append("lower(r.model_path) LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(base)}%")
        where.append("(" + " OR ".join(clauses) + ")")
    sql = (
        "SELECT r.origin, r.object_id, r.raw_form_id, r.signature, r.editor_id, "
        "r.model_path, p.display_name AS plugin_display, p.load_index "
        "FROM records r JOIN plugins p ON p.name = r.plugin WHERE "
        + " AND ".join(where)
        + " ORDER BY p.load_index DESC, r.object_id, r.plugin"
    )
    seen: dict[str, set[tuple[str, int]]] = {path: set() for path in asset_paths}
    for row in conn.execute(sql, params):
        asset_path = model_asset_path(str(row["model_path"]))
        if asset_path not in out:
            continue
        origin = str(row["origin"])
        object_id = int(row["object_id"])
        identity = (origin, object_id)
        if identity in seen[asset_path]:
            continue
        seen[asset_path].add(identity)
        source_plugin = str(row["plugin_display"])
        origin_row = rows.get(origin)
        definition = (
            str(origin_row["display_name"]) if origin_row is not None else origin
        )
        item: dict[str, Any] = {
            "refId": engine._format_refid(origin, object_id, rows),
            "objectId": hex24(object_id),
            "signature": str(row["signature"]),
            "editorId": row["editor_id"],
            "sourcePlugin": source_plugin,
        }
        if definition.lower() != source_plugin.lower():
            item["definitionPlugin"] = definition
        out[asset_path].append(item)
    return out


def _nif_group(
    engine: Engine,
    data_dir: Path,
    asset_path: str,
    records: list[dict[str, Any]],
    *,
    textures: list[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    truncated = False
    if len(records) > MAX_RECORDS_PER_NIF:
        records = records[:MAX_RECORDS_PER_NIF]
        truncated = True
    conn = engine._db().conn
    group: dict[str, Any] = {
        "nif": asset_path,
        "source": find_asset_source(data_dir, conn, asset_path),
        "recordCount": len(records),
        "records": records,
    }
    if textures is not None:
        group["textures"] = textures
    if truncated:
        group["recordsTruncated"] = True
    return group, truncated


def find_asset_usage(
    engine: Engine,
    query: str,
    *,
    limit: int = MAX_GROUPS_DEFAULT,
) -> dict[str, Any]:
    """Map a model or texture path to matching NIF assets and records."""
    with engine.lock:
        engine._require_configured()
        kind, target = _classify_query(query)
        cap = max(1, min(int(limit), MAX_GROUPS_LIMIT))
        data_dir = Path(engine.cfg.data_dir or "")
        conn = engine._db().conn
        truncated = False
        groups: list[dict[str, Any]] = []

        if kind == "model":
            records_by_nif = _records_for_models(engine, {target})
            records = records_by_nif.get(target, [])
            source = find_asset_source(data_dir, conn, target)
            textures = load_nif_texture_references(data_dir, conn, target)
            if source.get("found") or records:
                group, group_truncated = _nif_group(
                    engine,
                    data_dir,
                    target,
                    records,
                    textures=textures if textures is not None else [],
                )
                groups.append(group)
                truncated = truncated or group_truncated
            return {
                "ok": True,
                "query": str(query),
                "queryType": "model",
                "model": target,
                "count": len(groups),
                "recordCount": sum(group["recordCount"] for group in groups),
                "truncated": truncated,
                "results": groups,
            }

        register_feature_cache()
        engine.ensure_feature_cache(FEATURE_NAME)
        candidates = texture_query_candidates(target)
        placeholders = ",".join("?" for _ in candidates)
        nif_rows = conn.execute(
            f"SELECT DISTINCT nif_path FROM {TABLE} "
            f"WHERE texture_path IN ({placeholders}) ORDER BY nif_path",
            candidates,
        ).fetchall()
        nif_paths = [str(row["nif_path"]) for row in nif_rows]
        if len(nif_paths) > cap:
            nif_paths = nif_paths[:cap]
            truncated = True
        records_by_nif = _records_for_models(engine, set(nif_paths))
        for nif_path in nif_paths:
            group, group_truncated = _nif_group(
                engine, data_dir, nif_path, records_by_nif.get(nif_path, [])
            )
            groups.append(group)
            truncated = truncated or group_truncated
        return {
            "ok": True,
            "query": str(query),
            "queryType": "texture",
            "texture": target,
            "count": len(groups),
            "recordCount": sum(group["recordCount"] for group in groups),
            "truncated": truncated,
            "results": groups,
        }
