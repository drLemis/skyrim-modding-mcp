"""NIF scene graph tool: node tree, shape placement, and world-space bounds."""

from __future__ import annotations

from typing import Any

from ..nif import DEFAULT_MAX_SKIN_BONES, DEFAULT_MAX_SKIN_PARTITIONS


def register(mcp: Any, call: Any, READ_ONLY: Any, MUTATES: Any) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def skyrim_nif_scene(
        ctx: Any,
        path: str,
        archive: str | None = None,
        max_bones: int = DEFAULT_MAX_SKIN_BONES,
        max_partitions: int = DEFAULT_MAX_SKIN_PARTITIONS,
    ) -> dict[str, Any]:
        """Return the node tree, shape placements, and world-space bounds for one .nif mesh.

        path accepts a Data-relative asset path or a model path relative to meshes/. The server retries with meshes/ prepended when the path is not found. path in the reply is the resolved asset path, and requestedPath appears when the alias was used.
        Loose files win over archive entries unless archive names one archive.
        nodes lists each node in tree order with index, type, optional name, parent, depth, children, local transform, and world transform. A transform has translation, rotation in NIF column-major order, and scale.
        shapes lists each geometry shape with index, type, optional name, parent node, parentName, depth, local transform, world transform, shape-local bounds, worldBounds, resolved shader with castShadows and receivesShadows, shadowFlags, and alphaProperty and geometryData refs when present.
        Each shape has hasSkin and skin. Unskinned shapes set hasSkin=false and skin=null. Skinned shapes list bones with slot index, NIF block index, and name, plus dismemberPartitions and skin partition summaries. Bones stop at max_bones and partitions stop at max_partitions, with bonesTruncated, partitionsTruncated, and truncated flags set when data is omitted.
        worldBounds reflect the node and shape transforms over the shape-local bounding box corners.
        collision lists linked collision objects, bodies, and shapes. Each collision shape reports its type, bounds, and collision material name when present. Raw hull vertex and triangle arrays are omitted. Unsupported collision blocks appear as explicit entries in collision.unsupported.
        """
        if (
            max_bones == DEFAULT_MAX_SKIN_BONES
            and max_partitions == DEFAULT_MAX_SKIN_PARTITIONS
        ):
            return call(
                ctx,
                lambda engine: engine.nif_scene(path, archive=archive),
            )
        return call(
            ctx,
            lambda engine: engine.nif_scene(
                path,
                archive=archive,
                max_bones=max_bones,
                max_partitions=max_partitions,
            ),
        )
