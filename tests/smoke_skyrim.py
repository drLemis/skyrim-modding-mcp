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

from skyrim_modding_mcp.engine import Engine, EngineError  # noqa: E402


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
        show("batch", engine.batch_resolve(["000EBEBF", "0010CC8E", "NoSuchEditorId"]))
        show("find_records WATR", engine.find_records(signature="WATR", limit=3))
        show("find_assets", engine.find_assets("*waterfall*.nif", limit=3))
        show(
            "asset_resolve",
            engine.asset_resolve("meshes/actors/character/character assets/skeleton.nif"),
        )
        show("asset_extract", engine.asset_extract("meshes/actors/character/character assets/skeleton.nif"))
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
        show("script_info Quest", engine.script_info("Quest", function="GetState"), 900)
        show("find_scripts extends Quest", engine.find_scripts(extends="Quest", limit=3), 800)
        show(
            "find_scripts has_function OnPlayerLoadGame",
            engine.find_scripts(has_function="OnPlayerLoadGame", limit=3),
            800,
        )
        show("find_scripts calls RegisterForSingleUpdate", engine.find_scripts(calls="RegisterForSingleUpdate", limit=3), 800)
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
