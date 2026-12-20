"""Resolve and read assets from loose Data files and indexed archives."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import bethkit as bk

from .ids import archive_key, normalize_asset_path, safe_relative_parts


class AssetError(ValueError):
    """Raised when an asset path is unsafe, unreadable, or not found."""


class AssetNotFound(AssetError):
    """Raised when an asset is not present as a loose file or archive entry."""


def _probe_asset(
    data_dir: Path, conn: sqlite3.Connection, asset_path: str
) -> tuple[tuple[str, ...], dict[str, Any] | None, list[dict[str, Any]]]:
    try:
        parts = safe_relative_parts(asset_path)
    except ValueError as exc:
        raise AssetError(str(exc)) from exc
    loose: dict[str, Any] | None = None
    candidate = data_dir.joinpath(*parts)
    try:
        if candidate.is_file():
            loose = {"path": str(candidate), "size": int(candidate.stat().st_size)}
    except OSError:
        loose = None
    rows = conn.execute(
        "SELECT e.archive, e.raw_path, e.size, a.display_name AS archive_display, "
        "a.path AS archive_path, a.mtime_ns AS archive_mtime_ns "
        "FROM entries e JOIN archives a ON a.name = e.archive "
        "WHERE e.path = ? ORDER BY a.display_name",
        (asset_path,),
    ).fetchall()
    return parts, loose, [dict(row) for row in rows]


def locate_asset(
    data_dir: Path,
    conn: sqlite3.Connection,
    path: str,
    *,
    archive: str | None = None,
    alias_meshes: bool = True,
) -> dict[str, Any]:
    """Locate an asset in loose files and indexed archives.

    Loose files are reported first and win when no archive is requested. A
    model path without a meshes/ prefix retries with meshes/ prepended.
    """
    requested = normalize_asset_path(path)
    if not requested:
        raise AssetError("Asset path is empty.")
    norm = requested
    alias_used = False
    parts, loose, archives = _probe_asset(data_dir, conn, norm)
    if (
        loose is None
        and not archives
        and alias_meshes
        and not norm.startswith("meshes/")
    ):
        alt = "meshes/" + norm
        alt_parts, alt_loose, alt_archives = _probe_asset(data_dir, conn, alt)
        if alt_loose is not None or alt_archives:
            norm = alt
            alias_used = True
            parts, loose, archives = alt_parts, alt_loose, alt_archives

    if archive:
        wanted = archive_key(archive)
        matches = [
            row
            for row in archives
            if archive_key(str(row["archive_display"])) == wanted
            or str(row["archive"]).lower() == wanted
        ]
        if not matches:
            available = sorted({str(row["archive_display"]) for row in archives})
            if available:
                raise AssetError(
                    f"Archive '{archive}' does not contain {norm}. "
                    f"Available matches: {available}."
                )
            raise AssetError(
                f"Archive '{archive}' does not contain {norm}; "
                "no indexed archive has that path."
            )
        archives = matches

    return {
        "path": norm,
        "requestedPath": requested if alias_used else None,
        "parts": parts,
        "loose": loose,
        "archives": archives,
    }


def _choose_source(
    location: dict[str, Any], archive: str | None = None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if archive:
        if location["archives"]:
            row = location["archives"][0]
            return {"kind": "archive", "archive": str(row["archive_display"])}, row
        return None, None
    if location["loose"] is not None:
        return {"kind": "loose", "path": str(location["loose"]["path"])}, None
    if location["archives"]:
        row = location["archives"][0]
        return {"kind": "archive", "archive": str(row["archive_display"])}, row
    return None, None


def find_asset_source(
    data_dir: Path,
    conn: sqlite3.Connection,
    path: str,
    *,
    archive: str | None = None,
    alias_meshes: bool = True,
) -> dict[str, Any]:
    """Return a compact source summary without reading asset bytes.

    The result has found=True and kind="loose" or kind="archive". Loose files
    win over archive entries unless archive names one archive.
    """
    try:
        location = locate_asset(
            data_dir, conn, path, archive=archive, alias_meshes=alias_meshes
        )
    except AssetError:
        return {"found": False}
    source, _ = _choose_source(location, archive)
    if source is None:
        return {"found": False}
    out: dict[str, Any] = {"found": True, **source}
    if location["requestedPath"] is not None:
        out["requestedPath"] = location["requestedPath"]
    return out


def read_asset(
    data_dir: Path,
    conn: sqlite3.Connection,
    path: str,
    *,
    archive: str | None = None,
    alias_meshes: bool = True,
) -> tuple[bytes, dict[str, Any], str, str | None]:
    """Read one asset from a loose file or indexed archive.

    Returns (data, source, resolved_path, requested_path). Loose files win
    unless archive names one archive.
    """
    location = locate_asset(
        data_dir, conn, path, archive=archive, alias_meshes=alias_meshes
    )
    source, row = _choose_source(location, archive)
    if source is None:
        raise AssetNotFound(
            f"Asset not found as a loose file or in indexed archives: {location['path']}"
        )
    if source["kind"] == "loose":
        try:
            data = Path(source["path"]).read_bytes()
        except OSError as exc:
            raise AssetError(
                f"Cannot read loose file {source['path']}: {exc}"
            ) from exc
    else:
        assert row is not None
        archive_path = Path(str(row["archive_path"]))
        if not archive_path.is_file():
            raise AssetError(f"Archive file is missing: {archive_path}")
        handle = bk.Archive.open(archive_path)
        try:
            data = handle.extract(str(row["raw_path"]))
            if data is None:
                data = handle.extract(location["path"])
        finally:
            handle.close()
        if data is None:
            raise AssetError(
                f"Archive {source['archive']} does not yield data for {location['path']}."
            )
    return bytes(data), source, location["path"], location["requestedPath"]
