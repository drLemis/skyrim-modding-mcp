"""Dialogue topic search and response info tools."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context

from .. import dialogue
from ..server import AppContext


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_dialogue_search(
        ctx: Context[AppContext],
        query: str,
        plugin: str | None = None,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Search dialogue topics and responses by text, EditorID, or FormID.

        query matches topic EditorIDs, topic names, response EditorIDs, and response text without case sensitivity.
        An exact topic or response EditorID returns that record directly. A topic or response FormID also resolves directly; plugin names the origin plugin for a local FormID.
        Results group responses under each topic and include topic identity, response text, and the winning plugin for the topic and each response.
        plugin optionally filters text search results to one active plugin.
        limit bounds the number of topic results from 1 to 100. The default is 25.
        """
        return call(
            ctx,
            lambda engine: dialogue.search_dialogues(
                engine,
                query,
                plugin=plugin,
                limit=limit,
            ),
        )

    @mcp.tool(annotations=READ_ONLY)
    def skyrim_dialogue_info(
        ctx: Context[AppContext],
        query: str,
        plugin: str | None = None,
    ) -> dict[str, Any]:
        """Return one dialogue topic with ordered responses, conditions, voice paths, scripts, and fragments.

        query accepts a topic EditorID, a response EditorID, or a topic or response FormID. plugin names the origin plugin for a local FormID.
        Each response lists its response text lines in order, response flags, favor level, prompt, speaker, conditions, and the winning plugin.
        voicePaths lists matching .fuz files in indexed archives. voicePattern shows the expected relative path pattern when a voice file is absent.
        scripts, fragments, responseFragments, and topicFragments reuse the VMAD decoder output for each response record.
        """
        return call(
            ctx,
            lambda engine: dialogue.dialogue_info(engine, query, plugin=plugin),
        )
