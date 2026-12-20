"""Audit NIF and PEX parsers against a Skyrim Special Edition install.

Usage:
    uv run python scripts/audit_vanilla.py [GAME_OR_DATA_PATH] [--json] [--deep-geometry]

The script scans each .bsa and .ba2 archive in the Data root and all loose
files below Data. It parses each NIF with parse_nif and checks that every
decoded block is complete and has no error. It parses each PEX with parse_pex
and counts its objects, functions, properties, and variables. It also counts
loose .psc source files. With --deep-geometry, it also walks geometry vertices
and triangles (include_bounds=True) and reports geometry coverage.

Trailing bytes and footerOk == False in NIF files are informational and do
not fail the audit. Exit status is 0 when the audit has no failures, 1 when
the audit has failures, and 2 when no Data folder is available.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bethkit import Archive

from skyrim_modding_mcp.config import ARCHIVE_SUFFIXES, Config, resolve_install
from skyrim_modding_mcp.nif import GEOMETRY_BLOCK_TYPES, enrich_block, parse_nif
from skyrim_modding_mcp.pex import parse_pex

MAX_DISPLAY_ERRORS = 20
MAX_BLOCK_DETAILS = 5


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _member_label(archive_name: str, raw_path: str) -> str:
    clean = raw_path.replace("\\", "/").lstrip("/")
    return f"{archive_name}/{clean}"


@dataclass
class ArchiveStats:
    count: int = 0
    failures: int = 0
    errors: list[dict[str, str]] = field(default_factory=list)

    def add_failure(self, path: str, error: str) -> None:
        self.failures += 1
        if len(self.errors) < MAX_DISPLAY_ERRORS:
            self.errors.append({"kind": "archive", "path": path, "error": error})


@dataclass
class GeometryStats:
    files_with_geometry: int = 0
    shapes: int = 0
    shapes_with_bounds: int = 0
    shapes_with_vertices: int = 0
    shapes_with_triangles: int = 0
    incomplete_shapes: int = 0
    vertices: int = 0
    triangles: int = 0
    shapes_by_type: Counter[str] = field(default_factory=Counter)


@dataclass
class NifStats:
    files: int = 0
    archived_files: int = 0
    loose_files: int = 0
    decoded_blocks: int = 0
    trailing_bytes_files: int = 0
    footer_not_ok_files: int = 0
    failures: int = 0
    blocks_by_type: Counter[str] = field(default_factory=Counter)
    errors: list[dict[str, str]] = field(default_factory=list)
    geometry: GeometryStats = field(default_factory=GeometryStats)

    def add_failure(self, path: str, error: str) -> None:
        self.failures += 1
        if len(self.errors) < MAX_DISPLAY_ERRORS:
            self.errors.append({"kind": "nif", "path": path, "error": error})


@dataclass
class PexStats:
    files: int = 0
    archived_files: int = 0
    loose_files: int = 0
    objects: int = 0
    functions: int = 0
    properties: int = 0
    variables: int = 0
    failures: int = 0
    errors: list[dict[str, str]] = field(default_factory=list)

    def add_failure(self, path: str, error: str) -> None:
        self.failures += 1
        if len(self.errors) < MAX_DISPLAY_ERRORS:
            self.errors.append({"kind": "pex", "path": path, "error": error})


def _record_geometry_coverage(parsed: dict, stats: GeometryStats) -> None:
    blocks = [
        block
        for block in parsed.get("parsed", [])
        if block.get("type") in GEOMETRY_BLOCK_TYPES
    ]
    if not blocks:
        return
    stats.files_with_geometry += 1
    by_index = {int(block["index"]): block for block in parsed.get("parsed", [])}
    for block in blocks:
        block_type = str(block.get("type", "<unknown>"))
        stats.shapes += 1
        stats.shapes_by_type[block_type] += 1
        if block.get("complete") is not True:
            stats.incomplete_shapes += 1
            continue
        try:
            view = enrich_block(parsed, block, by_index)
        except Exception:
            stats.incomplete_shapes += 1
            continue
        if isinstance(view.get("bounds"), dict):
            stats.shapes_with_bounds += 1
        vertex_count = view.get("vertexCount")
        if isinstance(vertex_count, int) and vertex_count > 0:
            stats.shapes_with_vertices += 1
            stats.vertices += vertex_count
        triangle_count = view.get("triangleCount")
        if isinstance(triangle_count, int) and triangle_count > 0:
            stats.shapes_with_triangles += 1
            stats.triangles += triangle_count


def _audit_nif_bytes(
    label: str, data: bytes, stats: NifStats, deep_geometry: bool = False
) -> None:
    try:
        parsed = parse_nif(data, include_bounds=True) if deep_geometry else parse_nif(data)
    except Exception as exc:
        stats.add_failure(label, _error_text(exc))
        return
    if deep_geometry:
        _record_geometry_coverage(parsed, stats.geometry)

    fmt = parsed.get("format", {})
    if fmt.get("trailingBytes", 0):
        stats.trailing_bytes_files += 1
    if not fmt.get("footerOk", False):
        stats.footer_not_ok_files += 1

    block_issues: list[str] = []
    for block in parsed.get("parsed", []):
        block_type = str(block.get("type", "<unknown>"))
        index = block.get("index", "?")
        if block.get("error"):
            block_issues.append(
                f"block {index} ({block_type}) has error: {block['error']}"
            )
            continue
        if block.get("complete") is not True:
            remaining = block.get("remainingBytes")
            detail = f", {remaining} bytes remain" if remaining is not None else ""
            block_issues.append(
                f"block {index} ({block_type}) is incomplete{detail}"
            )
            continue
        stats.decoded_blocks += 1
        stats.blocks_by_type[block_type] += 1

    if block_issues:
        detail = "; ".join(block_issues[:MAX_BLOCK_DETAILS])
        if len(block_issues) > MAX_BLOCK_DETAILS:
            more = len(block_issues) - MAX_BLOCK_DETAILS
            detail += f"; {more} more block errors"
        stats.add_failure(label, detail)


def _audit_pex_bytes(label: str, data: bytes, stats: PexStats) -> None:
    try:
        parsed = parse_pex(data)
    except Exception as exc:
        stats.add_failure(label, _error_text(exc))
        return

    objects = parsed.get("objects", [])
    stats.objects += len(objects)
    for obj in objects:
        stats.functions += len(obj.get("functions", []))
        stats.properties += len(obj.get("properties", []))
        stats.variables += len(obj.get("variables", []))


def _audit_archived_nif(
    archive: Archive,
    raw_path: str,
    label: str,
    stats: NifStats,
    deep_geometry: bool = False,
) -> None:
    try:
        data = archive.extract(raw_path)
    except Exception as exc:
        stats.add_failure(label, f"archive extract failed: {_error_text(exc)}")
        return
    if data is None:
        stats.add_failure(label, "archive extract failed: entry not found")
        return
    _audit_nif_bytes(label, data, stats, deep_geometry=deep_geometry)


def _audit_archived_pex(
    archive: Archive, raw_path: str, label: str, stats: PexStats
) -> None:
    try:
        data = archive.extract(raw_path)
    except Exception as exc:
        stats.add_failure(label, f"archive extract failed: {_error_text(exc)}")
        return
    if data is None:
        stats.add_failure(label, "archive extract failed: entry not found")
        return
    _audit_pex_bytes(label, data, stats)


def _scan_archives(
    data_dir: Path,
    nif_stats: NifStats,
    pex_stats: PexStats,
    archive_stats: ArchiveStats,
    deep_geometry: bool = False,
) -> tuple[float, float]:
    nif_seconds = 0.0
    pex_seconds = 0.0

    archive_paths: list[Path] = []
    try:
        for child in data_dir.iterdir():
            try:
                if child.is_file() and child.suffix.lower() in ARCHIVE_SUFFIXES:
                    archive_paths.append(child)
            except OSError:
                continue
    except OSError as exc:
        archive_stats.add_failure(str(data_dir), f"archive list failed: {_error_text(exc)}")
        return nif_seconds, pex_seconds

    archive_paths.sort(key=lambda path: path.name.lower())
    archive_stats.count = len(archive_paths)

    for archive_path in archive_paths:
        try:
            archive = Archive.open(archive_path)
        except Exception as exc:
            archive_stats.add_failure(
                str(archive_path), f"archive open failed: {_error_text(exc)}"
            )
            continue
        try:
            for entry in archive.entries():
                raw_path = str(entry.path)
                lower_path = raw_path.lower()
                if lower_path.endswith(".nif"):
                    label = _member_label(archive_path.name, raw_path)
                    nif_stats.files += 1
                    nif_stats.archived_files += 1
                    started = time.perf_counter()
                    _audit_archived_nif(
                        archive, raw_path, label, nif_stats, deep_geometry=deep_geometry
                    )
                    nif_seconds += time.perf_counter() - started
                elif lower_path.endswith(".pex"):
                    label = _member_label(archive_path.name, raw_path)
                    pex_stats.files += 1
                    pex_stats.archived_files += 1
                    started = time.perf_counter()
                    _audit_archived_pex(archive, raw_path, label, pex_stats)
                    pex_seconds += time.perf_counter() - started
        except Exception as exc:
            archive_stats.add_failure(
                str(archive_path), f"archive scan failed: {_error_text(exc)}"
            )
        finally:
            try:
                archive.close()
            except Exception as exc:
                archive_stats.add_failure(
                    str(archive_path), f"archive close failed: {_error_text(exc)}"
                )

    return nif_seconds, pex_seconds


def _scan_loose(
    data_dir: Path,
    nif_stats: NifStats,
    pex_stats: PexStats,
    deep_geometry: bool = False,
) -> tuple[int, float, float]:
    psc_files = 0
    nif_seconds = 0.0
    pex_seconds = 0.0

    for root, dirs, files in os.walk(data_dir):
        dirs.sort(key=str.lower)
        files.sort(key=str.lower)
        root_path = Path(root)
        for name in files:
            lower_name = name.lower()
            if lower_name.endswith(".psc"):
                psc_files += 1
            elif lower_name.endswith(".nif"):
                path = root_path / name
                label = f"loose/{path.relative_to(data_dir).as_posix()}"
                nif_stats.files += 1
                nif_stats.loose_files += 1
                started = time.perf_counter()
                try:
                    data = path.read_bytes()
                except Exception as exc:
                    nif_stats.add_failure(label, f"read failed: {_error_text(exc)}")
                else:
                    _audit_nif_bytes(
                        label, data, nif_stats, deep_geometry=deep_geometry
                    )
                nif_seconds += time.perf_counter() - started
            elif lower_name.endswith(".pex"):
                path = root_path / name
                label = f"loose/{path.relative_to(data_dir).as_posix()}"
                pex_stats.files += 1
                pex_stats.loose_files += 1
                started = time.perf_counter()
                try:
                    data = path.read_bytes()
                except Exception as exc:
                    pex_stats.add_failure(label, f"read failed: {_error_text(exc)}")
                else:
                    _audit_pex_bytes(label, data, pex_stats)
                pex_seconds += time.perf_counter() - started

    return psc_files, nif_seconds, pex_seconds


def run_audit(data_dir: Path, deep_geometry: bool = False) -> dict[str, Any]:
    total_started = time.perf_counter()
    archive_stats = ArchiveStats()
    nif_stats = NifStats()
    pex_stats = PexStats()

    archive_started = time.perf_counter()
    nif_archive_seconds, pex_archive_seconds = _scan_archives(
        data_dir, nif_stats, pex_stats, archive_stats, deep_geometry=deep_geometry
    )
    archive_seconds = time.perf_counter() - archive_started

    loose_started = time.perf_counter()
    psc_files, nif_loose_seconds, pex_loose_seconds = _scan_loose(
        data_dir, nif_stats, pex_stats, deep_geometry=deep_geometry
    )
    loose_seconds = time.perf_counter() - loose_started
    total_seconds = time.perf_counter() - total_started

    blocks_by_type = dict(
        sorted(nif_stats.blocks_by_type.items(), key=lambda item: (-item[1], item[0]))
    )
    all_samples = (
        archive_stats.errors + nif_stats.errors + pex_stats.errors
    )[:MAX_DISPLAY_ERRORS]
    failure_total = archive_stats.failures + nif_stats.failures + pex_stats.failures
    ok = (
        archive_stats.failures == 0
        and nif_stats.failures == 0
        and pex_stats.failures == 0
    )

    result: dict[str, Any] = {
        "ok": ok,
        "dataDir": str(data_dir),
        "archives": {
            "count": archive_stats.count,
            "failures": archive_stats.failures,
            "errors": archive_stats.errors,
        },
        "nif": {
            "files": nif_stats.files,
            "archivedFiles": nif_stats.archived_files,
            "looseFiles": nif_stats.loose_files,
            "decodedBlocks": nif_stats.decoded_blocks,
            "decodedBlocksByType": blocks_by_type,
            "trailingBytesFiles": nif_stats.trailing_bytes_files,
            "footerNotOkFiles": nif_stats.footer_not_ok_files,
            "failures": nif_stats.failures,
            "errors": nif_stats.errors,
        },
        "pex": {
            "files": pex_stats.files,
            "archivedFiles": pex_stats.archived_files,
            "looseFiles": pex_stats.loose_files,
            "objects": pex_stats.objects,
            "functions": pex_stats.functions,
            "properties": pex_stats.properties,
            "variables": pex_stats.variables,
            "failures": pex_stats.failures,
            "errors": pex_stats.errors,
        },
        "pscFiles": psc_files,
        "failureTotal": failure_total,
        "errors": all_samples,
        "timings": {
            "totalSeconds": round(total_seconds, 3),
            "archiveSeconds": round(archive_seconds, 3),
            "looseSeconds": round(loose_seconds, 3),
            "nifSeconds": round(nif_archive_seconds + nif_loose_seconds, 3),
            "pexSeconds": round(pex_archive_seconds + pex_loose_seconds, 3),
        },
    }
    if deep_geometry:
        geometry = nif_stats.geometry
        result["geometry"] = {
            "deep": True,
            "filesWithGeometry": geometry.files_with_geometry,
            "shapes": geometry.shapes,
            "shapesWithBounds": geometry.shapes_with_bounds,
            "shapesWithVertices": geometry.shapes_with_vertices,
            "shapesWithTriangles": geometry.shapes_with_triangles,
            "incompleteShapes": geometry.incomplete_shapes,
            "vertices": geometry.vertices,
            "triangles": geometry.triangles,
            "shapesByType": dict(
                sorted(
                    geometry.shapes_by_type.items(),
                    key=lambda item: (-item[1], item[0]),
                )
            ),
        }
    return result


def _print_summary(result: dict[str, Any]) -> None:
    nif = result["nif"]
    pex = result["pex"]
    archives = result["archives"]
    timings = result["timings"]

    print("Skyrim SE asset audit")
    print(f"Data folder: {result['dataDir']}")
    print(
        f"Archives: {archives['count']} found, "
        f"{archives['failures']} failures"
    )
    print(
        f"NIF: {nif['files']} files "
        f"({nif['archivedFiles']} archived, {nif['looseFiles']} loose), "
        f"{nif['decodedBlocks']} decoded blocks, {nif['failures']} failures"
    )
    print(
        f"  Trailing bytes: {nif['trailingBytesFiles']} files "
        f"(footer not OK: {nif['footerNotOkFiles']}) [informational]"
    )
    if nif["decodedBlocksByType"]:
        counts = ", ".join(
            f"{name}={count}" for name, count in nif["decodedBlocksByType"].items()
        )
        print(f"  Decoded blocks by type: {counts}")
    geometry = result.get("geometry")
    if geometry:
        print(
            f"  Geometry coverage: {geometry['filesWithGeometry']} files, "
            f"{geometry['shapes']} shapes "
            f"({geometry['shapesWithBounds']} with bounds, "
            f"{geometry['incompleteShapes']} incomplete), "
            f"{geometry['vertices']} vertices, {geometry['triangles']} triangles"
        )
    print(
        f"PEX: {pex['files']} files "
        f"({pex['archivedFiles']} archived, {pex['looseFiles']} loose), "
        f"{pex['objects']} objects, {pex['functions']} functions, "
        f"{pex['properties']} properties, {pex['variables']} variables, "
        f"{pex['failures']} failures"
    )
    print(f"PSC: {result['pscFiles']} loose source files")
    print(
        f"Timings: total {timings['totalSeconds']:.2f}s "
        f"(archives {timings['archiveSeconds']:.2f}s, "
        f"loose {timings['looseSeconds']:.2f}s, "
        f"NIF {timings['nifSeconds']:.2f}s, "
        f"PEX {timings['pexSeconds']:.2f}s)"
    )

    errors = result["errors"]
    if errors:
        print(
            f"Errors (showing {len(errors)} of {result['failureTotal']}):"
        )
        for item in errors:
            print(f"  [{item['kind']}] {item['path']}: {item['error']}")
    print("Result: PASS" if result["ok"] else "Result: FAIL")


def _usage_error(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    print(
        "Usage: uv run python scripts/audit_vanilla.py "
        "[GAME_OR_DATA_PATH] [--json] [--deep-geometry]",
        file=sys.stderr,
    )
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Audit NIF and PEX parsing across a Skyrim SE install."
    )
    parser.add_argument(
        "path",
        nargs="?",
        metavar="GAME_OR_DATA_PATH",
        help="Skyrim SE game root or Data folder. Uses saved config when omitted.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print one JSON result object instead of the text summary.",
    )
    parser.add_argument(
        "--deep-geometry",
        action="store_true",
        dest="deep_geometry",
        help=(
            "Walk geometry vertices and triangles to validate bounds and report "
            "geometry coverage. Slower than the default audit."
        ),
    )
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    data_dir: Path | None = None
    if args.path:
        try:
            _game_dir, resolved_data = resolve_install(args.path)
        except ValueError as exc:
            return _usage_error(str(exc))
        data_dir = resolved_data
    else:
        config = Config.load_or_discover()
        if config.data_dir:
            candidate = Path(config.data_dir).expanduser()
            if candidate.is_dir():
                data_dir = candidate.resolve()
        if data_dir is None:
            return _usage_error(
                "no Skyrim SE Data folder is configured. "
                "Pass a game root or Data folder."
            )

    result = run_audit(data_dir, deep_geometry=args.deep_geometry)
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_summary(result)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
