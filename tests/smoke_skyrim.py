"""Live smoke test against a real Skyrim SE install.

Usage:
    uv run python tests/smoke_skyrim.py "C:\\Games\\Skyrim Special Edition"

This script uses SKYRIM_MODDING_MCP_HOME when set. Without it, the script uses a
temporary home folder and leaves your real config untouched.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

if "SKYRIM_MODDING_MCP_HOME" not in os.environ:
    os.environ["SKYRIM_MODDING_MCP_HOME"] = tempfile.mkdtemp(prefix="skyrim-mcp-smoke-")

from skyrim_modding_mcp.engine import Engine, EngineError, _raw_subrecords_from_record  # noqa: E402


def show(label: str, value: object, limit: int = 1200) -> None:
    text = json.dumps(value, ensure_ascii=False)
    if len(text) > limit:
        text = text[:limit] + f"... <{len(text)} chars>"
    print(f"\n## {label}\n{text}")


def main() -> int:
    engine = Engine()
    started = time.perf_counter()
    try:
        status = engine.status()
        if not status.get("configured") or status.get("index", {}).get("records", 0) == 0:
            target = sys.argv[1] if len(sys.argv) > 1 else None
            if target is None:
                print("Pass the Skyrim install folder as the first argument.")
                return 2
            status = engine.configure(game_dir=target, wait_seconds=300)
            print(
                f"configure took {time.perf_counter() - started:.1f}s, "
                f"index_ready={status.get('index_ready')}"
            )
        show("status", engine.status(), 2000)
        show("load_order", engine.load_order(), 1500)
        show("resolve 000EBEBF", engine.resolve("000EBEBF"))
        show("resolve 0010CC8E", engine.resolve("0010CC8E"))
        show("fields UV Scale", engine.fields("0010CC8E", contains="UV Scale"))
        show("fields Linear Velocity", engine.fields("0010CC8E", fields=["Linear Velocity"]))
        show("fields cached", engine.fields("0010CC8E", fields=["Linear Velocity"]))
        show("fields VMAD on DA09", engine.fields("0x04E4E1", contains="VMAD"), 1400)
        show("fields Water on KatariahWorld", engine.fields("0x0C350D", contains="Water"), 1400)
        show("fields missing signature", engine.fields("0x04E4E1", contains="NOSUCHSIG"), 1000)
        try:
            da09_record = engine._get_plugin("skyrim.esm").find_record(0x04E4E1)
            if da09_record is not None:
                show(
                    "raw fallback previews (Skyrim.esm DA09)",
                    _raw_subrecords_from_record(da09_record)[:5],
                    1000,
                )
        except EngineError as exc:
            print(f"\nraw fallback preview skipped: {exc}")
        show("batch", engine.batch_resolve(["000EBEBF", "0010CC8E", "NoSuchEditorId"]))
        show("find_records WATR", engine.find_records(signature="WATR", limit=3))
        show("find_assets", engine.find_assets("*waterfall*.nif", limit=3))
        show(
            "asset_resolve",
            engine.asset_resolve("meshes/actors/character/character assets/skeleton.nif"),
        )
        show("asset_extract", engine.asset_extract("meshes/actors/character/character assets/skeleton.nif"))
        bare_model = r"Architecture\WhiteRun\WRTerrain\WRTreeCircleWater01.nif"
        show("asset_resolve bare model alias", engine.asset_resolve(bare_model))
        show("asset_extract bare model alias", engine.asset_extract(bare_model))
        show("nif_summary bare model alias", engine.nif_summary(bare_model), 1400)
        waterfall = "meshes/architecture/markarth/water/markarthwaterfallcliff02.nif"
        show("nif_summary", engine.nif_summary(waterfall), 2200)
        show(
            "nif_query controllers",
            engine.nif_query(waterfall, block_type="BSLightingShaderPropertyFloatController", limit=2),
            1800,
        )
        show(
            "nif_summary water pool",
            engine.nif_summary("meshes/architecture/whiterun/wrterrain/wrwaterpool01.nif"),
            1200,
        )
        show(
            "nif_geometry positions",
            engine.nif_geometry(
                waterfall,
                shape="WATER",
                include=["positions", "triangles"],
                max_vertices=4,
                max_triangles=2,
            ),
            1600,
        )
        show(
            "nif_query geometry",
            engine.nif_query(waterfall, block_type="geometry", limit=1),
            1200,
        )
        show("script_info Quest", engine.script_info("Quest", function="GetState"), 900)
        show("find_scripts extends Quest", engine.find_scripts(extends="Quest", limit=3), 800)
        show(
            "find_scripts has_function OnPlayerLoadGame",
            engine.find_scripts(has_function="OnPlayerLoadGame", limit=3),
            800,
        )
        show("find_scripts calls RegisterForSingleUpdate", engine.find_scripts(calls="RegisterForSingleUpdate", limit=3), 800)
        refs_started = time.perf_counter()
        show(
            "find_references 0x0010CC8E",
            engine.find_references("0x0010CC8E", limit=5),
            1600,
        )
        print(f"find_references cold/warm took {time.perf_counter() - refs_started:.3f}s")
        refs_started = time.perf_counter()
        show(
            "find_references cached 0x0010CC8E",
            engine.find_references("0x0010CC8E", limit=5),
            300,
        )
        print(f"find_references cached took {time.perf_counter() - refs_started:.3f}s")
        show(
            "find_references 0x000EBEB5 REFR",
            engine.find_references("0x000EBEB5", signature="REFR", limit=5),
            1600,
        )
        show("search_scripts SetObjectiveDisplayed", engine.search_scripts("SetObjectiveDisplayed", limit=3), 1000)
        show("script_source Quest", engine.script_source("Quest", start_line=1, end_line=5), 800)
        try:
            engine.resolve("0xFF000001")
        except EngineError as exc:
            print(f"\n0xFF error: {exc}")
    finally:
        engine.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
